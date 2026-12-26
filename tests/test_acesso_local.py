"""Entrar em http://127.0.0.1 funciona sem HTTPS; com domínio, o cookie continua Secure e __Host-."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import ConfigErro, load_config
from app.primeira_subida import USUARIO_INICIAL, iniciar
from app.web import create_app

LOCAL = "http://127.0.0.1:3147"
DOMINIO = "https://social.exemplo.com.br"


class AcessoLocalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def painel(self, **env: str):
        cfg = load_config({"SOCIAL_DATA_DIR": str(self.base / "dados"), **env})
        self.senha = iniciar(cfg) or self.senha
        return cfg, create_app(cfg)

    def entrar(self, app, endereco: str, **extra):
        cliente = app.test_client()
        resposta = cliente.post(
            "/entrar",
            base_url=endereco,
            headers={"Origin": endereco, **extra.pop("headers", {})},
            data={"usuario": USUARIO_INICIAL, "senha": self.senha},
            **extra,
        )
        return cliente, resposta

    def test_local_entra_com_cookie_que_o_navegador_aceita_sem_https(self) -> None:
        cfg, app = self.painel()
        self.assertEqual(cfg.public_url, LOCAL)
        cliente, r = self.entrar(app, LOCAL)
        self.assertEqual(r.status_code, 303)
        cookie = r.headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("social_arcadya_local="))
        self.assertNotIn("Secure", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertNotIn("Strict-Transport-Security", r.headers)
        self.assertEqual(cliente.get("/", base_url=LOCAL).status_code, 200)

    def test_dominio_continua_secure_e_host(self) -> None:
        cfg, app = self.painel(SOCIAL_PUBLIC_URL=DOMINIO)
        self.assertTrue(cfg.cookie_secure and cfg.require_https)
        _, r = self.entrar(app, DOMINIO)
        self.assertEqual(r.status_code, 303)
        cookie = r.headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("__Host-social_arcadya="))
        for atributo in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(atributo, cookie)
        self.assertNotIn("Domain=", cookie)
        self.assertIn("max-age=", r.headers["Strict-Transport-Security"])

    def test_cookie_local_nao_vale_no_modo_dominio(self) -> None:
        _, local = self.painel()
        cliente, _ = self.entrar(local, LOCAL)
        token = cliente.get_cookie("social_arcadya_local", domain="127.0.0.1").value
        _, dominio = self.painel(SOCIAL_PUBLIC_URL=DOMINIO)
        outro = dominio.test_client()
        outro.set_cookie("social_arcadya_local", token, domain="social.exemplo.com.br")
        self.assertEqual(outro.get("/", base_url=DOMINIO).status_code, 303)

    def test_dominio_sem_https_e_loopback_disfarcado_sao_recusados(self) -> None:
        for env in (
            {"SOCIAL_PUBLIC_URL": "http://social.exemplo.com.br"},
            {"SOCIAL_PUBLIC_URL": "http://192.168.0.10:3147"},
            {"SOCIAL_PUBLIC_URL": "http://0.0.0.0:3147"},
            {"SOCIAL_PUBLIC_URL": "http://127.0.0.1.exemplo.com.br"},
            {"SOCIAL_PUBLIC_URL": LOCAL, "SOCIAL_HOST": "social.exemplo.com.br"},
            {"SOCIAL_PUBLIC_URL": "http://social.exemplo.com.br", "SOCIAL_HOST": "127.0.0.1:3147"},
        ):
            with self.subTest(env=env), self.assertRaises(ConfigErro):
                load_config(env)

    def test_https_em_loopback_nao_vira_modo_local(self) -> None:
        cfg = load_config({"SOCIAL_PUBLIC_URL": "https://127.0.0.1:3147"})
        self.assertTrue(cfg.cookie_secure)
        self.assertEqual(cfg.cookie_name, "__Host-social_arcadya")

    def test_modo_local_so_atende_loopback(self) -> None:
        _, app = self.painel()
        cliente = app.test_client()
        for host in ("social.exemplo.com.br", "192.168.0.10:3147", "127.0.0.1:9999"):
            self.assertEqual(cliente.get("/entrar", headers={"Host": host}).status_code, 404, host)
        r = cliente.get("/entrar", headers={"Host": "localhost:3147"})
        self.assertEqual((r.status_code, r.headers["Location"]), (301, LOCAL + "/entrar"))

    def test_proxy_so_e_confiavel_quando_declarado(self) -> None:
        proxy = {"environ_overrides": {"REMOTE_ADDR": "172.30.0.1"}, "headers": {"X-Forwarded-Proto": "https"}}
        em_http = DOMINIO.replace("https", "http")
        _, fechado = self.painel(SOCIAL_PUBLIC_URL=DOMINIO)
        self.assertEqual(fechado.test_client().get("/entrar", base_url=em_http, **proxy).status_code, 308)
        _, aberto = self.painel(SOCIAL_PUBLIC_URL=DOMINIO, SOCIAL_PROXIES_CONFIAVEIS="172.30.0.0/16")
        self.assertEqual(aberto.test_client().get("/entrar", base_url=em_http, **proxy).status_code, 200)
        proxy["environ_overrides"]["REMOTE_ADDR"] = "172.31.0.1"
        self.assertEqual(aberto.test_client().get("/entrar", base_url=em_http, **proxy).status_code, 308)
        for ruim in ("0.0.0.0/0", "::/0", "qualquer", "172.30.0.1/16"):
            with self.subTest(ruim=ruim), self.assertRaises(ConfigErro):
                load_config({"SOCIAL_PROXIES_CONFIAVEIS": ruim})


if __name__ == "__main__":
    unittest.main()
