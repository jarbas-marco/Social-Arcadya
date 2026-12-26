"""Publicar com recibo: ordens, mídia assinada, agenda, atraso e modo manual."""
from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import json
import re
import socketserver
import sqlite3
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from app.asgi import create_asgi_app
from app.auth import autenticar_usuario, criar_usuario
from app.config import AppConfig, gerar_segredos
from app.contas import ContaErro, garantir_conta_manual_marca, vincular_conta_marca
from app.db import _ORDENS_ENVIO_SQL, connect, init_db
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca
from app.midia_publica import emitir_token_midia, preparar_midia_para_rede
from app.ordens import (
    OrdemAcessoNegadoErro,
    OrdemConflitoErro,
    OrdemValidacaoErro,
    criar_ordem_envio,
    decidir_ordem_atrasada,
    executar_ordem,
    processar_ordens,
    reconciliar_ordem,
    registrar_recibo_manual,
    registrar_remocao_story,
)
from app.publicador import (
    FakePublicador,
    PostizPublicador,
    PublicadorErro,
)
from app.redes_catalogo import (
    listar_redes,
    obter_rede,
    resolver_modo_efetivo,
    validar_recibo_nativo,
)
from app.web import create_app


class FakeClock:
    def __init__(self, start_iso: str = "2026-11-26T15:00:00+00:00") -> None:
        self.now = dt.datetime.fromisoformat(start_iso).timestamp()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_config(
    base: Path,
    *,
    autorizar_gasto_x: bool = False,
    media_pub_ttl_seconds: int = 1200,
    ordem_atraso_limite_segundos: int = 7200,
    postiz_url: str = "http://127.0.0.1:19999",
) -> AppConfig:
    cfg_dir = base / "cfg"
    state_dir = base / "state"
    gerar_segredos(cfg_dir)
    cfg = AppConfig(
        config_dir=cfg_dir,
        state_dir=state_dir,
        db_path=state_dir / "social-arcadya.sqlite",
        media_dir=state_dir / "midia",
        apps_dir=cfg_dir / "apps",
        public_url="https://social.exemplo.com.br",
        host="social.exemplo.com.br",
        port=3147,
        postiz_url=postiz_url,
        postiz_key_path=cfg_dir / "postiz.api-key",
        session_ttl_seconds=28800,
        session_renew_after_seconds=3600,
        lockout_max_failures=5,
        lockout_window_seconds=900,
        autorizar_gasto_x=autorizar_gasto_x,
        media_pub_ttl_seconds=media_pub_ttl_seconds,
        ordem_atraso_limite_segundos=ordem_atraso_limite_segundos,
        proxies_confiaveis=("127.0.0.1/32",),
    )
    cfg.ensure_dirs()
    init_db(cfg.db_path)
    return cfg


def _criar_lote_png_e_aprovar(
    cfg: AppConfig,
    tmp: Path,
    sessao,
    *,
    marca_slug: str = "cafe-aurora",
    codigo: str = "lote-semana-2026-11-26",
    legenda: str = "Legenda oficial do teste",
    agendado_para: str | None = None,
    cor_rgba: tuple[int, int, int, int] = (38, 38, 69, 180),
    aprovar: bool = True,
    nome_pasta: str = "lote_src",
) -> dict:
    pasta = tmp / nome_pasta
    (pasta / "P01").mkdir(parents=True, exist_ok=True)
    img_path = pasta / "P01/01.png"
    Image.new("RGBA", (320, 400), cor_rgba).save(img_path, "PNG")
    sha = hashlib.sha256(img_path.read_bytes()).hexdigest()
    manifesto = {
        "marca": marca_slug,
        "codigo": codigo,
        "semana": "2026-11-26",
        "nome": f"Lote {codigo}",
        "resumo": "Lote para testes de publicação",
        "pecas": [
            {
                "codigo": "P01",
                "ordem": 1,
                "titulo": "Card Principal",
                "formato": "imagem",
                "redes": ["Instagram", "TikTok", "Kwai", "X"],
                "legendas": {
                    "Instagram": legenda,
                    "TikTok": legenda,
                    "Kwai": legenda,
                    "X": legenda,
                },
                "texto_alternativo": "Card com fundo azul escuro",
                "srt": "1\n00:00:00,000 --> 00:00:02,000\nLegenda SRT de teste\n",
                "agendado_para": agendado_para,
                "arquivos": [
                    {
                        "arquivo": "P01/01.png",
                        "sha256": sha,
                        "mime_type": "image/png",
                        "width": 320,
                        "height": 400,
                    }
                ],
            }
        ],
    }
    (pasta / "manifesto-tecnico.json").write_text(json.dumps(manifesto), encoding="utf-8")
    imp = importar_lote(cfg, pasta, marca_slug=marca_slug)
    if aprovar:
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


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "csrf_token não encontrado"
    return m.group(1)


