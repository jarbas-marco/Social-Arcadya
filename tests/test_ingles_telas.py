"""Passeia pelo painel inteiro em inglês e falha se sobrar português fora do conteúdo da pessoa.

As rotas vêm do próprio aplicativo: tela nova entra no passeio sozinha. Se ela aparecer aqui com frase em português,
escreva a frase dentro de `tr("...")` e ponha o inglês em `app/idiomas/en/`.
"""
from __future__ import annotations

import re
import sqlite3

import pytest

from app import demonstracao
from app.auth import autenticar_usuario, criar_usuario
from app.config import load_config
from app.primeira_subida import iniciar
from app.revisao_externa import criar_link_revisao_externa
from app.web import create_app
from tests import test_anuncios_canais as canais
from tests.apoio_idioma import em_portugues
from tests.test_acesso_rotas import DECISAO, LabRotas, mandar, pedidos, semear

INGLES = {"Accept-Language": "en-GB,en;q=0.9"}
# O que o laboratório escreveu como se fosse a pessoa, e o nome de padaria que o painel dá de exemplo.
DA_PESSOA = ("Marca B", "Marca nova", "marca-nova", "marca-a", "marca-b", "conta b", "Nova", "novo nome", "novo", "mudar isto", "pessoa.nova", "sem rede", "(lote-1)", "(lote-2)", "Café Aurora", *(
    texto for d in (canais._detalhes_google_ok(), canais._detalhes_tiktok_ok()) for v in d.values() for texto in (v if isinstance(v, list) else [str(v)]) if " " in str(texto)
))
CONTEUDO_RE = re.compile(r"CANARIOA(?:-[\w-]+| (?:Marca|conta|campanha|legenda|titulo|pessoa|google|tiktok|est|link|conector|msg|alt|resumo|lote-\d))?")
SENHA = "senha-inventada-123"


def _sobras(resp, *da_pessoa) -> list[str]:
    if 300 <= resp.status_code < 400:
        return []
    if resp.mimetype == "text/html":
        pagina = CONTEUDO_RE.sub("Zed", resp.get_data(as_text=True))
        assert re.search(r'<html lang="?en"?>', pagina) or "<html" not in pagina
        return em_portugues(pagina, da_pessoa)
    if resp.mimetype == "text/plain":
        return em_portugues(f"<p>{resp.get_data(as_text=True)}</p>", da_pessoa) if resp.get_data(as_text=True).strip() else []
    if resp.mimetype == "application/json" and isinstance(resp.json, dict) and isinstance(resp.json.get("erro"), str):
        return em_portugues(f"<p>{resp.json['erro']}</p>", da_pessoa)
    return []


@pytest.fixture(scope="module")
def cheio(tmp_path_factory):
    """Uma coisa de cada tipo, a mesma massa que prova o acesso."""
    lab = LabRotas(tmp_path_factory.mktemp("cheio"))
    v = semear(lab)
    foto = sqlite3.connect(":memory:")
    for nome in ("geral", "leitura_a", "aprovador_a"):
        lab.entrar(nome)
    with sqlite3.connect(lab.cfg.db_path) as origem:
        origem.backup(foto)

    def voltar():
        destino = sqlite3.connect(lab.cfg.db_path)
        foto.backup(destino)
        destino.close()

    pedir = lab.pedir
    lab.pedir = lambda metodo, url, quem=None, data=None, **k: pedir(metodo, url, quem, data, headers=INGLES, **k)
    return lab, v, voltar


@pytest.mark.parametrize("quem", ["geral", "leitura_a", None])
def test_toda_rota_aberta_ou_recusada_responde_em_ingles(cheio, quem):
    lab, v, voltar = cheio
    falhas, telas = [], 0
    for nome, rota, metodo, url in pedidos(lab, v):
        if DECISAO.get(rota) == "agente":
            continue  # a porta do agente tem o teste dela: test_ingles_agente.py
        r = mandar(lab, v, rota, metodo, url, quem, "marca-a")
        for passo in range(3):
            telas += r.mimetype == "text/html" and r.status_code < 300 or r.status_code >= 400
            falhas += [(nome, r.status_code, s) for s in _sobras(r, *DA_PESSOA)]
            if r.status_code != 303 or not r.headers["Location"].startswith("/"):
                break
            r = lab.pedir("GET", r.headers["Location"], quem)
        voltar()
    assert not falhas, "\n".join(sorted({f"{s!r}  ({n}, {c})" for n, c, s in falhas}))
    assert telas > (40 if quem else 10)


