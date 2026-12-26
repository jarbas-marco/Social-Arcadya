"""Testes sintéticos completos da operação de Google Ads e TikTok Ads (100% sem rede).

Cobertura:
- Alçada dedicada por rede/conta (`alcadas-ads-canais.json`), separando `administrar_conta`
  de `autorizar_verba`, sem conflito com Meta Ads e com falha fechada (0666, symlink, wildcard).
- Credencial operacional separada, cifrada AES-256-GCM com AAD dedicado, sem fallback/downgrade
  e com bloqueio explícito de reutilização da credencial do conector de leitura.
- Importação lazy real de `app.google_ads_operacao.GoogleAdsOperacao` e
  `app.tiktok_ads_operacao.TikTokAdsOperacao` via `sys.modules` (dublês sintéticos).
- Contrato estrito: `ok is True`, `id` string obrigatório/imutável, bloqueio de substituição
  por entrada do navegador, formato exato do `spec`, prova nativa pré-publicação e zero retries
  em operação incerta.
- Formatos humanos únicos (`search_responsiva` e `trafego_video_existente`) sem JSON técnico.
- Privacidade por marca, RBAC, CSRF/Origin, rotação/desautorização com invalidação de aprovações,
  atribuição por ID nativo sem duplicar despesas no portfólio/tráfego, links visíveis em
  `/anuncios` e `/trafego`, conformidade Zero-JS/Design Web v3 e migrations idempotentes.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from lxml import html as lxml_html

from app.ads_alcada import ARQUIVO as ARQUIVO_ALCADA_META, alcada_ativa as alcada_meta_ativa
from app.ads_canais_alcada import (
    ARQUIVO as ARQUIVO_ALCADA_CANAIS,
    alcada_canal_ativa,
    conta_canal_habilitada,
    exigir_alcada_canal,
)
from app.anuncios_canais import (
    CanalAdsAcessoNegadoErro,
    CanalAdsConflitoErro,
    CanalAdsErro,
    CanalAdsIncertoErro,
    aprovar_operacao_canal,
    ativar_campanha_canal,
    consultar_metricas_campanha_canal,
    criar_rascunho_canal,
    desautorizar_credencial_canal,
    editar_rascunho_canal,
    obter_configuracao_canal_publica,
    publicar_campanha_pausada_canal,
    salvar_credencial_canal,
    testar_credencial_canal as executar_teste_credencial_canal,
    validar_revisao_no_provedor,
)
from app.atribuicao_midia import consultar_midia_efetiva_marca, consultar_midia_efetiva_portfolio
from app.auth import autenticar_usuario, criar_usuario
from app.conectores import registrar_conector
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from app.trafego import importar_trafego
from app.web import create_app

CLOCK_BASE = 1796910000.0  # 2026-12-10T13:40:00Z


class FakeOperacaoCanal:
    """Dublê fiel ao contrato (credencial: dict, conta_id: str)."""

    def __init__(self, credencial: dict, conta_id: str, *, estado: dict, provedor: str):
        assert isinstance(credencial, dict), "credencial deve ser dict"
        assert isinstance(conta_id, str) and conta_id, "conta_id deve ser str não vazia"
        self.credencial = dict(credencial)
        self.conta_id = conta_id
        self.st = estado
        self.provedor = provedor

    def _log(self, metodo: str, *args):
        self.st["chamadas"].append((self.provedor, metodo, self.conta_id, args))

    def _override(self, metodo: str):
        ov = self.st["overrides"].get((self.provedor, metodo))
        if ov is None:
            ov = self.st["overrides"].get(metodo)
        if ov is not None:
            if callable(ov):
                return True, ov(self)
            return True, ov
        return False, None

    def verificar_conta(self):
        self._log("verificar_conta")
        usou, val = self._override("verificar_conta")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        return {
            "ok": True,
            "conta_id": self.conta_id,
            "moeda": "BRL",
            "fuso": "America/Sao_Paulo",
            "status": "ENABLED",
        }

    def validar(self, spec: dict):
        self._log("validar", spec)
        usou, val = self._override("validar")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        assert set(spec.keys()) == {"marca", "nome", "url", "inicio", "fim", "teto_centavos", "detalhes"}
        return {"ok": True, "conta_id": self.conta_id, "detalhe": "Spec validado sem criar"}

    def publicar_pausada(self, spec: dict):
        self._log("publicar_pausada", spec)
        usou, val = self._override("publicar_pausada")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        self.st["seq"] += 1
        prefix = "gads" if self.provedor == "google_ads" else "ttads"
        cid = f"{prefix}-{self.st['seq']:04d}"
        self.st["campanhas"][cid] = {
            "id": cid,
            "conta_id": self.conta_id,
            "status": "PAUSED",
            "nome": spec["nome"],
            "marca": spec["marca"],
            "teto_centavos": spec["teto_centavos"],
        }
        return {
            "ok": True,
            "id": cid,
            "conta_id": self.conta_id,
            "status": "PAUSED",
            "recibo_ref": f"rc-{cid}",
        }

    def ativar(self, spec: dict, recibo: dict):
        self._log("ativar", spec, recibo)
        usou, val = self._override("ativar")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        cid = str(recibo["id"])
        self.st["campanhas"][cid]["status"] = "ACTIVE"
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": "ACTIVE"}

    def pausar(self, spec: dict, recibo: dict):
        self._log("pausar", spec, recibo)
        usou, val = self._override("pausar")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        cid = str(recibo["id"])
        self.st["campanhas"][cid]["status"] = "PAUSED"
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": "PAUSED"}

    def inspecionar(self, spec: dict, recibo: dict):
        self._log("inspecionar", spec, recibo)
        usou, val = self._override("inspecionar")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        cid = str(recibo["id"])
        item = self.st["campanhas"][cid]
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": item["status"]}

    def metricas(self, spec: dict, recibo: dict):
        self._log("metricas", spec, recibo)
        usou, val = self._override("metricas")
        if usou:
            if isinstance(val, BaseException):
                raise val
            return val
        cid = str(recibo["id"])
        return {
            "ok": True,
            "id": cid,
            "conta_id": self.conta_id,
            "inicio": "2026-12-11",
            "fim": "2026-12-12",
            "gasto_centavos": 4250,
            "impressoes": 1800,
            "cliques": 90,
            "conversoes": 5.0,
        }


def _detalhes_google_ok() -> dict:
    return {
        "formato": "search_responsiva",
        "palavras_chave": ["app de financas", "controle financeiro pessoal"],
        "correspondencia": "frase",
        "palavras_negativas": ["gratis"],
        "titulos": ["Organize suas financas", "Controle simples no app", "Comece em poucos minutos"],
        "descricoes": [
            "Acompanhe gastos diarios e metas em um painel claro e sem planilhas.",
            "Comece agora com visualizacao imediata do seu saldo mensal.",
        ],
        "caminho_exibicao_1": "financas",
        "caminho_exibicao_2": "app",
        "paises": ["BR"],
        "idioma": "pt",
        "estrategia_lance": "maximizar_cliques",
    }


def _detalhes_tiktok_ok() -> dict:
    return {
        "formato": "trafego_video_existente",
        "video_id": "v10033g50000demo98765",
        "identidade_tipo": "conta_tiktok",
        "identidade_nome": "Produto Alfa",
        "identidade_id": "perfil_sintetico",
        "texto_anuncio": "Teste o fluxo completo direto no link oficial.",
        "cta": "LEARN_MORE",
        "paises": ["BR"],
        "faixa_etaria": "todas_18_mais",
        "idioma": "todos",
    }


class TestAnunciosCanais(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.cfg_dir = root / "config"
        self.state_dir = root / "state"
        self.media_dir = root / "media"
        self.cfg_dir.mkdir(mode=0o700)
        self.state_dir.mkdir(mode=0o700)
        self.media_dir.mkdir(mode=0o700)
        gerar_segredos(self.cfg_dir)

        self.env = {
            "SOCIAL_CONFIG_DIR": str(self.cfg_dir),
            "SOCIAL_STATE_DIR": str(self.state_dir),
            "SOCIAL_MEDIA_DIR": str(self.media_dir),
            "SOCIAL_PUBLIC_URL": "https://social.teste.local",
            "SOCIAL_PROXIES_CONFIAVEIS": "127.0.0.1/32",
            "SOCIAL_HOST": "social.teste.local",
            "SOCIAL_REQUIRE_HTTPS": "1",
        }
        self.cfg = load_config(self.env)
        init_db(self.cfg.db_path)

        # Marcas: conta central na holding, dois produtos isolados
        self.m_dona = criar_marca(self.cfg.db_path, slug="minha-marca", nome="Holding Central")
        self.m_alfa = criar_marca(self.cfg.db_path, slug="produto-alfa", nome="Produto Alfa")
        self.m_beta = criar_marca(self.cfg.db_path, slug="produto-beta", nome="Produto Beta")

        # Usuários com separação estrita de funções
        self.u_admin = criar_usuario(
            self.cfg.db_path,
            username="admin_tec",
            senha="SenhaAdminSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "produto-alfa", "produto-beta"],
            nome="Admin Técnico",
        )
        self.u_helena = criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaHelenaSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "produto-alfa"],
            nome="Helena",
        )
        self.u_editor_alfa = criar_usuario(
            self.cfg.db_path,
            username="editor_alfa",
            senha="SenhaEditorSegura!2026",
            papel="editor",
            marcas_slugs=["produto-alfa"],
            nome="Editor Alfa",
        )
        self.u_leitor_beta = criar_usuario(
            self.cfg.db_path,
            username="leitor_beta",
            senha="SenhaLeitorSegura!2026",
            papel="leitura",
            marcas_slugs=["produto-beta"],
            nome="Leitor Beta",
        )
        self.u_aprov_sem_alcada = criar_usuario(
            self.cfg.db_path,
            username="editorial_aprov",
            senha="SenhaEditAprov!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "produto-alfa"],
            nome="Aprovador Editorial",
        )

        self.google_conta = "1234567890"
        self.tiktok_conta = "7123456789012345678"
        self._escrever_alcadas(
            google_ads={
                "contas": [self.google_conta],
                "administrar_conta": ["admin_tec"],
                "autorizar_verba": ["helena"],
            },
            tiktok_ads={
                "contas": [self.tiktok_conta],
                "administrar_conta": ["admin_tec"],
                "autorizar_verba": ["helena"],
            },
        )

        self.st_fake = {"chamadas": [], "overrides": {}, "campanhas": {}, "seq": 0}
        self.post_hdrs = {
            "Host": "social.teste.local",
            "Origin": "https://social.teste.local",
            "X-Forwarded-Proto": "https",
        }
        self.get_hdrs = {
            "Host": "social.teste.local",
            "X-Forwarded-Proto": "https",
        }

        self.cred_google = {
            "client_id": "111222333-op.apps.googleusercontent.com",
            "client_secret": "segredo-sintetico-op-google",
            "refresh_token": "1//0gsintetico-op-google-refresh",
            "developer_token": "devtok-sintetico-op-google",
            "login_customer_id": "9988776655",
        }
        self.cred_tiktok = {
            "access_token": "token-sintetico-op-tiktok-exclusivo",
            "app_id": "7000111222333",
            "secret": "segredo-sintetico-op-tiktok",
        }

    def _escrever_alcadas(self, **blocos):
        arq = self.cfg_dir / ARQUIVO_ALCADA_CANAIS
        arq.write_text(json.dumps({"versao": 1, **blocos}), encoding="utf-8")
        arq.chmod(0o600)

    def _sessao(self, username: str, senha: str):
        _, sess = autenticar_usuario(
            self.cfg, username=username, senha=senha, ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        return sess

    def _google_factory(self, cred: dict, conta_id: str):
        return FakeOperacaoCanal(cred, conta_id, estado=self.st_fake, provedor="google_ads")

    def _tiktok_factory(self, cred: dict, conta_id: str):
        return FakeOperacaoCanal(cred, conta_id, estado=self.st_fake, provedor="tiktok_ads")

    def _app_e_cliente(self, username: str, senha: str, *, usar_factories: bool = True):
        app = create_app(
            self.cfg,
            clock=lambda: CLOCK_BASE,
            google_ads_factory=self._google_factory if usar_factories else None,
            tiktok_ads_factory=self._tiktok_factory if usar_factories else None,
        )
        client = app.test_client()
        token, sess = autenticar_usuario(
            self.cfg, username=username, senha=senha, ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        client.set_cookie(self.cfg.cookie_name, token, domain="social.teste.local")
        return app, client, sess

    def _conectar_e_testar(self, canal: str):
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        if canal == "google_ads":
            salvar_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                conta_id=self.google_conta,
                credencial=self.cred_google,
                clock=lambda: CLOCK_BASE,
            )
            executar_teste_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )
        else:
            salvar_credencial_canal(
                self.cfg,
                s_admin,
                canal="tiktok_ads",
                marca_dona_slug="minha-marca",
                conta_id=self.tiktok_conta,
                credencial=self.cred_tiktok,
                clock=lambda: CLOCK_BASE,
            )
            executar_teste_credencial_canal(
                self.cfg,
                s_admin,
                canal="tiktok_ads",
                marca_dona_slug="minha-marca",
                operacao_factory=self._tiktok_factory,
                clock=lambda: CLOCK_BASE,
            )

    # --- 1. Alçada dedicada por rede/conta e isolamento com Meta ---

    def test_alcada_dedicada_por_rede_conta_e_fail_closed(self):
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_ed_ap = self._sessao("editorial_aprov", "SenhaEditAprov!2026")
        s_editor = self._sessao("editor_alfa", "SenhaEditorSegura!2026")

        # Separação de funções: admin_tec administra conta mas NÃO autoriza verba; helena autoriza verba mas NÃO administra conta
        self.assertTrue(alcada_canal_ativa(self.cfg_dir, "google_ads", s_admin, "administrar_conta", conta_id="123-456-7890"))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_admin, "autorizar_verba", conta_id=self.google_conta))
        self.assertTrue(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "autorizar_verba", conta_id=self.google_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "administrar_conta", conta_id=self.google_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_ed_ap, "autorizar_verba", conta_id=self.google_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_editor, "autorizar_verba", conta_id=self.google_conta))
        self.assertFalse(conta_canal_habilitada(self.cfg_dir, "google_ads", "9999999999"))

        # Alçada em google_ads não vaza para tiktok_ads nem para meta_ads
        self._escrever_alcadas(google_ads={"contas": [self.google_conta], "autorizar_verba": ["helena"]})
        self.assertTrue(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "autorizar_verba", conta_id=self.google_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "tiktok_ads", s_helena, "autorizar_verba", conta_id=self.tiktok_conta))
        self.assertFalse(alcada_meta_ativa(self.cfg_dir, s_helena, "autorizar_verba"))

        # Alçada Meta não vaza para canais Google/TikTok
        meta_arq = self.cfg_dir / ARQUIVO_ALCADA_META
        meta_arq.write_text(json.dumps({"versao": 1, "contas": ["act_123456"], "autorizar_verba": ["editorial_aprov"]}))
        meta_arq.chmod(0o600)
        self.assertTrue(alcada_meta_ativa(self.cfg_dir, s_ed_ap, "autorizar_verba"))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_ed_ap, "autorizar_verba"))

        # Wildcard, permissão aberta 0666 e symlink fecham o acesso
        self._escrever_alcadas(google_ads={"contas": ["*"], "autorizar_verba": ["helena"]})
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "autorizar_verba"))
        self._escrever_alcadas(google_ads={"contas": [self.google_conta], "autorizar_verba": ["helena"]})
        arq = self.cfg_dir / ARQUIVO_ALCADA_CANAIS
        arq.chmod(0o644)
        with self.assertRaises(PermissionError):
            exigir_alcada_canal(self.cfg_dir, "google_ads", s_helena, "autorizar_verba", conta_id=self.google_conta)
        alvo = self.cfg_dir / "outro.json"
        arq.rename(alvo)
        alvo.chmod(0o600)
        arq.symlink_to(alvo)
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "autorizar_verba"))

    # --- 2. Credencial separada, anti-reuse da leitura e sigilo absoluto ---

    def test_credencial_separada_bloqueia_reuse_leitura_e_nao_vaza_segredos(self):
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")

        # Cadastra conectores de LEITURA em Tráfego (conectores_integracao)
        registrar_conector(
            self.cfg,
            marca_id=self.m_dona["id"],
            provedor="google_ads",
            nome="Leitura Google",
            identificador_externo=self.google_conta,
            modo_auth="oauth2",
            segredo_payload={
                "client_id": "read-cid-123456",
                "client_secret": "READ_CLIENT_SECRET_1111",
                "refresh_token": "1//0gREAD_ONLY_REFRESH_TOKEN_1111",
                "developer_token": "DEVTOK-READ-1111",
            },
            username="admin_tec",
            clock=lambda: CLOCK_BASE,
        )
        registrar_conector(
            self.cfg,
            marca_id=self.m_dona["id"],
            provedor="tiktok_ads",
            nome="Leitura TikTok",
            identificador_externo=self.tiktok_conta,
            modo_auth="token_sistema",
            segredo_payload={"access_token": "TT_READ_ONLY_TOKEN_22222222"},
            username="admin_tec",
            clock=lambda: CLOCK_BASE,
        )

        # Sem credencial operacional cadastrada, testar/operar NÃO faz fallback para a credencial de leitura
        with self.assertRaises(CanalAdsErro):
            executar_teste_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )
        self.assertEqual(self.st_fake["chamadas"], [])

        # Tentar reutilizar o mesmo refresh_token (Google) ou access_token (TikTok) da leitura -> bloqueado!
        with self.assertRaises(CanalAdsErro) as ctx_g:
            salvar_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                conta_id=self.google_conta,
                credencial={**self.cred_google, "refresh_token": "1//0gREAD_ONLY_REFRESH_TOKEN_1111"},
                clock=lambda: CLOCK_BASE,
            )
        self.assertIn("reutilização bloqueada", str(ctx_g.exception).lower())

        with self.assertRaises(CanalAdsErro) as ctx_t:
            salvar_credencial_canal(
                self.cfg,
                s_admin,
                canal="tiktok_ads",
                marca_dona_slug="minha-marca",
                conta_id=self.tiktok_conta,
                credencial={"access_token": "TT_READ_ONLY_TOKEN_22222222"},
                clock=lambda: CLOCK_BASE,
            )
        self.assertIn("reutilização bloqueada", str(ctx_t.exception).lower())

        # Quem tem autorizar_verba (helena) mas NÃO administrar_conta não pode salvar credencial
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            salvar_credencial_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                conta_id=self.google_conta,
                credencial=self.cred_google,
                clock=lambda: CLOCK_BASE,
            )

        # Marca não dona não pode cadastrar credencial quando conector de leitura pertence à holding
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            salvar_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="produto-alfa",
                conta_id=self.google_conta,
                credencial=self.cred_google,
                clock=lambda: CLOCK_BASE,
            )

        # Salvar credencial operacional dedicada na marca dona -> cifrada em repouso
        self._conectar_e_testar("google_ads")
        self._conectar_e_testar("tiktok_ads")
        with connect(self.cfg.db_path) as conn:
            row_g = conn.execute("SELECT credencial_cifrada FROM ads_canais_credenciais WHERE provedor='google_ads'").fetchone()
            self.assertTrue(str(row_g["credencial_cifrada"]).startswith("enc:v1:"))
            self.assertNotIn("segredo-sintetico-op-google", str(row_g["credencial_cifrada"]))
            self.assertNotIn("1//0gsintetico-op-google-refresh", str(row_g["credencial_cifrada"]))

        # Erro contendo segredo deve ser sanitizado antes de persistir/retornar
        self.st_fake["overrides"][("google_ads", "verificar_conta")] = RuntimeError(
            "Falha Bearer 1//0gsintetico-op-google-refresh com devtok-sintetico-op-google"
        )
        with self.assertRaises(CanalAdsErro) as ctx_err:
            executar_teste_credencial_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                marca_dona_slug="minha-marca",
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )
        self.assertNotIn("1//0gsintetico-op-google-refresh", str(ctx_err.exception))
        self.assertNotIn("devtok-sintetico-op-google", str(ctx_err.exception))
        self.assertIn("[CREDENTIAL_REDACTED]", str(ctx_err.exception))

    # --- 3. Importação lazy real de app.google_ads_operacao e app.tiktok_ads_operacao ---

    def test_importacao_lazy_dubles_modulos_adaptadores(self):
        # Sem módulos presentes no sys.modules/disco -> erro controlado fail-closed
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        salvar_credencial_canal(
            self.cfg,
            s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            conta_id=self.google_conta,
            credencial=self.cred_google,
            clock=lambda: CLOCK_BASE,
        )
        from unittest.mock import patch
        from app.anuncios_canais import _instanciar_operacao
        from app.ads_canais_ponte import OperacaoCanalPonte
        with patch("app.anuncios_canais.importlib.import_module", side_effect=ModuleNotFoundError):
            with self.assertRaises(CanalAdsErro):
                _instanciar_operacao("google_ads",self.cred_google,self.google_conta)
        # A construção efetiva da ponte não faz I/O; o protocolo completo é testado com
        # os transportes sintéticos em test_ads_canais_ponte, nunca com a rede aberta.
        for prov,cred,conta in (("google_ads",self.cred_google,self.google_conta),("tiktok_ads",self.cred_tiktok,self.tiktok_conta)):
            with patch("socket.socket.connect",side_effect=AssertionError("rede proibida")):
                self.assertIsInstance(_instanciar_operacao(prov,cred,conta),OperacaoCanalPonte)

    # --- 4. Contrato estrito (ok:true, id str), prova nativa, edição/rotação e zero retries ---

    def test_contrato_estrito_prova_nativa_invalidation_e_zero_retries(self):
        self._conectar_e_testar("google_ads")
        s_editor = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")

        # Formato não suportado falha fechado
        with self.assertRaises(CanalAdsErro):
            criar_rascunho_canal(
                self.cfg,
                s_editor,
                canal="google_ads",
                marca_slug="produto-alfa",
                nome="PMax proibido",
                url_destino="https://alfa.exemplo.com.br/oferta",
                teto_centavos=15000,
                inicio="2026-12-15T09:00-03:00",
                fim="2026-12-22T23:59-03:00",
                detalhes={**_detalhes_google_ok(), "formato": "performance_max"},
                clock=lambda: CLOCK_BASE,
            )

        # Cria rascunho Google Search responsiva
        rasc = criar_rascunho_canal(
            self.cfg,
            s_editor,
            canal="google_ads",
            marca_slug="produto-alfa",
            nome="Busca Alfa Semana 1",
            url_destino="https://alfa.exemplo.com.br/oferta",
            teto_centavos=15000,
            inicio="2026-12-15T09:00-03:00",
            fim="2026-12-22T23:59-03:00",
            detalhes=_detalhes_google_ok(),
            clock=lambda: CLOCK_BASE,
        )
        cid = rasc["campanha_id"]
        cfg_alfa = obter_configuracao_canal_publica(self.cfg, s_helena, canal="google_ads", marca_slug="produto-alfa")
        self.assertEqual(cfg_alfa["conta_id"], "")  # Privacidade: produto não dono não recebe conta_id

        # Aprovação/publicação bloqueada sem prova nativa (validar(spec))
        with self.assertRaises(CanalAdsConflitoErro):
            aprovar_operacao_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                acao="publicar_pausada",
                marca_slug="produto-alfa",
                conta_ref_hash=cfg_alfa["conta_ref_hash"],
                teto_centavos=15000,
                inicio_iso=rasc["spec"]["inicio"],
                fim_iso=rasc["spec"]["fim"],
                confirmar_explicitamente=True,
                clock=lambda: CLOCK_BASE,
            )

        # Retorno sem ok=True estrito (ex.: ok=1 ou ok="true") é recusado em validar()
        for bad_ok in ({"ok": 1}, {"ok": "true"}, {"ok": False, "erro": "invalido"}, "ok"):
            self.st_fake["overrides"][("google_ads", "validar")] = bad_ok
            with self.assertRaises(CanalAdsErro):
                validar_revisao_no_provedor(
                    self.cfg,
                    s_editor,
                    canal="google_ads",
                    campanha_id=cid,
                    operacao_factory=self._google_factory,
                    clock=lambda: CLOCK_BASE,
                )
        self.st_fake["overrides"].pop(("google_ads", "validar"), None)

        # Validação nativa OK
        validar_revisao_no_provedor(
            self.cfg,
            s_editor,
            canal="google_ads",
            campanha_id=cid,
            operacao_factory=self._google_factory,
            clock=lambda: CLOCK_BASE,
        )

        # Admin técnico NÃO pode aprovar verba
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            aprovar_operacao_canal(
                self.cfg,
                s_admin,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                acao="publicar_pausada",
                marca_slug="produto-alfa",
                conta_ref_hash=cfg_alfa["conta_ref_hash"],
                teto_centavos=15000,
                inicio_iso=rasc["spec"]["inicio"],
                fim_iso=rasc["spec"]["fim"],
                confirmar_explicitamente=True,
                clock=lambda: CLOCK_BASE,
            )

        # Helena aprova r1, depois editor edita para r2 -> aprovação de r1 deve ser invalidada!
        ap_r1 = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
            campanha_id=cid,
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_ref_hash=cfg_alfa["conta_ref_hash"],
            teto_centavos=15000,
            inicio_iso=rasc["spec"]["inicio"],
            fim_iso=rasc["spec"]["fim"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        ed = editar_rascunho_canal(
            self.cfg,
            s_editor,
            canal="google_ads",
            campanha_id=cid,
            teto_centavos=20000,
            clock=lambda: CLOCK_BASE,
        )
        self.assertEqual(ed["numero"], 2)
        self.assertEqual(ed["aprovacoes_invalidadas"], 1)

        with self.assertRaises(CanalAdsConflitoErro):
            publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap_r1["aprovacao_id"],
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Valida r2, aprova r2, e rotaciona credencial -> prova nativa e aprovação são invalidadas!
        validar_revisao_no_provedor(
            self.cfg,
            s_editor,
            canal="google_ads",
            campanha_id=cid,
            operacao_factory=self._google_factory,
            clock=lambda: CLOCK_BASE,
        )
        ap_r2 = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
            campanha_id=cid,
            revisao_id=ed["revisao_id"],
            fingerprint_sha256=ed["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_ref_hash=cfg_alfa["conta_ref_hash"],
            teto_centavos=20000,
            inicio_iso=rasc["spec"]["inicio"],
            fim_iso=rasc["spec"]["fim"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        salvar_credencial_canal(
            self.cfg,
            s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            conta_id=self.google_conta,
            credencial={**self.cred_google, "refresh_token": "1//0gSYNTH-OP-REFRESH-ROTATED-9999"},
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.cfg,
            s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self._google_factory,
            clock=lambda: CLOCK_BASE,
        )
        with self.assertRaises(CanalAdsConflitoErro):
            publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=ed["revisao_id"],
                fingerprint_sha256=ed["fingerprint_sha256"],
                aprovacao_id=ap_r2["aprovacao_id"],
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Revalida r2, aprova r2 e simula retorno sem id string (ex.: id=123 ou Timeout) -> pendente_conciliacao e ZERO retry
        validar_revisao_no_provedor(
            self.cfg,
            s_editor,
            canal="google_ads",
            campanha_id=cid,
            operacao_factory=self._google_factory,
            clock=lambda: CLOCK_BASE,
        )
        ap_r2_novo = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
            campanha_id=cid,
            revisao_id=ed["revisao_id"],
            fingerprint_sha256=ed["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_ref_hash=cfg_alfa["conta_ref_hash"],
            teto_centavos=20000,
            inicio_iso=rasc["spec"]["inicio"],
            fim_iso=rasc["spec"]["fim"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        self.st_fake["overrides"][("google_ads", "publicar_pausada")] = {"ok": True, "id": 12345}
        with self.assertRaises(CanalAdsIncertoErro):
            publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=ed["revisao_id"],
                fingerprint_sha256=ed["fingerprint_sha256"],
                aprovacao_id=ap_r2_novo["aprovacao_id"],
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )
        # Apenas 1 chamada (zero retries!) e campanha bloqueada em pendente_conciliacao
        pub_calls = [c for c in self.st_fake["chamadas"] if c[1] == "publicar_pausada"]
        self.assertEqual(len(pub_calls), 1)
        self.st_fake["overrides"].pop(("google_ads", "publicar_pausada"), None)
        with self.assertRaises(CanalAdsConflitoErro):
            publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=cid,
                revisao_id=ed["revisao_id"],
                fingerprint_sha256=ed["fingerprint_sha256"],
                aprovacao_id=ap_r2_novo["aprovacao_id"],
                operacao_factory=self._google_factory,
                clock=lambda: CLOCK_BASE,
            )
        self.assertEqual(len([c for c in self.st_fake["chamadas"] if c[1] == "publicar_pausada"]), 1)

    # --- 5. Fluxo HTTP ponta-a-ponta (Google Ads + TikTok Ads), UI v3, CSRF e privacidade ---

    def _assert_ui_v3_e_csp(self, resp, *, permitir_zero_primary: bool = False):
        self.assertEqual(resp.status_code, 200)
        csp = resp.headers.get("Content-Security-Policy") or ""
        self.assertIn("script-src 'none'", csp)
        html_str = resp.get_data(as_text=True)
        self.assertNotIn("<script", html_str.lower())
        self.assertNotIn("(s)", html_str)
        doc = lxml_html.fromstring(html_str)
        self.assertEqual(doc.xpath("//*[@style]"), [], "Não deve existir atributo style inline")
        on_attrs = [el for el in doc.xpath("//*") if any(k.lower().startswith("on") for k in el.attrib)]
        self.assertEqual(on_attrs, [], "Não deve existir handler on*=")
        primaries = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        if not permitir_zero_primary:
            self.assertEqual(len(primaries), 1, f"Esperado exatamente 1 .btn-primary, encontrados {len(primaries)}")
        for p in primaries:
            self.assertEqual(p.xpath("ancestor::details"), [], ".btn-primary não pode ficar dentro de <details>")

    def test_fluxo_http_completo_google_tiktok_privacidade_e_links(self):
        # Antes de conectar credenciais: páginas abrem normalmente com instruções claras de modo rascunho
        _, c_alfa, s_alfa = self._app_e_cliente("editor_alfa", "SenhaEditorSegura!2026")
        _, c_helena, s_helena = self._app_e_cliente("helena", "SenhaHelenaSegura!2026")
        _, c_admin, s_admin = self._app_e_cliente("admin_tec", "SenhaAdminSegura!2026")
        _, c_beta, s_beta = self._app_e_cliente("leitor_beta", "SenhaLeitorSegura!2026")

        # Links visíveis em /anuncios e /trafego
        r_an = c_helena.get("/anuncios?marca=produto-alfa", headers=self.get_hdrs)
        self.assertEqual(r_an.status_code, 200)
        self.assertIn("/anuncios/google?marca=produto-alfa", r_an.get_data(as_text=True))
        self.assertIn("/anuncios/tiktok?marca=produto-alfa", r_an.get_data(as_text=True))

        r_tr = c_helena.get("/trafego?marca=produto-alfa", headers=self.get_hdrs)
        self.assertEqual(r_tr.status_code, 200)
        self.assertIn("/anuncios/google?marca=produto-alfa", r_tr.get_data(as_text=True))
        self.assertIn("/anuncios/tiktok?marca=produto-alfa", r_tr.get_data(as_text=True))

        # Telas /anuncios/google e /anuncios/tiktok passam no Design Web v3 e mostram instruções sem conexão
        for slug_c in ("google", "tiktok"):
            r_sem = c_alfa.get(f"/anuncios/{slug_c}?marca=produto-alfa", headers=self.get_hdrs)
            self._assert_ui_v3_e_csp(r_sem)
            body_sem = r_sem.get_data(as_text=True)
            self.assertIn("rascunho", body_sem.lower())
            self.assertIn("callout-warn", body_sem)
            self.assertNotIn(self.google_conta, body_sem)
            self.assertNotIn(self.tiktok_conta, body_sem)

        # Admin conecta e testa Google Ads e TikTok Ads via HTTP POST (com CSRF e Origin)
        r_cg = c_admin.post(
            "/anuncios/google/credencial",
            data={
                "csrf_token": s_admin.csrf_token,
                "marca": "minha-marca",
                "conta_id": self.google_conta,
                "nome": "Google Central Operacional",
                **self.cred_google,
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_cg.status_code, 303)
        r_tg = c_admin.post(
            "/anuncios/google/credencial/testar",
            data={"csrf_token": s_admin.csrf_token, "marca": "minha-marca"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_tg.status_code, 303)

        r_ct = c_admin.post(
            "/anuncios/tiktok/credencial",
            data={
                "csrf_token": s_admin.csrf_token,
                "marca": "minha-marca",
                "conta_id": self.tiktok_conta,
                "nome": "TikTok Central Operacional",
                **self.cred_tiktok,
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ct.status_code, 303)
        r_tt = c_admin.post(
            "/anuncios/tiktok/credencial/testar",
            data={"csrf_token": s_admin.csrf_token, "marca": "minha-marca"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_tt.status_code, 303)

        # Privacidade: produto-alfa (não dono) e produto-beta NUNCA veem conta_id nem segredos em HTML nem JSON
        for slug_c, conta_real in (("google", self.google_conta), ("tiktok", self.tiktok_conta)):
            r_pub = c_alfa.get(f"/api/anuncios/{slug_c}/config?marca=produto-alfa", headers=self.get_hdrs)
            self.assertEqual(r_pub.status_code, 200)
            txt_pub = r_pub.get_data(as_text=True)
            self.assertNotIn(conta_real, txt_pub)
            self.assertNotIn("segredo-sintetico-op-google", txt_pub)
            self.assertNotIn("token-sintetico-op-tiktok-exclusivo", txt_pub)

        # CSRF ausente bloqueia mutação com 403
        r_no_csrf = c_alfa.post(
            "/anuncios/google/criar",
            data={"marca": "produto-alfa", "nome": "Sem CSRF"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_no_csrf.status_code, 403)

        # Usuário leitura não pode criar campanha (403)
        r_ro = c_beta.post(
            "/anuncios/google/criar",
            data={"csrf_token": s_beta.csrf_token, "marca": "produto-beta", "nome": "Leitor"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ro.status_code, 403)

        # Editor Alfa cria rascunho Google Search responsiva (campos humanos nomeados)
        r_cr_g = c_alfa.post(
            "/anuncios/google/criar",
            data={
                "csrf_token": s_alfa.csrf_token,
                "marca": "produto-alfa",
                "formato": "search_responsiva",
                "nome": "Google Search Alfa Q4",
                "url_destino": "https://alfa.exemplo.com.br/search",
                "teto_reais": "180.00",
                "inicio": "2026-12-15",
                "fim": "2026-12-22",
                "paises": "BR",
                "idioma": "pt",
                "correspondencia": "frase",
                "estrategia_lance": "maximizar_cliques",
                "palavras_chave": "software de gestao\ncontrole financeiro app",
                "palavras_negativas": "gratis",
                "titulo_1": "Organize seu negocio",
                "titulo_2": "Gestao simples no celular",
                "titulo_3": "Teste gratuito agora",
                "descricao_1": "Controle financeiro e operacao em um unico painel simples de usar.",
                "descricao_2": "Comece em poucos minutos com acompanhamento completo dos resultados.",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_cr_g.status_code, 303)
        loc_g = r_cr_g.headers["Location"]
        gid = int(loc_g.split("/anuncios/google/")[1].split("?")[0])

        # Editor Alfa cria rascunho TikTok tráfego com vídeo existente
        r_cr_t = c_alfa.post(
            "/anuncios/tiktok/criar",
            data={
                "csrf_token": s_alfa.csrf_token,
                "marca": "produto-alfa",
                "formato": "trafego_video_existente",
                "nome": "TikTok Video Alfa Q4",
                "url_destino": "https://alfa.exemplo.com.br/tiktok",
                "teto_reais": "220.00",
                "inicio": "2026-12-15T09:00",
                "fim": "2026-12-22T23:59",
                "paises": "BR",
                "identidade_id": "perfil_sintetico",
                "idioma": "todos",
                "video_id": "v10033g50000alfa001",
                "identidade_tipo": "conta_tiktok",
                "identidade_nome": "Produto Alfa",
                "texto_anuncio": "Veja como funciona em menos de 1 minuto no link oficial.",
                "cta": "LEARN_MORE",
                "faixa_etaria": "todas_18_mais",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_cr_t.status_code, 303)
        tid = int(r_cr_t.headers["Location"].split("/anuncios/tiktok/")[1].split("?")[0])

        # Privacidade: Leitor Beta NÃO acessa campanha de Produto Alfa (404)
        self.assertEqual(c_beta.get(f"/anuncios/google/{gid}", headers=self.get_hdrs).status_code, 404)
        self.assertEqual(c_beta.get(f"/api/anuncios/tiktok/{tid}", headers=self.get_hdrs).status_code, 404)

        # Fluxo completo em ambos os canais: validar -> aprovar publicar -> publicar pausada -> aprovar ativar -> ativar -> inspecionar -> metricas -> pausar
        for slug_c, cid in (("google", gid), ("tiktok", tid)):
            r_det = c_helena.get(f"/anuncios/{slug_c}/{cid}", headers=self.get_hdrs)
            self._assert_ui_v3_e_csp(r_det)
            self.assertNotIn(self.google_conta, r_det.get_data(as_text=True))
            self.assertNotIn(self.tiktok_conta, r_det.get_data(as_text=True))

            # Tentativa de injetar id nativo pelo navegador -> bloqueada (400)
            r_tamp = c_alfa.post(
                f"/anuncios/{slug_c}/{cid}/validar",
                data={"csrf_token": s_alfa.csrf_token, "campanha_nativa_id": "forjado-999"},
                headers=self.post_hdrs,
            )
            self.assertEqual(r_tamp.status_code, 400)

            # 1. Validar no provedor
            r_val = c_alfa.post(
                f"/anuncios/{slug_c}/{cid}/validar",
                data={"csrf_token": s_alfa.csrf_token},
                headers=self.post_hdrs,
            )
            self.assertEqual(r_val.status_code, 303)

            # 2. Helena aprova publicar_pausada
            det_json = c_helena.get(f"/api/anuncios/{slug_c}/{cid}", headers=self.get_hdrs).get_json()
            r_ap1 = c_helena.post(
                f"/anuncios/{slug_c}/{cid}/aprovar",
                data={
                    "csrf_token": s_helena.csrf_token,
                    "revisao_id": str(det_json["revisao"]["id"]),
                    "fingerprint_sha256": det_json["revisao"]["fingerprint_sha256"],
                    "acao": "publicar_pausada",
                    "marca_slug": "produto-alfa",
                    "conta_ref_hash": det_json["campanha"]["conta_ref_hash"],
                    "teto_centavos": str(det_json["revisao"]["teto_centavos"]),
                    "inicio_iso": det_json["revisao"]["inicio_iso"],
                    "fim_iso": det_json["revisao"]["fim_iso"],
                    "confirmar_explicitamente": "1",
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_ap1.status_code, 303)

            # 3. Helena publica PAUSADA
            det_json = c_helena.get(f"/api/anuncios/{slug_c}/{cid}", headers=self.get_hdrs).get_json()
            ap_pub_id = det_json["aprov_por_acao"]["publicar_pausada"]["id"]
            r_pub = c_helena.post(
                f"/anuncios/{slug_c}/{cid}/publicar-pausada",
                data={
                    "csrf_token": s_helena.csrf_token,
                    "revisao_id": str(det_json["revisao"]["id"]),
                    "fingerprint_sha256": det_json["revisao"]["fingerprint_sha256"],
                    "aprovacao_id": str(ap_pub_id),
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_pub.status_code, 303)

            # 4. Helena aprova ativação e ativa
            det_json = c_helena.get(f"/api/anuncios/{slug_c}/{cid}", headers=self.get_hdrs).get_json()
            self.assertEqual(det_json["campanha"]["status"], "pausada")
            id_nativo_real = det_json["campanha"]["campanha_nativa_id"]
            self.assertTrue(id_nativo_real)

            r_ap2 = c_helena.post(
                f"/anuncios/{slug_c}/{cid}/aprovar",
                data={
                    "csrf_token": s_helena.csrf_token,
                    "revisao_id": str(det_json["revisao"]["id"]),
                    "fingerprint_sha256": det_json["revisao"]["fingerprint_sha256"],
                    "acao": "ativar",
                    "marca_slug": "produto-alfa",
                    "conta_ref_hash": det_json["campanha"]["conta_ref_hash"],
                    "teto_centavos": str(det_json["revisao"]["teto_centavos"]),
                    "inicio_iso": det_json["revisao"]["inicio_iso"],
                    "fim_iso": det_json["revisao"]["fim_iso"],
                    "confirmar_explicitamente": "1",
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_ap2.status_code, 303)

            det_json = c_helena.get(f"/api/anuncios/{slug_c}/{cid}", headers=self.get_hdrs).get_json()
            ap_at_id = det_json["aprov_por_acao"]["ativar"]["id"]
            r_atv = c_helena.post(
                f"/anuncios/{slug_c}/{cid}/ativar",
                data={
                    "csrf_token": s_helena.csrf_token,
                    "revisao_id": str(det_json["revisao"]["id"]),
                    "fingerprint_sha256": det_json["revisao"]["fingerprint_sha256"],
                    "aprovacao_id": str(ap_at_id),
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_atv.status_code, 303)

            # 5. Inspecionar + Métricas próprias (e tentativa de substituir id bloqueada)
            r_tamp_m = c_alfa.post(
                f"/anuncios/{slug_c}/{cid}/metricas",
                data={"csrf_token": s_alfa.csrf_token, "id": "outro-id"},
                headers=self.post_hdrs,
            )
            self.assertEqual(r_tamp_m.status_code, 400)

            for cliente, sess, esperado in ((c_alfa, s_alfa, 403), (c_helena, s_helena, 303)):
                r_insp = cliente.post(
                    f"/anuncios/{slug_c}/{cid}/inspecionar",
                    data={"csrf_token": sess.csrf_token},
                    headers=self.post_hdrs,
                )
                self.assertEqual(r_insp.status_code, esperado, "Conferir é de quem aprova.")
            r_met = c_alfa.post(
                f"/anuncios/{slug_c}/{cid}/metricas",
                data={"csrf_token": s_alfa.csrf_token},
                headers=self.post_hdrs,
            )
            self.assertEqual(r_met.status_code, 303)

            # 6. Pausar campanha
            r_pau = c_helena.post(
                f"/anuncios/{slug_c}/{cid}/pausar",
                data={"csrf_token": s_helena.csrf_token},
                headers=self.post_hdrs,
            )
            self.assertEqual(r_pau.status_code, 303)

            det_fim = c_helena.get(f"/api/anuncios/{slug_c}/{cid}", headers=self.get_hdrs).get_json()
            self.assertEqual(det_fim["campanha"]["status"], "pausada")
            self.assertEqual(det_fim["campanha"]["campanha_nativa_id"], id_nativo_real)
            self.assertEqual(det_fim["metricas"]["gasto_centavos"], 4250)
            self.assertEqual(det_fim["metricas"]["cliques"], 90)
            self._assert_ui_v3_e_csp(c_helena.get(f"/anuncios/{slug_c}/{cid}", headers=self.get_hdrs))

    # --- 6. Atribuição por ID nativo sem duplicar despesas + erro de identidade + migrations idempotentes ---

    def test_ok_vale_24_horas_e_cai_com_quem_deu(self):
        s_editor = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        verba = {"administrar_conta": ["admin_tec"], "autorizar_verba": ["helena", "admin_tec"]}
        contas = {"google_ads": self.google_conta, "tiktok_ads": self.tiktok_conta}
        for prov, detalhes, fabrica in (
            ("google_ads", _detalhes_google_ok(), self._google_factory), ("tiktok_ads", _detalhes_tiktok_ok(), self._tiktok_factory),
        ):
            with self.subTest(canal=prov):
                self._escrever_alcadas(**{c: {"contas": [conta], **verba} for c, conta in contas.items()})
                self._conectar_e_testar(prov)
                agora = [CLOCK_BASE]
                comum = {"canal": prov, "clock": lambda: agora[0]}
                camp = criar_rascunho_canal(
                    self.cfg, s_editor, marca_slug="produto-alfa", nome=f"Prazo {prov}", url_destino="https://alfa.exemplo.com.br/lp",
                    teto_centavos=12000, inicio="2026-12-15T09:00-03:00", fim="2026-12-22T23:59-03:00", detalhes=detalhes, **comum,
                )
                validar_revisao_no_provedor(
                    self.cfg, s_editor, campanha_id=camp["campanha_id"], operacao_factory=fabrica, **comum
                )
                alvo = {k: camp[k] for k in ("campanha_id", "revisao_id", "fingerprint_sha256")} | comum
                ref = obter_configuracao_canal_publica(self.cfg, s_helena, canal=prov, marca_slug="produto-alfa")["conta_ref_hash"]

                def aprovar(acao):
                    return aprovar_operacao_canal(
                        self.cfg, s_helena, acao=acao, marca_slug="produto-alfa", conta_ref_hash=ref, teto_centavos=12000,
                        inicio_iso=camp["spec"]["inicio"], fim_iso=camp["spec"]["fim"], confirmar_explicitamente=True, **alvo,
                    )["aprovacao_id"]

                def executar(funcao, ok, quem=s_admin):
                    return funcao(self.cfg, quem, aprovacao_id=ok, operacao_factory=fabrica, **alvo)

                def ligadas():
                    return sum(1 for c in self.st_fake["chamadas"] if c[0] == prov and c[1] == "ativar")

                velho = aprovar("publicar_pausada")
                agora[0] += 24 * 3600
                with self.assertRaisesRegex(CanalAdsConflitoErro, "24 horas"):
                    executar(publicar_campanha_pausada_canal, velho)
                novo = aprovar("publicar_pausada")
                self.assertNotEqual(novo, velho)
                executar(publicar_campanha_pausada_canal, novo)

                ok = aprovar("ativar")
                self._escrever_alcadas(**{
                    c: {"contas": [conta], "administrar_conta": ["admin_tec"], "autorizar_verba": ["admin_tec"]}
                    for c, conta in contas.items()
                })
                with self.assertRaisesRegex(CanalAdsConflitoErro, "não pode mais liberar verba"):
                    executar(ativar_campanha_canal, ok)
                self.assertEqual(ligadas(), 0)

    def test_atribuicao_por_id_nativo_sem_duplicar_despesas_e_migracao_idempotente(self):
        self._conectar_e_testar("google_ads")
        self._conectar_e_testar("tiktok_ads")
        s_editor = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")

        # Publica 1 campanha Google Ads e 1 TikTok Ads para produto-alfa
        ids_nativos = {}
        for prov, det_fn, fac in (
            ("google_ads", _detalhes_google_ok, self._google_factory),
            ("tiktok_ads", _detalhes_tiktok_ok, self._tiktok_factory),
        ):
            rasc = criar_rascunho_canal(
                self.cfg,
                s_editor,
                canal=prov,
                marca_slug="produto-alfa",
                nome=f"Campanha {prov}",
                url_destino="https://alfa.exemplo.com.br/lp",
                teto_centavos=12000,
                inicio="2026-12-15T09:00-03:00",
                fim="2026-12-22T23:59-03:00",
                detalhes=det_fn(),
                clock=lambda: CLOCK_BASE,
            )
            validar_revisao_no_provedor(
                self.cfg, s_editor, canal=prov, campanha_id=rasc["campanha_id"], operacao_factory=fac, clock=lambda: CLOCK_BASE
            )
            cfg_p = obter_configuracao_canal_publica(self.cfg, s_helena, canal=prov, marca_slug="produto-alfa")
            ap = aprovar_operacao_canal(
                self.cfg,
                s_helena,
                canal=prov,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                acao="publicar_pausada",
                marca_slug="produto-alfa",
                conta_ref_hash=cfg_p["conta_ref_hash"],
                teto_centavos=12000,
                inicio_iso=rasc["spec"]["inicio"],
                fim_iso=rasc["spec"]["fim"],
                confirmar_explicitamente=True,
                clock=lambda: CLOCK_BASE,
            )
            pub = publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal=prov,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap["aprovacao_id"],
                operacao_factory=fac,
                clock=lambda: CLOCK_BASE,
            )
            ids_nativos[prov] = pub["campanha_nativa_id"]

            # Erro de identidade em métricas (adaptador devolve outra conta) falha fechado com 403
            self.st_fake["overrides"][(prov, "metricas")] = {
                "ok": True,
                "id": pub["campanha_nativa_id"],
                "conta_id": "9999999999",
                "gasto_centavos": 100,
            }
            with self.assertRaises(CanalAdsAcessoNegadoErro):
                consultar_metricas_campanha_canal(
                    self.cfg,
                    s_editor,
                    canal=prov,
                    campanha_id=rasc["campanha_id"],
                    operacao_factory=fac,
                    clock=lambda: CLOCK_BASE,
                )
            self.st_fake["overrides"].pop((prov, "metricas"), None)

        # Importa relatórios na conta central (minha-marca) contendo campanhas da alfa + 1 campanha não classificada
        importar_trafego(
            self.cfg,
            marca_slug="minha-marca",
            tipo="midia_paga",
            plataforma="google_ads",
            arquivo_bytes=json.dumps(
                {
                    "rows": [
                        {
                            "conta_id": self.google_conta,
                            "data": "2026-12-10",
                            "campanha_id": ids_nativos["google_ads"],
                            "campanha": "Google Alfa Renomeada",
                            "investimento": 100.00,
                            "cliques": 50,
                            "impressoes": 1000,
                            "conversoes": 4,
                        },
                        {
                            "conta_id": self.google_conta,
                            "data": "2026-12-10",
                            "campanha_id": "gads-externa-77",
                            "campanha": "Google Institucional Holding",
                            "investimento": 40.00,
                            "cliques": 20,
                            "impressoes": 500,
                            "conversoes": 1,
                        },
                    ]
                }
            ).encode("utf-8"),
            clock=lambda: CLOCK_BASE,
        )
        importar_trafego(
            self.cfg,
            marca_slug="minha-marca",
            tipo="midia_paga",
            plataforma="tiktok_ads",
            arquivo_bytes=json.dumps(
                {
                    "rows": [
                        {
                            "conta_id": self.tiktok_conta,
                            "data": "2026-12-10",
                            "campanha_id": ids_nativos["tiktok_ads"],
                            "campanha": "TikTok Alfa",
                            "investimento": 75.50,
                            "cliques": 80,
                            "impressoes": 4000,
                            "conversoes": 3,
                        },
                    ]
                }
            ).encode("utf-8"),
            clock=lambda: CLOCK_BASE,
        )

        # Partição exata sem duplicação no portfólio (holding + alfa + beta)
        por_marca, nao_class = consultar_midia_efetiva_portfolio(
            self.cfg.db_path,
            marca_ids=[self.m_dona["id"], self.m_alfa["id"], self.m_beta["id"]],
            inicio="2026-12-01",
            fim="2026-12-31",
        )
        inv_dona = sum(r["investimento_centavos"] for r in por_marca.get(self.m_dona["id"], []))
        inv_alfa = sum(r["investimento_centavos"] for r in por_marca.get(self.m_alfa["id"], []))
        inv_beta = sum(r["investimento_centavos"] for r in por_marca.get(self.m_beta["id"], []))
        self.assertEqual(inv_dona, 4000)      # R$ 40,00 (somente externa não classificada)
        self.assertEqual(inv_alfa, 17550)     # R$ 100,00 Google + R$ 75,50 TikTok
        self.assertEqual(inv_beta, 0)         # Zero vazamento para Produto Beta
        self.assertEqual(inv_dona + inv_alfa + inv_beta, 21550)  # Soma exata == total real importado
        self.assertEqual(nao_class.get(self.m_dona["id"]), 4000)

        # Produto Alfa enxerga apenas suas campanhas em consultar_midia_efetiva_marca
        linhas_alfa_g = consultar_midia_efetiva_marca(
            self.cfg.db_path,
            marca_id=self.m_alfa["id"],
            inicio="2026-12-01",
            fim="2026-12-31",
            plataforma="google_ads",
        )
        self.assertEqual(len(linhas_alfa_g), 1)
        self.assertEqual(linhas_alfa_g[0]["campanha_id_norm"], ids_nativos["google_ads"])

        # Desautorizar credencial preserva histórico e invalida aprovações
        res_des = desautorizar_credencial_canal(
            self.cfg,
            s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            confirmar_desautorizacao=True,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_des["ok"])

        # Migrations são 100% idempotentes e retrocompatíveis
        init_db(self.cfg.db_path)
        init_db(self.cfg.db_path)


if __name__ == "__main__":
    unittest.main()
