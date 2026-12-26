"""Link de revisão sem login (/revisao/<token>), que comenta e pede ajuste, e comparação entre versões."""
from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import re
import secrets
import time
from pathlib import Path
from typing import Any, Callable

from app.auth import SessaoAtiva
from app.autorizacao import pessoa_decide
from app.config import AppConfig
from app.db import connect, eh_id, utc_now_iso
from app.redes_catalogo import normalizar_slug_rede
from app.lotes import (
    ACAO_PARA_STATUS,
    AcessoNegadoLoteErro,
    LoteErro,
    LoteValidacaoErro,
)

TOKEN_RE = re.compile(r"^([a-f0-9]{24})\.([a-f0-9]{64})$")
# Aprovar é sempre com login. O link nunca dá nem devolve um ok; pedir ajuste só pode segurar o post.
ACOES_DO_LINK = ("comentario", "pedir_ajuste")
TIMESTAMP_STR_RE = re.compile(r"^(?:(\d{1,2}):)?([0-5]?\d)$")


class RevisaoExternaErro(LoteErro):
    """Link externo inválido, expirado ou revogado."""


def _assinar_jti(cfg: AppConfig, jti: str, lote_id: int, revisao_id: int, expira_em: int) -> str:
    chave = bytes.fromhex(cfg.load_secrets()["session_hmac"])
    msg = f"revisao-externa:v1:{jti}:{lote_id}:{revisao_id}:{expira_em}".encode("utf-8")
    return hmac.new(chave, msg, hashlib.sha256).hexdigest()


def csrf_revisao_externa(cfg: AppConfig, token: str) -> str:
    chave = bytes.fromhex(cfg.load_secrets()["session_hmac"])
    return hmac.new(chave, f"revisao-externa-csrf:v1:{token}".encode("utf-8"), hashlib.sha256).hexdigest()


def parse_timestamp_video(raw: str | None) -> int | None:
    s = (raw or "").strip()
    if not s:
        return None
    if eh_id(s):
        return min(int(s), 86400)
    m = TIMESTAMP_STR_RE.fullmatch(s)
    if not m:
        raise LoteValidacaoErro("Minutagem inválida (use MM:SS, ex.: 00:08).")
    mins = int(m.group(1) or 0)
    secs = int(m.group(2))
    return mins * 60 + secs


def fmt_timestamp_video(seg: int | None) -> str:
    if seg is None or seg < 0:
        return ""
    m, s = divmod(int(seg), 60)
    return f"{m:02d}:{s:02d}"


def criar_link_revisao_externa(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    destinatario_nome: str,
    ttl_horas: int = 72,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cria um link sem login para a versão atual do lote. Só aprovador cria, porque ele mostra o post para fora."""
    if not sessao.pode_decidir:
        raise AcessoNegadoLoteErro("Só quem aprova pode criar um link de revisão.")
    dest = (destinatario_nome or "").strip()[:80]
    if len(dest) < 2:
        raise LoteValidacaoErro("Diga para quem é o link.")
    ttl_h = max(1, min(int(ttl_horas or 72), 24 * 30))

    with connect(cfg.db_path) as conn:
        lote = conn.execute("SELECT * FROM lotes WHERE id = ?", (int(lote_id),)).fetchone()
        if not lote or not lote["revisao_atual_id"]:
            raise LoteErro("Lote não encontrado.")
        if int(lote["marca_id"]) not in sessao.marca_ids:
            raise AcessoNegadoLoteErro("Sem acesso a esta marca.")
        revisao_id = int(lote["revisao_atual_id"])
        jti = secrets.token_hex(12)
        expira_em = int(clock()) + ttl_h * 3600
        sig = _assinar_jti(cfg, jti, int(lote_id), revisao_id, expira_em)
        sig_hash = hashlib.sha256(sig.encode("ascii")).hexdigest()
        agora = utc_now_iso()
        conn.execute(
            """
            INSERT INTO aprovacao_links_externos (
                jti, marca_id, lote_id, revisao_id, destinatario_nome,
                token_hmac_sha256, expira_em, criado_por_username, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                jti,
                int(lote["marca_id"]),
                int(lote_id),
                revisao_id,
                dest,
                sig_hash,
                expira_em,
                sessao.username,
                agora,
            ),
        )
    token = f"{jti}.{sig}"
    return {
        "jti": jti,
        "token": token,
        "url": f"{cfg.public_url.rstrip('/')}/revisao/{token}",
        "destinatario_nome": dest,
        "revisao_id": revisao_id,
        "expira_em": expira_em,
    }


