"""Sem Postiz o painel abre inteiro; as redes que dependem dele aparecem como experimentais e desligadas."""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lxml import html

from app.config import ConfigErro, load_config
from app.primeira_subida import USUARIO_INICIAL, iniciar
from app.publicador import PostizDesligado, PostizPublicador, PublicadorIndisponivelErro, publicador_postiz
from app.trabalhador import executar_ciclo
from app.web import create_app

LOCAL = "http://127.0.0.1:3147"


class PostizOpcionalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        bloqueio = patch("requests.sessions.Session.request", side_effect=AssertionError("rede proibida no teste"))
        bloqueio.start()
        self.addCleanup(bloqueio.stop)

    def abrir(self, **env: str):
        self.cfg = load_config({"SOCIAL_DATA_DIR": str(Path(self._tmp.name) / "dados"), **env})
        senha = iniciar(self.cfg)
        self.app = create_app(self.cfg)
        cliente = self.app.test_client()
        r = cliente.post("/entrar", base_url=LOCAL, headers={"Origin": LOCAL}, data={"usuario": USUARIO_INICIAL, "senha": senha})
        self.assertEqual(r.status_code, 303)
        return cliente

    def test_sem_postiz_nenhuma_tela_quebra_nem_chama_a_rede(self) -> None:
        cliente = self.abrir()
        self.assertFalse(self.cfg.postiz_configurado)
        inicio = cliente.get("/", base_url=LOCAL).get_data(as_text=True)
        menu = set(re.findall(r'class="nav-link" href="([^"]+)"', inicio))
        self.assertEqual(menu, {"/", "/estudio", "/agenda", "/publicacao", "/trafego", "/anuncios", "/relatorios", "/redes", "/agentes", "/sistema", "/minha-senha"})
        for rota in sorted(menu | {"/anuncios/google", "/anuncios/tiktok", "/api/redes"}):
            with self.subTest(rota=rota):
                self.assertEqual(cliente.get(rota, base_url=LOCAL).status_code, 200)

        for rota, experimental in (("/anuncios/google", True), ("/anuncios/tiktok", True), ("/trafego", True), ("/anuncios", False)):
            titulo = html.fromstring(cliente.get(rota, base_url=LOCAL).get_data(as_text=True)).xpath("string(//h1)")
            self.assertEqual("Experimental" in titulo, experimental, rota)

        doc = html.fromstring(cliente.get("/redes", base_url=LOCAL).get_data(as_text=True))
        cartoes = {c.xpath("string(.//h3)").strip(): c.text_content() for c in doc.xpath("//article[contains(@class,'network-card')]")}
        self.assertEqual(len(cartoes), 9)
        self.assertNotIn("Experimental", cartoes.pop("Instagram"))
        for nome, texto in cartoes.items():
            self.assertIn("Experimental", texto, nome)
            self.assertRegex(texto, "Desligada|Só manual", nome)
        self.assertEqual(
            doc.xpath("//form[contains(@action,'/conectar')]/@action"), [], "nada experimental oferece conexão"
        )
        self.assertNotIn("Não foi possível consultar o Postiz", doc.text_content())

        csrf = doc.xpath("//input[@name='csrf_token']/@value")[0]
        r = cliente.post("/redes/youtube/conectar", base_url=LOCAL, headers={"Origin": LOCAL}, data={"csrf_token": csrf, "marca": "minha-marca"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("experimental e está desligada", r.get_data(as_text=True))

    def test_trabalhador_roda_sem_postiz(self) -> None:
        self.abrir()
        self.assertIsInstance(publicador_postiz(self.cfg), PostizDesligado)
        self.assertIsInstance(executar_ciclo(self.cfg), dict)
        with self.assertRaises(PublicadorIndisponivelErro):
            publicador_postiz(self.cfg).criar_post(conta_id="x", provedor="youtube", texto="", midias=[])

    def test_destino_do_postiz(self) -> None:
        for bom in ("http://127.0.0.1:5000", "http://postiz:5000"):
            cfg = load_config({"SOCIAL_POSTIZ_URL": bom})
            self.assertIsInstance(publicador_postiz(cfg), PostizPublicador)
        for ruim in ("https://postiz.exemplo.com.br", "http://postiz.exemplo.com.br", "http://169.254.169.254", "http://postiz:5000/x", "http://2130706433"):
            with self.subTest(ruim=ruim), self.assertRaises(ConfigErro):
                load_config({"SOCIAL_POSTIZ_URL": ruim})


if __name__ == "__main__":
    unittest.main()
