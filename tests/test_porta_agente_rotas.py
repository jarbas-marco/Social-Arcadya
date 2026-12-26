"""Rota por rota: com a chave do agente, só a porta dele responde. O resto é 403.

`rotas_decididas.txt` guarda a decisão sobre cada rota do painel. Rota nova faz este teste falhar até alguém
escrever nele a quem ela serve: `pessoa` (o agente recebe 403), `agente` ou `publica`."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.db import connect
from app.porta_agente import ACOES
from app.porta_agente_web import ENDPOINTS
from tests.apoio_agente import BASE, Painel

ARQUIVO = Path(__file__).with_name("rotas_decididas.txt")
METODOS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")


@pytest.fixture(scope="module")
def painel(tmp_path_factory):
    p = Painel(tmp_path_factory.mktemp("rotas") / "dados")
    p.dono = p.chave()
    p.post(p.dono)
    p.anuncio(p.dono)
    return p


def rotas(app) -> dict[tuple[str, str], str]:
    return {(m, r.rule): r.endpoint for r in app.url_map.iter_rules() for m in r.methods if m in METODOS}


def decididas() -> dict[tuple[str, str], str]:
    linhas = [x.split() for x in ARQUIVO.read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#")]
    return {(metodo, rota): decisao for decisao, metodo, rota in linhas}


def endereco(rota: str) -> str:
    # Números apontam para registros que existem: um vazamento apareceria como 200, e não como 404.
    return re.sub(r"<(?:(\w+):)?\w+>", lambda m: "1" if m[1] == "int" else "cafe-aurora", rota)


def retrato(painel: Painel) -> str:
    with connect(painel.cfg.db_path) as conn:
        return "\n".join(conn.iterdump())


def test_toda_rota_tem_decisao(painel):
    existe, decidido = set(rotas(painel.app)), set(decididas())
    novas = "\n".join(f"pessoa {m} {r}" for m, r in sorted(existe - decidido, key=lambda x: x[::-1]))
    assert not novas, f"Rota nova sem decisão. Se o agente não deve alcançá-la, acrescente em {ARQUIVO.name}:\n{novas}"
    assert not decidido - existe, f"Estas rotas não existem mais; tire de {ARQUIVO.name}: {sorted(decidido - existe)}"
    assert set(decididas().values()) <= {"pessoa", "agente", "publica"}


def test_a_lista_do_agente_e_a_do_codigo(painel):
    do_agente = {rotas(painel.app)[k] for k, v in decididas().items() if v == "agente"}
    assert do_agente == ENDPOINTS
    assert [k for k, v in decididas().items() if v == "publica"] == [("GET", "/saude"), ("HEAD", "/saude")]
    for nome in ACOES:
        assert not re.search(r"aprov|agend|publi|ativ|paus|verba|gast|credenc|conect|usuario|senha", nome), nome


@pytest.mark.parametrize("com_sessao", [False, True], ids=["so a chave", "chave junto com a sessão da pessoa"])
def test_403_em_todo_o_resto(painel, com_sessao):
    antes = retrato(painel)
    quem = painel.navegador if com_sessao else painel.web
    cab = {"Authorization": f"Bearer {painel.dono}", "Origin": BASE}
    if com_sessao:
        cab["X-CSRF-Token"] = painel.csrf()
    negadas = 0
    for (metodo, rota), decisao in decididas().items():
        if decisao != "pessoa":
            continue
        r = quem.open(endereco(rota), method=metodo, base_url=BASE, headers=cab, data={"csrf_token": painel.csrf()} if metodo == "POST" else None)
        assert r.status_code == 403, (metodo, rota, r.status_code)
        assert "Set-Cookie" not in r.headers
        if metodo != "HEAD":
            assert r.json["erro"] == "so_a_pessoa" and r.json["onde_a_pessoa_aprova"] == BASE + "/"
        negadas += 1
    assert negadas > 100
    assert retrato(painel) == antes


def test_rota_que_ainda_nao_existe_ja_nasce_negada(painel):
    for caminho in ("/anuncios/1/ligar-agora", "/agentes/criar", "/api/qualquer", "/mcp/", "/agente", "/agente/v2/aprovar"):
        for metodo in ("GET", "POST"):
            r = painel.pedir(metodo, caminho, painel.dono)
            assert r.status_code == (404 if caminho.startswith("/agente/") or caminho == "/agente" else 403), caminho


def test_metodo_errado_na_porta(painel):
    for metodo, caminho, aceito in (("GET", "/mcp", "POST"), ("DELETE", "/mcp", "POST"), ("POST", "/agente/v1/eu", "GET"), ("PUT", "/agente/v1/posts", "POST")):
        r = painel.pedir(metodo, caminho, painel.dono)
        assert r.status_code == 405, (metodo, caminho)
        if metodo in ("GET", "POST"):
            assert r.headers["Allow"] == aceito


def test_a_chave_nao_vale_em_outro_lugar(painel):
    painel_web = painel.app.test_client()
    for kw in (
        {"query_string": {"chave": painel.dono, "access_token": painel.dono}},
        {"headers": {"X-Api-Key": painel.dono}},
        {"headers": {"Authorization": f"Basic {painel.dono}"}},
    ):
        assert painel_web.get("/agente/v1/eu", base_url=BASE, **kw).status_code == 401
    painel_web.set_cookie(painel.cfg.cookie_name, painel.dono, domain="127.0.0.1")
    assert painel_web.get("/", base_url=BASE).status_code == 303
    assert painel_web.get("/agente/v1/eu", base_url=BASE).status_code == 401


def test_sessao_da_pessoa_nao_abre_a_porta_do_agente(painel):
    for caminho in ("/agente/v1/eu", "/agente/v1/propostas"):
        assert painel.abrir(caminho).status_code == 401
    assert painel.navegador.post("/mcp", base_url=BASE, json={}, headers={"Origin": BASE}).status_code == 401


def test_chave_errada_e_site_de_fora(painel):
    for ruim in ("sag_" + "A" * 43, "sag_curta", painel.dono[:-1], painel.dono + "x", "sag_é"):
        assert painel.pedir("GET", "/agente/v1/eu", ruim).status_code == 401
        assert painel.pedir("GET", "/redes", ruim).status_code == 403
    r = painel.pedir("GET", "/agente/v1/eu", painel.dono, headers={"Origin": "https://malicioso.example"})
    assert r.status_code == 403 and r.json["erro"] == "origem"
    fora = painel.web.get("/agente/v1/eu", base_url="http://malicioso.example", headers={"Authorization": f"Bearer {painel.dono}"})
    assert fora.status_code == 404
