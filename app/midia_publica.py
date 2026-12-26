"""Mídia pública temporária assinada com HMAC, auditoria e conversão para JPEG."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from app.config import AppConfig, carregar_segredos
from app.db import connect
from app.lotes import EXT_TO_MIME
from app import saida_midia
from app.imagem import LARGURA_MAX, ImagemErro, ja_cumpre, para_jpeg

ALLOWED_SERVE_MIMES = frozenset(EXT_TO_MIME.values())
TOKEN_RE = re.compile(r"^([0-9a-f]{32})\.([0-9]{1,12})\.([0-9a-f]{64})$")


class MidiaPublicaErro(RuntimeError):
    """Erro ao preparar ou liberar mídia pública temporária."""


def _iso_from_clock(clock: Callable[[], float]) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _ip_hmac(segredos: dict[str, str], ip: str) -> str:
    return hmac.digest(
        bytes.fromhex(segredos["ip_hmac"]),
        (ip or "unknown").encode("utf-8"),
        "sha256",
    ).hex()


def _assinar_token(segredos: dict[str, str], token_id: str, expira_em: int) -> str:
    msg = f"{token_id}.{expira_em}".encode("ascii")
    return hmac.digest(bytes.fromhex(segredos["media_sign_key"]), msg, "sha256").hex()


def preparar_midia_para_rede(
    cfg: AppConfig,
    *,
    src_path: Path,
    storage_relpath: str,
    sha256_origem: str,
    mime_origem: str,
    nome_arquivo: str,
    rede: dict[str, Any],
) -> dict[str, Any]:
    """Prepara mídia para envio à rede. Quem exige JPEG (Instagram e TikTok) recebe a foto pronta, sem o GPS."""
    media_root = cfg.media_dir.resolve()
    resolved = src_path.resolve()
    if not resolved.is_relative_to(media_root) or not resolved.is_file() or src_path.is_symlink():
        raise MidiaPublicaErro("Arquivo de mídia ausente ou fora do armazenamento privado.")

    mime_norm = (mime_origem or "").strip().lower()
    if mime_norm not in ALLOWED_SERVE_MIMES:
        raise MidiaPublicaErro(f"Tipo MIME não permitido para envio: {mime_norm}")

    try:
        # GIF fica de fora: virar JPEG mudaria o que a pessoa aprovou.
        vai_como_esta = (
            not rede.get("requires_jpeg_for_png") or not mime_norm.startswith("image/") or mime_norm == "image/gif" or ja_cumpre(resolved)
        )
    except ImagemErro as exc:
        raise MidiaPublicaErro(str(exc)) from exc
    if vai_como_esta:
        return {
            "path": resolved,
            "storage_relpath": storage_relpath,
            "mime_type": mime_norm,
            "sha256": sha256_origem,
            "filename": nome_arquivo or resolved.name,
            "convertido": False,
        }

    deriv_dir = cfg.media_dir / "_derivados"
    deriv_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(deriv_dir, 0o700)
    # A largura no nome separa estes dos que versões antigas do painel converteram com outra regra.
    rel_dest = f"_derivados/{sha256_origem}-{LARGURA_MAX}.jpg"
    dest = cfg.media_dir / rel_dest

    if not dest.is_file():
        try:
            dados = para_jpeg(resolved)
        except ImagemErro as exc:
            raise MidiaPublicaErro(str(exc)) from exc

        fd, tmp_name = tempfile.mkstemp(dir=deriv_dir, prefix=".conv-", suffix=".jpg")
        fd_owned = False
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as out_f:
                fd_owned = True
                out_f.write(dados)
                out_f.flush()
                os.fsync(out_f.fileno())
            os.replace(tmp_name, dest)
        except Exception as exc:
            if not fd_owned:
                os.close(fd)
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise MidiaPublicaErro(f"Falha ao converter a imagem para JPEG: {exc}") from exc
    else:
        os.chmod(dest, 0o600)

    with dest.open("rb") as handle:
        jpeg_sha = hashlib.file_digest(handle, "sha256").hexdigest()

    stem = Path(nome_arquivo or resolved.name).stem
    return {
        "path": dest.resolve(),
        "storage_relpath": rel_dest,
        "mime_type": "image/jpeg",
        "sha256": jpeg_sha,
        "filename": f"{stem}.jpg",
        "convertido": True,
    }


def emitir_token_midia(
    cfg: AppConfig,
    *,
    ordem_id: int,
    revisao_id: int,
    storage_relpath: str,
    mime_type: str,
    sha256: str,
    ttl_seconds: int | None = None,
    clock: Callable[[], float] = time.time,
    conn=None,
) -> dict[str, Any]:
    """Emite URL pública temporária assinada com HMAC vinculada a uma ordem ativa e revisão aprovada."""
    mime_norm = (mime_type or "").strip().lower()
    if mime_norm not in ALLOWED_SERVE_MIMES:
        raise MidiaPublicaErro("MIME não autorizado para mídia pública.")

    segredos = carregar_segredos(cfg.config_dir)
    now = int(clock())
    ttl = int(ttl_seconds if ttl_seconds is not None else cfg.media_pub_ttl_seconds)
    ttl = max(1, min(ttl, 3600))
    exp = now + ttl
    token_id = secrets.token_hex(16)
    sig = _assinar_token(segredos, token_id, exp)
    signed = f"{token_id}.{exp}.{sig}"
    agora_iso = _iso_from_clock(clock)

    def _gravar(c):
        c.execute(
            """
            INSERT INTO midia_tokens (
                token_id, ordem_id, revisao_id, storage_relpath,
                mime_type, sha256, criado_em, expira_em, revogado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (token_id, ordem_id, revisao_id, storage_relpath, mime_norm, sha256, now, exp),
        )
        c.execute(
            """
            INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
            VALUES (?, 'liberada', ?, ?, '', ?)
            """,
            (agora_iso, token_id, ordem_id, f"ttl={ttl}s;mime={mime_norm}"),
        )

    rascunho = None
    try:
        if saida_midia.rede_busca_por_link(cfg, ordem_id, conn):
            rascunho = saida_midia.preparar_copia(cfg, storage_relpath, sha256)

        def _emitir(c):
            _gravar(c)
            if rascunho:
                saida_midia.liberar(cfg, c, rascunho, token_id=token_id, nome=signed)

        if conn is not None:
            _emitir(conn)
        else:
            with connect(cfg.db_path) as c:
                c.execute("BEGIN IMMEDIATE")
                _emitir(c)
    except BaseException as exc:
        # O registro foi desfeito; o arquivo também não pode ficar.
        if rascunho:
            rascunho.unlink(missing_ok=True)
            saida_midia.apagar(cfg, [token_id])
        if isinstance(exc, saida_midia.SaidaErro):
            raise MidiaPublicaErro(str(exc)) from None
        raise

    return {
        "token_id": token_id,
        "signed_token": signed,
        "expira_em": exp,
        "url": f"{cfg.midia_base_url}/midia-pub/{signed}",
    }


