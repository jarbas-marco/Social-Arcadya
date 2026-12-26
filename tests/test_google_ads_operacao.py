"""Testes offline (sem rede) do adaptador Google Ads Search responsiva (v26)."""
from __future__ import annotations

import copy
import datetime as dt
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import requests

from app.conectores import (
    GOOGLE_ADS_API_BASE_URL,
    GOOGLE_ADS_API_VERSION,
    GOOGLE_TOKEN_URI,
    HttpRespConector,
)
from app.google_ads_operacao import (
    ErroGoogleAds,
    GoogleAdsOperacao,
    _validar_url_oficial,
    normalizar_conta_id_google_ads,
    sanitizar_erro_google_ads,
)


_SYN_CLIENT_SECRET = "GOCSPX-" + ("s" * 16)
_SYN_REFRESH_TOKEN = "1//" + ("r" * 18)
_SYN_DEV_TOKEN = "DEV" + ("0" * 14)
_SYN_ACCESS_TOKEN = "ya29." + ("a" * 16)


def _cred_valida(**extras):
    base = {
        "client_id": "1234567890-app.apps.googleusercontent.com",
        "client_secret": _SYN_CLIENT_SECRET,
        "refresh_token": _SYN_REFRESH_TOKEN,
        "modo_acesso": "escrita",
    }
    base.update(extras)
    return base


def _spec_valido(**overrides):
    detalhes = {
        "formato": "search_responsiva",
        "revisao_id": "rev-20261210-001",
        "grupo_nome": "Aurora Busca Principal",
        "estrategia_lance": "maximizar_cliques",
        "cpc_max_centavos": 250,
        "rede_parceiros_pesquisa": False,
        "locais_geo_ids": ["2076"],
        "idiomas_ids": ["1014"],
        "palavras_chave": [
            {"texto": "cafe especial em graos", "correspondencia": "EXACT"},
            {"texto": "como moer cafe em casa", "correspondencia": "PHRASE"},
        ],
        "palavras_negativas": [
            {"texto": "gratis", "correspondencia": "EXACT"},
        ],
        "anuncio": {
            "titulos": [
                {"texto": "Cafe Fresco em Graos", "fixar": "HEADLINE_1"},
                "Moa na Hora em Casa",
                "Teste o Café Aurora Hoje",
            ],
            "descricoes": [
                {"texto": "Sincronize tarefas e compromissos da família sem ruído.", "fixar": "DESCRIPTION_1"},
                "Comece agora e mantenha casa, contas e agenda sob controle.",
            ],
            "caminho1": "agenda",
            "caminho2": "assinatura",
        },
        "politica_ue": False,
        "orcamento_tipo": "total",
    }
    spec = {
        "marca": "cafe-aurora",
        "nome": "Aurora Busca Institucional Dez26",
        "url": "https://aurora.exemplo.com.br/assinar",
        "inicio": "2026-12-15T00:00:00-03:00",
        "fim": "2026-12-29T23:59:59-03:00",
        "teto_centavos": 50000,
        "detalhes": detalhes,
    }
    for k, v in overrides.items():
        if k == "detalhes" and isinstance(v, dict):
            spec["detalhes"] = {**detalhes, **v}
        else:
            spec[k] = v
    return spec


