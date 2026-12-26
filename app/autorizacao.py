"""Quem deu o ok ainda pode dar? A pergunta é refeita na hora de publicar, de gastar e de abrir um link."""
from __future__ import annotations

import datetime as dt
import sqlite3
import time
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from app.ads_alcada import alcada_ativa, conta_habilitada
from app.ads_canais_alcada import alcada_canal_ativa, conta_canal_habilitada
from app.config import AppConfig
from app.db import connect
from app.lotes import SEM_DIREITO_SQL

OK_ANUNCIO_VALE_SEGUNDOS = 24 * 3600


def pessoa_decide(
    conn: sqlite3.Connection, marca_id: int, *, usuario_id: int | None = None, username: str = ""
) -> bool:
    """A pessoa está ativa, é aprovadora e alcança a marca, que também precisa estar ativa."""
    campo, valor = ("u.id", int(usuario_id)) if usuario_id is not None else ("u.username", username)
    return conn.execute(
        f"""
        SELECT 1 FROM usuarios u
          JOIN usuario_marcas um ON um.usuario_id = u.id
          JOIN marcas m ON m.id = um.marca_id
         WHERE {campo} = ? AND u.ativo = 1 AND u.papel = 'aprovador' AND m.id = ? AND m.ativa = 1
        """,
        (valor, int(marca_id)),
    ).fetchone() is not None


def imagem_sem_direito(conn: sqlite3.Connection, revisao_id: Any) -> str:
    """Frase com o nome da imagem do anúncio da Meta que a marca não pode usar, ou texto vazio."""
    achada = conn.execute(
        f"""SELECT d.nome_arquivo FROM anuncios_revisao_variantes v
              JOIN anuncios_midias m ON m.id IN (v.midia_id, v.capa_midia_id)
              JOIN ativos_midia d ON d.marca_id = m.marca_id AND d.sha256 = m.sha256
             WHERE v.revisao_id = ? AND {SEM_DIREITO_SQL} LIMIT 1""",
        (int(revisao_id),),
    ).fetchone()
    return f"“{achada['nome_arquivo']}” não está liberada para uso no Estúdio. Libere, ou troque a imagem do anúncio." if achada else ""


def ok_de_anuncio_caiu(
    cfg: AppConfig, conn: sqlite3.Connection, ok: Mapping[str, Any], agora_ts: float | None
) -> str:
    """Motivo pelo qual o ok de um anúncio, de qualquer rede, não vale mais, ou texto vazio.

    `agora_ts=None` não confere o prazo: serve para rever uma operação que já começou dentro dele.
    """
    autor = SimpleNamespace(
        usuario_id=int(ok["aprovado_por_usuario_id"]), username=str(ok["aprovado_por_username"]), pode_decidir=True
    )
    conta = str(ok["conta_id"])
    if "provedor" in ok.keys():
        conta_vale = conta_canal_habilitada(cfg.config_dir, str(ok["provedor"]), conta)
        libera_verba = alcada_canal_ativa(cfg.config_dir, str(ok["provedor"]), autor, "autorizar_verba", conta_id=conta)
    else:
        conta_vale = conta_habilitada(cfg.config_dir, conta)
        # Na Meta, criar pausado não gasta e não pede quem libera verba; ligar, religar e mudar verba pedem.
        libera_verba = ok["acao"] == "publicar_pausada" or alcada_ativa(cfg.config_dir, autor, "autorizar_verba")
    if not pessoa_decide(conn, ok["marca_id"], usuario_id=autor.usuario_id):
        return "Quem deu o ok não aprova mais nesta marca. É preciso um novo ok."
    if not conta_vale:
        return "A conta de anúncios foi retirada de quem libera verba. É preciso um novo ok."
    if not libera_verba:
        return "Quem deu o ok não pode mais liberar verba. É preciso um novo ok."
    if "provedor" not in ok.keys() and (sem_direito := imagem_sem_direito(conn, ok["revisao_id"])):
        return sem_direito
    if agora_ts is not None:
        dado_em = dt.datetime.fromisoformat(str(ok["aprovado_em"]).replace("Z", "+00:00")).timestamp()
        if agora_ts - dado_em >= OK_ANUNCIO_VALE_SEGUNDOS:
            return "O ok valia por 24 horas e venceu. É preciso um novo ok."
    return ""


def derrubar_ok_de_anuncio(conn: sqlite3.Connection, ok: Mapping[str, Any], motivo: str, clock: Callable[[], float]) -> int:
    """Invalida o ok de vez e registra. Um ok derrubado não volta: é preciso dar outro."""
    quando = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")
    de_canal = "provedor" in ok.keys()
    caiu = conn.execute(
        f"UPDATE {'ads_canais_aprovacoes' if de_canal else 'anuncios_aprovacoes'} SET invalidada_em = ?, invalidada_motivo = ?"
        " WHERE id = ? AND consumida_em IS NULL AND invalidada_em IS NULL",
        (quando, motivo[:120], int(ok["id"])),
    ).rowcount
    if caiu:
        registro = {
            "campanha_id": ok["campanha_id"], "marca_id": ok["marca_id"], "revisao_id": ok["revisao_id"], "quando": quando,
            "evento": "ok_perdido", "username": "sistema", "detalhe": f"aprov_id={ok['id']} {motivo}",
            **({"provedor": ok["provedor"]} if de_canal else {}),
        }
        conn.execute(
            f"INSERT INTO {'ads_canais_auditoria' if de_canal else 'anuncios_auditoria'} ({', '.join(registro)})"
            f" VALUES ({', '.join('?' for _ in registro)})",
            tuple(registro.values()),
        )
    return caiu


def recolher_oks_de_anuncio(cfg: AppConfig, *, clock: Callable[[], float] = time.time) -> int:
    """Derruba os oks abertos, da Meta, do Google e do TikTok, que venceram ou perderam pessoa, marca, verba ou conta.

    Roda a cada ciclo e logo depois de cada mudança no painel: quem sai e volta não traz o ok de volta.
    """
    recolhidos = 0
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for rede in ("anuncios", "ads_canais"):
            # O ok de uma operação em andamento fica com ela, que o confere de novo antes de cada escrita.
            abertos = conn.execute(
                f"""SELECT a.* FROM {rede}_aprovacoes a JOIN {rede}_campanhas c ON c.id = a.campanha_id
                     WHERE a.consumida_em IS NULL AND a.invalidada_em IS NULL
                       AND NOT EXISTS (SELECT 1 FROM {rede}_operacoes o WHERE o.id = c.operacao_ativa_id AND o.aprovacao_id = a.id)"""
            ).fetchall()
            for ok in abertos:
                motivo = ok_de_anuncio_caiu(cfg, conn, ok, clock())
                if motivo:
                    recolhidos += derrubar_ok_de_anuncio(conn, ok, motivo, clock)
    return recolhidos