def url_link_revisao(cfg: AppConfig, sessao: SessaoAtiva, *, lote_id: int, jti: str) -> str | None:
    """Remonta o endereço a partir do identificador, para o link inteiro não viajar na barra do navegador."""
    if not sessao.pode_decidir:
        return None
    with connect(cfg.db_path) as conn:
        r = conn.execute(
            "SELECT * FROM aprovacao_links_externos WHERE lote_id = ? AND jti = ? AND revogado_em IS NULL",
            (int(lote_id), jti or ""),
        ).fetchone()
    if not r or int(r["marca_id"]) not in sessao.marca_ids:
        return None
    sig = _assinar_jti(cfg, r["jti"], int(r["lote_id"]), int(r["revisao_id"]), int(r["expira_em"]))
    return f"{cfg.public_url.rstrip('/')}/revisao/{r['jti']}.{sig}"


def revogar_link_revisao_externa(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    jti: str,
) -> None:
    if not sessao.pode_decidir:
        raise AcessoNegadoLoteErro("Só quem aprova pode revogar um link de revisão.")
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM aprovacao_links_externos WHERE lote_id = ? AND jti = ?",
            (int(lote_id), (jti or "").strip()),
        ).fetchone()
        if not row:
            raise LoteErro("Link de revisão não encontrado.")
        if int(row["marca_id"]) not in sessao.marca_ids:
            raise AcessoNegadoLoteErro("Sem acesso a esta marca.")
        conn.execute(
            "UPDATE aprovacao_links_externos SET revogado_em = ? WHERE id = ?",
            (utc_now_iso(), int(row["id"])),
        )


def listar_links_revisao_lote(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    clock: Callable[[], float] = time.time,
) -> list[dict[str, Any]]:
    agora_ts = int(clock())
    with connect(cfg.db_path) as conn:
        lote = conn.execute("SELECT id, marca_id, revisao_atual_id FROM lotes WHERE id = ?", (int(lote_id),)).fetchone()
        if not lote or int(lote["marca_id"]) not in sessao.marca_ids:
            return []
        rows = conn.execute(
            """
            SELECT jti, revisao_id, destinatario_nome, expira_em, revogado_em,
                   usos_count, ultimo_uso_em, criado_por_username, criado_em
              FROM aprovacao_links_externos
             WHERE lote_id = ?
             ORDER BY id DESC LIMIT 12
            """,
            (int(lote_id),),
        ).fetchall()
        validos = {r["jti"] for r in rows if pessoa_decide(conn, lote["marca_id"], username=r["criado_por_username"])}
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["ativo"] = (r["jti"] in validos) and (r["revogado_em"] is None) and (int(r["expira_em"]) > agora_ts) and (int(r["revisao_id"]) == int(lote["revisao_atual_id"] or 0))
        out.append(item)
    return out


