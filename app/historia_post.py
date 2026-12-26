"""A história de um post em palavras: quem deu o ok, o que mudou depois e por que o ok caiu. Só lê o banco."""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from app.db import connect
from app.lotes import PECA_APROVADA_SQL
from app.revisao_externa import calcular_diff_revisoes

APROVACOES = ("aprovar_sem_publicar", "aprovar_e_publicar")
VIZINHAS = 4


def _decisoes(conn: sqlite3.Connection, lote_id: int) -> list[dict[str, Any]]:
    """Tudo o que uma pessoa decidiu, na ordem: no post inteiro, pelo link ou só num item, pela Agenda."""
    no_post = conn.execute(
        """
        SELECT d.revisao_id, d.quando, d.acao, d.comentario, NULL AS item,
               CASE WHEN u.username = d.username THEN COALESCE(NULLIF(u.nome, ''), d.username) ELSE d.username END AS quem
          FROM decisoes_lote d LEFT JOIN usuarios u ON u.id = d.usuario_id WHERE d.lote_id = ?
        """,
        (lote_id,),
    ).fetchall()
    num_item = conn.execute(
        """
        SELECT p.revisao_id, a.quando, 'aprovar_sem_publicar' AS acao, '' AS comentario, GROUP_CONCAT(p.titulo, ', ') AS item,
               COALESCE(NULLIF(u.nome, ''), a.username) AS quem
          FROM aprovacoes_peca a JOIN lote_pecas p ON p.id = a.peca_id JOIN lote_revisoes r ON r.id = p.revisao_id
          LEFT JOIN usuarios u ON u.id = a.usuario_id
         WHERE r.lote_id = ? GROUP BY p.revisao_id, a.quando, a.usuario_id
        """,
        (lote_id,),
    ).fetchall()
    return sorted((dict(d) for d in (*no_post, *num_item)), key=lambda d: d["quando"])


