"""Painel sintético com duas marcas, uma administradora e a porta do agente ligada."""
from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path
from typing import Any

from PIL import Image

from app import agentes
from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.db import connect, init_db
from app.marcas import criar_marca
from app.web import create_app

BASE = "http://127.0.0.1:3147"
SENHA = "uma senha bem longa"


def foto(cor: str = "teal", tamanho: tuple[int, int] = (108, 135), formato: str = "PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", tamanho, cor).save(buf, formato)
    return buf.getvalue()


class Painel:
    def __init__(self, pasta: Path):
        self.agora = time.time()
        self.cfg = load_config({"SOCIAL_DATA_DIR": str(pasta), "SOCIAL_PUBLIC_URL": BASE, "SOCIAL_MARCA_CENTRAL": "cafe-aurora"})
        self.cfg.config_dir.mkdir(parents=True, mode=0o700)
        self.cfg.ensure_dirs()
        gerar_segredos(self.cfg.config_dir)
        init_db(self.cfg.db_path)
        for slug, nome in (("cafe-aurora", "Café Aurora"), ("horta-viva", "Horta Viva")):
            criar_marca(self.cfg.db_path, slug=slug, nome=nome)
        criar_usuario(self.cfg.db_path, username="ana", nome="Ana", senha=SENHA, papel="aprovador", marcas_slugs=["cafe-aurora", "horta-viva"])
        self.token, self.pessoa = autenticar_usuario(self.cfg, username="ana", senha=SENHA, ip="127.0.0.1")
        self.app = create_app(self.cfg, clock=lambda: self.agora)
        self.web = self.app.test_client()
        self.navegador = self.app.test_client()
        self.navegador.set_cookie(self.cfg.cookie_name, self.token, domain="127.0.0.1")

    def chave(self, nome: str = "Robô de teste", marca: str = "cafe-aurora") -> str:
        return agentes.criar_chave(self.cfg, self.pessoa, marca_slug=marca, nome=nome)[1]

    def pedir(self, metodo: str, caminho: str, chave: str | None = None, **kw: Any):
        cab = dict(kw.pop("headers", {}))
        if chave:
            cab["Authorization"] = f"Bearer {chave}"
        return self.web.open(caminho, method=metodo, base_url=BASE, headers=cab, **kw)

    def enviar(self, chave: str, *arquivos: bytes) -> list[int]:
        r = self.pedir("POST", "/agente/v1/midias", chave, data={"arquivo": [(io.BytesIO(a), f"foto {i}.png") for i, a in enumerate(arquivos)]})
        assert r.status_code == 201, r.text
        return [m["midia"] for m in r.json["midias"]]

    def post(self, chave: str, **mudancas: Any) -> dict[str, Any]:
        corpo = {"titulo": "Bolo de fubá", "legenda": "Saiu agora do forno.", "feito_com_ia": False, **mudancas}
        corpo.setdefault("midias", self.enviar(chave, foto()))
        r = self.pedir("POST", "/agente/v1/posts", chave, json=corpo)
        assert r.status_code in (200, 201), r.text
        return r.json

    def anuncio(self, chave: str, **mudancas: Any) -> dict[str, Any]:
        r = self.pedir("POST", "/agente/v1/anuncios", chave, json=self.dados_anuncio(chave, **mudancas))
        assert r.status_code in (200, 201), r.text
        return r.json

    def dados_anuncio(self, chave: str, **mudancas: Any) -> dict[str, Any]:
        corpo = {
            "nome": "Café da manhã", "objetivo": "trafego", "link": "https://cafe-aurora.example/cardapio", "teto_total_reais": 150,
            "inicio": "2030-01-10T08:00", "fim": "2030-01-20T20:00", "trata_de_assunto_sensivel": False, **mudancas,
        }
        if "pecas" not in corpo:
            corpo["pecas"] = [{"mensagem": "Pão quente às 7h.", "titulo": "Venha cedo", "midia": self.enviar(chave, foto("orange"))[0]}]
        return corpo

    def csrf(self) -> str:
        return self.pessoa.csrf_token

    def clicar(self, caminho: str, **campos: Any):
        return self.navegador.post(
            caminho, base_url=BASE, headers={"Origin": BASE}, data={"csrf_token": self.csrf(), **campos},
        )

    def abrir(self, caminho: str):
        return self.navegador.get(caminho, base_url=BASE)

    def sql(self, comando: str, *params: Any) -> list[Any]:
        with connect(self.cfg.db_path) as conn:
            return conn.execute(comando, params).fetchall()

    def mcp(self, chave: str | None, metodo: str, params: dict[str, Any] | None = None, *, cabecalhos: dict[str, str] | None = None, **meta: Any):
        """Pedido como manda a revisão vigente do MCP."""
        params = dict(params or {})
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}, **meta,
        }
        cab = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": metodo, "Accept": "application/json, text/event-stream"}
        if metodo == "tools/call":
            cab["Mcp-Name"] = params["name"]
        cab.update(cabecalhos or {})
        return self.pedir("POST", "/mcp", chave, json={"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params}, headers=cab)

    def ferramenta(self, chave: str, nome: str, **argumentos: Any) -> dict[str, Any]:
        r = self.mcp(chave, "tools/call", {"name": nome, "arguments": argumentos})
        assert r.status_code == 200, r.text
        resultado = r.json["result"]
        assert json.loads(resultado["content"][0]["text"]) == resultado["structuredContent"]
        return resultado


def chave_da_tela(html: str) -> str:
    return re.search(r'id="ag-chave"[^>]*>(sag_[A-Za-z0-9_-]{43})<', html).group(1)
