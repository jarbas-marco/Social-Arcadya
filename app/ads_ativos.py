"""Catálogo de identidades realmente anunciáveis; não confundir Page com nome de marca."""
from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urlsplit, parse_qs


class CatalogoInvalido(ValueError):
    pass


def paginas_promoviveis(consultar: Callable[[str, dict], dict], conta: str, *, incluir_instagram: bool = False) -> list[dict]:
    """Consultar recebe APENAS o caminho conhecido e parâmetros locais. Nunca segue paging.next."""
    if not re.fullmatch(r"act_[0-9]{5,32}", conta):
        raise CatalogoInvalido("Conta de anúncios inválida.")
    edge = f"{conta}/promote_pages"
    campos = "id,name" + (",instagram_business_account{id,username}" if incluir_instagram else "")
    params = {"fields": campos, "limit": 100}
    encontrados: dict[str, dict] = {}
    cursores = set()
    for _ in range(20):
        resposta = consultar(edge, dict(params))
        if not isinstance(resposta, dict) or not isinstance(resposta.get("data"), list):
            raise CatalogoInvalido("Lista de páginas da Meta incompleta. Nenhum vínculo foi confirmado.")
        for linha in resposta["data"]:
            if not isinstance(linha, dict) or not re.fullmatch(r"[0-9]{3,32}", str(linha.get("id") or "")):
                raise CatalogoInvalido("Identidade de página inválida na resposta da Meta.")
            pid = str(linha["id"])
            ig = linha.get("instagram_business_account") or {}
            ig_id = str(ig.get("id", "")) if isinstance(ig, dict) else ""
            if ig_id and not re.fullmatch(r"[0-9]{3,32}", ig_id):
                raise CatalogoInvalido("Identidade do Instagram inválida na resposta da Meta.")
            item = {"pagina_id": pid, "nome": str(linha.get("name") or "")[:180], "instagram_id": ig_id,
                    "instagram_handle": str(ig.get("username") or "")[:80] if isinstance(ig, dict) and ig_id else ""}
            if pid in encontrados and encontrados[pid] != item:
                raise CatalogoInvalido("A Meta retornou identidades divergentes para a mesma página.")
            encontrados[pid] = item

        pagina = resposta.get("paging") or {}
        if not isinstance(pagina, dict):
            raise CatalogoInvalido("Paginação de páginas inválida.")
        if not pagina.get("next"):
            return sorted(encontrados.values(), key=lambda item: (item["nome"].casefold(), item["pagina_id"]))
        # O cursor é opaco. O destino da requisição continua sendo o edge original com campos locais.
        cursores_meta = pagina.get("cursors") or {}
        depois = cursores_meta.get("after", "") if isinstance(cursores_meta, dict) else ""
        if not depois:
            prox = urlsplit(str(pagina["next"]))
            if prox.scheme == "https" and prox.netloc == "graph.facebook.com" and prox.path.endswith("/"+edge):
                depois = parse_qs(prox.query).get("after", [""])[0]
        if not isinstance(depois, str) or not depois or len(depois) > 2048 or depois in cursores:
            raise CatalogoInvalido("Paginação inconsistente; o catálogo não será usado para configurar ativos.")
        cursores.add(depois)
        params["after"] = depois
    raise CatalogoInvalido("Limite de páginas atingido sem confirmar o catálogo completo.")

def paginas_com_tarefa_anunciar(linhas: list[dict]) -> list[dict]:
    """Só considera atribuição de anúncios explícita; nome, visibilidade e ANALYZE não bastam."""
    vistos = {}
    for linha in linhas:
        if not isinstance(linha, dict):
            raise CatalogoInvalido("Lista de atribuições incompleta.")
        pid = str(linha.get("id") or "")
        tarefas = linha.get("tasks")
        if not re.fullmatch(r"[0-9]{5,32}", pid) or not isinstance(tarefas, list) or not all(isinstance(t, str) for t in tarefas):
            raise CatalogoInvalido("A Meta não confirmou a identidade e as tarefas de uma página.")
        item = (str(linha.get("name") or "")[:180], frozenset(tarefas))
        if pid in vistos and vistos[pid] != item:
            raise CatalogoInvalido("Atribuições de página divergentes na Meta.")
        vistos[pid] = item
    candidatos = [
        {"pagina_id": pid, "nome": nome or pid, "instagram_id": "", "instagram_handle": "", "exige_previa": True}
        for pid, (nome, tarefas) in vistos.items() if "ADVERTISE" in tarefas
    ]
    return sorted(candidatos, key=lambda p: (p["nome"].casefold(), p["pagina_id"]))
