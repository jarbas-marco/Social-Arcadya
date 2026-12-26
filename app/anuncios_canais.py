"""Camada de domínio e governança para operação de Google Ads e TikTok Ads.

Princípios arquiteturais e de segurança:
- Uma conta central por provedor (`google_ads`, `tiktok_ads`), gerida apenas na marca
  dona por `aprovador` com alçada dedicada `administrar_conta` (`alcadas-ads-canais.json`).
- Credencial operacional estritamente separada do conector de leitura
  (`conectores_integracao`), cifrada com AES-256-GCM e AAD vinculado a
  `(provedor, marca_dona_id, conta_id)`. Sem fallback/downgrade silencioso para a
  credencial de leitura e sem conflito com Meta Ads.
- Separação de funções: credencial técnica / `administrar_conta` não autoriza gasto;
  aprovação de revisão+teto+período, publicação pausada e ativação exigem alçada
  `autorizar_verba` no provedor e na conta habilitada.
- Adaptadores importados sob demanda (lazy):
  - `app.google_ads_operacao.GoogleAdsOperacao(credencial: dict, conta_id: str)`
  - `app.tiktok_ads_operacao.TikTokAdsOperacao(credencial: dict, conta_id: str)`
- Retorno fail-closed: só aceita `dict` com `ok is True` (booleano); exige `id` string
  não vazio na criação e nas operações de status; nunca substitui `id` ou `recibo` por
  entrada do navegador.
- Publicação bloqueada sem prova nativa (`verificar_conta()` + `validar(spec)` na
  revisão/credencial atual) e sem retries cegos para operação incerta.
- Formato único honesto por rede, 100% em campos humanos nomeados (sem JSON técnico):
  - Google Ads: `search_responsiva` (Google Search responsiva)
  - TikTok Ads: `trafego_video_existente` (TikTok tráfego com vídeo existente)
- Privacidade por marca: produtos não donos nunca recebem `conta_id`, credenciais ou
  campanhas/métricas de outras marcas.
- Atribuição automática por ID nativo em `trafego_campanha_atribuicoes`, sem duplicar
  despesas entre marcas no Tráfego e nos relatórios.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import hmac
import importlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Mapping
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.ads_canais_alcada import (
    alcada_canal_ativa,
    alcada_pausar_emergencia_ativa,
    conta_canal_habilitada,
    conta_canal_valida,
    listar_contas_canal_habilitadas,
    normalizar_conta_canal,
)
from app.atribuicao_midia import (
    consultar_midia_efetiva_marca,
    eh_linha_sentinela_sem_veiculacao,
    identificavel_midia,
    normalizar_campanha_id_midia,
    normalizar_conta_id_midia,
)
from app.auth import SessaoAtiva, listar_marcas_usuario
from app.autorizacao import ok_de_anuncio_caiu
from app.config import AppConfig, ConfigErro
from app.cripto import CriptoErro, cifrar_segredo, decifrar_segredo
from app.db import connect
from app.marcas import obter_marca_por_slug

# --- Constantes e catálogo dos canais ---

MIN_TETO_CENTAVOS = 500          # R$ 5,00 mínimo
MAX_TETO_CENTAVOS = 50_000_000   # R$ 500.000,00 trava contra erro de digitação
MIN_DURACAO_SEGUNDOS = 3600      # 1 hora mínima
MIN_CPC_CENTAVOS = 10            # R$ 0,10 mínimo quando CPC manual informado

CANAIS_CATALOGO: dict[str, dict[str, Any]] = {
    "google_ads": {
        "provedor": "google_ads",
        "slug_rota": "google",
        "rotulo": "Google Ads",
        "titulo_pagina": "Google Ads",
        "modulo_adaptador": "app.google_ads_operacao",
        "classe_adaptador": "GoogleAdsOperacao",
        "formato_unico": "search_responsiva",
        "formato_rotulo": "Google Search responsiva",
        "formato_descricao": "Campanha única na Rede de Pesquisa com títulos/descrições responsivos, palavras-chave e teto total em BRL.",
        "placeholder_conta": "123-456-7890",
        "nao_suportados": (
            "Performance Max (PMax), Display, YouTube/Demanda e Shopping",
            "Extensões/sitelinks avançados ou feed de catálogo",
            "Orçamento diário sem data de término obrigatória",
            "Edição remota direta de campanha já publicada (exige pausa e nova revisão/campanha)",
        ),
    },
    "tiktok_ads": {
        "provedor": "tiktok_ads",
        "slug_rota": "tiktok",
        "rotulo": "TikTok Ads",
        "titulo_pagina": "TikTok Ads",
        "modulo_adaptador": "app.tiktok_ads_operacao",
        "classe_adaptador": "TikTokAdsOperacao",
        "formato_unico": "trafego_video_existente",
        "formato_rotulo": "TikTok tráfego com vídeo existente",
        "formato_descricao": "Campanha única de tráfego para site usando um vídeo já existente na conta TikTok Ads e teto total em BRL.",
        "placeholder_conta": "7123456789012345678",
        "nao_suportados": (
            "Upload binário de vídeo novo por esta tela (use um ID de vídeo já existente na conta)",
            "Conversões via Pixel, Catálogo/Shop, Leads nativos ou Instalações de app",
            "Orçamento diário sem data de término obrigatória",
            "Edição remota direta de campanha já publicada (exige pausa e nova revisão/campanha)",
        ),
    },
}

SLUG_PARA_PROVEDOR: dict[str, str] = {
    "google": "google_ads",
    "google_ads": "google_ads",
    "tiktok": "tiktok_ads",
    "tiktok_ads": "tiktok_ads",
}

GOOGLE_CORRESPONDENCIAS: dict[str, str] = {
    "frase": "Correspondência de frase",
    "exata": "Correspondência exata",
    "ampla": "Correspondência ampla",
}

GOOGLE_ESTRATEGIAS: dict[str, str] = {
    "maximizar_cliques": "Maximizar cliques (com teto de campanha)",
    "cpc_manual": "CPC manual (com limite máximo por clique)",
}

IDIOMAS_SUPORTADOS: dict[str, str] = {
    "pt": "Português",
    "en": "Inglês",
    "es": "Espanhol",
}

TIKTOK_IDENTIDADES: dict[str, str] = {
    "conta_tiktok": "Perfil TikTok vinculado",
    "bc_auth_tt": "Perfil autorizado pelo Business Center",
    "spark_ad": "Identidade autorizada para Spark Ads",
}

TIKTOK_CTAS: dict[str, str] = {
    "LEARN_MORE": "Saiba mais",
    "SHOP_NOW": "Comprar agora",
    "SIGN_UP": "Cadastre-se",
    "DOWNLOAD": "Baixar",
    "CONTACT_US": "Fale conosco",
    "APPLY_NOW": "Inscrever-se",
}

TIKTOK_FAIXAS_ETARIAS: dict[str, str] = {
    "todas_18_mais": "Adultos (18+)",
    "18_24": "18 a 24 anos",
    "25_34": "25 a 34 anos",
    "35_44": "35 a 44 anos",
    "45_54": "45 a 54 anos",
    "55_mais": "55+ anos",
}

STATUS_CAMPANHA_CANAL_ROTULOS: dict[str, str] = {
    "rascunho": "Rascunho",
    "publicando": "Publicando pausada",
    "pausada": "Pausada no provedor",
    "ativando": "Ativando no provedor",
    "ativa": "Ativa no provedor",
    "pausando": "Pausando no provedor",
    "pendente_conciliacao": "Precisa de você",
    "erro": "Erro na última tentativa",
}

ACOES_APROVACAO_CANAL_ROTULOS: dict[str, str] = {
    "publicar_pausada": "Publicar campanha pausada",
    "ativar": "Ativar veiculação com teto",
    "retomar": "Retomar veiculação com teto",
}

_PAIS_RE = re.compile(r"^[A-Z]{2}$")
_CAMINHO_EXIBICAO_RE = re.compile(r"^[A-Za-z0-9À-ÿ_-]{1,15}$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,128}$")
_IDENTIDADE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_ID_NATIVO_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")
# EAA e IGA só em maiúsculas: um SHA-256 com "eaa" no meio não é token e não pode ser cortado do recibo.
_SECRET_REDACT_RE = re.compile(
    r"(?:Bearer\s+\S+|(?-i:EAA|IGA)[A-Za-z0-9._|-]{8,}|ya29\.[A-Za-z0-9._-]+|"
    r"1//[A-Za-z0-9._-]+|AIza[A-Za-z0-9_-]{15,}|-----BEGIN[^-]+-----|"
    r"access_token=[^&\s]+|refresh_token=[^&\s]+|client_secret=[^&\s]+|"
    r"developer[_-]token[:=\s]+\S+|app[_-]?secret[:=\s]+\S+)",
    re.IGNORECASE,
)
_CHAVES_SENSIVEIS = frozenset({
    "access_token",
    "refresh_token",
    "client_secret",
    "developer_token",
    "secret",
    "app_secret",
    "authorization",
    "password",
    "senha",
    "token",
    "cookie",
    "credencial",
    "credenciais",
    "credentials",
    "api_key",
    "private_key",
})
_STATUS_REMOTOS_PAUSADOS = frozenset({"PAUSED", "PAUSADA", "DISABLE", "DISABLED", "CAMPAIGN_STATUS_DISABLE", "ENABLE_PAUSED"})
STATUS_REMOTOS_ATIVOS = frozenset({"ACTIVE", "ENABLED", "ENABLE", "ATIVA", "CAMPAIGN_STATUS_ENABLE"})
_STATUS_PAI_VALIDOS_POR_PROVEDOR: dict[str, frozenset[str]] = {
    "google_ads": frozenset({"PAUSED", "ENABLED"}),
    "tiktok_ads": frozenset({"DISABLE", "ENABLE"}),
}
_STATUS_PAI_PAUSADO_POR_PROVEDOR: dict[str, str] = {
    "google_ads": "PAUSED",
    "tiktok_ads": "DISABLE",
}

_LOCK_TIMEOUT_SEGUNDOS = 30.0
_LOCK_POLL_SEGUNDOS = 0.01


# --- Exceções do domínio ---


class CanalAdsErro(ValueError):
    """Erro de validação ou operação de Google/TikTok Ads (HTTP 400)."""


class CanalAdsAcessoNegadoErro(PermissionError):
    """Usuário sem alçada, papel ou escopo de marca/identidade (HTTP 403)."""


class CanalAdsNaoEncontradoErro(LookupError):
    """Campanha, marca ou recurso não encontrado ou fora do escopo (HTTP 404)."""


class CanalAdsConflitoErro(CanalAdsErro):
    """Conflito de estado, revisão desatualizada, falta de prova nativa ou trava (HTTP 409)."""


class CanalAdsIncertoErro(CanalAdsConflitoErro):
    """Resultado incerto ou divergente em mutação remota; bloqueia retry até conciliação (HTTP 409)."""


# --- Helpers gerais, sanitização, AAD e travas ---


def normalizar_provedor_canal(canal: str | None) -> str:
    chave = (canal or "").strip().lower()
    prov = SLUG_PARA_PROVEDOR.get(chave)
    if not prov:
        raise CanalAdsNaoEncontradoErro(f"Canal de anúncios inválido: '{canal}'.")
    return prov


def info_canal(canal: str) -> dict[str, Any]:
    return CANAIS_CATALOGO[normalizar_provedor_canal(canal)]


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sanitizar_texto_canal(msg: str | None, *, segredos: tuple[str, ...] = ()) -> str:
    texto = str(msg or "")
    for seg in segredos:
        if seg and len(seg) >= 6:
            texto = texto.replace(seg, "[CREDENTIAL_REDACTED]")
    limpo = _SECRET_REDACT_RE.sub("[CREDENTIAL_REDACTED]", texto)
    limpo = re.sub(r"\s+", " ", limpo).strip()
    return limpo[:360] or "Falha operacional ao comunicar com o provedor."


def _sanitizar_estrutura(val: Any, *, segredos: tuple[str, ...] = (), profundidade: int = 0) -> Any:
    if profundidade > 6:
        return "[TRUNCATED]"
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            k_str = str(k)[:80]
            if k_str.strip().lower() in _CHAVES_SENSIVEIS:
                continue
            out[k_str] = _sanitizar_estrutura(v, segredos=segredos, profundidade=profundidade + 1)
        return out
    if isinstance(val, (list, tuple)):
        return [_sanitizar_estrutura(x, segredos=segredos, profundidade=profundidade + 1) for x in val[:60]]
    if isinstance(val, bool) or val is None or isinstance(val, (int, float)):
        return val
    return "" if val == "" else sanitizar_texto_canal(str(val), segredos=segredos)


def _extrair_segredos_credencial(cred: dict[str, Any]) -> tuple[str, ...]:
    vals: list[str] = []
    for k in ("client_secret", "refresh_token", "developer_token", "access_token", "secret"):
        v = str(cred.get(k) or "").strip()
        if len(v) >= 6:
            vals.append(v)
    return tuple(vals)


def _resolver_chave_tokens(cfg: AppConfig) -> bytes:
    try:
        return cfg.resolve_token_enc_key()
    except ConfigErro as exc:
        raise CanalAdsErro(
            "Chave de criptografia de tokens ausente; execute 'python -m app.cli garantir-chave-tokens'."
        ) from exc


def _aad_credencial_canal(provedor: str, marca_dona_id: int, conta_id: str) -> bytes:
    prov = normalizar_provedor_canal(provedor)
    conta_norm = normalizar_conta_canal(prov, conta_id)
    if not conta_canal_valida(prov, conta_norm):
        raise CanalAdsErro("ID da conta inválido para AAD.")
    return (
        f"social-arcadya:v1:ads-canal-escrita:provedor:{prov}:marca:{int(marca_dona_id)}:conta:{conta_norm}"
    ).encode("utf-8")


def _aad_conector_leitura(conector_id: int, marca_id: int, provedor: str) -> bytes:
    return f"social-arcadya:v1:conector:{int(conector_id)}:marca:{int(marca_id)}:provedor:{provedor}".encode("utf-8")


def _conta_ref_hash(cfg: AppConfig, provedor: str, conta_id: str) -> str:
    if not conta_id:
        return ""
    try:
        chave = cfg.resolve_token_enc_key()
    except ConfigErro:
        chave = b"social-arcadya-ref-fallback-key!"
    return hmac.digest(
        chave,
        f"social-arcadya:v1:ads-canal-ref:{provedor}:{conta_id}".encode("utf-8"),
        "sha256",
    ).hex()[:24]


@contextmanager
def _trava_campanha_canal(
    db_path: Path,
    provedor: str,
    campanha_id: int,
    *,
    timeout_segundos: float | None = None,
) -> Iterator[None]:
    timeout = _LOCK_TIMEOUT_SEGUNDOS if timeout_segundos is None else float(timeout_segundos)
    lock_dir = Path(db_path).resolve().parent / ".anuncios_canais_locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(lock_dir, 0o700)
    except OSError:
        pass
    lock_path = lock_dir / f"{provedor}-campanha-{int(campanha_id)}.lock"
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
                    raise CanalAdsConflitoErro(
                        "Outra operação crítica ainda detém a trava exclusiva desta campanha."
                    ) from None
                time.sleep(_LOCK_POLL_SEGUNDOS)
        yield
    finally:
        if adquirido:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _registrar_auditoria(
    conn: sqlite3.Connection,
    *,
    provedor: str,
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
        INSERT INTO ads_canais_auditoria (
            provedor, campanha_id, marca_id, revisao_id, operacao_id,
            quando, evento, usuario_id, username, detalhe
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            provedor,
            int(campanha_id) if campanha_id is not None else None,
            int(marca_id) if marca_id is not None else None,
            int(revisao_id) if revisao_id is not None else None,
            int(operacao_id) if operacao_id is not None else None,
            _iso_from_clock(clock),
            evento[:80],
            int(usuario_id) if usuario_id is not None else None,
            (username or "sistema")[:64],
            sanitizar_texto_canal(detalhe, segredos=segredos) if detalhe else "",
        ),
    )


def _exigir_usuario_escopo_conn(
    conn: sqlite3.Connection,
    sessao: SessaoAtiva,
    marca_id: int,
    *,
    papel_minimo: str = "leitura",
) -> None:
    if papel_minimo == "aprovador" and not sessao.pode_decidir:
        raise CanalAdsAcessoNegadoErro("Apenas aprovadores podem executar esta ação.")
    if papel_minimo == "editor" and not sessao.pode_editar:
        raise CanalAdsAcessoNegadoErro("Apenas editores ou aprovadores podem executar esta ação.")
    u_row = conn.execute(
        "SELECT id, papel, ativo FROM usuarios WHERE id = ?",
        (int(sessao.usuario_id),),
    ).fetchone()
    if not u_row or int(u_row["ativo"]) != 1:
        raise CanalAdsAcessoNegadoErro("Seu usuário não está mais ativo.")
    papel_db = str(u_row["papel"])
    if papel_minimo == "aprovador" and papel_db != "aprovador":
        raise CanalAdsAcessoNegadoErro("Seu usuário perdeu o papel de aprovador.")
    if papel_minimo == "editor" and papel_db not in ("editor", "aprovador"):
        raise CanalAdsAcessoNegadoErro("Seu usuário não possui permissão de edição.")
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
        raise CanalAdsAcessoNegadoErro("Seu escopo sobre esta marca foi revogado ou a marca está inativa.")


def _invalidar_aprovacoes_conn(
    conn: sqlite3.Connection,
    *,
    campanha_ids: list[int] | tuple[int, ...],
    agora: str,
    motivo: str,
    operacao_id: int | None = None,
    acoes: tuple[str, ...] | None = None,
    excluir_aprovacao_id: int | None = None,
) -> int:
    if not campanha_ids:
        return 0
    ph_c = ",".join("?" for _ in campanha_ids)
    conds = [f"campanha_id IN ({ph_c})", "consumida_em IS NULL", "invalidada_em IS NULL"]
    params: list[Any] = [agora, motivo[:120], int(operacao_id) if operacao_id is not None else None]
    params.extend(int(cid) for cid in campanha_ids)
    if acoes:
        ph_a = ",".join("?" for _ in acoes)
        conds.append(f"acao IN ({ph_a})")
        params.extend(acoes)
    if excluir_aprovacao_id is not None:
        conds.append("id != ?")
        params.append(int(excluir_aprovacao_id))
    cur = conn.execute(
        f"""
        UPDATE ads_canais_aprovacoes
           SET invalidada_em = ?, invalidada_motivo = ?, invalidada_por_op_id = ?
         WHERE {' AND '.join(conds)}
        """,
        params,
    )
    return int(cur.rowcount or 0)


# --- Importação lazy do adaptador e validação estrita de contrato ---


class _OperacaoPaiEstritaProxy:
    """Wrapper estrito para métodos de campanha pai em instâncias de fábrica simulada."""

    def __init__(self, provedor: str, alvo: Any, *, conta_id: str) -> None:
        self._provedor = normalizar_provedor_canal(provedor)
        self._alvo = alvo
        self._conta_id = normalizar_conta_canal(self._provedor, conta_id)

    def __getattr__(self, nome: str) -> Any:
        return getattr(self._alvo, nome)

    def inspecionar_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        from app.ads_canais_ponte import validar_resposta_campanha_pai

        cid = str(campanha_id or "").strip() if isinstance(campanha_id, str) else ""
        fn = getattr(self._alvo, "inspecionar_campanha_pai", None)
        if not callable(fn):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "id": cid,
                "codigo": "metodo_pai_indisponivel",
                "codigo_erro": "metodo_pai_indisponivel",
                "erro": f"Adaptador de '{self._provedor}' não disponibiliza 'inspecionar_campanha_pai'.",
                "incerto": True,
            }
        resp = fn(cid)
        return validar_resposta_campanha_pai(
            self._provedor, self._conta_id, cid, resp, exigir_pausado=False
        )

    def conter_campanha_pai(self, campanha_id: str) -> dict[str, Any]:
        from app.ads_canais_ponte import validar_resposta_campanha_pai

        cid = str(campanha_id or "").strip() if isinstance(campanha_id, str) else ""
        fn = getattr(self._alvo, "conter_campanha_pai", None)
        if not callable(fn):
            return {
                "ok": False,
                "provedor": self._provedor,
                "conta_id": self._conta_id,
                "id": cid,
                "codigo": "metodo_pai_indisponivel",
                "codigo_erro": "metodo_pai_indisponivel",
                "erro": f"Adaptador de '{self._provedor}' não disponibiliza 'conter_campanha_pai'.",
                "incerto": True,
            }
        resp = fn(cid)
        return validar_resposta_campanha_pai(
            self._provedor, self._conta_id, cid, resp, exigir_pausado=True
        )


def _instanciar_operacao(
    provedor: str,
    credencial: dict[str, Any],
    conta_id: str,
    *,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
) -> Any:
    prov = normalizar_provedor_canal(provedor)
    conta_norm = normalizar_conta_canal(prov, conta_id)
    if operacao_factory is not None:
        inst = operacao_factory(dict(credencial), conta_id)
        from app.ads_canais_ponte import OperacaoCanalPonte

        if isinstance(inst, OperacaoCanalPonte):
            if inst.provedor != prov or inst.conta_id != conta_norm:
                raise CanalAdsAcessoNegadoErro(
                    "Instância da ponte diverge do provedor ou da conta operacional autorizada."
                )
            return inst
        return _OperacaoPaiEstritaProxy(prov, inst, conta_id=conta_norm)
    info = CANAIS_CATALOGO[prov]
    mod_name = info["modulo_adaptador"]
    cls_name = info["classe_adaptador"]
    try:
        mod = importlib.import_module(mod_name)
    except ModuleNotFoundError as exc:
        raise CanalAdsErro(
            f"Adaptador operacional de {info['rotulo']} ({mod_name}.{cls_name}) não está disponível nesta build."
        ) from exc
    cls = getattr(mod, cls_name, None)
    if cls is None:
        raise CanalAdsErro(f"Classe {cls_name} não encontrada em {mod_name}.")
    from app.ads_canais_ponte import envolver_operacao
    return envolver_operacao(prov, cls(dict(credencial), conta_id), conta_id=conta_id)


def _validar_retorno_campanha_pai(
    resp: Any,
    *,
    provedor: str,
    conta_norm: str,
    campanha_pai_id: str,
    exigir_pausado: bool,
    contexto: str,
    segredos: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Valida estritamente retorno de `inspecionar_campanha_pai` / `conter_campanha_pai`."""
    from app.ads_canais_ponte import validar_resposta_campanha_pai

    norm = validar_resposta_campanha_pai(
        provedor,
        conta_norm,
        campanha_pai_id,
        resp,
        exigir_pausado=exigir_pausado,
    )
    if norm.get("ok") is not True:
        cod = str(norm.get("codigo") or norm.get("codigo_erro") or "").strip().lower()
        if cod == "conta_divergente":
            raise CanalAdsAcessoNegadoErro(
                f"{contexto}: identidade da conta retornada diverge da conta central autorizada."
            )
        if not norm.get("incerto"):
            _verificar_erro_permissao_ou_escopo(norm, segredos)
        detalhe = sanitizar_texto_canal(
            str(norm.get("erro") or norm.get("mensagem") or f"falha ({cod or 'desconhecida'})"),
            segredos=segredos,
        )
        raise CanalAdsIncertoErro(f"{contexto}: {detalhe}")
    return _sanitizar_estrutura(norm, segredos=segredos)


def _validar_id_nativo(raw_id: Any, *, contexto: str) -> str:
    if not isinstance(raw_id, str):
        raise CanalAdsIncertoErro(f"{contexto}: adaptador não retornou 'id' em formato string obrigatório.")
    limpo = raw_id.strip()
    if not limpo or not _ID_NATIVO_RE.fullmatch(limpo):
        raise CanalAdsIncertoErro(f"{contexto}: 'id' nativo retornado pelo adaptador é vazio ou inválido.")
    return limpo


def _verificar_erro_permissao_ou_escopo(resp: dict[str, Any], segredos: tuple[str, ...]) -> None:
    codigo = str(resp.get("codigo") or resp.get("code") or resp.get("erro_codigo") or "").strip().lower()
    msg = str(resp.get("erro") or resp.get("mensagem") or resp.get("message") or resp.get("detalhe") or "")
    low = f"{codigo} {msg}".lower()
    if any(
        tok in low
        for tok in (
            "permission",
            "permiss",
            "forbidden",
            "unauthorized",
            "scope",
            "escopo",
            "identity",
            "identidade",
            "access_denied",
            "conta_divergente",
            "account_mismatch",
            "403",
            "401",
        )
    ):
        raise CanalAdsAcessoNegadoErro(
            sanitizar_texto_canal(msg or "Permissão, escopo ou identidade recusados pelo provedor.", segredos=segredos)
        )


