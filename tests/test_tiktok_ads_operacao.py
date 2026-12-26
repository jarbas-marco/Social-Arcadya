"""Bateria sintética offline do adaptador TikTok Marketing API (`app/tiktok_ads_operacao.py`).

Todos os testes operam 100% em memória com transporte HTTP injetado e fixtures sintéticas,
sem credenciais reais, rede externa, gasto real ou criação de anúncios reais.
"""
from __future__ import annotations

import copy
import json
import unittest
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import requests

from app.conectores import HttpRespConector
from app.tiktok_ads_operacao import (
    BUDGET_MODE_TOTAL,
    ErroTikTokAds,
    LOCATION_BRASIL,
    ORCAMENTO_MAX_CENTAVOS,
    ORCAMENTO_MIN_CENTAVOS,
    STATUS_ATIVO,
    STATUS_PAUSADO,
    TIKTOK_API_HOST,
    TIKTOK_API_VERSION,
    TikTokAdsOperacao,
    _transport_padrao_tiktok,
    _validar_url_tiktok_fixa,
)

TOKEN_SINTETICO = "tt-token-sintetico-super-secreto-99887766"
CONTA_ID = "7123456789012345678"
OUTRA_CONTA_ID = "7999999999999999999"
BC_ID = "7000000000000000001"
IDENTITY_ID = "7200000000000000111"
VIDEO_ID = "v10033g50000sintetico001"
COVER_IMAGE_ID = "im10033g50000capa001"


def _resp_tiktok(
    data: Any = None,
    *,
    code: int = 0,
    message: str = "OK",
    request_id: str = "20261210143000ABCDEF01",
    http_status: int = 200,
    headers: dict[str, str] | None = None,
) -> HttpRespConector:
    corpo = {
        "code": code,
        "message": message,
        "request_id": request_id,
        "data": {} if data is None else data,
    }
    return HttpRespConector(
        status_code=http_status,
        body=json.dumps(corpo, ensure_ascii=False).encode("utf-8"),
        headers=headers or {"content-type": "application/json"},
    )


def _cred_base(**overrides: Any) -> dict[str, Any]:
    cred: dict[str, Any] = {
        "access_token": TOKEN_SINTETICO,
        "advertiser_id": CONTA_ID,
        "identity_authorized_bc_id": BC_ID,
    }
    cred.update(overrides)
    return cred


def _spec_base(**overrides: Any) -> dict[str, Any]:
    detalhes_override = overrides.pop("detalhes", None)
    spec: dict[str, Any] = {
        "marca": "cafe-aurora",
        "nome": "Trafego Aurora Dezembro",
        "url": "https://aurora.exemplo.com.br/oferta-tiktok",
        "inicio": "2026-12-15T09:00:00-03:00",
        "fim": "2026-12-22T20:59:59-03:00",
        "teto_centavos": 50000,
        "detalhes": {
            "video_id": VIDEO_ID,
            "identity_id": IDENTITY_ID,
            "identity_type": "BC_AUTH_TT",
            "identity_authorized_bc_id": BC_ID,
            "texto_anuncio": "Prepare um café melhor em casa com o Café Aurora.",
            "cta": "LEARN_MORE",
            "cover_image_id": COVER_IMAGE_ID,
            "location_ids": [LOCATION_BRASIL],
            "age_groups": ["AGE_25_34", "AGE_35_44"],
            "gender": "GENDER_UNLIMITED",
            "billing_event": "CPC",
        },
    }
    if detalhes_override is not None:
        if isinstance(detalhes_override, dict):
            spec["detalhes"].update(detalhes_override)
        else:
            spec["detalhes"] = detalhes_override
    spec.update(overrides)
    return spec


