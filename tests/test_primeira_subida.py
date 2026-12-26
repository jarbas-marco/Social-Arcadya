"""Primeira subida: segredos 0600, senha que aparece uma vez e repetição sem efeito."""
from __future__ import annotations

import contextlib
import io
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app import cli
from app.auth import autenticar_usuario
from app.config import load_config
from app.db import connect
from app.primeira_subida import USUARIO_INICIAL
from app.trabalhador import ler_sinal, rodar


class PrimeiraSubidaTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dados = Path(self._tmp.name) / "dados"
        self.env = {"SOCIAL_DATA_DIR": str(self.dados)}
        # O teste não pode passar só porque a máquina de quem roda já é restritiva.
        self.addCleanup(os.umask, os.umask(0o022))

    def cli(self, *args: str) -> str:
        saida = io.StringIO()
        with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(saida):
            self.assertEqual(cli.main(list(args)), 0)
        return saida.getvalue()

    def test_senha_aparece_uma_vez_e_repetir_nao_muda_nada(self) -> None:
        primeira = self.cli("iniciar")
        senha = re.search(r"Senha:\s+(\S+)", primeira).group(1)
        self.assertGreaterEqual(len(senha), 20)
        segredos = self.dados / "config/segredos.json"
        antes = segredos.read_bytes()
        cfg = load_config(self.env)
        _, sessao = autenticar_usuario(cfg, username=USUARIO_INICIAL, senha=senha, ip="127.0.0.1")
        self.assertTrue(sessao.pode_decidir)

        segunda = self.cli("iniciar")
        self.assertNotIn("Senha", segunda)
        self.assertNotIn(senha, segunda)
        self.assertEqual(segredos.read_bytes(), antes)
        autenticar_usuario(cfg, username=USUARIO_INICIAL, senha=senha, ip="127.0.0.1")
        for arquivo in self.dados.rglob("*"):
            if arquivo.is_file():
                self.assertEqual(arquivo.stat().st_mode & 0o077, 0, arquivo)
                self.assertNotIn(senha.encode(), arquivo.read_bytes(), arquivo)
            else:
                self.assertEqual(arquivo.stat().st_mode & 0o077, 0, arquivo)
        for chave in ("session_hmac", "token_enc_key"):
            self.assertNotIn(chave, primeira + segunda)

    def test_duas_subidas_ao_mesmo_tempo_criam_um_usuario(self) -> None:
        from app.primeira_subida import iniciar

        cfg = load_config(self.env)
        senhas: list[str | None] = []
        fios = [threading.Thread(target=lambda: senhas.append(iniciar(cfg))) for _ in range(4)]
        for fio in fios:
            fio.start()
        for fio in fios:
            fio.join()
        self.assertEqual(sum(s is not None for s in senhas), 1)
        with connect(cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM usuarios").fetchone()[0], 1)

    def test_marca_central_vem_do_ambiente(self) -> None:
        self.env["SOCIAL_MARCA_CENTRAL"] = "cafe-aurora"
        self.cli("iniciar")
        with connect(load_config(self.env).db_path) as conn:
            self.assertEqual([r["slug"] for r in conn.execute("SELECT slug FROM marcas")], ["cafe-aurora"])

    def test_trabalhador_repete_depois_de_erro_e_para_quando_pedido(self) -> None:
        self.cli("iniciar")
        cfg = load_config(self.env)
        self.assertFalse(ler_sinal(cfg.state_dir)["ativo"])
        parar = threading.Event()
        sinais: list[str] = []

        class Espera:
            def is_set(self) -> bool:
                return parar.is_set()

            def wait(self, _segundos: float) -> None:
                sinais.append(ler_sinal(cfg.state_dir)["erro"])
                if len(sinais) == 2:
                    parar.set()

        ciclos = iter([RuntimeError("segredo-que-nao-pode-sair"), {"ok": True}])

        def ciclo(_cfg):
            passo = next(ciclos)
            if isinstance(passo, Exception):
                raise passo
            return passo

        erros = io.StringIO()
        with patch("app.trabalhador.executar_ciclo", side_effect=ciclo), contextlib.redirect_stderr(erros), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rodar(cfg, parar=Espera()), 0)
        self.assertEqual(sinais, ["RuntimeError", ""])
        self.assertNotIn("segredo-que-nao-pode-sair", erros.getvalue())
        self.assertTrue(ler_sinal(cfg.state_dir)["ativo"])
        self.assertFalse(ler_sinal(cfg.state_dir, agora=10**11)["ativo"], "sinal velho não vale")


if __name__ == "__main__":
    unittest.main()
