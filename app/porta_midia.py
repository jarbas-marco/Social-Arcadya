"""Porta de mídia: o único programa que fica na internet, atrás de um túnel. Roda sozinho, só com a biblioteca padrão.

Enxerga uma pasta, somente leitura, e entrega `/midia-pub/<nome>` quando existe ali um arquivo com esse nome exato.
O nome é o próprio link: imprevisível e com o prazo dentro. Todo o resto é um 404 vazio.
Quem põe e tira arquivo da pasta é o painel; este programa não conhece banco, chave, sessão nem painel.
"""
from __future__ import annotations

import asyncio
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

CAMINHO_RE = re.compile(rb"/midia-pub/([0-9a-f]{32}\.([0-9]{1,12})\.[0-9a-f]{64})")
FAIXA_RE = re.compile(rb"bytes=([0-9]{0,18})-([0-9]{0,18})")
FIXOS = [(b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff")]
BLOCO = 256 * 1024
VALIDADE_MAXIMA_SEGUNDOS = 3600


def nome_do_pedido(scope: dict[str, Any], agora: float) -> str | None:
    """Só o caminho exato, byte a byte, e dentro do prazo. Codificado, com `..`, com barra a mais ou consulta não passa."""
    if scope["method"] not in ("GET", "HEAD") or scope.get("query_string"):
        return None
    achado = CAMINHO_RE.fullmatch(scope.get("raw_path") or b"")
    if not achado or not agora <= int(achado.group(2)) <= agora + VALIDADE_MAXIMA_SEGUNDOS + 60:
        return None
    return achado.group(1).decode("ascii")


def tipo_da_midia(inicio: bytes) -> str | None:
    """O tipo sai do conteúdo. O que não é foto nem vídeo não é entregue."""
    if inicio.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if inicio.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if inicio[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if inicio[:4] == b"RIFF" and inicio[8:12] == b"WEBP":
        return "image/webp"
    if inicio[4:8] == b"ftyp":
        return "video/quicktime" if inicio[8:12] == b"qt  " else "video/mp4"
    if inicio[4:8] in (b"moov", b"mdat", b"wide", b"free", b"skip"):
        return "video/quicktime"
    return None


def abrir_midia(pasta: Path, nome: str) -> tuple[BinaryIO, int, str] | None:
    try:
        arquivo = os.fdopen(os.open(pasta / nome, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    except FileNotFoundError:
        return None
    situacao = os.fstat(arquivo.fileno())
    tipo = tipo_da_midia(arquivo.read(12)) if stat.S_ISREG(situacao.st_mode) else None
    if tipo is None:
        arquivo.close()
        return None
    return arquivo, situacao.st_size, tipo


def faixa_pedida(cabecalho: bytes | None, tamanho: int) -> tuple[int, int] | None | bool:
    """None: arquivo inteiro. False: faixa impossível. Senão, primeiro e último byte."""
    if cabecalho is None:
        return None
    achado = FAIXA_RE.fullmatch(cabecalho.strip())
    if not achado or not (achado.group(1) or achado.group(2)) or tamanho == 0:
        return False
    inicio, fim = achado.groups()
    if not inicio:
        ultimos = min(int(fim), tamanho)
        return (tamanho - ultimos, tamanho - 1) if ultimos else False
    primeiro = int(inicio)
    ultimo = min(int(fim), tamanho - 1) if fim else tamanho - 1
    return (primeiro, ultimo) if primeiro <= ultimo else False


def criar_porta(pasta: Path):
    async def responder(send, status: int, cabecalhos: list[tuple[bytes, bytes]]) -> None:
        await send({"type": "http.response.start", "status": status, "headers": FIXOS + cabecalhos})
        await send({"type": "http.response.body", "body": b""})

    async def aplicacao(scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        aberta = None
        nome = nome_do_pedido(scope, time.time())
        if nome is not None:
            try:
                aberta = await asyncio.to_thread(abrir_midia, pasta, nome)
            except Exception as exc:  # noqa: BLE001 - para quem está fora, qualquer falha é "não existe"
                print(f"Porta de mídia com erro: {type(exc).__name__}", file=sys.stderr, flush=True)
        if aberta is None:
            await responder(send, 404, [(b"content-length", b"0")])
            return
        arquivo, tamanho, tipo = aberta
        try:
            faixa = faixa_pedida(next((v for k, v in scope["headers"] if k == b"range"), None), tamanho)
            if faixa is False:
                await responder(send, 416, [(b"content-range", b"bytes */%d" % tamanho), (b"content-length", b"0")])
                return
            primeiro, ultimo = faixa or (0, tamanho - 1)
            restante = ultimo - primeiro + 1
            status = 206 if faixa else 200
            cabecalhos = [
                (b"content-type", tipo.encode("ascii")),
                (b"content-length", b"%d" % restante),
                (b"accept-ranges", b"bytes"),
            ]
            if faixa:
                cabecalhos.append((b"content-range", b"bytes %d-%d/%d" % (primeiro, ultimo, tamanho)))
            if scope["method"] == "HEAD":
                await responder(send, status, cabecalhos)
                return
            await send({"type": "http.response.start", "status": status, "headers": FIXOS + cabecalhos})
            await asyncio.to_thread(arquivo.seek, primeiro)
            while restante:
                dados = await asyncio.to_thread(arquivo.read, min(BLOCO, restante))
                if not dados:
                    break
                restante -= len(dados)
                await send({"type": "http.response.body", "body": dados, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            arquivo.close()

    return aplicacao


application = criar_porta(Path("/saida"))
