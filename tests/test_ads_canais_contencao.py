"""Regressão sintética dos achados de contenção, revalidação e criação parcial em Google/TikTok Ads.

100% offline, isolado em diretório temporário, usando fábricas simuladas para os métodos de
campanha pai (`inspecionar_campanha_pai`, `conter_campanha_pai`), sem rede, serviços,
credenciais reais ou git.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from lxml import html as lxml_html

from app.ads_canais_alcada import (
    ARQUIVO as ARQUIVO_ALCADA_CANAIS,
    alcada_canal_ativa,
    alcada_pausar_emergencia_ativa,
    conta_canal_habilitada,
    conta_canal_habilitada_para_pausar,
)
from app.ads_canais_oauth import iniciar as iniciar_oauth_ads
from app.ads_canais_ponte import OperacaoCanalPonte, envolver_operacao
from app.anuncios_canais import (
    CanalAdsAcessoNegadoErro,
    CanalAdsConflitoErro,
    CanalAdsErro,
    CanalAdsIncertoErro,
    CanalAdsNaoEncontradoErro,
    _instanciar_operacao,
    aprovar_operacao_canal,
    ativar_campanha_canal,
    consultar_metricas_campanha_canal,
    conter_campanha_pai_canal,
    criar_rascunho_canal,
    desautorizar_credencial_canal,
    editar_rascunho_canal,
    inspecionar_campanha_canal,
    inspecionar_campanha_pai_canal,
    obter_configuracao_canal_publica,
    obter_detalhe_campanha_canal,
    pausar_campanha_canal,
    publicar_campanha_pausada_canal,
    salvar_credencial_canal,
    testar_credencial_canal as executar_teste_credencial_canal,
    validar_revisao_no_provedor,
)
from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from app.web import create_app

CLOCK_BASE = dt.datetime(2026, 12, 10, 15, 0, 0, tzinfo=dt.timezone.utc).timestamp()


def _detalhes_google_ok() -> dict[str, Any]:
    return {
        "formato": "search_responsiva",
        "palavras_chave": ["cafe torrado na hora", "assinatura de cafe"],
        "correspondencia": "frase",
        "palavras_negativas": ["gratis", "pdf"],
        "titulos": ["Café fresco em casa", "Café Aurora oficial", "Grãos da semana"],
        "descricoes": [
            "Controle tarefas e compras da casa em um só lugar.",
            "Comece hoje mesmo com teto de investimento controlado.",
        ],
        "caminho_exibicao_1": "aurora",
        "caminho_exibicao_2": "assinatura",
        "paises": ["BR"],
        "idioma": "pt",
        "estrategia_lance": "maximizar_cliques",
        "cpc_maximo_centavos": 150,
    }


def _detalhes_tiktok_ok() -> dict[str, Any]:
    return {
        "formato": "trafego_video_existente",
        "video_id": "v09044g40000contencao123456",
        "identidade_tipo": "conta_tiktok",
        "identidade_nome": "Café Aurora Oficial",
        "identidade_id": "tt_ident_777888",
        "texto_anuncio": "Prepare um café melhor todo dia com o Café Aurora.",
        "cta": "LEARN_MORE",
        "paises": ["BR"],
        "faixa_etaria": "25_34",
        "idioma": "todos",
    }


class _FakeAdaptadorContencao:
    """Adaptador simulado com suporte a `inspecionar_campanha_pai` e `conter_campanha_pai`."""

    def __init__(self, provedor: str, conta_id: str, estado: dict[str, Any]) -> None:
        self.provedor = provedor
        self.conta_id = conta_id
        self.estado = estado

    def _exec_hook(self, metodo: str, *args: Any) -> Any:
        self.estado["chamadas"].append((self.provedor, metodo, self.conta_id, args))
        hook = self.estado.get("hooks", {}).get((self.provedor, metodo))
        if callable(hook):
            return hook(self, *args)
        ov = self.estado.get("overrides", {}).get((self.provedor, metodo))
        if isinstance(ov, Exception):
            raise ov
        if ov is not None:
            return ov
        return None

    def verificar_conta(self) -> dict[str, Any]:
        res = self._exec_hook("verificar_conta")
        if res is not None:
            return res
        return {
            "ok": True,
            "conta_id": self.conta_id,
            "moeda": "BRL",
            "fuso": "America/Sao_Paulo",
            "status": "ENABLED" if self.provedor == "google_ads" else "STATUS_ENABLE",
        }

    def validar(self, spec: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("validar", spec)
        if res is not None:
            return res
        return {"ok": True, "conta_id": self.conta_id, "detalhe": "Validação sintética OK."}

    def publicar_pausada(self, spec: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("publicar_pausada", spec)
        if res is not None:
            return res
        seq = self.estado["seq"].get(self.provedor, 0) + 1
        self.estado["seq"][self.provedor] = seq
        cid = f"{'910000' if self.provedor == 'google_ads' else '790000'}{seq}"
        st_pausado = "PAUSED" if self.provedor == "google_ads" else "DISABLE"
        self.estado["remotos"][(self.provedor, cid)] = st_pausado
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": st_pausado}

    def inspecionar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("inspecionar", spec, recibo)
        if res is not None:
            return res
        cid = str(recibo.get("id") or "")
        st_padrao = "PAUSED" if self.provedor == "google_ads" else "DISABLE"
        st = self.estado["remotos"].get((self.provedor, cid), st_padrao)
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": st}

    def ativar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("ativar", spec, recibo)
        if res is not None:
            return res
        cid = str(recibo.get("id") or "")
        st_ativo = "ENABLED" if self.provedor == "google_ads" else "ENABLE"
        self.estado["remotos"][(self.provedor, cid)] = st_ativo
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": st_ativo}

    def pausar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("pausar", spec, recibo)
        if res is not None:
            return res
        cid = str(recibo.get("id") or "")
        st_pausado = "PAUSED" if self.provedor == "google_ads" else "DISABLE"
        self.estado["remotos"][(self.provedor, cid)] = st_pausado
        return {"ok": True, "id": cid, "conta_id": self.conta_id, "status": st_pausado}

    def metricas(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
        res = self._exec_hook("metricas", spec, recibo)
        if res is not None:
            return res
        cid = str(recibo.get("id") or "")
        return {
            "ok": True,
            "id": cid,
            "conta_id": self.conta_id,
            "gasto_centavos": 500,
            "impressoes": 100,
            "cliques": 10,
            "conversoes": 1.0,
        }

    def inspecionar_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        res = self._exec_hook("inspecionar_campanha_pai", campanha_id)
        if res is not None:
            return res
        st_padrao = "PAUSED" if self.provedor == "google_ads" else "DISABLE"
        st = self.estado["remotos"].get((self.provedor, campanha_id), st_padrao)
        return {
            "ok": True,
            "conta_id": self.conta_id,
            "id": campanha_id,
            "status": st,
            "metodos_http_usados": ["GET"],
        }

    def conter_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        res = self._exec_hook("conter_campanha_pai", campanha_id)
        if res is not None:
            return res
        st_pausado = "PAUSED" if self.provedor == "google_ads" else "DISABLE"
        self.estado["remotos"][(self.provedor, campanha_id)] = st_pausado
        return {
            "ok": True,
            "conta_id": self.conta_id,
            "id": campanha_id,
            "status": st_pausado,
        }


class TestAdsCanaisContencao(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg_dir = root / "config"
        self.state_dir = root / "state"
        self.share_dir = root / "share"
        for d in (self.cfg_dir, self.state_dir, self.share_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
        gerar_segredos(self.cfg_dir)

        self.cfg = load_config(
            {
                "SOCIAL_CONFIG_DIR": str(self.cfg_dir),
                "SOCIAL_STATE_DIR": str(self.state_dir),
                "SOCIAL_MEDIA_DIR": str(self.share_dir),
                "SOCIAL_PUBLIC_URL": "https://social.teste.local",
                "SOCIAL_PROXIES_CONFIAVEIS": "127.0.0.1/32",
                "SOCIAL_HOST": "social.teste.local",
                "SOCIAL_REQUIRE_HTTPS": "1",
            }
        )
        init_db(self.cfg.db_path)

        self.m_dona = criar_marca(self.cfg.db_path, slug="minha-marca", nome="Minha Marca Holding")
        self.m_alfa = criar_marca(self.cfg.db_path, slug="produto-alfa", nome="Produto Alfa")
        self.m_beta = criar_marca(self.cfg.db_path, slug="produto-beta", nome="Produto Beta")

        criar_usuario(
            self.cfg.db_path,
            username="admin_tec",
            nome="Admin Técnico",
            senha="SenhaAdminSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "produto-alfa"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena Verba",
            senha="SenhaHelenaSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "produto-alfa"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_alfa",
            nome="Editor Alfa",
            senha="SenhaEditorSegura!2026",
            papel="editor",
            marcas_slugs=["produto-alfa"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="aprov_beta",
            nome="Aprovador Beta",
            senha="SenhaBetaSegura!2026",
            papel="aprovador",
            marcas_slugs=["produto-beta"],
        )

        self.google_conta = "5544332211"
        self.google_conta_2 = "2233445566"
        self.tiktok_conta = "7123456789012345678"
        self.tiktok_conta_2 = "7987654321098765432"

        self._gravar_alcadas(
            {
                "versao": 1,
                "google_ads": {
                    "contas": [self.google_conta, self.google_conta_2],
                    "administrar_conta": ["admin_tec"],
                    "autorizar_verba": ["helena"],
                },
                "tiktok_ads": {
                    "contas": [self.tiktok_conta, self.tiktok_conta_2],
                    "administrar_conta": ["admin_tec"],
                    "autorizar_verba": ["helena"],
                },
            }
        )

        self.cred_google = {
            "client_id": "123456-op-contencao.apps.googleusercontent.com",
            "client_secret": "segredo-sintetico-op-google",
            "refresh_token": "1//0gsintetico-op-google-refresh",
            "login_customer_id": "9998887777",
        }
        self.cred_tiktok = {
            "access_token": "token-sintetico-op-tiktok-exclusivo",
            "app_id": "7999888777",
            "secret": "segredo-sintetico-op-tiktok",
        }

        self.st_fake: dict[str, Any] = {
            "chamadas": [],
            "overrides": {},
            "hooks": {},
            "seq": {},
            "remotos": {},
        }
        self.google_factory = lambda cred, cid: _FakeAdaptadorContencao("google_ads", cid, self.st_fake)
        self.tiktok_factory = lambda cred, cid: _FakeAdaptadorContencao("tiktok_ads", cid, self.st_fake)

        self.get_hdrs = {"Host": "social.teste.local", "X-Forwarded-Proto": "https"}
        self.post_hdrs = {
            "Host": "social.teste.local",
            "X-Forwarded-Proto": "https",
            "Origin": "https://social.teste.local",
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _gravar_alcadas(self, dados: dict[str, Any]) -> None:
        arq = self.cfg_dir / ARQUIVO_ALCADA_CANAIS
        arq.write_text(json.dumps(dados), encoding="utf-8")
        os.chmod(arq, 0o600)

    def _sessao(self, username: str, senha: str):
        _, sess = autenticar_usuario(
            self.cfg, username=username, senha=senha, ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        return sess

    def _factory(self, prov: str) -> Callable[[dict[str, Any], str], Any]:
        return self.google_factory if prov == "google_ads" else self.tiktok_factory

    def _conectar(self, prov: str, conta_id: str | None = None) -> None:
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        cid = conta_id or (self.google_conta if prov == "google_ads" else self.tiktok_conta)
        cred = self.cred_google if prov == "google_ads" else self.cred_tiktok
        salvar_credencial_canal(
            self.cfg,
            s_admin,
            canal=prov,
            marca_dona_slug="minha-marca",
            conta_id=cid,
            credencial=cred,
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.cfg,
            s_admin,
            canal=prov,
            marca_dona_slug="minha-marca",
            operacao_factory=self._factory(prov),
            clock=lambda: CLOCK_BASE,
        )

    def _preparar_campanha_pausada(self, prov: str, *, ativar: bool = False) -> dict[str, Any]:
        s_ed = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        detalhes = _detalhes_google_ok() if prov == "google_ads" else _detalhes_tiktok_ok()
        rasc = criar_rascunho_canal(
            self.cfg,
            s_ed,
            canal=prov,
            marca_slug="produto-alfa",
            nome=f"Campanha {prov}",
            url_destino="https://alfa.exemplo.com.br/oferta",
            teto_centavos=15000,
            inicio="2026-12-15T00:00:00-03:00",
            fim="2026-12-22T23:59:59-03:00",
            detalhes=detalhes,
            clock=lambda: CLOCK_BASE,
        )
        validar_revisao_no_provedor(
            self.cfg,
            s_ed,
            canal=prov,
            campanha_id=rasc["campanha_id"],
            operacao_factory=self._factory(prov),
            clock=lambda: CLOCK_BASE,
        )
        cfg_p = obter_configuracao_canal_publica(self.cfg, s_helena, canal=prov, marca_slug="produto-alfa")
        ap_pub = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal=prov,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="produto-alfa",
            conta_ref_hash=cfg_p["conta_ref_hash"],
            teto_centavos=15000,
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
            aprovacao_id=ap_pub["aprovacao_id"],
            operacao_factory=self._factory(prov),
            clock=lambda: CLOCK_BASE,
        )
        ap_at = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal=prov,
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="ativar",
            marca_slug="produto-alfa",
            conta_ref_hash=cfg_p["conta_ref_hash"],
            teto_centavos=15000,
            inicio_iso=rasc["spec"]["inicio"],
            fim_iso=rasc["spec"]["fim"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        if ativar:
            ativar_campanha_canal(
                self.cfg,
                s_helena,
                canal=prov,
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap_at["aprovacao_id"],
                operacao_factory=self._factory(prov),
                clock=lambda: CLOCK_BASE,
            )
        return {
            "campanha_id": rasc["campanha_id"],
            "revisao_id": rasc["revisao_id"],
            "fingerprint_sha256": rasc["fingerprint_sha256"],
            "campanha_nativa_id": pub["campanha_nativa_id"],
            "aprovacao_ativar_id": ap_at["aprovacao_id"],
            "spec": rasc["spec"],
        }

    def _app_e_cliente(self, username: str, senha: str):
        app = create_app(
            self.cfg,
            clock=lambda: CLOCK_BASE,
            google_ads_factory=self.google_factory,
            tiktok_ads_factory=self.tiktok_factory,
        )
        client = app.test_client()
        token, sess = autenticar_usuario(
            self.cfg, username=username, senha=senha, ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        client.set_cookie(self.cfg.cookie_name, token, domain="social.teste.local")
        return app, client, sess

    # ------------------------------------------------------------------
    # Achado 1A: Proibir desconectar / trocar conta com ativas, incertas ou escrita
    # ------------------------------------------------------------------

    def test_proibir_desconectar_e_trocar_conta_com_ativas_incertas_ou_escrita_em_andamento(self) -> None:
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")

        for prov, conta2, cred2 in (
            ("google_ads", self.google_conta_2, self.cred_google),
            ("tiktok_ads", self.tiktok_conta_2, self.cred_tiktok),
        ):
            with self.subTest(provedor=prov):
                self._conectar(prov)
                info = self._preparar_campanha_pausada(prov, ativar=True)
                cid = info["campanha_id"]

                # 1. Campanha ATIVA bloqueia desautorizar e trocar conta
                with self.assertRaises(CanalAdsConflitoErro):
                    desautorizar_credencial_canal(
                        self.cfg,
                        s_admin,
                        canal=prov,
                        marca_dona_slug="minha-marca",
                        confirmar_desautorizacao=True,
                        clock=lambda: CLOCK_BASE,
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    salvar_credencial_canal(
                        self.cfg,
                        s_admin,
                        canal=prov,
                        marca_dona_slug="minha-marca",
                        conta_id=conta2,
                        credencial=cred2,
                        clock=lambda: CLOCK_BASE,
                    )

                # HTTP desautorizar também devolve 409 enquanto ativa
                _, c_admin, sess_ad = self._app_e_cliente("admin_tec", "SenhaAdminSegura!2026")
                slug = "google" if prov == "google_ads" else "tiktok"
                r_des = c_admin.post(
                    f"/anuncios/{slug}/credencial/desautorizar",
                    data={
                        "csrf_token": sess_ad.csrf_token,
                        "marca": "minha-marca",
                        "confirmar_desautorizacao": "1",
                    },
                    headers=self.post_hdrs,
                )
                self.assertEqual(r_des.status_code, 409)

                # 2. Estados de escrita em andamento e pendente_conciliacao sem pausa confirmada bloqueiam
                for st_bloq in ("publicando", "ativando", "pausando", "pendente_conciliacao"):
                    with connect(self.cfg.db_path) as conn:
                        conn.execute(
                            "UPDATE ads_canais_campanhas SET status = ? WHERE id = ?",
                            (st_bloq, cid),
                        )
                    with self.assertRaises(CanalAdsConflitoErro):
                        desautorizar_credencial_canal(
                            self.cfg,
                            s_admin,
                            canal=prov,
                            marca_dona_slug="minha-marca",
                            confirmar_desautorizacao=True,
                            clock=lambda: CLOCK_BASE,
                        )

                # 3. Mesmo se credencial antiga foi desativada no banco, trocar para conta2 continua proibido
                with connect(self.cfg.db_path) as conn:
                    conn.execute("UPDATE ads_canais_campanhas SET status = 'ativa' WHERE id = ?", (cid,))
                    conn.execute("UPDATE ads_canais_credenciais SET ativo = 0 WHERE provedor = ?", (prov,))
                with self.assertRaises(CanalAdsConflitoErro):
                    salvar_credencial_canal(
                        self.cfg,
                        s_admin,
                        canal=prov,
                        marca_dona_slug="minha-marca",
                        conta_id=conta2,
                        credencial=cred2,
                        clock=lambda: CLOCK_BASE,
                    )
                # Restaura credencial ativa para testar operação em_andamento
                with connect(self.cfg.db_path) as conn:
                    conn.execute("UPDATE ads_canais_credenciais SET ativo = 1 WHERE provedor = ?", (prov,))
                    conn.execute("UPDATE ads_canais_campanhas SET status = 'pausada' WHERE id = ?", (cid,))
                    conn.execute(
                        """
                        INSERT INTO ads_canais_operacoes (
                            campanha_id, revisao_id, provedor, fingerprint_sha256,
                            acao, chave_idempotencia, status, detalhe, usuario_id, username, iniciado_em
                        ) VALUES (?, ?, ?, ?, 'ativar', ?, 'em_andamento', '', ?, 'helena', '2026-12-10T15:00:00Z')
                        """,
                        (cid, info["revisao_id"], prov, info["fingerprint_sha256"], f"{prov}:op_inflight:{cid}", s_helena.usuario_id),
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    desautorizar_credencial_canal(
                        self.cfg,
                        s_admin,
                        canal=prov,
                        marca_dona_slug="minha-marca",
                        confirmar_desautorizacao=True,
                        clock=lambda: CLOCK_BASE,
                    )
                with connect(self.cfg.db_path) as conn:
                    conn.execute("UPDATE ads_canais_operacoes SET status = 'falhou' WHERE campanha_id = ? AND status = 'em_andamento'", (cid,))
                    conn.execute("UPDATE ads_canais_campanhas SET status = 'ativa' WHERE id = ?", (cid,))

                # 4. Após pausar confirmadamente a campanha, desconexão e troca para conta2 são liberadas
                pausar_campanha_canal(
                    self.cfg,
                    s_helena,
                    canal=prov,
                    campanha_id=cid,
                    operacao_factory=self._factory(prov),
                    clock=lambda: CLOCK_BASE,
                )
                res_ok = desautorizar_credencial_canal(
                    self.cfg,
                    s_admin,
                    canal=prov,
                    marca_dona_slug="minha-marca",
                    confirmar_desautorizacao=True,
                    clock=lambda: CLOCK_BASE,
                )
                self.assertTrue(res_ok["ok"])
                res_troca = salvar_credencial_canal(
                    self.cfg,
                    s_admin,
                    canal=prov,
                    marca_dona_slug="minha-marca",
                    conta_id=conta2,
                    credencial=cred2,
                    clock=lambda: CLOCK_BASE,
                )
                self.assertTrue(res_troca["ok"])
                self.assertEqual(res_troca["conta_id"], conta2)

    # ------------------------------------------------------------------
    # Achado 1B: Alçada explícita pausar_emergencia + contas_para_pausar
    # ------------------------------------------------------------------

    def test_alcada_explicita_pausar_emergencia_distingue_revogar_gasto_de_conter(self) -> None:
        self._conectar("google_ads")
        self._conectar("tiktok_ads")
        info_g = self._preparar_campanha_pausada("google_ads", ativar=True)
        info_t = self._preparar_campanha_pausada("tiktok_ads", ativar=True)

        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")
        s_ed = self._sessao("editor_alfa", "SenhaEditorSegura!2026")

        # Sem fallback implícito: estar em 'contas' + 'autorizar_verba' NÃO ativa pausar_emergencia
        self.assertFalse(alcada_pausar_emergencia_ativa(self.cfg_dir, "google_ads", s_helena, conta_id=self.google_conta))
        self.assertFalse(conta_canal_habilitada_para_pausar(self.cfg_dir, "google_ads", self.google_conta))

        # Revoga gasto em Google Ads (remove conta de 'contas' e limpa 'autorizar_verba'/'administrar_conta'),
        # mas concede contenção explícita APENAS para (helena, google_conta) em google_ads
        self._gravar_alcadas(
            {
                "versao": 1,
                "google_ads": {
                    "contas": [],
                    "contas_para_pausar": [self.google_conta],
                    "administrar_conta": [],
                    "autorizar_verba": [],
                    "pausar_emergencia": ["helena"],
                },
                "tiktok_ads": {
                    "contas": [],
                    "contas_para_pausar": [],
                    "administrar_conta": ["admin_tec"],
                    "autorizar_verba": ["helena"],
                },
            }
        )

        # Conferência de fronteiras das alçadas
        self.assertFalse(conta_canal_habilitada(self.cfg_dir, "google_ads", self.google_conta))
        self.assertTrue(conta_canal_habilitada_para_pausar(self.cfg_dir, "google_ads", self.google_conta))
        self.assertTrue(alcada_pausar_emergencia_ativa(self.cfg_dir, "google_ads", s_helena, conta_id=self.google_conta))
        self.assertFalse(alcada_pausar_emergencia_ativa(self.cfg_dir, "google_ads", s_admin, conta_id=self.google_conta))
        self.assertFalse(alcada_pausar_emergencia_ativa(self.cfg_dir, "google_ads", s_ed, conta_id=self.google_conta))
        self.assertFalse(alcada_pausar_emergencia_ativa(self.cfg_dir, "google_ads", s_helena, conta_id=self.google_conta_2))
        self.assertFalse(alcada_pausar_emergencia_ativa(self.cfg_dir, "tiktok_ads", s_helena, conta_id=self.tiktok_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "autorizar_verba", conta_id=self.google_conta))
        self.assertFalse(alcada_canal_ativa(self.cfg_dir, "google_ads", s_helena, "administrar_conta", conta_id=self.google_conta))

        # TikTok sem 'contas_para_pausar' + 'pausar_emergencia' falha fechado (sem fallback para autorizar_verba!)
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            pausar_campanha_canal(
                self.cfg,
                s_helena,
                canal="tiktok_ads",
                campanha_id=info_t["campanha_id"],
                operacao_factory=self.tiktok_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Em Google, NENHUMA outra operação além de inspecionar/pausar é permitida
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            consultar_metricas_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            aprovar_operacao_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                revisao_id=info_g["revisao_id"],
                fingerprint_sha256=info_g["fingerprint_sha256"],
                acao="retomar",
                marca_slug="produto-alfa",
                conta_ref_hash="qualquer",
                teto_centavos=15000,
                inicio_iso=info_g["spec"]["inicio"],
                fim_iso=info_g["spec"]["fim"],
                confirmar_explicitamente=True,
                clock=lambda: CLOCK_BASE,
            )
        with self.assertRaises(PermissionError):
            iniciar_oauth_ads(self.cfg, s_helena, "google_ads", self.google_conta, clock=lambda: CLOCK_BASE)

        # Outro operador (admin_tec) e editor NÃO podem usar pausar_emergencia de helena
        for sess_outro in (s_admin, s_ed):
            with self.assertRaises(CanalAdsAcessoNegadoErro):
                inspecionar_campanha_canal(
                    self.cfg,
                    sess_outro,
                    canal="google_ads",
                    campanha_id=info_g["campanha_id"],
                    operacao_factory=self.google_factory,
                    clock=lambda: CLOCK_BASE,
                )
            with self.assertRaises(CanalAdsAcessoNegadoErro):
                pausar_campanha_canal(
                    self.cfg,
                    sess_outro,
                    canal="google_ads",
                    campanha_id=info_g["campanha_id"],
                    operacao_factory=self.google_factory,
                    clock=lambda: CLOCK_BASE,
                )

        # Revalidação de usuário ativo, papel aprovador e marca no banco
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE usuarios SET papel = 'editor' WHERE username = 'helena'")
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            pausar_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE usuarios SET papel = 'aprovador', ativo = 0 WHERE username = 'helena'")
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            inspecionar_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE usuarios SET ativo = 1 WHERE username = 'helena'")
            conn.execute(
                "DELETE FROM usuario_marcas WHERE usuario_id = ? AND marca_id = ?",
                (s_helena.usuario_id, self.m_alfa["id"]),
            )
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            pausar_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        # Restaura vínculo de marca
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, '2026-12-10T15:00:00Z')",
                (s_helena.usuario_id, self.m_alfa["id"]),
            )

        # Ativo NÃO atribuído à marca -> bloqueado na contenção de emergência!
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE trafego_campanha_atribuicoes SET marca_destino_id = ? WHERE campanha_id = ?",
                (self.m_beta["id"], info_g["campanha_nativa_id"].lower()),
            )
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            pausar_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE trafego_campanha_atribuicoes SET marca_destino_id = ? WHERE campanha_id = ?",
                (self.m_alfa["id"], info_g["campanha_nativa_id"].lower()),
            )

        # UI detalhe exibe ações de inspeção e pausa em modo contenção sem vazar conta_id a não-dono
        det_em = obter_detalhe_campanha_canal(
            self.cfg, s_helena, canal="google_ads", campanha_id=info_g["campanha_id"], clock=lambda: CLOCK_BASE
        )
        self.assertTrue(det_em["modo_contencao_emergencia"])
        self.assertTrue(det_em["pode_inspecionar"])
        self.assertTrue(det_em["pode_pausar"])
        self.assertEqual(det_em["campanha"]["conta_id"], "")

        # Inspecionar e Pausar por Helena (usuário + conta exatos, ativo identificado e atribuído) FUNCIONAM!
        res_insp = inspecionar_campanha_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
            campanha_id=info_g["campanha_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_insp["ok"])
        self.assertEqual(res_insp["status"], "ativa")

        res_pau = pausar_campanha_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
            campanha_id=info_g["campanha_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pau["ok"])
        self.assertEqual(res_pau["status"], "pausada")

        # Após pausar, ativação continua bloqueada pois conta está fora de 'contas'
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            ativar_campanha_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=info_g["campanha_id"],
                revisao_id=info_g["revisao_id"],
                fingerprint_sha256=info_g["fingerprint_sha256"],
                aprovacao_id=info_g["aprovacao_ativar_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )

    # ------------------------------------------------------------------
    # Achado 2A: Revalidação no último ponto antes de ativar (commitada, sem travar 'ativando')
    # ------------------------------------------------------------------

    def test_revalidacao_ultimo_ponto_antes_de_ativar_commita_sem_travar_ativando(self) -> None:
        self._conectar("google_ads")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")

        cenarios: list[tuple[str, type[Exception], Callable[[dict[str, Any], list[float]], None], Callable[[dict[str, Any]], None]]] = [
            (
                "usuario_inativo",
                CanalAdsAcessoNegadoErro,
                lambda inf, clk: _exec_sql(self.cfg.db_path, "UPDATE usuarios SET ativo = 0 WHERE username = 'helena'"),
                lambda inf: _exec_sql(self.cfg.db_path, "UPDATE usuarios SET ativo = 1 WHERE username = 'helena'"),
            ),
            (
                "papel_rebaixado",
                CanalAdsAcessoNegadoErro,
                lambda inf, clk: _exec_sql(self.cfg.db_path, "UPDATE usuarios SET papel = 'editor' WHERE username = 'helena'"),
                lambda inf: _exec_sql(self.cfg.db_path, "UPDATE usuarios SET papel = 'aprovador' WHERE username = 'helena'"),
            ),
            (
                "marca_revogada",
                CanalAdsAcessoNegadoErro,
                lambda inf, clk: _exec_sql(
                    self.cfg.db_path,
                    "DELETE FROM usuario_marcas WHERE usuario_id = ? AND marca_id = ?",
                    (s_helena.usuario_id, self.m_alfa["id"]),
                ),
                lambda inf: _exec_sql(
                    self.cfg.db_path,
                    "INSERT INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, '2026-12-10T15:00:00Z')",
                    (s_helena.usuario_id, self.m_alfa["id"]),
                ),
            ),
            (
                "alcada_revogada",
                CanalAdsAcessoNegadoErro,
                lambda inf, clk: self._gravar_alcadas(
                    {
                        "versao": 1,
                        "google_ads": {
                            "contas": [self.google_conta],
                            "administrar_conta": ["admin_tec"],
                            "autorizar_verba": [],
                        },
                    }
                ),
                lambda inf: self._gravar_alcadas(
                    {
                        "versao": 1,
                        "google_ads": {
                            "contas": [self.google_conta, self.google_conta_2],
                            "administrar_conta": ["admin_tec"],
                            "autorizar_verba": ["helena"],
                        },
                    }
                ),
            ),
            (
                "credencial_alterada",
                CanalAdsConflitoErro,
                lambda inf, clk: _exec_sql(
                    self.cfg.db_path,
                    "UPDATE ads_canais_credenciais SET ultimo_teste_ok = 0 WHERE provedor = 'google_ads' AND ativo = 1",
                ),
                lambda inf: _exec_sql(
                    self.cfg.db_path,
                    "UPDATE ads_canais_credenciais SET ultimo_teste_ok = 1 WHERE provedor = 'google_ads' AND ativo = 1",
                ),
            ),
            (
                "aprovacao_invalidada",
                CanalAdsConflitoErro,
                lambda inf, clk: _exec_sql(
                    self.cfg.db_path,
                    "UPDATE ads_canais_aprovacoes SET invalidada_em = '2026-12-10T15:01:00Z', invalidada_motivo = 'teste' WHERE id = ?",
                    (inf["aprovacao_ativar_id"],),
                ),
                lambda inf: None,
            ),
            (
                "fim_janela_vencido",
                CanalAdsConflitoErro,
                lambda inf, clk: clk.__setitem__(
                    0,
                    dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp(),
                ),
                lambda inf: None,
            ),
            (
                "fence_alterado",
                CanalAdsConflitoErro,
                lambda inf, clk: _exec_sql(
                    self.cfg.db_path,
                    "UPDATE ads_canais_campanhas SET fence_epoch = fence_epoch + 1 WHERE id = ?",
                    (inf["campanha_id"],),
                ),
                lambda inf: None,
            ),
        ]

        for nome, erro_esp, mutar_no_inspecionar, restaurar in cenarios:
            with self.subTest(cenario=nome):
                self.st_fake["hooks"].clear()
                self.st_fake["chamadas"].clear()
                info = self._preparar_campanha_pausada("google_ads", ativar=False)
                clk_box = [CLOCK_BASE]

                def _hook_insp(adp, spec, rec, _mut=mutar_no_inspecionar, _inf=info, _clk=clk_box):
                    _mut(_inf, _clk)
                    return {"ok": True, "id": _inf["campanha_nativa_id"], "conta_id": adp.conta_id, "status": "PAUSED"}

                self.st_fake["hooks"][("google_ads", "inspecionar")] = _hook_insp
                try:
                    with self.assertRaises(erro_esp):
                        ativar_campanha_canal(
                            self.cfg,
                            s_helena,
                            canal="google_ads",
                            campanha_id=info["campanha_id"],
                            revisao_id=info["revisao_id"],
                            fingerprint_sha256=info["fingerprint_sha256"],
                            aprovacao_id=info["aprovacao_ativar_id"],
                            operacao_factory=self.google_factory,
                            clock=lambda: clk_box[0],
                        )
                finally:
                    self.st_fake["hooks"].clear()
                    restaurar(info)

                # Jamais chamou adapter.ativar!
                chamadas_ativar = [c for c in self.st_fake["chamadas"] if c[1] == "ativar"]
                self.assertEqual(chamadas_ativar, [], f"adapter.ativar não deveria ser chamado em {nome}")

                # Rejeição foi COMMITADA: campanha voltou para 'pausada' (NUNCA travada em 'ativando')
                with connect(self.cfg.db_path) as conn:
                    row_c = conn.execute(
                        "SELECT status, operacao_ativa_id FROM ads_canais_campanhas WHERE id = ?",
                        (info["campanha_id"],),
                    ).fetchone()
                    row_op = conn.execute(
                        "SELECT status FROM ads_canais_operacoes WHERE campanha_id = ? AND acao = 'ativar' ORDER BY id DESC LIMIT 1",
                        (info["campanha_id"],),
                    ).fetchone()
                    row_au = conn.execute(
                        "SELECT evento FROM ads_canais_auditoria WHERE campanha_id = ? ORDER BY id DESC LIMIT 1",
                        (info["campanha_id"],),
                    ).fetchone()
                self.assertEqual(row_c["status"], "pausada")
                self.assertIsNone(row_c["operacao_ativa_id"])
                self.assertEqual(row_op["status"], "falhou")
                self.assertEqual(row_au["evento"], "ativacao_rejeitada_revalidacao")

        # Conferir que admin_tec ainda consegue operar após restauração
        self.assertTrue(alcada_canal_ativa(self.cfg_dir, "google_ads", s_admin, "administrar_conta", conta_id=self.google_conta))

    # ------------------------------------------------------------------
    # Achado 2B: Revogação DURANTE escrita -> pendente, conter pai e conferir, jamais selar ativa
    # ------------------------------------------------------------------

    def test_revogacao_durante_escrita_marca_pendente_contem_pai_e_confere_jamais_ativa(self) -> None:
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")

        for prov, st_ativo, st_pausado in (
            ("google_ads", "ENABLED", "PAUSED"),
            ("tiktok_ads", "ENABLE", "DISABLE"),
        ):
            with self.subTest(provedor=prov):
                self._gravar_alcadas(
                    {
                        "versao": 1,
                        "google_ads": {
                            "contas": [self.google_conta],
                            "administrar_conta": ["admin_tec"],
                            "autorizar_verba": ["helena"],
                        },
                        "tiktok_ads": {
                            "contas": [self.tiktok_conta],
                            "administrar_conta": ["admin_tec"],
                            "autorizar_verba": ["helena"],
                        },
                    }
                )
                self._conectar(prov)
                info = self._preparar_campanha_pausada(prov, ativar=False)
                self.st_fake["chamadas"].clear()

                # Durante a chamada mutante `ativar`, revoga a alçada `autorizar_verba`!
                def _hook_ativar_revoga(adp, spec, rec, _prov=prov, _st_at=st_ativo):
                    self._gravar_alcadas(
                        {
                            "versao": 1,
                            "google_ads": {"contas": [self.google_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": []},
                            "tiktok_ads": {"contas": [self.tiktok_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": []},
                        }
                    )
                    cid_nat = str(rec["id"])
                    self.st_fake["remotos"][(_prov, cid_nat)] = _st_at
                    return {"ok": True, "id": cid_nat, "conta_id": adp.conta_id, "status": _st_at}

                self.st_fake["hooks"][(prov, "ativar")] = _hook_ativar_revoga
                try:
                    with self.assertRaises(CanalAdsIncertoErro):
                        ativar_campanha_canal(
                            self.cfg,
                            s_helena,
                            canal=prov,
                            campanha_id=info["campanha_id"],
                            revisao_id=info["revisao_id"],
                            fingerprint_sha256=info["fingerprint_sha256"],
                            aprovacao_id=info["aprovacao_ativar_id"],
                            operacao_factory=self._factory(prov),
                            clock=lambda: CLOCK_BASE,
                        )
                finally:
                    self.st_fake["hooks"].clear()

                # Campanha JAMAIS foi selada 'ativa'; foi marcada 'pendente_conciliacao',
                # o pai conhecido foi contido (conter_campanha_pai) e conferido (inspecionar_campanha_pai)!
                metodos = [c[1] for c in self.st_fake["chamadas"] if c[0] == prov]
                self.assertIn("ativar", metodos)
                self.assertIn("conter_campanha_pai", metodos)
                self.assertIn("inspecionar_campanha_pai", metodos)
                self.assertEqual(self.st_fake["remotos"][(prov, info["campanha_nativa_id"])], st_pausado)

                with connect(self.cfg.db_path) as conn:
                    row_c = conn.execute(
                        "SELECT status, operacao_ativa_id, ultima_pausa_confirmada_em, ultimo_estado_remoto_json FROM ads_canais_campanhas WHERE id = ?",
                        (info["campanha_id"],),
                    ).fetchone()
                    evs = [
                        r["evento"]
                        for r in conn.execute(
                            "SELECT evento FROM ads_canais_auditoria WHERE campanha_id = ? ORDER BY id ASC",
                            (info["campanha_id"],),
                        ).fetchall()
                    ]
                self.assertEqual(row_c["status"], "pendente_conciliacao")
                self.assertIsNone(row_c["operacao_ativa_id"])
                self.assertIsNotNone(row_c["ultima_pausa_confirmada_em"])
                est = json.loads(row_c["ultimo_estado_remoto_json"])
                self.assertTrue(est["contencao_revogacao"]["confirmada_pausada"])
                self.assertEqual(est["contencao_revogacao"]["status"], st_pausado)
                self.assertIn("ativacao_revogada_durante_escrita", evs)
                self.assertIn("contencao_pos_revogacao_confirmada", evs)

                # Cenário complementar: quando contenção pós-revogação FALHA (conferência devolve ativo),
                # marca falha e bloqueia desconexão da conta!
                self._gravar_alcadas(
                    {
                        "versao": 1,
                        "google_ads": {"contas": [self.google_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": ["helena"]},
                        "tiktok_ads": {"contas": [self.tiktok_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": ["helena"]},
                    }
                )
                info2 = self._preparar_campanha_pausada(prov, ativar=False)
                self.st_fake["hooks"][(prov, "ativar")] = _hook_ativar_revoga
                self.st_fake["overrides"][(prov, "inspecionar_campanha_pai")] = {
                    "ok": True,
                    "conta_id": self.google_conta if prov == "google_ads" else self.tiktok_conta,
                    "id": info2["campanha_nativa_id"],
                    "status": st_ativo,  # conferência falhou em confirmar pausa!
                }
                try:
                    with self.assertRaises(CanalAdsIncertoErro):
                        ativar_campanha_canal(
                            self.cfg,
                            s_helena,
                            canal=prov,
                            campanha_id=info2["campanha_id"],
                            revisao_id=info2["revisao_id"],
                            fingerprint_sha256=info2["fingerprint_sha256"],
                            aprovacao_id=info2["aprovacao_ativar_id"],
                            operacao_factory=self._factory(prov),
                            clock=lambda: CLOCK_BASE,
                        )
                finally:
                    self.st_fake["hooks"].clear()
                    self.st_fake["overrides"].clear()

                with connect(self.cfg.db_path) as conn:
                    row_c2 = conn.execute(
                        "SELECT status, ultimo_estado_remoto_json FROM ads_canais_campanhas WHERE id = ?",
                        (info2["campanha_id"],),
                    ).fetchone()
                self.assertEqual(row_c2["status"], "pendente_conciliacao")
                self.assertFalse(json.loads(row_c2["ultimo_estado_remoto_json"])["contencao_revogacao"]["confirmada_pausada"])
                # Desconexão bloqueada pois contenção NÃO foi confirmada!
                with self.assertRaises(CanalAdsConflitoErro):
                    desautorizar_credencial_canal(
                        self.cfg,
                        s_admin,
                        canal=prov,
                        marca_dona_slug="minha-marca",
                        confirmar_desautorizacao=True,
                        clock=lambda: CLOCK_BASE,
                    )

    # ------------------------------------------------------------------
    # Achado 3A: Criação parcial com ID de PAI conhecido -> prova, bloqueio retry/ativação,
    # inspeção e contenção confirmada pelo operador (inclusive via pausar_emergencia)
    # ------------------------------------------------------------------

    def test_criacao_parcial_com_pai_conhecido_conserva_prova_e_permite_somente_inspecao_ou_contencao(self) -> None:
        s_ed = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")

        for prov, conta_real, pai_id, etapa_esp, st_ativo, st_pausado, segredo_vazado in (
            (
                "google_ads",
                self.google_conta,
                "987654321",
                "readback_pos_publicacao_divergente",
                "ENABLED",
                "PAUSED",
                self.cred_google["refresh_token"],
            ),
            (
                "tiktok_ads",
                self.tiktok_conta,
                "7555444333222",
                "criar_grupo",
                "ENABLE",
                "DISABLE",
                self.cred_tiktok["access_token"],
            ),
        ):
            with self.subTest(provedor=prov):
                self._gravar_alcadas(
                    {
                        "versao": 1,
                        "google_ads": {"contas": [self.google_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": ["helena"]},
                        "tiktok_ads": {"contas": [self.tiktok_conta], "administrar_conta": ["admin_tec"], "autorizar_verba": ["helena"]},
                    }
                )
                self._conectar(prov)
                detalhes = _detalhes_google_ok() if prov == "google_ads" else _detalhes_tiktok_ok()
                rasc = criar_rascunho_canal(
                    self.cfg,
                    s_ed,
                    canal=prov,
                    marca_slug="produto-alfa",
                    nome=f"Parcial {prov}",
                    url_destino="https://alfa.exemplo.com.br/parcial",
                    teto_centavos=20000,
                    inicio="2026-12-15T00:00:00-03:00",
                    fim="2026-12-22T23:59:59-03:00",
                    detalhes=detalhes,
                    clock=lambda: CLOCK_BASE,
                )
                validar_revisao_no_provedor(
                    self.cfg, s_ed, canal=prov, campanha_id=rasc["campanha_id"], operacao_factory=self._factory(prov), clock=lambda: CLOCK_BASE
                )
                cfg_p = obter_configuracao_canal_publica(self.cfg, s_helena, canal=prov, marca_slug="produto-alfa")
                ap_pub = aprovar_operacao_canal(
                    self.cfg,
                    s_helena,
                    canal=prov,
                    campanha_id=rasc["campanha_id"],
                    revisao_id=rasc["revisao_id"],
                    fingerprint_sha256=rasc["fingerprint_sha256"],
                    acao="publicar_pausada",
                    marca_slug="produto-alfa",
                    conta_ref_hash=cfg_p["conta_ref_hash"],
                    teto_centavos=20000,
                    inicio_iso=rasc["spec"]["inicio"],
                    fim_iso=rasc["spec"]["fim"],
                    confirmar_explicitamente=True,
                    clock=lambda: CLOCK_BASE,
                )

                # Simula falha parcial retornando ID do pai + grupo, com segredo na mensagem de erro
                self.st_fake["remotos"][(prov, pai_id)] = st_ativo
                self.st_fake["overrides"][(prov, "publicar_pausada")] = {
                    "ok": False,
                    "parcial": True,
                    "incerto": True,
                    "conta_id": conta_real,
                    "id": pai_id,
                    "etapa_falha": etapa_esp,
                    "codigo_erro": etapa_esp,
                    "erro": f"Falha parcial após criar campanha pai (token={segredo_vazado})",
                    "recibo": {
                        "conta_id": conta_real,
                        "campanha_id": pai_id,
                        "adgroup_id": "grp-parcial-11" if prov == "tiktok_ads" else None,
                        "grupo_id": "grp-g-11" if prov == "google_ads" else None,
                    },
                }
                with self.assertRaises(CanalAdsIncertoErro) as ctx_err:
                    publicar_campanha_pausada_canal(
                        self.cfg,
                        s_helena,
                        canal=prov,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        aprovacao_id=ap_pub["aprovacao_id"],
                        operacao_factory=self._factory(prov),
                        clock=lambda: CLOCK_BASE,
                    )
                self.st_fake["overrides"].clear()
                self.assertNotIn(segredo_vazado, str(ctx_err.exception))

                # Confere conservação no banco e no diário de auditoria (sem segredos)
                with connect(self.cfg.db_path) as conn:
                    row_c = conn.execute(
                        "SELECT status, campanha_nativa_id, recibo_nativo_json FROM ads_canais_campanhas WHERE id = ?",
                        (rasc["campanha_id"],),
                    ).fetchone()
                    row_op = conn.execute(
                        "SELECT status, detalhe FROM ads_canais_operacoes WHERE campanha_id = ? ORDER BY id DESC LIMIT 1",
                        (rasc["campanha_id"],),
                    ).fetchone()
                    row_au = conn.execute(
                        "SELECT evento, detalhe FROM ads_canais_auditoria WHERE campanha_id = ? ORDER BY id DESC LIMIT 1",
                        (rasc["campanha_id"],),
                    ).fetchone()
                    row_atrib = conn.execute(
                        "SELECT marca_destino_id FROM trafego_campanha_atribuicoes WHERE plataforma = ? AND campanha_id = ?",
                        (prov, pai_id.lower()),
                    ).fetchone()
                self.assertEqual(row_c["status"], "pendente_conciliacao")
                self.assertFalse(row_c["campanha_nativa_id"])
                rec_db = json.loads(row_c["recibo_nativo_json"])
                cp = rec_db["criacao_parcial"]
                self.assertEqual(cp["provedor"], prov)
                self.assertEqual(cp["conta_id"], conta_real)
                self.assertEqual(cp["marca_id"], self.m_alfa["id"])
                self.assertEqual(cp["revisao_id"], rasc["revisao_id"])
                self.assertEqual(cp["etapa"], etapa_esp)
                self.assertEqual(cp["campanha_pai_id"], pai_id)
                self.assertEqual(cp["ids_nativos"]["campanha_id"], pai_id)
                self.assertIn("grupo_id", cp["ids_nativos"])
                self.assertNotIn(segredo_vazado, row_c["recibo_nativo_json"])
                self.assertNotIn(segredo_vazado, row_op["detalhe"])
                self.assertNotIn(segredo_vazado, row_au["detalhe"])
                self.assertEqual(row_au["evento"], "publicacao_pausada_parcial")
                self.assertIn(f"etapa={etapa_esp}", row_au["detalhe"])
                self.assertIn(f"pai_id={pai_id}", row_au["detalhe"])
                self.assertIsNotNone(row_atrib)
                self.assertEqual(int(row_atrib["marca_destino_id"]), self.m_alfa["id"])

                # Proíbe retry, edição, aprovação, ativação, inspeção/pausa completas
                with self.assertRaises(CanalAdsConflitoErro):
                    publicar_campanha_pausada_canal(
                        self.cfg,
                        s_helena,
                        canal=prov,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        aprovacao_id=ap_pub["aprovacao_id"],
                        operacao_factory=self._factory(prov),
                        clock=lambda: CLOCK_BASE,
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    editar_rascunho_canal(
                        self.cfg, s_ed, canal=prov, campanha_id=rasc["campanha_id"], nome="Novo nome", clock=lambda: CLOCK_BASE
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    ativar_campanha_canal(
                        self.cfg,
                        s_helena,
                        canal=prov,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        aprovacao_id=ap_pub["aprovacao_id"],
                        operacao_factory=self._factory(prov),
                        clock=lambda: CLOCK_BASE,
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    inspecionar_campanha_canal(
                        self.cfg, s_helena, canal=prov, campanha_id=rasc["campanha_id"], operacao_factory=self._factory(prov), clock=lambda: CLOCK_BASE
                    )

                # Desconexão bloqueada antes da contenção confirmada!
                with self.assertRaises(CanalAdsConflitoErro):
                    desautorizar_credencial_canal(
                        self.cfg, s_admin, canal=prov, marca_dona_slug="minha-marca", confirmar_desautorizacao=True, clock=lambda: CLOCK_BASE
                    )

                # Permite inspeção do PAI (somente GET) — retorna ATIVO e mantém bloqueado
                r_ip = inspecionar_campanha_pai_canal(
                    self.cfg, s_helena, canal=prov, campanha_id=rasc["campanha_id"], operacao_factory=self._factory(prov), clock=lambda: CLOCK_BASE
                )
                self.assertTrue(r_ip["ok"])
                self.assertEqual(r_ip["campanha_pai_id"], pai_id)
                self.assertEqual(r_ip["status_pai"], st_ativo)
                self.assertFalse(r_ip["confirmada_pausada"])
                self.assertEqual(r_ip["status"], "pendente_conciliacao")

                # Contenção sem confirmação explícita do operador é recusada!
                with self.assertRaises(CanalAdsErro):
                    conter_campanha_pai_canal(
                        self.cfg,
                        s_helena,
                        canal=prov,
                        campanha_id=rasc["campanha_id"],
                        confirmar_contencao=False,
                        operacao_factory=self._factory(prov),
                        clock=lambda: CLOCK_BASE,
                    )

                # Testa contenção do pai via HTTP (rejeitando tentativa de injetar campanha_pai_id do navegador)
                _, c_helena, sess_m = self._app_e_cliente("helena", "SenhaHelenaSegura!2026")
                slug = "google" if prov == "google_ads" else "tiktok"
                r_inj = c_helena.post(
                    f"/anuncios/{slug}/{rasc['campanha_id']}/conter-pai",
                    data={
                        "csrf_token": sess_m.csrf_token,
                        "confirmar_contencao": "1",
                        "campanha_pai_id": "999999999",
                    },
                    headers=self.post_hdrs,
                )
                self.assertEqual(r_inj.status_code, 400)

                # Revoga gasto e usa alçada explícita `pausar_emergencia` + `contas_para_pausar` para conter o pai!
                self._gravar_alcadas(
                    {
                        "versao": 1,
                        prov: {
                            "contas": [],
                            "contas_para_pausar": [conta_real],
                            "administrar_conta": [],
                            "autorizar_verba": [],
                            "pausar_emergencia": ["helena"],
                        },
                    }
                )
                r_cont = c_helena.post(
                    f"/anuncios/{slug}/{rasc['campanha_id']}/conter-pai",
                    data={"csrf_token": sess_m.csrf_token, "confirmar_contencao": "1"},
                    headers=self.post_hdrs,
                )
                self.assertEqual(r_cont.status_code, 303)
                self.assertIn("aviso=contencao_pai_ok", r_cont.headers.get("Location", ""))

                det_pos = obter_detalhe_campanha_canal(
                    self.cfg, s_helena, canal=prov, campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
                )
                self.assertEqual(det_pos["campanha"]["status"], "pendente_conciliacao")
                self.assertEqual(det_pos["campanha"]["conta_id"], "")  # Privacidade preservada
                self.assertTrue(det_pos["criacao_parcial"]["contencao_pai_confirmada_pausada"])
                self.assertEqual(det_pos["criacao_parcial"]["contencao_pai_status"], st_pausado)

                # Retry e ativação CONTINUAM bloqueados mesmo após contenção!
                with self.assertRaises(CanalAdsConflitoErro):
                    ativar_campanha_canal(
                        self.cfg,
                        s_helena,
                        canal=prov,
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        aprovacao_id=ap_pub["aprovacao_id"],
                        operacao_factory=self._factory(prov),
                        clock=lambda: CLOCK_BASE,
                    )

                # Restaura admin para desconectar: agora que o pai foi confirmadamente pausado, desconexão é permitida!
                self._gravar_alcadas(
                    {
                        "versao": 1,
                        prov: {
                            "contas": [conta_real],
                            "administrar_conta": ["admin_tec"],
                            "autorizar_verba": ["helena"],
                        },
                    }
                )
                res_des = desautorizar_credencial_canal(
                    self.cfg, s_admin, canal=prov, marca_dona_slug="minha-marca", confirmar_desautorizacao=True, clock=lambda: CLOCK_BASE
                )
                self.assertTrue(res_des["ok"])

    # ------------------------------------------------------------------
    # Achado 3B: Criação ambígua SEM ID verificado -> instrução externa, sem resolver
    # ------------------------------------------------------------------

    def test_criacao_ambigua_sem_id_verificado_instrui_conferencia_externa_e_bloqueia_resolucao(self) -> None:
        self._conectar("tiktok_ads")
        s_ed = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_admin = self._sessao("admin_tec", "SenhaAdminSegura!2026")

        for caso, override_val in (
            ("timeout_sem_id", TimeoutError("timeout de rede")),
            ("id_nao_string", {"ok": True, "id": 123456, "conta_id": self.tiktok_conta}),
            (
                "conta_divergente_descarta_id",
                {
                    "ok": False,
                    "parcial": True,
                    "incerto": True,
                    "conta_id": self.tiktok_conta_2,  # outra conta -> ID NÃO pode ser confiado!
                    "id": "7000999888",
                    "etapa_falha": "criar_grupo",
                },
            ),
        ):
            with self.subTest(caso=caso):
                rasc = criar_rascunho_canal(
                    self.cfg,
                    s_ed,
                    canal="tiktok_ads",
                    marca_slug="produto-alfa",
                    nome=f"Ambigua {caso}",
                    url_destino="https://alfa.exemplo.com.br/ambigua",
                    teto_centavos=18000,
                    inicio="2026-12-15T00:00:00-03:00",
                    fim="2026-12-22T23:59:59-03:00",
                    detalhes=_detalhes_tiktok_ok(),
                    clock=lambda: CLOCK_BASE,
                )
                validar_revisao_no_provedor(
                    self.cfg, s_ed, canal="tiktok_ads", campanha_id=rasc["campanha_id"], operacao_factory=self.tiktok_factory, clock=lambda: CLOCK_BASE
                )
                cfg_p = obter_configuracao_canal_publica(self.cfg, s_helena, canal="tiktok_ads", marca_slug="produto-alfa")
                ap = aprovar_operacao_canal(
                    self.cfg,
                    s_helena,
                    canal="tiktok_ads",
                    campanha_id=rasc["campanha_id"],
                    revisao_id=rasc["revisao_id"],
                    fingerprint_sha256=rasc["fingerprint_sha256"],
                    acao="publicar_pausada",
                    marca_slug="produto-alfa",
                    conta_ref_hash=cfg_p["conta_ref_hash"],
                    teto_centavos=18000,
                    inicio_iso=rasc["spec"]["inicio"],
                    fim_iso=rasc["spec"]["fim"],
                    confirmar_explicitamente=True,
                    clock=lambda: CLOCK_BASE,
                )
                self.st_fake["overrides"][("tiktok_ads", "publicar_pausada")] = override_val
                with self.assertRaises(CanalAdsIncertoErro):
                    publicar_campanha_pausada_canal(
                        self.cfg,
                        s_helena,
                        canal="tiktok_ads",
                        campanha_id=rasc["campanha_id"],
                        revisao_id=rasc["revisao_id"],
                        fingerprint_sha256=rasc["fingerprint_sha256"],
                        aprovacao_id=ap["aprovacao_id"],
                        operacao_factory=self.tiktok_factory,
                        clock=lambda: CLOCK_BASE,
                    )
                self.st_fake["overrides"].clear()

                det = obter_detalhe_campanha_canal(
                    self.cfg, s_helena, canal="tiktok_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
                )
                self.assertEqual(det["campanha"]["status"], "pendente_conciliacao")
                self.assertEqual(det["criacao_parcial"]["campanha_pai_id"], "")
                self.assertTrue(det["exige_conferencia_externa"])
                self.assertFalse(det["pode_inspecionar_pai"])
                self.assertFalse(det["pode_conter_pai"])

                # Inspeção e contenção de pai são recusadas sem ID verificado
                with self.assertRaises(CanalAdsConflitoErro):
                    inspecionar_campanha_pai_canal(
                        self.cfg, s_helena, canal="tiktok_ads", campanha_id=rasc["campanha_id"], operacao_factory=self.tiktok_factory, clock=lambda: CLOCK_BASE
                    )
                with self.assertRaises(CanalAdsConflitoErro):
                    conter_campanha_pai_canal(
                        self.cfg,
                        s_helena,
                        canal="tiktok_ads",
                        campanha_id=rasc["campanha_id"],
                        confirmar_contencao=True,
                        operacao_factory=self.tiktok_factory,
                        clock=lambda: CLOCK_BASE,
                    )

                # Página HTML exibe instrução de conferência externa, sem declarar resolvido e sem vazar conta_id
                _, c_helena, sess_m = self._app_e_cliente("helena", "SenhaHelenaSegura!2026")
                r_html = c_helena.get(f"/anuncios/tiktok/{rasc['campanha_id']}", headers=self.get_hdrs)
                self.assertEqual(r_html.status_code, 200)
                self.assertIn("script-src 'none'", r_html.headers.get("Content-Security-Policy", ""))
                body = r_html.get_data(as_text=True)
                self.assertIn("Conferência externa obrigatória", body)
                self.assertIn("não declara este caso resolvido", body)
                self.assertNotIn(self.tiktok_conta, body)
                self.assertNotIn("(s)", body)
                doc = lxml_html.fromstring(body)
                self.assertEqual(doc.xpath("//*[@style]"), [])
                primaries = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
                self.assertEqual(len(primaries), 1)

                # Conciliação por nome via navegador é rejeitada com 400
                r_nome = c_helena.post(
                    f"/anuncios/tiktok/{rasc['campanha_id']}/inspecionar-pai",
                    data={"csrf_token": sess_m.csrf_token, "campanha_nome": f"Ambigua {caso}"},
                    headers=self.post_hdrs,
                )
                self.assertEqual(r_nome.status_code, 400)

                # Desconexão permanece bloqueada pois não há confirmação de pausa!
                with self.assertRaises(CanalAdsConflitoErro):
                    desautorizar_credencial_canal(
                        self.cfg, s_admin, canal="tiktok_ads", marca_dona_slug="minha-marca", confirmar_desautorizacao=True, clock=lambda: CLOCK_BASE
                    )

    # ------------------------------------------------------------------
    # Achado 3C: Wrapper estrito de pai na ponte + separação de marcas
    # ------------------------------------------------------------------

    def test_wrapper_estrito_pai_ponte_e_isolamento_marcas_privacidade(self) -> None:
        # 1. Wrapper OperacaoCanalPonte + _instanciar_operacao validam estritamente respostas de pai
        g_raw = _FakeAdaptadorContencao("google_ads", self.google_conta, self.st_fake)
        t_raw = _FakeAdaptadorContencao("tiktok_ads", self.tiktok_conta, self.st_fake)
        ponte_g = envolver_operacao("google_ads", g_raw, conta_id=self.google_conta)
        ponte_t = envolver_operacao("tiktok_ads", t_raw, conta_id=self.tiktok_conta)
        self.assertIsInstance(ponte_g, OperacaoCanalPonte)
        self.assertIsInstance(ponte_t, OperacaoCanalPonte)

        # Google aceita PAUSED/ENABLED e rejeita DISABLE/ENABLE (do TikTok)
        self.st_fake["overrides"][("google_ads", "inspecionar_campanha_pai")] = {
            "ok": True,
            "conta_id": self.google_conta,
            "id": "555111",
            "status": "DISABLE",
        }
        r_bad_g = ponte_g.inspecionar_campanha_pai("555111")
        self.assertFalse(r_bad_g["ok"])
        self.assertEqual(r_bad_g["codigo"], "status_pai_invalido")

        # TikTok aceita DISABLE/ENABLE e rejeita PAUSED/ENABLED (do Google)
        self.st_fake["overrides"][("tiktok_ads", "inspecionar_campanha_pai")] = {
            "ok": True,
            "conta_id": self.tiktok_conta,
            "id": "666222",
            "status": "PAUSED",
        }
        r_bad_t = ponte_t.inspecionar_campanha_pai("666222")
        self.assertFalse(r_bad_t["ok"])
        self.assertEqual(r_bad_t["codigo"], "status_pai_invalido")

        # conter_campanha_pai rejeita status ENABLED (Google) e ENABLE (TikTok)
        self.st_fake["overrides"][("google_ads", "conter_campanha_pai")] = {
            "ok": True,
            "conta_id": self.google_conta,
            "id": "555111",
            "status": "ENABLED",
        }
        r_nao_pau = ponte_g.conter_campanha_pai("555111")
        self.assertFalse(r_nao_pau["ok"])
        self.assertEqual(r_nao_pau["codigo"], "contencao_pai_nao_pausada")

        # Rejeita conta_id divergente, id divergente e método mutante em inspeção
        self.st_fake["overrides"][("google_ads", "inspecionar_campanha_pai")] = {
            "ok": True,
            "conta_id": self.google_conta_2,
            "id": "555111",
            "status": "PAUSED",
        }
        self.assertEqual(ponte_g.inspecionar_campanha_pai("555111")["codigo"], "conta_divergente")

        self.st_fake["overrides"][("google_ads", "inspecionar_campanha_pai")] = {
            "ok": True,
            "conta_id": self.google_conta,
            "id": "outro-id",
            "status": "PAUSED",
        }
        self.assertEqual(ponte_g.inspecionar_campanha_pai("555111")["codigo"], "id_divergente")

        self.st_fake["overrides"][("tiktok_ads", "inspecionar_campanha_pai")] = {
            "ok": True,
            "conta_id": self.tiktok_conta,
            "id": "666222",
            "status": "DISABLE",
            "metodos_http_usados": ["POST"],
        }
        self.assertEqual(ponte_t.inspecionar_campanha_pai("666222")["codigo"], "inspecao_pai_nao_somente_leitura")

        # Proxy de _instanciar_operacao com fábrica simulada aplica a mesma validação estrita
        self.st_fake["overrides"].clear()
        proxy_g = _instanciar_operacao(
            "google_ads", self.cred_google, self.google_conta, operacao_factory=self.google_factory
        )
        ok_g = proxy_g.conter_campanha_pai("555111")
        self.assertTrue(ok_g["ok"])
        self.assertEqual(ok_g["status"], "PAUSED")
        self.assertEqual(ok_g["conta_id"], self.google_conta)

        # Adaptador sem método de pai falha fechado
        class _SemMetodoPai:
            conta_id = self.google_conta
            verificar_conta = validar = publicar_pausada = inspecionar = ativar = pausar = metricas = lambda *a, **kw: {"ok": True}

        ponte_sem = envolver_operacao("google_ads", _SemMetodoPai(), conta_id=self.google_conta)
        self.assertFalse(ponte_sem.conter_campanha_pai("555111")["ok"])
        self.assertEqual(ponte_sem.conter_campanha_pai("555111")["codigo"], "metodo_pai_indisponivel")

        # 2. Separação estrita entre marcas (aprov_beta não acessa/inspeciona/contém campanha de produto-alfa)
        self._conectar("google_ads")
        s_ed = self._sessao("editor_alfa", "SenhaEditorSegura!2026")
        s_helena = self._sessao("helena", "SenhaHelenaSegura!2026")
        s_beta = self._sessao("aprov_beta", "SenhaBetaSegura!2026")

        rasc = criar_rascunho_canal(
            self.cfg,
            s_ed,
            canal="google_ads",
            marca_slug="produto-alfa",
            nome="Campanha Isolamento",
            url_destino="https://alfa.exemplo.com.br/iso",
            teto_centavos=12000,
            inicio="2026-12-15T00:00:00-03:00",
            fim="2026-12-22T23:59:59-03:00",
            detalhes=_detalhes_google_ok(),
            clock=lambda: CLOCK_BASE,
        )
        validar_revisao_no_provedor(
            self.cfg, s_ed, canal="google_ads", campanha_id=rasc["campanha_id"], operacao_factory=self.google_factory, clock=lambda: CLOCK_BASE
        )
        cfg_p = obter_configuracao_canal_publica(self.cfg, s_helena, canal="google_ads", marca_slug="produto-alfa")
        ap = aprovar_operacao_canal(
            self.cfg,
            s_helena,
            canal="google_ads",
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
        self.st_fake["overrides"][("google_ads", "publicar_pausada")] = {
            "ok": False,
            "parcial": True,
            "incerto": True,
            "conta_id": self.google_conta,
            "id": "999777555",
            "etapa_falha": "readback_pos_publicacao_divergente",
        }
        with self.assertRaises(CanalAdsIncertoErro):
            publicar_campanha_pausada_canal(
                self.cfg,
                s_helena,
                canal="google_ads",
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap["aprovacao_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        self.st_fake["overrides"].clear()

        with self.assertRaises(CanalAdsNaoEncontradoErro):
            inspecionar_campanha_pai_canal(
                self.cfg, s_beta, canal="google_ads", campanha_id=rasc["campanha_id"], operacao_factory=self.google_factory, clock=lambda: CLOCK_BASE
            )
        with self.assertRaises(CanalAdsNaoEncontradoErro):
            conter_campanha_pai_canal(
                self.cfg,
                s_beta,
                canal="google_ads",
                campanha_id=rasc["campanha_id"],
                confirmar_contencao=True,
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Produto não dono (produto-alfa) nunca recebe conta_id no detalhe nem no HTML
        det_alfa = obter_detalhe_campanha_canal(
            self.cfg, s_helena, canal="google_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
        )
        dump_alfa = json.dumps(det_alfa)
        self.assertNotIn(self.google_conta, dump_alfa)
        self.assertNotIn("554-433-2211", dump_alfa)


def _exec_sql(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(sql, params)


if __name__ == "__main__":
    unittest.main()
