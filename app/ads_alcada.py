"""Alçadas explícitas para mídia paga. Aprovação editorial não autoriza gasto.

Quem define é o administrador, na tela, com a senha de novo. O arquivo privado é lido a cada
ação: tirar alguém vale já no próximo clique, sem reiniciar o serviço.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from app.auth import (
    AuthErro,
    SessaoAtiva,
    descontar_tentativa,
    registrar_auditoria,
    reservar_tentativa,
    validar_username,
    verificar_hash_senha,
)
from app.config import AppConfig, atomic_write_private
from app.db import connect, utc_now_iso

ARQUIVO = "alcadas-meta-ads.json"
ALCADAS = ("administrar_conta", "consultar_cobranca", "autorizar_verba")
AUTORIA = ("definido_por", "definido_em")
ESCOPO_SENHA = "confirmar_senha"


def _carregar(config_dir: Path) -> dict[str, frozenset[str]]:
    try:
        fd = os.open(Path(config_dir) / ARQUIVO, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o077) or st.st_size > 16384:
                return {}
            bruto = fp.read(16385)
        if len(bruto) > 16384:
            return {}
        obj = json.loads(bruto)
        if not isinstance(obj, dict) or obj.get("versao") != 1 or set(obj) - {"versao", "contas", *ALCADAS, *AUTORIA}:
            return {}
        out = {}
        for acao in ALCADAS:
            nomes = obj.get(acao, [])
            if not isinstance(nomes, list) or len(nomes) > 128:
                return {}
            out[acao] = frozenset(validar_username(n) for n in nomes)
        contas = obj.get("contas", [])
        if not isinstance(contas,list) or len(contas) > 128 or any(
            not isinstance(c, str) or re.fullmatch(r"act_[0-9]{5,32}", c) is None for c in contas
        ):
            return {}
        out["contas"] = frozenset(contas)
        return out
    except (OSError, ValueError, TypeError, AuthErro):
        return {}


def alcada_ativa(config_dir: Path, sessao: SessaoAtiva | None, acao: str) -> bool:
    """Complementa (não substitui) o escopo de marcas e o aceite da revisão/valor."""
    if acao not in ALCADAS or sessao is None or not sessao.pode_decidir:
        return False
    return sessao.username in _carregar(config_dir).get(acao, ())


def exigir_alcada(config_dir: Path, sessao: SessaoAtiva | None, acao: str) -> None:
    if not alcada_ativa(config_dir, sessao, acao):
        raise PermissionError("Esta ação exige alçada explícita de mídia paga além da aprovação editorial.")


def conta_habilitada(config_dir: Path, conta: str) -> bool:
    """Limite externo, independente das marcas editáveis pelo usuário no painel."""
    return conta in _carregar(config_dir).get("contas", ())


def eh_administrador(cfg: AppConfig, sessao: SessaoAtiva | None) -> bool:
    """Único lugar que decide quem é administrador nas telas de verba e de mídia."""
    return sessao is not None and sessao.administrador


def confirmar_senha(
    cfg: AppConfig, sessao: SessaoAtiva, senha: str, *, clock: Callable[[], float] = time.time
) -> None:
    """Pede a senha de quem já entrou. Cinco erros seguram novas tentativas por 15 minutos."""
    agora = int(clock())
    with connect(cfg.db_path) as conn:
        # Reserva antes de conferir: pedidos ao mesmo tempo não passam juntos pela contagem.
        conn.execute("BEGIN IMMEDIATE")
        reserva = reservar_tentativa(
            conn, [(ESCOPO_SENHA, sessao.username, cfg.lockout_max_failures)], agora, cfg.lockout_window_seconds
        )
        linha = conn.execute(
            "SELECT senha_hash FROM usuarios WHERE id = ? AND ativo = 1", (sessao.usuario_id,)
        ).fetchone()
    if reserva is None:
        raise AuthErro("Muitas senhas erradas. Espere 15 minutos e tente de novo. Nada foi mudado.")
    confere = bool(linha and verificar_hash_senha(str(linha["senha_hash"]), senha))
    with connect(cfg.db_path) as conn:
        if confere:
            descontar_tentativa(conn, reserva)
            return
        registrar_auditoria(
            conn, evento="senha_nao_confere", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe="quem_libera_verba",
        )
    raise AuthErro("A senha não confere. Nada foi mudado.")


def normalizar_contas(texto: str) -> list[str]:
    """Aceita o número da conta como a Meta mostra ou com `act_`, um por linha ou separados por vírgula."""
    contas: list[str] = []
    for item in re.split(r"[\s,;]+", (texto or "").strip()):
        if not item:
            continue
        numero = item.lower().removeprefix("act_").replace("-", "")
        if re.fullmatch(r"[0-9]{5,32}", numero) is None:
            raise AuthErro(f"“{item[:40]}” não é um número de conta de anúncios. Use só os números, como na Meta.")
        if f"act_{numero}" not in contas:
            contas.append(f"act_{numero}")
    if len(contas) > 128:
        raise AuthErro("São contas demais. O máximo é 128.")
    return contas


def ler_definicao(cfg: AppConfig) -> dict[str, Any]:
    """O que a tela mostra: contas, pessoas com cada autorização e quem definiu."""
    regras = _carregar(cfg.config_dir)
    autoria = {"definido_por": "", "definido_em": ""}
    if regras:
        bruto = json.loads((Path(cfg.config_dir) / ARQUIVO).read_text(encoding="utf-8"))
        autoria = {campo: str(bruto.get(campo) or "")[:64] for campo in AUTORIA}
    with connect(cfg.db_path) as conn:
        pessoas = [
            {"username": str(r["username"]), "nome": str(r["nome"])}
            for r in conn.execute(
                "SELECT username, nome FROM usuarios WHERE ativo = 1 AND papel = 'aprovador' ORDER BY id"
            )
        ]
    for pessoa in pessoas:
        pessoa["libera_verba"] = pessoa["username"] in regras.get("autorizar_verba", ())
        pessoa["cuida_da_conta"] = pessoa["username"] in regras.get("administrar_conta", ())
    return {"contas": sorted(regras.get("contas", ())), "pessoas": pessoas, **autoria}


def definir_alcadas(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    contas: str,
    liberam_verba: Iterable[str],
    cuidam_da_conta: Iterable[str],
    senha: str,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Grava quem libera verba e em quais contas. Lista vazia fecha: ninguém gasta."""
    if not eh_administrador(cfg, sessao):
        raise PermissionError("Só o administrador define quem libera verba.")
    lista = normalizar_contas(contas)
    liberam = sorted({validar_username(n) for n in liberam_verba})
    cuidam = sorted({validar_username(n) for n in cuidam_da_conta})
    confirmar_senha(cfg, sessao, senha, clock=clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        aptos = {
            str(r["username"])
            for r in conn.execute("SELECT username FROM usuarios WHERE ativo = 1 AND papel = 'aprovador'")
        }
        if not set(liberam) | set(cuidam) <= aptos:
            raise AuthErro("Só quem é aprovador e está ativo pode mexer com verba. Recarregue a tela e tente de novo.")
        registrar_auditoria(
            conn, evento="verba_definida", usuario_id=sessao.usuario_id, username=sessao.username,
            detalhe=f"contas={','.join(lista) or 'nenhuma'}; liberam={','.join(liberam) or 'ninguém'}; "
                    f"cuidam={','.join(cuidam) or 'ninguém'}",
        )
        # Dentro da transação: se o arquivo não gravar, o registro também não fica.
        atomic_write_private(
            Path(cfg.config_dir) / ARQUIVO,
            json.dumps(
                {
                    "versao": 1,
                    "contas": lista,
                    "autorizar_verba": liberam,
                    "administrar_conta": cuidam,
                    "consultar_cobranca": cuidam,
                    "definido_por": sessao.username,
                    "definido_em": utc_now_iso(),
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
        )
    return ler_definicao(cfg)
