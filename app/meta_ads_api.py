"""Adaptador oficial da Meta Graph Marketing API para gestão completa de anúncios.

Opera exclusivamente contra `https://graph.facebook.com/<META_GRAPH_VERSION>` (mesma versão
canônica de `app.conectores.META_GRAPH_VERSION`), com token somente no cabeçalho
`Authorization: Bearer ...`, sem redirecionamentos HTTP, validação estrita de IDs/caminhos,
paginação por cursor no mesmo endpoint e sem vazar segredos ou corpos brutos em erros.

Regras operacionais de segurança:
- Campanhas, conjuntos e anúncios sempre nascem com status `PAUSED` (nunca `ACTIVE`).
- Um único conjunto por campanha detém o orçamento vitalício total em centavos BRL
  (`lifetime_budget` + `end_time` obrigatório), com `is_adset_budget_sharing_enabled=false`.
- Edições de conjunto exigem conta BRL ativa, propriedade verificada e campanha-pai pausada.
- Mudanças de status validam propriedade da conta e dos pais; ativação exige conta ativa em BRL
  e orçamento vitalício com fim dentro dos limites seguros.
- Falhas de rede, timeout ou resposta indeterminada após `POST` mutável levantam
  `ErroMetaAds(..., incerto=True)` para impedir repetição cega de criação.
"""
from __future__ import annotations

import datetime as dt
from copy import deepcopy
import ipaddress
import json
import mimetypes
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit, urlunsplit

from PIL import Image
import requests

from app.conectores import HttpRespConector, META_GRAPH_VERSION
from app.publicos_meta import PublicoMetaErro, mesmas_listas, mesmos_grupos, normalizar_grupos, normalizar_listas

META_GRAPH_HOST = "graph.facebook.com"
META_GRAPH_BASE_URL = f"https://{META_GRAPH_HOST}/{META_GRAPH_VERSION}"

META_ADS_TIMEOUT_PADRAO = 20.0
META_ADS_TIMEOUT_UPLOAD = 60.0
META_ADS_TIMEOUT_MAX = 120.0
META_ADS_MAX_PAGINAS = 50
META_ADS_MAX_RESPOSTA_BYTES = 10 * 1024 * 1024

ORCAMENTO_MIN_CENTAVOS = 500          # R$ 5,00 (piso operacional seguro)
ORCAMENTO_MAX_CENTAVOS = 50_000_000   # R$ 500.000,00 (teto operacional seguro)
IDADE_MIN_LIMIT = 18
IDADE_MAX_LIMIT = 65
DURACAO_MAX_INSIGHTS_DIAS = 366

TAMANHO_MAX_IMAGEM_BYTES = 30 * 1024 * 1024
TAMANHO_MAX_VIDEO_BYTES = 200 * 1024 * 1024

TIPOS_OBJETO = ("campanha", "conjunto", "anuncio")
STATUS_MUTAVEIS = ("ACTIVE", "PAUSED")
CATEGORIAS_ESPECIAIS_SUPORTADAS = ("nenhuma",)
TIPOS_MIDIA = ("imagem", "video")

_CONTA_ID_RE = re.compile(r"^(?:act_)?([0-9]{5,32})$", re.IGNORECASE)
_OBJETO_ID_RE = re.compile(r"^[0-9]{1,32}$")
_IMAGE_HASH_RE = re.compile(r"^[A-Za-z0-9:_-]{8,128}$")
_PAIS_ISO2_RE = re.compile(r"^[A-Z]{2}$")
_CAMINHO_SEGURO_RE = re.compile(r"^[A-Za-z0-9_/-]{1,160}$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9._~:/+=%-]{1,512}$")

# EAA e IGA só em maiúsculas: um SHA-256 com "eaa" no meio não é token e não pode ser cortado do recibo.
_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+\S+|(?-i:EAA|IGA)[A-Za-z0-9._|-]{8,}|"
    r'"access_token"\s*:\s*"[^"]+"|'
    r"'access_token'\s*:\s*'[^']+'|"
    r'"authorization"\s*:\s*"[^"]+"|'
    r"'authorization'\s*:\s*'[^']+'|"
    r"access_token\s*[:=]\s*[^&\s\"',}]+|"
    r"authorization\s*[:=]\s*(?:bearer\s+)?[^&\s\"',}]+|"
    r"appsecret_proof\s*[:=]\s*[^&\s\"',}]+|"
    r"client_secret\s*[:=]\s*[^&\s\"',}]+)",
    re.IGNORECASE,
)
_DIGITOS_ASCII_RE = re.compile(r"^[0-9]+$")
_INT_ASSINADO_ASCII_RE = re.compile(r"^-?[0-9]+$")
_GEO_LOCATION_TYPES_PADRAO = frozenset({"home", "recent"})
_TARGETING_CHAVES_PERMITIDAS = frozenset(
    {
        "geo_locations",
        "age_min",
        "age_max",
        "targeting_automation",
        "device_platforms",
        "user_os",
    }
)

_EXTENSOES_IMAGEM = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_EXTENSOES_VIDEO = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
_HOSTS_LOJA_APPLE = frozenset({"apps.apple.com", "itunes.apple.com"})
_HOSTS_LOJA_GOOGLE = frozenset({"play.google.com"})

# Catálogo fechado de combinações comprovadas na Meta Marketing API v25.0.
# Qualquer objetivo fora desta tabela falha fechado.
OBJETIVOS_SUPORTADOS: dict[str, dict[str, Any]] = {
    "trafego": {
        "rotulo": "Tráfego para site",
        "objective": "OUTCOME_TRAFFIC",
        "optimization_goal": "LINK_CLICKS",
        "billing_event": "IMPRESSIONS",
        "destination_type": "WEBSITE",
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "exige_pixel": False,
        "exige_app": False,
        "cta_padrao": "LEARN_MORE",
        "ctas_validos": (
            "LEARN_MORE",
            "SHOP_NOW",
            "SIGN_UP",
            "SUBSCRIBE",
            "DOWNLOAD",
            "GET_OFFER",
            "CONTACT_US",
            "BOOK_TRAVEL",
            "WATCH_MORE",
            "OPEN_LINK",
        ),
    },
    "vendas": {
        "rotulo": "Vendas no site (Pixel)",
        "objective": "OUTCOME_SALES",
        "optimization_goal": "OFFSITE_CONVERSIONS",
        "billing_event": "IMPRESSIONS",
        "destination_type": "WEBSITE",
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "exige_pixel": True,
        "exige_app": False,
        "evento_padrao": "PURCHASE",
        "eventos_validos": (
            "PURCHASE",
            "INITIATE_CHECKOUT",
            "ADD_TO_CART",
            "ADD_PAYMENT_INFO",
            "SUBSCRIBE",
            "START_TRIAL",
            "COMPLETE_REGISTRATION",
        ),
        "cta_padrao": "SHOP_NOW",
        "ctas_validos": (
            "SHOP_NOW",
            "LEARN_MORE",
            "SIGN_UP",
            "SUBSCRIBE",
            "GET_OFFER",
            "ORDER_NOW",
            "BUY_NOW",
        ),
    },
    "leads": {
        "rotulo": "Leads no site (Pixel)",
        "objective": "OUTCOME_LEADS",
        "optimization_goal": "OFFSITE_CONVERSIONS",
        "billing_event": "IMPRESSIONS",
        "destination_type": "WEBSITE",
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "exige_pixel": True,
        "exige_app": False,
        "evento_padrao": "LEAD",
        "eventos_validos": (
            "LEAD",
            "COMPLETE_REGISTRATION",
            "SUBMIT_APPLICATION",
            "CONTACT",
            "SCHEDULE",
            "START_TRIAL",
            "SUBSCRIBE",
        ),
        "cta_padrao": "LEARN_MORE",
        "ctas_validos": (
            "LEARN_MORE",
            "SIGN_UP",
            "APPLY_NOW",
            "BOOK_NOW",
            "CONTACT_US",
            "GET_QUOTE",
            "SUBSCRIBE",
            "DOWNLOAD",
        ),
    },
    "instalacoes": {
        "rotulo": "Instalações de aplicativo",
        "objective": "OUTCOME_APP_PROMOTION",
        "optimization_goal": "APP_INSTALLS",
        "billing_event": "IMPRESSIONS",
        "destination_type": "APP",
        "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
        "exige_pixel": False,
        "exige_app": True,
        "cta_padrao": "INSTALL_MOBILE_APP",
        "ctas_validos": (
            "INSTALL_MOBILE_APP",
            "USE_APP",
            "DOWNLOAD",
            "LEARN_MORE",
            "PLAY_GAME",
        ),
    },
}

_CAMPOS_ESTADO: dict[str, str] = {
    "campanha": (
        "id,account_id,name,objective,status,effective_status,"
        "configured_status,special_ad_categories,daily_budget,lifetime_budget,"
        "is_adset_budget_sharing_enabled"
    ),
    "conjunto": (
        "id,account_id,campaign_id,name,status,effective_status,configured_status,"
        "lifetime_budget,daily_budget,start_time,end_time,targeting,"
        "optimization_goal,billing_event,destination_type,promoted_object,targeting_optimization_types"
    ),
    "anuncio": (
        "id,account_id,campaign_id,adset_id,name,status,effective_status,"
        "configured_status,creative"
    ),
}

# Todos os campos do criativo que a Meta aceitou ler em 23/12/2026, menos as URLs temporárias de imagem: o que não for lido passa sem ser comparado.
_CAMPOS_CRIATIVO = (
    "id,account_id,name,status,actor_id,ad_disclaimer_spec,adlabels,applink_treatment,asset_feed_spec,authorization_category,body,"
    "branded_content,branded_content_sponsor_page_id,bundle_folder_id,call_to_action,call_to_action_type,categorization_criteria,"
    "category_media_source,collaborative_ads_lsb_image_bank_id,contextual_multi_ads,creative_sourcing_spec,degrees_of_freedom_spec,"
    "destination_set_id,destination_spec,dynamic_ad_voice,effective_authorization_category,effective_instagram_media_id,"
    "effective_object_story_id,enable_direct_install,enable_launch_instant_app,existing_post_title,facebook_branded_content,"
    "format_transformation_spec,generative_asset_spec,image_crops,image_hash,instagram_branded_content,instagram_permalink_url,"
    "instagram_user_id,interactive_components_spec,link_deep_link_url,link_destination_display_url,link_og_id,link_url,"
    "media_sourcing_spec,messenger_sponsored_message,object_id,object_store_url,object_story_id,object_story_spec,object_type,"
    "object_url,omnichannel_link_spec,page_welcome_message,photo_album_source_object_story_id,place_page_set_id,"
    "platform_customizations,playable_asset_id,portrait_customizations,product_data,product_set_id,product_suggestion_settings,"
    "recommender_settings,regional_regulation_disclaimer_spec,source_facebook_post_id,source_instagram_media_id,template_url,"
    "template_url_spec,threads_user_id,thumbnail_id,title,url_tags,use_page_actor_override,video_id"
)
# A Meta gera estes para cada criativo; não mudam o que a pessoa vê nem para onde ela vai.
_CRIATIVO_GERADOS = frozenset(
    {"id", "account_id", "name", "effective_instagram_media_id", "effective_object_story_id", "instagram_permalink_url"}
)

_CAMPOS_INSIGHTS = (
    "campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,"
    "date_start,date_stop,spend,impressions,reach,clicks,inline_link_clicks,"
    "ctr,cpc,cpm,frequency,actions,action_values"
)

MetaAdsTransportFn = Callable[
    [str, str, dict[str, str], bytes | None, float],
    HttpRespConector | tuple[int, bytes] | tuple[int, bytes, dict[str, str]],
]


class ErroMetaAds(RuntimeError):
    """Erro seguro da Meta Graph Marketing API.

    Atributos:
        incerto: `True` quando ocorreu falha de rede, timeout, redirecionamento ou
            resposta indeterminada após o envio de um `POST` mutável. Nesse cenário,
            o objeto pode já ter sido criado ou alterado na Meta; o chamador deve
            consultar `estado()`/`membros()` e nunca repetir a criação às cegas.
        codigo_http: Código HTTP retornado, quando disponível.
        codigo_meta: Código de erro oficial da Graph API (`error.code`), se houver.
        subcodigo_meta: Subcódigo de erro oficial (`error.error_subcode`), se houver.
        tipo_meta: Tipo de erro oficial (`error.type`), se houver.
        fbtrace_id: Identificador de rastreio da Meta (`error.fbtrace_id`), se houver.
    """

    def __init__(
        self,
        mensagem: str,
        *,
        incerto: bool = False,
        codigo_http: int | None = None,
        codigo_meta: int | None = None,
        subcodigo_meta: int | None = None,
        tipo_meta: str | None = None,
        fbtrace_id: str | None = None,
    ) -> None:
        super().__init__(mensagem)
        self.incerto = bool(incerto)
        self.codigo_http = codigo_http
        self.codigo_meta = codigo_meta
        self.subcodigo_meta = subcodigo_meta
        self.tipo_meta = tipo_meta
        self.fbtrace_id = fbtrace_id


def _sanitizar_texto(texto: str | None, *, token: str | None = None, limite: int = 240) -> str:
    if not texto:
        return ""
    limpo = str(texto)
    if token:
        for variante in (token, quote(token, safe=""), quote_plus(token)):
            if variante:
                limpo = limpo.replace(variante, "[SEGREDOS_OMITIDOS]")
    limpo = _SECRET_REDACT_RE.sub("[SEGREDOS_OMITIDOS]", limpo)
    limpo = re.sub(r"[\x00-\x1f\x7f]+", " ", limpo)
    limpo = re.sub(r"\s+", " ", limpo).strip()
    return limpo[:limite]


