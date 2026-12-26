"""Testes sintéticos completos do módulo de domínio e UI de operação de campanhas Meta Ads.

Cobertura:
- Gateway dedicado de escrita (`ads_management`) cifrado AES-256-GCM com AAD alvo;
  conector de leitura `ads_read` permanece intocado; teste inócuo (`verificar_conta` +
  `validar_campanha` validate_only) sem objetos reais nem gasto; desautorização não
  destrutiva com aviso proporcional; zero vazamento de token em UI/JSON/logs/erros.
- Vínculo exclusivo de Página Meta autorizada a UM produto por aprovador com escopo
  na marca dona e no destino; seleção segura impedindo página/conta de produto irmão.
- Fronteira estrita de upload (magic bytes reais PNG/JPG/WEBP/MP4, rejeição de HTML/SVG,
  travessia de caminho, tamanho, URL externa bloqueada, geração/upload de capa de vídeo,
  entrega autenticada isolada com nosniff).
- Validação fail-closed de objetivos comprovados (`trafego`, `vendas`, `leads`, `instalacoes`),
  categoria especial fixa `nenhuma`, rascunho local funcionando mesmo sem conta conectada.
- Revisões imutáveis com fingerprint SHA-256, aprovação explícita vinculada à ação,
  revisão, conta, produto, teto total vitalício, período e peças.
- Publicação PAUSADA com checkpoints individuais, atribuição automática por ID no
  `trafego_campanha_atribuicoes` comprovada em repercussão real do sync `meta_ads` 24h
  (Tráfego + Portfólio sem mapeamento manual e sem duplicação), além de campanhas externas
  nativas mantidas somente leitura.
- Timeout ambíguo (`ErroMetaAds(incerto=True)`), concorrência/duplo clique e idempotência.
- Ativação segura (filhos antes do pai, pai ACTIVE por último após confirmar orçamento
  LIFETIME exato, datas não vencidas, IDs, conta e ausência de filhos extras; falha parcial
  mantém barreira contra gasto e pausa disponível).
- Pausa -> ajuste de verba/público/prazo em nova revisão -> aprovação do teto total ->
  `editar_conjunto` enquanto pausado -> retomada; edição bloqueada enquanto ativa.
- Design Web v3 (CSP `script-src 'none'`, zero `<script>`, zero `on*=`, zero `style=`,
  zero `(s)`, exatamente 1 `.btn-primary`), RBAC e CSRF em todas as mutações.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from lxml import html as lxml_html
from PIL import Image

from app.anuncios_meta import (
    AnuncioAcessoNegadoErro,
    AnuncioConflitoErro,
    AnuncioIncertoErro,
    AnuncioMetaErro,
    aprovar_operacao_campanha,
    ativar_campanha,
    criar_rascunho_campanha,
    desautorizar_credencial_escrita_meta,
    editar_campanha_criar_revisao,
    inspecionar_campanha,
    obter_configuracao_escrita_publica,
    pausar_campanha,
    publicar_campanha_pausada,
    registrar_midia_anuncio,
    salvar_credencial_escrita_meta,
    testar_credencial_escrita_meta as executar_teste_credencial_escrita,
    vincular_pagina_produto,
)
from app.auth import autenticar_usuario, criar_usuario
from app.conectores import HttpRespConector, registrar_conector, sincronizar_conector
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from tests.apoio import gravar_publicos, investimento_por_marca, item_interesse
from app.marcas import criar_marca
from app.web import create_app

from app import meta_ads_api

meta_ads_api._dormir = lambda _s: None  # releitura da Meta sem espera real nos testes


class FakeErroMetaAds(RuntimeError):
    """Exceção compatível com o contrato `app.meta_ads_api.ErroMetaAds`."""

    def __init__(self, mensagem: str, *, incerto: bool = False):
        super().__init__(mensagem)
        self.incerto = bool(incerto)


class FakeMetaAdsAPI:
    """Stub sintético fiel ao contrato compartilhado `app/meta_ads_api.MetaAdsAPI`."""

    def __init__(self, token: str, conta_id: str, transport=None, *, estado_compartilhado: dict):
        self.token = token
        self.conta_id = conta_id
        self.transport = transport
        self.st = estado_compartilhado

    def _log(self, metodo: str, *args):
        self.st["chamadas"].append((metodo, self.conta_id, args))

    def _checar_falha(self, metodo: str):
        falha = self.st["falhas"].get(metodo)
        if falha is not None:
            if callable(falha):
                exc = falha(self)
                if exc is not None:
                    raise exc
            else:
                self.st["falhas"].pop(metodo, None)
                raise falha

    def paginas_anunciaveis(self, *, instagram=False):
        return [{"nome":"Produto Alfa Oficial","pagina_id":"100200300400500","instagram_id":"178414000111222" if instagram else "", "instagram_handle":"produtoalfa"},
                {"nome":"Produto Beta Oficial","pagina_id":"999888777666555","instagram_id":"", "instagram_handle":""}]

    def cobranca(self):
        assert self.token.startswith("META_READ_SYNTH_TOKEN_"), "Cobrança jamais deve usar credencial de escrita"
        self._log("consulta_cobranca")
        return {"balance":12550,"amount_spent":34590,"spend_cap":None}

    def verificar_conta(self) -> dict:
        self._log("verificar_conta")
        self._checar_falha("verificar_conta")
        return dict(
            self.st.get(
                "conta_info",
                {
                    "id": self.conta_id,
                    "account_status": 1,
                    "currency": "BRL",
                    "timezone_name": "America/Sao_Paulo",
                },
            )
        )

    def validar_campanha(self, spec: dict) -> dict:
        self._log("validar_campanha", spec["objetivo"], spec["orcamento_centavos"])
        self._checar_falha("validar_campanha")
        return {"valido": True, "modo": "validate_only"}

    def criar_campanha(self, spec: dict) -> str:
        self._log("criar_campanha", spec["nome"])
        self._checar_falha("criar_campanha")
        from app.meta_ads_api import OBJETIVOS_SUPORTADOS
        cfg_obj = OBJETIVOS_SUPORTADOS[str(spec["objetivo"]).strip().lower()]
        self.st["seq"] += 1
        cid = f"120299000{self.st['seq']}"
        self.st["campanhas"][cid] = {
            "id": cid,
            "account_id": self.conta_id,
            "name": spec["nome"],
            "objective": cfg_obj["objective"],
            "special_ad_categories": [],
            "daily_budget": None,
            "lifetime_budget": None,
            "is_adset_budget_sharing_enabled": False,
            "status": "PAUSED",
            "effective_status": "PAUSED",
        }
        return cid

    def criar_conjunto(self, spec: dict, campanha_id: str) -> str:
        self._log("criar_conjunto", campanha_id, spec["orcamento_centavos"])
        self._checar_falha("criar_conjunto")
        from app.meta_ads_api import OBJETIVOS_SUPORTADOS, _validar_loja_url
        cfg_obj = OBJETIVOS_SUPORTADOS[str(spec["objetivo"]).strip().lower()]
        targeting = {
            "geo_locations": {"countries": list(spec["paises"])},
            "age_min": spec["idade_min"],
            "age_max": spec["idade_max"],
            "targeting_automation": {"advantage_audience": 0},
            **({} if spec.get("instagram_id") else {"publisher_platforms":["facebook"]}),
        }
        promoted_object = None
        if cfg_obj["exige_pixel"]:
            promoted_object = {
                "pixel_id": spec["pixel_id"],
                "custom_event_type": spec["evento"],
            }
        elif cfg_obj["exige_app"]:
            _, user_os = _validar_loja_url(spec["loja_url"])
            targeting["device_platforms"] = ["mobile"]
            targeting["user_os"] = [user_os]
            promoted_object = {
                "application_id": spec["app_id"],
                "object_store_url": spec["loja_url"],
            }
        self.st["seq"] += 1
        asid = f"120288000{self.st['seq']}"
        self.st["conjuntos"][asid] = {
            "id": asid,
            "account_id": self.conta_id,
            "campaign_id": campanha_id,
            "status": "PAUSED",
            "effective_status": "PAUSED",
            "lifetime_budget": str(spec["orcamento_centavos"]),
            "daily_budget": None,
            "start_time": spec["inicio"],
            "end_time": spec["fim"],
            "optimization_goal": cfg_obj["optimization_goal"],
            "billing_event": cfg_obj["billing_event"],
            "destination_type": cfg_obj["destination_type"],
            "promoted_object": promoted_object,
            "targeting": targeting,
        }
        return asid

    def enviar_midia(self, path: str, tipo: str) -> str:
        self._log("enviar_midia", Path(path).name, tipo)
        self._checar_falha("enviar_midia")
        assert Path(path).is_file(), f"Arquivo ausente: {path}"
        self.st["seq"] += 1
        return f"{'img_hash' if tipo == 'imagem' else 'vid_id'}_{self.st['seq']}"

    def criar_criativo(self, spec: dict, variante: dict, midia_id: str, capa_hash: str | None = None) -> str:
        self._log("criar_criativo", variante["nome"], midia_id, capa_hash)
        self._checar_falha("criar_criativo")
        self.st["seq"] += 1
        crid = f"120277000{self.st['seq']}"
        self.st["criativos"][crid] = {
            "id": crid,
            "variante": variante,
            "midia_id": midia_id,
            "capa_hash": capa_hash,
        }
        return crid

    def criar_anuncio(self, spec: dict, variante: dict, conjunto_id: str, criativo_id: str) -> str:
        self._log("criar_anuncio", variante["nome"], conjunto_id, criativo_id)
        self._checar_falha("criar_anuncio")
        conj = self.st["conjuntos"][conjunto_id]
        self.st["seq"] += 1
        adid = f"120266000{self.st['seq']}"
        self.st["anuncios"][adid] = {
            "id": adid,
            "account_id": self.conta_id,
            "campaign_id": conj["campaign_id"],
            "adset_id": conjunto_id,
            "creative": {"id": criativo_id},
            "name": variante["nome"],
            "status": "PAUSED",
            "effective_status": "PAUSED",
        }
        return adid

    def definir_status(self, tipo: str, obj_id: str, status: str) -> dict:
        self._log("definir_status", tipo, obj_id, status)
        self._checar_falha(f"definir_status:{tipo}:{status}")
        self._checar_falha("definir_status")
        tabela = {"campanha": "campanhas", "conjunto": "conjuntos", "anuncio": "anuncios"}[tipo]
        obj = self.st[tabela][obj_id]
        obj["status"] = status
        obj["effective_status"] = status
        return {"id": obj_id, "status": status, "success": True, "account_id": self.conta_id, "tipo": tipo}

    def editar_conjunto(self, conjunto_id: str, spec: dict, *, campaign_id: str | None = None) -> dict:
        self._log("editar_conjunto", conjunto_id, spec["orcamento_centavos"], spec["fim"], campaign_id)
        self._checar_falha("editar_conjunto")
        conj = self.st["conjuntos"][conjunto_id]
        if campaign_id is not None and str(conj["campaign_id"]) != str(campaign_id):
            raise FakeErroMetaAds("Conjunto remoto não pertence à campanha-pai esperada.")
        camp = self.st["campanhas"][conj["campaign_id"]]
        if camp["status"] != "PAUSED":
            raise FakeErroMetaAds("Campanha pai deve estar PAUSED ao editar conjunto.")
        conj["lifetime_budget"] = str(spec["orcamento_centavos"])
        conj["start_time"] = spec["inicio"]
        conj["end_time"] = spec["fim"]
        novo_tgt = {
            "geo_locations": {"countries": list(spec["paises"])},
            "age_min": spec["idade_min"],
            "age_max": spec["idade_max"],
            "targeting_automation": {"advantage_audience": 0},
            **({} if spec.get("instagram_id") else {"publisher_platforms":["facebook"]}),
        }
        tgt_ant = conj.get("targeting") or {}
        if tgt_ant.get("device_platforms"):
            novo_tgt["device_platforms"] = list(tgt_ant["device_platforms"])
        if tgt_ant.get("user_os"):
            novo_tgt["user_os"] = list(tgt_ant["user_os"])
        conj["targeting"] = novo_tgt
        return {"ok": True, "success": True, "id": conjunto_id}

    def estado(self, tipo: str, obj_id: str) -> dict:
        self._log("estado", tipo, obj_id)
        self._checar_falha(f"estado:{tipo}")
        tabela = {"campanha": "campanhas", "conjunto": "conjuntos", "anuncio": "anuncios"}[tipo]
        return dict(self.st[tabela][obj_id])

    def membros(self, campanha_id: str) -> dict:
        self._log("membros", campanha_id)
        self._checar_falha("membros")
        conjs = [cid for cid, d in self.st["conjuntos"].items() if d["campaign_id"] == campanha_id]
        ads = [aid for aid, d in self.st["anuncios"].items() if d["campaign_id"] == campanha_id]
        extras = self.st["extras_membros"].get(campanha_id) or {}
        return {
            "conjuntos": [*conjs, *extras.get("conjuntos", [])],
            "anuncios": [*ads, *extras.get("anuncios", [])],
        }

    def insights(self, campanha_id: str, inicio: str, fim: str) -> list[dict]:
        self._log("insights", campanha_id, inicio, fim)
        self._checar_falha("insights")
        return list(self.st["insights_por_campanha"].get(campanha_id, []))


def _png_bytes(cor: str = "#3730A3", size: tuple[int, int] = (320, 320)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, cor).save(buf, format="PNG")
    return buf.getvalue()


def _mp4_bytes(tmpdir: Path) -> bytes:
    """Gera um MP4 real minúsculo (~2 KB) via ffmpeg local para testar magic bytes e capa automática."""
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin, "ffmpeg necessário para fixture de vídeo sintético"
    out = tmpdir / "sintetico.mp4"
    if not out.is_file():
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x3730A3:s=160x160:d=0.4",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(out),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        assert proc.returncode == 0
    return out.read_bytes()


class TestAnunciosMetaOperacao(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = load_config(
            {
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
                "SOCIAL_CONFIG_DIR": str(self.base / "config"),
                "SOCIAL_STATE_DIR": str(self.base / "state"),
                "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        from app.ads_alcada import ARQUIVO
        acl = self.cfg.config_dir / ARQUIVO
        acl.write_text(json.dumps({"versao":1, "contas":["act_8877665544"],"administrar_conta":["aprov_all","aprov_parcial"],
                                   "consultar_cobranca":["aprov_all"],
                                   "autorizar_verba":["aprov_p1","aprov_all"]}))
        acl.chmod(0o600)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        # Relógio determinístico: 2026-12-10T12:00:00Z
        self.now_ts = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.clock = lambda: self.now_ts

        # Marcas sintéticas: dona central + 2 produtos irmãos
        self.marca_dona = criar_marca(self.cfg.db_path, slug="holding-central", nome="Holding Central")
        self.marca_p1 = criar_marca(self.cfg.db_path, slug="produto-alfa", nome="Produto Alfa")
        self.marca_p2 = criar_marca(self.cfg.db_path, slug="produto-beta", nome="Produto Beta")

        # Usuários com diferentes papéis e escopos
        criar_usuario(
            self.cfg.db_path,
            username="aprov_all",
            senha="SenhaAprovAll!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "produto-alfa", "produto-beta"],
            nome="Aprovador Total",
        )
        criar_usuario(
            self.cfg.db_path,
            username="aprov_parcial",
            senha="SenhaAprovPar!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "produto-alfa"],
            nome="Aprovador Parcial",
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
        criar_usuario(
            self.cfg.db_path,
            username="leitor_p1",
            senha="SenhaLeitorP1!2026",
            papel="leitura",
            marcas_slugs=["produto-alfa"],
            nome="Leitor Alfa",
        )

        self.act_central = "act_8877665544"
        self.read_token = "META_READ_SYNTH_TOKEN_" + ("r" * 18)
        self.write_token = "EAASYNTHWRITE_" + ("W" * 30)

        # Estado compartilhado do FakeMetaAdsAPI
        self.meta_state: dict = {
            "seq": 0,
            "chamadas": [],
            "falhas": {},
            "campanhas": {},
            "conjuntos": {},
            "criativos": {},
            "anuncios": {},
            "extras_membros": {},
            "insights_por_campanha": {},
        }

        def api_factory(token: str, conta_id: str, transport=None):
            return FakeMetaAdsAPI(token, conta_id, transport=transport, estado_compartilhado=self.meta_state)

        self.api_factory = api_factory

        # Transporte fake para o conector ads_read (sync 24h)
        self.read_rows: list[dict] = []

        def fake_conector_transport(method, url, headers, body, timeout):
            assert headers.get("Authorization") == f"Bearer {self.read_token}"
            return HttpRespConector(200, json.dumps({"data": self.read_rows}).encode("utf-8"), {})

        self.conector_transport = fake_conector_transport
        self.app = create_app(
            self.cfg,
            clock=self.clock,
            conector_transport=self.conector_transport,
            meta_ads_api_factory=self.api_factory,
        )
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {**self.hdrs, "Origin": self.cfg.public_url}

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, usuario: str, senha: str):
        client = self.app.test_client()
        r = client.post(
            "/entrar",
            data={"usuario": usuario, "senha": senha, "proximo": "/"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r.status_code, 303)
        html = client.get("/", headers=self.hdrs).get_data(as_text=True)
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        self.assertIsNotNone(m)
        return client, m.group(1)

    def _sessao(self, usuario: str, senha: str):
        _, sess = autenticar_usuario(self.cfg, username=usuario, senha=senha, ip="127.0.0.1", clock=self.clock)
        return sess

    def _registrar_leitura_dona(self) -> int:
        res = registrar_conector(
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
        return int(res["id"])

    def _preparar_gateway_e_pagina_p1(self) -> tuple[int, dict]:
        conn_id = self._registrar_leitura_dona()
        sess = self._sessao("aprov_all", "SenhaAprovAll!2026")
        salvar_credencial_escrita_meta(
            self.cfg,
            sess,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            access_token=self.write_token,
            nome="Escrita Central Meta",
            clock=self.clock,
        )
        pag = vincular_pagina_produto(
            self.cfg,
            sess,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            marca_produto_slug="produto-alfa",
            pagina_id="100200300400500",
            pagina_nome="Produto Alfa Oficial",
            instagram_id="178414000111222",
            instagram_handle="@produtoalfa",
            clock=self.clock,
                  api_factory=self.api_factory,
        )
        executar_teste_credencial_escrita(self.cfg,sess,marca_dona_slug="holding-central",conta_id=self.act_central,api_factory=self.api_factory,clock=self.clock)
        return conn_id, pag

    def test_teste_de_credencial_antiga_nao_sobrescreve_rotacao_nem_em_falha(self):
        self._preparar_gateway_e_pagina_p1()
        ses = self._sessao("aprov_all","SenhaAprovAll!2026")
        params = dict(marca_dona_slug="holding-central", conta_id=self.act_central,clock=self.clock)
        executar_teste_credencial_escrita(self.cfg,ses,api_factory=self.api_factory,**params)
        for falhar in (False, True):
            cfg, novo = self.cfg, self.write_token + ("fixtureB" if falhar else "fixtureA")
            real_factory = self.api_factory
            def f(token,conta_id,transport=None):
                impl = real_factory(token,conta_id,transport)
                def simulado(spec):
                    salvar_credencial_escrita_meta(cfg,ses,access_token=novo,**params)
                    if falhar:
                        raise RuntimeError("erro anterior à rotação")
                    return {"valido":True,"modo":"validate_only"}
                impl.validar_campanha = simulado
                return impl
            with self.subTest(falha=falhar), self.assertRaises(AnuncioConflitoErro):
                executar_teste_credencial_escrita(cfg,ses,api_factory=f,**params)
            with connect(cfg.db_path) as c:
                linha = c.execute("SELECT ultimo_teste_ok,ultimo_teste_em,ultimo_teste_detalhe,moeda_conta FROM meta_ads_credenciais_escrita").fetchone()
                self.assertEqual(tuple(linha),(None,None,"",""))
        self.assertEqual(self.meta_state["campanhas"], {})

    def test_cobranca_na_conta_central_com_alcada_separada_e_sem_transacao(self):
        self._registrar_leitura_dona()  # Consulta independe da credencial que autoriza operação.
        owner,_ = self._login("aprov_all","SenhaAprovAll!2026")
        caminho = "/anuncios/cobranca?marca=holding-central"
        r = owner.get(caminho,headers=self.hdrs)
        self.assertEqual(r.status_code,200)
        self.assertIn("125,50",r.get_data(as_text=True))
        self.assertIn("Não informado pela Meta",r.get_data(as_text=True))
        self.assertIn("no-store",r.headers["Cache-Control"])
        for nome,senha in [("aprov_parcial","SenhaAprovPar!2026"),("aprov_p1","SenhaAprovP1!2026")]:
            operador,_ = self._login(nome,senha)
            neg = operador.get(caminho,headers=self.hdrs)
            self.assertEqual(neg.status_code,403)
            self.assertNotIn("125,50",neg.get_data(as_text=True))
        self.assertNotEqual(owner.get("/anuncios/cobranca?marca=produto-beta",headers=self.hdrs).status_code,200)
        self.assertEqual([c[0] for c in self.meta_state["chamadas"] if c[0]=="consulta_cobranca"],["consulta_cobranca"])
        self.assertNotIn("125,50",owner.get("/api/anuncios/config?marca=holding-central",headers=self.hdrs).get_data(as_text=True))

    def test_vinculo_preserva_ig_existente_em_limite_e_nao_grava_prova_de_credencial_antiga(self):
        from unittest.mock import patch
        self._preparar_gateway_e_pagina_p1()
        sess=self._sessao("aprov_all","SenhaAprovAll!2026")
        args=dict(marca_dona_slug="holding-central",conta_id=self.act_central,api_factory=self.api_factory,clock=self.clock)
        item={"nome":"Alfa","pagina_id":"100200300400500","instagram_id":"","instagram_handle":"","instagram_pendente":True}
        with patch("app.ads_painel_conta.confirmar_pagina_conta",return_value=item):
            with self.assertRaises(AnuncioConflitoErro):
                vincular_pagina_produto(self.cfg,sess,marca_produto_slug="produto-alfa",pagina_id=item["pagina_id"],**args)
        def girar(*a,**kw):
            salvar_credencial_escrita_meta(self.cfg,sess,marca_dona_slug="holding-central",conta_id=self.act_central,
                                          access_token=self.write_token,nome="Troca sintética",clock=self.clock)
            return dict(item,pagina_id="999888777666555")
        with patch("app.ads_painel_conta.confirmar_pagina_conta",side_effect=girar):
            with self.assertRaises(AnuncioConflitoErro):
                vincular_pagina_produto(self.cfg,sess,marca_produto_slug="produto-beta",pagina_id="999888777666555",**args)
        with connect(self.cfg.db_path) as conn:
            rows=conn.execute("SELECT pagina_id,instagram_id FROM meta_ads_paginas_produto WHERE ativa=1").fetchall()
        self.assertEqual([tuple(x) for x in rows],[("100200300400500","178414000111222")])

    def test_sem_alcada_editorial_nao_ativa_nem_troca_credencial_ou_inventa_pagina(self):
        self._preparar_gateway_e_pagina_p1()
        from app.ads_alcada import ARQUIVO
        with self.assertRaises(AnuncioAcessoNegadoErro):
            vincular_pagina_produto(self.cfg,self._sessao("aprov_all","SenhaAprovAll!2026"), marca_dona_slug="holding-central", conta_id=self.act_central,
                marca_produto_slug="produto-beta",pagina_id="7999999999", api_factory=self.api_factory)
        (self.cfg.config_dir/ARQUIVO).unlink()
        cli,csrf = self._login("aprov_all","SenhaAprovAll!2026")
        for rota in ("/anuncios/credencial", "/anuncios/paginas/vincular", "/anuncios/9/ativar"):
            self.assertEqual(cli.post(rota, data={"csrf_token":csrf,"marca":"holding-central","revisao_id":"1","fingerprint_sha256":"a"*64},headers=self.post_hdrs).status_code,403)
        self.assertEqual(cli.get("/anuncios/cobranca?marca=holding-central",headers=self.hdrs).status_code,403)

    def _assert_design_v3(self, resp, *, rota: str) -> str:
        self.assertEqual(resp.status_code, 200, rota)
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'none'", csp)
        html = resp.get_data(as_text=True)
        self.assertNotIn("<script", html.lower())
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.I), f"handler inline em {rota}")
        self.assertNotIn("(s)", html, f"plural '(s)' em {rota}")
        self.assertNotIn(self.write_token, html, f"token de escrita vazou em {rota}")
        self.assertNotIn(self.read_token, html, f"token de leitura vazou em {rota}")
        doc = lxml_html.fromstring(html)
        self.assertEqual(len(doc.xpath("//*[@style]")), 0, f"style inline em {rota}")
        primarios = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        self.assertEqual(len(primarios), 1, f"Esperado exatamente 1 .btn-primary em {rota}, achou {len(primarios)}")
        # Nenhum .btn-primary dentro de <details>
        prim_details = doc.xpath("//details//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        self.assertEqual(len(prim_details), 0, f".btn-primary dentro de <details> em {rota}")
        return html

    # --- 1. Credencial de escrita AES-GCM/AAD, isolamento, teste inócuo e desautorização ---

    def test_credencial_escrita_aad_isolamento_teste_inocuo_e_desautorizacao(self):
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")

        # Sem conector ads_read legítimo ativo na marca dona -> falha fechada!
        with self.assertRaises(AnuncioMetaErro):
            salvar_credencial_escrita_meta(
                self.cfg,
                sess_all,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                access_token=self.write_token,
                clock=self.clock,
            )

        conector_leitura_id = self._registrar_leitura_dona()

        # Sem alçada central, uma conta arbitrária também é recusada antes do acesso ao conector.
        with self.assertRaises(AnuncioAcessoNegadoErro):
            salvar_credencial_escrita_meta(
                self.cfg,
                sess_p1,
                marca_dona_slug="produto-alfa",
                conta_id="act_5555555555",
                access_token=self.write_token,
                clock=self.clock,
            )

        # Aprovador só do produto destino NÃO pode forçar credencial na marca dona!
        with self.assertRaises(Exception):
            salvar_credencial_escrita_meta(
                self.cfg,
                sess_p1,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                access_token=self.write_token,
                clock=self.clock,
            )

        # Conta errada mesmo na marca dona -> falha fechada!
        with self.assertRaises(AnuncioAcessoNegadoErro):
            salvar_credencial_escrita_meta(
                self.cfg,
                sess_all,
                marca_dona_slug="holding-central",
                conta_id="act_1111122222",
                access_token=self.write_token,
                clock=self.clock,
            )

        # Cadastro legítimo na marca dona
        res_salva = salvar_credencial_escrita_meta(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            access_token=self.write_token,
            nome="Gateway Escrita Central",
            clock=self.clock,
        )
        self.assertTrue(res_salva["ativa"])

        # Conector ads_read permanece 100% intocado e separado
        with connect(self.cfg.db_path) as conn:
            read_row = conn.execute("SELECT * FROM conectores_integracao WHERE id = ?", (conector_leitura_id,)).fetchone()
            write_row = conn.execute("SELECT * FROM meta_ads_credenciais_escrita WHERE conta_id = ?", (self.act_central,)).fetchone()
            self.assertEqual(read_row["provedor"], "meta_ads")
            self.assertEqual(int(read_row["ativo"]), 1)
            self.assertTrue(str(write_row["token_cifrado"]).startswith("enc:v1:"))
            self.assertNotIn(self.write_token, str(write_row["token_cifrado"]))
            self.assertNotEqual(write_row["token_cifrado"], read_row["credencial_cifrada"])

        # Teste inócuo: chama verificar_conta + validar_campanha (validate_only), cria 0 objetos!
        res_teste = executar_teste_credencial_escrita(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            api_factory=self.api_factory,
            clock=self.clock,
        )
        self.assertTrue(res_teste["ok"])
        self.assertEqual(res_teste["moeda"], "BRL")
        metodos_chamados = [c[0] for c in self.meta_state["chamadas"]]
        self.assertEqual(metodos_chamados, ["verificar_conta", "validar_campanha"])
        self.assertEqual(len(self.meta_state["campanhas"]), 0)

        # Se API ecoar o token em mensagem de erro, deve ser sanitizado antes de persistir/exibir!
        self.meta_state["falhas"]["verificar_conta"] = FakeErroMetaAds(
            f"OAuthException com Bearer {self.write_token} access_token={self.write_token}"
        )
        with self.assertRaises(AnuncioMetaErro) as ctx_err:
            executar_teste_credencial_escrita(
                self.cfg,
                sess_all,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.assertNotIn(self.write_token, str(ctx_err.exception))
        self.assertIn("[CREDENTIAL_REDACTED]", str(ctx_err.exception))

        # Getter público: dona vê metadados sem token; destino-only NÃO vê conta_id nem marca dona!
        cfg_dona = obter_configuracao_escrita_publica(self.cfg, sess_all, marca_slug="holding-central")
        self.assertTrue(cfg_dona["eh_dona_conta_central"])
        self.assertEqual(cfg_dona["conta_id"], self.act_central)
        self.assertNotIn(self.write_token, json.dumps(cfg_dona))

        cfg_dest = obter_configuracao_escrita_publica(self.cfg, sess_p1, marca_slug="produto-alfa")
        self.assertFalse(cfg_dest["eh_dona_conta_central"])
        self.assertNotIn("conta_id", cfg_dest)
        self.assertNotIn(self.act_central, json.dumps(cfg_dest))
        self.assertNotIn("holding-central", json.dumps(cfg_dest))

        # Transplante de texto cifrado (AAD vinculada à conta/marca) deve falhar decifragem!
        with connect(self.cfg.db_path) as conn:
            token_cif = conn.execute(
                "SELECT token_cifrado FROM meta_ads_credenciais_escrita WHERE conta_id = ?",
                (self.act_central,),
            ).fetchone()["token_cifrado"]
        from app.cripto import CriptoErro, decifrar_segredo
        from app.anuncios_meta import _aad_credencial_escrita

        key = self.cfg.load_token_enc_key()
        with self.assertRaises(CriptoErro):
            decifrar_segredo(token_cif, key, aad=_aad_credencial_escrita(int(self.marca_p1["id"]), self.act_central))
        with self.assertRaises(CriptoErro):
            decifrar_segredo(token_cif, key, aad=_aad_credencial_escrita(int(self.marca_dona["id"]), "act_9999999999"))

        # Desautorização não destrutiva exige confirmação e preserva histórico
        with self.assertRaises(AnuncioMetaErro):
            desautorizar_credencial_escrita_meta(
                self.cfg,
                sess_all,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                confirmar_desautorizacao=False,
                clock=self.clock,
            )

        res_des = desautorizar_credencial_escrita_meta(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            confirmar_desautorizacao=True,
            clock=self.clock,
        )
        self.assertFalse(res_des["ativa"])
        with connect(self.cfg.db_path) as conn:
            row_after = conn.execute(
                "SELECT ativo, token_cifrado FROM meta_ads_credenciais_escrita WHERE conta_id = ?",
                (self.act_central,),
            ).fetchone()
            self.assertEqual(int(row_after["ativo"]), 0)
            self.assertEqual(row_after["token_cifrado"], "")
            # Conector de leitura segue intocado
            self.assertEqual(
                conn.execute("SELECT ativo FROM conectores_integracao WHERE id = ?", (conector_leitura_id,)).fetchone()[0],
                1,
            )

    # --- 2. Vínculo exclusivo de Página autorizada e seleção segura ---

    def test_vinculo_exclusivo_pagina_produto_e_selecao_segura(self):
        self._preparar_gateway_e_pagina_p1()
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        sess_parc = self._sessao("aprov_parcial", "SenhaAprovPar!2026")
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")

        # Aprovador só do produto destino não pode vincular página
        with self.assertRaises(Exception):
            vincular_pagina_produto(
                self.cfg,
                sess_p1,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                marca_produto_slug="produto-alfa",
                pagina_id="200300400500600",
                pagina_nome="Tentativa Destino",
                clock=self.clock,
                api_factory=self.api_factory,
            )

        # Aprovador parcial (sem acesso a produto-beta) não pode vincular página ao produto-beta
        with self.assertRaises(AnuncioAcessoNegadoErro):
            vincular_pagina_produto(
                self.cfg,
                sess_parc,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                marca_produto_slug="produto-beta",
                pagina_id="200300400500600",
                pagina_nome="Beta Fora Escopo",
                clock=self.clock,
                api_factory=self.api_factory,
            )

        # Mesma página já vinculada a produto-alfa NÃO pode ser vinculada a produto-beta (exclusividade 1:1)
        with self.assertRaises(AnuncioConflitoErro):
            vincular_pagina_produto(
                self.cfg,
                sess_all,
                marca_dona_slug="holding-central",
                conta_id=self.act_central,
                marca_produto_slug="produto-beta",
                pagina_id="100200300400500",
                pagina_nome="Tentativa Duplicada",
                clock=self.clock,
                api_factory=self.api_factory,
            )

        # Vincula segunda página exclusivamente ao produto-beta
        pag_beta = vincular_pagina_produto(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            marca_produto_slug="produto-beta",
            pagina_id="999888777666555",
            pagina_nome="Produto Beta Oficial",
            clock=self.clock,
                       api_factory=self.api_factory,
        )

        # Produto Alfa NÃO pode escolher a página do irmão Produto Beta ao criar rascunho!
        mid = registrar_midia_anuncio(
            self.cfg,
            sess_p1,
            marca_slug="produto-alfa",
            nome_arquivo="arte.png",
            data=_png_bytes(),
            clock=self.clock,
        )
        with self.assertRaises(AnuncioAcessoNegadoErro):
            criar_rascunho_campanha(
                self.cfg,
                sess_p1,
                marca_slug="produto-alfa",
                nome="Tentativa Pagina Irmao",
                objetivo="trafego",
                url_destino="https://alfa.exemplo.com.br/",
                orcamento_centavos=5000,
                inicio="2026-12-12T09:00:00-03:00",
                fim="2026-12-19T23:59:00-03:00",
                pagina_vinculo_id=int(pag_beta["id"]),
                variantes=[{"nome": "V1", "mensagem": "Texto", "titulo": "Tit", "cta": "LEARN_MORE", "midia_id": mid["id"]}],
                clock=self.clock,
            )

    # --- 3. Fronteira de upload (magic bytes, HTML/SVG, travessia, tamanho, URL remota, capa de vídeo) ---

    def test_fronteira_upload_midia_video_capa_e_url_bloqueada(self):
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")

        # Rejeita HTML/SVG disfarçado de .png
        for payload_ruim, nome_f in (
            (b"<html><body><script>alert(1)</script></body></html>", "falso.png"),
            (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "vetor.png"),
            (b"PK\x03\x04conteudo_zip_nao_midia", "pacote.jpg"),
        ):
            with self.assertRaises(AnuncioMetaErro):
                registrar_midia_anuncio(
                    self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo=nome_f, data=payload_ruim, clock=self.clock
                )

        # Rejeita travessia de caminho no nome do arquivo
        with self.assertRaises(AnuncioMetaErro):
            registrar_midia_anuncio(
                self.cfg,
                sess_p1,
                marca_slug="produto-alfa",
                nome_arquivo="../../etc/passwd.png",
                data=_png_bytes(),
                clock=self.clock,
            )

        # Rejeita URL remota no backend
        with self.assertRaises(AnuncioMetaErro):
            registrar_midia_anuncio(
                self.cfg,
                sess_p1,
                marca_slug="produto-alfa",
                nome_arquivo="ok.png",
                data=_png_bytes(),
                url_remota_bloqueada="https://malicioso.exemplo/arquivo.png",
                clock=self.clock,
            )

        # Rejeita imagem acima do limite (15 MiB)
        png_grande = _png_bytes() + (b"\x00" * (15 * 1024 * 1024 + 100))
        with self.assertRaises(AnuncioMetaErro):
            registrar_midia_anuncio(
                self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="grande.png", data=png_grande, clock=self.clock
            )

        # Upload real de MP4 sem capa -> gera capa PNG automaticamente via ffmpeg!
        mp4 = _mp4_bytes(self.base)
        vid_reg = registrar_midia_anuncio(
            self.cfg,
            sess_p1,
            marca_slug="produto-alfa",
            nome_arquivo="reel.mp4",
            data=mp4,
            clock=self.clock,
        )
        self.assertEqual(vid_reg["tipo"], "video")
        self.assertEqual(vid_reg["mime_type"], "video/mp4")
        self.assertIsNotNone(vid_reg["capa_midia_id"])

        # Servir mídia autenticada: marca autorizada recebe 200 + nosniff; outra marca recebe 404!
        c_p1, _ = self._login("aprov_p1", "SenhaAprovP1!2026")
        r_mid = c_p1.get(f"/anuncios/midia/produto-alfa/{vid_reg['capa_midia_id']}", headers=self.hdrs)
        self.assertEqual(r_mid.status_code, 200)
        self.assertEqual(r_mid.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r_mid.mimetype, "image/png")

        # Cria mídia em produto-beta e confirma que aprov_p1 recebe 404
        mid_b = registrar_midia_anuncio(
            self.cfg, sess_all, marca_slug="produto-beta", nome_arquivo="beta.png", data=_png_bytes("#047857"), clock=self.clock
        )
        self.assertEqual(
            c_p1.get(f"/anuncios/midia/produto-beta/{mid_b['id']}", headers=self.hdrs).status_code,
            404,
        )

    # --- 4. Objetivos fail-closed e rascunho local sem conta conectada ---

    def test_validacao_objetivos_combinacoes_fail_closed_e_rascunho_sem_conta(self):
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        mid = registrar_midia_anuncio(
            self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="criativo.png", data=_png_bytes(), clock=self.clock
        )
        var_ok = [{"nome": "V1", "mensagem": "Copy", "titulo": "Titulo", "cta": "LEARN_MORE", "midia_id": mid["id"]}]

        # Sem conta conectada: rascunho local funciona normalmente!
        rasc = criar_rascunho_campanha(
            self.cfg,
            sess_p1,
            marca_slug="produto-alfa",
            nome="Rascunho Sem Conta",
            objetivo="trafego",
            url_destino="https://alfa.exemplo.com.br/lp",
            orcamento_centavos=12000,
            inicio="2026-12-12T09:00:00-03:00",
            fim="2026-12-19T23:59:00-03:00",
            variantes=var_ok,
            clock=self.clock,
        )
        self.assertEqual(rasc["status"], "rascunho")

        # Mas tentar aprovar publicação remota sem página/conta falha fechado!
        with self.assertRaises(AnuncioMetaErro):
            aprovar_operacao_campanha(
                self.cfg,
                sess_p1,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                acao="publicar_pausada",
                marca_slug="produto-alfa",
                conta_id=self.act_central,
                orcamento_centavos=12000,
                inicio_iso="2026-12-12T09:00:00-03:00",
                fim_iso="2026-12-19T23:59:00-03:00",
                variantes_count=1,
                confirmar_explicitamente=True,
                clock=self.clock,
            )

        # Objetivos não suportados e categoria especial != nenhuma falham fechados!
        for bad_kwargs in (
            {"objetivo": "reconhecimento"},
            {"objetivo": "mensagens"},
            {"objetivo": "vendas", "pixel_id": "", "evento": "PURCHASE"},
            {"objetivo": "leads", "pixel_id": "123456789", "evento": "PURCHASE"},
            {"objetivo": "instalacoes", "app_id": "123456789", "loja_url": "https://site-qualquer.example/app"},
            {"objetivo": "trafego", "categoria_especial": "CREDIT"},
            {"objetivo": "trafego", "url_destino": "http://inseguro.example/"},
            {"objetivo": "trafego", "idade_min": 16, "idade_max": 40},
        ):
            kw = {
                "marca_slug": "produto-alfa",
                "nome": "Teste Invalido",
                "objetivo": "trafego",
                "url_destino": "https://alfa.exemplo.com.br/",
                "orcamento_centavos": 5000,
                "inicio": "2026-12-12T09:00:00-03:00",
                "fim": "2026-12-19T23:59:00-03:00",
                "variantes": var_ok,
                **bad_kwargs,
            }
            with self.assertRaises(AnuncioMetaErro, msg=f"Deveria recusar {bad_kwargs}"):
                criar_rascunho_campanha(self.cfg, sess_p1, clock=self.clock, **kw)

        # Combinações comprovadas válidas: vendas, leads e instalacoes
        c_v = criar_rascunho_campanha(
            self.cfg, sess_p1, marca_slug="produto-alfa", nome="Vendas Site", objetivo="vendas",
            url_destino="https://alfa.exemplo.com.br/checkout", orcamento_centavos=15000,
            inicio="2026-12-12T09:00:00-03:00", fim="2026-12-19T23:59:00-03:00",
            pixel_id="123456789012345", evento="PURCHASE", variantes=var_ok, clock=self.clock,
        )
        self.assertEqual(c_v["status"], "rascunho")
        c_i = criar_rascunho_campanha(
            self.cfg, sess_p1, marca_slug="produto-alfa", nome="Instalações App", objetivo="instalacoes",
            url_destino="https://play.google.com/store/apps/details?id=br.com.exemplo.alfa",
            orcamento_centavos=15000,
            inicio="2026-12-12T09:00:00-03:00", fim="2026-12-19T23:59:00-03:00",
            app_id="987654321098765",
            loja_url="https://play.google.com/store/apps/details?id=br.com.exemplo.alfa",
            variantes=var_ok, clock=self.clock,
        )
        self.assertEqual(c_i["status"], "rascunho")

    # --- 5. Fluxo E2E completo via HTTP + auto-atribuição no sync real + Design v3 + insights ---

    def _piloto_publico_meta(self, *, primeira_leitura_divergente=False):
        _, pagina = self._preparar_gateway_e_pagina_p1()
        cli, csrf = self._login("aprov_p1", "SenhaAprovP1!2026")
        resp = cli.post("/anuncios/criar", headers=self.post_hdrs, data={
            "csrf_token": csrf, "marca": "produto-alfa", "categoria_especial": "nenhuma",
            "nome": "Piloto", "objetivo": "trafego", "pagina_vinculo_id": str(pagina["id"]),
            "url_destino": "https://alfa.exemplo.com.br/oferta", "orcamento_reais": "10.00",
            "inicio": "2026-12-12T09:00", "fim": "2026-12-13T09:00",
            "paises": "BR", "idade_min": "18", "idade_max": "65",
            "v1_nome": "Imagem", "v1_titulo": "Título", "v1_cta": "LEARN_MORE",
            "v1_mensagem": "Mensagem de teste", "v1_midia": (io.BytesIO(_png_bytes()), "piloto.png"),
        })
        self.assertEqual(resp.status_code, 303)
        url = re.search(r"/anuncios/\d+", resp.headers["Location"]).group(0)
        res = cli.get("/api" + url, headers=self.hdrs).get_json()
        rev = res["revisao"]
        base = dict(csrf_token=csrf, revisao_id=rev["id"], fingerprint_sha256=rev["fingerprint_sha256"])
        aprovar = dict(**base, acao="publicar_pausada", marca_slug="produto-alfa",
                       conta_ref_hash=res["campanha"]["conta_ref_hash"], orcamento_centavos="1000",
                       inicio_iso=rev["inicio_iso"], fim_iso=rev["fim_iso"], variantes_count="1",
                       confirmar_explicitamente="1")
        def post(rota, **dados):
            return cli.post(url + "/" + rota, headers=self.post_hdrs, data=dados).status_code
        self.assertEqual(post("aprovar", **aprovar), 303)
        if primeira_leitura_divergente:
            def outro_recorte(api):
                t = next(iter(api.st["conjuntos"].values()))["targeting"]
                t["geo_locations"]["location_types"] = ["travel_in"]
            self.meta_state["falhas"]["estado:conjunto"] = outro_recorte
            self.assertEqual(post("publicar-pausada", **base), 409)
            del self.meta_state["falhas"]["estado:conjunto"]
        else:
            self.assertEqual(post("publicar-pausada", **base), 303)
        alvo = next(iter(self.meta_state["conjuntos"].values()))["targeting"]
        aprovar["acao"] = "ativar"
        return cli, url, post, base, aprovar, alvo

    def test_publico_especifico_pelo_formulario(self):
        _, pagina = self._preparar_gateway_e_pagina_p1()
        cli, csrf = self._login("aprov_p1", "SenhaAprovP1!2026")
        self.assertIn('name="publico"', cli.get("/anuncios?marca=produto-alfa", headers=self.hdrs).get_data(as_text=True))

        def criar(publico):
            return cli.post("/anuncios/criar", headers=self.post_hdrs, data={
                "csrf_token": csrf, "marca": "produto-alfa", "categoria_especial": "nenhuma", "publico": publico,
                "nome": "Piloto", "objetivo": "trafego", "pagina_vinculo_id": str(pagina["id"]),
                "url_destino": "https://alfa.exemplo.com.br/oferta", "orcamento_reais": "10.00",
                "inicio": "2026-12-12T09:00", "fim": "2026-12-13T09:00", "paises": "BR", "idade_min": "18", "idade_max": "65",
                "v1_nome": "Imagem", "v1_titulo": "Título", "v1_cta": "LEARN_MORE",
                "v1_mensagem": "Mensagem de teste", "v1_midia": (io.BytesIO(_png_bytes()), "piloto.png"),
            })

        self.assertNotEqual(criar("inventado").status_code, 303)
        gravar_publicos(self.cfg.config_dir, item_interesse(), *[
            {"chave": f"lista-{m}", "marca": f"produto-{m}", "nome": f"Lista {m}", "descricao": "Clientes.", "listas": [{"id": ident}]}
            for m, ident in (("alfa", "120001112223334"), ("beta", "120005554443332"))
        ])
        painel = cli.get("/anuncios?marca=produto-alfa", headers=self.hdrs).get_data(as_text=True)
        self.assertIn('value="lista-alfa"', painel)
        self.assertNotIn("lista-beta", painel)
        self.assertNotEqual(criar("lista-beta").status_code, 303)
        de_lista = criar("lista-alfa")
        self.assertEqual(de_lista.status_code, 303)
        self.assertIn("só quem está neste público", cli.get(re.search(r"/anuncios/\d+", de_lista.headers["Location"]).group(0), headers=self.hdrs).get_data(as_text=True))
        resp = criar("quem-cuida-de-plantas")
        self.assertEqual(resp.status_code, 303)
        url = re.search(r"/anuncios/\d+", resp.headers["Location"]).group(0)
        pagina_html = cli.get(url, headers=self.hdrs).get_data(as_text=True)
        self.assertIn("Quem cuida de plantas", pagina_html)
        self.assertIn("como ponto de partida", pagina_html)
        self.assertRegex(pagina_html, r'value="quem-cuida-de-plantas" selected')

        def publico():
            return cli.get("/api" + url, headers=self.hdrs).get_json()["revisao"]["publico_detalhado"]

        self.assertEqual(publico()["chave"], "quem-cuida-de-plantas")
        self.assertEqual(cli.post(url + "/editar", headers=self.post_hdrs, data={"csrf_token": csrf, "idade_min": "22"}).status_code, 303)
        self.assertEqual(publico()["chave"], "quem-cuida-de-plantas", "editar outro campo mantém o público")
        self.assertEqual(cli.post(url + "/editar", headers=self.post_hdrs, data={"csrf_token": csrf, "publico": "aberto"}).status_code, 303)
        self.assertIsNone(publico())

    def test_aceitar_botao_trocado_pela_tela(self):
        cli, url, post, base, _, _ = self._piloto_publico_meta()
        campanha_id = int(url.rsplit("/", 1)[1])
        self.assertNotIn("aceitar-botao", cli.get(url, headers=self.hdrs).get_data(as_text=True))
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE anuncios_campanhas SET status = 'pendente_conciliacao', pendente_motivo = ? WHERE id = ?",
                ("Divergência: Criativo remoto do anúncio 1 (2) diverge do checkpoint aprovado (3).", campanha_id),
            )
        self.assertIn(f'action="{url}/aceitar-botao"', cli.get(url, headers=self.hdrs).get_data(as_text=True))
        with patch("app.web.aceitar_botao_trocado", return_value={"ok": True}) as aceitar:
            self.assertEqual(post("aceitar-botao", csrf_token=base["csrf_token"]), 303)
            self.assertEqual(aceitar.call_args.kwargs["campanha_id"], campanha_id)
            self.assertNotEqual(post("aceitar-botao"), 303, "sem CSRF não passa")
        with patch("app.web.aceitar_botao_trocado", side_effect=AnuncioConflitoErro("mais do que o botão")):
            self.assertEqual(post("aceitar-botao", csrf_token=base["csrf_token"]), 409)
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_revisao_variantes SET cta_externo = 'SEE_DETAILS'")
        self.assertIn("Ver detalhes", cli.get(url, headers=self.hdrs).get_data(as_text=True))

    @staticmethod
    def _adicionar_publico_meta(alvo):
        alvo["geo_locations"]["location_types"] = ["frequently_in", "home", "recent"]
        alvo["user_age_unknown"] = True

    def test_publico_meta_pausado_concilia_sem_recriar_e_exige_confirmacao_especifica(self):
        cli, url, post, base, aprovar, alvo = self._piloto_publico_meta()
        self._adicionar_publico_meta(alvo)
        # Simula estado pendente e retoma a mesma campanha; sem escrita na Meta.
        alvo["geo_locations"]["location_types"].append("travel_in")
        post("inspecionar", **base)
        def detalhe():
            return cli.get("/api" + url, headers=self.hdrs).get_json()
        self.assertEqual(detalhe()["campanha"]["status"], "pendente_conciliacao")
        alvo["geo_locations"]["location_types"].pop()
        post("inspecionar", **base)
        self.assertEqual(detalhe()["campanha"]["status"], "pausada")
        self.assertTrue(detalhe()["ultimo_estado_remoto"]["ok"])
        for tabela in ("campanhas", "conjuntos", "anuncios"):
            self.assertEqual(len(self.meta_state[tabela]), 1)
            self.assertEqual(next(iter(self.meta_state[tabela].values()))["status"], "PAUSED")
        html = self._assert_design_v3(cli.get(url, headers=self.hdrs), rota=url)
        self.assertIn('name="confirmar_publico_meta"', html)
        self.assertIn("Status do WhatsApp", html)
        self.assertIn("frequência", html)
        self.assertEqual(post("aprovar", **aprovar), 409)
        self.assertEqual(post("aprovar", **aprovar, confirmacao_texto="frequently_in user_age_unknown"), 409)
        self.assertEqual(post("aprovar", **aprovar, confirmar_publico_meta="1"), 303)
        self.assertEqual(post("ativar", **base), 303)
        self.assertEqual(next(iter(self.meta_state["campanhas"].values()))["status"], "ACTIVE")
        post("inspecionar", **base)
        self.assertEqual(detalhe()["campanha"]["status"], "ativa")

    def test_publico_meta_nao_cabe_em_aceite_anterior_nem_em_texto_livre(self):
        _, _, post, base, aprovar, alvo = self._piloto_publico_meta()
        self.assertEqual(post("aprovar", **aprovar, confirmar_publico_meta="1"), 409)
        self.assertEqual(post("aprovar", **aprovar, confirmacao_texto="frequently_in user_age_unknown"), 303)
        self._adicionar_publico_meta(alvo)
        self.assertEqual(post("ativar", **base), 409)
        for tabela in ("campanhas", "conjuntos", "anuncios"):
            self.assertEqual(next(iter(self.meta_state[tabela].values()))["status"], "PAUSED")

    def test_publico_meta_trocado_antes_do_pai_nao_permite_gasto(self):
        _, _, post, base, aprovar, alvo = self._piloto_publico_meta()
        self.assertEqual(post("aprovar", **aprovar), 303)
        def na_ativacao_do_conjunto(_api):
            self._adicionar_publico_meta(alvo)
        self.meta_state["falhas"]["definir_status:conjunto:ACTIVE"] = na_ativacao_do_conjunto
        self.assertEqual(post("ativar", **base), 409)
        self.assertEqual(next(iter(self.meta_state["campanhas"].values()))["status"], "PAUSED")

    def test_publico_meta_concilia_primeira_publicacao_interrompida_so_com_leituras(self):
        cli, url, post, base, aprovar, alvo = self._piloto_publico_meta(primeira_leitura_divergente=True)
        def detalhe():
            return cli.get("/api" + url, headers=self.hdrs).get_json()
        original = detalhe()["campanha"]
        self.assertEqual(original["status"], "pendente_conciliacao")
        self.assertIsNone(original["revisao_publicada_id"])
        tabelas = ("campanhas", "conjuntos", "criativos", "anuncios")
        ids = [tuple(self.meta_state[t]) for t in tabelas]
        self.assertTrue(all(len(it) == 1 for it in ids))
        self._adicionar_publico_meta(alvo)
        self.meta_state["chamadas"].clear()
        self.assertEqual(post("inspecionar", **base), 303)
        agora = detalhe()["campanha"]
        self.assertEqual(agora["status"], "pausada")
        self.assertEqual(agora["revisao_publicada_id"], base["revisao_id"])
        self.assertEqual([tuple(self.meta_state[t]) for t in tabelas], ids)
        metodos = {m for m, _, _ in self.meta_state["chamadas"]}
        self.assertEqual(metodos, {"estado", "membros"})
        self.assertEqual(post("aprovar", **aprovar), 409)

    def test_publico_meta_trocado_na_ultima_leitura_de_anuncio_nao_ativa_pai(self):
        _, _, post, base, aprovar, alvo = self._piloto_publico_meta()
        self.assertEqual(post("aprovar", **aprovar), 303)
        def no_ultimo_anuncio(api):
            if next(iter(api.st["conjuntos"].values()))["status"] == "ACTIVE":
                self._adicionar_publico_meta(alvo)
        self.meta_state["falhas"]["estado:anuncio"] = no_ultimo_anuncio
        self.assertEqual(post("ativar", **base), 409)
        self.assertEqual(next(iter(self.meta_state["campanhas"].values()))["status"], "PAUSED")
        self.assertFalse(any(m == "definir_status" and a[0] == "campanha" for m, _, a in self.meta_state["chamadas"]))

    def test_publico_meta_trocado_no_post_do_pai_confirma_pausa_compensatoria(self):
        cli, url, post, base, aprovar, alvo = self._piloto_publico_meta()
        self.assertEqual(post("aprovar", **aprovar), 303)
        def na_escrita(_api):
            self._adicionar_publico_meta(alvo)
        self.meta_state["falhas"]["definir_status:campanha:ACTIVE"] = na_escrita
        self.assertEqual(post("ativar", **base), 409)
        self.assertEqual(next(iter(self.meta_state["campanhas"].values()))["status"], "PAUSED")
        self.assertEqual([a[-1] for m, _, a in self.meta_state["chamadas"]
                          if m == "definir_status" and a[0] == "campanha"], ["ACTIVE", "PAUSED"])
        self.assertEqual(cli.get("/api" + url, headers=self.hdrs).get_json()["campanha"]["status"],
                         "pendente_conciliacao")

    def test_publico_meta_inspecao_revoga_aceite_obsoleto_e_pausa_exige_novo_aceite(self):
        cli, url, post, base, aprovar, alvo = self._piloto_publico_meta()
        self.assertEqual(post("aprovar", **aprovar), 303)
        self._adicionar_publico_meta(alvo)
        post("inspecionar", **base)
        self.assertEqual(post("ativar", **base), 409)
        self.assertEqual(post("aprovar", **aprovar, confirmar_publico_meta="1"), 303)
        self.assertEqual(post("ativar", **base), 303)
        self.assertEqual(post("pausar", **base), 303)
        self.assertIn('name="confirmar_publico_meta"', cli.get(url, headers=self.hdrs).get_data(as_text=True))
        self.assertEqual(post("aprovar", **aprovar), 409)
        self.assertEqual(post("aprovar", **aprovar, confirmar_publico_meta="1"), 303)
        self.assertEqual(post("ativar", **base), 303)
        del alvo["geo_locations"]["location_types"], alvo["user_age_unknown"]
        post("inspecionar", **base)
        det = cli.get("/api" + url, headers=self.hdrs).get_json()
        self.assertEqual(det["campanha"]["status"], "pendente_conciliacao")
        self.assertFalse(det["ultimo_estado_remoto"]["ok"])

    def test_publico_meta_rejeita_outros_recortes_e_expansoes(self):
        import copy
        from app.meta_ads_api import _validar_targeting_readback
        padrao = {"age_min": 18, "age_max": 65, "geo_locations": {"countries": ["BR"]},
                  "targeting_automation": {"advantage_audience": 0}}
        self._adicionar_publico_meta(padrao)
        def erros(t, **extra):
            return _validar_targeting_readback(t, paises_esperados=["BR"], idade_min=t["age_min"],
                                               idade_max=t["age_max"], **extra)
        self.assertEqual(erros(padrao), [])
        self.assertTrue(erros(padrao, somente_facebook=True))
        for campo, valor in (("age_min", 21), ("age_max", 55), ("user_age_unknown", 1),
                             ("user_age_unknown", "true"), ("targeting_automation", {"advantage_audience": 1}),
                             ("targeting_automation", {}), ("interests", [{"id": "1"}])):
            with self.subTest(campo=campo, valor=valor):
                self.assertTrue(erros({**padrao, campo: valor}))
        for tipo in (["frequently_in"], ["frequently_in", "home", "home"],
                     ["recent", "home", "frequently_in", "travel_in"], ["home", 1, "recent"]):
            t = copy.deepcopy(padrao)
            t["geo_locations"]["location_types"] = tipo
            self.assertTrue(erros(t))
        for campo, valor in (("countries", ["US"]), ("cities", [{"key": "42"}])):
            t = copy.deepcopy(padrao)
            t["geo_locations"][campo] = valor
            self.assertTrue(erros(t))

    def test_ciclo_completo_pausada_ativacao_atribuicao_automatica_e_insights(self):
        conector_leitura_id, pag_p1 = self._preparar_gateway_e_pagina_p1()
        c_editor, csrf_ed = self._login("editor_p1", "SenhaEditorP1!2026")
        c_aprov, csrf_ap = self._login("aprov_p1", "SenhaAprovP1!2026")
        c_all, _ = self._login("aprov_all", "SenhaAprovAll!2026")

        # Tráfego possui link natural para /anuncios?marca=produto-alfa e preserva Design v3
        r_trf = c_aprov.get("/trafego?marca=produto-alfa", headers=self.hdrs)
        html_trf = self._assert_design_v3(r_trf, rota="/trafego com link anuncios")
        self.assertIn('/anuncios?marca=produto-alfa', html_trf)

        # /anuncios carrega com Design v3 para editor, leitor e aprovador (dona e destino)
        html_an_ed = self._assert_design_v3(
            c_editor.get("/anuncios?marca=produto-alfa", headers=self.hdrs), rota="/anuncios editor"
        )
        self.assertNotIn(self.act_central, html_an_ed)
        c_leitor, _ = self._login("leitor_p1", "SenhaLeitorP1!2026")
        self._assert_design_v3(c_leitor.get("/anuncios?marca=produto-alfa", headers=self.hdrs), rota="/anuncios leitor")
        self._assert_design_v3(c_all.get("/anuncios?marca=holding-central", headers=self.hdrs), rota="/anuncios dona")

        # Editor cria rascunho com 2 variantes (1 imagem + 1 vídeo com capa automática)
        mp4_data = _mp4_bytes(self.base)
        r_criar = c_editor.post(
            "/anuncios/criar",
            data={
                "csrf_token": csrf_ed,
                "marca": "produto-alfa",
                "categoria_especial": "nenhuma",
                "nome": "Lançamento Alfa Dezembro",
                "objetivo": "trafego",
                "pagina_vinculo_id": str(pag_p1["id"]),
                "url_destino": "https://alfa.exemplo.com.br/oferta",
                "orcamento_reais": "200.00",
                "inicio": "2026-12-12T09:00",
                "fim": "2026-12-19T23:59",
                "paises": "BR",
                "idade_min": "21",
                "idade_max": "55",
                "v1_nome": "Arte Estática 01",
                "v1_titulo": "Conheça o Produto Alfa",
                "v1_cta": "LEARN_MORE",
                "v1_mensagem": "Teste agora o Produto Alfa no celular.",
                "v1_midia": (io.BytesIO(_png_bytes("#3730A3")), "arte01.png"),
                "v2_nome": "Vídeo Reels 02",
                "v2_titulo": "Veja como funciona em 15s",
                "v2_cta": "SHOP_NOW",
                "v2_mensagem": "Demonstração rápida do Produto Alfa.",
                "v2_midia": (io.BytesIO(mp4_data), "video02.mp4"),
            },
            content_type="multipart/form-data",
            headers=self.post_hdrs,
        )
        self.assertEqual(r_criar.status_code, 303)
        m_id = re.search(r"/anuncios/(\d+)", r_criar.headers["Location"])
        self.assertIsNotNone(m_id)
        camp_id = int(m_id.group(1))

        # Detalhe da campanha em rascunho (Design v3, zero vazamento de act_central para destino-only)
        r_det = c_aprov.get(f"/anuncios/{camp_id}", headers=self.hdrs)
        html_det = self._assert_design_v3(r_det, rota="/anuncios/<id> rascunho")
        self.assertIn("Lançamento Alfa Dezembro", html_det)
        self.assertIn("Arte Estática 01", html_det)
        self.assertIn("Vídeo Reels 02", html_det)
        self.assertNotIn(self.act_central, html_det)

        det_json = c_aprov.get(f"/api/anuncios/{camp_id}", headers=self.hdrs).get_json()
        rev = det_json["revisao"]
        conta_ref_hash = det_json["campanha"]["conta_ref_hash"]
        self.assertEqual(rev["orcamento_centavos"], 20000)
        self.assertEqual(len(det_json["variantes"]), 2)
        self.assertEqual(det_json["campanha"]["conta_id"], "")
        for rota in (f"/api/anuncios/{camp_id}", "/api/anuncios/painel?marca=produto-alfa"):
            body = c_aprov.get(rota, headers=self.hdrs).get_data(as_text=True)
            self.assertNotIn(self.act_central.removeprefix("act_"),body)
            self.assertNotIn("spec_canonico_json", body)
            self.assertNotIn("ultimo_estado_remoto_json", body)


        # Aprovação com teto divergente falha fechada (409)!
        r_ap_bad = c_aprov.post(
            f"/anuncios/{camp_id}/aprovar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(rev["id"]),
                "fingerprint_sha256": rev["fingerprint_sha256"],
                "acao": "publicar_pausada",
                "marca_slug": "produto-alfa",
                "conta_ref_hash": conta_ref_hash,
                "orcamento_centavos": "99999",
                "inicio_iso": rev["inicio_iso"],
                "fim_iso": rev["fim_iso"],
                "variantes_count": "2",
                "confirmar_explicitamente": "1",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ap_bad.status_code, 409)

        # Aprovação válida para publicar PAUSADA
        r_ap_pub = c_aprov.post(
            f"/anuncios/{camp_id}/aprovar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(rev["id"]),
                "fingerprint_sha256": rev["fingerprint_sha256"],
                "acao": "publicar_pausada",
                "marca_slug": "produto-alfa",
                "conta_ref_hash": conta_ref_hash,
                "orcamento_centavos": str(rev["orcamento_centavos"]),
                "inicio_iso": rev["inicio_iso"],
                "fim_iso": rev["fim_iso"],
                "variantes_count": "2",
                "confirmar_explicitamente": "1",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ap_pub.status_code, 303)
        self.assertIn("aviso=aprovacao_registrada", r_ap_pub.headers["Location"])

        # Publica estrutura PAUSADA na Meta
        r_pub = c_aprov.post(
            f"/anuncios/{camp_id}/publicar-pausada",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(rev["id"]),
                "fingerprint_sha256": rev["fingerprint_sha256"],
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_pub.status_code, 303)
        self.assertIn("aviso=publicada_pausada", r_pub.headers["Location"])

        # Verifica estrutura criada na Meta: 1 campanha PAUSED, 1 conjunto PAUSED com teto exato 20000 (não 40000!),
        # 2 anúncios PAUSED, e upload de capa de vídeo via enviar_midia(capa, "imagem")!
        self.assertEqual(len(self.meta_state["campanhas"]), 1)
        self.assertEqual(len(self.meta_state["conjuntos"]), 1)
        self.assertEqual(len(self.meta_state["anuncios"]), 2)
        meta_cid = next(iter(self.meta_state["campanhas"]))
        meta_asid = next(iter(self.meta_state["conjuntos"]))
        self.assertEqual(self.meta_state["campanhas"][meta_cid]["status"], "PAUSED")
        self.assertEqual(self.meta_state["conjuntos"][meta_asid]["status"], "PAUSED")
        self.assertEqual(int(self.meta_state["conjuntos"][meta_asid]["lifetime_budget"]), 20000)
        for ad in self.meta_state["anuncios"].values():
            self.assertEqual(ad["status"], "PAUSED")
        # Confirma que criativo de vídeo recebeu capa_hash
        criativos_video = [c for c in self.meta_state["criativos"].values() if c["variante"]["tipo"] == "video"]
        self.assertEqual(len(criativos_video), 1)
        self.assertIsNotNone(criativos_video[0]["capa_hash"])

        # AUTO-ATRIBUIÇÃO: sincronizar conector ads_read na dona reflete automaticamente no produto-alfa SEM mapeamento manual!
        self.read_rows = [
            {
                "campaign_id": meta_cid,
                "campaign_name": "Lançamento Alfa Dezembro",
                "date_start": "2026-12-10",
                "spend": "85.50",
                "impressions": "3200",
                "inline_link_clicks": "95",
                "actions": [{"action_type": "purchase", "value": "3"}],
            },
            {
                "campaign_id": "1202999999",
                "campaign_name": "Campanha Externa Nao Cadastrada",
                "date_start": "2026-12-10",
                "spend": "40.00",
                "impressions": "1100",
                "inline_link_clicks": "20",
            },
        ]
        sync_res = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=conector_leitura_id,
            inicio="2026-12-08",
            fim="2026-12-10",
            transport=self.conector_transport,
            username="aprov_all",
            clock=self.clock,
        )
        self.assertTrue(sync_res["ok"])

        p_alfa = c_aprov.get(
            "/api/trafego/painel?marca=produto-alfa&inicio=2026-12-08&fim=2026-12-10", headers=self.hdrs
        ).get_json()
        self.assertEqual(p_alfa["kpis_midia"]["investimento_reais"], 85.5)
        self.assertEqual(len(p_alfa["campanhas"]), 1)

        # A soma das marcas é exatamente 85.50 (Alfa) + 40.00 (Holding) = 125.50 sem duplicar!
        gasto = investimento_por_marca(
            self.cfg.db_path,
            {m["slug"]: m["id"] for m in (self.marca_dona, self.marca_p1, self.marca_p2)},
            "2026-12-08",
            "2026-12-10",
        )
        self.assertEqual(round(sum(gasto.values()), 2), 125.5)

        # Campanha externa não cadastrada aparece como somente leitura na dona, sem opção de edição
        html_dona_ext = self._assert_design_v3(
            c_all.get("/anuncios?marca=holding-central", headers=self.hdrs), rota="/anuncios dona com externa"
        )
        self.assertIn("Campanha Externa Nao Cadastrada", html_dona_ext)
        self.assertIn("Somente leitura", html_dona_ext)

        # Aprova e ativa veiculação: verifica ordem estrita ANÚNCIOS -> CONJUNTO -> CAMPANHA POR ÚLTIMO!
        self.meta_state["chamadas"].clear()
        r_ap_at = c_aprov.post(
            f"/anuncios/{camp_id}/aprovar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(rev["id"]),
                "fingerprint_sha256": rev["fingerprint_sha256"],
                "acao": "ativar",
                "marca_slug": "produto-alfa",
                "conta_ref_hash": conta_ref_hash,
                "orcamento_centavos": str(rev["orcamento_centavos"]),
                "inicio_iso": rev["inicio_iso"],
                "fim_iso": rev["fim_iso"],
                "variantes_count": "2",
                "confirmar_explicitamente": "1",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ap_at.status_code, 303)

        r_at = c_aprov.post(
            f"/anuncios/{camp_id}/ativar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(rev["id"]),
                "fingerprint_sha256": rev["fingerprint_sha256"],
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_at.status_code, 303)
        self.assertIn("aviso=campanha_ativada", r_at.headers["Location"])

        status_calls = [
            (args[0], args[2])
            for metodo, _, args in self.meta_state["chamadas"]
            if metodo == "definir_status"
        ]
        self.assertEqual(
            status_calls,
            [
                ("anuncio", "ACTIVE"),
                ("anuncio", "ACTIVE"),
                ("conjunto", "ACTIVE"),
                ("campanha", "ACTIVE"),
            ],
        )

        # Insights por anúncio e cálculo de CPA
        ad_ids = list(self.meta_state["anuncios"].keys())
        self.meta_state["insights_por_campanha"][meta_cid] = [
            {"ad_id": ad_ids[0], "ad_name": "Arte Estática 01", "spend": "50.00", "impressions": "2000", "inline_link_clicks": "60", "actions": [{"action_type": "purchase", "value": "2"}]},
            {"ad_id": ad_ids[1], "ad_name": "Vídeo Reels 02", "spend": "35.50", "impressions": "1200", "inline_link_clicks": "35", "actions": [{"action_type": "purchase", "value": "1"}]},
        ]
        r_ins = c_aprov.post(
            f"/anuncios/{camp_id}/insights",
            data={"csrf_token": csrf_ap, "inicio": "2026-12-10", "fim": "2026-12-10"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ins.status_code, 303)
        for rota in (f"/api/anuncios/{camp_id}", "/api/anuncios/painel?marca=produto-alfa"):
            res = c_aprov.get(rota,headers=self.hdrs)
            self.assertEqual(res.status_code,200)
            bruto = res.get_data(as_text=True)
            self.assertNotIn(self.act_central.removeprefix("act_"),bruto)
            self.assertNotIn("ultimo_estado_remoto_json",bruto)
            self.assertNotIn("spec_canonico_json",bruto)

        html_ativa = self._assert_design_v3(
            c_aprov.get(f"/anuncios/{camp_id}", headers=self.hdrs), rota="/anuncios/<id> ativa com insights"
        )
        self.assertIn("R$ 25,00", html_ativa)  # CPA do anúncio 1 (50 / 2)
        self.assertIn("R$ 35,50", html_ativa)  # CPA do anúncio 2 (35.50 / 1)

        # Desautorizar credencial com campanha ativa gera aviso proporcional!
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        res_des = desautorizar_credencial_escrita_meta(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            confirmar_desautorizacao=True,
            clock=self.clock,
        )
        self.assertEqual(res_des["campanhas_ativas_no_momento"], 1)
        self.assertIn("1 campanha ativa", res_des["aviso_proporcional"])

    # --- 6. Timeout ambíguo, checkpoints, concorrência e conciliação ---

    def test_timeout_ambiguo_idempotencia_concorrencia_e_conciliacao(self):
        _, pag_p1 = self._preparar_gateway_e_pagina_p1()
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        mid = registrar_midia_anuncio(
            self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="a.png", data=_png_bytes(), clock=self.clock
        )
        rasc = criar_rascunho_campanha(
            self.cfg,
            sess_p1,
            marca_slug="produto-alfa",
            nome="Campanha Timeout",
            objetivo="trafego",
            url_destino="https://alfa.exemplo.com.br/",
            orcamento_centavos=10000,
            inicio="2026-12-12T09:00:00-03:00",
            fim="2026-12-19T23:59:00-03:00",
            pagina_vinculo_id=int(pag_p1["id"]),
            variantes=[{"nome": "V1", "mensagem": "Copy", "titulo": "Tit", "cta": "LEARN_MORE", "midia_id": mid["id"]}],
            clock=self.clock,
        )
        ap = aprovar_operacao_campanha(
            self.cfg,
            sess_p1,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_id=self.act_central,
            orcamento_centavos=10000,
            inicio_iso="2026-12-12T09:00:00-03:00",
            fim_iso="2026-12-19T23:59:00-03:00",
            variantes_count=1,
            confirmar_explicitamente=True,
            clock=self.clock,
        )

        # Injeta timeout ambíguo (incerto=True) em criar_conjunto DEPOIS que criar_campanha já criou o ID!
        self.meta_state["falhas"]["criar_conjunto"] = FakeErroMetaAds(
            f"ReadTimeout após POST com Bearer {self.write_token}", incerto=True
        )
        with self.assertRaises(AnuncioIncertoErro) as ctx:
            publicar_campanha_pausada(
                self.cfg,
                sess_p1,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.assertNotIn(self.write_token, str(ctx.exception))

        # Campanha ficou em pendente_conciliacao com checkpoint do meta_campaign_id salvo!
        with connect(self.cfg.db_path) as conn:
            row = conn.execute("SELECT * FROM anuncios_campanhas WHERE id = ?", (rasc["campanha_id"],)).fetchone()
            self.assertEqual(row["status"], "pendente_conciliacao")
            self.assertIsNotNone(row["meta_campaign_id"])
            op = conn.execute("SELECT * FROM anuncios_operacoes WHERE campanha_id = ? ORDER BY id DESC LIMIT 1", (rasc["campanha_id"],)).fetchone()
            self.assertEqual(op["status"], "incerta")
            self.assertNotIn(self.write_token, op["detalhe"])

        # Tentar repetir publicar_pausada às cegas DEVE falhar fechado (409) e NÃO criar 2ª campanha!
        self.assertEqual(len(self.meta_state["campanhas"]), 1)
        with self.assertRaises(AnuncioConflitoErro):
            publicar_campanha_pausada(
                self.cfg,
                sess_p1,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap["aprovacao_id"],
                api_factory=self.api_factory,
                clock=self.clock,
            )
        self.assertEqual(len(self.meta_state["campanhas"]), 1)

        # Pausa de segurança permanece disponível mesmo em pendente_conciliacao!
        res_pausa = pausar_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock
        )
        self.assertTrue(res_pausa["pausa_confirmada"])

        # Simula trava ativa (concorrência/duplo clique) -> falha fechada (409)
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE anuncios_campanhas SET operacao_ativa_id = 999 WHERE id = ?", (rasc["campanha_id"],))
        with self.assertRaises(AnuncioConflitoErro):
            editar_campanha_criar_revisao(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], orcamento_centavos=12000, clock=self.clock
            )

    # --- 7. Ativação bloqueia troca de IDs, filhos extras, divergência de verba, datas vencidas e falha parcial ---

    def test_ativacao_bloqueia_troca_ids_filhos_extras_verba_datas_e_falha_parcial(self):
        _, pag_p1 = self._preparar_gateway_e_pagina_p1()
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        mid1 = registrar_midia_anuncio(self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="m1.png", data=_png_bytes("#3730A3"), clock=self.clock)
        mid2 = registrar_midia_anuncio(self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="m2.png", data=_png_bytes("#0F172A"), clock=self.clock)

        rasc = criar_rascunho_campanha(
            self.cfg,
            sess_p1,
            marca_slug="produto-alfa",
            nome="Campanha Blindada",
            objetivo="trafego",
            url_destino="https://alfa.exemplo.com.br/",
            orcamento_centavos=15000,
            inicio="2026-12-12T09:00:00-03:00",
            fim="2026-12-15T23:59:00-03:00",
            pagina_vinculo_id=int(pag_p1["id"]),
            variantes=[
                {"nome": "V1", "mensagem": "M1", "titulo": "T1", "cta": "LEARN_MORE", "midia_id": mid1["id"]},
                {"nome": "V2", "mensagem": "M2", "titulo": "T2", "cta": "LEARN_MORE", "midia_id": mid2["id"]},
            ],
            clock=self.clock,
        )
        ap_pub = aprovar_operacao_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], acao="publicar_pausada", marca_slug="produto-alfa",
            conta_id=self.act_central, orcamento_centavos=15000,
            inicio_iso="2026-12-12T09:00:00-03:00", fim_iso="2026-12-15T23:59:00-03:00",
            variantes_count=2, confirmar_explicitamente=True, clock=self.clock,
        )
        pub = publicar_campanha_pausada(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_pub["aprovacao_id"],
            api_factory=self.api_factory, clock=self.clock,
        )
        cid, asid = pub["meta_campaign_id"], pub["meta_adset_id"]

        ap_at = aprovar_operacao_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], acao="ativar", marca_slug="produto-alfa",
            conta_id=self.act_central, orcamento_centavos=15000,
            inicio_iso="2026-12-12T09:00:00-03:00", fim_iso="2026-12-15T23:59:00-03:00",
            variantes_count=2, confirmar_explicitamente=True, clock=self.clock,
        )

        # 7A. Datas vencidas -> bloqueia antes de qualquer chamada remota!
        clock_vencido = lambda: dt.datetime(2026, 12, 16, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        with self.assertRaises(AnuncioMetaErro):
            ativar_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at["aprovacao_id"],
                api_factory=self.api_factory, clock=clock_vencido,
            )
        self.assertEqual(self.meta_state["campanhas"][cid]["status"], "PAUSED")

        # 7B. Filho extra (anúncio intruso no membros) -> bloqueia e mantém pai PAUSED!
        self.meta_state["extras_membros"][cid] = {"anuncios": ["120266999999"]}
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at["aprovacao_id"],
                chave_idempotencia="at-extra", api_factory=self.api_factory, clock=self.clock,
            )
        self.assertEqual(self.meta_state["campanhas"][cid]["status"], "PAUSED")
        self.meta_state["extras_membros"].clear()

        # Reconcilia via inspeção limpa -> volta a pausada
        ins = inspecionar_campanha(self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        self.assertTrue(ins["ok"])
        self.assertEqual(ins["status_local"], "pausada")

        # 7C. Orçamento LIFETIME adulterado na Meta (ou daily_budget presente) -> bloqueia!
        self.meta_state["conjuntos"][asid]["lifetime_budget"] = "99900"
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at["aprovacao_id"],
                chave_idempotencia="at-budget", api_factory=self.api_factory, clock=self.clock,
            )
        self.assertEqual(self.meta_state["campanhas"][cid]["status"], "PAUSED")
        self.meta_state["conjuntos"][asid]["lifetime_budget"] = "15000"
        inspecionar_campanha(self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock)

        # 7D. Troca de conta remota / parent -> bloqueia!
        self.meta_state["conjuntos"][asid]["account_id"] = "act_0000099999"
        with self.assertRaises(AnuncioConflitoErro):
            ativar_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at["aprovacao_id"],
                chave_idempotencia="at-conta", api_factory=self.api_factory, clock=self.clock,
            )
        self.assertEqual(self.meta_state["campanhas"][cid]["status"], "PAUSED")
        self.meta_state["conjuntos"][asid]["account_id"] = self.act_central
        inspecionar_campanha(self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock)

        # 7E. Falha parcial ao ativar 2º anúncio -> pai NUNCA é ativado (barreira contra gasto intacta) e pausa disponível!
        cont = {"n": 0}

        def falhar_no_segundo_anuncio(_api):
            cont["n"] += 1
            if cont["n"] == 2:
                return FakeErroMetaAds("Timeout no 2º anúncio", incerto=True)
            return None

        self.meta_state["falhas"]["definir_status:anuncio:ACTIVE"] = falhar_no_segundo_anuncio
        with self.assertRaises(AnuncioIncertoErro):
            ativar_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at["aprovacao_id"],
                chave_idempotencia="at-parcial", api_factory=self.api_factory, clock=self.clock,
            )
        self.meta_state["falhas"].pop("definir_status:anuncio:ACTIVE", None)
        # Barreira intacta: campanha pai segue PAUSED!
        self.assertEqual(self.meta_state["campanhas"][cid]["status"], "PAUSED")
        # Pausa de segurança disponível!
        p = pausar_campanha(self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock)
        self.assertEqual(p["status"], "pausada")

    # --- 8. Pausa -> ajuste de verba/público/prazo -> nova revisão -> aprovação do teto -> retomada ---

    def test_pausa_ajuste_verba_prazo_nova_revisao_aprovacao_e_retomada(self):
        _, pag_p1 = self._preparar_gateway_e_pagina_p1()
        sess_p1 = self._sessao("aprov_p1", "SenhaAprovP1!2026")
        mid = registrar_midia_anuncio(self.cfg, sess_p1, marca_slug="produto-alfa", nome_arquivo="v.png", data=_png_bytes(), clock=self.clock)

        rasc = criar_rascunho_campanha(
            self.cfg, sess_p1, marca_slug="produto-alfa", nome="Campanha Ajuste", objetivo="trafego",
            url_destino="https://alfa.exemplo.com.br/", orcamento_centavos=10000,
            inicio="2026-12-12T09:00:00-03:00", fim="2026-12-18T23:59:00-03:00",
            pagina_vinculo_id=int(pag_p1["id"]),
            variantes=[{"nome": "V1", "mensagem": "M1", "titulo": "T1", "cta": "LEARN_MORE", "midia_id": mid["id"]}],
            clock=self.clock,
        )
        ap_pub = aprovar_operacao_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], acao="publicar_pausada", marca_slug="produto-alfa",
            conta_id=self.act_central, orcamento_centavos=10000,
            inicio_iso="2026-12-12T09:00:00-03:00", fim_iso="2026-12-18T23:59:00-03:00",
            variantes_count=1, confirmar_explicitamente=True, clock=self.clock,
        )
        pub = publicar_campanha_pausada(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_pub["aprovacao_id"],
            api_factory=self.api_factory, clock=self.clock,
        )
        ap_at1 = aprovar_operacao_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], acao="ativar", marca_slug="produto-alfa",
            conta_id=self.act_central, orcamento_centavos=10000,
            inicio_iso="2026-12-12T09:00:00-03:00", fim_iso="2026-12-18T23:59:00-03:00",
            variantes_count=1, confirmar_explicitamente=True, clock=self.clock,
        )
        ativar_campanha(
            self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"], aprovacao_id=ap_at1["aprovacao_id"],
            api_factory=self.api_factory, clock=self.clock,
        )

        # Editar enquanto ATIVA deve falhar fechado (409)!
        with self.assertRaises(AnuncioConflitoErro):
            editar_campanha_criar_revisao(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], orcamento_centavos=25000, clock=self.clock
            )

        # Pausa primeiro
        pausar_campanha(self.cfg, sess_p1, campanha_id=rasc["campanha_id"], api_factory=self.api_factory, clock=self.clock)

        # Agora edita verba/prazo/público -> gera nova revisão imutável r2
        r2 = editar_campanha_criar_revisao(
            self.cfg,
            sess_p1,
            campanha_id=rasc["campanha_id"],
            orcamento_centavos=25000,
            fim="2026-12-22T23:59:00-03:00",
            idade_min=25,
            idade_max=50,
            clock=self.clock,
        )
        self.assertEqual(r2["revisao_numero"], 2)

        # Tentar aprovar retomada ANTES de aplicar ajuste no conjunto remoto falha fechado!
        with self.assertRaises(AnuncioConflitoErro):
            aprovar_operacao_campanha(
                self.cfg, sess_p1, campanha_id=rasc["campanha_id"], revisao_id=r2["revisao_id"],
                fingerprint_sha256=r2["fingerprint_sha256"], acao="retomar", marca_slug="produto-alfa",
                conta_id=self.act_central, orcamento_centavos=25000,
                inicio_iso="2026-12-12T09:00:00-03:00", fim_iso="2026-12-22T23:59:00-03:00",
                variantes_count=1, confirmar_explicitamente=True, clock=self.clock,
            )

        # Aprova e aplica ajuste via HTTP
        c_ap, csrf_ap = self._login("aprov_p1", "SenhaAprovP1!2026")
        det_r2 = c_ap.get(f"/api/anuncios/{rasc['campanha_id']}", headers=self.hdrs).get_json()
        r_ap_aj = c_ap.post(
            f"/anuncios/{rasc['campanha_id']}/aprovar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(r2["revisao_id"]),
                "fingerprint_sha256": r2["fingerprint_sha256"],
                "acao": "aplicar_ajuste",
                "marca_slug": "produto-alfa",
                "conta_ref_hash": det_r2["campanha"]["conta_ref_hash"],
                "orcamento_centavos": "25000",
                "inicio_iso": det_r2["revisao"]["inicio_iso"],
                "fim_iso": det_r2["revisao"]["fim_iso"],
                "variantes_count": "1",
                "confirmar_explicitamente": "1",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ap_aj.status_code, 303)

        r_aj = c_ap.post(
            f"/anuncios/{rasc['campanha_id']}/aplicar-ajuste",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(r2["revisao_id"]),
                "fingerprint_sha256": r2["fingerprint_sha256"],
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_aj.status_code, 303)
        self.assertIn("aviso=ajuste_aplicado", r_aj.headers["Location"])
        # Conjunto atualizado para 25000 centavos exatos e campanha permanece PAUSED!
        self.assertEqual(int(self.meta_state["conjuntos"][pub["meta_adset_id"]]["lifetime_budget"]), 25000)
        self.assertEqual(self.meta_state["campanhas"][pub["meta_campaign_id"]]["status"], "PAUSED")

        # Retomada exige nova aprovação explícita na revisão r2
        r_ap_ret = c_ap.post(
            f"/anuncios/{rasc['campanha_id']}/aprovar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(r2["revisao_id"]),
                "fingerprint_sha256": r2["fingerprint_sha256"],
                "acao": "retomar",
                "marca_slug": "produto-alfa",
                "conta_ref_hash": det_r2["campanha"]["conta_ref_hash"],
                "orcamento_centavos": "25000",
                "inicio_iso": det_r2["revisao"]["inicio_iso"],
                "fim_iso": det_r2["revisao"]["fim_iso"],
                "variantes_count": "1",
                "confirmar_explicitamente": "1",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ap_ret.status_code, 303)
        r_ret = c_ap.post(
            f"/anuncios/{rasc['campanha_id']}/ativar",
            data={
                "csrf_token": csrf_ap,
                "revisao_id": str(r2["revisao_id"]),
                "fingerprint_sha256": r2["fingerprint_sha256"],
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ret.status_code, 303)
        self.assertEqual(self.meta_state["campanhas"][pub["meta_campaign_id"]]["status"], "ACTIVE")

    # --- 9. RBAC, CSRF e isolamento estrito entre produtos ---

    def test_rbac_csrf_e_isolamento_entre_produtos(self):
        self._preparar_gateway_e_pagina_p1()
        c_ed, csrf_ed = self._login("editor_p1", "SenhaEditorP1!2026")
        c_lei, csrf_lei = self._login("leitor_p1", "SenhaLeitorP1!2026")
        c_ap, csrf_ap = self._login("aprov_p1", "SenhaAprovP1!2026")

        # CSRF ausente ou inválido -> 403
        for bad_csrf in ("", "invalido"):
            self.assertEqual(
                c_ap.post("/anuncios/credencial", data={"csrf_token": bad_csrf, "marca": "produto-alfa"}, headers=self.post_hdrs).status_code,
                403,
            )

        # Leitor não pode criar rascunho (403)
        self.assertEqual(
            c_lei.post("/anuncios/criar", data={"csrf_token": csrf_lei, "marca": "produto-alfa"}, headers=self.post_hdrs).status_code,
            403,
        )

        # Editor não pode gerenciar credenciais/páginas nem aprovar/publicar/ativar/pausar (403)
        for path in ("/anuncios/credencial", "/anuncios/credencial/testar", "/anuncios/paginas/vincular"):
            self.assertEqual(
                c_ed.post(path, data={"csrf_token": csrf_ed, "marca": "produto-alfa"}, headers=self.post_hdrs).status_code,
                403,
            )

        # Isolamento: aprov_p1 não acessa produto-beta nem holding-central (404)
        self.assertEqual(c_ap.get("/anuncios?marca=produto-beta", headers=self.hdrs).status_code, 404)
        self.assertEqual(c_ap.get("/anuncios?marca=holding-central", headers=self.hdrs).status_code, 404)
        self.assertEqual(c_ap.get("/api/anuncios/config?marca=holding-central", headers=self.hdrs).status_code, 404)

        # Campanha criada em produto-beta não é acessível a aprov_p1 (404)
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        mid_b = registrar_midia_anuncio(self.cfg, sess_all, marca_slug="produto-beta", nome_arquivo="b.png", data=_png_bytes(), clock=self.clock)
        c_b = criar_rascunho_campanha(
            self.cfg, sess_all, marca_slug="produto-beta", nome="Secreta Beta", objetivo="trafego",
            url_destino="https://beta.exemplo.com.br/", orcamento_centavos=5000,
            inicio="2026-12-12T09:00:00-03:00", fim="2026-12-19T23:59:00-03:00",
            variantes=[{"nome": "VB", "mensagem": "MB", "titulo": "TB", "cta": "LEARN_MORE", "midia_id": mid_b["id"]}],
            clock=self.clock,
        )
        self.assertEqual(c_ap.get(f"/anuncios/{c_b['campanha_id']}", headers=self.hdrs).status_code, 404)
        self.assertEqual(c_ap.get(f"/api/anuncios/{c_b['campanha_id']}", headers=self.hdrs).status_code, 404)

    def test_variantes_http_url_bloqueada_e_falha_fechada_sem_cliente_meta_ads(self):
        _, pag_p1 = self._preparar_gateway_e_pagina_p1()
        c_ed, csrf_ed = self._login("editor_p1", "SenhaEditorP1!2026")

        # Rejeita URL de importação remota no endpoint HTTP /anuncios/criar
        r_url = c_ed.post(
            "/anuncios/criar",
            data={
                "csrf_token": csrf_ed,
                "marca": "produto-alfa",
                "nome": "Bloqueia URL",
                "objetivo": "trafego",
                "url_destino": "https://alfa.exemplo.com.br/",
                "orcamento_reais": "100.00",
                "inicio": "2026-12-12T09:00",
                "fim": "2026-12-19T23:59",
                "midia_url": "https://externo.exemplo/img.png",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_url.status_code, 400)

        # Cria rascunho com 1 variante, adiciona 2ª via HTTP (r2) e remove 1ª (r3)
        r_cr = c_ed.post(
            "/anuncios/criar",
            data={
                "csrf_token": csrf_ed,
                "marca": "produto-alfa",
                "categoria_especial": "nenhuma",
                "nome": "Teste Variantes",
                "objetivo": "trafego",
                "pagina_vinculo_id": str(pag_p1["id"]),
                "url_destino": "https://alfa.exemplo.com.br/",
                "orcamento_reais": "100.00",
                "inicio": "2026-12-12T09:00",
                "fim": "2026-12-19T23:59",
                "v1_nome": "V1",
                "v1_titulo": "T1",
                "v1_cta": "LEARN_MORE",
                "v1_mensagem": "Copy 1",
                "v1_midia": (io.BytesIO(_png_bytes("#3730A3")), "v1.png"),
            },
            content_type="multipart/form-data",
            headers=self.post_hdrs,
        )
        self.assertEqual(r_cr.status_code, 303)
        camp_id = int(re.search(r"/anuncios/(\d+)", r_cr.headers["Location"]).group(1))

        r_add = c_ed.post(
            f"/anuncios/{camp_id}/variantes/adicionar",
            data={
                "csrf_token": csrf_ed,
                "nome": "V2",
                "titulo": "T2",
                "cta": "SHOP_NOW",
                "mensagem": "Copy 2",
                "midia": (io.BytesIO(_png_bytes("#047857")), "v2.png"),
            },
            content_type="multipart/form-data",
            headers=self.post_hdrs,
        )
        self.assertEqual(r_add.status_code, 303)
        det2 = c_ed.get(f"/api/anuncios/{camp_id}", headers=self.hdrs).get_json()
        self.assertEqual(det2["revisao"]["numero"], 2)
        self.assertEqual(len(det2["variantes"]), 2)

        vid_rm = det2["variantes"][0]["id"]
        r_rm = c_ed.post(
            f"/anuncios/{camp_id}/variantes/{vid_rm}/remover",
            data={"csrf_token": csrf_ed},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_rm.status_code, 303)
        det3 = c_ed.get(f"/api/anuncios/{camp_id}", headers=self.hdrs).get_json()
        self.assertEqual(det3["revisao"]["numero"], 3)
        self.assertEqual(len(det3["variantes"]), 1)

        # Integração direta com o contrato real de app.meta_ads_api.MetaAdsAPI via transport injetável (zero rede!)
        sess_all = self._sessao("aprov_all", "SenhaAprovAll!2026")
        chamadas_reais: list[tuple[str, str]] = []

        def fake_http_meta_real(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
            chamadas_reais.append((method, url))
            assert headers.get("Authorization") == f"Bearer {self.write_token}"
            if method == "GET" and f"/{self.act_central}" in url and "/campaigns" not in url:
                return HttpRespConector(
                    200,
                    json.dumps(
                        {
                            "id": self.act_central,
                            "account_status": 1,
                            "currency": "BRL",
                            "timezone_name": "America/Sao_Paulo",
                        }
                    ).encode("utf-8"),
                    {},
                )
            if method == "POST" and f"/{self.act_central}/campaigns" in url:
                self.assertEqual(json.loads(body)["execution_options"], ["validate_only"])
                return HttpRespConector(200, json.dumps({"success": True}).encode("utf-8"), {})
            return HttpRespConector(400, json.dumps({"error": {"message": "rota inesperada"}}).encode("utf-8"), {})

        res_real = executar_teste_credencial_escrita(
            self.cfg,
            sess_all,
            marca_dona_slug="holding-central",
            conta_id=self.act_central,
            api_factory=None,
            transport=fake_http_meta_real,
            clock=self.clock,
        )
        self.assertTrue(res_real["ok"])
        self.assertEqual(res_real["moeda"], "BRL")
        self.assertEqual([m for m,_ in chamadas_reais], ["GET","GET","POST"])
        self.assertTrue(chamadas_reais[-1][1].endswith("/campaigns"))


if __name__ == "__main__":
    unittest.main()
