"""Inteligência Criativa de Mídia (Hook/Hold/ROAS), Pacing Mensal e retorno da mídia."""
from __future__ import annotations

import calendar
import datetime as dt
import re
from pathlib import Path
from typing import Any

from app.atribuicao_midia import consultar_midia_efetiva_marca
from app.auth import SessaoAtiva
from app.config import AppConfig
from app.db import connect, utc_now_iso


def normalizar_chave_criativo(raw_id: str | None, anuncio_nome: str | None, campanha_nome: str | None) -> str:
    cid = (raw_id or "").strip()
    if cid:
        return re.sub(r"[^A-Za-z0-9._-]+", "-", cid.lower()).strip("-")[:90] or "criativo"
    base = (anuncio_nome or campanha_nome or "criativo").strip().lower()
    # Remove sufixos comuns de conjunto/cópia (" - Copy", " #2") para consolidar o mesmo ativo criativo
    base = re.sub(r"\s*(?:-\s*(?:copy|copia|cópia|var\s*\d+)|#\d+)\s*$", "", base)
    return re.sub(r"[^a-z0-9._-]+", "-", base).strip("-")[:90] or "criativo"


def classificar_quadrante_criativo(
    *,
    hook_pct: float | None,
    hold_pct: float | None,
    roas: float | None,
    ctr_pct: float,
    cvr_pct: float,
    frequencia: float | None,
    impressoes: int,
) -> tuple[str, str]:
    """Retorna (codigo_acao, rotulo_curto) autoexplicativo estilo Motion."""
    if frequencia is not None and frequencia >= 3.3 and ctr_pct < 1.2:
        return ("fadiga", "Fadiga · pausar variação")
    if hook_pct is not None:
        if hook_pct < 24.0 and ((roas is not None and roas >= 2.2) or cvr_pct >= 2.5):
            return ("trocar_hook", "Trocar 3s iniciais")
        if hook_pct >= 28.0 and hold_pct is not None and hold_pct < 18.0:
            return ("encurtar_meio", "Encurtar meio do vídeo")
        if hook_pct >= 28.0 and (hold_pct is None or hold_pct >= 20.0) and cvr_pct < 1.0 and impressoes >= 800:
            return ("ajustar_lp", "Ajustar página / oferta")
        if hook_pct >= 28.0 and ((roas is not None and roas >= 2.8) or cvr_pct >= 3.0):
            return ("escalar", "Escalar campeão")
    if roas is not None and roas >= 3.0:
        return ("escalar", "Escalar campeão")
    if impressoes >= 1000 and ctr_pct < 0.8:
        return ("trocar_hook", "Renovar abertura / thumb")
    return ("em_teste", "Em observação")


