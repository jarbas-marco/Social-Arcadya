"""Alçadas explícitas e dedicadas por rede/conta para Google Ads e TikTok Ads.

Princípios (fail-closed e sem conflito com `alcadas-meta-ads.json`):
- Aprovação editorial e credencial técnica NÃO autorizam gasto.
- O arquivo privado `alcadas-ads-canais.json` em `SOCIAL_CONFIG_DIR` (modo 0600, regular,
  sem symlink, proprietário do processo) é lido a cada ação: revogação tem efeito imediato
  no próximo POST, sem reiniciar o serviço e sem autoinscrição por formulário.
- Cada provedor (`google_ads`, `tiktok_ads`) possui sua própria allowlist de `contas` e
  separação estrita entre:
  - `administrar_conta`: cadastrar/rotacionar/testar/desautorizar a credencial operacional.
  - `autorizar_verba`: pessoa da alçada que aprova revisão+teto+período,
    publica pausada e ativa veiculação com gasto.
  - Alçada opcional e explícita de contenção de emergência (`contas_para_pausar` +
    `pausar_emergencia`): permite apenas inspecionar/pausar ativos previamente
    identificados e atribuídos naquela conta exata mesmo após revogação de `contas`
    ou `autorizar_verba`, sem fallback implícito e jamais liberando outra operação.
- Ter alçada em um provedor ou em Meta Ads nunca concede acesso em outro provedor.
"""
from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from app.auth import AuthErro, SessaoAtiva, validar_username

ARQUIVO = "alcadas-ads-canais.json"
PROVEDORES_ALCADA = ("google_ads", "tiktok_ads")
ALCADAS_CANAL = ("administrar_conta", "autorizar_verba")
ALCADA_PAUSAR_EMERGENCIA = "pausar_emergencia"
CHAVE_CONTAS_PARA_PAUSAR = "contas_para_pausar"
_ALCADAS_BLOCO = (*ALCADAS_CANAL, ALCADA_PAUSAR_EMERGENCIA)
_CHAVES_CONTAS_BLOCO = ("contas", CHAVE_CONTAS_PARA_PAUSAR)
_MAX_ARQUIVO_BYTES = 32768
_MAX_ITENS = 128


def normalizar_conta_canal(provedor: str, conta_id: str | None) -> str:
    prov = (provedor or "").strip().lower()
    raw = (conta_id or "").strip()
    if not raw:
        return ""
    if prov == "google_ads":
        return re.sub(r"[\s-]", "", raw)
    if prov == "tiktok_ads":
        return re.sub(r"\s+", "", raw)
    return ""


def conta_canal_valida(provedor: str, conta_id: str | None) -> bool:
    prov = (provedor or "").strip().lower()
    norm = normalizar_conta_canal(prov, conta_id)
    if not norm:
        return False
    if prov == "google_ads":
        return re.fullmatch(r"[0-9]{10}", norm) is not None
    if prov == "tiktok_ads":
        return re.fullmatch(r"[0-9]{5,32}", norm) is not None
    return False


def _validar_bloco_provedor(prov: str, bloco: Any) -> dict[str, frozenset[str]] | None:
    if not isinstance(bloco, dict):
        return None
    chaves_permitidas = {*_CHAVES_CONTAS_BLOCO, *_ALCADAS_BLOCO}
    if set(bloco.keys()) - chaves_permitidas:
        return None
    out: dict[str, frozenset[str]] = {}
    for acao in _ALCADAS_BLOCO:
        nomes = bloco.get(acao, [])
        if not isinstance(nomes, list) or len(nomes) > _MAX_ITENS:
            return None
        out[acao] = frozenset(validar_username(n) for n in nomes)
    for chave_contas in _CHAVES_CONTAS_BLOCO:
        contas_raw = bloco.get(chave_contas, [])
        if not isinstance(contas_raw, list) or len(contas_raw) > _MAX_ITENS:
            return None
        contas_norm: set[str] = set()
        for item in contas_raw:
            if not isinstance(item, str) or not conta_canal_valida(prov, item):
                return None
            contas_norm.add(normalizar_conta_canal(prov, item))
        out[chave_contas] = frozenset(contas_norm)
    return out


