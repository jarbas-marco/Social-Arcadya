"""Gestão e análise de Tráfego (UTMs, Mídia Paga e Aquisição Web) do social-arcadya.

Inspirado nas melhores práticas de OpenAdsReport, Dub e Plausible/Umami:
- Governança determinística de links rastreáveis (UTMs) vinculáveis a lotes e peças da marca.
- Importação auditável com SHA-256 e recibo imutável para Mídia Paga (Meta Ads, Google Ads,
  TikTok Ads, LinkedIn Ads) e Web Analytics (GA4, Plausible, Umami, Cloudflare).
- Fronteira metodológica explícita: plataformas de anúncios têm janelas próprias de atribuição
  e nunca somam conversões com sessões web como se fossem vendas únicas.
- Diagnósticos acionáveis com 'Por quê?' e próxima ação: Fadiga Criativa, Desperdício de Verba
  (termos/conjuntos zero-conversão), Candidatos de Escala e Quebra Pós-Clique no funil.
"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import re
import sqlite3
import time
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app import meta_vigencia, titularidade_canais
from app.atribuicao_midia import (
    ROTULO_MARCA_FORA_ESCOPO,
    ROTULO_SEM_PRODUTO,
    VISOES_MIDIA_VALIDAS,
    consultar_conta_central_meta,
    consultar_midia_efetiva_marca,
    marca_tem_midia_atribuida,
    normalizar_campanha_id_midia,
    normalizar_conta_id_midia,
    obter_ultima_data_midia_marca,
)
from app.auth import SessaoAtiva, listar_marcas_usuario
from app.config import AppConfig
from app.db import connect
from app.inteligencia_midia import (
    consultar_inteligencia_criativa,
    consultar_mer_e_winner_booster,
    consultar_pacing_orcamento,
    normalizar_chave_criativo,
)
from app.lotes import PECA_APROVADA_SQL
from app.marcas import obter_marca_por_slug

MAX_TRAFEGO_BYTES = 10 * 1024 * 1024

PLATAFORMAS_MIDIA: dict[str, str] = {
    "meta_ads": "Meta Ads",
    "google_ads": "Google Ads",
    "tiktok_ads": "TikTok Ads",
    "linkedin_ads": "LinkedIn Ads",
}

CANAIS_WEB_LABELS: dict[str, str] = {
    "pago": "Tráfego pago",
    "organico": "Busca orgânica",
    "ia": "Assistentes de IA",
    "social_organico": "Social orgânico",
    "direto": "Direto",
    "referencia": "Referência",
    "email": "E-mail",
    "outros": "Outros canais",
}

NOTA_FRONTEIRA_TRAFEGO = (
    "Cada plataforma de mídia paga (Meta, Google, TikTok, LinkedIn) aplica sua própria janela "
    "de atribuição; conversões reportadas por anúncios e sessões de Web Analytics medem etapas "
    "distintas da jornada e nunca devem ser somadas como clientes únicos."
)

_UTM_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
_CODIGO_UTM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
_FREQUENCIA_FADIGA = 2.5
_QUEDA_CTR_FADIGA_PCT = -15.0
_ALTA_CPA_FADIGA_PCT = 20.0


class TrafegoErro(ValueError):
    """Erro de validação ou operação no módulo de tráfego."""


class TrafegoAcessoNegadoErro(TrafegoErro):
    """Usuário sem acesso à marca solicitada."""


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _slugify_utm(valor: str, *, campo: str, obrigatorio: bool = True) -> str:
    bruto = (valor or "").strip()
    if not bruto:
        if obrigatorio:
            raise TrafegoErro(f"Parâmetro '{campo}' é obrigatório.")
        return ""
    norm = unicodedata.normalize("NFKD", bruto)
    ascii_str = norm.encode("ascii", "ignore").decode("ascii").lower()
    limpo = re.sub(r"[^a-z0-9._-]+", "-", ascii_str).strip("-._")
    limpo = re.sub(r"-{2,}", "-", limpo)[:100]
    if not limpo or not _UTM_TOKEN_RE.fullmatch(limpo):
        raise TrafegoErro(f"Parâmetro '{campo}' inválido após normalização: '{bruto}'.")
    return limpo


def validar_url_destino(raw: str) -> str:
    url = (raw or "").strip()
    if not url or len(url) > 2000:
        raise TrafegoErro("URL de destino inválida (informe um endereço completo até 2000 caracteres).")
    try:
        sp = urlsplit(url)
    except ValueError as exc:
        raise TrafegoErro("URL de destino malformada.") from exc
    if sp.scheme.lower() not in ("https", "http"):
        raise TrafegoErro("URL de destino deve iniciar com https:// (ou http://).")
    if not sp.netloc or sp.username or sp.password:
        raise TrafegoErro("URL de destino deve conter domínio válido e nenhuma credencial embutida.")
    host = (sp.hostname or "").strip().lower()
    if not host or ("." not in host and host != "localhost"):
        raise TrafegoErro("Domínio de destino inválido.")
    path = sp.path or "/"
    return urlunsplit((sp.scheme.lower(), sp.netloc, path, sp.query, sp.fragment))


def construir_url_utm(
    url_destino: str,
    *,
    utm_source: str,
    utm_medium: str,
    utm_campaign: str,
    utm_content: str = "",
    utm_term: str = "",
) -> tuple[str, dict[str, str]]:
    """Normaliza os parâmetros UTM e devolve (url_final, utms_normalizados)."""
    base = validar_url_destino(url_destino)
    utms = {
        "utm_source": _slugify_utm(utm_source, campo="utm_source", obrigatorio=True),
        "utm_medium": _slugify_utm(utm_medium, campo="utm_medium", obrigatorio=True),
        "utm_campaign": _slugify_utm(utm_campaign, campo="utm_campaign", obrigatorio=True),
        "utm_content": _slugify_utm(utm_content, campo="utm_content", obrigatorio=False),
        "utm_term": _slugify_utm(utm_term, campo="utm_term", obrigatorio=False),
    }
    sp = urlsplit(base)
    preservados = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ]
    novos = [(k, v) for k, v in utms.items() if v]
    query_final = urlencode(preservados + novos)
    url_final = urlunsplit((sp.scheme, sp.netloc, sp.path, query_final, sp.fragment))
    return url_final, utms


def criar_link_utm(
    db_path: Path,
    *,
    marca_id: int,
    nome: str,
    url_destino: str,
    utm_source: str,
    utm_medium: str,
    utm_campaign: str,
    utm_content: str = "",
    utm_term: str = "",
    codigo: str = "",
    lote_id: int | None = None,
    peca_id: int | None = None,
    username: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra um link UTM governado no catálogo da marca."""
    nome_limpo = (nome or "").strip()
    if not nome_limpo or len(nome_limpo) > 140:
        raise TrafegoErro("Informe um nome curto para identificar o link (até 140 caracteres).")

    url_final, utms = construir_url_utm(
        url_destino,
        utm_source=utm_source,
        utm_medium=utm_medium,
        utm_campaign=utm_campaign,
        utm_content=utm_content,
        utm_term=utm_term,
    )

    if codigo.strip():
        cod = _slugify_utm(codigo, campo="codigo", obrigatorio=True)[:64].replace(".", "-").replace("_", "-")
    else:
        base_cod = f"{utms['utm_source']}-{utms['utm_medium']}-{utms['utm_campaign']}"
        if utms["utm_content"]:
            base_cod += f"-{utms['utm_content']}"
        cod = re.sub(r"[^a-z0-9-]+", "-", base_cod).strip("-")[:56] or "link-utm"

    if len(cod) < 2:
        cod = f"{cod}-1"
    if not _CODIGO_UTM_RE.fullmatch(cod):
        raise TrafegoErro(f"Código do link UTM inválido: '{cod}'.")

    agora = _iso_from_clock(clock)
    with connect(db_path) as conn:
        if lote_id is not None:
            row_lote = conn.execute(
                "SELECT id FROM lotes WHERE id = ? AND marca_id = ?",
                (int(lote_id), int(marca_id)),
            ).fetchone()
            if not row_lote:
                raise TrafegoErro("Lote informado não pertence a esta marca.")
        if peca_id is not None:
            row_peca = conn.execute(
                """
                SELECT p.id, l.id AS lote_real_id
                  FROM lote_pecas p
                  JOIN lote_revisoes r ON r.id = p.revisao_id
                  JOIN lotes l ON l.id = r.lote_id
                 WHERE p.id = ? AND l.marca_id = ?
                """,
                (int(peca_id), int(marca_id)),
            ).fetchone()
            if not row_peca:
                raise TrafegoErro("Peça informada não pertence a esta marca.")
            if lote_id is None:
                lote_id = int(row_peca["lote_real_id"])

        existente = conn.execute(
            """SELECT 1 FROM trafego_links_utm WHERE codigo = ?
               UNION ALL SELECT 1 FROM trafego_codigos_aposentados WHERE codigo = ?""",
            (cod, cod),
        ).fetchone()
        if existente:
            sufixo = hashlib.sha256(f"{marca_id}:{url_final}:{agora}".encode("utf-8")).hexdigest()[:6]
            cod = f"{cod[:55]}-{sufixo}"

        cur = conn.execute(
            """
            INSERT INTO trafego_links_utm (
                marca_id, codigo, nome, url_destino,
                utm_source, utm_medium, utm_campaign, utm_content, utm_term,
                url_final, lote_id, peca_id, criado_por_username, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(marca_id),
                cod,
                nome_limpo,
                validar_url_destino(url_destino),
                utms["utm_source"],
                utms["utm_medium"],
                utms["utm_campaign"],
                utms["utm_content"],
                utms["utm_term"],
                url_final,
                int(lote_id) if lote_id is not None else None,
                int(peca_id) if peca_id is not None else None,
                username or "cli",
                agora,
            ),
        )
        novo_id = int(cur.lastrowid)

    return {
        "id": novo_id,
        "marca_id": int(marca_id),
        "codigo": cod,
        "caminho_curto": f"/ir/{cod}",
        "cliques_humanos": 0,
        "cliques_bots": 0,
        "nome": nome_limpo,
        "url_final": url_final,
        **utms,
        "lote_id": lote_id,
        "peca_id": peca_id,
        "criado_em": agora,
    }


def remover_link_utm(
    db_path: Path, *, marca_id: int, link_id: int, clock: Callable[[], float] = time.time
) -> bool:
    """Remove o link e aposenta o código. Link citado num post aprovado fica: tirá-lo mudaria o que recebeu ok."""
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute(
            "SELECT codigo FROM trafego_links_utm WHERE id = ? AND marca_id = ?", (int(link_id), int(marca_id))
        ).fetchone()
        if not link:
            return False
        citado = re.compile(rf"/ir/(?:[a-z0-9-]+/)?{re.escape(link['codigo'])}(?![a-z0-9-])", re.IGNORECASE)
        aprovadas = conn.execute(
            f"""SELECT p.legendas_json, p.primeiro_comentario
                  FROM lotes l JOIN lote_revisoes r ON r.id = l.revisao_atual_id
                  JOIN lote_pecas p ON p.revisao_id = r.id
                 WHERE l.marca_id = ? AND {PECA_APROVADA_SQL}""",
            (int(marca_id),),
        ).fetchall()
        if any(citado.search(f"{p['legendas_json']} {p['primeiro_comentario']}") for p in aprovadas):
            raise TrafegoErro("Este link está num post aprovado. Para trocar o destino, mude o post e aprove de novo.")
        conn.execute(
            "INSERT OR IGNORE INTO trafego_codigos_aposentados (codigo, aposentado_em) VALUES (?, ?)",
            (link["codigo"], _iso_from_clock(clock)),
        )
        return conn.execute("DELETE FROM trafego_links_utm WHERE id = ?", (int(link_id),)).rowcount > 0


_BOT_UA_TOKENS = (
    "bot",
    "spider",
    "crawler",
    "preview",
    "whatsapp",
    "facebookexternalhit",
    "facebot",
    "twitterbot",
    "linkedinbot",
    "slackbot",
    "discordbot",
    "telegrambot",
    "headlesschrome",
    "lighthouse",
    "pagespeed",
    "curl/",
    "wget/",
    "python-requests",
    "python-urllib",
    "go-http-client",
)


def classificar_clique_bot(user_agent: str | None) -> bool:
    """Classifica robôs/previews apenas em memória (Zero-PII: nunca persiste User-Agent ou IP)."""
    ua = (user_agent or "").strip().lower()
    if not ua:
        return True
    return any(tok in ua for tok in _BOT_UA_TOKENS)


def resolver_e_contar_clique_curto(
    db_path: Path,
    *,
    codigo: str,
    marca_slug: str | None = None,
    user_agent: str = "",
    registrar_clique: bool = True,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """Resolve /ir/<codigo> -> url_final e incrementa contador diário agregado Zero-PII."""
    cod = (codigo or "").strip().lower()
    if not cod or len(cod) > 72 or not _CODIGO_UTM_RE.fullmatch(cod):
        return None

    params: list[Any] = [cod]
    filtro_marca = ""
    if marca_slug:
        filtro_marca = " AND m.slug = ?"
        params.append(marca_slug.strip().lower())

    hoje_utc = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date().isoformat()
    agora_iso = _iso_from_clock(clock)
    eh_bot = classificar_clique_bot(user_agent)

    with connect(db_path) as conn:
        row = conn.execute(
            f"""
            SELECT u.id, u.marca_id, u.codigo, u.url_final, m.slug AS marca_slug
              FROM trafego_links_utm u
              JOIN marcas m ON m.id = u.marca_id
             WHERE m.ativa = 1 AND u.codigo = ? {filtro_marca}
             ORDER BY u.id DESC
             LIMIT 1
            """,
            params,
        ).fetchone()
        if not row:
            return None
        destino = str(row["url_final"] or "").strip()
        parsed = urlsplit(destino)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            return None

        if registrar_clique:
            hum_inc = 0 if eh_bot else 1
            bot_inc = 1 if eh_bot else 0
            conn.execute(
                """
                INSERT INTO trafego_cliques_diarios (link_id, marca_id, data, humanos, bots, atualizado_em)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(link_id, data) DO UPDATE SET
                    humanos = trafego_cliques_diarios.humanos + excluded.humanos,
                    bots = trafego_cliques_diarios.bots + excluded.bots,
                    atualizado_em = excluded.atualizado_em
                """,
                (int(row["id"]), int(row["marca_id"]), hoje_utc, hum_inc, bot_inc, agora_iso),
            )

    return {
        "link_id": int(row["id"]),
        "marca_id": int(row["marca_id"]),
        "marca_slug": str(row["marca_slug"]),
        "codigo": str(row["codigo"]),
        "url_final": destino,
        "eh_bot": eh_bot,
    }


def listar_links_utm(db_path: Path, *, marca_id: int, limite: int = 100) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT u.*,
                   l.codigo AS lote_codigo, l.nome AS lote_nome,
                   p.codigo_peca, p.titulo AS peca_titulo,
                   COALESCE((SELECT SUM(cd.humanos) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_humanos,
                   COALESCE((SELECT SUM(cd.bots) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_bots
              FROM trafego_links_utm u
              LEFT JOIN lotes l ON l.id = u.lote_id
              LEFT JOIN lote_pecas p ON p.id = u.peca_id
             WHERE u.marca_id = ?
             ORDER BY u.id DESC
             LIMIT ?
            """,
            (int(marca_id), int(limite)),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["cliques_humanos"] = int(d.get("cliques_humanos") or 0)
        d["cliques_bots"] = int(d.get("cliques_bots") or 0)
        d["cliques_total"] = d["cliques_humanos"] + d["cliques_bots"]
        d["caminho_curto"] = f"/ir/{d['codigo']}"
        out.append(d)
    return out


# --- Parsers de datas, moedas e CSV/JSON ---


def _parse_data_flex(raw: Any) -> dt.date:
    s = str(raw if raw is not None else "").strip()
    if not s:
        raise TrafegoErro("Linha sem data informada.")
    s_curta = s[:10]
    try:
        return dt.date.fromisoformat(s_curta)
    except ValueError:
        pass
    m_br = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m_br:
        return dt.date(int(m_br.group(3)), int(m_br.group(2)), int(m_br.group(1)))
    raise TrafegoErro(f"Data inválida no relatório de tráfego: '{s}' (use YYYY-MM-DD ou DD/MM/YYYY).")


def _limpar_numero_str(raw: Any) -> str:
    s = str(raw if raw is not None else "").strip()
    if not s or s in ("-", "–", "—", "null", "None", "N/A", "n/a"):
        return ""
    s = re.sub(r"[R$US€£%\s]", "", s, flags=re.IGNORECASE)
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        partes = s.split(",")
        if len(partes) == 2 and len(partes[1]) <= 4:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    return s


def _parse_centavos(raw: Any, *, obrigatorio: bool = False) -> int | None:
    limpo = _limpar_numero_str(raw)
    if not limpo:
        if obrigatorio:
            return 0
        return None
    try:
        dec = Decimal(limpo)
    except InvalidOperation as exc:
        raise TrafegoErro(f"Valor monetário inválido: '{raw}'.") from exc
    if dec < 0:
        raise TrafegoErro(f"Valor monetário negativo não permitido: '{raw}'.")
    return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_float(raw: Any, *, default: float | None = 0.0) -> float | None:
    limpo = _limpar_numero_str(raw)
    if not limpo:
        return default
    try:
        val = float(limpo)
    except ValueError as exc:
        raise TrafegoErro(f"Número inválido: '{raw}'.") from exc
    if val < 0:
        raise TrafegoErro(f"Número negativo não permitido: '{raw}'.")
    return val


def _parse_int(raw: Any, *, default: int = 0) -> int:
    val = _parse_float(raw, default=float(default))
    return int(round(val or 0.0))


def _normalizar_chave_col(col: str) -> str:
    norm = unicodedata.normalize("NFKD", (col or "").strip())
    ascii_str = norm.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "_", ascii_str).strip("_")


