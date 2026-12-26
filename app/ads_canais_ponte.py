"""Ponte determinística e estrita entre o core/UI (`app/anuncios_canais.py`) e os
adaptadores operacionais reais (`app/google_ads_operacao.py` e `app/tiktok_ads_operacao.py`).

Responsabilidades (fail-closed):
- Traduzir deterministicamente o `spec` canônico da UI/core para o schema formal
  fechado de cada adaptador, sem descartar ou alterar campos aprovados, moeda,
  targeting, IDs de mídia/identidade, orçamento, revisão ou datas, e sem ampliar
  audiência.
- Falhar fechado quando a UI/core enviar opção impossível ou não suportada pelo
  adaptador (ex.: TikTok `identidade_tipo="conta_customizada"`, TikTok `idioma`
  específico sem suporte a `languages` no adaptador, país sem mapeamento oficial,
  Google `caminho_exibicao_2` sem `caminho_exibicao_1`, `cpc_maximo_centavos >
  teto_centavos`, janela fora da garantia nativa de teto total do Google Search).
- Normalizar retornos, erros, estados e provas nativas entre adaptadores e core:
  - `verificar_conta`: espelha `fuso_horario`/`timezone` em `fuso` e exige BRL.
  - `validar`: diferencia honestamente dry-run remoto do Google Ads
    (`validateOnly=true`) da pré-validação local + GET somente leitura do TikTok
    (v1.3 sem `validate_only`; jamais cria recursos para validar) e valida
    `identidade_nome` contra `display_name` real retornado pela TikTok API.
  - `publicar_pausada`: sela `vinculo_ponte` (`core_spec_sha256`,
    `adapter_spec_sha256`, `recibo_sha256`, `conta_id`, `id`) preservando o
    recibo completo do adaptador e bloqueando qualquer risco de truncamento no
    core; converte falhas parciais (`parcial=True`) em `incerto=True` para
    impedir retry cego e duplicação.
  - `inspecionar`, `ativar`, `pausar`, `metricas`: verificam integridade do
    recibo persistido e vínculo criptográfico com o `spec` em toda operação,
    normalizam `status` de topo considerando conformidade/integridade e os 3
    níveis (campanha/grupo/anúncio), preservam o recibo completo nos retornos
    de status e expõem métricas no formato esperado pelo core sem zerar dados.
- Preparado para evolução futura do Google Ads API v26 sem `developer_token`
  (esta camada não exige nem fabrica placeholders de `developer_token`),
  mantendo inalterada a garantia nativa de teto total em campanhas Search.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from app.google_ads_operacao import (
    MAX_CHARS_PALAVRA as GOOGLE_MAX_CHARS_PALAVRA,
    MAX_PALAVRAS_CHAVE as GOOGLE_MAX_PALAVRAS_CHAVE,
    MAX_PALAVRAS_NEGATIVAS as GOOGLE_MAX_PALAVRAS_NEGATIVAS,
    MAX_TERMOS_PALAVRA as GOOGLE_MAX_TERMOS_PALAVRA,
    ORCAMENTO_MAX_CENTAVOS as GOOGLE_ORCAMENTO_MAX_CENTAVOS,
    ORCAMENTO_MIN_CENTAVOS as GOOGLE_ORCAMENTO_MIN_CENTAVOS,
    RECIBO_ORIGEM as GOOGLE_RECIBO_ORIGEM,
    RSA_MAX_CHARS_CAMINHO as GOOGLE_RSA_MAX_CHARS_CAMINHO,
    RSA_MAX_CHARS_DESCRICAO as GOOGLE_RSA_MAX_CHARS_DESCRICAO,
    RSA_MAX_CHARS_TITULO as GOOGLE_RSA_MAX_CHARS_TITULO,
    RSA_MAX_DESCRICOES as GOOGLE_RSA_MAX_DESCRICOES,
    RSA_MAX_TITULOS as GOOGLE_RSA_MAX_TITULOS,
    RSA_MIN_DESCRICOES as GOOGLE_RSA_MIN_DESCRICOES,
    RSA_MIN_TITULOS as GOOGLE_RSA_MIN_TITULOS,
    normalizar_conta_id_google_ads,
)
from app.tiktok_ads_operacao import (
    AGE_GROUPS_VALIDOS as TIKTOK_AGE_GROUPS_VALIDOS,
    BILLING_EVENTS_PERMITIDOS as TIKTOK_BILLING_EVENTS_PERMITIDOS,
    CTAS_VALIDOS as TIKTOK_CTAS_VALIDOS,
    DURACAO_MAX_CAMPANHA_DIAS as TIKTOK_DURACAO_MAX_CAMPANHA_DIAS,
    GENDERS_VALIDOS as TIKTOK_GENDERS_VALIDOS,
    IDENTITY_TYPES_AUTORIZADOS as TIKTOK_IDENTITY_TYPES_AUTORIZADOS,
    ORCAMENTO_MAX_CENTAVOS as TIKTOK_ORCAMENTO_MAX_CENTAVOS,
    ORCAMENTO_MIN_CENTAVOS as TIKTOK_ORCAMENTO_MIN_CENTAVOS,
    STATUS_ATIVO as TIKTOK_STATUS_ATIVO,
    STATUS_PAUSADO as TIKTOK_STATUS_PAUSADO,
)

__all__ = [
    "PONTE_VERSAO",
    "PROVEDORES_PONTE",
    "STATUS_PAI_VALIDOS_POR_PROVEDOR",
    "STATUS_PAI_PAUSADO_POR_PROVEDOR",
    "CORE_MAX_LISTA_SANITIZADA",
    "CORE_MAX_STRING_SANITIZADA",
    "PAIS_ISO2_PARA_GOOGLE_GEO_ID",
    "IDIOMA_ISO_PARA_GOOGLE_LANG_ID",
    "PAIS_ISO2_PARA_TIKTOK_LOCATION_ID",
    "GOOGLE_CORRESPONDENCIA_MAPA",
    "GOOGLE_ESTRATEGIA_MAPA",
    "TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS",
    "TIKTOK_IDENTIDADE_TIPO_MAPA",
    "TIKTOK_CTA_ALIAS_MAPA",
    "ErroContratoCanalAds",
    "OperacaoCanalPonte",
    "normalizar_provedor_ponte",
    "calcular_hash_json_canonico",
    "calcular_hash_spec_core",
    "traduzir_spec_google_ads",
    "traduzir_spec_tiktok_ads",
    "traduzir_spec_para_adaptador",
    "validar_integridade_recibo_persistido",
    "validar_resposta_campanha_pai",
    "envolver_operacao",
    "criar_operacao_factory",
]

PONTE_VERSAO = 1
PROVEDORES_PONTE = ("google_ads", "tiktok_ads")
STATUS_PAI_VALIDOS_POR_PROVEDOR: dict[str, frozenset[str]] = {
    "google_ads": frozenset({"PAUSED", "ENABLED"}),
    "tiktok_ads": frozenset({"DISABLE", "ENABLE"}),
}
STATUS_PAI_PAUSADO_POR_PROVEDOR: dict[str, str] = {
    "google_ads": "PAUSED",
    "tiktok_ads": "DISABLE",
}
_ID_CAMPANHA_PAI_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
_METODOS_LEITURA_PAI_POR_PROVEDOR: dict[str, frozenset[str]] = {
    "google_ads": frozenset({"GET", "POST:SEARCHSTREAM", "SEARCH"}),
    "tiktok_ads": frozenset({"GET"}),
}

# Limites do sanitizador do core (`app/anuncios_canais.py::_sanitizar_estrutura`).
# A ponte valida antecipadamente para evitar que um recibo seja truncado ao persistir.
CORE_MAX_LISTA_SANITIZADA = 60
CORE_MAX_STRING_SANITIZADA = 360

_SLUG_PROVEDOR_MAPA: dict[str, str] = {
    "google": "google_ads",
    "google_ads": "google_ads",
    "tiktok": "tiktok_ads",
    "tiktok_ads": "tiktok_ads",
}

# Tabela explícita de códigos ISO-3166-1 alpha-2 -> Google Ads geoTargetConstants.
# Países fora desta tabela falham fechado (sem fallback silencioso para BR).
PAIS_ISO2_PARA_GOOGLE_GEO_ID: dict[str, str] = {
    "AR": "2032",
    "BR": "2076",
    "CA": "2124",
    "CL": "2152",
    "CO": "2170",
    "DE": "2276",
    "ES": "2724",
    "FR": "2250",
    "GB": "2826",
    "IT": "2380",
    "MX": "2484",
    "PE": "2604",
    "PT": "2620",
    "PY": "2600",
    "US": "2840",
    "UY": "2858",
}

# Tabela explícita de códigos de idioma da UI -> Google Ads languageConstants.
IDIOMA_ISO_PARA_GOOGLE_LANG_ID: dict[str, str] = {
    "en": "1000",
    "es": "1003",
    "pt": "1014",
}

# Tabela explícita de códigos ISO-3166-1 alpha-2 -> TikTok Marketing API location_ids (GeoNames).
# Países fora desta tabela falham fechado (sem fallback silencioso para BR).
PAIS_ISO2_PARA_TIKTOK_LOCATION_ID: dict[str, str] = {
    "AR": "3865483",
    "BR": "3469034",
    "CA": "6251999",
    "CL": "3895114",
    "CO": "3686110",
    "DE": "2921044",
    "ES": "2510769",
    "FR": "3017382",
    "GB": "2635167",
    "IT": "3175395",
    "MX": "3996063",
    "PE": "3932488",
    "PT": "2264397",
    "PY": "3437598",
    "US": "6252001",
    "UY": "3439705",
}

GOOGLE_CORRESPONDENCIA_MAPA: dict[str, str] = {
    "frase": "PHRASE",
    "exata": "EXACT",
    "ampla": "BROAD",
    "phrase": "PHRASE",
    "exact": "EXACT",
    "broad": "BROAD",
}

GOOGLE_ESTRATEGIA_MAPA: dict[str, str] = {
    "maximizar_cliques": "maximizar_cliques",
    "cpc_manual": "manual_cpc",
    "manual_cpc": "manual_cpc",
}

TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS: dict[str, tuple[str, ...]] = {
    "todas_18_mais": tuple(TIKTOK_AGE_GROUPS_VALIDOS),
    "18_24": ("AGE_18_24",),
    "25_34": ("AGE_25_34",),
    "35_44": ("AGE_35_44",),
    "45_54": ("AGE_45_54",),
    "55_mais": ("AGE_55_100",),
}

# Somente tipos autorizados e verificáveis em `GET identity/get/`.
# `conta_customizada` / `CUSTOMIZED_USER` é recusado explicitamente (fail-closed).
TIKTOK_IDENTIDADE_TIPO_MAPA: dict[str, str] = {
    "conta_tiktok": "TT_USER",
    "tt_user": "TT_USER",
    "bc_auth_tt": "BC_AUTH_TT",
    "spark_ad": "AUTH_CODE",
    "auth_code": "AUTH_CODE",
}

TIKTOK_CTA_ALIAS_MAPA: dict[str, str] = {
    "DOWNLOAD": "DOWNLOAD_NOW",
}

_CHAVES_SPEC_TOPO = frozenset({"marca", "nome", "url", "inicio", "fim", "teto_centavos", "detalhes"})

_CHAVES_DIARIO_PROIBIDAS = frozenset(
    {
        "amount_micros",
        "amountMicros",
        "orcamento_diario",
        "orcamento_diario_centavos",
        "daily_budget",
        "daily_budget_centavos",
        "budget_optimize_on",
    }
)

_CHAVES_GOOGLE_DETALHES_PERMITIDAS = frozenset(
    {
        "formato",
        "palavras_chave",
        "correspondencia",
        "palavras_negativas",
        "correspondencia_negativas",
        "titulos",
        "descricoes",
        "caminho_exibicao_1",
        "caminho_exibicao_2",
        "paises",
        "idioma",
        "estrategia_lance",
        "cpc_maximo_centavos",
        "grupo_nome",
        "rede_parceiros_pesquisa",
        "politica_ue",
        "orcamento_tipo",
        "revisao_id",
    }
)

_CHAVES_TIKTOK_DETALHES_PERMITIDAS = frozenset(
    {
        "formato",
        "video_id",
        "identidade_tipo",
        "identidade_nome",
        "identidade_id",
        "identity_authorized_bc_id",
        "texto_anuncio",
        "cta",
        "cover_image_id",
        "paises",
        "faixa_etaria",
        "faixas_etarias",
        "idioma",
        "gender",
        "billing_event",
        "adgroup_nome",
        "anuncio_nome",
    }
)

_IDIOMAS_SEM_RESTRICAO_TIKTOK = frozenset({"", "todos", "qualquer", "all", "any"})

_GOOGLE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_GOOGLE_CAMINHO_RE = re.compile(r"^[A-Za-z0-9À-ÖØ-öø-ÿ._-]{1,15}$")
_GOOGLE_REVISAO_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{3,80}$")
_TIKTOK_CONTA_RE = re.compile(r"^[0-9]{5,32}$")
_TIKTOK_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_TIKTOK_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
_TIKTOK_IDENTITY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_TIKTOK_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{6,128}$")
_TIKTOK_BC_ID_RE = re.compile(r"^[0-9]{1,32}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SENTINELAS_CORROMPIDAS = frozenset(
    {
        "[TRUNCATED]",
        "[CREDENTIAL_REDACTED]",
        "Falha operacional ao comunicar com o provedor.",
    }
)


class ErroContratoCanalAds(ValueError):
    """Erro determinístico de contrato entre o core/UI e o adaptador do provedor."""

    def __init__(
        self,
        mensagem: str,
        *,
        codigo: str = "contrato_invalido",
        campo: str = "",
        incerto: bool = False,
        acao_ui_necessaria: str = "",
    ) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.campo = campo
        self.incerto = bool(incerto)
        self.acao_ui_necessaria = acao_ui_necessaria


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def calcular_hash_json_canonico(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def normalizar_provedor_ponte(provedor: str | None) -> str:
    chave = str(provedor or "").strip().lower()
    prov = _SLUG_PROVEDOR_MAPA.get(chave)
    if not prov:
        raise ErroContratoCanalAds(
            f"Provedor de anúncios não suportado pela ponte: '{provedor}'.",
            codigo="provedor_invalido",
            campo="provedor",
        )
    return prov


def _normalizar_conta_id_ponte(provedor: str, conta_id: Any) -> str:
    prov = normalizar_provedor_ponte(provedor)
    if not isinstance(conta_id, str) or not conta_id.strip():
        raise ErroContratoCanalAds(
            "ID da conta operacional ausente ou inválido.",
            codigo="conta_id_invalido",
            campo="conta_id",
        )
    if prov == "google_ads":
        try:
            return normalizar_conta_id_google_ads(conta_id)
        except Exception as exc:
            raise ErroContratoCanalAds(
                str(exc),
                codigo="conta_id_invalido",
                campo="conta_id",
                acao_ui_necessaria="Alinhar validação de conta Google Ads para exatamente 10 dígitos (XXX-XXX-XXXX).",
            ) from exc
    limpo = re.sub(r"\s+", "", conta_id.strip())
    if not limpo.isascii() or not _TIKTOK_CONTA_RE.fullmatch(limpo):
        raise ErroContratoCanalAds(
            "ID da conta TikTok Ads inválido (exige 5 a 32 dígitos ASCII).",
            codigo="conta_id_invalido",
            campo="conta_id",
        )
    return limpo


def calcular_hash_spec_core(provedor: str, spec: Mapping[str, Any]) -> str:
    """Calcula o mesmo fingerprint SHA-256 canônico usado por `anuncios_canais.py`."""
    prov = normalizar_provedor_ponte(provedor)
    if not isinstance(spec, Mapping):
        raise ErroContratoCanalAds("Especificação 'spec' deve ser um dicionário.", codigo="spec_invalido")
    return hashlib.sha256(f"{prov}:{_canonical_json(dict(spec))}".encode("utf-8")).hexdigest()


def _validar_topo_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise ErroContratoCanalAds("Especificação 'spec' deve ser um dicionário.", codigo="spec_invalido")
    extras = sorted(set(spec.keys()) - _CHAVES_SPEC_TOPO)
    if extras:
        raise ErroContratoCanalAds(
            f"Campos não suportados no topo do spec: {', '.join(str(k) for k in extras)}.",
            codigo="spec_invalido",
        )
    faltantes = sorted(_CHAVES_SPEC_TOPO - set(spec.keys()))
    if faltantes:
        raise ErroContratoCanalAds(
            f"Campos obrigatórios ausentes no spec: {', '.join(faltantes)}.",
            codigo="spec_invalido",
        )
    if not isinstance(spec.get("detalhes"), Mapping):
        raise ErroContratoCanalAds("Campo 'detalhes' deve ser um dicionário.", codigo="spec_invalido", campo="detalhes")
    return dict(spec)


def _parse_iso_estrito(raw: Any, campo: str) -> dt.datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ErroContratoCanalAds(
            f"Campo '{campo}' exige data/hora ISO-8601 com timezone explícito.",
            codigo="spec_invalido",
            campo=campo,
        )
    s = raw.strip()
    if "T" not in s and " " not in s:
        raise ErroContratoCanalAds(
            f"Campo '{campo}' exige data e hora completas com timezone explícito.",
            codigo="spec_invalido",
            campo=campo,
        )
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise ErroContratoCanalAds(
            f"Campo '{campo}' não é um ISO-8601 válido.",
            codigo="spec_invalido",
            campo=campo,
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ErroContratoCanalAds(
            f"Campo '{campo}' exige timezone explícito (ex.: -03:00 ou Z).",
            codigo="spec_invalido",
            campo=campo,
        )
    return parsed


def _normalizar_lista_paises(raw_paises: Any) -> list[str]:
    if not isinstance(raw_paises, (list, tuple)) or not raw_paises:
        raise ErroContratoCanalAds(
            "Campo 'detalhes.paises' deve ser uma lista não vazia de códigos ISO-2.",
            codigo="spec_invalido",
            campo="detalhes.paises",
        )
    saida: list[str] = []
    vistos: set[str] = set()
    for item in raw_paises:
        if not isinstance(item, str):
            raise ErroContratoCanalAds(
                "Cada item de 'detalhes.paises' deve ser string ISO-2.",
                codigo="spec_invalido",
                campo="detalhes.paises",
            )
        p = item.strip().upper()
        if not re.fullmatch(r"^[A-Z]{2}$", p):
            raise ErroContratoCanalAds(
                f"Código de país inválido em 'detalhes.paises': '{p}'.",
                codigo="spec_invalido",
                campo="detalhes.paises",
            )
        if p not in vistos:
            vistos.add(p)
            saida.append(p)
    return saida


def _normalizar_texto_comparacao(valor: str) -> str:
    return re.sub(r"\s+", " ", valor or "").strip().casefold()


def _validar_palavras_google(
    raw: Any,
    *,
    campo: str,
    correspondencia_padrao: str,
    minimo: int,
    maximo: int,
) -> list[dict[str, str]]:
    if raw is None:
        if minimo == 0:
            return []
        raise ErroContratoCanalAds(
            f"Campo 'detalhes.{campo}' é obrigatório.",
            codigo="spec_invalido",
            campo=f"detalhes.{campo}",
        )
    if not isinstance(raw, (list, tuple)):
        raise ErroContratoCanalAds(
            f"Campo 'detalhes.{campo}' deve ser uma lista.",
            codigo="spec_invalido",
            campo=f"detalhes.{campo}",
        )
    if len(raw) < minimo or len(raw) > maximo:
        raise ErroContratoCanalAds(
            f"Campo 'detalhes.{campo}' exige entre {minimo} e {maximo} itens.",
            codigo="spec_invalido",
            campo=f"detalhes.{campo}",
        )
    saida: list[dict[str, str]] = []
    vistos: set[tuple[str, str]] = set()
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            texto = item.strip()
            match_type = correspondencia_padrao
        elif isinstance(item, Mapping):
            extras = set(item.keys()) - {"texto", "text", "correspondencia", "match_type", "matchType"}
            if extras:
                raise ErroContratoCanalAds(
                    f"Chaves desconhecidas em 'detalhes.{campo}[{idx}]': {', '.join(sorted(extras))}.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            texto_raw = item.get("texto") if "texto" in item else item.get("text")
            if not isinstance(texto_raw, str):
                raise ErroContratoCanalAds(
                    f"Texto inválido em 'detalhes.{campo}[{idx}]'.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            texto = texto_raw.strip()
            corr_raw = str(
                item.get("correspondencia")
                or item.get("match_type")
                or item.get("matchType")
                or correspondencia_padrao
            ).strip().lower()
            match_type = GOOGLE_CORRESPONDENCIA_MAPA.get(corr_raw, "")
            if not match_type:
                raise ErroContratoCanalAds(
                    f"Correspondência inválida em 'detalhes.{campo}[{idx}]': '{corr_raw}'.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
        else:
            raise ErroContratoCanalAds(
                f"Item inválido em 'detalhes.{campo}[{idx}]'.",
                codigo="spec_invalido",
                campo=f"detalhes.{campo}",
            )

        if not texto or len(texto) > GOOGLE_MAX_CHARS_PALAVRA or _CTRL_CHARS_RE.search(texto):
            raise ErroContratoCanalAds(
                f"Termo inválido em 'detalhes.{campo}[{idx}]' (exige 1 a {GOOGLE_MAX_CHARS_PALAVRA} caracteres sem controle).",
                codigo="spec_invalido",
                campo=f"detalhes.{campo}",
            )
        if len(texto.split()) > GOOGLE_MAX_TERMOS_PALAVRA:
            raise ErroContratoCanalAds(
                f"Palavra-chave em 'detalhes.{campo}[{idx}]' excede {GOOGLE_MAX_TERMOS_PALAVRA} termos (limite Google Ads).",
                codigo="spec_invalido",
                campo=f"detalhes.{campo}",
                acao_ui_necessaria="Validar máximo de 10 palavras por termo em palavras_chave/palavras_negativas na UI Google.",
            )
        chave = (texto.casefold(), match_type)
        if chave in vistos:
            raise ErroContratoCanalAds(
                f"Termo duplicado em 'detalhes.{campo}': '{texto}'.",
                codigo="spec_invalido",
                campo=f"detalhes.{campo}",
            )
        vistos.add(chave)
        saida.append({"texto": texto, "correspondencia": match_type})
    return saida


def _validar_ativos_rsa_google(
    raw: Any,
    *,
    campo: str,
    minimo: int,
    maximo: int,
    max_chars: int,
) -> list[str | dict[str, str]]:
    if not isinstance(raw, (list, tuple)):
        raise ErroContratoCanalAds(
            f"Campo 'detalhes.{campo}' deve ser uma lista.",
            codigo="spec_invalido",
            campo=f"detalhes.{campo}",
        )
    if len(raw) < minimo or len(raw) > maximo:
        raise ErroContratoCanalAds(
            f"Campo 'detalhes.{campo}' exige entre {minimo} e {maximo} itens.",
            codigo="spec_invalido",
            campo=f"detalhes.{campo}",
        )
    saida: list[str | dict[str, str]] = []
    vistos: set[str] = set()
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            texto = item.strip()
            if not texto or len(texto) > max_chars or _CTRL_CHARS_RE.search(texto):
                raise ErroContratoCanalAds(
                    f"Texto inválido em 'detalhes.{campo}[{idx}]' (1 a {max_chars} caracteres).",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            chave = texto.casefold()
            if chave in vistos:
                raise ErroContratoCanalAds(
                    f"Texto duplicado em 'detalhes.{campo}': '{texto}'.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            vistos.add(chave)
            saida.append(texto)
        elif isinstance(item, Mapping):
            extras = set(item.keys()) - {"texto", "text", "fixar", "pinned_field", "pinnedField"}
            if extras:
                raise ErroContratoCanalAds(
                    f"Chaves desconhecidas em 'detalhes.{campo}[{idx}]': {', '.join(sorted(extras))}.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            t_raw = item.get("texto") if "texto" in item else item.get("text")
            if not isinstance(t_raw, str):
                raise ErroContratoCanalAds(
                    f"Texto inválido em 'detalhes.{campo}[{idx}]'.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            texto = t_raw.strip()
            if not texto or len(texto) > max_chars or _CTRL_CHARS_RE.search(texto):
                raise ErroContratoCanalAds(
                    f"Texto inválido em 'detalhes.{campo}[{idx}]' (1 a {max_chars} caracteres).",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            chave = texto.casefold()
            if chave in vistos:
                raise ErroContratoCanalAds(
                    f"Texto duplicado em 'detalhes.{campo}': '{texto}'.",
                    codigo="spec_invalido",
                    campo=f"detalhes.{campo}",
                )
            vistos.add(chave)
            reg: dict[str, str] = {"texto": texto}
            pin = item.get("fixar") or item.get("pinned_field") or item.get("pinnedField")
            if pin:
                reg["fixar"] = str(pin).strip().upper()
            saida.append(reg)
        else:
            raise ErroContratoCanalAds(
                f"Item inválido em 'detalhes.{campo}[{idx}]'.",
                codigo="spec_invalido",
                campo=f"detalhes.{campo}",
            )
    return saida


def traduzir_spec_google_ads(spec: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Traduz o `spec` canônico da UI/core para o contrato fechado de `GoogleAdsOperacao`."""
    topo = _validar_topo_spec(spec)
    core_fp = calcular_hash_spec_core("google_ads", topo)
    det = dict(topo["detalhes"])

    chaves_diario = sorted(set(det.keys()) & _CHAVES_DIARIO_PROIBIDAS)
    if chaves_diario:
        raise ErroContratoCanalAds(
            "Orçamento médio diário é proibido em Google Search: somente teto total nativo (CUSTOM_PERIOD) é aceito.",
            codigo="orcamento_diario_proibido",
            campo="detalhes",
        )
    chaves_estranhas = sorted(set(det.keys()) - _CHAVES_GOOGLE_DETALHES_PERMITIDAS)
    if chaves_estranhas:
        raise ErroContratoCanalAds(
            f"Campos não suportados em 'detalhes' do Google Ads: {', '.join(chaves_estranhas)}.",
            codigo="spec_invalido",
            campo="detalhes",
        )

    marca = str(topo["marca"] or "").strip()
    if not _GOOGLE_SLUG_RE.fullmatch(marca):
        raise ErroContratoCanalAds(
            f"Slug de marca '{marca}' incompatível com Google Ads (exige ^[a-z0-9][a-z0-9-]{{1,62}}$, sem underscore).",
            codigo="spec_invalido",
            campo="marca",
            acao_ui_necessaria="Usar apenas a-z, 0-9 e hífen (2 a 63 chars) nos slugs de marca que operam Google Ads.",
        )

    nome_raw = topo["nome"]
    if not isinstance(nome_raw, str):
        raise ErroContratoCanalAds("Campo 'nome' deve ser string.", codigo="spec_invalido", campo="nome")
    nome = nome_raw.strip()
    if len(nome) < 3 or len(nome) > 128 or _CTRL_CHARS_RE.search(nome):
        raise ErroContratoCanalAds(
            f"Nome da campanha Google Ads deve ter entre 3 e 128 caracteres sem truncamento (recebido: {len(nome)}).",
            codigo="spec_invalido",
            campo="nome",
            acao_ui_necessaria="Restringir nome da campanha na UI/core Google Ads para 3 a 128 caracteres (atual: 2 a 160).",
        )

    inicio_dt = _parse_iso_estrito(topo["inicio"], "inicio")
    fim_dt = _parse_iso_estrito(topo["fim"], "fim")
    if fim_dt <= inicio_dt:
        raise ErroContratoCanalAds(
            "Campo 'fim' deve ser estritamente posterior a 'inicio'.",
            codigo="spec_invalido",
            campo="fim",
        )

    teto = topo["teto_centavos"]
    if isinstance(teto, bool) or not isinstance(teto, int):
        raise ErroContratoCanalAds("Campo 'teto_centavos' deve ser inteiro.", codigo="spec_invalido", campo="teto_centavos")
    if teto < GOOGLE_ORCAMENTO_MIN_CENTAVOS or teto > GOOGLE_ORCAMENTO_MAX_CENTAVOS:
        raise ErroContratoCanalAds(
            f"Campo 'teto_centavos' fora da faixa segura ({GOOGLE_ORCAMENTO_MIN_CENTAVOS}..{GOOGLE_ORCAMENTO_MAX_CENTAVOS}).",
            codigo="spec_invalido",
            campo="teto_centavos",
        )

    formato = str(det.get("formato") or "").strip().lower()
    if formato != "search_responsiva":
        raise ErroContratoCanalAds(
            f"Formato '{formato}' não suportado em Google Ads (apenas 'search_responsiva' com teto total nativo).",
            codigo="formato_nao_suportado",
            campo="detalhes.formato",
        )

    orc_tipo = str(det.get("orcamento_tipo") or "total").strip().lower()
    if orc_tipo != "total":
        raise ErroContratoCanalAds(
            "Orçamento médio diário é proibido: somente 'orcamento_tipo=\"total\"' é aceito.",
            codigo="orcamento_diario_proibido",
            campo="detalhes.orcamento_tipo",
        )

    politica_ue = det.get("politica_ue", False)
    if not isinstance(politica_ue, bool) or politica_ue:
        raise ErroContratoCanalAds(
            "Anúncios políticos na UE não são suportados por este fluxo.",
            codigo="politica_ue_nao_suportada",
            campo="detalhes.politica_ue",
        )

    rede_parceiros = det.get("rede_parceiros_pesquisa", False)
    if not isinstance(rede_parceiros, bool):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.rede_parceiros_pesquisa' deve ser booleano.",
            codigo="spec_invalido",
            campo="detalhes.rede_parceiros_pesquisa",
        )

    # Países ISO-2 -> geoTargetConstants oficiais (fail-closed, sem fallback silencioso)
    paises = _normalizar_lista_paises(det.get("paises"))
    if len(paises) > 20:
        raise ErroContratoCanalAds(
            f"Google Ads aceita no máximo 20 países em 'locais_geo_ids' (informado: {len(paises)}).",
            codigo="spec_invalido",
            campo="detalhes.paises",
            acao_ui_necessaria="Reduzir limite de países na UI/core Google Ads de 25 para no máximo 20.",
        )
    locais_geo_ids: list[str] = []
    nao_mapeados: list[str] = []
    for p in paises:
        gid = PAIS_ISO2_PARA_GOOGLE_GEO_ID.get(p)
        if not gid:
            nao_mapeados.append(p)
        else:
            locais_geo_ids.append(gid)
    if nao_mapeados:
        raise ErroContratoCanalAds(
            f"País(es) sem mapeamento oficial Google geoTargetConstant na ponte: {', '.join(nao_mapeados)}.",
            codigo="pais_nao_mapeado",
            campo="detalhes.paises",
            acao_ui_necessaria="Restringir seletor de países da UI Google Ads aos códigos ISO-2 com geoTargetConstant mapeado.",
        )

    # Idioma -> languageConstants oficial (fail-closed)
    idioma_raw = str(det.get("idioma") or "").strip().lower()
    lang_id = IDIOMA_ISO_PARA_GOOGLE_LANG_ID.get(idioma_raw)
    if not lang_id:
        raise ErroContratoCanalAds(
            f"Idioma '{idioma_raw}' sem mapeamento oficial Google languageConstant (permitidos: {', '.join(sorted(IDIOMA_ISO_PARA_GOOGLE_LANG_ID))}).",
            codigo="idioma_nao_mapeado",
            campo="detalhes.idioma",
        )

    # Correspondência -> EXACT / PHRASE / BROAD preservada em cada palavra-chave
    corr_raw = str(det.get("correspondencia") or "").strip().lower()
    corr_google = GOOGLE_CORRESPONDENCIA_MAPA.get(corr_raw)
    if not corr_google:
        raise ErroContratoCanalAds(
            f"Correspondência inválida em 'detalhes.correspondencia': '{corr_raw}' (use frase, exata ou ampla).",
            codigo="spec_invalido",
            campo="detalhes.correspondencia",
        )
    corr_neg_raw = str(det.get("correspondencia_negativas") or corr_raw).strip().lower()
    corr_neg_google = GOOGLE_CORRESPONDENCIA_MAPA.get(corr_neg_raw)
    if not corr_neg_google:
        raise ErroContratoCanalAds(
            f"Correspondência inválida em 'detalhes.correspondencia_negativas': '{corr_neg_raw}'.",
            codigo="spec_invalido",
            campo="detalhes.correspondencia_negativas",
        )

    palavras_chave = _validar_palavras_google(
        det.get("palavras_chave"),
        campo="palavras_chave",
        correspondencia_padrao=corr_google,
        minimo=1,
        maximo=min(GOOGLE_MAX_PALAVRAS_CHAVE, CORE_MAX_LISTA_SANITIZADA),
    )
    palavras_negativas = _validar_palavras_google(
        det.get("palavras_negativas"),
        campo="palavras_negativas",
        correspondencia_padrao=corr_neg_google,
        minimo=0,
        maximo=GOOGLE_MAX_PALAVRAS_NEGATIVAS,
    )

    total_criterios_camp = len(locais_geo_ids) + 1 + len(palavras_negativas)
    if total_criterios_camp > CORE_MAX_LISTA_SANITIZADA:
        raise ErroContratoCanalAds(
            f"Total de critérios de campanha ({total_criterios_camp}) excede o limite de preservação de recibo do core ({CORE_MAX_LISTA_SANITIZADA} itens).",
            codigo="limite_recibo_core_excedido",
            campo="detalhes.palavras_negativas",
            acao_ui_necessaria="Manter países + idioma + palavras_negativas <= 60 ou remover truncamento de listas em _sanitizar_estrutura para recibos.",
        )

    # Estratégia de lance e CPC máximo
    est_raw = str(det.get("estrategia_lance") or "").strip().lower()
    est_google = GOOGLE_ESTRATEGIA_MAPA.get(est_raw)
    if not est_google:
        raise ErroContratoCanalAds(
            f"Estratégia de lance não suportada em Google Ads: '{est_raw}' (use maximizar_cliques ou cpc_manual).",
            codigo="spec_invalido",
            campo="detalhes.estrategia_lance",
        )

    cpc_raw = det.get("cpc_maximo_centavos")
    cpc_cent: int | None = None
    if cpc_raw is not None and cpc_raw != "":
        if isinstance(cpc_raw, bool) or not isinstance(cpc_raw, int):
            raise ErroContratoCanalAds(
                "Campo 'detalhes.cpc_maximo_centavos' deve ser inteiro em centavos.",
                codigo="spec_invalido",
                campo="detalhes.cpc_maximo_centavos",
            )
        if cpc_raw < 1:
            raise ErroContratoCanalAds(
                "Campo 'detalhes.cpc_maximo_centavos' deve ser positivo.",
                codigo="spec_invalido",
                campo="detalhes.cpc_maximo_centavos",
            )
        if cpc_raw > teto:
            raise ErroContratoCanalAds(
                f"CPC máximo ({cpc_raw} centavos) não pode exceder o teto total da campanha ({teto} centavos).",
                codigo="spec_invalido",
                campo="detalhes.cpc_maximo_centavos",
                acao_ui_necessaria="Validar na UI/core Google Ads que cpc_maximo_centavos <= teto_centavos.",
            )
        cpc_cent = cpc_raw
    if est_google == "manual_cpc" and cpc_cent is None:
        raise ErroContratoCanalAds(
            "Estratégia 'cpc_manual' ('manual_cpc') exige 'detalhes.cpc_maximo_centavos' explícito.",
            codigo="spec_invalido",
            campo="detalhes.cpc_maximo_centavos",
        )

    # Criativo RSA: títulos, descrições e caminhos
    titulos = _validar_ativos_rsa_google(
        det.get("titulos"),
        campo="titulos",
        minimo=GOOGLE_RSA_MIN_TITULOS,
        maximo=GOOGLE_RSA_MAX_TITULOS,
        max_chars=GOOGLE_RSA_MAX_CHARS_TITULO,
    )
    descricoes = _validar_ativos_rsa_google(
        det.get("descricoes"),
        campo="descricoes",
        minimo=GOOGLE_RSA_MIN_DESCRICOES,
        maximo=GOOGLE_RSA_MAX_DESCRICOES,
        max_chars=GOOGLE_RSA_MAX_CHARS_DESCRICAO,
    )

    c1 = str(det.get("caminho_exibicao_1") or "").strip()
    c2 = str(det.get("caminho_exibicao_2") or "").strip()
    if c1 and (len(c1) > GOOGLE_RSA_MAX_CHARS_CAMINHO or not _GOOGLE_CAMINHO_RE.fullmatch(c1)):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.caminho_exibicao_1' inválido para Google Ads (máx. 15 caracteres alfanuméricos/._-).",
            codigo="spec_invalido",
            campo="detalhes.caminho_exibicao_1",
        )
    if c2 and (len(c2) > GOOGLE_RSA_MAX_CHARS_CAMINHO or not _GOOGLE_CAMINHO_RE.fullmatch(c2)):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.caminho_exibicao_2' inválido para Google Ads (máx. 15 caracteres alfanuméricos/._-).",
            codigo="spec_invalido",
            campo="detalhes.caminho_exibicao_2",
        )
    if c2 and not c1:
        raise ErroContratoCanalAds(
            "Campo 'detalhes.caminho_exibicao_2' exige 'detalhes.caminho_exibicao_1' preenchido (sem descarte silencioso).",
            codigo="spec_invalido",
            campo="detalhes.caminho_exibicao_2",
            acao_ui_necessaria="Exigir 'caminho_exibicao_1' preenchido quando 'caminho_exibicao_2' for informado na UI/core Google.",
        )

    anuncio: dict[str, Any] = {
        "titulos": titulos,
        "descricoes": descricoes,
    }
    if c1:
        anuncio["caminho1"] = c1
    if c2:
        anuncio["caminho2"] = c2

    # Amarra revisao_id determinístico ao hash do spec canônico do core (nunca vazio,
    # evitando também a corrupção de string vazia em sanitizar_texto_canal do core).
    rev_raw = str(det.get("revisao_id") or "").strip()
    if rev_raw:
        if not _GOOGLE_REVISAO_ID_RE.fullmatch(rev_raw):
            raise ErroContratoCanalAds(
                "Campo 'detalhes.revisao_id' fora do padrão permitido.",
                codigo="spec_invalido",
                campo="detalhes.revisao_id",
            )
        revisao_id = rev_raw
    else:
        revisao_id = f"fp:{core_fp[:32]}"

    detalhes_adaptador: dict[str, Any] = {
        "formato": "search_responsiva",
        "revisao_id": revisao_id,
        "estrategia_lance": est_google,
        "rede_parceiros_pesquisa": rede_parceiros,
        "locais_geo_ids": locais_geo_ids,
        "idiomas_ids": [lang_id],
        "palavras_chave": palavras_chave,
        "palavras_negativas": palavras_negativas,
        "anuncio": anuncio,
        "politica_ue": False,
        "orcamento_tipo": "total",
    }
    if cpc_cent is not None:
        detalhes_adaptador["cpc_max_centavos"] = cpc_cent
    if det.get("grupo_nome") is not None and str(det.get("grupo_nome")).strip() != "":
        detalhes_adaptador["grupo_nome"] = str(det["grupo_nome"]).strip()

    spec_adaptador = {
        "marca": marca,
        "nome": nome,
        "url": str(topo["url"]).strip(),
        "inicio": str(topo["inicio"]).strip(),
        "fim": str(topo["fim"]).strip(),
        "teto_centavos": teto,
        "detalhes": detalhes_adaptador,
    }
    meta = {
        "provedor": "google_ads",
        "core_spec_sha256": core_fp,
        "adapter_spec_sha256": calcular_hash_json_canonico(spec_adaptador),
        "revisao_id": revisao_id,
        "paises_origem": paises,
        "idioma_origem": idioma_raw,
        "correspondencia_origem": corr_raw,
    }
    return spec_adaptador, meta


