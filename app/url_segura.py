"""Consultas a endereços de fora: só HTTPS público, com o endereço conferido na hora de conectar, teto e prazo."""
from __future__ import annotations

import ipaddress
import socket
import time
from urllib.parse import urlsplit, urlunsplit

import requests
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError


class UrlInseguraErro(ValueError):
    """Endereço que o servidor não deve consultar."""


class RespostaExcedidaErro(ValueError):
    """Resposta maior ou mais demorada que o combinado."""


def enderecos_publicos(host: str, port: int = 443) -> list[str]:
    """Resolve o nome uma vez, recusa se qualquer resposta for interna e devolve os IPs a usar."""
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise UrlInseguraErro(f"Não foi possível resolver o domínio '{host}'.") from exc
    if not infos:
        raise UrlInseguraErro(f"Domínio '{host}' sem endereço IP resolvido.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise UrlInseguraErro("Endereço IP não-público bloqueado pela proteção de rede.")
    return [str(info[4][0]) for info in infos]


def validar_url_publica_segura(url: str) -> str:
    """Aceita apenas HTTPS em host público global resolvido."""
    try:
        sp = urlsplit((url or "").strip())
        port = sp.port or 443
    except ValueError as exc:
        raise UrlInseguraErro("URL inválida.") from exc
    if sp.scheme.lower() != "https":
        raise UrlInseguraErro("Informe um endereço HTTPS público.")
    if sp.username or sp.password:
        raise UrlInseguraErro("URL não pode conter credenciais.")
    host = (sp.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise UrlInseguraErro("Host local ou interno bloqueado.")
    if port != 443:
        raise UrlInseguraErro("Somente a porta HTTPS padrão (443) é aceita.")
    enderecos_publicos(host, port)
    return urlunsplit(("https", host, sp.path or "/", sp.query, ""))


class _ConexaoConferida(HTTPSConnection):
    """Conecta no mesmo IP que foi conferido. O certificado continua sendo o do nome."""

    def _new_conn(self) -> socket.socket:
        try:
            falha: Exception | None = None
            for ip in enderecos_publicos(self._dns_host, self.port):
                try:
                    return socket.create_connection((ip, self.port), timeout=self.timeout)
                except OSError as exc:  # sem rota IPv6, por exemplo: tenta o próximo
                    falha = exc
        except UrlInseguraErro as exc:
            falha = exc
        raise NewConnectionError(self, "endereço recusado ou indisponível") from falha


class _PoolConferido(HTTPSConnectionPool):
    ConnectionCls = _ConexaoConferida


class _AdaptadorPublico(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"https": _PoolConferido}


def sessao_publica() -> requests.Session:
    """Sessão que só fala HTTPS com IP público, sem proxy nem .netrc do ambiente."""
    sessao = requests.Session()
    sessao.trust_env = False
    sessao.mount("https://", _AdaptadorPublico())
    return sessao


def ler_corpo_limitado(resp: requests.Response, *, maximo: int, prazo: float) -> bytes:
    """Lê a resposta em partes, já descompactada, até `maximo` bytes e `prazo` segundos no total."""
    fim = time.monotonic() + prazo
    corpo = bytearray()
    while True:
        if time.monotonic() > fim:
            raise RespostaExcedidaErro("demorou demais para responder")
        parte = resp.raw.read1(16384, decode_content=True)
        if not parte:
            return bytes(corpo)
        corpo += parte
        if len(corpo) > maximo:
            raise RespostaExcedidaErro(f"resposta acima de {maximo // (1024 * 1024)} MiB")

