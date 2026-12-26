"""Tráfego: UTMs, mídia paga, visitas do site e proteção contra SSRF."""
from __future__ import annotations

import io
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lxml import html as lxml_html

from app import cli as app_cli
from app.auth import criar_usuario
from app.config import gerar_segredos, load_config
from app.db import init_db
from app.marcas import criar_marca
from app.trafego import (
    TrafegoErro,
    construir_url_utm,
    importar_trafego,
)
from app.url_segura import UrlInseguraErro, validar_url_publica_segura
from app.web import create_app


class TestMotoresPurosTrafegoESeo(unittest.TestCase):
    def test_construir_url_utm_normaliza_preserva_query_e_remove_utm_antigo(self):
        url, utms = construir_url_utm(
            "https://aurora.exemplo.com.br/planos?plano=anual&utm_source=antigo#preco",
            utm_source="Instagram Oficial",
            utm_medium="Reels Vídeo",
            utm_campaign="Lançamento Verão 2026!",
            utm_content="Peça A1",
        )
        self.assertEqual(utms["utm_source"], "instagram-oficial")
        self.assertEqual(utms["utm_medium"], "reels-video")
        self.assertEqual(utms["utm_campaign"], "lancamento-verao-2026")
        self.assertEqual(utms["utm_content"], "peca-a1")
        self.assertIn("plano=anual", url)
        self.assertNotIn("utm_source=antigo", url)
        self.assertTrue(url.endswith("#preco"))

        for invalida in ("javascript:alert(1)", "ftp://site.example", "https://usuario:senha@exemplo.com.br/a", ""):
            with self.assertRaises(TrafegoErro):
                construir_url_utm(
                    invalida,
                    utm_source="ig",
                    utm_medium="bio",
                    utm_campaign="teste",
                )

    def test_protecao_anti_ssrf(self):
        # Anti-SSRF bloqueia HTTP plano, localhost e IPs privados/loopback/link-local
        for bloqueada in (
            "http://exemplo.com.br/",
            "https://localhost/",
            "https://127.0.0.1/",
            "https://internal.local/",
            "https://exemplo.com.br:8443/",
        ):
            with self.assertRaises(UrlInseguraErro):
                validar_url_publica_segura(bloqueada)

        with patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(UrlInseguraErro):
                validar_url_publica_segura("https://metadata.exemplo.com/")

        with patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            limpa = validar_url_publica_segura("https://exemplo.com.br/sobre#time")
            self.assertEqual(limpa, "https://exemplo.com.br/sobre")