def consultar_inteligencia_criativa(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    visao_midia: str = "produto",
) -> dict[str, Any]:
    """Consolida performance cross-campanha por ativo criativo com Hook 3s, Hold 15s e quadrante SVG."""
    rows = consultar_midia_efetiva_marca(
        db_path,
        marca_id=int(marca_id),
        inicio=inicio,
        fim=fim,
        visao_midia=visao_midia,
    )

    por_criativo: dict[str, dict[str, Any]] = {}
    for r in rows:
        anuncio = str(r["anuncio_nome"] or "").strip()
        camp = str(r["campanha_nome"] or "").strip()
        chave = normalizar_chave_criativo(r["criativo_chave"], anuncio, camp)
        slot = por_criativo.setdefault(
            chave,
            {
                "chave": chave,
                "nome": anuncio or camp or chave,
                "angulo": str(r["angulo_criativo"] or ""),
                "formato": str(r["formato_criativo"] or ""),
                "conjuntos": set(),
                "plataformas": set(),
                "investimento_centavos": 0,
                "receita_centavos": 0,
                "tem_receita": False,
                "conversoes": 0.0,
                "cliques": 0,
                "impressoes": 0,
                "views_3s": 0,
                "thruplays_15s": 0,
                "freq_soma_pond": 0.0,
                "freq_imp": 0,
            },
        )
        slot["plataformas"].add(str(r["plataforma"]))
        if r["conjunto_nome"]:
            slot["conjuntos"].add(str(r["conjunto_nome"]))
        imp = int(r["impressoes"] or 0)
        slot["investimento_centavos"] += int(r["investimento_centavos"] or 0)
        if r["receita_centavos"] is not None:
            slot["receita_centavos"] += int(r["receita_centavos"])
            slot["tem_receita"] = True
        slot["conversoes"] += float(r["conversoes"] or 0.0)
        slot["cliques"] += int(r["cliques"] or 0)
        slot["impressoes"] += imp
        slot["views_3s"] += int(r["video_views_3s"] or 0)
        slot["thruplays_15s"] += int(r["thruplays_15s"] or 0)
        if r["frequencia"] is not None and imp > 0:
            slot["freq_soma_pond"] += float(r["frequencia"]) * imp
            slot["freq_imp"] += imp

    criativos: list[dict[str, Any]] = []
    max_inv = max((v["investimento_centavos"] for v in por_criativo.values()), default=1) or 1
    for slot in por_criativo.values():
        inv_c = slot["investimento_centavos"]
        imp = slot["impressoes"]
        cli = slot["cliques"]
        conv = slot["conversoes"]
        v3 = slot["views_3s"]
        v15 = slot["thruplays_15s"]
        hook_pct = round((v3 / imp) * 100.0, 1) if (imp > 0 and v3 > 0) else None
        hold_pct = round((v15 / v3) * 100.0, 1) if (v3 > 0 and v15 > 0) else None
        ctr_pct = round((cli / imp) * 100.0, 2) if imp > 0 else 0.0
        cvr_pct = round((conv / cli) * 100.0, 2) if cli > 0 else 0.0
        roas = round(slot["receita_centavos"] / inv_c, 2) if (inv_c > 0 and slot["tem_receita"]) else None
        cpa = round((inv_c / 100.0) / conv, 2) if conv > 0 else None
        freq = round(slot["freq_soma_pond"] / slot["freq_imp"], 2) if slot["freq_imp"] > 0 else None
        acao_cod, acao_lbl = classificar_quadrante_criativo(
            hook_pct=hook_pct,
            hold_pct=hold_pct,
            roas=roas,
            ctr_pct=ctr_pct,
            cvr_pct=cvr_pct,
            frequencia=freq,
            impressoes=imp,
        )
        # Coordenadas SVG pré-calculadas (520x200) para quadrante Hook/CTR x ROAS/CVR
        eixo_x_val = hook_pct if hook_pct is not None else min(ctr_pct * 12.0, 60.0)
        eixo_y_val = roas if roas is not None else min(cvr_pct, 8.0)
        x_svg = int(round(48 + min(max(eixo_x_val, 0.0), 60.0) / 60.0 * 444))
        y_svg = int(round(172 - min(max(eixo_y_val, 0.0), 6.0) / 6.0 * 144))
        r_svg = int(round(6 + (inv_c / max_inv) * 10))
        criativos.append(
            {
                "chave": slot["chave"],
                "nome": slot["nome"],
                "angulo": slot["angulo"],
                "formato": slot["formato"],
                "conjuntos_count": max(1, len(slot["conjuntos"])),
                "plataformas": sorted(slot["plataformas"]),
                "investimento_reais": round(inv_c / 100.0, 2),
                "investimento_centavos": inv_c,
                "roas": roas,
                "cpa_reais": cpa,
                "ctr_pct": ctr_pct,
                "cvr_pct": cvr_pct,
                "hook_rate_pct": hook_pct,
                "hold_rate_pct": hold_pct,
                "frequencia": freq,
                "acao_codigo": acao_cod,
                "acao_rotulo": acao_lbl,
                "x_svg": x_svg,
                "y_svg": y_svg,
                "r_svg": r_svg,
            }
        )

    criativos.sort(key=lambda x: x["investimento_centavos"], reverse=True)
    return {
        "tem_criativos": bool(criativos),
        "tem_video_hooks": any(c["hook_rate_pct"] is not None for c in criativos),
        "itens": criativos[:16],
    }


