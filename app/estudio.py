"""Estúdio Web de Criação (/estudio), Banco de Ativos (DAM + direitos) e Simuladores 3x3 / 9:16."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import struct
from pathlib import Path
from typing import Any

from app.auth import SessaoAtiva
from app.config import AppConfig
from app.db import connect, utc_now_iso
from app.imagem import ImagemErro, conferir_para_instagram, eh_heic, medir, para_jpeg
from app.lotes import (
    ALLOWED_MEDIA_EXTS,
    CODIGO_RE,
    EXT_TO_MIME,
    AcessoNegadoLoteErro,
    LoteErro,
    _canonical_json,
    eh_formato_story,
    assinatura_confere,
    marca_de_ia,
)
from app.redes_catalogo import normalizar_slug_rede

STATUS_DIREITOS_VALIDOS = ("liberado", "pendente", "restrito", "expirado")
LIMITES_CARACTERES_REDE = {
    "instagram": 2200,
    "tiktok": 2200,
    "linkedin": 3000,
    "youtube-shorts": 100,
    "threads": 500,
    "facebook": 5000,
    "pinterest": 500,
    "x": 280,
    "kwai": 1000,
}


class EstudioErro(LoteErro):
    """Erro de validação ou operação no Estúdio/DAM."""


class EstudioAcessoNegadoErro(AcessoNegadoLoteErro):
    """Sem permissão de escrita na marca."""


def _exigir_edicao_marca(conn, sessao: SessaoAtiva, marca_slug: str) -> dict[str, Any]:
    if not sessao.pode_editar:
        raise EstudioAcessoNegadoErro("Seu perfil permite apenas leitura.")
    marca = conn.execute(
        "SELECT id, slug, nome, fuso_horario, ativa FROM marcas WHERE slug = ?",
        (marca_slug.strip().lower(),),
    ).fetchone()
    if not marca or not marca["ativa"]:
        raise EstudioErro("Marca não encontrada ou inativa.")
    if int(marca["id"]) not in sessao.marca_ids:
        raise EstudioAcessoNegadoErro("Você não tem acesso a esta marca.")
    return dict(marca)


def _exigir_leitura_marca(conn, sessao: SessaoAtiva, marca_slug: str) -> dict[str, Any]:
    marca = conn.execute(
        "SELECT id, slug, nome, fuso_horario, ativa FROM marcas WHERE slug = ?",
        (marca_slug.strip().lower(),),
    ).fetchone()
    if not marca or not marca["ativa"]:
        raise EstudioErro("Marca não encontrada ou inativa.")
    if int(marca["id"]) not in sessao.marca_ids:
        raise EstudioAcessoNegadoErro("Você não tem acesso a esta marca.")
    return dict(marca)


def _classificar_proporcao(largura: int | None, altura: int | None) -> str:
    if not largura or not altura or largura <= 0 or altura <= 0:
        return ""
    r = largura / altura
    alvos = (
        (9 / 16, "9:16"),
        (3 / 4, "3:4"),
        (4 / 5, "4:5"),
        (1.0, "1:1"),
        (4 / 3, "4:3"),
        (16 / 9, "16:9"),
        (1.91, "1.91:1"),
        (2 / 3, "2:3"),
    )
    melhor_rotulo = f"{largura}:{altura}"
    menor_erro = 999.0
    for alvo_r, rotulo in alvos:
        erro = abs(r - alvo_r) / alvo_r
        if erro < menor_erro:
            menor_erro = erro
            melhor_rotulo = rotulo
    if menor_erro <= 0.06:
        return melhor_rotulo
    g = math.gcd(int(largura), int(altura))
    return f"{largura // g}:{altura // g}"


def inspecionar_midia_bytes(data: bytes, ext: str) -> dict[str, Any]:
    """Extrai dimensões, como a imagem aparece na tela, proporção e duração (PNG/JPEG/GIF/WebP/MP4/MOV)."""
    ext_l = (ext or "").lower()
    largura: int | None = None
    altura: int | None = None
    duracao: float | None = None

    if ext_l in (".png", ".jpg", ".jpeg", ".webp"):
        try:
            largura, altura = medir(data, so_cabecalho=True)
        except ImagemErro:
            pass
    elif ext_l == ".gif" and len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        largura, altura = struct.unpack("<HH", data[6:10])
    elif ext_l in (".mp4", ".mov") and len(data) >= 16:
        # Varre átomos ISO-BMFF (moov -> mvhd / trak -> tkhd)
        def _scan_boxes(buf: bytes, start: int, end: int, nivel: int = 0) -> None:
            nonlocal largura, altura, duracao
            pos = start
            containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}
            while pos + 8 <= end:
                size = struct.unpack(">I", buf[pos : pos + 4])[0]
                btype = buf[pos + 4 : pos + 8]
                hdr = 8
                if size == 1 and pos + 16 <= end:
                    size = struct.unpack(">Q", buf[pos + 8 : pos + 16])[0]
                    hdr = 16
                elif size == 0:
                    size = end - pos
                if size < hdr or pos + size > end:
                    break
                body_start = pos + hdr
                body_end = pos + size
                if btype in containers and nivel < 8:
                    _scan_boxes(buf, body_start, body_end, nivel + 1)
                elif btype == b"mvhd" and body_end - body_start >= 20:
                    ver = buf[body_start]
                    if ver == 0 and body_end - body_start >= 20:
                        ts, dur = struct.unpack(">II", buf[body_start + 12 : body_start + 20])
                        if ts > 0:
                            duracao = round(dur / ts, 2)
                    elif ver == 1 and body_end - body_start >= 28:
                        ts, dur = struct.unpack(">IQ", buf[body_start + 20 : body_start + 32])
                        if ts > 0:
                            duracao = round(dur / ts, 2)
                elif btype == b"tkhd" and body_end - body_start >= 84:
                    ver = buf[body_start]
                    off_wh = body_start + (88 if ver == 1 else 76)
                    if off_wh + 8 <= body_end:
                        w_fp, h_fp = struct.unpack(">II", buf[off_wh : off_wh + 8])
                        w_px, h_px = w_fp >> 16, h_fp >> 16
                        if w_px > 0 and h_px > 0:
                            largura, altura = w_px, h_px
                pos += size

        _scan_boxes(data, 0, min(len(data), 8 * 1024 * 1024))

    return {
        "largura": int(largura) if largura and largura > 0 else None,
        "altura": int(altura) if altura and altura > 0 else None,
        "duracao_segundos": duracao,
        "proporcao": _classificar_proporcao(largura, altura),
    }


def _armazenar_bytes_midia(cfg: AppConfig, marca_slug: str, data: bytes, ext: str) -> tuple[str, str]:
    sha256_hex = hashlib.sha256(data).hexdigest()
    dest_dir = cfg.media_dir / marca_slug
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(dest_dir, 0o700)
    dest = dest_dir / f"{sha256_hex}{ext}"
    if not dest.is_file():
        tmp = dest_dir / f".tmp-{secrets.token_hex(6)}{ext}"
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
    else:
        os.chmod(dest, 0o600)
    return sha256_hex, f"{marca_slug}/{sha256_hex}{ext}"


def registrar_ativo_dam(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    nome_arquivo: str,
    data: bytes,
    pilar_editorial: str = "",
    gancho_tag: str = "",
    status_direitos: str = "liberado",
    titular_direitos: str = "",
    expira_em: str | None = None,
    notas_direitos: str = "",
) -> dict[str, Any]:
    """Salva arquivo deduplicado por SHA-256 no Banco de Ativos (DAM) com inspeção técnica e direitos."""
    if not data:
        raise EstudioErro("Arquivo de mídia vazio.")
    if len(data) > 120 * 1024 * 1024:
        raise EstudioErro("Arquivo excede o limite de 120 MB.")
    ext = Path(nome_arquivo or "").suffix.lower()
    if ext in (".heic", ".heif") or eh_heic(data[:12]):
        raise EstudioErro("Esta foto está em HEIC, o formato do iPhone. Exporte em JPG e mande de novo.")
    if ext not in ALLOWED_MEDIA_EXTS:
        raise EstudioErro(f"Formato não suportado ({ext or 'sem extensão'}). Use PNG, JPG, WEBP, GIF, MP4 ou MOV.")
    if not assinatura_confere(data[:12], ext):
        raise EstudioErro(f"O conteúdo do arquivo não corresponde à extensão {ext}.")
    if EXT_TO_MIME[ext].startswith("image/") and ext != ".gif":
        try:
            medir(data)
        except ImagemErro as exc:
            raise EstudioErro(str(exc)) from exc
    st_dir = (status_direitos or "liberado").strip().lower()
    if st_dir not in STATUS_DIREITOS_VALIDOS:
        raise EstudioErro("Status de direitos inválido.")
    exp_clean = (expira_em or "").strip() or None
    if exp_clean and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_clean):
        raise EstudioErro("Data de expiração de direitos inválida (use AAAA-MM-DD).")

    with connect(cfg.db_path) as conn:
        marca = _exigir_edicao_marca(conn, sessao, marca_slug)
        sha256_hex, rel_path = _armazenar_bytes_midia(cfg, marca["slug"], data, ext)
        meta_bin = inspecionar_midia_bytes(data, ext)
        agora = utc_now_iso()
        nome_limpo = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(nome_arquivo).name)[:120] or f"ativo{ext}"
        conn.execute(
            """
            INSERT INTO ativos_midia (
                marca_id, sha256, nome_arquivo, rel_path, ext, mime_type, bytes,
                largura, altura, duracao_segundos, proporcao, pilar_editorial, gancho_tag,
                status_direitos, titular_direitos, expira_em, notas_direitos,
                criado_por_username, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(marca_id, sha256) DO UPDATE SET
                largura = excluded.largura, altura = excluded.altura, proporcao = excluded.proporcao,
                pilar_editorial = CASE WHEN excluded.pilar_editorial != '' THEN excluded.pilar_editorial ELSE ativos_midia.pilar_editorial END,
                gancho_tag = CASE WHEN excluded.gancho_tag != '' THEN excluded.gancho_tag ELSE ativos_midia.gancho_tag END,
                status_direitos = excluded.status_direitos,
                titular_direitos = CASE WHEN excluded.titular_direitos != '' THEN excluded.titular_direitos ELSE ativos_midia.titular_direitos END,
                expira_em = COALESCE(excluded.expira_em, ativos_midia.expira_em),
                notas_direitos = CASE WHEN excluded.notas_direitos != '' THEN excluded.notas_direitos ELSE ativos_midia.notas_direitos END,
                atualizado_em = excluded.atualizado_em
            """,
            (
                int(marca["id"]),
                sha256_hex,
                nome_limpo,
                rel_path,
                ext,
                EXT_TO_MIME[ext],
                len(data),
                meta_bin["largura"],
                meta_bin["altura"],
                meta_bin["duracao_segundos"],
                meta_bin["proporcao"],
                pilar_editorial.strip()[:80],
                gancho_tag.strip()[:80],
                st_dir,
                titular_direitos.strip()[:120],
                exp_clean,
                notas_direitos.strip()[:400],
                sessao.username,
                agora,
                agora,
            ),
        )
        row = conn.execute(
            "SELECT * FROM ativos_midia WHERE marca_id = ? AND sha256 = ?",
            (int(marca["id"]), sha256_hex),
        ).fetchone()
    return dict(row)


def atualizar_direitos_ativo(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ativo_id: int,
    status_direitos: str,
    titular_direitos: str = "",
    expira_em: str | None = None,
    notas_direitos: str = "",
) -> dict[str, Any]:
    if not sessao.pode_editar:
        raise EstudioAcessoNegadoErro("Seu perfil permite apenas leitura.")
    st_dir = (status_direitos or "").strip().lower()
    if st_dir not in STATUS_DIREITOS_VALIDOS:
        raise EstudioErro("Status de direitos inválido.")
    exp_clean = (expira_em or "").strip() or None
    if exp_clean and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp_clean):
        raise EstudioErro("Data de expiração inválida (use AAAA-MM-DD).")

    with connect(cfg.db_path) as conn:
        row = conn.execute("SELECT * FROM ativos_midia WHERE id = ?", (int(ativo_id),)).fetchone()
        if not row:
            raise EstudioErro("Ativo não encontrado.")
        if int(row["marca_id"]) not in sessao.marca_ids:
            raise EstudioAcessoNegadoErro("Você não tem acesso a esta marca.")
        agora = utc_now_iso()
        conn.execute(
            """
            UPDATE ativos_midia
               SET status_direitos = ?, titular_direitos = ?, expira_em = ?, notas_direitos = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (
                st_dir,
                titular_direitos.strip()[:120],
                exp_clean,
                notas_direitos.strip()[:400],
                agora,
                int(ativo_id),
            ),
        )
        atualizado = conn.execute("SELECT * FROM ativos_midia WHERE id = ?", (int(ativo_id),)).fetchone()
    return dict(atualizado)


