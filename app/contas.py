"""Contas sociais por marca (vinculação Postiz + contas manuais assistidas)."""
from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

from app.auth import SessaoAtiva
from app.config import AppConfig
from app.db import connect, utc_now_iso
from app.redes_catalogo import obter_rede, obter_rede_por_provedor, resolver_modo_efetivo


class ContaErro(ValueError):
    """Erro de validação ou operação de conta social."""


class ContaAcessoErro(PermissionError):
    """Usuário sem permissão para gerenciar contas desta marca."""


def vincular_conta_marca(
    cfg: AppConfig,
    sessao: SessaoAtiva | None,
    *,
    marca_slug: str,
    rede_ou_provedor: str,
    postiz_id: str,
    nome: str,
    identificador_rede: str = "",
    modo_forcado: str | None = None,
    provedor_forcado: str | None = None,
    expira_em: str | None = None,
    id_nativo_confirmado: str | None = None,
    persistir_credencial: Callable[[sqlite3.Connection, int], None] | None = None,
    registrar_id_nativo: bool = False,
) -> dict:
    """Vincula uma conta Postiz, nativa (Meta Instagram) ou manual assistida exclusivamente a uma marca."""
    rede = obter_rede(rede_ou_provedor) or obter_rede_por_provedor(rede_ou_provedor)
    if not rede:
        raise ContaErro(f"Rede não suportada: {rede_ou_provedor}")

    modo_efetivo = resolver_modo_efetivo(rede, autorizar_gasto_x=cfg.autorizar_gasto_x)
    if modo_forcado == "manual_assistido":
        modo = "manual_assistido"
    elif modo_forcado == "automatico":
        if modo_efetivo != "automatico":
            raise ContaErro(f"Rede '{rede['nome']}' não permite modo automático na configuração vigente.")
        modo = "automatico"
    else:
        modo = modo_efetivo

    if provedor_forcado:
        provedor = provedor_forcado.strip()
    elif (
        modo != "manual_assistido"
        and rede_ou_provedor.strip() in (rede.get("provedores_alternativos") or [])
    ):
        provedor = rede_ou_provedor.strip()
    else:
        provedor = rede.get("provedor") or f"manual-{rede['slug']}"
    pid = (postiz_id or "").strip()
    if not pid or len(pid) > 160:
        raise ContaErro("Identificador de conta inválido.")
    nome_limpo = (nome or pid).strip()[:120]
    ident = (identificador_rede or "").strip()[:120]
    if id_nativo_confirmado is not None and not re.fullmatch(r"[A-Za-z0-9._:@-]{1,120}", id_nativo_confirmado):
        raise ContaErro("Identidade da conta não confirmada.")
    prefixo_nativo = "id-nativo:"
    if registrar_id_nativo and id_nativo_confirmado:
        ident = prefixo_nativo + id_nativo_confirmado
    agora = utc_now_iso()

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        marca = conn.execute("SELECT id FROM marcas WHERE slug=? AND ativa=1", (marca_slug,)).fetchone()
        if not marca:
            raise ContaErro("Marca inexistente ou inativa.")
        if sessao is not None and not (
            sessao.pode_gerir_redes
            and sessao.tem_marca(int(marca["id"]))
            and conn.execute(
                """SELECT 1 FROM usuarios u JOIN usuario_marcas um ON um.usuario_id=u.id
                    WHERE u.id=? AND u.ativo=1 AND u.papel='aprovador' AND um.marca_id=?""",
                (sessao.usuario_id, marca["id"]),
            ).fetchone()
        ):
            raise ContaAcessoErro("Marca fora do escopo do usuário.")
        existente = conn.execute("SELECT * FROM contas_sociais WHERE postiz_id = ?", (pid,)).fetchone()
        if existente and (
            int(existente["marca_id"]) != int(marca["id"])
            or (existente["rede_slug"] and existente["rede_slug"] != rede["slug"])
            or existente["provedor"] != provedor
            or existente["modo"] != modo
            or (
                id_nativo_confirmado
                and existente["identificador_rede"].startswith(prefixo_nativo)
                and existente["identificador_rede"] != prefixo_nativo + id_nativo_confirmado
            )
        ):
            # O mesmo ID nunca troca de destino, inclusive se a conta estiver inativa.
            raise ContaErro("Conta indisponível para este vínculo.")
        if id_nativo_confirmado and conn.execute(
            """SELECT 1 FROM contas_sociais c
               LEFT JOIN contas_credenciais_nativas n ON n.conta_id=c.id
               WHERE c.rede_slug=? AND c.postiz_id<>?
                 AND (c.identificador_rede IN (?,?) OR n.ig_user_id=?) LIMIT 1""",
            (rede["slug"], pid, id_nativo_confirmado, prefixo_nativo + id_nativo_confirmado, id_nativo_confirmado),
        ).fetchone():
            # Numa troca de integração não recriamos a conta local nem redirecionamos ordens.
            raise ContaErro("Conta indisponível para este vínculo.")
        if existente:
            if persistir_credencial is None and (
                existente["nome"], existente["identificador_rede"], existente["ativa"],
                existente["desconectada"], existente["expira_em"],
            ) == (nome_limpo, ident, 1, 0, expira_em):
                return dict(existente)
            conn.execute(
                """
                UPDATE contas_sociais
                   SET rede_slug = ?, provedor = ?, nome = ?, identificador_rede = ?,
                       modo = ?, ativa = 1, desconectada = 0, expira_em = ?, atualizado_em = ?
                 WHERE id = ?
                """,
                (rede["slug"], provedor, nome_limpo, ident, modo, expira_em, agora, existente["id"]),
            )
            if persistir_credencial:
                persistir_credencial(conn, int(existente["id"]))
            row = conn.execute("SELECT * FROM contas_sociais WHERE id = ?", (existente["id"],)).fetchone()
            return dict(row)

        cur = conn.execute(
            """
            INSERT INTO contas_sociais (
                marca_id, rede_slug, provedor, postiz_id, nome, identificador_rede,
                modo, ativa, desconectada, expira_em, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
            """,
            (marca["id"], rede["slug"], provedor, pid, nome_limpo, ident, modo, expira_em, agora, agora),
        )
        if persistir_credencial:
            persistir_credencial(conn, int(cur.lastrowid))
        row = conn.execute("SELECT * FROM contas_sociais WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def garantir_conta_manual_marca(
    cfg: AppConfig,
    sessao: SessaoAtiva | None,
    *,
    marca_slug: str,
    rede_slug: str,
    nome: str | None = None,
) -> dict:
    rede = obter_rede(rede_slug)
    if not rede:
        raise ContaErro(f"Rede desconhecida: {rede_slug}")
    # Os vínculos antigos usavam apenas marca + rede. Preserve a conta e
    # todas as suas ordens, mesmo no primeiro cadastro de um segundo perfil.
    pid = f"manual:{marca_slug}:{rede['slug']}"
    label = " ".join(nome.split()) if nome is not None else f"{rede['nome']} (Manual assistido)"
    chave = label.removeprefix("@").strip().casefold()
    if not chave or len(label) > 120 or chave.startswith("@"):
        raise ContaErro("Informe um nome ou @perfil de até 120 caracteres.")
    pid_perfil = pid + ":" + hashlib.sha256(chave.encode()).hexdigest()[:32]
    with connect(cfg.db_path) as conn:
        anteriores = conn.execute(
            "SELECT postiz_id, nome FROM contas_sociais WHERE postiz_id IN (?, ?) AND modo='manual_assistido'",
            (pid, pid_perfil),
        ).fetchall()
    for anterior in anteriores:
        chave_anterior = " ".join(anterior["nome"].split()).removeprefix("@").strip().casefold()
        if (nome is None and anterior["postiz_id"] == pid) or chave_anterior == chave:
            pid, label = anterior["postiz_id"], anterior["nome"]
            break
    else:
        if nome is not None:
            pid = pid_perfil
    return vincular_conta_marca(
        cfg,
        sessao,
        marca_slug=marca_slug,
        rede_ou_provedor=rede["slug"],
        postiz_id=pid,
        nome=label,
        identificador_rede=f"manual/{rede['slug']}",
        modo_forcado="manual_assistido",
    )