class ServidorTikTokSintetico:
    """Simulador stateful da TikTok for Business Marketing API v1.3."""

    def __init__(
        self,
        *,
        conta_id: str = CONTA_ID,
        moeda: str = "BRL",
        status_conta: str = "STATUS_ENABLE",
        timezone: str = "America/Sao_Paulo",
    ) -> None:
        self.conta_id = conta_id
        self.conta: dict[str, Any] = {
            "advertiser_id": conta_id,
            "name": "Conta Sintetica Aurora BRL",
            "currency": moeda,
            "status": status_conta,
            "timezone": timezone,
        }
        self.identidades: list[dict[str, Any]] = [
            {
                "identity_id": IDENTITY_ID,
                "identity_type": "BC_AUTH_TT",
                "identity_authorized_bc_id": BC_ID,
                "display_name": "Café Aurora Oficial",
                "available_status": "AVAILABLE",
            }
        ]
        self.videos: dict[str, dict[str, Any]] = {
            VIDEO_ID: {
                "video_id": VIDEO_ID,
                "advertiser_id": conta_id,
                "duration": 18.5,
                "width": 1080,
                "height": 1920,
                "status": "AVAILABLE",
                "is_deleted": False,
            }
        }
        self.seq = 1800000000000000000
        self.campanhas: dict[str, dict[str, Any]] = {}
        self.grupos: dict[str, dict[str, Any]] = {}
        self.anuncios: dict[str, dict[str, Any]] = {}
        self.relatorios: list[dict[str, Any]] = []
        self.chamadas: list[dict[str, Any]] = []
        self.hooks: dict[str, Any] = {}

        # Campanha preexistente de outra frente para provar isolamento absoluto
        self.campanha_externa_id = "1700000000000000999"
        self.campanhas[self.campanha_externa_id] = {
            "advertiser_id": conta_id,
            "campaign_id": self.campanha_externa_id,
            "campaign_name": "Outra Campanha Intocavel",
            "objective_type": "TRAFFIC",
            "budget_optimize_on": False,
            "budget_mode": BUDGET_MODE_TOTAL,
            "budget": 900.0,
            "operation_status": STATUS_ATIVO,
            "secondary_status": "CAMPAIGN_STATUS_ENABLE",
        }

    def _prox_id(self) -> str:
        self.seq += 1
        return str(self.seq)

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpRespConector:
        sp = urlsplit(url)
        qs = parse_qs(sp.query)
        payload = json.loads(body.decode("utf-8")) if body else None
        prefixo = f"/open_api/{TIKTOK_API_VERSION}/"
        assert sp.scheme == "https"
        assert sp.hostname == TIKTOK_API_HOST
        assert sp.path.startswith(prefixo)
        assert headers.get("Access-Token") == TOKEN_SINTETICO
        assert "access_token" not in qs

        endpoint = sp.path[len(prefixo):]
        self.chamadas.append(
            {
                "method": method,
                "endpoint": endpoint,
                "url": url,
                "qs": qs,
                "headers": dict(headers),
                "json": payload,
                "timeout": timeout,
            }
        )

        if endpoint in self.hooks:
            hook = self.hooks[endpoint]
            if callable(hook):
                res_hook = hook(method, endpoint, qs, payload)
                if res_hook is not None:
                    return res_hook
            elif isinstance(hook, Exception):
                raise hook
            else:
                return hook

        if method == "GET" and endpoint == "advertiser/info/":
            adv_ids = json.loads(qs["advertiser_ids"][0])
            lista = [copy.deepcopy(self.conta)] if self.conta["advertiser_id"] in adv_ids else []
            return _resp_tiktok({"list": lista})

        if method == "GET" and endpoint == "identity/get/":
            itype = qs.get("identity_type", [""])[0]
            filtradas = [i for i in self.identidades if not itype or i["identity_type"] == itype]
            return _resp_tiktok(
                {
                    "identity_list": copy.deepcopy(filtradas),
                    "page_info": {"page": 1, "page_size": 100, "total_number": len(filtradas), "total_page": 1},
                }
            )

        if method == "GET" and endpoint == "file/video/ad/info/":
            vids = json.loads(qs["video_ids"][0])
            lista = [copy.deepcopy(self.videos[v]) for v in vids if v in self.videos]
            return _resp_tiktok({"list": lista})

        if method == "POST" and endpoint == "campaign/create/":
            assert isinstance(payload, dict)
            cid = self._prox_id()
            self.campanhas[cid] = {
                "advertiser_id": payload["advertiser_id"],
                "campaign_id": cid,
                "campaign_name": payload["campaign_name"],
                "objective_type": payload["objective_type"],
                "budget_optimize_on": payload["budget_optimize_on"],
                "budget_mode": payload["budget_mode"],
                "budget": payload["budget"],
                "operation_status": payload["operation_status"],
                "secondary_status": "CAMPAIGN_STATUS_DISABLE" if payload["operation_status"] == "DISABLE" else "CAMPAIGN_STATUS_ENABLE",
            }
            return _resp_tiktok({"campaign_id": cid})

        if method == "POST" and endpoint == "adgroup/create/":
            assert isinstance(payload, dict)
            gid = self._prox_id()
            self.grupos[gid] = {
                "advertiser_id": payload["advertiser_id"],
                "campaign_id": payload["campaign_id"],
                "adgroup_id": gid,
                "adgroup_name": payload["adgroup_name"],
                "promotion_type": payload["promotion_type"],
                "placement_type": payload["placement_type"],
                "placements": list(payload["placements"]),
                "location_ids": list(payload["location_ids"]),
                "age_groups": list(payload["age_groups"]),
                "gender": payload["gender"],
                "budget_mode": payload["budget_mode"],
                "budget": payload["budget"],
                "schedule_type": payload["schedule_type"],
                "schedule_start_time": payload["schedule_start_time"],
                "schedule_end_time": payload["schedule_end_time"],
                "optimization_goal": payload["optimization_goal"],
                "billing_event": payload["billing_event"],
                "bid_type": payload["bid_type"],
                "pacing": payload["pacing"],
                "operation_status": payload["operation_status"],
                "secondary_status": "ADGROUP_STATUS_DISABLE" if payload["operation_status"] == "DISABLE" else "ADGROUP_STATUS_ENABLE",
            }
            return _resp_tiktok({"adgroup_id": gid})

        if method == "POST" and endpoint == "ad/create/":
            assert isinstance(payload, dict)
            criativo = payload["creatives"][0]
            aid = self._prox_id()
            grp = self.grupos[payload["adgroup_id"]]
            self.anuncios[aid] = {
                "advertiser_id": payload["advertiser_id"],
                "campaign_id": grp["campaign_id"],
                "adgroup_id": payload["adgroup_id"],
                "ad_id": aid,
                "ad_name": criativo["ad_name"],
                "ad_format": criativo["ad_format"],
                "video_id": criativo["video_id"],
                "image_ids": list(criativo.get("image_ids") or []),
                "ad_text": criativo["ad_text"],
                "call_to_action": criativo["call_to_action"],
                "landing_page_url": criativo["landing_page_url"],
                "identity_id": criativo["identity_id"],
                "identity_type": criativo["identity_type"],
                "identity_authorized_bc_id": criativo.get("identity_authorized_bc_id"),
                "operation_status": criativo["operation_status"],
                "secondary_status": "AD_STATUS_DISABLE" if criativo["operation_status"] == "DISABLE" else "AD_STATUS_ENABLE",
            }
            return _resp_tiktok({"ad_ids": [aid]})

        if method == "GET" and endpoint == "campaign/get/":
            filt = json.loads(qs["filtering"][0])
            cids = set(filt.get("campaign_ids") or [])
            lista = [copy.deepcopy(c) for k, c in self.campanhas.items() if k in cids]
            return _resp_tiktok(
                {"list": lista, "page_info": {"page": 1, "page_size": 100, "total_number": len(lista), "total_page": 1}}
            )

        if method == "GET" and endpoint == "adgroup/get/":
            filt = json.loads(qs["filtering"][0])
            cids = set(filt.get("campaign_ids") or [])
            lista = [copy.deepcopy(g) for g in self.grupos.values() if g["campaign_id"] in cids]
            return _resp_tiktok(
                {"list": lista, "page_info": {"page": 1, "page_size": 100, "total_number": len(lista), "total_page": 1}}
            )

        if method == "GET" and endpoint == "ad/get/":
            filt = json.loads(qs["filtering"][0])
            cids = set(filt.get("campaign_ids") or [])
            lista = [copy.deepcopy(a) for a in self.anuncios.values() if a["campaign_id"] in cids]
            return _resp_tiktok(
                {"list": lista, "page_info": {"page": 1, "page_size": 100, "total_number": len(lista), "total_page": 1}}
            )

        if method == "POST" and endpoint == "campaign/status/update/":
            assert isinstance(payload, dict)
            for cid in payload["campaign_ids"]:
                self.campanhas[cid]["operation_status"] = payload["operation_status"]
                self.campanhas[cid]["secondary_status"] = (
                    "CAMPAIGN_STATUS_ENABLE" if payload["operation_status"] == "ENABLE" else "CAMPAIGN_STATUS_DISABLE"
                )
            return _resp_tiktok({"campaign_ids": payload["campaign_ids"], "status": payload["operation_status"]})

        if method == "POST" and endpoint == "adgroup/status/update/":
            assert isinstance(payload, dict)
            for gid in payload["adgroup_ids"]:
                self.grupos[gid]["operation_status"] = payload["operation_status"]
                self.grupos[gid]["secondary_status"] = (
                    "ADGROUP_STATUS_ENABLE" if payload["operation_status"] == "ENABLE" else "ADGROUP_STATUS_DISABLE"
                )
            return _resp_tiktok({"adgroup_ids": payload["adgroup_ids"], "status": payload["operation_status"]})

        if method == "POST" and endpoint == "ad/status/update/":
            assert isinstance(payload, dict)
            for aid in payload["ad_ids"]:
                self.anuncios[aid]["operation_status"] = payload["operation_status"]
                self.anuncios[aid]["secondary_status"] = (
                    "AD_STATUS_ENABLE" if payload["operation_status"] == "ENABLE" else "AD_STATUS_DISABLE"
                )
            return _resp_tiktok({"ad_ids": payload["ad_ids"], "status": payload["operation_status"]})

        if method == "GET" and endpoint == "report/integrated/get/":
            start_d = qs["start_date"][0]
            end_d = qs["end_date"][0]
            filt_list = json.loads(qs["filtering"][0])
            cids = set(json.loads(filt_list[0]["filter_value"]))
            linhas = [
                copy.deepcopy(r)
                for r in self.relatorios
                if r["dimensions"]["campaign_id"] in cids
                and start_d <= r["dimensions"]["stat_time_day"][:10] <= end_d
            ]
            return _resp_tiktok(
                {
                    "list": linhas,
                    "page_info": {"page": 1, "page_size": 100, "total_number": len(linhas), "total_page": 1},
                }
            )

        raise AssertionError(f"Endpoint inesperado no simulador: {method} {endpoint}")