def verificar_bloqueio_direitos_arquivos(
    conn,
    *,
    marca_id: int,
    arquivos: list[dict[str, Any]],
    hoje_iso: str,
) -> str | None:
    """Retorna motivo legível se algum arquivo da peça estiver bloqueado/vencido no DAM; senão None."""
    # A foto cortada segue os direitos da original, que é a que está na galeria.
    shas = [str(sha).strip().lower() for a in arquivos for sha in (a.get("sha256"), a.get("cortada_de")) if sha]
    if not shas:
        return None
    placeholders = ",".join("?" for _ in shas)
    rows = conn.execute(
        f"SELECT sha256, nome_arquivo, status_direitos, expira_em FROM ativos_midia WHERE marca_id = ? AND sha256 IN ({placeholders})",
        [int(marca_id), *shas],
    ).fetchall()
    for r in rows:
        st = str(r["status_direitos"] or "liberado")
        exp = str(r["expira_em"] or "").strip()
        if st in ("pendente", "restrito", "expirado"):
            return f"Direitos '{st}' no Banco de Ativos para {r['nome_arquivo']}."
        if exp and exp < hoje_iso:
            return f"Licença de direitos vencida em {exp} para {r['nome_arquivo']}."
    return None


def listar_ativos_marca(cfg: AppConfig, sessao: SessaoAtiva, marca_slug: str, *, limite: int = 48) -> list[dict[str, Any]]:
    with connect(cfg.db_path) as conn:
        marca = _exigir_leitura_marca(conn, sessao, marca_slug)
        rows = conn.execute(
            """
            SELECT * FROM ativos_midia
             WHERE marca_id = ?
             ORDER BY atualizado_em DESC, id DESC
             LIMIT ?
            """,
            (int(marca["id"]), int(limite)),
        ).fetchall()
    return [dict(r) for r in rows]


