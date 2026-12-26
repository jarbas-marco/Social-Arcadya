"""O link de revisão comenta e pede ajuste. Não aprova, só aprovador cria, e cai com quem criou."""
from __future__ import annotations

import datetime as dt
import re
import unittest

from app.lotes import AcessoNegadoLoteErro
from app.revisao_externa import criar_link_revisao_externa, revogar_link_revisao_externa
from app.web import create_app
from tests import test_promessa_hoje as lab

ORIGEM = "http://127.0.0.1:3147"


class Navegador(lab.LaboratorioPosts):
    """O laboratório de posts com o painel ligado."""

    def setUp(self):
        super().setUp()
        self.app = create_app(self.cfg, clock=self.relogio, publicador=self.pub)
        self.entradas: dict[str, tuple[str, str]] = {}

    def pedir(self, metodo: str, url: str, quem: str = "", dados: dict | None = None, origem: str = ORIGEM):
        cabecalhos = {"Origin": origem} if metodo == "POST" else {}
        if quem:
            if quem not in self.entradas:
                token, sessao = lab.autenticar_usuario(
                    self.cfg, username=quem, senha=lab.SENHA, ip="127.0.0.1", clock=self.relogio
                )
                self.entradas[quem] = (token, sessao.csrf_token)
            token, csrf = self.entradas[quem]
            cabecalhos["Cookie"] = f"{self.cfg.cookie_name}={token}"
            if metodo == "POST":
                dados = {"csrf_token": csrf, **(dados or {})}
        return self.app.test_client(use_cookies=False).open(
            url, method=metodo, base_url=ORIGEM, headers=cabecalhos, data=dados
        )

    def texto(self, url: str, quem: str = "") -> str:
        resposta = self.pedir("GET", url, quem)
        self.assertEqual(resposta.status_code, 200, url)
        return resposta.get_data(as_text=True)