def _validar_retorno_adaptador(
    resp: Any,
    *,
    provedor: str,
    contexto: str,
    exigir_id: bool = False,
    id_esperado: str | None = None,
    conta_esperada: str | None = None,
    mutante: bool = False,
    segredos: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Valida estritamente o retorno do adaptador (ok is True, id string, conta consistente)."""
    if not isinstance(resp, dict):
        if mutante:
            raise CanalAdsIncertoErro(f"{contexto}: retorno inválido (esperado objeto com ok=true).")
        raise CanalAdsErro(f"{contexto}: retorno inválido do adaptador.")

    ok_val = resp.get("ok")
    if ok_val is not True:
        if ok_val is False and not bool(resp.get("incerto")):
            _verificar_erro_permissao_ou_escopo(resp, segredos)
            detalhe = sanitizar_texto_canal(
                str(resp.get("erro") or resp.get("mensagem") or resp.get("message") or resp.get("detalhe") or ""),
                segredos=segredos,
            )
            raise CanalAdsErro(f"{contexto}: provedor recusou a operação — {detalhe}")
        detalhe = sanitizar_texto_canal(
            str(resp.get("erro") or resp.get("mensagem") or resp.get("message") or "sem confirmação explícita ok=true"),
            segredos=segredos,
        )
        if mutante:
            raise CanalAdsIncertoErro(f"{contexto}: resultado incerto ({detalhe}).")
        raise CanalAdsErro(f"{contexto}: adaptador não retornou confirmação explícita ok=true ({detalhe}).")

    # Validar identidade de conta se retornada pelo adaptador (fail-closed)
    if conta_esperada is not None:
        for campo_conta in ("conta_id", "account_id", "customer_id", "advertiser_id"):
            raw_c = resp.get(campo_conta)
            if raw_c is not None and str(raw_c).strip() != "":
                c_norm = normalizar_conta_canal(provedor, str(raw_c))
                if c_norm != conta_esperada:
                    raise CanalAdsAcessoNegadoErro(
                        f"{contexto}: identidade da conta retornada diverge da conta central autorizada."
                    )

    if exigir_id or id_esperado is not None:
        ret_id = _validar_id_nativo(resp.get("id"), contexto=contexto)
        if id_esperado is not None and ret_id != id_esperado:
            raise CanalAdsIncertoErro(
                f"{contexto}: ID nativo retornado ('{ret_id}') diverge do ID persistido ('{id_esperado}')."
            )
    elif "id" in resp and resp["id"] is not None:
        if not isinstance(resp["id"], str) or not resp["id"].strip():
            raise CanalAdsIncertoErro(f"{contexto}: campo 'id' retornado é inválido.")

    return _sanitizar_estrutura(resp, segredos=segredos)


def _classificar_excecao_adaptador(
    exc: Exception,
    *,
    contexto: str,
    mutante: bool,
    segredos: tuple[str, ...],
) -> CanalAdsErro | CanalAdsAcessoNegadoErro:
    if isinstance(exc, (CanalAdsErro, CanalAdsAcessoNegadoErro, CanalAdsNaoEncontradoErro)):
        return exc
    # Erros de transporte podem trazer cabeçalhos, códigos OAuth ou credenciais antigas
    # que não fazem parte da credencial atual. Classificar sem registrar a mensagem crua.
    if isinstance(exc, PermissionError):
        return CanalAdsAcessoNegadoErro(f"{contexto}: o provedor recusou a permissão.")
    low = str(exc).lower()
    msg = "Detalhes externos omitidos [CREDENTIAL_REDACTED]"
    if any(t in low for t in ("permission", "permiss", "forbidden", "unauthorized", "scope", "escopo", "identity", "identidade")):
        return CanalAdsAcessoNegadoErro(f"{contexto}: {msg}")
    incerto_attr = getattr(exc, "incerto", None)
    if mutante and incerto_attr is not False:
        return CanalAdsIncertoErro(f"{contexto}: falha incerta sem retry automático ({msg}).")
    return CanalAdsErro(f"{contexto}: {msg}")


# --- Parsing e validação humana (Google Search responsiva / TikTok tráfego vídeo existente) ---


def parse_teto_reais_para_centavos(raw: Any) -> int:
    s = str(raw if raw is not None else "").strip()
    if not s:
        raise CanalAdsErro("Informe o teto total da campanha em reais (R$).")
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
        raise CanalAdsErro(f"Valor de teto inválido: '{raw}'.") from exc
    if dec <= 0:
        raise CanalAdsErro("O teto total deve ser maior que zero.")
    centavos = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return validar_teto_centavos(centavos)


def parse_opcional_reais_para_centavos(raw: Any, *, campo: str = "CPC máximo") -> int | None:
    s = str(raw if raw is not None else "").strip()
    if not s:
        return None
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
        raise CanalAdsErro(f"Valor inválido em {campo}: '{raw}'.") from exc
    if dec <= 0:
        raise CanalAdsErro(f"{campo} deve ser maior que zero.")
    val = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if val < MIN_CPC_CENTAVOS or val > MAX_TETO_CENTAVOS:
        raise CanalAdsErro(f"{campo} fora da faixa permitida (R$ 0,10 até R$ 500.000,00).")
    return val


def validar_teto_centavos(centavos: Any) -> int:
    if isinstance(centavos, bool):
        raise CanalAdsErro("Teto em centavos inválido.")
    try:
        val = int(centavos)
    except (TypeError, ValueError) as exc:
        raise CanalAdsErro("Teto em centavos inválido.") from exc
    if val < MIN_TETO_CENTAVOS:
        raise CanalAdsErro(f"O teto total mínimo é de R$ {MIN_TETO_CENTAVOS / 100:.2f}.")
    if val > MAX_TETO_CENTAVOS:
        raise CanalAdsErro(f"O teto total excede o limite de segurança de R$ {MAX_TETO_CENTAVOS / 100:,.2f}.")
    return val


def validar_url_https_canal(raw: str, *, campo: str = "URL de destino") -> str:
    url = (raw or "").strip()
    if not url or len(url) > 2000:
        raise CanalAdsErro(f"{campo} é obrigatória e deve ter até 2000 caracteres.")
    if any(ch in url for ch in ("\r", "\n", "\x00", " ")):
        raise CanalAdsErro(f"{campo} contém caracteres inválidos.")
    try:
        sp = urlsplit(url)
    except ValueError as exc:
        raise CanalAdsErro(f"{campo} malformada.") from exc
    if sp.scheme.lower() != "https":
        raise CanalAdsErro(f"{campo} deve usar obrigatoriamente HTTPS (https://).")
    if not sp.netloc or sp.username or sp.password:
        raise CanalAdsErro(f"{campo} deve informar domínio válido sem credenciais embutidas.")
    host = (sp.hostname or "").strip().lower()
    if not host or "." not in host or host in ("localhost", "127.0.0.1"):
        raise CanalAdsErro(f"Domínio público inválido em {campo}.")
    path = sp.path or "/"
    return urlunsplit(("https", sp.netloc, path, sp.query, sp.fragment))


def parse_iso_com_timezone_canal(raw: str, *, fuso_padrao: str = "America/Sao_Paulo", campo: str = "data") -> str:
    s = (raw or "").strip()
    if not s:
        raise CanalAdsErro(f"Informe {campo} com data e horário.")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    m_off = re.search(r"([+-])(\d{2})(\d{2})$", s)
    if m_off:
        s = s[: m_off.start()] + f"{m_off.group(1)}{m_off.group(2)}:{m_off.group(3)}"
    try:
        dt_obj = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise CanalAdsErro(f"Formato inválido para {campo}. Use data e hora válidos.") from exc
    if dt_obj.tzinfo is None:
        try:
            tz = ZoneInfo(fuso_padrao or "America/Sao_Paulo")
        except ZoneInfoNotFoundError:
            tz = dt.timezone(dt.timedelta(hours=-3))
        dt_obj = dt_obj.replace(tzinfo=tz)
    return dt_obj.isoformat(timespec="seconds")


def _parse_iso_epoch(raw: str | None) -> int | None:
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


def validar_periodo_canal(
    inicio_iso: str,
    fim_iso: str,
    *,
    exigir_futuro_clock: Callable[[], float] | None = None,
) -> tuple[str, str]:
    ts_ini = _parse_iso_epoch(inicio_iso)
    ts_fim = _parse_iso_epoch(fim_iso)
    if ts_ini is None or ts_fim is None:
        raise CanalAdsErro("Datas de início e término exigem timezone explícito (ISO-8601).")
    if ts_fim <= ts_ini:
        raise CanalAdsErro("A data de término deve ser posterior à data de início.")
    if (ts_fim - ts_ini) < MIN_DURACAO_SEGUNDOS:
        raise CanalAdsErro("O período mínimo de veiculação é de 1 hora.")
    if exigir_futuro_clock is not None and ts_fim <= int(exigir_futuro_clock()):
        raise CanalAdsErro(
            "A data de término da campanha já venceu. Atualize o período em uma nova revisão antes de continuar."
        )
    return inicio_iso, fim_iso


def _formatar_local_input(iso_str: str, fuso: str) -> str:
    ts = _parse_iso_epoch(iso_str)
    if ts is None:
        return ""
    try:
        tz = ZoneInfo(fuso or "America/Sao_Paulo")
    except ZoneInfoNotFoundError:
        tz = dt.timezone(dt.timedelta(hours=-3))
    return dt.datetime.fromtimestamp(ts, tz=tz).strftime("%Y-%m-%dT%H:%M")


def _validar_paises(raw_paises: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if raw_paises is None:
        return ["BR"]
    if isinstance(raw_paises, str):
        itens = [p.strip().upper() for p in re.split(r"[,;\s]+", raw_paises) if p.strip()]
    elif isinstance(raw_paises, (list, tuple)):
        itens = [str(p or "").strip().upper() for p in raw_paises if str(p or "").strip()]
    else:
        raise CanalAdsErro("Lista de países inválida.")
    if not itens:
        return ["BR"]
    vistos: list[str] = []
    for p in itens:
        if not _PAIS_RE.fullmatch(p):
            raise CanalAdsErro(f"Código de país inválido: '{p}' (use ISO-2, ex.: BR).")
        if p not in vistos:
            vistos.append(p)
    if len(vistos) > 25:
        raise CanalAdsErro("Informe no máximo 25 países.")
    return vistos


def _parse_lista_linhas(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        itens = [ln.strip() for ln in re.split(r"[\r\n]+", raw) if ln.strip()]
    elif isinstance(raw, (list, tuple)):
        itens = [str(x or "").strip() for x in raw if str(x or "").strip()]
    else:
        raise CanalAdsErro("Formato de lista textual inválido.")
    unicos: list[str] = []
    vistos_low: set[str] = set()
    for it in itens:
        norm = re.sub(r"\s+", " ", it).strip()
        if norm and norm.lower() not in vistos_low:
            vistos_low.add(norm.lower())
            unicos.append(norm)
    return unicos


def validar_detalhes_canal(provedor: str, detalhes_raw: dict[str, Any]) -> dict[str, Any]:
    """Valida campos humanos do formato único por provedor em modo fail-closed."""
    prov = normalizar_provedor_canal(provedor)
    if not isinstance(detalhes_raw, dict):
        raise CanalAdsErro("Detalhes da campanha inválidos.")

    formato_esperado = CANAIS_CATALOGO[prov]["formato_unico"]
    formato_inf = str(detalhes_raw.get("formato") or formato_esperado).strip().lower()
    if formato_inf != formato_esperado:
        raise CanalAdsErro(
            f"Formato '{formato_inf}' não suportado em {CANAIS_CATALOGO[prov]['rotulo']}. "
            f"Formato único habilitado: {CANAIS_CATALOGO[prov]['formato_rotulo']} ({formato_esperado})."
        )

    paises = _validar_paises(detalhes_raw.get("paises", "BR"))
    idiomas = IDIOMAS_SUPORTADOS if prov == "google_ads" else {"todos": "Todos os idiomas"}
    idioma = str(detalhes_raw.get("idioma") or ("pt" if prov == "google_ads" else "todos")).strip().lower()
    if idioma not in idiomas:
        raise CanalAdsErro(f"Idioma '{idioma}' não suportado (use: {', '.join(idiomas)}).")

    if prov == "google_ads":
        palavras = _parse_lista_linhas(detalhes_raw.get("palavras_chave"))
        if not (1 <= len(palavras) <= 30):
            raise CanalAdsErro("Google Search responsiva exige de 1 a 30 palavras-chave.")
        for kw in palavras:
            if not (2 <= len(kw) <= 80):
                raise CanalAdsErro(f"Palavra-chave deve ter entre 2 e 80 caracteres: '{kw[:30]}'.")

        correspondencia = str(detalhes_raw.get("correspondencia") or "frase").strip().lower()
        if correspondencia not in GOOGLE_CORRESPONDENCIAS:
            raise CanalAdsErro("Tipo de correspondência inválido (use frase, exata ou ampla).")

        negativas = _parse_lista_linhas(detalhes_raw.get("palavras_negativas"))
        if len(negativas) > 30:
            raise CanalAdsErro("Informe no máximo 30 palavras-chave negativas.")
        for nk in negativas:
            if len(nk) > 80:
                raise CanalAdsErro(f"Palavra negativa excede 80 caracteres: '{nk[:30]}'.")

        titulos = _parse_lista_linhas(detalhes_raw.get("titulos"))
        if not (3 <= len(titulos) <= 15):
            raise CanalAdsErro("Anúncio Google Search responsivo exige de 3 a 15 títulos.")
        for tit in titulos:
            if not (3 <= len(tit) <= 30):
                raise CanalAdsErro(f"Cada título do Google Search deve ter de 3 a 30 caracteres: '{tit}'.")

        descricoes = _parse_lista_linhas(detalhes_raw.get("descricoes"))
        if not (2 <= len(descricoes) <= 4):
            raise CanalAdsErro("Anúncio Google Search responsivo exige de 2 a 4 descrições.")
        for desc in descricoes:
            if not (10 <= len(desc) <= 90):
                raise CanalAdsErro(f"Cada descrição do Google Search deve ter de 10 a 90 caracteres: '{desc[:35]}'.")

        c1 = str(detalhes_raw.get("caminho_exibicao_1") or "").strip()
        c2 = str(detalhes_raw.get("caminho_exibicao_2") or "").strip()
        if c1 and not _CAMINHO_EXIBICAO_RE.fullmatch(c1):
            raise CanalAdsErro("Caminho de exibição 1 deve ter até 15 caracteres (letras, números, hífen ou underscore).")
        if c2 and not _CAMINHO_EXIBICAO_RE.fullmatch(c2):
            raise CanalAdsErro("Caminho de exibição 2 deve ter até 15 caracteres (letras, números, hífen ou underscore).")

        estrategia = str(detalhes_raw.get("estrategia_lance") or "maximizar_cliques").strip().lower()
        if estrategia not in GOOGLE_ESTRATEGIAS:
            raise CanalAdsErro("Estratégia de lance inválida.")
        cpc_raw = detalhes_raw.get("cpc_maximo_centavos")
        cpc_cent: int | None = None
        if cpc_raw is not None and cpc_raw != "":
            if isinstance(cpc_raw, bool):
                raise CanalAdsErro("CPC máximo inválido.")
            try:
                cpc_cent = int(cpc_raw)
            except (TypeError, ValueError) as exc:
                raise CanalAdsErro("CPC máximo em centavos inválido.") from exc
            if cpc_cent < MIN_CPC_CENTAVOS or cpc_cent > MAX_TETO_CENTAVOS:
                raise CanalAdsErro("CPC máximo fora da faixa segura (R$ 0,10 a R$ 500.000,00).")
        if estrategia == "cpc_manual" and cpc_cent is None:
            raise CanalAdsErro("Estratégia CPC manual exige informar o limite máximo por clique (R$).")

        return {
            "formato": formato_esperado,
            "palavras_chave": palavras,
            "correspondencia": correspondencia,
            "palavras_negativas": negativas,
            "titulos": titulos,
            "descricoes": descricoes,
            "caminho_exibicao_1": c1,
            "caminho_exibicao_2": c2,
            "paises": paises,
            "idioma": idioma,
            "estrategia_lance": estrategia,
            "cpc_maximo_centavos": cpc_cent,
        }

    # tiktok_ads -> trafego_video_existente
    video_id = str(detalhes_raw.get("video_id") or "").strip()
    if not _VIDEO_ID_RE.fullmatch(video_id):
        raise CanalAdsErro("Informe um ID de vídeo existente válido na conta TikTok Ads (6 a 128 caracteres, sem espaços).")

    identidade_tipo = str(detalhes_raw.get("identidade_tipo") or "conta_tiktok").strip().lower()
    if identidade_tipo not in TIKTOK_IDENTIDADES:
        raise CanalAdsErro("Tipo de identidade TikTok inválido.")

    identidade_nome = re.sub(r"\s+", " ", str(detalhes_raw.get("identidade_nome") or "")).strip()
    if not (2 <= len(identidade_nome) <= 40):
        raise CanalAdsErro("Nome exibido da identidade TikTok deve ter entre 2 e 40 caracteres.")

    identidade_id = str(detalhes_raw.get("identidade_id") or "").strip()
    if not _IDENTIDADE_ID_RE.fullmatch(identidade_id):
        raise CanalAdsErro("Informe o ID da identidade TikTok autorizada (3 a 128 caracteres, sem espaços).")
    bc = str(detalhes_raw.get("identity_authorized_bc_id") or "").strip()
    if identidade_tipo == "bc_auth_tt":
        if not re.fullmatch(r"[0-9]{1,32}",bc):
            raise CanalAdsErro("Informe o ID numérico do Business Center que autorizou o perfil.")
    elif bc:
        raise CanalAdsErro("Selecione Perfil autorizado pelo Business Center para usar seu ID.")

    texto_anuncio = re.sub(r"\s+", " ", str(detalhes_raw.get("texto_anuncio") or "")).strip()
    if not (3 <= len(texto_anuncio) <= 100):
        raise CanalAdsErro("Texto do anúncio TikTok deve ter entre 3 e 100 caracteres.")

    cta = str(detalhes_raw.get("cta") or "LEARN_MORE").strip().upper()
    if cta not in TIKTOK_CTAS:
        raise CanalAdsErro("Chamada para ação (CTA) não suportada para TikTok Ads.")

    faixa_etaria = str(detalhes_raw.get("faixa_etaria") or "todas_18_mais").strip().lower()
    if faixa_etaria not in TIKTOK_FAIXAS_ETARIAS:
        raise CanalAdsErro("Faixa etária não suportada para TikTok Ads.")

    return {
        "formato": formato_esperado,
        "video_id": video_id,
        "identidade_tipo": identidade_tipo,
        "identidade_nome": identidade_nome,
        "identidade_id": identidade_id,
        **({"identity_authorized_bc_id": bc} if bc else {}),
        "texto_anuncio": texto_anuncio,
        "cta": cta,
        "paises": paises,
        "faixa_etaria": faixa_etaria,
        "idioma": idioma,
    }


def montar_spec_campanha(
    *,
    marca_slug: str,
    nome: str,
    url: str,
    inicio: str,
    fim: str,
    teto_centavos: int,
    detalhes: dict[str, Any],
) -> dict[str, Any]:
    """Monta o dicionário exato do contrato `spec` esperado pelos adaptadores."""
    return {
        "marca": str(marca_slug),
        "nome": str(nome),
        "url": str(url),
        "inicio": str(inicio),
        "fim": str(fim),
        "teto_centavos": int(teto_centavos),
        "detalhes": dict(detalhes),
    }


def _calcular_fingerprint_revisao(provedor: str, spec: dict[str, Any]) -> tuple[str, str]:
    spec_json = _canonical_json(spec)
    fp = hashlib.sha256(f"{provedor}:{spec_json}".encode("utf-8")).hexdigest()
    return fp, spec_json


# --- Credencial separada, titularidade de conta central e anti-reuse de leitura ---


def _validar_credencial_payload(provedor: str, payload: dict[str, Any]) -> dict[str, str]:
    prov = normalizar_provedor_canal(provedor)
    if not isinstance(payload, dict):
        raise CanalAdsErro("Credencial inválida.")
    if prov == "google_ads":
        client_id = str(payload.get("client_id") or "").strip()
        client_secret = str(payload.get("client_secret") or "").strip()
        refresh_token = str(payload.get("refresh_token") or "").strip()
        login_customer_id = normalizar_conta_canal("google_ads", str(payload.get("login_customer_id") or ""))
        if not (client_id and client_secret and refresh_token):
            raise CanalAdsErro(
                "Google Ads operacional exige client_id, client_secret e refresh_token dedicados."
            )
        for campo, val in (
            ("client_id", client_id),
            ("client_secret", client_secret),
            ("refresh_token", refresh_token),
        ):
            if len(val) < 6 or len(val) > 4096 or any(ch.isspace() for ch in val):
                raise CanalAdsErro(f"Campo '{campo}' inválido ou com espaços.")
        cred: dict[str, str] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        }
        if login_customer_id:
            if not conta_canal_valida("google_ads", login_customer_id):
                raise CanalAdsErro("Login Customer ID (MCC) inválido (informe 7 a 14 dígitos).")
            cred["login_customer_id"] = login_customer_id
        return cred

    # tiktok_ads
    access_token = str(payload.get("access_token") or "").strip()
    if len(access_token) < 12 or len(access_token) > 4096 or any(ch.isspace() for ch in access_token):
        raise CanalAdsErro("TikTok Ads operacional exige access_token dedicado válido (sem espaços).")
    cred_tt: dict[str, str] = {"access_token": access_token}
    app_id = str(payload.get("app_id") or "").strip()
    secret = str(payload.get("secret") or "").strip()
    if app_id:
        if len(app_id) > 128 or any(ch.isspace() for ch in app_id):
            raise CanalAdsErro("app_id TikTok inválido.")
        cred_tt["app_id"] = app_id
    if secret:
        if len(secret) < 6 or len(secret) > 512 or any(ch.isspace() for ch in secret):
            raise CanalAdsErro("secret TikTok inválido.")
        cred_tt["secret"] = secret
    return cred_tt


def _verificar_anti_reuse_conector_leitura(
    conn: sqlite3.Connection,
    *,
    key: bytes,
    provedor: str,
    marca_dona_id: int,
    conta_norm: str,
    cred_operacional: dict[str, str],
) -> None:
    """Impede reutilização silenciosa da credencial do conector de leitura (conectores_integracao)."""
    rows = conn.execute(
        """
        SELECT id, marca_id, identificador_externo, credencial_cifrada
          FROM conectores_integracao
         WHERE provedor = ? AND ativo = 1
        """,
        (provedor,),
    ).fetchall()
    for row in rows:
        ident_norm = normalizar_conta_canal(provedor, str(row["identificador_externo"]))
        # Se existe conector de leitura ativo dessa mesma conta em OUTRA marca, bloqueia conflito de titularidade
        if ident_norm == conta_norm and int(row["marca_id"]) != int(marca_dona_id):
            raise CanalAdsAcessoNegadoErro(
                "Esta conta já possui conector de leitura ativo em outra marca dona; conflito de titularidade bloqueado."
            )
        if not row["credencial_cifrada"]:
            continue
        try:
            leitura_raw = decifrar_segredo(
                str(row["credencial_cifrada"]),
                key,
                aad=_aad_conector_leitura(int(row["id"]), int(row["marca_id"]), provedor),
            )
            leitura = json.loads(leitura_raw)
        except (CriptoErro, ValueError, TypeError):
            continue
        if not isinstance(leitura, dict):
            continue
        if provedor == "google_ads":
            tok_read = str(leitura.get("refresh_token") or "").strip()
            tok_op = str(cred_operacional.get("refresh_token") or "").strip()
            if tok_read and tok_op and hmac.compare_digest(tok_read.encode("utf-8"), tok_op.encode("utf-8")):
                raise CanalAdsErro(
                    "Reutilização bloqueada: a credencial operacional do Google Ads deve usar um refresh_token separado da credencial de leitura."
                )
        elif provedor == "tiktok_ads":
            tok_read = str(leitura.get("access_token") or "").strip()
            tok_op = str(cred_operacional.get("access_token") or "").strip()
            if tok_read and tok_op and hmac.compare_digest(tok_read.encode("utf-8"), tok_op.encode("utf-8")):
                raise CanalAdsErro(
                    "Reutilização bloqueada: a credencial operacional do TikTok Ads deve usar um access_token separado da credencial de leitura."
                )


def _obter_credencial_central_ativa_row(conn: sqlite3.Connection, provedor: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT c.*, m.slug AS marca_dona_slug, m.nome AS marca_dona_nome
          FROM ads_canais_credenciais c
          JOIN marcas m ON m.id = c.marca_dona_id
         WHERE c.provedor = ? AND c.ativo = 1 AND m.ativa = 1
         ORDER BY c.id DESC
         LIMIT 1
        """,
        (provedor,),
    ).fetchone()
    return dict(row) if row else None


