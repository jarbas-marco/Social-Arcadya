"""Conector nativo Meta Instagram: Unified Login (`config_id`), token direto e publicação por URL assinada."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

import requests

from app import config_social
from app.auth import SessaoAtiva, registrar_auditoria
from app.config import AppConfig, ConfigErro
from app.contas import ContaAcessoErro, vincular_conta_marca
from app.cripto import CriptoErro, cifrar_segredo, decifrar_segredo, montar_aad_conta
from app.db import connect, utc_now_iso
from app.lotes import eh_formato_story
from app.marcas import obter_marca_por_slug
from app.publicador import (
    ContaDesconectadaErro,
    LimiteRedeErro,
    MidiaRecusadaErro,
    PublicadorErro,
    PublicadorIndisponivelErro,
    PublicadorSocial,
    PublicadorTimeoutErro,
    sem_conferencia,
)

META_API_VERSION = "v25.0"
NATIVE_PROVEDOR = "instagram-unified"
NATIVE_ACCOUNT_PREFIX = "meta-ig:"
NATIVE_SCHEDULED_PREFIX = "meta-agendada:"
NATIVE_POST_PREFIX = "meta-ig-post:"
STORY_MEDIA_TYPE = "STORIES"
STORY_URL_FIELDS = {"image/jpeg": "image_url", "video/mp4": "video_url"}
OAUTH_DIALOG_URL = f"https://www.facebook.com/{META_API_VERSION}/dialog/oauth"
OAUTH_CALLBACK_PATH = "/integrations/social/instagram-unified"
OAUTH_BIND_COOKIE_NAME = "social_ig_oauth_bind"
OAUTH_STATE_TTL = 600

ALLOWED_API_HOSTS = frozenset({"graph.facebook.com", "graph.instagram.com"})
IG_USER_ID_RE = re.compile(r"^\d{1,32}$")
CONFIG_ID_RE = re.compile(r"^\d{1,64}$")
MEDIA_ID_RE = re.compile(r"^\d{1,64}$")
STATE_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
BINDING_NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9._|-]{20,2048}$")

SEM_ENDERECO_DE_MIDIA = (
    "O Instagram busca a foto num endereço público, e este painel só existe no seu computador. "
    "Ligue o endereço de mídia antes de publicar: passo 6 de docs/conectar-instagram.md."
)
# Token do Login do Instagram: vale 60 dias e só aceita renovação depois de 24 horas de vida.
RENOVAR_COM_MENOS_DE = 30 * 86400
RENOVAR_IDADE_MINIMA = 25 * 3600
RENOVAR_NOVA_TENTATIVA = 6 * 3600
AVISAR_VENCIMENTO_COM = 10 * 86400
VALIDADE_TOKEN_INSTAGRAM = 60 * 86400
LIMITE_DIARIO_PADRAO = 50
LIMITE_DIARIO_INICIO = "O Instagram aceita "
# Pausas entre as perguntas sobre o processamento: 5 minutos ao todo. Foto fica pronta nas primeiras; no fim, uma por
# minuto, que é o ritmo que a Meta recomenda.
ESPERAS_CONTEINER = (2, 3, 5, 8, 12, 20, 30, 30, 30, 40, 60, 60)
AINDA_PROCESSANDO = "O Instagram ainda estava processando "
INSIGHTS_METRICS_ORDER = ("views", "reach", "likes", "comments", "shares", "saved")
# Excesso de chamadas chega como HTTP 400, igual a um pedido inválido; só o código distingue:
# aplicativo (4), usuário (17), página (32), limite próprio (613) e conta do Instagram (80002).
CODIGOS_LIMITE_META = frozenset({4, 17, 32, 613, 80002})
# EAA e IGA só em maiúsculas: "eaa" no meio de um hash não é token.
_SECRET_LEAK_RE = re.compile(
    r"(?:(?-i:EAA|IGA)[A-Za-z0-9._|-]{10,}|Bearer\s+\S+|access_token=[^&\s]+|client_secret=[^&\s]+|input_token=[^&\s]+)",
    re.IGNORECASE,
)

MetaTransportFn = Callable[..., tuple[int, bytes]]


class MetaInstagramErro(PublicadorErro):
    """Erro seguro de integração Meta Instagram (nunca inclui tokens ou segredos)."""


class MetaLimiteErro(MetaInstagramErro, LimiteRedeErro):
    """A Meta pausou a conta por excesso de chamadas."""


class LimiteDiarioErro(MetaLimiteErro):
    """A conta já publicou tudo o que o Instagram aceita em 24 horas."""


class RenovacaoRecusadaErro(MetaInstagramErro):
    """A Meta respondeu que este token não pode mais ser renovado."""


def eh_conta_nativa_meta(conta_postiz_id: str | None) -> bool:
    return isinstance(conta_postiz_id, str) and conta_postiz_id.startswith(NATIVE_ACCOUNT_PREFIX)


def eh_post_nativo_meta(postiz_post_id: str | None) -> bool:
    return isinstance(postiz_post_id, str) and postiz_post_id.startswith(
        (NATIVE_SCHEDULED_PREFIX, NATIVE_POST_PREFIX)
    )


def eh_agendamento_nativo_meta(postiz_post_id: str | None) -> bool:
    return isinstance(postiz_post_id, str) and postiz_post_id.startswith(NATIVE_SCHEDULED_PREFIX)


def extrair_ig_user_id_conta(conta_postiz_id: str) -> str:
    if not eh_conta_nativa_meta(conta_postiz_id):
        raise MetaInstagramErro("Identificador de conta nativa Instagram inválido.")
    ig_id = conta_postiz_id[len(NATIVE_ACCOUNT_PREFIX):].strip()
    if not IG_USER_ID_RE.fullmatch(ig_id):
        raise MetaInstagramErro("ID numérico da conta Instagram inválido.")
    return ig_id


def extrair_media_id_post(postiz_post_id: str) -> str:
    if isinstance(postiz_post_id, str) and postiz_post_id.startswith(NATIVE_POST_PREFIX):
        mid = postiz_post_id[len(NATIVE_POST_PREFIX):].strip()
        if MEDIA_ID_RE.fullmatch(mid):
            return mid
    if isinstance(postiz_post_id, str) and MEDIA_ID_RE.fullmatch(postiz_post_id.strip()):
        return postiz_post_id.strip()
    raise MetaInstagramErro("ID de mídia Instagram inválido.")


def detectar_api_host_por_token(token: str) -> tuple[str, str]:
    """Determina host Graph oficial a partir do prefixo do token (IGA -> graph.instagram.com; demais -> graph.facebook.com)."""
    if token.startswith("IGA"):
        return "graph.instagram.com", "instagram_user"
    return "graph.facebook.com", "meta_unified"


def sanitizar_mensagem_meta(texto: str | None) -> str:
    if not isinstance(texto, str) or not texto.strip():
        return ""
    limpo = _SECRET_LEAK_RE.sub("[REDACTED]", texto.strip())
    limpo = re.sub(r"\s+", " ", limpo)
    return limpo[:220]


def _iso_from_ts(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc(raw: str | None) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", val):
        # Formato Meta: 2026-11-27T15:00:00+0000
        val = val[:-2] + ":" + val[-2:]
    try:
        parsed = dt.datetime.fromisoformat(val)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _eh_erro_auth_meta(status: int, body: Any) -> bool:
    if status == 401:
        return True
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code")
        etype = str(err.get("type") or "")
        if code in (190, 102) or etype == "OAuthException":
            # OAuthException com code 190/102 indica token expirado/inválido/revogado
            if code in (190, 102):
                return True
    return False


def _extrair_erro_meta(body: Any) -> tuple[int | None, int | None, str]:
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        code = err.get("code") if isinstance(err.get("code"), int) else None
        sub = err.get("error_subcode") if isinstance(err.get("error_subcode"), int) else None
        msg = sanitizar_mensagem_meta(str(err.get("message") or ""))
        return code, sub, msg
    return None, None, ""


class MetaInstagramClient:
    """Cliente HTTP seguro para Graph API Meta (`graph.facebook.com` e `graph.instagram.com`)."""

    def __init__(
        self,
        *,
        transport: MetaTransportFn | None = None,
        timeout: tuple[float, float] = (5.0, 30.0),
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._transport = transport or self._default_transport
        self.timeout = timeout
        self.clock = clock

    @staticmethod
    def _default_transport(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        timeout: tuple[float, float] = (5.0, 30.0),
        allow_redirects: bool = False,
    ) -> tuple[int, bytes]:
        with requests.Session() as session:
            session.trust_env = False
            resp = session.request(
                method,
                url,
                headers=headers,
                params=params,
                data=data,
                timeout=timeout,
                allow_redirects=False,
            )
            return resp.status_code, resp.content

    def _http(
        self,
        method: str,
        api_host: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        mutating: bool = False,
        renovacao: bool = False,
    ) -> tuple[int, Any]:
        host_norm = (api_host or "").strip().lower()
        if host_norm not in ALLOWED_API_HOSTS:
            raise MetaInstagramErro("Host da API Meta fora da lista permitida.")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or "?" in path
            or "#" in path
            or "//" in path
            or ".." in path
            or any(ord(c) < 32 for c in path)
        ):
            raise MetaInstagramErro("Caminho de endpoint Meta inválido.")

        clean_params = dict(params or {})
        if "access_token" in clean_params:
            raise MetaInstagramErro("Token não pode ser enviado em query string.")

        url = f"https://{host_norm}/{META_API_VERSION}{path}"
        if renovacao:
            # Única chamada em que a Meta documenta o token na consulta, e sem versão no caminho.
            url = f"https://graph.instagram.com{path}"
            clean_params["access_token"], token = str(token), None
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or (parsed.hostname or "").lower() not in ALLOWED_API_HOSTS
            or parsed.port is not None
            or parsed.username
            or parsed.password
        ):
            raise MetaInstagramErro("Destino HTTP Meta inválido.")

        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            status, raw = self._transport(
                method,
                url,
                headers=headers,
                params=clean_params or None,
                data=data,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except (requests.Timeout, TimeoutError):
            if mutating:
                raise PublicadorTimeoutErro(
                    "Tempo esgotado durante envio à Meta; reconciliar antes de repetir."
                ) from None
            raise PublicadorIndisponivelErro("Tempo esgotado ao consultar a API da Meta.") from None
        except (requests.RequestException, OSError):
            if mutating:
                raise PublicadorTimeoutErro(
                    "Falha de rede durante envio à Meta; reconciliar antes de repetir."
                ) from None
            raise PublicadorIndisponivelErro("Não foi possível conectar à API da Meta.") from None

        if 300 <= status < 400:
            raise MetaInstagramErro(f"Redirect inesperado recusado pela Meta (HTTP {status}).")

        body: Any = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                body = None
        codigo, _, _ = _extrair_erro_meta(body)
        if status == 429 or codigo in CODIGOS_LIMITE_META:
            raise MetaLimiteErro(f"Instagram em pausa por excesso de chamadas (código {codigo or status}).")
        return status, body

    def gerar_url_oauth_unificado(
        self,
        *,
        app_id: str,
        config_id: str,
        redirect_uri: str,
        state: str,
    ) -> str:
        if not config_social.VALUE.fullmatch(app_id or ""):
            raise MetaInstagramErro("Meta App ID inválido.")
        if not CONFIG_ID_RE.fullmatch(config_id or ""):
            raise MetaInstagramErro("Configuration ID (config_id) inválido.")
        if not STATE_RE.fullmatch(state or ""):
            raise MetaInstagramErro("State OAuth inválido.")
        qs = urlencode(
            [
                ("client_id", app_id),
                ("redirect_uri", redirect_uri),
                ("config_id", config_id),
                ("response_type", "code"),
                ("state", state),
            ]
        )
        return f"{OAUTH_DIALOG_URL}?{qs}"

    def trocar_codigo_oauth(
        self,
        *,
        app_id: str,
        app_secret: str,
        redirect_uri: str,
        code: str,
    ) -> dict[str, Any]:
        """Troca `code` do Unified Login por token server-to-server via POST form-urlencoded."""
        if not isinstance(code, str) or not code.strip() or len(code) > 4096:
            raise MetaInstagramErro("Código de autorização OAuth inválido.")
        status, body = self._http(
            "POST",
            "graph.facebook.com",
            "/oauth/access_token",
            data={
                "client_id": app_id,
                "client_secret": app_secret,
                "redirect_uri": redirect_uri,
                "code": code.strip(),
                "grant_type": "authorization_code",
            },
        )
        if not (200 <= status < 300) or not isinstance(body, dict):
            code_err, _, _ = _extrair_erro_meta(body)
            det = f" (código {code_err})" if code_err is not None else f" (HTTP {status})"
            raise MetaInstagramErro(f"Meta recusou a troca do código OAuth{det}.")
        access_token = str(body.get("access_token") or "").strip()
        if not TOKEN_RE.fullmatch(access_token):
            raise MetaInstagramErro("Resposta OAuth da Meta não retornou token válido.")
        expira_em: str | None = None
        expires_in = body.get("expires_in")
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            expira_em = _iso_from_ts(self.clock() + float(expires_in))
        return {
            "access_token": access_token,
            "token_type": str(body.get("token_type") or "bearer"),
            "expira_em": expira_em,
        }

    def inspecionar_token_facebook(
        self,
        user_token: str,
        *,
        app_id: str | None = None,
        app_secret: str | None = None,
    ) -> dict[str, Any] | None:
        """Consulta /debug_token para validar token, expiração e granular_scopes.target_ids."""
        bearer = f"{app_id}|{app_secret}" if (app_id and app_secret) else user_token
        status, body = self._http(
            "GET",
            "graph.facebook.com",
            "/debug_token",
            token=bearer,
            params={"input_token": user_token},
        )
        if not (200 <= status < 300) or not isinstance(body, dict):
            if _eh_erro_auth_meta(status, body) and not (app_id and app_secret):
                raise MetaInstagramErro("Token inválido ou expirado segundo a API da Meta.")
            return None
        data = body.get("data")
        if not isinstance(data, dict):
            return None
        if data.get("is_valid") is False:
            raise MetaInstagramErro("Token inválido ou expirado segundo a Meta.")
        expira_em: str | None = None
        raw_exp = data.get("expires_at")
        if isinstance(raw_exp, (int, float)) and int(raw_exp) > 0:
            expira_em = _iso_from_ts(float(raw_exp))
        escopos = [str(s) for s in (data.get("scopes") or []) if isinstance(s, str)]
        target_ids: list[str] = []
        granular = data.get("granular_scopes")
        if isinstance(granular, list):
            # Prioriza escopos instagram_*
            ig_entries = [
                g for g in granular
                if isinstance(g, dict) and "instagram" in str(g.get("scope") or "").lower()
            ]
            for entry in ig_entries:
                tids = entry.get("target_ids")
                if isinstance(tids, list):
                    for tid in tids:
                        s_tid = str(tid).strip()
                        if IG_USER_ID_RE.fullmatch(s_tid) and s_tid not in target_ids:
                            target_ids.append(s_tid)
        return {
            "is_valid": True,
            "type": str(data.get("type") or "").strip().lower() or "meta_unified",
            "expira_em": expira_em,
            "escopos": escopos,
            "target_ids": target_ids,
        }

    def consultar_perfil_ig(self, api_host: str, ig_user_id: str, token: str) -> dict[str, Any] | None:
        if not IG_USER_ID_RE.fullmatch(ig_user_id):
            raise MetaInstagramErro("ID da conta Instagram inválido.")
        fields = (
            "user_id,id,username,name,profile_picture_url"
            if api_host == "graph.instagram.com"
            else "id,username,name,profile_picture_url"
        )
        status, body = self._http(
            "GET",
            api_host,
            f"/{ig_user_id}",
            token=token,
            params={"fields": fields},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if not (200 <= status < 300) or not isinstance(body, dict):
            return None
        resolved_id = str(body.get("user_id") or body.get("id") or "").strip()
        if not IG_USER_ID_RE.fullmatch(resolved_id):
            return None
        return {
            "ig_user_id": resolved_id,
            "username": str(body.get("username") or "").strip(),
            "name": str(body.get("name") or "").strip(),
            "profile_picture_url": str(body.get("profile_picture_url") or "").strip(),
        }

    def validar_e_descobrir_conta(
        self,
        token: str,
        *,
        ig_user_id: str | None = None,
        app_id: str | None = None,
        app_secret: str | None = None,
        expira_em_fallback: str | None = None,
    ) -> dict[str, Any]:
        """Valida token (EAA... ou IGA...) contra a API oficial e descobre `ig_user_id` + `@username`."""
        tok = (token or "").strip()
        if not TOKEN_RE.fullmatch(tok):
            raise MetaInstagramErro("Formato de token de acesso da Meta inválido.")
        ig_manual = (ig_user_id or "").strip() or None
        if ig_manual is not None and not IG_USER_ID_RE.fullmatch(ig_manual):
            raise MetaInstagramErro("ID da conta Instagram inválido; informe apenas dígitos.")

        api_host, token_tipo = detectar_api_host_por_token(tok)
        expira_em = expira_em_fallback
        escopos: list[str] = []

        if api_host == "graph.instagram.com":
            status, body = self._http(
                "GET",
                api_host,
                "/me",
                token=tok,
                params={"fields": "user_id,id,username,name,profile_picture_url"},
            )
            if _eh_erro_auth_meta(status, body) or not (200 <= status < 300) or not isinstance(body, dict):
                raise MetaInstagramErro(
                    "Token recusado pela API do Instagram (graph.instagram.com). Verifique se o token está válido."
                )
            me_user_id = str(body.get("user_id") or "").strip()
            me_id = str(body.get("id") or "").strip()
            resolved_id = me_user_id if IG_USER_ID_RE.fullmatch(me_user_id) else me_id
            username = str(body.get("username") or "").strip()
            nome = str(body.get("name") or "").strip()

            if ig_manual:
                if ig_manual in (me_user_id, me_id):
                    resolved_id = ig_manual
                else:
                    try:
                        perfil = self.consultar_perfil_ig(api_host, ig_manual, tok)
                    except ContaDesconectadaErro as exc:
                        raise MetaInstagramErro(str(exc)) from None
                    if not perfil:
                        raise MetaInstagramErro(
                            "O ID da conta Instagram informado não foi confirmado por este token."
                        )
                    resolved_id = perfil["ig_user_id"]
                    username = perfil["username"] or username
                    nome = perfil["name"] or nome

            if not IG_USER_ID_RE.fullmatch(resolved_id):
                raise MetaInstagramErro(
                    "Não foi possível obter o ID numérico da conta profissional do Instagram."
                )
            return {
                "api_host": api_host,
                "ig_user_id": resolved_id,
                "username": username,
                "name": nome,
                "token_tipo": token_tipo,
                "expira_em": expira_em,
                "escopos": escopos,
            }

        # graph.facebook.com (Unified Login / System User / User token EAA...)
        debug_info = self.inspecionar_token_facebook(tok, app_id=app_id, app_secret=app_secret)
        target_ids: list[str] = []
        if debug_info:
            token_tipo = debug_info["type"] or token_tipo
            if debug_info["expira_em"]:
                expira_em = debug_info["expira_em"]
            escopos = debug_info["escopos"]
            target_ids = debug_info["target_ids"]

        if ig_manual:
            try:
                perfil = self.consultar_perfil_ig(api_host, ig_manual, tok)
            except ContaDesconectadaErro as exc:
                raise MetaInstagramErro(str(exc)) from None
            if not perfil:
                raise MetaInstagramErro(
                    "Não foi possível validar o ID da conta Instagram informado com este token."
                )
            return {
                "api_host": api_host,
                "ig_user_id": perfil["ig_user_id"],
                "username": perfil["username"],
                "name": perfil["name"],
                "token_tipo": token_tipo,
                "expira_em": expira_em,
                "escopos": escopos,
            }

        candidatos: dict[str, dict[str, Any]] = {}

        # 1. Descobre via granular_scopes.target_ids (Unified Login sem Página Facebook)
        for tid in target_ids:
            try:
                perfil = self.consultar_perfil_ig(api_host, tid, tok)
            except ContaDesconectadaErro as exc:
                raise MetaInstagramErro(str(exc)) from None
            if perfil and perfil.get("username"):
                candidatos[perfil["ig_user_id"]] = perfil

        # 2. Descobre via /me/accounts (instagram_business_account vinculado a Página)
        status_acc, body_acc = self._http(
            "GET",
            api_host,
            "/me/accounts",
            token=tok,
            params={"fields": "id,name,instagram_business_account{id,username,name,profile_picture_url}"},
        )
        if _eh_erro_auth_meta(status_acc, body_acc):
            raise MetaInstagramErro("Token inválido ou expirado segundo a API da Meta.")
        if 200 <= status_acc < 300 and isinstance(body_acc, dict) and isinstance(body_acc.get("data"), list):
            for page in body_acc["data"]:
                if not isinstance(page, dict):
                    continue
                ig = page.get("instagram_business_account")
                if isinstance(ig, dict):
                    ig_id = str(ig.get("id") or "").strip()
                    if IG_USER_ID_RE.fullmatch(ig_id) and ig_id not in candidatos:
                        candidatos[ig_id] = {
                            "ig_user_id": ig_id,
                            "username": str(ig.get("username") or "").strip(),
                            "name": str(ig.get("name") or "").strip(),
                            "profile_picture_url": str(ig.get("profile_picture_url") or "").strip(),
                        }

        # 3. Fallback Unified Login: /me/assigned_instagram_accounts
        if not candidatos:
            status_asg, body_asg = self._http(
                "GET",
                api_host,
                "/me/assigned_instagram_accounts",
                token=tok,
                params={"fields": "id,username,name,profile_picture_url"},
            )
            if 200 <= status_asg < 300 and isinstance(body_asg, dict) and isinstance(body_asg.get("data"), list):
                for ig in body_asg["data"]:
                    if not isinstance(ig, dict):
                        continue
                    ig_id = str(ig.get("id") or "").strip()
                    if IG_USER_ID_RE.fullmatch(ig_id) and ig_id not in candidatos:
                        candidatos[ig_id] = {
                            "ig_user_id": ig_id,
                            "username": str(ig.get("username") or "").strip(),
                            "name": str(ig.get("name") or "").strip(),
                            "profile_picture_url": str(ig.get("profile_picture_url") or "").strip(),
                        }

        if len(candidatos) == 1:
            escolhido = next(iter(candidatos.values()))
            return {
                "api_host": api_host,
                "ig_user_id": escolhido["ig_user_id"],
                "username": escolhido["username"],
                "name": escolhido["name"],
                "token_tipo": token_tipo,
                "expira_em": expira_em,
                "escopos": escopos,
            }
        if len(candidatos) > 1:
            lista = ", ".join(
                f"@{c['username']} ({c['ig_user_id']})" if c["username"] else c["ig_user_id"]
                for c in candidatos.values()
            )
            raise MetaInstagramErro(
                f"Foram encontradas múltiplas contas Instagram ({lista}). "
                "Informe o ID numérico desejado no campo opcional para escolher exatamente qual vincular."
            )
        raise MetaInstagramErro(
            "Nenhuma conta Instagram profissional foi descoberta automaticamente com este token. "
            "Informe o ID numérico da conta Instagram no campo opcional ou confira as permissões no Meta Developers."
        )

    def renovar_token_instagram(self, token: str) -> dict[str, Any]:
        """`ig_refresh_token`: mais 60 dias para um token do Login do Instagram com pelo menos 24 horas."""
        if detectar_api_host_por_token(token)[0] != "graph.instagram.com":
            raise MetaInstagramErro("Só o token do Login do Instagram é renovado; o de usuário do sistema não vence.")
        status, body = self._http(
            "GET", "graph.instagram.com", "/refresh_access_token",
            token=token, params={"grant_type": "ig_refresh_token"}, renovacao=True,
        )
        novo = str(body.get("access_token") or "").strip() if isinstance(body, dict) else ""
        if 200 <= status < 300 and TOKEN_RE.fullmatch(novo):
            prazo = body.get("expires_in")
            if not isinstance(prazo, int) or isinstance(prazo, bool) or prazo <= 0:
                prazo = VALIDADE_TOKEN_INSTAGRAM
            return {"access_token": novo, "expira_em": _iso_from_ts(self.clock() + prazo)}
        codigo, _, _ = _extrair_erro_meta(body)
        if 400 <= status < 500:
            raise RenovacaoRecusadaErro(f"A Meta recusou a renovação (código {codigo or status}).")
        raise MetaInstagramErro(f"A Meta não respondeu à renovação (HTTP {status}).")

    def consultar_limite_publicacao(self, api_host: str, ig_user_id: str, token: str) -> tuple[int, int] | None:
        """Publicações usadas e permitidas nas últimas 24 horas. None quando a Meta não informa."""
        if not IG_USER_ID_RE.fullmatch(ig_user_id):
            raise MetaInstagramErro("ID da conta Instagram inválido.")
        status, body = self._http(
            "GET", api_host, f"/{ig_user_id}/content_publishing_limit",
            token=token, params={"fields": "quota_usage,config"},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        dados = body.get("data") if 200 <= status < 300 and isinstance(body, dict) else None
        if not isinstance(dados, list) or not dados or not isinstance(dados[0], dict):
            return None
        usadas = dados[0].get("quota_usage")
        config = dados[0].get("config")
        total = config.get("quota_total") if isinstance(config, dict) else None
        if type(usadas) is not int or usadas < 0:
            return None
        return usadas, total if type(total) is int and total > 0 else LIMITE_DIARIO_PADRAO

    # --- Operações de publicação e métricas ---

    def criar_container_midia(
        self,
        api_host: str,
        ig_user_id: str,
        token: str,
        *,
        payload: dict[str, str],
    ) -> str:
        if not IG_USER_ID_RE.fullmatch(ig_user_id):
            raise MetaInstagramErro("ID da conta Instagram inválido.")
        status, body = self._http(
            "POST",
            api_host,
            f"/{ig_user_id}/media",
            token=token,
            data=payload,
            mutating=False,
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if not (200 <= status < 300) or not isinstance(body, dict) or not body.get("id"):
            code, _, msg = _extrair_erro_meta(body)
            det = f": {msg}" if msg else f" (HTTP {status})"
            if code in (36003, 2207004, 2207026, 9007, 100) or status == 400:
                raise MidiaRecusadaErro(f"Meta recusou o container de mídia{det}")
            raise MetaInstagramErro(f"Falha ao criar container de mídia na Meta{det}")
        cid = str(body["id"]).strip()
        if not MEDIA_ID_RE.fullmatch(cid):
            raise MetaInstagramErro("Container ID retornado pela Meta é inválido.")
        return cid

    def consultar_status_container(self, api_host: str, container_id: str, token: str) -> tuple[str, str]:
        if not MEDIA_ID_RE.fullmatch(container_id):
            raise MetaInstagramErro("Container ID inválido.")
        status, body = self._http(
            "GET",
            api_host,
            f"/{container_id}",
            token=token,
            params={"fields": "status_code,status"},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if not (200 <= status < 300) or not isinstance(body, dict):
            raise MetaInstagramErro(f"Falha ao consultar status do container na Meta (HTTP {status}).")
        sc = str(body.get("status_code") or "").strip().upper()
        st = sanitizar_mensagem_meta(str(body.get("status") or ""))
        return sc, st

    def publicar_container(self, api_host: str, ig_user_id: str, container_id: str, token: str) -> str:
        if not IG_USER_ID_RE.fullmatch(ig_user_id) or not MEDIA_ID_RE.fullmatch(container_id):
            raise MetaInstagramErro("Parâmetros inválidos para media_publish.")
        status, body = self._http(
            "POST",
            api_host,
            f"/{ig_user_id}/media_publish",
            token=token,
            data={"creation_id": container_id},
            mutating=True,
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        mid = str(body.get("id") or "").strip() if isinstance(body, dict) else ""
        if status >= 500 or (200 <= status < 300 and not MEDIA_ID_RE.fullmatch(mid)):
            # Não prova que o post deixou de sair: vira dúvida, nunca nova tentativa.
            raise PublicadorTimeoutErro(f"A Meta respondeu sem recibo (HTTP {status}); conferir antes de repetir.")
        if not 200 <= status < 300:
            _, _, msg = _extrair_erro_meta(body)
            det = f": {msg}" if msg else f" (HTTP {status})"
            raise MetaInstagramErro(f"Meta recusou media_publish{det}")
        return mid

    def consultar_midia_publicada(self, api_host: str, media_id: str, token: str) -> dict[str, Any] | None:
        if not MEDIA_ID_RE.fullmatch(media_id):
            raise MetaInstagramErro("Media ID inválido.")
        status, body = self._http(
            "GET",
            api_host,
            f"/{media_id}",
            token=token,
            params={"fields": "id,permalink,timestamp"},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if not (200 <= status < 300) or not isinstance(body, dict):
            return None
        mid = str(body.get("id") or "").strip()
        if not MEDIA_ID_RE.fullmatch(mid):
            return None
        return {
            "id": mid,
            "permalink": str(body.get("permalink") or "").strip() or None,
            "timestamp": str(body.get("timestamp") or "").strip() or None,
        }

    def listar_midias_recentes(
        self,
        api_host: str,
        ig_user_id: str,
        token: str,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if not IG_USER_ID_RE.fullmatch(ig_user_id):
            raise MetaInstagramErro("ID da conta Instagram inválido.")
        lim = max(1, min(int(limit), 25))
        status, body = self._http(
            "GET",
            api_host,
            f"/{ig_user_id}/media",
            token=token,
            params={"fields": "id,caption,permalink,timestamp", "limit": str(lim)},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if not (200 <= status < 300) or not isinstance(body, dict):
            raise MetaInstagramErro(f"Falha ao listar mídias recentes no Instagram (HTTP {status}).")
        data = body.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def consultar_insights_midia(self, api_host: str, media_id: str, token: str) -> list[dict[str, Any]]:
        """Consulta insights oficiais preservando nomes nativos e com fallback seguro por métrica."""
        if not MEDIA_ID_RE.fullmatch(media_id):
            raise MetaInstagramErro("Media ID inválido para insights.")

        def _parse_data(payload: Any) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                return out
            for entry in payload["data"]:
                if not isinstance(entry, dict):
                    continue
                nome = str(entry.get("name") or "").strip()
                if not nome:
                    continue
                vals = entry.get("values")
                val = None
                if isinstance(vals, list) and vals and isinstance(vals[0], dict):
                    val = vals[0].get("value")
                elif "total_value" in entry and isinstance(entry["total_value"], dict):
                    val = entry["total_value"].get("value")
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    out.append({"nome_metrica_nativa": nome, "valor": val, "bruto": entry})
            return out

        status, body = self._http(
            "GET",
            api_host,
            f"/{media_id}/insights",
            token=token,
            params={"metric": ",".join(INSIGHTS_METRICS_ORDER)},
        )
        if _eh_erro_auth_meta(status, body):
            raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
        if 200 <= status < 300:
            return _parse_data(body)
        codigo, _, _ = _extrair_erro_meta(body)
        if codigo == 10 or (codigo is not None and 200 <= codigo <= 299):
            raise MetaInstagramErro(
                "A conta não autorizou a leitura de métricas (instagram_manage_insights). Reconecte-a em Redes."
            )

        # Fallback seguro: se alguma métrica não existir para o formato (HTTP 400), tenta individualmente
        if status == 400:
            coletadas: list[dict[str, Any]] = []
            for metrica in INSIGHTS_METRICS_ORDER:
                st_m, b_m = self._http(
                    "GET",
                    api_host,
                    f"/{media_id}/insights",
                    token=token,
                    params={"metric": metrica},
                )
                if _eh_erro_auth_meta(st_m, b_m):
                    raise ContaDesconectadaErro("Token da conta Instagram inválido ou expirado.")
                if 200 <= st_m < 300:
                    coletadas.extend(_parse_data(b_m))
            return coletadas

        raise MetaInstagramErro(f"Falha ao consultar insights da mídia no Instagram (HTTP {status}).")


# --- Fluxos de conexão (Token direto + OAuth Unified Login) ---


def _salvar_credencial_nativa(
    conn,
    chave: bytes,
    *,
    conta_id: int,
    api_host: str,
    ig_user_id: str,
    access_token: str,
    token_tipo: str,
    expira_em: str | None,
    escopos: list[str] | None,
    refresh_token: str | None = None,
    agora: str | None = None,
) -> None:
    aad = montar_aad_conta(conta_id, NATIVE_PROVEDOR)
    token_enc = cifrar_segredo(access_token, chave, aad=aad)
    refresh_enc = cifrar_segredo(refresh_token, chave, aad=aad) if refresh_token else None
    ts = agora or utc_now_iso()
    escopos_json = json.dumps(sorted(set(escopos or [])), ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO contas_credenciais_nativas (
            conta_id, provedor, api_host, ig_user_id,
            access_token_enc, refresh_token_enc, token_tipo,
            expira_em, escopos_json, atualizado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(conta_id) DO UPDATE SET
            provedor = excluded.provedor,
            api_host = excluded.api_host,
            ig_user_id = excluded.ig_user_id,
            access_token_enc = excluded.access_token_enc,
            refresh_token_enc = excluded.refresh_token_enc,
            token_tipo = excluded.token_tipo,
            expira_em = excluded.expira_em,
            escopos_json = excluded.escopos_json,
            atualizado_em = excluded.atualizado_em
        """,
        (
            int(conta_id),
            NATIVE_PROVEDOR,
            api_host,
            ig_user_id,
            token_enc,
            refresh_enc,
            token_tipo,
            expira_em,
            escopos_json,
            ts,
        ),
    )
    conn.execute("DELETE FROM contas_renovacao_token WHERE conta_id = ?", (int(conta_id),))


