import json
import unittest
from urllib.parse import urlsplit,parse_qs
from app.ads_cobranca import ler_resumo_brl, rotulo_reais, CobrancaInvalida
from app.meta_ads_api import MetaAdsAPI

class TestCobranca(unittest.TestCase):
    def test_leitura_exclusiva_sem_cartao_e_sem_inventar_zeros(self):
        calls = []
        def transport(m, url, h, body, t):
            calls.append((m, url, body))
            return 200, json.dumps(dict(id="act_314159",currency="BRL",balance="0",amount_spent="123456")).encode()
        ret = MetaAdsAPI("fixture-local", "act_314159", transport).cobranca()
        self.assertEqual(ret,dict(balance=0, amount_spent=123456, spend_cap=None))
        self.assertEqual([rotulo_reais(n) for n in (ret["balance"],ret["amount_spent"],None,-99)],
                         ["R$ 0,00","R$ 1.234,56","Não informado pela Meta","−R$ 0,99"])
        self.assertEqual(len(calls),1)
        m,url,b = calls[0]
        self.assertEqual((m,b),("GET",None))
        self.assertTrue(urlsplit(url).path.endswith("/act_314159"))
        self.assertEqual(parse_qs(urlsplit(url).query)["fields"],["id,currency,balance,amount_spent,spend_cap"])
    def test_nao_mostra_dados_sem_prova_de_conta_moeda_e_unidade(self):
        base = dict(id="act_314159", currency="BRL", balance="0")
        for inc in [dict(id="act_271828"),dict(currency="USD"),dict(balance="12.50"),dict(balance=True),dict(balance=None)]:
            with self.subTest(inc=inc), self.assertRaises(CobrancaInvalida):
                ler_resumo_brl({**base,**inc},"act_314159")
