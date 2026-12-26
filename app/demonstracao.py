"""Demonstração: uma marca inventada, com posts e um anúncio esperando decisão, sem conta nenhuma ligada.

Tudo passa pelas funções que o painel e o agente usam. Nada nasce aprovado.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import secrets
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from app.anuncios_meta import criar_rascunho_campanha, registrar_midia_anuncio
from app.auth import SessaoAtiva, criar_usuario
from app.config import AppConfig
from app.db import connect, utc_now_iso
from app.idioma import em, tr
from app.estudio import registrar_ativo_dam
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca, obter_marca_por_slug

PASTA = Path(__file__).resolve().parent.parent / "demo"
# Assina o que a demonstração cria. Fica desativado: ninguém entra com ele.
USUARIO = "demonstracao"
ULTIMA_HORA_PARA_HOJE = 18
# Sinais de que alguém passou a usar a marca de verdade. Aí apagar deixa de ser seguro.
USO_REAL = (
    ("há uma conta de rede ligada", "SELECT 1 FROM contas_sociais WHERE marca_id = ? AND modo = 'automatico' AND desconectada = 0"),
    ("há uma integração ativa", "SELECT 1 FROM conectores_integracao WHERE marca_id = ? AND ativo = 1"),
    ("há uma conta de anúncios autorizada", "SELECT 1 FROM meta_ads_credenciais_escrita WHERE marca_dona_id = ? AND ativo = 1"),
    ("há uma conta de anúncios autorizada", "SELECT 1 FROM ads_canais_credenciais WHERE marca_dona_id = ? AND ativo = 1"),
    ("há uma página de anúncios ligada", "SELECT 1 FROM meta_ads_paginas_produto WHERE marca_produto_id = ? AND ativa = 1"),
    ("há uma campanha na Meta", "SELECT 1 FROM anuncios_campanhas WHERE marca_id = ? AND (status <> 'rascunho' OR COALESCE(meta_campaign_id, '') <> '')"),
    ("há um post enviado ou em envio", "SELECT 1 FROM ordens_envio WHERE marca_id = ? AND status IN ('reservada', 'aceita', 'publicada', 'incerta')"),
)


class DemonstracaoErro(RuntimeError):
    """A demonstração não pode ser criada ou apagada neste estado."""


def _conteudo(idioma: str = "") -> dict[str, Any]:
    # Mesmos códigos e mesmo identificador de marca nos dois idiomas: completar e apagar servem para qualquer um.
    try:
        return json.loads((PASTA / ("conteudo.en.json" if idioma == "en" else "conteudo.json")).read_text(encoding="utf-8"))
    except OSError as exc:
        raise DemonstracaoErro(f"Arquivos da demonstração não encontrados em {PASTA}.") from exc


def _arquivo(cfg: AppConfig, nome: str) -> Path:
    """`midia-en` só tem as artes com letra. As fotos são as mesmas nos dois idiomas."""
    em_ingles = PASTA / "midia-en" / nome
    return em_ingles if cfg.idioma == "en" and em_ingles.is_file() else PASTA / "midia" / nome


def _diz(cfg: AppConfig, frase: str) -> str:
    with em(cfg.idioma):
        return tr(frase)


def _sessao(conn: sqlite3.Connection, marca_id: int) -> SessaoAtiva | None:
    u = conn.execute("SELECT * FROM usuarios WHERE username = ?", (USUARIO,)).fetchone()
    if not u:
        return None
    marcas = [r[0] for r in conn.execute("SELECT marca_id FROM usuario_marcas WHERE usuario_id = ?", (u["id"],))]
    if u["ativo"] or marcas != [marca_id]:
        raise DemonstracaoErro(f"Já existe um usuário “{USUARIO}” que não é da demonstração. Mude o nome dele antes.")
    return SessaoAtiva(
        sessao_id="", usuario_id=int(u["id"]), username=u["username"], nome=u["nome"], papel=u["papel"],
        csrf_token="", marca_ids=(marca_id,), expira_em=0,
    )


def _preparar_marca(cfg: AppConfig, dados: dict[str, str]) -> tuple[dict[str, Any], SessaoAtiva]:
    with connect(cfg.db_path) as conn:
        pessoas = [r["id"] for r in conn.execute("SELECT id FROM usuarios WHERE ativo = 1")]
        ocupado = conn.execute("SELECT 1 FROM usuarios WHERE username = ?", (USUARIO,)).fetchone()
    marca = obter_marca_por_slug(cfg.db_path, dados["slug"])
    if not pessoas:
        raise DemonstracaoErro("Ainda não há usuário. Suba o painel uma vez antes de criar a demonstração.")
    if ocupado and not marca:
        raise DemonstracaoErro(f"Já existe um usuário “{USUARIO}” que não é da demonstração. Mude o nome dele antes.")
    if marca and not marca["ativa"]:
        raise DemonstracaoErro("A marca de demonstração está desativada. Apague a demonstração e crie de novo.")
    marca = marca or criar_marca(cfg.db_path, slug=dados["slug"], nome=dados["nome"])
    marca_id = int(marca["id"])
    if not ocupado:
        criar_usuario(
            cfg.db_path, username=USUARIO, nome=_diz(cfg, "Demonstração"), senha=secrets.token_urlsafe(32),
            papel="aprovador", marcas_slugs=[marca["slug"]],
        )
        with connect(cfg.db_path) as conn:
            conn.execute("UPDATE usuarios SET ativo = 0 WHERE username = ?", (USUARIO,))
            conn.executemany(
                "INSERT OR IGNORE INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, ?)",
                [(uid, marca_id, utc_now_iso()) for uid in pessoas],
            )
    with connect(cfg.db_path) as conn:
        sessao = _sessao(conn, marca_id)
    assert sessao is not None
    return marca, sessao


def _criar_post(cfg: AppConfig, sessao: SessaoAtiva, marca: dict[str, Any], post: dict[str, Any], quando: str) -> int:
    midias = [_arquivo(cfg, nome) for nome in post["midia"]]
    arquivos = []
    for origem in midias:
        # O banco de mídia mede o arquivo e o guarda no mesmo lugar em que o post vai procurar.
        ativo = registrar_ativo_dam(
            cfg, sessao, marca_slug=marca["slug"], nome_arquivo=origem.name, data=origem.read_bytes(),
            titular_direitos=_diz(cfg, "Imagem gerada para a demonstração"),
        )
        arquivos.append({
            "arquivo": origem.name, "sha256": ativo["sha256"], "width": ativo["largura"],
            "height": ativo["altura"], "duration_seconds": ativo["duracao_segundos"],
        })
    manifesto = {
        "marca": marca["slug"], "codigo": f"DEMO-{post['codigo']}", "nome": post["titulo"], "semana": quando[:10],
        "origem_revisao": "demonstracao",
        "pecas": [{
            "codigo": post["codigo"], "titulo": post["titulo"], "formato": post["formato"], "redes": ["instagram"],
            "legendas": {"instagram": post["legenda"]}, "texto_alternativo": post["alt"],
            "direitos": _diz(cfg, "Imagem gerada para a demonstração. Uso livre."), "agendado_para": quando, "arquivos": arquivos,
            "feito_com_ia": True,
        }],
    }
    with tempfile.TemporaryDirectory() as tmp:
        for origem in midias:
            shutil.copyfile(origem, Path(tmp) / origem.name)
        (Path(tmp) / "manifesto-tecnico.json").write_text(json.dumps(manifesto, ensure_ascii=False), encoding="utf-8")
        lote = importar_lote(cfg, tmp)
    if post.get("ajuste"):
        registrar_decisao(
            cfg, sessao=sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            acao="pedir_ajuste", comentario=post["ajuste"],
        )
    return int(lote["lote_id"])


def _criar_anuncio(cfg: AppConfig, sessao: SessaoAtiva, marca: dict[str, Any], anuncio: dict[str, Any], inicio: str, fim: str) -> int:
    variantes = []
    for v in anuncio["variantes"]:
        midia = registrar_midia_anuncio(
            cfg, sessao, marca_slug=marca["slug"], nome_arquivo=v["midia"], data=_arquivo(cfg, v["midia"]).read_bytes(),
        )
        variantes.append({**{k: v[k] for k in ("nome", "titulo", "mensagem", "cta")}, "midia_id": midia["id"]})
    campanha = criar_rascunho_campanha(
        cfg, sessao, marca_slug=marca["slug"], nome=anuncio["nome"], objetivo=anuncio["objetivo"],
        url_destino=anuncio["url_destino"], orcamento_centavos=anuncio["teto_centavos"], inicio=inicio, fim=fim,
        idade_min=anuncio["idade_min"], idade_max=anuncio["idade_max"], variantes=variantes,
    )
    return int(campanha["campanha_id"])


def criar(cfg: AppConfig, *, clock: Callable[[], float] = time.time) -> dict[str, Any]:
    """Cria o que faltar. O que já existe fica como está, inclusive o que a pessoa mudou."""
    dados = _conteudo(cfg.idioma)
    marca, sessao = _preparar_marca(cfg, dados["marca"])
    fuso = ZoneInfo(marca["fuso_horario"])
    agora = dt.datetime.fromtimestamp(clock(), fuso)
    primeiro_dia = agora.date() + dt.timedelta(days=int(agora.hour >= ULTIMA_HORA_PARA_HOJE))

    def quando(dia: int, hora: str) -> str:
        local = dt.datetime.combine(primeiro_dia + dt.timedelta(days=dia), dt.time.fromisoformat(hora), fuso)
        # Em UTC, como o Estúdio grava: editar a legenda não muda o horário.
        return local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    with connect(cfg.db_path) as conn:
        prontos = {r["codigo"] for r in conn.execute("SELECT codigo FROM lotes WHERE marca_id = ?", (marca["id"],))}
        tem_anuncio = conn.execute("SELECT 1 FROM anuncios_campanhas WHERE marca_id = ?", (marca["id"],)).fetchone()
    novos = [p for p in dados["posts"] if f"DEMO-{p['codigo']}" not in prontos]
    for post in novos:
        _criar_post(cfg, sessao, marca, post, quando(post["dia"], post["hora"]))
    if not tem_anuncio:
        a = dados["anuncio"]
        _criar_anuncio(
            cfg, sessao, marca, a,
            quando(a["comeca"]["dia"], a["comeca"]["hora"]), quando(a["termina"]["dia"], a["termina"]["hora"]),
        )
    return {
        "marca": marca, "posts": len(novos), "anuncios": int(not tem_anuncio), "primeiro_dia": primeiro_dia.isoformat(),
    }


def _apagar_linhas(conn: sqlite3.Connection, tabelas: dict[str, list[sqlite3.Row]], tabela: str, ids: list[int]) -> None:
    """Apaga primeiro quem aponta para as linhas, em qualquer tabela que exista, e depois as linhas."""
    if not ids:
        return
    marcadores = ",".join("?" for _ in ids)
    for filha, chaves in tabelas.items():
        for fk in chaves:
            if fk["table"] == tabela and fk["on_delete"] != "SET NULL":
                alvo = f'SELECT "{fk["to"] or "id"}" FROM "{tabela}" WHERE rowid IN ({marcadores})'
                dela = conn.execute(f'SELECT rowid FROM "{filha}" WHERE "{fk["from"]}" IN ({alvo})', ids)
                _apagar_linhas(conn, tabelas, filha, [r[0] for r in dela.fetchall()])
    conn.execute(f'DELETE FROM "{tabela}" WHERE rowid IN ({marcadores})', ids)


def apagar(cfg: AppConfig) -> bool:
    """Tira a marca de demonstração e tudo que é dela. Devolve False quando não há o que apagar."""
    slug = _conteudo()["marca"]["slug"]
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        marca = conn.execute("SELECT id FROM marcas WHERE slug = ?", (slug,)).fetchone()
        if not marca:
            return False
        marca_id = int(marca["id"])
        for motivo, sql in USO_REAL:
            if conn.execute(sql, (marca_id,)).fetchone():
                raise DemonstracaoErro(f"Não apaguei nada: {motivo} na marca de demonstração. Desligue antes.")
        sessao = _sessao(conn, marca_id)
        nomes = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        tabelas = {n: conn.execute(f'PRAGMA foreign_key_list("{n}")').fetchall() for n in nomes}
        _apagar_linhas(conn, tabelas, "marcas", [marca_id])
        if sessao:
            _apagar_linhas(conn, tabelas, "usuarios", [sessao.usuario_id])
    for pasta in (cfg.media_dir / slug, cfg.media_dir / "anuncios" / slug):
        shutil.rmtree(pasta, ignore_errors=True)
    return True