def listar_contas_usuario(
    db_path: Path,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    apenas_ativas: bool = True,
) -> list[dict]:
    if not sessao.marca_ids:
        return []
    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    clauses = [f"c.marca_id IN ({placeholders})", "m.ativa = 1"]
    if apenas_ativas:
        clauses.append("c.ativa = 1")
    if marca_slug:
        clauses.append("m.slug = ?")
        params.append(marca_slug)
    where = " AND ".join(clauses)
    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso
              FROM contas_sociais c
              JOIN marcas m ON m.id = c.marca_id
             WHERE {where}
             ORDER BY m.nome COLLATE NOCASE, c.rede_slug, c.nome COLLATE NOCASE
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def obter_conta_usuario(db_path: Path, sessao: SessaoAtiva, conta_id: int) -> dict | None:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT c.*, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso
              FROM contas_sociais c
              JOIN marcas m ON m.id = c.marca_id
             WHERE c.id = ? AND m.ativa = 1
            """,
            (conta_id,),
        ).fetchone()
        if not row or not sessao.tem_marca(int(row["marca_id"])):
            return None
        return dict(row)


def marcar_conta_desconectada(db_path: Path, conta_id: int, *, desconectada: bool = True) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE contas_sociais SET desconectada = ?, atualizado_em = ? WHERE id = ?",
            (1 if desconectada else 0, utc_now_iso(), conta_id),
        )