def validar_token_revisao_externa(
    cfg: AppConfig,
    token: str,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    m = TOKEN_RE.fullmatch((token or "").strip())
    if not m:
        raise RevisaoExternaErro("Link de revisão inválido.")
    jti, sig_enviado = m.group(1), m.group(2)

    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT lnk.*, m.slug AS marca_slug, m.nome AS marca_nome,
                   l.codigo AS lote_codigo, l.nome AS lote_nome, l.revisao_atual_id,
                   r.numero AS revisao_numero, r.rotulo AS revisao_rotulo, r.status AS revisao_status
              FROM aprovacao_links_externos lnk
              JOIN marcas m ON m.id = lnk.marca_id
              JOIN lotes l ON l.id = lnk.lote_id
              JOIN lote_revisoes r ON r.id = lnk.revisao_id
             WHERE lnk.jti = ?
            """,
            (jti,),
        ).fetchone()
        criador_decide = bool(row) and pessoa_decide(conn, row["marca_id"], username=row["criado_por_username"])
    if not row:
        raise RevisaoExternaErro("Link de revisão não encontrado.")
    if row["revogado_em"] is not None:
        raise RevisaoExternaErro("Este link de revisão foi revogado.")
    if int(row["expira_em"]) <= int(clock()):
        raise RevisaoExternaErro("Este link de revisão expirou.")

    sig_esperado = _assinar_jti(
        cfg,
        jti,
        int(row["lote_id"]),
        int(row["revisao_id"]),
        int(row["expira_em"]),
    )
    sig_env_hash = hashlib.sha256(sig_enviado.encode("ascii")).hexdigest()
    if not hmac.compare_digest(sig_esperado, sig_enviado) or not hmac.compare_digest(sig_env_hash, row["token_hmac_sha256"]):
        raise RevisaoExternaErro("Assinatura do link inválida.")
    if not criador_decide:
        raise RevisaoExternaErro("Este link de revisão não vale mais. Peça um novo a quem enviou.")

    return dict(row)


def _diff_palavras(antigo: str, novo: str) -> list[dict[str, str]]:
    toks_a = re.findall(r"\S+|\s+", antigo or "")
    toks_b = re.findall(r"\S+|\s+", novo or "")
    sm = difflib.SequenceMatcher(a=toks_a, b=toks_b, autojunk=False)
    segmentos: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            segmentos.append({"op": "eq", "txt": "".join(toks_a[i1:i2])})
        elif tag == "delete":
            segmentos.append({"op": "del", "txt": "".join(toks_a[i1:i2])})
        elif tag == "insert":
            segmentos.append({"op": "ins", "txt": "".join(toks_b[j1:j2])})
        elif tag == "replace":
            segmentos.append({"op": "del", "txt": "".join(toks_a[i1:i2])})
            segmentos.append({"op": "ins", "txt": "".join(toks_b[j1:j2])})
    return segmentos


def _nomes_do_que_mudou(antes: dict[str, Any], agora: dict[str, Any], fuso: str) -> list[str]:
    """O que ficou diferente no post, no nome que a pessoa usa."""
    from app.ordens import OrdemValidacaoErro, parse_agendado_para  # ordens importa módulos que usam este

    def hora(peca: dict[str, Any]) -> str:
        try:
            return parse_agendado_para(peca["agendado_para"], fuso) or ""
        except OrdemValidacaoErro:
            return str(peca["agendado_para"])

    def ler(peca: dict[str, Any], campo: str) -> Any:
        return json.loads(peca[campo] or "null")

    nomes = []
    # O Estúdio guarda a legenda como “padrao”: trocar só o rótulo da rede não é mudança de texto.
    if set((ler(antes, "legendas_json") or {}).values()) != set((ler(agora, "legendas_json") or {}).values()):
        nomes.append("o texto")
    midias = [[a.get("sha256") for a in ler(p, "arquivos_json") or []] for p in (antes, agora)]
    if midias[0] != midias[1]:
        video = any(str(a.get("mime_type") or "").startswith("video/") for a in ler(agora, "arquivos_json") or [])
        nomes.append("as imagens" if len(midias[1]) > 1 else ("o vídeo" if video else "a imagem"))
    for campo, nome in (
        ("titulo", "o título"), ("formato", "o formato"), ("primeiro_comentario", "o primeiro comentário"),
    ):
        if (antes[campo] or "") != (agora[campo] or ""):
            nomes.append(nome)
    if hora(antes) != hora(agora):
        nomes.append("o horário")
    redes = [{normalizar_slug_rede(r) or r for r in ler(p, "redes_json") or []} for p in (antes, agora)]
    if redes[0] != redes[1]:
        nomes.append("as redes")
    if antes["feito_com_ia"] != agora["feito_com_ia"]:
        nomes.append("o rótulo de IA")
    return nomes


def calcular_diff_revisoes(db_path: Path, lote_id: int, revisao_id: int, *, base_id: int | None = None) -> dict[str, Any]:
    """Compara a revisão com a imediatamente anterior do mesmo lote, ou com `base_id`."""
    with connect(db_path) as conn:
        rev_atual = conn.execute(
            "SELECT id, numero, rotulo FROM lote_revisoes WHERE id = ? AND lote_id = ?",
            (int(revisao_id), int(lote_id)),
        ).fetchone()
        if not rev_atual or int(rev_atual["numero"]) <= 1:
            return {"tem_anterior": False, "pecas": {}}
        rev_ant = conn.execute(
            """
            SELECT id, numero, rotulo FROM lote_revisoes
             WHERE lote_id = ? AND numero < ? AND (? IS NULL OR id = ?)
             ORDER BY numero DESC LIMIT 1
            """,
            (int(lote_id), int(rev_atual["numero"]), base_id, base_id),
        ).fetchone()
        if not rev_ant:
            return {"tem_anterior": False, "pecas": {}}

        atuais = {
            r["codigo_peca"]: dict(r)
            for r in conn.execute("SELECT * FROM lote_pecas WHERE revisao_id = ?", (int(rev_atual["id"]),)).fetchall()
        }
        anteriores = {
            r["codigo_peca"]: dict(r)
            for r in conn.execute("SELECT * FROM lote_pecas WHERE revisao_id = ?", (int(rev_ant["id"]),)).fetchall()
        }

        fuso = conn.execute(
            "SELECT m.fuso_horario FROM lotes l JOIN marcas m ON m.id = l.marca_id WHERE l.id = ?", (int(lote_id),)
        ).fetchone()["fuso_horario"]

    pecas_diff: dict[str, dict[str, Any]] = {}
    mudancas_total = 0
    for cod, p_cur in atuais.items():
        p_old = anteriores.get(cod)
        if not p_old:
            mudancas_total += 1
            pecas_diff[cod] = {"status": "nova", "midia_mudou": True, "legenda_mudou": True, "tokens": [],
                               "titulo": p_cur["titulo"], "mudou": ["o post"]}
            continue
        shas_cur = [a.get("sha256") for a in json.loads(p_cur["arquivos_json"] or "[]")]
        shas_old = [a.get("sha256") for a in json.loads(p_old["arquivos_json"] or "[]")]
        midia_mudou = shas_cur != shas_old

        legs_cur = json.loads(p_cur["legendas_json"] or "{}")
        legs_old = json.loads(p_old["legendas_json"] or "{}")
        txt_cur = next(iter(legs_cur.values()), "")
        txt_old = next(iter(legs_old.values()), "")
        leg_mudou = txt_cur != txt_old
        status = "alterada" if (midia_mudou or leg_mudou or p_cur["titulo"] != p_old["titulo"]) else "inalterada"
        if status != "inalterada":
            mudancas_total += 1
        pecas_diff[cod] = {
            "status": status,
            "midia_mudou": midia_mudou,
            "legenda_mudou": leg_mudou,
            "tokens": _diff_palavras(txt_old, txt_cur) if leg_mudou else [],
            "titulo": p_cur["titulo"],
            "mudou": _nomes_do_que_mudou(p_old, p_cur, fuso),
        }

    return {
        "tem_anterior": True,
        "revisao_anterior_rotulo": rev_ant["rotulo"],
        "revisao_atual_rotulo": rev_atual["rotulo"],
        "mudancas_total": mudancas_total,
        "pecas": pecas_diff,
        "saiu": sorted(set(anteriores) - set(atuais)),
    }


def listar_comentarios_revisao(db_path: Path, revisao_id: int) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT c.*, p.codigo_peca, p.titulo AS titulo_peca
              FROM revisao_comentarios c
              LEFT JOIN lote_pecas p ON p.id = c.peca_id
             WHERE c.revisao_id = ?
             ORDER BY c.id ASC
            """,
            (int(revisao_id),),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["timestamp_fmt"] = fmt_timestamp_video(r["timestamp_seg"])
        out.append(d)
    return out


def consultar_contexto_revisao_externa(
    cfg: AppConfig,
    token: str,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    lnk = validar_token_revisao_externa(cfg, token, clock=clock)
    revisao_id = int(lnk["revisao_id"])
    lote_id = int(lnk["lote_id"])

    with connect(cfg.db_path) as conn:
        pecas_rows = conn.execute(
            """
            SELECT p.*,
                   EXISTS(SELECT 1 FROM aprovacoes_peca ap WHERE ap.peca_id = p.id) AS aprovada_peca
              FROM lote_pecas p
             WHERE p.revisao_id = ?
             ORDER BY p.ordem, p.id
            """,
            (revisao_id,),
        ).fetchall()

    pecas: list[dict[str, Any]] = []
    for r in pecas_rows:
        d = dict(r)
        d["redes"] = json.loads(r["redes_json"] or "[]")
        d["legendas"] = json.loads(r["legendas_json"] or "{}")
        d["arquivos"] = json.loads(r["arquivos_json"] or "[]")
        d["aprovada"] = bool(r["aprovada_peca"]) or lnk["revisao_status"] in ("aprovado", "aprovado_para_publicar")
        pecas.append(d)

    diff_info = calcular_diff_revisoes(cfg.db_path, lote_id, revisao_id)
    comentarios = listar_comentarios_revisao(cfg.db_path, revisao_id)

    return {
        "link": lnk,
        "pecas": pecas,
        "diff": diff_info,
        "comentarios": comentarios,
        "revisao_vigente": int(lnk["revisao_atual_id"] or 0) == revisao_id,
    }


def registrar_interacao_revisao_externa(
    cfg: AppConfig,
    token: str,
    *,
    acao: str,
    codigo_peca: str = "",
    texto: str = "",
    timestamp_str: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra comentário ou pedido de ajuste de quem abriu o link."""
    lnk = validar_token_revisao_externa(cfg, token, clock=clock)
    if int(lnk["revisao_atual_id"] or 0) != int(lnk["revisao_id"]):
        raise RevisaoExternaErro("Já existe uma versão mais nova deste post. Peça o link atualizado.")

    acao_limpa = (acao or "").strip().lower()
    if acao_limpa in ("aprovar_peca", "aprovar_lote"):
        raise LoteValidacaoErro("Este link não aprova. Quem aprova entra no painel com a própria senha.")
    if acao_limpa not in ACOES_DO_LINK:
        raise LoteValidacaoErro("Ação inválida.")
    txt_limpo = (texto or "").strip()[:1000]
    if not txt_limpo:
        raise LoteValidacaoErro("Escreva o comentário ou o que precisa mudar.")
    ts_seg = parse_timestamp_video(timestamp_str)

    revisao_id = int(lnk["revisao_id"])
    lote_id = int(lnk["lote_id"])
    autor_label = f"{lnk['destinatario_nome']} (pelo link)"
    agora = utc_now_iso()

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        atual = conn.execute(
            """SELECT l.revisao_atual_id, u.id AS criador_id
                 FROM lotes l JOIN usuarios u ON u.username = ? WHERE l.id = ?""",
            (lnk["criado_por_username"], lote_id),
        ).fetchone()
        if not atual or int(atual["revisao_atual_id"] or 0) != revisao_id:
            raise RevisaoExternaErro("Já existe uma versão mais nova deste post. Peça o link atualizado.")
        peca_id: int | None = None
        if codigo_peca:
            p_row = conn.execute(
                "SELECT id FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = ?",
                (revisao_id, codigo_peca.strip()),
            ).fetchone()
            if not p_row:
                raise LoteValidacaoErro("Peça não encontrada nesta revisão.")
            peca_id = int(p_row["id"])

        conn.execute(
            """
            INSERT INTO revisao_comentarios (
                revisao_id, peca_id, autor_nome, autor_tipo, timestamp_seg, acao, texto, criado_em
            ) VALUES (?, ?, ?, 'socio_link', ?, ?, ?, ?)
            """,
            (revisao_id, peca_id, lnk["destinatario_nome"], ts_seg, acao_limpa, txt_limpo, agora),
        )

        if acao_limpa == "pedir_ajuste":
            conn.execute(
                "UPDATE lote_revisoes SET status = ? WHERE id = ?", (ACAO_PARA_STATUS["pedir_ajuste"], revisao_id)
            )
            conn.execute(
                """
                INSERT INTO decisoes_lote (
                    lote_id, revisao_id, usuario_id, username, quando, acao, comentario
                ) VALUES (?, ?, ?, ?, ?, 'pedir_ajuste', ?)
                """,
                (lote_id, revisao_id, int(atual["criador_id"]), autor_label[:80], agora, txt_limpo),
            )

        conn.execute(
            "UPDATE aprovacao_links_externos SET usos_count = usos_count + 1, ultimo_uso_em = ? WHERE id = ?",
            (agora, int(lnk["id"])),
        )
        conn.commit()

    return {"ok": True, "acao": acao_limpa}


def resolver_midia_revisao_externa(
    cfg: AppConfig,
    token: str,
    *,
    codigo_peca: str,
    indice: int,
    clock: Callable[[], float] = time.time,
) -> tuple[Path, str]:
    lnk = validar_token_revisao_externa(cfg, token, clock=clock)
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT arquivos_json FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = ?",
            (int(lnk["revisao_id"]), codigo_peca.strip()),
        ).fetchone()
    if not row:
        raise RevisaoExternaErro("Mídia não encontrada nesta revisão.")
    arqs = json.loads(row["arquivos_json"] or "[]")
    if indice < 0 or indice >= len(arqs):
        raise RevisaoExternaErro("Índice de arquivo inválido.")
    arq = arqs[indice]
    sha = str(arq.get("sha256") or "")
    ext = str(arq.get("ext") or "")
    candidato = (cfg.media_dir / lnk["marca_slug"] / f"{sha}{ext}").resolve()
    if not candidato.is_relative_to(cfg.media_dir.resolve()) or not candidato.is_file():
        raise RevisaoExternaErro("Arquivo de mídia indisponível.")
    return candidato, str(arq.get("mime_type") or "application/octet-stream")
