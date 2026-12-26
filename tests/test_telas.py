"""O que a pessoa vê: a hora que ela digitou, o ok que ela deu e o ok que caiu."""
from __future__ import annotations

import datetime as dt
import contextlib
import io
import os
import unittest
from unittest.mock import patch

from lxml import html

from app import cli, demonstracao
from app.pendencias import listar_pendencias
from tests import test_correcoes as correcoes
from tests import test_link_revisao as web
from tests import test_promessa_hoje as lab

DIA = "2026-12-12"


class Tela(web.Navegador, correcoes._MudaPessoas):
    """Lê a página como quem olha e aperta os botões que ela mostra."""

    def pagina(self, url: str, quem="bruna"):
        return html.fromstring(self.texto(url, quem))

    @staticmethod
    def ler(no) -> str:
        return " ".join(no.text_content().split())

    def apertar(self, url: str, rotulo: str, quem="bruna", **campos):
        """Envia o formulário do botão com esse nome e segue até a página seguinte."""
        [botao] = [b for b in self.pagina(url, quem).xpath("//form//button") if self.ler(b) == rotulo]
        form = next(botao.iterancestors("form"))
        dados = {c.get("name"): c.get("value") or "" for c in form.xpath(".//input[@name]") if c.get("type") not in ("checkbox", "file")}
        dados |= {c.get("name"): c.text or "" for c in form.xpath(".//textarea[@name]")}
        if botao.get("name"):
            dados[botao.get("name")] = botao.get("value")
        r = self.pedir("POST", form.get("action"), quem, dados | campos)
        self.assertEqual(r.status_code, 303, r.get_data(as_text=True)[-900:])
        return r.headers["Location"]

    def salvar(self, quem="bruna", **campos) -> str:
        """Salva um post pelo Estúdio e devolve o endereço dele."""
        dados = {"marca": "padaria-aurora", "titulo": "Fornada", "redes": "instagram", "legenda_padrao": "Pão quente às 21h"}
        if "codigo_peca" not in campos:
            dados["arquivos"] = (io.BytesIO(lab._png("#884422")), "foto.png")
        r = self.pedir("POST", "/estudio/salvar", quem, dados | campos)
        self.assertEqual(r.status_code, 303)
        self.assertNotIn("erro=", r.headers["Location"])
        return r.headers["Location"].split("?")[0]


