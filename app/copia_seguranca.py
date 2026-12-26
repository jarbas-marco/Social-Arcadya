"""Cópia de segurança num arquivo só, feita com o painel ligado, e restauração num volume vazio.

Sem senha, o arquivo é um .tar comum. Com senha, o mesmo .tar vai cifrado em blocos (AES-256-GCM, chave por
scrypt); cada bloco carrega a posição e o último é marcado, então trocar, cortar ou emendar é percebido.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import AppConfig
from app.db import connect, init_db

MARCA = b"SOCIAL-COPIA-1\n"
BLOCO = 1024 * 1024
SELO = 16
SENHA_MINIMA = 10
SCRYPT = {"n": 2**16, "r": 8, "p": 1}
RESUMO = "resumo.json"
BANCO = "banco/social.sqlite3"
MOTIVO_ORDEM = "restaurada_de_copia"


class CopiaErro(RuntimeError):
    """Problema na cópia ou na restauração, dito para quem está no terminal."""


# --- Cifra em blocos ---


def _chave(senha: str, sal: bytes) -> bytes:
    return hashlib.scrypt(senha.encode("utf-8"), salt=sal, dklen=32, maxmem=256 * 1024 * 1024, **SCRYPT)


def _nonce(prefixo: bytes, numero: int, ultimo: bool) -> bytes:
    return prefixo + struct.pack(">IB", numero, ultimo)


class _Cifrador(io.RawIOBase):
    def __init__(self, destino: BinaryIO, senha: str) -> None:
        sal, self._prefixo = os.urandom(16), os.urandom(7)
        self._aes, self._cabecalho = AESGCM(_chave(senha, sal)), MARCA + sal + self._prefixo
        self._destino, self._resto, self._numero = destino, bytearray(), 0
        destino.write(self._cabecalho)

    def writable(self) -> bool:
        return True

    def write(self, dados) -> int:
        self._resto += dados
        while len(self._resto) > BLOCO:
            self._selar(bytes(self._resto[:BLOCO]), False)
            del self._resto[:BLOCO]
        return len(dados)

    def _selar(self, bloco: bytes, ultimo: bool) -> None:
        self._destino.write(self._aes.encrypt(_nonce(self._prefixo, self._numero, ultimo), bloco, self._cabecalho))
        self._numero += 1

    def concluir(self) -> None:
        self._selar(bytes(self._resto), True)
        self._resto.clear()


class _Decifrador(io.RawIOBase):
    def __init__(self, origem: BinaryIO, senha: str) -> None:
        resto = _ler_exato(origem, 16 + 7)
        sal, self._prefixo = resto[:16], resto[16:]
        self._aes, self._cabecalho = AESGCM(_chave(senha, sal)), MARCA + resto
        self._origem, self._numero, self._pronto = origem, 0, b""
        self._proximo = _ler_ate(origem, BLOCO + SELO)

    def readable(self) -> bool:
        return True

    def readinto(self, destino) -> int:
        while not self._pronto and self._proximo:
            atual, self._proximo = self._proximo, _ler_ate(self._origem, BLOCO + SELO)
            try:
                self._pronto = self._aes.decrypt(
                    _nonce(self._prefixo, self._numero, not self._proximo), atual, self._cabecalho
                )
            except InvalidTag:
                raise CopiaErro(
                    "A senha não abre esta cópia. Nada foi restaurado." if self._numero == 0 else "A cópia está cortada ou foi alterada. Nada foi restaurado."
                ) from None
            self._numero += 1
        n = min(len(destino), len(self._pronto))
        destino[:n], self._pronto = self._pronto[:n], self._pronto[n:]
        return n


def _ler_ate(origem: BinaryIO, tamanho: int) -> bytes:
    partes, falta = [], tamanho
    while falta:
        parte = origem.read(falta)
        if not parte:
            break
        partes.append(parte)
        falta -= len(parte)
    return b"".join(partes)


def _ler_exato(origem: BinaryIO, tamanho: int) -> bytes:
    dados = _ler_ate(origem, tamanho)
    if len(dados) != tamanho:
        raise CopiaErro("O arquivo está cortado ou não é uma cópia do Social.")
    return dados


# --- Criar ---


def _raizes(cfg: AppConfig) -> dict[str, Path]:
    return {"config": cfg.config_dir, "apps": cfg.apps_dir, "midia": cfg.media_dir}


def _arquivos(raiz: Path) -> Iterator[Path]:
    """Só arquivo comum. O que começa com ponto é trava ou gravação pela metade."""
    for caminho in sorted(raiz.rglob("*")):
        partes = caminho.relative_to(raiz).parts
        if any(p.startswith(".") for p in partes) or caminho.is_symlink() or not caminho.is_file():
            continue
        yield caminho


def _foto_do_banco(cfg: AppConfig, pasta: Path) -> Path:
    foto = pasta / "social.sqlite3"
    origem = sqlite3.connect(cfg.db_path, timeout=30)
    destino = sqlite3.connect(foto)
    try:
        origem.backup(destino)
        destino.execute("PRAGMA journal_mode = DELETE")
        if destino.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise CopiaErro("O banco não passou na conferência. A cópia não foi feita.")
    finally:
        destino.close()
        origem.close()
    os.chmod(foto, 0o600)
    return foto


def _midias_citadas(foto: Path) -> set[str]:
    conn = sqlite3.connect(foto)
    try:
        citadas = {r[0] for t in ("ativos_midia", "anuncios_midias") for r in conn.execute(f"SELECT rel_path FROM {t}")}
        for (bruto,) in conn.execute("SELECT arquivos_json FROM lote_pecas"):
            citadas |= {str(a.get("storage_relpath") or "") for a in json.loads(bruto or "[]")}
    finally:
        conn.close()
    return citadas - {""}


def _validar_senha(senha: str) -> None:
    if senha and len(senha) < SENHA_MINIMA:
        raise CopiaErro(f"A senha da cópia precisa de pelo menos {SENHA_MINIMA} caracteres.")


def criar_copia(cfg: AppConfig, saida: BinaryIO, *, senha: str = "") -> dict[str, Any]:
    """Banco primeiro, depois configuração e mídia: tudo o que o banco cita já está gravado quando é copiado."""
    _validar_senha(senha)
    if not cfg.db_path.is_file():
        raise CopiaErro("Ainda não há nada para copiar: o painel não foi iniciado neste volume.")
    destino = _Cifrador(saida, senha) if senha else saida
    itens: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(dir=cfg.state_dir, prefix=".copia-") as tmp:
        foto = _foto_do_banco(cfg, Path(tmp))
        citadas = _midias_citadas(foto)
        fontes = [(BANCO, foto)]
        for nome, raiz in _raizes(cfg).items():
            if raiz.is_dir():
                fontes += [(f"{nome}/{c.relative_to(raiz).as_posix()}", c) for c in _arquivos(raiz)]
        with tarfile.open(fileobj=destino, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for nome, caminho in fontes:
                try:
                    arquivo = caminho.open("rb")
                except FileNotFoundError:
                    continue  # apagado entre a lista e a leitura
                with arquivo:
                    tamanho = os.fstat(arquivo.fileno()).st_size
                    leitor = _LeitorComSoma(arquivo, tamanho)
                    tar.addfile(_membro(nome, tamanho), leitor)
                itens[nome] = {"sha256": leitor.soma.hexdigest(), "bytes": tamanho}
            resumo = {
                "formato": 1,
                "feita_em": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "arquivos": itens,
            }
            dados = json.dumps(resumo, ensure_ascii=False, sort_keys=True).encode("utf-8")
            tar.addfile(_membro(RESUMO, len(dados)), io.BytesIO(dados))
    if senha:
        destino.concluir()
    saida.flush()
    return {
        "arquivos": len(itens),
        "bytes": sum(i["bytes"] for i in itens.values()),
        "com_senha": bool(senha),
        "midias_ausentes": sorted(citadas - {n.removeprefix("midia/") for n in itens}),
    }


def _membro(nome: str, tamanho: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(nome)
    info.size, info.mode = tamanho, 0o600
    return info


class _LeitorComSoma:
    def __init__(self, arquivo: BinaryIO, tamanho: int) -> None:
        self._arquivo, self._falta, self.soma = arquivo, tamanho, hashlib.sha256()

    def read(self, tamanho: int = -1) -> bytes:
        dados = self._arquivo.read(self._falta if tamanho < 0 else min(tamanho, self._falta))
        self._falta -= len(dados)
        self.soma.update(dados)
        return dados


# --- Restaurar ---


def _destino_do_membro(cfg: AppConfig, nome: str) -> Path:
    partes = PurePosixPath(nome).parts
    if nome == BANCO:
        return cfg.db_path
    raiz = _raizes(cfg).get(partes[0]) if len(partes) > 1 else None
    if raiz is None or "/".join(partes) != nome or any(p.startswith(".") for p in partes) or "\\" in nome:
        raise CopiaErro("A cópia tem um arquivo fora do lugar. Nada foi restaurado.")
    return raiz.joinpath(*partes[1:])


def _volume_vazio(cfg: AppConfig) -> bool:
    if cfg.db_path.exists() or (cfg.config_dir / "segredos.json").exists():
        return False
    return not any(raiz.is_dir() and any(_arquivos(raiz)) for raiz in _raizes(cfg).values())


def restaurar_copia(cfg: AppConfig, entrada: BinaryIO, *, senha: str = "") -> dict[str, Any]:
    """Confere tudo antes de pôr no lugar. Só aceita volume vazio: nunca escreve por cima de dado seu."""
    if not _volume_vazio(cfg):
        raise CopiaErro("Este volume já tem dados. A restauração só funciona num volume vazio, para não apagar nada.")
    inicio = _ler_exato(entrada, len(MARCA))
    if inicio == MARCA:
        if not senha:
            raise CopiaErro("Esta cópia tem senha. Rode de novo e informe a senha.")
        fonte: BinaryIO = _Decifrador(entrada, senha)
    else:
        fonte = _ComInicio(inicio, entrada)
    cfg.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(cfg.config_dir, 0o700)
    cfg.ensure_dirs()
    with tempfile.TemporaryDirectory(dir=cfg.state_dir, prefix=".restaurar-") as tmp:
        pasta = Path(tmp)
        somas, resumo = _extrair(cfg, fonte, pasta)
        esperado = {n: i.get("sha256") for n, i in resumo["arquivos"].items() if isinstance(i, dict)}
        if somas != esperado or BANCO not in somas or "config/segredos.json" not in somas:
            raise CopiaErro("A cópia está incompleta ou foi alterada. Nada foi restaurado.")
        _conferir_banco(pasta / BANCO)
        # O banco vai por último: sem ele, uma queda no meio ainda parece volume pela metade, nunca pronto.
        for nome in sorted(somas, key=lambda n: n == BANCO):
            destino = _destino_do_membro(cfg, nome)
            destino.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(pasta / nome, destino)
    init_db(cfg.db_path)
    return {"arquivos": len(somas), "feita_em": str(resumo.get("feita_em") or ""), **_segurar_pendencias(cfg)}


def _extrair(cfg: AppConfig, fonte: BinaryIO, pasta: Path) -> tuple[dict[str, str], dict[str, Any]]:
    somas: dict[str, str] = {}
    resumo: Any = None
    try:
        with tarfile.open(fileobj=fonte, mode="r|") as tar:
            for membro in tar:
                if not membro.isreg() or membro.name in somas or resumo is not None:
                    raise CopiaErro("A cópia tem um item inesperado. Nada foi restaurado.")
                conteudo = tar.extractfile(membro)
                assert conteudo is not None
                if membro.name == RESUMO:
                    resumo = json.loads(conteudo.read(64 * 1024 * 1024))
                    continue
                _destino_do_membro(cfg, membro.name)
                alvo = pasta / membro.name
                alvo.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                soma = hashlib.sha256()
                with os.fdopen(os.open(alvo, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as saida:
                    while bloco := conteudo.read(BLOCO):
                        soma.update(bloco)
                        saida.write(bloco)
                somas[membro.name] = soma.hexdigest()
        while fonte.read(BLOCO):  # confere o selo até o fim
            pass
    except (tarfile.TarError, ValueError, EOFError, FileExistsError, NotADirectoryError) as exc:
        raise CopiaErro("O arquivo está cortado ou não é uma cópia do Social. Nada foi restaurado.") from exc
    if not isinstance(resumo, dict) or resumo.get("formato") != 1 or not isinstance(resumo.get("arquivos"), dict):
        raise CopiaErro("A cópia está cortada: falta o resumo do fim. Nada foi restaurado.")
    return somas, resumo


def _conferir_banco(caminho: Path) -> None:
    try:
        conn = sqlite3.connect(f"file:{caminho}?mode=ro", uri=True)
        try:
            certo = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            conn.execute("SELECT 1 FROM usuarios LIMIT 1")
        finally:
            conn.close()
    except sqlite3.Error:
        certo = False
    if not certo:
        raise CopiaErro("O banco desta cópia não passou na conferência. Nada foi restaurado.")


def _segurar_pendencias(cfg: AppConfig) -> dict[str, int]:
    """O que saiu depois da cópia o banco não sabe. Por isso nada pendente volta a andar sem a pessoa."""
    agora = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ordens = conn.execute(
            """
            SELECT id, status FROM ordens_envio
             WHERE status = 'intencao' OR (status = 'aceita' AND postiz_post_id LIKE 'meta-agendada:%')
            """
        ).fetchall()
        for ordem in ordens:
            conn.execute(
                "UPDATE ordens_envio SET status = 'atrasado_decisao', postiz_post_id = NULL, detalhe = ?, "
                "atualizado_em = ? WHERE id = ?",
                (MOTIVO_ORDEM, agora, ordem["id"]),
            )
            conn.execute(
                "INSERT INTO auditoria_ordens (ordem_id, quando, evento, status_anterior, status_novo, username, detalhe)"
                " VALUES (?, ?, 'restaurada_aguardando_decisao', ?, 'atrasado_decisao', 'restauracao', ?)",
                (ordem["id"], agora, ordem["status"], MOTIVO_ORDEM),
            )
        # Estes estavam saindo durante a cópia: podem ter ido ao ar. Só se confere, nunca se reenvia.
        no_meio = conn.execute("SELECT id FROM ordens_envio WHERE status = 'reservada'").fetchall()
        for ordem in no_meio:
            conn.execute(
                # Contêiner vazio quer dizer “nenhum pedido partiu”. Aqui ninguém sabe: o envio seguiu depois da cópia.
                "UPDATE ordens_envio SET status = 'incerta', detalhe = 'envio_interrompido', atualizado_em = ?, "
                "conteiner_id = NULLIF(conteiner_id, '') WHERE id = ?",
                (agora, ordem["id"]),
            )
            conn.execute(
                "INSERT INTO auditoria_ordens (ordem_id, quando, evento, status_anterior, status_novo, username, detalhe)"
                " VALUES (?, ?, 'envio_interrompido', 'reservada', 'incerta', 'restauracao', ?)",
                (ordem["id"], agora, MOTIVO_ORDEM),
            )
        anuncios = 0
        for tabela in ("anuncios_aprovacoes", "ads_canais_aprovacoes"):
            anuncios += conn.execute(
                f"UPDATE {tabela} SET invalidada_em = ?, invalidada_motivo = ? "
                "WHERE consumida_em IS NULL AND invalidada_em IS NULL",
                (agora, MOTIVO_ORDEM),
            ).rowcount
        sessoes = conn.execute(
            "UPDATE sessoes SET revogada_em = ?, rotacionada_ate = NULL WHERE revogada_em IS NULL",
            (int(dt.datetime.now().timestamp()),),
        ).rowcount
        conn.execute("UPDATE sessoes SET rotacionada_ate = NULL WHERE rotacionada_ate IS NOT NULL")
        conn.execute("UPDATE midia_tokens SET revogado_em = expira_em WHERE revogado_em IS NULL")
        conn.execute("UPDATE aprovacao_links_externos SET revogado_em = ? WHERE revogado_em IS NULL", (agora,))
        conn.execute("DELETE FROM agentes_envios")
    return {"posts_para_decidir": len(ordens) + len(no_meio), "oks_de_anuncio_a_refazer": anuncios, "sessoes_encerradas": sessoes}


class _ComInicio(io.RawIOBase):
    def __init__(self, inicio: bytes, resto: BinaryIO) -> None:
        self._inicio, self._resto = inicio, resto

    def readable(self) -> bool:
        return True

    def readinto(self, destino) -> int:
        dados = self._inicio[: len(destino)] or self._resto.read(len(destino))
        self._inicio = self._inicio[len(destino):]
        destino[: len(dados)] = dados
        return len(dados)
