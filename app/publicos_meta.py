"""Públicos da Meta: catálogo do painel e comparação exata do que a Meta devolve.

Os dois tipos ficam no arquivo privado `publicos-meta.json`, na pasta de configuração, e cada um vale só para a marca indicada.

**Por interesse** (`grupos`, ligados por E; os itens de um grupo, por OU). Em campanha de tráfego, a Meta usa o público detalhado como ponto de partida e pode ir além
dele. Não há como desligar: em dezembro de 2026 ela religou a ampliação ao ativar um conjunto com entrega por alcance e recusou
`targeting_optimization: none` (erro 1870197).

**De lista** (`listas`). São públicos criados na Meta a partir de contatos de uma empresa, ou de gente
parecida com eles. A Meta também os amplia por padrão, mas aceita a recusa: o Social a envia e só segue se ela voltar confirmada. Cada um
vale só para a marca que tem direito de usar aqueles dados, embora a conta de anúncios atenda várias. O arquivo é
lido a cada ação: tirar a lista dele interrompe o uso no próximo ajuste ou ativação, mesmo em revisão já aprovada."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

ARQUIVO_LISTAS = "publicos-meta.json"

TIPOS_PUBLICO_DETALHADO = ("behaviors", "education_majors", "industries", "interests", "work_employers", "work_positions")
MAX_GRUPOS, MAX_ITENS_GRUPO, MAX_LISTAS = 5, 50, 10
_ID_RE = re.compile(r"[0-9]{5,25}", re.ASCII)
_CHAVE_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*", re.ASCII)

class PublicoMetaErro(ValueError):
    """Público detalhado inválido ou fora do catálogo."""


def _normalizar_itens(tipo: str, itens: Any, maximo: int) -> list[dict[str, str]]:
    if not isinstance(itens, (list, tuple)) or not 1 <= len(itens) <= maximo:
        raise PublicoMetaErro(f"Critério '{tipo}' sem itens ou acima de {maximo}.")
    por_id: dict[str, str] = {}
    for item in itens:
        ident = item.get("id") if isinstance(item, Mapping) else None
        ident = str(ident) if type(ident) in (str, int) else ""
        if not _ID_RE.fullmatch(ident) or ident in por_id:
            raise PublicoMetaErro(f"Critério '{tipo}' com item inválido ou repetido.")
        por_id[ident] = str(item.get("name") or "").strip()[:160]
    return [{"id": i, "name": por_id[i]} for i in sorted(por_id)]


def normalizar_listas(valor: Any) -> list[dict[str, str]]:
    """Valida os públicos de lista e devolve uma cópia em ordem estável. Mais de um vale como OU."""
    return _normalizar_itens("custom_audiences", valor, MAX_LISTAS)


def mesmas_listas(remoto: Any, esperado: Any) -> bool:
    """Compara só os IDs."""
    try:
        return [i["id"] for i in normalizar_listas(remoto)] == [i["id"] for i in normalizar_listas(esperado)]
    except PublicoMetaErro:
        return False


def normalizar_grupos(valor: Any) -> list[dict[str, list[dict[str, str]]]]:
    """Valida os grupos e devolve uma cópia em ordem estável."""
    if not isinstance(valor, (list, tuple)) or not 1 <= len(valor) <= MAX_GRUPOS:
        raise PublicoMetaErro(f"O público detalhado precisa ter de 1 a {MAX_GRUPOS} grupos.")
    grupos: list[dict[str, list[dict[str, str]]]] = []
    for grupo in valor:
        if not isinstance(grupo, Mapping) or not grupo or not set(grupo) <= set(TIPOS_PUBLICO_DETALHADO):
            raise PublicoMetaErro("Grupo de público detalhado vazio ou com critério não suportado.")
        norm: dict[str, list[dict[str, str]]] = {}
        for tipo in sorted(grupo):
            norm[tipo] = _normalizar_itens(tipo, grupo[tipo], MAX_ITENS_GRUPO)
        grupos.append(norm)
    return sorted(grupos, key=_chave_grupo)


def _chave_grupo(grupo: Mapping[str, list[dict[str, str]]]) -> tuple[tuple[str, str], ...]:
    return tuple((tipo, item["id"]) for tipo in sorted(grupo) for item in grupo[tipo])


def mesmos_grupos(remoto: Any, esperado: Any) -> bool:
    """Compara só critérios e IDs: a Meta pode devolver outro nome ou outra ordem."""
    try:
        return [_chave_grupo(g) for g in normalizar_grupos(remoto)] == [_chave_grupo(g) for g in normalizar_grupos(esperado)]
    except PublicoMetaErro:
        return False


def _sem_repeticao(pares: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({k for k, _ in pares}) != len(pares):
        raise ValueError("Chave repetida.")
    return dict(pares)


def _publicos_da_marca(config_dir: Path, marca_slug: str) -> dict[str, dict[str, Any]]:
    """Públicos liberados para a marca. Arquivo ausente, aberto a outros usuários ou inválido não libera nenhum."""
    try:
        fd = os.open(Path(config_dir) / ARQUIVO_LISTAS, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fp:
            st = os.fstat(fp.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077 or st.st_size > 65536:
                return {}
            obj = json.loads(fp.read(65537), object_pairs_hook=_sem_repeticao)
        if set(obj) != {"versao", "publicos"} or type(obj["versao"]) is not int or obj["versao"] != 1:
            return {}
        achados: dict[str, dict[str, Any]] = {}
        vistas = {"aberto"}
        dona: dict[str, str] = {}
        for item in obj["publicos"]:
            tipo = "grupos" if "grupos" in item else "listas"
            if set(item) != {"chave", "marca", "nome", "descricao", tipo}:
                return {}
            textos = [item[k] for k in ("chave", "marca", "nome", "descricao")]
            if not all(isinstance(t, str) and t.strip() and len(t) <= 300 for t in textos):
                return {}
            if not _CHAVE_RE.fullmatch(item["chave"]) or item["chave"] in vistas:
                return {}
            vistas.add(item["chave"])
            if tipo == "grupos":
                grupos = normalizar_grupos(item["grupos"])
                if item["marca"] == marca_slug:
                    achados[item["chave"]] = {"nome": item["nome"].strip(), "descricao": item["descricao"].strip(), "grupos": grupos}
                continue
            listas = normalizar_listas(item["listas"])
            if any(dona.setdefault(lista["id"], item["marca"]) != item["marca"] for lista in listas):
                return {}  # a mesma lista em duas marcas é engano de cadastro: ninguém usa até corrigir
            if item["marca"] == marca_slug:
                achados[item["chave"]] = {"nome": item["nome"].strip(), "descricao": item["descricao"].strip(), "listas": listas}
        return achados
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {}


def _listas_da_marca(config_dir: Path, marca_slug: str) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in _publicos_da_marca(config_dir, marca_slug).items() if "listas" in v}


def catalogo_da_marca(config_dir: Path, marca_slug: str) -> dict[str, dict[str, Any]]:
    """Tudo o que a marca pode escolher: os públicos por interesse e os de lista cadastrados para ela."""
    return _publicos_da_marca(config_dir, marca_slug)


def lista_liberada(config_dir: Path, marca_slug: str, listas: Any) -> bool:
    return any(mesmas_listas(item["listas"], listas) for item in _listas_da_marca(config_dir, marca_slug).values())


def ocultar_listas_alheias(lido: Any, config_dir: Path, marca_slug: str) -> Any:
    """Cópia do que a Meta devolveu, sem nome nem ID de lista que não é da marca. A divergência continua registrada."""
    da_marca = {lista["id"] for item in _listas_da_marca(config_dir, marca_slug).values() for lista in item["listas"]}

    def limpar(valor: Any, chave: str = "") -> Any:
        if isinstance(valor, list):
            return [limpar(v, chave) for v in valor]
        if not isinstance(valor, Mapping):
            return valor
        if chave.endswith("custom_audiences") and str(valor.get("id")) not in da_marca:
            return {"name": "Lista de fora desta marca"}
        return {k: limpar(v, str(k)) for k, v in valor.items()}

    return limpar(lido)


def resolver_publico(chave: str | None, *, config_dir: Path | None = None, marca_slug: str = "") -> dict[str, Any] | None:
    """Devolve o público do catálogo pela chave; vazio ou "aberto" significa só país e idade."""
    limpa = (chave or "").strip().lower()
    if limpa in ("", "aberto"):
        return None
    catalogo = catalogo_da_marca(config_dir, marca_slug) if config_dir is not None else {}
    if limpa not in catalogo:
        raise PublicoMetaErro("Público não encontrado no catálogo do Social.")
    item = catalogo[limpa]
    publico = {"chave": limpa, "nome": item["nome"], "descricao": item["descricao"]}
    if "listas" in item:
        # `grupos` vazio faz a versão anterior do Social recusar esta revisão. Sem ele, ela publicaria com o público aberto.
        return {**publico, "grupos": [], "listas": item["listas"]}
    return {**publico, "grupos": normalizar_grupos(item["grupos"])}
