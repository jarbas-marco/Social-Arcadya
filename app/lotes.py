"""Importação de lotes por manifesto, revisões idempotentes e aprovação no painel."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from pathlib import Path

from app.auth import SessaoAtiva
from app.config import AppConfig
from app.db import connect, utc_now_iso
from app.imagem import ImagemErro, medir
from app.marcas import obter_marca_por_slug, validar_slug

CODIGO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SEMANA_EXTRACT_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
CODIGO_STORY_RE = re.compile(r"(.+-STORY-)([0-9]{1,2})", re.IGNORECASE)
TITULO_STORY_RE = re.compile(r"(.+?)\s*·\s*Story ([1-9][0-9]?)/([1-9][0-9]?)(?:\s*·\s*.+)?", re.IGNORECASE)
ALLOWED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov"}
EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}
ACOES_VALIDAS = ("aprovar_sem_publicar", "pedir_ajuste", "aprovar_e_publicar")
ACAO_PARA_STATUS = {
    "aprovar_sem_publicar": "aprovado",
    "pedir_ajuste": "ajuste_solicitado",
    "aprovar_e_publicar": "aprovado_para_publicar",
}
# Consultas de elegibilidade usam r para a revisão e p para a peça exata.
PECA_APROVADA_SQL = """(
    r.status IN ('aprovado', 'aprovado_para_publicar')
    OR (r.status = 'aguardando_decisao' AND EXISTS (
        SELECT 1 FROM aprovacoes_peca a WHERE a.peca_id = p.id
    ))
)"""
# Direito de uso que segura post e anúncio. Exige o apelido d de ativos_midia.
SEM_DIREITO_SQL = "(d.status_direitos <> 'liberado' OR (COALESCE(d.expira_em, '') <> '' AND d.expira_em < date('now')))"
MAX_ZIP_FILES = 60
MAX_ZIP_BYTES = 120 * 1024 * 1024  # 120 MB


class LoteErro(ValueError):
    """Erro genérico na importação ou leitura de lote."""


class LoteValidacaoErro(LoteErro):
    """Erro de validação de entrada (HTTP 400)."""


class RevisaoDesatualizadaErro(LoteErro):
    """Revisão exibida está desatualizada (HTTP 409)."""


class AcessoNegadoLoteErro(PermissionError):
    """Usuário sem acesso à marca ou papel insuficiente."""


def _canonical_json(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def marca_de_ia(feito_com_ia: object) -> dict[str, bool]:
    """No JSON da versão, a chave só existe quando é verdadeira: as versões anteriores ao campo guardam o mesmo hash."""
    return {"feito_com_ia": True} if feito_com_ia else {}


def _safe_rel_path(base_dir: Path, raw_rel: str) -> Path:
    if not isinstance(raw_rel, str) or not raw_rel.strip():
        raise LoteValidacaoErro("Caminho de arquivo de mídia ausente no manifesto.")
    rel = raw_rel.strip()
    if rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise LoteValidacaoErro(f"Caminho de mídia inválido: {rel}")
    parts = Path(rel).parts
    if not parts or any(p in ("..", ".") for p in parts):
        raise LoteValidacaoErro(f"Caminho de mídia com travessia recusado: {rel}")
    base_resolved = base_dir.resolve()
    candidate = base_dir / rel
    if candidate.is_symlink():
        raise LoteValidacaoErro(f"Link simbólico recusado na mídia: {rel}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_resolved) or not resolved.is_file():
        raise LoteValidacaoErro(f"Arquivo de mídia inexistente ou fora da pasta do lote: {rel}")
    return resolved


def assinatura_confere(inicio: bytes, ext: str) -> bool:
    """Compara os primeiros bytes com a extensão. Sem isso, um .png pode ser aberto como outro formato."""
    return {
        ".png": inicio.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": inicio.startswith(b"\xff\xd8\xff"),
        ".jpeg": inicio.startswith(b"\xff\xd8\xff"),
        ".gif": inicio.startswith((b"GIF87a", b"GIF89a")),
        ".webp": inicio[:4] == b"RIFF" and inicio[8:12] == b"WEBP",
        ".mp4": inicio[4:8] == b"ftyp",
        ".mov": inicio[4:8] in (b"ftyp", b"moov", b"wide", b"mdat", b"free", b"skip"),
    }.get(ext, False)


def _infer_formato(mime: str, arquivos_count: int) -> str:
    if arquivos_count > 1:
        return "carrossel"
    if mime.startswith("video/"):
        return "video"
    return "imagem"


def _normalizar_peca(pasta: Path, raw: dict, idx: int) -> tuple[dict, list[tuple[Path, str, str]]]:
    if not isinstance(raw, dict):
        raise LoteValidacaoErro(f"Peça #{idx} inválida no manifesto.")
    codigo_peca = str(raw.get("codigo") or raw.get("id") or f"P{idx:02d}").strip()
    if not CODIGO_RE.fullmatch(codigo_peca):
        raise LoteValidacaoErro(f"Código de peça inválido: {codigo_peca}")
    try:
        ordem = int(raw.get("ordem") if raw.get("ordem") is not None else raw.get("order", idx))
    except (TypeError, ValueError, OverflowError) as exc:
        raise LoteValidacaoErro(f"Ordem inválida na peça {codigo_peca}.") from exc
    titulo = str(raw.get("titulo") or raw.get("title") or codigo_peca).strip()
    if not titulo:
        raise LoteValidacaoErro(f"Título obrigatório na peça {codigo_peca}.")

    # Redes (compatível com channel único ou lista redes)
    raw_redes = raw.get("redes")
    if raw_redes is None and raw.get("channel"):
        raw_redes = [raw["channel"]]
    if isinstance(raw_redes, str):
        raw_redes = [raw_redes]
    if not isinstance(raw_redes, list) or not raw_redes or not all(isinstance(r, str) and r.strip() for r in raw_redes):
        raise LoteValidacaoErro(f"Peça {codigo_peca} precisa indicar ao menos uma rede.")
    redes = [r.strip() for r in raw_redes]

    # Legendas por rede (compatível com dict legendas ou string caption)
    raw_legendas = raw.get("legendas")
    legendas: dict[str, str] = {}
    if isinstance(raw_legendas, dict):
        for k, v in raw_legendas.items():
            if isinstance(k, str) and isinstance(v, str):
                legendas[k.strip()] = v
    elif isinstance(raw.get("caption"), str):
        for rede in redes:
            legendas[rede] = raw["caption"]
    for rede in redes:
        legendas.setdefault(rede, str(raw.get("caption") or ""))

    texto_alt = str(raw.get("texto_alternativo") if raw.get("texto_alternativo") is not None else (raw.get("alt") or ""))
    srt = raw.get("srt") if "srt" in raw else raw.get("subtitles")
    if srt is not None and not isinstance(srt, str):
        raise LoteValidacaoErro(f"SRT inválido na peça {codigo_peca}.")
    direitos = str(raw.get("direitos") if raw.get("direitos") is not None else (raw.get("rights") or ""))
    acao_desejada = str(raw.get("acao_desejada") if raw.get("acao_desejada") is not None else (raw.get("desiredAction") or ""))
    agendado_para = raw.get("agendado_para") if "agendado_para" in raw else raw.get("suggestedAt")
    if agendado_para is not None:
        agendado_para = str(agendado_para).strip() or None

    # Arquivos (lista `arquivos` ou campo legado `file` + `sha256`)
    raw_arquivos = raw.get("arquivos")
    if raw_arquivos is None:
        if not raw.get("file"):
            raise LoteValidacaoErro(f"Peça {codigo_peca} sem arquivo de mídia.")
        raw_arquivos = [
            {
                "arquivo": raw.get("file"),
                "sha256": raw.get("sha256"),
                "mime_type": raw.get("mimeType") or raw.get("mime_type"),
                "width": raw.get("width"),
                "height": raw.get("height"),
                "duration_seconds": raw.get("durationSeconds") if "durationSeconds" in raw else raw.get("duration_seconds"),
            }
        ]
    if not isinstance(raw_arquivos, list) or not raw_arquivos:
        raise LoteValidacaoErro(f"Peça {codigo_peca} precisa conter ao menos um arquivo.")

    feito_com_ia = raw.get("feito_com_ia", False)
    if not isinstance(feito_com_ia, bool):
        raise LoteValidacaoErro(f"Na peça {codigo_peca}, feito_com_ia precisa ser true ou false.")

    arquivos_meta: list[dict] = []
    arquivos_para_copiar: list[tuple[Path, str, str]] = []
    for arq_idx, entry in enumerate(raw_arquivos):
        if not isinstance(entry, dict):
            raise LoteValidacaoErro(f"Entrada de arquivo inválida na peça {codigo_peca}.")
        rel_str = entry.get("arquivo") or entry.get("file")
        declared_sha = str(entry.get("sha256") or "").strip().lower()
        if not SHA256_RE.fullmatch(declared_sha):
            raise LoteValidacaoErro(f"SHA-256 ausente ou inválido na peça {codigo_peca} arquivo #{arq_idx}.")
        src_path = _safe_rel_path(pasta, rel_str)
        ext = src_path.suffix.lower()
        if ext not in ALLOWED_MEDIA_EXTS:
            raise LoteValidacaoErro(f"Extensão de mídia não permitida ({ext}) na peça {codigo_peca}.")
        with src_path.open("rb") as handle:
            if not assinatura_confere(handle.read(12), ext):
                raise LoteValidacaoErro(f"O conteúdo de {rel_str} não corresponde à extensão {ext}.")
            handle.seek(0)
            actual_sha = hashlib.file_digest(handle, "sha256").hexdigest()
        if not hmac.compare_digest(actual_sha, declared_sha):
            raise LoteValidacaoErro(
                f"Hash SHA-256 divergente para {rel_str} na peça {codigo_peca}."
            )
        expected_mime = EXT_TO_MIME[ext]
        if expected_mime.startswith("image/") and ext != ".gif":
            try:
                medir(src_path)
            except ImagemErro as exc:
                raise LoteValidacaoErro(f"{rel_str}: {exc}") from exc
        declared_mime = entry.get("mime_type") or entry.get("mimeType")
        if declared_mime is not None:
            if not isinstance(declared_mime, str) or declared_mime.strip().lower() != expected_mime:
                raise LoteValidacaoErro(
                    f"MIME type incompatível com a extensão {ext} na peça {codigo_peca}."
                )
        mime_type = expected_mime
        arquivos_meta.append(
            {
                "nome": src_path.name,
                "origem_rel": str(rel_str).strip(),
                "sha256": actual_sha,
                "ext": ext,
                "mime_type": mime_type,
                "bytes": src_path.stat().st_size,
                "width": entry.get("width"),
                "height": entry.get("height"),
                "duration_seconds": entry.get("duration_seconds") if "duration_seconds" in entry else entry.get("durationSeconds"),
            }
        )
        arquivos_para_copiar.append((src_path, actual_sha, ext))

    formato = str(raw.get("formato") or "").strip() or _infer_formato(arquivos_meta[0]["mime_type"], len(arquivos_meta))

    peca_norm = {
        "codigo_peca": codigo_peca,
        "ordem": ordem,
        "titulo": titulo,
        "formato": formato,
        "redes": redes,
        "legendas": legendas,
        "texto_alternativo": texto_alt,
        "srt": srt,
        "direitos": direitos,
        "acao_desejada": acao_desejada,
        "agendado_para": agendado_para,
        "arquivos": arquivos_meta,
        **marca_de_ia(feito_com_ia),
    }
    return peca_norm, arquivos_para_copiar


def _armazenar_midia(cfg: AppConfig, marca_slug: str, src_path: Path, sha256_hex: str, ext: str) -> str:
    dest_dir = cfg.media_dir / marca_slug
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest_dir, 0o700)
    dest = dest_dir / f"{sha256_hex}{ext}"
    if dest.is_file():
        with dest.open("rb") as handle:
            existing = hashlib.file_digest(handle, "sha256").hexdigest()
        if hmac.compare_digest(existing, sha256_hex):
            os.chmod(dest, 0o600)
            return f"{marca_slug}/{sha256_hex}{ext}"
    fd, tmp_name = tempfile.mkstemp(dir=dest_dir, prefix=".media-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out_f, src_path.open("rb") as in_f:
            shutil.copyfileobj(in_f, out_f, 128 * 1024)
            out_f.flush()
            os.fsync(out_f.fileno())
        os.replace(tmp_name, dest)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return f"{marca_slug}/{sha256_hex}{ext}"


def importar_lote(
    cfg: AppConfig,
    pasta: Path | str,
    *,
    marca_slug: str | None = None,
    codigo_override: str | None = None,
    semana_override: str | None = None,
) -> dict:
    """Importa uma pasta com manifesto-tecnico.json validando todos os SHA-256 antes de gravar."""
    pasta_path = Path(pasta)
    if not pasta_path.is_dir():
        raise LoteValidacaoErro(f"Pasta do lote não encontrada: {pasta_path}")
    manifesto_path = pasta_path / "manifesto-tecnico.json"
    if not manifesto_path.is_file():
        raise LoteValidacaoErro("Arquivo manifesto-tecnico.json ausente na pasta informada.")
    try:
        raw = json.loads(manifesto_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise LoteValidacaoErro("manifesto-tecnico.json ilegível ou JSON inválido.") from exc
    if not isinstance(raw, dict):
        raise LoteValidacaoErro("manifesto-tecnico.json deve ser um objeto JSON.")

    marca_manifesto = raw.get("marca")
    slug_final = marca_slug or (str(marca_manifesto).strip() if isinstance(marca_manifesto, str) and marca_manifesto.strip() else None)
    if not slug_final:
        raise LoteValidacaoErro("Informe a marca (--marca ou campo 'marca' no manifesto).")
    if marca_slug and isinstance(marca_manifesto, str) and marca_manifesto.strip() and marca_manifesto.strip() != marca_slug.strip():
        raise LoteValidacaoErro(
            f"Marca do manifesto ('{marca_manifesto.strip()}') diverge da marca informada ('{marca_slug.strip()}')."
        )
    slug_validado = validar_slug(slug_final)
    marca = obter_marca_por_slug(cfg.db_path, slug_validado)
    if not marca or not marca["ativa"]:
        raise LoteValidacaoErro(f"Marca não cadastrada ou inativa: {slug_validado}")

    codigo = str(codigo_override or raw.get("codigo") or raw.get("lote") or raw.get("campaignId") or "").strip()
    if not CODIGO_RE.fullmatch(codigo):
        raise LoteValidacaoErro(f"Código do lote inválido ou ausente: '{codigo}'")

    semana = str(semana_override or raw.get("semana") or "").strip()
    if not semana:
        m = SEMANA_EXTRACT_RE.search(codigo)
        if m:
            semana = m.group(1)

    nome = str(raw.get("nome") or raw.get("name") or codigo).strip()
    resumo = str(raw.get("resumo") if raw.get("resumo") is not None else (raw.get("summary") or "")).strip()
    origem_revisao = str(raw.get("origem_revisao") or raw.get("sourceRevision") or "").strip()

    raw_pecas = raw.get("pecas") if "pecas" in raw else raw.get("items")
    if not isinstance(raw_pecas, list) or not raw_pecas:
        raise LoteValidacaoErro("O manifesto precisa listar ao menos uma peça em 'pecas' ou 'items'.")

    pecas_norm: list[dict] = []
    todos_arquivos: list[tuple[Path, str, str]] = []
    codigos_vistos: set[str] = set()
    for idx, item in enumerate(raw_pecas, start=1):
        p_norm, copies = _normalizar_peca(pasta_path, item, idx)
        if p_norm["codigo_peca"] in codigos_vistos:
            raise LoteValidacaoErro(f"Código de peça duplicado no manifesto: {p_norm['codigo_peca']}")
        codigos_vistos.add(p_norm["codigo_peca"])
        pecas_norm.append(p_norm)
        todos_arquivos.extend(copies)

    # Todos os SHA-256 foram validados antes de qualquer escrita em disco ou SQLite.
    cfg.ensure_dirs()
    manifesto_canonico = {
        "marca": slug_validado,
        "codigo": codigo,
        "semana": semana,
        "nome": nome,
        "resumo": resumo,
        "origem_revisao": origem_revisao,
        "pecas": pecas_norm,
    }
    manifesto_json = _canonical_json(manifesto_canonico)
    manifesto_hash = hashlib.sha256(manifesto_json.encode("utf-8")).hexdigest()

    # Armazena mídias por hash no diretório privado da marca
    relpaths: dict[tuple[str, str], str] = {}
    for src_path, sha_hex, ext in todos_arquivos:
        relpaths[(sha_hex, ext)] = _armazenar_midia(cfg, slug_validado, src_path, sha_hex, ext)
    for p_norm in pecas_norm:
        for arq in p_norm["arquivos"]:
            arq["storage_relpath"] = relpaths[(arq["sha256"], arq["ext"])]

    agora = utc_now_iso()
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        lote_row = conn.execute(
            "SELECT * FROM lotes WHERE marca_id = ? AND codigo = ?",
            (marca["id"], codigo),
        ).fetchone()
        if not lote_row:
            cur = conn.execute(
                """
                INSERT INTO lotes (marca_id, codigo, semana, nome, resumo, criado_em, atualizado_em)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (marca["id"], codigo, semana, nome, resumo, agora, agora),
            )
            lote_id = int(cur.lastrowid)
        else:
            lote_id = int(lote_row["id"])

        existente = conn.execute(
            "SELECT * FROM lote_revisoes WHERE lote_id = ? AND manifesto_hash = ?",
            (lote_id, manifesto_hash),
        ).fetchone()
        if existente:
            return {
                "lote_id": lote_id,
                "marca": slug_validado,
                "codigo": codigo,
                "revisao_id": int(existente["id"]),
                "numero": int(existente["numero"]),
                "rotulo": existente["rotulo"],
                "status": existente["status"],
                "manifesto_hash": manifesto_hash,
                "idempotente": True,
                "pecas": [
                    {
                        "codigo": p["codigo_peca"],
                        "arquivos": [a["sha256"] for a in p["arquivos"]],
                    }
                    for p in pecas_norm
                ],
            }

        prox_num = int(
            conn.execute(
                "SELECT COALESCE(MAX(numero), 0) + 1 FROM lote_revisoes WHERE lote_id = ?",
                (lote_id,),
            ).fetchone()[0]
        )
        rotulo = f"r{prox_num}"
        rev_cur = conn.execute(
            """
            INSERT INTO lote_revisoes (lote_id, numero, rotulo, manifesto_hash, manifesto_json, origem_revisao, status, criado_em)
            VALUES (?, ?, ?, ?, ?, ?, 'aguardando_decisao', ?)
            """,
            (lote_id, prox_num, rotulo, manifesto_hash, manifesto_json, origem_revisao, agora),
        )
        revisao_id = int(rev_cur.lastrowid)

        for p_norm in pecas_norm:
            conn.execute(
                """
                INSERT INTO lote_pecas (
                    revisao_id, codigo_peca, ordem, titulo, formato, redes_json,
                    legendas_json, texto_alternativo, srt, direitos, acao_desejada,
                    agendado_para, arquivos_json, feito_com_ia
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    revisao_id,
                    p_norm["codigo_peca"],
                    p_norm["ordem"],
                    p_norm["titulo"],
                    p_norm["formato"],
                    json.dumps(p_norm["redes"], ensure_ascii=False),
                    json.dumps(p_norm["legendas"], ensure_ascii=False),
                    p_norm["texto_alternativo"],
                    p_norm["srt"],
                    p_norm["direitos"],
                    p_norm["acao_desejada"],
                    p_norm["agendado_para"],
                    json.dumps(p_norm["arquivos"], ensure_ascii=False),
                    int("feito_com_ia" in p_norm),
                ),
            )

        conn.execute(
            """
            UPDATE lotes
               SET semana = ?, nome = ?, resumo = ?, revisao_atual_id = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (semana, nome, resumo, revisao_id, agora, lote_id),
        )

    return {
        "lote_id": lote_id,
        "marca": slug_validado,
        "codigo": codigo,
        "revisao_id": revisao_id,
        "numero": prox_num,
        "rotulo": rotulo,
        "status": "aguardando_decisao",
        "manifesto_hash": manifesto_hash,
        "idempotente": False,
        "pecas": [
            {
                "codigo": p["codigo_peca"],
                "arquivos": [a["sha256"] for a in p["arquivos"]],
            }
            for p in pecas_norm
        ],
    }


