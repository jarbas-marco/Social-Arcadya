"""Marcas, equipe, saúde e auditoria (/sistema, só para o administrador) e a troca da própria senha."""
from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Any, Callable

from app.auth import (
    FOLGA_LIMITE_AMPLO,
    MSG_BLOQUEIO,
    AuthErro,
    LoginBloqueado,
    ROLES,
    SessaoAtiva,
    _hmac_hex,
    abrir_sessao,
    chave_usuario,
    criar_usuario,
    descontar_tentativa,
    gerar_hash_senha,
    liberar_entrada,
    registrar_auditoria,
    reservar_tentativa,
    tentativas_recentes,
    validar_papel,
    validar_senha_plana,
    verificar_hash_senha,
)
from app.config import AppConfig
from app.db import connect, db_health_check, utc_now_iso
from app.trabalhador import ler_sinal
from app.marcas import MarcaErro, atualizar_marca, criar_marca, slug_do_nome, validar_fuso, validar_slug


class SistemaErro(ValueError):
    """Erro de validação na governança do sistema."""


class SistemaAcessoNegadoErro(PermissionError):
    """Operação exclusiva do administrador."""


def _exigir_administrador(sessao: SessaoAtiva) -> None:
    if not sessao.administrador:
        raise SistemaAcessoNegadoErro("Só o administrador pode fazer isto.")