class FakeGoogleAdsServer:
    """Servidor sintético em memória para simular a Google Ads API v26 sem rede."""

    def __init__(self, conta_id: str = "1234567890") -> None:
        self.conta_id = conta_id
        self.customer = {
            "id": conta_id,
            "resourceName": f"customers/{conta_id}",
            "descriptiveName": "Minha marca Aurora Ads",
            "currencyCode": "BRL",
            "timeZone": "America/Sao_Paulo",
            "status": "ENABLED",
            "manager": False,
            "testAccount": False,
        }
        self.next_id = 5000
        self.budgets: dict[str, dict] = {}
        self.campaigns: dict[str, dict] = {}
        self.campaign_criteria: dict[str, dict] = {}
        self.ad_groups: dict[str, dict] = {}
        self.ad_group_criteria: dict[str, dict] = {}
        self.ad_group_ads: dict[str, dict] = {}
        self.metrics_rows: list[dict] = []
        self.calls: list[dict] = []
        self.mutate_calls: list[dict] = []
        self.forced_mutate_response: HttpRespConector | Exception | None = None
        self.forced_token_response: HttpRespConector | None = None
        self.ignore_status_update: bool = False
        self.search_queries: list[str] = []
        self.search_hook = None
        self.mutate_hook = None

    def _alloc(self) -> str:
        self.next_id += 1
        return str(self.next_id)

    def transport(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpRespConector:
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body, "timeout": timeout})

        if url == GOOGLE_TOKEN_URI:
            if self.forced_token_response is not None:
                return self.forced_token_response
            form = parse_qs((body or b"").decode("utf-8"))
            assert form.get("grant_type") == ["refresh_token"]
            return HttpRespConector(
                200,
                json.dumps({"access_token": _SYN_ACCESS_TOKEN, "expires_in": 3600}).encode("utf-8"),
                {"content-type": "application/json"},
            )

        assert url.startswith(f"{GOOGLE_ADS_API_BASE_URL}/customers/{self.conta_id}/googleAds:"), f"URL fora da versão pinada: {url}"
        assert headers.get("Authorization") == f"Bearer {_SYN_ACCESS_TOKEN}"
        assert all(k.lower() != "developer-token" for k in headers), f"Header developer-token não deve ser enviado: {headers}"

        payload = json.loads((body or b"{}").decode("utf-8"))
        if url.endswith(":mutate"):
            self.mutate_calls.append(payload)
            if self.mutate_hook is not None:
                hook_res = self.mutate_hook(payload)
                if hook_res is not None:
                    if isinstance(hook_res, Exception):
                        raise hook_res
                    return hook_res
            if self.forced_mutate_response is not None:
                if isinstance(self.forced_mutate_response, Exception):
                    raise self.forced_mutate_response
                return self.forced_mutate_response
            return self._handle_mutate(payload)

        if url.endswith(":searchStream"):
            query = str(payload.get("query") or "")
            self.search_queries.append(query)
            if self.search_hook is not None:
                hook_res = self.search_hook(query)
                if hook_res is not None:
                    if isinstance(hook_res, Exception):
                        raise hook_res
                    return hook_res
            return self._handle_search(query)

        raise AssertionError(f"Endpoint não esperado: {url}")

    def _handle_mutate(self, payload: dict) -> HttpRespConector:
        ops = payload.get("mutateOperations") or []
        validate_only = bool(payload.get("validateOnly", False))
        assert payload.get("partialFailure") is False

        if validate_only:
            return HttpRespConector(200, json.dumps({}).encode("utf-8"), {"content-type": "application/json"})

        tmp_map: dict[str, str] = {}
        responses: list[dict] = []

        for op in ops:
            if "campaignBudgetOperation" in op:
                obj = copy.deepcopy(op["campaignBudgetOperation"]["create"])
                bid = self._alloc()
                rn = f"customers/{self.conta_id}/campaignBudgets/{bid}"
                if obj.get("resourceName"):
                    tmp_map[obj["resourceName"]] = rn
                obj["id"] = bid
                obj["resourceName"] = rn
                obj["status"] = "ENABLED"
                self.budgets[rn] = obj
                responses.append({"campaignBudgetResult": {"resourceName": rn}})

            elif "campaignOperation" in op:
                cop = op["campaignOperation"]
                if "create" in cop:
                    obj = copy.deepcopy(cop["create"])
                    cid = self._alloc()
                    rn = f"customers/{self.conta_id}/campaigns/{cid}"
                    if obj.get("resourceName"):
                        tmp_map[obj["resourceName"]] = rn
                    obj["campaignBudget"] = tmp_map.get(obj["campaignBudget"], obj["campaignBudget"])
                    obj["id"] = cid
                    obj["resourceName"] = rn
                    obj["servingStatus"] = "SERVING"
                    if "manualCpc" in obj:
                        obj["biddingStrategyType"] = "MANUAL_CPC"
                    elif "targetSpend" in obj:
                        obj["biddingStrategyType"] = "TARGET_SPEND"
                    elif "maximizeConversions" in obj:
                        obj["biddingStrategyType"] = "MAXIMIZE_CONVERSIONS"
                    else:
                        raise AssertionError(f"Estratégia de lance não oficial na v26: {list(obj.keys())}")
                    self.campaigns[cid] = obj
                    responses.append({"campaignResult": {"resourceName": rn}})
                elif "update" in cop:
                    upd = cop["update"]
                    rn = upd["resourceName"]
                    cid = rn.rsplit("/", 1)[-1]
                    if not self.ignore_status_update and cid in self.campaigns and "status" in upd:
                        self.campaigns[cid]["status"] = upd["status"]
                    responses.append({"campaignResult": {"resourceName": rn}})

            elif "campaignCriterionOperation" in op:
                obj = copy.deepcopy(op["campaignCriterionOperation"]["create"])
                camp_rn = tmp_map.get(obj["campaign"], obj["campaign"])
                camp_id = camp_rn.rsplit("/", 1)[-1]
                crit_id = self._alloc()
                rn = f"customers/{self.conta_id}/campaignCriteria/{camp_id}~{crit_id}"
                obj["campaign"] = camp_rn
                obj["campaignId"] = camp_id
                obj["criterionId"] = crit_id
                obj["resourceName"] = rn
                obj["status"] = "ENABLED"
                self.campaign_criteria[rn] = obj
                responses.append({"campaignCriterionResult": {"resourceName": rn}})

            elif "adGroupOperation" in op:
                agop = op["adGroupOperation"]
                if "create" in agop:
                    obj = copy.deepcopy(agop["create"])
                    camp_rn = tmp_map.get(obj["campaign"], obj["campaign"])
                    camp_id = camp_rn.rsplit("/", 1)[-1]
                    agid = self._alloc()
                    rn = f"customers/{self.conta_id}/adGroups/{agid}"
                    if obj.get("resourceName"):
                        tmp_map[obj["resourceName"]] = rn
                    obj["id"] = agid
                    obj["resourceName"] = rn
                    obj["campaign"] = camp_rn
                    obj["campaignId"] = camp_id
                    self.ad_groups[rn] = obj
                    responses.append({"adGroupResult": {"resourceName": rn}})
                elif "update" in agop:
                    upd = agop["update"]
                    rn = upd["resourceName"]
                    if not self.ignore_status_update and rn in self.ad_groups and "status" in upd:
                        self.ad_groups[rn]["status"] = upd["status"]
                    responses.append({"adGroupResult": {"resourceName": rn}})

            elif "adGroupCriterionOperation" in op:
                obj = copy.deepcopy(op["adGroupCriterionOperation"]["create"])
                ag_rn = tmp_map.get(obj["adGroup"], obj["adGroup"])
                ag_id = ag_rn.rsplit("/", 1)[-1]
                camp_id = self.ad_groups[ag_rn]["campaignId"]
                crit_id = self._alloc()
                rn = f"customers/{self.conta_id}/adGroupCriteria/{ag_id}~{crit_id}"
                obj["adGroup"] = ag_rn
                obj["campaignId"] = camp_id
                obj["criterionId"] = crit_id
                obj["resourceName"] = rn
                obj["negative"] = bool(obj.get("negative", False))
                self.ad_group_criteria[rn] = obj
                responses.append({"adGroupCriterionResult": {"resourceName": rn}})

            elif "adGroupAdOperation" in op:
                agaop = op["adGroupAdOperation"]
                if "create" in agaop:
                    obj = copy.deepcopy(agaop["create"])
                    ag_rn = tmp_map.get(obj["adGroup"], obj["adGroup"])
                    ag_id = ag_rn.rsplit("/", 1)[-1]
                    camp_id = self.ad_groups[ag_rn]["campaignId"]
                    ad_id = self._alloc()
                    rn = f"customers/{self.conta_id}/adGroupAds/{ag_id}~{ad_id}"
                    obj["adGroup"] = ag_rn
                    obj["campaignId"] = camp_id
                    obj["resourceName"] = rn
                    obj["policySummary"] = {"approvalStatus": "APPROVED"}
                    obj["ad"]["id"] = ad_id
                    obj["ad"]["type"] = "RESPONSIVE_SEARCH_AD"
                    self.ad_group_ads[rn] = obj
                    responses.append({"adGroupAdResult": {"resourceName": rn}})
                elif "update" in agaop:
                    upd = agaop["update"]
                    rn = upd["resourceName"]
                    if not self.ignore_status_update and rn in self.ad_group_ads and "status" in upd:
                        self.ad_group_ads[rn]["status"] = upd["status"]
                    responses.append({"adGroupAdResult": {"resourceName": rn}})

        return HttpRespConector(
            200,
            json.dumps({"mutateOperationResponses": responses}).encode("utf-8"),
            {"content-type": "application/json"},
        )

    def _extract_campaign_id(self, query: str) -> str:
        for tok in query.split():
            pass
        import re
        m = re.search(r"campaign\.id\s*=\s*(\d+)", query)
        return m.group(1) if m else ""

    def _handle_search(self, query: str) -> HttpRespConector:
        # Garante que nenhuma query GAQL use campo inexistente maximize_clicks
        assert "maximize_clicks" not in query, f"Campo GAQL inválido na v26: {query}"
        if "FROM customer" in query:
            return HttpRespConector(200, json.dumps([{"results": [{"customer": self.customer}]}]).encode("utf-8"), {})

        cid = self._extract_campaign_id(query)
        if "FROM campaign " in query and "segments.date" in query:
            return HttpRespConector(200, json.dumps([{"results": self.metrics_rows}]).encode("utf-8"), {})

        if "FROM campaign " in query:
            camp = self.campaigns.get(cid)
            if not camp:
                return HttpRespConector(200, json.dumps([]).encode("utf-8"), {})
            bud = self.budgets.get(camp["campaignBudget"], {})
            return HttpRespConector(
                200,
                json.dumps([{"results": [{"campaign": camp, "campaignBudget": bud}]}]).encode("utf-8"),
                {},
            )

        if "FROM campaign_criterion " in query:
            rows = [
                {"campaignCriterion": cc}
                for cc in self.campaign_criteria.values()
                if cc.get("campaignId") == cid and cc.get("status") != "REMOVED"
            ]
            return HttpRespConector(200, json.dumps([{"results": rows}]).encode("utf-8"), {})

        if "FROM ad_group " in query:
            rows = [
                {"adGroup": ag}
                for ag in self.ad_groups.values()
                if ag.get("campaignId") == cid and ag.get("status") != "REMOVED"
            ]
            return HttpRespConector(200, json.dumps([{"results": rows}]).encode("utf-8"), {})

        if "FROM ad_group_criterion " in query:
            rows = []
            camp = self.campaigns.get(cid, {})
            is_manual_cpc = camp.get("biddingStrategyType") == "MANUAL_CPC"
            for agc in self.ad_group_criteria.values():
                if agc.get("campaignId") == cid and agc.get("status") != "REMOVED":
                    item = copy.deepcopy(agc)
                    if is_manual_cpc and not item.get("negative", False):
                        if "effectiveCpcBidMicros" not in item:
                            cpc_kw = item.get("cpcBidMicros")
                            if cpc_kw is not None and str(cpc_kw).strip() not in ("", "0"):
                                item["effectiveCpcBidMicros"] = str(cpc_kw)
                                item.setdefault("effectiveCpcBidSource", "CRITERION")
                            else:
                                ag = self.ad_groups.get(item.get("adGroup", ""), {})
                                if ag.get("cpcBidMicros") is not None:
                                    item["effectiveCpcBidMicros"] = str(ag["cpcBidMicros"])
                                    item.setdefault("effectiveCpcBidSource", "AD_GROUP")
                    rows.append({"adGroupCriterion": item})
            return HttpRespConector(200, json.dumps([{"results": rows}]).encode("utf-8"), {})

        if "FROM ad_group_ad " in query:
            rows = [
                {"adGroupAd": aga}
                for aga in self.ad_group_ads.values()
                if aga.get("campaignId") == cid and aga.get("status") != "REMOVED"
            ]
            return HttpRespConector(200, json.dumps([{"results": rows}]).encode("utf-8"), {})

        raise AssertionError(f"Query GAQL não esperada: {query}")