def importar_lote_zip(cfg: AppConfig, zip_bytes: bytes, *, marca_slug: str) -> dict:
    """Importa um arquivo ZIP contendo manifesto-tecnico.json e mídias, com proteção anti-zip-slip."""
    if not zip_bytes or len(zip_bytes) > MAX_ZIP_BYTES:
        raise LoteValidacaoErro("Arquivo ZIP vazio ou acima do limite permitido.")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise LoteValidacaoErro("Arquivo enviado não é um ZIP válido.") from exc

    with zf, tempfile.TemporaryDirectory(prefix="social-zip-") as tmp_dir:
        root = Path(tmp_dir).resolve()
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_FILES:
            raise LoteValidacaoErro("ZIP excede a quantidade máxima de arquivos.")
        nomes = [i.filename.rstrip("/") for i in infos]
        arquivos = {i.filename for i in infos if not i.is_dir()}
        if len(set(nomes)) != len(nomes) or any(str(pai) in arquivos for n in nomes for pai in Path(n).parents):
            raise LoteValidacaoErro("O ZIP tem nomes repetidos ou em conflito.")
        if any(len(n.encode("utf-8", "replace")) > 1000 or any(len(p.encode("utf-8", "replace")) > 255 for p in Path(n).parts) for n in nomes):
            raise LoteValidacaoErro("O ZIP tem um nome de arquivo longo demais.")
        total_bytes = 0
        for info in infos:
            # Bloqueia symlinks em ZIP (Unix mode 0o120000)
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise LoteValidacaoErro("Links simbólicos não são permitidos em ZIP.")
            if info.filename.startswith("/") or "\\" in info.filename or ".." in Path(info.filename).parts:
                raise LoteValidacaoErro("Caminho inválido detectado no ZIP.")
            if info.file_size > MAX_ZIP_BYTES:
                raise LoteValidacaoErro("Conteúdo descompactado do ZIP excede o limite.")
            target = (root / info.filename).resolve()
            if not target.is_relative_to(root):
                raise LoteValidacaoErro("Travessia de diretório detectada no ZIP.")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with zf.open(info, "r") as src, target.open("wb") as dst:
                        while True:
                            chunk = src.read(64 * 1024)
                            if not chunk:
                                break
                            total_bytes += len(chunk)
                            if total_bytes > MAX_ZIP_BYTES:
                                raise LoteValidacaoErro("Conteúdo descompactado do ZIP excede o limite.")
                            dst.write(chunk)
                except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, NotImplementedError) as exc:
                    raise LoteValidacaoErro("Arquivo ZIP corrompido ou inválido.") from exc

        manifestos = list(root.rglob("manifesto-tecnico.json"))
        if len(manifestos) != 1:
            raise LoteValidacaoErro("O ZIP deve conter exatamente um manifesto-tecnico.json.")
        return importar_lote(cfg, manifestos[0].parent, marca_slug=marca_slug)


