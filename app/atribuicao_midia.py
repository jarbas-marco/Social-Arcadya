"""Atribuição de campanhas Meta Ads de conta central multi-marca para produtos/marcas.

Princípios:
- A importação de mídia paga ocorre uma única vez na marca dona da conta central
  (`trafego_midia_diaria`), sem copiar métricas em cada sync.
- O mapeamento (`trafego_campanha_atribuicoes`) usa exclusivamente IDs normalizados
  `(marca_origem_id, plataforma, conta_id, campanha_id)` — nunca o nome da campanha,
  sobrevivendo a renomeações e reimportações.
- Cada linha vigente tem exatamente uma `marca_efetiva_id` (o destino atribuído ou a
  própria marca origem quando "Sem produto"), garantindo partição exata e soma zero-duplicação
  entre painel de Tráfego e Relatório Semanal.
- Marcas destino enxergam apenas suas próprias campanhas atribuídas, sem revelar outras
  marcas, totais da conta central ou campanhas não classificadas.
"""
from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path
from typing import Any, Callable

from app.meta_vigencia import chave_sql, conta_real, pode_usar
from app.titularidade_canais import chave as chave_canal
from app.auth import SessaoAtiva, registrar_auditoria
from app.config import AppConfig
from app.db import connect
from app.marcas import obter_marca_por_slug

VISOES_MIDIA_VALIDAS = ("produto", "consolidado", "nao_classificadas")
PLATAFORMAS_ATRIBUIVEIS = ("meta_ads", "google_ads", "tiktok_ads")
ROTULO_SEM_PRODUTO = "Sem produto"
ROTULO_MARCA_FORA_ESCOPO = "Outra marca (fora do seu escopo)"


class AtribuicaoErro(ValueError):
    """Erro de validação de atribuição de campanha de mídia paga."""


class AtribuicaoAcessoNegadoErro(PermissionError):
    """Usuário sem papel de aprovador ou sem autorização sobre origem/destino."""


class AtribuicaoNaoEncontradaErro(LookupError):
    """Marca de origem não encontrada ou fora do escopo autorizado."""


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def normalizar_plataforma_midia(plataforma: str | None) -> str:
    return (plataforma or "").strip().lower()


def normalizar_conta_id_midia(plataforma: str | None, conta_id: str | None) -> str:
    plat = normalizar_plataforma_midia(plataforma)
    raw = (conta_id or "").strip()
    if not raw:
        return plat
    if plat == "meta_ads":
        limpo = raw.lower()
        digitos = limpo.removeprefix("act_").strip()
        if re.fullmatch(r"\d{5,32}", digitos):
            return f"act_{digitos}"
        return limpo[:100]
    if plat == "google_ads":
        digitos = re.sub(r"[\s-]", "", raw)
        if re.fullmatch(r"\d{7,14}", digitos):
            return digitos
        return raw.lower()[:100]
    if plat == "tiktok_ads":
        digitos = re.sub(r"\s+", "", raw)
        if re.fullmatch(r"\d{5,32}", digitos):
            return digitos
        return raw.lower()[:100]
    return raw.lower()[:100]


def normalizar_campanha_id_midia(campanha_id: str | None) -> str:
    return (campanha_id or "").strip().lower()[:100]


def conta_real_plataforma(plataforma: str | None, conta_id: str | None) -> bool:
    plat = normalizar_plataforma_midia(plataforma)
    conta = normalizar_conta_id_midia(plat, conta_id)
    if plat == "meta_ads":
        return conta_real(conta)
    if plat == "google_ads":
        return re.fullmatch(r"\d{7,14}", conta) is not None
    if plat == "tiktok_ads":
        return re.fullmatch(r"\d{5,32}", conta) is not None
    return False


def identificavel_meta(row: dict[str, Any]) -> bool:
    conta = normalizar_conta_id_midia("meta_ads", str(row.get("conta_id") or ""))
    cid = str(row.get("campanha_id") or "").strip()
    if not conta_real(conta) or not cid or cid.startswith("sem-id:"):
        return False
    if row.get("id_meta_explicito") is not None:
        return bool(row["id_meta_explicito"])
    # Antes desta migração, a falta de ID gerava um identificador a partir do nome.
    # IDs nativos da Meta são numéricos; se o nome numérico seria o mesmo ID, não presumir.
    return cid.isascii() and cid.isdigit() and cid != str(row.get("campanha_nome") or "").strip(" ._-")