class TestIntegracaoWebCliSegurancaEDesignV3(unittest.TestCase):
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

        self.marca_a = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        self.marca_b = criar_marca(self.cfg.db_path, slug="outra-marca", nome="Outra Marca")

        criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaAprovador!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
            nome="Helena",
        )
        criar_usuario(
            self.cfg.db_path,
            username="editora",
            senha="SenhaEditora!2026",
            papel="editor",
            marcas_slugs=["cafe-aurora"],
            nome="Editora",
        )
        criar_usuario(
            self.cfg.db_path,
            username="leitor",
            senha="SenhaLeitura!2026",
            papel="leitura",
            marcas_slugs=["cafe-aurora"],
            nome="Leitor",
        )

        self.app = create_app(self.cfg)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {**self.hdrs, "Origin": self.cfg.public_url}

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, usuario: str, senha: str) -> str:
        r = self.client.post(
            "/entrar",
            data={"usuario": usuario, "senha": senha, "proximo": "/"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r.status_code, 303)
        page = self.client.get("/", headers=self.hdrs).get_data(as_text=True)
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
        self.assertIsNotNone(m)
        return m.group(1)

    def _assert_invariantes_v3(self, resp, *, rota: str) -> str:
        self.assertEqual(resp.status_code, 200, rota)
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'none'", csp)
        html = resp.get_data(as_text=True)
        self.assertNotIn("<script", html.lower())
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.I), f"handler inline em {rota}")
        self.assertNotIn("(s)", html, f"plural '(s)' em {rota}")
        doc = lxml_html.fromstring(html)
        self.assertEqual(len(doc.xpath("//*[@style]")), 0, f"atributo style inline em {rota}")
        primarios = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        self.assertEqual(len(primarios), 1, f"Esperado exatamente 1 .btn-primary em {rota}, encontrado {len(primarios)}")
        return html

    def test_fluxo_completo_trafego_utms_midia_paga_web_e_diagnosticos(self):
        # Sem autenticação: 401 na API e redirect no GET
        self.assertEqual(self.client.get("/api/trafego/painel", headers=self.hdrs).status_code, 401)
        self.assertEqual(self.client.get("/trafego", headers=self.hdrs).status_code, 303)

        csrf = self._login("helena", "SenhaAprovador!2026")

        # Estado inicial vazio respeita 100% Design v3
        r_vazio = self.client.get("/trafego", headers=self.hdrs)
        html_vazio = self._assert_invariantes_v3(r_vazio, rota="/trafego (vazio)")
        self.assertIn("Padronizar links UTM", html_vazio)

        # Cria link UTM via rota POST
        r_utm = self.client.post(
            "/trafego/utm/criar",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "nome": "Reels Vitrine A · Bio",
                "url_destino": "https://aurora.exemplo.com.br/?plano=mensal",
                "utm_source": "Instagram",
                "utm_medium": "Reels",
                "utm_campaign": "Semana Novembro",
                "utm_content": "Vitrine A",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_utm.status_code, 303)

        # Importa janela anterior (10 a 12/11) e janela atual (13 a 15/11) com fadiga criativa + termos desperdiçados
        csv_prev = (
            "data;campanha;investimento;receita;conversoes;cliques;impressoes;frequencia\n"
            "10/11/2026;Campanha Reels Famílias;R$ 150,00;R$ 600,00;5;120;3000;1,4\n"
            "11/11/2026;Campanha Escala Vencedora;R$ 100,00;R$ 450,00;4;90;3000;1,3\n"
        ).encode("utf-8")
        csv_cur = (
            "data;campanha;investimento;receita;conversoes;cliques;impressoes;frequencia\n"
            "13/11/2026;Campanha Reels Famílias;R$ 260,00;R$ 300,00;2;60;3000;3,2\n"
            "14/11/2026;Campanha Escala Vencedora;R$ 140,00;R$ 520,00;5;110;3500;1,6\n"
        ).encode("utf-8")
        csv_termos = (
            "data,campanha,termo,investimento,conversoes,cliques,impressoes\n"
            "2026-11-14,Busca Institucional,planilha excel gratis download,185.50,0,75,900\n"
            "2026-11-14,Busca Institucional,cafe em graos por assinatura,90.00,4,40,320\n"
        ).encode("utf-8")
        csv_web = (
            "data,utm_source,utm_medium,utm_campaign,pagina_destino,sessoes,usuarios,conversoes\n"
            "2026-11-13,instagram,cpc,semana-novembro,/,90,82,4\n"
            "2026-11-14,google,organic,,/funcionalidades,140,120,9\n"
        ).encode("utf-8")

        for payload, plat, tipo in (
            (csv_prev, "meta_ads", "midia_paga"),
            (csv_cur, "meta_ads", "midia_paga"),
            (csv_termos, "google_ads", "midia_paga"),
            (csv_web, "web_geral", "web_analytics"),
        ):
            r_imp = self.client.post(
                "/trafego/importar",
                data={
                    "csrf_token": csrf,
                    "marca": "cafe-aurora",
                    "tipo": tipo,
                    "plataforma": plat,
                    "arquivo": (io.BytesIO(payload), "relatorio.csv"),
                },
                headers=self.post_hdrs,
                content_type="multipart/form-data",
            )
            self.assertEqual(r_imp.status_code, 303)

        # Reimportar o mesmo arquivo aciona idempotência sem duplicar
        r_idem = self.client.post(
            "/trafego/importar",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "tipo": "midia_paga",
                "plataforma": "meta_ads",
                "arquivo": (io.BytesIO(csv_cur), "relatorio.csv"),
            },
            headers=self.post_hdrs,
            content_type="multipart/form-data",
        )
        self.assertEqual(r_idem.status_code, 303)
        self.assertIn("aviso=trafego_idempotente", r_idem.headers["Location"])

        # Consulta tela populada na janela 13/11 a 15/11 (janela anterior automática: 10/11 a 12/11)
        r_pop = self.client.get("/trafego?marca=cafe-aurora&inicio=2026-11-13&fim=2026-11-15", headers=self.hdrs)
        html_pop = self._assert_invariantes_v3(r_pop, rota="/trafego (populado)")
        self.assertIn('class="bar-chart-svg"', html_pop)
        self.assertIn("Fadiga criativa", html_pop)
        self.assertIn("planilha excel gratis download", html_pop)
        self.assertIn("Pronta para escala controlada", html_pop)
        self.assertIn("utm_campaign=semana-novembro", html_pop)

        # Valida contrato JSON da API
        api_json = self.client.get(
            "/api/trafego/painel?marca=cafe-aurora&inicio=2026-11-13&fim=2026-11-15",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(api_json["kpis_midia"]["investimento_reais"], 400.0)
        codigos_diag = {d["codigo"] for d in api_json["diagnosticos"]}
        self.assertIn("fadiga_criativa", codigos_diag)
        self.assertIn("desperdicio_termos", codigos_diag)

        # Isolamento multi-marca: marca alheia retorna 404
        self.assertEqual(self.client.get("/trafego?marca=outra-marca", headers=self.hdrs).status_code, 404)
        self.assertEqual(self.client.get("/api/trafego/painel?marca=outra-marca", headers=self.hdrs).status_code, 404)

    def test_visitas_de_assistentes_de_ia_tem_canal_proprio(self):
        self._login("helena", "SenhaAprovador!2026")
        importar_trafego(
            self.cfg,
            marca_slug="cafe-aurora",
            tipo="web_analytics",
            plataforma="web_geral",
            arquivo_bytes=(
                b"data,utm_source,utm_medium,utm_campaign,pagina_destino,sessoes,usuarios,conversoes\n"
                b"2026-11-14,chatgpt,ia,,/,12,12,3\n"
                b"2026-11-14,google,organic,,/,7,7,1\n"
                b"2026-11-14,indicador.example,referral,,/,2,2,0\n"
            ),
        )
        painel = self.client.get(
            "/api/trafego/painel?marca=cafe-aurora&inicio=2026-11-13&fim=2026-11-15", headers=self.hdrs
        ).get_json()
        self.assertEqual(
            [(c["canal_nome"], c["sessoes"]) for c in painel["web"]["canais"]],
            [("Assistentes de IA", 12), ("Busca orgânica", 7), ("Referência", 2)],
        )

    def test_cli_subcomandos_trafego(self):
        env_patch = {
            "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            "SOCIAL_CONFIG_DIR": str(self.cfg.config_dir),
            "SOCIAL_STATE_DIR": str(self.cfg.state_dir),
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
        }
        csv_path = Path(self.tmp.name) / "ads.csv"
        csv_path.write_text(
            "data,campanha,investimento,conversoes,cliques,impressoes\n"
            "2026-11-20,Campanha CLI,120.00,3,50,1200\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", env_patch, clear=False):
            self.assertEqual(
                app_cli.main(
                    [
                        "criar-utm",
                        "--marca",
                        "cafe-aurora",
                        "--nome",
                        "Link CLI",
                        "--url",
                        "https://aurora.exemplo.com.br",
                        "--source",
                        "youtube",
                        "--medium",
                        "shorts",
                        "--campaign",
                        "cli-nov",
                    ]
                ),
                0,
            )
            self.assertEqual(
                app_cli.main(
                    [
                        "importar-trafego",
                        "--marca",
                        "cafe-aurora",
                        "--tipo",
                        "midia_paga",
                        "--plataforma",
                        "google_ads",
                        "--arquivo",
                        str(csv_path),
                    ]
                ),
                0,
            )


if __name__ == "__main__":
    unittest.main()
