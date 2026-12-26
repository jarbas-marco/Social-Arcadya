"""“Precisa de você”: o que parou aparece na primeira tela, e nenhum botão daqui publica, cria ou liga de novo."""
from __future__ import annotations

import json
import unittest

from lxml import html

from app import anuncios_meta as am
from app import trafego
from app.autorizacao import recolher_oks_de_anuncio
from app.ordens import (
    OrdemConflitoErro,
    OrdemValidacaoErro,
    cancelar_ordem,
    decidir_ordem_atrasada,
    executar_ordem,
    reconciliar_ordem,
    registrar_recibo_manual,
)
from app.pendencias import listar_pendencias
from app.meta_instagram import MetaInstagramClient
from app.publicador import LimiteRedeErro, PostizPublicador, PublicadorErro, PublicadorTimeoutErro
from app.web import create_app
from tests import test_correcoes as correcoes
from tests import test_link_revisao as web
from tests import test_promessa_hoje as lab

HORA = lab.HORA
LINK_DO_POST = "https://www.instagram.com/p/Csaiu1/"


class PostsQueParam(web.Navegador, correcoes._MudaPessoas):
    def bloco(self, quem="bruna", url="/"):
        achado = html.fromstring(self.texto(url, quem)).xpath("//section[@id='precisa-de-voce']")
        return " ".join(achado[0].text_content().split()) if achado else ""

    def aprovado(self, codigo="fornada", **opcoes) -> dict:
        lote = self.lote(codigo, **opcoes)
        self.decidir(lote)
        return lote

    def parado(self, momento: str, codigo="fornada", conta="via postiz") -> dict:
        """Pelo Postiz, porque pela conta direta o contêiner tira a dúvida: ver test_conteiner.py."""
        ordem = self.ordem(self.aprovado(codigo), conta=conta)
        self.ciclo_que_cai(momento)
        self.agora += HORA
        return ordem

    def test_nada_parado_nao_mostra_o_bloco(self):
        """Ordem futura não está presa: espera a hora na nossa fila."""
        ordem = self.ordem(self.aprovado(), conta="via postiz", quando=self.hora(48))
        for _ in range(3):
            self.agora += 10 * HORA
            self.ciclo()
            self.assertEqual((self.status(ordem), self.envios(), self.bloco()), ("intencao", 0, ""))

    def test_envio_em_andamento_ainda_nao_e_problema(self):
        self.ordem(self.aprovado())
        self.ciclo_que_cai("antes")
        self.agora += 5 * 60
        self.assertEqual(self.bloco(), "")

    def test_envio_parado_aparece_antes_do_trabalhador_voltar_e_o_botao_so_consulta(self):
        for momento, aviso in (("antes", "envio_nao_achado"), ("depois", "envio_recebido")):
            with self.subTest(momento=momento):
                enviados = self.envios()
                ordem = self.parado(momento, momento)
                enviados += momento == "depois"
                self.assertIn("O envio parou no meio", self.bloco())
                self.assertIn("Conferir na rede", self.bloco())
                r = self.pedir("POST", f"/ordens/{ordem['id']}/reconciliar", "bruna", {"proximo": "/"})
                self.assertEqual((r.status_code, r.headers["Location"]), (303, f"/?aviso={aviso}"))
                for _ in range(3):
                    self.agora += HORA
                    self.ciclo()
                self.assertEqual(self.envios(), enviados, "Conferir nunca reenvia.")

    def test_leitor_e_editor_veem_sem_botao(self):
        self.parado("antes")
        self.assertIn("Avise quem aprova", self.bloco("dora"))
        self.assertNotIn("Conferir na rede", self.bloco("dora"))

    def test_outra_marca_nao_aparece(self):
        self.parado("antes")
        self.assertEqual(self.bloco(url="/marcas/livraria-farol"), "")
        self.assertNotEqual(self.bloco(url="/marcas/padaria-aurora"), "")

    def test_mesma_legenda_publicada_antes_nao_e_confundida_com_este_envio(self):
        pedidos = []
        consultar = self.pub.consultar_post
        self.pub.consultar_post = lambda *a, **k: pedidos.append(k) or consultar(*a, **k)
        tentativa = self.agora
        ordem = self.parado("antes")
        reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
        inicio = lab.dt.datetime.fromisoformat(pedidos[0]["inicio"].replace("Z", "+00:00")).timestamp()
        self.assertEqual(inicio, tentativa - 300)

    def test_a_pessoa_diz_que_saiu_ou_encerra_e_nada_volta_para_a_fila(self):
        saiu, nao_saiu = self.parado("antes", "a"), self.parado("antes", "b")
        self.ciclo()
        with self.assertRaises(OrdemConflitoErro):
            decidir_ordem_atrasada(
                self.cfg, self.bruna, ordem_id=nao_saiu["id"], decisao="publicar_agora", clock=self.relogio
            )
        registrar_recibo_manual(self.cfg, self.bruna, ordem_id=saiu["id"], rede_url=LINK_DO_POST, clock=self.relogio)
        cancelar_ordem(self.cfg, self.bruna, ordem_id=nao_saiu["id"], publicador=self.pub, clock=self.relogio)
        self.agora += HORA
        self.ciclo()
        self.assertEqual([self.status(saiu), self.status(nao_saiu)], ["publicada", "cancelada"])
        self.assertEqual((self.envios(), self.bloco()), (0, ""))

    def test_resposta_atrasada_nao_devolve_a_fila_o_que_a_pessoa_ja_resolveu(self):
        """O envio demorou, a pessoa colou o link e só então a rede respondeu 'tente mais tarde'."""
        ordem = self.ordem(self.aprovado(), conta="via postiz")

        def demorou(**_dados):
            self.agora += HORA
            reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
            registrar_recibo_manual(self.cfg, self.bruna, ordem_id=ordem["id"], rede_url=LINK_DO_POST, clock=self.relogio)
            raise LimiteRedeErro("Tente mais tarde")

        criar, self.pub.criar_post = self.pub.criar_post, demorou
        self.assertEqual(executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)["acao"], "ignorada")
        self.pub.criar_post = criar
        self.agora += HORA
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("publicada", 0))

    def test_quem_autorizou_perdeu_o_acesso_avisa_antes_da_hora_e_outro_da_novo_ok(self):
        ordem = self.ordem(self.aprovado(), quando=self.hora(24), quem=self.bruna)
        self.desativar(self.bruna)
        self.ciclo()
        self.assertIn("Bruna deu o ok, mas perdeu o acesso", self.bloco("caio"))
        self._gravar("UPDATE usuarios SET ativo = 1 WHERE username = 'bruna'")
        self.agora += 25 * HORA
        self.ciclo()
        self.assertEqual(self.envios(), 0, "Voltar a ter acesso não devolve o ok.")
        r = self.pedir("POST", f"/ordens/{ordem['id']}/atrasada", "caio", {
            "decisao": "reagendar", "novo_agendamento": self.hora(1), "proximo": "/publicacao",
        })
        self.assertEqual(r.status_code, 303)
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual((self.envios(), self.bloco("caio")), (1, ""))

    def test_acesso_perdido_durante_o_upload_tambem_segura(self):
        ordem = self.ordem(self.aprovado(), conta="via postiz")
        enviar = self.pub.enviar_midia
        self.pub.enviar_midia = lambda *a, **k: self.desativar(self.bruna) or enviar(*a, **k)
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("atrasado_decisao", 0))

    def test_post_barrado_na_hora_aparece_e_so_sai_com_nova_decisao(self):
        """Conta desligada no meio do caminho: antes, o post simplesmente não saía e ninguém ficava sabendo."""
        ordem = self.ordem(self.aprovado(), conta="via postiz", quando=self.hora(1))
        lab.marcar_conta_desconectada(self.cfg.db_path, self.contas["via postiz"]["id"])
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))
        self.assertIn("A conta está desconectada", self.bloco())
        self._conta("pz-aurora", "instagram-standalone", "@aurora.cafe")
        for _ in range(3):
            self.agora += HORA
            self.ciclo()
        self.assertEqual(self.envios(), 0, "Religar a conta não publica sozinho.")
        decidir_ordem_atrasada(self.cfg, self.bruna, ordem_id=ordem["id"], decisao="publicar_agora", clock=self.relogio)
        self.ciclo()
        self.ciclo()
        self.assertEqual((self.envios(), self.bloco()), (1, ""))

    def test_ok_retirado_nao_vira_pendencia_nem_pode_ser_furado(self):
        lote = self.aprovado()
        ordem = self.ordem(lote, quando=self.hora(1))
        self.decidir(lote, "pedir_ajuste")
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.bloco()), ("bloqueada", ""))
        for decisao in ("publicar_agora", "reagendar"):
            with self.assertRaises(OrdemConflitoErro):
                decidir_ordem_atrasada(
                    self.cfg, self.bruna, ordem_id=ordem["id"], decisao=decisao, novo_agendamento=self.hora(1), clock=self.relogio
                )

    def test_rede_que_recebe_e_nao_confirma(self):
        self.ordem(self.aprovado(), conta="via postiz")
        self.ciclo()
        self.assertEqual(self.bloco(), "")
        self.agora += 3 * HORA
        self.ciclo()
        self.assertIn("não confirmou que ele foi ao ar", self.bloco())

    def test_marca_desativada_com_envio_que_pode_ter_saido_avisa_quem_administra(self):
        """Achado por tests/prova_caos.py: a marca sumia das telas e levava o aviso junto."""
        self.parado("antes")
        self.desativar_marca()
        self.ciclo()
        self.assertIn("Padaria Aurora", self.bloco())
        self.assertIn("pode ter saído", self.bloco())
        self.assertIn("Abrir Sistema", self.bloco())
        self.assertEqual(self.bloco("caio"), "", "Só quem administra liga a marca de novo.")
        self._gravar("UPDATE marcas SET ativa = 1 WHERE slug = 'padaria-aurora'")
        self.assertIn("Conferir na rede", self.bloco())

    def test_marca_desativada_com_post_que_nao_saiu_nao_incomoda(self):
        self.ordem(self.aprovado(), quando=self.hora(24))
        self.desativar_marca()
        self.ciclo()
        self.assertEqual(self.bloco(), "")

    def test_telas_de_publicacao_e_agenda_oferecem_as_mesmas_saidas(self):
        self.parado("antes")
        self.ciclo()
        for tela in ("/publicacao", "/agenda"):
            with self.subTest(tela=tela):
                pagina = self.texto(tela, "bruna")
                self.assertIn("Conferir na rede", pagina)
                self.assertIn("Encerrar sem enviar", pagina)
                self.assertNotIn('value="publicar_agora" class="btn-ink', pagina)