class HoraDigitada(Tela):
    def fuso(self, nome: str) -> None:
        self._gravar("UPDATE marcas SET fuso_horario = ? WHERE slug = 'padaria-aurora'", nome)

    def test_21h_no_estudio_e_21h_em_toda_tela_e_na_rede(self):
        for fuso, em_utc in (("America/Sao_Paulo", "2026-12-13T00:00"), ("America/Manaus", "2026-12-13T01:00")):
            with self.subTest(fuso=fuso):
                self.fuso(fuso)
                antes = self.envios()
                codigo = "noite-" + fuso[-6:]
                post = self.salvar(lote_codigo=codigo, agendado_para=f"{DIA}T21:00")
                lote_id = int(post.rsplit("/", 1)[1])
                self.assertIn("12 dez · 21h00", self.ler(self.pagina(post)))
                editar = f"/estudio?marca=padaria-aurora&lote_id={lote_id}&peca=P01"
                [campo] = self.pagina(editar).xpath("//input[@name='agendado_para']")
                self.assertEqual(campo.get("value"), f"{DIA}T21:00")

                item = self.banco("SELECT revisao_atual_id AS r FROM lotes WHERE id = ?", lote_id)[0]["r"]
                agenda = f"/agenda?marca=padaria-aurora&dia={DIA}&item={lote_id}-{item}-P01"
                self.assertIn("21:00", self.ler(self.pagina(agenda).get_element_by_id("previa-peca")))
                conta = {"conta_id": str(self.contas["direta"]["id"])}
                self.apertar(agenda, "Aprovar")
                self.assertEqual(self.banco("SELECT * FROM ordens_envio WHERE lote_id = ?", lote_id), [], "Aprovar não programa.")
                self.apertar(agenda, "Programar para 12 dez · 21h00", **conta)

                saida = dt.datetime.fromisoformat(em_utc + "+00:00").timestamp()
                self.agora = saida - 60
                self.ciclo()
                self.assertEqual(self.envios(), antes, "Não sai antes da hora digitada.")
                self.agora = saida + 5
                self.ciclo()
                self.assertEqual(self.envios(), antes + 1, "Sai na hora digitada.")
                self.agora = dt.datetime(2026, 12, 10, 12, tzinfo=dt.timezone.utc).timestamp()
                self.entradas.clear()

    def test_editar_so_o_texto_nao_muda_a_hora(self):
        post = self.salvar(lote_codigo="noite", agendado_para=f"{DIA}T21:00")
        editar = f"/estudio?marca=padaria-aurora&lote_id={post.rsplit('/', 1)[1]}&peca=P01"
        [campo] = self.pagina(editar).xpath("//input[@name='agendado_para']")
        self.salvar(lote_codigo="noite", codigo_peca="P01", legenda_padrao="Pão morno", agendado_para=campo.get("value"))
        horas = self.banco("SELECT DISTINCT agendado_para FROM lote_pecas")
        self.assertEqual([h["agendado_para"] for h in horas], ["2026-12-13T00:00:00Z"])

    def test_hora_que_nao_existe_volta_com_aviso(self):
        r = self.pedir("POST", "/estudio/salvar", "bruna", {
            "marca": "padaria-aurora", "titulo": "X", "legenda_padrao": "Oi", "agendado_para": "2026-13-40T99:00",
            "arquivos": (io.BytesIO(lab._png("#112233")), "foto.png"),
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn('callout-danger" role="alert"', r.get_data(as_text=True))
        self.assertEqual(self.banco("SELECT * FROM lotes"), [])

    def test_historico_auditoria_e_melhor_horario_no_fuso_da_marca(self):
        self.fuso("America/Manaus")
        lote = self.lote("fornada")
        self.decidir(lote)
        self._gravar("UPDATE decisoes_lote SET quando = '2026-12-10T12:30:00Z'")
        self._gravar("UPDATE auditoria_auth SET quando = '2026-12-10T12:30:00Z'")
        self.assertIn("08h30", self.ler(self.pagina(f"/lotes/{lote['lote_id']}").get_element_by_id("historico")))
        auditoria = self.pagina("/sistema").get_element_by_id("auditoria")
        self.assertIn("09:30", self.ler(auditoria), "O painel tem várias marcas: vale o horário da principal.")
        for url in (f"/lotes/{lote['lote_id']}", "/sistema", "/publicacao"):
            self.assertNotIn("UTC", self.ler(self.pagina(url)), url)

        ordem = self.ordem(lote)
        self._gravar("UPDATE ordens_envio SET status = 'publicada', publicada_em = '2026-12-10T23:00:00Z' WHERE id = ?", ordem["id"])
        self._gravar(
            "INSERT INTO metricas_posts (marca_id, ordem_id, rede_slug, janela_horas, nome_metrica_nativa, valor, coletado_em)"
            " SELECT marca_id, id, rede_slug, 24, 'likes', 9, '' FROM ordens_envio WHERE id = ?", ordem["id"],
        )
        self.assertIn("19:00", self.ler(self.pagina("/estudio?marca=padaria-aurora")))


class OkQueCai(Tela):
    """O roteiro do artigo, lido como a pessoa lê."""

    def setUp(self):
        super().setUp()
        self.agora = dt.datetime(2026, 12, 10, 17, 20, tzinfo=dt.timezone.utc).timestamp()
        self.post = self.salvar(lote_codigo="broa", agendado_para=f"{DIA}T21:00", legenda_padrao="Broa boa racha em cima. Se saiu lisinha, desconfia.")
        self.lote_id = int(self.post.rsplit("/", 1)[1])
        self.agenda = f"/agenda?marca=padaria-aurora&dia={DIA}"

    def no_relogio(self, sql: str) -> None:
        """O registro usa o relógio da máquina; aqui ele vira 14h20 em São Paulo."""
        self._gravar(sql.format(quando="2026-12-10T17:20:00Z"))

    def trocar_palavra(self, **campos):
        self.salvar(
            lote_codigo="broa", codigo_peca="P01", agendado_para=f"{DIA}T21:00",
            **{"legenda_padrao": "Broa boa racha em cima. Se saiu lisa, desconfia."} | campos,
        )

    def test_aprovar_trocar_uma_palavra_e_ver_o_ok_cair(self):
        self.apertar(self.agenda, "Aprovar")
        self.no_relogio("UPDATE aprovacoes_peca SET quando = '{quando}'")
        self.assertIn("Aprovado", self.ler(self.pagina(self.post).xpath("//main//*[@id='estado']")[0]))
        self.assertIn("Bruna aprovou a versão 1", self.ler(self.pagina(self.post).get_element_by_id("historico")))
        self.trocar_palavra()
        for url in (self.post, self.agenda):
            with self.subTest(tela=url):
                pagina = self.pagina(url)
                aviso = pagina.get_element_by_id("ok-caiu")
                self.assertIn("O ok caiu porque o texto mudou.", self.ler(aviso))
                self.assertIn("Quem tinha dado: Bruna, 10 dez, às 14h20", self.ler(aviso))
                self.assertEqual([self.ler(x) for x in aviso.xpath(".//del | .//ins")], ["lisinha,", "lisa,"])
                self.assertIn("Se saiu lisinha, lisa, desconfia.", self.ler(aviso), "Uma linha só, sem buraco.")
        historico = self.ler(self.pagina(self.post).get_element_by_id("historico"))
        self.assertIn("Bruna aprovou a versão 1", historico)
        self.assertIn("Chegou a versão 2", historico)
        versoes = self.ler(self.pagina(self.post).get_element_by_id("versoes"))
        self.assertIn("versão 1 · tinha ok", versoes)
        antiga = self.banco("SELECT id FROM lote_revisoes WHERE numero = 1")[0]["id"]
        self.assertIn("Vale a versão 2", self.ler(self.pagina(f"{self.post}?revisao={antiga}").xpath("//main")[0]))

    def test_ok_dado_no_post_tambem_diz_quem_e_quando(self):
        self.apertar(self.post, "Aprovar", quem="caio")
        self.no_relogio("UPDATE decisoes_lote SET quando = '{quando}'")
        self.trocar_palavra()
        self.assertIn("Quem tinha dado: Caio, 10 dez, às 14h20", self.ler(self.pagina(self.post).get_element_by_id("ok-caiu")))

    def test_diz_o_que_mudou_quando_nao_foi_o_texto(self):
        igual = "Broa boa racha em cima. Se saiu lisinha, desconfia."
        for campos, motivo in (
            ({"agendado_para": f"{DIA}T20:00"}, "o horário mudou"),
            ({"arquivos": (io.BytesIO(lab._png("#112233")), "outra.png")}, "a imagem mudou"),
            ({"redes": ["instagram", "facebook"]}, "as redes mudaram"),
        ):
            with self.subTest(motivo=motivo):
                self.apertar(self.post, "Aprovar")
                self.salvar(**{"lote_codigo": "broa", "codigo_peca": "P01", "legenda_padrao": igual, "agendado_para": f"{DIA}T21:00"} | campos)
                self.assertIn(f"O ok caiu porque {motivo}.", self.ler(self.pagina(self.post).get_element_by_id("ok-caiu")))
                self.salvar(lote_codigo="broa", codigo_peca="P01", legenda_padrao=igual + " " + motivo, agendado_para=f"{DIA}T21:00")
                self.salvar(lote_codigo="broa", codigo_peca="P01", legenda_padrao=igual + "  " + motivo, agendado_para=f"{DIA}T21:00")
                igual += "  " + motivo

    def test_quebra_de_linha_do_navegador_nao_e_mudanca_de_texto(self):
        """Todo navegador envia o campo de texto com \\r\\n. Quem só trocou a hora não mexeu na legenda."""
        base = {"lote_codigo": "broa", "codigo_peca": "P01"}
        self.salvar(**base, legenda_padrao="Uma linha\n\nOutra linha\nMais uma", agendado_para=f"{DIA}T21:00")
        self.apertar(self.post, "Aprovar")
        self.salvar(**base, legenda_padrao="Uma linha\r\n\r\nOutra linha\r\nMais uma", agendado_para=f"{DIA}T20:00")
        aviso = self.pagina(self.post).get_element_by_id("ok-caiu")
        self.assertIn("O ok caiu porque o horário mudou.", self.ler(aviso))
        self.assertEqual(aviso.xpath(".//del | .//ins"), [])

    def test_sem_ok_antes_ninguem_diz_que_caiu(self):
        self.trocar_palavra()
        self.assertFalse(self.pagina(self.post).xpath("//*[@id='ok-caiu']"))
        self.apertar(self.post, "Enviar pedido", comentario="Tira o preço da legenda")
        self.trocar_palavra(legenda_padrao="Broa sem preço")
        self.assertFalse(self.pagina(self.post).xpath("//*[@id='ok-caiu']"), "Depois de um pedido de ajuste, versão nova é resposta.")

    def test_pedido_de_ajuste_aparece_inteiro_nas_duas_telas(self):
        self.apertar(self.agenda, "Enviar pedido", quem="caio", comentario="Tira o preço da legenda")
        for url in (self.post, self.agenda):
            pedido = self.ler(self.pagina(url).get_element_by_id("pedido-ajuste"))
            self.assertIn("Caio pediu ajuste", pedido)
            self.assertIn("Tira o preço da legenda", pedido)

    def test_sem_conta_ligada_ha_um_botao_de_aprovar_e_ele_esta_a_vista(self):
        self._gravar("DELETE FROM contas_sociais")
        for url in (self.post, self.agenda):
            with self.subTest(tela=url):
                aprovar = [b for b in self.pagina(url).xpath("//main//button") if "prov" in self.ler(b)]
                self.assertEqual([self.ler(b) for b in aprovar], ["Aprovar"])
                self.assertFalse(aprovar[0].xpath("ancestor::details"), "Sem abrir nada.")
        self.assertNotIn("Programar", self.ler(self.pagina(self.agenda).xpath("//main")[0]))

    def test_no_post_a_decisao_vem_depois_da_imagem_e_do_texto(self):
        fonte = self.texto(self.post, "bruna")
        ordem = [fonte.index(x) for x in ("/arquivos/0", "Se saiu lisinha", ">Aprovar<", 'id="historico"')]
        self.assertEqual(ordem, sorted(ordem))

    def test_quem_so_ve_nao_recebe_botao_nem_frase_de_quem_decide(self):
        pagina = self.ler(self.pagina(self.post, "dora").xpath("//main")[0])
        self.assertIn("Esperando o ok", pagina)
        self.assertNotIn("Esperando o seu ok", pagina)
        self.assertNotIn("Aprovar", pagina)

    def test_agenda_vazia_aponta_o_proximo(self):
        vazia = self.pagina("/agenda?marca=padaria-aurora&dia=2026-12-10").get_element_by_id("dia-agenda")
        [proximo] = [a for a in vazia.xpath(".//a") if "Próximo para aprovar" in self.ler(a)]
        self.assertIn("12 dez · 21h00", self.ler(proximo))
        self.assertIn(f"dia={DIA}", proximo.get("href"))


class PrimeiraTela(Tela):
    def test_ok_dado_na_agenda_baixa_o_contador_e_ok_que_caiu_aparece_na_lista(self):
        self.salvar(lote_codigo="broa", agendado_para=f"{DIA}T21:00")
        menu = "//nav[@aria-label='Navegação principal']//a[@href='/']"
        self.assertEqual(self.ler(self.pagina("/").xpath(menu)[0]), "Posts 1")
        self.apertar(f"/agenda?marca=padaria-aurora&dia={DIA}", "Aprovar")
        self.assertEqual(self.ler(self.pagina("/").xpath(menu)[0]), "Posts")
        cartao = "//article[contains(@class,'lote-card')]"
        self.assertIn("Aprovado", self.ler(self.pagina("/").xpath(cartao)[0]))
        self.salvar(lote_codigo="broa", codigo_peca="P01", legenda_padrao="Outro texto", agendado_para=f"{DIA}T21:00")
        texto = self.ler(self.pagina("/").xpath(cartao)[0])
        for palavra in ("O ok caiu", "Fornada", "12 dez · 21h00"):
            self.assertIn(palavra, texto)

    def test_miniatura_de_cada_imagem_no_estudio(self):
        self.salvar(lote_codigo="broa")
        banco = self.pagina("/estudio?marca=padaria-aurora").get_element_by_id("banco-de-midia")
        [imagem] = banco.xpath(".//img/@src")
        self.assertEqual(self.pedir("GET", imagem, "bruna").status_code, 200)

    def test_link_para_comentar_mostra_todas_as_imagens_do_carrossel(self):
        self.salvar(lote_codigo="broa", ativos_ids=[], arquivos=[(io.BytesIO(lab._png(c)), f"{c[1:]}.png") for c in ("#111111", "#222222", "#333333")])
        [lote] = self.banco("SELECT id FROM lotes")
        destino = self.apertar(f"/lotes/{lote['id']}", "Gerar link", destinatario_nome="Ana", ttl_horas="48")
        [link] = self.pagina(destino).xpath("//input[@readonly]/@value")
        imagens = self.pagina(link.split("3147", 1)[1], "").xpath("//article//img/@src")
        self.assertEqual([self.pedir("GET", i).status_code for i in imagens], [200, 200, 200])

    def test_palavras_da_casa_nao_aparecem(self):
        self._gravar("UPDATE usuarios SET administrador = 1 WHERE username = 'bruna'")
        marca = demonstracao.criar(self.cfg, clock=self.relogio)["marca"]["slug"]
        posts = [f"/lotes/{x['id']}" for x in self.banco("SELECT id FROM lotes")]
        [anuncio] = self.banco("SELECT id FROM anuncios_campanhas")
        self.apertar(posts[0], "Gerar link", destinatario_nome="Ana", ttl_horas="48")
        [link] = [i.get("value") for i in self.pagina(f"{posts[0]}?link_revisao={self.banco('SELECT jti FROM aprovacao_links_externos')[0]['jti']}").xpath("//input[@readonly]")]
        proibidas = ("lote", "peça", "fingerprint", "sha-256", "manifesto", "alçada", "evergreen", "paused", "vitalício", "conciliação", "falha fechada", "utc")
        for url in (
            "/", *posts, "/agenda", f"/agenda?dia={DIA}", f"/estudio?marca={marca}", "/publicacao", f"/anuncios?marca={marca}", f"/anuncios/{anuncio['id']}",
            "/anuncios/google", "/anuncios/tiktok", "/anuncios/verba", "/agentes", "/redes", "/sistema", "/relatorios", "/trafego", link.split("3147", 1)[1],
        ):
            texto = self.ler(self.pagina(url).xpath("//body")[0]).lower()
            self.assertEqual([p for p in proibidas if p in texto], [], url)


class SenhaTrocadaPorComando(Tela):
    def trocar(self, quem="caio"):
        with patch.dict(os.environ, self.ambiente, clear=True), patch("sys.stdin", io.StringIO("Senha-Nova-2026!\n")), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["alterar-senha", "--usuario", quem, "--password-stdin"]), 0)
        self.entradas.clear()
        self._gravar("UPDATE alertas SET criado_em = '2026-12-10T17:20:00Z'")

    def avisos(self, quem="bruna") -> list[str]:
        return [self.ler(x) for x in self.pagina("/", quem).xpath("//section[@id='precisa-de-voce']//li")]

    def setUp(self):
        super().setUp()
        self._gravar("UPDATE usuarios SET administrador = (username = 'bruna')")

    def test_administrador_ve_responde_e_o_aviso_some(self):
        self.trocar()
        [aviso] = self.avisos()
        self.assertIn("A senha de Caio foi trocada por comando, 10 dez, às 14h20. Foi você?", aviso)
        self.apertar("/", "Fui eu")
        self.assertEqual(self.avisos(), [])
        self.assertEqual(self.banco("SELECT username FROM auditoria_auth WHERE evento = 'aviso_de_senha_respondido'"), [{"username": "bruna"}])
        self.trocar()
        self.assertEqual(len(self.avisos()), 1, "Outra troca, outro aviso.")

    def test_so_o_administrador_ve_e_responde(self):
        self.trocar("dora")
        self.assertEqual(self.avisos("caio"), [])
        aviso = self.banco("SELECT id FROM alertas")[0]["id"]
        r = self.pedir("POST", "/sistema/avisos/responder", "caio", {"aviso": aviso})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(len(self.avisos()), 1)

    def test_troca_pela_tela_nao_avisa(self):
        r = self.pedir("POST", "/minha-senha", "caio", {"senha_atual": lab.SENHA, "nova_senha": "Outra-Senha-2026!"})
        self.assertLess(r.status_code, 400)
        self.assertEqual(self.banco("SELECT * FROM alertas"), [])
        self.assertEqual(listar_pendencias(self.cfg, self.bruna, clock=self.relogio), [])


class CadaPostTemOSeuOk(Tela):
    def test_post_novo_no_mesmo_dia_nao_derruba_o_ok_do_primeiro(self):
        primeiro = self.salvar(titulo="Fornada")
        self.apertar(primeiro, "Aprovar")
        segundo = self.salvar(titulo="Broa", legenda_padrao="Broa quente às 6h")
        self.assertNotEqual(primeiro, segundo)
        self.assertNotIn("O ok caiu", self.ler(self.pagina(primeiro)), "O post novo derrubou o ok do primeiro.")
        self.assertIn("Aprovar", {self.ler(b) for b in self.pagina(segundo).xpath("//form//button")})

    def test_quem_pede_para_juntar_continua_podendo(self):
        um = self.salvar(titulo="Fornada", lote_codigo="semana-3", lote_nome="Semana 3")
        outro = self.salvar(titulo="Broa", lote_codigo="semana-3", lote_nome="Semana 3")
        self.assertEqual(um, outro)


if __name__ == "__main__":
    unittest.main()