class TestGoogleAdsOperacao(unittest.TestCase):
    def setUp(self):
        self.agora = dt.datetime(2026, 12, 10, 15, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.srv = FakeGoogleAdsServer("1234567890")
        self.op = GoogleAdsOperacao(
            _cred_valida(),
            "123-456-7890",
            transport=self.srv.transport,
            clock=lambda: self.agora,
        )

    def test_versao_pinada_compartilhada_e_normalizacao_conta(self):
        self.assertEqual(GOOGLE_ADS_API_VERSION, "v26")
        self.assertNotEqual(GOOGLE_ADS_API_VERSION, "v18")
        self.assertEqual(self.op.conta_id, "1234567890")
        self.assertEqual(normalizar_conta_id_google_ads("123-456-7890"), "1234567890")
        for ruim in ("12345", "12345678901", "123-abc-7890", ""):
            with self.assertRaises(ErroGoogleAds):
                normalizar_conta_id_google_ads(ruim)

    def test_repr_nunca_expoe_segredos_e_credencial_invalida_falha(self):
        rep = repr(self.op)
        self.assertIn("1234567890", rep)
        self.assertIn(GOOGLE_ADS_API_VERSION, rep)
        for seg in (_SYN_CLIENT_SECRET, _SYN_REFRESH_TOKEN, _SYN_DEV_TOKEN, "ya29."):
            self.assertNotIn(seg, rep)

        with self.assertRaises(ErroGoogleAds):
            GoogleAdsOperacao({"client_id": "x"}, "1234567890")
        with self.assertRaises(ErroGoogleAds):
            GoogleAdsOperacao(_cred_valida(modo_acesso="superadmin"), "1234567890")

    def test_segregacao_credencial_somente_leitura_bloqueia_escrita(self):
        for flag in ({"somente_leitura": True}, {"permite_escrita": False}, {"modo_acesso": "leitura"}):
            op_ro = GoogleAdsOperacao(
                _cred_valida(**flag),
                "1234567890",
                transport=self.srv.transport,
                clock=lambda: self.agora,
            )
            self.assertTrue(op_ro.verificar_conta()["ok"])
            self.assertTrue(op_ro.validar(_spec_valido())["ok"])
            res_pub = op_ro.publicar_pausada(_spec_valido())
            self.assertFalse(res_pub["ok"])
            self.assertEqual(res_pub["codigo"], "credencial_sem_permissao_escrita")
            res_at = op_ro.ativar(_spec_valido(), {"campanha_id": "5001"})
            self.assertFalse(res_at["ok"])
            self.assertEqual(res_at["codigo"], "credencial_sem_permissao_escrita")
            res_ps = op_ro.pausar(_spec_valido(), {"campanha_id": "5001"})
            self.assertFalse(res_ps["ok"])
            self.assertEqual(res_ps["codigo"], "credencial_sem_permissao_escrita")
        self.assertEqual(len(self.srv.campaigns), 0)

    def test_verificar_conta_valida_brl_ativa_e_rejeita_inaptas(self):
        ok = self.op.verificar_conta()
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["moeda"], "BRL")
        self.assertEqual(ok["status"], "ENABLED")
        self.assertEqual(ok["fuso_horario"], "America/Sao_Paulo")
        self.assertFalse(ok["manager"])
        self.assertFalse(ok["conta_teste"])
        self.assertTrue(ok["conta_producao_real"])
        self.assertTrue(ok["somente_leitura"])
        self.assertFalse(ok["comprova_permissao_gastar"])
        self.assertFalse(ok["acesso_via_mcc"])
        self.assertIsNone(ok["login_customer_id"])

        # Conta teste deve ser rejeitada como prova de produção
        self.srv.customer["testAccount"] = True
        res_teste = self.op.verificar_conta()
        self.assertFalse(res_teste["ok"])
        self.assertEqual(res_teste["codigo"], "conta_inapta")
        self.assertTrue(res_teste["conta_teste"])
        self.assertFalse(res_teste["conta_producao_real"])
        self.assertFalse(self.op.validar(_spec_valido())["ok"])
        self.assertFalse(self.op.publicar_pausada(_spec_valido())["ok"])
        self.srv.customer["testAccount"] = False

        self.srv.customer["currencyCode"] = "USD"
        res_usd = self.op.verificar_conta()
        self.assertFalse(res_usd["ok"])
        self.assertEqual(res_usd["codigo"], "conta_inapta")

        self.srv.customer["currencyCode"] = "BRL"
        self.srv.customer["status"] = "SUSPENDED"
        self.assertFalse(self.op.verificar_conta()["ok"])

        self.srv.customer["status"] = "ENABLED"
        self.srv.customer["manager"] = True
        self.assertFalse(self.op.verificar_conta()["ok"])

        self.srv.customer["manager"] = False
        self.srv.customer["id"] = "9999999999"
        res_div = self.op.verificar_conta()
        self.assertFalse(res_div["ok"])
        self.assertEqual(res_div["codigo"], "conta_divergente")

    def test_sem_developer_token_compatibilidade_credencial_antiga_e_mcc_opcional(self):
        # 1. Sem developer_token e sem MCC: funciona e nunca envia developer-token nem login-customer-id
        op_direto = GoogleAdsOperacao(
            _cred_valida(),
            "123-456-7890",
            transport=self.srv.transport,
            clock=lambda: self.agora,
        )
        self.assertEqual(op_direto.conta_id, "1234567890")
        self.assertEqual(op_direto.login_customer_id, "")
        self.srv.calls.clear()
        self.assertTrue(op_direto.verificar_conta()["ok"])
        self.assertTrue(op_direto.validar(_spec_valido())["ok"])
        ads_calls = [c for c in self.srv.calls if GOOGLE_ADS_API_BASE_URL in c["url"]]
        self.assertGreaterEqual(len(ads_calls), 2)
        for c in ads_calls:
            self.assertIn(f"/{GOOGLE_ADS_API_VERSION}/customers/1234567890/googleAds:", c["url"])
            self.assertTrue(all(k.lower() != "developer-token" for k in c["headers"]))
            self.assertTrue(all(k.lower() != "login-customer-id" for k in c["headers"]))

        # 2. Com credencial antiga contendo developer_token + MCC opcional distinto:
        # aceita sem erro, não exibe em repr/retorno, NÃO envia developer-token e envia login-customer-id da MCC.
        op_legado = GoogleAdsOperacao(
            _cred_valida(developer_token=_SYN_DEV_TOKEN, login_customer_id="999-888-7777"),
            "123-456-7890",
            transport=self.srv.transport,
            clock=lambda: self.agora,
        )
        self.assertNotIn(_SYN_DEV_TOKEN, repr(op_legado))
        self.assertEqual(op_legado.conta_id, "1234567890")
        self.assertEqual(op_legado.login_customer_id, "9998887777")
        self.srv.calls.clear()
        v_leg = op_legado.verificar_conta()
        self.assertTrue(v_leg["ok"])
        self.assertTrue(v_leg["acesso_via_mcc"])
        self.assertEqual(v_leg["login_customer_id"], "9998887777")
        self.assertNotIn(_SYN_DEV_TOKEN, json.dumps(v_leg))
        pub_leg = op_legado.publicar_pausada(_spec_valido())
        self.assertTrue(pub_leg["ok"])
        self.assertNotIn(_SYN_DEV_TOKEN, json.dumps(pub_leg))
        ads_calls_leg = [c for c in self.srv.calls if GOOGLE_ADS_API_BASE_URL in c["url"]]
        self.assertGreaterEqual(len(ads_calls_leg), 2)
        for c in ads_calls_leg:
            self.assertIn(f"/{GOOGLE_ADS_API_VERSION}/customers/1234567890/googleAds:", c["url"])
            self.assertTrue(all(k.lower() != "developer-token" for k in c["headers"]))
            self.assertEqual(c["headers"].get("login-customer-id"), "9998887777")

        # 3. login_customer_id igual à conta anunciante é rejeitado (diferencia anunciante vs MCC)
        with self.assertRaises(ErroGoogleAds) as ctx_mcc:
            GoogleAdsOperacao(
                _cred_valida(login_customer_id="123-456-7890"),
                "123-456-7890",
                transport=self.srv.transport,
                clock=lambda: self.agora,
            )
        self.assertEqual(ctx_mcc.exception.codigo, "credencial_invalida")

    def test_validar_usa_validate_only_e_nao_cria_nada(self):
        spec = _spec_valido()
        res = self.op.validar(spec)
        self.assertTrue(res["ok"])
        self.assertTrue(res["validate_only"])
        self.assertEqual(res["teto_micros"], 500_000_000)
        self.assertEqual(res["inicio_conta"], "2026-12-15 00:00:00")
        self.assertEqual(res["fim_conta"], "2026-12-29 23:59:59")
        self.assertEqual(res["dias_inclusivos"], 15)
        self.assertEqual(len(self.srv.campaigns), 0)
        self.assertEqual(len(self.srv.mutate_calls), 1)

        mut = self.srv.mutate_calls[0]
        self.assertTrue(mut["validateOnly"])
        self.assertFalse(mut["partialFailure"])
        bud = mut["mutateOperations"][0]["campaignBudgetOperation"]["create"]
        self.assertEqual(bud["period"], "CUSTOM_PERIOD")
        self.assertEqual(bud["totalAmountMicros"], "500000000")
        self.assertFalse(bud["explicitlyShared"])
        self.assertNotIn("amountMicros", bud)
        camp = mut["mutateOperations"][1]["campaignOperation"]["create"]
        self.assertEqual(camp["status"], "PAUSED")
        self.assertEqual(camp["advertisingChannelType"], "SEARCH")
        self.assertEqual(camp["containsEuPoliticalAdvertising"], "DOES_NOT_CONTAIN_EU_POLITICAL_ADVERTISING")
        self.assertFalse(camp["networkSettings"]["targetContentNetwork"])
        self.assertFalse(camp["networkSettings"]["targetPartnerSearchNetwork"])
        # Maximizar Cliques usa targetSpend oficial na v26 (não maximizeClicks)
        self.assertIn("targetSpend", camp)
        self.assertNotIn("maximizeClicks", camp)
        self.assertEqual(camp["targetSpend"]["cpcBidCeilingMicros"], "2500000")

    def test_validar_recusa_formato_diario_janela_e_spec_invalidos(self):
        # Formato não garantido
        r_fmt = self.op.validar(_spec_valido(detalhes={"formato": "display"}))
        self.assertFalse(r_fmt["ok"])
        self.assertEqual(r_fmt["codigo"], "formato_nao_suportado")

        # Orçamento médio diário proibido
        r_d1 = self.op.validar(_spec_valido(detalhes={"orcamento_tipo": "diario"}))
        self.assertFalse(r_d1["ok"])
        self.assertEqual(r_d1["codigo"], "orcamento_diario_proibido")
        r_d2 = self.op.validar(_spec_valido(detalhes={"amount_micros": 10_000_000}))
        self.assertFalse(r_d2["ok"])
        self.assertEqual(r_d2["codigo"], "orcamento_diario_proibido")

        # Janela menor que 3 dias ou maior que 90 dias (sem fallback para diário)
        r_curto = self.op.validar(_spec_valido(inicio="2026-12-15T00:00:00-03:00", fim="2026-12-16T23:59:59-03:00"))
        self.assertFalse(r_curto["ok"])
        self.assertEqual(r_curto["codigo"], "periodo_fora_garantia_teto_total")

        r_longo = self.op.validar(_spec_valido(inicio="2026-12-15T00:00:00-03:00", fim="2027-04-01T23:59:59-03:00"))
        self.assertFalse(r_longo["ok"])
        self.assertEqual(r_longo["codigo"], "periodo_fora_garantia_teto_total")

        # Granularidade sub-diária no fuso da conta é recusada em Search na v26
        r_sub_ini = self.op.validar(_spec_valido(inicio="2026-12-15T14:30:00-03:00", fim="2026-12-29T23:59:59-03:00"))
        self.assertFalse(r_sub_ini["ok"])
        self.assertEqual(r_sub_ini["codigo"], "periodo_granularidade_invalida")
        r_sub_fim = self.op.validar(_spec_valido(inicio="2026-12-15T00:00:00-03:00", fim="2026-12-29T18:00:00-03:00"))
        self.assertFalse(r_sub_fim["ok"])
        self.assertEqual(r_sub_fim["codigo"], "periodo_granularidade_invalida")

        # Sem timezone / URL HTTP / localhost / política UE / títulos inválidos
        self.assertFalse(self.op.validar(_spec_valido(inicio="2026-12-15T00:00:00"))["ok"])
        self.assertFalse(self.op.validar(_spec_valido(url="http://aurora.exemplo.com.br"))["ok"])
        self.assertFalse(self.op.validar(_spec_valido(url="https://localhost/teste"))["ok"])
        self.assertFalse(self.op.validar(_spec_valido(detalhes={"politica_ue": True}))["ok"])
        self.assertFalse(
            self.op.validar(
                _spec_valido(
                    detalhes={
                        "anuncio": {
                            "titulos": ["Um", "Dois"],  # menos que 3
                            "descricoes": ["Descricao um valida", "Descricao dois valida"],
                        }
                    }
                )
            )["ok"]
        )
        self.assertFalse(
            self.op.validar(
                _spec_valido(detalhes={"estrategia_lance": "manual_cpc", "cpc_max_centavos": None})
            )["ok"]
        )
        self.assertEqual(len(self.srv.mutate_calls), 0)

    def test_ciclo_completo_publicar_inspecionar_ativar_pausar_metricas(self):
        spec = _spec_valido()
        pub = self.op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])
        self.assertIsInstance(pub["id"], str)
        self.assertEqual(pub["status"], "PAUSED")
        recibo = pub["recibo"]
        self.assertTrue(recibo["criado_pelo_social"])
        self.assertEqual(recibo["campanha_id"], pub["id"])

        # Todos nascem PAUSED (defesa em profundidade)
        camp_srv = self.srv.campaigns[pub["id"]]
        self.assertEqual(camp_srv["status"], "PAUSED")
        self.assertEqual(self.srv.ad_groups[recibo["grupo_resource_name"]]["status"], "PAUSED")
        self.assertEqual(self.srv.ad_group_ads[recibo["anuncio_resource_name"]]["status"], "PAUSED")

        # Inspecionar confirma conformidade 100%
        insp = self.op.inspecionar(spec, recibo)
        self.assertTrue(insp["ok"])
        self.assertTrue(insp["conforme"])
        self.assertEqual(insp["divergencias"], [])
        self.assertEqual(insp["aprovacao_politica"], "APPROVED")

        # Ativar confirma no readback e retorna id como string
        atv = self.op.ativar(spec, recibo)
        self.assertTrue(atv["ok"])
        self.assertEqual(atv["id"], pub["id"])
        self.assertEqual(atv["status"], "ENABLED")
        self.assertFalse(atv["ja_ativa"])
        self.assertEqual(self.srv.campaigns[pub["id"]]["status"], "ENABLED")
        self.assertEqual(self.srv.ad_groups[recibo["grupo_resource_name"]]["status"], "ENABLED")
        self.assertEqual(self.srv.ad_group_ads[recibo["anuncio_resource_name"]]["status"], "ENABLED")

        # Reativação idempotente
        atv2 = self.op.ativar(spec, recibo)
        self.assertTrue(atv2["ok"])
        self.assertTrue(atv2["ja_ativa"])

        # Métricas reais agregadas
        self.srv.metrics_rows = [
            {
                "segments": {"date": "2026-12-15"},
                "campaign": {"id": pub["id"], "name": spec["nome"], "status": "ENABLED"},
                "metrics": {
                    "impressions": "1000",
                    "clicks": "50",
                    "costMicros": "125000000",
                    "conversions": 4.0,
                    "conversionsValue": 320.0,
                },
            },
            {
                "segments": {"date": "2026-12-16"},
                "campaign": {"id": pub["id"], "name": spec["nome"], "status": "ENABLED"},
                "metrics": {
                    "impressions": "500",
                    "clicks": "25",
                    "costMicros": "75000000",
                    "conversions": 2.0,
                    "conversionsValue": 180.0,
                },
            },
        ]
        met = self.op.metricas(spec, recibo)
        self.assertTrue(met["ok"])
        self.assertEqual(met["id"], pub["id"])
        self.assertEqual(met["totais"]["impressoes"], 1500)
        self.assertEqual(met["totais"]["cliques"], 75)
        self.assertEqual(met["totais"]["custo_micros"], 200_000_000)
        self.assertEqual(met["totais"]["custo_centavos"], 20000)
        self.assertEqual(met["totais"]["custo_brl"], 200.0)
        self.assertEqual(met["totais"]["consumo_teto_pct"], 40.0)
        self.assertEqual(len(met["diario"]), 2)

        # Pausar confirma PAUSED no readback e retorna id como string
        pau = self.op.pausar(spec, recibo)
        self.assertTrue(pau["ok"])
        self.assertEqual(pau["id"], pub["id"])
        self.assertEqual(pau["status"], "PAUSED")
        self.assertEqual(self.srv.campaigns[pub["id"]]["status"], "PAUSED")

    def test_estrategias_manual_cpc_e_maximizar_conversoes(self):
        spec_cpc = _spec_valido(detalhes={"estrategia_lance": "manual_cpc", "cpc_max_centavos": 180})
        pub_cpc = self.op.publicar_pausada(spec_cpc)
        self.assertTrue(pub_cpc["ok"])
        self.assertEqual(
            self.srv.ad_groups[pub_cpc["recibo"]["grupo_resource_name"]]["cpcBidMicros"],
            "1800000",
        )
        self.assertTrue(self.op.ativar(spec_cpc, pub_cpc["recibo"])["ok"])

        spec_conv = _spec_valido(
            nome="Aurora Conversoes Dez26",
            detalhes={"estrategia_lance": "maximizar_conversoes", "cpc_max_centavos": None, "cpa_alvo_centavos": 2500},
        )
        pub_conv = self.op.publicar_pausada(spec_conv)
        self.assertTrue(pub_conv["ok"])
        self.assertTrue(self.op.ativar(spec_conv, pub_conv["recibo"])["ok"])

    def test_recusa_ativar_campanha_preexistente_ou_spec_alterado(self):
        spec = _spec_valido()
        pub = self.op.publicar_pausada(spec)
        recibo = pub["recibo"]
        muts_antes = len(self.srv.mutate_calls)

        # Campanha preexistente sem marcação de criação pelo Social
        recibo_pre = {**recibo, "criado_pelo_social": False}
        r1 = self.op.ativar(spec, recibo_pre)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["codigo"], "recibo_invalido_ou_preexistente")

        # Recibo forjado de outra origem
        recibo_outro = {**recibo, "origem": "manual_console"}
        self.assertFalse(self.op.ativar(spec, recibo_outro)["ok"])

        # Recibo de outra conta
        recibo_conta = {**recibo, "conta_id": "9999999999"}
        self.assertFalse(self.op.ativar(spec, recibo_conta)["ok"])

        # Spec alterado após publicação (ex.: teto diferente)
        spec_alt = _spec_valido(teto_centavos=60000)
        r_alt = self.op.ativar(spec_alt, recibo)
        self.assertFalse(r_alt["ok"])
        self.assertEqual(r_alt["codigo"], "recibo_invalido_ou_preexistente")

        # Nenhuma mutação de ativação foi enviada
        self.assertEqual(len(self.srv.mutate_calls), muts_antes)

    def test_recusa_ativacao_em_qualquer_divergencia_de_readback(self):
        casos = [
            "orcamento_diario",
            "amount_micros_preenchido",
            "teto_divergente",
            "orcamento_compartilhado",
            "moeda_usd",
            "conta_teste",
            "periodo_alterado",
            "display_habilitado",
            "criativo_alterado",
            "url_alterada",
            "keyword_extra",
            "local_alterado",
            "grupo_extra",
            "anuncio_extra",
        ]
        for caso in casos:
            with self.subTest(caso=caso):
                srv = FakeGoogleAdsServer("1234567890")
                op = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv.transport, clock=lambda: self.agora)
                spec = _spec_valido()
                pub = op.publicar_pausada(spec)
                self.assertTrue(pub["ok"])
                rec = pub["recibo"]
                camp = srv.campaigns[pub["id"]]
                bud = srv.budgets[rec["orcamento_resource_name"]]
                aga = srv.ad_group_ads[rec["anuncio_resource_name"]]

                if caso == "orcamento_diario":
                    bud["period"] = "DAILY"
                elif caso == "amount_micros_preenchido":
                    bud["amountMicros"] = "50000000"
                elif caso == "teto_divergente":
                    bud["totalAmountMicros"] = "999000000"
                elif caso == "orcamento_compartilhado":
                    bud["explicitlyShared"] = True
                elif caso == "moeda_usd":
                    srv.customer["currencyCode"] = "USD"
                elif caso == "conta_teste":
                    srv.customer["testAccount"] = True
                elif caso == "periodo_alterado":
                    camp["endDateTime"] = "2027-01-15 23:59:59"
                elif caso == "display_habilitado":
                    camp["networkSettings"]["targetContentNetwork"] = True
                elif caso == "criativo_alterado":
                    aga["ad"]["responsiveSearchAd"]["headlines"][1]["text"] = "Titulo Adulterado"
                elif caso == "url_alterada":
                    aga["ad"]["finalUrls"] = ["https://outrodominio.example/phish"]
                elif caso == "keyword_extra":
                    extra_rn = f"customers/1234567890/adGroupCriteria/{rec['grupo_id']}~99991"
                    srv.ad_group_criteria[extra_rn] = {
                        "resourceName": extra_rn,
                        "adGroup": rec["grupo_resource_name"],
                        "campaignId": pub["id"],
                        "status": "ENABLED",
                        "negative": False,
                        "keyword": {"text": "termo nao aprovado", "matchType": "BROAD"},
                    }
                elif caso == "local_alterado":
                    for cc in srv.campaign_criteria.values():
                        if "location" in cc:
                            cc["location"]["geoTargetConstant"] = "geoTargetConstants/2840"
                elif caso == "grupo_extra":
                    ag_rn = "customers/1234567890/adGroups/99992"
                    srv.ad_groups[ag_rn] = {
                        "id": "99992",
                        "resourceName": ag_rn,
                        "campaignId": pub["id"],
                        "name": "Grupo Clandestino",
                        "type": "SEARCH_STANDARD",
                        "status": "ENABLED",
                    }
                elif caso == "anuncio_extra":
                    ad_rn = f"customers/1234567890/adGroupAds/{rec['grupo_id']}~99993"
                    srv.ad_group_ads[ad_rn] = copy.deepcopy(aga)
                    srv.ad_group_ads[ad_rn]["resourceName"] = ad_rn
                    srv.ad_group_ads[ad_rn]["ad"]["id"] = "99993"

                muts_antes = len(srv.mutate_calls)
                res_ativ = op.ativar(spec, rec)
                self.assertFalse(res_ativ["ok"])
                self.assertEqual(res_ativ["codigo"], "ativacao_recusada_divergencia")
                self.assertTrue(len(res_ativ["divergencias"]) >= 1)
                self.assertEqual(len(srv.mutate_calls), muts_antes)

    def test_pausar_funciona_como_contencao_mesmo_com_desvio_de_criativo(self):
        spec = _spec_valido()
        pub = self.op.publicar_pausada(spec)
        rec = pub["recibo"]
        self.assertTrue(self.op.ativar(spec, rec)["ok"])

        # Simula alteração externa indesejada no orçamento enquanto ativa
        self.srv.budgets[rec["orcamento_resource_name"]]["totalAmountMicros"] = "999999000"
        # Pausar continua funcionando para contenção!
        pau = self.op.pausar(spec, rec)
        self.assertTrue(pau["ok"])
        self.assertEqual(pau["id"], pub["id"])
        self.assertEqual(pau["status"], "PAUSED")

    def test_conflitos_e_erros_ambiguos_nao_repetem_criacao(self):
        cenarios = [
            requests.Timeout("tempo esgotado"),
            HttpRespConector(503, json.dumps({"error": {"status": "UNAVAILABLE", "message": "Backend unavailable"}}).encode(), {}),
            HttpRespConector(409, json.dumps({"error": {"status": "ABORTED", "message": "Concurrent conflict"}}).encode(), {}),
            HttpRespConector(
                400,
                json.dumps(
                    {
                        "error": {
                            "status": "INVALID_ARGUMENT",
                            "details": [
                                {
                                    "errors": [
                                        {
                                            "errorCode": {"campaignError": "DUPLICATE_CAMPAIGN_NAME"},
                                            "message": "Duplicate campaign name",
                                        }
                                    ]
                                }
                            ],
                        }
                    }
                ).encode(),
                {},
            ),
            HttpRespConector(200, b"{json truncado", {}),
            HttpRespConector(302, b"", {"location": "https://atacante.exemplo.com/steal"}),
        ]
        for idx, falha in enumerate(cenarios):
            with self.subTest(idx=idx):
                srv = FakeGoogleAdsServer("1234567890")
                srv.forced_mutate_response = falha
                op = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv.transport, clock=lambda: self.agora)
                res = op.publicar_pausada(_spec_valido())
                self.assertFalse(res["ok"])
                self.assertTrue(res["incerto"])
                self.assertFalse(res["pode_repetir_criacao"])
                self.assertEqual(len(srv.mutate_calls), 1)

    def test_ativacao_e_pausa_nao_retornam_ok_se_readback_nao_confirmar(self):
        spec = _spec_valido()
        pub = self.op.publicar_pausada(spec)
        rec = pub["recibo"]

        self.srv.ignore_status_update = True
        r_atv = self.op.ativar(spec, rec)
        self.assertFalse(r_atv["ok"])
        self.assertEqual(r_atv["codigo"], "ativacao_nao_confirmada")
        self.assertTrue(r_atv["incerto"])

        # Força ativa manualmente e simula pausa não refletida no readback
        self.srv.campaigns[pub["id"]]["status"] = "ENABLED"
        r_pau = self.op.pausar(spec, rec)
        self.assertFalse(r_pau["ok"])
        self.assertEqual(r_pau["codigo"], "pausa_nao_confirmada")
        self.assertTrue(r_pau["incerto"])

    def test_redacao_de_segredos_em_erros_e_allowlist_dominios(self):
        tok_vaz = "ya29." + ("z" * 14)
        msg_vaz = (
            f"Falha com Bearer {tok_vaz} e {_SYN_CLIENT_SECRET} "
            f"e {_SYN_REFRESH_TOKEN} e {_SYN_DEV_TOKEN}"
        )
        limpa = sanitizar_erro_google_ads(
            msg_vaz,
            segredos=(_SYN_CLIENT_SECRET, _SYN_REFRESH_TOKEN, _SYN_DEV_TOKEN),
        )
        for seg in (tok_vaz, _SYN_CLIENT_SECRET, _SYN_REFRESH_TOKEN, _SYN_DEV_TOKEN):
            self.assertNotIn(seg, limpa)

        # Erro vindo da API com segredo ecoado (inclusive valor legado) deve sair redigido
        op_com_legado = GoogleAdsOperacao(
            _cred_valida(developer_token=_SYN_DEV_TOKEN),
            "123-456-7890",
            transport=self.srv.transport,
            clock=lambda: self.agora,
        )
        self.srv.forced_mutate_response = HttpRespConector(
            403,
            json.dumps(
                {"error": {"message": f"Invalid developer-token: {_SYN_DEV_TOKEN} with Bearer {_SYN_ACCESS_TOKEN}"}}
            ).encode(),
            {},
        )
        r_err = op_com_legado.validar(_spec_valido())
        self.assertFalse(r_err["ok"])
        self.assertNotIn(_SYN_DEV_TOKEN, r_err["erro"])
        self.assertNotIn(_SYN_ACCESS_TOKEN, r_err["erro"])

        # Allowlist de domínios oficiais
        self.assertEqual(_validar_url_oficial(GOOGLE_TOKEN_URI, conta_id="1234567890"), GOOGLE_TOKEN_URI)
        url_ok = f"{GOOGLE_ADS_API_BASE_URL}/customers/1234567890/googleAds:mutate"
        self.assertEqual(_validar_url_oficial(url_ok, conta_id="1234567890"), url_ok)

        urls_proibidas = [
            "http://googleads.googleapis.com/v26/customers/1234567890/googleAds:mutate",
            "https://evil.example.com/v26/customers/1234567890/googleAds:mutate",
            "https://googleads.googleapis.com/v18/customers/1234567890/googleAds:searchStream",
            "https://googleads.googleapis.com/v26/customers/9999999999/googleAds:mutate",
            "https://googleads.googleapis.com/v26/customers/1234567890/googleAds:mutate?access_token=abc",
            "https://oauth2.googleapis.com/other",
        ]
        for u in urls_proibidas:
            with self.assertRaises(ErroGoogleAds):
                _validar_url_oficial(u, conta_id="1234567890")

    def test_transporte_requests_usa_timeout_e_bloqueia_redirecionamento(self):
        fake_tok = MagicMock()
        fake_tok.status_code = 200
        fake_tok.content = json.dumps({"access_token": "ya29.MockReq123", "expires_in": 3600}).encode()
        fake_tok.headers = {"Content-Type": "application/json"}

        fake_302 = MagicMock()
        fake_302.status_code = 302
        fake_302.content = b""
        fake_302.headers = {"Location": "https://malicioso.exemplo.com/"}

        op_real_http = GoogleAdsOperacao(_cred_valida(), "1234567890", timeout=15.0, clock=lambda: self.agora)
        with patch("app.google_ads_operacao.requests.request", side_effect=[fake_tok, fake_302]) as mock_req:
            res = op_real_http.verificar_conta()
            self.assertFalse(res["ok"])
            self.assertEqual(res["codigo"], "redirecionamento_bloqueado")
            self.assertEqual(mock_req.call_count, 2)
            for call in mock_req.call_args_list:
                self.assertIs(call.kwargs["allow_redirects"], False)
                self.assertEqual(call.kwargs["timeout"], (10.0, 15.0))

    def test_metricas_recusa_campanha_inexistente_e_linha_estranha(self):
        spec = _spec_valido()
        pub = self.op.publicar_pausada(spec)
        rec = pub["recibo"]

        # Sem impressões ainda, mas campanha existe -> ok=True com zeros
        m0 = self.op.metricas(spec, rec)
        self.assertTrue(m0["ok"])
        self.assertEqual(m0["totais"]["impressoes"], 0)
        self.assertEqual(m0["totais"]["custo_micros"], 0)

        # Linha de outra campanha -> falha fechado
        self.srv.metrics_rows = [
            {
                "segments": {"date": "2026-12-15"},
                "campaign": {"id": "999999", "name": "Alheia", "status": "ENABLED"},
                "metrics": {"impressions": "10", "clicks": "1", "costMicros": "1000000"},
            }
        ]
        m_est = self.op.metricas(spec, rec)
        self.assertFalse(m_est["ok"])
        self.assertEqual(m_est["codigo"], "resposta_invalida")

        # Campanha inexistente -> ok=False
        del self.srv.campaigns[pub["id"]]
        m_nao = self.op.metricas(spec, rec)
        self.assertFalse(m_nao["ok"])
        self.assertEqual(m_nao["codigo"], "campanha_nao_encontrada")

    def test_ativacao_erro_ambiguo_ou_timeout_na_escrita_contem_campanha_pai(self):
        # Subcaso 1: escrita ENABLED aplicada no servidor, mas resposta sofre Timeout -> contenção pausa e confirma PAUSED
        srv1 = FakeGoogleAdsServer("1234567890")
        op1 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv1.transport, clock=lambda: self.agora)
        spec = _spec_valido()
        pub1 = op1.publicar_pausada(spec)
        self.assertTrue(pub1["ok"])
        rec1 = pub1["recibo"]
        cid1 = pub1["id"]

        mut_ativ_count = {"n": 0}

        def hook_aplica_e_timeout(payload):
            ops = payload.get("mutateOperations") or []
            eh_ativ = any(
                (op.get("campaignOperation") or {}).get("update", {}).get("status") == "ENABLED"
                for op in ops
            )
            if eh_ativ:
                mut_ativ_count["n"] += 1
                srv1._handle_mutate(payload)
                return requests.Timeout("timeout apos escrita aplicada")
            return None

        srv1.mutate_hook = hook_aplica_e_timeout
        muts_antes = len(srv1.mutate_calls)
        res1 = op1.ativar(spec, rec1)
        self.assertFalse(res1["ok"])
        self.assertTrue(res1["incerto"])
        self.assertEqual(res1["codigo"], "erro_ambiguo_mutacao")
        self.assertEqual(res1["id"], cid1)
        self.assertEqual(res1["status"], "PAUSED")
        self.assertTrue(res1["contencao_executada"])
        self.assertTrue(res1["contencao_confirmada"])
        self.assertFalse(res1["contencao_pendente"])
        self.assertTrue(res1["contencao"]["ok"])
        self.assertEqual(res1["contencao"]["status"], "PAUSED")
        self.assertEqual(srv1.campaigns[cid1]["status"], "PAUSED")

        # Nunca reativa nem reenvia ENABLED: exatamente 1 mutate de ativação + 1 mutate de PAUSED só na campanha pai
        muts_novos = srv1.mutate_calls[muts_antes:]
        self.assertEqual(len(muts_novos), 2)
        self.assertEqual(mut_ativ_count["n"], 1)
        ops_pause = muts_novos[1]["mutateOperations"]
        self.assertEqual(len(ops_pause), 1)
        self.assertEqual(
            ops_pause[0]["campaignOperation"]["update"],
            {"resourceName": f"customers/1234567890/campaigns/{cid1}", "status": "PAUSED"},
        )

        # Subcaso 2: escrita ENABLED sofre Timeout mas NÃO foi aplicada -> contenção confirma PAUSED sem mutar novamente
        srv2 = FakeGoogleAdsServer("1234567890")
        op2 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv2.transport, clock=lambda: self.agora)
        pub2 = op2.publicar_pausada(spec)
        rec2 = pub2["recibo"]
        cid2 = pub2["id"]
        srv2.mutate_hook = lambda payload: requests.Timeout("timeout antes de aplicar")
        muts_antes2 = len(srv2.mutate_calls)
        res2 = op2.ativar(spec, rec2)
        self.assertFalse(res2["ok"])
        self.assertTrue(res2["contencao_executada"])
        self.assertTrue(res2["contencao_confirmada"])
        self.assertFalse(res2["contencao_pendente"])
        self.assertEqual(res2["status"], "PAUSED")
        self.assertTrue(res2["contencao"]["ja_pausada"])
        self.assertEqual(len(srv2.mutate_calls) - muts_antes2, 1)

        # Subcaso 3: escrita ENABLED aplicada + timeout E contenção também falha com timeout -> reporta PENDENTE honestamente
        srv3 = FakeGoogleAdsServer("1234567890")
        op3 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv3.transport, clock=lambda: self.agora)
        pub3 = op3.publicar_pausada(spec)
        rec3 = pub3["recibo"]
        cid3 = pub3["id"]

        def hook_aplica_e_derruba_rede(payload):
            srv3._handle_mutate(payload)
            srv3.search_hook = lambda q: requests.Timeout("api indisponivel na contencao")
            return requests.Timeout("timeout apos aplicar")

        srv3.mutate_hook = hook_aplica_e_derruba_rede
        muts_antes3 = len(srv3.mutate_calls)
        res3 = op3.ativar(spec, rec3)
        self.assertFalse(res3["ok"])
        self.assertTrue(res3["incerto"])
        self.assertTrue(res3["contencao_executada"])
        self.assertFalse(res3["contencao_confirmada"])
        self.assertTrue(res3["contencao_pendente"])
        self.assertEqual(res3["status"], "")
        self.assertIn("PENDENTE", res3["erro"])
        self.assertEqual(len(srv3.mutate_calls) - muts_antes3, 1)

    def test_ativacao_divergencia_ou_timeout_na_releitura_contem_pai_e_reporta_pendente(self):
        spec = _spec_valido()

        # Subcaso 1: ativação retorna 200 (campanha ENABLED), mas releitura pós-ativação dá timeout em filho -> contém pai
        srv1 = FakeGoogleAdsServer("1234567890")
        op1 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv1.transport, clock=lambda: self.agora)
        pub1 = op1.publicar_pausada(spec)
        rec1 = pub1["recibo"]
        cid1 = pub1["id"]

        def hook_timeout_pos_ativ(payload):
            resp = srv1._handle_mutate(payload)
            ops = payload.get("mutateOperations") or []
            if any((op.get("campaignOperation") or {}).get("update", {}).get("status") == "ENABLED" for op in ops):
                srv1.search_hook = lambda q: (
                    requests.Timeout("timeout na releitura do anuncio")
                    if "FROM ad_group_ad " in q
                    else None
                )
            return resp

        srv1.mutate_hook = hook_timeout_pos_ativ
        muts_antes1 = len(srv1.mutate_calls)
        res1 = op1.ativar(spec, rec1)
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["codigo"], "ativacao_nao_confirmada")
        self.assertTrue(res1["incerto"])
        self.assertEqual(res1["status"], "PAUSED")
        self.assertTrue(res1["contencao_executada"])
        self.assertTrue(res1["contencao_confirmada"])
        self.assertFalse(res1["contencao_pendente"])
        self.assertEqual(srv1.campaigns[cid1]["status"], "PAUSED")
        # Exatamente 1 ativação + 1 pause do pai (nunca reenvia ENABLED)
        muts1 = srv1.mutate_calls[muts_antes1:]
        self.assertEqual(len(muts1), 2)
        self.assertEqual(muts1[1]["mutateOperations"][0]["campaignOperation"]["update"]["status"], "PAUSED")

        # Subcaso 2: ativação coloca pai em ENABLED, mas filho (anúncio) fica PAUSED e orçamento/dados divergem
        # Contenção pausa o pai verificado e confirma PAUSED mesmo com divergência de filho e dados!
        srv2 = FakeGoogleAdsServer("1234567890")
        op2 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv2.transport, clock=lambda: self.agora)
        pub2 = op2.publicar_pausada(spec)
        rec2 = pub2["recibo"]
        cid2 = pub2["id"]

        def hook_divergencia_filho_e_dados(payload):
            resp = srv2._handle_mutate(payload)
            ops = payload.get("mutateOperations") or []
            if any((op.get("campaignOperation") or {}).get("update", {}).get("status") == "ENABLED" for op in ops):
                # Simula filho não ativado + adulteração de orçamento + conta inapta em moeda
                srv2.ad_group_ads[rec2["anuncio_resource_name"]]["status"] = "PAUSED"
                srv2.budgets[rec2["orcamento_resource_name"]]["totalAmountMicros"] = "999000000"
                srv2.customer["currencyCode"] = "USD"
            return resp

        srv2.mutate_hook = hook_divergencia_filho_e_dados
        muts_antes2 = len(srv2.mutate_calls)
        res2 = op2.ativar(spec, rec2)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["codigo"], "ativacao_nao_confirmada")
        self.assertTrue(res2["incerto"])
        self.assertEqual(res2["status"], "PAUSED")
        self.assertTrue(res2["contencao_executada"])
        self.assertTrue(res2["contencao_confirmada"])
        self.assertFalse(res2["contencao_pendente"])
        self.assertGreaterEqual(len(res2["divergencias"]), 1)
        self.assertEqual(srv2.campaigns[cid2]["status"], "PAUSED")
        self.assertEqual(len(srv2.mutate_calls) - muts_antes2, 2)

        # Subcaso 3: pai ficou ENABLED, filho divergiu, e a pausa de contenção não surte efeito -> reporta PENDENTE
        srv3 = FakeGoogleAdsServer("1234567890")
        op3 = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv3.transport, clock=lambda: self.agora)
        pub3 = op3.publicar_pausada(spec)
        rec3 = pub3["recibo"]
        cid3 = pub3["id"]

        def hook_filho_diverge_e_pause_ignorado(payload):
            ops = payload.get("mutateOperations") or []
            eh_ativ = any((op.get("campaignOperation") or {}).get("update", {}).get("status") == "ENABLED" for op in ops)
            if eh_ativ:
                resp = srv3._handle_mutate(payload)
                srv3.ad_group_ads[rec3["anuncio_resource_name"]]["status"] = "PAUSED"
                srv3.ignore_status_update = True
                return resp
            return srv3._handle_mutate(payload)

        srv3.mutate_hook = hook_filho_diverge_e_pause_ignorado
        muts_antes3 = len(srv3.mutate_calls)
        res3 = op3.ativar(spec, rec3)
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["codigo"], "ativacao_nao_confirmada")
        self.assertTrue(res3["incerto"])
        self.assertEqual(res3["status"], "ENABLED")
        self.assertTrue(res3["contencao_executada"])
        self.assertFalse(res3["contencao_confirmada"])
        self.assertTrue(res3["contencao_pendente"])
        self.assertFalse(res3["contencao"]["ok"])
        self.assertEqual(res3["contencao"]["status"], "ENABLED")
        self.assertIn("PENDENTE", res3["erro"])
        self.assertEqual(srv3.campaigns[cid3]["status"], "ENABLED")
        # Apenas 1 ativação + 1 tentativa de pause do pai (nunca reenvia ENABLED nem entra em loop)
        self.assertEqual(len(srv3.mutate_calls) - muts_antes3, 2)

    def test_manual_cpc_valida_cpc_keyword_override_e_efetivo_antes_de_ativar(self):
        spec_cpc = _spec_valido(detalhes={"estrategia_lance": "manual_cpc", "cpc_max_centavos": 180})

        # 1. Override igual ou abaixo do aprovado (1_500_000 <= 1_800_000 micros) é aceito e GAQL consulta os campos
        srv_ok = FakeGoogleAdsServer("1234567890")
        op_ok = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv_ok.transport, clock=lambda: self.agora)
        pub_ok = op_ok.publicar_pausada(spec_cpc)
        self.assertTrue(pub_ok["ok"])
        rec_ok = pub_ok["recibo"]
        kw_rn = rec_ok["criterios_grupo"][0]
        srv_ok.ad_group_criteria[kw_rn]["cpcBidMicros"] = "1500000"
        srv_ok.ad_group_criteria[kw_rn]["effectiveCpcBidMicros"] = "1500000"
        srv_ok.ad_group_criteria[kw_rn]["effectiveCpcBidSource"] = "CRITERION"
        atv_ok = op_ok.ativar(spec_cpc, rec_ok)
        self.assertTrue(atv_ok["ok"])
        agc_queries = [q for q in srv_ok.search_queries if "FROM ad_group_criterion " in q]
        self.assertTrue(agc_queries)
        for q in agc_queries:
            self.assertIn("ad_group_criterion.cpc_bid_micros", q)
            self.assertIn("ad_group_criterion.effective_cpc_bid_micros", q)

        # 2. Casos que DEVEM ser recusados ANTES de ativar (zero mutações)
        casos_bloqueio = [
            ("override_acima_aprovado", {"cpcBidMicros": "2500000"}),
            ("override_1_micro_acima_mesmo_com_efetivo_menor", {"cpcBidMicros": "1800001", "effectiveCpcBidMicros": "1800000"}),
            ("efetivo_acima_sem_override", {"effectiveCpcBidMicros": "3000000", "effectiveCpcBidSource": "AD_GROUP"}),
            ("efetivo_ausente_fail_closed", {"effectiveCpcBidMicros": None}),
            ("efetivo_zero_invalido", {"effectiveCpcBidMicros": "0"}),
            ("override_negativo_invalido", {"cpcBidMicros": "-100", "effectiveCpcBidMicros": "1800000"}),
            ("override_texto_invalido", {"cpcBidMicros": "caro", "effectiveCpcBidMicros": "1800000"}),
        ]
        for nome_caso, patch_kw in casos_bloqueio:
            with self.subTest(caso=nome_caso):
                srv = FakeGoogleAdsServer("1234567890")
                op = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv.transport, clock=lambda: self.agora)
                pub = op.publicar_pausada(spec_cpc)
                self.assertTrue(pub["ok"])
                rec = pub["recibo"]
                rn = rec["criterios_grupo"][0]
                for k, v in patch_kw.items():
                    srv.ad_group_criteria[rn][k] = v
                muts_antes = len(srv.mutate_calls)
                res_atv = op.ativar(spec_cpc, rec)
                self.assertFalse(res_atv["ok"])
                self.assertEqual(res_atv["codigo"], "ativacao_recusada_divergencia")
                self.assertTrue(res_atv["divergencias"])
                self.assertEqual(len(srv.mutate_calls), muts_antes)
                self.assertEqual(srv.campaigns[pub["id"]]["status"], "PAUSED")

    def test_interface_estrita_inspecionar_e_conter_campanha_pai(self):
        # Simula CRIAÇÃO PARCIAL: apenas campanha pai existe (sem orçamento, grupo ou anúncio),
        # mesmo com conta marcada como teste/USD (contenção e inspeção do pai ainda devem operar).
        srv = FakeGoogleAdsServer("1234567890")
        srv.customer["currencyCode"] = "USD"
        srv.customer["testAccount"] = True
        cid = "777001"
        srv.campaigns[cid] = {
            "id": cid,
            "resourceName": f"customers/1234567890/campaigns/{cid}",
            "name": "Campanha Criacao Parcial",
            "status": "ENABLED",
            "servingStatus": "SERVING",
            "campaignBudget": "customers/1234567890/campaignBudgets/inexistente",
        }
        op_rw = GoogleAdsOperacao(_cred_valida(), "1234567890", transport=srv.transport, clock=lambda: self.agora)
        op_ro = GoogleAdsOperacao(
            _cred_valida(somente_leitura=True),
            "1234567890",
            transport=srv.transport,
            clock=lambda: self.agora,
        )

        # 1. inspecionar_campanha_pai: somente leitura (funciona em RO e RW), zero mutações, retorno estrito
        insp_ro = op_ro.inspecionar_campanha_pai(cid)
        self.assertTrue(insp_ro["ok"])
        self.assertEqual(insp_ro["conta_id"], "1234567890")
        self.assertEqual(insp_ro["id"], cid)
        self.assertEqual(insp_ro["status"], "ENABLED")
        self.assertEqual(len(srv.mutate_calls), 0)

        # Credencial somente leitura não pode executar conter_campanha_pai
        cont_ro = op_ro.conter_campanha_pai(cid)
        self.assertFalse(cont_ro["ok"])
        self.assertEqual(cont_ro["codigo"], "credencial_sem_permissao_escrita")
        self.assertEqual(cont_ro["conta_id"], "1234567890")
        self.assertEqual(cont_ro["id"], cid)
        self.assertEqual(cont_ro["status"], "")
        self.assertEqual(len(srv.mutate_calls), 0)

        # 2. conter_campanha_pai em ENABLED: confirma cliente+pai, pausa SOMENTE o pai, confirma PAUSED por releitura
        cont1 = op_rw.conter_campanha_pai(cid)
        self.assertTrue(cont1["ok"])
        self.assertEqual(cont1["conta_id"], "1234567890")
        self.assertEqual(cont1["id"], cid)
        self.assertEqual(cont1["status"], "PAUSED")
        self.assertFalse(cont1["ja_pausada"])
        self.assertTrue(cont1["contida"])
        self.assertFalse(cont1["pendente_contencao"])
        self.assertEqual(srv.campaigns[cid]["status"], "PAUSED")
        self.assertEqual(len(srv.mutate_calls), 1)
        ops_env = srv.mutate_calls[0]["mutateOperations"]
        self.assertEqual(len(ops_env), 1)
        self.assertEqual(
            ops_env[0]["campaignOperation"],
            {
                "update": {"resourceName": f"customers/1234567890/campaigns/{cid}", "status": "PAUSED"},
                "updateMask": "status",
            },
        )

        # 3. conter_campanha_pai quando já PAUSED: somente leitura, zero mutações novas, nunca ativa
        cont2 = op_rw.conter_campanha_pai(cid)
        self.assertTrue(cont2["ok"])
        self.assertEqual(cont2["conta_id"], "1234567890")
        self.assertEqual(cont2["id"], cid)
        self.assertEqual(cont2["status"], "PAUSED")
        self.assertTrue(cont2["ja_pausada"])
        self.assertEqual(len(srv.mutate_calls), 1)

        # 4. Campanha REMOVED: não muta, retorna ok=False e status=REMOVED
        srv.campaigns[cid]["status"] = "REMOVED"
        cont_rem = op_rw.conter_campanha_pai(cid)
        self.assertFalse(cont_rem["ok"])
        self.assertEqual(cont_rem["codigo"], "campanha_removida")
        self.assertEqual(cont_rem["conta_id"], "1234567890")
        self.assertEqual(cont_rem["id"], cid)
        self.assertEqual(cont_rem["status"], "REMOVED")
        self.assertEqual(len(srv.mutate_calls), 1)

        # 5. Pausa não refletida na releitura -> retorna honestamente ok=False, status=ENABLED
        srv.campaigns[cid]["status"] = "ENABLED"
        srv.ignore_status_update = True
        cont_pend = op_rw.conter_campanha_pai(cid)
        self.assertFalse(cont_pend["ok"])
        self.assertEqual(cont_pend["codigo"], "contencao_nao_confirmada")
        self.assertEqual(cont_pend["conta_id"], "1234567890")
        self.assertEqual(cont_pend["id"], cid)
        self.assertEqual(cont_pend["status"], "ENABLED")
        self.assertTrue(cont_pend["pendente_contencao"])
        srv.ignore_status_update = False

        # 6. Cliente divergente -> falha fechado ANTES de qualquer mutação
        muts_antes_div = len(srv.mutate_calls)
        srv.customer["id"] = "9999999999"
        insp_cdiv = op_rw.inspecionar_campanha_pai(cid)
        self.assertFalse(insp_cdiv["ok"])
        self.assertEqual(insp_cdiv["codigo"], "conta_divergente")
        cont_cdiv = op_rw.conter_campanha_pai(cid)
        self.assertFalse(cont_cdiv["ok"])
        self.assertEqual(cont_cdiv["codigo"], "conta_divergente")
        self.assertEqual(len(srv.mutate_calls), muts_antes_div)
        srv.customer["id"] = "1234567890"

        # 7. Entidade divergente (resourceName de outra conta/campanha) -> falha fechado ANTES de mutar
        srv.campaigns[cid]["resourceName"] = f"customers/9999999999/campaigns/{cid}"
        insp_ediv = op_rw.inspecionar_campanha_pai(cid)
        self.assertFalse(insp_ediv["ok"])
        self.assertEqual(insp_ediv["codigo"], "entidade_divergente")
        cont_ediv = op_rw.conter_campanha_pai(cid)
        self.assertFalse(cont_ediv["ok"])
        self.assertEqual(cont_ediv["codigo"], "entidade_divergente")
        self.assertEqual(len(srv.mutate_calls), muts_antes_div)
        srv.campaigns[cid]["resourceName"] = f"customers/1234567890/campaigns/{cid}"

        # 8. IDs inválidos e campanha inexistente -> falha fechado sem mutações
        for id_ruim in ("", "abc", f"customers/1234567890/campaigns/{cid}", None, 777001):
            r_i = op_rw.inspecionar_campanha_pai(id_ruim)  # type: ignore[arg-type]
            self.assertFalse(r_i["ok"])
            self.assertEqual(r_i["codigo"], "campanha_id_invalido")
            self.assertEqual(r_i["conta_id"], "1234567890")
            self.assertEqual(r_i["status"], "")
            r_c = op_rw.conter_campanha_pai(id_ruim)  # type: ignore[arg-type]
            self.assertFalse(r_c["ok"])
            self.assertEqual(r_c["codigo"], "campanha_id_invalido")
        r_inex = op_rw.inspecionar_campanha_pai("999888777")
        self.assertFalse(r_inex["ok"])
        self.assertEqual(r_inex["codigo"], "campanha_nao_encontrada")
        self.assertEqual(r_inex["id"], "999888777")
        self.assertEqual(r_inex["status"], "")
        self.assertEqual(len(srv.mutate_calls), muts_antes_div)

        # Nenhuma mutação jamais enviou ENABLED nestes métodos e nenhuma chamada enviou developer-token
        for m in srv.mutate_calls:
            for op_item in m.get("mutateOperations") or []:
                for body_op in op_item.values():
                    upd = body_op.get("update") if isinstance(body_op, dict) else None
                    if isinstance(upd, dict):
                        self.assertNotEqual(upd.get("status"), "ENABLED")
        for call in srv.calls:
            self.assertTrue(all(k.lower() != "developer-token" for k in call["headers"]))


if __name__ == "__main__":
    unittest.main()
