"""Links curtos /ir/, crescimento e ranking, tela Sistema e cache do CSS."""
from __future__ import annotations

import datetime as dt
import gzip
import tempfile
import unittest
from pathlib import Path

from lxml import html as lxml_html

from app import APP_VERSION
from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import garantir_conta_manual_marca
from app.db import connect, init_db
from app.marcas import criar_marca
from app.metricas import registrar_metrica_conta_diaria, registrar_metrica_manual
from app.ordens import criar_ordem_envio, registrar_recibo_manual
from app.trafego import criar_link_utm
from app.web import create_app


class TestLinksCurtosPerfilESistema(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="social-v100-")
        self.root = Path(self._tmp.name)
        self.now_ts = 1765000000.0
        self.cfg = load_config(
            {
                "SOCIAL_CONFIG_DIR": str(self.root / "cfg"),
                "SOCIAL_STATE_DIR": str(self.root / "state"),
                "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            }
        )
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)

        self.m1 = criar_marca(self.cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
        self.m2 = criar_marca(self.cfg.db_path, slug="minha-marca", nome="Minha marca")
        self.m3 = criar_marca(self.cfg.db_path, slug="marca-restrita", nome="Marca Restrita")

        self.senha_aprov = "Senha-Aprov-" + ("7" * 10)
        self.senha_edit = "Senha-Edit-" + ("8" * 10)
        criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha=self.senha_aprov,
            papel="aprovador",
            marcas_slugs=["cafe-aurora", "minha-marca"],
        )
        criar_usuario(
            self.cfg.db_path,
            username="editora",
            nome="Editora",
            senha=self.senha_edit,
            papel="editor",
            marcas_slugs=["cafe-aurora"],
        )

        self.app = create_app(self.cfg, clock=lambda: self.now_ts)
        self.client = self.app.test_client()
        self.hdrs = {"Host": "127.0.0.1:3147"}
        self.post_hdrs = {"Host": "127.0.0.1:3147", "Origin": "http://127.0.0.1:3147"}

    def tearDown(self):
        self._tmp.cleanup()

    def _login(self, username: str, senha: str) -> str:
        r = self.client.post("/entrar", data={"usuario": username, "senha": senha}, headers=self.post_hdrs)
        self.assertEqual(r.status_code, 303)
        _, sess = autenticar_usuario(self.cfg, username=username, senha=senha, ip="127.0.0.1", clock=lambda: self.now_ts)
        # Re-sincroniza cookie da sessão no client
        r2 = self.client.post("/entrar", data={"usuario": username, "senha": senha}, headers=self.post_hdrs)
        self.assertEqual(r2.status_code, 303)
        r_home = self.client.get("/", headers=self.hdrs)
        doc = lxml_html.fromstring(r_home.get_data(as_text=True))
        tokens = doc.xpath("//input[@name='csrf_token']/@value")
        return tokens[0] if tokens else sess.csrf_token

    def test_saude_informa_a_versao(self):
        r_saude = self.client.get("/saude", headers=self.hdrs)
        self.assertEqual(r_saude.status_code, 200)
        self.assertEqual(r_saude.get_json()["version"], APP_VERSION)

    def test_redirecionador_curto_ir_zero_pii_separa_humanos_e_bots(self):
        lk = criar_link_utm(
            self.cfg.db_path,
            marca_id=int(self.m1["id"]),
            nome="Bio Principal",
            url_destino="https://aurora.exemplo.com.br/oferta",
            utm_source="instagram",
            utm_medium="bio",
            utm_campaign="dezembro",
            codigo="aurora-bio",
            clock=lambda: self.now_ts,
        )
        self.assertEqual(lk["caminho_curto"], "/ir/aurora-bio")

        # HEAD preview não incrementa cliques humanos
        r_head = self.client.head("/ir/aurora-bio", headers={**self.hdrs, "User-Agent": "Mozilla/5.0 Chrome/131.0"})
        self.assertEqual(r_head.status_code, 302)

        # 2 cliques humanos + 1 bot preview (WhatsApp)
        for _ in range(2):
            rh = self.client.get("/ir/aurora-bio", headers={**self.hdrs, "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0"})
            self.assertEqual(rh.status_code, 302)
            self.assertIn("utm_campaign=dezembro", rh.headers["Location"])
            self.assertEqual(rh.headers.get("Referrer-Policy"), "no-referrer")
            self.assertEqual(rh.headers.getlist("Set-Cookie"), [])

        rb = self.client.get("/ir/aurora-bio", headers={**self.hdrs, "User-Agent": "WhatsApp/2.24.10 A"})
        self.assertEqual(rb.status_code, 302)

        # Verifica Zero-PII no banco e separação exata humanos=2, bots=1
        with connect(self.cfg.db_path) as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(trafego_cliques_diarios)")}
            self.assertEqual(cols, {"link_id", "marca_id", "data", "humanos", "bots", "atualizado_em"})
            row = conn.execute("SELECT humanos, bots FROM trafego_cliques_diarios WHERE link_id = ?", (lk["id"],)).fetchone()
            self.assertEqual(int(row["humanos"]), 2)
            self.assertEqual(int(row["bots"]), 1)

        self._login("helena", self.senha_aprov)
        r_trf = self.client.get("/trafego?marca=cafe-aurora", headers=self.hdrs)
        html_trf = r_trf.get_data(as_text=True)
        self.assertIn("/ir/aurora-bio", html_trf)
        self.assertIn("2 cliques", html_trf)

    def test_crescimento_perfil_diario_e_ranking_organico_sem_somar_redes(self):
        c_ig = garantir_conta_manual_marca(self.cfg, None, marca_slug="cafe-aurora", rede_slug="instagram", nome="@aurora.ig")
        c_tt = garantir_conta_manual_marca(self.cfg, None, marca_slug="cafe-aurora", rede_slug="tiktok", nome="@aurora.tt")

        d1 = (dt.datetime.fromtimestamp(self.now_ts, tz=dt.timezone.utc).date() - dt.timedelta(days=5)).isoformat()
        d2 = dt.datetime.fromtimestamp(self.now_ts, tz=dt.timezone.utc).date().isoformat()
        registrar_metrica_conta_diaria(self.cfg, None, conta_id=c_ig["id"], data=d1, seguidores=1000, alcance_perfil=400, visitas_perfil=50, cliques_bio=12, clock=lambda: self.now_ts)
        registrar_metrica_conta_diaria(self.cfg, None, conta_id=c_ig["id"], data=d2, seguidores=1150, alcance_perfil=600, visitas_perfil=80, cliques_bio=18, clock=lambda: self.now_ts)
        registrar_metrica_conta_diaria(self.cfg, None, conta_id=c_tt["id"], data=d2, seguidores=5000, alcance_perfil=9000, visitas_perfil=120, cliques_bio=40, clock=lambda: self.now_ts)

        # Cria lote + 2 peças publicadas no Instagram para validar ranking orgânico por métrica nativa
        agora_iso = dt.datetime.fromtimestamp(self.now_ts, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
        with connect(self.cfg.db_path) as conn:
            cur_l = conn.execute(
                "INSERT INTO lotes (marca_id, codigo, semana, nome, resumo, criado_em, atualizado_em) VALUES (?, 's1', '2026-W49', 'Semana 1', '', ?, ?)",
                (self.m1["id"], agora_iso, agora_iso),
            )
            lid = int(cur_l.lastrowid)
            cur_r = conn.execute(
                "INSERT INTO lote_revisoes (lote_id, numero, rotulo, manifesto_hash, manifesto_json, status, criado_em) VALUES (?, 1, 'r1', 'h1', '{}', 'aprovado_para_publicar', ?)",
                (lid, agora_iso),
            )
            rid = int(cur_r.lastrowid)
            conn.execute("UPDATE lotes SET revisao_atual_id = ? WHERE id = ?", (rid, lid))
            p_ids = []
            for idx, tit in ((1, "Post Gancho A"), (2, "Post Gancho B")):
                cp = conn.execute(
                    "INSERT INTO lote_pecas (revisao_id, codigo_peca, ordem, titulo, formato, redes_json, legendas_json, arquivos_json) VALUES (?, ?, ?, ?, 'reel', '[\"instagram\"]', '{\"instagram\":\"Oi\"}', '[]')",
                    (rid, f"p{idx}", idx, tit),
                )
                pid = int(cp.lastrowid)
                conn.execute("INSERT INTO aprovacoes_peca (peca_id, usuario_id, username, quando) VALUES (?, 1, 'helena', ?)", (pid, agora_iso))
                p_ids.append(pid)

        _, sess_aprov = autenticar_usuario(self.cfg, username="helena", senha=self.senha_aprov, ip="127.0.0.1", clock=lambda: self.now_ts)
        o1 = criar_ordem_envio(self.cfg, sess_aprov, lote_id=lid, revisao_id=rid, peca_id=p_ids[0], conta_id=c_ig["id"], clock=lambda: self.now_ts)["ordem"]
        o2 = criar_ordem_envio(self.cfg, sess_aprov, lote_id=lid, revisao_id=rid, peca_id=p_ids[1], conta_id=c_ig["id"], clock=lambda: self.now_ts)["ordem"]
        registrar_recibo_manual(self.cfg, sess_aprov, ordem_id=o1["id"], rede_url="https://www.instagram.com/p/CganchoA1/", rede_post_id="ig-rec-1", clock=lambda: self.now_ts)
        registrar_recibo_manual(self.cfg, sess_aprov, ordem_id=o2["id"], rede_url="https://www.instagram.com/p/CganchoB2/", rede_post_id="ig-rec-2", clock=lambda: self.now_ts)
        registrar_metrica_manual(self.cfg, sess_aprov, ordem_id=o1["id"], janela_horas=72, nome_metrica_nativa="views", valor=1800, clock=lambda: self.now_ts)
        registrar_metrica_manual(self.cfg, sess_aprov, ordem_id=o2["id"], janela_horas=72, nome_metrica_nativa="views", valor=4900, clock=lambda: self.now_ts)

        self._login("helena", self.senha_aprov)
        r_rel = self.client.get("/relatorios?marca=cafe-aurora", headers=self.hdrs)
        self.assertEqual(r_rel.status_code, 200)
        html_rel = r_rel.get_data(as_text=True)
        # Seguidores de IG (1150, +150) e TikTok (5000) nunca aparecem somados (6150)!
        self.assertIn("1150", html_rel)
        self.assertIn("+150", html_rel)
        self.assertIn("5000", html_rel)
        self.assertNotIn("6150", html_rel)
        # Post Gancho B (4900 views) lidera acima de Post Gancho A (1800 views)
        secao_rk = html_rel[html_rel.index("id=\"perfil-social\""):]
        self.assertLess(secao_rk.index("Post Gancho B"), secao_rk.index("Post Gancho A"))

    def test_governanca_sistema_acl_marcas_usuarios_e_senha(self):
        # Editora recebe 403 em /sistema
        self._login("editora", self.senha_edit)
        self.assertEqual(self.client.get("/sistema", headers=self.hdrs).status_code, 403)

        # Aprovador acessa /sistema, cria nova marca, cria usuário e altera própria senha
        csrf = self._login("helena", self.senha_aprov)
        r_sis = self.client.get("/sistema", headers=self.hdrs)
        self.assertEqual(r_sis.status_code, 200)

        r_cm = self.client.post(
            "/sistema/marcas",
            data={"csrf_token": csrf, "slug": "nova-frente", "nome": "Nova Frente", "fuso_horario": "America/Sao_Paulo"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_cm.status_code, 303)

        # Auto-desativação do próprio aprovador deve ser bloqueada
        r_self_off = self.client.post(
            "/sistema/usuarios/1/atualizar",
            data={"csrf_token": csrf, "papel": "leitura", "ativo": "0", "marcas": "cafe-aurora"},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_self_off.status_code, 400)

        # Troca da própria senha com verificação da senha atual
        nova_senha = "Nova-Senha-" + ("5" * 10)
        r_pw = self.client.post(
            "/minha-senha",
            data={"csrf_token": csrf, "senha_atual": self.senha_aprov, "nova_senha": nova_senha},
            headers=self.post_hdrs,
        )
        self.assertEqual(r_pw.status_code, 303)
        # Sessão renovada continua autenticada em /sistema
        self.assertEqual(self.client.get("/sistema", headers=self.hdrs).status_code, 200)

    def test_compressao_gzip_e_css_imutavel(self):
        self._login("helena", self.senha_aprov)
        r_pf = self.client.get("/", headers={**self.hdrs, "Accept-Encoding": "gzip"})
        self.assertEqual(r_pf.status_code, 200)
        self.assertEqual(r_pf.headers.get("Content-Encoding"), "gzip")
        html_pf = gzip.decompress(r_pf.get_data()).decode("utf-8")
        doc = lxml_html.fromstring(html_pf)
        css_href = doc.xpath("//link[@rel='stylesheet']/@href")[0]
        self.assertTrue(css_href.startswith("/static/studio."))

        r_css = self.client.get(css_href, headers={**self.hdrs, "Accept-Encoding": "gzip"})
        self.assertEqual(r_css.status_code, 200)
        self.assertIn("immutable", r_css.headers.get("Cache-Control", ""))
        etag = r_css.headers["ETag"]
        r_304 = self.client.get(css_href, headers={**self.hdrs, "If-None-Match": etag})
        self.assertEqual(r_304.status_code, 304)

        # Nenhuma tela traz script, estilo embutido, jargão ou mais de um botão principal
        for rota in ("/", "/estudio", "/agenda", "/publicacao", "/trafego", "/anuncios", "/relatorios", "/redes", "/sistema"):
            resp = self.client.get(rota, headers=self.hdrs)
            self.assertEqual(resp.status_code, 200, rota)
            self.assertEqual(resp.headers["X-Frame-Options"], "DENY", rota)
            self.assertIn("frame-ancestors 'none'", resp.headers["Content-Security-Policy"], rota)
            corpo = resp.get_data(as_text=True)
            self.assertNotIn("<script", corpo.lower(), rota)
            self.assertNotIn("(s)", corpo, rota)
            self.assertNotIn("Zero-PII", corpo, rota)
            arvore = lxml_html.fromstring(corpo)
            self.assertEqual(len(arvore.xpath("//*[@style]")), 0, rota)
            btns_prim = arvore.xpath("//*[contains(concat(' ', normalize-space(@class), ' '), ' btn-primary ')]")
            self.assertLessEqual(len(btns_prim), 1, f"{rota} tem {len(btns_prim)} .btn-primary")


if __name__ == "__main__":
    unittest.main()
