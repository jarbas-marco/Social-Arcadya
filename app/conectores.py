"""Conectores nativos cifrados (Google Analytics, Google Ads, Meta Ads, TikTok Ads e Plausible).

Princípios de segurança e governança:
- Todas as credenciais (Service Account JSON, OAuth2 refresh_token, client_secret,
  Meta System User token, TikTok Access-Token e Plausible API key)
  são cifradas em repouso no SQLite com AES-256-GCM (`app/cripto.py`) e AAD vinculado
  ao ID do conector, à marca e ao provedor — impedindo transplante entre registros.
- Tokens nunca trafegam em query string nem aparecem em logs, mensagens de erro ou HTML.
- Nenhuma campanha paga é criada, editada ou ativada: todos os conectores de mídia e
  analytics operam estritamente em modo leitura (`readonly` / `insights` / `reports`),
  gravando os dados nos mesmos repositórios auditáveis com SHA-256 e recibo imutável.
- Transporte HTTP 100% injetável para testes determinísticos sem rede externa.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from urllib3.exceptions import HTTPError
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app import meta_vigencia, titularidade_canais
from app.auth import SessaoAtiva
from app.config import AppConfig, ConfigErro, carregar_token_enc_key
from app.cripto import CriptoErro, cifrar_segredo, decifrar_segredo
from app.db import connect
from app.marcas import obter_marca_por_slug
from app.atribuicao_midia import normalizar_conta_id_midia
from app.trafego import importar_trafego
from app.url_segura import (
    RespostaExcedidaErro,
    UrlInseguraErro,
    ler_corpo_limitado,
    sessao_publica,
    validar_url_publica_segura,
)

GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_CALLBACK_PATH = "/integrations/conectores/google/callback"
GOOGLE_OAUTH_BIND_COOKIE = "social_google_oauth_bind"
GOOGLE_OAUTH_TTL = 600

GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
GADS_SCOPE = "https://www.googleapis.com/auth/adwords"
GOOGLE_ADS_API_VERSION = "v26"
GOOGLE_ADS_API_HOST = "googleads.googleapis.com"
GOOGLE_ADS_API_BASE_URL = f"https://{GOOGLE_ADS_API_HOST}/{GOOGLE_ADS_API_VERSION}"
META_GRAPH_VERSION = "v25.0"
META_ADS_MAX_PAGINAS = 50
MAX_RESPOSTA_BYTES = 10 * 1024 * 1024
CATALOGO_CONECTORES: dict[str, dict[str, Any]] = {
    "google_ga4": {
        "nome": "Google Analytics 4 (GA4)",
        "frente": "trafego",
        "modos_auth": ("service_account", "oauth2"),
        "escopo_oauth": GA4_SCOPE,
        "placeholder_id": "properties/123456789",
        "descricao": "Sincroniza sessões, usuários, conversões, canais, UTMs e páginas de entrada via Data API v1beta.",
    },
    "google_ads": {
        "nome": "Google Ads",
        "frente": "trafego",
        "modos_auth": ("oauth2",),
        "escopo_oauth": GADS_SCOPE,
        "placeholder_id": "123-456-7890",
        "descricao": "Lê investimento, cliques, conversões, receita e termos de pesquisa via GAQL (OAuth 2.0 do projeto Cloud, sem developer token; MCC opcional; somente leitura).",
    },
    "meta_ads": {
        "nome": "Meta Ads (Marketing API)",
        "frente": "trafego",
        "modos_auth": ("token_sistema",),
        "escopo_oauth": "",
        "placeholder_id": "act_1234567890",
        "descricao": "Lê investimento diário, frequência, cliques, conversões e receita atribuída no Graph API.",
    },
    "tiktok_ads": {
        "nome": "TikTok Ads (Business API)",
        "frente": "trafego",
        "modos_auth": ("token_sistema",),
        "escopo_oauth": "",
        "placeholder_id": "7123456789012345678",
        "descricao": "Lê relatórios diários de campanhas de leilão na TikTok Marketing API v1.3 (somente leitura).",
    },
    "plausible_web": {
        "nome": "Plausible Web Analytics",
        "frente": "trafego",
        "modos_auth": ("api_key",),
        "escopo_oauth": "",
        "placeholder_id": "exemplo.com.br",
        "descricao": "Sincroniza visitas, visitantes, conversões e UTMs via Plausible Stats API v2 (cloud ou self-hosted).",
    },
}

# EAA e IGA só em maiúsculas: um SHA-256 com "eaa" no meio não é token e não pode ser cortado do recibo.
_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+\S+|(?-i:EAA|IGA)[A-Za-z0-9._|-]{8,}|ya29\.[A-Za-z0-9._-]+|"
    r"1//[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9._-]+|AIza[A-Za-z0-9_-]{15,}|-----BEGIN[^-]+-----|access_token=[^&\s]+|"
    r"client_secret=[^&\s]+|refresh_token=[^&\s]+|developer-token:\s*\S+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class HttpRespConector:
    status_code: int
    body: bytes
    headers: dict[str, str]


ConectorTransportFn = Callable[[str, str, dict[str, str], bytes | None, float], HttpRespConector]


class ConectorErro(ValueError):
    """Erro seguro de conector externo (sempre sanitizado contra vazamento de segredos)."""


class ConectorAcessoNegadoErro(ConectorErro):
    """Acesso negado à marca ou conector."""


class ConectorConflitoErro(ConectorErro):
    """Conflito de unicidade (ex.: conta Meta Ads já vinculada a outra marca)."""


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def sanitizar_erro_conector(msg: str | None) -> str:
    if not msg:
        return "Falha de comunicação com o provedor externo."
    limpo = _SECRET_REDACT_RE.sub("[CREDENTIAL_REDACTED]", str(msg))
    limpo = re.sub(r"\s+", " ", limpo).strip()
    return limpo[:280] or "Falha de comunicação com o provedor externo."


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _aad_conector(conector_id: int, marca_id: int, provedor: str) -> bytes:
    return f"social-arcadya:v1:conector:{int(conector_id)}:marca:{int(marca_id)}:provedor:{provedor}".encode("utf-8")


def _aad_oauth_app(provedor: str) -> bytes:
    return f"social-arcadya:v1:oauth-app:{provedor}".encode("utf-8")


def _aad_oauth_state(state: str) -> bytes:
    return f"social-arcadya:v1:oauth-state:{state}".encode("utf-8")


def _resolver_chave_tokens(cfg: AppConfig) -> bytes:
    try:
        return cfg.resolve_token_enc_key()
    except ConfigErro as exc:
        raise ConectorErro(
            "Chave de criptografia de tokens ausente; execute 'python -m app.cli garantir-chave-tokens'."
        ) from exc


def _transport_padrao(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float = 15.0,
) -> HttpRespConector:
    sp = urlsplit(url)
    if sp.scheme.lower() != "https":
        raise ConectorErro("Conectores externos exigem transporte HTTPS obrigatório.")
    try:
        with sessao_publica() as sessao, sessao.request(
            method=method.upper(),
            url=url,
            headers=headers,
            data=body,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        ) as resp:
            conteudo = ler_corpo_limitado(resp, maximo=MAX_RESPOSTA_BYTES, prazo=3 * timeout)
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return HttpRespConector(status_code=int(resp.status_code), body=conteudo, headers=hdrs)
    except RespostaExcedidaErro as exc:
        raise ConectorErro(f"{sp.hostname}: {exc}.") from exc
    except (requests.RequestException, HTTPError) as exc:
        raise ConectorErro(sanitizar_erro_conector(f"Erro de rede ao consultar {sp.hostname}: {exc.__class__.__name__}")) from exc


def _json_resp(resp: HttpRespConector, contexto: str) -> Any:
    try:
        dados = json.loads(resp.body.decode("utf-8", errors="replace")) if resp.body else {}
    except ValueError as exc:
        raise ConectorErro(f"{contexto}: resposta não é JSON válido (HTTP {resp.status_code}).") from exc
    if resp.status_code >= 400:
        detalhe = ""
        if isinstance(dados, dict):
            err_obj = dados.get("error")
            if isinstance(err_obj, dict):
                detalhe = str(err_obj.get("message") or err_obj.get("status") or "")
            elif isinstance(err_obj, str):
                detalhe = str(dados.get("error_description") or err_obj)
            elif dados.get("message"):
                detalhe = str(dados.get("message"))
            elif isinstance(dados.get("errors"), list) and dados["errors"] and isinstance(dados["errors"][0], dict):
                detalhe = str(dados["errors"][0].get("detail") or dados["errors"][0].get("title") or "")
        elif isinstance(dados, list) and dados and isinstance(dados[0], dict):
            e0 = dados[0].get("error")
            if isinstance(e0, dict):
                detalhe = str(e0.get("message") or "")
        sufixo = f" — {sanitizar_erro_conector(detalhe)}" if detalhe else ""
        raise ConectorErro(f"{contexto}: HTTP {resp.status_code}{sufixo}")
    return dados


# --- Autenticação Google (Service Account JWT RS256 e OAuth 2.0 Refresh Token) ---


def validar_service_account_google(raw_json: str) -> dict[str, str]:
    try:
        obj = json.loads((raw_json or "").strip())
    except ValueError as exc:
        raise ConectorErro("Credencial Service Account deve ser um JSON válido.") from exc
    if not isinstance(obj, dict) or obj.get("type") != "service_account":
        raise ConectorErro("JSON informado não é uma Service Account Google ('type': 'service_account').")
    email = str(obj.get("client_email") or "").strip()
    priv = str(obj.get("private_key") or "").strip()
    token_uri = str(obj.get("token_uri") or GOOGLE_TOKEN_URI).strip()
    if "@" not in email or not priv.startswith("-----BEGIN"):
        raise ConectorErro("Service Account incompleta: exige 'client_email' e 'private_key' PEM.")
    if token_uri != GOOGLE_TOKEN_URI:
        raise ConectorErro("Service Account com 'token_uri' não oficial bloqueada por segurança.")
    try:
        key_obj = serialization.load_pem_private_key(priv.encode("utf-8"), password=None)
        if not isinstance(key_obj, rsa.RSAPrivateKey):
            raise ConectorErro("Chave privada da Service Account deve ser RSA.")
    except ValueError as exc:
        raise ConectorErro("Chave privada PEM da Service Account inválida.") from exc
    return {"client_email": email, "private_key": priv, "token_uri": GOOGLE_TOKEN_URI}


def obter_access_token_service_account(
    sa_info: dict[str, str],
    *,
    escopo: str,
    transport: ConectorTransportFn,
    clock: Callable[[], float] = time.time,
) -> str:
    agora = int(clock())
    header = _b64url_nopad(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = _b64url_nopad(
        json.dumps(
            {
                "iss": sa_info["client_email"],
                "scope": escopo,
                "aud": GOOGLE_TOKEN_URI,
                "iat": agora,
                "exp": agora + 3600,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    key_obj = serialization.load_pem_private_key(sa_info["private_key"].encode("utf-8"), password=None)
    assert isinstance(key_obj, rsa.RSAPrivateKey)
    assinatura = key_obj.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt_assertion = f"{header}.{claims}.{_b64url_nopad(assinatura)}"

    body = urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt_assertion,
        }
    ).encode("utf-8")
    resp = transport(
        "POST",
        GOOGLE_TOKEN_URI,
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body,
        12.0,
    )
    dados = _json_resp(resp, "Autenticação Google Service Account")
    tok = str(dados.get("access_token") or "").strip()
    if not tok:
        raise ConectorErro("Google OAuth não retornou access_token para a Service Account.")
    return tok


def obter_access_token_oauth2_google(
    cred: dict[str, str],
    *,
    transport: ConectorTransportFn,
) -> str:
    client_id = str(cred.get("client_id") or "").strip()
    client_secret = str(cred.get("client_secret") or "").strip()
    refresh_token = str(cred.get("refresh_token") or "").strip()
    if not (client_id and client_secret and refresh_token):
        raise ConectorErro("Credencial OAuth 2.0 Google incompleta (exige client_id, client_secret e refresh_token).")
    body = urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    resp = transport(
        "POST",
        GOOGLE_TOKEN_URI,
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body,
        12.0,
    )
    dados = _json_resp(resp, "Renovação de token OAuth 2.0 Google")
    tok = str(dados.get("access_token") or "").strip()
    if not tok:
        raise ConectorErro("Google OAuth não retornou access_token válido.")
    return tok


# --- Cadastro, listagem e OAuth 2.0 interativo Google ---


def salvar_app_oauth_google(
    cfg: AppConfig,
    *,
    client_id: str,
    client_secret: str,
    username: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    cid = (client_id or "").strip()
    csec = (client_secret or "").strip()
    if len(cid) < 10 or len(cid) > 240 or " " in cid:
        raise ConectorErro("Client ID Google OAuth inválido.")
    if len(csec) < 8 or len(csec) > 240 or " " in csec:
        raise ConectorErro("Client Secret Google OAuth inválido.")
    key = _resolver_chave_tokens(cfg)
    cifrado = cifrar_segredo(csec, key, aad=_aad_oauth_app("google"))
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO conectores_oauth_apps (provedor, client_id, client_secret_cifrado, atualizado_por_username, atualizado_em)
            VALUES ('google', ?, ?, ?, ?)
            ON CONFLICT(provedor) DO UPDATE SET
                client_id = excluded.client_id,
                client_secret_cifrado = excluded.client_secret_cifrado,
                atualizado_por_username = excluded.atualizado_por_username,
                atualizado_em = excluded.atualizado_em
            """,
            (cid, cifrado, username or "cli", agora),
        )
    return {"provedor": "google", "client_id": cid, "atualizado_em": agora}


