"""Os guias em inglês dizem o mesmo que os em português e citam o botão com o nome que ele tem na tela em inglês."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import demonstracao, idioma
from tests.apoio_idioma import em_portugues
from tests.test_guias import NOMES

RAIZ = Path(__file__).parents[1]
PARES = {
    "AGENTS.md": "AGENTS.en.md", "README.md": "README.en.md", "docs/agente.md": "docs/agent.md", "docs/conectar-instagram.md": "docs/connect-instagram.md",
    "docs/conectar-anuncios-meta.md": "docs/connect-meta-ads.md", "docs/copia-de-seguranca.md": "docs/backup.md",
}
# Bloco que só existe em inglês, ou exemplo de conteúdo que muda com a língua.
SO_EM_INGLES = re.compile(r"^.*SOCIAL_IDIOMA=en.*\n", re.M)


def _ler(nome: str) -> str:
    return (RAIZ / nome).read_text(encoding="utf-8")


@pytest.mark.parametrize("pt,en", PARES.items(), ids=PARES)
def test_um_aponta_para_o_outro_e_tem_as_mesmas_partes(pt, en):
    a, b = _ler(pt), _ler(en)
    assert f"[English]({Path(en).name})" in a and f"[Português]({Path(pt).name})" in b
    niveis = lambda t: re.findall(r"^(#+) ", re.sub(r"```.*?```", "", t, flags=re.S), re.M)  # noqa: E731
    assert niveis(a) == niveis(b)
    linhas = lambda t: len(re.findall(r"^\|", t, re.M))  # noqa: E731
    assert linhas(a) == linhas(b), "tabela com linha a mais ou a menos"


def _comandos(texto: str) -> list[str]:
    """As linhas de comando dos blocos, sem o que é exemplo de conteúdo, nome de arquivo escolhido ou lugar a preencher."""
    blocos = "\n".join(re.findall(r"```(?:bash|toml)?\n(.*?)```", SO_EM_INGLES.sub("", texto), re.S))
    return [re.findall(r"^\s*\(?([\w./-]+(?: [\w./-]+)?)", linha)[0] for linha in blocos.split("\n") if re.match(r"\s*[a-z(]", linha)]


@pytest.mark.parametrize("pt,en", PARES.items(), ids=PARES)
def test_mesmos_comandos(pt, en):
    assert _comandos(_ler(pt)) == _comandos(_ler(en))


@pytest.mark.parametrize("guia", NOMES)
def test_botao_citado_existe_na_tela_em_ingles(guia):
    texto = _ler(PARES[f"docs/{guia}"])
    frases = idioma.catalogo("en")
    for nome in NOMES[guia]:
        ingles = {en for pt, en in frases.items() if pt == nome or pt.startswith((nome + " (", nome + ":", nome + " <"))}
        assert ingles, f"{nome} não está no catálogo"
        assert any(f"**{re.split(r' [(<]|:', e)[0]}" in texto or f"**{e}**" in texto for e in ingles), f"{nome}: o guia devia citar um destes: {ingles}"


@pytest.mark.parametrize("en", PARES.values())
def test_guia_em_ingles_nao_tem_portugues(en):
    texto = re.sub(r"```.*?```|`[^`]*`|\]\([^)]*\)|<https?:[^>]*>|src=\"[^\"]*\"|\b[\w-]+\.md\b", " ", _ler(en), flags=re.S).replace("[Português", "")
    ruins = [linha for linha in texto.split("\n") if linha.strip() and em_portugues("<p>" + re.sub(r"[<>]", " ", linha) + "</p>", ["São Paulo", "André"])]
    assert ruins == []


def test_a_marca_de_exemplo_e_a_mesma_nos_dois_idiomas():
    pt, en = (json.loads((demonstracao.PASTA / n).read_text(encoding="utf-8")) for n in ("conteudo.json", "conteudo.en.json"))
    assert pt["marca"]["slug"] == en["marca"]["slug"]
    fixos = ("codigo", "dia", "hora", "formato", "midia")
    assert [{k: p.get(k) for k in fixos} for p in pt["posts"]] == [{k: p.get(k) for k in fixos} for p in en["posts"]]

    def textos(v):
        return [t for x in (v.values() if isinstance(v, dict) else v) for t in textos(x)] if isinstance(v, (dict, list)) else [v] if isinstance(v, str) else []
    assert len(textos(pt)) == len(textos(en))
    sobras = [t for t in textos(en) if " " in t and em_portugues("<p>" + t + "</p>", ["Broa Sonâmbula"])]
    assert sobras == []
    for arte in (demonstracao.PASTA / "midia-en").iterdir():
        assert (demonstracao.PASTA / "midia" / arte.name).exists()
