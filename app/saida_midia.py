"""Pasta de saída: cópias do que a rede vai buscar nos próximos minutos. É tudo o que a porta de mídia enxerga.

Pôr aqui é liberar; apagar daqui é revogar. Só é usada quando a mídia tem endereço próprio.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Iterable

from app.config import AppConfig
from app.db import connect
from app.lotes import PECA_APROVADA_SQL, SEM_DIREITO_SQL
from app.porta_midia import tipo_da_midia

NOME_RE = re.compile(r"([0-9a-f]{32})\.([0-9]{1,12})\.[0-9a-f]{64}")
SEM_REGISTRO_SEGUNDOS = 120
RASCUNHO_SEGUNDOS = 3600
BLOCO = 1024 * 1024
SEM_ESPACO = "Não consegui preparar o arquivo para a rede buscar. Confira o espaço em disco."

# O link só vale enquanto tudo isto continua verdade. Exige os apelidos da consulta abaixo.
_LINK_VALE_SQL = f"""
    o.status IN ('reservada', 'aceita', 'incerta') AND {PECA_APROVADA_SQL}
    AND r.id = o.revisao_id AND l.revisao_atual_id = r.id
    AND c.ativa = 1 AND c.desconectada = 0 AND c.modo = 'automatico' AND m.ativa = 1
    AND NOT EXISTS (
        SELECT 1 FROM json_each(p.arquivos_json) a JOIN ativos_midia d ON d.marca_id = o.marca_id
           AND d.sha256 IN (json_extract(a.value, '$.sha256'), json_extract(a.value, '$.cortada_de'))
         WHERE {SEM_DIREITO_SQL})
    AND EXISTS (
        SELECT 1 FROM usuarios u JOIN usuario_marcas um ON um.usuario_id = u.id AND um.marca_id = o.marca_id
         WHERE u.id = o.autorizado_por_usuario_id AND u.ativo = 1 AND u.papel = 'aprovador')
"""
_DE_ONDE_SQL = """
    FROM midia_tokens mt
    JOIN ordens_envio o ON o.id = mt.ordem_id
    JOIN lote_revisoes r ON r.id = mt.revisao_id
    JOIN lote_pecas p ON p.id = o.peca_id AND p.revisao_id = r.id
    JOIN lotes l ON l.id = r.lote_id
    JOIN contas_sociais c ON c.id = o.conta_id
    JOIN marcas m ON m.id = o.marca_id