def _casa(pasta, com_demonstracao):
    cfg = load_config({"SOCIAL_DATA_DIR": str(pasta / "dados"), "SOCIAL_IDIOMA": "en"})
    iniciar(cfg)
    if com_demonstracao:
        demonstracao.criar(cfg)
    criar_usuario(cfg.db_path, username="zed", nome="Zed", senha=SENHA, papel="aprovador", marcas_slugs=_marcas(cfg), administrador=True)
    ficha, sessao = autenticar_usuario(cfg, username="zed", senha=SENHA, ip="127.0.0.1")
    web = create_app(cfg)
    navegador = web.test_client()
    navegador.set_cookie(cfg.cookie_name, ficha, domain="127.0.0.1")
    return cfg, web, sessao, lambda url: navegador.get(url, base_url="http://127.0.0.1:3147", follow_redirects=False)


def _linhas(cfg, sql):
    with sqlite3.connect(cfg.db_path) as con:
        return con.execute(sql).fetchall()


def _marcas(cfg):
    return [m for m, in _linhas(cfg, "SELECT slug FROM marcas")]


@pytest.mark.parametrize("com_demonstracao", [False, True], ids=["banco vazio", "marca de exemplo"])
def test_casa_em_ingles_desde_a_primeira_subida(tmp_path, com_demonstracao):
    """`SOCIAL_IDIOMA=en` no primeiro minuto: nem o nome da marca, nem o exemplo, nem o aviso saem em português."""
    cfg, web, sessao, abrir = _casa(tmp_path, com_demonstracao)
    urls = [r.rule for r in web.url_map.iter_rules() if "GET" in r.methods and not r.arguments and not r.rule.startswith(("/agente/", "/mcp", "/integrations"))]
    urls += [f"/marcas/{m}" for m in _marcas(cfg)] + ["/anuncios/google", "/anuncios/tiktok", "/pagina-que-nao-existe"]
    if com_demonstracao:
        lotes = _linhas(cfg, "SELECT id, revisao_atual_id FROM lotes")
        assert len(lotes) == 10
        marca = _marcas(cfg)[-1]
        urls += [f"{u}?marca={marca}" for u in ("/", "/agenda", "/estudio", "/anuncios", "/trafego", "/relatorios", "/publicacao", "/redes")]
        urls += [f"/lotes/{i}" for i, _ in lotes] + [f"/anuncios/{i}" for i, in _linhas(cfg, "SELECT id FROM anuncios_campanhas")]
        link = criar_link_revisao_externa(cfg, sessao, lote_id=lotes[0][0], destinatario_nome="Zed")
        urls.append(link["url"].split("3147", 1)[-1])
        assert urls[-1].startswith("/revisao/")
    falhas = []
    for url in urls:
        r = abrir(url)
        assert r.status_code < 500, url
        # “Broa Sonâmbula” é o nome próprio da padaria inventada.
        falhas += [f"{s!r}  ({url})" for s in _sobras(r, "Broa Sonâmbula", "Café Aurora", "minha-marca", "DEMO-GUARDAR", "demonstracao-broa-sonambula")]
    assert not falhas, "\n".join(sorted(set(falhas)))


def test_o_passeio_pega_tela_nova_sem_traducao(cheio):
    """O alarme funciona: uma frase solta em português aparece; o conteúdo da pessoa, não."""
    pagina = '<html lang="en"><body><h1>Relatório novo</h1><p>Zed</p><img alt="Foto da semana"><a title="Send">Send</a></body></html>'
    assert em_portugues(pagina) == ["Relatório novo", "Foto da semana"]
    assert em_portugues(pagina, ["Relatório novo", "Foto da semana"]) == []