def carregar_credencial_nativa(cfg: AppConfig, conta_id: int) -> dict[str, Any] | None:
    """Lê e decifra credencial nativa em memória. NUNCA logar ou retornar à UI."""
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT cn.*, c.postiz_id, c.nome, c.identificador_rede, c.ativa, c.desconectada
              FROM contas_credenciais_nativas cn
              JOIN contas_sociais c ON c.id = cn.conta_id
             WHERE cn.conta_id = ?
            """,
            (int(conta_id),),
        ).fetchone()
    if not row:
        return None
    chave = cfg.load_token_enc_key()
    aad = montar_aad_conta(int(row["conta_id"]), str(row["provedor"]))
    token = decifrar_segredo(str(row["access_token_enc"]), chave, aad=aad)
    refresh = (
        decifrar_segredo(str(row["refresh_token_enc"]), chave, aad=aad)
        if row["refresh_token_enc"]
        else None
    )
    return {
        "conta_id": int(row["conta_id"]),
        "postiz_id": str(row["postiz_id"]),
        "provedor": str(row["provedor"]),
        "api_host": str(row["api_host"]),
        "ig_user_id": str(row["ig_user_id"]),
        "access_token": token,
        "refresh_token": refresh,
        "token_tipo": str(row["token_tipo"]),
        "expira_em": row["expira_em"],
        "ativa": bool(row["ativa"]),
        "desconectada": bool(row["desconectada"]),
    }


def conectar_por_token(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    access_token: str,
    ig_user_id: str | None = None,
    client: MetaInstagramClient | None = None,
    expira_em_fallback: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Valida token Meta (EAA... ou IGA...), descobre conta IG profissional, cifra em AES-256-GCM e vincula à marca.

    Governança: conectar conta/token NUNCA cria nem dispara postagem automaticamente.
    """
    if not sessao.pode_gerir_redes:
        raise ContaAcessoErro("Apenas aprovadores podem conectar contas sociais.")
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise ContaAcessoErro("Marca não encontrada ou fora do escopo do usuário.")

    # Garante chave de cifragem ANTES de consultar a Meta (fail-fast se segredos.json não puder ser atualizado)
    chave = cfg.resolve_token_enc_key()

    app_cfg = config_social.carregar_aplicativo_nativo(NATIVE_PROVEDOR, base_dir=cfg.apps_dir)
    cli = client or MetaInstagramClient(clock=clock)
    info = cli.validar_e_descobrir_conta(
        access_token,
        ig_user_id=ig_user_id,
        app_id=app_cfg["app_id"] if app_cfg else None,
        app_secret=app_cfg["secret"] if app_cfg else None,
        expira_em_fallback=expira_em_fallback,
    )

    ig_id = info["ig_user_id"]
    username = info["username"]
    nome_exibicao = f"@{username}" if username else (info["name"] or f"Instagram {ig_id}")
    ident_rede = f"@{username}" if username else ig_id
    postiz_id = f"{NATIVE_ACCOUNT_PREFIX}{ig_id}"

    def persistir(conn, conta_id: int) -> None:
        _salvar_credencial_nativa(
            conn,
            chave,
            conta_id=conta_id,
            api_host=info["api_host"],
            ig_user_id=ig_id,
            access_token=access_token.strip(),
            token_tipo=info["token_tipo"],
            expira_em=info["expira_em"],
            escopos=info["escopos"],
            agora=_iso_from_ts(clock()),
        )

    conta = vincular_conta_marca(
        cfg,
        sessao,
        marca_slug=marca["slug"],
        rede_ou_provedor=NATIVE_PROVEDOR,
        postiz_id=postiz_id,
        nome=nome_exibicao,
        identificador_rede=ident_rede,
        modo_forcado="automatico",
        provedor_forcado=NATIVE_PROVEDOR,
        expira_em=info["expira_em"],
        id_nativo_confirmado=ig_id,
        persistir_credencial=persistir,
    )
    return {
        "conta": conta,
        "ig_user_id": ig_id,
        "username": username,
        "api_host": info["api_host"],
        "token_tipo": info["token_tipo"],
        "expira_em": info["expira_em"],
    }


