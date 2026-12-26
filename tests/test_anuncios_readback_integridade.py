"""Testes offline de integridade de readback, verba, pertencimento e mutações ambíguas Meta Ads.

Todos os testes são 100% sintéticos e offline, usando um transporte HTTP tipado realista
(`ServidorMetaAdsRealista`) ligado diretamente ao `MetaAdsAPI` real e ao domínio
`app/anuncios_meta.py`, sem rede externa, contas reais ou credenciais reais.
"""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import tempfile
import unittest
from unittest.mock import patch
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, quote_plus, urlsplit

from PIL import Image
import requests

from app.anuncios_meta import (
    AnuncioAcessoNegadoErro,
    AnuncioConflitoErro,
    AnuncioIncertoErro,
    AnuncioMetaErro,
    _parse_int_budget,
    aceitar_botao_trocado,
    _verificar_integridade_remota,
    aplicar_ajuste_campanha,
    aprovar_operacao_campanha,
    ativar_campanha,
    criar_rascunho_campanha,
    editar_campanha_criar_revisao,
    inspecionar_campanha,
    obter_detalhe_campanha,
    pausar_campanha,
    publicar_campanha_pausada,
    registrar_midia_anuncio,
    salvar_credencial_escrita_meta,
    testar_credencial_escrita_meta as validar_credencial_de_teste,
    vincular_pagina_produto,
)
import os
from app.ads_alcada import ARQUIVO as ARQUIVO_ALCADA
from app.auth import autenticar_usuario, criar_usuario
from app.conectores import HttpRespConector, registrar_conector
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from tests.apoio import gravar_publicos, grupos_interesse, item_interesse
from app.meta_ads_api import (
    ErroMetaAds,
    META_GRAPH_VERSION,
    MetaAdsAPI,
    _parse_int_centavos_estrito,
)

from app import meta_ads_api

meta_ads_api._dormir = lambda _s: None  # releitura da Meta sem espera real nos testes

TOKEN_ESCRITA_SINTETICO = "EAASINTETICO_WRITE_TOKEN_TESTE_998877665544332211"
TOKEN_LEITURA_SINTETICO = "META_READ_SYNTH_TOKEN_998877665544"
CONTA_NUM = "9876543210"
CONTA_ACT = f"act_{CONTA_NUM}"
OUTRA_CONTA_NUM = "1122334455"


def _resp_json(payload: Any, status: int = 200, headers: dict[str, str] | None = None) -> HttpRespConector:
    return HttpRespConector(
        status_code=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers or {"content-type": "application/json"},
    )