def listar_lotes_usuario(cfg: AppConfig, sessao: SessaoAtiva, *, marca_slug: str | None = None) -> list[dict]:
    if not sessao.marca_ids:
        return []
    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    extra = ""
    if marca_slug:
        extra = " AND m.slug = ?"
        params.append(marca_slug)
    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT l.id, l.codigo, l.semana, l.nome, l.resumo, l.revisao_atual_id, l.atualizado_em,
                   m.id AS marca_id, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso,
                   r.numero AS revisao_numero, r.rotulo AS revisao_rotulo,
                   r.status AS revisao_status, r.manifesto_hash,
                   (SELECT COUNT(*) FROM lote_pecas lp WHERE lp.revisao_id = r.id) AS total_pecas
              FROM lotes l
              JOIN marcas m ON m.id = l.marca_id
              JOIN lote_revisoes r ON r.id = l.revisao_atual_id
             WHERE l.marca_id IN ({placeholders}) AND m.ativa = 1 {extra}
             ORDER BY l.atualizado_em DESC, l.id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]


def obter_detalhe_lote(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    lote_id: int,
    *,
    revisao_id: int | None = None,
) -> dict | None:
    with connect(cfg.db_path) as conn:
        lote = conn.execute(
            """
            SELECT l.*, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso
              FROM lotes l
              JOIN marcas m ON m.id = l.marca_id
             WHERE l.id = ? AND m.ativa = 1
            """,
            (lote_id,),
        ).fetchone()
        if not lote or not sessao.tem_marca(int(lote["marca_id"])):
            return None

        revisoes = [
            dict(r)
            for r in conn.execute(
                "SELECT id, numero, rotulo, manifesto_hash, origem_revisao, status, criado_em FROM lote_revisoes WHERE lote_id = ? ORDER BY numero DESC",
                (lote_id,),
            ).fetchall()
        ]
        alvo_rev_id = revisao_id if revisao_id is not None else int(lote["revisao_atual_id"])
        rev_atual = next((r for r in revisoes if r["id"] == alvo_rev_id), None)
        if not rev_atual:
            return None

        pecas_rows = conn.execute(
            f"""
            SELECT p.*, {PECA_APROVADA_SQL} AS aprovada
              FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id
             WHERE p.revisao_id = ? ORDER BY p.ordem, p.id
            """,
            (rev_atual["id"],),
        ).fetchall()
        pecas = []
        for p in pecas_rows:
            item = dict(p)
            item["redes"] = json.loads(item["redes_json"])
            item["legendas"] = json.loads(item["legendas_json"])
            item["arquivos"] = json.loads(item["arquivos_json"])
            pecas.append(item)

        decisoes = [
            dict(d)
            for d in conn.execute(
                """
                SELECT d.*, r.rotulo AS revisao_rotulo
                  FROM decisoes_lote d
                  JOIN lote_revisoes r ON r.id = d.revisao_id
                 WHERE d.lote_id = ?
                 ORDER BY d.id DESC
                """,
                (lote_id,),
            ).fetchall()
        ]
        intencoes = [
            dict(i)
            for i in conn.execute(
                """
                SELECT i.*, r.rotulo AS revisao_rotulo
                  FROM intencoes_publicacao i
                  JOIN lote_revisoes r ON r.id = i.revisao_id
                 WHERE i.lote_id = ?
                 ORDER BY i.id DESC
                """,
                (lote_id,),
            ).fetchall()
        ]

        return {
            "lote": dict(lote),
            "revisao": rev_atual,
            "eh_revisao_atual": rev_atual["id"] == int(lote["revisao_atual_id"]),
            "revisoes": revisoes,
            "pecas": pecas,
            "decisoes": decisoes,
            "intencoes": intencoes,
        }


