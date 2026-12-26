"""Testes completos do conector nativo Meta Instagram (Unified Login config_id + Token Direto)."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import tempfile
import traceback
import unittest
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from PIL import Image

from app import config_social
from app.auth import autenticar_usuario, criar_usuario
from app.config import (
    AppConfig,
    ConfigErro,
    carregar_segredos,
    carregar_token_enc_key,
    garantir_token_enc_key,
    gerar_segredos,
)
from app.contas import vincular_conta_marca
from app.cripto import CriptoErro, cifrar_segredo, decifrar_segredo, montar_aad_conta
from app.db import connect, init_db
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca
from app.meta_instagram import (
    MetaInstagramClient,
    MetaInstagramErro,
    MetaInstagramPublicador,
    OAUTH_BIND_COOKIE_NAME,
    concluir_oauth_unificado,
    conectar_por_token,
    iniciar_oauth_unificado,
)
from app.metricas import coletar_metricas_posts, listar_metricas_por_ordens
from app.ordens import (
    OrdemConflitoErro,
    OrdemValidacaoErro,
    cancelar_ordem,
    criar_ordem_envio,
    decidir_ordem_atrasada,
    executar_ordem,
    processar_ordens,
    reconciliar_ordem,
)
from app.publicador import (
    FakePublicador,
    MidiaRecusadaErro,
    PublicadorIndisponivelErro,
    PublicadorTimeoutErro,
    RoteadorPublicador,
)
from app.web import create_app


class _FakeClock:
    def __init__(self, iso_start: str = "2026-11-27T15:00:00+00:00") -> None:
        self.now = dt.datetime.fromisoformat(iso_start).timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _MockMetaTransport:
    """Mock determinístico da Graph API Meta; valida segurança de transporte em todas as chamadas."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.routes: list[tuple[str, str, Any]] = []
        self.default_status = 404
        self.default_body: Any = {"error": {"message": "not found", "code": 404}}

    def add(self, method: str, url_pattern: str, handler_or_resp: Any) -> None:
        self.routes.append((method.upper(), url_pattern, handler_or_resp))

    def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        timeout: tuple[float, float] = (5.0, 30.0),
        allow_redirects: bool = False,
    ) -> tuple[int, bytes]:
        # Regras invioláveis verificadas em toda chamada
        assert allow_redirects is False, "allow_redirects deve ser sempre False"
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        assert parsed.hostname in ("graph.facebook.com", "graph.instagram.com")
        assert "access_token" not in (params or {}), "access_token NUNCA pode ir em query string"
        assert "access_token=" not in url, "access_token NUNCA pode aparecer na URL"

        call_rec = {
            "method": method.upper(),
            "url": url,
            "headers": dict(headers),
            "params": dict(params or {}),
            "data": dict(data or {}),
        }
        self.calls.append(call_rec)

        for r_method, pattern, responder in reversed(self.routes):
            if r_method == method.upper() and re.search(pattern, url):
                if callable(responder):
                    res = responder(call_rec)
                else:
                    res = responder
                if isinstance(res, BaseException):
                    raise res
                status, payload = res
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                return status, raw

        return self.default_status, json.dumps(self.default_body).encode("utf-8")


def _make_cfg(base: Path) -> AppConfig:
    cfg_dir = base / "cfg"
    state_dir = base / "state"
    gerar_segredos(cfg_dir)
    cfg = AppConfig(
        config_dir=cfg_dir,
        state_dir=state_dir,
        db_path=state_dir / "social.sqlite3",
        media_dir=state_dir / "midia",
        apps_dir=state_dir / "apps",
        public_url="https://social.exemplo.com.br",
        host="social.exemplo.com.br",
        port=3147,
        postiz_url="http://127.0.0.1:19999",
        postiz_key_path=cfg_dir / "postiz-api-key",
        session_ttl_seconds=28800,
        session_renew_after_seconds=3600,
        lockout_max_failures=5,
        lockout_window_seconds=900,
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    return cfg


def _make_signed_request(payload: dict[str, Any], secret: str) -> str:
    enc_payload = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).rstrip(b"=").decode("ascii")
    sig = hmac.digest(secret.encode("utf-8"), enc_payload.encode("ascii"), "sha256")
    enc_sig = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{enc_sig}.{enc_payload}"


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "csrf_token não encontrado no HTML"
    return m.group(1)


def _criar_lote_pecas(
    cfg: AppConfig,
    tmp: Path,
    sessao,
    *,
    codigo: str,
    formato: str = "imagem",
    slides: int = 1,
    com_video: bool = False,
    legenda: str = "Legenda oficial Aurora",
    agendado_para: str | None = None,
    marca_slug: str = "cafe-aurora",
) -> dict[str, Any]:
    pasta = tmp / f"lote-{codigo}"
    arqs: list[dict[str, Any]] = []
    if com_video and slides == 1:
        rel = Path("P01/reel.mp4")
        full = pasta / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomFAKE_VIDEO_DATA")
        arqs.append(
            {
                "arquivo": rel.as_posix(),
                "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                "mime_type": "video/mp4",
                "width": 1080,
                "height": 1920,
                "duration_seconds": 12.0,
            }
        )
    else:
        for i in range(1, slides + 1):
            if com_video and i == slides:
                rel = Path(f"P01/{i:02d}.mp4")
                full = pasta / rel
                full.parent.mkdir(parents=True, exist_ok=True)
                full.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomSLIDE_VID")
                arqs.append(
                    {
                        "arquivo": rel.as_posix(),
                        "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                        "mime_type": "video/mp4",
                        "width": 1080,
                        "height": 1350,
                        "duration_seconds": 6.0,
                    }
                )
            else:
                rel = Path(f"P01/{i:02d}.png")
                full = pasta / rel
                full.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGBA", (320, 400), (40, 50, 90 + i * 10, 220)).save(full, "PNG")
                arqs.append(
                    {
                        "arquivo": rel.as_posix(),
                        "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                        "mime_type": "image/png",
                        "width": 320,
                        "height": 400,
                    }
                )

    manifesto = {
        "marca": marca_slug,
        "codigo": codigo,
        "semana": "2026-11-27",
        "nome": f"Lote {codigo}",
        "resumo": "Lote de teste Meta Instagram",
        "pecas": [
            {
                "codigo": "P01",
                "ordem": 1,
                "titulo": f"Peça {codigo}",
                "formato": formato,
                "redes": ["Instagram"],
                "legendas": {"Instagram": legenda},
                "texto_alternativo": "Descrição acessível da imagem Aurora",
                "agendado_para": agendado_para,
                "arquivos": arqs,
            }
        ],
    }
    (pasta / "manifesto-tecnico.json").write_text(json.dumps(manifesto), encoding="utf-8")
    imp = importar_lote(cfg, pasta, marca_slug=marca_slug)
    registrar_decisao(
        cfg,
        sessao=sessao,
        lote_id=imp["lote_id"],
        revisao_id=imp["revisao_id"],
        acao="aprovar_e_publicar",
        comentario="Aprovado para teste",
    )
    with connect(cfg.db_path) as conn:
        peca = conn.execute(
            "SELECT id FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = 'P01'",
            (imp["revisao_id"],),
        ).fetchone()
    imp["peca_id"] = int(peca["id"])
    return imp