def obter_app_oauth_google_publico(db_path) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT provedor, client_id, atualizado_por_username, atualizado_em FROM conectores_oauth_apps WHERE provedor = 'google'"
        ).fetchone()
    return dict(row) if row else None


def _normalizar_identificador(provedor: str, raw: str) -> str:
    ident = (raw or "").strip()
    if provedor == "google_ga4":
        digitos = ident.removeprefix("properties/").strip()
        if not re.fullmatch(r"\d{4,24}", digitos):
            raise ConectorErro("Property ID do GA4 inválido (use formato numérico ou 'properties/123456789').")
        return f"properties/{digitos}"

    if provedor == "google_ads":
        digitos = re.sub(r"[\s-]", "", ident)
        if not re.fullmatch(r"\d{10}", digitos):
            raise ConectorErro("Customer ID da conta anunciante Google Ads inválido (exige 10 dígitos, ex.: 123-456-7890).")
        return digitos

    if provedor == "meta_ads":
        digitos = ident.lower().removeprefix("act_").strip()
        if not re.fullmatch(r"\d{5,32}", digitos):
            raise ConectorErro("ID da conta de anúncios Meta inválido (ex.: act_1234567890).")
        return f"act_{digitos}"

    if provedor == "tiktok_ads":
        digitos = ident.strip()
        if not re.fullmatch(r"\d{5,32}", digitos):
            raise ConectorErro("Advertiser ID do TikTok Ads inválido (somente dígitos).")
        return digitos

    if provedor == "plausible_web":
        dom = ident.lower().removeprefix("https://").removeprefix("http://").strip("/")
        if not dom or "." not in dom or " " in dom:
            raise ConectorErro("Site ID do Plausible inválido (ex.: exemplo.com.br).")
        return dom[:160]

    raise ConectorErro(f"Provedor de conector desconhecido: '{provedor}'.")