def identificavel_midia(row: dict[str, Any]) -> bool:
    plat = normalizar_plataforma_midia(str(row.get("plataforma") or ""))
    if plat == "meta_ads":
        return identificavel_meta(row)
    if plat in ("google_ads", "tiktok_ads"):
        conta = normalizar_conta_id_midia(plat, str(row.get("conta_id") or ""))
        cid = str(row.get("campanha_id") or "").strip()
        if not conta_real_plataforma(plat, conta) or not cid or cid.startswith("sem-id:"):
            return False
        if cid.lower() == "sem-veiculacao-no-periodo":
            return False
        return bool(cid.isascii() and re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", cid))
    return False


def chave_anuncio_midia(row: dict[str, Any]) -> tuple:
    return (row.get("marca_origem_id"), row.get("plataforma"), row.get("conta_id_norm"),
            row.get("campanha_id_norm") or row.get("campanha_nome") or "",
            row.get("conjunto_nome") or "", row.get("anuncio_nome") or "")


def eh_linha_sentinela_sem_veiculacao(row: dict[str, Any]) -> bool:
    """Identifica eventual linha sentinela legada ('Sem veiculação no período') com métricas zeradas."""
    camp_id = normalizar_campanha_id_midia(str(row.get("campanha_id") or ""))
    camp_nome = str(row.get("campanha_nome") or "").strip().lower()
    eh_sentinela_nome = camp_nome in ("sem veiculação no período", "sem veiculacao no periodo")
    eh_sentinela_id = camp_id == "sem-veiculacao-no-periodo"
    if not (eh_sentinela_nome or eh_sentinela_id):
        return False
    return (
        int(row.get("investimento_centavos") or 0) == 0
        and float(row.get("conversoes") or 0.0) == 0.0
        and int(row.get("cliques") or 0) == 0
        and int(row.get("impressoes") or 0) == 0
    )


def _carregar_mapa_atribuicoes(
    conn,
    origens_ids: list[int],
) -> dict[tuple[int, str, str, str], dict[str, Any]]:
    if not origens_ids:
        return {}
    ph = ",".join("?" for _ in origens_ids)
    rows = conn.execute(
        f"""
        SELECT a.id, a.marca_origem_id, a.plataforma, a.conta_id, a.campanha_id,
               a.marca_destino_id, a.atualizado_por_username, a.atualizado_em,
               md.slug AS destino_slug, md.nome AS destino_nome, md.ativa AS destino_ativa
          FROM trafego_campanha_atribuicoes a
          JOIN marcas md ON md.id = a.marca_destino_id
         WHERE a.marca_origem_id IN ({ph})
        """,
        origens_ids,
    ).fetchall()
    mapa: dict[tuple[int, str, str, str], dict[str, Any]] = {}
    for r in rows:
        plat = normalizar_plataforma_midia(str(r["plataforma"]))
        chave = (
            int(r["marca_origem_id"]),
            plat,
            normalizar_conta_id_midia(plat, str(r["conta_id"])),
            normalizar_campanha_id_midia(str(r["campanha_id"])),
        )
        mapa[chave] = dict(r)
    return mapa


def _enriquecer_linha_midia(
    row: dict[str, Any],
    atrib_map: dict[tuple[int, str, str, str], dict[str, Any]],
) -> dict[str, Any]:
    d = dict(row)
    marca_origem_id = int(d["marca_id"])
    plat = normalizar_plataforma_midia(str(d["plataforma"]))
    conta_norm = normalizar_conta_id_midia(plat, str(d.get("conta_id") or ""))
    camp_norm = normalizar_campanha_id_midia(str(d.get("campanha_id") or ""))
    atrib = atrib_map.get((marca_origem_id, plat, conta_norm, camp_norm))
    if atrib and identificavel_midia(d) and int(atrib.get("destino_ativa") or 0) == 1:
        destino_id: int | None = int(atrib["marca_destino_id"])
        destino_slug: str | None = str(atrib["destino_slug"])
        destino_nome: str | None = str(atrib["destino_nome"])
    else:
        destino_id = None
        destino_slug = None
        destino_nome = None

    d["marca_origem_id"] = marca_origem_id
    d["conta_id_norm"] = conta_norm
    d["campanha_id_norm"] = camp_norm
    d["marca_destino_id"] = destino_id
    d["destino_slug"] = destino_slug
    d["destino_nome"] = destino_nome
    d["classificada"] = destino_id is not None
    d["marca_efetiva_id"] = destino_id if destino_id is not None else marca_origem_id
    return d


def _buscar_linhas_vigentes_origens(
    conn,
    *,
    origens_ids: list[int],
    inicio: str,
    fim: str,
    plataforma: str | None = None,
) -> list[dict[str, Any]]:
    if not origens_ids:
        return []
    ph = ",".join("?" for _ in origens_ids)
    params: list[Any] = [*origens_ids, inicio, fim]
    filtro_plat = ""
    if plataforma:
        filtro_plat = " AND m.plataforma = ?"
        params.append(normalizar_plataforma_midia(plataforma))

    conn.create_function("chave_ads_canal", 2, chave_canal, deterministic=True)
    key = (
        "CASE WHEN m.plataforma='meta_ads' THEN " + chave_sql("m.conta_id")
        + " WHEN m.plataforma IN ('google_ads','tiktok_ads') THEN coalesce(nullif(chave_ads_canal(m.plataforma,m.conta_id),''),lower(trim(m.conta_id)))"
        + " ELSE '' END"
    )
    rows = conn.execute(
        f"""
        WITH max_rev AS (
            SELECT marca_id, plataforma, data, {key} AS conta, MAX(revisao_id) AS rid
              FROM trafego_midia_diaria m
             WHERE m.marca_id IN ({ph}) AND m.data >= ? AND m.data <= ? {filtro_plat}
             GROUP BY marca_id, plataforma, data, {key}
        )
        SELECT m.* FROM max_rev g
          LEFT JOIN trafego_meta_vigencia v ON g.plataforma='meta_ads' AND v.marca_id=g.marca_id
               AND v.conta_id=g.conta AND v.data=g.data
          LEFT JOIN trafego_meta_titulares t ON g.plataforma='meta_ads' AND t.conta_id=g.conta
          LEFT JOIN trafego_canais_titulares ct ON ct.provedor=g.plataforma AND ct.conta_id=g.conta
          JOIN trafego_midia_diaria m ON m.revisao_id=coalesce(v.revisao_id,g.rid)
               AND m.marca_id=g.marca_id AND m.plataforma=g.plataforma AND m.data=g.data AND {key}=g.conta
         WHERE (t.conta_id IS NULL OR t.marca_id=g.marca_id)
           AND (chave_ads_canal(g.plataforma,g.conta)='' OR ct.marca_id=g.marca_id)
         ORDER BY m.data, m.id
        """, params,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        if eh_linha_sentinela_sem_veiculacao(d):
            continue
        out.append(d)
    return out


def consultar_midia_efetiva_marca(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    plataforma: str | None = None,
    visao_midia: str = "produto",
) -> list[dict[str, Any]]:
    """Retorna linhas vigentes de mídia paga da marca conforme a visão, sem duplicação.

    - `produto` (padrão): linhas cuja `marca_efetiva_id == marca_id` (próprias não repassadas + recebidas).
    - `consolidado`: todas as linhas vigentes importadas na marca (`marca_origem_id == marca_id`).
    - `nao_classificadas`: linhas vigentes importadas na marca ainda sem produto (`marca_destino_id is None`).
    """
    visao = (visao_midia or "produto").strip().lower()
    if visao not in VISOES_MIDIA_VALIDAS:
        raise AtribuicaoErro(f"Visão de mídia inválida: '{visao_midia}'.")
    mid = int(marca_id)
    if visao != "produto":
        if plataforma and plataforma != "meta_ads":
            return []
        plataforma = "meta_ads"

    with connect(db_path) as conn:
        if visao == "produto":
            orig_rows = conn.execute(
                """
                SELECT DISTINCT marca_origem_id
                  FROM trafego_campanha_atribuicoes
                 WHERE marca_destino_id = ?
                """,
                (mid,),
            ).fetchall()
            origens_ids = sorted({mid, *(int(r["marca_origem_id"]) for r in orig_rows)})
        else:
            origens_ids = [mid]

        linhas_raw = _buscar_linhas_vigentes_origens(
            conn,
            origens_ids=origens_ids,
            inicio=inicio,
            fim=fim,
            plataforma=plataforma,
        )
        if not linhas_raw:
            return []
        atrib_map = _carregar_mapa_atribuicoes(conn, origens_ids)

    resultado: list[dict[str, Any]] = []
    for raw in linhas_raw:
        item = _enriquecer_linha_midia(raw, atrib_map)
        item["origem_atribuida"] = item["marca_origem_id"] != mid
        if visao == "produto":
            if item["marca_efetiva_id"] == mid:
                resultado.append(item)
        elif visao == "consolidado":
            if item["marca_origem_id"] == mid:
                resultado.append(item)
        elif visao == "nao_classificadas":
            if item["marca_origem_id"] == mid and item["marca_destino_id"] is None:
                resultado.append(item)
    return resultado


def consultar_midia_central_canal(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    plataforma: str,
) -> list[dict[str, Any]]:
    """Retorna linhas vigentes importadas na marca dona para um canal específico (google_ads/tiktok_ads), sem duplicação."""
    plat = normalizar_plataforma_midia(plataforma)
    if plat not in ("google_ads", "tiktok_ads"):
        return []
    mid = int(marca_id)
    with connect(db_path) as conn:
        linhas_raw = _buscar_linhas_vigentes_origens(
            conn,
            origens_ids=[mid],
            inicio=inicio,
            fim=fim,
            plataforma=plat,
        )
        if not linhas_raw:
            return []
        atrib_map = _carregar_mapa_atribuicoes(conn, [mid])
    return [_enriquecer_linha_midia(raw, atrib_map) for raw in linhas_raw]


def consultar_midia_efetiva_portfolio(
    db_path: Path,
    *,
    marca_ids: list[int] | tuple[int, ...],
    inicio: str,
    fim: str,
    plataforma: str | None = None,
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, int]]:
    """Retorna (linhas_por_marca_efetiva, nao_classificada_centavos_por_marca) sem duplicar entre marcas."""
    m_ids = sorted({int(x) for x in marca_ids})
    if not m_ids:
        return {}, {}
    m_set = set(m_ids)
    mph = ",".join("?" for _ in m_ids)

    with connect(db_path) as conn:
        orig_rows = conn.execute(
            f"""
            SELECT DISTINCT marca_origem_id
              FROM trafego_campanha_atribuicoes
             WHERE marca_destino_id IN ({mph})
            """,
            m_ids,
        ).fetchall()
        origens_ids = sorted(m_set | {int(r["marca_origem_id"]) for r in orig_rows})
        linhas_raw = _buscar_linhas_vigentes_origens(
            conn,
            origens_ids=origens_ids,
            inicio=inicio,
            fim=fim,
            plataforma=plataforma,
        )
        if not linhas_raw:
            return {}, {}
        atrib_map = _carregar_mapa_atribuicoes(conn, origens_ids)

    por_marca: dict[int, list[dict[str, Any]]] = {}
    nao_class_cent: dict[int, int] = {}
    for raw in linhas_raw:
        item = _enriquecer_linha_midia(raw, atrib_map)
        ef_id = int(item["marca_efetiva_id"])
        if ef_id in m_set:
            por_marca.setdefault(ef_id, []).append(item)
        if item["marca_destino_id"] is None and int(item["marca_origem_id"]) in m_set:
            orig_id = int(item["marca_origem_id"])
            nao_class_cent[orig_id] = nao_class_cent.get(orig_id, 0) + int(item.get("investimento_centavos") or 0)
    return por_marca, nao_class_cent


def obter_ultima_data_midia_marca(db_path: Path, *, marca_id: int) -> str | None:
    """Retorna a maior data de mídia paga efetiva da marca (própria ou atribuída)."""
    mid = int(marca_id)
    with connect(db_path) as conn:
        orig_rows = conn.execute(
            """
            SELECT DISTINCT marca_origem_id
              FROM trafego_campanha_atribuicoes
             WHERE marca_destino_id = ?
            """,
            (mid,),
        ).fetchall()
        origens_ids = sorted({mid, *(int(r["marca_origem_id"]) for r in orig_rows)})
        ph = ",".join("?" for _ in origens_ids)
        rows = conn.execute(
            f"""
            SELECT marca_id, plataforma, conta_id, campanha_id, campanha_nome, id_meta_explicito,
                   investimento_centavos, conversoes, cliques, impressoes,
                   MAX(data) AS max_data
              FROM trafego_midia_diaria
             WHERE marca_id IN ({ph})
             GROUP BY marca_id, plataforma, conta_id, campanha_id
            """,
            origens_ids,
        ).fetchall()
        if not rows:
            return None
        atrib_map = _carregar_mapa_atribuicoes(conn, origens_ids)

    datas: list[str] = []
    for r in rows:
        d = dict(r)
        if eh_linha_sentinela_sem_veiculacao(d):
            continue
        item = _enriquecer_linha_midia(d, atrib_map)
        if item["marca_efetiva_id"] == mid or item["marca_origem_id"] == mid:
            if d.get("max_data"):
                datas.append(str(d["max_data"]))
    return max(datas) if datas else None


def marca_tem_midia_atribuida(db_path: Path, *, marca_id: int) -> bool:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM trafego_campanha_atribuicoes
             WHERE marca_destino_id = ? AND marca_origem_id != ?
             LIMIT 1
            """,
            (int(marca_id), int(marca_id)),
        ).fetchone()
    return row is not None


def _calcular_resumo_grupo(linhas: list[dict[str, Any]]) -> dict[str, Any]:
    inv_c = sum(int(r.get("investimento_centavos") or 0) for r in linhas)
    tem_rec = any(r.get("receita_centavos") is not None for r in linhas)
    rec_c = sum(int(r.get("receita_centavos") or 0) for r in linhas) if tem_rec else None
    conv = sum(float(r.get("conversoes") or 0.0) for r in linhas)
    cliques = sum(int(r.get("cliques") or 0) for r in linhas)
    impressoes = sum(int(r.get("impressoes") or 0) for r in linhas)
    return {
        "investimento_centavos": inv_c,
        "investimento_reais": round(inv_c / 100.0, 2),
        "receita_centavos": rec_c,
        "receita_reais": round(rec_c / 100.0, 2) if rec_c is not None else None,
        "conversoes": round(conv, 2),
        "cliques": cliques,
        "impressoes": impressoes,
        "ctr_pct": round((cliques / impressoes) * 100.0, 2) if impressoes > 0 else 0.0,
        "cpa_reais": round((inv_c / 100.0) / conv, 2) if conv > 0 else None,
        "roas": round(rec_c / inv_c, 2) if (rec_c is not None and inv_c > 0) else None,
    }


def consultar_conta_central_meta(
    db_path: Path,
    sessao: SessaoAtiva,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    marcas_autorizadas: list[dict[str, Any]],
) -> dict[str, Any]:
    """Consolida visão de conta central Meta Ads somente para a marca dona (sem vazar dados a destinos)."""
    mid = int(marca_id)
    with connect(db_path) as conn:
        tem_conector_meta = (
            conn.execute(
                """
                SELECT 1
                  FROM conectores_integracao
                 WHERE marca_id = ? AND provedor = 'meta_ads' AND ativo = 1
                 LIMIT 1
                """,
                (mid,),
            ).fetchone()
            is not None
        )
        linhas_meta_raw = _buscar_linhas_vigentes_origens(
            conn,
            origens_ids=[mid],
            inicio=inicio,
            fim=fim,
            plataforma="meta_ads",
        )
        tem_historico_meta = bool(linhas_meta_raw)
        if not tem_historico_meta:
            hist_rows = conn.execute(
                """
                SELECT campanha_id, campanha_nome, investimento_centavos, conversoes, cliques, impressoes
                  FROM trafego_midia_diaria
                 WHERE marca_id = ? AND plataforma = 'meta_ads'
                 LIMIT 10
                """,
                (mid,),
            ).fetchall()
            tem_historico_meta = any(not eh_linha_sentinela_sem_veiculacao(dict(r)) for r in hist_rows)

        tem_recebidas = (
            conn.execute(
                """
                SELECT 1
                  FROM trafego_campanha_atribuicoes
                 WHERE marca_destino_id = ? AND marca_origem_id != ?
                 LIMIT 1
                """,
                (mid, mid),
            ).fetchone()
            is not None
        )
        atrib_map = _carregar_mapa_atribuicoes(conn, [mid]) if (tem_conector_meta or tem_historico_meta) else {}

    eh_dona = tem_conector_meta or tem_historico_meta
    if not eh_dona:
        return {
            "eh_dona": False,
            "tem_recebidas": tem_recebidas,
            "tem_repassadas": False,
            "campanhas_total_count": 0,
            "campanhas_nao_classificadas_count": 0,
            "campanhas_repassadas_count": 0,
            "investimento_consolidado_reais": 0.0,
            "investimento_repassado_reais": 0.0,
            "investimento_proprio_classificado_reais": 0.0,
            "investimento_nao_classificado_reais": 0.0,
            "por_produto": [],
            "campanhas_atribuicao": [],
            "destinos_autorizados": [],
        }

    linhas_enr = [_enriquecer_linha_midia(r, atrib_map) for r in linhas_meta_raw]

    # Agrupar campanhas por chave canônica normalizada (sobrevive renomeação e reimport)
    por_campanha: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in linhas_enr:
        por_campanha.setdefault((item["conta_id_norm"], item["campanha_id_norm"]), []).append(item)

    campanhas_out: list[dict[str, Any]] = []
    por_prod_linhas: dict[tuple[str, int | None], dict[str, Any]] = {}
    inv_consolidado_c = 0
    inv_repassado_c = 0
    inv_proprio_class_c = 0
    inv_nao_class_c = 0
    n_nao_class = 0
    n_repassadas = 0

    for (conta_norm, camp_norm), rows_c in por_campanha.items():
        # Nome mais recente por (data, revisao_id, id)
        mais_recente = max(
            rows_c,
            key=lambda x: (str(x.get("data") or ""), int(x.get("revisao_id") or 0), int(x.get("id") or 0)),
        )
        camp_nome = str(mais_recente.get("campanha_nome") or camp_norm)
        dest_id = mais_recente["marca_destino_id"]
        dest_slug = mais_recente["destino_slug"]
        dest_nome = mais_recente["destino_nome"]

        metricas_c = _calcular_resumo_grupo(rows_c)
        inv_c = int(metricas_c["investimento_centavos"])
        inv_consolidado_c += inv_c

        if dest_id is None:
            n_nao_class += 1
            inv_nao_class_c += inv_c
            dest_fora = False
            dest_slug_vis = None
            dest_nome_vis = ROTULO_SEM_PRODUTO
            dest_id_vis = None
            prod_key: tuple[str, int | None] = ("sem_produto", None)
            prod_meta = {
                "tipo": "sem_produto",
                "destino_marca_id": None,
                "destino_slug": None,
                "destino_nome": ROTULO_SEM_PRODUTO,
                "autorizado_ver_marca": False,
            }
        else:
            if dest_id == mid:
                inv_proprio_class_c += inv_c
            else:
                n_repassadas += 1
                inv_repassado_c += inv_c

            if sessao.tem_marca(int(dest_id)):
                dest_fora = False
                dest_slug_vis = dest_slug
                dest_nome_vis = dest_nome or dest_slug or ""
                dest_id_vis = int(dest_id)
                prod_key = ("marca", int(dest_id))
                prod_meta = {
                    "tipo": "marca",
                    "destino_marca_id": int(dest_id),
                    "destino_slug": dest_slug,
                    "destino_nome": dest_nome_vis,
                    "autorizado_ver_marca": True,
                }
            else:
                dest_fora = True
                dest_slug_vis = None
                dest_nome_vis = ROTULO_MARCA_FORA_ESCOPO
                dest_id_vis = None
                prod_key = ("fora_escopo", None)
                prod_meta = {
                    "tipo": "fora_escopo",
                    "destino_marca_id": None,
                    "destino_slug": None,
                    "destino_nome": ROTULO_MARCA_FORA_ESCOPO,
                    "autorizado_ver_marca": False,
                }

        slot_p = por_prod_linhas.setdefault(
            prod_key,
            {**prod_meta, "campanhas_count": 0, "_linhas": []},
        )
        slot_p["campanhas_count"] += 1
        slot_p["_linhas"].extend(rows_c)

        campanhas_out.append(
            {
                "plataforma": "meta_ads",
                "conta_id": conta_norm,
                "campanha_id": camp_norm,
                "campanha_nome": camp_nome,
                "classificada": dest_id is not None,
                "destino_marca_id": dest_id_vis,
                "destino_slug": dest_slug_vis,
                "destino_nome": dest_nome_vis,
                "destino_fora_escopo": dest_fora,
                "identificavel": all(identificavel_meta(r) for r in rows_c),
                "pode_classificar": bool(sessao.pode_decidir and not dest_fora and all(identificavel_meta(r) for r in rows_c)),
                **metricas_c,
            }
        )

    campanhas_out.sort(key=lambda c: (c["classificada"], -c["investimento_centavos"], c["campanha_nome"].lower()))

    por_produto_out: list[dict[str, Any]] = []
    for slot in por_prod_linhas.values():
        linhas_p = slot.pop("_linhas")
        por_produto_out.append({**slot, **_calcular_resumo_grupo(linhas_p)})

    por_produto_out.sort(
        key=lambda p: (
            0 if p["tipo"] == "sem_produto" else (1 if p["tipo"] == "marca" else 2),
            -p["investimento_centavos"],
            p["destino_nome"].lower(),
        )
    )

    destinos_autorizados = [
        {"id": int(m["id"]), "slug": str(m["slug"]), "nome": str(m["nome"])}
        for m in marcas_autorizadas
        if sessao.tem_marca(int(m["id"]))
    ]

    return {
        "eh_dona": True,
        "tem_recebidas": tem_recebidas,
        "tem_repassadas": n_repassadas > 0,
        "campanhas_total_count": len(campanhas_out),
        "campanhas_nao_classificadas_count": n_nao_class,
        "campanhas_repassadas_count": n_repassadas,
        "investimento_consolidado_reais": round(inv_consolidado_c / 100.0, 2),
        "investimento_repassado_reais": round(inv_repassado_c / 100.0, 2),
        "investimento_proprio_classificado_reais": round(inv_proprio_class_c / 100.0, 2),
        "investimento_nao_classificado_reais": round(inv_nao_class_c / 100.0, 2),
        "por_produto": por_produto_out,
        "campanhas_atribuicao": campanhas_out,
        "destinos_autorizados": destinos_autorizados,
    }


def atribuir_campanha_meta(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_origem_slug: str,
    plataforma: str = "meta_ads",
    conta_id: str,
    campanha_id: str,
    marca_destino_slug: str | None = None,
    ip_hmac: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Classifica (ou remove classificação de) uma campanha real Meta Ads da marca dona para um produto autorizado."""
    if not sessao.pode_decidir:
        raise AtribuicaoAcessoNegadoErro("Apenas aprovadores podem classificar campanhas entre produtos.")

    marca_origem = obter_marca_por_slug(cfg.db_path, marca_origem_slug)
    if not marca_origem or not marca_origem["ativa"] or not sessao.tem_marca(int(marca_origem["id"])):
        raise AtribuicaoNaoEncontradaErro("Marca de origem não encontrada ou fora do escopo autorizado.")
    origem_id = int(marca_origem["id"])

    plat = normalizar_plataforma_midia(plataforma or "meta_ads")
    if plat != "meta_ads":
        raise AtribuicaoErro("Atribuição multi-produto está disponível somente para campanhas Meta Ads.")

    conta_norm = normalizar_conta_id_midia(plat, conta_id)
    camp_norm = normalizar_campanha_id_midia(campanha_id)
    if not conta_norm or not camp_norm:
        raise AtribuicaoErro("Informe conta e campanha válidas para classificação.")

    dest_slug_limpo = (marca_destino_slug or "").strip()
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")

        # 1. Validação do par real: (marca_origem, plataforma, conta_id, campanha_id) deve existir em trafego_midia_diaria
        candidatos = conn.execute(
            """
            SELECT conta_id, campanha_id, campanha_nome, id_meta_explicito,
                   investimento_centavos, conversoes, cliques, impressoes
              FROM trafego_midia_diaria
             WHERE marca_id = ? AND plataforma = ?
            """,
            (origem_id, plat),
        ).fetchall()

        par_real_encontrado = False
        for row in candidatos:
            d = dict(row)
            if eh_linha_sentinela_sem_veiculacao(d) or not identificavel_meta(d):
                continue
            if (
                normalizar_conta_id_midia(plat, str(d["conta_id"])) == conta_norm
                and normalizar_campanha_id_midia(str(d["campanha_id"])) == camp_norm
            ):
                par_real_encontrado = True
                break

        if not par_real_encontrado or not pode_usar(conn, origem_id, conta_norm):
            raise AtribuicaoErro(
                "Campanha ou conta Meta Ads não encontrada nos dados importados desta marca."
            )

        # 2. Verificar atribuição existente (impede sobrescrever atribuição de destino fora do escopo do usuário)
        atual = conn.execute(
            """
            SELECT id, marca_destino_id
              FROM trafego_campanha_atribuicoes
             WHERE marca_origem_id = ? AND plataforma = ? AND conta_id = ? AND campanha_id = ?
            """,
            (origem_id, plat, conta_norm, camp_norm),
        ).fetchone()

        if atual is not None and not sessao.tem_marca(int(atual["marca_destino_id"])):
            raise AtribuicaoAcessoNegadoErro(
                "Esta campanha está atribuída a um produto fora do seu escopo autorizado."
            )

        # 3. Remover classificação ("Sem produto")
        if not dest_slug_limpo:
            if atual is None:
                return {
                    "ok": True,
                    "idempotente": True,
                    "acao": "sem_produto",
                    "marca_origem_slug": str(marca_origem["slug"]),
                    "plataforma": plat,
                    "conta_id": conta_norm,
                    "campanha_id": camp_norm,
                    "destino_slug": None,
                    "destino_nome": ROTULO_SEM_PRODUTO,
                }
            conn.execute("DELETE FROM trafego_campanha_atribuicoes WHERE id = ?", (int(atual["id"]),))
            registrar_auditoria(
                conn,
                evento="midia_campanha_desclassificada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                ip_hmac=ip_hmac,
                detalhe=f"origem={marca_origem['slug']} conta={conta_norm} campanha={camp_norm}",
            )
            return {
                "ok": True,
                "idempotente": False,
                "acao": "desclassificada",
                "marca_origem_slug": str(marca_origem["slug"]),
                "plataforma": plat,
                "conta_id": conta_norm,
                "campanha_id": camp_norm,
                "destino_slug": None,
                "destino_nome": ROTULO_SEM_PRODUTO,
            }

        # 4. Validar destino autorizado
        dest_row = conn.execute(
            "SELECT id, slug, nome, ativa FROM marcas WHERE slug = ?",
            (dest_slug_limpo,),
        ).fetchone()
        if not dest_row or not int(dest_row["ativa"]):
            raise AtribuicaoErro("Produto de destino não encontrado ou inativo.")
        dest_id = int(dest_row["id"])
        if not sessao.tem_marca(dest_id):
            raise AtribuicaoAcessoNegadoErro(
                "Você não tem permissão para atribuir campanhas ao produto de destino informado."
            )

        if atual is not None and int(atual["marca_destino_id"]) == dest_id:
            return {
                "ok": True,
                "idempotente": True,
                "acao": "atribuida",
                "marca_origem_slug": str(marca_origem["slug"]),
                "plataforma": plat,
                "conta_id": conta_norm,
                "campanha_id": camp_norm,
                "destino_slug": str(dest_row["slug"]),
                "destino_nome": str(dest_row["nome"]),
            }

        conn.execute(
            """
            INSERT INTO trafego_campanha_atribuicoes (
                marca_origem_id, plataforma, conta_id, campanha_id,
                marca_destino_id, atualizado_por_usuario_id, atualizado_por_username,
                criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(marca_origem_id, plataforma, conta_id, campanha_id) DO UPDATE SET
                marca_destino_id = excluded.marca_destino_id,
                atualizado_por_usuario_id = excluded.atualizado_por_usuario_id,
                atualizado_por_username = excluded.atualizado_por_username,
                atualizado_em = excluded.atualizado_em
            """,
            (
                origem_id,
                plat,
                conta_norm,
                camp_norm,
                dest_id,
                sessao.usuario_id,
                sessao.username,
                agora,
                agora,
            ),
        )
        registrar_auditoria(
            conn,
            evento="midia_campanha_atribuida",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            ip_hmac=ip_hmac,
            detalhe=f"origem={marca_origem['slug']} destino={dest_row['slug']} conta={conta_norm} campanha={camp_norm}",
        )
        return {
            "ok": True,
            "idempotente": False,
            "acao": "atribuida",
            "marca_origem_slug": str(marca_origem["slug"]),
            "plataforma": plat,
            "conta_id": conta_norm,
            "campanha_id": camp_norm,
            "destino_slug": str(dest_row["slug"]),
            "destino_nome": str(dest_row["nome"]),
        }