class RespostaEstranhaDaRede(unittest.TestCase):
    """Recusa clara é falha, e a pessoa pode tentar de novo. Resposta que não prova recusa é dúvida: só se confere."""

    CASOS = ((400, {"error": {"message": "Legenda longa"}}, False), (502, None, True), (201, None, True), (200, {"x": 1}, True))

    def _conferir(self, enviar):
        for status, corpo, duvida in self.CASOS:
            with self.subTest(status=status, corpo=corpo), self.assertRaises(PublicadorErro) as erro:
                enviar(status, corpo)
            self.assertEqual(isinstance(erro.exception, PublicadorTimeoutErro), duvida, status)

    def test_postiz(self):
        postiz = PostizPublicador(base_url="http://127.0.0.1:19999", api_key="inventada", public_url=web.ORIGEM)

        def enviar(status, corpo):
            postiz._http = lambda *_a, **_k: (status, corpo)
            postiz.criar_post(conta_id="c", provedor="tiktok-business", texto="Oi", midias=[], tipo="now")

        self._conferir(enviar)

    def test_instagram(self):
        def enviar(status, corpo):
            bruto = json.dumps(corpo).encode() if corpo else b""
            cliente = MetaInstagramClient(transport=lambda *_a, **_k: (status, bruto))
            cliente.publicar_container("graph.instagram.com", "17841400000000001", "1790001", "inventado")

        self._conferir(enviar)