def _conferir_duracao_no_instagram(arquivos: list[dict[str, Any]], formato: str) -> None:
    nome, teto, ate = ("Story", 60, "60 segundos") if eh_formato_story(formato) else ("Reels", 900, "15 minutos")
    segundos = arquivos[0].get("duration_seconds") if len(arquivos) == 1 else None
    # Meio segundo de folga: o contador do arquivo arredonda.
    if segundos is not None and not 3 <= segundos <= teto + 0.5:
        raise EstudioErro(f"O vídeo tem {segundos:.0f} segundos. {nome} no Instagram vai de 3 segundos a {ate}.")


def _ajustar_ao_instagram(
    cfg: AppConfig, marca_slug: str, arquivos: list[dict[str, Any]], formato: str, *, cortar: bool
) -> list[dict[str, Any]]:
    """Resolve antes do ok o que o Instagram recusaria depois. Para a pessoa, corta pelo centro; ao agente, ensina."""
    fotos = [i for i, a in enumerate(arquivos) if a["mime_type"].startswith("image/")]
    saida = list(arquivos)
    try:
        conferidas = conferir_para_instagram(
            [(arquivos[i]["nome"], cfg.media_dir / arquivos[i]["storage_relpath"]) for i in fotos], story=eh_formato_story(formato)
        )
        for i, (recorte, motivo) in zip(fotos, conferidas, strict=True):
            if not motivo:
                continue
            if not cortar:
                raise EstudioErro(
                    f"{motivo} Corte e mande de novo (1080x1350, que é 4:5, sempre serve), ou repita com “cortar_pelo_centro”: true e o painel corta."
                )
            original = arquivos[i]
            dados = para_jpeg(cfg.media_dir / original["storage_relpath"], recorte)
            largura, altura = medir(dados, so_cabecalho=True)
            sha, rel = _armazenar_bytes_midia(cfg, marca_slug, dados, ".jpg")
            saida[i] = {
                **original, "nome": f"{Path(original['nome']).stem}.jpg", "origem_rel": rel, "storage_relpath": rel, "sha256": sha, "ext": ".jpg",
                "mime_type": "image/jpeg", "bytes": len(dados), "width": largura, "height": altura,
                "cortada_de": original.get("cortada_de") or original["sha256"],
            }
    except ImagemErro as exc:
        raise EstudioErro(str(exc)) from exc
    return saida