class TestCriptoESegredosCompat(unittest.TestCase):
    def test_aes256_gcm_roundtrip_aad_e_adulteracao_rejeitada(self) -> None:
        chave = os.urandom(32)
        aad1 = montar_aad_conta(10, "instagram-unified")
        aad2 = montar_aad_conta(11, "instagram-unified")
        segredo = "EAAG_TOKEN_SINTETICO_TESTE_9999888877776666"

        c1 = cifrar_segredo(segredo, chave, aad=aad1)
        c2 = cifrar_segredo(segredo, chave, aad=aad1)
        self.assertTrue(c1.startswith("enc:v1:"))
        self.assertNotEqual(c1, c2)  # nonce aleatório 12B
        self.assertNotIn(segredo, c1)
        self.assertEqual(decifrar_segredo(c1, chave, aad=aad1), segredo)

        # AAD diferente (transplante para outra conta) deve falhar
        with self.assertRaises(CriptoErro):
            decifrar_segredo(c1, chave, aad=aad2)

        # Chave errada deve falhar
        with self.assertRaises(CriptoErro):
            decifrar_segredo(c1, os.urandom(32), aad=aad1)

        # Adulteração de 1 byte no ciphertext deve falhar sem __cause__
        raw = bytearray(base64.urlsafe_b64decode(c1[len("enc:v1:"):]))
        raw[-1] ^= 0x01
        adulterado = "enc:v1:" + base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
        with self.assertRaises(CriptoErro) as ctx_tag:
            decifrar_segredo(adulterado, chave, aad=aad1)
        self.assertIsNone(ctx_tag.exception.__cause__)

        # Base64 inválido deve falhar sem __cause__
        with self.assertRaises(CriptoErro) as ctx_b64:
            decifrar_segredo("enc:v1:!!!invalido!!!", chave, aad=aad1)
        self.assertIsNone(ctx_b64.exception.__cause__)

        # Formato ou tamanho de chave inválido
        with self.assertRaises(CriptoErro):
            cifrar_segredo(segredo, b"curta")
        with self.assertRaises(CriptoErro):
            decifrar_segredo("plain-text", chave, aad=aad1)

    def test_carregar_token_enc_key_read_only_nao_cria_nem_modifica_arquivos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir(mode=0o700)
            legado = {
                "session_hmac": "a" * 64,
                "ip_hmac": "b" * 64,
                "media_sign_key": "c" * 64,
                "rotation_id": "d" * 32,
                "created_at": "2026-11-26T00:00:00Z",
            }
            sec_path = cfg_dir / "segredos.json"
            sec_path.write_text(json.dumps(legado, indent=2), encoding="utf-8")
            os.chmod(sec_path, 0o600)

            antes_arqs = sorted(p.name for p in cfg_dir.iterdir())
            antes_bytes = sec_path.read_bytes()
            antes_mtime = sec_path.stat().st_mtime_ns

            # Mesmo em diretório somente leitura (como ProtectHome=read-only), falha limpo sem criar .segredos.lock
            os.chmod(cfg_dir, 0o500)
            try:
                with self.assertRaises(ConfigErro):
                    carregar_token_enc_key(cfg_dir)
                self.assertEqual(sorted(p.name for p in cfg_dir.iterdir()), antes_arqs)
                self.assertEqual(sec_path.read_bytes(), antes_bytes)
                self.assertEqual(sec_path.stat().st_mtime_ns, antes_mtime)
            finally:
                os.chmod(cfg_dir, 0o700)

    def test_auto_gerar_token_enc_key_preserva_chaves_de_sessao_existentes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "cfg"
            cfg_dir.mkdir(mode=0o700)
            # Simula segredos.json legado de produção SEM token_enc_key
            legado = {
                "session_hmac": "a" * 64,
                "ip_hmac": "b" * 64,
                "media_sign_key": "c" * 64,
                "rotation_id": "d" * 32,
                "created_at": "2026-11-26T00:00:00Z",
            }
            sec_path = cfg_dir / "segredos.json"
            sec_path.write_text(json.dumps(legado, indent=2), encoding="utf-8")
            os.chmod(sec_path, 0o600)

            # carregar_segredos legado continua funcionando
            antes = carregar_segredos(cfg_dir)
            self.assertNotIn("token_enc_key", antes)

            # garantir_token_enc_key gera token_enc_key SEM rotacionar session_hmac/ip_hmac/media_sign_key
            k1 = garantir_token_enc_key(cfg_dir)
            self.assertEqual(len(k1), 32)
            depois = carregar_segredos(cfg_dir)
            self.assertEqual(depois["session_hmac"], legado["session_hmac"])
            self.assertEqual(depois["ip_hmac"], legado["ip_hmac"])
            self.assertEqual(depois["media_sign_key"], legado["media_sign_key"])
            self.assertEqual(depois["rotation_id"], legado["rotation_id"])
            self.assertEqual((sec_path.stat().st_mode & 0o777), 0o600)

            # Chamada subsequente retorna a mesma chave (idempotente)
            k2 = garantir_token_enc_key(cfg_dir)
            self.assertEqual(k1, k2)


