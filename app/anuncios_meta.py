"""Operação governada de campanhas Meta Ads (domínio, segurança, revisões e gateway de escrita).

Princípios arquiteturais e de segurança:
- Gateway de escrita (`ads_management`) estritamente separado do conector de leitura
  (`conectores_integracao` provedor `meta_ads` / `ads_read`), que permanece intocado.
- Credencial de escrita cifrada em repouso com AES-256-GCM e AAD vinculado à marca dona
  e à conta real `act_<digitos>` cujo conector `meta_ads` legítimo já esteja ativo.
- Vínculo exclusivo de Página Meta autorizada a UM produto por aprovador com escopo na
  marca dona e no produto destino; sem reutilizar token de Instagram/postagem.
- Revisões imutáveis com fingerprint SHA-256, aprovação explícita vinculada à ação,
  revisão, conta, produto, teto total vitalício, período e quantidade de peças.
- Operações nativas com trava transacional (`BEGIN IMMEDIATE`), chave de idempotência,
  checkpoint individual de cada ID criado e tratamento conservador de timeout ambíguo
  (`ErroMetaAds.incerto=True` -> `pendente_conciliacao`, sem reenvio às cegas).
- Ativação sempre de baixo para cima (anúncios -> conjunto -> campanha por último)
  somente após confirmar remotamente pai PAUSED, orçamento LIFETIME exato, datas não
  vencidas, IDs, conta e ausência de filhos extras.
- Campanhas criadas aqui são atribuídas automaticamente por ID em
  `trafego_campanha_atribuicoes`, refletindo sem mapeamento manual no sync 24h read-only.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.ads_alcada import alcada_ativa, conta_habilitada
from app import meta_vigencia
from app.atribuicao_midia import (
    normalizar_campanha_id_midia,
    normalizar_conta_id_midia,
)
from app.auth import SessaoAtiva, listar_marcas_usuario
from app.autorizacao import derrubar_ok_de_anuncio, imagem_sem_direito, ok_de_anuncio_caiu
from app.config import AppConfig, ConfigErro
from app.cripto import CriptoErro, cifrar_segredo, decifrar_segredo
from app.db import connect
from app.estudio import inspecionar_midia_bytes
from app.marcas import obter_marca_por_slug
from app.publicos_meta import (
    PublicoMetaErro,
    catalogo_da_marca,
    lista_liberada,
    ocultar_listas_alheias,
    resolver_publico,
)

# --- Constantes e catálogo comprovado (falha fechada para combinações não validadas) ---

MAX_IMAGEM_BYTES = 15 * 1024 * 1024   # 15 MiB
MAX_VIDEO_BYTES = 100 * 1024 * 1024   # 100 MiB
MAX_VARIANTES_CAMPANHA = 10
MIN_ORCAMENTO_CENTAVOS = 500          # R$ 5,00 mínimo vitalício
MAX_ORCAMENTO_CENTAVOS = 50_000_000   # R$ 500.000,00 teto de segurança contra erro de digitação
MIN_DURACAO_SEGUNDOS = 3600           # 1 hora mínima de veiculação
# Uma operação normal termina em poucos minutos. Passou disto, o processo caiu e alguém precisa conferir.
OPERACAO_PARADA_SEGUNDOS = 1800

CATEGORIA_ESPECIAL_PERMITIDA = "nenhuma"
SEM_RESPOSTA_CATEGORIA = "sem_resposta"
CATEGORIAS_ESPECIAIS = {
    "credito": "crédito ou serviço financeiro",
    "emprego": "emprego",
    "moradia": "moradia",
    "politica": "política ou tema social",
}

OBJETIVOS_CATALOGO: dict[str, dict[str, Any]] = {
    "trafego": {
        "rotulo": "Tráfego para o site",
        "descricao": "Cliques no link para uma página HTTPS do produto.",
        "exige_pixel": False,
        "exige_app": False,
        "eventos": (),
        "cta_padrao": "LEARN_MORE",
        "ctas_validos": ("LEARN_MORE", "SHOP_NOW", "SIGN_UP", "SUBSCRIBE", "DOWNLOAD", "CONTACT_US"),
    },
    "vendas": {
        "rotulo": "Vendas no site (Pixel)",
        "descricao": "Conversões no site medidas por Pixel Meta configurado.",
        "exige_pixel": True,
        "exige_app": False,
        "eventos": ("PURCHASE", "INITIATE_CHECKOUT", "ADD_TO_CART", "COMPLETE_REGISTRATION"),
        "cta_padrao": "SHOP_NOW",
        "ctas_validos": ("SHOP_NOW", "LEARN_MORE", "SIGN_UP", "SUBSCRIBE"),
    },
    "leads": {
        "rotulo": "Leads no site (Pixel)",
        "descricao": "Cadastros na página do produto medidos por Pixel (não usa formulário instantâneo nativo).",
        "exige_pixel": True,
        "exige_app": False,
        "eventos": ("LEAD", "COMPLETE_REGISTRATION", "SUBMIT_APPLICATION", "SCHEDULE"),
        "cta_padrao": "SIGN_UP",
        "ctas_validos": ("LEARN_MORE", "SIGN_UP", "CONTACT_US", "GET_QUOTE", "SUBSCRIBE", "DOWNLOAD"),
    },
    "instalacoes": {
        "rotulo": "Instalações de aplicativo",
        "descricao": "Instalações direcionadas à App Store ou Google Play com App ID Meta.",
        "exige_pixel": False,
        "exige_app": True,
        "eventos": (),
        "cta_padrao": "INSTALL_MOBILE_APP",
        "ctas_validos": ("INSTALL_MOBILE_APP", "DOWNLOAD", "LEARN_MORE"),
    },
}

OBJETIVOS_NAO_SUPORTADOS_LISTA: tuple[str, ...] = (
    "Reconhecimento / Alcance / Visualizações de vídeo (fora do escopo atual)",
    "Engajamento e Mensagens (WhatsApp / Direct / Messenger)",
    "Formulário instantâneo nativo da Meta (Lead Form)",
    "Catálogo de produtos (Advantage+ Shopping / DPA)",
    "Categorias especiais de anúncio (Crédito, Emprego, Moradia, Política)",
    "Orçamento diário sem data de término (exige sempre orçamento total vitalício com fim)",
)

CTAS_SUPORTADOS: dict[str, str] = {
    "LEARN_MORE": "Saiba mais",
    "SHOP_NOW": "Comprar agora",
    "SIGN_UP": "Cadastre-se",
    "SUBSCRIBE": "Assinar",
    "DOWNLOAD": "Baixar",
    "INSTALL_MOBILE_APP": "Instalar aplicativo",
    "GET_QUOTE": "Solicitar orçamento",
    "CONTACT_US": "Fale conosco",
}
# Botões que o Social reconhece quando alguém troca no Gerenciador da Meta.
BOTOES_TROCADOS_ACEITOS: dict[str, str] = {**CTAS_SUPORTADOS, "SEE_DETAILS": "Ver detalhes"}

EVENTOS_ROTULOS: dict[str, str] = {
    "PURCHASE": "Compra (PURCHASE)",
    "INITIATE_CHECKOUT": "Início de checkout (INITIATE_CHECKOUT)",
    "ADD_TO_CART": "Adição ao carrinho (ADD_TO_CART)",
    "COMPLETE_REGISTRATION": "Cadastro concluído (COMPLETE_REGISTRATION)",
    "LEAD": "Lead no site (LEAD)",
    "SUBMIT_APPLICATION": "Envio de solicitação (SUBMIT_APPLICATION)",
    "SCHEDULE": "Agendamento (SCHEDULE)",
}

STATUS_CAMPANHA_ROTULOS: dict[str, str] = {
    "rascunho": "Rascunho",
    "publicando": "Indo para a Meta",
    "pausada": "Pausada",
    "ativando": "Ativando na Meta",
    "ativa": "Ativa na Meta",
    "pausando": "Pausando na Meta",
    "ajustando": "Aplicando ajuste",
    "pendente_conciliacao": "Precisa de você",
    "erro": "Encerrado sem concluir",
}

ACOES_APROVACAO_ROTULOS: dict[str, str] = {
    "publicar_pausada": "Publicar estrutura pausada na Meta",
    "ativar": "Ativar veiculação na Meta",
    "retomar": "Retomar veiculação na Meta",
    "aplicar_ajuste": "Aplicar ajuste no conjunto pausado",
}

_PAIS_RE = re.compile(r"^[A-Z]{2}$")
_NUM_ID_RE = re.compile(r"^\d{5,32}$")
_LOJA_HOSTS_PERMITIDOS = (
    "apps.apple.com",
    "itunes.apple.com",
    "play.google.com",
)
# EAA e IGA só em maiúsculas: um SHA-256 com "eaa" no meio não é token e não pode ser cortado do recibo.
_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+\S+|(?-i:EAA|IGA)[A-Za-z0-9._|-]{8,}|"
    r"access_token=[^&\s]+|appsecret_proof=[^&\s]+|client_secret=[^&\s]+)",
    re.IGNORECASE,
)
_MP4_BRANDS = {
    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6",
    b"mp41", b"mp42", b"avc1", b"M4V ", b"M4VH", b"M4VP",
    b"MSNV", b"3gp4", b"3gp5", b"3gp6", b"dash", b"f4v ",
}
_MOV_BRANDS = {b"qt  "}


# --- Exceções do domínio ---


class AnuncioMetaErro(ValueError):
    """Erro de validação ou operação de campanhas Meta Ads (HTTP 400)."""


class AnuncioAcessoNegadoErro(PermissionError):
    """Usuário sem papel ou escopo de marca necessário (HTTP 403)."""


class AnuncioNaoEncontradoErro(LookupError):
    """Campanha, marca ou mídia não encontrada ou fora do escopo (HTTP 404)."""


class AnuncioConflitoErro(AnuncioMetaErro):
    """Conflito de estado, revisão desatualizada, trava ativa ou conciliação pendente (HTTP 409)."""


class AnuncioIncertoErro(AnuncioConflitoErro):
    """Erro de rede/timeout após POST; operação marcada como pendente de conciliação (HTTP 409)."""


_LOCK_CAMPANHA_TIMEOUT_SEGUNDOS = 30.0
_LOCK_CAMPANHA_POLL_SEGUNDOS = 0.01


class _TravaCampanhaTimeoutErro(AnuncioConflitoErro):
    """Erro interno quando a trava exclusiva da campanha não é liberada dentro do prazo."""


@contextmanager
def _trava_campanha_execucao(
    db_path: Path,
    campanha_id: int,
    *,
    timeout_segundos: float | None = None,
) -> Iterator[None]:
    """Trava exclusiva inter-processo e intra-processo por campanha via fcntl.flock.

    Cada aquisição abre uma nova descrição de arquivo (`os.open`), garantindo exclusão
    mútua tanto entre processos distintos quanto entre threads do mesmo processo.
    """
    timeout = _LOCK_CAMPANHA_TIMEOUT_SEGUNDOS if timeout_segundos is None else float(timeout_segundos)
    lock_dir = Path(db_path).resolve().parent / ".anuncios_locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass
    lock_path = lock_dir / f"campanha-{int(campanha_id)}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    adquirido = False
    try:
        prazo = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                adquirido = True
                break
            except BlockingIOError:
                if time.monotonic() >= prazo:
                    raise _TravaCampanhaTimeoutErro(
                        "Outra operação crítica ainda detém a trava exclusiva desta campanha."
                    ) from None
                time.sleep(_LOCK_CAMPANHA_POLL_SEGUNDOS)
        yield
    finally:
        if adquirido:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _exigir_usuario_aprovador_escopo_conn(
    conn: sqlite3.Connection,
    sessao: SessaoAtiva,
    marca_id: int,
) -> None:
    """Revalida no banco que o usuário continua ativo, aprovador e com escopo na marca ativa."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem executar esta ação.")
    u_row = conn.execute(
        "SELECT id, papel, ativo FROM usuarios WHERE id = ?",
        (int(sessao.usuario_id),),
    ).fetchone()
    if not u_row or int(u_row["ativo"]) != 1 or str(u_row["papel"]) != "aprovador":
        raise AnuncioAcessoNegadoErro("Seu usuário não está mais ativo ou perdeu o papel de aprovador.")
    m_row = conn.execute(
        """
        SELECT m.id
          FROM marcas m
          JOIN usuario_marcas um ON um.marca_id = m.id
         WHERE m.id = ? AND m.ativa = 1 AND um.usuario_id = ?
        """,
        (int(marca_id), int(sessao.usuario_id)),
    ).fetchone()
    if not m_row or not sessao.tem_marca(int(marca_id)):
        raise AnuncioAcessoNegadoErro("Seu escopo sobre esta marca foi revogado ou a marca está inativa.")


def _invalidar_aprovacoes_campanha_conn(
    conn: sqlite3.Connection,
    *,
    campanha_id: int,
    agora: str,
    motivo: str,
    operacao_id: int | None = None,
    acoes: tuple[str, ...] | None = None,
    excluir_aprovacao_id: int | None = None,
    revisao_id_diferente: int | None = None,
) -> int:
    """Invalida aprovações ainda não consumidas da campanha de forma auditável e definitiva."""
    conds = ["campanha_id = ?", "consumida_em IS NULL", "invalidada_em IS NULL"]
    params: list[Any] = [agora, motivo[:120], int(operacao_id) if operacao_id is not None else None, int(campanha_id)]
    if acoes:
        ph = ",".join("?" for _ in acoes)
        conds.append(f"acao IN ({ph})")
        params.extend(acoes)
    if excluir_aprovacao_id is not None:
        conds.append("id != ?")
        params.append(int(excluir_aprovacao_id))
    if revisao_id_diferente is not None:
        conds.append("revisao_id != ?")
        params.append(int(revisao_id_diferente))
    cur = conn.execute(
        f"""
        UPDATE anuncios_aprovacoes
           SET invalidada_em = ?, invalidada_motivo = ?, invalidada_por_op_id = ?
         WHERE {' AND '.join(conds)}
        """,
        params,
    )
    return int(cur.rowcount or 0)


def _validar_recibo_definir_status(
    resp: Any,
    *,
    tipo: str,
    obj_id: str,
    status_esperado: str,
    conta_norm: str,
) -> dict[str, Any]:
    """Exige recibo explícito e consistente da mutação de status retornada pelo gateway Meta."""
    if not isinstance(resp, dict):
        raise AnuncioIncertoErro(
            f"Recibo ausente ou inválido ao definir status {status_esperado} em {tipo} ({obj_id})."
        )
    if resp.get("success") is not True:
        raise AnuncioIncertoErro(
            f"Meta não confirmou sucesso no recibo de {tipo} ({obj_id}) para {status_esperado}."
        )
    ret_id = str(resp.get("id") or "").strip()
    if ret_id != str(obj_id):
        raise AnuncioIncertoErro(
            f"Recibo de status ({tipo}) retornou ID divergente ('{ret_id}' != '{obj_id}')."
        )
    ret_st = str(resp.get("status") or "").strip().upper()
    if ret_st != status_esperado.upper():
        raise AnuncioIncertoErro(
            f"Recibo de status ({tipo} {obj_id}) retornou '{ret_st}' em vez de '{status_esperado}'."
        )
    ret_tipo = str(resp.get("tipo") or "").strip().lower()
    if ret_tipo and ret_tipo != tipo:
        raise AnuncioIncertoErro(
            f"Recibo de status retornou tipo divergente ('{ret_tipo}' != '{tipo}')."
        )
    ret_conta_raw = str(resp.get("account_id") or "").strip()
    if ret_conta_raw:
        ret_conta = normalizar_conta_id_midia("meta_ads", ret_conta_raw)
        if ret_conta != conta_norm:
            raise AnuncioIncertoErro(
                f"Recibo de status ({tipo} {obj_id}) apontou conta divergente ({ret_conta})."
            )
    return {
        "id": ret_id,
        "tipo": ret_tipo or tipo,
        "status": ret_st,
        "success": True,
    }


def _validar_readback_pai(
    est_camp: Any,
    *,
    cid: str,
    conta_norm: str,
    status_esperado: str,
) -> dict[str, Any]:
    """Exige readback explícito do estado da campanha pai na Meta compatível com o status esperado."""
    if not isinstance(est_camp, dict):
        raise AnuncioIncertoErro("Readback da campanha pai retornou payload inválido.")
    ret_id = str(est_camp.get("id") or "").strip()
    if ret_id != str(cid):
        raise AnuncioIncertoErro(f"Readback da campanha pai retornou ID divergente ('{ret_id}' != '{cid}').")
    ret_conta = normalizar_conta_id_midia("meta_ads", str(est_camp.get("account_id") or ""))
    if ret_conta != conta_norm:
        raise AnuncioIncertoErro(
            f"Readback da campanha pai retornou conta divergente ({ret_conta} != {conta_norm})."
        )
    esp = status_esperado.upper()
    ret_st = str(est_camp.get("status") or "").strip().upper()
    if ret_st != esp:
        raise AnuncioIncertoErro(
            f"Readback da campanha pai retornou status='{ret_st}' em vez de '{esp}'."
        )
    cfg_st = str(est_camp.get("configured_status") or "").strip().upper()
    if cfg_st and cfg_st != esp:
        raise AnuncioIncertoErro(
            f"Readback da campanha pai retornou configured_status='{cfg_st}' incompatível com '{esp}'."
        )
    if "effective_status" in est_camp:
        eff_st = str(est_camp.get("effective_status") or "").strip().upper()
        if esp == "ACTIVE":
            if eff_st != "ACTIVE":
                raise AnuncioIncertoErro(
                    f"Readback da campanha pai retornou effective_status='{eff_st or 'vazio'}' (não confirmada como ACTIVE)."
                )
        elif esp == "PAUSED":
            if eff_st not in ("PAUSED", "CAMPAIGN_PAUSED", "ARCHIVED", "DELETED"):
                raise AnuncioIncertoErro(
                    f"Readback da campanha pai retornou effective_status='{eff_st or 'vazio'}' incompatível com PAUSED."
                )
    return dict(est_camp)


def _revalidar_contexto_operacao_conn(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    sessao: SessaoAtiva,
    campanha_id: int,
    op_id: int,
    status_campanha_esperado: str,
    fence_epoch_esperado: int,
    pausa_epoch_esperado: int,
    revisao_id_esperada: int,
    fingerprint_esperado: str,
    aprovacao_id: int,
    acoes_aceitas: tuple[str, ...],
    marca_dona_id: int,
    conta_norm: str,
    token_cifrado_esperado: str,
    exigir_alcada_verba: bool = True,
    exigir_publicada_igual: bool = False,
    exigir_publicada_diferente: bool = False,
    clock: Callable[[], float] = time.time,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Revalida alçada, usuário/marca, posse/fence/pausa, revisão, Página, MESMO token cifrado e aprovação."""
    if exigir_alcada_verba and not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
        raise AnuncioAcessoNegadoErro(
            "Alçada de autorização de verba foi revogada antes da operação crítica."
        )
    camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
    _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
    _exigir_lista_liberada(cfg, marca, rev)

    if (
        camp["operacao_ativa_id"] != int(op_id)
        or str(camp["status"]) != status_campanha_esperado
        or int(camp["fence_epoch"]) != int(fence_epoch_esperado)
        or int(camp["pausa_epoch"]) != int(pausa_epoch_esperado)
    ):
        raise AnuncioConflitoErro(
            "Operação interrompida: pausa ou alteração concorrente assumiu o controle desta campanha."
        )

    if int(rev["id"]) != int(revisao_id_esperada) or not hmac.compare_digest(
        str(rev["fingerprint_sha256"]), fingerprint_esperado
    ):
        raise AnuncioConflitoErro("Revisão ou fingerprint alterados durante a operação em curso.")
    if exigir_publicada_igual and int(camp["revisao_publicada_id"] or 0) != int(revisao_id_esperada):
        raise AnuncioConflitoErro("Revisão publicada diverge da revisão em ativação.")
    if exigir_publicada_diferente and int(camp["revisao_publicada_id"] or 0) == int(revisao_id_esperada):
        raise AnuncioConflitoErro("A revisão já consta como aplicada remotamente.")

    validar_periodo_campanha(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

    pag = _resolver_pagina_vinculo_produto(
        conn,
        marca_id=int(marca["id"]),
        pagina_vinculo_id=rev["pagina_vinculo_id"],
        obrigatoria=True,
    )
    assert pag is not None
    if (
        str(pag["pagina_id"]) != str(rev["pagina_id"])
        or str(pag["conta_id"]) != conta_norm
        or int(pag["marca_dona_id"]) != int(marca_dona_id)
    ):
        raise AnuncioAcessoNegadoErro(
            "O vínculo da Página Meta foi alterado ou revogado antes da escrita remota."
        )

    try:
        cred_atual, _ = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=marca_dona_id, conta_id=conta_norm,
        )
    except AnuncioMetaErro as exc:
        raise AnuncioAcessoNegadoErro(str(exc)) from None
    if not hmac.compare_digest(str(cred_atual["token_cifrado"]), token_cifrado_esperado):
        raise AnuncioConflitoErro(
            "A credencial de escrita Meta Ads foi rotacionada ou substituída durante a operação."
        )

    if cred_atual["ultimo_teste_ok"] != 1:
        raise AnuncioAcessoNegadoErro("A credencial atual perdeu a validação sem criação antes da escrita.")

    _validar_aprovacao_vigente_conn(
        cfg,
        conn,
        agora_ts=None,  # O prazo foi conferido no começo; vencer no meio deixaria a campanha pela metade.
        camp=camp,
        rev=rev,
        vars_atuais=vars_atuais,
        acoes_aceitas=acoes_aceitas,
        aprovacao_id=aprovacao_id,
    )
    return camp, rev, vars_atuais, marca


# --- Helpers gerais e sanitização ---


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _now_utc(clock: Callable[[], float]) -> dt.datetime:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sanitizar_detalhe_anuncio(msg: str | None, *, segredos: tuple[str, ...] = ()) -> str:
    """Remove qualquer vestígio de token/segredo antes de gravar log, erro ou auditoria."""
    texto = str(msg or "")
    for seg in segredos:
        if seg and len(seg) >= 6:
            texto = texto.replace(seg, "[CREDENTIAL_REDACTED]")
    limpo = _SECRET_REDACT_RE.sub("[CREDENTIAL_REDACTED]", texto)
    limpo = re.sub(r"\s+", " ", limpo).strip()
    return limpo[:360] or "Falha operacional ao comunicar com a Meta."


def _aad_credencial_escrita(marca_dona_id: int, conta_id: str) -> bytes:
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    if not meta_vigencia.conta_real(conta_norm):
        raise AnuncioMetaErro("ID de conta Meta inválido para AAD.")
    return f"social-arcadya:v1:meta-ads-escrita:marca:{int(marca_dona_id)}:conta:{conta_norm}".encode("utf-8")


def _resolver_chave_tokens(cfg: AppConfig) -> bytes:
    try:
        return cfg.resolve_token_enc_key()
    except ConfigErro as exc:
        raise AnuncioMetaErro(
            "Chave de criptografia de tokens ausente; execute 'python -m app.cli garantir-chave-tokens'."
        ) from exc


def _instanciar_meta_ads_api(
    token: str,
    conta_id: str,
    *,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
) -> Any:
    """Resolve `app.meta_ads_api.MetaAdsAPI(token, conta_id, transport=...)` sob demanda."""
    if api_factory is not None:
        return api_factory(token, conta_id, transport=transport)
    try:
        from app.meta_ads_api import MetaAdsAPI
    except ModuleNotFoundError as exc:
        raise AnuncioMetaErro(
            "Gateway cliente Meta Ads (app/meta_ads_api.py) ainda não está instalado nesta build."
        ) from exc
    return MetaAdsAPI(token, conta_id, transport=transport)


def _erro_meta_eh_incerto(exc: BaseException) -> bool:
    return bool(getattr(exc, "incerto", False))


def _registrar_auditoria_anuncio(
    conn: sqlite3.Connection,
    *,
    evento: str,
    usuario_id: int | None,
    username: str,
    marca_id: int | None = None,
    campanha_id: int | None = None,
    revisao_id: int | None = None,
    operacao_id: int | None = None,
    detalhe: str = "",
    segredos: tuple[str, ...] = (),
    clock: Callable[[], float] = time.time,
) -> None:
    conn.execute(
        """
        INSERT INTO anuncios_auditoria (
            campanha_id, marca_id, revisao_id, operacao_id,
            quando, evento, usuario_id, username, detalhe
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(campanha_id) if campanha_id is not None else None,
            int(marca_id) if marca_id is not None else None,
            int(revisao_id) if revisao_id is not None else None,
            int(operacao_id) if operacao_id is not None else None,
            _iso_from_clock(clock),
            evento[:80],
            int(usuario_id) if usuario_id is not None else None,
            (username or "sistema")[:64],
            sanitizar_detalhe_anuncio(detalhe, segredos=segredos) if detalhe else "",
        ),
    )


# --- Parsing e validação estrita de spec, valores monetários, datas e URLs ---


def parse_orcamento_reais_para_centavos(raw: Any) -> int:
    """Converte string/número em reais para inteiro em centavos (BRL)."""
    s = str(raw if raw is not None else "").strip()
    if not s:
        raise AnuncioMetaErro("Informe o orçamento total vitalício em reais (R$).")
    s = re.sub(r"[R$\s]", "", s, flags=re.IGNORECASE)
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        dec = Decimal(s)
    except InvalidOperation as exc:
        raise AnuncioMetaErro(f"Valor de orçamento inválido: '{raw}'.") from exc
    if dec <= 0:
        raise AnuncioMetaErro("O orçamento total vitalício deve ser maior que zero.")
    centavos = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return validar_orcamento_centavos(centavos)


def validar_orcamento_centavos(centavos: Any) -> int:
    try:
        val = int(centavos)
    except (TypeError, ValueError) as exc:
        raise AnuncioMetaErro("Orçamento em centavos inválido.") from exc
    if val < MIN_ORCAMENTO_CENTAVOS:
        raise AnuncioMetaErro(
            f"O orçamento total vitalício mínimo é de R$ {MIN_ORCAMENTO_CENTAVOS / 100:.2f}."
        )
    if val > MAX_ORCAMENTO_CENTAVOS:
        raise AnuncioMetaErro(
            f"O orçamento total vitalício excede o limite de segurança de R$ {MAX_ORCAMENTO_CENTAVOS / 100:,.2f}."
        )
    return val


def validar_url_https(raw: str, *, campo: str = "URL de destino", hosts_permitidos: tuple[str, ...] = ()) -> str:
    url = (raw or "").strip()
    if not url or len(url) > 2000:
        raise AnuncioMetaErro(f"{campo} é obrigatória e deve ter até 2000 caracteres.")
    if any(ch in url for ch in ("\r", "\n", "\x00", " ")):
        raise AnuncioMetaErro(f"{campo} contém caracteres inválidos.")
    try:
        sp = urlsplit(url)
    except ValueError as exc:
        raise AnuncioMetaErro(f"{campo} malformada.") from exc
    if sp.scheme.lower() != "https":
        raise AnuncioMetaErro(f"{campo} deve usar obrigatoriamente HTTPS (https://).")
    if not sp.netloc or sp.username or sp.password:
        raise AnuncioMetaErro(f"{campo} deve informar domínio válido sem credenciais embutidas.")
    host = (sp.hostname or "").strip().lower()
    if not host or "." not in host or host in ("localhost", "127.0.0.1"):
        raise AnuncioMetaErro(f"Domínio público inválido em {campo}.")
    if hosts_permitidos and host not in hosts_permitidos:
        raise AnuncioMetaErro(
            f"{campo} deve apontar para loja oficial ({', '.join(hosts_permitidos)})."
        )
    path = sp.path or "/"
    return urlunsplit(("https", sp.netloc, path, sp.query, sp.fragment))


def parse_iso_com_timezone(raw: str, *, fuso_padrao: str = "America/Sao_Paulo", campo: str = "data") -> str:
    """Aceita ISO com timezone explícito ou datetime-local (YYYY-MM-DDTHH:MM) convertendo com fuso da marca."""
    s = (raw or "").strip()
    if not s:
        raise AnuncioMetaErro(f"Informe {campo} com data e horário.")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Suporta +0000 / -0300 sem dois-pontos
    m_off = re.search(r"([+-])(\d{2})(\d{2})$", s)
    if m_off:
        s = s[: m_off.start()] + f"{m_off.group(1)}{m_off.group(2)}:{m_off.group(3)}"
    try:
        dt_obj = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise AnuncioMetaErro(
            f"Formato inválido para {campo}. Use data e hora válidos (ex.: 2026-12-15T09:00-03:00)."
        ) from exc
    if dt_obj.tzinfo is None:
        try:
            tz = ZoneInfo(fuso_padrao or "America/Sao_Paulo")
        except ZoneInfoNotFoundError:
            tz = dt.timezone(dt.timedelta(hours=-3))
        dt_obj = dt_obj.replace(tzinfo=tz)
    return dt_obj.isoformat(timespec="seconds")


