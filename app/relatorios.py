"""Relatório semanal por marca (publicações, falhas/atrasos e métricas 24h/72h)."""
from __future__ import annotations

import datetime as dt
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.auth import SessaoAtiva, listar_marcas_usuario
from app.config import AppConfig
from app.db import connect
from app.metricas import (
    consultar_crescimento_contas_marca,
    consultar_ranking_criativos_organicos,
    listar_metricas_por_ordens,
)
from app.ordens import STATUS_ORDEM_LABELS, formatar_horario_marca
from app.redes_catalogo import obter_rede

class RelatorioErro(ValueError):
    """Erro de validação de parâmetros do relatório."""


class RelatorioAcessoNegadoErro(PermissionError):
    """Marca inexistente ou fora do escopo autorizado do usuário."""


def _tz_marca(fuso: str) -> ZoneInfo:
    try:
        return ZoneInfo(fuso or "America/Sao_Paulo")
    except ZoneInfoNotFoundError:
        return ZoneInfo("America/Sao_Paulo")


def _resolver_periodo(
    fuso: str,
    *,
    inicio: str | None,
    fim: str | None,
    clock: Callable[[], float],
) -> tuple[dt.date, dt.date, str, str]:
    tz = _tz_marca(fuso)
    hoje_local = dt.datetime.fromtimestamp(clock(), tz=tz).date()

    if inicio and fim:
        try:
            d_ini = dt.date.fromisoformat(inicio.strip())
            d_fim = dt.date.fromisoformat(fim.strip())
        except ValueError as exc:
            raise RelatorioErro("Datas inválidas no filtro de período (use YYYY-MM-DD).") from exc
    elif inicio:
        try:
            d_ini = dt.date.fromisoformat(inicio.strip())
        except ValueError as exc:
            raise RelatorioErro("Data inicial inválida (use YYYY-MM-DD).") from exc
        d_fim = d_ini + dt.timedelta(days=6)
    elif fim:
        try:
            d_fim = dt.date.fromisoformat(fim.strip())
        except ValueError as exc:
            raise RelatorioErro("Data final inválida (use YYYY-MM-DD).") from exc
        d_ini = d_fim - dt.timedelta(days=6)
    else:
        d_fim = hoje_local
        d_ini = hoje_local - dt.timedelta(days=6)

    if d_ini > d_fim:
        raise RelatorioErro("Período inválido: data inicial posterior à data final.")
    if (d_fim - d_ini).days > 366:
        raise RelatorioErro("Período máximo permitido no relatório é de 366 dias.")

    ini_utc = (
        dt.datetime(d_ini.year, d_ini.month, d_ini.day, 0, 0, 0, tzinfo=tz)
        .astimezone(dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )
    fim_utc = (
        dt.datetime(d_fim.year, d_fim.month, d_fim.day, 23, 59, 59, tzinfo=tz)
        .astimezone(dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )
    return d_ini, d_fim, ini_utc, fim_utc


def gerar_relatorio_semanal(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    inicio: str | None = None,
    fim: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Gera o relatório semanal consolidado estritamente dentro do escopo da marca autorizada."""
    marcas = listar_marcas_usuario(cfg.db_path, sessao.usuario_id)
    if marca_slug:
        marca = next((m for m in marcas if m["slug"] == marca_slug.strip()), None)
        if not marca:
            raise RelatorioAcessoNegadoErro("Marca não encontrada ou fora do escopo autorizado.")
    else:
        if not marcas:
            return {
                "marca": None,
                "marcas": [],
                "periodo": None,
                "resumo_ordens": {},
                "publicadas": [],
                "falhas_bloqueadas": [],
                "atrasadas": [],
                "em_andamento": [],
                "crescimento": None,
                "perfil_social": {"tem_dados": False, "por_conta": [], "por_rede": []},
                "ranking_organico": [],
                "contas_marca": [],
            }
        marca = marcas[0]

    return gerar_relatorio_semanal_marca(
        cfg,
        marca,
        marcas_disponiveis=marcas,
        inicio=inicio,
        fim=fim,
        clock=clock,
    )


def gerar_relatorio_semanal_marca(
    cfg: AppConfig,
    marca: dict[str, Any],
    *,
    marcas_disponiveis: list[dict[str, Any]] | None = None,
    inicio: str | None = None,
    fim: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Gera o relatório semanal para uma marca já autorizada/resolvida."""
    marcas = marcas_disponiveis if marcas_disponiveis is not None else [marca]
    marca_id = int(marca["id"])
    d_ini, d_fim, ini_utc, fim_utc = _resolver_periodo(
        marca["fuso_horario"],
        inicio=inicio,
        fim=fim,
        clock=clock,
    )
    ini_iso = d_ini.isoformat()
    fim_iso = d_fim.isoformat()

    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            """
            SELECT o.*,
                   l.codigo AS lote_codigo, l.nome AS lote_nome,
                   r.rotulo AS revisao_rotulo,
                   p.codigo_peca, p.titulo AS peca_titulo, p.formato AS peca_formato,
                   c.nome AS conta_nome, c.provedor AS conta_provedor,
                   COALESCE(
                       o.publicada_em,
                       (SELECT MIN(a.quando) FROM auditoria_ordens a WHERE a.ordem_id = o.id AND a.status_novo = 'publicada'),
                       o.atualizado_em
                   ) AS publicada_ref
              FROM ordens_envio o
              JOIN lotes l ON l.id = o.lote_id
              JOIN lote_revisoes r ON r.id = o.revisao_id
              JOIN lote_pecas p ON p.id = o.peca_id
              JOIN contas_sociais c ON c.id = o.conta_id
             WHERE o.marca_id = ?
               AND (
                   (o.status IN ('publicada', 'removida') AND COALESCE(o.publicada_em, o.atualizado_em) >= ? AND COALESCE(o.publicada_em, o.atualizado_em) <= ?)
                   OR (o.agendado_para IS NOT NULL AND o.agendado_para >= ? AND o.agendado_para <= ?)
                   OR (o.criado_em >= ? AND o.criado_em <= ?)
               )
             ORDER BY COALESCE(o.publicada_em, o.agendado_para, o.criado_em) ASC, o.id ASC
            """,
            (marca_id, ini_utc, fim_utc, ini_utc, fim_utc, ini_utc, fim_utc),
        ).fetchall()

    ordem_ids = [int(r["id"]) for r in rows]
    metricas_map = listar_metricas_por_ordens(cfg.db_path, ordem_ids)

    publicadas: list[dict[str, Any]] = []
    falhas_bloqueadas: list[dict[str, Any]] = []
    atrasadas: list[dict[str, Any]] = []
    em_andamento: list[dict[str, Any]] = []
    canceladas_count = 0

    for row in rows:
        item = dict(row)
        rede_obj = obter_rede(item["rede_slug"])
        item["rede_nome"] = rede_obj["nome"] if rede_obj else item["rede_slug"]
        item["status_label"] = STATUS_ORDEM_LABELS.get(item["status"], item["status"])
        ag_local, _ = formatar_horario_marca(item["agendado_para"], marca["fuso_horario"])
        pub_local, _ = formatar_horario_marca(item["publicada_ref"], marca["fuso_horario"])
        item["agendado_local"] = ag_local
        item["publicada_local"] = pub_local
        item["metricas"] = metricas_map.get(int(item["id"]), {"24h": [], "72h": []})

        st = item["status"]
        if st in ("publicada", "removida"):
            publicadas.append(item)
        elif st in ("falhou", "bloqueada", "incerta"):
            falhas_bloqueadas.append(item)
        elif st == "atrasado_decisao":
            atrasadas.append(item)
        elif st in ("intencao", "reservada", "aceita"):
            em_andamento.append(item)
        elif st in ("cancelada", "substituida"):
            canceladas_count += 1

    from app.trafego import consultar_resumo_trafego_marca

    resumo_trf = consultar_resumo_trafego_marca(
        cfg.db_path,
        marca_id=marca_id,
        inicio=ini_iso,
        fim=fim_iso,
    )
    return {
        "marca": {
            "id": marca_id,
            "slug": marca["slug"],
            "nome": marca["nome"],
            "fuso_horario": marca["fuso_horario"],
        },
        "marcas": marcas,
        "periodo": {
            "inicio": ini_iso,
            "fim": fim_iso,
            "inicio_utc": ini_utc,
            "fim_utc": fim_utc,
        },
        "resumo_ordens": {
            "publicadas": len(publicadas),
            "falhas_bloqueadas": len(falhas_bloqueadas),
            "atrasadas": len(atrasadas),
            "em_andamento": len(em_andamento),
            "canceladas": canceladas_count,
        },
        "publicadas": publicadas,
        "falhas_bloqueadas": falhas_bloqueadas,
        "atrasadas": atrasadas,
        "em_andamento": em_andamento,
        "crescimento": {
            "trafego": resumo_trf,
        },
        "perfil_social": consultar_crescimento_contas_marca(
            cfg.db_path,
            marca_id=marca_id,
            inicio=ini_iso,
            fim=fim_iso,
        ),
        "ranking_organico": consultar_ranking_criativos_organicos(
            cfg.db_path,
            marca_id=marca_id,
            inicio_utc=ini_utc,
            fim_utc=fim_utc,
        ),
        "contas_marca": _listar_contas_ativas_marca(cfg.db_path, marca_id),
    }


def _listar_contas_ativas_marca(db_path, marca_id: int) -> list[dict[str, Any]]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, rede_slug, provedor, nome, identificador_rede
              FROM contas_sociais
             WHERE marca_id = ? AND ativa = 1
             ORDER BY rede_slug ASC, nome COLLATE NOCASE ASC, id ASC
            """,
            (int(marca_id),),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        ro = obter_rede(str(d["rede_slug"]))
        d["rede_nome"] = ro["nome"] if ro else str(d["rede_slug"] or d["provedor"])
        out.append(d)
    return out
