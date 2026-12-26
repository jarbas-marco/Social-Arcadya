"""Adaptador operacional da TikTok for Business Marketing API (v1.3).

Responsável pela gestão segura de campanhas de tráfego (`TRAFFIC`) com 1 grupo de
anúncios (`WEBSITE`, `BUDGET_MODE_TOTAL`, `SCHEDULE_START_END`) e 1 anúncio de vídeo
com identidade autorizada (`SINGLE_VIDEO`) exclusivamente em contas ativas em `BRL`.

Garantias operacionais e de segurança:
- Tráfego restrito ao domínio oficial `https://business-api.tiktok.com/open_api/v1.3/...`,
  com timeout explícito e bloqueio estrito de redirecionamentos HTTP (`allow_redirects=False`
  e rejeição explícita de respostas `3xx`).
- Token enviado exclusivamente no cabeçalho `Access-Token`, jamais em query string,
  corpo JSON, `__repr__`, logs ou mensagens de erro.
- Nenhum segredo ou texto cru da resposta da API é exposto em retornos ou exceções:
  erros HTTP e erros lógicos HTTP 200 (`code != 0`) são traduzidos para códigos e
  mensagens internas fechadas, preservando apenas metadados numéricos e `request_id`
  validado.
- Como a TikTok Marketing API v1.3 não oferece `validate_only` nos endpoints `POST`
  de criação, `validar(spec)` realiza apenas validação local completa e consultas
  `GET` somente leitura (conta, identidade autorizada e vídeo), informando esse limite
  granularmente — jamais dispara `POST` criador para validar.
- Todos os objetos nascem pausados (`operation_status="DISABLE"`), com orçamento total
  nativo (`BUDGET_MODE_TOTAL`) em campanha e grupo, `budget_optimize_on=False` e
  janelas explícitas em UTC (`SCHEDULE_START_END`).
- Falhas parciais na publicação ou ativação acionam contenção `DISABLE` apenas nos IDs
  criados/alterados nesta execução e retornam `ok=False`, `parcial=True` e
  `repeticao_automatica_permitida=False` para impedir veiculação acidental ou
  duplicação cega.
- Nenhuma ativação ocorre sem releitura completa de conta BRL ativa, orçamento total
  nativo, datas UTC exatas, conteúdo, vídeo/identidade autorizados e hierarquia exata
  (sem grupos ou anúncios extras na campanha).
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import ipaddress
import json
import re
from typing import Any, Callable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from app.conectores import HttpRespConector

TIKTOK_API_VERSION = "v1.3"
TIKTOK_API_HOST = "business-api.tiktok.com"
TIKTOK_API_BASE_URL = f"https://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}"

TIKTOK_TIMEOUT_PADRAO = 20.0
TIKTOK_TIMEOUT_MAX = 120.0
TIKTOK_MAX_RESPOSTA_BYTES = 10 * 1024 * 1024
TIKTOK_MAX_PAGINAS = 50
TIKTOK_MAX_JANELAS_METRICAS = 15
TIKTOK_MAX_DIAS_JANELA_RELATORIO = 30

ORCAMENTO_MIN_CENTAVOS = 500          # R$ 5,00 (piso local; TikTok pode impor piso cambial maior em BRL)
ORCAMENTO_MAX_CENTAVOS = 50_000_000   # R$ 500.000,00 (teto operacional seguro)
DURACAO_MAX_CAMPANHA_DIAS = 366

MOEDA_EXIGIDA = "BRL"
CONTA_STATUS_ATIVA = "STATUS_ENABLE"

OBJETIVO_TRAFEGO = "TRAFFIC"
PROMOTION_TYPE_WEBSITE = "WEBSITE"
BUDGET_MODE_TOTAL = "BUDGET_MODE_TOTAL"
SCHEDULE_TYPE_START_END = "SCHEDULE_START_END"
PLACEMENT_TYPE_NORMAL = "PLACEMENT_TYPE_NORMAL"
PLACEMENTS_PERMITIDOS = ("PLACEMENT_TIKTOK",)
OPTIMIZATION_GOAL_CLICK = "CLICK"
BILLING_EVENTS_PERMITIDOS = ("CPC", "OCPM")
BILLING_EVENT_PADRAO = "CPC"
BID_TYPE_NO_BID = "BID_TYPE_NO_BID"
PACING_SMOOTH = "PACING_MODE_SMOOTH"
AD_FORMAT_SINGLE_VIDEO = "SINGLE_VIDEO"
STATUS_PAUSADO = "DISABLE"
STATUS_ATIVO = "ENABLE"
LOCATION_BRASIL = "3469034"

IDENTITY_TYPES_AUTORIZADOS = ("TT_USER", "BC_AUTH_TT", "AUTH_CODE")
AGE_GROUPS_VALIDOS = (
    "AGE_18_24",
    "AGE_25_34",
    "AGE_35_44",
    "AGE_45_54",
    "AGE_55_100",
)
GENDERS_VALIDOS = ("GENDER_UNLIMITED", "GENDER_MALE", "GENDER_FEMALE")
CTAS_VALIDOS = (
    "LEARN_MORE",
    "SHOP_NOW",
    "SIGN_UP",
    "SUBSCRIBE",
    "DOWNLOAD_NOW",
    "CONTACT_US",
    "APPLY_NOW",
    "BOOK_NOW",
    "GET_QUOTE",
    "ORDER_NOW",
    "WATCH_NOW",
    "VIEW_NOW",
)

_ENDPOINTS_PERMITIDOS = frozenset(
    {
        "advertiser/info/",
        "identity/get/",
        "file/video/ad/info/",
        "campaign/create/",
        "campaign/get/",
        "campaign/status/update/",
        "adgroup/create/",
        "adgroup/get/",
        "adgroup/status/update/",
        "ad/create/",
        "ad/get/",
        "ad/status/update/",
        "report/integrated/get/",
    }
)

_CHAVES_SPEC_PERMITIDAS = frozenset(
    {"marca", "nome", "url", "inicio", "fim", "teto_centavos", "detalhes"}
)
_CHAVES_DETALHES_PERMITIDAS = frozenset(
    {
        "video_id",
        "identity_id",
        "identity_type",
        "identity_authorized_bc_id",
        "texto_anuncio",
        "cta",
        "cover_image_id",
        "location_ids",
        "age_groups",
        "gender",
        "billing_event",
        "adgroup_nome",
        "anuncio_nome",
    }
)
_CHAVES_QUERY_PROIBIDAS = frozenset({"access_token", "token", "secret", "app_secret", "client_secret"})

_CONTA_ID_RE = re.compile(r"^[0-9]{5,32}$")
_OBJETO_ID_RE = re.compile(r"^[0-9]{1,32}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{6,128}$")
_IDENTITY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_LOCATION_ID_RE = re.compile(r"^[0-9]{1,16}$")
_DECIMAL_BRL_RE = re.compile(r"^[0-9]+(?:\.[0-9]{1,2})?$")
_SCHEDULE_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}$")
_DATA_ISO_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

_MENSAGENS_CODIGO_TIKTOK: dict[int, tuple[str, str]] = {
    40001: ("parametro_invalido", "Parâmetro inválido recusado pela TikTok Marketing API."),
    40002: ("parametro_invalido", "Parâmetro obrigatório ausente ou fora das regras da TikTok Marketing API."),
    40004: ("estado_invalido", "Operação não permitida no estado atual do objeto na TikTok Marketing API."),
    40007: ("permissao_negada", "Acesso negado pela TikTok Marketing API para esta conta ou recurso."),
    40100: ("autenticacao_invalida", "Token de acesso inválido ou ausente na TikTok Marketing API."),
    40101: ("token_expirado", "Token de acesso expirado na TikTok Marketing API."),
    40102: ("token_revogado", "Token de acesso revogado na TikTok Marketing API."),
    40105: ("escopo_insuficiente", "Token de acesso sem escopo suficiente na TikTok Marketing API."),
    40106: ("rate_limit", "Limite de requisições atingido na TikTok Marketing API."),
    40300: ("permissao_negada", "Permissão insuficiente na TikTok Marketing API."),
    40400: ("nao_encontrado", "Recurso não encontrado na TikTok Marketing API."),
}

_STATUS_INDISPONIVEIS = frozenset(
    {"UNAVAILABLE", "INVALID", "DISABLED", "DELETED", "REJECTED", "FAILED", "AUDIT_FAILED", "STATUS_DELETE"}
)

TikTokTransportFn = Callable[
    [str, str, dict[str, str], bytes | None, float],
    HttpRespConector | tuple[int, bytes] | tuple[int, bytes, dict[str, str]],
]


class ErroTikTokAds(RuntimeError):
    """Erro interno seguro do adaptador TikTok Marketing API.

    Nunca carrega texto cru de respostas externas nem valores de credenciais.
    """

    def __init__(
        self,
        mensagem: str,
        *,
        codigo_erro: str = "erro_tiktok_ads",
        incerto: bool = False,
        codigo_http: int | None = None,
        codigo_tiktok: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(mensagem)
        self.codigo_erro = codigo_erro
        self.incerto = bool(incerto)
        self.codigo_http = codigo_http
        self.codigo_tiktok = codigo_tiktok
        self.request_id = request_id


def _validar_request_id(valor: Any) -> str | None:
    if not isinstance(valor, str):
        return None
    limpo = valor.strip()
    if limpo and limpo.isascii() and _REQUEST_ID_RE.fullmatch(limpo):
        return limpo
    return None


def _sanitizar_rotulo_curto(valor: Any, *, maximo: int = 120) -> str:
    if not isinstance(valor, str):
        return ""
    limpo = re.sub(r"[\x00-\x1f\x7f]+", " ", valor)
    limpo = re.sub(r"\s+", " ", limpo).strip()
    return limpo[:maximo]


def _validar_conta_id(conta_id: Any) -> str:
    if not isinstance(conta_id, str):
        raise ErroTikTokAds(
            "ID da conta TikTok Ads deve ser texto numérico.",
            codigo_erro="conta_id_invalido",
        )
    limpo = conta_id.strip()
    if not limpo.isascii() or not _CONTA_ID_RE.fullmatch(limpo):
        raise ErroTikTokAds(
            "ID da conta TikTok Ads inválido; use 5 a 32 dígitos ASCII.",
            codigo_erro="conta_id_invalido",
        )
    return limpo


def _validar_id_numerico(valor: Any, nome_campo: str) -> str:
    if not isinstance(valor, str):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' deve ser um ID numérico em texto.",
            codigo_erro="id_invalido",
        )
    limpo = valor.strip()
    if not limpo.isascii() or not _OBJETO_ID_RE.fullmatch(limpo):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' contém ID numérico inválido.",
            codigo_erro="id_invalido",
        )
    return limpo


def _validar_credencial(credencial: Any, conta_id: str) -> tuple[str, str | None]:
    if not isinstance(credencial, Mapping):
        raise ErroTikTokAds(
            "Credencial TikTok Ads deve ser um dicionário válido.",
            codigo_erro="credencial_invalida",
        )
    raw_token = credencial.get("access_token")
    if not isinstance(raw_token, str):
        raise ErroTikTokAds(
            "Credencial TikTok Ads exige 'access_token' em texto.",
            codigo_erro="credencial_invalida",
        )
    token = raw_token.strip()
    if (
        len(token) < 8
        or len(token) > 2048
        or not token.isascii()
        or any(ch.isspace() or ord(ch) < 33 or ord(ch) == 127 for ch in token)
    ):
        raise ErroTikTokAds(
            "Token de acesso TikTok Ads inválido.",
            codigo_erro="credencial_invalida",
        )

    adv_cred = credencial.get("advertiser_id")
    if adv_cred is not None and str(adv_cred).strip() != "":
        adv_norm = _validar_conta_id(str(adv_cred))
        if adv_norm != conta_id:
            raise ErroTikTokAds(
                "Advertiser ID da credencial diverge da conta configurada.",
                codigo_erro="conta_divergente",
            )

    bc_raw = credencial.get("identity_authorized_bc_id") or credencial.get("business_center_id")
    bc_id: str | None = None
    if bc_raw is not None and str(bc_raw).strip() != "":
        bc_id = _validar_id_numerico(str(bc_raw), "identity_authorized_bc_id")

    return token, bc_id


def _validar_url_https_publica(url: Any, nome_campo: str) -> str:
    if not isinstance(url, str):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige URL HTTPS pública.",
            codigo_erro="spec_invalido",
        )
    bruto = url.strip()
    if not bruto or len(bruto) > 2048 or any(ch.isspace() or ord(ch) < 32 for ch in bruto):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' contém URL inválida.",
            codigo_erro="spec_invalido",
        )
    try:
        sp = urlsplit(bruto)
    except ValueError as exc:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' contém URL malformada.",
            codigo_erro="spec_invalido",
        ) from exc
    if sp.scheme.lower() != "https" or not sp.hostname:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige esquema HTTPS e domínio público.",
            codigo_erro="spec_invalido",
        )
    if sp.username or sp.password:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' não pode conter credenciais na URL.",
            codigo_erro="spec_invalido",
        )
    if sp.port not in (None, 443):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' permite apenas porta HTTPS padrão.",
            codigo_erro="spec_invalido",
        )
    host = sp.hostname.lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' não permite domínio local ou interno.",
            codigo_erro="spec_invalido",
        )
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige domínio público, não endereço IP.",
            codigo_erro="spec_invalido",
        )
    if "." not in host:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige domínio completo válido.",
            codigo_erro="spec_invalido",
        )
    return bruto


def _validar_url_tiktok_fixa(url: str, *, endpoint_esperado: str | None = None) -> str:
    bruto = (url or "").strip()
    if not bruto or len(bruto) > 4096:
        raise ErroTikTokAds(
            "URL de destino da TikTok Marketing API inválida.",
            codigo_erro="dominio_bloqueado",
        )
    try:
        sp = urlsplit(bruto)
    except ValueError as exc:
        raise ErroTikTokAds(
            "URL de destino da TikTok Marketing API malformada.",
            codigo_erro="dominio_bloqueado",
        ) from exc
    if sp.scheme.lower() != "https":
        raise ErroTikTokAds(
            "Somente HTTPS é permitido para chamadas à TikTok Marketing API.",
            codigo_erro="dominio_bloqueado",
        )
    if (sp.hostname or "").lower() != TIKTOK_API_HOST:
        raise ErroTikTokAds(
            f"Destino bloqueado: apenas '{TIKTOK_API_HOST}' é permitido.",
            codigo_erro="dominio_bloqueado",
        )
    if sp.port not in (None, 443):
        raise ErroTikTokAds(
            "Porta não autorizada para chamadas à TikTok Marketing API.",
            codigo_erro="dominio_bloqueado",
        )
    if sp.username or sp.password or sp.fragment:
        raise ErroTikTokAds(
            "URL da TikTok Marketing API contém formato não permitido.",
            codigo_erro="dominio_bloqueado",
        )
    path = sp.path or ""
    path_lower = path.lower()
    if ".." in path or "%2e" in path_lower or "%2f" in path_lower or "\\" in path:
        raise ErroTikTokAds(
            "Caminho da TikTok Marketing API bloqueado por segurança.",
            codigo_erro="dominio_bloqueado",
        )
    prefixo = f"/open_api/{TIKTOK_API_VERSION}/"
    if not path.startswith(prefixo):
        raise ErroTikTokAds(
            "Versão ou prefixo de endpoint da TikTok Marketing API não permitido.",
            codigo_erro="dominio_bloqueado",
        )
    rel = path[len(prefixo):]
    if rel not in _ENDPOINTS_PERMITIDOS:
        raise ErroTikTokAds(
            "Endpoint da TikTok Marketing API fora da lista autorizada.",
            codigo_erro="dominio_bloqueado",
        )
    if endpoint_esperado is not None and rel != endpoint_esperado:
        raise ErroTikTokAds(
            "URL de destino diverge do endpoint esperado na TikTok Marketing API.",
            codigo_erro="dominio_bloqueado",
        )
    for chave, _ in parse_qsl(sp.query, keep_blank_values=True):
        if chave.lower() in _CHAVES_QUERY_PROIBIDAS:
            raise ErroTikTokAds(
                "Segredos nunca podem trafegar em query string da TikTok Marketing API.",
                codigo_erro="segredo_em_query",
            )
    return bruto


def _transport_padrao_tiktok(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float = TIKTOK_TIMEOUT_PADRAO,
) -> HttpRespConector:
    _validar_url_tiktok_fixa(url)
    try:
        resp = requests.request(
            method=method.upper(),
            url=url,
            headers=headers,
            data=body,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.Timeout as exc:
        raise ErroTikTokAds(
            "Tempo limite excedido na comunicação com a TikTok Marketing API.",
            codigo_erro="timeout_http",
            incerto=True,
        ) from exc
    except requests.RequestException as exc:
        raise ErroTikTokAds(
            "Falha de transporte na comunicação com a TikTok Marketing API.",
            codigo_erro="erro_rede",
            incerto=True,
        ) from exc
    try:
        conteudo = resp.content[: TIKTOK_MAX_RESPOSTA_BYTES + 1]
        if len(conteudo) > TIKTOK_MAX_RESPOSTA_BYTES:
            raise ErroTikTokAds(
                "Resposta da TikTok Marketing API excedeu o tamanho máximo seguro.",
                codigo_erro="resposta_muito_grande",
                incerto=True,
            )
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


def _parse_iso_com_timezone(valor: Any, nome_campo: str) -> tuple[str, dt.datetime, str]:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige data/hora ISO-8601 com fuso horário.",
            codigo_erro="spec_invalido",
        )
    bruto = valor.strip()
    if "T" not in bruto and " " not in bruto:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige data e hora completas com fuso horário.",
            codigo_erro="spec_invalido",
        )
    if bruto.endswith(("Z", "z")):
        bruto_iso = bruto[:-1] + "+00:00"
    else:
        bruto_iso = bruto
    try:
        parsed = dt.datetime.fromisoformat(bruto_iso)
    except ValueError as exc:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' não é uma data/hora ISO-8601 válida.",
            codigo_erro="spec_invalido",
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' exige fuso horário explícito (ex.: '-03:00' ou 'Z').",
            codigo_erro="spec_invalido",
        )
    if parsed.microsecond != 0:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' não permite frações de segundo; use precisão de segundos.",
            codigo_erro="spec_invalido",
        )
    utc_dt = parsed.astimezone(dt.timezone.utc)
    return parsed.isoformat(), utc_dt, utc_dt.strftime("%Y-%m-%d %H:%M:%S")


def _normalizar_schedule_remoto_utc(valor: Any) -> str | None:
    if not isinstance(valor, str) or not valor.strip():
        return None
    bruto = valor.strip()
    if bruto.isascii() and _SCHEDULE_UTC_RE.fullmatch(bruto):
        try:
            parsed = dt.datetime.strptime(bruto, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    if "T" in bruto:
        iso_cand = bruto[:-1] + "+00:00" if bruto.endswith(("Z", "z")) else bruto
        try:
            parsed = dt.datetime.fromisoformat(iso_cand)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.microsecond != 0:
            return None
        return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return None


def _centavos_para_brl_float(centavos: int) -> float:
    valor = (Decimal(centavos) / Decimal(100)).quantize(Decimal("0.01"))
    return float(valor)


def _parse_brl_para_centavos_estrito(valor: Any) -> int | None:
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int):
        return valor * 100 if valor >= 0 else None
    if isinstance(valor, Decimal):
        if not valor.is_finite() or valor < 0:
            return None
        texto = format(valor, "f")
    elif isinstance(valor, float):
        if valor != valor or valor in (float("inf"), float("-inf")) or valor < 0:
            return None
        texto = f"{valor:.6f}".rstrip("0").rstrip(".") or "0"
    elif isinstance(valor, str):
        texto = valor.strip()
        if not texto or not texto.isascii():
            return None
    else:
        return None
    if not _DECIMAL_BRL_RE.fullmatch(texto):
        return None
    try:
        dec = Decimal(texto)
    except InvalidOperation:
        return None
    centavos = (dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if centavos != dec * Decimal(100):
        return None
    return int(centavos)


def _parse_decimal_metrica(valor: Any) -> Decimal:
    if isinstance(valor, bool) or valor is None or valor == "":
        return Decimal("0")
    try:
        dec = Decimal(str(valor).strip())
    except InvalidOperation as exc:
        raise ErroTikTokAds(
            "Valor numérico inválido nas métricas retornadas pela TikTok Marketing API.",
            codigo_erro="resposta_invalida",
        ) from exc
    if not dec.is_finite() or dec < 0:
        raise ErroTikTokAds(
            "Valor numérico fora de faixa nas métricas retornadas pela TikTok Marketing API.",
            codigo_erro="resposta_invalida",
        )
    return dec


def _parse_int_metrica(valor: Any) -> int:
    dec = _parse_decimal_metrica(valor)
    if dec != dec.to_integral_value():
        return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return int(dec)


def _validar_texto_obrigatorio(valor: Any, nome_campo: str, *, minimo: int = 1, maximo: int = 200) -> str:
    if not isinstance(valor, str):
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' deve ser texto.",
            codigo_erro="spec_invalido",
        )
    if any(ord(ch) < 32 and ch not in ("\n", "\r", "\t") for ch in valor) or "\x7f" in valor:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' contém caracteres de controle não permitidos.",
            codigo_erro="spec_invalido",
        )
    limpo = re.sub(r"\s+", " ", valor).strip()
    if len(limpo) < minimo or len(limpo) > maximo:
        raise ErroTikTokAds(
            f"Campo '{nome_campo}' deve ter entre {minimo} e {maximo} caracteres.",
            codigo_erro="spec_invalido",
        )
    return limpo


def _traduzir_erro_tiktok(
    code: int,
    *,
    status_http: int,
    request_id: str | None,
    mutavel: bool,
) -> ErroTikTokAds:
    if code in _MENSAGENS_CODIGO_TIKTOK:
        cod_interno, msg = _MENSAGENS_CODIGO_TIKTOK[code]
        incerto = bool(mutavel and code == 40106)
        return ErroTikTokAds(
            msg,
            codigo_erro=cod_interno,
            incerto=incerto,
            codigo_http=status_http,
            codigo_tiktok=code,
            request_id=request_id,
        )
    if 50000 <= code < 60000:
        return ErroTikTokAds(
            "Erro interno transitório da TikTok Marketing API.",
            codigo_erro="erro_servidor_tiktok",
            incerto=mutavel,
            codigo_http=status_http,
            codigo_tiktok=code,
            request_id=request_id,
        )
    return ErroTikTokAds(
        f"Operação recusada pela TikTok Marketing API (código {code}).",
        codigo_erro="recusa_api_tiktok",
        incerto=False,
        codigo_http=status_http,
        codigo_tiktok=code,
        request_id=request_id,
    )


def _erro_para_dict(exc: ErroTikTokAds, **extras: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "codigo_erro": exc.codigo_erro,
        "erro": str(exc),
    }
    if exc.codigo_http is not None:
        out["codigo_http"] = exc.codigo_http
    if exc.codigo_tiktok is not None:
        out["codigo_tiktok"] = exc.codigo_tiktok
    if exc.request_id is not None:
        out["request_id"] = exc.request_id
    if exc.incerto:
        out["incerto"] = True
    out.update(extras)
    return out


class TikTokAdsOperacao:
    """Adaptador operacional da TikTok for Business Marketing API (v1.3)."""

    def __init__(
        self,
        credencial: Mapping[str, Any],
        conta_id: str,
        *,
        transport: TikTokTransportFn | None = None,
        timeout: float = TIKTOK_TIMEOUT_PADRAO,
    ) -> None:
        self._conta_id = _validar_conta_id(conta_id)
        token, bc_id_padrao = _validar_credencial(credencial, self._conta_id)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ErroTikTokAds("Timeout deve ser numérico.", codigo_erro="config_invalida")
        timeout_f = float(timeout)
        if timeout_f <= 0 or timeout_f > TIKTOK_TIMEOUT_MAX:
            raise ErroTikTokAds(
                f"Timeout deve estar entre 0 e {TIKTOK_TIMEOUT_MAX} segundos.",
                codigo_erro="config_invalida",
            )
        if transport is not None and not callable(transport):
            raise ErroTikTokAds("Transporte HTTP injetado deve ser chamável.", codigo_erro="config_invalida")

        self._access_token = token
        self._bc_id_padrao = bc_id_padrao
        self._transport: TikTokTransportFn = transport or _transport_padrao_tiktok
        self._timeout = timeout_f

    @property
    def conta_id(self) -> str:
        return self._conta_id

    def __repr__(self) -> str:
        return f"TikTokAdsOperacao(conta_id={self._conta_id!r}, api_versao={TIKTOK_API_VERSION!r})"

    # ------------------------------------------------------------------
    # Camada HTTP oficial (domínio fixo, sem redirect, sem texto cru)
    # ------------------------------------------------------------------

    def _montar_url(self, endpoint: str, params: Mapping[str, Any] | None = None) -> str:
        if endpoint not in _ENDPOINTS_PERMITIDOS:
            raise ErroTikTokAds(
                "Endpoint da TikTok Marketing API não autorizado.",
                codigo_erro="dominio_bloqueado",
            )
        url = f"{TIKTOK_API_BASE_URL}/{endpoint}"
        if params:
            pares: list[tuple[str, str]] = []
            for chave, valor in params.items():
                if valor is None:
                    continue
                if isinstance(valor, (dict, list)):
                    pares.append((chave, json.dumps(valor, ensure_ascii=False, separators=(",", ":"))))
                else:
                    pares.append((chave, str(valor)))
            if pares:
                url = f"{url}?{urlencode(pares)}"
        return _validar_url_tiktok_fixa(url, endpoint_esperado=endpoint)

    def _requisitar(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        mutavel: bool = False,
    ) -> tuple[dict[str, Any], str | None]:
        metodo = method.upper()
        if metodo not in ("GET", "POST"):
            raise ErroTikTokAds("Método HTTP não permitido.", codigo_erro="metodo_invalido")
        if metodo == "POST" and not mutavel:
            raise ErroTikTokAds("Chamadas POST devem ser marcadas como mutáveis.", codigo_erro="erro_interno")

        url = self._montar_url(endpoint, params=params if metodo == "GET" else None)
        headers: dict[str, str] = {
            "Access-Token": self._access_token,
            "Accept": "application/json",
        }
        body: bytes | None = None
        if metodo == "POST":
            headers["Content-Type"] = "application/json"
            body = json.dumps(dict(json_body or {}), ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        try:
            bruta = self._transport(metodo, url, headers, body, self._timeout)
            resp = _normalizar_resposta_transport(bruta)
        except ErroTikTokAds as exc:
            if mutavel and not exc.incerto and exc.codigo_erro in (
                "timeout_http",
                "erro_rede",
                "resposta_muito_grande",
            ):
                raise ErroTikTokAds(
                    str(exc),
                    codigo_erro=exc.codigo_erro,
                    incerto=True,
                    codigo_http=exc.codigo_http,
                    codigo_tiktok=exc.codigo_tiktok,
                    request_id=exc.request_id,
                ) from exc
            raise
        except requests.Timeout as exc:
            raise ErroTikTokAds(
                "Tempo limite excedido na comunicação com a TikTok Marketing API.",
                codigo_erro="timeout_http",
                incerto=mutavel,
            ) from exc
        except requests.RequestException as exc:
            raise ErroTikTokAds(
                "Falha de transporte na comunicação com a TikTok Marketing API.",
                codigo_erro="erro_rede",
                incerto=mutavel,
            ) from exc
        except Exception as exc:
            raise ErroTikTokAds(
                "Falha inesperada na camada de transporte com a TikTok Marketing API.",
                codigo_erro="erro_transporte",
                incerto=mutavel,
            ) from exc

        status = int(resp.status_code)
        if 300 <= status < 400:
            raise ErroTikTokAds(
                "Redirecionamento HTTP bloqueado por segurança na TikTok Marketing API.",
                codigo_erro="redirect_bloqueado",
                incerto=mutavel,
                codigo_http=status,
            )

        if len(resp.body) > TIKTOK_MAX_RESPOSTA_BYTES:
            raise ErroTikTokAds(
                "Resposta da TikTok Marketing API excedeu o tamanho máximo seguro.",
                codigo_erro="resposta_muito_grande",
                incerto=mutavel,
                codigo_http=status,
            )

        dados: Any = None
        if resp.body:
            try:
                dados = json.loads(resp.body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                dados = None

        request_id = _validar_request_id(dados.get("request_id")) if isinstance(dados, Mapping) else None

        if status != 200:
            cod_tt: int | None = None
            if isinstance(dados, Mapping):
                raw_code = dados.get("code")
                if not isinstance(raw_code, bool) and isinstance(raw_code, int):
                    cod_tt = raw_code
            incerto_http = bool(mutavel and status in (408, 429, 500, 502, 503, 504))
            raise ErroTikTokAds(
                f"TikTok Marketing API retornou erro HTTP {status}.",
                codigo_erro="erro_http",
                incerto=incerto_http,
                codigo_http=status,
                codigo_tiktok=cod_tt,
                request_id=request_id,
            )

        if not isinstance(dados, Mapping):
            raise ErroTikTokAds(
                "Resposta JSON inválida da TikTok Marketing API.",
                codigo_erro="resposta_invalida",
                incerto=mutavel,
                codigo_http=status,
            )

        raw_code = dados.get("code")
        if isinstance(raw_code, bool) or not isinstance(raw_code, int):
            raise ErroTikTokAds(
                "Resposta da TikTok Marketing API sem código numérico de status.",
                codigo_erro="resposta_invalida",
                incerto=mutavel,
                codigo_http=status,
                request_id=request_id,
            )

        if raw_code != 0:
            raise _traduzir_erro_tiktok(
                raw_code,
                status_http=status,
                request_id=request_id,
                mutavel=mutavel,
            )

        payload_data = dados.get("data")
        if not isinstance(payload_data, Mapping):
            raise ErroTikTokAds(
                "Resposta de sucesso da TikTok Marketing API sem bloco 'data' válido.",
                codigo_erro="resposta_invalida",
                incerto=mutavel,
                codigo_http=status,
                request_id=request_id,
            )

        return dict(payload_data), request_id

    # ------------------------------------------------------------------
    # Validação local estrita de spec, detalhes e recibo
    # ------------------------------------------------------------------

    def _validar_spec_local(self, spec: Any) -> tuple[dict[str, Any] | None, list[str]]:
        erros: list[str] = []
        if not isinstance(spec, Mapping):
            return None, ["Especificação de campanha deve ser um dicionário."]

        chaves_desconhecidas = sorted(set(spec.keys()) - _CHAVES_SPEC_PERMITIDAS)
        if chaves_desconhecidas:
            erros.append(
                f"Campos não suportados em spec: {', '.join(str(c) for c in chaves_desconhecidas)}."
            )

        marca = ""
        raw_marca = spec.get("marca")
        if not isinstance(raw_marca, str) or not raw_marca.strip().isascii() or not _SLUG_RE.fullmatch(raw_marca.strip()):
            erros.append("Campo 'marca' deve ser um slug ASCII válido (ex.: 'cafe-aurora').")
        else:
            marca = raw_marca.strip()

        nome = ""
        try:
            nome = _validar_texto_obrigatorio(spec.get("nome"), "nome", minimo=1, maximo=200)
        except ErroTikTokAds as exc:
            erros.append(str(exc))

        url = ""
        try:
            url = _validar_url_https_publica(spec.get("url"), "url")
        except ErroTikTokAds as exc:
            erros.append(str(exc))

        inicio_iso = ""
        inicio_dt: dt.datetime | None = None
        inicio_utc = ""
        try:
            inicio_iso, inicio_dt, inicio_utc = _parse_iso_com_timezone(spec.get("inicio"), "inicio")
        except ErroTikTokAds as exc:
            erros.append(str(exc))

        fim_iso = ""
        fim_dt: dt.datetime | None = None
        fim_utc = ""
        try:
            fim_iso, fim_dt, fim_utc = _parse_iso_com_timezone(spec.get("fim"), "fim")
        except ErroTikTokAds as exc:
            erros.append(str(exc))

        if inicio_dt is not None and fim_dt is not None:
            if fim_dt <= inicio_dt:
                erros.append("Campo 'fim' deve ser estritamente posterior a 'inicio'.")
            elif (fim_dt - inicio_dt) > dt.timedelta(days=DURACAO_MAX_CAMPANHA_DIAS):
                erros.append(
                    f"Duração da campanha excede o limite máximo de {DURACAO_MAX_CAMPANHA_DIAS} dias."
                )

        teto_centavos = 0
        raw_teto = spec.get("teto_centavos")
        if isinstance(raw_teto, bool) or not isinstance(raw_teto, int):
            erros.append("Campo 'teto_centavos' deve ser inteiro em centavos BRL.")
        elif raw_teto < ORCAMENTO_MIN_CENTAVOS or raw_teto > ORCAMENTO_MAX_CENTAVOS:
            erros.append(
                f"Campo 'teto_centavos' fora dos limites permitidos ({ORCAMENTO_MIN_CENTAVOS} a {ORCAMENTO_MAX_CENTAVOS} centavos BRL)."
            )
        else:
            teto_centavos = raw_teto

        detalhes = spec.get("detalhes")
        if not isinstance(detalhes, Mapping):
            erros.append("Campo 'detalhes' é obrigatório e deve ser um dicionário.")
            return None, erros

        chaves_det_desc = sorted(set(detalhes.keys()) - _CHAVES_DETALHES_PERMITIDAS)
        if chaves_det_desc:
            erros.append(
                f"Campos não suportados em detalhes: {', '.join(str(c) for c in chaves_det_desc)}."
            )

        video_id = ""
        raw_vid = detalhes.get("video_id")
        if not isinstance(raw_vid, str) or not raw_vid.strip().isascii() or not _VIDEO_ID_RE.fullmatch(raw_vid.strip()):
            erros.append("Campo 'detalhes.video_id' é obrigatório e deve conter um ID de vídeo válido.")
        else:
            video_id = raw_vid.strip()

        identity_id = ""
        raw_iid = detalhes.get("identity_id")
        if not isinstance(raw_iid, str) or not raw_iid.strip().isascii() or not _IDENTITY_ID_RE.fullmatch(raw_iid.strip()):
            erros.append("Campo 'detalhes.identity_id' é obrigatório e deve conter um ID de identidade válido.")
        else:
            identity_id = raw_iid.strip()

        identity_type = ""
        raw_itype = detalhes.get("identity_type")
        if not isinstance(raw_itype, str) or raw_itype.strip().upper() not in IDENTITY_TYPES_AUTORIZADOS:
            erros.append(
                f"Campo 'detalhes.identity_type' deve ser uma identidade autorizada ({', '.join(IDENTITY_TYPES_AUTORIZADOS)})."
            )
        else:
            identity_type = raw_itype.strip().upper()

        bc_id: str | None = None
        raw_bc = detalhes.get("identity_authorized_bc_id")
        if raw_bc is not None and str(raw_bc).strip() != "":
            try:
                bc_id = _validar_id_numerico(str(raw_bc), "detalhes.identity_authorized_bc_id")
            except ErroTikTokAds as exc:
                erros.append(str(exc))
        elif identity_type == "BC_AUTH_TT" and self._bc_id_padrao:
            bc_id = self._bc_id_padrao

        if identity_type == "BC_AUTH_TT":
            if not bc_id:
                erros.append(
                    "Campo 'detalhes.identity_authorized_bc_id' é obrigatório quando identity_type='BC_AUTH_TT'."
                )
            elif self._bc_id_padrao and bc_id != self._bc_id_padrao:
                erros.append(
                    "Campo 'detalhes.identity_authorized_bc_id' diverge do Business Center configurado na credencial."
                )
        elif bc_id is not None:
            erros.append(
                "Campo 'detalhes.identity_authorized_bc_id' só pode ser usado com identity_type='BC_AUTH_TT'."
            )

        texto_anuncio = ""
        try:
            texto_anuncio = _validar_texto_obrigatorio(
                detalhes.get("texto_anuncio"), "detalhes.texto_anuncio", minimo=1, maximo=100
            )
        except ErroTikTokAds as exc:
            erros.append(str(exc))

        cta = "LEARN_MORE"
        if detalhes.get("cta") is not None:
            raw_cta = detalhes.get("cta")
            if not isinstance(raw_cta, str) or raw_cta.strip().upper() not in CTAS_VALIDOS:
                erros.append(f"Campo 'detalhes.cta' inválido; permitidos: {', '.join(CTAS_VALIDOS)}.")
            else:
                cta = raw_cta.strip().upper()

        cover_image_id: str | None = None
        if detalhes.get("cover_image_id") is not None and str(detalhes.get("cover_image_id")).strip() != "":
            raw_cov = detalhes.get("cover_image_id")
            if not isinstance(raw_cov, str) or not raw_cov.strip().isascii() or not _IMAGE_ID_RE.fullmatch(raw_cov.strip()):
                erros.append("Campo 'detalhes.cover_image_id' contém ID de imagem inválido.")
            else:
                cover_image_id = raw_cov.strip()

        location_ids: list[str] = [LOCATION_BRASIL]
        if detalhes.get("location_ids") is not None:
            raw_locs = detalhes.get("location_ids")
            if not isinstance(raw_locs, (list, tuple)) or not raw_locs:
                erros.append("Campo 'detalhes.location_ids' deve ser uma lista não vazia de IDs numéricos.")
            else:
                vistos: set[str] = set()
                locs_norm: list[str] = []
                for item in raw_locs:
                    if not isinstance(item, str) or not item.strip().isascii() or not _LOCATION_ID_RE.fullmatch(item.strip()):
                        erros.append("Todos os itens de 'detalhes.location_ids' devem ser IDs numéricos em texto.")
                        locs_norm = []
                        break
                    val = item.strip()
                    if val not in vistos:
                        vistos.add(val)
                        locs_norm.append(val)
                if locs_norm:
                    location_ids = locs_norm

        age_groups: list[str] = list(AGE_GROUPS_VALIDOS)
        if detalhes.get("age_groups") is not None:
            raw_ages = detalhes.get("age_groups")
            if not isinstance(raw_ages, (list, tuple)) or not raw_ages:
                erros.append("Campo 'detalhes.age_groups' deve ser lista não vazia de faixas etárias >= 18 anos.")
            else:
                vistos_ag: set[str] = set()
                ages_norm: list[str] = []
                for item in raw_ages:
                    if not isinstance(item, str) or item.strip().upper() not in AGE_GROUPS_VALIDOS:
                        erros.append(
                            f"Faixa etária não permitida em 'detalhes.age_groups'; use apenas: {', '.join(AGE_GROUPS_VALIDOS)}."
                        )
                        ages_norm = []
                        break
                    val = item.strip().upper()
                    if val not in vistos_ag:
                        vistos_ag.add(val)
                        ages_norm.append(val)
                if ages_norm:
                    age_groups = ages_norm

        gender = "GENDER_UNLIMITED"
        if detalhes.get("gender") is not None:
            raw_gender = detalhes.get("gender")
            if not isinstance(raw_gender, str) or raw_gender.strip().upper() not in GENDERS_VALIDOS:
                erros.append(
                    f"Campo 'detalhes.gender' inválido; use: {', '.join(GENDERS_VALIDOS)}."
                )
            else:
                gender = raw_gender.strip().upper()

        billing_event = BILLING_EVENT_PADRAO
        if detalhes.get("billing_event") is not None:
            raw_be = detalhes.get("billing_event")
            if not isinstance(raw_be, str) or raw_be.strip().upper() not in BILLING_EVENTS_PERMITIDOS:
                erros.append(
                    f"Campo 'detalhes.billing_event' inválido; use: {', '.join(BILLING_EVENTS_PERMITIDOS)}."
                )
            else:
                billing_event = raw_be.strip().upper()

        adgroup_nome = f"{nome} - Grupo"[:200] if nome else ""
        if detalhes.get("adgroup_nome") is not None:
            try:
                adgroup_nome = _validar_texto_obrigatorio(
                    detalhes.get("adgroup_nome"), "detalhes.adgroup_nome", minimo=1, maximo=200
                )
            except ErroTikTokAds as exc:
                erros.append(str(exc))

        anuncio_nome = f"{nome} - Anuncio"[:200] if nome else ""
        if detalhes.get("anuncio_nome") is not None:
            try:
                anuncio_nome = _validar_texto_obrigatorio(
                    detalhes.get("anuncio_nome"), "detalhes.anuncio_nome", minimo=1, maximo=200
                )
            except ErroTikTokAds as exc:
                erros.append(str(exc))

        if erros:
            return None, erros

        return (
            {
                "marca": marca,
                "nome": nome,
                "adgroup_nome": adgroup_nome,
                "anuncio_nome": anuncio_nome,
                "url": url,
                "inicio_iso": inicio_iso,
                "fim_iso": fim_iso,
                "inicio_utc": inicio_utc,
                "fim_utc": fim_utc,
                "inicio_data_utc": inicio_utc[:10],
                "fim_data_utc": fim_utc[:10],
                "teto_centavos": teto_centavos,
                "teto_brl": _centavos_para_brl_float(teto_centavos),
                "video_id": video_id,
                "identity_id": identity_id,
                "identity_type": identity_type,
                "identity_authorized_bc_id": bc_id,
                "texto_anuncio": texto_anuncio,
                "cta": cta,
                "cover_image_id": cover_image_id,
                "location_ids": location_ids,
                "age_groups": age_groups,
                "gender": gender,
                "billing_event": billing_event,
                "placements": list(PLACEMENTS_PERMITIDOS),
            },
            [],
        )

    def _validar_recibo(self, recibo: Any) -> dict[str, str]:
        if not isinstance(recibo, Mapping):
            raise ErroTikTokAds("Recibo operacional deve ser um dicionário válido.", codigo_erro="recibo_invalido")

        conta_rec = recibo.get("conta_id") or recibo.get("advertiser_id")
        if conta_rec is not None and str(conta_rec).strip() != "":
            conta_norm = _validar_conta_id(str(conta_rec))
            if conta_norm != self._conta_id:
                raise ErroTikTokAds(
                    "Recibo pertence a outra conta TikTok Ads; operação bloqueada.",
                    codigo_erro="conta_divergente",
                )

        raw_cid = recibo.get("campanha_id") or recibo.get("campaign_id") or recibo.get("id")
        raw_gid = recibo.get("adgroup_id") or recibo.get("grupo_id")
        raw_aid = recibo.get("ad_id") or recibo.get("anuncio_id")

        if recibo.get("id") and recibo.get("campanha_id") and str(recibo["id"]).strip() != str(recibo["campanha_id"]).strip():
            raise ErroTikTokAds(
                "Recibo inconsistente: 'id' diverge de 'campanha_id'.",
                codigo_erro="recibo_invalido",
            )

        campanha_id = _validar_id_numerico(raw_cid, "recibo.campanha_id")
        adgroup_id = _validar_id_numerico(raw_gid, "recibo.adgroup_id")
        ad_id = _validar_id_numerico(raw_aid, "recibo.ad_id")
        return {
            "conta_id": self._conta_id,
            "campanha_id": campanha_id,
            "adgroup_id": adgroup_id,
            "ad_id": ad_id,
        }

    def _validar_recibo_pausa(self, recibo: Any) -> dict[str, str | None]:
        if not isinstance(recibo, Mapping):
            raise ErroTikTokAds("Recibo operacional deve ser um dicionário válido.", codigo_erro="recibo_invalido")

        conta_rec = recibo.get("conta_id") or recibo.get("advertiser_id")
        if conta_rec is not None and str(conta_rec).strip() != "":
            conta_norm = _validar_conta_id(str(conta_rec))
            if conta_norm != self._conta_id:
                raise ErroTikTokAds(
                    "Recibo pertence a outra conta TikTok Ads; operação bloqueada.",
                    codigo_erro="conta_divergente",
                )

        raw_cid = recibo.get("campanha_id") or recibo.get("campaign_id") or recibo.get("id")
        raw_gid = recibo.get("adgroup_id") if recibo.get("adgroup_id") is not None else recibo.get("grupo_id")
        raw_aid = recibo.get("ad_id") if recibo.get("ad_id") is not None else recibo.get("anuncio_id")

        if (
            recibo.get("id")
            and recibo.get("campanha_id")
            and str(recibo["id"]).strip() != str(recibo["campanha_id"]).strip()
        ):
            raise ErroTikTokAds(
                "Recibo inconsistente: 'id' diverge de 'campanha_id'.",
                codigo_erro="recibo_invalido",
            )

        campanha_id = _validar_id_numerico(raw_cid, "recibo.campanha_id")
        adgroup_id = (
            _validar_id_numerico(raw_gid, "recibo.adgroup_id")
            if raw_gid is not None and (not isinstance(raw_gid, str) or raw_gid.strip() != "")
            else None
        )
        ad_id = (
            _validar_id_numerico(raw_aid, "recibo.ad_id")
            if raw_aid is not None and (not isinstance(raw_aid, str) or raw_aid.strip() != "")
            else None
        )
        return {
            "conta_id": self._conta_id,
            "campanha_id": campanha_id,
            "adgroup_id": adgroup_id,
            "ad_id": ad_id,
        }

    # ------------------------------------------------------------------
    # Consultas GET somente leitura (conta, identidade, vídeo, objetos)
    # ------------------------------------------------------------------

    def _consultar_conta(self) -> dict[str, Any]:
        dados, request_id = self._requisitar(
            "GET",
            "advertiser/info/",
            params={
                "advertiser_ids": [self._conta_id],
                "fields": ["advertiser_id", "name", "currency", "status", "timezone"],
            },
        )
        lista = dados.get("list")
        if not isinstance(lista, list) or len(lista) != 1 or not isinstance(lista[0], Mapping):
            raise ErroTikTokAds(
                "Conta TikTok Ads não encontrada ou resposta inconsistente.",
                codigo_erro="conta_nao_encontrada",
                request_id=request_id,
            )
        item = lista[0]
        adv_ret = str(item.get("advertiser_id") or "").strip()
        if adv_ret != self._conta_id:
            raise ErroTikTokAds(
                "Advertiser ID retornado diverge da conta configurada.",
                codigo_erro="conta_divergente",
                request_id=request_id,
            )
        moeda = str(item.get("currency") or "").strip().upper()
        status = str(item.get("status") or "").strip().upper()
        nome = _sanitizar_rotulo_curto(item.get("name"), maximo=120)
        timezone_nome = _sanitizar_rotulo_curto(item.get("timezone"), maximo=64)
        return {
            "conta_id": self._conta_id,
            "nome": nome,
            "moeda": moeda,
            "status": status,
            "timezone": timezone_nome,
            "ativa": status == CONTA_STATUS_ATIVA,
            "brl": moeda == MOEDA_EXIGIDA,
            "request_id": request_id,
        }

    def _verificar_identidade_autorizada(self, spec_norm: Mapping[str, Any]) -> dict[str, Any]:
        alvo_id = spec_norm["identity_id"]
        alvo_type = spec_norm["identity_type"]
        alvo_bc = spec_norm["identity_authorized_bc_id"]

        for pagina in range(1, TIKTOK_MAX_PAGINAS + 1):
            params: dict[str, Any] = {
                "advertiser_id": self._conta_id,
                "identity_type": alvo_type,
                "page": pagina,
                "page_size": 100,
            }
            dados, request_id = self._requisitar("GET", "identity/get/", params=params)
            itens = dados.get("identity_list")
            if not isinstance(itens, list):
                raise ErroTikTokAds(
                    "Lista de identidades autorizadas inválida na resposta da TikTok Marketing API.",
                    codigo_erro="resposta_invalida",
                    request_id=request_id,
                )
            for item in itens:
                if not isinstance(item, Mapping):
                    continue
                iid = str(item.get("identity_id") or "").strip()
                itype = str(item.get("identity_type") or alvo_type).strip().upper()
                if iid != alvo_id or itype != alvo_type:
                    continue
                bc_remoto = str(item.get("identity_authorized_bc_id") or "").strip() or None
                if alvo_type == "BC_AUTH_TT" and bc_remoto != alvo_bc:
                    raise ErroTikTokAds(
                        "Business Center autorizado da identidade diverge do especificado.",
                        codigo_erro="identidade_divergente",
                        request_id=request_id,
                    )
                avail = item.get("available_status")
                if isinstance(avail, bool) and not avail:
                    raise ErroTikTokAds(
                        "Identidade TikTok está indisponível para veiculação.",
                        codigo_erro="identidade_indisponivel",
                        request_id=request_id,
                    )
                if isinstance(avail, str) and avail.strip().upper() in _STATUS_INDISPONIVEIS:
                    raise ErroTikTokAds(
                        "Identidade TikTok está indisponível para veiculação.",
                        codigo_erro="identidade_indisponivel",
                        request_id=request_id,
                    )
                return {
                    "ok": True,
                    "identity_id": iid,
                    "identity_type": itype,
                    "identity_authorized_bc_id": bc_remoto,
                    "display_name": _sanitizar_rotulo_curto(item.get("display_name"), maximo=80),
                }

            page_info = dados.get("page_info")
            total_page = 1
            if isinstance(page_info, Mapping):
                tp = page_info.get("total_page")
                if not isinstance(tp, bool) and isinstance(tp, int) and tp >= 1:
                    total_page = tp
            if pagina >= total_page or not itens:
                break

        raise ErroTikTokAds(
            "Identidade autorizada não encontrada na conta TikTok Ads.",
            codigo_erro="identidade_nao_autorizada",
        )

    def _verificar_video_autorizado(self, spec_norm: Mapping[str, Any]) -> dict[str, Any]:
        alvo_vid = spec_norm["video_id"]
        dados, request_id = self._requisitar(
            "GET",
            "file/video/ad/info/",
            params={
                "advertiser_id": self._conta_id,
                "video_ids": [alvo_vid],
            },
        )
        lista = dados.get("list")
        if not isinstance(lista, list) or not lista:
            raise ErroTikTokAds(
                "Vídeo autorizado não encontrado na biblioteca da conta TikTok Ads.",
                codigo_erro="video_nao_encontrado",
                request_id=request_id,
            )
        encontrado: Mapping[str, Any] | None = None
        for item in lista:
            if isinstance(item, Mapping) and str(item.get("video_id") or "").strip() == alvo_vid:
                encontrado = item
                break
        if encontrado is None:
            raise ErroTikTokAds(
                "Vídeo retornado pela API diverge do 'video_id' especificado.",
                codigo_erro="video_divergente",
                request_id=request_id,
            )
        adv_item = str(encontrado.get("advertiser_id") or "").strip()
        if adv_item and adv_item != self._conta_id:
            raise ErroTikTokAds(
                "Vídeo pertence a outra conta TikTok Ads.",
                codigo_erro="video_outra_conta",
                request_id=request_id,
            )
        if encontrado.get("is_deleted") is True:
            raise ErroTikTokAds(
                "Vídeo informado está removido na biblioteca do TikTok Ads.",
                codigo_erro="video_indisponivel",
                request_id=request_id,
            )
        for chave_st in ("status", "audit_status", "allowed_placements_status"):
            val_st = encontrado.get(chave_st)
            if isinstance(val_st, str) and val_st.strip().upper() in _STATUS_INDISPONIVEIS:
                raise ErroTikTokAds(
                    "Vídeo informado não está apto para veiculação no TikTok Ads.",
                    codigo_erro="video_indisponivel",
                    request_id=request_id,
                )
        return {
            "ok": True,
            "video_id": alvo_vid,
            "duracao": encontrado.get("duration"),
            "largura": encontrado.get("width"),
            "altura": encontrado.get("height"),
        }

    def _listar_paginado_get(
        self,
        endpoint: str,
        *,
        filtering: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        resultado: list[dict[str, Any]] = []
        for pagina in range(1, TIKTOK_MAX_PAGINAS + 1):
            dados, request_id = self._requisitar(
                "GET",
                endpoint,
                params={
                    "advertiser_id": self._conta_id,
                    "filtering": dict(filtering),
                    "page": pagina,
                    "page_size": 100,
                },
            )
            lista = dados.get("list")
            if not isinstance(lista, list):
                raise ErroTikTokAds(
                    "Lista de objetos inválida na resposta da TikTok Marketing API.",
                    codigo_erro="resposta_invalida",
                    request_id=request_id,
                )
            for item in lista:
                if not isinstance(item, Mapping):
                    raise ErroTikTokAds(
                        "Item inválido na listagem da TikTok Marketing API.",
                        codigo_erro="resposta_invalida",
                        request_id=request_id,
                    )
                resultado.append(dict(item))
            page_info = dados.get("page_info")
            total_page = 1
            if isinstance(page_info, Mapping):
                tp = page_info.get("total_page")
                if not isinstance(tp, bool) and isinstance(tp, int) and tp >= 1:
                    total_page = tp
            if pagina >= total_page or not lista:
                return resultado
        raise ErroTikTokAds(
            "Limite seguro de paginação atingido na consulta à TikTok Marketing API.",
            codigo_erro="paginacao_excedida",
        )

    def _ler_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        cid = _validar_id_numerico(campanha_id, "campanha_id")
        campanhas = self._listar_paginado_get("campaign/get/", filtering={"campaign_ids": [cid]})
        if len(campanhas) != 1:
            raise ErroTikTokAds(
                "Campanha não encontrada ou resposta ambígua na conta TikTok Ads.",
                codigo_erro="campanha_nao_encontrada",
            )
        campanha = campanhas[0]
        if str(campanha.get("campaign_id") or "").strip() != cid:
            raise ErroTikTokAds(
                "ID da campanha retornada diverge do recibo.",
                codigo_erro="campanha_divergente",
            )
        adv_camp = str(campanha.get("advertiser_id") or "").strip()
        if adv_camp != self._conta_id:
            raise ErroTikTokAds(
                "Campanha pertence a outra conta TikTok Ads.",
                codigo_erro="conta_divergente",
            )
        return campanha

    def _resumir_campanha_pai(self, cid: str, campanha: Mapping[str, Any], status_op: str) -> dict[str, Any]:
        return {
            "campanha_id": cid,
            "advertiser_id": self._conta_id,
            "operation_status": status_op,
            "secondary_status": _sanitizar_rotulo_curto(campanha.get("secondary_status"), maximo=64),
            "budget_mode": str(campanha.get("budget_mode") or "").strip().upper(),
            "budget_centavos": _parse_brl_para_centavos_estrito(campanha.get("budget")),
            "objective_type": str(campanha.get("objective_type") or "").strip().upper(),
        }

    @staticmethod
    def _buscar_objeto_unico(
        itens: list[dict[str, Any]],
        campo_id: str,
        alvo_id: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        encontrados = [item for item in itens if str(item.get(campo_id) or "").strip() == alvo_id]
        if not encontrados:
            return None, "ausente"
        if len(encontrados) > 1:
            return None, "resposta_ambigua"
        return encontrados[0], None

    def _ler_hierarquia(self, rec: Mapping[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        cid = rec["campanha_id"]
        campanha = self._ler_campanha_pai(cid)
        grupos = self._listar_paginado_get("adgroup/get/", filtering={"campaign_ids": [cid]})
        anuncios = self._listar_paginado_get("ad/get/", filtering={"campaign_ids": [cid]})
        return campanha, grupos, anuncios

    # ------------------------------------------------------------------
    # Contenção de pausa em falhas parciais (nunca altera outras campanhas)
    # ------------------------------------------------------------------

    def _contencao_pausar_ids(
        self,
        *,
        campanha_id: str | None = None,
        adgroup_id: str | None = None,
        ad_id: str | None = None,
    ) -> dict[str, Any]:
        """Tenta reforçar status DISABLE exclusivamente nos IDs desta operação."""
        acoes: dict[str, str] = {}
        if campanha_id:
            try:
                self._requisitar(
                    "POST",
                    "campaign/status/update/",
                    json_body={
                        "advertiser_id": self._conta_id,
                        "campaign_ids": [campanha_id],
                        "operation_status": STATUS_PAUSADO,
                    },
                    mutavel=True,
                )
                acoes["campanha"] = "pausada"
            except ErroTikTokAds as exc:
                acoes["campanha"] = f"falha:{exc.codigo_erro}"
        if adgroup_id:
            try:
                self._requisitar(
                    "POST",
                    "adgroup/status/update/",
                    json_body={
                        "advertiser_id": self._conta_id,
                        "adgroup_ids": [adgroup_id],
                        "operation_status": STATUS_PAUSADO,
                    },
                    mutavel=True,
                )
                acoes["grupo"] = "pausado"
            except ErroTikTokAds as exc:
                acoes["grupo"] = f"falha:{exc.codigo_erro}"
        if ad_id:
            try:
                self._requisitar(
                    "POST",
                    "ad/status/update/",
                    json_body={
                        "advertiser_id": self._conta_id,
                        "ad_ids": [ad_id],
                        "operation_status": STATUS_PAUSADO,
                    },
                    mutavel=True,
                )
                acoes["anuncio"] = "pausado"
            except ErroTikTokAds as exc:
                acoes["anuncio"] = f"falha:{exc.codigo_erro}"
        return acoes

    # ------------------------------------------------------------------
    # Auditoria de integridade da releitura
    # ------------------------------------------------------------------

    def _auditar_hierarquia(
        self,
        spec_norm: Mapping[str, Any],
        rec: Mapping[str, str],
        conta: Mapping[str, Any],
        campanha: Mapping[str, Any],
        grupos: list[dict[str, Any]],
        anuncios: list[dict[str, Any]],
    ) -> tuple[list[str], dict[str, Any] | None, dict[str, Any] | None]:
        divergencias: list[str] = []
        cid = rec["campanha_id"]
        gid = rec["adgroup_id"]
        aid = rec["ad_id"]

        if not conta["brl"]:
            divergencias.append(f"Moeda da conta ({conta['moeda'] or 'indefinida'}) difere de BRL.")
        if not conta["ativa"]:
            divergencias.append(f"Conta não está ativa (status={conta['status'] or 'indefinido'}).")

        # 1. Campanha
        if str(campanha.get("advertiser_id") or self._conta_id).strip() != self._conta_id:
            divergencias.append("Campanha pertence a conta divergente.")
        if str(campanha.get("campaign_name") or "").strip() != spec_norm["nome"]:
            divergencias.append("Nome da campanha remota diverge do spec.")
        if str(campanha.get("objective_type") or "").strip().upper() != OBJETIVO_TRAFEGO:
            divergencias.append("Objetivo da campanha remota diverge de TRAFFIC.")
        if bool(campanha.get("budget_optimize_on")):
            divergencias.append("Campanha remota está com CBO (budget_optimize_on=true), não permitido.")
        if str(campanha.get("budget_mode") or "").strip().upper() != BUDGET_MODE_TOTAL:
            divergencias.append("Modo de orçamento da campanha remota não é BUDGET_MODE_TOTAL.")
        camp_centavos = _parse_brl_para_centavos_estrito(campanha.get("budget"))
        if camp_centavos != spec_norm["teto_centavos"]:
            divergencias.append("Orçamento total da campanha remota diverge do teto_centavos.")

        # 2. Grupo de anúncios (exatamente 1 grupo e ID exato)
        grupo_alvo: dict[str, Any] | None = None
        ids_grupos = [str(g.get("adgroup_id") or "").strip() for g in grupos]
        if len(grupos) != 1 or ids_grupos != [gid]:
            divergencias.append(
                "Campanha remota não possui exatamente o único grupo de anúncios aprovado no recibo."
            )
        for g in grupos:
            if str(g.get("adgroup_id") or "").strip() == gid:
                grupo_alvo = g
                break

        if grupo_alvo is None:
            divergencias.append("Grupo de anúncios do recibo não encontrado na campanha.")
        else:
            if str(grupo_alvo.get("advertiser_id") or self._conta_id).strip() != self._conta_id:
                divergencias.append("Grupo de anúncios pertence a conta divergente.")
            if str(grupo_alvo.get("campaign_id") or "").strip() != cid:
                divergencias.append("Parente campaign_id do grupo diverge da campanha do recibo.")
            if str(grupo_alvo.get("adgroup_name") or "").strip() != spec_norm["adgroup_nome"]:
                divergencias.append("Nome do grupo remoto diverge do spec.")
            if str(grupo_alvo.get("promotion_type") or "").strip().upper() != PROMOTION_TYPE_WEBSITE:
                divergencias.append("promotion_type do grupo diverge de WEBSITE.")
            if str(grupo_alvo.get("budget_mode") or "").strip().upper() != BUDGET_MODE_TOTAL:
                divergencias.append("Modo de orçamento do grupo remoto não é BUDGET_MODE_TOTAL.")
            grp_centavos = _parse_brl_para_centavos_estrito(grupo_alvo.get("budget"))
            if grp_centavos != spec_norm["teto_centavos"]:
                divergencias.append("Orçamento total do grupo remoto diverge do teto_centavos.")
            if str(grupo_alvo.get("schedule_type") or "").strip().upper() != SCHEDULE_TYPE_START_END:
                divergencias.append("Tipo de agendamento do grupo remoto não é SCHEDULE_START_END.")
            ini_rem = _normalizar_schedule_remoto_utc(grupo_alvo.get("schedule_start_time"))
            fim_rem = _normalizar_schedule_remoto_utc(grupo_alvo.get("schedule_end_time"))
            if ini_rem != spec_norm["inicio_utc"]:
                divergencias.append("Data/hora de início UTC do grupo remoto diverge do spec.")
            if fim_rem != spec_norm["fim_utc"]:
                divergencias.append("Data/hora de fim UTC do grupo remoto diverge do spec.")
            if str(grupo_alvo.get("optimization_goal") or "").strip().upper() != OPTIMIZATION_GOAL_CLICK:
                divergencias.append("optimization_goal do grupo remoto diverge de CLICK.")
            if str(grupo_alvo.get("billing_event") or "").strip().upper() != spec_norm["billing_event"]:
                divergencias.append("billing_event do grupo remoto diverge do spec.")
            if str(grupo_alvo.get("bid_type") or "").strip().upper() != BID_TYPE_NO_BID:
                divergencias.append("bid_type do grupo remoto diverge de BID_TYPE_NO_BID.")
            if str(grupo_alvo.get("placement_type") or "").strip().upper() != PLACEMENT_TYPE_NORMAL:
                divergencias.append("placement_type do grupo remoto diverge de PLACEMENT_TYPE_NORMAL.")
            rem_placements = grupo_alvo.get("placements")
            if not isinstance(rem_placements, list) or sorted(str(p).strip().upper() for p in rem_placements) != sorted(spec_norm["placements"]):
                divergencias.append("Posicionamentos (placements) do grupo remoto divergem do aprovado.")
            rem_locs = grupo_alvo.get("location_ids")
            if not isinstance(rem_locs, list) or sorted(str(loc).strip() for loc in rem_locs) != sorted(spec_norm["location_ids"]):
                divergencias.append("Localizações (location_ids) do grupo remoto divergem do spec.")
            rem_ages = grupo_alvo.get("age_groups")
            if not isinstance(rem_ages, list) or sorted(str(a).strip().upper() for a in rem_ages) != sorted(spec_norm["age_groups"]):
                divergencias.append("Faixas etárias (age_groups) do grupo remoto divergem do spec.")
            if str(grupo_alvo.get("gender") or "").strip().upper() != spec_norm["gender"]:
                divergencias.append("Gênero (gender) do grupo remoto diverge do spec.")

        # 3. Anúncio (exatamente 1 anúncio e ID exato)
        anuncio_alvo: dict[str, Any] | None = None
        ids_anuncios = [str(a.get("ad_id") or "").strip() for a in anuncios]
        if len(anuncios) != 1 or ids_anuncios != [aid]:
            divergencias.append(
                "Campanha remota não possui exatamente o único anúncio aprovado no recibo."
            )
        for a in anuncios:
            if str(a.get("ad_id") or "").strip() == aid:
                anuncio_alvo = a
                break

        if anuncio_alvo is None:
            divergencias.append("Anúncio do recibo não encontrado na campanha.")
        else:
            if str(anuncio_alvo.get("advertiser_id") or self._conta_id).strip() != self._conta_id:
                divergencias.append("Anúncio pertence a conta divergente.")
            if str(anuncio_alvo.get("campaign_id") or "").strip() != cid:
                divergencias.append("Parente campaign_id do anúncio diverge da campanha do recibo.")
            if str(anuncio_alvo.get("adgroup_id") or "").strip() != gid:
                divergencias.append("Parente adgroup_id do anúncio diverge do grupo do recibo.")
            if str(anuncio_alvo.get("ad_name") or "").strip() != spec_norm["anuncio_nome"]:
                divergencias.append("Nome do anúncio remoto diverge do spec.")
            if str(anuncio_alvo.get("ad_format") or "").strip().upper() != AD_FORMAT_SINGLE_VIDEO:
                divergencias.append("Formato do anúncio remoto diverge de SINGLE_VIDEO.")
            if str(anuncio_alvo.get("video_id") or "").strip() != spec_norm["video_id"]:
                divergencias.append("video_id do anúncio remoto diverge do vídeo autorizado no spec.")
            if str(anuncio_alvo.get("identity_id") or "").strip() != spec_norm["identity_id"]:
                divergencias.append("identity_id do anúncio remoto diverge da identidade autorizada no spec.")
            if str(anuncio_alvo.get("identity_type") or "").strip().upper() != spec_norm["identity_type"]:
                divergencias.append("identity_type do anúncio remoto diverge do spec.")
            if spec_norm["identity_type"] == "BC_AUTH_TT":
                if str(anuncio_alvo.get("identity_authorized_bc_id") or "").strip() != spec_norm["identity_authorized_bc_id"]:
                    divergencias.append("identity_authorized_bc_id do anúncio remoto diverge do spec.")
            if str(anuncio_alvo.get("landing_page_url") or "").strip() != spec_norm["url"]:
                divergencias.append("URL de destino (landing_page_url) do anúncio remoto diverge do spec.")
            if str(anuncio_alvo.get("ad_text") or "").strip() != spec_norm["texto_anuncio"]:
                divergencias.append("Texto do anúncio (ad_text) remoto diverge do spec.")
            if str(anuncio_alvo.get("call_to_action") or "").strip().upper() != spec_norm["cta"]:
                divergencias.append("CTA (call_to_action) do anúncio remoto diverge do spec.")
            if spec_norm["cover_image_id"] is not None:
                rem_imgs = anuncio_alvo.get("image_ids")
                if not isinstance(rem_imgs, list) or [str(i).strip() for i in rem_imgs] != [spec_norm["cover_image_id"]]:
                    divergencias.append("Imagem de capa (image_ids) do anúncio remoto diverge do spec.")

        return divergencias, grupo_alvo, anuncio_alvo

    # ------------------------------------------------------------------
    # API pública obrigatória
    # ------------------------------------------------------------------

    def verificar_conta(self) -> dict[str, Any]:
        """Verifica conta TikTok Ads via GET advertiser/info/, exigindo STATUS_ENABLE e BRL."""
        try:
            conta = self._consultar_conta()
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id)

        if not conta["brl"]:
            return {
                "ok": False,
                "codigo_erro": "moeda_nao_brl",
                "erro": "Conta TikTok Ads precisa operar em moeda BRL.",
                "conta_id": conta["conta_id"],
                "nome": conta["nome"],
                "moeda": conta["moeda"],
                "status": conta["status"],
                "timezone": conta["timezone"],
                "ativa": conta["ativa"],
                "brl": False,
            }
        if not conta["ativa"]:
            return {
                "ok": False,
                "codigo_erro": "conta_inativa",
                "erro": "Conta TikTok Ads não está ativa (STATUS_ENABLE).",
                "conta_id": conta["conta_id"],
                "nome": conta["nome"],
                "moeda": conta["moeda"],
                "status": conta["status"],
                "timezone": conta["timezone"],
                "ativa": False,
                "brl": True,
            }
        return {
            "ok": True,
            "conta_id": conta["conta_id"],
            "nome": conta["nome"],
            "moeda": conta["moeda"],
            "status": conta["status"],
            "timezone": conta["timezone"],
            "ativa": True,
            "brl": True,
        }

    def validar(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Valida spec localmente + GETs remotos somente leitura (sem validate_only e sem POST)."""
        limitacoes = [
            "A TikTok Marketing API v1.3 não oferece parâmetro validate_only nos endpoints POST de criação; "
            "a validação executa conferência local completa e apenas consultas GET somente leitura "
            "(advertiser/info/, identity/get/ e file/video/ad/info/). Nenhum POST criador é executado."
        ]
        spec_norm, erros_local = self._validar_spec_local(spec)
        verificacoes: dict[str, Any] = {
            "local": {"ok": len(erros_local) == 0, "erros": erros_local},
            "conta": {"ok": False, "executada": False},
            "identidade": {"ok": False, "executada": False},
            "video": {"ok": False, "executada": False},
        }
        if spec_norm is None:
            return {
                "ok": False,
                "codigo_erro": "spec_invalido",
                "erro": erros_local[0] if erros_local else "Especificação inválida.",
                "validate_only_remoto_suportado": False,
                "modo_validacao": "local_e_get_remoto",
                "metodos_http_usados": [],
                "conta_id": self._conta_id,
                "verificacoes": verificacoes,
                "limitacoes": limitacoes,
            }

        # 1. GET conta
        conta_res = self.verificar_conta()
        verificacoes["conta"] = {
            "ok": bool(conta_res.get("ok")),
            "executada": True,
            "moeda": conta_res.get("moeda"),
            "status": conta_res.get("status"),
            **({"codigo_erro": conta_res["codigo_erro"], "erro": conta_res["erro"]} if not conta_res.get("ok") else {}),
        }
        if not conta_res.get("ok"):
            return {
                "ok": False,
                "codigo_erro": str(conta_res.get("codigo_erro") or "conta_invalida"),
                "erro": str(conta_res.get("erro") or "Conta TikTok Ads inválida."),
                "validate_only_remoto_suportado": False,
                "modo_validacao": "local_e_get_remoto",
                "metodos_http_usados": ["GET"],
                "conta_id": self._conta_id,
                "verificacoes": verificacoes,
                "limitacoes": limitacoes,
            }

        # 2. GET identidade autorizada
        try:
            id_info = self._verificar_identidade_autorizada(spec_norm)
            verificacoes["identidade"] = {**id_info, "executada": True}
        except ErroTikTokAds as exc:
            verificacoes["identidade"] = {
                "ok": False,
                "executada": True,
                "codigo_erro": exc.codigo_erro,
                "erro": str(exc),
            }
            return _erro_para_dict(
                exc,
                validate_only_remoto_suportado=False,
                modo_validacao="local_e_get_remoto",
                metodos_http_usados=["GET"],
                conta_id=self._conta_id,
                verificacoes=verificacoes,
                limitacoes=limitacoes,
            )

        # 3. GET vídeo autorizado
        try:
            vid_info = self._verificar_video_autorizado(spec_norm)
            verificacoes["video"] = {**vid_info, "executada": True}
        except ErroTikTokAds as exc:
            verificacoes["video"] = {
                "ok": False,
                "executada": True,
                "codigo_erro": exc.codigo_erro,
                "erro": str(exc),
            }
            return _erro_para_dict(
                exc,
                validate_only_remoto_suportado=False,
                modo_validacao="local_e_get_remoto",
                metodos_http_usados=["GET"],
                conta_id=self._conta_id,
                verificacoes=verificacoes,
                limitacoes=limitacoes,
            )

        return {
            "ok": True,
            "validate_only_remoto_suportado": False,
            "modo_validacao": "local_e_get_remoto",
            "metodos_http_usados": ["GET"],
            "conta_id": self._conta_id,
            "verificacoes": verificacoes,
            "resumo_normalizado": {
                "marca": spec_norm["marca"],
                "nome": spec_norm["nome"],
                "objetivo": OBJETIVO_TRAFEGO,
                "promotion_type": PROMOTION_TYPE_WEBSITE,
                "budget_mode": BUDGET_MODE_TOTAL,
                "teto_centavos": spec_norm["teto_centavos"],
                "inicio_utc": spec_norm["inicio_utc"],
                "fim_utc": spec_norm["fim_utc"],
                "location_ids": list(spec_norm["location_ids"]),
                "age_groups": list(spec_norm["age_groups"]),
                "gender": spec_norm["gender"],
                "placements": list(spec_norm["placements"]),
                "billing_event": spec_norm["billing_event"],
                "video_id": spec_norm["video_id"],
                "identity_id": spec_norm["identity_id"],
                "identity_type": spec_norm["identity_type"],
                "status_inicial": STATUS_PAUSADO,
            },
            "limitacoes": limitacoes,
        }

    def publicar_pausada(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Cria campanha + grupo + anúncio de vídeo TODOS PAUSADOS (DISABLE) e confirma na releitura."""
        val = self.validar(spec)
        if not val.get("ok"):
            return {
                "ok": False,
                "codigo_erro": str(val.get("codigo_erro") or "validacao_falhou"),
                "erro": str(val.get("erro") or "Validação prévia recusou publicação."),
                "parcial": False,
                "repeticao_automatica_permitida": False,
                "etapa_falha": "validacao",
                "verificacoes": val.get("verificacoes"),
            }

        spec_norm, _ = self._validar_spec_local(spec)
        assert spec_norm is not None

        # Etapa 1: criar campanha PAUSADA com BUDGET_MODE_TOTAL
        payload_campanha: dict[str, Any] = {
            "advertiser_id": self._conta_id,
            "campaign_name": spec_norm["nome"],
            "objective_type": OBJETIVO_TRAFEGO,
            "budget_optimize_on": False,
            "budget_mode": BUDGET_MODE_TOTAL,
            "budget": spec_norm["teto_brl"],
            "operation_status": STATUS_PAUSADO,
        }
        try:
            dados_camp, _ = self._requisitar(
                "POST", "campaign/create/", json_body=payload_campanha, mutavel=True
            )
            campanha_id = _validar_id_numerico(dados_camp.get("campaign_id"), "campaign_id")
        except ErroTikTokAds as exc:
            incerto = exc.incerto or exc.codigo_erro == "id_invalido"
            return _erro_para_dict(
                exc,
                parcial=incerto,
                incerto=incerto,
                repeticao_automatica_permitida=False,
                etapa_falha="criar_campanha",
                recibo={
                    "conta_id": self._conta_id,
                    "campanha_id": None,
                    "adgroup_id": None,
                    "ad_id": None,
                },
            )

        # Etapa 2: criar grupo de anúncios PAUSADO com BUDGET_MODE_TOTAL + SCHEDULE_START_END
        payload_grupo: dict[str, Any] = {
            "advertiser_id": self._conta_id,
            "campaign_id": campanha_id,
            "adgroup_name": spec_norm["adgroup_nome"],
            "promotion_type": PROMOTION_TYPE_WEBSITE,
            "placement_type": PLACEMENT_TYPE_NORMAL,
            "placements": list(spec_norm["placements"]),
            "location_ids": list(spec_norm["location_ids"]),
            "age_groups": list(spec_norm["age_groups"]),
            "gender": spec_norm["gender"],
            "budget_mode": BUDGET_MODE_TOTAL,
            "budget": spec_norm["teto_brl"],
            "schedule_type": SCHEDULE_TYPE_START_END,
            "schedule_start_time": spec_norm["inicio_utc"],
            "schedule_end_time": spec_norm["fim_utc"],
            "optimization_goal": OPTIMIZATION_GOAL_CLICK,
            "billing_event": spec_norm["billing_event"],
            "bid_type": BID_TYPE_NO_BID,
            "pacing": PACING_SMOOTH,
            "operation_status": STATUS_PAUSADO,
        }
        try:
            dados_grp, _ = self._requisitar(
                "POST", "adgroup/create/", json_body=payload_grupo, mutavel=True
            )
            adgroup_id = _validar_id_numerico(dados_grp.get("adgroup_id"), "adgroup_id")
        except ErroTikTokAds as exc:
            contencao = self._contencao_pausar_ids(campanha_id=campanha_id)
            return _erro_para_dict(
                exc,
                id=campanha_id,
                parcial=True,
                incerto=bool(exc.incerto or exc.codigo_erro == "id_invalido"),
                repeticao_automatica_permitida=False,
                etapa_falha="criar_grupo",
                contencao_pausa=contencao,
                recibo={
                    "conta_id": self._conta_id,
                    "id": campanha_id,
                    "campanha_id": campanha_id,
                    "adgroup_id": None,
                    "ad_id": None,
                },
            )

        # Etapa 3: criar anúncio de vídeo PAUSADO com identidade autorizada
        criativo: dict[str, Any] = {
            "ad_name": spec_norm["anuncio_nome"],
            "ad_format": AD_FORMAT_SINGLE_VIDEO,
            "video_id": spec_norm["video_id"],
            "ad_text": spec_norm["texto_anuncio"],
            "call_to_action": spec_norm["cta"],
            "landing_page_url": spec_norm["url"],
            "identity_id": spec_norm["identity_id"],
            "identity_type": spec_norm["identity_type"],
            "operation_status": STATUS_PAUSADO,
        }
        if spec_norm["identity_authorized_bc_id"]:
            criativo["identity_authorized_bc_id"] = spec_norm["identity_authorized_bc_id"]
        if spec_norm["cover_image_id"]:
            criativo["image_ids"] = [spec_norm["cover_image_id"]]

        payload_anuncio: dict[str, Any] = {
            "advertiser_id": self._conta_id,
            "adgroup_id": adgroup_id,
            "creatives": [criativo],
        }
        try:
            dados_ad, _ = self._requisitar(
                "POST", "ad/create/", json_body=payload_anuncio, mutavel=True
            )
            ad_ids_raw = dados_ad.get("ad_ids")
            if not isinstance(ad_ids_raw, list) or len(ad_ids_raw) != 1:
                raise ErroTikTokAds(
                    "Resposta de criação de anúncio sem ad_id único válido.",
                    codigo_erro="id_invalido",
                    incerto=True,
                )
            primeiro = ad_ids_raw[0]
            raw_aid = primeiro.get("ad_id") if isinstance(primeiro, Mapping) else primeiro
            ad_id = _validar_id_numerico(raw_aid, "ad_id")
        except ErroTikTokAds as exc:
            contencao = self._contencao_pausar_ids(campanha_id=campanha_id, adgroup_id=adgroup_id)
            return _erro_para_dict(
                exc,
                id=campanha_id,
                parcial=True,
                incerto=bool(exc.incerto or exc.codigo_erro == "id_invalido"),
                repeticao_automatica_permitida=False,
                etapa_falha="criar_anuncio",
                contencao_pausa=contencao,
                recibo={
                    "conta_id": self._conta_id,
                    "id": campanha_id,
                    "campanha_id": campanha_id,
                    "adgroup_id": adgroup_id,
                    "ad_id": None,
                },
            )

        recibo = {
            "plataforma": "tiktok_ads",
            "api_versao": TIKTOK_API_VERSION,
            "conta_id": self._conta_id,
            "id": campanha_id,
            "campanha_id": campanha_id,
            "adgroup_id": adgroup_id,
            "ad_id": ad_id,
            "video_id": spec_norm["video_id"],
            "identity_id": spec_norm["identity_id"],
            "identity_type": spec_norm["identity_type"],
            "budget_mode": BUDGET_MODE_TOTAL,
            "teto_centavos": spec_norm["teto_centavos"],
            "inicio_utc": spec_norm["inicio_utc"],
            "fim_utc": spec_norm["fim_utc"],
        }

        # Etapa 4: releitura obrigatória pós-criação garantindo integridade e pausa total
        insp = self.inspecionar(spec, recibo)
        if not insp.get("ok") or not insp.get("integro") or not insp.get("todos_pausados"):
            contencao = self._contencao_pausar_ids(
                campanha_id=campanha_id, adgroup_id=adgroup_id, ad_id=ad_id
            )
            divergencias = list(insp.get("divergencias") or [])
            if insp.get("ok") and not insp.get("todos_pausados"):
                divergencias.append("Um ou mais objetos criados não permaneceram pausados (DISABLE).")
            return {
                "ok": False,
                "id": campanha_id,
                "codigo_erro": "releitura_pos_criacao_divergente",
                "erro": "Releitura pós-criação detectou divergência ou objeto não pausado.",
                "parcial": True,
                "repeticao_automatica_permitida": False,
                "etapa_falha": "releitura_pos_criacao",
                "divergencias": divergencias,
                "contencao_pausa": contencao,
                "recibo": recibo,
            }

        return {
            "ok": True,
            "id": campanha_id,
            "campanha_id": campanha_id,
            "adgroup_id": adgroup_id,
            "ad_id": ad_id,
            "status": STATUS_PAUSADO,
            "recibo": recibo,
            "inspecao": insp,
        }

    def inspecionar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Relê conta, campanha, grupo e anúncio e audita orçamento, datas, conteúdo, identidade e parentes."""
        spec_norm, erros_local = self._validar_spec_local(spec)
        if spec_norm is None:
            return {
                "ok": False,
                "codigo_erro": "spec_invalido",
                "erro": erros_local[0] if erros_local else "Especificação inválida.",
                "erros_local": erros_local,
            }
        try:
            rec = self._validar_recibo(recibo)
            conta = self._consultar_conta()
            campanha, grupos, anuncios = self._ler_hierarquia(rec)
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id)

        divergencias, grupo_alvo, anuncio_alvo = self._auditar_hierarquia(
            spec_norm, rec, conta, campanha, grupos, anuncios
        )

        st_camp = str(campanha.get("operation_status") or "").strip().upper()
        st_grp = str(grupo_alvo.get("operation_status") or "").strip().upper() if grupo_alvo else ""
        st_ad = str(anuncio_alvo.get("operation_status") or "").strip().upper() if anuncio_alvo else ""

        return {
            "ok": True,
            "id": rec["campanha_id"],
            "conta_id": self._conta_id,
            "integro": len(divergencias) == 0,
            "divergencias": divergencias,
            "todos_pausados": st_camp == STATUS_PAUSADO and st_grp == STATUS_PAUSADO and st_ad == STATUS_PAUSADO,
            "todos_ativos": st_camp == STATUS_ATIVO and st_grp == STATUS_ATIVO and st_ad == STATUS_ATIVO,
            "conta": {
                "conta_id": conta["conta_id"],
                "moeda": conta["moeda"],
                "status": conta["status"],
                "ativa": conta["ativa"],
                "brl": conta["brl"],
            },
            "campanha": {
                "campanha_id": rec["campanha_id"],
                "operation_status": st_camp,
                "secondary_status": _sanitizar_rotulo_curto(campanha.get("secondary_status"), maximo=64),
                "budget_mode": str(campanha.get("budget_mode") or "").strip().upper(),
                "budget_centavos": _parse_brl_para_centavos_estrito(campanha.get("budget")),
                "objective_type": str(campanha.get("objective_type") or "").strip().upper(),
            },
            "grupo": (
                {
                    "adgroup_id": rec["adgroup_id"],
                    "campaign_id": str(grupo_alvo.get("campaign_id") or "").strip(),
                    "operation_status": st_grp,
                    "secondary_status": _sanitizar_rotulo_curto(grupo_alvo.get("secondary_status"), maximo=64),
                    "budget_mode": str(grupo_alvo.get("budget_mode") or "").strip().upper(),
                    "budget_centavos": _parse_brl_para_centavos_estrito(grupo_alvo.get("budget")),
                    "schedule_type": str(grupo_alvo.get("schedule_type") or "").strip().upper(),
                    "schedule_start_time_utc": _normalizar_schedule_remoto_utc(grupo_alvo.get("schedule_start_time")),
                    "schedule_end_time_utc": _normalizar_schedule_remoto_utc(grupo_alvo.get("schedule_end_time")),
                }
                if grupo_alvo
                else None
            ),
            "anuncio": (
                {
                    "ad_id": rec["ad_id"],
                    "campaign_id": str(anuncio_alvo.get("campaign_id") or "").strip(),
                    "adgroup_id": str(anuncio_alvo.get("adgroup_id") or "").strip(),
                    "operation_status": st_ad,
                    "secondary_status": _sanitizar_rotulo_curto(anuncio_alvo.get("secondary_status"), maximo=64),
                    "video_id": str(anuncio_alvo.get("video_id") or "").strip(),
                    "identity_id": str(anuncio_alvo.get("identity_id") or "").strip(),
                    "identity_type": str(anuncio_alvo.get("identity_type") or "").strip().upper(),
                    "landing_page_url": str(anuncio_alvo.get("landing_page_url") or "").strip(),
                }
                if anuncio_alvo
                else None
            ),
        }

    def ativar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Revalida integralmente na releitura (conta BRL, orçamento TOTAL, datas, conteúdo, identidade, vídeo e parentes) e ativa anúncio->grupo->campanha."""
        spec_norm, erros_local = self._validar_spec_local(spec)
        if spec_norm is None:
            return {
                "ok": False,
                "codigo_erro": "spec_invalido",
                "erro": erros_local[0] if erros_local else "Especificação inválida.",
                "erros_local": erros_local,
            }
        try:
            rec = self._validar_recibo(recibo)
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id)

        cid = rec["campanha_id"]
        gid = rec["adgroup_id"]
        aid = rec["ad_id"]

        # 1. Releitura completa obrigatória antes de ativar
        insp = self.inspecionar(spec, rec)
        if not insp.get("ok"):
            return {
                "ok": False,
                "id": cid,
                "codigo_erro": str(insp.get("codigo_erro") or "releitura_falhou"),
                "erro": str(insp.get("erro") or "Releitura pré-ativação falhou."),
            }
        if not insp.get("integro"):
            return {
                "ok": False,
                "id": cid,
                "codigo_erro": "releitura_bloqueou_ativacao",
                "erro": "Ativação bloqueada: estado remoto diverge do spec aprovado.",
                "divergencias": insp.get("divergencias") or [],
            }

        # 2. Reconfirmar identidade e vídeo autorizados na conta antes de veicular
        try:
            self._verificar_identidade_autorizada(spec_norm)
            self._verificar_video_autorizado(spec_norm)
        except ErroTikTokAds as exc:
            return _erro_para_dict(
                exc,
                id=cid,
                etapa_falha="revalidar_ativos_autorizados",
            )

        # 3. Ativar na ordem segura: anúncio -> grupo -> campanha (campanha por último!)
        try:
            self._requisitar(
                "POST",
                "ad/status/update/",
                json_body={
                    "advertiser_id": self._conta_id,
                    "ad_ids": [aid],
                    "operation_status": STATUS_ATIVO,
                },
                mutavel=True,
            )
        except ErroTikTokAds as exc:
            contencao = self._contencao_pausar_ids(ad_id=aid)
            return _erro_para_dict(
                exc,
                id=cid,
                parcial=True,
                repeticao_automatica_permitida=False,
                etapa_falha="ativar_anuncio",
                contencao_pausa=contencao,
            )

        try:
            self._requisitar(
                "POST",
                "adgroup/status/update/",
                json_body={
                    "advertiser_id": self._conta_id,
                    "adgroup_ids": [gid],
                    "operation_status": STATUS_ATIVO,
                },
                mutavel=True,
            )
        except ErroTikTokAds as exc:
            contencao = self._contencao_pausar_ids(campanha_id=cid, adgroup_id=gid, ad_id=aid)
            return _erro_para_dict(
                exc,
                id=cid,
                parcial=True,
                repeticao_automatica_permitida=False,
                etapa_falha="ativar_grupo",
                contencao_pausa=contencao,
            )

        try:
            self._requisitar(
                "POST",
                "campaign/status/update/",
                json_body={
                    "advertiser_id": self._conta_id,
                    "campaign_ids": [cid],
                    "operation_status": STATUS_ATIVO,
                },
                mutavel=True,
            )
        except ErroTikTokAds as exc:
            contencao = self._contencao_pausar_ids(campanha_id=cid, adgroup_id=gid, ad_id=aid)
            return _erro_para_dict(
                exc,
                id=cid,
                parcial=True,
                repeticao_automatica_permitida=False,
                etapa_falha="ativar_campanha",
                contencao_pausa=contencao,
            )

        # 4. Releitura pós-ativação confirmando que os 3 estão ENABLE
        insp_pos = self.inspecionar(spec, rec)
        if not insp_pos.get("ok") or not insp_pos.get("integro") or not insp_pos.get("todos_ativos"):
            contencao = self._contencao_pausar_ids(campanha_id=cid, adgroup_id=gid, ad_id=aid)
            return {
                "ok": False,
                "id": cid,
                "codigo_erro": "ativacao_nao_confirmada",
                "erro": "Releitura pós-ativação não confirmou os 3 objetos ativos e íntegros.",
                "parcial": True,
                "repeticao_automatica_permitida": False,
                "divergencias": insp_pos.get("divergencias") or [],
                "contencao_pausa": contencao,
            }

        return {
            "ok": True,
            "id": cid,
            "campanha_id": cid,
            "adgroup_id": gid,
            "ad_id": aid,
            "status": STATUS_ATIVO,
            "inspecao": insp_pos,
        }

    def inspecionar_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        """Consulta somente leitura (GET) da campanha pai confirmando advertiser_id e campaign_id exatos."""
        cid = ""
        try:
            cid = _validar_id_numerico(campanha_id, "campanha_id")
            campanha = self._ler_campanha_pai(cid)
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id, id=cid, status="")

        st_camp = str(campanha.get("operation_status") or "").strip().upper()
        if not st_camp:
            return {
                "ok": False,
                "conta_id": self._conta_id,
                "id": cid,
                "status": "",
                "codigo_erro": "resposta_invalida",
                "erro": "Campanha retornada pela TikTok Marketing API sem operation_status válido.",
            }

        return {
            "ok": True,
            "conta_id": self._conta_id,
            "id": cid,
            "campanha_id": cid,
            "status": st_camp,
            "pausada": st_camp == STATUS_PAUSADO,
            "campanha": self._resumir_campanha_pai(cid, campanha, st_camp),
        }

    def conter_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        """Confirma advertiser/campaign exatos, pausa (DISABLE) apenas a campanha pai e confirma na releitura."""
        cid = ""
        try:
            cid = _validar_id_numerico(campanha_id, "campanha_id")
            camp_antes = self._ler_campanha_pai(cid)
        except ErroTikTokAds as exc:
            return _erro_para_dict(
                exc,
                conta_id=self._conta_id,
                id=cid,
                status="",
                pai_interrompido=False,
            )

        st_antes = str(camp_antes.get("operation_status") or "").strip().upper()

        try:
            self._requisitar(
                "POST",
                "campaign/status/update/",
                json_body={
                    "advertiser_id": self._conta_id,
                    "campaign_ids": [cid],
                    "operation_status": STATUS_PAUSADO,
                },
                mutavel=True,
            )
        except ErroTikTokAds as exc:
            return _erro_para_dict(
                exc,
                conta_id=self._conta_id,
                id=cid,
                status="" if exc.incerto else st_antes,
                parcial=False,
                repeticao_automatica_permitida=False,
                etapa_falha="pausar_campanha",
                pai_interrompido=False,
            )

        try:
            camp_pos = self._ler_campanha_pai(cid)
        except ErroTikTokAds as exc:
            return _erro_para_dict(
                exc,
                conta_id=self._conta_id,
                id=cid,
                status="",
                parcial=True,
                repeticao_automatica_permitida=False,
                etapa_falha="releitura_pos_pausa",
                pai_interrompido=False,
            )

        st_pos = str(camp_pos.get("operation_status") or "").strip().upper()
        if st_pos != STATUS_PAUSADO:
            return {
                "ok": False,
                "conta_id": self._conta_id,
                "id": cid,
                "campanha_id": cid,
                "status": st_pos,
                "pausada": False,
                "pai_interrompido": False,
                "codigo_erro": "pausa_nao_confirmada",
                "erro": "Releitura pós-pausa não confirmou a campanha pai em estado DISABLE.",
                "parcial": True,
                "repeticao_automatica_permitida": False,
            }

        return {
            "ok": True,
            "conta_id": self._conta_id,
            "id": cid,
            "campanha_id": cid,
            "status": STATUS_PAUSADO,
            "pausada": True,
            "pai_interrompido": True,
            "campanha": self._resumir_campanha_pai(cid, camp_pos, st_pos),
        }

    def pausar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Confirma advertiser/campaign exatos, pausa e confirma o pai primeiro, e só depois trata filhos verificados."""
        try:
            rec = self._validar_recibo_pausa(recibo)
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id)

        cid = rec["campanha_id"]
        assert cid is not None
        gid = rec["adgroup_id"]
        aid = rec["ad_id"]

        # 1. Verifica advertiser/campaign exatos, pausa e confirma a campanha pai PRIMEIRO
        pai_res = self.conter_campanha_pai(cid)
        if not pai_res.get("ok"):
            etapa_pai = pai_res.get("etapa_falha")
            etapas_pai = ["pausar_campanha"] if etapa_pai == "releitura_pos_pausa" or pai_res.get("codigo_erro") == "pausa_nao_confirmada" else []
            out_pai = {k: v for k, v in pai_res.items() if k != "status"}
            out_pai.setdefault("conta_id", self._conta_id)
            out_pai.setdefault("id", cid)
            out_pai["pai_interrompido"] = False
            out_pai["pausa_completa"] = False
            out_pai["pausas_confirmadas"] = []
            if etapas_pai or etapa_pai:
                out_pai["etapas_concluidas"] = etapas_pai
                out_pai["filhos_pendentes"] = ["grupo", "anuncio"]
                out_pai["status_atual"] = {
                    "campanha": str(pai_res.get("status") or ""),
                    "grupo": "",
                    "anuncio": "",
                }
            return out_pai

        st_camp = STATUS_PAUSADO
        st_grp = ""
        st_ad = ""
        etapas_ok: list[str] = ["pausar_campanha"]
        pausas_confirmadas: list[str] = ["campanha"]
        filhos_pendentes: list[str] = []
        detalhes_filhos_pendentes: dict[str, str] = {}
        grupo_parentesco_divergente = False

        # 2. Grupo de anúncios: só toca se estiver presente e tiver advertiser/campaign exatos verificados
        if gid is None:
            filhos_pendentes.append("grupo")
            detalhes_filhos_pendentes["grupo"] = "ausente_no_recibo"
        else:
            try:
                grupos = self._listar_paginado_get("adgroup/get/", filtering={"campaign_ids": [cid]})
            except ErroTikTokAds as exc:
                return _erro_para_dict(
                    exc,
                    conta_id=self._conta_id,
                    id=cid,
                    campanha_id=cid,
                    parcial=True,
                    repeticao_automatica_permitida=False,
                    etapa_falha="consultar_grupo",
                    etapas_concluidas=etapas_ok,
                    pai_interrompido=True,
                    pausa_completa=False,
                    pausas_confirmadas=pausas_confirmadas,
                    filhos_pendentes=["grupo", "anuncio"],
                    detalhes_filhos_pendentes={
                        "grupo": f"falha_consulta:{exc.codigo_erro}",
                        "anuncio": "nao_verificado",
                    },
                    status_atual={"campanha": st_camp, "grupo": "", "anuncio": ""},
                )

            grupo_obj, motivo_grp = self._buscar_objeto_unico(grupos, "adgroup_id", gid)
            if grupo_obj is None:
                filhos_pendentes.append("grupo")
                detalhes_filhos_pendentes["grupo"] = motivo_grp or "ausente"
            else:
                adv_grp = str(grupo_obj.get("advertiser_id") or "").strip()
                cid_grp = str(grupo_obj.get("campaign_id") or "").strip()
                if adv_grp != self._conta_id or cid_grp != cid:
                    grupo_parentesco_divergente = True
                    filhos_pendentes.append("grupo")
                    detalhes_filhos_pendentes["grupo"] = "parentesco_divergente"
                else:
                    try:
                        self._requisitar(
                            "POST",
                            "adgroup/status/update/",
                            json_body={
                                "advertiser_id": self._conta_id,
                                "operation_status": STATUS_PAUSADO,
                                "adgroup_ids": [gid],
                            },
                            mutavel=True,
                        )
                        etapas_ok.append("pausar_grupo")
                    except ErroTikTokAds as exc:
                        return _erro_para_dict(
                            exc,
                            conta_id=self._conta_id,
                            id=cid,
                            campanha_id=cid,
                            parcial=True,
                            repeticao_automatica_permitida=False,
                            etapa_falha="pausar_grupo",
                            etapas_concluidas=etapas_ok,
                            pai_interrompido=True,
                            pausa_completa=False,
                            pausas_confirmadas=pausas_confirmadas,
                            filhos_pendentes=["grupo", "anuncio"],
                            detalhes_filhos_pendentes={
                                "grupo": f"falha:{exc.codigo_erro}",
                                "anuncio": "nao_executado",
                            },
                            status_atual={"campanha": st_camp, "grupo": "", "anuncio": ""},
                        )

                    try:
                        grps_pos = self._listar_paginado_get("adgroup/get/", filtering={"campaign_ids": [cid]})
                    except ErroTikTokAds as exc:
                        return _erro_para_dict(
                            exc,
                            conta_id=self._conta_id,
                            id=cid,
                            campanha_id=cid,
                            parcial=True,
                            repeticao_automatica_permitida=False,
                            etapa_falha="releitura_pos_pausa_grupo",
                            etapas_concluidas=etapas_ok,
                            pai_interrompido=True,
                            pausa_completa=False,
                            pausas_confirmadas=pausas_confirmadas,
                            filhos_pendentes=["grupo", "anuncio"],
                            detalhes_filhos_pendentes={
                                "grupo": f"falha_releitura:{exc.codigo_erro}",
                                "anuncio": "nao_executado",
                            },
                            status_atual={"campanha": st_camp, "grupo": "", "anuncio": ""},
                        )

                    grp_pos, _ = self._buscar_objeto_unico(grps_pos, "adgroup_id", gid)
                    if (
                        grp_pos is not None
                        and str(grp_pos.get("advertiser_id") or "").strip() == self._conta_id
                        and str(grp_pos.get("campaign_id") or "").strip() == cid
                    ):
                        st_grp = str(grp_pos.get("operation_status") or "").strip().upper()
                    if st_grp == STATUS_PAUSADO:
                        pausas_confirmadas.append("grupo")
                    else:
                        filhos_pendentes.append("grupo")
                        detalhes_filhos_pendentes["grupo"] = "pausa_nao_confirmada"

        # 3. Anúncio: só toca se estiver presente e tiver advertiser/campaign/adgroup exatos verificados
        if aid is None:
            filhos_pendentes.append("anuncio")
            detalhes_filhos_pendentes["anuncio"] = "ausente_no_recibo"
        elif gid is None:
            filhos_pendentes.append("anuncio")
            detalhes_filhos_pendentes["anuncio"] = "parentesco_nao_verificado"
        elif grupo_parentesco_divergente:
            filhos_pendentes.append("anuncio")
            detalhes_filhos_pendentes["anuncio"] = "parentesco_divergente"
        else:
            try:
                anuncios = self._listar_paginado_get("ad/get/", filtering={"campaign_ids": [cid]})
            except ErroTikTokAds as exc:
                filhos_pendentes.append("anuncio")
                detalhes_filhos_pendentes["anuncio"] = f"falha_consulta:{exc.codigo_erro}"
                return _erro_para_dict(
                    exc,
                    conta_id=self._conta_id,
                    id=cid,
                    campanha_id=cid,
                    parcial=True,
                    repeticao_automatica_permitida=False,
                    etapa_falha="consultar_anuncio",
                    etapas_concluidas=etapas_ok,
                    pai_interrompido=True,
                    pausa_completa=False,
                    pausas_confirmadas=pausas_confirmadas,
                    filhos_pendentes=filhos_pendentes,
                    detalhes_filhos_pendentes=detalhes_filhos_pendentes,
                    status_atual={"campanha": st_camp, "grupo": st_grp, "anuncio": ""},
                )

            anuncio_obj, motivo_ad = self._buscar_objeto_unico(anuncios, "ad_id", aid)
            if anuncio_obj is None:
                filhos_pendentes.append("anuncio")
                detalhes_filhos_pendentes["anuncio"] = motivo_ad or "ausente"
            else:
                adv_ad = str(anuncio_obj.get("advertiser_id") or "").strip()
                cid_ad = str(anuncio_obj.get("campaign_id") or "").strip()
                gid_ad = str(anuncio_obj.get("adgroup_id") or "").strip()
                if adv_ad != self._conta_id or cid_ad != cid or gid_ad != gid:
                    filhos_pendentes.append("anuncio")
                    detalhes_filhos_pendentes["anuncio"] = "parentesco_divergente"
                else:
                    try:
                        self._requisitar(
                            "POST",
                            "ad/status/update/",
                            json_body={
                                "advertiser_id": self._conta_id,
                                "operation_status": STATUS_PAUSADO,
                                "ad_ids": [aid],
                            },
                            mutavel=True,
                        )
                        etapas_ok.append("pausar_anuncio")
                    except ErroTikTokAds as exc:
                        filhos_pendentes.append("anuncio")
                        detalhes_filhos_pendentes["anuncio"] = f"falha:{exc.codigo_erro}"
                        return _erro_para_dict(
                            exc,
                            conta_id=self._conta_id,
                            id=cid,
                            campanha_id=cid,
                            parcial=True,
                            repeticao_automatica_permitida=False,
                            etapa_falha="pausar_anuncio",
                            etapas_concluidas=etapas_ok,
                            pai_interrompido=True,
                            pausa_completa=False,
                            pausas_confirmadas=pausas_confirmadas,
                            filhos_pendentes=filhos_pendentes,
                            detalhes_filhos_pendentes=detalhes_filhos_pendentes,
                            status_atual={"campanha": st_camp, "grupo": st_grp, "anuncio": ""},
                        )

                    try:
                        ads_pos = self._listar_paginado_get("ad/get/", filtering={"campaign_ids": [cid]})
                    except ErroTikTokAds as exc:
                        filhos_pendentes.append("anuncio")
                        detalhes_filhos_pendentes["anuncio"] = f"falha_releitura:{exc.codigo_erro}"
                        return _erro_para_dict(
                            exc,
                            conta_id=self._conta_id,
                            id=cid,
                            campanha_id=cid,
                            parcial=True,
                            repeticao_automatica_permitida=False,
                            etapa_falha="releitura_pos_pausa_anuncio",
                            etapas_concluidas=etapas_ok,
                            pai_interrompido=True,
                            pausa_completa=False,
                            pausas_confirmadas=pausas_confirmadas,
                            filhos_pendentes=filhos_pendentes,
                            detalhes_filhos_pendentes=detalhes_filhos_pendentes,
                            status_atual={"campanha": st_camp, "grupo": st_grp, "anuncio": ""},
                        )

                    ad_pos, _ = self._buscar_objeto_unico(ads_pos, "ad_id", aid)
                    if (
                        ad_pos is not None
                        and str(ad_pos.get("advertiser_id") or "").strip() == self._conta_id
                        and str(ad_pos.get("campaign_id") or "").strip() == cid
                        and str(ad_pos.get("adgroup_id") or "").strip() == gid
                    ):
                        st_ad = str(ad_pos.get("operation_status") or "").strip().upper()
                    if st_ad == STATUS_PAUSADO:
                        pausas_confirmadas.append("anuncio")
                    else:
                        filhos_pendentes.append("anuncio")
                        detalhes_filhos_pendentes["anuncio"] = "pausa_nao_confirmada"

        if filhos_pendentes or pausas_confirmadas != ["campanha", "grupo", "anuncio"]:
            motivos = set(detalhes_filhos_pendentes.values())
            if motivos == {"pausa_nao_confirmada"}:
                codigo_parcial = "pausa_nao_confirmada"
                erro_parcial = "Campanha pai interrompida (DISABLE), mas a releitura não confirmou todos os filhos em estado DISABLE."
            else:
                codigo_parcial = "pausa_parcial_filhos_pendentes"
                erro_parcial = (
                    "Campanha pai interrompida (DISABLE), porém há filhos pendentes "
                    "(ausentes, sem parentesco confirmado ou sem pausa confirmada)."
                )
            return {
                "ok": False,
                "conta_id": self._conta_id,
                "id": cid,
                "campanha_id": cid,
                "codigo_erro": codigo_parcial,
                "erro": erro_parcial,
                "parcial": True,
                "pai_interrompido": True,
                "pausa_completa": False,
                "pausas_confirmadas": pausas_confirmadas,
                "filhos_pendentes": filhos_pendentes,
                "detalhes_filhos_pendentes": detalhes_filhos_pendentes,
                "etapas_concluidas": etapas_ok,
                "status_atual": {"campanha": st_camp, "grupo": st_grp, "anuncio": st_ad},
            }

        return {
            "ok": True,
            "conta_id": self._conta_id,
            "id": cid,
            "campanha_id": cid,
            "adgroup_id": gid,
            "ad_id": aid,
            "status": STATUS_PAUSADO,
            "pai_interrompido": True,
            "pausa_completa": True,
            "pausas_confirmadas": pausas_confirmadas,
            "filhos_pendentes": [],
            "detalhes_filhos_pendentes": {},
            "status_atual": {"campanha": st_camp, "grupo": st_grp, "anuncio": st_ad},
        }

    def metricas(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Consulta métricas diárias da campanha via GET report/integrated/get/ filtrando exclusivamente por campaign_ids."""
        spec_norm, erros_local = self._validar_spec_local(spec)
        if spec_norm is None:
            return {
                "ok": False,
                "codigo_erro": "spec_invalido",
                "erro": erros_local[0] if erros_local else "Especificação inválida.",
                "erros_local": erros_local,
            }
        try:
            rec = self._validar_recibo(recibo)
            conta = self._consultar_conta()
            if not conta["brl"]:
                return {
                    "ok": False,
                    "id": rec["campanha_id"],
                    "codigo_erro": "moeda_nao_brl",
                    "erro": "Conta TikTok Ads não opera em moeda BRL.",
                }
            # Confirma pertencimento da campanha antes de consultar relatório
            campanhas = self._listar_paginado_get("campaign/get/", filtering={"campaign_ids": [rec["campanha_id"]]})
            if len(campanhas) != 1 or str(campanhas[0].get("campaign_id") or "").strip() != rec["campanha_id"]:
                return {
                    "ok": False,
                    "id": rec["campanha_id"],
                    "codigo_erro": "campanha_nao_encontrada",
                    "erro": "Campanha do recibo não encontrada na conta TikTok Ads.",
                }
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, conta_id=self._conta_id)

        cid = rec["campanha_id"]
        data_ini = dt.date.fromisoformat(spec_norm["inicio_data_utc"])
        data_fim = dt.date.fromisoformat(spec_norm["fim_data_utc"])

        # Particiona em janelas de até 30 dias (restrição oficial da API para stat_time_day)
        janelas: list[tuple[str, str]] = []
        cursor = data_ini
        while cursor <= data_fim:
            fim_janela = min(cursor + dt.timedelta(days=TIKTOK_MAX_DIAS_JANELA_RELATORIO - 1), data_fim)
            janelas.append((cursor.isoformat(), fim_janela.isoformat()))
            cursor = fim_janela + dt.timedelta(days=1)
            if len(janelas) > TIKTOK_MAX_JANELAS_METRICAS:
                return {
                    "ok": False,
                    "id": cid,
                    "codigo_erro": "periodo_muito_longo",
                    "erro": "Período de consulta de métricas excede o limite operacional seguro.",
                }

        diario: list[dict[str, Any]] = []
        gasto_total_dec = Decimal("0")
        impressoes_total = 0
        cliques_total = 0
        alcance_total = 0
        conversoes_total_dec = Decimal("0")

        try:
            for j_ini, j_fim in janelas:
                for pagina in range(1, TIKTOK_MAX_PAGINAS + 1):
                    dados, request_id = self._requisitar(
                        "GET",
                        "report/integrated/get/",
                        params={
                            "advertiser_id": self._conta_id,
                            "report_type": "BASIC",
                            "data_level": "AUCTION_CAMPAIGN",
                            "dimensions": ["campaign_id", "stat_time_day"],
                            "metrics": [
                                "campaign_name",
                                "spend",
                                "impressions",
                                "clicks",
                                "reach",
                                "conversion",
                                "ctr",
                                "cpc",
                                "cpm",
                            ],
                            "start_date": j_ini,
                            "end_date": j_fim,
                            "filtering": [
                                {
                                    "field_name": "campaign_ids",
                                    "filter_type": "IN",
                                    "filter_value": json.dumps([cid]),
                                }
                            ],
                            "page": pagina,
                            "page_size": 100,
                        },
                    )
                    lista = dados.get("list")
                    if not isinstance(lista, list):
                        raise ErroTikTokAds(
                            "Relatório da TikTok Marketing API sem lista válida.",
                            codigo_erro="resposta_invalida",
                            request_id=request_id,
                        )
                    for item in lista:
                        if not isinstance(item, Mapping):
                            raise ErroTikTokAds(
                                "Linha inválida no relatório da TikTok Marketing API.",
                                codigo_erro="resposta_invalida",
                                request_id=request_id,
                            )
                        dims = item.get("dimensions")
                        mets = item.get("metrics")
                        if not isinstance(dims, Mapping) or not isinstance(mets, Mapping):
                            raise ErroTikTokAds(
                                "Estrutura de dimensões/métricas inválida no relatório TikTok.",
                                codigo_erro="resposta_invalida",
                                request_id=request_id,
                            )
                        cid_row = str(dims.get("campaign_id") or "").strip()
                        if cid_row != cid:
                            raise ErroTikTokAds(
                                "Relatório retornou dados de campanha diferente da solicitada.",
                                codigo_erro="campanha_divergente",
                                request_id=request_id,
                            )
                        dia_raw = str(dims.get("stat_time_day") or "").strip()[:10]
                        if not _DATA_ISO_RE.fullmatch(dia_raw):
                            raise ErroTikTokAds(
                                "Data diária inválida no relatório da TikTok Marketing API.",
                                codigo_erro="resposta_invalida",
                                request_id=request_id,
                            )
                        gasto_dec = _parse_decimal_metrica(mets.get("spend"))
                        gasto_cent = int((gasto_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
                        imp = _parse_int_metrica(mets.get("impressions"))
                        clq = _parse_int_metrica(mets.get("clicks"))
                        alc = _parse_int_metrica(mets.get("reach"))
                        conv = _parse_decimal_metrica(mets.get("conversion"))

                        gasto_total_dec += gasto_dec
                        impressoes_total += imp
                        cliques_total += clq
                        alcance_total += alc
                        conversoes_total_dec += conv

                        diario.append(
                            {
                                "data": dia_raw,
                                "campanha_id": cid,
                                "gasto_centavos": gasto_cent,
                                "gasto_brl": float(gasto_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                                "impressoes": imp,
                                "cliques": clq,
                                "alcance": alc,
                                "conversoes": float(conv),
                            }
                        )

                    page_info = dados.get("page_info")
                    total_page = 1
                    if isinstance(page_info, Mapping):
                        tp = page_info.get("total_page")
                        if not isinstance(tp, bool) and isinstance(tp, int) and tp >= 1:
                            total_page = tp
                    if pagina >= total_page or not lista:
                        break
                else:
                    raise ErroTikTokAds(
                        "Limite seguro de paginação atingido no relatório da TikTok Marketing API.",
                        codigo_erro="paginacao_excedida",
                    )
        except ErroTikTokAds as exc:
            return _erro_para_dict(exc, id=cid, conta_id=self._conta_id)

        diario.sort(key=lambda r: r["data"])
        gasto_total_centavos = int(
            (gasto_total_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        ctr = round((cliques_total / impressoes_total) * 100.0, 4) if impressoes_total > 0 else 0.0
        cpc_centavos = int(
            (Decimal(gasto_total_centavos) / Decimal(cliques_total)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        ) if cliques_total > 0 else 0
        cpm_centavos = int(
            (Decimal(gasto_total_centavos) * Decimal(1000) / Decimal(impressoes_total)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        ) if impressoes_total > 0 else 0

        return {
            "ok": True,
            "id": cid,
            "conta_id": self._conta_id,
            "moeda": MOEDA_EXIGIDA,
            "periodo": {"inicio": data_ini.isoformat(), "fim": data_fim.isoformat()},
            "totais": {
                "gasto_centavos": gasto_total_centavos,
                "gasto_brl": float(gasto_total_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "impressoes": impressoes_total,
                "cliques": cliques_total,
                "alcance": alcance_total,
                "conversoes": float(conversoes_total_dec),
                "ctr": ctr,
                "cpc_centavos": cpc_centavos,
                "cpm_centavos": cpm_centavos,
            },
            "diario": diario,
            "sem_veiculacao": len(diario) == 0,
        }
