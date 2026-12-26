import unittest

from app.ads_ativos import CatalogoInvalido, paginas_promoviveis

from app import meta_ads_api

meta_ads_api._dormir = lambda _s: None  # releitura da Meta sem espera real nos testes


class TestPaginasAnunciaveis(unittest.TestCase):
    def test_todas_as_paginas_do_edge_sem_repassar_url_token_ou_campos_remotos(self):
        chamadas = []
        def get(path,params):
            chamadas.append((path,params))
            if "after" in params:
                return {"data":[{"id":"123456","name":"Primeiro"}]}
            return {"data":[{"id":"887766","name":"Outro","instagram_business_account":{"id":"887700"}}],
                    "paging":{"cursors":{"after":"segunda"},"next":"https://example.invalid/nao-usar"}}
        items=paginas_promoviveis(get,"act_100000",incluir_instagram=True)
        self.assertEqual([i["pagina_id"] for i in items],["887766","123456"])
        self.assertEqual(items[0]["instagram_id"],"887700")
        self.assertEqual([p for p,_ in chamadas],["act_100000/promote_pages"]*2)
        self.assertEqual(chamadas[-1][1]["after"],"segunda")
        self.assertNotIn("access_token",chamadas[-1][1])

    def test_resposta_incompleta_nao_atesta_vinculo(self):
        for resp in [{},{"data":None},{"data":[{"id":"xx"}]},{"data":[], "paging":{"next":"https://example.invalid/b"}}]:
            with self.subTest(resp=resp), self.assertRaises(CatalogoInvalido):
                paginas_promoviveis(lambda *a:resp, "act_100000")