def _campanha_confirmada_pausada_em_pendente(camp_row: Mapping[str, Any]) -> bool:
    """Confirma se campanha em `pendente_conciliacao` possui prova verificada de pausa do pai."""
    if str(camp_row.get("status") or "") != "pendente_conciliacao":
        return False
    prov = str(camp_row.get("provedor") or "").strip().lower()
    st_pausado = _STATUS_PAI_PAUSADO_POR_PROVEDOR.get(prov)
    if not st_pausado:
        return False
    conta_camp = str(camp_row.get("conta_id") or "").strip()
    if not conta_camp:
        return False

    try:
        rec = json.loads(str(camp_row.get("recibo_nativo_json") or "{}"))
    except ValueError:
        rec = {}
    if isinstance(rec, Mapping):
        parcial = rec.get("criacao_parcial")
        if (
            isinstance(parcial, Mapping)
            and parcial.get("contencao_pai_confirmada_pausada") is True
            and str(parcial.get("provedor") or "") == prov
            and str(parcial.get("conta_id") or "") == conta_camp
            and str(parcial.get("campanha_pai_id") or "").strip() != ""
            and str(parcial.get("contencao_pai_status") or "").strip().upper() == st_pausado
        ):
            return True

    try:
        est = json.loads(str(camp_row.get("ultimo_estado_remoto_json") or "{}"))
    except ValueError:
        est = {}
    if isinstance(est, Mapping):
        cont_rev = est.get("contencao_revogacao")
        nativo_id = str(camp_row.get("campanha_nativa_id") or "").strip()
        if (
            isinstance(cont_rev, Mapping)
            and cont_rev.get("confirmada_pausada") is True
            and nativo_id
            and str(cont_rev.get("id") or "") == nativo_id
            and str(cont_rev.get("conta_id") or "") == conta_camp
            and str(cont_rev.get("status") or "").strip().upper() == st_pausado
        ):
            return True
    return False


def _contar_bloqueios_conta_conn(
    conn: sqlite3.Connection,
    provedor: str,
    *,
    conta_id: str | None = None,
    excluir_conta_id: str | None = None,
) -> dict[str, int]:
    """Conta campanhas ativas, incertas não confirmadamente pausadas ou escritas em andamento."""
    if conta_id is not None:
        rows = conn.execute(
            """
            SELECT id, provedor, conta_id, status, campanha_nativa_id,
                   recibo_nativo_json, ultimo_estado_remoto_json
              FROM ads_canais_campanhas
             WHERE provedor = ?
               AND (conta_id = ? OR (conta_id = '' AND status IN ('publicando', 'ativando', 'pausando', 'pendente_conciliacao')))
            """,
            (provedor, conta_id),
        ).fetchall()
        ops_andamento = int(
            conn.execute(
                """
                SELECT COUNT(*)
                  FROM ads_canais_operacoes o
                  JOIN ads_canais_campanhas c ON c.id = o.campanha_id
                 WHERE o.provedor = ? AND o.status = 'em_andamento'
                   AND (c.conta_id = ? OR c.conta_id = '')
                """,
                (provedor, conta_id),
            ).fetchone()[0]
        )
    elif excluir_conta_id is not None:
        rows = conn.execute(
            """
            SELECT id, provedor, conta_id, status, campanha_nativa_id,
                   recibo_nativo_json, ultimo_estado_remoto_json
              FROM ads_canais_campanhas
             WHERE provedor = ? AND conta_id != ?
            """,
            (provedor, excluir_conta_id),
        ).fetchall()
        ops_andamento = int(
            conn.execute(
                """
                SELECT COUNT(*)
                  FROM ads_canais_operacoes o
                  JOIN ads_canais_campanhas c ON c.id = o.campanha_id
                 WHERE o.provedor = ? AND o.status = 'em_andamento'
                   AND c.conta_id != ?
                """,
                (provedor, excluir_conta_id),
            ).fetchone()[0]
        )
    else:
        rows = conn.execute(
            """
            SELECT id, provedor, conta_id, status, campanha_nativa_id,
                   recibo_nativo_json, ultimo_estado_remoto_json
              FROM ads_canais_campanhas
             WHERE provedor = ?
            """,
            (provedor,),
        ).fetchall()
        ops_andamento = int(
            conn.execute(
                "SELECT COUNT(*) FROM ads_canais_operacoes WHERE provedor = ? AND status = 'em_andamento'",
                (provedor,),
            ).fetchone()[0]
        )

    ativas = 0
    escrita = 0
    incertas = 0
    for r in rows:
        d = dict(r)
        st = str(d["status"])
        if st == "ativa":
            ativas += 1
        elif st in ("publicando", "ativando", "pausando"):
            escrita += 1
        elif st == "pendente_conciliacao":
            if not _campanha_confirmada_pausada_em_pendente(d):
                incertas += 1
    total = ativas + escrita + incertas + (1 if (ops_andamento > 0 and escrita == 0) else 0)
    return {
        "ativas": ativas,
        "escrita_em_andamento": escrita,
        "incertas": incertas,
        "ops_em_andamento": ops_andamento,
        "total": total,
    }


def _exigir_ativo_identificado_e_atribuido_conn(
    conn: sqlite3.Connection,
    *,
    provedor: str,
    marca_dona_id: int,
    conta_norm: str,
    campanha_nativa_id: str,
    marca_destino_id: int,
) -> None:
    """Garante que o ativo existe por ID nativo verificado e está atribuído à marca da campanha."""
    cid_raw = str(campanha_nativa_id or "").strip()
    if not cid_raw or not _ID_NATIVO_RE.fullmatch(cid_raw):
        raise CanalAdsAcessoNegadoErro(
            "Contenção bloqueada: exige ativo previamente identificado por ID nativo verificado."
        )
    conta_midia = normalizar_conta_id_midia(provedor, conta_norm)
    camp_midia = normalizar_campanha_id_midia(cid_raw)
    atrib = conn.execute(
        """
        SELECT marca_destino_id
          FROM trafego_campanha_atribuicoes
         WHERE marca_origem_id = ? AND plataforma = ? AND conta_id = ? AND campanha_id = ?
         LIMIT 1
        """,
        (int(marca_dona_id), provedor, conta_midia, camp_midia),
    ).fetchone()
    if not atrib or int(atrib["marca_destino_id"]) != int(marca_destino_id):
        raise CanalAdsAcessoNegadoErro(
            "Contenção bloqueada: ativo não está atribuído a esta marca na conta central."
        )


def _carregar_credencial_operacional(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    provedor: str,
    exigir_verificada: bool = False,
    conta_esperada: str | None = None,
    permitir_contencao_emergencia: bool = False,
    sessao_contencao: SessaoAtiva | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Carrega e decifra EXCLUSIVAMENTE a credencial operacional separada (nunca faz fallback para leitura)."""
    row = _obter_credencial_central_ativa_row(conn, provedor)
    if not row or not row["credencial_cifrada"]:
        raise CanalAdsErro(
            f"Credencial operacional de {CANAIS_CATALOGO[provedor]['rotulo']} não está conectada ou foi desautorizada."
        )
    conta_norm = normalizar_conta_canal(provedor, str(row["conta_id"]))
    if conta_esperada is not None and conta_norm != normalizar_conta_canal(provedor, conta_esperada):
        raise CanalAdsAcessoNegadoErro(
            "A conta central ativa diverge da conta originalmente vinculada a esta campanha."
        )
    if not conta_canal_habilitada(cfg.config_dir, provedor, conta_norm):
        autorizada_contencao = bool(
            permitir_contencao_emergencia
            and sessao_contencao is not None
            and alcada_pausar_emergencia_ativa(
                cfg.config_dir, provedor, sessao_contencao, conta_id=conta_norm
            )
        )
        if not autorizada_contencao:
            raise CanalAdsAcessoNegadoErro(
                f"A conta central de {CANAIS_CATALOGO[provedor]['rotulo']} não está habilitada na alçada externa."
            )
    if exigir_verificada and row["ultimo_teste_ok"] != 1:
        raise CanalAdsConflitoErro(
            "A conta central ainda não tem prova nativa de verificação (execute 'Testar conexão sem gasto')."
        )
    key = _resolver_chave_tokens(cfg)
    try:
        bruto = decifrar_segredo(
            str(row["credencial_cifrada"]),
            key,
            aad=_aad_credencial_canal(provedor, int(row["marca_dona_id"]), conta_norm),
        )
        cred_dict = json.loads(bruto)
        if not isinstance(cred_dict, dict):
            raise ValueError("credencial nao e dict")
    except (CriptoErro, ValueError, TypeError) as exc:
        raise CanalAdsErro(
            "Falha ao autenticar a credencial operacional cifrada; recadastre a credencial na marca dona."
        ) from exc
    return row, cred_dict


def _resolver_marca_dona_efetiva(conn: sqlite3.Connection, provedor: str, marca_central: str) -> dict[str, Any] | None:
    """Identifica a marca dona da conta central (credencial ativa, histórica ou conector de leitura)."""
    ativa = _obter_credencial_central_ativa_row(conn, provedor)
    if ativa:
        return {
            "marca_dona_id": int(ativa["marca_dona_id"]),
            "marca_dona_slug": str(ativa["marca_dona_slug"]),
            "marca_dona_nome": str(ativa["marca_dona_nome"]),
            "conta_id": str(ativa["conta_id"]),
            "origem": "credencial_operacional",
        }
    hist = conn.execute(
        """
        SELECT c.marca_dona_id, c.conta_id, m.slug, m.nome
          FROM ads_canais_credenciais c
          JOIN marcas m ON m.id = c.marca_dona_id
         WHERE c.provedor = ? AND m.ativa = 1
         ORDER BY c.id DESC
         LIMIT 1
        """,
        (provedor,),
    ).fetchone()
    if hist:
        return {
            "marca_dona_id": int(hist["marca_dona_id"]),
            "marca_dona_slug": str(hist["slug"]),
            "marca_dona_nome": str(hist["nome"]),
            "conta_id": str(hist["conta_id"]),
            "origem": "historico_credencial",
        }
    central = conn.execute(
        "SELECT id, slug, nome FROM marcas WHERE slug = ? AND ativa = 1", (marca_central,)
    ).fetchone()
    if central:
        return {"marca_dona_id": int(central["id"]), "marca_dona_slug": central["slug"],
                "marca_dona_nome": central["nome"], "conta_id": "", "origem": "central_inicial"}
    leitura = conn.execute(
        """
        SELECT c.marca_id, c.identificador_externo, m.slug, m.nome
          FROM conectores_integracao c
          JOIN marcas m ON m.id = c.marca_id
         WHERE c.provedor = ? AND c.ativo = 1 AND m.ativa = 1
         ORDER BY c.id ASC
         LIMIT 1
        """,
        (provedor,),
    ).fetchone()
    if leitura:
        return {
            "marca_dona_id": int(leitura["marca_id"]),
            "marca_dona_slug": str(leitura["slug"]),
            "marca_dona_nome": str(leitura["nome"]),
            "conta_id": normalizar_conta_canal(provedor, str(leitura["identificador_externo"])),
            "origem": "conector_leitura",
        }
    return None


def salvar_credencial_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_dona_slug: str,
    conta_id: str,
    credencial: dict[str, Any],
    nome: str = "",
    apenas_nova: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cadastra ou rotaciona a credencial operacional separada (somente administrador na marca dona)."""
    prov = normalizar_provedor_canal(canal)
    conta_norm = normalizar_conta_canal(prov, conta_id)
    if not conta_canal_valida(prov, conta_norm):
        raise CanalAdsErro(
            f"ID da conta inválido para {CANAIS_CATALOGO[prov]['rotulo']} (ex.: {CANAIS_CATALOGO[prov]['placeholder_conta']})."
        )
    if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_norm):
        raise CanalAdsAcessoNegadoErro(
            f"Esta ação exige alçada 'administrar_conta' dedicada para {CANAIS_CATALOGO[prov]['rotulo']} e conta habilitada."
        )

    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise CanalAdsNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])

    cred_limpa = _validar_credencial_payload(prov, credencial)
    segredos = _extrair_segredos_credencial(cred_limpa)
    key = _resolver_chave_tokens(cfg)
    agora = _iso_from_clock(clock)
    nome_limpo = (nome or "").strip()[:120] or f"Operação {CANAIS_CATALOGO[prov]['rotulo']} ({conta_norm})"

    cred_canon = _canonical_json(cred_limpa)
    cred_hash = hashlib.sha256(cred_canon.encode("utf-8")).hexdigest()
    cred_cifrada = cifrar_segredo(
        cred_canon,
        key,
        aad=_aad_credencial_canal(prov, marca_dona_id, conta_norm),
    )

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _exigir_usuario_escopo_conn(conn, sessao, marca_dona_id, papel_minimo="aprovador")

        dona = _resolver_marca_dona_efetiva(conn, prov, cfg.marca_central)
        if dona is None or int(dona["marca_dona_id"]) != marca_dona_id:
            raise CanalAdsAcessoNegadoErro("Apenas a marca dona pode iniciar ou alterar a conexão central.")
        # Checa conflito de marca dona (uma conta central por provedor)
        ativa_outra = conn.execute(
            """
            SELECT id, marca_dona_id, conta_id
              FROM ads_canais_credenciais
             WHERE provedor = ? AND ativo = 1
            """,
            (prov,),
        ).fetchone()
        if apenas_nova and ativa_outra:
            raise CanalAdsConflitoErro("Já existe uma credencial de gestão ativa. A conexão assistida não substitui vínculos existentes.")
        if not alcada_canal_ativa(cfg.config_dir,prov,sessao,"administrar_conta",conta_id=conta_norm):
            raise CanalAdsAcessoNegadoErro("A alçada de configuração foi revogada.")
        if ativa_outra:
            if int(ativa_outra["marca_dona_id"]) != marca_dona_id:
                raise CanalAdsAcessoNegadoErro(
                    f"Já existe uma conta central ativa de {CANAIS_CATALOGO[prov]['rotulo']} em outra marca dona."
                )
            if str(ativa_outra["conta_id"]) != conta_norm:
                bloq_atual = _contar_bloqueios_conta_conn(conn, prov, conta_id=str(ativa_outra["conta_id"]))
                if bloq_atual["total"] > 0:
                    raise CanalAdsConflitoErro(
                        "Troca de conta bloqueada: pause e confirme a pausa de todas as campanhas ativas, "
                        "incertas ou escritas em andamento antes de trocar a conta central."
                    )
                raise CanalAdsConflitoErro(
                    "Desautorize a conta central atual antes de conectar outra conta central para este provedor."
                )

        # Mesmo sem credencial ativa, proíbe trocar para outra conta se outra conta ainda tiver
        # campanhas ativas, incertas não confirmadamente pausadas ou escrita em andamento.
        bloq_outras = _contar_bloqueios_conta_conn(conn, prov, excluir_conta_id=conta_norm)
        if bloq_outras["total"] > 0:
            raise CanalAdsConflitoErro(
                "Troca de conta bloqueada: existem campanhas ativas, incertas ou escritas em andamento "
                "em outra conta deste provedor que ainda não estão confirmadamente pausadas."
            )

        reg_mesma_conta = conn.execute(
            "SELECT id, marca_dona_id FROM ads_canais_credenciais WHERE provedor = ? AND conta_id = ?",
            (prov, conta_norm),
        ).fetchone()
        if reg_mesma_conta and int(reg_mesma_conta["marca_dona_id"]) != marca_dona_id:
            raise CanalAdsAcessoNegadoErro("Esta conta pertence a outra marca dona.")

        # Mesma origem de escrita, leitura e CSV (sob a transação que salva a credencial).
        from app.titularidade_canais import permitido as titular_permitido
        if not titular_permitido(conn, prov, conta_norm, marca_dona_id, config_dir=cfg.config_dir, marca_central=cfg.marca_central, registrar=True):
            raise CanalAdsAcessoNegadoErro("A conta de anúncios não possui titularidade exclusiva desta marca.")
        # Impede reutilização silenciosa do segredo do conector de leitura
        _verificar_anti_reuse_conector_leitura(
            conn,
            key=key,
            provedor=prov,
            marca_dona_id=marca_dona_id,
            conta_norm=conta_norm,
            cred_operacional=cred_limpa,
        )

        conn.execute(
            """
            INSERT INTO ads_canais_credenciais (
                provedor, marca_dona_id, conta_id, nome, credencial_cifrada, credencial_hash, ativo,
                ultimo_teste_em, ultimo_teste_ok, ultimo_teste_detalhe,
                moeda_conta, fuso_conta, status_conta,
                atualizado_por_usuario_id, atualizado_por_username,
                desautorizado_em, desautorizado_por_username,
                criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, NULL, '', '', '', '', ?, ?, NULL, '', ?, ?)
            ON CONFLICT(provedor, conta_id) DO UPDATE SET
                nome = excluded.nome,
                credencial_cifrada = excluded.credencial_cifrada,
                credencial_hash = excluded.credencial_hash,
                ativo = 1,
                ultimo_teste_em = NULL,
                ultimo_teste_ok = NULL,
                ultimo_teste_detalhe = '',
                moeda_conta = '',
                fuso_conta = '',
                status_conta = '',
                atualizado_por_usuario_id = excluded.atualizado_por_usuario_id,
                atualizado_por_username = excluded.atualizado_por_username,
                desautorizado_em = NULL,
                desautorizado_por_username = '',
                atualizado_em = excluded.atualizado_em
            """,
            (
                prov,
                marca_dona_id,
                conta_norm,
                nome_limpo,
                cred_cifrada,
                cred_hash,
                sessao.usuario_id,
                sessao.username,
                agora,
                agora,
            ),
        )

        # Rotação invalida aprovações pendentes, provas de validação anteriores e avança fence_epoch
        camps_afetadas = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM ads_canais_campanhas WHERE provedor = ?",
                (prov,),
            ).fetchall()
        ]
        if camps_afetadas:
            ph = ",".join("?" for _ in camps_afetadas)
            conn.execute(
                f"UPDATE ads_canais_campanhas SET fence_epoch = fence_epoch + 1, atualizado_em = ? WHERE id IN ({ph})",
                [agora, *camps_afetadas],
            )
            _invalidar_aprovacoes_conn(
                conn,
                campanha_ids=camps_afetadas,
                agora=agora,
                motivo="credencial_rotacionada",
            )
            conn.execute(
                f"""
                UPDATE ads_canais_revisoes
                   SET validada_nativa_em = NULL, validada_conta_id = '', validada_cred_hash = '', validada_detalhe = ''
                 WHERE campanha_id IN ({ph})
                """,
                camps_afetadas,
            )

        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="credencial_operacional_salva",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_dona_id,
            detalhe=f"conta={conta_norm} nome={nome_limpo}",
            segredos=segredos,
            clock=clock,
        )

    return {
        "ok": True,
        "provedor": prov,
        "conta_id": conta_norm,
        "nome": nome_limpo,
        "ativa": True,
        "atualizado_em": agora,
    }


def testar_credencial_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_dona_slug: str,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Executa `verificar_conta()` sem criar objetos nem gastar, gravando prova nativa."""
    prov = normalizar_provedor_canal(canal)
    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise CanalAdsNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])

    with connect(cfg.db_path) as conn:
        _exigir_usuario_escopo_conn(conn, sessao, marca_dona_id, papel_minimo="aprovador")
        cred_row, cred_dict = _carregar_credencial_operacional(cfg, conn, provedor=prov)
        if int(cred_row["marca_dona_id"]) != marca_dona_id:
            raise CanalAdsAcessoNegadoErro("Somente a marca dona da conta central pode testar a credencial.")
        conta_norm = str(cred_row["conta_id"])
        if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_norm):
            raise CanalAdsAcessoNegadoErro("Esta ação exige alçada 'administrar_conta' dedicada ao canal.")

    segredos = _extrair_segredos_credencial(cred_dict)
    agora = _iso_from_clock(clock)
    try:
        adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
        resp_bruta = adapter.verificar_conta()
        resp = _validar_retorno_adaptador(
            resp_bruta,
            provedor=prov,
            contexto="Verificação de conta",
            exigir_id=False,
            conta_esperada=conta_norm,
            mutante=False,
            segredos=segredos,
        )
        moeda = str(resp.get("moeda") or resp.get("currency") or "").strip().upper()
        if str(resp.get("conta_id") or "") != conta_norm or moeda != "BRL":
            raise CanalAdsErro(f"Conta configurada em moeda '{moeda}'; o painel opera exclusivamente em BRL.")
        fuso = str(resp.get("fuso") or resp.get("timezone") or resp.get("timezone_name") or "").strip()[:80]
        status_c = str(resp.get("status") or resp.get("account_status") or "ativa").strip()[:40]
        detalhe_ok = sanitizar_texto_canal(
            f"Conta verificada ({status_c}{', ' + moeda if moeda else ''}{', ' + fuso if fuso else ''}).",
            segredos=segredos,
        )
    except Exception as exc:
        erro_norm = _classificar_excecao_adaptador(
            exc, contexto="Verificação de conta", mutante=False, segredos=segredos
        )
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                UPDATE ads_canais_credenciais
                   SET ultimo_teste_em = ?, ultimo_teste_ok = 0, ultimo_teste_detalhe = ?, atualizado_em = ?
                 WHERE id = ? AND ativo = 1 AND credencial_hash = ?
                """,
                (agora, sanitizar_texto_canal(str(erro_norm), segredos=segredos), agora, int(cred_row["id"]), cred_row["credencial_hash"]),
            )
            if cur.rowcount != 1:
                raise CanalAdsConflitoErro("A credencial mudou durante a verificação. Confira a conexão atual.")
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="credencial_teste_falhou",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca_dona_id,
                detalhe=str(erro_norm),
                segredos=segredos,
                clock=clock,
            )
        raise erro_norm from None

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE ads_canais_credenciais
               SET ultimo_teste_em = ?, ultimo_teste_ok = 1, ultimo_teste_detalhe = ?,
                   moeda_conta = ?, fuso_conta = ?, status_conta = ?, atualizado_em = ?
             WHERE id = ? AND ativo = 1 AND credencial_hash = ?
            """,
            (agora, detalhe_ok, moeda or "BRL", fuso, status_c, agora, int(cred_row["id"]), cred_row["credencial_hash"]),
        )
        if cur.rowcount != 1:
            raise CanalAdsConflitoErro("A credencial mudou durante a verificação. Confira a conexão atual.")
        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="credencial_teste_ok",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_dona_id,
            detalhe=detalhe_ok,
            segredos=segredos,
            clock=clock,
        )

    return {
        "ok": True,
        "provedor": prov,
        "conta_id": conta_norm,
        "moeda": moeda or "BRL",
        "fuso": fuso,
        "status": status_c,
        "detalhe": detalhe_ok,
        "testado_em": agora,
    }


def desautorizar_credencial_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_dona_slug: str,
    confirmar_desautorizacao: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Revoga a credencial operacional sem apagar rascunhos/histórico e invalida aprovações pendentes."""
    prov = normalizar_provedor_canal(canal)
    if not confirmar_desautorizacao:
        raise CanalAdsErro("Confirme explicitamente que deseja desautorizar a credencial operacional.")
    marca = obter_marca_por_slug(cfg.db_path, marca_dona_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise CanalAdsNaoEncontradoErro("Marca dona não encontrada ou fora do seu escopo.")
    marca_dona_id = int(marca["id"])
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _exigir_usuario_escopo_conn(conn, sessao, marca_dona_id, papel_minimo="aprovador")
        row = conn.execute(
            """
            SELECT * FROM ads_canais_credenciais
             WHERE provedor = ? AND marca_dona_id = ? AND ativo = 1
            """,
            (prov, marca_dona_id),
        ).fetchone()
        if not row:
            raise CanalAdsNaoEncontradoErro("Credencial operacional ativa não encontrada nesta marca dona.")
        conta_norm = str(row["conta_id"])
        if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_norm):
            raise CanalAdsAcessoNegadoErro("Esta ação exige alçada 'administrar_conta' dedicada ao canal.")

        bloq = _contar_bloqueios_conta_conn(conn, prov, conta_id=conta_norm)
        if bloq["total"] > 0:
            raise CanalAdsConflitoErro(
                "Desconexão bloqueada: existem campanhas ativas, incertas ou escritas em andamento "
                f"(ativas={bloq['ativas']}, incertas={bloq['incertas']}, "
                f"em_andamento={bloq['escrita_em_andamento'] or bloq['ops_em_andamento']}) "
                "que ainda não estão confirmadamente pausadas."
            )
        ativas_count = 0
        conn.execute(
            """
            UPDATE ads_canais_credenciais
               SET ativo = 0,
                   credencial_cifrada = '',
                   credencial_hash = '',
                   ultimo_teste_ok = NULL,
                   desautorizado_em = ?,
                   desautorizado_por_username = ?,
                   atualizado_em = ?
             WHERE id = ?
            """,
            (agora, sessao.username, agora, int(row["id"])),
        )
        camps_afetadas = [
            int(r["id"])
            for r in conn.execute(
                "SELECT id FROM ads_canais_campanhas WHERE provedor = ?",
                (prov,),
            ).fetchall()
        ]
        if camps_afetadas:
            ph = ",".join("?" for _ in camps_afetadas)
            conn.execute(
                f"UPDATE ads_canais_campanhas SET fence_epoch = fence_epoch + 1, atualizado_em = ? WHERE id IN ({ph})",
                [agora, *camps_afetadas],
            )
            _invalidar_aprovacoes_conn(
                conn,
                campanha_ids=camps_afetadas,
                agora=agora,
                motivo="credencial_desautorizada",
            )
        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="credencial_operacional_desautorizada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_dona_id,
            detalhe=f"conta={conta_norm} ativas_no_momento={ativas_count}",
            clock=clock,
        )

    return {
        "ok": True,
        "provedor": prov,
        "conta_id": conta_norm,
        "campanhas_ativas_no_momento": ativas_count,
        "desautorizado_em": agora,
    }


