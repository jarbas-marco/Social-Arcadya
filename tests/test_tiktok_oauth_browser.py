import hashlib
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.marcas import criar_marca
from app.oauth_social import SocialOAuth
from app.web import TIKTOK_BIND_COOKIE_PREFIX, create_app


PROVIDER = "tiktok-business"
CALLBACK = "/integrations/social/tiktok-business/"
CONNECT = "/redes/tiktok-business/conectar"
BASE_URL = "https://social.example"
HOST = urlsplit(BASE_URL).hostname
PASSWORD = "SenhaOAuthSintetica!2026"


class TikTokOAuthBrowserTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.cfg = load_config({
            "SOCIAL_CONFIG_DIR": str(root / "cfg"),
            "SOCIAL_STATE_DIR": str(root / "state"),
            "SOCIAL_PUBLIC_URL": BASE_URL,
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            "SOCIAL_POSTIZ_KEY_PATH": str(root / "fixture-key"),
            "SOCIAL_SESSION_RENEW_AFTER_SECONDS": "60",
        })
        gerar_segredos(self.cfg.config_dir)
        self.cfg.postiz_key_path.write_text("postiz-fixture-key")
        self.now = 1000
        self.exchanges = []
        oauth = SocialOAuth(
            db=root / "oauth.sqlite",
            key_path=self.cfg.postiz_key_path,
            base=self.cfg.postiz_url,
            clock=self.clock,
            transport=self.postiz,
            public_url=BASE_URL,
        )
        self.app = create_app(
            self.cfg, clock=self.clock, oauth_service=oauth,
            publicador=SimpleNamespace(listar_contas=lambda: []),
        )
        criar_marca(self.cfg.db_path, slug="marca-teste", nome="Marca de Teste")
        criar_usuario(
            self.cfg.db_path, username="aprovador", nome="Aprovador", senha=PASSWORD,
            papel="aprovador", marcas_slugs=["marca-teste"],
        )

    def clock(self):
        return self.now

    def postiz(self, method, path, **kwargs):
        if (method, path) == ("GET", f"/api/public/v1/social/{PROVIDER}"):
            query = urlencode({
                "client_key": "client-id-fixture",
                "state": "upstream-state-fixture",
                "redirect_uri": BASE_URL + CALLBACK,
            })
            return {"url": f"https://www.tiktok.com/oauth/authorize/?{query}"}
        if (method, path) == ("POST", f"/api/integrations/social-connect/{PROVIDER}"):
            self.exchanges.append(kwargs["json"])
            return {"id": "postiz-id", "internalId": "native-id", "providerIdentifier": PROVIDER}
        if (method, path) == ("GET", "/api/public/v1/integrations"):
            return [{"id": "postiz-id", "name": "TikTok de Teste", "identifier": PROVIDER}]
        self.fail(f"Chamada inesperada: {method} {path}")

    def login(self):
        client = self.app.test_client()
        token, session = autenticar_usuario(
            self.cfg, username="aprovador", senha=PASSWORD, ip="127.0.0.1", clock=self.clock,
        )
        client.set_cookie(self.cfg.cookie_name, token, domain=HOST, secure=True, samesite="Strict")
        return client, session.csrf_token

    def start(self, client, csrf):
        response = client.post(CONNECT, base_url=BASE_URL, headers={"Origin": BASE_URL}, data={"csrf_token": csrf})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertIn("Continuar no TikTok", response.get_data(as_text=True))
        delay, url = response.headers["Refresh"].split("; url=", 1)
        self.assertEqual(delay, "0")
        self.assertEqual(urlsplit(url).netloc, "www.tiktok.com")
        return parse_qs(urlsplit(url).query)["state"][0]

    def binding_cookie(self, client, state):
        name = TIKTOK_BIND_COOKIE_PREFIX + hashlib.sha256(state.encode()).hexdigest()[:24]
        return client.get_cookie(name, domain=HOST, path=CALLBACK.rstrip("/"))

    def cross_site(self, client, state):
        # Werkzeug não modela SameSite; envia só o auxiliar, como no retorno do TikTok.
        binding = self.binding_cookie(client, state)
        self.assertIsNotNone(binding)
        self.assertTrue(binding.secure and binding.http_only)
        self.assertEqual(binding.same_site, "Lax")
        self.assertEqual(binding.max_age, 600)
        external = self.app.test_client()
        external.set_cookie(binding.key, binding.value, domain=HOST, path=binding.path)
        return external

    def arrival(self, client, state, code="codigo-do-tiktok"):
        query = {"state": state, "auth_code": code}
        arrival = client.get(CALLBACK, base_url=BASE_URL, query_string=query)
        self.assertEqual(arrival.status_code, 200)
        html = arrival.get_data(as_text=True)
        self.assertIn('method="post"', html)
        self.assertIn("Concluir conexão do TikTok", html)
        csrf = re.search(r'name="csrf_token" value="([a-f0-9]{64})"', html)
        self.assertIsNotNone(csrf)
        return arrival, {**query, "csrf_token": csrf[1]}

    def confirm(self, client, data, origin=BASE_URL):
        return client.post(CALLBACK, base_url=BASE_URL, headers={"Origin": origin}, data=data)

    def test_callback_cross_site_e_confirmacao_preservam_sessao_rotacionada(self):
        client, csrf = self.login()
        state = self.start(client, csrf)
        external = self.cross_site(client, state)
        arrival, data = self.arrival(external, state)
        self.assertNotIn(csrf, arrival.get_data(as_text=True))
        self.assertEqual(arrival.headers["Referrer-Policy"], "origin")
        self.assertIn("no-store", arrival.headers["Cache-Control"])
        self.assertEqual(self.exchanges, [])

        self.assertEqual(self.confirm(client, data, origin="https://www.tiktok.com").status_code, 403)
        self.assertEqual(self.confirm(client, {**data, "csrf_token": csrf}).status_code, 403)
        self.assertEqual(self.exchanges, [])
        self.now += 61
        confirmed = self.confirm(client, data)
        self.assertEqual(confirmed.location, "/redes?aviso=vinculada")
        self.assertTrue(any(
            c.startswith(f"{self.cfg.cookie_name}=") and "SameSite=Strict" in c
            for c in confirmed.headers.getlist("Set-Cookie")
        ))
        self.assertIsNone(self.binding_cookie(client, state))
        self.assertEqual(self.exchanges, [{
            "state": "upstream-state-fixture", "code": "codigo-do-tiktok", "timezone": "-180",
        }])

        # Copiar o cookie auxiliar novamente não torna o state reutilizável.
        binding = self.binding_cookie(external, state)
        client.set_cookie(binding.key, binding.value, domain=HOST, path=binding.path)
        replay = self.confirm(client, data)
        self.assertEqual(replay.location, "/redes?aviso=invalida")
        self.assertEqual(len(self.exchanges), 1)

    def test_callback_sem_cookie_nao_encaminha_codigo_nem_inicia_login(self):
        client, csrf = self.login()
        state = self.start(client, csrf)
        anonymous = self.app.test_client()
        response = anonymous.get(CALLBACK.rstrip("/"), base_url=BASE_URL, query_string={
            "state": state, "auth_code": "codigo-nao-refletido",
        })
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("codigo-nao-refletido", response.get_data(as_text=True))
        self.assertNotIn("Location", response.headers)
        self.assertEqual(self.exchanges, [])

    def test_cookie_auxiliar_nao_autentica_nem_troca_titular(self):
        client, csrf = self.login()
        state = self.start(client, csrf)
        external = self.cross_site(client, state)
        _, data = self.arrival(external, state)
        self.assertEqual(self.confirm(external, data).status_code, 403)
        query = {"state": state, "auth_code": "codigo-do-tiktok", "confirmar": "1"}
        self.assertEqual(client.head(CALLBACK, base_url=BASE_URL, query_string=query).status_code, 405)
        self.assertEqual(client.get(CALLBACK, base_url=BASE_URL, query_string=query).status_code, 200)
        self.assertEqual(self.exchanges, [])

        other_session, _ = self.login()
        binding = self.binding_cookie(external, state)
        other_session.set_cookie(binding.key, binding.value, domain=HOST, path=binding.path)
        response = self.confirm(other_session, data)
        self.assertEqual(response.location, "/redes?aviso=invalida")
        self.assertEqual(self.exchanges, [])

        self.assertEqual(self.confirm(client, data).location, "/redes?aviso=vinculada")

    def test_tentativas_em_abas_diferentes_nao_se_sobrescrevem(self):
        client, csrf = self.login()
        first = self.start(client, csrf)
        second = self.start(client, csrf)
        _, first_form = self.arrival(self.cross_site(client, first), first, "codigo-1")
        _, second_form = self.arrival(self.cross_site(client, second), second, "codigo-2")
        self.assertEqual(self.confirm(client, first_form).location, "/redes?aviso=vinculada")
        self.assertIsNone(self.binding_cookie(client, first))
        self.assertEqual(self.confirm(client, second_form).location, "/redes?aviso=vinculada")
        self.assertEqual([item["code"] for item in self.exchanges], ["codigo-1", "codigo-2"])
