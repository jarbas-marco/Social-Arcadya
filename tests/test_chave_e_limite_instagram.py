"""Chave do Login do Instagram renovada com folga, avisos no painel e espera quando o limite do dia acaba."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests

from app.db import connect
from app.meta_instagram import (
    MetaInstagramClient,
    MetaInstagramErro,
    MetaInstagramPublicador,
    avisos_instagram,
    carregar_credencial_nativa,
    conectar_por_token,
    renovar_tokens_instagram,
)
from app.ordens import criar_ordem_envio, processar_ordens
from app.publicador import RoteadorPublicador
from app.trabalhador import executar_ciclo
from app.web import create_app
from tests.apoio_casa import PAINEL, SENHA, TOKEN_IG, MetaSimulada, cfg_de_casa, entrar
from tests.test_meta_instagram_unified import _criar_lote_pecas, _FakeClock

DIA = 86400
NOVO = "IGA" + "z9Y8" * 12


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name)
        self.relogio = _FakeClock("2026-11-27T15:00:00+00:00")
        self.cfg = cfg_de_casa(self.raiz)
        self.sessao = entrar(self.cfg, clock=self.relogio)
        self.meta = MetaSimulada()
        self.cliente = MetaInstagramClient(transport=self.meta, clock=self.relogio)
        self.conta = self.conectar(TOKEN_IG)

    def conectar(self, token: str) -> dict:
        return conectar_por_token(
            self.cfg, self.sessao, marca_slug="cafe-aurora", access_token=token, client=self.cliente, clock=self.relogio
        )["conta"]

    def renovar(self) -> dict[str, int]:
        return renovar_tokens_instagram(self.cfg, client=self.cliente, clock=self.relogio)

    def avisos(self, cfg=None) -> list[str]:
        return [f"{a['titulo']}. {a['texto']}" for a in avisos_instagram(cfg or self.cfg, self.sessao.marca_ids, clock=self.relogio)]


class ChaveDoInstagramTest(Base):
    def test_renova_so_depois_de_24h_e_bem_antes_dos_60_dias(self) -> None:
        self.assertEqual(self.renovar(), {"renovados": 0, "falhas": 0})
        self.relogio.advance(24 * 3600)
        self.renovar()
        self.assertEqual(self.meta.quantas("/refresh_access_token"), 0, "ainda não tem 24 horas com folga")
        self.relogio.advance(2 * 3600)
        self.assertEqual(self.renovar(), {"renovados": 1, "falhas": 0})
        metodo, url, consulta = self.meta.chamadas[-1]
        self.assertEqual((metodo, url), ("GET", "https://graph.instagram.com/refresh_access_token"))
        self.assertEqual(consulta, {"grant_type": "ig_refresh_token", "access_token": TOKEN_IG})
        cred = carregar_credencial_nativa(self.cfg, self.conta["id"])
        self.assertEqual(cred["access_token"], NOVO)
        self.assertEqual(cred["expira_em"][:10], "2027-01-27")

        # Com o vencimento conhecido, só volta a renovar quando faltam 30 dias, e nunca passa do prazo.
        quando = []
        for dia in range(1, 100):
            self.relogio.advance(DIA)
            if self.renovar()["renovados"]:
                quando.append(dia)
        self.assertEqual(quando, [30, 60, 90])
        self.assertEqual(self.avisos(), [])
        with connect(self.cfg.db_path) as conn:
            registros = [tuple(r) for r in conn.execute("SELECT username, detalhe FROM auditoria_auth WHERE evento = 'token_instagram_renovado'")]
        self.assertEqual(len(registros), 4)
        self.assertNotIn("IGA", str(registros))

    def test_trabalhador_renova_a_cada_ciclo_e_defeito_na_renovacao_nao_segura_post(self) -> None:
        passos = []
        with (
            patch("app.ordens.processar_ordens", side_effect=lambda *a, **k: passos.append("fila") or {}),
            patch("app.meta_instagram.renovar_tokens_instagram", side_effect=lambda *a, **k: passos.append("chaves") or {"renovados": 1, "falhas": 0}),
        ):
            self.assertEqual(executar_ciclo(self.cfg)["chaves_instagram"], {"renovados": 1, "falhas": 0})
        self.assertEqual(passos, ["fila", "chaves"])

    def test_usuario_do_sistema_nunca_e_renovado(self) -> None:
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE contas_credenciais_nativas SET api_host = 'graph.facebook.com', token_tipo = 'system_user'")
        self.relogio.advance(400 * DIA)
        self.assertEqual(self.renovar(), {"renovados": 0, "falhas": 0})
        self.assertEqual(self.meta.quantas("/refresh_access_token"), 0)
        self.assertEqual(self.avisos(), [])
        with self.assertRaisesRegex(MetaInstagramErro, "não vence"):
            self.cliente.renovar_token_instagram("EAA" + "x1" * 20)

    def test_recusa_da_meta_aparece_no_painel_com_o_que_fazer_e_some_ao_trocar(self) -> None:
        self.relogio.advance(2 * DIA)
        self.meta.renovacao = (400, {"error": {"message": f"Error validating {TOKEN_IG}", "type": "OAuthException", "code": 190}})
        self.assertEqual(self.renovar(), {"renovados": 0, "falhas": 1})
        aviso, = self.avisos()
        self.assertIn("A Meta não renovou a chave de @cafe.aurora", aviso)
        self.assertIn("Gere outro token na Meta e cole em Redes, em Conectar Instagram.", aviso)
        web = create_app(self.cfg, clock=self.relogio).test_client()
        web.post("/entrar", base_url=PAINEL, headers={"Origin": PAINEL}, data={"usuario": "dona", "senha": SENHA})
        for tela in ("/", "/redes"):
            pagina = web.get(tela, base_url=PAINEL).get_data(as_text=True)
            self.assertIn("A Meta não renovou a chave de @cafe.aurora", pagina, tela)
            self.assertNotIn(TOKEN_IG, pagina)
        with connect(self.cfg.db_path) as conn:
            self.assertNotIn(TOKEN_IG, str([tuple(r) for r in conn.execute("SELECT * FROM contas_renovacao_token")]))
        self.conectar(NOVO)
        self.assertEqual(self.avisos(), [])
        self.assertNotIn("não renovou", web.get("/", base_url=PAINEL).get_data(as_text=True))

    def test_falha_de_rede_espera_seis_horas_e_se_resolve_sozinha(self) -> None:
        self.relogio.advance(2 * DIA)
        self.meta.renovacao = requests.Timeout("lento")
        self.renovar()
        self.assertIn("Tento de novo a cada 6 horas", self.avisos()[0])
        for _ in range(5):
            self.relogio.advance(3600)
            self.renovar()
        self.assertEqual(self.meta.quantas("/refresh_access_token"), 1)
        self.meta.renovacao = (200, {"access_token": NOVO, "expires_in": 5183944})
        self.relogio.advance(3600)
        self.assertEqual(self.renovar()["renovados"], 1)
        self.assertEqual(self.avisos(), [])

    def test_token_trocado_pela_pessoa_no_meio_da_renovacao_fica(self) -> None:
        self.relogio.advance(2 * DIA)
        da_pessoa = "IGA" + "p3Q4" * 12
        original = self.meta.__class__.__call__

        def no_meio(metodo, url, **kw):
            if url.endswith("/refresh_access_token"):
                self.conectar(da_pessoa)
            return original(self.meta, metodo, url, **kw)

        cliente = MetaInstagramClient(transport=no_meio, clock=self.relogio)
        self.assertEqual(renovar_tokens_instagram(self.cfg, client=cliente, clock=self.relogio)["renovados"], 0)
        self.assertEqual(carregar_credencial_nativa(self.cfg, self.conta["id"])["access_token"], da_pessoa)

    def test_chave_vencida_nao_e_renovada_e_diz_que_parou(self) -> None:
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE contas_credenciais_nativas SET expira_em = '2026-12-07T15:00:00Z'")
        self.relogio.advance(20 * DIA)
        self.renovar()
        self.assertEqual(self.meta.quantas("/refresh_access_token"), 0)
        self.assertIn("A chave de @cafe.aurora venceu em 07/12. Nada é publicado nesta conta até você trocar.", self.avisos()[0])

    def test_falta_de_endereco_de_midia_e_avisada(self) -> None:
        self.assertIn("Falta o endereço de mídia", self.avisos(replace(self.cfg, media_public_url=""))[0])


class LimiteDoDiaTest(Base):
    def setUp(self) -> None:
        super().setUp()
        self.publicador = RoteadorPublicador(
            postiz=None, meta_ig=MetaInstagramPublicador(self.cfg, client=self.cliente, clock=self.relogio)
        )

    def ordem(self, codigo: str) -> int:
        lote = _criar_lote_pecas(self.cfg, self.raiz, self.sessao, codigo=codigo)
        return int(criar_ordem_envio(
            self.cfg, self.sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"], peca_id=lote["peca_id"],
            conta_id=self.conta["id"], clock=self.relogio,
        )["ordem"]["id"])

    def rodar(self) -> None:
        # O prazo do link é conferido no relógio de verdade pela porta; aqui a mídia não interessa.
        self.meta._baixar = lambda url: (200, {"id": "18000000000000001"})
        processar_ordens(self.cfg, self.publicador, clock=self.relogio, coletar_metricas=False)

    def situacao(self, oid: int) -> tuple[str, str]:
        with connect(self.cfg.db_path) as conn:
            return tuple(conn.execute("SELECT status, detalhe FROM ordens_envio WHERE id = ?", (oid,)).fetchone())

    def test_limite_cheio_espera_avisa_e_publica_quando_abre(self) -> None:
        self.meta.usadas = self.meta.total = 50
        oid = self.ordem("cheio")
        self.rodar()
        status, detalhe = self.situacao(oid)
        self.assertEqual(status, "intencao")
        self.assertIn("50 publicações em 24 horas", detalhe)
        self.assertEqual(self.meta.quantas("/media"), 0, "nem prepara a mídia")
        self.assertIn("@cafe.aurora chegou ao limite de publicações do Instagram. 1 post espera a vez.", self.avisos()[0])
        self.meta.usadas = 49
        self.relogio.advance(11 * 60)
        self.rodar()
        self.assertEqual(self.situacao(oid)[0], "publicada")
        self.assertEqual(self.avisos(), [])

    def test_passou_de_duas_horas_pede_decisao_em_vez_de_publicar_tarde(self) -> None:
        self.meta.usadas = self.meta.total = 100
        oid = self.ordem("tarde")
        for _ in range(14):
            self.rodar()
            self.relogio.advance(600)
        self.meta.usadas = 0
        self.rodar()
        self.assertEqual(self.situacao(oid)[0], "atrasado_decisao")
        self.assertEqual(self.meta.quantas("/media_publish"), 0)

    def test_sem_resposta_sobre_o_limite_nao_trava_o_post(self) -> None:
        original = self.meta.__class__.__call__
        for resposta in ((500, b"{}"), (200, b'{"data": []}'), (400, b'{"error": {"code": 100}}'), requests.Timeout()):
            def sem_limite(metodo, url, **kw):
                if url.endswith("/content_publishing_limit"):
                    if isinstance(resposta, Exception):
                        raise resposta
                    return resposta
                return original(self.meta, metodo, url, **kw)

            with self.subTest(str(resposta)):
                cliente = MetaInstagramClient(transport=sem_limite, clock=self.relogio)
                self.assertIsNone(MetaInstagramPublicador(self.cfg, client=cliente)._exigir_vaga_no_limite("graph.instagram.com", "123", TOKEN_IG))


if __name__ == "__main__":
    unittest.main()
