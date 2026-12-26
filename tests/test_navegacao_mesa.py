"""Testes sintéticos da navegação agrupada por intenção e do fluxo contextual do painel."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
import unittest
from pathlib import Path

from lxml import html as lxml_html
from PIL import Image

from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import garantir_conta_manual_marca
from app.db import connect, init_db
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca
from app.ordens import criar_ordem_envio
from app.web import create_app


class TestNavegacaoMesa(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="social-nav-mesa-")
        self.root = Path(self._tmp.name)
        self.now_ts = dt.datetime(2026, 12, 11, 15, 0, tzinfo=dt.timezone.utc).timestamp()
        self.cfg = load_config(
            {
                "SOCIAL_CONFIG_DIR": str(self.root / "cfg"),
                "SOCIAL_STATE_DIR": str(self.root / "state"),
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.marca_a = criar_marca(self.cfg.db_path, slug="marca-alfa", nome="Marca Alfa")
        self.marca_b = criar_marca(self.cfg.db_path, slug="marca-beta", nome="Marca Beta")

        self.senha = "SenhaSintetica!2026"
        criar_usuario(
            self.cfg.db_path,
            username="aprov",
            nome="Ana Aprovadora",
            senha=self.senha,
            papel="aprovador",
            marcas_slugs=["marca-alfa", "marca-beta"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor",
            nome="Edu Editor",
            senha=self.senha,
            papel="editor",
            marcas_slugs=["marca-alfa"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="leitor",
            nome="Lia Leitura",
            senha=self.senha,
            papel="leitura",
            marcas_slugs=["marca-alfa"],
        )

        self.app = create_app(self.cfg, clock=lambda: self.now_ts)
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {"Host": "127.0.0.1:3147", "Origin": "http://127.0.0.1:3147"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _login_client(self, username: str):
        client = self.app.test_client()
        r_post = client.post(
            "/entrar",
            data={"usuario": username, "senha": self.senha, "proximo": "/"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_post.status_code, 303)
        return client

    def _importar_lote_sintetico(self, *, marca: str = "marca-alfa", codigo: str = "lote-sint-01", nome: str = "Semana 1 · 10 a 14 dez", direitos: str = "") -> dict:
        d = self.root / f"dir-{codigo}-{os.urandom(3).hex()}"
        (d / "arquivos/P01").mkdir(parents=True, exist_ok=True)
        img = d / "arquivos/P01/capa.png"
        Image.new("RGB", (1080, 1350), "#1E293B").save(img, "PNG")
        manifest = {
            "marca": marca,
            "codigo": codigo,
            "semana": "2026-12-10",
            "nome": nome,
            "resumo": "Peça sintética de teste.",
            "pecas": [
                {
                    "codigo": "P01",
                    "ordem": 1,
                    "titulo": "Capa sintética",
                    "formato": "imagem",
                    "redes": ["Instagram"],
                    "legendas": {"Instagram": "Legenda sintética de teste."},
                    "texto_alternativo": "Capa sintética",
                    "direitos": direitos,
                    "srt": None,
                    "arquivos": [
                        {
                            "arquivo": "arquivos/P01/capa.png",
                            "sha256": hashlib.sha256(img.read_bytes()).hexdigest(),
                            "mime_type": "image/png",
                            "width": 1080,
                            "height": 1350,
                        }
                    ],
                }
            ],
        }
        (d / "manifesto-tecnico.json").write_text(json.dumps(manifest), encoding="utf-8")
        return importar_lote(self.cfg, d, marca_slug=marca)

    def _checar_invariantes_html(self, html_text: str, contexto: str) -> lxml_html.HtmlElement:
        self.assertNotIn("<script", html_text.lower(), contexto)
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html_text, re.IGNORECASE), contexto)
        self.assertNotIn("(s)", html_text, contexto)
        doc = lxml_html.fromstring(html_text)
        self.assertEqual(len(doc.xpath("//*[@style]")), 0, f"style inline encontrado em {contexto}")
        btns = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        self.assertLessEqual(len(btns), 1, f"Mais de 1 .btn-primary em {contexto}")
        return doc

    def test_navegacao_respeita_permissoes(self) -> None:
        # Leitura não vê Publicação, Redes nem Sistema, nem alerta de conta desconectada
        c_leitor = self._login_client("leitor")
        r_ed = c_leitor.get("/", headers=self.hdrs)
        self.assertEqual(r_ed.status_code, 200)
        doc_ed = self._checar_invariantes_html(r_ed.get_data(as_text=True), "leitor-editorial")
        hrefs_leitor = set(doc_ed.xpath("//aside[contains(@class,'sidebar')]//a/@href"))
        self.assertEqual(hrefs_leitor, {"/", "/estudio", "/agenda", "/trafego", "/anuncios", "/relatorios", "/minha-senha"})
        self.assertEqual(len(doc_ed.xpath("//aside[contains(@class,'sidebar')]//span[contains(@class,'nav-dot-warn')]")), 0)
        for rota in ("/publicacao", "/redes", "/sistema"):
            self.assertEqual(c_leitor.get(rota, headers=self.hdrs).status_code, 403, rota)

        # Aprovador vê 3 grupos e barra mobile Zero-JS com toggle + seção ativa
        c_aprov = self._login_client("aprov")
        r_ind = c_aprov.get("/trafego", headers=self.hdrs)
        self.assertEqual(r_ind.status_code, 200)
        doc_ind = self._checar_invariantes_html(r_ind.get_data(as_text=True), "aprov-trafego")
        grupos = doc_ind.xpath("//aside[contains(@class,'sidebar')]//span[contains(@class,'nav-group-label')]/text()")
        self.assertEqual([g.strip() for g in grupos], ["Editorial", "Crescimento", "Gestão"])
        self.assertEqual(len(doc_ind.xpath("//aside[contains(@class,'sidebar')]//a[@aria-current='page']")), 1)
        self.assertEqual(doc_ind.xpath("string(//div[contains(@class,'sidebar-mobile-bar')]//strong[contains(@class,'nav-mobile-page')])").strip(), "Tráfego")
        self.assertEqual(doc_ind.xpath("string(//div[contains(@class,'sidebar-mobile-bar')]//span[contains(@class,'nav-mobile-group')])").strip(), "Crescimento")
        self.assertEqual(len(doc_ind.xpath("//input[@id='sidebar-nav-toggle' and @type='checkbox']")), 1)
        self.assertEqual(len(doc_ind.xpath("//label[@for='sidebar-nav-toggle']")), 1)

        # Editor não vê Publicação, Redes nem Sistema
        c_editor = self._login_client("editor")
        r_ed_ind = c_editor.get("/", headers=self.hdrs)
        doc_ed_ind = self._checar_invariantes_html(r_ed_ind.get_data(as_text=True), "ind-editor-home")
        hrefs_ind = set(doc_ed_ind.xpath("//aside[contains(@class,'sidebar')]//a/@href"))
        self.assertNotIn("/publicacao", hrefs_ind)
        self.assertNotIn("/redes", hrefs_ind)
        self.assertNotIn("/sistema", hrefs_ind)

    def test_painel_fluxo_contextual_sem_tutorial_cobre_estados_e_permissoes(self) -> None:
        c_aprov = self._login_client("aprov")
        c_editor = self._login_client("editor")
        c_leitor = self._login_client("leitor")

        # 1) Estado vazio sem contas: aprovador vai conectar redes (sem tutorial nem link duplicado); leitor vai para agenda
        r_vazio = c_aprov.get("/", headers=self.hdrs)
        html_vazio = r_vazio.get_data(as_text=True)
        doc_vazio = self._checar_invariantes_html(html_vazio, "painel-vazio-aprov")
        self.assertNotIn("onboarding-grid", html_vazio)
        self.assertNotIn("Por onde começar", html_vazio)
        self.assertNotIn("step-card", html_vazio)
        cta_vazio = doc_vazio.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")
        self.assertEqual(len(cta_vazio), 1)
        self.assertEqual(cta_vazio[0].get("href"), "/redes#conectar")
        self.assertIn("Ligar conta", cta_vazio[0].text_content())
        # Estado vazio não duplica CTA de conectar redes
        self.assertEqual(len(doc_vazio.xpath("//div[contains(@class,'empty-promise')]//a[@href='/redes#conectar']")), 0)

        doc_vazio_leitor = self._checar_invariantes_html(c_leitor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-vazio-leitor")
        cta_leitor = doc_vazio_leitor.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_leitor.get("href"), "/agenda")
        self.assertNotIn("/redes", doc_vazio_leitor.xpath("string(//main)"))

        # 2) Lote aguardando decisão: aprovador revisa; editor abre; leitor vê (somente leitura)
        lote = self._importar_lote_sintetico(
            codigo="lote-rev",
            nome="Semana 2 · Revisão",
            direitos="Pendente: conferir direitos de voz e imagem",
        )
        lote_href = f"/lotes/{lote['lote_id']}"

        doc_rev_aprov = self._checar_invariantes_html(c_aprov.get("/", headers=self.hdrs).get_data(as_text=True), "painel-rev-aprov")
        cta_rev = doc_rev_aprov.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_rev.get("href"), lote_href)
        self.assertIn("Ver e decidir", cta_rev.text_content())
        self.assertIn("conferir direitos", doc_rev_aprov.xpath("string(//div[contains(@class,'mesa-next')])").lower())

        doc_rev_editor = self._checar_invariantes_html(c_editor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-rev-editor")
        cta_rev_ed = doc_rev_editor.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_rev_ed.get("href"), lote_href)
        self.assertIn("Abrir o próximo", cta_rev_ed.text_content())

        doc_rev_leitor = self._checar_invariantes_html(c_leitor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-rev-leitor")
        cta_rev_lt = doc_rev_leitor.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_rev_lt.get("href"), lote_href)
        self.assertIn("Ver o próximo", cta_rev_lt.text_content())
        self.assertNotIn("o seu ok", doc_rev_leitor.xpath("string(//article[contains(@class,'lote-card')])"))

        # 3) Aprova lote sem conta ativa -> aprovador é orientado a conectar conta; editor vê agenda
        _, sess_aprov = autenticar_usuario(self.cfg, username="aprov", senha=self.senha, ip="127.0.0.1", clock=lambda: self.now_ts)
        registrar_decisao(
            self.cfg,
            sessao=sess_aprov,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            acao="aprovar_sem_publicar",
        )
        doc_apr_sem_conta = self._checar_invariantes_html(c_aprov.get("/", headers=self.hdrs).get_data(as_text=True), "painel-aprov-sem-conta")
        cta_sem_conta = doc_apr_sem_conta.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_sem_conta.get("href"), "/redes#conectar")
        self.assertIn("Ligar conta", cta_sem_conta.text_content())

        doc_apr_editor = self._checar_invariantes_html(c_editor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-aprov-editor")
        cta_apr_ed = doc_apr_editor.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_apr_ed.get("href"), "/agenda")

        # 4) Conecta conta manual -> aprovador passa a ter próxima ação "Programar envio" (preservando filtro de marca)
        conta = garantir_conta_manual_marca(self.cfg, None, marca_slug="marca-alfa", rede_slug="instagram", nome="Instagram Alfa")
        doc_prog = self._checar_invariantes_html(c_aprov.get("/marcas/marca-alfa", headers=self.hdrs).get_data(as_text=True), "painel-prog-marca")
        cta_prog = doc_prog.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_prog.get("href"), "/publicacao?marca=marca-alfa")
        self.assertIn("Programar envio", cta_prog.text_content())

        # 5) Ordem atrasada tem prioridade máxima mesmo com lote novo aguardando decisão!
        with connect(self.cfg.db_path) as conn:
            peca_id = conn.execute("SELECT id FROM lote_pecas WHERE revisao_id = ?", (lote["revisao_id"],)).fetchone()["id"]
        ordem = criar_ordem_envio(
            self.cfg,
            sess_aprov,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=int(peca_id),
            conta_id=int(conta["id"]),
            agendado_para="2026-12-12T10:00",
            clock=lambda: self.now_ts,
        )
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE ordens_envio SET status = 'atrasado_decisao' WHERE id = ?", (int(ordem["ordem"]["id"]),))

        # Importa mais 1 lote pendente para provar que atraso vence revisão na prioridade
        self._importar_lote_sintetico(codigo="lote-rev-2", nome="Semana 3 · Nova")

        doc_atraso = self._checar_invariantes_html(c_aprov.get("/", headers=self.hdrs).get_data(as_text=True), "painel-atraso-aprov")
        destaque = "//section[@id='precisa-de-voce']"
        self.assertEqual(
            doc_atraso.xpath(destaque + "//a[contains(@class,'btn-primary')]/@href"),
            [f"/publicacao?marca=marca-alfa#ordem-{ordem['ordem']['id']}"],
        )
        self.assertIn("Passou da hora", doc_atraso.xpath("string(" + destaque + ")"))
        # O lote novo continua à vista, sem disputar o botão principal.
        self.assertEqual(len(doc_atraso.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-secondary')]")), 1)
        self.assertIn(f'id="ordem-{ordem["ordem"]["id"]}"', c_aprov.get("/publicacao", headers=self.hdrs).get_data(as_text=True))

        doc_atraso_marca = self._checar_invariantes_html(c_aprov.get("/marcas/marca-alfa", headers=self.hdrs).get_data(as_text=True), "painel-atraso-marca")
        self.assertEqual(len(doc_atraso_marca.xpath(destaque)), 1)

        # Leitor vê o aviso, sem botão de decisão
        doc_atraso_leitor = self._checar_invariantes_html(c_leitor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-atraso-leitor")
        self.assertIn("Avise quem aprova", doc_atraso_leitor.xpath("string(" + destaque + ")"))
        self.assertEqual(doc_atraso_leitor.xpath(destaque + "//a | " + destaque + "//button"), [])

        # Confirma que /agenda possui o alvo #atrasos real
        r_agenda = c_aprov.get("/agenda", headers=self.hdrs)
        self.assertEqual(r_agenda.status_code, 200)
        doc_agenda = self._checar_invariantes_html(r_agenda.get_data(as_text=True), "agenda-atrasos")
        self.assertEqual(len(doc_agenda.xpath("//section[@id='atrasos']")), 1)

    def test_painel_ajuste_como_proxima_acao(self) -> None:
        c_aprov = self._login_client("aprov")
        c_editor = self._login_client("editor")
        garantir_conta_manual_marca(self.cfg, None, marca_slug="marca-alfa", rede_slug="instagram", nome="Instagram Alfa")

        # Importa lote e pede ajuste -> editor e aprovador recebem "Ver o pedido"
        lote = self._importar_lote_sintetico(codigo="lote-aj", nome="Semana 4 · Ajuste")
        _, sess_aprov = autenticar_usuario(self.cfg, username="aprov", senha=self.senha, ip="127.0.0.1", clock=lambda: self.now_ts)
        registrar_decisao(
            self.cfg,
            sessao=sess_aprov,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            acao="pedir_ajuste",
            comentario="Ajustar corte inicial.",
        )
        doc_aj = self._checar_invariantes_html(c_editor.get("/", headers=self.hdrs).get_data(as_text=True), "painel-ajuste-editor")
        cta_aj = doc_aj.xpath("//section[contains(@class,'mesa-flow')]//a[contains(@class,'btn-primary')]")[0]
        self.assertEqual(cta_aj.get("href"), f"/lotes/{lote['lote_id']}")
        self.assertIn("Ver o pedido", cta_aj.text_content())

    def test_css_compilado_sem_caca_lateral_na_navegacao_e_preserva_invariantes(self) -> None:
        c_aprov = self._login_client("aprov")
        r_home = c_aprov.get("/", headers=self.hdrs)
        m = re.search(r'href="(/static/studio\.[^"]+\.css)"', r_home.get_data(as_text=True))
        self.assertIsNotNone(m)
        r_css = c_aprov.get(m.group(1), headers=self.hdrs)
        self.assertEqual(r_css.status_code, 200)
        css = r_css.get_data(as_text=True)

        # Componentes novos presentes no bundle compilado
        for seletor in (".sidebar-mobile-bar", ".mesa-flow", ".mesa-stages", ".mesa-next", ".nav-dot-warn"):
            self.assertIn(seletor, css)

        self.assertNotIn("embed", css)
        # A navegação não pode forçar rolagem horizontal
        blocos_sidebar_nav = re.findall(r"\.sidebar-nav\s*\{[^}]*\}", css)
        self.assertTrue(blocos_sidebar_nav)
        for bloco in blocos_sidebar_nav:
            self.assertNotIn("overflow-x", bloco)


if __name__ == "__main__":
    unittest.main()