class LinkDeRevisao(Navegador):
    def setUp(self):
        super().setUp()
        self.post = self.lote("fornada")
        self.rota_lote = f"/lotes/{self.post['lote_id']}"

    def criar(self, quem="bruna"):
        return self.pedir("POST", f"{self.rota_lote}/links-revisao", quem, {"destinatario_nome": "Cliente"})

    def link(self, quem="bruna") -> str:
        retorno = self.criar(quem)
        self.assertEqual(retorno.status_code, 303)
        return re.search(r"/revisao/[a-f0-9]{24}\.[a-f0-9]{64}", self.texto(retorno.headers["Location"], quem)).group(0)

    def dizer(self, link: str, acao: str, texto="O pão está cortado na foto", **extra):
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', self.texto(link)).group(1)
        return self.pedir("POST", f"{link}/decidir", dados={"csrf_token": csrf, "acao": acao, "texto": texto, **extra})

    def situacao(self) -> str:
        return self.banco("SELECT status FROM lote_revisoes WHERE id = ?", self.post["revisao_id"])[0]["status"]

    # --- quem cria e o que o link faz

    def test_a2_editor_nao_aprova_nem_cria_link(self):
        self.assertEqual(
            self.pedir("POST", f"{self.rota_lote}/decisao", "dora",
                       {"revisao_id": self.post["revisao_id"], "acao": "aprovar_e_publicar"}).status_code, 403)
        self.assertEqual(self.criar("dora").status_code, 403)
        self.assertNotIn("links-revisao", self.texto(self.rota_lote, "dora"))
        self.assertEqual(self.banco("SELECT * FROM aprovacao_links_externos"), [])
        self.assertEqual(self.situacao(), "aguardando_decisao")

    def test_a2_link_de_aprovador_tambem_nao_aprova(self):
        link = self.link()
        for acao in ("aprovar_lote", "aprovar_peca"):
            with self.subTest(acao=acao):
                resposta = self.dizer(link, acao, codigo_peca="P01")
                self.assertEqual(resposta.status_code, 400)
                self.assertIn("não aprova", resposta.get_data(as_text=True))
        self.assertEqual(self.situacao(), "aguardando_decisao")
        self.assertEqual(self.banco("SELECT * FROM aprovacoes_peca"), [])
        self.assertEqual(self.banco("SELECT * FROM decisoes_lote"), [])
        self.assertNotRegex(self.texto(link), r'value="aprovar_')

    def test_a2_e_d_link_nao_desfaz_o_veto_do_aprovador(self):
        """Post agendado, aprovador retira o ok, alguém tenta devolver o ok pelo link."""
        self.decidir(self.post)
        ordem = self.ordem(self.post, quando=self.hora(1))
        self.decidir(self.post, "pedir_ajuste")
        self.dizer(self.link(), "aprovar_lote")
        self.assertEqual(self.situacao(), "ajuste_solicitado")
        self.agora += lab.HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))

    def test_comentario_chega_ao_painel_e_nao_mexe_no_ok(self):
        self.decidir(self.post)
        self.assertEqual(self.dizer(self.link(), "comentario", "Adorei <b>a foto</b>", codigo_peca="P01").status_code, 303)
        self.assertEqual(self.situacao(), "aprovado_para_publicar")
        painel = self.texto(self.rota_lote, "dora")
        self.assertIn("Adorei &lt;b&gt;a foto&lt;/b&gt;", painel)
        self.assertIn("Cliente", painel)

    def test_pedido_de_ajuste_segura_o_post_aprovado(self):
        self.decidir(self.post)
        ordem = self.ordem(self.post, quando=self.hora(1))
        self.assertEqual(self.dizer(self.link(), "pedir_ajuste", codigo_peca="P01").status_code, 303)
        self.assertEqual(self.situacao(), "ajuste_solicitado")
        self.agora += lab.HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))
        self.assertEqual(self.banco("SELECT username FROM decisoes_lote ORDER BY id DESC")[0]["username"], "Cliente (pelo link)")

    def test_erro_volta_com_o_texto_digitado(self):
        resposta = self.dizer(self.link(), "comentario", "Corta aqui", codigo_peca="P01", timestamp_str="xx")
        self.assertEqual(resposta.status_code, 400)
        self.assertIn("Corta aqui</textarea>", resposta.get_data(as_text=True))

    # --- quando o link deixa de valer

    def _cai(self, mudar):
        link = self.link()
        self.assertEqual(self.pedir("GET", link).status_code, 200)
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', self.texto(link)).group(1)
        mudar(link)
        self.assertEqual(self.pedir("GET", link).status_code, 403)
        self.assertEqual(self.pedir("GET", f"{link}/midia/P01/0").status_code, 404)
        tentativa = {"csrf_token": csrf, "acao": "pedir_ajuste", "texto": "Segura"}
        self.assertEqual(self.pedir("POST", f"{link}/decidir", dados=tentativa).status_code, 403)
        self.assertEqual(self.situacao(), "aguardando_decisao")

    def _executar(self, sql: str, *valores):
        with lab.connect(self.cfg.db_path) as conn:
            conn.execute(sql, valores)

    def test_d_link_cai_com_quem_criou(self):
        mudancas = {
            "desativada": "UPDATE usuarios SET ativo = 0 WHERE username = 'bruna'",
            "virou editora": "UPDATE usuarios SET papel = 'editor' WHERE username = 'bruna'",
            "saiu da marca": "DELETE FROM usuario_marcas WHERE usuario_id = (SELECT id FROM usuarios WHERE username = 'bruna')",
        }
        for motivo, sql in mudancas.items():
            with self.subTest(motivo=motivo):
                self._cai(lambda _link: self._executar(sql))
                self._executar("UPDATE usuarios SET ativo = 1, papel = 'aprovador' WHERE username = 'bruna'")

    def test_d_link_cai_com_a_marca_desativada(self):
        self._cai(lambda _link: self._executar("UPDATE marcas SET ativa = 0 WHERE slug = 'padaria-aurora'"))

    def test_d_link_cai_quando_o_aprovador_encerra(self):
        def encerrar(link):
            jti = link.split("/")[-1].split(".")[0]
            with self.assertRaises(AcessoNegadoLoteErro):
                revogar_link_revisao_externa(self.cfg, self.dora, lote_id=self.post["lote_id"], jti=jti)
            rota = f"{self.rota_lote}/links-revisao/{jti}/revogar"
            self.assertEqual(self.pedir("POST", rota, "dora").status_code, 403)
            self.assertEqual(self.pedir("POST", rota, "caio").status_code, 303)
        self._cai(encerrar)

    def test_link_de_versao_antiga_so_mostra(self):
        link = self.link()
        self.lote("fornada", legenda="Mudou")
        tela = self.texto(link)
        self.assertIn("Esta versão foi trocada por outra", tela)
        self.assertNotIn("<form", tela)

    # --- navegador e endereço

    def test_d_pagina_deixa_o_navegador_mandar_a_origem(self):
        """Com no-referrer o Chrome manda `Origin: null` no envio, e o servidor recusa."""
        link = self.link()
        self.assertEqual(self.pedir("GET", link).headers["Referrer-Policy"], "same-origin")
        for origem in ("null", "https://outro.example"):
            self.assertEqual(self.pedir("POST", f"{link}/decidir", origem=origem).status_code, 403)

    def test_d_o_link_inteiro_nao_viaja_no_endereco(self):
        destino = self.criar().headers["Location"]
        self.assertNotIn("revisao%2F", destino)
        self.assertNotRegex(destino, r"[a-f0-9]{64}")
        self.assertNotRegex(self.texto(destino, "dora"), r"/revisao/[a-f0-9]{24}", "Só aprovador vê o link.")

    def test_d_a_tela_nao_apresenta_link_vindo_do_endereco(self):
        falso = "https://golpe.example/x"
        for parametro in ("link", "link_revisao"):
            self.assertNotIn("golpe.example", self.texto(f"{self.rota_lote}?{parametro}={falso}", "bruna"))
        self.assertNotIn("golpe.example", self.texto(f"{self.link()}?erro={falso}"))

    def test_link_vence(self):
        link = criar_link_revisao_externa(
            self.cfg, self.bruna, lote_id=self.post["lote_id"], destinatario_nome="Cliente", ttl_horas=1, clock=self.relogio
        )
        self.agora = dt.datetime.fromtimestamp(link["expira_em"], dt.timezone.utc).timestamp()
        self.assertEqual(self.pedir("GET", f"/revisao/{link['token']}").status_code, 403)


if __name__ == "__main__":
    unittest.main()
