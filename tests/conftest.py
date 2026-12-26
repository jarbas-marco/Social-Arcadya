"""Nenhum teste sai da máquina: conexão fora de loopback falha na hora."""
from __future__ import annotations

import ipaddress
import socket

import pytest

_conectar = socket.socket.connect


def _so_loopback(self: socket.socket, endereco):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        host = str(endereco[0])
        try:
            local = ipaddress.ip_address(host).is_loopback
        except ValueError:
            local = host == "localhost"
        if not local:
            raise AssertionError(f"Teste tentou sair da máquina: {host}")
    return _conectar(self, endereco)


@pytest.fixture(autouse=True)
def _sem_rede_externa(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(socket.socket, "connect", _so_loopback)