class _MockPostizHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_json(self, status: int, data: object, extra_headers: dict[str, str] | None = None):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        self.server.seen_auth.append(auth)
        if auth != self.server.expected_key:
            self._send_json(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if self.path == "/api/public/v1/is-connected":
            if not self._check_auth():
                return
            if self.server.force_redirect:
                self.send_response(302)
                self.send_header("Location", "https://evil.example/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(200, {"connected": True})
            return
        if self.path == "/api/public/v1/integrations":
            if not self._check_auth():
                return
            self._send_json(
                200,
                [
                    {
                        "id": "int-ig-1",
                        "identifier": "instagram-standalone",
                        "name": "@cafeaurora",
                        "disabled": False,
                    }
                ],
            )
            return
        if self.path.startswith("/api/public/v1/social/"):
            if not self._check_auth():
                return
            if self.server.custom_oauth_url is not None:
                self._send_json(200, {"url": self.server.custom_oauth_url})
                return
            if self.server.bad_oauth_url:
                self._send_json(
                    200,
                    {
                        "url": (
                            "https://www.instagram.com/oauth/authorize?"
                            "client_id=undefined&redirect_uri=https%3A%2F%2Fsocial.exemplo.com.br%2Fintegrations%2Fsocial%2Finstagram-standalone&state=abc"
                        )
                    },
                )
                return
            self._send_json(
                200,
                {
                    "url": (
                        "https://www.instagram.com/oauth/authorize?"
                        "client_id=12345&redirect_uri=https%3A%2F%2Fsocial.exemplo.com.br%2Fintegrations%2Fsocial%2Finstagram-standalone&state=st-ok"
                    )
                },
            )
            return
        if self.path.startswith("/api/public/v1/posts"):
            if not self._check_auth():
                return
            self._send_json(
                200,
                {
                    "posts": [
                        {
                            "id": "pz-100",
                            "state": "PUBLISHED",
                            "content": "Legenda oficial",
                            "releaseId": "178999888777",
                            "releaseURL": "https://www.instagram.com/p/C9abc123/",
                            "integration": {
                                "id": "int-ig-1",
                                "providerIdentifier": "instagram-standalone",
                            },
                        }
                    ]
                },
            )
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        if self.path.startswith("/api/integrations/social-connect/"):
            payload = json.loads(raw.decode("utf-8"))
            self.server.seen_oauth_connect.append((self.path, payload))
            if self.path.endswith("/facebook"):
                self._send_json(
                    200,
                    {
                        "id": "int-fb-1",
                        "inBetweenSteps": True,
                        "choices": [{"id": "pg-1", "name": "Minha marca"}],
                    },
                )
                return
            self._send_json(200, {"id": "int-tk-1", "internalId": "nat-1", "inBetweenSteps": False})
            return
        if not self._check_auth():
            return
        if self.path == "/api/public/v1/upload":
            self.server.seen_uploads.append(raw)
            self._send_json(200, {"id": "m-1", "path": "https://social.exemplo.com.br/uploads/2026/11/26/a.jpg"})
            return
        if self.path == "/api/public/v1/posts":
            payload = json.loads(raw.decode("utf-8"))
            self.server.seen_posts.append(payload)
            self._send_json(201, [{"postId": "pz-100", "integration": "int-ig-1"}])
            return
        self._send_json(404, {"error": "not_found"})

    def do_DELETE(self):
        if not self._check_auth():
            return
        if self.path == "/api/public/v1/posts/pz-100":
            self._send_json(200, {"deleted": True})
            return
        self._send_json(404, {"error": "not_found"})


class TestFaseC1ContratoECatalogo(unittest.TestCase):
    def test_catalogo_9_redes_x_travado_e_recibos_estritos(self):
        redes = listar_redes()
        slugs = {r["slug"] for r in redes}
        self.assertEqual(
            slugs,
            {"instagram", "tiktok", "facebook", "threads", "youtube-shorts", "linkedin", "pinterest", "x", "kwai"},
        )
        # TikTok exige barra final no callback
        tk = obter_rede("tiktok")
        self.assertTrue(tk["callback_path"].endswith("/"))
        self.assertTrue(tk["requires_jpeg_for_png"])
        self.assertTrue(obter_rede("instagram")["requires_jpeg_for_png"])

        # Kwai é permanentemente manual assistido
        kwai = obter_rede("kwai")
        self.assertEqual(resolver_modo_efetivo(kwai, autorizar_gasto_x=True), "manual_assistido")

        # X fica travado em manual assistido sem flag explícita de autorização de gasto
        rede_x = obter_rede("x")
        self.assertEqual(resolver_modo_efetivo(rede_x, autorizar_gasto_x=False), "manual_assistido")
        self.assertEqual(resolver_modo_efetivo(rede_x, autorizar_gasto_x=True), "automatico")

        # Validação estrita de recibo nativo
        self.assertTrue(validar_recibo_nativo("instagram", "178999", "https://www.instagram.com/p/C9abc123/"))
        self.assertFalse(validar_recibo_nativo("instagram", "178999", "https://www.instagram.com/cafeaurora/"))
        self.assertFalse(validar_recibo_nativo("instagram", "", "https://www.instagram.com/p/C9abc123/", exigir_id=True))
        self.assertTrue(
            validar_recibo_nativo("tiktok", "744112233", "https://www.tiktok.com/@cafeaurora/video/744112233")
        )
        self.assertFalse(
            validar_recibo_nativo("tiktok", "999999999", "https://www.tiktok.com/@cafeaurora/video/744112233")
        )
        self.assertTrue(validar_recibo_nativo("kwai", None, "https://www.kwai.com/@cafeaurora/video/12345", exigir_id=False))
        self.assertFalse(validar_recibo_nativo("kwai", None, "http://www.kwai.com/@cafeaurora/video/12345", exigir_id=False))

    def test_postiz_publicador_contrato_http_real_loopback(self):
        # Rejeita base_url não loopback
        with self.assertRaises(PublicadorErro):
            PostizPublicador(base_url="https://postiz.externo.example", api_key="k1", public_url="https://social.exemplo.com.br")

        srv = socketserver.TCPServer(("127.0.0.1", 0), _MockPostizHandler)
        srv.expected_key = "chave-teste-postiz-sem-bearer"
        srv.seen_auth = []
        srv.seen_uploads = []
        srv.seen_posts = []
        srv.seen_oauth_connect = []
        srv.force_redirect = False
        srv.bad_oauth_url = False
        srv.custom_oauth_url = None
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            pub = PostizPublicador(base_url=f"http://127.0.0.1:{port}", api_key=srv.expected_key, public_url="https://social.exemplo.com.br")
            self.assertTrue(pub.verificar_conexao())
            # Header Authorization SEM 'Bearer '
            self.assertEqual(srv.seen_auth[-1], srv.expected_key)
            self.assertFalse(srv.seen_auth[-1].startswith("Bearer "))

            # Redirect deve ser recusado (allow_redirects=False)
            srv.force_redirect = True
            self.assertFalse(pub.verificar_conexao())
            srv.force_redirect = False

            # Listar contas
            contas = pub.listar_contas()
            self.assertEqual(len(contas), 1)
            self.assertEqual(contas[0]["id"], "int-ig-1")

            # OAuth exige env vars aplicadas antes e rejeita client_id=undefined
            with self.assertRaises(PublicadorErro):
                pub.iniciar_oauth("instagram-standalone", env_aplicado={"INSTAGRAM_APP_ID": False, "INSTAGRAM_APP_SECRET": True})

            srv.bad_oauth_url = True
            with self.assertRaises(PublicadorErro):
                pub.iniciar_oauth("instagram-standalone", env_aplicado={"INSTAGRAM_APP_ID": True, "INSTAGRAM_APP_SECRET": True})
            srv.bad_oauth_url = False

            ok_oauth = pub.iniciar_oauth("instagram-standalone", env_aplicado={"INSTAGRAM_APP_ID": True, "INSTAGRAM_APP_SECRET": True})
            self.assertIn("client_id=12345", ok_oauth["url"])

            # Regressão #4: host divergente, redirect_uri ausente, redirect_uri errado e parâmetro duplicado
            for bad_url in (
                "https://evil.example/oauth/authorize?client_id=12345&redirect_uri=https%3A%2F%2Fsocial.exemplo.com.br%2Fintegrations%2Fsocial%2Finstagram-standalone&state=st1",
                "https://www.instagram.com/oauth/authorize?client_id=12345&state=st1",
                "https://www.instagram.com/oauth/authorize?client_id=12345&redirect_uri=https%3A%2F%2Fevil.example%2Fcb&state=st1",
                "https://www.instagram.com/oauth/authorize?client_id=12345&client_id=99999&redirect_uri=https%3A%2F%2Fsocial.exemplo.com.br%2Fintegrations%2Fsocial%2Finstagram-standalone&state=st1",
                "https://www.instagram.com/oauth/authorize?client_id=12345&redirect_uri=https%3A%2F%2Fsocial.exemplo.com.br%2Fintegrations%2Fsocial%2Finstagram-standalone&redirect_uri=https%3A%2F%2Fevil.example%2Fcb&state=st1",
            ):
                srv.custom_oauth_url = bad_url
                with self.assertRaises(PublicadorErro, msg=f"Deveria recusar URL OAuth inválida: {bad_url}"):
                    pub.iniciar_oauth("instagram-standalone", env_aplicado={"INSTAGRAM_APP_ID": True, "INSTAGRAM_APP_SECRET": True})
            srv.custom_oauth_url = None

            # TikTok mapeia auth_code -> code; Facebook sinaliza between_steps
            tk_res = pub.concluir_oauth("tiktok-business", state="st1", code="", auth_code="tk-auth-99")
            self.assertFalse(tk_res["between_steps"])
            self.assertEqual(srv.seen_oauth_connect[-1][1]["code"], "tk-auth-99")

            fb_res = pub.concluir_oauth("facebook", state="st2", code="fb-code-1")
            self.assertTrue(fb_res["between_steps"])
            self.assertEqual(len(fb_res["choices"]), 1)

            # Upload, criar_post, consultar_post e cancelar_post
            up = pub.enviar_midia(b"\xff\xd8\xff\xe0test", "foto.jpg", "image/jpeg")
            self.assertEqual(up["id"], "m-1")
            created = pub.criar_post(
                conta_id="int-ig-1",
                provedor="instagram-standalone",
                texto="Legenda oficial",
                midias=[up],
                tipo="now",
            )
            self.assertEqual(created["postiz_id"], "pz-100")
            status = pub.consultar_post(
                "pz-100",
                conta_id="int-ig-1",
                provedor="instagram-standalone",
                inicio="2026-11-25T00:00:00Z",
                fim="2026-11-27T00:00:00Z",
            )
            self.assertIsNotNone(status)
            self.assertEqual(status["release_id"], "178999888777")
            self.assertEqual(status["release_url"], "https://www.instagram.com/p/C9abc123/")
            self.assertTrue(pub.cancelar_post("pz-100"))
        finally:
            srv.shutdown()
            srv.server_close()


class TestFaseCOrdensMidiaAgendaAtrasoManual(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.clock = FakeClock("2026-11-26T15:00:00+00:00")
        self.cfg = _make_config(self.tmp)
        criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora", fuso_horario="America/Sao_Paulo")
        criar_marca(self.cfg.db_path, slug="marca-ny", nome="Marca NY", fuso_horario="America/New_York")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha="SenhaForteHelena!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="editor_aurora",
            nome="Editor Aurora",
            senha="SenhaForteEditor!2026",
            papel="editor",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="ny_aprov",
            nome="NY Aprovador",
            senha="SenhaForteNY!2026",
            papel="aprovador",
            marcas_slugs=["marca-ny"],
        )
        _, self.sessao_helena = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaForteHelena!2026", ip="127.0.0.1", clock=self.clock
        )
        _, self.sessao_ny = autenticar_usuario(
            self.cfg, username="ny_aprov", senha="SenhaForteNY!2026", ip="127.0.0.1", clock=self.clock
        )
        self.pub = FakePublicador()
        self.pub.adicionar_conta("pz-ig-aurora", "instagram-standalone", "@cafeaurora")
        self.pub.adicionar_conta("pz-ig-ny", "instagram-standalone", "@marcany")
        self.conta_ig = vincular_conta_marca(
            self.cfg,
            self.sessao_helena,
            marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone",
            postiz_id="pz-ig-aurora",
            nome="@cafeaurora",
        )
        self.conta_ny = vincular_conta_marca(
            self.cfg,
            self.sessao_ny,
            marca_slug="marca-ny",
            rede_ou_provedor="instagram-standalone",
            postiz_id="pz-ig-ny",
            nome="@marcany",
        )

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_migracao_ordens_preserva_recibos_dependencias_e_ultimo_id(self):
        # Reconstitui a tabela anterior, que aceitava uma única ordem para peça/revisão/conta.
        with connect(self.cfg.db_path) as conn:
            conn.execute("DROP TABLE ordens_envio")
            conn.execute(
                _ORDENS_ENVIO_SQL.replace(", 'removida', 'substituida'", "").replace(
                    "atualizado_em TEXT NOT NULL", "atualizado_em TEXT NOT NULL,\n    UNIQUE (peca_id, revisao_id, conta_id)",
                )
            )
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ordem = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"], conta_id=self.conta_ig["id"], clock=self.clock,
        )["ordem"]
        ordem_id = ordem["id"]
        ultimo_id = ordem_id + 10
        tabelas = ("ordens_envio", "auditoria_ordens", "midia_tokens", "metricas_posts")
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                """UPDATE ordens_envio SET status = 'publicada', rede_post_id = '314159',
                       postiz_post_id = 'fixture-314159', publicada_em = autorizado_em WHERE id = ?""",
                (ordem_id,),
            )
            conn.execute(
                """INSERT INTO midia_tokens (token_id, ordem_id, revisao_id, storage_relpath, mime_type, sha256, criado_em, expira_em)
                   VALUES ('midia-fixture', ?, ?, 'relpath', 'image/png', 'fixture-hash', 1, 2)""",
                (ordem_id, lote["revisao_id"]),
            )
            conn.execute(
                """INSERT INTO metricas_posts (marca_id, ordem_id, rede_slug, janela_horas, nome_metrica_nativa, valor, coletado_em)
                   VALUES (?, ?, 'instagram', 24, 'views', 10, '2026-11-27T15:00:00Z')""",
                (ordem["marca_id"], ordem_id),
            )
            conn.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'ordens_envio'", (ultimo_id,))
            antes = {tabela: [tuple(row) for row in conn.execute(f"SELECT * FROM {tabela}")] for tabela in tabelas}

        for _ in range(2):
            init_db(self.cfg.db_path)
        with connect(self.cfg.db_path) as conn:
            depois = {tabela: [tuple(row) for row in conn.execute(f"SELECT * FROM {tabela}")] for tabela in tabelas}
            self.assertEqual(antes, depois)
            self.assertEqual(conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'ordens_envio'").fetchone()[0], ultimo_id)
            self.assertIsNone(conn.execute("PRAGMA foreign_key_check").fetchone())
            indices = {row["name"]: row for row in conn.execute("PRAGMA index_list(ordens_envio)")}
            self.assertNotIn("u", {row["origin"] for row in indices.values()})
            self.assertEqual(indices["idx_ordens_peca_revisao_conta_vigente"]["partial"], 1)
            self.assertEqual(indices["idx_ordens_postiz_post_id"]["unique"], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO auditoria_ordens (ordem_id, quando, evento) VALUES (-1, '', 'fixture')")
        with self.assertRaises(OrdemConflitoErro):
            registrar_remocao_story(self.cfg, self.sessao_helena, ordem_id=ordem_id, recibo="314159", clock=self.clock)

    def test_duplo_clique_idempotencia_e_conflito(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        r1 = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            agendado_para="2026-11-26T18:00",
            clock=self.clock,
        )
        self.assertTrue(r1["criada"])
        self.assertFalse(r1["idempotente"])
        # 18:00 America/Sao_Paulo (-03:00) == 21:00Z
        self.assertEqual(r1["ordem"]["agendado_para"], "2026-11-26T21:00:00Z")

        # Duplo clique com mesmo payload: idempotente sem duplicar
        r2 = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            agendado_para="2026-11-26T18:00",
            clock=self.clock,
        )
        self.assertFalse(r2["criada"])
        self.assertTrue(r2["idempotente"])
        self.assertEqual(r2["ordem"]["id"], r1["ordem"]["id"])

        # Mesmo trio (peca, revisao, conta) com horário diferente: conflito explícito
        with self.assertRaises(OrdemConflitoErro):
            criar_ordem_envio(
                self.cfg,
                self.sessao_helena,
                lote_id=lote["lote_id"],
                revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"],
                conta_id=self.conta_ig["id"],
                agendado_para="2026-11-26T19:00",
                clock=self.clock,
            )

    def test_resposta_perdida_incerta_sem_reenvio_no_escuro_e_reconciliacao(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]

        # Simula timeout após o servidor receber o POST
        self.pub.simular_timeout_post = True
        self.pub.timeout_post_criado_no_servidor = True
        res = executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(res["ordem"]["status"], "incerta")
        # Verifica que PNG foi convertido para JPEG antes do upload para Instagram!
        self.assertEqual(len(self.pub.midias), 1)
        self.assertEqual(self.pub.midias[0]["mime_type"], "image/jpeg")
        self.assertTrue(self.pub.midias[0]["data"].startswith(b"\xff\xd8\xff"))

        # Tentar executar novamente NUNCA reenvia no escuro!
        chamadas_antes = sum(1 for c in self.pub.chamadas if c[0] == "criar_post")
        res_dup = executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(res_dup["acao"], "ignorada")
        self.assertEqual(sum(1 for c in self.pub.chamadas if c[0] == "criar_post"), chamadas_antes)

        # Reconciliação descobre post em fila -> incerta vira aceita (NÃO publicada ainda!)
        rec1 = reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertTrue(rec1["alterada"])
        self.assertEqual(rec1["ordem"]["status"], "aceita")
        pid = rec1["ordem"]["postiz_post_id"]
        self.assertTrue(pid)

        # Se Postiz marcar PUBLISHED mas sem recibo nativo válido (ex. URL de perfil), NÃO marca publicada
        self.pub.marcar_publicado(pid, release_id="178001", release_url="https://www.instagram.com/cafeaurora/")
        rec_bad = reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(rec_bad["ordem"]["status"], "aceita")

        # Agora com permalink nativo real + release_id -> publicada e tokens de mídia revogados!
        self.pub.marcar_publicado(pid, release_id="178001", release_url="https://www.instagram.com/p/C9realPost/")
        rec_ok = reconciliar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(rec_ok["ordem"]["status"], "publicada")
        self.assertEqual(rec_ok["ordem"]["rede_post_id"], "178001")
        self.assertEqual(rec_ok["ordem"]["rede_url"], "https://www.instagram.com/p/C9realPost/")

        with connect(self.cfg.db_path) as conn:
            ativos = conn.execute(
                "SELECT count(*) AS n FROM midia_tokens WHERE ordem_id = ? AND revogado_em IS NULL",
                (ordem["id"],),
            ).fetchone()["n"]
        self.assertEqual(ativos, 0)

    def test_revisao_trocada_no_meio_bloqueia_envio(self):
        lote_r1 = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena, legenda="R1", nome_pasta="src_r1")
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote_r1["lote_id"],
            revisao_id=lote_r1["revisao_id"],
            peca_id=lote_r1["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]

        # Importa r2 do mesmo lote (aguardando_decisao -> r1 não é mais revisão vigente!)
        _criar_lote_png_e_aprovar(
            self.cfg,
            self.tmp,
            self.sessao_helena,
            legenda="R2 nova",
            aprovar=False,
            nome_pasta="src_r2",
        )
        res = executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(res["ordem"]["status"], "bloqueada")
        self.assertEqual(sum(1 for c in self.pub.chamadas if c[0] == "criar_post"), 0)

    def test_conta_desconectada_bloqueia_e_registra_alerta(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]
        self.pub.desconectar_conta("pz-ig-aurora")
        res = executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(res["ordem"]["status"], "bloqueada")
        with connect(self.cfg.db_path) as conn:
            conta = conn.execute("SELECT desconectada FROM contas_sociais WHERE id = ?", (self.conta_ig["id"],)).fetchone()
            alerta = conn.execute("SELECT codigo, severidade FROM alertas WHERE conta_id = 'pz-ig-aurora'").fetchone()
        self.assertEqual(conta["desconectada"], 1)
        self.assertEqual(alerta["codigo"], "conta_desconectada")
        self.assertEqual(alerta["severidade"], "critico")

    def test_midia_recusada_marca_falhou_e_revoga_tokens(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]
        self.pub.recusar_midia = True
        res = executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        self.assertEqual(res["ordem"]["status"], "falhou")
        with connect(self.cfg.db_path) as conn:
            ativos = conn.execute(
                "SELECT count(*) AS n FROM midia_tokens WHERE ordem_id = ? AND revogado_em IS NULL",
                (ordem["id"],),
            ).fetchone()["n"]
        self.assertEqual(ativos, 0)

    def test_midia_publica_assinada_expiracao_revogacao_sem_listagem_e_conversao_png_jpeg(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]
        # Executa para colocar ordem em 'aceita' e emitir token
        executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)
        with connect(self.cfg.db_path) as conn:
            mt = conn.execute("SELECT * FROM midia_tokens WHERE ordem_id = ?", (ordem["id"],)).fetchone()
        self.assertIsNotNone(mt)
        self.assertEqual(mt["mime_type"], "image/jpeg")
        self.assertTrue(mt["storage_relpath"].startswith("_derivados/"))
        # Confirma que arquivo derivado é JPEG RGB válido
        with Image.open(self.cfg.media_dir / mt["storage_relpath"]) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(im.mode, "RGB")

        # Emite token controlado para testar via Flask + ASGI
        tok = emitir_token_midia(
            self.cfg,
            ordem_id=ordem["id"],
            revisao_id=lote["revisao_id"],
            storage_relpath=mt["storage_relpath"],
            mime_type="image/jpeg",
            sha256=mt["sha256"],
            ttl_seconds=600,
            clock=self.clock,
        )
        app = create_app(self.cfg, clock=self.clock, publicador=self.pub)
        client = app.test_client()
        hdrs = {"Host": self.cfg.host, "X-Forwarded-Proto": "https"}

        # Sem listagem em /midia-pub e /midia-pub/
        self.assertEqual(client.get("/midia-pub", headers=hdrs).status_code, 404)
        self.assertEqual(client.get("/midia-pub/", headers=hdrs).status_code, 404)

        # Query string bloqueada -> 404
        self.assertEqual(
            client.get(f"/midia-pub/{tok['signed_token']}?x=1", headers=hdrs).status_code,
            404,
        )

        # Assinatura adulterada -> 404
        adulterado = tok["signed_token"][:-1] + ("0" if tok["signed_token"][-1] != "0" else "1")
        self.assertEqual(client.get(f"/midia-pub/{adulterado}", headers=hdrs).status_code, 404)

        # Token válido com ordem ativa -> 200 + HEAD 200 + Range 206
        r_ok = client.get(f"/midia-pub/{tok['signed_token']}", headers=hdrs)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.headers.get("Content-Type"), "image/jpeg")
        self.assertIn("no-store", r_ok.headers.get("Cache-Control", ""))
        self.assertTrue(r_ok.data.startswith(b"\xff\xd8\xff"))
        r_head = client.head(f"/midia-pub/{tok['signed_token']}", headers=hdrs)
        self.assertEqual(r_head.status_code, 200)
        r_range = client.get(f"/midia-pub/{tok['signed_token']}", headers={**hdrs, "Range": "bytes=0-31"})
        self.assertEqual(r_range.status_code, 206)
        self.assertEqual(len(r_range.data), 32)

        # Barreira ASGI contra raw_path encoded em /midia-pub/
        import asyncio
        asgi = create_asgi_app(app)
        statuses = []

        async def _call_asgi(path: str, raw_path: bytes):
            async def _recv():
                return {"type": "http.request", "body": b""}

            async def _send(msg):
                if msg["type"] == "http.response.start":
                    statuses.append(msg["status"])

            await asgi(
                {
                    "type": "http",
                    "method": "GET",
                    "path": path,
                    "raw_path": raw_path,
                    "query_string": b"",
                    "headers": [],
                },
                _recv,
                _send,
            )

        asyncio.run(_call_asgi(f"/midia-pub/{tok['signed_token']}", f"/midia-pub/%2e/{tok['signed_token']}".encode()))
        self.assertEqual(statuses[-1], 404)

        # Avança relógio além do TTL -> 404
        self.clock.advance(601)
        self.assertEqual(client.get(f"/midia-pub/{tok['signed_token']}", headers=hdrs).status_code, 404)

        # Confirma auditoria de liberação, acesso_ok e acesso_negado
        with connect(self.cfg.db_path) as conn:
            evs = {
                r["evento"]
                for r in conn.execute("SELECT evento FROM auditoria_midia_publica WHERE ordem_id = ?", (ordem["id"],)).fetchall()
            }
        self.assertTrue({"liberada", "acesso_ok", "acesso_negado"}.issubset(evs))

    def test_atraso_maior_que_2h_aguarda_decisao_e_3_decisoes(self):
        # 3 lotes separados para exercitar as 3 decisões (publicar_agora, reagendar, cancelar)
        ordens = []
        for idx in range(3):
            lote = _criar_lote_png_e_aprovar(
                self.cfg,
                self.tmp,
                self.sessao_helena,
                codigo=f"lote-atraso-{idx}",
                agendado_para="2026-11-26T16:00:00Z",
                nome_pasta=f"src_atraso_{idx}",
            )
            o = criar_ordem_envio(
                self.cfg,
                self.sessao_helena,
                lote_id=lote["lote_id"],
                revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"],
                conta_id=self.conta_ig["id"],
                clock=self.clock,
            )["ordem"]
            ordens.append(o)

        # Máquina ficou desligada: avança para 18:30Z (2h30 após 16:00Z)
        self.clock.advance(3.5 * 3600)
        resumo = processar_ordens(self.cfg, self.pub, clock=self.clock)
        self.assertEqual(resumo["executadas"].get("atrasado_decisao"), 3)
        # NUNCA publicou sozinha!
        self.assertEqual(sum(1 for c in self.pub.chamadas if c[0] == "criar_post"), 0)

        # Decisão 1: publicar_agora -> volta para intencao sem agendado_para e worker envia como 'now'
        o0 = decidir_ordem_atrasada(
            self.cfg, self.sessao_helena, ordem_id=ordens[0]["id"], decisao="publicar_agora", clock=self.clock
        )
        self.assertEqual(o0["status"], "intencao")
        self.assertIsNone(o0["agendado_para"])
        ex0 = executar_ordem(self.cfg, o0["id"], self.pub, clock=self.clock)
        self.assertEqual(ex0["ordem"]["status"], "aceita")

        # Decisão 2: reagendar -> recusa horário no passado, aceita no futuro (fuso SP)
        with self.assertRaises(OrdemValidacaoErro):
            decidir_ordem_atrasada(
                self.cfg,
                self.sessao_helena,
                ordem_id=ordens[1]["id"],
                decisao="reagendar",
                novo_agendamento="2026-11-26T10:00",
                clock=self.clock,
            )
        o1 = decidir_ordem_atrasada(
            self.cfg,
            self.sessao_helena,
            ordem_id=ordens[1]["id"],
            decisao="reagendar",
            novo_agendamento="2026-11-27T11:00",
            clock=self.clock,
        )
        self.assertEqual(o1["status"], "intencao")
        self.assertEqual(o1["agendado_para"], "2026-11-27T14:00:00Z")

        # Decisão 3: cancelar
        o2 = decidir_ordem_atrasada(
            self.cfg, self.sessao_helena, ordem_id=ordens[2]["id"], decisao="cancelar", clock=self.clock
        )
        self.assertEqual(o2["status"], "cancelada")

    def _painel_perfis(self):
        client = create_app(self.cfg, clock=self.clock, publicador=self.pub).test_client()
        headers = {"Host": self.cfg.host, "X-Forwarded-Proto": "https", "Origin": self.cfg.public_url}
        login = client.post("/entrar", data={"usuario": "helena", "senha": "SenhaForteHelena!2026"}, headers=headers)
        self.assertEqual(login.status_code, 303)
        csrf = _extract_csrf(client.get("/redes", headers=headers).get_data(as_text=True))
        return client, headers, csrf

    def test_perfis_manuais_preservam_vinculo_antigo_e_geram_kits_distintos(self):
        legado = vincular_conta_marca(
            self.cfg, self.sessao_helena, marca_slug="cafe-aurora", rede_ou_provedor="kwai",
            postiz_id="manual:cafe-aurora:kwai", nome="@centro", modo_forcado="manual_assistido",
        )
        client, headers, csrf = self._painel_perfis()
        for nome in ("@norte", "Norte", "Centro", "@sul", ""):
            res = client.post("/redes/contas/manual", headers=headers, data={
                "csrf_token": csrf, "marca": "cafe-aurora", "rede": "kwai", "nome": nome,
            })
            self.assertEqual(res.status_code, 303 if nome else 400)
        with connect(self.cfg.db_path) as conn:
            contas = conn.execute("SELECT id, nome FROM contas_sociais WHERE rede_slug='kwai' ORDER BY id").fetchall()
        self.assertEqual(len(contas), 3)
        self.assertEqual(tuple(contas[0]), (legado["id"], "@centro"))
        self.assertEqual([c["nome"] for c in contas[1:]], ["@norte", "@sul"])
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        res = client.post("/ordens/perfis", headers=headers, data={
            "csrf_token": csrf, "rede": "kwai", "modo": "manual_assistido",
            "peca_ref": "{lote_id}:{revisao_id}:{peca_id}".format(**lote),
            "conta_id": [str(c["id"]) for c in contas[1:]], "agendado_para": "2026-12-05T16:00",
        })
        self.assertIn("perfis_manuais", res.location)
        with connect(self.cfg.db_path) as conn:
            kits = conn.execute("SELECT conta_id, modo FROM ordens_envio ORDER BY conta_id").fetchall()
        self.assertEqual([tuple(k) for k in kits], [(c["id"], "manual_assistido") for c in contas[1:]])

    def test_agendamento_varios_perfis_escopo_atomicidade_e_repeticao(self):
        from lxml.html import fromstring

        def perfil(rede, nome):
            return vincular_conta_marca(
                self.cfg, self.sessao_helena, marca_slug="cafe-aurora", rede_ou_provedor=rede,
                postiz_id="fake-" + nome, nome="@" + nome,
            )["id"]

        a = self.conta_ig["id"]
        b = perfil("instagram-standalone", "sul")
        c = perfil("instagram-standalone", "norte")
        d = perfil("instagram-standalone", "offline")
        tiktok = perfil("tiktok-business", "tiktok")
        manual = garantir_conta_manual_marca(self.cfg, self.sessao_helena, marca_slug="cafe-aurora",
                                            rede_slug="instagram", nome="@manual")["id"]
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE contas_sociais SET desconectada=1 WHERE id=?", (d,))
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        client, headers, csrf = self._painel_perfis()
        pagina = fromstring(client.get("/publicacao?marca=cafe-aurora", headers=headers).data)
        form, = pagina.xpath("//form[@action='/ordens/perfis']")
        self.assertEqual(set(form.xpath(".//input[@name='conta_id']/@value")), {str(a), str(b), str(c)})
        self.assertFalse(form.xpath(".//input[@checked]"))
        dados = dict(form.form_values(), peca_ref="{lote_id}:{revisao_id}:{peca_id}".format(**lote),
                     agendado_para="2026-12-03T22:15")
        self.assertEqual(dados["csrf_token"], csrf)

        def enviar(ids, **opcoes):
            return client.post(form.action, headers=headers, data={
                **dados, "conta_id": [str(i) for i in ids], **opcoes,
            })

        for ids, erro in (([], 400), ([a], 400), ([a, a], 400), ([a, self.conta_ny["id"]], 404),
                          ([a, tiktok], 400), ([a, d], 400), ([a, manual], 409), ([a, 2**63], 400)):
            self.assertEqual(enviar(ids).status_code, erro)
        for data in ("", "2026-11-25T00:00"):
            self.assertEqual(enviar([a, b], agendado_para=data).status_code, 400)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM ordens_envio").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM auditoria_ordens").fetchone()[0], 0)
        res = enviar([a, b])
        self.assertEqual(res.status_code, 303)
        self.assertIn("perfis_agendados", res.location)
        self.assertIn("perfis_existentes", enviar([b, a]).location)
        self.assertEqual(enviar([c, b], agendado_para="2026-12-04T15:00").status_code, 409)
        with connect(self.cfg.db_path) as conn:
            ordens = conn.execute("SELECT * FROM ordens_envio ORDER BY conta_id").fetchall()
            self.assertEqual(conn.execute("SELECT count(*) FROM auditoria_ordens").fetchone()[0], 2)
        self.assertEqual([o["conta_id"] for o in ordens], [a, b])
        self.assertTrue(all(o["agendamento_local"] and o["status"] == "intencao" for o in ordens))
        self.assertEqual({o["agendado_para"] for o in ordens}, {"2026-12-04T01:15:00Z"})
        agenda = fromstring(client.get("/agenda?marca=cafe-aurora&dia=2026-12-03", headers=headers).data)
        destinos = agenda.get_element_by_id("previa-peca").xpath(".//a[@class='agenda-destination']")
        self.assertEqual(len(destinos), 2)
        self.assertTrue(all(any(n in dest.text_content() for dest in destinos) for n in ("@cafeaurora", "@sul")))
        self.pub.adicionar_conta("fake-sul", "instagram-standalone", "@sul")
        processar_ordens(self.cfg, self.pub, clock=self.clock, coletar_metricas=False)
        self.assertFalse(self.pub.posts)
        hora = dt.datetime.fromisoformat(ordens[0]["agendado_para"]).timestamp()
        for _ in range(2):
            processar_ordens(self.cfg, self.pub, clock=lambda: hora, coletar_metricas=False)
        chamadas = [info["conta_id"] for metodo, info in self.pub.chamadas if metodo == "criar_post"]
        self.assertCountEqual(chamadas, ["pz-ig-aurora", "fake-sul"])

    def test_perfis_recibo_nao_confirma_outra_conta(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        ids = []
        for nome in ("@norte", "@sul", "Perfil da loja"):
            conta = garantir_conta_manual_marca(self.cfg, self.sessao_helena, marca_slug="cafe-aurora",
                                                rede_slug="x", nome=nome)
            res = criar_ordem_envio(
                self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
                peca_id=lote["peca_id"], conta_id=conta["id"], clock=self.clock,
            )
            ids.append(res["ordem"]["id"])

        def confirmar(idx, url, pid=None):
            return registrar_recibo_manual(self.cfg, self.sessao_helena, ordem_id=ids[idx], rede_url=url,
                                           rede_post_id=pid, clock=self.clock)

        confirmar(0, "https://x.com/norte/status/123", "123")
        with self.assertRaises(OrdemConflitoErro):
            confirmar(2, "https://twitter.com/norte/status/123/")
        with self.assertRaises(OrdemConflitoErro):
            confirmar(2, "https://x.com/outro/status/567", "123")
        with self.assertRaises(OrdemValidacaoErro):
            confirmar(1, "https://x.com/norte/status/456")
        self.assertEqual(confirmar(1, "https://x.com/Sul/status/456")["status"], "publicada")

    def test_perfis_reagendamento_divergente_nao_reaproveita_hash_antigo(self):
        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        outra = vincular_conta_marca(self.cfg, self.sessao_helena, marca_slug="cafe-aurora",
                                     rede_ou_provedor="instagram-standalone", postiz_id="ig-norte", nome="@norte")
        ordem = criar_ordem_envio(
            self.cfg, self.sessao_helena, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"], conta_id=self.conta_ig["id"], agendado_para="2026-12-07T16:00",
            clock=self.clock,
        )["ordem"]
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE ordens_envio SET status='falhou' WHERE id=?", (ordem["id"],))
        decidir_ordem_atrasada(self.cfg, self.sessao_helena, ordem_id=ordem["id"], decisao="reagendar",
                               novo_agendamento="2026-12-07T17:00", clock=self.clock)
        client, headers, csrf = self._painel_perfis()
        res = client.post("/ordens/perfis", headers=headers, data={
            "csrf_token": csrf, "rede": "instagram", "modo": "automatico",
            "peca_ref": "{lote_id}:{revisao_id}:{peca_id}".format(**lote),
            "conta_id": [outra["id"], self.conta_ig["id"]], "agendado_para": "2026-12-07T16:00",
        })
        self.assertEqual(res.status_code, 409)
        with connect(self.cfg.db_path) as conn:
            unica, = conn.execute("SELECT agendado_para FROM ordens_envio").fetchall()
        self.assertEqual(unica[0], "2026-12-07T20:00:00Z")

    def test_perfis_link_com_conta_obsoleta_nao_seleciona_primeira(self):
        from lxml.html import fromstring

        _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena)
        vincular_conta_marca(self.cfg, self.sessao_helena, marca_slug="cafe-aurora",
                             rede_ou_provedor="instagram-standalone", postiz_id="ig-2", nome="@loja")
        client, headers, _ = self._painel_perfis()
        tela = fromstring(client.get("/publicacao?marca=cafe-aurora&conta_id=99999", headers=headers).data)
        self.assertEqual(tela.xpath("//select[@id='conta_id']/option[@disabled and @selected]/@value"), [""])

    def test_fluxo_manual_assistido_kwai_e_x_sem_autorizacao_gasto(self):
        # X automático recusado sem SOCIAL_AUTORIZAR_GASTO_X=1
        with self.assertRaises(ContaErro):
            vincular_conta_marca(
                self.cfg,
                self.sessao_helena,
                marca_slug="cafe-aurora",
                rede_ou_provedor="x",
                postiz_id="pz-x-1",
                nome="@cafeaurora_x",
                modo_forcado="automatico",
            )
        conta_kwai = garantir_conta_manual_marca(
            self.cfg, self.sessao_helena, marca_slug="cafe-aurora", rede_slug="kwai", nome="Kwai Aurora"
        )
        self.assertEqual(conta_kwai["modo"], "manual_assistido")

        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao_helena, agendado_para="2026-11-26T19:00:00Z")
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=conta_kwai["id"],
            clock=self.clock,
        )["ordem"]
        self.assertEqual(ordem["modo"], "manual_assistido")

        # URL inválida rejeitada
        with self.assertRaises(OrdemValidacaoErro):
            registrar_recibo_manual(
                self.cfg,
                self.sessao_helena,
                ordem_id=ordem["id"],
                rede_url="http://evil.example/post/1",
                clock=self.clock,
            )

        # Recibo manual HTTPS oficial marca publicada com auditoria
        pub_ok = registrar_recibo_manual(
            self.cfg,
            self.sessao_helena,
            ordem_id=ordem["id"],
            rede_url="https://www.kwai.com/@cafeaurora/video/555444333",
            rede_post_id="555444333",
            observacao="Publicado no app mobile",
            clock=self.clock,
        )
        self.assertEqual(pub_ok["status"], "publicada")
        self.assertEqual(pub_ok["rede_url"], "https://www.kwai.com/@cafeaurora/video/555444333")

    def test_isolamento_de_marca_papeis_e_rotas_web(self):
        lote_j = _criar_lote_png_e_aprovar(
            self.cfg, self.tmp, self.sessao_helena, marca_slug="cafe-aurora", codigo="lote-j", agendado_para="2026-11-26T19:00:00Z", nome_pasta="src_j"
        )
        lote_ny = _criar_lote_png_e_aprovar(
            self.cfg, self.tmp, self.sessao_ny, marca_slug="marca-ny", codigo="lote-ny", agendado_para="2026-11-26T19:00:00Z", nome_pasta="src_ny"
        )
        ordem_j = criar_ordem_envio(
            self.cfg,
            self.sessao_helena,
            lote_id=lote_j["lote_id"],
            revisao_id=lote_j["revisao_id"],
            peca_id=lote_j["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]
        ordem_ny = criar_ordem_envio(
            self.cfg,
            self.sessao_ny,
            lote_id=lote_ny["lote_id"],
            revisao_id=lote_ny["revisao_id"],
            peca_id=lote_ny["peca_id"],
            conta_id=self.conta_ny["id"],
            clock=self.clock,
        )["ordem"]

        # Cruzar conta de marca diferente falha
        with self.assertRaises(OrdemAcessoNegadoErro):
            criar_ordem_envio(
                self.cfg,
                self.sessao_helena,
                lote_id=lote_j["lote_id"],
                revisao_id=lote_j["revisao_id"],
                peca_id=lote_j["peca_id"],
                conta_id=self.conta_ny["id"],
                clock=self.clock,
            )

        app = create_app(self.cfg, clock=self.clock, publicador=self.pub)
        hdrs = {"Host": self.cfg.host, "X-Forwarded-Proto": "https"}
        post_hdrs = {**hdrs, "Origin": self.cfg.public_url}

        # Login Helena (aprovador apenas de cafe-aurora)
        c_helena = app.test_client()
        r_login = c_helena.post(
            "/entrar",
            data={"usuario": "helena", "senha": "SenhaForteHelena!2026"},
            headers=post_hdrs,
        )
        self.assertEqual(r_login.status_code, 303)

        # /agenda mostra fuso America/Sao_Paulo (19:00Z == 16:00 SP) e NÃO mostra marca-ny
        r_ag = c_helena.get("/agenda", headers=hdrs)
        self.assertEqual(r_ag.status_code, 200)
        html_ag = r_ag.get_data(as_text=True)
        self.assertIn("16:00 (America/Sao_Paulo)", html_ag)
        self.assertNotIn("Marca NY", html_ag)
        csrf_helena = _extract_csrf(html_ag)

        # Tentativas cross-brand -> 404
        self.assertEqual(c_helena.get("/agenda?marca=marca-ny", headers=hdrs).status_code, 404)
        self.assertEqual(c_helena.get("/publicacao?marca=marca-ny", headers=hdrs).status_code, 404)
        self.assertEqual(c_helena.get("/api/ordens?marca=marca-ny", headers=hdrs).status_code, 404)
        self.assertEqual(c_helena.get("/api/agenda?marca=marca-ny", headers=hdrs).status_code, 404)
        self.assertEqual(
            c_helena.post(f"/ordens/{ordem_ny['id']}/executar", data={"csrf_token": csrf_helena}, headers=post_hdrs).status_code,
            404,
        )
        self.assertEqual(
            c_helena.post(
                "/redes/contas/manual",
                data={"csrf_token": csrf_helena, "marca": "marca-ny", "rede": "kwai"},
                headers=post_hdrs,
            ).status_code,
            404,
        )

        # Editor vê /agenda da própria marca (200), mas toma 403 em /publicacao, /redes e POST /ordens
        c_ed = app.test_client()
        self.assertEqual(
            c_ed.post(
                "/entrar",
                data={"usuario": "editor_aurora", "senha": "SenhaForteEditor!2026"},
                headers=post_hdrs,
            ).status_code,
            303,
        )
        r_ed_ag = c_ed.get("/agenda", headers=hdrs)
        self.assertEqual(r_ed_ag.status_code, 200)
        csrf_ed = _extract_csrf(r_ed_ag.get_data(as_text=True))
        self.assertEqual(c_ed.get("/publicacao", headers=hdrs).status_code, 403)
        self.assertEqual(c_ed.get("/redes", headers=hdrs).status_code, 403)
        self.assertEqual(
            c_ed.post(f"/ordens/{ordem_j['id']}/executar", data={"csrf_token": csrf_ed}, headers=post_hdrs).status_code,
            403,
        )



if __name__ == "__main__":
    unittest.main()


class TestFaseCRegressoesDeltaVerifier(unittest.TestCase):
    """Testes de regressão cobrindo todos os 8 achados da revisão de delta."""

    def setUp(self) -> None:
        self.tmp_obj = TemporaryDirectory()
        self.tmp = Path(self.tmp_obj.name)
        self.clock = FakeClock("2026-11-26T15:00:00+00:00")
        self.cfg = _make_config(self.tmp)
        criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora", fuso_horario="America/Sao_Paulo")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha="SenhaForteHelena!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
        )
        _, self.sessao = autenticar_usuario(
            self.cfg, username="helena", senha="SenhaForteHelena!2026", ip="127.0.0.1", clock=self.clock
        )
        self.pub = FakePublicador()
        self.pub.adicionar_conta("pz-ig-aurora", "instagram-standalone", "@cafeaurora")
        self.conta_ig = vincular_conta_marca(
            self.cfg,
            self.sessao,
            marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone",
            postiz_id="pz-ig-aurora",
            nome="@cafeaurora",
        )

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def test_regressao_2_cancelar_ordem_verifica_retorno_e_concorrencia(self):
        from app.ordens import cancelar_ordem

        lote = _criar_lote_png_e_aprovar(self.cfg, self.tmp, self.sessao)
        ordem = criar_ordem_envio(
            self.cfg,
            self.sessao,
            lote_id=lote["lote_id"],
            revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"],
            conta_id=self.conta_ig["id"],
            clock=self.clock,
        )["ordem"]
        executar_ordem(self.cfg, ordem["id"], self.pub, clock=self.clock)

        # 2a. Se publicador retornar False (ex.: já publicado/não encontrado), NÃO marca cancelada
        class _PubRecusaCancel(FakePublicador):
            def cancelar_post(self, postiz_id: str) -> bool:
                return False

        with self.assertRaises(OrdemConflitoErro):
            cancelar_ordem(self.cfg, self.sessao, ordem_id=ordem["id"], publicador=_PubRecusaCancel(), clock=self.clock)
        with connect(self.cfg.db_path) as conn:
            st = conn.execute("SELECT status FROM ordens_envio WHERE id = ?", (ordem["id"],)).fetchone()["status"]
        self.assertEqual(st, "aceita")

        # 2b. Se outro processo promoveu a ordem para 'publicada' durante o cancelar_post, CAS recusa sobrescrever
        cfg_ref = self.cfg
        oid = ordem["id"]

        class _PubCorrida(FakePublicador):
            def cancelar_post(self, postiz_id: str) -> bool:
                with connect(cfg_ref.db_path) as c:
                    c.execute("UPDATE ordens_envio SET status = 'publicada' WHERE id = ?", (oid,))
                return True

        with self.assertRaises(OrdemConflitoErro):
            cancelar_ordem(self.cfg, self.sessao, ordem_id=oid, publicador=_PubCorrida(), clock=self.clock)
        with connect(self.cfg.db_path) as conn:
            st2 = conn.execute("SELECT status FROM ordens_envio WHERE id = ?", (oid,)).fetchone()["status"]
        self.assertEqual(st2, "publicada")

    def test_regressao_3_reconciliacao_incerta_sem_colisao_entre_legendas_iguais(self):
        import sqlite3

        lote_a = _criar_lote_png_e_aprovar(
            self.cfg, self.tmp, self.sessao, codigo="lote-col-a", legenda="Mesma legenda exata", nome_pasta="col_a"
        )
        lote_b = _criar_lote_png_e_aprovar(
            self.cfg, self.tmp, self.sessao, codigo="lote-col-b", legenda="Mesma legenda exata", nome_pasta="col_b"
        )
        ordem_a = criar_ordem_envio(
            self.cfg, self.sessao, lote_id=lote_a["lote_id"], revisao_id=lote_a["revisao_id"], peca_id=lote_a["peca_id"], conta_id=self.conta_ig["id"], clock=self.clock
        )["ordem"]
        ordem_b = criar_ordem_envio(
            self.cfg, self.sessao, lote_id=lote_b["lote_id"], revisao_id=lote_b["revisao_id"], peca_id=lote_b["peca_id"], conta_id=self.conta_ig["id"], clock=self.clock
        )["ordem"]

        # Ordem A executa e publica normalmente
        ex_a = executar_ordem(self.cfg, ordem_a["id"], self.pub, clock=self.clock)["ordem"]
        pid_a = ex_a["postiz_post_id"]
        self.pub.marcar_publicado(pid_a, release_id="178999001", release_url="https://www.instagram.com/p/C9ordemA/")
        rec_a = reconciliar_ordem(self.cfg, ordem_a["id"], self.pub, clock=self.clock)["ordem"]
        self.assertEqual(rec_a["status"], "publicada")

        # Ordem B sofre timeout e o servidor NÃO chegou a criar post (postiz_post_id=None)
        self.pub.simular_timeout_post = True
        self.pub.timeout_post_criado_no_servidor = False
        ex_b = executar_ordem(self.cfg, ordem_b["id"], self.pub, clock=self.clock)["ordem"]
        self.assertEqual(ex_b["status"], "incerta")
        self.assertIsNone(ex_b["postiz_post_id"])

        # Reconciliar ordem B NÃO pode herdar o postiz_post_id nem o recibo de ordem A!
        rec_b1 = reconciliar_ordem(self.cfg, ordem_b["id"], self.pub, clock=self.clock)
        self.assertFalse(rec_b1["alterada"])
        self.assertEqual(rec_b1["ordem"]["status"], "incerta")
        self.assertIsNone(rec_b1["ordem"]["postiz_post_id"])
        self.assertIsNone(rec_b1["ordem"]["rede_url"])

        # Se um novo post (postiz-2) realmente existir para B, reconcilia exclusivamente com postiz-2
        self.pub.posts["postiz-novo-b"] = {
            "id": "postiz-novo-b",
            "integration_id": "pz-ig-aurora",
            "provider_identifier": "instagram-standalone",
            "content": "Mesma legenda exata",
            "state": "QUEUE",
            "release_id": None,
            "release_url": None,
        }
        rec_b2 = reconciliar_ordem(self.cfg, ordem_b["id"], self.pub, clock=self.clock)
        self.assertTrue(rec_b2["alterada"])
        self.assertEqual(rec_b2["ordem"]["status"], "aceita")
        self.assertEqual(rec_b2["ordem"]["postiz_post_id"], "postiz-novo-b")

        # Índice único parcial impede duplicidade de postiz_post_id no SQLite
        with self.assertRaises(sqlite3.IntegrityError):
            with connect(self.cfg.db_path) as conn:
                conn.execute("UPDATE ordens_envio SET postiz_post_id = ? WHERE id = ?", (pid_a, ordem_b["id"]))

    def test_regressao_7_template_redes_sem_href_vazio_e_com_metadados(self):
        app = create_app(self.cfg, clock=self.clock, publicador=self.pub)
        c = app.test_client()
        hdrs = {"Host": self.cfg.host, "X-Forwarded-Proto": "https"}
        c.post(
            "/entrar",
            data={"usuario": "helena", "senha": "SenhaForteHelena!2026"},
            headers={**hdrs, "Origin": self.cfg.public_url},
        )
        r = c.get("/redes", headers=hdrs)
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertNotIn('href=""', html)
        self.assertIn("https://developers.facebook.com/apps/", html)
        self.assertIn("vídeo até 900s", html)
        self.assertIn("Ausente no Postiz v2.26.0", html)

    def test_regressao_8_midia_publica_png_corrompido_sem_leak_temp_ou_fd(self):
        from app.midia_publica import MidiaPublicaErro

        corrompido = self.cfg.media_dir / "cafe-aurora" / "corrompido.png"
        corrompido.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        corrompido.write_bytes(b"nao-e-um-png-valido")
        rede_ig = obter_rede("instagram")

        with self.assertRaises(MidiaPublicaErro):
            preparar_midia_para_rede(
                self.cfg,
                src_path=corrompido,
                storage_relpath="cafe-aurora/corrompido.png",
                sha256_origem="a" * 64,
                mime_origem="image/png",
                nome_arquivo="corrompido.png",
                rede=rede_ig,
            )
        deriv_dir = self.cfg.media_dir / "_derivados"
        if deriv_dir.exists():
            self.assertEqual(list(deriv_dir.glob(".conv-*")), [])
