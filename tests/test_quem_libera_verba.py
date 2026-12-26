"""Quem libera verba é escolha do administrador, na tela, com a senha de novo; e anúncio de assunto especial é recusado."""
from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from app.ads_alcada import ARQUIVO, alcada_ativa, conta_habilitada, eh_administrador
from app.anuncios_meta import CATEGORIAS_ESPECIAIS
from app.db import connect
from app.web import create_app
from tests.apoio_casa import PAINEL, SENHA, cfg_de_casa, entrar
from tests.test_anuncios_meta import _png_bytes


class NaTela(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = cfg_de_casa(Path(tmp.name))
        self.arquivo = self.cfg.config_dir / ARQUIVO

    def navegador(self, usuario: str = "dona"):
        web = create_app(self.cfg).test_client()
        web.post("/entrar", base_url=PAINEL, headers={"Origin": PAINEL}, data={"usuario": usuario, "senha": SENHA})
        pagina = web.get("/anuncios", base_url=PAINEL).get_data(as_text=True)
        self.csrf = re.search(r'name="csrf_token" value="([^"]+)"', pagina).group(1) if 'name="csrf_token"' in pagina else ""
        return web

    def enviar(self, web, caminho: str = "/anuncios/verba", **campos):
        return web.post(caminho, base_url=PAINEL, headers={"Origin": PAINEL}, data={"csrf_token": self.csrf, **campos})


class QuemLiberaVerbaTest(NaTela):
    def test_administrador_define_com_a_senha_e_fica_registrado(self) -> None:
        web = self.navegador()
        self.assertIn("Ninguém libera verba ainda", web.get("/anuncios", base_url=PAINEL).get_data(as_text=True))
        r = self.enviar(web, contas="123-456-7890\nact_99887766", libera_verba=["dona"], cuida_da_conta=["dona", "socio"], senha=SENHA)
        self.assertEqual((r.status_code, r.headers["Location"]), (303, "/anuncios/verba?aviso=salvo"))
        dona, socio = entrar(self.cfg), entrar(self.cfg, "socio")
        self.assertTrue(alcada_ativa(self.cfg.config_dir, dona, "autorizar_verba"))
        self.assertFalse(alcada_ativa(self.cfg.config_dir, socio, "autorizar_verba"))
        self.assertTrue(alcada_ativa(self.cfg.config_dir, socio, "administrar_conta"))
        self.assertTrue(alcada_ativa(self.cfg.config_dir, socio, "consultar_cobranca"))
        self.assertTrue(conta_habilitada(self.cfg.config_dir, "act_1234567890"))
        self.assertFalse(conta_habilitada(self.cfg.config_dir, "act_11111111"))
        gravado = json.loads(self.arquivo.read_text())
        self.assertEqual(gravado["definido_por"], "dona")
        self.assertRegex(gravado["definido_em"], r"^20\d\d-")
        self.assertEqual(self.arquivo.stat().st_mode & 0o777, 0o600)
        with connect(self.cfg.db_path) as conn:
            registro = conn.execute("SELECT username, quando, detalhe FROM auditoria_auth WHERE evento = 'verba_definida'").fetchone()
        self.assertEqual(registro["username"], "dona")
        self.assertIn("liberam=dona", registro["detalhe"])
        tela = web.get("/anuncios/verba", base_url=PAINEL).get_data(as_text=True)
        self.assertIn("Última mudança: dona", tela)
        for termo in ("alçada", "fingerprint", "HMAC"):
            self.assertNotIn(termo, tela)
        # Tirar vale na hora.
        self.enviar(web, contas="act_1234567890", senha=SENHA)
        self.assertFalse(alcada_ativa(self.cfg.config_dir, dona, "autorizar_verba"))

    def test_senha_errada_nao_grava_e_cinco_erros_seguram(self) -> None:
        web = self.navegador()
        for _ in range(5):
            r = self.enviar(web, contas="1234567890", libera_verba="dona", senha="errada-errada")
            pagina = r.get_data(as_text=True)
            self.assertEqual(r.status_code, 400)
            self.assertIn("A senha não confere. Nada foi mudado.", pagina)
            self.assertNotIn("errada-errada", pagina)
            self.assertIn("1234567890", pagina, "a pessoa não digita tudo de novo")
        r = self.enviar(web, contas="1234567890", libera_verba="dona", senha=SENHA)
        self.assertIn("Espere 15 minutos", r.get_data(as_text=True))
        self.assertFalse(self.arquivo.exists())

    def test_quem_nao_e_administrador_nao_ve_nem_grava(self) -> None:
        self.assertTrue(eh_administrador(self.cfg, entrar(self.cfg)))
        for usuario in ("socio", "editora"):
            self.assertFalse(eh_administrador(self.cfg, entrar(self.cfg, usuario)))
            web = self.navegador(usuario)
            self.assertNotIn("/anuncios/verba", web.get("/anuncios", base_url=PAINEL).get_data(as_text=True))
            self.assertEqual(web.get("/anuncios/verba", base_url=PAINEL).status_code, 403)
            self.assertEqual(self.enviar(web, contas="1234567890", libera_verba=usuario, senha=SENHA).status_code, 403)
            self.assertEqual(self.enviar(web, "/redes/midia/testar").status_code, 403)
        self.assertFalse(self.arquivo.exists())

    def test_editor_desconhecido_e_conta_torta_sao_recusados(self) -> None:
        web = self.navegador()
        for campos in ({"libera_verba": "editora"}, {"libera_verba": "ninguem"}, {"contas": "minha conta"}, {"contas": "*"}):
            with self.subTest(campos):
                self.assertEqual(self.enviar(web, **{"contas": "1234567890", "senha": SENHA, **campos}).status_code, 400)
        self.assertFalse(self.arquivo.exists())

    def test_formulario_sem_csrf_ou_de_outro_site_nao_passa(self) -> None:
        web = self.navegador()
        campos = {"contas": "1234567890", "libera_verba": "dona", "senha": SENHA}
        self.assertEqual(web.post("/anuncios/verba", base_url=PAINEL, headers={"Origin": PAINEL}, data=campos).status_code, 403)
        self.assertEqual(
            web.post("/anuncios/verba", base_url=PAINEL, headers={"Origin": "https://exemplo.com.br"}, data={"csrf_token": self.csrf, **campos}).status_code, 403
        )
        self.assertFalse(self.arquivo.exists())


class AssuntoComRegraPropriaTest(NaTela):
    def criar(self, web, **campos):
        dados = {
            "csrf_token": self.csrf, "marca": "cafe-aurora", "nome": "Café da semana", "objetivo": "trafego",
            "url_destino": "https://exemplo.com.br/", "orcamento_reais": "50.00", "inicio": "2030-01-10T09:00", "fim": "2030-01-12T09:00",
            "v1_nome": "Um", "v1_titulo": "Café", "v1_cta": "LEARN_MORE", "v1_mensagem": "Venha provar",
            "v1_midia": (io.BytesIO(_png_bytes("#3730A3")), "v1.png"), **campos,
        }
        return web.post("/anuncios/criar", base_url=PAINEL, headers={"Origin": PAINEL}, data=dados, content_type="multipart/form-data")

    def campanhas(self) -> int:
        with connect(self.cfg.db_path) as conn:
            return conn.execute("SELECT COUNT(*) FROM anuncios_campanhas").fetchone()[0]

    def test_pergunta_e_obrigatoria_e_sim_e_recusado_com_o_motivo(self) -> None:
        web = self.navegador("editora")
        tela = web.get("/anuncios", base_url=PAINEL).get_data(as_text=True)
        self.assertIn("O anúncio fala de crédito, emprego, moradia, política ou tema social?", tela)
        self.assertNotIn('type="hidden" name="categoria_especial"', tela)
        r = self.criar(web)
        self.assertEqual(r.status_code, 400)
        self.assertIn("Responda se o anúncio fala", r.get_data(as_text=True))
        for valor, assunto in CATEGORIAS_ESPECIAIS.items():
            self.assertIn(f'value="{valor}"', tela)
            r = self.criar(web, categoria_especial=valor)
            self.assertEqual(r.status_code, 400)
            self.assertIn(f"Este anúncio fala de {assunto}", r.get_data(as_text=True))
            self.assertIn("Crie direto no Gerenciador de Anúncios", r.get_data(as_text=True))
        self.assertEqual(self.campanhas(), 0)
        self.assertEqual(self.criar(web, categoria_especial="nenhuma").status_code, 303)
        self.assertEqual(self.campanhas(), 1)


if __name__ == "__main__":
    unittest.main()
