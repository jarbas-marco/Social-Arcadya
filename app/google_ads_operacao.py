"""Adaptador oficial da Google Ads API para gestão de campanhas Search responsivas (RSA).

Opera exclusivamente contra `https://googleads.googleapis.com/<GOOGLE_ADS_API_VERSION>`
(versão canônica pinada em `app.conectores.GOOGLE_ADS_API_VERSION`, atualmente `v26`)
e renova tokens OAuth 2.0 apenas em `https://oauth2.googleapis.com/token`.

Regras operacionais e de segurança (fail-closed):
- Autenticação pós-09/09/2026: developer tokens foram aposentados e o header `developer-token`
  nunca é exigido nem enviado (inclusive com credenciais antigas). O acesso segue o projeto
  Google Cloud dono do cliente OAuth 2.0 (níveis Test, Explorer, Basic, Standard).
- MCC (`login-customer-id`) é opcional e claramente separado do `conta_id` da conta anunciante.
- Sem alçada no adaptador (responsabilidade do core), mas com travas técnicas rígidas:
  - Apenas formato Search responsiva (`SEARCH` + `SEARCH_STANDARD` + `RESPONSIVE_SEARCH_AD`).
  - Apenas orçamento TOTAL nativo da Google Ads API (`CampaignBudget.period = CUSTOM_PERIOD`,
    `totalAmountMicros`, `explicitlyShared = false`, sem `amountMicros`). Orçamento médio
    diário (`DAILY` / `amountMicros`) é explicitamente recusado.
  - Janela obrigatória entre 3 e 90 dias inclusivos no fuso da conta, com granularidade diária
    (`00:00:00` no início e `23:59:59` no fim, exigência oficial do Google Ads para Search).
  - Apenas contas de produção reais ativas (`ENABLED`), moeda `BRL`, não-MCC (`manager = false`)
    e não-teste (`test_account = false`). Conta teste é rejeitada como prova de produção;
    verificar conta BRL real é consulta somente leitura e não testa permissão de gastar.
  - `validar(spec)` usa `googleAds:mutate` com `validateOnly = true` e `partialFailure = false`,
    sem criar nenhum recurso.
  - `publicar_pausada(spec)` cria orçamento, campanha, critérios, grupo, palavras-chave e
    anúncio RSA atomicamente via `googleAds:mutate` (`partialFailure = false`), todos em estado
    `PAUSED` (campanha, grupo e anúncio), com readback imediato obrigatório.
  - `ativar(spec, recibo)` recusa campanhas preexistentes sem recibo válido criado pela revisão
    do Social e só ativa após readback confirmar integralmente conta BRL, teto total nativo,
    período, estratégia, segmentação, grupo, palavras-chave e criativo idênticos ao aprovado.
  - Erros ambíguos ou conflitos em mutações retornam `ok=False`, `incerto=True` e
    `pode_repetir_criacao=False` sem jamais repetir criação automaticamente.
  - Transporte `requests` com timeouts explícitos, `allow_redirects=False`, allowlist estrita
    de domínios oficiais e sanitização de segredos em todos os erros.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests

from app.conectores import (
    GOOGLE_ADS_API_BASE_URL,
    GOOGLE_ADS_API_HOST,
    GOOGLE_ADS_API_VERSION,
    GOOGLE_TOKEN_URI,
    HttpRespConector,
)

GOOGLE_OAUTH_HOST = "oauth2.googleapis.com"
_HOSTS_OFICIAIS = frozenset({GOOGLE_ADS_API_HOST, GOOGLE_OAUTH_HOST})

TIMEOUT_PADRAO = 20.0
TIMEOUT_CONEXAO_PADRAO = 10.0
TIMEOUT_MAX = 60.0
MAX_RESPOSTA_BYTES = 10 * 1024 * 1024

ORCAMENTO_MIN_CENTAVOS = 500          # R$ 5,00 (piso operacional seguro)
ORCAMENTO_MAX_CENTAVOS = 50_000_000   # R$ 500.000,00 (teto operacional seguro)
MICROS_POR_CENTAVO = 10_000           # 1 BRL = 100 centavos = 1_000_000 micros

DURACAO_MIN_DIAS_TOTAL_SEARCH = 3
DURACAO_MAX_DIAS_TOTAL_SEARCH = 90

RSA_MIN_TITULOS = 3
RSA_MAX_TITULOS = 15
RSA_MAX_CHARS_TITULO = 30
RSA_MIN_DESCRICOES = 2
RSA_MAX_DESCRICOES = 4
RSA_MAX_CHARS_DESCRICAO = 90
RSA_MAX_CHARS_CAMINHO = 15

MAX_PALAVRAS_CHAVE = 50
MAX_PALAVRAS_NEGATIVAS = 100
MAX_CHARS_PALAVRA = 80
MAX_TERMOS_PALAVRA = 10

GEO_PADRAO_BRASIL = "2076"
IDIOMA_PADRAO_PT = "1014"

FORMATO_SUPORTADO = "search_responsiva"
RECIBO_ORIGEM = "social_arcadya_google_ads"
RECIBO_VERSAO = 1

ESTRATEGIAS_LANCE = frozenset({"manual_cpc", "maximizar_cliques", "maximizar_conversoes"})
_MAPA_CORRESPONDENCIA = {
    "EXACT": "EXACT",
    "PHRASE": "PHRASE",
    "BROAD": "BROAD",
    "EXATA": "EXACT",
    "FRASE": "PHRASE",
    "AMPLA": "BROAD",
}
_PIN_TITULO = frozenset({"HEADLINE_1", "HEADLINE_2", "HEADLINE_3"})
_PIN_DESCRICAO = frozenset({"DESCRIPTION_1", "DESCRIPTION_2"})

_MODOS_SOMENTE_LEITURA = frozenset({"leitura", "readonly", "read_only", "sync", "ro"})
_MODOS_ESCRITA = frozenset({"escrita", "write", "operacao", "gestao", "rw"})

_DETALHES_CHAVES_PERMITIDAS = frozenset(
    {
        "formato",
        "revisao_id",
        "grupo_nome",
        "estrategia_lance",
        "cpc_max_centavos",
        "cpa_alvo_centavos",
        "rede_parceiros_pesquisa",
        "locais_geo_ids",
        "idiomas_ids",
        "palavras_chave",
        "palavras_negativas",
        "anuncio",
        "titulos",
        "descricoes",
        "caminho1",
        "caminho2",
        "politica_ue",
        "orcamento_tipo",
    }
)
_DETALHES_CHAVES_DIARIO_PROIBIDAS = frozenset(
    {
        "amount_micros",
        "amountMicros",
        "orcamento_diario_centavos",
        "daily_budget",
        "daily_budget_centavos",
        "orcamento_diario",
    }
)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
_CONTA_ID_RE = re.compile(r"^[0-9]{10}$")
_NUM_ID_RE = re.compile(r"^[0-9]{1,24}$")
_GEO_OR_LANG_ID_RE = re.compile(r"^[0-9]{3,12}$")
_REVISAO_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{3,80}$")
_CAMINHO_RSA_RE = re.compile(r"^[A-Za-z0-9À-ÖØ-öø-ÿ._-]{1,15}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+\S+|ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9._-]+|"
    r"AIza[A-Za-z0-9_-]{15,}|-----BEGIN[^-]+-----|"
    r'"access_token"\s*:\s*"[^"]+"|'
    r'"refresh_token"\s*:\s*"[^"]+"|'
    r'"client_secret"\s*:\s*"[^"]+"|'
    r'"developer_token"\s*:\s*"[^"]+"|'
    r"(?:access_token|refresh_token|client_secret|developer[-_]token|authorization)\s*[:=]\s*(?:bearer\s+)?[^&\s\"',}]+)",
    re.IGNORECASE,
)

GoogleAdsTransportFn = Callable[
    [str, str, dict[str, str], bytes | None, float],
    HttpRespConector | tuple[int, bytes] | tuple[int, bytes, dict[str, str]],
]


class ErroGoogleAds(RuntimeError):
    """Erro interno estruturado e sanitizado do adaptador Google Ads."""

    def __init__(
        self,
        mensagem: str,
        *,
        codigo: str = "erro_google_ads",
        incerto: bool = False,
        codigo_http: int | None = None,
        erro_api: str = "",
        detalhes: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.incerto = bool(incerto)
        self.codigo_http = codigo_http
        self.erro_api = erro_api
        self.detalhes = dict(detalhes or {})


def sanitizar_erro_google_ads(msg: str | None, *, segredos: tuple[str, ...] = ()) -> str:
    """Remove qualquer token, segredo ou ruído excessivo de mensagens de erro."""
    if not msg:
        return "Falha na comunicação com a Google Ads API."
    texto = str(msg)
    for seg in segredos:
        if seg and len(seg) >= 4:
            texto = texto.replace(seg, "[CREDENTIAL_REDACTED]")
    texto = _SECRET_REDACT_RE.sub("[CREDENTIAL_REDACTED]", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto[:280] or "Falha na comunicação com a Google Ads API."


def normalizar_conta_id_google_ads(conta_id: str) -> str:
    """Normaliza e valida um Google Ads Customer ID oficial (10 dígitos sem hífen)."""
    if not isinstance(conta_id, str):
        raise ErroGoogleAds("Customer ID do Google Ads deve ser string.", codigo="conta_id_invalido")
    limpo = re.sub(r"[\s-]", "", conta_id.strip())
    if not _CONTA_ID_RE.fullmatch(limpo):
        raise ErroGoogleAds(
            "Customer ID do Google Ads inválido (exige exatamente 10 dígitos, ex.: 123-456-7890).",
            codigo="conta_id_invalido",
        )
    return limpo


def _validar_url_destino_https(url: Any) -> str:
    if not isinstance(url, str):
        raise ErroGoogleAds("URL de destino deve ser string HTTPS.", codigo="spec_invalido")
    bruta = url.strip()
    if not bruta or len(bruta) > 2048 or _CTRL_CHARS_RE.search(bruta) or any(c.isspace() for c in bruta):
        raise ErroGoogleAds("URL de destino inválida ou com caracteres proibidos.", codigo="spec_invalido")
    sp = urlsplit(bruta)
    if sp.scheme.lower() != "https":
        raise ErroGoogleAds("URL de destino exige esquema HTTPS obrigatório.", codigo="spec_invalido")
    if sp.username or sp.password:
        raise ErroGoogleAds("URL de destino não pode conter credenciais embutidas.", codigo="spec_invalido")
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host or host in ("localhost", "127.0.0.1", "::1"):
        raise ErroGoogleAds("URL de destino exige domínio público válido.", codigo="spec_invalido")
    if host.endswith((".local", ".localhost", ".internal", ".lan", ".home", ".arpa")):
        raise ErroGoogleAds("URL de destino não pode apontar para domínio local ou interno.", codigo="spec_invalido")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ErroGoogleAds("URL de destino não pode apontar para IP privado ou reservado.", codigo="spec_invalido")
        raise ErroGoogleAds("URL de destino deve usar domínio público, não endereço IP literal.", codigo="spec_invalido")
    except ValueError:
        pass
    if sp.port not in (None, 443):
        raise ErroGoogleAds("URL de destino exige porta HTTPS padrão (443).", codigo="spec_invalido")
    return bruta


def _validar_url_oficial(url: str, *, conta_id: str) -> str:
    sp = urlsplit(url)
    if sp.scheme.lower() != "https":
        raise ErroGoogleAds("Somente HTTPS é permitido para a Google Ads API.", codigo="url_nao_oficial")
    host = (sp.hostname or "").lower()
    if host not in _HOSTS_OFICIAIS:
        raise ErroGoogleAds("Destino bloqueado: domínio fora da allowlist oficial do Google.", codigo="url_nao_oficial")
    if sp.port not in (None, 443) or sp.username or sp.password or sp.fragment:
        raise ErroGoogleAds("URL oficial malformada ou com componentes proibidos.", codigo="url_nao_oficial")
    if sp.query:
        raise ErroGoogleAds("Query string não é permitida em chamadas da Google Ads API.", codigo="url_nao_oficial")
    path = sp.path or ""
    path_low = path.lower()
    if ".." in path or "%2e" in path_low or "%2f" in path_low or "\\" in path:
        raise ErroGoogleAds("Caminho de URL oficial inválido.", codigo="url_nao_oficial")
    if host == GOOGLE_OAUTH_HOST:
        if path != "/token":
            raise ErroGoogleAds("Endpoint OAuth2 Google não autorizado.", codigo="url_nao_oficial")
    else:
        esperado_prefix = f"/{GOOGLE_ADS_API_VERSION}/customers/{conta_id}/googleAds:"
        if path not in (f"{esperado_prefix}searchStream", f"{esperado_prefix}mutate"):
            raise ErroGoogleAds("Endpoint Google Ads fora da versão pinada ou da conta autorizada.", codigo="url_nao_oficial")
    return url


def _parse_iso_com_tz(valor: Any, campo: str) -> dt.datetime:
    if not isinstance(valor, str) or not valor.strip():
        raise ErroGoogleAds(f"Campo '{campo}' deve ser data/hora ISO-8601 com timezone explícito.", codigo="spec_invalido")
    bruto = valor.strip()
    if bruto.endswith(("Z", "z")):
        bruto = bruto[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(bruto)
    except ValueError as exc:
        raise ErroGoogleAds(f"Campo '{campo}' não é um ISO-8601 válido.", codigo="spec_invalido") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ErroGoogleAds(f"Campo '{campo}' exige timezone explícito (ex.: -03:00 ou Z).", codigo="spec_invalido")
    return parsed


def _texto_limpo(valor: Any, campo: str, *, min_len: int, max_len: int) -> str:
    if not isinstance(valor, str):
        raise ErroGoogleAds(f"Campo '{campo}' deve ser string.", codigo="spec_invalido")
    limpo = valor.strip()
    if len(limpo) < min_len or len(limpo) > max_len:
        raise ErroGoogleAds(
            f"Campo '{campo}' deve ter entre {min_len} e {max_len} caracteres.",
            codigo="spec_invalido",
        )
    if _CTRL_CHARS_RE.search(limpo):
        raise ErroGoogleAds(f"Campo '{campo}' contém caracteres de controle proibidos.", codigo="spec_invalido")
    return limpo


def _int_positivo(valor: Any, campo: str, *, minimo: int, maximo: int) -> int:
    if isinstance(valor, bool) or not isinstance(valor, int):
        raise ErroGoogleAds(f"Campo '{campo}' deve ser inteiro.", codigo="spec_invalido")
    if valor < minimo or valor > maximo:
        raise ErroGoogleAds(
            f"Campo '{campo}' fora da faixa segura ({minimo}..{maximo}).",
            codigo="spec_invalido",
        )
    return valor


def _normalizar_lista_ids(bruto: Any, campo: str, *, padrao: tuple[str, ...], maximo: int, prefixo: str) -> tuple[str, ...]:
    if bruto is None:
        itens = list(padrao)
    elif isinstance(bruto, (list, tuple)):
        itens = list(bruto)
    else:
        raise ErroGoogleAds(f"Campo 'detalhes.{campo}' deve ser uma lista de IDs numéricos.", codigo="spec_invalido")
    if not itens or len(itens) > maximo:
        raise ErroGoogleAds(f"Campo 'detalhes.{campo}' exige entre 1 e {maximo} itens.", codigo="spec_invalido")
    saida: list[str] = []
    vistos: set[str] = set()
    for item in itens:
        raw = str(item).strip()
        if raw.startswith(f"{prefixo}/"):
            raw = raw.removeprefix(f"{prefixo}/")
        if not _GEO_OR_LANG_ID_RE.fullmatch(raw):
            raise ErroGoogleAds(f"ID inválido em 'detalhes.{campo}': '{raw[:32]}'.", codigo="spec_invalido")
        if raw not in vistos:
            vistos.add(raw)
            saida.append(raw)
    return tuple(sorted(saida))


def _normalizar_palavras(bruto: Any, campo: str, *, minimo: int, maximo: int) -> tuple[dict[str, str], ...]:
    if bruto is None:
        if minimo == 0:
            return ()
        raise ErroGoogleAds(f"Campo 'detalhes.{campo}' é obrigatório.", codigo="spec_invalido")
    if not isinstance(bruto, (list, tuple)):
        raise ErroGoogleAds(f"Campo 'detalhes.{campo}' deve ser uma lista.", codigo="spec_invalido")
    if len(bruto) < minimo or len(bruto) > maximo:
        raise ErroGoogleAds(
            f"Campo 'detalhes.{campo}' exige entre {minimo} e {maximo} itens.",
            codigo="spec_invalido",
        )
    saida: list[dict[str, str]] = []
    vistos: set[tuple[str, str]] = set()
    for idx, item in enumerate(bruto):
        if isinstance(item, str):
            texto = _texto_limpo(item, f"detalhes.{campo}[{idx}]", min_len=1, max_len=MAX_CHARS_PALAVRA)
            match_raw = "EXACT"
        elif isinstance(item, Mapping):
            extras = set(item.keys()) - {"texto", "text", "correspondencia", "match_type", "matchType"}
            if extras:
                raise ErroGoogleAds(
                    f"Chaves desconhecidas em 'detalhes.{campo}[{idx}]': {', '.join(sorted(extras))}.",
                    codigo="spec_invalido",
                )
            texto = _texto_limpo(
                item.get("texto") if "texto" in item else item.get("text"),
                f"detalhes.{campo}[{idx}].texto",
                min_len=1,
                max_len=MAX_CHARS_PALAVRA,
            )
            match_raw = str(
                item.get("correspondencia")
                or item.get("match_type")
                or item.get("matchType")
                or "EXACT"
            ).strip().upper()
        else:
            raise ErroGoogleAds(f"Item inválido em 'detalhes.{campo}[{idx}]'.", codigo="spec_invalido")

        if len(texto.split()) > MAX_TERMOS_PALAVRA:
            raise ErroGoogleAds(
                f"Palavra-chave em 'detalhes.{campo}[{idx}]' excede {MAX_TERMOS_PALAVRA} termos.",
                codigo="spec_invalido",
            )
        match_type = _MAPA_CORRESPONDENCIA.get(match_raw)
        if not match_type:
            raise ErroGoogleAds(
                f"Correspondência inválida em 'detalhes.{campo}[{idx}]' (use EXACT, PHRASE ou BROAD).",
                codigo="spec_invalido",
            )
        chave = (texto.casefold(), match_type)
        if chave in vistos:
            raise ErroGoogleAds(f"Palavra-chave duplicada em 'detalhes.{campo}': '{texto}'.", codigo="spec_invalido")
        vistos.add(chave)
        saida.append({"texto": texto, "correspondencia": match_type})
    saida.sort(key=lambda x: (x["texto"].casefold(), x["correspondencia"]))
    return tuple(saida)


def _normalizar_ativos_rsa(
    bruto: Any,
    campo: str,
    *,
    minimo: int,
    maximo: int,
    max_chars: int,
    pins_validos: frozenset[str],
) -> tuple[dict[str, str], ...]:
    if not isinstance(bruto, (list, tuple)):
        raise ErroGoogleAds(f"Campo '{campo}' deve ser uma lista.", codigo="spec_invalido")
    if len(bruto) < minimo or len(bruto) > maximo:
        raise ErroGoogleAds(
            f"Campo '{campo}' exige entre {minimo} e {maximo} itens.",
            codigo="spec_invalido",
        )
    saida: list[dict[str, str]] = []
    vistos: set[str] = set()
    for idx, item in enumerate(bruto):
        pin = ""
        if isinstance(item, str):
            texto = _texto_limpo(item, f"{campo}[{idx}]", min_len=1, max_len=max_chars)
        elif isinstance(item, Mapping):
            extras = set(item.keys()) - {"texto", "text", "fixar", "pinned_field", "pinnedField"}
            if extras:
                raise ErroGoogleAds(
                    f"Chaves desconhecidas em '{campo}[{idx}]': {', '.join(sorted(extras))}.",
                    codigo="spec_invalido",
                )
            texto = _texto_limpo(
                item.get("texto") if "texto" in item else item.get("text"),
                f"{campo}[{idx}].texto",
                min_len=1,
                max_len=max_chars,
            )
            pin_raw = item.get("fixar") or item.get("pinned_field") or item.get("pinnedField") or ""
            if pin_raw:
                pin = str(pin_raw).strip().upper()
                if pin not in pins_validos:
                    raise ErroGoogleAds(
                        f"Posição fixada inválida em '{campo}[{idx}]': '{pin}'.",
                        codigo="spec_invalido",
                    )
        else:
            raise ErroGoogleAds(f"Item inválido em '{campo}[{idx}]'.", codigo="spec_invalido")
        chave = texto.casefold()
        if chave in vistos:
            raise ErroGoogleAds(f"Texto duplicado em '{campo}': '{texto}'.", codigo="spec_invalido")
        vistos.add(chave)
        registro = {"texto": texto}
        if pin:
            registro["fixar"] = pin
        saida.append(registro)
    return tuple(saida)


def _normalizar_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        raise ErroGoogleAds("Especificação 'spec' deve ser um dicionário.", codigo="spec_invalido")

    marca = str(spec.get("marca") or "").strip()
    if not _SLUG_RE.fullmatch(marca):
        raise ErroGoogleAds("Campo 'marca' deve ser um slug válido (a-z, 0-9 e hífen).", codigo="spec_invalido")
    nome = _texto_limpo(spec.get("nome"), "nome", min_len=3, max_len=128)
    url = _validar_url_destino_https(spec.get("url"))
    inicio_dt = _parse_iso_com_tz(spec.get("inicio"), "inicio")
    fim_dt = _parse_iso_com_tz(spec.get("fim"), "fim")
    if fim_dt <= inicio_dt:
        raise ErroGoogleAds("Campo 'fim' deve ser estritamente posterior a 'inicio'.", codigo="spec_invalido")
    teto_centavos = _int_positivo(
        spec.get("teto_centavos"),
        "teto_centavos",
        minimo=ORCAMENTO_MIN_CENTAVOS,
        maximo=ORCAMENTO_MAX_CENTAVOS,
    )

    detalhes = spec.get("detalhes")
    if not isinstance(detalhes, Mapping):
        raise ErroGoogleAds("Campo 'detalhes' é obrigatório e deve ser um dicionário.", codigo="spec_invalido")

    chaves_diario = sorted(set(detalhes.keys()) & _DETALHES_CHAVES_DIARIO_PROIBIDAS)
    if chaves_diario:
        raise ErroGoogleAds(
            "Orçamento médio diário é proibido: apenas teto TOTAL nativo (CUSTOM_PERIOD / totalAmountMicros) é aceito.",
            codigo="orcamento_diario_proibido",
        )
    chaves_estranhas = sorted(set(detalhes.keys()) - _DETALHES_CHAVES_PERMITIDAS)
    if chaves_estranhas:
        raise ErroGoogleAds(
            f"Campos não suportados em 'detalhes': {', '.join(chaves_estranhas)}.",
            codigo="spec_invalido",
        )

    formato = str(detalhes.get("formato") or FORMATO_SUPORTADO).strip().lower()
    if formato != FORMATO_SUPORTADO:
        raise ErroGoogleAds(
            f"Formato '{formato}' não suportado: este adaptador garante apenas Search responsiva ('{FORMATO_SUPORTADO}') com teto total nativo.",
            codigo="formato_nao_suportado",
        )

    orc_tipo = str(detalhes.get("orcamento_tipo") or "total").strip().lower()
    if orc_tipo != "total":
        raise ErroGoogleAds(
            "Orçamento médio diário não equivale a teto total; somente 'orcamento_tipo=\"total\"' é permitido.",
            codigo="orcamento_diario_proibido",
        )

    politica_ue = detalhes.get("politica_ue", False)
    if not isinstance(politica_ue, bool) or politica_ue:
        raise ErroGoogleAds(
            "Anúncios políticos na UE não são suportados por este adaptador.",
            codigo="politica_ue_nao_suportada",
        )

    revisao_id = ""
    if detalhes.get("revisao_id") is not None and str(detalhes.get("revisao_id")).strip() != "":
        revisao_id = str(detalhes["revisao_id"]).strip()
        if not _REVISAO_ID_RE.fullmatch(revisao_id):
            raise ErroGoogleAds("Campo 'detalhes.revisao_id' inválido.", codigo="spec_invalido")

    estrategia = str(detalhes.get("estrategia_lance") or "maximizar_cliques").strip().lower()
    if estrategia not in ESTRATEGIAS_LANCE:
        raise ErroGoogleAds(
            f"Estratégia de lance inválida: '{estrategia}'. Use uma de: {', '.join(sorted(ESTRATEGIAS_LANCE))}.",
            codigo="spec_invalido",
        )

    cpc_max_centavos: int | None = None
    if detalhes.get("cpc_max_centavos") is not None:
        cpc_max_centavos = _int_positivo(
            detalhes.get("cpc_max_centavos"),
            "detalhes.cpc_max_centavos",
            minimo=1,
            maximo=teto_centavos,
        )
    if estrategia == "manual_cpc" and cpc_max_centavos is None:
        raise ErroGoogleAds(
            "Estratégia 'manual_cpc' exige 'detalhes.cpc_max_centavos' explícito.",
            codigo="spec_invalido",
        )
    if estrategia == "maximizar_conversoes" and cpc_max_centavos is not None:
        raise ErroGoogleAds(
            "Campo 'cpc_max_centavos' não se aplica à estratégia 'maximizar_conversoes'.",
            codigo="spec_invalido",
        )

    cpa_alvo_centavos: int | None = None
    if detalhes.get("cpa_alvo_centavos") is not None:
        if estrategia != "maximizar_conversoes":
            raise ErroGoogleAds(
                "Campo 'cpa_alvo_centavos' só é permitido com estratégia 'maximizar_conversoes'.",
                codigo="spec_invalido",
            )
        cpa_alvo_centavos = _int_positivo(
            detalhes.get("cpa_alvo_centavos"),
            "detalhes.cpa_alvo_centavos",
            minimo=1,
            maximo=teto_centavos,
        )

    rede_parceiros = detalhes.get("rede_parceiros_pesquisa", False)
    if not isinstance(rede_parceiros, bool):
        raise ErroGoogleAds("Campo 'detalhes.rede_parceiros_pesquisa' deve ser booleano.", codigo="spec_invalido")

    grupo_nome_raw = detalhes.get("grupo_nome")
    if grupo_nome_raw is None or str(grupo_nome_raw).strip() == "":
        grupo_nome = f"{nome[:108]} - Grupo Principal"
    else:
        grupo_nome = _texto_limpo(grupo_nome_raw, "detalhes.grupo_nome", min_len=3, max_len=128)

    locais_geo_ids = _normalizar_lista_ids(
        detalhes.get("locais_geo_ids"),
        "locais_geo_ids",
        padrao=(GEO_PADRAO_BRASIL,),
        maximo=20,
        prefixo="geoTargetConstants",
    )
    idiomas_ids = _normalizar_lista_ids(
        detalhes.get("idiomas_ids"),
        "idiomas_ids",
        padrao=(IDIOMA_PADRAO_PT,),
        maximo=10,
        prefixo="languageConstants",
    )
    palavras_chave = _normalizar_palavras(
        detalhes.get("palavras_chave"),
        "palavras_chave",
        minimo=1,
        maximo=MAX_PALAVRAS_CHAVE,
    )
    palavras_negativas = _normalizar_palavras(
        detalhes.get("palavras_negativas"),
        "palavras_negativas",
        minimo=0,
        maximo=MAX_PALAVRAS_NEGATIVAS,
    )

    anuncio_raw = detalhes.get("anuncio")
    usa_topo = any(k in detalhes for k in ("titulos", "descricoes", "caminho1", "caminho2"))
    if anuncio_raw is not None and usa_topo:
        raise ErroGoogleAds(
            "Informe o anúncio RSA apenas em 'detalhes.anuncio' ou no topo de 'detalhes', nunca em ambos.",
            codigo="spec_invalido",
        )
    if anuncio_raw is not None:
        if not isinstance(anuncio_raw, Mapping):
            raise ErroGoogleAds("Campo 'detalhes.anuncio' deve ser um dicionário.", codigo="spec_invalido")
        extras_an = sorted(set(anuncio_raw.keys()) - {"titulos", "descricoes", "caminho1", "caminho2"})
        if extras_an:
            raise ErroGoogleAds(
                f"Campos desconhecidos em 'detalhes.anuncio': {', '.join(extras_an)}.",
                codigo="spec_invalido",
            )
        fonte_anuncio: Mapping[str, Any] = anuncio_raw
    else:
        fonte_anuncio = detalhes

    titulos = _normalizar_ativos_rsa(
        fonte_anuncio.get("titulos"),
        "detalhes.anuncio.titulos",
        minimo=RSA_MIN_TITULOS,
        maximo=RSA_MAX_TITULOS,
        max_chars=RSA_MAX_CHARS_TITULO,
        pins_validos=_PIN_TITULO,
    )
    descricoes = _normalizar_ativos_rsa(
        fonte_anuncio.get("descricoes"),
        "detalhes.anuncio.descricoes",
        minimo=RSA_MIN_DESCRICOES,
        maximo=RSA_MAX_DESCRICOES,
        max_chars=RSA_MAX_CHARS_DESCRICAO,
        pins_validos=_PIN_DESCRICAO,
    )
    caminho1 = ""
    if fonte_anuncio.get("caminho1") is not None and str(fonte_anuncio.get("caminho1")).strip() != "":
        caminho1 = str(fonte_anuncio["caminho1"]).strip()
        if not _CAMINHO_RSA_RE.fullmatch(caminho1):
            raise ErroGoogleAds("Campo 'caminho1' inválido (máximo 15 caracteres alfanuméricos/.-_).", codigo="spec_invalido")
    caminho2 = ""
    if fonte_anuncio.get("caminho2") is not None and str(fonte_anuncio.get("caminho2")).strip() != "":
        caminho2 = str(fonte_anuncio["caminho2"]).strip()
        if not _CAMINHO_RSA_RE.fullmatch(caminho2):
            raise ErroGoogleAds("Campo 'caminho2' inválido (máximo 15 caracteres alfanuméricos/.-_).", codigo="spec_invalido")
    if caminho2 and not caminho1:
        raise ErroGoogleAds("Campo 'caminho2' exige 'caminho1' preenchido.", codigo="spec_invalido")

    canonico = {
        "marca": marca,
        "nome": nome,
        "url": url,
        "inicio_utc": inicio_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "fim_utc": fim_dt.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "teto_centavos": teto_centavos,
        "teto_micros": teto_centavos * MICROS_POR_CENTAVO,
        "formato": formato,
        "revisao_id": revisao_id,
        "grupo_nome": grupo_nome,
        "estrategia_lance": estrategia,
        "cpc_max_centavos": cpc_max_centavos,
        "cpa_alvo_centavos": cpa_alvo_centavos,
        "rede_parceiros_pesquisa": rede_parceiros,
        "locais_geo_ids": list(locais_geo_ids),
        "idiomas_ids": list(idiomas_ids),
        "palavras_chave": list(palavras_chave),
        "palavras_negativas": list(palavras_negativas),
        "anuncio": {
            "titulos": list(titulos),
            "descricoes": list(descricoes),
            "caminho1": caminho1,
            "caminho2": caminho2,
        },
        "politica_ue": False,
    }
    spec_sha256 = hashlib.sha256(
        json.dumps(canonico, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        **canonico,
        "inicio_dt": inicio_dt,
        "fim_dt": fim_dt,
        "spec_sha256": spec_sha256,
    }


def _resolver_janela_no_fuso(
    spec_norm: dict[str, Any],
    *,
    fuso_conta: str,
    agora_ts: float,
    exigir_nao_expirada: bool = True,
) -> dict[str, Any]:
    try:
        tz = ZoneInfo(fuso_conta)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ErroGoogleAds(
            f"Fuso horário inválido retornado pela conta Google Ads: '{fuso_conta}'.",
            codigo="conta_inapta",
        ) from exc

    ini_local = spec_norm["inicio_dt"].astimezone(tz)
    fim_local = spec_norm["fim_dt"].astimezone(tz)
    agora_dt = dt.datetime.fromtimestamp(agora_ts, tz=dt.timezone.utc)
    if fim_local <= ini_local:
        raise ErroGoogleAds("Período inválido: 'fim' deve ser posterior a 'inicio'.", codigo="spec_invalido")
    if (ini_local.hour, ini_local.minute, ini_local.second, ini_local.microsecond) != (0, 0, 0, 0):
        raise ErroGoogleAds(
            "Campanhas Search na Google Ads API v26 exigem início com granularidade diária "
            "(00:00:00 no fuso horário da conta).",
            codigo="periodo_granularidade_invalida",
        )
    if (fim_local.hour, fim_local.minute, fim_local.second, fim_local.microsecond) != (23, 59, 59, 0):
        raise ErroGoogleAds(
            "Campanhas Search na Google Ads API v26 exigem fim com granularidade diária "
            "(23:59:59 no fuso horário da conta).",
            codigo="periodo_granularidade_invalida",
        )
    if exigir_nao_expirada and spec_norm["fim_dt"] <= agora_dt:
        raise ErroGoogleAds("Período já expirado: 'fim' está no passado.", codigo="periodo_expirado")

    dias_inclusivos = (fim_local.date() - ini_local.date()).days + 1
    if dias_inclusivos < DURACAO_MIN_DIAS_TOTAL_SEARCH or dias_inclusivos > DURACAO_MAX_DIAS_TOTAL_SEARCH:
        raise ErroGoogleAds(
            f"Google Ads Campaign Total Budgets (Search) só garante teto total nativo para janelas entre "
            f"{DURACAO_MIN_DIAS_TOTAL_SEARCH} e {DURACAO_MAX_DIAS_TOTAL_SEARCH} dias inclusivos "
            f"(solicitado: {dias_inclusivos} dias); orçamento médio diário não será usado como substituto.",
            codigo="periodo_fora_garantia_teto_total",
        )

    return {
        "fuso_conta": fuso_conta,
        "inicio_conta": ini_local.strftime("%Y-%m-%d %H:%M:%S"),
        "fim_conta": fim_local.strftime("%Y-%m-%d %H:%M:%S"),
        "data_inicio": ini_local.strftime("%Y-%m-%d"),
        "data_fim": fim_local.strftime("%Y-%m-%d"),
        "dias_inclusivos": dias_inclusivos,
    }


def _normalizar_campanha_id_estrito(campanha_id: Any) -> str:
    """Valida estritamente um ID numérico de campanha Google Ads."""
    if not isinstance(campanha_id, str):
        raise ErroGoogleAds("ID de campanha deve ser string numérica.", codigo="campanha_id_invalido")
    limpo = campanha_id.strip()
    if not _NUM_ID_RE.fullmatch(limpo):
        raise ErroGoogleAds("ID de campanha inválido (exige dígitos numéricos).", codigo="campanha_id_invalido")
    return limpo


def _extrair_recibo(recibo: Any) -> dict[str, Any]:
    if not isinstance(recibo, Mapping):
        raise ErroGoogleAds("Recibo de operação ausente ou inválido.", codigo="recibo_invalido_ou_preexistente")
    interno = recibo.get("recibo") if isinstance(recibo.get("recibo"), Mapping) else recibo
    return dict(interno)


def _extrair_id_de_resource_name(rn: str, tipo: str, conta_id: str) -> str:
    prefixo = f"customers/{conta_id}/{tipo}/"
    if not isinstance(rn, str) or not rn.startswith(prefixo):
        return ""
    resto = rn[len(prefixo):]
    if "/" in resto or not resto:
        return ""
    if tipo == "adGroupAds":
        # Formato oficial: customers/{cid}/adGroupAds/{ad_group_id}~{ad_id}
        if "~" not in resto:
            return ""
        ag_id, ad_id = resto.split("~", 1)
        if _NUM_ID_RE.fullmatch(ag_id) and _NUM_ID_RE.fullmatch(ad_id):
            return ad_id
        return ""
    if tipo in ("campaignCriteria", "adGroupCriteria"):
        if "~" not in resto:
            return ""
        pai_id, crit_id = resto.split("~", 1)
        if _NUM_ID_RE.fullmatch(pai_id) and _NUM_ID_RE.fullmatch(crit_id):
            return crit_id
        return ""
    return resto if _NUM_ID_RE.fullmatch(resto) else ""


def _pegar(d: Mapping[str, Any] | None, camel: str, snake: str, padrao: Any = None) -> Any:
    if not isinstance(d, Mapping):
        return padrao
    if camel in d:
        return d[camel]
    if snake in d:
        return d[snake]
    return padrao


def _as_int_opt(valor: Any) -> int | None:
    if valor is None or valor == "" or isinstance(valor, bool):
        return None
    try:
        return int(str(valor).strip())
    except ValueError:
        return None


def _iter_gaql_results(dados: Any) -> list[dict[str, Any]]:
    resultados: list[dict[str, Any]] = []
    blocos = dados if isinstance(dados, list) else ([dados] if isinstance(dados, dict) else [])
    for bloco in blocos:
        if isinstance(bloco, dict):
            for item in bloco.get("results") or []:
                if isinstance(item, dict):
                    resultados.append(item)
    return resultados


def _extrair_erro_google_ads(dados: Any, *, segredos: tuple[str, ...]) -> tuple[str, str]:
    """Extrai mensagem e código oficial enxutos de uma resposta de erro da Google Ads API."""
    err_obj: dict[str, Any] | None = None
    if isinstance(dados, list) and dados and isinstance(dados[0], dict):
        if isinstance(dados[0].get("error"), dict):
            err_obj = dados[0]["error"]
    elif isinstance(dados, dict):
        if isinstance(dados.get("error"), dict):
            err_obj = dados["error"]
        elif isinstance(dados.get("error"), str):
            desc = str(dados.get("error_description") or dados.get("error") or "")
            return sanitizar_erro_google_ads(desc, segredos=segredos), str(dados.get("error"))[:60]

    if not err_obj:
        return "", ""

    codigo_api = str(err_obj.get("status") or "")
    mensagens: list[str] = []
    for det in err_obj.get("details") or []:
        if not isinstance(det, dict):
            continue
        for ge in det.get("errors") or []:
            if not isinstance(ge, dict):
                continue
            ec = ge.get("errorCode")
            if isinstance(ec, dict) and ec:
                k, v = next(iter(ec.items()))
                codigo_api = f"{k}.{v}"
            m = str(ge.get("message") or "").strip()
            if m:
                mensagens.append(m)
            if len(mensagens) >= 2:
                break
        if len(mensagens) >= 2:
            break

    bruto = "; ".join(mensagens) if mensagens else str(err_obj.get("message") or codigo_api)
    return sanitizar_erro_google_ads(bruto, segredos=segredos), sanitizar_erro_google_ads(codigo_api, segredos=segredos)[:80]


class GoogleAdsOperacao:
    """Adaptador oficial para operação de campanhas Google Ads Search responsivas (v26)."""

    def __init__(
        self,
        credencial: dict[str, Any],
        conta_id: str,
        *,
        transport: GoogleAdsTransportFn | None = None,
        timeout: float = TIMEOUT_PADRAO,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(credencial, Mapping):
            raise ErroGoogleAds("Credencial Google Ads deve ser um dicionário.", codigo="credencial_invalida")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > TIMEOUT_MAX:
            raise ErroGoogleAds(f"Timeout inválido (esperado entre 0 e {TIMEOUT_MAX}s).", codigo="config_invalida")

        self.conta_id = normalizar_conta_id_google_ads(conta_id)
        self._timeout = float(timeout)
        self._clock = clock
        self._transport = transport

        client_id = str(credencial.get("client_id") or "").strip()
        client_secret = str(credencial.get("client_secret") or "").strip()
        refresh_token = str(credencial.get("refresh_token") or "").strip()
        if not (client_id and client_secret and refresh_token):
            raise ErroGoogleAds(
                "Credencial Google Ads incompleta (exige client_id, client_secret e refresh_token OAuth 2.0 do projeto Google Cloud).",
                codigo="credencial_invalida",
            )
        # Compatibilidade com credenciais antigas: se developer_token estiver presente,
        # nunca é exigido, armazenado para envio ou exibido; mantido apenas na redação defensiva.
        legacy_dev_token = str(credencial.get("developer_token") or "").strip()

        login_cid = ""
        raw_mcc = str(credencial.get("login_customer_id") or "").strip()
        if raw_mcc:
            login_cid = normalizar_conta_id_google_ads(raw_mcc)
            if login_cid == self.conta_id:
                raise ErroGoogleAds(
                    "login_customer_id (MCC) é opcional: omita para acesso direto ou informe uma conta "
                    "gerenciadora (MCC) diferente da conta anunciante (conta_id).",
                    codigo="credencial_invalida",
                )

        permite_escrita = True
        if credencial.get("somente_leitura") is True or credencial.get("permite_escrita") is False:
            permite_escrita = False
        for chave_modo in ("modo_acesso", "escopo_acesso", "perfil", "modo"):
            val_modo = credencial.get(chave_modo)
            if val_modo is not None and str(val_modo).strip() != "":
                m_norm = str(val_modo).strip().lower()
                if m_norm in _MODOS_SOMENTE_LEITURA:
                    permite_escrita = False
                elif m_norm not in _MODOS_ESCRITA:
                    raise ErroGoogleAds(
                        f"Perfil de acesso desconhecido na credencial: '{chave_modo}'.",
                        codigo="credencial_invalida",
                    )

        self.login_customer_id = login_cid
        self._permite_escrita = permite_escrita
        self._credencial = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "login_customer_id": login_cid,
        }
        self._segredos_legados: tuple[str, ...] = (legacy_dev_token,) if legacy_dev_token else ()
        self._access_token: str = ""
        self._access_token_expira_em: float = 0.0

    def __repr__(self) -> str:
        return (
            f"GoogleAdsOperacao(conta_id='{self.conta_id}', "
            f"acesso_via_mcc={bool(self.login_customer_id)}, "
            f"api_versao='{GOOGLE_ADS_API_VERSION}', "
            f"permite_escrita={self._permite_escrita})"
        )

    def _segredos_ativos(self) -> tuple[str, ...]:
        itens = [
            self._credencial["client_secret"],
            self._credencial["refresh_token"],
            *self._segredos_legados,
        ]
        if self._access_token:
            itens.append(self._access_token)
        return tuple(itens)

    def _sanitizar(self, msg: str | None) -> str:
        return sanitizar_erro_google_ads(msg, segredos=self._segredos_ativos())

    def _exigir_escrita(self) -> None:
        if not self._permite_escrita:
            raise ErroGoogleAds(
                "Credencial marcada como somente leitura: operações de escrita exigem credencial segregada de gestão.",
                codigo="credencial_sem_permissao_escrita",
            )

    def _executar_http(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        *,
        mutavel: bool = False,
    ) -> HttpRespConector:
        _validar_url_oficial(url, conta_id=self.conta_id)
        if self._transport is not None:
            try:
                bruto = self._transport(method.upper(), url, dict(headers), body, self._timeout)
            except Exception as exc:
                raise ErroGoogleAds(
                    self._sanitizar(f"Erro de transporte ao consultar API Google: {exc.__class__.__name__}"),
                    codigo="erro_ambiguo_mutacao" if mutavel else "erro_rede",
                    incerto=mutavel,
                ) from None
            if isinstance(bruto, HttpRespConector):
                resp = bruto
            elif isinstance(bruto, tuple) and len(bruto) == 2:
                resp = HttpRespConector(status_code=int(bruto[0]), body=bytes(bruto[1]), headers={})
            elif isinstance(bruto, tuple) and len(bruto) == 3:
                resp = HttpRespConector(
                    status_code=int(bruto[0]),
                    body=bytes(bruto[1]),
                    headers={str(k).lower(): str(v) for k, v in dict(bruto[2]).items()},
                )
            else:
                raise ErroGoogleAds(
                    "Resposta de transporte inválida.",
                    codigo="erro_ambiguo_mutacao" if mutavel else "erro_resposta",
                    incerto=mutavel,
                )
        else:
            timeout_tupla = (min(TIMEOUT_CONEXAO_PADRAO, self._timeout), self._timeout)
            try:
                r = requests.request(
                    method=method.upper(),
                    url=url,
                    headers=headers,
                    data=body,
                    timeout=timeout_tupla,
                    allow_redirects=False,
                )
                try:
                    conteudo = r.content[: MAX_RESPOSTA_BYTES + 1]
                    if len(conteudo) > MAX_RESPOSTA_BYTES:
                        raise ErroGoogleAds(
                            "Resposta da Google Ads API excedeu o limite seguro de tamanho.",
                            codigo="erro_ambiguo_mutacao" if mutavel else "resposta_grande_demais",
                            incerto=mutavel,
                            codigo_http=int(r.status_code),
                        )
                    hdrs = {k.lower(): v for k, v in r.headers.items()}
                    resp = HttpRespConector(status_code=int(r.status_code), body=conteudo, headers=hdrs)
                finally:
                    r.close()
            except ErroGoogleAds:
                raise
            except requests.Timeout:
                raise ErroGoogleAds(
                    "Timeout ao comunicar com a API oficial do Google.",
                    codigo="erro_ambiguo_mutacao" if mutavel else "timeout",
                    incerto=mutavel,
                ) from None
            except requests.RequestException as exc:
                raise ErroGoogleAds(
                    self._sanitizar(f"Erro de rede ao comunicar com a API oficial do Google ({exc.__class__.__name__})."),
                    codigo="erro_ambiguo_mutacao" if mutavel else "erro_rede",
                    incerto=mutavel,
                ) from None

        if 300 <= resp.status_code < 400:
            raise ErroGoogleAds(
                f"Redirecionamento HTTP {resp.status_code} bloqueado por segurança.",
                codigo="erro_ambiguo_mutacao" if mutavel else "redirecionamento_bloqueado",
                incerto=mutavel,
                codigo_http=resp.status_code,
            )
        return resp

    def _obter_access_token(self, *, forcar_renovacao: bool = False) -> str:
        agora = float(self._clock())
        if not forcar_renovacao and self._access_token and agora < (self._access_token_expira_em - 60.0):
            return self._access_token

        body = urlencode(
            {
                "client_id": self._credencial["client_id"],
                "client_secret": self._credencial["client_secret"],
                "refresh_token": self._credencial["refresh_token"],
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        resp = self._executar_http(
            "POST",
            GOOGLE_TOKEN_URI,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            body,
            mutavel=False,
        )
        try:
            dados = json.loads(resp.body.decode("utf-8", errors="replace")) if resp.body else {}
        except ValueError:
            raise ErroGoogleAds(
                f"Resposta OAuth2 Google inválida (HTTP {resp.status_code}).",
                codigo="erro_autenticacao",
                codigo_http=resp.status_code,
            ) from None

        if resp.status_code >= 400:
            msg_api, cod_api = _extrair_erro_google_ads(dados, segredos=self._segredos_ativos())
            sufixo = f" — {msg_api}" if msg_api else ""
            raise ErroGoogleAds(
                f"Falha na renovação OAuth 2.0 Google (HTTP {resp.status_code}){sufixo}",
                codigo="erro_autenticacao",
                codigo_http=resp.status_code,
                erro_api=cod_api,
            )

        tok = str(dados.get("access_token") or "").strip() if isinstance(dados, dict) else ""
        if not tok:
            raise ErroGoogleAds(
                "Google OAuth 2.0 não retornou access_token válido.",
                codigo="erro_autenticacao",
                codigo_http=resp.status_code,
            )
        expires_in = _as_int_opt(dados.get("expires_in")) if isinstance(dados, dict) else None
        ttl = max(120, min(3600, expires_in or 3600))
        self._access_token = tok
        self._access_token_expira_em = agora + float(ttl)
        return tok

    def _headers_ads(self, access_token: str) -> dict[str, str]:
        # Developer tokens foram aposentados em 09/09/2026: o header developer-token jamais é enviado.
        hdrs = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self._credencial["login_customer_id"]:
            hdrs["login-customer-id"] = self._credencial["login_customer_id"]
        return hdrs

    def _chamar_ads(
        self,
        acao: str,
        payload: dict[str, Any],
        *,
        mutavel: bool = False,
    ) -> Any:
        url = f"{GOOGLE_ADS_API_BASE_URL}/customers/{self.conta_id}/googleAds:{acao}"
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        tok = self._obter_access_token()
        resp = self._executar_http("POST", url, self._headers_ads(tok), body, mutavel=mutavel)
        if resp.status_code == 401 and not mutavel:
            # Em leitura pura, renova o token expirado uma única vez.
            tok = self._obter_access_token(forcar_renovacao=True)
            resp = self._executar_http("POST", url, self._headers_ads(tok), body, mutavel=False)
        elif resp.status_code == 401 and mutavel:
            self._access_token = ""
            self._access_token_expira_em = 0.0

        try:
            dados = json.loads(resp.body.decode("utf-8", errors="replace")) if resp.body else {}
        except ValueError:
            raise ErroGoogleAds(
                f"Google Ads API retornou resposta não-JSON (HTTP {resp.status_code}).",
                codigo="erro_ambiguo_mutacao" if mutavel else "resposta_invalida",
                incerto=mutavel,
                codigo_http=resp.status_code,
            ) from None

        if resp.status_code >= 400:
            msg_api, cod_api = _extrair_erro_google_ads(dados, segredos=self._segredos_ativos())
            ambiguo = mutavel and (
                resp.status_code in (408, 429, 500, 502, 503, 504)
                or any(k in cod_api.upper() for k in ("INTERNAL_ERROR", "TRANSIENT_ERROR", "CONCURRENT_MODIFICATION"))
            )
            conflito = mutavel and (
                resp.status_code == 409
                or any(k in cod_api.upper() for k in ("DUPLICATE_CAMPAIGN_NAME", "DUPLICATE_NAME", "CONCURRENT_MODIFICATION"))
            )
            codigo = (
                "erro_ambiguo_mutacao"
                if ambiguo
                else ("conflito_mutacao" if conflito else "erro_api_google_ads")
            )
            sufixo = f" — {msg_api}" if msg_api else ""
            raise ErroGoogleAds(
                self._sanitizar(f"Google Ads API recusou {acao} (HTTP {resp.status_code}){sufixo}"),
                codigo=codigo,
                incerto=ambiguo or conflito,
                codigo_http=resp.status_code,
                erro_api=cod_api,
            )
        return dados

    def _gaql(self, query: str) -> list[dict[str, Any]]:
        dados = self._chamar_ads("searchStream", {"query": query}, mutavel=False)
        return _iter_gaql_results(dados)

    def _consultar_conta_crua(self) -> dict[str, Any]:
        query = (
            "SELECT customer.id, customer.resource_name, customer.descriptive_name, "
            "customer.currency_code, customer.time_zone, customer.status, "
            "customer.manager, customer.test_account "
            "FROM customer LIMIT 1"
        )
        linhas = self._gaql(query)
        if not linhas:
            raise ErroGoogleAds(
                "A Google Ads API não retornou os dados da conta informada.",
                codigo="conta_nao_encontrada",
            )
        cust = linhas[0].get("customer") or {}
        if not isinstance(cust, Mapping):
            raise ErroGoogleAds("Objeto customer inválido retornado pela API.", codigo="resposta_invalida")
        cid = str(_pegar(cust, "id", "id", "") or "").strip()
        if cid != self.conta_id:
            raise ErroGoogleAds(
                "A conta retornada pela API não corresponde ao Customer ID configurado.",
                codigo="conta_divergente",
            )
        moeda = str(_pegar(cust, "currencyCode", "currency_code", "") or "").strip().upper()
        fuso = str(_pegar(cust, "timeZone", "time_zone", "") or "").strip()
        status = str(_pegar(cust, "status", "status", "") or "").strip().upper()
        manager = bool(_pegar(cust, "manager", "manager", False))
        conta_teste = bool(_pegar(cust, "testAccount", "test_account", False))
        nome = str(_pegar(cust, "descriptiveName", "descriptive_name", "") or "").strip()[:160]
        rn = str(_pegar(cust, "resourceName", "resource_name", f"customers/{cid}") or f"customers/{cid}").strip()
        if rn != f"customers/{self.conta_id}":
            raise ErroGoogleAds(
                "O resource_name da conta retornada pela API diverge do Customer ID configurado.",
                codigo="conta_divergente",
            )

        motivos: list[str] = []
        if status != "ENABLED":
            motivos.append(f"Conta Google Ads não está ativa (status='{status or 'DESCONHECIDO'}').")
        if moeda != "BRL":
            motivos.append(f"Conta Google Ads precisa operar em BRL (moeda atual='{moeda or 'DESCONHECIDA'}').")
        if manager:
            motivos.append("Conta informada é gerenciadora (MCC) e não pode veicular campanhas diretamente.")
        if conta_teste:
            motivos.append(
                "Conta Google Ads marcada como conta de teste (test_account=true): "
                "rejeitada como prova de conta BRL real de produção."
            )
        if not fuso:
            motivos.append("Fuso horário da conta ausente na resposta da API.")
        else:
            try:
                ZoneInfo(fuso)
            except (ZoneInfoNotFoundError, ValueError):
                motivos.append(f"Fuso horário da conta inválido: '{fuso}'.")

        return {
            "conta_id": cid,
            "login_customer_id": self.login_customer_id or None,
            "acesso_via_mcc": bool(self.login_customer_id),
            "resource_name": rn,
            "nome": nome,
            "moeda": moeda,
            "fuso_horario": fuso,
            "status": status,
            "manager": manager,
            "conta_teste": conta_teste,
            "conta_producao_real": len(motivos) == 0 and not conta_teste,
            "apta": len(motivos) == 0,
            "motivos_bloqueio": motivos,
        }

    def _montar_operacoes_criacao(
        self,
        spec_norm: dict[str, Any],
        janela: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        cid = self.conta_id
        tmp_budget = f"customers/{cid}/campaignBudgets/-1"
        tmp_campaign = f"customers/{cid}/campaigns/-2"
        tmp_ad_group = f"customers/{cid}/adGroups/-3"

        budget_name = f"Social Total {spec_norm['marca']} {spec_norm['spec_sha256'][:10]}"
        budget_create = {
            "resourceName": tmp_budget,
            "name": budget_name[:128],
            "period": "CUSTOM_PERIOD",
            "totalAmountMicros": str(spec_norm["teto_micros"]),
            "explicitlyShared": False,
            "deliveryMethod": "STANDARD",
        }

        campaign_create: dict[str, Any] = {
            "resourceName": tmp_campaign,
            "name": spec_norm["nome"],
            "advertisingChannelType": "SEARCH",
            "status": "PAUSED",
            "campaignBudget": tmp_budget,
            "startDateTime": janela["inicio_conta"],
            "endDateTime": janela["fim_conta"],
            "containsEuPoliticalAdvertising": "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING",
            "networkSettings": {
                "targetGoogleSearch": True,
                "targetSearchNetwork": bool(spec_norm["rede_parceiros_pesquisa"]),
                "targetContentNetwork": False,
                "targetPartnerSearchNetwork": False,
            },
        }
        estrategia = spec_norm["estrategia_lance"]
        if estrategia == "manual_cpc":
            campaign_create["manualCpc"] = {"enhancedCpcEnabled": False}
        elif estrategia == "maximizar_cliques":
            # Na Google Ads API (v26), Maximizar Cliques na Campaign usa o campo oficial `targetSpend`
            # (biddingStrategyType = TARGET_SPEND), com `cpcBidCeilingMicros` opcional.
            ts: dict[str, Any] = {}
            if spec_norm["cpc_max_centavos"] is not None:
                ts["cpcBidCeilingMicros"] = str(spec_norm["cpc_max_centavos"] * MICROS_POR_CENTAVO)
            campaign_create["targetSpend"] = ts
        elif estrategia == "maximizar_conversoes":
            mconv: dict[str, Any] = {}
            if spec_norm["cpa_alvo_centavos"] is not None:
                mconv["targetCpaMicros"] = str(spec_norm["cpa_alvo_centavos"] * MICROS_POR_CENTAVO)
            campaign_create["maximizeConversions"] = mconv

        ops: list[dict[str, Any]] = [
            {"campaignBudgetOperation": {"create": budget_create}},
            {"campaignOperation": {"create": campaign_create}},
        ]
        tipos_ops: list[str] = ["campaignBudgetResult", "campaignResult"]

        for geo_id in spec_norm["locais_geo_ids"]:
            ops.append(
                {
                    "campaignCriterionOperation": {
                        "create": {
                            "campaign": tmp_campaign,
                            "location": {"geoTargetConstant": f"geoTargetConstants/{geo_id}"},
                        }
                    }
                }
            )
            tipos_ops.append("campaignCriterionResult")

        for lang_id in spec_norm["idiomas_ids"]:
            ops.append(
                {
                    "campaignCriterionOperation": {
                        "create": {
                            "campaign": tmp_campaign,
                            "language": {"languageConstant": f"languageConstants/{lang_id}"},
                        }
                    }
                }
            )
            tipos_ops.append("campaignCriterionResult")

        for neg in spec_norm["palavras_negativas"]:
            ops.append(
                {
                    "campaignCriterionOperation": {
                        "create": {
                            "campaign": tmp_campaign,
                            "negative": True,
                            "keyword": {
                                "text": neg["texto"],
                                "matchType": neg["correspondencia"],
                            },
                        }
                    }
                }
            )
            tipos_ops.append("campaignCriterionResult")

        ad_group_create: dict[str, Any] = {
            "resourceName": tmp_ad_group,
            "name": spec_norm["grupo_nome"],
            "campaign": tmp_campaign,
            "type": "SEARCH_STANDARD",
            "status": "PAUSED",
        }
        if estrategia == "manual_cpc" and spec_norm["cpc_max_centavos"] is not None:
            ad_group_create["cpcBidMicros"] = str(spec_norm["cpc_max_centavos"] * MICROS_POR_CENTAVO)
        ops.append({"adGroupOperation": {"create": ad_group_create}})
        tipos_ops.append("adGroupResult")

        for kw in spec_norm["palavras_chave"]:
            ops.append(
                {
                    "adGroupCriterionOperation": {
                        "create": {
                            "adGroup": tmp_ad_group,
                            "status": "ENABLED",
                            "keyword": {
                                "text": kw["texto"],
                                "matchType": kw["correspondencia"],
                            },
                        }
                    }
                }
            )
            tipos_ops.append("adGroupCriterionResult")

        an = spec_norm["anuncio"]
        headlines_api = []
        for h in an["titulos"]:
            obj_h: dict[str, str] = {"text": h["texto"]}
            if h.get("fixar"):
                obj_h["pinnedField"] = h["fixar"]
            headlines_api.append(obj_h)
        descriptions_api = []
        for d in an["descricoes"]:
            obj_d: dict[str, str] = {"text": d["texto"]}
            if d.get("fixar"):
                obj_d["pinnedField"] = d["fixar"]
            descriptions_api.append(obj_d)
        rsa_api: dict[str, Any] = {
            "headlines": headlines_api,
            "descriptions": descriptions_api,
        }
        if an["caminho1"]:
            rsa_api["path1"] = an["caminho1"]
        if an["caminho2"]:
            rsa_api["path2"] = an["caminho2"]

        ops.append(
            {
                "adGroupAdOperation": {
                    "create": {
                        "adGroup": tmp_ad_group,
                        "status": "PAUSED",
                        "ad": {
                            "finalUrls": [spec_norm["url"]],
                            "responsiveSearchAd": rsa_api,
                        },
                    }
                }
            }
        )
        tipos_ops.append("adGroupAdResult")

        return ops, {"tipos_ops": tipos_ops, "budget_name": budget_name[:128]}

    def _ler_estado_remoto(self, campanha_id: str) -> dict[str, Any]:
        conta = self._consultar_conta_crua()

        q_camp = (
            "SELECT campaign.id, campaign.resource_name, campaign.name, campaign.status, "
            "campaign.serving_status, campaign.advertising_channel_type, "
            "campaign.start_date_time, campaign.end_date_time, "
            "campaign.contains_eu_political_advertising, campaign.bidding_strategy_type, "
            "campaign.manual_cpc.enhanced_cpc_enabled, "
            "campaign.target_spend.cpc_bid_ceiling_micros, "
            "campaign.maximize_conversions.target_cpa_micros, "
            "campaign.network_settings.target_google_search, "
            "campaign.network_settings.target_search_network, "
            "campaign.network_settings.target_content_network, "
            "campaign.network_settings.target_partner_search_network, "
            "campaign_budget.id, campaign_budget.resource_name, campaign_budget.name, "
            "campaign_budget.period, campaign_budget.total_amount_micros, "
            "campaign_budget.amount_micros, campaign_budget.explicitly_shared, "
            "campaign_budget.delivery_method, campaign_budget.status "
            f"FROM campaign WHERE campaign.id = {campanha_id} LIMIT 2"
        )
        rows_camp = self._gaql(q_camp)
        if not rows_camp:
            raise ErroGoogleAds(
                f"Campanha '{campanha_id}' não encontrada na conta '{self.conta_id}'.",
                codigo="campanha_nao_encontrada",
            )
        if len(rows_camp) > 1:
            raise ErroGoogleAds("API retornou múltiplas campanhas para o mesmo ID.", codigo="resposta_invalida")
        row0 = rows_camp[0]
        camp = row0.get("campaign") or {}
        bud = _pegar(row0, "campaignBudget", "campaign_budget", {}) or {}

        q_cc = (
            "SELECT campaign_criterion.resource_name, campaign_criterion.criterion_id, "
            "campaign_criterion.type, campaign_criterion.status, campaign_criterion.negative, "
            "campaign_criterion.location.geo_target_constant, "
            "campaign_criterion.language.language_constant, "
            "campaign_criterion.keyword.text, campaign_criterion.keyword.match_type "
            f"FROM campaign_criterion WHERE campaign.id = {campanha_id} "
            "AND campaign_criterion.status != 'REMOVED'"
        )
        rows_cc = self._gaql(q_cc)

        q_ag = (
            "SELECT ad_group.id, ad_group.resource_name, ad_group.name, ad_group.status, "
            "ad_group.type, ad_group.cpc_bid_micros "
            f"FROM ad_group WHERE campaign.id = {campanha_id} AND ad_group.status != 'REMOVED'"
        )
        rows_ag = self._gaql(q_ag)

        q_agc = (
            "SELECT ad_group_criterion.resource_name, ad_group_criterion.criterion_id, "
            "ad_group_criterion.ad_group, ad_group_criterion.status, ad_group_criterion.negative, "
            "ad_group_criterion.type, ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
            "ad_group_criterion.cpc_bid_micros, ad_group_criterion.effective_cpc_bid_micros, "
            "ad_group_criterion.effective_cpc_bid_source "
            f"FROM ad_group_criterion WHERE campaign.id = {campanha_id} "
            "AND ad_group_criterion.status != 'REMOVED'"
        )
        rows_agc = self._gaql(q_agc)

        q_ads = (
            "SELECT ad_group_ad.resource_name, ad_group_ad.ad_group, ad_group_ad.status, "
            "ad_group_ad.policy_summary.approval_status, ad_group_ad.ad.id, ad_group_ad.ad.type, "
            "ad_group_ad.ad.final_urls, ad_group_ad.ad.responsive_search_ad.headlines, "
            "ad_group_ad.ad.responsive_search_ad.descriptions, "
            "ad_group_ad.ad.responsive_search_ad.path1, ad_group_ad.ad.responsive_search_ad.path2 "
            f"FROM ad_group_ad WHERE campaign.id = {campanha_id} AND ad_group_ad.status != 'REMOVED'"
        )
        rows_ads = self._gaql(q_ads)

        return {
            "conta": conta,
            "campanha": camp,
            "orcamento": bud,
            "criterios_campanha": [_pegar(r, "campaignCriterion", "campaign_criterion", {}) or {} for r in rows_cc],
            "grupos": [_pegar(r, "adGroup", "ad_group", {}) or {} for r in rows_ag],
            "criterios_grupo": [_pegar(r, "adGroupCriterion", "ad_group_criterion", {}) or {} for r in rows_agc],
            "anuncios": [_pegar(r, "adGroupAd", "ad_group_ad", {}) or {} for r in rows_ads],
        }

    def _avaliar_conformidade(
        self,
        spec_norm: dict[str, Any],
        recibo_d: dict[str, Any],
        estado: dict[str, Any],
        *,
        exigir_nao_expirada: bool,
    ) -> dict[str, Any]:
        divergencias: list[str] = []
        conta = estado["conta"]
        camp = estado["campanha"]
        bud = estado["orcamento"]
        criterios_camp = estado["criterios_campanha"]
        grupos = estado["grupos"]
        criterios_grupo = estado["criterios_grupo"]
        anuncios = estado["anuncios"]

        # 1. Prova de origem do recibo (impede ativar campanha preexistente ou de outra revisão)
        if recibo_d.get("criado_pelo_social") is not True or recibo_d.get("origem") != RECIBO_ORIGEM:
            divergencias.append("Recibo não comprova que a campanha foi criada pela revisão do Social.")
        if str(recibo_d.get("conta_id") or "") != self.conta_id:
            divergencias.append("Recibo pertence a outra conta Google Ads.")
        if str(recibo_d.get("marca") or "") != spec_norm["marca"]:
            divergencias.append("Marca no recibo diverge do spec aprovado.")
        if str(recibo_d.get("revisao_id") or "") != spec_norm["revisao_id"]:
            divergencias.append("Revisão no recibo diverge do spec aprovado.")
        if str(recibo_d.get("spec_sha256") or "") != spec_norm["spec_sha256"]:
            divergencias.append("Especificação atual diverge do hash aprovado no recibo.")

        # 2. Conta BRL ativa e não-MCC
        if not conta["apta"]:
            divergencias.extend(conta["motivos_bloqueio"])

        # 3. Janela no fuso da conta
        janela: dict[str, Any] | None = None
        if conta["fuso_horario"]:
            try:
                janela = _resolver_janela_no_fuso(
                    spec_norm,
                    fuso_conta=conta["fuso_horario"],
                    agora_ts=float(self._clock()),
                    exigir_nao_expirada=exigir_nao_expirada,
                )
            except ErroGoogleAds as exc:
                divergencias.append(str(exc))

        # 4. Campanha
        camp_id_api = str(_pegar(camp, "id", "id", "") or "").strip()
        camp_rn_api = str(_pegar(camp, "resourceName", "resource_name", "") or "").strip()
        camp_nome = str(_pegar(camp, "name", "name", "") or "").strip()
        camp_status = str(_pegar(camp, "status", "status", "") or "").strip().upper()
        serving_status = str(_pegar(camp, "servingStatus", "serving_status", "") or "").strip().upper()
        canal = str(_pegar(camp, "advertisingChannelType", "advertising_channel_type", "") or "").strip().upper()
        start_dt_api = str(_pegar(camp, "startDateTime", "start_date_time", "") or "").strip()
        end_dt_api = str(_pegar(camp, "endDateTime", "end_date_time", "") or "").strip()
        eu_pol = str(_pegar(camp, "containsEuPoliticalAdvertising", "contains_eu_political_advertising", "") or "").strip().upper()
        bid_type = str(_pegar(camp, "biddingStrategyType", "bidding_strategy_type", "") or "").strip().upper()

        if camp_id_api != str(recibo_d.get("campanha_id") or ""):
            divergencias.append("ID da campanha na API diverge do recibo.")
        if camp_rn_api != str(recibo_d.get("campanha_resource_name") or ""):
            divergencias.append("Resource name da campanha na API diverge do recibo.")
        if camp_status == "REMOVED":
            divergencias.append("Campanha está REMOVED na conta Google Ads.")
        if camp_nome != spec_norm["nome"]:
            divergencias.append("Nome da campanha na API diverge do spec aprovado.")
        if canal != "SEARCH":
            divergencias.append(f"Canal da campanha na API não é SEARCH ('{canal}').")
        if eu_pol != "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING":
            divergencias.append("Declaração de publicidade política UE da campanha diverge do aprovado.")
        if janela is not None:
            if start_dt_api != janela["inicio_conta"]:
                divergencias.append(
                    f"Data/hora de início na API ('{start_dt_api}') diverge do aprovado ('{janela['inicio_conta']}')."
                )
            if end_dt_api != janela["fim_conta"]:
                divergencias.append(
                    f"Data/hora de fim na API ('{end_dt_api}') diverge do aprovado ('{janela['fim_conta']}')."
                )

        net = _pegar(camp, "networkSettings", "network_settings", {}) or {}
        if not isinstance(net, Mapping):
            divergencias.append("Configuração de redes (networkSettings) ausente na resposta da API.")
        else:
            if _pegar(net, "targetGoogleSearch", "target_google_search") is not True:
                divergencias.append("Rede Google Search não está habilitada na campanha.")
            if bool(_pegar(net, "targetSearchNetwork", "target_search_network", False)) != spec_norm["rede_parceiros_pesquisa"]:
                divergencias.append("Configuração de parceiros de pesquisa diverge do spec aprovado.")
            if bool(_pegar(net, "targetContentNetwork", "target_content_network", False)):
                divergencias.append("Rede de Display (targetContentNetwork) está habilitada indevidamente.")
            if bool(_pegar(net, "targetPartnerSearchNetwork", "target_partner_search_network", False)):
                divergencias.append("Rede partner search está habilitada indevidamente.")

        # Estratégia de lance
        est = spec_norm["estrategia_lance"]
        if est == "manual_cpc":
            if bid_type and bid_type != "MANUAL_CPC":
                divergencias.append(f"Estratégia de lance na API ('{bid_type}') diverge de MANUAL_CPC.")
            mcpc = _pegar(camp, "manualCpc", "manual_cpc")
            if isinstance(mcpc, Mapping) and bool(_pegar(mcpc, "enhancedCpcEnabled", "enhanced_cpc_enabled", False)):
                divergencias.append("CPC otimizado (enhancedCpcEnabled) está ativo indevidamente.")
        elif est == "maximizar_cliques":
            if bid_type and bid_type != "TARGET_SPEND":
                divergencias.append(f"Estratégia de lance na API ('{bid_type}') diverge de TARGET_SPEND (Maximizar Cliques).")
            ts_api = _pegar(camp, "targetSpend", "target_spend") or {}
            ceil_api = _as_int_opt(_pegar(ts_api, "cpcBidCeilingMicros", "cpc_bid_ceiling_micros"))
            ceil_esp = (
                spec_norm["cpc_max_centavos"] * MICROS_POR_CENTAVO
                if spec_norm["cpc_max_centavos"] is not None
                else None
            )
            if ceil_api != ceil_esp:
                divergencias.append("Teto de CPC em Maximizar Cliques (targetSpend) diverge do spec aprovado.")
        elif est == "maximizar_conversoes":
            if bid_type and bid_type != "MAXIMIZE_CONVERSIONS":
                divergencias.append(f"Estratégia de lance na API ('{bid_type}') diverge de MAXIMIZE_CONVERSIONS.")
            mconv_api = _pegar(camp, "maximizeConversions", "maximize_conversions") or {}
            cpa_api = _as_int_opt(_pegar(mconv_api, "targetCpaMicros", "target_cpa_micros"))
            cpa_esp = (
                spec_norm["cpa_alvo_centavos"] * MICROS_POR_CENTAVO
                if spec_norm["cpa_alvo_centavos"] is not None
                else None
            )
            if cpa_api != cpa_esp:
                divergencias.append("CPA alvo em Maximizar Conversões diverge do spec aprovado.")

        # 5. Orçamento TOTAL nativo (trava financeira crítica)
        bud_id = str(_pegar(bud, "id", "id", "") or "").strip()
        bud_rn = str(_pegar(bud, "resourceName", "resource_name", "") or "").strip()
        bud_period = str(_pegar(bud, "period", "period", "") or "").strip().upper()
        bud_total_micros = _as_int_opt(_pegar(bud, "totalAmountMicros", "total_amount_micros"))
        bud_daily_micros = _as_int_opt(_pegar(bud, "amountMicros", "amount_micros"))
        bud_shared = _pegar(bud, "explicitlyShared", "explicitly_shared")
        bud_delivery = str(_pegar(bud, "deliveryMethod", "delivery_method", "") or "").strip().upper()
        bud_status = str(_pegar(bud, "status", "status", "") or "").strip().upper()

        if bud_id != str(recibo_d.get("orcamento_id") or ""):
            divergencias.append("ID do orçamento da campanha diverge do recibo.")
        if bud_rn != str(recibo_d.get("orcamento_resource_name") or ""):
            divergencias.append("Resource name do orçamento da campanha diverge do recibo.")
        if bud_status == "REMOVED":
            divergencias.append("Orçamento da campanha está REMOVED.")
        if bud_period != "CUSTOM_PERIOD":
            divergencias.append(
                f"Orçamento da campanha não é teto TOTAL nativo (period='{bud_period or 'AUSENTE'}'); "
                "orçamento médio diário não equivale a teto total."
            )
        if bud_daily_micros is not None and bud_daily_micros > 0:
            divergencias.append(
                "Campanha possui amountMicros (orçamento médio diário) preenchido; teto total nativo não garantido."
            )
        if bud_total_micros != spec_norm["teto_micros"]:
            divergencias.append(
                f"Teto total nativo na API ({bud_total_micros}) diverge do aprovado ({spec_norm['teto_micros']} micros)."
            )
        if bud_shared is not False:
            divergencias.append("Orçamento compartilhado (explicitlyShared != false) não é permitido.")
        if bud_delivery and bud_delivery != "STANDARD":
            divergencias.append(f"Método de entrega do orçamento diverge de STANDARD ('{bud_delivery}').")

        # 6. Critérios da campanha (locais, idiomas e negativas exatos)
        rns_cc_esp = sorted(str(x) for x in (recibo_d.get("criterios_campanha") or []))
        rns_cc_api = sorted(str(_pegar(c, "resourceName", "resource_name", "") or "") for c in criterios_camp)
        if rns_cc_api != rns_cc_esp:
            divergencias.append("Lista de critérios da campanha na API diverge dos IDs criados no recibo.")

        locais_api: list[str] = []
        idiomas_api: list[str] = []
        negativas_api: list[dict[str, str]] = []
        for cc in criterios_camp:
            cc_status = str(_pegar(cc, "status", "status", "ENABLED") or "ENABLED").strip().upper()
            if cc_status != "ENABLED":
                divergencias.append("Critério de campanha não está ENABLED.")
            neg = bool(_pegar(cc, "negative", "negative", False))
            loc_obj = _pegar(cc, "location", "location")
            lang_obj = _pegar(cc, "language", "language")
            kw_obj = _pegar(cc, "keyword", "keyword")
            if isinstance(loc_obj, Mapping) and _pegar(loc_obj, "geoTargetConstant", "geo_target_constant"):
                if neg:
                    divergencias.append("Exclusão geográfica inesperada detectada na campanha.")
                loc_val = str(_pegar(loc_obj, "geoTargetConstant", "geo_target_constant")).removeprefix("geoTargetConstants/")
                locais_api.append(loc_val)
            elif isinstance(lang_obj, Mapping) and _pegar(lang_obj, "languageConstant", "language_constant"):
                if neg:
                    divergencias.append("Exclusão de idioma inesperada detectada na campanha.")
                lang_val = str(_pegar(lang_obj, "languageConstant", "language_constant")).removeprefix("languageConstants/")
                idiomas_api.append(lang_val)
            elif isinstance(kw_obj, Mapping) and _pegar(kw_obj, "text", "text") is not None:
                if not neg:
                    divergencias.append("Critério de palavra-chave positiva inesperado no nível de campanha.")
                negativas_api.append(
                    {
                        "texto": str(_pegar(kw_obj, "text", "text") or "").strip(),
                        "correspondencia": str(_pegar(kw_obj, "matchType", "match_type") or "").strip().upper(),
                    }
                )
            else:
                divergencias.append("Critério de segmentação inesperado detectado na campanha.")

        if sorted(locais_api) != sorted(spec_norm["locais_geo_ids"]):
            divergencias.append("Segmentação geográfica (locais_geo_ids) na API diverge do spec aprovado.")
        if sorted(idiomas_api) != sorted(spec_norm["idiomas_ids"]):
            divergencias.append("Segmentação de idiomas (idiomas_ids) na API diverge do spec aprovado.")
        neg_api_ord = sorted(negativas_api, key=lambda x: (x["texto"].casefold(), x["correspondencia"]))
        neg_esp_ord = sorted(spec_norm["palavras_negativas"], key=lambda x: (x["texto"].casefold(), x["correspondencia"]))
        if [(x["texto"].casefold(), x["correspondencia"]) for x in neg_api_ord] != [
            (x["texto"].casefold(), x["correspondencia"]) for x in neg_esp_ord
        ]:
            divergencias.append("Palavras-chave negativas da campanha divergem do spec aprovado.")

        # 7. Grupo de anúncios único
        grupo_status = ""
        grupo_rn_api = ""
        if len(grupos) != 1:
            divergencias.append(f"Esperado exatamente 1 grupo de anúncios ativo/pausado; encontrado {len(grupos)}.")
        else:
            ag = grupos[0]
            ag_id = str(_pegar(ag, "id", "id", "") or "").strip()
            grupo_rn_api = str(_pegar(ag, "resourceName", "resource_name", "") or "").strip()
            ag_nome = str(_pegar(ag, "name", "name", "") or "").strip()
            ag_tipo = str(_pegar(ag, "type", "type", "") or "").strip().upper()
            grupo_status = str(_pegar(ag, "status", "status", "") or "").strip().upper()
            if ag_id != str(recibo_d.get("grupo_id") or ""):
                divergencias.append("ID do grupo de anúncios diverge do recibo.")
            if grupo_rn_api != str(recibo_d.get("grupo_resource_name") or ""):
                divergencias.append("Resource name do grupo de anúncios diverge do recibo.")
            if ag_nome != spec_norm["grupo_nome"]:
                divergencias.append("Nome do grupo de anúncios diverge do spec aprovado.")
            if ag_tipo != "SEARCH_STANDARD":
                divergencias.append(f"Tipo do grupo de anúncios diverge de SEARCH_STANDARD ('{ag_tipo}').")
            if est == "manual_cpc":
                cpc_ag = _as_int_opt(_pegar(ag, "cpcBidMicros", "cpc_bid_micros"))
                if cpc_ag != spec_norm["cpc_max_centavos"] * MICROS_POR_CENTAVO:
                    divergencias.append("Lance CPC do grupo de anúncios diverge do spec aprovado.")

        # 8. Palavras-chave do grupo
        rns_agc_esp = sorted(str(x) for x in (recibo_d.get("criterios_grupo") or []))
        rns_agc_api = sorted(str(_pegar(c, "resourceName", "resource_name", "") or "") for c in criterios_grupo)
        if rns_agc_api != rns_agc_esp:
            divergencias.append("Lista de palavras-chave na API diverge dos IDs criados no recibo.")

        cpc_aprovado_micros = (
            spec_norm["cpc_max_centavos"] * MICROS_POR_CENTAVO
            if est == "manual_cpc" and spec_norm["cpc_max_centavos"] is not None
            else None
        )

        kws_api: list[dict[str, str]] = []
        for agc in criterios_grupo:
            if str(_pegar(agc, "adGroup", "ad_group", "") or "").strip() != str(recibo_d.get("grupo_resource_name") or ""):
                divergencias.append("Critério de palavra-chave vinculado a grupo divergente.")
            if bool(_pegar(agc, "negative", "negative", False)):
                divergencias.append("Critério negativo inesperado no grupo de anúncios.")
            if str(_pegar(agc, "status", "status", "") or "").strip().upper() != "ENABLED":
                divergencias.append("Palavra-chave do grupo não está ENABLED.")
            kw_obj = _pegar(agc, "keyword", "keyword")
            if not isinstance(kw_obj, Mapping):
                divergencias.append("Critério inesperado (não palavra-chave) detectado no grupo de anúncios.")
                continue
            kw_texto = str(_pegar(kw_obj, "text", "text") or "").strip()
            kw_match = str(_pegar(kw_obj, "matchType", "match_type") or "").strip().upper()
            kws_api.append(
                {
                    "texto": kw_texto,
                    "correspondencia": kw_match,
                }
            )
            if est == "manual_cpc" and cpc_aprovado_micros is not None:
                kw_cpc_raw = _pegar(agc, "cpcBidMicros", "cpc_bid_micros")
                kw_eff_raw = _pegar(agc, "effectiveCpcBidMicros", "effective_cpc_bid_micros")
                kw_cpc = _as_int_opt(kw_cpc_raw)
                kw_eff = _as_int_opt(kw_eff_raw)

                if kw_cpc_raw is not None and str(kw_cpc_raw).strip() != "":
                    if kw_cpc is None or kw_cpc < 0:
                        divergencias.append(
                            f"Lance CPC explícito (cpc_bid_micros) inválido na palavra-chave '{kw_texto}'."
                        )
                    elif kw_cpc > cpc_aprovado_micros:
                        divergencias.append(
                            f"Lance CPC da palavra-chave '{kw_texto}' (override cpc_bid_micros={kw_cpc}) "
                            f"excede o CPC máximo aprovado ({cpc_aprovado_micros} micros)."
                        )

                if kw_eff_raw is None or str(kw_eff_raw).strip() == "":
                    divergencias.append(
                        f"Lance CPC efetivo (effective_cpc_bid_micros) ausente na palavra-chave '{kw_texto}' em manual_cpc."
                    )
                elif kw_eff is None or kw_eff <= 0:
                    divergencias.append(
                        f"Lance CPC efetivo (effective_cpc_bid_micros) inválido na palavra-chave '{kw_texto}' em manual_cpc."
                    )
                elif kw_eff > cpc_aprovado_micros:
                    divergencias.append(
                        f"Lance CPC efetivo da palavra-chave '{kw_texto}' (effective_cpc_bid_micros={kw_eff}) "
                        f"excede o CPC máximo aprovado ({cpc_aprovado_micros} micros)."
                    )
        kws_api_ord = sorted(kws_api, key=lambda x: (x["texto"].casefold(), x["correspondencia"]))
        kws_esp_ord = sorted(spec_norm["palavras_chave"], key=lambda x: (x["texto"].casefold(), x["correspondencia"]))
        if [(x["texto"].casefold(), x["correspondencia"]) for x in kws_api_ord] != [
            (x["texto"].casefold(), x["correspondencia"]) for x in kws_esp_ord
        ]:
            divergencias.append("Palavras-chave do grupo na API divergem do spec aprovado.")

        # 9. Anúncio RSA único e idêntico ao aprovado
        anuncio_status = ""
        anuncio_rn_api = ""
        aprovacao_politica = ""
        if len(anuncios) != 1:
            divergencias.append(f"Esperado exatamente 1 anúncio RSA na campanha; encontrado {len(anuncios)}.")
        else:
            aga = anuncios[0]
            anuncio_rn_api = str(_pegar(aga, "resourceName", "resource_name", "") or "").strip()
            anuncio_status = str(_pegar(aga, "status", "status", "") or "").strip().upper()
            ad_group_ref = str(_pegar(aga, "adGroup", "ad_group", "") or "").strip()
            pol_sum = _pegar(aga, "policySummary", "policy_summary", {}) or {}
            aprovacao_politica = str(_pegar(pol_sum, "approvalStatus", "approval_status", "") or "").strip().upper()
            ad_obj = _pegar(aga, "ad", "ad", {}) or {}
            ad_id_api = str(_pegar(ad_obj, "id", "id", "") or "").strip()
            ad_type = str(_pegar(ad_obj, "type", "type", "") or "").strip().upper()
            final_urls = [str(u).strip() for u in (_pegar(ad_obj, "finalUrls", "final_urls", []) or [])]
            rsa = _pegar(ad_obj, "responsiveSearchAd", "responsive_search_ad", {}) or {}

            if anuncio_rn_api != str(recibo_d.get("anuncio_resource_name") or ""):
                divergencias.append("Resource name do anúncio RSA diverge do recibo.")
            if ad_id_api != str(recibo_d.get("anuncio_id") or ""):
                divergencias.append("ID do anúncio RSA diverge do recibo.")
            if ad_group_ref != str(recibo_d.get("grupo_resource_name") or ""):
                divergencias.append("Anúncio RSA não pertence ao grupo aprovado.")
            if ad_type != "RESPONSIVE_SEARCH_AD":
                divergencias.append(f"Tipo do anúncio na API diverge de RESPONSIVE_SEARCH_AD ('{ad_type}').")
            if final_urls != [spec_norm["url"]]:
                divergencias.append("URL final do anúncio RSA diverge do spec aprovado.")

            def _norm_ativos_api(lista: Any) -> list[tuple[str, str]]:
                out: list[tuple[str, str]] = []
                for it in lista or []:
                    if not isinstance(it, Mapping):
                        continue
                    t = str(_pegar(it, "text", "text", "") or "").strip()
                    p = str(_pegar(it, "pinnedField", "pinned_field", "") or "").strip().upper()
                    if p in ("UNSPECIFIED", "UNKNOWN"):
                        p = ""
                    out.append((t, p))
                return sorted(out)

            esp_an = spec_norm["anuncio"]
            h_api = _norm_ativos_api(_pegar(rsa, "headlines", "headlines"))
            h_esp = sorted((x["texto"], x.get("fixar", "")) for x in esp_an["titulos"])
            if h_api != h_esp:
                divergencias.append("Títulos do anúncio RSA na API divergem do spec aprovado.")

            d_api = _norm_ativos_api(_pegar(rsa, "descriptions", "descriptions"))
            d_esp = sorted((x["texto"], x.get("fixar", "")) for x in esp_an["descricoes"])
            if d_api != d_esp:
                divergencias.append("Descrições do anúncio RSA na API divergem do spec aprovado.")

            p1_api = str(_pegar(rsa, "path1", "path1", "") or "").strip()
            p2_api = str(_pegar(rsa, "path2", "path2", "") or "").strip()
            if p1_api != esp_an["caminho1"] or p2_api != esp_an["caminho2"]:
                divergencias.append("Caminhos de exibição (path1/path2) do anúncio RSA divergem do spec aprovado.")

        return {
            "conforme": len(divergencias) == 0,
            "divergencias": divergencias,
            "status": camp_status,
            "serving_status": serving_status,
            "grupo_status": grupo_status,
            "anuncio_status": anuncio_status,
            "aprovacao_politica": aprovacao_politica,
            "campanha_resource_name": camp_rn_api,
            "grupo_resource_name": grupo_rn_api,
            "anuncio_resource_name": anuncio_rn_api,
            "conta": conta,
            "campanha": {
                "id": camp_id_api,
                "resource_name": camp_rn_api,
                "nome": camp_nome,
                "status": camp_status,
                "serving_status": serving_status,
                "canal": canal,
                "inicio_conta": start_dt_api,
                "fim_conta": end_dt_api,
                "politica_ue": eu_pol,
                "estrategia_lance": bid_type,
            },
            "orcamento": {
                "id": bud_id,
                "resource_name": bud_rn,
                "periodo": bud_period,
                "total_amount_micros": bud_total_micros,
                "amount_micros": bud_daily_micros,
                "explicitly_shared": bud_shared,
                "delivery_method": bud_delivery,
                "status": bud_status,
            },
            "totais_recursos": {
                "criterios_campanha": len(criterios_camp),
                "grupos": len(grupos),
                "criterios_grupo": len(criterios_grupo),
                "anuncios": len(anuncios),
            },
        }

    def _ler_campanha_pai_confirmada(self, camp_id: str) -> dict[str, Any]:
        """Consulta somente leitura confirmando cliente exato (conta_id) e campanha pai exata."""
        conta = self._consultar_conta_crua()
        q_pai = (
            "SELECT campaign.id, campaign.resource_name, campaign.name, "
            "campaign.status, campaign.serving_status "
            f"FROM campaign WHERE campaign.id = {camp_id} LIMIT 2"
        )
        rows = self._gaql(q_pai)
        if not rows:
            raise ErroGoogleAds(
                f"Campanha '{camp_id}' não encontrada na conta '{self.conta_id}'.",
                codigo="campanha_nao_encontrada",
            )
        if len(rows) > 1:
            raise ErroGoogleAds(
                "API retornou múltiplas campanhas para o mesmo ID.",
                codigo="resposta_invalida",
            )
        row0 = rows[0]
        cust_row = row0.get("customer")
        if isinstance(cust_row, Mapping):
            cid_row = str(_pegar(cust_row, "id", "id", "") or "").strip()
            crn_row = str(_pegar(cust_row, "resourceName", "resource_name", "") or "").strip()
            if (cid_row and cid_row != self.conta_id) or (crn_row and crn_row != f"customers/{self.conta_id}"):
                raise ErroGoogleAds(
                    "Cliente retornado na consulta da campanha diverge da conta configurada.",
                    codigo="conta_divergente",
                )
        camp = row0.get("campaign")
        if not isinstance(camp, Mapping):
            raise ErroGoogleAds("Objeto campaign inválido retornado pela API.", codigo="resposta_invalida")
        esperado_rn = f"customers/{self.conta_id}/campaigns/{camp_id}"
        camp_id_api = str(_pegar(camp, "id", "id", "") or "").strip()
        camp_rn_api = str(_pegar(camp, "resourceName", "resource_name", "") or "").strip()
        if camp_id_api != camp_id or camp_rn_api != esperado_rn:
            raise ErroGoogleAds(
                "Entidade campanha pai retornada pela API diverge do cliente ou ID solicitado.",
                codigo="entidade_divergente",
            )
        status_api = str(_pegar(camp, "status", "status", "") or "").strip().upper()
        if not status_api:
            raise ErroGoogleAds(
                "Status da campanha pai ausente na resposta da API.",
                codigo="resposta_invalida",
            )
        return {
            "conta_id": conta["conta_id"],
            "id": camp_id_api,
            "resource_name": camp_rn_api,
            "nome": str(_pegar(camp, "name", "name", "") or "").strip()[:160],
            "status": status_api,
            "serving_status": str(_pegar(camp, "servingStatus", "serving_status", "") or "").strip().upper(),
        }

    # --- Métodos públicos do contrato ---

    def inspecionar_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        """Inspeção estrita somente leitura da campanha pai para conciliação de criação parcial.

        Confirma o cliente (conta_id) e a entidade exata da campanha pai sem executar mutações.
        Retorna `{ok, conta_id, id, status, ...}`.
        """
        camp_id = ""
        try:
            camp_id = _normalizar_campanha_id_estrito(campanha_id)
            pai = self._ler_campanha_pai_confirmada(camp_id)
            return {
                "ok": True,
                "conta_id": self.conta_id,
                "id": pai["id"],
                "status": pai["status"],
                "resource_name": pai["resource_name"],
                "nome": pai["nome"],
                "serving_status": pai["serving_status"],
                "somente_leitura": True,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "conta_id": self.conta_id,
                "id": camp_id,
                "status": "",
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "somente_leitura": True,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def conter_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        """Contenção estrita da campanha pai para conciliação de criação parcial ou falha pós-ativação.

        Confirma cliente (conta_id) e entidade exata, envia apenas PAUSED na campanha pai confirmada
        (se ainda não estiver PAUSED) e confirma por releitura. Nunca ativa nem altera filhos.
        Retorna `{ok, conta_id, id, status, ...}`.
        """
        camp_id = ""
        try:
            if isinstance(campanha_id, str) and _NUM_ID_RE.fullmatch(campanha_id.strip()):
                camp_id = campanha_id.strip()
            self._exigir_escrita()
            camp_id = _normalizar_campanha_id_estrito(campanha_id)
            pai = self._ler_campanha_pai_confirmada(camp_id)
            if pai["status"] == "PAUSED":
                return {
                    "ok": True,
                    "conta_id": self.conta_id,
                    "id": pai["id"],
                    "status": "PAUSED",
                    "resource_name": pai["resource_name"],
                    "ja_pausada": True,
                    "contida": True,
                    "pendente_contencao": False,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }
            if pai["status"] == "REMOVED":
                return {
                    "ok": False,
                    "conta_id": self.conta_id,
                    "id": pai["id"],
                    "status": "REMOVED",
                    "resource_name": pai["resource_name"],
                    "codigo": "campanha_removida",
                    "erro": "Campanha pai está REMOVED e não pode ser pausada.",
                    "ja_pausada": False,
                    "contida": False,
                    "pendente_contencao": False,
                    "incerto": False,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            erro_mutacao: ErroGoogleAds | None = None
            try:
                dados = self._chamar_ads(
                    "mutate",
                    {
                        "mutateOperations": [
                            {
                                "campaignOperation": {
                                    "update": {
                                        "resourceName": pai["resource_name"],
                                        "status": "PAUSED",
                                    },
                                    "updateMask": "status",
                                }
                            }
                        ],
                        "partialFailure": False,
                        "validateOnly": False,
                    },
                    mutavel=True,
                )
                if not isinstance(dados, Mapping) or dados.get("partialFailureError"):
                    erro_mutacao = ErroGoogleAds(
                        "Resposta anômala ao pausar campanha pai para contenção.",
                        codigo="erro_ambiguo_mutacao",
                        incerto=True,
                    )
            except ErroGoogleAds as exc_mut:
                erro_mutacao = exc_mut

            if erro_mutacao is not None and not erro_mutacao.incerto:
                return {
                    "ok": False,
                    "conta_id": self.conta_id,
                    "id": pai["id"],
                    "status": pai["status"],
                    "resource_name": pai["resource_name"],
                    "codigo": erro_mutacao.codigo,
                    "erro": self._sanitizar(
                        f"Contenção pendente: pausa da campanha pai recusada ({erro_mutacao})."
                    ),
                    "ja_pausada": False,
                    "contida": False,
                    "pendente_contencao": True,
                    "incerto": False,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            try:
                pos = self._ler_campanha_pai_confirmada(camp_id)
            except ErroGoogleAds as exc_pos:
                return {
                    "ok": False,
                    "conta_id": self.conta_id,
                    "id": pai["id"],
                    "status": "",
                    "resource_name": pai["resource_name"],
                    "codigo": "contencao_nao_confirmada",
                    "erro": self._sanitizar(
                        f"Contenção pendente: releitura pós-pausa da campanha pai falhou ({exc_pos})."
                    ),
                    "ja_pausada": False,
                    "contida": False,
                    "pendente_contencao": True,
                    "incerto": True,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            if pos["status"] != "PAUSED":
                return {
                    "ok": False,
                    "conta_id": self.conta_id,
                    "id": pos["id"],
                    "status": pos["status"],
                    "resource_name": pos["resource_name"],
                    "codigo": "contencao_nao_confirmada",
                    "erro": (
                        f"Contenção pendente: releitura da campanha pai retornou status "
                        f"'{pos['status']}' (esperado PAUSED)."
                    ),
                    "ja_pausada": False,
                    "contida": False,
                    "pendente_contencao": True,
                    "incerto": True,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            return {
                "ok": True,
                "conta_id": self.conta_id,
                "id": pos["id"],
                "status": "PAUSED",
                "resource_name": pos["resource_name"],
                "ja_pausada": False,
                "contida": True,
                "pendente_contencao": False,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }
        except ErroGoogleAds as exc:
            pendente = exc.codigo not in ("credencial_sem_permissao_escrita", "campanha_id_invalido")
            return {
                "ok": False,
                "conta_id": self.conta_id,
                "id": camp_id,
                "status": "",
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "ja_pausada": False,
                "contida": False,
                "pendente_contencao": pendente,
                "incerto": exc.incerto,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def verificar_conta(self) -> dict[str, Any]:
        """Consulta a conta em modo somente leitura e confirma BRL real de produção (rejeita conta teste).

        Nota operacional: verificar conta BRL real apenas valida metadados da conta via GAQL;
        não testa permissão de gastar, billing ativo nem nível de acesso para mutações.
        """
        try:
            conta = self._consultar_conta_crua()
            if not conta["apta"]:
                return {
                    "ok": False,
                    "codigo": "conta_inapta",
                    "erro": "; ".join(conta["motivos_bloqueio"]),
                    "api_versao": GOOGLE_ADS_API_VERSION,
                    "somente_leitura": True,
                    "comprova_permissao_gastar": False,
                    **conta,
                }
            return {
                "ok": True,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "somente_leitura": True,
                "comprova_permissao_gastar": False,
                **conta,
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "motivo_conta": (exc.erro_api.split(".")[-1] if exc.erro_api.split(".")[-1] in {
                    "CUSTOMER_NOT_ENABLED", "USER_PERMISSION_DENIED", "CUSTOMER_NOT_FOUND",
                    "PERMISSION_DENIED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "SERVICE_DISABLED",
                } else ""),
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def validar(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Valida spec localmente, checa conta BRL ativa e executa dry-run com validateOnly=true."""
        try:
            spec_norm = _normalizar_spec(spec)
            conta = self._consultar_conta_crua()
            if not conta["apta"]:
                return {
                    "ok": False,
                    "codigo": "conta_inapta",
                    "erro": "; ".join(conta["motivos_bloqueio"]),
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }
            janela = _resolver_janela_no_fuso(
                spec_norm,
                fuso_conta=conta["fuso_horario"],
                agora_ts=float(self._clock()),
                exigir_nao_expirada=True,
            )
            ops, _meta = self._montar_operacoes_criacao(spec_norm, janela)
            dados = self._chamar_ads(
                "mutate",
                {
                    "mutateOperations": ops,
                    "partialFailure": False,
                    "validateOnly": True,
                },
                mutavel=False,
            )
            if not isinstance(dados, Mapping):
                raise ErroGoogleAds("Resposta inválida de validateOnly na Google Ads API.", codigo="resposta_invalida")
            if dados.get("partialFailureError"):
                raise ErroGoogleAds("Google Ads API retornou partialFailureError durante validateOnly.", codigo="validacao_recusada")
            respostas_mut = dados.get("mutateOperationResponses") or []
            if respostas_mut:
                raise ErroGoogleAds(
                    "Resposta anômala: validateOnly retornou recursos mutados inesperadamente.",
                    codigo="validacao_anomala",
                )
            return {
                "ok": True,
                "validado_remotamente": True,
                "validate_only": True,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "fuso_conta": janela["fuso_conta"],
                "inicio_conta": janela["inicio_conta"],
                "fim_conta": janela["fim_conta"],
                "dias_inclusivos": janela["dias_inclusivos"],
                "teto_centavos": spec_norm["teto_centavos"],
                "teto_micros": spec_norm["teto_micros"],
                "spec_sha256": spec_norm["spec_sha256"],
                "operacoes_validadas": len(ops),
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def publicar_pausada(self, spec: dict[str, Any]) -> dict[str, Any]:
        """Cria campanha Search responsiva atomicamente em PAUSED com teto total nativo e readback."""
        try:
            self._exigir_escrita()
            spec_norm = _normalizar_spec(spec)
            conta = self._consultar_conta_crua()
            if not conta["apta"]:
                return {
                    "ok": False,
                    "codigo": "conta_inapta",
                    "erro": "; ".join(conta["motivos_bloqueio"]),
                    "incerto": False,
                    "pode_repetir_criacao": False,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }
            janela = _resolver_janela_no_fuso(
                spec_norm,
                fuso_conta=conta["fuso_horario"],
                agora_ts=float(self._clock()),
                exigir_nao_expirada=True,
            )
            ops, meta = self._montar_operacoes_criacao(spec_norm, janela)
            dados = self._chamar_ads(
                "mutate",
                {
                    "mutateOperations": ops,
                    "partialFailure": False,
                    "validateOnly": False,
                },
                mutavel=True,
            )
            if not isinstance(dados, Mapping) or dados.get("partialFailureError"):
                raise ErroGoogleAds(
                    "Mutação atômica retornou resposta inesperada ou falha parcial.",
                    codigo="erro_ambiguo_mutacao",
                    incerto=True,
                )
            respostas = dados.get("mutateOperationResponses")
            tipos_esp = meta["tipos_ops"]
            if not isinstance(respostas, list) or len(respostas) != len(tipos_esp):
                raise ErroGoogleAds(
                    "Quantidade de resultados em mutateOperationResponses diverge das operações enviadas.",
                    codigo="erro_ambiguo_mutacao",
                    incerto=True,
                )

            budget_rn = ""
            campaign_rn = ""
            ad_group_rn = ""
            ad_group_ad_rn = ""
            cc_rns: list[str] = []
            agc_rns: list[str] = []

            for item, chave_esp in zip(respostas, tipos_esp):
                if not isinstance(item, Mapping) or not isinstance(item.get(chave_esp), Mapping):
                    raise ErroGoogleAds(
                        f"Resultado esperado '{chave_esp}' ausente na resposta da mutação atômica.",
                        codigo="erro_ambiguo_mutacao",
                        incerto=True,
                    )
                rn = str(_pegar(item[chave_esp], "resourceName", "resource_name", "") or "").strip()
                if not rn or "/-" in rn:
                    raise ErroGoogleAds(
                        "API não retornou resourceName definitivo na mutação atômica.",
                        codigo="erro_ambiguo_mutacao",
                        incerto=True,
                    )
                if chave_esp == "campaignBudgetResult":
                    budget_rn = rn
                elif chave_esp == "campaignResult":
                    campaign_rn = rn
                elif chave_esp == "campaignCriterionResult":
                    cc_rns.append(rn)
                elif chave_esp == "adGroupResult":
                    ad_group_rn = rn
                elif chave_esp == "adGroupCriterionResult":
                    agc_rns.append(rn)
                elif chave_esp == "adGroupAdResult":
                    ad_group_ad_rn = rn

            budget_id = _extrair_id_de_resource_name(budget_rn, "campaignBudgets", self.conta_id)
            campaign_id = _extrair_id_de_resource_name(campaign_rn, "campaigns", self.conta_id)
            ad_group_id = _extrair_id_de_resource_name(ad_group_rn, "adGroups", self.conta_id)
            ad_id = _extrair_id_de_resource_name(ad_group_ad_rn, "adGroupAds", self.conta_id)
            if not (budget_id and campaign_id and ad_group_id and ad_id):
                raise ErroGoogleAds(
                    "IDs definitivos inválidos retornados após mutação atômica.",
                    codigo="erro_ambiguo_mutacao",
                    incerto=True,
                )

            recibo = {
                "versao": RECIBO_VERSAO,
                "origem": RECIBO_ORIGEM,
                "criado_pelo_social": True,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "conta_id": self.conta_id,
                "marca": spec_norm["marca"],
                "revisao_id": spec_norm["revisao_id"],
                "spec_sha256": spec_norm["spec_sha256"],
                "campanha_id": campaign_id,
                "campanha_resource_name": campaign_rn,
                "orcamento_id": budget_id,
                "orcamento_resource_name": budget_rn,
                "grupo_id": ad_group_id,
                "grupo_resource_name": ad_group_rn,
                "anuncio_id": ad_id,
                "anuncio_resource_name": ad_group_ad_rn,
                "criterios_campanha": sorted(cc_rns),
                "criterios_grupo": sorted(agc_rns),
                "fuso_conta": janela["fuso_conta"],
                "inicio_conta": janela["inicio_conta"],
                "fim_conta": janela["fim_conta"],
                "teto_micros": spec_norm["teto_micros"],
            }

            # Readback imediato obrigatório para confirmar PAUSED e integridade total
            estado = self._ler_estado_remoto(campaign_id)
            aval = self._avaliar_conformidade(spec_norm, recibo, estado, exigir_nao_expirada=True)
            if aval["status"] != "PAUSED" or aval["grupo_status"] != "PAUSED" or aval["anuncio_status"] != "PAUSED":
                aval["divergencias"].append(
                    "Readback pós-publicação não confirmou campanha, grupo e anúncio em estado PAUSED."
                )
                aval["conforme"] = False
            if not aval["conforme"]:
                return {
                    "ok": False,
                    "codigo": "readback_pos_publicacao_divergente",
                    "erro": "; ".join(aval["divergencias"][:3]),
                    "divergencias": aval["divergencias"],
                    "incerto": True,
                    "pode_repetir_criacao": False,
                    "id": campaign_id,
                    "recibo": recibo,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            return {
                "ok": True,
                "id": campaign_id,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "status": "PAUSED",
                "recibo": recibo,
                "inspecao": {
                    "conforme": True,
                    "divergencias": [],
                    "campanha": aval["campanha"],
                    "orcamento": aval["orcamento"],
                    "totais_recursos": aval["totais_recursos"],
                },
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "pode_repetir_criacao": False,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def inspecionar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Lê o estado real na Google Ads API e compara integralmente com spec e recibo."""
        try:
            spec_norm = _normalizar_spec(spec)
            recibo_d = _extrair_recibo(recibo)
            if str(recibo_d.get("conta_id") or "") != self.conta_id:
                raise ErroGoogleAds(
                    "Recibo pertence a outra conta Google Ads.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            camp_id = str(recibo_d.get("campanha_id") or "").strip()
            if not _NUM_ID_RE.fullmatch(camp_id):
                raise ErroGoogleAds("ID de campanha inválido no recibo.", codigo="recibo_invalido_ou_preexistente")

            estado = self._ler_estado_remoto(camp_id)
            aval = self._avaliar_conformidade(spec_norm, recibo_d, estado, exigir_nao_expirada=False)
            return {
                "ok": True,
                "id": camp_id,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "conforme": aval["conforme"],
                "divergencias": aval["divergencias"],
                "status": aval["status"],
                "serving_status": aval["serving_status"],
                "grupo_status": aval["grupo_status"],
                "anuncio_status": aval["anuncio_status"],
                "aprovacao_politica": aval["aprovacao_politica"],
                "conta": aval["conta"],
                "campanha": aval["campanha"],
                "orcamento": aval["orcamento"],
                "totais_recursos": aval["totais_recursos"],
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def ativar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Ativa campanha criada pela revisão do Social somente após confirmação integral na API."""
        try:
            self._exigir_escrita()
            spec_norm = _normalizar_spec(spec)
            recibo_d = _extrair_recibo(recibo)

            if recibo_d.get("criado_pelo_social") is not True or recibo_d.get("origem") != RECIBO_ORIGEM:
                raise ErroGoogleAds(
                    "Ativação recusada: campanha sem recibo comprovando criação pela revisão do Social.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            if str(recibo_d.get("conta_id") or "") != self.conta_id:
                raise ErroGoogleAds(
                    "Ativação recusada: recibo pertence a outra conta Google Ads.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            if str(recibo_d.get("spec_sha256") or "") != spec_norm["spec_sha256"]:
                raise ErroGoogleAds(
                    "Ativação recusada: spec atual diverge da revisão registrada no recibo.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            if str(recibo_d.get("revisao_id") or "") != spec_norm["revisao_id"]:
                raise ErroGoogleAds(
                    "Ativação recusada: revisao_id diverge do recibo.",
                    codigo="recibo_invalido_ou_preexistente",
                )

            camp_id = str(recibo_d.get("campanha_id") or "").strip()
            if not _NUM_ID_RE.fullmatch(camp_id):
                raise ErroGoogleAds("ID de campanha inválido no recibo.", codigo="recibo_invalido_ou_preexistente")

            # Readback pré-ativação obrigatório (falha fechado em qualquer divergência)
            estado = self._ler_estado_remoto(camp_id)
            aval = self._avaliar_conformidade(spec_norm, recibo_d, estado, exigir_nao_expirada=True)
            if not aval["conforme"]:
                return {
                    "ok": False,
                    "codigo": "ativacao_recusada_divergencia",
                    "erro": "Ativação recusada por divergência no readback da API: " + "; ".join(aval["divergencias"][:3]),
                    "divergencias": aval["divergencias"],
                    "incerto": False,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            if (
                aval["status"] == "ENABLED"
                and aval["grupo_status"] == "ENABLED"
                and aval["anuncio_status"] == "ENABLED"
            ):
                return {
                    "ok": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                    "status": "ENABLED",
                    "ja_ativa": True,
                    "orcamento": aval["orcamento"],
                }

            ops_ativar: list[dict[str, Any]] = []
            if aval["grupo_status"] != "ENABLED":
                ops_ativar.append(
                    {
                        "adGroupOperation": {
                            "update": {
                                "resourceName": aval["grupo_resource_name"],
                                "status": "ENABLED",
                            },
                            "updateMask": "status",
                        }
                    }
                )
            if aval["anuncio_status"] != "ENABLED":
                ops_ativar.append(
                    {
                        "adGroupAdOperation": {
                            "update": {
                                "resourceName": aval["anuncio_resource_name"],
                                "status": "ENABLED",
                            },
                            "updateMask": "status",
                        }
                    }
                )
            if aval["status"] != "ENABLED":
                ops_ativar.append(
                    {
                        "campaignOperation": {
                            "update": {
                                "resourceName": aval["campanha_resource_name"],
                                "status": "ENABLED",
                            },
                            "updateMask": "status",
                        }
                    }
                )

            try:
                dados = self._chamar_ads(
                    "mutate",
                    {
                        "mutateOperations": ops_ativar,
                        "partialFailure": False,
                        "validateOnly": False,
                    },
                    mutavel=True,
                )
                if not isinstance(dados, Mapping) or dados.get("partialFailureError"):
                    raise ErroGoogleAds(
                        "Resposta anômala na mutação de ativação.",
                        codigo="erro_ambiguo_mutacao",
                        incerto=True,
                    )
            except ErroGoogleAds as exc_ativ:
                if not exc_ativ.incerto:
                    raise
                # Escrita de ativação potencialmente aplicada: conter pausando a campanha pai
                # verificada e confirmar por releitura, sem jamais reativar ou reenviar.
                cont = self.conter_campanha_pai(camp_id)
                contida = bool(cont.get("ok") and cont.get("status") == "PAUSED")
                sufixo_cont = (
                    " Campanha pai contida em PAUSED e confirmada por releitura."
                    if contida
                    else (
                        " Contenção da campanha pai PENDENTE: "
                        + str(cont.get("erro") or cont.get("codigo") or "não confirmada.")
                    )
                )
                return {
                    "ok": False,
                    "codigo": exc_ativ.codigo,
                    "erro": self._sanitizar(f"{exc_ativ}{sufixo_cont}"),
                    "incerto": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "status": str(cont.get("status") or ""),
                    "contencao_executada": True,
                    "contencao_confirmada": contida,
                    "contencao_pendente": not contida,
                    "contencao": cont,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            # Readback pós-ativação obrigatório
            try:
                estado_pos = self._ler_estado_remoto(camp_id)
                aval_pos = self._avaliar_conformidade(spec_norm, recibo_d, estado_pos, exigir_nao_expirada=True)
            except ErroGoogleAds as exc_rb:
                cont = self.conter_campanha_pai(camp_id)
                contida = bool(cont.get("ok") and cont.get("status") == "PAUSED")
                sufixo_cont = (
                    " Campanha pai contida em PAUSED e confirmada por releitura."
                    if contida
                    else (
                        " Contenção da campanha pai PENDENTE: "
                        + str(cont.get("erro") or cont.get("codigo") or "não confirmada.")
                    )
                )
                return {
                    "ok": False,
                    "codigo": "ativacao_nao_confirmada",
                    "erro": self._sanitizar(
                        f"Falha na releitura pós-ativação ({exc_rb}).{sufixo_cont}"
                    ),
                    "divergencias": [],
                    "incerto": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "status": str(cont.get("status") or ""),
                    "contencao_executada": True,
                    "contencao_confirmada": contida,
                    "contencao_pendente": not contida,
                    "contencao": cont,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            if not (
                aval_pos["conforme"]
                and aval_pos["status"] == "ENABLED"
                and aval_pos["grupo_status"] == "ENABLED"
                and aval_pos["anuncio_status"] == "ENABLED"
            ):
                cont = self.conter_campanha_pai(camp_id)
                contida = bool(cont.get("ok") and cont.get("status") == "PAUSED")
                sufixo_cont = (
                    " Campanha pai contida em PAUSED e confirmada por releitura."
                    if contida
                    else (
                        " Contenção da campanha pai PENDENTE: "
                        + str(cont.get("erro") or cont.get("codigo") or "não confirmada.")
                    )
                )
                return {
                    "ok": False,
                    "codigo": "ativacao_nao_confirmada",
                    "erro": self._sanitizar(
                        "Readback pós-ativação não confirmou campanha, grupo e anúncio em ENABLED conformes."
                        + sufixo_cont
                    ),
                    "divergencias": aval_pos["divergencias"],
                    "incerto": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "status": str(cont.get("status") or ""),
                    "contencao_executada": True,
                    "contencao_confirmada": contida,
                    "contencao_pendente": not contida,
                    "contencao": cont,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            return {
                "ok": True,
                "id": camp_id,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "status": "ENABLED",
                "ja_ativa": False,
                "orcamento": aval_pos["orcamento"],
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def pausar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Pausa imediatamente a campanha vinculada ao recibo do Social e confirma no readback."""
        try:
            self._exigir_escrita()
            _normalizar_spec(spec)
            recibo_d = _extrair_recibo(recibo)

            if recibo_d.get("criado_pelo_social") is not True or recibo_d.get("origem") != RECIBO_ORIGEM:
                raise ErroGoogleAds(
                    "Pausa recusada: recibo não comprova campanha gerida pela revisão do Social.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            if str(recibo_d.get("conta_id") or "") != self.conta_id:
                raise ErroGoogleAds(
                    "Pausa recusada: recibo pertence a outra conta Google Ads.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            camp_id = str(recibo_d.get("campanha_id") or "").strip()
            camp_rn = str(recibo_d.get("campanha_resource_name") or "").strip()
            esperado_rn = f"customers/{self.conta_id}/campaigns/{camp_id}"
            if not _NUM_ID_RE.fullmatch(camp_id) or camp_rn != esperado_rn:
                raise ErroGoogleAds("Identidade da campanha inválida no recibo.", codigo="recibo_invalido_ou_preexistente")

            # Confirma existência e pertencimento da campanha antes de mutar
            q_check = (
                "SELECT campaign.id, campaign.resource_name, campaign.status "
                f"FROM campaign WHERE campaign.id = {camp_id} LIMIT 1"
            )
            rows_check = self._gaql(q_check)
            if not rows_check:
                raise ErroGoogleAds(
                    f"Campanha '{camp_id}' não encontrada na conta '{self.conta_id}'.",
                    codigo="campanha_nao_encontrada",
                )
            camp_atual = rows_check[0].get("campaign") or {}
            status_atual = str(_pegar(camp_atual, "status", "status", "") or "").strip().upper()
            if status_atual == "REMOVED":
                raise ErroGoogleAds("Campanha já está REMOVED e não pode ser pausada.", codigo="campanha_removida")
            if status_atual == "PAUSED":
                return {
                    "ok": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                    "status": "PAUSED",
                    "ja_pausada": True,
                }

            dados = self._chamar_ads(
                "mutate",
                {
                    "mutateOperations": [
                        {
                            "campaignOperation": {
                                "update": {
                                    "resourceName": esperado_rn,
                                    "status": "PAUSED",
                                },
                                "updateMask": "status",
                            }
                        }
                    ],
                    "partialFailure": False,
                    "validateOnly": False,
                },
                mutavel=True,
            )
            if not isinstance(dados, Mapping) or dados.get("partialFailureError"):
                raise ErroGoogleAds(
                    "Resposta anômala ao pausar campanha.",
                    codigo="erro_ambiguo_mutacao",
                    incerto=True,
                )

            rows_pos = self._gaql(q_check)
            status_pos = (
                str(_pegar((rows_pos[0].get("campaign") or {}), "status", "status", "") or "").strip().upper()
                if rows_pos
                else ""
            )
            if status_pos != "PAUSED":
                return {
                    "ok": False,
                    "codigo": "pausa_nao_confirmada",
                    "erro": f"Readback pós-pausa não confirmou status PAUSED (atual='{status_pos or 'DESCONHECIDO'}').",
                    "incerto": True,
                    "id": camp_id,
                    "conta_id": self.conta_id,
                    "api_versao": GOOGLE_ADS_API_VERSION,
                }

            return {
                "ok": True,
                "id": camp_id,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "status": "PAUSED",
                "ja_pausada": False,
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }

    def metricas(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        """Consulta métricas reais da campanha na janela do spec via GAQL (searchStream)."""
        try:
            spec_norm = _normalizar_spec(spec)
            recibo_d = _extrair_recibo(recibo)
            if str(recibo_d.get("conta_id") or "") != self.conta_id:
                raise ErroGoogleAds(
                    "Recibo pertence a outra conta Google Ads.",
                    codigo="recibo_invalido_ou_preexistente",
                )
            camp_id = str(recibo_d.get("campanha_id") or "").strip()
            if not _NUM_ID_RE.fullmatch(camp_id):
                raise ErroGoogleAds("ID de campanha inválido no recibo.", codigo="recibo_invalido_ou_preexistente")

            conta = self._consultar_conta_crua()
            if not conta["fuso_horario"]:
                raise ErroGoogleAds("Fuso horário da conta ausente.", codigo="conta_inapta")
            janela = _resolver_janela_no_fuso(
                spec_norm,
                fuso_conta=conta["fuso_horario"],
                agora_ts=float(self._clock()),
                exigir_nao_expirada=False,
            )
            data_ini = janela["data_inicio"]
            data_fim = janela["data_fim"]

            q_exist = (
                "SELECT campaign.id, campaign.status "
                f"FROM campaign WHERE campaign.id = {camp_id} LIMIT 1"
            )
            rows_exist = self._gaql(q_exist)
            if not rows_exist:
                raise ErroGoogleAds(
                    f"Campanha '{camp_id}' não encontrada na conta '{self.conta_id}'.",
                    codigo="campanha_nao_encontrada",
                )
            status_camp = str(_pegar((rows_exist[0].get("campaign") or {}), "status", "status", "") or "").strip().upper()

            q_met = (
                "SELECT segments.date, campaign.id, campaign.name, campaign.status, "
                "metrics.impressions, metrics.clicks, metrics.cost_micros, "
                "metrics.conversions, metrics.conversions_value "
                f"FROM campaign WHERE campaign.id = {camp_id} "
                f"AND segments.date BETWEEN '{data_ini}' AND '{data_fim}' "
                "ORDER BY segments.date ASC"
            )
            rows = self._gaql(q_met)

            diario: list[dict[str, Any]] = []
            tot_imp = 0
            tot_clk = 0
            tot_micros = 0
            tot_conv = 0.0
            tot_val = 0.0

            for row in rows:
                cmp_obj = row.get("campaign") or {}
                cid_row = str(_pegar(cmp_obj, "id", "id", "") or "").strip()
                if cid_row and cid_row != camp_id:
                    raise ErroGoogleAds(
                        "Resposta de métricas trouxe linha de outra campanha.",
                        codigo="resposta_invalida",
                    )
                if not status_camp:
                    status_camp = str(_pegar(cmp_obj, "status", "status", "") or "").strip().upper()
                seg = row.get("segments") or {}
                met = row.get("metrics") or {}
                dia = str(_pegar(seg, "date", "date", "") or "").strip()
                imp = int(_as_int_opt(_pegar(met, "impressions", "impressions", 0)) or 0)
                clk = int(_as_int_opt(_pegar(met, "clicks", "clicks", 0)) or 0)
                micros = int(_as_int_opt(_pegar(met, "costMicros", "cost_micros", 0)) or 0)
                conv = float(_pegar(met, "conversions", "conversions", 0.0) or 0.0)
                val_conv = float(_pegar(met, "conversionsValue", "conversions_value", 0.0) or 0.0)

                tot_imp += imp
                tot_clk += clk
                tot_micros += micros
                tot_conv += conv
                tot_val += val_conv
                diario.append(
                    {
                        "data": dia,
                        "impressoes": imp,
                        "cliques": clk,
                        "custo_micros": micros,
                        "custo_centavos": round(micros / MICROS_POR_CENTAVO),
                        "custo_brl": round(micros / 1_000_000.0, 2),
                        "conversoes": round(conv, 4),
                        "valor_conversoes_brl": round(val_conv, 2),
                    }
                )

            custo_centavos = round(tot_micros / MICROS_POR_CENTAVO)
            ctr = round(tot_clk / tot_imp, 6) if tot_imp > 0 else 0.0
            cpc_medio_centavos = round(custo_centavos / tot_clk) if tot_clk > 0 else None
            consumo_pct = round((tot_micros / spec_norm["teto_micros"]) * 100.0, 2) if spec_norm["teto_micros"] > 0 else 0.0

            return {
                "ok": True,
                "id": camp_id,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
                "moeda": conta["moeda"],
                "fuso_conta": conta["fuso_horario"],
                "status": status_camp,
                "periodo": {"inicio": data_ini, "fim": data_fim},
                "totais": {
                    "impressoes": tot_imp,
                    "cliques": tot_clk,
                    "custo_micros": tot_micros,
                    "custo_centavos": custo_centavos,
                    "custo_brl": round(tot_micros / 1_000_000.0, 2),
                    "conversoes": round(tot_conv, 4),
                    "valor_conversoes_brl": round(tot_val, 2),
                    "ctr": ctr,
                    "cpc_medio_centavos": cpc_medio_centavos,
                    "teto_centavos": spec_norm["teto_centavos"],
                    "consumo_teto_pct": consumo_pct,
                },
                "diario": diario,
            }
        except ErroGoogleAds as exc:
            return {
                "ok": False,
                "codigo": exc.codigo,
                "erro": self._sanitizar(str(exc)),
                "incerto": exc.incerto,
                "conta_id": self.conta_id,
                "api_versao": GOOGLE_ADS_API_VERSION,
            }