def salvar_orcamento_mensal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    mes_ref: str,
    plataforma: str = "todas",
    orcamento_reais: float,
    teto_cpa_reais: float | None = None,
    roas_minimo: float | None = None,
) -> dict[str, Any]:
    if not sessao.pode_editar:
        raise PermissionError("Seu perfil permite apenas leitura.")
    if not re.fullmatch(r"\d{4}-\d{2}", (mes_ref or "").strip()):
        raise ValueError("Mês de referência inválido (use AAAA-MM).")
    plat = (plataforma or "todas").strip().lower()
    if plat not in ("todas", "meta_ads", "google_ads", "tiktok_ads"):
        raise ValueError("Plataforma de orçamento inválida.")
    orc_cents = max(0, int(round(float(orcamento_reais or 0.0) * 100)))
    cpa_cents = int(round(float(teto_cpa_reais) * 100)) if (teto_cpa_reais is not None and teto_cpa_reais > 0) else None
    roas_min = round(float(roas_minimo), 2) if (roas_minimo is not None and roas_minimo > 0) else None

    with connect(cfg.db_path) as conn:
        marca = conn.execute("SELECT id, slug FROM marcas WHERE slug = ? AND ativa = 1", (marca_slug.strip(),)).fetchone()
        if not marca or int(marca["id"]) not in sessao.marca_ids:
            raise PermissionError("Marca não encontrada ou fora do seu escopo.")
        agora = utc_now_iso()
        conn.execute(
            """
            INSERT INTO trafego_orcamentos_mensais (
                marca_id, mes_ref, plataforma, orcamento_centavos, teto_cpa_centavos, roas_minimo,
                atualizado_por_username, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(marca_id, mes_ref, plataforma) DO UPDATE SET
                orcamento_centavos = excluded.orcamento_centavos,
                teto_cpa_centavos = excluded.teto_cpa_centavos,
                roas_minimo = excluded.roas_minimo,
                atualizado_por_username = excluded.atualizado_por_username,
                atualizado_em = excluded.atualizado_em
            """,
            (int(marca["id"]), mes_ref.strip(), plat, orc_cents, cpa_cents, roas_min, sessao.username, agora),
        )
    return {"ok": True, "mes_ref": mes_ref.strip(), "orcamento_reais": round(orc_cents / 100.0, 2)}


def consultar_pacing_orcamento(
    db_path: Path,
    *,
    marca_id: int,
    data_ref: dt.date,
    visao_midia: str = "produto",
) -> dict[str, Any]:
    """Compara gasto acumulado no mês de referência contra o ritmo pró-rata ideal."""
    mes_ref = data_ref.strftime("%Y-%m")
    dias_mes = calendar.monthrange(data_ref.year, data_ref.month)[1]
    dia_atual = max(1, min(data_ref.day, dias_mes))
    ini_mes = f"{mes_ref}-01"
    fim_mes = f"{mes_ref}-{dias_mes:02d}"

    with connect(db_path) as conn:
        orc_row = conn.execute(
            """
            SELECT * FROM trafego_orcamentos_mensais
             WHERE marca_id = ? AND mes_ref = ?
             ORDER BY CASE WHEN plataforma = 'todas' THEN 0 ELSE 1 END, id DESC LIMIT 1
            """,
            (int(marca_id), mes_ref),
        ).fetchone()

    linhas_mes = consultar_midia_efetiva_marca(
        db_path,
        marca_id=int(marca_id),
        inicio=ini_mes,
        fim=fim_mes,
        visao_midia=visao_midia,
    )
    gasto_c = sum(int(r.get("investimento_centavos") or 0) for r in linhas_mes)
    conv_m = float(sum(float(r.get("conversoes") or 0.0) for r in linhas_mes))
    rec_c = sum(int(r.get("receita_centavos") or 0) for r in linhas_mes if r.get("receita_centavos") is not None)
    projecao_c = int(round((gasto_c / dia_atual) * dias_mes)) if gasto_c > 0 else 0

    if not orc_row or int(orc_row["orcamento_centavos"] or 0) <= 0:
        return {
            "configurado": False,
            "mes_ref": mes_ref,
            "dia_atual": dia_atual,
            "dias_mes": dias_mes,
            "gasto_acumulado_reais": round(gasto_c / 100.0, 2),
            "projecao_mes_reais": round(projecao_c / 100.0, 2),
        }

    meta_c = int(orc_row["orcamento_centavos"])
    ideal_hoje_c = int(round(meta_c * (dia_atual / dias_mes)))
    pct_usado = round((gasto_c / meta_c) * 100.0, 1) if meta_c > 0 else 0.0
    pct_ideal = round((dia_atual / dias_mes) * 100.0, 1)
    desvio_pct = round(((gasto_c - ideal_hoje_c) / ideal_hoje_c) * 100.0, 1) if ideal_hoje_c > 0 else 0.0
    if desvio_pct > 15.0:
        status = "estouro"
        rotulo = "Acima do ritmo"
    elif desvio_pct < -20.0:
        status = "sub_entrega"
        rotulo = "Abaixo do ritmo"
    else:
        status = "no_ritmo"
        rotulo = "No ritmo"

    teto_cpa_c = orc_row["teto_cpa_centavos"]
    cpa_atual = round((gasto_c / 100.0) / conv_m, 2) if conv_m > 0 else None
    alerta_cpa = bool(teto_cpa_c and cpa_atual is not None and cpa_atual > (teto_cpa_c / 100.0))

    return {
        "configurado": True,
        "mes_ref": mes_ref,
        "dia_atual": dia_atual,
        "dias_mes": dias_mes,
        "orcamento_reais": round(meta_c / 100.0, 2),
        "gasto_acumulado_reais": round(gasto_c / 100.0, 2),
        "ideal_hoje_reais": round(ideal_hoje_c / 100.0, 2),
        "projecao_mes_reais": round(projecao_c / 100.0, 2),
        "pct_usado": min(pct_usado, 100.0),
        "pct_ideal": min(pct_ideal, 100.0),
        "desvio_pct": desvio_pct,
        "status": status,
        "status_rotulo": rotulo,
        "teto_cpa_reais": round(teto_cpa_c / 100.0, 2) if teto_cpa_c else None,
        "roas_minimo": orc_row["roas_minimo"],
        "alerta_cpa": alerta_cpa,
        "barra_usado_w": int(round(min(pct_usado, 100.0) * 4.0)),
        "marcador_ideal_x": int(round(min(pct_ideal, 100.0) * 4.0)),
    }


