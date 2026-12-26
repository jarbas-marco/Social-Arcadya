"""Bateria sintética do adaptador oficial Meta Graph Marketing API (`app/meta_ads_api.py`).

Todos os testes operam 100% offline via transporte HTTP injetado e fixtures sintéticas,
sem credenciais reais, rede externa ou estado vivo.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from app import conectores
from app.conectores import HttpRespConector
from app.meta_ads_api import (
    CATEGORIAS_ESPECIAIS_SUPORTADAS,
    ErroMetaAds,
    META_ADS_MAX_PAGINAS,
    META_GRAPH_VERSION,
    MetaAdsAPI,
    OBJETIVOS_SUPORTADOS,
    ORCAMENTO_MAX_CENTAVOS,
    ORCAMENTO_MIN_CENTAVOS,
    gerar_capa_video_png,
)

from app import meta_ads_api

meta_ads_api._dormir = lambda _s: None  # releitura da Meta sem espera real nos testes

TOKEN_SINTETICO = "token-teste-sintetico-meta-ads-0001"
CONTA_NUM = "9876543210"
CONTA_ACT = f"act_{CONTA_NUM}"
OUTRA_CONTA_NUM = "1112223334"


def _resp_json(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> HttpRespConector:
    return HttpRespConector(
        status_code=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers or {"content-type": "application/json"},
    )


def _spec_base(objetivo: str = "trafego", **overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "nome": "Lancamento Aurora Q4",
        "objetivo": objetivo,
        "pagina_id": "100200300400",
        "instagram_id": "178414000012345",
        "url_destino": "https://aurora.exemplo.com.br/oferta",
        "orcamento_centavos": 50000,
        "inicio": "2026-12-15T09:00:00-03:00",
        "fim": "2026-12-22T23:59:59-03:00",
        "paises": ["BR"],
        "idade_min": 21,
        "idade_max": 55,
        "categoria_especial": "nenhuma",
        "variantes": [
            {
                "nome": "Criativo Imagem 01",
                "mensagem": "Prepare um café melhor com o Café Aurora.",
                "titulo": "Teste gratis por 7 dias",
                "cta": "LEARN_MORE",
                "tipo": "imagem",
            }
        ],
    }
    if objetivo == "vendas":
        spec["pixel_id"] = "900666777888"
        spec["evento"] = "PURCHASE"
        spec["variantes"][0]["cta"] = "SHOP_NOW"
    elif objetivo == "leads":
        spec["pixel_id"] = "900666777888"
        spec["evento"] = "LEAD"
        spec["variantes"][0]["cta"] = "SIGN_UP"
    elif objetivo == "instalacoes":
        spec["app_id"] = "444333222111"
        spec["loja_url"] = "https://apps.apple.com/br/app/aurora/id1234567890"
        spec["variantes"][0]["cta"] = "INSTALL_MOBILE_APP"
    spec.update(overrides)
    return spec


class ServidorMetaSintetico:
    """Simulador stateful da Meta Graph Marketing API v25.0 para testes de operação."""

    def __init__(
        self,
        *,
        conta_num: str = CONTA_NUM,
        account_status: int = 1,
        currency: str = "BRL",
        timezone_name: str = "America/Sao_Paulo",
    ) -> None:
        self.conta_num = conta_num
        self.conta_act = f"act_{conta_num}"
        self.conta = {
            "id": self.conta_act,
            "account_status": account_status,
            "currency": currency,
            "timezone_name": timezone_name,
        }
        self.seq = 100000
        self.campanhas: dict[str, dict[str, Any]] = {}
        self.conjuntos: dict[str, dict[str, Any]] = {}
        self.criativos: dict[str, dict[str, Any]] = {}
        self.anuncios: dict[str, dict[str, Any]] = {}
        self.insights_por_campanha: dict[str, list[dict[str, Any]]] = {}
        self.chamadas: list[dict[str, Any]] = []
        self.pagina_tamanho = 100

    def _proximo_id(self) -> str:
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
        payload = None
        if body and headers.get("Content-Type", "").startswith("application/json"):
            payload = json.loads(body.decode("utf-8"))

        self.chamadas.append(
            {
                "method": method,
                "url": url,
                "path": sp.path,
                "qs": qs,
                "headers": dict(headers),
                "body": body,
                "json": payload,
                "timeout": timeout,
            }
        )

        # Valida cabeçalho Bearer e ausência de access_token em query string
        assert headers.get("Authorization") == f"Bearer {TOKEN_SINTETICO}"
        assert "access_token" not in qs

        prefixo = f"/{META_GRAPH_VERSION}/"
        assert sp.scheme == "https"
        assert sp.hostname == "graph.facebook.com"
        assert sp.path.startswith(prefixo)
        rel = sp.path[len(prefixo):]

        if method == "GET" and rel == self.conta_act:
            return _resp_json(self.conta)

        if method == "POST" and rel == f"{self.conta_act}/campaigns":
            assert isinstance(payload, dict)
            if payload.get("execution_options") == ["validate_only"]:
                return _resp_json({"success": True})
            cid = self._proximo_id()
            self.campanhas[cid] = {
                "id": cid,
                "account_id": self.conta_num,
                "name": payload["name"],
                "objective": payload["objective"],
                "status": payload["status"],
                "effective_status": payload["status"],
                "configured_status": payload["status"],
                "special_ad_categories": payload["special_ad_categories"],
            }
            return _resp_json({"id": cid})

        if method == "POST" and rel == f"{self.conta_act}/adsets":
            assert isinstance(payload, dict)
            sid = self._proximo_id()
            camp = self.campanhas[payload["campaign_id"]]
            eff = "CAMPAIGN_PAUSED" if camp["status"] == "PAUSED" and payload["status"] == "ACTIVE" else payload["status"]
            self.conjuntos[sid] = {
                "id": sid,
                "account_id": self.conta_num,
                "campaign_id": payload["campaign_id"],
                "name": payload["name"],
                "status": payload["status"],
                "effective_status": eff,
                "configured_status": payload["status"],
                "lifetime_budget": str(payload["lifetime_budget"]),
                "daily_budget": "0",
                "start_time": payload["start_time"],
                "end_time": payload["end_time"],
                "targeting": payload["targeting"],
                "optimization_goal": payload["optimization_goal"],
                "billing_event": payload["billing_event"],
                "destination_type": payload["destination_type"],
            }
            return _resp_json({"id": sid})

        if method == "POST" and rel == f"{self.conta_act}/adimages":
            assert headers.get("Content-Type", "").startswith("multipart/form-data; boundary=")
            assert body and b'name="filename"' in body
            img_hash = f"hashimg{self._proximo_id()}abcdef"
            return _resp_json({"images": {"criativo.png": {"hash": img_hash}}})

        if method == "POST" and rel == f"{self.conta_act}/advideos":
            assert headers.get("Content-Type", "").startswith("multipart/form-data; boundary=")
            assert body and b'name="source"' in body
            vid = self._proximo_id()
            return _resp_json({"id": vid})

        if method == "POST" and rel == f"{self.conta_act}/adcreatives":
            assert isinstance(payload, dict)
            crid = self._proximo_id()
            self.criativos[crid] = {"id": crid, "payload": payload}
            return _resp_json({"id": crid})

        if method == "POST" and rel == f"{self.conta_act}/ads":
            assert isinstance(payload, dict)
            aid = self._proximo_id()
            conj = self.conjuntos[payload["adset_id"]]
            self.anuncios[aid] = {
                "id": aid,
                "account_id": self.conta_num,
                "campaign_id": conj["campaign_id"],
                "adset_id": payload["adset_id"],
                "name": payload["name"],
                "status": payload["status"],
                "effective_status": payload["status"],
                "configured_status": payload["status"],
                "creative": payload["creative"],
            }
            return _resp_json({"id": aid})

        if method == "GET" and rel.endswith("/adsets"):
            camp_id = rel.split("/")[0]
            itens = [
                {"id": c["id"], "account_id": c["account_id"], "campaign_id": c["campaign_id"]}
                for c in self.conjuntos.values()
                if c["campaign_id"] == camp_id
            ]
            return self._paginar_fake(rel, itens, qs)

        if method == "GET" and rel.endswith("/ads"):
            camp_id = rel.split("/")[0]
            itens = [
                {
                    "id": a["id"],
                    "account_id": a["account_id"],
                    "campaign_id": a["campaign_id"],
                    "adset_id": a["adset_id"],
                }
                for a in self.anuncios.values()
                if a["campaign_id"] == camp_id
            ]
            return self._paginar_fake(rel, itens, qs)

        if method == "GET" and rel.endswith("/insights"):
            camp_id = rel.split("/")[0]
            itens = list(self.insights_por_campanha.get(camp_id, []))
            return self._paginar_fake(rel, itens, qs)

        if method == "GET" and "/" not in rel:
            for col in (self.campanhas, self.conjuntos, self.anuncios):
                if rel in col:
                    return _resp_json(col[rel])
            return _resp_json({"error": {"message": "Objeto nao encontrado", "code": 100}}, status=404)

        if method == "POST" and "/" not in rel:
            assert isinstance(payload, dict)
            if rel in self.campanhas:
                if "status" in payload:
                    self.campanhas[rel]["status"] = payload["status"]
                    self.campanhas[rel]["effective_status"] = payload["status"]
                return _resp_json({"success": True})
            if rel in self.conjuntos:
                alvo = self.conjuntos[rel]
                if "status" in payload:
                    alvo["status"] = payload["status"]
                    alvo["effective_status"] = payload["status"]
                if "lifetime_budget" in payload:
                    alvo["lifetime_budget"] = str(payload["lifetime_budget"])
                if "start_time" in payload:
                    alvo["start_time"] = payload["start_time"]
                if "end_time" in payload:
                    alvo["end_time"] = payload["end_time"]
                if "targeting" in payload:
                    alvo["targeting"] = payload["targeting"]
                return _resp_json({"success": True})
            if rel in self.anuncios:
                if "status" in payload:
                    self.anuncios[rel]["status"] = payload["status"]
                    self.anuncios[rel]["effective_status"] = payload["status"]
                return _resp_json({"success": True})

        return _resp_json({"error": {"message": f"Rota sintetica nao mapeada: {method} {rel}"}}, status=404)

    def _paginar_fake(self, rel: str, itens: list[dict[str, Any]], qs: dict[str, list[str]]) -> HttpRespConector:
        tam = self.pagina_tamanho
        offset = 0
        if "after" in qs:
            cursor = qs["after"][0]
            assert cursor.startswith("cur_")
            offset = int(cursor.split("_")[1])
        fatia = itens[offset : offset + tam]
        prox_offset = offset + tam
        if prox_offset < len(itens):
            prox_cursor = f"cur_{prox_offset}"
            # Simula comportamento real da Meta de incluir access_token em paging.next;
            # o cliente deve descarta-lo e reconstruir com cursor limpo.
            token_falso = "EAA" + "X" * 24
            paging: dict[str, Any] = {
                "cursors": {"before": f"cur_{offset}", "after": prox_cursor},
                "next": (
                    f"https://graph.facebook.com/{META_GRAPH_VERSION}/{rel}"
                    f"?access_token={token_falso}&after={prox_cursor}&limit={tam}"
                ),
            }
        else:
            # Ultima pagina ainda pode trazer cursors.after sem 'next' (comportamento real da Meta).
            paging = {"cursors": {"before": f"cur_{offset}", "after": f"cur_fim_{offset}"}}
        return _resp_json({"data": fatia, "paging": paging})


class TestMetaAdsAPIOperacao(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _criar_png_valido(self, nome: str = "arte.png") -> Path:
        return gerar_capa_video_png(self.tmp_dir / nome, largura=640, altura=640)

    def _criar_mp4_valido(self, nome: str = "video.mp4") -> Path:
        caminho = self.tmp_dir / nome
        # Cabecalho ISO-BMFF minimo com box 'ftypisom'
        caminho.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2mp41")
        return caminho

    def test_versao_graph_alinhada_e_construtor_validado(self) -> None:
        self.assertEqual(META_GRAPH_VERSION, conectores.META_GRAPH_VERSION)
        self.assertEqual(CATEGORIAS_ESPECIAIS_SUPORTADAS, ("nenhuma",))
        self.assertEqual(set(OBJETIVOS_SUPORTADOS.keys()), {"trafego", "vendas", "leads", "instalacoes"})

        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_NUM, transport=ServidorMetaSintetico())
        self.assertEqual(api.conta_id, CONTA_ACT)
        self.assertEqual(api.conta_id_numerico, CONTA_NUM)
        self.assertNotIn(TOKEN_SINTETICO, repr(api))

        for conta_invalida in ("", "123", "act_abc", "act_12345/../outro", "act_12345?x=1", "act_١٢٣٤٥"):
            with self.assertRaises(ErroMetaAds):
                MetaAdsAPI(TOKEN_SINTETICO, conta_invalida, transport=ServidorMetaSintetico())

        for token_invalido in ("", "   ", "abc", "tok\nsegredo", "tok segredo"):
            with self.assertRaises(ErroMetaAds):
                MetaAdsAPI(token_invalido, CONTA_ACT, transport=ServidorMetaSintetico())

    def test_verificar_conta_sucesso_e_divergencia(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)
        res = api.verificar_conta()
        self.assertEqual(
            res,
            {
                "id": CONTA_ACT,
                "account_status": 1,
                "currency": "BRL",
                "timezone_name": "America/Sao_Paulo",
            },
        )
        self.assertEqual(srv.chamadas[-1]["qs"]["fields"], ["id,account_status,currency,timezone_name"])

        def transport_outra_conta(*_args: Any) -> tuple[int, bytes]:
            return (
                200,
                json.dumps(
                    {
                        "id": f"act_{OUTRA_CONTA_NUM}",
                        "account_status": 1,
                        "currency": "BRL",
                        "timezone_name": "America/Sao_Paulo",
                    }
                ).encode("utf-8"),
            )

        api_err = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_outra_conta)
        with self.assertRaises(ErroMetaAds):
            api_err.verificar_conta()

    def test_validar_campanha_somente_validate_only_para_todos_objetivos_suportados(self) -> None:
        for objetivo, meta_obj, opt_goal, dest_type in (
            ("trafego", "OUTCOME_TRAFFIC", "LINK_CLICKS", "WEBSITE"),
            ("vendas", "OUTCOME_SALES", "OFFSITE_CONVERSIONS", "WEBSITE"),
            ("leads", "OUTCOME_LEADS", "OFFSITE_CONVERSIONS", "WEBSITE"),
            ("instalacoes", "OUTCOME_APP_PROMOTION", "APP_INSTALLS", "APP"),
        ):
            with self.subTest(objetivo=objetivo):
                srv = ServidorMetaSintetico()
                api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)
                res = api.validar_campanha(_spec_base(objetivo))
                self.assertTrue(res["valido"])
                self.assertEqual(res["modo"], "validate_only")
                self.assertEqual(res["objetivo_meta"], meta_obj)
                self.assertEqual(res["optimization_goal"], opt_goal)
                self.assertEqual(res["destination_type"], dest_type)
                self.assertEqual(srv.campanhas, {})

                post = srv.chamadas[-1]
                self.assertEqual(post["method"], "POST")
                self.assertEqual(post["json"]["status"], "PAUSED")
                self.assertEqual(post["json"]["objective"], meta_obj)
                self.assertEqual(post["json"]["special_ad_categories"], [])
                self.assertIs(post["json"]["is_adset_budget_sharing_enabled"], False)
                self.assertEqual(post["json"]["execution_options"], ["validate_only"])

    def test_falha_fechada_objetivo_categoria_orcamento_datas_urls_e_moeda(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)

        casos_invalidos = [
            _spec_base("engajamento"),
            _spec_base("reconhecimento"),
            _spec_base("trafego", categoria_especial="HOUSING"),
            _spec_base("trafego", categoria_especial="CREDIT"),
            _spec_base("trafego", categoria_especial=""),
            _spec_base("trafego", status="ACTIVE"),
            _spec_base("trafego", url_destino="http://aurora.exemplo.com.br"),
            _spec_base("trafego", url_destino="https://localhost/teste"),
            _spec_base("trafego", url_destino="https://127.0.0.1/teste"),
            _spec_base("trafego", orcamento_centavos=ORCAMENTO_MIN_CENTAVOS - 1),
            _spec_base("trafego", orcamento_centavos=ORCAMENTO_MAX_CENTAVOS + 1),
            _spec_base("trafego", orcamento_centavos=100.5),
            _spec_base("trafego", orcamento_centavos=True),
            _spec_base("trafego", inicio="2026-12-15T09:00:00"),  # sem timezone
            _spec_base("trafego", fim="2026-12-15T08:00:00-03:00"),  # fim <= inicio
            _spec_base("trafego", paises=[]),
            _spec_base("trafego", paises=["BRA"]),
            _spec_base("trafego", idade_min=17),
            _spec_base("trafego", idade_max=66),
            _spec_base("trafego", idade_min=40, idade_max=30),
            _spec_base("vendas", pixel_id=None),
            _spec_base("vendas", evento="EVENTO_INVENTADO"),
            _spec_base("leads", pixel_id="abc"),
            _spec_base("instalacoes", app_id=None),
            _spec_base("instalacoes", loja_url="https://loja-falsa.example.com/app"),
            _spec_base("instalacoes", loja_url="https://play.google.com/store/apps"),
        ]

        for spec_ruim in casos_invalidos:
            with self.assertRaises(ErroMetaAds) as ctx:
                api.validar_campanha(spec_ruim)
            self.assertFalse(ctx.exception.incerto)
        # Nenhuma chamada de rede deve ocorrer quando validacao local falha
        self.assertEqual(srv.chamadas, [])

        # Conta em USD deve falhar fechado
        api_usd = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=ServidorMetaSintetico(currency="USD"))
        with self.assertRaises(ErroMetaAds):
            api_usd.validar_campanha(_spec_base("trafego"))

        # Conta desativada deve falhar fechado
        api_off = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=ServidorMetaSintetico(account_status=2))
        with self.assertRaises(ErroMetaAds):
            api_off.validar_campanha(_spec_base("trafego"))

    def test_fluxo_completo_um_conjunto_multiplos_criativos_imagem_e_video(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)

        spec = _spec_base("vendas")
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)

        # Confirma payload do conjunto: PAUSED, lifetime_budget com end_time, promoted_object e advantage_audience=0
        post_conj = [c for c in srv.chamadas if c["method"] == "POST" and c["path"].endswith("/adsets")][0]
        self.assertEqual(post_conj["json"]["status"], "PAUSED")
        self.assertEqual(post_conj["json"]["lifetime_budget"], 50000)
        self.assertNotIn("daily_budget", post_conj["json"])
        self.assertEqual(post_conj["json"]["end_time"], "2026-12-22T23:59:59-03:00")
        self.assertEqual(post_conj["json"]["optimization_goal"], "OFFSITE_CONVERSIONS")
        self.assertEqual(post_conj["json"]["billing_event"], "IMPRESSIONS")
        self.assertEqual(post_conj["json"]["destination_type"], "WEBSITE")
        self.assertEqual(
            post_conj["json"]["promoted_object"],
            {"pixel_id": "900666777888", "custom_event_type": "PURCHASE"},
        )
        self.assertEqual(
            post_conj["json"]["targeting"],
            {
                "geo_locations": {"countries": ["BR"]},
                "age_min": 21,
                "age_max": 55,
                "targeting_automation": {"advantage_audience": 0},
            },
        )

        # Envia imagem + video + capa gerada
        img_path = self._criar_png_valido("criativo_a.png")
        vid_path = self._criar_mp4_valido("criativo_b.mp4")
        capa_path = self._criar_png_valido("capa_b.png")

        img_hash = api.enviar_midia(img_path, "imagem")
        vid_id = api.enviar_midia(vid_path, "video")
        capa_hash = api.enviar_midia(capa_path, "imagem")

        var_img = {
            "nome": "Anuncio A Imagem",
            "mensagem": "Compre agora com garantia.",
            "titulo": "Oferta Aurora",
            "cta": "SHOP_NOW",
            "tipo": "imagem",
        }
        var_vid = {
            "nome": "Anuncio B Video",
            "mensagem": "Veja o app funcionando em 15 segundos.",
            "titulo": "Conheca o Aurora",
            "descricao": "Teste hoje mesmo",
            "cta": "LEARN_MORE",
            "tipo": "video",
        }

        # Video sem capa_hash deve falhar fechado
        with self.assertRaises(ErroMetaAds):
            api.criar_criativo(spec, var_vid, vid_id, capa_hash=None)

        cria_img_id = api.criar_criativo(spec, var_img, img_hash)
        cria_vid_id = api.criar_criativo(spec, var_vid, vid_id, capa_hash=capa_hash)

        # Verifica object_story_spec de imagem e de video
        oss_img = srv.criativos[cria_img_id]["payload"]["object_story_spec"]
        self.assertEqual(oss_img["page_id"], "100200300400")
        self.assertEqual(oss_img["instagram_user_id"], "178414000012345")
        self.assertEqual(oss_img["link_data"]["image_hash"], img_hash)
        self.assertEqual(oss_img["link_data"]["name"], "Oferta Aurora")
        self.assertEqual(oss_img["link_data"]["call_to_action"]["type"], "SHOP_NOW")

        oss_vid = srv.criativos[cria_vid_id]["payload"]["object_story_spec"]
        self.assertEqual(oss_vid["video_data"]["video_id"], vid_id)
        self.assertEqual(oss_vid["video_data"]["image_hash"], capa_hash)
        self.assertEqual(oss_vid["video_data"]["title"], "Conheca o Aurora")
        self.assertEqual(oss_vid["video_data"]["link_description"], "Teste hoje mesmo")

        # Cria 2 anuncios no MESMO conjunto unico, ambos PAUSED e sem orcamento proprio
        anun_1 = api.criar_anuncio(spec, var_img, conj_id, cria_img_id)
        anun_2 = api.criar_anuncio(spec, var_vid, conj_id, cria_vid_id)
        posts_ads = [c for c in srv.chamadas if c["method"] == "POST" and c["path"].endswith("/ads")]
        self.assertEqual(len(posts_ads), 2)
        for p in posts_ads:
            self.assertEqual(p["json"]["status"], "PAUSED")
            self.assertEqual(p["json"]["adset_id"], conj_id)
            self.assertNotIn("lifetime_budget", p["json"])
            self.assertNotIn("daily_budget", p["json"])

        # Readback completo via estado()
        est_camp = api.estado("campanha", camp_id)
        self.assertEqual(est_camp["id"], camp_id)
        self.assertEqual(est_camp["account_id"], CONTA_NUM)
        self.assertEqual(est_camp["status"], "PAUSED")
        self.assertEqual(est_camp["effective_status"], "PAUSED")

        est_conj = api.estado("conjunto", conj_id)
        for chave in ("id", "account_id", "status", "effective_status", "campaign_id", "lifetime_budget", "daily_budget", "start_time", "end_time", "targeting"):
            self.assertIn(chave, est_conj)
        self.assertEqual(est_conj["campaign_id"], camp_id)
        self.assertEqual(est_conj["lifetime_budget"], "50000")

        est_anun = api.estado("anuncio", anun_1)
        for chave in ("id", "account_id", "status", "effective_status", "campaign_id", "adset_id", "creative"):
            self.assertIn(chave, est_anun)
        self.assertEqual(est_anun["adset_id"], conj_id)
        self.assertEqual(est_anun["creative"], {"creative_id": cria_img_id})

        # Auditoria de membros confirma exatamente 1 conjunto e 2 anuncios
        mem = api.membros(camp_id)
        self.assertEqual(mem, {"conjuntos": [conj_id], "anuncios": [anun_1, anun_2]})

    def test_instalacoes_google_play_e_sem_instagram_opcional(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_base(
            "instalacoes",
            instagram_id=None,
            loja_url="https://play.google.com/store/apps/details?id=br.com.exemplo.aurora",
            paises=None,
            idade_min=None,
            idade_max=None,
        )
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)

        est_conj = api.estado("conjunto", conj_id)
        self.assertEqual(est_conj["targeting"]["geo_locations"]["countries"], ["BR"])
        self.assertEqual(est_conj["targeting"]["age_min"], 18)
        self.assertEqual(est_conj["targeting"]["age_max"], 65)
        self.assertEqual(est_conj["targeting"]["device_platforms"], ["mobile"])
        self.assertEqual(est_conj["targeting"]["user_os"], ["Android"])
        self.assertEqual(est_conj["targeting"]["publisher_platforms"], ["facebook"])

        cria_id = api.criar_criativo(
            spec,
            {"nome": "Play Store 1", "mensagem": "Baixe no Android.", "tipo": "imagem"},
            "hashandroid123456",
        )
        oss = srv.criativos[cria_id]["payload"]["object_story_spec"]
        self.assertNotIn("instagram_user_id", oss)
        self.assertEqual(oss["link_data"]["link"], "https://play.google.com/store/apps/details?id=br.com.exemplo.aurora")
        self.assertEqual(oss["link_data"]["call_to_action"]["type"], "INSTALL_MOBILE_APP")

    def test_editar_conjunto_somente_com_pai_pausado_e_preserva_os_app(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_base("instalacoes")
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)

        res_edit = api.editar_conjunto(
            conj_id,
            {
                "orcamento_centavos": 85000,
                "inicio": "2026-12-16T10:00:00-03:00",
                "fim": "2026-12-25T23:59:59-03:00",
                "paises": ["BR", "PT"],
                "idade_min": 22,
                "idade_max": 50,
            },
        )
        self.assertTrue(res_edit["success"])
        est = api.estado("conjunto", conj_id)
        self.assertEqual(est["lifetime_budget"], "85000")
        self.assertEqual(est["targeting"]["geo_locations"]["countries"], ["BR", "PT"])
        self.assertEqual(est["targeting"]["user_os"], ["iOS"])

        # Recusa daily_budget na edicao
        with self.assertRaises(ErroMetaAds):
            api.editar_conjunto(
                conj_id,
                {
                    "orcamento_centavos": 85000,
                    "daily_budget": 1000,
                    "fim": "2026-12-25T23:59:59-03:00",
                },
            )

        # Recusa fim anterior ao start_time existente quando inicio e omitido
        with self.assertRaises(ErroMetaAds):
            api.editar_conjunto(
                conj_id,
                {
                    "orcamento_centavos": 85000,
                    "fim": "2026-12-15T09:00:00-03:00",
                },
            )

        # Ativa a campanha-pai: edicao do conjunto deve ser bloqueada
        api.definir_status("campanha", camp_id, "ACTIVE")
        with self.assertRaises(ErroMetaAds):
            api.editar_conjunto(
                conj_id,
                {
                    "orcamento_centavos": 90000,
                    "fim": "2026-12-28T23:59:59-03:00",
                },
            )

    def test_definir_status_checa_propriedade_pais_moeda_conta_e_orcamento(self) -> None:
        srv = ServidorMetaSintetico()
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_base("trafego")
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)
        cria_id = api.criar_criativo(spec, spec["variantes"][0], "hashimg123456789")
        anun_id = api.criar_anuncio(spec, spec["variantes"][0], conj_id, cria_id)

        # Ativa anuncio, conjunto e campanha
        self.assertEqual(api.definir_status("anuncio", anun_id, "ACTIVE")["status"], "ACTIVE")
        self.assertEqual(api.definir_status("conjunto", conj_id, "ACTIVE")["status"], "ACTIVE")
        self.assertEqual(api.definir_status("campanha", camp_id, "ACTIVE")["status"], "ACTIVE")

        # Bloqueia status fora de ACTIVE/PAUSED
        for st_invalido in ("DELETED", "ARCHIVED", "active", ""):
            with self.assertRaises(ErroMetaAds):
                api.definir_status("campanha", camp_id, st_invalido)

        # Bloqueia ativacao se conjunto tiver daily_budget > 0 ou sem end_time
        srv.conjuntos[conj_id]["daily_budget"] = "5000"
        with self.assertRaises(ErroMetaAds):
            api.definir_status("conjunto", conj_id, "ACTIVE")
        with self.assertRaises(ErroMetaAds):
            api.definir_status("anuncio", anun_id, "ACTIVE")
        srv.conjuntos[conj_id]["daily_budget"] = "0"

        srv.conjuntos[conj_id]["end_time"] = None
        with self.assertRaises(ErroMetaAds):
            api.definir_status("conjunto", conj_id, "ACTIVE")
        srv.conjuntos[conj_id]["end_time"] = "2026-12-22T23:59:59-03:00"

        # Conta em USD bloqueia ACTIVE, mas permite PAUSED (contencao segura)
        srv.conta["currency"] = "USD"
        with self.assertRaises(ErroMetaAds):
            api.definir_status("campanha", camp_id, "ACTIVE")
        res_pause = api.definir_status("campanha", camp_id, "PAUSED")
        self.assertEqual(res_pause["status"], "PAUSED")
        srv.conta["currency"] = "BRL"

        # Objeto de outra conta sempre falha fechado (tanto ACTIVE quanto PAUSED)
        srv.campanhas[camp_id]["account_id"] = OUTRA_CONTA_NUM
        with self.assertRaises(ErroMetaAds):
            api.definir_status("campanha", camp_id, "PAUSED")
        with self.assertRaises(ErroMetaAds):
            api.definir_status("conjunto", conj_id, "PAUSED")  # falha na checagem do pai
        srv.campanhas[camp_id]["account_id"] = CONTA_NUM

        # Hierarquia inconsistente entre anuncio e conjunto falha fechado
        srv.anuncios[anun_id]["campaign_id"] = "99999999"
        with self.assertRaises(ErroMetaAds):
            api.definir_status("anuncio", anun_id, "PAUSED")

    def test_membros_e_insights_paginacao_por_cursor_sem_ecoar_token(self) -> None:
        srv = ServidorMetaSintetico()
        srv.pagina_tamanho = 2
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=srv)

        spec = _spec_base("trafego")
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)
        cria_id = api.criar_criativo(spec, spec["variantes"][0], "hashimg123456789")

        anuncios_criados = [
            api.criar_anuncio(spec, {**spec["variantes"][0], "nome": f"Anuncio {i}"}, conj_id, cria_id)
            for i in range(5)
        ]

        srv.insights_por_campanha[camp_id] = [
            {
                "campaign_id": camp_id,
                "campaign_name": spec["nome"],
                "adset_id": conj_id,
                "adset_name": f"{spec['nome']} - Conjunto",
                "ad_id": aid,
                "ad_name": f"Anuncio {idx}",
                "date_start": "2026-12-16",
                "date_stop": "2026-12-18",
                "spend": f"{10.5 + idx:.2f}",
                "impressions": str(1000 + idx * 100),
                "reach": str(800 + idx * 80),
                "clicks": str(40 + idx),
                "inline_link_clicks": str(30 + idx),
                "ctr": "3.12",
                "cpc": "0.35",
                "cpm": "10.50",
                "frequency": "1.25",
                "actions": [{"action_type": "link_click", "value": str(30 + idx)}],
                "action_values": [],
            }
            for idx, aid in enumerate(anuncios_criados)
        ]

        mem = api.membros(camp_id)
        self.assertEqual(mem["conjuntos"], [conj_id])
        self.assertEqual(mem["anuncios"], anuncios_criados)

        ins = api.insights(camp_id, "2026-12-16", "2026-12-18")
        self.assertEqual(len(ins), 5)
        self.assertEqual([r["ad_id"] for r in ins], anuncios_criados)
        self.assertEqual(ins[0]["spend"], 10.5)
        self.assertEqual(ins[0]["inline_link_clicks"], 30)

        # Verifica que todas as chamadas paginadas ficaram no mesmo endpoint com cursor 'after' e zero access_token
        chamadas_ins = [c for c in srv.chamadas if c["path"].endswith(f"/{camp_id}/insights")]
        self.assertEqual(len(chamadas_ins), 3)
        self.assertNotIn("after", chamadas_ins[0]["qs"])
        self.assertEqual(chamadas_ins[1]["qs"]["after"], ["cur_2"])
        self.assertEqual(chamadas_ins[2]["qs"]["after"], ["cur_4"])
        for ch in chamadas_ins:
            self.assertNotIn("access_token", ch["url"])
            self.assertEqual(ch["qs"]["level"], ["ad"])

        # Valida datas de insights
        with self.assertRaises(ErroMetaAds):
            api.insights(camp_id, "2026-12-20", "2026-12-18")
        with self.assertRaises(ErroMetaAds):
            api.insights(camp_id, "2025-01-01", "2026-12-31")
        with self.assertRaises(ErroMetaAds):
            api.insights(camp_id, "16/12/2026", "18/12/2026")

    def test_paginacao_bloqueia_host_estranho_endpoint_trocado_e_loop(self) -> None:
        camp_id = "200001"
        estado_camp = {"id": camp_id, "account_id": CONTA_NUM, "status": "PAUSED", "effective_status": "PAUSED"}

        cenarios_maliciosos = [
            # Host externo
            {
                "data": [{"id": "300001", "account_id": CONTA_NUM, "campaign_id": camp_id}],
                "paging": {"cursors": {"after": "c1"}, "next": f"https://evil.example.com/{META_GRAPH_VERSION}/{camp_id}/adsets?after=c1"},
            },
            # Endpoint de outra campanha
            {
                "data": [{"id": "300001", "account_id": CONTA_NUM, "campaign_id": camp_id}],
                "paging": {"cursors": {"after": "c1"}, "next": f"https://graph.facebook.com/{META_GRAPH_VERSION}/999999/adsets?after=c1"},
            },
            # Cursor repetido
            None,
        ]

        for idx, resp_adsets in enumerate(cenarios_maliciosos):
            with self.subTest(cenario=idx):
                def transport_malicioso(method: str, url: str, _h: dict[str, str], _b: bytes | None, _t: float) -> HttpRespConector:
                    path = urlsplit(url).path
                    if path.endswith(f"/{camp_id}"):
                        return _resp_json(estado_camp)
                    if resp_adsets is None:
                        return _resp_json(
                            {
                                "data": [{"id": "300001", "account_id": CONTA_NUM, "campaign_id": camp_id}],
                                "paging": {
                                    "cursors": {"after": "cursor_loop"},
                                    "next": f"https://graph.facebook.com/{META_GRAPH_VERSION}/{camp_id}/adsets?after=cursor_loop",
                                },
                            }
                        )
                    return _resp_json(resp_adsets)

                api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_malicioso)
                with self.assertRaises(ErroMetaAds):
                    api.membros(camp_id)

        # Limite maximo de paginas
        contador = {"n": 0}

        def transport_infinito(method: str, url: str, _h: dict[str, str], _b: bytes | None, _t: float) -> HttpRespConector:
            if urlsplit(url).path.endswith(f"/{camp_id}"):
                return _resp_json(estado_camp)
            contador["n"] += 1
            cur = f"cur_{contador['n']}"
            return _resp_json(
                {
                    "data": [{"id": str(500000 + contador["n"]), "account_id": CONTA_NUM, "campaign_id": camp_id}],
                    "paging": {
                        "cursors": {"after": cur},
                        "next": f"https://graph.facebook.com/{META_GRAPH_VERSION}/{camp_id}/adsets?after={cur}",
                    },
                }
            )

        api_inf = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_infinito)
        with self.assertRaises(ErroMetaAds):
            api_inf.membros(camp_id)
        self.assertEqual(contador["n"], META_ADS_MAX_PAGINAS)

    def test_erro_incerto_em_post_mutavel_vs_certo_em_get_ou_4xx(self) -> None:
        srv = ServidorMetaSintetico()

        # Timeout apos POST de criar_campanha -> incerto=True
        def transport_timeout_post(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST" and urlsplit(url).path.endswith("/campaigns"):
                raise requests.ReadTimeout("tempo esgotado apos envio")
            return srv(method, url, headers, body, timeout)

        api_to = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_timeout_post)
        with self.assertRaises(ErroMetaAds) as ctx_post:
            api_to.criar_campanha(_spec_base("trafego"))
        self.assertTrue(ctx_post.exception.incerto)

        # HTTP 504 apos POST mutavel -> incerto=True
        def transport_504_post(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST" and urlsplit(url).path.endswith("/campaigns"):
                return _resp_json({"error": {"message": "Gateway timeout"}}, status=504)
            return srv(method, url, headers, body, timeout)

        api_504 = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_504_post)
        with self.assertRaises(ErroMetaAds) as ctx_504:
            api_504.criar_campanha(_spec_base("trafego"))
        self.assertTrue(ctx_504.exception.incerto)
        self.assertEqual(ctx_504.exception.codigo_http, 504)

        # HTTP 200 sem id apos POST de criacao -> incerto=True
        def transport_200_sem_id(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST" and urlsplit(url).path.endswith("/campaigns"):
                return _resp_json({}, status=200)
            return srv(method, url, headers, body, timeout)

        api_sem_id = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_200_sem_id)
        with self.assertRaises(ErroMetaAds) as ctx_sem_id:
            api_sem_id.criar_campanha(_spec_base("trafego"))
        self.assertTrue(ctx_sem_id.exception.incerto)

        # HTTP 400 estruturado em POST -> incerto=False + metadados Meta sanitizados (sem vazar token)
        token_vazado_simulado = "EAA" + "Z" * 24

        def transport_400(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST" and urlsplit(url).path.endswith("/campaigns"):
                return _resp_json(
                    {
                        "error": {
                            "message": f"Parametro rejeitado com {TOKEN_SINTETICO} e {token_vazado_simulado}",
                            "type": "OAuthException",
                            "code": 100,
                            "error_subcode": 1815001,
                            "fbtrace_id": "AbCdEf12345",
                        }
                    },
                    status=400,
                )
            return srv(method, url, headers, body, timeout)

        api_400 = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_400)
        with self.assertRaises(ErroMetaAds) as ctx_400:
            api_400.criar_campanha(_spec_base("trafego"))
        self.assertFalse(ctx_400.exception.incerto)
        self.assertEqual(ctx_400.exception.codigo_http, 400)
        self.assertEqual(ctx_400.exception.codigo_meta, 100)
        self.assertEqual(ctx_400.exception.subcodigo_meta, 1815001)
        self.assertEqual(ctx_400.exception.fbtrace_id, "AbCdEf12345")
        self.assertNotIn(TOKEN_SINTETICO, str(ctx_400.exception))
        self.assertNotIn(token_vazado_simulado, str(ctx_400.exception))

        # Timeout em GET ou validate_only -> incerto=False
        def transport_timeout_get(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "GET":
                raise requests.ConnectionError("rede fora")
            return srv(method, url, headers, body, timeout)

        api_get = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_timeout_get)
        with self.assertRaises(ErroMetaAds) as ctx_get:
            api_get.verificar_conta()
        self.assertFalse(ctx_get.exception.incerto)

        def transport_timeout_validate(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST":
                raise requests.ReadTimeout("timeout em validate_only")
            return srv(method, url, headers, body, timeout)

        api_val = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_timeout_validate)
        with self.assertRaises(ErroMetaAds) as ctx_val:
            api_val.validar_campanha(_spec_base("trafego"))
        self.assertFalse(ctx_val.exception.incerto)

    def test_redirecionamento_bloqueado_e_transport_padrao_sem_redirect(self) -> None:
        srv = ServidorMetaSintetico()

        def transport_302(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            if method == "POST":
                return HttpRespConector(302, b"", {"location": "https://evil.example.com/"})
            return srv(method, url, headers, body, timeout)

        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=transport_302)
        with self.assertRaises(ErroMetaAds) as ctx:
            api.criar_campanha(_spec_base("trafego"))
        self.assertTrue(ctx.exception.incerto)
        self.assertEqual(ctx.exception.codigo_http, 302)

        # Valida que transport padrao passa allow_redirects=False e Bearer no cabecalho
        class FakeResp:
            status_code = 200
            content = json.dumps(
                {
                    "id": CONTA_ACT,
                    "account_status": 1,
                    "currency": "BRL",
                    "timezone_name": "America/Sao_Paulo",
                }
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}

            def close(self) -> None:
                pass

        with patch("app.meta_ads_api.requests.request", return_value=FakeResp()) as mock_req:
            api_padrao = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT)
            conta = api_padrao.verificar_conta()
            self.assertEqual(conta["id"], CONTA_ACT)
            mock_req.assert_called_once()
            _, kwargs = mock_req.call_args
            self.assertIs(kwargs["allow_redirects"], False)
            self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {TOKEN_SINTETICO}")
            self.assertTrue(kwargs["url"].startswith(f"https://graph.facebook.com/{META_GRAPH_VERSION}/{CONTA_ACT}"))
            self.assertNotIn("access_token", kwargs["url"])

    def test_validacao_midia_invalida(self) -> None:
        api = MetaAdsAPI(TOKEN_SINTETICO, CONTA_ACT, transport=ServidorMetaSintetico())

        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(self.tmp_dir / "nao_existe.png", "imagem")

        vazio = self.tmp_dir / "vazio.png"
        vazio.write_bytes(b"")
        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(vazio, "imagem")

        falso_png = self.tmp_dir / "falso.png"
        falso_png.write_bytes(b"nao e uma imagem real")
        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(falso_png, "imagem")

        falso_mp4 = self.tmp_dir / "falso.mp4"
        falso_mp4.write_bytes(b"nao e um video mp4")
        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(falso_mp4, "video")

        ext_invalida = self.tmp_dir / "arquivo.gif"
        ext_invalida.write_bytes(b"GIF89a")
        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(ext_invalida, "imagem")

        with self.assertRaises(ErroMetaAds):
            api.enviar_midia(self._criar_png_valido("ok.png"), "audio")


if __name__ == "__main__":
    unittest.main()
