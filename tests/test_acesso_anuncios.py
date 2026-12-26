"""Anúncio com conta ligada e verba liberada para gente das DUAS marcas: só a marca dona age.

Assim a única barreira que sobra é a marca. As redes são os simuladores dos outros testes.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from lxml import html as lxml_html

from app.anuncios_canais import criar_rascunho_canal, salvar_credencial_canal, testar_credencial_canal as conferir_credencial_canal
from app.anuncios_meta import (
    criar_rascunho_campanha,
    registrar_midia_anuncio,
    salvar_credencial_escrita_meta,
    testar_credencial_escrita_meta as conferir_credencial_meta,
    vincular_pagina_produto,
)
from app.conectores import registrar_conector
from app.db import connect
from app.marcas import criar_marca
from tests import test_anuncios_canais as canais, test_anuncios_meta as meta
from tests.lab_acesso import Lab, png
from tests.test_acesso_rotas import despejo, mudou

CONTA, GOOGLE, TIKTOK = "act_8877665544", "1234567890", "7123456789012345678"
CENTRAL = "minha-marca"
AMBOS = ["aprovador_a", "aprovador_b"]
CREDENCIAL = {
    "google": {"client_id": "111222333-op.apps.googleusercontent.com", "client_secret": "inventado", "refresh_token": "x" * 24},
    "tiktok": {"access_token": "token-inventado-tiktok", "app_id": "7000111222333", "secret": "inventado"},
}


class LabAnuncios(Lab):
    def extras(self):
        self.meta = dict(seq=0, chamadas=[], falhas={}, campanhas={}, conjuntos={}, criativos={}, anuncios={}, extras_membros={}, insights_por_campanha={})
        self.canal = {"chamadas": [], "overrides": {}, "campanhas": {}, "seq": 0}
        self.api = {
            "meta": lambda t, c, transport=None: meta.FakeMetaAdsAPI(t, c, transport=transport, estado_compartilhado=self.meta),
            "google": lambda cred, c: canais.FakeOperacaoCanal(cred, c, estado=self.canal, provedor="google_ads"),
            "tiktok": lambda cred, c: canais.FakeOperacaoCanal(cred, c, estado=self.canal, provedor="tiktok_ads"),
        }
        return {"meta_ads_api_factory": self.api["meta"], "google_ads_factory": self.api["google"], "tiktok_ads_factory": self.api["tiktok"]}


def _liberar_verba(lab):
    permissoes = {"administrar_conta": AMBOS, "autorizar_verba": AMBOS}
    for nome, dados in (
        ("alcadas-meta-ads.json", {"versao": 1, "contas": [CONTA], "consultar_cobranca": AMBOS, **permissoes}),
        ("alcadas-ads-canais.json", {"versao": 1, "google_ads": {"contas": [GOOGLE], **permissoes}, "tiktok_ads": {"contas": [TIKTOK], **permissoes}}),
    ):
        arquivo = lab.cfg.config_dir / nome
        arquivo.write_text(json.dumps(dados))
        arquivo.chmod(0o600)


@pytest.fixture
def ads(tmp_path):
    lab = LabAnuncios(tmp_path)
    cfg, k = lab.cfg, {"clock": lab.relogio}
    central = criar_marca(cfg.db_path, slug=CENTRAL, nome="CANARIOA central")
    with connect(cfg.db_path) as con:
        con.execute("INSERT INTO usuario_marcas VALUES (?, ?, ?)", (lab.u["aprovador_a"]["id"], central["id"], "2026-12-23T00:00:00Z"))
    _liberar_verba(lab)
    s = lab.entrar("aprovador_a")[1]
    lab.entrar("aprovador_b")
    registrar_conector(cfg, marca_id=lab.a["id"], provedor="meta_ads", nome="CANARIOA", identificador_externo=CONTA, modo_auth="token_sistema",
                       segredo_payload={"access_token": "META_READ_SYNTH_TOKEN_" + "r" * 18}, **k)
    salvar_credencial_escrita_meta(cfg, s, marca_dona_slug="marca-a", conta_id=CONTA, access_token="EAASYNTH" + "W" * 30, nome="x", **k)
    pagina = vincular_pagina_produto(cfg, s, marca_dona_slug="marca-a", conta_id=CONTA, marca_produto_slug="marca-a", pagina_id="100200300400500",
                                     pagina_nome="CANARIOA", instagram_id="178414000111222", instagram_handle="@x", api_factory=lab.api["meta"], **k)
    conferir_credencial_meta(cfg, s, marca_dona_slug="marca-a", conta_id=CONTA, api_factory=lab.api["meta"], **k)
    midia = registrar_midia_anuncio(cfg, s, marca_slug="marca-a", nome_arquivo="c.png", data=png("blue", (600, 600)), **k)
    v = {"pagina": lab.sql("SELECT id FROM meta_ads_paginas_produto")[0]["id"]}
    assert pagina
    v["meta"] = criar_rascunho_campanha(
        cfg, s, marca_slug="marca-a", nome="CANARIOA", objetivo="trafego", url_destino="https://a.exemplo.test/", orcamento_centavos=10000,
        inicio="2026-12-28T10:00", fim="2027-01-05T10:00", pagina_vinculo_id=v["pagina"],
        variantes=[{"nome": "v", "mensagem": "m", "titulo": "t", "cta": "LEARN_MORE", "midia_id": midia["id"], "capa_midia_id": None}], **k)["campanha_id"]
    for rede, conta, detalhes in (("google", GOOGLE, canais._detalhes_google_ok()), ("tiktok", TIKTOK, canais._detalhes_tiktok_ok())):
        canal = rede + "_ads"
        salvar_credencial_canal(cfg, s, canal=canal, marca_dona_slug=CENTRAL, conta_id=conta, credencial=CREDENCIAL[rede], **k)
        conferir_credencial_canal(cfg, s, canal=canal, marca_dona_slug=CENTRAL, operacao_factory=lab.api[rede], **k)
        v[rede] = criar_rascunho_canal(cfg, s, canal=canal, marca_slug="marca-a", nome="CANARIOA", url_destino="https://a.exemplo.test/", teto_centavos=100000,
                                       inicio="2026-12-28T00:00:00", fim="2027-01-05T23:59:59", detalhes=detalhes, **k)["campanha_id"]
    return lab, v


def _formulario_do_ok(lab, url):
    """Os campos do ok, do jeito que a tela os entrega a quem é da marca."""
    for f in lxml_html.fromstring(lab.pedir("GET", url, "aprovador_a").get_data(as_text=True)).forms:
        if (f.action or "").endswith("/aprovar"):
            campos = {k: w for k, w in f.fields.items() if w is not None and k != "csrf_token"}
            return campos | {i.get("name"): i.get("value") or "1" for i in f.xpath(".//input[@type='checkbox']")}
    raise AssertionError("a tela não ofereceu o ok")


def _so_a_dona_age(lab, pedidos, sem_efeito=()):
    """Cada pedido, igualzinho, pela marca dona e pela outra. A dona consegue; a outra não vê nem muda nada."""
    foto = sqlite3.connect(":memory:")
    with sqlite3.connect(lab.cfg.db_path) as origem:
        origem.backup(foto)
    antes = despejo(lab)
    trocas = [{}, {"marca": "marca-b"}, dict.fromkeys(("marca", "marca_slug", "marca_produto", "marca_destino"), "marca-b")]
    for metodo, url, dados in pedidos:
        for quem, variacoes in (("aprovador_a", [{}]), ("aprovador_b", trocas)):
            for troca in variacoes:
                enviado = {**dados, **{k: w for k, w in troca.items() if k in dados}}
                lab.meta["chamadas"].clear()
                lab.canal["chamadas"].clear()
                r = lab.pedir("GET", url, quem, query_string=enviado) if metodo == "GET" else lab.pedir("POST", url, quem, enviado)
                efeito = mudou(antes, despejo(lab)) or lab.meta["chamadas"] or lab.canal["chamadas"]
                texto = r.get_data(as_text=True)
                if quem == "aprovador_a":
                    assert efeito or r.status_code == 200 or url in sem_efeito, (url, r.status_code, texto[-600:])
                else:
                    assert not efeito and "CANARIOA" not in texto, (url, troca, r.status_code)
                volta = sqlite3.connect(lab.cfg.db_path)
                foto.backup(volta)
                volta.close()


def _agir(lab, url, dados):
    r = lab.pedir("POST", url, "aprovador_a", dados)
    assert r.status_code == 303, r.get_data(as_text=True)[-600:]


def test_meta_so_a_marca_dona_age(ads):
    lab, v = ads
    c, marca = f"/anuncios/{v['meta']}", {"marca": "marca-a"}
    ok = _formulario_do_ok(lab, c)
    da_conta = {**marca, "conta_id": CONTA}
    _so_a_dona_age(lab, [
        *(("GET", url, marca) for url in ("/anuncios/ativos", "/anuncios/cobranca", "/api/anuncios/config", "/anuncios")),
        ("POST", "/anuncios/credencial", {**da_conta, "access_token": "EAANOVO" + "Z" * 30, "nome": "n"}),
        ("POST", "/anuncios/credencial/testar", da_conta),
        ("POST", "/anuncios/credencial/desautorizar", {**da_conta, "confirmar_desautorizacao": "1"}),
        ("POST", "/anuncios/paginas/vincular", {**da_conta, "marca_produto": "marca-a", "pagina_id": "999888777666555", "pagina_nome": "p"}),
        ("POST", f"/anuncios/paginas/{v['pagina']}/desvincular", marca),
        ("POST", c + "/aprovar", ok),
    ])
    _agir(lab, c + "/aprovar", ok)
    revisao = {k: ok[k] for k in ("revisao_id", "fingerprint_sha256")}
    _so_a_dona_age(lab, [("POST", c + "/publicar-pausada", revisao)])
    _agir(lab, c + "/publicar-pausada", revisao)
    ok = _formulario_do_ok(lab, c)
    assert ok["acao"] == "ativar"
    _agir(lab, c + "/aprovar", ok)
    _so_a_dona_age(lab, [
        ("POST", c + "/ativar", revisao), ("POST", c + "/aplicar-ajuste", revisao), ("POST", c + "/editar", {"nome": "outro"}),
        *(("POST", c + acao, {}) for acao in ("/pausar", "/inspecionar", "/insights", "/aceitar-botao")),
    ], sem_efeito={c + "/aplicar-ajuste", c + "/editar"})


@pytest.mark.parametrize("rede,conta", [("google", GOOGLE), ("tiktok", TIKTOK)])
def test_google_e_tiktok_so_quem_tem_a_marca_age(ads, rede, conta):
    lab, v = ads
    base, marca = f"/anuncios/{rede}", {"marca": CENTRAL}
    c = f"{base}/{v[rede]}"
    _so_a_dona_age(lab, [
        ("POST", c + "/validar", {}), ("GET", base + "/conectar", {}), ("POST", base + "/credencial/testar", marca),
        ("POST", base + "/credencial/desautorizar", {**marca, "confirmar_desautorizacao": "1"}),
        ("POST", base + "/credencial", {**marca, "conta_id": conta, "nome": "n", **CREDENCIAL[rede]}),
    ])
    _agir(lab, c + "/validar", {})
    ok = _formulario_do_ok(lab, c)
    _so_a_dona_age(lab, [("POST", c + "/aprovar", ok)])
    _agir(lab, c + "/aprovar", ok)

    def revisao():
        return {**{k: ok[k] for k in ("revisao_id", "fingerprint_sha256")}, "aprovacao_id": lab.sql("SELECT MAX(id) AS id FROM ads_canais_aprovacoes")[0]["id"]}

    _so_a_dona_age(lab, [("POST", c + "/publicar-pausada", revisao())])
    _agir(lab, c + "/publicar-pausada", revisao())
    _agir(lab, c + "/aprovar", _formulario_do_ok(lab, c))
    _so_a_dona_age(lab, [("POST", c + "/ativar", revisao()), *(("POST", c + acao, {}) for acao in ("/pausar", "/inspecionar", "/metricas"))])
