"""Pasta de saída: pôr é liberar, apagar é revogar. Some na hora em todo caso em que o ok deixa de valer."""
from __future__ import annotations

import os
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from app import saida_midia
from app.db import connect
from app.midia_publica import MidiaPublicaErro, emitir_token_midia, revogar_tokens_ordem
from app.primeira_subida import iniciar
from app.trabalhador import executar_ciclo
from app.web import create_app
from tests.apoio_casa import PAINEL, SENHA
from tests.test_meta_instagram_unified import _extract_csrf
from tests.test_porta_midia import BaseDaPorta


class SaidaTest(BaseDaPorta):
    def na_saida(self) -> list[str]:
        return sorted(os.listdir(self.cfg.saida_midia_dir))

    def sql(self, comando: str, *valores) -> None:
        with connect(self.cfg.db_path) as conn:
            conn.execute(comando, valores)

    def navegador(self):
        web = create_app(self.cfg).test_client()
        web.post("/entrar", base_url=PAINEL, headers={"Origin": PAINEL}, data={"usuario": "dona", "senha": SENHA})
        csrf = _extract_csrf(web.get("/redes", base_url=PAINEL).get_data(as_text=True))
        return lambda caminho, **campos: web.post(
            caminho, base_url=PAINEL, headers={"Origin": PAINEL}, data={"csrf_token": csrf, **campos}
        )

    def test_guarda_a_copia_certa_privada_com_o_link_como_nome(self) -> None:
        caminho, _, _, conteudo = self.link("guardado")
        nome, = self.na_saida()
        self.assertEqual("/midia-pub/" + nome, caminho)
        arquivo = self.cfg.saida_midia_dir / nome
        self.assertEqual((arquivo.read_bytes(), arquivo.stat().st_mode & 0o777), (conteudo, 0o600))
        self.assertEqual(self.cfg.saida_midia_dir.stat().st_mode & 0o777, 0o700)

    def test_cada_motivo_que_derruba_o_ok_apaga_o_arquivo_antes_da_resposta(self) -> None:
        enviar = self.navegador()
        casos = {
            "ok retirado": "UPDATE lote_revisoes SET status = 'ajuste_solicitado' WHERE id = {rev}",
            "versão nova": "UPDATE lotes SET revisao_atual_id = NULL WHERE id = {lote}",
            "ordem cancelada": "UPDATE ordens_envio SET status = 'cancelada' WHERE id = {ordem}",
            "ordem enviada": "UPDATE ordens_envio SET status = 'publicada' WHERE id = {ordem}",
            "ordem que falhou": "UPDATE ordens_envio SET status = 'falhou' WHERE id = {ordem}",
            "conta desligada": "UPDATE contas_sociais SET ativa = 0",
            "conta desconectada": "UPDATE contas_sociais SET desconectada = 1",
            "marca pausada": "UPDATE marcas SET ativa = 0",
            "autor desativado": "UPDATE usuarios SET ativo = 0 WHERE username = 'socio'",
            "autor deixou de aprovar": "UPDATE usuarios SET papel = 'editor' WHERE username = 'socio'",
            "autor sem a marca": "DELETE FROM usuario_marcas WHERE usuario_id = (SELECT id FROM usuarios WHERE username = 'socio')",
        }
        with connect(self.cfg.db_path) as conn:
            marca = conn.execute("SELECT id FROM marcas").fetchone()[0]
            socio = conn.execute("SELECT id FROM usuarios WHERE username = 'socio'").fetchone()[0]
        for i, (motivo, comando) in enumerate(casos.items()):
            with self.subTest(motivo):
                _, oid, lote, _ = self.link(f"caso-{i}")
                self.sql("UPDATE ordens_envio SET autorizado_por_usuario_id = ? WHERE id = ?", socio, oid)
                self.assertEqual(len(self.na_saida()), 1, "antes, o link vale")
                self.sql(comando.format(rev=lote["revisao_id"], lote=lote["lote_id"], ordem=oid))
                enviar("/caminho-que-nao-existe")  # qualquer pedido que escreve passa pela conferência
                self.assertEqual(self.na_saida(), [])
                self.sql("UPDATE contas_sociais SET ativa = 1, desconectada = 0")
                self.sql("UPDATE marcas SET ativa = 1")
                self.sql("UPDATE usuarios SET ativo = 1, papel = 'aprovador' WHERE username = 'socio'")
                self.sql("INSERT OR IGNORE INTO usuario_marcas VALUES (?, ?, '')", socio, marca)
                saida_midia.arrumar_saida(self.cfg)
                self.assertEqual(self.na_saida(), [], "revogado não volta quando a situação volta")

    def test_pelas_telas_de_verdade_pedir_ajuste_e_tirar_acesso(self) -> None:
        enviar = self.navegador()
        _, _, lote, _ = self.link("tela-ajuste")
        r = enviar(f"/lotes/{lote['lote_id']}/decisao", revisao_id=lote["revisao_id"], acao="pedir_ajuste", comentario="Trocar a foto")
        self.assertEqual((r.status_code, self.na_saida()), (303, []))
        _, oid, _, _ = self.link("tela-acesso")
        with connect(self.cfg.db_path) as conn:
            socio = conn.execute("SELECT id FROM usuarios WHERE username = 'socio'").fetchone()[0]
            conn.execute("UPDATE ordens_envio SET autorizado_por_usuario_id = ? WHERE id = ?", (socio, oid))
        r = enviar(f"/sistema/usuarios/{socio}/atualizar", papel="editor", ativo="1", marcas="cafe-aurora")
        self.assertEqual((r.status_code, self.na_saida()), (303, []))

    def test_ok_retirado_durante_a_copia_nao_libera_nada(self) -> None:
        copiar = saida_midia.preparar_copia

        def copia_e_perde_o_ok(cfg, *args):
            rascunho = copiar(cfg, *args)
            self.sql("UPDATE lote_revisoes SET status = 'ajuste_solicitado'")
            return rascunho

        with patch("app.saida_midia.preparar_copia", side_effect=copia_e_perde_o_ok):
            with self.assertRaisesRegex(MidiaPublicaErro, "O ok deste post caiu"):
                self.link("cruzado")
        self.assertEqual(self.na_saida(), [])
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM midia_tokens").fetchone()[0], 0)

    def test_emitir_e_revogar_ao_mesmo_tempo_nunca_deixa_arquivo_de_link_revogado(self) -> None:
        _, oid, lote, _ = self.link("corrida")
        with connect(self.cfg.db_path) as conn:
            dados = dict(conn.execute("SELECT storage_relpath, mime_type, sha256 FROM midia_tokens").fetchone())
        parar = threading.Event()

        def revogar() -> None:
            while not parar.is_set():
                revogar_tokens_ordem(self.cfg, oid)

        fio = threading.Thread(target=revogar)
        fio.start()
        try:
            for _ in range(60):
                emitir_token_midia(self.cfg, ordem_id=oid, revisao_id=lote["revisao_id"], **dados)
        finally:
            parar.set()
            fio.join()
        with connect(self.cfg.db_path) as conn:
            vivos = {r[0] for r in conn.execute("SELECT token_id FROM midia_tokens WHERE revogado_em IS NULL")}
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM midia_tokens").fetchone()[0], 61)
        self.assertEqual({n.partition(".")[0] for n in self.na_saida()}, vivos)

    def test_limpeza_tira_vencido_sobra_e_rascunho_velho_e_poupa_o_que_vale(self) -> None:
        caminho, *_ = self.link("fica")
        vencido, *_ = self.link("vencido", clock=lambda: time.time() - 7200)
        fica, pasta, agora = caminho.removeprefix("/midia-pub/"), self.cfg.saida_midia_dir, time.time()
        self.assertIn(vencido.removeprefix("/midia-pub/"), self.na_saida())
        nomes = {
            "sem registro, velho": (f"{'a' * 32}.{int(agora) + 900}.{'b' * 64}", 300, False),
            "sem registro, sendo gravado": (f"{'c' * 32}.{int(agora) + 900}.{'d' * 64}", 1, True),
            "rascunho novo": (".rascunho-novo", 60, True),
            "rascunho velho": (".rascunho-velho", 7200, False),
            "outra coisa": ("leia-me.txt", 1, False),
        }
        for nome, idade, _ in nomes.values():
            (pasta / nome).write_bytes(b"x")
            os.utime(pasta / nome, (agora - idade, agora - idade))
        saida_midia.arrumar_saida(self.cfg)
        self.assertEqual(self.na_saida(), sorted([fica] + [nome for nome, _, poupa in nomes.values() if poupa]))

    def test_limpa_na_subida_e_a_cada_ciclo_mesmo_se_a_fila_falhar(self) -> None:
        for rodar in (lambda: iniciar(self.cfg), lambda: executar_ciclo(self.cfg)):
            (self.cfg.saida_midia_dir / "sobra").write_bytes(b"x")
            with patch("app.ordens.processar_ordens", side_effect=RuntimeError("fila")):
                try:
                    rodar()
                except RuntimeError:
                    pass
            self.assertEqual(self.na_saida(), [])

    def test_arquivo_trocado_ou_disco_cheio_nao_libera_e_diz_o_motivo(self) -> None:
        _, oid, lote, _ = self.link("base")
        revogar_tokens_ordem(self.cfg, oid)
        with connect(self.cfg.db_path) as conn:
            d = dict(conn.execute("SELECT storage_relpath, mime_type, sha256 FROM midia_tokens").fetchone())
        emitir = lambda **m: emitir_token_midia(self.cfg, ordem_id=oid, revisao_id=lote["revisao_id"], **{**d, **m})  # noqa: E731
        with self.assertRaisesRegex(MidiaPublicaErro, "mudou depois do ok"):
            emitir(sha256="0" * 64)
        with self.assertRaisesRegex(MidiaPublicaErro, "fora do armazenamento"):
            emitir(storage_relpath="../../cfg/segredos.json")
        with patch("app.saida_midia.os.fsync", side_effect=OSError(28, "cheio")), self.assertRaisesRegex(MidiaPublicaErro, "espaço em disco"):
            emitir()
        with patch("app.saida_midia.os.replace", side_effect=OSError(5, "defeito")), self.assertRaisesRegex(MidiaPublicaErro, "espaço em disco"):
            emitir()
        self.assertEqual(self.na_saida(), [])

    def test_so_vai_para_a_saida_o_que_a_rede_busca(self) -> None:
        self.cfg = replace(self.cfg, media_public_url="", public_url="https://social.exemplo.com.br", host="social.exemplo.com.br")
        self.endereco = "https://social.exemplo.com.br"
        self.link("com-dominio")
        self.assertEqual(self.na_saida(), [], "com domínio, quem entrega é o painel")
        _, oid, _, _ = self.link("outra-rede")
        self.sql("UPDATE contas_sociais SET postiz_id = 'externo'")
        self.assertFalse(saida_midia.rede_busca_por_link(replace(self.cfg, media_public_url="https://midia.exemplo.com.br"), oid))


if __name__ == "__main__":
    unittest.main()