def verificar_token_midia(
    cfg: AppConfig,
    signed_token: str,
    *,
    ip: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any] | None:
    """Valida token assinado, validade, revogação, status da ordem e revisão aprovada vigente."""
    segredos = carregar_segredos(cfg.config_dir)
    ip_h = _ip_hmac(segredos, ip)
    agora_iso = _iso_from_clock(clock)
    now = int(clock())

    # Sem assinatura válida, não grava nada: qualquer pessoa pode inventar links à vontade.
    m = TOKEN_RE.fullmatch(signed_token) if isinstance(signed_token, str) else None
    if not m:
        return None
    token_id, exp_str, sig_hex = m.groups()
    exp = int(exp_str)
    if not hmac.compare_digest(sig_hex, _assinar_token(segredos, token_id, exp)):
        return None

    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT mt.token_id, mt.ordem_id, mt.revisao_id, mt.storage_relpath,
                   mt.mime_type, mt.sha256, mt.expira_em, mt.revogado_em, o.status AS ordem_status
              FROM midia_tokens mt JOIN ordens_envio o ON o.id = mt.ordem_id
             WHERE mt.token_id = ?
            """,
            (token_id,),
        ).fetchone()

        if not row:
            conn.execute(
                """
                INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
                VALUES (?, 'acesso_negado', ?, NULL, ?, 'token_desconhecido')
                """,
                (agora_iso, token_id, ip_h),
            )
            return None

        ordem_id = int(row["ordem_id"])
        motivo_negacao: str | None = None
        if row["revogado_em"] is not None:
            motivo_negacao = "token_revogado"
        elif int(row["expira_em"]) != exp or int(row["expira_em"]) < now or now > exp:
            motivo_negacao = "token_expirado"
        elif not saida_midia.link_vale(conn, token_id):
            motivo_negacao = f"ok_conta_ou_acesso_caiu:{row['ordem_status']}"
        elif row["mime_type"] not in ALLOWED_SERVE_MIMES:
            motivo_negacao = "mime_nao_permitido"

        if motivo_negacao:
            conn.execute(
                """
                INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
                VALUES (?, 'acesso_negado', ?, ?, ?, ?)
                """,
                (agora_iso, token_id, ordem_id, ip_h, motivo_negacao),
            )
            return None

        media_root = cfg.media_dir.resolve()
        full = (media_root / row["storage_relpath"]).resolve()
        if not full.is_relative_to(media_root) or not full.is_file() or (media_root / row["storage_relpath"]).is_symlink():
            conn.execute(
                """
                INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
                VALUES (?, 'acesso_negado', ?, ?, ?, 'arquivo_ausente')
                """,
                (agora_iso, token_id, ordem_id, ip_h),
            )
            return None

        conn.execute(
            """
            INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
            VALUES (?, 'acesso_ok', ?, ?, ?, ?)
            """,
            (agora_iso, token_id, ordem_id, ip_h, row["mime_type"]),
        )
        return {
            "path": full,
            "mime_type": row["mime_type"],
            "filename": full.name,
            "ordem_id": ordem_id,
            "token_id": token_id,
            "sha256": row["sha256"],
        }


def revogar_tokens_ordem(
    cfg: AppConfig,
    ordem_id: int,
    *,
    motivo: str = "",
    clock: Callable[[], float] = time.time,
    conn=None,
) -> int:
    """Revoga na hora todos os links de uma ordem e apaga da saída os arquivos deles."""
    now = int(clock())
    agora_iso = _iso_from_clock(clock)

    def _exec(c) -> int:
        # Marca e lê de uma vez: um link criado entre os dois passos seria revogado e deixaria o arquivo na saída.
        rows = c.execute(
            "UPDATE midia_tokens SET revogado_em = ? WHERE ordem_id = ? AND revogado_em IS NULL RETURNING token_id",
            (now, ordem_id),
        ).fetchall()
        if not rows:
            return 0
        saida_midia.apagar(cfg, [r["token_id"] for r in rows])
        for r in rows:
            c.execute(
                """
                INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
                VALUES (?, 'revogada', ?, ?, '', ?)
                """,
                (agora_iso, r["token_id"], ordem_id, motivo[:200]),
            )
        return len(rows)

    if conn is not None:
        return _exec(conn)
    with connect(cfg.db_path) as c:
        return _exec(c)


def limpar_tokens_expirados(
    cfg: AppConfig,
    *,
    clock: Callable[[], float] = time.time,
) -> int:
    """Marca como revogados os tokens cujo prazo expirou, mantendo trilha de auditoria."""
    now = int(clock())
    agora_iso = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            "SELECT token_id, ordem_id FROM midia_tokens WHERE revogado_em IS NULL AND expira_em < ?",
            (now,),
        ).fetchall()
        if not rows:
            return 0
        conn.execute(
            "UPDATE midia_tokens SET revogado_em = ? WHERE revogado_em IS NULL AND expira_em < ?",
            (now, now),
        )
        saida_midia.apagar(cfg, [r["token_id"] for r in rows])
        for r in rows:
            conn.execute(
                """
                INSERT INTO auditoria_midia_publica (quando, evento, token_id, ordem_id, ip_hmac, detalhe)
                VALUES (?, 'expirada', ?, ?, '', 'ttl_encerrado')
                """,
                (agora_iso, r["token_id"], int(r["ordem_id"])),
            )
        return len(rows)