class TestContaNovaCandidatos(unittest.TestCase):
    """Fluxo oficial em conta nova sem histórico. Não cria campanha em nenhum caminho."""
    def setUp(self):
        from app.meta_ads_api import MetaAdsAPI
        self.api = MetaAdsAPI("cred-sintetica-apenas-para-teste", "act_100000")
        self.rotas = []
        self.resps = {
            "act_100000/promote_pages": {"data":[]},
            "act_100000": {"id":"act_100000","account_status":1,"timezone_name":"America/Sao_Paulo","currency":"BRL"},
            "me/adaccounts": {"data":[{"id":"act_100000"}]},
            "me/accounts": {"data":[{"id":"111111","name":"Alfa","tasks":["ANALYZE","ADVERTISE"]},
                                    {"id":"222222","name":"Beta","tasks":["ANALYZE"]}]},
            "act_100000/generatepreviews": {"data":[{"body":"<iframe>prévia simulada; não renderizada</iframe>"}]},
            "111111": {"id":"111111","instagram_business_account":{"id":"333333","username":"alfa"}},
        }
        def get(m, edge, *, params=None, **kw):
            self.assertEqual(m,"GET")  # nunca criar campanha, anúncio, criativo nem transacionar
            self.assertFalse(kw.get("mutacao")); self.rotas.append((edge,dict(params or [])))
            ret=self.resps[edge]
            if isinstance(ret,Exception): raise ret
            return ret
        self.api._executar = get

    def test_conta_exclusiva_tarefa_de_anuncios_e_previa_na_conta_exata(self):
        import json
        from app.ads_painel_conta import confirmar_pagina_conta
        from unittest.mock import patch
        with patch("app.ads_painel_conta.cliente_conta",return_value=self.api):
            r = confirmar_pagina_conta(None,None,"dona","111111")
        self.assertEqual((r["pagina_id"],r["instagram_id"]),("111111","333333"))
        self.assertNotIn("body", r)
        _,payload=next(x for x in self.rotas if x[0].endswith("/generatepreviews"))
        self.assertEqual(json.loads(payload["creative"])["object_story_spec"]["page_id"],"111111")
        self.assertTrue(all("access_token" not in p.get("fields","") for _,p in self.rotas))

    def test_nao_admite_pagina_visivel_ou_analista_nem_conta_de_outra_carteira(self):
        from app.ads_painel_conta import confirmar_pagina_conta
        from app.anuncios_meta import AnuncioAcessoNegadoErro
        from unittest.mock import patch
        with patch("app.ads_painel_conta.cliente_conta",return_value=self.api):
            for pid in ("222222","999999"):
                with self.assertRaises(AnuncioAcessoNegadoErro):
                    confirmar_pagina_conta(None,None,"dona",pid)
        self.assertFalse(any(p.endswith("/generatepreviews") for p,_ in self.rotas))
        for contas in ([],[{"id":"act_777777"}],[{"id":"act_100000"},{"id":"act_777777"}]):
            self.rotas.clear();self.resps["me/adaccounts"]={"data":contas}
            self.assertEqual(self.api.paginas_anunciaveis(),[])
            self.assertFalse(any(p=="me/accounts" for p,_ in self.rotas))

    def test_nao_liga_quando_previa_ou_identidade_diverge_ou_atribuicao_ambigua(self):
        from app.ads_painel_conta import confirmar_pagina_conta
        from app.anuncios_meta import AnuncioMetaErro
        from unittest.mock import patch
        falhas=[("act_100000/generatepreviews",{"data":[]}),
                ("act_100000/generatepreviews",{"data":[{"body":" "}]}),
                ("111111",{"id":"222222","instagram_business_account":{"id":"333333"}}),
                ("me/accounts",{"data":[{"id":"111111","tasks":["ADVERTISE"]},{"id":"111111","tasks":["ANALYZE"]}]})]
        with patch("app.ads_painel_conta.cliente_conta",return_value=self.api):
            for k,bad in falhas:
                with self.subTest(edge=k):
                    old=self.resps[k];self.resps[k]=bad
                    with self.assertRaises(AnuncioMetaErro): confirmar_pagina_conta(None,None,"dona","111111")
                    self.resps[k]=old

    def test_limite_do_instagram_opcional_nao_concede_ig_e_limite_na_previa_nao_concede_facebook(self):
        from app.ads_painel_conta import confirmar_pagina_conta
        from app.anuncios_meta import AnuncioMetaErro
        from app.meta_ads_api import ErroMetaAds
        from unittest.mock import patch
        limite=ErroMetaAds("Limite temporário.",codigo_http=400,codigo_meta=80002)
        with patch("app.ads_painel_conta.cliente_conta",return_value=self.api):
            self.resps["111111"]=limite
            r=confirmar_pagina_conta(None,None,"dona","111111")
            self.assertEqual(r["pagina_id"],"111111");self.assertEqual(r["instagram_id"],"")
            self.assertTrue(r["instagram_pendente"])
            self.assertEqual(sum(edge=="111111" for edge,_ in self.rotas),1)
            self.resps["act_100000/generatepreviews"]=limite
            with self.assertRaises(AnuncioMetaErro): confirmar_pagina_conta(None,None,"dona","111111")

    def test_readback_rejeita_posicionamento_automatico_ou_ig_quando_apenas_facebook_foi_confirmado(self):
        from app.meta_ads_api import _validar_targeting_readback
        args=dict(paises_esperados=["BR"],idade_min=18,idade_max=65,somente_facebook=True)
        base={"geo_locations":{"countries":["BR"]},"age_min":18,"age_max":65,
              "targeting_automation":{"advantage_audience":0}}
        for pp in (None, [], ["instagram"], ["facebook","instagram"], ["facebook","audience_network"]):
            with self.subTest(plataformas=pp):
                self.assertTrue(_validar_targeting_readback(dict(base,publisher_platforms=pp),**args))
        self.assertFalse(_validar_targeting_readback(dict(base,publisher_platforms=["facebook"]),**args))

    def test_paginacao_malformada_nunca_comprova_conta_exclusiva_ou_lista_de_paginas(self):
        from app.meta_ads_api import ErroMetaAds
        for edge in ("me/adaccounts","me/accounts"):
            for forma in (None,False,[], "truncado", {"next":[]}, {"cursors":"truncados"}):
                with self.subTest(edge=edge,paginacao=forma):
                    original=self.resps[edge];self.resps[edge]=dict(original,paging=forma)
                    with self.assertRaises(ErroMetaAds): self.api.paginas_anunciaveis()
                    self.resps[edge]=original
        self.assertFalse(any(p.endswith("/generatepreviews") for p,_ in self.rotas))