def _normalizar_conta_id(conta_id: Any) -> tuple[str, str]:
    if not isinstance(conta_id, str):
        raise ErroMetaAds("ID da conta de anúncios Meta deve ser texto no formato 'act_<digitos>'.")
    bruto = conta_id.strip()
    m = _CONTA_ID_RE.fullmatch(bruto)
    if not m or not bruto.isascii():
        raise ErroMetaAds("ID da conta de anúncios Meta inválido; use 'act_<5 a 32 dígitos>'.")
    digitos = m.group(1)
    return f"act_{digitos}", digitos


def _validar_id_numerico(valor: Any, nome_campo: str) -> str:
    if not isinstance(valor, str):
        raise ErroMetaAds(f"Campo '{nome_campo}' deve ser um ID numérico Meta em texto.")
    limpo = valor.strip()
    if not limpo.isascii() or not _OBJETO_ID_RE.fullmatch(limpo):
        raise ErroMetaAds(f"Campo '{nome_campo}' contém ID Meta inválido.")
    return limpo


def _extrair_id_criacao(dados: Mapping[str, Any], nome_campo: str) -> str:
    try:
        return _validar_id_numerico(dados.get("id"), nome_campo)
    except ErroMetaAds as exc:
        raise ErroMetaAds(
            f"Resposta da Meta sem '{nome_campo}' válido após envio POST; "
            "resultado incerto — consulte estado()/membros() antes de repetir.",
            incerto=True,
        ) from exc


def _validar_image_hash(valor: Any, nome_campo: str) -> str:
    if not isinstance(valor, str):
        raise ErroMetaAds(f"Campo '{nome_campo}' deve ser um hash de imagem válido.")
    limpo = valor.strip()
    if not limpo.isascii() or not _IMAGE_HASH_RE.fullmatch(limpo):
        raise ErroMetaAds(f"Campo '{nome_campo}' contém hash de imagem inválido.")
    return limpo


def _validar_texto_curto(valor: Any, nome_campo: str, *, minimo: int = 1, maximo: int = 255) -> str:
    if not isinstance(valor, str):
        raise ErroMetaAds(f"Campo '{nome_campo}' deve ser texto.")
    limpo = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", valor).strip()
    if len(limpo) < minimo or len(limpo) > maximo:
        raise ErroMetaAds(f"Campo '{nome_campo}' deve ter entre {minimo} e {maximo} caracteres.")
    return limpo


