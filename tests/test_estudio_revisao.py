"""Testes completos de ponta a ponta do Social Arcadya v2.0.0 (Ondas 1 a 4 — Agency OS Premium)."""
from __future__ import annotations

import io
import re
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from app.auth import criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import vincular_conta_marca
from app.db import connect, init_db
from app.estudio import inspecionar_midia_bytes
from app.lotes import registrar_decisao
from app.marcas import criar_marca
from app.ordens import OrdemValidacaoErro, criar_ordem_envio, executar_ordem
from app.publicador import FakePublicador
from app.web import create_app


def _make_png(width: int = 1080, height: int = 1920) -> bytes:
    sig = bytes.fromhex("89504e470d0a1a0a")
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF)
    raw_row = b"\x00" + b"\x11\x22\x33" * min(width, 4)
    if width > 4:
        raw_row = b"\x00" + b"\x11\x22\x33" * width
    # Para manter rápido no teste, gera PNG compacto real ou usa 9x16 proporcional quando grande
    idat_payload = zlib.compress((b"\x00" + b"\x20\x40\x80" * 9) * 16)
    ihdr916 = struct.pack(">IIBBBBB", 9, 16, 8, 2, 0, 0, 0)
    if width == 9 and height == 16:
        ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr916 + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr916) & 0xFFFFFFFF)
    idat = struct.pack(">I", len(idat_payload)) + b"IDAT" + idat_payload + struct.pack(">I", zlib.crc32(b"IDAT" + idat_payload) & 0xFFFFFFFF)
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)
    return sig + ihdr + idat + iend


def _make_mp4_boxes(width: int = 1080, height: int = 1920, duration_s: int = 15) -> bytes:
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"isom", 0)
    # mvhd version 0: 1B ver + 3B flags + 4B ctime + 4B mtime + 4B timescale + 4B duration
    mvhd_body = struct.pack(">IIIIII", 0, 0, 0, 1000, duration_s * 1000, 0x00010000) + b"\x00" * 76
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    # tkhd version 0: 76 bytes before width/height fixed-point 16.16
    tkhd_body = b"\x00" * 76 + struct.pack(">II", width << 16, height << 16)
    tkhd = struct.pack(">I4s", 8 + len(tkhd_body), b"tkhd") + tkhd_body
    trak = struct.pack(">I4s", 8 + len(tkhd), b"trak") + tkhd
    moov = struct.pack(">I4s", 8 + len(mvhd) + len(trak), b"moov") + mvhd + trak
    return ftyp + moov


