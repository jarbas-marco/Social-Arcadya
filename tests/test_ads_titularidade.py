"""Regressão: uma origem por anunciante, projetada também no CSV/portfólio."""
import json
import unittest

from app import anuncios_canais as ads
from app.atribuicao_midia import consultar_midia_efetiva_marca, consultar_midia_efetiva_portfolio
from app.conectores import ConectorConflitoErro, registrar_conector, remover_conector, sincronizar_conector
from app.db import connect, init_db
from app.trafego import importar_trafego, TrafegoErro
from tests import test_anuncios_canais as fx


class TitularidadeTest(unittest.TestCase):
    def setUp(self):
        self.f = fx.TestAnunciosCanais()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)

    def vincular(self, prov, conta, marca):
        return registrar_conector(self.f.cfg, marca_id=marca, provedor=prov, nome="Leitura de teste",
            identificador_externo=conta, modo_auth="oauth2" if prov=="google_ads" else "token_sistema",
            segredo_payload={"client_id":"app-sintetico", "client_secret":"cliente-de-teste",
                "refresh_token":"token-de-leitura-sintetico"} if prov=="google_ads" else
                {"access_token":"leitura-tiktok-ficticia"})

    def importar(self, prov, conta, slug):
        return importar_trafego(self.f.cfg, marca_slug=slug, tipo="midia_paga", plataforma=prov,
            arquivo_bytes=json.dumps([{"date":"2026-12-01","account_id":conta,"campaign_id":"456789",
                "campaign_name":"Sintetica","spend":"15.75"}]).encode())

    def test_central_rejeita_conector_de_outra_marca_mesmo_antes_da_gestao(self):
        f=self.f
        for prov, conta, alternativa in (("google_ads",f.google_conta,"123-456-7890"),
                                       ("tiktok_ads",f.tiktok_conta,f.tiktok_conta)):
            with self.subTest(prov=prov):
                with self.assertRaises(ConectorConflitoErro):
                    self.vincular(prov,conta,f.m_alfa["id"])
                f._conectar_e_testar(prov)
                self.vincular(prov,conta,f.m_dona["id"])
                with self.assertRaises(ConectorConflitoErro):
                    self.vincular(prov,alternativa,f.m_beta["id"])
                with self.assertRaises(TrafegoErro):
                    self.importar(prov,alternativa,"produto-alfa")
                self.importar(prov,conta,"minha-marca")

    def test_outra_conta_de_relatorio_nao_se_apropria_da_gestao_central(self):
        f=self.f
        self.vincular("google_ads","9988765443",f.m_beta["id"])
        f._conectar_e_testar("google_ads")
        sess=f._sessao("admin_tec","SenhaAdminSegura!2026")
        a=ads.obter_configuracao_canal_publica(f.cfg,sess,canal="google_ads",marca_slug="minha-marca")
        b=ads.obter_configuracao_canal_publica(f.cfg,sess,canal="google_ads",marca_slug="produto-beta")
        self.assertEqual((a["marca_slug"],a["conta_id"]),("minha-marca",f.google_conta))
        self.assertFalse(b["eh_dona_conta_central"])
        self.assertNotIn(f.google_conta,json.dumps(b))

    def test_remocao_nao_transfere_e_portfolio_soma_uma_vez(self):
        f=self.f
        for prov, conta in (("google_ads","9988765443"),("tiktok_ads","7654400101200")):
            with self.subTest(prov=prov):
                c=self.vincular(prov,conta,f.m_alfa["id"])
                self.assertTrue(remover_conector(f.cfg.db_path,marca_id=f.m_alfa["id"],conector_id=c["id"]))
                with self.assertRaises(ConectorConflitoErro):
                    self.vincular(prov,conta,f.m_beta["id"])
                self.importar(prov,conta,"produto-alfa")
                self.importar(prov,conta,"produto-alfa")
                rows,_=consultar_midia_efetiva_portfolio(f.cfg.db_path,marca_ids=[f.m_alfa["id"],f.m_beta["id"]],
                    inicio="2026-12-01",fim="2026-12-01",plataforma=prov)
                self.assertEqual(set(rows),{f.m_alfa["id"]})
                self.assertEqual(sum(r["investimento_centavos"] for r in rows[f.m_alfa["id"]]),1575)

    def test_migracao_quarentena_historicos_conflitantes_e_recusa_sync_antes_da_rede(self):
        f=self.f; prov="google_ads"
        ca=self.vincular(prov,"9988765443",f.m_alfa["id"])
        cb=self.vincular(prov,"9988765444",f.m_beta["id"])
        self.importar(prov,"9988765443","produto-alfa")
        self.importar(prov,"9988765444","produto-beta")
        with connect(f.cfg.db_path) as conn:
            conn.execute("UPDATE conectores_integracao SET identificador_externo='998-876-5443' WHERE id=?",(cb["id"],))
            conn.execute("UPDATE trafego_midia_diaria SET conta_id=? WHERE marca_id=?",("998\t876-5443",f.m_beta["id"]))
            conn.execute("DELETE FROM trafego_canais_titulares")
            conn.execute("DROP INDEX idx_titular_canais_historico_v1")
        init_db(f.cfg.db_path); init_db(f.cfg.db_path)
        for m,c in [(f.m_alfa,ca),(f.m_beta,cb)]:
            with self.assertRaises(ConectorConflitoErro):
                sincronizar_conector(f.cfg,marca_slug=m["slug"],conector_id=c["id"],
                    transport=lambda *a,**k: self.fail("sem rede em conflito"))
            self.assertEqual(consultar_midia_efetiva_marca(f.cfg.db_path,marca_id=m["id"],
                inicio="2026-12-01",fim="2026-12-01",plataforma=prov),[])
        dados,_=consultar_midia_efetiva_portfolio(f.cfg.db_path,marca_ids=[f.m_alfa["id"],f.m_beta["id"]],
            inicio="2026-12-01",fim="2026-12-01",plataforma=prov)
        self.assertFalse(dados)

    def test_projecao_produto_remove_recibos_e_identidade_aninhados(self):
        f=self.f; prov="google_ads"; agora=lambda: fx.CLOCK_BASE
        f._conectar_e_testar(prov)
        editor=f._sessao("editor_alfa","SenhaEditorSegura!2026")
        admin=f._sessao("admin_tec","SenhaAdminSegura!2026")
        r=ads.criar_rascunho_canal(f.cfg,editor,canal=prov,marca_slug="produto-alfa",nome="Teste de escopo",
            url_destino="https://alfa.exemplo.com.br/lp",teto_centavos=12000,
            inicio="2026-12-15T00:00:00-03:00",fim="2026-12-22T23:59:59-03:00",
            detalhes=fx._detalhes_google_ok(),clock=agora)
        privado={"status":"PAUSED","ok":True,"conta_id":f.google_conta,
            "estado":{"filhos":[{"resource_name":"customers/"+f.google_conta}]},"status_grupo":{"interno":f.google_conta}}
        with connect(f.cfg.db_path) as conn:
            conn.execute("UPDATE ads_canais_campanhas SET ultimo_estado_remoto_json=? WHERE id=?",
                         (json.dumps(privado),r["campanha_id"]))
        ler=lambda sessao: ads.obter_detalhe_campanha_canal(f.cfg,sessao,canal=prov,campanha_id=r["campanha_id"],clock=agora)
        # A página do produto não amplia o escopo nem para o administrador da central.
        self.assertNotIn(f.google_conta,json.dumps(ler(admin)["ultimo_estado_remoto"]))
        prod=ler(editor)
        self.assertEqual(prod["ultimo_estado_remoto"],{"status":"PAUSED","ok":True})
        self.assertNotIn(f.google_conta,json.dumps(prod))
