"""Testes de regressão dos helpers de tradução humana, CSP e estrutura UI do redesign."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.auth import criar_usuario
from app.config import gerar_segredos, load_config
from app.db import init_db
from app.marcas import criar_marca
from app.web import (
    conta_label_limpo,
    create_app,
    fmt_data_br,
    fmt_datahora,
    label_detalhe_ordem,
    label_formato,
    label_intencao,
    label_modo,
    label_papel,
    label_rede,
    resumo_lote_limpo,
    titulo_peca_limpo,
)


class TestUiHelpers(unittest.TestCase):
    def test_labels_humanos(self):
        self.assertEqual(label_modo("manual_assistido"), "Manual assistida")
        self.assertEqual(label_modo("automatico"), "Automática")
        self.assertEqual(label_papel("aprovador"), "Aprovador")
        self.assertEqual(label_papel("editor"), "Editor")
        self.assertEqual(label_papel("leitura"), "Somente leitura")
        self.assertEqual(label_intencao("pendente_envio"), "Aguardando programação")
        self.assertEqual(
            label_detalhe_ordem("manual_atrasado_gt_2h"),
            "Passou mais de 2h do horário sem registro manual",
        )
        self.assertEqual(label_detalhe_ordem("Publicado no app"), "Publicado no app")
        self.assertEqual(label_rede("kwai"), "Kwai")
        self.assertEqual(label_rede("todas"), "Todas as redes")
        self.assertEqual(label_formato("indefinido"), "A definir")
        self.assertEqual(label_formato("Capa de Reel"), "Capa de Reel")

    def test_formatadores_data(self):
        self.assertEqual(fmt_data_br("2026-11-27"), "27/11/2026")
        self.assertEqual(fmt_data_br(""), "—")
        self.assertEqual(fmt_data_br(None), "—")
        self.assertEqual(fmt_datahora("2026-11-27T15:40:32.185933Z"), "27/11/2026 12:40")
        self.assertEqual(fmt_datahora("2026-11-27T15:40:32+00:00", "America/Manaus"), "27/11/2026 11:40")
        self.assertEqual(fmt_datahora(None), "—")

    def test_titulo_e_resumo_e_conta_sem_duplicacao(self):
        self.assertEqual(titulo_peca_limpo("D02", "D02 · Pergunta A/B/C"), "D02 · Pergunta A/B/C")
        self.assertEqual(titulo_peca_limpo("D01-fixado", "D01-fixado · Apresentação fixa"), "D01-fixado · Apresentação fixa")
        self.assertEqual(titulo_peca_limpo("Vitrine-A", "Vitrine A · Torra de terça às 15h"), "Vitrine A · Torra de terça às 15h")
        self.assertEqual(titulo_peca_limpo("P01", "Capa E2E"), "P01 · Capa E2E")
        self.assertEqual(
            resumo_lote_limpo("Lote gerado automaticamente do calendário (mes_referencia) somente com peças.", "c1"),
            "Lote gerado automaticamente do calendário somente com peças.",
        )
        self.assertEqual(conta_label_limpo("Kwai", "Kwai · Café Aurora"), "Kwai · Café Aurora")
        self.assertEqual(conta_label_limpo("Instagram", "@cafeaurora"), "Instagram · @cafeaurora")


class TestUiTemplatesSegurancaENavegacao(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.cfg = load_config(
            {
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
                "SOCIAL_CONFIG_DIR": str(base / "cfg"),
                "SOCIAL_STATE_DIR": str(base / "state"),
                "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaUiTest!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
            nome="Helena",
        )
        self.app = create_app(self.cfg)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self):
        resp = self.client.post(
            "/entrar",
            data={"usuario": "helena", "senha": "SenhaUiTest!2026", "proximo": "/"},
            headers={**self.hdrs, "Origin": self.cfg.public_url},
        )
        self.assertEqual(resp.status_code, 303)

    def test_paginas_autenticadas_respeitam_csp_zero_js_e_topbar(self):
        self._login()
        rotas = ["/", "/marcas/cafe-aurora", "/redes", "/publicacao", "/agenda", "/trafego", "/anuncios", "/estudio", "/sistema", "/relatorios"]
        for rota in rotas:
            with self.subTest(rota=rota):
                r = self.client.get(rota, headers=self.hdrs)
                self.assertEqual(r.status_code, 200)
                csp = r.headers.get("Content-Security-Policy", "")
                self.assertIn("script-src 'none'", csp)
                html = r.get_data(as_text=True)
                self.assertNotIn("<script", html.lower())
                self.assertNotIn("href=\"\"", html)
                self.assertIn('aria-current="page"', html)
                self.assertIn('action="/sair"', html)
                self.assertIn('data:image/svg+xml', html)
                self.assertRegex(html, r'name="csrf_token"\s+value="[^"]+"')

    def test_paginas_publicas_e_erro_sem_script(self):
        for rota in ["/entrar", "/privacidade", "/termos", "/nao-existe-404"]:
            with self.subTest(rota=rota):
                r = self.client.get(rota, headers=self.hdrs)
                html = r.get_data(as_text=True)
                self.assertNotIn("<script", html.lower())
                self.assertIn("script-src 'none'", r.headers.get("Content-Security-Policy", ""))


if __name__ == "__main__":
    unittest.main()
