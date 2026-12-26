"""A resposta do pedido que publica se perdeu. Quem sabe se o post saiu é o contêiner, e o painel guarda o ID dele antes de pedir."""
from __future__ import annotations

import json
import unittest

import requests

from app.db import connect
from app.ordens import OrdemConflitoErro, cancelar_ordem, criar_ordem_envio, decidir_ordem_atrasada, executar_ordem, reconciliar_ordem
from app.pendencias import listar_pendencias
from tests import test_ainda_pode_sair as envio
from tests.test_meta_instagram_unified import _criar_lote_pecas
from tests.test_promessa_hoje import QuedaDoProcesso

CONTEINER, POST = "18000000000000001", "18000000000000002"


class MetaQuePerdeAResposta(envio.MetaLenta):
    """Recebe o pedido que publica e some. Depois, `estado` é o que o contêiner responde, e `lista`, os posts do perfil."""

    perder, estado, lista = True, "PUBLISHED", ()
    ao_publicar = None

    def __call__(self, metodo, url, **kw):
        fim = url.rsplit("/", 1)[1]
        if fim == "media_publish":
            if self.ao_publicar:
                self.ao_publicar()
            resposta = super().__call__(metodo, url, **kw)
            if self.perder:
                raise requests.ReadTimeout
            return resposta
        if fim == CONTEINER and self.perder and self.quantas("/media_publish"):
            self.chamadas.append((metodo, url, {}))
            if self.estado == "fora do ar":
                return 500, b"{}"
            return 200, json.dumps({"status_code": self.estado}).encode()
        if fim == "media" and metodo == "GET":
            self.chamadas.append((metodo, url, {}))
            return 200, json.dumps({"data": list(self.lista)}).encode()
        return super().__call__(metodo, url, **kw)


