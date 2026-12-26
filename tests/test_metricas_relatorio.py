"""Métricas 24h/72h, relatório semanal e SOCIAL_REDIRECT_HOSTS."""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from PIL import Image

from app.auth import criar_usuario
from app.cli import main as cli_main
from app.config import gerar_segredos, load_config
from app.contas import garantir_conta_manual_marca, vincular_conta_marca
from app.db import connect, init_db
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca
from app.metricas import (
    MetricaAcessoNegadoErro,
    coletar_metricas_posts,
    listar_metricas_por_ordens,
    registrar_metrica_manual,
)
from app.ordens import criar_ordem_envio, processar_ordens, registrar_recibo_manual
from app.publicador import FakePublicador, PostizPublicador
from app.web import create_app

def _png_bytes(color: str = "#262645", size: tuple[int, int] = (1080, 1350)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class _Clock:
    def __init__(self, iso_start: str = "2026-11-26T12:00:00Z") -> None:
        self.ts = dt.datetime.fromisoformat(iso_start.replace("Z", "+00:00")).timestamp()

    def __call__(self) -> float:
        return self.ts

    def advance_hours(self, hours: float) -> None:
        self.ts += hours * 3600.0


class TestMetricasERelatorio(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory(prefix="social-relatorio-")
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.state_dir = self.root / "state"
        self.env = {
            "SOCIAL_CONFIG_DIR": str(self.cfg_dir),
            "SOCIAL_STATE_DIR": str(self.state_dir),
            "SOCIAL_PUBLIC_URL": "https://social.exemplo.com.br",
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            "SOCIAL_POSTIZ_KEY_PATH": str(self.cfg_dir / "postiz-api-key"),
        }
        gerar_segredos(self.cfg_dir)
        self.cfg = load_config(self.env)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.marca_a = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora", fuso_horario="America/Sao_Paulo")
        self.marca_b = criar_marca(self.cfg.db_path, slug="marca-beta", nome="Marca Beta", fuso_horario="America/Sao_Paulo")
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha="SenhaForteRelatorio!2026",
            papel="aprovador",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="leitor_a",
            nome="Leitor A",
            senha="SenhaLeitorRelatorio!2026",
            papel="leitura",
            marcas_slugs=["cafe-aurora"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="beta_op",
            nome="Beta Op",
            senha="SenhaBetaRelatorio!2026",
            papel="aprovador",
            marcas_slugs=["marca-beta"],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _login(self, client, username: str, senha: str) -> str:
        res = client.post(
            "/entrar",
            data={"usuario": username, "senha": senha},
            headers={"Origin": "https://social.exemplo.com.br"},
            base_url="https://social.exemplo.com.br",
        )
        self.assertEqual(res.status_code, 303)
        home = client.get("/", base_url="https://social.exemplo.com.br")
        self.assertEqual(home.status_code, 200)
        import re

        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', home.get_data(as_text=True))
        self.assertIsNotNone(m)
        return m.group(1)

    def _criar_lote_e_aprovar(self, *, marca_slug: str = "cafe-aurora", codigo: str = "lote-e-01") -> dict:
        pasta = self.root / f"src-{codigo}"
        (pasta / "arquivos/P01").mkdir(parents=True, exist_ok=True)
        img = pasta / "arquivos/P01/01.png"
        img.write_bytes(_png_bytes())
        manifesto = {
            "marca": marca_slug,
            "codigo": codigo,
            "semana": "2026-11-23",
            "nome": f"Lote {codigo}",
            "pecas": [
                {
                    "codigo": "P01",
                    "ordem": 1,
                    "titulo": "Peça Teste E",
                    "formato": "imagem",
                    "redes": ["Instagram", "Kwai"],
                    "legendas": {"Instagram": "Legenda IG teste", "Kwai": "Legenda Kwai teste"},
                    "texto_alternativo": "Alt teste",
                    "arquivos": [
                        {
                            "arquivo": "arquivos/P01/01.png",
                            "sha256": hashlib.sha256(img.read_bytes()).hexdigest(),
                            "mime_type": "image/png",
                            "width": 1080,
                            "height": 1350,
                        }
                    ],
                }
            ],
        }
        (pasta / "manifesto-tecnico.json").write_text(json.dumps(manifesto), encoding="utf-8")
        imp = importar_lote(self.cfg, pasta, marca_slug=marca_slug)

        from app.auth import autenticar_usuario

        _, sess = autenticar_usuario(
            self.cfg,
            username="helena" if marca_slug == "cafe-aurora" else "beta_op",
            senha="SenhaForteRelatorio!2026" if marca_slug == "cafe-aurora" else "SenhaBetaRelatorio!2026",
            ip="127.0.0.1",
            user_agent="pytest",
        )
        registrar_decisao(
            self.cfg,
            sessao=sess,
            lote_id=imp["lote_id"],
            revisao_id=imp["revisao_id"],
            acao="aprovar_e_publicar",
        )
        with connect(self.cfg.db_path) as conn:
            peca_row = conn.execute(
                "SELECT id FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = 'P01'",
                (imp["revisao_id"],),
            ).fetchone()
        return {"imp": imp, "sessao": sess, "peca_id": int(peca_row["id"])}

    # --- Métricas por post (24h e 72h) ---

    def test_coleta_metricas_24h_72h_idempotente_nomes_nativos_sem_soma(self) -> None:
        clk = _Clock("2026-11-26T12:00:00Z")
        ctx = self._criar_lote_e_aprovar()
        fake = FakePublicador()
        fake.adicionar_conta("ig-real-1", "instagram-standalone", "@cafe.aurora.oficial")
        conta = vincular_conta_marca(
            self.cfg,
            ctx["sessao"],
            marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone",
            postiz_id="ig-real-1",
            nome="@cafe.aurora.oficial",
        )
        ordem_res = criar_ordem_envio(
            self.cfg,
            ctx["sessao"],
            lote_id=ctx["imp"]["lote_id"],
            revisao_id=ctx["imp"]["revisao_id"],
            peca_id=ctx["peca_id"],
            conta_id=int(conta["id"]),
            agendado_para=None,
            clock=clk,
        )
        ordem_id = int(ordem_res["ordem"]["id"])
        # Executa envio e marca publicado
        proc1 = processar_ordens(self.cfg, fake, clock=clk)
        self.assertEqual(proc1["executadas"].get("aceita"), 1)
        pid = next(iter(fake.posts.keys()))
        fake.marcar_publicado(pid, release_id="179999888777", release_url="https://www.instagram.com/p/C9abc123/")
        proc2 = processar_ordens(self.cfg, fake, clock=clk)
        self.assertEqual(proc2["publicadas_confirmadas"], 1)

        # Configura métricas nativas (nomes exatos da rede)
        fake.definir_metricas_post(pid, {"reach": 410, "likes": 38, "saves": 12, "comments": 4})

        # T+10h: ainda não atingiu 24h -> nada coletado, sem chamada de analytics
        clk.advance_hours(10)
        r10 = coletar_metricas_posts(self.cfg, fake, clock=clk)
        self.assertEqual(r10["janelas_coletadas"], 0)
        self.assertEqual(r10["janelas_aguardando_tempo"], 2)

        # T+25h: coleta janela 24h exatamente pelos nomes nativos
        clk.advance_hours(15)
        r25 = coletar_metricas_posts(self.cfg, fake, clock=clk)
        self.assertEqual(r25["janelas_coletadas"], 1)
        self.assertEqual(r25["metricas_gravadas"], 4)

        # Altera valores no publicador e roda em T+30h: janela 24h NÃO muda nem refaz consulta!
        chamadas_antes = sum(1 for c, _ in fake.chamadas if c == "consultar_metricas_post")
        fake.definir_metricas_post(pid, {"reach": 999, "likes": 95, "saves": 29, "comments": 11})
        clk.advance_hours(5)
        r30 = coletar_metricas_posts(self.cfg, fake, clock=clk)
        self.assertEqual(r30["janelas_coletadas"], 0)
        self.assertEqual(r30["janelas_ja_coletadas"], 1)
        self.assertEqual(sum(1 for c, _ in fake.chamadas if c == "consultar_metricas_post"), chamadas_antes)

        # T+73h: coleta janela 72h preservando snapshot de 24h intacto!
        clk.advance_hours(43)
        r73 = coletar_metricas_posts(self.cfg, fake, clock=clk)
        self.assertEqual(r73["janelas_coletadas"], 1)
        self.assertEqual(r73["metricas_gravadas"], 4)

        m_map = listar_metricas_por_ordens(self.cfg.db_path, [ordem_id])[ordem_id]
        m24 = {m["nome_metrica_nativa"]: m["valor"] for m in m_map["24h"]}
        m72 = {m["nome_metrica_nativa"]: m["valor"] for m in m_map["72h"]}
        self.assertEqual(m24, {"reach": 410, "likes": 38, "saves": 12, "comments": 4})
        self.assertEqual(m72, {"reach": 999, "likes": 95, "saves": 29, "comments": 11})

        # Métrica manual para Kwai + bloqueio cross-brand
        conta_kwai = garantir_conta_manual_marca(self.cfg, ctx["sessao"], marca_slug="cafe-aurora", rede_slug="kwai")
        o_kwai = criar_ordem_envio(
            self.cfg,
            ctx["sessao"],
            lote_id=ctx["imp"]["lote_id"],
            revisao_id=ctx["imp"]["revisao_id"],
            peca_id=ctx["peca_id"],
            conta_id=int(conta_kwai["id"]),
            agendado_para=None,
            clock=clk,
        )["ordem"]
        registrar_recibo_manual(
            self.cfg,
            ctx["sessao"],
            ordem_id=int(o_kwai["id"]),
            rede_url="https://www.kwai.com/@aurora/video/123456",
            rede_post_id="123456",
            clock=clk,
        )
        rm = registrar_metrica_manual(
            self.cfg,
            ctx["sessao"],
            ordem_id=int(o_kwai["id"]),
            janela_horas=24,
            nome_metrica_nativa="views",
            valor=250,
            clock=clk,
        )
        self.assertFalse(rm["idempotente"])
        from app.auth import autenticar_usuario

        _, sess_b = autenticar_usuario(self.cfg, username="beta_op", senha="SenhaBetaRelatorio!2026", ip="127.0.0.1", user_agent="t")
        with self.assertRaises(MetricaAcessoNegadoErro):
            registrar_metrica_manual(
                self.cfg,
                sess_b,
                ordem_id=int(o_kwai["id"]),
                janela_horas=72,
                nome_metrica_nativa="views",
                valor=500,
                clock=clk,
            )

    def test_postiz_publicador_consultar_metricas_http_local(self) -> None:
        recebido: dict[str, str] = {}

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                recebido["path"] = self.path
                recebido["auth"] = self.headers.get("Authorization", "")
                payload = [
                    {"label": "video_views", "data": [{"total": "150", "date": "2026-11-26"}, {"total": "275", "date": "2026-11-27"}], "percentageChange": 0},
                    {"label": "likes", "data": [{"total": "19", "date": "2026-11-27"}], "percentageChange": 0},
                ]
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            pub = PostizPublicador(base_url=f"http://127.0.0.1:{srv.server_port}", api_key="chave-teste-local", public_url="https://social.exemplo.com.br")
            resp = pub.consultar_metricas_post("post-abc-123", dias=3)
            self.assertEqual(recebido["path"], "/api/public/v1/analytics/post/post-abc-123?date=3")
            self.assertEqual(recebido["auth"], "chave-teste-local")
            self.assertEqual(len(resp), 2)
            self.assertEqual(resp[0]["label"], "video_views")
        finally:
            srv.shutdown()
            srv.server_close()

    # --- Relatório semanal e isolamento entre marcas ---

    def test_relatorio_semanal_html_json_e_isolamento_404(self) -> None:
        clk = _Clock("2026-11-28T15:00:00Z")
        ctx = self._criar_lote_e_aprovar()
        fake = FakePublicador()
        fake.adicionar_conta("ig-rel-1", "instagram-standalone", "@cafe.aurora.oficial")
        conta_ig = vincular_conta_marca(
            self.cfg,
            ctx["sessao"],
            marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone",
            postiz_id="ig-rel-1",
            nome="@cafe.aurora.oficial",
        )
        # Ordem publicada + métricas 24h
        o_pub = criar_ordem_envio(
            self.cfg,
            ctx["sessao"],
            lote_id=ctx["imp"]["lote_id"],
            revisao_id=ctx["imp"]["revisao_id"],
            peca_id=ctx["peca_id"],
            conta_id=int(conta_ig["id"]),
            agendado_para=None,
            clock=_Clock("2026-11-26T10:00:00Z"),
        )["ordem"]
        processar_ordens(self.cfg, fake, clock=_Clock("2026-11-26T10:00:00Z"))
        pid = next(iter(fake.posts.keys()))
        fake.marcar_publicado(pid, release_id="99887766", release_url="https://www.instagram.com/p/Crelatorio1/")
        processar_ordens(self.cfg, fake, clock=_Clock("2026-11-26T10:05:00Z"))
        fake.definir_metricas_post(pid, {"reach": 512, "saves": 21})
        coletar_metricas_posts(self.cfg, fake, clock=_Clock("2026-11-27T12:00:00Z"))

        # Ordem atrasada (>2h) no Kwai
        conta_kwai = garantir_conta_manual_marca(self.cfg, ctx["sessao"], marca_slug="cafe-aurora", rede_slug="kwai")
        criar_ordem_envio(
            self.cfg,
            ctx["sessao"],
            lote_id=ctx["imp"]["lote_id"],
            revisao_id=ctx["imp"]["revisao_id"],
            peca_id=ctx["peca_id"],
            conta_id=int(conta_kwai["id"]),
            agendado_para="2026-11-27T08:00:00",
            clock=_Clock("2026-11-26T10:00:00Z"),
        )
        processar_ordens(self.cfg, fake, clock=clk)

        app = create_app(self.cfg, clock=clk, publicador=fake)
        client = app.test_client()

        # Sem sessão: /api/relatorios/semanal -> 401; /relatorios -> 303 /entrar
        self.assertEqual(client.get("/api/relatorios/semanal", base_url="https://social.exemplo.com.br").status_code, 401)
        r_anon = client.get("/relatorios", base_url="https://social.exemplo.com.br")
        self.assertEqual(r_anon.status_code, 303)
        self.assertIn("/entrar", r_anon.headers["Location"])

        self._login(client, "helena", "SenhaForteRelatorio!2026")
        # HTML /relatorios
        r_html = client.get(
            "/relatorios?marca=cafe-aurora&inicio=2026-11-25&fim=2026-11-29",
            base_url="https://social.exemplo.com.br",
        )
        self.assertEqual(r_html.status_code, 200)
        body = r_html.get_data(as_text=True)
        self.assertNotIn("<script", body.lower())
        self.assertIn("99887766", body)
        self.assertIn("reach", body)
        self.assertIn("512", body)

        # JSON /api/relatorios/semanal
        r_json = client.get(
            "/api/relatorios/semanal?marca=cafe-aurora&inicio=2026-11-25&fim=2026-11-29",
            base_url="https://social.exemplo.com.br",
        )
        self.assertEqual(r_json.status_code, 200)
        data = r_json.get_json()
        self.assertEqual(data["resumo_ordens"]["publicadas"], 1)
        self.assertEqual(data["resumo_ordens"]["atrasadas"], 1)

        # Isolamento cross-brand estrito -> 404
        self.assertEqual(
            client.get("/relatorios?marca=marca-beta", base_url="https://social.exemplo.com.br").status_code,
            404,
        )
        self.assertEqual(
            client.get("/api/relatorios/semanal?marca=marca-beta", base_url="https://social.exemplo.com.br").status_code,
            404,
        )
        # Usuário somente leitura lê /relatorios
        c_leitor = app.test_client()
        self._login(c_leitor, "leitor_a", "SenhaLeitorRelatorio!2026")
        self.assertEqual(c_leitor.get("/relatorios", base_url="https://social.exemplo.com.br").status_code, 200)
    # --- SOCIAL_REDIRECT_HOSTS ---

    def test_social_redirect_hosts_301_308_open_redirect_e_sem_cookie(self) -> None:
        env_redir = dict(self.env)
        env_redir["SOCIAL_REDIRECT_HOSTS"] = "antigo.exemplo.com.br, legado.exemplo.com.br"
        cfg_r = load_config(env_redir)
        app = create_app(cfg_r)
        client = app.test_client()

        # GET -> 301 preservando caminho e query segura, sem Set-Cookie e sem abrir sessão
        r_get = client.get(
            "/lotes/1?marca=cafe-aurora",
            headers={"Host": "antigo.exemplo.com.br", "Cookie": "__Host-social_arcadya=tok-antigo"},
            base_url="https://antigo.exemplo.com.br",
        )
        self.assertEqual(r_get.status_code, 301)
        self.assertEqual(r_get.headers["Location"], "https://social.exemplo.com.br/lotes/1?marca=cafe-aurora")
        self.assertNotIn("Set-Cookie", r_get.headers)
        self.assertEqual(r_get.headers.get("Referrer-Policy"), "no-referrer")

        # HEAD -> 301
        r_head = client.head("/agenda", base_url="https://antigo.exemplo.com.br")
        self.assertEqual(r_head.status_code, 301)
        self.assertEqual(r_head.headers["Location"], "https://social.exemplo.com.br/agenda")
        self.assertNotIn("Set-Cookie", r_head.headers)

        # POST e PUT -> 308 (preserva método), sem abrir sessão
        r_put = client.put("/api/qualquer", base_url="https://antigo.exemplo.com.br")
        self.assertEqual(r_put.status_code, 308)
        self.assertEqual(r_put.headers["Location"], "https://social.exemplo.com.br/api/qualquer")
        self.assertNotIn("Set-Cookie", r_put.headers)

        r_post = client.post("/lotes/1/decisao", base_url="https://antigo.exemplo.com.br")
        self.assertEqual(r_post.status_code, 308)
        self.assertEqual(r_post.headers["Location"], "https://social.exemplo.com.br/lotes/1/decisao")
        self.assertNotIn("Set-Cookie", r_post.headers)

        # Proteção contra open redirect (//evil.example, /\evil.example)
        for mal_path in ("//evil.example", "//evil.example/roubar?x=1", "/\\evil.example"):
            r_mal = client.get(mal_path, base_url="https://antigo.exemplo.com.br")
            self.assertEqual(r_mal.status_code, 301)
            loc = r_mal.headers["Location"]
            parsed = urlsplit(loc)
            self.assertEqual(parsed.scheme, "https")
            self.assertEqual(parsed.netloc, "social.exemplo.com.br")
            self.assertEqual(loc, "https://social.exemplo.com.br/")

        # Host não autorizado continua 404
        r_unk = client.get("/", base_url="https://invasor.example.com")
        self.assertEqual(r_unk.status_code, 404)

    # --- CLI ---

    def test_cli_relatorio_semanal(self) -> None:
        old_env = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            rc_rel = cli_main(
                [
                    "relatorio-semanal",
                    "--marca", "cafe-aurora",
                    "--inicio", "2026-11-26",
                    "--fim", "2026-11-28",
                ]
            )
            self.assertEqual(rc_rel, 0)
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v



    def test_host_malformado_nao_derruba_o_painel(self) -> None:
        cfg_redir = load_config({**self.env, "SOCIAL_REDIRECT_HOSTS": "antigo.exemplo.com.br"})
        client = create_app(cfg_redir).test_client()
        for bad_host in ("[invalid", "antigo.exemplo.com.br:badport"):
            r = client.get("/", headers={"Host": bad_host, "X-Forwarded-Proto": "https"})
            self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()