# --- Renovação do token e avisos da conta ---


def _segundos(raw: str | None) -> float | None:
    data = _parse_utc(raw)
    return data.timestamp() if data else None


def renovar_tokens_instagram(
    cfg: AppConfig,
    *,
    client: MetaInstagramClient | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, int]:
    """Renova os tokens do Login do Instagram com folga. Token `EAA…` (usuário do sistema) nunca entra aqui."""
    agora = clock()
    resumo = {"renovados": 0, "falhas": 0}
    with connect(cfg.db_path) as conn:
        linhas = conn.execute(
            """
            SELECT cn.conta_id, cn.access_token_enc, cn.expira_em, cn.atualizado_em, c.nome, r.falhou_em
              FROM contas_credenciais_nativas cn
              JOIN contas_sociais c ON c.id = cn.conta_id AND c.ativa = 1
              LEFT JOIN contas_renovacao_token r ON r.conta_id = cn.conta_id
             WHERE cn.provedor = ? AND cn.api_host = 'graph.instagram.com'
             ORDER BY cn.conta_id
            """,
            (NATIVE_PROVEDOR,),
        ).fetchall()
    for linha in linhas:
        # A Meta não diz a idade do token colado; o tempo desde a conexão é o mínimo garantido.
        salvo = _segundos(linha["atualizado_em"])
        vence = _segundos(linha["expira_em"])
        if salvo is None or agora - salvo < RENOVAR_IDADE_MINIMA:
            continue
        if vence is not None and not 0 < vence - agora <= RENOVAR_COM_MENOS_DE:
            continue
        if linha["falhou_em"] is not None and agora - linha["falhou_em"] < RENOVAR_NOVA_TENTATIVA:
            continue
        conta_id = int(linha["conta_id"])
        try:
            chave = cfg.load_token_enc_key()
            aad = montar_aad_conta(conta_id, NATIVE_PROVEDOR)
            cli = client or MetaInstagramClient(clock=clock)
            novo = cli.renovar_token_instagram(decifrar_segredo(str(linha["access_token_enc"]), chave, aad=aad))
            cifrado = cifrar_segredo(novo["access_token"], chave, aad=aad)
        except (PublicadorErro, CriptoErro, ConfigErro) as exc:
            definitiva = isinstance(exc, (RenovacaoRecusadaErro, CriptoErro))
            with connect(cfg.db_path) as conn:
                conn.execute(
                    """
                    INSERT INTO contas_renovacao_token (conta_id, falhou_em, falhas, definitiva, motivo)
                    SELECT ?, ?, 1, ?, ? WHERE EXISTS (
                        SELECT 1 FROM contas_credenciais_nativas WHERE conta_id = ? AND access_token_enc = ?)
                    ON CONFLICT(conta_id) DO UPDATE SET falhou_em = excluded.falhou_em, falhas = falhas + 1,
                           definitiva = excluded.definitiva, motivo = excluded.motivo
                    """,
                    (conta_id, int(agora), int(definitiva), sanitizar_mensagem_meta(str(exc)),
                     conta_id, linha["access_token_enc"]),
                )
            resumo["falhas"] += 1
            continue
        with connect(cfg.db_path) as conn:
            # Se a pessoa colou outro token no meio do caminho, o dela fica.
            trocou = conn.execute(
                """
                UPDATE contas_credenciais_nativas SET access_token_enc = ?, expira_em = ?, atualizado_em = ?
                 WHERE conta_id = ? AND access_token_enc = ?
                """,
                (cifrado, novo["expira_em"], _iso_from_ts(agora), conta_id, linha["access_token_enc"]),
            ).rowcount
            if trocou:
                conn.execute("UPDATE contas_sociais SET expira_em = ? WHERE id = ?", (novo["expira_em"], conta_id))
                conn.execute("DELETE FROM contas_renovacao_token WHERE conta_id = ?", (conta_id,))
                registrar_auditoria(
                    conn, evento="token_instagram_renovado", usuario_id=None, username="trabalhador",
                    detalhe=f"{linha['nome']} · vale até {novo['expira_em'][:10]}",
                )
                resumo["renovados"] += 1
    return resumo


