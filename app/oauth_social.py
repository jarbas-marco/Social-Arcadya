"""Conexão de contas pelo Postiz v2.26.0 (experimental)."""
import hashlib
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from app.config import destino_postiz_permitido
from app.marcas import SLUG_RE

PROVIDERS = {
    'instagram-standalone': ('www.instagram.com', '/integrations/social/instagram-standalone', 'client_id'),
    'tiktok-business': ('www.tiktok.com', '/integrations/social/tiktok-business/', 'client_key'),
    'facebook': ('www.facebook.com', '/integrations/social/facebook', 'client_id'),
    'threads': ('www.threads.net', '/integrations/social/threads', 'client_id'),
    'youtube': ('accounts.google.com', '/integrations/social/youtube', 'client_id'),
    'linkedin-page': ('www.linkedin.com', '/integrations/social/linkedin-page', 'client_id'),
    'pinterest': ('www.pinterest.com', '/integrations/social/pinterest', 'client_id'),
    'x': ('api.twitter.com', '/integrations/social/x', 'oauth_token'),
}
TTL = 600
MARCA_PREFIX = 'social-marca-v1:'
NATIVE_ID_RE = re.compile(r'[A-Za-z0-9._:@-]{1,120}')
POSTIZ_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,128}')


def state_valido(provider, state):
    pattern = r'[A-Za-z0-9_-]{8,128}' if provider == 'x' else r'[A-Za-z0-9_-]{43}'
    return isinstance(state, str) and bool(re.fullmatch(pattern, state))

class OAuthError(Exception):
    """Mensagem segura para exibição; nunca inclui resposta, URL ou código remoto."""