# --- Configuração pública segura (com privacidade total por marca) ---


def obter_configuracao_canal_publica(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_slug: str,
) -> dict[str, Any]:
    """Retorna prontidão e configuração do canal SEM expor credenciais ou conta_id a marcas não donas."""
    prov = normalizar_provedor_canal(canal)
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise CanalAdsNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    marca_id = int(marca["id"])

    pode_admin = alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta")
    pode_verba = alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba")
    contas_habilitadas = listar_contas_canal_habilitadas(cfg.config_dir, prov)

    with connect(cfg.db_path) as conn:
        cred_ativa = _obter_credencial_central_ativa_row(conn, prov)
        dona_info = _resolver_marca_dona_efetiva(conn, prov, cfg.marca_central)
        leitura_row = conn.execute(
            """
            SELECT id, nome, identificador_externo, status_ultimo_sync
              FROM conectores_integracao
             WHERE provedor = ? AND marca_id = ? AND ativo = 1
             ORDER BY id ASC LIMIT 1
            """,
            (prov, marca_id),
        ).fetchone()
        ativas_conta = 0
        if cred_ativa and int(cred_ativa["marca_dona_id"]) == marca_id:
            ativas_conta = _contar_bloqueios_conta_conn(
                conn, prov, conta_id=str(cred_ativa["conta_id"])
            )["total"]

    if dona_info is not None:
        eh_dona = int(dona_info["marca_dona_id"]) == marca_id
    else:
        eh_dona = False

    conta_ativa_id = str(cred_ativa["conta_id"]) if cred_ativa else ""
    conta_ativa_habilitada = bool(conta_ativa_id and conta_canal_habilitada(cfg.config_dir, prov, conta_ativa_id))
    gateway_ativo = bool(cred_ativa and conta_ativa_habilitada)
    gateway_verificado = bool(gateway_ativo and cred_ativa and cred_ativa["ultimo_teste_ok"] == 1)

    motivo_indisp = ""
    if not contas_habilitadas:
        motivo_indisp = (
            f"Nenhuma conta {CANAIS_CATALOGO[prov]['rotulo']} foi habilitada no arquivo privado de alçadas "
            f"(alcadas-ads-canais.json)."
        )
    elif not cred_ativa:
        if eh_dona and pode_admin:
            motivo_indisp = (
                f"Credencial operacional separada de {CANAIS_CATALOGO[prov]['rotulo']} ainda não foi conectada nesta marca dona."
            )
        else:
            motivo_indisp = (
                f"A conta central de {CANAIS_CATALOGO[prov]['rotulo']} ainda não está conectada. "
                "Peça ao administrador da marca dona para configurar a credencial operacional."
            )
    elif not conta_ativa_habilitada:
        motivo_indisp = (
            f"A conta central de {CANAIS_CATALOGO[prov]['rotulo']} foi removida da alçada externa."
        )
    elif not gateway_verificado:
        motivo_indisp = (
            f"A credencial operacional de {CANAIS_CATALOGO[prov]['rotulo']} aguarda verificação sem gasto na marca dona."
        )

    # Privacidade por marca: produto não dono NUNCA recebe conta_id, lista de contas nem detalhes da credencial
    if eh_dona and pode_admin:
        cred_pub = {
            "ativa": bool(cred_ativa),
            "verificada": gateway_verificado,
            "conta_id": conta_ativa_id,
            "nome": str(cred_ativa["nome"]) if cred_ativa else "",
            "moeda_conta": str(cred_ativa["moeda_conta"]) if cred_ativa else "",
            "fuso_conta": str(cred_ativa["fuso_conta"]) if cred_ativa else "",
            "status_conta": str(cred_ativa["status_conta"]) if cred_ativa else "",
            "ultimo_teste_em": cred_ativa["ultimo_teste_em"] if cred_ativa else None,
            "ultimo_teste_ok": bool(cred_ativa["ultimo_teste_ok"] == 1) if (cred_ativa and cred_ativa["ultimo_teste_ok"] is not None) else None,
            "ultimo_teste_detalhe": str(cred_ativa["ultimo_teste_detalhe"]) if cred_ativa else "",
            "atualizado_em": cred_ativa["atualizado_em"] if cred_ativa else None,
            "atualizado_por_username": str(cred_ativa["atualizado_por_username"]) if cred_ativa else "",
        }
        conta_exibicao = conta_ativa_id or (contas_habilitadas[0] if contas_habilitadas else "")
        contas_opcoes = list(contas_habilitadas)
        conector_leitura_nome = str(leitura_row["nome"]) if leitura_row else ""
        conector_leitura_conta = normalizar_conta_canal(prov, str(leitura_row["identificador_externo"])) if leitura_row else ""
    else:
        cred_pub = {
            "ativa": bool(cred_ativa),
            "verificada": gateway_verificado,
        }
        conta_exibicao = "Conta central vinculada" if gateway_ativo else "Sem conta central conectada"
        contas_opcoes = []
        conector_leitura_nome = ""
        conector_leitura_conta = ""

    return {
        "provedor": prov,
        "slug_rota": CANAIS_CATALOGO[prov]["slug_rota"],
        "marca_slug": str(marca["slug"]),
        "eh_dona_conta_central": eh_dona,
        "pode_gerir_credencial": bool(eh_dona and pode_admin),
        "pode_autorizar_verba": bool(pode_verba and (not conta_ativa_id or conta_ativa_habilitada)),
        "gateway_escrita_ativo": gateway_ativo,
        "gateway_verificado": gateway_verificado,
        "conta_id": conta_ativa_id if (eh_dona and pode_admin) else "",
        "conta_id_exibicao": conta_exibicao,
        "conta_ref_hash": _conta_ref_hash(cfg, prov, conta_ativa_id) if conta_ativa_id else "",
        "contas_habilitadas": contas_opcoes,
        "campanhas_ativas_conta": ativas_conta if (eh_dona and pode_admin) else 0,
        "conector_leitura_nome": conector_leitura_nome,
        "conector_leitura_conta": conector_leitura_conta,
        "motivo_indisponibilidade": motivo_indisp,
        "credencial": cred_pub,
    }


# --- Rascunho local, revisões imutáveis e edição ---


def criar_rascunho_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_slug: str,
    nome: str,
    url_destino: str,
    teto_centavos: int,
    inicio: str,
    fim: str,
    detalhes: dict[str, Any],
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cria rascunho local (funciona sem conta conectada; zero chamadas externas)."""
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_editar:
        raise CanalAdsAcessoNegadoErro("Apenas editores ou aprovadores podem criar rascunhos de campanha.")
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise CanalAdsNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    marca_id = int(marca["id"])
    fuso = str(marca["fuso_horario"] or "America/Sao_Paulo")

    nome_limpo = re.sub(r"\s+", " ", str(nome or "")).strip()
    if not (2 <= len(nome_limpo) <= 160):
        raise CanalAdsErro("Nome da campanha deve ter entre 2 e 160 caracteres.")
    url_norm = validar_url_https_canal(url_destino)
    teto_val = validar_teto_centavos(teto_centavos)
    inicio_iso = parse_iso_com_timezone_canal(inicio, fuso_padrao=fuso, campo="início")
    fim_iso = parse_iso_com_timezone_canal(fim, fuso_padrao=fuso, campo="término")
    validar_periodo_canal(inicio_iso, fim_iso)
    detalhes_limpos = validar_detalhes_canal(prov, detalhes)

    spec = montar_spec_campanha(
        marca_slug=str(marca["slug"]),
        nome=nome_limpo,
        url=url_norm,
        inicio=inicio_iso,
        fim=fim_iso,
        teto_centavos=teto_val,
        detalhes=detalhes_limpos,
    )
    fp, spec_json = _calcular_fingerprint_revisao(prov, spec)
    detalhes_json = _canonical_json(detalhes_limpos)
    agora = _iso_from_clock(clock)
    formato = detalhes_limpos["formato"]

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _exigir_usuario_escopo_conn(conn, sessao, marca_id, papel_minimo="editor")
        cred_ativa = _obter_credencial_central_ativa_row(conn, prov)
        marca_dona_id = int(cred_ativa["marca_dona_id"]) if cred_ativa else None
        conta_id = str(cred_ativa["conta_id"]) if cred_ativa else ""

        cur = conn.execute(
            """
            INSERT INTO ads_canais_campanhas (
                provedor, marca_id, marca_dona_id, conta_id, nome, formato, status,
                criado_por_usuario_id, criado_por_username, criado_em, atualizado_em
            ) VALUES (?, ?, ?, ?, ?, ?, 'rascunho', ?, ?, ?, ?)
            """,
            (
                prov,
                marca_id,
                marca_dona_id,
                conta_id,
                nome_limpo,
                formato,
                sessao.usuario_id,
                sessao.username,
                agora,
                agora,
            ),
        )
        campanha_id = int(cur.lastrowid)
        cur_rev = conn.execute(
            """
            INSERT INTO ads_canais_revisoes (
                campanha_id, numero, fingerprint_sha256, spec_canonico_json,
                nome, url_destino, teto_centavos, inicio_iso, fim_iso, detalhes_json,
                criado_por_usuario_id, criado_por_username, criado_em
            ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campanha_id,
                fp,
                spec_json,
                nome_limpo,
                url_norm,
                teto_val,
                inicio_iso,
                fim_iso,
                detalhes_json,
                sessao.usuario_id,
                sessao.username,
                agora,
            ),
        )
        revisao_id = int(cur_rev.lastrowid)
        conn.execute(
            "UPDATE ads_canais_campanhas SET revisao_atual_id = ?, atualizado_em = ? WHERE id = ?",
            (revisao_id, agora, campanha_id),
        )
        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="rascunho_criado",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_id,
            campanha_id=campanha_id,
            revisao_id=revisao_id,
            detalhe=f"formato={formato} teto_centavos={teto_val} fp={fp[:12]}",
            clock=clock,
        )

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": campanha_id,
        "revisao_id": revisao_id,
        "numero": 1,
        "fingerprint_sha256": fp,
        "spec": spec,
    }