def _parse_iso_utc_epoch(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m_off = re.search(r"([+-])(\d{2})(\d{2})$", s)
    if m_off:
        s = s[: m_off.start()] + f"{m_off.group(1)}{m_off.group(2)}:{m_off.group(3)}"
    try:
        dt_obj = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt_obj.tzinfo is None:
        return None
    return int(dt_obj.astimezone(dt.timezone.utc).timestamp())


def validar_periodo_campanha(inicio_iso: str, fim_iso: str, *, exigir_futuro_clock: Callable[[], float] | None = None) -> tuple[str, str]:
    ts_ini = _parse_iso_utc_epoch(inicio_iso)
    ts_fim = _parse_iso_utc_epoch(fim_iso)
    if ts_ini is None or ts_fim is None:
        raise AnuncioMetaErro("Datas de início e término exigem timezone explícito (ISO-8601).")
    if ts_fim <= ts_ini:
        raise AnuncioMetaErro("A data de término deve ser posterior à data de início.")
    if (ts_fim - ts_ini) < MIN_DURACAO_SEGUNDOS:
        raise AnuncioMetaErro("O período mínimo de veiculação é de 1 hora.")
    if exigir_futuro_clock is not None:
        agora_ts = int(exigir_futuro_clock())
        if ts_fim <= agora_ts:
            raise AnuncioMetaErro(
                "A data de término da campanha já venceu. Atualize o período em uma nova revisão antes de continuar."
            )
    return inicio_iso, fim_iso


def validar_paises(raw_paises: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if raw_paises is None:
        return ["BR"]
    if isinstance(raw_paises, str):
        itens = [p.strip().upper() for p in re.split(r"[,;\s]+", raw_paises) if p.strip()]
    elif isinstance(raw_paises, (list, tuple)):
        itens = [str(p or "").strip().upper() for p in raw_paises if str(p or "").strip()]
    else:
        raise AnuncioMetaErro("Lista de países inválida.")
    if not itens:
        return ["BR"]
    vistos: list[str] = []
    for pais in itens:
        if not _PAIS_RE.fullmatch(pais):
            raise AnuncioMetaErro(f"Código de país inválido: '{pais}' (use ISO-2, ex.: BR).")
        if pais not in vistos:
            vistos.append(pais)
    if len(vistos) > 25:
        raise AnuncioMetaErro("Informe no máximo 25 países por conjunto.")
    return vistos


def validar_faixa_etaria(idade_min: Any = 18, idade_max: Any = 65) -> tuple[int, int]:
    try:
        imin = int(idade_min if idade_min not in (None, "") else 18)
        imax = int(idade_max if idade_max not in (None, "") else 65)
    except (TypeError, ValueError) as exc:
        raise AnuncioMetaErro("Faixa etária inválida (use números inteiros entre 18 e 65).") from exc
    if imin < 18 or imin > 65 or imax < 18 or imax > 65:
        raise AnuncioMetaErro("A idade mínima e máxima devem ficar entre 18 e 65 anos.")
    if imin > imax:
        raise AnuncioMetaErro("A idade mínima não pode ser maior que a idade máxima.")
    return imin, imax


def validar_combinacao_objetivo(
    *,
    objetivo: str,
    url_destino: str,
    pixel_id: str = "",
    evento: str = "",
    app_id: str = "",
    loja_url: str = "",
    categoria_especial: str = CATEGORIA_ESPECIAL_PERMITIDA,
) -> dict[str, Any]:
    """Valida a combinação de objetivo + parâmetros em modo fail-closed."""
    cat = (categoria_especial or CATEGORIA_ESPECIAL_PERMITIDA).strip().lower()
    if cat == SEM_RESPOSTA_CATEGORIA:
        raise AnuncioMetaErro("Responda se o anúncio fala de crédito, emprego, moradia, política ou tema social.")
    if cat != CATEGORIA_ESPECIAL_PERMITIDA:
        raise AnuncioMetaErro(
            f"Este anúncio fala de {CATEGORIAS_ESPECIAIS.get(cat, 'um assunto com regra própria')}, e a Meta tem regra "
            "própria para isso: exige declarar o assunto, limita o público e, em política, pede autorização. O Social "
            "não faz essa declaração, então não leva este anúncio. Crie direto no Gerenciador de Anúncios."
        )
    obj = (objetivo or "").strip().lower()
    if obj not in OBJETIVOS_CATALOGO:
        raise AnuncioMetaErro(
            f"Objetivo '{objetivo}' não suportado. Combinações comprovadas disponíveis: "
            + ", ".join(OBJETIVOS_CATALOGO.keys())
            + "."
        )
    meta_obj = OBJETIVOS_CATALOGO[obj]
    pix = (pixel_id or "").strip()
    ev = (evento or "").strip().upper()
    aid = (app_id or "").strip()
    lurl = (loja_url or "").strip()

    if obj == "instalacoes":
        if not aid or not _NUM_ID_RE.fullmatch(aid):
            raise AnuncioMetaErro("Objetivo 'instalacoes' exige App ID numérico da Meta.")
        lurl_norm = validar_url_https(
            lurl or url_destino,
            campo="URL da loja do aplicativo",
            hosts_permitidos=_LOJA_HOSTS_PERMITIDOS,
        )
        url_norm = validar_url_https(url_destino or lurl_norm, campo="URL de destino")
        return {
            "objetivo": obj,
            "url_destino": url_norm,
            "pixel_id": "",
            "evento": "",
            "app_id": aid,
            "loja_url": lurl_norm,
            "categoria_especial": CATEGORIA_ESPECIAL_PERMITIDA,
        }

    url_norm = validar_url_https(url_destino, campo="URL de destino")
    if meta_obj["exige_pixel"]:
        if not pix or not _NUM_ID_RE.fullmatch(pix):
            raise AnuncioMetaErro(f"Objetivo '{obj}' exige Pixel ID numérico da Meta.")
        if ev not in meta_obj["eventos"]:
            raise AnuncioMetaErro(
                f"Evento '{evento}' inválido para objetivo '{obj}'. Permitidos: {', '.join(meta_obj['eventos'])}."
            )
    else:
        pix = ""
        ev = ""

    return {
        "objetivo": obj,
        "url_destino": url_norm,
        "pixel_id": pix,
        "evento": ev,
        "app_id": "",
        "loja_url": "",
        "categoria_especial": CATEGORIA_ESPECIAL_PERMITIDA,
    }


# --- Fronteira estrita de upload de mídia criativa ---


def detectar_mime_real(data: bytes) -> tuple[str, str, str]:
    """Detecta tipo real (mime, ext, tipo_criativo) inspecionando magic bytes (nunca confia em Content-Type)."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        raise AnuncioMetaErro("Arquivo de mídia vazio ou inválido.")
    raw = bytes(data)
    head_l = raw[:256].lstrip().lower()
    for assinatura_perigosa in (b"<!doctype", b"<html", b"<script", b"<svg", b"<?xml", b"<?php"):
        if head_l.startswith(assinatura_perigosa):
            raise AnuncioMetaErro("Arquivos HTML, SVG ou scripts são estritamente recusados no upload de criativos.")

    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", ".png", "imagem"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg", ".jpg", "imagem"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", ".webp", "imagem"

    # ISO-BMFF (MP4 / MOV): tamanho do box + b"ftyp" + major brand
    if len(raw) >= 16 and raw[4:8] == b"ftyp":
        box_size = int.from_bytes(raw[0:4], "big")
        major = raw[8:12]
        compat = raw[16 : min(len(raw), max(box_size, 16))]
        if box_size >= 16 and box_size <= 4096:
            if major in _MOV_BRANDS:
                return "video/quicktime", ".mov", "video"
            if major in _MP4_BRANDS or any(b in compat for b in (b"isom", b"mp41", b"mp42", b"avc1")):
                return "video/mp4", ".mp4", "video"

    raise AnuncioMetaErro(
        "Formato de arquivo não reconhecido pelos bytes reais. Envie apenas imagem PNG/JPG/WEBP ou vídeo MP4/MOV válido."
    )


def _sanitizar_nome_arquivo_upload(nome_raw: str, ext: str) -> str:
    nome = str(nome_raw or "").strip()
    if "\x00" in nome or ".." in nome or "/" in nome or "\\" in nome:
        raise AnuncioMetaErro("Nome de arquivo inválido (travessia de caminho recusada).")
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", nome).strip(" .")[:100]
    if not base:
        base = f"criativo{ext}"
    stem = Path(base).stem[:80] or "criativo"
    return f"{stem}{ext}"


def _armazenar_arquivo_anuncio(cfg: AppConfig, marca_slug: str, data: bytes, ext: str) -> tuple[str, str, Path]:
    sha256_hex = hashlib.sha256(data).hexdigest()
    base_dir = (cfg.media_dir / "anuncios" / marca_slug).resolve()
    base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(base_dir, 0o700)
    dest = base_dir / f"{sha256_hex}{ext}"
    if dest.is_symlink():
        raise AnuncioMetaErro("Destino simbólico recusado no armazenamento de mídia.")
    if not dest.resolve().is_relative_to(base_dir):
        raise AnuncioMetaErro("Caminho fora do diretório de mídia da marca recusado.")
    if not dest.is_file():
        fd, tmp_name = tempfile.mkstemp(dir=base_dir, prefix=".anuncio-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, dest)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    else:
        os.chmod(dest, 0o600)
    return sha256_hex, f"anuncios/{marca_slug}/{sha256_hex}{ext}", dest


def _gerar_capa_video_bytes(video_path: Path) -> bytes | None:
    """Extrai o primeiro quadro do vídeo como PNG via ffmpeg local (sem rede)."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not video_path.is_file():
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        mime, _, tipo = detectar_mime_real(proc.stdout)
    except AnuncioMetaErro:
        return None
    if tipo != "imagem" or mime != "image/png":
        return None
    return proc.stdout


def registrar_midia_anuncio(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    nome_arquivo: str,
    data: bytes,
    capa_nome: str | None = None,
    capa_bytes: bytes | None = None,
    url_remota_bloqueada: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Valida por magic bytes, armazena isoladamente por marca e garante capa para vídeos."""
    if url_remota_bloqueada and str(url_remota_bloqueada).strip():
        raise AnuncioMetaErro(
            "Importação por URL externa não é permitida. Envie o arquivo real de imagem ou vídeo."
        )
    if not sessao.pode_editar:
        raise AnuncioAcessoNegadoErro("Seu perfil permite apenas leitura.")
    if not data:
        raise AnuncioMetaErro("Envie um arquivo de criativo válido (imagem ou vídeo).")

    mime, ext, tipo = detectar_mime_real(data)
    limite = MAX_VIDEO_BYTES if tipo == "video" else MAX_IMAGEM_BYTES
    if len(data) > limite:
        mb = limite // (1024 * 1024)
        raise AnuncioMetaErro(f"Arquivo excede o limite máximo de {mb} MB para {tipo}.")

    nome_seguro = _sanitizar_nome_arquivo_upload(nome_arquivo, ext)

    with connect(cfg.db_path) as conn:
        marca = obter_marca_por_slug(cfg.db_path, marca_slug)
        if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
            raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
        marca_id = int(marca["id"])
        m_slug = str(marca["slug"])

        sha256_hex, rel_path, dest_path = _armazenar_arquivo_anuncio(cfg, m_slug, data, ext)
        meta_bin = inspecionar_midia_bytes(data, ext)
        agora = _iso_from_clock(clock)

        capa_midia_id: int | None = None
        if tipo == "video":
            capa_raw: bytes | None = None
            capa_nome_limpo = ""
            if capa_bytes:
                c_mime, c_ext, c_tipo = detectar_mime_real(capa_bytes)
                if c_tipo != "imagem":
                    raise AnuncioMetaErro("A capa do vídeo deve ser uma imagem válida (PNG, JPG ou WEBP).")
                if len(capa_bytes) > MAX_IMAGEM_BYTES:
                    raise AnuncioMetaErro("A imagem de capa excede o limite de 15 MB.")
                capa_raw = capa_bytes
                capa_nome_limpo = _sanitizar_nome_arquivo_upload(capa_nome or f"capa{c_ext}", c_ext)
            else:
                gerada = _gerar_capa_video_bytes(dest_path)
                if not gerada:
                    raise AnuncioMetaErro(
                        "Não foi possível extrair capa automaticamente deste vídeo. Envie uma imagem de capa (PNG/JPG/WEBP)."
                    )
                c_mime, c_ext, _ = detectar_mime_real(gerada)
                capa_raw = gerada
                capa_nome_limpo = f"capa-{sha256_hex[:10]}{c_ext}"

            c_sha, c_rel, _ = _armazenar_arquivo_anuncio(cfg, m_slug, capa_raw, c_ext)
            c_meta = inspecionar_midia_bytes(capa_raw, c_ext)
            conn.execute(
                """
                INSERT INTO anuncios_midias (
                    marca_id, tipo, nome_arquivo, rel_path, ext, mime_type,
                    sha256, bytes, largura, altura, duracao_segundos, capa_midia_id,
                    criado_por_usuario_id, criado_por_username, criado_em
                ) VALUES (?, 'imagem', ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)
                ON CONFLICT(marca_id, sha256, tipo) DO NOTHING
                """,
                (
                    marca_id,
                    capa_nome_limpo,
                    c_rel,
                    c_ext,
                    c_mime,
                    c_sha,
                    len(capa_raw),
                    c_meta["largura"],
                    c_meta["altura"],
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            c_row = conn.execute(
                "SELECT id FROM anuncios_midias WHERE marca_id = ? AND sha256 = ? AND tipo = 'imagem'",
                (marca_id, c_sha),
            ).fetchone()
            assert c_row is not None
            capa_midia_id = int(c_row["id"])

        conn.execute(
            """
            INSERT INTO anuncios_midias (
                marca_id, tipo, nome_arquivo, rel_path, ext, mime_type,
                sha256, bytes, largura, altura, duracao_segundos, capa_midia_id,
                criado_por_usuario_id, criado_por_username, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(marca_id, sha256, tipo) DO UPDATE SET
                capa_midia_id = COALESCE(excluded.capa_midia_id, anuncios_midias.capa_midia_id)
            """,
            (
                marca_id,
                tipo,
                nome_seguro,
                rel_path,
                ext,
                mime,
                sha256_hex,
                len(data),
                meta_bin["largura"],
                meta_bin["altura"],
                meta_bin["duracao_segundos"],
                capa_midia_id,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        row = conn.execute(
            "SELECT * FROM anuncios_midias WHERE marca_id = ? AND sha256 = ? AND tipo = ?",
            (marca_id, sha256_hex, tipo),
        ).fetchone()
    assert row is not None
    return dict(row)


def resolver_midia_anuncio(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    midia_id: int,
) -> tuple[Path, dict[str, Any]]:
    """Resolve caminho seguro de mídia de anúncio respeitando isolamento de marca."""
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    with connect(cfg.db_path) as conn:
        row = conn.execute(
            "SELECT * FROM anuncios_midias WHERE id = ? AND marca_id = ?",
            (int(midia_id), int(marca["id"])),
        ).fetchone()
    if not row:
        raise AnuncioNaoEncontradoErro("Mídia não encontrada nesta marca.")
    base_dir = (cfg.media_dir / "anuncios" / str(marca["slug"])).resolve()
    full_path = (cfg.media_dir / str(row["rel_path"])).resolve()
    if not full_path.is_relative_to(base_dir) or not full_path.is_file():
        raise AnuncioNaoEncontradoErro("Arquivo de mídia indisponível no armazenamento.")
    return full_path, dict(row)


# --- Conta central legítima, credencial dedicada ads_management e vínculo de Página ---


def _buscar_conectores_leitura_meta_ativos(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.id, c.marca_id, c.nome, c.identificador_externo, c.ativo,
               m.slug AS marca_slug, m.nome AS marca_nome
          FROM conectores_integracao c
          JOIN marcas m ON m.id = c.marca_id
         WHERE c.provedor = 'meta_ads' AND c.ativo = 1 AND m.ativa = 1
         ORDER BY c.id ASC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        conta_norm = normalizar_conta_id_midia("meta_ads", str(d["identificador_externo"]))
        if meta_vigencia.conta_real(conta_norm) and meta_vigencia.pode_usar(conn, int(d["marca_id"]), conta_norm):
            d["conta_id"] = conta_norm
            out.append(d)
    return out


def _exigir_conector_leitura_dona(
    conn: sqlite3.Connection,
    *,
    marca_dona_id: int,
    conta_id: str | None = None,
) -> dict[str, Any]:
    """Confirma que `marca_dona_id` é dona legítima do único conector `meta_ads` ativo para a conta."""
    ativos = _buscar_conectores_leitura_meta_ativos(conn)
    da_marca = [c for c in ativos if int(c["marca_id"]) == int(marca_dona_id)]
    if not da_marca:
        raise AnuncioMetaErro(
            "Esta marca não possui conector de leitura Meta Ads (ads_read) ativo. "
            "A credencial de escrita só pode ser cadastrada na marca dona da conta central."
        )
    if conta_id:
        conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
        if not meta_vigencia.conta_real(conta_norm):
            raise AnuncioMetaErro("ID da conta Meta inválido (use formato act_1234567890).")
        correspondentes = [c for c in da_marca if c["conta_id"] == conta_norm]
        if not correspondentes:
            raise AnuncioAcessoNegadoErro(
                "A conta informada não corresponde ao conector Meta Ads legítimo desta marca dona."
            )
        return correspondentes[0]
    if len(da_marca) > 1:
        raise AnuncioMetaErro("Informe explicitamente a conta Meta (act_...) da marca dona.")
    return da_marca[0]


def _carregar_credencial_escrita_ativa(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    marca_dona_id: int,
    conta_id: str,
    exigir_testada: bool = False,
) -> tuple[dict[str, Any], str]:
    """Carrega e decifra a credencial de escrita vinculada à marca dona e conta (com AAD alvo)."""
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    # Exige que o conector de leitura legítimo continue ativo na marca dona
    if not conta_habilitada(cfg.config_dir, conta_norm):
        raise AnuncioAcessoNegadoErro("Esta conta não foi habilitada para operação no Social.")
    _exigir_conector_leitura_dona(conn, marca_dona_id=marca_dona_id, conta_id=conta_norm)
    row = conn.execute(
        """
        SELECT * FROM meta_ads_credenciais_escrita
         WHERE marca_dona_id = ? AND conta_id = ? AND ativo = 1
        """,
        (int(marca_dona_id), conta_norm),
    ).fetchone()
    if not row or not row["token_cifrado"]:
        raise AnuncioMetaErro(
            "Credencial de escrita Meta Ads (ads_management) não está conectada ou foi desautorizada."
        )
    if exigir_testada and row["ultimo_teste_ok"] != 1:
        raise AnuncioMetaErro("Valide a credencial atual com o teste sem criação antes de operar campanhas.")
    key = _resolver_chave_tokens(cfg)
    try:
        token = decifrar_segredo(
            str(row["token_cifrado"]),
            key,
            aad=_aad_credencial_escrita(int(marca_dona_id), conta_norm),
        )
    except CriptoErro as exc:
        raise AnuncioMetaErro(
            "Falha ao autenticar credencial de escrita armazenada; recadastre a credencial na marca dona."
        ) from exc
    return dict(row), token


def salvar_credencial_escrita_meta(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_dona_slug: str,
    conta_id: str,
    access_token: str,
    nome: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cadastra ou rotaciona a credencial central `ads_management` (somente aprovador da marca dona)."""
    if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem gerenciar a credencial de escrita Meta Ads.")
    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])

    token_limpo = (access_token or "").strip()
    if len(token_limpo) < 16 or len(token_limpo) > 4096 or any(ch.isspace() for ch in token_limpo):
        raise AnuncioMetaErro("Informe um token de sistema Meta Ads (ads_management) válido e sem espaços.")

    key = _resolver_chave_tokens(cfg)
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conector_leitura = _exigir_conector_leitura_dona(conn, marca_dona_id=marca_dona_id, conta_id=conta_id)
        conta_norm = conector_leitura["conta_id"]
        if not conta_habilitada(cfg.config_dir, conta_norm):
            raise AnuncioAcessoNegadoErro("Esta conta não foi habilitada para operação no Social.")
        nome_limpo = (nome or "").strip()[:120] or f"Escrita Meta Ads ({conta_norm})"

        # Impede cadastrar em marca diferente se já existe registro de outra marca dona para a mesma conta
        existente = conn.execute(
            "SELECT id, marca_dona_id FROM meta_ads_credenciais_escrita WHERE conta_id = ?",
            (conta_norm,),
        ).fetchone()
        if existente and int(existente["marca_dona_id"]) != marca_dona_id:
            raise AnuncioAcessoNegadoErro("Esta conta Meta Ads pertence a outra marca dona.")

        token_cifrado = cifrar_segredo(
            token_limpo,
            key,
            aad=_aad_credencial_escrita(marca_dona_id, conta_norm),
        )
        conn.execute(
            """
            INSERT INTO meta_ads_credenciais_escrita (
                marca_dona_id, conta_id, nome, token_cifrado, ativo,
                atualizado_por_usuario_id, atualizado_por_username,
                desautorizado_em, desautorizado_por_username,
                criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, 1, ?, ?, NULL, '', ?, ?)
            ON CONFLICT(conta_id) DO UPDATE SET
                nome = excluded.nome,
                token_cifrado = excluded.token_cifrado,
                ultimo_teste_em = NULL, ultimo_teste_ok = NULL, ultimo_teste_detalhe = '',
                moeda_conta = '', fuso_conta = '', status_conta = '',
                ativo = 1,
                atualizado_por_usuario_id = excluded.atualizado_por_usuario_id,
                atualizado_por_username = excluded.atualizado_por_username,
                desautorizado_em = NULL,
                desautorizado_por_username = '',
                atualizado_em = excluded.atualizado_em
            """,
            (
                marca_dona_id,
                conta_norm,
                nome_limpo,
                token_cifrado,
                sessao.usuario_id,
                sessao.username,
                agora,
                agora,
            ),
        )
        _registrar_auditoria_anuncio(
            conn,
            evento="credencial_escrita_salva",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_dona_id,
            detalhe=f"conta={conta_norm} nome={nome_limpo}",
            segredos=(token_limpo,),
            clock=clock,
        )

    return {
        "ok": True,
        "conta_id": conta_norm,
        "nome": nome_limpo,
        "ativa": True,
        "atualizado_em": agora,
    }


def desautorizar_credencial_escrita_meta(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_dona_slug: str,
    conta_id: str,
    confirmar_desautorizacao: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Desautoriza a credencial de escrita de forma não destrutiva, com aviso proporcional se houver campanhas ativas."""
    if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem desautorizar a credencial de escrita.")
    if not confirmar_desautorizacao:
        raise AnuncioMetaErro("Confirme explicitamente que deseja desautorizar a credencial de escrita.")
    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM meta_ads_credenciais_escrita WHERE marca_dona_id = ? AND conta_id = ?",
            (marca_dona_id, conta_norm),
        ).fetchone()
        if not row:
            raise AnuncioNaoEncontradoErro("Credencial de escrita não encontrada nesta marca dona.")
        ativas_count = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM anuncios_campanhas
                 WHERE conta_id = ? AND status IN ('ativa', 'ativando', 'pendente_conciliacao')
                """,
                (conta_norm,),
            ).fetchone()[0]
        )
        conn.execute(
            """
            UPDATE meta_ads_credenciais_escrita
               SET ativo = 0,
                   token_cifrado = '',
                   desautorizado_em = ?,
                   desautorizado_por_username = ?,
                   atualizado_em = ?
             WHERE id = ?
            """,
            (agora, sessao.username, agora, int(row["id"])),
        )
        # Avança fence_epoch e invalida aprovações pendentes das campanhas vinculadas a esta conta
        camps_afetadas = conn.execute(
            "SELECT id, status FROM anuncios_campanhas WHERE conta_id = ? ORDER BY id ASC",
            (conta_norm,),
        ).fetchall()
        em_voo_ids = [int(cr["id"]) for cr in camps_afetadas if str(cr["status"]) in ("ativando", "ajustando")]
        conn.execute(
            "UPDATE anuncios_campanhas SET fence_epoch = fence_epoch + 1, atualizado_em = ? WHERE conta_id = ?",
            (agora, conta_norm),
        )
        aprov_inv = 0
        for cr in camps_afetadas:
            aprov_inv += _invalidar_aprovacoes_campanha_conn(
                conn,
                campanha_id=int(cr["id"]),
                agora=agora,
                motivo="credencial_desautorizada",
            )
        _registrar_auditoria_anuncio(
            conn,
            evento="credencial_escrita_desautorizada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_dona_id,
            detalhe=f"conta={conta_norm} campanhas_ativas_no_momento={ativas_count} aprovacoes_invalidadas={aprov_inv}",
            clock=clock,
        )

    # Barreira de linearizabilidade: aguarda qualquer decisão final em curso sair da trava exclusiva
    for cid_voo in em_voo_ids:
        try:
            with _trava_campanha_execucao(cfg.db_path, cid_voo):
                pass
        except _TravaCampanhaTimeoutErro:
            pass

    aviso_prop = ""
    if ativas_count > 0:
        rotulo_camp = (
            "1 campanha ativa ou em conciliação"
            if ativas_count == 1
            else f"{ativas_count} campanhas ativas ou em conciliação"
        )
        aviso_prop = (
            f"Atenção: havia {rotulo_camp} nesta conta. "
            "Os registros locais e o histórico foram preservados, mas o Social não poderá pausá-las "
            "remotamente até que uma nova credencial de escrita seja autorizada."
        )
    return {
        "ok": True,
        "conta_id": conta_norm,
        "ativa": False,
        "campanhas_ativas_no_momento": ativas_count,
        "aviso_proporcional": aviso_prop,
        "desautorizado_em": agora,
    }


def testar_credencial_escrita_meta(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_dona_slug: str,
    conta_id: str,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Teste inócuo: verificar_conta() + validar_campanha(validate_only), zero objetos reais e zero gasto."""
    if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores da marca dona podem testar a credencial de escrita.")
    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)

    with connect(cfg.db_path) as conn:
        cred_row, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=marca_dona_id, conta_id=conta_norm
        )
        pag_row = conn.execute(
            """
            SELECT pagina_id, instagram_id
              FROM meta_ads_paginas_produto
             WHERE marca_dona_id = ? AND conta_id = ? AND ativa = 1
             ORDER BY id ASC LIMIT 1
            """,
            (marca_dona_id, conta_norm),
        ).fetchone()

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    agora_dt = _now_utc(clock)
    ini_teste = (agora_dt + dt.timedelta(days=1)).isoformat(timespec="seconds")
    fim_teste = (agora_dt + dt.timedelta(days=8)).isoformat(timespec="seconds")
    spec_validate_only = {
        "nome": "Teste inócuo validate_only Social Arcadya",
        "objetivo": "trafego",
        "pagina_id": str(pag_row["pagina_id"]) if pag_row else "100000000000000",
        "instagram_id": str(pag_row["instagram_id"]) if (pag_row and pag_row["instagram_id"]) else None,
        "url_destino": "https://www.example.com/",
        "orcamento_centavos": 5000,
        "inicio": ini_teste,
        "fim": fim_teste,
        "paises": ["BR"],
        "idade_min": 18,
        "idade_max": 65,
        "pixel_id": None,
        "evento": None,
        "app_id": None,
        "loja_url": None,
        "categoria_especial": CATEGORIA_ESPECIAL_PERMITIDA,
        "variantes": [
            {
                "nome": "Validacao sintetica",
                "mensagem": "Teste de validação sem criação real.",
                "titulo": "Validação técnica",
                "cta": "LEARN_MORE",
                "tipo": "imagem",
            }
        ],
    }

    agora_iso = _iso_from_clock(clock)
    try:
        info_conta = api.verificar_conta()
        if not isinstance(info_conta, dict):
            raise AnuncioMetaErro("Resposta inesperada ao verificar a conta Meta.")
        id_retornado = normalizar_conta_id_midia("meta_ads", str(info_conta.get("id") or ""))
        if id_retornado != conta_norm:
            raise AnuncioMetaErro("A conta retornada pela Meta diverge da conta cadastrada.")
        moeda = str(info_conta.get("currency") or "").strip().upper()
        fuso = str(info_conta.get("timezone_name") or "").strip()
        status_conta = str(info_conta.get("account_status") or "").strip()
        if status_conta not in ("1", "ACTIVE"):
            raise AnuncioMetaErro(f"Conta Meta Ads não está ativa para veiculação (status={status_conta}).")
        if moeda != "BRL":
            raise AnuncioMetaErro(f"Moeda da conta Meta ({moeda}) diverge de BRL exigido pelo Social.")
        val_res = api.validar_campanha(spec_validate_only)
        if not isinstance(val_res, dict) or not (val_res.get("valido") is True and val_res.get("modo") == "validate_only"):
            raise AnuncioMetaErro("A Meta não confirmou a validação sem criação.")
        detalhe_ok = f"Conta {conta_norm} verificada ({moeda or 'BRL'}, {fuso or 'fuso padrão'}) + validate_only OK."
        with connect(cfg.db_path) as conn:
            salvo = conn.execute(
                """
                UPDATE meta_ads_credenciais_escrita
                   SET moeda_conta = ?, fuso_conta = ?, status_conta = ?,
                       ultimo_teste_em = ?, ultimo_teste_ok = 1, ultimo_teste_detalhe = ?,
                       atualizado_em = ?
                 WHERE id = ? AND ativo = 1 AND token_cifrado = ?
                """,
                (moeda, fuso, status_conta, agora_iso, detalhe_ok, agora_iso, int(cred_row["id"]), cred_row["token_cifrado"]),
            )
            if salvo.rowcount != 1:
                raise AnuncioConflitoErro("A credencial foi trocada durante a validação. Teste a credencial atual.")
            _registrar_auditoria_anuncio(
                conn,
                evento="credencial_escrita_testada_ok",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca_dona_id,
                detalhe=detalhe_ok,
                segredos=(token,),
                clock=clock,
            )
        return {
            "ok": True,
            "conta_id": conta_norm,
            "moeda": moeda,
            "fuso_horario": fuso,
            "account_status": status_conta,
            "validacao": {"valido": True, "modo": "validate_only"},
            "detalhe": detalhe_ok,
            "testado_em": agora_iso,
        }
    except AnuncioConflitoErro:
        raise
    except Exception as exc:
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        with connect(cfg.db_path) as conn:
            salvo = conn.execute(
                """
                UPDATE meta_ads_credenciais_escrita
                   SET ultimo_teste_em = ?, ultimo_teste_ok = 0, ultimo_teste_detalhe = ?, atualizado_em = ?
                 WHERE id = ? AND ativo = 1 AND token_cifrado = ?
                """,
                (agora_iso, msg_limpa, agora_iso, int(cred_row["id"]), cred_row["token_cifrado"]),
            )
            if salvo.rowcount != 1:
                raise AnuncioConflitoErro("A credencial foi trocada durante a validação. Teste a credencial atual.")
            _registrar_auditoria_anuncio(
                conn,
                evento="credencial_escrita_testada_erro",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca_dona_id,
                detalhe=msg_limpa,
                segredos=(token,),
                clock=clock,
            )
        raise AnuncioMetaErro(msg_limpa) from None


testar_credencial_escrita_meta.__test__ = False  # evita coleta acidental pelo pytest


def vincular_pagina_produto(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_dona_slug: str,
    conta_id: str,
    marca_produto_slug: str,
    pagina_id: str,
    pagina_nome: str = "",
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    instagram_id: str = "",
    instagram_handle: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Vincula UMA Página Meta autorizada a UM produto (exige aprovador com escopo na dona e no destino)."""
    if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem vincular páginas autorizadas a produtos.")
    marca_dona = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca_dona or not marca_dona["ativa"] or not sessao.tem_marca(int(marca_dona["id"])):
        raise AnuncioNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_prod = obter_marca_por_slug(cfg.db_path, marca_produto_slug)
    if not marca_prod or not marca_prod["ativa"]:
        raise AnuncioMetaErro("Produto de destino não encontrado ou inativo.")
    if not sessao.tem_marca(int(marca_prod["id"])):
        raise AnuncioAcessoNegadoErro("Você não tem autorização sobre o produto de destino informado.")

    pid = (pagina_id or "").strip()
    if not _NUM_ID_RE.fullmatch(pid):
        raise AnuncioMetaErro("ID da Página Meta inválido (informe apenas dígitos, 5 a 32 caracteres).")
    from app.ads_painel_conta import confirmar_pagina_conta
    with connect(cfg.db_path) as conn:
        cred_pre, _ = _carregar_credencial_escrita_ativa(cfg, conn, marca_dona_id=int(marca_dona["id"]), conta_id=conta_id)
    item = confirmar_pagina_conta(cfg, sessao, marca_dona_slug, pid, conta_id=conta_id,
                                  api_factory=api_factory, transport=transport)
    pnome = str(item["nome"] or pid)[:120]
    ig_id = str(item.get("instagram_id") or "")
    if instagram_id and str(instagram_id).strip() != ig_id:
        raise AnuncioAcessoNegadoErro("A Meta não confirmou este Instagram para a página selecionada.")
    ig_handle = str(item.get("instagram_handle") or "")[:80]
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
            raise AnuncioAcessoNegadoErro("A autorização de gestão da conta foi revogada.")
        for mid in {int(marca_dona["id"]), int(marca_prod["id"])}:
            _exigir_usuario_aprovador_escopo_conn(conn, sessao, mid)
        cred_final, _ = _carregar_credencial_escrita_ativa(cfg, conn, marca_dona_id=int(marca_dona["id"]), conta_id=conta_id)
        if not hmac.compare_digest(str(cred_pre["token_cifrado"]), str(cred_final["token_cifrado"])):
            raise AnuncioConflitoErro("A credencial mudou durante a confirmação da página. Recarregue o catálogo.")
        conector_leitura = _exigir_conector_leitura_dona(
            conn, marca_dona_id=int(marca_dona["id"]), conta_id=conta_id
        )
        conta_norm = conector_leitura["conta_id"]

        conflito = conn.execute(
            """
            SELECT id, marca_produto_id, instagram_id FROM meta_ads_paginas_produto
             WHERE conta_id = ? AND pagina_id = ? AND ativa = 1
            """,
            (conta_norm, pid),
        ).fetchone()
        if conflito:
            if int(conflito["marca_produto_id"]) == int(marca_prod["id"]):
                if item.get("instagram_pendente") and conflito["instagram_id"]:
                    raise AnuncioConflitoErro("A Meta limitou a consulta do Instagram. O vínculo anterior foi preservado.")
                conn.execute(
                    """
                    UPDATE meta_ads_paginas_produto
                       SET pagina_nome = ?, instagram_id = ?, instagram_handle = ?,
                           vinculado_por_usuario_id = ?, vinculado_por_username = ?, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (pnome, ig_id, ig_handle, sessao.usuario_id, sessao.username, agora, int(conflito["id"])),
                )
                vid = int(conflito["id"])
            else:
                raise AnuncioConflitoErro(
                    "Esta Página Meta já está vinculada a outro produto. Desvincule primeiro antes de reatribuir."
                )
        else:
            cur = conn.execute(
                """
                INSERT INTO meta_ads_paginas_produto (
                    marca_dona_id, conta_id, marca_produto_id, pagina_id, pagina_nome,
                    instagram_id, instagram_handle, ativa,
                    vinculado_por_usuario_id, vinculado_por_username, criado_em, atualizado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    int(marca_dona["id"]),
                    conta_norm,
                    int(marca_prod["id"]),
                    pid,
                    pnome,
                    ig_id,
                    ig_handle,
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                    agora,
                ),
            )
            vid = int(cur.lastrowid)

        _registrar_auditoria_anuncio(
            conn,
            evento="pagina_produto_vinculada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca_prod["id"]),
            detalhe=f"dona={marca_dona['slug']} conta={conta_norm} pagina={pid} produto={marca_prod['slug']}",
            clock=clock,
        )

    return {
        "id": vid,
        "conta_id": conta_norm,
        "marca_produto_slug": str(marca_prod["slug"]),
        "marca_produto_nome": str(marca_prod["nome"]),
        "pagina_id": pid,
        "pagina_nome": pnome,
        "instagram_id": ig_id,
        "instagram_handle": ig_handle,
        "instagram_pendente": bool(item.get("instagram_pendente")),
        "ativa": True,
    }


def desvincular_pagina_produto(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_dona_slug: str,
    vinculo_id: int,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem desvincular páginas.")
    if not alcada_ativa(cfg.config_dir, sessao, "administrar_conta"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    marca_dona = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca_dona or not marca_dona["ativa"] or not sessao.tem_marca(int(marca_dona["id"])):
        raise AnuncioNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM meta_ads_paginas_produto WHERE id = ? AND marca_dona_id = ? AND ativa = 1",
            (int(vinculo_id), int(marca_dona["id"])),
        ).fetchone()
        if not row:
            raise AnuncioNaoEncontradoErro("Vínculo de página não encontrado.")
        if not sessao.tem_marca(int(row["marca_produto_id"])):
            raise AnuncioAcessoNegadoErro(
                "Esta página está vinculada a um produto fora do seu escopo autorizado."
            )
        conn.execute(
            "UPDATE meta_ads_paginas_produto SET ativa = 0, atualizado_em = ? WHERE id = ?",
            (agora, int(vinculo_id)),
        )
        camps_pag = conn.execute(
            "SELECT id, status FROM anuncios_campanhas WHERE pagina_vinculo_id = ? ORDER BY id ASC",
            (int(vinculo_id),),
        ).fetchall()
        em_voo_ids = [int(cr["id"]) for cr in camps_pag if str(cr["status"]) in ("ativando", "ajustando")]
        conn.execute(
            "UPDATE anuncios_campanhas SET fence_epoch = fence_epoch + 1, atualizado_em = ? WHERE pagina_vinculo_id = ?",
            (agora, int(vinculo_id)),
        )
        aprov_inv = 0
        for cr in camps_pag:
            aprov_inv += _invalidar_aprovacoes_campanha_conn(
                conn,
                campanha_id=int(cr["id"]),
                agora=agora,
                motivo="pagina_desvinculada",
            )
        _registrar_auditoria_anuncio(
            conn,
            evento="pagina_produto_desvinculada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(row["marca_produto_id"]),
            detalhe=f"dona={marca_dona['slug']} conta={row['conta_id']} pagina={row['pagina_id']} aprovacoes_invalidadas={aprov_inv}",
            clock=clock,
        )

    for cid_voo in em_voo_ids:
        try:
            with _trava_campanha_execucao(cfg.db_path, cid_voo):
                pass
        except _TravaCampanhaTimeoutErro:
            pass
    return {"ok": True, "vinculo_id": int(vinculo_id)}


def obter_configuracao_escrita_publica(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
) -> dict[str, Any]:
    """Getter publicizado e sem segredos da configuração de escrita Meta Ads (isolado por escopo)."""
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    marca_id = int(marca["id"])

    with connect(cfg.db_path) as conn:
        conectores_leitura = _buscar_conectores_leitura_meta_ativos(conn)
        conector_proprio = next((c for c in conectores_leitura if int(c["marca_id"]) == marca_id), None)

        # Páginas vinculadas exclusivamente a ESTA marca/produto
        paginas_produto = [
            {
                "id": int(r["id"]),
                "pagina_id": str(r["pagina_id"]),
                "pagina_nome": str(r["pagina_nome"]),
                "instagram_id": str(r["instagram_id"] or ""),
                "instagram_handle": str(r["instagram_handle"] or ""),
            }
            for r in conn.execute(
                """
                SELECT id, pagina_id, pagina_nome, instagram_id, instagram_handle, conta_id, marca_dona_id
                  FROM meta_ads_paginas_produto
                 WHERE marca_produto_id = ? AND ativa = 1
                 ORDER BY pagina_nome COLLATE NOCASE, id ASC
                """,
                (marca_id,),
            ).fetchall()
        ]

        # Verifica se há gateway ativo atendendo esta marca (sem revelar conta_id/dona para destino-only!)
        gateway_pronto_produto = False
        validado_produto = False
        if paginas_produto:
            p0 = conn.execute(
                """
                SELECT p.marca_dona_id, p.conta_id, ce.ultimo_teste_ok
                  FROM meta_ads_paginas_produto p
                  JOIN meta_ads_credenciais_escrita ce
                    ON ce.marca_dona_id = p.marca_dona_id AND ce.conta_id = p.conta_id AND ce.ativo = 1
                 WHERE p.marca_produto_id = ? AND p.ativa = 1
                 LIMIT 1
                """,
                (marca_id,),
            ).fetchone()
            if p0:
                validado_produto = p0["ultimo_teste_ok"] == 1
                gateway_pronto_produto = any(
                    int(c["marca_id"]) == int(p0["marca_dona_id"]) and c["conta_id"] == str(p0["conta_id"])
                    for c in conectores_leitura
                )

        if conector_proprio is None:
            # Marca destino (não é dona da conta central): ZERO vazamento de conta_id, marca dona ou irmãos!
            return {
                "marca_slug": str(marca["slug"]),
                "marca_nome": str(marca["nome"]),
                "eh_dona_conta_central": False,
                "pode_gerir_credencial": False,
                "gateway_escrita_ativo": gateway_pronto_produto,
                "gateway_verificado": bool(gateway_pronto_produto and validado_produto),
                "paginas_produto": paginas_produto,
                "motivo_indisponibilidade": (
                    ""
                    if gateway_pronto_produto
                    else (
                        "Nenhuma Página Meta autorizada vinculada a este produto."
                        if not paginas_produto
                        else "Gateway central de escrita Meta Ads não está ativo no momento."
                    )
                ),
            }

        # Marca dona: mostra metadados públicos (NUNCA o token!)
        conta_norm = conector_proprio["conta_id"]
        cred_row = conn.execute(
            """
            SELECT id, conta_id, nome, ativo, moeda_conta, fuso_conta, status_conta,
                   ultimo_teste_em, ultimo_teste_ok, ultimo_teste_detalhe,
                   atualizado_por_username, atualizado_em, desautorizado_em, desautorizado_por_username
              FROM meta_ads_credenciais_escrita
             WHERE marca_dona_id = ? AND conta_id = ?
            """,
            (marca_id, conta_norm),
        ).fetchone()
        ativas_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM anuncios_campanhas WHERE conta_id = ? AND status IN ('ativa', 'ativando', 'pendente_conciliacao')",
                (conta_norm,),
            ).fetchone()[0]
        )

        # Páginas vinculadas desta conta central (filtrando produtos fora do escopo do usuário!)
        paginas_centrais_out: list[dict[str, Any]] = []
        for pr in conn.execute(
            """
            SELECT p.*, m.slug AS produto_slug, m.nome AS produto_nome
              FROM meta_ads_paginas_produto p
              JOIN marcas m ON m.id = p.marca_produto_id
             WHERE p.marca_dona_id = ? AND p.conta_id = ? AND p.ativa = 1
             ORDER BY m.nome COLLATE NOCASE, p.pagina_nome COLLATE NOCASE
            """,
            (marca_id, conta_norm),
        ).fetchall():
            no_escopo = sessao.tem_marca(int(pr["marca_produto_id"]))
            if not no_escopo:
                continue
            paginas_centrais_out.append(
                {
                    "id": int(pr["id"]),
                    "pagina_id": str(pr["pagina_id"]),
                    "pagina_nome": str(pr["pagina_nome"]),
                    "instagram_id": str(pr["instagram_id"] or ""),
                    "instagram_handle": str(pr["instagram_handle"] or ""),
                    "produto_slug": str(pr["produto_slug"]) if no_escopo else None,
                    "produto_nome": str(pr["produto_nome"]) if no_escopo else "Outra marca (fora do seu escopo)",
                    "no_escopo": no_escopo,
                    "pode_desvincular": bool(sessao.pode_decidir and no_escopo),
                }
            )

        marcas_aut = listar_marcas_usuario(cfg.db_path, sessao.usuario_id)
        cred_ativa = bool(cred_row and int(cred_row["ativo"]) == 1)

        return {
            "marca_slug": str(marca["slug"]),
            "marca_nome": str(marca["nome"]),
            "eh_dona_conta_central": True,
            "pode_gerir_credencial": alcada_ativa(cfg.config_dir, sessao, "administrar_conta"),
            "pode_consultar_cobranca": alcada_ativa(cfg.config_dir, sessao, "consultar_cobranca"),
            "conta_id": conta_norm,
            "conector_leitura_nome": str(conector_proprio["nome"]),
            "gateway_escrita_ativo": cred_ativa,
            "gateway_verificado": bool(cred_ativa and cred_row["ultimo_teste_ok"] == 1),
            "credencial": {
                "configurada": cred_row is not None,
                "ativa": cred_ativa,
                "nome": str(cred_row["nome"]) if cred_row else "",
                "moeda_conta": str(cred_row["moeda_conta"]) if cred_row else "",
                "fuso_conta": str(cred_row["fuso_conta"]) if cred_row else "",
                "status_conta": str(cred_row["status_conta"]) if cred_row else "",
                "ultimo_teste_em": cred_row["ultimo_teste_em"] if cred_row else None,
                "ultimo_teste_ok": (
                    bool(cred_row["ultimo_teste_ok"])
                    if (cred_row and cred_row["ultimo_teste_ok"] is not None)
                    else None
                ),
                "ultimo_teste_detalhe": str(cred_row["ultimo_teste_detalhe"]) if cred_row else "",
                "atualizado_por_username": str(cred_row["atualizado_por_username"]) if cred_row else "",
                "atualizado_em": cred_row["atualizado_em"] if cred_row else None,
                "desautorizado_em": cred_row["desautorizado_em"] if cred_row else None,
            },
            "campanhas_ativas_conta": ativas_count,
            "paginas_produto": paginas_produto,
            "paginas_centrais": paginas_centrais_out,
            "destinos_autorizados": [
                {"id": int(m["id"]), "slug": str(m["slug"]), "nome": str(m["nome"])}
                for m in marcas_aut
            ],
            "motivo_indisponibilidade": (
                ""
                if (cred_ativa and paginas_produto)
                else (
                    "Cadastre e teste a credencial de escrita Meta Ads (ads_management)."
                    if not cred_ativa
                    else "Vincule uma Página Meta autorizada a este produto para publicar."
                )
            ),
        }


# --- Montagem de spec canônico e fingerprint SHA-256 ---


def _validar_e_montar_variantes_payload(
    conn: sqlite3.Connection,
    *,
    marca_id: int,
    variantes_in: list[dict[str, Any]],
    objetivo: str = "",
) -> list[dict[str, Any]]:
    if not isinstance(variantes_in, list) or not variantes_in:
        raise AnuncioMetaErro("Inclua ao menos uma variante de criativo (imagem ou vídeo).")
    if len(variantes_in) > MAX_VARIANTES_CAMPANHA:
        raise AnuncioMetaErro(f"Máximo de {MAX_VARIANTES_CAMPANHA} variantes por campanha.")

    ctas_obj = OBJETIVOS_CATALOGO.get(objetivo, {}).get("ctas_validos") or tuple(CTAS_SUPORTADOS.keys())
    out: list[dict[str, Any]] = []
    for idx, v in enumerate(variantes_in, start=1):
        if not isinstance(v, dict):
            raise AnuncioMetaErro(f"Variante #{idx} inválida.")
        nome = str(v.get("nome") or f"Variante {idx}").strip()[:120]
        mensagem = str(v.get("mensagem") or "").strip()[:2200]
        titulo = str(v.get("titulo") or "").strip()[:255]
        cta = str(v.get("cta") or "LEARN_MORE").strip().upper()
        if not mensagem:
            raise AnuncioMetaErro(f"Informe o texto principal (mensagem) da variante '{nome}'.")
        if not titulo:
            raise AnuncioMetaErro(f"Informe o título da variante '{nome}'.")
        if cta not in CTAS_SUPORTADOS or cta not in ctas_obj:
            raise AnuncioMetaErro(
                f"Chamada para ação (CTA) '{cta}' não suportada para o objetivo '{objetivo or 'selecionado'}'."
            )

        midia_id_raw = v.get("midia_id")
        try:
            midia_id = int(midia_id_raw)
        except (TypeError, ValueError) as exc:
            raise AnuncioMetaErro(f"Selecione um arquivo de criativo válido na variante '{nome}'.") from exc

        m_row = conn.execute(
            "SELECT * FROM anuncios_midias WHERE id = ? AND marca_id = ?",
            (midia_id, int(marca_id)),
        ).fetchone()
        if not m_row:
            raise AnuncioMetaErro(f"Arquivo de criativo não encontrado nesta marca (variante '{nome}').")

        tipo = str(m_row["tipo"])
        capa_id: int | None = None
        capa_sha = ""
        if tipo == "video":
            capa_cand = v.get("capa_midia_id") or m_row["capa_midia_id"]
            if not capa_cand:
                raise AnuncioMetaErro(
                    f"A variante em vídeo '{nome}' exige uma imagem de capa válida."
                )
            c_row = conn.execute(
                "SELECT * FROM anuncios_midias WHERE id = ? AND marca_id = ? AND tipo = 'imagem'",
                (int(capa_cand), int(marca_id)),
            ).fetchone()
            if not c_row:
                raise AnuncioMetaErro(f"Imagem de capa inválida ou de outra marca na variante '{nome}'.")
            capa_id = int(c_row["id"])
            capa_sha = str(c_row["sha256"])

        chave_var = hashlib.sha256(
            f"{idx}:{nome}:{tipo}:{m_row['sha256']}:{capa_sha}:{titulo}:{cta}".encode("utf-8")
        ).hexdigest()[:16]
        out.append(
            {
                "ordem": idx,
                "chave_variante": chave_var,
                "nome": nome,
                "mensagem": mensagem,
                "titulo": titulo,
                "cta": cta,
                "tipo": tipo,
                "midia_id": int(m_row["id"]),
                "midia_sha256": str(m_row["sha256"]),
                "capa_midia_id": capa_id,
                "capa_sha256": capa_sha,
            }
        )
    return out


def _montar_spec_canonico_e_fingerprint(
    *,
    marca_slug: str,
    conta_id: str,
    pagina_id: str,
    instagram_id: str,
    nome: str,
    objetivo_info: dict[str, Any],
    orcamento_centavos: int,
    inicio_iso: str,
    fim_iso: str,
    paises: list[str],
    idade_min: int,
    idade_max: int,
    variantes: list[dict[str, Any]],
    publico: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    payload = {
        "versao_esquema": 1,
        "marca_slug": marca_slug,
        "conta_id": conta_id,
        "nome": nome,
        "objetivo": objetivo_info["objetivo"],
        "pagina_id": pagina_id,
        "instagram_id": instagram_id or None,
        "url_destino": objetivo_info["url_destino"],
        "orcamento_centavos": int(orcamento_centavos),
        "inicio": inicio_iso,
        "fim": fim_iso,
        "paises": list(paises),
        "idade_min": int(idade_min),
        "idade_max": int(idade_max),
        "pixel_id": objetivo_info["pixel_id"] or None,
        "evento": objetivo_info["evento"] or None,
        "app_id": objetivo_info["app_id"] or None,
        "loja_url": objetivo_info["loja_url"] or None,
        "categoria_especial": CATEGORIA_ESPECIAL_PERMITIDA,
        "variantes": [
            {
                "ordem": v["ordem"],
                "nome": v["nome"],
                "mensagem": v["mensagem"],
                "titulo": v["titulo"],
                "cta": v["cta"],
                "tipo": v["tipo"],
                "midia_sha256": v["midia_sha256"],
                "capa_sha256": v["capa_sha256"] or None,
            }
            for v in variantes
        ],
    }
    if publico:
        # Só entra quando existe: a impressão digital das revisões sem público detalhado continua a mesma.
        payload["publico_detalhado"] = publico
    canon = _canonical_json(payload)
    fp = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    return payload, fp


def _publico_da_revisao(revisao: Mapping[str, Any]) -> dict[str, Any] | None:
    """Público detalhado gravado na revisão, ou None quando ela é aberta (só país e idade)."""
    bruto = str(revisao.get("publico_detalhado_json") or "")
    return json.loads(bruto) if bruto else None


def _lista_da_revisao_liberada(cfg: AppConfig, marca: Mapping[str, Any], revisao: Mapping[str, Any]) -> bool:
    listas = (_publico_da_revisao(revisao) or {}).get("listas")
    return not listas or lista_liberada(cfg.config_dir, str(marca["slug"]), listas)


def _exigir_lista_liberada(cfg: AppConfig, marca: Mapping[str, Any], revisao: Mapping[str, Any]) -> None:
    """Lista retirada do arquivo privado não vai mais à Meta, nem em revisão já aprovada."""
    if not _lista_da_revisao_liberada(cfg, marca, revisao):
        raise AnuncioAcessoNegadoErro("Este público de lista não está liberado para esta marca.")


def _reconferir_na_escrita(api: Any, conferir: Callable[[], None]) -> dict[str, Any]:
    """A API lê a Meta antes de gravar o conjunto, e nesse intervalo a lista ou a autorização pode ser retirada."""
    from app.meta_ads_api import MetaAdsAPI
    return {"antes_de_gravar": conferir} if isinstance(api, MetaAdsAPI) else {}


def _resolver_publico(chave: str | None, *, objetivo: str, config_dir: Path, marca_slug: str) -> dict[str, Any] | None:
    try:
        publico = resolver_publico(chave, config_dir=config_dir, marca_slug=marca_slug)
    except PublicoMetaErro as exc:
        raise AnuncioMetaErro(str(exc)) from None
    if publico and objetivo != "trafego":
        raise AnuncioMetaErro("Público específico está disponível só para campanhas de tráfego.")
    return publico


def _spec_para_meta_api(revisao_row: dict[str, Any], variantes_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Constrói o dict `spec` exatamente conforme o contrato compartilhado com `app/meta_ads_api.py`."""
    return {
        "nome": str(revisao_row["nome"]),
        "objetivo": str(revisao_row["objetivo"]),
        "pagina_id": str(revisao_row["pagina_id"]),
        "instagram_id": str(revisao_row["instagram_id"]) if revisao_row["instagram_id"] else None,
        "url_destino": str(revisao_row["url_destino"]),
        "orcamento_centavos": int(revisao_row["orcamento_centavos"]),
        "inicio": str(revisao_row["inicio_iso"]),
        "fim": str(revisao_row["fim_iso"]),
        "paises": json.loads(revisao_row["paises_json"] or '["BR"]'),
        "idade_min": int(revisao_row["idade_min"]),
        "idade_max": int(revisao_row["idade_max"]),
        "publico_detalhado": (_publico_da_revisao(revisao_row) or {}).get("grupos") or None,
        "publico_listas": (_publico_da_revisao(revisao_row) or {}).get("listas"),
        "pixel_id": str(revisao_row["pixel_id"]) if revisao_row["pixel_id"] else None,
        "evento": str(revisao_row["evento"]) if revisao_row["evento"] else None,
        "app_id": str(revisao_row["app_id"]) if revisao_row["app_id"] else None,
        "loja_url": str(revisao_row["loja_url"]) if revisao_row["loja_url"] else None,
        "categoria_especial": str(revisao_row["categoria_especial"] or CATEGORIA_ESPECIAL_PERMITIDA),
        "variantes": [
            {
                "nome": str(v["nome"]),
                "mensagem": str(v["mensagem"]),
                "titulo": str(v["titulo"]),
                "cta": str(v["cta"]),
                "tipo": str(v["tipo"]),
            }
            for v in variantes_rows
        ],
    }


def _resolver_pagina_vinculo_produto(
    conn: sqlite3.Connection,
    *,
    marca_id: int,
    pagina_vinculo_id: int | None,
    obrigatoria: bool = False,
) -> dict[str, Any] | None:
    """Resolve e valida vínculo de Página exclusivamente pertencente a `marca_id`."""
    if pagina_vinculo_id is None:
        if obrigatoria:
            raise AnuncioMetaErro("Selecione uma Página Meta autorizada vinculada a este produto.")
        return None
    row = conn.execute(
        """
        SELECT * FROM meta_ads_paginas_produto
         WHERE id = ? AND marca_produto_id = ? AND ativa = 1
        """,
        (int(pagina_vinculo_id), int(marca_id)),
    ).fetchone()
    if not row:
        raise AnuncioAcessoNegadoErro(
            "A Página selecionada não está autorizada ou pertence a outro produto."
        )
    return dict(row)


# --- Criação e revisão local (rascunho / ajuste em pausa) ---


def criar_rascunho_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str,
    nome: str,
    objetivo: str,
    url_destino: str,
    orcamento_centavos: int,
    inicio: str,
    fim: str,
    variantes: list[dict[str, Any]],
    pagina_vinculo_id: int | None = None,
    paises: str | list[str] | None = None,
    idade_min: int = 18,
    idade_max: int = 65,
    pixel_id: str = "",
    evento: str = "",
    app_id: str = "",
    loja_url: str = "",
    categoria_especial: str = CATEGORIA_ESPECIAL_PERMITIDA,
    publico: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cria campanha local em estado `rascunho` com revisão r1 imutável (funciona mesmo sem conta conectada)."""
    if not sessao.pode_editar:
        raise AnuncioAcessoNegadoErro("Seu perfil permite apenas leitura.")
    nome_limpo = (nome or "").strip()[:160]
    if not nome_limpo:
        raise AnuncioMetaErro("Informe um nome claro para a campanha.")

    orc_c = validar_orcamento_centavos(orcamento_centavos)
    obj_info = validar_combinacao_objetivo(
        objetivo=objetivo,
        url_destino=url_destino,
        pixel_id=pixel_id,
        evento=evento,
        app_id=app_id,
        loja_url=loja_url,
        categoria_especial=categoria_especial,
    )
    paises_norm = validar_paises(paises)
    imin, imax = validar_faixa_etaria(idade_min, idade_max)

    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    publico_norm = _resolver_publico(
        publico, objetivo=obj_info["objetivo"], config_dir=cfg.config_dir, marca_slug=str(marca["slug"])
    )
    marca_id = int(marca["id"])
    fuso_marca = str(marca.get("fuso_horario") or "America/Sao_Paulo")

    inicio_iso = parse_iso_com_timezone(inicio, fuso_padrao=fuso_marca, campo="data de início")
    fim_iso = parse_iso_com_timezone(fim, fuso_padrao=fuso_marca, campo="data de término")
    validar_periodo_campanha(inicio_iso, fim_iso)

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        pag_vinc = _resolver_pagina_vinculo_produto(
            conn,
            marca_id=marca_id,
            pagina_vinculo_id=pagina_vinculo_id,
            obrigatoria=False,
        )
        # Se não informada mas existe exatamente 1 página vinculada ao produto, seleciona com segurança
        if pag_vinc is None and pagina_vinculo_id is None:
            pags_m = conn.execute(
                "SELECT * FROM meta_ads_paginas_produto WHERE marca_produto_id = ? AND ativa = 1 ORDER BY id ASC",
                (marca_id,),
            ).fetchall()
            if len(pags_m) == 1:
                pag_vinc = dict(pags_m[0])

        vars_norm = _validar_e_montar_variantes_payload(
            conn, marca_id=marca_id, variantes_in=variantes, objetivo=obj_info["objetivo"]
        )

        conta_id = str(pag_vinc["conta_id"]) if pag_vinc else ""
        marca_dona_id = int(pag_vinc["marca_dona_id"]) if pag_vinc else None
        pagina_id = str(pag_vinc["pagina_id"]) if pag_vinc else ""
        instagram_id = str(pag_vinc["instagram_id"] or "") if pag_vinc else ""
        pv_id = int(pag_vinc["id"]) if pag_vinc else None

        spec_dict, fingerprint = _montar_spec_canonico_e_fingerprint(
            marca_slug=str(marca["slug"]),
            conta_id=conta_id,
            pagina_id=pagina_id,
            instagram_id=instagram_id,
            nome=nome_limpo,
            objetivo_info=obj_info,
            orcamento_centavos=orc_c,
            inicio_iso=inicio_iso,
            fim_iso=fim_iso,
            paises=paises_norm,
            idade_min=imin,
            idade_max=imax,
            variantes=vars_norm,
            publico=publico_norm,
        )

        cur_c = conn.execute(
            """
            INSERT INTO anuncios_campanhas (
                marca_id, marca_dona_id, conta_id, pagina_vinculo_id, nome, status,
                criado_por_usuario_id, criado_por_username, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, 'rascunho', ?, ?, ?, ?)
            """,
            (
                marca_id,
                marca_dona_id,
                conta_id,
                pv_id,
                nome_limpo,
                sessao.usuario_id,
                sessao.username,
                agora,
                agora,
            ),
        )
        campanha_id = int(cur_c.lastrowid)

        cur_r = conn.execute(
            """
            INSERT INTO anuncios_revisoes (
                campanha_id, numero, fingerprint_sha256, spec_canonico_json,
                nome, objetivo, conta_id, pagina_vinculo_id, pagina_id, instagram_id,
                url_destino, orcamento_centavos, inicio_iso, fim_iso,
                paises_json, idade_min, idade_max, pixel_id, evento, app_id, loja_url,
                categoria_especial, publico_detalhado_json, variantes_count,
                criado_por_usuario_id, criado_por_username, criado_em
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campanha_id,
                fingerprint,
                _canonical_json(spec_dict),
                nome_limpo,
                obj_info["objetivo"],
                conta_id,
                pv_id,
                pagina_id,
                instagram_id,
                obj_info["url_destino"],
                orc_c,
                inicio_iso,
                fim_iso,
                _canonical_json(paises_norm),
                imin,
                imax,
                obj_info["pixel_id"],
                obj_info["evento"],
                obj_info["app_id"],
                obj_info["loja_url"],
                CATEGORIA_ESPECIAL_PERMITIDA,
                _canonical_json(publico_norm) if publico_norm else "",
                len(vars_norm),
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        revisao_id = int(cur_r.lastrowid)

        for v in vars_norm:
            conn.execute(
                """
                INSERT INTO anuncios_revisao_variantes (
                    revisao_id, ordem, chave_variante, nome, mensagem, titulo, cta,
                    tipo, midia_id, capa_midia_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    revisao_id,
                    v["ordem"],
                    v["chave_variante"],
                    v["nome"],
                    v["mensagem"],
                    v["titulo"],
                    v["cta"],
                    v["tipo"],
                    v["midia_id"],
                    v["capa_midia_id"],
                ),
            )

        conn.execute(
            "UPDATE anuncios_campanhas SET revisao_atual_id = ?, atualizado_em = ? WHERE id = ?",
            (revisao_id, agora, campanha_id),
        )
        _registrar_auditoria_anuncio(
            conn,
            evento="campanha_rascunho_criada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_id,
            campanha_id=campanha_id,
            revisao_id=revisao_id,
            detalhe=f"r1 fp={fingerprint[:12]} objetivo={obj_info['objetivo']} teto_centavos={orc_c} variantes={len(vars_norm)}",
            clock=clock,
        )

    return {
        "campanha_id": campanha_id,
        "revisao_id": revisao_id,
        "revisao_numero": 1,
        "fingerprint_sha256": fingerprint,
        "status": "rascunho",
    }


def _carregar_campanha_e_revisao_conn(
    conn: sqlite3.Connection,
    sessao: SessaoAtiva,
    campanha_id: int,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    camp = conn.execute("SELECT * FROM anuncios_campanhas WHERE id = ?", (int(campanha_id),)).fetchone()
    if not camp:
        raise AnuncioNaoEncontradoErro("Campanha não encontrada.")
    marca = conn.execute("SELECT * FROM marcas WHERE id = ? AND ativa = 1", (int(camp["marca_id"]),)).fetchone()
    if not marca or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Campanha não encontrada ou fora do seu escopo.")
    rev = conn.execute("SELECT * FROM anuncios_revisoes WHERE id = ?", (int(camp["revisao_atual_id"]),)).fetchone()
    if not rev:
        raise AnuncioMetaErro("Revisão atual da campanha não encontrada.")
    variantes = [
        dict(r)
        for r in conn.execute(
            """
            SELECT v.*,
                   m.nome_arquivo AS midia_nome, m.rel_path AS midia_relpath, m.mime_type AS midia_mime,
                   m.sha256 AS midia_sha256, m.largura AS midia_largura, m.altura AS midia_altura,
                   m.duracao_segundos AS midia_duracao,
                   cm.nome_arquivo AS capa_nome, cm.rel_path AS capa_relpath, cm.mime_type AS capa_mime,
                   cm.sha256 AS capa_sha256
              FROM anuncios_revisao_variantes v
              JOIN anuncios_midias m ON m.id = v.midia_id
              LEFT JOIN anuncios_midias cm ON cm.id = v.capa_midia_id
             WHERE v.revisao_id = ?
             ORDER BY v.ordem ASC, v.id ASC
            """,
            (int(rev["id"]),),
        ).fetchall()
    ]
    return dict(camp), dict(rev), variantes, dict(marca)


def editar_campanha_criar_revisao(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    nome: str | None = None,
    objetivo: str | None = None,
    url_destino: str | None = None,
    orcamento_centavos: int | None = None,
    inicio: str | None = None,
    fim: str | None = None,
    pagina_vinculo_id: int | None = None,
    paises: str | list[str] | None = None,
    idade_min: int | None = None,
    idade_max: int | None = None,
    pixel_id: str | None = None,
    evento: str | None = None,
    app_id: str | None = None,
    loja_url: str | None = None,
    categoria_especial: str | None = None,
    variantes: list[dict[str, Any]] | None = None,
    publico: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cria nova revisão imutável r(N+1).

    `publico`: None mantém o da revisão atual; "aberto" volta para país e idade; uma chave do catálogo troca.

    - Em `rascunho`: permite editar todos os campos e variantes.
    - Em `pausada` (já publicada na Meta): permite SOMENTE ajustar orçamento total, período e público
      (exige depois aprovação explícita + `aplicar_ajuste_campanha`).
    - Em `ativa`, `pendente_conciliacao` ou com operação em andamento: FALHA FECHADA (HTTP 409).
    """
    if not sessao.pode_editar:
        raise AnuncioAcessoNegadoErro("Seu perfil permite apenas leitura.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro("Existe uma operação em andamento para esta campanha.")
        st = str(camp["status"])
        ja_publicada = bool(camp["meta_campaign_id"])
        if st not in ("rascunho", "pausada"):
            raise AnuncioConflitoErro(
                "Não é possível editar uma campanha ativa ou pendente de conciliação. Pause a campanha primeiro."
            )
        fuso_marca = str(marca.get("fuso_horario") or "America/Sao_Paulo")

        if ja_publicada:
            # Em campanha pausada já publicada: só ajusta orçamento/período/público (não altera objetivo/página/variantes)
            if variantes is not None:
                raise AnuncioConflitoErro(
                    "Campanha já publicada só permite ajustar verba, prazo e público enquanto pausada."
                )
            if objetivo is not None and objetivo.strip().lower() != str(rev["objetivo"]):
                raise AnuncioConflitoErro("Não é possível alterar o objetivo após publicar na Meta.")
            if pagina_vinculo_id is not None and int(pagina_vinculo_id) != int(rev["pagina_vinculo_id"] or 0):
                raise AnuncioConflitoErro("Não é possível trocar a Página Meta após publicar na Meta.")

            nome_novo = str(rev["nome"])
            obj_info = validar_combinacao_objetivo(
                objetivo=str(rev["objetivo"]),
                url_destino=str(rev["url_destino"]),
                pixel_id=str(rev["pixel_id"] or ""),
                evento=str(rev["evento"] or ""),
                app_id=str(rev["app_id"] or ""),
                loja_url=str(rev["loja_url"] or ""),
                categoria_especial=str(rev["categoria_especial"] or CATEGORIA_ESPECIAL_PERMITIDA),
            )
            orc_novo = validar_orcamento_centavos(
                orcamento_centavos if orcamento_centavos is not None else int(rev["orcamento_centavos"])
            )
            inicio_iso = (
                parse_iso_com_timezone(inicio, fuso_padrao=fuso_marca, campo="data de início")
                if inicio is not None and str(inicio).strip()
                else str(rev["inicio_iso"])
            )
            fim_iso = (
                parse_iso_com_timezone(fim, fuso_padrao=fuso_marca, campo="data de término")
                if fim is not None and str(fim).strip()
                else str(rev["fim_iso"])
            )
            validar_periodo_campanha(inicio_iso, fim_iso, exigir_futuro_clock=clock)
            paises_norm = validar_paises(
                paises if paises is not None else json.loads(rev["paises_json"] or '["BR"]')
            )
            imin, imax = validar_faixa_etaria(
                idade_min if idade_min is not None else int(rev["idade_min"]),
                idade_max if idade_max is not None else int(rev["idade_max"]),
            )
            conta_id = str(rev["conta_id"])
            marca_dona_id = camp["marca_dona_id"]
            pv_id = rev["pagina_vinculo_id"]
            pagina_id = str(rev["pagina_id"])
            instagram_id = str(rev["instagram_id"] or "")
            vars_norm = [
                {
                    "ordem": int(v["ordem"]),
                    "chave_variante": str(v["chave_variante"]),
                    "nome": str(v["nome"]),
                    "mensagem": str(v["mensagem"]),
                    "titulo": str(v["titulo"]),
                    "cta": str(v["cta"]),
                    "tipo": str(v["tipo"]),
                    "midia_id": int(v["midia_id"]),
                    "midia_sha256": str(v["midia_sha256"]),
                    "capa_midia_id": int(v["capa_midia_id"]) if v["capa_midia_id"] else None,
                    "capa_sha256": str(v["capa_sha256"] or ""),
                    "meta_midia_id": v["meta_midia_id"],
                    "meta_capa_hash": v["meta_capa_hash"],
                    "meta_creative_id": v["meta_creative_id"],
                    "meta_ad_id": v["meta_ad_id"],
                    "meta_creative_externo_id": v["meta_creative_externo_id"],
                    "cta_externo": v["cta_externo"],
                }
                for v in vars_atuais
            ]
        else:
            # Em rascunho: edição completa
            nome_novo = (nome if nome is not None else str(rev["nome"])).strip()[:160]
            if not nome_novo:
                raise AnuncioMetaErro("Informe um nome válido para a campanha.")
            obj_info = validar_combinacao_objetivo(
                objetivo=objetivo if objetivo is not None else str(rev["objetivo"]),
                url_destino=url_destino if url_destino is not None else str(rev["url_destino"]),
                pixel_id=pixel_id if pixel_id is not None else str(rev["pixel_id"] or ""),
                evento=evento if evento is not None else str(rev["evento"] or ""),
                app_id=app_id if app_id is not None else str(rev["app_id"] or ""),
                loja_url=loja_url if loja_url is not None else str(rev["loja_url"] or ""),
                categoria_especial=(
                    categoria_especial
                    if categoria_especial is not None
                    else str(rev["categoria_especial"] or CATEGORIA_ESPECIAL_PERMITIDA)
                ),
            )
            orc_novo = validar_orcamento_centavos(
                orcamento_centavos if orcamento_centavos is not None else int(rev["orcamento_centavos"])
            )
            inicio_iso = (
                parse_iso_com_timezone(inicio, fuso_padrao=fuso_marca, campo="data de início")
                if inicio is not None and str(inicio).strip()
                else str(rev["inicio_iso"])
            )
            fim_iso = (
                parse_iso_com_timezone(fim, fuso_padrao=fuso_marca, campo="data de término")
                if fim is not None and str(fim).strip()
                else str(rev["fim_iso"])
            )
            validar_periodo_campanha(inicio_iso, fim_iso)
            paises_norm = validar_paises(
                paises if paises is not None else json.loads(rev["paises_json"] or '["BR"]')
            )
            imin, imax = validar_faixa_etaria(
                idade_min if idade_min is not None else int(rev["idade_min"]),
                idade_max if idade_max is not None else int(rev["idade_max"]),
            )
            pv_target = pagina_vinculo_id if pagina_vinculo_id is not None else rev["pagina_vinculo_id"]
            pag_vinc = _resolver_pagina_vinculo_produto(
                conn, marca_id=int(marca["id"]), pagina_vinculo_id=pv_target, obrigatoria=False
            )
            conta_id = str(pag_vinc["conta_id"]) if pag_vinc else ""
            marca_dona_id = int(pag_vinc["marca_dona_id"]) if pag_vinc else None
            pv_id = int(pag_vinc["id"]) if pag_vinc else None
            pagina_id = str(pag_vinc["pagina_id"]) if pag_vinc else ""
            instagram_id = str(pag_vinc["instagram_id"] or "") if pag_vinc else ""

            if variantes is not None:
                vars_norm = _validar_e_montar_variantes_payload(
                    conn, marca_id=int(marca["id"]), variantes_in=variantes, objetivo=obj_info["objetivo"]
                )
            else:
                vars_norm = [
                    {
                        "ordem": int(v["ordem"]),
                        "chave_variante": str(v["chave_variante"]),
                        "nome": str(v["nome"]),
                        "mensagem": str(v["mensagem"]),
                        "titulo": str(v["titulo"]),
                        "cta": str(v["cta"]),
                        "tipo": str(v["tipo"]),
                        "midia_id": int(v["midia_id"]),
                        "midia_sha256": str(v["midia_sha256"]),
                        "capa_midia_id": int(v["capa_midia_id"]) if v["capa_midia_id"] else None,
                        "capa_sha256": str(v["capa_sha256"] or ""),
                    }
                    for v in vars_atuais
                ]

        publico_norm = (
            _publico_da_revisao(rev)
            if publico is None
            else _resolver_publico(
                publico, objetivo=obj_info["objetivo"], config_dir=cfg.config_dir, marca_slug=str(marca["slug"])
            )
        )
        if publico_norm and obj_info["objetivo"] != "trafego":
            raise AnuncioMetaErro("Público específico está disponível só para campanhas de tráfego.")
        spec_dict, fingerprint = _montar_spec_canonico_e_fingerprint(
            marca_slug=str(marca["slug"]),
            conta_id=conta_id,
            pagina_id=pagina_id,
            instagram_id=instagram_id,
            nome=nome_novo,
            objetivo_info=obj_info,
            orcamento_centavos=orc_novo,
            inicio_iso=inicio_iso,
            fim_iso=fim_iso,
            paises=paises_norm,
            idade_min=imin,
            idade_max=imax,
            variantes=vars_norm,
            publico=publico_norm,
        )
        if hmac.compare_digest(fingerprint, str(rev["fingerprint_sha256"])):
            return {
                "campanha_id": int(camp["id"]),
                "revisao_id": int(rev["id"]),
                "revisao_numero": int(rev["numero"]),
                "fingerprint_sha256": fingerprint,
                "idempotente": True,
                "status": st,
            }

        prox_num = int(rev["numero"]) + 1
        cur_r = conn.execute(
            """
            INSERT INTO anuncios_revisoes (
                campanha_id, numero, fingerprint_sha256, spec_canonico_json,
                nome, objetivo, conta_id, pagina_vinculo_id, pagina_id, instagram_id,
                url_destino, orcamento_centavos, inicio_iso, fim_iso,
                paises_json, idade_min, idade_max, pixel_id, evento, app_id, loja_url,
                categoria_especial, publico_detalhado_json, variantes_count,
                criado_por_usuario_id, criado_por_username, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(camp["id"]),
                prox_num,
                fingerprint,
                _canonical_json(spec_dict),
                nome_novo,
                obj_info["objetivo"],
                conta_id,
                pv_id,
                pagina_id,
                instagram_id,
                obj_info["url_destino"],
                orc_novo,
                inicio_iso,
                fim_iso,
                _canonical_json(paises_norm),
                imin,
                imax,
                obj_info["pixel_id"],
                obj_info["evento"],
                obj_info["app_id"],
                obj_info["loja_url"],
                CATEGORIA_ESPECIAL_PERMITIDA,
                _canonical_json(publico_norm) if publico_norm else "",
                len(vars_norm),
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        nova_rev_id = int(cur_r.lastrowid)

        for v in vars_norm:
            conn.execute(
                """
                INSERT INTO anuncios_revisao_variantes (
                    revisao_id, ordem, chave_variante, nome, mensagem, titulo, cta,
                    tipo, midia_id, capa_midia_id,
                    meta_midia_id, meta_capa_hash, meta_creative_id, meta_ad_id,
                    meta_creative_externo_id, cta_externo
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nova_rev_id,
                    v["ordem"],
                    v["chave_variante"],
                    v["nome"],
                    v["mensagem"],
                    v["titulo"],
                    v["cta"],
                    v["tipo"],
                    v["midia_id"],
                    v["capa_midia_id"],
                    v.get("meta_midia_id"),
                    v.get("meta_capa_hash"),
                    v.get("meta_creative_id"),
                    v.get("meta_ad_id"),
                    v.get("meta_creative_externo_id"),
                    v.get("cta_externo") or "",
                ),
            )

        conn.execute(
            """
            UPDATE anuncios_campanhas
               SET nome = ?, marca_dona_id = ?, conta_id = ?, pagina_vinculo_id = ?,
                   revisao_atual_id = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (nome_novo, marca_dona_id, conta_id, pv_id, nova_rev_id, agora, int(camp["id"])),
        )
        _invalidar_aprovacoes_campanha_conn(
            conn,
            campanha_id=int(camp["id"]),
            agora=agora,
            motivo="revisao_substituida",
            revisao_id_diferente=nova_rev_id,
        )
        _registrar_auditoria_anuncio(
            conn,
            evento="campanha_revisao_criada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca["id"]),
            campanha_id=int(camp["id"]),
            revisao_id=nova_rev_id,
            detalhe=f"r{prox_num} fp={fingerprint[:12]} teto_centavos={orc_novo} variantes={len(vars_norm)}",
            clock=clock,
        )

    return {
        "campanha_id": int(camp["id"]),
        "revisao_id": nova_rev_id,
        "revisao_numero": prox_num,
        "fingerprint_sha256": fingerprint,
        "idempotente": False,
        "status": st,
    }


def adicionar_variante_rascunho(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    nome: str,
    mensagem: str,
    titulo: str,
    cta: str,
    midia_id: int,
    capa_midia_id: int | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    with connect(cfg.db_path) as conn:
        camp, _, vars_atuais, _ = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        if camp["meta_campaign_id"]:
            raise AnuncioConflitoErro("Não é possível adicionar variantes a uma campanha já publicada na Meta.")
        lista = [
            {
                "nome": v["nome"],
                "mensagem": v["mensagem"],
                "titulo": v["titulo"],
                "cta": v["cta"],
                "midia_id": v["midia_id"],
                "capa_midia_id": v["capa_midia_id"],
            }
            for v in vars_atuais
        ]
        lista.append(
            {
                "nome": nome,
                "mensagem": mensagem,
                "titulo": titulo,
                "cta": cta,
                "midia_id": midia_id,
                "capa_midia_id": capa_midia_id,
            }
        )
    return editar_campanha_criar_revisao(
        cfg, sessao, campanha_id=campanha_id, variantes=lista, clock=clock
    )


def remover_variante_rascunho(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    variante_id: int,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    with connect(cfg.db_path) as conn:
        camp, _, vars_atuais, _ = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        if camp["meta_campaign_id"]:
            raise AnuncioConflitoErro("Não é possível remover variantes de uma campanha já publicada na Meta.")
        restantes = [v for v in vars_atuais if int(v["id"]) != int(variante_id)]
        if len(restantes) == len(vars_atuais):
            raise AnuncioNaoEncontradoErro("Variante não encontrada na revisão atual.")
        if not restantes:
            raise AnuncioMetaErro("A campanha precisa manter ao menos uma variante de criativo.")
        lista = [
            {
                "nome": v["nome"],
                "mensagem": v["mensagem"],
                "titulo": v["titulo"],
                "cta": v["cta"],
                "midia_id": v["midia_id"],
                "capa_midia_id": v["capa_midia_id"],
            }
            for v in restantes
        ]
    return editar_campanha_criar_revisao(
        cfg, sessao, campanha_id=campanha_id, variantes=lista, clock=clock
    )


# --- Aprovação explícita vinculada à ação/revisão/conta/produto/teto/período/peças ---


def _conta_ref_hash(conta_id: str, marca_id: int) -> str:
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    return hashlib.sha256(f"social-arcadya:conta-ref:{conta_norm}:{int(marca_id)}".encode("utf-8")).hexdigest()[:16]


def _mascarar_conta_em_texto(texto: str, conta_id: str) -> str:
    if not texto or not conta_id:
        return texto
    limpo = texto.replace(conta_id, "conta-central")
    digitos = conta_id.removeprefix("act_")
    if digitos and len(digitos) >= 5:
        limpo = limpo.replace(digitos, "conta-central")
    return limpo


def _projetar_para_produto(valor: Any, conta: str) -> Any:
    """Snapshot/API do produto não publica os envelopes de armazenamento da conta central."""
    if isinstance(valor, list):
        return [_projetar_para_produto(x, conta) for x in valor]
    if isinstance(valor, dict):
        privados = {"spec_canonico_json", "ultimo_estado_remoto_json", "checkpoints_json",
                    "payload_json", "token_cifrado", "marca_dona_id"}
        return {k: ("" if k in {"conta_id", "account_id"} else _projetar_para_produto(v, conta))
                for k, v in valor.items() if k not in privados}
    if isinstance(valor, str):
        return _mascarar_conta_em_texto(valor, conta)
    return valor


def _ultimo_publico_complementar(camp: Mapping[str, Any]) -> bool:
    """Uma pausa lê só o pai. Conserve o aviso do conjunto até a próxima inspeção completa."""
    try:
        estado = json.loads(camp["ultimo_estado_remoto_json"] or "{}")
    except (ValueError, TypeError):
        return False
    return isinstance(estado, dict) and estado.get("publico_complementar_meta") is True


def _aceite_publico_meta(conn: sqlite3.Connection, aprovacao: Mapping[str, Any] | sqlite3.Row) -> bool:
    """O aceite é um evento do servidor, nunca texto livre do formulário."""
    return conn.execute(
        """SELECT 1 FROM anuncios_auditoria
           WHERE campanha_id = ? AND revisao_id = ? AND usuario_id = ?
             AND evento = 'aceite_publico_meta_v1' AND detalhe = ?""",
        (aprovacao["campanha_id"], aprovacao["revisao_id"], aprovacao["aprovado_por_usuario_id"],
         f"aprov_id={aprovacao['id']} frequently_in user_age_unknown"),
    ).fetchone() is not None


def aprovar_operacao_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    acao: str,
    marca_slug: str,
    orcamento_centavos: int,
    inicio_iso: str,
    fim_iso: str,
    variantes_count: int,
    conta_id: str = "",
    conta_ref_hash: str = "",
    confirmar_explicitamente: bool = False,
    confirmacao_texto: str = "",
    confirmar_publico_meta: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra aprovação explícita imutável vinculada a todos os parâmetros críticos da revisão."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem autorizar ações externas na Meta Ads.")
    if not confirmar_explicitamente:
        raise AnuncioMetaErro(
            "Marque a confirmação explícita da revisão, teto total vitalício e período antes de aprovar."
        )
    acao_norm = (acao or "").strip().lower()
    if acao_norm in ("ativar", "retomar", "aplicar_ajuste") and not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
        raise AnuncioAcessoNegadoErro("Seu perfil editorial não tem alçada para autorizar verba de mídia.")
    if acao_norm not in ACOES_APROVACAO_ROTULOS:
        raise AnuncioMetaErro(f"Ação de aprovação inválida: '{acao}'.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        _exigir_lista_liberada(cfg, marca, rev)
        if sem_direito := imagem_sem_direito(conn, rev["id"]):
            raise AnuncioMetaErro(sem_direito)
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro(
                "Existe uma operação em andamento para esta campanha. Aguarde a conclusão antes de aprovar."
            )

        if int(rev["id"]) != int(revisao_id) or not hmac.compare_digest(
            str(rev["fingerprint_sha256"]), (fingerprint_sha256 or "").strip().lower()
        ):
            raise AnuncioConflitoErro(
                "A revisão exibida está desatualizada (fingerprint divergente). Recarregue e revise a versão atual."
            )
        if str(marca["slug"]) != (marca_slug or "").strip().lower():
            raise AnuncioConflitoErro("Produto informado na aprovação diverge da campanha.")
        if not rev["pagina_id"] or not rev["conta_id"]:
            raise AnuncioMetaErro(
                "Vincule uma Página Meta autorizada a este produto antes de aprovar operações remotas."
            )
        # Revalida que a página continua ativamente vinculada a esta marca
        _resolver_pagina_vinculo_produto(
            conn, marca_id=int(marca["id"]), pagina_vinculo_id=rev["pagina_vinculo_id"], obrigatoria=True
        )
        conta_esperada = str(rev["conta_id"])
        if conta_id and str(conta_id).strip():
            conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
            if conta_norm != conta_esperada:
                raise AnuncioConflitoErro("A conta informada na aprovação diverge da conta vinculada à revisão.")
        elif conta_ref_hash and str(conta_ref_hash).strip():
            esperado_hash = _conta_ref_hash(conta_esperada, int(marca["id"]))
            if not hmac.compare_digest(str(conta_ref_hash).strip().lower(), esperado_hash):
                raise AnuncioConflitoErro("A referência da conta informada na aprovação diverge da revisão.")
            conta_norm = conta_esperada
        else:
            raise AnuncioConflitoErro("Referência de conta obrigatória na aprovação explícita.")
        if int(orcamento_centavos) != int(rev["orcamento_centavos"]):
            raise AnuncioConflitoErro(
                "O teto total vitalício confirmado diverge do orçamento registrado na revisão atual."
            )
        if _parse_iso_utc_epoch(inicio_iso) != _parse_iso_utc_epoch(str(rev["inicio_iso"])) or _parse_iso_utc_epoch(
            fim_iso
        ) != _parse_iso_utc_epoch(str(rev["fim_iso"])):
            raise AnuncioConflitoErro("O período confirmado diverge das datas da revisão atual.")
        if int(variantes_count) != len(vars_atuais):
            raise AnuncioConflitoErro("A quantidade de peças confirmada diverge da revisão atual.")

        # Valida datas não vencidas para publicar/ativar/retomar/ajustar
        validar_periodo_campanha(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

        # Valida coerência do estado para a ação solicitada
        st = str(camp["status"])
        if acao_norm == "publicar_pausada" and (st != "rascunho" or camp["meta_campaign_id"]):
            raise AnuncioConflitoErro("Somente campanhas em rascunho local podem ser aprovadas para publicação pausada.")
        if acao_norm in ("ativar", "retomar"):
            if st != "pausada" or not camp["meta_campaign_id"]:
                raise AnuncioConflitoErro("A campanha precisa estar publicada e pausada na Meta para aprovar ativação.")
            if int(camp["revisao_publicada_id"] or 0) != int(rev["id"]):
                raise AnuncioConflitoErro(
                    "Existe uma nova revisão não aplicada na Meta. Aprove e aplique o ajuste no conjunto pausado antes de ativar."
                )
        if acao_norm == "aplicar_ajuste":
            if st != "pausada" or not camp["meta_campaign_id"]:
                raise AnuncioConflitoErro("Ajuste remoto exige campanha pausada na Meta.")
            if int(camp["revisao_publicada_id"] or 0) == int(rev["id"]):
                raise AnuncioConflitoErro("A revisão atual já está aplicada na Meta; não há ajuste pendente.")

        # Um ok vencido, ou de quem perdeu o acesso, não é reaproveitado: sai do caminho e este vale por si.
        for aberta in conn.execute(
            """SELECT * FROM anuncios_aprovacoes
                WHERE campanha_id = ? AND consumida_em IS NULL AND invalidada_em IS NULL""",
            (int(camp["id"]),),
        ).fetchall():
            motivo_queda = ok_de_anuncio_caiu(cfg, conn, aberta, clock())
            if motivo_queda:
                derrubar_ok_de_anuncio(conn, aberta, motivo_queda, clock)

        pausa_epoch_atual = int(camp["pausa_epoch"])
        if acao_norm in ("ativar", "retomar"):
            complementar = _ultimo_publico_complementar(camp)
            if confirmar_publico_meta is not complementar:
                raise AnuncioConflitoErro(
                    "Confira os critérios de localização e idade devolvidos pela Meta e confirme o público no painel."
                )
            aberta_veic = conn.execute(
                """
                SELECT * FROM anuncios_aprovacoes
                 WHERE campanha_id = ? AND acao IN ('ativar', 'retomar')
                   AND consumida_em IS NULL AND invalidada_em IS NULL
                 ORDER BY id DESC LIMIT 1
                """,
                (int(camp["id"]),),
            ).fetchone()
            if aberta_veic:
                if (
                    int(aberta_veic["revisao_id"]) == int(rev["id"])
                    and hmac.compare_digest(str(aberta_veic["fingerprint_sha256"]), str(rev["fingerprint_sha256"]))
                    and str(aberta_veic["acao"]) == acao_norm
                    and int(aberta_veic["pausa_epoch"]) == pausa_epoch_atual
                    and _aceite_publico_meta(conn, aberta_veic) == complementar
                ):
                    return {
                        "aprovacao_id": int(aberta_veic["id"]),
                        "idempotente": True,
                        "acao": acao_norm,
                        "revisao_id": int(rev["id"]),
                        "fingerprint_sha256": str(rev["fingerprint_sha256"]),
                        "aprovado_em": str(aberta_veic["aprovado_em"]),
                    }
                raise AnuncioConflitoErro(
                    "Já existe uma aprovação vigente de ativação/retomada para esta campanha; "
                    "não é permitido pré-aprovar ou acumular retomada futura."
                )

        # Idempotência: se já existe aprovação não consumida e não invalidada idêntica na mesma época, reutiliza
        existente = conn.execute(
            """
            SELECT * FROM anuncios_aprovacoes
             WHERE campanha_id = ? AND revisao_id = ? AND fingerprint_sha256 = ?
               AND acao = ? AND pausa_epoch = ?
               AND consumida_em IS NULL AND invalidada_em IS NULL
             ORDER BY id DESC LIMIT 1
            """,
            (int(camp["id"]), int(rev["id"]), str(rev["fingerprint_sha256"]), acao_norm, pausa_epoch_atual),
        ).fetchone()
        if existente:
            return {
                "aprovacao_id": int(existente["id"]),
                "idempotente": True,
                "acao": acao_norm,
                "revisao_id": int(rev["id"]),
                "fingerprint_sha256": str(rev["fingerprint_sha256"]),
                "aprovado_em": str(existente["aprovado_em"]),
            }

        cur = conn.execute(
            """
            INSERT INTO anuncios_aprovacoes (
                campanha_id, revisao_id, fingerprint_sha256, acao,
                conta_id, marca_id, pagina_id, orcamento_centavos,
                inicio_iso, fim_iso, variantes_count,
                aprovado_por_usuario_id, aprovado_por_username, confirmacao_texto,
                aprovado_em, pausa_epoch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(camp["id"]),
                int(rev["id"]),
                str(rev["fingerprint_sha256"]),
                acao_norm,
                conta_norm,
                int(marca["id"]),
                str(rev["pagina_id"]),
                int(rev["orcamento_centavos"]),
                str(rev["inicio_iso"]),
                str(rev["fim_iso"]),
                len(vars_atuais),
                sessao.usuario_id,
                sessao.username,
                (confirmacao_texto or "").strip()[:240],
                agora,
                pausa_epoch_atual,
            ),
        )
        aprov_id = int(cur.lastrowid)
        if acao_norm in ("ativar", "retomar") and confirmar_publico_meta is True:
            _registrar_auditoria_anuncio(
                conn, evento="aceite_publico_meta_v1", usuario_id=sessao.usuario_id,
                username=sessao.username, marca_id=int(marca["id"]), campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]), detalhe=f"aprov_id={aprov_id} frequently_in user_age_unknown",
                clock=clock,
            )
        _registrar_auditoria_anuncio(
            conn,
            evento=f"aprovacao_{acao_norm}",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca["id"]),
            campanha_id=int(camp["id"]),
            revisao_id=int(rev["id"]),
            detalhe=(
                f"aprov_id={aprov_id} fp={str(rev['fingerprint_sha256'])[:12]} "
                f"conta={conta_norm} teto_centavos={rev['orcamento_centavos']} pecas={len(vars_atuais)}"
            ),
            clock=clock,
        )

    return {
        "aprovacao_id": aprov_id,
        "idempotente": False,
        "acao": acao_norm,
        "revisao_id": int(rev["id"]),
        "fingerprint_sha256": str(rev["fingerprint_sha256"]),
        "aprovado_em": agora,
    }


def _validar_aprovacao_vigente_conn(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    agora_ts: float | None,
    camp: dict[str, Any],
    rev: dict[str, Any],
    vars_atuais: list[dict[str, Any]],
    acoes_aceitas: tuple[str, ...],
    aprovacao_id: int | None = None,
) -> dict[str, Any]:
    """Exige aprovação explícita não consumida e não invalidada na época atual batendo 100% com a revisão."""
    pausa_epoch_atual = int(camp.get("pausa_epoch") or 0)
    if aprovacao_id is not None:
        row = conn.execute(
            "SELECT * FROM anuncios_aprovacoes WHERE id = ? AND campanha_id = ?",
            (int(aprovacao_id), int(camp["id"])),
        ).fetchone()
    else:
        ph = ",".join("?" for _ in acoes_aceitas)
        row = conn.execute(
            f"""
            SELECT * FROM anuncios_aprovacoes
             WHERE campanha_id = ? AND revisao_id = ? AND acao IN ({ph})
               AND consumida_em IS NULL AND invalidada_em IS NULL AND pausa_epoch = ?
             ORDER BY id DESC LIMIT 1
            """,
            [int(camp["id"]), int(rev["id"]), *acoes_aceitas, pausa_epoch_atual],
        ).fetchone()

    if not row:
        raise AnuncioConflitoErro(
            "Aprovação explícita vigente ausente para esta revisão e ação (registre nova aprovação após a última pausa)."
        )
    if row["consumida_em"] is not None:
        raise AnuncioConflitoErro("Esta aprovação já foi consumida em outra execução.")
    if row["invalidada_em"] is not None:
        motivo_inv = str(row["invalidada_motivo"] or "invalidação anterior")
        raise AnuncioConflitoErro(
            f"Esta aprovação foi invalidada ({motivo_inv}) e não pode ser reutilizada. Registre nova aprovação."
        )
    if int(row["pausa_epoch"]) != pausa_epoch_atual:
        raise AnuncioConflitoErro(
            "Aprovação emitida antes da última pausa não autoriza nova execução. Registre aprovação específica após a pausa."
        )
    if str(row["acao"]) not in acoes_aceitas:
        raise AnuncioConflitoErro("A aprovação informada foi emitida para outra ação.")
    if (
        int(row["revisao_id"]) != int(rev["id"])
        or not hmac.compare_digest(str(row["fingerprint_sha256"]), str(rev["fingerprint_sha256"]))
        or str(row["conta_id"]) != str(rev["conta_id"])
        or int(row["marca_id"]) != int(camp["marca_id"])
        or str(row["pagina_id"]) != str(rev["pagina_id"])
        or int(row["orcamento_centavos"]) != int(rev["orcamento_centavos"])
        or str(row["inicio_iso"]) != str(rev["inicio_iso"])
        or str(row["fim_iso"]) != str(rev["fim_iso"])
        or int(row["variantes_count"]) != len(vars_atuais)
    ):
        raise AnuncioConflitoErro(
            "A aprovação não corresponde integralmente à revisão atual (fingerprint, conta, teto, período ou peças)."
        )
    motivo = ok_de_anuncio_caiu(cfg, conn, row, agora_ts)
    if motivo:
        raise AnuncioConflitoErro(motivo)
    return dict(row)


# --- Helpers internos de atribuição automática, trava, checkpoint e verificação remota ---


def _registrar_atribuicao_automatica_conn(
    conn: sqlite3.Connection,
    *,
    marca_dona_id: int,
    conta_id: str,
    meta_campaign_id: str,
    marca_destino_id: int,
    sessao: SessaoAtiva,
    agora: str,
) -> None:
    """Associa automaticamente a campanha criada ao produto em `trafego_campanha_atribuicoes` (por ID)."""
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    camp_norm = normalizar_campanha_id_midia(meta_campaign_id)
    if not conta_norm or not camp_norm:
        return
    conn.execute(
        """
        INSERT INTO trafego_campanha_atribuicoes (
            marca_origem_id, plataforma, conta_id, campanha_id,
            marca_destino_id, atualizado_por_usuario_id, atualizado_por_username,
            criado_em, atualizado_em
        ) VALUES (?, 'meta_ads', ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(marca_origem_id, plataforma, conta_id, campanha_id) DO UPDATE SET
            marca_destino_id = excluded.marca_destino_id,
            atualizado_por_usuario_id = excluded.atualizado_por_usuario_id,
            atualizado_por_username = excluded.atualizado_por_username,
            atualizado_em = excluded.atualizado_em
        """,
        (
            int(marca_dona_id),
            conta_norm,
            camp_norm,
            int(marca_destino_id),
            sessao.usuario_id,
            sessao.username,
            agora,
            agora,
        ),
    )


def _atualizar_checkpoint_op(
    db_path: Path,
    *,
    op_id: int,
    etapa: str,
    checkpoints: dict[str, Any],
) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE anuncios_operacoes SET etapa_atual = ?, checkpoints_json = ? WHERE id = ?",
            (etapa, _canonical_json(checkpoints), int(op_id)),
        )


def _parse_int_budget(val: Any) -> int | None:
    """Interpreta orçamento inteiro exato em centavos sem coerção de bool/float/truncamento."""
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 0 else None
    if isinstance(val, str):
        if val == "":
            return None
        if val.isascii() and val.isdigit():
            return int(val)
        return None
    return None


def _checar_orcamento_ausente_ou_zero_remoto(val: Any, rotulo: str) -> str | None:
    if val is None or val == "":
        return None
    parsed = _parse_int_budget(val)
    if parsed is None:
        return f"{rotulo} ilegível ou inválido ({val!r}); esperado inteiro exato em centavos."
    if parsed != 0:
        return f"{rotulo} ({parsed}) não permitido; utilize apenas um único lifetime_budget no conjunto."
    return None


def _normalizar_conta_remota_segura(raw_account_id: Any) -> str | None:
    if not isinstance(raw_account_id, str) or not raw_account_id.strip():
        return None
    try:
        return normalizar_conta_id_midia("meta_ads", raw_account_id)
    except Exception:
        return None


def _extrair_creative_id_remoto(val: Any) -> str:
    if isinstance(val, dict):
        raw_id = val.get("id")
        raw_cid = val.get("creative_id")
        if raw_id is not None and not isinstance(raw_id, str):
            return ""
        if raw_cid is not None and not isinstance(raw_cid, str):
            return ""
        cand_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else ""
        cand_cid = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else ""
        if cand_id and cand_cid and cand_id != cand_cid:
            return ""
        cand = cand_id or cand_cid
    elif isinstance(val, str):
        cand = val.strip()
    else:
        return ""
    if not cand or not cand.isascii() or not cand.isdigit():
        return ""
    return cand


def _extrair_link_destino_creative_remoto(val: Any) -> str | None:
    if not isinstance(val, dict):
        return None
    oss = val.get("object_story_spec")
    if isinstance(oss, dict):
        ld = oss.get("link_data")
        if isinstance(ld, dict):
            if isinstance(ld.get("link"), str) and ld["link"].strip():
                return ld["link"].strip()
            cta = ld.get("call_to_action")
            if isinstance(cta, dict) and isinstance(cta.get("value"), dict):
                lk = cta["value"].get("link")
                if isinstance(lk, str) and lk.strip():
                    return lk.strip()
        vd = oss.get("video_data")
        if isinstance(vd, dict):
            cta = vd.get("call_to_action")
            if isinstance(cta, dict) and isinstance(cta.get("value"), dict):
                lk = cta["value"].get("link")
                if isinstance(lk, str) and lk.strip():
                    return lk.strip()
    if isinstance(val.get("link_url"), str) and val["link_url"].strip():
        return val["link_url"].strip()
    return None


def _extrair_lista_ids_membros(bruto: Any, rotulo: str, divergencias: list[str]) -> list[str]:
    if not isinstance(bruto, list):
        divergencias.append(f"Lista remota '{rotulo}' ausente ou inválida na resposta de membros.")
        return []
    ids: list[str] = []
    vistos: set[str] = set()
    for item in bruto:
        if not isinstance(item, str) or not item.strip() or not item.strip().isascii() or not item.strip().isdigit():
            divergencias.append(f"Entrada inválida na lista remota '{rotulo}' de membros.")
            continue
        limpo = item.strip()
        if limpo in vistos:
            divergencias.append(f"ID duplicado ({limpo}) na lista remota '{rotulo}' de membros.")
            continue
        vistos.add(limpo)
        ids.append(limpo)
    return ids


def _verificar_apos_escrita(api: Any, **kwargs: Any) -> dict[str, Any]:
    """Conferência depois de uma escrita nossa: relê se a Meta ainda devolver o estado antigo. Se seguir divergente, vale a divergência."""
    from app.meta_ads_api import reler_ate

    return reler_ate(lambda: _verificar_integridade_remota(api, **kwargs), lambda verif: bool(verif["ok"]))


def _verificar_integridade_remota(
    api: Any,
    *,
    conta_id: str,
    meta_campaign_id: str,
    meta_adset_id: str,
    revisao: dict[str, Any],
    variantes: list[dict[str, Any]],
    exigir_pai_pausado: bool = True,
    exigir_datas_vigentes_clock: Callable[[], float] | None = None,
    publico_confirmado: bool | None = None,
) -> dict[str, Any]:
    """Confere estado remoto de campanha, membros, conjunto (orçamento LIFETIME, targeting, destino, datas) e todos os anúncios."""
    from app.meta_ads_api import (
        OBJETIVOS_SUPORTADOS,
        _lista_ampliada_pela_meta,
        _publico_complementar_meta,
        _validar_loja_url,
        _validar_targeting_readback,
    )

    divergencias: list[str] = []
    conta_norm = normalizar_conta_id_midia("meta_ads", conta_id)
    publico = _publico_da_revisao(revisao)

    objetivo_rev = str(revisao.get("objetivo") or "").strip().lower()
    cfg_obj = OBJETIVOS_SUPORTADOS.get(objetivo_rev)
    if cfg_obj is None:
        divergencias.append(f"Objetivo da revisão ({objetivo_rev!r}) não pertence ao catálogo suportado.")

    est_camp = api.estado("campanha", meta_campaign_id)
    if not isinstance(est_camp, dict):
        raise AnuncioMetaErro("Resposta inválida ao consultar estado remoto da campanha.")
    if str(est_camp.get("id") or "").strip() != str(meta_campaign_id):
        divergencias.append("ID remoto da campanha diverge do registro local.")
    camp_conta = _normalizar_conta_remota_segura(est_camp.get("account_id"))
    if camp_conta != conta_norm:
        divergencias.append(f"Conta remota da campanha ({camp_conta}) diverge da conta autorizada ({conta_norm}).")
    camp_status = str(est_camp.get("status") or "").strip().upper()
    if exigir_pai_pausado:
        if camp_status != "PAUSED":
            divergencias.append(f"A campanha pai precisa estar PAUSED na Meta (estado atual: {camp_status}).")
        camp_eff = str(est_camp.get("effective_status") or "").strip().upper()
        if camp_eff and camp_eff != "PAUSED":
            divergencias.append(f"Status efetivo remoto da campanha pai ({camp_eff}) não está PAUSED.")
        camp_cfg = str(est_camp.get("configured_status") or "").strip().upper()
        if camp_cfg and camp_cfg != "PAUSED":
            divergencias.append(f"Status configurado remoto da campanha pai ({camp_cfg}) não está PAUSED.")

    # Objetivo e ausência de orçamento próprio na campanha (sem CBO / budget sharing)
    if cfg_obj is not None:
        obj_remoto = str(est_camp.get("objective") or "").strip().upper()
        if obj_remoto != cfg_obj["objective"]:
            divergencias.append(
                f"Objetivo remoto da campanha ({obj_remoto or 'ausente'}) diverge do aprovado ({cfg_obj['objective']})."
            )
    err_camp_daily = _checar_orcamento_ausente_ou_zero_remoto(est_camp.get("daily_budget"), "Campanha daily_budget")
    if err_camp_daily:
        divergencias.append(err_camp_daily)
    err_camp_life = _checar_orcamento_ausente_ou_zero_remoto(est_camp.get("lifetime_budget"), "Campanha lifetime_budget")
    if err_camp_life:
        divergencias.append(err_camp_life)
    sharing_rem = est_camp.get("is_adset_budget_sharing_enabled")
    if sharing_rem is not None and sharing_rem is not False:
        divergencias.append(
            f"Campanha remota possui is_adset_budget_sharing_enabled={sharing_rem!r} não permitido."
        )
    spec_cats = est_camp.get("special_ad_categories")
    if spec_cats is not None:
        if not isinstance(spec_cats, list):
            divergencias.append("Campo special_ad_categories remoto da campanha é inválido.")
        else:
            cats_nao_vazias = [
                str(c).strip().upper()
                for c in spec_cats
                if str(c or "").strip().upper() not in ("", "NONE")
            ]
            if cats_nao_vazias:
                divergencias.append(
                    f"Campanha remota possui categorias especiais não aprovadas ({cats_nao_vazias})."
                )

    membros = api.membros(meta_campaign_id)
    if not isinstance(membros, dict):
        raise AnuncioMetaErro("Resposta inválida ao consultar membros remotos da campanha.")
    conjuntos_remotos = _extrair_lista_ids_membros(membros.get("conjuntos"), "conjuntos", divergencias)
    anuncios_remotos = _extrair_lista_ids_membros(membros.get("anuncios"), "anuncios", divergencias)

    if not variantes:
        divergencias.append("Revisão sem variantes aprovadas para conferência remota.")
    expected_ad_ids = [str(v["meta_ad_id"]).strip() for v in variantes if str(v.get("meta_ad_id") or "").strip()]
    if len(expected_ad_ids) != len(variantes) or len(set(expected_ad_ids)) != len(variantes):
        divergencias.append("Nem todas as variantes possuem anúncio remoto único checkpointado.")

    if conjuntos_remotos != [str(meta_adset_id)]:
        divergencias.append(
            f"Lista de conjuntos na Meta ({conjuntos_remotos}) diverge do único conjunto esperado ({meta_adset_id})."
        )
    if set(anuncios_remotos) != set(expected_ad_ids) or len(anuncios_remotos) != len(expected_ad_ids):
        divergencias.append(
            f"Lista de anúncios na Meta ({sorted(anuncios_remotos)}) diverge das peças aprovadas ({sorted(expected_ad_ids)})."
        )

    # Congelar antes das leituras de anúncios, inclusive se o transporte reutilizar objetos.
    est_conj = deepcopy(api.estado("conjunto", meta_adset_id))
    if not isinstance(est_conj, dict):
        raise AnuncioMetaErro("Resposta inválida ao consultar estado remoto do conjunto.")
    if str(est_conj.get("id") or "").strip() != str(meta_adset_id):
        divergencias.append("ID remoto do conjunto diverge do registro local.")
    conj_conta = _normalizar_conta_remota_segura(est_conj.get("account_id"))
    if conj_conta != conta_norm:
        divergencias.append(f"Conta remota do conjunto ({conj_conta}) diverge da conta autorizada ({conta_norm}).")
    if str(est_conj.get("campaign_id") or "").strip() != str(meta_campaign_id):
        divergencias.append("O conjunto remoto não pertence à campanha registrada (troca de pai detectada).")

    lb = _parse_int_budget(est_conj.get("lifetime_budget"))
    orc_esperado = _parse_int_budget(revisao.get("orcamento_centavos"))
    if lb is None or orc_esperado is None or lb != orc_esperado:
        divergencias.append(
            f"Orçamento LIFETIME remoto ({est_conj.get('lifetime_budget')!r}) diverge do teto aprovado ({revisao.get('orcamento_centavos')} centavos exatos)."
        )
    err_conj_daily = _checar_orcamento_ausente_ou_zero_remoto(est_conj.get("daily_budget"), "Conjunto daily_budget")
    if err_conj_daily:
        divergencias.append(err_conj_daily)

    raw_st = est_conj.get("start_time")
    raw_et = est_conj.get("end_time")
    st_rem = _parse_iso_utc_epoch(raw_st) if isinstance(raw_st, str) else None
    et_rem = _parse_iso_utc_epoch(raw_et) if isinstance(raw_et, str) else None
    st_esp = _parse_iso_utc_epoch(str(revisao["inicio_iso"]))
    et_esp = _parse_iso_utc_epoch(str(revisao["fim_iso"]))
    if st_rem is None or et_rem is None or st_rem != st_esp or et_rem != et_esp:
        divergencias.append("Datas de início/término remotas do conjunto divergem da revisão aprovada.")
    if exigir_datas_vigentes_clock is not None and (et_rem is None or et_rem <= int(exigir_datas_vigentes_clock())):
        divergencias.append("A data de término remota do conjunto já está vencida.")

    # Destino, otimização, cobrança e promoted_object do conjunto
    user_os_esperado: str | None = None
    if cfg_obj is not None:
        dest_rem = str(est_conj.get("destination_type") or "").strip().upper()
        if dest_rem != cfg_obj["destination_type"]:
            divergencias.append(
                f"Destino remoto do conjunto ({dest_rem or 'ausente'}) diverge do aprovado ({cfg_obj['destination_type']})."
            )
        opt_rem = str(est_conj.get("optimization_goal") or "").strip().upper()
        if opt_rem != cfg_obj["optimization_goal"]:
            divergencias.append(
                f"Meta de otimização remota do conjunto ({opt_rem or 'ausente'}) diverge da aprovada ({cfg_obj['optimization_goal']})."
            )
        bill_rem = str(est_conj.get("billing_event") or "").strip().upper()
        if bill_rem != cfg_obj["billing_event"]:
            divergencias.append(
                f"Evento de cobrança remoto do conjunto ({bill_rem or 'ausente'}) diverge do aprovado ({cfg_obj['billing_event']})."
            )
        po = est_conj.get("promoted_object")
        if cfg_obj["exige_pixel"]:
            if not isinstance(po, dict):
                divergencias.append("Conjunto remoto sem promoted_object de Pixel esperado.")
            else:
                if str(po.get("pixel_id") or "").strip() != str(revisao.get("pixel_id") or "").strip():
                    divergencias.append("Pixel remoto em promoted_object diverge do Pixel aprovado.")
                if str(po.get("custom_event_type") or "").strip().upper() != str(revisao.get("evento") or "").strip().upper():
                    divergencias.append("Evento de conversão remoto em promoted_object diverge do evento aprovado.")
        elif cfg_obj["exige_app"]:
            if not isinstance(po, dict):
                divergencias.append("Conjunto remoto sem promoted_object de aplicativo esperado.")
            else:
                if str(po.get("application_id") or "").strip() != str(revisao.get("app_id") or "").strip():
                    divergencias.append("App ID remoto em promoted_object diverge do App ID aprovado.")
                if str(po.get("object_store_url") or "").strip() != str(revisao.get("loja_url") or "").strip():
                    divergencias.append("URL de loja remota em promoted_object diverge da URL de loja aprovada.")
            if revisao.get("loja_url"):
                try:
                    _, user_os_esperado = _validar_loja_url(revisao["loja_url"])
                except Exception:
                    divergencias.append("URL de loja da revisão inválida para validação de user_os.")
        else:
            if po is not None and po != {}:
                divergencias.append("Conjunto remoto possui promoted_object não aprovado para campanha de tráfego.")

    # Targeting remoto (países, faixa etária, ausência de segmentações/expansões divergentes)
    try:
        raw_paises = revisao.get("paises") if "paises" in revisao and isinstance(revisao.get("paises"), list) else json.loads(revisao.get("paises_json") or '["BR"]')
        paises_esperados = validar_paises(raw_paises)
    except Exception:
        paises_esperados = []
        divergencias.append("Lista de países da revisão local é inválida.")
    idade_min_esp = _parse_int_budget(revisao.get("idade_min"))
    idade_max_esp = _parse_int_budget(revisao.get("idade_max"))
    if idade_min_esp is None or idade_max_esp is None:
        divergencias.append("Faixa etária da revisão local é inválida.")
    elif paises_esperados:
        divergencias.extend(
            _validar_targeting_readback(
                est_conj.get("targeting"),
                paises_esperados=paises_esperados,
                idade_min=idade_min_esp,
                idade_max=idade_max_esp,
                user_os_esperado=user_os_esperado,
                somente_facebook=not bool(revisao.get("instagram_id")),
                publico_detalhado=(publico or {}).get("grupos") or None,
                publico_listas=(publico or {}).get("listas"),
            )
        )
    if _lista_ampliada_pela_meta(est_conj):
        divergencias.append("A Meta está ampliando o público de lista deste conjunto, mesmo com a ampliação recusada.")

    complementar = _publico_complementar_meta(est_conj.get("targeting"))
    if complementar and objetivo_rev != "trafego":
        divergencias.append("Critérios complementares de público não suportados para este objetivo.")
    if publico_confirmado is not None and publico_confirmado != complementar:
        divergencias.append("O público retornado pela Meta diverge da aprovação de veiculação.")

    destino_url_aprovado = (
        str(revisao.get("loja_url") or "").strip()
        if (cfg_obj is not None and cfg_obj["exige_app"])
        else str(revisao.get("url_destino") or "").strip()
    )

    estados_anuncios: list[dict[str, Any]] = []
    for v in variantes:
        ad_id = str(v.get("meta_ad_id") or "").strip()
        # Depois de um botão aceito, só o criativo anotado vale: voltar ao anterior também pede novo aceite.
        expected_creative_id = str(v.get("meta_creative_externo_id") or v.get("meta_creative_id") or "").strip()
        if not ad_id:
            continue
        est_ad = api.estado("anuncio", ad_id)
        if not isinstance(est_ad, dict):
            divergencias.append(f"Resposta inválida ao consultar anúncio remoto {ad_id}.")
            continue
        estados_anuncios.append(est_ad)
        if str(est_ad.get("id") or "").strip() != ad_id:
            divergencias.append(f"ID remoto do anúncio diverge de {ad_id}.")
        ad_conta = _normalizar_conta_remota_segura(est_ad.get("account_id"))
        if ad_conta != conta_norm:
            divergencias.append(f"Anúncio {ad_id} pertence a conta divergente ({ad_conta}).")
        if str(est_ad.get("campaign_id") or "").strip() != str(meta_campaign_id):
            divergencias.append(f"Anúncio {ad_id} aponta para campanha divergente.")
        if str(est_ad.get("adset_id") or "").strip() != str(meta_adset_id):
            divergencias.append(f"Anúncio {ad_id} aponta para conjunto divergente.")
        cr_rem = _extrair_creative_id_remoto(est_ad.get("creative"))
        if not expected_creative_id:
            divergencias.append(f"Variante do anúncio {ad_id} sem criativo checkpointado localmente.")
        elif not cr_rem:
            divergencias.append(f"Criativo remoto ausente ou inválido no anúncio {ad_id}.")
        elif cr_rem != expected_creative_id:
            divergencias.append(
                f"Criativo remoto do anúncio {ad_id} ({cr_rem}) diverge do checkpoint aprovado ({expected_creative_id})."
            )
        link_rem = _extrair_link_destino_creative_remoto(est_ad.get("creative"))
        if link_rem is not None and destino_url_aprovado and link_rem != destino_url_aprovado:
            divergencias.append(
                f"Destino remoto no criativo do anúncio {ad_id} diverge do destino aprovado."
            )

    return {
        "ok": len(divergencias) == 0,
        "divergencias": divergencias,
        "publico_complementar_meta": complementar,
        "campanha": est_camp,
        "conjunto": est_conj,
        "membros": {"conjuntos": conjuntos_remotos, "anuncios": anuncios_remotos},
        "anuncios": estados_anuncios,
    }


# --- Operações nativas governadas (Publicar Pausada, Aplicar Ajuste, Ativar, Pausar, Inspecionar, Insights) ---


def publicar_campanha_pausada(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int | None = None,
    chave_idempotencia: str | None = None,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Publica estrutura completa PAUSED na Meta com checkpoint individual de cada ID e atribuição automática."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem publicar campanhas na Meta Ads.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro("Já existe uma operação em andamento para esta campanha.")
        if str(camp["status"]) == "pendente_conciliacao":
            raise AnuncioConflitoErro(
                "Campanha está pendente de conciliação. Inspecione o estado remoto antes de qualquer nova escrita."
            )
        if camp["meta_campaign_id"] or str(camp["status"]) != "rascunho":
            raise AnuncioConflitoErro("Esta campanha já foi publicada ou não está em estado de rascunho.")
        if int(rev["id"]) != int(revisao_id) or not hmac.compare_digest(
            str(rev["fingerprint_sha256"]), (fingerprint_sha256 or "").strip().lower()
        ):
            raise AnuncioConflitoErro("Revisão desatualizada; recarregue antes de publicar.")

        # Valida vínculo de página ativo na marca e datas não vencidas
        pag_vinc = _resolver_pagina_vinculo_produto(
            conn, marca_id=int(marca["id"]), pagina_vinculo_id=rev["pagina_vinculo_id"], obrigatoria=True
        )
        assert pag_vinc is not None
        marca_dona_id = int(pag_vinc["marca_dona_id"])
        conta_norm = str(pag_vinc["conta_id"])
        validar_periodo_campanha(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

        aprov = _validar_aprovacao_vigente_conn(
            cfg,
            conn,
            agora_ts=clock(),
            camp=camp,
            rev=rev,
            vars_atuais=vars_atuais,
            acoes_aceitas=("publicar_pausada",),
            aprovacao_id=aprovacao_id,
        )

        # Carrega credencial cifrada de escrita (também valida conector ads_read legítimo ativo na dona)
        cred_row, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=marca_dona_id, conta_id=conta_norm, exigir_testada=True,
        )
        token_cifrado_inicial = str(cred_row["token_cifrado"])

        idem_key = (chave_idempotencia or "").strip() or (
            f"pub:{camp['id']}:{rev['id']}:{rev['fingerprint_sha256']}:{aprov['id']}"
        )
        op_existente = conn.execute(
            "SELECT * FROM anuncios_operacoes WHERE chave_idempotencia = ?",
            (idem_key,),
        ).fetchone()
        if op_existente:
            if (
                op_existente["status"] == "concluida"
                and op_existente["aprovacao_id"] == int(aprov["id"])
                and camp["meta_campaign_id"]
            ):
                return {
                    "ok": True,
                    "idempotente": True,
                    "campanha_id": int(camp["id"]),
                    "meta_campaign_id": camp["meta_campaign_id"],
                    "meta_adset_id": camp["meta_adset_id"],
                    "status": str(camp["status"]),
                }
            raise AnuncioConflitoErro(
                f"Operação idempotente já registrada em estado '{op_existente['status']}'. Concilie antes de tentar novamente."
            )

        fence_epoch_anterior = int(camp["fence_epoch"])
        fence_epoch_op = fence_epoch_anterior + 1
        pausa_epoch_op = int(camp["pausa_epoch"])
        cur_op = conn.execute(
            """
            INSERT INTO anuncios_operacoes (
                campanha_id, revisao_id, fingerprint_sha256, aprovacao_id, acao,
                chave_idempotencia, status, etapa_atual, checkpoints_json,
                usuario_id, username, iniciado_em
            ) VALUES (?, ?, ?, ?, 'publicar_pausada', ?, 'em_andamento', 'validar_campanha', '{}', ?, ?, ?)
            """,
            (
                int(camp["id"]),
                int(rev["id"]),
                str(rev["fingerprint_sha256"]),
                int(aprov["id"]),
                idem_key,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        op_id = int(cur_op.lastrowid)
        upd_lock = conn.execute(
            """
            UPDATE anuncios_campanhas
               SET status = 'publicando', operacao_ativa_id = ?, fence_epoch = ?,
                   pendente_motivo = '', atualizado_em = ?
             WHERE id = ? AND operacao_ativa_id IS NULL AND status = 'rascunho' AND fence_epoch = ?
            """,
            (op_id, fence_epoch_op, agora, int(camp["id"]), fence_epoch_anterior),
        )
        if upd_lock.rowcount != 1:
            raise AnuncioConflitoErro("Estado da campanha mudou concorrentemente antes de iniciar a publicação.")

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    spec = _spec_para_meta_api(rev, vars_atuais)
    checkpoints: dict[str, Any] = {"variantes": {}}
    etapa_atual = "validar_campanha"
    meta_campaign_id: str | None = None
    meta_adset_id: str | None = None
    camp_id = int(camp["id"])

    def _revalidar_pub() -> None:
        with connect(cfg.db_path) as conn_v:
            conn_v.execute("BEGIN IMMEDIATE")
            _revalidar_contexto_operacao_conn(
                cfg,
                conn_v,
                sessao=sessao,
                campanha_id=camp_id,
                op_id=op_id,
                status_campanha_esperado="publicando",
                fence_epoch_esperado=fence_epoch_op,
                pausa_epoch_esperado=pausa_epoch_op,
                revisao_id_esperada=int(rev["id"]),
                fingerprint_esperado=str(rev["fingerprint_sha256"]),
                aprovacao_id=int(aprov["id"]),
                acoes_aceitas=("publicar_pausada",),
                marca_dona_id=marca_dona_id,
                conta_norm=conta_norm,
                token_cifrado_esperado=token_cifrado_inicial,
                exigir_alcada_verba=False,
                clock=clock,
            )

    try:
        # 1. Validação remota sem criar nada
        api.validar_campanha(spec)

        # 2. Criar campanha PAUSED + checkpoint + auto-atribuição imediata por ID
        etapa_atual = "criar_campanha"
        _revalidar_pub()
        _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
        meta_campaign_id = str(api.criar_campanha(spec) or "").strip()
        if not meta_campaign_id:
            raise AnuncioMetaErro("Meta não retornou ID da campanha criada.")
        checkpoints["meta_campaign_id"] = meta_campaign_id
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE anuncios_campanhas SET meta_campaign_id = ?, atualizado_em = ? WHERE id = ?",
                (meta_campaign_id, _iso_from_clock(clock), camp_id),
            )
            _registrar_atribuicao_automatica_conn(
                conn,
                marca_dona_id=marca_dona_id,
                conta_id=conta_norm,
                meta_campaign_id=meta_campaign_id,
                marca_destino_id=int(marca["id"]),
                sessao=sessao,
                agora=_iso_from_clock(clock),
            )
            conn.execute(
                "UPDATE anuncios_operacoes SET checkpoints_json = ? WHERE id = ?",
                (_canonical_json(checkpoints), op_id),
            )

        # 3. Criar único conjunto PAUSED (lifetime_budget) + checkpoint
        etapa_atual = "criar_conjunto"
        _revalidar_pub()
        _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
        meta_adset_id = str(
            api.criar_conjunto(spec, meta_campaign_id, **_reconferir_na_escrita(api, _revalidar_pub)) or ""
        ).strip()
        if not meta_adset_id:
            raise AnuncioMetaErro("Meta não retornou ID do conjunto de anúncios.")
        checkpoints["meta_adset_id"] = meta_adset_id
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE anuncios_campanhas SET meta_adset_id = ?, atualizado_em = ? WHERE id = ?",
                (meta_adset_id, _iso_from_clock(clock), camp_id),
            )
            conn.execute(
                "UPDATE anuncios_operacoes SET checkpoints_json = ? WHERE id = ?",
                (_canonical_json(checkpoints), op_id),
            )

        # 4. Para cada variante: upload mídia -> upload capa (se vídeo) -> criar criativo -> criar anúncio PAUSED
        for idx, v in enumerate(vars_atuais, start=1):
            _revalidar_pub()
            v_cp: dict[str, Any] = {}
            checkpoints["variantes"][str(v["id"])] = v_cp
            midia_path = (cfg.media_dir / str(v["midia_relpath"])).resolve()
            if not midia_path.is_file():
                raise AnuncioMetaErro(f"Arquivo de mídia da variante '{v['nome']}' ausente no disco.")

            etapa_atual = f"enviar_midia:{idx}"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            meta_midia_id = str(api.enviar_midia(str(midia_path), str(v["tipo"])) or "").strip()
            if not meta_midia_id:
                raise AnuncioMetaErro(f"Meta não retornou hash/ID de mídia para '{v['nome']}'.")
            v_cp["meta_midia_id"] = meta_midia_id
            with connect(cfg.db_path) as conn:
                conn.execute(
                    "UPDATE anuncios_revisao_variantes SET meta_midia_id = ? WHERE id = ?",
                    (meta_midia_id, int(v["id"])),
                )

            capa_hash: str | None = None
            if str(v["tipo"]) == "video":
                if not v.get("capa_relpath"):
                    raise AnuncioMetaErro(f"Variante em vídeo '{v['nome']}' sem imagem de capa.")
                capa_path = (cfg.media_dir / str(v["capa_relpath"])).resolve()
                if not capa_path.is_file():
                    raise AnuncioMetaErro(f"Arquivo de capa do vídeo '{v['nome']}' ausente no disco.")
                etapa_atual = f"enviar_capa:{idx}"
                _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
                capa_hash = str(api.enviar_midia(str(capa_path), "imagem") or "").strip()
                if not capa_hash:
                    raise AnuncioMetaErro(f"Meta não retornou hash da capa de vídeo para '{v['nome']}'.")
                v_cp["meta_capa_hash"] = capa_hash
                with connect(cfg.db_path) as conn:
                    conn.execute(
                        "UPDATE anuncios_revisao_variantes SET meta_capa_hash = ? WHERE id = ?",
                        (capa_hash, int(v["id"])),
                    )

            variante_spec = {
                "nome": str(v["nome"]),
                "mensagem": str(v["mensagem"]),
                "titulo": str(v["titulo"]),
                "cta": str(v["cta"]),
                "tipo": str(v["tipo"]),
            }
            etapa_atual = f"criar_criativo:{idx}"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            meta_creative_id = str(
                api.criar_criativo(spec, variante_spec, meta_midia_id, capa_hash=capa_hash) or ""
            ).strip()
            if not meta_creative_id:
                raise AnuncioMetaErro(f"Meta não retornou ID de criativo para '{v['nome']}'.")
            v_cp["meta_creative_id"] = meta_creative_id
            with connect(cfg.db_path) as conn:
                conn.execute(
                    "UPDATE anuncios_revisao_variantes SET meta_creative_id = ? WHERE id = ?",
                    (meta_creative_id, int(v["id"])),
                )

            etapa_atual = f"criar_anuncio:{idx}"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            meta_ad_id = str(api.criar_anuncio(spec, variante_spec, meta_adset_id, meta_creative_id) or "").strip()
            if not meta_ad_id:
                raise AnuncioMetaErro(f"Meta não retornou ID de anúncio para '{v['nome']}'.")
            v_cp["meta_ad_id"] = meta_ad_id
            with connect(cfg.db_path) as conn:
                conn.execute(
                    "UPDATE anuncios_revisao_variantes SET meta_ad_id = ? WHERE id = ?",
                    (meta_ad_id, int(v["id"])),
                )
                conn.execute(
                    "UPDATE anuncios_operacoes SET checkpoints_json = ? WHERE id = ?",
                    (_canonical_json(checkpoints), op_id),
                )

        # 5. Verificação pós-criação: confirma que tudo nasceu PAUSED e intacto
        etapa_atual = "verificar_pos_criacao"
        _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
        with connect(cfg.db_path) as conn:
            _, _, vars_atualizadas, _ = _carregar_campanha_e_revisao_conn(conn, sessao, camp_id)
        verif = _verificar_apos_escrita(
            api,
            conta_id=conta_norm,
            meta_campaign_id=meta_campaign_id,
            meta_adset_id=meta_adset_id,
            revisao=rev,
            variantes=vars_atualizadas,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=clock,
        )
        fim_iso_now = _iso_from_clock(clock)
        if not verif["ok"]:
            motivo = "Divergência detectada após criação remota: " + "; ".join(verif["divergencias"])
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (motivo[:360], _canonical_json(verif), fim_iso_now, fim_iso_now, camp_id, op_id, pausa_epoch_op),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = 'incerta', etapa_atual = ?, checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (etapa_atual, _canonical_json(checkpoints), motivo[:360], fim_iso_now, op_id),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="publicacao_divergencia_pos_criacao",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=motivo,
                    segredos=(token,),
                    clock=clock,
                )
            raise AnuncioIncertoErro(motivo)

        readback_pai = _validar_readback_pai(
            verif.get("campanha"), cid=meta_campaign_id, conta_norm=conta_norm, status_esperado="PAUSED"
        )
        checkpoints["campanha_readback"] = readback_pai

        erro_commit_pub: Exception | None = None
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            upd_ok = conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = 'pausada', revisao_publicada_id = ?, operacao_ativa_id = NULL,
                       pendente_motivo = '', ultimo_estado_remoto_json = ?,
                       ultimo_estado_em = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND fence_epoch = ? AND pausa_epoch = ?
                """,
                (
                    int(rev["id"]),
                    _canonical_json(verif),
                    fim_iso_now,
                    fim_iso_now,
                    camp_id,
                    op_id,
                    fence_epoch_op,
                    pausa_epoch_op,
                ),
            )
            if upd_ok.rowcount != 1:
                motivo_pre = "Publicação preemptada por pausa ou revogação concorrente antes da conclusão."
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (motivo_pre[:360], fim_iso_now, camp_id, op_id, pausa_epoch_op),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (etapa_atual, _canonical_json(checkpoints), motivo_pre, fim_iso_now, op_id),
                )
                erro_commit_pub = AnuncioConflitoErro(motivo_pre)
            else:
                conn.execute(
                    "UPDATE anuncios_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                    (fim_iso_now, op_id, int(aprov["id"])),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = 'concluida', etapa_atual = 'concluida', checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (
                        _canonical_json(checkpoints),
                        f"Estrutura criada PAUSED: campaign={meta_campaign_id} adset={meta_adset_id}",
                        fim_iso_now,
                        op_id,
                    ),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="campanha_publicada_pausada",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"campaign={meta_campaign_id} adset={meta_adset_id} variantes={len(vars_atuais)}",
                    segredos=(token,),
                    clock=clock,
                )
        if erro_commit_pub is not None:
            raise erro_commit_pub

        return {
            "ok": True,
            "idempotente": False,
            "campanha_id": camp_id,
            "meta_campaign_id": meta_campaign_id,
            "meta_adset_id": meta_adset_id,
            "status": "pausada",
            "checkpoints": checkpoints,
        }

    except AnuncioIncertoErro:
        raise
    except (AnuncioAcessoNegadoErro, AnuncioConflitoErro) as exc:
        fim_iso_now = _iso_from_clock(clock)
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        novo_st = "pendente_conciliacao" if meta_campaign_id else "rascunho"
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (
                    novo_st,
                    msg_limpa if novo_st == "pendente_conciliacao" else "",
                    fim_iso_now,
                    camp_id,
                    op_id,
                    pausa_epoch_op,
                ),
            )
            conn.execute(
                """
                UPDATE anuncios_operacoes
                   SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?,
                       detalhe = ?, finalizado_em = ?
                 WHERE id = ? AND status = 'em_andamento'
                """,
                (etapa_atual, _canonical_json(checkpoints), msg_limpa, fim_iso_now, op_id),
            )
        raise
    except Exception as exc:
        eh_incerto = _erro_meta_eh_incerto(exc)
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        fim_iso_now = _iso_from_clock(clock)
        teve_criacao_parcial = bool(meta_campaign_id)
        if eh_incerto or teve_criacao_parcial:
            motivo = (
                f"Timeout ou erro incerto após envio na etapa '{etapa_atual}'. "
                "Não repita a criação às cegas; inspecione e concilie o estado remoto."
                if eh_incerto
                else f"Erro na etapa '{etapa_atual}' após criação parcial ({msg_limpa}). Concilie o estado remoto."
            )
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (motivo[:360], fim_iso_now, camp_id, op_id, pausa_epoch_op),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = ?, etapa_atual = ?, checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (
                        "incerta" if eh_incerto else "falhou",
                        etapa_atual,
                        _canonical_json(checkpoints),
                        msg_limpa,
                        fim_iso_now,
                        op_id,
                    ),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="publicacao_incerta_pendente_conciliacao" if eh_incerto else "publicacao_parcial_pendente",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"etapa={etapa_atual} campaign={meta_campaign_id or '-'} erro={msg_limpa}",
                    segredos=(token,),
                    clock=clock,
                )
            raise AnuncioIncertoErro(motivo) from None

        # Falha determinística antes de criar qualquer objeto remoto (ex.: validate_only recusou)
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = 'rascunho', operacao_ativa_id = NULL, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (fim_iso_now, camp_id, op_id, pausa_epoch_op),
            )
            conn.execute(
                """
                UPDATE anuncios_operacoes
                   SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?,
                       detalhe = ?, finalizado_em = ?
                 WHERE id = ?
                """,
                (etapa_atual, _canonical_json(checkpoints), msg_limpa, fim_iso_now, op_id),
            )
            _registrar_auditoria_anuncio(
                conn,
                evento="publicacao_falhou_antes_criacao",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=int(marca["id"]),
                campanha_id=camp_id,
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"etapa={etapa_atual} erro={msg_limpa}",
                segredos=(token,),
                clock=clock,
            )
        raise AnuncioMetaErro(msg_limpa) from None


def aplicar_ajuste_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int | None = None,
    chave_idempotencia: str | None = None,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Aplica ajuste de verba/público/prazo no conjunto pausado via `editar_conjunto` (mantém campanha pausada)."""
    if not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem aplicar ajustes remotos.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro("Já existe uma operação em andamento para esta campanha.")
        if str(camp["status"]) != "pausada" or not camp["meta_campaign_id"] or not camp["meta_adset_id"]:
            raise AnuncioConflitoErro("Ajuste remoto só pode ser aplicado quando a campanha está pausada na Meta.")
        if int(rev["id"]) != int(revisao_id) or not hmac.compare_digest(
            str(rev["fingerprint_sha256"]), (fingerprint_sha256 or "").strip().lower()
        ):
            raise AnuncioConflitoErro("Revisão desatualizada; recarregue antes de aplicar ajuste.")
        rev_pub_id = camp.get("revisao_publicada_id")
        if not rev_pub_id:
            raise AnuncioConflitoErro(
                "Campanha sem revisão publicada registrada; concilie o estado remoto antes de aplicar ajuste."
            )
        if int(rev_pub_id) == int(rev["id"]):
            raise AnuncioConflitoErro("Esta revisão já está aplicada no conjunto remoto.")
        rev_pub_row = conn.execute(
            "SELECT * FROM anuncios_revisoes WHERE id = ? AND campanha_id = ?",
            (int(rev_pub_id), int(camp["id"])),
        ).fetchone()
        if not rev_pub_row:
            raise AnuncioConflitoErro(
                "Revisão publicada anterior não encontrada; concilie o estado remoto antes de aplicar ajuste."
            )
        rev_publicada = dict(rev_pub_row)
        vars_publicadas = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM anuncios_revisao_variantes WHERE revisao_id = ? ORDER BY ordem ASC, id ASC",
                (int(rev_publicada["id"]),),
            ).fetchall()
        ]

        validar_periodo_campanha(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

        # Revalida vínculo de página ativo na marca/conta antes de reservar operação de ajuste
        pag_vinc = _resolver_pagina_vinculo_produto(
            conn, marca_id=int(marca["id"]), pagina_vinculo_id=rev["pagina_vinculo_id"], obrigatoria=True
        )
        assert pag_vinc is not None
        conta_norm = str(camp["conta_id"])
        marca_dona_id = int(camp["marca_dona_id"])
        if (
            str(pag_vinc["pagina_id"]) != str(rev["pagina_id"])
            or str(pag_vinc["conta_id"]) != conta_norm
            or int(pag_vinc["marca_dona_id"]) != marca_dona_id
        ):
            raise AnuncioAcessoNegadoErro(
                "O vínculo da Página Meta não corresponde mais à campanha autorizada."
            )

        aprov = _validar_aprovacao_vigente_conn(
            cfg,
            conn,
            agora_ts=clock(),
            camp=camp,
            rev=rev,
            vars_atuais=vars_atuais,
            acoes_aceitas=("aplicar_ajuste",),
            aprovacao_id=aprovacao_id,
        )
        cred_row, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=marca_dona_id, conta_id=conta_norm, exigir_testada=True,
        )
        token_cifrado_inicial = str(cred_row["token_cifrado"])

        idem_key = (chave_idempotencia or "").strip() or (
            f"ajuste:{camp['id']}:{rev['id']}:{rev['fingerprint_sha256']}:{aprov['id']}"
        )
        op_ex = conn.execute(
            "SELECT * FROM anuncios_operacoes WHERE chave_idempotencia = ?", (idem_key,)
        ).fetchone()
        if op_ex:
            if (
                op_ex["status"] == "concluida"
                and op_ex["aprovacao_id"] == int(aprov["id"])
                and int(camp["revisao_publicada_id"] or 0) == int(rev["id"])
            ):
                return {"ok": True, "idempotente": True, "status": "pausada", "revisao_id": int(rev["id"])}
            raise AnuncioConflitoErro(f"Operação de ajuste já registrada em estado '{op_ex['status']}'.")

        fence_epoch_anterior = int(camp["fence_epoch"])
        fence_epoch_op = fence_epoch_anterior + 1
        pausa_epoch_op = int(camp["pausa_epoch"])
        cur_op = conn.execute(
            """
            INSERT INTO anuncios_operacoes (
                campanha_id, revisao_id, fingerprint_sha256, aprovacao_id, acao,
                chave_idempotencia, status, etapa_atual, checkpoints_json,
                usuario_id, username, iniciado_em
            ) VALUES (?, ?, ?, ?, 'aplicar_ajuste', ?, 'em_andamento', 'verificar_pai_pausado', '{}', ?, ?, ?)
            """,
            (
                int(camp["id"]),
                int(rev["id"]),
                str(rev["fingerprint_sha256"]),
                int(aprov["id"]),
                idem_key,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        op_id = int(cur_op.lastrowid)
        upd_lock = conn.execute(
            """
            UPDATE anuncios_campanhas
               SET status = 'ajustando', operacao_ativa_id = ?, fence_epoch = ?, atualizado_em = ?
             WHERE id = ? AND operacao_ativa_id IS NULL AND status = 'pausada' AND fence_epoch = ?
            """,
            (op_id, fence_epoch_op, agora, int(camp["id"]), fence_epoch_anterior),
        )
        if upd_lock.rowcount != 1:
            raise AnuncioConflitoErro("Estado da campanha mudou concorrentemente antes de iniciar o ajuste.")

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    spec = _spec_para_meta_api(rev, vars_atuais)
    cid = str(camp["meta_campaign_id"])
    asid = str(camp["meta_adset_id"])
    camp_id = int(camp["id"])
    etapa_atual = "verificar_pre_ajuste"
    escreveu_remoto = False
    checkpoints: dict[str, Any] = {"pre_escrita_revalidado": False, "conjunto_editado": False}
    pre_divergencia_registrada = False

    try:
        # Revalida integralmente o estado remoto contra a REVISÃO PUBLICADA ANTERIOR antes de editar.
        verif_pre = _verificar_integridade_remota(
            api,
            conta_id=conta_norm,
            meta_campaign_id=cid,
            meta_adset_id=asid,
            revisao=rev_publicada,
            variantes=vars_publicadas,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=None,
        )
        if not verif_pre["ok"]:
            motivo_pre = (
                "Ajuste bloqueado por divergência contra a revisão publicada anterior: "
                + "; ".join(verif_pre["divergencias"])
            )
            fim_now = _iso_from_clock(clock)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND fence_epoch = ? AND pausa_epoch = ?
                    """,
                    (motivo_pre[:360], _canonical_json(verif_pre), fim_now, fim_now, camp_id, op_id, fence_epoch_op, pausa_epoch_op),
                )
                conn.execute(
                    "UPDATE anuncios_operacoes SET status = 'falhou', etapa_atual = ?, detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (etapa_atual, motivo_pre[:360], fim_now, op_id),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="ajuste_bloqueado_divergencia_pre",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=motivo_pre,
                    segredos=(token,),
                    clock=clock,
                )
            pre_divergencia_registrada = True
            raise AnuncioConflitoErro(motivo_pre)

        def _revalidar_ajuste() -> None:
            with connect(cfg.db_path) as conn_v:
                conn_v.execute("BEGIN IMMEDIATE")
                _revalidar_contexto_operacao_conn(
                    cfg,
                    conn_v,
                    sessao=sessao,
                    campanha_id=camp_id,
                    op_id=op_id,
                    status_campanha_esperado="ajustando",
                    fence_epoch_esperado=fence_epoch_op,
                    pausa_epoch_esperado=pausa_epoch_op,
                    revisao_id_esperada=int(rev["id"]),
                    fingerprint_esperado=str(rev["fingerprint_sha256"]),
                    aprovacao_id=int(aprov["id"]),
                    acoes_aceitas=("aplicar_ajuste",),
                    marca_dona_id=marca_dona_id,
                    conta_norm=conta_norm,
                    token_cifrado_esperado=token_cifrado_inicial,
                    exigir_alcada_verba=True,
                    exigir_publicada_diferente=True,
                    clock=clock,
                )

        # Seção crítica exclusiva da campanha: revalida vínculos/autorizações/credencial imediatamente antes de escrever
        with _trava_campanha_execucao(cfg.db_path, camp_id):
            etapa_atual = "revalidar_antes_ajuste"
            _revalidar_ajuste()
            checkpoints["pre_escrita_revalidado"] = True
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)

            etapa_atual = "editar_conjunto"
            escreveu_remoto = True
            resp_edit = api.editar_conjunto(asid, spec, campaign_id=cid, **_reconferir_na_escrita(api, _revalidar_ajuste))
            if not isinstance(resp_edit, dict) or resp_edit.get("success") is not True or str(resp_edit.get("id") or "") != asid:
                raise AnuncioIncertoErro("Meta não confirmou a edição do conjunto de anúncios.")
            checkpoints["conjunto_editado"] = True
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)

            etapa_atual = "verificar_pos_ajuste"
            verif = _verificar_apos_escrita(
                api,
                conta_id=conta_norm,
                meta_campaign_id=cid,
                meta_adset_id=asid,
                revisao=rev,
                variantes=vars_atuais,
                exigir_pai_pausado=True,
                exigir_datas_vigentes_clock=clock,
            )
            fim_now = _iso_from_clock(clock)
            if not verif["ok"]:
                motivo = "Divergência após editar conjunto: " + "; ".join(verif["divergencias"])
                with connect(cfg.db_path) as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """
                        UPDATE anuncios_campanhas
                           SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                               pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                               ultimo_estado_em = ?, atualizado_em = ?
                         WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                        """,
                        (motivo[:360], _canonical_json(verif), fim_now, fim_now, camp_id, op_id, pausa_epoch_op),
                    )
                    conn.execute(
                        "UPDATE anuncios_operacoes SET status = 'incerta', etapa_atual = ?, checkpoints_json = ?, detalhe = ?, finalizado_em = ? WHERE id = ?",
                        (etapa_atual, _canonical_json(checkpoints), motivo[:360], fim_now, op_id),
                    )
                raise AnuncioIncertoErro(motivo)

            readback_pai = _validar_readback_pai(
                verif.get("campanha"), cid=cid, conta_norm=conta_norm, status_esperado="PAUSED"
            )
            checkpoints["campanha_readback"] = readback_pai

            erro_commit_aj: Exception | None = None
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                upd_ok = conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pausada', revisao_publicada_id = ?, operacao_ativa_id = NULL,
                           pendente_motivo = '', ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND fence_epoch = ? AND pausa_epoch = ?
                    """,
                    (
                        int(rev["id"]),
                        _canonical_json(verif),
                        fim_now,
                        fim_now,
                        camp_id,
                        op_id,
                        fence_epoch_op,
                        pausa_epoch_op,
                    ),
                )
                if upd_ok.rowcount != 1:
                    motivo_pre = "Ajuste preemptado por pausa ou revogação concorrente antes da confirmação local."
                    conn.execute(
                        """
                        UPDATE anuncios_campanhas
                           SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                               pendente_motivo = ?, atualizado_em = ?
                         WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                        """,
                        (motivo_pre[:360], fim_now, camp_id, op_id, pausa_epoch_op),
                    )
                    conn.execute(
                        """
                        UPDATE anuncios_operacoes
                           SET status = 'incerta', etapa_atual = ?, checkpoints_json = ?,
                               detalhe = ?, finalizado_em = ?
                         WHERE id = ?
                        """,
                        (etapa_atual, _canonical_json(checkpoints), motivo_pre, fim_now, op_id),
                    )
                    erro_commit_aj = AnuncioConflitoErro(motivo_pre)
                else:
                    conn.execute(
                        "UPDATE anuncios_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                        (fim_now, op_id, int(aprov["id"])),
                    )
                    conn.execute(
                        """
                        UPDATE anuncios_operacoes
                           SET status = 'concluida', etapa_atual = 'concluida', checkpoints_json = ?,
                               detalhe = ?, finalizado_em = ?
                         WHERE id = ?
                        """,
                        (
                            _canonical_json(checkpoints),
                            f"Conjunto {asid} atualizado (teto vitalício {rev['orcamento_centavos']} centavos, permanece PAUSED).",
                            fim_now,
                            op_id,
                        ),
                    )
                    _registrar_auditoria_anuncio(
                        conn,
                        evento="campanha_ajuste_aplicado",
                        usuario_id=sessao.usuario_id,
                        username=sessao.username,
                        marca_id=int(marca["id"]),
                        campanha_id=camp_id,
                        revisao_id=int(rev["id"]),
                        operacao_id=op_id,
                        detalhe=f"adset={asid} teto_centavos={rev['orcamento_centavos']} inicio={rev['inicio_iso']} fim={rev['fim_iso']}",
                        segredos=(token,),
                        clock=clock,
                    )
            if erro_commit_aj is not None:
                raise erro_commit_aj
            return {
                "ok": True,
                "idempotente": False,
                "status": "pausada",
                "revisao_id": int(rev["id"]),
                "orcamento_centavos": int(rev["orcamento_centavos"]),
            }

    except (AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioIncertoErro) as exc:
        if pre_divergencia_registrada:
            raise
        fim_now = _iso_from_clock(clock)
        eh_inc = isinstance(exc, AnuncioIncertoErro) or escreveu_remoto
        novo_st = "pendente_conciliacao" if eh_inc else "pausada"
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (novo_st, msg_limpa if novo_st == "pendente_conciliacao" else "", fim_now, camp_id, op_id, pausa_epoch_op),
            )
            conn.execute(
                """
                UPDATE anuncios_operacoes
                   SET status = ?, etapa_atual = ?, checkpoints_json = ?, detalhe = ?, finalizado_em = ?
                 WHERE id = ? AND status = 'em_andamento'
                """,
                ("incerta" if eh_inc else "falhou", etapa_atual, _canonical_json(checkpoints), msg_limpa, fim_now, op_id),
            )
            _registrar_auditoria_anuncio(
                conn,
                evento="ajuste_bloqueado_revogacao" if isinstance(exc, AnuncioAcessoNegadoErro) else "ajuste_interrompido",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=int(marca["id"]),
                campanha_id=camp_id,
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"etapa={etapa_atual} erro={msg_limpa}",
                segredos=(token,),
                clock=clock,
            )
        raise
    except Exception as exc:
        eh_incerto = _erro_meta_eh_incerto(exc) or escreveu_remoto
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        fim_now = _iso_from_clock(clock)
        novo_st = "pendente_conciliacao" if eh_incerto else "pausada"
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (novo_st, msg_limpa if eh_incerto else "", fim_now, camp_id, op_id, pausa_epoch_op),
            )
            conn.execute(
                """
                UPDATE anuncios_operacoes
                   SET status = ?, etapa_atual = ?, checkpoints_json = ?, detalhe = ?, finalizado_em = ?
                 WHERE id = ?
                """,
                ("incerta" if eh_incerto else "falhou", etapa_atual, _canonical_json(checkpoints), msg_limpa, fim_now, op_id),
            )
            _registrar_auditoria_anuncio(
                conn,
                evento="ajuste_incerto" if eh_incerto else "ajuste_falhou",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=int(marca["id"]),
                campanha_id=camp_id,
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"etapa={etapa_atual} erro={msg_limpa}",
                segredos=(token,),
                clock=clock,
            )
        if eh_incerto:
            raise AnuncioIncertoErro(
                f"Timeout ou falha incerta ao editar conjunto ({etapa_atual}). Concilie o estado remoto antes de ativar."
            ) from None
        raise AnuncioMetaErro(msg_limpa) from None


def _conjunto_para_ativacao(conjunto: Mapping[str, Any]) -> str:
    """Ignora apenas campos operacionais que mudam com o pai e ordem dos tipos de localização."""
    from app.meta_ads_api import _lista_ampliada_pela_meta
    campos = ("id", "account_id", "campaign_id", "lifetime_budget", "daily_budget",
              "start_time", "end_time", "targeting", "billing_event", "destination_type",
              "optimization_goal", "promoted_object")
    dados = {k: deepcopy(conjunto.get(k)) for k in campos}
    geo = (dados["targeting"] or {}).get("geo_locations") or {}
    if isinstance(geo.get("location_types"), list):
        geo["location_types"] = sorted(geo["location_types"])
    dados["lista_ampliada"] = _lista_ampliada_pela_meta(conjunto)
    return _canonical_json(dados)


def ativar_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int | None = None,
    chave_idempotencia: str | None = None,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Ativa ou retoma campanha na Meta: filhos primeiro (pai PAUSED), campanha ACTIVE somente por último."""
    if not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem ativar ou retomar veiculação com gasto.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro("Já existe uma operação em andamento para esta campanha.")
        if str(camp["status"]) != "pausada" or not camp["meta_campaign_id"] or not camp["meta_adset_id"]:
            raise AnuncioConflitoErro("Somente campanhas publicadas e pausadas na Meta podem ser ativadas.")
        if int(rev["id"]) != int(revisao_id) or not hmac.compare_digest(
            str(rev["fingerprint_sha256"]), (fingerprint_sha256 or "").strip().lower()
        ):
            raise AnuncioConflitoErro("Revisão desatualizada; recarregue e confira antes de ativar.")
        if int(camp["revisao_publicada_id"] or 0) != int(rev["id"]):
            raise AnuncioConflitoErro(
                "Há ajustes pendentes nesta revisão. Aplique o ajuste no conjunto pausado antes de ativar."
            )

        # Nunca ativar com datas vencidas
        validar_periodo_campanha(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

        # Revalida vínculo de página ativo
        pag_vinc = _resolver_pagina_vinculo_produto(
            conn, marca_id=int(marca["id"]), pagina_vinculo_id=rev["pagina_vinculo_id"], obrigatoria=True
        )
        assert pag_vinc is not None
        conta_norm = str(camp["conta_id"])
        marca_dona_id = int(camp["marca_dona_id"])
        if (
            str(pag_vinc["pagina_id"]) != str(rev["pagina_id"])
            or str(pag_vinc["conta_id"]) != conta_norm
            or int(pag_vinc["marca_dona_id"]) != marca_dona_id
        ):
            raise AnuncioAcessoNegadoErro(
                "O vínculo da Página Meta não corresponde mais à campanha autorizada."
            )

        # Exige aprovação explícita vinculada à revisão/fingerprint/conta/produto/teto/período/peças/pausa_epoch
        aprov = _validar_aprovacao_vigente_conn(
            cfg,
            conn,
            agora_ts=clock(),
            camp=camp,
            rev=rev,
            vars_atuais=vars_atuais,
            acoes_aceitas=("ativar", "retomar"),
            aprovacao_id=aprovacao_id,
        )
        publico_confirmado = _aceite_publico_meta(conn, aprov)
        cred_row, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=marca_dona_id, conta_id=conta_norm, exigir_testada=True,
        )
        token_cifrado_inicial = str(cred_row["token_cifrado"])

        acao_op = str(aprov["acao"])
        idem_key = (chave_idempotencia or "").strip() or (
            f"ativar:{camp['id']}:{rev['id']}:{rev['fingerprint_sha256']}:{aprov['id']}"
        )
        op_ex = conn.execute(
            "SELECT * FROM anuncios_operacoes WHERE chave_idempotencia = ?", (idem_key,)
        ).fetchone()
        if op_ex:
            if (
                op_ex["status"] == "concluida"
                and op_ex["aprovacao_id"] == int(aprov["id"])
                and str(camp["status"]) == "ativa"
            ):
                return {"ok": True, "idempotente": True, "status": str(camp["status"])}
            raise AnuncioConflitoErro(
                f"Operação de ativação já registrada em estado '{op_ex['status']}'. Concilie ou gere nova aprovação antes de tentar novamente."
            )

        fence_epoch_anterior = int(camp["fence_epoch"])
        fence_epoch_op = fence_epoch_anterior + 1
        pausa_epoch_op = int(camp["pausa_epoch"])
        cur_op = conn.execute(
            """
            INSERT INTO anuncios_operacoes (
                campanha_id, revisao_id, fingerprint_sha256, aprovacao_id, acao,
                chave_idempotencia, status, etapa_atual, checkpoints_json,
                usuario_id, username, iniciado_em
            ) VALUES (?, ?, ?, ?, ?, ?, 'em_andamento', 'verificar_pre_ativacao', '{}', ?, ?, ?)
            """,
            (
                int(camp["id"]),
                int(rev["id"]),
                str(rev["fingerprint_sha256"]),
                int(aprov["id"]),
                acao_op,
                idem_key,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        op_id = int(cur_op.lastrowid)
        upd_lock = conn.execute(
            """
            UPDATE anuncios_campanhas
               SET status = 'ativando', operacao_ativa_id = ?, fence_epoch = ?,
                   pendente_motivo = '', atualizado_em = ?
             WHERE id = ? AND operacao_ativa_id IS NULL AND status = 'pausada' AND fence_epoch = ?
            """,
            (op_id, fence_epoch_op, agora, int(camp["id"]), fence_epoch_anterior),
        )
        if upd_lock.rowcount != 1:
            raise AnuncioConflitoErro("Estado da campanha mudou concorrentemente antes de iniciar a ativação.")

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    cid = str(camp["meta_campaign_id"])
    asid = str(camp["meta_adset_id"])
    camp_id = int(camp["id"])
    checkpoints: dict[str, Any] = {
        "anuncios_ativados": [],
        "conjunto_ativado": False,
        "pre_pai_revalidado": False,
        "campanha_ativada": False,
    }
    etapa_atual = "verificar_pre_ativacao"
    tocou_pai = False
    ja_tratada = False

    def _revalidar_ativacao() -> None:
        with connect(cfg.db_path) as conn_v:
            conn_v.execute("BEGIN IMMEDIATE")
            _revalidar_contexto_operacao_conn(
                cfg,
                conn_v,
                sessao=sessao,
                campanha_id=camp_id,
                op_id=op_id,
                status_campanha_esperado="ativando",
                fence_epoch_esperado=fence_epoch_op,
                pausa_epoch_esperado=pausa_epoch_op,
                revisao_id_esperada=int(rev["id"]),
                fingerprint_esperado=str(rev["fingerprint_sha256"]),
                aprovacao_id=int(aprov["id"]),
                acoes_aceitas=("ativar", "retomar"),
                marca_dona_id=marca_dona_id,
                conta_norm=conta_norm,
                token_cifrado_esperado=token_cifrado_inicial,
                exigir_alcada_verba=True,
                exigir_publicada_igual=True,
                clock=clock,
            )

    try:
        # 1. Conferência completa antes de ativar qualquer objeto
        verif_pre = _verificar_integridade_remota(
            api,
            publico_confirmado=publico_confirmado,
            conta_id=conta_norm,
            meta_campaign_id=cid,
            meta_adset_id=asid,
            revisao=rev,
            variantes=vars_atuais,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=clock,
        )
        if not verif_pre["ok"]:
            motivo = "Ativação bloqueada (pai mantido PAUSED): " + "; ".join(verif_pre["divergencias"])
            fim_now = _iso_from_clock(clock)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (motivo[:360], _canonical_json(verif_pre), fim_now, fim_now, camp_id, op_id, pausa_epoch_op),
                )
                conn.execute(
                    "UPDATE anuncios_operacoes SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?, detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (etapa_atual, _canonical_json(checkpoints), motivo[:360], fim_now, op_id),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="ativacao_bloqueada_divergencia",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=motivo,
                    segredos=(token,),
                    clock=clock,
                )
            ja_tratada = True
            raise AnuncioConflitoErro(motivo)

        # 2. Ativar anúncios (filhos) enquanto campanha pai permanece PAUSED
        for idx, v in enumerate(vars_atuais, start=1):
            ad_id = str(v["meta_ad_id"])
            etapa_atual = f"ativar_anuncio:{idx}:{ad_id}"
            _revalidar_ativacao()
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            resp_ad = api.definir_status("anuncio", ad_id, "ACTIVE")
            _validar_recibo_definir_status(
                resp_ad, tipo="anuncio", obj_id=ad_id, status_esperado="ACTIVE", conta_norm=conta_norm
            )
            checkpoints["anuncios_ativados"].append(ad_id)

        # 3. Ativar conjunto enquanto campanha pai permanece PAUSED
        etapa_atual = "ativar_conjunto"
        _revalidar_ativacao()
        _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
        resp_conj = api.definir_status("conjunto", asid, "ACTIVE")
        _validar_recibo_definir_status(
            resp_conj, tipo="conjunto", obj_id=asid, status_esperado="ACTIVE", conta_norm=conta_norm
        )
        checkpoints["conjunto_ativado"] = True

        # 4. Reconfirmação final antes de levantar a barreira de gasto (campanha pai ainda PAUSED, orçamento/datas/filhos exatos)
        etapa_atual = "reconfirmar_antes_pai"
        _revalidar_ativacao()
        _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
        verif_final = _verificar_apos_escrita(
            api,
            publico_confirmado=publico_confirmado,
            conta_id=conta_norm,
            meta_campaign_id=cid,
            meta_adset_id=asid,
            revisao=rev,
            variantes=vars_atuais,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=clock,
        )
        if not verif_final["ok"]:
            motivo = "Divergência antes de ativar campanha pai (barreira PAUSED mantida): " + "; ".join(
                verif_final["divergencias"]
            )
            raise AnuncioIncertoErro(motivo)

        from app.meta_ads_api import MetaAdsAPI, _publico_complementar_meta, reler_ate
        conjunto_validado = _conjunto_para_ativacao(verif_final["conjunto"])

        def conferir_antes_do_post(conjunto: Mapping[str, Any]) -> None:
            if _conjunto_para_ativacao(conjunto) != conjunto_validado:
                raise AnuncioIncertoErro("O conjunto mudou durante a ativação. A campanha não foi habilitada.")
            _revalidar_ativacao()

        # 5. Decisão final do pai sob trava exclusiva inter-processo da campanha!
        with _trava_campanha_execucao(cfg.db_path, camp_id):
            etapa_atual = "revalidar_autorizacoes_antes_pai"
            _revalidar_ativacao()
            checkpoints["pre_pai_revalidado"] = True
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)

            etapa_atual = "ativar_campanha"
            tocou_pai = True
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            if isinstance(api, MetaAdsAPI):
                resp_pai = api.definir_status("campanha", cid, "ACTIVE", conferir_conjunto=conferir_antes_do_post)
            else:
                conferir_antes_do_post(api.estado("conjunto", asid))
                resp_pai = api.definir_status("campanha", cid, "ACTIVE")
            recibo_pai = _validar_recibo_definir_status(
                resp_pai, tipo="campanha", obj_id=cid, status_esperado="ACTIVE", conta_norm=conta_norm
            )
            checkpoints["campanha_recibo"] = recibo_pai

            etapa_atual = "verificar_pos_ativacao"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            # O status já foi confirmado no envio; relê uma vez só se voltar o PAUSED antigo.
            est_pai = reler_ate(
                lambda: api.estado("campanha", cid),
                lambda lido: str(lido.get("status") or "").strip().upper() != "PAUSED",
                esperas=(3.0,),
            )
            readback_pai = _validar_readback_pai(
                est_pai, cid=cid, conta_norm=conta_norm, status_esperado="ACTIVE"
            )
            checkpoints["campanha_readback"] = readback_pai
            # A Meta não faz compare-and-set do público no POST de status do pai.
            # Se não for possível confirmar o conjunto aprovado, conter e exigir conciliação.
            try:
                recebido = api.estado("conjunto", asid)
                if _conjunto_para_ativacao(recebido) != conjunto_validado:
                    raise AnuncioIncertoErro("Conjunto alterado durante o POST da campanha.")
                publico_observado = _publico_complementar_meta(recebido.get("targeting"))
            except Exception:
                etapa_atual = "pausa_protetiva_conjunto"
                try:
                    resp = api.definir_status("campanha", cid, "PAUSED")
                    _validar_recibo_definir_status(
                        resp, tipo="campanha", obj_id=cid, status_esperado="PAUSED", conta_norm=conta_norm
                    )
                    checkpoints["pausa_protetiva"] = _validar_readback_pai(
                        api.estado("campanha", cid), cid=cid, conta_norm=conta_norm, status_esperado="PAUSED"
                    )
                except Exception:
                    raise AnuncioIncertoErro(
                        "Conjunto não confirmado após ativação. Pausa inconclusiva: pause e inspecione imediatamente."
                    ) from None
                raise AnuncioIncertoErro(
                    "Conjunto não confirmado após ativação. Pausa de segurança confirmada; inspecione antes de retomar."
                ) from None
            checkpoints["campanha_ativada"] = True

            fim_now = _iso_from_clock(clock)
            erro_commit_at: Exception | None = None
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                upd_ok = conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = 'ativa', operacao_ativa_id = NULL, pendente_motivo = '',
                           ultimo_estado_remoto_json = ?, ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND fence_epoch = ? AND pausa_epoch = ?
                    """,
                    (
                        _canonical_json(
                            {
                                "campanha": readback_pai,
                                "recibo_pai": recibo_pai,
                                "ativacao_confirmada": True,
                                "publico_complementar_meta": publico_observado,
                            }
                        ),
                        fim_now,
                        fim_now,
                        camp_id,
                        op_id,
                        fence_epoch_op,
                        pausa_epoch_op,
                    ),
                )
                if upd_ok.rowcount != 1:
                    camp_now = conn.execute(
                        "SELECT operacao_ativa_id, pausa_epoch, fence_epoch FROM anuncios_campanhas WHERE id = ?",
                        (camp_id,),
                    ).fetchone()
                    foi_pausa = bool(camp_now and int(camp_now["pausa_epoch"]) > pausa_epoch_op)
                    _invalidar_aprovacoes_campanha_conn(
                        conn,
                        campanha_id=camp_id,
                        agora=fim_now,
                        motivo="ativacao_preemptada" if foi_pausa else "revogacao_durante_ativacao_pai",
                        operacao_id=op_id,
                        acoes=("ativar", "retomar"),
                    )
                    if foi_pausa:
                        motivo_pre = (
                            "Ativação preemptada por pausa concorrente durante habilitação do pai; "
                            "estado 'ativa' não foi gravado e a pausa prevalece."
                        )
                        conn.execute(
                            """
                            UPDATE anuncios_operacoes
                               SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?,
                                   detalhe = ?, finalizado_em = ?
                             WHERE id = ?
                            """,
                            (etapa_atual, _canonical_json(checkpoints), motivo_pre, fim_now, op_id),
                        )
                        _registrar_auditoria_anuncio(
                            conn,
                            evento="ativacao_preemptada_por_pausa",
                            usuario_id=sessao.usuario_id,
                            username=sessao.username,
                            marca_id=int(marca["id"]),
                            campanha_id=camp_id,
                            revisao_id=int(rev["id"]),
                            operacao_id=op_id,
                            detalhe=motivo_pre,
                            segredos=(token,),
                            clock=clock,
                        )
                        ja_tratada = True
                        erro_commit_at = AnuncioConflitoErro(motivo_pre)
                    else:
                        motivo_rev = (
                            "Revogação concorrente ocorreu durante habilitação do pai; "
                            "campanha marcada como pendente de conciliação (não marcada como ativa)."
                        )
                        conn.execute(
                            """
                            UPDATE anuncios_campanhas
                               SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                                   pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                                   ultimo_estado_em = ?, atualizado_em = ?
                             WHERE id = ? AND operacao_ativa_id = ?
                            """,
                            (
                                motivo_rev[:360],
                                _canonical_json({"campanha": readback_pai, "recibo_pai": recibo_pai}),
                                fim_now,
                                fim_now,
                                camp_id,
                                op_id,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE anuncios_operacoes
                               SET status = 'incerta', etapa_atual = ?, checkpoints_json = ?,
                                   detalhe = ?, finalizado_em = ?
                             WHERE id = ?
                            """,
                            (etapa_atual, _canonical_json(checkpoints), motivo_rev[:360], fim_now, op_id),
                        )
                        _registrar_auditoria_anuncio(
                            conn,
                            evento="ativacao_revogada_durante_pai",
                            usuario_id=sessao.usuario_id,
                            username=sessao.username,
                            marca_id=int(marca["id"]),
                            campanha_id=camp_id,
                            revisao_id=int(rev["id"]),
                            operacao_id=op_id,
                            detalhe=motivo_rev,
                            segredos=(token,),
                            clock=clock,
                        )
                        ja_tratada = True
                        erro_commit_at = AnuncioIncertoErro(motivo_rev)
                else:
                    conn.execute(
                        "UPDATE anuncios_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                        (fim_now, op_id, int(aprov["id"])),
                    )
                    # Defesa em profundidade: invalida quaisquer outras aprovações abertas de ativação/retomada
                    _invalidar_aprovacoes_campanha_conn(
                        conn,
                        campanha_id=camp_id,
                        agora=fim_now,
                        motivo="ativacao_concluida",
                        operacao_id=op_id,
                        acoes=("ativar", "retomar"),
                        excluir_aprovacao_id=int(aprov["id"]),
                    )
                    conn.execute(
                        """
                        UPDATE anuncios_operacoes
                           SET status = 'concluida', etapa_atual = 'concluida', checkpoints_json = ?,
                               detalhe = ?, finalizado_em = ?
                         WHERE id = ?
                        """,
                        (
                            _canonical_json(checkpoints),
                            f"Campanha {cid} ativada com recibo e readback ACTIVE após conferência de teto LIFETIME.",
                            fim_now,
                            op_id,
                        ),
                    )
                    _registrar_auditoria_anuncio(
                        conn,
                        evento="campanha_ativada",
                        usuario_id=sessao.usuario_id,
                        username=sessao.username,
                        marca_id=int(marca["id"]),
                        campanha_id=camp_id,
                        revisao_id=int(rev["id"]),
                        operacao_id=op_id,
                        detalhe=f"campaign={cid} adset={asid} teto_centavos={rev['orcamento_centavos']} aprov_id={aprov['id']}",
                        segredos=(token,),
                        clock=clock,
                    )
            if erro_commit_at is not None:
                raise erro_commit_at

            return {
                "ok": True,
                "idempotente": False,
                "status": "ativa",
                "campanha_id": camp_id,
                "meta_campaign_id": cid,
                "recibo_pai": recibo_pai,
                "estado_pai": readback_pai,
                "checkpoints": checkpoints,
            }

    except AnuncioAcessoNegadoErro as exc:
        if not ja_tratada:
            fim_now = _iso_from_clock(clock)
            msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
            filhos_tocados = bool(checkpoints["anuncios_ativados"] or checkpoints["conjunto_ativado"])
            novo_st = "pendente_conciliacao" if (filhos_tocados or tocou_pai) else "pausada"
            motivo = (
                f"Ativação bloqueada antes do pai por revogação de autorização (pai mantido PAUSED): {msg_limpa}"
                if not tocou_pai
                else f"Revogação durante ativação do pai: {msg_limpa}"
            )
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (
                        novo_st,
                        motivo[:360] if novo_st == "pendente_conciliacao" else "",
                        fim_now,
                        camp_id,
                        op_id,
                        pausa_epoch_op,
                    ),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = 'falhou', etapa_atual = ?, checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ? AND status = 'em_andamento'
                    """,
                    (etapa_atual, _canonical_json(checkpoints), motivo[:360], fim_now, op_id),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="ativacao_bloqueada_revogacao",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=motivo,
                    segredos=(token,),
                    clock=clock,
                )
        raise
    except AnuncioConflitoErro as exc:
        if not ja_tratada:
            fim_now = _iso_from_clock(clock)
            msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
            eh_inc = isinstance(exc, AnuncioIncertoErro) or tocou_pai
            filhos_tocados = bool(checkpoints["anuncios_ativados"] or checkpoints["conjunto_ativado"])
            novo_st = "pendente_conciliacao" if (eh_inc or filhos_tocados) else "pausada"
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                if tocou_pai:
                    _invalidar_aprovacoes_campanha_conn(
                        conn,
                        campanha_id=camp_id,
                        agora=fim_now,
                        motivo="ativacao_pai_incerta",
                        operacao_id=op_id,
                        acoes=("ativar", "retomar"),
                    )
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (
                        novo_st,
                        msg_limpa[:360] if novo_st == "pendente_conciliacao" else "",
                        fim_now,
                        camp_id,
                        op_id,
                        pausa_epoch_op,
                    ),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = ?, etapa_atual = ?, checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ? AND status = 'em_andamento'
                    """,
                    (
                        "incerta" if eh_inc else "falhou",
                        etapa_atual,
                        _canonical_json(checkpoints),
                        msg_limpa[:360],
                        fim_now,
                        op_id,
                    ),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="ativacao_incerta_pai" if eh_inc else "ativacao_interrompida",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"etapa={etapa_atual} erro={msg_limpa}",
                    segredos=(token,),
                    clock=clock,
                )
        raise
    except Exception as exc:
        eh_incerto = _erro_meta_eh_incerto(exc) or tocou_pai
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        fim_now = _iso_from_clock(clock)
        barreira_msg = (
            "Falha durante ativação do pai (estado de gasto incerto) — use Pausar agora para garantir bloqueio."
            if tocou_pai
            else "Ativação parcial interrompida antes do pai — campanha pai mantida PAUSED (barreira contra gasto preservada); pausa disponível."
        )
        motivo = f"{barreira_msg} Etapa: {etapa_atual}. Detalhe: {msg_limpa}"
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if tocou_pai:
                _invalidar_aprovacoes_campanha_conn(
                    conn,
                    campanha_id=camp_id,
                    agora=fim_now,
                    motivo="ativacao_pai_incerta",
                    operacao_id=op_id,
                    acoes=("ativar", "retomar"),
                )
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                       pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (motivo[:360], fim_now, camp_id, op_id, pausa_epoch_op),
            )
            conn.execute(
                """
                UPDATE anuncios_operacoes
                   SET status = ?, etapa_atual = ?, checkpoints_json = ?,
                       detalhe = ?, finalizado_em = ?
                 WHERE id = ?
                """,
                (
                    "incerta" if eh_incerto else "falhou",
                    etapa_atual,
                    _canonical_json(checkpoints),
                    motivo[:360],
                    fim_now,
                    op_id,
                ),
            )
            _registrar_auditoria_anuncio(
                conn,
                evento="ativacao_parcial_barreira_mantida",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=int(marca["id"]),
                campanha_id=camp_id,
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=motivo,
                segredos=(token,),
                clock=clock,
            )
        raise AnuncioIncertoErro(motivo) from None


