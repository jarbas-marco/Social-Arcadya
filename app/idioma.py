"""O painel em mais de um idioma. A frase em português é a chave; `app/idiomas/en/*.json` traz a frase em inglês.

O resto do código fala só português: é em português que uma frase vai para o banco, para o registro e para o hash do que
foi aprovado. A tradução acontece na saída, na hora de mostrar. Por isso trocar o idioma não muda versão nem derruba ok.

- `tr("Baixar {nome}", nome=...)`: frase escrita na tela ou no Python que monta a tela.
- `tr_html("Teto de <strong>{teto}</strong>", teto=...)`: a mesma coisa, quando a frase tem marcação no meio. Só a frase
  é marcação; toda variável é escapada.
- `traduzir(texto)`: mensagem que chegou pronta, como um erro ou um motivo guardado no banco. Acha a frase de onde ela
  saiu e devolve em inglês, com os mesmos valores. Sem frase conhecida, devolve o que recebeu.

Conteúdo da pessoa (legenda, título, regra, comentário, nome) não passa por nenhuma das três.
"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from markupsafe import Markup, escape

PADRAO = "pt"
IDIOMAS = {"pt": "Português", "en": "English"}
CODIGO_HTML = {"pt": "pt-BR", "en": "en"}
PASTA = Path(__file__).resolve().parent / "idiomas"

_atual: ContextVar[str] = ContextVar("idioma", default=PADRAO)
# {nome} é valor e entra como veio. Do lado do inglês, numa mensagem que chegou pronta: {nome:t} é outra mensagem do
# painel e também se traduz; {nome:d} é data (24/12/2026 vira 24 Dec 2026); {nome:n} é número (1.234,56 vira 1,234.56).
VARIAVEL_RE = re.compile(r"\{([a-z_][a-z0-9_]*)(?::([tdnc]))?\}")
MESES_EN = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DATA_RE = re.compile(r"\b(\d{2})/(0[1-9]|1[0-2])(?:/(\d{4}))?\b")
_CAMPO_RE = re.compile(r"\b([a-z_]+)=([^;=]*?)(?=;|\s+[a-z_]+=|\s*$|\s+·)")
_ORDEM_RE = re.compile(r"^ordem #(\d+)(?: -> (\w+))?")
_MOTIVO_RE = re.compile(r"(?<= · )[a-z]+(?:_[a-z0-9]+)+$")
_CAMPOS_COM_NOME = {"nome", "marca", "marcas", "slug", "alvo", "agente", "contas", "liberam", "cuidam", "dona", "obs", "url"}
_EMENDA_RE = re.compile(r"[.!?] [A-ZÀ-Ú]")
_FIM_DE_FRASE_RE = re.compile(r"(?<=[.!?;])(\s+)")


def valido(valor: Any) -> str | None:
    return valor if isinstance(valor, str) and valor in IDIOMAS else None


def atual() -> str:
    return _atual.get()


def usar(idioma: str | None) -> None:
    _atual.set(valido(idioma) or PADRAO)


@contextmanager
def em(idioma: str | None) -> Iterator[None]:
    ficha = _atual.set(valido(idioma) or PADRAO)
    try:
        yield
    finally:
        _atual.reset(ficha)


def do_navegador(cabecalho: str | None) -> str | None:
    """O idioma preferido do Accept-Language entre os que o painel tem. None quando não há nenhum deles."""
    pedidos = []
    for ordem, item in enumerate(str(cabecalho or "")[:500].split(",")):
        nome, _, resto = item.strip().partition(";")
        peso = re.fullmatch(r"\s*q=([01](?:\.\d{0,3})?)\s*", resto) if resto else None
        q = float(peso[1]) if peso else (0.0 if resto else 1.0)
        idioma = valido(nome.split("-")[0].strip().lower())
        if idioma and q > 0:
            pedidos.append((-q, ordem, idioma))
    return min(pedidos)[2] if pedidos else None


def escolher(*opcoes: str | None) -> str:
    """O primeiro que valer; sem nenhum, português."""
    return next((o for o in opcoes if valido(o)), PADRAO)


@lru_cache(maxsize=None)
def catalogo(idioma: str) -> dict[str, str]:
    frases: dict[str, str] = {}
    for arquivo in sorted((PASTA / idioma).glob("*.json")):
        for chave, frase in json.loads(arquivo.read_text(encoding="utf-8")).items():
            if chave in frases:
                raise ValueError(f"Frase repetida em {arquivo.name}: {chave}")
            frases[chave] = frase
    return frases


def _frase(chave: str) -> str:
    idioma = _atual.get()
    return chave if idioma == PADRAO else catalogo(idioma).get(chave, chave)


def _por_valores(frase: str, valores: dict[str, Any]) -> str:
    return VARIAVEL_RE.sub(lambda m: str(valores[m[1]]) if m[1] in valores else m[0], frase) if valores else frase


def tr(chave: str, /, **valores: Any) -> str:
    return _por_valores(_frase(chave), valores)


def tr_html(chave: str, /, **valores: Any) -> Markup:
    return Markup(_por_valores(_frase(chave), {nome: escape(valor) for nome, valor in valores.items()}))


def plural(n: int | None, singular: str, plural_forma: str) -> str:
    val = int(n or 0)
    return f"{val} {_frase(singular if abs(val) == 1 else plural_forma)}"


def datas(texto: str) -> str:
    """“24/12/2026 14:20” vira “24 Dec 2026 14:20”: em inglês, 03/04 pode ser março ou abril."""
    if _atual.get() == PADRAO:
        return texto
    return _DATA_RE.sub(lambda m: " ".join(p for p in (str(int(m[1])), MESES_EN[int(m[2])], m[3]) if p), texto)


def _valor(texto: str, tipo: str | None) -> str:
    if tipo == "t":
        return traduzir(texto)
    if tipo == "d":
        return datas(texto)
    if tipo == "c":  # código guardado no banco: “vendas” vira “sales”
        return _frase(f"={texto}")[1:].replace("_", " ")
    return texto.translate({ord("."): ",", ord(","): "."}) if tipo == "n" else texto


def lista(itens: list[str]) -> str:
    """“a, b e c”, no idioma de agora."""
    itens = [str(i) for i in itens]
    if len(itens) < 2:
        return "".join(itens)
    return f"{', '.join(itens[:-1])} {'and' if _atual.get() == 'en' else 'e'} {itens[-1]}"


def codigo(valor: str) -> str | None:
    """Um código guardado no banco (“agente_criado”), em palavras. None quando o catálogo não o conhece."""
    return None if _atual.get() == PADRAO else catalogo(_atual.get()).get(valor)


def registro(texto: str) -> str:
    """O detalhe técnico do histórico, “papel=aprovador; marcas=padaria”. Traduz campo e estado; nome fica como está."""
    if _atual.get() == PADRAO:
        return texto

    def campo(m: re.Match[str]) -> str:
        nome, valor = m[1], m[2]
        if nome == "erro":
            valor = traduzir(valor)
        elif nome not in _CAMPOS_COM_NOME:
            valor = _frase(f"={valor}")[1:]
        return _frase(f"{nome}=") + valor

    texto = _ORDEM_RE.sub(lambda m: _frase("ordem #") + m[1] + (f" -> {_frase('=' + m[2])[1:]}" if m[2] else ""), texto)
    return _CAMPO_RE.sub(campo, _MOTIVO_RE.sub(lambda m: codigo(m[0]) or m[0], texto))


@lru_cache(maxsize=None)
def _exatas(idioma: str) -> dict[str, str]:
    """O catálogo sem os espaços de ponta: um pedaço de mensagem pode ter nascido com eles."""
    return {chave.strip(): frase.strip() for chave, frase in catalogo(idioma).items()}


@lru_cache(maxsize=None)
def _moldes(idioma: str) -> list[tuple[str, re.Pattern[str], str]]:
    """As frases com variável, prontas para reconhecer uma mensagem já montada. A mais específica vem primeiro."""
    moldes = []
    for chave, frase in _exatas(idioma).items():
        if not VARIAVEL_RE.search(chave):
            continue
        partes, fixos, vistos, fim = [], [], set(), 0
        for m in VARIAVEL_RE.finditer(chave):
            fixos.append(chave[fim:m.start()])
            partes += [re.escape(fixos[-1]), f"(?P={m[1]})" if m[1] in vistos else f"(?P<{m[1]}>.*?)"]
            vistos.add(m[1])
            fim = m.end()
        fixos.append(chave[fim:])
        partes.append(re.escape(fixos[-1]))
        maior = max(fixos, key=len)
        letras = len(re.findall(r"[^\W\d_]", "".join(fixos)))
        if letras < 4 and not (letras == 0 and ":t}" in frase and len("".join(fixos).strip()) > 2):
            continue  # “{a} de {b}” serve para qualquer texto: só vale com tr(). “"{arquivo}": {motivo}” tem forma própria.
        moldes.append((sum(map(len, fixos)), maior, re.compile("".join(partes), re.S), frase))
    moldes.sort(key=lambda m: -m[0])
    return [m[1:] for m in moldes]


def _reconhecer(texto: str, idioma: str, *, solto: bool = False) -> str | None:
    """`solto` deixa um valor conter mais de uma frase. Sem ele, isso é sinal de duas mensagens emendadas."""
    exata = _exatas(idioma).get(texto)
    if exata is not None:
        return exata
    for fixo, molde, frase in _moldes(idioma):
        if fixo in texto and (achou := molde.fullmatch(texto)):
            valores = achou.groupdict()
            if not solto and any(_EMENDA_RE.search(v) for v in valores.values()):
                continue
            return VARIAVEL_RE.sub(lambda m: _valor(valores[m[1]], m[2]), frase)
    # “o texto, a imagem e o horário”: uma lista de frases conhecidas.
    itens = re.split(r"(, | e )", texto)
    if len(itens) > 1 and all(prontos := [_reconhecer(i, idioma) for i in itens[::2]]):
        return "".join(p + s.replace(" e ", " and ") for p, s in zip(prontos, [*itens[1::2], ""]))
    return None


def traduzir(texto: Any) -> Any:
    """Uma mensagem que já veio montada. Duas mensagens emendadas se traduzem uma a uma."""
    idioma = _atual.get()
    if idioma == PADRAO or not isinstance(texto, str) or not texto.strip():
        return texto
    limpo = texto.strip()
    pronta = _reconhecer(limpo, idioma)
    if pronta is None and len(pedacos := _FIM_DE_FRASE_RE.split(limpo)) > 1:
        pronta = _emendadas(pedacos, idioma)
    if pronta is None:
        pronta = _reconhecer(limpo, idioma, solto=True)
    return texto if pronta is None else texto.replace(limpo, pronta, 1)


def _emendadas(pedacos: list[str], idioma: str) -> str | None:
    """Junta frases vizinhas até reconhecer cada trecho. Sobrou um trecho desconhecido, fica tudo como veio."""
    saida, i = [], 0
    while i < len(pedacos):
        for j in range(len(pedacos), i, -2):
            trecho = "".join(pedacos[i:j])
            ponta = trecho[-1:] if trecho[-1:] == ";" else ""
            pronta = _reconhecer(trecho, idioma)
            if pronta is None and ponta:
                pronta = _reconhecer(trecho[:-1], idioma)
                pronta = None if pronta is None else pronta + ponta
            if pronta is not None:
                break
        else:
            return None
        saida.append(pronta)
        if j < len(pedacos):
            saida.append(pedacos[j])
        i = j + 1
    return "".join(saida)
