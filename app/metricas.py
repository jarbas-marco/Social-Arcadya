"""Coleta idempotente de métricas por post em 24h e 72h preservando nomes nativos das redes."""
from __future__ import annotations

import datetime as dt
import json
import math
import time
from pathlib import Path
from typing import Any, Callable

from app.auth import SessaoAtiva
from app.config import AppConfig
from app.db import connect
from app.marcas import obter_marca_por_slug, validar_slug
from app.ordens import RECIBO_STORY_CONFIRMADO
from app.publicador import PublicadorErro, PublicadorSocial

JANELAS_HORAS: tuple[int, ...] = (24, 72)
# Sem dados, a próxima consulta do post espera 1h, 2h, 4h... até 1 por dia, e para 30 dias após a publicação.
ESPERA_MAXIMA_HORAS = 24
IDADE_MAXIMA_HORAS = 30 * 24


class MetricaErro(ValueError):
    """Erro de validação ou registro de métricas por post."""


class MetricaAcessoNegadoErro(PermissionError):
    """Ordem fora do escopo da marca ou permissão insuficiente."""


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(raw: str | None) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _normalizar_numero(valor: Any) -> float | None:
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, (int, float)):
        f = float(valor)
        return f if math.isfinite(f) else None
    if isinstance(valor, str):
        s = valor.strip().replace(",", ".")
        if not s:
            return None
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def extrair_metricas_nativas(bruto: Any) -> list[dict[str, Any]]:
    """Extrai métricas preservando exatamente o nome nativo informado pela rede/Postiz (NUNCA soma métricas distintas)."""
    out: list[dict[str, Any]] = []
    vistos: set[str] = set()

    def _add(nome: str, valor: float, unidade: str, raw_item: Any) -> None:
        nome_limpo = nome.strip()[:120]
        if not nome_limpo or nome_limpo in vistos:
            return
        vistos.add(nome_limpo)
        out.append(
            {
                "nome_metrica_nativa": nome_limpo,
                "valor": valor,
                "unidade": (unidade or "").strip()[:32],
                "bruto": raw_item,
            }
        )

    if isinstance(bruto, list):
        for item in bruto:
            if not isinstance(item, dict):
                continue
            # Formato normalizado interno: {"nome_metrica_nativa" | "nome" | "label", "valor" | "value" | "data"}
            nome = str(
                item.get("nome_metrica_nativa")
                or item.get("nome")
                or item.get("label")
                or ""
            ).strip()
            if not nome:
                continue
            unidade = str(item.get("unidade") or item.get("unit") or "")
            if "valor" in item or "value" in item:
                num = _normalizar_numero(item.get("valor") if "valor" in item else item.get("value"))
                if num is not None:
                    _add(nome, num, unidade, item)
                continue
            # Formato real do Postiz v2.26.0 (AnalyticsData[]): {"label": "...", "data": [{"total": "42", "date": "2026-11-26"}], ...}
            serie = item.get("data")
            if isinstance(serie, list) and serie:
                # Pega o snapshot mais recente com total numérico válido
                ultimo = None
                for ponto in reversed(serie):
                    if isinstance(ponto, dict):
                        num = _normalizar_numero(ponto.get("total"))
                        if num is not None:
                            ultimo = num
                            break
                if ultimo is not None:
                    _add(nome, ultimo, unidade, item)
    elif isinstance(bruto, dict):
        for k, v in bruto.items():
            if not isinstance(k, str):
                continue
            num = _normalizar_numero(v)
            if num is not None:
                _add(k, num, "", {k: v})

    return out