def _png_bytes(cor: str = "#1E3A8A", size: tuple[int, int] = (320, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, cor).save(buf, format="PNG")
    return buf.getvalue()


def _spec_sintetico(objetivo: str = "trafego", **overrides: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "nome": "Campanha Readback Defensivo",
        "objetivo": objetivo,
        "pagina_id": "100200300400500",
        "instagram_id": "178414000111222",
        "url_destino": "https://produto.exemplo.example/oferta",
        "orcamento_centavos": 50000,
        "inicio": "2026-12-15T09:00:00-03:00",
        "fim": "2026-12-22T23:59:59-03:00",
        "paises": ["BR"],
        "idade_min": 21,
        "idade_max": 55,
        "categoria_especial": "nenhuma",
        "variantes": [
            {
                "nome": "Peca Principal",
                "mensagem": "Texto sintetico de teste para auditoria de readback.",
                "titulo": "Titulo sintetico",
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


@dataclass
class ChamadaHTTP:
    method: str
    url: str
    rel_path: str
    qs: dict[str, list[str]]
    headers: dict[str, str]
    json_body: dict[str, Any] | None
    timeout: float


@dataclass
class ServidorMetaAdsRealista:
    """Transporte HTTP stateful tipado fiel à Graph Marketing API v25.0 para testes offline."""

    token_esperado: str = TOKEN_ESCRITA_SINTETICO
    conta_num: str = CONTA_NUM
    account_status: int = 1
    currency: str = "BRL"
    timezone_name: str = "America/Sao_Paulo"
    seq: int = 200000
    campanhas: dict[str, dict[str, Any]] = field(default_factory=dict)
    conjuntos: dict[str, dict[str, Any]] = field(default_factory=dict)
    criativos: dict[str, dict[str, Any]] = field(default_factory=dict)
    anuncios: dict[str, dict[str, Any]] = field(default_factory=dict)
    chamadas: list[ChamadaHTTP] = field(default_factory=list)
    interceptor: Callable[[ChamadaHTTP, "ServidorMetaAdsRealista"], HttpRespConector | None] | None = None

    @property
    def conta_act(self) -> str:
        return f"act_{self.conta_num}"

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
        payload = None
        if body and headers.get("Content-Type", "").startswith("application/json"):
            payload = json.loads(body.decode("utf-8"))

        assert headers.get("Authorization") == f"Bearer {self.token_esperado}"
        assert "access_token" not in qs
        prefixo = f"/{META_GRAPH_VERSION}/"
        assert sp.scheme == "https" and sp.hostname == "graph.facebook.com"
        assert sp.path.startswith(prefixo)
        rel = sp.path[len(prefixo):]

        chamada = ChamadaHTTP(
            method=method,
            url=url,
            rel_path=rel,
            qs=qs,
            headers=dict(headers),
            json_body=payload,
            timeout=timeout,
        )
        self.chamadas.append(chamada)

        if self.interceptor is not None:
            override = self.interceptor(chamada, self)
            if override is not None:
                return override

        if method == "GET" and rel == f"{self.conta_act}/promote_pages":
            return _resp_json(
                {
                    "data": [
                        {
                            "id": "100200300400500",
                            "name": "Pagina Alfa",
                            "instagram_business_account": {
                                "id": "178414000111222",
                                "username": "produtoalfa",
                            },
                        }
                    ]
                }
            )

        if method == "GET" and rel == self.conta_act:
            return _resp_json(
                {
                    "id": self.conta_act,
                    "account_status": self.account_status,
                    "currency": self.currency,
                    "timezone_name": self.timezone_name,
                }
            )

        if method == "POST" and rel == f"{self.conta_act}/campaigns":
            assert isinstance(payload, dict)
            if payload.get("execution_options") == ["validate_only"]:
                return _resp_json({"success": True})
            cid = self._prox_id()
            self.campanhas[cid] = {
                "id": cid,
                "account_id": self.conta_num,
                "name": payload["name"],
                "objective": payload["objective"],
                "status": payload["status"],
                "effective_status": payload["status"],
                "configured_status": payload["status"],
                "special_ad_categories": list(payload.get("special_ad_categories") or []),
                "daily_budget": None,
                "lifetime_budget": None,
                "is_adset_budget_sharing_enabled": bool(payload.get("is_adset_budget_sharing_enabled", False)),
            }
            return _resp_json({"id": cid})

        if method == "POST" and rel == f"{self.conta_act}/adsets":
            assert isinstance(payload, dict)
            sid = self._prox_id()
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
                "targeting": copy.deepcopy(payload["targeting"]),
                "optimization_goal": payload["optimization_goal"],
                "billing_event": payload["billing_event"],
                "destination_type": payload["destination_type"],
                "promoted_object": copy.deepcopy(payload.get("promoted_object")),
            }
            return _resp_json({"id": sid})

        if method == "POST" and rel == f"{self.conta_act}/adimages":
            return _resp_json({"images": {"peca.png": {"hash": f"imgHash{self._prox_id()}abcd"}}})

        if method == "POST" and rel == f"{self.conta_act}/advideos":
            return _resp_json({"id": self._prox_id()})

        if method == "POST" and rel == f"{self.conta_act}/adcreatives":
            assert isinstance(payload, dict)
            crid = self._prox_id()
            self.criativos[crid] = {"id": crid, "payload": copy.deepcopy(payload)}
            return _resp_json({"id": crid})

        if method == "POST" and rel == f"{self.conta_act}/ads":
            assert isinstance(payload, dict)
            aid = self._prox_id()
            conj = self.conjuntos[payload["adset_id"]]
            cr_id = payload["creative"]["creative_id"]
            self.anuncios[aid] = {
                "id": aid,
                "account_id": self.conta_num,
                "campaign_id": conj["campaign_id"],
                "adset_id": payload["adset_id"],
                "name": payload["name"],
                "status": payload["status"],
                "effective_status": payload["status"],
                "configured_status": payload["status"],
                "creative": {"id": cr_id},
            }
            return _resp_json({"id": aid})

        if method == "GET" and rel.endswith("/adsets"):
            camp_id = rel.split("/")[0]
            itens = [
                {"id": c["id"], "account_id": c["account_id"], "campaign_id": c["campaign_id"]}
                for c in self.conjuntos.values()
                if c["campaign_id"] == camp_id
            ]
            return _resp_json({"data": itens})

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
            return _resp_json({"data": itens})

        if method == "GET" and rel in self.criativos:
            payload_cr = copy.deepcopy(self.criativos[rel]["payload"])
            story = payload_cr["object_story_spec"]
            dados = story.get("link_data") or story.get("video_data") or {}
            botao = dados.get("call_to_action") or {}
            resposta = {
                "id": rel, "account_id": self.conta_num, "object_type": "SHARE", "status": "ACTIVE",
                "title": dados.get("name") or dados.get("title"), "body": dados.get("message"),
                "call_to_action": copy.deepcopy(botao), "call_to_action_type": botao.get("type"),
                "effective_object_story_id": f"{story['page_id']}_{rel}", "instagram_permalink_url": f"https://instagram.example/p/{rel}",
                **payload_cr,
            }
            pedidos = chamada.qs["fields"][0].split(",")  # como na Meta, o que não for pedido não vem
            return _resp_json({k: v for k, v in resposta.items() if k in pedidos})

        if method == "GET" and "/" not in rel:
            for col in (self.campanhas, self.conjuntos, self.anuncios):
                if rel in col:
                    pedidos = chamada.qs["fields"][0].split(",")  # idem
                    return _resp_json({k: copy.deepcopy(v) for k, v in col[rel].items() if k in pedidos})
            return _resp_json({"error": {"message": "Objeto nao encontrado", "code": 100}}, status=404)

        if method == "POST" and "/" not in rel:
            assert isinstance(payload, dict)
            if rel in self.campanhas:
                if "status" in payload:
                    self.campanhas[rel]["status"] = payload["status"]
                    self.campanhas[rel]["effective_status"] = payload["status"]
                    self.campanhas[rel]["configured_status"] = payload["status"]
                return _resp_json({"success": True})
            if rel in self.conjuntos:
                alvo = self.conjuntos[rel]
                if "status" in payload:
                    alvo["status"] = payload["status"]
                    alvo["effective_status"] = payload["status"]
                    alvo["configured_status"] = payload["status"]
                if "lifetime_budget" in payload:
                    alvo["lifetime_budget"] = str(payload["lifetime_budget"])
                if "start_time" in payload:
                    alvo["start_time"] = payload["start_time"]
                if "end_time" in payload:
                    alvo["end_time"] = payload["end_time"]
                if "targeting" in payload:
                    alvo["targeting"] = copy.deepcopy(payload["targeting"])
                if "optimization_goal" in payload:
                    alvo["optimization_goal"] = payload["optimization_goal"]
                return _resp_json({"success": True})
            if rel in self.anuncios:
                if "status" in payload:
                    self.anuncios[rel]["status"] = payload["status"]
                    self.anuncios[rel]["effective_status"] = payload["status"]
                    self.anuncios[rel]["configured_status"] = payload["status"]
                return _resp_json({"success": True})

        return _resp_json({"error": {"message": f"Rota nao mapeada: {method} {rel}"}}, status=404)


class TestBudgetParsingEstrito(unittest.TestCase):
    """Testa correspondência exata em centavos sem coerção/truncamento."""

    def test_parse_int_budget_e_centavos_estrito_rejeitam_coercao_e_truncamento(self) -> None:
        for fn in (_parse_int_budget, _parse_int_centavos_estrito):
            self.assertEqual(fn(0), 0)
            self.assertEqual(fn(50000), 50000)
            self.assertEqual(fn("0"), 0)
            self.assertEqual(fn("50000"), 50000)
            for invalido in (
                None,
                "",
                True,
                False,
                0.0,
                50000.0,
                50000.99,
                -1,
                "-100",
                "+50000",
                " 50000 ",
                "50000.00",
                "50000,00",
                "abc",
                "٥٠٠٠٠",
                {"centavos": 50000},
                [50000],
            ):
                with self.subTest(fn=fn.__name__, invalido=invalido):
                    self.assertIsNone(fn(invalido))


class TestMetaAdsAPIDefensivo(unittest.TestCase):
    """Testes offline de mutações ambíguas, readback, troca de pai e sigilo de token em MetaAdsAPI."""

    def _montar_estrutura_pausada(
        self,
        srv: ServidorMetaAdsRealista,
        objetivo: str = "trafego",
    ) -> tuple[MetaAdsAPI, dict[str, Any], str, str, str, str]:
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_sintetico(objetivo)
        camp_id = api.criar_campanha(spec)
        conj_id = api.criar_conjunto(spec, camp_id)
        cria_id = api.criar_criativo(spec, spec["variantes"][0], "imgHash12345678")
        ad_id = api.criar_anuncio(spec, spec["variantes"][0], conj_id, cria_id)
        return api, spec, camp_id, conj_id, cria_id, ad_id

    def test_criar_conjunto_bloqueia_cbo_e_segundo_conjunto(self) -> None:
        srv = ServidorMetaAdsRealista()
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_sintetico("trafego")
        camp_id = api.criar_campanha(spec)

        # Campanha com CBO (daily_budget, lifetime_budget, budget sharing ou daily_budget ilegível)
        for campo, valor in (
            ("daily_budget", "1000"),
            ("daily_budget", "invalido"),
            ("daily_budget", True),
            ("lifetime_budget", "50000"),
            ("lifetime_budget", 50000.5),
            ("is_adset_budget_sharing_enabled", True),
        ):
            with self.subTest(campo=campo, valor=valor):
                orig = srv.campanhas[camp_id][campo]
                srv.campanhas[camp_id][campo] = valor
                with self.assertRaises(ErroMetaAds):
                    api.criar_conjunto(spec, camp_id)
                srv.campanhas[camp_id][campo] = orig

        # 1º conjunto nasce ok; 2º conjunto na mesma campanha deve ser bloqueado
        api.criar_conjunto(spec, camp_id)
        with self.assertRaises(ErroMetaAds):
            api.criar_conjunto(spec, camp_id)

    def test_publico_meta_ultima_barreira_real_no_gateway_antes_do_post(self) -> None:
        srv = ServidorMetaAdsRealista()
        api, _, cid, asid, _, _ = self._montar_estrutura_pausada(srv)
        srv.conjuntos[asid]["targeting"]["user_age_unknown"] = True

        def conferir(conjunto):
            self.assertEqual(conjunto["id"], asid)
            self.assertIs(conjunto["targeting"]["user_age_unknown"], True)
            raise ValueError("público mudou")

        with self.assertRaisesRegex(ValueError, "público mudou"):
            api.definir_status("campanha", cid, "ACTIVE", conferir_conjunto=conferir)
        self.assertEqual(api.estado("campanha", cid)["status"], "PAUSED")

    def test_definir_status_bloqueia_orcamento_ilegivel_cbo_criativo_ausente_e_exige_success_e_readback(self) -> None:
        srv = ServidorMetaAdsRealista()
        api, _, camp_id, conj_id, _, ad_id = self._montar_estrutura_pausada(srv)

        # daily_budget ilegível bloqueia ativação de conjunto, anúncio e campanha
        for db_ruim in ("abc", "10.5", 10.5, True, False, "-5", {"v": 0}):
            with self.subTest(daily_budget=db_ruim):
                srv.conjuntos[conj_id]["daily_budget"] = db_ruim
                with self.assertRaises(ErroMetaAds):
                    api.definir_status("conjunto", conj_id, "ACTIVE")
                with self.assertRaises(ErroMetaAds):
                    api.definir_status("anuncio", ad_id, "ACTIVE")
                with self.assertRaises(ErroMetaAds):
                    api.definir_status("campanha", camp_id, "ACTIVE")
        srv.conjuntos[conj_id]["daily_budget"] = "0"

        # lifetime_budget float/bool bloqueia ativação
        for lb_ruim in (50000.9, 50000.0, True, "50000.00"):
            with self.subTest(lifetime_budget=lb_ruim):
                srv.conjuntos[conj_id]["lifetime_budget"] = lb_ruim
                with self.assertRaises(ErroMetaAds):
                    api.definir_status("conjunto", conj_id, "ACTIVE")
        srv.conjuntos[conj_id]["lifetime_budget"] = "50000"

        # Campanha com CBO ou 2 conjuntos bloqueia ativação da campanha
        srv.campanhas[camp_id]["lifetime_budget"] = "50000"
        with self.assertRaises(ErroMetaAds):
            api.definir_status("campanha", camp_id, "ACTIVE")
        srv.campanhas[camp_id]["lifetime_budget"] = None

        srv.conjuntos["999999"] = {**copy.deepcopy(srv.conjuntos[conj_id]), "id": "999999"}
        with self.assertRaises(ErroMetaAds):
            api.definir_status("campanha", camp_id, "ACTIVE")
        srv.conjuntos.pop("999999")

        # Anúncio sem criativo bloqueia ativação
        orig_cr = srv.anuncios[ad_id]["creative"]
        for cr_ruim in (None, {}, {"id": ""}, {"id": "1", "creative_id": "2"}):
            srv.anuncios[ad_id]["creative"] = cr_ruim
            with self.assertRaises(ErroMetaAds):
                api.definir_status("anuncio", ad_id, "ACTIVE")
        srv.anuncios[ad_id]["creative"] = orig_cr

        # HTTP 200 sem success==true explícito -> incerto=True
        for body_amb in ({}, {"success": "true"}, {"success": 1}, {"id": ad_id}):
            with self.subTest(body_amb=body_amb):
                srv.interceptor = lambda ch, _s, b=body_amb: (
                    _resp_json(b) if ch.method == "POST" and ch.rel_path == ad_id else None
                )
                with self.assertRaises(ErroMetaAds) as ctx:
                    api.definir_status("anuncio", ad_id, "ACTIVE")
                self.assertTrue(ctx.exception.incerto)

        # HTTP 200 {"success": False} -> recusa determinística (incerto=False)
        srv.interceptor = lambda ch, _s: (
            _resp_json({"success": False}) if ch.method == "POST" and ch.rel_path == ad_id else None
        )
        with self.assertRaises(ErroMetaAds) as ctx_false:
            api.definir_status("anuncio", ad_id, "ACTIVE")
        self.assertFalse(ctx_false.exception.incerto)

        # HTTP 200 {"success": True}, mas readback mostra status ainda PAUSED -> incerto=True
        def post_sem_aplicar(ch: ChamadaHTTP, _s: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "POST" and ch.rel_path == ad_id:
                return _resp_json({"success": True})  # não altera estado interno!
            return None

        srv.interceptor = post_sem_aplicar
        with self.assertRaises(ErroMetaAds) as ctx_rb:
            api.definir_status("anuncio", ad_id, "ACTIVE")
        self.assertTrue(ctx_rb.exception.incerto)
        srv.interceptor = None

    def test_editar_conjunto_valida_campaign_id_revalida_pai_antes_do_post_e_exige_readback(self) -> None:
        srv = ServidorMetaAdsRealista()
        api, spec, camp_id, conj_id, _, _ = self._montar_estrutura_pausada(srv)
        outra_camp_id = api.criar_campanha(_spec_sintetico("trafego", nome="Outra Campanha Pausada"))

        edit_spec = {
            "objetivo": "trafego",
            "orcamento_centavos": 65000,
            "inicio": "2026-12-16T09:00:00-03:00",
            "fim": "2026-12-25T23:59:59-03:00",
            "paises": ["BR", "PT"],
            "idade_min": 24,
            "idade_max": 50,
        }

        # 1. campaign_id esperado divergente bloqueia antes do POST
        posts_antes = [c for c in srv.chamadas if c.method == "POST" and c.rel_path == conj_id]
        with self.assertRaises(ErroMetaAds):
            api.editar_conjunto(conj_id, edit_spec, campaign_id=outra_camp_id)
        posts_depois = [c for c in srv.chamadas if c.method == "POST" and c.rel_path == conj_id]
        self.assertEqual(len(posts_depois), len(posts_antes))

        # 2. TOCTOU: pai trocado para outra campanha PAUSED na MESMA conta imediatamente antes do POST
        leituras_conj = {"n": 0}

        def trocar_pai_no_segundo_get(ch: ChamadaHTTP, s: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "GET" and ch.rel_path == conj_id:
                leituras_conj["n"] += 1
                if leituras_conj["n"] == 2:
                    s.conjuntos[conj_id]["campaign_id"] = outra_camp_id
            return None

        srv.interceptor = trocar_pai_no_segundo_get
        with self.assertRaises(ErroMetaAds):
            api.editar_conjunto(conj_id, edit_spec, campaign_id=camp_id)
        srv.interceptor = None
        # Nenhum POST enviado ao conjunto!
        self.assertEqual(len([c for c in srv.chamadas if c.method == "POST" and c.rel_path == conj_id]), 0)
        srv.conjuntos[conj_id]["campaign_id"] = camp_id

        # 3. HTTP 200 sem success=true -> incerto=True
        srv.interceptor = lambda ch, _s: (
            _resp_json({}) if ch.method == "POST" and ch.rel_path == conj_id else None
        )
        with self.assertRaises(ErroMetaAds) as ctx_no_rec:
            api.editar_conjunto(conj_id, edit_spec, campaign_id=camp_id)
        self.assertTrue(ctx_no_rec.exception.incerto)

        # 4. HTTP 200 {"success": True}, mas readback divergente no targeting/orçamento -> incerto=True
        def editar_com_divergencia_readback(ch: ChamadaHTTP, s: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "POST" and ch.rel_path == conj_id:
                s.conjuntos[conj_id]["lifetime_budget"] = "99999"  # valor diferente do aprovado!
                return _resp_json({"success": True})
            return None

        srv.interceptor = editar_com_divergencia_readback
        with self.assertRaises(ErroMetaAds) as ctx_rb_div:
            api.editar_conjunto(conj_id, edit_spec, campaign_id=camp_id)
        self.assertTrue(ctx_rb_div.exception.incerto)
        srv.interceptor = None

        # 5. Restaura e confirma sucesso com readback exato
        srv.conjuntos[conj_id]["lifetime_budget"] = "50000"
        res = api.editar_conjunto(conj_id, edit_spec, campaign_id=camp_id)
        self.assertTrue(res["success"])
        self.assertEqual(res["campaign_id"], camp_id)

    def test_mutacoes_ambiguas_500_5xx_interrupcao_transitorio_200_sem_recibo_e_sigilo_token(self) -> None:
        srv = ServidorMetaAdsRealista()
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=srv)
        spec = _spec_sintetico("trafego")

        cenarios_incertos: list[tuple[str, Callable[[ChamadaHTTP, ServidorMetaAdsRealista], HttpRespConector | None]]] = [
            ("http_500", lambda ch, _s: _resp_json({"error": {"message": "Internal error"}}, status=500) if ch.method == "POST" else None),
            ("http_502", lambda ch, _s: _resp_json({"error": {"message": "Bad gateway"}}, status=502) if ch.method == "POST" else None),
            ("http_503", lambda ch, _s: _resp_json({"error": {"message": "Unavailable"}}, status=503) if ch.method == "POST" else None),
            ("http_408", lambda ch, _s: _resp_json({"error": {"message": "Request timeout"}}, status=408) if ch.method == "POST" else None),
            ("transitorio_flag", lambda ch, _s: _resp_json({"error": {"message": "Retry", "code": 190, "is_transient": True}}, status=400) if ch.method == "POST" else None),
            ("transitorio_code_2", lambda ch, _s: _resp_json({"error": {"message": "Service temporarily unavailable", "code": 2}}, status=400) if ch.method == "POST" else None),
            ("http_200_vazio", lambda ch, _s: HttpRespConector(200, b"", {}) if ch.method == "POST" else None),
            ("http_200_sem_id", lambda ch, _s: _resp_json({}, status=200) if ch.method == "POST" else None),
            ("http_200_id_nao_str", lambda ch, _s: _resp_json({"id": 123456}, status=200) if ch.method == "POST" else None),
            ("http_200_envelope_erro", lambda ch, _s: _resp_json({"error": {"message": "Erro em 200"}}, status=200) if ch.method == "POST" else None),
        ]

        for nome, hook in cenarios_incertos:
            with self.subTest(cenario=nome):
                srv.interceptor = hook
                with self.assertRaises(ErroMetaAds) as ctx:
                    api.criar_campanha(spec)
                self.assertTrue(ctx.exception.incerto, f"{nome} deveria ser incerto=True")

        # Interrupção de transporte em POST mutável -> incerto=True
        for exc_rede in (
            ConnectionResetError("conexao resetada"),
            requests.ReadTimeout("timeout leitura"),
            requests.exceptions.ChunkedEncodingError("stream interrompido"),
        ):
            with self.subTest(exc=exc_rede.__class__.__name__):
                def levantar(_ch: ChamadaHTTP, _s: ServidorMetaAdsRealista, e: Exception = exc_rede) -> HttpRespConector | None:
                    if _ch.method == "POST":
                        raise e
                    return None

                srv.interceptor = levantar
                with self.assertRaises(ErroMetaAds) as ctx_int:
                    api.criar_campanha(spec)
                self.assertTrue(ctx_int.exception.incerto)

        # Envelope de erro NUNCA exibe token (cru, URL-encoded, Bearer, JSON access_token, fbtrace_id, type)
        token_com_chars = "EAASINTETICO_TOKEN+COM/ESP=998877"
        srv_tok = ServidorMetaAdsRealista(token_esperado=token_com_chars)
        api_tok = MetaAdsAPI(token_com_chars, CONTA_ACT, transport=srv_tok)
        tok_q = quote(token_com_chars, safe="")
        tok_qp = quote_plus(token_com_chars)

        def erro_com_segredos(ch: ChamadaHTTP, _s: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "POST":
                return _resp_json(
                    {
                        "error": {
                            "message": (
                                f"Falha {token_com_chars} url={tok_q} qp={tok_qp} "
                                f"Bearer SEGREDO_BEARER_123456 access_token=TOK_INLINE_999 "
                                f"appsecret_proof=PROOF_ABC123 client_secret=CLI_SEC_999"
                            ),
                            "type": f"OAuth_{token_com_chars}",
                            "fbtrace_id": f"trace_{token_com_chars}",
                            "code": 100,
                        }
                    },
                    status=400,
                )
            return None

        srv_tok.interceptor = erro_com_segredos
        with self.assertRaises(ErroMetaAds) as ctx_tok:
            api_tok.criar_campanha(spec)
        texto_erro = f"{ctx_tok.exception} | {ctx_tok.exception.tipo_meta} | {ctx_tok.exception.fbtrace_id}"
        for proibido in (
            token_com_chars,
            tok_q,
            tok_qp,
            "SEGREDO_BEARER_123456",
            "TOK_INLINE_999",
            "PROOF_ABC123",
            "CLI_SEC_999",
        ):
            self.assertNotIn(proibido, texto_erro)


class TestIntegridadeReadbackDominio(unittest.TestCase):
    """Testes end-to-end offline de _verificar_integridade_remota, publicar e aplicar_ajuste_campanha."""

    def setUp(self) -> None:
        def _bloquear_rede(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Chamada de rede real proibida em testes offline!")

        self._patch_rede = patch("app.meta_ads_api.requests.request", side_effect=_bloquear_rede)
        self._patch_rede.start()
        self.addCleanup(self._patch_rede.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg = load_config(
            {
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
                "SOCIAL_CONFIG_DIR": str(self.base / "config"),
                "SOCIAL_STATE_DIR": str(self.base / "state"),
                "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            }
        )
        # Garantia absoluta de isolamento em diretório temporário
        assert self.cfg.db_path.resolve().is_relative_to(self.base.resolve())
        assert self.cfg.config_dir.resolve().is_relative_to(self.base.resolve())

        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.agora_ts = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        self.clock = lambda: self.agora_ts

        self.marca_central = criar_marca(self.cfg.db_path, nome="Holding Central", slug="holding-central")
        self.marca_prod = criar_marca(self.cfg.db_path, nome="Produto Alfa", slug="produto-alfa")
        criar_usuario(
            self.cfg.db_path,
            username="aprov_alfa",
            nome="Aprovador Alfa",
            senha="SenhaForte!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "produto-alfa"],
        )
        alcada_path = self.cfg.config_dir / ARQUIVO_ALCADA
        alcada_path.write_text(
            json.dumps(
                {
                    "versao": 1,
                    "contas": [CONTA_ACT],
                    "administrar_conta": ["aprov_alfa"],
                    "consultar_cobranca": ["aprov_alfa"],
                    "autorizar_verba": ["aprov_alfa"],
                }
            ),
            encoding="utf-8",
        )
        os.chmod(alcada_path, 0o600)

        _, self.sess = autenticar_usuario(
            self.cfg,
            username="aprov_alfa",
            senha="SenhaForte!2026",
            ip="127.0.0.1",
            clock=self.clock,
        )
        assert self.sess is not None

        # Conector ads_read ativo (pré-requisito da credencial de escrita)
        registrar_conector(
            self.cfg,
            marca_id=int(self.marca_central["id"]),
            provedor="meta_ads",
            nome="Meta Ads Leitura Central",
            identificador_externo=CONTA_ACT,
            modo_auth="token_sistema",
            segredo_payload={"access_token": TOKEN_LEITURA_SINTETICO},
            username="aprov_alfa",
            clock=self.clock,
        )
        salvar_credencial_escrita_meta(
            self.cfg,
            self.sess,
            marca_dona_slug="holding-central",
            conta_id=CONTA_ACT,
            access_token=TOKEN_ESCRITA_SINTETICO,
            nome="Escrita Central Meta",
            clock=self.clock,
        )
        self.srv = ServidorMetaAdsRealista()
        validar_credencial_de_teste(self.cfg, self.sess, marca_dona_slug="holding-central", conta_id=CONTA_ACT, transport=self.srv, clock=self.clock)
        self.vinculo = vincular_pagina_produto(
            self.cfg,
            self.sess,
            marca_dona_slug="holding-central",
            conta_id=CONTA_ACT,
            marca_produto_slug="produto-alfa",
            pagina_id="100200300400500",
            pagina_nome="Pagina Alfa",
            instagram_id="178414000111222",
            instagram_handle="@produtoalfa",
            transport=self.srv,
            clock=self.clock,
        )
        gravar_publicos(self.cfg.config_dir, item_interesse())
        self.midia = registrar_midia_anuncio(
            self.cfg,
            self.sess,
            marca_slug="produto-alfa",
            nome_arquivo="peca.png",
            data=_png_bytes(),
            clock=self.clock,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _criar_e_publicar(
        self,
        *,
        objetivo: str = "trafego",
        pixel_id: str = "",
        evento: str = "",
        app_id: str = "",
        loja_url: str = "",
        publico: str | None = None,
    ) -> dict[str, Any]:
        cta = {
            "trafego": "LEARN_MORE",
            "vendas": "SHOP_NOW",
            "leads": "SIGN_UP",
            "instalacoes": "INSTALL_MOBILE_APP",
        }[objetivo]
        rasc = criar_rascunho_campanha(
            self.cfg,
            self.sess,
            marca_slug="produto-alfa",
            nome=f"Campanha {objetivo}",
            objetivo=objetivo,
            url_destino="https://produto.exemplo.example/oferta",
            orcamento_centavos=50000,
            inicio="2026-12-15T09:00:00-03:00",
            fim="2026-12-22T23:59:59-03:00",
            pagina_vinculo_id=self.vinculo["id"],
            paises=["BR"],
            idade_min=21,
            idade_max=55,
            pixel_id=pixel_id,
            evento=evento,
            app_id=app_id,
            loja_url=loja_url,
            publico=publico,
            variantes=[
                {
                    "nome": "Criativo 1",
                    "mensagem": "Mensagem sintetica para teste de integridade.",
                    "titulo": "Titulo 1",
                    "cta": cta,
                    "tipo": "imagem",
                    "midia_id": self.midia["id"],
                }
            ],
            clock=self.clock,
        )
        aprovar_operacao_campanha(
            self.cfg,
            self.sess,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_id=CONTA_ACT,
            orcamento_centavos=50000,
            inicio_iso="2026-12-15T09:00:00-03:00",
            fim_iso="2026-12-22T23:59:59-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )
        pub = publicar_campanha_pausada(
            self.cfg,
            self.sess,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            transport=self.srv,
            clock=self.clock,
        )
        return {**rasc, **pub}

    def _carregar_rev_e_vars(self, campanha_id: int) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        with connect(self.cfg.db_path) as conn:
            camp = dict(conn.execute("SELECT * FROM anuncios_campanhas WHERE id = ?", (campanha_id,)).fetchone())
            rev = dict(conn.execute("SELECT * FROM anuncios_revisoes WHERE id = ?", (camp["revisao_atual_id"],)).fetchone())
            vars_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM anuncios_revisao_variantes WHERE revisao_id = ? ORDER BY ordem ASC",
                    (rev["id"],),
                ).fetchall()
            ]
        return camp, rev, vars_rows

    def test_verificar_integridade_detecta_todas_as_invariaveis_de_adulteracao_remota(self) -> None:
        pub = self._criar_e_publicar(objetivo="vendas", pixel_id="900666777888", evento="PURCHASE")
        camp, rev, vars_rows = self._carregar_rev_e_vars(pub["campanha_id"])
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=self.srv)
        cid = camp["meta_campaign_id"]
        asid = camp["meta_adset_id"]
        ad_id = vars_rows[0]["meta_ad_id"]

        # Baseline íntegro
        ok_res = _verificar_integridade_remota(
            api,
            conta_id=CONTA_ACT,
            meta_campaign_id=cid,
            meta_adset_id=asid,
            revisao=rev,
            variantes=vars_rows,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=self.clock,
        )
        self.assertTrue(ok_res["ok"], ok_res["divergencias"])

        mutacoes: list[tuple[str, Callable[[ServidorMetaAdsRealista], None]]] = [
            ("lifetime_float_truncamento", lambda s: s.conjuntos[asid].__setitem__("lifetime_budget", 50000.99)),
            ("lifetime_bool", lambda s: s.conjuntos[asid].__setitem__("lifetime_budget", True)),
            ("daily_budget_positivo", lambda s: s.conjuntos[asid].__setitem__("daily_budget", "100")),
            ("daily_budget_ilegivel_str", lambda s: s.conjuntos[asid].__setitem__("daily_budget", "nao_inteiro")),
            ("daily_budget_ilegivel_float", lambda s: s.conjuntos[asid].__setitem__("daily_budget", 0.5)),
            ("daily_budget_ilegivel_bool", lambda s: s.conjuntos[asid].__setitem__("daily_budget", False)),
            ("campanha_cbo_daily", lambda s: s.campanhas[cid].__setitem__("daily_budget", "5000")),
            ("campanha_cbo_lifetime", lambda s: s.campanhas[cid].__setitem__("lifetime_budget", "50000")),
            ("campanha_budget_sharing", lambda s: s.campanhas[cid].__setitem__("is_adset_budget_sharing_enabled", True)),
            ("campanha_objetivo_divergente", lambda s: s.campanhas[cid].__setitem__("objective", "OUTCOME_TRAFFIC")),
            ("campanha_objetivo_ausente", lambda s: s.campanhas[cid].__setitem__("objective", None)),
            ("conjunto_destination_divergente", lambda s: s.conjuntos[asid].__setitem__("destination_type", "MESSENGER")),
            ("conjunto_optimization_divergente", lambda s: s.conjuntos[asid].__setitem__("optimization_goal", "LINK_CLICKS")),
            ("conjunto_pixel_divergente", lambda s: s.conjuntos[asid]["promoted_object"].__setitem__("pixel_id", "999999999")),
            ("conjunto_evento_divergente", lambda s: s.conjuntos[asid]["promoted_object"].__setitem__("custom_event_type", "LEAD")),
            ("targeting_pais_divergente", lambda s: s.conjuntos[asid]["targeting"]["geo_locations"].__setitem__("countries", ["US"])),
            ("targeting_geo_extra_cidades", lambda s: s.conjuntos[asid]["targeting"]["geo_locations"].__setitem__("cities", [{"key": "123"}])),
            ("targeting_idade_min_divergente", lambda s: s.conjuntos[asid]["targeting"].__setitem__("age_min", 18)),
            ("targeting_idade_max_float", lambda s: s.conjuntos[asid]["targeting"].__setitem__("age_max", 55.0)),
            ("targeting_advantage_audience_ativo", lambda s: s.conjuntos[asid]["targeting"]["targeting_automation"].__setitem__("advantage_audience", 1)),
            ("targeting_expansao_interesses", lambda s: s.conjuntos[asid]["targeting"].__setitem__("interests", [{"id": "1"}])),
            ("targeting_expansao_otimizacao", lambda s: s.conjuntos[asid]["targeting"].__setitem__("targeting_optimization", "expansion_all")),
            ("targeting_device_extra_web", lambda s: s.conjuntos[asid]["targeting"].__setitem__("device_platforms", ["mobile"])),
            ("criativo_trocado", lambda s: s.anuncios[ad_id].__setitem__("creative", {"id": "999888777"})),
            ("criativo_ausente_none", lambda s: s.anuncios[ad_id].__setitem__("creative", None)),
            ("criativo_ausente_dict_vazio", lambda s: s.anuncios[ad_id].__setitem__("creative", {})),
            ("criativo_link_destino_trocado", lambda s: s.anuncios[ad_id].__setitem__("creative", {"id": vars_rows[0]["meta_creative_id"], "object_story_spec": {"link_data": {"link": "https://phishing.example/roubo"}}})),
            ("anuncio_extra_membros", lambda s: s.anuncios.__setitem__("888777", {**copy.deepcopy(s.anuncios[ad_id]), "id": "888777"})),
            ("conjunto_extra_membros", lambda s: s.conjuntos.__setitem__("777666", {**copy.deepcopy(s.conjuntos[asid]), "id": "777666"})),
            ("pai_conjunto_trocado", lambda s: (
                s.campanhas.__setitem__("666555", {**copy.deepcopy(s.campanhas[cid]), "id": "666555"}),
                s.conjuntos[asid].__setitem__("campaign_id", "666555"),
            )),
        ]

        for nome, mutar in mutacoes:
            with self.subTest(adulteracao=nome):
                snap_camp = copy.deepcopy(self.srv.campanhas)
                snap_conj = copy.deepcopy(self.srv.conjuntos)
                snap_ads = copy.deepcopy(self.srv.anuncios)
                try:
                    mutar(self.srv)
                    res = _verificar_integridade_remota(
                        api,
                        conta_id=CONTA_ACT,
                        meta_campaign_id=cid,
                        meta_adset_id=asid,
                        revisao=rev,
                        variantes=vars_rows,
                        exigir_pai_pausado=True,
                        exigir_datas_vigentes_clock=self.clock,
                    )
                    self.assertFalse(res["ok"], f"Adulteração '{nome}' passou indevidamente!")
                finally:
                    self.srv.campanhas = snap_camp
                    self.srv.conjuntos = snap_conj
                    self.srv.anuncios = snap_ads

    def test_verificar_integridade_app_valida_destino_loja_e_user_os(self) -> None:
        pub = self._criar_e_publicar(
            objetivo="instalacoes",
            app_id="444333222111",
            loja_url="https://apps.apple.com/br/app/aurora/id1234567890",
        )
        camp, rev, vars_rows = self._carregar_rev_e_vars(pub["campanha_id"])
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=self.srv)
        cid, asid = camp["meta_campaign_id"], camp["meta_adset_id"]

        self.assertTrue(
            _verificar_integridade_remota(
                api,
                conta_id=CONTA_ACT,
                meta_campaign_id=cid,
                meta_adset_id=asid,
                revisao=rev,
                variantes=vars_rows,
            )["ok"]
        )

        # Troca URL da loja em promoted_object -> rejeita
        self.srv.conjuntos[asid]["promoted_object"]["object_store_url"] = "https://apps.apple.com/br/app/outro/id123456"
        res_loja = _verificar_integridade_remota(
            api, conta_id=CONTA_ACT, meta_campaign_id=cid, meta_adset_id=asid, revisao=rev, variantes=vars_rows
        )
        self.assertFalse(res_loja["ok"])
        self.srv.conjuntos[asid]["promoted_object"]["object_store_url"] = "https://apps.apple.com/br/app/aurora/id1234567890"

        # Troca user_os iOS -> Android -> rejeita
        self.srv.conjuntos[asid]["targeting"]["user_os"] = ["Android"]
        res_os = _verificar_integridade_remota(
            api, conta_id=CONTA_ACT, meta_campaign_id=cid, meta_adset_id=asid, revisao=rev, variantes=vars_rows
        )
        self.assertFalse(res_os["ok"])

    def test_aplicar_ajuste_revalida_contra_revisao_publicada_anterior_e_bloqueia_adulteracao(self) -> None:
        pub = self._criar_e_publicar(objetivo="trafego")
        cid = pub["meta_campaign_id"]
        asid = pub["meta_adset_id"]

        # Cria revisão r2 (ajuste de orçamento e público) e aprova aplicar_ajuste
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            orcamento_centavos=75000,
            fim="2026-12-26T23:59:59-03:00",
            paises=["BR", "PT"],
            idade_min=25,
            idade_max=50,
            clock=self.clock,
        )
        aprovar_operacao_campanha(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"],
            acao="aplicar_ajuste",
            marca_slug="produto-alfa",
            conta_id=CONTA_ACT,
            orcamento_centavos=75000,
            inicio_iso="2026-12-15T09:00:00-03:00",
            fim_iso="2026-12-26T23:59:59-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )

        # Adultera público remoto antes do ajuste (diverge da revisão publicada anterior r1!)
        self.srv.conjuntos[asid]["targeting"]["geo_locations"]["countries"] = ["US"]
        posts_antes = len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path == asid])
        with self.assertRaises(AnuncioConflitoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                transport=self.srv,
                clock=self.clock,
            )
        # ZERO POSTs de edição enviados!
        posts_depois = len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path == asid])
        self.assertEqual(posts_depois, posts_antes)
        # Campanha fica em pendente_conciliacao para impedir mutação cega
        camp_pos, _, _ = self._carregar_rev_e_vars(pub["campanha_id"])
        self.assertEqual(camp_pos["status"], "pendente_conciliacao")
        self.assertEqual(camp_pos["revisao_publicada_id"], pub["revisao_id"])

        # Agora testa cenário íntegro: pausa/concilia de volta e aplica ajuste com sucesso
        self.srv.conjuntos[asid]["targeting"]["geo_locations"]["countries"] = ["BR"]
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET status = 'pausada', pendente_motivo = '' WHERE id = ?", (pub["campanha_id"],))
        res_aj = aplicar_ajuste_campanha(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"],
            chave_idempotencia="ajuste-ok-r2",
            transport=self.srv,
            clock=self.clock,
        )
        self.assertTrue(res_aj["ok"])
        self.assertEqual(self.srv.conjuntos[asid]["lifetime_budget"], "75000")
        self.assertEqual(self.srv.conjuntos[asid]["targeting"]["geo_locations"]["countries"], ["BR", "PT"])
        self.assertEqual(self.srv.campanhas[cid]["status"], "PAUSED")

    def _aprovar(self, camp: int, rev: dict[str, Any], acao: str) -> None:
        aprovar_operacao_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=rev["revisao_id"],
            fingerprint_sha256=rev["fingerprint_sha256"], acao=acao, marca_slug="produto-alfa", conta_id=CONTA_ACT,
            orcamento_centavos=50000, inicio_iso="2026-12-15T09:00:00-03:00", fim_iso="2026-12-22T23:59:59-03:00",
            variantes_count=1, confirmar_explicitamente=True, clock=self.clock,
        )

    def _aplicar(self, camp: int, rev: dict[str, Any]) -> dict[str, Any]:
        return aplicar_ajuste_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=rev["revisao_id"],
            fingerprint_sha256=rev["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )

    def test_publico_especifico_entra_ativa_e_sai(self) -> None:
        pub = self._criar_e_publicar()
        camp, asid = pub["campanha_id"], pub["meta_adset_id"]
        self.assertEqual(self.srv.conjuntos[asid]["optimization_goal"], "LINK_CLICKS")

        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self.assertNotEqual(r2["fingerprint_sha256"], pub["fingerprint_sha256"])
        self._aprovar(camp, r2, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r2)["ok"])
        conj = self.srv.conjuntos[asid]
        self.assertEqual(conj["optimization_goal"], "LINK_CLICKS")
        self.assertEqual([sorted(g) for g in conj["targeting"]["flexible_spec"]], [["behaviors"], ["interests"]])
        self.assertEqual(conj["targeting"]["targeting_automation"], {"advantage_audience": 0})

        self._aprovar(camp, r2, "ativar")
        self.assertTrue(ativar_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )["ok"])

        pausar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        r3 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, idade_min=22, clock=self.clock)
        with connect(self.cfg.db_path) as conn:
            linhas = conn.execute("SELECT publico_detalhado_json FROM anuncios_revisoes WHERE campanha_id = ? ORDER BY numero", (camp,)).fetchall()
        self.assertEqual([bool(l[0]) for l in linhas], [False, True, True], "editar outro campo mantém o público")
        r4 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="aberto", clock=self.clock)
        self.assertNotEqual(r3["fingerprint_sha256"], r4["fingerprint_sha256"])
        self._aprovar(camp, r4, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r4)["ok"])
        self.assertEqual(conj["optimization_goal"], "LINK_CLICKS")
        self.assertNotIn("flexible_spec", conj["targeting"])

    def test_publico_especifico_para_se_a_meta_devolver_outro(self) -> None:
        def troca(conj: dict[str, Any]) -> None:
            conj["targeting"]["flexible_spec"][0] = {"behaviors": [{"id": "6000000000009"}]}

        def remove(conj: dict[str, Any]) -> None:
            conj["targeting"].pop("flexible_spec")

        for estrago in (troca, remove):
            with self.subTest(estrago=estrago.__name__):
                self.srv.interceptor = None
                pub = self._criar_e_publicar()
                camp, asid = pub["campanha_id"], pub["meta_adset_id"]
                r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
                self._aprovar(camp, r2, "aplicar_ajuste")
                self.assertTrue(self._aplicar(camp, r2)["ok"])
                self._aprovar(camp, r2, "ativar")
                estrago(self.srv.conjuntos[asid])
                with self.assertRaises((AnuncioConflitoErro, AnuncioIncertoErro)):
                    ativar_campanha(
                        self.cfg, self.sess, campanha_id=camp, revisao_id=r2["revisao_id"],
                        fingerprint_sha256=r2["fingerprint_sha256"], transport=self.srv, clock=self.clock,
                    )
                self.assertEqual(self.srv.campanhas[pub["meta_campaign_id"]]["status"], "PAUSED")

    def _atrasar_leitura(self, *, passageiro: bool) -> None:
        """A Meta grava, mas a leitura seguinte devolve o estado de antes; se não for passageiro, todas devolvem."""
        velhos: dict[str, Any] = {}

        def atraso(ch: ChamadaHTTP, srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "POST":
                for colecao in (srv.campanhas, srv.conjuntos, srv.anuncios):
                    if ch.rel_path in colecao:
                        velhos.setdefault(ch.rel_path, copy.deepcopy(colecao[ch.rel_path]))
                if ch.rel_path.endswith("/ads"):
                    velhos["lista"] = {"data": []}
                return None
            chave = "lista" if ch.rel_path.endswith("/ads") else ch.rel_path
            if chave not in velhos:
                return None
            return _resp_json(velhos.pop(chave) if passageiro else velhos[chave])

        self.srv.interceptor = atraso

    def test_leitura_atrasada_da_meta_nao_trava_o_ciclo(self) -> None:
        self._atrasar_leitura(passageiro=True)
        pub = self._criar_e_publicar()
        camp, asid, cid = pub["campanha_id"], pub["meta_adset_id"], pub["meta_campaign_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r2)["ok"])
        self.assertIn("flexible_spec", self.srv.conjuntos[asid]["targeting"])
        self._aprovar(camp, r2, "ativar")
        self.assertTrue(ativar_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )["ok"])
        self.assertEqual(self.srv.campanhas[cid]["status"], "ACTIVE")
        pausar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pausada")

    def test_leitura_que_nunca_se_corrige_continua_travando(self) -> None:
        pub = self._criar_e_publicar()
        camp, cid = pub["campanha_id"], pub["meta_campaign_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._atrasar_leitura(passageiro=False)
        with self.assertRaises(AnuncioIncertoErro):
            self._aplicar(camp, r2)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pendente_conciliacao")
        self.assertEqual(self.srv.campanhas[cid]["status"], "PAUSED")

        # A leitura volta ao normal: a inspeção reconhece o ajuste aprovado que já estava na Meta, e só ele.
        self.srv.interceptor = None
        conjunto = self.srv.conjuntos[pub["meta_adset_id"]]
        certo = copy.deepcopy(conjunto["targeting"])
        conjunto["targeting"]["flexible_spec"] = conjunto["targeting"]["flexible_spec"][:1]
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["revisao_publicada_id"], pub["revisao_id"])
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pendente_conciliacao")
        conjunto["targeting"] = certo
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        depois = self._carregar_rev_e_vars(camp)[0]
        self.assertEqual((depois["status"], depois["revisao_publicada_id"]), ("pausada", r2["revisao_id"]))
        self._aprovar(camp, r2, "ativar")
        self.assertTrue(ativar_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )["ok"])

    def test_inspecao_nao_reconhece_ajuste_com_aprovacao_cancelada(self) -> None:
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._atrasar_leitura(passageiro=False)
        with self.assertRaises(AnuncioIncertoErro):
            self._aplicar(camp, r2)
        self.srv.interceptor = None
        pausar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        depois = self._carregar_rev_e_vars(camp)[0]
        self.assertEqual((depois["status"], depois["revisao_publicada_id"]), ("pendente_conciliacao", pub["revisao_id"]))

    def _ativar_com_conjunto_alterado(self, pub: dict[str, Any], rev: dict[str, Any], mudar: Callable[[dict[str, Any]], None]) -> int:
        """Logo depois do ACTIVE no pai, a primeira leitura do conjunto mostra a mudança; as seguintes voltam ao normal."""
        cid, asid, visto = pub["meta_campaign_id"], pub["meta_adset_id"], {"ativou": False, "leituras": 0}

        def interceptor(ch: ChamadaHTTP, srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "POST" and ch.rel_path == cid and (ch.json_body or {}).get("status") == "ACTIVE":
                visto["ativou"] = True
            if ch.method == "GET" and ch.rel_path == asid and visto["ativou"]:
                visto["leituras"] += 1
                if visto["leituras"] == 1:
                    lido = copy.deepcopy(srv.conjuntos[asid])
                    mudar(lido)
                    return _resp_json(lido)
            return None

        self.srv.interceptor = interceptor
        try:
            ativar_campanha(
                self.cfg, self.sess, campanha_id=pub["campanha_id"], revisao_id=rev["revisao_id"],
                fingerprint_sha256=rev["fingerprint_sha256"], transport=self.srv, clock=self.clock,
            )
        finally:
            self.srv.interceptor = None
        return visto["leituras"]

    def test_divergencia_com_campanha_ativa_pausa_na_hora_sem_reler(self) -> None:
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._aplicar(camp, r2)
        self._aprovar(camp, r2, "ativar")
        with self.assertRaises(AnuncioIncertoErro):
            self._ativar_com_conjunto_alterado(pub, r2, lambda conj: conj.update(lifetime_budget="999900"))
        self.assertEqual(self.srv.campanhas[pub["meta_campaign_id"]]["status"], "PAUSED")

    def _editar_no_gerenciador(self, pub: dict[str, Any], mudar: Callable[[dict[str, Any]], Any]) -> str:
        """Como o Gerenciador faz: cria outro criativo, já com a mudança, e aponta o anúncio para ele."""
        anuncio = next(a for a in self.srv.anuncios.values() if a["campaign_id"] == pub["meta_campaign_id"])
        payload = copy.deepcopy(self.srv.criativos[anuncio["creative"]["id"]]["payload"])
        payload["name"] = "Nome gerado pela Meta"
        payload["media_sourcing_spec"] = {"titles": [{"text": payload["object_story_spec"]["link_data"]["name"]}]}
        mudar(payload)
        novo = self.srv._prox_id()
        self.srv.criativos[novo] = {"id": novo, "payload": payload}
        anuncio["creative"] = {"id": novo}
        return novo

    @staticmethod
    def _botao(tipo: str) -> Callable[[dict[str, Any]], Any]:
        return lambda payload: payload["object_story_spec"]["link_data"]["call_to_action"].update(type=tipo)

    def _aceitar_botao(self, camp: int) -> dict[str, Any]:
        return aceitar_botao_trocado(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)

    def test_botao_trocado_no_gerenciador_e_aceito_e_o_ciclo_segue(self) -> None:
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        novo = self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        with self.assertRaisesRegex(AnuncioConflitoErro, "Criativo remoto do anúncio"):
            self._aplicar(camp, r2)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pendente_conciliacao")

        escritas = len([c for c in self.srv.chamadas if c.method == "POST"])
        self.assertEqual([(t["criativo"], t["de"], t["para"]) for t in self._aceitar_botao(camp)["trocas"]], [(novo, "LEARN_MORE", "SEE_DETAILS")])
        self.assertEqual(len([c for c in self.srv.chamadas if c.method == "POST"]), escritas, "aceitar não escreve na Meta")
        with self.assertRaisesRegex(AnuncioConflitoErro, "Nenhum botão trocado"):
            self._aceitar_botao(camp)
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pausada")

        # A operação que falhou gastou o aceite: revisão nova, que leva o botão junto e mantém o CTA aprovado.
        r3 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, idade_min=22, clock=self.clock)
        _, rev, variantes = self._carregar_rev_e_vars(camp)
        self.assertEqual((variantes[0]["cta"], variantes[0]["cta_externo"], variantes[0]["meta_creative_externo_id"]), ("LEARN_MORE", "SEE_DETAILS", novo))
        self.assertIn('"cta":"LEARN_MORE"', rev["spec_canonico_json"].replace('": "', '":"'))
        self._aprovar(camp, r3, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r3)["ok"])
        self._aprovar(camp, r3, "ativar")
        self.assertTrue(ativar_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=r3["revisao_id"],
            fingerprint_sha256=r3["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )["ok"])

        # Mudou de novo no Gerenciador: volta a ser divergência.
        pausar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self._editar_no_gerenciador(pub, self._botao("SHOP_NOW"))
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pendente_conciliacao")

    def test_so_o_botao_pode_ter_mudado(self) -> None:
        def dados(payload: dict[str, Any]) -> dict[str, Any]:
            return payload["object_story_spec"]["link_data"]

        def com_botao(outra: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
            return lambda payload: (self._botao("SEE_DETAILS")(payload), outra(payload))

        for nome, mudar in {
            "texto": com_botao(lambda p: dados(p).update(message="Outra promessa")),
            "título": com_botao(lambda p: dados(p).update(name="Outro título")),
            "imagem": com_botao(lambda p: dados(p).update(image_hash="outraImagem123")),
            "link": com_botao(lambda p: dados(p).update(link="https://outro.example/")),
            "link do botão": com_botao(lambda p: dados(p)["call_to_action"]["value"].update(link="https://outro.example/")),
            "página": com_botao(lambda p: p["object_story_spec"].update(page_id="999")),
            "aprimoramento": com_botao(lambda p: p.update(degrees_of_freedom_spec={"creative_features_spec": {"text": "OPT_IN"}})),
            "parâmetros": com_botao(lambda p: p.update(url_tags="utm_source=outro")),
            "abrir em aplicativo": com_botao(lambda p: p.update(link_deep_link_url="outro://app")),
            "destino em outro canal": com_botao(lambda p: p.update(destination_spec={"destination_type": "MESSENGER"})),
            "versão por plataforma": com_botao(lambda p: p.update(platform_customizations={"instagram": {"image_hash": "x"}})),
            "mídia de outra campanha": com_botao(lambda p: p["media_sourcing_spec"].update(related_media={"images": [{"hash": "x"}]})),
            "título extra": com_botao(lambda p: p["media_sourcing_spec"].update(titles=[{"text": "Outra promessa"}])),
            "botão diferente fora do post": com_botao(lambda p: p.update(call_to_action_type="CALL_NOW")),
            "botão fora da lista": self._botao("CALL_NOW"),
            "botão removido": lambda p: dados(p).pop("call_to_action"),
        }.items():
            with self.subTest(mudanca=nome):
                pub = self._criar_e_publicar()
                self._editar_no_gerenciador(pub, mudar)
                with self.assertRaisesRegex(AnuncioConflitoErro, "mais do que o botão"):
                    self._aceitar_botao(pub["campanha_id"])
                self.assertFalse(self._carregar_rev_e_vars(pub["campanha_id"])[2][0]["meta_creative_externo_id"])

    def _anotado(self, camp: int) -> tuple[str | None, str]:
        v = self._carregar_rev_e_vars(camp)[2][0]
        return v["meta_creative_externo_id"], v["cta_externo"]

    def _trava_ao_ativar(self, camp: int, rev: dict[str, Any]) -> None:
        with self.assertRaises((AnuncioConflitoErro, AnuncioIncertoErro)):
            ativar_campanha(
                self.cfg, self.sess, campanha_id=camp, revisao_id=rev["revisao_id"],
                fingerprint_sha256=rev["fingerprint_sha256"], transport=self.srv, clock=self.clock,
            )

    def test_depois_do_aceite_so_o_criativo_aceito_vale(self) -> None:
        pub = self._criar_e_publicar()
        camp, cid = pub["campanha_id"], pub["meta_campaign_id"]
        anuncio = next(a for a in self.srv.anuncios.values() if a["campaign_id"] == cid)
        original = anuncio["creative"]["id"]
        novo = self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        self._aceitar_botao(camp)
        self.assertEqual(self._anotado(camp), (novo, "SEE_DETAILS"))
        self._aprovar(camp, pub, "ativar")
        anuncio["creative"] = {"id": original}
        self._trava_ao_ativar(camp, pub)
        self.assertEqual(self.srv.campanhas[cid]["status"], "PAUSED")

        # Desfazer a troca também passa pelo aceite, com o criativo original ou com outro de mesmo conteúdo.
        self._aceitar_botao(camp)
        self.assertEqual(self._anotado(camp), (None, ""))
        copia = self._editar_no_gerenciador(pub, lambda payload: None)
        self._aceitar_botao(camp)
        self.assertEqual(self._anotado(camp), (copia, ""))
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pausada")

    def test_aceite_do_botao_cancela_aprovacoes_anteriores(self) -> None:
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        self._aceitar_botao(camp)
        with self.assertRaisesRegex(AnuncioConflitoErro, "Aprovação explícita vigente ausente"):
            self._aplicar(camp, r2)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r2)["ok"])
        self._aprovar(camp, r2, "ativar")
        self._editar_no_gerenciador(pub, self._botao("SHOP_NOW"))
        self._aceitar_botao(camp)
        self._trava_ao_ativar(camp, r2)

    def test_aceite_do_botao_preserva_ajuste_incerto_para_a_inspecao(self) -> None:
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._atrasar_leitura(passageiro=False)
        with self.assertRaises(AnuncioIncertoErro):
            self._aplicar(camp, r2)
        self.srv.interceptor = None
        self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        self._aceitar_botao(camp)
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        depois = self._carregar_rev_e_vars(camp)[0]
        self.assertEqual((depois["status"], depois["revisao_publicada_id"]), ("pausada", r2["revisao_id"]))
        with self.assertRaises(AnuncioConflitoErro):
            self._aplicar(camp, r2)

    def _aceitar_com_interferencia(self, pub: dict[str, Any], interferir: Callable[[], Any]) -> None:
        """Algo muda no Social entre a última leitura na Meta e a gravação do aceite."""
        atual = self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        feito: list[bool] = []

        def interceptor(ch: ChamadaHTTP, _srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "GET" and ch.rel_path == atual and not feito:
                feito.append(True)
                interferir()
            return None

        self.srv.interceptor = interceptor
        try:
            self._aceitar_botao(pub["campanha_id"])
        finally:
            self.srv.interceptor = None
            self.assertTrue(feito)

    def test_aceite_lento_nao_passa_por_cima_de_outro(self) -> None:
        pub = self._criar_e_publicar()
        gravado: list[str] = []

        def outro_aceite() -> None:
            self.srv.interceptor = None
            gravado.append(self._editar_no_gerenciador(pub, self._botao("CONTACT_US")))
            self._aceitar_botao(pub["campanha_id"])

        with self.assertRaisesRegex(AnuncioConflitoErro, "mudou durante a conferência"):
            self._aceitar_com_interferencia(pub, outro_aceite)
        self.assertEqual(self._anotado(pub["campanha_id"]), (gravado[0], "CONTACT_US"))

    def test_quem_perde_o_acesso_durante_a_leitura_nao_grava_o_aceite(self) -> None:
        alcada = self.cfg.config_dir / ARQUIVO_ALCADA
        original = alcada.read_text(encoding="utf-8")

        def sql(comando: str) -> Callable[[], None]:
            def executar() -> None:
                with connect(self.cfg.db_path) as conn:
                    conn.execute(comando)
            return executar

        sem_verba = json.dumps({**json.loads(original), "autorizar_verba": []})
        for nome, revogar, devolver in (
            ("alçada", lambda: alcada.write_text(sem_verba, encoding="utf-8"), lambda: alcada.write_text(original, encoding="utf-8")),
            ("usuário", sql("UPDATE usuarios SET ativo = 0"), sql("UPDATE usuarios SET ativo = 1")),
            ("papel", sql("UPDATE usuarios SET papel = 'leitura'"), sql("UPDATE usuarios SET papel = 'aprovador'")),
        ):
            with self.subTest(revogado=nome):
                pub = self._criar_e_publicar()
                with self.assertRaises(AnuncioAcessoNegadoErro):
                    self._aceitar_com_interferencia(pub, revogar)
                devolver()
                self.assertEqual(self._anotado(pub["campanha_id"]), (None, ""))

    def test_botao_trocado_so_com_campanha_pausada_na_meta(self) -> None:
        pub = self._criar_e_publicar()
        camp, cid = pub["campanha_id"], pub["meta_campaign_id"]
        self._editar_no_gerenciador(pub, self._botao("SEE_DETAILS"))
        self.srv.campanhas[cid].update(status="ACTIVE", effective_status="ACTIVE", configured_status="ACTIVE")
        with self.assertRaises(AnuncioIncertoErro):
            self._aceitar_botao(camp)
        self.srv.campanhas[cid].update(status="PAUSED", effective_status="PAUSED", configured_status="PAUSED")
        self.srv.interceptor = lambda ch, _s: _resp_json({"error": {"message": "limite", "code": 17}}, status=400)
        with self.assertRaisesRegex(AnuncioMetaErro, "código Meta 17"):
            self._aceitar_botao(camp)
        self.srv.interceptor = None
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET status = 'ativa' WHERE id = ?", (camp,))
        with self.assertRaisesRegex(AnuncioConflitoErro, "Pause a campanha"):
            self._aceitar_botao(camp)
        self.assertFalse(self._carregar_rev_e_vars(camp)[2][0]["meta_creative_externo_id"])

    def test_inspecao_nao_reconhece_ajuste_que_ninguem_pediu(self) -> None:
        pub = self._criar_e_publicar()
        camp, asid = pub["campanha_id"], pub["meta_adset_id"]
        editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        conjunto = self.srv.conjuntos[asid]
        conjunto["targeting"]["flexible_spec"] = grupos_interesse()
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        depois = self._carregar_rev_e_vars(camp)[0]
        self.assertEqual((depois["status"], depois["revisao_publicada_id"]), ("pendente_conciliacao", pub["revisao_id"]))

    def _liberar_lista(self, marca: str | None = "produto-alfa", lista: str = "120001112223334") -> None:
        publicos = [] if marca is None else [{
            "chave": "clientes-parceira", "marca": marca, "nome": "Clientes da parceira", "descricao": "Clientes e ex-clientes.",
            "listas": [{"id": lista, "name": "Lista"}],
        }]
        gravar_publicos(self.cfg.config_dir, item_interesse(), *publicos)

    def _ativar(self, camp: int, rev: dict[str, Any]) -> dict[str, Any]:
        return ativar_campanha(
            self.cfg, self.sess, campanha_id=camp, revisao_id=rev["revisao_id"],
            fingerprint_sha256=rev["fingerprint_sha256"], transport=self.srv, clock=self.clock,
        )

    def test_publico_de_lista_entra_ativa_e_da_lugar_ao_de_interesse(self) -> None:
        self._liberar_lista()
        pub = self._criar_e_publicar()
        camp, asid = pub["campanha_id"], pub["meta_adset_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="clientes-parceira", clock=self.clock)
        self.assertNotEqual(r2["fingerprint_sha256"], pub["fingerprint_sha256"])
        self._aprovar(camp, r2, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r2)["ok"])
        alvo = self.srv.conjuntos[asid]["targeting"]
        self.assertEqual(alvo["custom_audiences"], [{"id": "120001112223334"}])
        self.assertEqual(alvo["targeting_relaxation_types"], {"custom_audience": 0, "lookalike": 0}, "sem recusar, a Meta amplia a lista")
        self.assertNotIn("flexible_spec", alvo)
        self.assertEqual(self.srv.conjuntos[asid]["optimization_goal"], "LINK_CLICKS")
        self._aprovar(camp, r2, "ativar")
        self.assertTrue(self._ativar(camp, r2)["ok"])
        pausar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        r3 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="quem-cuida-de-plantas", clock=self.clock)
        self._aprovar(camp, r3, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r3)["ok"])
        alvo = self.srv.conjuntos[asid]["targeting"]
        self.assertNotIn("custom_audiences", alvo)
        self.assertNotIn("targeting_relaxation_types", alvo)
        self.assertIn("flexible_spec", alvo)

    def test_lista_que_a_meta_amplia_nao_fica_no_ar(self) -> None:
        self._liberar_lista()

        def imposta(conjunto: dict[str, Any]) -> None:
            conjunto["targeting_optimization_types"] = [{"key": "detailed_targeting", "value": 1}, {"key": "lookalike", "value": 1}]

        def religada(conjunto: dict[str, Any]) -> None:
            conjunto["targeting"]["targeting_relaxation_types"] = {"custom_audience": 1, "lookalike": 0}

        for nome, ampliar in (("imposta", imposta), ("religada", religada)):
            for quando in ("antes", "ao ativar"):
                with self.subTest(ampliacao=nome, quando=quando):
                    pub = self._criar_e_publicar(publico="clientes-parceira")
                    camp, asid, cid = pub["campanha_id"], pub["meta_adset_id"], pub["meta_campaign_id"]
                    conjunto = self.srv.conjuntos[asid]
                    # detalhado ligado não é problema da lista: a Meta devolveu assim em 23/12/2026
                    conjunto["targeting_optimization_types"] = [{"key": "detailed_targeting", "value": 1}, {"key": "lookalike", "value": 0}]
                    self._aprovar(camp, pub, "ativar")
                    if quando == "antes":
                        ampliar(conjunto)
                    else:
                        def ao_ativar(ch: ChamadaHTTP, _srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
                            if ch.method == "POST" and ch.rel_path == cid and (ch.json_body or {}).get("status") == "ACTIVE":
                                ampliar(conjunto)
                            return None
                        self.srv.interceptor = ao_ativar
                    with self.assertRaises((AnuncioConflitoErro, AnuncioIncertoErro)):
                        self._ativar(camp, pub)
                    self.srv.interceptor = None
                    self.assertEqual(self.srv.campanhas[cid]["status"], "PAUSED")
                    self.assertEqual(self._carregar_rev_e_vars(camp)[0]["status"], "pendente_conciliacao")

    def test_lista_retirada_do_arquivo_nao_vai_mais_a_meta(self) -> None:
        self._liberar_lista()
        pub = self._criar_e_publicar()
        camp, asid, cid = pub["campanha_id"], pub["meta_adset_id"], pub["meta_campaign_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="clientes-parceira", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        for retirada in (lambda: self._liberar_lista(None), lambda: self._liberar_lista("produto-beta"),
                         lambda: self._liberar_lista(lista="120005554443332")):
            retirada()
            escritas = len([c for c in self.srv.chamadas if c.method == "POST"])
            with self.assertRaises(AnuncioAcessoNegadoErro):
                self._aplicar(camp, r2)
            self.assertEqual(len([c for c in self.srv.chamadas if c.method == "POST"]), escritas)
            self.assertNotIn("custom_audiences", self.srv.conjuntos[asid]["targeting"])
            self._liberar_lista()
            r2 = editar_campanha_criar_revisao(
                self.cfg, self.sess, campanha_id=camp, idade_min=self._carregar_rev_e_vars(camp)[1]["idade_min"] + 1, clock=self.clock
            )
            self._aprovar(camp, r2, "aplicar_ajuste")
        self.assertTrue(self._aplicar(camp, r2)["ok"])
        self._aprovar(camp, r2, "ativar")
        self._liberar_lista(None)
        with self.assertRaises(AnuncioAcessoNegadoErro):
            self._ativar(camp, r2)
        self.assertEqual(self.srv.campanhas[cid]["status"], "PAUSED")

    def test_lista_retirada_no_meio_da_operacao_nao_chega_ao_conjunto(self) -> None:
        for acao in ("ajuste", "criação"):
            with self.subTest(acao=acao):
                self._liberar_lista()
                feito: list[bool] = []

                def retirar(ch: ChamadaHTTP, srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
                    # a última leitura antes de gravar: o pai, no ajuste; os conjuntos que já existem, na criação
                    if ch.method == "GET" and (ch.rel_path in srv.campanhas if acao == "ajuste" else ch.rel_path.endswith("/adsets")) and not feito:
                        feito.append(True)
                        self._liberar_lista(None)
                    return None

                if acao == "ajuste":
                    pub = self._criar_e_publicar()
                    camp, asid = pub["campanha_id"], pub["meta_adset_id"]
                    r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="clientes-parceira", clock=self.clock)
                    self._aprovar(camp, r2, "aplicar_ajuste")
                    # a primeira leitura é a conferência geral, antes da seção crítica: só vale retirar depois dela
                    leituras: list[bool] = []

                    def depois_da_conferencia(ch: ChamadaHTTP, srv: ServidorMetaAdsRealista) -> HttpRespConector | None:
                        if ch.method == "GET" and ch.rel_path == asid:
                            leituras.append(True)
                        return retirar(ch, srv) if len(leituras) >= 2 else None

                    self.srv.interceptor = depois_da_conferencia
                    with self.assertRaises(AnuncioAcessoNegadoErro):
                        self._aplicar(camp, r2)
                    self.assertNotIn("custom_audiences", self.srv.conjuntos[asid]["targeting"])
                else:
                    antes = set(self.srv.conjuntos)
                    self.srv.interceptor = retirar
                    with self.assertRaises(AnuncioAcessoNegadoErro):
                        self._criar_e_publicar(publico="clientes-parceira")
                    self.assertEqual(set(self.srv.conjuntos), antes)
                self.srv.interceptor = None
                self.assertTrue(feito)

    def test_ajuste_com_lista_retirada_nao_e_reconhecido_nem_aprovado(self) -> None:
        self._liberar_lista()
        pub = self._criar_e_publicar()
        camp = pub["campanha_id"]
        r2 = editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=camp, publico="clientes-parceira", clock=self.clock)
        self._aprovar(camp, r2, "aplicar_ajuste")
        self._atrasar_leitura(passageiro=False)
        with self.assertRaises(AnuncioIncertoErro):
            self._aplicar(camp, r2)
        self.srv.interceptor = None

        def inspecionar() -> tuple[str, int]:
            inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
            depois = self._carregar_rev_e_vars(camp)[0]
            return depois["status"], depois["revisao_publicada_id"]

        self._liberar_lista(None)
        self.assertEqual(inspecionar(), ("pendente_conciliacao", pub["revisao_id"]))
        self._liberar_lista()
        self.assertEqual(inspecionar(), ("pausada", r2["revisao_id"]))
        self._liberar_lista(None)
        with self.assertRaisesRegex(AnuncioAcessoNegadoErro, "não está liberado"):
            self._aprovar(camp, r2, "ativar")

    def test_tela_da_marca_nao_mostra_lista_de_outra(self) -> None:
        self._liberar_lista()
        pub = self._criar_e_publicar(publico="clientes-parceira")
        camp, asid = pub["campanha_id"], pub["meta_adset_id"]
        criar_usuario(self.cfg.db_path, username="so_alfa", nome="Só Alfa", senha="SenhaForte!2026", papel="aprovador", marcas_slugs=["produto-alfa"])
        _, so_alfa = autenticar_usuario(self.cfg, username="so_alfa", senha="SenhaForte!2026", ip="127.0.0.1", clock=self.clock)
        alvo = self.srv.conjuntos[asid]["targeting"]
        alvo["custom_audiences"] = [{"id": "120001112223334", "name": "Lista"}, {"id": "120005554443332", "name": "Clientes da Beta"}]
        alvo["excluded_custom_audiences"] = [{"id": "120006665554443", "name": "Ex-clientes da Beta"}]
        inspecionar_campanha(self.cfg, self.sess, campanha_id=camp, transport=self.srv, clock=self.clock)
        visto = json.dumps(obter_detalhe_campanha(self.cfg, so_alfa, campanha_id=camp, clock=self.clock), ensure_ascii=False, default=str)
        for segredo in ("120005554443332", "120006665554443", "da Beta"):
            self.assertNotIn(segredo, visto)
        self.assertIn("120001112223334", visto)
        self.assertIn("Lista de fora desta marca", visto)
        self.assertIn("Público de lista remoto ausente ou diferente do aprovado", visto)

    def test_lista_de_outra_marca_nao_entra(self) -> None:
        self._liberar_lista("produto-beta")
        pub = self._criar_e_publicar()
        with self.assertRaisesRegex(AnuncioMetaErro, "não encontrado no catálogo"):
            editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=pub["campanha_id"], publico="clientes-parceira", clock=self.clock)

    def test_lista_nao_se_mistura_com_interesse_nem_com_outro_objetivo(self) -> None:
        api = MetaAdsAPI(TOKEN_ESCRITA_SINTETICO, CONTA_ACT, transport=self.srv)
        lista = [{"id": "120001112223334", "name": "Lista"}]
        for nome, spec in {
            "com interesse": _spec_sintetico(publico_listas=lista, publico_detalhado=grupos_interesse()),
            "em vendas": _spec_sintetico("vendas", publico_listas=lista),
            "ID inválido": _spec_sintetico(publico_listas=[{"id": "x"}]),
        }.items():
            with self.subTest(caso=nome), self.assertRaises(ErroMetaAds):
                api.criar_conjunto(spec, api.criar_campanha(_spec_sintetico()))

    def test_publico_especifico_so_em_trafego_e_do_catalogo(self) -> None:
        pub = self._criar_e_publicar(objetivo="vendas", pixel_id="900666777888", evento="PURCHASE")
        with self.assertRaisesRegex(AnuncioMetaErro, "só para campanhas de tráfego"):
            editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=pub["campanha_id"], publico="quem-cuida-de-plantas", clock=self.clock)
        with self.assertRaisesRegex(AnuncioMetaErro, "não encontrado no catálogo"):
            editar_campanha_criar_revisao(self.cfg, self.sess, campanha_id=pub["campanha_id"], publico="inventado", clock=self.clock)

    def test_publicacao_com_200_sem_recibo_ou_500_fica_incerta_e_impede_criacao_duplicada(self) -> None:
        for nome, hook in (
            (
                "http_200_sem_recibo",
                lambda ch, _s: _resp_json({}, status=200) if ch.method == "POST" and ch.rel_path.endswith("/campaigns") and (ch.json_body or {}).get("execution_options") != ["validate_only"] else None,
            ),
            (
                "http_500_em_create",
                lambda ch, _s: _resp_json({"error": {"message": "Erro 500 interno"}}, status=500) if ch.method == "POST" and ch.rel_path.endswith("/campaigns") and (ch.json_body or {}).get("execution_options") != ["validate_only"] else None,
            ),
        ):
            with self.subTest(cenario=nome):
                self.srv = ServidorMetaAdsRealista()
                self.srv.interceptor = hook
                rasc = criar_rascunho_campanha(
                    self.cfg,
                    self.sess,
                    marca_slug="produto-alfa",
                    nome=f"Campanha {nome}",
                    objetivo="trafego",
                    url_destino="https://produto.exemplo.example/oferta",
                    orcamento_centavos=50000,
                    inicio="2026-12-15T09:00:00-03:00",
                    fim="2026-12-22T23:59:59-03:00",
                    pagina_vinculo_id=self.vinculo["id"],
                    paises=["BR"],
                    idade_min=21,
                    idade_max=55,
                    variantes=[
                        {
                            "nome": "Peca",
                            "mensagem": "Texto sintetico.",
                            "titulo": "Titulo",
                            "cta": "LEARN_MORE",
                            "tipo": "imagem",
                            "midia_id": self.midia["id"],
                        }
                    ],
                    clock=self.clock,
                )
                aprovar_operacao_campanha(
                    self.cfg,
                    self.sess,
                    campanha_id=rasc["campanha_id"],
                    revisao_id=rasc["revisao_id"],
                    fingerprint_sha256=rasc["fingerprint_sha256"],
                    acao="publicar_pausada",
                    marca_slug="produto-alfa",
                    conta_id=CONTA_ACT,
                    orcamento_centavos=50000,
                    inicio_iso="2026-12-15T09:00:00-03:00",
                    fim_iso="2026-12-22T23:59:59-03:00",
                    variantes_count=1,
                    confirmar_explicitamente=True,
                    clock=self.clock,
                )

                with self.assertRaises(AnuncioIncertoErro):
                    publicar_campanha_pausada(
                        self.cfg,
                        self.sess,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        transport=self.srv,
                        clock=self.clock,
                    )

                camp_pos, _, _ = self._carregar_rev_e_vars(rasc["campanha_id"])
                self.assertEqual(camp_pos["status"], "pendente_conciliacao")
                self.assertIsNone(camp_pos["meta_campaign_id"])  # não inventou ID!

                # Reenvio bloqueado -> sem criação duplicada
                self.srv.interceptor = None
                posts_antes = len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path.endswith("/campaigns")])
                with self.assertRaises(AnuncioConflitoErro):
                    publicar_campanha_pausada(
                        self.cfg,
                        self.sess,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        chave_idempotencia=f"segunda-tentativa-{nome}",
                        transport=self.srv,
                        clock=self.clock,
                    )
                posts_depois = len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path.endswith("/campaigns")])
                self.assertEqual(posts_depois, posts_antes)

    def test_aplicar_ajuste_com_http_500_fica_pendente_conciliacao_e_bloqueia_reenvio(self) -> None:
        pub = self._criar_e_publicar(objetivo="trafego")
        asid = pub["meta_adset_id"]
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            orcamento_centavos=62000,
            fim="2026-12-27T23:59:59-03:00",
            clock=self.clock,
        )
        aprovar_operacao_campanha(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"],
            acao="aplicar_ajuste",
            marca_slug="produto-alfa",
            conta_id=CONTA_ACT,
            orcamento_centavos=62000,
            inicio_iso="2026-12-15T09:00:00-03:00",
            fim_iso="2026-12-27T23:59:59-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )

        self.srv.interceptor = lambda ch, _s: (
            _resp_json({"error": {"message": f"Erro 500 com {TOKEN_ESCRITA_SINTETICO}"}}, status=500)
            if ch.method == "POST" and ch.rel_path == asid
            else None
        )
        with self.assertRaises(AnuncioIncertoErro) as ctx:
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                transport=self.srv,
                clock=self.clock,
            )
        self.assertNotIn(TOKEN_ESCRITA_SINTETICO, str(ctx.exception))

        camp_pos, _, _ = self._carregar_rev_e_vars(pub["campanha_id"])
        self.assertEqual(camp_pos["status"], "pendente_conciliacao")
        self.assertNotIn(TOKEN_ESCRITA_SINTETICO, camp_pos["pendente_motivo"])

        # Reenvio bloqueado enquanto pendente de conciliação
        self.srv.interceptor = None
        with self.assertRaises(AnuncioConflitoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                chave_idempotencia="reenvio-pos-500",
                transport=self.srv,
                clock=self.clock,
            )


    def test_aplicar_ajuste_bloqueia_troca_de_criativo_e_troca_de_pai_toctou_na_mesma_conta(self) -> None:
        pub = self._criar_e_publicar(objetivo="trafego")
        cid = pub["meta_campaign_id"]
        asid = pub["meta_adset_id"]
        _, _, vars_r1 = self._carregar_rev_e_vars(pub["campanha_id"])
        ad_id = vars_r1[0]["meta_ad_id"]

        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            orcamento_centavos=68000,
            fim="2026-12-28T23:59:59-03:00",
            clock=self.clock,
        )
        aprovar_operacao_campanha(
            self.cfg,
            self.sess,
            campanha_id=pub["campanha_id"],
            revisao_id=r2["revisao_id"],
            fingerprint_sha256=r2["fingerprint_sha256"],
            acao="aplicar_ajuste",
            marca_slug="produto-alfa",
            conta_id=CONTA_ACT,
            orcamento_centavos=68000,
            inicio_iso="2026-12-15T09:00:00-03:00",
            fim_iso="2026-12-28T23:59:59-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )

        # 1. Troca de criativo antes do ajuste é barrada pela revalidação contra r1
        cr_orig = copy.deepcopy(self.srv.anuncios[ad_id]["creative"])
        self.srv.anuncios[ad_id]["creative"] = {"id": "777888999"}
        with self.assertRaises(AnuncioConflitoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                chave_idempotencia="ajuste-criativo-trocado",
                transport=self.srv,
                clock=self.clock,
            )
        self.assertEqual(len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path == asid]), 0)
        self.srv.anuncios[ad_id]["creative"] = cr_orig
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET status = 'pausada', pendente_motivo = '' WHERE id = ?", (pub["campanha_id"],))

        # 2. TOCTOU: pai trocado para outra campanha PAUSED da MESMA conta após pré-checagem, antes do POST de editar_conjunto
        outra_camp_id = "900900900"
        self.srv.campanhas[outra_camp_id] = {**copy.deepcopy(self.srv.campanhas[cid]), "id": outra_camp_id}
        gets_conj = {"n": 0}

        def trocar_pai_antes_do_post(ch: ChamadaHTTP, s: ServidorMetaAdsRealista) -> HttpRespConector | None:
            if ch.method == "GET" and ch.rel_path == asid:
                gets_conj["n"] += 1
                # 1º GET = _verificar_integridade_remota (r1); 2º GET = entrada de editar_conjunto; 3º GET = revalidação imediata antes do POST
                if gets_conj["n"] == 3:
                    s.conjuntos[asid]["campaign_id"] = outra_camp_id
            return None

        self.srv.interceptor = trocar_pai_antes_do_post
        with self.assertRaises(Exception):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                chave_idempotencia="ajuste-toctou-pai",
                transport=self.srv,
                clock=self.clock,
            )
        self.srv.interceptor = None
        # Bloqueado ANTES do POST!
        self.assertEqual(len([c for c in self.srv.chamadas if c.method == "POST" and c.rel_path == asid]), 0)
        self.srv.conjuntos[asid]["campaign_id"] = cid

        # 3. HTTP 200 sem recibo (sem success==true) em editar_conjunto -> pendente_conciliacao
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET status = 'pausada', pendente_motivo = '' WHERE id = ?", (pub["campanha_id"],))
        self.srv.interceptor = lambda ch, _s: (
            _resp_json({}, status=200) if ch.method == "POST" and ch.rel_path == asid else None
        )
        with self.assertRaises(AnuncioIncertoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess,
                campanha_id=pub["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                chave_idempotencia="ajuste-200-sem-recibo",
                transport=self.srv,
                clock=self.clock,
            )
        camp_pos, _, _ = self._carregar_rev_e_vars(pub["campanha_id"])
        self.assertEqual(camp_pos["status"], "pendente_conciliacao")


if __name__ == "__main__":
    unittest.main()
