"""Porta de mídia: só enxerga a pasta de saída, entrega pelo link certo e responde 404 a todo o resto."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import requests

from app.config import ConfigErro, load_config
from app.db import connect
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador, conectar_por_token
from app.midia_publica import _assinar_token, emitir_token_midia, revogar_tokens_ordem
from app.ordens import criar_ordem_envio, processar_ordens
from app.publicador import RoteadorPublicador
from app.saida_midia import recolher_links_sem_ok
from app.web import create_app
from app.web_casa import conferir_endereco_de_midia
from tests.apoio_casa import MIDIA, PAINEL, TOKEN_IG, MetaSimulada, cfg_de_casa, cru, entrar, pedir, porta_no_ar
from tests.test_meta_instagram_unified import _criar_lote_pecas

PROJETO = Path(__file__).parents[1]


class BaseDaPorta(unittest.TestCase):
    endereco = MIDIA

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name)
        self.cfg = cfg_de_casa(self.raiz)
        self.sessao = entrar(self.cfg)
        self.meta = MetaSimulada()
        self.cliente = MetaInstagramClient(transport=self.meta)
        self.conta = conectar_por_token(
            self.cfg, self.sessao, marca_slug="cafe-aurora", access_token=TOKEN_IG, client=self.cliente
        )["conta"]

    def ordem(self, codigo: str) -> tuple[int, dict]:
        lote = _criar_lote_pecas(self.cfg, self.raiz, self.sessao, codigo=codigo)
        res = criar_ordem_envio(
            self.cfg, self.sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"], conta_id=self.conta["id"],
        )
        return int(res["ordem"]["id"]), lote

    def link(self, codigo: str, **opcoes) -> tuple[str, int, dict, bytes]:
        """Link de uma ordem em envio, como o painel emite. Devolve caminho, ordem, lote e o conteúdo certo."""
        oid, lote = self.ordem(codigo)
        with connect(self.cfg.db_path) as conn:
            conn.execute("UPDATE ordens_envio SET status = 'reservada' WHERE id = ?", (oid,))
            arq = json.loads(conn.execute("SELECT arquivos_json FROM lote_pecas WHERE id = ?", (lote["peca_id"],)).fetchone()[0])[0]
        emitido = emitir_token_midia(
            self.cfg, ordem_id=oid, revisao_id=lote["revisao_id"], storage_relpath=arq["storage_relpath"],
            mime_type="image/png", sha256=arq["sha256"], **opcoes,
        )
        self.assertTrue(emitido["url"].startswith(self.endereco + "/midia-pub/"))
        return emitido["url"].removeprefix(self.endereco), oid, lote, (self.cfg.media_dir / arq["storage_relpath"]).read_bytes()


class PortaDeMidiaTest(BaseDaPorta):
    def test_painel_local_e_midia_no_tunel_publicam_juntos(self) -> None:
        with porta_no_ar(self.cfg) as porta:
            self.meta.porta = porta
            oid, _ = self.ordem("de-casa")
            publicador = RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(self.cfg, client=self.cliente))
            res = processar_ordens(self.cfg, publicador, coletar_metricas=False)
            self.assertEqual(res["publicadas_confirmadas"], 1)
            (caminho, status, tipo, corpo), = self.meta.baixados
            self.assertEqual((status, tipo), (200, "image/jpeg"))
            self.assertTrue(corpo.startswith(b"\xff\xd8\xff"))
            self.assertEqual(pedir(porta, caminho)[0], 404, "publicou, o link morre")
            self.assertEqual(os.listdir(self.cfg.saida_midia_dir), [])
        painel = create_app(self.cfg).test_client()
        self.assertEqual(painel.get("/entrar", base_url=PAINEL).status_code, 200)
        self.assertEqual(painel.get("/entrar", base_url=MIDIA).status_code, 404, "o painel não atende pelo endereço de mídia")

    def test_link_certo_entrega_inteiro_em_partes_e_sem_dizer_quem_e(self) -> None:
        caminho, _, _, conteudo = self.link("certo")
        with porta_no_ar(self.cfg) as porta:
            status, cab, corpo = pedir(porta, caminho)
            self.assertEqual((status, corpo), (200, conteudo))
            self.assertEqual(
                set(cab), {"cache-control", "x-content-type-options", "content-type", "content-length", "accept-ranges"}
            )
            self.assertEqual((pedir(porta, caminho, "HEAD")[0], pedir(porta, caminho, "HEAD")[2]), (200, b""))
            for pedido, inicio, fim in (("bytes=10-19", 10, 20), ("bytes=-7", len(conteudo) - 7, None), ("bytes=5-", 5, None)):
                status, cab, corpo = pedir(porta, caminho, Range=pedido)
                self.assertEqual((status, corpo), (206, conteudo[inicio:fim]), pedido)
                self.assertTrue(cab["content-range"].endswith(f"/{len(conteudo)}"))
            for pedido in (f"bytes={len(conteudo)}-", "bytes=9-3", "bytes=-", "bytes=0-1,3-4"):
                self.assertEqual(pedir(porta, caminho, Range=pedido)[0], 416, pedido)

    def test_toda_rota_do_painel_e_todo_metodo_dao_404_vazio(self) -> None:
        caminho, *_ = self.link("rotas")
        regras = sorted({str(r) for r in create_app(self.cfg).url_map.iter_rules()})
        self.assertGreater(len(regras), 80)
        concretas = [re.sub(r"<[^>]+>", "1", r) for r in regras]
        extras = ["/", "/robots.txt", "/.env", "/dados/config/segredos.json", "/midia-pub", "/midia-pub/", "/docs", "/openapi.json", "*"]
        with porta_no_ar(self.cfg) as porta:
            for rota in concretas + extras:
                for metodo in ("GET", "POST"):
                    status, cab, corpo = pedir(porta, rota, metodo)
                    self.assertEqual((status, corpo), (404, b""), f"{metodo} {rota}")
                    self.assertEqual(set(cab) - {"connection"}, {"cache-control", "x-content-type-options", "content-length"})
            for metodo in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "PROPFIND"):
                self.assertEqual(pedir(porta, caminho, metodo)[0], 404, metodo)
            subir = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec_WebSocket_Version": "13", "Sec_WebSocket_Key": "AAAAAAAAAAAAAAAAAAAAAA=="}
            self.assertEqual(pedir(porta, "/", **subir)[0], 404)
            self.assertEqual(pedir(porta, caminho)[0], 200, "o link continuava bom o tempo todo")

    def test_caminho_torto_da_404(self) -> None:
        caminho, *_ = self.link("torto")
        token = caminho.removeprefix("/midia-pub/")
        tortos = [
            f"/midia-pub//{token}", f"//midia-pub/{token}", f"/./midia-pub/{token}", f"/x/../midia-pub/{token}",
            f"/midia-pub/../midia-pub/{token}", f"/midia-pub/{token}/", f"/midia-pub/{token}?a=1", f"/midia-pub/{token}?",
            f"/midia-pub/{token}/../../config/segredos.json", f"/midia-pub/%2e%2e/{token}", f"/midia%2Dpub/{token}",
            f"/midia-pub%2F{token}", f"/midia-pub/{token}%00", f"/midia-pub/{token}%0a", f"/midia-pub/{token}.jpg",
            f"/midia-pub\\{token}", f"/MIDIA-PUB/{token}", f"/midia-pub/{token.upper()}", f"/midia-pub/%{ord(token[0]):x}{token[1:]}",
            "/midia-pub/../../../../etc/passwd", "/midia-pub/" + "a" * 5000,
        ]
        with porta_no_ar(self.cfg) as porta:
            for torto in tortos:
                status, _, corpo = cru(porta, f"GET {torto} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
                # `?` sozinho chega igual ao caminho certo: não leva dado nenhum e o servidor o descarta.
                if torto.endswith("?"):
                    self.assertIn(status, (200, 404))
                    continue
                self.assertIn(status, (400, 404), torto)
                self.assertNotIn(b"PNG", corpo, torto)
            self.assertEqual(pedir(porta, caminho)[0], 200)

    def test_link_vencido_trocado_revogado_ou_de_outra_peca_da_404(self) -> None:
        caminho, oid, *_ = self.link("bom")
        vencido, *_ = self.link("vencido", clock=lambda: time.time() - 7200)
        outro, *_ = self.link("outra-peca")
        id_a, exp_a, sel_a = caminho.removeprefix("/midia-pub/").split(".")
        id_b, _, sel_b = outro.removeprefix("/midia-pub/").split(".")
        chave = self.cfg.load_secrets()
        longe = int(time.time()) + 10**6
        ruins = {
            "vencido": vencido,
            "selo de outra peça": f"/midia-pub/{id_a}.{exp_a}.{sel_b}",
            "peça de outra com o selo desta": f"/midia-pub/{id_b}.{exp_a}.{sel_a}",
            "prazo esticado à mão": f"/midia-pub/{id_a}.{int(exp_a) + 600}.{sel_a}",
            "prazo esticado e assinado": f"/midia-pub/{id_a}.{int(exp_a) + 60}.{_assinar_token(chave, id_a, int(exp_a) + 60)}",
            "prazo longe demais": f"/midia-pub/{id_a}.{longe}.{_assinar_token(chave, id_a, longe)}",
            "nunca emitido": f"/midia-pub/{'0' * 32}.{exp_a}.{_assinar_token(chave, '0' * 32, int(exp_a))}",
        }
        with porta_no_ar(self.cfg) as porta:
            for motivo, ruim in ruins.items():
                self.assertEqual(pedir(porta, ruim)[0::2], (404, b""), motivo)
            self.assertEqual(pedir(porta, caminho)[0], 200)
            with connect(self.cfg.db_path) as conn:
                conn.execute("UPDATE ordens_envio SET detalhe = 'nada mudou' WHERE id = ?", (oid,))
            self.assertEqual(recolher_links_sem_ok(self.cfg), 0, "link bom não é recolhido")
            revogar_tokens_ordem(self.cfg, oid)
            self.assertEqual(pedir(porta, caminho)[0], 404, "revogado")
            self.assertEqual(pedir(porta, outro)[0], 200, "a outra peça segue com o link dela")

    def test_pasta_ausente_ou_ilegivel_tambem_e_404_vazio(self) -> None:
        caminho, *_ = self.link("quebrado")
        nome = caminho.removeprefix("/midia-pub/")
        with patch("sys.stderr"), porta_no_ar(self.cfg) as porta:
            (self.cfg.saida_midia_dir / nome).chmod(0)
            if os.geteuid():
                self.assertEqual(pedir(porta, caminho)[0::2], (404, b""))
            for item in self.cfg.saida_midia_dir.iterdir():
                item.unlink()
            (self.cfg.saida_midia_dir / nome).symlink_to("/etc/passwd")
            self.assertEqual(pedir(porta, caminho)[0::2], (404, b""), "atalho não é seguido")
            (self.cfg.saida_midia_dir / nome).unlink()
            (self.cfg.saida_midia_dir / nome).write_text("nem foto nem vídeo")
            self.assertEqual(pedir(porta, caminho)[0::2], (404, b""), "o que não é mídia não sai")
            (self.cfg.saida_midia_dir / nome).unlink()
            self.cfg.saida_midia_dir.rmdir()
            self.assertEqual(pedir(porta, caminho)[0::2], (404, b""))

    def test_vencido_da_404_mesmo_com_o_arquivo_ainda_na_pasta(self) -> None:
        caminho, *_ = self.link("sem-limpeza", ttl_seconds=2)
        with porta_no_ar(self.cfg) as porta:
            self.assertEqual(pedir(porta, caminho)[0], 200)
            time.sleep(2.2)
            self.assertTrue((self.cfg.saida_midia_dir / caminho.removeprefix("/midia-pub/")).exists())
            self.assertEqual(pedir(porta, caminho)[0], 404)

    def test_roda_sozinha_sem_o_resto_do_projeto_sem_ambiente_e_so_com_a_biblioteca_padrao(self) -> None:
        sozinha = self.raiz / "sozinha"
        sozinha.mkdir()
        shutil.copy(PROJETO / "app/porta_midia.py", sozinha)
        codigo = (
            "import sys; antes = set(sys.modules); sys.path.insert(0, sys.argv[1]); import porta_midia\n"
            "fora = {m.split('.')[0] for m in set(sys.modules) - antes} - set(sys.stdlib_module_names) - {'porta_midia'}\n"
            "print(sorted(fora)); raise SystemExit(bool(fora))"
        )
        res = subprocess.run([sys.executable, "-I", "-S", "-c", codigo, str(sozinha)], capture_output=True, text=True, env={}, cwd="/")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        fonte = (PROJETO / "app/porta_midia.py").read_text(encoding="utf-8")
        for proibido in ("sqlite", "environ", "segredos", "/dados", "from app", "import app"):
            self.assertNotIn(proibido, fonte)

    def test_versoes_da_porta_sao_as_do_projeto(self) -> None:
        completo = (PROJETO / "requirements.txt").read_text(encoding="utf-8")
        blocos = re.findall(r"^\w[^\n]*==[^\n]*\n(?:    --hash=[^\n]*\n?)+", (PROJETO / "requirements-midia.txt").read_text(encoding="utf-8"), re.M)
        self.assertEqual([b.split("==")[0] for b in blocos], ["click", "h11", "uvicorn"])
        for bloco in blocos:
            self.assertIn(bloco.strip(), completo)

    def test_endereco_de_midia_so_aceita_https_sem_caminho(self) -> None:
        base = {"SOCIAL_DATA_DIR": str(self.raiz / "d")}
        for ruim in ("http://midia.exemplo.com.br", "https://127.0.0.1", "https://localhost", "https://midia",
                     "https://midia.exemplo.com.br/x", "https://a:b@exemplo.com.br", "midia.exemplo.com.br"):
            with self.subTest(ruim), self.assertRaises(ConfigErro):
                load_config({**base, "SOCIAL_MEDIA_PUBLIC_URL": ruim})
        cfg = load_config({**base, "SOCIAL_MEDIA_PUBLIC_URL": MIDIA + "/"})
        self.assertEqual((cfg.public_url, cfg.midia_base_url, cfg.midia_alcancavel), (PAINEL, MIDIA, True))
        self.assertFalse(load_config(base).midia_alcancavel)
        dominio = load_config({**base, "SOCIAL_PUBLIC_URL": "https://social.exemplo.com.br"})
        self.assertEqual((dominio.midia_base_url, dominio.midia_alcancavel), ("https://social.exemplo.com.br", True))

    def test_sem_endereco_de_midia_nada_e_enviado_e_o_motivo_aparece(self) -> None:
        cfg = replace(self.cfg, media_public_url="")
        oid, _ = self.ordem("sem-endereco")
        publicador = RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(cfg, client=self.cliente))
        processar_ordens(cfg, publicador, coletar_metricas=False)
        with connect(cfg.db_path) as conn:
            ordem = conn.execute("SELECT status, detalhe FROM ordens_envio WHERE id = ?", (oid,)).fetchone()
        self.assertEqual(ordem["status"], "falhou")
        self.assertIn("docs/conectar-instagram.md", ordem["detalhe"])
        self.assertEqual(self.meta.quantas("/media"), 0)

    def test_botao_de_teste_distingue_porta_certa_tunel_errado_e_desligado(self) -> None:
        with porta_no_ar(self.cfg) as porta:
            pelo_tunel = lambda url: pedir(porta, url.removeprefix(MIDIA))[2]  # noqa: E731
            self.assertEqual(conferir_endereco_de_midia(self.cfg, buscar=pelo_tunel), "ok")
        painel = create_app(self.cfg).test_client()
        no_painel = lambda url: painel.get(url.removeprefix(MIDIA), base_url=MIDIA).data  # noqa: E731
        self.assertEqual(conferir_endereco_de_midia(self.cfg, buscar=no_painel), "outro_lugar")

        def desligado(_url):
            raise requests.ConnectionError("sem rota")

        self.assertEqual(conferir_endereco_de_midia(self.cfg, buscar=desligado), "sem_resposta")
        self.assertEqual(os.listdir(self.cfg.saida_midia_dir), [], "o arquivo do teste não fica")
        self.assertEqual(conferir_endereco_de_midia(replace(self.cfg, media_public_url="")), "sem_endereco")


if __name__ == "__main__":
    unittest.main()