def salvar_peca_estudio(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    lote_codigo: str = "",
    lote_nome: str = "",
    codigo_peca: str = "",
    titulo: str,
    redes: list[str],
    legenda_padrao: str,
    legendas_por_rede: dict[str, str] | None = None,
    primeiro_comentario: str = "",
    formato: str = "",
    pilar_editorial: str = "",
    gancho_tag: str = "",
    evergreen: bool = False,
    feito_com_ia: bool = False,
    agendado_para: str | None = None,
    direitos_texto: str = "",
    status_direitos_dam: str = "liberado",
    arquivos_upload: list[tuple[str, bytes]] | None = None,
    ativos_ids: list[int] | None = None,
    cortar_fotos: bool = True,
) -> dict[str, Any]:
    """Cria novo lote ou gera revisão r(N+1) de lote existente adicionando/atualizando a peça via Web."""
    titulo_limpo = (titulo or "").strip()
    if not titulo_limpo:
        raise EstudioErro("Dê um nome ao post.")
    redes_norm: list[str] = []
    for r in redes or []:
        slug = normalizar_slug_rede(r)
        if slug and slug not in redes_norm:
            redes_norm.append(slug)
    if not redes_norm:
        redes_norm = ["instagram"]

    leg_base = (legenda_padrao or "").strip()
    legendas_map: dict[str, str] = {}
    if leg_base:
        legendas_map["padrao"] = leg_base
    for k, v in (legendas_por_rede or {}).items():
        slug = normalizar_slug_rede(k) or k.strip().lower()
        txt = (v or "").strip()
        if slug and txt:
            legendas_map[slug] = txt
    if not legendas_map:
        raise EstudioErro("Escreva a legenda.")
    if "padrao" not in legendas_map:
        legendas_map["padrao"] = next(iter(legendas_map.values()))

    for r_slug in redes_norm:
        txt_r = legendas_map.get(r_slug, legendas_map["padrao"])
        lim = LIMITES_CARACTERES_REDE.get(r_slug)
        if lim and len(txt_r) > lim:
            raise EstudioErro(f"Legenda para {r_slug} tem {len(txt_r)} caracteres (limite da rede: {lim}).")
    if "instagram" in redes_norm:
        for sinal, nome, teto in (("#", "hashtags", 30), ("@", "contas marcadas com @", 20)):
            quantas = len(re.findall(rf"(?<!\w){sinal}\w+", legendas_map.get("instagram", legendas_map["padrao"])))
            if quantas > teto:
                raise EstudioErro(f"A legenda tem {quantas} {nome}. O Instagram aceita até {teto}.")

    hoje_str = dt.date.today().isoformat()
    # Cada post nasce sozinho: o ok de um não cai porque outro foi criado. Só junta quem dá o código do pacote.
    cod_lote = (lote_codigo or "").strip() or f"post-{hoje_str}-{secrets.token_hex(4)}"
    if not CODIGO_RE.fullmatch(cod_lote):
        raise EstudioErro("Código de pacote inválido (use letras, números, ponto, hífen ou sublinhado).")
    nome_lote = (lote_nome or "").strip() or titulo_limpo

    cod_peca = (codigo_peca or "").strip().upper()
    if cod_peca and not CODIGO_RE.fullmatch(cod_peca):
        raise EstudioErro("Código de post inválido.")

    uploads = [(n, b) for (n, b) in (arquivos_upload or []) if b]
    ids_dam = [int(x) for x in (ativos_ids or []) if int(x) > 0]

    with connect(cfg.db_path) as conn:
        marca = _exigir_edicao_marca(conn, sessao, marca_slug)
        marca_id = int(marca["id"])

        lote_existente = conn.execute(
            "SELECT * FROM lotes WHERE marca_id = ? AND codigo = ?",
            (marca_id, cod_lote),
        ).fetchone()

        pecas_anteriores: list[dict[str, Any]] = []
        prox_rev_num = 1
        rev_atual = None
        if lote_existente and lote_existente["revisao_atual_id"]:
            rev_atual = conn.execute(
                "SELECT * FROM lote_revisoes WHERE id = ?",
                (int(lote_existente["revisao_atual_id"]),),
            ).fetchone()
            if rev_atual:
                prox_rev_num = int(rev_atual["numero"]) + 1
                rows_ant = conn.execute(
                    "SELECT * FROM lote_pecas WHERE revisao_id = ? ORDER BY ordem, id",
                    (int(rev_atual["id"]),),
                ).fetchall()
                pecas_anteriores = [dict(r) for r in rows_ant]

        if not cod_peca:
            cod_peca = f"P{len(pecas_anteriores) + 1:02d}"

        peca_previa = next((p for p in pecas_anteriores if p["codigo_peca"] == cod_peca), None)

        arquivos_meta: list[dict[str, Any]] = []
        # 1. Novos uploads enviados do computador/celular
        for nome_up, bytes_up in uploads:
            ativo = registrar_ativo_dam(
                cfg,
                sessao,
                marca_slug=marca["slug"],
                nome_arquivo=nome_up,
                data=bytes_up,
                pilar_editorial=pilar_editorial,
                gancho_tag=gancho_tag,
                status_direitos=status_direitos_dam,
            )
            arquivos_meta.append(
                {
                    "nome": ativo["nome_arquivo"],
                    "origem_rel": ativo["rel_path"],
                    "storage_relpath": ativo["rel_path"],
                    "sha256": ativo["sha256"],
                    "ext": ativo["ext"],
                    "mime_type": ativo["mime_type"],
                    "bytes": ativo["bytes"],
                    "width": ativo["largura"],
                    "height": ativo["altura"],
                    "duration_seconds": ativo["duracao_segundos"],
                }
            )

        # 2. Ativos escolhidos da galeria DAM da marca
        if ids_dam:
            ph = ",".join("?" for _ in ids_dam)
            rows_dam = conn.execute(
                f"SELECT * FROM ativos_midia WHERE marca_id = ? AND id IN ({ph})",
                [marca_id, *ids_dam],
            ).fetchall()
            dam_by_id = {int(r["id"]): dict(r) for r in rows_dam}
            for aid in ids_dam:
                at = dam_by_id.get(aid)
                if not at:
                    continue
                arquivos_meta.append(
                    {
                        "nome": at["nome_arquivo"],
                        "origem_rel": at["rel_path"],
                        "storage_relpath": at["rel_path"],
                        "sha256": at["sha256"],
                        "ext": at["ext"],
                        "mime_type": at["mime_type"],
                        "bytes": at["bytes"],
                        "width": at["largura"],
                        "height": at["altura"],
                        "duration_seconds": at["duracao_segundos"],
                    }
                )

        # 3. Se estiver editando legenda/horário de uma peça existente sem reenviar mídia, reaproveita arquivos!
        if not arquivos_meta and peca_previa is not None:
            arquivos_meta = json.loads(peca_previa["arquivos_json"] or "[]")

        if not arquivos_meta:
            raise EstudioErro("Escolha uma imagem ou um vídeo.")

        fmt_final = (formato or "").strip().lower()
        if not fmt_final:
            if len(arquivos_meta) > 1:
                fmt_final = "carrossel"
            elif str(arquivos_meta[0]["mime_type"]).startswith("video/"):
                fmt_final = "reels" if "instagram" in redes_norm else "video"
            else:
                fmt_final = "imagem"
        tipos = [str(a["mime_type"]).split("/")[0] for a in arquivos_meta]
        if fmt_final in ("reels", "shorts", "video") and tipos != ["video"]:
            raise EstudioErro("Reels e Shorts levam um vídeo só. Para foto, escolha Imagem ou Carrossel.")
        if eh_formato_story(fmt_final) and len(tipos) != 1:
            raise EstudioErro("Cada Story leva uma imagem ou um vídeo.")
        if "instagram" in redes_norm:
            _conferir_duracao_no_instagram(arquivos_meta, fmt_final)
            arquivos_meta = _ajustar_ao_instagram(cfg, marca["slug"], arquivos_meta, fmt_final, cortar=cortar_fotos)

        ag_clean = (agendado_para or "").strip() or None
        dir_final = (direitos_texto or "").strip()
        if not dir_final and status_direitos_dam != "liberado":
            dir_final = f"Direitos com status {status_direitos_dam} (pendente de liberação formal)"

        nova_peca_dict = {
            "codigo_peca": cod_peca,
            "ordem": int(peca_previa["ordem"]) if peca_previa else len(pecas_anteriores) + 1,
            "titulo": titulo_limpo,
            "formato": fmt_final,
            "redes": redes_norm,
            "legendas": legendas_map,
            "texto_alternativo": str(peca_previa.get("texto_alternativo") or "") if peca_previa else "",
            "srt": peca_previa.get("srt") if peca_previa else None,
            "direitos": dir_final,
            "acao_desejada": "",
            "agendado_para": ag_clean,
            "arquivos": arquivos_meta,
            "primeiro_comentario": (primeiro_comentario or "").strip()[:1000],
            "evergreen": 1 if evergreen else 0,
            "pilar_editorial": (pilar_editorial or "").strip()[:80],
            "gancho_tag": (gancho_tag or "").strip()[:80],
            **marca_de_ia(feito_com_ia),
        }

        catalogo_pecas: list[dict[str, Any]] = []
        substituiu = False
        for p_ant in pecas_anteriores:
            if p_ant["codigo_peca"] == cod_peca:
                catalogo_pecas.append(nova_peca_dict)
                substituiu = True
            else:
                catalogo_pecas.append(
                    {
                        "codigo_peca": p_ant["codigo_peca"],
                        "ordem": int(p_ant["ordem"]),
                        "titulo": p_ant["titulo"],
                        "formato": p_ant["formato"],
                        "redes": json.loads(p_ant["redes_json"]),
                        "legendas": json.loads(p_ant["legendas_json"]),
                        "texto_alternativo": p_ant["texto_alternativo"],
                        "srt": p_ant["srt"],
                        "direitos": p_ant["direitos"],
                        "acao_desejada": p_ant["acao_desejada"],
                        "agendado_para": p_ant["agendado_para"],
                        "arquivos": json.loads(p_ant["arquivos_json"]),
                        "primeiro_comentario": p_ant.get("primeiro_comentario") or "",
                        "evergreen": int(p_ant.get("evergreen") or 0),
                        "pilar_editorial": p_ant.get("pilar_editorial") or "",
                        "gancho_tag": p_ant.get("gancho_tag") or "",
                        **marca_de_ia(p_ant["feito_com_ia"]),
                    }
                )
        if not substituiu:
            catalogo_pecas.append(nova_peca_dict)

        manifesto = {"marca": marca["slug"], "codigo": cod_lote, "nome": nome_lote, "pecas": catalogo_pecas}
        manifesto_canonico = _canonical_json(manifesto)
        manifesto_hash = hashlib.sha256(manifesto_canonico.encode("utf-8")).hexdigest()
        agora = utc_now_iso()

        conn.execute("BEGIN IMMEDIATE")
        if not lote_existente:
            cur_l = conn.execute(
                """
                INSERT INTO lotes (marca_id, codigo, nome, resumo, criado_em, atualizado_em)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (marca_id, cod_lote, nome_lote, f"{len(catalogo_pecas)} peça(s) via Estúdio Web", agora, agora),
            )
            lote_id = int(cur_l.lastrowid)
        else:
            lote_id = int(lote_existente["id"])

        if rev_atual and {**json.loads(rev_atual["manifesto_json"]), "versao": 0} == {**manifesto, "versao": 0}:
            conn.commit()
            return {
                "lote_id": lote_id,
                "revisao_id": int(rev_atual["id"]),
                "revisao_numero": int(rev_atual["numero"]),
                "codigo_peca": cod_peca,
                "idempotente": True,
            }
        if conn.execute("SELECT 1 FROM lote_revisoes WHERE lote_id = ? AND manifesto_hash = ?", (lote_id, manifesto_hash)).fetchone():
            # Voltar ao que uma versão antiga dizia também é mudar: nasce outra, sem ok, com o número dela no hash.
            manifesto_canonico = _canonical_json({**manifesto, "versao": prox_rev_num})
            manifesto_hash = hashlib.sha256(manifesto_canonico.encode("utf-8")).hexdigest()

        cur_r = conn.execute(
            """
            INSERT INTO lote_revisoes (
                lote_id, numero, rotulo, manifesto_hash, manifesto_json,
                origem_revisao, status, criado_em
            ) VALUES (?, ?, ?, ?, ?, 'estudio_web', 'aguardando_decisao', ?)
            """,
            (
                lote_id,
                prox_rev_num,
                f"r{prox_rev_num}",
                manifesto_hash,
                manifesto_canonico,
                agora,
            ),
        )
        rev_id = int(cur_r.lastrowid)

        for p_item in catalogo_pecas:
            conn.execute(
                """
                INSERT INTO lote_pecas (
                    revisao_id, codigo_peca, ordem, titulo, formato,
                    redes_json, legendas_json, texto_alternativo, srt, direitos,
                    acao_desejada, agendado_para, arquivos_json,
                    primeiro_comentario, evergreen, pilar_editorial, gancho_tag, feito_com_ia
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rev_id,
                    p_item["codigo_peca"],
                    p_item["ordem"],
                    p_item["titulo"],
                    p_item["formato"],
                    _canonical_json(p_item["redes"]),
                    _canonical_json(p_item["legendas"]),
                    p_item["texto_alternativo"],
                    p_item["srt"],
                    p_item["direitos"],
                    p_item["acao_desejada"],
                    p_item["agendado_para"],
                    _canonical_json(p_item["arquivos"]),
                    p_item["primeiro_comentario"],
                    int(p_item["evergreen"]),
                    p_item["pilar_editorial"],
                    p_item["gancho_tag"],
                    int("feito_com_ia" in p_item),
                ),
            )

        conn.execute(
            "UPDATE lotes SET revisao_atual_id = ?, resumo = ?, atualizado_em = ? WHERE id = ?",
            (rev_id, f"{len(catalogo_pecas)} peça(s) · Estúdio Web", agora, lote_id),
        )
        conn.commit()

    return {
        "lote_id": lote_id,
        "revisao_id": rev_id,
        "revisao_numero": prox_rev_num,
        "codigo_peca": cod_peca,
        "idempotente": False,
    }