class HorarioEscolhido(web.Navegador):
    def enviar(self, lote, acao):
        ref = f"{lote['lote_id']}:{lote['revisao_id']}:{lote['peca_id']}"
        return self.pedir("POST", "/ordens", "bruna", {
            "peca_ref": ref, "conta_id": str(self.contas["direta"]["id"]), "agendado_para": "", "acao": acao,
        })

    def test_usar_previsto_e_publicar_agora_sao_pedidos_diferentes(self):
        casos = (
            ("sem-previsao", None, "usar_previsao", 400, 0), ("vencida", -1, "usar_previsao", 400, 0),
            ("futura", 5, "usar_previsao", 303, 0), ("vencida-agora", -1, "publicar_agora", 303, 1),
            ("futura-agora", 5, "publicar_agora", 303, 1),
        )
        for codigo, horas, acao, resposta, saem in casos:
            with self.subTest(codigo=codigo):
                antes = self.envios()
                lote = self.lote(codigo, quando=None if horas is None else self.hora(horas))
                self.decidir(lote)
                self.assertEqual(self.enviar(lote, acao).status_code, resposta)
                self.ciclo()
                self.assertEqual(self.envios() - antes, saem)

    def test_horario_passado_escrito_a_mao_e_recusado_sempre(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        with self.assertRaises(OrdemValidacaoErro):
            self.ordem(lote, quando=self.hora(-1))


class LinksCurtos(lab.LaboratorioPosts):
    def setUp(self):
        super().setUp()
        self.marca = self.banco("SELECT id FROM marcas WHERE slug = 'padaria-aurora'")[0]["id"]

    def criar(self, destino="https://aurora.example/pao", marca=None):
        return trafego.criar_link_utm(
            self.cfg.db_path, marca_id=marca or self.marca, nome="Pão", url_destino=destino, utm_source="instagram",
            utm_medium="social", utm_campaign="fornada", username="dora",
        )

    def remover(self, link):
        return trafego.remover_link_utm(self.cfg.db_path, marca_id=self.marca, link_id=link["id"])

    def test_codigo_removido_nunca_volta_nem_em_outra_marca(self):
        link = self.criar()
        self.assertTrue(self.remover(link))
        farol = self.banco("SELECT id FROM marcas WHERE slug = 'livraria-farol'")[0]["id"]
        for novo in (self.criar("https://aurora.example/outra"), self.criar("https://farol.example/", farol)):
            self.assertNotEqual(novo["codigo"], link["codigo"])
        self.assertIsNone(trafego.resolver_e_contar_clique_curto(self.cfg.db_path, codigo=link["codigo"]))

    def test_link_citado_em_post_aprovado_nao_sai_do_ar(self):
        link, parecido = self.criar(), self.criar("https://aurora.example/bolo")
        lote = self.lote("fornada", legenda=f"Pão: http://127.0.0.1:3147/ir/{parecido['codigo']}")
        self.decidir(lote)
        with self.assertRaisesRegex(trafego.TrafegoErro, "post aprovado"):
            self.remover(parecido)
        self.assertTrue(self.remover(link), "O código que é só o começo do outro pode sair.")
        self.decidir(lote, "pedir_ajuste")
        self.assertTrue(self.remover(parecido))


class AnunciosQueParam(lab.LaboratorioAnuncios):
    def pendencias(self, quem=None):
        return listar_pendencias(self.cfg, quem or self.bruna, clock=self.relogio)

    def conferir(self, campanha):
        return am.inspecionar_campanha(
            self.cfg, self.bruna, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio
        )

    def encerrar(self, campanha):
        am.encerrar_campanha_interrompida(
            self.cfg, self.bruna, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio
        )

    def cair_criando(self, etapa="criar_campanha", momento="depois"):
        campanha = self.rascunho()
        ok = self.aprovar(campanha, "publicar_pausada")
        self.cair_em((etapa, momento), lambda: self.publicar(campanha, ok))
        return campanha

    def test_criacao_parada_aparece_so_depois_do_prazo(self):
        self.cair_criando()
        self.assertEqual(self.pendencias(), [])
        self.agora += HORA
        self.assertEqual([p["botao"] for p in self.pendencias()], ["Conferir na Meta"])

    def test_marca_desativada_com_anuncio_parado_avisa_quem_administra(self):
        self.cair_criando()
        self.agora += HORA
        with lab.connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE marcas SET ativa = 0")
        aviso, = self.pendencias()
        self.assertEqual((aviso["botao"], aviso["url"]), ("Abrir Sistema", "/sistema#marcas"))
        self.assertIn("pode estar ligado", aviso["houve"])

    def test_conferir_antes_do_prazo_nao_interrompe_operacao_viva(self):
        campanha = self.cair_criando("criar_conjunto")
        self.conferir(campanha)
        self.assertEqual(self.local(campanha)["status"], "publicando")

    def test_conferir_e_encerrar_nao_escrevem_nada_na_meta(self):
        for etapa in ("criar_campanha", "criar_conjunto", "criar_anuncio"):
            with self.subTest(etapa=etapa):
                campanha = self.cair_criando(etapa)
                self.agora += HORA
                antes = self.na_meta()
                escritas = self.chamadas("criar_") + self.chamadas("definir_status") + self.chamadas("enviar_")
                self.conferir(campanha)
                self.assertEqual(self.local(campanha)["status"], "pendente_conciliacao")
                self.assertEqual([p["botao"] for p in self.pendencias()], ["Abrir o anúncio"])
                self.encerrar(campanha)
                self.assertEqual(self.pendencias(), [])
                self.assertEqual(self.na_meta(), antes)
                self.assertEqual(
                    self.chamadas("criar_") + self.chamadas("definir_status") + self.chamadas("enviar_"), escritas
                )
                with self.assertRaises(am.AnuncioMetaErro):
                    self.aprovar(campanha, "publicar_pausada")
                with self.assertRaises(am.AnuncioMetaErro):
                    am.editar_campanha_criar_revisao(
                        self.cfg, self.dora, campanha_id=campanha["campanha_id"], nome="De novo", clock=self.relogio
                    )

    def test_queda_antes_de_pedir_qualquer_coisa_volta_a_rascunho_e_pede_novo_ok(self):
        campanha = self.rascunho()
        ok = self.aprovar(campanha, "publicar_pausada")
        original = lab.MetaQueCai.validar_campanha
        lab.MetaQueCai.validar_campanha = lambda *_a: (_ for _ in ()).throw(lab.QuedaDoProcesso())
        self.addCleanup(setattr, lab.MetaQueCai, "validar_campanha", original)
        with self.assertRaises(lab.QuedaDoProcesso):
            self.publicar(campanha, ok)
        lab.MetaQueCai.validar_campanha = original
        self.agora += HORA
        with self.assertRaises(am.AnuncioMetaErro):
            self.conferir(campanha)
        self.assertEqual(self.local(campanha)["status"], "rascunho")
        with self.assertRaises(am.AnuncioConflitoErro):
            self.publicar(campanha, ok)
        self.publicar(campanha, self.aprovar(campanha, "publicar_pausada"))
        self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])

    def test_ligada_sem_confirmacao_oferece_pausar_e_exige_novo_ok(self):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar")
        self.cair_em(("ACTIVE:campanha", "depois"), lambda: self.ativar(campanha, ok))
        self.agora += HORA
        self.assertIn("pode estar ligado", self.pendencias()[0]["houve"])
        self.conferir(campanha)
        self.assertIn("ligado na Meta, sem confirmação", self.local(campanha)["pendente_motivo"])
        self.assertEqual(self.pendencias()[0]["botao"], "Pausar agora")
        with self.assertRaises(am.AnuncioConflitoErro):
            self.encerrar(campanha)
        am.pausar_campanha(
            self.cfg, self.bruna, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio
        )
        self.assertEqual((self.na_meta()["campanhas"], self.pendencias()), (["PAUSED"], []))
        with self.assertRaises(am.AnuncioConflitoErro):
            self.ativar(campanha, ok)

    def test_queda_antes_de_ligar_permite_um_novo_ok(self):
        campanha = self.pausada()
        velho = self.aprovar(campanha, "ativar")
        self.cair_em(("ACTIVE:campanha", "antes"), lambda: self.ativar(campanha, velho))
        self.agora += HORA
        self.conferir(campanha)
        self.assertEqual(self.local(campanha)["status"], "pausada")
        novo = self.aprovar(campanha, "ativar")
        self.assertNotEqual(novo, velho)
        self.ativar(campanha, novo)
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"])

    def test_nao_encerra_o_que_nao_esta_pausado(self):
        campanha = self.cair_criando("criar_conjunto")
        self.agora += HORA
        self.conferir(campanha)
        next(iter(self.meta["campanhas"].values()))["status"] = "ACTIVE"
        with self.assertRaisesRegex(am.AnuncioConflitoErro, "Pause antes"):
            self.encerrar(campanha)
        self.assertEqual(self.local(campanha)["status"], "pendente_conciliacao")

    def test_telas_do_anuncio_parado(self):
        campanha = self.cair_criando()
        self.agora += HORA
        app = create_app(self.cfg, clock=self.relogio, publicador=lab.FakePublicador(), meta_ads_api_factory=self.api)
        token, sessao = lab.autenticar_usuario(
            self.cfg, username="bruna", senha=lab.SENHA, ip="127.0.0.1", clock=self.relogio
        )
        cliente = app.test_client(use_cookies=False)

        def pedir(metodo, url):
            return cliente.open(url, method=metodo, base_url=web.ORIGEM, data={"csrf_token": sessao.csrf_token} if metodo == "POST" else None,
                                headers={"Cookie": f"{self.cfg.cookie_name}={token}", "Origin": web.ORIGEM})

        pagina = f"/anuncios/{campanha['campanha_id']}"
        self.assertIn("A criação na Meta parou no meio", pedir("GET", "/").get_data(as_text=True))
        self.assertIn("Conferir na Meta", pedir("GET", pagina).get_data(as_text=True))
        conferido = pedir("POST", f"{pagina}/inspecionar")
        self.assertEqual(conferido.status_code, 303)
        self.assertEqual(
            conferido.headers["Location"], f"{pagina}?aviso=inspecao_divergencia",
            "Com algo a decidir, não diz que está tudo certo e abre no alto, onde está o aviso.",
        )
        self.assertIn("Procure por “Bolos de dezembro”", pedir("GET", pagina).get_data(as_text=True))
        self.assertEqual(pedir("POST", f"{pagina}/encerrar").status_code, 303)
        self.assertNotIn("precisa-de-voce", pedir("GET", "/").get_data(as_text=True))