def consultar_painel_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    filtro_tipo: str = "todos",
    filtro_usuario: str = "",
    filtro_evento: str = "",
    limite: int = 60,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Retorna saúde operacional, marcas, equipe e trilha de auditoria sem expor segredos."""
    _exigir_administrador(sessao)
    agora_ts = int(clock())
    segredos = cfg.load_secrets()
    lim = max(10, min(200, int(limite or 60)))
    tipo = (filtro_tipo or "todos").strip().lower()
    if tipo not in ("todos", "auth", "ordens"):
        tipo = "todos"
    f_user = (filtro_usuario or "").strip().lower()[:60]
    f_evt = (filtro_evento or "").strip().lower()[:80]

    db_bytes = cfg.db_path.stat().st_size if cfg.db_path.is_file() else 0
    wal_path = Path(str(cfg.db_path) + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    try:
        uso = shutil.disk_usage(cfg.state_dir if cfg.state_dir.exists() else cfg.db_path.parent)
        disco_livre_gib = round(uso.free / (1024**3), 1)
        disco_ocupado_pct = round(((uso.total - uso.free) / max(1, uso.total)) * 100.0, 1)
    except OSError:
        disco_livre_gib = None
        disco_ocupado_pct = None

    with connect(cfg.db_path) as conn:
        marcas_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT m.*,
                       (SELECT COUNT(*) FROM lotes l WHERE l.marca_id = m.id) AS lotes_count,
                       (SELECT COUNT(*) FROM contas_sociais c WHERE c.marca_id = m.id AND c.ativa = 1 AND c.desconectada = 0) AS contas_count,
                       (SELECT COUNT(*) FROM conectores_integracao ci WHERE ci.marca_id = m.id AND ci.ativo = 1) AS conectores_count
                  FROM marcas m
                 ORDER BY m.ativa DESC, m.nome COLLATE NOCASE ASC, m.id ASC
                """
            ).fetchall()
        ]

        usuarios_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, username, nome, papel, administrador, ativo, criado_em, atualizado_em
                  FROM usuarios
                 ORDER BY ativo DESC, CASE papel WHEN 'aprovador' THEN 0 WHEN 'editor' THEN 1 ELSE 2 END, username ASC
                """
            ).fetchall()
        ]
        escopos_map: dict[int, list[str]] = {}
        for r in conn.execute(
            """
            SELECT um.usuario_id, m.slug
              FROM usuario_marcas um
              JOIN marcas m ON m.id = um.marca_id
             ORDER BY m.nome COLLATE NOCASE ASC
            """
        ):
            escopos_map.setdefault(int(r["usuario_id"]), []).append(str(r["slug"]))

        for u in usuarios_rows:
            uid = int(u["id"])
            u["marcas_slugs"] = escopos_map.get(uid, [])
            erros = tentativas_recentes(
                conn, "usuario", chave_usuario(segredos, u["username"]), agora_ts - cfg.lockout_window_seconds
            )
            u["bloqueado_ativo"] = erros >= cfg.lockout_max_failures * FOLGA_LIMITE_AMPLO

        sessoes_ativas = int(
            conn.execute(
                "SELECT COUNT(*) FROM sessoes WHERE revogada_em IS NULL AND expira_em > ?",
                (agora_ts,),
            ).fetchone()[0]
        )

        auditoria: list[dict[str, Any]] = []
        if tipo in ("todos", "auth"):
            clauses_a = ["1=1"]
            params_a: list[Any] = []
            if f_user:
                clauses_a.append("LOWER(username) LIKE ?")
                params_a.append(f"%{f_user}%")
            if f_evt:
                clauses_a.append("LOWER(evento) LIKE ?")
                params_a.append(f"%{f_evt}%")
            params_a.append(lim)
            for r in conn.execute(
                f"""
                SELECT id, quando, 'acesso' AS origem, evento, username, detalhe
                  FROM auditoria_auth
                 WHERE {' AND '.join(clauses_a)}
                 ORDER BY id DESC
                 LIMIT ?
                """,
                params_a,
            ):
                auditoria.append(dict(r))

        if tipo in ("todos", "ordens"):
            clauses_o = ["1=1"]
            params_o: list[Any] = []
            if f_user:
                clauses_o.append("LOWER(username) LIKE ?")
                params_o.append(f"%{f_user}%")
            if f_evt:
                clauses_o.append("LOWER(evento) LIKE ?")
                params_o.append(f"%{f_evt}%")
            params_o.append(lim)
            for r in conn.execute(
                f"""
                SELECT id, quando, 'publicacao' AS origem, evento, username,
                       ('ordem #' || ordem_id || CASE WHEN status_novo != '' THEN ' -> ' || status_novo ELSE '' END || CASE WHEN detalhe != '' THEN ' · ' || detalhe ELSE '' END) AS detalhe
                  FROM auditoria_ordens
                 WHERE {' AND '.join(clauses_o)}
                 ORDER BY id DESC
                 LIMIT ?
                """,
                params_o,
            ):
                auditoria.append(dict(r))

    auditoria.sort(key=lambda x: str(x.get("quando") or ""), reverse=True)
    auditoria = auditoria[:lim]

    return {
        "saude": {
            "db_ok": db_health_check(cfg.db_path),
            "db_mib": round((db_bytes + wal_bytes) / (1024 * 1024), 2),
            "disco_livre_gib": disco_livre_gib,
            "disco_ocupado_pct": disco_ocupado_pct,
            "sessoes_ativas": sessoes_ativas,
            "trabalhador": ler_sinal(cfg.state_dir),
        },
        "marcas": marcas_rows,
        "usuarios": usuarios_rows,
        "papeis": ROLES,
        "auditoria": auditoria,
        "filtros": {
            "tipo": tipo,
            "usuario": filtro_usuario.strip(),
            "evento": filtro_evento.strip(),
        },
    }


def criar_marca_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    slug: str,
    nome: str,
    fuso_horario: str = "America/Sao_Paulo",
) -> dict[str, Any]:
    _exigir_administrador(sessao)
    try:
        marca = criar_marca(
            cfg.db_path, slug=slug or slug_do_nome(nome), nome=nome, fuso_horario=fuso_horario, ativa=True
        )
    except MarcaErro as exc:
        raise SistemaErro(str(exc)) from exc
    agora = utc_now_iso()
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR IGNORE INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, ?)",
            (sessao.usuario_id, int(marca["id"]), agora),
        )
        registrar_auditoria(
            conn,
            evento="marca_criada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            detalhe=f"slug={marca['slug']}; fuso={marca['fuso_horario']}",
        )
    return marca


def atualizar_marca_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    slug: str,
    nome: str | None = None,
    fuso_horario: str | None = None,
    ativa: bool | None = None,
    idioma: str | None = None,
) -> dict[str, Any]:
    _exigir_administrador(sessao)
    try:
        slug_limpo = validar_slug(slug)
        if fuso_horario is not None:
            validar_fuso(fuso_horario)
        atualizada = atualizar_marca(
            cfg.db_path,
            slug_limpo,
            nome=nome,
            fuso_horario=fuso_horario,
            ativa=ativa,
            idioma=idioma,
        )
    except MarcaErro as exc:
        raise SistemaErro(str(exc)) from exc
    with connect(cfg.db_path) as conn:
        registrar_auditoria(
            conn,
            evento="marca_atualizada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            detalhe=f"slug={atualizada['slug']}; ativa={atualizada['ativa']}",
        )
    return atualizada


def criar_usuario_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    username: str,
    nome: str,
    senha: str,
    papel: str,
    marcas_slugs: list[str],
    administrador: bool = False,
) -> dict[str, Any]:
    _exigir_administrador(sessao)
    try:
        criado = criar_usuario(
            cfg.db_path,
            username=username,
            nome=nome,
            senha=senha,
            papel=papel,
            marcas_slugs=marcas_slugs,
            administrador=administrador,
            criado_por=sessao.username,
        )
    except AuthErro as exc:
        raise SistemaErro(str(exc)) from exc
    return criado


def atualizar_usuario_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    alvo_usuario_id: int,
    nome: str | None = None,
    papel: str | None = None,
    ativo: bool | None = None,
    marcas_slugs: list[str] | None = None,
    administrador: bool | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    _exigir_administrador(sessao)
    uid = int(alvo_usuario_id)
    if uid == sessao.usuario_id:
        if ativo is False:
            raise SistemaErro("Você não pode desativar sua própria conta.")
        if papel is not None and papel != sessao.papel:
            raise SistemaErro("Você não pode mudar o seu próprio papel.")

    try:
        novo_papel = validar_papel(papel) if papel is not None else None
    except AuthErro as exc:
        raise SistemaErro(str(exc)) from exc
    agora_iso = utc_now_iso()
    agora_ts = int(clock())

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        atual = conn.execute("SELECT * FROM usuarios WHERE id = ?", (uid,)).fetchone()
        if not atual:
            raise SistemaErro("Usuário não encontrado.")

        nome_final = str(atual["nome"]) if nome is None else nome.strip()
        if not (1 <= len(nome_final) <= 120):
            raise SistemaErro("Nome deve ter entre 1 e 120 caracteres.")
        papel_final = str(atual["papel"]) if novo_papel is None else novo_papel
        ativo_final = int(atual["ativo"]) if ativo is None else (1 if ativo else 0)
        admin_final = int(atual["administrador"]) if administrador is None else int(administrador)
        if not (ativo_final and admin_final) and not conn.execute(
            "SELECT 1 FROM usuarios WHERE administrador = 1 AND ativo = 1 AND id != ?", (uid,)
        ).fetchone():
            raise SistemaErro("Esta instalação precisa de pelo menos um administrador ativo. Escolha outro antes.")

        if marcas_slugs is not None:
            slugs_limpos = sorted({s.strip() for s in marcas_slugs if isinstance(s, str) and s.strip()})
            if not slugs_limpos:
                raise SistemaErro("Selecione ao menos uma marca para o usuário.")
            ph = ",".join("?" for _ in slugs_limpos)
            rows_m = conn.execute(f"SELECT id, slug FROM marcas WHERE slug IN ({ph})", slugs_limpos).fetchall()
            mapa_m = {str(r["slug"]): int(r["id"]) for r in rows_m}
            falt = [s for s in slugs_limpos if s not in mapa_m]
            if falt:
                raise SistemaErro(f"Marcas inexistentes: {', '.join(falt)}")
            conn.execute("DELETE FROM usuario_marcas WHERE usuario_id = ?", (uid,))
            for s in slugs_limpos:
                conn.execute(
                    "INSERT INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, ?)",
                    (uid, mapa_m[s], agora_iso),
                )

        conn.execute(
            "UPDATE usuarios SET nome = ?, papel = ?, administrador = ?, ativo = ?, atualizado_em = ? WHERE id = ?",
            (nome_final, papel_final, admin_final, ativo_final, agora_iso, uid),
        )
        liberar_entrada(conn, chave=chave_usuario(cfg.load_secrets(), str(atual["username"])))
        if ativo_final == 0:
            conn.execute(
                "UPDATE sessoes SET revogada_em = COALESCE(revogada_em, ?), rotacionada_ate = NULL WHERE usuario_id = ?",
                (agora_ts, uid),
            )
        registrar_auditoria(
            conn,
            evento="usuario_atualizado",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            detalhe=f"alvo={atual['username']}; papel={papel_final}; administrador={admin_final}; ativo={ativo_final}",
        )
        return {
            "id": uid,
            "username": str(atual["username"]),
            "nome": nome_final,
            "papel": papel_final,
            "administrador": bool(admin_final),
            "ativo": bool(ativo_final),
        }


def alterar_minha_senha_sistema(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    senha_atual: str,
    nova_senha: str,
    ip: str = "",
    user_agent: str = "",
    clock: Callable[[], float] = time.time,
) -> str:
    """Confere a senha atual, grava a nova, encerra as outras sessões e devolve o token da sessão nova."""
    try:
        validar_senha_plana(nova_senha)
    except AuthErro as exc:
        raise SistemaErro(str(exc)) from exc
    segredos = cfg.load_secrets()
    ip_hash = _hmac_hex(segredos["ip_hmac"], ip or "unknown")
    agora_ts = int(clock())

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        limites = [("senha_atual", str(sessao.usuario_id), cfg.lockout_max_failures)]
        reserva = reservar_tentativa(conn, limites, agora_ts, cfg.lockout_window_seconds)
        row = conn.execute("SELECT senha_hash FROM usuarios WHERE id = ?", (sessao.usuario_id,)).fetchone()
    if reserva is None:
        raise LoginBloqueado(MSG_BLOQUEIO)
    if not row or not verificar_hash_senha(str(row["senha_hash"]), senha_atual or ""):
        raise SistemaErro("A senha atual informada não confere.")
    novo_hash = gerar_hash_senha(nova_senha)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        descontar_tentativa(conn, reserva)
        conn.execute(
            "UPDATE usuarios SET senha_hash = ?, atualizado_em = ? WHERE id = ?",
            (novo_hash, utc_now_iso(), sessao.usuario_id),
        )
        conn.execute(
            "UPDATE sessoes SET revogada_em = COALESCE(revogada_em, ?), rotacionada_ate = NULL WHERE usuario_id = ?",
            (agora_ts, sessao.usuario_id),
        )
        novo_token, *_ = abrir_sessao(
            conn, cfg, segredos, usuario_id=sessao.usuario_id, agora=agora_ts, ip_hash=ip_hash, user_agent=user_agent
        )
        registrar_auditoria(
            conn,
            evento="minha_senha_alterada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            ip_hmac=ip_hash,
            detalhe="outras_sessoes_revogadas",
        )
    return novo_token
