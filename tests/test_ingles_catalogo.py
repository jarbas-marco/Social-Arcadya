"""O catálogo em inglês: toda frase marcada tem par, com as mesmas variáveis, e nenhuma chave sobra.

Falhou aqui? A mensagem diz a frase. Ela se escreve em português no código e ganha o inglês em `app/idiomas/en/`.
"""
from __future__ import annotations

import ast
import json
import re
from functools import lru_cache
from pathlib import Path

import jinja2
import pytest
from jinja2 import nodes

from app import idioma
from app.web import EVENTOS_LABELS, label_evento
from tests.apoio_idioma import em_portugues

APP = Path(__file__).parents[1] / "app"
CATALOGO = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted((APP / "idiomas/en").glob("*.json"))}
FRASES = idioma.catalogo("en")
MODELOS = sorted((APP / "templates").glob("*.html"))
CODIGO = sorted(APP.glob("*.py"))
MARCA_RE = re.compile(r"\{[a-z_][a-z0-9_]*(?::[tdnc])?\}")
FUNCOES = ("tr", "tr_html", "plural")


def _variaveis(frase: str) -> set[str]:
    return {m[1] for m in idioma.VARIAVEL_RE.finditer(frase)}


@lru_cache(maxsize=None)
def _arvore(modelo: Path) -> nodes.Template:
    return jinja2.Environment(extensions=["jinja2.ext.do"]).parse(modelo.read_text(encoding="utf-8"))


