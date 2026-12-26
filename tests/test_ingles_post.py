"""A tela do post em inglês, de ponta a ponta: abrir, ler, aprovar, ver o ok cair. E o que o idioma não pode mudar."""
from __future__ import annotations

import re
import unittest

from app import idioma
from tests import test_link_revisao as web
from tests.apoio_idioma import em_portugues
from tests.test_telas import DIA, Tela

DA_PESSOA = ("Padaria Aurora", "Pão quente às 21h", "Pão morno às 21h", "Pão", "às 21h", "Fornada", "Troque a foto, por favor", "Bruna", "bruna")


class PostEmIngles(Tela):
    def setUp(self):
        super().setUp()
        self.post = self.salvar(lote_codigo="broa", agendado_para=f"{DIA}T21:00")

    def idioma_de(self, quem="bruna", valor="en"):
        self._gravar("UPDATE usuarios SET idioma = ? WHERE username = ?", valor, quem)

    def ingles(self, url: str, *textos: str) -> str:
        bruto = self.texto(url, "bruna")
        self.assertEqual(em_portugues(bruto, DA_PESSOA), [], url)
        lido = self.ler(self.pagina(url))
        for texto in textos:
            self.assertIn(texto, lido)
        return lido

    def test_aprova_troca_uma_palavra_e_ve_o_ok_cair(self):
        self.idioma_de()
        self.ingles(self.post, "Waiting for your approval", "Approving publishes nothing.", "12 Dec · 21:00", "Will be published without the AI label.")
        depois = self.apertar(self.post, "Approve")
        self.ingles(depois, "Approved. Nothing was published. If someone changes the post, it needs approval again.", "It's approved.")
        self.salvar(lote_codigo="broa", codigo_peca="P01", agendado_para=f"{DIA}T21:00", legenda_padrao="Pão morno às 21h")
        self.ingles(self.post, "Approval reset because the text changed.", "Version 2 came in. The approval of version 1 was reset.", "Pão morno às 21h")
        self.apertar(self.post, "Send request", comentario="Troque a foto, por favor")
        self.ingles(self.post, "requested changes", "Changes requested", "Troque a foto, por favor")
        self.ingles("/", "Posts", "Failed")

    def test_trocar_idioma_nao_derruba_ok_nem_muda_o_que_foi_aprovado(self):
        tabelas = ("lotes", "lote_revisoes", "lote_pecas", "decisoes_lote", "aprovacoes_peca", "ordens_envio")
        foto = lambda: {t: self.banco(f"SELECT * FROM {t}") for t in tabelas}  # noqa: E731
        self.apertar(self.post, "Aprovar")
        antes = foto()
        for valor in ("en", "pt", "en"):
            self.idioma_de(valor=valor)
            self.texto(self.post, "bruna")
        self.assertEqual(foto(), antes)
        self.assertIn("It's approved.", self.ler(self.pagina(self.post)))

    def test_aprovar_em_ingles_grava_o_mesmo_que_em_portugues(self):
        outro = self.salvar(lote_codigo="rosca", agendado_para=f"{DIA}T21:00")
        self.apertar(self.post, "Aprovar")
        self.idioma_de()
        self.apertar(outro, "Approve")
        campos = "acao, comentario, papel" if self.banco("SELECT 1 FROM pragma_table_info('decisoes_lote') WHERE name = 'papel'") else "acao, comentario"
        linhas = self.banco(f"SELECT {campos} FROM decisoes_lote ORDER BY id")
        self.assertEqual(len(linhas), 2)
        self.assertEqual(linhas[0], linhas[1])
        impressoes = self.banco("SELECT arquivos_json, legendas_json, titulo FROM lote_pecas ORDER BY id")
        self.assertEqual(impressoes[0], impressoes[1])

    def test_conteudo_igual_a_uma_frase_do_painel_fica_como_a_pessoa_escreveu(self):
        self.idioma_de()
        post = self.salvar(lote_codigo="igual", titulo="Aprovado", legenda_padrao="Tudo em dia")
        pagina = self.pagina(post)
        self.assertEqual(self.ler(pagina.xpath("//h1")[0]), "Aprovado")
        self.assertIn("Tudo em dia", self.ler(pagina))
        self.assertIn("Aprovado", self.ler(self.pagina("/")))