def _ler_registros_tabular(raw: bytes) -> list[dict[str, Any]]:
    if not raw:
        raise TrafegoErro("Arquivo de tráfego vazio.")
    if len(raw) > MAX_TRAFEGO_BYTES:
        raise TrafegoErro("Arquivo excede o limite de 10 MiB.")
    try:
        texto = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise TrafegoErro("Arquivo deve estar codificado em UTF-8.") from exc

    stripped = texto.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise TrafegoErro("JSON de tráfego inválido.") from exc
        if isinstance(obj, dict):
            linhas = obj.get("rows") or obj.get("linhas") or obj.get("data") or obj.get("items")
            if not isinstance(linhas, list):
                raise TrafegoErro("Objeto JSON deve conter lista em 'linhas' ou 'rows'.")
        elif isinstance(obj, list):
            linhas = obj
        else:
            raise TrafegoErro("Formato JSON de tráfego não suportado.")
        out: list[dict[str, Any]] = []
        for item in linhas:
            if isinstance(item, dict):
                out.append({_normalizar_chave_col(str(k)): v for k, v in item.items()})
        if not out:
            raise TrafegoErro("JSON de tráfego não contém registros válidos.")
        return out

    linhas_txt = [ln for ln in texto.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(linhas_txt) < 2:
        raise TrafegoErro("CSV de tráfego sem linhas de dados.")
    amostra = "\n".join(linhas_txt[:5])
    delim = ";" if amostra.count(";") > amostra.count(",") else ","
    reader = csv.DictReader(io.StringIO("\n".join(linhas_txt)), delimiter=delim)
    if not reader.fieldnames:
        raise TrafegoErro("CSV sem cabeçalho.")
    out = []
    for row in reader:
        norm_row = {_normalizar_chave_col(k): v for k, v in row.items() if k is not None}
        if any(str(v or "").strip() for v in norm_row.values()):
            out.append(norm_row)
    if not out:
        raise TrafegoErro("CSV não contém linhas válidas.")
    return out


def _primeiro_campo(row: dict[str, Any], candidatos: tuple[str, ...], default: Any = "") -> Any:
    for c in candidatos:
        if c in row and str(row[c] if row[c] is not None else "").strip() != "":
            return row[c]
    return default


def parse_midia_paga_bytes(raw: bytes, *, plataforma: str) -> dict[str, Any]:
    """Interpreta CSV ou JSON de mídia paga (campanhas/anúncios e termos de busca)."""
    plat = (plataforma or "").strip().lower()
    if plat not in PLATAFORMAS_MIDIA:
        raise TrafegoErro(f"Plataforma inválida: '{plataforma}'.")

    registros = _ler_registros_tabular(raw)
    campanhas: list[dict[str, Any]] = []
    termos: list[dict[str, Any]] = []
    datas: list[dt.date] = []

    for row in registros:
        raw_data = _primeiro_campo(
            row,
            (
                "data",
                "date",
                "day",
                "dia",
                "reporting_starts",
                "inicio_dos_relatorios",
                "date_start",
            ),
        )
        dia = _parse_data_flex(raw_data)
        datas.append(dia)

        campanha_nome = str(
            _primeiro_campo(
                row,
                ("campanha", "campaign_name", "campaign", "nome_da_campanha", "campanha_nome"),
                "Campanha geral",
            )
        ).strip()[:180]
        conjunto_nome = str(
            _primeiro_campo(
                row,
                ("conjunto", "adset_name", "ad_group_name", "ad_group", "grupo_de_anuncios", "conjunto_de_anuncios"),
                "",
            )
        ).strip()[:180]
        anuncio_nome = str(
            _primeiro_campo(
                row,
                ("anuncio", "ad_name", "ad", "criativo", "nome_do_anuncio"),
                "",
            )
        ).strip()[:180]
        conta_id = normalizar_conta_id_midia(
            plat,
            str(_primeiro_campo(row, ("conta_id", "account_id", "conta", "account_name"), plat)),
        )
        id_declarado = str(_primeiro_campo(row, ("campanha_id", "campaign_id"), "")).strip()
        conta_declarada = str(_primeiro_campo(row, ("conta_id", "account_id", "conta"), "")).strip()
        if id_declarado:
            campanha_id = normalizar_campanha_id_midia(id_declarado)
        else:
            agrupador = _slugify_utm(campanha_nome, campo="campanha", obrigatorio=False) or "campanha"
            campanha_id = normalizar_campanha_id_midia(("sem-id:" if plat == "meta_ads" else "") + agrupador)
        utm_campaign = str(_primeiro_campo(row, ("utm_campaign",), "")).strip().lower()[:100]

        inv_raw = _primeiro_campo(
            row,
            (
                "investimento",
                "investimento_reais",
                "custo_reais",
                "spend",
                "cost",
                "custo",
                "amount_spent",
                "amount_spent_brl",
                "valor_usado",
                "valor_usado_brl",
                "valor_gasto",
            ),
            "0",
        )
        rec_raw = _primeiro_campo(
            row,
            (
                "receita",
                "receita_reais",
                "revenue",
                "conversion_value",
                "conversions_value",
                "purchase_roas_value",
                "valor_de_conversao",
                "valor_conversao",
            ),
            "",
        )
        conv_raw = _primeiro_campo(
            row,
            ("conversoes", "conversions", "results", "resultados", "leads", "compras", "purchases"),
            "0",
        )
        cli_raw = _primeiro_campo(
            row,
            ("cliques", "clicks", "link_clicks", "cliques_no_link", "all_clicks"),
            "0",
        )
        imp_raw = _primeiro_campo(
            row,
            ("impressoes", "impressions"),
            "0",
        )
        freq_raw = _primeiro_campo(row, ("frequencia", "frequency"), "")
        termo_raw = str(
            _primeiro_campo(row, ("termo", "search_term", "termo_de_pesquisa", "termo_pesquisa", "query"), "")
        ).strip()

        inv_cent = _parse_centavos(inv_raw, obrigatorio=True) or 0
        rec_cent = _parse_centavos(rec_raw, obrigatorio=False)
        conversoes = _parse_float(conv_raw, default=0.0) or 0.0
        cliques = _parse_int(cli_raw, default=0)
        impressoes = _parse_int(imp_raw, default=0)
        frequencia = _parse_float(freq_raw, default=None)

        if termo_raw:
            termos.append(
                {
                    "conta_id": conta_id,
                    "data": dia.isoformat(),
                    "campanha_nome": campanha_nome,
                    "termo": termo_raw[:200],
                    "investimento_centavos": inv_cent,
                    "conversoes": conversoes,
                    "cliques": cliques,
                    "impressoes": impressoes,
                }
            )
        else:
            campanhas.append(
                {
                    "conta_id": conta_id,
                    "data": dia.isoformat(),
                    "campanha_id": campanha_id,
                    "id_meta_explicito": int(bool(id_declarado and len(id_declarado) <= 100 and conta_declarada and meta_vigencia.conta_real(conta_id))) if plat == "meta_ads" else None,
                    "campanha_nome": campanha_nome,
                    "conjunto_nome": conjunto_nome,
                    "anuncio_nome": anuncio_nome,
                    "utm_campaign": utm_campaign,
                    "investimento_centavos": inv_cent,
                    "receita_centavos": rec_cent,
                    "conversoes": conversoes,
                    "cliques": cliques,
                    "impressoes": impressoes,
                    "frequencia": frequencia,
                    "video_views_3s": _parse_int(
                        _primeiro_campo(row, ("video_views_3s", "views_3s", "three_second_video_views", "3s_views", "plays_3s"), "0"),
                        default=0,
                    ),
                    "thruplays_15s": _parse_int(
                        _primeiro_campo(row, ("thruplays_15s", "thruplays", "views_15s", "video_p100_watched", "retencao_15s"), "0"),
                        default=0,
                    ),
                    "criativo_chave": normalizar_chave_criativo(
                        str(_primeiro_campo(row, ("criativo_id", "ad_creative_id", "creative_id", "criativo_chave"), "")),
                        anuncio_nome,
                        campanha_nome,
                    ),
                    "formato_criativo": str(_primeiro_campo(row, ("formato_criativo", "creative_format", "formato"), "")).strip()[:40],
                    "angulo_criativo": str(_primeiro_campo(row, ("angulo_criativo", "hook_angle", "angulo"), "")).strip()[:60],
                }
            )

    if not campanhas and not termos:
        raise TrafegoErro("Nenhum registro de campanha ou termo de busca encontrado.")

    return {
        "plataforma": plat,
        "inicio": min(datas).isoformat(),
        "fim": max(datas).isoformat(),
        "campanhas": campanhas,
        "termos": termos,
    }


def _classificar_canal_web(canal_raw: str, source: str, medium: str) -> str:
    c = (canal_raw or "").strip().lower()
    m = (medium or "").strip().lower()
    s = (source or "").strip().lower()
    if c in CANAIS_WEB_LABELS:
        return c
    if any(t in c or t in m for t in ("cpc", "ppc", "paid", "ads", "pago", "display", "cpm")):
        return "pago"
    if m == "ia":
        return "ia"
    if "email" in c or "email" in m or "newsletter" in m:
        return "email"
    if ("organic" in c and "social" not in c) or m == "organic" or (s in ("google", "bing", "duckduckgo") and not m):
        return "organico"
    if any(
        t in c or t in m or t in s
        for t in ("social", "instagram", "tiktok", "facebook", "linkedin", "youtube", "threads", "reels", "stories", "bio")
    ):
        return "social_organico"
    if c in ("direct", "direto", "(direct)") or (s in ("(direct)", "direct", "(direto)", "") and m in ("(none)", "none", "(nenhum)", "")):
        return "direto"
    if "referral" in c or "referencia" in c or m == "referral":
        return "referencia"
    return "outros"


def parse_web_analytics_bytes(raw: bytes) -> dict[str, Any]:
    """Interpreta CSV/JSON de tráfego web (GA4, Plausible, Umami, Cloudflare)."""
    registros = _ler_registros_tabular(raw)
    linhas: list[dict[str, Any]] = []
    datas: list[dt.date] = []

    for row in registros:
        raw_data = _primeiro_campo(row, ("data", "date", "day", "dia"))
        dia = _parse_data_flex(raw_data)
        datas.append(dia)

        utm_source = str(_primeiro_campo(row, ("utm_source", "source", "origem", "session_source"), "(direto)")).strip().lower()[:100]
        utm_medium = str(_primeiro_campo(row, ("utm_medium", "medium", "midia", "session_medium"), "(nenhum)")).strip().lower()[:100]
        utm_campaign = str(_primeiro_campo(row, ("utm_campaign", "campaign", "campanha", "session_campaign_name"), "")).strip().lower()[:100]
        canal_raw = str(_primeiro_campo(row, ("canal", "channel", "session_default_channel_group"), "")).strip()
        canal = _classificar_canal_web(canal_raw, utm_source, utm_medium)
        pagina = str(
            _primeiro_campo(row, ("pagina_destino", "landing_page", "page", "pagina", "entry_page", "url"), "/")
        ).strip()[:260] or "/"

        sessoes = _parse_int(_primeiro_campo(row, ("sessoes", "sessions", "visits", "visitas", "visitors"), "0"))
        usuarios = _parse_int(_primeiro_campo(row, ("usuarios", "users", "total_users", "unique_visitors"), str(sessoes)))
        conversoes = _parse_float(_primeiro_campo(row, ("conversoes", "conversions", "key_events", "goals", "leads"), "0"), default=0.0) or 0.0
        rej_raw = _primeiro_campo(row, ("rejeicao_pct", "bounce_rate", "taxa_de_rejeicao"), "")
        rejeicao = _parse_float(rej_raw, default=None)
        if rejeicao is not None and 0 < rejeicao <= 1.0 and "%" not in str(rej_raw):
            rejeicao = round(rejeicao * 100.0, 2)

        linhas.append(
            {
                "data": dia.isoformat(),
                "canal": canal,
                "utm_source": utm_source,
                "utm_medium": utm_medium,
                "utm_campaign": utm_campaign,
                "pagina_destino": pagina,
                "sessoes": sessoes,
                "usuarios": usuarios,
                "conversoes": conversoes,
                "rejeicao_pct": rejeicao,
            }
        )

    return {
        "inicio": min(datas).isoformat(),
        "fim": max(datas).isoformat(),
        "linhas": linhas,
    }


def importar_trafego(
    cfg: AppConfig,
    *,
    marca_slug: str,
    tipo: str,
    plataforma: str,
    arquivo_bytes: bytes,
    moeda: str = "BRL",
    usuario_id: int | None = None,
    username: str = "",
    clock: Callable[[], float] = time.time,
    permitir_vazio: bool = False,
    periodo_vazio: tuple[str, str] | None = None,
    snapshot_meta: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    """Importa de forma idempotente e auditável um relatório de Mídia Paga ou Web Analytics."""
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"]:
        raise TrafegoErro("Marca não encontrada ou inativa.")
    marca_id = int(marca["id"])

    tipo_limpo = (tipo or "").strip().lower()
    if tipo_limpo not in ("midia_paga", "web_analytics"):
        raise TrafegoErro("Tipo de importação inválido (use 'midia_paga' ou 'web_analytics').")

    moeda_limpa = (moeda or "BRL").strip().upper()[:6]
    if not re.fullmatch(r"[A-Z]{3}", moeda_limpa):
        moeda_limpa = "BRL"

    sem_veiculacao = False
    if tipo_limpo == "midia_paga":
        plat_cand = (plataforma or "").strip().lower()
        if plat_cand not in PLATAFORMAS_MIDIA:
            raise TrafegoErro(f"Plataforma inválida: '{plataforma}'.")
        if permitir_vazio:
            try:
                parsed = parse_midia_paga_bytes(arquivo_bytes, plataforma=plat_cand)
            except TrafegoErro:
                try:
                    obj_vazio = json.loads(arquivo_bytes.decode("utf-8-sig"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise TrafegoErro("Payload vazio de mídia paga inválido.") from exc
                rows_v = obj_vazio.get("rows") if isinstance(obj_vazio, dict) else None
                if not isinstance(rows_v, list) or len(rows_v) != 0 or not periodo_vazio:
                    raise TrafegoErro("Nenhum registro de campanha ou termo de busca encontrado.")
                d_ini_v = _parse_data_flex(periodo_vazio[0]).isoformat()
                d_fim_v = _parse_data_flex(periodo_vazio[1]).isoformat()
                parsed = {
                    "plataforma": plat_cand,
                    "inicio": d_ini_v,
                    "fim": d_fim_v,
                    "campanhas": [],
                    "termos": [],
                }
                sem_veiculacao = True
        else:
            parsed = parse_midia_paga_bytes(arquivo_bytes, plataforma=plat_cand)
        plat_final = parsed["plataforma"]
    else:
        parsed = parse_web_analytics_bytes(arquivo_bytes)
        plat_final = "web_geral"

    sha = hashlib.sha256(arquivo_bytes).hexdigest()
    inicio = parsed["inicio"]
    fim = parsed["fim"]
    agora = _iso_from_clock(clock)

    pares_meta = set()
    if plat_final == "meta_ads":
        pares_meta = {(c["conta_id"], c["data"]) for c in parsed.get("campanhas", [])}
        if snapshot_meta:
            try:
                intervalo = meta_vigencia.cobertura(*snapshot_meta)
            except ValueError as exc:
                raise TrafegoErro(str(exc)) from exc
            if not pares_meta.issubset(intervalo):
                raise TrafegoErro("A Meta retornou dados fora da conta ou do período solicitado.")
            pares_meta = intervalo
            inicio, fim = snapshot_meta[1:]
    with connect(cfg.db_path) as conn:
        contas_canal = {r["conta_id"] for r in parsed.get("campanhas", []) + parsed.get("termos", [])
                        if titularidade_canais.chave(plat_final, r["conta_id"])}
        if pares_meta or contas_canal:
            conn.execute("BEGIN IMMEDIATE")
        for conta in sorted(contas_canal):
            if not titularidade_canais.permitido(conn, plat_final, conta, marca_id,
                                                 config_dir=cfg.config_dir,
                                                 marca_central=cfg.marca_central, registrar=True):
                raise TrafegoErro("Conta de anúncios com vínculo ou histórico em outra origem; importe na marca dona.")
        if pares_meta:
            for conta in {c for c, _ in pares_meta}:
                if not meta_vigencia.pode_usar(conn, marca_id, conta):
                    raise TrafegoErro("Conta Meta com vínculo ou histórico em outra marca. Concilie na origem.")
        ja = conn.execute(
            """
            SELECT id, recibo, inicio, fim
              FROM trafego_revisoes
             WHERE marca_id = ? AND tipo = ? AND plataforma = ? AND sha256 = ?
            """,
            (marca_id, tipo_limpo, plat_final, sha),
        ).fetchone()
        if ja:
            meta_vigencia.marcar_vigencia(conn, marca_id, int(ja["id"]), pares_meta)
            return {
                "idempotente": True,
                "revisao_id": int(ja["id"]),
                "recibo": str(ja["recibo"]),
                "tipo": tipo_limpo,
                "plataforma": plat_final,
                "inicio": str(ja["inicio"]),
                "fim": str(ja["fim"]),
            }

        recibo = f"trf-{plat_final}-{inicio}_{fim}-{sha[:10]}"
        meta = {
            "moeda": moeda_limpa,
            "campanhas_linhas": len(parsed.get("campanhas", [])),
            "termos_linhas": len(parsed.get("termos", [])),
            "web_linhas": len(parsed.get("linhas", [])),
            "sem_veiculacao": bool(sem_veiculacao),
        }
        cur = conn.execute(
            """
            INSERT INTO trafego_revisoes (
                marca_id, recibo, tipo, plataforma, moeda,
                inicio, fim, sha256, arquivo, metadados_json,
                importado_por_usuario_id, importado_por_username, importado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                marca_id,
                recibo,
                tipo_limpo,
                plat_final,
                moeda_limpa,
                inicio,
                fim,
                sha,
                sqlite3.Binary(arquivo_bytes),
                json.dumps(meta, ensure_ascii=False, sort_keys=True),
                usuario_id,
                username or "cli",
                agora,
            ),
        )
        rev_id = int(cur.lastrowid)

        if tipo_limpo == "midia_paga":
            if parsed["campanhas"]:
                conn.executemany(
                    """
                    INSERT INTO trafego_midia_diaria (
                        revisao_id, marca_id, plataforma, conta_id, data,
                        campanha_id, campanha_nome, conjunto_nome, anuncio_nome, utm_campaign,
                        investimento_centavos, receita_centavos, conversoes, cliques, impressoes, frequencia,
                        criativo_chave, video_views_3s, thruplays_15s, formato_criativo, angulo_criativo, id_meta_explicito
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rev_id,
                            marca_id,
                            plat_final,
                            c["conta_id"],
                            c["data"],
                            c["campanha_id"],
                            c["campanha_nome"],
                            c["conjunto_nome"],
                            c["anuncio_nome"],
                            c["utm_campaign"],
                            c["investimento_centavos"],
                            c["receita_centavos"],
                            c["conversoes"],
                            c["cliques"],
                            c["impressoes"],
                            c["frequencia"],
                            c.get("criativo_chave") or "",
                            int(c.get("video_views_3s") or 0),
                            int(c.get("thruplays_15s") or 0),
                            c.get("formato_criativo") or "",
                            c.get("angulo_criativo") or "",
                            c["id_meta_explicito"],
                        )
                        for c in parsed["campanhas"]
                    ],
                )
            if parsed["termos"]:
                conn.executemany(
                    """
                    INSERT INTO trafego_termos_busca (
                        revisao_id, marca_id, plataforma, data,
                        campanha_nome, termo, investimento_centavos, conversoes, cliques, impressoes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rev_id,
                            marca_id,
                            plat_final,
                            t["data"],
                            t["campanha_nome"],
                            t["termo"],
                            t["investimento_centavos"],
                            t["conversoes"],
                            t["cliques"],
                            t["impressoes"],
                        )
                        for t in parsed["termos"]
                    ],
                )
        else:
            if parsed["linhas"]:
                conn.executemany(
                    """
                    INSERT INTO trafego_web_diario (
                        revisao_id, marca_id, data, canal,
                        utm_source, utm_medium, utm_campaign, pagina_destino,
                        sessoes, usuarios, conversoes, rejeicao_pct
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            rev_id,
                            marca_id,
                            w["data"],
                            w["canal"],
                            w["utm_source"],
                            w["utm_medium"],
                            w["utm_campaign"],
                            w["pagina_destino"],
                            w["sessoes"],
                            w["usuarios"],
                            w["conversoes"],
                            w["rejeicao_pct"],
                        )
                        for w in parsed["linhas"]
                    ],
                )

        meta_vigencia.marcar_vigencia(conn, marca_id, rev_id, pares_meta)

    return {
        "idempotente": False,
        "revisao_id": rev_id,
        "recibo": recibo,
        "tipo": tipo_limpo,
        "plataforma": plat_final,
        "inicio": inicio,
        "fim": fim,
    }


# --- Cálculos determinísticos de KPIs, Deltas e Diagnósticos ---


def _calcular_metricas_midia(linhas: list[dict[str, Any]]) -> dict[str, Any]:
    inv_cent = sum(int(r["investimento_centavos"] or 0) for r in linhas)
    tem_receita = any(r["receita_centavos"] is not None for r in linhas)
    rec_cent = sum(int(r["receita_centavos"] or 0) for r in linhas) if tem_receita else None
    conversoes = sum(float(r["conversoes"] or 0.0) for r in linhas)
    cliques = sum(int(r["cliques"] or 0) for r in linhas)
    impressoes = sum(int(r["impressoes"] or 0) for r in linhas)

    inv_reais = round(inv_cent / 100.0, 2)
    rec_reais = round(rec_cent / 100.0, 2) if rec_cent is not None else None

    roas = round(rec_cent / inv_cent, 2) if (rec_cent is not None and inv_cent > 0) else None
    cpa = round((inv_cent / 100.0) / conversoes, 2) if conversoes > 0 else None
    cpc = round((inv_cent / 100.0) / cliques, 2) if cliques > 0 else None
    cpm = round(((inv_cent / 100.0) / impressoes) * 1000.0, 2) if impressoes > 0 else None
    ctr = round((cliques / impressoes) * 100.0, 2) if impressoes > 0 else 0.0
    cvr = round((conversoes / cliques) * 100.0, 2) if cliques > 0 else 0.0

    freqs = [
        (float(r["frequencia"]), max(1, int(r["impressoes"] or 1)))
        for r in linhas
        if r.get("frequencia") is not None
    ]
    freq_pond = (
        round(sum(f * w for f, w in freqs) / sum(w for _, w in freqs), 2)
        if freqs
        else None
    )

    return {
        "investimento_centavos": inv_cent,
        "investimento_reais": inv_reais,
        "receita_centavos": rec_cent,
        "receita_reais": rec_reais,
        "conversoes": round(conversoes, 2),
        "cliques": cliques,
        "impressoes": impressoes,
        "roas": roas,
        "cpa_reais": cpa,
        "cpc_reais": cpc,
        "cpm_reais": cpm,
        "ctr_pct": ctr,
        "cvr_pct": cvr,
        "frequencia_media": freq_pond,
    }


def _delta_pct(atual: float | int | None, anterior: float | int | None) -> float | None:
    if atual is None or anterior is None or float(anterior) == 0.0:
        return None
    return round(((float(atual) - float(anterior)) / float(anterior)) * 100.0, 1)


def _fmt_brl(valor_reais: float | None) -> str:
    if valor_reais is None:
        return "—"
    inteiro, frac = f"{valor_reais:,.2f}".split(".")
    inteiro_br = inteiro.replace(",", ".")
    return f"R$ {inteiro_br},{frac}"


def _consultar_midia_vigente(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    plataforma: str | None = None,
    visao_midia: str = "produto",
) -> list[dict[str, Any]]:
    plat = plataforma if (plataforma and plataforma in PLATAFORMAS_MIDIA) else None
    return consultar_midia_efetiva_marca(
        db_path,
        marca_id=int(marca_id),
        inicio=inicio,
        fim=fim,
        plataforma=plat,
        visao_midia=visao_midia,
    )


def _consultar_termos_vigentes(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
    plataforma: str | None = None,
) -> list[dict[str, Any]]:
    params: list[Any] = [marca_id, inicio, fim]
    filtro_plat = ""
    if plataforma and plataforma in PLATAFORMAS_MIDIA:
        filtro_plat = " AND t.plataforma = ?"
        params.append(plataforma)

    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            WITH max_rev AS (
                SELECT plataforma, data, MAX(revisao_id) AS rev_id
                  FROM trafego_termos_busca t
                 WHERE t.marca_id = ? AND t.data >= ? AND t.data <= ? {filtro_plat}
                 GROUP BY plataforma, data
            )
            SELECT t.*
              FROM trafego_termos_busca t
              JOIN max_rev mr
                ON mr.plataforma = t.plataforma
               AND mr.data = t.data
               AND mr.rev_id = t.revisao_id
             WHERE t.marca_id = ?
             ORDER BY t.investimento_centavos DESC, t.id ASC
            """,
            [*params, marca_id],
        ).fetchall()
    return [dict(r) for r in rows]


def _consultar_web_vigente(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            WITH max_rev AS (
                SELECT data, MAX(revisao_id) AS rev_id
                  FROM trafego_web_diario
                 WHERE marca_id = ? AND data >= ? AND data <= ?
                 GROUP BY data
            )
            SELECT w.*
              FROM trafego_web_diario w
              JOIN max_rev mr
                ON mr.data = w.data
               AND mr.rev_id = w.revisao_id
             WHERE w.marca_id = ?
             ORDER BY w.data ASC, w.id ASC
            """,
            (marca_id, inicio, fim, marca_id),
        ).fetchall()
    return [dict(r) for r in rows]


def _derivar_diagnosticos_trafego(
    *,
    cur_midia: dict[str, Any],
    prev_midia: dict[str, Any],
    campanhas_comparadas: list[dict[str, Any]],
    termos_desperdicio: list[dict[str, Any]],
    total_termos_centavos: int,
    resumo_web: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Gera (diagnosticos_prioritarios, candidatos_escala) determinísticos com 'por_que' e 'acao'."""
    alertas: list[dict[str, Any]] = []
    escalas: list[dict[str, Any]] = []

    for camp in campanhas_comparadas:
        freq = camp.get("frequencia_media")
        ctr_delta = camp.get("delta_ctr_pct")
        cpa_delta = camp.get("delta_cpa_pct")
        inv = camp["investimento_reais"]
        if inv <= 0:
            continue

        sinais: list[str] = []
        if freq is not None and freq > _FREQUENCIA_FADIGA:
            sinais.append(f"frequência em {freq:.1f}x")
        if ctr_delta is not None and ctr_delta <= _QUEDA_CTR_FADIGA_PCT:
            sinais.append(f"CTR caiu {abs(ctr_delta):.0f}%")
        if cpa_delta is not None and cpa_delta >= _ALTA_CPA_FADIGA_PCT:
            sinais.append(f"CPA subiu {cpa_delta:.0f}%")

        if freq is not None and freq > _FREQUENCIA_FADIGA and len(sinais) >= 2:
            alertas.append(
                {
                    "codigo": "fadiga_criativa",
                    "severidade": "alta" if inv >= 200 else "media",
                    "titulo": f"Fadiga criativa em '{camp['campanha_nome']}'",
                    "por_que": (
                        f"Investimento de {_fmt_brl(inv)} no período com {', '.join(sinais)} "
                        "em relação à janela anterior — sinal clássico de saturação da audiência."
                    ),
                    "acao": "Substituir o anúncio por uma nova peça aprovada na seção Lotes ou expandir o público antes de manter a verba.",
                }
            )
        elif (
            camp["conversoes"] >= 2
            and (freq is None or freq <= 2.2)
            and (ctr_delta is None or ctr_delta >= -5.0)
            and (camp["roas"] is None or camp["roas"] >= 2.0)
        ):
            escalas.append(camp)

    if termos_desperdicio:
        gasto_desp_cent = sum(int(t["investimento_centavos"]) for t in termos_desperdicio)
        gasto_desp_reais = round(gasto_desp_cent / 100.0, 2)
        pct_desp = round((gasto_desp_cent / total_termos_centavos) * 100.0, 1) if total_termos_centavos > 0 else 0.0
        exemplos = ", ".join(f"'{t['termo']}'" for t in termos_desperdicio[:3])
        if gasto_desp_reais > 0:
            alertas.append(
                {
                    "codigo": "desperdicio_termos",
                    "severidade": "alta" if pct_desp >= 25.0 or gasto_desp_reais >= 150.0 else "media",
                    "titulo": f"{_fmt_brl(gasto_desp_reais)} gastos em termos de busca com zero conversões",
                    "por_que": (
                        f"{'1 termo consumiu' if len(termos_desperdicio) == 1 else str(len(termos_desperdicio)) + ' termos consumiram'} {pct_desp:.0f}% da verba analisada "
                        f"sem gerar nenhum resultado (principais: {exemplos})."
                    ),
                    "acao": "Negativar os termos sem intenção de compra na conta de busca e concentrar orçamento nas buscas que convertem.",
                }
            )

    if cur_midia["investimento_reais"] > 0 and cur_midia["roas"] is not None and cur_midia["roas"] < 1.0:
        alertas.append(
            {
                "codigo": "roas_abaixo_1",
                "severidade": "alta",
                "titulo": f"Retorno sobre anúncios abaixo do custo ({cur_midia['roas']:.2f}x)",
                "por_que": (
                    f"Foram investidos {_fmt_brl(cur_midia['investimento_reais'])} para "
                    f"{_fmt_brl(cur_midia['receita_reais'])} de receita atribuída no período."
                ),
                "acao": "Pausar imediatamente as campanhas sem retorno e revisar oferta e público antes de novo aporte.",
            }
        )

    d_inv = _delta_pct(cur_midia["investimento_reais"], prev_midia["investimento_reais"])
    d_conv = _delta_pct(cur_midia["conversoes"], prev_midia["conversoes"])
    if d_inv is not None and d_conv is not None and d_inv > 10.0 and d_conv < -10.0:
        alertas.append(
            {
                "codigo": "gasto_sobe_conversao_cai",
                "severidade": "alta",
                "titulo": "Investimento subiu, mas as conversões caíram",
                "por_que": (
                    f"O gasto cresceu {d_inv:.0f}% enquanto as conversões recuaram {abs(d_conv):.0f}% "
                    "frente ao período anterior equivalente."
                ),
                "acao": "Travar aumentos de orçamento nas campanhas que puxaram o gasto extra até recuperar a taxa de conversão.",
            }
        )

    cliques_pagos = int(cur_midia["cliques"])
    sessoes_pagas = int(resumo_web.get("sessoes_pagas", 0))
    if cliques_pagos >= 50 and sessoes_pagas > 0:
        taxa_chegada = round((sessoes_pagas / cliques_pagos) * 100.0, 1)
        if taxa_chegada < 65.0:
            alertas.append(
                {
                    "codigo": "perda_clique_sessao",
                    "severidade": "media",
                    "titulo": f"Perda pós-clique: apenas {taxa_chegada:.0f}% dos cliques viraram sessão",
                    "por_que": (
                        f"As plataformas registraram {cliques_pagos} cliques, mas apenas {sessoes_pagas} "
                        "sessões pagas chegaram ao site no mesmo intervalo."
                    ),
                    "acao": "Verificar tempo de carregamento no celular, redirecionamentos que removem parâmetros UTM e funcionamento do analytics na landing page.",
                }
            )

    if cliques_pagos >= 80 and cur_midia["cvr_pct"] < 1.0:
        alertas.append(
            {
                "codigo": "baixa_conversao_pos_clique",
                "severidade": "media",
                "titulo": f"Vazamento após o clique (conversão em {cur_midia['cvr_pct']:.2f}%)",
                "por_que": (
                    f"De {cliques_pagos} cliques pagos, apenas {cur_midia['conversoes']:g} converteram — "
                    "o anúncio atrai atenção, mas a página de destino não conclui a promessa."
                ),
                "acao": "Alinhar o título principal da landing page à promessa exata do anúncio e testar o evento de conversão no formulário/checkout.",
            }
        )

    ordem_sev = {"alta": 0, "media": 1, "baixa": 2}
    alertas.sort(key=lambda item: ordem_sev.get(item["severidade"], 9))
    escalas.sort(
        key=lambda c: (
            (c["roas"] or 0.0),
            (c["conversoes"] / max(1.0, c["investimento_reais"])),
        ),
        reverse=True,
    )
    return alertas, escalas[:5]


def _resolver_janela(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str | None,
    fim: str | None,
    clock: Callable[[], float],
) -> tuple[dt.date, dt.date, dt.date, dt.date]:
    if inicio and fim:
        try:
            d_ini = dt.date.fromisoformat(inicio)
            d_fim = dt.date.fromisoformat(fim)
        except ValueError as exc:
            raise TrafegoErro("Período inválido: use datas YYYY-MM-DD.") from exc
        if d_fim < d_ini:
            raise TrafegoErro("Data final anterior à data inicial.")
        if (d_fim - d_ini).days > 366:
            raise TrafegoErro("Intervalo máximo permitido por consulta é de 366 dias.")
    else:
        max_midia = obter_ultima_data_midia_marca(db_path, marca_id=marca_id)
        with connect(db_path) as conn:
            row_web = conn.execute(
                "SELECT MAX(data) AS d FROM trafego_web_diario WHERE marca_id = ?",
                (marca_id,),
            ).fetchone()
        max_web = str(row_web["d"]) if (row_web and row_web["d"]) else None
        candidatas = [d for d in (max_midia, max_web) if d]
        if candidatas:
            d_fim = dt.date.fromisoformat(max(candidatas))
        else:
            d_fim = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date()
        d_ini = d_fim - dt.timedelta(days=27)

    dias = (d_fim - d_ini).days + 1
    prev_fim = d_ini - dt.timedelta(days=1)
    prev_ini = prev_fim - dt.timedelta(days=dias - 1)
    return d_ini, d_fim, prev_ini, prev_fim


def consultar_painel_trafego(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    inicio: str | None = None,
    fim: str | None = None,
    plataforma: str | None = None,
    visao_midia: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Consolida o painel completo de Tráfego da marca autorizada."""
    marcas = listar_marcas_usuario(cfg.db_path, sessao.usuario_id)
    if not marcas:
        if marca_slug:
            raise TrafegoAcessoNegadoErro("Marca não autorizada.")
        return {
            "marca": None,
            "marcas": [],
            "tem_dados": False,
            "visao_midia": "produto",
            "conta_central": {"eh_dona": False, "tem_recebidas": False, "por_produto": [], "campanhas_atribuicao": [], "destinos_autorizados": []},
            "nota_fronteira": NOTA_FRONTEIRA_TRAFEGO,
        }

    if marca_slug:
        escolhida = next((m for m in marcas if m["slug"] == marca_slug), None)
        if not escolhida:
            raise TrafegoAcessoNegadoErro("Marca não autorizada.")
    else:
        escolhida = marcas[0]

    marca_id = int(escolhida["id"])
    plat_filtro = (plataforma or "").strip().lower() or None
    if plat_filtro and plat_filtro not in PLATAFORMAS_MIDIA:
        raise TrafegoErro(f"Filtro de plataforma inválido: '{plataforma}'.")

    visao_solicitada = (visao_midia or "produto").strip().lower()
    if visao_solicitada not in VISOES_MIDIA_VALIDAS:
        raise TrafegoErro(f"Filtro de visão de mídia inválido: '{visao_midia}'.")

    d_ini, d_fim, prev_ini, prev_fim = _resolver_janela(
        cfg.db_path,
        marca_id=marca_id,
        inicio=inicio,
        fim=fim,
        clock=clock,
    )
    ini_iso, fim_iso = d_ini.isoformat(), d_fim.isoformat()
    p_ini_iso, p_fim_iso = prev_ini.isoformat(), prev_fim.isoformat()

    conta_central = consultar_conta_central_meta(
        cfg.db_path,
        sessao,
        marca_id=marca_id,
        inicio=ini_iso,
        fim=fim_iso,
        marcas_autorizadas=marcas,
    )
    # Marca destino nunca pode abrir visões consolidado/não classificadas da conta central de outra marca
    visao_efetiva = visao_solicitada if conta_central["eh_dona"] and plat_filtro in (None, "meta_ads") else "produto"

    linhas_cur = _consultar_midia_vigente(
        cfg.db_path,
        marca_id=marca_id,
        inicio=ini_iso,
        fim=fim_iso,
        plataforma=plat_filtro,
        visao_midia=visao_efetiva,
    )
    linhas_prev = _consultar_midia_vigente(
        cfg.db_path,
        marca_id=marca_id,
        inicio=p_ini_iso,
        fim=p_fim_iso,
        plataforma=plat_filtro,
        visao_midia=visao_efetiva,
    )
    termos_cur = _consultar_termos_vigentes(
        cfg.db_path, marca_id=marca_id, inicio=ini_iso, fim=fim_iso, plataforma=plat_filtro
    )
    web_cur = _consultar_web_vigente(cfg.db_path, marca_id=marca_id, inicio=ini_iso, fim=fim_iso)
    web_prev = _consultar_web_vigente(cfg.db_path, marca_id=marca_id, inicio=p_ini_iso, fim=p_fim_iso)

    cur_midia = _calcular_metricas_midia(linhas_cur)
    prev_midia = _calcular_metricas_midia(linhas_prev)

    por_plat_map: dict[str, list[dict[str, Any]]] = {}
    for r in linhas_cur:
        por_plat_map.setdefault(str(r["plataforma"]), []).append(r)
    por_plataforma = []
    for p_slug, p_rows in sorted(por_plat_map.items()):
        m_plat = _calcular_metricas_midia(p_rows)
        por_plataforma.append(
            {
                "plataforma": p_slug,
                "plataforma_nome": PLATAFORMAS_MIDIA.get(p_slug, p_slug),
                **m_plat,
            }
        )

    camp_cur_map: dict[tuple[int, str, str, str], list[dict[str, Any]]] = {}
    for r in linhas_cur:
        chave_c = (
            int(r["marca_origem_id"]),
            str(r["plataforma"]),
            str(r["conta_id_norm"]),
            str(r["campanha_id_norm"]),
        )
        camp_cur_map.setdefault(chave_c, []).append(r)
    camp_prev_map: dict[tuple[int, str, str, str], list[dict[str, Any]]] = {}
    for r in linhas_prev:
        chave_c = (
            int(r["marca_origem_id"]),
            str(r["plataforma"]),
            str(r["conta_id_norm"]),
            str(r["campanha_id_norm"]),
        )
        camp_prev_map.setdefault(chave_c, []).append(r)

    campanhas_tabela: list[dict[str, Any]] = []
    for chave_c, c_rows in camp_cur_map.items():
        origem_id_c, p_slug, conta_norm_c, camp_id_c = chave_c
        mais_rec = max(
            c_rows,
            key=lambda x: (str(x.get("data") or ""), int(x.get("revisao_id") or 0), int(x.get("id") or 0)),
        )
        c_nome = str(mais_rec["campanha_nome"])
        m_c = _calcular_metricas_midia(c_rows)
        m_p = _calcular_metricas_midia(camp_prev_map.get(chave_c, []))
        origem_atribuida = origem_id_c != marca_id
        item_camp: dict[str, Any] = {
            "plataforma": p_slug,
            "plataforma_nome": PLATAFORMAS_MIDIA.get(p_slug, p_slug),
            "campanha_id": camp_id_c,
            "campanha_nome": c_nome,
            "origem_atribuida": origem_atribuida,
            **m_c,
            "delta_ctr_pct": _delta_pct(m_c["ctr_pct"], m_p["ctr_pct"]) if camp_prev_map.get(chave_c) else None,
            "delta_cpa_pct": _delta_pct(m_c["cpa_reais"], m_p["cpa_reais"]) if camp_prev_map.get(chave_c) else None,
        }
        if not origem_atribuida and p_slug == "meta_ads":
            dest_id_c = mais_rec.get("marca_destino_id")
            if dest_id_c is None:
                dest_fora_c = False
                dest_slug_c = None
                dest_nome_c = ROTULO_SEM_PRODUTO
            elif sessao.tem_marca(int(dest_id_c)):
                dest_fora_c = False
                dest_slug_c = mais_rec.get("destino_slug")
                dest_nome_c = mais_rec.get("destino_nome") or dest_slug_c or ""
            else:
                dest_fora_c = True
                dest_slug_c = None
                dest_nome_c = ROTULO_MARCA_FORA_ESCOPO
            item_camp.update(
                {
                    "conta_id": conta_norm_c,
                    "classificada": dest_id_c is not None,
                    "destino_slug": dest_slug_c,
                    "destino_nome": dest_nome_c,
                    "destino_fora_escopo": dest_fora_c,
                    "pode_classificar": bool(sessao.pode_decidir and not dest_fora_c),
                }
            )
        campanhas_tabela.append(item_camp)
    campanhas_tabela.sort(key=lambda x: x["investimento_centavos"], reverse=True)

    termos_agg: dict[str, dict[str, Any]] = {}
    for t in termos_cur:
        chave = str(t["termo"]).lower()
        slot = termos_agg.setdefault(
            chave,
            {
                "termo": t["termo"],
                "campanha_nome": t["campanha_nome"],
                "investimento_centavos": 0,
                "conversoes": 0.0,
                "cliques": 0,
                "impressoes": 0,
            },
        )
        slot["investimento_centavos"] += int(t["investimento_centavos"])
        slot["conversoes"] += float(t["conversoes"])
        slot["cliques"] += int(t["cliques"])
        slot["impressoes"] += int(t["impressoes"])

    termos_lista = []
    for item in termos_agg.values():
        item["investimento_reais"] = round(item["investimento_centavos"] / 100.0, 2)
        item["conversoes"] = round(item["conversoes"], 2)
        termos_lista.append(item)
    termos_lista.sort(key=lambda x: x["investimento_centavos"], reverse=True)
    termos_desperdicio = [
        t for t in termos_lista if t["conversoes"] == 0 and t["investimento_centavos"] > 0
    ]
    total_termos_cent = sum(t["investimento_centavos"] for t in termos_lista)

    por_dia_midia: dict[str, dict[str, Any]] = {}
    cursor = d_ini
    while cursor <= d_fim:
        iso_d = cursor.isoformat()
        por_dia_midia[iso_d] = {
            "data": iso_d,
            "investimento_centavos": 0,
            "conversoes": 0.0,
            "cliques": 0,
        }
        cursor += dt.timedelta(days=1)
    for r in linhas_cur:
        slot = por_dia_midia.get(str(r["data"]))
        if slot is not None:
            slot["investimento_centavos"] += int(r["investimento_centavos"])
            slot["conversoes"] += float(r["conversoes"])
            slot["cliques"] += int(r["cliques"])
    serie_diaria_midia = [
        {
            "data": k,
            "investimento_reais": round(v["investimento_centavos"] / 100.0, 2),
            "valor": int(round(v["investimento_centavos"] / 100.0)),
            "conversoes": round(v["conversoes"], 2),
            "cliques": v["cliques"],
        }
        for k, v in sorted(por_dia_midia.items())
    ]

    sessoes_total = sum(int(w["sessoes"]) for w in web_cur)
    sessoes_prev = sum(int(w["sessoes"]) for w in web_prev)
    usuarios_total = sum(int(w["usuarios"]) for w in web_cur)
    conv_web_total = round(sum(float(w["conversoes"]) for w in web_cur), 2)
    sessoes_pagas = sum(int(w["sessoes"]) for w in web_cur if w["canal"] == "pago")

    canais_map: dict[str, dict[str, Any]] = {}
    utms_web_map: dict[tuple[str, str, str], dict[str, Any]] = {}
    paginas_web_map: dict[str, dict[str, Any]] = {}

    for w in web_cur:
        c_key = str(w["canal"])
        c_slot = canais_map.setdefault(
            c_key,
            {
                "canal": c_key,
                "canal_nome": CANAIS_WEB_LABELS.get(c_key, c_key),
                "sessoes": 0,
                "usuarios": 0,
                "conversoes": 0.0,
            },
        )
        c_slot["sessoes"] += int(w["sessoes"])
        c_slot["usuarios"] += int(w["usuarios"])
        c_slot["conversoes"] += float(w["conversoes"])

        if w["utm_campaign"]:
            u_key = (str(w["utm_source"]), str(w["utm_medium"]), str(w["utm_campaign"]))
            u_slot = utms_web_map.setdefault(
                u_key,
                {
                    "utm_source": u_key[0],
                    "utm_medium": u_key[1],
                    "utm_campaign": u_key[2],
                    "sessoes": 0,
                    "conversoes": 0.0,
                },
            )
            u_slot["sessoes"] += int(w["sessoes"])
            u_slot["conversoes"] += float(w["conversoes"])

        p_key = str(w["pagina_destino"])
        p_slot = paginas_web_map.setdefault(
            p_key,
            {"pagina_destino": p_key, "sessoes": 0, "conversoes": 0.0},
        )
        p_slot["sessoes"] += int(w["sessoes"])
        p_slot["conversoes"] += float(w["conversoes"])

    canais_web = []
    for c_item in canais_map.values():
        c_item["conversoes"] = round(c_item["conversoes"], 2)
        c_item["participacao_pct"] = round((c_item["sessoes"] / sessoes_total) * 100.0, 1) if sessoes_total > 0 else 0.0
        c_item["cvr_pct"] = round((c_item["conversoes"] / c_item["sessoes"]) * 100.0, 2) if c_item["sessoes"] > 0 else 0.0
        canais_web.append(c_item)
    canais_web.sort(key=lambda x: x["sessoes"], reverse=True)

    campanhas_utm_web = sorted(utms_web_map.values(), key=lambda x: x["sessoes"], reverse=True)[:20]
    for u_item in campanhas_utm_web:
        u_item["conversoes"] = round(u_item["conversoes"], 2)
        u_item["cvr_pct"] = round((u_item["conversoes"] / u_item["sessoes"]) * 100.0, 2) if u_item["sessoes"] > 0 else 0.0

    paginas_web = sorted(paginas_web_map.values(), key=lambda x: x["sessoes"], reverse=True)[:15]
    for p_item in paginas_web:
        p_item["conversoes"] = round(p_item["conversoes"], 2)
        p_item["cvr_pct"] = round((p_item["conversoes"] / p_item["sessoes"]) * 100.0, 2) if p_item["sessoes"] > 0 else 0.0

    resumo_web = {
        "sessoes": sessoes_total,
        "delta_sessoes_pct": _delta_pct(sessoes_total, sessoes_prev) if web_prev else None,
        "usuarios": usuarios_total,
        "conversoes": conv_web_total,
        "cvr_pct": round((conv_web_total / sessoes_total) * 100.0, 2) if sessoes_total > 0 else 0.0,
        "sessoes_pagas": sessoes_pagas,
        "canais": canais_web,
        "campanhas_utm": campanhas_utm_web,
        "paginas_destino": paginas_web,
    }

    diagnosticos, candidatos_escala = _derivar_diagnosticos_trafego(
        cur_midia=cur_midia,
        prev_midia=prev_midia,
        campanhas_comparadas=campanhas_tabela,
        termos_desperdicio=termos_desperdicio,
        total_termos_centavos=total_termos_cent,
        resumo_web=resumo_web,
    )

    links_utm = listar_links_utm(cfg.db_path, marca_id=marca_id, limite=50)

    with connect(cfg.db_path) as conn:
        revisoes_rows = conn.execute(
            """
            SELECT id, recibo, tipo, plataforma, moeda, inicio, fim, sha256,
                   importado_por_username, importado_em
              FROM trafego_revisoes
             WHERE marca_id = ?
             ORDER BY id DESC
             LIMIT 25
            """,
            (marca_id,),
        ).fetchall()
        lotes_rows = conn.execute(
            "SELECT id, codigo, nome FROM lotes WHERE marca_id = ? ORDER BY id DESC LIMIT 30",
            (marca_id,),
        ).fetchall()

    from app.conectores import listar_conectores_marca, obter_app_oauth_google_publico

    conectores_trf = listar_conectores_marca(cfg.db_path, marca_id=marca_id, frente="trafego")
    oauth_google_app = obter_app_oauth_google_publico(cfg.db_path)
    tem_dados = bool(
        linhas_cur
        or termos_cur
        or web_cur
        or links_utm
        or revisoes_rows
        or conectores_trf
        or (conta_central["eh_dona"] and conta_central["campanhas_total_count"] > 0)
    )

    return {
        "marca": {
            "id": marca_id,
            "slug": escolhida["slug"],
            "nome": escolhida["nome"],
            "fuso_horario": escolhida["fuso_horario"],
        },
        "marcas": marcas,
        "plataforma_filtro": plat_filtro,
        "plataformas_catalogo": PLATAFORMAS_MIDIA,
        "visao_midia": visao_efetiva,
        "conta_central": conta_central,
        "periodo": {
            "inicio": ini_iso,
            "fim": fim_iso,
            "anterior_inicio": p_ini_iso,
            "anterior_fim": p_fim_iso,
            "dias": (d_fim - d_ini).days + 1,
        },
        "tem_dados": tem_dados,
        "tem_midia": bool(linhas_cur),
        "tem_web": bool(web_cur),
        "kpis_midia": {
            **cur_midia,
            "delta_investimento_pct": _delta_pct(cur_midia["investimento_reais"], prev_midia["investimento_reais"]) if linhas_prev else None,
            "delta_conversoes_pct": _delta_pct(cur_midia["conversoes"], prev_midia["conversoes"]) if linhas_prev else None,
            "delta_cpa_pct": _delta_pct(cur_midia["cpa_reais"], prev_midia["cpa_reais"]) if linhas_prev else None,
            "delta_roas_pct": _delta_pct(cur_midia["roas"], prev_midia["roas"]) if linhas_prev else None,
            "delta_ctr_pct": _delta_pct(cur_midia["ctr_pct"], prev_midia["ctr_pct"]) if linhas_prev else None,
        },
        "por_plataforma": por_plataforma,
        "campanhas": campanhas_tabela[:30],
        "termos_desperdicio": termos_desperdicio[:20],
        "serie_diaria_midia": serie_diaria_midia,
        "web": resumo_web,
        "diagnosticos": diagnosticos,
        "candidatos_escala": candidatos_escala,
        "links_utm": links_utm,
        "cliques_curtos_humanos": sum(int(x.get("cliques_humanos") or 0) for x in links_utm),
        "cliques_curtos_bots": sum(int(x.get("cliques_bots") or 0) for x in links_utm),
        "lotes_opcoes": [dict(r) for r in lotes_rows],
        "revisoes": [dict(r) for r in revisoes_rows],
        "conectores": conectores_trf,
        "oauth_google_app": oauth_google_app,
        "criativos_inteligencia": consultar_inteligencia_criativa(
            cfg.db_path, marca_id=marca_id, inicio=d_ini.isoformat(), fim=d_fim.isoformat(), visao_midia=visao_efetiva
        ),
        "pacing_orcamento": consultar_pacing_orcamento(
            cfg.db_path, marca_id=marca_id, data_ref=d_fim, visao_midia=visao_efetiva
        ),
        "mer_blended": consultar_mer_e_winner_booster(
            cfg.db_path, marca_id=marca_id, inicio=d_ini.isoformat(), fim=d_fim.isoformat(), visao_midia=visao_efetiva
        ),
        "nota_fronteira": NOTA_FRONTEIRA_TRAFEGO,
    }


def contar_alertas_trafego_usuario(
    db_path: Path,
    sessao: SessaoAtiva,
    *,
    clock: Callable[[], float] = time.time,
) -> int:
    """Retorna contagem leve de alertas de alta severidade na 1ª marca ativa do usuário para o shell."""
    if not sessao.marca_ids:
        return 0
    marca_id = int(sessao.marca_ids[0])
    with connect(db_path) as conn:
        tem = conn.execute(
            "SELECT 1 FROM trafego_revisoes WHERE marca_id = ? LIMIT 1",
            (marca_id,),
        ).fetchone()
    if not tem and not marca_tem_midia_atribuida(db_path, marca_id=marca_id):
        return 0
    d_ini, d_fim, prev_ini, prev_fim = _resolver_janela(
        db_path, marca_id=marca_id, inicio=None, fim=None, clock=clock
    )
    linhas_cur = _consultar_midia_vigente(db_path, marca_id=marca_id, inicio=d_ini.isoformat(), fim=d_fim.isoformat())
    if not linhas_cur:
        return 0
    linhas_prev = _consultar_midia_vigente(db_path, marca_id=marca_id, inicio=prev_ini.isoformat(), fim=prev_fim.isoformat())
    termos_cur = _consultar_termos_vigentes(db_path, marca_id=marca_id, inicio=d_ini.isoformat(), fim=d_fim.isoformat())
    cur_m = _calcular_metricas_midia(linhas_cur)
    prev_m = _calcular_metricas_midia(linhas_prev)

    camp_cur_map: dict[tuple[int, str, str, str], list[dict[str, Any]]] = {}
    for r in linhas_cur:
        camp_cur_map.setdefault(
            (int(r["marca_origem_id"]), str(r["plataforma"]), str(r["conta_id_norm"]), str(r["campanha_id_norm"])),
            [],
        ).append(r)
    camp_prev_map: dict[tuple[int, str, str, str], list[dict[str, Any]]] = {}
    for r in linhas_prev:
        camp_prev_map.setdefault(
            (int(r["marca_origem_id"]), str(r["plataforma"]), str(r["conta_id_norm"]), str(r["campanha_id_norm"])),
            [],
        ).append(r)

    comps = []
    for k, rows in camp_cur_map.items():
        mc = _calcular_metricas_midia(rows)
        mp = _calcular_metricas_midia(camp_prev_map.get(k, []))
        mais_rec = max(rows, key=lambda x: (str(x.get("data") or ""), int(x.get("revisao_id") or 0), int(x.get("id") or 0)))
        comps.append(
            {
                "campanha_nome": str(mais_rec["campanha_nome"]),
                **mc,
                "delta_ctr_pct": _delta_pct(mc["ctr_pct"], mp["ctr_pct"]) if camp_prev_map.get(k) else None,
                "delta_cpa_pct": _delta_pct(mc["cpa_reais"], mp["cpa_reais"]) if camp_prev_map.get(k) else None,
            }
        )

    desp = [t for t in termos_cur if float(t["conversoes"]) == 0.0 and int(t["investimento_centavos"]) > 0]
    tot_t = sum(int(t["investimento_centavos"]) for t in termos_cur)
    diags, _ = _derivar_diagnosticos_trafego(
        cur_midia=cur_m,
        prev_midia=prev_m,
        campanhas_comparadas=comps,
        termos_desperdicio=desp,
        total_termos_centavos=tot_t,
        resumo_web={},
    )
    return sum(1 for d in diags if d["severidade"] == "alta")


def listar_utms_peca(
    db_path: Path,
    *,
    marca_id: int,
    peca_id: int,
    rede_slug: str | None = None,
) -> list[dict[str, Any]]:
    """Lista links UTM já vinculados a uma peça editorial específica (opcionalmente filtrando a rede)."""
    params: list[Any] = [int(marca_id), int(peca_id)]
    filtro_rede = ""
    if rede_slug:
        rede_limpa = _slugify_utm(rede_slug, campo="utm_source", obrigatorio=False)
        if rede_limpa:
            filtro_rede = " AND utm_source = ?"
            params.append(rede_limpa)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT u.id, u.codigo, u.nome, u.url_destino, u.utm_source, u.utm_medium,
                   u.utm_campaign, u.utm_content, u.url_final, u.lote_id, u.peca_id, u.criado_em,
                   COALESCE((SELECT SUM(cd.humanos) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_humanos,
                   COALESCE((SELECT SUM(cd.bots) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_bots
              FROM trafego_links_utm u
             WHERE u.marca_id = ? AND u.peca_id = ? {filtro_rede.replace('utm_source', 'u.utm_source')}
             ORDER BY u.id DESC
            """,
            params,
        ).fetchall()
    out_p: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["cliques_humanos"] = int(d.get("cliques_humanos") or 0)
        d["cliques_bots"] = int(d.get("cliques_bots") or 0)
        d["caminho_curto"] = f"/ir/{d['codigo']}"
        out_p.append(d)
    return out_p


def listar_utms_mapa_pecas(
    db_path: Path,
    *,
    peca_ids: list[int],
) -> dict[tuple[int, str], dict[str, Any]]:
    """Retorna mapa {(peca_id, utm_source): link_dict} para exibição rápida em Publicação."""
    ids = sorted({int(x) for x in peca_ids if x})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT u.id, u.codigo, u.nome, u.utm_source, u.utm_campaign, u.utm_content, u.url_final, u.lote_id, u.peca_id,
                   COALESCE((SELECT SUM(cd.humanos) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_humanos,
                   COALESCE((SELECT SUM(cd.bots) FROM trafego_cliques_diarios cd WHERE cd.link_id = u.id), 0) AS cliques_bots
              FROM trafego_links_utm u
             WHERE u.peca_id IN ({placeholders})
             ORDER BY u.id ASC
            """,
            ids,
        ).fetchall()
    mapa: dict[tuple[int, str], dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        d["cliques_humanos"] = int(d.get("cliques_humanos") or 0)
        d["cliques_bots"] = int(d.get("cliques_bots") or 0)
        d["caminho_curto"] = f"/ir/{d['codigo']}"
        mapa[(int(d["peca_id"]), str(d["utm_source"]))] = d
    return mapa


def gerar_ou_obter_utm_peca(
    db_path: Path,
    *,
    marca_id: int,
    marca_slug: str,
    lote_id: int,
    peca_id: int,
    rede_slug: str,
    url_destino: str = "",
    utm_medium: str = "social_organico",
    username: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Gera (ou reaproveita de forma idempotente) um link UTM governado para uma peça editorial + rede."""
    rede_src = _slugify_utm(rede_slug or "instagram", campo="utm_source")
    existentes = listar_utms_peca(db_path, marca_id=marca_id, peca_id=peca_id, rede_slug=rede_src)
    if existentes and not (url_destino or "").strip():
        return {**existentes[0], "idempotente": True}

    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT p.id AS peca_id, p.codigo_peca, p.titulo AS peca_titulo,
                   l.id AS lote_id, l.codigo AS lote_codigo
              FROM lote_pecas p
              JOIN lote_revisoes r ON r.id = p.revisao_id
              JOIN lotes l ON l.id = r.lote_id
             WHERE p.id = ? AND l.id = ? AND l.marca_id = ?
            """,
            (int(peca_id), int(lote_id), int(marca_id)),
        ).fetchone()
    if not row:
        raise TrafegoErro("Peça editorial não encontrada nesta marca.")

    dest = (url_destino or "").strip()
    if not dest:
        raise TrafegoErro("Informe a URL de destino para gerar o UTM.")

    camp = _slugify_utm(str(row["lote_codigo"]), campo="utm_campaign")
    cont = _slugify_utm(str(row["peca_id"] if not row["codigo_peca"] else row["codigo_peca"]), campo="utm_content")
    cod_base = re.sub(r"[^a-z0-9-]+", "-", f"{cont}-{rede_src}".lower()).strip("-")[:60]
    if len(cod_base) < 2:
        cod_base = f"peca-{peca_id}-{rede_src}"[:60]

    # Se já existir exatamente mesma peça + rede + destino, devolve idempotente
    dest_norm = validar_url_destino(dest)
    for ex in existentes:
        if str(ex.get("url_destino") or "") == dest_norm:
            return {**ex, "idempotente": True}

    titulo_limpo = (str(row["peca_titulo"] or row["codigo_peca"]).strip())[:90]
    criado = criar_link_utm(
        db_path,
        marca_id=marca_id,
        nome=f"{titulo_limpo} · {rede_src}",
        url_destino=dest_norm,
        utm_source=rede_src,
        utm_medium=utm_medium or "social_organico",
        utm_campaign=camp,
        utm_content=cont,
        codigo=cod_base,
        lote_id=int(row["lote_id"]),
        peca_id=int(row["peca_id"]),
        username=username,
        clock=clock,
    )
    return {**criado, "idempotente": False}


def consultar_resumo_trafego_periodo(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    inicio: str,
    fim: str,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Resumo enxuto de Tráfego (Mídia Paga + Aquisição Web + UTMs) no período do Relatório Semanal."""
    painel = consultar_painel_trafego(
        cfg,
        sessao,
        marca_slug=marca_slug,
        inicio=inicio,
        fim=fim,
        clock=clock,
    )
    km = painel.get("kpis_midia") or {}
    wb = painel.get("web") or {}
    diags = painel.get("diagnosticos") or []
    return {
        "tem_dados": bool(painel.get("tem_dados")),
        "investimento_reais": float(km.get("investimento_reais") or 0.0),
        "cliques_pagos": int(km.get("cliques") or 0),
        "conversoes_midia": float(km.get("conversoes") or 0.0),
        "cpa_reais": km.get("cpa_reais"),
        "roas": km.get("roas"),
        "sessoes_web": int(wb.get("sessoes") or 0),
        "conversoes_web": float(wb.get("conversoes") or 0.0),
        "utms_count": len(painel.get("links_utm") or []),
        "alertas_count": sum(1 for d in diags if d.get("severidade") in ("alta", "critico")),
    }


def consultar_resumo_trafego_marca(
    db_path: Path,
    *,
    marca_id: int,
    inicio: str,
    fim: str,
) -> dict[str, Any]:
    """Resumo determinístico de tráfego por marca_id (funciona em Web e CLI sem sessão Web, sem duplicação)."""
    linhas_midia = consultar_midia_efetiva_marca(
        db_path,
        marca_id=int(marca_id),
        inicio=inicio,
        fim=fim,
        visao_midia="produto",
    )
    with connect(db_path) as conn:
        w_row = conn.execute(
            """
            WITH max_rev AS (
                SELECT data, MAX(revisao_id) AS rev_id
                  FROM trafego_web_diario
                 WHERE marca_id = ? AND data >= ? AND data <= ?
                 GROUP BY data
            )
            SELECT COALESCE(SUM(w.sessoes), 0) AS sess,
                   COALESCE(SUM(w.conversoes), 0) AS conv_w,
                   COUNT(*) AS linhas_w
              FROM trafego_web_diario w
              JOIN max_rev mr ON mr.data = w.data AND mr.rev_id = w.revisao_id
             WHERE w.marca_id = ?
            """,
            (int(marca_id), inicio, fim, int(marca_id)),
        ).fetchone()
        utms_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM trafego_links_utm WHERE marca_id = ?",
                (int(marca_id),),
            ).fetchone()[0]
        )
        cliques_curtos_row = conn.execute(
            """
            SELECT COALESCE(SUM(humanos), 0) AS hum, COALESCE(SUM(bots), 0) AS bts
              FROM trafego_cliques_diarios
             WHERE marca_id = ? AND data >= ? AND data <= ?
            """,
            (int(marca_id), inicio, fim),
        ).fetchone()

    inv_c = sum(int(r.get("investimento_centavos") or 0) for r in linhas_midia)
    rec_n = sum(1 for r in linhas_midia if r.get("receita_centavos") is not None)
    rec_c = sum(int(r.get("receita_centavos") or 0) for r in linhas_midia if r.get("receita_centavos") is not None)
    clq = sum(int(r.get("cliques") or 0) for r in linhas_midia)
    conv_m = float(sum(float(r.get("conversoes") or 0.0) for r in linhas_midia))
    linhas_m = len(linhas_midia)
    sess_w = int(w_row["sess"] or 0)
    conv_w = float(w_row["conv_w"] or 0.0)
    linhas_w = int(w_row["linhas_w"] or 0)

    inv_reais = round(inv_c / 100.0, 2)
    cpa_reais = round((inv_c / 100.0) / conv_m, 2) if conv_m > 0 else None
    roas = round(rec_c / inv_c, 2) if (inv_c > 0 and rec_n > 0) else None
    tem_dados = (linhas_m > 0) or (linhas_w > 0)

    return {
        "tem_dados": tem_dados,
        "investimento_reais": inv_reais,
        "cliques_pagos": clq,
        "conversoes_midia": conv_m,
        "cpa_reais": cpa_reais,
        "roas": roas,
        "sessoes_web": sess_w,
        "conversoes_web": conv_w,
        "utms_count": utms_cnt,
        "cliques_curtos_humanos": int(cliques_curtos_row["hum"] or 0),
        "cliques_curtos_bots": int(cliques_curtos_row["bts"] or 0),
        "alertas_count": 0,
    }