def avisos_instagram(
    cfg: AppConfig, marca_ids: tuple[int, ...] | list[int], *, clock: Callable[[], float] = time.time
) -> list[dict[str, Any]]:
    """O que impede ou vai impedir o Instagram de publicar, com o que fazer. Vazio quando está tudo certo."""
    if not marca_ids:
        return []
    agora = clock()
    marcas = ",".join("?" for _ in marca_ids)
    with connect(cfg.db_path) as conn:
        contas = conn.execute(
            f"""
            SELECT c.id, c.nome, cn.api_host, cn.expira_em, r.definitiva
              FROM contas_sociais c
              JOIN contas_credenciais_nativas cn ON cn.conta_id = c.id
              LEFT JOIN contas_renovacao_token r ON r.conta_id = c.id
             WHERE c.marca_id IN ({marcas}) AND c.ativa = 1 AND cn.provedor = ? ORDER BY c.nome, c.id
            """,
            (*marca_ids, NATIVE_PROVEDOR),
        ).fetchall()
        esperando = conn.execute(
            f"""
            SELECT c.nome, COUNT(*) AS n FROM ordens_envio o JOIN contas_sociais c ON c.id = o.conta_id
             WHERE o.marca_id IN ({marcas}) AND o.status IN ('intencao', 'aceita') AND o.detalhe LIKE ?
             GROUP BY c.id ORDER BY c.nome
            """,
            (*marca_ids, LIMITE_DIARIO_INICIO + "%"),
        ).fetchall()
    avisos: list[dict[str, Any]] = []
    trocar = "Gere outro token na Meta e cole em Redes, em Conectar Instagram."
    for c in contas:
        vence = _segundos(c["expira_em"])
        dia = f" em {c['expira_em'][8:10]}/{c['expira_em'][5:7]}" if vence else ""
        falhou = c["definitiva"] is not None
        if vence is not None and vence <= agora:
            avisos.append({"tom": "danger", "titulo": f"A chave de {c['nome']} venceu{dia}",
                           "texto": f"Nada é publicado nesta conta até você trocar. {trocar}"})
        elif falhou and c["definitiva"]:
            prazo = f"Ela ainda vale e vence{dia}." if dia else "Ela pode parar a qualquer momento."
            avisos.append({"tom": "danger", "titulo": f"A Meta não renovou a chave de {c['nome']}",
                           "texto": f"{prazo} {trocar}"})
        elif falhou:
            avisos.append({"tom": "warn", "titulo": f"A chave de {c['nome']} ainda não foi renovada",
                           "texto": "A Meta não respondeu. Tento de novo a cada 6 horas; por enquanto você não precisa "
                                    + (f"fazer nada. A chave atual vence{dia}." if dia else "fazer nada."), "sua_vez": False})
        elif vence is not None and vence - agora <= AVISAR_VENCIMENTO_COM:
            avisos.append({"tom": "warn", "titulo": f"A chave de {c['nome']} vence{dia}", "texto": trocar})
    if contas and not cfg.midia_alcancavel:
        avisos.append({"tom": "warn", "titulo": "Falta o endereço de mídia",
                       "texto": "O Instagram busca a foto num endereço público, e este painel só existe no seu "
                                "computador. O passo 6 de docs/conectar-instagram.md mostra como ligar sem expor o painel."})
    for linha in esperando:
        quantos = f"{linha['n']} post espera" if linha["n"] == 1 else f"{linha['n']} posts esperam"
        avisos.append({"tom": "warn", "titulo": f"{linha['nome']} chegou ao limite de publicações do Instagram",
                       "texto": f"{quantos} a vez. Tento de novo a cada 10 minutos; se passar de 2 horas do horário, "
                                "não publico sozinho e peço a sua decisão na Agenda.", "sua_vez": False})
    for aviso in avisos:
        # A primeira tela só mostra o que depende da pessoa; o resto fica em Redes.
        aviso.setdefault("sua_vez", True)
    return avisos