def consultar_mer_e_winner_booster(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    visao_midia: str = "produto",
) -> dict[str, Any]:
    """Calcula o retorno reportado pela mídia (receita ÷ investimento) e identifica posts orgânicos campeões p/ impulsionar."""
    linhas_midia = consultar_midia_efetiva_marca(
        db_path,
        marca_id=int(marca_id),
        inicio=inicio,
        fim=fim,
        visao_midia=visao_midia,
    )
    inv_c = sum(int(r.get("investimento_centavos") or 0) for r in linhas_midia)
    rec_ads_c = max(0, sum(int(r.get("receita_centavos") or 0) for r in linhas_midia if r.get("receita_centavos") is not None))

    with connect(db_path) as conn:
        org_rows = conn.execute(
            """
            SELECT o.id AS ordem_id, o.rede_slug, o.rede_url, p.codigo_peca, p.titulo, p.formato,
                   SUM(CASE WHEN lower(mp.nome_metrica_nativa) IN ('views', 'visualizacoes', 'impressions', 'reach', 'alcance') THEN mp.valor ELSE 0 END) AS views,
                   SUM(
                       CASE
                           WHEN lower(mp.nome_metrica_nativa) IN ('saves', 'salvamentos', 'shares', 'compartilhamentos') THEN mp.valor * 5
                           WHEN lower(mp.nome_metrica_nativa) IN ('comments', 'comentarios') THEN mp.valor * 3
                           ELSE mp.valor
                       END
                   ) AS eng_score
              FROM ordens_envio o
              JOIN lote_pecas p ON p.id = o.peca_id
              JOIN metricas_posts mp ON mp.ordem_id = o.id
             WHERE o.marca_id = ? AND o.status = 'publicada'
             GROUP BY o.id
             ORDER BY eng_score DESC, views DESC
             LIMIT 20
            """,
            (int(marca_id),),
        ).fetchall()

    mer = round(rec_ads_c / inv_c, 2) if (inv_c > 0 and rec_ads_c > 0) else None

    winners: list[dict[str, Any]] = []
    if org_rows:
        scores = sorted(int(r["eng_score"] or 0) for r in org_rows)
        mediana = max(1, scores[len(scores) // 2])
        for r in org_rows[:4]:
            sc = int(r["eng_score"] or 0)
            mult = round(sc / mediana, 1)
            if sc > 0 and (mult >= 1.6 or len(org_rows) <= 2):
                winners.append(
                    {
                        "codigo_peca": r["codigo_peca"],
                        "titulo": r["titulo"],
                        "rede_slug": r["rede_slug"],
                        "rede_url": r["rede_url"],
                        "views": int(r["views"] or 0),
                        "multiplicador": mult,
                    }
                )

    return {
        "mer": mer,
        "receita_caixa_reais": round(rec_ads_c / 100.0, 2),
        "investimento_total_reais": round(inv_c / 100.0, 2),
        "fonte_receita": "midia_reportada" if rec_ads_c > 0 else "sem_receita",
        "winners_organicos": winners,
    }