def traduzir_spec_tiktok_ads(spec: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Traduz o `spec` canônico da UI/core para o contrato fechado de `TikTokAdsOperacao`."""
    topo = _validar_topo_spec(spec)
    core_fp = calcular_hash_spec_core("tiktok_ads", topo)
    det = dict(topo["detalhes"])

    chaves_diario = sorted(set(det.keys()) & _CHAVES_DIARIO_PROIBIDAS)
    if chaves_diario:
        raise ErroContratoCanalAds(
            "Orçamento diário ou CBO (budget_optimize_on) é proibido: TikTok exige BUDGET_MODE_TOTAL sem CBO.",
            codigo="orcamento_diario_proibido",
            campo="detalhes",
        )
    if "tiktok_item_id" in det:
        raise ErroContratoCanalAds(
            "Impulsionamento de post orgânico via 'tiktok_item_id' não é suportado; use vídeo da biblioteca ('video_id').",
            codigo="formato_nao_suportado",
            campo="detalhes.tiktok_item_id",
        )
    chaves_estranhas = sorted(set(det.keys()) - _CHAVES_TIKTOK_DETALHES_PERMITIDAS)
    if chaves_estranhas:
        raise ErroContratoCanalAds(
            f"Campos não suportados em 'detalhes' do TikTok Ads: {', '.join(chaves_estranhas)}.",
            codigo="spec_invalido",
            campo="detalhes",
        )

    marca = str(topo["marca"] or "").strip()
    if not marca.isascii() or not _TIKTOK_SLUG_RE.fullmatch(marca):
        raise ErroContratoCanalAds(
            f"Slug de marca '{marca}' inválido para TikTok Ads (exige ASCII ^[a-z0-9][a-z0-9_-]{{0,63}}$).",
            codigo="spec_invalido",
            campo="marca",
        )

    nome_raw = topo["nome"]
    if not isinstance(nome_raw, str):
        raise ErroContratoCanalAds("Campo 'nome' deve ser string.", codigo="spec_invalido", campo="nome")
    nome = re.sub(r"\s+", " ", nome_raw).strip()
    if not (1 <= len(nome) <= 200) or _CTRL_CHARS_RE.search(nome):
        raise ErroContratoCanalAds("Campo 'nome' inválido para TikTok Ads (1 a 200 caracteres).", codigo="spec_invalido", campo="nome")

    inicio_dt = _parse_iso_estrito(topo["inicio"], "inicio")
    fim_dt = _parse_iso_estrito(topo["fim"], "fim")
    if inicio_dt.microsecond != 0 or fim_dt.microsecond != 0:
        raise ErroContratoCanalAds(
            "Datas do TikTok Ads exigem precisão de segundos (sem microssegundos).",
            codigo="spec_invalido",
            campo="inicio",
        )
    if fim_dt <= inicio_dt:
        raise ErroContratoCanalAds(
            "Campo 'fim' deve ser estritamente posterior a 'inicio'.",
            codigo="spec_invalido",
            campo="fim",
        )
    if (fim_dt - inicio_dt) > dt.timedelta(days=TIKTOK_DURACAO_MAX_CAMPANHA_DIAS):
        raise ErroContratoCanalAds(
            f"Duração da campanha TikTok Ads excede o limite de {TIKTOK_DURACAO_MAX_CAMPANHA_DIAS} dias.",
            codigo="spec_invalido",
            campo="fim",
            acao_ui_necessaria="Limitar duração máxima na UI/core TikTok Ads para 366 dias.",
        )

    teto = topo["teto_centavos"]
    if isinstance(teto, bool) or not isinstance(teto, int):
        raise ErroContratoCanalAds("Campo 'teto_centavos' deve ser inteiro.", codigo="spec_invalido", campo="teto_centavos")
    if teto < TIKTOK_ORCAMENTO_MIN_CENTAVOS or teto > TIKTOK_ORCAMENTO_MAX_CENTAVOS:
        raise ErroContratoCanalAds(
            f"Campo 'teto_centavos' fora da faixa segura ({TIKTOK_ORCAMENTO_MIN_CENTAVOS}..{TIKTOK_ORCAMENTO_MAX_CENTAVOS}).",
            codigo="spec_invalido",
            campo="teto_centavos",
        )

    formato = str(det.get("formato") or "").strip().lower()
    if formato != "trafego_video_existente":
        raise ErroContratoCanalAds(
            f"Formato '{formato}' não suportado em TikTok Ads (apenas 'trafego_video_existente').",
            codigo="formato_nao_suportado",
            campo="detalhes.formato",
        )

    # Idioma: TikTokAdsOperacao não envia `languages` em adgroup/create/.
    # Descartar um idioma aprovado ampliaria silenciosamente a audiência -> fail-closed!
    idioma_raw = det.get("idioma")
    idioma_norm = str(idioma_raw).strip().lower() if idioma_raw is not None else ""
    if idioma_norm not in _IDIOMAS_SEM_RESTRICAO_TIKTOK:
        raise ErroContratoCanalAds(
            f"Filtro de idioma '{idioma_norm}' aprovado no rascunho não é suportado por TikTokAdsOperacao "
            "(o adaptador não envia 'languages' em adgroup/create/, o que ampliaria a audiência silenciosamente).",
            codigo="idioma_nao_suportado_tiktok",
            campo="detalhes.idioma",
            acao_ui_necessaria=(
                "Remover filtro de idioma do formulário TikTok (ou permitir 'todos'/vazio para TikTok em "
                "anuncios_canais.validar_detalhes_canal) até que TikTokAdsOperacao suporte 'languages'."
            ),
        )

    # Vídeo existente na biblioteca
    video_id = str(det.get("video_id") or "").strip()
    if not video_id.isascii() or not _TIKTOK_VIDEO_ID_RE.fullmatch(video_id):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.video_id' inválido para TikTok Marketing API (exige 6 a 128 caracteres ASCII em [A-Za-z0-9_-]).",
            codigo="spec_invalido",
            campo="detalhes.video_id",
            acao_ui_necessaria="Alinhar regex de video_id em anuncios_canais.py para ^[A-Za-z0-9_-]{6,128}$.",
        )

    # Identidade autorizada (fail-closed para conta_customizada / CUSTOMIZED_USER)
    id_tipo_raw = str(det.get("identidade_tipo") or "").strip().lower()
    if id_tipo_raw in ("conta_customizada", "customized_user"):
        raise ErroContratoCanalAds(
            "Opção 'conta_customizada' (CUSTOMIZED_USER) não é suportada pelo adaptador TikTok Ads v1.3; "
            "somente identidades autorizadas verificáveis em identity/get/ (TT_USER, BC_AUTH_TT ou AUTH_CODE) são permitidas.",
            codigo="identidade_tipo_nao_suportado",
            campo="detalhes.identidade_tipo",
            acao_ui_necessaria=(
                "Remover 'conta_customizada' de TIKTOK_IDENTIDADES na UI/core e expor apenas TT_USER, BC_AUTH_TT "
                "(com campo identity_authorized_bc_id) e AUTH_CODE, exigindo identidade_id obrigatório."
            ),
        )
    identity_type = TIKTOK_IDENTIDADE_TIPO_MAPA.get(id_tipo_raw)
    if not identity_type or identity_type not in TIKTOK_IDENTITY_TYPES_AUTORIZADOS:
        raise ErroContratoCanalAds(
            f"Tipo de identidade TikTok não suportado: '{id_tipo_raw}' (permitidos: TT_USER, BC_AUTH_TT, AUTH_CODE).",
            codigo="identidade_tipo_nao_suportado",
            campo="detalhes.identidade_tipo",
        )

    identity_id = str(det.get("identidade_id") or "").strip()
    if not identity_id or not identity_id.isascii() or not _TIKTOK_IDENTITY_ID_RE.fullmatch(identity_id):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.identidade_id' é obrigatório e deve ter 3 a 128 caracteres ASCII em [A-Za-z0-9_-].",
            codigo="spec_invalido",
            campo="detalhes.identidade_id",
            acao_ui_necessaria="Tornar 'identidade_id' obrigatório para todos os tipos TikTok e alinhar regex para ^[A-Za-z0-9_-]{3,128}$.",
        )

    bc_raw = det.get("identity_authorized_bc_id")
    bc_id: str | None = None
    if bc_raw is not None and str(bc_raw).strip() != "":
        bc_limpo = str(bc_raw).strip()
        if not bc_limpo.isascii() or not _TIKTOK_BC_ID_RE.fullmatch(bc_limpo):
            raise ErroContratoCanalAds(
                "Campo 'detalhes.identity_authorized_bc_id' deve ser um ID numérico ASCII válido.",
                codigo="spec_invalido",
                campo="detalhes.identity_authorized_bc_id",
            )
        if identity_type != "BC_AUTH_TT":
            raise ErroContratoCanalAds(
                "Campo 'detalhes.identity_authorized_bc_id' só é permitido quando a identidade é 'BC_AUTH_TT'.",
                codigo="spec_invalido",
                campo="detalhes.identity_authorized_bc_id",
            )
        bc_id = bc_limpo

    identidade_nome = re.sub(r"\s+", " ", str(det.get("identidade_nome") or "")).strip()

    texto_anuncio_raw = det.get("texto_anuncio")
    if not isinstance(texto_anuncio_raw, str):
        raise ErroContratoCanalAds("Campo 'detalhes.texto_anuncio' deve ser texto.", codigo="spec_invalido", campo="detalhes.texto_anuncio")
    texto_anuncio = re.sub(r"\s+", " ", texto_anuncio_raw).strip()
    if not (1 <= len(texto_anuncio) <= 100) or _CTRL_CHARS_RE.search(texto_anuncio):
        raise ErroContratoCanalAds(
            "Campo 'detalhes.texto_anuncio' deve ter entre 1 e 100 caracteres.",
            codigo="spec_invalido",
            campo="detalhes.texto_anuncio",
        )

    # CTA: traduz alias legado da UI (`DOWNLOAD` -> `DOWNLOAD_NOW`), mantendo enum fechado
    cta_raw = str(det.get("cta") or "").strip().upper()
    cta_trad = TIKTOK_CTA_ALIAS_MAPA.get(cta_raw, cta_raw)
    if cta_trad not in TIKTOK_CTAS_VALIDOS:
        raise ErroContratoCanalAds(
            f"CTA '{cta_raw}' não suportado pelo adaptador TikTok Ads (permitidos: {', '.join(TIKTOK_CTAS_VALIDOS)}).",
            codigo="spec_invalido",
            campo="detalhes.cta",
            acao_ui_necessaria="Atualizar 'DOWNLOAD' para 'DOWNLOAD_NOW' em TIKTOK_CTAS da UI/core.",
        )

    # Países ISO-2 -> location_ids numéricos oficiais (fail-closed)
    paises = _normalizar_lista_paises(det.get("paises"))
    location_ids: list[str] = []
    nao_mapeados: list[str] = []
    for p in paises:
        lid = PAIS_ISO2_PARA_TIKTOK_LOCATION_ID.get(p)
        if not lid:
            nao_mapeados.append(p)
        else:
            location_ids.append(lid)
    if nao_mapeados:
        raise ErroContratoCanalAds(
            f"País(es) sem mapeamento oficial TikTok location_id na ponte: {', '.join(nao_mapeados)}.",
            codigo="pais_nao_mapeado",
            campo="detalhes.paises",
            acao_ui_necessaria="Restringir seletor de países da UI TikTok Ads aos códigos ISO-2 com location_id mapeado.",
        )

    # Faixa etária -> age_groups (>= 18 anos, sem ampliar audiência)
    age_groups: list[str]
    if det.get("faixas_etarias") is not None:
        raw_faixas = det.get("faixas_etarias")
        if not isinstance(raw_faixas, (list, tuple)) or not raw_faixas:
            raise ErroContratoCanalAds(
                "Campo 'detalhes.faixas_etarias' deve ser lista não vazia.",
                codigo="spec_invalido",
                campo="detalhes.faixas_etarias",
            )
        ag_set: list[str] = []
        for fx in raw_faixas:
            fx_str = str(fx or "").strip()
            fx_low = fx_str.lower()
            fx_up = fx_str.upper()
            if fx_low in TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS:
                for g in TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS[fx_low]:
                    if g not in ag_set:
                        ag_set.append(g)
            elif fx_up in TIKTOK_AGE_GROUPS_VALIDOS:
                if fx_up not in ag_set:
                    ag_set.append(fx_up)
            else:
                raise ErroContratoCanalAds(
                    f"Faixa etária não suportada ou proibida em TikTok Ads: '{fx_str}'.",
                    codigo="spec_invalido",
                    campo="detalhes.faixas_etarias",
                )
        age_groups = ag_set
        if det.get("faixa_etaria") is not None and str(det.get("faixa_etaria")).strip() != "":
            fx_single = str(det["faixa_etaria"]).strip().lower()
            esperado_single = TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS.get(fx_single)
            if esperado_single is None or sorted(esperado_single) != sorted(age_groups):
                raise ErroContratoCanalAds(
                    "Campos 'faixa_etaria' e 'faixas_etarias' conflitam no mesmo spec.",
                    codigo="spec_invalido",
                    campo="detalhes.faixa_etaria",
                )
    else:
        fx_raw = str(det.get("faixa_etaria") or "").strip().lower()
        mapped = TIKTOK_FAIXA_ETARIA_PARA_AGE_GROUPS.get(fx_raw)
        if not mapped:
            raise ErroContratoCanalAds(
                f"Faixa etária não suportada em TikTok Ads: '{fx_raw}'.",
                codigo="spec_invalido",
                campo="detalhes.faixa_etaria",
            )
        age_groups = list(mapped)

    detalhes_adaptador: dict[str, Any] = {
        "video_id": video_id,
        "identity_id": identity_id,
        "identity_type": identity_type,
        "texto_anuncio": texto_anuncio,
        "cta": cta_trad,
        "location_ids": location_ids,
        "age_groups": age_groups,
    }
    if bc_id is not None:
        detalhes_adaptador["identity_authorized_bc_id"] = bc_id
    if det.get("cover_image_id") is not None and str(det.get("cover_image_id")).strip() != "":
        cov = str(det["cover_image_id"]).strip()
        if not cov.isascii() or not _TIKTOK_IMAGE_ID_RE.fullmatch(cov):
            raise ErroContratoCanalAds(
                "Campo 'detalhes.cover_image_id' inválido.",
                codigo="spec_invalido",
                campo="detalhes.cover_image_id",
            )
        detalhes_adaptador["cover_image_id"] = cov
    if det.get("gender") is not None and str(det.get("gender")).strip() != "":
        gen = str(det["gender"]).strip().upper()
        if gen not in TIKTOK_GENDERS_VALIDOS:
            raise ErroContratoCanalAds(
                f"Campo 'detalhes.gender' inválido: '{gen}'.",
                codigo="spec_invalido",
                campo="detalhes.gender",
            )
        detalhes_adaptador["gender"] = gen
    if det.get("billing_event") is not None and str(det.get("billing_event")).strip() != "":
        be = str(det["billing_event"]).strip().upper()
        if be not in TIKTOK_BILLING_EVENTS_PERMITIDOS:
            raise ErroContratoCanalAds(
                f"Campo 'detalhes.billing_event' inválido: '{be}'.",
                codigo="spec_invalido",
                campo="detalhes.billing_event",
            )
        detalhes_adaptador["billing_event"] = be
    if det.get("adgroup_nome") is not None and str(det.get("adgroup_nome")).strip() != "":
        detalhes_adaptador["adgroup_nome"] = str(det["adgroup_nome"]).strip()
    if det.get("anuncio_nome") is not None and str(det.get("anuncio_nome")).strip() != "":
        detalhes_adaptador["anuncio_nome"] = str(det["anuncio_nome"]).strip()

    spec_adaptador = {
        "marca": marca,
        "nome": nome,
        "url": str(topo["url"]).strip(),
        "inicio": str(topo["inicio"]).strip(),
        "fim": str(topo["fim"]).strip(),
        "teto_centavos": teto,
        "detalhes": detalhes_adaptador,
    }
    meta = {
        "provedor": "tiktok_ads",
        "core_spec_sha256": core_fp,
        "adapter_spec_sha256": calcular_hash_json_canonico(spec_adaptador),
        "identidade_nome_esperado": identidade_nome,
        "identidade_tipo_origem": id_tipo_raw,
        "cta_origem": cta_raw,
        "cta_traduzido": cta_trad,
        "paises_origem": paises,
    }
    return spec_adaptador, meta


def traduzir_spec_para_adaptador(
    provedor: str,
    spec: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    prov = normalizar_provedor_ponte(provedor)
    if prov == "google_ads":
        return traduzir_spec_google_ads(spec)
    return traduzir_spec_tiktok_ads(spec)


def _contem_sentinela_corrompida(val: Any) -> bool:
    if isinstance(val, str):
        return val in _SENTINELAS_CORROMPIDAS
    if isinstance(val, Mapping):
        return any(_contem_sentinela_corrompida(v) for v in val.values())
    if isinstance(val, (list, tuple)):
        return any(_contem_sentinela_corrompida(v) for v in val)
    return False


def _verificar_limites_persistencia_core(recibo_nativo: Mapping[str, Any]) -> None:
    """Confirma que o recibo nativo não sofrerá truncamento/corrupção em `_sanitizar_estrutura`."""
    def _walk(node: Any, caminho: str, prof: int) -> None:
        if prof > 4:
            raise ErroContratoCanalAds(
                f"Recibo nativo excede profundidade segura de persistência no core em '{caminho}'.",
                codigo="recibo_excede_limite_core",
                incerto=True,
            )
        if isinstance(node, Mapping):
            for k, v in node.items():
                if len(str(k)) > 80:
                    raise ErroContratoCanalAds(
                        f"Chave de recibo excede 80 caracteres em '{caminho}'.",
                        codigo="recibo_excede_limite_core",
                        incerto=True,
                    )
                _walk(v, f"{caminho}.{k}", prof + 1)
        elif isinstance(node, (list, tuple)):
            if len(node) > CORE_MAX_LISTA_SANITIZADA:
                raise ErroContratoCanalAds(
                    f"Lista '{caminho}' no recibo tem {len(node)} itens (limite do sanitizador do core: {CORE_MAX_LISTA_SANITIZADA}).",
                    codigo="recibo_excede_limite_core",
                    incerto=True,
                )
            for idx, item in enumerate(node):
                _walk(item, f"{caminho}[{idx}]", prof + 1)
        elif isinstance(node, str):
            if node == "":
                raise ErroContratoCanalAds(
                    f"Campo textual vazio '{caminho}' no recibo seria corrompido por sanitizar_texto_canal no core.",
                    codigo="recibo_campo_vazio_inseguro",
                    incerto=True,
                )
            if len(node) > CORE_MAX_STRING_SANITIZADA:
                raise ErroContratoCanalAds(
                    f"Campo '{caminho}' no recibo excede {CORE_MAX_STRING_SANITIZADA} caracteres (truncamento no core).",
                    codigo="recibo_excede_limite_core",
                    incerto=True,
                )

    _walk(recibo_nativo, "recibo", 1)


def validar_integridade_recibo_persistido(
    provedor: str,
    spec: Mapping[str, Any],
    recibo: Any,
    *,
    conta_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Valida recibo completo e vínculo criptográfico com `spec` antes de qualquer operação pós-criação."""
    prov = normalizar_provedor_ponte(provedor)
    conta_norm = _normalizar_conta_id_ponte(prov, conta_id)
    _spec_adapt, meta = traduzir_spec_para_adaptador(prov, spec)

    if not isinstance(recibo, Mapping):
        raise ErroContratoCanalAds(
            "Recibo operacional ausente ou inválido.",
            codigo="recibo_invalido_ou_preexistente",
        )

    vinculo = recibo.get("vinculo_ponte")
    if not isinstance(vinculo, Mapping):
        raise ErroContratoCanalAds(
            "Recibo sem 'vinculo_ponte': não comprova vínculo íntegro com o spec aprovado nesta revisão.",
            codigo="recibo_sem_vinculo_spec",
        )

    recibo_nativo = recibo.get("recibo")
    if not isinstance(recibo_nativo, Mapping):
        raise ErroContratoCanalAds(
            "Recibo persistido não contém o bloco 'recibo' completo do adaptador.",
            codigo="recibo_truncado_ou_incompleto",
            incerto=True,
        )
    recibo_nativo_d = copy.deepcopy(dict(recibo_nativo))

    if _contem_sentinela_corrompida(recibo_nativo_d) or _contem_sentinela_corrompida(vinculo):
        raise ErroContratoCanalAds(
            "Recibo persistido contém marcador de truncamento/corrupção do sanitizador.",
            codigo="recibo_truncado_ou_adulterado",
            incerto=True,
        )

    if vinculo.get("versao") != PONTE_VERSAO or str(vinculo.get("provedor") or "") != prov:
        raise ErroContratoCanalAds(
            "Vínculo do recibo pertence a outro provedor ou versão incompatível.",
            codigo="recibo_vinculo_divergente",
        )

    conta_vinc = _normalizar_conta_id_ponte(prov, str(vinculo.get("conta_id") or ""))
    if conta_vinc != conta_norm:
        raise ErroContratoCanalAds(
            "Conta registrada no vínculo do recibo diverge da conta operacional ativa.",
            codigo="conta_divergente",
        )

    # Integridade exata do recibo nativo contra truncamento/adulteração
    recibo_sha_esp = str(vinculo.get("recibo_sha256") or "")
    recibo_sha_atual = calcular_hash_json_canonico(recibo_nativo_d)
    if not recibo_sha_esp or not hmac.compare_digest(recibo_sha_atual, recibo_sha_esp):
        raise ErroContratoCanalAds(
            "Hash do recibo nativo diverge do selo original (possível truncamento ou adulteração no banco).",
            codigo="recibo_truncado_ou_adulterado",
            incerto=True,
        )

    # Vínculo criptográfico entre spec (core + adaptador) e recibo
    if not hmac.compare_digest(str(vinculo.get("core_spec_sha256") or ""), meta["core_spec_sha256"]):
        raise ErroContratoCanalAds(
            "Hash do spec canônico atual diverge do spec selado no recibo.",
            codigo="spec_divergente_do_recibo",
        )
    if not hmac.compare_digest(str(vinculo.get("adapter_spec_sha256") or ""), meta["adapter_spec_sha256"]):
        raise ErroContratoCanalAds(
            "Hash do spec traduzido atual diverge do spec selado no recibo.",
            codigo="spec_divergente_do_recibo",
        )

    # Consistência de IDs no recibo nativo e no envelope do core
    id_vinc = str(vinculo.get("id") or "").strip()
    id_topo = str(recibo.get("id") or "").strip()
    id_nat = str(recibo_nativo_d.get("campanha_id") or recibo_nativo_d.get("id") or "").strip()
    if not id_vinc or not id_nat or id_vinc != id_nat or (id_topo and id_topo != id_vinc):
        raise ErroContratoCanalAds(
            "ID nativo da campanha no recibo diverge entre envelope, vínculo e recibo do adaptador.",
            codigo="recibo_id_divergente",
            incerto=True,
        )

    # Conferência específica por provedor
    if prov == "google_ads":
        if recibo_nativo_d.get("criado_pelo_social") is not True or recibo_nativo_d.get("origem") != GOOGLE_RECIBO_ORIGEM:
            raise ErroContratoCanalAds(
                "Recibo Google Ads não comprova criação pela revisão do Social.",
                codigo="recibo_invalido_ou_preexistente",
            )
        if str(recibo_nativo_d.get("conta_id") or "") != conta_norm:
            raise ErroContratoCanalAds(
                "Conta no recibo nativo Google Ads diverge da conta ativa.",
                codigo="conta_divergente",
            )
        if str(recibo_nativo_d.get("revisao_id") or "") != meta["revisao_id"]:
            raise ErroContratoCanalAds(
                "Revisão no recibo nativo Google Ads diverge da revisão do spec.",
                codigo="spec_divergente_do_recibo",
            )
    else:
        for campo_obrig in ("conta_id", "campanha_id", "adgroup_id", "ad_id"):
            if not str(recibo_nativo_d.get(campo_obrig) or "").strip():
                raise ErroContratoCanalAds(
                    f"Recibo nativo TikTok Ads incompleto: campo '{campo_obrig}' ausente.",
                    codigo="recibo_truncado_ou_incompleto",
                    incerto=True,
                )
        if str(recibo_nativo_d.get("conta_id") or "") != conta_norm:
            raise ErroContratoCanalAds(
                "Conta no recibo nativo TikTok Ads diverge da conta ativa.",
                codigo="conta_divergente",
            )

    return recibo_nativo_d, dict(vinculo)


def _erro_contrato_para_dict(
    exc: ErroContratoCanalAds,
    *,
    provedor: str,
    conta_id: str,
    id_nativo: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "provedor": provedor,
        "conta_id": conta_id,
        "codigo": exc.codigo,
        "codigo_erro": exc.codigo,
        "erro": str(exc),
        "incerto": exc.incerto,
    }
    if exc.campo:
        out["campo"] = exc.campo
    if exc.acao_ui_necessaria:
        out["acao_ui_necessaria"] = exc.acao_ui_necessaria
    if id_nativo:
        out["id"] = id_nativo
    return out


def _normalizar_erro_adaptador(
    resp: Any,
    *,
    provedor: str,
    conta_id: str,
    mutante: bool,
    id_esperado: str | None = None,
) -> dict[str, Any]:
    if not isinstance(resp, Mapping):
        return {
            "ok": False,
            "provedor": provedor,
            "conta_id": conta_id,
            "codigo": "resposta_adaptador_invalida",
            "codigo_erro": "resposta_adaptador_invalida",
            "erro": "Adaptador retornou tipo inválido (esperado dict).",
            "incerto": mutante,
            **({"id": id_esperado} if id_esperado else {}),
        }

    ok_original = resp.get("ok")
    out = copy.deepcopy(dict(resp))
    # Confere se o retorno de erro trouxe conta divergente; se sim, descarta IDs/recibo não confiáveis.
    conta_divergente = False
    for bloco_chk in (out, out.get("recibo") if isinstance(out.get("recibo"), Mapping) else None):
        if not isinstance(bloco_chk, Mapping):
            continue
        for campo_c in ("conta_id", "account_id", "customer_id", "advertiser_id"):
            val_c = bloco_chk.get(campo_c)
            if val_c is not None and str(val_c).strip() != "":
                try:
                    c_norm = _normalizar_conta_id_ponte(provedor, str(val_c))
                except ErroContratoCanalAds:
                    c_norm = ""
                if c_norm != conta_id:
                    conta_divergente = True
                    break
        if conta_divergente:
            break

    if conta_divergente:
        for campo_strip in ("id", "campanha_id", "campaign_id", "adgroup_id", "grupo_id", "ad_id", "anuncio_id", "orcamento_id", "recibo"):
            out.pop(campo_strip, None)
        out["ok"] = False
        out["provedor"] = provedor
        out["conta_id"] = conta_id
        out["codigo"] = "conta_divergente"
        out["codigo_erro"] = "conta_divergente"
        out["erro"] = "Identidade da conta retornada pelo adaptador diverge da conta operacional autorizada."
        out["incerto"] = mutante
        out["conta_divergente"] = True
        if id_esperado:
            out["id"] = id_esperado
        return out

    cod = str(out.get("codigo") or out.get("codigo_erro") or out.get("code") or "erro_provedor").strip()
    out["ok"] = False
    out["provedor"] = provedor
    out["conta_id"] = conta_id
    out["codigo"] = cod
    out["codigo_erro"] = cod
    if not out.get("erro"):
        out["erro"] = str(out.get("mensagem") or out.get("message") or f"Operação recusada ({cod}).")

    # Em mutações, falha parcial no provedor (ex.: TikTok criou campanha mas falhou grupo/anúncio
    # ou ativação/pausa parcial) DEVE sinalizar incerto=True para o core bloquear retry cego.
    parcial = bool(out.get("parcial"))
    incerto = bool(out.get("incerto")) or (mutante and parcial)
    if mutante and ok_original is not False:
        incerto = True
    out["incerto"] = incerto
    if id_esperado and not out.get("id"):
        out["id"] = id_esperado
    return out


def validar_resposta_campanha_pai(
    provedor: str,
    conta_id: str,
    campanha_id: str,
    resp: Any,
    *,
    exigir_pausado: bool = False,
) -> dict[str, Any]:
    """Valida estritamente resposta de `inspecionar_campanha_pai` / `conter_campanha_pai`.

    Exige `{ok: True, conta_id: <exata>, id: <exato>, status: PAUSED|ENABLED (Google) ou DISABLE|ENABLE (TikTok)}`.
    Para contenção (`exigir_pausado=True`), exige estritamente `PAUSED` (Google) ou `DISABLE` (TikTok).
    """
    prov = normalizar_provedor_ponte(provedor)
    conta_norm = _normalizar_conta_id_ponte(prov, conta_id)
    if not isinstance(campanha_id, str) or not _ID_CAMPANHA_PAI_RE.fullmatch(campanha_id.strip()):
        return {
            "ok": False,
            "provedor": prov,
            "conta_id": conta_norm,
            "codigo": "campanha_id_invalido",
            "codigo_erro": "campanha_id_invalido",
            "erro": "ID nativo da campanha pai é obrigatório e inválido.",
            "incerto": False,
        }
    cid = campanha_id.strip()

    if not isinstance(resp, Mapping) or resp.get("ok") is not True:
        return _normalizar_erro_adaptador(
            resp, provedor=prov, conta_id=conta_norm, mutante=exigir_pausado, id_esperado=cid
        )

    # Conta DEVE vir explicitamente em `conta_id` e bater com a conta autorizada (sem divergência)
    raw_conta = resp.get("conta_id")
    if not isinstance(raw_conta, str) or not raw_conta.strip():
        return {
            "ok": False,
            "provedor": prov,
            "conta_id": conta_norm,
            "id": cid,
            "codigo": "conta_id_ausente",
            "codigo_erro": "conta_id_ausente",
            "erro": "Resposta de operação da campanha pai omitiu 'conta_id' obrigatório.",
            "incerto": True,
        }
    for campo_c in ("conta_id", "account_id", "customer_id", "advertiser_id"):
        val_c = resp.get(campo_c)
        if val_c is not None and str(val_c).strip() != "":
            try:
                c_norm = _normalizar_conta_id_ponte(prov, str(val_c))
            except ErroContratoCanalAds:
                c_norm = ""
            if c_norm != conta_norm:
                return {
                    "ok": False,
                    "provedor": prov,
                    "conta_id": conta_norm,
                    "id": cid,
                    "codigo": "conta_divergente",
                    "codigo_erro": "conta_divergente",
                    "erro": f"Identidade da conta retornada em '{campo_c}' diverge da conta autorizada.",
                    "incerto": True,
                }

    raw_id = resp.get("id")
    if not isinstance(raw_id, str) or raw_id.strip() != cid:
        return {
            "ok": False,
            "provedor": prov,
            "conta_id": conta_norm,
            "id": cid,
            "codigo": "id_divergente",
            "codigo_erro": "id_divergente",
            "erro": f"ID retornado na operação da campanha pai diverge do ID verificado ('{cid}').",
            "incerto": True,
        }

    # Em inspeção (somente leitura), se o adaptador informar metodos_http_usados, rejeitar mutações
    if not exigir_pausado and "metodos_http_usados" in resp and resp["metodos_http_usados"] is not None:
        metodos = resp["metodos_http_usados"]
        permitidos = _METODOS_LEITURA_PAI_POR_PROVEDOR[prov]
        if (
            not isinstance(metodos, (list, tuple))
            or not metodos
            or any(str(m or "").strip().upper() not in permitidos for m in metodos)
        ):
            return {
                "ok": False,
                "provedor": prov,
                "conta_id": conta_norm,
                "id": cid,
                "codigo": "inspecao_pai_nao_somente_leitura",
                "codigo_erro": "inspecao_pai_nao_somente_leitura",
                "erro": "Inspeção da campanha pai deve usar apenas leitura (GET/searchStream).",
                "incerto": True,
            }

    raw_status = resp.get("status")
    status_ret = raw_status.strip().upper() if isinstance(raw_status, str) else ""
    validos = STATUS_PAI_VALIDOS_POR_PROVEDOR[prov]
    if status_ret not in validos:
        return {
            "ok": False,
            "provedor": prov,
            "conta_id": conta_norm,
            "id": cid,
            "codigo": "status_pai_invalido",
            "codigo_erro": "status_pai_invalido",
            "erro": (
                f"Status da campanha pai inválido para {prov}: '{status_ret or 'AUSENTE'}' "
                f"(esperado: {', '.join(sorted(validos))})."
            ),
            "incerto": True,
        }

    status_pausado = STATUS_PAI_PAUSADO_POR_PROVEDOR[prov]
    if exigir_pausado and status_ret != status_pausado:
        return {
            "ok": False,
            "provedor": prov,
            "conta_id": conta_norm,
            "id": cid,
            "status": status_ret,
            "codigo": "contencao_pai_nao_pausada",
            "codigo_erro": "contencao_pai_nao_pausada",
            "erro": f"Contenção da campanha pai não confirmou '{status_pausado}' (recebido: '{status_ret}').",
            "incerto": True,
        }

    return {
        "ok": True,
        "provedor": prov,
        "conta_id": conta_norm,
        "id": cid,
        "status": status_ret,
    }


def _formatar_brl(centavos: int) -> str:
    reais = centavos / 100.0
    return f"R$ {reais:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


class OperacaoCanalPonte:
    """Wrapper determinístico e fail-closed sobre `GoogleAdsOperacao` ou `TikTokAdsOperacao`."""

    def __init__(
        self,
        provedor: str,
        adaptador: Any,
        *,
        conta_id: str | None = None,
    ) -> None:
        self._provedor = normalizar_provedor_ponte(provedor)
        if adaptador is None:
            raise ErroContratoCanalAds("Instância de adaptador é obrigatória.", codigo="config_invalida")
        for metodo in ("verificar_conta", "validar", "publicar_pausada", "inspecionar", "ativar", "pausar", "metricas"):
            if not callable(getattr(adaptador, metodo, None)):
                raise ErroContratoCanalAds(
                    f"Adaptador de '{self._provedor}' não implementa método obrigatório '{metodo}'.",
                    codigo="adaptador_incompativel",
                )

        conta_adapt = getattr(adaptador, "conta_id", None)
        conta_escolhida = conta_id if conta_id is not None else conta_adapt
        self._conta_id = _normalizar_conta_id_ponte(self._provedor, conta_escolhida)
        if conta_adapt is not None:
            conta_adapt_norm = _normalizar_conta_id_ponte(self._provedor, str(conta_adapt))
            if conta_adapt_norm != self._conta_id:
                raise ErroContratoCanalAds(
                    "conta_id informado à ponte diverge de adaptador.conta_id.",
                    codigo="conta_divergente",
                )
        self._adaptador = adaptador

    @property
    def provedor(self) -> str:
        return self._provedor

    @property
    def conta_id(self) -> str:
        return self._conta_id

    @property
    def adaptador(self) -> Any:
        return self._adaptador

    def __repr__(self) -> str:
        return f"OperacaoCanalPonte(provedor={self._provedor!r}, conta_id={self._conta_id!r})"

    def _confirmar_conta_resposta(self, resp: Mapping[str, Any]) -> None:
        for campo in ("conta_id", "account_id", "customer_id", "advertiser_id"):
            val = resp.get(campo)
            if val is not None and str(val).strip() != "":
                c_norm = _normalizar_conta_id_ponte(self._provedor, str(val))
                if c_norm != self._conta_id:
                    raise ErroContratoCanalAds(
                        f"Identidade de conta retornada em '{campo}' diverge da conta autorizada.",
                        codigo="conta_divergente",
                    )

    # ------------------------------------------------------------------
    # 1. verificar_conta()
    # ------------------------------------------------------------------

    def verificar_conta(self) -> dict[str, Any]:
        resp = self._adaptador.verificar_conta()
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=False
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        moeda = str(resp.get("moeda") or resp.get("currency") or "").strip().upper()
        if moeda != "BRL":
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "moeda_nao_brl",
                "codigo_erro": "moeda_nao_brl",
                "erro": f"Conta configurada em moeda '{moeda or 'DESCONHECIDA'}'; operação restrita a BRL.",
                "incerto": False,
            }
        fuso = str(
            resp.get("fuso") or resp.get("fuso_horario") or resp.get("timezone") or ""
        ).strip()
        status = str(resp.get("status") or "").strip().upper()
        out = dict(resp)
        out["ok"] = True
        out["provedor"] = self._provedor
        out["conta_id"] = self._conta_id
        out["moeda"] = moeda
        out["fuso"] = fuso
        out["status"] = status
        return out

    # ------------------------------------------------------------------
    # 2. validar(spec) — jamais cria recursos
    # ------------------------------------------------------------------

    def _conferir_identidade_nome_tiktok(
        self,
        resp_val: Mapping[str, Any],
        identidade_nome_esperado: str,
    ) -> dict[str, Any] | None:
        if not identidade_nome_esperado:
            return None
        verifs = resp_val.get("verificacoes")
        id_bloco = verifs.get("identidade") if isinstance(verifs, Mapping) else None
        display_name = str(id_bloco.get("display_name") or "").strip() if isinstance(id_bloco, Mapping) else ""
        if display_name and _normalizar_texto_comparacao(display_name) != _normalizar_texto_comparacao(identidade_nome_esperado):
            return {
                "ok": False,
                "provedor": "tiktok_ads",
                "conta_id": self._conta_id,
                "codigo": "identidade_nome_divergente",
                "codigo_erro": "identidade_nome_divergente",
                "erro": (
                    f"Nome da identidade aprovado ('{identidade_nome_esperado}') diverge do display_name "
                    f"real da identidade autorizada no TikTok ('{display_name}')."
                ),
                "incerto": False,
            }
        return None

    def validar(self, spec: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, meta = traduzir_spec_para_adaptador(self._provedor, spec)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        resp = self._adaptador.validar(spec_adapt)
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=False
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        if self._provedor == "google_ads":
            if resp.get("validado_remotamente") is not True or resp.get("validate_only") is not True:
                return {
                    "ok": False,
                    "provedor": "google_ads",
                    "conta_id": self._conta_id,
                    "codigo": "prova_nativa_incompleta",
                    "codigo_erro": "prova_nativa_incompleta",
                    "erro": "Adaptador Google Ads não confirmou dry-run remoto (validateOnly=true).",
                    "incerto": False,
                }
            ops_val = int(resp.get("operacoes_validadas") or 0)
            dias = int(resp.get("dias_inclusivos") or 0)
            fuso = str(resp.get("fuso_conta") or "")
            teto_c = int(resp.get("teto_centavos") or spec_adapt["teto_centavos"])
            api_ver = str(resp.get("api_versao") or "")
            detalhe = (
                f"Dry-run remoto Google Ads {api_ver} (validateOnly=true, sem criação): "
                f"{ops_val} operações validadas; janela {dias}d ({fuso}); teto {_formatar_brl(teto_c)}."
            )
            out = dict(resp)
            out.update(
                {
                    "ok": True,
                    "provedor": "google_ads",
                    "conta_id": self._conta_id,
                    "detalhe": detalhe,
                    "core_spec_sha256": meta["core_spec_sha256"],
                    "adapter_spec_sha256": meta["adapter_spec_sha256"],
                    "prova_nativa": {
                        "provedor": "google_ads",
                        "nivel": "dry_run_remoto_completo",
                        "validate_only_remoto": True,
                        "mutacao_executada": False,
                        "metodos_http": ["POST:searchStream", "POST:mutate(validateOnly=true)"],
                        "operacoes_validadas": ops_val,
                        "core_spec_sha256": meta["core_spec_sha256"],
                        "adapter_spec_sha256": meta["adapter_spec_sha256"],
                        "provedor_spec_sha256": str(resp.get("spec_sha256") or ""),
                    },
                }
            )
            return out

        # TikTok Ads: API v1.3 não possui validate_only — validar rigorosamente que houve apenas GETs
        if resp.get("validate_only_remoto_suportado") is not False:
            return {
                "ok": False,
                "provedor": "tiktok_ads",
                "conta_id": self._conta_id,
                "codigo": "prova_nativa_inconsistente",
                "codigo_erro": "prova_nativa_inconsistente",
                "erro": "Resposta de validação TikTok inconsistente quanto à ausência de validate_only remoto.",
                "incerto": False,
            }
        metodos_http = resp.get("metodos_http_usados")
        if not isinstance(metodos_http, list) or any(str(m).upper() != "GET" for m in metodos_http) or not metodos_http:
            return {
                "ok": False,
                "provedor": "tiktok_ads",
                "conta_id": self._conta_id,
                "codigo": "validacao_nao_somente_leitura",
                "codigo_erro": "validacao_nao_somente_leitura",
                "erro": "Validação TikTok deve usar exclusivamente métodos GET somente leitura.",
                "incerto": False,
            }
        verifs = resp.get("verificacoes")
        if not isinstance(verifs, Mapping):
            return {
                "ok": False,
                "provedor": "tiktok_ads",
                "conta_id": self._conta_id,
                "codigo": "prova_nativa_incompleta",
                "codigo_erro": "prova_nativa_incompleta",
                "erro": "Validação TikTok não retornou verificações granulares.",
                "incerto": False,
            }
        for etapa in ("local", "conta", "identidade", "video"):
            bloco = verifs.get(etapa)
            if not isinstance(bloco, Mapping) or bloco.get("ok") is not True:
                return {
                    "ok": False,
                    "provedor": "tiktok_ads",
                    "conta_id": self._conta_id,
                    "codigo": "prova_nativa_incompleta",
                    "codigo_erro": "prova_nativa_incompleta",
                    "erro": f"Etapa '{etapa}' não confirmada na validação TikTok.",
                    "incerto": False,
                }

        erro_nome = self._conferir_identidade_nome_tiktok(resp, meta["identidade_nome_esperado"])
        if erro_nome is not None:
            return erro_nome

        detalhe_tt = (
            "Pré-validação TikTok v1.3 sem validate_only (local + GET conta BRL, identidade e vídeo; "
            "nenhum POST criador; piso cambial BRL validado apenas na criação)."
        )
        out_tt = dict(resp)
        out_tt.update(
            {
                "ok": True,
                "provedor": "tiktok_ads",
                "conta_id": self._conta_id,
                "detalhe": detalhe_tt,
                "core_spec_sha256": meta["core_spec_sha256"],
                "adapter_spec_sha256": meta["adapter_spec_sha256"],
                "prova_nativa": {
                    "provedor": "tiktok_ads",
                    "nivel": "local_e_get_remoto_sem_validate_only",
                    "validate_only_remoto": False,
                    "mutacao_executada": False,
                    "metodos_http": ["GET"],
                    "verificacoes_ok": ["local", "conta", "identidade", "video"],
                    "core_spec_sha256": meta["core_spec_sha256"],
                    "adapter_spec_sha256": meta["adapter_spec_sha256"],
                    "limitacao": "TikTok Marketing API v1.3 não oferece validate_only nos POSTs de criação.",
                },
            }
        )
        return out_tt

    # ------------------------------------------------------------------
    # 3. publicar_pausada(spec)
    # ------------------------------------------------------------------

    def publicar_pausada(self, spec: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, meta = traduzir_spec_para_adaptador(self._provedor, spec)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        # Em TikTok, se o spec do core aprovou `identidade_nome`, conferimos contra o display_name
        # real via GET somente leitura antes de qualquer POST criador.
        if self._provedor == "tiktok_ads" and meta.get("identidade_nome_esperado"):
            pre_val = self._adaptador.validar(spec_adapt)
            if not isinstance(pre_val, Mapping) or pre_val.get("ok") is not True:
                return _normalizar_erro_adaptador(
                    pre_val, provedor="tiktok_ads", conta_id=self._conta_id, mutante=False
                )
            erro_nome = self._conferir_identidade_nome_tiktok(pre_val, meta["identidade_nome_esperado"])
            if erro_nome is not None:
                return erro_nome

        resp = self._adaptador.publicar_pausada(spec_adapt)
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=True
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(
                ErroContratoCanalAds(str(exc), codigo=exc.codigo, incerto=True),
                provedor=self._provedor,
                conta_id=self._conta_id,
            )

        id_nativo = str(resp.get("id") or "").strip()
        recibo_nativo = resp.get("recibo")
        if not id_nativo or not isinstance(recibo_nativo, Mapping):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "recibo_ausente_pos_publicacao",
                "codigo_erro": "recibo_ausente_pos_publicacao",
                "erro": "Adaptador não retornou ID nativo e recibo completo após criação.",
                "incerto": True,
                **({"id": id_nativo} if id_nativo else {}),
            }

        recibo_nativo_d = copy.deepcopy(dict(recibo_nativo))
        status_esperado = "PAUSED" if self._provedor == "google_ads" else TIKTOK_STATUS_PAUSADO
        status_ret = str(resp.get("status") or "").strip().upper()
        if status_ret != status_esperado:
            return {
                "ok": False,
                "id": id_nativo,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "status_pos_publicacao_anomalo",
                "codigo_erro": "status_pos_publicacao_anomalo",
                "erro": f"Status pós-publicação esperado '{status_esperado}', recebido '{status_ret or 'AUSENTE'}'.",
                "incerto": True,
                "recibo": recibo_nativo_d,
            }

        try:
            _verificar_limites_persistencia_core(recibo_nativo_d)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id, id_nativo=id_nativo)

        prov_spec_sha = (
            str(recibo_nativo_d.get("spec_sha256") or "")
            if self._provedor == "google_ads"
            else meta["adapter_spec_sha256"]
        )
        vinculo_ponte = {
            "versao": PONTE_VERSAO,
            "provedor": self._provedor,
            "conta_id": self._conta_id,
            "id": id_nativo,
            "core_spec_sha256": meta["core_spec_sha256"],
            "adapter_spec_sha256": meta["adapter_spec_sha256"],
            "provedor_spec_sha256": prov_spec_sha,
            "recibo_sha256": calcular_hash_json_canonico(recibo_nativo_d),
        }

        out: dict[str, Any] = {
            "ok": True,
            "id": id_nativo,
            "provedor": self._provedor,
            "conta_id": self._conta_id,
            "status": status_esperado,
            "recibo": recibo_nativo_d,
            "vinculo_ponte": vinculo_ponte,
        }
        if resp.get("api_versao") is not None:
            out["api_versao"] = resp["api_versao"]
        if self._provedor == "tiktok_ads":
            out["campanha_id"] = id_nativo
            out["adgroup_id"] = str(recibo_nativo_d.get("adgroup_id") or "")
            out["ad_id"] = str(recibo_nativo_d.get("ad_id") or "")
        if isinstance(resp.get("inspecao"), Mapping):
            out["inspecao"] = copy.deepcopy(dict(resp["inspecao"]))
        return out

    # ------------------------------------------------------------------
    # 4. inspecionar(spec, recibo)
    # ------------------------------------------------------------------

    def inspecionar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, _meta = traduzir_spec_para_adaptador(self._provedor, spec)
            recibo_nativo, vinculo = validar_integridade_recibo_persistido(
                self._provedor, spec, recibo, conta_id=self._conta_id
            )
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        id_esperado = str(vinculo["id"])
        resp = self._adaptador.inspecionar(spec_adapt, copy.deepcopy(recibo_nativo))
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=False, id_esperado=id_esperado
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id, id_nativo=id_esperado)

        id_ret = str(resp.get("id") or "").strip()
        if id_ret != id_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "id_divergente",
                "codigo_erro": "id_divergente",
                "erro": f"ID retornado na inspeção ('{id_ret}') diverge do recibo ('{id_esperado}').",
                "incerto": True,
            }

        out = copy.deepcopy(dict(resp))
        out["ok"] = True
        out["id"] = id_esperado
        out["provedor"] = self._provedor
        out["conta_id"] = self._conta_id
        out["vinculo_ponte"] = vinculo

        if self._provedor == "google_ads":
            conforme = bool(resp.get("conforme") is True)
            st_camp = str(resp.get("status") or "").strip().upper()
            st_grp = str(resp.get("grupo_status") or "").strip().upper()
            st_ad = str(resp.get("anuncio_status") or "").strip().upper()
            if not conforme:
                status_norm = "DIVERGENTE"
            elif st_camp == "PAUSED" and st_grp in ("PAUSED", "ENABLED") and st_ad in ("PAUSED", "ENABLED"):
                status_norm = "PAUSED"
            elif st_camp == "ENABLED" and st_grp == "ENABLED" and st_ad == "ENABLED":
                status_norm = "ENABLED"
            elif "REMOVED" in (st_camp, st_grp, st_ad):
                status_norm = "REMOVED"
            else:
                status_norm = "ESTADO_MISTO"
            out["conforme"] = conforme
            out["integro"] = conforme
            out["status"] = status_norm
            out["status_niveis"] = {"campanha": st_camp, "grupo": st_grp, "anuncio": st_ad}
        else:
            integro = bool(resp.get("integro") is True)
            todos_pausados = bool(resp.get("todos_pausados") is True)
            todos_ativos = bool(resp.get("todos_ativos") is True)
            camp_b = resp.get("campanha") if isinstance(resp.get("campanha"), Mapping) else {}
            grp_b = resp.get("grupo") if isinstance(resp.get("grupo"), Mapping) else {}
            ad_b = resp.get("anuncio") if isinstance(resp.get("anuncio"), Mapping) else {}
            st_camp = str(camp_b.get("operation_status") or "").strip().upper()
            st_grp = str(grp_b.get("operation_status") or "").strip().upper()
            st_ad = str(ad_b.get("operation_status") or "").strip().upper()
            if not integro:
                status_norm = "DIVERGENTE"
            elif todos_pausados:
                status_norm = TIKTOK_STATUS_PAUSADO
            elif todos_ativos:
                status_norm = TIKTOK_STATUS_ATIVO
            else:
                status_norm = "ESTADO_MISTO"
            out["conforme"] = integro
            out["integro"] = integro
            out["status"] = status_norm
            out["status_niveis"] = {"campanha": st_camp, "grupo": st_grp, "anuncio": st_ad}

        return out

    # ------------------------------------------------------------------
    # 5. ativar(spec, recibo)
    # ------------------------------------------------------------------

    def ativar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, _meta = traduzir_spec_para_adaptador(self._provedor, spec)
            recibo_nativo, vinculo = validar_integridade_recibo_persistido(
                self._provedor, spec, recibo, conta_id=self._conta_id
            )
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        id_esperado = str(vinculo["id"])
        resp = self._adaptador.ativar(spec_adapt, copy.deepcopy(recibo_nativo))
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=True, id_esperado=id_esperado
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(
                ErroContratoCanalAds(str(exc), codigo=exc.codigo, incerto=True),
                provedor=self._provedor,
                conta_id=self._conta_id,
                id_nativo=id_esperado,
            )

        id_ret = str(resp.get("id") or "").strip()
        if id_ret != id_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "id_divergente",
                "codigo_erro": "id_divergente",
                "erro": f"ID retornado na ativação ('{id_ret}') diverge do recibo ('{id_esperado}').",
                "incerto": True,
            }

        status_esperado = "ENABLED" if self._provedor == "google_ads" else TIKTOK_STATUS_ATIVO
        status_ret = str(resp.get("status") or "").strip().upper()
        if status_ret != status_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "status_pos_ativacao_anomalo",
                "codigo_erro": "status_pos_ativacao_anomalo",
                "erro": f"Status pós-ativação esperado '{status_esperado}', recebido '{status_ret or 'AUSENTE'}'.",
                "incerto": True,
            }

        out = copy.deepcopy(dict(resp))
        out["ok"] = True
        out["id"] = id_esperado
        out["provedor"] = self._provedor
        out["conta_id"] = self._conta_id
        out["status"] = status_esperado
        # Preserva integralmente o recibo nativo original + vinculo_ponte para que
        # `{**recibo, **resp}` no core nunca perca nem trunque o recibo selado.
        out["recibo"] = recibo_nativo
        out["vinculo_ponte"] = vinculo
        return out

    # ------------------------------------------------------------------
    # 6. pausar(spec, recibo)
    # ------------------------------------------------------------------

    def pausar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, _meta = traduzir_spec_para_adaptador(self._provedor, spec)
            recibo_nativo, vinculo = validar_integridade_recibo_persistido(
                self._provedor, spec, recibo, conta_id=self._conta_id
            )
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        id_esperado = str(vinculo["id"])
        resp = self._adaptador.pausar(spec_adapt, copy.deepcopy(recibo_nativo))
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=True, id_esperado=id_esperado
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(
                ErroContratoCanalAds(str(exc), codigo=exc.codigo, incerto=True),
                provedor=self._provedor,
                conta_id=self._conta_id,
                id_nativo=id_esperado,
            )

        id_ret = str(resp.get("id") or "").strip()
        if id_ret != id_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "id_divergente",
                "codigo_erro": "id_divergente",
                "erro": f"ID retornado na pausa ('{id_ret}') diverge do recibo ('{id_esperado}').",
                "incerto": True,
            }

        status_esperado = "PAUSED" if self._provedor == "google_ads" else TIKTOK_STATUS_PAUSADO
        status_ret = str(resp.get("status") or "").strip().upper()
        if status_ret != status_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "status_pos_pausa_anomalo",
                "codigo_erro": "status_pos_pausa_anomalo",
                "erro": f"Status pós-pausa esperado '{status_esperado}', recebido '{status_ret or 'AUSENTE'}'.",
                "incerto": True,
            }

        out = copy.deepcopy(dict(resp))
        out["ok"] = True
        out["id"] = id_esperado
        out["provedor"] = self._provedor
        out["conta_id"] = self._conta_id
        out["status"] = status_esperado
        out["recibo"] = recibo_nativo
        out["vinculo_ponte"] = vinculo
        return out

    # ------------------------------------------------------------------
    # 7. metricas(spec, recibo)
    # ------------------------------------------------------------------

    def metricas(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        try:
            spec_adapt, _meta = traduzir_spec_para_adaptador(self._provedor, spec)
            recibo_nativo, vinculo = validar_integridade_recibo_persistido(
                self._provedor, spec, recibo, conta_id=self._conta_id
            )
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id)

        id_esperado = str(vinculo["id"])
        resp = self._adaptador.metricas(spec_adapt, copy.deepcopy(recibo_nativo))
        if not isinstance(resp, Mapping) or resp.get("ok") is not True:
            return _normalizar_erro_adaptador(
                resp, provedor=self._provedor, conta_id=self._conta_id, mutante=False, id_esperado=id_esperado
            )
        try:
            self._confirmar_conta_resposta(resp)
        except ErroContratoCanalAds as exc:
            return _erro_contrato_para_dict(exc, provedor=self._provedor, conta_id=self._conta_id, id_nativo=id_esperado)

        id_ret = str(resp.get("id") or "").strip()
        if id_ret != id_esperado:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "id_divergente",
                "codigo_erro": "id_divergente",
                "erro": f"ID retornado nas métricas ('{id_ret}') diverge do recibo ('{id_esperado}').",
                "incerto": False,
            }

        moeda = str(resp.get("moeda") or "").strip().upper()
        if moeda != "BRL":
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "moeda_nao_brl",
                "codigo_erro": "moeda_nao_brl",
                "erro": f"Métricas retornadas em moeda '{moeda or 'DESCONHECIDA'}'; esperado BRL.",
                "incerto": False,
            }

        totais = resp.get("totais")
        if not isinstance(totais, Mapping):
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "metricas_formato_invalido",
                "codigo_erro": "metricas_formato_invalido",
                "erro": "Resposta de métricas do adaptador não contém bloco 'totais'.",
                "incerto": False,
            }

        periodo = resp.get("periodo") if isinstance(resp.get("periodo"), Mapping) else {}
        inicio_m = str(periodo.get("inicio") or resp.get("inicio") or "").strip()
        fim_m = str(periodo.get("fim") or resp.get("fim") or "").strip()

        gasto_key = "custo_centavos" if self._provedor == "google_ads" else "gasto_centavos"
        gasto_raw = totais.get(gasto_key)
        if isinstance(gasto_raw, bool) or not isinstance(gasto_raw, int) or gasto_raw < 0:
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "metricas_formato_invalido",
                "codigo_erro": "metricas_formato_invalido",
                "erro": f"Campo '{gasto_key}' ausente ou inválido em 'totais'.",
                "incerto": False,
            }
        imp_raw = totais.get("impressoes")
        clk_raw = totais.get("cliques")
        conv_raw = totais.get("conversoes", 0.0)
        if (
            isinstance(imp_raw, bool)
            or not isinstance(imp_raw, int)
            or imp_raw < 0
            or isinstance(clk_raw, bool)
            or not isinstance(clk_raw, int)
            or clk_raw < 0
            or isinstance(conv_raw, bool)
            or not isinstance(conv_raw, (int, float))
            or conv_raw < 0
        ):
            return {
                "ok": False,
                "id": id_esperado,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "metricas_formato_invalido",
                "codigo_erro": "metricas_formato_invalido",
                "erro": "Contadores de métricas inválidos em 'totais'.",
                "incerto": False,
            }

        bloco_metricas = {
            "inicio": inicio_m,
            "fim": fim_m,
            "gasto_centavos": gasto_raw,
            "gasto_reais": round(gasto_raw / 100.0, 2),
            "impressoes": imp_raw,
            "cliques": clk_raw,
            "conversoes": round(float(conv_raw), 4),
        }

        out = copy.deepcopy(dict(resp))
        out["ok"] = True
        out["id"] = id_esperado
        out["provedor"] = self._provedor
        out["conta_id"] = self._conta_id
        out["moeda"] = moeda
        out["inicio"] = inicio_m
        out["fim"] = fim_m
        out["gasto_centavos"] = gasto_raw
        out["gasto_reais"] = bloco_metricas["gasto_reais"]
        out["impressoes"] = imp_raw
        out["cliques"] = clk_raw
        out["conversoes"] = bloco_metricas["conversoes"]
        out["metricas"] = bloco_metricas
        out["vinculo_ponte"] = vinculo
        return out

    # ------------------------------------------------------------------
    # 8. inspecionar_campanha_pai(campanha_id) — somente leitura (GET)
    # ------------------------------------------------------------------

    def inspecionar_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        if not isinstance(campanha_id, str) or not _ID_CAMPANHA_PAI_RE.fullmatch(campanha_id.strip()):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "campanha_id_invalido",
                "codigo_erro": "campanha_id_invalido",
                "erro": "ID nativo da campanha pai é obrigatório e inválido.",
                "incerto": False,
            }
        cid = campanha_id.strip()
        fn = getattr(self._adaptador, "inspecionar_campanha_pai", None)
        if not callable(fn):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "id": cid,
                "codigo": "metodo_pai_indisponivel",
                "codigo_erro": "metodo_pai_indisponivel",
                "erro": f"Adaptador de '{self._provedor}' não disponibiliza 'inspecionar_campanha_pai'.",
                "incerto": True,
            }
        resp = fn(cid)
        return validar_resposta_campanha_pai(
            self._provedor, self._conta_id, cid, resp, exigir_pausado=False
        )

    # ------------------------------------------------------------------
    # 9. conter_campanha_pai(campanha_id) — pausa + GET
    # ------------------------------------------------------------------

    def conter_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        if not isinstance(campanha_id, str) or not _ID_CAMPANHA_PAI_RE.fullmatch(campanha_id.strip()):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "codigo": "campanha_id_invalido",
                "codigo_erro": "campanha_id_invalido",
                "erro": "ID nativo da campanha pai é obrigatório e inválido.",
                "incerto": False,
            }
        cid = campanha_id.strip()
        fn = getattr(self._adaptador, "conter_campanha_pai", None)
        if not callable(fn):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "id": cid,
                "codigo": "metodo_pai_indisponivel",
                "codigo_erro": "metodo_pai_indisponivel",
                "erro": f"Adaptador de '{self._provedor}' não disponibiliza 'conter_campanha_pai'.",
                "incerto": True,
            }
        resp = fn(cid)
        return validar_resposta_campanha_pai(
            self._provedor, self._conta_id, cid, resp, exigir_pausado=True
        )


