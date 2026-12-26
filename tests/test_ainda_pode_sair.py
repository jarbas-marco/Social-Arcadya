"""“Ainda pode sair?” A pergunta é refeita até o último instante, e nenhum estado muda por cima de outro.

Cada teste reproduz um caso em que o post sairia com o ok já caído, ou sairia duas vezes.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from app import ordens
from app.db import connect
from app.lotes import registrar_decisao
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador
from app.ordens import (
    OrdemConflitoErro,
    cancelar_ordem,
    decidir_ordem_atrasada,
    executar_ordem,
    processar_ordens,
    reconciliar_ordem,
)
from app.publicador import PublicadorIndisponivelErro, RoteadorPublicador
from tests import test_chave_e_limite_instagram as instagram
from tests import test_promessa_hoje as lab
from tests.apoio_casa import MetaSimulada
from tests.test_correcoes import _MudaPessoas

HORA = lab.HORA


class MetaLenta(MetaSimulada):
    """A Meta aceita o vídeo e leva um tempo processando. Nesse intervalo, alguém mexe no painel."""

    no_meio = None

    def __call__(self, metodo, url, **kw):
        if metodo == "GET" and url.endswith("/18000000000000001") and self.no_meio:
            acao, self.no_meio = self.no_meio, None
            acao()
            self.chamadas.append((metodo, url, {}))
            return 200, b'{"status_code": "IN_PROGRESS"}'
        if metodo == "GET" and url.endswith("/media"):
            return 200, b'{"data": []}'
        return super().__call__(metodo, url, **kw)


class InstagramDemoraAProcessar(unittest.TestCase):
    """O caso do vídeo: a Meta já baixou o arquivo, mas o post só existe depois do `media_publish`."""

    def setUp(self):
        base = instagram.LimiteDoDiaTest("rodar")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base, self.cfg, self.relogio = base, base.cfg, base.relogio
        self.meta = base.meta = MetaLenta()
        self.meta._baixar = lambda url: (200, {"id": "18000000000000001"})
        cliente = MetaInstagramClient(transport=self.meta, clock=self.relogio)
        base.publicador = RoteadorPublicador(
            postiz=None,
            meta_ig=MetaInstagramPublicador(self.cfg, client=cliente, clock=self.relogio, sleep_fn=lambda _s: None),
        )
        self.oid = base.ordem("video")

    def sql(self, comando, *valores):
        with connect(self.cfg.db_path) as conn:
            return [dict(r) for r in conn.execute(comando, valores).fetchall()]

    def pedir_ajuste(self):
        o, = self.sql("SELECT lote_id, revisao_id FROM ordens_envio WHERE id = ?", self.oid)
        registrar_decisao(self.cfg, sessao=self.base.sessao, acao="pedir_ajuste", comentario="Troque a legenda", **o)

    def cancelar_depois_de_meia_hora(self):
        self.relogio.advance(1860)
        reconciliar_ordem(self.cfg, self.oid, self.base.publicador, clock=self.relogio)
        # Nenhum pedido de publicação partiu: o painel sabe que não saiu, e a tela oferece decidir.
        decidir_ordem_atrasada(self.cfg, self.base.sessao, ordem_id=self.oid, decisao="cancelar", clock=self.relogio)

    def test_controle_sem_mudanca_sai_uma_vez(self):
        self.meta.no_meio = lambda: None
        self.base.rodar()
        self.assertEqual((self.base.situacao(self.oid)[0], self.meta.quantas("/media_publish")), ("publicada", 1))

    def test_o_que_mudou_no_meio_impede_o_post(self):
        casos = {
            "pediu ajuste": (self.pedir_ajuste, "bloqueada", "revisao_substituida_ou_nao_aprovada"),
            "quem deu o ok saiu": (
                lambda: self.sql("UPDATE usuarios SET ativo = 0 WHERE username = 'dona'"), "atrasado_decisao", "ok_perdido_pessoa"),
            "marca desligada": (lambda: self.sql("UPDATE marcas SET ativa = 0"), "atrasado_decisao", "ok_perdido_marca"),
            "conta desligada": (
                lambda: self.sql("UPDATE contas_sociais SET desconectada = 1"), "bloqueada", "conta_desconectada"),
            "conta virou manual": (
                lambda: self.sql("UPDATE contas_sociais SET modo = 'manual_assistido'"), "bloqueada", "modo_automatico_nao_autorizado"),
            "envio cancelado": (self.cancelar_depois_de_meia_hora, "cancelada", "cancelada_apos_atraso"),
        }
        for caso, (mudar, status, detalhe) in casos.items():
            with self.subTest(caso=caso):
                self.setUp()
                self.meta.no_meio = mudar
                self.base.rodar()
                self.assertEqual(self.meta.quantas("/media_publish"), 0, "Publicou com o ok já caído.")
                self.assertEqual(self.base.situacao(self.oid), (status, detalhe))

    def test_notebook_que_dorme_no_meio_do_envio_nao_publica_horas_depois(self):
        """Achado por tests/prova_caos.py: a tolerância de 2 horas só era conferida no começo do envio."""
        for horas, status, saem in ((1, "publicada", 1), (5, "atrasado_decisao", 0)):
            with self.subTest(horas=horas):
                self.setUp()
                self.meta.no_meio = lambda: self.relogio.advance(horas * 3600)
                self.base.rodar()
                self.assertEqual((self.base.situacao(self.oid)[0], self.meta.quantas("/media_publish")), (status, saem))

    def test_corte_de_energia_nao_apaga_o_que_o_painel_ja_tinha_gravado(self):
        """Em WAL, só com FULL o SQLite espera o disco a cada gravação. Com NORMAL, a luz cai depois do pedido à rede,
        a reserva some, a ordem volta para a fila e o post sai de novo. Isso vale para o ok e para o gasto também."""
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 2, "2 é FULL")


class PostizEUpload(_MudaPessoas, lab.LaboratorioPosts):
    """No Postiz o que demora é mandar o arquivo. A pergunta vem colada ao pedido que publica."""

    def _durante_o_upload(self, mudar) -> dict:
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, conta="via postiz")
        enviar = self.pub.enviar_midia
        self.pub.enviar_midia = lambda *a, **k: mudar(ordem) or enviar(*a, **k)
        self.ciclo()
        self.pub.enviar_midia = enviar
        return ordem

    def test_conta_modo_direitos_ou_cancelamento_no_meio_do_upload(self):
        def direitos(_ordem):
            arquivo, = self.banco("SELECT arquivos_json, marca_id FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id "
                                  "JOIN lotes l ON l.id = r.lote_id")
            sha = lab.json.loads(arquivo["arquivos_json"])[0]["sha256"]
            with connect(self.cfg.db_path) as conn:
                feito = conn.execute(
                    "UPDATE ativos_midia SET status_direitos = 'restrito' WHERE marca_id = ? AND sha256 = ?",
                    (arquivo["marca_id"], sha),
                ).rowcount
                if not feito:
                    conn.execute(
                        "INSERT INTO ativos_midia (marca_id, sha256, nome_arquivo, rel_path, ext, mime_type, status_direitos,"
                        " criado_em, atualizado_em) VALUES (?, ?, 'foto.png', 'foto.png', 'png', 'image/png', 'restrito', '2026', '2026')",
                        (arquivo["marca_id"], sha),
                    )

        def cancelar(ordem):
            self.agora += 1860
            reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
            cancelar_ordem(self.cfg, self.bruna, ordem_id=ordem["id"], publicador=self.pub, clock=self.relogio)

        casos = {
            "conta desligada": (lambda _o: self._gravar("UPDATE contas_sociais SET desconectada = 1"), "bloqueada"),
            "conta tirada": (lambda _o: self._gravar("UPDATE contas_sociais SET ativa = 0"), "bloqueada"),
            "conta virou manual": (lambda _o: self._gravar("UPDATE contas_sociais SET modo = 'manual_assistido'"), "bloqueada"),
            "uso da foto restrito": (direitos, "bloqueada"),
            "envio cancelado": (cancelar, "cancelada"),
        }
        for caso, (mudar, status) in casos.items():
            with self.subTest(caso=caso):
                self.setUp()
                ordem = self._durante_o_upload(mudar)
                self.assertEqual((self.envios(), self.status(ordem)), (0, status))


class EstadoNaoVoltaAtras(_MudaPessoas, lab.LaboratorioPosts):
    def _aprovada(self, **opcoes) -> dict:
        lote = self.lote("fornada")
        self.decidir(lote)
        return self.ordem(lote, **opcoes)

    def test_ordem_publicada_no_meio_do_ciclo_nao_volta_a_pedir_decisao(self):
        """O trabalhador leu a fila; no mesmo instante, outra mão publicou e o acesso de quem deu o ok caiu."""
        ordem = self._aprovada()
        original, correu = ordens._ok_perdido, []

        def no_meio(conn, **dados):
            if not correu:
                correu.append(True)
                erros = self.ao_mesmo_tempo(lambda: self._publicar_e_desativar(ordem))
                # Com a fila lida sob trava, a outra mão espera a vez: não há mais "no meio".
                if isinstance(erros[0], Exception):
                    correu.append(erros[0])
            return original(conn, **dados)

        with patch.object(ordens, "_ok_perdido", no_meio), patch("app.db.sqlite3.connect", self._sem_espera()):
            processar_ordens(self.cfg, self.pub, clock=self.relogio, coletar_metricas=False)
        if len(correu) == 1:
            self.assertEqual(self.status(ordem), "aceita", "O recibo foi descartado e o painel ofereceria publicar de novo.")
        self.ciclo()
        self.assertEqual(self.envios(), 1)

    def _publicar_e_desativar(self, ordem):
        executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
        self.desativar(self.bruna)

    @staticmethod
    def _sem_espera():
        """Quem encontra o banco travado desiste em 1 segundo, para o teste não esperar a própria trava."""
        import sqlite3

        abrir = sqlite3.connect

        def conectar(*a, **k):
            conn = abrir(*a, **{**k, "timeout": 1.0})
            executar = conn.execute
            executar("PRAGMA busy_timeout = 1000")
            return conn

        return conectar

    def test_parar_uma_ordem_que_ja_andou_nao_muda_nada(self):
        ordem = self._aprovada()
        with connect(self.cfg.db_path) as conn:
            lida = ordens._carregar_contexto_ordem(conn, ordem["id"])
        self.ciclo()
        antes = self.status(ordem)
        self.assertIn(antes, ("aceita", "publicada"))
        with connect(self.cfg.db_path) as conn:
            r = ordens._parar_ordem(conn, lida, status="atrasado_decisao", evento="ok_perdido", detalhe="x", quando="2026")
        self.assertEqual((r["acao"], self.status(ordem)), ("ignorada", antes))

    def test_ordem_com_recibo_nunca_volta_para_a_fila(self):
        for campo, valor in (("rede_post_id", "178001"), ("rede_url", "https://www.instagram.com/p/AbC/"),
                             ("publicada_em", "2026-12-10T12:00:00Z"), ("postiz_post_id", "meta-ig-post:178001")):
            with self.subTest(campo=campo):
                self.setUp()
                ordem = self._aprovada()
                self._gravar(f"UPDATE ordens_envio SET status = 'atrasado_decisao', {campo} = ? WHERE id = ?", valor, ordem["id"])
                for decisao in ("publicar_agora", "reagendar"):
                    with self.assertRaises(OrdemConflitoErro):
                        decidir_ordem_atrasada(
                            self.cfg, self.bruna, ordem_id=ordem["id"], decisao=decisao, novo_agendamento=self.hora(2),
                            clock=self.relogio,
                        )
                self.ciclo()
                self.assertEqual(self.envios(), 0)

    def test_recibo_que_chega_tarde_vale_mais_que_qualquer_espera(self):
        """A rede aceitou, mas a ordem tinha sido dada como parada. Descartar o recibo levaria a um segundo envio."""
        for status in ("falhou", "atrasado_decisao", "bloqueada", "intencao"):
            with self.subTest(status=status):
                self.setUp()
                ordem = self._aprovada(conta="via postiz")
                criar = self.pub.criar_post

                def demorou(**dados):
                    recibo = criar(**dados)
                    self._gravar("UPDATE ordens_envio SET status = ? WHERE id = ?", status, ordem["id"])
                    return recibo

                self.pub.criar_post = demorou
                executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
                self.pub.criar_post = criar
                self.assertEqual(self.status(ordem), "aceita")
                self.ciclo()
                self.assertEqual(self.envios(), 1)


class TentativaAntigaDoPostiz(lab.LaboratorioPosts):
    def test_a_tentativa_que_falhou_nao_e_confundida_com_a_nova(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, conta="via postiz")
        self.ciclo()
        antiga = self.banco("SELECT postiz_post_id AS p FROM ordens_envio")[0]["p"]
        self.pub.marcar_falhou(antiga)
        self.agora += 60
        self.ciclo()
        self.assertEqual(self.status(ordem), "falhou")
        decidir_ordem_atrasada(self.cfg, self.bruna, ordem_id=ordem["id"], decisao="publicar_agora", clock=self.relogio)

        criar = self.pub.criar_post

        def demorou(**dados):
            resposta = criar(**dados)
            self.pub.posts[resposta["postiz_id"]]["content"] = "ainda fora da lista"
            self.agora += 1860
            reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
            self.assertEqual(self.status(ordem), "incerta", "Achou a tentativa antiga e deu a nova como recusada.")
            return resposta

        self.pub.criar_post = demorou
        executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
        self.pub.criar_post = criar
        atual, = self.banco("SELECT status, postiz_post_id AS p FROM ordens_envio")
        self.assertEqual(atual["status"], "aceita")
        self.assertNotEqual(atual["p"], antiga)


    def test_recibo_da_tentativa_que_ja_falhou_nao_toma_o_lugar_da_nova(self):
        """A resposta da primeira tentativa chega depois de a pessoa mandar publicar de novo."""
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, conta="via postiz")
        criar = self.pub.criar_post

        def demorou(**dados):
            resposta = criar(**dados)
            self.pub.marcar_falhou(resposta["postiz_id"])
            self.agora += 1860
            reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
            self.assertEqual(self.status(ordem), "falhou")
            decidir_ordem_atrasada(self.cfg, self.bruna, ordem_id=ordem["id"], decisao="publicar_agora", clock=self.relogio)
            return resposta

        self.pub.criar_post = demorou
        executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.relogio)
        self.pub.criar_post = criar
        self.assertEqual(self.banco("SELECT status, postiz_post_id AS p FROM ordens_envio"), [{"status": "intencao", "p": None}])
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("aceita", 2))


class DefeitoNumPost(lab.LaboratorioPosts):
    def test_nao_segura_os_outros_e_chama_a_pessoa(self):
        ordens_criadas = []
        for nome in ("primeiro", "segundo"):
            lote = self.lote(nome)
            self.decidir(lote)
            ordens_criadas.append(self.ordem(lote, conta="via postiz"))
        ruim, boa = ordens_criadas
        preparar, vistas = ordens.preparar_midia_para_rede, []

        def quebrar_na_primeira(*a, **k):
            vistas.append(1)
            if len(vistas) == 1:
                raise RuntimeError("defeito que ninguém previu")
            return preparar(*a, **k)

        with patch.object(ordens, "preparar_midia_para_rede", quebrar_na_primeira):
            self.ciclo()
        self.assertEqual((self.status(ruim), self.status(boa), self.envios()), ("reservada", "aceita", 1))
        self.agora += 1860
        self.ciclo()
        self.assertIn(ruim["id"], self.avisos())
        self.assertEqual(self.envios(), 1, "Um defeito não pode virar reenvio.")


class PublicarAgoraVence(lab.LaboratorioPosts):
    def test_computador_desligado_depois_do_publicar_agora(self):
        for conta in self.contas:
            with self.subTest(conta=conta):
                lote = self.lote(f"lote-{conta.split()[0]}")
                self.decidir(lote)
                ordem = self.ordem(lote, conta=conta)
                self.agora += 3 * HORA
                self.ciclo()
                self.assertEqual((self.status(ordem), self.envios()), ("atrasado_decisao", 0))
                self.assertIn(ordem["id"], self.avisos())

    def test_publicador_fora_do_ar_por_tres_horas(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, conta="via postiz")
        with patch.object(self.pub, "listar_contas", side_effect=PublicadorIndisponivelErro("fora do ar")):
            for _ in range(3):
                self.ciclo()
                self.agora += HORA
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("atrasado_decisao", 0))

    def test_um_novo_publicar_agora_conta_do_novo_ok(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote)
        self.agora += 3 * HORA
        self.ciclo()
        decidir_ordem_atrasada(self.cfg, self.bruna, ordem_id=ordem["id"], decisao="publicar_agora", clock=self.relogio)
        self.agora += HORA
        self.ciclo()
        self.assertEqual(self.envios(), 1)


if __name__ == "__main__":
    unittest.main()
