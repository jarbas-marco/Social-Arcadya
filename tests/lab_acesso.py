"""Laboratório de acesso: duas marcas inventadas, três papéis em cada uma e um administrador."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from PIL import Image

from app.auth import autenticar_usuario, criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import vincular_conta_marca
from app.db import connect, init_db
from app.lotes import importar_lote
from app.marcas import criar_marca
from app.publicador import FakePublicador
from app.web import create_app

HOST = "social.exemplo.test"
BASE = "https://" + HOST
SENHA = "senha-inventada-123"


def png(cor="navy", tamanho=(320, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", tamanho, cor).save(buf, "PNG")
    return buf.getvalue()


class Lab:
    """Tudo o que é da marca A carrega o texto CANARIOA, para dar na vista se a marca B enxergar."""

    def __init__(self, raiz, **env):
        self.raiz = Path(raiz)
        self.agora = 1_798_000_000.0
        self.env = {
            "SOCIAL_CONFIG_DIR": str(self.raiz / "cfg"),
            "SOCIAL_STATE_DIR": str(self.raiz / "state"),
            "SOCIAL_PUBLIC_URL": BASE,
            "SOCIAL_PROXIES_CONFIAVEIS": "127.0.0.1/32",
            **env,
        }
        gerar_segredos(self.raiz / "cfg")
        self.cfg = load_config(self.env)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        self.a = criar_marca(self.cfg.db_path, slug="marca-a", nome="CANARIOA Marca")
        self.b = criar_marca(self.cfg.db_path, slug="marca-b", nome="Marca B")
        # O primeiro usuário da instalação é o administrador.
        self.u = {"geral": self._usuario("geral", "aprovador", ["marca-a", "marca-b"])}
        for letra in "ab":
            for papel in ("leitura", "editor", "aprovador"):
                nome = f"{papel}_{letra}"
                self.u[nome] = self._usuario(nome, papel, [f"marca-{letra}"])
        self.pub = FakePublicador(public_url=BASE)
        self.app = create_app(self.cfg, clock=self.relogio, publicador=self.pub, **self.extras())
        self.sess: dict = {}

    def relogio(self) -> float:
        return self.agora

    def extras(self) -> dict:
        return {}

    def _usuario(self, nome, papel, marcas):
        return criar_usuario(self.cfg.db_path, username=nome, senha=SENHA, papel=papel, marcas_slugs=marcas)

    def entrar(self, nome):
        if nome not in self.sess:
            self.sess[nome] = autenticar_usuario(self.cfg, username=nome, senha=SENHA, ip="192.0.2.1", clock=self.relogio)
        return self.sess[nome]

    def pedir(self, metodo, url, quem=None, data=None, csrf=True, headers=None, **k):
        h = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "192.0.2.9"}
        if metodo == "POST":
            h["Origin"] = BASE
        if quem:
            token, sessao = self.entrar(quem)
            h["Cookie"] = f"{self.cfg.cookie_name}={token}"
            if csrf and metodo == "POST":
                data = {"csrf_token": sessao.csrf_token, **(data or {})}
        h.update(headers or {})
        return self.app.test_client(use_cookies=False).open(url, method=metodo, base_url=BASE, headers=h, data=data, **k)

    def tentar_login(self, usuario, senha, endereco="192.0.2.9", **headers):
        return self.pedir("POST", "/entrar", data={"usuario": usuario, "senha": senha}, headers={"X-Forwarded-For": endereco, **headers})

    def sql(self, consulta, *params):
        with connect(self.cfg.db_path) as conn:
            return [dict(r) for r in conn.execute(consulta, params).fetchall()]

    def lote(self, letra="a", codigo="lote-1"):
        pasta = self.raiz / f"src-{letra}-{codigo}"
        (pasta / "P01").mkdir(parents=True)
        dado = png("navy" if letra == "a" else "green")
        (pasta / "P01/01.png").write_bytes(dado)
        marca = "CANARIOA" if letra == "a" else "beta"
        arquivo = {"arquivo": "P01/01.png", "sha256": hashlib.sha256(dado).hexdigest(), "mime_type": "image/png", "width": 320, "height": 400}
        peca = {
            "codigo": "P01", "ordem": 1, "titulo": f"{marca} titulo", "formato": "imagem", "redes": ["Instagram"],
            "legendas": {"Instagram": f"{marca} legenda"}, "texto_alternativo": f"{marca} alt",
            "srt": f"1\n00:00:00,000 --> 00:00:01,000\n{marca}\n", "arquivos": [arquivo],
        }
        manifesto = {
            "marca": f"marca-{letra}", "codigo": codigo, "semana": "2026-12-20", "nome": f"{marca} {codigo}",
            "resumo": f"{marca} resumo", "pecas": [peca],
        }
        (pasta / "manifesto-tecnico.json").write_text(json.dumps(manifesto))
        r = importar_lote(self.cfg, pasta, marca_slug=f"marca-{letra}")
        r["peca_id"] = self.sql("SELECT id FROM lote_pecas WHERE revisao_id=?", r["revisao_id"])[0]["id"]
        return r

    def conta(self, letra="a"):
        pid = f"acc-{letra}"
        nome = "CANARIOA conta" if letra == "a" else "conta b"
        self.pub.adicionar_conta(pid, "instagram-standalone", nome)
        return vincular_conta_marca(
            self.cfg, self.entrar(f"aprovador_{letra}")[1], marca_slug=f"marca-{letra}",
            rede_ou_provedor="instagram-standalone", postiz_id=pid, nome=nome,
        )
