"""Testes defensivos de serialização, fences, revogação e concorrência financeira em anúncios Meta.

Cobertura:
- Corrida entre `ativar_campanha` e `pausar_campanha` em threads e em múltiplos processos reais
  (`multiprocessing` spawn), garantindo prevalência da pausa confirmada e que operação antiga
  jamais ative ou grave `ativa` após pausa confirmada.
- Espera/recusa significativa via trava exclusiva inter-processo (`_trava_campanha_execucao`).
- Invalidação de aceites anteriores ao pausar (`ativar`, `retomar`, `aplicar_ajuste`),
  exigência de nova aprovação pós-pausa e bloqueio de pré-aprovação dupla `ativar`/`retomar`.
- Revalidação de vínculo de Página, alçada, usuário/escopo e MESMO `token_cifrado` antes de
  escrever em `aplicar_ajuste_campanha` e imediatamente antes de habilitar o pai em `ativar_campanha`.
- Exigência de recibo efetivo do pai e readback explícito para marcar `ativa`/`pausada`
  (incluindo falhas incertas, recibos vazios/falsos, `effective_status` contraditório e
  impedimento de autorização implícita de orçamento em `inspecionar_campanha`).
- Filas de operações concorrentes (dupla ativação, dupla pausa, aprovação/ajuste durante operação).
"""
from __future__ import annotations

import datetime as dt
import fcntl
import io
import json
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import app.anuncios_meta as anuncios_meta
from app.ads_alcada import ARQUIVO as ALCADA_ARQUIVO
from app.anuncios_meta import (
    AnuncioAcessoNegadoErro,
    AnuncioConflitoErro,
    AnuncioIncertoErro,
    aplicar_ajuste_campanha,
    aprovar_operacao_campanha,
    ativar_campanha,
    criar_rascunho_campanha,
    desautorizar_credencial_escrita_meta,
    desvincular_pagina_produto,
    editar_campanha_criar_revisao,
    inspecionar_campanha,
    pausar_campanha,
    publicar_campanha_pausada,
    registrar_midia_anuncio,
    salvar_credencial_escrita_meta,
    vincular_pagina_produto,
)
from app.auth import autenticar_usuario, criar_usuario
from app.conectores import registrar_conector
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca

from app import meta_ads_api

meta_ads_api._dormir = lambda _s: None  # releitura da Meta sem espera real nos testes


class FakeErroMetaAds(RuntimeError):
    def __init__(self, mensagem: str, *, incerto: bool = False):
        super().__init__(mensagem)
        self.incerto = bool(incerto)


def _png_bytes(cor: str = "#3730A3") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (240, 240), cor).save(buf, format="PNG")
    return buf.getvalue()