def envolver_operacao(
    provedor: str,
    adaptador: Any,
    *,
    conta_id: str | None = None,
) -> OperacaoCanalPonte:
    """Envolve um adaptador operacional real (`GoogleAdsOperacao`/`TikTokAdsOperacao`) na ponte estrita."""
    prov = normalizar_provedor_ponte(provedor)
    if isinstance(adaptador, OperacaoCanalPonte):
        if adaptador.provedor != prov:
            raise ErroContratoCanalAds(
                f"Ponte já vinculada ao provedor '{adaptador.provedor}', incompatível com '{prov}'.",
                codigo="provedor_invalido",
            )
        if conta_id is not None:
            cid_norm = _normalizar_conta_id_ponte(prov, conta_id)
            if cid_norm != adaptador.conta_id:
                raise ErroContratoCanalAds(
                    "conta_id informado diverge da ponte já instanciada.",
                    codigo="conta_divergente",
                )
        return adaptador
    return OperacaoCanalPonte(prov, adaptador, conta_id=conta_id)


def criar_operacao_factory(
    provedor: str,
    *,
    transport: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
    timeout: float | None = None,
) -> Callable[[dict[str, Any], str], OperacaoCanalPonte]:
    """Cria uma `operacao_factory(credencial, conta_id)` compatível com `anuncios_canais.py`
    usando o adaptador real do provedor já envolvido pela ponte.
    """
    prov = normalizar_provedor_ponte(provedor)

    def _factory(credencial: dict[str, Any], conta_id: str) -> OperacaoCanalPonte:
        if prov == "google_ads":
            from app.google_ads_operacao import GoogleAdsOperacao

            kwargs: dict[str, Any] = {}
            if transport is not None:
                kwargs["transport"] = transport
            if clock is not None:
                kwargs["clock"] = clock
            if timeout is not None:
                kwargs["timeout"] = timeout
            inst = GoogleAdsOperacao(dict(credencial), conta_id, **kwargs)
            return envolver_operacao(prov, inst, conta_id=conta_id)

        from app.tiktok_ads_operacao import TikTokAdsOperacao

        kwargs_tt: dict[str, Any] = {}
        if transport is not None:
            kwargs_tt["transport"] = transport
        if timeout is not None:
            kwargs_tt["timeout"] = timeout
        inst_tt = TikTokAdsOperacao(dict(credencial), conta_id, **kwargs_tt)
        return envolver_operacao(prov, inst_tt, conta_id=conta_id)

    return _factory
