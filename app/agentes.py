"""Chaves dos agentes de IA: uma por agente e por marca, guardada só como resumo.

A chave não é usuário nem sessão. Ela só vale na porta do agente (`app/porta_agente.py`)."""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.anuncios_meta import _invalidar_aprovacoes_campanha_conn
from app.auth import SessaoAtiva, registrar_auditoria
from app.config import AppConfig
from app.db import connect, utc_now_iso

PREFIXO_CHAVE = "sag_"
PREFIXO_ENVIO = "sae_"
_SEGREDO_RE = re.compile(r"(?:sag|sae)_[A-Za-z0-9_-]{43}")
_NOME_RE = re.compile(r"[^\W_](?:[\w .-]{0,38}[\w.])?")
PEDIDOS_POR_MINUTO = 60
MAX_BYTES_POR_DIA = 2 * 1024**3
ENVIO_VALE_SEGUNDOS = 15 * 60
MAX_REGRAS = 6000

SCHEMA = """
CREATE TABLE IF NOT EXISTS agentes_chaves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    nome TEXT NOT NULL,
    chave_sha256 TEXT NOT NULL UNIQUE,
    final TEXT NOT NULL,
    criado_por_username TEXT NOT NULL,
    criado_em TEXT NOT NULL,
    ultimo_uso_em TEXT,
    revogada_em TEXT,
    revogada_por_username TEXT NOT NULL DEFAULT '',
    minuto INTEGER NOT NULL DEFAULT 0,
    pedidos_no_minuto INTEGER NOT NULL DEFAULT 0,
    campanhas_antes INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_agentes_nome_ativo
    ON agentes_chaves(marca_id, nome COLLATE NOCASE) WHERE revogada_em IS NULL;

CREATE TABLE IF NOT EXISTS agentes_envios (
    codigo_sha256 TEXT PRIMARY KEY,
    chave_id INTEGER NOT NULL REFERENCES agentes_chaves(id) ON DELETE CASCADE,
    expira_em INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS agentes_regras (
    marca_id INTEGER PRIMARY KEY REFERENCES marcas(id) ON DELETE CASCADE,
    texto TEXT NOT NULL,
    atualizado_por_username TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS agentes_midias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chave_id INTEGER NOT NULL REFERENCES agentes_chaves(id) ON DELETE CASCADE,
    ativo_id INTEGER NOT NULL REFERENCES ativos_midia(id) ON DELETE CASCADE,
    tipo TEXT NOT NULL CHECK (tipo IN ('imagem', 'video')),
    bytes INTEGER NOT NULL,
    criado_em TEXT NOT NULL,
    UNIQUE (chave_id, ativo_id)
);

CREATE TABLE IF NOT EXISTS agentes_propostas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chave_id INTEGER NOT NULL REFERENCES agentes_chaves(id) ON DELETE CASCADE,
    tipo TEXT NOT NULL CHECK (tipo IN ('post', 'anuncio')),
    lote_id INTEGER UNIQUE REFERENCES lotes(id) ON DELETE CASCADE,
    campanha_id INTEGER UNIQUE REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    criado_em TEXT NOT NULL,
    CHECK ((tipo = 'post' AND lote_id IS NOT NULL AND campanha_id IS NULL)
        OR (tipo = 'anuncio' AND campanha_id IS NOT NULL AND lote_id IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_agentes_propostas_chave ON agentes_propostas(chave_id, id DESC);

CREATE TABLE IF NOT EXISTS agentes_pedidos (
    chave_id INTEGER NOT NULL REFERENCES agentes_chaves(id) ON DELETE CASCADE,
    resumo TEXT NOT NULL,
    proposta_id INTEGER NOT NULL REFERENCES agentes_propostas(id) ON DELETE CASCADE,
    versao INTEGER NOT NULL,
    criado_em TEXT NOT NULL,
    PRIMARY KEY (chave_id, resumo)
);

CREATE TABLE IF NOT EXISTS agentes_recados (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposta_id INTEGER NOT NULL REFERENCES agentes_propostas(id) ON DELETE CASCADE,
    versao INTEGER NOT NULL,
    texto TEXT NOT NULL,
    username TEXT NOT NULL,
    criado_em TEXT NOT NULL
);
"""


