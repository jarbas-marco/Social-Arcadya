"""Contrato único do publicador social: PostizPublicador (v2.26.0) e FakePublicador."""
from __future__ import annotations

import abc
import datetime as dt
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests

from app.config import AppConfig, destino_postiz_permitido
from app.redes_catalogo import obter_rede_por_provedor

PLACEHOLDER_CLIENT_VALUES = frozenset({"undefined", "null", "none", "fake", "placeholder", "test", "changeme"})


class PublicadorErro(RuntimeError):
    """Erro genérico na comunicação com o publicador."""


class PublicadorIndisponivelErro(PublicadorErro):
    """Publicador inacessível antes de efetuar mutação externa."""


class LimiteRedeErro(PublicadorErro):
    """A rede recusou a chamada por excesso de uso; nada foi publicado e dá para tentar de novo mais tarde."""


class PublicadorTimeoutErro(PublicadorErro):
    """Timeout ou queda de rede após iniciar envio — exige reconciliação (estado incerta)."""


class ContaDesconectadaErro(PublicadorErro):
    """Conta ausente ou desabilitada no publicador."""


class MidiaRecusadaErro(PublicadorErro):
    """Publicador recusou o upload ou o formato da mídia."""


def sem_conferencia(conteiner: str | None = None) -> None:
    """Para quem usa o publicador fora de uma ordem, como nos testes do conector."""


class PublicadorSocial(abc.ABC):
    """Interface única do publicador desacoplada do motor subjacente."""

    @abc.abstractmethod
    def verificar_conexao(self) -> bool:
        """Verifica se o publicador responde autenticado (`/api/public/v1/is-connected`)."""

    @abc.abstractmethod
    def listar_contas(self) -> list[dict[str, Any]]:
        """Lista contas/integrações no publicador."""

    @abc.abstractmethod
    def iniciar_oauth(self, provedor: str, *, env_aplicado: dict[str, bool] | None = None) -> dict[str, Any]:
        """Solicita URL de autorização OAuth validando antes se o app da rede está configurado."""

    @abc.abstractmethod
    def concluir_oauth(
        self,
        provedor: str,
        *,
        state: str,
        code: str,
        timezone: str = "-180",
        auth_code: str | None = None,
    ) -> dict[str, Any]:
        """Troca código OAuth server-to-server (mapeando auth_code->code no TikTok)."""

    @abc.abstractmethod
    def selecionar_destino_intermediario(
        self,
        provedor: str,
        integracao_id: str,
        *,
        state: str,
        destino_id: str,
    ) -> dict[str, Any]:
        """Conclui seleção de Página/Canal para provedores com `isBetweenSteps=true`."""

    @abc.abstractmethod
    def enviar_midia(self, data: bytes, filename: str, mime_type: str) -> dict[str, Any]:
        """Envia mídia ao armazenamento do publicador."""

    @abc.abstractmethod
    def criar_post(
        self,
        *,
        conta_id: str,
        provedor: str,
        texto: str,
        midias: list[dict[str, Any]],
        agendado_para: str | None = None,
        tipo: str = "schedule",
        settings: dict[str, Any] | None = None,
        antes_de_publicar: Callable[..., None] = sem_conferencia,
    ) -> dict[str, Any]:
        """Publica e retorna postiz_id (não prova publicação).

        `antes_de_publicar` tem de ser chamado colado ao pedido que põe o post no ar. Se levantar, nada sai.
        Quem tem um ID para perguntar depois se o post saiu passa esse ID nela.
        """

    def consultar_conteiner(self, conta_id: str, conteiner_id: str) -> str:
        """O que a rede diz do contêiner: PUBLISHED, FINISHED, EXPIRED, ERROR ou IN_PROGRESS. Vazio: não sabe."""
        return ""

    @abc.abstractmethod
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
        """Consulta status e recibo nativo (`release_id`, `release_url`) no publicador."""

    @abc.abstractmethod
    def cancelar_post(self, postiz_id: str) -> bool:
        """Cancela um post ainda não publicado no publicador."""

    @abc.abstractmethod
    def consultar_metricas_post(self, postiz_id: str, *, dias: int = 7) -> list[dict[str, Any]]:
        """Consulta métricas nativas por post (`GET /api/public/v1/analytics/post/:postId`)."""


