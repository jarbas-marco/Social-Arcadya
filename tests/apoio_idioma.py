"""Lê uma página como quem não sabe português e aponta o que sobrou em português."""
from __future__ import annotations

import re
from typing import Iterable

from lxml import html

ATRIBUTOS = ("title", "aria-label", "placeholder", "alt", "label", "data-label")
# Só palavras que não existem em inglês. “no”, “a”, “do”, “as” e “me” ficam de fora.
PALAVRAS = set(
    """abrir acesso ainda ajuda ajuste alguém amanhã antes ao aos apagar apagou apenas aprovado aprovar aqui arquivo arquivos assim até aviso
    baixar busca cada campanha campanhas canal cima como confira conferir conta contas criar criado criada da dados das de decidir
    deixe dela dele dentro depois desde desta deste dia dias dinheiro direitos disso diz do_ dos ela ele eles em enquanto entrar entre enviar
    envio envios errado escolha escolher escreva essa esse esta estado este está estão faixa falha falta fazer feito ficou foi foram formato
    gasta gasto gastar guardar hoje hora horário imagem imagens isso já lá legenda ligado ligar lista lote mais marca marcas mas mês mesmo
    minha mostra mudar mudou muito na nada nas nem nenhum nenhuma nesta neste ninguém nome nos nova novo não números o_ onde os ou outra
    outro outros para parado pausado pedido pedir pela pelo pelos pessoa pessoas peça peças pode por porque post_ prazo precisa primeiro
    procure pronto publicado publicar público quando quantos que quem rascunho rascunhos rede redes regra regras resposta sabe saiu sair se_
    sem semana senha será sim sobre sua suas seu seus só tela tem tentar teto texto tipo toda todas todos trocar um uma usuário usuários vai
    criativo variante valor
    segunda terça quarta quinta sexta feira sábado domingo janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro
    dezembro cadastre inscrever vale veja vem ver versão versões vez você válido""".split()
)
_ACENTO = re.compile(r"[ãõçáàâéêíóôú]", re.I)
# Nomes que o inglês escreve igual, e o botão que leva ao português.
_NOME_PROPRIO = re.compile(r"\b(Português|Brasília|Belém|Cuiabá)\b")
# Nome de arquivo, de variável de ambiente e endereço não são frase.
_CODIGO = re.compile(r"\b[\w-]+\.(?:jpe?g|png|mp4|srt)\b|\b[A-Z]+(?:_[A-Z0-9]+)+\b|https?://\S+")
_PALAVRA = re.compile(r"[A-Za-zÀ-ÿ]+")


def visivel(pagina: str) -> list[str]:
    """Cada texto que a pessoa vê ou ouve: o corpo, os rótulos e os botões."""
    raiz = html.fromstring(pagina)
    textos = []
    for no in raiz.iter():
        if not isinstance(no.tag, str) or no.tag in ("style", "script"):
            continue
        if no.text and no.tag not in ("textarea",):
            textos.append(no.text)
        textos += [no.get(a) for a in ATRIBUTOS if no.get(a)]
        if no.tag == "input" and no.get("type") in (None, "submit", "button", "text"):
            textos.append(no.get("value") or "")
    for no in raiz.iter():
        if no.tail and no.tail.strip() and (no.getparent() is None or no.getparent().tag not in ("style", "script")):
            textos.append(no.tail)
    return [t for t in (" ".join(t.split()) for t in textos) if t]


def em_portugues(pagina: str, da_pessoa: Iterable[str] = ()) -> list[str]:
    """Os trechos com palavra ou acento do português, fora do que é conteúdo da pessoa."""
    conteudo = sorted({" ".join(c.split()) for c in da_pessoa if c and c.strip()}, key=len, reverse=True)
    achados = []
    for texto in visivel(pagina):
        resto = texto
        for c in conteudo:
            resto = resto.replace(c, " ")
        resto = _CODIGO.sub(" ", _NOME_PROPRIO.sub(" ", resto))
        if _ACENTO.search(resto) or any(p.lower() in PALAVRAS for p in _PALAVRA.findall(resto)):
            achados.append(texto)
    return achados