class SocialOAuth:
    def __init__(self, *, db, key_path, base, public_url, clock=time.time, transport=None):
        self.db, self.key_path, self.base, self.clock = Path(db), Path(key_path), base.rstrip('/'), clock
        self.public_url = public_url.rstrip('/')
        # Credenciais e códigos só vão para loopback ou para um serviço da mesma rede do compose.
        if not destino_postiz_permitido(self.base):
            raise ValueError('Destino Postiz inválido')
        self.transport = transport or self._request
        self.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._db() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS oauth_states (digest TEXT PRIMARY KEY, operator TEXT NOT NULL, provider TEXT NOT NULL, upstream TEXT NOT NULL, expires INTEGER NOT NULL)')
        self.db.chmod(0o600)

    def _db(self):
        return sqlite3.connect(self.db, timeout=5)

    def _request(self, method, path, **kwargs):
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(method, self.base + path, timeout=(3, 20), allow_redirects=False, **kwargs)
                if not 200 <= response.status_code < 300:
                    raise OAuthError('Postiz recusou a operação ou o provedor não autorizou a conexão.')
                return response.json()
        except (requests.RequestException, ValueError, OSError):
            raise OAuthError('Não foi possível consultar o Postiz.') from None

    def _api(self, method, path, **kwargs):
        try:
            key = self.key_path.read_text().strip()
        except OSError:
            raise OAuthError('Chave técnica do Postiz indisponível.') from None
        if not key or '\n' in key:
            raise OAuthError('Chave técnica do Postiz inválida.')
        return self.transport(method, path, headers={'Authorization': key}, **kwargs)

    @staticmethod
    def _provider(provider):
        if provider not in PROVIDERS:
            raise OAuthError('Provedor não suportado.')

    @staticmethod
    def _operator(operator):
        if not isinstance(operator, str) or len(operator) < 32 or len(operator) > 512:
            raise OAuthError('Sessão do operador inválida.')
        return hashlib.sha256(operator.encode()).hexdigest()

    def status(self, provider):
        """Contas no Postiz da organização; IDs são identificadores Postiz reais."""
        self._provider(provider)
        result = self._api('GET', '/api/public/v1/integrations')
        if not isinstance(result, list):
            raise OAuthError('Resposta inesperada do Postiz.')
        return [{'id': x['id'], 'name': x.get('name') or '', 'connected': not x.get('disabled', False)}
                for x in result if isinstance(x, dict) and x.get('identifier') == provider and isinstance(x.get('id'), str) and x['id']]

    def iniciar(self, provider, operator, *, marca_slug=None):
        """Retorna URL oficial. operator deve identificar exclusivamente a sessão autenticada."""
        self._provider(provider)
        owner = self._operator(operator)
        if marca_slug is not None and (not isinstance(marca_slug, str) or not SLUG_RE.fullmatch(marca_slug)):
            raise OAuthError('Selecione uma marca válida para a conexão.')
        response = self._api('GET', '/api/public/v1/social/' + provider)
        if not isinstance(response, dict) or not isinstance(response.get('url'), str):
            raise OAuthError('Postiz não retornou um link de autorização válido.')
        parsed = urlsplit(response['url'])
        host, callback, client_field = PROVIDERS[provider]
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        def one(k):
            values = [v for n, v in pairs if n == k]
            if len(values) != 1 or not values[0]:
                raise OAuthError('Configuração OAuth do Postiz incompleta ou inválida.')
            return values[0]
        if parsed.scheme != 'https' or parsed.netloc != host:
            raise OAuthError('Destino OAuth ou callback divergente da configuração esperada.')
        client = one(client_field)
        if client.lower() in {'undefined', 'null', 'none', 'fake', 'placeholder', 'test', 'changeme'}:
            raise OAuthError('Credencial oficial do provedor ainda não configurada.')
        if provider == 'x':
            upstream = client
        else:
            if one('redirect_uri') != self.public_url + callback:
                raise OAuthError('Destino OAuth ou callback divergente da configuração esperada.')
            upstream = one('state')
        state = upstream if provider == 'x' else secrets.token_urlsafe(32)
        if not state_valido(provider, state):
            raise OAuthError('O provedor não retornou uma solicitação de conexão válida.')
        digest = hashlib.sha256(state.encode()).hexdigest()
        now = int(self.clock())
        dados = upstream if marca_slug is None else MARCA_PREFIX + json.dumps([upstream, marca_slug])
        with self._db() as conn:
            conn.execute('DELETE FROM oauth_states WHERE expires<=?', (now,))
            conn.execute('INSERT INTO oauth_states VALUES (?,?,?,?,?)', (digest, owner, provider, dados, now + TTL))
        if provider != 'x':
            pairs = [(k, state if k == 'state' else v) for k, v in pairs]
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(pairs), ''))

    def _confirmar_canal_youtube(self, result, upstream):
        """O canal é escolhido na tela do Google; o Postiz só espera a confirmação dele para liberar a conta."""
        pages = result.get('pages')
        channel = pages[0].get('id') if isinstance(pages, list) and len(pages) == 1 and isinstance(pages[0], dict) else None
        if not isinstance(channel, str) or not re.fullmatch(r'UC[A-Za-z0-9_-]{22}', channel):
            raise OAuthError('O Google não devolveu um canal do YouTube para esta conta; escolha o canal na tela de login e tente de novo.')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(result['id'])):
            raise OAuthError('Conexão retornou dados incompletos; confira as contas no Postiz antes de tentar de novo.')
        done = self.transport('POST', f"/api/integrations/public/provider/{result['id']}/connect", json={'state': upstream, 'id': channel})
        if not isinstance(done, dict) or done.get('success') is not True:
            raise OAuthError('O canal do YouTube não foi confirmado; confira as contas no Postiz antes de tentar de novo.')
        return channel

    def terminar(
        self, provider, operator, state, code, timezone='-180', *,
        autorizar_marca: Callable[[str], bool] | None = None,
    ):
        """Consome state uma vez e conclui no upstream. Nunca passar code a logs."""
        self._provider(provider)
        owner = self._operator(operator)
        if not state_valido(provider, state):
            raise OAuthError('Solicitação de conexão inválida ou expirada.')
        if not isinstance(code, str) or not code or len(code) > 4096 or not re.fullmatch(r'-?\d{1,4}', str(timezone)):
            raise OAuthError('Autorização não concluída no provedor.')
        digest = hashlib.sha256(state.encode()).hexdigest()
        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT upstream FROM oauth_states WHERE digest=? AND operator=? AND provider=? AND expires>?', (digest, owner, provider, int(self.clock()))).fetchone()
            if not row:
                raise OAuthError('Solicitação de conexão inválida ou expirada.')
            upstream = row[0]
            marca_slug = None
            if upstream.startswith(MARCA_PREFIX):
                try:
                    upstream, marca_slug = json.loads(upstream[len(MARCA_PREFIX):])
                except (TypeError, ValueError):
                    raise OAuthError('Solicitação de conexão inválida ou expirada.') from None
                if not (
                    isinstance(upstream, str) and upstream
                    and isinstance(marca_slug, str) and SLUG_RE.fullmatch(marca_slug)
                    and autorizar_marca is not None and autorizar_marca(marca_slug)
                ):
                    raise OAuthError('Marca da solicitação não está disponível nesta sessão.')
            elif autorizar_marca is not None:
                # Estados pendentes da geração anterior não escolhiam marca: não adivinhar.
                raise OAuthError('A conexão não tem marca confirmada; inicie a partir da marca correta.')
            conn.execute('DELETE FROM oauth_states WHERE digest=?', (digest,))
        result = self.transport('POST', '/api/integrations/social-connect/' + provider,
                                json={'state': upstream, 'code': code, 'timezone': str(timezone)})
        if not (
            isinstance(result, dict) and result.get('providerIdentifier') == provider
            and isinstance(result.get('id'), str) and POSTIZ_ID_RE.fullmatch(result['id'])
            and isinstance(result.get('internalId'), (str, int))
            and not isinstance(result['internalId'], bool)
            and NATIVE_ID_RE.fullmatch(str(result['internalId']))
        ):
            raise OAuthError('Conexão retornou dados incompletos; confira as contas no Postiz antes de tentar de novo.')
        if result.get('inBetweenSteps'):
            if provider != 'youtube':
                raise OAuthError('A rede exige seleção adicional. Confira a conta no provedor antes de repetir.')
            result = {**result, 'internalId': self._confirmar_canal_youtube(result, upstream)}
        matches = [x for x in self.status(provider) if x['id'] == result['id']]
        if len(matches) != 1 or not matches[0]['connected']:
            raise OAuthError('Não foi possível confirmar a conta vinculada; confira as contas antes de tentar de novo.')
        if marca_slug is not None:
            matches[0]['marca_slug'] = marca_slug
        return {**matches[0], 'provider_account_id': str(result['internalId'])}