def _adiar_consulta(cfg: AppConfig, ordem_id: int, now_dt: dt.datetime, detalhe: str) -> None:
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT tentativas FROM metricas_tentativas WHERE ordem_id = ?", (ordem_id,)).fetchone()
        tentativas = (int(row["tentativas"]) if row else 0) + 1
        espera = min(ESPERA_MAXIMA_HORAS, 2 ** min(tentativas - 1, 5))
        proxima = (now_dt + dt.timedelta(hours=espera)).isoformat().replace("+00:00", "Z")
        conn.execute(
            """
            INSERT INTO metricas_tentativas (ordem_id, tentativas, proxima_em, detalhe) VALUES (?, ?, ?, ?)
            ON CONFLICT(ordem_id) DO UPDATE SET
                tentativas = excluded.tentativas, proxima_em = excluded.proxima_em, detalhe = excluded.detalhe
            """,
            (ordem_id, tentativas, proxima, detalhe[:300]),
        )


def coletar_metricas_posts(
    cfg: AppConfig,
    publicador: PublicadorSocial,
    *,
    marca_slug: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Coleta idempotente em janelas de 24h e 72h após publicação de ordens `publicada`."""
    marca_id_filtro: int | None = None
    if marca_slug:
        slug_limpo = validar_slug(marca_slug)
        marca = obter_marca_por_slug(cfg.db_path, slug_limpo)
        if not marca or not marca["ativa"]:
            raise MetricaErro(f"Marca não cadastrada ou inativa: {slug_limpo}")
        marca_id_filtro = int(marca["id"])

    now_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)
    agora_iso = _iso_from_clock(clock)

    # Stories expiram em 24h e não seguem as janelas de métricas de feed e Reels.
    clauses = ["o.status = 'publicada'", "o.modo = 'automatico'", "o.postiz_post_id IS NOT NULL", "o.detalhe != ?"]
    params: list[object] = [RECIBO_STORY_CONFIRMADO]
    if marca_id_filtro is not None:
        clauses.append("o.marca_id = ?")
        params.append(marca_id_filtro)
    where = " AND ".join(clauses)

    with connect(cfg.db_path) as conn:
        ordens = conn.execute(
            f"""
            SELECT o.id, o.marca_id, o.rede_slug, o.postiz_post_id,
                   COALESCE(
                       o.publicada_em,
                       (SELECT MIN(a.quando) FROM auditoria_ordens a WHERE a.ordem_id = o.id AND a.status_novo = 'publicada'),
                       o.atualizado_em
                   ) AS publicada_ref
              FROM ordens_envio o
             WHERE {where}
             ORDER BY o.id ASC
            """,
            params,
        ).fetchall()

        janelas_ja_coletadas: set[tuple[int, int]] = {
            (int(r["ordem_id"]), int(r["janela_horas"]))
            for r in conn.execute(
                "SELECT DISTINCT ordem_id, janela_horas FROM metricas_posts"
            ).fetchall()
        }
        proximas = {
            int(r["ordem_id"]): _parse_utc(r["proxima_em"])
            for r in conn.execute("SELECT ordem_id, proxima_em FROM metricas_tentativas").fetchall()
        }

    ordens_verificadas = len(ordens)
    janelas_coletadas = 0
    metricas_gravadas = 0
    janelas_puladas_ja_coletadas = 0
    janelas_aguardando_tempo = 0
    ordens_em_espera = 0
    erros: list[dict[str, Any]] = []

    for row in ordens:
        ordem_id = int(row["id"])
        marca_id = int(row["marca_id"])
        rede_slug = str(row["rede_slug"])
        postiz_post_id = str(row["postiz_post_id"])
        pub_dt = _parse_utc(row["publicada_ref"])
        if pub_dt is None:
            continue
        horas_decorridas = (now_dt - pub_dt).total_seconds() / 3600.0

        vencidas: list[int] = []
        for janela in JANELAS_HORAS:
            if (ordem_id, janela) in janelas_ja_coletadas:
                janelas_puladas_ja_coletadas += 1
            elif horas_decorridas < janela:
                janelas_aguardando_tempo += 1
            else:
                vencidas.append(janela)
        if not vencidas or horas_decorridas > IDADE_MAXIMA_HORAS:
            continue
        proxima = proximas.get(ordem_id)
        if proxima is not None and proxima > now_dt:
            ordens_em_espera += 1
            continue

        # Uma consulta por post e por rodada, mesmo com as duas janelas vencidas: a cota da rede é da conta inteira.
        try:
            itens = extrair_metricas_nativas(
                publicador.consultar_metricas_post(postiz_post_id, dias=3 if vencidas == [24] else 7)
            )
        except PublicadorErro as exc:
            erros.append({"ordem_id": ordem_id, "janelas_horas": vencidas, "erro": str(exc)})
            _adiar_consulta(cfg, ordem_id, now_dt, str(exc))
            continue
        if not itens:
            _adiar_consulta(cfg, ordem_id, now_dt, "sem_dados")
            continue
        if ordem_id in proximas:
            with connect(cfg.db_path) as conn:
                conn.execute("DELETE FROM metricas_tentativas WHERE ordem_id = ?", (ordem_id,))

        origem_metrica = "meta_instagram" if postiz_post_id.startswith("meta-ig-post:") else "postiz"
        for janela in vencidas:
            inseridas_nesta_janela = 0
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                for m in itens:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO metricas_posts (
                            marca_id, ordem_id, rede_slug, janela_horas,
                            nome_metrica_nativa, valor, unidade, coletado_em, origem, bruto_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            marca_id,
                            ordem_id,
                            rede_slug,
                            janela,
                            m["nome_metrica_nativa"],
                            m["valor"],
                            m["unidade"],
                            agora_iso,
                            origem_metrica,
                            json.dumps(m["bruto"], ensure_ascii=False, sort_keys=True),
                        ),
                    )
                    if cur.rowcount == 1:
                        inseridas_nesta_janela += 1
            if inseridas_nesta_janela > 0:
                janelas_coletadas += 1
                metricas_gravadas += inseridas_nesta_janela
                janelas_ja_coletadas.add((ordem_id, janela))

    return {
        "ordens_verificadas": ordens_verificadas,
        "janelas_coletadas": janelas_coletadas,
        "metricas_gravadas": metricas_gravadas,
        "janelas_ja_coletadas": janelas_puladas_ja_coletadas,
        "janelas_aguardando_tempo": janelas_aguardando_tempo,
        "ordens_em_espera": ordens_em_espera,
        "erros": erros,
    }


def registrar_metrica_manual(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ordem_id: int,
    janela_horas: int,
    nome_metrica_nativa: str,
    valor: float | int | str,
    unidade: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra métrica nativa manualmente para publicação confirmada (ex.: Kwai/X manual assistido)."""
    if not sessao.pode_importar:
        raise MetricaAcessoNegadoErro("Permissão insuficiente para registrar métricas.")
    if janela_horas not in JANELAS_HORAS:
        raise MetricaErro("Janela de métrica inválida; use 24 ou 72 horas.")
    nome_limpo = (nome_metrica_nativa or "").strip()[:120]
    if not nome_limpo:
        raise MetricaErro("Informe o nome nativo da métrica exatamente como exibido na rede.")
    num = _normalizar_numero(valor)
    if num is None or num < 0:
        raise MetricaErro("Valor numérico da métrica inválido.")

    agora_iso = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ordem = conn.execute(
            "SELECT id, marca_id, rede_slug, status FROM ordens_envio WHERE id = ?",
            (int(ordem_id),),
        ).fetchone()
        if not ordem or not sessao.tem_marca(int(ordem["marca_id"])):
            raise MetricaAcessoNegadoErro("Ordem não encontrada ou fora do escopo da marca.")
        if ordem["status"] != "publicada":
            raise MetricaErro("Métricas só podem ser registradas para ordens com publicação confirmada.")
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO metricas_posts (
                marca_id, ordem_id, rede_slug, janela_horas,
                nome_metrica_nativa, valor, unidade, coletado_em, origem, bruto_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'manual', ?)
            """,
            (
                int(ordem["marca_id"]),
                int(ordem["id"]),
                str(ordem["rede_slug"]),
                int(janela_horas),
                nome_limpo,
                num,
                (unidade or "").strip()[:32],
                agora_iso,
                json.dumps({"registrado_por": sessao.username}, ensure_ascii=False),
            ),
        )
        row = conn.execute(
            """
            SELECT * FROM metricas_posts
             WHERE ordem_id = ? AND janela_horas = ? AND nome_metrica_nativa = ?
            """,
            (int(ordem["id"]), int(janela_horas), nome_limpo),
        ).fetchone()
        return {"metrica": dict(row), "idempotente": cur.rowcount == 0}


def listar_metricas_por_ordens(
    db_path: Path,
    ordem_ids: list[int],
) -> dict[int, dict[str, list[dict[str, Any]]]]:
    """Retorna métricas agrupadas por ordem_id e janela ('24h', '72h'), mantendo cada nome nativo separado."""
    if not ordem_ids:
        return {}
    placeholders = ",".join("?" for _ in ordem_ids)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT ordem_id, rede_slug, janela_horas, nome_metrica_nativa, valor, unidade, coletado_em, origem
              FROM metricas_posts
             WHERE ordem_id IN ({placeholders})
             ORDER BY ordem_id ASC, janela_horas ASC, nome_metrica_nativa COLLATE NOCASE ASC
            """,
            [int(i) for i in ordem_ids],
        ).fetchall()
    out: dict[int, dict[str, list[dict[str, Any]]]] = {
        int(oid): {"24h": [], "72h": []} for oid in ordem_ids
    }
    for r in rows:
        chave_janela = f"{int(r['janela_horas'])}h"
        if chave_janela not in out[int(r["ordem_id"])]:
            out[int(r["ordem_id"])][chave_janela] = []
        val_num = float(r["valor"])
        val_fmt = int(val_num) if val_num.is_integer() else val_num
        out[int(r["ordem_id"])][chave_janela].append(
            {
                "nome_metrica_nativa": r["nome_metrica_nativa"],
                "valor": val_fmt,
                "unidade": r["unidade"],
                "coletado_em": r["coletado_em"],
                "origem": r["origem"],
            }
        )
    return out