def _carregar_campanha_e_revisao_conn(
    conn: sqlite3.Connection,
    sessao: SessaoAtiva,
    *,
    provedor: str,
    campanha_id: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    row = conn.execute(
        """
        SELECT c.*, m.slug AS marca_slug, m.nome AS marca_nome,
               m.fuso_horario AS marca_fuso, m.ativa AS marca_ativa
          FROM ads_canais_campanhas c
          JOIN marcas m ON m.id = c.marca_id
         WHERE c.id = ? AND c.provedor = ?
        """,
        (int(campanha_id), provedor),
    ).fetchone()
    if not row or not int(row["marca_ativa"]) or not sessao.tem_marca(int(row["marca_id"])):
        raise CanalAdsNaoEncontradoErro("Campanha não encontrada ou fora do seu escopo.")
    rev = conn.execute(
        "SELECT * FROM ads_canais_revisoes WHERE id = ? AND campanha_id = ?",
        (int(row["revisao_atual_id"]), int(row["id"])),
    ).fetchone()
    if not rev:
        raise CanalAdsNaoEncontradoErro("Revisão atual da campanha não encontrada.")
    marca = {
        "id": int(row["marca_id"]),
        "slug": str(row["marca_slug"]),
        "nome": str(row["marca_nome"]),
        "fuso_horario": str(row["marca_fuso"] or "America/Sao_Paulo"),
    }
    return dict(row), dict(rev), marca


def editar_rascunho_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    nome: str | None = None,
    url_destino: str | None = None,
    teto_centavos: int | None = None,
    inicio: str | None = None,
    fim: str | None = None,
    detalhes: dict[str, Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Edita rascunho local criando nova revisão imutável r(N+1) e invalidando aprovações pendentes."""
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_editar:
        raise CanalAdsAcessoNegadoErro("Apenas editores ou aprovadores podem editar rascunhos.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="editor")

            if camp["campanha_nativa_id"] or camp["status"] not in ("rascunho", "erro"):
                raise CanalAdsConflitoErro(
                    "Somente rascunhos locais ainda não publicados podem ser editados. "
                    "Campanhas já criadas no provedor permanecem imutáveis neste fluxo."
                )

            fuso = marca["fuso_horario"]
            novo_nome = re.sub(r"\s+", " ", str(nome if nome is not None else rev["nome"])).strip()
            if not (2 <= len(novo_nome) <= 160):
                raise CanalAdsErro("Nome da campanha deve ter entre 2 e 160 caracteres.")
            nova_url = validar_url_https_canal(url_destino if url_destino is not None else str(rev["url_destino"]))
            novo_teto = validar_teto_centavos(teto_centavos if teto_centavos is not None else int(rev["teto_centavos"]))
            novo_inicio = parse_iso_com_timezone_canal(
                inicio if inicio is not None else str(rev["inicio_iso"]),
                fuso_padrao=fuso,
                campo="início",
            )
            novo_fim = parse_iso_com_timezone_canal(
                fim if fim is not None else str(rev["fim_iso"]),
                fuso_padrao=fuso,
                campo="término",
            )
            validar_periodo_canal(novo_inicio, novo_fim)

            det_atual = json.loads(str(rev["detalhes_json"] or "{}"))
            det_novo = validar_detalhes_canal(prov, detalhes if detalhes is not None else det_atual)

            spec = montar_spec_campanha(
                marca_slug=marca["slug"],
                nome=novo_nome,
                url=nova_url,
                inicio=novo_inicio,
                fim=novo_fim,
                teto_centavos=novo_teto,
                detalhes=det_novo,
            )
            fp, spec_json = _calcular_fingerprint_revisao(prov, spec)
            if hmac.compare_digest(fp, str(rev["fingerprint_sha256"])):
                return {
                    "ok": True,
                    "idempotente": True,
                    "campanha_id": int(camp["id"]),
                    "revisao_id": int(rev["id"]),
                    "numero": int(rev["numero"]),
                    "fingerprint_sha256": fp,
                }

            novo_num = int(rev["numero"]) + 1
            cur_rev = conn.execute(
                """
                INSERT INTO ads_canais_revisoes (
                    campanha_id, numero, fingerprint_sha256, spec_canonico_json,
                    nome, url_destino, teto_centavos, inicio_iso, fim_iso, detalhes_json,
                    criado_por_usuario_id, criado_por_username, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    novo_num,
                    fp,
                    spec_json,
                    novo_nome,
                    nova_url,
                    novo_teto,
                    novo_inicio,
                    novo_fim,
                    _canonical_json(det_novo),
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            nova_rev_id = int(cur_rev.lastrowid)
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET nome = ?, revisao_atual_id = ?, status = 'rascunho',
                       fence_epoch = fence_epoch + 1, pendente_motivo = '', atualizado_em = ?
                 WHERE id = ?
                """,
                (novo_nome, nova_rev_id, agora, int(camp["id"])),
            )
            invalidadas = _invalidar_aprovacoes_conn(
                conn,
                campanha_ids=[int(camp["id"])],
                agora=agora,
                motivo="revisao_editada",
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="revisao_criada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=nova_rev_id,
                detalhe=f"r{novo_num} fp={fp[:12]} aprovacoes_invalidadas={invalidadas}",
                clock=clock,
            )

    return {
        "ok": True,
        "idempotente": False,
        "campanha_id": int(camp["id"]),
        "revisao_id": nova_rev_id,
        "numero": novo_num,
        "fingerprint_sha256": fp,
        "aprovacoes_invalidadas": invalidadas,
    }


# --- Validação nativa (prova pré-publicação sem criar nem gastar) ---


def validar_revisao_no_provedor(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Executa `adapter.validar(spec)` sem criar objetos e grava a prova nativa na revisão."""
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_editar:
        raise CanalAdsAcessoNegadoErro("Apenas editores ou aprovadores podem validar a revisão no provedor.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="editor")
            if camp["campanha_nativa_id"]:
                raise CanalAdsConflitoErro("Campanha já foi publicada no provedor; use Inspecionar status.")
            validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)
            cred_row, cred_dict = _carregar_credencial_operacional(
                cfg, conn, provedor=prov, exigir_verificada=True
            )
            conta_norm = str(cred_row["conta_id"])
            cred_hash = str(cred_row["credencial_hash"])
            spec = json.loads(str(rev["spec_canonico_json"]))

        segredos = _extrair_segredos_credencial(cred_dict)
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp_bruta = adapter.validar(spec)
            resp = _validar_retorno_adaptador(
                resp_bruta,
                provedor=prov,
                contexto="Validação nativa da revisão",
                exigir_id=False,
                conta_esperada=conta_norm,
                mutante=False,
                segredos=segredos,
            )
            detalhe_ok = sanitizar_texto_canal(
                str(resp.get("detalhe") or resp.get("mensagem") or "Validação nativa confirmada sem criação."),
                segredos=segredos,
            )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Validação nativa da revisão", mutante=False, segredos=segredos
            )
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="validacao_nativa_falhou",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    detalhe=str(erro_norm),
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE ads_canais_revisoes
                   SET validada_nativa_em = ?, validada_conta_id = ?,
                       validada_cred_hash = ?, validada_detalhe = ?
                 WHERE id = ?
                """,
                (agora, conta_norm, cred_hash, detalhe_ok, int(rev["id"])),
            )
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET marca_dona_id = ?, conta_id = ?, atualizado_em = ?
                 WHERE id = ? AND (campanha_nativa_id IS NULL OR campanha_nativa_id = '')
                """,
                (int(cred_row["marca_dona_id"]), conta_norm, agora, int(camp["id"])),
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="validacao_nativa_ok",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                detalhe=f"r{rev['numero']} fp={str(rev['fingerprint_sha256'])[:12]} {detalhe_ok}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": True,
        "campanha_id": int(camp["id"]),
        "revisao_id": int(rev["id"]),
        "validada_em": agora,
        "detalhe": detalhe_ok,
    }


# --- Aprovação explícita (alçada dedicada de verba) ---


def _tem_prova_nativa_revisao(rev: dict[str, Any], cred_row: dict[str, Any]) -> bool:
    return bool(
        cred_row.get("ultimo_teste_ok") == 1
        and rev.get("validada_nativa_em")
        and str(rev.get("validada_conta_id") or "") == str(cred_row.get("conta_id") or "")
        and hmac.compare_digest(
            str(rev.get("validada_cred_hash") or ""),
            str(cred_row.get("credencial_hash") or ""),
        )
        and bool(cred_row.get("credencial_hash"))
    )


def aprovar_operacao_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    acao: str,
    marca_slug: str,
    teto_centavos: int,
    inicio_iso: str,
    fim_iso: str,
    conta_id: str = "",
    conta_ref_hash: str = "",
    confirmar_explicitamente: bool = False,
    confirmacao_texto: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra aprovação explícita do humano da alçada (`autorizar_verba`) vinculada a revisão+teto+período."""
    prov = normalizar_provedor_canal(canal)
    acao_limpa = (acao or "").strip().lower()
    if acao_limpa not in ("publicar_pausada", "ativar", "retomar"):
        raise CanalAdsErro("Ação de aprovação inválida.")
    if not confirmar_explicitamente:
        raise CanalAdsErro("Marque a confirmação explícita de revisão, teto e período para aprovar.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            cred_row, _ = _carregar_credencial_operacional(
                cfg,
                conn,
                provedor=prov,
                exigir_verificada=True,
                conta_esperada=str(camp["conta_id"]) if camp["campanha_nativa_id"] else None,
            )
            conta_norm = str(cred_row["conta_id"])
            if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm):
                raise CanalAdsAcessoNegadoErro(
                    f"Somente o humano com alçada 'autorizar_verba' em {CANAIS_CATALOGO[prov]['rotulo']} pode aprovar publicação ou gasto."
                )

            # Conferência exata dos campos confirmados
            if int(revisao_id) != int(rev["id"]) or not hmac.compare_digest(
                str(fingerprint_sha256 or "").strip(),
                str(rev["fingerprint_sha256"]),
            ):
                raise CanalAdsConflitoErro("A revisão ou o fingerprint da campanha mudou. Recarregue e revise novamente.")
            if (marca_slug or "").strip() != marca["slug"]:
                raise CanalAdsConflitoErro("A marca confirmada não corresponde à campanha.")
            if int(teto_centavos) != int(rev["teto_centavos"]):
                raise CanalAdsConflitoErro("O teto em centavos confirmado não corresponde à revisão atual.")
            if (inicio_iso or "").strip() != str(rev["inicio_iso"]) or (fim_iso or "").strip() != str(rev["fim_iso"]):
                raise CanalAdsConflitoErro("O período confirmado não corresponde à revisão atual.")

            # Valida referência da conta sem expor conta_id a produto não dono
            eh_dona = int(cred_row["marca_dona_id"]) == marca["id"]
            esperado_hash = _conta_ref_hash(cfg, prov, conta_norm)
            conta_inf = normalizar_conta_canal(prov, conta_id)
            hash_inf = (conta_ref_hash or "").strip()
            if eh_dona and conta_inf:
                if conta_inf != conta_norm:
                    raise CanalAdsConflitoErro("A conta central confirmada diverge da conta ativa.")
            elif hash_inf:
                if not hmac.compare_digest(hash_inf, esperado_hash):
                    raise CanalAdsConflitoErro("A referência da conta central mudou. Recarregue antes de aprovar.")
            else:
                raise CanalAdsConflitoErro("Confirmação da conta central ausente.")

            validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

            if acao_limpa == "publicar_pausada":
                if camp["campanha_nativa_id"] or camp["status"] != "rascunho":
                    raise CanalAdsConflitoErro("Aprovação de publicação pausada exige campanha em rascunho local.")
                if not _tem_prova_nativa_revisao(rev, cred_row):
                    raise CanalAdsConflitoErro(
                        "Publicação bloqueada sem prova nativa: execute 'Validar no provedor' para a revisão atual antes de aprovar."
                    )
            else:
                if not camp["campanha_nativa_id"] or camp["status"] != "pausada":
                    raise CanalAdsConflitoErro("Ativação/retomada exige campanha publicada e atualmente pausada.")

            # Idempotência de aprovação vigente já registrada para os mesmos parâmetros/epochs
            existente = conn.execute(
                """
                SELECT * FROM ads_canais_aprovacoes
                 WHERE campanha_id = ? AND revisao_id = ? AND acao = ?
                   AND fingerprint_sha256 = ? AND conta_id = ?
                   AND fence_epoch = ? AND pausa_epoch = ?
                   AND consumida_em IS NULL AND invalidada_em IS NULL
                 ORDER BY id DESC LIMIT 1
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    acao_limpa,
                    str(rev["fingerprint_sha256"]),
                    conta_norm,
                    int(camp["fence_epoch"]),
                    int(camp["pausa_epoch"]),
                ),
            ).fetchone()
            motivo_queda = ok_de_anuncio_caiu(cfg, conn, existente, clock()) if existente else ""
            if motivo_queda:
                conn.execute(
                    "UPDATE ads_canais_aprovacoes SET invalidada_em = ?, invalidada_motivo = ? WHERE id = ?",
                    (agora, motivo_queda[:120], int(existente["id"])),
                )
                existente = None
            if existente:
                return {
                    "ok": True,
                    "idempotente": True,
                    "aprovacao_id": int(existente["id"]),
                    "acao": acao_limpa,
                }

            cur = conn.execute(
                """
                INSERT INTO ads_canais_aprovacoes (
                    campanha_id, revisao_id, provedor, fingerprint_sha256, acao,
                    conta_id, marca_id, teto_centavos, inicio_iso, fim_iso,
                    aprovado_por_usuario_id, aprovado_por_username, confirmacao_texto,
                    aprovado_em, fence_epoch, pausa_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    prov,
                    str(rev["fingerprint_sha256"]),
                    acao_limpa,
                    conta_norm,
                    marca["id"],
                    int(rev["teto_centavos"]),
                    str(rev["inicio_iso"]),
                    str(rev["fim_iso"]),
                    sessao.usuario_id,
                    sessao.username,
                    sanitizar_texto_canal(confirmacao_texto or f"{acao_limpa}:r{rev['numero']}")[:200],
                    agora,
                    int(camp["fence_epoch"]),
                    int(camp["pausa_epoch"]),
                ),
            )
            aprovacao_id = int(cur.lastrowid)
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="aprovacao_registrada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                detalhe=f"aprovacao_id={aprovacao_id} acao={acao_limpa} teto_centavos={rev['teto_centavos']}",
                clock=clock,
            )

    return {
        "ok": True,
        "idempotente": False,
        "aprovacao_id": aprovacao_id,
        "acao": acao_limpa,
    }


def _validar_aprovacao_vigente_conn(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    agora_ts: float | None,
    camp: dict[str, Any],
    rev: dict[str, Any],
    conta_norm: str,
    acoes_aceitas: tuple[str, ...],
    aprovacao_id: int | None,
) -> dict[str, Any]:
    if aprovacao_id is None or int(aprovacao_id) <= 0:
        raise CanalAdsConflitoErro("Esta ação exige uma aprovação explícita vigente vinculada à revisão atual.")
    row = conn.execute(
        "SELECT * FROM ads_canais_aprovacoes WHERE id = ? AND campanha_id = ?",
        (int(aprovacao_id), int(camp["id"])),
    ).fetchone()
    if not row:
        raise CanalAdsConflitoErro("Aprovação informada não encontrada para esta campanha.")
    if row["consumida_em"] is not None:
        raise CanalAdsConflitoErro("Esta aprovação já foi consumida por uma execução anterior.")
    if row["invalidada_em"] is not None:
        raise CanalAdsConflitoErro(
            f"Esta aprovação foi invalidada ({row['invalidada_motivo'] or 'alteração posterior'}). Aprove novamente."
        )
    if str(row["acao"]) not in acoes_aceitas:
        raise CanalAdsConflitoErro("A aprovação selecionada não corresponde à ação solicitada.")
    if (
        int(row["revisao_id"]) != int(rev["id"])
        or not hmac.compare_digest(str(row["fingerprint_sha256"]), str(rev["fingerprint_sha256"]))
        or str(row["conta_id"]) != conta_norm
        or int(row["marca_id"]) != int(camp["marca_id"])
        or int(row["teto_centavos"]) != int(rev["teto_centavos"])
        or str(row["inicio_iso"]) != str(rev["inicio_iso"])
        or str(row["fim_iso"]) != str(rev["fim_iso"])
        or int(row["fence_epoch"]) != int(camp["fence_epoch"])
        or int(row["pausa_epoch"]) != int(camp["pausa_epoch"])
    ):
        raise CanalAdsConflitoErro(
            "A aprovação não bate mais com a revisão, conta, teto, período ou estado atual. Registre nova aprovação."
        )
    motivo = ok_de_anuncio_caiu(cfg, conn, row, agora_ts)
    if motivo:
        raise CanalAdsConflitoErro(motivo)
    return dict(row)


def _auto_atribuir_campanha_conn(
    conn: sqlite3.Connection,
    *,
    provedor: str,
    marca_dona_id: int,
    conta_id: str,
    campanha_nativa_id: str,
    marca_destino_id: int,
    sessao: SessaoAtiva,
    agora: str,
) -> None:
    """Registra atribuição por ID nativo em `trafego_campanha_atribuicoes` sem duplicar despesas."""
    conta_norm = normalizar_conta_id_midia(provedor, conta_id)
    camp_norm = normalizar_campanha_id_midia(campanha_nativa_id)
    if not conta_norm or not camp_norm:
        return
    conn.execute(
        """
        INSERT INTO trafego_campanha_atribuicoes (
            marca_origem_id, plataforma, conta_id, campanha_id,
            marca_destino_id, atualizado_por_usuario_id, atualizado_por_username,
            criado_em, atualizado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(marca_origem_id, plataforma, conta_id, campanha_id) DO UPDATE SET
            marca_destino_id = excluded.marca_destino_id,
            atualizado_por_usuario_id = excluded.atualizado_por_usuario_id,
            atualizado_por_username = excluded.atualizado_por_username,
            atualizado_em = excluded.atualizado_em
        """,
        (
            int(marca_dona_id),
            provedor,
            conta_norm,
            camp_norm,
            int(marca_destino_id),
            sessao.usuario_id,
            sessao.username,
            agora,
            agora,
        ),
    )


# --- Operações remotas governadas (publicar_pausada, ativar, pausar, inspecionar, metricas) ---


def _carregar_recibo_persistido(camp: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Carrega ID nativo e recibo EXCLUSIVAMENTE do banco (nunca de entrada do navegador)."""
    nativo_id = str(camp.get("campanha_nativa_id") or "").strip()
    if not nativo_id:
        raise CanalAdsConflitoErro("Campanha ainda não possui ID nativo confirmado no provedor.")
    try:
        recibo = json.loads(str(camp.get("recibo_nativo_json") or "{}"))
        if not isinstance(recibo, dict):
            recibo = {}
    except ValueError:
        recibo = {}
    recibo["id"] = nativo_id
    return nativo_id, recibo


def _id_nativo_valido_str(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    limpo = raw.strip()
    if not limpo or not _ID_NATIVO_RE.fullmatch(limpo):
        return ""
    if _SECRET_REDACT_RE.search(limpo):
        return ""
    return limpo


def _extrair_prova_parcial_criacao(
    cfg: AppConfig,
    *,
    resp_bruta: Any,
    provedor: str,
    conta_norm: str,
    marca_id: int,
    campanha_local_id: int,
    revisao_id: int,
    operacao_id: int,
    fingerprint_sha256: str,
    detalhe_err: str,
    registrado_em: str,
    segredos: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Extrai etapa, IDs nativos reconhecidos e prova sanitizada de criação parcial/ambígua.

    Falha fechado (descarta IDs) se a resposta indicar conta divergente ou IDs conflitantes.
    Jamais grava segredos.
    """
    conta_ref = _conta_ref_hash(cfg, provedor, conta_norm)
    etapa = "chamada_remota_ambigua"
    codigo = "erro_ambiguo"
    parcial_flag = False
    conta_divergente = False
    campanha_pai_id = ""
    ids_nativos: dict[str, str] = {}

    if isinstance(resp_bruta, Mapping):
        parcial_flag = bool(resp_bruta.get("parcial"))
        etapa_raw = resp_bruta.get("etapa_falha") or resp_bruta.get("etapa")
        if isinstance(etapa_raw, str) and etapa_raw.strip():
            etapa = sanitizar_texto_canal(etapa_raw.strip(), segredos=segredos)[:80]
        else:
            cod_et = str(resp_bruta.get("codigo") or resp_bruta.get("codigo_erro") or "").strip()
            etapa = sanitizar_texto_canal(cod_et or "publicar_pausada", segredos=segredos)[:80]
        cod_raw = resp_bruta.get("codigo") or resp_bruta.get("codigo_erro") or resp_bruta.get("code")
        if isinstance(cod_raw, str) and cod_raw.strip():
            codigo = sanitizar_texto_canal(cod_raw.strip(), segredos=segredos)[:80]

        rec_raw = resp_bruta.get("recibo") if isinstance(resp_bruta.get("recibo"), Mapping) else {}
        if bool(resp_bruta.get("conta_divergente")) or codigo == "conta_divergente":
            conta_divergente = True
        for bloco in (resp_bruta, rec_raw):
            if not isinstance(bloco, Mapping):
                continue
            for campo_c in ("conta_id", "account_id", "customer_id", "advertiser_id"):
                val_c = bloco.get(campo_c)
                if val_c is not None and str(val_c).strip() != "":
                    if normalizar_conta_canal(provedor, str(val_c)) != conta_norm:
                        conta_divergente = True
                        break
            if conta_divergente:
                break

        if not conta_divergente:
            cands_pai: set[str] = set()
            for bloco in (resp_bruta, rec_raw):
                if not isinstance(bloco, Mapping):
                    continue
                for k_pai in ("id", "campanha_id", "campaign_id"):
                    v = _id_nativo_valido_str(bloco.get(k_pai))
                    if v:
                        cands_pai.add(v)
            if len(cands_pai) == 1:
                campanha_pai_id = next(iter(cands_pai))
                ids_nativos["campanha_id"] = campanha_pai_id

            mapeamento_ids = (
                ("orcamento_id", ("orcamento_id", "budget_id")),
                ("grupo_id", ("adgroup_id", "grupo_id", "ad_group_id")),
                ("anuncio_id", ("ad_id", "anuncio_id")),
            )
            for chave_dest, campos_src in mapeamento_ids:
                cands: set[str] = set()
                for bloco in (resp_bruta, rec_raw):
                    if not isinstance(bloco, Mapping):
                        continue
                    for k_src in campos_src:
                        v = _id_nativo_valido_str(bloco.get(k_src))
                        if v:
                            cands.add(v)
                if len(cands) == 1:
                    ids_nativos[chave_dest] = next(iter(cands))

    return {
        "tipo": "criacao_parcial_ambigua",
        "versao": 1,
        "provedor": provedor,
        "conta_id": conta_norm,
        "conta_ref": conta_ref,
        "marca_id": int(marca_id),
        "campanha_local_id": int(campanha_local_id),
        "revisao_id": int(revisao_id),
        "operacao_id": int(operacao_id),
        "fingerprint_sha256": str(fingerprint_sha256),
        "etapa": etapa,
        "codigo": codigo,
        "parcial": parcial_flag,
        "incerto": True,
        "conta_divergente": conta_divergente,
        "campanha_pai_id": campanha_pai_id,
        "ids_nativos": ids_nativos,
        "contencao_pai_confirmada_pausada": False,
        "contencao_pai_status": "",
        "contencao_pai_em": None,
        "contencao_pai_por_username": "",
        "inspecao_pai_status": "",
        "inspecao_pai_em": None,
        "registrado_em": registrado_em,
        "motivo": sanitizar_texto_canal(detalhe_err, segredos=segredos),
    }


def _carregar_prova_parcial_persistida(
    camp: Mapping[str, Any],
    *,
    provedor: str,
    conta_norm: str,
    marca_id: int,
) -> dict[str, Any] | None:
    """Carrega prova de criação parcial EXCLUSIVAMENTE do banco validando provedor+conta+marca+campanha."""
    try:
        rec = json.loads(str(camp.get("recibo_nativo_json") or "{}"))
    except ValueError:
        return None
    if not isinstance(rec, Mapping):
        return None
    parcial = rec.get("criacao_parcial")
    if not isinstance(parcial, Mapping):
        return None
    if (
        str(parcial.get("tipo") or "") != "criacao_parcial_ambigua"
        or str(parcial.get("provedor") or "") != provedor
        or str(parcial.get("conta_id") or "") != conta_norm
        or int(parcial.get("marca_id") or 0) != int(marca_id)
        or int(parcial.get("campanha_local_id") or 0) != int(camp.get("id") or 0)
    ):
        return None
    return dict(parcial)


def _formatar_resumo_prova_parcial(prova: Mapping[str, Any]) -> str:
    ids = prova.get("ids_nativos") if isinstance(prova.get("ids_nativos"), Mapping) else {}
    ids_txt = ",".join(f"{k}={v}" for k, v in sorted(ids.items()) if v) or "nenhum"
    pai = str(prova.get("campanha_pai_id") or "") or "desconhecido"
    return (
        f"provedor={prova.get('provedor')} conta_ref={prova.get('conta_ref')} "
        f"marca_id={prova.get('marca_id')} rev={prova.get('revisao_id')} "
        f"op={prova.get('operacao_id')} etapa={prova.get('etapa')} "
        f"pai_id={pai} ids=[{ids_txt}]"
    )


def _verificar_contexto_ativacao_conn(
    cfg: AppConfig,
    conn: sqlite3.Connection,
    *,
    sessao: SessaoAtiva,
    provedor: str,
    marca: Mapping[str, Any],
    camp_id: int,
    rev: Mapping[str, Any],
    id_nativo: str,
    conta_norm: str,
    cred_id: int,
    cred_cifrada_esperada: str,
    cred_hash_esperado: str,
    aprov_id: int,
    op_id: int,
    fence_esperado: int,
    pausa_esperada: int,
    clock: Callable[[], float],
) -> tuple[bool, str, type[Exception]]:
    """Revalida integralmente usuário ativo, papel, marca, alçada, credencial, aprovação, janela e fence."""
    try:
        _exigir_usuario_escopo_conn(conn, sessao, int(marca["id"]), papel_minimo="aprovador")
    except CanalAdsAcessoNegadoErro as exc:
        return False, str(exc), CanalAdsAcessoNegadoErro

    if not alcada_canal_ativa(cfg.config_dir, provedor, sessao, "autorizar_verba", conta_id=conta_norm):
        return (
            False,
            f"Alçada 'autorizar_verba' ou conta habilitada em {CANAIS_CATALOGO[provedor]['rotulo']} foi revogada.",
            CanalAdsAcessoNegadoErro,
        )

    cred_re = conn.execute(
        """
        SELECT id, conta_id, credencial_cifrada, credencial_hash, ativo, ultimo_teste_ok
          FROM ads_canais_credenciais
         WHERE id = ?
        """,
        (int(cred_id),),
    ).fetchone()
    if (
        not cred_re
        or int(cred_re["ativo"]) != 1
        or int(cred_re["ultimo_teste_ok"] or 0) != 1
        or normalizar_conta_canal(provedor, str(cred_re["conta_id"])) != conta_norm
        or not hmac.compare_digest(str(cred_re["credencial_cifrada"]), cred_cifrada_esperada)
        or not hmac.compare_digest(str(cred_re["credencial_hash"]), cred_hash_esperado)
    ):
        return (
            False,
            "Credencial operacional foi alterada, desautorizada ou perdeu a verificação.",
            CanalAdsConflitoErro,
        )

    camp_re = conn.execute(
        """
        SELECT id, status, operacao_ativa_id, fence_epoch, pausa_epoch,
               revisao_atual_id, revisao_publicada_id, campanha_nativa_id, conta_id
          FROM ads_canais_campanhas
         WHERE id = ?
        """,
        (int(camp_id),),
    ).fetchone()
    if (
        not camp_re
        or str(camp_re["status"]) != "ativando"
        or camp_re["operacao_ativa_id"] != op_id
        or int(camp_re["fence_epoch"]) != fence_esperado
        or int(camp_re["pausa_epoch"]) != pausa_esperada
        or int(camp_re["revisao_atual_id"] or 0) != int(rev["id"])
        or int(camp_re["revisao_publicada_id"] or 0) != int(rev["id"])
        or str(camp_re["campanha_nativa_id"] or "") != id_nativo
        or normalizar_conta_canal(provedor, str(camp_re["conta_id"] or "")) != conta_norm
    ):
        return (
            False,
            "Fence, revisão ou estado da campanha foi alterado concorrentemente.",
            CanalAdsConflitoErro,
        )

    try:
        _validar_aprovacao_vigente_conn(
            cfg,
            conn,
            agora_ts=None,
            camp={
                "id": int(camp_id),
                "marca_id": int(marca["id"]),
                "fence_epoch": fence_esperado,
                "pausa_epoch": pausa_esperada,
            },
            rev=dict(rev),
            conta_norm=conta_norm,
            acoes_aceitas=("ativar", "retomar"),
            aprovacao_id=aprov_id,
        )
    except CanalAdsErro as exc:
        return False, str(exc), CanalAdsConflitoErro

    try:
        validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)
    except CanalAdsErro as exc:
        return False, str(exc), CanalAdsConflitoErro

    return True, "", CanalAdsConflitoErro


def _conter_e_conferir_pai_pos_revogacao(
    cfg: AppConfig,
    *,
    adapter: Any,
    provedor: str,
    conta_norm: str,
    id_nativo: str,
    camp_id: int,
    rev_id: int,
    marca_id: int,
    op_id: int,
    sessao: SessaoAtiva,
    motivo_revogacao: str,
    segredos: tuple[str, ...],
    clock: Callable[[], float],
) -> tuple[bool, str]:
    """Tenta conter a campanha pai conhecida e conferir pausa após revogação durante escrita."""
    status_esperado = _STATUS_PAI_PAUSADO_POR_PROVEDOR[provedor]
    confirmada = False
    status_conferido = ""
    erro_contencao = ""
    try:
        resp_cont = _validar_retorno_campanha_pai(
            adapter.conter_campanha_pai(id_nativo),
            provedor=provedor,
            conta_norm=conta_norm,
            campanha_pai_id=id_nativo,
            exigir_pausado=True,
            contexto="Contenção pós-revogação",
            segredos=segredos,
        )
        resp_insp = _validar_retorno_campanha_pai(
            adapter.inspecionar_campanha_pai(id_nativo),
            provedor=provedor,
            conta_norm=conta_norm,
            campanha_pai_id=id_nativo,
            exigir_pausado=True,
            contexto="Conferência de contenção pós-revogação",
            segredos=segredos,
        )
        status_conferido = str(resp_insp.get("status") or resp_cont.get("status") or "").strip().upper()
        confirmada = status_conferido == status_esperado
        if not confirmada:
            erro_contencao = f"Conferência não confirmou '{status_esperado}' (recebido '{status_conferido}')."
    except Exception as exc:
        erro_norm = _classificar_excecao_adaptador(
            exc, contexto="Contenção pós-revogação", mutante=True, segredos=segredos
        )
        erro_contencao = sanitizar_texto_canal(str(erro_norm), segredos=segredos)

    fim_cont = _iso_from_clock(clock)
    prova_contencao = {
        "confirmada_pausada": confirmada,
        "provedor": provedor,
        "conta_id": conta_norm,
        "conta_ref": _conta_ref_hash(cfg, provedor, conta_norm),
        "id": id_nativo,
        "status": status_conferido,
        "conferido_em": fim_cont,
        "motivo_revogacao": sanitizar_texto_canal(motivo_revogacao, segredos=segredos),
        "erro": erro_contencao,
    }
    motivo_final = (
        f"Revogação durante ativação ({motivo_revogacao}); campanha pai {id_nativo} contida e confirmada como {status_conferido}. Nunca selada ativa."
        if confirmada
        else f"Revogação durante ativação ({motivo_revogacao}); falha ao confirmar contenção da campanha pai {id_nativo}: {erro_contencao}. Confira externamente."
    )
    motivo_final_san = sanitizar_texto_canal(motivo_final, segredos=segredos)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row_est = conn.execute(
            "SELECT ultimo_estado_remoto_json FROM ads_canais_campanhas WHERE id = ?",
            (int(camp_id),),
        ).fetchone()
        try:
            est_atual = json.loads(str(row_est["ultimo_estado_remoto_json"] or "{}")) if row_est else {}
            if not isinstance(est_atual, dict):
                est_atual = {}
        except ValueError:
            est_atual = {}
        est_atual["contencao_revogacao"] = prova_contencao
        est_atual["status"] = status_conferido if confirmada else "PENDENTE_CONCILIACAO"
        est_atual["incerto"] = True

        if confirmada:
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                       ultima_pausa_confirmada_em = ?, pendente_motivo = ?,
                       ultimo_estado_remoto_json = ?, ultimo_estado_em = ?, atualizado_em = ?
                 WHERE id = ?
                """,
                (fim_cont, motivo_final_san, _canonical_json(est_atual), fim_cont, fim_cont, int(camp_id)),
            )
        else:
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                       pendente_motivo = ?, ultimo_estado_remoto_json = ?,
                       ultimo_estado_em = ?, atualizado_em = ?
                 WHERE id = ?
                """,
                (motivo_final_san, _canonical_json(est_atual), fim_cont, fim_cont, int(camp_id)),
            )
        _registrar_auditoria(
            conn,
            provedor=provedor,
            evento="contencao_pos_revogacao_confirmada" if confirmada else "contencao_pos_revogacao_falhou",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca_id,
            campanha_id=camp_id,
            revisao_id=rev_id,
            operacao_id=op_id,
            detalhe=f"pai_id={id_nativo} status={status_conferido or 'falha'} {erro_contencao}".strip(),
            segredos=segredos,
            clock=clock,
        )
    return confirmada, motivo_final_san


def publicar_campanha_pausada_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int | None,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Publica campanha em estado PAUSADO exigindo prova nativa + aprovação explícita, sem retries em incerteza."""
    prov = normalizar_provedor_canal(canal)
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            cred_row, cred_dict = _carregar_credencial_operacional(
                cfg, conn, provedor=prov, exigir_verificada=True
            )
            conta_norm = str(cred_row["conta_id"])
            marca_dona_id = int(cred_row["marca_dona_id"])

            if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm):
                raise CanalAdsAcessoNegadoErro(
                    f"Somente o humano com alçada 'autorizar_verba' em {CANAIS_CATALOGO[prov]['rotulo']} pode publicar."
                )

            if camp["status"] == "pendente_conciliacao":
                raise CanalAdsConflitoErro(
                    "Campanha em conciliação pendente após erro incerto; retry automático está bloqueado."
                )
            if camp["campanha_nativa_id"] or camp["status"] != "rascunho":
                raise CanalAdsConflitoErro("Somente campanhas em rascunho local ainda não criadas podem ser publicadas.")

            # Impede retry se já houve operação incerta anterior para esta campanha
            op_incerta = conn.execute(
                """
                SELECT id FROM ads_canais_operacoes
                 WHERE campanha_id = ? AND acao = 'publicar_pausada' AND status IN ('em_andamento', 'incerta')
                 LIMIT 1
                """,
                (int(camp["id"]),),
            ).fetchone()
            if op_incerta:
                raise CanalAdsConflitoErro(
                    "Existe operação de publicação incerta anterior; reenvio bloqueado para evitar duplicação."
                )

            if int(revisao_id) != int(rev["id"]) or not hmac.compare_digest(
                str(fingerprint_sha256 or "").strip(), str(rev["fingerprint_sha256"])
            ):
                raise CanalAdsConflitoErro("Revisão ou fingerprint divergem da revisão atual.")

            validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

            if not _tem_prova_nativa_revisao(rev, cred_row):
                raise CanalAdsConflitoErro(
                    "Publicação bloqueada: falta prova nativa ('Testar conexão' + 'Validar no provedor' na revisão atual)."
                )

            aprov = _validar_aprovacao_vigente_conn(
                cfg,
                conn,
                agora_ts=clock(),
                camp=camp,
                rev=rev,
                conta_norm=conta_norm,
                acoes_aceitas=("publicar_pausada",),
                aprovacao_id=aprovacao_id,
            )

            chave_idem = f"{prov}:pub:{camp['id']}:r{rev['id']}:ap{aprov['id']}:fe{camp['fence_epoch']}"
            cur_op = conn.execute(
                """
                INSERT INTO ads_canais_operacoes (
                    campanha_id, revisao_id, provedor, fingerprint_sha256, aprovacao_id,
                    acao, chave_idempotencia, status, detalhe, usuario_id, username, iniciado_em
                ) VALUES (?, ?, ?, ?, ?, 'publicar_pausada', ?, 'em_andamento', '', ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    prov,
                    str(rev["fingerprint_sha256"]),
                    int(aprov["id"]),
                    chave_idem,
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            op_id = int(cur_op.lastrowid)
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'publicando', operacao_ativa_id = ?,
                       marca_dona_id = ?, conta_id = ?, atualizado_em = ?
                 WHERE id = ?
                """,
                (op_id, marca_dona_id, conta_norm, agora, int(camp["id"])),
            )
            spec = json.loads(str(rev["spec_canonico_json"]))
            fence_esperado = int(camp["fence_epoch"])
            cred_cifrada_esperada = str(cred_row["credencial_cifrada"])

        segredos = _extrair_segredos_credencial(cred_dict)
        cred_hash_esperado = str(cred_row["credencial_hash"])
        # Execução remota (NUNCA com retry!)
        resp_bruta: Any = None
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp_bruta = adapter.publicar_pausada(spec)
            resp = _validar_retorno_adaptador(
                resp_bruta,
                provedor=prov,
                contexto="Publicação pausada",
                exigir_id=True,
                conta_esperada=conta_norm,
                mutante=True,
                segredos=segredos,
            )
            id_nativo = str(resp["id"])
            status_ret = str(resp.get("status") or "").strip().upper()
            if status_ret and status_ret in STATUS_REMOTOS_ATIVOS:
                raise CanalAdsIncertoErro(
                    f"Anomalia de segurança: provedor retornou status ativo ('{status_ret}') em criação que deveria nascer PAUSADA."
                )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Publicação pausada", mutante=True, segredos=segredos
            )
            eh_parcial = isinstance(resp_bruta, Mapping) and bool(resp_bruta.get("parcial"))
            eh_incerto = isinstance(erro_norm, CanalAdsIncertoErro) or eh_parcial
            if eh_parcial and not isinstance(erro_norm, CanalAdsIncertoErro):
                erro_norm = CanalAdsIncertoErro(str(erro_norm))
            novo_status_camp = "pendente_conciliacao" if eh_incerto else "erro"
            novo_status_op = "incerta" if eh_incerto else "falhou"
            fim_iso_op = _iso_from_clock(clock)
            detalhe_err = sanitizar_texto_canal(str(erro_norm), segredos=segredos)

            prova_parcial: dict[str, Any] | None = None
            detalhe_op_persist = detalhe_err
            detalhe_aud_persist = detalhe_err
            if eh_incerto:
                prova_parcial = _extrair_prova_parcial_criacao(
                    cfg,
                    resp_bruta=resp_bruta,
                    provedor=prov,
                    conta_norm=conta_norm,
                    marca_id=marca["id"],
                    campanha_local_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    fingerprint_sha256=str(rev["fingerprint_sha256"]),
                    detalhe_err=detalhe_err,
                    registrado_em=fim_iso_op,
                    segredos=segredos,
                )
                resumo_prova = _formatar_resumo_prova_parcial(prova_parcial)
                detalhe_op_persist = sanitizar_texto_canal(
                    f"{resumo_prova} | {detalhe_err}", segredos=segredos
                )
                detalhe_aud_persist = detalhe_op_persist

            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE ads_canais_operacoes
                       SET status = ?, detalhe = ?, finalizado_em = ?
                     WHERE id = ?
                    """,
                    (novo_status_op, detalhe_op_persist, fim_iso_op, op_id),
                )
                if eh_incerto and prova_parcial is not None:
                    rec_parcial_json = _canonical_json({"criacao_parcial": prova_parcial})
                    est_parcial_json = _canonical_json(
                        {
                            "status": "PENDENTE_CONCILIACAO",
                            "incerto": True,
                            "criacao_parcial": prova_parcial,
                        }
                    )
                    conn.execute(
                        """
                        UPDATE ads_canais_campanhas
                           SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                               recibo_nativo_json = ?, ultimo_estado_remoto_json = ?,
                               ultimo_estado_em = ?, pendente_motivo = ?,
                               fence_epoch = fence_epoch + 1, atualizado_em = ?
                         WHERE id = ?
                        """,
                        (
                            rec_parcial_json,
                            est_parcial_json,
                            fim_iso_op,
                            detalhe_err,
                            fim_iso_op,
                            int(camp["id"]),
                        ),
                    )
                    conn.execute(
                        "UPDATE ads_canais_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                        (fim_iso_op, op_id, int(aprov["id"])),
                    )
                    _invalidar_aprovacoes_conn(
                        conn,
                        campanha_ids=[int(camp["id"])],
                        agora=fim_iso_op,
                        motivo="criacao_parcial_ou_ambigua",
                        operacao_id=op_id,
                    )
                    pai_conhecido = str(prova_parcial.get("campanha_pai_id") or "").strip()
                    if pai_conhecido:
                        _auto_atribuir_campanha_conn(
                            conn,
                            provedor=prov,
                            marca_dona_id=marca_dona_id,
                            conta_id=conta_norm,
                            campanha_nativa_id=pai_conhecido,
                            marca_destino_id=marca["id"],
                            sessao=sessao,
                            agora=fim_iso_op,
                        )
                else:
                    conn.execute(
                        """
                        UPDATE ads_canais_campanhas
                           SET status = ?, operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ?
                         WHERE id = ?
                        """,
                        (novo_status_camp, "", fim_iso_op, int(camp["id"])),
                    )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento=(
                        "publicacao_pausada_parcial"
                        if (eh_incerto and prova_parcial and prova_parcial.get("campanha_pai_id"))
                        else ("publicacao_pausada_incerta" if eh_incerto else "publicacao_pausada_falhou")
                    ),
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=detalhe_aud_persist,
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        fim_iso_op = _iso_from_clock(clock)
        recibo_sanitizado = dict(resp)
        recibo_sanitizado["id"] = id_nativo
        recibo_json = _canonical_json(recibo_sanitizado)

        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Revalida contexto completo antes de selar
            camp_chk = conn.execute(
                "SELECT fence_epoch, operacao_ativa_id FROM ads_canais_campanhas WHERE id = ?",
                (int(camp["id"]),),
            ).fetchone()
            cred_chk = conn.execute(
                "SELECT credencial_cifrada, credencial_hash, ativo, ultimo_teste_ok FROM ads_canais_credenciais WHERE id = ?",
                (int(cred_row["id"]),),
            ).fetchone()
            escopo_ok = True
            try:
                _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            except CanalAdsAcessoNegadoErro:
                escopo_ok = False
            janela_ok = True
            try:
                validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)
            except CanalAdsErro:
                janela_ok = False
            aprov_ok = True
            try:
                _validar_aprovacao_vigente_conn(
                    cfg,
                    conn,
                    agora_ts=None,
                    camp={
                        "id": int(camp["id"]),
                        "marca_id": int(marca["id"]),
                        "fence_epoch": fence_esperado,
                        "pausa_epoch": int(camp["pausa_epoch"]),
                    },
                    rev=rev,
                    conta_norm=conta_norm,
                    acoes_aceitas=("publicar_pausada",),
                    aprovacao_id=int(aprov["id"]),
                )
            except CanalAdsErro:
                aprov_ok = False
            conflito_concorrente = (
                not escopo_ok
                or not janela_ok
                or not aprov_ok
                or not alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm)
                or not camp_chk
                or int(camp_chk["fence_epoch"]) != fence_esperado
                or camp_chk["operacao_ativa_id"] != op_id
                or not cred_chk
                or int(cred_chk["ativo"]) != 1
                or int(cred_chk["ultimo_teste_ok"] or 0) != 1
                or not hmac.compare_digest(str(cred_chk["credencial_cifrada"]), cred_cifrada_esperada)
                or not hmac.compare_digest(str(cred_chk["credencial_hash"]), cred_hash_esperado)
            )
            status_final = "pendente_conciliacao" if conflito_concorrente else "pausada"
            motivo_final = (
                "Alteração concorrente, revogação ou rotação de credencial durante a publicação pausada."
                if conflito_concorrente
                else ""
            )
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = ?, campanha_nativa_id = ?, recibo_nativo_json = ?,
                       revisao_publicada_id = ?, operacao_ativa_id = NULL,
                       pendente_motivo = ?, ultimo_estado_remoto_json = ?, ultimo_estado_em = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (
                    status_final,
                    id_nativo,
                    recibo_json,
                    int(rev["id"]),
                    motivo_final,
                    recibo_json,
                    fim_iso_op,
                    fim_iso_op,
                    int(camp["id"]),
                ),
            )
            conn.execute(
                """
                UPDATE ads_canais_aprovacoes
                   SET consumida_em = ?, operacao_id = ?
                 WHERE id = ?
                """,
                (fim_iso_op, op_id, int(aprov["id"])),
            )
            conn.execute(
                """
                UPDATE ads_canais_operacoes
                   SET status = ?, detalhe = ?, finalizado_em = ?
                 WHERE id = ?
                """,
                (
                    "incerta" if conflito_concorrente else "concluida",
                    f"campanha_nativa_id={id_nativo}",
                    fim_iso_op,
                    op_id,
                ),
            )
            _auto_atribuir_campanha_conn(
                conn,
                provedor=prov,
                marca_dona_id=marca_dona_id,
                conta_id=conta_norm,
                campanha_nativa_id=id_nativo,
                marca_destino_id=marca["id"],
                sessao=sessao,
                agora=fim_iso_op,
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="publicada_pausada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"id_nativo={id_nativo} status={status_final}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": int(camp["id"]),
        "campanha_nativa_id": id_nativo,
        "status": status_final,
        "operacao_id": op_id,
    }


def ativar_campanha_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    revisao_id: int,
    fingerprint_sha256: str,
    aprovacao_id: int | None,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Ativa/retoma campanha pausada após conferência remota (`inspecionar`) e aprovação explícita de gasto."""
    prov = normalizar_provedor_canal(canal)
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            id_nativo, recibo = _carregar_recibo_persistido(camp)
            conta_norm = str(camp["conta_id"])
            cred_row, cred_dict = _carregar_credencial_operacional(
                cfg, conn, provedor=prov, exigir_verificada=True, conta_esperada=conta_norm
            )
            if not alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm):
                raise CanalAdsAcessoNegadoErro(
                    f"Somente o humano com alçada 'autorizar_verba' em {CANAIS_CATALOGO[prov]['rotulo']} pode ativar gasto."
                )

            if camp["status"] != "pausada":
                raise CanalAdsConflitoErro("Somente campanhas atualmente pausadas podem ser ativadas.")
            if int(camp["revisao_publicada_id"] or 0) != int(rev["id"]):
                raise CanalAdsConflitoErro("A revisão publicada diverge da revisão atual.")
            if int(revisao_id) != int(rev["id"]) or not hmac.compare_digest(
                str(fingerprint_sha256 or "").strip(), str(rev["fingerprint_sha256"])
            ):
                raise CanalAdsConflitoErro("Revisão ou fingerprint divergem da revisão atual.")
            validar_periodo_canal(str(rev["inicio_iso"]), str(rev["fim_iso"]), exigir_futuro_clock=clock)

            aprov = _validar_aprovacao_vigente_conn(
                cfg,
                conn,
                agora_ts=clock(),
                camp=camp,
                rev=rev,
                conta_norm=conta_norm,
                acoes_aceitas=("ativar", "retomar"),
                aprovacao_id=aprovacao_id,
            )

            chave_idem = f"{prov}:atv:{camp['id']}:r{rev['id']}:ap{aprov['id']}:fe{camp['fence_epoch']}:pe{camp['pausa_epoch']}"
            cur_op = conn.execute(
                """
                INSERT INTO ads_canais_operacoes (
                    campanha_id, revisao_id, provedor, fingerprint_sha256, aprovacao_id,
                    acao, chave_idempotencia, status, detalhe, usuario_id, username, iniciado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'em_andamento', '', ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    prov,
                    str(rev["fingerprint_sha256"]),
                    int(aprov["id"]),
                    str(aprov["acao"]),
                    chave_idem,
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            op_id = int(cur_op.lastrowid)
            conn.execute(
                "UPDATE ads_canais_campanhas SET status = 'ativando', operacao_ativa_id = ?, atualizado_em = ? WHERE id = ?",
                (op_id, agora, int(camp["id"])),
            )
            spec = json.loads(str(rev["spec_canonico_json"]))
            fence_esperado = int(camp["fence_epoch"])
            pausa_esperada = int(camp["pausa_epoch"])
            cred_cifrada_esperada = str(cred_row["credencial_cifrada"])
            cred_hash_esperado = str(cred_row["credencial_hash"])

        segredos = _extrair_segredos_credencial(cred_dict)
        adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)

        # 1. Conferência remota pré-ativação (fail-closed)
        try:
            insp_bruta = adapter.inspecionar(spec, dict(recibo))
            insp = _validar_retorno_adaptador(
                insp_bruta,
                provedor=prov,
                contexto="Conferência pré-ativação",
                exigir_id=True,
                id_esperado=id_nativo,
                conta_esperada=conta_norm,
                mutante=True,
                segredos=segredos,
            )
            st_insp = str(insp.get("status") or "").strip().upper()
            if st_insp and st_insp not in _STATUS_REMOTOS_PAUSADOS:
                raise CanalAdsIncertoErro(
                    f"Conferência pré-ativação encontrou status '{st_insp}' em vez de pausado; ativação bloqueada."
                )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Conferência pré-ativação", mutante=True, segredos=segredos
            )
            fim_op = _iso_from_clock(clock)
            det = sanitizar_texto_canal(str(erro_norm), segredos=segredos)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'falhou', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (det, fim_op, op_id),
                )
                conn.execute(
                    "UPDATE ads_canais_campanhas SET status = 'pendente_conciliacao', operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ? WHERE id = ?",
                    (det, fim_op, int(camp["id"])),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="ativacao_bloqueada_precheck",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=det,
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        # 2. Último ponto antes de ativar: revalidação transacional completa (commitada antes de lançar)
        rejeicao_pre_ativar: tuple[str, type[Exception]] | None = None
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            ok_ctx, motivo_ctx, erro_cls_ctx = _verificar_contexto_ativacao_conn(
                cfg,
                conn,
                sessao=sessao,
                provedor=prov,
                marca=marca,
                camp_id=int(camp["id"]),
                rev=rev,
                id_nativo=id_nativo,
                conta_norm=conta_norm,
                cred_id=int(cred_row["id"]),
                cred_cifrada_esperada=cred_cifrada_esperada,
                cred_hash_esperado=cred_hash_esperado,
                aprov_id=int(aprov["id"]),
                op_id=op_id,
                fence_esperado=fence_esperado,
                pausa_esperada=pausa_esperada,
                clock=clock,
            )
            if not ok_ctx:
                fim_op = _iso_from_clock(clock)
                det_rej = sanitizar_texto_canal(motivo_ctx, segredos=segredos)
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'falhou', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (det_rej, fim_op, op_id),
                )
                conn.execute(
                    "UPDATE ads_canais_campanhas SET status = 'pausada', operacao_ativa_id = NULL, atualizado_em = ? WHERE id = ? AND operacao_ativa_id = ?",
                    (fim_op, int(camp["id"]), op_id),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="ativacao_rejeitada_revalidacao",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=det_rej,
                    segredos=segredos,
                    clock=clock,
                )
                rejeicao_pre_ativar = (det_rej, erro_cls_ctx)
        if rejeicao_pre_ativar is not None:
            det_rej, erro_cls_ctx = rejeicao_pre_ativar
            raise erro_cls_ctx(det_rej)

        # 3. Chamada mutante `ativar(spec, recibo)` (sem retry!)
        try:
            resp_bruta = adapter.ativar(spec, dict(recibo))
            resp = _validar_retorno_adaptador(
                resp_bruta,
                provedor=prov,
                contexto="Ativação da campanha",
                exigir_id=True,
                id_esperado=id_nativo,
                conta_esperada=conta_norm,
                mutante=True,
                segredos=segredos,
            )
            st_ret = str(resp.get("status") or "").strip().upper()
            if st_ret and st_ret in _STATUS_REMOTOS_PAUSADOS:
                raise CanalAdsIncertoErro(
                    f"Provedor retornou status '{st_ret}' após solicitação de ativação."
                )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Ativação da campanha", mutante=True, segredos=segredos
            )
            fim_op = _iso_from_clock(clock)
            det = sanitizar_texto_canal(str(erro_norm), segredos=segredos)
            revogado_em_erro = False
            motivo_rev_erro = ""
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                ok_pos_err, mot_pos_err, _ = _verificar_contexto_ativacao_conn(
                    cfg,
                    conn,
                    sessao=sessao,
                    provedor=prov,
                    marca=marca,
                    camp_id=int(camp["id"]),
                    rev=rev,
                    id_nativo=id_nativo,
                    conta_norm=conta_norm,
                    cred_id=int(cred_row["id"]),
                    cred_cifrada_esperada=cred_cifrada_esperada,
                    cred_hash_esperado=cred_hash_esperado,
                    aprov_id=int(aprov["id"]),
                    op_id=op_id,
                    fence_esperado=fence_esperado,
                    pausa_esperada=pausa_esperada,
                    clock=clock,
                )
                if not ok_pos_err:
                    revogado_em_erro = True
                    motivo_rev_erro = mot_pos_err
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'incerta', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (det, fim_op, op_id),
                )
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           fence_epoch = fence_epoch + 1, pausa_epoch = pausa_epoch + 1,
                           pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (det, fim_op, int(camp["id"])),
                )
                if revogado_em_erro:
                    conn.execute(
                        "UPDATE ads_canais_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                        (fim_op, op_id, int(aprov["id"])),
                    )
                    _invalidar_aprovacoes_conn(
                        conn,
                        campanha_ids=[int(camp["id"])],
                        agora=fim_op,
                        motivo="revogacao_durante_ativacao",
                        operacao_id=op_id,
                        acoes=("ativar", "retomar"),
                    )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="ativacao_revogada_durante_escrita" if revogado_em_erro else "ativacao_incerta",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"{motivo_rev_erro} | {det}" if revogado_em_erro else det,
                    segredos=segredos,
                    clock=clock,
                )
            if revogado_em_erro:
                _conter_e_conferir_pai_pos_revogacao(
                    cfg,
                    adapter=adapter,
                    provedor=prov,
                    conta_norm=conta_norm,
                    id_nativo=id_nativo,
                    camp_id=int(camp["id"]),
                    rev_id=int(rev["id"]),
                    marca_id=marca["id"],
                    op_id=op_id,
                    sessao=sessao,
                    motivo_revogacao=motivo_rev_erro,
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        # 4. Revalidação pós-escrita ANTES de selar 'ativa': se revogado durante escrita,
        # marcar pendente, conter o pai da campanha conhecida e conferir, jamais selar ativa!
        fim_op = _iso_from_clock(clock)
        recibo_atualizado = {**recibo, **resp, "id": id_nativo}
        recibo_json = _canonical_json(recibo_atualizado)
        revogacao_pos_escrita: str | None = None
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            ok_pos, motivo_pos, _ = _verificar_contexto_ativacao_conn(
                cfg,
                conn,
                sessao=sessao,
                provedor=prov,
                marca=marca,
                camp_id=int(camp["id"]),
                rev=rev,
                id_nativo=id_nativo,
                conta_norm=conta_norm,
                cred_id=int(cred_row["id"]),
                cred_cifrada_esperada=cred_cifrada_esperada,
                cred_hash_esperado=cred_hash_esperado,
                aprov_id=int(aprov["id"]),
                op_id=op_id,
                fence_esperado=fence_esperado,
                pausa_esperada=pausa_esperada,
                clock=clock,
            )
            if not ok_pos:
                revogacao_pos_escrita = sanitizar_texto_canal(motivo_pos, segredos=segredos)
                motivo_pend = sanitizar_texto_canal(
                    f"Revogação durante ativação ({revogacao_pos_escrita}); contendo campanha pai {id_nativo}.",
                    segredos=segredos,
                )
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           fence_epoch = fence_epoch + 1, pausa_epoch = pausa_epoch + 1,
                           ultimo_estado_remoto_json = ?, ultimo_estado_em = ?,
                           pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (recibo_json, fim_op, motivo_pend, fim_op, int(camp["id"])),
                )
                conn.execute(
                    "UPDATE ads_canais_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                    (fim_op, op_id, int(aprov["id"])),
                )
                _invalidar_aprovacoes_conn(
                    conn,
                    campanha_ids=[int(camp["id"])],
                    agora=fim_op,
                    motivo="revogacao_durante_ativacao",
                    operacao_id=op_id,
                    acoes=("ativar", "retomar"),
                )
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'incerta', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (motivo_pend, fim_op, op_id),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="ativacao_revogada_durante_escrita",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=motivo_pend,
                    segredos=segredos,
                    clock=clock,
                )
            else:
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'ativa', operacao_ativa_id = NULL,
                           recibo_nativo_json = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, pendente_motivo = '', atualizado_em = ?
                     WHERE id = ?
                    """,
                    (recibo_json, recibo_json, fim_op, fim_op, int(camp["id"])),
                )
                conn.execute(
                    "UPDATE ads_canais_aprovacoes SET consumida_em = ?, operacao_id = ? WHERE id = ?",
                    (fim_op, op_id, int(aprov["id"])),
                )
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'concluida', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (f"ativa id={id_nativo}", fim_op, op_id),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="campanha_ativada",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"id_nativo={id_nativo} teto_centavos={rev['teto_centavos']}",
                    segredos=segredos,
                    clock=clock,
                )

        if revogacao_pos_escrita is not None:
            _, msg_cont = _conter_e_conferir_pai_pos_revogacao(
                cfg,
                adapter=adapter,
                provedor=prov,
                conta_norm=conta_norm,
                id_nativo=id_nativo,
                camp_id=int(camp["id"]),
                rev_id=int(rev["id"]),
                marca_id=marca["id"],
                op_id=op_id,
                sessao=sessao,
                motivo_revogacao=revogacao_pos_escrita,
                segredos=segredos,
                clock=clock,
            )
            raise CanalAdsIncertoErro(msg_cont)

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": int(camp["id"]),
        "campanha_nativa_id": id_nativo,
        "status": "ativa",
        "operacao_id": op_id,
    }