def pausar_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Pausa imediatamente a campanha pai na Meta (sempre disponível para segurança quando houver ID remoto)."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem pausar campanhas na Meta Ads.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp, rev, _, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if not camp["meta_campaign_id"]:
            raise AnuncioConflitoErro("Campanha ainda é um rascunho local e não possui ID na Meta.")
        conta_norm = str(camp["conta_id"])
        _, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=int(camp["marca_dona_id"]), conta_id=conta_norm
        )
        idem_key = f"pausar:{camp['id']}:{int(clock() * 1000)}:{secrets.token_hex(4)}"
        fence_epoch_op = int(camp["fence_epoch"]) + 1
        pausa_epoch_op = int(camp["pausa_epoch"]) + 1
        cur_op = conn.execute(
            """
            INSERT INTO anuncios_operacoes (
                campanha_id, revisao_id, fingerprint_sha256, aprovacao_id, acao,
                chave_idempotencia, status, etapa_atual, checkpoints_json,
                usuario_id, username, iniciado_em
            ) VALUES (?, ?, ?, NULL, 'pausar', ?, 'em_andamento', 'aguardando_trava_campanha', '{}', ?, ?, ?)
            """,
            (
                int(camp["id"]),
                int(rev["id"]),
                str(rev["fingerprint_sha256"]),
                idem_key,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        op_id = int(cur_op.lastrowid)
        status_anterior = str(camp["status"])
        # Preempta imediatamente qualquer operação em curso e invalida aceites anteriores!
        aprov_inv_ini = _invalidar_aprovacoes_campanha_conn(
            conn,
            campanha_id=int(camp["id"]),
            agora=agora,
            motivo="pausa_solicitada",
            operacao_id=op_id,
        )
        conn.execute(
            """
            UPDATE anuncios_campanhas
               SET status = 'pausando', operacao_ativa_id = ?,
                   fence_epoch = ?, pausa_epoch = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (op_id, fence_epoch_op, pausa_epoch_op, agora, int(camp["id"])),
        )

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    cid = str(camp["meta_campaign_id"])
    asid = str(camp["meta_adset_id"] or "")
    camp_id = int(camp["id"])
    etapa_atual = "aguardando_trava_campanha"
    checkpoints: dict[str, Any] = {
        "campanha_pausada": False,
        "conjunto_pausado": False,
        "aprovacoes_invalidadas": aprov_inv_ini,
    }

    try:
        # Serializa com qualquer habilitação/ajuste em voo no pai (espera ou recusa se trava não liberar)
        with _trava_campanha_execucao(cfg.db_path, camp_id):
            etapa_atual = "pausar_campanha"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            # Pausa campanha pai PRIMEIRO para cortar gasto de imediato
            resp_pausa = api.definir_status("campanha", cid, "PAUSED")
            recibo_pausa = _validar_recibo_definir_status(
                resp_pausa, tipo="campanha", obj_id=cid, status_esperado="PAUSED", conta_norm=conta_norm
            )
            checkpoints["campanha_pausada"] = True
            checkpoints["campanha_recibo"] = recibo_pausa
            if asid:
                try:
                    resp_conj_p = api.definir_status("conjunto", asid, "PAUSED")
                    _validar_recibo_definir_status(
                        resp_conj_p, tipo="conjunto", obj_id=asid, status_esperado="PAUSED", conta_norm=conta_norm
                    )
                    checkpoints["conjunto_pausado"] = True
                except Exception:
                    # Pai já pausado; continua para confirmar readback explícito do pai
                    pass

            etapa_atual = "verificar_pos_pausa"
            _atualizar_checkpoint_op(cfg.db_path, op_id=op_id, etapa=etapa_atual, checkpoints=checkpoints)
            est_camp = api.estado("campanha", cid)
            readback_pausa = _validar_readback_pai(
                est_camp, cid=cid, conta_norm=conta_norm, status_esperado="PAUSED"
            )
            checkpoints["campanha_readback"] = readback_pausa

            fim_now = _iso_from_clock(clock)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                camp_atual = conn.execute(
                    "SELECT revisao_publicada_id, meta_adset_id, operacao_ativa_id, fence_epoch FROM anuncios_campanhas WHERE id = ?",
                    (camp_id,),
                ).fetchone()
                aprov_inv_fim = _invalidar_aprovacoes_campanha_conn(
                    conn,
                    campanha_id=camp_id,
                    agora=fim_now,
                    motivo="pausa_confirmada",
                    operacao_id=op_id,
                )
                checkpoints["aprovacoes_invalidadas"] = aprov_inv_ini + aprov_inv_fim
                # Se a criação estava incompleta (sem adset ou sem revisao_publicada_id), mantém pendente_conciliacao
                asid_efetivo = str((camp_atual["meta_adset_id"] if camp_atual else "") or asid)
                rev_pub_efetiva = camp_atual["revisao_publicada_id"] if camp_atual else camp["revisao_publicada_id"]
                estrutura_completa = bool(asid_efetivo) and bool(rev_pub_efetiva)
                novo_status = "pausada" if estrutura_completa else "pendente_conciliacao"
                motivo_pos = (
                    ""
                    if estrutura_completa
                    else "Campanha pai pausada na Meta com segurança; estrutura remota segue pendente de conciliação."
                )
                conn.execute(
                    """
                    UPDATE anuncios_campanhas
                       SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?,
                           ultima_pausa_confirmada_em = ?,
                           ultimo_estado_remoto_json = ?, ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                    """,
                    (
                        novo_status,
                        motivo_pos,
                        fim_now,
                        _canonical_json(
                            {
                                "campanha": readback_pausa,
                                "recibo_pai": recibo_pausa,
                                "pausa_confirmada": True,
                                "publico_complementar_meta": _ultimo_publico_complementar(camp),
                            }
                        ),
                        fim_now,
                        fim_now,
                        camp_id,
                        op_id,
                        pausa_epoch_op,
                    ),
                )
                conn.execute(
                    """
                    UPDATE anuncios_operacoes
                       SET status = 'concluida', etapa_atual = 'concluida', checkpoints_json = ?,
                           detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (
                        _canonical_json(checkpoints),
                        f"Campanha {cid} confirmada como PAUSED na Meta (status anterior: {status_anterior}).",
                        fim_now,
                        op_id,
                    ),
                )
                _registrar_auditoria_anuncio(
                    conn,
                    evento="campanha_pausada",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=int(marca["id"]),
                    campanha_id=camp_id,
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=(
                        f"campaign={cid} adset={asid_efetivo or '-'} novo_status={novo_status} "
                        f"aprovacoes_invalidadas={checkpoints['aprovacoes_invalidadas']}"
                    ),
                    segredos=(token,),
                    clock=clock,
                )

            return {
                "ok": True,
                "campanha_id": camp_id,
                "meta_campaign_id": cid,
                "status": novo_status,
                "pausa_confirmada": True,
                "recibo_pai": recibo_pausa,
                "estado_pai": readback_pausa,
                "aprovacoes_invalidadas": checkpoints["aprovacoes_invalidadas"],
            }
    except Exception as exc:
        msg_limpa = sanitizar_detalhe_anuncio(str(exc), segredos=(token,))
        fim_now = _iso_from_clock(clock)
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                       pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id = ? AND pausa_epoch = ?
                """,
                (f"Falha ao confirmar pausa na Meta: {msg_limpa}"[:360], fim_now, camp_id, op_id, pausa_epoch_op),
            )
            conn.execute(
                "UPDATE anuncios_operacoes SET status = 'incerta', etapa_atual = ?, checkpoints_json = ?, detalhe = ?, finalizado_em = ? WHERE id = ?",
                (etapa_atual, _canonical_json(checkpoints), msg_limpa, fim_now, op_id),
            )
            _registrar_auditoria_anuncio(
                conn,
                evento="pausa_incerta",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=int(marca["id"]),
                campanha_id=camp_id,
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"etapa={etapa_atual} erro={msg_limpa}",
                segredos=(token,),
                clock=clock,
            )
        raise AnuncioIncertoErro(f"Não foi possível confirmar a pausa na Meta: {msg_limpa}") from None


def aceitar_botao_trocado(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Reconhece um botão trocado no Gerenciador da Meta, com a campanha pausada e o resto do anúncio igual ao aprovado.

    A revisão aprovada não muda: o Social anota ao lado dela qual criativo está no anúncio, e só ele passa a valer.
    Toda aprovação dada antes é cancelada; ajustar e ativar pedem aceite novo."""
    from app.meta_ads_api import comparar_botao

    if not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
        raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem aceitar mudanças feitas na Meta.")

    with connect(cfg.db_path) as conn:
        camp, rev, variantes, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if camp["operacao_ativa_id"] is not None:
            raise AnuncioConflitoErro("Existe uma operação em andamento para esta campanha.")
        if not camp["meta_campaign_id"] or str(camp["status"]) not in ("pausada", "pendente_conciliacao"):
            raise AnuncioConflitoErro("Pause a campanha antes de aceitar um botão trocado na Meta.")
        conta_norm = str(camp["conta_id"])
        _, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=int(camp["marca_dona_id"]), conta_id=conta_norm
        )

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)

    def ler(consulta: Callable[..., Any], *args: str) -> Any:
        try:
            return consulta(*args)
        except Exception as exc:
            raise AnuncioMetaErro(sanitizar_detalhe_anuncio(str(exc), segredos=(token,))) from None

    camp_id, cid = int(camp["id"]), str(camp["meta_campaign_id"])
    _validar_readback_pai(ler(api.estado, "campanha", cid), cid=cid, conta_norm=conta_norm, status_esperado="PAUSED")
    trocas: list[dict[str, str]] = []
    for v in variantes:
        ad_id, aprovado = str(v.get("meta_ad_id") or ""), str(v.get("meta_creative_id") or "")
        if not ad_id or not aprovado:
            continue
        anuncio = ler(api.estado, "anuncio", ad_id)
        atual = _extrair_creative_id_remoto(anuncio.get("creative"))
        if atual and atual == str(v.get("meta_creative_externo_id") or aprovado):
            continue
        if atual == aprovado:  # o anúncio voltou ao criativo original: a anotação sai
            troca = (str(v["cta"]), str(v["cta"]))
        else:
            troca = comparar_botao(ler(api.criativo, aprovado), ler(api.criativo, atual)) if atual else None
        if troca is None or troca[1] not in BOTOES_TROCADOS_ACEITOS or str(anuncio.get("campaign_id") or "") != cid:
            raise AnuncioConflitoErro(
                "O anúncio mudou na Meta em mais do que o botão, e o Social não aceita essa mudança. Confira no Gerenciador."
            )
        trocas.append({"anuncio": ad_id, "aprovado": aprovado, "criativo": atual, "de": troca[0], "para": troca[1]})
    if not trocas:
        raise AnuncioConflitoErro("Nenhum botão trocado: os anúncios na Meta conferem com o aprovado.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # As leituras na Meta levam segundos: confere de novo quem está pedindo e se nada mudou no Social.
        if not alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"):
            raise AnuncioAcessoNegadoErro("Esta ação exige autorização específica de mídia paga.")
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        depois = conn.execute("SELECT * FROM anuncios_campanhas WHERE id = ?", (camp_id,)).fetchone()
        anotados = {
            r["id"]: (r["meta_creative_id"], r["meta_creative_externo_id"])
            for r in conn.execute("SELECT * FROM anuncios_revisao_variantes WHERE revisao_id = ?", (int(rev["id"]),))
        }
        if any(
            depois[k] != camp[k] for k in ("status", "operacao_ativa_id", "fence_epoch", "pausa_epoch", "revisao_atual_id")
        ) or any(anotados.get(v["id"]) != (v["meta_creative_id"], v["meta_creative_externo_id"]) for v in variantes):
            raise AnuncioConflitoErro("A campanha mudou durante a conferência. Recarregue e tente de novo.")
        for t in trocas:
            original = t["criativo"] == t["aprovado"]
            conn.execute(
                """
                UPDATE anuncios_revisao_variantes SET meta_creative_externo_id = ?, cta_externo = ?
                 WHERE meta_ad_id = ? AND meta_creative_id = ?
                   AND revisao_id IN (SELECT id FROM anuncios_revisoes WHERE campanha_id = ?)
                """,
                (
                    None if original else t["criativo"],
                    "" if t["para"] == t["de"] else t["para"],
                    t["anuncio"],
                    t["aprovado"],
                    camp_id,
                ),
            )
        # O ajuste que ficou incerto já gastou a aprovação dele: ela não executa mais nada, mas a inspeção precisa dela para reconhecê-lo.
        incerto = conn.execute(
            """SELECT aprovacao_id FROM anuncios_operacoes
                WHERE campanha_id = ? AND revisao_id = ? AND acao = 'aplicar_ajuste' AND status = 'incerta'
                ORDER BY id DESC LIMIT 1""",
            (camp_id, int(rev["id"])),
        ).fetchone()
        _invalidar_aprovacoes_campanha_conn(
            conn,
            campanha_id=camp_id,
            agora=agora,
            motivo="botao_trocado_aceito",
            excluir_aprovacao_id=incerto["aprovacao_id"] if incerto else None,
        )
        _registrar_auditoria_anuncio(
            conn,
            evento="botao_trocado_aceito",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca["id"]),
            campanha_id=camp_id,
            revisao_id=int(rev["id"]),
            detalhe="; ".join(f"anuncio={t['anuncio']} criativo={t['criativo']} botao={t['de']}>{t['para']}" for t in trocas),
            segredos=(token,),
            clock=clock,
        )
    return {"ok": True, "trocas": trocas}