def eh_formato_story(formato: str | None) -> bool:
    return (formato or "").strip().lower() in ("story", "stories")


def _marcador_story(peca) -> tuple[str, str, int, int] | None:
    if not eh_formato_story(peca["formato"]):
        return None
    codigo = CODIGO_STORY_RE.fullmatch(peca["codigo_peca"])
    titulo = TITULO_STORY_RE.fullmatch(peca["titulo"])
    if not codigo or not titulo:
        return None
    indice, total = int(titulo[2]), int(titulo[3])
    if total < 2 or indice > total or int(codigo[2]) != indice:
        return None
    return codigo[1], titulo[1].strip(), indice, total


def sequencia_stories(peca, pecas_da_revisao) -> list:
    """Agrupa somente uma sequência completa, numerada no código e no título."""
    marcador = _marcador_story(peca)
    if marcador is None:
        return []
    prefixo, pauta, _, total = marcador
    por_indice = {}
    for item in pecas_da_revisao:
        candidato = _marcador_story(item)
        if candidato is None or candidato[:2] != (prefixo, pauta):
            continue
        _, _, indice, total_candidato = candidato
        if total_candidato != total or indice in por_indice:
            return []
        por_indice[indice] = item
    if len(por_indice) != total:
        return []
    return [por_indice[indice] for indice in range(1, total + 1)]