class Conteiner(envio.InstagramDemoraAProcessar):
    # Os testes herdados já rodam no arquivo deles.
    test_controle_sem_mudanca_sai_uma_vez = test_o_que_mudou_no_meio_impede_o_post = None
    test_notebook_que_dorme_no_meio_do_envio_nao_publica_horas_depois = None
    test_corte_de_energia_nao_apaga_o_que_o_painel_ja_tinha_gravado = None

    def setUp(self):
        super().setUp()
        self.meta.__class__ = MetaQuePerdeAResposta

    def outra(self, codigo: str, **opcoes) -> int:
        """Troca a ordem do teste por uma de outro post."""
        self.sql("DELETE FROM ordens_envio")
        lote = _criar_lote_pecas(self.cfg, self.base.raiz, self.base.sessao, codigo=codigo, **opcoes)
        return int(criar_ordem_envio(
            self.cfg, self.base.sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"], peca_id=lote["peca_id"],
            conta_id=self.base.conta["id"], clock=self.relogio,
        )["ordem"]["id"])

    def passar(self, segundos: int = 0) -> tuple[str, str]:
        self.relogio.advance(segundos)
        self.base.rodar()
        return self.base.situacao(self.oid)

    def no_perfil(self, *ids: str) -> list[dict]:
        legenda = json.loads(self.sql("SELECT p.legendas_json AS l FROM lote_pecas p JOIN ordens_envio o ON o.peca_id = p.id WHERE o.id = ?", self.oid)[0]["l"])
        quando = envio.lab.dt.datetime.fromtimestamp(self.relogio(), envio.lab.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
        return [{"id": i, "caption": legenda["Instagram"], "permalink": f"https://www.instagram.com/p/C{i}/", "timestamp": quando} for i in ids]

    def avisos(self) -> list[dict]:
        return listar_pendencias(self.cfg, self.base.sessao, clock=self.relogio)

    def test_o_id_ja_esta_gravado_quando_o_pedido_parte(self):
        vistos = []
        self.meta.ao_publicar = lambda: vistos.extend(self.sql("SELECT status, conteiner_id FROM ordens_envio"))
        self.passar()
        self.assertEqual(vistos, [{"status": "reservada", "conteiner_id": CONTEINER}])

    def test_publicado_traz_o_link(self):
        self.meta.lista = self.no_perfil(POST)
        self.assertEqual(self.passar(), ("publicada", "recibo_nativo_confirmado"))

    def test_publicado_sem_como_achar_o_link_nunca_vira_duvida(self):
        casos = {
            "story": lambda: self.outra("story", formato="story"),
            "sem legenda": lambda: self.outra("muda", legenda=" "),
            "duas iguais": lambda: self.oid,
        }
        for caso, criar in casos.items():
            with self.subTest(caso=caso):
                self.setUp()
                self.oid = criar()
                self.meta.lista = self.no_perfil(POST, "18000000000000003")
                status, detalhe = self.passar()
                self.assertEqual((status, detalhe), ("aceita" if caso == "duas iguais" else "publicada", "saiu_sem_link"))
                with self.assertRaises(OrdemConflitoErro):
                    cancelar_ordem(self.cfg, self.base.sessao, ordem_id=self.oid, publicador=self.base.publicador, clock=self.relogio)
                self.assertEqual(self.passar(601), ("publicada", "saiu_sem_link"))
                self.assertEqual((self.avisos(), self.meta.quantas("/media_publish")), ([], 1))

    def test_pronto_e_nao_publicado_espera_cinco_minutos_e_diz_que_nao_saiu(self):
        self.meta.estado = "FINISHED"
        self.meta.lista = self.no_perfil(POST)  # outro post, com a mesma legenda, não pode enganar
        self.assertEqual(self.passar()[0], "incerta", "o pedido ainda pode estar a caminho")
        self.assertEqual(self.passar(200)[0], "incerta")
        self.assertEqual(self.passar(120), ("falhou", "nao_saiu_meta_confirmou"))
        aviso, = self.avisos()
        self.assertIn("a Meta confirmou: o post não saiu", aviso["houve"])
        self.passar(3600)
        self.assertEqual(self.meta.quantas("/media_publish"), 1, "Reenviar é decisão da pessoa.")
        decidir_ordem_atrasada(self.cfg, self.base.sessao, ordem_id=self.oid, decisao="publicar_agora", clock=self.relogio)
        self.meta.perder = False
        self.assertEqual((self.passar()[0], self.meta.quantas("/media_publish")), ("publicada", 2))

    def test_o_que_o_conteiner_responde(self):
        for estado, status in (("EXPIRED", "falhou"), ("ERROR", "falhou"), ("IN_PROGRESS", "incerta"), ("fora do ar", "incerta")):
            with self.subTest(estado=estado):
                self.setUp()
                self.meta.estado = estado
                self.assertEqual(self.passar()[0], status)
                self.assertEqual(self.passar(3600)[0], status)

    def test_morreu_antes_de_pedir_nao_saiu_e_ninguem_precisa_perguntar(self):
        def morrer():
            raise QuedaDoProcesso
        self.meta.no_meio = morrer
        with self.assertRaises(QuedaDoProcesso):
            self.passar()
        antes = len(self.meta.chamadas)
        self.assertEqual(self.passar(1860), ("falhou", "nao_saiu_parou_antes"))
        self.assertEqual(len(self.meta.chamadas), antes)

    def test_processo_congelado_nao_usa_a_reserva_de_outro(self):
        """Ele dorme antes de pedir; o painel dá o envio como parado; a pessoa manda de novo e outro processo publica."""
        def enquanto_dormia():
            self.relogio.advance(1860)
            reconciliar_ordem(self.cfg, self.oid, self.base.publicador, clock=self.relogio)
            decidir_ordem_atrasada(self.cfg, self.base.sessao, ordem_id=self.oid, decisao="publicar_agora", clock=self.relogio)
            self.meta.no_meio = o_primeiro_acorda  # agora no meio do segundo envio
            executar_ordem(self.cfg, self.oid, self.base.publicador, clock=self.relogio)

        def o_primeiro_acorda():
            raise QuedaDoProcesso  # o segundo morre com a ordem reservada: o estado é o mesmo, a reserva não

        self.meta.perder, self.meta.no_meio = False, lambda: self.assertRaises(QuedaDoProcesso, enquanto_dormia)
        self.passar()
        self.assertEqual(self.meta.quantas("/media_publish"), 0, "Publicou com a reserva de outro processo.")
        self.assertEqual(self.base.situacao(self.oid)[0], "reservada", "Mexeu no envio de outro processo.")

    def nao_saiu(self, decisao: str) -> None:
        """A Meta diz “pronto, não publicado”, o painel avisa e a pessoa decide."""
        self.meta.estado = "FINISHED"
        self.passar()
        self.assertEqual(self.passar(301)[0], "falhou")
        decidir_ordem_atrasada(self.cfg, self.base.sessao, ordem_id=self.oid, decisao=decisao, clock=self.relogio)

    def test_pedido_que_chega_depois_do_nao_saiu_corrige_o_painel(self):
        """Rodada 5829 de tests/prova_caos.py: o processo congelou com o pedido na mão, e a pessoa cancelou nesse intervalo."""
        self.nao_saiu("cancelar")
        self.meta.estado, self.meta.lista = "PUBLISHED", self.no_perfil(POST)
        self.assertEqual(self.passar(60)[0], "publicada")

    def test_computador_dormiu_depois_do_nao_saiu_e_a_pergunta_continua(self):
        """Rodada 3077 da semente 20261224: ao acordar, 2 horas depois, o painel já não perguntava mais."""
        self.nao_saiu("cancelar")
        self.meta.estado, self.meta.lista = "PUBLISHED", self.no_perfil(POST)
        self.assertEqual(self.passar(3 * 3600), ("publicada", "recibo_nativo_confirmado"))

    def test_reconferir_nao_vira_uma_chamada_a_cada_passada(self):
        self.nao_saiu("cancelar")
        self.passar(3600)
        antes = len(self.meta.chamadas)
        for _ in range(20):
            self.passar(60)
        self.assertEqual(len(self.meta.chamadas) - antes, 2, "de 10 em 10 minutos")
        self.passar(86400)
        antes = len(self.meta.chamadas)
        self.passar(3600)
        self.assertEqual(len(self.meta.chamadas), antes, "o contêiner só vive 24 horas")

    def test_antes_de_mandar_de_novo_pergunta_pela_tentativa_anterior(self):
        self.nao_saiu("publicar_agora")
        self.meta.estado, self.meta.lista = "PUBLISHED", self.no_perfil(POST)
        self.assertEqual((self.passar(60)[0], self.meta.quantas("/media_publish")), ("publicada", 1))

    def test_sem_resposta_sobre_a_tentativa_anterior_nao_manda_outra(self):
        self.nao_saiu("publicar_agora")
        self.meta.estado = "fora do ar"
        self.assertEqual(self.passar(60)[0], "intencao")
        self.assertEqual(self.passar(3 * 3600)[0], "atrasado_decisao")
        self.assertEqual(self.meta.quantas("/media_publish"), 1)

    def test_ordem_de_antes_desta_versao_ainda_e_procurada_pela_legenda(self):
        self.meta.estado = "fora do ar"
        self.passar()
        self.sql("UPDATE ordens_envio SET conteiner_id = NULL")
        self.meta.lista = self.no_perfil(POST)
        self.assertEqual(self.passar(60)[0], "publicada")


if __name__ == "__main__":
    unittest.main()