def _ajuste_incerto_aprovado_conn(conn: sqlite3.Connection, *, camp_id: int, rev: Mapping[str, Any]) -> bool:
    """Há um ajuste desta revisão que ficou incerto e cuja aprovação ninguém invalidou?"""
    return conn.execute(
        """SELECT 1 FROM anuncios_operacoes o JOIN anuncios_aprovacoes a ON a.id = o.aprovacao_id
            WHERE o.campanha_id = ? AND o.revisao_id = ? AND o.fingerprint_sha256 = ?
              AND o.acao = 'aplicar_ajuste' AND o.status = 'incerta'
              AND a.revisao_id = o.revisao_id AND a.fingerprint_sha256 = o.fingerprint_sha256 AND a.acao = o.acao
              AND a.invalidada_em IS NULL LIMIT 1""",
        (camp_id, int(rev["id"]), str(rev["fingerprint_sha256"])),
    ).fetchone() is not None


def operacao_parada(iniciado_em: str | None, agora_ts: float) -> bool:
    inicio = _parse_iso_utc_epoch(iniciado_em)
    return inicio is None or agora_ts - inicio >= OPERACAO_PARADA_SEGUNDOS


def _soltar_operacao_parada(
    cfg: AppConfig, sessao: SessaoAtiva, *, campanha_id: int, clock: Callable[[], float]
) -> None:
    """O processo caiu no meio: encerra a operação como incerta e derruba o ok dela. Não escreve nada na Meta."""
    with connect(cfg.db_path) as conn:
        camp, _, _, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        op = conn.execute("SELECT * FROM anuncios_operacoes WHERE id = ?", (camp["operacao_ativa_id"],)).fetchone()
    if op is None or not operacao_parada(op["iniciado_em"], clock()):
        return
    agora = _iso_from_clock(clock)
    # Antes de "criar_campanha" nada foi pedido à Meta: o rascunho continua sendo só um rascunho.
    so_rascunho = op["acao"] == "publicar_pausada" and op["etapa_atual"] == "validar_campanha"
    motivo = "" if so_rascunho else "A operação parou no meio. Confira o que ficou na Meta."
    try:
        # Se o processo ainda vive e segura a trava, a operação não está parada.
        with _trava_campanha_execucao(cfg.db_path, campanha_id, timeout_segundos=0), connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            solta = conn.execute(
                """UPDATE anuncios_campanhas
                      SET status = ?, operacao_ativa_id = NULL, fence_epoch = fence_epoch + 1,
                          pendente_motivo = ?, atualizado_em = ?
                    WHERE id = ? AND operacao_ativa_id = ?""",
                ("rascunho" if so_rascunho else "pendente_conciliacao", motivo, agora, int(campanha_id), int(op["id"])),
            )
            if solta.rowcount != 1:
                return
            conn.execute(
                "UPDATE anuncios_operacoes SET status = 'incerta', detalhe = 'operacao_interrompida', finalizado_em = ? WHERE id = ?",
                (agora, int(op["id"])),
            )
            _invalidar_aprovacoes_campanha_conn(
                conn, campanha_id=int(campanha_id), agora=agora, motivo="operacao_interrompida",
                operacao_id=int(op["id"]), acoes=("publicar_pausada", "ativar", "retomar"),
            )
            _registrar_auditoria_anuncio(
                conn, evento="operacao_interrompida", usuario_id=sessao.usuario_id, username=sessao.username,
                marca_id=int(marca["id"]), campanha_id=int(campanha_id), revisao_id=int(op["revisao_id"]),
                operacao_id=int(op["id"]), detalhe=f"acao={op['acao']} etapa={op['etapa_atual']}", clock=clock,
            )
    except _TravaCampanhaTimeoutErro:
        return