def mapear_sequencias_stories(pecas_da_revisao) -> dict[str, tuple[str, str, int]]:
    """Indexa cada parte pelo código inicial, pauta e tamanho da sua sequência."""
    sequencias = {}
    for peca in pecas_da_revisao:
        if peca["codigo_peca"] in sequencias:
            continue
        partes = sequencia_stories(peca, pecas_da_revisao)
        if partes:
            dados = (partes[0]["codigo_peca"], _marcador_story(peca)[1], len(partes))
            sequencias.update((parte["codigo_peca"], dados) for parte in partes)
    return sequencias


def consultar_sequencia_stories(conn: sqlite3.Connection, peca) -> list[sqlite3.Row]:
    if _marcador_story(peca) is None:
        return []
    pecas = conn.execute(
        f"""
        SELECT p.*, {PECA_APROVADA_SQL} AS aprovada
          FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id
         WHERE p.revisao_id = ?
        """,
        (peca["revisao_id"],),
    )
    return sequencia_stories(peca, pecas)


def inserir_aprovacao_peca(
    conn: sqlite3.Connection, sessao: SessaoAtiva, peca_id: int, quando: str,
) -> None:
    """Registra o aceite individual dentro da transação que validou a peça."""
    conn.execute(
        """
        INSERT INTO aprovacoes_peca (peca_id, usuario_id, username, quando)
        VALUES (?, ?, ?, ?) ON CONFLICT (peca_id) DO NOTHING
        """,
        (peca_id, sessao.usuario_id, sessao.username, quando),
    )