"""


class SaidaErro(RuntimeError):
    """O arquivo não pôde ir para a pasta de saída."""


def link_vale(conn: sqlite3.Connection, token_id: str) -> bool:
    return conn.execute(
        f"SELECT 1 {_DE_ONDE_SQL} WHERE mt.token_id = ? AND mt.revogado_em IS NULL AND {_LINK_VALE_SQL}", (token_id,)
    ).fetchone() is not None


def rede_busca_por_link(cfg: AppConfig, ordem_id: int, conn: sqlite3.Connection | None = None) -> bool:
    """Só o conector próprio do Instagram manda a rede buscar. Para as outras, o arquivo vai pelo publicador."""
    if not cfg.media_public_url:
        return False
    pergunta = "SELECT 1 FROM ordens_envio o JOIN contas_sociais c ON c.id = o.conta_id WHERE o.id = ? AND c.postiz_id LIKE 'meta-ig:%'"
    if conn is not None:
        return conn.execute(pergunta, (ordem_id,)).fetchone() is not None
    with connect(cfg.db_path) as propria:
        return propria.execute(pergunta, (ordem_id,)).fetchone() is not None


def preparar_copia(cfg: AppConfig, storage_relpath: str, sha256: str) -> Path:
    """A parte demorada, fora da trava do banco. O nome com ponto não é um link: a porta nunca o entrega."""
    raiz, pasta = cfg.media_dir.resolve(), cfg.saida_midia_dir
    origem = (raiz / storage_relpath).resolve()
    if not origem.is_relative_to(raiz) or not origem.is_file():
        raise SaidaErro("Arquivo de mídia ausente ou fora do armazenamento privado.")
    rascunho: Path | None = None
    try:
        fd, nome = tempfile.mkstemp(dir=pasta, prefix=".rascunho-")
        rascunho = Path(nome)
        soma = hashlib.sha256()
        with os.fdopen(fd, "wb") as destino, origem.open("rb") as fonte:
            os.fchmod(destino.fileno(), 0o600)
            inicio = b""
            while bloco := fonte.read(BLOCO):
                inicio = inicio or bloco[:12]
                soma.update(bloco)
                destino.write(bloco)
            destino.flush()
            os.fsync(destino.fileno())
        if soma.hexdigest() != sha256:
            raise SaidaErro("O arquivo mudou depois do ok. Nada foi liberado para a rede.")
        if tipo_da_midia(inicio) is None:
            raise SaidaErro("O arquivo não é uma foto nem um vídeo que a rede aceite.")
        return rascunho
    except OSError as exc:
        if rascunho:
            rascunho.unlink(missing_ok=True)
        raise SaidaErro(SEM_ESPACO) from exc
    except SaidaErro:
        rascunho.unlink(missing_ok=True)
        raise


def liberar(cfg: AppConfig, conn: sqlite3.Connection, rascunho: Path, *, token_id: str, nome: str) -> None:
    """Chamar com a transação de escrita aberta. Quem revoga também precisa dela, então nunca se cruzam:
    ou a revogação já está no banco e nada sai, ou o arquivo já está na pasta e ela o apaga."""
    if not link_vale(conn, token_id):
        raise SaidaErro("O ok deste post caiu antes do envio. Nada foi liberado para a rede.")
    try:
        os.replace(rascunho, cfg.saida_midia_dir / nome)
    except OSError as exc:
        raise SaidaErro(SEM_ESPACO) from exc


def por_prova(cfg: AppConfig, nome: str, dados: bytes) -> None:
    """Arquivo do botão de teste: não é de post nenhum e quem o põe apaga em seguida."""
    fd, rascunho = tempfile.mkstemp(dir=cfg.saida_midia_dir, prefix=".rascunho-")
    with os.fdopen(fd, "wb") as destino:
        destino.write(dados)
    os.replace(rascunho, cfg.saida_midia_dir / nome)


def _nomes(pasta: Path) -> list[str]:
    try:
        return os.listdir(pasta)
    except FileNotFoundError:
        return []


def _apagar(pasta: Path, nome: str) -> bool:
    try:
        (pasta / nome).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        # Não desfaz a revogação no banco por causa do disco; a próxima arrumação tenta de novo.
        print(f"Saída de mídia: não consegui apagar um arquivo ({type(exc).__name__})", file=sys.stderr, flush=True)
        return False


def apagar(cfg: AppConfig, token_ids: Iterable[str]) -> int:
    alvos = set(token_ids)
    pasta = cfg.saida_midia_dir
    return sum(_apagar(pasta, nome) for nome in _nomes(pasta) if nome.partition(".")[0] in alvos) if alvos else 0


def recolher_links_sem_ok(cfg: AppConfig, *, clock: Callable[[], float] = time.time) -> int:
    """Revoga os links cujo ok, versão, conta, marca, autor ou direito de uso deixou de valer. Barato: quase sempre não há link vivo."""
    from app.midia_publica import revogar_tokens_ordem

    with connect(cfg.db_path) as conn:
        caidas = conn.execute(
            f"""
            SELECT DISTINCT ordem_id FROM midia_tokens
             WHERE revogado_em IS NULL
               AND token_id NOT IN (SELECT mt.token_id {_DE_ONDE_SQL} WHERE mt.revogado_em IS NULL AND {_LINK_VALE_SQL})
            """
        ).fetchall()
        return sum(
            revogar_tokens_ordem(cfg, int(r["ordem_id"]), motivo="ok_conta_ou_acesso_caiu", clock=clock, conn=conn)
            for r in caidas
        )


def arrumar_saida(cfg: AppConfig, *, clock: Callable[[], float] = time.time) -> int:
    """Deixa na pasta só o que ainda vale. Roda na subida e a cada ciclo do trabalhador."""
    recolher_links_sem_ok(cfg, clock=clock)
    pasta, agora = cfg.saida_midia_dir, clock()
    nomes = _nomes(pasta)
    if not nomes:
        return 0
    with connect(cfg.db_path) as conn:
        situacao = {
            str(r["token_id"]): r["revogado_em"] is None for r in conn.execute(
                "SELECT token_id, revogado_em FROM midia_tokens WHERE expira_em >= ?", (int(agora),))
        }
    apagados = 0
    for nome in nomes:
        achado = NOME_RE.fullmatch(nome)
        try:
            idade = agora - (pasta / nome).stat().st_mtime
        except OSError:
            continue
        if achado is None:
            sobra = idade > RASCUNHO_SEGUNDOS or not nome.startswith(".rascunho-")
        elif int(achado.group(2)) < agora:
            sobra = True
        else:
            # Sem registro pode ser um link sendo gravado agora; passou de 2 minutos, é sobra.
            sobra = not situacao.get(achado.group(1), idade <= SEM_REGISTRO_SEGUNDOS)
        apagados += sobra and _apagar(pasta, nome)
    return apagados