def encerrar_campanha_interrompida(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> None:
    """Dá por encerrada uma criação que parou no meio. Não apaga nem repete nada: para anunciar, cria-se outra."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Apenas aprovadores podem encerrar uma campanha.")
    with connect(cfg.db_path) as conn:
        camp, rev, _, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        _exigir_usuario_aprovador_escopo_conn(conn, sessao, int(marca["id"]))
        if (
            str(camp["status"]) != "pendente_conciliacao"
            or camp["operacao_ativa_id"] is not None
            or camp["revisao_publicada_id"] is not None
        ):
            raise AnuncioConflitoErro("Só dá para encerrar uma criação que parou no meio.")
        cid, token = str(camp["meta_campaign_id"] or ""), ""
        if cid:
            _, token = _carregar_credencial_escrita_ativa(
                cfg, conn, marca_dona_id=int(camp["marca_dona_id"]), conta_id=str(camp["conta_id"])
            )
    if cid:
        api = _instanciar_meta_ads_api(token, str(camp["conta_id"]), api_factory=api_factory, transport=transport)
        try:
            _validar_readback_pai(
                api.estado("campanha", cid), cid=cid, conta_norm=str(camp["conta_id"]), status_esperado="PAUSED"
            )
        except Exception:  # noqa: BLE001 - qualquer dúvida sobre a pausa impede o encerramento
            raise AnuncioConflitoErro("Não deu para confirmar que ela está pausada na Meta. Pause antes de encerrar.") from None
    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        fim = conn.execute(
            """UPDATE anuncios_campanhas SET status = 'erro', pendente_motivo = '', atualizado_em = ?
                WHERE id = ? AND status = 'pendente_conciliacao' AND operacao_ativa_id IS NULL AND fence_epoch = ?""",
            (agora, int(camp["id"]), int(camp["fence_epoch"])),
        )
        if fim.rowcount != 1:
            raise AnuncioConflitoErro("A campanha mudou enquanto você decidia. Atualize a página.")
        _registrar_auditoria_anuncio(
            conn, evento="criacao_interrompida_encerrada", usuario_id=sessao.usuario_id, username=sessao.username,
            marca_id=int(marca["id"]), campanha_id=int(camp["id"]), revisao_id=int(rev["id"]),
            detalhe=f"campaign={cid or '-'}", clock=clock,
        )


def inspecionar_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    conciliar_se_integro: bool = True,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Inspeciona estado remoto e membros na Meta, registra snapshot e concilia com segurança se íntegro."""
    if not sessao.pode_decidir:
        raise AnuncioAcessoNegadoErro("Só quem aprova pode conferir o anúncio na Meta.")

    _soltar_operacao_parada(cfg, sessao, campanha_id=campanha_id, clock=clock)
    with connect(cfg.db_path) as conn:
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        if not camp["meta_campaign_id"] and str(camp["status"]) == "pendente_conciliacao":
            return {
                "ok": False,
                "divergencias": ["A criação parou antes de a Meta devolver o número da campanha."],
                "status_local": "pendente_conciliacao",
            }
        if not camp["meta_campaign_id"]:
            raise AnuncioMetaErro("Campanha ainda é rascunho local e não existe na Meta.")
        conta_norm = str(camp["conta_id"])
        _, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=int(camp["marca_dona_id"]), conta_id=conta_norm
        )
        fence_epoch_ini = int(camp["fence_epoch"])
        pausa_epoch_ini = int(camp["pausa_epoch"])
        op_ini = camp["operacao_ativa_id"]
        # Compara contra a revisão publicada vigente quando houver, evitando promover revisão não aplicada
        rev_ref = rev
        vars_ref = vars_atuais
        ajuste_incerto = _lista_da_revisao_liberada(cfg, marca, rev) and _ajuste_incerto_aprovado_conn(
            conn, camp_id=int(camp["id"]), rev=rev
        )
        if camp["revisao_publicada_id"] and int(camp["revisao_publicada_id"]) != int(rev["id"]):
            rev_pub_row = conn.execute(
                "SELECT * FROM anuncios_revisoes WHERE id = ? AND campanha_id = ?",
                (int(camp["revisao_publicada_id"]), int(camp["id"])),
            ).fetchone()
            if rev_pub_row:
                rev_ref = dict(rev_pub_row)
                vars_ref = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM anuncios_revisao_variantes WHERE revisao_id = ? ORDER BY ordem ASC, id ASC",
                        (int(rev_ref["id"]),),
                    ).fetchall()
                ]

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    cid = str(camp["meta_campaign_id"])
    asid = str(camp["meta_adset_id"] or "")
    agora = _iso_from_clock(clock)
    camp_id = int(camp["id"])

    if not asid:
        est_camp = api.estado("campanha", cid)
        membros = api.membros(cid)
        snap = {
            "ok": False,
            "divergencias": ["Conjunto de anúncios ainda não checkpointado localmente; conciliação manual necessária."],
            "campanha": est_camp,
            "membros": membros,
        }
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET ultimo_estado_remoto_json = ?, ultimo_estado_em = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id IS NULL AND fence_epoch = ?
                """,
                (_canonical_json(snap), agora, agora, camp_id, fence_epoch_ini),
            )
        return snap

    verif = _verificar_integridade_remota(
        api,
        conta_id=conta_norm,
        meta_campaign_id=cid,
        meta_adset_id=asid,
        revisao=rev_ref,
        variantes=vars_ref,
        exigir_pai_pausado=False,
        exigir_datas_vigentes_clock=None,
    )
    camp_status_rem = str((verif.get("campanha") or {}).get("status") or "").upper()
    ajuste_chegou = False
    if rev_ref is not rev and ajuste_incerto and not verif["ok"] and camp_status_rem == "PAUSED":
        # O ajuste aprovado ficou incerto: se o que está na Meta já é exatamente ele, reconhece em vez de travar.
        verif_ajuste = _verificar_integridade_remota(
            api,
            conta_id=conta_norm,
            meta_campaign_id=cid,
            meta_adset_id=asid,
            revisao=rev,
            variantes=vars_atuais,
            exigir_pai_pausado=True,
            exigir_datas_vigentes_clock=None,
        )
        if verif_ajuste["ok"]:
            verif, rev_ref, vars_ref, ajuste_chegou = verif_ajuste, rev, vars_atuais, True

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        camp_atual = conn.execute(
            "SELECT * FROM anuncios_campanhas WHERE id = ?",
            (camp_id,),
        ).fetchone()
        assert camp_atual is not None
        novo_status = str(camp_atual["status"])
        motivo = str(camp_atual["pendente_motivo"] or "")
        pode_conciliar = (
            op_ini is None
            and camp_atual["operacao_ativa_id"] is None
            and int(camp_atual["fence_epoch"]) == fence_epoch_ini
            and int(camp_atual["pausa_epoch"]) == pausa_epoch_ini
        )
        promover_rev_pub_id = camp_atual["revisao_publicada_id"]

        if pode_conciliar:
            if camp_status_rem == "ACTIVE":
                ultima = conn.execute(
                    """SELECT * FROM anuncios_aprovacoes
                       WHERE campanha_id = ? AND revisao_id = ? AND acao IN ('ativar','retomar')
                         AND consumida_em IS NOT NULL AND invalidada_em IS NULL ORDER BY id DESC LIMIT 1""",
                    (camp_id, int(rev_ref["id"])),
                ).fetchone()
                antes = ultima is not None and _aceite_publico_meta(conn, ultima)
                if antes != verif["publico_complementar_meta"]:
                    verif["ok"] = False
                    verif["divergencias"].append("O público da campanha ativa diverge do aceite de veiculação.")
            elif camp_status_rem == "PAUSED" and verif["ok"]:
                aberta = conn.execute(
                    """SELECT * FROM anuncios_aprovacoes
                       WHERE campanha_id = ? AND acao IN ('ativar','retomar')
                         AND consumida_em IS NULL AND invalidada_em IS NULL ORDER BY id DESC LIMIT 1""",
                    (camp_id,),
                ).fetchone()
                if aberta and _aceite_publico_meta(conn, aberta) != verif["publico_complementar_meta"]:
                    _invalidar_aprovacoes_campanha_conn(
                        conn, campanha_id=camp_id, agora=agora, motivo="publico_meta_alterado",
                        acoes=("ativar", "retomar"),
                    )
            if not verif["ok"]:
                novo_status = "pendente_conciliacao"
                motivo = "Divergência detectada na inspeção remota: " + "; ".join(verif["divergencias"])
            elif conciliar_se_integro:
                if camp_status_rem == "PAUSED":
                    try:
                        _validar_readback_pai(
                            verif.get("campanha"), cid=cid, conta_norm=conta_norm, status_esperado="PAUSED"
                        )
                    except AnuncioIncertoErro as exc_rb:
                        novo_status = "pendente_conciliacao"
                        motivo = str(exc_rb)
                    else:
                        if camp_atual["revisao_publicada_id"] is not None:
                            novo_status = "pausada"
                            motivo = ""
                            if ajuste_chegou:
                                if (
                                    int(camp_atual["revisao_atual_id"]) == int(rev["id"])
                                    and _lista_da_revisao_liberada(cfg, marca, rev)
                                    and _ajuste_incerto_aprovado_conn(conn, camp_id=camp_id, rev=rev)
                                ):
                                    promover_rev_pub_id = int(rev["id"])
                                else:
                                    novo_status = "pendente_conciliacao"
                                    motivo = "O ajuste está na Meta, mas a aprovação dele não vale mais."
                        else:
                            # Só promove revisao_publicada_id se houve operação legítima de publicar_pausada nesta revisão
                            op_pub = conn.execute(
                                """
                                SELECT id FROM anuncios_operacoes
                                 WHERE campanha_id = ? AND revisao_id = ? AND fingerprint_sha256 = ?
                                   AND acao = 'publicar_pausada' AND aprovacao_id IS NOT NULL
                                 ORDER BY id DESC LIMIT 1
                                """,
                                (camp_id, int(rev_ref["id"]), str(rev_ref["fingerprint_sha256"])),
                            ).fetchone()
                            if op_pub:
                                promover_rev_pub_id = int(rev_ref["id"])
                                novo_status = "pausada"
                                motivo = ""
                            else:
                                novo_status = "pendente_conciliacao"
                                motivo = "Estrutura remota PAUSED sem operação de publicação autorizada para esta revisão."
                elif camp_status_rem == "ACTIVE":
                    # Inspeção NUNCA promove estado incerto/pausado para 'ativa' sem recibo efetivo de ativação autorizada!
                    try:
                        _validar_readback_pai(
                            verif.get("campanha"), cid=cid, conta_norm=conta_norm, status_esperado="ACTIVE"
                        )
                    except AnuncioIncertoErro as exc_rb:
                        novo_status = "pendente_conciliacao"
                        motivo = str(exc_rb)
                    else:
                        if (
                            str(camp_atual["status"]) == "ativa"
                            and int(camp_atual["revisao_publicada_id"] or 0) == int(rev_ref["id"])
                        ):
                            novo_status = "ativa"
                            motivo = ""
                        else:
                            novo_status = "pendente_conciliacao"
                            motivo = (
                                "O anúncio está ligado na Meta, sem confirmação aqui. "
                                "Pause para parar o gasto. Para ligar de novo, dê um novo ok."
                            )
                else:
                    novo_status = "pendente_conciliacao"
                    motivo = f"Estado remoto inesperado da campanha pai: '{camp_status_rem or 'vazio'}'."

            conn.execute(
                """
                UPDATE anuncios_campanhas
                   SET status = ?, pendente_motivo = ?, revisao_publicada_id = ?,
                       ultimo_estado_remoto_json = ?, ultimo_estado_em = ?, atualizado_em = ?
                 WHERE id = ? AND operacao_ativa_id IS NULL AND fence_epoch = ? AND pausa_epoch = ?
                """,
                (
                    novo_status,
                    motivo[:360],
                    promover_rev_pub_id,
                    _canonical_json(verif),
                    agora,
                    agora,
                    camp_id,
                    fence_epoch_ini,
                    pausa_epoch_ini,
                ),
            )
        _registrar_auditoria_anuncio(
            conn,
            evento="campanha_inspecionada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca["id"]),
            campanha_id=camp_id,
            revisao_id=int(rev_ref["id"]),
            detalhe=f"campaign={cid} ok={verif['ok']} remoto={camp_status_rem} local={novo_status} conciliado={pode_conciliar}",
            segredos=(token,),
            clock=clock,
        )

    return {**verif, "status_local": novo_status, "inspecionado_em": agora}


def consultar_insights_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    inicio: str | None = None,
    fim: str | None = None,
    api_factory: Callable[..., Any] | None = None,
    transport: Any = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Consulta insights por anúncio via `api.insights(campanha_id, inicio, fim)`, calcula CPA e persiste snapshot."""
    if not sessao.pode_editar:
        raise AnuncioAcessoNegadoErro("Seu acesso é só de leitura. Peça a quem edita para atualizar os números.")
    with connect(cfg.db_path) as conn:
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        if not camp["meta_campaign_id"]:
            raise AnuncioMetaErro("Campanha ainda não foi publicada na Meta.")
        conta_norm = str(camp["conta_id"])
        _, token = _carregar_credencial_escrita_ativa(
            cfg, conn, marca_dona_id=int(camp["marca_dona_id"]), conta_id=conta_norm
        )

    hoje = _now_utc(clock).date()
    ini_d = (inicio or str(rev["inicio_iso"])[:10] or (hoje - dt.timedelta(days=7)).isoformat()).strip()[:10]
    fim_d = (fim or min(str(rev["fim_iso"])[:10], hoje.isoformat())).strip()[:10]
    try:
        d_ini = dt.date.fromisoformat(ini_d)
        d_fim = dt.date.fromisoformat(fim_d)
    except ValueError as exc:
        raise AnuncioMetaErro("Datas de consulta de insights inválidas (use AAAA-MM-DD).") from exc
    if d_fim < d_ini:
        d_fim = d_ini
        fim_d = d_fim.isoformat()

    api = _instanciar_meta_ads_api(token, conta_norm, api_factory=api_factory, transport=transport)
    cid = str(camp["meta_campaign_id"])
    try:
        linhas_raw = api.insights(cid, ini_d, fim_d)
    except Exception as exc:
        raise AnuncioMetaErro(sanitizar_detalhe_anuncio(str(exc), segredos=(token,))) from None

    nomes_por_ad = {str(v["meta_ad_id"]): str(v["nome"]) for v in vars_atuais if v.get("meta_ad_id")}
    por_anuncio: list[dict[str, Any]] = []
    tot_gasto_c = 0
    tot_imp = 0
    tot_cli = 0
    tot_conv = 0.0

    for item in (linhas_raw or []):
        if not isinstance(item, dict):
            continue
        ad_id = str(item.get("ad_id") or item.get("anuncio_id") or "").strip()
        ad_nome = str(item.get("ad_name") or item.get("anuncio_nome") or nomes_por_ad.get(ad_id) or ad_id or "Anúncio")
        if "gasto_centavos" in item and item["gasto_centavos"] is not None:
            gasto_c = int(item["gasto_centavos"])
        else:
            raw_sp = item.get("spend") if "spend" in item else item.get("gasto", 0)
            try:
                gasto_c = int((Decimal(str(raw_sp or 0)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
            except InvalidOperation:
                gasto_c = 0
        imp = int(float(item.get("impressions") if "impressions" in item else item.get("impressoes", 0) or 0))
        cli = int(
            float(
                item.get("inline_link_clicks")
                if "inline_link_clicks" in item
                else (item.get("clicks") if "clicks" in item else item.get("cliques", 0) or 0)
            )
        )
        conv = float(item.get("conversoes") if "conversoes" in item else item.get("conversions", 0) or 0)
        if conv == 0.0 and isinstance(item.get("actions"), list):
            for act in item["actions"]:
                if isinstance(act, dict) and str(act.get("action_type") or "") in (
                    "purchase", "offsite_conversion.fb_pixel_purchase",
                    "lead", "offsite_conversion.fb_pixel_lead",
                    "mobile_app_install", "app_install", "complete_registration",
                ):
                    conv += float(act.get("value") or 0)
        gasto_r = round(gasto_c / 100.0, 2)
        ctr_pct = round((cli / imp) * 100.0, 2) if imp > 0 else 0.0
        cpa_r = round(gasto_r / conv, 2) if conv > 0 else None
        tot_gasto_c += gasto_c
        tot_imp += imp
        tot_cli += cli
        tot_conv += conv
        por_anuncio.append(
            {
                "ad_id": ad_id,
                "ad_nome": ad_nome,
                "gasto_centavos": gasto_c,
                "gasto_reais": gasto_r,
                "impressoes": imp,
                "cliques": cli,
                "ctr_pct": ctr_pct,
                "conversoes": round(conv, 2),
                "cpa_reais": cpa_r,
            }
        )

    tot_gasto_r = round(tot_gasto_c / 100.0, 2)
    resumo = {
        "gasto_centavos": tot_gasto_c,
        "gasto_reais": tot_gasto_r,
        "impressoes": tot_imp,
        "cliques": tot_cli,
        "ctr_pct": round((tot_cli / tot_imp) * 100.0, 2) if tot_imp > 0 else 0.0,
        "conversoes": round(tot_conv, 2),
        "cpa_reais": round(tot_gasto_r / tot_conv, 2) if tot_conv > 0 else None,
    }
    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute(
            """
            INSERT INTO anuncios_insights_snapshots (
                campanha_id, inicio, fim, resumo_json, por_anuncio_json,
                coletado_por_username, coletado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(camp["id"]),
                ini_d,
                fim_d,
                _canonical_json(resumo),
                _canonical_json(por_anuncio),
                sessao.username,
                agora,
            ),
        )
        _registrar_auditoria_anuncio(
            conn,
            evento="insights_atualizados",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=int(marca["id"]),
            campanha_id=int(camp["id"]),
            revisao_id=int(rev["id"]),
            detalhe=f"campaign={cid} janela={ini_d}..{fim_d} anuncios={len(por_anuncio)}",
            segredos=(token,),
            clock=clock,
        )

    return {
        "ok": True,
        "inicio": ini_d,
        "fim": fim_d,
        "resumo": resumo,
        "por_anuncio": por_anuncio,
        "coletado_em": agora,
    }


# --- Consultas de painel e detalhe (estritamente isoladas por marca/escopo) ---


def consultar_painel_anuncios(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    marcas_aut = listar_marcas_usuario(cfg.db_path, sessao.usuario_id)
    if not marcas_aut:
        return {
            "marca": None,
            "marcas": [],
            "config_escrita": None,
            "campanhas": [],
            "externas_somente_leitura": [],
            "objetivos_catalogo": OBJETIVOS_CATALOGO,
            "publicos_catalogo": {},
            "objetivos_nao_suportados": OBJETIVOS_NAO_SUPORTADOS_LISTA,
            "ctas_suportados": CTAS_SUPORTADOS,
            "eventos_rotulos": EVENTOS_ROTULOS,
            "status_rotulos": STATUS_CAMPANHA_ROTULOS,
        }

    if marca_slug:
        marca = next((m for m in marcas_aut if m["slug"] == marca_slug.strip().lower()), None)
        if not marca:
            raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    else:
        marca = marcas_aut[0]

    marca_id = int(marca["id"])
    config_escrita = obter_configuracao_escrita_publica(cfg, sessao, marca_slug=str(marca["slug"]))

    with connect(cfg.db_path) as conn:
        rows_c = conn.execute(
            """
            SELECT c.*,
                   r.numero AS revisao_numero,
                   r.fingerprint_sha256,
                   r.objetivo,
                   r.orcamento_centavos,
                   r.inicio_iso,
                   r.fim_iso,
                   r.variantes_count,
                   r.pagina_id,
                   p.pagina_nome
              FROM anuncios_campanhas c
              JOIN anuncios_revisoes r ON r.id = c.revisao_atual_id
              LEFT JOIN meta_ads_paginas_produto p ON p.id = c.pagina_vinculo_id
             WHERE c.marca_id = ?
             ORDER BY c.atualizado_em DESC, c.id DESC
            """,
            (marca_id,),
        ).fetchall()

        campanhas_out: list[dict[str, Any]] = []
        meta_ids_gerenciados: set[str] = set()
        for r in rows_c:
            d = dict(r)
            if d.get("meta_campaign_id"):
                meta_ids_gerenciados.add(normalizar_campanha_id_midia(str(d["meta_campaign_id"])))
            d["orcamento_reais"] = round(int(d["orcamento_centavos"]) / 100.0, 2)
            d["status_rotulo"] = STATUS_CAMPANHA_ROTULOS.get(str(d["status"]), str(d["status"]))
            d["objetivo_rotulo"] = OBJETIVOS_CATALOGO.get(str(d["objetivo"]), {}).get("rotulo", str(d["objetivo"]))
            d["ajuste_pendente"] = bool(
                d.get("meta_campaign_id") and int(d.get("revisao_publicada_id") or 0) != int(d["revisao_atual_id"])
            )
            # Não expor conta_id central para usuários sem acesso à marca dona
            if not config_escrita["eh_dona_conta_central"]:
                d = _projetar_para_produto(d, str(d.get("conta_id") or ""))
            campanhas_out.append(d)

        # Campanhas Meta externas (somente leitura) já atribuídas a esta marca no módulo de Tráfego
        hoje = _now_utc(clock).date()
        inicio_30 = (hoje - dt.timedelta(days=30)).isoformat()
        fim_30 = hoje.isoformat()
        from app.atribuicao_midia import consultar_midia_efetiva_marca

        linhas_midia = consultar_midia_efetiva_marca(
            cfg.db_path,
            marca_id=marca_id,
            inicio=inicio_30,
            fim=fim_30,
            plataforma="meta_ads",
            visao_midia="produto",
        )
        externas_map: dict[str, dict[str, Any]] = {}
        for ln in linhas_midia:
            cid_norm = str(ln.get("campanha_id_norm") or "")
            if cid_norm and cid_norm in meta_ids_gerenciados:
                continue
            slot = externas_map.setdefault(
                cid_norm or str(ln.get("campanha_nome") or ""),
                {
                    "campanha_id": cid_norm,
                    "campanha_nome": str(ln.get("campanha_nome") or cid_norm),
                    "investimento_centavos": 0,
                    "conversoes": 0.0,
                    "cliques": 0,
                },
            )
            slot["investimento_centavos"] += int(ln.get("investimento_centavos") or 0)
            slot["conversoes"] += float(ln.get("conversoes") or 0.0)
            slot["cliques"] += int(ln.get("cliques") or 0)

        externas_out = [
            {
                **v,
                "investimento_reais": round(v["investimento_centavos"] / 100.0, 2),
                "editavel": False,
            }
            for v in sorted(externas_map.values(), key=lambda x: -x["investimento_centavos"])
        ]

    # Sugestões padrão de início/fim no fuso da marca (amanhã 09:00 -> +7 dias 23:59)
    try:
        tz = ZoneInfo(str(marca.get("fuso_horario") or "America/Sao_Paulo"))
    except ZoneInfoNotFoundError:
        tz = dt.timezone(dt.timedelta(hours=-3))
    agora_local = _now_utc(clock).astimezone(tz)
    amanha = (agora_local + dt.timedelta(days=1)).date()
    fim_sug = amanha + dt.timedelta(days=7)

    return {
        "marca": dict(marca),
        "publicos_catalogo": catalogo_da_marca(cfg.config_dir, str(marca["slug"])),
        "marcas": [dict(m) for m in marcas_aut],
        "config_escrita": config_escrita,
        "campanhas": campanhas_out,
        "externas_somente_leitura": externas_out,
        "total_campanhas": len(campanhas_out),
        "ativas_count": sum(1 for c in campanhas_out if c["status"] == "ativa"),
        "pausadas_count": sum(1 for c in campanhas_out if c["status"] == "pausada"),
        "rascunhos_count": sum(1 for c in campanhas_out if c["status"] == "rascunho"),
        "pendentes_count": sum(1 for c in campanhas_out if c["status"] == "pendente_conciliacao"),
        "inicio_padrao_local": f"{amanha.isoformat()}T09:00",
        "fim_padrao_local": f"{fim_sug.isoformat()}T23:59",
        "objetivos_catalogo": OBJETIVOS_CATALOGO,
        "objetivos_nao_suportados": OBJETIVOS_NAO_SUPORTADOS_LISTA,
        "ctas_suportados": CTAS_SUPORTADOS,
        "eventos_rotulos": EVENTOS_ROTULOS,
        "status_rotulos": STATUS_CAMPANHA_ROTULOS,
    }


def obter_detalhe_campanha(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    campanha_id: int,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    with connect(cfg.db_path) as conn:
        camp, rev, vars_atuais, marca = _carregar_campanha_e_revisao_conn(conn, sessao, campanha_id)
        revisoes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, numero, fingerprint_sha256, nome, objetivo, orcamento_centavos,
                       inicio_iso, fim_iso, variantes_count, criado_por_username, criado_em
                  FROM anuncios_revisoes
                 WHERE campanha_id = ?
                 ORDER BY numero DESC
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        aprovacoes_vigentes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM anuncios_aprovacoes
                 WHERE campanha_id = ? AND revisao_id = ?
                   AND consumida_em IS NULL AND invalidada_em IS NULL
                   AND pausa_epoch = ?
                 ORDER BY id DESC
                """,
                (int(camp["id"]), int(rev["id"]), int(camp.get("pausa_epoch") or 0)),
            ).fetchall()
            if not ok_de_anuncio_caiu(cfg, conn, r, clock())
        ]
        aprovacoes_historico = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM anuncios_aprovacoes
                 WHERE campanha_id = ?
                 ORDER BY id DESC LIMIT 20
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        operacoes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM anuncios_operacoes
                 WHERE campanha_id = ?
                 ORDER BY id DESC LIMIT 20
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        auditoria = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM anuncios_auditoria
                 WHERE campanha_id = ?
                 ORDER BY id DESC LIMIT 30
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        snap_ins = conn.execute(
            """
            SELECT * FROM anuncios_insights_snapshots
             WHERE campanha_id = ?
             ORDER BY id DESC LIMIT 1
            """,
            (int(camp["id"]),),
        ).fetchone()
        pag_row = (
            conn.execute(
                "SELECT * FROM meta_ads_paginas_produto WHERE id = ?",
                (int(camp["pagina_vinculo_id"]),),
            ).fetchone()
            if camp["pagina_vinculo_id"]
            else None
        )

    config_escrita = obter_configuracao_escrita_publica(cfg, sessao, marca_slug=str(marca["slug"]))
    aprov_por_acao = {str(a["acao"]): a for a in aprovacoes_vigentes}
    ajuste_pendente = bool(
        camp["meta_campaign_id"] and int(camp["revisao_publicada_id"] or 0) != int(rev["id"])
    )
    ts_fim = _parse_iso_utc_epoch(str(rev["fim_iso"]))
    periodo_vencido = bool(ts_fim is not None and ts_fim <= int(clock()))

    ultimo_estado = {}
    try:
        ultimo_estado = json.loads(camp.get("ultimo_estado_remoto_json") or "{}")
    except ValueError:
        ultimo_estado = {}

    insights_ultimo = None
    if snap_ins:
        insights_ultimo = {
            "inicio": str(snap_ins["inicio"]),
            "fim": str(snap_ins["fim"]),
            "resumo": json.loads(snap_ins["resumo_json"] or "{}"),
            "por_anuncio": json.loads(snap_ins["por_anuncio_json"] or "[]"),
            "coletado_por_username": str(snap_ins["coletado_por_username"]),
            "coletado_em": str(snap_ins["coletado_em"]),
        }

    # Formatar campos locais para <input type="datetime-local">
    def _to_dt_local(iso_s: str) -> str:
        try:
            tz = ZoneInfo(str(marca.get("fuso_horario") or "America/Sao_Paulo"))
        except ZoneInfoNotFoundError:
            tz = dt.timezone(dt.timedelta(hours=-3))
        ep = _parse_iso_utc_epoch(iso_s)
        if ep is None:
            return iso_s[:16]
        return dt.datetime.fromtimestamp(ep, tz=tz).strftime("%Y-%m-%dT%H:%M")

    # Esconde conta_id bruto para usuários sem escopo na marca dona (mantendo referência criptográfica na aprovação)
    conta_real_val = str(camp.get("conta_id") or "")
    conta_ref = _conta_ref_hash(conta_real_val, int(marca["id"])) if conta_real_val else ""
    camp_vis = dict(camp)
    rev_vis = dict(rev)
    pag_vis = dict(pag_row) if pag_row else None
    if not config_escrita["eh_dona_conta_central"]:
        camp_vis["conta_id"] = ""
        camp_vis["conta_id_exibicao"] = "Conta central autorizada" if conta_real_val else "Não vinculada"
        rev_vis["conta_id"] = ""
        if pag_vis is not None:
            pag_vis["conta_id"] = ""
        for ap in aprovacoes_historico:
            ap["conta_id"] = ""
        for ap in aprovacoes_vigentes:
            ap["conta_id"] = ""
        for au in auditoria:
            au["detalhe"] = _mascarar_conta_em_texto(str(au.get("detalhe") or ""), conta_real_val)
        for op in operacoes:
            op["detalhe"] = _mascarar_conta_em_texto(str(op.get("detalhe") or ""), conta_real_val)
        ultimo_estado = ocultar_listas_alheias(ultimo_estado, cfg.config_dir, str(marca["slug"]))
        if isinstance(ultimo_estado, dict):
            for k_obj in ("campanha", "conjunto"):
                if isinstance(ultimo_estado.get(k_obj), dict):
                    ultimo_estado[k_obj] = {k: v for k, v in ultimo_estado[k_obj].items() if k != "account_id"}
            if isinstance(ultimo_estado.get("anuncios"), list):
                ultimo_estado["anuncios"] = [
                    {k: v for k, v in a.items() if k != "account_id"} if isinstance(a, dict) else a
                    for a in ultimo_estado["anuncios"]
                ]
    else:
        camp_vis["conta_id_exibicao"] = conta_real_val or "Não vinculada"
    camp_vis["conta_ref_hash"] = conta_ref
    camp_vis["status_rotulo"] = STATUS_CAMPANHA_ROTULOS.get(str(camp["status"]), str(camp["status"]))

    rev_vis["orcamento_reais"] = round(int(rev["orcamento_centavos"]) / 100.0, 2)
    rev_vis["paises"] = json.loads(rev["paises_json"] or '["BR"]')
    rev_vis["inicio_local_input"] = _to_dt_local(str(rev["inicio_iso"]))
    rev_vis["fim_local_input"] = _to_dt_local(str(rev["fim_iso"]))
    rev_vis["publico_detalhado"] = _publico_da_revisao(rev)
    rev_vis["objetivo_rotulo"] = OBJETIVOS_CATALOGO.get(str(rev["objetivo"]), {}).get("rotulo", str(rev["objetivo"]))

    saida = {
        "marca": marca,
        "campanha": camp_vis,
        "revisao": rev_vis,
        "variantes": vars_atuais,
        "revisoes": revisoes,
        "pagina_vinculada": pag_vis,
        "config_escrita": config_escrita,
        "aprov_por_acao": aprov_por_acao,
        "aprovacoes_historico": aprovacoes_historico,
        "operacoes": operacoes,
        "auditoria": auditoria,
        "ultimo_estado_remoto": ultimo_estado,
        "insights": insights_ultimo,
        "ajuste_pendente": ajuste_pendente,
        "periodo_vencido": periodo_vencido,
        "pode_editar_rascunho": bool(sessao.pode_editar and camp["status"] == "rascunho" and not camp["meta_campaign_id"]),
        "pode_editar_ajuste": bool(sessao.pode_editar and camp["status"] == "pausada" and camp["meta_campaign_id"]),
        "pode_autorizar_verba": alcada_ativa(cfg.config_dir, sessao, "autorizar_verba"),
        "botoes_trocados": BOTOES_TROCADOS_ACEITOS,
        "pode_aceitar_botao": bool(
            sessao.pode_decidir
            and alcada_ativa(cfg.config_dir, sessao, "autorizar_verba")
            and camp["status"] == "pendente_conciliacao"
            and "Criativo remoto do anúncio" in str(camp["pendente_motivo"] or "")
        ),
        "pode_encerrar": bool(
            sessao.pode_decidir and camp["status"] == "pendente_conciliacao" and not camp["revisao_publicada_id"]
        ),
        "operacao_parada": bool(
            camp["operacao_ativa_id"]
            and any(
                o["id"] == camp["operacao_ativa_id"] and operacao_parada(o["iniciado_em"], clock()) for o in operacoes
            )
        ),
        "pode_pausar": bool(
            sessao.pode_decidir
            and camp["meta_campaign_id"]
            and config_escrita["gateway_escrita_ativo"]
            and camp["status"] in ("ativa", "pendente_conciliacao", "ativando", "erro")
        ),
        "objetivos_catalogo": OBJETIVOS_CATALOGO,
        "objetivos_nao_suportados": OBJETIVOS_NAO_SUPORTADOS_LISTA,
        "publicos_catalogo": catalogo_da_marca(cfg.config_dir, str(marca["slug"])),
        "ctas_suportados": CTAS_SUPORTADOS,
        "eventos_rotulos": EVENTOS_ROTULOS,
        "acoes_aprovacao_rotulos": ACOES_APROVACAO_ROTULOS,
        "status_rotulos": STATUS_CAMPANHA_ROTULOS,
    }
    return saida if config_escrita["eh_dona_conta_central"] else _projetar_para_produto(saida, conta_real_val)