def registrar_aprovacao_peca(
    cfg: AppConfig, sessao: SessaoAtiva, *, lote_id: int, revisao_id: int, peca_id: int,
    aprovar_sequencia: bool = False,
) -> str:
    """Aprova a unidade editorial da revisão vigente sem criar ordens de envio."""
    if not sessao.pode_decidir:
        raise AcessoNegadoLoteErro("Só quem aprova pode dar o ok.")
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            f"""
            SELECT l.marca_id, l.revisao_atual_id, r.status,
                   p.id, p.revisao_id, p.codigo_peca, p.titulo, p.formato,
                   {PECA_APROVADA_SQL} AS aprovada
              FROM lotes l
              JOIN marcas m ON m.id = l.marca_id AND m.ativa = 1
              JOIN lote_revisoes r ON r.lote_id = l.id AND r.id = ?
              JOIN lote_pecas p ON p.revisao_id = r.id AND p.id = ?
             WHERE l.id = ?
            """,
            (revisao_id, peca_id, lote_id),
        ).fetchone()
        if not row or not sessao.tem_marca(row["marca_id"]):
            raise AcessoNegadoLoteErro("Você não tem acesso a este post.")
        if row["revisao_atual_id"] != revisao_id or row["status"] == "ajuste_solicitado":
            raise RevisaoDesatualizadaErro("Este post mudou ou tem um pedido de ajuste. Abra de novo antes de aprovar.")
        sequencia = consultar_sequencia_stories(conn, row)
        if bool(sequencia) != aprovar_sequencia:
            raise RevisaoDesatualizadaErro("Atualize a Agenda para conferir o que será aprovado.")
        agora = utc_now_iso()
        for alvo in sequencia or [row]:
            if not alvo["aprovada"]:
                inserir_aprovacao_peca(conn, sessao, alvo["id"], agora)
        return row["codigo_peca"]


