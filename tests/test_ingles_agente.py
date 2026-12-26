"""O que o agente, a linha de comando e a primeira subida dizem em inglês. Nome de ferramenta, campo e código não mudam."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
from unittest.mock import patch

import pytest

from app import cli
from app.config import load_config
from app.porta_agente import ACOES, SITUACOES
from tests.apoio_agente import Painel
from tests.apoio_idioma import em_portugues

INGLES = {"Accept-Language": "en"}
PORTUGUES = {"Accept-Language": "pt-BR"}
# Valor que o agente manda ou recebe como código, e o conteúdo da pessoa: ficam como estão.
_CODIGO_RE = re.compile(r"\b(?:" + "|".join([*ACOES, *SITUACOES, *{
    p for a in ACOES.values() for p in re.findall(r'"(\w+)": \{"(?:type|description|enum)', json.dumps(a.entrada))
}, "trafego", "vendas", "leads", "instalacoes", "imagem", "carrossel", "proposta", "arquivo", "midia", "caminho", "foto", "campos", "estado"]) + r")\b|/[\w/.-]+|“nada”|\b[a-z]+(?:_[a-z]+)+\b")
CONTEUDO = ("Café Aurora", "Café da manhã", "Bolo de fubá", "Saiu agora do forno.", "Venha cedo", "Pão quente às 7h.", "cafe-aurora", "Sem gíria.")


@pytest.fixture
def painel(tmp_path):
    p = Painel(tmp_path / "dados")
    p.dono = p.chave("Robot")
    return p


def _textos(valor) -> list[str]:
    if isinstance(valor, dict):
        return [t for v in valor.values() for t in _textos(v)]
    if isinstance(valor, list):
        return [t for v in valor for t in _textos(v)]
    return [valor] if isinstance(valor, str) else []


def _sobras(corpo) -> list[str]:
    return [t for t in _textos(corpo) if not re.fullmatch(r"[a-z_]+", t) and em_portugues(f"<p>{_CODIGO_RE.sub(' ', re.sub('[<>]', ' ', t))}</p>", CONTEUDO)]


def test_descoberta_ferramentas_e_erro_do_mcp(painel):
    mcp = lambda metodo: painel.mcp(painel.dono, metodo, cabecalhos=INGLES).json  # noqa: E731
    assert _sobras(mcp("server/discover")["result"]["instructions"]) == []
    ferramentas = mcp("tools/list")["result"]["tools"]
    assert [f["name"] for f in ferramentas] == list(ACOES)
    assert _sobras([f.get("title", "") for f in ferramentas] + [f["description"] for f in ferramentas]) == []

    def explicacoes(regra):
        for nome, campo in (regra.get("properties") or {}).items():
            yield campo.get("description", "")
            yield from explicacoes(campo)
            yield from explicacoes(campo.get("items") or {})
    for f in ferramentas:
        assert f["inputSchema"]["properties"].keys() == ACOES[f["name"]].entrada["properties"].keys()
        assert _sobras(list(explicacoes(f["inputSchema"]))) == [], f["name"]


def test_comando_de_envio_vem_pronto_e_o_mesmo_comando(painel):
    pedir = lambda cab: painel.mcp(painel.dono, "tools/call", {"name": "preparar_envio_de_midia", "arguments": {}}, cabecalhos=cab).json  # noqa: E731
    pt, en = (pedir(c)["result"]["structuredContent"] for c in (PORTUGUES, INGLES))
    assert '"arquivo=@/path/to/photo.jpg"' in en["comando"] and '"arquivo=@/caminho/da/foto.jpg"' in pt["comando"]
    assert pt["comando"].split('" -F')[1].split()[-1] == en["comando"].split('" -F')[1].split()[-1]
    assert _sobras(en) == []


def test_o_codigo_nao_muda_e_o_estado_muda(painel):
    feito = painel.post(painel.dono)
    ver = lambda cab: painel.pedir("GET", f"/agente/v1/propostas/{feito['proposta']}", painel.dono, headers=cab).json  # noqa: E731
    pt, en = ver(PORTUGUES), ver(INGLES)
    assert pt["situacao"] == en["situacao"] == "esperando_ok" and pt.keys() == en.keys()
    assert pt["estado"] != en["estado"]
    assert _sobras(en) == []
    assert "Bolo de fubá" in _textos(en) and "Saiu agora do forno." in _textos(en)
    for caminho in ("eu", "regras", "propostas"):
        assert _sobras(painel.pedir("GET", f"/agente/v1/{caminho}", painel.dono, headers=INGLES).json) == [], caminho


@pytest.mark.parametrize("metodo,caminho,corpo", [
    ("POST", "posts", {}), ("POST", "posts", {"titulo": 3, "inventado": 1}), ("POST", "anuncios", {"nome": "x"}),
    ("GET", "propostas/999", None), ("GET", "propostas?situacao=nada", None), ("POST", "midias", None), ("GET", "nada", None),
    ("POST", "posts/1/versoes", {"versao_atual": 9})
])
def test_erro_em_ingles(painel, metodo, caminho, corpo):
    r = painel.pedir(metodo, f"/agente/v1/{caminho}", painel.dono, headers=INGLES, **({"json": corpo} if corpo is not None else {}))
    assert r.status_code >= 400 and _sobras(r.json) == []
    pt = painel.pedir(metodo, f"/agente/v1/{caminho}", painel.dono, headers=PORTUGUES, **({"json": corpo} if corpo is not None else {}))
    assert pt.status_code == r.status_code and pt.json.keys() == r.json.keys()


def test_sem_chave_e_fora_da_porta(painel):
    for chave, caminho in ((None, "/agente/v1/eu"), ("sk-errada", "/agente/v1/eu"), (painel.dono, "/agenda"), (painel.dono, "/idioma")):
        r = painel.pedir("GET" if caminho != "/idioma" else "POST", caminho, chave, headers=INGLES)
        assert r.status_code in (401, 403) and _sobras(r.json) == [], caminho


def test_vale_o_pedido_depois_a_marca_depois_a_casa(painel):
    estado = lambda **cab: painel.pedir("GET", "/agente/v1/nada", painel.dono, headers=cab).json["estado"]  # noqa: E731
    pt = estado()
    with sqlite3.connect(painel.cfg.db_path) as con:
        con.execute("UPDATE marcas SET idioma = 'en' WHERE slug = 'cafe-aurora'")
    en = estado()
    assert en != pt and _sobras(en) == []
    assert estado(**PORTUGUES) == pt and estado(**{"Accept-Language": "fr"}) == en


def _cli(pasta, *args: str, **env: str) -> str:
    saida = io.StringIO()
    ambiente = {"SOCIAL_DATA_DIR": str(pasta / "dados"), "SOCIAL_IDIOMA": "en", **env}
    with patch.dict(os.environ, ambiente, clear=True), contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
        try:
            cli.main(list(args))
        except SystemExit:
            pass
    return saida.getvalue()


def test_primeira_subida_e_comandos(tmp_path):
    primeira = _cli(tmp_path, "iniciar")
    assert re.search(r"User:\s+admin\n\s+Password:\s+\S{20,}", primeira), re.sub(r"\S{20,}", "…", primeira)
    assert em_portugues(f"<p>{primeira}</p>") == []
    with sqlite3.connect(load_config({"SOCIAL_DATA_DIR": str(tmp_path / "dados")}).db_path) as con:
        assert con.execute("SELECT nome FROM marcas").fetchall() == [("My brand",)]
        assert con.execute("SELECT nome FROM usuarios").fetchall() == [("Administrator",)]
    comandos = re.findall(r"^    ([a-z][a-z-]+)\b", _cli(tmp_path, "--help"), re.M)
    assert len(comandos) > 8
    for args in (["--help"], ["iniciar"], *([c, "--help"] for c in comandos), ["demonstracao", "criar"], ["demonstracao", "criar"], ["demonstracao", "apagar"]):
        saida = re.sub(r"(?<!\w)--?[a-z][\w-]*|\{[^}]*\}|\b[A-Z][A-Z_]{2,}\b", " ", _cli(tmp_path, *args))
        for comando in [*comandos, "criar", "apagar"]:
            saida = re.sub(rf"(?<![\w-]){comando}(?![\w-])", " ", saida)
        assert em_portugues("<p>" + re.sub("[<>]", " ", saida) + "</p>", ["Broa Sonâmbula"]) == [], args
