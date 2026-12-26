"""Gestão de marcas: cadastro, validação de fuso IANA e consultas."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import idioma as idiomas
from app.db import connect, utc_now_iso

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class MarcaErro(ValueError):
    """Erro de validação ou operação de marca."""


def validar_slug(slug: str) -> str:
    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug.strip()):
        raise MarcaErro(
            "O identificador da marca aceita letras minúsculas sem acento, números e hífen, como cafe-aurora."
        )
    return slug.strip()


def slug_do_nome(nome: str) -> str:
    """“Doce da Ana” vira “doce-da-ana”."""
    sem_acento = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento)[:63].strip("-")


def validar_fuso(fuso_horario: str) -> str:
    if not isinstance(fuso_horario, str) or not fuso_horario.strip():
        raise MarcaErro("Fuso horário IANA obrigatório.")
    fuso = fuso_horario.strip()
    try:
        ZoneInfo(fuso)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise MarcaErro(f"Fuso horário IANA inválido: {fuso}") from exc
    return fuso


def criar_marca(
    db_path: Path,
    *,
    slug: str,
    nome: str,
    fuso_horario: str = "America/Sao_Paulo",
    ativa: bool = True,
) -> dict:
    slug_limpo = validar_slug(slug)
    nome_limpo = (nome or "").strip()
    if not (2 <= len(nome_limpo) <= 120):
        raise MarcaErro("Nome da marca deve ter entre 2 e 120 caracteres.")
    fuso_limpo = validar_fuso(fuso_horario)
    agora = utc_now_iso()
    try:
        with connect(db_path) as conn:
            cur = conn.execute(
                """
                INSERT INTO marcas (slug, nome, fuso_horario, ativa, criado_em, atualizado_em)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (slug_limpo, nome_limpo, fuso_limpo, 1 if ativa else 0, agora, agora),
            )
            row = conn.execute("SELECT * FROM marcas WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(row)
    except sqlite3.IntegrityError as exc:
        raise MarcaErro(f"Já existe uma marca com o identificador {slug_limpo}. Escreva outro.") from exc


def atualizar_marca(
    db_path: Path,
    slug: str,
    *,
    nome: str | None = None,
    fuso_horario: str | None = None,
    ativa: bool | None = None,
    idioma: str | None = None,
) -> dict:
    slug_limpo = validar_slug(slug)
    if idioma and not idiomas.valido(idioma):
        raise MarcaErro("Idioma desconhecido.")
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM marcas WHERE slug = ?", (slug_limpo,)).fetchone()
        if not row:
            raise MarcaErro(f"Marca não encontrada: {slug_limpo}")
        novo_nome = row["nome"] if nome is None else nome.strip()
        if not (2 <= len(novo_nome) <= 120):
            raise MarcaErro("Nome da marca deve ter entre 2 e 120 caracteres.")
        novo_fuso = row["fuso_horario"] if fuso_horario is None else validar_fuso(fuso_horario)
        nova_ativa = row["ativa"] if ativa is None else (1 if ativa else 0)
        agora = utc_now_iso()
        conn.execute(
            """
            UPDATE marcas
               SET nome = ?, fuso_horario = ?, ativa = ?, idioma = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (novo_nome, novo_fuso, nova_ativa, row["idioma"] if idioma is None else idioma, agora, row["id"]),
        )
        updated = conn.execute("SELECT * FROM marcas WHERE id = ?", (row["id"],)).fetchone()
        return dict(updated)


def obter_marca_por_slug(db_path: Path, slug: str) -> dict | None:
    if not isinstance(slug, str) or not slug:
        return None
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM marcas WHERE slug = ?", (slug.strip(),)).fetchone()
        return dict(row) if row else None


def obter_marca(db_path: Path, marca_id: int) -> dict | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM marcas WHERE id = ?", (marca_id,)).fetchone()
        return dict(row) if row else None


def listar_marcas(db_path: Path, *, apenas_ativas: bool = False) -> list[dict]:
    sql = "SELECT * FROM marcas"
    if apenas_ativas:
        sql += " WHERE ativa = 1"
    sql += " ORDER BY nome COLLATE NOCASE, id"
    with connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql).fetchall()]
