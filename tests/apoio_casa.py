"""Apoio dos testes de quem publica de casa: porta de mídia real em loopback e uma Meta simulada que baixa por ela."""
from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import uvicorn

from app.auth import autenticar_usuario, criar_usuario
from app.config import AppConfig
from app.marcas import criar_marca
from app.porta_midia import criar_porta
from tests.test_meta_instagram_unified import _make_cfg

PAINEL = "http://127.0.0.1:3147"
MIDIA = "https://midia.exemplo.com.br"
SENHA = "SenhaDeTeste!2026"
IG_ID = "17841400000000001"
TOKEN_IG = "IGA" + "a1B2" * 12


def cfg_de_casa(raiz: Path, *, midia: str = MIDIA) -> AppConfig:
    """Painel só em http://127.0.0.1; a mídia sai por outro endereço."""
    cfg = replace(_make_cfg(raiz), public_url=PAINEL, host="127.0.0.1:3147", media_public_url=midia, postiz_url="")
    criar_marca(cfg.db_path, slug="cafe-aurora", nome="Café Aurora")
    for nome, papel in (("dona", "aprovador"), ("socio", "aprovador"), ("editora", "editor")):
        criar_usuario(cfg.db_path, username=nome, nome=nome.title(), senha=SENHA, papel=papel, marcas_slugs=["cafe-aurora"])
    return cfg


def entrar(cfg: AppConfig, usuario: str = "dona", clock=time.time):
    return autenticar_usuario(cfg, username=usuario, senha=SENHA, ip="127.0.0.1", clock=clock)[1]


@contextmanager
def porta_no_ar(cfg: AppConfig) -> Iterator[int]:
    """O mesmo servidor do compose, com as mesmas opções que mudam resposta."""
    servidor = uvicorn.Server(
        uvicorn.Config(
            criar_porta(cfg.saida_midia_dir), interface="asgi3", lifespan="off", ws="none", host="127.0.0.1", port=0, access_log=False,
            proxy_headers=False, server_header=False, date_header=False, log_level="critical", limit_concurrency=32,
        )
    )
    fio = threading.Thread(target=servidor.run, daemon=True)
    fio.start()
    limite = time.monotonic() + 10
    while not servidor.started:
        assert time.monotonic() < limite and fio.is_alive(), "a porta de mídia não subiu"
        time.sleep(0.01)
    try:
        yield servidor.servers[0].sockets[0].getsockname()[1]
    finally:
        servidor.should_exit = True
        fio.join(10)


def cru(porta: int, pedido: bytes) -> tuple[int, bytes, bytes]:
    """Manda os bytes como estão, sem cliente que arrume o caminho. Devolve status, cabeçalhos e corpo."""
    with socket.create_connection(("127.0.0.1", porta), timeout=5) as s:
        s.sendall(pedido)
        partes = []
        while parte := s.recv(65536):
            partes.append(parte)
    cabeca, _, corpo = b"".join(partes).partition(b"\r\n\r\n")
    return int(cabeca.split(b" ", 2)[1]), cabeca, corpo


def pedir(porta: int, caminho: str, metodo: str = "GET", **cabecalhos: str) -> tuple[int, dict[str, str], bytes]:
    con = http.client.HTTPConnection("127.0.0.1", porta, timeout=5)
    try:
        con.request(metodo, caminho, headers={k.replace("_", "-"): v for k, v in cabecalhos.items()})
        r = con.getresponse()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
    finally:
        con.close()


class MetaSimulada:
    """Instagram de mentira. Como o de verdade, baixa a mídia do endereço que recebe, aqui pelo túnel simulado."""

    def __init__(self, porta: int | None = None, *, usadas: int = 0, total: int = 50) -> None:
        self.porta, self.usadas, self.total = porta, usadas, total
        self.baixados: list[tuple[str, int, str, bytes]] = []
        self.chamadas: list[tuple[str, str, dict[str, str]]] = []
        self.renovacao: Any = (200, {"access_token": "IGA" + "z9Y8" * 12, "token_type": "bearer", "expires_in": 5183944})

    def __call__(self, metodo, url, *, headers, params=None, data=None, timeout=None, allow_redirects=False):
        caminho = urlsplit(url).path
        self.chamadas.append((metodo, url, dict(params or {})))
        if caminho == "/refresh_access_token":
            assert "Authorization" not in headers
            resposta = self.renovacao
        elif caminho.endswith("/me"):
            resposta = (200, {"user_id": IG_ID, "username": "cafe.aurora", "name": "Café Aurora"})
        elif caminho.endswith("/content_publishing_limit"):
            resposta = (200, {"data": [{"quota_usage": self.usadas, "config": {"quota_total": self.total, "quota_duration": 86400}}]})
        elif metodo == "POST" and caminho.endswith("/media"):
            resposta = self._baixar(data["image_url"])
        elif caminho.endswith("/media_publish"):
            self.usadas += 1
            resposta = (200, {"id": "18000000000000002"})
        elif re.search(r"/18000000000000001$", caminho):
            resposta = (200, {"status_code": "FINISHED"})
        elif re.search(r"/18000000000000002$", caminho):
            resposta = (200, {"id": "18000000000000002", "permalink": "https://www.instagram.com/p/AbC123/"})
        else:
            resposta = (404, {"error": {"message": "nada aqui", "code": 100}})
        if isinstance(resposta, Exception):
            raise resposta
        return resposta[0], json.dumps(resposta[1]).encode()

    def _baixar(self, url: str):
        partes = urlsplit(url)
        assert f"{partes.scheme}://{partes.netloc}" == MIDIA, f"a Meta recebeu um endereço que não é o de mídia: {url}"
        status, cab, corpo = pedir(self.porta, partes.path, Host=partes.netloc, User_Agent="facebookexternalua")
        self.baixados.append((partes.path, status, cab.get("content-type", ""), corpo))
        return (200, {"id": "18000000000000001"}) if status == 200 else (400, {"error": {"message": "media", "code": 9004}})

    def quantas(self, fim: str) -> int:
        return sum(1 for _, url, _ in self.chamadas if urlsplit(url).path.endswith(fim))