def _versoes(conn: sqlite3.Connection, lote_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT r.id, r.numero, r.status, r.criado_em, COUNT(p.id) AS itens, COALESCE(SUM({PECA_APROVADA_SQL}), 0) AS com_ok
              FROM lote_revisoes r LEFT JOIN lote_pecas p ON p.revisao_id = r.id
             WHERE r.lote_id = ? GROUP BY r.id ORDER BY r.numero
            """,
            (lote_id,),
        )
    ]


def encurtar_diff(tokens: list[dict[str, str]]) -> list[dict[str, str]]:
    """Só o trecho que mudou, com algumas palavras de cada lado. Vazio quando o texto foi quase todo refeito."""
    palavras = {op: sum(len(t["txt"].split()) for t in tokens if t["op"] == op) for op in ("eq", "del", "ins")}
    if not palavras["del"] + palavras["ins"] or max(palavras["del"], palavras["ins"]) > max(12, palavras["eq"]):
        return []
    saida = []
    for i, t in enumerate(tokens):
        partes = t["txt"].split()
        if t["op"] == "eq":
            antes, depois = i > 0, i < len(tokens) - 1
            if len(partes) > VIZINHAS * (antes + depois) + 1:
                partes = (partes[:VIZINHAS] if antes else []) + ["…"] + (partes[-VIZINHAS:] if depois else [])
        if partes:
            saida.append({"op": t["op"], "txt": " ".join(partes)})
    return saida


def _motivo(diff: dict[str, Any]) -> str:
    """“o texto mudou”, “o texto e o horário mudaram”, “entrou outro post no pacote”."""
    mudancas = [d for d in diff["pecas"].values() if d["mudou"]]
    if any(d["status"] == "nova" for d in mudancas):
        return "entrou outro post no pacote"
    if diff["saiu"]:
        return "saiu um post do pacote"
    nomes = list(dict.fromkeys(n for d in mudancas for n in d["mudou"])) or ["o post"]
    verbo = "mudaram" if len(nomes) > 1 or re.match(r"(os|as) ", nomes[0]) else "mudou"
    onde = f" em “{mudancas[0]['titulo']}”" if len(diff["pecas"]) > 1 and len(mudancas) == 1 else ""
    return f"{', '.join(nomes[:-1])}{' e ' if len(nomes) > 1 else ''}{nomes[-1]} {verbo}{onde}"


def historia_do_post(db_path: Path, lote_id: int, revisao_id: int) -> dict[str, Any]:
    with connect(db_path) as conn:
        decisoes, versoes = _decisoes(conn, lote_id), _versoes(conn, lote_id)
    if not versoes:
        return {"mudou": None, "pedido": None, "versoes": [], "linhas": []}
    da_versao: dict[int, list[dict[str, Any]]] = {}
    for d in decisoes:
        da_versao.setdefault(d["revisao_id"], []).append(d)
    for v in versoes:
        v["ok"] = next((d for d in reversed(da_versao.get(v["id"], [])) if d["acao"] in APROVACOES), None) if v["com_ok"] else None
        v["resumo"] = "tinha ok" if v["ok"] else ("teve pedido de ajuste" if v["status"] == "ajuste_solicitado" else "ninguém respondeu")

    vista = next((v for v in versoes if v["id"] == revisao_id), versoes[-1])
    atual, mudou, pedido = versoes[-1], None, None
    if vista["status"] == "ajuste_solicitado":
        pedido = next((d for d in reversed(da_versao.get(vista["id"], [])) if d["acao"] == "pedir_ajuste"), None)
    elif vista is atual and len(versoes) > 1 and vista["com_ok"] < vista["itens"]:
        # Compara com a última versão que alguém respondeu: um ok que já não vale ou um pedido de ajuste. Sem resposta, com a anterior.
        base = next((v for v in reversed(versoes[:-1]) if v["ok"] or v["status"] == "ajuste_solicitado"), versoes[-2])
        diff = calcular_diff_revisoes(db_path, lote_id, atual["id"], base_id=base["id"])
        if base["ok"] or any(d["mudou"] for d in diff["pecas"].values()) or diff["saiu"]:
            pedidos = [d for d in da_versao.get(base["id"], []) if d["acao"] == "pedir_ajuste"]
            mudou = {
                "ok": base["ok"], "pedido": pedidos[-1] if pedidos and not base["ok"] else None, "versao": base["numero"], "motivo": _motivo(diff),
                "trechos": [
                    {"titulo": d["titulo"] if len(diff["pecas"]) > 1 else "", "tokens": encurtar_diff(d["tokens"])}
                    for d in diff["pecas"].values() if d["status"] == "alterada" and encurtar_diff(d["tokens"])
                ],
            }

    numeros = {v["id"]: v["numero"] for v in versoes}
    pacote = max(v["itens"] for v in versoes) > 1
    linhas = [
        {
            "quando": d["quando"], "quem": d["quem"], "comentario": d["comentario"],
            "texto": (
                f"pediu ajuste na versão {numeros[d['revisao_id']]}" if d["acao"] == "pedir_ajuste"
                else f"aprovou “{d['item']}” na versão {numeros[d['revisao_id']]}" if pacote and d["item"]
                else f"aprovou a versão {numeros[d['revisao_id']]}"
            ),
        }
        for d in decisoes
    ] + [
        {"quando": nova["criado_em"], "quem": "", "comentario": "",
         "texto": f"Chegou a versão {nova['numero']}." + (f" O ok da versão {velha['numero']} caiu." if velha["ok"] else "")}
        for velha, nova in zip(versoes, versoes[1:])
    ]
    return {
        "mudou": mudou, "pedido": pedido, "versoes": versoes[::-1], "vista": vista, "atual": atual,
        "linhas": sorted(linhas, key=lambda linha: linha["quando"], reverse=True),
    }


def oks_que_cairam(conn: sqlite3.Connection, revisoes: list[int]) -> set[int]:
    """Das versões que esperam resposta, quais vieram depois de um ok. Para as listas, numa consulta só."""
    if not revisoes:
        return set()
    marcas = ",".join("?" for _ in revisoes)
    linhas = conn.execute(
        f"""
        SELECT nova.id, (SELECT r.status <> 'ajuste_solicitado' FROM lote_revisoes r
                          WHERE r.lote_id = nova.lote_id AND r.numero < nova.numero AND (r.status <> 'aguardando_decisao' OR EXISTS (
                                SELECT 1 FROM lote_pecas p JOIN aprovacoes_peca a ON a.peca_id = p.id WHERE p.revisao_id = r.id))
                          ORDER BY r.numero DESC LIMIT 1) AS caiu
          FROM lote_revisoes nova WHERE nova.id IN ({marcas}) AND nova.status = 'aguardando_decisao'
        """,
        revisoes,
    )
    return {r["id"] for r in linhas if r["caiu"]}