def _validar_url_https_publica(url: Any, nome_campo: str) -> str:
    if not isinstance(url, str):
        raise ErroMetaAds(f"Campo '{nome_campo}' deve ser uma URL HTTPS válida.")
    bruto = url.strip()
    if not bruto or len(bruto) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in bruto):
        raise ErroMetaAds(f"Campo '{nome_campo}' contém URL inválida.")
    try:
        sp = urlsplit(bruto)
    except ValueError as exc:
        raise ErroMetaAds(f"Campo '{nome_campo}' contém URL malformada.") from exc
    if sp.scheme.lower() != "https" or not sp.hostname:
        raise ErroMetaAds(f"Campo '{nome_campo}' exige URL com esquema HTTPS e domínio público.")
    if sp.username or sp.password:
        raise ErroMetaAds(f"Campo '{nome_campo}' não pode conter credenciais na URL.")
    if sp.port not in (None, 443):
        raise ErroMetaAds(f"Campo '{nome_campo}' permite apenas porta HTTPS padrão.")
    host = sp.hostname.lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
        raise ErroMetaAds(f"Campo '{nome_campo}' não permite domínio local ou interno.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        raise ErroMetaAds(f"Campo '{nome_campo}' exige domínio público, não endereço IP.")
    if "." not in host:
        raise ErroMetaAds(f"Campo '{nome_campo}' exige domínio completo válido.")
    return bruto


def _validar_loja_url(url: Any) -> tuple[str, str]:
    """Valida URL oficial de loja de aplicativo e retorna `(url_normalizada, user_os)`."""
    limpa = _validar_url_https_publica(url, "loja_url")
    sp = urlsplit(limpa)
    host = (sp.hostname or "").lower()
    if host in _HOSTS_LOJA_APPLE:
        if not sp.path or sp.path == "/":
            raise ErroMetaAds("URL da Apple App Store deve apontar diretamente para o aplicativo.")
        return limpa, "iOS"
    if host in _HOSTS_LOJA_GOOGLE:
        qs = dict(parse_qsl(sp.query))
        if not sp.path.startswith("/store/apps/details") or not qs.get("id"):
            raise ErroMetaAds("URL do Google Play deve seguir '/store/apps/details?id=<pacote>'.")
        return limpa, "Android"
    raise ErroMetaAds(
        "Campo 'loja_url' deve apontar para uma loja oficial (apps.apple.com, itunes.apple.com ou play.google.com)."
    )


def _validar_iso_com_timezone(valor: Any, nome_campo: str) -> tuple[str, dt.datetime]:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroMetaAds(f"Campo '{nome_campo}' exige data/hora ISO-8601 com fuso horário.")
    bruto = valor.strip()
    if "T" not in bruto and " " not in bruto:
        raise ErroMetaAds(f"Campo '{nome_campo}' exige data e hora completas com fuso horário.")
    try:
        parsed = dt.datetime.fromisoformat(bruto)
    except ValueError as exc:
        raise ErroMetaAds(f"Campo '{nome_campo}' não é uma data/hora ISO-8601 válida.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ErroMetaAds(f"Campo '{nome_campo}' exige fuso horário explícito (ex.: '-03:00' ou 'Z').")
    return parsed.isoformat(), parsed


def _validar_data_iso(valor: Any, nome_campo: str) -> tuple[str, dt.date]:
    if not isinstance(valor, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", valor.strip()):
        raise ErroMetaAds(f"Campo '{nome_campo}' deve estar no formato 'YYYY-MM-DD'.")
    limpo = valor.strip()
    try:
        data = dt.date.fromisoformat(limpo)
    except ValueError as exc:
        raise ErroMetaAds(f"Campo '{nome_campo}' contém data inválida.") from exc
    return limpo, data


def _validar_orcamento_centavos(valor: Any) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ErroMetaAds("Campo 'orcamento_centavos' deve ser inteiro em centavos BRL.")
    if valor < ORCAMENTO_MIN_CENTAVOS or valor > ORCAMENTO_MAX_CENTAVOS:
        raise ErroMetaAds(
            f"Orçamento fora dos limites permitidos ({ORCAMENTO_MIN_CENTAVOS} a {ORCAMENTO_MAX_CENTAVOS} centavos BRL)."
        )
    return valor


def _validar_paises(valor: Any) -> list[str]:
    if valor is None:
        return ["BR"]
    if not isinstance(valor, (list, tuple)) or not valor:
        raise ErroMetaAds("Campo 'paises' deve ser uma lista não vazia de códigos ISO-2 (ex.: ['BR']).")
    out: list[str] = []
    vistos: set[str] = set()
    for item in valor:
        if not isinstance(item, str):
            raise ErroMetaAds("Cada país em 'paises' deve ser um código ISO-2 de duas letras.")
        cod = item.strip().upper()
        if not cod.isascii() or not _PAIS_ISO2_RE.fullmatch(cod):
            raise ErroMetaAds(f"Código de país inválido em 'paises': {cod!r}.")
        if cod not in vistos:
            vistos.add(cod)
            out.append(cod)
    return out


def _validar_idades(idade_min: Any, idade_max: Any) -> tuple[int, int]:
    imin = IDADE_MIN_LIMIT if idade_min is None else idade_min
    imax = IDADE_MAX_LIMIT if idade_max is None else idade_max
    if isinstance(imin, bool) or not isinstance(imin, int):
        raise ErroMetaAds("Campo 'idade_min' deve ser inteiro entre 18 e 65.")
    if isinstance(imax, bool) or not isinstance(imax, int):
        raise ErroMetaAds("Campo 'idade_max' deve ser inteiro entre 18 e 65.")
    if imin < IDADE_MIN_LIMIT or imax > IDADE_MAX_LIMIT or imin > imax:
        raise ErroMetaAds(
            f"Faixa etária inválida: idade_min e idade_max devem estar entre {IDADE_MIN_LIMIT} e {IDADE_MAX_LIMIT} com idade_min <= idade_max."
        )
    return imin, imax


def _validar_categoria_especial(spec: Mapping[str, Any]) -> str:
    if "categoria_especial" not in spec or spec.get("categoria_especial") is None:
        return "nenhuma"
    bruto = spec.get("categoria_especial")
    if not isinstance(bruto, str):
        raise ErroMetaAds("Campo 'categoria_especial' aceita apenas 'nenhuma'.")
    limpo = bruto.strip().lower()
    if limpo not in CATEGORIAS_ESPECIAIS_SUPORTADAS:
        raise ErroMetaAds(
            "Categoria especial de anúncio não suportada; apenas 'nenhuma' é autorizada nesta versão."
        )
    return limpo


def _validar_objetivo(valor: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroMetaAds("Campo 'objetivo' é obrigatório.")
    chave = valor.strip().lower()
    cfg = OBJETIVOS_SUPORTADOS.get(chave)
    if cfg is None:
        suportados = ", ".join(OBJETIVOS_SUPORTADOS.keys())
        raise ErroMetaAds(f"Objetivo não suportado: {valor!r}. Combinações comprovadas: {suportados}.")
    return chave, cfg


def _rejeitar_status_ativo_em_criacao(objeto: Mapping[str, Any]) -> None:
    st = objeto.get("status")
    if st is not None and str(st).strip().upper() != "PAUSED":
        raise ErroMetaAds("Objetos de anúncio nunca podem ser criados com status ACTIVE; nascem sempre PAUSED.")


def _validar_variante(variante: Any, cfg_obj: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(variante, Mapping):
        raise ErroMetaAds("Cada variante de criativo deve ser um dicionário.")
    _rejeitar_status_ativo_em_criacao(variante)
    nome = _validar_texto_curto(variante.get("nome"), "variante.nome", minimo=1, maximo=255)
    mensagem = _validar_texto_curto(variante.get("mensagem"), "variante.mensagem", minimo=1, maximo=5000)

    titulo_raw = variante.get("titulo")
    titulo = ""
    if titulo_raw is not None and str(titulo_raw).strip() != "":
        titulo = _validar_texto_curto(titulo_raw, "variante.titulo", minimo=1, maximo=255)

    desc_raw = variante.get("descricao")
    descricao = ""
    if desc_raw is not None and str(desc_raw).strip() != "":
        descricao = _validar_texto_curto(desc_raw, "variante.descricao", minimo=1, maximo=500)

    tipo_raw = variante.get("tipo")
    if not isinstance(tipo_raw, str) or tipo_raw.strip().lower() not in TIPOS_MIDIA:
        raise ErroMetaAds("Campo 'variante.tipo' deve ser 'imagem' ou 'video'.")
    tipo = tipo_raw.strip().lower()

    cta_raw = variante.get("cta")
    if cta_raw is None or (isinstance(cta_raw, str) and not cta_raw.strip()):
        cta = str(cfg_obj["cta_padrao"])
    else:
        if not isinstance(cta_raw, str):
            raise ErroMetaAds("Campo 'variante.cta' deve ser texto.")
        cta = cta_raw.strip().upper()
    if cta not in cfg_obj["ctas_validos"]:
        raise ErroMetaAds(f"CTA {cta!r} não é compatível com o objetivo selecionado.")

    return {
        "nome": nome,
        "mensagem": mensagem,
        "titulo": titulo,
        "descricao": descricao,
        "cta": cta,
        "tipo": tipo,
    }


# Logo depois de gravar, a Meta às vezes devolve o estado antigo: em 23/12/2026, 3 de 41 operações pararam por isso.
# Duas leituras seguidas sob a trava da campanha somam no máximo 22 s, menos que os 30 s que "Pausar agora" espera por ela.
ESPERAS_LEITURA_ATRASADA = (3.0, 8.0)
_dormir = time.sleep


def reler_ate(
    ler: Callable[[], Any], confere: Callable[[Any], bool], esperas: tuple[float, ...] = ESPERAS_LEITURA_ATRASADA
) -> Any:
    """Lê e, se não conferir, espera e relê. Devolve a última leitura; quem chama continua obrigado a conferir.

    Não use para público, verba ou prazo com a campanha ativa: ali, qualquer divergência vista exige pausa imediata."""
    lido = ler()
    for espera in esperas:
        if confere(lido):
            break
        _dormir(espera)
        lido = ler()
    return lido


def _validar_publico_detalhado(valor: Any, *, objetivo: str | None) -> list[dict[str, Any]] | None:
    """Público detalhado só é oferecido em tráfego, o único objetivo em que foi conferido na Meta."""
    if valor is None:
        return None
    if objetivo is not None and objetivo != "trafego":
        raise ErroMetaAds("Público detalhado está disponível só para campanhas de tráfego.")
    try:
        return normalizar_grupos(valor)
    except PublicoMetaErro as exc:
        raise ErroMetaAds(str(exc)) from None


def _validar_publico_listas(valor: Any, *, objetivo: str | None, publico_detalhado: Any) -> list[dict[str, str]] | None:
    """Público de lista: também só em tráfego, e nunca junto do público por interesse."""
    if valor is None:
        return None
    if objetivo is not None and objetivo != "trafego":
        raise ErroMetaAds("Público de lista está disponível só para campanhas de tráfego.")
    if publico_detalhado:
        raise ErroMetaAds("Escolha público de lista ou por interesse, não os dois.")
    try:
        return normalizar_listas(valor)
    except PublicoMetaErro as exc:
        raise ErroMetaAds(str(exc)) from None


def _validar_spec_completo(spec: Any, *, exigir_periodo_e_orcamento: bool = True) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise ErroMetaAds("Especificação de campanha ('spec') deve ser um dicionário.")
    _rejeitar_status_ativo_em_criacao(spec)

    nome = _validar_texto_curto(spec.get("nome"), "nome", minimo=1, maximo=255)
    objetivo, cfg_obj = _validar_objetivo(spec.get("objetivo"))
    categoria_especial = _validar_categoria_especial(spec)
    pagina_id = _validar_id_numerico(spec.get("pagina_id"), "pagina_id")

    ig_raw = spec.get("instagram_id")
    instagram_id: str | None = None
    if ig_raw is not None and str(ig_raw).strip() != "":
        instagram_id = _validar_id_numerico(ig_raw, "instagram_id")

    pixel_id: str | None = None
    evento: str | None = None
    app_id: str | None = None
    loja_url: str | None = None
    user_os_loja: str | None = None
    url_destino: str | None = None

    if cfg_obj["exige_pixel"]:
        pixel_id = _validar_id_numerico(spec.get("pixel_id"), "pixel_id")
        ev_raw = spec.get("evento")
        if ev_raw is None or (isinstance(ev_raw, str) and not ev_raw.strip()):
            evento = str(cfg_obj["evento_padrao"])
        else:
            if not isinstance(ev_raw, str):
                raise ErroMetaAds("Campo 'evento' deve ser texto.")
            evento = ev_raw.strip().upper()
        if evento not in cfg_obj["eventos_validos"]:
            raise ErroMetaAds(f"Evento de conversão {evento!r} não suportado para objetivo '{objetivo}'.")
        url_destino = _validar_url_https_publica(spec.get("url_destino"), "url_destino")
    elif cfg_obj["exige_app"]:
        app_id = _validar_id_numerico(spec.get("app_id"), "app_id")
        loja_url, user_os_loja = _validar_loja_url(spec.get("loja_url"))
        if spec.get("url_destino") is not None and str(spec.get("url_destino")).strip() != "":
            url_destino = _validar_url_https_publica(spec.get("url_destino"), "url_destino")
        else:
            url_destino = loja_url
    else:
        url_destino = _validar_url_https_publica(spec.get("url_destino"), "url_destino")

    orcamento_centavos: int | None = None
    inicio_iso: str | None = None
    fim_iso: str | None = None
    if exigir_periodo_e_orcamento:
        orcamento_centavos = _validar_orcamento_centavos(spec.get("orcamento_centavos"))
        inicio_iso, inicio_dt = _validar_iso_com_timezone(spec.get("inicio"), "inicio")
        fim_iso, fim_dt = _validar_iso_com_timezone(spec.get("fim"), "fim")
        if fim_dt <= inicio_dt:
            raise ErroMetaAds("Campo 'fim' deve ser estritamente posterior a 'inicio'.")

    paises = _validar_paises(spec.get("paises"))
    idade_min, idade_max = _validar_idades(spec.get("idade_min"), spec.get("idade_max"))
    publico_detalhado = _validar_publico_detalhado(spec.get("publico_detalhado"), objetivo=objetivo)
    publico_listas = _validar_publico_listas(spec.get("publico_listas"), objetivo=objetivo, publico_detalhado=publico_detalhado)

    variantes_norm: list[dict[str, Any]] = []
    if "variantes" in spec and spec.get("variantes") is not None:
        raw_vars = spec.get("variantes")
        if not isinstance(raw_vars, (list, tuple)) or not raw_vars:
            raise ErroMetaAds("Campo 'variantes' deve ser uma lista não vazia de variantes.")
        variantes_norm = [_validar_variante(v, cfg_obj) for v in raw_vars]

    return {
        "nome": nome,
        "objetivo": objetivo,
        "cfg_objetivo": cfg_obj,
        "categoria_especial": categoria_especial,
        "pagina_id": pagina_id,
        "instagram_id": instagram_id,
        "url_destino": url_destino,
        "orcamento_centavos": orcamento_centavos,
        "inicio": inicio_iso,
        "fim": fim_iso,
        "paises": paises,
        "idade_min": idade_min,
        "idade_max": idade_max,
        "publico_detalhado": publico_detalhado,
        "publico_listas": publico_listas,
        "pixel_id": pixel_id,
        "evento": evento,
        "app_id": app_id,
        "loja_url": loja_url,
        "user_os_loja": user_os_loja,
        "variantes": variantes_norm,
    }


def _validar_caminho_graph(caminho: str) -> str:
    limpo = (caminho or "").strip().lstrip("/")
    if not limpo or not limpo.isascii() or not _CAMINHO_SEGURO_RE.fullmatch(limpo):
        raise ErroMetaAds("Caminho da Meta Graph API inválido.")
    if ".." in limpo or "//" in limpo:
        raise ErroMetaAds("Caminho da Meta Graph API contém segmento não permitido.")
    return limpo


def _validar_url_graph_fixa(url: str, *, caminho_esperado: str | None = None) -> str:
    bruto = (url or "").strip()
    if not bruto or len(bruto) > 4000:
        raise ErroMetaAds("URL da Meta Graph API inválida.")
    try:
        sp = urlsplit(bruto)
    except ValueError as exc:
        raise ErroMetaAds("URL da Meta Graph API malformada.") from exc
    if sp.scheme.lower() != "https":
        raise ErroMetaAds("Somente HTTPS é permitido para chamadas à Meta Graph API.")
    if (sp.hostname or "").lower() != META_GRAPH_HOST:
        raise ErroMetaAds("Destino bloqueado: apenas 'graph.facebook.com' é permitido.")
    if sp.port not in (None, 443):
        raise ErroMetaAds("Porta não autorizada para chamadas à Meta Graph API.")
    if sp.username or sp.password or sp.fragment:
        raise ErroMetaAds("URL da Meta Graph API contém formato não permitido.")
    path = sp.path or ""
    path_lower = path.lower()
    if ".." in path or "%2e" in path_lower or "%2f" in path_lower or "\\" in path:
        raise ErroMetaAds("Caminho da Meta Graph API bloqueado por segurança.")
    if caminho_esperado is not None:
        esperado_re = rf"^/v[0-9]+\.[0-9]+/{re.escape(caminho_esperado)}$"
        if not re.fullmatch(esperado_re, path):
            raise ErroMetaAds("URL de destino diverge do endpoint esperado na Meta Graph API.")
    else:
        if not re.fullmatch(r"^/v[0-9]+\.[0-9]+/[A-Za-z0-9_/-]{1,160}$", path):
            raise ErroMetaAds("Caminho da Meta Graph API fora do padrão permitido.")
    for chave, _ in parse_qsl(sp.query, keep_blank_values=True):
        if chave.lower() == "access_token":
            raise ErroMetaAds("Token nunca pode trafegar em query string da Meta Graph API.")
    return bruto


def _validar_arquivo_midia(path: str | Path, tipo: str) -> tuple[Path, bytes, str, str]:
    if tipo not in TIPOS_MIDIA:
        raise ErroMetaAds("Tipo de mídia inválido; use 'imagem' ou 'video'.")
    try:
        arquivo = Path(path)
    except TypeError as exc:
        raise ErroMetaAds("Caminho do arquivo de mídia inválido.") from exc
    if not arquivo.exists() or not arquivo.is_file():
        raise ErroMetaAds("Arquivo de mídia não encontrado.")

    ext = arquivo.suffix.lower()
    if tipo == "imagem":
        mime = _EXTENSOES_IMAGEM.get(ext)
        limite = TAMANHO_MAX_IMAGEM_BYTES
        if not mime:
            raise ErroMetaAds("Formato de imagem não suportado; use JPG, PNG ou WEBP.")
    else:
        mime = _EXTENSOES_VIDEO.get(ext)
        limite = TAMANHO_MAX_VIDEO_BYTES
        if not mime:
            raise ErroMetaAds("Formato de vídeo não suportado; use MP4 ou MOV.")

    tamanho = arquivo.stat().st_size
    if tamanho <= 0:
        raise ErroMetaAds("Arquivo de mídia está vazio.")
    if tamanho > limite:
        raise ErroMetaAds(f"Arquivo de {tipo} excede o limite máximo permitido ({limite} bytes).")

    conteudo = arquivo.read_bytes()
    if tipo == "imagem":
        eh_jpeg = conteudo.startswith(b"\xff\xd8\xff")
        eh_png = conteudo.startswith(b"\x89PNG\r\n\x1a\n")
        eh_webp = len(conteudo) >= 12 and conteudo[:4] == b"RIFF" and conteudo[8:12] == b"WEBP"
        if not (eh_jpeg or eh_png or eh_webp):
            raise ErroMetaAds("Conteúdo do arquivo não corresponde a uma imagem JPG, PNG ou WEBP válida.")
    else:
        eh_iso_bmff = len(conteudo) >= 12 and conteudo[4:8] == b"ftyp"
        if not eh_iso_bmff:
            raise ErroMetaAds("Conteúdo do arquivo não corresponde a um vídeo MP4/MOV válido.")

    nome_seguro = re.sub(r"[^A-Za-z0-9._-]", "_", arquivo.name)
    nome_seguro = nome_seguro.strip("._") or f"midia{ext}"
    if not nome_seguro.lower().endswith(ext):
        nome_seguro = f"{nome_seguro}{ext}"
    return arquivo, conteudo, mime or (mimetypes.guess_type(nome_seguro)[0] or "application/octet-stream"), nome_seguro


def _montar_multipart_arquivo(campo: str, nome_arquivo: str, mime: str, conteudo: bytes) -> tuple[str, bytes]:
    boundary = f"----SocialArcadyaMetaAds{secrets.token_hex(16)}"
    cabecalho = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{campo}"; filename="{nome_arquivo}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    rodape = f"\r\n--{boundary}--\r\n".encode("utf-8")
    return f"multipart/form-data; boundary={boundary}", cabecalho + conteudo + rodape


def _transport_padrao_meta(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float = META_ADS_TIMEOUT_PADRAO,
) -> HttpRespConector:
    _validar_url_graph_fixa(url)
    resp = requests.request(
        method=method.upper(),
        url=url,
        headers=headers,
        data=body,
        timeout=timeout,
        allow_redirects=False,
    )
    try:
        conteudo = resp.content[: META_ADS_MAX_RESPOSTA_BYTES + 1]
        if len(conteudo) > META_ADS_MAX_RESPOSTA_BYTES:
            raise ErroMetaAds("Resposta da Meta Graph API excedeu o tamanho máximo seguro.")
        hdrs = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        return HttpRespConector(status_code=int(resp.status_code), body=conteudo, headers=hdrs)
    finally:
        resp.close()


def _normalizar_resposta_transport(bruta: Any) -> HttpRespConector:
    if isinstance(bruta, HttpRespConector):
        return bruta
    if isinstance(bruta, tuple):
        if len(bruta) == 2:
            status_code, body = bruta
            hdrs: dict[str, str] = {}
        elif len(bruta) == 3:
            status_code, body, hdrs = bruta
        else:
            raise TypeError("Tupla de resposta HTTP do transporte deve ter 2 ou 3 elementos.")
        corpo_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
        return HttpRespConector(
            status_code=int(status_code),
            body=corpo_bytes,
            headers={str(k).lower(): str(v) for k, v in dict(hdrs or {}).items()},
        )
    if hasattr(bruta, "status_code"):
        corpo = getattr(bruta, "body", None)
        if corpo is None:
            corpo = getattr(bruta, "content", b"")
        corpo_bytes = corpo.encode("utf-8") if isinstance(corpo, str) else bytes(corpo or b"")
        hdrs_raw = getattr(bruta, "headers", None) or {}
        return HttpRespConector(
            status_code=int(bruta.status_code),
            body=corpo_bytes,
            headers={str(k).lower(): str(v) for k, v in dict(hdrs_raw).items()},
        )
    raise TypeError("Retorno inválido do transporte HTTP injetado.")


def _parse_int_centavos_estrito(valor: Any) -> int | None:
    """Interpreta orçamento inteiro exato em centavos sem coerção de bool/float/truncamento."""
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int):
        return valor if valor >= 0 else None
    if isinstance(valor, str):
        if valor == "":
            return None
        if valor.isascii() and _DIGITOS_ASCII_RE.fullmatch(valor):
            return int(valor)
        return None
    return None


def _validar_orcamento_ausente_ou_zero(valor: Any, *, rotulo: str) -> None:
    if valor is None or valor == "":
        return
    parsed = _parse_int_centavos_estrito(valor)
    if parsed is None:
        raise ErroMetaAds(f"{rotulo} ilegível ou inválido; esperado inteiro exato em centavos.")
    if parsed != 0:
        raise ErroMetaAds(
            f"{rotulo} ({parsed}) não permitido; utilize apenas um único lifetime_budget no conjunto."
        )


def _extrair_creative_id_estrito(valor: Any) -> str | None:
    """Extrai ID numérico de criativo de resposta da Meta sem aceitar valor ausente ou conflitante."""
    if isinstance(valor, Mapping):
        raw_id = valor.get("id")
        raw_cid = valor.get("creative_id")
        cand_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else None
        cand_cid = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None
        if raw_id is not None and not isinstance(raw_id, str):
            return None
        if raw_cid is not None and not isinstance(raw_cid, str):
            return None
        if cand_id and cand_cid and cand_id != cand_cid:
            return None
        cand = cand_id or cand_cid
    elif isinstance(valor, str):
        cand = valor.strip() or None
    else:
        return None
    if not cand or not cand.isascii() or not _OBJETO_ID_RE.fullmatch(cand):
        return None
    return cand


def _extrair_int_opcional(valor: Any) -> int | None:
    if isinstance(valor, bool) or valor is None or valor == "":
        return None
    if isinstance(valor, int):
        return valor
    if isinstance(valor, str):
        limpo = valor.strip()
        if limpo.isascii() and _INT_ASSINADO_ASCII_RE.fullmatch(limpo):
            return int(limpo)
    return None


def _extrair_iso_epoch_utc(valor: Any) -> int | None:
    if not isinstance(valor, str) or not valor.strip():
        return None
    bruto = valor.strip()
    if "T" not in bruto and " " not in bruto:
        return None
    if bruto.endswith("Z"):
        bruto = bruto[:-1] + "+00:00"
    m_off = re.search(r"([+-])(\d{2})(\d{2})$", bruto)
    if m_off:
        bruto = bruto[: m_off.start()] + f"{m_off.group(1)}{m_off.group(2)}:{m_off.group(3)}"
    try:
        parsed = dt.datetime.fromisoformat(bruto)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return int(parsed.astimezone(dt.timezone.utc).timestamp())


def comparar_botao(aprovado: Mapping[str, Any], atual: Mapping[str, Any]) -> tuple[str, str] | None:
    """Devolve (botão aprovado, botão atual) se todo o resto dos dois criativos for igual; None se algo mais mudou."""
    def separar(criativo: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
        resto = deepcopy({k: v for k, v in criativo.items() if k not in _CRIATIVO_GERADOS})
        story = resto.get("object_story_spec")
        dados = (story.get("link_data") or story.get("video_data")) if isinstance(story, dict) else None
        botao = dados.get("call_to_action") if isinstance(dados, dict) else None
        tipo = botao.pop("type", None) if isinstance(botao, dict) else None
        # A Meta repete o botão fora do post; as cópias têm de dizer o mesmo.
        copias = [resto.pop("call_to_action_type", tipo)]
        if isinstance(resto.get("call_to_action"), dict):
            copias.append(resto["call_to_action"].pop("type", tipo))
        # O Gerenciador repete aqui o título do anúncio. Título diferente ou mídia de outra campanha continua sendo mudança.
        if resto.get("media_sourcing_spec") == {"titles": [{"text": resto.get("title")}]}:
            resto.pop("media_sourcing_spec")
        return resto, tipo if isinstance(tipo, str) and all(c == tipo for c in copias) else ""

    (resto_a, de), (resto_b, para) = separar(aprovado), separar(atual)
    return (de, para) if de and para and resto_a == resto_b else None


# A Meta amplia público de lista por padrão. Só fica restrito a quem está nele mandando as duas chaves em zero, e ela as devolve.
LISTA_SEM_AMPLIACAO = {"custom_audience": 0, "lookalike": 0}


def _lista_ampliada_pela_meta(conjunto: Mapping[str, Any]) -> bool:
    """`targeting_optimization_types` é só leitura e mostra a ampliação que a Meta impõe, mesmo recusada. Ausente é não imposta."""
    if not (conjunto.get("targeting") or {}).get("custom_audiences"):
        return False
    tipos = conjunto.get("targeting_optimization_types")
    if isinstance(tipos, list) and all(isinstance(t, Mapping) for t in tipos):
        tipos = {t.get("key"): t.get("value") for t in tipos}
    if not tipos:
        return False
    return not isinstance(tipos, Mapping) or any(
        _parse_int_centavos_estrito(tipos[k]) != 0 for k in LISTA_SEM_AMPLIACAO if k in tipos
    )


def _criterio_neutro(chave: str, valor: Any) -> bool:
    """Critérios que a Meta pode devolver sem mudar o público: expansão ou idade desconhecida desligadas."""
    if chave == "user_age_unknown":
        return valor is False
    if chave == "targeting_optimization":
        return isinstance(valor, str) and valor.strip().lower() == "none"
    if chave == "targeting_relaxation_types":
        return isinstance(valor, Mapping) and all(_parse_int_centavos_estrito(v) == 0 for v in valor.values())
    return chave == "targeting_as_signal" and _parse_int_centavos_estrito(valor) == 0


def _publico_complementar_meta(t: Any) -> bool:
    """Distingue o perfil completo observado no readback; não é uma autorização de veiculação.

    Com público específico, a Meta inclui quem frequenta o país e deixa a idade desconhecida desligada: é menos do que o aceite cobre."""
    if not isinstance(t, Mapping):
        return False
    idade_desconhecida = t.get("user_age_unknown")
    if idade_desconhecida is not True and not (idade_desconhecida is False and (t.get("flexible_spec") or t.get("custom_audiences"))):
        return False
    if {k for k, v in t.items() if k not in ("flexible_spec", "custom_audiences", "user_age_unknown") and not _criterio_neutro(k, v)} != {
        "geo_locations", "age_min", "age_max", "targeting_automation"
    }:
        return False
    geo, auto = t["geo_locations"], t["targeting_automation"]
    if not isinstance(geo, Mapping) or set(geo) != {"countries", "location_types"}:
        return False
    locais = geo["location_types"]
    return (
        type(t["age_min"]) is int and t["age_min"] == IDADE_MIN_LIMIT
        and type(t["age_max"]) is int and t["age_max"] == IDADE_MAX_LIMIT
        and isinstance(locais, list) and len(locais) == 3
        and all(isinstance(x, str) for x in locais)
        and set(locais) == {"home", "recent", "frequently_in"}
        and isinstance(auto, Mapping) and set(auto) == {"advantage_audience"}
        and type(auto["advantage_audience"]) is int and auto["advantage_audience"] == 0
    )


def _validar_targeting_readback(
    targeting_remoto: Any,
    *,
    paises_esperados: list[str],
    idade_min: int,
    idade_max: int,
    user_os_esperado: str | None = None,
    somente_facebook: bool = False,
    publico_detalhado: Any = None,
    publico_listas: Any = None,
) -> list[str]:
    """Confere targeting remoto contra países, faixa etária e ausência de segmentações/expansões divergentes."""
    divergencias: list[str] = []
    if not isinstance(targeting_remoto, Mapping) or not targeting_remoto:
        return ["Targeting remoto ausente ou inválido no conjunto."]
    complementar = not somente_facebook and not user_os_esperado and _publico_complementar_meta(targeting_remoto)

    # 1. Países e geo_locations
    geo = targeting_remoto.get("geo_locations")
    if not isinstance(geo, Mapping):
        divergencias.append("Campo geo_locations ausente ou inválido no targeting remoto.")
    else:
        raw_countries = geo.get("countries")
        if not isinstance(raw_countries, list) or not raw_countries:
            divergencias.append("Países ausentes ou inválidos no targeting remoto.")
        else:
            paises_rem: list[str] = []
            pais_invalido = False
            for item in raw_countries:
                if not isinstance(item, str):
                    pais_invalido = True
                    break
                cod = item.strip().upper()
                if not cod.isascii() or not _PAIS_ISO2_RE.fullmatch(cod):
                    pais_invalido = True
                    break
                paises_rem.append(cod)
            paises_esp_norm = [p.strip().upper() for p in paises_esperados]
            if pais_invalido or len(paises_rem) != len(set(paises_rem)) or set(paises_rem) != set(paises_esp_norm):
                divergencias.append(
                    f"Países remotos ({paises_rem}) divergem dos países aprovados ({paises_esp_norm})."
                )
        for chave_geo, val_geo in geo.items():
            if chave_geo == "countries":
                continue
            if val_geo in (None, "", [], {}):
                continue
            if chave_geo == "location_types":
                if complementar:
                    continue
                if (
                    isinstance(val_geo, list)
                    and all(isinstance(x, str) for x in val_geo)
                    and {x.strip().lower() for x in val_geo} <= _GEO_LOCATION_TYPES_PADRAO
                ):
                    continue
            divergencias.append(f"Segmentação geográfica divergente em geo_locations.{chave_geo}.")

    # 2. Faixa etária estrita (sem coerção de bool/float)
    age_min_rem = _parse_int_centavos_estrito(targeting_remoto.get("age_min"))
    age_max_rem = _parse_int_centavos_estrito(targeting_remoto.get("age_max"))
    if age_min_rem != idade_min or age_max_rem != idade_max:
        divergencias.append(
            f"Faixa etária remota ({age_min_rem}-{age_max_rem}) diverge da aprovada ({idade_min}-{idade_max})."
        )

    # 3. Expansões automáticas / Advantage+ Audience
    ta = targeting_remoto.get("targeting_automation")
    if ta is not None:
        if not isinstance(ta, Mapping):
            divergencias.append("Campo targeting_automation remoto inválido.")
        else:
            for chave_ta, val_ta in ta.items():
                if chave_ta == "advantage_audience":
                    adv = _parse_int_centavos_estrito(val_ta)
                    if adv != 0:
                        divergencias.append(
                            f"Expansão Advantage+ Audience remota não permitida ({val_ta!r})."
                        )
                elif val_ta not in (None, 0, False, "", [], {}):
                    divergencias.append(f"Automação de targeting divergente em targeting_automation.{chave_ta}.")

    # 4. Dispositivo e sistema operacional (apenas para instalações de app)
    dev_plat = targeting_remoto.get("device_platforms")
    user_os = targeting_remoto.get("user_os")
    if user_os_esperado:
        dev_ok = (
            isinstance(dev_plat, list)
            and len(dev_plat) == 1
            and isinstance(dev_plat[0], str)
            and dev_plat[0].strip().lower() == "mobile"
        )
        os_ok = (
            isinstance(user_os, list)
            and len(user_os) == 1
            and isinstance(user_os[0], str)
            and user_os[0].strip() == user_os_esperado
        )
        if not dev_ok:
            divergencias.append("device_platforms remoto diverge do esperado (['mobile']) para app.")
        if not os_ok:
            divergencias.append(f"user_os remoto diverge do esperado ([{user_os_esperado!r}]) para app.")
    else:
        if dev_plat not in (None, "", []):
            divergencias.append("Segmentação device_platforms divergente detectada no targeting remoto.")
        if user_os not in (None, "", []):
            divergencias.append("Segmentação user_os divergente detectada no targeting remoto.")

    if somente_facebook and targeting_remoto.get("publisher_platforms") != ["facebook"]:
        divergencias.append("A campanha não possui um Instagram confirmado; o posicionamento precisa ser somente Facebook.")

    if publico_listas and not mesmas_listas(targeting_remoto.get("custom_audiences"), publico_listas):
        divergencias.append("Público de lista remoto ausente ou diferente do aprovado.")
    if publico_listas:
        ampliacao = targeting_remoto.get("targeting_relaxation_types")
        if not isinstance(ampliacao, Mapping) or any(
            _parse_int_centavos_estrito(ampliacao.get(k)) != 0 for k in LISTA_SEM_AMPLIACAO
        ):
            divergencias.append("A Meta não confirmou desligada a ampliação do público de lista.")
    if publico_detalhado and not mesmos_grupos(targeting_remoto.get("flexible_spec"), publico_detalhado):
        divergencias.append("Público detalhado remoto ausente ou diferente do aprovado.")

    # 5. Qualquer outra segmentação ou expansão divergente relevante (fail-closed)
    for chave_t, val_t in targeting_remoto.items():
        if (chave_t == "flexible_spec" and publico_detalhado) or (chave_t == "custom_audiences" and publico_listas):
            continue
        if chave_t == "user_age_unknown" and complementar:
            continue
        if chave_t == "publisher_platforms" and somente_facebook:
            continue
        if chave_t in _TARGETING_CHAVES_PERMITIDAS:
            continue
        if val_t in (None, "", [], {}):
            continue
        if _criterio_neutro(chave_t, val_t):
            continue
        divergencias.append(f"Segmentação ou expansão divergente detectada no targeting remoto: '{chave_t}'.")

    return divergencias


def _extrair_float_opcional(valor: Any) -> float | None:
    if valor is None or valor == "":
        return None
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def _mesma_conta(raw_account_id: Any, conta_numerica_esperada: str) -> bool:
    if raw_account_id is None:
        return False
    bruto = str(raw_account_id).strip().lower()
    if bruto.startswith("act_"):
        bruto = bruto[4:]
    return bruto.isascii() and bruto == conta_numerica_esperada


def gerar_capa_video_png(
    destino: str | Path,
    *,
    largura: int = 1280,
    altura: int = 720,
    cor_fundo: tuple[int, int, int] = (18, 24, 38),
) -> Path:
    """Gera uma capa PNG neutra válida para envio via `enviar_midia(path, 'imagem')`."""
    if not (320 <= largura <= 4096 and 320 <= altura <= 4096):
        raise ErroMetaAds("Dimensões da capa de vídeo devem estar entre 320 e 4096 pixels.")
    caminho = Path(destino)
    if caminho.suffix.lower() != ".png":
        raise ErroMetaAds("Arquivo de destino da capa gerada deve ter extensão '.png'.")
    caminho.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (largura, altura), cor_fundo)
    try:
        img.save(caminho, format="PNG")
    finally:
        img.close()
    return caminho


class MetaAdsAPI:
    """Cliente oficial da Meta Graph Marketing API para gestão completa de campanhas.

    Args:
        token: Token de acesso Meta (System User ou equivalente com `ads_management`).
            Enviado exclusivamente no cabeçalho `Authorization: Bearer ...` e nunca
            registrado em logs ou mensagens de erro.
        conta_id: Identificador da conta de anúncios (`act_<digitos>` ou `<digitos>`).
        transport: Transporte HTTP injetável para testes determinísticos sem rede externa.
            Quando omitido, usa `requests.request(..., allow_redirects=False)` restrito a
            `https://graph.facebook.com`.

            Assinatura esperada para `transport`:
                `transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float)`
                -> `HttpRespConector | tuple[int, bytes] | tuple[int, bytes, dict[str, str]]`
        timeout: Tempo limite padrão em segundos para chamadas HTTP (padrão: 20.0s).
    """

    def __init__(
        self,
        token: str,
        conta_id: str,
        transport: MetaAdsTransportFn | None = None,
        *,
        timeout: float = META_ADS_TIMEOUT_PADRAO,
    ) -> None:
        if not isinstance(token, str):
            raise ErroMetaAds("Token Meta Ads deve ser texto não vazio.")
        token_limpo = token.strip()
        if len(token_limpo) < 4 or any(ch.isspace() or ord(ch) < 32 for ch in token_limpo):
            raise ErroMetaAds("Token Meta Ads inválido.")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not (1.0 <= float(timeout) <= META_ADS_TIMEOUT_MAX):
            raise ErroMetaAds(f"Timeout inválido; informe entre 1 e {int(META_ADS_TIMEOUT_MAX)} segundos.")

        self._token = token_limpo
        self.conta_id, self.conta_id_numerico = _normalizar_conta_id(conta_id)
        self._transport: MetaAdsTransportFn = transport or _transport_padrao_meta
        self.timeout = float(timeout)

    def __repr__(self) -> str:
        return f"MetaAdsAPI(conta_id={self.conta_id!r}, versao={META_GRAPH_VERSION!r})"

    def _cabecalhos(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    def _montar_url(self, caminho: str, params: list[tuple[str, str]] | None = None) -> str:
        caminho_seguro = _validar_caminho_graph(caminho)
        base = f"{META_GRAPH_BASE_URL}/{caminho_seguro}"
        if params:
            for k, _ in params:
                if k.lower() == "access_token":
                    raise ErroMetaAds("Token nunca pode ser incluído em parâmetros de URL.")
            url = f"{base}?{urlencode(params)}"
        else:
            url = base
        return _validar_url_graph_fixa(url, caminho_esperado=caminho_seguro)

    def _executar(
        self,
        method: str,
        caminho: str,
        *,
        params: list[tuple[str, str]] | None = None,
        json_body: Mapping[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        mutacao: bool = False,
        timeout: float | None = None,
        contexto: str = "Meta Marketing API",
    ) -> dict[str, Any]:
        metodo = method.upper()
        url = self._montar_url(caminho, params)
        hdrs_extra: dict[str, str] = {}
        body: bytes | None = None

        if json_body is not None:
            if "access_token" in json_body:
                raise ErroMetaAds("Token nunca pode trafegar no corpo JSON.")
            body = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            hdrs_extra["Content-Type"] = "application/json"
        elif raw_body is not None:
            body = raw_body
            if content_type:
                hdrs_extra["Content-Type"] = content_type

        hdrs = self._cabecalhos(hdrs_extra)
        tempo = self.timeout if timeout is None else float(timeout)

        try:
            bruta = self._transport(metodo, url, hdrs, body, tempo)
            resp = _normalizar_resposta_transport(bruta)
        except ErroMetaAds as exc:
            msg_limpa = _sanitizar_texto(str(exc), token=self._token, limite=300) or f"{contexto}: falha na chamada."
            raise ErroMetaAds(
                msg_limpa,
                incerto=bool(exc.incerto or mutacao),
                codigo_http=exc.codigo_http,
                codigo_meta=exc.codigo_meta,
                subcodigo_meta=exc.subcodigo_meta,
                tipo_meta=_sanitizar_texto(exc.tipo_meta, token=self._token, limite=80) or None,
                fbtrace_id=_sanitizar_texto(exc.fbtrace_id, token=self._token, limite=80) or None,
            ) from None
        except Exception as exc:
            classe = exc.__class__.__name__
            if mutacao:
                raise ErroMetaAds(
                    f"{contexto}: falha de comunicação após envio POST ({classe}); "
                    "resultado incerto — consulte estado()/membros() antes de tentar novamente.",
                    incerto=True,
                ) from None
            raise ErroMetaAds(
                f"{contexto}: falha de comunicação com graph.facebook.com ({classe}).",
                incerto=False,
            ) from None

        if 300 <= resp.status_code < 400:
            raise ErroMetaAds(
                f"{contexto}: redirecionamento HTTP {resp.status_code} bloqueado pela política de segurança.",
                incerto=mutacao,
                codigo_http=resp.status_code,
            )

        if len(resp.body) > META_ADS_MAX_RESPOSTA_BYTES:
            raise ErroMetaAds(
                f"{contexto}: resposta excedeu o tamanho máximo seguro.",
                incerto=mutacao,
                codigo_http=resp.status_code,
            )

        corpo_vazio = not resp.body or not resp.body.strip()
        if corpo_vazio and resp.status_code < 400 and mutacao:
            raise ErroMetaAds(
                f"{contexto}: resposta HTTP {resp.status_code} sem corpo/recibo após envio POST; "
                "resultado incerto — consulte estado()/membros() antes de repetir.",
                incerto=True,
                codigo_http=resp.status_code,
            )

        try:
            dados = json.loads(resp.body.decode("utf-8", errors="replace")) if not corpo_vazio else {}
        except ValueError:
            eh_incerto = mutacao and (
                resp.status_code < 400 or resp.status_code >= 500 or resp.status_code == 408
            )
            raise ErroMetaAds(
                f"{contexto}: resposta não é JSON válido (HTTP {resp.status_code}).",
                incerto=eh_incerto,
                codigo_http=resp.status_code,
            ) from None

        tem_erro_envelope = isinstance(dados, dict) and dados.get("error") not in (None, False, "", {}, [])
        if resp.status_code >= 400 or tem_erro_envelope:
            raw_err = dados.get("error") if isinstance(dados, dict) else None
            err_obj = raw_err if isinstance(raw_err, dict) else {}
            codigo_meta = _extrair_int_opcional(err_obj.get("code"))
            subcodigo_meta = _extrair_int_opcional(err_obj.get("error_subcode"))
            tipo_meta = _sanitizar_texto(err_obj.get("type"), token=self._token, limite=80) or None
            fbtrace_id = _sanitizar_texto(err_obj.get("fbtrace_id"), token=self._token, limite=80) or None
            detalhe_bruto = err_obj.get("error_user_msg") or err_obj.get("message")
            if not detalhe_bruto and isinstance(raw_err, str):
                detalhe_bruto = raw_err
            detalhe = _sanitizar_texto(
                detalhe_bruto,
                token=self._token,
                limite=200,
            )
            raw_transient = err_obj.get("is_transient")
            eh_transitorio = (
                raw_transient is True
                or (isinstance(raw_transient, str) and raw_transient.strip().lower() == "true")
                or (codigo_meta in (1, 2))
            )
            eh_incerto = mutacao and (
                resp.status_code >= 500
                or resp.status_code == 408
                or resp.status_code < 400
                or eh_transitorio
            )
            sufixo_codigo = f" (código Meta {codigo_meta})" if codigo_meta is not None else ""
            sufixo_detalhe = f": {detalhe}" if detalhe else ""
            aviso_incerto = (
                " Resultado incerto — consulte estado()/membros() antes de repetir."
                if eh_incerto
                else ""
            )
            msg_erro = _sanitizar_texto(
                f"{contexto}: HTTP {resp.status_code}{sufixo_codigo}{sufixo_detalhe}.{aviso_incerto}".strip(),
                token=self._token,
                limite=360,
            )
            raise ErroMetaAds(
                msg_erro,
                incerto=eh_incerto,
                codigo_http=resp.status_code,
                codigo_meta=codigo_meta,
                subcodigo_meta=subcodigo_meta,
                tipo_meta=tipo_meta,
                fbtrace_id=fbtrace_id,
            )

        if not isinstance(dados, dict):
            raise ErroMetaAds(
                f"{contexto}: formato de resposta inesperado da Meta Graph API.",
                incerto=mutacao,
                codigo_http=resp.status_code,
            )
        return dados

    def _paginar_cursor(
        self,
        caminho: str,
        params_base: list[tuple[str, str]],
        *,
        contexto: str,
        integridade_estrita: bool = False,
    ) -> list[dict[str, Any]]:
        caminho_seguro = _validar_caminho_graph(caminho)
        cursor_atual: str | None = None
        cursores_vistos: set[str] = set()
        itens: list[dict[str, Any]] = []

        for _ in range(META_ADS_MAX_PAGINAS):
            params = list(params_base)
            if cursor_atual is not None:
                params.append(("after", cursor_atual))
            dados = self._executar("GET", caminho_seguro, params=params, mutacao=False, contexto=contexto)
            lote = dados.get("data")
            if not isinstance(lote, list):
                raise ErroMetaAds(f"{contexto}: resposta sem lista 'data' esperada.")
            for item in lote:
                if not isinstance(item, dict):
                    raise ErroMetaAds(f"{contexto}: item inválido na resposta paginada.")
                itens.append(item)

            paging = dados.get("paging")
            if integridade_estrita and "paging" in dados:
                if (not isinstance(paging, dict)
                        or ("next" in paging and (not isinstance(paging["next"], str) or not paging["next"].strip()))
                        or ("cursors" in paging and not isinstance(paging["cursors"], dict))):
                    raise ErroMetaAds(f"{contexto}: paginação incompleta; não é possível comprovar o escopo.")
            if not isinstance(paging, dict):
                break
            next_raw = str(paging.get("next") or "").strip()
            if not next_raw:
                break

            # Valida que paging.next permanece no mesmo host/endpoint sem usar a URL crua
            # e sem jamais ecoar access_token na consulta seguinte.
            sp = urlsplit(next_raw)
            pares_sem_token = [
                (k, v)
                for k, v in parse_qsl(sp.query, keep_blank_values=True)
                if k.lower() != "access_token"
            ]
            url_sanitizada = urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(pares_sem_token), sp.fragment))
            _validar_url_graph_fixa(url_sanitizada, caminho_esperado=caminho_seguro)

            cursors = paging.get("cursors") if isinstance(paging.get("cursors"), dict) else {}
            prox_cursor = str(cursors.get("after") or "").strip()
            if not prox_cursor:
                for k, v in pares_sem_token:
                    if k == "after" and v.strip():
                        prox_cursor = v.strip()
                        break
            if not prox_cursor or not prox_cursor.isascii() or not _CURSOR_RE.fullmatch(prox_cursor):
                raise ErroMetaAds(f"{contexto}: paginação sem cursor 'after' válido.")
            if prox_cursor in cursores_vistos:
                raise ErroMetaAds(f"{contexto}: paginação retornou cursor repetido.")
            cursores_vistos.add(prox_cursor)
            cursor_atual = prox_cursor
        else:
            raise ErroMetaAds(f"{contexto}: paginação excedeu o limite seguro de {META_ADS_MAX_PAGINAS} páginas.")

        return itens

    def paginas_anunciaveis(self, *, instagram: bool = False) -> list[dict]:
        from app.ads_ativos import paginas_promoviveis, paginas_com_tarefa_anunciar
        diretas = paginas_promoviveis(
            lambda edge, args: self._executar("GET", edge, params=[(k, str(v)) for k, v in args.items()],
                                              contexto="Páginas anunciáveis"),
            self.conta_id, incluir_instagram=instagram,
        )
        if diretas:
            return diretas
        # Conta nova pode não ter promote_pages. Uma identidade que enxerga outras
        # contas não serve como prova de pertencimento à conta alvo.
        contas = self._paginar_cursor("me/adaccounts", [("fields", "id"), ("limit", "100")],
                                      contexto="Escopo da identidade de anúncios", integridade_estrita=True)
        if len(contas) != 1 or contas[0].get("id") != self.conta_id:
            return []
        self._exigir_conta_operavel_brl(operacao="Catálogo de identidades")
        linhas = self._paginar_cursor("me/accounts", [("fields", "id,name,tasks"), ("limit", "100")],
                                      contexto="Tarefas de anúncio atribuídas às páginas", integridade_estrita=True)
        return paginas_com_tarefa_anunciar(linhas)

    def confirmar_previa_pagina(self, pid: str) -> dict:
        """Prova de uso nesta conta por prévia GET, sem campanha, criativo persistido ou gasto."""
        from app.ads_ativos import CatalogoInvalido
        pid = _validar_id_numerico(pid, "pagina_id")
        spec = {"object_story_spec": {"page_id": pid, "link_data": {
            "link": "https://www.example.com/", "message": "Prévia técnica da integração."}}}
        dados = self._executar("GET", self.conta_id + "/generatepreviews",
            params=[("ad_format", "MOBILE_FEED_STANDARD"), ("creative", json.dumps(spec, separators=(",", ":")))],
            contexto="Confirmar a página na conta de anúncios, sem criar anúncio")
        partes = dados.get("data")
        if (not isinstance(partes, list) or len(partes) != 1 or not isinstance(partes[0], dict)
                or not isinstance(partes[0].get("body"), str) or not partes[0]["body"].strip()):
            raise CatalogoInvalido("A Meta não confirmou a prévia desta página na conta.")
        # O HTML remoto nunca é exibido, armazenado nem seguido. O IG só vem da página exata.
        try:
            pagina = self._executar("GET", pid, params=[("fields", "id,instagram_business_account{id,username}")],
                                    contexto="Confirmar Instagram comercial da página selecionada")
        except ErroMetaAds as exc:
            # Só a consulta OPCIONAL do Instagram: a prévia obrigatória acima já confirmou
            # a Página nesta conta. Respeitamos o limite — sem repetir ou mudar de credencial.
            if exc.codigo_meta == 80002 or exc.codigo_http == 429:
                return {"instagram_id": "", "instagram_handle": "", "instagram_pendente": True}
            if exc.codigo_meta not in (10, 100, 200):
                raise
            return {"instagram_id": "", "instagram_handle": ""}
        if pagina.get("id") != pid:
            raise CatalogoInvalido("A Meta devolveu outra página ao consultar o Instagram.")
        ig = pagina.get("instagram_business_account")
        if ig is None:
            return {"instagram_id": "", "instagram_handle": ""}
        if not isinstance(ig, dict) or not re.fullmatch(r"[0-9]{5,32}", str(ig.get("id") or "")):
            raise CatalogoInvalido("Identidade de Instagram não confirmada pela Meta.")
        return {"instagram_id": str(ig["id"]), "instagram_handle": str(ig.get("username") or "")[:80]}

    def cobranca(self) -> dict:
        """Leitura exclusiva da conta configurada; não busca cartão, pagador ou transações."""
        from app.ads_cobranca import ler_resumo_brl
        dados = self._executar("GET", self.conta_id,
            params=[("fields", "id,currency,balance,amount_spent,spend_cap")],
            contexto="Consulta de cobrança")
        return ler_resumo_brl(dados, self.conta_id)

    def verificar_conta(self) -> dict[str, Any]:
        """Consulta dados essenciais da conta de anúncios (`id`, `account_status`, `currency`, `timezone_name`)."""
        dados = self._executar(
            "GET",
            self.conta_id,
            params=[("fields", "id,account_status,currency,timezone_name")],
            mutacao=False,
            contexto="Verificação de conta Meta Ads",
        )
        id_retornado = str(dados.get("id") or "").strip()
        if not _mesma_conta(id_retornado, self.conta_id_numerico):
            raise ErroMetaAds("A Meta retornou uma conta diferente da conta configurada.")
        status_conta = _extrair_int_opcional(dados.get("account_status"))
        if status_conta is None:
            raise ErroMetaAds("Resposta da conta Meta Ads sem 'account_status' válido.")
        moeda = str(dados.get("currency") or "").strip().upper()
        fuso = str(dados.get("timezone_name") or "").strip()
        if not moeda or not fuso:
            raise ErroMetaAds("Resposta da conta Meta Ads incompleta (moeda ou fuso horário ausentes).")
        return {
            "id": self.conta_id,
            "account_status": status_conta,
            "currency": moeda,
            "timezone_name": fuso,
        }

    def _exigir_conta_operavel_brl(self, *, operacao: str) -> dict[str, Any]:
        conta = self.verificar_conta()
        if conta["account_status"] != 1:
            raise ErroMetaAds(
                f"{operacao} bloqueada: conta {self.conta_id} não está ativa (account_status={conta['account_status']})."
            )
        if conta["currency"] != "BRL":
            raise ErroMetaAds(
                f"{operacao} bloqueada: moeda da conta é {conta['currency']}, mas os orçamentos exigem BRL."
            )
        return conta

    def _montar_targeting(
        self,
        *,
        paises: list[str],
        idade_min: int,
        idade_max: int,
        user_os_loja: str | None = None,
        somente_facebook: bool = False,
        publico_detalhado: list[dict[str, Any]] | None = None,
        publico_listas: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        targeting: dict[str, Any] = {
            "geo_locations": {"countries": paises},
            "age_min": idade_min,
            "age_max": idade_max,
            "targeting_automation": {"advantage_audience": 0},
        }
        if somente_facebook:
            targeting["publisher_platforms"] = ["facebook"]
        if user_os_loja:
            targeting["device_platforms"] = ["mobile"]
            targeting["user_os"] = [user_os_loja]
        if publico_detalhado:
            targeting["flexible_spec"] = publico_detalhado
        if publico_listas:
            targeting["custom_audiences"] = [{"id": item["id"]} for item in publico_listas]
            targeting["targeting_relaxation_types"] = dict(LISTA_SEM_AMPLIACAO)
        return targeting

    def _montar_payload_campanha(self, spec_norm: Mapping[str, Any], *, validate_only: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": spec_norm["nome"],
            "objective": spec_norm["cfg_objetivo"]["objective"],
            "status": "PAUSED",
            "buying_type": "AUCTION",
            "special_ad_categories": [],
            "is_adset_budget_sharing_enabled": False,
        }
        if validate_only:
            payload["execution_options"] = ["validate_only"]
        return payload

    def validar_campanha(self, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Valida localmente todo o `spec` e executa dry-run remoto com `execution_options=['validate_only']`.

        Nunca cria campanha real na Meta. Como a Marketing API exige um `campaign_id`
        existente para validar conjuntos remotamente, o conjunto e os criativos são
        validados integralmente no adaptador local e a campanha passa por `validate_only`.
        """
        spec_norm = _validar_spec_completo(spec, exigir_periodo_e_orcamento=True)
        conta = self._exigir_conta_operavel_brl(operacao="Validação de campanha")
        payload = self._montar_payload_campanha(spec_norm, validate_only=True)
        dados = self._executar(
            "POST",
            f"{self.conta_id}/campaigns",
            json_body=payload,
            mutacao=False,
            contexto="Validação dry-run de campanha Meta Ads",
        )
        if dados.get("success") is not True or dados.get("id"):
            raise ErroMetaAds("Validação sem criação não confirmada pela Meta; nenhum reenvio foi feito.")
        cfg_obj = spec_norm["cfg_objetivo"]
        return {
            "valido": True,
            "modo": "validate_only",
            "conta": conta,
            "objetivo": spec_norm["objetivo"],
            "objetivo_meta": cfg_obj["objective"],
            "optimization_goal": cfg_obj["optimization_goal"],
            "billing_event": cfg_obj["billing_event"],
            "destination_type": cfg_obj["destination_type"],
            "orcamento_centavos": spec_norm["orcamento_centavos"],
            "resposta_meta": {"success": True},
        }

    def criar_campanha(self, spec: Mapping[str, Any]) -> str:
        """Cria campanha sempre `PAUSED`, sem orçamento compartilhado e com `special_ad_categories=[]`."""
        spec_norm = _validar_spec_completo(spec, exigir_periodo_e_orcamento=True)
        self._exigir_conta_operavel_brl(operacao="Criação de campanha")
        payload = self._montar_payload_campanha(spec_norm, validate_only=False)
        dados = self._executar(
            "POST",
            f"{self.conta_id}/campaigns",
            json_body=payload,
            mutacao=True,
            contexto="Criação de campanha Meta Ads",
        )
        return _extrair_id_criacao(dados, "campaign.id")

    def criar_conjunto(
        self, spec: Mapping[str, Any], campanha_id: str, *, antes_de_gravar: Callable[[], None] | None = None
    ) -> str:
        """Cria conjunto de anúncios `PAUSED` com `lifetime_budget` total em BRL e `end_time` obrigatório.

        `antes_de_gravar` roda depois das leituras, colado ao POST: se levantar erro, nada é criado."""
        camp_id = _validar_id_numerico(campanha_id, "campanha_id")
        spec_norm = _validar_spec_completo(spec, exigir_periodo_e_orcamento=True)
        self._exigir_conta_operavel_brl(operacao="Criação de conjunto")

        campanha = self.estado("campanha", camp_id)
        self._validar_campanha_sem_orcamento_proprio(campanha, operacao="Criação de conjunto")
        cfg_obj = spec_norm["cfg_objetivo"]
        if str(campanha.get("objective") or "").strip().upper() != cfg_obj["objective"]:
            raise ErroMetaAds(
                "Objetivo do conjunto diverge do objetivo configurado na campanha-pai."
            )
        membros_existentes = self.membros(camp_id)
        if membros_existentes.get("conjuntos"):
            raise ErroMetaAds(
                "Criação de conjunto bloqueada: a campanha já possui conjunto cadastrado; "
                "apenas 1 único conjunto com lifetime_budget é permitido por campanha."
            )

        nome_conj_raw = spec.get("nome_conjunto")
        if nome_conj_raw is not None and str(nome_conj_raw).strip():
            nome_conjunto = _validar_texto_curto(nome_conj_raw, "nome_conjunto", minimo=1, maximo=255)
        else:
            nome_conjunto = f"{spec_norm['nome']} - Conjunto"[:255]

        targeting = self._montar_targeting(
            paises=spec_norm["paises"],
            idade_min=spec_norm["idade_min"],
            idade_max=spec_norm["idade_max"],
            user_os_loja=spec_norm["user_os_loja"],
            somente_facebook=not bool(spec_norm["instagram_id"]),
            publico_detalhado=spec_norm["publico_detalhado"],
            publico_listas=spec_norm["publico_listas"],
        )

        payload: dict[str, Any] = {
            "name": nome_conjunto,
            "campaign_id": camp_id,
            "status": "PAUSED",
            "lifetime_budget": spec_norm["orcamento_centavos"],
            "start_time": spec_norm["inicio"],
            "end_time": spec_norm["fim"],
            "optimization_goal": cfg_obj["optimization_goal"],
            "billing_event": cfg_obj["billing_event"],
            "bid_strategy": cfg_obj["bid_strategy"],
            "destination_type": cfg_obj["destination_type"],
            "targeting": targeting,
        }

        if cfg_obj["exige_pixel"]:
            payload["promoted_object"] = {
                "pixel_id": spec_norm["pixel_id"],
                "custom_event_type": spec_norm["evento"],
            }
        elif cfg_obj["exige_app"]:
            payload["promoted_object"] = {
                "application_id": spec_norm["app_id"],
                "object_store_url": spec_norm["loja_url"],
            }

        if antes_de_gravar is not None:
            antes_de_gravar()
        dados = self._executar(
            "POST",
            f"{self.conta_id}/adsets",
            json_body=payload,
            mutacao=True,
            contexto="Criação de conjunto Meta Ads",
        )
        return _extrair_id_criacao(dados, "adset.id")

    def enviar_midia(self, path: str | Path, tipo: str) -> str:
        """Envia imagem (`/adimages`, retorna `image_hash`) ou vídeo (`/advideos`, retorna `video_id`)."""
        tipo_norm = (tipo or "").strip().lower() if isinstance(tipo, str) else ""
        _, conteudo, mime, nome_seguro = _validar_arquivo_midia(path, tipo_norm)

        if tipo_norm == "imagem":
            content_type, corpo = _montar_multipart_arquivo("filename", nome_seguro, mime, conteudo)
            dados = self._executar(
                "POST",
                f"{self.conta_id}/adimages",
                raw_body=corpo,
                content_type=content_type,
                mutacao=True,
                timeout=max(self.timeout, META_ADS_TIMEOUT_UPLOAD),
                contexto="Envio de imagem Meta Ads",
            )
            images = dados.get("images")
            if not isinstance(images, dict) or not images:
                raise ErroMetaAds("Resposta de envio de imagem sem campo 'images'.", incerto=True)
            for item in images.values():
                if isinstance(item, dict) and item.get("hash"):
                    try:
                        return _validar_image_hash(item["hash"], "adimage.hash")
                    except ErroMetaAds as exc:
                        raise ErroMetaAds(
                            "Resposta de envio de imagem retornou 'hash' inválido após envio POST; "
                            "resultado incerto — consulte o estado remoto antes de repetir.",
                            incerto=True,
                        ) from exc
            raise ErroMetaAds("Resposta de envio de imagem sem 'hash' utilizável.", incerto=True)

        content_type, corpo = _montar_multipart_arquivo("source", nome_seguro, mime, conteudo)
        dados = self._executar(
            "POST",
            f"{self.conta_id}/advideos",
            raw_body=corpo,
            content_type=content_type,
            mutacao=True,
            timeout=max(self.timeout, META_ADS_TIMEOUT_UPLOAD),
            contexto="Envio de vídeo Meta Ads",
        )
        return _extrair_id_criacao(dados, "advideo.id")

    def criar_criativo(
        self,
        spec: Mapping[str, Any],
        variante: Mapping[str, Any],
        midia_id: str,
        capa_hash: str | None = None,
    ) -> str:
        """Cria `AdCreative` com `object_story_spec` (`link_data` ou `video_data` com capa obrigatória)."""
        spec_norm = _validar_spec_completo(spec, exigir_periodo_e_orcamento=False)
        var_norm = _validar_variante(variante, spec_norm["cfg_objetivo"])
        link_destino = spec_norm["loja_url"] if spec_norm["cfg_objetivo"]["exige_app"] else spec_norm["url_destino"]
        assert link_destino is not None

        object_story_spec: dict[str, Any] = {
            "page_id": spec_norm["pagina_id"],
        }
        if spec_norm["instagram_id"]:
            object_story_spec["instagram_user_id"] = spec_norm["instagram_id"]

        cta_obj = {
            "type": var_norm["cta"],
            "value": {"link": link_destino},
        }

        if var_norm["tipo"] == "imagem":
            img_hash = _validar_image_hash(midia_id, "midia_id")
            link_data: dict[str, Any] = {
                "link": link_destino,
                "message": var_norm["mensagem"],
                "image_hash": img_hash,
                "call_to_action": cta_obj,
            }
            if var_norm["titulo"]:
                link_data["name"] = var_norm["titulo"]
            if var_norm["descricao"]:
                link_data["description"] = var_norm["descricao"]
            object_story_spec["link_data"] = link_data
        else:
            video_id = _validar_id_numerico(midia_id, "midia_id")
            if not capa_hash:
                raise ErroMetaAds(
                    "Criativo de vídeo exige 'capa_hash' obtido previamente via enviar_midia(path, 'imagem')."
                )
            thumb_hash = _validar_image_hash(capa_hash, "capa_hash")
            video_data: dict[str, Any] = {
                "video_id": video_id,
                "image_hash": thumb_hash,
                "message": var_norm["mensagem"],
                "call_to_action": cta_obj,
            }
            if var_norm["titulo"]:
                video_data["title"] = var_norm["titulo"]
            if var_norm["descricao"]:
                video_data["link_description"] = var_norm["descricao"]
            object_story_spec["video_data"] = video_data

        payload = {
            "name": var_norm["nome"],
            "object_story_spec": object_story_spec,
        }
        dados = self._executar(
            "POST",
            f"{self.conta_id}/adcreatives",
            json_body=payload,
            mutacao=True,
            contexto="Criação de criativo Meta Ads",
        )
        return _extrair_id_criacao(dados, "adcreative.id")

    def criar_anuncio(
        self,
        spec: Mapping[str, Any],
        variante: Mapping[str, Any],
        conjunto_id: str,
        criativo_id: str,
    ) -> str:
        """Cria anúncio `PAUSED` vinculado ao conjunto único e ao criativo, sem orçamento próprio."""
        spec_norm = _validar_spec_completo(spec, exigir_periodo_e_orcamento=False)
        var_norm = _validar_variante(variante, spec_norm["cfg_objetivo"])
        conj_id = _validar_id_numerico(conjunto_id, "conjunto_id")
        cria_id = _validar_id_numerico(criativo_id, "criativo_id")

        # Confirma propriedade do conjunto na conta configurada antes de vincular o anúncio.
        self.estado("conjunto", conj_id)

        payload = {
            "name": var_norm["nome"],
            "adset_id": conj_id,
            "creative": {"creative_id": cria_id},
            "status": "PAUSED",
        }
        dados = self._executar(
            "POST",
            f"{self.conta_id}/ads",
            json_body=payload,
            mutacao=True,
            contexto="Criação de anúncio Meta Ads",
        )
        return _extrair_id_criacao(dados, "ad.id")

    def estado(self, tipo: str, id: str) -> dict[str, Any]:
        """Lê o estado remoto oficial do objeto (`campanha`, `conjunto` ou `anuncio`) validando propriedade."""
        if not isinstance(tipo, str) or tipo not in TIPOS_OBJETO:
            raise ErroMetaAds("Tipo de objeto inválido; use 'campanha', 'conjunto' ou 'anuncio'.")
        obj_id = _validar_id_numerico(id, "id")
        dados = self._executar(
            "GET",
            obj_id,
            params=[("fields", _CAMPOS_ESTADO[tipo])],
            mutacao=False,
            contexto=f"Consulta de estado ({tipo}) Meta Ads",
        )
        id_ret = str(dados.get("id") or "").strip()
        if id_ret != obj_id:
            raise ErroMetaAds(f"Resposta da Meta divergiu do ID solicitado ({tipo}).")
        if not _mesma_conta(dados.get("account_id"), self.conta_id_numerico):
            raise ErroMetaAds(
                f"Objeto ({tipo}) não pertence à conta configurada {self.conta_id}."
            )

        out: dict[str, Any] = {
            "id": obj_id,
            "account_id": str(dados["account_id"]).strip(),
            "status": dados.get("status"),
            "effective_status": dados.get("effective_status"),
        }
        if dados.get("name") is not None:
            out["name"] = dados.get("name")
        if dados.get("configured_status") is not None:
            out["configured_status"] = dados.get("configured_status")

        if tipo == "campanha":
            if dados.get("objective") is not None:
                out["objective"] = dados.get("objective")
            if dados.get("special_ad_categories") is not None:
                out["special_ad_categories"] = dados.get("special_ad_categories")
            if "daily_budget" in dados:
                out["daily_budget"] = dados.get("daily_budget")
            if "lifetime_budget" in dados:
                out["lifetime_budget"] = dados.get("lifetime_budget")
            if "is_adset_budget_sharing_enabled" in dados:
                out["is_adset_budget_sharing_enabled"] = dados.get("is_adset_budget_sharing_enabled")
        elif tipo == "conjunto":
            out["campaign_id"] = str(dados["campaign_id"]).strip() if dados.get("campaign_id") is not None else None
            out["lifetime_budget"] = dados.get("lifetime_budget")
            out["daily_budget"] = dados.get("daily_budget")
            out["start_time"] = dados.get("start_time")
            out["end_time"] = dados.get("end_time")
            out["targeting"] = dados.get("targeting")
            for extra in ("optimization_goal", "billing_event", "destination_type", "promoted_object", "targeting_optimization_types"):
                if extra in dados and dados.get(extra) is not None:
                    out[extra] = dados.get(extra)
        else:
            out["campaign_id"] = str(dados["campaign_id"]).strip() if dados.get("campaign_id") is not None else None
            out["adset_id"] = str(dados["adset_id"]).strip() if dados.get("adset_id") is not None else None
            out["creative"] = dados.get("creative")

        return out

    def criativo(self, id: str) -> dict[str, Any]:
        """Lê o conteúdo de um criativo da conta."""
        cr_id = _validar_id_numerico(id, "id")
        dados = self._executar(
            "GET", cr_id, params=[("fields", _CAMPOS_CRIATIVO)], mutacao=False, contexto="Consulta de criativo Meta Ads",
        )
        if str(dados.get("id") or "").strip() != cr_id:
            raise ErroMetaAds("Resposta da Meta divergiu do ID solicitado (criativo).")
        if not _mesma_conta(dados.get("account_id"), self.conta_id_numerico):
            raise ErroMetaAds(f"Criativo não pertence à conta configurada {self.conta_id}.")
        return {k: v for k, v in dados.items() if k != "account_id"}

    def _validar_campanha_sem_orcamento_proprio(
        self,
        campanha: Mapping[str, Any],
        *,
        operacao: str,
    ) -> None:
        """Bloqueia campanha com CBO (orçamento próprio) ou compartilhamento de orçamento entre conjuntos."""
        _validar_orcamento_ausente_ou_zero(
            campanha.get("daily_budget"),
            rotulo=f"{operacao} bloqueada: campanha.daily_budget",
        )
        _validar_orcamento_ausente_ou_zero(
            campanha.get("lifetime_budget"),
            rotulo=f"{operacao} bloqueada: campanha.lifetime_budget",
        )
        sharing = campanha.get("is_adset_budget_sharing_enabled")
        if sharing is not None and sharing is not False:
            raise ErroMetaAds(
                f"{operacao} bloqueada: campanha possui is_adset_budget_sharing_enabled={sharing!r}; "
                "compartilhamento de orçamento entre conjuntos não é permitido."
            )

    def _validar_orcamento_conjunto_ativo(self, conjunto: Mapping[str, Any]) -> None:
        _validar_orcamento_ausente_ou_zero(
            conjunto.get("daily_budget"),
            rotulo="Ativação bloqueada: conjunto.daily_budget",
        )
        lifetime = _parse_int_centavos_estrito(conjunto.get("lifetime_budget"))
        if lifetime is None or lifetime < ORCAMENTO_MIN_CENTAVOS or lifetime > ORCAMENTO_MAX_CENTAVOS:
            raise ErroMetaAds(
                "Ativação bloqueada: lifetime_budget do conjunto está ausente, ilegível ou fora dos limites seguros."
            )
        end_epoch = _extrair_iso_epoch_utc(conjunto.get("end_time"))
        if end_epoch is None:
            raise ErroMetaAds("Ativação bloqueada: conjunto sem end_time válido definido para o orçamento vitalício.")
        if conjunto.get("start_time") not in (None, ""):
            start_epoch = _extrair_iso_epoch_utc(conjunto.get("start_time"))
            if start_epoch is None or end_epoch <= start_epoch:
                raise ErroMetaAds(
                    "Ativação bloqueada: start_time/end_time do conjunto são inválidos ou inconsistentes."
                )

    def definir_status(
        self, tipo: str, id: str, status: str, *,
        conferir_conjunto: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Alterna status entre `ACTIVE` e `PAUSED` após verificar propriedade, pais, conta, moeda, limites e readback."""
        if not isinstance(tipo, str) or tipo not in TIPOS_OBJETO:
            raise ErroMetaAds("Tipo de objeto inválido; use 'campanha', 'conjunto' ou 'anuncio'.")
        obj_id = _validar_id_numerico(id, "id")
        if not isinstance(status, str) or status not in STATUS_MUTAVEIS:
            raise ErroMetaAds("Status inválido; use exatamente 'ACTIVE' ou 'PAUSED'.")

        atual = self.estado(tipo, obj_id)

        campanha_pai: dict[str, Any]
        conjunto_pai: dict[str, Any] | None = None
        if tipo == "campanha":
            campanha_pai = atual
        elif tipo == "conjunto":
            camp_id = _validar_id_numerico(atual.get("campaign_id"), "conjunto.campaign_id")
            campanha_pai = self.estado("campanha", camp_id)
            conjunto_pai = atual
        else:
            camp_id = _validar_id_numerico(atual.get("campaign_id"), "anuncio.campaign_id")
            conj_id = _validar_id_numerico(atual.get("adset_id"), "anuncio.adset_id")
            conjunto_pai = self.estado("conjunto", conj_id)
            if conjunto_pai.get("campaign_id") != camp_id:
                raise ErroMetaAds("Inconsistência de hierarquia: anúncio e conjunto apontam para campanhas diferentes.")
            campanha_pai = self.estado("campanha", camp_id)

        if status == "ACTIVE":
            self._exigir_conta_operavel_brl(operacao="Ativação de anúncio")
            self._validar_campanha_sem_orcamento_proprio(campanha_pai, operacao="Ativação de anúncio")
            if tipo == "campanha":
                membros_camp = self.membros(obj_id)
                conjs_camp = membros_camp.get("conjuntos") or []
                if len(conjs_camp) != 1:
                    raise ErroMetaAds(
                        f"Ativação bloqueada: campanha deve possuir exatamente 1 conjunto com lifetime_budget (encontrados: {len(conjs_camp)})."
                    )
                conj_unico = self.estado("conjunto", conjs_camp[0])
                if conj_unico.get("campaign_id") != obj_id:
                    raise ErroMetaAds("Ativação bloqueada: conjunto listado diverge da campanha-pai.")
                self._validar_orcamento_conjunto_ativo(conj_unico)
                if conferir_conjunto is not None:
                    # Última leitura nativa, depois de moeda, membros e orçamento, antes do POST.
                    conferir_conjunto(conj_unico)
            elif conjunto_pai is not None:
                self._validar_orcamento_conjunto_ativo(conjunto_pai)
            if tipo == "anuncio" and _extrair_creative_id_estrito(atual.get("creative")) is None:
                raise ErroMetaAds("Ativação bloqueada: anúncio sem criativo válido registrado na Meta.")
        else:
            self.verificar_conta()

        dados = self._executar(
            "POST",
            obj_id,
            json_body={"status": status},
            mutacao=True,
            contexto=f"Alteração de status ({tipo}) Meta Ads",
        )
        if dados.get("success") is False:
            raise ErroMetaAds(f"A Meta recusou a alteração de status para {status}.", incerto=False)
        if dados.get("success") is not True:
            raise ErroMetaAds(
                f"Alteração de status ({tipo}) retornou resposta sem confirmação explícita 'success=true'; "
                "resultado incerto — consulte estado()/membros() antes de repetir.",
                incerto=True,
            )

        def assentou(lido: Mapping[str, Any]) -> bool:
            efetivo = str(lido.get("effective_status") or "").strip().upper()
            return str(lido.get("status") or "").strip().upper() == status and not (status == "PAUSED" and efetivo == "ACTIVE")

        try:
            pos = reler_ate(lambda: self.estado(tipo, obj_id), assentou)
        except ErroMetaAds as exc:
            raise ErroMetaAds(
                f"Falha no readback pós-alteração de status ({tipo}): {exc}",
                incerto=True,
                codigo_http=exc.codigo_http,
                codigo_meta=exc.codigo_meta,
                subcodigo_meta=exc.subcodigo_meta,
                tipo_meta=exc.tipo_meta,
                fbtrace_id=exc.fbtrace_id,
            ) from None

        status_pos = str(pos.get("status") or "").strip().upper()
        if status_pos != status:
            raise ErroMetaAds(
                f"Readback pós-alteração de status ({tipo}) divergiu: esperado {status!r}, obtido {status_pos!r}; "
                "resultado incerto — consulte estado()/membros() antes de repetir.",
                incerto=True,
            )
        eff_pos = str(pos.get("effective_status") or "").strip().upper()
        if status == "PAUSED" and eff_pos == "ACTIVE":
            raise ErroMetaAds(
                f"Readback pós-alteração ({tipo}) ainda reporta effective_status='ACTIVE' após PAUSED; "
                "resultado incerto — consulte estado()/membros() antes de repetir.",
                incerto=True,
            )
        if tipo == "conjunto" and pos.get("campaign_id") != atual.get("campaign_id"):
            raise ErroMetaAds(
                "Readback pós-alteração detectou mudança inesperada de campanha-pai no conjunto; resultado incerto.",
                incerto=True,
            )
        if tipo == "anuncio" and (
            pos.get("campaign_id") != atual.get("campaign_id")
            or pos.get("adset_id") != atual.get("adset_id")
        ):
            raise ErroMetaAds(
                "Readback pós-alteração detectou mudança inesperada de hierarquia no anúncio; resultado incerto.",
                incerto=True,
            )

        return {
            "id": obj_id,
            "tipo": tipo,
            "account_id": pos["account_id"],
            "status": status_pos,
            "success": True,
        }

    def editar_conjunto(
        self,
        conjunto_id: str,
        spec: Mapping[str, Any],
        *,
        campaign_id: str | None = None,
        antes_de_gravar: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Edita orçamento vitalício, período e público do conjunto somente enquanto a campanha-pai estiver PAUSED.

        `antes_de_gravar` roda depois das leituras, colado ao POST: se levantar erro, nada é gravado."""
        conj_id = _validar_id_numerico(conjunto_id, "conjunto_id")
        if not isinstance(spec, Mapping):
            raise ErroMetaAds("Especificação de edição ('spec') deve ser um dicionário.")
        _rejeitar_status_ativo_em_criacao(spec)
        if "daily_budget" in spec and spec.get("daily_budget") is not None:
            raise ErroMetaAds("Edição não permite daily_budget; use apenas 'orcamento_centavos' vitalício com 'fim'.")

        camp_id_esperado: str | None = None
        if campaign_id is not None:
            camp_id_esperado = _validar_id_numerico(campaign_id, "campaign_id")
        if spec.get("campaign_id") is not None and str(spec.get("campaign_id")).strip() != "":
            spec_camp_id = _validar_id_numerico(spec.get("campaign_id"), "spec.campaign_id")
            if camp_id_esperado is not None and spec_camp_id != camp_id_esperado:
                raise ErroMetaAds("campaign_id informado diverge de spec['campaign_id'].")
            camp_id_esperado = spec_camp_id

        orcamento = _validar_orcamento_centavos(spec.get("orcamento_centavos"))
        fim_iso, fim_dt = _validar_iso_com_timezone(spec.get("fim"), "fim")
        inicio_iso: str | None = None
        inicio_dt: dt.datetime | None = None
        if spec.get("inicio") is not None and str(spec.get("inicio")).strip() != "":
            inicio_iso, inicio_dt = _validar_iso_com_timezone(spec.get("inicio"), "inicio")
            if fim_dt <= inicio_dt:
                raise ErroMetaAds("Campo 'fim' deve ser estritamente posterior a 'inicio'.")

        paises = _validar_paises(spec.get("paises"))
        idade_min, idade_max = _validar_idades(spec.get("idade_min"), spec.get("idade_max"))

        cfg_obj_esperado: dict[str, Any] | None = None
        objetivo_esperado: str | None = None
        if spec.get("objetivo") is not None and str(spec.get("objetivo")).strip() != "":
            objetivo_esperado, cfg_obj_esperado = _validar_objetivo(spec.get("objetivo"))
        publico_detalhado = _validar_publico_detalhado(spec.get("publico_detalhado"), objetivo=objetivo_esperado)
        publico_listas = _validar_publico_listas(
            spec.get("publico_listas"), objetivo=objetivo_esperado, publico_detalhado=publico_detalhado
        )
        if (publico_detalhado or publico_listas) and cfg_obj_esperado is None:
            raise ErroMetaAds("Informe o objetivo aprovado para aplicar um público detalhado.")

        self._exigir_conta_operavel_brl(operacao="Edição de conjunto")

        def _validar_conjunto_e_pai() -> tuple[dict[str, Any], dict[str, Any], str]:
            conj_cur = self.estado("conjunto", conj_id)
            cid_cur = _validar_id_numerico(conj_cur.get("campaign_id"), "conjunto.campaign_id")
            if camp_id_esperado is not None and cid_cur != camp_id_esperado:
                raise ErroMetaAds(
                    "Edição de conjunto bloqueada: conjunto remoto não pertence à campanha-pai esperada (troca de pai detectada)."
                )
            _validar_orcamento_ausente_ou_zero(
                conj_cur.get("daily_budget"),
                rotulo="Edição de conjunto bloqueada: conjunto.daily_budget",
            )
            camp_cur = self.estado("campanha", cid_cur)
            self._validar_campanha_sem_orcamento_proprio(camp_cur, operacao="Edição de conjunto")
            if str(camp_cur.get("status") or "").strip().upper() != "PAUSED":
                raise ErroMetaAds(
                    "Edição de conjunto bloqueada: a campanha-pai precisa estar PAUSED."
                )
            if str(camp_cur.get("effective_status") or "").strip().upper() not in ("PAUSED", ""):
                raise ErroMetaAds(
                    f"Edição de conjunto bloqueada: status efetivo da campanha-pai é {camp_cur.get('effective_status')!r}."
                )
            if str(conj_cur.get("effective_status") or "").strip().upper() == "ACTIVE":
                raise ErroMetaAds("Edição de conjunto bloqueada: conjunto está efetivamente ativo.")
            if cfg_obj_esperado is not None:
                if str(camp_cur.get("objective") or "").strip().upper() != cfg_obj_esperado["objective"]:
                    raise ErroMetaAds(
                        "Edição de conjunto bloqueada: objetivo da campanha-pai diverge do aprovado."
                    )
                if str(conj_cur.get("destination_type") or "").strip().upper() != cfg_obj_esperado["destination_type"]:
                    raise ErroMetaAds(
                        "Edição de conjunto bloqueada: destination_type do conjunto diverge do aprovado."
                    )
                if str(conj_cur.get("optimization_goal") or "").strip().upper() != cfg_obj_esperado["optimization_goal"]:
                    raise ErroMetaAds(
                        "Edição de conjunto bloqueada: optimization_goal do conjunto diverge do aprovado."
                    )
                if str(conj_cur.get("billing_event") or "").strip().upper() != cfg_obj_esperado["billing_event"]:
                    raise ErroMetaAds(
                        "Edição de conjunto bloqueada: billing_event do conjunto diverge do aprovado."
                    )
            return conj_cur, camp_cur, cid_cur

        conjunto, _, camp_id = _validar_conjunto_e_pai()
        if camp_id_esperado is None:
            camp_id_esperado = camp_id

        if inicio_iso is None and conjunto.get("start_time"):
            try:
                _, inicio_existente_dt = _validar_iso_com_timezone(str(conjunto["start_time"]), "conjunto.start_time")
            except ErroMetaAds:
                inicio_existente_dt = None
            if inicio_existente_dt is not None and fim_dt <= inicio_existente_dt:
                raise ErroMetaAds("Campo 'fim' deve ser posterior ao 'start_time' já registrado no conjunto.")

        user_os_loja: str | None = None
        if spec.get("loja_url"):
            _, user_os_loja = _validar_loja_url(spec.get("loja_url"))
        else:
            tgt_atual = conjunto.get("targeting")
            if isinstance(tgt_atual, dict) and isinstance(tgt_atual.get("user_os"), list) and tgt_atual["user_os"]:
                primeiro_os = str(tgt_atual["user_os"][0]).strip()
                if primeiro_os in ("iOS", "Android"):
                    user_os_loja = primeiro_os

        somente_facebook = (not bool(spec["instagram_id"]) if "instagram_id" in spec
                            else (conjunto.get("targeting") or {}).get("publisher_platforms") == ["facebook"])
        targeting = self._montar_targeting(
            paises=paises,
            idade_min=idade_min,
            idade_max=idade_max,
            user_os_loja=user_os_loja,
            somente_facebook=somente_facebook,
            publico_detalhado=publico_detalhado,
            publico_listas=publico_listas,
        )

        payload: dict[str, Any] = {
            "lifetime_budget": orcamento,
            "end_time": fim_iso,
            "targeting": targeting,
        }
        if inicio_iso is not None:
            payload["start_time"] = inicio_iso

        # Revalida o conjunto e a campanha-pai imediatamente antes do POST para bloquear troca de pai na mesma conta.
        _, _, camp_id_pre = _validar_conjunto_e_pai()
        if camp_id_pre != camp_id:
            raise ErroMetaAds(
                "Edição de conjunto bloqueada imediatamente antes do POST: troca de campanha-pai detectada."
            )

        if antes_de_gravar is not None:
            antes_de_gravar()
        dados = self._executar(
            "POST",
            conj_id,
            json_body=payload,
            mutacao=True,
            contexto="Edição de conjunto Meta Ads",
        )
        if dados.get("success") is False:
            raise ErroMetaAds("A Meta recusou a edição do conjunto de anúncios.", incerto=False)
        if dados.get("success") is not True:
            raise ErroMetaAds(
                "Edição de conjunto retornou resposta sem confirmação explícita 'success=true'; "
                "resultado incerto — consulte estado()/membros() antes de repetir.",
                incerto=True,
            )

        fim_esp_epoch = int(fim_dt.astimezone(dt.timezone.utc).timestamp())

        def divergencias_publico(lido: Mapping[str, Any]) -> list[str]:
            return _validar_targeting_readback(
                lido.get("targeting"),
                paises_esperados=paises,
                idade_min=idade_min,
                idade_max=idade_max,
                user_os_esperado=user_os_loja,
                somente_facebook=somente_facebook,
                publico_detalhado=publico_detalhado,
                publico_listas=publico_listas,
            )

        def assentou(lido: Mapping[str, Any]) -> bool:
            return (
                _parse_int_centavos_estrito(lido.get("lifetime_budget")) == orcamento
                and _extrair_iso_epoch_utc(lido.get("end_time")) == fim_esp_epoch
                and not divergencias_publico(lido)
            )

        try:
            conjunto_pos = reler_ate(lambda: self.estado("conjunto", conj_id), assentou)
        except ErroMetaAds as exc:
            raise ErroMetaAds(
                f"Falha no readback pós-edição do conjunto: {exc}",
                incerto=True,
                codigo_http=exc.codigo_http,
                codigo_meta=exc.codigo_meta,
                subcodigo_meta=exc.subcodigo_meta,
                tipo_meta=exc.tipo_meta,
                fbtrace_id=exc.fbtrace_id,
            ) from None

        if conjunto_pos.get("campaign_id") != camp_id:
            raise ErroMetaAds(
                "Readback pós-edição detectou mudança de campanha-pai no conjunto; resultado incerto.",
                incerto=True,
            )
        if _parse_int_centavos_estrito(conjunto_pos.get("lifetime_budget")) != orcamento:
            raise ErroMetaAds(
                "Readback pós-edição divergiu no lifetime_budget em centavos; resultado incerto.",
                incerto=True,
            )
        try:
            _validar_orcamento_ausente_ou_zero(
                conjunto_pos.get("daily_budget"),
                rotulo="Readback pós-edição: conjunto.daily_budget",
            )
        except ErroMetaAds as exc:
            raise ErroMetaAds(str(exc), incerto=True) from None

        if _extrair_iso_epoch_utc(conjunto_pos.get("end_time")) != fim_esp_epoch:
            raise ErroMetaAds(
                "Readback pós-edição divergiu em end_time; resultado incerto.",
                incerto=True,
            )
        if inicio_iso is not None and inicio_dt is not None:
            ini_esp_epoch = int(inicio_dt.astimezone(dt.timezone.utc).timestamp())
            if _extrair_iso_epoch_utc(conjunto_pos.get("start_time")) != ini_esp_epoch:
                raise ErroMetaAds(
                    "Readback pós-edição divergiu em start_time; resultado incerto.",
                    incerto=True,
                )
        divs_tgt = divergencias_publico(conjunto_pos)
        if divs_tgt:
            raise ErroMetaAds(
                "Readback pós-edição divergiu no targeting: " + "; ".join(divs_tgt),
                incerto=True,
            )

        return {
            "id": conj_id,
            "campaign_id": camp_id,
            "account_id": conjunto_pos["account_id"],
            "success": True,
            "campos_atualizados": sorted(payload.keys()),
        }

    def membros(self, campanha_id: str) -> dict[str, list[str]]:
        """Lista todos os conjuntos e anúncios da campanha via paginação por cursor para auditoria de gasto."""
        camp_id = _validar_id_numerico(campanha_id, "campanha_id")
        self.estado("campanha", camp_id)

        conjuntos_raw = self._paginar_cursor(
            f"{camp_id}/adsets",
            [("fields", "id,account_id,campaign_id"), ("limit", "100")],
            contexto="Listagem de conjuntos da campanha Meta Ads",
        )
        anuncios_raw = self._paginar_cursor(
            f"{camp_id}/ads",
            [("fields", "id,account_id,campaign_id,adset_id"), ("limit", "100")],
            contexto="Listagem de anúncios da campanha Meta Ads",
        )

        conjuntos: list[str] = []
        vistos_conj: set[str] = set()
        for item in conjuntos_raw:
            cid = _validar_id_numerico(item.get("id"), "adset.id")
            if not _mesma_conta(item.get("account_id"), self.conta_id_numerico):
                raise ErroMetaAds("Conjunto retornado pertence a outra conta de anúncios ou sem account_id.")
            if str(item.get("campaign_id") or "").strip() != camp_id:
                raise ErroMetaAds("Conjunto retornado diverge da campanha consultada.")
            if cid not in vistos_conj:
                vistos_conj.add(cid)
                conjuntos.append(cid)

        anuncios: list[str] = []
        vistos_anun: set[str] = set()
        for item in anuncios_raw:
            aid = _validar_id_numerico(item.get("id"), "ad.id")
            if not _mesma_conta(item.get("account_id"), self.conta_id_numerico):
                raise ErroMetaAds("Anúncio retornado pertence a outra conta de anúncios ou sem account_id.")
            if str(item.get("campaign_id") or "").strip() != camp_id:
                raise ErroMetaAds("Anúncio retornado diverge da campanha consultada.")
            if aid not in vistos_anun:
                vistos_anun.add(aid)
                anuncios.append(aid)

        return {"conjuntos": conjuntos, "anuncios": anuncios}

    def insights(self, campanha_id: str, inicio: str, fim: str) -> list[dict[str, Any]]:
        """Consulta métricas por anúncio (`level=ad`) no período `[inicio, fim]` com paginação por cursor."""
        camp_id = _validar_id_numerico(campanha_id, "campanha_id")
        inicio_str, d_ini = _validar_data_iso(inicio, "inicio")
        fim_str, d_fim = _validar_data_iso(fim, "fim")
        dias = (d_fim - d_ini).days
        if dias < 0 or dias > DURACAO_MAX_INSIGHTS_DIAS:
            raise ErroMetaAds(
                f"Período de insights inválido: 'fim' deve ser >= 'inicio' com intervalo máximo de {DURACAO_MAX_INSIGHTS_DIAS} dias."
            )

        self.estado("campanha", camp_id)
        time_range = json.dumps({"since": inicio_str, "until": fim_str}, separators=(",", ":"))
        brutos = self._paginar_cursor(
            f"{camp_id}/insights",
            [
                ("level", "ad"),
                ("time_range", time_range),
                ("fields", _CAMPOS_INSIGHTS),
                ("limit", "100"),
            ],
            contexto="Consulta de insights por anúncio Meta Ads",
        )

        linhas: list[dict[str, Any]] = []
        for item in brutos:
            ad_id = _validar_id_numerico(item.get("ad_id"), "insights.ad_id")
            if item.get("campaign_id") is not None and str(item["campaign_id"]).strip() != camp_id:
                raise ErroMetaAds("Linha de insights diverge da campanha consultada.")
            cliques = _extrair_int_opcional(item.get("clicks")) or 0
            cliques_link = _extrair_int_opcional(item.get("inline_link_clicks"))
            linhas.append(
                {
                    "campaign_id": camp_id,
                    "campaign_name": str(item.get("campaign_name") or ""),
                    "adset_id": str(item.get("adset_id") or ""),
                    "adset_name": str(item.get("adset_name") or ""),
                    "ad_id": ad_id,
                    "ad_name": str(item.get("ad_name") or ""),
                    "date_start": str(item.get("date_start") or inicio_str),
                    "date_stop": str(item.get("date_stop") or fim_str),
                    "spend": round(_extrair_float_opcional(item.get("spend")) or 0.0, 2),
                    "impressions": _extrair_int_opcional(item.get("impressions")) or 0,
                    "reach": _extrair_int_opcional(item.get("reach")) or 0,
                    "clicks": cliques,
                    "inline_link_clicks": cliques_link if cliques_link is not None else cliques,
                    "ctr": _extrair_float_opcional(item.get("ctr")),
                    "cpc": _extrair_float_opcional(item.get("cpc")),
                    "cpm": _extrair_float_opcional(item.get("cpm")),
                    "frequency": _extrair_float_opcional(item.get("frequency")),
                    "actions": item.get("actions") if isinstance(item.get("actions"), list) else [],
                    "action_values": item.get("action_values") if isinstance(item.get("action_values"), list) else [],
                }
            )
        return linhas