class TestTikTokAdsOperacao(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. Construção, credencial e segurança básica
    # ------------------------------------------------------------------

    def test_construcao_valida_e_repr_sem_segredo(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        self.assertEqual(op.conta_id, CONTA_ID)
        rep = repr(op)
        self.assertIn(CONTA_ID, rep)
        self.assertNotIn(TOKEN_SINTETICO, rep)

    def test_construcao_recusa_conta_e_credencial_invalidas(self) -> None:
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao(_cred_base(), "abc123")
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao({}, CONTA_ID)
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao({"access_token": "curto"}, CONTA_ID)
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao({"access_token": "token com espaco invalido"}, CONTA_ID)
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao(_cred_base(advertiser_id=OUTRA_CONTA_ID), CONTA_ID)
        with self.assertRaises(ErroTikTokAds):
            TikTokAdsOperacao(_cred_base(), CONTA_ID, timeout=0)

    # ------------------------------------------------------------------
    # 2. verificar_conta()
    # ------------------------------------------------------------------

    def test_verificar_conta_sucesso_brl_ativa(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.verificar_conta()
        self.assertTrue(res["ok"])
        self.assertEqual(res["conta_id"], CONTA_ID)
        self.assertEqual(res["moeda"], "BRL")
        self.assertEqual(res["status"], "STATUS_ENABLE")
        self.assertTrue(res["brl"])
        self.assertTrue(res["ativa"])

    def test_verificar_conta_recusa_moeda_nao_brl_e_conta_inativa(self) -> None:
        srv_usd = ServidorTikTokSintetico(moeda="USD")
        res_usd = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_usd).verificar_conta()
        self.assertFalse(res_usd["ok"])
        self.assertEqual(res_usd["codigo_erro"], "moeda_nao_brl")

        srv_off = ServidorTikTokSintetico(status_conta="STATUS_DISABLE")
        res_off = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_off).verificar_conta()
        self.assertFalse(res_off["ok"])
        self.assertEqual(res_off["codigo_erro"], "conta_inativa")

    # ------------------------------------------------------------------
    # 3. validar() — somente local + GET, jamais POST criador
    # ------------------------------------------------------------------

    def test_validar_sucesso_sem_validate_only_e_zero_posts(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.validar(_spec_base())
        self.assertTrue(res["ok"])
        self.assertFalse(res["validate_only_remoto_suportado"])
        self.assertEqual(res["modo_validacao"], "local_e_get_remoto")
        self.assertEqual(res["metodos_http_usados"], ["GET"])
        self.assertTrue(res["verificacoes"]["local"]["ok"])
        self.assertTrue(res["verificacoes"]["conta"]["ok"])
        self.assertTrue(res["verificacoes"]["identidade"]["ok"])
        self.assertTrue(res["verificacoes"]["video"]["ok"])
        self.assertEqual(res["resumo_normalizado"]["budget_mode"], BUDGET_MODE_TOTAL)
        self.assertEqual(res["resumo_normalizado"]["inicio_utc"], "2026-12-15 12:00:00")
        self.assertEqual(res["resumo_normalizado"]["fim_utc"], "2026-12-22 23:59:59")
        # Garantia absoluta: ZERO chamadas POST durante validar()!
        self.assertTrue(all(c["method"] == "GET" for c in srv.chamadas))
        self.assertEqual(
            [c["endpoint"] for c in srv.chamadas],
            ["advertiser/info/", "identity/get/", "file/video/ad/info/"],
        )
        # Zero objetos criados
        self.assertEqual(len(srv.campanhas), 1)  # apenas a externa preexistente
        self.assertEqual(len(srv.grupos), 0)
        self.assertEqual(len(srv.anuncios), 0)

    def test_validar_recusa_local_sem_chamar_rede(self) -> None:
        casos = [
            _spec_base(marca="Marca Com Espaco"),
            _spec_base(url="http://aurora.exemplo.com.br/oferta"),
            _spec_base(url="https://127.0.0.1/teste"),
            _spec_base(url="https://localhost/teste"),
            _spec_base(inicio="2026-12-15T09:00:00"),  # sem timezone
            _spec_base(inicio="2026-12-22T21:00:00-03:00", fim="2026-12-15T09:00:00-03:00"),
            _spec_base(inicio="2026-12-15T09:00:00.500000-03:00"),
            _spec_base(teto_centavos=True),
            _spec_base(teto_centavos=ORCAMENTO_MIN_CENTAVOS - 1),
            _spec_base(teto_centavos=ORCAMENTO_MAX_CENTAVOS + 1),
            _spec_base(detalhes={"identity_type": "CUSTOMIZED_USER"}),
            _spec_base(detalhes={"age_groups": ["AGE_13_17", "AGE_18_24"]}),
            _spec_base(detalhes={"budget_mode": "BUDGET_MODE_DAY"}),  # chave proibida
            _spec_base(detalhes={"cta": "CLICK_BAIT"}),
            _spec_base(detalhes={"texto_anuncio": "x" * 101}),
        ]
        for spec_inv in casos:
            srv = ServidorTikTokSintetico()
            op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
            res = op.validar(spec_inv)
            self.assertFalse(res["ok"], f"Deveria recusar: {spec_inv}")
            self.assertEqual(res["codigo_erro"], "spec_invalido")
            self.assertFalse(res["verificacoes"]["local"]["ok"])
            self.assertEqual(len(srv.chamadas), 0)

    def test_validar_reporta_granularmente_identidade_ou_video_nao_autorizados(self) -> None:
        srv_sem_id = ServidorTikTokSintetico()
        srv_sem_id.identidades = []
        res1 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_sem_id).validar(_spec_base())
        self.assertFalse(res1["ok"])
        self.assertEqual(res1["codigo_erro"], "identidade_nao_autorizada")
        self.assertTrue(res1["verificacoes"]["local"]["ok"])
        self.assertTrue(res1["verificacoes"]["conta"]["ok"])
        self.assertFalse(res1["verificacoes"]["identidade"]["ok"])
        self.assertFalse(res1["verificacoes"]["video"]["executada"])
        self.assertTrue(all(c["method"] == "GET" for c in srv_sem_id.chamadas))

        srv_sem_vid = ServidorTikTokSintetico()
        srv_sem_vid.videos = {}
        res2 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_sem_vid).validar(_spec_base())
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["codigo_erro"], "video_nao_encontrado")
        self.assertTrue(res2["verificacoes"]["identidade"]["ok"])
        self.assertFalse(res2["verificacoes"]["video"]["ok"])
        self.assertTrue(all(c["method"] == "GET" for c in srv_sem_vid.chamadas))

    # ------------------------------------------------------------------
    # 4. publicar_pausada() — sucesso e falhas parciais seguras
    # ------------------------------------------------------------------

    def test_publicar_pausada_cria_tudo_disable_com_orcamento_total_e_releitura(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()

        res = op.publicar_pausada(spec)
        self.assertTrue(res["ok"])
        self.assertIsInstance(res["id"], str)
        self.assertEqual(res["id"], res["campanha_id"])
        self.assertEqual(res["status"], STATUS_PAUSADO)
        self.assertTrue(res["inspecao"]["integro"])
        self.assertTrue(res["inspecao"]["todos_pausados"])

        cid = res["campanha_id"]
        gid = res["adgroup_id"]
        aid = res["ad_id"]

        # Confirma que os 3 objetos nasceram PAUSADOS e com BUDGET_MODE_TOTAL
        self.assertEqual(srv.campanhas[cid]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.campanhas[cid]["budget_mode"], BUDGET_MODE_TOTAL)
        self.assertFalse(srv.campanhas[cid]["budget_optimize_on"])
        self.assertEqual(srv.campanhas[cid]["budget"], 500.0)

        self.assertEqual(srv.grupos[gid]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[gid]["budget_mode"], BUDGET_MODE_TOTAL)
        self.assertEqual(srv.grupos[gid]["budget"], 500.0)
        self.assertEqual(srv.grupos[gid]["schedule_type"], "SCHEDULE_START_END")
        self.assertEqual(srv.grupos[gid]["schedule_start_time"], "2026-12-15 12:00:00")
        self.assertEqual(srv.grupos[gid]["schedule_end_time"], "2026-12-22 23:59:59")

        self.assertEqual(srv.anuncios[aid]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.anuncios[aid]["video_id"], VIDEO_ID)
        self.assertEqual(srv.anuncios[aid]["identity_id"], IDENTITY_ID)

        # Campanha externa permanece intacta
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)

    def test_publicar_pausada_falha_parcial_no_grupo_contem_campanha_e_bloqueia_repeticao(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["adgroup/create/"] = _resp_tiktok(
            code=40002,
            message="TEXTO_CRU_SENSIVEL_NAO_EXPOR",
            request_id="20261210143099ERRGRP",
        )
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.publicar_pausada(_spec_base())

        self.assertFalse(res["ok"])
        self.assertTrue(res["parcial"])
        self.assertFalse(res["repeticao_automatica_permitida"])
        self.assertEqual(res["etapa_falha"], "criar_grupo")
        self.assertEqual(res["codigo_tiktok"], 40002)
        self.assertNotIn("TEXTO_CRU_SENSIVEL_NAO_EXPOR", json.dumps(res))
        self.assertEqual(res["contencao_pausa"]["campanha"], "pausada")

        cid = res["id"]
        self.assertEqual(srv.campanhas[cid]["operation_status"], STATUS_PAUSADO)
        # Nenhuma alteração na campanha externa
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)

    def test_publicar_pausada_falha_parcial_no_anuncio_contem_campanha_e_grupo(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["ad/create/"] = requests.Timeout(f"timeout com {TOKEN_SINTETICO}")
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.publicar_pausada(_spec_base())

        self.assertFalse(res["ok"])
        self.assertTrue(res["parcial"])
        self.assertTrue(res["incerto"])
        self.assertFalse(res["repeticao_automatica_permitida"])
        self.assertEqual(res["etapa_falha"], "criar_anuncio")
        self.assertNotIn(TOKEN_SINTETICO, json.dumps(res))
        self.assertEqual(res["contencao_pausa"]["campanha"], "pausada")
        self.assertEqual(res["contencao_pausa"]["grupo"], "pausado")

    def test_publicar_pausada_bloqueia_se_releitura_detectar_objeto_ativo(self) -> None:
        srv = ServidorTikTokSintetico()
        # Simula API devolvendo anúncio como ENABLE após criação
        srv.hooks["ad/create/"] = lambda m, e, q, p: (
            srv.anuncios.setdefault(
                "1800000000000099999",
                {
                    "advertiser_id": CONTA_ID,
                    "campaign_id": srv.grupos[p["adgroup_id"]]["campaign_id"],
                    "adgroup_id": p["adgroup_id"],
                    "ad_id": "1800000000000099999",
                    "ad_name": p["creatives"][0]["ad_name"],
                    "ad_format": p["creatives"][0]["ad_format"],
                    "video_id": p["creatives"][0]["video_id"],
                    "image_ids": p["creatives"][0].get("image_ids", []),
                    "ad_text": p["creatives"][0]["ad_text"],
                    "call_to_action": p["creatives"][0]["call_to_action"],
                    "landing_page_url": p["creatives"][0]["landing_page_url"],
                    "identity_id": p["creatives"][0]["identity_id"],
                    "identity_type": p["creatives"][0]["identity_type"],
                    "identity_authorized_bc_id": p["creatives"][0].get("identity_authorized_bc_id"),
                    "operation_status": STATUS_ATIVO,
                    "secondary_status": "AD_STATUS_ENABLE",
                },
            )
            and _resp_tiktok({"ad_ids": ["1800000000000099999"]})
        )
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.publicar_pausada(_spec_base())
        self.assertFalse(res["ok"])
        self.assertTrue(res["parcial"])
        self.assertFalse(res["repeticao_automatica_permitida"])
        self.assertEqual(res["etapa_falha"], "releitura_pos_criacao")
        self.assertEqual(srv.anuncios["1800000000000099999"]["operation_status"], STATUS_PAUSADO)

    # ------------------------------------------------------------------
    # 5. inspecionar() e ativar() — releitura rígida e ordem segura
    # ------------------------------------------------------------------

    def test_ativar_sucesso_ordem_anuncio_grupo_campanha_e_isolamento(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])

        srv.chamadas.clear()
        atv = op.ativar(spec, pub["recibo"])
        self.assertTrue(atv["ok"])
        self.assertEqual(atv["id"], pub["id"])
        self.assertEqual(atv["status"], STATUS_ATIVO)

        posts = [c for c in srv.chamadas if c["method"] == "POST"]
        self.assertEqual(
            [p["endpoint"] for p in posts],
            ["ad/status/update/", "adgroup/status/update/", "campaign/status/update/"],
        )
        self.assertEqual(posts[0]["json"]["ad_ids"], [pub["ad_id"]])
        self.assertEqual(posts[1]["json"]["adgroup_ids"], [pub["adgroup_id"]])
        self.assertEqual(posts[2]["json"]["campaign_ids"], [pub["campanha_id"]])

    def test_ativar_bloqueado_por_divergencia_na_releitura_sem_post(self) -> None:
        cenarios = [
            ("orcamento_diario_grupo", lambda s, p: s.grupos[p["adgroup_id"]].update({"budget_mode": "BUDGET_MODE_DAY"})),
            ("orcamento_centavo_divergente", lambda s, p: s.grupos[p["adgroup_id"]].update({"budget": 500.01})),
            ("cbo_ligado", lambda s, p: s.campanhas[p["campanha_id"]].update({"budget_optimize_on": True})),
            ("moeda_usd", lambda s, p: s.conta.update({"currency": "USD"})),
            ("data_fim_alterada", lambda s, p: s.grupos[p["adgroup_id"]].update({"schedule_end_time": "2026-12-23 23:59:59"})),
            ("url_alterada", lambda s, p: s.anuncios[p["ad_id"]].update({"landing_page_url": "https://outro.example/"})),
            ("video_alterado", lambda s, p: s.anuncios[p["ad_id"]].update({"video_id": "v10033outro999"})),
            ("identidade_alterada", lambda s, p: s.anuncios[p["ad_id"]].update({"identity_id": "7200000000000000999"})),
            ("parente_adgroup_errado", lambda s, p: s.anuncios[p["ad_id"]].update({"adgroup_id": "999999999999"})),
            (
                "anuncio_intruso_extra",
                lambda s, p: s.anuncios.setdefault(
                    "1899999999999999999",
                    {**s.anuncios[p["ad_id"]], "ad_id": "1899999999999999999"},
                ),
            ),
        ]
        for nome_cenario, mutar in cenarios:
            with self.subTest(cenario=nome_cenario):
                srv = ServidorTikTokSintetico()
                op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
                spec = _spec_base()
                pub = op.publicar_pausada(spec)
                self.assertTrue(pub["ok"])

                mutar(srv, pub)
                srv.chamadas.clear()

                insp = op.inspecionar(spec, pub["recibo"])
                self.assertTrue(insp["ok"])
                self.assertFalse(insp["integro"])
                self.assertTrue(len(insp["divergencias"]) >= 1)

                srv.chamadas.clear()
                atv = op.ativar(spec, pub["recibo"])
                self.assertFalse(atv["ok"])
                self.assertEqual(atv["codigo_erro"], "releitura_bloqueou_ativacao")
                # ZERO POSTs de ativação quando releitura detecta divergência!
                self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))

    def test_ativar_falha_parcial_re_pausa_objetos_e_nunca_veicula(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])

        srv.hooks["adgroup/status/update/"] = lambda m, e, q, p: (
            _resp_tiktok(code=50001, message="INTERNAL_RAW_ERROR")
            if p and p.get("operation_status") == STATUS_ATIVO
            else None
        )
        atv = op.ativar(spec, pub["recibo"])
        self.assertFalse(atv["ok"])
        self.assertTrue(atv["parcial"])
        self.assertTrue(atv["incerto"])
        self.assertFalse(atv["repeticao_automatica_permitida"])
        self.assertEqual(atv["etapa_falha"], "ativar_grupo")
        self.assertNotIn("INTERNAL_RAW_ERROR", json.dumps(atv))
        # Todos devem permanecer pausados após contenção
        self.assertEqual(srv.campanhas[pub["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[pub["adgroup_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.anuncios[pub["ad_id"]]["operation_status"], STATUS_PAUSADO)

    # ------------------------------------------------------------------
    # 6. pausar() — ordem segura e isolamento
    # ------------------------------------------------------------------

    def test_pausar_ordem_campanha_grupo_anuncio_e_nao_altera_outras_campanhas(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        atv = op.ativar(spec, pub["recibo"])
        self.assertTrue(atv["ok"])

        srv.chamadas.clear()
        pau = op.pausar(spec, pub["recibo"])
        self.assertTrue(pau["ok"])
        self.assertEqual(pau["id"], pub["id"])
        self.assertEqual(pau["status"], STATUS_PAUSADO)

        posts = [c for c in srv.chamadas if c["method"] == "POST"]
        self.assertEqual(
            [p["endpoint"] for p in posts],
            ["campaign/status/update/", "adgroup/status/update/", "ad/status/update/"],
        )
        self.assertTrue(pau["pai_interrompido"])
        self.assertTrue(pau["pausa_completa"])
        self.assertEqual(pau["pausas_confirmadas"], ["campanha", "grupo", "anuncio"])
        self.assertEqual(pau["filhos_pendentes"], [])
        self.assertEqual(srv.campanhas[pub["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[pub["adgroup_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.anuncios[pub["ad_id"]]["operation_status"], STATUS_PAUSADO)
        # Campanha externa permanece ativa e intocada!
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)

    def test_pausar_recusa_recibo_de_outra_conta(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.pausar(
            _spec_base(),
            {
                "conta_id": OUTRA_CONTA_ID,
                "campanha_id": srv.campanha_externa_id,
                "adgroup_id": "123456",
                "ad_id": "654321",
            },
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["codigo_erro"], "conta_divergente")
        self.assertEqual(len(srv.chamadas), 0)

    # ------------------------------------------------------------------
    # 7. metricas() — filtro estrito, particionamento 30d e rejeição de vazamento
    # ------------------------------------------------------------------

    def test_metricas_agregacao_exata_e_particionamento_acima_30_dias(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base(
            inicio="2026-11-01T00:00:00Z",
            fim="2026-12-10T23:59:59Z",  # 40 dias -> 2 janelas (30 + 10)
        )
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])
        cid = pub["campanha_id"]

        srv.relatorios = [
            {
                "dimensions": {"campaign_id": cid, "stat_time_day": "2026-11-05 00:00:00"},
                "metrics": {"spend": "12.34", "impressions": "1000", "clicks": "40", "reach": "900", "conversion": "2"},
            },
            {
                "dimensions": {"campaign_id": cid, "stat_time_day": "2026-12-05 00:00:00"},
                "metrics": {"spend": "27.66", "impressions": "2000", "clicks": "60", "reach": "1700", "conversion": "3"},
            },
            # Linha de outra campanha não pode aparecer nem contaminar
            {
                "dimensions": {"campaign_id": srv.campanha_externa_id, "stat_time_day": "2026-11-05 00:00:00"},
                "metrics": {"spend": "999.99", "impressions": "99999", "clicks": "9999", "reach": "9999", "conversion": "99"},
            },
        ]

        srv.chamadas.clear()
        met = op.metricas(spec, pub["recibo"])
        self.assertTrue(met["ok"])
        self.assertEqual(met["id"], cid)
        self.assertFalse(met["sem_veiculacao"])
        self.assertEqual(met["totais"]["gasto_centavos"], 4000)  # 12.34 + 27.66 = 40.00 BRL
        self.assertEqual(met["totais"]["impressoes"], 3000)
        self.assertEqual(met["totais"]["cliques"], 100)
        self.assertEqual(met["totais"]["cpc_centavos"], 40)
        self.assertEqual(len(met["diario"]), 2)
        reqs_rel = [c for c in srv.chamadas if c["endpoint"] == "report/integrated/get/"]
        self.assertEqual(len(reqs_rel), 2)

    def test_metricas_rejeita_linha_de_campanha_divergente(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])

        srv.hooks["report/integrated/get/"] = _resp_tiktok(
            {
                "list": [
                    {
                        "dimensions": {"campaign_id": srv.campanha_externa_id, "stat_time_day": "2026-12-16 00:00:00"},
                        "metrics": {"spend": "10.00", "impressions": "100", "clicks": "5", "reach": "90", "conversion": "0"},
                    }
                ],
                "page_info": {"page": 1, "page_size": 100, "total_number": 1, "total_page": 1},
            }
        )
        met = op.metricas(spec, pub["recibo"])
        self.assertFalse(met["ok"])
        self.assertEqual(met["codigo_erro"], "campanha_divergente")

    # ------------------------------------------------------------------
    # 8. Segurança HTTP: redirects, domínio oficial, HTTP 200 code != 0 e zero vazamento
    # ------------------------------------------------------------------

    def test_bloqueio_redirect_3xx_em_get_e_post(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["advertiser/info/"] = HttpRespConector(
            status_code=302,
            body=b"Redirecting to evil",
            headers={"location": "https://evil.example.com/steal"},
        )
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.verificar_conta()
        self.assertFalse(res["ok"])
        self.assertEqual(res["codigo_erro"], "redirect_bloqueado")
        self.assertEqual(res["codigo_http"], 302)
        self.assertNotIn("evil.example.com", json.dumps(res))

        srv2 = ServidorTikTokSintetico()
        srv2.hooks["campaign/create/"] = HttpRespConector(
            status_code=307,
            body=b"",
            headers={"location": "https://business-api.tiktok.com/open_api/v1.3/campaign/create/"},
        )
        res2 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv2).publicar_pausada(_spec_base())
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["codigo_erro"], "redirect_bloqueado")
        self.assertTrue(res2["incerto"])
        self.assertTrue(res2["parcial"])
        self.assertFalse(res2["repeticao_automatica_permitida"])

    def test_validacao_dominio_oficial_e_transporte_padrao(self) -> None:
        # Válido
        url_ok = f"https://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/advertiser/info/"
        self.assertEqual(_validar_url_tiktok_fixa(url_ok), url_ok)

        # Inválidos
        urls_bloqueadas = [
            f"http://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/advertiser/info/",
            f"https://sandbox-ads.tiktok.com/open_api/{TIKTOK_API_VERSION}/advertiser/info/",
            f"https://{TIKTOK_API_HOST}.evil.example/open_api/{TIKTOK_API_VERSION}/advertiser/info/",
            f"https://{TIKTOK_API_HOST}:8443/open_api/{TIKTOK_API_VERSION}/advertiser/info/",
            f"https://user:pass@{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/advertiser/info/",
            f"https://{TIKTOK_API_HOST}/open_api/v1.2/advertiser/info/",
            f"https://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/endpoint/desconhecido/",
            f"https://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/advertiser/info/?access_token=segredo",
            f"https://{TIKTOK_API_HOST}/open_api/{TIKTOK_API_VERSION}/../v1.2/advertiser/info/",
        ]
        for bad in urls_bloqueadas:
            with self.assertRaises(ErroTikTokAds, msg=f"Deveria bloquear: {bad}"):
                _validar_url_tiktok_fixa(bad)

        # Confirma que _transport_padrao_tiktok usa allow_redirects=False e timeout explícito
        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.content = b'{"code":0,"message":"OK","data":{"list":[]}}'
        fake_resp.headers = {"Content-Type": "application/json"}
        with patch("app.tiktok_ads_operacao.requests.request", return_value=fake_resp) as m_req:
            out = _transport_padrao_tiktok("GET", url_ok, {"Access-Token": TOKEN_SINTETICO}, None, 15.0)
            self.assertEqual(out.status_code, 200)
            m_req.assert_called_once()
            _, kwargs = m_req.call_args
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["timeout"], 15.0)
            fake_resp.close.assert_called_once()

    def test_http_200_com_code_nao_zero_nunca_expoe_texto_cru_ou_segredo(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["advertiser/info/"] = _resp_tiktok(
            code=40100,
            message=f"Raw error containing {TOKEN_SINTETICO} and stack trace detail",
            request_id="req com espaco malicioso e segredo",
        )
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        res = op.verificar_conta()

        self.assertFalse(res["ok"])
        self.assertEqual(res["codigo_erro"], "autenticacao_invalida")
        self.assertEqual(res["codigo_tiktok"], 40100)
        self.assertNotIn("request_id", res)  # request_id malicioso descartado
        serializado = json.dumps(res)
        self.assertNotIn(TOKEN_SINTETICO, serializado)
        self.assertNotIn("stack trace", serializado)
        self.assertNotIn("Raw error", serializado)

    def test_erro_rede_nao_vaza_segredo_da_excecao(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["advertiser/info/"] = requests.ConnectionError(
            f"HTTPSConnectionPool failed with Access-Token={TOKEN_SINTETICO}"
        )
        res = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv).verificar_conta()
        self.assertFalse(res["ok"])
        self.assertEqual(res["codigo_erro"], "erro_rede")
        self.assertNotIn(TOKEN_SINTETICO, json.dumps(res))
        self.assertNotIn("HTTPSConnectionPool", json.dumps(res))

    def test_http_502_json_invalido_e_code_booleano_sem_vazar_body(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.hooks["advertiser/info/"] = HttpRespConector(
            status_code=502,
            body=f"<html>Bad Gateway {TOKEN_SINTETICO}</html>".encode("utf-8"),
            headers={"content-type": "text/html"},
        )
        res_502 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv).verificar_conta()
        self.assertFalse(res_502["ok"])
        self.assertEqual(res_502["codigo_erro"], "erro_http")
        self.assertEqual(res_502["codigo_http"], 502)
        self.assertNotIn("Bad Gateway", json.dumps(res_502))
        self.assertNotIn(TOKEN_SINTETICO, json.dumps(res_502))

        srv.hooks["advertiser/info/"] = HttpRespConector(
            status_code=200,
            body=b'{"code": true, "message": "raw", "data": {}}',
            headers={"content-type": "application/json"},
        )
        res_bool = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv).verificar_conta()
        self.assertFalse(res_bool["ok"])
        self.assertEqual(res_bool["codigo_erro"], "resposta_invalida")

        srv.hooks["advertiser/info/"] = HttpRespConector(
            status_code=200,
            body=b"not-json-body",
            headers={"content-type": "text/plain"},
        )
        res_bad = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv).verificar_conta()
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["codigo_erro"], "resposta_invalida")
        self.assertNotIn("not-json-body", json.dumps(res_bad))

    def test_ativar_bloqueado_se_video_ou_identidade_revogados_apos_publicacao(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])

        srv.videos[VIDEO_ID]["is_deleted"] = True
        srv.chamadas.clear()
        atv = op.ativar(spec, pub["recibo"])
        self.assertFalse(atv["ok"])
        self.assertEqual(atv["codigo_erro"], "video_indisponivel")
        self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))

    def test_pausar_falha_parcial_reporta_etapas_concluidas(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(op.ativar(spec, pub["recibo"])["ok"])

        srv.hooks["ad/status/update/"] = _resp_tiktok(code=40004, message="RAW_STATE_ERR")
        pau = op.pausar(spec, pub["recibo"])
        self.assertFalse(pau["ok"])
        self.assertTrue(pau["parcial"])
        self.assertEqual(pau["etapa_falha"], "pausar_anuncio")
        self.assertEqual(pau["etapas_concluidas"], ["pausar_campanha", "pausar_grupo"])
        self.assertNotIn("RAW_STATE_ERR", json.dumps(pau))
        # Campanha e grupo já ficaram pausados para cortar gasto imediatamente
        self.assertEqual(srv.campanhas[pub["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[pub["adgroup_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertTrue(pau["pai_interrompido"])
        self.assertFalse(pau["pausa_completa"])
        self.assertEqual(pau["pausas_confirmadas"], ["campanha", "grupo"])
        self.assertEqual(pau["filhos_pendentes"], ["anuncio"])

    def test_pausar_filho_ausente_pausa_e_confirma_pai_primeiro_sem_afirmar_tres_pausas(self) -> None:
        # Caso 1: anúncio ausente -> pai pausado e confirmado primeiro, grupo verificado pausado, anúncio pendente
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(op.ativar(spec, pub["recibo"])["ok"])

        del srv.anuncios[pub["ad_id"]]
        srv.chamadas.clear()

        pau = op.pausar(spec, pub["recibo"])
        self.assertFalse(pau["ok"])
        self.assertTrue(pau["parcial"])
        self.assertEqual(pau["codigo_erro"], "pausa_parcial_filhos_pendentes")
        self.assertTrue(pau["pai_interrompido"])
        self.assertFalse(pau["pausa_completa"])
        self.assertEqual(pau["pausas_confirmadas"], ["campanha", "grupo"])
        self.assertEqual(pau["filhos_pendentes"], ["anuncio"])
        self.assertEqual(pau["detalhes_filhos_pendentes"]["anuncio"], "ausente")
        self.assertNotIn("status", pau)
        self.assertEqual(
            pau["status_atual"],
            {"campanha": STATUS_PAUSADO, "grupo": STATUS_PAUSADO, "anuncio": ""},
        )
        # Pai e grupo presentes foram realmente pausados; externa segue intacta
        self.assertEqual(srv.campanhas[pub["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[pub["adgroup_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)

        # Confirma ordem exata: pai validado, pausado e reconfirmado ANTES de consultar filhos
        sequencia = [(c["method"], c["endpoint"]) for c in srv.chamadas]
        self.assertEqual(
            sequencia[:3],
            [
                ("GET", "campaign/get/"),
                ("POST", "campaign/status/update/"),
                ("GET", "campaign/get/"),
            ],
        )
        posts = [c["endpoint"] for c in srv.chamadas if c["method"] == "POST"]
        self.assertEqual(posts, ["campaign/status/update/", "adgroup/status/update/"])

        # Caso 2: grupo ausente -> pai pausado e confirmado primeiro, grupo não tocado, anúncio verificado pausado
        srv2 = ServidorTikTokSintetico()
        op2 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv2)
        pub2 = op2.publicar_pausada(spec)
        self.assertTrue(op2.ativar(spec, pub2["recibo"])["ok"])

        del srv2.grupos[pub2["adgroup_id"]]
        srv2.chamadas.clear()

        pau2 = op2.pausar(spec, pub2["recibo"])
        self.assertFalse(pau2["ok"])
        self.assertTrue(pau2["pai_interrompido"])
        self.assertFalse(pau2["pausa_completa"])
        self.assertEqual(pau2["pausas_confirmadas"], ["campanha", "anuncio"])
        self.assertEqual(pau2["filhos_pendentes"], ["grupo"])
        self.assertEqual(pau2["detalhes_filhos_pendentes"]["grupo"], "ausente")
        self.assertEqual(srv2.campanhas[pub2["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv2.anuncios[pub2["ad_id"]]["operation_status"], STATUS_PAUSADO)
        posts2 = [c["endpoint"] for c in srv2.chamadas if c["method"] == "POST"]
        self.assertEqual(posts2, ["campaign/status/update/", "ad/status/update/"])

        # Caso 3: recibo parcial sem IDs de filhos -> ainda pausa e confirma o pai sem deixar veiculando
        srv3 = ServidorTikTokSintetico()
        op3 = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv3)
        pub3 = op3.publicar_pausada(spec)
        self.assertTrue(op3.ativar(spec, pub3["recibo"])["ok"])
        srv3.chamadas.clear()

        pau3 = op3.pausar(
            spec,
            {"conta_id": CONTA_ID, "campanha_id": pub3["campanha_id"], "adgroup_id": None, "ad_id": None},
        )
        self.assertFalse(pau3["ok"])
        self.assertTrue(pau3["pai_interrompido"])
        self.assertFalse(pau3["pausa_completa"])
        self.assertEqual(pau3["pausas_confirmadas"], ["campanha"])
        self.assertEqual(pau3["filhos_pendentes"], ["grupo", "anuncio"])
        self.assertEqual(srv3.campanhas[pub3["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        posts3 = [c["endpoint"] for c in srv3.chamadas if c["method"] == "POST"]
        self.assertEqual(posts3, ["campaign/status/update/"])

    def test_pausar_nao_toca_filho_de_outra_campanha_e_interrompe_pai(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        spec = _spec_base()
        pub = op.publicar_pausada(spec)
        self.assertTrue(op.ativar(spec, pub["recibo"])["ok"])

        # Cria grupo e anúncio pertencentes à campanha externa (outra campanha)
        gid_ext = "1700000000000000888"
        aid_ext = "1700000000000000777"
        srv.grupos[gid_ext] = {
            **copy.deepcopy(srv.grupos[pub["adgroup_id"]]),
            "adgroup_id": gid_ext,
            "campaign_id": srv.campanha_externa_id,
            "operation_status": STATUS_ATIVO,
        }
        srv.anuncios[aid_ext] = {
            **copy.deepcopy(srv.anuncios[pub["ad_id"]]),
            "ad_id": aid_ext,
            "campaign_id": srv.campanha_externa_id,
            "adgroup_id": gid_ext,
            "operation_status": STATUS_ATIVO,
        }

        # Simula API vazando os filhos estrangeiros no GET mesmo filtrando pela campanha alvo
        srv.hooks["adgroup/get/"] = lambda m, e, q, p: _resp_tiktok(
            {
                "list": [copy.deepcopy(srv.grupos[gid_ext])],
                "page_info": {"page": 1, "page_size": 100, "total_number": 1, "total_page": 1},
            }
        )
        srv.hooks["ad/get/"] = lambda m, e, q, p: _resp_tiktok(
            {
                "list": [copy.deepcopy(srv.anuncios[aid_ext])],
                "page_info": {"page": 1, "page_size": 100, "total_number": 1, "total_page": 1},
            }
        )

        srv.chamadas.clear()
        pau = op.pausar(
            spec,
            {
                "conta_id": CONTA_ID,
                "campanha_id": pub["campanha_id"],
                "adgroup_id": gid_ext,
                "ad_id": aid_ext,
            },
        )
        self.assertFalse(pau["ok"])
        self.assertTrue(pau["pai_interrompido"])
        self.assertFalse(pau["pausa_completa"])
        self.assertEqual(pau["pausas_confirmadas"], ["campanha"])
        self.assertEqual(pau["filhos_pendentes"], ["grupo", "anuncio"])
        self.assertEqual(pau["detalhes_filhos_pendentes"]["grupo"], "parentesco_divergente")
        self.assertEqual(pau["detalhes_filhos_pendentes"]["anuncio"], "parentesco_divergente")

        # Pai alvo foi pausado, mas NENHUM filho de outra campanha foi tocado!
        self.assertEqual(srv.campanhas[pub["campanha_id"]]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(srv.grupos[gid_ext]["operation_status"], STATUS_ATIVO)
        self.assertEqual(srv.anuncios[aid_ext]["operation_status"], STATUS_ATIVO)
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)
        posts = [c["endpoint"] for c in srv.chamadas if c["method"] == "POST"]
        self.assertEqual(posts, ["campaign/status/update/"])

    def test_pausar_bloqueia_quando_campanha_ou_conta_remota_divergem_ou_pai_nao_confirma(self) -> None:
        spec = _spec_base()

        # 1. Campanha retornada pertence a OUTRA_CONTA_ID -> zero POSTs
        srv_conta = ServidorTikTokSintetico()
        op_conta = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_conta)
        pub_c = op_conta.publicar_pausada(spec)
        self.assertTrue(op_conta.ativar(spec, pub_c["recibo"])["ok"])
        srv_conta.campanhas[pub_c["campanha_id"]]["advertiser_id"] = OUTRA_CONTA_ID
        srv_conta.chamadas.clear()

        res_c = op_conta.pausar(spec, pub_c["recibo"])
        self.assertFalse(res_c["ok"])
        self.assertFalse(res_c["pai_interrompido"])
        self.assertEqual(res_c["codigo_erro"], "conta_divergente")
        self.assertFalse(any(c["method"] == "POST" for c in srv_conta.chamadas))

        # 2. campaign/get/ retorna campaign_id de outra campanha -> zero POSTs
        srv_cid = ServidorTikTokSintetico()
        op_cid = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_cid)
        pub_id = op_cid.publicar_pausada(spec)
        self.assertTrue(op_cid.ativar(spec, pub_id["recibo"])["ok"])
        srv_cid.hooks["campaign/get/"] = _resp_tiktok(
            {
                "list": [copy.deepcopy(srv_cid.campanhas[srv_cid.campanha_externa_id])],
                "page_info": {"page": 1, "page_size": 100, "total_number": 1, "total_page": 1},
            }
        )
        srv_cid.chamadas.clear()

        res_id = op_cid.pausar(spec, pub_id["recibo"])
        self.assertFalse(res_id["ok"])
        self.assertFalse(res_id["pai_interrompido"])
        self.assertEqual(res_id["codigo_erro"], "campanha_divergente")
        self.assertFalse(any(c["method"] == "POST" for c in srv_cid.chamadas))
        self.assertEqual(srv_cid.campanhas[srv_cid.campanha_externa_id]["operation_status"], STATUS_ATIVO)

        # 3. Pai não confirma DISABLE na releitura -> não prossegue para filhos
        srv_nc = ServidorTikTokSintetico()
        op_nc = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv_nc)
        pub_nc = op_nc.publicar_pausada(spec)
        self.assertTrue(op_nc.ativar(spec, pub_nc["recibo"])["ok"])
        srv_nc.hooks["campaign/status/update/"] = lambda m, e, q, p: _resp_tiktok(
            {"campaign_ids": p["campaign_ids"], "status": p["operation_status"]}
        )  # finge sucesso sem alterar estado remoto (continua ENABLE)
        srv_nc.chamadas.clear()

        res_nc = op_nc.pausar(spec, pub_nc["recibo"])
        self.assertFalse(res_nc["ok"])
        self.assertFalse(res_nc["pai_interrompido"])
        self.assertEqual(res_nc["codigo_erro"], "pausa_nao_confirmada")
        self.assertEqual(res_nc["pausas_confirmadas"], [])
        self.assertEqual(res_nc["status_atual"]["campanha"], STATUS_ATIVO)
        posts_nc = [c["endpoint"] for c in srv_nc.chamadas if c["method"] == "POST"]
        self.assertEqual(posts_nc, ["campaign/status/update/"])

    def test_inspecionar_e_conter_campanha_pai_conciliacao_criacao_parcial(self) -> None:
        srv = ServidorTikTokSintetico()
        # Simula criação parcial (campanha criada, grupo falha)
        srv.hooks["adgroup/create/"] = _resp_tiktok(code=40002, message="RAW_GROUP_FAIL")
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        pub_parcial = op.publicar_pausada(_spec_base())
        self.assertFalse(pub_parcial["ok"])
        self.assertTrue(pub_parcial["parcial"])
        cid = pub_parcial["id"]

        # Simula pai reativado externamente para testar inspeção ENABLE e contenção DISABLE
        srv.campanhas[cid]["operation_status"] = STATUS_ATIVO
        srv.chamadas.clear()

        insp_en = op.inspecionar_campanha_pai(cid)
        self.assertTrue(insp_en["ok"])
        self.assertEqual(insp_en["conta_id"], CONTA_ID)
        self.assertEqual(insp_en["id"], cid)
        self.assertEqual(insp_en["status"], STATUS_ATIVO)
        self.assertTrue(all(c["method"] == "GET" for c in srv.chamadas))
        self.assertEqual([c["endpoint"] for c in srv.chamadas], ["campaign/get/"])

        srv.chamadas.clear()
        cont = op.conter_campanha_pai(cid)
        self.assertTrue(cont["ok"])
        self.assertEqual(cont["conta_id"], CONTA_ID)
        self.assertEqual(cont["id"], cid)
        self.assertEqual(cont["status"], STATUS_PAUSADO)
        self.assertEqual(srv.campanhas[cid]["operation_status"], STATUS_PAUSADO)
        # Apenas consulta do pai -> pausa DISABLE do pai -> releitura do pai (nenhuma ativação nem outra mutação)
        self.assertEqual(
            [(c["method"], c["endpoint"]) for c in srv.chamadas],
            [
                ("GET", "campaign/get/"),
                ("POST", "campaign/status/update/"),
                ("GET", "campaign/get/"),
            ],
        )
        post_cont = [c for c in srv.chamadas if c["method"] == "POST"][0]
        self.assertEqual(post_cont["json"]["operation_status"], STATUS_PAUSADO)
        self.assertEqual(post_cont["json"]["campaign_ids"], [cid])
        self.assertEqual(srv.campanhas[srv.campanha_externa_id]["operation_status"], STATUS_ATIVO)

        # Nova inspeção confirma DISABLE sem POST
        srv.chamadas.clear()
        insp_dis = op.inspecionar_campanha_pai(cid)
        self.assertTrue(insp_dis["ok"])
        self.assertEqual(insp_dis["conta_id"], CONTA_ID)
        self.assertEqual(insp_dis["id"], cid)
        self.assertEqual(insp_dis["status"], STATUS_PAUSADO)
        self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))

    def test_inspecionar_e_conter_campanha_pai_rejeitam_conta_campanha_erradas_e_pausa_nao_confirmada(self) -> None:
        srv = ServidorTikTokSintetico()
        op = TikTokAdsOperacao(_cred_base(), CONTA_ID, transport=srv)
        cid_ok = "1800000000000012345"
        srv.campanhas[cid_ok] = {
            "advertiser_id": CONTA_ID,
            "campaign_id": cid_ok,
            "campaign_name": "Pai Parcial",
            "objective_type": "TRAFFIC",
            "budget_optimize_on": False,
            "budget_mode": BUDGET_MODE_TOTAL,
            "budget": 500.0,
            "operation_status": STATUS_ATIVO,
            "secondary_status": "CAMPAIGN_STATUS_ENABLE",
        }

        # 1. ID inválido -> zero chamadas
        for metodo in (op.inspecionar_campanha_pai, op.conter_campanha_pai):
            srv.chamadas.clear()
            r_inv = metodo("id-nao-numerico")
            self.assertFalse(r_inv["ok"])
            self.assertEqual(r_inv["conta_id"], CONTA_ID)
            self.assertEqual(r_inv["id"], "")
            self.assertEqual(r_inv["status"], "")
            self.assertEqual(r_inv["codigo_erro"], "id_invalido")
            self.assertEqual(len(srv.chamadas), 0)

        # 2. Campanha inexistente -> zero POSTs
        for metodo in (op.inspecionar_campanha_pai, op.conter_campanha_pai):
            srv.chamadas.clear()
            r_nf = metodo("1999999999999999999")
            self.assertFalse(r_nf["ok"])
            self.assertEqual(r_nf["conta_id"], CONTA_ID)
            self.assertEqual(r_nf["id"], "1999999999999999999")
            self.assertEqual(r_nf["status"], "")
            self.assertEqual(r_nf["codigo_erro"], "campanha_nao_encontrada")
            self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))

        # 3. Advertiser errado na resposta -> zero POSTs
        srv.campanhas[cid_ok]["advertiser_id"] = OUTRA_CONTA_ID
        for metodo in (op.inspecionar_campanha_pai, op.conter_campanha_pai):
            srv.chamadas.clear()
            r_adv = metodo(cid_ok)
            self.assertFalse(r_adv["ok"])
            self.assertEqual(r_adv["conta_id"], CONTA_ID)
            self.assertEqual(r_adv["id"], cid_ok)
            self.assertEqual(r_adv["status"], "")
            self.assertEqual(r_adv["codigo_erro"], "conta_divergente")
            self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))
        srv.campanhas[cid_ok]["advertiser_id"] = CONTA_ID

        # 4. campaign_id divergente retornado pela API -> zero POSTs
        srv.hooks["campaign/get/"] = _resp_tiktok(
            {
                "list": [copy.deepcopy(srv.campanhas[srv.campanha_externa_id])],
                "page_info": {"page": 1, "page_size": 100, "total_number": 1, "total_page": 1},
            }
        )
        for metodo in (op.inspecionar_campanha_pai, op.conter_campanha_pai):
            srv.chamadas.clear()
            r_cid = metodo(cid_ok)
            self.assertFalse(r_cid["ok"])
            self.assertEqual(r_cid["conta_id"], CONTA_ID)
            self.assertEqual(r_cid["id"], cid_ok)
            self.assertEqual(r_cid["status"], "")
            self.assertEqual(r_cid["codigo_erro"], "campanha_divergente")
            self.assertFalse(any(c["method"] == "POST" for c in srv.chamadas))
        srv.hooks.pop("campaign/get/")

        # 5. conter_campanha_pai falha se releitura mantiver ENABLE
        srv.hooks["campaign/status/update/"] = lambda m, e, q, p: _resp_tiktok(
            {"campaign_ids": p["campaign_ids"], "status": p["operation_status"]}
        )
        r_nc = op.conter_campanha_pai(cid_ok)
        self.assertFalse(r_nc["ok"])
        self.assertEqual(r_nc["conta_id"], CONTA_ID)
        self.assertEqual(r_nc["id"], cid_ok)
        self.assertEqual(r_nc["status"], STATUS_ATIVO)
        self.assertEqual(r_nc["codigo_erro"], "pausa_nao_confirmada")

    def test_identidade_tt_user_sem_bc_id_e_ad_ids_em_formato_objeto(self) -> None:
        srv = ServidorTikTokSintetico()
        srv.identidades = [
            {
                "identity_id": "tt-user-001",
                "identity_type": "TT_USER",
                "display_name": "Aurora TikTok",
                "available_status": "AVAILABLE",
            }
        ]
        cred = {"access_token": TOKEN_SINTETICO}
        spec = _spec_base(
            detalhes={
                "identity_id": "tt-user-001",
                "identity_type": "TT_USER",
                "identity_authorized_bc_id": None,
                "cover_image_id": None,
            }
        )
        # Simula resposta alternativa da v1.3 com lista de dicts em ad_ids
        def criar_ad_dict(m: str, e: str, q: Any, p: dict[str, Any]) -> HttpRespConector:
            aid = "1800000000000077777"
            cr = p["creatives"][0]
            grp = srv.grupos[p["adgroup_id"]]
            srv.anuncios[aid] = {
                "advertiser_id": CONTA_ID,
                "campaign_id": grp["campaign_id"],
                "adgroup_id": p["adgroup_id"],
                "ad_id": aid,
                "ad_name": cr["ad_name"],
                "ad_format": cr["ad_format"],
                "video_id": cr["video_id"],
                "ad_text": cr["ad_text"],
                "call_to_action": cr["call_to_action"],
                "landing_page_url": cr["landing_page_url"],
                "identity_id": cr["identity_id"],
                "identity_type": cr["identity_type"],
                "operation_status": cr["operation_status"],
            }
            return _resp_tiktok({"ad_ids": [{"ad_id": aid}]})

        srv.hooks["ad/create/"] = criar_ad_dict
        op = TikTokAdsOperacao(cred, CONTA_ID, transport=srv)
        pub = op.publicar_pausada(spec)
        self.assertTrue(pub["ok"])
        self.assertEqual(pub["ad_id"], "1800000000000077777")


if __name__ == "__main__":
    unittest.main()