def pausar_campanha_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Pausa campanha remota por segurança, avançando fence/pausa_epoch e invalidando aprovações de ativação."""
    prov = normalizar_provedor_canal(canal)
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            id_nativo, recibo = _carregar_recibo_persistido(camp)
            conta_norm = str(camp["conta_id"])
            cred_row, cred_dict = _carregar_credencial_operacional(
                cfg,
                conn,
                provedor=prov,
                exigir_verificada=False,
                conta_esperada=conta_norm,
                permitir_contencao_emergencia=True,
                sessao_contencao=sessao,
            )
            if camp["marca_dona_id"] is not None and int(camp["marca_dona_id"]) != int(cred_row["marca_dona_id"]):
                raise CanalAdsAcessoNegadoErro("A marca dona da conta ativa diverge da campanha.")
            conta_hab_normal = conta_canal_habilitada(cfg.config_dir, prov, conta_norm)
            via_normal = conta_hab_normal and (
                alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm)
                or alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_norm)
            )
            via_emergencia = alcada_pausar_emergencia_ativa(
                cfg.config_dir, prov, sessao, conta_id=conta_norm
            )
            if not (via_normal or via_emergencia):
                raise CanalAdsAcessoNegadoErro(
                    f"Pausar campanha exige alçada 'autorizar_verba', 'administrar_conta' ou "
                    f"'pausar_emergencia' com conta exata em {CANAIS_CATALOGO[prov]['rotulo']}."
                )
            if not via_normal:
                _exigir_ativo_identificado_e_atribuido_conn(
                    conn,
                    provedor=prov,
                    marca_dona_id=int(cred_row["marca_dona_id"]),
                    conta_norm=conta_norm,
                    campanha_nativa_id=id_nativo,
                    marca_destino_id=marca["id"],
                )

            chave_idem = f"{prov}:pau:{camp['id']}:{int(clock() * 1000)}:{camp['pausa_epoch'] + 1}"
            cur_op = conn.execute(
                """
                INSERT INTO ads_canais_operacoes (
                    campanha_id, revisao_id, provedor, fingerprint_sha256,
                    acao, chave_idempotencia, status, detalhe, usuario_id, username, iniciado_em
                ) VALUES (?, ?, ?, ?, 'pausar', ?, 'em_andamento', '', ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    prov,
                    str(rev["fingerprint_sha256"]),
                    chave_idem,
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            op_id = int(cur_op.lastrowid)
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'pausando', operacao_ativa_id = ?,
                       fence_epoch = fence_epoch + 1, pausa_epoch = pausa_epoch + 1,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (op_id, agora, int(camp["id"])),
            )
            _invalidar_aprovacoes_conn(
                conn,
                campanha_ids=[int(camp["id"])],
                agora=agora,
                motivo="campanha_pausada",
                operacao_id=op_id,
                acoes=("ativar", "retomar"),
            )
            spec = json.loads(str(rev["spec_canonico_json"]))

        segredos = _extrair_segredos_credencial(cred_dict)
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp_bruta = adapter.pausar(spec, dict(recibo))
            resp = _validar_retorno_adaptador(
                resp_bruta,
                provedor=prov,
                contexto="Pausa da campanha",
                exigir_id=True,
                id_esperado=id_nativo,
                conta_esperada=conta_norm,
                mutante=True,
                segredos=segredos,
            )
            st_ret = str(resp.get("status") or "").strip().upper()
            if st_ret and st_ret in STATUS_REMOTOS_ATIVOS:
                raise CanalAdsIncertoErro(
                    f"Provedor retornou status ativo ('{st_ret}') após solicitação de pausa."
                )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Pausa da campanha", mutante=True, segredos=segredos
            )
            fim_op = _iso_from_clock(clock)
            det = sanitizar_texto_canal(str(erro_norm), segredos=segredos)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'incerta', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (det, fim_op, op_id),
                )
                conn.execute(
                    "UPDATE ads_canais_campanhas SET status = 'pendente_conciliacao', operacao_ativa_id = NULL, pendente_motivo = ?, atualizado_em = ? WHERE id = ?",
                    (det, fim_op, int(camp["id"])),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="pausa_incerta",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=det,
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        fim_op = _iso_from_clock(clock)
        recibo_atualizado = {**recibo, **resp, "id": id_nativo}
        recibo_json = _canonical_json(recibo_atualizado)
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'pausada', operacao_ativa_id = NULL,
                       ultima_pausa_confirmada_em = ?, recibo_nativo_json = ?,
                       ultimo_estado_remoto_json = ?, ultimo_estado_em = ?,
                       pendente_motivo = '', atualizado_em = ?
                 WHERE id = ?
                """,
                (fim_op, recibo_json, recibo_json, fim_op, fim_op, int(camp["id"])),
            )
            conn.execute(
                "UPDATE ads_canais_operacoes SET status = 'concluida', detalhe = ?, finalizado_em = ? WHERE id = ?",
                (f"pausada id={id_nativo}", fim_op, op_id),
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="campanha_pausada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"id_nativo={id_nativo}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": int(camp["id"]),
        "campanha_nativa_id": id_nativo,
        "status": "pausada",
        "operacao_id": op_id,
    }


def inspecionar_campanha_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Consulta `adapter.inspecionar(spec, recibo)` e atualiza o estado remoto verificado."""
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_decidir:
        raise CanalAdsAcessoNegadoErro("Só quem aprova pode conferir o anúncio na rede.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            id_nativo, recibo = _carregar_recibo_persistido(camp)
            conta_norm = str(camp["conta_id"])
            conta_hab_normal = conta_canal_habilitada(cfg.config_dir, prov, conta_norm)
            if conta_hab_normal:
                _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
                cred_row, cred_dict = _carregar_credencial_operacional(
                    cfg, conn, provedor=prov, exigir_verificada=False, conta_esperada=conta_norm
                )
            else:
                # Conta removida de 'contas': só permite inspeção com alçada explícita pausar_emergencia + contas_para_pausar
                _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
                if not alcada_pausar_emergencia_ativa(cfg.config_dir, prov, sessao, conta_id=conta_norm):
                    raise CanalAdsAcessoNegadoErro(
                        f"A conta central de {CANAIS_CATALOGO[prov]['rotulo']} não está habilitada na alçada externa."
                    )
                cred_row, cred_dict = _carregar_credencial_operacional(
                    cfg,
                    conn,
                    provedor=prov,
                    exigir_verificada=False,
                    conta_esperada=conta_norm,
                    permitir_contencao_emergencia=True,
                    sessao_contencao=sessao,
                )
                if camp["marca_dona_id"] is not None and int(camp["marca_dona_id"]) != int(cred_row["marca_dona_id"]):
                    raise CanalAdsAcessoNegadoErro("A marca dona da conta ativa diverge da campanha.")
                _exigir_ativo_identificado_e_atribuido_conn(
                    conn,
                    provedor=prov,
                    marca_dona_id=int(cred_row["marca_dona_id"]),
                    conta_norm=conta_norm,
                    campanha_nativa_id=id_nativo,
                    marca_destino_id=marca["id"],
                )
            spec = json.loads(str(rev["spec_canonico_json"]))

        segredos = _extrair_segredos_credencial(cred_dict)
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp_bruta = adapter.inspecionar(spec, dict(recibo))
            resp = _validar_retorno_adaptador(
                resp_bruta,
                provedor=prov,
                contexto="Inspeção remota",
                exigir_id=True,
                id_esperado=id_nativo,
                conta_esperada=conta_norm,
                mutante=False,
                segredos=segredos,
            )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Inspeção remota", mutante=False, segredos=segredos
            )
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="inspecao_falhou",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    detalhe=str(erro_norm),
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        st_remoto = str(resp.get("status") or "").strip().upper()
        # Conferir não aprova. Só continua ligado o que foi ligado por aqui, com um ok; o resto espera a pessoa.
        novo_status, motivo = "pendente_conciliacao", ""
        if st_remoto in _STATUS_REMOTOS_PAUSADOS:
            novo_status = "pausada"
        elif st_remoto not in STATUS_REMOTOS_ATIVOS:
            motivo = f"O que está no {CANAIS_CATALOGO[prov]['rotulo']} não bate com o que foi aprovado."
        elif camp["status"] == "ativa":
            novo_status = "ativa"
        else:
            motivo = (
                f"O anúncio está ligado no {CANAIS_CATALOGO[prov]['rotulo']}, sem confirmação aqui. "
                "Pause para parar o gasto. Para ligar de novo, dê um novo ok."
            )

        estado_json = _canonical_json(resp)
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if camp["operacao_ativa_id"] is not None:
                # A trava da campanha está conosco: quem fazia esta operação caiu. O ok dela não serve para outra.
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'incerta', detalhe = 'operacao_interrompida', finalizado_em = ? WHERE id = ?",
                    (agora, int(camp["operacao_ativa_id"])),
                )
                conn.execute(
                    "UPDATE ads_canais_campanhas SET operacao_ativa_id = NULL, fence_epoch = fence_epoch + 1 WHERE id = ?",
                    (int(camp["id"]),),
                )
                _invalidar_aprovacoes_conn(
                    conn, campanha_ids=[int(camp["id"])], agora=agora, motivo="operacao_interrompida",
                    operacao_id=int(camp["operacao_ativa_id"]),
                )
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = ?, ultimo_estado_remoto_json = ?, ultimo_estado_em = ?,
                       pendente_motivo = ?, atualizado_em = ?
                 WHERE id = ?
                """,
                (novo_status, estado_json, agora, motivo, agora, int(camp["id"])),
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="inspecao_ok",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                detalhe=f"id={id_nativo} status_remoto={st_remoto or 'nao_informado'} status_local={novo_status}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": not motivo,
        "campanha_id": int(camp["id"]),
        "campanha_nativa_id": id_nativo,
        "status": novo_status,
        "estado_remoto": resp,
    }


def inspecionar_campanha_pai_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Inspeciona (somente GET) o PAI conhecido de uma criação parcial/ambígua persistida no servidor.

    Nunca aceita ID informado pelo navegador nem concilia por nome.
    Mantém a campanha em `pendente_conciliacao` (retry e ativação permanecem proibidos).
    """
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_decidir:
        raise CanalAdsAcessoNegadoErro("Só quem aprova pode conferir o anúncio na rede.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            if camp["status"] != "pendente_conciliacao" or camp["campanha_nativa_id"]:
                raise CanalAdsConflitoErro(
                    "Inspeção de campanha pai aplica-se somente a criações parciais em pendência de conciliação."
                )
            conta_norm = str(camp["conta_id"] or "")
            if not conta_norm:
                raise CanalAdsConflitoErro("Campanha parcial sem conta operacional vinculada.")

            prova_parcial = _carregar_prova_parcial_persistida(
                camp, provedor=prov, conta_norm=conta_norm, marca_id=marca["id"]
            )
            pai_id = _id_nativo_valido_str(prova_parcial.get("campanha_pai_id") if prova_parcial else "")
            if not prova_parcial or not pai_id:
                raise CanalAdsConflitoErro(
                    "Não há ID nativo verificado da campanha pai nesta criação ambígua. "
                    "Confira externamente no painel do provedor; o sistema não aceita ID manual nem concilia por nome."
                )

            conta_hab_normal = conta_canal_habilitada(cfg.config_dir, prov, conta_norm)
            if conta_hab_normal:
                _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
                cred_row, cred_dict = _carregar_credencial_operacional(
                    cfg, conn, provedor=prov, exigir_verificada=False, conta_esperada=conta_norm
                )
            else:
                _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
                if not alcada_pausar_emergencia_ativa(cfg.config_dir, prov, sessao, conta_id=conta_norm):
                    raise CanalAdsAcessoNegadoErro(
                        f"A conta central de {CANAIS_CATALOGO[prov]['rotulo']} não está habilitada na alçada externa."
                    )
                cred_row, cred_dict = _carregar_credencial_operacional(
                    cfg,
                    conn,
                    provedor=prov,
                    exigir_verificada=False,
                    conta_esperada=conta_norm,
                    permitir_contencao_emergencia=True,
                    sessao_contencao=sessao,
                )
            if camp["marca_dona_id"] is not None and int(camp["marca_dona_id"]) != int(cred_row["marca_dona_id"]):
                raise CanalAdsAcessoNegadoErro("A marca dona da conta ativa diverge da campanha.")
            _exigir_ativo_identificado_e_atribuido_conn(
                conn,
                provedor=prov,
                marca_dona_id=int(cred_row["marca_dona_id"]),
                conta_norm=conta_norm,
                campanha_nativa_id=pai_id,
                marca_destino_id=marca["id"],
            )

        segredos = _extrair_segredos_credencial(cred_dict)
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp = _validar_retorno_campanha_pai(
                adapter.inspecionar_campanha_pai(pai_id),
                provedor=prov,
                conta_norm=conta_norm,
                campanha_pai_id=pai_id,
                exigir_pausado=False,
                contexto="Inspeção da campanha pai",
                segredos=segredos,
            )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Inspeção da campanha pai", mutante=False, segredos=segredos
            )
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="inspecao_campanha_pai_falhou",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    detalhe=f"pai_id={pai_id} {erro_norm}",
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        st_pai = str(resp["status"]).strip().upper()
        pausado_conf = st_pai == _STATUS_PAI_PAUSADO_POR_PROVEDOR[prov]
        prova_atual = dict(prova_parcial)
        prova_atual["inspecao_pai_status"] = st_pai
        prova_atual["inspecao_pai_em"] = agora
        prova_atual["contencao_pai_confirmada_pausada"] = pausado_conf
        prova_atual["contencao_pai_status"] = st_pai
        if pausado_conf:
            prova_atual["contencao_pai_em"] = agora
            prova_atual["contencao_pai_por_username"] = sessao.username

        rec_json = _canonical_json({"criacao_parcial": prova_atual})
        est_json = _canonical_json(
            {
                "status": st_pai,
                "incerto": True,
                "criacao_parcial": prova_atual,
            }
        )
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if pausado_conf:
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'pendente_conciliacao',
                           recibo_nativo_json = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, ultima_pausa_confirmada_em = ?,
                           atualizado_em = ?
                     WHERE id = ?
                    """,
                    (rec_json, est_json, agora, agora, agora, int(camp["id"])),
                )
            else:
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'pendente_conciliacao',
                           recibo_nativo_json = ?, ultimo_estado_remoto_json = ?,
                           ultimo_estado_em = ?, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (rec_json, est_json, agora, agora, int(camp["id"])),
                )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="inspecao_campanha_pai_ok",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                detalhe=f"pai_id={pai_id} status_pai={st_pai} confirmada_pausada={pausado_conf}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": int(camp["id"]),
        "campanha_pai_id": pai_id,
        "status": "pendente_conciliacao",
        "status_pai": st_pai,
        "confirmada_pausada": pausado_conf,
    }


def conter_campanha_pai_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    confirmar_contencao: bool = False,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Contém (pausa + GET) o PAI conhecido de uma criação parcial/ambígua mediante confirmação do operador.

    Nunca aceita ID do navegador nem concilia por nome.
    Mantém a campanha em `pendente_conciliacao` (retry e ativação continuam proibidos).
    """
    prov = normalizar_provedor_canal(canal)
    if not confirmar_contencao:
        raise CanalAdsErro("Confirme explicitamente que deseja conter (pausar) a campanha pai conhecida.")
    agora = _iso_from_clock(clock)

    with _trava_campanha_canal(cfg.db_path, prov, campanha_id):
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            camp, rev, marca = _carregar_campanha_e_revisao_conn(
                conn, sessao, provedor=prov, campanha_id=campanha_id
            )
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            if camp["status"] != "pendente_conciliacao" or camp["campanha_nativa_id"]:
                raise CanalAdsConflitoErro(
                    "Contenção de campanha pai aplica-se somente a criações parciais em pendência de conciliação."
                )
            conta_norm = str(camp["conta_id"] or "")
            if not conta_norm:
                raise CanalAdsConflitoErro("Campanha parcial sem conta operacional vinculada.")

            prova_parcial = _carregar_prova_parcial_persistida(
                camp, provedor=prov, conta_norm=conta_norm, marca_id=marca["id"]
            )
            pai_id = _id_nativo_valido_str(prova_parcial.get("campanha_pai_id") if prova_parcial else "")
            if not prova_parcial or not pai_id:
                raise CanalAdsConflitoErro(
                    "Não há ID nativo verificado da campanha pai nesta criação ambígua. "
                    "Confira externamente no painel do provedor; o sistema não aceita ID manual nem concilia por nome."
                )

            cred_row, cred_dict = _carregar_credencial_operacional(
                cfg,
                conn,
                provedor=prov,
                exigir_verificada=False,
                conta_esperada=conta_norm,
                permitir_contencao_emergencia=True,
                sessao_contencao=sessao,
            )
            if camp["marca_dona_id"] is not None and int(camp["marca_dona_id"]) != int(cred_row["marca_dona_id"]):
                raise CanalAdsAcessoNegadoErro("A marca dona da conta ativa diverge da campanha.")
            conta_hab_normal = conta_canal_habilitada(cfg.config_dir, prov, conta_norm)
            via_normal = conta_hab_normal and (
                alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_norm)
                or alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_norm)
            )
            via_emergencia = alcada_pausar_emergencia_ativa(
                cfg.config_dir, prov, sessao, conta_id=conta_norm
            )
            if not (via_normal or via_emergencia):
                raise CanalAdsAcessoNegadoErro(
                    f"Conter campanha pai exige alçada 'autorizar_verba', 'administrar_conta' ou "
                    f"'pausar_emergencia' com conta exata em {CANAIS_CATALOGO[prov]['rotulo']}."
                )
            _exigir_ativo_identificado_e_atribuido_conn(
                conn,
                provedor=prov,
                marca_dona_id=int(cred_row["marca_dona_id"]),
                conta_norm=conta_norm,
                campanha_nativa_id=pai_id,
                marca_destino_id=marca["id"],
            )

            chave_idem = f"{prov}:cpai:{camp['id']}:{int(clock() * 1000)}:{camp['pausa_epoch'] + 1}"
            cur_op = conn.execute(
                """
                INSERT INTO ads_canais_operacoes (
                    campanha_id, revisao_id, provedor, fingerprint_sha256,
                    acao, chave_idempotencia, status, detalhe, usuario_id, username, iniciado_em
                ) VALUES (?, ?, ?, ?, 'pausar', ?, 'em_andamento', '', ?, ?, ?)
                """,
                (
                    int(camp["id"]),
                    int(rev["id"]),
                    prov,
                    str(rev["fingerprint_sha256"]),
                    chave_idem,
                    sessao.usuario_id,
                    sessao.username,
                    agora,
                ),
            )
            op_id = int(cur_op.lastrowid)
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET operacao_ativa_id = ?, fence_epoch = fence_epoch + 1,
                       pausa_epoch = pausa_epoch + 1, atualizado_em = ?
                 WHERE id = ?
                """,
                (op_id, agora, int(camp["id"])),
            )
            _invalidar_aprovacoes_conn(
                conn,
                campanha_ids=[int(camp["id"])],
                agora=agora,
                motivo="contencao_campanha_pai",
                operacao_id=op_id,
            )

        segredos = _extrair_segredos_credencial(cred_dict)
        try:
            adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
            resp = _validar_retorno_campanha_pai(
                adapter.conter_campanha_pai(pai_id),
                provedor=prov,
                conta_norm=conta_norm,
                campanha_pai_id=pai_id,
                exigir_pausado=True,
                contexto="Contenção da campanha pai",
                segredos=segredos,
            )
        except Exception as exc:
            erro_norm = _classificar_excecao_adaptador(
                exc, contexto="Contenção da campanha pai", mutante=True, segredos=segredos
            )
            fim_op = _iso_from_clock(clock)
            det = sanitizar_texto_canal(str(erro_norm), segredos=segredos)
            with connect(cfg.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE ads_canais_operacoes SET status = 'incerta', detalhe = ?, finalizado_em = ? WHERE id = ?",
                    (det, fim_op, op_id),
                )
                conn.execute(
                    """
                    UPDATE ads_canais_campanhas
                       SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                           pendente_motivo = ?, atualizado_em = ?
                     WHERE id = ?
                    """,
                    (det, fim_op, int(camp["id"])),
                )
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="contencao_campanha_pai_falhou",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=marca["id"],
                    campanha_id=int(camp["id"]),
                    revisao_id=int(rev["id"]),
                    operacao_id=op_id,
                    detalhe=f"pai_id={pai_id} {det}",
                    segredos=segredos,
                    clock=clock,
                )
            raise erro_norm from None

        fim_op = _iso_from_clock(clock)
        st_pai = str(resp["status"]).strip().upper()
        prova_atual = dict(prova_parcial)
        prova_atual["contencao_pai_confirmada_pausada"] = True
        prova_atual["contencao_pai_status"] = st_pai
        prova_atual["contencao_pai_em"] = fim_op
        prova_atual["contencao_pai_por_username"] = sessao.username
        prova_atual["inspecao_pai_status"] = st_pai
        prova_atual["inspecao_pai_em"] = fim_op

        rec_json = _canonical_json({"criacao_parcial": prova_atual})
        est_json = _canonical_json(
            {
                "status": st_pai,
                "incerto": True,
                "criacao_parcial": prova_atual,
            }
        )
        with connect(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE ads_canais_campanhas
                   SET status = 'pendente_conciliacao', operacao_ativa_id = NULL,
                       ultima_pausa_confirmada_em = ?, recibo_nativo_json = ?,
                       ultimo_estado_remoto_json = ?, ultimo_estado_em = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (fim_op, rec_json, est_json, fim_op, fim_op, int(camp["id"])),
            )
            conn.execute(
                "UPDATE ads_canais_operacoes SET status = 'concluida', detalhe = ?, finalizado_em = ? WHERE id = ?",
                (f"contencao_pai pausada pai_id={pai_id} status={st_pai}", fim_op, op_id),
            )
            _registrar_auditoria(
                conn,
                provedor=prov,
                evento="contencao_campanha_pai_confirmada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                marca_id=marca["id"],
                campanha_id=int(camp["id"]),
                revisao_id=int(rev["id"]),
                operacao_id=op_id,
                detalhe=f"pai_id={pai_id} status={st_pai}",
                segredos=segredos,
                clock=clock,
            )

    return {
        "ok": True,
        "provedor": prov,
        "campanha_id": int(camp["id"]),
        "campanha_pai_id": pai_id,
        "status": "pendente_conciliacao",
        "status_pai": st_pai,
        "confirmada_pausada": True,
        "operacao_id": op_id,
    }


def _extrair_int_nao_neg(val: Any) -> int:
    if isinstance(val, bool) or val is None or val == "":
        return 0
    try:
        return max(0, int(round(float(val))))
    except (TypeError, ValueError):
        return 0


def _extrair_float_nao_neg(val: Any) -> float:
    if isinstance(val, bool) or val is None or val == "":
        return 0.0
    try:
        return max(0.0, float(val))
    except (TypeError, ValueError):
        return 0.0


def consultar_metricas_campanha_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    operacao_factory: Callable[[dict[str, Any], str], Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Consulta `adapter.metricas(spec, recibo)` exclusivamente para a própria campanha da marca."""
    prov = normalizar_provedor_canal(canal)
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        camp, rev, marca = _carregar_campanha_e_revisao_conn(
            conn, sessao, provedor=prov, campanha_id=campanha_id
        )
        _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="editor")
        id_nativo, recibo = _carregar_recibo_persistido(camp)
        conta_norm = str(camp["conta_id"])
        _, cred_dict = _carregar_credencial_operacional(
            cfg, conn, provedor=prov, exigir_verificada=False, conta_esperada=conta_norm
        )
        spec = json.loads(str(rev["spec_canonico_json"]))

    segredos = _extrair_segredos_credencial(cred_dict)
    try:
        adapter = _instanciar_operacao(prov, cred_dict, conta_norm, operacao_factory=operacao_factory)
        resp_bruta = adapter.metricas(spec, dict(recibo))
        resp = _validar_retorno_adaptador(
            resp_bruta,
            provedor=prov,
            contexto="Consulta de métricas",
            exigir_id=("id" in resp_bruta) if isinstance(resp_bruta, dict) else False,
            id_esperado=id_nativo if (isinstance(resp_bruta, dict) and "id" in resp_bruta) else None,
            conta_esperada=conta_norm,
            mutante=False,
            segredos=segredos,
        )
    except Exception as exc:
        erro_norm = _classificar_excecao_adaptador(
            exc, contexto="Consulta de métricas", mutante=False, segredos=segredos
        )
        raise erro_norm from None

    bloco = resp.get("metricas") if isinstance(resp.get("metricas"), dict) else resp
    if "gasto_centavos" in bloco and bloco["gasto_centavos"] is not None:
        gasto_cent = _extrair_int_nao_neg(bloco["gasto_centavos"])
    elif "investimento_centavos" in bloco and bloco["investimento_centavos"] is not None:
        gasto_cent = _extrair_int_nao_neg(bloco["investimento_centavos"])
    elif "gasto_reais" in bloco and bloco["gasto_reais"] is not None:
        gasto_cent = _extrair_int_nao_neg(round(_extrair_float_nao_neg(bloco["gasto_reais"]) * 100.0))
    elif "spend" in bloco and bloco["spend"] is not None:
        gasto_cent = _extrair_int_nao_neg(round(_extrair_float_nao_neg(bloco["spend"]) * 100.0))
    else:
        gasto_cent = 0

    impressoes = _extrair_int_nao_neg(bloco.get("impressoes") if "impressoes" in bloco else bloco.get("impressions"))
    cliques = _extrair_int_nao_neg(bloco.get("cliques") if "cliques" in bloco else bloco.get("clicks"))
    conversoes = _extrair_float_nao_neg(bloco.get("conversoes") if "conversoes" in bloco else bloco.get("conversions"))
    inicio_m = str(resp.get("inicio") or bloco.get("inicio") or str(rev["inicio_iso"])[:10])[:32]
    fim_m = str(resp.get("fim") or bloco.get("fim") or str(rev["fim_iso"])[:10])[:32]

    resumo = {
        "inicio": inicio_m,
        "fim": fim_m,
        "gasto_centavos": gasto_cent,
        "gasto_reais": round(gasto_cent / 100.0, 2),
        "impressoes": impressoes,
        "cliques": cliques,
        "conversoes": round(conversoes, 2),
        "ctr_pct": round((cliques / impressoes) * 100.0, 2) if impressoes > 0 else 0.0,
        "cpc_reais": round((gasto_cent / 100.0) / cliques, 2) if cliques > 0 else None,
        "cpa_reais": round((gasto_cent / 100.0) / conversoes, 2) if conversoes > 0 else None,
    }
    detalhe_json = _canonical_json(resumo)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO ads_canais_metricas_snapshots (
                campanha_id, provedor, campanha_nativa_id, inicio, fim,
                gasto_centavos, impressoes, cliques, conversoes, detalhe_json,
                coletado_por_username, coletado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(camp["id"]),
                prov,
                id_nativo,
                inicio_m,
                fim_m,
                gasto_cent,
                impressoes,
                cliques,
                conversoes,
                detalhe_json,
                sessao.username,
                agora,
            ),
        )
        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="metricas_atualizadas",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=marca["id"],
            campanha_id=int(camp["id"]),
            revisao_id=int(rev["id"]),
            detalhe=f"id={id_nativo} gasto_centavos={gasto_cent} cliques={cliques}",
            segredos=segredos,
            clock=clock,
        )

    return {
        "ok": True,
        "campanha_id": int(camp["id"]),
        "campanha_nativa_id": id_nativo,
        "coletado_em": agora,
        **resumo,
    }