class TestEstudioERevisaoPorLink(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="social-v200-")
        self.root = Path(self._tmp.name)
        self.now_ts = 1765100000.0  # 2025-12-07 UTC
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
        self.m2 = criar_marca(self.cfg.db_path, slug="gama", nome="Gama")

        self.u_admin = criar_usuario(
            self.cfg.db_path,
            username="helena",
            nome="Helena",
            senha="SenhaForte#2026!Admin",
            papel="aprovador",
            marcas_slugs=["cafe-aurora", "gama"],
        )

        self.fake_pub = FakePublicador(public_url=self.cfg.public_url)
        self.fake_pub.adicionar_conta("acc-ig-1", "instagram-standalone", "Aurora IG")

        self.app = create_app(
            self.cfg,
            clock=lambda: self.now_ts,
            publicador=self.fake_pub,
        )
        self.client = self.app.test_client()
        self.hdr = {"Host": "127.0.0.1:3147", "Origin": "http://127.0.0.1:3147"}

    def tearDown(self):
        self._tmp.cleanup()

    def _login(self) -> str:
        r_log = self.client.post(
            "/entrar",
            data={"usuario": "helena", "senha": "SenhaForte#2026!Admin"},
            headers=self.hdr,
        )
        self.assertEqual(r_log.status_code, 303)
        r_pf = self.client.get("/", headers={"Host": "127.0.0.1:3147"})
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', r_pf.get_data(as_text=True))
        self.assertIsNotNone(m)
        return m.group(1)

    def test_onda1_estudio_dam_direitos_primeiro_comentario_diff_e_magic_link(self):
        # 1. Binary media inspector (PNG + MP4 boxes)
        meta_png = inspecionar_midia_bytes(_make_png(9, 16), ".png")
        self.assertEqual((meta_png["largura"], meta_png["altura"], meta_png["proporcao"]), (9, 16, "9:16"))
        meta_mp4 = inspecionar_midia_bytes(_make_mp4_boxes(1080, 1920, 18), ".mp4")
        self.assertEqual((meta_mp4["largura"], meta_mp4["altura"], meta_mp4["proporcao"], meta_mp4["duracao_segundos"]), (1080, 1920, "9:16", 18.0))

        csrf = self._login()

        # 2. CSP scoping: every page enforces script-src 'none'
        r_est = self.client.get("/estudio?marca=cafe-aurora", headers={"Host": "127.0.0.1:3147"})
        self.assertEqual(r_est.status_code, 200)
        self.assertIn("script-src 'none'", r_est.headers["Content-Security-Policy"])
        r_pf = self.client.get("/", headers={"Host": "127.0.0.1:3147"})
        self.assertIn("script-src 'none'", r_pf.headers["Content-Security-Policy"])

        # 3. Create piece r1 via /estudio/salvar with status_direitos='pendente' -> must block automatic publish!
        png_bytes = _make_png(9, 16)
        r_save1 = self.client.post(
            "/estudio/salvar",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "lote_codigo": "estudio-semana-1",
                "lote_nome": "Semana Estúdio",
                "codigo_peca": "P01",
                "titulo": "Reels Gancho Inicial",
                "redes": ["instagram"],
                "legenda_padrao": "Café coado em casa em 3 minutos.",
                "primeiro_comentario": "Teste agora em https://aurora.exemplo.com.br/ir/bio",
                "pilar_editorial": "Produto",
                "gancho_tag": "Dor direta",
                "status_direitos_dam": "pendente",
                "evergreen": "1",
                "arquivos": (io.BytesIO(png_bytes), "reels-v1.png"),
            },
            content_type="multipart/form-data",
            headers=self.hdr,
        )
        self.assertEqual(r_save1.status_code, 303)
        m_lid = re.search(r"/lotes/(\d+)", r_save1.headers["Location"])
        self.assertIsNotNone(m_lid)
        lote_id = int(m_lid.group(1))

        # 4. Edit caption in /estudio/salvar without re-uploading file -> generates r2 + visual diff!
        r_save2 = self.client.post(
            "/estudio/salvar",
            data={
                "csrf_token": csrf,
                "marca": "cafe-aurora",
                "lote_codigo": "estudio-semana-1",
                "lote_nome": "Semana Estúdio",
                "codigo_peca": "P01",
                "titulo": "Reels Gancho Inicial",
                "redes": ["instagram"],
                "legenda_padrao": "Café coado em casa em 2 minutos, sem filtro de papel.",
                "primeiro_comentario": "Teste agora em https://aurora.exemplo.com.br/ir/bio",
                "status_direitos_dam": "pendente",
                "evergreen": "1",
            },
            content_type="multipart/form-data",
            headers=self.hdr,
        )
        self.assertEqual(r_save2.status_code, 303)
        r_lote = self.client.get(f"/lotes/{lote_id}", headers={"Host": "127.0.0.1:3147"})
        html_lote = r_lote.get_data(as_text=True)
        self.assertIn("diff-ins", html_lote)
        self.assertIn("sem filtro de papel", html_lote)
        self.assertIn("1º comentário automático", html_lote)

        # 5. Magic Link (/revisao/<token>) WITHOUT login!
        r_mk_lnk = self.client.post(
            f"/lotes/{lote_id}/links-revisao",
            data={"csrf_token": csrf, "destinatario_nome": "Sócio Forma", "ttl_horas": "48"},
            headers=self.hdr,
        )
        self.assertEqual(r_mk_lnk.status_code, 303)
        r_lote_lnk = self.client.get(r_mk_lnk.headers["Location"], headers={"Host": "127.0.0.1:3147"}).get_data(as_text=True)
        m_url = re.search(r"http://127\.0\.0\.1:3147(/revisao/[a-f0-9.]+)", r_lote_lnk)
        self.assertIsNotNone(m_url)
        rev_path = m_url.group(1)

        anon = self.app.test_client()
        r_ext = anon.get(rev_path, headers={"Host": "127.0.0.1:3147"})
        self.assertEqual(r_ext.status_code, 200)
        self.assertEqual(r_ext.headers["Referrer-Policy"], "same-origin")
        ext_html = r_ext.get_data(as_text=True)
        self.assertIn("Sócio Forma", ext_html)
        self.assertIn("diff-ins", ext_html)
        csrf_ext = re.search(r'name="csrf_token"\s+value="([^"]+)"', ext_html).group(1)

        # Media loads cleanly through the scoped magic link without session cookie
        r_ext_media = anon.get(f"{rev_path}/midia/P01/0", headers={"Host": "127.0.0.1:3147"})
        self.assertEqual(r_ext_media.status_code, 200)

        # Quem abre o link comenta; aprovar é recusado e fica para a pessoa com login.
        r_com = anon.post(
            f"{rev_path}/decidir",
            data={"csrf_token": csrf_ext, "codigo_peca": "P01", "acao": "comentario", "timestamp_str": "00:04", "texto": "Ótimo gancho no segundo 4!"},
            headers=self.hdr,
        )
        self.assertEqual(r_com.status_code, 303)
        r_aprov = anon.post(
            f"{rev_path}/decidir",
            data={"csrf_token": csrf_ext, "acao": "aprovar_lote"},
            headers=self.hdr,
        )
        self.assertEqual(r_aprov.status_code, 400)

        # 6. Verify DAM Rights Gate blocks automatic dispatch while status_direitos == 'pendente', then succeeds once liberated + sends 1st comment!
        from app.auth import autenticar_usuario
        _, sess_obj = autenticar_usuario(self.cfg, username="helena", senha="SenhaForte#2026!Admin", ip="127.0.0.1", clock=lambda: self.now_ts)
        conta = vincular_conta_marca(
            self.cfg,
            sess_obj,
            marca_slug="cafe-aurora",
            rede_ou_provedor="instagram-standalone",
            postiz_id="acc-ig-1",
            nome="Aurora IG",
        )
        with connect(self.cfg.db_path) as conn:
            rev_row = conn.execute("SELECT revisao_atual_id FROM lotes WHERE id = ?", (lote_id,)).fetchone()
            rev_id = int(rev_row["revisao_atual_id"])
            peca_row = conn.execute("SELECT id FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = 'P01'", (rev_id,)).fetchone()
            peca_id = int(peca_row["id"])
            self.assertEqual(
                conn.execute("SELECT status FROM lote_revisoes WHERE id = ?", (rev_id,)).fetchone()["status"], "aguardando_decisao"
            )
            ativo_row = conn.execute("SELECT id FROM ativos_midia WHERE marca_id = ?", (self.m1["id"],)).fetchone()
            ativo_id = int(ativo_row["id"])

        registrar_decisao(
            self.cfg, sessao=sess_obj, lote_id=lote_id, revisao_id=rev_id, acao="aprovar_e_publicar", comentario="",
        )
        with self.assertRaisesRegex(OrdemValidacaoErro, "Publicação bloqueada"):
            criar_ordem_envio(
                self.cfg,
                sess_obj,
                lote_id=lote_id,
                revisao_id=rev_id,
                peca_id=peca_id,
                conta_id=conta["id"],
                clock=lambda: self.now_ts,
            )

        # Release rights via /estudio/ativos/<id>/direitos -> now order + 1st comment dispatch cleanly!
        r_lib = self.client.post(
            f"/estudio/ativos/{ativo_id}/direitos",
            data={"csrf_token": csrf, "marca": "cafe-aurora", "status_direitos": "liberado"},
            headers=self.hdr,
        )
        self.assertEqual(r_lib.status_code, 303)

        ordem_criada = criar_ordem_envio(
            self.cfg,
            sess_obj,
            lote_id=lote_id,
            revisao_id=rev_id,
            peca_id=peca_id,
            conta_id=conta["id"],
            clock=lambda: self.now_ts,
        )
        res_exec = executar_ordem(self.cfg, int(ordem_criada["ordem"]["id"]), self.fake_pub, clock=lambda: self.now_ts)
        self.assertEqual(res_exec["acao"], "aceita")
        post_enviado = next(iter(self.fake_pub.posts.values()))
        self.assertEqual(post_enviado["primeiro_comentario"], "Teste agora em https://aurora.exemplo.com.br/ir/bio")

if __name__ == "__main__":
    unittest.main()