class AgenteErro(ValueError):
    """Dado inválido na tela Agentes."""


class LimiteDoDia(Exception):
    """A chave passou do que pode enviar em 24 horas."""


class LimiteDePedidos(Exception):
    """A chave passou do limite por minuto."""

    def __init__(self, espera: int):
        super().__init__(espera)
        self.espera = espera


@dataclass(frozen=True)
class Agente:
    """Quem está do outro lado da porta. Serve de autor para as funções de rascunho e não decide nada."""

    chave_id: int
    nome: str
    marca_id: int
    marca_slug: str
    marca_nome: str
    fuso: str
    so_envio: bool = False
    # Idioma das respostas para esta marca. Vazio segue o padrão da casa.
    idioma: str = ""

    usuario_id = None
    papel = "agente"
    pode_editar = True
    pode_importar = False
    pode_decidir = False
    pode_gerir_redes = False
    administrador = False

    @property
    def username(self) -> str:
        # Dois-pontos não cabe em nome de usuário: não há como confundir com uma pessoa.
        return f"agente:{self.nome}"

    @property
    def marca_ids(self) -> tuple[int, ...]:
        return (self.marca_id,)

    def tem_marca(self, marca_id: int) -> bool:
        return int(marca_id) == self.marca_id


def instalar(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if "campanhas_antes" not in {r["name"] for r in conn.execute("PRAGMA table_info(agentes_chaves)")}:
        conn.execute("ALTER TABLE agentes_chaves ADD COLUMN campanhas_antes INTEGER NOT NULL DEFAULT 0")


def _resumo(segredo: str) -> str:
    # O segredo tem 256 bits sorteados: um resumo simples basta, sem sal nem repetição.
    return hashlib.sha256(segredo.encode("ascii")).hexdigest()


def parece_de_agente(segredo: str) -> bool:
    return segredo.startswith((PREFIXO_CHAVE, PREFIXO_ENVIO))


def pode_administrar(sessao: SessaoAtiva | None) -> bool:
    if sessao is None:
        return False
    return bool(getattr(sessao, "administrador", sessao.pode_decidir))


def _marca_da_pessoa(conn: sqlite3.Connection, sessao: SessaoAtiva, slug: str) -> sqlite3.Row:
    if not pode_administrar(sessao):
        raise PermissionError("Só o administrador cuida dos agentes.")
    marca = conn.execute("SELECT * FROM marcas WHERE slug = ? AND ativa = 1", ((slug or "").strip(),)).fetchone()
    if not marca or not sessao.tem_marca(int(marca["id"])):
        raise AgenteErro("Escolha uma marca da lista.")
    return marca


def _chave_da_pessoa(conn: sqlite3.Connection, sessao: SessaoAtiva, chave_id: int) -> sqlite3.Row:
    if not pode_administrar(sessao):
        raise PermissionError("Só o administrador cuida dos agentes.")
    chave = conn.execute("SELECT * FROM agentes_chaves WHERE id = ?", (int(chave_id),)).fetchone()
    if not chave or not sessao.tem_marca(int(chave["marca_id"])):
        raise AgenteErro("Agente não encontrado.")
    if chave["revogada_em"]:
        raise AgenteErro("A chave deste agente já foi revogada. Crie outro agente.")
    return chave


def criar_chave(cfg: AppConfig, sessao: SessaoAtiva, *, marca_slug: str, nome: str, idioma: str = "") -> tuple[dict[str, Any], str]:
    """Devolve o agente e a chave. É a única vez em que ela aparece. `idioma` vale para a marca que ainda não tem um."""
    nome_limpo = " ".join((nome or "").split())
    if not 2 <= len(nome_limpo) <= 40 or not _NOME_RE.fullmatch(nome_limpo):
        raise AgenteErro("Dê um nome de 2 a 40 caracteres, com letras, números, espaço, ponto ou hífen.")
    chave = PREFIXO_CHAVE + secrets.token_urlsafe(32)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        marca = _marca_da_pessoa(conn, sessao, marca_slug)
        try:
            cur = conn.execute(
                # A última campanha que já existia: nada até ela pode ser deste agente, mesmo com o nome de um antigo.
                "INSERT INTO agentes_chaves (marca_id, nome, chave_sha256, final, criado_por_username, criado_em, campanhas_antes)"
                " VALUES (?, ?, ?, ?, ?, ?, (SELECT COALESCE(MAX(id), 0) FROM anuncios_campanhas))",
                (marca["id"], nome_limpo, _resumo(chave), chave[-4:], sessao.username, utc_now_iso()),
            )
        except sqlite3.IntegrityError as exc:
            raise AgenteErro(
                f"Já existe um agente “{nome_limpo}” em {marca['nome']}. Use outro nome ou troque a chave dele."
            ) from exc
        if idioma:
            conn.execute("UPDATE marcas SET idioma = ? WHERE id = ? AND idioma = ''", (idioma, marca["id"]))
        registrar_auditoria(
            conn, evento="agente_criado", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe=f"agente={nome_limpo}; marca={marca['slug']}",
        )
        return {"id": int(cur.lastrowid), "nome": nome_limpo, "marca": marca["nome"]}, chave


def trocar_chave(cfg: AppConfig, sessao: SessaoAtiva, chave_id: int) -> tuple[dict[str, Any], str]:
    """A chave antiga para na hora. O agente continua dono do que já propôs."""
    nova = PREFIXO_CHAVE + secrets.token_urlsafe(32)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        chave = _chave_da_pessoa(conn, sessao, chave_id)
        marca = conn.execute("SELECT nome FROM marcas WHERE id = ?", (chave["marca_id"],)).fetchone()
        conn.execute("UPDATE agentes_chaves SET chave_sha256 = ?, final = ? WHERE id = ?", (_resumo(nova), nova[-4:], chave["id"]))
        conn.execute("DELETE FROM agentes_envios WHERE chave_id = ?", (chave["id"],))
        registrar_auditoria(
            conn, evento="agente_chave_trocada", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe=f"agente={chave['nome']}",
        )
        return {"id": int(chave["id"]), "nome": chave["nome"], "marca": marca["nome"]}, nova


def revogar_chave(cfg: AppConfig, sessao: SessaoAtiva, chave_id: int) -> str:
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        chave = _chave_da_pessoa(conn, sessao, chave_id)
        conn.execute(
            "UPDATE agentes_chaves SET revogada_em = ?, revogada_por_username = ? WHERE id = ?",
            (utc_now_iso(), sessao.username, chave["id"]),
        )
        conn.execute("DELETE FROM agentes_envios WHERE chave_id = ?", (chave["id"],))
        registrar_auditoria(
            conn, evento="agente_revogado", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe=f"agente={chave['nome']}",
        )
        return str(chave["nome"])


def salvar_regras(cfg: AppConfig, sessao: SessaoAtiva, *, marca_slug: str, texto: str) -> str:
    limpo = (texto or "").replace("\r\n", "\n").strip()
    if len(limpo) > MAX_REGRAS:
        raise AgenteErro(f"As regras têm {len(limpo)} caracteres. O limite é {MAX_REGRAS}.")
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        marca = _marca_da_pessoa(conn, sessao, marca_slug)
        conn.execute(
            "INSERT INTO agentes_regras (marca_id, texto, atualizado_por_username, atualizado_em) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(marca_id) DO UPDATE SET texto = excluded.texto,"
            " atualizado_por_username = excluded.atualizado_por_username, atualizado_em = excluded.atualizado_em",
            (marca["id"], limpo, sessao.username, utc_now_iso()),
        )
        registrar_auditoria(
            conn, evento="agente_regras_salvas", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe=f"marca={marca['slug']}; caracteres={len(limpo)}",
        )
        return str(marca["nome"])


def ler_regras(conn: sqlite3.Connection, marca_id: int) -> str:
    row = conn.execute("SELECT texto FROM agentes_regras WHERE marca_id = ?", (int(marca_id),)).fetchone()
    return str(row["texto"]) if row else ""


def conferir_cota_do_dia(conn: sqlite3.Connection, chave_id: int, novos_bytes: int) -> None:
    ontem = dt.datetime.fromtimestamp(time.time() - 86400, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    usados = conn.execute(
        "SELECT COALESCE(SUM(bytes), 0) FROM agentes_midias WHERE chave_id = ? AND criado_em > ?", (int(chave_id), ontem)
    ).fetchone()[0]
    if int(usados) + novos_bytes > MAX_BYTES_POR_DIA:
        raise LimiteDoDia


def _conferir_minuto(chave: sqlite3.Row, agora: int) -> int:
    """Quantos pedidos a chave já fez neste minuto. Levanta se chegou ao limite."""
    usados = int(chave["pedidos_no_minuto"]) if int(chave["minuto"]) == agora // 60 else 0
    if usados >= PEDIDOS_POR_MINUTO:
        raise LimiteDePedidos(60 - agora % 60)
    return usados


def pode_enviar(cfg: AppConfig, segredo: str, tamanho: int | None, *, clock: Callable[[], float] = time.time) -> bool:
    """Decide, antes de ler o corpo, se aceita um arquivo grande. Levanta se a chave vale mas passou de um limite."""
    if not _SEGREDO_RE.fullmatch(segredo or ""):
        return False
    with connect(cfg.db_path) as conn:
        chave = conn.execute(
            """SELECT c.id, c.minuto, c.pedidos_no_minuto FROM agentes_chaves c JOIN marcas m ON m.id = c.marca_id AND m.ativa = 1
                WHERE c.revogada_em IS NULL AND (c.chave_sha256 = :r
                   OR c.id = (SELECT chave_id FROM agentes_envios WHERE codigo_sha256 = :r AND expira_em > :agora))""",
            {"r": _resumo(segredo), "agora": int(clock())},
        ).fetchone()
        if chave is None:
            return False
        _conferir_minuto(chave, int(clock()))
        conferir_cota_do_dia(conn, chave["id"], tamanho or 1)
    return True


def idioma_da_chave(cfg: AppConfig, segredo: str) -> str:
    """O idioma da marca dona da chave, para explicar uma recusa dada antes de reconhecer o agente."""
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """SELECT m.idioma FROM agentes_chaves c JOIN marcas m ON m.id = c.marca_id
                WHERE c.chave_sha256 = :r OR c.id = (SELECT chave_id FROM agentes_envios WHERE codigo_sha256 = :r)""",
            {"r": _resumo(segredo)},
        ).fetchone()
    return str(row["idioma"]) if row else ""


def reconhecer(cfg: AppConfig, segredo: str, *, clock: Callable[[], float] = time.time) -> Agente | None:
    """Confere a chave ou o código de envio, conta o pedido e anota o último uso."""
    if not _SEGREDO_RE.fullmatch(segredo or ""):
        return None
    agora = int(clock())
    so_envio = segredo.startswith(PREFIXO_ENVIO)
    if so_envio:
        filtro = "c.id = (SELECT e.chave_id FROM agentes_envios e WHERE e.codigo_sha256 = ? AND e.expira_em > ?)"
        params: tuple[Any, ...] = (_resumo(segredo), agora)
    else:
        filtro, params = "c.chave_sha256 = ?", (_resumo(segredo),)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""SELECT c.*, m.slug, m.nome AS marca_nome, m.fuso_horario, m.idioma
                  FROM agentes_chaves c JOIN marcas m ON m.id = c.marca_id AND m.ativa = 1
                 WHERE c.revogada_em IS NULL AND {filtro}""",
            params,
        ).fetchone()
        if not row:
            return None
        usados = _conferir_minuto(row, agora)
        conn.execute(
            "UPDATE agentes_chaves SET minuto = ?, pedidos_no_minuto = ?, ultimo_uso_em = ? WHERE id = ?",
            (agora // 60, usados + 1, utc_now_iso(), row["id"]),
        )
    return Agente(
        chave_id=int(row["id"]),
        nome=str(row["nome"]),
        marca_id=int(row["marca_id"]),
        marca_slug=str(row["slug"]),
        marca_nome=str(row["marca_nome"]),
        fuso=str(row["fuso_horario"] or "America/Sao_Paulo"),
        so_envio=so_envio,
        idioma=str(row["idioma"] or ""),
    )


def abrir_envio(cfg: AppConfig, agente: Agente, *, clock: Callable[[], float] = time.time) -> str:
    """Código curto que só serve para enviar arquivo. O modelo o vê; a chave, não."""
    codigo = PREFIXO_ENVIO + secrets.token_urlsafe(32)
    agora = int(clock())
    with connect(cfg.db_path) as conn:
        conn.execute("DELETE FROM agentes_envios WHERE expira_em <= ?", (agora,))
        conn.execute(
            "INSERT INTO agentes_envios (codigo_sha256, chave_id, expira_em) VALUES (?, ?, ?)",
            (_resumo(codigo), agente.chave_id, agora + ENVIO_VALE_SEGUNDOS),
        )
    return codigo


def listar_agentes(cfg: AppConfig, sessao: SessaoAtiva) -> list[dict[str, Any]]:
    if not pode_administrar(sessao) or not sessao.marca_ids:
        return []
    marcas = ",".join("?" for _ in sessao.marca_ids)
    with connect(cfg.db_path) as conn:
        return [
            dict(r)
            for r in conn.execute(
                f"""SELECT c.id, c.nome, c.final, c.criado_em, c.ultimo_uso_em, c.revogada_em, m.nome AS marca_nome,
                           (SELECT COUNT(*) FROM agentes_propostas p WHERE p.chave_id = c.id) AS propostas
                      FROM agentes_chaves c JOIN marcas m ON m.id = c.marca_id
                     WHERE c.marca_id IN ({marcas})
                     ORDER BY c.revogada_em IS NOT NULL, m.nome COLLATE NOCASE, c.nome COLLATE NOCASE""",
                sessao.marca_ids,
            )
        ]


def nomes_por_origem(cfg: AppConfig) -> dict[tuple[str, int], tuple[str, int]]:
    """(tipo, id do lote ou da campanha) -> (nome do agente, id da proposta), para o selo nas telas."""
    with connect(cfg.db_path) as conn:
        return {
            (r["tipo"], int(r["lote_id"] or r["campanha_id"])): (str(r["nome"]), int(r["id"]))
            for r in conn.execute(
                "SELECT p.id, p.tipo, p.lote_id, p.campanha_id, c.nome"
                "  FROM agentes_propostas p JOIN agentes_chaves c ON c.id = p.chave_id"
            )
        }


def recados(cfg: AppConfig, proposta_id: int) -> list[dict[str, Any]]:
    with connect(cfg.db_path) as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT versao, texto, criado_em FROM agentes_recados WHERE proposta_id = ? ORDER BY id DESC LIMIT 10", (int(proposta_id),)
            )
        ]


def deixar_recado(cfg: AppConfig, sessao: SessaoAtiva, *, proposta_id: int, texto: str) -> int:
    """Pedido de ajuste num anúncio de agente. O post já tem o botão “Pedir ajuste” do lote."""
    limpo = (texto or "").replace("\r\n", "\n").strip()
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        linha = conn.execute(
            """SELECT c.id, c.marca_id, c.status, c.meta_campaign_id, r.numero FROM agentes_propostas p
                 JOIN anuncios_campanhas c ON c.id = p.campanha_id
                 JOIN anuncios_revisoes r ON r.id = c.revisao_atual_id
                 JOIN marcas m ON m.id = c.marca_id AND m.ativa = 1
                WHERE p.id = ?""",
            (int(proposta_id),),
        ).fetchone()
        if not linha or not sessao.tem_marca(int(linha["marca_id"])):
            raise LookupError("Proposta não encontrada.")
        if not sessao.pode_decidir:
            raise PermissionError("Só quem aprova pede ajuste.")
        if not 3 <= len(limpo) <= 2000:
            raise AgenteErro("Escreva o que precisa mudar, em até 2000 caracteres.")
        if linha["meta_campaign_id"] or linha["status"] != "rascunho":
            raise AgenteErro("Este anúncio já foi para a Meta e o agente não mexe mais nele.")
        # Pedir ajuste retira o ok, como acontece no post.
        _invalidar_aprovacoes_campanha_conn(
            conn, campanha_id=int(linha["id"]), agora=utc_now_iso(), motivo="ajuste_pedido_ao_agente"
        )
        conn.execute(
            "INSERT INTO agentes_recados (proposta_id, versao, texto, username, criado_em) VALUES (?, ?, ?, ?, ?)",
            (int(proposta_id), int(linha["numero"]), limpo, sessao.username, utc_now_iso()),
        )
        return int(linha["id"])