def registrar_decisao(
    cfg: AppConfig,
    *,
    sessao: SessaoAtiva,
    lote_id: int,
    revisao_id: int,
    acao: str,
    comentario: str = "",
) -> dict:
    """Registra decisão editorial do lote inteiro na revisão atual."""
    if not sessao.pode_decidir:
        raise AcessoNegadoLoteErro("Só quem aprova pode decidir.")
    if acao not in ACOES_VALIDAS:
        raise LoteValidacaoErro("Ação de decisão inválida.")
    comentario_limpo = (comentario or "").strip()
    if acao == "pedir_ajuste" and not (3 <= len(comentario_limpo) <= 2000):
        raise LoteValidacaoErro("Diga o que precisa mudar, em até 2000 letras.")
    if len(comentario_limpo) > 2000:
        raise LoteValidacaoErro("O texto passou de 2000 letras.")

    agora = utc_now_iso()
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        lote = conn.execute(
            "SELECT * FROM lotes WHERE id = ?",
            (lote_id,),
        ).fetchone()
        if not lote or not sessao.tem_marca(int(lote["marca_id"])):
            raise AcessoNegadoLoteErro("Você não tem acesso a este post.")
        if int(lote["revisao_atual_id"] or 0) != int(revisao_id):
            raise RevisaoDesatualizadaErro(
                "Chegou uma versão nova deste post. Abra de novo antes de decidir."
            )
        rev = conn.execute(
            "SELECT * FROM lote_revisoes WHERE id = ? AND lote_id = ?",
            (revisao_id, lote_id),
        ).fetchone()
        if not rev:
            raise RevisaoDesatualizadaErro("Não achei esta versão.")
        dec_cur = conn.execute(
            """
            INSERT INTO decisoes_lote (lote_id, revisao_id, usuario_id, username, quando, acao, comentario)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (lote_id, revisao_id, sessao.usuario_id, sessao.username, agora, acao, comentario_limpo),
        )
        decisao_id = int(dec_cur.lastrowid)
        novo_status = ACAO_PARA_STATUS[acao]
        conn.execute(
            "UPDATE lote_revisoes SET status = ? WHERE id = ?",
            (novo_status, revisao_id),
        )
        conn.execute(
            "UPDATE lotes SET atualizado_em = ? WHERE id = ?",
            (agora, lote_id),
        )

        intencao_id: int | None = None
        if acao == "aprovar_e_publicar":
            # Registra intenção persistente; NUNCA dispara envio externo aqui.
            int_cur = conn.execute(
                """
                INSERT INTO intencoes_publicacao (
                    marca_id, lote_id, revisao_id, decisao_id, usuario_id, username, status, destinos_json, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, 'pendente_envio', '{}', ?)
                """,
                (int(lote["marca_id"]), lote_id, revisao_id, decisao_id, sessao.usuario_id, sessao.username, agora),
            )
            intencao_id = int(int_cur.lastrowid)

    return {
        "decisao_id": decisao_id,
        "lote_id": lote_id,
        "revisao_id": revisao_id,
        "usuario_id": sessao.usuario_id,
        "username": sessao.username,
        "quando": agora,
        "acao": acao,
        "status": novo_status,
        "comentario": comentario_limpo,
        "intencao_id": intencao_id,
    }


def resolver_arquivo_peca(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    revisao_id: int,
    codigo_peca: str,
    arquivo_idx: int,
) -> tuple[Path, dict] | None:
    if arquivo_idx < 0:
        return None
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT l.marca_id, lp.arquivos_json
              FROM lotes l
              JOIN lote_revisoes r ON r.lote_id = l.id
              JOIN lote_pecas lp ON lp.revisao_id = r.id
             WHERE l.id = ? AND r.id = ? AND lp.codigo_peca = ?
            """,
            (lote_id, revisao_id, codigo_peca),
        ).fetchone()
        if not row or not sessao.tem_marca(int(row["marca_id"])):
            return None
        arquivos = json.loads(row["arquivos_json"])
        if arquivo_idx >= len(arquivos):
            return None
        arq = arquivos[arquivo_idx]
        rel = arq.get("storage_relpath", "")
        media_root = cfg.media_dir.resolve()
        full = (media_root / rel).resolve()
        if not full.is_relative_to(media_root) or not full.is_file():
            return None
        return full, arq


def listar_intencoes_usuario(cfg: AppConfig, sessao: SessaoAtiva, *, marca_slug: str | None = None) -> list[dict]:
    if not sessao.marca_ids:
        return []
    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    extra = ""
    if marca_slug:
        extra = " AND m.slug = ?"
        params.append(marca_slug)
    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT i.*, l.codigo AS lote_codigo, l.nome AS lote_nome,
                   r.rotulo AS revisao_rotulo, r.status AS revisao_status,
                   m.slug AS marca_slug, m.nome AS marca_nome,
                   (i.status='pendente_envio' AND EXISTS (
                       SELECT 1 FROM ordens_envio o
                        WHERE o.marca_id=i.marca_id AND o.lote_id=i.lote_id AND o.revisao_id=i.revisao_id
                          AND o.status='publicada'
                   )) AS conferir_ordem_publicada
              FROM intencoes_publicacao i
              JOIN lotes l ON l.id = i.lote_id
              JOIN lote_revisoes r ON r.id = i.revisao_id
              JOIN marcas m ON m.id = i.marca_id
             WHERE i.marca_id IN ({placeholders}) {extra}
             ORDER BY i.id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]
