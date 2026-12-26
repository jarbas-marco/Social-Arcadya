"""Demonstração: nasce completa e sem ok, repetir não duplica e apagar devolve o banco como estava."""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import cli, demonstracao
from app.auth import SessaoAtiva, criar_usuario
from app.config import load_config
from app.contas import garantir_conta_manual_marca
from app.db import connect
from app.demonstracao import PASTA, USUARIO, DemonstracaoErro
from app.estudio import registrar_ativo_dam, salvar_peca_estudio
from app.lotes import obter_detalhe_lote, registrar_aprovacao_peca
from app.primeira_subida import iniciar

MANHA = dt.datetime(2030, 5, 6, 12, tzinfo=dt.timezone.utc).timestamp()  # segunda, 9h em São Paulo
SLUG = "demonstracao-broa-sonambula"


class DemonstracaoTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = {"SOCIAL_DATA_DIR": str(Path(tmp.name) / "dados")}
        self.cfg = load_config(self.env)
        iniciar(self.cfg)

    def criar(self, relogio: float = MANHA) -> dict:
        return demonstracao.criar(self.cfg, clock=lambda: relogio)

    def linhas(self, sql: str, *args) -> list[dict]:
        with connect(self.cfg.db_path) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def pessoa(self) -> SessaoAtiva:
        u = self.linhas("SELECT * FROM usuarios WHERE username = 'admin'")[0]
        marcas = tuple(m["marca_id"] for m in self.linhas("SELECT marca_id FROM usuario_marcas WHERE usuario_id = ?", u["id"]))
        return SessaoAtiva(
            sessao_id="s", usuario_id=u["id"], username=u["username"], nome=u["nome"], papel=u["papel"],
            csrf_token="c", marca_ids=marcas, expira_em=0,
        )

    def retrato(self) -> tuple[dict, list[str]]:
        """Banco inteiro e arquivos de mídia. Contadores internos e o registro de acesso continuam andando."""
        tabelas = [r["name"] for r in self.linhas("SELECT name FROM sqlite_master WHERE type = 'table'")]
        banco = {t: self.linhas(f'SELECT * FROM "{t}"') for t in tabelas if t not in ("sqlite_sequence", "auditoria_auth")}
        midia = sorted(str(p) for p in self.cfg.media_dir.rglob("*") if p.is_file())
        return banco, midia

    def lote(self, codigo: str) -> dict:
        lote_id = self.linhas("SELECT id FROM lotes WHERE codigo = ?", f"DEMO-{codigo}")[0]["id"]
        return obter_detalhe_lote(self.cfg, self.pessoa(), lote_id)

    def test_nasce_completa_e_nada_tem_ok(self) -> None:
        self.assertEqual(self.criar()["posts"], 10)
        lotes = self.linhas("SELECT r.status, p.* FROM lotes l JOIN lote_revisoes r ON r.id = l.revisao_atual_id JOIN lote_pecas p ON p.revisao_id = r.id")
        self.assertEqual({p["formato"] for p in lotes}, {"imagem", "carrossel", "reels", "story"})
        self.assertEqual(sorted(p["status"] for p in lotes), ["aguardando_decisao"] * 9 + ["ajuste_solicitado"])
        for p in lotes:
            quando = dt.datetime.fromisoformat(p["agendado_para"]).timestamp()
            self.assertTrue(MANHA < quando < MANHA + 8 * 86400, p["titulo"])
            self.assertTrue(p["texto_alternativo"])
        for vazia in ("aprovacoes_peca", "anuncios_aprovacoes", "contas_sociais", "conectores_integracao", "ordens_envio", "intencoes_publicacao"):
            self.assertEqual(self.linhas(f"SELECT * FROM {vazia}"), [], vazia)
        [anuncio] = self.linhas("SELECT c.status, r.* FROM anuncios_campanhas c JOIN anuncios_revisoes r ON r.id = c.revisao_atual_id")
        self.assertEqual((anuncio["status"], anuncio["variantes_count"], anuncio["orcamento_centavos"]), ("rascunho", 2, 30000))
        self.assertGreater(dt.datetime.fromisoformat(anuncio["fim_iso"]).timestamp(), MANHA + 8 * 86400)

    def test_repetir_nao_duplica_e_completa_o_que_falta(self) -> None:
        self.criar()
        antes = self.retrato()
        self.assertEqual(self.criar(MANHA + 3 * 86400)["posts"], 0)
        self.assertEqual(self.retrato(), antes)
        with connect(self.cfg.db_path) as conn:
            conn.execute("DELETE FROM lotes WHERE codigo = 'DEMO-CAFE'")
        res = self.criar()
        self.assertEqual((res["posts"], res["anuncios"]), (1, 0))

    def test_apagar_tira_so_o_que_e_dela(self) -> None:
        cfg, minha = self.cfg, self.linhas("SELECT slug FROM marcas")[0]["slug"]
        foto = (PASTA / "midia" / "broa-de-fuba.jpg").read_bytes()  # o mesmo arquivo, em outra marca
        registrar_ativo_dam(cfg, self.pessoa(), marca_slug=minha, nome_arquivo="foto.jpg", data=foto)
        salvar_peca_estudio(cfg, self.pessoa(), marca_slug=minha, titulo="Meu post", redes=["instagram"], legenda_padrao="Oi", arquivos_upload=[("foto.jpg", foto)])
        antes = self.retrato()
        self.criar()
        lote = self.lote("PAO")
        registrar_aprovacao_peca(cfg, self.pessoa(), lote_id=lote["lote"]["id"], revisao_id=lote["revisao"]["id"], peca_id=lote["pecas"][0]["id"])
        garantir_conta_manual_marca(cfg, None, marca_slug=SLUG, rede_slug="kwai")
        self.assertTrue(demonstracao.apagar(cfg))
        self.assertEqual(self.retrato(), antes)
        self.assertEqual(self.linhas("PRAGMA foreign_key_check"), [])
        self.assertFalse(demonstracao.apagar(cfg))
        self.assertEqual(self.criar()["posts"], 10)

    def test_trocar_uma_palavra_derruba_o_ok_e_mantem_o_horario(self) -> None:
        self.criar()
        lote = self.lote("BROA")
        registrar_aprovacao_peca(self.cfg, self.pessoa(), lote_id=lote["lote"]["id"], revisao_id=lote["revisao"]["id"], peca_id=lote["pecas"][0]["id"])
        aprovada = self.lote("BROA")["pecas"][0]
        self.assertTrue(aprovada["aprovada"])
        salvar_peca_estudio(
            self.cfg, self.pessoa(), marca_slug=SLUG, lote_codigo="DEMO-BROA", lote_nome="Broa de fubá", codigo_peca="BROA",
            titulo="Broa de fubá", redes=["instagram"], formato="imagem", agendado_para=aprovada["agendado_para"],
            legenda_padrao=aprovada["legendas"]["instagram"].replace("lisinha", "lisa"),
        )
        nova = self.lote("BROA")
        self.assertEqual(nova["revisao"]["numero"], 2)
        self.assertFalse(nova["pecas"][0]["aprovada"])
        self.assertEqual(nova["pecas"][0]["agendado_para"], aprovada["agendado_para"])
        self.criar()
        self.assertEqual(self.lote("BROA")["revisao"]["numero"], 2)

    def test_de_noite_a_agenda_comeca_no_dia_seguinte(self) -> None:
        self.assertEqual(self.criar(MANHA + 14 * 3600)["primeiro_dia"], "2030-05-07")

    def test_nao_apaga_marca_que_ganhou_conta_de_verdade(self) -> None:
        marca = self.criar()["marca"]
        with connect(self.cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO contas_sociais (marca_id, provedor, postiz_id, criado_em, atualizado_em) VALUES (?, 'instagram', 'x', '', '')",
                (marca["id"],),
            )
        antes = self.retrato()
        with self.assertRaisesRegex(DemonstracaoErro, "conta de rede ligada"):
            demonstracao.apagar(self.cfg)
        self.assertEqual(self.retrato(), antes)

    def test_nao_toma_o_usuario_de_ninguem(self) -> None:
        criar_usuario(self.cfg.db_path, username=USUARIO, senha="uma-senha-longa", papel="leitura", marcas_slugs=[self.cfg.marca_central])
        antes = self.retrato()
        with self.assertRaisesRegex(DemonstracaoErro, "Mude o nome"):
            self.criar()
        self.assertEqual(self.retrato(), antes)

    def test_comando_diz_por_onde_comecar(self) -> None:
        def rodar(acao: str) -> str:
            saida = io.StringIO()
            with patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(saida):
                self.assertEqual(cli.main(["demonstracao", acao]), 0)
            return saida.getvalue()

        self.assertIn(f"/agenda?marca={SLUG}&dia=", rodar("criar"))
        self.assertIn("ficou como está", rodar("criar"))
        self.assertIn("apagada", rodar("apagar"))
        self.assertIn("Não há", rodar("apagar"))

    def test_arquivos_leves_e_todos_usados(self) -> None:
        dados = json.loads((PASTA / "conteudo.json").read_text(encoding="utf-8"))
        usados = {m for p in dados["posts"] for m in p["midia"]} | {v["midia"] for v in dados["anuncio"]["variantes"]}
        self.assertEqual({p.name for p in (PASTA / "midia").iterdir()}, usados)
        self.assertLess(sum(p.stat().st_size for p in PASTA.rglob("*") if p.is_file()), 6 * 1024 * 1024)