# --- Atribuição por ID nativo na conta dona (sem duplicar despesas) ---


def atribuir_campanha_canal_dona(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_origem_slug: str,
    campanha_nativa_id: str,
    marca_destino_slug: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Atribui (ou remove atribuição de) uma campanha nativa do canal na marca dona sem duplicar gastos."""
    prov = normalizar_provedor_canal(canal)
    if not sessao.pode_decidir:
        raise CanalAdsAcessoNegadoErro("Apenas aprovadores da marca dona podem atribuir campanhas entre produtos.")
    marca_orig = obter_marca_por_slug(cfg.db_path, marca_origem_slug)
    if not marca_orig or not marca_orig["ativa"] or not sessao.tem_marca(int(marca_orig["id"])):
        raise CanalAdsNaoEncontradoErro("Marca de origem não encontrada ou fora do seu escopo.")
    orig_id = int(marca_orig["id"])

    camp_norm = normalizar_campanha_id_midia(campanha_nativa_id)
    if not camp_norm or not _ID_NATIVO_RE.fullmatch(camp_norm):
        raise CanalAdsErro("Informe um ID nativo de campanha válido.")
    dest_slug = (marca_destino_slug or "").strip()
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _exigir_usuario_escopo_conn(conn, sessao, orig_id, papel_minimo="aprovador")
        dona_info = _resolver_marca_dona_efetiva(conn, prov, cfg.marca_central)
        if not dona_info or int(dona_info["marca_dona_id"]) != orig_id:
            raise CanalAdsAcessoNegadoErro(
                f"Somente a marca dona da conta central de {CANAIS_CATALOGO[prov]['rotulo']} pode atribuir campanhas."
            )
        conta_norm = normalizar_conta_id_midia(prov, str(dona_info["conta_id"]))
        if not conta_norm:
            raise CanalAdsErro("Conta central do provedor não localizada.")

        # Valida que a campanha nativa existe realmente nos dados de mídia da marca dona ou nas campanhas criadas aqui
        existe_midia = False
        for row in conn.execute(
            """
            SELECT plataforma, conta_id, campanha_id, campanha_nome,
                   investimento_centavos, conversoes, cliques, impressoes
              FROM trafego_midia_diaria
             WHERE marca_id = ? AND plataforma = ?
            """,
            (orig_id, prov),
        ).fetchall():
            d = dict(row)
            if eh_linha_sentinela_sem_veiculacao(d) or not identificavel_midia(d):
                continue
            if (
                normalizar_conta_id_midia(prov, str(d["conta_id"])) == conta_norm
                and normalizar_campanha_id_midia(str(d["campanha_id"])) == camp_norm
            ):
                existe_midia = True
                break
        if not existe_midia:
            existe_local = conn.execute(
                """
                SELECT 1 FROM ads_canais_campanhas
                 WHERE provedor = ? AND marca_dona_id = ? AND conta_id = ? AND lower(campanha_nativa_id) = ?
                 LIMIT 1
                """,
                (prov, orig_id, conta_norm, camp_norm),
            ).fetchone()
            if not existe_local:
                raise CanalAdsErro("Campanha nativa não encontrada na conta central desta marca dona.")

        atual = conn.execute(
            """
            SELECT id, marca_destino_id FROM trafego_campanha_atribuicoes
             WHERE marca_origem_id = ? AND plataforma = ? AND conta_id = ? AND campanha_id = ?
            """,
            (orig_id, prov, conta_norm, camp_norm),
        ).fetchone()
        if atual is not None and not sessao.tem_marca(int(atual["marca_destino_id"])):
            raise CanalAdsAcessoNegadoErro("Esta campanha está atribuída a um produto fora do seu escopo.")

        if not dest_slug:
            if atual is not None:
                conn.execute("DELETE FROM trafego_campanha_atribuicoes WHERE id = ?", (int(atual["id"]),))
                _registrar_auditoria(
                    conn,
                    provedor=prov,
                    evento="campanha_desclassificada",
                    usuario_id=sessao.usuario_id,
                    username=sessao.username,
                    marca_id=orig_id,
                    detalhe=f"campanha_id={camp_norm}",
                    clock=clock,
                )
            return {"ok": True, "acao": "desclassificada", "campanha_id": camp_norm, "destino_slug": None}

        dest = conn.execute("SELECT id, slug, nome, ativa FROM marcas WHERE slug = ?", (dest_slug,)).fetchone()
        if not dest or not int(dest["ativa"]):
            raise CanalAdsErro("Produto de destino não encontrado ou inativo.")
        dest_id = int(dest["id"])
        if not sessao.tem_marca(dest_id):
            raise CanalAdsAcessoNegadoErro("Você não tem acesso ao produto de destino informado.")

        _auto_atribuir_campanha_conn(
            conn,
            provedor=prov,
            marca_dona_id=orig_id,
            conta_id=conta_norm,
            campanha_nativa_id=camp_norm,
            marca_destino_id=dest_id,
            sessao=sessao,
            agora=agora,
        )
        _registrar_auditoria(
            conn,
            provedor=prov,
            evento="campanha_atribuida",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            marca_id=orig_id,
            detalhe=f"campanha_id={camp_norm} destino={dest['slug']}",
            clock=clock,
        )

    return {
        "ok": True,
        "acao": "atribuida",
        "campanha_id": camp_norm,
        "destino_slug": str(dest["slug"]),
        "destino_nome": str(dest["nome"]),
    }


# --- Projeções de painel e detalhe (sem segredos, com privacidade por marca) ---


def consultar_painel_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    marca_slug: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Retorna projeção sanitizada do painel `/anuncios/google` ou `/anuncios/tiktok`."""
    prov = normalizar_provedor_canal(canal)
    info = CANAIS_CATALOGO[prov]
    marcas = listar_marcas_usuario(cfg.db_path, sessao.usuario_id)
    if not marcas:
        return {
            "canal": info,
            "marcas": [],
            "marca": None,
            "campanhas": [],
            "externas_somente_leitura": [],
            "atribuicao_central": [],
            "config_escrita": {},
            "total_campanhas": 0,
            "rascunhos_count": 0,
            "ativas_count": 0,
            "pausadas_count": 0,
            "pendentes_count": 0,
        }

    marca_sel = None
    if marca_slug:
        for m in marcas:
            if str(m["slug"]) == marca_slug.strip():
                marca_sel = m
                break
        if marca_sel is None:
            raise CanalAdsNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    else:
        marca_sel = marcas[0]

    marca_id = int(marca_sel["id"])
    fuso = str(marca_sel.get("fuso_horario") or "America/Sao_Paulo")
    cfg_pub = obter_configuracao_canal_publica(cfg, sessao, canal=prov, marca_slug=str(marca_sel["slug"]))

    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            """
            SELECT c.*, r.numero AS revisao_numero, r.fingerprint_sha256,
                   r.teto_centavos, r.inicio_iso, r.fim_iso, r.url_destino,
                   r.validada_nativa_em, r.validada_conta_id, r.validada_cred_hash
              FROM ads_canais_campanhas c
              JOIN ads_canais_revisoes r ON r.id = c.revisao_atual_id
             WHERE c.provedor = ? AND c.marca_id = ?
             ORDER BY c.id DESC
            """,
            (prov, marca_id),
        ).fetchall()
        cred_ativa = _obter_credencial_central_ativa_row(conn, prov)

    campanhas_out: list[dict[str, Any]] = []
    nativos_geridos: set[str] = set()
    rascunhos_count = ativas_count = pausadas_count = pendentes_count = 0

    for r in rows:
        d = dict(r)
        st = str(d["status"])
        if st == "rascunho":
            rascunhos_count += 1
        elif st == "ativa":
            ativas_count += 1
        elif st == "pausada":
            pausadas_count += 1
        elif st == "pendente_conciliacao":
            pendentes_count += 1
        if d.get("campanha_nativa_id"):
            nativos_geridos.add(normalizar_campanha_id_midia(str(d["campanha_nativa_id"])))
        tem_prova = bool(cred_ativa and _tem_prova_nativa_revisao(d, cred_ativa))
        campanhas_out.append(
            {
                "id": int(d["id"]),
                "provedor": prov,
                "nome": str(d["nome"]),
                "formato": str(d["formato"]),
                "formato_rotulo": info["formato_rotulo"],
                "status": st,
                "status_rotulo": STATUS_CAMPANHA_CANAL_ROTULOS.get(st, st),
                "revisao_numero": int(d["revisao_numero"]),
                "fingerprint_sha256": str(d["fingerprint_sha256"]),
                "teto_centavos": int(d["teto_centavos"]),
                "teto_reais": round(int(d["teto_centavos"]) / 100.0, 2),
                "inicio_iso": str(d["inicio_iso"]),
                "fim_iso": str(d["fim_iso"]),
                "url_destino": str(d["url_destino"]),
                "campanha_nativa_id": str(d["campanha_nativa_id"] or ""),
                "prova_nativa_ok": tem_prova,
            }
        )

    # Campanhas externas (somente leitura) já sincronizadas nos últimos 30 dias para esta marca (sem vazar outras marcas)
    hoje_utc = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date()
    ini_30 = (hoje_utc - dt.timedelta(days=30)).isoformat()
    fim_30 = hoje_utc.isoformat()
    linhas_midia = consultar_midia_efetiva_marca(
        cfg.db_path,
        marca_id=marca_id,
        inicio=ini_30,
        fim=fim_30,
        plataforma=prov,
        visao_midia="produto",
    )
    ext_agrup: dict[str, dict[str, Any]] = {}
    for ln in linhas_midia:
        cid_n = str(ln.get("campanha_id_norm") or "")
        if cid_n and cid_n in nativos_geridos:
            continue
        chave = cid_n or str(ln.get("campanha_nome") or "")
        slot = ext_agrup.setdefault(
            chave,
            {
                "campanha_id": cid_n,
                "campanha_nome": str(ln.get("campanha_nome") or cid_n),
                "investimento_centavos": 0,
                "cliques": 0,
                "conversoes": 0.0,
            },
        )
        slot["investimento_centavos"] += int(ln.get("investimento_centavos") or 0)
        slot["cliques"] += int(ln.get("cliques") or 0)
        slot["conversoes"] += float(ln.get("conversoes") or 0.0)
    externas = [
        {
            **v,
            "investimento_reais": round(v["investimento_centavos"] / 100.0, 2),
            "conversoes": round(v["conversoes"], 2),
        }
        for v in sorted(ext_agrup.values(), key=lambda x: -x["investimento_centavos"])
    ]

    # Se marca dona e aprovador, listar campanhas vigentes da conta central para atribuição por ID nativo (sem duplicar)
    atribuicao_central: list[dict[str, Any]] = []
    if cfg_pub["eh_dona_conta_central"] and sessao.pode_decidir:
        with connect(cfg.db_path) as conn:
            dona_info = _resolver_marca_dona_efetiva(conn, prov, cfg.marca_central)
        if dona_info and int(dona_info["marca_dona_id"]) == marca_id:
            linhas_cons = consultar_midia_efetiva_marca(
                cfg.db_path,
                marca_id=marca_id,
                inicio=ini_30,
                fim=fim_30,
                plataforma=prov,
                visao_midia="consolidado",
            )
            agrup_cent: dict[str, dict[str, Any]] = {}
            for ln in linhas_cons:
                if not identificavel_midia(ln):
                    continue
                cid_n = str(ln.get("campanha_id_norm") or "")
                if not cid_n:
                    continue
                dest_id = ln.get("marca_destino_id")
                fora_escopo = dest_id is not None and not sessao.tem_marca(int(dest_id))
                slot = agrup_cent.setdefault(
                    cid_n,
                    {
                        "campanha_id": cid_n,
                        "campanha_nome": str(ln.get("campanha_nome") or cid_n),
                        "inv_c": 0,
                        "destino_slug": None if fora_escopo else ln.get("destino_slug"),
                        "destino_nome": "Outra marca (fora do seu escopo)" if fora_escopo else (ln.get("destino_nome") or "Sem produto"),
                        "fora_escopo": fora_escopo,
                    },
                )
                slot["inv_c"] += int(ln.get("investimento_centavos") or 0)
            atribuicao_central = [
                {
                    "campanha_id": v["campanha_id"],
                    "campanha_nome": v["campanha_nome"],
                    "investimento_reais": round(v["inv_c"] / 100.0, 2),
                    "destino_slug": v["destino_slug"],
                    "destino_nome": v["destino_nome"],
                    "fora_escopo": v["fora_escopo"],
                }
                for v in sorted(agrup_cent.values(), key=lambda x: -x["inv_c"])
            ]

    # Defaults de período (amanhã 09:00 até +7 dias 23:59 no fuso da marca)
    try:
        tz_m = ZoneInfo(fuso)
    except ZoneInfoNotFoundError:
        tz_m = dt.timezone(dt.timedelta(hours=-3))
    agora_local = dt.datetime.fromtimestamp(clock(), tz=tz_m)
    ini_padrao = (agora_local + dt.timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    fim_padrao = (ini_padrao + dt.timedelta(days=7)).replace(hour=23, minute=59)

    return {
        "canal": info,
        "marcas": marcas,
        "marca": marca_sel,
        "campanhas": campanhas_out,
        "externas_somente_leitura": externas,
        "atribuicao_central": atribuicao_central,
        "config_escrita": cfg_pub,
        "total_campanhas": len(campanhas_out),
        "rascunhos_count": rascunhos_count,
        "ativas_count": ativas_count,
        "pausadas_count": pausadas_count,
        "pendentes_count": pendentes_count,
        "inicio_padrao_local": ini_padrao.strftime("%Y-%m-%dT%H:%M"),
        "fim_padrao_local": fim_padrao.strftime("%Y-%m-%dT%H:%M"),
        "correspondencias": GOOGLE_CORRESPONDENCIAS,
        "estrategias": GOOGLE_ESTRATEGIAS,
        "idiomas": IDIOMAS_SUPORTADOS if prov == "google_ads" else {"todos": "Todos os idiomas"},
        "tiktok_identidades": TIKTOK_IDENTIDADES,
        "tiktok_ctas": TIKTOK_CTAS,
        "tiktok_faixas_etarias": TIKTOK_FAIXAS_ETARIAS,
    }


def obter_detalhe_campanha_canal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    canal: str,
    campanha_id: int,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Retorna projeção sanitizada do detalhe da campanha (mascarando conta_id para marcas não donas)."""
    prov = normalizar_provedor_canal(canal)
    info = CANAIS_CATALOGO[prov]

    with connect(cfg.db_path) as conn:
        camp, rev, marca = _carregar_campanha_e_revisao_conn(
            conn, sessao, provedor=prov, campanha_id=campanha_id
        )
        revisoes = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, numero, fingerprint_sha256, nome, teto_centavos,
                       inicio_iso, fim_iso, validada_nativa_em, criado_por_username, criado_em
                  FROM ads_canais_revisoes
                 WHERE campanha_id = ?
                 ORDER BY numero DESC
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        aprov_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM ads_canais_aprovacoes
                 WHERE campanha_id = ? AND revisao_id = ?
                   AND consumida_em IS NULL AND invalidada_em IS NULL
                   AND fence_epoch = ? AND pausa_epoch = ?
                 ORDER BY id DESC
                """,
                (int(camp["id"]), int(rev["id"]), int(camp["fence_epoch"]), int(camp["pausa_epoch"])),
            ).fetchall()
            if not ok_de_anuncio_caiu(cfg, conn, r, clock())
        ]
        met_row = conn.execute(
            """
            SELECT * FROM ads_canais_metricas_snapshots
             WHERE campanha_id = ?
             ORDER BY id DESC LIMIT 1
            """,
            (int(camp["id"]),),
        ).fetchone()
        auditoria = [
            dict(r)
            for r in conn.execute(
                """
                SELECT quando, evento, username, detalhe
                  FROM ads_canais_auditoria
                 WHERE campanha_id = ?
                 ORDER BY id DESC LIMIT 40
                """,
                (int(camp["id"]),),
            ).fetchall()
        ]
        cred_ativa = _obter_credencial_central_ativa_row(conn, prov)
        conta_real_camp_db = str(camp["conta_id"] or (cred_ativa["conta_id"] if cred_ativa else ""))
        prova_parcial_raw = (
            _carregar_prova_parcial_persistida(
                camp, provedor=prov, conta_norm=conta_real_camp_db, marca_id=marca["id"]
            )
            if (camp["status"] == "pendente_conciliacao" and not camp["campanha_nativa_id"] and conta_real_camp_db)
            else None
        )
        pai_id_verificado = _id_nativo_valido_str(
            prova_parcial_raw.get("campanha_pai_id") if prova_parcial_raw else ""
        )
        id_alvo_atrib = str(camp["campanha_nativa_id"] or "") or pai_id_verificado
        ativo_atribuido_marca = False
        if id_alvo_atrib and cred_ativa and conta_real_camp_db:
            try:
                _exigir_ativo_identificado_e_atribuido_conn(
                    conn,
                    provedor=prov,
                    marca_dona_id=int(cred_ativa["marca_dona_id"]),
                    conta_norm=conta_real_camp_db,
                    campanha_nativa_id=id_alvo_atrib,
                    marca_destino_id=marca["id"],
                )
                ativo_atribuido_marca = True
            except CanalAdsAcessoNegadoErro:
                ativo_atribuido_marca = False
        usuario_aprovador_db = False
        try:
            _exigir_usuario_escopo_conn(conn, sessao, marca["id"], papel_minimo="aprovador")
            usuario_aprovador_db = True
        except CanalAdsAcessoNegadoErro:
            usuario_aprovador_db = False

    cfg_pub = obter_configuracao_canal_publica(cfg, sessao, canal=prov, marca_slug=marca["slug"])
    eh_dona_admin = bool(cfg_pub["pode_gerir_credencial"])
    conta_real_camp = conta_real_camp_db
    conta_ref = _conta_ref_hash(cfg, prov, conta_real_camp) if conta_real_camp else ""
    conta_exibicao = (
        conta_real_camp
        if (eh_dona_admin and conta_real_camp)
        else ("Conta central vinculada" if conta_real_camp else "Sem conta vinculada")
    )

    def _mascarar_conta_nao_dona(texto: str) -> str:
        if eh_dona_admin or not conta_real_camp or not texto:
            return texto
        s = texto.replace(conta_real_camp, "[CONTA_CENTRAL]")
        if prov == "google_ads" and len(conta_real_camp) == 10:
            fmt = f"{conta_real_camp[:3]}-{conta_real_camp[3:6]}-{conta_real_camp[6:]}"
            s = s.replace(fmt, "[CONTA_CENTRAL]")
        return s

    if not eh_dona_admin:
        auditoria = [
            {**au, "detalhe": _mascarar_conta_nao_dona(str(au.get("detalhe") or ""))}
            for au in auditoria
        ]

    aprov_por_acao: dict[str, dict[str, Any]] = {}
    for ap in aprov_rows:
        ac = str(ap["acao"])
        if ac not in aprov_por_acao:
            aprov_por_acao[ac] = {
                "id": int(ap["id"]),
                "acao": ac,
                "aprovado_por_username": str(ap["aprovado_por_username"]),
                "aprovado_em": str(ap["aprovado_em"]),
                "teto_centavos": int(ap["teto_centavos"]),
            }

    detalhes = json.loads(str(rev["detalhes_json"] or "{}"))
    ts_fim = _parse_iso_epoch(str(rev["fim_iso"]))
    periodo_vencido = bool(ts_fim is not None and ts_fim <= int(clock()))
    prova_nativa_ok = bool(cred_ativa and _tem_prova_nativa_revisao(rev, cred_ativa))

    try:
        estado_remoto = json.loads(str(camp["ultimo_estado_remoto_json"] or "{}"))
    except ValueError:
        estado_remoto = {}
    # Um produto acompanha seu estado; envelopes nativos, contas e recursos ficam
    # restritos ao administrador da central, inclusive quando aninhados.
    if not eh_dona_admin:
        estado_remoto = {k:v for k,v in estado_remoto.items() if k in
            ("status","status_campanha","status_grupo","status_anuncio","conforme","incerto","ok")
            and type(v) in (str,bool) and (not isinstance(v,str) or re.fullmatch(r"[A-Za-z_ -]{1,48}",v))} if isinstance(estado_remoto,dict) else {}

    metricas_snap = None
    if met_row:
        try:
            met_det = json.loads(str(met_row["detalhe_json"] or "{}"))
        except ValueError:
            met_det = {}
        metricas_snap = {
            "inicio": str(met_row["inicio"]),
            "fim": str(met_row["fim"]),
            "gasto_centavos": int(met_row["gasto_centavos"]),
            "gasto_reais": round(int(met_row["gasto_centavos"]) / 100.0, 2),
            "impressoes": int(met_row["impressoes"]),
            "cliques": int(met_row["cliques"]),
            "conversoes": round(float(met_row["conversoes"]), 2),
            "ctr_pct": met_det.get("ctr_pct", 0.0),
            "cpc_reais": met_det.get("cpc_reais"),
            "cpa_reais": met_det.get("cpa_reais"),
            "coletado_por_username": str(met_row["coletado_por_username"]),
            "coletado_em": str(met_row["coletado_em"]),
        }

    cred_bate_conta = bool(
        cred_ativa
        and conta_real_camp
        and normalizar_conta_canal(prov, str(cred_ativa["conta_id"])) == conta_real_camp
    )
    pode_emergencia_conta = bool(
        cred_bate_conta
        and usuario_aprovador_db
        and ativo_atribuido_marca
        and alcada_pausar_emergencia_ativa(cfg.config_dir, prov, sessao, conta_id=conta_real_camp)
    )
    modo_contencao_emergencia = bool(pode_emergencia_conta and not cfg_pub["gateway_escrita_ativo"])

    pode_verba = bool(cfg_pub["pode_autorizar_verba"])
    pode_pausar_normal = bool(
        cfg_pub["gateway_escrita_ativo"]
        and cred_bate_conta
        and usuario_aprovador_db
        and (
            alcada_canal_ativa(cfg.config_dir, prov, sessao, "autorizar_verba", conta_id=conta_real_camp)
            or alcada_canal_ativa(cfg.config_dir, prov, sessao, "administrar_conta", conta_id=conta_real_camp)
        )
    )
    pode_pausar = bool(
        camp["campanha_nativa_id"]
        and camp["status"] in ("ativa", "ativando", "pendente_conciliacao", "pausando")
        and (pode_pausar_normal or pode_emergencia_conta)
    )
    pode_inspecionar = bool(
        camp["campanha_nativa_id"]
        and (
            (cfg_pub["gateway_escrita_ativo"] and cred_bate_conta and sessao.pode_decidir)
            or pode_emergencia_conta
        )
    )

    criacao_parcial_pub: dict[str, Any] | None = None
    if prova_parcial_raw is not None:
        ids_nat_raw = prova_parcial_raw.get("ids_nativos")
        ids_nat_pub = (
            {str(k): str(v) for k, v in ids_nat_raw.items() if v}
            if isinstance(ids_nat_raw, Mapping)
            else {}
        )
        criacao_parcial_pub = {
            "etapa": str(prova_parcial_raw.get("etapa") or ""),
            "codigo": str(prova_parcial_raw.get("codigo") or ""),
            "campanha_pai_id": pai_id_verificado,
            "ids_nativos": ids_nat_pub,
            "contencao_pai_confirmada_pausada": bool(
                prova_parcial_raw.get("contencao_pai_confirmada_pausada") is True
            ),
            "contencao_pai_status": str(prova_parcial_raw.get("contencao_pai_status") or ""),
            "contencao_pai_em": prova_parcial_raw.get("contencao_pai_em"),
            "inspecao_pai_status": str(prova_parcial_raw.get("inspecao_pai_status") or ""),
            "inspecao_pai_em": prova_parcial_raw.get("inspecao_pai_em"),
            "registrado_em": prova_parcial_raw.get("registrado_em"),
            "revisao_id": int(prova_parcial_raw.get("revisao_id") or 0),
            "operacao_id": int(prova_parcial_raw.get("operacao_id") or 0),
            "conta_ref": str(prova_parcial_raw.get("conta_ref") or conta_ref),
            "conta_id": conta_real_camp if eh_dona_admin else "",
            "exige_conferencia_externa": not bool(pai_id_verificado),
        }

    exige_conferencia_externa = bool(
        camp["status"] == "pendente_conciliacao"
        and not camp["campanha_nativa_id"]
        and not pai_id_verificado
    )
    pode_inspecionar_pai = bool(
        camp["status"] == "pendente_conciliacao"
        and not camp["campanha_nativa_id"]
        and pai_id_verificado
        and ativo_atribuido_marca
        and (
            (cfg_pub["gateway_escrita_ativo"] and cred_bate_conta and sessao.pode_decidir)
            or pode_emergencia_conta
        )
    )
    pode_conter_pai = bool(
        camp["status"] == "pendente_conciliacao"
        and not camp["campanha_nativa_id"]
        and pai_id_verificado
        and ativo_atribuido_marca
        and (pode_pausar_normal or pode_emergencia_conta)
    )

    return {
        "canal": info,
        "marca": marca,
        "campanha": {
            "id": int(camp["id"]),
            "provedor": prov,
            "nome": str(camp["nome"]),
            "formato": str(camp["formato"]),
            "formato_rotulo": info["formato_rotulo"],
            "status": str(camp["status"]),
            "status_rotulo": STATUS_CAMPANHA_CANAL_ROTULOS.get(str(camp["status"]), str(camp["status"])),
            "campanha_nativa_id": str(camp["campanha_nativa_id"] or ""),
            "conta_id": conta_real_camp if eh_dona_admin else "",
            "conta_id_exibicao": conta_exibicao,
            "conta_ref_hash": conta_ref,
            "pendente_motivo": _mascarar_conta_nao_dona(str(camp["pendente_motivo"] or "")),
            "ultimo_estado_em": camp["ultimo_estado_em"],
            "ultima_pausa_confirmada_em": camp["ultima_pausa_confirmada_em"],
        },
        "revisao": {
            "id": int(rev["id"]),
            "numero": int(rev["numero"]),
            "fingerprint_sha256": str(rev["fingerprint_sha256"]),
            "nome": str(rev["nome"]),
            "url_destino": str(rev["url_destino"]),
            "teto_centavos": int(rev["teto_centavos"]),
            "teto_reais": round(int(rev["teto_centavos"]) / 100.0, 2),
            "inicio_iso": str(rev["inicio_iso"]),
            "fim_iso": str(rev["fim_iso"]),
            "inicio_local_input": _formatar_local_input(str(rev["inicio_iso"]), marca["fuso_horario"]),
            "fim_local_input": _formatar_local_input(str(rev["fim_iso"]), marca["fuso_horario"]),
            "detalhes": detalhes,
            "validada_nativa_em": rev["validada_nativa_em"],
            "validada_detalhe": str(rev["validada_detalhe"] or ""),
            "prova_nativa_ok": prova_nativa_ok,
        },
        "config_escrita": cfg_pub,
        "aprov_por_acao": aprov_por_acao,
        "periodo_vencido": periodo_vencido,
        "criacao_parcial": criacao_parcial_pub,
        "exige_conferencia_externa": exige_conferencia_externa,
        "modo_contencao_emergencia": modo_contencao_emergencia,
        "pode_editar_rascunho": bool(
            sessao.pode_editar and not camp["campanha_nativa_id"] and camp["status"] in ("rascunho", "erro")
        ),
        "pode_validar_nativa": bool(
            sessao.pode_editar
            and not camp["campanha_nativa_id"]
            and camp["status"] in ("rascunho", "erro")
            and cfg_pub["gateway_verificado"]
            and not periodo_vencido
        ),
        "pode_autorizar_verba": pode_verba,
        "pode_pausar": pode_pausar,
        "pode_inspecionar": pode_inspecionar,
        "pode_inspecionar_pai": pode_inspecionar_pai,
        "pode_conter_pai": pode_conter_pai,
        "ultimo_estado_remoto": estado_remoto,
        "metricas": metricas_snap,
        "revisoes": revisoes,
        "auditoria": auditoria,
        "correspondencias": GOOGLE_CORRESPONDENCIAS,
        "estrategias": GOOGLE_ESTRATEGIAS,
        "idiomas": IDIOMAS_SUPORTADOS if prov == "google_ads" else {"todos": "Todos os idiomas"},
        "tiktok_identidades": TIKTOK_IDENTIDADES,
        "tiktok_ctas": TIKTOK_CTAS,
        "tiktok_faixas_etarias": TIKTOK_FAIXAS_ETARIAS,
    }