def iniciar_oauth_unificado(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    client: MetaInstagramClient | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[str, str]:
    """Inicia fluxo OAuth Unified Login (`config_id`), retornando `(url_autorizacao, binding_nonce)`.

    Vincula o `state` a `(usuario_id, sha256(binding_nonce))` para funcionar com `__Host-social_arcadya`
    em `SameSite=Strict` e sobreviver à rotação segura de `sessao_id`.
    """
    if not sessao.pode_gerir_redes:
        raise ContaAcessoErro("Apenas aprovadores podem conectar contas sociais.")
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise ContaAcessoErro("Marca não encontrada ou fora do escopo do usuário.")

    app_cfg = config_social.carregar_aplicativo_nativo(NATIVE_PROVEDOR, base_dir=cfg.apps_dir)
    if not app_cfg:
        raise MetaInstagramErro(
            "Configure App ID, App Secret e Configuration ID (config_id) antes de conectar via Unified Login."
        )

    state = secrets.token_urlsafe(32)
    binding_nonce = secrets.token_urlsafe(32)
    digest = hashlib.sha256(state.encode("ascii")).hexdigest()
    op_hash = hashlib.sha256(f"user:{int(sessao.usuario_id)}".encode("utf-8")).hexdigest()
    binding_hash = hashlib.sha256(binding_nonce.encode("ascii")).hexdigest()
    now = int(clock())
    with connect(cfg.db_path) as conn:
        conn.execute("DELETE FROM oauth_states WHERE expira_em <= ?", (now,))
        conn.execute(
            """
            INSERT INTO oauth_states (
                digest, operator_hash, usuario_id, binding_hash, provedor, marca_slug, expira_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                op_hash,
                int(sessao.usuario_id),
                binding_hash,
                NATIVE_PROVEDOR,
                marca["slug"],
                now + OAUTH_STATE_TTL,
            ),
        )

    cli = client or MetaInstagramClient(clock=clock)
    url = cli.gerar_url_oauth_unificado(
        app_id=app_cfg["app_id"],
        config_id=app_cfg["config_id"],
        redirect_uri=cfg.public_url + OAUTH_CALLBACK_PATH,
        state=state,
    )
    return url, binding_nonce


def verificar_estado_oauth_unificado(
    cfg: AppConfig,
    *,
    state: str,
    binding_nonce: str,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """Valida em modo read-only se `(state, binding_nonce)` corresponde a um fluxo pendente válido (não consome)."""
    if not isinstance(state, str) or not STATE_RE.fullmatch(state):
        return None
    if not isinstance(binding_nonce, str) or not BINDING_NONCE_RE.fullmatch(binding_nonce):
        return None
    digest = hashlib.sha256(state.encode("ascii")).hexdigest()
    expected_bind = hashlib.sha256(binding_nonce.encode("ascii")).hexdigest()
    now = int(clock())
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT marca_slug, usuario_id, binding_hash
              FROM oauth_states
             WHERE digest = ? AND provedor = ? AND expira_em > ?
            """,
            (digest, NATIVE_PROVEDOR, now),
        ).fetchone()
    if not row:
        return None
    stored_bind = str(row["binding_hash"] or "")
    uid = int(row["usuario_id"] or 0)
    if uid <= 0 or not stored_bind or not hmac.compare_digest(stored_bind, expected_bind):
        return None
    return {"marca_slug": str(row["marca_slug"]), "usuario_id": uid}


def concluir_oauth_unificado(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    state: str,
    code: str,
    binding_nonce: str,
    client: MetaInstagramClient | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Valida aprovador + binding cookie + state único, consome atomicamente e conclui conexão Meta."""
    if not sessao.pode_gerir_redes:
        raise ContaAcessoErro("Apenas aprovadores podem concluir conexão OAuth.")
    if not isinstance(state, str) or not STATE_RE.fullmatch(state):
        raise MetaInstagramErro("Solicitação OAuth inválida ou expirada.")
    if not isinstance(binding_nonce, str) or not BINDING_NONCE_RE.fullmatch(binding_nonce):
        raise MetaInstagramErro("Solicitação OAuth inválida ou expirada.")
    if not isinstance(code, str) or not code.strip() or len(code) > 4096:
        raise MetaInstagramErro("Código de autorização não recebido da Meta.")

    digest = hashlib.sha256(state.encode("ascii")).hexdigest()
    expected_bind = hashlib.sha256(binding_nonce.encode("ascii")).hexdigest()
    now = int(clock())

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT marca_slug, usuario_id, binding_hash
              FROM oauth_states
             WHERE digest = ? AND provedor = ? AND expira_em > ?
            """,
            (digest, NATIVE_PROVEDOR, now),
        ).fetchone()
        if not row:
            raise MetaInstagramErro("Solicitação OAuth inválida ou expirada.")
        stored_uid = int(row["usuario_id"] or 0)
        stored_bind = str(row["binding_hash"] or "")
        if (
            stored_uid <= 0
            or stored_uid != int(sessao.usuario_id)
            or not stored_bind
            or not hmac.compare_digest(stored_bind, expected_bind)
        ):
            raise MetaInstagramErro("Solicitação OAuth inválida ou expirada.")
        marca_slug = str(row["marca_slug"])
        marca_row = conn.execute(
            "SELECT id, ativa FROM marcas WHERE slug = ?",
            (marca_slug,),
        ).fetchone()
        if not marca_row or not marca_row["ativa"] or not sessao.tem_marca(int(marca_row["id"])):
            raise ContaAcessoErro("Marca não encontrada ou fora do escopo do usuário.")
        cur = conn.execute("DELETE FROM oauth_states WHERE digest = ?", (digest,))
        if cur.rowcount != 1:
            raise MetaInstagramErro("Solicitação OAuth inválida ou expirada.")

    app_cfg = config_social.carregar_aplicativo_nativo(NATIVE_PROVEDOR, base_dir=cfg.apps_dir)
    if not app_cfg:
        raise MetaInstagramErro("Credenciais do aplicativo Unified Login indisponíveis.")

    cli = client or MetaInstagramClient(clock=clock)
    troca = cli.trocar_codigo_oauth(
        app_id=app_cfg["app_id"],
        app_secret=app_cfg["secret"],
        redirect_uri=cfg.public_url + OAUTH_CALLBACK_PATH,
        code=code,
    )
    return conectar_por_token(
        cfg,
        sessao,
        marca_slug=marca_slug,
        access_token=troca["access_token"],
        client=cli,
        expira_em_fallback=troca["expira_em"],
        clock=clock,
    )


# --- Publicador Nativo Meta Instagram ---


class MetaInstagramPublicador(PublicadorSocial):
    """Publicador nativo de contas Instagram Unified Login / Token Direto sobre a Graph API Meta."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        client: MetaInstagramClient | None = None,
        clock: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self.client = client or MetaInstagramClient(clock=clock)
        self.clock = clock
        self.sleep_fn = sleep_fn

    def _carregar_credencial_por_conta_postiz_id(self, conta_postiz_id: str) -> dict[str, Any]:
        extrair_ig_user_id_conta(conta_postiz_id)
        with connect(self.cfg.db_path) as conn:
            row = conn.execute(
                "SELECT id, ativa, desconectada FROM contas_sociais WHERE postiz_id = ?",
                (conta_postiz_id,),
            ).fetchone()
        if not row or not row["ativa"] or row["desconectada"]:
            raise ContaDesconectadaErro("Conta Instagram nativa inativa ou desconectada.")
        try:
            cred = carregar_credencial_nativa(self.cfg, int(row["id"]))
        except (CriptoErro, ConfigErro):
            raise ContaDesconectadaErro("Credencial cifrada da conta Instagram indisponível.") from None
        if not cred:
            raise ContaDesconectadaErro("Credencial da conta Instagram não encontrada.")
        if cred["expira_em"]:
            exp_dt = _parse_utc(cred["expira_em"])
            now_dt = dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc)
            if exp_dt is not None and exp_dt <= now_dt:
                raise ContaDesconectadaErro("Token da conta Instagram expirou; reconecte em /redes.")
        return cred

    def _aguardar_prontos(self, api_host: str, container_ids: list[str], token: str, o_que: str) -> None:
        """Espera até 5 minutos por todos juntos: a Meta processa os itens de um carrossel ao mesmo tempo."""
        pausas = iter(ESPERAS_CONTEINER)
        for container_id in container_ids:
            while True:
                sc, st = self.client.consultar_status_container(api_host, container_id, token)
                if sc in ("FINISHED", "PUBLISHED"):
                    break
                if sc in ("ERROR", "EXPIRED"):
                    det = f" ({st})" if st else ""
                    raise MidiaRecusadaErro(f"Instagram recusou o processamento da mídia: {sc}{det}.")
                pausa = next(pausas, None)
                if pausa is None:
                    raise MetaInstagramErro(f"{AINDA_PROCESSANDO}{o_que} depois de 5 minutos. Nada saiu.")
                self.sleep_fn(pausa)

    def verificar_conexao(self) -> bool:
        try:
            contas = self.listar_contas()
            return any(not c.get("disabled") for c in contas)
        except Exception:
            return False

    def listar_contas(self) -> list[dict[str, Any]]:
        now_dt = dt.datetime.fromtimestamp(self.clock(), tz=dt.timezone.utc)
        with connect(self.cfg.db_path) as conn:
            rows = conn.execute(
                """
                SELECT c.id, c.postiz_id, c.nome, c.provedor, c.identificador_rede,
                       c.ativa, c.desconectada,
                       cn.expira_em AS cred_expira_em, cn.access_token_enc
                  FROM contas_sociais c
                  LEFT JOIN contas_credenciais_nativas cn ON cn.conta_id = c.id
                 WHERE c.provedor = ? AND c.ativa = 1
                 ORDER BY c.id ASC
                """,
                (NATIVE_PROVEDOR,),
            ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            disabled = bool(r["desconectada"]) or not bool(r["access_token_enc"])
            if not disabled and r["cred_expira_em"]:
                exp_dt = _parse_utc(r["cred_expira_em"])
                if exp_dt is not None and exp_dt <= now_dt:
                    disabled = True
            if not disabled:
                try:
                    chave = self.cfg.load_token_enc_key()
                    decifrar_segredo(
                        str(r["access_token_enc"]),
                        chave,
                        aad=montar_aad_conta(int(r["id"]), NATIVE_PROVEDOR),
                    )
                except Exception:
                    disabled = True
            out.append(
                {
                    "id": str(r["postiz_id"]),
                    "name": str(r["nome"] or ""),
                    "identifier": NATIVE_PROVEDOR,
                    "disabled": disabled,
                    "profile": str(r["identificador_rede"] or ""),
                }
            )
        return out

    def iniciar_oauth(self, provedor: str, *, env_aplicado: dict[str, bool] | None = None) -> dict[str, Any]:
        raise MetaInstagramErro("Use o fluxo nativo de Unified Login em /redes/instagram-unified/conectar.")

    def concluir_oauth(
        self,
        provedor: str,
        *,
        state: str,
        code: str,
        timezone: str = "-180",
        auth_code: str | None = None,
    ) -> dict[str, Any]:
        raise MetaInstagramErro("Use o fluxo nativo de callback Unified Login.")

    def selecionar_destino_intermediario(
        self,
        provedor: str,
        integracao_id: str,
        *,
        state: str,
        destino_id: str,
    ) -> dict[str, Any]:
        raise MetaInstagramErro("Seleção intermediária não se aplica ao conector nativo Instagram.")

    def enviar_midia(self, data: bytes, filename: str, mime_type: str) -> dict[str, Any]:
        if not data:
            raise MidiaRecusadaErro("Arquivo de mídia vazio.")
        # Mídias nativas Meta são puxadas diretamente pela URL assinada (/midia-pub/<token>).
        return {"id": "meta-c4", "path": ""}

    def _validar_url_midia(self, midia: dict[str, Any]) -> str:
        url = str(midia.get("midia_pub_url") or midia.get("path") or "").strip()
        if not url.startswith(self.cfg.midia_base_url.rstrip("/") + "/midia-pub/"):
            raise MidiaRecusadaErro("URL pública assinada de mídia inválida para publicação no Instagram.")
        return url

    def _exigir_vaga_no_limite(self, api_host: str, ig_user_id: str, token: str) -> None:
        try:
            limite = self.client.consultar_limite_publicacao(api_host, ig_user_id, token)
        except PublicadorIndisponivelErro:
            limite = None
        # Sem resposta clara, segue: quem aplica o limite é a própria Meta, no envio.
        if limite and limite[0] >= limite[1]:
            raise LimiteDiarioErro(
                f"{LIMITE_DIARIO_INICIO}{limite[1]} publicações em 24 horas e esta conta já usou todas. "
                "O post espera e tenta de novo a cada 10 minutos."
            )

    def criar_post(
        self,
        *,
        conta_id: str,
        provedor: str,
        texto: str,
        midias: list[dict[str, Any]],
        agendado_para: str | None = None,
        tipo: str = "now",
        settings: dict[str, Any] | None = None,
        antes_de_publicar: Callable[..., None] = sem_conferencia,
    ) -> dict[str, Any]:
        cred = self._carregar_credencial_por_conta_postiz_id(conta_id)
        api_host = cred["api_host"]
        ig_user_id = cred["ig_user_id"]
        token = cred["access_token"]

        cfg_opts = settings or {}
        alt_text = str(cfg_opts.get("alt_text") or "").strip()
        formato = str(cfg_opts.get("formato") or "").strip().lower()
        story = eh_formato_story(formato)
        o_que = "o vídeo" if any(str(m.get("mime_type") or "").startswith("video/") for m in midias) else "a imagem"

        if story and len(midias) != 1:
            raise MidiaRecusadaErro("Story do Instagram exige exatamente uma mídia.")
        if not midias:
            raise MidiaRecusadaErro("Instagram exige pelo menos uma mídia (imagem, carrossel ou vídeo).")
        if len(midias) > 20:
            raise MidiaRecusadaErro("Carrossel do Instagram aceita no máximo 20 itens.")
        caption = str(texto or "")
        if not story and len(caption) > 2200:
            raise MidiaRecusadaErro("Legenda excede o limite de 2.200 caracteres do Instagram.")
        if not self.cfg.midia_alcancavel:
            raise MidiaRecusadaErro(SEM_ENDERECO_DE_MIDIA)
        self._exigir_vaga_no_limite(api_host, ig_user_id, token)

        if story:
            item = midias[0]
            mime = str(item.get("mime_type") or "").strip().lower()
            url_field = STORY_URL_FIELDS.get(mime)
            if not url_field:
                raise MidiaRecusadaErro("Story do Instagram exige imagem JPEG ou vídeo MP4.")
            payload = {"media_type": STORY_MEDIA_TYPE, url_field: self._validar_url_midia(item)}
        elif len(midias) >= 2:
            # Carrossel (2–20 itens)
            child_ids: list[str] = []
            for item in midias:
                url = self._validar_url_midia(item)
                mime = str(item.get("mime_type") or "").strip().lower()
                if mime.startswith("video/"):
                    child_payload = {
                        "media_type": "VIDEO",
                        "video_url": url,
                        "is_carousel_item": "true",
                    }
                else:
                    child_payload = {
                        "image_url": url,
                        "is_carousel_item": "true",
                    }
                    if alt_text:
                        child_payload["alt_text"] = alt_text
                child_ids.append(self.client.criar_container_midia(api_host, ig_user_id, token, payload=child_payload))
            self._aguardar_prontos(api_host, child_ids, token, o_que)

            payload = {
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption,
            }
        else:
            item = midias[0]
            url = self._validar_url_midia(item)
            mime = str(item.get("mime_type") or "").strip().lower()
            is_video = mime.startswith("video/") or formato in ("video", "reels")
            if is_video:
                payload = {
                    "media_type": "REELS",
                    "video_url": url,
                    "caption": caption,
                    "share_to_feed": "true",
                }
            else:
                payload = {
                    "image_url": url,
                    "caption": caption,
                }
                if alt_text:
                    payload["alt_text"] = alt_text
        if cfg_opts.get("feito_com_ia"):
            payload["is_ai_generated"] = "true"  # só no contêiner do post: no item de carrossel, a Meta devolve erro
        creation_id = self.client.criar_container_midia(api_host, ig_user_id, token, payload=payload)
        self._aguardar_prontos(api_host, [creation_id], token, o_que)
        # A Meta pode levar minutos processando. Se o ok caiu nesse tempo, o contêiner fica lá e vence sozinho.
        antes_de_publicar(creation_id)
        media_id = self.client.publicar_container(api_host, ig_user_id, creation_id, token)

        if story:
            # Stories são efêmeros: o ID retornado por media_publish é o recibo.
            return {
                "postiz_id": f"{NATIVE_POST_PREFIX}{media_id}",
                "integration_id": conta_id,
                "rede_post_id": media_id,
                "rede_url": None,
                "state": "PUBLISHED",
                "media_type": STORY_MEDIA_TYPE,
            }

        permalink: str | None = None
        try:
            det = self.client.consultar_midia_publicada(api_host, media_id, token)
            if det and det.get("permalink"):
                permalink = str(det["permalink"])
        except PublicadorErro:
            permalink = None

        return {
            "postiz_id": f"{NATIVE_POST_PREFIX}{media_id}",
            "integration_id": conta_id,
            "rede_post_id": media_id,
            "rede_url": permalink,
            "state": "PUBLISHED" if permalink else "QUEUE",
        }

    def consultar_conteiner(self, conta_id: str, conteiner_id: str) -> str:
        cred = self._carregar_credencial_por_conta_postiz_id(conta_id)
        return self.client.consultar_status_container(cred["api_host"], conteiner_id, cred["access_token"])[0]

    def consultar_post(
        self,
        postiz_id: str | None,
        *,
        conta_id: str,
        provedor: str,
        inicio: str,
        fim: str,
        texto_busca: str | None = None,
        excluir_ids: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        if postiz_id and eh_agendamento_nativo_meta(postiz_id):
            return None

        cred = self._carregar_credencial_por_conta_postiz_id(conta_id)
        api_host = cred["api_host"]
        ig_user_id = cred["ig_user_id"]
        token = cred["access_token"]

        if postiz_id:
            media_id = extrair_media_id_post(postiz_id)
            det = self.client.consultar_midia_publicada(api_host, media_id, token)
            if not det:
                return None
            return {
                "id": f"{NATIVE_POST_PREFIX}{media_id}",
                "state": "PUBLISHED",
                "release_id": media_id,
                "release_url": det.get("permalink"),
                "integration_id": conta_id,
                "provider_identifier": NATIVE_PROVEDOR,
            }

        # Reconciliação de ordem `incerta` (sem postiz_id): lista mídias recentes, ignora já reivindicadas, fail-closed em ambiguidade
        if texto_busca is None:
            return None
        excl_raw: set[str] = set()
        for raw_ex in excluir_ids or ():
            s = str(raw_ex or "").strip()
            if not s:
                continue
            excl_raw.add(s)
            if s.startswith(NATIVE_POST_PREFIX):
                excl_raw.add(s[len(NATIVE_POST_PREFIX):])

        ini_dt = _parse_utc(inicio)
        fim_dt = _parse_utc(fim)
        recentes = self.client.listar_midias_recentes(api_host, ig_user_id, token, limit=10)
        candidatos: list[dict[str, Any]] = []
        for item in recentes:
            mid = str(item.get("id") or "").strip()
            if not MEDIA_ID_RE.fullmatch(mid):
                continue
            if mid in excl_raw or f"{NATIVE_POST_PREFIX}{mid}" in excl_raw:
                continue
            if str(item.get("caption") or "") != texto_busca:
                continue
            ts_dt = _parse_utc(item.get("timestamp"))
            if ts_dt is not None:
                if ini_dt is not None and ts_dt < ini_dt:
                    continue
                if fim_dt is not None and ts_dt > fim_dt:
                    continue
            candidatos.append(
                {
                    "id": f"{NATIVE_POST_PREFIX}{mid}",
                    "state": "PUBLISHED",
                    "release_id": mid,
                    "release_url": str(item.get("permalink") or "").strip() or None,
                    "integration_id": conta_id,
                    "provider_identifier": NATIVE_PROVEDOR,
                }
            )
        # Fail-closed contra ambiguidade: só reconcilia se correspondência for única!
        return candidatos[0] if len(candidatos) == 1 else None

    def cancelar_post(self, postiz_id: str) -> bool:
        # Ordem agendada localmente (ainda não enviada à Meta) pode ser cancelada com segurança.
        if eh_agendamento_nativo_meta(postiz_id):
            return True
        # Post já publicado na Meta não pode ser cancelado via fila.
        return False

    def consultar_metricas_post(self, postiz_id: str, *, dias: int = 7) -> list[dict[str, Any]]:
        media_id = extrair_media_id_post(postiz_id)
        with connect(self.cfg.db_path) as conn:
            row = conn.execute(
                """
                SELECT o.conta_id, c.postiz_id AS conta_postiz_id
                  FROM ordens_envio o
                  JOIN contas_sociais c ON c.id = o.conta_id
                 WHERE o.postiz_post_id = ? OR o.rede_post_id = ?
                 ORDER BY o.id DESC
                 LIMIT 1
                """,
                (postiz_id, media_id),
            ).fetchone()
        if not row:
            raise MetaInstagramErro("Ordem/conta nativa não encontrada para consulta de métricas.")
        cred = self._carregar_credencial_por_conta_postiz_id(str(row["conta_postiz_id"]))
        return self.client.consultar_insights_midia(cred["api_host"], media_id, cred["access_token"])