class PostizPublicador(PublicadorSocial):
    """Implementação real do contrato sobre a API do Postiz v2.26.0 (HTTP em loopback ou na rede do compose)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key_path: Path | None = None,
        api_key: str | None = None,
        public_url: str,
        timeout: tuple[float, float] = (3.0, 30.0),
    ) -> None:
        if not destino_postiz_permitido(base_url):
            raise PublicadorErro("Postiz deve usar HTTP em loopback ou no nome de um serviço da mesma rede do compose.")
        self.base_url = base_url.rstrip("/")
        self.api_key_path = Path(api_key_path) if api_key_path is not None else None
        self._api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else None
        self.public_url = public_url.rstrip("/")
        self.timeout = timeout

    def _ler_api_key(self) -> str:
        if self._api_key:
            return self._api_key
        if self.api_key_path is None or not self.api_key_path.is_file():
            raise PublicadorIndisponivelErro("Chave de API do Postiz indisponível.")
        key = self.api_key_path.read_text(encoding="utf-8").strip()
        if not key or "\n" in key:
            raise PublicadorIndisponivelErro("Chave de API do Postiz inválida.")
        return key

    def _http(
        self,
        method: str,
        path: str,
        *,
        use_api_key: bool = True,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        json_body: Any = None,
        mutating_post: bool = False,
    ) -> tuple[int, Any]:
        req_headers = {"Accept": "application/json"}
        if use_api_key:
            # Postiz v2.26.0 Public API exige chave direta no header Authorization (sem Bearer)
            req_headers["Authorization"] = self._ler_api_key()
        if headers:
            req_headers.update(headers)
        try:
            with requests.Session() as session:
                session.trust_env = False
                resp = session.request(
                    method,
                    self.base_url + path,
                    headers=req_headers,
                    data=data,
                    json=json_body,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
        except requests.Timeout as exc:
            if mutating_post:
                raise PublicadorTimeoutErro("Tempo esgotado após envio ao Postiz; reconciliar antes de repetir.") from exc
            raise PublicadorIndisponivelErro("Tempo esgotado ao consultar o Postiz.") from exc
        except requests.RequestException as exc:
            if mutating_post:
                raise PublicadorTimeoutErro("Falha de rede durante envio ao Postiz; reconciliar antes de repetir.") from exc
            raise PublicadorIndisponivelErro("Postiz indisponível.") from exc

        if 300 <= resp.status_code < 400:
            raise PublicadorErro(f"Redirect inesperado do Postiz (HTTP {resp.status_code}).")
        body: Any = None
        if resp.content:
            try:
                body = resp.json()
            except ValueError:
                body = None
        return resp.status_code, body

    def verificar_conexao(self) -> bool:
        try:
            status, body = self._http("GET", "/api/public/v1/is-connected")
        except PublicadorErro:
            return False
        if status != 200:
            return False
        if isinstance(body, dict) and "connected" in body:
            return bool(body["connected"])
        return True

    def listar_contas(self) -> list[dict[str, Any]]:
        status, body = self._http("GET", "/api/public/v1/integrations")
        if not (200 <= status < 300) or not isinstance(body, list):
            raise PublicadorErro(f"Postiz recusou listagem de integrações (HTTP {status}).")
        out: list[dict[str, Any]] = []
        for item in body:
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
                out.append(
                    {
                        "id": item["id"],
                        "name": str(item.get("name") or ""),
                        "identifier": str(item.get("identifier") or ""),
                        "disabled": bool(item.get("disabled", False)),
                        "profile": str(item.get("profile") or ""),
                    }
                )
        return out

    def iniciar_oauth(self, provedor: str, *, env_aplicado: dict[str, bool] | None = None) -> dict[str, Any]:
        rede = obter_rede_por_provedor(provedor)
        if not rede or not rede.get("callback_path"):
            raise PublicadorErro(f"Provedor não suportado para OAuth: {provedor}")
        if env_aplicado is not None:
            faltantes = [k for k in (rede.get("env_keys") or []) if not env_aplicado.get(k)]
            if faltantes:
                raise PublicadorErro(
                    f"Variáveis do aplicativo ausentes para {rede['nome']}: {', '.join(faltantes)}."
                )

        status, body = self._http("GET", f"/api/public/v1/social/{provedor}")
        if not (200 <= status < 300) or not isinstance(body, dict) or not isinstance(body.get("url"), str):
            raise PublicadorErro(f"Postiz não retornou URL OAuth válida para {provedor} (HTTP {status}).")

        url = body["url"]
        parsed = urlsplit(url)
        expected_host = (rede.get("oauth_host") or "").strip().lower()
        if parsed.scheme != "https" or not expected_host or (parsed.netloc or "").lower() != expected_host:
            raise PublicadorErro("Host ou esquema OAuth retornado pelo Postiz diverge da configuração esperada.")
        pairs = parse_qsl(parsed.query, keep_blank_values=True)

        def _one(param_name: str) -> str:
            vals = [v for k, v in pairs if k == param_name]
            if len(vals) != 1 or not vals[0].strip():
                raise PublicadorErro(
                    f"Parâmetro OAuth obrigatório ausente ou duplicado ({param_name}) para {rede['nome']}."
                )
            return vals[0].strip()

        client_param = rede.get("client_param")
        if client_param:
            client_val = _one(client_param)
            if client_val.lower() in PLACEHOLDER_CLIENT_VALUES:
                raise PublicadorErro(
                    f"Postiz gerou URL com credencial vazia/undefined ({client_param}) para {rede['nome']}."
                )
        expected_cb = self.public_url + rede["callback_path"]
        if rede.get("oauth_version") == "1.0a":
            state_val = _one("oauth_token")
        else:
            if _one("redirect_uri") != expected_cb:
                raise PublicadorErro("Callback URI retornado pelo Postiz diverge da configuração esperada.")
            state_val = _one("state")
        return {"url": url, "state": state_val, "is_between_steps": bool(rede.get("is_between_steps"))}

    def concluir_oauth(
        self,
        provedor: str,
        *,
        state: str,
        code: str,
        timezone: str = "-180",
        auth_code: str | None = None,
    ) -> dict[str, Any]:
        rede = obter_rede_por_provedor(provedor)
        if not rede:
            raise PublicadorErro(f"Provedor não suportado: {provedor}")
        if provedor == "tiktok-business":
            if code and auth_code and code != auth_code:
                raise PublicadorErro("Parâmetros conflitantes (code e auth_code) no callback TikTok.")
            codigo_efetivo = auth_code or code
        else:
            codigo_efetivo = code
        if not isinstance(state, str) or not state or not isinstance(codigo_efetivo, str) or not codigo_efetivo:
            raise PublicadorErro("State ou código OAuth ausente.")

        status, body = self._http(
            "POST",
            f"/api/integrations/social-connect/{provedor}",
            use_api_key=False,
            json_body={"state": state, "code": codigo_efetivo, "timezone": str(timezone)},
        )
        if not (200 <= status < 300) or not isinstance(body, dict):
            raise PublicadorErro(f"Troca OAuth recusada pelo Postiz (HTTP {status}).")
        return {
            "id": str(body.get("id") or ""),
            "internal_id": str(body.get("internalId") or ""),
            "provider_identifier": str(body.get("providerIdentifier") or provedor),
            "between_steps": bool(body.get("inBetweenSteps") or rede.get("is_between_steps")),
            "choices": body.get("choices") if isinstance(body.get("choices"), list) else [],
        }

    def selecionar_destino_intermediario(
        self,
        provedor: str,
        integracao_id: str,
        *,
        state: str,
        destino_id: str,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", integracao_id or ""):
            raise PublicadorErro("ID de integração inválido.")
        status, body = self._http(
            "POST",
            f"/api/integrations/public/provider/{integracao_id}/connect",
            use_api_key=True,
            json_body={"state": state, "id": destino_id, "provider": provedor},
        )
        if not (200 <= status < 300) or not isinstance(body, dict):
            raise PublicadorErro(f"Seleção de destino intermediário recusada (HTTP {status}).")
        return body

    def enviar_midia(self, data: bytes, filename: str, mime_type: str) -> dict[str, Any]:
        if not data:
            raise MidiaRecusadaErro("Arquivo de mídia vazio.")
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or "media.bin")
        boundary = "social-arcadya-" + uuid.uuid4().hex
        payload = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("utf-8")
        status, body = self._http(
            "POST",
            "/api/public/v1/upload",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            data=payload,
        )
        if not (200 <= status < 300) or not isinstance(body, dict) or not body.get("id") or not body.get("path"):
            raise MidiaRecusadaErro(f"Postiz recusou o upload de mídia (HTTP {status}).")
        return {"id": str(body["id"]), "path": str(body["path"])}

    def criar_post(
        self,
        *,
        conta_id: str,
        provedor: str,
        texto: str,
        midias: list[dict[str, Any]],
        agendado_para: str | None = None,
        tipo: str = "schedule",
        settings: dict[str, Any] | None = None,
        antes_de_publicar: Callable[..., None] = sem_conferencia,
    ) -> dict[str, Any]:
        if tipo not in ("now", "schedule", "draft"):
            raise PublicadorErro(f"Tipo de post inválido: {tipo}")
        date_val = agendado_para or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        images = [{"id": str(m["id"]), "path": str(m["path"])} for m in midias]
        post_settings = dict(settings or {})
        primeiro_comentario = str(post_settings.pop("__primeiro_comentario", "") or "").strip()
        post_settings.setdefault("__type", provedor)
        valores_post = [{"content": texto, "image": images}]
        if primeiro_comentario:
            valores_post.append({"content": primeiro_comentario, "image": []})
        body = {
            "type": tipo,
            "date": date_val,
            "shortLink": False,
            "tags": [],
            "posts": [
                {
                    "integration": {"id": conta_id},
                    "value": valores_post,
                    "settings": post_settings,
                }
            ],
        }
        antes_de_publicar()
        status, resp = self._http(
            "POST",
            "/api/public/v1/posts",
            headers={"Content-Type": "application/json"},
            data=json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            mutating_post=True,
        )
        # Erro interno ou resposta sem recibo não prova que o post deixou de sair: vira dúvida, nunca nova tentativa.
        if status >= 500:
            raise PublicadorTimeoutErro(f"O Postiz falhou durante o envio (HTTP {status}); conferir antes de repetir.")
        if not (200 <= status < 300):
            raise PublicadorErro(f"Postiz recusou a criação do post (HTTP {status}).")
        if not isinstance(resp, list) or len(resp) != 1 or not isinstance(resp[0], dict):
            raise PublicadorTimeoutErro("O Postiz respondeu sem recibo; conferir antes de repetir.")
        rec = resp[0]
        if rec.get("integration") != conta_id or not rec.get("postId"):
            raise PublicadorTimeoutErro("O recibo do Postiz não corresponde à conta; conferir antes de repetir.")
        return {"postiz_id": str(rec["postId"]), "integration_id": conta_id}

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
        qs = urlencode({"startDate": inicio, "endDate": fim})
        status, body = self._http("GET", f"/api/public/v1/posts?{qs}")
        if not (200 <= status < 300) or not isinstance(body, dict):
            raise PublicadorErro(f"Falha ao consultar posts no Postiz (HTTP {status}).")
        posts = body.get("posts") if isinstance(body.get("posts"), list) else []
        excl = set(excluir_ids or ())
        candidatos: list[dict[str, Any]] = []
        for item in posts:
            if not isinstance(item, dict):
                continue
            integ = item.get("integration") if isinstance(item.get("integration"), dict) else {}
            if integ.get("id") != conta_id:
                continue
            if integ.get("providerIdentifier") and integ.get("providerIdentifier") != provedor:
                continue
            iid = str(item.get("id") or "")
            if postiz_id:
                if iid != postiz_id:
                    continue
            elif texto_busca is not None:
                if iid in excl:
                    continue
                if str(item.get("content") or "") != texto_busca:
                    continue
            else:
                continue
            candidatos.append(
                {
                    "id": iid,
                    "state": str(item.get("state") or "").upper(),
                    "release_id": str(item.get("releaseId") or "") or None,
                    "release_url": str(item.get("releaseURL") or "") or None,
                    "integration_id": str(integ.get("id") or ""),
                    "provider_identifier": str(integ.get("providerIdentifier") or provedor),
                }
            )
        if postiz_id:
            return candidatos[0] if candidatos else None
        # Sem postiz_id: exige correspondência única entre posts não reivindicados (fail-closed contra ambiguidade)
        return candidatos[0] if len(candidatos) == 1 else None

    def cancelar_post(self, postiz_id: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", postiz_id or ""):
            raise PublicadorErro("ID Postiz inválido para cancelamento.")
        status, _ = self._http("DELETE", f"/api/public/v1/posts/{postiz_id}")
        return 200 <= status < 300

    def consultar_metricas_post(self, postiz_id: str, *, dias: int = 7) -> list[dict[str, Any]]:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", postiz_id or ""):
            raise PublicadorErro("ID Postiz inválido para consulta de métricas.")
        dias_ok = max(1, min(int(dias), 90))
        qs = urlencode({"date": str(dias_ok)})
        status, body = self._http("GET", f"/api/public/v1/analytics/post/{postiz_id}?{qs}")
        if not (200 <= status < 300):
            raise PublicadorErro(f"Postiz recusou consulta de métricas do post (HTTP {status}).")
        if isinstance(body, list):
            return [item for item in body if isinstance(item, dict)]
        if isinstance(body, dict):
            return [body]
        return []


class FakePublicador(PublicadorSocial):
    """Publicador em memória completo para testes determinísticos (incluindo falhas e timeouts)."""

    def __init__(self, *, public_url: str = "https://social.exemplo.com.br") -> None:
        self.public_url = public_url.rstrip("/")
        self.conectado: bool = True
        self.contas: dict[str, dict[str, Any]] = {}
        self.midias: list[dict[str, Any]] = []
        self.posts: dict[str, dict[str, Any]] = {}
        self.chamadas: list[tuple[str, dict[str, Any]]] = []
        # Injeção de falhas para testes
        self.simular_timeout_post: bool = False
        self.timeout_post_criado_no_servidor: bool = False
        self.recusar_midia: bool = False
        self.recusar_post_erro: str | None = None
        self.estado_inicial_post: str = "QUEUE"
        self.env_aplicado_fake: dict[str, bool] = {}
        self.metricas_posts: dict[str, list[dict[str, Any]]] = {}
        self.erro_metricas_post: str | None = None

    def adicionar_conta(self, conta_id: str, provedor: str, nome: str = "Conta Teste", *, disabled: bool = False) -> None:
        self.contas[conta_id] = {
            "id": conta_id,
            "identifier": provedor,
            "name": nome,
            "disabled": disabled,
            "profile": f"@{nome.lower().replace(' ', '_')}",
        }

    def desconectar_conta(self, conta_id: str) -> None:
        if conta_id in self.contas:
            self.contas[conta_id]["disabled"] = True

    def marcar_publicado(self, postiz_id: str, *, release_id: str, release_url: str) -> None:
        self.posts[postiz_id]["state"] = "PUBLISHED"
        self.posts[postiz_id]["release_id"] = release_id
        self.posts[postiz_id]["release_url"] = release_url

    def marcar_falhou(self, postiz_id: str) -> None:
        self.posts[postiz_id]["state"] = "FAILED"

    def verificar_conexao(self) -> bool:
        self.chamadas.append(("verificar_conexao", {}))
        return self.conectado

    def listar_contas(self) -> list[dict[str, Any]]:
        self.chamadas.append(("listar_contas", {}))
        if not self.conectado:
            raise PublicadorIndisponivelErro("FakePublicador desconectado.")
        return [dict(c) for c in self.contas.values()]

    def iniciar_oauth(self, provedor: str, *, env_aplicado: dict[str, bool] | None = None) -> dict[str, Any]:
        self.chamadas.append(("iniciar_oauth", {"provedor": provedor}))
        rede = obter_rede_por_provedor(provedor)
        if not rede or not rede.get("callback_path"):
            raise PublicadorErro(f"Provedor não suportado: {provedor}")
        check_env = env_aplicado if env_aplicado is not None else self.env_aplicado_fake
        faltantes = [k for k in (rede.get("env_keys") or []) if not check_env.get(k)]
        if faltantes:
            raise PublicadorErro(f"Variáveis ausentes para {rede['nome']}: {', '.join(faltantes)}")
        state = "fake-state-" + uuid.uuid4().hex[:12]
        qs = urlencode(
            {
                "state": state,
                "redirect_uri": self.public_url + rede["callback_path"],
                rede["client_param"] or "client_id": "app-id-de-teste-123",
            }
        )
        return {
            "url": f"https://{rede['oauth_host']}/oauth/authorize?{qs}",
            "state": state,
            "is_between_steps": bool(rede.get("is_between_steps")),
        }

    def concluir_oauth(
        self,
        provedor: str,
        *,
        state: str,
        code: str,
        timezone: str = "-180",
        auth_code: str | None = None,
    ) -> dict[str, Any]:
        self.chamadas.append(("concluir_oauth", {"provedor": provedor, "has_auth_code": bool(auth_code)}))
        rede = obter_rede_por_provedor(provedor)
        if not rede:
            raise PublicadorErro(f"Provedor não suportado: {provedor}")
        if provedor == "tiktok-business":
            if code and auth_code and code != auth_code:
                raise PublicadorErro("Conflito entre code e auth_code.")
            code = auth_code or code
        if not state or not code:
            raise PublicadorErro("State ou código inválido.")
        cid = f"fake-{provedor}-{len(self.contas) + 1}"
        if rede.get("is_between_steps"):
            return {
                "id": cid,
                "internal_id": "pending-selection",
                "provider_identifier": provedor,
                "between_steps": True,
                "choices": [{"id": "page-1", "name": "Página Oficial"}],
            }
        self.adicionar_conta(cid, provedor, f"Conta {rede['nome']}")
        return {
            "id": cid,
            "internal_id": f"native-{cid}",
            "provider_identifier": provedor,
            "between_steps": False,
            "choices": [],
        }

    def selecionar_destino_intermediario(
        self,
        provedor: str,
        integracao_id: str,
        *,
        state: str,
        destino_id: str,
    ) -> dict[str, Any]:
        self.chamadas.append(("selecionar_destino", {"provedor": provedor, "integracao_id": integracao_id, "destino_id": destino_id}))
        self.adicionar_conta(integracao_id, provedor, f"Destino {destino_id}")
        return {"id": integracao_id, "destino_id": destino_id, "connected": True}

    def enviar_midia(self, data: bytes, filename: str, mime_type: str) -> dict[str, Any]:
        self.chamadas.append(("enviar_midia", {"filename": filename, "mime_type": mime_type, "bytes": len(data)}))
        if self.recusar_midia:
            raise MidiaRecusadaErro("Mídia recusada pelo publicador fake.")
        mid = f"media-{len(self.midias) + 1}"
        ext = Path(filename).suffix or ".bin"
        item = {
            "id": mid,
            "path": f"{self.public_url}/uploads/2026/11/26/{mid}{ext}",
            "mime_type": mime_type,
            "bytes": len(data),
            "data": data,
        }
        self.midias.append(item)
        return {"id": item["id"], "path": item["path"]}

    def criar_post(
        self,
        *,
        conta_id: str,
        provedor: str,
        texto: str,
        midias: list[dict[str, Any]],
        agendado_para: str | None = None,
        tipo: str = "schedule",
        settings: dict[str, Any] | None = None,
        antes_de_publicar: Callable[..., None] = sem_conferencia,
    ) -> dict[str, Any]:
        antes_de_publicar()
        self.chamadas.append(("criar_post", {"conta_id": conta_id, "provedor": provedor, "tipo": tipo, "agendado_para": agendado_para}))
        conta = self.contas.get(conta_id)
        if not conta or conta.get("disabled"):
            raise ContaDesconectadaErro("Conta desconectada no FakePublicador.")
        if self.recusar_post_erro:
            raise PublicadorErro(self.recusar_post_erro)
        if self.simular_timeout_post:
            if self.timeout_post_criado_no_servidor:
                pid = f"postiz-lost-{len(self.posts) + 1}"
                self.posts[pid] = {
                    "id": pid,
                    "integration_id": conta_id,
                    "provider_identifier": provedor,
                    "content": texto,
                    "state": self.estado_inicial_post,
                    "release_id": None,
                    "release_url": None,
                    "agendado_para": agendado_para,
                    "tipo": tipo,
                    "midias": midias,
                    "settings": settings or {},
                }
            raise PublicadorTimeoutErro("Resposta perdida após POST (simulação).")

        pid = f"postiz-{len(self.posts) + 1}"
        self.posts[pid] = {
            "id": pid,
            "integration_id": conta_id,
            "provider_identifier": provedor,
            "content": texto,
            "state": self.estado_inicial_post,
            "release_id": None,
            "release_url": None,
            "agendado_para": agendado_para,
            "tipo": tipo,
            "midias": midias,
            "settings": {k: v for k, v in (settings or {}).items() if k != "__primeiro_comentario"},
            "primeiro_comentario": str((settings or {}).get("__primeiro_comentario") or "").strip(),
        }
        return {"postiz_id": pid, "integration_id": conta_id}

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
        self.chamadas.append(("consultar_post", {"postiz_id": postiz_id, "conta_id": conta_id}))
        excl = set(excluir_ids or ())
        candidatos = []
        for item in self.posts.values():
            if item["integration_id"] != conta_id or item["provider_identifier"] != provedor:
                continue
            if postiz_id:
                if item["id"] == postiz_id:
                    return dict(item)
            elif texto_busca is not None:
                if item["id"] in excl:
                    continue
                if item["content"] == texto_busca:
                    candidatos.append(dict(item))
        return candidatos[0] if len(candidatos) == 1 else None

    def definir_metricas_post(self, postiz_id: str, metricas: list[dict[str, Any]] | dict[str, Any]) -> None:
        if isinstance(metricas, dict):
            self.metricas_posts[postiz_id] = [
                {"label": str(k), "data": [{"total": str(v), "date": "2026-11-26"}], "percentageChange": 0}
                for k, v in metricas.items()
            ]
        else:
            self.metricas_posts[postiz_id] = list(metricas)

    def cancelar_post(self, postiz_id: str) -> bool:
        self.chamadas.append(("cancelar_post", {"postiz_id": postiz_id}))
        if postiz_id in self.posts:
            self.posts[postiz_id]["state"] = "CANCELLED"
            return True
        return False

    def consultar_metricas_post(self, postiz_id: str, *, dias: int = 7) -> list[dict[str, Any]]:
        self.chamadas.append(("consultar_metricas_post", {"postiz_id": postiz_id, "dias": dias}))
        if not self.conectado:
            raise PublicadorIndisponivelErro("FakePublicador desconectado.")
        if self.erro_metricas_post:
            raise PublicadorErro(self.erro_metricas_post)
        return [dict(item) for item in self.metricas_posts.get(postiz_id, [])]


class PostizDesligado(PublicadorSocial):
    """Postiz não configurado: sem contas, sem rede e com motivo legível se algo tentar usá-lo."""

    MOTIVO = "Postiz não configurado: esta rede é experimental e está desligada."

    def _recusar(self, *_args: Any, **_kwargs: Any) -> Any:
        raise PublicadorIndisponivelErro(self.MOTIVO)

    def verificar_conexao(self) -> bool:
        return False

    def listar_contas(self) -> list[dict[str, Any]]:
        return []

    iniciar_oauth = _recusar
    concluir_oauth = _recusar
    selecionar_destino_intermediario = _recusar
    enviar_midia = _recusar
    criar_post = _recusar
    consultar_post = _recusar
    cancelar_post = _recusar
    consultar_metricas_post = _recusar


def publicador_postiz(cfg: AppConfig) -> PublicadorSocial:
    """Postiz é opcional: devolve o conector real só quando SOCIAL_POSTIZ_URL existe."""
    if not cfg.postiz_configurado:
        return PostizDesligado()
    return PostizPublicador(
        base_url=cfg.postiz_url,
        api_key_path=cfg.postiz_key_path,
        public_url=cfg.public_url,
    )


class RoteadorPublicador(PublicadorSocial):
    """Roteia contas nativas Meta Instagram (`meta-ig:*`) para o conector nativo e demais para o Postiz."""

    def __init__(self, *, postiz: PublicadorSocial, meta_ig: PublicadorSocial) -> None:
        self.postiz = postiz
        self.meta_ig = meta_ig

    @staticmethod
    def eh_conta_nativa(conta_id: str | None) -> bool:
        return isinstance(conta_id, str) and conta_id.startswith("meta-ig:")

    @staticmethod
    def eh_post_nativo(postiz_id: str | None) -> bool:
        return isinstance(postiz_id, str) and postiz_id.startswith(("meta-agendada:", "meta-ig-post:"))

    def resolver_por_conta(self, conta_id: str | None) -> PublicadorSocial:
        return self.meta_ig if self.eh_conta_nativa(conta_id) else self.postiz

    def verificar_conexao(self) -> bool:
        return bool(self.meta_ig.verificar_conexao() or self.postiz.verificar_conexao())

    def listar_contas(self) -> list[dict[str, Any]]:
        nativas: list[dict[str, Any]] = []
        try:
            nativas = self.meta_ig.listar_contas()
        except PublicadorErro:
            nativas = []
        try:
            postiz_contas = self.postiz.listar_contas()
        except PublicadorIndisponivelErro:
            if nativas:
                return nativas
            raise
        return nativas + postiz_contas

    def iniciar_oauth(self, provedor: str, *, env_aplicado: dict[str, bool] | None = None) -> dict[str, Any]:
        if provedor == "instagram-unified":
            return self.meta_ig.iniciar_oauth(provedor, env_aplicado=env_aplicado)
        return self.postiz.iniciar_oauth(provedor, env_aplicado=env_aplicado)

    def concluir_oauth(
        self,
        provedor: str,
        *,
        state: str,
        code: str,
        timezone: str = "-180",
        auth_code: str | None = None,
    ) -> dict[str, Any]:
        if provedor == "instagram-unified":
            return self.meta_ig.concluir_oauth(
                provedor, state=state, code=code, timezone=timezone, auth_code=auth_code
            )
        return self.postiz.concluir_oauth(
            provedor, state=state, code=code, timezone=timezone, auth_code=auth_code
        )

    def selecionar_destino_intermediario(
        self,
        provedor: str,
        integracao_id: str,
        *,
        state: str,
        destino_id: str,
    ) -> dict[str, Any]:
        return self.postiz.selecionar_destino_intermediario(
            provedor, integracao_id, state=state, destino_id=destino_id
        )

    def enviar_midia(self, data: bytes, filename: str, mime_type: str) -> dict[str, Any]:
        return self.postiz.enviar_midia(data, filename, mime_type)

    def criar_post(
        self,
        *,
        conta_id: str,
        provedor: str,
        texto: str,
        midias: list[dict[str, Any]],
        agendado_para: str | None = None,
        tipo: str = "schedule",
        settings: dict[str, Any] | None = None,
        antes_de_publicar: Callable[..., None] = sem_conferencia,
    ) -> dict[str, Any]:
        destino = self.meta_ig if (self.eh_conta_nativa(conta_id) or provedor == "instagram-unified") else self.postiz
        return destino.criar_post(
            conta_id=conta_id,
            provedor=provedor,
            texto=texto,
            midias=midias,
            agendado_para=agendado_para,
            tipo=tipo,
            settings=settings,
            antes_de_publicar=antes_de_publicar,
        )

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
        destino = (
            self.meta_ig
            if (self.eh_conta_nativa(conta_id) or provedor == "instagram-unified" or self.eh_post_nativo(postiz_id))
            else self.postiz
        )
        return destino.consultar_post(
            postiz_id,
            conta_id=conta_id,
            provedor=provedor,
            inicio=inicio,
            fim=fim,
            texto_busca=texto_busca,
            excluir_ids=excluir_ids,
        )

    def cancelar_post(self, postiz_id: str) -> bool:
        destino = self.meta_ig if self.eh_post_nativo(postiz_id) else self.postiz
        return destino.cancelar_post(postiz_id)

    def consultar_metricas_post(self, postiz_id: str, *, dias: int = 7) -> list[dict[str, Any]]:
        destino = self.meta_ig if self.eh_post_nativo(postiz_id) else self.postiz
        return destino.consultar_metricas_post(postiz_id, dias=dias)
