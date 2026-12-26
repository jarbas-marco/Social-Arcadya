"""Testes de integração de contrato entre o core (`app/anuncios_canais.py`),
a ponte (`app/ads_canais_ponte.py`) e os adaptadores reais
(`app/google_ads_operacao.py` e `app/tiktok_ads_operacao.py`) contra as fixtures
de transporte HTTP oficiais (`FakeGoogleAdsServer` e `ServidorTikTokSintetico`).

100% offline, isolados em diretório temporário, sem credenciais reais ou rede.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from app.ads_canais_alcada import ARQUIVO as ARQUIVO_ALCADA_CANAIS
from app.ads_canais_ponte import (
    ErroContratoCanalAds,
    OperacaoCanalPonte,
    calcular_hash_json_canonico,
    criar_operacao_factory,
    envolver_operacao,
    traduzir_spec_google_ads,
    traduzir_spec_tiktok_ads,
    validar_integridade_recibo_persistido,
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
    inspecionar_campanha_canal,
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
from app.google_ads_operacao import GoogleAdsOperacao
from app.marcas import criar_marca
from app.tiktok_ads_operacao import BUDGET_MODE_TOTAL, STATUS_ATIVO, STATUS_PAUSADO, TikTokAdsOperacao

from tests.test_google_ads_operacao import (
    FakeGoogleAdsServer,
    _SYN_CLIENT_SECRET as G_SYN_CLIENT_SECRET,
    _SYN_DEV_TOKEN as G_SYN_DEV_TOKEN,
    _SYN_REFRESH_TOKEN as G_SYN_REFRESH_TOKEN,
)
from tests.test_tiktok_ads_operacao import (
    BC_ID as TT_BC_ID,
    CONTA_ID as TT_CONTA_ID,
    IDENTITY_ID as TT_IDENTITY_ID,
    ServidorTikTokSintetico,
    TOKEN_SINTETICO as TT_TOKEN_SINTETICO,
    VIDEO_ID as TT_VIDEO_ID,
    _resp_tiktok,
)

CLOCK_BASE = dt.datetime(2026, 12, 10, 15, 0, 0, tzinfo=dt.timezone.utc).timestamp()
GOOGLE_CONTA_ID = "1234567890"
TT_USER_IDENTITY_ID = "7200000000000000222"
TT_AUTH_CODE_IDENTITY_ID = "7200000000000000333"


def _cred_google_sintetica() -> dict[str, str]:
    return {
        "client_id": "1234567890-app.apps.googleusercontent.com",
        "client_secret": G_SYN_CLIENT_SECRET,
        "refresh_token": G_SYN_REFRESH_TOKEN,
        "developer_token": G_SYN_DEV_TOKEN,
        "login_customer_id": "9998887777",
    }


def _cred_tiktok_sintetica() -> dict[str, str]:
    return {
        "access_token": TT_TOKEN_SINTETICO,
        "app_id": "7000111222333",
        "secret": "segredo-sintetico-tt-op",
    }


def _detalhes_google_core(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "formato": "search_responsiva",
        "palavras_chave": ["cafe especial em graos", "como moer cafe em casa"],
        "correspondencia": "frase",
        "palavras_negativas": ["gratis", "planilha gratuita"],
        "titulos": [
            "Cafe Fresco em Graos",
            "Moa na Hora em Casa",
            "Teste o Café Aurora Hoje",
        ],
        "descricoes": [
            "Receba graos torrados na semana e prepare o cafe do seu jeito todo dia.",
            "Comece agora e mantenha casa, contas e agenda sob controle.",
        ],
        "caminho_exibicao_1": "agenda",
        "caminho_exibicao_2": "assinatura",
        "paises": ["BR"],
        "idioma": "pt",
        "estrategia_lance": "maximizar_cliques",
        "cpc_maximo_centavos": 250,
    }
    base.update(overrides)
    return base


def _spec_tiktok_alinhado(**overrides: Any) -> dict[str, Any]:
    det_override = overrides.pop("detalhes", None)
    spec: dict[str, Any] = {
        "marca": "cafe-aurora",
        "nome": "Trafego Aurora Video Dez26",
        "url": "https://aurora.exemplo.com.br/oferta-tiktok",
        "inicio": "2026-12-15T09:00:00-03:00",
        "fim": "2026-12-22T20:59:59-03:00",
        "teto_centavos": 50000,
        "detalhes": {
            "formato": "trafego_video_existente",
            "video_id": TT_VIDEO_ID,
            "identidade_tipo": "conta_tiktok",
            "identidade_nome": "Café Aurora Perfil",
            "identidade_id": TT_USER_IDENTITY_ID,
            "texto_anuncio": "Prepare um café melhor em casa com o Café Aurora.",
            "cta": "DOWNLOAD",
            "paises": ["BR"],
            "faixa_etaria": "25_34",
            "idioma": "",
        },
    }
    if isinstance(det_override, dict):
        spec["detalhes"].update(det_override)
    elif det_override is not None:
        spec["detalhes"] = det_override
    spec.update(overrides)
    return spec


class _AmbienteCoreTeste:
    """Fixture isolada do core `anuncios_canais.py` com SQLite temporário e alçadas."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg_dir = root / "config"
        self.state_dir = root / "state"
        self.media_dir = root / "media"
        self.cfg_dir.mkdir(mode=0o700)
        self.state_dir.mkdir(mode=0o700)
        self.media_dir.mkdir(mode=0o700)
        gerar_segredos(self.cfg_dir)

        self.cfg = load_config(
            {
                "SOCIAL_CONFIG_DIR": str(self.cfg_dir),
                "SOCIAL_STATE_DIR": str(self.state_dir),
                "SOCIAL_MEDIA_DIR": str(self.media_dir),
                "SOCIAL_PUBLIC_URL": "https://social.teste.local",
                "SOCIAL_HOST": "social.teste.local",
                "SOCIAL_REQUIRE_HTTPS": "1",
            }
        )
        init_db(self.cfg.db_path)

        self.m_dona = criar_marca(self.cfg.db_path, slug="minha-marca", nome="Minha Marca Central")
        self.m_aurora = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")

        criar_usuario(
            self.cfg.db_path,
            username="admin_tec",
            senha="SenhaAdminSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "cafe-aurora"],
            nome="Admin Técnico",
        )
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaHelenaSegura!2026",
            papel="aprovador",
            marcas_slugs=["minha-marca", "cafe-aurora"],
            nome="Helena",
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_aurora",
            senha="SenhaEditorSegura!2026",
            papel="editor",
            marcas_slugs=["cafe-aurora"],
            nome="Editor Aurora",
        )

        arq = self.cfg_dir / ARQUIVO_ALCADA_CANAIS
        arq.write_text(
            json.dumps(
                {
                    "versao": 1,
                    "google_ads": {
                        "contas": [GOOGLE_CONTA_ID],
                        "administrar_conta": ["admin_tec"],
                        "autorizar_verba": ["helena"],
                    },
                    "tiktok_ads": {
                        "contas": [TT_CONTA_ID],
                        "administrar_conta": ["admin_tec"],
                        "autorizar_verba": ["helena"],
                    },
                }
            ),
            encoding="utf-8",
        )
        arq.chmod(0o600)

        _, self.s_admin = autenticar_usuario(
            self.cfg, username="admin_tec", senha="SenhaAdminSegura!2026", ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        _, self.s_helena = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaHelenaSegura!2026", ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )
        _, self.s_editor = autenticar_usuario(
            self.cfg, username="editor_aurora", senha="SenhaEditorSegura!2026", ip="127.0.0.1", clock=lambda: CLOCK_BASE
        )

    def cleanup(self) -> None:
        self._tmp.cleanup()


def _preparar_servidor_tiktok() -> ServidorTikTokSintetico:
    srv = ServidorTikTokSintetico(conta_id=TT_CONTA_ID)
    srv.identidades.extend(
        [
            {
                "identity_id": TT_USER_IDENTITY_ID,
                "identity_type": "TT_USER",
                "display_name": "Café Aurora Perfil",
                "available_status": "AVAILABLE",
            },
            {
                "identity_id": TT_AUTH_CODE_IDENTITY_ID,
                "identity_type": "AUTH_CODE",
                "display_name": "Café Aurora Criador",
                "available_status": "AVAILABLE",
            },
        ]
    )
    return srv


class TestAdsCanaisPonteIntegracaoReal(unittest.TestCase):
    def setUp(self) -> None:
        self.env = _AmbienteCoreTeste()
        self.addCleanup(self.env.cleanup)
        self.google_srv = FakeGoogleAdsServer(GOOGLE_CONTA_ID)
        self.tiktok_srv = _preparar_servidor_tiktok()
        self.google_factory = criar_operacao_factory(
            "google_ads", transport=self.google_srv.transport, clock=lambda: CLOCK_BASE
        )
        self.tiktok_factory = criar_operacao_factory(
            "tiktok_ads", transport=self.tiktok_srv
        )

    # ------------------------------------------------------------------
    # 1. Google Ads Search: fluxo ponta a ponta REAL (Core -> Ponte -> GoogleAdsOperacao -> FakeGoogleAdsServer)
    # ------------------------------------------------------------------

    def test_google_ads_fluxo_completo_core_ponte_adaptador_real(self) -> None:
        # 1. Conectar e testar credencial operacional real
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            conta_id=GOOGLE_CONTA_ID,
            credencial=_cred_google_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        res_teste = executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_teste["ok"])
        self.assertEqual(res_teste["moeda"], "BRL")
        self.assertEqual(res_teste["fuso"], "America/Sao_Paulo")
        self.assertEqual(res_teste["status"], "ENABLED")

        # 2. Montar rascunho REAL no core (formato humano da UI: titulos, descricoes, palavras_chave, correspondencia)
        rasc = criar_rascunho_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            marca_slug="cafe-aurora",
            nome="Aurora Search Dez26",
            url_destino="https://aurora.exemplo.com.br/assinar",
            teto_centavos=50000,
            inicio="2026-12-15T00:00:00-03:00",
            fim="2026-12-29T23:59:59-03:00",
            detalhes=_detalhes_google_core(),
            clock=lambda: CLOCK_BASE,
        )
        cid_local = rasc["campanha_id"]
        rev_id = rasc["revisao_id"]
        fp = rasc["fingerprint_sha256"]

        # 3. Validar no provedor (validateOnly=true, zero criação)
        res_val = validar_revisao_no_provedor(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            campanha_id=cid_local,
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_val["ok"])
        self.assertIn("validateOnly=true", res_val["detalhe"])
        self.assertEqual(len(self.google_srv.campaigns), 0)
        self.assertEqual(len(self.google_srv.mutate_calls), 1)
        self.assertTrue(self.google_srv.mutate_calls[0]["validateOnly"])

        # 4. Aprovar e publicar pausada
        det_antes = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="google_ads", campanha_id=cid_local, clock=lambda: CLOCK_BASE
        )
        ap_pub = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            acao="publicar_pausada",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det_antes["revisao"]["inicio_iso"],
            fim_iso=det_antes["revisao"]["fim_iso"],
            conta_ref_hash=det_antes["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_pub = publicar_campanha_pausada_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            aprovacao_id=ap_pub["aprovacao_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pub["ok"])
        self.assertEqual(res_pub["status"], "pausada")
        camp_nativa_id = res_pub["campanha_nativa_id"]

        # Conferir no servidor Google sintético que TODOS os campos aprovados chegaram intactos
        camp_rem = self.google_srv.campaigns[camp_nativa_id]
        bud_rem = self.google_srv.budgets[camp_rem["campaignBudget"]]
        self.assertEqual(camp_rem["status"], "PAUSED")
        self.assertEqual(camp_rem["advertisingChannelType"], "SEARCH")
        self.assertEqual(bud_rem["period"], "CUSTOM_PERIOD")
        self.assertEqual(bud_rem["totalAmountMicros"], "500000000")
        self.assertNotIn("amountMicros", bud_rem)
        self.assertFalse(bud_rem["explicitlyShared"])
        self.assertEqual(camp_rem["targetSpend"]["cpcBidCeilingMicros"], "2500000")

        kws_rem = [
            (c["keyword"]["text"], c["keyword"]["matchType"])
            for c in self.google_srv.ad_group_criteria.values()
        ]
        self.assertCountEqual(
            kws_rem,
            [
                ("cafe especial em graos", "PHRASE"),
                ("como moer cafe em casa", "PHRASE"),
            ],
        )
        ad_rem = next(iter(self.google_srv.ad_group_ads.values()))
        rsa = ad_rem["ad"]["responsiveSearchAd"]
        self.assertEqual([h["text"] for h in rsa["headlines"]], _detalhes_google_core()["titulos"])
        self.assertEqual([d["text"] for d in rsa["descriptions"]], _detalhes_google_core()["descricoes"])
        self.assertEqual(rsa["path1"], "agenda")
        self.assertEqual(rsa["path2"], "assinatura")

        # Conferir recibo persistido no SQLite (sem truncamento e com vinculo_ponte íntegro)
        with connect(self.env.cfg.db_path) as conn:
            row_camp = conn.execute(
                "SELECT recibo_nativo_json FROM ads_canais_campanhas WHERE id = ?",
                (cid_local,),
            ).fetchone()
        rec_db = json.loads(row_camp["recibo_nativo_json"])
        self.assertEqual(rec_db["vinculo_ponte"]["core_spec_sha256"], fp)
        self.assertEqual(
            rec_db["vinculo_ponte"]["recibo_sha256"],
            calcular_hash_json_canonico(rec_db["recibo"]),
        )

        # 5. Inspecionar status pausado
        res_insp1 = inspecionar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_insp1["ok"])
        self.assertEqual(res_insp1["status"], "pausada")

        # 6. Aprovar ativação e ativar (conferência remota + mutação ENABLED + readback)
        ap_atv = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            acao="ativar",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det_antes["revisao"]["inicio_iso"],
            fim_iso=det_antes["revisao"]["fim_iso"],
            conta_ref_hash=det_antes["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_atv = ativar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            aprovacao_id=ap_atv["aprovacao_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_atv["ok"])
        self.assertEqual(res_atv["status"], "ativa")
        self.assertEqual(self.google_srv.campaigns[camp_nativa_id]["status"], "ENABLED")

        # 7. Pausar campanha e conferir que recibo + vinculo_ponte continuam intactos e permitem retomar
        res_pau = pausar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pau["ok"])
        self.assertEqual(res_pau["status"], "pausada")

        # Após pausa no Google Ads, campaign=PAUSED enquanto adGroup/adGroupAd seguem ENABLED:
        # inspecionar deve confirmar 'pausada' e permitir retomar sem falso bloqueio.
        res_insp_pos_pausa = inspecionar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_insp_pos_pausa["ok"])
        self.assertEqual(res_insp_pos_pausa["status"], "pausada")

        ap_ret = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            acao="retomar",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det_antes["revisao"]["inicio_iso"],
            fim_iso=det_antes["revisao"]["fim_iso"],
            conta_ref_hash=det_antes["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_ret = ativar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp,
            aprovacao_id=ap_ret["aprovacao_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_ret["ok"])
        self.assertEqual(res_ret["status"], "ativa")

        # 8. Consultar métricas reais (sem zerar gasto_centavos/impressoes/cliques/conversoes!)
        self.google_srv.metrics_rows = [
            {
                "campaign": {"id": camp_nativa_id, "name": "Aurora Search Dez26", "status": "ENABLED"},
                "segments": {"date": "2026-12-16"},
                "metrics": {
                    "impressions": "1500",
                    "clicks": "85",
                    "costMicros": "123400000",  # R$ 123,40 -> 12340 centavos
                    "conversions": 6.5,
                    "conversionsValue": 650.0,
                },
            }
        ]
        res_met = consultar_metricas_campanha_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            campanha_id=cid_local,
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_met["ok"])
        self.assertEqual(res_met["gasto_centavos"], 12340)
        self.assertEqual(res_met["gasto_reais"], 123.4)
        self.assertEqual(res_met["impressoes"], 1500)
        self.assertEqual(res_met["cliques"], 85)
        self.assertEqual(res_met["conversoes"], 6.5)
        self.assertEqual(res_met["inicio"], "2026-12-15")
        self.assertEqual(res_met["fim"], "2026-12-29")

    def test_google_ads_cpc_manual_mapeia_manual_cpc_e_bid_no_grupo(self) -> None:
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            conta_id=GOOGLE_CONTA_ID,
            credencial=_cred_google_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        rasc = criar_rascunho_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            marca_slug="cafe-aurora",
            nome="Aurora CPC Manual Dez26",
            url_destino="https://aurora.exemplo.com.br/assinar",
            teto_centavos=30000,
            inicio="2026-12-15T00:00:00-03:00",
            fim="2026-12-25T23:59:59-03:00",
            detalhes=_detalhes_google_core(
                estrategia_lance="cpc_manual",
                cpc_maximo_centavos=180,
                correspondencia="exata",
                paises=["BR", "PT"],
                idioma="pt",
            ),
            clock=lambda: CLOCK_BASE,
        )
        res_val = validar_revisao_no_provedor(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_val["ok"])

        det = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="google_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
        )
        ap = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="cafe-aurora",
            teto_centavos=30000,
            inicio_iso=det["revisao"]["inicio_iso"],
            fim_iso=det["revisao"]["fim_iso"],
            conta_ref_hash=det["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_pub = publicar_campanha_pausada_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            aprovacao_id=ap["aprovacao_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pub["ok"])
        camp_rem = self.google_srv.campaigns[res_pub["campanha_nativa_id"]]
        self.assertEqual(camp_rem["biddingStrategyType"], "MANUAL_CPC")
        self.assertFalse(camp_rem["manualCpc"]["enhancedCpcEnabled"])
        ag_rem = next(iter(self.google_srv.ad_groups.values()))
        self.assertEqual(ag_rem["cpcBidMicros"], "1800000")
        geo_rns = sorted(
            cc["location"]["geoTargetConstant"]
            for cc in self.google_srv.campaign_criteria.values()
            if "location" in cc
        )
        self.assertEqual(geo_rns, ["geoTargetConstants/2076", "geoTargetConstants/2620"])

    # ------------------------------------------------------------------
    # 2. TikTok Ads Tráfego: bloqueio honesto de desvios da UI + fluxo completo REAL
    # ------------------------------------------------------------------

    def test_tiktok_rascunho_snapshot_ui_atual_falha_fechado_por_conta_customizada_e_idioma(self) -> None:
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            conta_id=TT_CONTA_ID,
            credencial=_cred_tiktok_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        # O core rejeita antes de salvar uma promessa que a rede não suporta.
        antes = len(self.tiktok_srv.chamadas)
        for dados, texto in (({"identidade_tipo":"conta_customizada","identidade_id":"","idioma":"todos"},"identidade"),
                             ({"identidade_tipo":"conta_tiktok","identidade_id":TT_USER_IDENTITY_ID,"idioma":"pt"},"idioma")):
            with self.subTest(texto=texto), self.assertRaises(CanalAdsErro) as exc:
                criar_rascunho_canal(self.env.cfg,self.env.s_editor,canal="tiktok_ads",marca_slug="cafe-aurora",
                    nome="Revisão não suportada",url_destino="https://example.test/produto",teto_centavos=50000,
                    inicio="2026-12-15T09:00:00-03:00",fim="2026-12-22T20:59:59-03:00",
                    detalhes={**_spec_tiktok_alinhado()["detalhes"],**dados},clock=lambda:CLOCK_BASE)
            self.assertIn(texto,str(exc.exception).lower())
        self.assertEqual(len(self.tiktok_srv.chamadas),antes)

    def test_tiktok_ads_fluxo_completo_core_ponte_adaptador_real_pos_alinhamento_ui(self) -> None:
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            conta_id=TT_CONTA_ID,
            credencial=_cred_tiktok_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        res_teste = executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_teste["ok"])
        self.assertEqual(res_teste["moeda"], "BRL")
        self.assertEqual(res_teste["fuso"], "America/Sao_Paulo")
        self.assertEqual(res_teste["status"], "STATUS_ENABLE")

        # Rascunho com os campos reais da UI; nunca reescrever o banco em teste.
        # (idioma="" em vez de forçar "pt" sem suporte a languages no TikTokAdsOperacao).
        rasc = criar_rascunho_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="tiktok_ads",
            marca_slug="cafe-aurora",
            nome="Trafego Aurora Video Dez26",
            url_destino="https://aurora.exemplo.com.br/oferta-tiktok",
            teto_centavos=50000,
            inicio="2026-12-15T09:00:00-03:00",
            fim="2026-12-22T20:59:59-03:00",
            detalhes={
                "formato": "trafego_video_existente",
                "video_id": TT_VIDEO_ID,
                "identidade_tipo": "conta_tiktok",
                "identidade_nome": "Café Aurora Perfil",
                "identidade_id": TT_USER_IDENTITY_ID,
                "texto_anuncio": "Prepare um café melhor em casa com o Café Aurora.",
                "cta": "DOWNLOAD",
                "paises": ["BR"],
                "faixa_etaria": "25_34",
                "idioma": "todos",
            },
            clock=lambda: CLOCK_BASE,
        )
        cid_local = rasc["campanha_id"]
        rev_id = rasc["revisao_id"]

        fp_alinhado = rasc["fingerprint_sha256"]

        # 1. Validar no provedor (TikTok SEM validate_only -> apenas GETs, ZERO POSTs!)
        self.tiktok_srv.chamadas.clear()
        res_val = validar_revisao_no_provedor(
            self.env.cfg,
            self.env.s_editor,
            canal="tiktok_ads",
            campanha_id=cid_local,
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_val["ok"])
        self.assertIn("sem validate_only", res_val["detalhe"])
        self.assertTrue(all(c["method"] == "GET" for c in self.tiktok_srv.chamadas))
        self.assertEqual(
            [c["endpoint"] for c in self.tiktok_srv.chamadas],
            ["advertiser/info/", "identity/get/", "file/video/ad/info/"],
        )

        # 2. Aprovar e publicar pausada
        det_antes = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="tiktok_ads", campanha_id=cid_local, clock=lambda: CLOCK_BASE
        )
        ap_pub = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp_alinhado,
            acao="publicar_pausada",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det_antes["revisao"]["inicio_iso"],
            fim_iso=det_antes["revisao"]["fim_iso"],
            conta_ref_hash=det_antes["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_pub = publicar_campanha_pausada_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp_alinhado,
            aprovacao_id=ap_pub["aprovacao_id"],
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pub["ok"])
        self.assertEqual(res_pub["status"], "pausada")
        camp_nativa_id = res_pub["campanha_nativa_id"]

        # Verificar payloads reais criados no ServidorTikTokSintetico
        camp_tt = self.tiktok_srv.campanhas[camp_nativa_id]
        self.assertEqual(camp_tt["operation_status"], STATUS_PAUSADO)
        self.assertEqual(camp_tt["budget_mode"], BUDGET_MODE_TOTAL)
        self.assertFalse(camp_tt["budget_optimize_on"])
        self.assertEqual(camp_tt["budget"], 500.0)
        grp_tt = next(g for g in self.tiktok_srv.grupos.values() if g["campaign_id"] == camp_nativa_id)
        self.assertEqual(grp_tt["age_groups"], ["AGE_25_34"])
        self.assertEqual(grp_tt["location_ids"], ["3469034"])
        ad_tt = next(a for a in self.tiktok_srv.anuncios.values() if a["campaign_id"] == camp_nativa_id)
        self.assertEqual(ad_tt["video_id"], TT_VIDEO_ID)
        self.assertEqual(ad_tt["identity_id"], TT_USER_IDENTITY_ID)
        self.assertEqual(ad_tt["identity_type"], "TT_USER")
        self.assertEqual(ad_tt["call_to_action"], "DOWNLOAD_NOW")

        # 3. Inspecionar (ponte normaliza status='DISABLE' -> core reconhece 'pausada')
        res_insp = inspecionar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_insp["ok"])
        self.assertEqual(res_insp["status"], "pausada")
        self.assertEqual(res_insp["estado_remoto"]["status"], STATUS_PAUSADO)

        # 4. Aprovar e ativar
        ap_atv = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp_alinhado,
            acao="ativar",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det_antes["revisao"]["inicio_iso"],
            fim_iso=det_antes["revisao"]["fim_iso"],
            conta_ref_hash=det_antes["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        res_atv = ativar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            revisao_id=rev_id,
            fingerprint_sha256=fp_alinhado,
            aprovacao_id=ap_atv["aprovacao_id"],
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_atv["ok"])
        self.assertEqual(res_atv["status"], "ativa")
        self.assertEqual(self.tiktok_srv.campanhas[camp_nativa_id]["operation_status"], STATUS_ATIVO)

        # 5. Pausar e confirmar que outra campanha da conta não foi tocada
        res_pau = pausar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=cid_local,
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_pau["ok"])
        self.assertEqual(res_pau["status"], "pausada")
        self.assertEqual(
            self.tiktok_srv.campanhas[self.tiktok_srv.campanha_externa_id]["operation_status"],
            STATUS_ATIVO,
        )

        # 6. Consultar métricas reais (sem zerar!)
        self.tiktok_srv.relatorios = [
            {
                "dimensions": {"campaign_id": camp_nativa_id, "stat_time_day": "2026-12-16 00:00:00"},
                "metrics": {
                    "campaign_name": "Trafego Aurora Video Dez26",
                    "spend": "87.65",
                    "impressions": "4200",
                    "clicks": "164",
                    "reach": "3900",
                    "conversion": "9",
                },
            }
        ]
        res_met = consultar_metricas_campanha_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="tiktok_ads",
            campanha_id=cid_local,
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertTrue(res_met["ok"])
        self.assertEqual(res_met["gasto_centavos"], 8765)
        self.assertEqual(res_met["gasto_reais"], 87.65)
        self.assertEqual(res_met["impressoes"], 4200)
        self.assertEqual(res_met["cliques"], 164)
        self.assertEqual(res_met["conversoes"], 9.0)
        self.assertEqual(res_met["inicio"], "2026-12-15")
        self.assertEqual(res_met["fim"], "2026-12-22")

    def test_tiktok_bc_auth_tt_e_spark_ad_auth_code_e_divergencia_display_name(self) -> None:
        # BC_AUTH_TT via ponte + adaptador real com identity_authorized_bc_id
        ponte_bc = envolver_operacao(
            "tiktok_ads",
            TikTokAdsOperacao(
                {**_cred_tiktok_sintetica(), "identity_authorized_bc_id": TT_BC_ID},
                TT_CONTA_ID,
                transport=self.tiktok_srv,
            ),
        )
        spec_bc = _spec_tiktok_alinhado(
            detalhes={
                "identidade_tipo": "BC_AUTH_TT",
                "identidade_id": TT_IDENTITY_ID,
                "identidade_nome": "Café Aurora Oficial",
                "identity_authorized_bc_id": TT_BC_ID,
            }
        )
        res_val_bc = ponte_bc.validar(spec_bc)
        self.assertTrue(res_val_bc["ok"])
        self.assertFalse(res_val_bc["prova_nativa"]["validate_only_remoto"])
        self.assertEqual(res_val_bc["prova_nativa"]["metodos_http"], ["GET"])

        # Se identidade_nome divergir do display_name real -> falha fechado em validar E publicar_pausada sem POST!
        spec_nome_errado = _spec_tiktok_alinhado(
            detalhes={
                "identidade_tipo": "BC_AUTH_TT",
                "identidade_id": TT_IDENTITY_ID,
                "identidade_nome": "Outra Marca Qualquer",
                "identity_authorized_bc_id": TT_BC_ID,
            }
        )
        self.tiktok_srv.chamadas.clear()
        res_val_err = ponte_bc.validar(spec_nome_errado)
        self.assertFalse(res_val_err["ok"])
        self.assertEqual(res_val_err["codigo"], "identidade_nome_divergente")

        self.tiktok_srv.chamadas.clear()
        res_pub_err = ponte_bc.publicar_pausada(spec_nome_errado)
        self.assertFalse(res_pub_err["ok"])
        self.assertEqual(res_pub_err["codigo"], "identidade_nome_divergente")
        self.assertTrue(all(c["method"] == "GET" for c in self.tiktok_srv.chamadas))

        # spark_ad -> AUTH_CODE validado contra identity/get/
        spec_spark = _spec_tiktok_alinhado(
            detalhes={
                "identidade_tipo": "spark_ad",
                "identidade_id": TT_AUTH_CODE_IDENTITY_ID,
                "identidade_nome": "Café Aurora Criador",
            }
        )
        res_spark = ponte_bc.validar(spec_spark)
        self.assertTrue(res_spark["ok"])

    # ------------------------------------------------------------------
    # 3. Testes fail-closed de schema, divergência remota, falha parcial e vínculo de recibo
    # ------------------------------------------------------------------

    def test_traducao_fail_closed_sem_descartar_ou_ampliar_google_e_tiktok(self) -> None:
        base_g = {
            "marca": "cafe-aurora",
            "nome": "Campanha Google Valida",
            "url": "https://aurora.exemplo.com.br/assinar",
            "inicio": "2026-12-15T00:00:00-03:00",
            "fim": "2026-12-25T23:59:59-03:00",
            "teto_centavos": 10000,
            "detalhes": _detalhes_google_core(),
        }
        # Google: caminho_exibicao_2 sem caminho_exibicao_1 -> falha fechado
        g_c2 = copy.deepcopy(base_g)
        g_c2["detalhes"]["caminho_exibicao_1"] = ""
        g_c2["detalhes"]["caminho_exibicao_2"] = "assinatura"
        with self.assertRaises(ErroContratoCanalAds) as c2:
            traduzir_spec_google_ads(g_c2)
        self.assertEqual(c2.exception.campo, "detalhes.caminho_exibicao_2")

        # Google: cpc_maximo_centavos > teto_centavos -> falha fechado (nunca reduz)
        g_cpc = copy.deepcopy(base_g)
        g_cpc["detalhes"]["cpc_maximo_centavos"] = 20000
        with self.assertRaises(ErroContratoCanalAds):
            traduzir_spec_google_ads(g_cpc)

        # Google: país sem mapeamento oficial -> falha fechado (nunca cai para BR)
        g_pais = copy.deepcopy(base_g)
        g_pais["detalhes"]["paises"] = ["ZZ"]
        with self.assertRaises(ErroContratoCanalAds) as cp:
            traduzir_spec_google_ads(g_pais)
        self.assertEqual(cp.exception.codigo, "pais_nao_mapeado")

        # Google: nome fora de 3..128 -> falha fechado (nunca trunca)
        g_nome = copy.deepcopy(base_g)
        g_nome["nome"] = "A" * 140
        with self.assertRaises(ErroContratoCanalAds):
            traduzir_spec_google_ads(g_nome)

        # Google: chave de orçamento diário -> bloqueado
        g_diario = copy.deepcopy(base_g)
        g_diario["detalhes"]["daily_budget"] = 1000
        with self.assertRaises(ErroContratoCanalAds) as cd:
            traduzir_spec_google_ads(g_diario)
        self.assertEqual(cd.exception.codigo, "orcamento_diario_proibido")

        # Google: janela fora de 3..90 dias (ex.: 2 dias) falha fechado no adaptador real
        ponte_g = self.google_factory(_cred_google_sintetica(), GOOGLE_CONTA_ID)
        g_curta = copy.deepcopy(base_g)
        g_curta["inicio"] = "2026-12-15T00:00:00-03:00"
        g_curta["fim"] = "2026-12-16T23:59:59-03:00"  # 2 dias inclusivos
        res_curta = ponte_g.validar(g_curta)
        self.assertFalse(res_curta["ok"])
        self.assertEqual(res_curta["codigo"], "periodo_fora_garantia_teto_total")

        # TikTok: conta_customizada -> bloqueado
        tt_cust = _spec_tiktok_alinhado(detalhes={"identidade_tipo": "conta_customizada", "identidade_id": ""})
        with self.assertRaises(ErroContratoCanalAds) as tc:
            traduzir_spec_tiktok_ads(tt_cust)
        self.assertEqual(tc.exception.codigo, "identidade_tipo_nao_suportado")

        # TikTok: idioma="en" -> bloqueado (não amplia audiência silenciosamente)
        tt_lang = _spec_tiktok_alinhado(detalhes={"idioma": "en"})
        with self.assertRaises(ErroContratoCanalAds) as tl:
            traduzir_spec_tiktok_ads(tt_lang)
        self.assertEqual(tl.exception.codigo, "idioma_nao_suportado_tiktok")

        # TikTok: país não mapeado -> bloqueado (não cai para BR)
        tt_pais = _spec_tiktok_alinhado(detalhes={"paises": ["AQ"]})
        with self.assertRaises(ErroContratoCanalAds) as tp:
            traduzir_spec_tiktok_ads(tt_pais)
        self.assertEqual(tp.exception.codigo, "pais_nao_mapeado")

        # TikTok: faixa menor de 18 -> bloqueada
        tt_menor = _spec_tiktok_alinhado(detalhes={"faixa_etaria": "13_17"})
        with self.assertRaises(ErroContratoCanalAds):
            traduzir_spec_tiktok_ads(tt_menor)

        # TikTok: duração > 366 dias -> bloqueada
        tt_longa = _spec_tiktok_alinhado(fim="2028-12-22T20:59:59-03:00")
        with self.assertRaises(ErroContratoCanalAds):
            traduzir_spec_tiktok_ads(tt_longa)

    def test_divergencia_remota_bloqueia_conciliacao_e_ativacao_google_e_tiktok(self) -> None:
        # Google Ads: publica pausada, depois simula alteração externa de orçamento no servidor
        ponte_g = self.google_factory(_cred_google_sintetica(), GOOGLE_CONTA_ID)
        spec_g = {
            "marca": "cafe-aurora",
            "nome": "Aurora Divergencia Teste",
            "url": "https://aurora.exemplo.com.br/assinar",
            "inicio": "2026-12-15T00:00:00-03:00",
            "fim": "2026-12-25T23:59:59-03:00",
            "teto_centavos": 50000,
            "detalhes": _detalhes_google_core(),
        }
        pub_g = ponte_g.publicar_pausada(spec_g)
        self.assertTrue(pub_g["ok"])
        camp_rn = pub_g["recibo"]["campanha_id"]
        bud_rn = self.google_srv.campaigns[camp_rn]["campaignBudget"]
        # Alguém trocou o orçamento na conta para 999 reais externamente!
        self.google_srv.budgets[bud_rn]["totalAmountMicros"] = "999000000"

        insp_g = ponte_g.inspecionar(spec_g, pub_g)
        self.assertTrue(insp_g["ok"])
        self.assertFalse(insp_g["conforme"])
        self.assertEqual(insp_g["status"], "DIVERGENTE")
        atv_g = ponte_g.ativar(spec_g, pub_g)
        self.assertFalse(atv_g["ok"])
        self.assertEqual(atv_g["codigo"], "ativacao_recusada_divergencia")

        # TikTok Ads: publica pausada, depois simula alteração externa de orçamento no servidor
        ponte_t = self.tiktok_factory(_cred_tiktok_sintetica(), TT_CONTA_ID)
        spec_t = _spec_tiktok_alinhado()
        pub_t = ponte_t.publicar_pausada(spec_t)
        self.assertTrue(pub_t["ok"])
        self.tiktok_srv.campanhas[pub_t["id"]]["budget"] = 999.0

        insp_t = ponte_t.inspecionar(spec_t, pub_t)
        self.assertTrue(insp_t["ok"])
        self.assertFalse(insp_t["integro"])
        self.assertEqual(insp_t["status"], "DIVERGENTE")
        atv_t = ponte_t.ativar(spec_t, pub_t)
        self.assertFalse(atv_t["ok"])
        self.assertEqual(atv_t["codigo"], "releitura_bloqueou_ativacao")

    def test_falha_parcial_tiktok_promove_incerto_e_bloqueia_retry_no_core(self) -> None:
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            conta_id=TT_CONTA_ID,
            credencial=_cred_tiktok_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        rasc = criar_rascunho_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="tiktok_ads",
            marca_slug="cafe-aurora",
            nome="TikTok Parcial Bloqueia Retry",
            url_destino="https://aurora.exemplo.com.br/oferta-tiktok",
            teto_centavos=50000,
            inicio="2026-12-15T09:00:00-03:00",
            fim="2026-12-22T20:59:59-03:00",
            detalhes={
                "formato": "trafego_video_existente",
                "video_id": TT_VIDEO_ID,
                "identidade_tipo": "conta_tiktok",
                "identidade_nome": "Café Aurora Perfil",
                "identidade_id": TT_USER_IDENTITY_ID,
                "texto_anuncio": "Prepare um café melhor em casa com o Café Aurora.",
                "cta": "LEARN_MORE",
                "paises": ["BR"],
                "faixa_etaria": "25_34",
                "idioma": "todos",
            },
            clock=lambda: CLOCK_BASE,
        )
        fp = rasc["fingerprint_sha256"]
        validar_revisao_no_provedor(
            self.env.cfg,
            self.env.s_editor,
            canal="tiktok_ads",
            campanha_id=rasc["campanha_id"],
            operacao_factory=self.tiktok_factory,
            clock=lambda: CLOCK_BASE,
        )
        det = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="tiktok_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
        )
        ap = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="tiktok_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=fp,
            acao="publicar_pausada",
            marca_slug="cafe-aurora",
            teto_centavos=50000,
            inicio_iso=det["revisao"]["inicio_iso"],
            fim_iso=det["revisao"]["fim_iso"],
            conta_ref_hash=det["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )

        # Força erro lógico 40002 no adgroup/create/ DEPOIS que campaign/create/ já criou a campanha
        self.tiktok_srv.hooks["adgroup/create/"] = _resp_tiktok({}, code=40002, message="budget below floor")
        with self.assertRaises(CanalAdsIncertoErro):
            publicar_campanha_pausada_canal(
                self.env.cfg,
                self.env.s_helena,
                canal="tiktok_ads",
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=fp,
                aprovacao_id=ap["aprovacao_id"],
                operacao_factory=self.tiktok_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Core deve ter colocado a campanha em pendente_conciliacao e bloquear novo retry!
        det_pos = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="tiktok_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
        )
        self.assertEqual(det_pos["campanha"]["status"], "pendente_conciliacao")
        with self.assertRaises(CanalAdsConflitoErro):
            publicar_campanha_pausada_canal(
                self.env.cfg,
                self.env.s_helena,
                canal="tiktok_ads",
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=fp,
                aprovacao_id=ap["aprovacao_id"],
                operacao_factory=self.tiktok_factory,
                clock=lambda: CLOCK_BASE,
            )

    def test_vinculo_hash_spec_recibo_detecta_adulteracao_truncamento_e_recibo_forjado(self) -> None:
        ponte_g = self.google_factory(_cred_google_sintetica(), GOOGLE_CONTA_ID)
        spec_g = {
            "marca": "cafe-aurora",
            "nome": "Aurora Integridade Recibo",
            "url": "https://aurora.exemplo.com.br/assinar",
            "inicio": "2026-12-15T00:00:00-03:00",
            "fim": "2026-12-25T23:59:59-03:00",
            "teto_centavos": 50000,
            "detalhes": _detalhes_google_core(),
        }
        pub = ponte_g.publicar_pausada(spec_g)
        self.assertTrue(pub["ok"])

        # 1. Spec alterado (ex.: teto alterado em 1 centavo) -> bloqueia TODAS as operações pós-criação
        spec_alt = copy.deepcopy(spec_g)
        spec_alt["teto_centavos"] = 50001
        for metodo in ("inspecionar", "ativar", "pausar", "metricas"):
            res = getattr(ponte_g, metodo)(spec_alt, pub)
            self.assertFalse(res["ok"], f"{metodo} deveria bloquear spec alterado")
            self.assertEqual(res["codigo"], "spec_divergente_do_recibo")

        # 2. Recibo truncado (ex.: remoção de um critério pelo sanitizador) -> falha fechado incerto
        rec_trunc = copy.deepcopy(pub)
        rec_trunc["recibo"]["criterios_campanha"] = rec_trunc["recibo"]["criterios_campanha"][:-1]
        res_trunc = ponte_g.ativar(spec_g, rec_trunc)
        self.assertFalse(res_trunc["ok"])
        self.assertEqual(res_trunc["codigo"], "recibo_truncado_ou_adulterado")
        self.assertTrue(res_trunc["incerto"])

        # 3. Recibo sem vinculo_ponte (preexistente / forjado) -> bloqueia
        rec_sem_vinc = {"id": pub["id"], "recibo": copy.deepcopy(pub["recibo"])}
        with self.assertRaises(ErroContratoCanalAds) as cv:
            validar_integridade_recibo_persistido("google_ads", spec_g, rec_sem_vinc, conta_id=GOOGLE_CONTA_ID)
        self.assertEqual(cv.exception.codigo, "recibo_sem_vinculo_spec")

    def test_ponte_preparada_para_google_ads_v26_sem_developer_token(self) -> None:
        """Comprova que a ponte não exige nem fabrica developer_token quando o adaptador futuro dispensá-lo."""

        class _AdaptadorGoogleV26SemDevToken:
            conta_id = GOOGLE_CONTA_ID

            def __init__(self, real: GoogleAdsOperacao) -> None:
                self._real = real

            def verificar_conta(self) -> dict[str, Any]:
                return self._real.verificar_conta()

            def validar(self, spec: dict[str, Any]) -> dict[str, Any]:
                return self._real.validar(spec)

            def publicar_pausada(self, spec: dict[str, Any]) -> dict[str, Any]:
                return self._real.publicar_pausada(spec)

            def inspecionar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
                return self._real.inspecionar(spec, recibo)

            def ativar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
                return self._real.ativar(spec, recibo)

            def pausar(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
                return self._real.pausar(spec, recibo)

            def metricas(self, spec: dict[str, Any], recibo: dict[str, Any]) -> dict[str, Any]:
                return self._real.metricas(spec, recibo)

        real = GoogleAdsOperacao(
            _cred_google_sintetica(),
            GOOGLE_CONTA_ID,
            transport=self.google_srv.transport,
            clock=lambda: CLOCK_BASE,
        )
        ponte = envolver_operacao("google_ads", _AdaptadorGoogleV26SemDevToken(real))
        self.assertIsInstance(ponte, OperacaoCanalPonte)
        self.assertIs(envolver_operacao("google_ads", ponte), ponte)
        self.assertNotIn("developer_token", repr(ponte))
        res_conta = ponte.verificar_conta()
        self.assertTrue(res_conta["ok"])
        self.assertEqual(res_conta["fuso"], "America/Sao_Paulo")

    def test_divergencia_remota_bloqueia_ativacao_via_core_antes_de_mutar(self) -> None:
        # Prova end-to-end no core: alteração externa na campanha pausada faz inspecionar_campanha_canal
        # retornar ok=False (não concilia) e ativar_campanha_canal levantar CanalAdsIncertoErro SEM chamar ativar()!
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            conta_id=GOOGLE_CONTA_ID,
            credencial=_cred_google_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        executar_teste_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="google_ads",
            marca_dona_slug="minha-marca",
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        rasc = criar_rascunho_canal(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            marca_slug="cafe-aurora",
            nome="Aurora Divergencia Core",
            url_destino="https://aurora.exemplo.com.br/assinar",
            teto_centavos=40000,
            inicio="2026-12-15T00:00:00-03:00",
            fim="2026-12-25T23:59:59-03:00",
            detalhes=_detalhes_google_core(caminho_exibicao_2=""),
            clock=lambda: CLOCK_BASE,
        )
        validar_revisao_no_provedor(
            self.env.cfg,
            self.env.s_editor,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        det = obter_detalhe_campanha_canal(
            self.env.cfg, self.env.s_helena, canal="google_ads", campanha_id=rasc["campanha_id"], clock=lambda: CLOCK_BASE
        )
        ap_pub = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="publicar_pausada",
            marca_slug="cafe-aurora",
            teto_centavos=40000,
            inicio_iso=det["revisao"]["inicio_iso"],
            fim_iso=det["revisao"]["fim_iso"],
            conta_ref_hash=det["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        pub = publicar_campanha_pausada_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            aprovacao_id=ap_pub["aprovacao_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        camp_id = pub["campanha_nativa_id"]
        ap_atv = aprovar_operacao_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            revisao_id=rasc["revisao_id"],
            fingerprint_sha256=rasc["fingerprint_sha256"],
            acao="ativar",
            marca_slug="cafe-aurora",
            teto_centavos=40000,
            inicio_iso=det["revisao"]["inicio_iso"],
            fim_iso=det["revisao"]["fim_iso"],
            conta_ref_hash=det["campanha"]["conta_ref_hash"],
            confirmar_explicitamente=True,
            clock=lambda: CLOCK_BASE,
        )
        # Altera URL final do anúncio diretamente no servidor Google (drift externo!)
        ad_rem = next(iter(self.google_srv.ad_group_ads.values()))
        ad_rem["ad"]["finalUrls"] = ["https://outro-dominio.example.com/"]

        muts_antes = len(self.google_srv.mutate_calls)
        with self.assertRaises(CanalAdsIncertoErro):
            ativar_campanha_canal(
                self.env.cfg,
                self.env.s_helena,
                canal="google_ads",
                campanha_id=rasc["campanha_id"],
                revisao_id=rasc["revisao_id"],
                fingerprint_sha256=rasc["fingerprint_sha256"],
                aprovacao_id=ap_atv["aprovacao_id"],
                operacao_factory=self.google_factory,
                clock=lambda: CLOCK_BASE,
            )
        # Nenhuma mutação de ativação chegou ao servidor Google!
        self.assertEqual(len(self.google_srv.mutate_calls), muts_antes)
        self.assertEqual(self.google_srv.campaigns[camp_id]["status"], "PAUSED")

        insp_core = inspecionar_campanha_canal(
            self.env.cfg,
            self.env.s_helena,
            canal="google_ads",
            campanha_id=rasc["campanha_id"],
            operacao_factory=self.google_factory,
            clock=lambda: CLOCK_BASE,
        )
        self.assertFalse(insp_core["ok"])
        self.assertEqual(insp_core["estado_remoto"]["status"], "DIVERGENTE")
        # A diferença não fica escondida atrás de "pausada": espera a pessoa.
        self.assertEqual(insp_core["status"], "pendente_conciliacao")

    def test_erro_permissao_tiktok_propaga_como_acesso_negado_e_anti_fabricacao_validacao(self) -> None:
        salvar_credencial_canal(
            self.env.cfg,
            self.env.s_admin,
            canal="tiktok_ads",
            marca_dona_slug="minha-marca",
            conta_id=TT_CONTA_ID,
            credencial=_cred_tiktok_sintetica(),
            clock=lambda: CLOCK_BASE,
        )
        self.tiktok_srv.hooks["advertiser/info/"] = _resp_tiktok({}, code=40007, message="permission denied")
        with self.assertRaises(CanalAdsAcessoNegadoErro):
            executar_teste_credencial_canal(
                self.env.cfg,
                self.env.s_admin,
                canal="tiktok_ads",
                marca_dona_slug="minha-marca",
                operacao_factory=self.tiktok_factory,
                clock=lambda: CLOCK_BASE,
            )

        # Anti-fabricação: adaptador TikTok que reporte POST ou validate_only=True em validar() falha fechado
        class _AdaptadorTikTokInconsistente:
            conta_id = TT_CONTA_ID

            def verificar_conta(self):
                return {"ok": True, "conta_id": TT_CONTA_ID, "moeda": "BRL", "status": "STATUS_ENABLE"}

            def validar(self, spec):
                return {
                    "ok": True,
                    "conta_id": TT_CONTA_ID,
                    "validate_only_remoto_suportado": False,
                    "metodos_http_usados": ["GET", "POST"],
                    "verificacoes": {
                        "local": {"ok": True},
                        "conta": {"ok": True},
                        "identidade": {"ok": True},
                        "video": {"ok": True},
                    },
                }

            publicar_pausada = inspecionar = ativar = pausar = metricas = verificar_conta

        ponte_inc = envolver_operacao("tiktok_ads", _AdaptadorTikTokInconsistente())
        res_inc = ponte_inc.validar(_spec_tiktok_alinhado())
        self.assertFalse(res_inc["ok"])
        self.assertEqual(res_inc["codigo"], "validacao_nao_somente_leitura")

        # Multi-país e faixa 55_mais preservados sem ampliação na tradução TikTok
        spec_multi, _ = traduzir_spec_tiktok_ads(
            _spec_tiktok_alinhado(detalhes={"paises": ["BR", "PT"], "faixa_etaria": "55_mais"})
        )
        self.assertEqual(spec_multi["detalhes"]["location_ids"], ["3469034", "2264397"])
        self.assertEqual(spec_multi["detalhes"]["age_groups"], ["AGE_55_100"])


if __name__ == "__main__":
    unittest.main()