def consultar_grade_3x3_instagram(cfg: AppConfig, sessao: SessaoAtiva, marca_slug: str) -> list[dict[str, Any]]:
    """Retorna até 9 células (próximos posts agendados/em revisão no topo + últimos publicados) p/ preview 3x3."""
    with connect(cfg.db_path) as conn:
        marca = _exigir_leitura_marca(conn, sessao, marca_slug)
        rows = conn.execute(
            """
            SELECT l.id AS lote_id, l.revisao_atual_id AS revisao_id,
                   p.id AS peca_id, p.codigo_peca, p.titulo, p.formato, p.redes_json,
                   p.arquivos_json, p.agendado_para,
                   r.status AS revisao_status,
                   (SELECT o.status FROM ordens_envio o
                     WHERE o.peca_id = p.id AND o.revisao_id = r.id
                       AND o.rede_slug = 'instagram'
                       AND o.status NOT IN ('removida', 'substituida', 'cancelada')
                     ORDER BY o.id DESC LIMIT 1) AS ordem_status
              FROM lotes l
              JOIN lote_revisoes r ON r.id = l.revisao_atual_id
              JOIN lote_pecas p ON p.revisao_id = r.id
             WHERE l.marca_id = ?
             ORDER BY COALESCE(p.agendado_para, r.criado_em) DESC, p.ordem DESC
             LIMIT 36
            """,
            (int(marca["id"]),),
        ).fetchall()

    celulas: list[dict[str, Any]] = []
    for r in rows:
        if eh_formato_story(r["formato"]):
            continue
        redes_p = [normalizar_slug_rede(x) or x for x in json.loads(r["redes_json"] or "[]")]
        if redes_p and "instagram" not in redes_p:
            continue
        arqs = json.loads(r["arquivos_json"] or "[]")
        if not arqs:
            continue
        arq0 = arqs[0]
        ost = r["ordem_status"]
        estado = "publicada" if ost == "publicada" else ("agendada" if ost in ("intencao", "aceita", "reservada") else "previa")
        celulas.append(
            {
                "lote_id": int(r["lote_id"]),
                "revisao_id": int(r["revisao_id"]),
                "codigo_peca": r["codigo_peca"],
                "titulo": r["titulo"],
                "formato": r["formato"],
                "estado": estado,
                "slides": len(arqs),
                "is_video": str(arq0.get("mime_type") or "").startswith("video/"),
                "thumb_url": f"/lotes/{r['lote_id']}/revisoes/{r['revisao_id']}/pecas/{r['codigo_peca']}/arquivos/0",
            }
        )
        if len(celulas) >= 9:
            break
    return celulas


