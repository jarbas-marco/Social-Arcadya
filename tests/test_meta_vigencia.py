"""Regressões com bancos temporários e respostas sintéticas: nunca acessa Meta real."""
import json
import unittest

from app.atribuicao_midia import AtribuicaoErro, atribuir_campanha_meta, consultar_midia_efetiva_marca
from app.auth import SessaoAtiva
from app.conectores import (ConectorConflitoErro, ConectorErro, HttpRespConector, registrar_conector,
                            remover_conector, sincronizar_conector, sincronizar_conectores_pendentes)
from app.db import connect, init_db
from app.trafego import TrafegoErro, importar_trafego
from tests import test_meta_conta_central_produtos as suporte


class TestVigenciaMeta(unittest.TestCase):
    def setUp(self):
        self.f = f = suporte.TestMetaContaCentralProdutos()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.dona = f.marca_dona["slug"]
        self.mid = int(f.marca_dona["id"])
        self.act = f.act_central
        self.outro = "act_6543210099"
        self.cid = f._registrar_conector_meta_dona()
        self.ini, self.fim = "2026-11-18", "2026-11-22"
        self.admin = SessaoAtiva("fixture", 1, "admin_all", "Teste", "aprovador", "fixture",
                                 (self.mid, f.marca_p1["id"], f.marca_p2["id"]), int(f.clock())+900)

    def consultar(self, visao="produto", plataforma=None):
        return consultar_midia_efetiva_marca(self.f.cfg.db_path, marca_id=self.mid, inicio=self.ini,
                                              fim=self.fim, visao_midia=visao, plataforma=plataforma)

    def saldo(self, **kwargs):
        return sum(r["investimento_centavos"] for r in self.consultar(**kwargs)) / 100

    def importar(self, linhas, plat="meta_ads", dona=None):
        return importar_trafego(self.f.cfg, marca_slug=dona or self.dona, tipo="midia_paga", plataforma=plat,
                                arquivo_bytes=json.dumps({"rows":linhas}, sort_keys=True).encode(), clock=self.f.clock)

    def linha(self, conta, valor, dia="2026-11-20"):
        return {"conta_id":conta, "campanha_id":"11122334", "campanha":"Campanha exemplo", "data":dia,
                "investimento":valor, "impressoes":400, "cliques":1}

    def nativa(self, valor, dia="2026-11-20"):
        return {"date_start":dia, "campaign_id":"11122334", "campaign_name":"Campanha exemplo", "spend":str(valor)}

    def sync(self, rows=None):
        if rows is not None:
            self.f._set_meta_rows(rows)
        return sincronizar_conector(self.f.cfg, marca_slug=self.dona, conector_id=self.cid, inicio=self.ini,
                                    fim=self.fim, transport=self.f.transport, clock=self.f.clock)

    def test_revisoes_sao_por_conta_e_dia_e_snapshot_vazio_e_autoritativo(self):
        self.importar([self.linha(self.outro,70)])
        a = self.sync([self.nativa(30)])
        self.assertEqual(self.saldo(),100)
        b = self.sync([self.nativa(40)])
        self.assertNotEqual(a["recibo"],b["recibo"])
        self.assertEqual(self.saldo(),110)
        a2 = self.sync([self.nativa(30)])
        self.assertEqual(a2["recibo"],a["recibo"])
        self.assertTrue(a2["idempotente"])
        self.assertEqual(self.saldo(),100)
        self.sync([self.nativa(19, "2026-11-19"), self.nativa(30)])
        self.sync([self.nativa(30)])
        self.assertEqual(self.saldo(),100)  # Dia 19 desapareceu, a segunda conta não.
        vazio = self.sync([])
        self.assertEqual(self.saldo(),70)
        self.assertEqual(self.sync([])["recibo"],vazio["recibo"])
        self.assertEqual(self.saldo(),70)
        with connect(self.f.cfg.db_path) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM trafego_meta_vigencia WHERE conta_id=?",
                                       (self.act,)).fetchone()[0],5)
        self.assertIn(self.ini+"_"+self.fim, vazio["recibo"])

    def test_historico_bloqueia_reconexao_e_importacao_em_outra_marca(self):
        self.sync([self.nativa(30)])
        self.assertTrue(remover_conector(self.f.cfg.db_path, marca_id=self.mid, conector_id=self.cid))
        with self.assertRaises(ConectorConflitoErro):
            registrar_conector(self.f.cfg, marca_id=self.f.marca_p1["id"], provedor="meta_ads", nome="Duplicado",
                                identificador_externo=self.act[4:], modo_auth="token_sistema",
                                segredo_payload={"access_token":self.f.meta_token}, clock=self.f.clock)
        with self.assertRaises(TrafegoErro):
            self.importar([self.linha(self.act,30)], dona=self.f.marca_p1["slug"])
        self.assertEqual(self.saldo(),30)
        self.assertGreater(self.f._registrar_conector_meta_dona(), 0)
        self.assertEqual(self.saldo(), 30)

    def test_duplicatas_ativas_legadas_bloqueiam_ambos_antes_da_rede(self):
        with connect(self.f.cfg.db_path) as c:
            c.execute("DROP INDEX idx_conectores_meta_ads_conta_unica")
            c.execute("""INSERT INTO conectores_integracao(marca_id,provedor,nome,identificador_externo,modo_auth,
                      credencial_cifrada,criado_em,atualizado_em,auto_sync) SELECT ?,provedor,nome,?,modo_auth,
                      credencial_cifrada,criado_em,atualizado_em,1 FROM conectores_integracao WHERE id=?""",
                      (self.f.marca_p1["id"],self.act[4:],self.cid))
            c.execute("UPDATE conectores_integracao SET auto_sync=1 WHERE id=?", (self.cid,))
        init_db(self.f.cfg.db_path)
        r = sincronizar_conectores_pendentes(self.f.cfg, apenas_auto=True, transport=self.f.transport, clock=self.f.clock)
        self.assertEqual(r["sincronizados"],[])
        self.assertEqual(len(r["erros"]),2)
        self.assertEqual(self.f.meta_calls,[])
        self.assertEqual(self.saldo(),0)

    def test_paginacao_sobreposta_confirmacao_atomica_e_resposta_incompleta(self):
        def instalar(segundo):
            def transporte(method,url,headers,body,timeout):
                pacote = {"data":[segundo]} if "after=" in url else {
                    "data":[self.nativa(18)], "paging":{"next":f"https://graph.facebook.com/v25.0/{self.act}/insights?after=pg2"}}
                return HttpRespConector(200,json.dumps(pacote).encode(),{})
            self.f.meta_handler=transporte
        instalar(self.nativa(18))
        recibo=self.sync()["recibo"]
        self.assertEqual(self.saldo(),18)
        instalar(self.nativa(34))
        with self.assertRaisesRegex(ConectorErro,"divergentes"):
            self.sync()
        for pacote in ({}, {"data":None},{"data":[1]},{"data":[{"date_start":self.ini}]},
                       {"data":[{"campaign_id":"123"}]},{"data":[self.nativa(1,"2026-09-01")]}):
            with self.subTest(pacote=pacote):
                self.f.meta_handler=lambda *_,p=pacote:HttpRespConector(200,json.dumps(p).encode(),{})
                with self.assertRaises(ConectorErro):
                    self.sync()
        self.assertEqual(self.saldo(),18)
        with connect(self.f.cfg.db_path) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM trafego_revisoes").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT ultimo_recibo FROM conectores_integracao WHERE id=?",
                                       (self.cid,)).fetchone()[0],recibo)

    def test_sem_ids_nativos_nao_atribui_por_nome_mas_preserva_o_gasto(self):
        r1=self.linha(self.act,22);del r1["campanha_id"]
        r2=self.linha("Nome da conta",17)
        self.importar([r1,r2])
        self.assertEqual(self.saldo(),39)
        self.f._login(self.f.client,"admin_all","SenhaAdminAll!2026")
        url=f"/trafego?marca={self.dona}&inicio={self.ini}&fim={self.fim}&visao_midia=consolidado"
        j=self.f.client.get(url.replace("/trafego?","/api/trafego/painel?"),headers=self.f.hdrs).get_json()
        camps=j["conta_central"]["campanhas_atribuicao"]
        self.assertEqual(len(camps),2)
        self.assertTrue(all(not c["pode_classificar"] for c in camps))
        self.assertIn("ID da Meta indisponível",self.f.client.get(url,headers=self.f.hdrs).get_data(as_text=True))
        for c in camps:
            with self.assertRaises(AtribuicaoErro):
                atribuir_campanha_meta(self.f.cfg,self.admin,marca_origem_slug=self.dona, conta_id=c["conta_id"],
                                        campanha_id=c["campanha_id"],marca_destino_slug=self.f.marca_p1["slug"])

    def test_visao_central_so_meta_sem_mesclar_plataformas(self):
        self.importar([self.linha(self.act,60)])
        self.importar([self.linha(self.outro,60)])
        self.assertEqual(self.saldo(),120)
        self.importar([self.linha("google",41)],plat="google_ads")
        self.assertEqual(self.saldo(),161)
        for visao in ("consolidado","nao_classificadas"):
            self.assertEqual(self.saldo(visao=visao),120)
            self.assertEqual(self.saldo(visao=visao,plataforma="google_ads"),0)