class FileBackedMetaAdsAPI:
    """Stub sintético compartilhável entre processos reais via arquivo JSON + flock (zero rede)."""

    def __init__(
        self,
        token: str,
        conta_id: str,
        transport=None,
        *,
        state_file: Path,
        hooks: dict | None = None,
    ):
        self.token = token
        self.conta_id = conta_id
        self.transport = transport
        self.state_file = Path(state_file)
        self.hooks = hooks or {}

    def _with_state(self, fn):
        lock_path = self.state_file.with_suffix(".lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = json.loads(self.state_file.read_text("utf-8"))
            res = fn(data)
            self.state_file.write_text(json.dumps(data), encoding="utf-8")
            return res
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _run_hook(self, chave: str, *args):
        hook = self.hooks.get(chave)
        if hook is not None:
            return hook(self, *args)
        return None

    def paginas_anunciaveis(self, *, instagram: bool = False):
        return [
            {
                "nome": "Produto Alfa Oficial",
                "pagina_id": "100200300400500",
                "instagram_id": "178414000111222" if instagram else "",
                "instagram_handle": "produtoalfa",
            }
        ]

    def verificar_conta(self):
        return {"id":self.conta_id,"account_status":1,"currency":"BRL","timezone_name":"America/Sao_Paulo"}

    def validar_campanha(self, spec: dict) -> dict:
        self._with_state(lambda st: st["chamadas"].append(["validar_campanha", self.conta_id]))
        return {"valido": True, "modo": "validate_only"}

    def criar_campanha(self, spec: dict) -> str:
        def _op(st):
            st["seq"] += 1
            cid = f"120299000{st['seq']}"
            st["campanhas"][cid] = {
                "id": cid,
                "account_id": self.conta_id,
                "name": spec["nome"],
                "objective": "OUTCOME_TRAFFIC",
                "special_ad_categories": [],
                "is_adset_budget_sharing_enabled": False,
                "status": "PAUSED",
                "effective_status": "PAUSED",
            }
            st["chamadas"].append(["criar_campanha", cid])
            return cid

        return self._with_state(_op)

    def criar_conjunto(self, spec: dict, campanha_id: str) -> str:
        def _op(st):
            st["seq"] += 1
            asid = f"120288000{st['seq']}"
            st["conjuntos"][asid] = {
                "id": asid,
                "account_id": self.conta_id,
                "campaign_id": campanha_id,
                "status": "PAUSED",
                "effective_status": "PAUSED",
                "lifetime_budget": str(spec["orcamento_centavos"]),
                "daily_budget": None,
                "optimization_goal":"LINK_CLICKS",
                "billing_event":"IMPRESSIONS",
                "destination_type":"WEBSITE",
                "promoted_object":None,
                "start_time": spec["inicio"],
                "end_time": spec["fim"],
                "targeting": {
                    "geo_locations": {"countries": spec["paises"]},
                    "age_min": spec["idade_min"],
                    "age_max": spec["idade_max"],
                    "targeting_automation": {"advantage_audience": 0},
                    **({} if spec.get("instagram_id") else {"publisher_platforms":["facebook"]}),
                },
            }
            st["chamadas"].append(["criar_conjunto", asid])
            return asid

        return self._with_state(_op)

    def enviar_midia(self, path: str, tipo: str) -> str:
        def _op(st):
            st["seq"] += 1
            mid = f"img_hash_{st['seq']}"
            st["chamadas"].append(["enviar_midia", mid])
            return mid

        return self._with_state(_op)

    def criar_criativo(self, spec: dict, variante: dict, midia_id: str, capa_hash: str | None = None) -> str:
        def _op(st):
            st["seq"] += 1
            crid = f"120277000{st['seq']}"
            st["criativos"][crid] = {"id": crid, "midia_id": midia_id, "capa_hash": capa_hash}
            st["chamadas"].append(["criar_criativo", crid])
            return crid

        return self._with_state(_op)

    def criar_anuncio(self, spec: dict, variante: dict, conjunto_id: str, criativo_id: str) -> str:
        def _op(st):
            conj = st["conjuntos"][conjunto_id]
            st["seq"] += 1
            adid = f"120266000{st['seq']}"
            st["anuncios"][adid] = {
                "id": adid,
                "account_id": self.conta_id,
                "campaign_id": conj["campaign_id"],
                "adset_id": conjunto_id,
                "creative": {"id": criativo_id},
                "name": variante["nome"],
                "status": "PAUSED",
                "effective_status": "PAUSED",
            }
            st["chamadas"].append(["criar_anuncio", adid])
            return adid

        return self._with_state(_op)

    def definir_status(self, tipo: str, obj_id: str, status: str):
        # Permite injeção de hook antes de mutar (ex.: barreira multi-thread / multiprocesso)
        override = self._run_hook(f"definir_status:{tipo}:{status}", tipo, obj_id, status)
        if override is not None:
            return override
        override_any = self._run_hook("definir_status", tipo, obj_id, status)
        if override_any is not None:
            return override_any

        def _op(st):
            tabela = {"campanha": "campanhas", "conjunto": "conjuntos", "anuncio": "anuncios"}[tipo]
            obj = st[tabela][obj_id]
            obj["status"] = status
            obj["effective_status"] = status
            st["chamadas"].append(["definir_status", tipo, obj_id, status])
            if tipo == "campanha":
                st["historico_pai"].append(status)
            return {"id": obj_id, "tipo": tipo, "account_id": self.conta_id, "status": status, "success": True}

        return self._with_state(_op)

    def editar_conjunto(self, conjunto_id: str, spec: dict, *, campaign_id: str):
        override = self._run_hook("editar_conjunto", conjunto_id, spec)
        if override is not None:
            return override

        def _op(st):
            conj = st["conjuntos"][conjunto_id]
            camp = st["campanhas"][conj["campaign_id"]]
            assert conj["campaign_id"] == campaign_id
            if camp["status"] != "PAUSED":
                raise FakeErroMetaAds("Campanha pai deve estar PAUSED ao editar conjunto.")
            conj["lifetime_budget"] = str(spec["orcamento_centavos"])
            conj["start_time"] = spec["inicio"]
            conj["end_time"] = spec["fim"]
            st["chamadas"].append(["editar_conjunto", conjunto_id, spec["orcamento_centavos"]])
            return {"success": True, "id": conjunto_id}

        return self._with_state(_op)

    def estado(self, tipo: str, obj_id: str):
        override = self._run_hook(f"estado:{tipo}", tipo, obj_id)
        if override is not None:
            return override

        def _op(st):
            tabela = {"campanha": "campanhas", "conjunto": "conjuntos", "anuncio": "anuncios"}[tipo]
            st["chamadas"].append(["estado", tipo, obj_id])
            return dict(st[tabela][obj_id])

        return self._with_state(_op)

    def membros(self, campanha_id: str) -> dict:
        self._run_hook("membros", campanha_id)

        def _op(st):
            conjs = [cid for cid, d in st["conjuntos"].items() if d["campaign_id"] == campanha_id]
            ads = [aid for aid, d in st["anuncios"].items() if d["campaign_id"] == campanha_id]
            st["chamadas"].append(["membros", campanha_id])
            return {"conjuntos": conjs, "anuncios": ads}

        return self._with_state(_op)


# --- Workers de nível de módulo para testes reais de multiprocesso (spawn) ---


def _worker_ativar_multiprocesso(
    env_dict: dict[str, str],
    state_file_str: str,
    sinal_no_pai_str: str,
    sinal_liberar_pai_str: str,
    now_ts: float,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int,
    result_file_str: str,
) -> None:
    cfg = load_config(env_dict)
    clock = lambda: now_ts
    _, sess = autenticar_usuario(cfg, username="aprov_p1", senha="SenhaAprovP1!2026", ip="127.0.0.1", clock=clock)
    state_file = Path(state_file_str)
    sinal_no_pai = Path(sinal_no_pai_str)
    sinal_liberar = Path(sinal_liberar_pai_str)

    def hook_pai_active(_api, _tipo, _obj_id, _status):
        # Sinaliza ao processo irmão que o POST do pai está em voo (dentro da trava exclusiva!)
        sinal_no_pai.write_text("in_flight", encoding="utf-8")
        prazo = time.monotonic() + 10.0
        while not sinal_liberar.exists() and time.monotonic() < prazo:
            time.sleep(0.01)
        return None

    def factory(token: str, conta_id: str, transport=None):
        return FileBackedMetaAdsAPI(
            token,
            conta_id,
            transport=transport,
            state_file=state_file,
            hooks={"definir_status:campanha:ACTIVE": hook_pai_active},
        )

    out: dict = {"ok": False, "erro_tipo": "", "erro": ""}
    try:
        res = ativar_campanha(
            cfg,
            sess,
            campanha_id=campanha_id,
            revisao_id=revisao_id,
            fingerprint_sha256=fingerprint_sha256,
            aprovacao_id=aprovacao_id,
            api_factory=factory,
            clock=clock,
        )
        out["ok"] = True
        out["res"] = res
    except Exception as exc:
        out["erro_tipo"] = type(exc).__name__
        out["erro"] = str(exc)
    Path(result_file_str).write_text(json.dumps(out), encoding="utf-8")


def _worker_pausar_multiprocesso(
    env_dict: dict[str, str],
    state_file_str: str,
    now_ts: float,
    campanha_id: int,
    result_file_str: str,
) -> None:
    cfg = load_config(env_dict)
    clock = lambda: now_ts + 1.0
    _, sess = autenticar_usuario(cfg, username="aprov_p1", senha="SenhaAprovP1!2026", ip="127.0.0.1", clock=clock)
    state_file = Path(state_file_str)

    def factory(token: str, conta_id: str, transport=None):
        return FileBackedMetaAdsAPI(token, conta_id, transport=transport, state_file=state_file)

    out: dict = {"ok": False, "erro_tipo": "", "erro": ""}
    try:
        res = pausar_campanha(
            cfg,
            sess,
            campanha_id=campanha_id,
            api_factory=factory,
            clock=clock,
        )
        out["ok"] = True
        out["res"] = res
    except Exception as exc:
        out["erro_tipo"] = type(exc).__name__
        out["erro"] = str(exc)
    Path(result_file_str).write_text(json.dumps(out), encoding="utf-8")


def _worker_segurar_trava_multiprocesso(db_path_str: str, campanha_id: int, pronto_str: str, soltar_str: str) -> None:
    pronto = Path(pronto_str)
    soltar = Path(soltar_str)
    with anuncios_meta._trava_campanha_execucao(Path(db_path_str), campanha_id, timeout_segundos=5.0):
        pronto.write_text("locked", encoding="utf-8")
        prazo = time.monotonic() + 10.0
        while not soltar.exists() and time.monotonic() < prazo:
            time.sleep(0.01)


class TestAnunciosFencesConcorrencia(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_dict = {
            "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            "SOCIAL_CONFIG_DIR": str(self.base / "config"),
            "SOCIAL_STATE_DIR": str(self.base / "state"),
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
        }
        self.cfg = load_config(self.env_dict)
        gerar_segredos(self.cfg.config_dir)
        self._escrever_alcada(
            administrar_conta=["aprov_all"],
            consultar_cobranca=["aprov_all"],
            autorizar_verba=["aprov_p1", "aprov_all"],
        )
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.now_ts = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.clock = lambda: self.now_ts

        self.marca_dona = criar_marca(self.cfg.db_path, slug="holding-central", nome="Holding Central")
        self.marca_p1 = criar_marca(self.cfg.db_path, slug="produto-alfa", nome="Produto Alfa")

        criar_usuario(
            self.cfg.db_path,
            username="aprov_all",
            senha="SenhaAprovAll!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "produto-alfa"],
            nome="Aprovador Total",
        )
        criar_usuario(
            self.cfg.db_path,
            username="aprov_p1",
            senha="SenhaAprovP1!2026",
            papel="aprovador",
            marcas_slugs=["produto-alfa"],
            nome="Aprovador Alfa",
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_p1",
            senha="SenhaEditorP1!2026",
            papel="editor",
            marcas_slugs=["produto-alfa"],
            nome="Editor Alfa",
        )

        self.act_central = "act_8877665544"
        self.read_token = "META_READ_SYNTH_TOKEN_" + ("r" * 18)
        self.write_token = "EAASYNTHWRITE_" + ("W" * 30)

        self.state_file = self.base / "meta_state.json"
        self.state_file.write_text(
            json.dumps(
                {
                    "seq": 0,
                    "chamadas": [],
                    "historico_pai": [],
                    "campanhas": {},
                    "conjuntos": {},
                    "criativos": {},
                    "anuncios": {},
                }
            ),
            encoding="utf-8",
        )
        self.hooks: dict = {}

        def factory(token: str, conta_id: str, transport=None):
            return FileBackedMetaAdsAPI(
                token,
                conta_id,
                transport=transport,
                state_file=self.state_file,
                hooks=self.hooks,
            )

        self.api_factory = factory

        registrar_conector(
            self.cfg,
            marca_id=int(self.marca_dona["id"]),
            provedor="meta_ads",
            nome="Meta Ads Leitura Central",
            identificador_externo=self.act_central,
            modo_auth="token_sistema",
            segredo_payload={"access_token": self.read_token},
            username="aprov_all",
            clock=self.clock,
        )
        self.sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        self.sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        self.sess_ed = self._sessao("editor_p1", "SenhaEditorP1!2026")

        salvar_credencial_escrita_meta(
            self.cfg,
            self.sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            access_token=self.write_token,
            nome="Escrita Central",
            clock=self.clock,
        )
        anuncios_meta.testar_credencial_escrita_meta(
            self.cfg, self.sess_all, marca_dona_slug="holding-central", conta_id=self.act_central,
            api_factory=self.api_factory, clock=self.clock,
        )
        self.pag = vincular_pagina_produto(
            self.cfg,
            self.sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            marca_produto_slug="produto-alfa",
            pagina_id="100200300400500",
            api_factory=self.api_factory,
            clock=self.clock,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _escrever_alcada(
        self,
        *,
        administrar_conta: list[str],
        consultar_cobranca: list[str],
        autorizar_verba: list[str],
    ) -> None:
        acl = self.cfg.config_dir / ALCADA_ARQUIVO
        acl.write_text(
            json.dumps(
                {
                    "versao": 1,
                    "contas": ["act_8877665544"],
                    "administrar_conta": administrar_conta,
                    "consultar_cobranca": consultar_cobranca,
                    "autorizar_verba": autorizar_verba,
                }
            ),
            encoding="utf-8",
        )
        acl.chmod(0o600)

    def _sessao(self, usuario: str, senha: str):
        _, sess = autenticar_usuario(self.cfg, username=usuario, senha=senha, ip="127.0.0.1", clock=self.clock)
        return sess

    def _meta_state(self) -> dict:
        return json.loads(self.state_file.read_text("utf-8"))

    def _criar_e_publicar_campanha(self, nome: str = "Campanha Fence", orcamento: int = 15000) -> dict:
        mid = registrar_midia_anuncio(
            self.cfg,
            self.sess_p1,
            marca_slug="produto-alfa",
            nome_arquivo="arte.png",
            data=_png_bytes(),
            clock=self.clock,
        )
        rasc = criar_rascunho_campanha(
            self.cfg,
            self.sess_p1,
            marca_slug="produto-alfa",
            nome=nome,
            objetivo="trafego",
            url_destino="https://alfa.exemplo.com.br/",
            orcamento_centavos=orcamento,
            inicio="2026-12-12T09:00:00-03:00",
            fim="2026-12-19T23:59:00-03:00",
            pagina_vinculo_id=int(self.pag["id"]),
            variantes=[{"nome": "V1", "mensagem": "Texto", "titulo": "Titulo", "cta": "LEARN_MORE", "midia_id": mid["id"]}],
            clock=self.clock,
        )
        ap_pub = aprovar_operacao_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_id=self.act_central,
            orcamento_centavos=orcamento,
            inicio_iso="2026-12-12T09:00:00-03:00",
            fim_iso="2026-12-19T23:59:00-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )
        pub = publicar_campanha_pausada(
            self.cfg,
            self.sess_p1,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            aprovacao_id=ap_pub["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )
        return {
            **rasc,
            "meta_campaign_id": pub["meta_campaign_id"],
            "meta_adset_id": pub["meta_adset_id"],
            "orcamento_centavos": orcamento,
            "inicio_iso": "2026-12-12T09:00:00-03:00",
            "fim_iso": "2026-12-19T23:59:00-03:00",
        }

    def _aprovar(self, info: dict, acao: str, *, revisao_id: int | None = None, fp: str | None = None, orc: int | None = None, fim: str | None = None) -> dict:
        return aprovar_operacao_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=revisao_id or info["revisao_id"],
            fingerprint_sha256=fp or info["fingerprint_sha256"],
            acao=acao,
            marca_slug="produto-alfa",
            conta_id=self.act_central,
            orcamento_centavos=orc or info["orcamento_centavos"],
            inicio_iso=info["inicio_iso"],
            fim_iso=fim or info["fim_iso"],
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )

    def _ler_campanha_db(self, campanha_id: int) -> dict:
        with connect(self.cfg.db_path) as conn:
            row = conn.execute("SELECT * FROM anuncios_campanhas WHERE id = ?", (campanha_id,)).fetchone()
            assert row is not None
            return dict(row)

    # --- 1. Corrida: pausa prevalece sobre ativação (pré-pai, in-flight em threads, e multiprocesso real) ---

    def test_pausa_durante_preparacao_bloqueia_ativacao_antes_do_pai(self):
        info = self._criar_e_publicar_campanha()
        ap = self._aprovar(info, "ativar")
        pausa_disparada = {"ok": False}

        def pausar_em_verif_final(_api, _camp_id):
            # Dispara pausa na segunda chamada de membros (verif_final, imediatamente antes do pai)
            chamadas_membros = [c for c in self._meta_state()["chamadas"] if c[0] == "membros"]
            if len(chamadas_membros) >= 2 and not pausa_disparada["ok"]:
                pausa_disparada["ok"] = True
                res_p = pausar_campanha(
                    self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock
                )
                self.assertTrue(res_p["pausa_confirmada"])
            return None

        self.hooks["membros"] = pausar_em_verif_final
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=info["revisao_id"],
                fingerprint_sha256=info["fingerprint_sha256"],
                aprovacao_id=ap["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )

        self.assertTrue(pausa_disparada["ok"])
        st = self._meta_state()
        self.assertNotIn("ACTIVE", st["historico_pai"])
        self.assertEqual(st["campanhas"][info["meta_campaign_id"]]["status"], "PAUSED")
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pausada")
        self.assertIsNone(camp_db["operacao_ativa_id"])

    def test_corrida_threads_pausa_espera_trava_do_pai_e_prevalece_sobre_ativacao_em_voo(self):
        info = self._criar_e_publicar_campanha()
        ap = self._aprovar(info, "ativar")

        pai_em_voo = threading.Event()
        liberar_pai = threading.Event()
        res_ativ: dict = {}
        res_pausa: dict = {}

        def hook_pai_em_voo(_api, _tipo, _obj_id, _status):
            pai_em_voo.set()
            self.assertTrue(liberar_pai.wait(timeout=5.0))
            return None

        self.hooks["definir_status:campanha:ACTIVE"] = hook_pai_em_voo

        def run_ativar():
            try:
                res_ativ["res"] = ativar_campanha(
                    self.cfg,
                    self.sess_p1,
                    campanha_id=info["campanha_id"],
                    revisao_id=info["revisao_id"],
                    fingerprint_sha256=info["fingerprint_sha256"],
                    aprovacao_id=ap["aprovacao_id"],
                    api_factory=self.api_factory,
                    clock=self.clock,
                )
            except Exception as exc:
                res_ativ["exc"] = exc

        def run_pausar():
            try:
                # Sem hooks na pausa
                p_factory = lambda t, c, transport=None: FileBackedMetaAdsAPI(
                    t, c, transport=transport, state_file=self.state_file
                )
                res_pausa["res"] = pausar_campanha(
                    self.cfg,
                    self.sess_p1,
                    campanha_id=info["campanha_id"],
                    api_factory=p_factory,
                    clock=self.clock,
                )
            except Exception as exc:
                res_pausa["exc"] = exc

        t_at = threading.Thread(target=run_ativar)
        t_at.start()
        self.assertTrue(pai_em_voo.wait(timeout=5.0))

        # Dispara pausa concorrente enquanto ativação segura o flock e está em voo no POST do pai
        t_pa = threading.Thread(target=run_pausar)
        t_pa.start()

        # Aguarda a pausa gravar pausa_epoch/status='pausando' no SQLite e entrar em espera no flock
        prazo = time.monotonic() + 5.0
        while time.monotonic() < prazo:
            if self._ler_campanha_db(info["campanha_id"])["pausa_epoch"] >= 1:
                break
            time.sleep(0.01)
        self.assertGreaterEqual(self._ler_campanha_db(info["campanha_id"])["pausa_epoch"], 1)
        # Pausa NÃO pode ter terminado antes de liberarmos a ativação em voo!
        time.sleep(0.05)
        self.assertTrue(t_pa.is_alive(), "Pausa jamais deve confirmar antes da ativação em voo soltar a trava.")

        liberar_pai.set()
        t_at.join(timeout=10.0)
        t_pa.join(timeout=10.0)
        self.assertFalse(t_at.is_alive())
        self.assertFalse(t_pa.is_alive())

        # Ativação antiga DEVE falhar (preemptada) e pausa DEVE confirmar e prevalecer!
        self.assertIsInstance(res_ativ.get("exc"), AnuncioConflitoErro)
        self.assertNotIn("exc", res_pausa)
        self.assertTrue(res_pausa["res"]["pausa_confirmada"])
        self.assertEqual(res_pausa["res"]["status"], "pausada")

        st = self._meta_state()
        self.assertEqual(st["historico_pai"], ["ACTIVE", "PAUSED"])
        self.assertEqual(st["campanhas"][info["meta_campaign_id"]]["status"], "PAUSED")
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pausada")
        self.assertIsNone(camp_db["operacao_ativa_id"])
        self.assertIsNotNone(camp_db["ultima_pausa_confirmada_em"])

    def test_corrida_multiprocesso_real_pausa_prevalece_sobre_ativacao_em_outro_processo(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Multiprocesso")
        ap = self._aprovar(info, "ativar")

        sinal_no_pai = self.base / "pai_in_flight.flag"
        sinal_liberar = self.base / "liberar_pai.flag"
        res_at_file = self.base / "res_at.json"
        res_pa_file = self.base / "res_pa.json"

        ctx = multiprocessing.get_context("spawn")
        p_at = ctx.Process(
            target=_worker_ativar_multiprocesso,
            args=(
                self.env_dict,
                str(self.state_file),
                str(sinal_no_pai),
                str(sinal_liberar),
                self.now_ts,
                info["campanha_id"],
                info["revisao_id"],
                info["fingerprint_sha256"],
                ap["aprovacao_id"],
                str(res_at_file),
            ),
        )
        p_pa = ctx.Process(
            target=_worker_pausar_multiprocesso,
            args=(
                self.env_dict,
                str(self.state_file),
                self.now_ts,
                info["campanha_id"],
                str(res_pa_file),
            ),
        )

        p_at.start()
        try:
            prazo = time.monotonic() + 10.0
            while not sinal_no_pai.exists() and time.monotonic() < prazo:
                time.sleep(0.02)
            self.assertTrue(sinal_no_pai.exists(), "Processo de ativação não chegou ao pai no prazo.")

            # Dispara pausa em OUTRO PROCESSO (PID distinto) enquanto Processo A está no POST do pai
            p_pa.start()
            prazo_ep = time.monotonic() + 10.0
            while time.monotonic() < prazo_ep:
                if self._ler_campanha_db(info["campanha_id"])["pausa_epoch"] >= 1:
                    break
                time.sleep(0.02)
            self.assertGreaterEqual(self._ler_campanha_db(info["campanha_id"])["pausa_epoch"], 1)
            time.sleep(0.08)
            self.assertTrue(p_pa.is_alive(), "Pausa em outro processo não pode confirmar enquanto ativação retém trava.")

            sinal_liberar.write_text("go", encoding="utf-8")
            p_at.join(timeout=15.0)
            p_pa.join(timeout=15.0)
            self.assertEqual(p_at.exitcode, 0)
            self.assertEqual(p_pa.exitcode, 0)
        finally:
            for p in (p_at, p_pa):
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=3.0)

        out_at = json.loads(res_at_file.read_text("utf-8"))
        out_pa = json.loads(res_pa_file.read_text("utf-8"))
        self.assertFalse(out_at["ok"])
        self.assertEqual(out_at["erro_tipo"], "AnuncioConflitoErro")
        self.assertTrue(out_pa["ok"])
        self.assertTrue(out_pa["res"]["pausa_confirmada"])

        st = self._meta_state()
        self.assertEqual(st["historico_pai"], ["ACTIVE", "PAUSED"])
        self.assertEqual(st["campanhas"][info["meta_campaign_id"]]["status"], "PAUSED")
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pausada")
        self.assertIsNone(camp_db["operacao_ativa_id"])

    def test_pausa_recusa_confirmar_quando_trava_exclusiva_de_outro_processo_nao_libera(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Trava Presa")
        ap = self._aprovar(info, "ativar")
        pronto = self.base / "lock_pronto.flag"
        soltar = self.base / "lock_soltar.flag"

        ctx = multiprocessing.get_context("spawn")
        p_lock = ctx.Process(
            target=_worker_segurar_trava_multiprocesso,
            args=(str(self.cfg.db_path), info["campanha_id"], str(pronto), str(soltar)),
        )
        p_lock.start()
        try:
            prazo = time.monotonic() + 10.0
            while not pronto.exists() and time.monotonic() < prazo:
                time.sleep(0.02)
            self.assertTrue(pronto.exists())

            with mock.patch.object(anuncios_meta, "_LOCK_CAMPANHA_TIMEOUT_SEGUNDOS", 0.08):
                with self.assertRaises(AnuncioIncertoErro):
                    pausar_campanha(
                        self.cfg,
                        self.sess_p1,
                        campanha_id=info["campanha_id"],
                        api_factory=self.api_factory,
                        clock=self.clock,
                    )
        finally:
            soltar.write_text("release", encoding="utf-8")
            p_lock.join(timeout=10.0)

        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pendente_conciliacao")
        self.assertIsNone(camp_db["ultima_pausa_confirmada_em"])
        # Mesmo sem confirmar pausa, aprovações anteriores já foram invalidadas por segurança!
        with connect(self.cfg.db_path) as conn:
            ap_row = conn.execute("SELECT * FROM anuncios_aprovacoes WHERE id = ?", (ap["aprovacao_id"],)).fetchone()
            self.assertIsNotNone(ap_row["invalidada_em"])

    # --- 2. Invalidação de aceites anteriores ao pausar & proibição de pré-aprovação ---

    def test_pre_aprovacao_dupla_ativar_retomar_bloqueada_e_pausa_invalida_aceites_antigos(self):
        info = self._criar_e_publicar_campanha()
        ap1 = self._aprovar(info, "ativar")

        # Tentar pré-aprovar 'retomar' enquanto já existe 'ativar' vigente -> bloqueado!
        with self.assertRaises(AnuncioConflitoErro):
            self._aprovar(info, "retomar")

        # Mesmo idempotência da mesma ação funciona sem criar segunda linha
        ap1_dup = self._aprovar(info, "ativar")
        self.assertTrue(ap1_dup["idempotente"])
        self.assertEqual(ap1_dup["aprovacao_id"], ap1["aprovacao_id"])

        # Pausar ANTES de consumir ap1 invalida ap1 imediatamente!
        pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=info["revisao_id"],
                fingerprint_sha256=info["fingerprint_sha256"],
                aprovacao_id=ap1["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=info["revisao_id"],
                fingerprint_sha256=info["fingerprint_sha256"],
                api_factory=self.api_factory,
                clock=self.clock,
            )

        # Nova aprovação DEPOIS da pausa permite ativar
        ap2 = self._aprovar(info, "ativar")
        self.assertNotEqual(ap2["aprovacao_id"], ap1["aprovacao_id"])
        res_at = ativar_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"],
            aprovacao_id=ap2["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )
        self.assertEqual(res_at["status"], "ativa")

        # Não pode aprovar retomada enquanto ativa
        with self.assertRaises(AnuncioConflitoErro):
            self._aprovar(info, "retomar")

        # Pausa novamente -> retomar na MESMA revisão r1 exige nova aprovação dada DEPOIS da pausa!
        pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=info["revisao_id"],
                fingerprint_sha256=info["fingerprint_sha256"],
                aprovacao_id=ap2["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )

        ap3 = self._aprovar(info, "retomar")
        res_ret = ativar_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"],
            aprovacao_id=ap3["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )
        self.assertEqual(res_ret["status"], "ativa")

    # --- 3. Ajuste revalida vínculo de Página, alçada, credencial/token e aprovação antes de escrever ---

    def test_ajuste_bloqueia_pagina_desvinculada_na_entrada_e_durante_execucao(self):
        info = self._criar_e_publicar_campanha()
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            orcamento_centavos=22000,
            clock=self.clock,
        )
        ap_aj = self._aprovar(info, "aplicar_ajuste", revisao_id=r2["revisao_id"], fp=r2["fingerprint_sha256"], orc=22000)

        # 3A. Desvincula página durante o pré-check remoto (imediatamente antes de editar_conjunto!)
        revogou = {"done": False}

        def desvincular_antes_escrita(_api, _tipo, _obj_id):
            if not revogou["done"]:
                revogou["done"] = True
                desvincular_pagina_produto(
                    self.cfg,
                    self.sess_all,
                    marca_dona_slug="holding-central",
                    vinculo_id=int(self.pag["id"]),
                    clock=self.clock,
                )
            return None

        self.hooks["estado:conjunto"] = desvincular_antes_escrita
        with self.assertRaises((AnuncioAcessoNegadoErro, AnuncioConflitoErro)):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                aprovacao_id=ap_aj["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.hooks.clear()
        self.assertEqual([c for c in self._meta_state()["chamadas"] if c[0] == "editar_conjunto"], [])

        # 3B. Tentar novamente na entrada sem página vinculada -> falha fechado imediatamente!
        with self.assertRaises(AnuncioAcessoNegadoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                aprovacao_id=ap_aj["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )

    def test_ajuste_bloqueia_alcada_ou_credencial_rotacionada_ou_pausa_antes_de_escrever(self):
        info = self._criar_e_publicar_campanha()
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            orcamento_centavos=23000,
            clock=self.clock,
        )
        ap_aj = self._aprovar(info, "aplicar_ajuste", revisao_id=r2["revisao_id"], fp=r2["fingerprint_sha256"], orc=23000)

        # 1. Revoga alçada autorizar_verba imediatamente antes de editar_conjunto
        def revogar_alcada(_api, _tipo, _obj_id):
            self._escrever_alcada(administrar_conta=["aprov_all"], consultar_cobranca=["aprov_all"], autorizar_verba=["aprov_all"])
            return None

        self.hooks["estado:conjunto"] = revogar_alcada
        with self.assertRaises(AnuncioAcessoNegadoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                aprovacao_id=ap_aj["aprovacao_id"],
                chave_idempotencia="aj-alcada",
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.hooks.clear()
        self.assertEqual([c for c in self._meta_state()["chamadas"] if c[0] == "editar_conjunto"], [])

        # Restaura alçada; agora rotaciona credencial (gera outro token_cifrado) antes de editar_conjunto
        self._escrever_alcada(
            administrar_conta=["aprov_all"], consultar_cobranca=["aprov_all"], autorizar_verba=["aprov_p1", "aprov_all"]
        )

        def rotacionar_token(_api, _tipo, _obj_id):
            salvar_credencial_escrita_meta(
                self.cfg,
                self.sess_all,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                access_token="EAASYNTHROTATED_" + ("R" * 28),
                nome="Escrita Rotacionada",
                clock=self.clock,
            )
            return None

        self.hooks["estado:conjunto"] = rotacionar_token
        with self.assertRaises(AnuncioConflitoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                aprovacao_id=ap_aj["aprovacao_id"],
                chave_idempotencia="aj-rotacao",
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.hooks.clear()
        self.assertEqual([c for c in self._meta_state()["chamadas"] if c[0] == "editar_conjunto"], [])

        # Pausa invalida aprovação de ajuste anterior
        pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        with self.assertRaises(AnuncioConflitoErro):
            aplicar_ajuste_campanha(
                self.cfg,
                self.sess_p1,
                campanha_id=info["campanha_id"],
                revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"],
                aprovacao_id=ap_aj["aprovacao_id"],
                chave_idempotencia="aj-pos-pausa",
                api_factory=self.api_factory,
                clock=self.clock,
            )

    # --- 4. Revalidação imediatamente antes de habilitar o pai em ativação em curso ---

    def test_ativacao_revalida_alcada_pagina_e_mesmo_token_cifrado_antes_do_pai(self):
        cenarios = ("revogar_alcada", "desvincular_pagina", "desautorizar_credencial", "rotacionar_credencial_mesmo_texto", "desativar_usuario")
        for idx, cenario in enumerate(cenarios):
            with self.subTest(cenario=cenario):
                # Re-prepara ambiente limpo para cada subteste
                self.hooks.clear()
                self._escrever_alcada(
                    administrar_conta=["aprov_all"],
                    consultar_cobranca=["aprov_all"],
                    autorizar_verba=["aprov_p1", "aprov_all"],
                )
                with connect(self.cfg.db_path) as conn:
                    conn.execute("UPDATE usuarios SET ativo = 1 WHERE username = 'aprov_p1'")
                salvar_credencial_escrita_meta(
                    self.cfg,
                    self.sess_all,
                    marca_dona_slug="holding-central",
                    conta_id=self.act_central,
                    access_token=self.write_token,
                    nome="Escrita Central",
                    clock=self.clock,
                )
                anuncios_meta.testar_credencial_escrita_meta(
                    self.cfg, self.sess_all, marca_dona_slug="holding-central", conta_id=self.act_central,
                    api_factory=self.api_factory, clock=self.clock,
                )
                self.pag = vincular_pagina_produto(
                    self.cfg,
                    self.sess_all,
                    marca_dona_slug="holding-central",
                    conta_id=self.act_central,
                    marca_produto_slug="produto-alfa",
                    pagina_id="100200300400500",
                    api_factory=self.api_factory,
                    clock=self.clock,
                )

                info = self._criar_e_publicar_campanha(nome=f"Campanha {cenario} {idx}")
                ap = self._aprovar(info, "ativar")
                membros_n = {"n": 0}
                disparou = {"ok": False}

                def hook_antes_do_pai(_api, _camp_id):
                    membros_n["n"] += 1
                    # 2ª chamada de membros acontece em verif_final, logo antes do pai!
                    if membros_n["n"] == 2 and not disparou["ok"]:
                        disparou["ok"] = True
                        if cenario == "revogar_alcada":
                            self._escrever_alcada(
                                administrar_conta=["aprov_all"],
                                consultar_cobranca=["aprov_all"],
                                autorizar_verba=["aprov_all"],
                            )
                        elif cenario == "desvincular_pagina":
                            desvincular_pagina_produto(
                                self.cfg,
                                self.sess_all,
                                marca_dona_slug="holding-central",
                                vinculo_id=int(self.pag["id"]),
                                clock=self.clock,
                            )
                        elif cenario == "desautorizar_credencial":
                            desautorizar_credencial_escrita_meta(
                                self.cfg,
                                self.sess_all,
                                marca_dona_slug="holding-central",
                                conta_id=self.act_central,
                                confirmar_desautorizacao=True,
                                clock=self.clock,
                            )
                        elif cenario == "rotacionar_credencial_mesmo_texto":
                            # Mesmo recadastrando com o mesmo valor, AES-GCM produz outro token_cifrado!
                            salvar_credencial_escrita_meta(
                                self.cfg,
                                self.sess_all,
                                marca_dona_slug="holding-central",
                                conta_id=self.act_central,
                                access_token=self.write_token,
                                nome="Escrita Recadastrada",
                                clock=self.clock,
                            )
                        elif cenario == "desativar_usuario":
                            with connect(self.cfg.db_path) as conn:
                                conn.execute("UPDATE usuarios SET ativo = 0 WHERE username = 'aprov_p1'")
                    return None

                self.hooks["membros"] = hook_antes_do_pai
                with self.assertRaises((AnuncioAcessoNegadoErro, AnuncioConflitoErro)):
                    ativar_campanha(
                        self.cfg,
                        self.sess_p1,
                        campanha_id=info["campanha_id"],
                        revisao_id=info["revisao_id"],
                        fingerprint_sha256=info["fingerprint_sha256"],
                        aprovacao_id=ap["aprovacao_id"],
                        api_factory=self.api_factory,
                        clock=self.clock,
                    )

                self.assertTrue(disparou["ok"])
                st = self._meta_state()
                # Barreira contra gasto preservada: campanha pai JAMAIS foi habilitada!
                self.assertEqual(st["campanhas"][info["meta_campaign_id"]]["status"], "PAUSED")
                camp_db = self._ler_campanha_db(info["campanha_id"])
                self.assertNotEqual(camp_db["status"], "ativa")

    # --- 5. Recibo efetivo, readback explícito, resultados incertos e não autorização implícita ---

    def test_ativacao_exige_recibo_efetivo_e_readback_explicito_active(self):
        casos_recibo = (
            ("recibo_vazio", {}),
            ("recibo_false", {"id": "CID", "status": "ACTIVE", "success": False}),
            ("recibo_status_errado", {"id": "CID", "status": "PAUSED", "success": True}),
            ("recibo_id_errado", {"id": "999999", "status": "ACTIVE", "success": True}),
        )
        for nome_caso, payload in casos_recibo:
            with self.subTest(caso=nome_caso):
                self.hooks.clear()
                info = self._criar_e_publicar_campanha(nome=f"Camp {nome_caso}")
                ap = self._aprovar(info, "ativar")

                def fake_recibo(_api, _tipo, obj_id, _status):
                    p = dict(payload)
                    if p.get("id") == "CID":
                        p["id"] = obj_id
                    return p

                self.hooks["definir_status:campanha:ACTIVE"] = fake_recibo
                with self.assertRaises(AnuncioIncertoErro):
                    ativar_campanha(
                        self.cfg,
                        self.sess_p1,
                        campanha_id=info["campanha_id"],
                        revisao_id=info["revisao_id"],
                        fingerprint_sha256=info["fingerprint_sha256"],
                        aprovacao_id=ap["aprovacao_id"],
                        api_factory=self.api_factory,
                        clock=self.clock,
                    )
                camp_db = self._ler_campanha_db(info["campanha_id"])
                self.assertEqual(camp_db["status"], "pendente_conciliacao")
                with connect(self.cfg.db_path) as conn:
                    op_row = conn.execute(
                        "SELECT * FROM anuncios_operacoes WHERE campanha_id = ? ORDER BY id DESC LIMIT 1",
                        (info["campanha_id"],),
                    ).fetchone()
                    self.assertEqual(op_row["status"], "incerta")
                    ap_row = conn.execute("SELECT * FROM anuncios_aprovacoes WHERE id = ?", (ap["aprovacao_id"],)).fetchone()
                    self.assertIsNotNone(ap_row["invalidada_em"])

        # Agora recibo OK, mas readback do pai retorna PAUSED ou effective_status incompatível!
        for nome_rb, estado_rb in (
            ("readback_paused", {"status": "PAUSED", "effective_status": "PAUSED"}),
            ("readback_eff_pending", {"status": "ACTIVE", "effective_status": "PENDING_REVIEW"}),
            ("readback_eff_paused", {"status": "ACTIVE", "effective_status": "PAUSED"}),
            ("readback_conta_errada", {"status": "ACTIVE", "effective_status": "ACTIVE", "account_id": "act_0000011111"}),
        ):
            with self.subTest(caso=nome_rb):
                self.hooks.clear()
                info = self._criar_e_publicar_campanha(nome=f"Camp {nome_rb}")
                ap = self._aprovar(info, "ativar")
                estado_n = {"n": 0}

                def hook_readback(_api, _tipo, obj_id):
                    estado_n["n"] += 1
                    # 1ª=verif_pre, 2ª=verif_final, da 3ª em diante=readback pós-ativação do pai, que não se corrige na releitura
                    if estado_n["n"] >= 3:
                        return {"id": obj_id, "account_id": self.act_central, **estado_rb}
                    return None

                self.hooks["estado:campanha"] = hook_readback
                with self.assertRaises(AnuncioIncertoErro):
                    ativar_campanha(
                        self.cfg,
                        self.sess_p1,
                        campanha_id=info["campanha_id"],
                        revisao_id=info["revisao_id"],
                        fingerprint_sha256=info["fingerprint_sha256"],
                        aprovacao_id=ap["aprovacao_id"],
                        api_factory=self.api_factory,
                        clock=self.clock,
                    )
                camp_db = self._ler_campanha_db(info["campanha_id"])
                self.assertEqual(camp_db["status"], "pendente_conciliacao")

    def test_pausa_exige_recibo_efetivo_e_readback_explicito_paused(self):
        info = self._criar_e_publicar_campanha()
        ap = self._aprovar(info, "ativar")
        ativar_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"],
            aprovacao_id=ap["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )

        # Recibo falso em pausar -> NÃO marca pausada!
        self.hooks["definir_status:campanha:PAUSED"] = lambda _api, _t, oid, _s: {"id": oid, "status": "PAUSED", "success": False}
        with self.assertRaises(AnuncioIncertoErro):
            pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        self.hooks.clear()
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "pendente_conciliacao")

        # Recibo OK, mas readback contraditório (status PAUSED, effective_status ACTIVE) -> NÃO marca pausada!
        self.hooks["estado:campanha"] = lambda _api, _t, oid: {
            "id": oid,
            "account_id": self.act_central,
            "status": "PAUSED",
            "effective_status": "ACTIVE",
        }
        with self.assertRaises(AnuncioIncertoErro):
            pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        self.hooks.clear()
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "pendente_conciliacao")
        self.assertIsNone(self._ler_campanha_db(info["campanha_id"])["ultima_pausa_confirmada_em"])

        # Readback limpo -> confirma pausada!
        res_ok = pausar_campanha(self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        self.assertTrue(res_ok["pausa_confirmada"])
        self.assertEqual(res_ok["status"], "pausada")
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "pausada")

    def test_inspecionar_nao_marca_ativa_sem_ativacao_confirmada_nem_autoriza_orcamento(self):
        info = self._criar_e_publicar_campanha(orcamento=10000)

        # 1. Alguém ativa manualmente na Meta (fora do Social) enquanto local está pausada:
        #    quem aprova chama inspecionar_campanha -> JAMAIS pode promover local para 'ativa'!
        st = self._meta_state()
        st["campanhas"][info["meta_campaign_id"]]["status"] = "ACTIVE"
        st["campanhas"][info["meta_campaign_id"]]["effective_status"] = "ACTIVE"
        self.state_file.write_text(json.dumps(st), encoding="utf-8")

        ins = inspecionar_campanha(
            self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock
        )
        self.assertEqual(ins["status_local"], "pendente_conciliacao")
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "pendente_conciliacao")

        # 2. Volta PAUSED na Meta -> concilia de volta para pausada
        st = self._meta_state()
        st["campanhas"][info["meta_campaign_id"]]["status"] = "PAUSED"
        st["campanhas"][info["meta_campaign_id"]]["effective_status"] = "PAUSED"
        self.state_file.write_text(json.dumps(st), encoding="utf-8")
        ins2 = inspecionar_campanha(
            self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock
        )
        self.assertEqual(ins2["status_local"], "pausada")

        # 3. Cria r2 (orçamento 30000, NÃO aplicado ainda) -> inspecionar compara contra r1 publicada e NÃO promove r2!
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            self.sess_ed,
            campanha_id=info["campanha_id"],
            orcamento_centavos=30000,
            clock=self.clock,
        )
        ins3 = inspecionar_campanha(
            self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock
        )
        self.assertTrue(ins3["ok"])
        self.assertEqual(ins3["status_local"], "pausada")
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["revisao_publicada_id"], info["revisao_id"])
        self.assertEqual(camp_db["revisao_atual_id"], r2["revisao_id"])

    # --- 6. Filas de operações concorrentes ---

    def test_fila_dupla_ativacao_concorrente_serializa_uma_unica_execucao(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Dupla Ativacao")
        ap = self._aprovar(info, "ativar")
        barreira = threading.Barrier(2)
        resultados: list = []
        erros: list = []
        lock_r = threading.Lock()

        def worker(idx: int):
            barreira.wait()
            try:
                f = lambda t, c, transport=None: FileBackedMetaAdsAPI(
                    t, c, transport=transport, state_file=self.state_file
                )
                r = ativar_campanha(
                    self.cfg,
                    self.sess_p1,
                    campanha_id=info["campanha_id"],
                    revisao_id=info["revisao_id"],
                    fingerprint_sha256=info["fingerprint_sha256"],
                    aprovacao_id=ap["aprovacao_id"],
                    chave_idempotencia=f"dup-{idx}",
                    api_factory=f,
                    clock=self.clock,
                )
                with lock_r:
                    resultados.append(r)
            except Exception as exc:
                with lock_r:
                    erros.append(exc)

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertEqual(len(resultados), 1)
        self.assertEqual(len(erros), 1)
        self.assertIsInstance(erros[0], AnuncioConflitoErro)
        self.assertEqual(self._meta_state()["historico_pai"], ["ACTIVE"])
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "ativa")

    def test_fila_dupla_pausa_concorrente_ambas_confirmam_e_liberam_trava(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Dupla Pausa")
        ap = self._aprovar(info, "ativar")
        ativar_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"],
            aprovacao_id=ap["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )

        barreira = threading.Barrier(2)
        resultados: list = []
        erros: list = []
        lock_r = threading.Lock()

        def worker():
            barreira.wait()
            try:
                f = lambda t, c, transport=None: FileBackedMetaAdsAPI(
                    t, c, transport=transport, state_file=self.state_file
                )
                r = pausar_campanha(
                    self.cfg,
                    self.sess_p1,
                    campanha_id=info["campanha_id"],
                    api_factory=f,
                    clock=self.clock,
                )
                with lock_r:
                    resultados.append(r)
            except Exception as exc:
                with lock_r:
                    erros.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertEqual(erros, [])
        self.assertEqual(len(resultados), 2)
        self.assertTrue(all(r["pausa_confirmada"] for r in resultados))
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pausada")
        self.assertIsNone(camp_db["operacao_ativa_id"])

    def test_revogacao_local_concorrente_durante_pai_impede_gravar_ativa(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Revogacao Em Voo")
        ap = self._aprovar(info, "ativar")
        pai_em_voo = threading.Event()
        liberar_pai = threading.Event()
        res_ativ: dict = {}
        res_rev: dict = {}

        def hook_pai(_api, _tipo, _oid, _st):
            pai_em_voo.set()
            self.assertTrue(liberar_pai.wait(timeout=5.0))
            return None

        self.hooks["definir_status:campanha:ACTIVE"] = hook_pai

        def run_ativar():
            try:
                res_ativ["res"] = ativar_campanha(
                    self.cfg,
                    self.sess_p1,
                    campanha_id=info["campanha_id"],
                    revisao_id=info["revisao_id"],
                    fingerprint_sha256=info["fingerprint_sha256"],
                    aprovacao_id=ap["aprovacao_id"],
                    api_factory=self.api_factory,
                    clock=self.clock,
                )
            except Exception as exc:
                res_ativ["exc"] = exc

        def run_revogar():
            try:
                res_rev["res"] = desautorizar_credencial_escrita_meta(
                    self.cfg,
                    self.sess_all,
                    marca_dona_slug="holding-central",
                    conta_id=self.act_central,
                    confirmar_desautorizacao=True,
                    clock=self.clock,
                )
            except Exception as exc:
                res_rev["exc"] = exc

        t_at = threading.Thread(target=run_ativar)
        t_at.start()
        self.assertTrue(pai_em_voo.wait(timeout=5.0))

        t_rev = threading.Thread(target=run_revogar)
        t_rev.start()
        # A revogação grava no DB e aguarda a trava exclusiva da decisão final sair
        prazo = time.monotonic() + 5.0
        while time.monotonic() < prazo:
            with connect(self.cfg.db_path) as conn:
                ativo = conn.execute(
                    "SELECT ativo FROM meta_ads_credenciais_escrita WHERE conta_id = ?",
                    (self.act_central,),
                ).fetchone()["ativo"]
            if ativo == 0:
                break
            time.sleep(0.01)
        self.assertEqual(ativo, 0)
        time.sleep(0.05)
        self.assertTrue(t_rev.is_alive(), "Revogação deve aguardar a decisão final em voo liberar a trava.")

        liberar_pai.set()
        t_at.join(timeout=10.0)
        t_rev.join(timeout=10.0)

        self.assertNotIn("exc", res_rev)
        self.assertIsInstance(res_ativ.get("exc"), AnuncioIncertoErro)
        camp_db = self._ler_campanha_db(info["campanha_id"])
        self.assertEqual(camp_db["status"], "pendente_conciliacao")
        self.assertIsNone(camp_db["operacao_ativa_id"])

    def test_inspecao_concorrente_com_pausa_nao_sobrescreve_status_nem_aprovar_em_operacao(self):
        info = self._criar_e_publicar_campanha(nome="Campanha Inspecao Concorrente")
        ap = self._aprovar(info, "ativar")
        ativar_campanha(
            self.cfg,
            self.sess_p1,
            campanha_id=info["campanha_id"],
            revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"],
            aprovacao_id=ap["aprovacao_id"],
            api_factory=self.api_factory,
            clock=self.clock,
        )

        # Durante inspecionar_campanha (que leu ACTIVE), ocorre uma pausa confirmada:
        # a inspeção com snapshot antigo JAMAIS pode devolver o status local para 'ativa'!
        pausou = {"done": False}

        def pausar_no_meio_da_inspecao(_api, _camp_id):
            if not pausou["done"]:
                pausou["done"] = True
                f_limpa = lambda t, c, transport=None: FileBackedMetaAdsAPI(
                    t, c, transport=transport, state_file=self.state_file
                )
                pausar_campanha(
                    self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=f_limpa, clock=self.clock
                )
            return None

        self.hooks["membros"] = pausar_no_meio_da_inspecao
        ins = inspecionar_campanha(
            self.cfg, self.sess_p1, campanha_id=info["campanha_id"], api_factory=self.api_factory, clock=self.clock
        )
        self.hooks.clear()
        self.assertTrue(pausou["done"])
        self.assertEqual(ins["status_local"], "pausada")
        self.assertEqual(self._ler_campanha_db(info["campanha_id"])["status"], "pausada")

        # Enquanto há operacao_ativa_id, aprovar_operacao_campanha deve falhar fechado (409)
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET operacao_ativa_id = 777 WHERE id = ?", (info["campanha_id"],))
        with self.assertRaises(AnuncioConflitoErro):
            self._aprovar(info, "retomar")


if __name__ == "__main__":
    unittest.main()