def sugerir_melhores_horarios_marca(cfg: AppConfig, sessao: SessaoAtiva, marca_slug: str) -> list[dict[str, Any]]:
    """Calcula janelas de maior tração real em metricas_posts (ou janelas base do fuso da marca)."""
    from app.ordens import formatar_horario_marca  # ordens já importa este módulo

    with connect(cfg.db_path) as conn:
        marca = _exigir_leitura_marca(conn, sessao, marca_slug)
        rows = conn.execute(
            """
            SELECT o.publicada_em, o.agendado_para,
                   SUM(
                       CASE
                           WHEN lower(m.nome_metrica_nativa) IN ('saves', 'salvamentos', 'shares', 'compartilhamentos') THEN m.valor * 12
                           WHEN lower(m.nome_metrica_nativa) IN ('comments', 'comentarios') THEN m.valor * 8
                           WHEN lower(m.nome_metrica_nativa) IN ('likes', 'curtidas') THEN m.valor * 4
                           ELSE m.valor
                       END
                   ) AS score
              FROM ordens_envio o
              JOIN metricas_posts m ON m.ordem_id = o.id
             WHERE o.marca_id = ? AND o.status = 'publicada'
             GROUP BY o.id
            """,
            (int(marca["id"]),),
        ).fetchall()

    por_hora: dict[str, list[int]] = {}
    for r in rows:
        local = formatar_horario_marca(r["publicada_em"] or r["agendado_para"], marca["fuso_horario"])[1]
        if local:
            hh = local[11:13] + ":00"
            por_hora.setdefault(hh, []).append(int(r["score"] or 0))

    if por_hora:
        ranking = sorted(
            ((hh, round(sum(vals) / len(vals)), len(vals)) for hh, vals in por_hora.items()),
            key=lambda x: (-x[1], x[0]),
        )[:3]
        return [{"horario": hh, "origem": "historico_real", "amostras": n, "score_medio": sc} for hh, sc, n in ranking]

    return [
        {"horario": "08:30", "origem": "referencia_editorial", "amostras": 0, "score_medio": 0},
        {"horario": "12:15", "origem": "referencia_editorial", "amostras": 0, "score_medio": 0},
        {"horario": "19:00", "origem": "referencia_editorial", "amostras": 0, "score_medio": 0},
    ]


def listar_fila_evergreen_marca(cfg: AppConfig, sessao: SessaoAtiva, marca_slug: str) -> list[dict[str, Any]]:
    """Lista peças marcadas como evergreen para reciclagem inteligente de conteúdo."""
    with connect(cfg.db_path) as conn:
        marca = _exigir_leitura_marca(conn, sessao, marca_slug)
        rows = conn.execute(
            """
            SELECT l.id AS lote_id, l.codigo AS lote_codigo, r.id AS revisao_id,
                   p.codigo_peca, p.titulo, p.formato, p.pilar_editorial, p.gancho_tag,
                   MAX(o.publicada_em) AS ultima_publicacao
              FROM lotes l
              JOIN lote_revisoes r ON r.id = l.revisao_atual_id
              JOIN lote_pecas p ON p.revisao_id = r.id
              LEFT JOIN ordens_envio o ON o.peca_id = p.id AND o.status = 'publicada'
             WHERE l.marca_id = ? AND p.evergreen = 1
             GROUP BY p.id
             ORDER BY COALESCE(MAX(o.publicada_em), '0000') ASC, p.id DESC
             LIMIT 12
            """,
            (int(marca["id"]),),
        ).fetchall()
    return [dict(r) for r in rows]
