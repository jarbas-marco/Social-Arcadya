"""Cópia de segurança num arquivo só, com o painel gravando, e restauração que confere tudo num volume vazio."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

from app.auth import autenticar_usuario
from app.config import AppConfig, load_config
from app.copia_seguranca import BANCO, BLOCO, MARCA, CopiaErro, criar_copia, restaurar_copia
from app.db import connect, utc_now_iso
from app.meta_instagram import MetaInstagramClient, carregar_credencial_nativa, conectar_por_token
from app.ordens import criar_ordem_envio, decidir_ordem_atrasada, processar_ordens
from app.publicador import FakePublicador
from app.revisao_externa import criar_link_revisao_externa
from tests.apoio_casa import SENHA, TOKEN_IG, MetaSimulada, cfg_de_casa, entrar
from tests.test_meta_instagram_unified import _criar_lote_pecas

SENHA_COPIA = "uma senha só da cópia"


def _linhas(banco: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(banco)
    try:
        tabelas = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return {t: sorted(conn.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in tabelas}
    finally:
        conn.close()


def _somas(raiz: Path) -> dict[str, str]:
    return {
        p.relative_to(raiz).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in raiz.rglob("*") if p.is_file() and not p.name.startswith(".")
    }


class CopiaTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raiz = Path(tmp.name)
        self.cfg = cfg_de_casa(self.raiz / "a")
        self.sessao = entrar(self.cfg)
        self.conta = conectar_por_token(
            self.cfg, self.sessao, marca_slug="cafe-aurora", access_token=TOKEN_IG,
            client=MetaInstagramClient(transport=MetaSimulada()),
        )["conta"]
        self.lote = _criar_lote_pecas(self.cfg, self.raiz, self.sessao, codigo="guardado")

    def vazio(self, nome: str = "b") -> AppConfig:
        return load_config({"SOCIAL_DATA_DIR": str(self.raiz / nome)})

    def copiar(self, senha: str = "") -> bytes:
        saida = io.BytesIO()
        criar_copia(self.cfg, saida, senha=senha)
        return saida.getvalue()

    def recusa(self, dados: bytes, motivo: str, senha: str = "", nome: str = "recusa") -> None:
        destino = self.vazio(nome)
        with self.assertRaisesRegex(CopiaErro, motivo):
            restaurar_copia(destino, io.BytesIO(dados), senha=senha)
        self.assertFalse(destino.db_path.exists())
        self.assertFalse((destino.config_dir / "segredos.json").exists())

    def test_ida_e_volta_com_e_sem_senha_devolve_tudo_igual(self) -> None:
        for senha in ("", SENHA_COPIA):
            with self.subTest(bool(senha)):
                antes = _linhas(self.cfg.db_path)
                dados = self.copiar(senha)
                self.assertEqual(dados.startswith(MARCA), bool(senha))
                self.assertEqual(self.cfg.load_secrets()["token_enc_key"].encode() in dados, not senha)
                novo = self.vazio(f"b{bool(senha)}")
                restaurar_copia(novo, io.BytesIO(dados), senha=senha)
                self.assertEqual(_somas(novo.media_dir), _somas(self.cfg.media_dir))
                self.assertGreater(len(_somas(novo.media_dir)), 0)
                self.assertEqual(_somas(novo.config_dir), _somas(self.cfg.config_dir))
                depois = _linhas(novo.db_path)
                self.assertEqual(antes.keys(), depois.keys())
                self.assertEqual({t for t in antes if antes[t] != depois[t]}, {"sessoes"}, "só as sessões mudam: são encerradas")
                autenticar_usuario(novo, username="dona", senha=SENHA, ip="127.0.0.1")
                self.assertEqual(carregar_credencial_nativa(novo, self.conta["id"])["access_token"], TOKEN_IG)
                for p in [*novo.config_dir.rglob("*"), *novo.state_dir.rglob("*")]:
                    self.assertEqual(p.stat().st_mode & 0o077, 0, p)
                self.assertEqual([p for p in novo.state_dir.iterdir() if p.name.startswith(".")], [])

    def test_copia_com_o_painel_gravando_sai_inteira(self) -> None:
        with connect(self.cfg.db_path) as conn:
            conn.execute("CREATE TABLE par (lado TEXT PRIMARY KEY, n INTEGER)")
            conn.execute("INSERT INTO par VALUES ('a', 0), ('b', 0)")
        parar, escritas = threading.Event(), []

        def gravar() -> None:
            while not parar.is_set():
                with connect(self.cfg.db_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("UPDATE par SET n = n + 1 WHERE lado = 'a'")
                    conn.execute("UPDATE par SET n = n + 1 WHERE lado = 'b'")
                escritas.append(1)

        fio = threading.Thread(target=gravar)
        fio.start()
        try:
            for i in range(5):
                antes = len(escritas)
                dados = self.copiar()
                novo = self.vazio(f"vivo{i}")
                restaurar_copia(novo, io.BytesIO(dados))
                valores = dict(_linhas(novo.db_path)["par"])
                self.assertEqual(valores["a"], valores["b"], "nunca pega metade de uma gravação")
                self.assertGreaterEqual(valores["a"], antes)
        finally:
            parar.set()
            fio.join()
        self.assertGreater(len(escritas), 5)

    def test_senha_errada_corte_troca_e_emenda_sao_recusados(self) -> None:
        (self.cfg.media_dir / "grande.bin").write_bytes(os.urandom(3 * BLOCO))
        dados = self.copiar(SENHA_COPIA)
        cab, bloco = len(MARCA) + 23, BLOCO + 16
        virado = bytearray(dados)
        virado[cab + bloco + 100] ^= 1
        trocado = dados[:cab] + dados[cab + bloco:cab + 2 * bloco] + dados[cab:cab + bloco] + dados[cab + 2 * bloco:]
        self.recusa(dados, "Esta cópia tem senha")
        self.recusa(dados, "A senha não abre", "outra senha qualquer")
        for nome, ruim in {
            "virado": bytes(virado), "trocado": trocado, "cortado": dados[:-1], "sem o último bloco": dados[:cab + 2 * bloco],
            "emendado": dados + b"x", "vazio": b"", "outro arquivo": os.urandom(5000),
        }.items():
            with self.subTest(nome):
                self.recusa(ruim, "Nada foi restaurado|cortado", SENHA_COPIA)
        aberto = self.copiar()
        self.recusa(aberto[: len(aberto) // 2], "Nada foi restaurado")
        self.recusa(aberto.replace(b"\x89PNG", b"\x89PNX", 1), "incompleta ou foi alterada")

    def test_arquivo_que_tenta_sair_da_pasta_e_recusado(self) -> None:
        for nome in ("../fora", "midia/../../fora", "/etc/fora", "config/.iniciar.lock", "outra/coisa", "midia", "midia//x", "midia/./x"):
            with self.subTest(nome):
                saida = io.BytesIO()
                with tarfile.open(fileobj=saida, mode="w") as tar:
                    info = tarfile.TarInfo(nome)
                    info.size = 1
                    tar.addfile(info, io.BytesIO(b"x"))
                self.recusa(saida.getvalue(), "fora do lugar")
        saida = io.BytesIO()
        with tarfile.open(fileobj=saida, mode="w") as tar:
            atalho = tarfile.TarInfo("midia/atalho")
            atalho.type, atalho.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(atalho)
        self.recusa(saida.getvalue(), "item inesperado")
        self.assertEqual([p.name for p in self.raiz.rglob("fora")], [])

    def test_nunca_escreve_por_cima_e_pede_senha_boa(self) -> None:
        dados, antes = self.copiar(), _somas(self.cfg.config_dir)
        with self.assertRaisesRegex(CopiaErro, "já tem dados"):
            restaurar_copia(self.cfg, io.BytesIO(dados))
        self.assertEqual(_somas(self.cfg.config_dir), antes)
        with self.assertRaisesRegex(CopiaErro, "10 caracteres"):
            criar_copia(self.cfg, io.BytesIO(), senha="curta")
        with self.assertRaisesRegex(CopiaErro, "não foi iniciado"):
            criar_copia(self.vazio(), io.BytesIO())

    def test_post_pendente_restaurado_nao_sai_sozinho(self) -> None:
        oid = int(criar_ordem_envio(
            self.cfg, self.sessao, lote_id=self.lote["lote_id"], revisao_id=self.lote["revisao_id"],
            peca_id=self.lote["peca_id"], conta_id=self.conta["id"],
        )["ordem"]["id"])
        dados = self.copiar()  # depois disto o post saiu na rede, e a cópia não sabe
        novo = self.vazio()
        res = restaurar_copia(novo, io.BytesIO(dados))
        self.assertEqual(res["posts_para_decidir"], 1)
        rede = FakePublicador()
        processar_ordens(novo, rede, coletar_metricas=False)
        with connect(novo.db_path) as conn:
            self.assertEqual(
                tuple(conn.execute("SELECT status, detalhe FROM ordens_envio WHERE id = ?", (oid,)).fetchone()),
                ("atrasado_decisao", "restaurada_de_copia"),
            )
        ordem = decidir_ordem_atrasada(novo, autenticar_usuario(novo, username="dona", senha=SENHA, ip="127.0.0.1")[1], ordem_id=oid, decisao="cancelar")
        self.assertEqual(ordem["status"], "cancelada")

    def test_envio_em_andamento_links_e_codigos_nao_voltam_valendo(self):
        oid = int(criar_ordem_envio(
            self.cfg, self.sessao, lote_id=self.lote["lote_id"], revisao_id=self.lote["revisao_id"],
            peca_id=self.lote["peca_id"], conta_id=self.conta["id"],
        )["ordem"]["id"])
        criar_link_revisao_externa(self.cfg, self.sessao, lote_id=self.lote["lote_id"], destinatario_nome="Cliente")
        agora = int(time.time())
        with connect(self.cfg.db_path) as conn:
            # A cópia pega o envio antes de o pedido partir. Depois dela, o post pode ter saído: “vazio” não prova nada.
            conn.execute("UPDATE ordens_envio SET status = 'reservada', conteiner_id = '', atualizado_em = ? WHERE id = ?", (utc_now_iso(), oid))
            conn.execute("UPDATE sessoes SET revogada_em = ?, rotacionada_ate = ?", (agora, agora + 3600))
            conn.execute("INSERT INTO agentes_chaves (id, marca_id, nome, chave_sha256, final, criado_por_username, criado_em)"
                         " VALUES (1, 1, 'Robô', 'x', 'x', 'dona', '')")
            conn.execute("INSERT INTO agentes_envios VALUES ('resumo', 1, ?)", (agora + 3600,))
        novo = self.vazio()
        restaurar_copia(novo, io.BytesIO(self.copiar()))
        rede = FakePublicador()
        processar_ordens(novo, rede, coletar_metricas=False)
        with connect(novo.db_path) as conn:
            def um(sql):
                return conn.execute(sql).fetchone()[0]

            self.assertEqual(um("SELECT status FROM ordens_envio"), "incerta")
            self.assertEqual(um("SELECT COUNT(*) FROM agentes_envios"), 0)
            self.assertEqual(um("SELECT COUNT(*) FROM aprovacao_links_externos WHERE revogado_em IS NULL"), 0)
            self.assertEqual(um("SELECT COUNT(*) FROM sessoes WHERE rotacionada_ate IS NOT NULL"), 0)
        self.assertFalse([c for c in rede.chamadas if c[0] == "criar_post"])

    def test_ok_de_anuncio_ainda_nao_usado_precisa_ser_dado_de_novo(self) -> None:
        conn = sqlite3.connect(self.cfg.db_path)  # sem as chaves estrangeiras: aqui só interessa o ok
        for consumida in (None, "2026-12-01T00:00:00Z"):
            conn.execute(
                "INSERT INTO anuncios_aprovacoes (campanha_id, revisao_id, fingerprint_sha256, acao, conta_id, marca_id, pagina_id,"
                " orcamento_centavos, inicio_iso, fim_iso, variantes_count, aprovado_por_usuario_id, aprovado_por_username, aprovado_em,"
                " consumida_em) VALUES (1, 1, 'x', 'ativar', 'act_12345', 1, '1', 1, '', '', 1, 1, 'dona', '', ?)", (consumida,),
            )
        conn.commit()
        conn.close()
        novo = self.vazio()
        self.assertEqual(restaurar_copia(novo, io.BytesIO(self.copiar()))["oks_de_anuncio_a_refazer"], 1)
        with connect(novo.db_path) as conn:
            self.assertEqual(
                [bool(r[0]) for r in conn.execute("SELECT invalidada_em FROM anuncios_aprovacoes ORDER BY id")], [True, False]
            )

    def test_pasta_de_saida_fica_fora_da_copia(self) -> None:
        self.cfg.ensure_dirs()
        for nome in (f"{'a' * 32}.1.{'b' * 64}", "qualquer"):
            (self.cfg.saida_midia_dir / nome).write_bytes(b"conteudo-da-saida")
        dados = self.copiar()
        self.assertNotIn(b"conteudo-da-saida", dados)
        with tarfile.open(fileobj=io.BytesIO(dados)) as tar:
            self.assertEqual([n for n in tar.getnames() if "saida" in n or "a" * 32 in n], [])

    def test_midia_citada_que_sumiu_e_contada(self) -> None:
        next(p for p in self.cfg.media_dir.rglob("*.png")).unlink()
        self.assertEqual(len(criar_copia(self.cfg, io.BytesIO())["midias_ausentes"]), 1)

    def test_pelo_comando_com_a_senha_na_primeira_linha(self) -> None:
        def rodar(dados_dir: Path, comando: str, entrada: bytes) -> subprocess.CompletedProcess:
            ambiente = {"PATH": os.environ["PATH"], "SOCIAL_DATA_DIR": str(dados_dir)}
            return subprocess.run(
                [sys.executable, "-m", "app.cli", comando], input=entrada, capture_output=True, env=ambiente,
                cwd=Path(__file__).parents[1],
            )

        origem = self.raiz / "origem"
        self.assertEqual(rodar(origem, "iniciar", b"").returncode, 0)
        linha = SENHA_COPIA.encode() + b"\n"
        copia = rodar(origem, "copia-criar", linha)
        self.assertEqual(copia.returncode, 0, copia.stderr)
        self.assertTrue(copia.stdout.startswith(MARCA))
        self.assertNotIn(SENHA_COPIA.encode(), copia.stdout + copia.stderr)
        self.assertEqual(rodar(self.raiz / "novo", "copia-restaurar", b"\n" + copia.stdout).returncode, 1)
        volta = rodar(self.raiz / "novo", "copia-restaurar", linha + copia.stdout)
        self.assertEqual(volta.returncode, 0, volta.stderr)
        self.assertEqual(_somas(self.raiz / "novo/config"), _somas(origem / "config"))
        with tarfile.open(fileobj=io.BytesIO(rodar(origem, "copia-criar", b"\n").stdout)) as tar:
            nomes = tar.getnames()
            self.assertEqual((nomes[0], nomes[-1]), (BANCO, "resumo.json"))
            self.assertIn("config/segredos.json", nomes)
            resumo = json.load(tar.extractfile("resumo.json"))
        self.assertEqual(set(resumo["arquivos"]), set(nomes) - {"resumo.json"})


if __name__ == "__main__":
    unittest.main()