class OkDeAnuncioCai(lab.LaboratorioAnuncios, correcoes._MudaPessoas):
    def test_vencido_some_da_tela_e_um_novo_ok_vale(self):
        campanha = self.pausada()
        velho = self.aprovar(campanha, "ativar")
        self.agora += 24 * HORA
        detalhe = am.obter_detalhe_campanha(self.cfg, self.bruna, campanha_id=campanha["campanha_id"], clock=self.relogio)
        self.assertEqual(detalhe["aprov_por_acao"], {})
        novo = self.aprovar(campanha, "ativar")
        self.assertNotEqual(novo, velho)
        self.ativar(campanha, novo)
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"])

    def test_quem_volta_a_ter_acesso_nao_traz_o_ok_de_volta(self):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar", quem=self.bruna)
        self.desativar(self.bruna)
        self.assertEqual(recolher_oks_de_anuncio(self.cfg, clock=self.relogio), 1)
        self._gravar("UPDATE usuarios SET ativo = 1 WHERE username = 'bruna'")
        self.assertEqual(recolher_oks_de_anuncio(self.cfg, clock=self.relogio), 0)
        with self.assertRaises(am.AnuncioConflitoErro):
            self.ativar(campanha, ok, quem=self.caio)
        self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])


if __name__ == "__main__":
    unittest.main()