class TestMetaInstagramUnifiedCompleto(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-meta-ig-")
        self.root = Path(self._tmp.name)
        self.clock = _FakeClock("2026-11-27T15:00:00+00:00")
        self.cfg = _make_cfg(self.root)
        criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora", fuso_horario="America/Sao_Paulo")
        criar_marca(self.cfg.db_path, slug="marca-beta", nome="Marca Beta", fuso_horario="America/Sao_Paulo")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha="SenhaForteMeta!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_aurora",
            nome="Editor",
            senha="SenhaEditorMeta!2026",
            papel="editor",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="aprov_beta",
            nome="Beta",
            senha="SenhaBetaMeta!2026",
            papel="aprovador",
            marcas_slugs=["marca-beta"],
        )
        _, self.sessao_helena = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaForteMeta!2026", ip="127.0.0.1", clock=self.clock
        )
        _, self.sessao_beta = autenticar_usuario(
            self.cfg, username="aprov_beta", senha="SenhaBetaMeta!2026", ip="127.0.0.1", clock=self.clock
        )
        self.transport = _MockMetaTransport()
        self.client = MetaInstagramClient(transport=self.transport, clock=self.clock)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _login_web(self, flask_client, username: str, senha: str) -> str:
        r = flask_client.post(
            "/entrar",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"usuario": username, "senha": senha},
        )
        self.assertEqual(r.status_code, 303)
        page = flask_client.get("/redes" if username != "editor_aurora" else "/", base_url=self.cfg.public_url)
        return _extract_csrf(page.get_data(as_text=True))

    def test_token_direto_eaa_unified_e_iga_descoberta_mascaramento_e_governanca(self) -> None:
        token_eaa = "EAAG_SYNTHETIC_UNIFIED_TOKEN_1234567890ABCDEF"
        token_iga = "IGAA_SYNTHETIC_IG_TOKEN_9876543210ZYXWVUT"
        exp_ts = int(self.clock() + 50 * 86400)

        # 1. EAA... com descoberta via debug_token granular_scopes.target_ids (SEM Página Facebook!)
        self.transport.add(
            "GET",
            r"/v25\.0/debug_token$",
            (
                200,
                {
                    "data": {
                        "is_valid": True,
                        "type": "SYSTEM_USER",
                        "expires_at": exp_ts,
                        "scopes": ["instagram_basic", "instagram_content_publish", "instagram_manage_insights"],
                        "granular_scopes": [
                            {"scope": "instagram_basic", "target_ids": ["17841400000000001"]},
                        ],
                    }
                },
            ),
        )
        self.transport.add(
            "GET",
            r"/v25\.0/17841400000000001$",
            (200, {"id": "17841400000000001", "username": "cafe.aurora.oficial", "name": "Aurora"}),
        )
        self.transport.add("GET", r"/v25\.0/me/accounts$", (200, {"data": []}))

        app = create_app(self.cfg, clock=self.clock, meta_client=self.client)
        web = app.test_client()
        csrf = self._login_web(web, "helena", "SenhaForteMeta!2026")

        # POST /redes/instagram-unified/token conecta conta com sucesso
        r_ok = web.post(
            "/redes/instagram-unified/token",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "marca": "cafe-aurora", "access_token": token_eaa, "ig_user_id": ""},
        )
        self.assertEqual(r_ok.status_code, 303)
        self.assertIn("aviso=ig_token_conectada", r_ok.headers["Location"])

        # Verifica Authorization: Bearer usado e zero vazamento em /redes HTML
        r_redes = web.get("/redes", base_url=self.cfg.public_url)
        html = r_redes.get_data(as_text=True)
        self.assertEqual(r_redes.status_code, 200)
        self.assertIn("@cafe.aurora.oficial", html)
        self.assertNotIn(token_eaa, html)
        self.assertTrue(
            any(c["headers"].get("Authorization") == f"Bearer {token_eaa}" for c in self.transport.calls)
        )

        # Verifica token cifrado em repouso no SQLite e ZERO ordens criadas automaticamente
        with connect(self.cfg.db_path) as conn:
            conta = conn.execute("SELECT * FROM contas_sociais WHERE postiz_id = 'meta-ig:17841400000000001'").fetchone()
            cred = conn.execute("SELECT * FROM contas_credenciais_nativas WHERE conta_id = ?", (conta["id"],)).fetchone()
            ordens_n = conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0]
        self.assertEqual(conta["provedor"], "instagram-unified")
        self.assertEqual(conta["modo"], "automatico")
        self.assertEqual(cred["api_host"], "graph.facebook.com")
        self.assertTrue(cred["access_token_enc"].startswith("enc:v1:"))
        self.assertNotIn(token_eaa, cred["access_token_enc"])
        self.assertEqual(ordens_n, 0)

        # 2. Cross-brand bloqueado: marca-beta não pode acessar nem sequestrar mesma conta IG
        r_cross = web.post(
            "/redes/instagram-unified/token",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "marca": "marca-beta", "access_token": token_eaa},
        )
        self.assertEqual(r_cross.status_code, 404)

        web_beta = app.test_client()
        csrf_beta = self._login_web(web_beta, "aprov_beta", "SenhaBetaMeta!2026")
        r_hijack = web_beta.post(
            "/redes/instagram-unified/token",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf_beta, "marca": "marca-beta", "access_token": token_eaa},
        )
        self.assertEqual(r_hijack.status_code, 409)

        # Editor recebe 403
        web_ed = app.test_client()
        csrf_ed = self._login_web(web_ed, "editor_aurora", "SenhaEditorMeta!2026")
        r_ed = web_ed.post(
            "/redes/instagram-unified/token",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf_ed, "marca": "cafe-aurora", "access_token": token_eaa},
        )
        self.assertEqual(r_ed.status_code, 403)

        # 3. IGA... (graph.instagram.com/v25.0/me) com detecção automática
        self.transport.add(
            "GET",
            r"graph\.instagram\.com/v25\.0/me$",
            (200, {"user_id": "17841409999888877", "id": "999111", "username": "aurora_ig_login", "name": "Aurora IGA"}),
        )
        res_iga = conectar_por_token(
            self.cfg,
            self.sessao_helena,
            marca_slug="cafe-aurora",
            access_token=token_iga,
            client=self.client,
            clock=self.clock,
        )
        self.assertEqual(res_iga["api_host"], "graph.instagram.com")
        self.assertEqual(res_iga["ig_user_id"], "17841409999888877")
        self.assertEqual(res_iga["username"], "aurora_ig_login")

        # 4. ig_user_id manual (ex.: múltiplas contas) + rejeição de ig_user_id inválido + token inválido sem vazar token
        res_manual = conectar_por_token(
            self.cfg,
            self.sessao_helena,
            marca_slug="cafe-aurora",
            access_token=token_eaa,
            ig_user_id="17841400000000001",
            client=self.client,
            clock=self.clock,
        )
        self.assertEqual(res_manual["ig_user_id"], "17841400000000001")

        with self.assertRaises(MetaInstagramErro):
            conectar_por_token(
                self.cfg,
                self.sessao_helena,
                marca_slug="cafe-aurora",
                access_token=token_eaa,
                ig_user_id="123abc",
                client=self.client,
                clock=self.clock,
            )

        # Token inválido (401) e redirect 302 recusado sem vazar token no HTML de erro
        token_ruim = "EAAG_TOKEN_INVALIDO_SIGILOSO_111122223333"
        self.transport.add(
            "GET",
            r"/v25\.0/debug_token$",
            (401, {"error": {"code": 190, "message": f"Invalid OAuth token {token_ruim}"}}),
        )
        r_inv = web.post(
            "/redes/instagram-unified/token",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "marca": "cafe-aurora", "access_token": token_ruim},
        )
        self.assertEqual(r_inv.status_code, 400)
        self.assertNotIn(token_ruim, r_inv.get_data(as_text=True))

        # Redirect 302 da Meta deve ser recusado
        self.transport.add("GET", r"/v25\.0/debug_token$", (302, {}))
        with self.assertRaises(MetaInstagramErro):
            self.client.inspecionar_token_facebook(token_eaa)

    def test_oauth_unified_login_config_id_state_unico_callback_e_meta_webhook(self) -> None:
        app = create_app(self.cfg, clock=self.clock, meta_client=self.client)
        web = app.test_client()
        csrf = self._login_web(web, "helena", "SenhaForteMeta!2026")

        # 1. Rejeita config_id não numérico
        r_bad_cfg = web.post(
            "/redes/instagram-unified/aplicativo",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "app_id": "1234567890", "app_secret": "meta-unified-secret-test-99", "config_id": "abc-invalido"},
        )
        self.assertEqual(r_bad_cfg.status_code, 409)

        # 2. Salva App ID, App Secret e config_id válidos
        r_save = web.post(
            "/redes/instagram-unified/aplicativo",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "app_id": "1234567890", "app_secret": "meta-unified-secret-test-99", "config_id": "987654321012345"},
        )
        self.assertEqual(r_save.status_code, 303)
        self.assertIn("aviso=ig_unified_salvo", r_save.headers["Location"])
        # Segredo NUNCA aparece em /redes HTML, mas botão Conectar via Unified Login aparece!
        html_redes = web.get("/redes", base_url=self.cfg.public_url).get_data(as_text=True)
        self.assertNotIn("meta-unified-secret-test-99", html_redes)
        self.assertIn("Conectar via Unified Login", html_redes)
        self.assertIn("https://social.exemplo.com.br/integrations/social/instagram-unified", html_redes)

        # 3. Webhook /meta/exclusao-dados e /meta/desautorizar usam app_secret de instagram-unified.json!
        sr = _make_signed_request({"user_id": "445566", "algorithm": "HMAC-SHA256"}, "meta-unified-secret-test-99")
        r_wh = web.post("/meta/exclusao-dados", base_url=self.cfg.public_url, data={"signed_request": sr})
        self.assertEqual(r_wh.status_code, 200)
        self.assertTrue(r_wh.get_json()["confirmation_code"])
        r_deauth = web.post("/meta/desautorizar", base_url=self.cfg.public_url, data={"signed_request": sr})
        self.assertEqual(r_deauth.status_code, 200)

        # 4. Callback com ?error=access_denied redireciona com aviso=recusada
        r_err = web.get(
            "/integrations/social/instagram-unified?error=access_denied",
            base_url=self.cfg.public_url,
        )
        self.assertEqual(r_err.status_code, 303)
        self.assertIn("aviso=recusada", r_err.headers["Location"])

        # 5. Inicia Unified Login -> redireciona para facebook.com/v25.0/dialog/oauth com config_id + state + cookie binding
        r_start = web.post(
            "/redes/instagram-unified/conectar",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "marca": "cafe-aurora"},
        )
        self.assertEqual(r_start.status_code, 200)
        loc = r_start.headers["Refresh"].split("; url=", 1)[1]
        parsed = urlsplit(loc)
        qs = parse_qs(parsed.query)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "www.facebook.com")
        self.assertEqual(parsed.path, "/v25.0/dialog/oauth")
        self.assertEqual(qs["client_id"], ["1234567890"])
        self.assertEqual(qs["config_id"], ["987654321012345"])
        self.assertEqual(qs["redirect_uri"], ["https://social.exemplo.com.br/integrations/social/instagram-unified"])
        self.assertEqual(qs["response_type"], ["code"])
        state = qs["state"][0]
        self.assertTrue(len(state) >= 32)

        # 6. Callback válido troca code por token, descobre conta via /me/accounts e vincula
        token_suat = "EAAG_SUAT_UNIFIED_LOGIN_TOKEN_555566667777"
        self.transport.add(
            "POST",
            r"/v25\.0/oauth/access_token$",
            (200, {"access_token": token_suat, "token_type": "bearer", "expires_in": 5184000}),
        )
        self.transport.add(
            "GET",
            r"/v25\.0/debug_token$",
            (200, {"data": {"is_valid": True, "type": "SYSTEM_USER", "expires_at": 0, "scopes": ["instagram_basic"], "granular_scopes": []}}),
        )
        self.transport.add(
            "GET",
            r"/v25\.0/me/accounts$",
            (
                200,
                {
                    "data": [
                        {
                            "id": "pg-1",
                            "name": "Aurora Page",
                            "instagram_business_account": {
                                "id": "17841401122334455",
                                "username": "cafe.aurora.oficial",
                                "name": "Café Aurora",
                            },
                        }
                    ]
                },
            ),
        )
        r_cb = web.get(
            f"/integrations/social/instagram-unified?state={state}&code=meta-auth-code-001",
            base_url=self.cfg.public_url,
        )
        self.assertEqual(r_cb.status_code, 303)
        self.assertIn("aviso=ig_unified_conectada", r_cb.headers["Location"])
        self.assertEqual(r_cb.headers.get("Referrer-Policy"), "no-referrer")

        # 7. Replay do mesmo state deve falhar (state de uso único)
        r_replay = web.get(
            f"/integrations/social/instagram-unified?state={state}&code=meta-auth-code-001",
            base_url=self.cfg.public_url,
        )
        self.assertEqual(r_replay.status_code, 303)
        self.assertIn("aviso=invalida", r_replay.headers["Location"])

        # 8. State expirado também falha
        url2, bind2 = iniciar_oauth_unificado(
            self.cfg, self.sessao_helena, marca_slug="cafe-aurora", client=self.client, clock=self.clock
        )
        state2 = parse_qs(urlsplit(url2).query)["state"][0]
        self.clock.advance(601)
        with self.assertRaises(MetaInstagramErro):
            concluir_oauth_unificado(
                self.cfg,
                self.sessao_helena,
                state=state2,
                code="c2",
                binding_nonce=bind2,
                client=self.client,
                clock=self.clock,
            )

    def _conectar_conta_padrao(self, *, token: str = "EAAG_PUB_TEST_TOKEN_1234567890ABCDEF", ig_id: str = "17841400000000001") -> dict[str, Any]:
        self.transport.add(
            "GET",
            r"/v25\.0/debug_token$",
            (200, {"data": {"is_valid": True, "type": "SYSTEM_USER", "expires_at": int(self.clock() + 60 * 86400), "granular_scopes": [{"scope": "instagram_content_publish", "target_ids": [ig_id]}]}}),
        )
        self.transport.add("GET", rf"/v25\.0/{ig_id}$", (200, {"id": ig_id, "username": "cafe.aurora.oficial", "name": "Aurora"}))
        self.transport.add("GET", r"/v25\.0/me/accounts$", (200, {"data": []}))
        return conectar_por_token(
            self.cfg, self.sessao_helena, marca_slug="cafe-aurora", access_token=token, client=self.client, clock=self.clock
        )["conta"]

    def test_publicacao_imagem_carrossel_reels_via_c4_e_roteador_sem_postiz(self) -> None:
        conta = self._conectar_conta_padrao()
        ig_id = "17841400000000001"

        # Postiz desconectado: RoteadorPublicador deve publicar conta nativa normalmente!
        fake_postiz = FakePublicador()
        fake_postiz.conectado = False
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        roteador = RoteadorPublicador(postiz=fake_postiz, meta_ig=meta_pub)

        poll_counts: dict[str, int] = {}
        seq = {"n": 100}

        def _criar_container(call):
            seq["n"] += 1
            return 200, {"id": str(seq["n"])}

        def _status_container(call):
            cid = call["url"].rsplit("/", 1)[-1]
            poll_counts[cid] = poll_counts.get(cid, 0) + 1
            # Primeira consulta IN_PROGRESS, segunda FINISHED
            return 200, {"status_code": "IN_PROGRESS" if poll_counts[cid] == 1 else "FINISHED"}

        published_ids = {"n": 179000000}

        def _publicar(call):
            published_ids["n"] += 1
            return 200, {"id": str(published_ids["n"])}

        def _midia_permalink(call):
            mid = call["url"].rsplit("/", 1)[-1]
            return 200, {"id": mid, "permalink": f"https://www.instagram.com/p/Cmeta{mid}/", "timestamp": "2026-11-27T15:01:00+0000"}

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", _criar_container)
        self.transport.add("GET", r"/v25\.0/10\d$", _status_container)
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", _publicar)
        self.transport.add("GET", r"/v25\.0/17900000\d$", _midia_permalink)

        # 1. Imagem única (PNG -> JPEG + URL assinada + alt_text)
        lote_img = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="img-01", formato="imagem", slides=1)
        ordem_img = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_img["lote_id"], revisao_id=lote_img["revisao_id"], peca_id=lote_img["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        ex_img = executar_ordem(self.cfg, ordem_img["id"], roteador, clock=self.clock)
        self.assertEqual(ex_img["ordem"]["status"], "publicada")
        self.assertEqual(ex_img["ordem"]["rede_post_id"], "179000001")
        self.assertEqual(ex_img["ordem"]["rede_url"], "https://www.instagram.com/p/Cmeta179000001/")
        # Confirma que enviou image_url (/midia-pub/...) e alt_text, e que tokens foram revogados após publicar
        img_post_call = next(c for c in self.transport.calls if c["method"] == "POST" and c["url"].endswith(f"/{ig_id}/media"))
        self.assertTrue(img_post_call["data"]["image_url"].startswith("https://social.exemplo.com.br/midia-pub/"))
        self.assertEqual(img_post_call["data"]["alt_text"], "Descrição acessível da imagem Aurora")
        with connect(self.cfg.db_path) as conn:
            mt = conn.execute("SELECT mime_type, revogado_em FROM midia_tokens WHERE ordem_id = ?", (ordem_img["id"],)).fetchone()
        self.assertEqual(mt["mime_type"], "image/jpeg")
        self.assertIsNotNone(mt["revogado_em"])

        # 2. Carrossel (3 itens: 2 imagens PNG->JPEG + 1 vídeo MP4) com verificação durante envio e revogação pós-sucesso e pós-falha
        app_c4 = create_app(self.cfg, clock=self.clock, meta_client=self.client)
        web_c4 = app_c4.test_client()
        urls_observadas_ok: list[tuple[str, int, str]] = []

        def _criar_container_com_probe_c4(call):
            midia_url = call["data"].get("image_url") or call["data"].get("video_url")
            if midia_url:
                r_pub = web_c4.get(urlsplit(midia_url).path, base_url=self.cfg.public_url)
                urls_observadas_ok.append((midia_url, r_pub.status_code, r_pub.mimetype))
            return _criar_container(call)

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", _criar_container_com_probe_c4)
        lote_car = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="car-01", formato="carrossel", slides=3, com_video=True)
        ordem_car = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_car["lote_id"], revisao_id=lote_car["revisao_id"], peca_id=lote_car["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        ex_car = executar_ordem(self.cfg, ordem_car["id"], roteador, clock=self.clock)
        self.assertEqual(ex_car["ordem"]["status"], "publicada")
        self.assertEqual(ex_car["ordem"]["rede_post_id"], "179000002")
        media_posts = [c for c in self.transport.calls if c["method"] == "POST" and c["url"].endswith(f"/{ig_id}/media")]
        # 1 (img) + 3 filhos + 1 pai CAROUSEL = 5 chamadas /media
        self.assertEqual(len(media_posts), 5)
        self.assertEqual(media_posts[-1]["data"]["media_type"], "CAROUSEL")
        self.assertEqual(media_posts[-1]["data"]["children"], "102,103,104")
        self.assertEqual(media_posts[-2]["data"]["media_type"], "VIDEO")
        self.assertEqual(media_posts[-2]["data"]["is_carousel_item"], "true")
        # Todos os 3 tokens estiveram acessíveis (200) durante a publicação
        self.assertEqual(len(urls_observadas_ok), 3)
        self.assertEqual([st for _, st, _ in urls_observadas_ok], [200, 200, 200])
        self.assertEqual([mt for _, _, mt in urls_observadas_ok], ["image/jpeg", "image/jpeg", "video/mp4"])
        # Após conclusão: TODOS os 3 tokens revogados no SQLite e retornam 404 em GET /midia-pub/<token>
        with connect(self.cfg.db_path) as conn:
            mts_car = conn.execute("SELECT revogado_em FROM midia_tokens WHERE ordem_id = ?", (ordem_car["id"],)).fetchall()
        self.assertEqual(len(mts_car), 3)
        self.assertTrue(all(r["revogado_em"] is not None for r in mts_car))
        for m_url, _, _ in urls_observadas_ok:
            r_rev = web_c4.get(urlsplit(m_url).path, base_url=self.cfg.public_url)
            self.assertEqual(r_rev.status_code, 404)

        # 2b. Carrossel de 3 slides que FALHA no media_publish: todos os 3 tokens também são revogados e retornam 404
        urls_observadas_falha: list[tuple[str, int]] = []

        def _criar_container_falha_probe(call):
            midia_url = call["data"].get("image_url") or call["data"].get("video_url")
            if midia_url:
                r_pub = web_c4.get(urlsplit(midia_url).path, base_url=self.cfg.public_url)
                urls_observadas_falha.append((midia_url, r_pub.status_code))
            return _criar_container(call)

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", _criar_container_falha_probe)
        self.transport.add("GET", r"/v25\.0/1\d\d$", _status_container)
        self.transport.add(
            "POST",
            rf"/v25\.0/{ig_id}/media_publish$",
            (400, {"error": {"code": 2207026, "message": "Carousel media rejected"}}),
        )
        lote_car_fail = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="car-fail", formato="carrossel", slides=3, com_video=True)
        ordem_car_fail = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_car_fail["lote_id"], revisao_id=lote_car_fail["revisao_id"], peca_id=lote_car_fail["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        ex_car_fail = executar_ordem(self.cfg, ordem_car_fail["id"], roteador, clock=self.clock)
        self.assertEqual(ex_car_fail["ordem"]["status"], "falhou")
        self.assertEqual(len(urls_observadas_falha), 3)
        self.assertEqual([st for _, st in urls_observadas_falha], [200, 200, 200])
        with connect(self.cfg.db_path) as conn:
            mts_fail = conn.execute("SELECT revogado_em FROM midia_tokens WHERE ordem_id = ?", (ordem_car_fail["id"],)).fetchall()
        self.assertEqual(len(mts_fail), 3)
        self.assertTrue(all(r["revogado_em"] is not None for r in mts_fail))
        for m_url, _ in urls_observadas_falha:
            r_rev = web_c4.get(urlsplit(m_url).path, base_url=self.cfg.public_url)
            self.assertEqual(r_rev.status_code, 404)

        # Restaura handlers de sucesso para o teste de Reels logo abaixo
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", _criar_container)
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", _publicar)

        # 3. Reels / Vídeo MP4
        lote_reel = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="reel-01", formato="reels", slides=1, com_video=True)
        ordem_reel = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_reel["lote_id"], revisao_id=lote_reel["revisao_id"], peca_id=lote_reel["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        ex_reel = executar_ordem(self.cfg, ordem_reel["id"], roteador, clock=self.clock)
        self.assertEqual(ex_reel["ordem"]["status"], "publicada")
        reel_call = [c for c in self.transport.calls if c["method"] == "POST" and c["url"].endswith(f"/{ig_id}/media")][-1]
        self.assertEqual(reel_call["data"]["media_type"], "REELS")
        self.assertEqual(reel_call["data"]["share_to_feed"], "true")
        self.assertTrue(reel_call["data"]["video_url"].startswith("https://social.exemplo.com.br/midia-pub/"))

        # 4. Nenhuma chamada foi feita ao Postiz para as ordens nativas
        self.assertEqual([c for c in fake_postiz.chamadas if c[0] in ("criar_post", "enviar_midia")], [])

    def test_story_foto_imediata_e_video_agendado_com_recibo_no_painel(self) -> None:
        conta = self._conectar_conta_padrao()
        meta_pub = MetaInstagramPublicador(self.cfg, client=self.client, clock=self.clock)
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)
        web = create_app(self.cfg, clock=self.clock, publicador=roteador).test_client()
        csrf = self._login_web(web, "helena", "SenhaForteMeta!2026")
        urls = []
        media_ids = iter(("1792001", "1792002"))

        def _criar_story(call):
            data = call["data"]
            self.assertEqual(data["media_type"], "STORIES")
            url_field, mime = ("image_url", "image/jpeg") if not urls else ("video_url", "video/mp4")
            self.assertEqual(set(data), {"media_type", url_field})
            path = urlsplit(data[url_field]).path
            midia = web.get(path, base_url=self.cfg.public_url)
            self.assertEqual((midia.status_code, midia.mimetype), (200, mime))
            midia.close()
            urls.append(path)
            return 200, {"id": "210"}

        self.transport.add("POST", r"/media$", _criar_story)
        self.transport.add("GET", r"/v25\.0/210$", (200, {"status_code": "FINISHED"}))
        self.transport.add("POST", r"/media_publish$", lambda _: (200, {"id": next(media_ids)}))

        for formato, video, horario in (("story", False, ""), ("stories", True, "2026-11-27T12:10")):
            lote = _criar_lote_pecas(
                self.cfg, self.root, self.sessao_helena, codigo=formato, formato=formato, com_video=video
            )
            postagem = web.post(
                "/ordens",
                base_url=self.cfg.public_url,
                headers={"Origin": self.cfg.public_url},
                data={
                    "csrf_token": csrf,
                    "peca_ref": f"{lote['lote_id']}:{lote['revisao_id']}:{lote['peca_id']}",
                    "conta_id": conta["id"],
                    "agendado_para": horario,
                },
            )
            self.assertEqual(postagem.status_code, 303)

        resumo = processar_ordens(self.cfg, roteador, clock=self.clock)
        self.assertEqual(resumo["publicadas_confirmadas"], 1)
        self.assertEqual(len(urls), 1, "O vídeo não deve ir para a Meta antes da hora.")
        self.clock.advance(600)
        resumo = processar_ordens(self.cfg, roteador, clock=self.clock)
        self.assertEqual(resumo["publicadas_confirmadas"], 1)
        self.assertEqual(len(urls), 2)

        with connect(self.cfg.db_path) as conn:
            ordens = conn.execute("SELECT * FROM ordens_envio ORDER BY id").fetchall()
        self.assertEqual([o["status"] for o in ordens], ["publicada", "publicada"])
        self.assertEqual([o["rede_post_id"] for o in ordens], ["1792001", "1792002"])
        self.assertTrue(all(o["rede_url"] is None and o["publicada_em"] for o in ordens))
        for path in urls:
            self.assertEqual(web.get(path, base_url=self.cfg.public_url).status_code, 404)

        painel = web.get("/publicacao", base_url=self.cfg.public_url).get_data(as_text=True)
        self.assertIn("Story confirmado pela Meta", painel)
        self.assertIn("<code>1792002</code>", painel)
        self.assertNotIn("Abrir publicação", painel)
        self.clock.advance(72 * 3600)
        self.assertEqual(coletar_metricas_posts(self.cfg, roteador, clock=self.clock)["ordens_verificadas"], 0)

    def test_story_rejeita_multiplos_arquivos_e_nao_cai_no_feed_legado(self) -> None:
        conta = self._conectar_conta_padrao()
        legado = vincular_conta_marca(
            self.cfg, self.sessao_helena, marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone", postiz_id="postiz-legado", nome="Legado"
        )
        with self.assertRaisesRegex(OrdemValidacaoErro, "leva uma imagem ou um vídeo"):
            lote = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="duas-fotos", formato="story", slides=2)
            criar_ordem_envio(
                self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"], conta_id=conta["id"], clock=self.clock
            )
        with self.assertRaisesRegex(OrdemValidacaoErro, "conector nativo"):
            lote = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="story-legado", formato="story")
            criar_ordem_envio(
                self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"], conta_id=legado["id"], clock=self.clock
            )
        meta_pub = MetaInstagramPublicador(self.cfg, client=self.client, clock=self.clock)
        with self.assertRaisesRegex(MidiaRecusadaErro, "JPEG ou vídeo MP4"):
            meta_pub.criar_post(
                conta_id=conta["postiz_id"], provedor="instagram-unified", texto="",
                midias=[{"mime_type": "image/gif"}], settings={"formato": "story"}
            )
        self.assertFalse(any(c["method"] == "POST" for c in self.transport.calls))

    def test_story_sem_resposta_nao_reenvia_nem_busca_no_feed(self) -> None:
        conta = self._conectar_conta_padrao()
        meta_pub = MetaInstagramPublicador(self.cfg, client=self.client, clock=self.clock)
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)
        self.transport.add("POST", r"/media$", (200, {"id": "211"}))
        self.transport.add("GET", r"/v25\.0/211$", (200, {"status_code": "FINISHED"}))
        self.transport.add("POST", r"/media_publish$", requests.Timeout("timeout simulado"))
        lote = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="inc-story", formato="story")
        ordem = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        self.assertEqual(executar_ordem(self.cfg, ordem["id"], roteador, clock=self.clock)["acao"], "incerta")
        chamadas = len(self.transport.calls)
        self.assertEqual(executar_ordem(self.cfg, ordem["id"], roteador, clock=self.clock)["acao"], "ignorada")
        self.assertEqual(reconciliar_ordem(self.cfg, ordem["id"], roteador, clock=self.clock)["ordem"]["status"], "incerta")
        # A pergunta é ao contêiner deste Story. Procurar no perfil acharia outra publicação.
        self.assertEqual([c["url"].rsplit("/", 1)[1] for c in self.transport.calls[chamadas:]], ["211"])

    def test_timeout_incerta_reconciliacao_sem_duplicacao_e_fail_closed_ambiguidade(self) -> None:
        conta = self._conectar_conta_padrao()
        ig_id = "17841400000000001"
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", (200, {"id": "201"}))
        self.transport.add("GET", r"/v25\.0/201$", (200, {"status_code": "FINISHED"}))

        # Ordem A já publicada com legenda "Legenda igual" e rede_post_id 1791001
        lote_a = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="inc-a", legenda="Legenda igual")
        ordem_a = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_a["lote_id"], revisao_id=lote_a["revisao_id"], peca_id=lote_a["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", (200, {"id": "1791001"}))
        self.transport.add("GET", r"/v25\.0/1791001$", (200, {"id": "1791001", "permalink": "https://www.instagram.com/p/CrecA/", "timestamp": "2026-11-27T15:00:00+0000"}))
        self.assertEqual(executar_ordem(self.cfg, ordem_a["id"], roteador, clock=self.clock)["ordem"]["status"], "publicada")

        # Ordem B sofre timeout no media_publish -> status incerta!
        lote_b = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="inc-b", legenda="Legenda igual")
        ordem_b = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote_b["lote_id"], revisao_id=lote_b["revisao_id"], peca_id=lote_b["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", requests.Timeout("timeout simulado"))
        ex_b = executar_ordem(self.cfg, ordem_b["id"], roteador, clock=self.clock)
        self.assertEqual(ex_b["ordem"]["status"], "incerta")
        # Sem contêiner anotado, como nas ordens de antes dele: resta procurar pela legenda.
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE ordens_envio SET conteiner_id = NULL WHERE id = ?", (ordem_b["id"],))

        # Re-executar ordem incerta NUNCA reenvia no escuro
        pub_calls_before = sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish"))
        self.assertEqual(executar_ordem(self.cfg, ordem_b["id"], roteador, clock=self.clock)["acao"], "ignorada")
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish")), pub_calls_before)

        # Se /media retornar apenas o post já reivindicado pela ordem A -> NÃO sequestra!
        self.transport.add(
            "GET",
            rf"/v25\.0/{ig_id}/media$",
            (200, {"data": [{"id": "1791001", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecA/", "timestamp": "2026-11-27T15:00:00+0000"}]}),
        )
        rec0 = reconciliar_ordem(self.cfg, ordem_b["id"], roteador, clock=self.clock)
        self.assertFalse(rec0["alterada"])
        self.assertEqual(rec0["ordem"]["status"], "incerta")

        # Se /media retornar 2 posts NÃO reivindicados com a mesma legenda -> fail-closed em ambiguidade!
        self.transport.add(
            "GET",
            rf"/v25\.0/{ig_id}/media$",
            (
                200,
                {
                    "data": [
                        {"id": "1791001", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecA/", "timestamp": "2026-11-27T15:00:00+0000"},
                        {"id": "1791002", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecB1/", "timestamp": "2026-11-27T15:02:00+0000"},
                        {"id": "1791003", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecB2/", "timestamp": "2026-11-27T15:03:00+0000"},
                    ]
                },
            ),
        )
        rec_amb = reconciliar_ordem(self.cfg, ordem_b["id"], roteador, clock=self.clock)
        self.assertFalse(rec_amb["alterada"])
        self.assertEqual(rec_amb["ordem"]["status"], "incerta")

        # Quando há exatamente 1 mídia nova não reivindicada -> reconcilia e promove para publicada!
        self.transport.add(
            "GET",
            rf"/v25\.0/{ig_id}/media$",
            (
                200,
                {
                    "data": [
                        {"id": "1791001", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecA/", "timestamp": "2026-11-27T15:00:00+0000"},
                        {"id": "1791002", "caption": "Legenda igual", "permalink": "https://www.instagram.com/p/CrecB1/", "timestamp": "2026-11-27T15:02:00+0000"},
                    ]
                },
            ),
        )
        rec_ok = reconciliar_ordem(self.cfg, ordem_b["id"], roteador, clock=self.clock)
        self.assertTrue(rec_ok["alterada"])
        self.assertEqual(rec_ok["ordem"]["status"], "publicada")
        self.assertEqual(rec_ok["ordem"]["rede_post_id"], "1791002")
        self.assertEqual(rec_ok["ordem"]["rede_url"], "https://www.instagram.com/p/CrecB1/")

    def test_agendamento_futuro_disparo_worker_atraso_gt_2h_e_cancelamento(self) -> None:
        conta = self._conectar_conta_padrao()
        ig_id = "17841400000000001"
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", (200, {"id": "301"}))
        self.transport.add("GET", r"/v25\.0/301$", (200, {"status_code": "FINISHED"}))
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", (200, {"id": "1793001"}))
        self.transport.add("GET", r"/v25\.0/1793001$", (200, {"id": "1793001", "permalink": "https://www.instagram.com/p/Csched1/", "timestamp": "2026-11-27T17:00:00+0000"}))

        # 3 ordens agendadas para 2h no futuro (17:00Z)
        ordens = []
        for idx in range(3):
            lote = _criar_lote_pecas(
                self.cfg, self.root, self.sessao_helena, codigo=f"sched-{idx}", agendado_para="2026-11-27T17:00:00Z"
            )
            ordens.append(
                criar_ordem_envio(
                    self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"], peca_id=lote["peca_id"], conta_id=conta["id"], clock=self.clock
                )["ordem"]
            )

        # Às 15:00Z o trabalhador não faz nada: a ordem espera aqui, sem falar com a Meta.
        p1 = processar_ordens(self.cfg, roteador, clock=self.clock, coletar_metricas=False)
        self.assertEqual(p1["executadas"], {})
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish")), 0)
        with connect(self.cfg.db_path) as conn:
            espera = tuple(conn.execute("SELECT status, postiz_post_id FROM ordens_envio WHERE id = ?", (ordens[0]["id"],)).fetchone())
        self.assertEqual(espera, ("intencao", None))

        # Cancela ordem 2 antes do horário -> cancelada localmente sem erro!
        canc = cancelar_ordem(self.cfg, self.sessao_helena, ordem_id=ordens[2]["id"], publicador=roteador, clock=self.clock)
        self.assertEqual(canc["status"], "cancelada")

        # Em 16:00Z (ainda no futuro): worker NÃO publica nada
        self.clock.advance(3600)
        p_mid = processar_ordens(self.cfg, roteador, clock=self.clock, coletar_metricas=False)
        self.assertEqual(p_mid["publicadas_confirmadas"], 0)
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish")), 0)

        # Adia ordem 1 para 20:00Z (para testar atraso >2h separadamente)
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE ordens_envio SET agendado_para = '2026-11-27T20:00:00Z' WHERE id = ?", (ordens[1]["id"],))

        # Em 17:01Z: ordem 0 dispara publicação real na Meta e vira publicada!
        self.clock.advance(3660)
        p_fire = processar_ordens(self.cfg, roteador, clock=self.clock, coletar_metricas=False)
        self.assertEqual(p_fire["publicadas_confirmadas"], 1)
        with connect(self.cfg.db_path) as conn:
            st0 = conn.execute("SELECT status, rede_post_id, rede_url FROM ordens_envio WHERE id = ?", (ordens[0]["id"],)).fetchone()
        self.assertEqual(st0["status"], "publicada")
        self.assertEqual(st0["rede_post_id"], "1793001")

        # PC desligado: avança para 22:30Z (>2h após 20:00Z) -> ordem 1 vai para atrasado_decisao SEM publicar!
        self.clock.advance(5.5 * 3600)
        pub_before_late = sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish"))
        p_late = processar_ordens(self.cfg, roteador, clock=self.clock, coletar_metricas=False)
        self.assertEqual(p_late["executadas"].get("atrasado_decisao"), 1)
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/media_publish")), pub_before_late)
        # Aprovador pode decidir cancelar ou publicar_agora
        dec = decidir_ordem_atrasada(
            self.cfg, self.sessao_helena, ordem_id=ordens[1]["id"], decisao="cancelar", clock=self.clock
        )
        self.assertEqual(dec["status"], "cancelada")

    def test_metricas_24h_72h_com_fallback_individual_sem_somar(self) -> None:
        conta = self._conectar_conta_padrao()
        ig_id = "17841400000000001"
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)

        self.transport.add("POST", rf"/v25\.0/{ig_id}/media$", (200, {"id": "401"}))
        self.transport.add("GET", r"/v25\.0/401$", (200, {"status_code": "FINISHED"}))
        self.transport.add("POST", rf"/v25\.0/{ig_id}/media_publish$", (200, {"id": "1794001"}))
        self.transport.add("GET", r"/v25\.0/1794001$", (200, {"id": "1794001", "permalink": "https://www.instagram.com/p/Cmet1/", "timestamp": "2026-11-27T15:00:00+0000"}))

        lote = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo="met-01")
        ordem = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"], peca_id=lote["peca_id"], conta_id=conta["id"], clock=self.clock
        )["ordem"]
        self.assertEqual(executar_ordem(self.cfg, ordem["id"], roteador, clock=self.clock)["ordem"]["status"], "publicada")

        # Em T+25h: simula HTTP 400 no batch (ex.: `shares` não suportado), fallback individual coleta views/reach/likes/comments/saved!
        vals_24 = {"views": 810, "reach": 540, "likes": 45, "comments": 7, "saved": 19}

        def _insights_24(call):
            metric = call["params"].get("metric", "")
            if "," in metric or metric == "shares":
                return 400, {"error": {"code": 100, "message": "Metric shares unsupported"}}
            return 200, {"data": [{"name": metric, "values": [{"value": vals_24[metric]}]}]}

        self.transport.add("GET", r"/v25\.0/1794001/insights$", _insights_24)
        self.clock.advance(25 * 3600)
        r24 = coletar_metricas_posts(self.cfg, roteador, clock=self.clock)
        self.assertEqual(r24["janelas_coletadas"], 1)
        self.assertEqual(r24["metricas_gravadas"], 5)

        # Em T+73h: batch 200 retorna todas as 6 métricas nativas preservadas separadamente
        self.transport.add(
            "GET",
            r"/v25\.0/1794001/insights$",
            (
                200,
                {
                    "data": [
                        {"name": "views", "values": [{"value": 1950}]},
                        {"name": "reach", "values": [{"value": 1220}]},
                        {"name": "likes", "values": [{"value": 102}]},
                        {"name": "comments", "values": [{"value": 14}]},
                        {"name": "shares", "values": [{"value": 11}]},
                        {"name": "saved", "values": [{"value": 41}]},
                    ]
                },
            ),
        )
        self.clock.advance(48 * 3600)
        r72 = coletar_metricas_posts(self.cfg, roteador, clock=self.clock)
        self.assertEqual(r72["janelas_coletadas"], 1)
        self.assertEqual(r72["metricas_gravadas"], 6)

        mapa = listar_metricas_por_ordens(self.cfg.db_path, [ordem["id"]])[ordem["id"]]
        self.assertEqual({m["nome_metrica_nativa"]: m["valor"] for m in mapa["24h"]}, vals_24)
        self.assertEqual(
            {m["nome_metrica_nativa"]: m["valor"] for m in mapa["72h"]},
            {"views": 1950, "reach": 1220, "likes": 102, "comments": 14, "shares": 11, "saved": 41},
        )
        self.assertTrue(all(m["origem"] == "meta_instagram" for m in mapa["24h"]))

    # --- Limite de chamadas da Meta (posts recusados em 08 e 09/12/2026) ---

    LIMITE_META = (400, {"error": {"code": 80002, "message": " There have been too many calls to this Instagram account."}})

    def _roteador(self) -> RoteadorPublicador:
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        return RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)

    def _liberar_publicacao(self) -> None:
        ids = iter(range(1795001, 1795100))
        self.transport.add("POST", r"/media$", (200, {"id": "501"}))
        self.transport.add("GET", r"/v25\.0/501$", (200, {"status_code": "FINISHED"}))
        self.transport.add("POST", r"/media_publish$", lambda _: (200, {"id": str(next(ids))}))
        self.transport.add(
            "GET",
            r"/v25\.0/1795\d{3}$",
            lambda c: (200, {"id": c["url"].rsplit("/", 1)[1], "permalink": f"https://www.instagram.com/p/C{c['url'].rsplit('/', 1)[1]}/"}),
        )

    def _criar_ordem(self, codigo: str, *, agendado_para: str | None = None, rede_agenda: str | None = None) -> int:
        lote = _criar_lote_pecas(self.cfg, self.root, self.sessao_helena, codigo=codigo, agendado_para=agendado_para)
        return int(
            criar_ordem_envio(
                self.cfg,
                self.sessao_helena,
                lote_id=lote["lote_id"],
                revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"],
                conta_id=self.conta["id"],
                rede_agenda=rede_agenda,
                clock=self.clock,
            )["ordem"]["id"]
        )

    def _ordem(self, ordem_id: int) -> dict[str, Any]:
        with connect(self.cfg.db_path) as conn:
            return dict(conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone())

    def _chamadas(self, final: str) -> int:
        return sum(1 for c in self.transport.calls if c["url"].endswith(final))

    def test_um_dia_de_worker_sem_metricas_nao_gasta_a_cota_da_conta(self) -> None:
        self.conta = self._conectar_conta_padrao()
        roteador = self._roteador()
        self._liberar_publicacao()
        for codigo in ("cota-1", "cota-2"):
            self._criar_ordem(codigo)
        self.assertEqual(processar_ordens(self.cfg, roteador, clock=self.clock)["publicadas_confirmadas"], 2)

        self.transport.add("GET", r"/insights$", self.LIMITE_META)
        self.clock.advance(73 * 3600)
        for _ in range(24 * 12):
            processar_ordens(self.cfg, roteador, clock=self.clock)
            self.clock.advance(300)
        # Por post: consultas em 0h, 1h, 3h, 7h e 15h, uma chamada cada.
        self.assertEqual(self._chamadas("/insights"), 10)

    def test_metricas_sem_permissao_avisam_o_motivo_e_voltam_sozinhas(self) -> None:
        self.conta = self._conectar_conta_padrao()
        roteador = self._roteador()
        self._liberar_publicacao()
        ordem_id = self._criar_ordem("perm-1")
        processar_ordens(self.cfg, roteador, clock=self.clock)

        self.transport.add("GET", r"/insights$", (400, {"error": {"code": 10, "message": " Application does not have permission"}}))
        self.clock.advance(73 * 3600)
        recusa = coletar_metricas_posts(self.cfg, roteador, clock=self.clock)
        self.assertIn("instagram_manage_insights", recusa["erros"][0]["erro"])
        self.assertEqual(self._chamadas("/insights"), 1)

        # Com a permissão concedida, a próxima consulta preenche as duas janelas com uma chamada só.
        self.transport.add("GET", r"/insights$", (200, {"data": [{"name": "views", "values": [{"value": 120}]}]}))
        self.assertEqual(coletar_metricas_posts(self.cfg, roteador, clock=self.clock)["ordens_em_espera"], 1)
        self.clock.advance(3600)
        self.assertEqual(coletar_metricas_posts(self.cfg, roteador, clock=self.clock)["janelas_coletadas"], 2)
        self.assertEqual(self._chamadas("/insights"), 2)
        mapa = listar_metricas_por_ordens(self.cfg.db_path, [ordem_id])[ordem_id]
        self.assertEqual([m["valor"] for m in mapa["24h"] + mapa["72h"]], [120, 120])
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM metricas_tentativas").fetchone()[0], 0)

    def test_limite_da_meta_devolve_o_post_para_a_fila_e_publica_quando_libera(self) -> None:
        self.conta = self._conectar_conta_padrao()
        roteador = self._roteador()
        horario = "2026-11-27T17:00:00Z"
        # Pela Agenda ou pela tela Publicação, o post espera na mesma fila daqui.
        ordens = [
            self._criar_ordem("fila-painel", agendado_para=horario, rede_agenda="instagram"),
            self._criar_ordem("fila-nativa", agendado_para=horario),
        ]
        processar_ordens(self.cfg, roteador, clock=self.clock)
        antes = [self._ordem(o)["status"] for o in ordens]
        self.assertEqual(antes, ["intencao", "intencao"])

        self.transport.add("POST", r"/media$", self.LIMITE_META)
        self.clock.advance(2 * 3600)
        for _ in range(10):
            processar_ordens(self.cfg, roteador, clock=self.clock)
            self.clock.advance(60)
        self.assertEqual([self._ordem(o)["status"] for o in ordens], antes)
        self.assertEqual(self._chamadas("/media"), 2, "Uma tentativa por post a cada 10 minutos.")

        self._liberar_publicacao()
        self.assertEqual(processar_ordens(self.cfg, roteador, clock=self.clock)["publicadas_confirmadas"], 2)
        self.assertEqual([self._ordem(o)["status"] for o in ordens], ["publicada", "publicada"])

    def test_limite_que_nao_passa_em_2h_espera_decisao_em_vez_de_publicar_tarde(self) -> None:
        self.conta = self._conectar_conta_padrao()
        roteador = self._roteador()
        self.transport.add("POST", r"/media$", self.LIMITE_META)
        ordens = [
            self._criar_ordem("tarde-agendada", agendado_para="2026-11-27T15:05:00Z"),
            self._criar_ordem("tarde-imediata"),
        ]
        for _ in range(130):
            processar_ordens(self.cfg, roteador, clock=self.clock)
            self.clock.advance(60)
        self.assertEqual([self._ordem(o)["status"] for o in ordens], ["atrasado_decisao"] * 2)
        web = create_app(self.cfg, clock=self.clock, publicador=roteador).test_client()
        self._login_web(web, "helena", "SenhaForteMeta!2026")
        self.assertIn("A rede pediu pausa por excesso de chamadas", web.get("/agenda", base_url=self.cfg.public_url).get_data(as_text=True))
        self._liberar_publicacao()
        self.clock.advance(24 * 3600)
        processar_ordens(self.cfg, roteador, clock=self.clock)
        self.assertEqual(self._chamadas("/media_publish"), 0)

    def test_post_recusado_aparece_no_painel_e_pode_ser_reagendado(self) -> None:
        self.conta = self._conectar_conta_padrao()
        roteador = self._roteador()
        web = create_app(self.cfg, clock=self.clock, publicador=roteador).test_client()
        self.transport.add("POST", r"/media$", (400, {"error": {"code": 36003, "message": "The aspect ratio is not supported."}}))
        ordem_id = self._criar_ordem("recusado")
        processar_ordens(self.cfg, roteador, clock=self.clock)
        self.assertEqual(self._ordem(ordem_id)["status"], "falhou")

        csrf = self._login_web(web, "helena", "SenhaForteMeta!2026")
        agenda = web.get("/agenda", base_url=self.cfg.public_url).get_data(as_text=True)
        self.assertIn("Posts que esperam você", agenda)
        self.assertIn("The aspect ratio is not supported.", agenda)
        self.assertIn("A rede recusou o envio.", web.get("/publicacao", base_url=self.cfg.public_url).get_data(as_text=True))

        resposta = web.post(
            f"/ordens/{ordem_id}/atrasada",
            base_url=self.cfg.public_url,
            headers={"Origin": self.cfg.public_url},
            data={"csrf_token": csrf, "proximo": "/publicacao", "decisao": "reagendar", "novo_agendamento": "2026-11-27T13:00"},
        )
        self.assertEqual(resposta.status_code, 303)
        self.assertEqual(self._ordem(ordem_id)["agendado_para"], "2026-11-27T16:00:00Z")

        self._liberar_publicacao()
        self.clock.advance(3660)
        processar_ordens(self.cfg, roteador, clock=self.clock)
        processar_ordens(self.cfg, roteador, clock=self.clock)
        self.assertEqual(self._ordem(ordem_id)["status"], "publicada")

    def test_regressao_1_excecoes_http_nao_vazam_token_em_cause_nem_traceback(self) -> None:
        token_sec = "EAA" + "G_SIGILOSO_CAUSE_TEST_" + "0" * 16
        msg_vazada = f"HTTPSConnectionPool(host='graph.facebook.com'): /v25.0/debug_token?input_token={token_sec}"

        # 1. ConnectionError em leitura (mutating=False)
        self.transport.add("GET", r"/v25\.0/debug_token$", requests.ConnectionError(msg_vazada))
        try:
            self.client.inspecionar_token_facebook(token_sec)
            self.fail("Esperava PublicadorIndisponivelErro")
        except PublicadorIndisponivelErro as exc:
            tb = traceback.format_exc()
            self.assertIsNone(exc.__cause__)
            self.assertTrue(exc.__suppress_context__)
            self.assertNotIn(token_sec, tb)
            self.assertNotIn("input_token=", tb)

        # 2. Timeout em leitura (mutating=False)
        self.transport.add("GET", r"/v25\.0/debug_token$", requests.Timeout(msg_vazada))
        try:
            self.client.inspecionar_token_facebook(token_sec)
            self.fail("Esperava PublicadorIndisponivelErro")
        except PublicadorIndisponivelErro as exc:
            tb = traceback.format_exc()
            self.assertIsNone(exc.__cause__)
            self.assertNotIn(token_sec, tb)
            self.assertNotIn("input_token=", tb)

        # 3. Timeout e ConnectionError em mutação (mutating=True -> media_publish)
        for err_obj in (requests.Timeout(msg_vazada), requests.ConnectionError(msg_vazada)):
            self.transport.add("POST", r"/v25\.0/17841400000000001/media_publish$", err_obj)
            try:
                self.client.publicar_container("graph.facebook.com", "17841400000000001", "555001", token_sec)
                self.fail("Esperava PublicadorTimeoutErro")
            except PublicadorTimeoutErro as exc:
                tb = traceback.format_exc()
                self.assertIsNone(exc.__cause__)
                self.assertTrue(exc.__suppress_context__)
                self.assertNotIn(token_sec, tb)
                self.assertNotIn("input_token=", tb)

    def test_regressao_2_oauth_callback_samesite_strict_cross_site_e_rotacao_sessao(self) -> None:
        # Usa cookie_secure=True (produção real sobre HTTPS) e janela curta de renovação para testar rotação de sessao_id
        cfg_prod = AppConfig(
            config_dir=self.cfg.config_dir,
            state_dir=self.cfg.state_dir,
            db_path=self.cfg.db_path,
            media_dir=self.cfg.media_dir,
            apps_dir=self.cfg.apps_dir,
            public_url="https://social.exemplo.com.br",
            host="social.exemplo.com.br",
            port=3147,
            postiz_url=self.cfg.postiz_url,
            postiz_key_path=self.cfg.postiz_key_path,
            session_ttl_seconds=28800,
            session_renew_after_seconds=60,
            lockout_max_failures=5,
            lockout_window_seconds=900,
        )
        config_social.salvar_aplicativo_nativo(
            "instagram-unified", "1234567890", "meta-secret-strict-test-01", "987654321012345", base_dir=cfg_prod.apps_dir
        )

        token_ok = "EAA" + "G_SINTETICO_STRICT_OAUTH_" + "0" * 16
        self.transport.add(
            "POST",
            r"/v25\.0/oauth/access_token$",
            (200, {"access_token": token_ok, "token_type": "bearer", "expires_in": 5184000}),
        )
        self.transport.add(
            "GET",
            r"/v25\.0/debug_token$",
            (
                200,
                {
                    "data": {
                        "is_valid": True,
                        "type": "SYSTEM_USER",
                        "expires_at": int(self.clock() + 60 * 86400),
                        "scopes": ["instagram_basic", "instagram_content_publish"],
                        "granular_scopes": [{"scope": "instagram_basic", "target_ids": ["17841400000000001"]}],
                    }
                },
            ),
        )
        self.transport.add(
            "GET",
            r"/v25\.0/17841400000000001$",
            (200, {"id": "17841400000000001", "username": "cafe.aurora.oficial", "name": "Aurora"}),
        )
        self.transport.add("GET", r"/v25\.0/me/accounts$", (200, {"data": []}))

        app = create_app(cfg_prod, clock=self.clock, meta_client=self.client)
        web_helena = app.test_client()

        # Login do aprovador Helena: __Host-social_arcadya DEVE permanecer SameSite=Strict; HttpOnly; Secure
        r_login = web_helena.post(
            "/entrar",
            base_url=cfg_prod.public_url,
            headers={"Origin": cfg_prod.public_url},
            data={"usuario": "helena", "senha": "SenhaForteMeta!2026"},
        )
        self.assertEqual(r_login.status_code, 303)
        set_cookies_login = r_login.headers.getlist("Set-Cookie")
        sess_cookie_hdr = next(c for c in set_cookies_login if c.startswith("__Host-social_arcadya="))
        self.assertIn("SameSite=Strict", sess_cookie_hdr)
        self.assertIn("HttpOnly", sess_cookie_hdr)
        self.assertIn("Secure", sess_cookie_hdr)

        csrf_helena = _extract_csrf(web_helena.get("/redes", base_url=cfg_prod.public_url).get_data(as_text=True))

        # Inicia Unified Login -> emite cookie auxiliar efêmero SameSite=Lax; HttpOnly; Secure; Max-Age=600; Path=/integrations/social/instagram-unified
        r_start = web_helena.post(
            "/redes/instagram-unified/conectar",
            base_url=cfg_prod.public_url,
            headers={"Origin": cfg_prod.public_url},
            data={"csrf_token": csrf_helena, "marca": "cafe-aurora"},
        )
        self.assertEqual(r_start.status_code, 200)
        state = parse_qs(urlsplit(r_start.headers["Refresh"].split("; url=", 1)[1]).query)["state"][0]
        bind_hdr = next(c for c in r_start.headers.getlist("Set-Cookie") if c.startswith(f"{OAUTH_BIND_COOKIE_NAME}="))
        self.assertIn("SameSite=Lax", bind_hdr)
        self.assertIn("HttpOnly", bind_hdr)
        self.assertIn("Secure", bind_hdr)
        self.assertIn("Max-Age=600", bind_hdr)
        self.assertIn("Path=/integrations/social/instagram-unified", bind_hdr)
        bind_nonce = bind_hdr.split("=", 1)[1].split(";", 1)[0]

        # Nonce em claro NUNCA é persistido no SQLite (apenas sha256)
        with connect(cfg_prod.db_path) as conn:
            st_row = conn.execute("SELECT usuario_id, binding_hash FROM oauth_states").fetchone()
        self.assertIsNotNone(st_row)
        self.assertNotEqual(st_row["binding_hash"], bind_nonce)
        self.assertEqual(st_row["binding_hash"], hashlib.sha256(bind_nonce.encode("ascii")).hexdigest())

        # Simula chegada cross-site REAL vinda de facebook.com: navegador envia APENAS o cookie SameSite=Lax, SEM __Host-social_arcadya
        web_cross = app.test_client()
        web_cross.set_cookie(
            OAUTH_BIND_COOKIE_NAME,
            bind_nonce,
            domain="social.exemplo.com.br",
            path="/integrations/social/instagram-unified",
        )
        r_cross = web_cross.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_cross.status_code, 200)
        self.assertEqual(r_cross.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("script-src 'none'", r_cross.headers.get("Content-Security-Policy", ""))
        html_cross = r_cross.get_data(as_text=True)
        self.assertIn("Concluir conexão do Instagram", html_cross)
        self.assertNotIn("<script", html_cross.lower())
        # Ainda NÃO consumiu oauth_states nem chamou Meta!
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/oauth/access_token")), 0)
        with connect(cfg_prod.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0], 1)

        # (b1) Atacante anônimo sem cookie de binding: redireciona limpo para /entrar SEM vazar code/state em ?proximo=
        web_anon = app.test_client()
        r_anon = web_anon.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_anon.status_code, 303)
        self.assertEqual(r_anon.headers["Location"], "/entrar")
        self.assertNotIn("code-cross-001", r_anon.headers["Location"])

        # (b2) Outro navegador logado como o MESMO aprovador Helena, mas SEM o cookie de binding: falha sem consumir/vincular
        web_helena_sem_bind = app.test_client()
        self._login_web(web_helena_sem_bind, "helena", "SenhaForteMeta!2026")
        r_nobind = web_helena_sem_bind.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_nobind.status_code, 303)
        self.assertIn("aviso=invalida", r_nobind.headers["Location"])

        # (b3) Outro aprovador (aprov_beta) MESMO com o cookie de binding: falha sem consumir/vincular
        web_beta = app.test_client()
        self._login_web(web_beta, "aprov_beta", "SenhaBetaMeta!2026")
        web_beta.set_cookie(
            OAUTH_BIND_COOKIE_NAME,
            bind_nonce,
            domain="social.exemplo.com.br",
            path="/integrations/social/instagram-unified",
        )
        r_beta = web_beta.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_beta.status_code, 303)
        self.assertIn("aviso=invalida", r_beta.headers["Location"])

        # (b4) Editor mesmo com cookie de binding: 403 sem consumir
        web_ed = app.test_client()
        self._login_web(web_ed, "editor_aurora", "SenhaEditorMeta!2026")
        web_ed.set_cookie(
            OAUTH_BIND_COOKIE_NAME,
            bind_nonce,
            domain="social.exemplo.com.br",
            path="/integrations/social/instagram-unified",
        )
        r_ed = web_ed.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_ed.status_code, 403)

        # Estado continua íntegro e nenhuma conta foi vinculada nem chamada à Meta foi feita
        with connect(cfg_prod.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM contas_sociais").fetchone()[0], 0)
        self.assertEqual(sum(1 for c in self.transport.calls if c["url"].endswith("/oauth/access_token")), 0)

        # (a1) Avança relógio para forçar ROTAÇÃO de sessao_id via validar_sessao (mantendo SameSite=Strict) e conclui no passo same-site!
        self.clock.advance(90)
        r_rot = web_helena.get("/redes", base_url=cfg_prod.public_url)
        self.assertEqual(r_rot.status_code, 200)
        rot_cookies = r_rot.headers.getlist("Set-Cookie")
        rot_sess_hdr = next(c for c in rot_cookies if c.startswith("__Host-social_arcadya="))
        self.assertIn("SameSite=Strict", rot_sess_hdr)

        r_ok = web_helena.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001&confirmar=1",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_ok.status_code, 303)
        self.assertIn("aviso=ig_unified_conectada", r_ok.headers["Location"])
        # Limpou cookie auxiliar na conclusão
        self.assertTrue(
            any(
                c.startswith(f"{OAUTH_BIND_COOKIE_NAME}=") and ("Max-Age=0" in c or "Expires=Thu, 01 Jan 1970" in c)
                for c in r_ok.headers.getlist("Set-Cookie")
            )
        )
        with connect(cfg_prod.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oauth_states").fetchone()[0], 0)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM contas_sociais WHERE postiz_id = 'meta-ig:17841400000000001'").fetchone()[0],
                1,
            )

        # (c) Replay do mesmo state falha
        web_helena.set_cookie(
            OAUTH_BIND_COOKIE_NAME,
            bind_nonce,
            domain="social.exemplo.com.br",
            path="/integrations/social/instagram-unified",
        )
        r_rep = web_helena.get(
            f"/integrations/social/instagram-unified?state={state}&code=code-cross-001&confirmar=1",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_rep.status_code, 303)
        self.assertIn("aviso=invalida", r_rep.headers["Location"])

        # (a2) Segundo fluxo: re-login completo via POST /entrar (autenticar_usuario gera nova sessao_id) também conclui com sucesso
        csrf2 = _extract_csrf(web_helena.get("/redes", base_url=cfg_prod.public_url).get_data(as_text=True))
        r_start2 = web_helena.post(
            "/redes/instagram-unified/conectar",
            base_url=cfg_prod.public_url,
            headers={"Origin": cfg_prod.public_url},
            data={"csrf_token": csrf2, "marca": "cafe-aurora"},
        )
        state2 = parse_qs(urlsplit(r_start2.headers["Refresh"].split("; url=", 1)[1]).query)["state"][0]
        r_relogin = web_helena.post(
            "/entrar",
            base_url=cfg_prod.public_url,
            headers={"Origin": cfg_prod.public_url},
            data={"usuario": "helena", "senha": "SenhaForteMeta!2026"},
        )
        self.assertEqual(r_relogin.status_code, 303)
        self.assertIn("SameSite=Strict", next(c for c in r_relogin.headers.getlist("Set-Cookie") if c.startswith("__Host-social_arcadya=")))
        r_ok2 = web_helena.get(
            f"/integrations/social/instagram-unified?state={state2}&code=code-relogin-002&confirmar=1",
            base_url=cfg_prod.public_url,
        )
        self.assertEqual(r_ok2.status_code, 303)
        self.assertIn("aviso=ig_unified_conectada", r_ok2.headers["Location"])

    def test_regressao_3_cancelar_ordem_protege_corrida_aba_e_exige_publicador(self) -> None:
        conta = self._conectar_conta_padrao()
        meta_pub = MetaInstagramPublicador(
            self.cfg, client=self.client, clock=self.clock, sleep_fn=lambda _: None
        )
        roteador = RoteadorPublicador(postiz=FakePublicador(), meta_ig=meta_pub)

        lote = _criar_lote_pecas(
            self.cfg, self.root, self.sessao_helena, codigo="aba-01", agendado_para="2026-11-27T18:00:00Z"
        )
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=conta["id"],
            clock=self.clock,
        )["ordem"]
        db_path = self.cfg.db_path
        oid = int(ordem["id"])
        with connect(db_path) as conn:
            conn.execute("UPDATE ordens_envio SET status = 'aceita', postiz_post_id = 'postiz-1' WHERE id = ?", (oid,))

        # Corrida: enquanto a pessoa cancela, o trabalhador grava que o post já foi para a Meta.

        class _PubCorridaABA(FakePublicador):
            def cancelar_post(self, postiz_id: str) -> bool:
                assert postiz_id == "postiz-1"
                with connect(db_path) as conn:
                    conn.execute(
                        """
                        UPDATE ordens_envio
                           SET status = 'aceita',
                               postiz_post_id = 'meta-ig-post:179888999',
                               detalhe = 'aceita_meta_aguardando_recibo'
                         WHERE id = ?
                        """,
                        (oid,),
                    )
                return True

        with self.assertRaises(OrdemConflitoErro):
            cancelar_ordem(
                self.cfg,
                self.sessao_helena,
                ordem_id=oid,
                publicador=_PubCorridaABA(),
                clock=self.clock,
            )

        # Estado publicado pendente de recibo foi preservado (NÃO sobrescrito para cancelada!)
        with connect(db_path) as conn:
            row = conn.execute("SELECT status, postiz_post_id FROM ordens_envio WHERE id = ?", (oid,)).fetchone()
        self.assertEqual(row["status"], "aceita")
        self.assertEqual(row["postiz_post_id"], "meta-ig-post:179888999")

        # Sem publicador, cancelar o que a rede já aceitou é recusado
        with self.assertRaises(OrdemConflitoErro):
            cancelar_ordem(
                self.cfg,
                self.sessao_helena,
                ordem_id=oid,
                publicador=None,
                clock=self.clock,
            )
        with connect(db_path) as conn:
            row2 = conn.execute("SELECT status, postiz_post_id FROM ordens_envio WHERE id = ?", (oid,)).fetchone()
        self.assertEqual(row2["status"], "aceita")
        self.assertEqual(row2["postiz_post_id"], "meta-ig-post:179888999")

if __name__ == "__main__":
    unittest.main()