def _carregar(config_dir: Path) -> dict[str, dict[str, frozenset[str]]]:
    try:
        fd = os.open(Path(config_dir) / ARQUIVO, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.geteuid()
                or (st.st_mode & 0o077)
                or st.st_size > _MAX_ARQUIVO_BYTES
            ):
                return {}
            bruto = fp.read(_MAX_ARQUIVO_BYTES + 1)
        if len(bruto) > _MAX_ARQUIVO_BYTES:
            return {}
        obj = json.loads(bruto)
        if not isinstance(obj, dict) or obj.get("versao") != 1:
            return {}
        if set(obj.keys()) - {"versao", *PROVEDORES_ALCADA}:
            return {}
        resultado: dict[str, dict[str, frozenset[str]]] = {}
        for prov in PROVEDORES_ALCADA:
            if prov in obj:
                bloco = _validar_bloco_provedor(prov, obj[prov])
                if bloco is None:
                    return {}
                resultado[prov] = bloco
        return resultado
    except (OSError, ValueError, TypeError, AuthErro):
        return {}


def conta_canal_habilitada(config_dir: Path, provedor: str, conta_id: str) -> bool:
    """Confirma que a conta do provedor consta explicitamente na allowlist externa."""
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA or not conta_canal_valida(prov, conta_id):
        return False
    conta_norm = normalizar_conta_canal(prov, conta_id)
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return False
    return conta_norm in bloco.get("contas", ())


def listar_contas_canal_habilitadas(config_dir: Path, provedor: str) -> tuple[str, ...]:
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA:
        return ()
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return ()
    return tuple(sorted(bloco.get("contas", ())))


def alcada_canal_ativa(
    config_dir: Path,
    provedor: str,
    sessao: SessaoAtiva | None,
    acao: str,
    *,
    conta_id: str | None = None,
) -> bool:
    """Valida alçada explícita do provedor (complementa papel aprovador e escopo de marca)."""
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA or acao not in ALCADAS_CANAL:
        return False
    if sessao is None or not sessao.pode_decidir:
        return False
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return False
    if sessao.username not in bloco.get(acao, ()):
        return False
    if conta_id is not None:
        if not conta_canal_valida(prov, conta_id):
            return False
        if normalizar_conta_canal(prov, conta_id) not in bloco.get("contas", ()):
            return False
    return True


def exigir_alcada_canal(
    config_dir: Path,
    provedor: str,
    sessao: SessaoAtiva | None,
    acao: str,
    *,
    conta_id: str | None = None,
) -> None:
    if not alcada_canal_ativa(config_dir, provedor, sessao, acao, conta_id=conta_id):
        raise PermissionError(
            "Esta ação exige alçada explícita dedicada ao canal de mídia paga e conta habilitada."
        )


def conta_canal_habilitada_para_pausar(config_dir: Path, provedor: str, conta_id: str) -> bool:
    """Confirma que a conta consta EXPLICITAMENTE em `contas_para_pausar` (sem fallback para `contas`)."""
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA or not conta_canal_valida(prov, conta_id):
        return False
    conta_norm = normalizar_conta_canal(prov, conta_id)
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return False
    return conta_norm in bloco.get(CHAVE_CONTAS_PARA_PAUSAR, ())


def listar_contas_canal_para_pausar(config_dir: Path, provedor: str) -> tuple[str, ...]:
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA:
        return ()
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return ()
    return tuple(sorted(bloco.get(CHAVE_CONTAS_PARA_PAUSAR, ())))


def alcada_pausar_emergencia_ativa(
    config_dir: Path,
    provedor: str,
    sessao: SessaoAtiva | None,
    *,
    conta_id: str,
) -> bool:
    """Valida alçada explícita `pausar_emergencia` + `contas_para_pausar` para usuário e conta exatos.

    Sem fallback implícito para `contas`, `autorizar_verba` ou `administrar_conta`.
    Funciona mesmo quando a conta ou o operador foram removidos de `contas`/`autorizar_verba`.
    """
    prov = (provedor or "").strip().lower()
    if prov not in PROVEDORES_ALCADA:
        return False
    if sessao is None or not sessao.pode_decidir:
        return False
    if not conta_canal_valida(prov, conta_id):
        return False
    conta_norm = normalizar_conta_canal(prov, conta_id)
    bloco = _carregar(config_dir).get(prov)
    if not bloco:
        return False
    if sessao.username not in bloco.get(ALCADA_PAUSAR_EMERGENCIA, ()):
        return False
    if conta_norm not in bloco.get(CHAVE_CONTAS_PARA_PAUSAR, ()):
        return False
    return True


def exigir_alcada_pausar_emergencia(
    config_dir: Path,
    provedor: str,
    sessao: SessaoAtiva | None,
    *,
    conta_id: str,
) -> None:
    if not alcada_pausar_emergencia_ativa(config_dir, provedor, sessao, conta_id=conta_id):
        raise PermissionError(
            "Esta contenção de emergência exige usuário em 'pausar_emergencia' e conta exata em 'contas_para_pausar'."
        )
