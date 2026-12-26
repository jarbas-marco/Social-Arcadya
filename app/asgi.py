"""Porta de entrada do painel: limita o corpo do pedido antes de tudo e fecha o caminho de /midia-pub/.

O adaptador do uvicorn guarda o corpo inteiro na memória antes de chamar o Flask. Por isso o limite fica
aqui, onde ainda dá para parar de ler.
"""
from __future__ import annotations

import asyncio
import os
from collections import deque

from app import idioma

try:
    from uvicorn.middleware.wsgi import _WSGIMiddleware as _WSGIAdapter
except ImportError:  # pragma: no cover
    from uvicorn.middleware.wsgi import WSGIMiddleware as _WSGIAdapter

LIMITE_CORPO = 1024 * 1024
PRAZO_CORPO = 30.0
# Envio de arquivo, só para quem já entrou.
LIMITE_ENVIO = 128 * 1024 * 1024
PRAZO_ENVIO = 600.0
ENVIOS_SIMULTANEOS = 2
# Receber pode levar minutos. O agente tem fila própria: por mais lento que seja, não segura o envio de uma pessoa.
ENVIOS_DE_AGENTE = 1


class _CorpoGrande(Exception):
    pass


async def _ler_corpo(receive, limite: int) -> deque[bytes] | None:
    partes: deque[bytes] = deque()
    total = 0
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return None
        parte = msg.get("body", b"")
        total += len(parte)
        if total > limite:
            raise _CorpoGrande
        partes.append(parte)
        if not msg.get("more_body", False):
            return partes


async def _responder(send, status: int, texto: str = "", extras=()) -> None:
    cabecalhos = [(b"cache-control", b"no-store"), *(extras or [(b"content-type", b"text/plain; charset=utf-8")])]
    if texto:
        cabecalhos.append((b"connection", b"close"))
    await send({"type": "http.response.start", "status": status, "headers": cabecalhos})
    await send({"type": "http.response.body", "body": texto.encode("utf-8")})


def _cabecalhos(scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


def _envio_autorizado(flask_app, scope, tamanho: int | None):
    """O painel diz quem pode mandar arquivo grande, antes de o corpo ser lido.

    Cada função recebe (método, caminho, cabeçalhos, tamanho declarado) e devolve "pessoa" ou "agente", que é a
    fila do envio; uma resposta pronta, se conhece quem pede e recusa; ou None, se não é com ela.
    """
    cabecalhos = _cabecalhos(scope)
    for confere in flask_app.extensions.get("envio_autorizado", ()):
        if (resposta := confere(scope["method"], scope["path"], cabecalhos, tamanho)) is not None:
            return resposta
    return None


def create_asgi_app(flask_app=None):
    """Aplicação ASGI com limite de corpo e barreira de raw_path em /midia-pub/."""
    wrapped = _WSGIAdapter(flask_app) if flask_app is not None else None
    vagas = {"pessoa": asyncio.Semaphore(ENVIOS_SIMULTANEOS), "agente": asyncio.Semaphore(ENVIOS_DE_AGENTE)}
    # Tratar o arquivo dura segundos e gasta quatro vezes o tamanho dele em memória: o total continua em dois por vez.
    tratando = asyncio.Semaphore(ENVIOS_SIMULTANEOS)

    async def _recusar(scope, send, status: int, texto: str) -> None:
        idioma_do_pedido = flask_app.extensions.get("idioma_do_pedido") if flask_app is not None else None
        with idioma.em(idioma_do_pedido(_cabecalhos(scope)) if idioma_do_pedido else None):
            await _responder(send, status, idioma.tr(texto))

    async def _atender(scope, receive, send, limite: int, prazo: float, recusa: tuple[int, str], arquivo: bool = False) -> None:
        try:
            partes = await asyncio.wait_for(_ler_corpo(receive, limite), prazo)
        except _CorpoGrande:
            return await _recusar(scope, send, *recusa)
        except TimeoutError:
            return await _recusar(scope, send, 408, "O envio demorou demais. Tente de novo.")
        if partes is None:
            return None

        async def _entregar():
            # Solta cada parte ao entregar, para o corpo não ficar duas vezes na memória.
            return {"type": "http.request", "body": partes.popleft(), "more_body": bool(partes)}

        if not arquivo:
            return await wrapped(scope, _entregar, send)
        async with tratando:
            return await wrapped(scope, _entregar, send)

    async def _application(scope, receive, send):
        nonlocal wrapped, flask_app
        if scope["type"] == "http":
            path = scope["path"]
            if path in ("/midia-pub", "/midia-pub/"):
                return await _responder(send, 404)
            if path.startswith("/midia-pub/"):
                raw = scope.get("raw_path")
                if raw != path.encode("utf-8") or scope.get("query_string"):
                    return await _responder(send, 404)
        if wrapped is None:
            from app.web import create_app

            flask_app = create_app()
            wrapped = _WSGIAdapter(flask_app)
        if scope["type"] != "http":
            return await wrapped(scope, receive, send)

        cabecalhos = dict(scope.get("headers", []))
        declarado = cabecalhos.get(b"content-length", b"")
        tamanho = int(declarado) if declarado.isdigit() else None
        grande = (413, "Este envio passa do limite de tamanho.")
        if cabecalhos.get(b"content-type", b"").lower().startswith(b"multipart/form-data") and (
            tamanho is None or tamanho > LIMITE_CORPO
        ):
            fila = await asyncio.to_thread(_envio_autorizado, flask_app, scope, tamanho)
            if fila is not None and fila not in vagas:
                extras = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in fila.headers.items() if k.lower() != "content-length"]
                return await _responder(send, fila.status_code, fila.get_data(as_text=True), extras)
            if fila is not None:
                if tamanho is not None and tamanho > LIMITE_ENVIO:
                    return await _recusar(scope, send, *grande)
                async with vagas[fila]:
                    return await _atender(scope, receive, send, LIMITE_ENVIO, PRAZO_ENVIO, grande, arquivo=True)
            grande = (403, "Para mandar um arquivo deste tamanho é preciso ter entrado. Entre de novo e repita o envio.")
        if tamanho is not None and tamanho > LIMITE_CORPO:
            return await _recusar(scope, send, *grande)
        return await _atender(scope, receive, send, LIMITE_CORPO, PRAZO_CORPO, grande)

    return _application


os.umask(0o077)  # banco, segredos e mídia nascem privados
application = create_asgi_app()