def registrar_conector(
    cfg: AppConfig,
    *,
    marca_id: int,
    provedor: str,
    nome: str,
    identificador_externo: str,
    modo_auth: str,
    segredo_payload: dict[str, Any],
    config_publica: dict[str, Any] | None = None,
    auto_sync: bool = False,
    username: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Valida e persiste conector com credenciais cifradas por AES-256-GCM + AAD exclusivo."""
    prov = (provedor or "").strip().lower()
    if prov not in CATALOGO_CONECTORES:
        raise ConectorErro(f"Provedor inválido: '{provedor}'.")
    meta_cat = CATALOGO_CONECTORES[prov]

    modo = (modo_auth or "").strip().lower()
    if modo not in meta_cat["modos_auth"]:
        raise ConectorErro(f"Modo de autenticação '{modo}' não suportado para {meta_cat['nome']}.")

    ident_norm = _normalizar_identificador(prov, identificador_externo)

    nome_limpo = (nome or "").strip()[:140] or f"{meta_cat['nome']} · {ident_norm}"
    cfg_pub: dict[str, Any] = dict(config_publica or {})

    # Validação estrita do segredo conforme modo_auth
    cred_limpa: dict[str, str] = {}
    if modo == "service_account":
        sa_raw = str(segredo_payload.get("service_account_json") or "")
        sa_validada = validar_service_account_google(sa_raw)
        cred_limpa = sa_validada
        cfg_pub["service_account_email"] = sa_validada["client_email"]
    elif modo == "oauth2":
        cid = str(segredo_payload.get("client_id") or "").strip()
        csec = str(segredo_payload.get("client_secret") or "").strip()
        rtok = str(segredo_payload.get("refresh_token") or "").strip()
        if not (cid and csec and rtok):
            raise ConectorErro("OAuth 2.0 exige client_id, client_secret e refresh_token.")
        cred_limpa = {"client_id": cid, "client_secret": csec, "refresh_token": rtok}
        if prov == "google_ads":
            # Developer tokens foram aposentados em 09/09/2026: ignorar chave legada se enviada
            # e manter apenas o login_customer_id (MCC) opcional quando diferente da conta anunciante.
            mcc = re.sub(r"[\s-]", "", str(segredo_payload.get("login_customer_id") or ""))
            if mcc:
                if not re.fullmatch(r"\d{10}", mcc):
                    raise ConectorErro("Login Customer ID (MCC) inválido (exige 10 dígitos, ex.: 999-888-7777).")
                if mcc == ident_norm:
                    raise ConectorErro(
                        "Login Customer ID (MCC) é opcional: deixe em branco para acesso direto à conta "
                        "anunciante ou informe o ID de uma conta gerenciadora (MCC) diferente."
                    )
                cred_limpa["login_customer_id"] = mcc
                cfg_pub["login_customer_id"] = mcc
            cfg_pub.pop("developer_token", None)
    elif modo == "token_sistema":
        tok = str(segredo_payload.get("access_token") or "").strip()
        if len(tok) < 12 or " " in tok:
            raise ConectorErro("Access Token de sistema inválido.")
        cred_limpa = {"access_token": tok}
    elif modo == "api_key":
        akey = str(segredo_payload.get("api_key") or "").strip()
        if len(akey) < 10 or " " in akey:
            raise ConectorErro("API Key inválida.")
        cred_limpa = {"api_key": akey}
        base_pl = str(cfg_pub.get("base_url") or "https://plausible.io").strip().rstrip("/")
        if base_pl != "https://plausible.io":
            try:
                base_pl = validar_url_publica_segura(base_pl).rstrip("/")
            except UrlInseguraErro as exc:
                raise ConectorErro(str(exc)) from exc
        cfg_pub["base_url"] = base_pl

    key = _resolver_chave_tokens(cfg)
    agora = _iso_from_clock(clock)
    cred_plain_json = json.dumps(cred_limpa, ensure_ascii=False, sort_keys=True)
    pub_json = json.dumps(cfg_pub, ensure_ascii=False, sort_keys=True)

    try:
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if prov == "meta_ads" and not meta_vigencia.pode_usar(conn, int(marca_id), ident_norm):
                raise ConectorConflitoErro(
                    "A conta Meta Ads já está conectada em outra marca ou possui histórico nela. "
                    "Mantenha uma conexão na marca de origem e atribua as campanhas aos produtos."
                )

            if prov in titularidade_canais.CANAIS and not titularidade_canais.permitido(
                conn, prov, ident_norm, int(marca_id), config_dir=cfg.config_dir,
                marca_central=cfg.marca_central, registrar=True
            ):
                raise ConectorConflitoErro("Conta de anúncios vinculada a outra origem ou com histórico conflitante. Use a marca dona.")

            coluna = meta_vigencia.chave_sql("identificador_externo") if prov == "meta_ads" else "identificador_externo"
            existente = conn.execute(
                f"""SELECT id FROM conectores_integracao WHERE marca_id=? AND provedor=? AND {coluna}=?
                      ORDER BY ativo DESC, id DESC LIMIT 1""",
                (int(marca_id), prov, ident_norm),
            ).fetchone()
            if existente:
                cid_db = int(existente["id"])
                enc = cifrar_segredo(cred_plain_json, key, aad=_aad_conector(cid_db, marca_id, prov))
                conn.execute(
                    """
                    UPDATE conectores_integracao
                       SET nome = ?, modo_auth = ?,
                           credencial_cifrada = ?, config_publica_json = ?,
                           auto_sync = ?, ativo = 1, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (nome_limpo, modo, enc, pub_json, int(bool(auto_sync)), agora, cid_db),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO conectores_integracao (
                        marca_id, provedor, nome, identificador_externo,
                        modo_auth, credencial_cifrada, config_publica_json,
                        auto_sync, intervalo_horas, ativo, status_ultimo_sync,
                        criado_por_username, criado_em, atualizado_em
                    ) VALUES (?, ?, ?, ?, ?, 'enc:v1:pending', ?, ?, 24, 1, 'pendente', ?, ?, ?)
                    """,
                    (
                        int(marca_id),
                        prov,
                        nome_limpo,
                        ident_norm,
                        modo,
                        pub_json,
                        int(bool(auto_sync)),
                        username or "cli",
                        agora,
                        agora,
                    ),
                )
                cid_db = int(cur.lastrowid)
                enc = cifrar_segredo(cred_plain_json, key, aad=_aad_conector(cid_db, marca_id, prov))
                conn.execute(
                    "UPDATE conectores_integracao SET credencial_cifrada = ? WHERE id = ?",
                    (enc, cid_db),
                )
    except sqlite3.IntegrityError as exc:
        if prov == "meta_ads":
            raise ConectorConflitoErro(
                f"A conta Meta Ads {ident_norm} já está conectada em outra marca. "
                "Mantenha a importação única na marca dona e atribua as campanhas aos produtos no painel Tráfego."
            ) from exc
        raise ConectorErro("Não foi possível salvar o conector por conflito de unicidade.") from exc

    return {
        "id": cid_db,
        "marca_id": int(marca_id),
        "provedor": prov,
        "provedor_nome": meta_cat["nome"],
        "nome": nome_limpo,
        "identificador_externo": ident_norm,
        "modo_auth": modo,
        "auto_sync": bool(auto_sync),
    }


def listar_conectores_marca(
    db_path,
    *,
    marca_id: int,
    frente: str | None = None,
) -> list[dict[str, Any]]:
    """Lista conectores da marca SEM jamais expor credencial_cifrada."""
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, marca_id, provedor, nome, identificador_externo,
                   modo_auth, config_publica_json, auto_sync, intervalo_horas, ativo,
                   status_ultimo_sync, ultimo_sync_em, ultimo_recibo, ultimo_erro,
                   criado_por_username, criado_em, atualizado_em
              FROM conectores_integracao
             WHERE marca_id = ? AND ativo = 1
             ORDER BY id DESC
            """,
            (int(marca_id),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        prov = str(r["provedor"])
        cat = CATALOGO_CONECTORES.get(prov, {})
        if frente and cat.get("frente") != frente:
            continue
        item = dict(r)
        item["provedor_nome"] = cat.get("nome", prov)
        item["frente"] = cat.get("frente", "")
        cfg_pub_item = json.loads(item.pop("config_publica_json") or "{}")
        if isinstance(cfg_pub_item, dict):
            cfg_pub_item.pop("developer_token", None)
        item["config_publica"] = cfg_pub_item
        out.append(item)
    return out


def remover_conector(db_path, *, marca_id: int, conector_id: int) -> bool:
    with connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM conectores_integracao WHERE id = ? AND marca_id = ?",
            (int(conector_id), int(marca_id)),
        )
        return cur.rowcount > 0


# --- Fluxo OAuth 2.0 Interativo Google com PKCE S256 ---


def iniciar_oauth_google_conector(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_id: int,
    provedor: str,
    identificador_externo: str,
    nome: str = "",
    developer_token: str = "",
    login_customer_id: str = "",
    clock: Callable[[], float] = time.time,
) -> tuple[str, str]:
    """Gera (url_autorizacao_google, bind_nonce) com PKCE S256 e state vinculado ao usuário."""
    if not sessao.pode_decidir or not sessao.tem_marca(marca_id):
        raise ConectorAcessoNegadoErro("Apenas aprovadores da marca podem autorizar OAuth externo.")
    prov = (provedor or "").strip().lower()
    if prov not in ("google_ga4", "google_ads"):
        raise ConectorErro("Provedor inválido para OAuth Google.")

    ident_norm = _normalizar_identificador(prov, identificador_externo)

    with connect(cfg.db_path) as conn:
        app_row = conn.execute(
            "SELECT client_id FROM conectores_oauth_apps WHERE provedor = 'google'"
        ).fetchone()
    if not app_row:
        raise ConectorErro("Salve primeiro o Client ID e Client Secret do app Google OAuth.")

    key = _resolver_chave_tokens(cfg)
    state = secrets.token_urlsafe(32)
    bind_nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = _b64url_nopad(hashlib.sha256(code_verifier.encode("ascii")).digest())
    binding_hash = hashlib.sha256(f"{state}:{bind_nonce}:{sessao.usuario_id}".encode("utf-8")).hexdigest()

    extras_secret: dict[str, str] = {"code_verifier": code_verifier}
    cfg_pub: dict[str, Any] = {}
    if prov == "google_ads":
        # Parâmetro developer_token mantido na assinatura apenas por compatibilidade retroativa,
        # mas ignorado: developer tokens foram aposentados em 09/09/2026.
        _ = developer_token
        mcc = re.sub(r"[\s-]", "", login_customer_id or "")
        if mcc:
            if not re.fullmatch(r"\d{10}", mcc):
                raise ConectorErro("Login Customer ID (MCC) inválido (exige 10 dígitos, ex.: 999-888-7777).")
            if mcc == ident_norm:
                raise ConectorErro(
                    "Login Customer ID (MCC) é opcional: deixe em branco para acesso direto à conta "
                    "anunciante ou informe o ID de uma conta gerenciadora (MCC) diferente."
                )
            extras_secret["login_customer_id"] = mcc
            cfg_pub["login_customer_id"] = mcc

    verifier_enc = cifrar_segredo(
        json.dumps(extras_secret, ensure_ascii=False),
        key,
        aad=_aad_oauth_state(state),
    )
    expira_em = int(clock()) + GOOGLE_OAUTH_TTL

    with connect(cfg.db_path) as conn:
        conn.execute("DELETE FROM conectores_oauth_states WHERE expira_em < ?", (int(clock()),))
        conn.execute(
            """
            INSERT INTO conectores_oauth_states (
                state, usuario_id, marca_id, provedor, identificador_externo,
                nome, config_publica_json,
                code_verifier_cifrado, binding_hash, expira_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                state,
                sessao.usuario_id,
                int(marca_id),
                prov,
                ident_norm,
                (nome or "").strip()[:140],
                json.dumps(cfg_pub, ensure_ascii=False),
                verifier_enc,
                binding_hash,
                expira_em,
            ),
        )

    redirect_uri = cfg.public_url.rstrip("/") + GOOGLE_OAUTH_CALLBACK_PATH
    escopo = CATALOGO_CONECTORES[prov]["escopo_oauth"]
    qs = urlencode(
        {
            "client_id": str(app_row["client_id"]),
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": escopo,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{GOOGLE_AUTH_URI}?{qs}", bind_nonce


def concluir_oauth_google_conector(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    state: str,
    code: str,
    bind_nonce: str,
    transport: ConectorTransportFn | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Valida state + cookie bind + PKCE, troca code por refresh_token e persiste conector cifrado."""
    if not state or not code or not bind_nonce:
        raise ConectorErro("Retorno OAuth Google incompleto ou inválido.")
    agora_ts = int(clock())
    key = _resolver_chave_tokens(cfg)

    with connect(cfg.db_path) as conn:
        st_row = conn.execute(
            "SELECT * FROM conectores_oauth_states WHERE state = ?",
            (state,),
        ).fetchone()
        if not st_row or st_row["usado_em"] is not None or int(st_row["expira_em"]) < agora_ts:
            raise ConectorErro("Sessão de autorização Google expirada ou já utilizada.")
        esperado_hash = hashlib.sha256(f"{state}:{bind_nonce}:{sessao.usuario_id}".encode("utf-8")).hexdigest()
        if int(st_row["usuario_id"]) != sessao.usuario_id or not hmac.compare_digest(
            str(st_row["binding_hash"]), esperado_hash
        ):
            raise ConectorAcessoNegadoErro("Vínculo de sessão OAuth inválido.")
        if not sessao.pode_decidir or not sessao.tem_marca(int(st_row["marca_id"])):
            raise ConectorAcessoNegadoErro("Você não tem mais acesso a esta marca.")
        usado = conn.execute(
            "UPDATE conectores_oauth_states SET usado_em = ? WHERE state = ? AND usado_em IS NULL",
            (agora_ts, state),
        )
        if usado.rowcount != 1:
            raise ConectorErro("Sessão de autorização Google expirada ou já utilizada.")
        app_row = conn.execute(
            "SELECT client_id, client_secret_cifrado FROM conectores_oauth_apps WHERE provedor = 'google'"
        ).fetchone()

    if not app_row:
        raise ConectorErro("Aplicativo Google OAuth não encontrado.")

    client_id = str(app_row["client_id"])
    client_secret = decifrar_segredo(str(app_row["client_secret_cifrado"]), key, aad=_aad_oauth_app("google"))
    extras = json.loads(decifrar_segredo(str(st_row["code_verifier_cifrado"]), key, aad=_aad_oauth_state(state)))

    fn = transport or _transport_padrao
    redirect_uri = cfg.public_url.rstrip("/") + GOOGLE_OAUTH_CALLBACK_PATH
    body = urlencode(
        {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": extras["code_verifier"],
        }
    ).encode("utf-8")
    resp = fn(
        "POST",
        GOOGLE_TOKEN_URI,
        {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        body,
        15.0,
    )
    dados = _json_resp(resp, "Troca de código OAuth 2.0 Google")
    refresh_tok = str(dados.get("refresh_token") or "").strip()
    if not refresh_tok:
        raise ConectorErro("O Google não retornou refresh_token; repita autorizando acesso offline.")

    segredo_payload: dict[str, Any] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_tok,
    }
    if "login_customer_id" in extras:
        segredo_payload["login_customer_id"] = extras["login_customer_id"]

    return registrar_conector(
        cfg,
        marca_id=int(st_row["marca_id"]),
        provedor=str(st_row["provedor"]),
        nome=str(st_row["nome"]),
        identificador_externo=str(st_row["identificador_externo"]),
        modo_auth="oauth2",
        segredo_payload=segredo_payload,
        config_publica=json.loads(str(st_row["config_publica_json"]) or "{}"),
        auto_sync=True,
        username=sessao.username,
        clock=clock,
    )


# --- Execução da sincronização real de cada provedor ---


def _obter_token_google_conector(
    modo_auth: str,
    cred: dict[str, str],
    *,
    escopo: str,
    transport: ConectorTransportFn,
    clock: Callable[[], float],
) -> str:
    if modo_auth == "service_account":
        return obter_access_token_service_account(cred, escopo=escopo, transport=transport, clock=clock)
    return obter_access_token_oauth2_google(cred, transport=transport)


def _sync_google_ga4(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_row: dict[str, Any],
    cred: dict[str, str],
    inicio: str,
    fim: str,
    transport: ConectorTransportFn,
    username: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    tok = _obter_token_google_conector(
        conector_row["modo_auth"],
        cred,
        escopo=GA4_SCOPE,
        transport=transport,
        clock=clock,
    )
    prop_path = str(conector_row["identificador_externo"])
    endpoint = f"https://analyticsdata.googleapis.com/v1beta/{prop_path}:runReport"
    body = json.dumps(
        {
            "dateRanges": [{"startDate": inicio, "endDate": fim}],
            "dimensions": [
                {"name": "date"},
                {"name": "sessionDefaultChannelGroup"},
                {"name": "sessionSource"},
                {"name": "sessionMedium"},
                {"name": "sessionCampaignName"},
                {"name": "landingPage"},
            ],
            "metrics": [
                {"name": "sessions"},
                {"name": "totalUsers"},
                {"name": "conversions"},
                {"name": "bounceRate"},
            ],
            "limit": "5000",
        }
    ).encode("utf-8")
    resp = transport(
        "POST",
        endpoint,
        {"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept": "application/json"},
        body,
        25.0,
    )
    dados = _json_resp(resp, "Google Analytics 4 Data API")
    rows_out: list[dict[str, Any]] = []
    for r in dados.get("rows") or []:
        dvals = [str(x.get("value") or "") for x in (r.get("dimensionValues") or [])]
        mvals = [str(x.get("value") or "0") for x in (r.get("metricValues") or [])]
        if len(dvals) < 6 or len(mvals) < 4:
            continue
        raw_d = dvals[0]
        data_iso = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}" if len(raw_d) == 8 and raw_d.isdigit() else raw_d
        camp = "" if dvals[4] in ("(not set)", "(direct)", "(organic)") else dvals[4]
        rows_out.append(
            {
                "data": data_iso,
                "canal": dvals[1],
                "utm_source": dvals[2],
                "utm_medium": dvals[3],
                "utm_campaign": camp,
                "pagina_destino": dvals[5] or "/",
                "sessoes": int(float(mvals[0] or 0)),
                "usuarios": int(float(mvals[1] or 0)),
                "conversoes": float(mvals[2] or 0),
                "rejeicao_pct": round(float(mvals[3] or 0) * 100.0, 2) if float(mvals[3] or 0) <= 1.0 else round(float(mvals[3] or 0), 2),
            }
        )
    if not rows_out:
        rows_out.append({"data": fim, "canal": "direto", "utm_source": "(direto)", "utm_medium": "(nenhum)", "utm_campaign": "", "pagina_destino": "/", "sessoes": 0, "usuarios": 0, "conversoes": 0})

    payload_bytes = json.dumps({"rows": rows_out}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return importar_trafego(
        cfg,
        marca_slug=marca_slug,
        tipo="web_analytics",
        plataforma="web_geral",
        arquivo_bytes=payload_bytes,
        username=username,
        clock=clock,
    )


def _iter_gaql_results(dados: Any) -> list[dict[str, Any]]:
    resultados: list[dict[str, Any]] = []
    blocos = dados if isinstance(dados, list) else ([dados] if isinstance(dados, dict) else [])
    for b in blocos:
        if isinstance(b, dict):
            for item in b.get("results") or []:
                if isinstance(item, dict):
                    resultados.append(item)
    return resultados


def _sync_google_ads(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_row: dict[str, Any],
    cred: dict[str, str],
    inicio: str,
    fim: str,
    transport: ConectorTransportFn,
    username: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    tok = obter_access_token_oauth2_google(cred, transport=transport)
    cust = re.sub(r"[\s-]", "", str(conector_row["identificador_externo"]))
    if not re.fullmatch(r"\d{7,14}", cust):
        raise ConectorErro("Customer ID do Google Ads inválido para consulta.")
    endpoint = f"{GOOGLE_ADS_API_BASE_URL}/customers/{cust}/googleAds:searchStream"
    # Developer tokens foram aposentados em 09/09/2026: jamais enviar header developer-token,
    # mesmo ao ler credenciais antigas que ainda possuam a chave persistida no cofre.
    hdrs = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    mcc = re.sub(r"[\s-]", "", str(cred.get("login_customer_id") or "")).strip()
    if mcc and mcc != cust:
        hdrs["login-customer-id"] = mcc

    q_camp = (
        "SELECT segments.date, campaign.id, campaign.name, "
        "metrics.cost_micros, metrics.conversions_value, metrics.conversions, metrics.clicks, metrics.impressions "
        f"FROM campaign WHERE segments.date BETWEEN '{inicio}' AND '{fim}' AND metrics.impressions > 0"
    )
    r_camp = _json_resp(
        transport("POST", endpoint, hdrs, json.dumps({"query": q_camp}).encode("utf-8"), 25.0),
        "Google Ads API (campanhas)",
    )

    q_term = (
        "SELECT segments.date, campaign.name, search_term_view.search_term, "
        "metrics.cost_micros, metrics.conversions, metrics.clicks, metrics.impressions "
        f"FROM search_term_view WHERE segments.date BETWEEN '{inicio}' AND '{fim}' AND metrics.cost_micros > 0 LIMIT 1000"
    )
    r_term = _json_resp(
        transport("POST", endpoint, hdrs, json.dumps({"query": q_term}).encode("utf-8"), 25.0),
        "Google Ads API (termos de pesquisa)",
    )

    linhas: list[dict[str, Any]] = []
    for item in _iter_gaql_results(r_camp):
        seg = item.get("segments") or {}
        cmp_obj = item.get("campaign") or {}
        met = item.get("metrics") or {}
        micros = int(met.get("costMicros") or met.get("cost_micros") or 0)
        conv_val = met.get("conversionsValue", met.get("conversions_value"))
        linhas.append(
            {
                "conta_id": cust,
                "data": str(seg.get("date") or fim),
                "campanha_id": str(cmp_obj.get("id") or ""),
                "campanha": str(cmp_obj.get("name") or "Campanha Google Ads"),
                "investimento": round(micros / 1_000_000.0, 2),
                "receita": round(float(conv_val), 2) if conv_val is not None else "",
                "conversoes": float(met.get("conversions") or 0),
                "cliques": int(met.get("clicks") or 0),
                "impressoes": int(met.get("impressions") or 0),
            }
        )

    for item in _iter_gaql_results(r_term):
        seg = item.get("segments") or {}
        cmp_obj = item.get("campaign") or {}
        stv = item.get("searchTermView") or item.get("search_term_view") or {}
        met = item.get("metrics") or {}
        termo = str(stv.get("searchTerm") or stv.get("search_term") or "").strip()
        if not termo:
            continue
        micros = int(met.get("costMicros") or met.get("cost_micros") or 0)
        linhas.append(
            {
                "data": str(seg.get("date") or fim),
                "campanha": str(cmp_obj.get("name") or "Busca Google Ads"),
                "termo": termo,
                "investimento": round(micros / 1_000_000.0, 2),
                "conversoes": float(met.get("conversions") or 0),
                "cliques": int(met.get("clicks") or 0),
                "impressoes": int(met.get("impressions") or 0),
            }
        )

    if not linhas:
        linhas.append({"conta_id": cust, "data": fim, "campanha": "Sem veiculação no período", "investimento": 0, "conversoes": 0, "cliques": 0, "impressoes": 0})

    payload_bytes = json.dumps({"rows": linhas}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return importar_trafego(
        cfg,
        marca_slug=marca_slug,
        tipo="midia_paga",
        plataforma="google_ads",
        arquivo_bytes=payload_bytes,
        username=username,
        clock=clock,
    )


def _extrair_conversao_meta(actions: Any, action_values: Any) -> tuple[float, float | None]:
    prioridade = (
        "purchase",
        "omni_purchase",
        "offsite_conversion.fb_pixel_purchase",
        "lead",
        "onsite_conversion.lead_grouped",
        "offsite_conversion.fb_pixel_lead",
        "complete_registration",
    )
    mapa_act: dict[str, float] = {}
    if isinstance(actions, list):
        for a in actions:
            if isinstance(a, dict) and a.get("action_type"):
                try:
                    mapa_act[str(a["action_type"])] = float(a.get("value") or 0)
                except ValueError:
                    pass
    conv = 0.0
    for chave in prioridade:
        if chave in mapa_act:
            conv = mapa_act[chave]
            break

    mapa_val: dict[str, float] = {}
    if isinstance(action_values, list):
        for av in action_values:
            if isinstance(av, dict) and av.get("action_type"):
                try:
                    mapa_val[str(av["action_type"])] = float(av.get("value") or 0)
                except ValueError:
                    pass
    receita: float | None = None
    for chave in ("purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase"):
        if chave in mapa_val:
            receita = round(mapa_val[chave], 2)
            break
    return conv, receita


def _validar_url_paginacao_meta_insights(next_url: str, *, act_id: str) -> str:
    """Valida estritamente URLs de paginação da Meta Graph API antes de enviar Bearer token."""
    bruto = (next_url or "").strip()
    if not bruto or len(bruto) > 4000:
        raise ConectorErro("URL de paginação retornada pela Meta Graph API é inválida.")
    try:
        sp = urlsplit(bruto)
    except ValueError as exc:
        raise ConectorErro("URL de paginação retornada pela Meta Graph API é malformada.") from exc

    if sp.scheme.lower() != "https":
        raise ConectorErro("Paginação da Meta Graph API recusada: esquema deve ser https.")
    if (sp.hostname or "").lower() != "graph.facebook.com":
        raise ConectorErro("Paginação da Meta Graph API recusada: host não autorizado.")
    if sp.port not in (None, 443):
        raise ConectorErro("Paginação da Meta Graph API recusada: porta não autorizada.")
    if sp.username or sp.password or sp.fragment:
        raise ConectorErro("Paginação da Meta Graph API recusada: formato de URL não permitido.")

    path = sp.path or ""
    path_lower = path.lower()
    if ".." in path or "%2e" in path_lower or "%2f" in path_lower or "\\" in path:
        raise ConectorErro("Paginação da Meta Graph API recusada: caminho inválido.")
    if not re.fullmatch(rf"/v\d+\.\d+/{re.escape(act_id)}/insights", path):
        raise ConectorErro("Paginação da Meta Graph API recusada: endpoint fora da conta de anúncios.")

    # Garante que nenhum access_token seja ecoado em query string
    pares_limpos = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=True)
        if k.lower() != "access_token"
    ]
    return urlunsplit(("https", "graph.facebook.com", path, urlencode(pares_limpos), ""))


def _sync_meta_ads(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_row: dict[str, Any],
    cred: dict[str, str],
    inicio: str,
    fim: str,
    transport: ConectorTransportFn,
    username: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    act_id = normalizar_conta_id_midia("meta_ads", str(conector_row["identificador_externo"]))
    qs = urlencode(
        {
            "level": "campaign",
            "time_increment": "1",
            "time_range": json.dumps({"since": inicio, "until": fim}, separators=(",", ":")),
            "fields": "campaign_id,campaign_name,date_start,spend,impressions,clicks,inline_link_clicks,frequency,actions,action_values",
            "limit": "500",
        }
    )
    url_atual = f"https://graph.facebook.com/{META_GRAPH_VERSION}/{act_id}/insights?{qs}"
    urls_vistas: set[str] = {url_atual}
    por_dia_campanha: dict[tuple[str, str], dict[str, Any]] = {}
    paginas_lidas = 0

    while url_atual:
        paginas_lidas += 1
        if paginas_lidas > META_ADS_MAX_PAGINAS:
            raise ConectorErro("Paginação da Meta Marketing API excedeu o limite seguro de páginas.")

        resp = transport(
            "GET",
            url_atual,
            {"Authorization": f"Bearer {cred['access_token']}", "Accept": "application/json"},
            None,
            25.0,
        )
        dados = _json_resp(resp, "Meta Marketing API (Insights)")
        if not isinstance(dados, dict) or not isinstance(dados.get("data"), list):
            raise ConectorErro("Relatório Meta sem a lista de resultados esperada; revisão anterior preservada.")
        for item in dados["data"]:
            if not isinstance(item, dict):
                raise ConectorErro("Linha de relatório Meta inválida.")
            camp = str(item.get("campaign_id") or "").strip()
            dia = str(item.get("date_start") or "").strip()
            if not camp or len(camp) > 100 or not re.fullmatch(r"[A-Za-z0-9_-]+", camp) or not dia:
                raise ConectorErro("Linha da Meta sem ID de campanha ou data válidos.")
            conv, rec = _extrair_conversao_meta(item.get("actions"), item.get("action_values"))
            cliques = item.get("inline_link_clicks") if item.get("inline_link_clicks") is not None else item.get("clicks", 0)
            linha = {
                "conta_id": act_id, "data": dia, "campanha_id": camp,
                "campanha": str(item.get("campaign_name") or "Campanha Meta Ads"),
                "investimento": float(item.get("spend") or 0), "receita": rec if rec is not None else "",
                "conversoes": conv, "cliques": int(cliques or 0), "impressoes": int(item.get("impressions") or 0),
                "frequencia": float(item["frequency"]) if item.get("frequency") is not None else "",
            }
            chave = (dia, camp.lower())
            anterior = por_dia_campanha.setdefault(chave, linha)
            if anterior != linha:
                raise ConectorErro("A Meta retornou valores divergentes para a mesma campanha e dia; revisão anterior preservada.")

        paging = dados.get("paging")
        next_raw = str(paging.get("next") or "").strip() if isinstance(paging, dict) else ""
        if not next_raw:
            break
        prox_url = _validar_url_paginacao_meta_insights(next_raw, act_id=act_id)
        if prox_url in urls_vistas:
            raise ConectorErro("Paginação da Meta Marketing API retornou página repetida.")
        urls_vistas.add(prox_url)
        url_atual = prox_url

    linhas = [por_dia_campanha[k] for k in sorted(por_dia_campanha)]
    pacote = {"conta_id": act_id, "inicio": inicio, "fim": fim, "rows": linhas}
    if not linhas:
        pacote["sem_veiculacao"] = True
    res = importar_trafego(
        cfg, marca_slug=marca_slug, tipo="midia_paga", plataforma="meta_ads",
        arquivo_bytes=json.dumps(pacote, ensure_ascii=False, sort_keys=True).encode("utf-8"),
        username=username, clock=clock, permitir_vazio=not linhas, periodo_vazio=(inicio, fim),
        snapshot_meta=(act_id, inicio, fim),
    )
    return {**res, "sem_veiculacao": not linhas, "paginas_lidas": paginas_lidas}


def _sync_tiktok_ads(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_row: dict[str, Any],
    cred: dict[str, str],
    inicio: str,
    fim: str,
    transport: ConectorTransportFn,
    username: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    adv_id = str(conector_row["identificador_externo"])
    qs = urlencode(
        {
            "advertiser_id": adv_id,
            "report_type": "BASIC",
            "data_level": "AUCTION_CAMPAIGN",
            "dimensions": json.dumps(["campaign_id", "stat_time_day"]),
            "metrics": json.dumps(["campaign_name", "spend", "impressions", "clicks", "conversion", "frequency"]),
            "start_date": inicio,
            "end_date": fim,
            "page_size": "500",
        }
    )
    url = f"https://business-api.tiktok.com/open_api/v1.3/report/integrated/get/?{qs}"
    resp = transport(
        "GET",
        url,
        {"Access-Token": cred["access_token"], "Accept": "application/json"},
        None,
        25.0,
    )
    dados = _json_resp(resp, "TikTok Business API")
    if isinstance(dados, dict) and int(dados.get("code") or 0) != 0:
        raise ConectorErro(f"TikTok Business API recusou consulta: {sanitizar_erro_conector(str(dados.get('message') or 'erro'))}")

    lista = ((dados.get("data") or {}).get("list")) or []
    linhas: list[dict[str, Any]] = []
    for item in lista:
        dims = item.get("dimensions") or {}
        mets = item.get("metrics") or {}
        dia = str(dims.get("stat_time_day") or fim)[:10]
        linhas.append(
            {
                "conta_id": adv_id,
                "data": dia,
                "campanha_id": str(dims.get("campaign_id") or ""),
                "campanha": str(mets.get("campaign_name") or "Campanha TikTok Ads"),
                "investimento": float(mets.get("spend") or 0),
                "conversoes": float(mets.get("conversion") or 0),
                "cliques": int(float(mets.get("clicks") or 0)),
                "impressoes": int(float(mets.get("impressions") or 0)),
                "frequencia": float(mets["frequency"]) if mets.get("frequency") else "",
            }
        )
    if not linhas:
        linhas.append({"conta_id": adv_id, "data": fim, "campanha": "Sem veiculação no período", "investimento": 0, "conversoes": 0, "cliques": 0, "impressoes": 0})

    payload_bytes = json.dumps({"rows": linhas}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return importar_trafego(
        cfg,
        marca_slug=marca_slug,
        tipo="midia_paga",
        plataforma="tiktok_ads",
        arquivo_bytes=payload_bytes,
        username=username,
        clock=clock,
    )


def _sync_plausible_web(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_row: dict[str, Any],
    cred: dict[str, str],
    inicio: str,
    fim: str,
    transport: ConectorTransportFn,
    username: str,
    clock: Callable[[], float],
) -> dict[str, Any]:
    cfg_pub = json.loads(str(conector_row.get("config_publica_json") or "{}"))
    base_url = str(cfg_pub.get("base_url") or "https://plausible.io").rstrip("/")
    if base_url != "https://plausible.io" and transport is _transport_padrao:
        base_url = validar_url_publica_segura(base_url).rstrip("/")

    site_id = str(conector_row["identificador_externo"])
    body = json.dumps(
        {
            "site_id": site_id,
            "metrics": ["visitors", "visits", "events", "bounce_rate"],
            "date_range": [inicio, fim],
            "dimensions": ["time:day", "visit:source", "visit:utm_medium", "visit:utm_campaign", "visit:entry_page"],
        }
    ).encode("utf-8")
    resp = transport(
        "POST",
        f"{base_url}/api/v2/query",
        {"Authorization": f"Bearer {cred['api_key']}", "Content-Type": "application/json", "Accept": "application/json"},
        body,
        20.0,
    )
    dados = _json_resp(resp, "Plausible Analytics API v2")
    rows_out: list[dict[str, Any]] = []
    for item in dados.get("results") or []:
        dims = item.get("dimensions") or []
        mets = item.get("metrics") or []
        if len(dims) < 5 or len(mets) < 4:
            continue
        rows_out.append(
            {
                "data": str(dims[0] or fim)[:10],
                "utm_source": str(dims[1] or "(direto)"),
                "utm_medium": str(dims[2] or "(nenhum)"),
                "utm_campaign": "" if str(dims[3] or "") in ("(none)", "") else str(dims[3]),
                "pagina_destino": str(dims[4] or "/"),
                "usuarios": int(mets[0] or 0),
                "sessoes": int(mets[1] or 0),
                "conversoes": float(mets[2] or 0),
                "rejeicao_pct": float(mets[3]) if mets[3] is not None else "",
            }
        )
    if not rows_out:
        rows_out.append({"data": fim, "utm_source": "(direto)", "utm_medium": "(nenhum)", "utm_campaign": "", "pagina_destino": "/", "sessoes": 0, "usuarios": 0, "conversoes": 0})

    payload_bytes = json.dumps({"rows": rows_out}, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return importar_trafego(
        cfg,
        marca_slug=marca_slug,
        tipo="web_analytics",
        plataforma="web_geral",
        arquivo_bytes=payload_bytes,
        username=username,
        clock=clock,
    )




def sincronizar_conector(
    cfg: AppConfig,
    *,
    marca_slug: str,
    conector_id: int,
    dias: int = 28,
    inicio: str | None = None,
    fim: str | None = None,
    transport: ConectorTransportFn | None = None,
    username: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Executa sincronização de leitura de um conector e persiste status/recibo sanitizado."""
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"]:
        raise ConectorErro("Marca não encontrada ou inativa.")
    marca_id = int(marca["id"])

    with connect(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM conectores_integracao WHERE id = ? AND marca_id = ? AND ativo = 1",
            (int(conector_id), marca_id),
        ).fetchone()
        if row and row["provedor"] == "meta_ads":
            conta = normalizar_conta_id_midia("meta_ads", str(row["identificador_externo"]))
            conflito = not meta_vigencia.pode_usar(conn, marca_id, conta)
        elif row and row["provedor"] in titularidade_canais.CANAIS:
            conflito = not titularidade_canais.permitido(conn, row["provedor"], row["identificador_externo"],
                                                          marca_id, config_dir=cfg.config_dir,
                                                          marca_central=cfg.marca_central)
        else:
            conflito = False
    if not row:
        raise ConectorErro("Conector não encontrado para esta marca.")

    if conflito:
        msg = "Conta de anúncios com vínculo ou histórico conflitante entre marcas; sincronização não executada."
        with connect(cfg.db_path) as conn:
            conn.execute("""UPDATE conectores_integracao SET status_ultimo_sync='erro',
                ultimo_sync_em=?, ultimo_erro=? WHERE id=? AND marca_id=?""",
                (_iso_from_clock(clock), msg, int(conector_id), marca_id))
        raise ConectorConflitoErro(msg)

    conector_dict = dict(row)
    prov = str(conector_dict["provedor"])
    try:
        key = carregar_token_enc_key(cfg.config_dir)
    except ConfigErro as exc:
        raise ConectorErro(str(exc)) from exc
    try:
        cred_json = decifrar_segredo(
            str(conector_dict["credencial_cifrada"]),
            key,
            aad=_aad_conector(int(conector_dict["id"]), marca_id, prov),
        )
        cred = json.loads(cred_json)
    except (CriptoErro, ValueError) as exc:
        raise ConectorErro("Não foi possível decifrar a credencial armazenada deste conector.") from exc

    hoje = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date()
    if inicio and fim:
        d_ini = dt.date.fromisoformat(inicio)
        d_fim = dt.date.fromisoformat(fim)
    else:
        d_fim = hoje
        d_ini = d_fim - dt.timedelta(days=max(1, min(90, int(dias))) - 1)

    ini_iso, fim_iso = d_ini.isoformat(), d_fim.isoformat()
    fn = transport or _transport_padrao
    agora = _iso_from_clock(clock)

    dispatch = {
        "google_ga4": _sync_google_ga4,
        "google_ads": _sync_google_ads,
        "meta_ads": _sync_meta_ads,
        "tiktok_ads": _sync_tiktok_ads,
        "plausible_web": _sync_plausible_web,
    }

    try:
        resultado = dispatch[prov](
            cfg,
            marca_slug=marca["slug"],
            conector_row=conector_dict,
            cred=cred,
            inicio=ini_iso,
            fim=fim_iso,
            transport=fn,
            username=username or "sync",
            clock=clock,
        )
        recibo = str(resultado.get("recibo") or "")
        with connect(cfg.db_path) as conn:
            conn.execute(
                """
                UPDATE conectores_integracao
                   SET status_ultimo_sync = 'ok',
                       ultimo_sync_em = ?,
                       ultimo_recibo = ?,
                       ultimo_erro = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (agora, recibo, "", agora, int(conector_dict["id"])),
            )
        return {
            "ok": True,
            "conector_id": int(conector_dict["id"]),
            "provedor": prov,
            "inicio": ini_iso,
            "fim": fim_iso,
            "recibo": recibo,
            "idempotente": bool(resultado.get("idempotente")),
        }
    except Exception as exc:
        msg_segura = sanitizar_erro_conector(str(exc))
        with connect(cfg.db_path) as conn:
            conn.execute(
                """
                UPDATE conectores_integracao
                   SET status_ultimo_sync = 'erro',
                       ultimo_sync_em = ?,
                       ultimo_erro = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (agora, msg_segura, agora, int(conector_dict["id"])),
            )
        raise ConectorErro(msg_segura) from None


def sincronizar_conectores_pendentes(
    cfg: AppConfig,
    *,
    marca_slug: str | None = None,
    apenas_auto: bool = False,
    transport: ConectorTransportFn | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Sincroniza em lote conectores ativos (todos da marca ou apenas os com auto_sync vencido)."""
    agora_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)
    params: list[Any] = []
    filtro_marca = ""
    if marca_slug:
        marca = obter_marca_por_slug(cfg.db_path, marca_slug)
        if not marca or not marca["ativa"]:
            raise ConectorErro(f"Marca não encontrada ou inativa: '{marca_slug}'.")
        filtro_marca = " AND c.marca_id = ?"
        params.append(int(marca["id"]))

    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT c.id, c.provedor, c.auto_sync, c.intervalo_horas, c.ultimo_sync_em, m.slug AS marca_slug
              FROM conectores_integracao c
              JOIN marcas m ON m.id = c.marca_id
             WHERE c.ativo = 1 AND m.ativa = 1 {filtro_marca}
             ORDER BY c.id ASC
            """,
            params,
        ).fetchall()

    sincronizados: list[dict[str, Any]] = []
    erros: list[dict[str, Any]] = []
    ignorados = 0

    for r in rows:
        if apenas_auto:
            if not int(r["auto_sync"]):
                ignorados += 1
                continue
            ult = str(r["ultimo_sync_em"] or "").strip()
            if ult:
                try:
                    ult_dt = dt.datetime.fromisoformat(ult.replace("Z", "+00:00"))
                    horas = max(1, int(r["intervalo_horas"] or 24))
                    if (agora_dt - ult_dt).total_seconds() < horas * 3600:
                        ignorados += 1
                        continue
                except ValueError:
                    pass

        try:
            res = sincronizar_conector(
                cfg,
                marca_slug=str(r["marca_slug"]),
                conector_id=int(r["id"]),
                transport=transport,
                username="worker-auto" if apenas_auto else "cli",
                clock=clock,
            )
            sincronizados.append(res)
        except ConectorErro as err:
            erros.append({"conector_id": int(r["id"]), "provedor": str(r["provedor"]), "erro": str(err)})

    return {
        "ok": len(erros) == 0,
        "sincronizados": sincronizados,
        "erros": erros,
        "ignorados_cooldown": ignorados,
    }
