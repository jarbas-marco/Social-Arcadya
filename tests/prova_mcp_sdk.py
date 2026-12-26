# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==2.4.1"]
# ///
"""Conversa com um painel no ar pelo SDK oficial do MCP. Fica fora da bateria: precisa de painel, chave e curl.

    SOCIAL_CHAVE_AGENTE=sag_... uv run tests/prova_mcp_sdk.py http://127.0.0.1:3147

Cria um post e um anúncio de teste, que ficam esperando o ok. Não aprova nem publica."""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client


def png(largura: int = 540, altura: int = 675) -> bytes:
    """Imagem lisa de cor sorteada, sem depender de biblioteca de imagem."""
    linha = b"\0" + secrets.token_bytes(3) * largura
    pedaco = lambda tipo, dados: struct.pack(">I", len(dados)) + tipo + dados + struct.pack(">I", zlib.crc32(tipo + dados))  # noqa: E731
    cab = struct.pack(">IIBBBBB", largura, altura, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + pedaco(b"IHDR", cab) + pedaco(b"IDAT", zlib.compress(linha * altura)) + pedaco(b"IEND", b"")


async def ciclo(base: str, chave: str, modo: str, pasta: Path) -> None:
    async with create_mcp_http_client(headers={"Authorization": f"Bearer {chave}"}) as http:
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http), mode=modo) as cliente:
            async def chamar(ferramenta: str, **args):
                r = await cliente.call_tool(ferramenta, args)
                return r.is_error, r.structured_content

            print(f"\n== modo {modo}: versão negociada {cliente.protocol_version}")
            nomes = [t.name for t in (await cliente.list_tools()).tools]
            print("ferramentas:", ", ".join(nomes))
            _, eu = await chamar("quem_sou")
            print("quem sou:", eu["estado"])
            assert (await chamar("ler_regras_da_marca"))[0] is False

            foto = pasta / f"foto de teste {modo}.png"
            foto.write_bytes(png())
            _, envio = await chamar("preparar_envio_de_midia")
            # Como um agente faria: o comando recebido, com o caminho trocado, no próprio terminal.
            saida = subprocess.run(["sh", "-c", envio["comando"].replace("/caminho/da/foto.jpg", str(foto))], capture_output=True, text=True, check=True)

            midia = json.loads(saida.stdout)["midias"][0]["midia"]
            print("mídia enviada pelo curl:", midia)

            falhou, erro = await chamar("criar_post", titulo="Só o título")
            assert falhou and {c["campo"] for c in erro["campos"]} == {"legenda", "midias", "feito_com_ia"}
            print("erro que ensina:", erro["estado"])

            post = {"titulo": f"Prova {modo}", "legenda": "Texto de teste.", "feito_com_ia": False, "midias": [midia]}
            _, feito = await chamar("criar_post", **post)
            _, de_novo = await chamar("criar_post", **post)
            assert de_novo["repetido"] and de_novo["proposta"] == feito["proposta"]
            print("post:", feito["estado"], feito["onde_a_pessoa_aprova"])
            _, v2 = await chamar("nova_versao_post", proposta=feito["proposta"], versao_atual=1, legenda="Texto de teste, revisado.")
            assert v2["versao_atual"] == 2

            _, anuncio = await chamar(
                "criar_anuncio", nome=f"Prova {modo}", objetivo="trafego", link="https://cafe-aurora.example/", teto_total_reais=50,
                inicio="2030-01-10T08:00", fim="2030-01-12T08:00", trata_de_assunto_sensivel=False,
                pecas=[{"mensagem": "Teste.", "titulo": "Teste", "midia": midia}],
            )
            assert anuncio["situacao"] == "esperando_ok"
            print("anúncio:", anuncio["estado"], anuncio["onde_a_pessoa_aprova"])
            _, lista = await chamar("listar_propostas")
            assert {feito["proposta"], anuncio["proposta"]} <= {p["proposta"] for p in lista["propostas"]}
            try:
                await cliente.call_tool("aprovar", {})
            except Exception as exc:
                print("aprovar:", str(exc)[:60])
            else:
                raise AssertionError("não devia existir")


async def main() -> None:
    base = sys.argv[1].rstrip("/")
    with tempfile.TemporaryDirectory() as pasta:
        for modo in ("2026-07-28", "auto", "legacy"):
            await ciclo(base, os.environ["SOCIAL_CHAVE_AGENTE"], modo, Path(pasta))
    print("\nTUDO CERTO")


asyncio.run(main())
