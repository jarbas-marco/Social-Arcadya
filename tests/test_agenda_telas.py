"""Testes de regressão da Elevação Visual V2 (Estúdio Social Zero-JS, 100% CSP)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from lxml.html import fromstring
from PIL import Image

from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import vincular_conta_marca
from app.db import connect, init_db
from app.lotes import importar_lote, registrar_aprovacao_peca, registrar_decisao
from app.marcas import criar_marca
from app.meta_instagram import NATIVE_POST_PREFIX, STORY_MEDIA_TYPE
from app.ordens import (
    OPCOES_VIDEO_TIKTOK,
    OrdemAcessoNegadoErro,
    OrdemValidacaoErro,
    agendar_sequencia_stories,
    criar_ordem_envio,
    executar_ordem,
    listar_pecas_aprovadas_usuario,
    registrar_remocao_story,
)
from app.publicador import FakePublicador
from app.web import (
    _estado_exibido_lote,
    _ordenar_lotes_editorial,
    create_app,
    fmt_data_curta_pt,
    fmt_duracao,
    label_fuso,
    plural,
    rede_slug_canonico,
    resumo_lote_editorial,
    tem_alerta_direitos,
    titulo_lote_limpo,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestHelpersV2(unittest.TestCase):
    def test_semana_atual_usa_os_limites_da_agenda(self):
        lotes = [{"semana": dia} for dia in ("2026-12-01", "2026-12-07", "2026-12-08", "2026-12-13", "2026-12-14")]
        atual = [l["semana"] for l in _ordenar_lotes_editorial(lotes, dt.date(2026, 12, 7)) if l["eh_semana_atual"]]
        self.assertEqual(atual, ["2026-12-07", "2026-12-08", "2026-12-13"])

    def test_resumo_nao_chama_ordens_vencidas_canceladas_ou_manuais_de_programadas(self):
        agora = dt.datetime(2026, 12, 7, 15, tzinfo=dt.timezone.utc)
        futuro = {"modo": "automatico", "status": "intencao", "agendado_para": "2026-12-09T15:00:00Z"}
        ordens = [
            {**futuro, "agendado_para": "2026-12-06T15:00:00Z"},
            {**futuro, "modo": "manual_assistido"},
            {**futuro, "status": "cancelada"},
            {**futuro, "status": "removida"},
        ]
        aprovadas = [{"aprovada": True}]
        self.assertEqual(_estado_exibido_lote("aguardando_decisao", aprovadas, ordens, agora)["rotulo"], "Aprovado")
        self.assertEqual(_estado_exibido_lote("ajuste_solicitado", aprovadas, [futuro], agora)["status"], "ajuste_solicitado")

    def test_plural_natural_pt(self):
        self.assertEqual(plural(0, "lote", "lotes"), "0 lotes")
        self.assertEqual(plural(1, "lote", "lotes"), "1 lote")
        self.assertEqual(plural(5, "lote", "lotes"), "5 lotes")
        self.assertEqual(plural(1, "peça", "peças"), "1 peça")
        self.assertEqual(plural(4, "peça", "peças"), "4 peças")
        self.assertEqual(plural(1, "dia", "dias"), "1 dia")
        self.assertEqual(plural(28, "dia", "dias"), "28 dias")

    def test_titulo_lote_limpo(self):
        self.assertEqual(
            titulo_lote_limpo("Calendário · Semana 1 (2026-11-23 a 2026-11-27)"),
            "Semana 1 · 23 a 27 nov",
        )
        self.assertEqual(
            titulo_lote_limpo("Calendário · Semana 2 (2026-11-30 a 2026-12-05)"),
            "Semana 2 · 30 nov a 5 dez",
        )
        self.assertEqual(
            titulo_lote_limpo("Semana 4 (2026-12-16 a 2026-12-19)"),
            "Semana 4 · 16 a 19 dez",
        )
        self.assertEqual(
            titulo_lote_limpo("Lote da semana · 23 a 29 de novembro"),
            "Lote da semana · 23 a 29 de novembro",
        )
        self.assertEqual(titulo_lote_limpo("Lote cafe-aurora"), "Lote cafe-aurora")

    def test_resumo_lote_editorial(self):
        auto = (
            "Lote gerado automaticamente do calendário (mes_referencia) somente com peças "
            "com arte e texto prontos. 4 peça(s) pronta(s)."
        )
        self.assertEqual(
            resumo_lote_editorial(auto, total_pecas=4, redes=["instagram"], formatos={"imagem": 2, "carrossel": 2}),
            "Pacote com 4 posts · Instagram · 2 imagens e 2 carrosséis",
        )
        self.assertEqual(
            resumo_lote_editorial("Pauta manual real do Aurora.", total_pecas=2, redes=["instagram"]),
            "Pauta manual real do Aurora.",
        )

    def test_fmt_data_curta_pt_e_fuso(self):
        self.assertEqual(fmt_data_curta_pt("2026-11-25T15:00:00Z", "America/Sao_Paulo"), "25 nov · 12h00")
        self.assertEqual(fmt_data_curta_pt("2026-11-26"), "26 nov")
        self.assertEqual(fmt_data_curta_pt("2026-12-05T15:00:00Z", "America/Sao_Paulo"), "5 dez · 12h00")
        self.assertEqual(fmt_data_curta_pt(None), "—")
        self.assertEqual(label_fuso("America/Sao_Paulo"), "Horário de Brasília")
        self.assertEqual(fmt_duracao(12.0), "0:12")
        self.assertEqual(fmt_duracao(90), "1:30")
        self.assertEqual(rede_slug_canonico("Instagram"), "instagram")
        self.assertEqual(rede_slug_canonico("tiktok-business"), "tiktok")
        self.assertEqual(rede_slug_canonico("YouTube Shorts"), "youtube-shorts")

    def test_alerta_direitos(self):
        self.assertTrue(
            tem_alerta_direitos(
                "A documentação consultada não registra liberação editorial nem detalha os direitos de voz e imagem."
            )
        )
        self.assertFalse(tem_alerta_direitos("Material da marca. Conferir liberação editorial antes de publicar."))
        self.assertFalse(tem_alerta_direitos(""))


class TestUiV2StudioViews(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = load_config(
            {
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
                "SOCIAL_CONFIG_DIR": str(self.base / "cfg"),
                "SOCIAL_STATE_DIR": str(self.base / "state"),
                "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        self.m_a = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        self.m_b = criar_marca(self.cfg.db_path, slug="marca-beta", nome="Marca Beta")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaV2Test!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
            nome="Helena",
        )
        # Fixa o relógio em 2026-11-27T15:00:00Z
        self.now_ts = dt.datetime(2026, 11, 27, 15, 0, tzinfo=dt.timezone.utc).timestamp()

        self.lote_dez = self._importar_lote_fixture(
            marca="cafe-aurora",
            codigo="cafe-aurora-cal-s04-2026-12-16",
            semana="2026-12-16",
            nome="Calendário · Semana 4 (2026-12-16 a 2026-12-19)",
            resumo="Lote gerado automaticamente do calendário (mes_referencia) somente com peças com arte e texto prontos. 1 peça(s) pronta(s).",
            slides=1,
            agendado="2026-12-16T15:00:00Z",
            direitos="Material da marca.",
            codigo_peca="D24",
        )
        self.lote_atual = self._importar_lote_fixture(
            marca="cafe-aurora",
            codigo="aurora-semana-2026-11-23-r1",
            semana="2026-11-23",
            nome="Lote da semana · 23 a 29 de novembro",
            resumo="Pauta prioritária da semana atual.",
            slides=4,
            agendado="2026-11-25T15:00:00Z",
            direitos="A documentação não registra liberação nem detalha direitos de voz e imagem.",
            codigo_peca="D03",
        )
        self.lote_beta = self._importar_lote_fixture(
            marca="marca-beta",
            codigo="beta-semana-2026-11-23",
            semana="2026-11-23",
            nome="Lote Secreto Beta",
            resumo="Resumo secreto Beta",
            slides=1,
            agendado="2026-11-26T15:00:00Z",
            direitos="Material Beta",
            codigo_peca="B99",
        )

        self.app = create_app(self.cfg, clock=lambda: self.now_ts)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}

    def tearDown(self):
        self.tmp.cleanup()

    def _importar_lote_fixture(
        self,
        *,
        marca: str,
        codigo: str,
        semana: str,
        nome: str,
        resumo: str,
        slides: int,
        agendado: str | None,
        direitos: str,
        codigo_peca: str,
        formato: str | None = None,
        redes: tuple[str, ...] = ("Instagram",),
        segunda_peca: str | None = None,
    ) -> dict:
        pasta = self.base / f"src-{codigo}"
        arqs = []
        for idx in range(1, slides + 1):
            rel = Path(f"arquivos/{codigo_peca}/{idx:02d}.png")
            full = pasta / rel
            full.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (1080, 1350), "#3730A3").save(full, "PNG")
            arqs.append(
                {
                    "arquivo": rel.as_posix(),
                    "sha256": _sha256_bytes(full.read_bytes()),
                    "mime_type": "image/png",
                    "width": 1080,
                    "height": 1350,
                }
            )
        manifesto = {
            "marca": marca,
            "codigo": codigo,
            "semana": semana,
            "nome": nome,
            "resumo": resumo,
            "pecas": [
                {
                    "codigo": codigo_peca,
                    "ordem": 1,
                    "titulo": f"{codigo_peca} · Peça teste",
                    "formato": formato or ("carrossel" if slides > 1 else "imagem"),
                    "redes": list(redes),
                    "legendas": {
                        rede: f"Legenda real de {codigo_peca}" if rede == "Instagram" else f"Legenda {rede} de {codigo_peca}"
                        for rede in redes
                    },
                    "texto_alternativo": "Alt teste",
                    "direitos": direitos,
                    "agendado_para": agendado,
                    "arquivos": arqs,
                }
            ],
        }
        if segunda_peca:
            manifesto["pecas"].append(dict(manifesto["pecas"][0], codigo=segunda_peca, titulo="Outro post", ordem=2))
        (pasta / "manifesto-tecnico.json").write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        return importar_lote(self.cfg, pasta, marca_slug=marca)

    def _login(self):
        r = self.client.post(
            "/entrar",
            data={"usuario": "helena", "senha": "SenhaV2Test!2026", "proximo": "/"},
            headers={**self.hdrs, "Origin": self.cfg.public_url},
        )
        self.assertEqual(r.status_code, 303)

    def test_home_miniaturas_ordenacao_e_zero_plurais_roboticos(self):
        self._login()
        r = self.client.get("/", headers=self.hdrs)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        # Miniaturas reais renderizadas nos cards
        self.assertIn(f'/lotes/{self.lote_atual["lote_id"]}/revisoes/{self.lote_atual["revisao_id"]}/pecas/D03/arquivos/0', html)
        self.assertIn("4 imagens", html)
        # Lote da semana atual vem ANTES da Semana 4 de dezembro!
        pos_atual, pos_dez = (
            html.index(f'<a href="/lotes/{lote["lote_id"]}">') for lote in (self.lote_atual, self.lote_dez)
        )
        self.assertLess(pos_atual, pos_dez)
        # Resumo editorial natural no lugar do boilerplate automático
        self.assertIn("Instagram · Imagem", html)
        self.assertNotIn("Lote gerado automaticamente do calendário", html)
        # ZERO (s) robótico
        self.assertNotIn("(s)", html)

    def test_lotes_exibem_publicacoes_e_agendamentos_sem_decisao_ficticia(self):
        self.now_ts = dt.datetime(2026, 12, 7, 15, tzinfo=dt.timezone.utc).timestamp()
        fixture = dict(
            marca="cafe-aurora", codigo="aurora-semana-anterior", semana="2026-12-01",
            nome="Semana 1", resumo="Duas peças", slides=1, agendado="2026-12-03T15:00:00Z",
            direitos="", codigo_peca="D01", segunda_peca="D05",
        )
        lote = self._importar_lote_fixture(**fixture)
        lote_id, rev_id = lote["lote_id"], lote["revisao_id"]
        href = f"/lotes/{lote_id}"
        conn_id = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:12345", nome="Instagram fixture", provedor_forcado="instagram-unified",
        )["id"]
        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts,
        )
        self._login()

        def cartao(path="/"):
            r = self.client.get(path, headers=self.hdrs)
            self.assertEqual(r.status_code, 200)
            card, = fromstring(r.data).xpath(
                "//article[contains(@class,'lote-card')][.//h3/a[@href=$href]]", href=href,
            )
            self.assertNotIn("Semana atual", card.text_content())
            return card

        with connect(self.cfg.db_path) as conn:
            p1, p2 = [
                row["id"] for row in conn.execute("SELECT id FROM lote_pecas WHERE revisao_id=? ORDER BY ordem", (rev_id,))
            ]
        args = dict(lote_id=lote_id, revisao_id=rev_id)
        registrar_aprovacao_peca(self.cfg, sessao, peca_id=p1, **args)
        self.assertIn("Esperando o seu ok", cartao().text_content())
        registrar_aprovacao_peca(self.cfg, sessao, peca_id=p2, **args)
        self.assertIn("Aprovado", cartao().text_content())

        registro = criar_ordem_envio(
            self.cfg, sessao, peca_id=p1, conta_id=conn_id, clock=lambda: self.now_ts - 5 * 86400, **args,
        )
        with connect(self.cfg.db_path) as conn:
            # Recibo sintético de uma publicação anterior, sem chamar rede ou worker.
            conn.execute(
                "UPDATE ordens_envio SET status='publicada', publicada_em=?, rede_post_id=? WHERE id=?",
                ("2026-12-03T15:00:31Z", "recibo-fixture", registro["ordem"]["id"]),
            )
        criar_ordem_envio(
            self.cfg, sessao, peca_id=p2, conta_id=conn_id,
            agendado_para="2026-12-09T12:00", clock=lambda: self.now_ts, **args,
        )

        for path in ("/", "/marcas/cafe-aurora"):
            body = cartao(path).text_content()
            self.assertIn("1 publicada · 1 programada", body)
            self.assertNotIn("Esperando o", body)
        detalhe = fromstring(self.client.get(href, headers=self.hdrs).data)
        self.assertIn("1 publicada · 1 programada", detalhe.xpath("string(//main//*[h1])"))
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT status FROM lote_revisoes WHERE id=?", (rev_id,)).fetchone()[0], "aguardando_decisao")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM decisoes_lote").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 2)

        nova = self._importar_lote_fixture(**{**fixture, "resumo": "Nova versão para revisar"})
        self.assertNotEqual(nova["revisao_id"], rev_id)
        body = cartao().text_content()
        self.assertIn("O ok caiu", body)
        self.assertNotIn("programada", body)
        self.assertNotIn("publicada", body)

    def test_lote_carrossel_css_puro_alerta_direitos_e_decisao_unica(self):
        self._login()
        r = self.client.get(f'/lotes/{self.lote_atual["lote_id"]}', headers=self.hdrs)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn('class="car-radio"', html)
        self.assertIn("1 de 4", html)
        self.assertIn("4 de 4", html)
        # Alerta de direitos visível fora de <details>
        self.assertIn("Atenção aos direitos de voz e imagem", html)
        # Data formatada sem ISO cru
        self.assertIn("25 nov · 12h00", html)
        self.assertNotIn("2026-11-25T15:00:00Z", html)
        # Cada decisão tem um botão só
        for acao in ("aprovar_sem_publicar", "pedir_ajuste"):
            self.assertEqual(html.count(f'value="{acao}"'), 1, acao)
        self.assertNotIn('value="aprovar_e_publicar"', html)
        self.assertNotIn("(s)", html)

    def test_agenda_grade_visual_isolada_por_marca(self):
        self._login()
        r = self.client.get("/agenda?mes=2026-11&dia=2026-11-25", headers=self.hdrs)
        self.assertEqual(r.status_code, 200)
        doc = fromstring(r.data)
        self.assertEqual(doc.xpath("string(//main//h1)"), "Novembro 2026")
        self.assertEqual(doc.xpath("string(//*[@id='previa-titulo'])"), "D03 · Peça teste")
        self.assertIn("/pecas/D03/arquivos/0", doc.xpath("string(//*[@id='previa-peca']//img/@src)"))
        quinta = doc.xpath("//a[starts-with(@aria-label, 'Quinta-feira, 26 de novembro')]")
        self.assertEqual(len(quinta), 1)
        r_quinta = self.client.get(quinta[0].get("href"), headers=self.hdrs)
        self.assertEqual(r_quinta.status_code, 200)
        for texto in ("B99", "B88", "Marca Beta"):
            self.assertNotIn(texto, r.get_data(as_text=True))
            self.assertNotIn(texto, r_quinta.get_data(as_text=True))
        self.assertEqual(self.client.get("/agenda?marca=marca-beta", headers=self.hdrs).status_code, 404)

    def _dupla_agenda(self):
        lote = self._importar_lote_fixture(
            marca="cafe-aurora", codigo="dupla-agenda", semana="2026-12-01",
            nome="Lote com dois posts", resumo="", slides=2, agendado="2026-12-01T15:00:00Z",
            direitos="", codigo_peca="D01", segunda_peca="D02",
        )
        self._login()
        return lote, "/agenda?marca=cafe-aurora&rede=instagram&visao=mes&dia=2026-12-01&slide=2"

    def test_agenda_aprova_so_o_post_e_preserva_contexto_sem_programar_envio(self):
        lote, url = self._dupla_agenda()
        lote_id, revisao_id = lote["lote_id"], lote["revisao_id"]
        tela = fromstring(self.client.get(url, headers=self.hdrs).data)
        previa = tela.get_element_by_id("previa-peca")
        self.assertIn("Aprovar não publica nada.", previa.text_content())
        form = previa.xpath(".//form[.//button[@value='aprovar']]")[0]
        self.assertEqual(form.xpath("normalize-space(.//button)"), "Aprovar")
        self.assertFalse(form.xpath("ancestor::details"), "À vista, sem abrir nada.")
        self.assertFalse(previa.xpath(".//form[@id='agenda-programar-calendario']"))
        dados = {campo.name: campo.value for campo in form.inputs if campo.name}
        dados["acao"] = "aprovar"
        self.assertIn(f"/agenda/lotes/{lote_id}/revisoes/{revisao_id}/pecas/", form.action)

        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        legado = {**dados, "acao": "aprovar_sem_publicar", "revisao_id": revisao_id}
        self.assertEqual(self.client.post(f"/lotes/{lote_id}/decisao", data=legado, headers=headers).status_code, 409)
        resposta = self.client.post(form.action, data=dados, headers=headers)
        self.assertEqual(resposta.status_code, 303)
        retorno = urlsplit(resposta.location)
        self.assertEqual(retorno.path, "/agenda")
        self.assertEqual(retorno.fragment, "previa-peca")
        self.assertEqual(parse_qs(retorno.query), {
            **parse_qs(urlsplit(url).query),
            "item": [f"{lote_id}-{revisao_id}-D01"],
            "destino": ["instagram"],
            "previa": ["peca"],
            "aviso": ["peca_aprovada"],
        })

        tela = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        previa = tela.get_element_by_id("previa-peca")
        self.assertIn("Aprovado. Nada foi publicado.", previa.text_content())
        self.assertIn("Aprovado · falta programar", previa.text_content())
        self.assertFalse(previa.xpath(".//form"))
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 303)
        ir_segundo = resposta.location.replace("-D01", "-D02").replace("&aviso=peca_aprovada", "")
        outro = fromstring(self.client.get(ir_segundo, headers=self.hdrs).data).get_element_by_id("previa-peca")
        self.assertIn("Esperando o seu ok", outro.text_content())
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(
                [d["codigo_peca"] for d in conn.execute("SELECT p.codigo_peca FROM aprovacoes_peca a JOIN lote_pecas p ON p.id = a.peca_id")],
                ["D01"],
            )
            self.assertEqual(conn.execute("SELECT status FROM lote_revisoes WHERE id = ?", (revisao_id,)).fetchone()[0], "aguardando_decisao")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM decisoes_lote").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM intencoes_publicacao").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 0)

    def test_agenda_aprova_os_stories_da_sequencia_juntos_sem_programar_envio(self):
        self._importar_lote_fixture(
            marca="cafe-aurora", codigo="sequencia-stories", semana="2026-12-02",
            nome="Lote misto", resumo="", slides=1, agendado="2026-12-02T12:00:00Z",
            direitos="", codigo_peca="FEED",
        )
        pasta = self.base / "src-sequencia-stories"
        caminho = pasta / "manifesto-tecnico.json"
        manifesto = json.loads(caminho.read_text(encoding="utf-8"))
        feed = manifesto["pecas"][0]
        codigos = [f"VITRINE-STORY-{indice:02d}" for indice in (1, 2, 3)]
        stories = [
            dict(feed, codigo=codigo, titulo=f"Vitrine · Story {indice}/3 · Tela {indice}",
                 formato="story", ordem=5 - indice, agendado_para=f"2026-12-02T12:0{indice - 1}:00Z")
            for indice, codigo in enumerate(codigos, 1)
        ]
        outro = dict(stories[0], codigo="OUTRO-STORY-01", titulo="Vitrine · Story 1/3 · Outra peça")
        manifesto["pecas"] = [feed, outro, *reversed(stories)]
        caminho.write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        lote = importar_lote(self.cfg, pasta)
        lote_id, revisao_id = lote["lote_id"], lote["revisao_id"]
        conta = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:12345", nome="Instagram fixture", provedor_forcado="instagram-unified",
        )
        self._login()
        url = f"/agenda?marca=cafe-aurora&dia=2026-12-02&item={lote_id}-{revisao_id}-{codigos[1]}"
        tela = fromstring(self.client.get(url, headers=self.hdrs).data)
        cartao, = tela.xpath("//div[@class='agenda-reviews']//a[contains(@href, '-VITRINE-STORY-')]")
        self.assertIn("Vitrine", cartao.text_content())
        self.assertIn("3 Stories", cartao.text_content())
        self.assertEqual(cartao.get("aria-current"), "true")
        self.assertIn(f"-{codigos[0]}", cartao.get("href"))
        self.assertEqual(len(tela.xpath("//div[@class='agenda-reviews']//a[@class='agenda-card']")), 3)
        dia = tela.xpath("//a[@aria-current='date']")[0]
        self.assertTrue(dia.get("aria-label").endswith("3 posts"))
        self.assertNotIn("09:01", dia.text_content())
        self.assertNotIn("09:02", dia.text_content())
        previa = tela.get_element_by_id("previa-peca")
        self.assertEqual(previa.xpath("string(.//*[@id='previa-titulo'])"), "Vitrine · Sequência de Stories")
        midia, = previa.xpath(".//div[contains(@class, 'agenda-media-large')]//img/@src")
        self.assertEqual(midia.split("/")[-3], codigos[1])
        self.assertEqual(previa.xpath("string(.//a[@class='agenda-original']/@href)"), midia)
        for rotulo, codigo in (("Story anterior", codigos[0]), ("Story seguinte", codigos[2])):
            atalho = previa.xpath(f"string(.//a[@aria-label='{rotulo}']/@href)")
            self.assertIn(f"-{codigo}", atalho)
            outra_previa = fromstring(self.client.get(atalho, headers=self.hdrs).data).get_element_by_id("previa-peca")
            self.assertIn(f"/{codigo}/arquivos/0", outra_previa.xpath("string(.//img/@src)"))
        ver_todas = previa.xpath("string(.//a[normalize-space()='Ver todas']/@href)")
        galeria = fromstring(self.client.get(ver_todas, headers=self.hdrs).data).get_element_by_id("previa-peca")
        midias = galeria.xpath(".//section[@aria-label='Sequência de Stories']//img/@src")
        self.assertEqual([src.split("/")[-3] for src in midias], codigos)
        partes = galeria.xpath(".//figcaption/a")
        self.assertEqual(len(partes), 3)
        for parte, codigo in zip(partes, codigos):
            self.assertIn(f"-{codigo}", parte.get("href"))
        self.assertEqual(partes[1].get("aria-current"), "true")
        form, = previa.xpath(".//form[.//button[@value='aprovar_sequencia']]")
        self.assertFalse(previa.xpath(".//form[.//button[@value='aprovar_e_publicar']]"))
        dados = {campo.name: campo.value for campo in form.inputs if campo.name}
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        antiga = self.client.post(form.action, data={**dados, "acao": "aprovar"}, headers=headers)
        self.assertEqual(antiga.status_code, 409)
        envio = {**dados, "conta_id": conta["id"], "rede": "instagram", "modo": "automatico"}
        combinada = self.client.post(form.action, data={**envio, "acao": "aprovar_e_publicar"}, headers=headers)
        self.assertEqual(combinada.status_code, 409)

        dados["acao"] = "aprovar_sequencia"
        for _ in range(2):
            resposta = self.client.post(form.action, data=dados, headers=headers)
            self.assertEqual(resposta.status_code, 303)
        tela = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        previa = tela.get_element_by_id("previa-peca")
        self.assertIn("Stories aprovados", previa.text_content())
        self.assertFalse(previa.xpath(".//button[@value='aprovar_sequencia']"))
        self.assertFalse(previa.xpath(".//button[@value='publicar']"))
        self.assertEqual(parse_qs(urlsplit(resposta.location).query)["item"], [f"{lote_id}-{revisao_id}-{codigos[1]}"])
        with connect(self.cfg.db_path) as conn:
            aprovacoes = conn.execute(
                """SELECT p.codigo_peca, a.quando FROM aprovacoes_peca a
                    JOIN lote_pecas p ON p.id = a.peca_id ORDER BY p.codigo_peca""",
            ).fetchall()
            self.assertEqual([row["codigo_peca"] for row in aprovacoes], codigos)
            self.assertEqual(len({row["quando"] for row in aprovacoes}), 1)
            for tabela in ("decisoes_lote", "intencoes_publicacao", "ordens_envio"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {tabela}").fetchone()[0], 0)

        for codigo in ("FEED", "OUTRO-STORY-01"):
            tela = fromstring(self.client.get(url.replace(codigos[1], codigo), headers=self.hdrs).data)
            previa = tela.get_element_by_id("previa-peca")
            self.assertTrue(previa.xpath(".//button[@value='aprovar']"))

        terceiro = fromstring(self.client.get(partes[2].get("href"), headers=self.hdrs).data)
        atalho = terceiro.xpath("string(//*[@id='previa-peca']//a[normalize-space()='Programar sequência']/@href)")
        publicacao = fromstring(self.client.get(atalho, headers=self.hdrs).data)
        programar, = publicacao.xpath("//form[@action='/ordens']")
        opcao, = programar.xpath(".//select[@name='peca_ref']/option[@selected]")
        self.assertEqual(len(programar.xpath(".//select[@name='peca_ref']/option")), 1)
        self.assertIn("Vitrine · Sequência de 3 Stories", opcao.text_content())
        horario = "2026-12-03T15:40"
        agendamento = dict(programar.form_values(), acao="salvar_agendamento", agendado_para=horario)
        self.assertEqual(self.client.post(form.action, data={**envio, "acao": "publicar"}, headers=headers).status_code, 409)
        ref = agendamento["peca_ref"]
        avulsa = {**agendamento, "peca_ref": ref.removesuffix(":sequencia")}
        self.assertEqual(self.client.post(programar.action, data=avulsa, headers=headers).status_code, 409)

        with connect(self.cfg.db_path) as conn:
            story3 = conn.execute(
                "SELECT id, arquivos_json FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = ?",
                (revisao_id, codigos[2]),
            ).fetchone()
            conn.execute("UPDATE lote_pecas SET arquivos_json = '[]' WHERE id = ?", (story3["id"],))
        invalido = self.client.post(programar.action, data=agendamento, headers=headers)
        self.assertEqual(invalido.status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 0)
            conn.execute("UPDATE lote_pecas SET arquivos_json = ? WHERE id = ?", (story3["arquivos_json"], story3["id"]))

        agendou = self.client.post(programar.action, data=agendamento, headers=headers)
        self.assertEqual(agendou.status_code, 303)
        confirmacao = fromstring(self.client.get(agendou.location, headers=self.hdrs).data)
        self.assertIn("Agendamento da sequência de Stories salvo.", confirmacao.xpath("string(//*[@role='status'])"))
        agenda_nova = confirmacao.xpath("string(//*[@role='status']//a/@href)")
        self.assertIn("dia=2026-12-03", agenda_nova)
        tela_envio = fromstring(self.client.get(agenda_nova, headers=self.hdrs).data)
        cartao, = tela_envio.xpath("//a[@class='agenda-card' and contains(@href, '-VITRINE-STORY-')]")
        self.assertIn("15:40", cartao.text_content())
        self.assertIn("Programada", cartao.text_content())
        agenda_antiga = fromstring(self.client.get(url, headers=self.hdrs).data)
        self.assertFalse(agenda_antiga.xpath("//*[@id='dia-agenda']//a[@class='agenda-card' and contains(@href, '-VITRINE-STORY-')]"))
        repetida = self.client.post(programar.action, data=agendamento, headers=headers)
        self.assertIn("aviso=agendamento_existente", repetida.location)
        with connect(self.cfg.db_path) as conn:
            ordens = conn.execute(
                """SELECT o.id, p.codigo_peca, o.agendado_para FROM ordens_envio o
                     JOIN lote_pecas p ON p.id = o.peca_id ORDER BY o.id"""
            ).fetchall()
        self.assertEqual([o["codigo_peca"] for o in ordens], codigos)
        self.assertEqual({o["agendado_para"] for o in ordens}, {"2026-12-03T18:40:00Z"})

        publicador = FakePublicador()
        publicador.adicionar_conta(conta["postiz_id"], conta["provedor"])
        vencimento = dt.datetime.fromisoformat("2026-12-03T18:40:00+00:00").timestamp()
        clock = lambda: vencimento
        with patch.object(publicador, "criar_post") as criar:
            fora_de_ordem = executar_ordem(self.cfg, ordens[2]["id"], publicador, clock=clock)
            self.assertEqual(fora_de_ordem["motivo"], "aguardando_story_anterior")
            criar.assert_not_called()
            for idx, ordem in enumerate(ordens, 1):
                recibo_id = str(idx)
                criar.return_value = {
                    "state": "PUBLISHED", "media_type": STORY_MEDIA_TYPE,
                    "integration_id": conta["postiz_id"], "rede_post_id": recibo_id,
                    "postiz_id": f"{NATIVE_POST_PREFIX}{recibo_id}",
                }
                confirmada = executar_ordem(self.cfg, ordem["id"], publicador, clock=clock)
                self.assertEqual(confirmada["ordem"]["status"], "publicada", confirmada["ordem"]["detalhe"])
            self.assertEqual(criar.call_count, 3)

        conta_legada = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:67890", nome="Instagram legado", provedor_forcado="instagram-unified",
        )
        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts,
        )
        primeiro_id = int(ref.split(":")[2])
        legada = criar_ordem_envio(
            self.cfg, sessao, lote_id=lote_id, revisao_id=revisao_id, peca_id=primeiro_id,
            conta_id=conta_legada["id"], agendado_para=horario, rede_agenda="instagram", clock=lambda: self.now_ts,
        )["ordem"]
        publicador.adicionar_conta(conta_legada["postiz_id"], conta_legada["provedor"])
        with patch.object(publicador, "criar_post", return_value={
            "state": "PUBLISHED", "media_type": STORY_MEDIA_TYPE, "integration_id": conta_legada["postiz_id"],
            "rede_post_id": "4", "postiz_id": f"{NATIVE_POST_PREFIX}4",
        }):
            executar_ordem(self.cfg, legada["id"], publicador, clock=clock)
        conflito = self.client.post(programar.action, data={**agendamento, "conta_id": conta_legada["id"]}, headers=headers)
        self.assertEqual(conflito.status_code, 409)
        self.assertIn("registre a remoção em Publicação", conflito.get_data(as_text=True))
        with connect(self.cfg.db_path) as conn:
            legado, = conn.execute(
                "SELECT id, status, rede_post_id FROM ordens_envio WHERE conta_id = ?", (conta_legada["id"],),
            ).fetchall()
        self.assertEqual(tuple(legado), (legada["id"], "publicada", "4"))

        manifesto["resumo"] = "Nova revisão precisa de nova aprovação."
        caminho.write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        atual = importar_lote(self.cfg, pasta)
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 409)
        nova_url = url.replace(f"{lote_id}-{revisao_id}-", f"{lote_id}-{atual['revisao_id']}-")
        nova_previa = fromstring(self.client.get(nova_url, headers=self.hdrs).data).get_element_by_id("previa-peca")
        self.assertTrue(nova_previa.xpath(".//button[@value='aprovar_sequencia']"))

    def _publicar_primeiro_story(self, *, sequencia_agendada=False):
        self._importar_lote_fixture(
            marca="cafe-aurora", codigo="sequencia-para-republicar", semana="2026-12-02",
            nome="Lote de teste", resumo="", slides=1, agendado="2026-12-02T12:00:00Z",
            direitos="", codigo_peca="FEED",
        )
        pasta = self.base / "src-sequencia-para-republicar"
        caminho = pasta / "manifesto-tecnico.json"
        manifesto = json.loads(caminho.read_text(encoding="utf-8"))
        manifesto["pecas"] = [
            dict(manifesto["pecas"][0], codigo=f"VITRINE-STORY-{i:02d}", titulo=f"Vitrine · Story {i}/3 · Tela {i}",
                 ordem=i, formato="story", agendado_para=f"2026-12-02T12:0{i - 1}:00Z")
            for i in range(1, 4)
        ]
        caminho.write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        lote = importar_lote(self.cfg, pasta)
        lote_id, revisao_id = lote["lote_id"], lote["revisao_id"]
        conta = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:13579", nome="@insta-fixture", provedor_forcado="instagram-unified",
        )
        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts,
        )
        registrar_decisao(
            self.cfg, sessao=sessao, lote_id=lote_id, revisao_id=revisao_id, acao="aprovar_sem_publicar",
        )
        with connect(self.cfg.db_path) as conn:
            peca_id = conn.execute(
                "SELECT id FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = 'VITRINE-STORY-01'", (revisao_id,),
            ).fetchone()["id"]
        agendar = agendar_sequencia_stories if sequencia_agendada else criar_ordem_envio
        original = agendar(
            self.cfg, sessao, lote_id=lote_id, revisao_id=revisao_id, peca_id=peca_id,
            conta_id=conta["id"], agendado_para="2026-11-27T12:05", clock=lambda: self.now_ts,
        )["ordem"]
        publicador = FakePublicador()
        publicador.adicionar_conta(conta["postiz_id"], conta["provedor"])
        self.now_ts += 305
        recibo = "123456"
        with patch.object(publicador, "criar_post", return_value={
            "state": "PUBLISHED", "media_type": STORY_MEDIA_TYPE, "integration_id": conta["postiz_id"],
            "rede_post_id": recibo, "postiz_id": f"{NATIVE_POST_PREFIX}{recibo}",
        }):
            publicada = executar_ordem(self.cfg, original["id"], publicador, clock=lambda: self.now_ts)["ordem"]
        self.assertEqual(publicada["status"], "publicada")
        self._login()
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        tela = fromstring(self.client.get("/publicacao?marca=cafe-aurora", headers=self.hdrs).data)
        form, = tela.xpath("//form[contains(@action, 'remocao-story')]")
        return sessao, publicada, form, headers

    def test_agenda_aprova_sequencia_e_preserva_horarios_individuais_atomicamente(self):
        self._importar_lote_fixture(
            marca="cafe-aurora", codigo="sequencia-calendario", semana="2026-12-02", nome="Stories",
            resumo="", slides=1, agendado="2026-12-02T12:00:00Z", direitos="", codigo_peca="FEED",
        )
        pasta = self.base / "src-sequencia-calendario"
        caminho = pasta / "manifesto-tecnico.json"
        manifesto = json.loads(caminho.read_text(encoding="utf-8"))
        manifesto["pecas"] = [
            dict(manifesto["pecas"][0], codigo=f"VITRINE-STORY-{i:02d}", titulo=f"Vitrine · Story {i}/2 · Tela {i}",
                 ordem=i, formato="story", agendado_para=f"2026-12-02T09:0{i - 1}")
            for i in (1, 2)
        ]
        caminho.write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        lote = importar_lote(self.cfg, pasta)
        vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
            postiz_id="fake-story-standalone", nome="@standalone-fixture",
        )
        self._login()
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        url = f"/agenda?dia=2026-12-02&item={lote['lote_id']}-{lote['revisao_id']}-VITRINE-STORY-02"
        apenas_standalone = fromstring(self.client.get(url, headers=self.hdrs).data)
        self.assertFalse(apenas_standalone.xpath("//*[@id='agenda-programar-calendario']"))
        self.assertIn("ligue uma conta comercial do Instagram", apenas_standalone.text_content())
        vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:13579", nome="@insta-fixture", provedor_forcado="instagram-unified",
        )
        form = fromstring(self.client.get(url, headers=self.hdrs).data).get_element_by_id("agenda-programar-calendario")
        self.assertIn("2 Stories nos horários previstos", form.text_content())
        self.assertEqual(form.xpath(".//ol/li/text()"), ["2 dez · 09h00", "2 dez · 09h01"])
        dados = dict(form.form_values(), acao="aprovar_e_programar")
        self.assertEqual(dados["agendado_para"], "2026-12-02T12:00:00Z,2026-12-02T12:01:00Z")
        incompleto = self.client.post(form.action, data={**dados, "agendado_para": "2026-12-02T12:00:00Z"}, headers=headers)
        self.assertEqual(incompleto.status_code, 409)

        with connect(self.cfg.db_path) as conn:
            story = conn.execute("SELECT id, arquivos_json FROM lote_pecas WHERE revisao_id = ? AND ordem = 2", (lote["revisao_id"],)).fetchone()
            conn.execute("UPDATE lote_pecas SET arquivos_json = '[]' WHERE id = ?", (story["id"],))
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM aprovacoes_peca").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 0)
            conn.execute("UPDATE lote_pecas SET arquivos_json = ? WHERE id = ?", (story["arquivos_json"], story["id"]))

        ok = self.client.post(form.action, data=dados, headers=headers)
        self.assertEqual(ok.status_code, 303)
        self.assertIn("agenda_sequencia_programada", ok.location)
        outra = self.client.post(form.action, data=dados, headers=headers)
        self.assertIn("peca_ordem_existente", outra.location)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM aprovacoes_peca").fetchone()[0], 2)
            ordens = conn.execute("SELECT id, agendado_para, opcoes_json FROM ordens_envio ORDER BY id").fetchall()
        self.assertEqual([o["agendado_para"] for o in ordens], ["2026-12-02T12:00:00Z", "2026-12-02T12:01:00Z"])
        self.assertEqual([json.loads(o["opcoes_json"])["ordem_story_anterior"] for o in ordens], [None, ordens[0]["id"]])

    def test_remocao_informada_preserva_recibo_e_libera_agendar_sequencia(self):
        sessao, publicada, form, headers = self._publicar_primeiro_story()
        dados = dict(form.form_values())
        recibo = publicada["rede_post_id"]
        self.assertEqual(dados["recibo"], recibo)
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 400)
        dados["removido_no_instagram"] = "sim"
        self.assertEqual(self.client.post(form.action, data={**dados, "recibo": "999"}, headers=headers).status_code, 409)
        self.assertEqual(self.client.post(form.action, data={**dados, "csrf_token": ""}, headers=headers).status_code, 403)
        for proibida in (replace(sessao, papel="editor"), replace(sessao, marca_ids=(self.m_b["id"],))):
            with self.assertRaises(OrdemAcessoNegadoErro):
                registrar_remocao_story(self.cfg, proibida, ordem_id=publicada["id"], recibo=recibo)
        for _ in range(2):
            resposta = self.client.post(form.action, data=dados, headers=headers)
            self.assertEqual(resposta.status_code, 303)
        tela = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        self.assertIn("Remoção registrada. Nenhum envio foi programado.", tela.text_content())
        self.assertIn("Remoção informada", tela.text_content())
        self.assertFalse(tela.xpath("//form[contains(@action, 'remocao-story')]"))
        programar, = tela.xpath("//form[@action='/ordens']")
        agendamento = dict(programar.form_values(), acao="salvar_agendamento", agendado_para="2026-11-28T16:00")
        lote_id, revisao_id, peca_id = (publicada[k] for k in ("lote_id", "revisao_id", "peca_id"))
        self.assertEqual(agendamento["peca_ref"], f"{lote_id}:{revisao_id}:{peca_id}:sequencia")
        self.assertEqual(agendamento["conta_id"], str(publicada["conta_id"]))
        with connect(self.cfg.db_path) as conn:
            historico, = conn.execute("SELECT * FROM ordens_envio").fetchall()
            self.assertEqual(historico["status"], "removida")
            for chave in ("id", "rede_post_id", "postiz_post_id", "publicada_em", "autorizado_em"):
                self.assertEqual(historico[chave], publicada[chave])
            evento, = conn.execute(
                "SELECT ordem_id, username, detalhe FROM auditoria_ordens WHERE evento = 'remocao_story_informada'",
            ).fetchall()
            self.assertEqual(tuple(evento), (publicada["id"], "helena", f"recibo={recibo}"))

        futuro = self.client.post(programar.action, data=agendamento, headers=headers)
        self.assertEqual(futuro.status_code, 303)
        repetida = self.client.post(programar.action, data=agendamento, headers=headers)
        self.assertIn("aviso=agendamento_existente", repetida.location)
        with connect(self.cfg.db_path) as conn:
            novos = conn.execute(
                "SELECT id, status, agendado_para, opcoes_json FROM ordens_envio WHERE status != 'removida' ORDER BY id",
            ).fetchall()
        self.assertEqual(len(novos), 3)
        self.assertEqual({(o["status"], o["agendado_para"]) for o in novos}, {("intencao", "2026-11-28T19:00:00Z")})
        self.assertEqual(
            [json.loads(o["opcoes_json"]).get("ordem_story_anterior") for o in novos],
            [None, novos[0]["id"], novos[1]["id"]],
        )
        self.assertTrue(all(o["id"] > publicada["id"] for o in novos))
        antiga = fromstring(self.client.get("/agenda?marca=cafe-aurora&dia=2026-11-27", headers=self.hdrs).data)
        self.assertFalse(antiga.xpath("//*[@id='dia-agenda']//a[contains(@href, 'VITRINE-STORY')]"))
        nova = fromstring(self.client.get("/agenda?marca=cafe-aurora&dia=2026-11-28", headers=self.hdrs).data)
        cartao, = nova.xpath("//*[@id='dia-agenda']//a[@class='agenda-card' and contains(@href, 'VITRINE-STORY')]")
        self.assertIn("Programada", cartao.text_content())

    def test_reagendar_sequencia_apos_remocao_substitui_so_pendencias_locais(self):
        _, publicada, form, headers = self._publicar_primeiro_story(sequencia_agendada=True)
        resposta = self.client.post(
            form.action, data=dict(form.form_values(), removido_no_instagram="sim"), headers=headers,
        )
        self.assertEqual(resposta.status_code, 303)
        tela = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        programar, = tela.xpath("//form[@action='/ordens']")
        agenda = dict(programar.form_values(), acao="salvar_agendamento", agendado_para="2026-11-28T16:00")

        with connect(self.cfg.db_path) as conn:
            segundo, terceiro = [row["id"] for row in conn.execute(
                "SELECT id FROM ordens_envio WHERE status = 'intencao' ORDER BY id",
            )]
            conn.execute("UPDATE ordens_envio SET status = 'incerta' WHERE id = ?", (terceiro,))
        bloqueado = self.client.post(programar.action, data=agenda, headers=headers)
        self.assertEqual(bloqueado.status_code, 409)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(
                [tuple(o) for o in conn.execute("SELECT id, status FROM ordens_envio ORDER BY id")],
                [(publicada["id"], "removida"), (segundo, "intencao"), (terceiro, "incerta")],
            )
            conn.execute("UPDATE ordens_envio SET status = 'intencao' WHERE id = ?", (terceiro,))

        self.assertEqual(self.client.post(programar.action, data=agenda, headers=headers).status_code, 303)
        with connect(self.cfg.db_path) as conn:
            ordens = conn.execute("SELECT id, status, opcoes_json FROM ordens_envio ORDER BY id").fetchall()
            eventos = conn.execute(
                "SELECT ordem_id FROM auditoria_ordens WHERE evento = 'story_pendente_substituido' ORDER BY id",
            ).fetchall()
        self.assertEqual([o["status"] for o in ordens], ["removida", "substituida", "substituida"] + ["intencao"] * 3)
        self.assertEqual([e["ordem_id"] for e in eventos], [segundo, terceiro])
        self.assertEqual(
            [json.loads(o["opcoes_json"])["ordem_story_anterior"] for o in ordens[3:]],
            [None, ordens[3]["id"], ordens[4]["id"]],
        )

    def test_remocao_nao_preseleciona_outro_destino_quando_conta_original_esta_inativa(self):
        _, publicada, form, headers = self._publicar_primeiro_story()
        alternativa = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-unified",
            postiz_id="meta-ig:24680", nome="@outra-conta-fixture", provedor_forcado="instagram-unified",
        )
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE contas_sociais SET ativa = 0 WHERE id = ?", (publicada["conta_id"],))
        resposta = self.client.post(
            form.action, data=dict(form.form_values(), removido_no_instagram="sim"), headers=headers,
        )
        self.assertEqual(resposta.status_code, 303)
        tela = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        self.assertIn("A publicação original não está disponível para reagendar.", tela.text_content())
        programar, = tela.xpath("//form[@action='/ordens']")
        self.assertEqual(programar.xpath(".//select[@required]/option[@selected and @disabled]/@value"), ["", ""])
        self.assertEqual(programar.xpath(".//select[@name='conta_id']/option[not(@disabled)]/@value"), [str(alternativa["id"])])

    def test_agenda_aprova_e_agenda_so_o_post_na_conta_escolhida(self):
        lote, url = self._dupla_agenda()
        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts,
        )
        conta = vincular_conta_marca(
            self.cfg, sessao, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
            postiz_id="fake-peca-instagram", nome="@instagram-fixture",
        )
        outra_rede = vincular_conta_marca(
            self.cfg, sessao, marca_slug="cafe-aurora", rede_ou_provedor="tiktok-business",
            postiz_id="fake-peca-tiktok", nome="@tiktok-fixture",
        )
        tela = fromstring(self.client.get(url, headers=self.hdrs).data)
        form = tela.xpath("//*[@id='agenda-publicar-peca']//form")[0]
        self.assertEqual(form.xpath(".//select/option/@value"), [str(conta["id"])])
        dados = {campo.name: campo.value for campo in form.inputs if campo.name}
        dados.update(acao="aprovar_e_publicar", conta_id=str(conta["id"]), agendado_para="2026-12-01T12:10")
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        self.assertEqual(self.client.post(form.action, data={**dados, "conta_id": outra_rede["id"]}, headers=headers).status_code, 400)
        self.assertEqual(self.client.post(form.action, data={**dados, "modo": "manual_assistido", "agendado_para": ""}, headers=headers).status_code, 409)
        self.assertEqual(self.client.post(form.action, data={**dados, "agendado_para": "2026-11-27T11:59"}, headers=headers).status_code, 400)
        self.assertFalse(listar_pecas_aprovadas_usuario(self.cfg, sessao))

        resposta = self.client.post(form.action, data=dados, headers=headers)
        self.assertEqual(resposta.status_code, 303)
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 303)
        previa = fromstring(self.client.get(resposta.location, headers=self.hdrs).data).get_element_by_id("previa-peca")
        self.assertIn("12:10", previa.text_content())
        self.assertIn("Envio deste post registrado", previa.text_content())
        self.assertFalse(previa.xpath(".//form"))
        self.assertEqual([p["codigo_peca"] for p in listar_pecas_aprovadas_usuario(self.cfg, sessao)], ["D01"])

        with connect(self.cfg.db_path) as conn:
            ordens = conn.execute("SELECT * FROM ordens_envio").fetchall()
        self.assertEqual(len(ordens), 1)
        ordem = ordens[0]
        self.assertEqual(ordem["revisao_id"], lote["revisao_id"])
        self.assertEqual(ordem["conta_id"], conta["id"])
        self.assertEqual(ordem["agendado_para"], "2026-12-01T15:10:00Z")
        with self.assertRaises(OrdemValidacaoErro):
            criar_ordem_envio(
                self.cfg, sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
                peca_id=ordem["peca_id"], conta_id=outra_rede["id"], clock=lambda: self.now_ts,
            )
        publicador = FakePublicador()
        publicador.adicionar_conta(conta["postiz_id"], conta["provedor"])
        cedo = executar_ordem(self.cfg, ordem["id"], publicador, clock=lambda: self.now_ts)
        self.assertEqual(cedo["motivo"], "aguardando_horario")
        self.assertFalse(publicador.chamadas)
        vencimento = dt.datetime(2026, 12, 1, 15, 10, tzinfo=dt.timezone.utc).timestamp()
        executada = executar_ordem(self.cfg, ordem["id"], publicador, clock=lambda: vencimento)
        self.assertEqual(executada["ordem"]["status"], "aceita", executada["ordem"]["detalhe"])

    def test_acao_padrao_aprova_e_programa_so_o_destino_no_horario_previsto(self):
        lote, url = self._dupla_agenda()
        conta, alternativa = [
            vincular_conta_marca(
                self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
                postiz_id=f"ig-{nome}", nome=f"@{nome}",
            )
            for nome in ("destino-fixture", "alternativa-fixture")
        ]
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        tela = fromstring(self.client.get(url, headers=self.hdrs).data)
        form = tela.get_element_by_id("agenda-programar-calendario")
        self.assertTrue(form.xpath("ancestor::details[@id='agenda-excecoes']"), "À vista ficam os dois passos; juntar é atalho.")
        self.assertEqual(form.xpath("normalize-space(.//button)"), "Aprovar e programar de uma vez")
        self.assertIn("1 dez · 12h00", form.text_content())
        self.assertEqual(form.xpath(".//select[@name='conta_id']/option[@selected and @disabled]/@value"), [""])
        dados = dict(form.form_values(), acao="aprovar_e_programar", conta_id=conta["id"])
        self.assertEqual(dados["agendado_para"], "2026-12-01T15:00:00Z")
        for horario in ("", "2026-12-01T15:10:00Z"):
            invalido = self.client.post(form.action, data={**dados, "agendado_para": horario}, headers=headers)
            self.assertEqual(invalido.status_code, 409)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM aprovacoes_peca").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 0)

        resposta = self.client.post(form.action, data=dados, headers=headers)
        self.assertEqual(resposta.status_code, 303)
        tela_final = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        programadas = tela_final.xpath("//*[contains(@class, 'agenda-dispatch')]")[0]
        self.assertIn("Programado para o dia", programadas.text_content())
        self.assertIn("12:00", programadas.text_content())
        duplicada = self.client.post(form.action, data=dados, headers=headers)
        self.assertIn("peca_ordem_existente", duplicada.location)
        duplicada_em_outra_conta = self.client.post(form.action, data={**dados, "conta_id": alternativa["id"]}, headers=headers)
        self.assertEqual(duplicada_em_outra_conta.status_code, 409)
        excecao_aberta_antes = self.client.post(
            form.action, data={**dados, "acao": "aprovar_e_publicar", "conta_id": alternativa["id"],
                               "modo": "automatico", "agendado_para": ""}, headers=headers,
        )
        self.assertEqual(excecao_aberta_antes.status_code, 409)

        with connect(self.cfg.db_path) as conn:
            ordem, = conn.execute("SELECT * FROM ordens_envio").fetchall()
            aprovada, = conn.execute("SELECT peca_id FROM aprovacoes_peca").fetchall()
        self.assertEqual(ordem["peca_id"], aprovada["peca_id"])
        self.assertEqual(ordem["revisao_id"], lote["revisao_id"])
        self.assertEqual(ordem["conta_id"], conta["id"])
        self.assertEqual(ordem["agendamento_local"], 1)
        publicador = FakePublicador()
        publicador.adicionar_conta(conta["postiz_id"], conta["provedor"])
        cedo = executar_ordem(self.cfg, ordem["id"], publicador, clock=lambda: self.now_ts)
        self.assertEqual(cedo["motivo"], "aguardando_horario")
        self.assertFalse(publicador.chamadas)
        hora = dt.datetime.fromisoformat(dados["agendado_para"]).timestamp()
        self.assertEqual(executar_ordem(self.cfg, ordem["id"], publicador, clock=lambda: hora)["ordem"]["status"], "aceita")

    def test_post_ja_aprovado_programa_no_calendario_sem_aprovar_de_novo(self):
        _, url = self._dupla_agenda()
        vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
            postiz_id="ig-excecao", nome="@excecao-fixture",
        )
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        tela = fromstring(self.client.get(url, headers=self.hdrs).data)
        somente_aprovacao, = tela.xpath("//form[.//button[@value='aprovar']]")
        aprovou = self.client.post(somente_aprovacao.action, data=dict(somente_aprovacao.form_values(), acao="aprovar"), headers=headers)
        with connect(self.cfg.db_path) as conn:
            antes, = conn.execute("SELECT peca_id, quando FROM aprovacoes_peca").fetchall()
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 0)
        tela = fromstring(self.client.get(aprovou.location, headers=self.hdrs).data)
        form = tela.get_element_by_id("agenda-programar-calendario")
        self.assertEqual(form.xpath("normalize-space(.//button)"), "Programar para 1 dez · 12h00")
        resultado = self.client.post(form.action, data=dict(form.form_values(), acao="programar_calendario"), headers=headers)
        self.assertIn("agenda_post_programado", resultado.location)
        with connect(self.cfg.db_path) as conn:
            depois, = conn.execute("SELECT peca_id, quando FROM aprovacoes_peca").fetchall()
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 1)
        self.assertEqual(tuple(antes), tuple(depois))

    def test_tiktok_so_programa_video_apos_confirmar_publicacao_publica_e_opcoes(self):
        self._importar_lote_fixture(
            marca="cafe-aurora", codigo="video-tiktok", semana="2026-12-01", nome="TikTok",
            resumo="", slides=1, agendado="2026-12-01T16:00", direitos="", codigo_peca="VITRINE",
            redes=("TikTok",), formato="video",
        )
        pasta = self.base / "src-video-tiktok"
        caminho = pasta / "manifesto-tecnico.json"
        manifesto = json.loads(caminho.read_text(encoding="utf-8"))
        video = pasta / "video.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=360x640:d=0.2",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True,
        )
        manifesto["pecas"][0]["arquivos"] = [
            {"arquivo": video.name, "sha256": _sha256_bytes(video.read_bytes()), "mime_type": "video/mp4"},
        ]
        caminho.write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        importar_lote(self.cfg, pasta)
        conta = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="tiktok-business",
            postiz_id="fake-tiktok", nome="@tiktok-fixture",
        )
        self._login()
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        tela = fromstring(self.client.get("/agenda?dia=2026-12-01&rede=tiktok", headers=self.hdrs).data)
        form = tela.get_element_by_id("agenda-programar-calendario")
        self.assertEqual(form.xpath(".//legend/text()"), ["Publicação pública no TikTok"])
        dados = dict(form.form_values(), acao="aprovar_e_programar")
        self.assertEqual(self.client.post(form.action, data=dados, headers=headers).status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM aprovacoes_peca").fetchone()[0], 0)
        dados.update(dict.fromkeys(OPCOES_VIDEO_TIKTOK, "nao"))
        dados.update(publico_tiktok="sim", direitos_voz_musica_confirmados="sim", video_made_with_ai="sim")
        resposta = self.client.post(form.action, data=dados, headers=headers)
        self.assertIn("agenda_post_programado", resposta.location)
        with connect(self.cfg.db_path) as conn:
            ordem, = conn.execute("SELECT * FROM ordens_envio").fetchall()
        self.assertEqual(ordem["conta_id"], conta["id"])
        self.assertEqual(ordem["agendado_para"], "2026-12-01T19:00:00Z")
        self.assertIs(json.loads(ordem["opcoes_json"])["video_made_with_ai"], True)

        # O fluxo de vários perfis precisa das mesmas confirmações do vídeo.
        outra = vincular_conta_marca(
            self.cfg, None, marca_slug="cafe-aurora", rede_ou_provedor="tiktok-business",
            postiz_id="fake-tiktok-2", nome="@tiktok-segundo",
        )
        pagina = fromstring(self.client.get("/publicacao?marca=cafe-aurora", headers=self.hdrs).data)
        grupo, = pagina.xpath("//form[@action='/ordens/perfis']")
        self.assertIn("Publicação pública no TikTok", grupo.xpath(".//legend/text()"))
        ref, = grupo.xpath(".//select[@name='peca_ref']/option[not(@disabled)]/@value")
        lote = dict(grupo.form_values(), peca_ref=ref, conta_id=[outra["id"], conta["id"]],
                    agendado_para="2026-12-01T16:00")
        self.assertEqual(self.client.post(grupo.action, data=lote, headers=headers).status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 1)
        lote.update({k: dados[k] for k in (*OPCOES_VIDEO_TIKTOK, "publico_tiktok", "direitos_voz_musica_confirmados")})
        self.assertEqual(self.client.post(grupo.action, data=lote, headers=headers).status_code, 303)
        with connect(self.cfg.db_path) as conn:
            perfis = conn.execute("SELECT conta_id, opcoes_json FROM ordens_envio").fetchall()
        self.assertCountEqual([o["conta_id"] for o in perfis], [conta["id"], outra["id"]])
        self.assertTrue(all(o["opcoes_json"] == ordem["opcoes_json"] for o in perfis))

    def test_salvar_agendamento_mostra_o_novo_dia_sem_duplicar_o_envio(self):
        lote, url_original = self._dupla_agenda()
        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts,
        )
        vincular_conta_marca(
            self.cfg, sessao, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
            postiz_id="fake-salvar-agendamento", nome="@instagram-fixture",
        )
        tela = fromstring(self.client.get(url_original, headers=self.hdrs).data)
        aprovar, = tela.xpath("//*[@id='previa-peca']//form[.//button[@value='aprovar']]")
        dados_aprovacao = dict(aprovar.form_values(), acao="aprovar")
        headers = {**self.hdrs, "Origin": self.cfg.public_url}
        self.assertEqual(self.client.post(aprovar.action, data=dados_aprovacao, headers=headers).status_code, 303)
        item = f"{lote['lote_id']}-{lote['revisao_id']}-D01"
        self.assertTrue(tela.xpath(f"//*[@id='dia-agenda']//a[contains(@href, '{item}')]"))

        tela = fromstring(self.client.get("/publicacao?marca=cafe-aurora", headers=self.hdrs).data)
        form, = tela.xpath("//form[@action='/ordens']")
        self.assertEqual(form.xpath("normalize-space(.//button[@value='salvar_agendamento'])"), "Salvar agendamento")
        self.assertTrue(form.xpath(".//input[@name='agendado_para' and @required]"))
        dados = dict(form.form_values(), acao="salvar_agendamento")
        for horario in ("", "2026-11-27T11:59"):
            with self.subTest(horario=horario):
                erro = self.client.post(form.action, data={**dados, "agendado_para": horario}, headers=headers)
                self.assertEqual(erro.status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 0)

        dados["agendado_para"] = "2026-12-03T22:15"
        resposta = self.client.post(form.action, data=dados, headers=headers)
        self.assertEqual(resposta.status_code, 303)
        confirmacao = fromstring(self.client.get(resposta.location, headers=self.hdrs).data)
        self.assertIn("Agendamento salvo.", confirmacao.xpath("string(//*[@role='status'])"))
        self.assertIn("03/12/2026 22:15", confirmacao.xpath("string(//*[@role='status']//strong)"))
        atalho = confirmacao.xpath("string(//*[@role='status']//a/@href)")
        destino = parse_qs(urlsplit(atalho).query)
        self.assertEqual(destino["dia"], ["2026-12-03"])
        self.assertEqual(destino["item"], [item])
        nova_agenda = fromstring(self.client.get(atalho, headers=self.hdrs).data)
        previa = nova_agenda.get_element_by_id("previa-peca")
        self.assertIn("22:15", previa.text_content())
        self.assertIn("Programada", previa.text_content())
        antiga_agenda = fromstring(self.client.get(url_original, headers=self.hdrs).data)
        self.assertFalse(antiga_agenda.xpath(f"//*[@id='dia-agenda']//a[contains(@href, '{item}')]"))

        repetida = self.client.post(form.action, data=dados, headers=headers)
        self.assertIn("aviso=agendamento_existente", repetida.location)
        with connect(self.cfg.db_path) as conn:
            ordem, = conn.execute("SELECT id, agendado_para, status FROM ordens_envio").fetchall()
        self.assertEqual(destino["destino"], [str(ordem["id"])])
        self.assertEqual(ordem["agendado_para"], "2026-12-04T01:15:00Z")
        self.assertEqual(ordem["status"], "intencao")

    def test_agenda_nao_mostra_aprovacao_para_leitura(self):
        senha = "SenhaLeituraAgenda!2026"
        criar_usuario(self.cfg.db_path, username="leitura", senha=senha, papel="leitura", marcas_slugs=["cafe-aurora"])
        login = self.client.post(
            "/entrar", data={"usuario": "leitura", "senha": senha},
            headers={**self.hdrs, "Origin": self.cfg.public_url},
        )
        self.assertEqual(login.status_code, 303)
        r = self.client.get("/agenda?dia=2026-11-25", headers=self.hdrs)
        self.assertEqual(r.status_code, 200)
        previa = fromstring(r.data).get_element_by_id("previa-peca")
        self.assertFalse(previa.xpath(".//form"))
        self.assertIn("Abrir o post", previa.text_content())

    def _preparar_agenda_v26(self):
        def importar(codigo, formato, horario, redes=("Instagram",)):
            return self._importar_lote_fixture(
                marca="cafe-aurora", codigo=f"agenda-{codigo}", semana="2026-11-30",
                nome="Semana 2", resumo="", slides=2 if formato == "carrossel" else 1,
                agendado=horario, direitos="", codigo_peca=codigo, formato=formato, redes=redes,
            )

        importar("feed-fixado", "carrossel", "2026-12-01T18:30")
        importar("stories", "story", "2026-12-01T18:45")
        dupla = importar("dois-canais", "reels", "2026-12-01T21:00", ("Instagram", "TikTok"))
        importar("sem-hora", "imagem", "2026-12-01")

        _, sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaV2Test!2026", ip="127.0.0.1", clock=lambda: self.now_ts
        )
        conta = vincular_conta_marca(
            self.cfg, sessao, marca_slug="cafe-aurora", rede_ou_provedor="instagram-standalone",
            postiz_id="fake-preview-instagram", nome="@instagram-fixture",
        )
        vincular_conta_marca(
            self.cfg, sessao, marca_slug="cafe-aurora", rede_ou_provedor="tiktok-business",
            postiz_id="fake-preview-tiktok", nome="@tiktok-fixture",
        )
        registrar_decisao(self.cfg, sessao=sessao, lote_id=dupla["lote_id"], revisao_id=dupla["revisao_id"],
                          acao="aprovar_sem_publicar", comentario="")
        with connect(self.cfg.db_path) as conn:
            peca_id = conn.execute("SELECT id FROM lote_pecas WHERE revisao_id = ?", (dupla["revisao_id"],)).fetchone()["id"]
        criar_ordem_envio(self.cfg, sessao, lote_id=dupla["lote_id"], revisao_id=dupla["revisao_id"],
                         peca_id=peca_id, conta_id=conta["id"], agendado_para="2026-12-01T20:00",
                         clock=lambda: self.now_ts)

    def test_agenda_cartoes_previa_por_rede_e_retorno_sem_agendar(self):
        self._preparar_agenda_v26()
        self._login()

        def abrir(url):
            res = self.client.get(url, headers=self.hdrs)
            self.assertEqual(res.status_code, 200)
            return fromstring(res.data)

        doc = abrir("/agenda?dia=2026-12-01")
        self.assertEqual(doc.xpath("string(//main//h1)"), "30 nov – 6 dez")
        self.assertEqual(doc.xpath("//nav[@aria-label='Selecionar dia']//a[@aria-current]//i/../text()"),
                         ["18:30 ", "18:45 ", "20:00 "])
        self.assertEqual(doc.xpath("string(//a[@aria-current='date']/@aria-label)").rsplit(" · ", 1)[-1], "4 posts")
        cards = doc.xpath("//a[@class='agenda-card'][not(ancestor::details)]")
        self.assertEqual({p for card in cards for p in card.xpath(".//span[contains(@class, 'agenda-place')]/text()")},
                         {"Feed", "Stories", "Reels"})
        self.assertTrue(all("Peça teste" not in c.text_content() and "@instagram" not in c.text_content() for c in cards))
        self.assertIn("Post fixo", doc.xpath("string(//*[@id='previa-peca'])"))
        self.assertEqual(doc.xpath("count(//script)"), 0)

        focada = doc.xpath("//*[@id='previa-peca']//div[contains(@class,'agenda-media-large')]//img/@src")
        self.assertEqual(len(focada), 1)
        self.assertTrue(focada[0].endswith("/arquivos/0"))
        galeria = abrir(doc.xpath("string(//a[normalize-space()='Ver todas']/@href)"))
        midias = galeria.xpath("//*[@aria-label='Imagens do post']//img/@src")
        self.assertEqual([src.rsplit("/", 1)[-1] for src in midias], ["0", "1"])
        um_por_vez = abrir(galeria.xpath("string(//a[normalize-space()='Um por vez']/@href)"))
        self.assertEqual(um_por_vez.xpath("count(//*[@id='previa-peca']//img)"), 1)
        slide2 = um_por_vez.xpath("string(//a[@aria-label='Imagem seguinte']/@href)")
        self.assertTrue(abrir(slide2).xpath("string(//*[@id='previa-peca']//img/@src)").endswith("/arquivos/1"))
        story_url = next(c.get("href") for c in cards if "Stories" in c.text_content())
        story = abrir(story_url)
        self.assertTrue(story.xpath("string(//*[@id='previa-peca']//img/@src)").endswith("/stories/arquivos/0"))
        self.assertFalse(story.xpath("//a[normalize-space()='Como fica no perfil']"))

        reel_url = next(c.get("href") for c in cards if "Reels" in c.text_content())
        reel = abrir(reel_url)
        self.assertNotIn("TikTok", reel.xpath("string(//div[@class='agenda-dispatch'])"))
        self.assertIn("Programada", reel.xpath("string(//div[@class='agenda-dispatch'])"))
        self.assertIn("Legenda real de dois-canais", reel.xpath("string(//*[@class='agenda-copy'])"))
        tiktok = abrir(reel.xpath("string(//a[@class='agenda-destination'][contains(., 'TikTok')]/@href)"))
        self.assertIn("Legenda TikTok de dois-canais", tiktok.xpath("string(//*[@class='agenda-copy'])"))
        self.assertIn("@tiktok-fixture", tiktok.xpath("string(//a[@class='agenda-destination' and @aria-current])"))

        lote = tiktok.xpath("string(//*[@class='agenda-copy']//a/@href)")
        self.assertTrue(lote.endswith("#peca-dois-canais"))
        retorno = abrir(lote).xpath("string(//a[contains(., 'Voltar à Agenda')]/@href)")
        self.assertIn("dia=2026-12-01", retorno)
        self.assertIn("Legenda TikTok de dois-canais", abrir(retorno).xpath("string(//*[@class='agenda-copy'])"))
        filtro = abrir("/agenda?dia=2026-12-01&visao=mes&rede=tiktok")
        self.assertFalse(filtro.xpath("//span[contains(@class, 'agenda-place reels')]"))
        self.assertIn("Sem horário", doc.xpath("string(//*[@id='dia-agenda'])"))
        self.assertFalse(doc.xpath("//nav[@aria-label='Selecionar dia']//time[contains(., '00:00')]"))
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 1)

    def test_redes_conectar_optgroup_e_publicacao_prontidao(self):
        self._login()
        r_red = self.client.get("/redes", headers=self.hdrs)
        self.assertEqual(r_red.status_code, 200)
        html_red = r_red.get_data(as_text=True)
        self.assertIn('id="conectar"', html_red)
        self.assertIn("Manual assistida (recomendado)", html_red)
        self.assertIn('class="uri-input"', html_red)
        self.assertNotIn("(s)", html_red)

        r_pub = self.client.get("/publicacao", headers=self.hdrs)
        self.assertEqual(r_pub.status_code, 200)
        html_pub = r_pub.get_data(as_text=True)
        self.assertIn("Para publicar, falta", html_pub)
        self.assertIn("Conectar Instagram →", html_pub)
        self.assertNotIn("(s)", html_pub)

    def test_templates_sem_safe_sem_script_e_sem_handlers_inline(self):
        templates_dir = Path(__file__).resolve().parent.parent / "app" / "templates"
        for tpl in templates_dir.glob("*.html"):
            content = tpl.read_text(encoding="utf-8")
            with self.subTest(template=tpl.name):
                self.assertNotIn("|safe", content)
                self.assertNotIn("| safe", content)
                self.assertNotIn("<script", content.lower())
                self.assertIsNone(re.search(r"\son[a-z]+\s*=", content, re.IGNORECASE))


    def test_design_v3_camada_modular_sem_style_inline_e_reduced_motion(self):
        templates_dir = Path(__file__).resolve().parent.parent / "app" / "templates"
        design_dir = templates_dir / "design"
        esperados = [
            "01-tokens.css",
            "02-tipo-espaco.css",
            "03-cor-forma.css",
            "04-areas.css",
            "05-movimento.css",
            "06-acabamento.css",
        ]
        layout = (templates_dir / "layout.html").read_text(encoding="utf-8")
        for nome in esperados:
            arq = design_dir / nome
            self.assertTrue(arq.is_file(), f"Arquivo ausente: {nome}")
            self.assertIn(f"design/{nome}", layout)
            css = arq.read_text(encoding="utf-8")
            css_sem_coment = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
            self.assertNotIn("transition: all", css_sem_coment.lower())

        mov = (design_dir / "05-movimento.css").read_text(encoding="utf-8")
        self.assertIn("prefers-reduced-motion: reduce", mov)
        self.assertIn(":active", mov)

        for tpl in templates_dir.glob("*.html"):
            content = tpl.read_text(encoding="utf-8")
            with self.subTest(template_no_inline_style=tpl.name):
                self.assertIsNone(re.search(r"\bstyle\s*=", content, re.IGNORECASE))

        # 404 e login com mensagens calmas e orientadas à ação
        r404 = self.client.get("/meta/exclusao-dados/codigo-inexistente", headers=self.hdrs)
        self.assertEqual(r404.status_code, 404)
        self.assertIn("Confira o endereço ou abra a lista de posts", r404.get_data(as_text=True))

if __name__ == "__main__":
    unittest.main()