_PRIORIDADE_METRICA_RANKING = (
    "views",
    "video_views",
    "plays",
    "visualizacoes",
    "reach",
    "alcance",
    "impressions",
    "impressoes",
    "likes",
    "curtidas",
)


def _int_opcional_nao_negativo(valor: Any, campo: str) -> int | None:
    if valor is None or valor == "":
        return None
    num = _normalizar_numero(valor)
    if num is None or num < 0:
        raise MetricaErro(f"Valor inválido para {campo}.")
    return int(round(num))


def registrar_metrica_conta_diaria(
    cfg: AppConfig,
    sessao: SessaoAtiva | None,
    *,
    conta_id: int,
    data: str | None = None,
    seguidores: int | str | None = None,
    alcance_perfil: int | str | None = None,
    visitas_perfil: int | str | None = None,
    cliques_bio: int | str | None = None,
    origem: str = "manual",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra snapshot diário idempotente de perfil social (sem somar redes distintas)."""
    if sessao is not None and not sessao.pode_importar:
        raise MetricaAcessoNegadoErro("Permissão insuficiente para registrar métricas de conta.")

    hoje_iso = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date().isoformat()
    dia_str = (data or hoje_iso).strip()[:10]
    try:
        dt.date.fromisoformat(dia_str)
    except ValueError as exc:
        raise MetricaErro("Data inválida para métrica diária (use YYYY-MM-DD).") from exc

    seg_val = _int_opcional_nao_negativo(seguidores, "seguidores")
    alc_val = _int_opcional_nao_negativo(alcance_perfil, "alcance do perfil")
    vis_val = _int_opcional_nao_negativo(visitas_perfil, "visitas ao perfil")
    bio_val = _int_opcional_nao_negativo(cliques_bio, "cliques na bio")
    if seg_val is None and alc_val is None and vis_val is None and bio_val is None:
        raise MetricaErro("Informe ao menos um indicador diário da conta (seguidores, alcance, visitas ou cliques).")

    agora_iso = _iso_from_clock(clock)
    origem_limpa = (origem or "manual").strip()[:32] or "manual"

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conta = conn.execute(
            "SELECT id, marca_id, rede_slug, provedor, nome FROM contas_sociais WHERE id = ?",
            (int(conta_id),),
        ).fetchone()
        if not conta:
            raise MetricaErro("Conta social não encontrada.")
        marca_id = int(conta["marca_id"])
        if sessao is not None and not sessao.tem_marca(marca_id):
            raise MetricaAcessoNegadoErro("Conta social fora do escopo autorizado.")
        rede_slug = str(conta["rede_slug"] or conta["provedor"] or "rede").strip().lower()

        conn.execute(
            """
            INSERT INTO contas_metricas_diarias (
                marca_id, conta_id, rede_slug, data,
                seguidores, alcance_perfil, visitas_perfil, cliques_bio,
                origem, coletado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conta_id, data) DO UPDATE SET
                seguidores = COALESCE(excluded.seguidores, contas_metricas_diarias.seguidores),
                alcance_perfil = COALESCE(excluded.alcance_perfil, contas_metricas_diarias.alcance_perfil),
                visitas_perfil = COALESCE(excluded.visitas_perfil, contas_metricas_diarias.visitas_perfil),
                cliques_bio = COALESCE(excluded.cliques_bio, contas_metricas_diarias.cliques_bio),
                origem = excluded.origem,
                coletado_em = excluded.coletado_em
            """,
            (marca_id, int(conta["id"]), rede_slug, dia_str, seg_val, alc_val, vis_val, bio_val, origem_limpa, agora_iso),
        )
        row = conn.execute(
            "SELECT * FROM contas_metricas_diarias WHERE conta_id = ? AND data = ?",
            (int(conta["id"]), dia_str),
        ).fetchone()
    return dict(row)


def consultar_crescimento_contas_marca(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
) -> dict[str, Any]:
    """Consolida crescimento diário por conta e por rede social (NUNCA soma redes diferentes)."""
    from app.redes_catalogo import obter_rede

    with connect(db_path) as conn:
        contas = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, marca_id, rede_slug, provedor, nome, identificador_rede, ativa, desconectada
                  FROM contas_sociais
                 WHERE marca_id = ? AND ativa = 1
                 ORDER BY rede_slug ASC, nome COLLATE NOCASE ASC, id ASC
                """,
                (int(marca_id),),
            ).fetchall()
        ]
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT *
                  FROM contas_metricas_diarias
                 WHERE marca_id = ? AND data <= ?
                 ORDER BY conta_id ASC, data ASC
                """,
                (int(marca_id), fim),
            ).fetchall()
        ]

    if not rows:
        return {"tem_dados": False, "por_conta": [], "por_rede": []}

    conta_info = {int(c["id"]): c for c in contas}
    por_conta_rows: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        por_conta_rows.setdefault(int(r["conta_id"]), []).append(r)

    por_conta: list[dict[str, Any]] = []
    por_rede_acc: dict[str, dict[str, Any]] = {}

    for cid, serie in por_conta_rows.items():
        info = conta_info.get(cid)
        rede_slug = str((info["rede_slug"] if info else None) or serie[-1]["rede_slug"] or "rede")
        rede_obj = obter_rede(rede_slug)
        rede_nome = rede_obj["nome"] if rede_obj else rede_slug
        nome_conta = str((info["nome"] if info else "") or (info["identificador_rede"] if info else "") or rede_nome)

        no_periodo = [p for p in serie if str(p["data"]) >= inicio]
        com_seg = [p for p in serie if p["seguidores"] is not None]
        seg_atual = int(com_seg[-1]["seguidores"]) if com_seg else None

        # Base de comparação: último snapshot anterior ao início ou 1º snapshot dentro do período
        antes = [p for p in com_seg if str(p["data"]) < inicio]
        no_per_seg = [p for p in com_seg if str(p["data"]) >= inicio]
        base_seg = int(antes[-1]["seguidores"]) if antes else (int(no_per_seg[0]["seguidores"]) if len(no_per_seg) >= 2 else None)
        delta_seg = (seg_atual - base_seg) if (seg_atual is not None and base_seg is not None) else None

        alc_sum = sum(int(p["alcance_perfil"] or 0) for p in no_periodo)
        vis_sum = sum(int(p["visitas_perfil"] or 0) for p in no_periodo)
        bio_sum = sum(int(p["cliques_bio"] or 0) for p in no_periodo)

        item_conta = {
            "conta_id": cid,
            "conta_nome": nome_conta,
            "rede_slug": rede_slug,
            "rede_nome": rede_nome,
            "seguidores_atual": seg_atual,
            "delta_seguidores": delta_seg,
            "alcance_periodo": alc_sum,
            "visitas_periodo": vis_sum,
            "cliques_bio_periodo": bio_sum,
            "dias_periodo": len(no_periodo),
            "ultimo_data": str(serie[-1]["data"]),
        }
        por_conta.append(item_conta)

        acc = por_rede_acc.setdefault(
            rede_slug,
            {
                "rede_slug": rede_slug,
                "rede_nome": rede_nome,
                "contas_com_dados": 0,
                "seguidores_atual": 0,
                "tem_seguidores": False,
                "delta_seguidores": 0,
                "tem_delta": False,
                "alcance_periodo": 0,
                "visitas_periodo": 0,
                "cliques_bio_periodo": 0,
            },
        )
        acc["contas_com_dados"] += 1
        if seg_atual is not None:
            acc["seguidores_atual"] += seg_atual
            acc["tem_seguidores"] = True
        if delta_seg is not None:
            acc["delta_seguidores"] += delta_seg
            acc["tem_delta"] = True
        acc["alcance_periodo"] += alc_sum
        acc["visitas_periodo"] += vis_sum
        acc["cliques_bio_periodo"] += bio_sum

    por_rede = [
        {
            "rede_slug": v["rede_slug"],
            "rede_nome": v["rede_nome"],
            "contas_com_dados": v["contas_com_dados"],
            "seguidores_atual": v["seguidores_atual"] if v["tem_seguidores"] else None,
            "delta_seguidores": v["delta_seguidores"] if v["tem_delta"] else None,
            "alcance_periodo": v["alcance_periodo"],
            "visitas_periodo": v["visitas_periodo"],
            "cliques_bio_periodo": v["cliques_bio_periodo"],
        }
        for _, v in sorted(por_rede_acc.items())
    ]
    return {"tem_dados": True, "por_conta": por_conta, "por_rede": por_rede}


def consultar_ranking_criativos_organicos(
    db_path: Path,
    *,
    marca_id: int,
    inicio_utc: str,
    fim_utc: str,
    limite_por_rede: int = 5,
) -> list[dict[str, Any]]:
    """Rankeia criativos orgânicos publicados DENTRO de cada rede usando apenas a mesma métrica nativa."""
    from app.redes_catalogo import obter_rede

    lim = max(1, min(20, int(limite_por_rede or 5)))
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT o.id AS ordem_id, o.rede_slug, o.rede_url,
                   COALESCE(o.publicada_em, o.atualizado_em) AS publicada_ref,
                   p.id AS peca_id, p.codigo_peca, p.titulo AS peca_titulo, p.formato AS peca_formato,
                   l.id AS lote_id, l.codigo AS lote_codigo,
                   mp.janela_horas, mp.nome_metrica_nativa, mp.valor, mp.unidade
              FROM metricas_posts mp
              JOIN ordens_envio o ON o.id = mp.ordem_id
              JOIN lote_pecas p ON p.id = o.peca_id
              JOIN lotes l ON l.id = o.lote_id
             WHERE mp.marca_id = ?
               AND o.status = 'publicada'
               AND COALESCE(o.publicada_em, o.atualizado_em) >= ?
               AND COALESCE(o.publicada_em, o.atualizado_em) <= ?
             ORDER BY o.rede_slug ASC, mp.janela_horas DESC, mp.valor DESC
            """,
            (int(marca_id), inicio_utc, fim_utc),
        ).fetchall()

    if not rows:
        return []

    # Agrupa por rede -> ordem -> {(nome_metrica_lower): melhor_janela(72h > 24h)}
    por_rede_posts: dict[str, dict[int, dict[str, Any]]] = {}
    contagem_metricas_rede: dict[str, dict[str, str]] = {}
    freq_metricas_rede: dict[str, dict[str, int]] = {}

    for r in rows:
        rede = str(r["rede_slug"])
        oid = int(r["ordem_id"])
        m_orig = str(r["nome_metrica_nativa"])
        m_key = m_orig.strip().lower()
        janela = int(r["janela_horas"])
        val = float(r["valor"])

        posts_rede = por_rede_posts.setdefault(rede, {})
        post_entry = posts_rede.setdefault(
            oid,
            {
                "ordem_id": oid,
                "peca_id": int(r["peca_id"]),
                "codigo_peca": str(r["codigo_peca"]),
                "titulo": str(r["peca_titulo"]),
                "formato": str(r["peca_formato"] or ""),
                "lote_id": int(r["lote_id"]),
                "lote_codigo": str(r["lote_codigo"]),
                "rede_url": str(r["rede_url"] or ""),
                "publicada_ref": str(r["publicada_ref"] or ""),
                "metricas": {},
            },
        )
        atual_m = post_entry["metricas"].get(m_key)
        if atual_m is None or janela > atual_m["janela_horas"]:
            post_entry["metricas"][m_key] = {
                "nome_metrica_nativa": m_orig,
                "janela_horas": janela,
                "valor": int(val) if val.is_integer() else round(val, 2),
                "valor_num": val,
                "unidade": str(r["unidade"] or ""),
            }
            contagem_metricas_rede.setdefault(rede, {})[m_key] = m_orig

    for rede, posts in por_rede_posts.items():
        f_map = freq_metricas_rede.setdefault(rede, {})
        for post in posts.values():
            for mk in post["metricas"]:
                f_map[mk] = f_map.get(mk, 0) + 1

    out: list[dict[str, Any]] = []
    for rede in sorted(por_rede_posts.keys()):
        posts = por_rede_posts[rede]
        f_map = freq_metricas_rede[rede]
        escolhida_key = None
        for cand in _PRIORIDADE_METRICA_RANKING:
            if cand in f_map:
                escolhida_key = cand
                break
        if escolhida_key is None:
            escolhida_key = max(f_map.keys(), key=lambda k: (f_map[k], k))

        nome_exibido = contagem_metricas_rede[rede][escolhida_key]
        elegiveis = []
        for post in posts.values():
            m = post["metricas"].get(escolhida_key)
            if m is None:
                continue
            secundarias = [
                v for k, v in sorted(post["metricas"].items()) if k != escolhida_key
            ][:3]
            elegiveis.append(
                {
                    "ordem_id": post["ordem_id"],
                    "peca_id": post["peca_id"],
                    "codigo_peca": post["codigo_peca"],
                    "titulo": post["titulo"],
                    "formato": post["formato"],
                    "lote_id": post["lote_id"],
                    "lote_codigo": post["lote_codigo"],
                    "rede_url": post["rede_url"],
                    "nome_metrica_nativa": m["nome_metrica_nativa"],
                    "janela_horas": m["janela_horas"],
                    "valor": m["valor"],
                    "valor_num": m["valor_num"],
                    "unidade": m["unidade"],
                    "secundarias": secundarias,
                }
            )
        elegiveis.sort(key=lambda x: (-float(x["valor_num"]), int(x["ordem_id"])))
        rede_obj = obter_rede(rede)
        out.append(
            {
                "rede_slug": rede,
                "rede_nome": rede_obj["nome"] if rede_obj else rede,
                "metrica_referencia": nome_exibido,
                "itens": elegiveis[:lim],
            }
        )
    return out