class TrocaDeIdioma(Tela):
    def lingua(self, quem="bruna"):
        r = self.pedir("GET", "/", quem)
        return r.get_data(as_text=True).split('<html lang="')[1].split('"')[0]

    def test_botao_do_menu_troca_nos_dois_sentidos_so_para_quem_apertou(self):
        self.assertEqual((self.lingua("bruna"), self.lingua("dora")), ("pt-BR", "pt-BR"))
        self.assertEqual(self.apertar("/", "English"), "/")
        self.assertEqual((self.lingua("bruna"), self.lingua("dora")), ("en", "pt-BR"))
        self.assertIn("Posts", self.ler(self.pagina("/")))
        self.apertar("/", "Português")
        self.assertEqual(self.lingua("bruna"), "pt-BR")
        self.assertNotIn("<script", self.texto("/", "bruna"))

    def test_volta_para_a_mesma_tela_sem_carregar_endereco_de_fora(self):
        post = self.salvar(lote_codigo="broa", agendado_para=f"{DIA}T21:00")
        self.assertEqual(self.apertar(f"{post}?item=1-1-P01&link=https://golpe.example/x", "English"), f"{post}?item=1-1-P01")

    def test_quem_le_o_link_de_fora_segue_o_proprio_navegador_e_pode_trocar(self):
        post = self.salvar(lote_codigo="broa", agendado_para=f"{DIA}T21:00")
        [campo] = self.pagina(post).xpath("//input[@name='destinatario_nome']")
        [botao] = next(campo.iterancestors("form")).xpath(".//button")
        depois = self.texto(self.apertar(post, self.ler(botao), destinatario_nome="Dona Rosa"), "bruna")
        link = re.search(r"/revisao/[a-f0-9]{24}\.[a-f0-9]{64}", depois)[0]
        fora = self.app.test_client(use_cookies=False)
        ingles = fora.get(link, base_url=web.ORIGEM, headers={"Accept-Language": "en"}).get_data(as_text=True)
        self.assertIn('<html lang="en">', ingles)
        self.assertEqual(em_portugues(ingles, DA_PESSOA), [])
        self.assertIn('<html lang="pt-BR">', self.texto(link))
        r = self.pedir("POST", "/idioma", dados={"idioma": "en", "proximo": link})
        self.assertEqual((r.status_code, r.headers["Location"]), (303, link))
        self.assertIn("_idioma=en", r.headers["Set-Cookie"])


class Mecanismo(unittest.TestCase):
    def test_navegador(self):
        for pedido, esperado in (
            ("en-US,en;q=0.9", "en"), ("pt-BR,pt;q=0.9,en;q=0.8", "pt"), ("fr,en;q=0.4,pt;q=0.6", "pt"), ("fr-FR", None), ("", None),
            (None, None), ("en;q=0, pt;q=0.1", "pt"), ("en;q=abc", None), ("*", None),
        ):
            self.assertEqual(idioma.do_navegador(pedido), esperado, pedido)

    def test_variavel_nunca_vira_marcacao(self):
        golpe = '<img src=x onerror=1>{quem}'
        for lingua in idioma.IDIOMAS:
            with idioma.em(lingua):
                saida = idioma.tr_html(
                    'Esta é a versão {numero}, que {resumo}. <a href="/lotes/{id}">Vale a versão {numero2}</a>.',
                    numero=golpe, resumo=golpe, id='1"><script>', numero2=2,
                )
                self.assertNotIn("<img", saida)
                self.assertNotIn("<script", saida)
                self.assertEqual(saida.count("<a "), 1)
                self.assertNotIsInstance(idioma.tr("Baixar {nome}", nome=golpe), idioma.Markup)

    def test_mensagem_pronta(self):
        with idioma.em("en"):
            self.assertEqual(idioma.traduzir("Usuário já existe: Aprovado"), "User already exists: Aprovado")
            self.assertEqual(idioma.traduzir("o texto, a imagem e o horário mudaram"), "the text, the image and the time changed")
            self.assertEqual(idioma.traduzir("Frase que ninguém cadastrou"), "Frase que ninguém cadastrou")
        self.assertEqual(idioma.traduzir("Usuário já existe: x"), "Usuário já existe: x")


if __name__ == "__main__":
    unittest.main()