def _marcadas() -> dict[str, str]:
    """{frase: onde} de cada literal dentro de tr, tr_html e plural."""
    achadas: dict[str, str] = {}
    for modelo in MODELOS:
        for chamada in _arvore(modelo).find_all(nodes.Call):
            if isinstance(chamada.node, nodes.Name) and chamada.node.name in FUNCOES:
                literais = chamada.args[1:] if chamada.node.name == "plural" else chamada.args[:1]
                achadas |= {c.value: modelo.name for a in literais for c in ([a] if isinstance(a, nodes.Const) else a.find_all(nodes.Const))
                            if isinstance(c.value, str) and c.value.strip()}
    for arquivo in CODIGO:
        for no in ast.walk(ast.parse(arquivo.read_text(encoding="utf-8"))):
            if isinstance(no, ast.Call) and (getattr(no.func, "id", "") or getattr(no.func, "attr", "")) in FUNCOES:
                nome = getattr(no.func, "id", "") or no.func.attr
                achadas |= {a.value: arquivo.name for a in (no.args[1:] if nome == "plural" else no.args[:1])
                            if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    return achadas


def test_toda_frase_marcada_tem_ingles():
    marcadas = _marcadas()
    assert len(marcadas) > 1400
    faltam = [f"{onde}: {frase}" for frase, onde in marcadas.items() if frase not in FRASES]
    assert not faltam, "\n".join(sorted(faltam))


def test_toda_lista_de_rotulos_tem_ingles():
    """Dia da semana, estado e botão de anúncio moram em listas do código, e a tela traduz o valor na hora."""
    nomes = {"TikTok", "LinkedIn", "English", "GoogleAdsOperacao", "TikTokAdsOperacao"}
    faltam = []
    for arquivo in CODIGO:
        if arquivo.name == "porta_agente.py":  # o que o agente lê tem prova própria, em test_ingles_agente.py
            continue
        for no in ast.parse(arquivo.read_text(encoding="utf-8")).body:
            if not isinstance(no, (ast.Assign, ast.AnnAssign)) or not isinstance(no.value, (ast.Tuple, ast.Dict)):
                continue
            nome = ast.unparse(no.targets[0] if isinstance(no, ast.Assign) else no.target)
            codigos = {id(k) for d in ast.walk(no.value) if isinstance(d, ast.Dict) for k in d.keys}
            faltam += [
                f"{arquivo.name}, {nome}: {c.value}" for c in ast.walk(no.value)
                if isinstance(c, ast.Constant) and isinstance(c.value, str) and id(c) not in codigos and nome not in ("__all__", "MESES_EN")
                and re.match(r"[A-ZÀ-Ú][a-zà-ú]", c.value) and c.value.strip() not in FRASES and c.value not in nomes
            ]
    assert not faltam, "\n".join(faltam)


def test_mesmas_variaveis_dos_dois_lados():
    ruins = [f"{pt} => {en}" for pt, en in FRASES.items() if _variaveis(pt) != _variaveis(en) or re.search(r"\{\w+:", pt) or not en.strip()]
    assert not ruins, "\n".join(ruins)
    # O que parece variável e não é passaria cru para a tela.
    tortas = [en for en in FRASES.values() if re.search(r"[{}]", MARCA_RE.sub("", en)) and not re.search(r"[{}]", "".join(k for k, v in FRASES.items() if v == en))]
    assert not tortas, tortas


def test_marcacao_e_a_mesma_dos_dois_lados():
    """HTML só onde a frase em português já tinha, com as mesmas etiquetas e os mesmos endereços."""
    etiquetas = lambda f: sorted(re.findall(r"</?(?:a|b|br|code|details|em|li|p|small|span|strong|summary)\b[^>]*>", f))  # noqa: E731
    ruins = [f"{pt} => {en}" for pt, en in FRASES.items() if etiquetas(pt) != etiquetas(en)]
    assert not ruins, "\n".join(ruins)


@lru_cache(maxsize=None)
def _tudo_que_o_codigo_diz() -> str:
    """Literais do Python, já emendados como o Python os emenda, mais os modelos e os dados das redes."""
    pedacos = [p.read_text(encoding="utf-8") for p in [*MODELOS, *(APP / "data").glob("*.json")]]
    for arquivo in CODIGO:
        pedacos += [n.value for n in ast.walk(ast.parse(arquivo.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return "\n".join(pedacos)


def test_nenhuma_chave_sobra():
    """Cada trecho fixo da chave ainda existe no código. Mudou a frase, a chave antiga sai do catálogo."""
    codigo, marcadas = _tudo_que_o_codigo_diz(), _marcadas()
    sobram = []
    for arquivo, frases in CATALOGO.items():
        if arquivo == "registro.json":
            continue  # campo e código do histórico, conferidos logo abaixo
        for chave in frases:
            if chave in marcadas:
                continue
            # Mensagem que o código monta aos pedaços: confere palavra por palavra.
            aos_pedacos = arquivo in ("emendas.json", "agente.json")
            for trecho in re.findall(r"[^\W\d_]{4,}", MARCA_RE.sub(" ", chave)) if aos_pedacos else MARCA_RE.split(chave):
                if trecho.strip() and trecho.strip() not in codigo:
                    sobram.append(f"{arquivo}: {chave!r} (não achei {trecho.strip()!r})")
                    break
    assert not sobram, "\n".join(sobram)


def test_historico_tecnico():
    codigo = _tudo_que_o_codigo_diz()
    sobram = [c for c in CATALOGO["registro.json"] if c.strip("= #") not in codigo and c != "=pendente_conferência"]
    assert not sobram, sobram
    eventos = set(EVENTOS_LABELS)
    for arquivo in CODIGO:
        for no in ast.walk(ast.parse(arquivo.read_text(encoding="utf-8"))):
            if isinstance(no, ast.keyword) and no.arg == "evento":
                eventos |= {c.value for c in ast.walk(no.value) if isinstance(c, ast.Constant) and re.fullmatch(r"[a-z]+(_[a-z0-9]+)+", str(c.value))}
    assert len(eventos) > 60
    with idioma.em("en"):
        ruins = [f"{e}: {label_evento(e)}" for e in sorted(eventos) if em_portugues(f"<p>{label_evento(e)}</p>") or label_evento(e).lower() == e.replace("_", " ")]
        assert not ruins, "\n".join(ruins)
        assert idioma.registro("por=geral; papel=aprovador; marcas=aprovador") == "by=geral; role=approver; brands=aprovador"
        assert idioma.registro("ordem #1 -> atrasado_decisao · ok_perdido_marca") == "queue item #1 -> late · The brand was deactivated after the approval"
    assert idioma.registro("papel=aprovador") == "papel=aprovador"


def _soltas(modelo: str) -> list[str]:
    """O que o modelo mostra sem passar por tr: a página montada só com o HTML cru e os literais de {{ }}."""

    def literais(no) -> list[str]:
        if isinstance(no, nodes.TemplateData):
            return [no.data]
        if isinstance(no, nodes.Const):
            return [str(no.value)]
        if isinstance(no, nodes.CondExpr):
            return [*literais(no.expr1), " ", *(literais(no.expr2) if no.expr2 else [])]
        if isinstance(no, (nodes.Add, nodes.Or, nodes.And)):
            return [*literais(no.left), " ", *literais(no.right)]
        if isinstance(no, nodes.Concat):
            return [x for n in no.nodes for x in literais(n)]
        if isinstance(no, nodes.Filter) and no.name not in ("traduzir", "fmt_local"):
            return [*(literais(no.node) if no.node else []), *(x for a in (no.args if no.name == "default" else []) for x in literais(a))]
        return [" "]

    arvore = jinja2.Environment().parse(modelo)
    pagina = "".join(x for saida in arvore.find_all(nodes.Output) for no in saida.nodes for x in literais(no))
    return em_portugues(f"<div>{re.sub(r'<!doctype html>|</?(html|head|body)[^>]*>', ' ', pagina)}</div>")


@pytest.mark.parametrize("modelo", MODELOS, ids=lambda p: p.name)
def test_nenhum_modelo_tem_frase_solta(modelo):
    assert _soltas(modelo.read_text(encoding="utf-8")) == []


def test_o_alarme_pega_frase_solta():
    assert _soltas("<p>Tudo pronto para a semana</p>") == ["Tudo pronto para a semana"]
    assert _soltas("<p>{{ 'Aprovado' if x else tr('Falta') }}</p>") == ["Aprovado"]
    assert _soltas("<a href=\"{{ '/marcas' if x else '/redes' }}\">ok</a>") == []
    assert _soltas("<p title=\"{{ tr('Aprovado') }}\">{{ nome | default('sem nome') }}</p>") == ["sem nome"]
    assert _soltas("<p>{{ tr('Aprovado') }} · {{ x | traduzir }}</p>") == []
    assert _soltas('<input type="text" value="Criativo 01">') == ["Criativo 01"]


def test_rotulo_citado_numa_frase_tem_o_nome_que_o_botao_tem():
    """"Abra em “Editar no Estúdio”": em inglês, a frase cita o botão como ele aparece na tela."""
    trocados = [
        (frase, rotulo)
        for frase, ingles in FRASES.items() if isinstance(ingles, str)
        for rotulo in re.findall(r"[“\"]([^“”\"]{2,60})[”\"]", frase)
        if isinstance(FRASES.get(rotulo), str) and FRASES[rotulo].lower() not in ingles.lower()
    ]
    assert not trocados


def test_codigo_dentro_da_frase_vira_palavra():
    with idioma.em("en"):
        assert idioma.traduzir("Objetivo 'vendas' exige Pixel ID numérico da Meta.") == "The 'sales' objective needs a numeric Meta Pixel ID."
        assert idioma.traduzir("Operação de ajuste já registrada em estado 'pendente_conciliacao'.") == "Change operation already recorded as 'needs checking'."
