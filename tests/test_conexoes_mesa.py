"""Exercita as rotas do Social com estado temporário e transportes fictícios."""
from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from lxml import html

from app.auth import criar_usuario
from app.config import gerar_segredos, load_config
from app.contas import vincular_conta_marca
from app.db import connect, init_db
from app.marcas import criar_marca
from app.oauth_social import PROVIDERS, SocialOAuth
from app.publicador import FakePublicador
from app.web import create_app


class ConexoesMesaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.origin = "https://social.fixture.test"
        self.now = 1700000200
        self.cfg = load_config({
            "SOCIAL_CONFIG_DIR": str(self.root / "cfg"),
            "SOCIAL_STATE_DIR": str(self.root / "state"),
            "SOCIAL_PUBLIC_URL": self.origin,
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
            "SOCIAL_POSTIZ_KEY_PATH": str(self.root / "chave-fixture"),
        })
        self.cfg.ensure_dirs()
        gerar_segredos(self.cfg.config_dir)
        self.cfg.postiz_key_path.write_text("api-ficticia")
        init_db(self.cfg.db_path)
        self.ana_marca = criar_marca(self.cfg.db_path, slug="alfa", nome="Alfa")
        self.bia_marca = criar_marca(self.cfg.db_path, slug="beta", nome="Beta")
        self.senha = "AcessoSintetico!2026"
        for usuario, papel, marcas in (
            ("ana", "aprovador", ["alfa"]), ("bia", "aprovador", ["beta"]),
            ("elo", "editor", ["alfa"]), ("multi", "aprovador", ["alfa", "beta"]),
        ):
            criar_usuario(self.cfg.db_path, username=usuario, nome=usuario, senha=self.senha,
                          papel=papel, marcas_slugs=marcas)
        self.publisher = FakePublicador()
        self.publisher.adicionar_conta("conta-persistida", "youtube", "Canal legado Alfa")
        self.publisher.adicionar_conta("outra-conta", "tiktok-business", "Privado Beta")
        self.legado = vincular_conta_marca(self.cfg, None, marca_slug="alfa", rede_ou_provedor="youtube",
                                          postiz_id="conta-persistida", nome="Canal legado Alfa")
        self.beta = vincular_conta_marca(self.cfg, None, marca_slug="beta", rede_ou_provedor="tiktok-business",
                                        postiz_id="outra-conta", nome="Privado Beta")
        self.upstream_posts = []
        self.upstream_starts = []
        self.proximo = ("nova-conta", "novo-id")
        self.oidc = SocialOAuth(db=self.cfg.state_dir / "oauth-social.sqlite", key_path=self.cfg.postiz_key_path, base=self.cfg.postiz_url,
                               transport=self.postiz, public_url=self.origin, clock=lambda: self.now)
        self.app = create_app(self.cfg, clock=lambda: self.now, oauth_service=self.oidc, publicador=self.publisher)

    def postiz(self, method, path, **kw):
        p = path.split("/")[-1]
        if method == "GET" and "/social/" in path:
            self.upstream_starts.append(p)
            host, cb, client = PROVIDERS[p]
            return {"url": "https://" + host + "/oauth?" + urlencode({
                "state": "upstream-fixture", "redirect_uri": self.origin + cb, client: "cliente-fixture",
            })}
        if method == "POST" and "/social-connect/" in path:
            self.upstream_posts.append((p, kw["json"]["code"]))
            pid, nid = self.proximo
            if pid not in self.publisher.contas:
                self.publisher.adicionar_conta(pid, p, "Canal novo")
            return {"id": pid, "internalId": nid, "providerIdentifier": p}
        if method == "GET" and path.endswith("/integrations"):
            return self.publisher.listar_contas()
        self.fail(f"chamada proibida: {method} {path}")

    def cliente(self, usuario="ana"):
        c = self.app.test_client()
        self.assertEqual(c.post("/entrar", base_url=self.origin, headers={"Origin": self.origin},
                                data={"usuario": usuario, "senha": self.senha}).status_code, 303)
        r = c.get("/redes", base_url=self.origin, headers={"Sec-Fetch-Dest": "document"})
        if usuario == "elo":
            self.assertEqual(r.status_code, 403)
            return c, ""
        return c, html.fromstring(r.data).xpath('//input[@name="csrf_token"]/@value')[0]

    def salvar(self, c, url, data):
        return c.post(url, base_url=self.origin, headers={"Origin": self.origin, "Sec-Fetch-Dest": "document"}, data=data)

    def iniciar(self, c, csrf, marca, p="youtube"):
        r = self.salvar(c, f"/redes/{p}/conectar", {"csrf_token": csrf, "marca": marca})
        self.assertEqual(r.status_code, 200)
        state = parse_qs(urlsplit(r.headers["Refresh"].split("; url=", 1)[1]).query)["state"][0]
        binding = next(iter(re.findall(r"(social_[^= ;]+)=([^; ]+)", "\n".join(r.headers.getlist("Set-Cookie")))))
        return state, binding

    def retornar(self, state, binding, p="youtube"):
        path = PROVIDERS[p][1]
        external = self.app.test_client()
        external.set_cookie(binding[0], binding[1], domain=urlsplit(self.origin).hostname, path=path.rstrip("/"))
        r = external.get(path, base_url=self.origin, query_string={"state": state, "code": "codigo-fixture"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["Referrer-Policy"], "origin")
        data = dict(html.fromstring(r.data).xpath("//form")[0].form_values())
        return path, data

    def contas(self):
        with connect(self.cfg.db_path) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM contas_sociais ORDER BY id")]

    def nao_publicou(self):
        self.assertFalse(any(name in {"criar_post", "enviar_midia", "cancelar_post"} for name, _ in self.publisher.chamadas))

    def test_redes_mostra_conta_da_marca_sem_revelar_outra_nem_alterar_vinculo(self):
        c, _ = self.cliente()
        snap = self.contas()
        doc = html.fromstring(c.get("/redes?marca=alfa", base_url=self.origin).data.decode())
        self.assertIn("Canal legado Alfa", doc.text_content())
        self.assertIn("Conexão confirmada", doc.text_content())
        self.assertNotIn("Privado Beta", doc.text_content())
        self.assertEqual(c.get("/redes?marca=beta", base_url=self.origin).status_code, 404)
        self.publisher.conectado = False
        r_unknown = c.get("/redes?marca=alfa", base_url=self.origin).get_data(as_text=True)
        self.assertIn("Vínculo preservado", r_unknown)
        self.assertEqual(self.contas(), snap)
        self.assertEqual(self.upstream_posts, [])
        self.nao_publicou()

    def test_novo_oauth_refuta_sessao_e_marca_alheias_e_nao_repete_callback(self):
        c, csrf = self.cliente()
        self.assertEqual(self.salvar(c, "/redes/youtube/conectar", {"marca": "beta", "csrf_token": csrf}).status_code, 404)
        state, binding = self.iniciar(c, csrf, "alfa")
        path, data = self.retornar(state, binding)
        self.assertEqual(self.upstream_posts, [])
        rogue, _ = self.cliente("bia")
        rogue.set_cookie(binding[0], binding[1], domain=urlsplit(self.origin).hostname, path=path)
        self.assertEqual(self.salvar(rogue, path, data).location, "/redes?aviso=invalida")
        self.assertEqual(self.upstream_posts, [])
        self.assertEqual(self.salvar(c, path, data).location, "/redes?aviso=vinculada")
        self.assertEqual(self.salvar(c, path, data).status_code, 403)
        self.assertEqual(self.upstream_posts, [("youtube", "codigo-fixture")])
        nova = self.contas()[-1]
        self.assertEqual((nova["postiz_id"], nova["marca_id"], nova["identificador_rede"]),
                         ("nova-conta", self.ana_marca["id"], "id-nativo:novo-id"))
        self.assertEqual(self.contas()[0], self.legado)
        status = c.get("/redes?marca=alfa", base_url=self.origin).get_data(as_text=True)
        self.assertIn("Canal novo", status)
        self.assertNotIn("Privado Beta", status)
        self.nao_publicou()

    def test_recusa_reuso_id_estranho_e_duplicidade_de_identidade_nativa(self):
        c, csrf = self.cliente("multi")
        avant = self.contas()
        req = {"csrf_token": csrf, "marca": "alfa", "rede": "tiktok", "postiz_id": "outra-conta"}
        self.assertEqual(self.salvar(c, "/redes/contas/vincular", req).status_code, 404)
        self.proximo = ("outra-conta", "ref-beta")
        state, bind = self.iniciar(c, csrf, "alfa", "tiktok-business")
        path, data = self.retornar(state, bind, "tiktok-business")
        self.assertEqual(self.salvar(c, path, data).location, "/redes?aviso=invalida")
        self.assertEqual(self.contas(), avant)

        self.proximo = ("nova-conta", "ref-nova")
        state, bind = self.iniciar(c, csrf, "alfa")
        path, data = self.retornar(state, bind)
        self.assertEqual(self.salvar(c, path, data).location, "/redes?aviso=vinculada")
        depois = self.contas()
        self.proximo = ("outra-integracao", "ref-nova")
        state, bind = self.iniciar(c, csrf, "beta")
        path, data = self.retornar(state, bind)
        self.assertEqual(self.salvar(c, path, data).location, "/redes?aviso=invalida")
        self.assertEqual(self.contas(), depois)

        # Reconectar o mesmo ID nativo e integração mantém a conta e a fila.
        self.proximo = ("nova-conta", "ref-nova")
        state, bind = self.iniciar(c, csrf, "alfa")
        path, data = self.retornar(state, bind)
        self.assertEqual(self.salvar(c, path, data).location, "/redes?aviso=vinculada")
        self.assertEqual(self.contas(), depois)
        self.nao_publicou()

    def test_pagina_que_exige_seletor_nao_inicia_consentimento(self):
        c, csrf = self.cliente()
        doc = html.fromstring(c.get("/redes", base_url=self.origin).get_data(as_text=True))
        for p in ("facebook", "linkedin-page"):
            self.assertFalse(doc.xpath(f'//form[@action="/redes/{p}/conectar"]'))
            r = self.salvar(c, f"/redes/{p}/conectar", {"csrf_token": csrf, "marca": "alfa"})
            self.assertEqual(r.status_code, 409)
            self.assertIn("seleção e confirmação da página", r.get_data(as_text=True))
        self.assertEqual(doc.text_content().count("Falta a etapa para escolher e confirmar a Página"), 2)
        self.assertEqual(self.upstream_starts, [])
        self.assertEqual(self.upstream_posts, [])
        self.nao_publicou()

    def test_intencoes_de_lote_nao_viram_recebimento_nem_fila(self):
        from app.auth import autenticar_usuario
        from app.ordens import criar_ordem_envio
        from tests import test_publicacao as fasec

        _, sessao = autenticar_usuario(self.cfg, username="ana", senha=self.senha, ip="127.0.0.1", clock=lambda: self.now)
        destino = vincular_conta_marca(
            self.cfg, sessao, marca_slug="alfa", rede_ou_provedor="instagram-standalone",
            postiz_id="fixture-instagram", nome="Instagram de teste",
        )
        for i in range(7):
            lote = fasec._criar_lote_png_e_aprovar(
                self.cfg, self.root, sessao, marca_slug="alfa", codigo=f"lote-fixture-{i}", nome_pasta=f"lote-{i}",
            )
            if i < 5:
                ordem = criar_ordem_envio(
                    self.cfg, sessao, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
                    peca_id=lote["peca_id"], conta_id=destino["id"], clock=lambda: self.now,
                )["ordem"]
                with connect(self.cfg.db_path) as conn:
                    conn.execute("UPDATE ordens_envio SET status='publicada' WHERE id=?", (ordem["id"],))
        c, _ = self.cliente()
        r = c.get("/publicacao?marca=alfa", base_url=self.origin)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_data(as_text=True).count("Já saiu nesta versão: confira"), 5)
        with connect(self.cfg.db_path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ordens_envio").fetchone()[0], 5)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM intencoes_publicacao WHERE status='pendente_envio'").fetchone()[0], 7)
        self.nao_publicou()
