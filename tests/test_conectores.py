"""Conectores de leitura: Google Analytics, Google Ads, Meta Ads, TikTok Ads e Plausible."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from lxml import html as lxml_html

from app import cli as app_cli
from app.auth import criar_usuario
from app.conectores import (
    ConectorErro,
    GOOGLE_ADS_API_VERSION,
    GOOGLE_OAUTH_CALLBACK_PATH,
    GOOGLE_TOKEN_URI,
    HttpRespConector,
    listar_conectores_marca,
    registrar_conector,
    sincronizar_conector,
    sincronizar_conectores_pendentes,
    validar_service_account_google,
)
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from app.web import create_app


def _gerar_sa_teste() -> tuple[str, rsa.RSAPublicKey]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    sa = {
        "type": "service_account",
        "project_id": "projeto-teste",
        "client_email": "robo-seo@projeto-teste.iam.gserviceaccount.com",
        "private_key": pem,
        "token_uri": GOOGLE_TOKEN_URI,
    }
    return json.dumps(sa), priv.public_key()


class TestConectoresCriptografiaProtocolosEWeb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.cfg = load_config(
            {
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
                "SOCIAL_CONFIG_DIR": str(base / "cfg"),
                "SOCIAL_STATE_DIR": str(base / "state"),
                "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.marca = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        self.outra = criar_marca(self.cfg.db_path, slug="outra", nome="Outra")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            senha="SenhaAprovador!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
            nome="Helena",
        )
        criar_usuario(
            self.cfg.db_path,
            username="editora",
            senha="SenhaEditora!2026",
            papel="editor",
            marcas_slugs=["cafe-aurora"],
            nome="Editora",
        )

        self.sa_json, self.sa_pub = _gerar_sa_teste()
        self.ultimo_challenge: str | None = None
        self.forcar_erro_meta = False
        self.google_ads_reqs: list[dict] = []

        def fake_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpRespConector:
            # 1. Google OAuth2 Token (Service Account JWT RS256 e Authorization Code PKCE / Refresh)
            if url == GOOGLE_TOKEN_URI:
                form = parse_qs((body or b"").decode("utf-8"))
                grant = (form.get("grant_type") or [""])[0]
                if "jwt-bearer" in grant:
                    assertion = form["assertion"][0]
                    h_b64, c_b64, s_b64 = assertion.split(".")
                    pad_b64 = lambda s: s + "=" * (-len(s) % 4)
                    sig = base64.urlsafe_b64decode(pad_b64(s_b64))
                    # Valida criptograficamente a assinatura RS256 gerada por app/conectores.py!
                    self.sa_pub.verify(sig, f"{h_b64}.{c_b64}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
                    return HttpRespConector(200, json.dumps({"access_token": "ya29." + ("a" * 16)}).encode(), {})
                if grant == "authorization_code":
                    verifier = form["code_verifier"][0]
                    calc = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                    assert calc == self.ultimo_challenge, "PKCE code_verifier não confere com code_challenge!"
                    return HttpRespConector(
                        200,
                        json.dumps({"access_token": "ya29." + ("b" * 16), "refresh_token": "1//" + ("r" * 18)}).encode(),
                        {},
                    )
                if grant == "refresh_token":
                    return HttpRespConector(200, json.dumps({"access_token": "ya29." + ("c" * 16)}).encode(), {})

            # 3. Google Analytics 4 Data API
            if "analyticsdata.googleapis.com/v1beta/properties/" in url:
                assert headers.get("Authorization", "").startswith("Bearer ya29.")
                payload = {
                    "rows": [
                        {
                            "dimensionValues": [
                                {"value": "20261120"},
                                {"value": "Organic Search"},
                                {"value": "google"},
                                {"value": "organic"},
                                {"value": "(organic)"},
                                {"value": "/funcionalidades"},
                            ],
                            "metricValues": [{"value": "195"}, {"value": "160"}, {"value": "14"}, {"value": "0.34"}],
                        }
                    ]
                }
                return HttpRespConector(200, json.dumps(payload).encode(), {})

            # 4. Google Ads API (GAQL searchStream na versão canônica pinada, sem developer-token)
            if f"googleads.googleapis.com/{GOOGLE_ADS_API_VERSION}/customers/" in url:
                assert headers.get("Authorization") == "Bearer ya29." + ("c" * 16)
                assert all(k.lower() != "developer-token" for k in headers), f"Header developer-token não deve ser enviado: {headers}"
                self.google_ads_reqs.append({"url": url, "headers": dict(headers)})
                q = json.loads((body or b"{}").decode("utf-8")).get("query", "")
                if "FROM campaign" in q:
                    res = [
                        {
                            "results": [
                                {
                                    "segments": {"date": "2026-11-20"},
                                    "campaign": {"id": "7788", "name": "Busca Institucional Aurora"},
                                    "metrics": {
                                        "costMicros": "185500000",
                                        "conversionsValue": 640.0,
                                        "conversions": 8.0,
                                        "clicks": 92,
                                        "impressions": 1400,
                                    },
                                }
                            ]
                        }
                    ]
                else:
                    res = [
                        {
                            "results": [
                                {
                                    "segments": {"date": "2026-11-20"},
                                    "campaign": {"name": "Busca Institucional Aurora"},
                                    "searchTermView": {"searchTerm": "receita de cafe gratis pdf"},
                                    "metrics": {"costMicros": "74000000", "conversions": 0.0, "clicks": 38, "impressions": 410},
                                }
                            ]
                        }
                    ]
                return HttpRespConector(200, json.dumps(res).encode(), {})

            # 5. Meta Marketing API
            if "graph.facebook.com/" in url and "/insights" in url:
                assert "access_token=" not in url
                assert headers.get("Authorization", "").startswith("Bearer EAA")
                if self.forcar_erro_meta:
                    erro_vazando = {"error": {"message": "Invalid OAuth token EAAsecretTokenLeak999999999"}}
                    return HttpRespConector(401, json.dumps(erro_vazando).encode(), {})
                payload = {
                    "data": [
                        {
                            "campaign_id": "cmp_meta_1",
                            "campaign_name": "Reels Conversao Direta",
                            "date_start": json.loads(parse_qs(urlsplit(url).query)["time_range"][0])["until"],
                            "spend": "210.40",
                            "impressions": "4800",
                            "inline_link_clicks": "135",
                            "frequency": "1.6",
                            "actions": [
                                {"action_type": "link_click", "value": "135"},
                                {"action_type": "purchase", "value": "6"},
                                {"action_type": "omni_purchase", "value": "6"},
                            ],
                            "action_values": [{"action_type": "purchase", "value": "780.00"}],
                        }
                    ]
                }
                return HttpRespConector(200, json.dumps(payload).encode(), {})

            # 6. TikTok Business API
            if "business-api.tiktok.com/open_api/v1.3/report/integrated/get/" in url:
                assert headers.get("Access-Token") == "TTK" + ("t" * 18)
                payload = {
                    "code": 0,
                    "data": {
                        "list": [
                            {
                                "dimensions": {"campaign_id": "ttk_1", "stat_time_day": "2026-11-20 00:00:00"},
                                "metrics": {
                                    "campaign_name": "TikTok Spark Graos",
                                    "spend": "95.00",
                                    "impressions": "3100",
                                    "clicks": "88",
                                    "conversion": "4",
                                    "frequency": "1.4",
                                },
                            }
                        ]
                    },
                }
                return HttpRespConector(200, json.dumps(payload).encode(), {})

            # 7. Plausible Analytics API v2
            if url.endswith("/api/v2/query"):
                assert headers.get("Authorization") == "Bearer plaus" + ("p" * 16)
                payload = {
                    "results": [
                        {
                            "dimensions": ["2026-11-20", "instagram", "bio", "onda-1", "/"],
                            "metrics": [70, 82, 5, 41.2],
                        }
                    ]
                }
                return HttpRespConector(200, json.dumps(payload).encode(), {})

            raise AssertionError(f"URL inesperada no transporte de teste: {url}")

        self.transport = fake_transport
        self.app = create_app(self.cfg, conector_transport=self.transport)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {**self.hdrs, "Origin": self.cfg.public_url}

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, usuario: str, senha: str) -> str:
        r = self.client.post(
            "/entrar",
            data={"usuario": usuario, "senha": senha, "proximo": "/"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r.status_code, 303)
        html = self.client.get("/", headers=self.hdrs).get_data(as_text=True)
        return re.search(r'name="csrf_token"\s+value="([^"]+)"', html).group(1)

    def test_criptografia_aad_anti_transplante_e_sanitizacao_segredos(self):
        # Service account com token_uri adulterado é rejeitada
        sa_ruim = json.loads(self.sa_json)
        sa_ruim["token_uri"] = "https://atacante.exemplo.com/token"
        with self.assertRaises(ConectorErro):
            validar_service_account_google(json.dumps(sa_ruim))

        c1 = registrar_conector(
            self.cfg,
            marca_id=self.marca["id"],
            provedor="meta_ads",
            nome="Meta Principal",
            identificador_externo="act_111222333",
            modo_auth="token_sistema",
            segredo_payload={"access_token": "EAA" + ("m" * 22)},
        )
        c2 = registrar_conector(
            self.cfg,
            marca_id=self.outra["id"],
            provedor="meta_ads",
            nome="Meta Outra",
            identificador_externo="act_999888777",
            modo_auth="token_sistema",
            segredo_payload={"access_token": "EAA" + ("n" * 22)},
        )

        # Verifica que o banco não contém texto claro e que listar_conectores_marca omite credencial_cifrada
        with connect(self.cfg.db_path) as conn:
            raw_enc = conn.execute("SELECT credencial_cifrada FROM conectores_integracao WHERE id = ?", (c1["id"],)).fetchone()[0]
            self.assertTrue(raw_enc.startswith("enc:v1:"))
            self.assertNotIn("EAA" + ("m" * 12), raw_enc)
            # Tenta transplantar o ciphertext de c1 para c2 (outra marca/ID) -> AAD bloqueia!
            conn.execute("UPDATE conectores_integracao SET credencial_cifrada = ? WHERE id = ?", (raw_enc, c2["id"]))

        lista_pub = listar_conectores_marca(self.cfg.db_path, marca_id=self.marca["id"])
        self.assertNotIn("credencial_cifrada", lista_pub[0])

        with self.assertRaises(ConectorErro):
            sincronizar_conector(self.cfg, marca_slug="outra", conector_id=c2["id"], transport=self.transport)

        # Sanitizador remove qualquer vazamento de token em erro de API
        self.forcar_erro_meta = True
        with self.assertRaises(ConectorErro) as ctx:
            sincronizar_conector(self.cfg, marca_slug="cafe-aurora", conector_id=c1["id"], transport=self.transport)
        self.assertNotIn("EAA" + ("x" * 18), str(ctx.exception))
        self.assertIn("[CREDENTIAL_REDACTED]", str(ctx.exception))

    def test_todos_os_conectores_via_web_oauth_pkce_e_rbac(self):
        csrf = self._login("helena", "SenhaAprovador!2026")

        # 2. Google Analytics 4 via Service Account + Meta Ads + TikTok Ads + Plausible
        for post_data in (
            {
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "provedor": "google_ga4",
                "modo_auth": "service_account",
                "identificador_externo": "properties/44556677",
                "service_account_json": self.sa_json,
            },
            {
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "provedor": "meta_ads",
                "identificador_externo": "act_55667788",
                "segredo_token": "EAA" + ("v" * 22),
            },
            {
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "provedor": "tiktok_ads",
                "identificador_externo": "7001122334455",
                "segredo_token": "TTK" + ("t" * 18),
            },
            {
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "provedor": "plausible_web",
                "identificador_externo": "aurora.exemplo.com.br",
                "segredo_token": "plaus" + ("p" * 16),
            },
        ):
            rr = self.client.post("/conectores/registrar", data=post_data, headers=self.post_hdrs)
            self.assertEqual(rr.status_code, 303)

        # 3. Google Ads via fluxo OAuth 2.0 completo (App -> Iniciar PKCE S256 -> Callback)
        r_app = self.client.post(
            "/conectores/oauth/google/app",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "client_id": "1234567890-abc.apps.googleusercontent.com",
                "client_secret": "GOCSPX-" + ("s" * 16),
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_app.status_code, 303)

        r_ini = self.client.post(
            "/conectores/oauth/google/iniciar",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "provedor": "google_ads",
                "identificador_externo": "123-456-7890",
                "login_customer_id": "999-888-7777",
            },
            headers=self.post_hdrs,
        )
        self.assertEqual(r_ini.status_code, 303)
        loc_auth = r_ini.headers["Location"]
        qs_auth = parse_qs(urlsplit(loc_auth).query)
        self.assertEqual(qs_auth["code_challenge_method"][0], "S256")
        self.ultimo_challenge = qs_auth["code_challenge"][0]
        oauth_state = qs_auth["state"][0]

        r_cb = self.client.get(
            f"{GOOGLE_OAUTH_CALLBACK_PATH}?state={oauth_state}&code=4/0AeanCodeValido",
            headers=self.hdrs,
        )
        self.assertEqual(r_cb.status_code, 303)
        self.assertEqual(r_cb.headers.get("Referrer-Policy"), "no-referrer")

        # Sincroniza todos os conectores de tráfego (GA4, Meta Ads, TikTok Ads, Plausible e Google Ads)
        for cn in listar_conectores_marca(self.cfg.db_path, marca_id=self.marca["id"], frente="trafego"):
            rs = self.client.post(
                f"/conectores/{cn['id']}/sincronizar",
                data={"csrf_token": csrf, "marca": "cafe-aurora"},
                headers=self.post_hdrs,
            )
            self.assertEqual(rs.status_code, 303)

        # 5. Verifica invariantes Design Web v3 nas telas populadas com todos os conectores
        for rota, marcador in (
            ("/trafego?marca=cafe-aurora&inicio=2026-11-20&fim=2026-11-20", "receita de cafe gratis pdf"),
        ):
            resp = self.client.get(rota, headers=self.hdrs)
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn(marcador, html)
            self.assertNotIn("<script", html.lower())
            self.assertNotIn("(s)", html)
            self.assertNotIn("EAA" + ("v" * 15), html)
            self.assertNotIn("GOCSPX-", html)
            if rota.startswith("/trafego"):
                self.assertNotIn('name="developer_token"', html)
                self.assertIn('name="login_customer_id"', html)
                self.assertIn("App Conversion Tracking and Remarketing", html)
            doc = lxml_html.fromstring(html)
            self.assertEqual(len(doc.xpath("//*[@style]")), 0)
            primarios = doc.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
            self.assertEqual(len(primarios), 1)

        # 6. Cooldown de auto_sync respeita janela de 24h quando já sincronizado agora
        res_auto = sincronizar_conectores_pendentes(self.cfg, apenas_auto=True, transport=self.transport)
        self.assertEqual(len(res_auto["sincronizados"]), 0)
        self.assertGreaterEqual(res_auto["ignorados_cooldown"], 1)

        # 7. RBAC: editor não pode registrar nem sincronizar conectores externos (403)
        csrf_ed = self._login("editora", "SenhaEditora!2026")
        self.assertEqual(
            self.client.post(
                "/conectores/registrar",
                data={
                    "csrf_token": csrf_ed,
                    "marca": "cafe-aurora",
                    "provedor": "meta_ads",
                    "identificador_externo": "act_12345",
                    "segredo_token": "EAA" + ("z" * 18),
                },
                headers=self.post_hdrs,
            ).status_code,
            403,
        )

    def test_cli_registrar_conector_sem_segredo_em_argv(self):
        cred_file = Path(self.tmp.name) / "cred.json"
        cred_file.write_text(json.dumps({"access_token": "EAA" + ("k" * 20)}), encoding="utf-8")
        env_patch = {
            "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            "SOCIAL_CONFIG_DIR": str(self.cfg.config_dir),
            "SOCIAL_STATE_DIR": str(self.cfg.state_dir),
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
        }
        with patch.dict("os.environ", env_patch, clear=False):
            rc = app_cli.main(
                [
                    "registrar-conector",
                    "--marca",
                    "cafe-aurora",
                    "--provedor",
                    "meta_ads",
                    "--identificador",
                    "act_777888999",
                    "--modo-auth",
                    "token_sistema",
                    "--arquivo-credencial",
                    str(cred_file),
                    "--auto-sync",
                ]
            )
            self.assertEqual(rc, 0)

    def test_google_ads_sem_developer_token_mcc_opcional_e_compatibilidade_credencial_legada(self):
        from app.conectores import _aad_conector, _resolver_chave_tokens
        from app.cripto import cifrar_segredo

        # 1. Registro direto sem developer_token e sem MCC (acesso direto à conta anunciante)
        c_direto = registrar_conector(
            self.cfg,
            marca_id=self.marca["id"],
            provedor="google_ads",
            nome="Google Ads Direto",
            identificador_externo="123-456-7890",
            modo_auth="oauth2",
            segredo_payload={
                "client_id": "1234567890-abc.apps.googleusercontent.com",
                "client_secret": "GOCSPX-" + ("s" * 16),
                "refresh_token": "1//" + ("r" * 18),
            },
        )
        self.google_ads_reqs.clear()
        res_direto = sincronizar_conector(
            self.cfg,
            marca_slug="cafe-aurora",
            conector_id=c_direto["id"],
            inicio="2026-11-20",
            fim="2026-11-20",
            transport=self.transport,
        )
        self.assertTrue(res_direto["ok"])
        self.assertGreaterEqual(len(self.google_ads_reqs), 2)
        for req in self.google_ads_reqs:
            self.assertIn(f"/{GOOGLE_ADS_API_VERSION}/customers/1234567890/googleAds:searchStream", req["url"])
            self.assertTrue(all(k.lower() != "developer-token" for k in req["headers"]))
            self.assertTrue(all(k.lower() != "login-customer-id" for k in req["headers"]))

        # 2. Rejeita login_customer_id igual à conta anunciante (diferencia conta anunciante vs MCC)
        with self.assertRaises(ConectorErro):
            registrar_conector(
                self.cfg,
                marca_id=self.marca["id"],
                provedor="google_ads",
                nome="Google Ads MCC Igual",
                identificador_externo="123-456-7890",
                modo_auth="oauth2",
                segredo_payload={
                    "client_id": "1234567890-abc.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-" + ("s" * 16),
                    "refresh_token": "1//" + ("r" * 18),
                    "login_customer_id": "123-456-7890",
                },
            )

        # 3. Compatibilidade com credencial antiga no SQLite contendo developer_token (e MCC distinto)
        token_legado = "DEVLEGADO" + ("9" * 10)
        key = _resolver_chave_tokens(self.cfg)
        cred_legada = {
            "client_id": "1234567890-abc.apps.googleusercontent.com",
            "client_secret": "GOCSPX-" + ("s" * 16),
            "refresh_token": "1//" + ("r" * 18),
            "developer_token": token_legado,
            "login_customer_id": "9998887777",
        }
        enc_legada = cifrar_segredo(
            json.dumps(cred_legada, ensure_ascii=False, sort_keys=True),
            key,
            aad=_aad_conector(c_direto["id"], self.marca["id"], "google_ads"),
        )
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "UPDATE conectores_integracao SET credencial_cifrada = ?, config_publica_json = ? WHERE id = ?",
                (
                    enc_legada,
                    json.dumps({"developer_token": token_legado, "login_customer_id": "9998887777"}),
                    c_direto["id"],
                ),
            )

        # Listagem nunca expõe developer_token legado
        lista = listar_conectores_marca(self.cfg.db_path, marca_id=self.marca["id"], frente="trafego")
        item_gads = [x for x in lista if x["id"] == c_direto["id"]][0]
        self.assertNotIn("developer_token", item_gads["config_publica"])
        self.assertNotIn(token_legado, json.dumps(item_gads))

        # Sincronização com credencial antiga funciona sem enviar header developer-token,
        # enviando apenas login-customer-id da MCC distinta da conta anunciante.
        self.google_ads_reqs.clear()
        res_leg = sincronizar_conector(
            self.cfg,
            marca_slug="cafe-aurora",
            conector_id=c_direto["id"],
            inicio="2026-11-20",
            fim="2026-11-20",
            transport=self.transport,
        )
        self.assertTrue(res_leg["ok"])
        self.assertGreaterEqual(len(self.google_ads_reqs), 2)
        for req in self.google_ads_reqs:
            self.assertIn(f"/{GOOGLE_ADS_API_VERSION}/customers/1234567890/googleAds:searchStream", req["url"])
            self.assertTrue(all(k.lower() != "developer-token" for k in req["headers"]))
            self.assertEqual(req["headers"].get("login-customer-id"), "9998887777")


if __name__ == "__main__":
    unittest.main()
