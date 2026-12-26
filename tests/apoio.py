"""Apoio dos testes: tudo sintético e local."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from app.atribuicao_midia import consultar_midia_efetiva_portfolio
from app.publicos_meta import ARQUIVO_LISTAS, normalizar_grupos

CHAVE_INTERESSE = "quem-cuida-de-plantas"
GRUPOS_INTERESSE = [
    {"behaviors": [{"id": "6000000000001", "name": "Administra página de jardinagem"}]},
    {"interests": [{"id": "6000000000002", "name": "Plantas de interior"}, {"id": "6000000000003", "name": "Hortas"}]},
]


def item_interesse(marca: str = "produto-alfa", **mudancas: Any) -> dict[str, Any]:
    return {
        "chave": CHAVE_INTERESSE,
        "marca": marca,
        "nome": "Quem cuida de plantas",
        "descricao": "Administra página de jardinagem e tem interesse em plantas ou hortas.",
        "grupos": GRUPOS_INTERESSE,
        **mudancas,
    }


def gravar_publicos(config_dir: Path, *itens: dict[str, Any]) -> None:
    arquivo = Path(config_dir) / ARQUIVO_LISTAS
    arquivo.write_text(json.dumps({"versao": 1, "publicos": list(itens)}), encoding="utf-8")
    os.chmod(arquivo, 0o600)


def grupos_interesse() -> list[dict[str, Any]]:
    return normalizar_grupos(GRUPOS_INTERESSE)


def investimento_por_marca(db_path: Path, marcas: dict[str, int], inicio: str, fim: str) -> dict[str, float]:
    """Gasto efetivo de cada marca. A soma prova que nenhuma campanha conta duas vezes."""
    linhas, _ = consultar_midia_efetiva_portfolio(db_path, marca_ids=list(marcas.values()), inicio=inicio, fim=fim)
    return {
        slug: round(sum(int(x.get("investimento_centavos") or 0) for x in linhas.get(int(mid), [])) / 100.0, 2)
        for slug, mid in marcas.items()
    }
