"""Testes sintéticos completos da atribuição de campanhas Meta Ads de conta central multi-marca.

Cobertura:
- Fluxo end-to-end de conta central Meta Ads (dona -> produtos destino), totais sem duplicar
  em Tráfego, Portfólio, Boletim Semanal e Relatório Semanal.
- Sobrevivência de classificação após renome de campanha e reimportação (IDs normalizados,
  sem cópia de métricas em cada sync); novas campanhas entram como "Sem produto".
- Isolamento rigoroso entre usuários (destino não vê restante da conta/outras marcas; usuário
  parcial na dona não vê nem sobrescreve destino fora do seu escopo), RBAC (aprovador),
  CSRF, validação do par real e idempotência.
- Unicidade do conector Meta Ads real entre marcas (conflito 409 sem vazar nome de outra marca)
  preservando as demais integrações.
- Paginação segura na Meta Graph API (multi-página sem truncamento; bloqueio estrito antes
  do envio de Bearer token para hosts/paths externos ou não autorizados).
- Primeira sincronização sem veiculação (conta sem gasto) não cria campanha fictícia classificável.
- Migração SQLite aditiva e retrocompatível (inclusive com banco legado pré-existente).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from lxml import html as lxml_html

from app.auth import criar_usuario
from app.conectores import (
    ConectorConflitoErro,
    ConectorErro,
    HttpRespConector,
    registrar_conector,
    remover_conector,
    sincronizar_conector,
)
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from app.trafego import importar_trafego
from app.web import create_app
from tests.apoio import investimento_por_marca


class TestMetaContaCentralProdutos(unittest.TestCase):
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
        self.cfg.ensure_dirs()
        (self.cfg.config_dir / "token-enc.key").write_bytes(os.urandom(32))
        os.chmod(self.cfg.config_dir / "token-enc.key", 0o600)
        init_db(self.cfg.db_path)

        # Relógio fixo determinístico: 2026-11-22T12:00:00Z
        self.now_ts = dt.datetime(2026, 11, 22, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp()
        self.clock = lambda: self.now_ts

        # Portfólio multi-marca sintético: Minha marca (dona) + Café Aurora + Produto Beta
        self.marca_dona = criar_marca(self.cfg.db_path, slug="holding-central", nome="Holding Central")
        self.marca_p1 = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        self.marca_p2 = criar_marca(self.cfg.db_path, slug="produto-beta", nome="Produto Beta")

        # Usuários com diferentes papéis e escopos de marcas
        criar_usuario(
            self.cfg.db_path,
            username="admin_all",
            senha="SenhaAdminAll!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "cafe-aurora", "produto-beta"],
            nome="Admin Portfólio",
        )
        criar_usuario(
            self.cfg.db_path,
            username="dona_parcial",
            senha="SenhaDonaParc!2026",
            papel="aprovador",
            marcas_slugs=["holding-central", "cafe-aurora"],
            nome="Gestor Parcial",
        )
        criar_usuario(
            self.cfg.db_path,
            username="destino_p1",
            senha="SenhaDestinoP1!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
            nome="Gestor Café Aurora",
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_all",
            senha="SenhaEditorAll!2026",
            papel="editor",
            marcas_slugs=["holding-central", "cafe-aurora", "produto-beta"],
            nome="Editor Geral",
        )
        criar_usuario(
            self.cfg.db_path,
            username="leitor_all",
            senha="SenhaLeitorAll!2026",
            papel="leitura",
            marcas_slugs=["holding-central", "cafe-aurora", "produto-beta"],
            nome="Leitor Geral",
        )

        self.meta_token = "META_SYNTH_TOKEN_" + ("z" * 16)
        self.act_central = "act_9988776655"
        self.meta_calls: list[tuple[str, dict[str, str]]] = []
        self.meta_handler = None

        def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
            self.meta_calls.append((url, dict(headers)))
            if self.meta_handler is not None:
                return self.meta_handler(method, url, headers, body, timeout)
            return HttpRespConector(200, json.dumps({"data": []}).encode("utf-8"), {})

        self.transport = fake_transport
        self.app = create_app(self.cfg, conector_transport=self.transport, clock=self.clock)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {**self.hdrs, "Origin": self.cfg.public_url}

    def tearDown(self):
        self.tmp.cleanup()

    def _novo_cliente(self):
        return self.app.test_client()

    def _login(self, client, usuario: str, senha: str) -> str:
        r = client.post(
            "/entrar",
            data={"usuario": usuario, "senha": senha, "proximo": "/"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r.status_code, 303)
        html = client.get("/", headers=self.hdrs).get_data(as_text=True)
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        self.assertIsNotNone(m)
        return m.group(1)

    def _assert_design_v3(self, resp, *, rota: str) -> str:
        self.assertEqual(resp.status_code, 200, rota)
        csp = resp.headers.get("Content-Security-Policy", "")
        self.assertIn("script-src 'none'", csp)
        html = resp.get_data(as_text=True)
        self.assertNotIn("<script", html.lower())
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", html, re.I), f"handler inline em {rota}")
        self.assertNotIn("(s)", html, f"plural '(s)' em {rota}")
        doc = lxml_html.fromstring(html)
        self.assertEqual(len(doc.xpath("//*[@style]")), 0, f"style inline em {rota}")
        primarios = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
        self.assertEqual(len(primarios), 1, f"Esperado exatamente 1 .btn-primary em {rota}, achou {len(primarios)}")
        return html

    def _registrar_conector_meta_dona(self) -> int:
        res = registrar_conector(
            self.cfg,
            marca_id=int(self.marca_dona["id"]),
            provedor="meta_ads",
            nome="Meta Ads Central Minha marca",
            identificador_externo=self.act_central,
            modo_auth="token_sistema",
            segredo_payload={"access_token": self.meta_token},
            username="admin_all",
            clock=self.clock,
        )
        return int(res["id"])

    def _set_meta_rows(self, rows: list[dict]):
        def handler(method, url, headers, body, timeout):
            assert headers.get("Authorization") == f"Bearer {self.meta_token}"
            assert "access_token=" not in url
            return HttpRespConector(200, json.dumps({"data": rows}).encode("utf-8"), {})

        self.meta_handler = handler

    # --- 1. Fluxo E2E completo: classificar, totais sem duplicar, renome, reimport e novas campanhas ---

    def _gasto_por_marca(self) -> dict[str, float]:
        with connect(self.cfg.db_path) as conn:
            marcas = {str(r["slug"]): int(r["id"]) for r in conn.execute("SELECT id, slug FROM marcas WHERE ativa = 1")}
        return {k: v for k, v in investimento_por_marca(self.cfg.db_path, marcas, "2026-11-01", "2026-11-30").items() if v}

    def test_e2e_conta_central_classificar_totais_sem_duplicar_renome_e_reimport(self):
        conector_id = self._registrar_conector_meta_dona()
        self._set_meta_rows(
            [
                {
                    "campaign_id": "1202100001",
                    "campaign_name": "Reels Aurora V1",
                    "date_start": "2026-11-20",
                    "spend": "100.00",
                    "impressions": "4000",
                    "inline_link_clicks": "120",
                    "frequency": "1.5",
                    "actions": [{"action_type": "purchase", "value": "4"}],
                    "action_values": [{"action_type": "purchase", "value": "400.00"}],
                },
                {
                    "campaign_id": "1202100002",
                    "campaign_name": "Conversao Beta V1",
                    "date_start": "2026-11-20",
                    "spend": "200.00",
                    "impressions": "8000",
                    "inline_link_clicks": "200",
                    "frequency": "1.8",
                    "actions": [{"action_type": "purchase", "value": "8"}],
                    "action_values": [{"action_type": "purchase", "value": "900.00"}],
                },
                {
                    "campaign_id": "1202100003",
                    "campaign_name": "Institucional Sem Produto",
                    "date_start": "2026-11-20",
                    "spend": "50.00",
                    "impressions": "2000",
                    "inline_link_clicks": "40",
                    "frequency": "1.2",
                    "actions": [{"action_type": "purchase", "value": "1"}],
                    "action_values": [{"action_type": "purchase", "value": "100.00"}],
                },
            ]
        )
        sync1 = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=conector_id,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )
        self.assertTrue(sync1["ok"])

        # Todas as métricas foram importadas uma única vez na marca dona
        with connect(self.cfg.db_path) as conn:
            marcas_com_linhas = {
                int(r["marca_id"])
                for r in conn.execute("SELECT DISTINCT marca_id FROM trafego_midia_diaria").fetchall()
            }
        self.assertEqual(marcas_com_linhas, {int(self.marca_dona["id"])})

        csrf = self._login(self.client, "admin_all", "SenhaAdminAll!2026")

        # Antes de classificar: todas ficam Sem produto na dona, destinos zerados
        p_dona_ini = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(p_dona_ini["kpis_midia"]["investimento_reais"], 350.0)
        self.assertEqual(p_dona_ini["conta_central"]["campanhas_nao_classificadas_count"], 3)
        self.assertEqual(p_dona_ini["conta_central"]["investimento_nao_classificado_reais"], 350.0)

        p_p1_ini = self.client.get(
            "/api/trafego/painel?marca=cafe-aurora&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(p_p1_ini["kpis_midia"]["investimento_reais"], 0.0)
        self.assertEqual(p_p1_ini["campanhas"], [])

        # Classifica C1 -> cafe-aurora (passando conta_id sem prefixo 'act_' para validar normalização!)
        r_at1 = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": "9988776655",
                "campanha_id": "1202100001",
                "marca_destino": "cafe-aurora",
                "inicio": "2026-11-18",
                "fim": "2026-11-22",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_at1.status_code, 303)
        self.assertIn("aviso=campanha_atribuida", r_at1.headers["Location"])

        # Reenvio idêntico deve ser idempotente
        r_at1_idem = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": "ACT_9988776655",
                "campanha_id": " 1202100001 ",
                "marca_destino": "cafe-aurora",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_at1_idem.status_code, 303)
        self.assertIn("aviso=campanha_atribuicao_idempotente", r_at1_idem.headers["Location"])

        # Classifica C2 -> produto-beta
        r_at2 = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": self.act_central,
                "campanha_id": "1202100002",
                "marca_destino": "produto-beta",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_at2.status_code, 303)

        # Nenhuma métrica foi copiada para as marcas destino
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM trafego_midia_diaria WHERE marca_id != ?", (int(self.marca_dona["id"]),)).fetchone()[0],
                0,
            )

        # Valida as 3 visões na dona (e Design v3)
        for visao, inv_esperado, n_camp_esperado in (
            ("produto", 50.0, 1),
            ("consolidado", 350.0, 3),
            ("nao_classificadas", 50.0, 1),
        ):
            r_html = self.client.get(
                f"/trafego?marca=holding-central&inicio=2026-11-18&fim=2026-11-22&visao_midia={visao}",
                headers=self.hdrs,
            )
            html_d = self._assert_design_v3(r_html, rota=f"/trafego dona {visao}")
            self.assertIn("Conta central Meta Ads por produto", html_d)
            pj = self.client.get(
                f"/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22&visao_midia={visao}",
                headers=self.hdrs,
            ).get_json()
            self.assertEqual(pj["kpis_midia"]["investimento_reais"], inv_esperado)
            self.assertEqual(len(pj["campanhas"]), n_camp_esperado)
            self.assertEqual(pj["conta_central"]["investimento_consolidado_reais"], 350.0)
            self.assertEqual(pj["conta_central"]["investimento_repassado_reais"], 300.0)
            self.assertEqual(pj["conta_central"]["investimento_nao_classificado_reais"], 50.0)
            # Soma do breakdown por produto == total consolidado (sem duplicar)
            soma_prod = round(sum(p["investimento_reais"] for p in pj["conta_central"]["por_produto"]), 2)
            self.assertEqual(soma_prod, 350.0)

        # Valida painel Tráfego dos produtos destino (Design v3 + isolamento)
        r_p1_html = self.client.get("/trafego?marca=cafe-aurora&inicio=2026-11-18&fim=2026-11-22", headers=self.hdrs)
        html_p1 = self._assert_design_v3(r_p1_html, rota="/trafego destino cafe-aurora")
        self.assertIn("Reels Aurora V1", html_p1)
        self.assertNotIn("Conta central Meta Ads por produto", html_p1)
        self.assertNotIn("Conversao Beta V1", html_p1)
        self.assertNotIn("Institucional Sem Produto", html_p1)

        p1_json = self.client.get(
            "/api/trafego/painel?marca=cafe-aurora&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        p2_json = self.client.get(
            "/api/trafego/painel?marca=produto-beta&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(p1_json["kpis_midia"]["investimento_reais"], 100.0)
        self.assertEqual(p2_json["kpis_midia"]["investimento_reais"], 200.0)
        # Soma dos painéis individuais de produto (dona + p1 + p2) == 350.0 (zero duplicação!)
        self.assertEqual(
            round(50.0 + p1_json["kpis_midia"]["investimento_reais"] + p2_json["kpis_midia"]["investimento_reais"], 2),
            350.0,
        )

        # Todas as marcas juntas: soma exata sem duplicação!
        por_slug_pf = self._gasto_por_marca()
        self.assertEqual(por_slug_pf["holding-central"], 50.0)
        self.assertEqual(por_slug_pf["cafe-aurora"], 100.0)
        self.assertEqual(por_slug_pf["produto-beta"], 200.0)
        self.assertEqual(round(sum(por_slug_pf.values()), 2), 350.0)

        # Relatório semanal (/relatorios): cada marca vê apenas o seu valor, somando 350 sem duplicar
        from app.relatorios import gerar_relatorio_semanal
        from app.auth import SessaoAtiva

        sessao_all = SessaoAtiva(
            sessao_id="s1",
            usuario_id=1,
            username="admin_all",
            nome="Admin",
            papel="aprovador",
            csrf_token="",
            marca_ids=(int(self.marca_dona["id"]), int(self.marca_p1["id"]), int(self.marca_p2["id"])),
            expira_em=int(self.now_ts) + 3600,
        )
        soma_rel = 0.0
        for slug_m, esp_m in (("holding-central", 50.0), ("cafe-aurora", 100.0), ("produto-beta", 200.0)):
            rel = gerar_relatorio_semanal(
                self.cfg,
                sessao_all,
                marca_slug=slug_m,
                inicio="2026-11-18",
                fim="2026-11-22",
                clock=self.clock,
            )
            val_m = rel["crescimento"]["trafego"]["investimento_reais"]
            self.assertEqual(val_m, esp_m, f"Relatório semanal de {slug_m}")
            soma_rel += val_m
        self.assertEqual(round(soma_rel, 2), 350.0)

        # Classificar C3 para a própria marca dona (minha-marca): não duplica e zera não classificadas
        r_at3 = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": self.act_central,
                "campanha_id": "1202100003",
                "marca_destino": "holding-central",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_at3.status_code, 303)
        p_dona_prop = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(p_dona_prop["kpis_midia"]["investimento_reais"], 50.0)
        self.assertEqual(p_dona_prop["conta_central"]["campanhas_nao_classificadas_count"], 0)
        self.assertEqual(round(sum(self._gasto_por_marca().values()), 2), 350.0)

        # Segundo sync: C1 RENOMEADA + reimport sobreposto no dia 20 + novo dia 21 + C4 NOVA (deve ficar Sem produto)
        self._set_meta_rows(
            [
                {
                    "campaign_id": "1202100001",
                    "campaign_name": "Reels Aurora V2 Renomeada",
                    "date_start": "2026-11-20",
                    "spend": "110.00",
                    "impressions": "4200",
                    "inline_link_clicks": "130",
                    "frequency": "1.6",
                    "actions": [{"action_type": "purchase", "value": "5"}],
                    "action_values": [{"action_type": "purchase", "value": "500.00"}],
                },
                {
                    "campaign_id": "1202100001",
                    "campaign_name": "Reels Aurora V2 Renomeada",
                    "date_start": "2026-11-21",
                    "spend": "40.00",
                    "impressions": "1500",
                    "inline_link_clicks": "50",
                    "frequency": "1.4",
                    "actions": [{"action_type": "purchase", "value": "2"}],
                    "action_values": [{"action_type": "purchase", "value": "200.00"}],
                },
                {
                    "campaign_id": "1202100002",
                    "campaign_name": "Conversao Beta V1",
                    "date_start": "2026-11-20",
                    "spend": "200.00",
                    "impressions": "8000",
                    "inline_link_clicks": "200",
                    "frequency": "1.8",
                    "actions": [{"action_type": "purchase", "value": "8"}],
                    "action_values": [{"action_type": "purchase", "value": "900.00"}],
                },
                {
                    "campaign_id": "1202100003",
                    "campaign_name": "Institucional Sem Produto",
                    "date_start": "2026-11-20",
                    "spend": "50.00",
                    "impressions": "2000",
                    "inline_link_clicks": "40",
                    "frequency": "1.2",
                    "actions": [{"action_type": "purchase", "value": "1"}],
                    "action_values": [{"action_type": "purchase", "value": "100.00"}],
                },
                {
                    "campaign_id": "1202100004",
                    "campaign_name": "Campanha Nova Teste",
                    "date_start": "2026-11-21",
                    "spend": "60.00",
                    "impressions": "1800",
                    "inline_link_clicks": "65",
                    "frequency": "1.1",
                    "actions": [{"action_type": "purchase", "value": "2"}],
                    "action_values": [{"action_type": "purchase", "value": "240.00"}],
                },
            ]
        )
        sync2 = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=conector_id,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )
        self.assertTrue(sync2["ok"])
        self.assertFalse(sync2["idempotente"])

        # Ainda nenhuma linha copiada para marcas destino
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM trafego_midia_diaria WHERE marca_id != ?", (int(self.marca_dona["id"]),)).fetchone()[0],
                0,
            )

        # C1 sobreviveu ao renome e reimport: cafe-aurora agora tem R$ 110 + R$ 40 = R$ 150 em 1 campanha consolidada com novo nome
        p1_v2 = self.client.get(
            "/api/trafego/painel?marca=cafe-aurora&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(p1_v2["kpis_midia"]["investimento_reais"], 150.0)
        self.assertEqual(len(p1_v2["campanhas"]), 1)
        self.assertEqual(p1_v2["campanhas"][0]["campanha_nome"], "Reels Aurora V2 Renomeada")

        # C4 nova chegou como Sem produto na dona (R$ 60); dona tem C3 (R$ 50) + C4 (R$ 60) = R$ 110
        dona_nc = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22&visao_midia=nao_classificadas",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(dona_nc["kpis_midia"]["investimento_reais"], 60.0)
        self.assertEqual(len(dona_nc["campanhas"]), 1)
        self.assertEqual(dona_nc["campanhas"][0]["campanha_id"], "1202100004")

        # Total das marcas = 110 (minha-marca) + 150 (cafe-aurora) + 200 (produto-beta) = 460.0 (zero duplicação!)
        self.assertEqual(self._gasto_por_marca(), {"holding-central": 110.0, "cafe-aurora": 150.0, "produto-beta": 200.0})

        # Desclassificar C1 volta para Sem produto (e repetir desclassificação é idempotente)
        r_des = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": self.act_central,
                "campanha_id": "1202100001",
                "marca_destino": "",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_des.status_code, 303)
        self.assertIn("aviso=campanha_desclassificada", r_des.headers["Location"])

        r_des_idem = self.client.post(
            "/trafego/campanhas/atribuir",
            data={
                "csrf_token": csrf,
                "marca": "holding-central",
                "plataforma": "meta_ads",
                "conta_id": self.act_central,
                "campanha_id": "1202100001",
                "marca_destino": "",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_des_idem.status_code, 303)
        self.assertIn("aviso=campanha_atribuicao_idempotente", r_des_idem.headers["Location"])

    # --- 2. Isolamento rigoroso entre usuários, RBAC, CSRF e validação do par real ---

    def test_isolamento_usuarios_rbac_csrf_e_validacao_par_real(self):
        conector_id = self._registrar_conector_meta_dona()
        self._set_meta_rows(
            [
                {
                    "campaign_id": "cmp_sigilo_p1",
                    "campaign_name": "Campanha Exclusiva Aurora",
                    "date_start": "2026-11-20",
                    "spend": "125.00",
                    "impressions": "3000",
                    "inline_link_clicks": "90",
                    "actions": [{"action_type": "purchase", "value": "3"}],
                },
                {
                    "campaign_id": "cmp_sigilo_p2",
                    "campaign_name": "Campanha Secreta Beta",
                    "date_start": "2026-11-20",
                    "spend": "310.00",
                    "impressions": "7000",
                    "inline_link_clicks": "210",
                    "actions": [{"action_type": "purchase", "value": "9"}],
                },
                {
                    "campaign_id": "cmp_sem_prod",
                    "campaign_name": "Campanha Nao Classificada Dona",
                    "date_start": "2026-11-20",
                    "spend": "80.00",
                    "impressions": "1500",
                    "inline_link_clicks": "30",
                },
            ]
        )
        sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=conector_id,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )

        # Admin classifica P1 e P2
        c_admin = self._novo_cliente()
        csrf_admin = self._login(c_admin, "admin_all", "SenhaAdminAll!2026")
        for cid, dest in (("cmp_sigilo_p1", "cafe-aurora"), ("cmp_sigilo_p2", "produto-beta")):
            r = c_admin.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_admin,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": cid,
                    "marca_destino": dest,
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r.status_code, 303)

        # 2A. Usuário restrito ao destino P1 (destino_p1)
        c_p1 = self._novo_cliente()
        csrf_p1 = self._login(c_p1, "destino_p1", "SenhaDestinoP1!2026")

        # Mesmo tentando forçar visao_midia=consolidado ou nao_classificadas, destino só vê suas próprias campanhas
        for visao in ("produto", "consolidado", "nao_classificadas"):
            r_html = c_p1.get(f"/trafego?marca=cafe-aurora&visao_midia={visao}", headers=self.hdrs)
            self.assertEqual(r_html.status_code, 200)
            html_txt = r_html.get_data(as_text=True)
            self.assertIn("Campanha Exclusiva Aurora", html_txt)
            self.assertNotIn("Campanha Secreta Beta", html_txt)
            self.assertNotIn("Campanha Nao Classificada Dona", html_txt)
            self.assertNotIn("Produto Beta", html_txt)
            self.assertNotIn("produto-beta", html_txt)
            self.assertNotIn("Holding Central", html_txt)
            self.assertNotIn("holding-central", html_txt)
            self.assertNotIn(self.act_central, html_txt)
            self.assertNotIn("515,00", html_txt)

            pj = c_p1.get(f"/api/trafego/painel?marca=cafe-aurora&visao_midia={visao}", headers=self.hdrs).get_json()
            self.assertEqual(pj["kpis_midia"]["investimento_reais"], 125.0)
            self.assertEqual(pj["visao_midia"], "produto")
            self.assertFalse(pj["conta_central"]["eh_dona"])
            self.assertEqual(pj["conta_central"]["por_produto"], [])
            self.assertEqual(pj["conta_central"]["campanhas_atribuicao"], [])
            self.assertEqual(len(pj["campanhas"]), 1)
            self.assertNotIn("conta_id", pj["campanhas"][0])
            self.assertNotIn("marca_origem_id", pj["campanhas"][0])

        # Destino não pode abrir marca dona nem atribuir campanhas da marca dona
        self.assertEqual(c_p1.get("/trafego?marca=holding-central", headers=self.hdrs).status_code, 404)
        self.assertEqual(
            c_p1.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_p1,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sem_prod",
                    "marca_destino": "cafe-aurora",
                },
                headers=self.post_hdrs,
            ).status_code,
            404,
        )

        # O tráfego de destino_p1 mostra apenas R$ 125,00 e nenhuma outra marca
        trf_p1 = c_p1.get("/api/trafego/painel?inicio=2026-11-18&fim=2026-11-22", headers=self.hdrs).get_json()
        self.assertEqual([m["slug"] for m in trf_p1["marcas"]], ["cafe-aurora"])
        self.assertEqual(trf_p1["kpis_midia"]["investimento_reais"], 125.0)

        # 2B. Usuário dona_parcial (tem minha-marca + cafe-aurora, MAS NÃO produto-beta)
        c_parc = self._novo_cliente()
        csrf_parc = self._login(c_parc, "dona_parcial", "SenhaDonaParc!2026")
        html_parc = c_parc.get(
            "/trafego?marca=holding-central&inicio=2026-11-18&fim=2026-11-22&visao_midia=consolidado",
            headers=self.hdrs,
        ).get_data(as_text=True)
        # Não vaza nome nem slug de produto-beta
        self.assertNotIn("Produto Beta", html_parc)
        self.assertNotIn("produto-beta", html_parc)
        self.assertIn("Outra marca (fora do seu escopo)", html_parc)

        # Não pode atribuir campanha para produto-beta (fora do escopo) -> 403
        self.assertEqual(
            c_parc.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_parc,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sem_prod",
                    "marca_destino": "produto-beta",
                },
                headers=self.post_hdrs,
            ).status_code,
            403,
        )
        # Não pode sequestrar/desclassificar campanha já atribuída a produto-beta -> 403
        self.assertEqual(
            c_parc.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_parc,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sigilo_p2",
                    "marca_destino": "cafe-aurora",
                },
                headers=self.post_hdrs,
            ).status_code,
            403,
        )
        self.assertEqual(
            c_parc.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_parc,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sigilo_p2",
                    "marca_destino": "",
                },
                headers=self.post_hdrs,
            ).status_code,
            403,
        )

        # 2C. Papéis editor e leitura não podem classificar -> 403
        for user_rb, pass_rb in (("editor_all", "SenhaEditorAll!2026"), ("leitor_all", "SenhaLeitorAll!2026")):
            c_rb = self._novo_cliente()
            csrf_rb = self._login(c_rb, user_rb, pass_rb)
            r_rb = c_rb.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_rb,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sem_prod",
                    "marca_destino": "cafe-aurora",
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_rb.status_code, 403, f"RBAC falhou para {user_rb}")
            html_rb = c_rb.get("/trafego?marca=holding-central&visao_midia=consolidado", headers=self.hdrs).get_data(as_text=True)
            self.assertNotIn('action="/trafego/campanhas/atribuir"', html_rb)

        # 2D. CSRF ausente ou inválido -> 403
        for csrf_bad in ("", "token-invalido-123"):
            r_csrf = c_admin.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_bad,
                    "marca": "holding-central",
                    "plataforma": "meta_ads",
                    "conta_id": self.act_central,
                    "campanha_id": "cmp_sem_prod",
                    "marca_destino": "cafe-aurora",
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_csrf.status_code, 403)

        # 2E. Validação do par real: campanha inexistente, conta errada ou plataforma não Meta -> 400
        for bad_payload in (
            {"plataforma": "meta_ads", "conta_id": self.act_central, "campanha_id": "cmp_inexistente"},
            {"plataforma": "meta_ads", "conta_id": "act_000000000", "campanha_id": "cmp_sem_prod"},
            {"plataforma": "google_ads", "conta_id": self.act_central, "campanha_id": "cmp_sem_prod"},
        ):
            r_bad = c_admin.post(
                "/trafego/campanhas/atribuir",
                data={
                    "csrf_token": csrf_admin,
                    "marca": "holding-central",
                    "marca_destino": "cafe-aurora",
                    **bad_payload,
                },
                headers=self.post_hdrs,
            )
            self.assertEqual(r_bad.status_code, 400, f"Esperado 400 para {bad_payload}")

    # --- 3. Conflito: impedir duplicar o conector Meta Ads real de uma conta em várias marcas ---

    def test_conflito_conector_meta_ads_entre_marcas_e_reuso_apos_remocao(self):
        cid_dona = self._registrar_conector_meta_dona()

        # Tentar registrar a mesma conta em cafe-aurora (em qualquer formato de ID) lança ConectorConflitoErro
        for ident_dup in (self.act_central, "9988776655", "ACT_9988776655"):
            with self.assertRaises(ConectorConflitoErro):
                registrar_conector(
                    self.cfg,
                    marca_id=int(self.marca_p1["id"]),
                    provedor="meta_ads",
                    nome="Meta Duplicado",
                    identificador_externo=ident_dup,
                    modo_auth="token_sistema",
                    segredo_payload={"access_token": self.meta_token},
                    username="admin_all",
                    clock=self.clock,
                )

        # Via Web POST retorna 409 Conflict sem vazar nome da marca dona
        c_p1 = self._novo_cliente()
        csrf_p1 = self._login(c_p1, "destino_p1", "SenhaDestinoP1!2026")
        r_409 = c_p1.post(
            "/conectores/registrar",
            data={
                "csrf_token": csrf_p1,
                "marca": "cafe-aurora",
                "origem_tela": "trafego",
                "provedor": "meta_ads",
                "identificador_externo": "9988776655",
                "nome": "Tentativa Duplicada",
                "segredo_token": self.meta_token,
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_409.status_code, 409)
        body_409 = r_409.get_data(as_text=True)
        self.assertIn("já está conectada em outra marca", body_409)
        self.assertNotIn("Holding Central", body_409)
        self.assertNotIn("holding-central", body_409)

        # Atualizar o conector na MESMA marca (rotação de token) continua permitido
        res_upd = registrar_conector(
            self.cfg,
            marca_id=int(self.marca_dona["id"]),
            provedor="meta_ads",
            nome="Meta Ads Central Rotacionado",
            identificador_externo=self.act_central,
            modo_auth="token_sistema",
            segredo_payload={"access_token": "META_NEW_TOK_" + ("b" * 16)},
            username="admin_all",
            clock=self.clock,
        )
        self.assertEqual(res_upd["id"], cid_dona)

        # Outras integrações (ex.: Plausible) não têm regras alteradas
        p_ok1 = registrar_conector(
            self.cfg,
            marca_id=int(self.marca_dona["id"]),
            provedor="plausible_web",
            nome="Plausible 1",
            identificador_externo="exemplo.com.br",
            modo_auth="api_key",
            segredo_payload={"api_key": "PLAUS_KEY_" + ("c" * 16)},
            username="admin_all",
            clock=self.clock,
        )
        p_ok2 = registrar_conector(
            self.cfg,
            marca_id=int(self.marca_p1["id"]),
            provedor="plausible_web",
            nome="Plausible 2",
            identificador_externo="exemplo.com.br",
            modo_auth="api_key",
            segredo_payload={"api_key": "PLAUS_KEY_" + ("d" * 16)},
            username="admin_all",
            clock=self.clock,
        )
        self.assertNotEqual(p_ok1["id"], p_ok2["id"])

        # Após remover o conector da marca dona, a outra marca pode cadastrá-lo
        self.assertTrue(remover_conector(self.cfg.db_path, marca_id=int(self.marca_dona["id"]), conector_id=cid_dona))
        res_novo = registrar_conector(
            self.cfg,
            marca_id=int(self.marca_p1["id"]),
            provedor="meta_ads",
            nome="Meta Ads Transferido",
            identificador_externo=self.act_central,
            modo_auth="token_sistema",
            segredo_payload={"access_token": self.meta_token},
            username="admin_all",
            clock=self.clock,
        )
        self.assertEqual(res_novo["marca_id"], int(self.marca_p1["id"]))

    # --- 4. Paginação segura na Meta Graph API (multi-página + proteção contra vazamento de token) ---

    def test_paginacao_meta_multi_pagina_e_bloqueio_links_externos(self):
        cid = self._registrar_conector_meta_dona()

        # 4A. 3 páginas válidas (inclusive removendo eventual access_token indevido em paging.next)
        paginas = {
            "": {
                "data": [
                    {"campaign_id": "pg_1", "campaign_name": "Campanha Pagina 1", "date_start": "2026-11-20", "spend": "30.00", "impressions": "1000", "inline_link_clicks": "20"}
                ],
                "paging": {
                    "next": f"https://graph.facebook.com/v25.0/{self.act_central}/insights?after=cursor2&limit=500&access_token=DEVE_SER_REMOVIDO"
                },
            },
            "cursor2": {
                "data": [
                    {"campaign_id": "pg_2", "campaign_name": "Campanha Pagina 2", "date_start": "2026-11-20", "spend": "45.00", "impressions": "1500", "inline_link_clicks": "30"}
                ],
                "paging": {
                    "next": f"https://graph.facebook.com/v25.0/{self.act_central}/insights?after=cursor3&limit=500"
                },
            },
            "cursor3": {
                "data": [
                    {"campaign_id": "pg_3", "campaign_name": "Campanha Pagina 3", "date_start": "2026-11-20", "spend": "25.00", "impressions": "900", "inline_link_clicks": "15"}
                ],
                "paging": {},
            },
        }

        def handler_paginado(method, url, headers, body, timeout):
            assert headers.get("Authorization") == f"Bearer {self.meta_token}"
            assert "access_token=" not in url
            qs = parse_qs(urlsplit(url).query)
            cursor = (qs.get("after") or [""])[0]
            return HttpRespConector(200, json.dumps(paginas[cursor]).encode("utf-8"), {})

        self.meta_handler = handler_paginado
        self.meta_calls.clear()
        res_pg = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=cid,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )
        self.assertTrue(res_pg["ok"])
        self.assertEqual(len(self.meta_calls), 3)

        # Todas as 3 campanhas (soma = R$ 100) foram importadas
        csrf = self._login(self.client, "admin_all", "SenhaAdminAll!2026")
        self.assertTrue(csrf)
        pj = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22&visao_midia=consolidado",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(pj["kpis_midia"]["investimento_reais"], 100.0)
        self.assertEqual({c["campanha_id"] for c in pj["campanhas"]}, {"pg_1", "pg_2", "pg_3"})

        # 4B. Links externos, HTTP, outra conta, path traversal ou loop NUNCA recebem token
        urls_maliciosas = [
            f"https://evil.example/v25.0/{self.act_central}/insights?after=2",
            f"https://graph.facebook.com.evil.example/v25.0/{self.act_central}/insights?after=2",
            f"http://graph.facebook.com/v25.0/{self.act_central}/insights?after=2",
            "https://graph.facebook.com/v25.0/act_1111111111/insights?after=2",
            f"https://graph.facebook.com/v25.0/{self.act_central}/../me?after=2",
            "https://graph.facebook.com/v25.0/me?fields=id",
            f"https://graph.facebook.com:8443/v25.0/{self.act_central}/insights?after=2",
        ]
        for bad_next in urls_maliciosas:
            self.meta_calls.clear()

            def handler_mal(method, url, headers, body, timeout, _bad=bad_next):
                return HttpRespConector(
                    200,
                    json.dumps(
                        {
                            "data": [{"campaign_id": "ok1", "campaign_name": "OK", "date_start": "2026-11-20", "spend": "10.00"}],
                            "paging": {"next": _bad},
                        }
                    ).encode("utf-8"),
                    {},
                )

            self.meta_handler = handler_mal
            with self.assertRaises(ConectorErro, msg=f"Esperado bloqueio para {bad_next}"):
                sincronizar_conector(
                    self.cfg,
                    marca_slug="holding-central",
                    conector_id=cid,
                    inicio="2026-11-18",
                    fim="2026-11-22",
                    transport=self.transport,
                    username="admin_all",
                    clock=self.clock,
                )
            # Transport foi chamado SOMENTE 1 vez (página 1 legítima); link externo NUNCA foi requisitado nem recebeu token!
            self.assertEqual(len(self.meta_calls), 1, f"Link inseguro foi chamado para {bad_next}")
            self.assertNotIn("evil.example", self.meta_calls[0][0])

    # --- 5. Primeira sincronização sem veiculação (conta sem gasto) ---

    def test_conta_sem_gasto_nao_cria_campanha_ficticia_classificavel(self):
        cid = self._registrar_conector_meta_dona()
        self._set_meta_rows([])

        res1 = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=cid,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["idempotente"])

        # Segunda sincronização sem gasto no mesmo período é idempotente
        res2 = sincronizar_conector(
            self.cfg,
            marca_slug="holding-central",
            conector_id=cid,
            inicio="2026-11-18",
            fim="2026-11-22",
            transport=self.transport,
            username="admin_all",
            clock=self.clock,
        )
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["idempotente"])

        # ZERO linhas em trafego_midia_diaria (nenhuma campanha fictícia)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trafego_midia_diaria").fetchone()[0], 0)
            rev = conn.execute("SELECT metadados_json FROM trafego_revisoes ORDER BY id DESC LIMIT 1").fetchone()
            self.assertTrue(json.loads(rev["metadados_json"])["sem_veiculacao"])

        # Painel Tráfego da dona não exibe campanha fictícia nem item classificável
        self._login(self.client, "admin_all", "SenhaAdminAll!2026")
        pj = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(pj["campanhas"], [])
        self.assertEqual(pj["kpis_midia"]["investimento_reais"], 0.0)
        self.assertEqual(pj["conta_central"]["campanhas_total_count"], 0)
        self.assertEqual(pj["conta_central"]["campanhas_nao_classificadas_count"], 0)
        self.assertEqual(pj["conta_central"]["campanhas_atribuicao"], [])

        # Uma conta real recém-ligada deve aparecer no HTML antes da primeira campanha.
        vazio = self.client.get(
            f"/trafego?marca={self.marca_dona['slug']}&inicio=2026-11-18&fim=2026-11-22", headers=self.hdrs,
        )
        self.assertEqual(vazio.status_code, 200)
        secoes = lxml_html.fromstring(vazio.data).xpath('//*[@id="conta-central-meta"]')
        self.assertEqual(len(secoes), 1)
        self.assertIn("Nenhuma campanha com veiculação", secoes[0].text_content())
        self.assertFalse(secoes[0].xpath(".//form"))

        # Mesmo que exista linha sentinela legada em banco antigo, ela não pode ser classificada
        importar_trafego(
            self.cfg,
            marca_slug="holding-central",
            tipo="midia_paga",
            plataforma="meta_ads",
            arquivo_bytes=json.dumps(
                {
                    "rows": [
                        {
                            "conta_id": self.act_central,
                            "data": "2026-11-20",
                            "campanha": "Sem veiculação no período",
                            "investimento": 0,
                            "conversoes": 0,
                            "cliques": 0,
                            "impressoes": 0,
                        }
                    ]
                }
            ).encode("utf-8"),
            clock=self.clock,
        )
        pj_leg = self.client.get(
            "/api/trafego/painel?marca=holding-central&inicio=2026-11-18&fim=2026-11-22",
            headers=self.hdrs,
        ).get_json()
        self.assertEqual(pj_leg["campanhas"], [])
        self.assertEqual(pj_leg["conta_central"]["campanhas_atribuicao"], [])

    # --- 6. Migração SQLite aditiva e retrocompatível ---

    def test_migracao_sqlite_aditiva_e_retrocompativel(self):
        # 6A. Banco legado sem tabela trafego_campanha_atribuicoes e com duplicata legada de meta_ads
        db_legado = self.base / "legado.sqlite3"
        init_db(db_legado)
        with sqlite3.connect(db_legado) as conn:
            conn.execute("DROP INDEX IF EXISTS idx_conectores_meta_ads_conta_unica")
            conn.execute("DROP TABLE IF EXISTS trafego_campanha_atribuicoes")
            conn.execute(
                "INSERT INTO marcas (slug, nome, fuso_horario, ativa, criado_em, atualizado_em) VALUES ('m1', 'Marca 1', 'America/Sao_Paulo', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO marcas (slug, nome, fuso_horario, ativa, criado_em, atualizado_em) VALUES ('m2', 'Marca 2', 'America/Sao_Paulo', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
            )
            # Simula banco legado que já possuía duplicata antes da atualização
            for mid in (1, 2):
                conn.execute(
                    """
                    INSERT INTO conectores_integracao (
                        marca_id, provedor, nome, identificador_externo, modo_auth,
                        credencial_cifrada, criado_em, atualizado_em
                    ) VALUES (?, 'meta_ads', 'Legado', 'act_555666777', 'token_sistema', 'enc:v1:stub', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                    """,
                    (mid,),
                )
            conn.commit()

        # init_db deve migrar sem erro, criando trafego_campanha_atribuicoes e preservando registros legados
        init_db(db_legado)
        with sqlite3.connect(db_legado) as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'trafego_campanha_atribuicoes'"
            ).fetchone()
            self.assertIsNotNone(tbl)
            cnt = conn.execute("SELECT COUNT(*) FROM conectores_integracao WHERE provedor = 'meta_ads'").fetchone()[0]
            self.assertEqual(cnt, 2)

        # 6B. Banco novo/limpo recebe o índice único parcial de meta_ads
        with connect(self.cfg.db_path) as conn:
            idx = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_conectores_meta_ads_conta_unica'"
            ).fetchone()
            self.assertIsNotNone(idx)


if __name__ == "__main__":
    unittest.main()
