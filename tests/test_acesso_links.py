"""Links sem login, conexões com as redes e chamadas da Meta: cada um só abre com a própria prova."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from app import config_social
from app.auth import validar_sessao
from app.conectores import (
    GOOGLE_AUTH_URI,
    ConectorAcessoNegadoErro,
    ConectorErro,
    HttpRespConector,
    concluir_oauth_google_conector,
    iniciar_oauth_google_conector,
    salvar_app_oauth_google,
)
from app.contas import ContaAcessoErro, garantir_conta_manual_marca
from app.db import connect
from app.lotes import registrar_decisao
from app.meta_instagram import MetaInstagramErro, concluir_oauth_unificado, iniciar_oauth_unificado
from app.midia_publica import emitir_token_midia, revogar_tokens_ordem
from app.oauth_social import OAuthError, SocialOAuth
from app.ordens import criar_ordem_envio
from tests.lab_acesso import BASE, HOST, SENHA, Lab


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def _outro(caminho: str) -> str:
    """O mesmo link com o último caractere trocado."""
    return caminho[:-1] + ("0" if caminho[-1] != "0" else "1")


# --- Porta de entrada --------------------------------------------------------------------


def test_host_metodo_e_http(lab):
    c = lab.app.test_client()
    https = {"X-Forwarded-Proto": "https"}
    assert c.get("/", base_url="https://outro.exemplo.test", headers=https).status_code == 404
    assert c.put("/", base_url=BASE, headers=https).status_code == 405
    assert c.get("/entrar", base_url="http://" + HOST).status_code == 308


def test_entrada_com_origem_errada(lab):
    r = lab.tentar_login("aprovador_a", SENHA, Origin="https://golpe.exemplo.test")
    assert r.status_code == 403 and not lab.sql("SELECT 1 FROM tentativas_login")


@pytest.mark.parametrize("destino", ["//golpe.test", "https://golpe.test", "/\\golpe.test", "/\t/golpe.test", "\\\\golpe.test"])
def test_proximo_nao_sai_do_painel(lab, destino):
    r = lab.pedir("POST", "/entrar", data={"usuario": "editor_a", "senha": SENHA, "proximo": destino})
    assert r.status_code == 303 and r.headers["Location"] == "/"


def test_papel_marca_e_desativacao_valem_no_pedido_seguinte(lab):
    lote = lab.lote("a")
    ver, mudar = f"/api/lotes/{lote['lote_id']}", f"/sistema/usuarios/{lab.u['editor_a']['id']}/atualizar"
    criar = {"marca": "marca-a", "nome": "x", "url_destino": "https://a.exemplo.test/", "utm_source": "i", "utm_medium": "s", "utm_campaign": "c"}
    assert lab.pedir("GET", ver, "editor_a").status_code == 200 and lab.pedir("POST", "/trafego/utm/criar", "editor_a", criar).status_code == 303
    lab.pedir("POST", mudar, "geral", {"papel": "leitura", "ativo": "1", "marcas": ["marca-a"]})
    assert lab.pedir("POST", "/trafego/utm/criar", "editor_a", criar).status_code == 403
    lab.pedir("POST", mudar, "geral", {"papel": "leitura", "ativo": "1", "marcas": ["marca-b"]})
    assert lab.pedir("GET", ver, "editor_a").status_code == 404
    lab.pedir("POST", mudar, "geral", {"papel": "leitura", "ativo": "0", "marcas": ["marca-a"]})
    assert lab.pedir("GET", "/api/lotes", "editor_a").status_code == 401


def test_entrar_troca_o_identificador_e_o_banco_nao_guarda_o_cookie(lab):
    fixo = "A" * 43
    r = lab.tentar_login("editor_a", SENHA, Cookie=f"{lab.cfg.cookie_name}={fixo}")
    for cookie in r.headers.getlist("Set-Cookie"):
        assert fixo not in cookie and all(x in cookie for x in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/", "__Host-"))
        valor = cookie.split("=", 1)[1].split(";")[0]
        assert valor not in str(lab.sql("SELECT * FROM sessoes"))


# --- Mídia temporária --------------------------------------------------------------------


def test_midia_publica_presa_a_ordem_prazo_e_aprovacao(lab):
    lote, conta, sessao = lab.lote("a"), lab.conta("a"), lab.entrar("aprovador_a")[1]
    alvo = {"lote_id": lote["lote_id"], "revisao_id": lote["revisao_id"]}
    registrar_decisao(lab.cfg, sessao=sessao, acao="aprovar_e_publicar", **alvo)
    ordem = criar_ordem_envio(lab.cfg, sessao, peca_id=lote["peca_id"], conta_id=conta["id"], clock=lab.relogio, **alvo)["ordem"]["id"]
    arquivo = next(lab.cfg.media_dir.rglob("*.png"))

    def novo():
        emitido = emitir_token_midia(
            lab.cfg, ordem_id=ordem, revisao_id=lote["revisao_id"], storage_relpath=str(arquivo.relative_to(lab.cfg.media_dir)),
            mime_type="image/png", sha256="0" * 64, clock=lab.relogio)
        return urlsplit(emitido["url"]).path

    def abrir(caminho):
        return lab.pedir("GET", caminho, environ_overrides={"REQUEST_URI": caminho, "RAW_URI": caminho}).status_code

    link = novo()
    assert abrir(link) == 404  # a ordem ainda é só intenção
    with connect(lab.cfg.db_path) as con:
        con.execute("UPDATE ordens_envio SET status = 'reservada' WHERE id = ?", (ordem,))
    assert abrir(link) == 200
    registrar_decisao(lab.cfg, sessao=sessao, acao="pedir_ajuste", comentario="não", **alvo)
    assert abrir(link) == 404
    registrar_decisao(lab.cfg, sessao=sessao, acao="aprovar_e_publicar", **alvo)
    assert abrir(link) == 200
    revogar_tokens_ordem(lab.cfg, ordem, clock=lab.relogio)
    assert abrir(link) == 404
    link = novo()
    assert abrir(link) == 200
    linhas = len(lab.sql("SELECT 1 FROM auditoria_midia_publica"))
    assert abrir(_outro(link)) == abrir("/midia-pub/inventado") == 404
    assert len(lab.sql("SELECT 1 FROM auditoria_midia_publica")) == linhas, "link inventado gravou no banco"
    lab.agora += 1201
    assert abrir(link) == 404


# --- Link curto --------------------------------------------------------------------------


def test_link_curto_so_leva_a_destino_cadastrado(lab):
    def dados(marca, host):
        return {"marca": marca, "nome": "x", "url_destino": f"https://{host}.exemplo.test/", "utm_source": "instagram", "utm_medium": "social", "utm_campaign": "natal"}

    lab.pedir("POST", "/trafego/utm/criar", "editor_a", dados("marca-a", "a"))
    lab.pedir("POST", "/trafego/utm/criar", "editor_b", dados("marca-b", "b"))
    a, b = lab.sql("SELECT * FROM trafego_links_utm ORDER BY id")
    assert a["codigo"] != b["codigo"] and "a.exemplo.test" in lab.pedir("GET", "/ir/" + a["codigo"]).headers["Location"]
    assert lab.pedir("GET", "/ir/marca-b/" + a["codigo"]).status_code == lab.pedir("GET", "/ir/nao-existe").status_code == 404
    for destino in ("javascript:alert(1)", "//golpe.test", "data:text/html,x"):
        assert lab.pedir("POST", "/trafego/utm/criar", "editor_a", {**dados("marca-a", "a"), "url_destino": destino}).status_code == 400


# --- Chamadas da Meta --------------------------------------------------------------------


@pytest.mark.parametrize("rota", ["/meta/desautorizar", "/meta/exclusao-dados"])
def test_chamada_da_meta_exige_assinatura(tmp_path, rota):
    lab = Lab(tmp_path, SOCIAL_META_APP_SECRET="chave-de-teste")

    def assinado(corpo, chave):
        b64 = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()  # noqa: E731
        carga = b64(json.dumps(corpo).encode())
        return {"signed_request": b64(hmac.digest(chave.encode(), carga.encode(), "sha256")) + "." + carga}

    pessoa = {"user_id": "pessoa-inventada", "algorithm": "HMAC-SHA256"}
    assert lab.pedir("POST", rota, data=assinado(pessoa, "errada")).status_code == 403
    assert lab.pedir("POST", rota, data=assinado({**pessoa, "algorithm": "none"}, "chave-de-teste")).status_code == 400
    r = lab.pedir("POST", rota, data=assinado(pessoa, "chave-de-teste"))
    codigo = r.get_json()["confirmation_code"]
    assert r.status_code == 200 and len(codigo) == 24
    assert "pessoa-inventada" not in lab.pedir("GET", "/meta/exclusao-dados/" + codigo).get_data(as_text=True)


# --- Agenda em vários perfis -------------------------------------------------------------


def test_agendar_em_varios_perfis_confere_a_marca_da_peca_e_das_contas(lab):
    lote, a, b = lab.lote("a"), lab.entrar("aprovador_a")[1], lab.entrar("aprovador_b")[1]
    registrar_decisao(lab.cfg, sessao=a, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"], acao="aprovar_e_publicar")

    def contas(sessao, marca):
        return [garantir_conta_manual_marca(lab.cfg, sessao, marca_slug=marca, rede_slug="instagram", nome=n)["id"] for n in ("um", "dois")]

    da_a, da_b = contas(a, "marca-a"), contas(b, "marca-b")

    def agendar(quem, ids):
        return lab.pedir("POST", "/ordens/perfis", quem, {
            "peca_ref": f"{lote['lote_id']}:{lote['revisao_id']}:{lote['peca_id']}", "conta_id": ids, "rede": "instagram",
            "modo": "manual_assistido", "agendado_para": "2026-12-30T10:00"}).status_code

    for quem, ids in (("aprovador_b", da_a), ("aprovador_b", da_b), ("aprovador_a", da_b), ("aprovador_a", [da_a[0], da_b[0]])):
        assert agendar(quem, ids) in (400, 404) and not lab.sql("SELECT 1 FROM ordens_envio")
    assert agendar("aprovador_a", da_a) == 303 and len(lab.sql("SELECT 1 FROM ordens_envio")) == 2


# --- Conexões com as redes ---------------------------------------------------------------


def _google(lab, sessao):
    salvar_app_oauth_google(lab.cfg, client_id="123456789012-abcdefghijkl.apps.googleusercontent.com", client_secret="x" * 24, username="geral", clock=lab.relogio)
    url, prova = iniciar_oauth_google_conector(lab.cfg, sessao, marca_id=lab.a["id"], provedor="google_ga4", identificador_externo="123456789", clock=lab.relogio)
    return url, {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}, prova


def test_google_confere_pessoa_navegador_pkce_e_uso_unico(lab):
    sessao, outro, visto = lab.entrar("aprovador_a")[1], lab.entrar("aprovador_b")[1], []
    url, q, prova = _google(lab, sessao)
    assert url.startswith(GOOGLE_AUTH_URI) and q["code_challenge_method"] == "S256" and q["redirect_uri"].startswith(BASE + "/")

    def responder(metodo, destino, cabecalhos, corpo, prazo):
        visto.append(parse_qs(corpo.decode()))
        return HttpRespConector(200, b'{"refresh_token": "renovar-inventado", "access_token": "x"}', {})

    def concluir(quem, valor):
        return concluir_oauth_google_conector(lab.cfg, quem, state=q["state"], code="c", bind_nonce=valor, transport=responder, clock=lab.relogio)

    for quem, valor in ((outro, prova), (sessao, "errado"), (sessao, "")):
        with pytest.raises(ConectorErro):
            concluir(quem, valor)
    assert not visto and concluir(sessao, prova)["marca_id"] == lab.a["id"]
    desafio = base64.urlsafe_b64encode(hashlib.sha256(visto[0]["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
    assert desafio == q["code_challenge"]
    with pytest.raises(ConectorErro):
        concluir(sessao, prova)
    with pytest.raises(ConectorAcessoNegadoErro):
        iniciar_oauth_google_conector(lab.cfg, outro, marca_id=lab.a["id"], provedor="google_ga4", identificador_externo="123456789", clock=lab.relogio)


@pytest.mark.parametrize("mudanca", [{"papel": "aprovador", "marcas": ["marca-b"]}, {"papel": "editor", "marcas": ["marca-a"]}])
def test_google_nao_conclui_para_quem_perdeu_o_acesso_no_meio(lab, mudanca):
    token, sessao = lab.entrar("aprovador_a")
    _, q, prova = _google(lab, sessao)
    lab.pedir("POST", f"/sistema/usuarios/{sessao.usuario_id}/atualizar", "geral", {"ativo": "1", **mudanca})
    agora = validar_sessao(lab.cfg, token, clock=lab.relogio)
    with pytest.raises(ConectorAcessoNegadoErro):
        concluir_oauth_google_conector(lab.cfg, agora, state=q["state"], code="c", bind_nonce=prova, clock=lab.relogio,
                                       transport=lambda *a: pytest.fail("não podia trocar o código"))


def test_instagram_confere_pessoa_navegador_marca_prazo_e_uso_unico(lab):
    sessao, outro, editor = (lab.entrar(n)[1] for n in ("aprovador_a", "aprovador_b", "editor_a"))
    config_social.salvar_aplicativo_nativo("instagram-unified", "123456789012345", "a" * 32, "123456789012345", base_dir=lab.cfg.apps_dir)
    trocas = []

    class Cliente:
        def gerar_url_oauth_unificado(self, **a):
            return "https://www.facebook.com/dialog/oauth?state=" + a["state"]

        def trocar_codigo_oauth(self, **a):
            trocas.append(1)
            raise MetaInstagramErro("parou na troca")

    def iniciar():
        url, prova = iniciar_oauth_unificado(lab.cfg, sessao, marca_slug="marca-a", client=Cliente(), clock=lab.relogio)
        return url.split("state=")[1], prova

    def concluir(quem, state, prova):
        with pytest.raises((MetaInstagramErro, ContaAcessoErro)):
            concluir_oauth_unificado(lab.cfg, quem, state=state, code="c", binding_nonce=prova, client=Cliente(), clock=lab.relogio)

    (s1, p1), (s2, p2) = iniciar(), iniciar()
    for quem, state, prova in ((outro, s1, p1), (sessao, s1, p2), (sessao, s1, ""), (editor, s1, p1)):
        concluir(quem, state, prova)
    assert not trocas
    concluir(sessao, s1, p1)
    concluir(sessao, s1, p1)
    lab.agora += 3600
    concluir(sessao, s2, p2)
    assert len(trocas) == 1, "a mesma autorização foi usada duas vezes, ou depois do prazo"
    with pytest.raises(ContaAcessoErro):
        iniciar_oauth_unificado(lab.cfg, outro, marca_slug="marca-a", client=Cliente(), clock=lab.relogio)


def test_postiz_confere_sessao_marca_destino_e_uso_unico(lab):
    chave = lab.raiz / "chave-postiz"
    chave.write_text("chave-de-teste")
    chamadas = []
    destino = ["https://www.tiktok.com/v2/auth?client_key=abc123&state=" + "u" * 43 + "&redirect_uri=" + BASE + "/integrations/social/tiktok-business/"]

    def transporte(metodo, caminho, **a):
        chamadas.append(caminho)
        if caminho.startswith("/api/public/v1/social/"):
            return {"url": destino[0]}
        raise OAuthError("parou na troca")

    oauth = SocialOAuth(base="http://127.0.0.1:1", db=lab.raiz / "o.sqlite", key_path=chave, clock=lab.relogio, transport=transporte, public_url=BASE)
    minha, alheia = "a" * 40, "b" * 40
    state = parse_qs(urlsplit(oauth.iniciar("tiktok-business", minha, marca_slug="marca-a")).query)["state"][0]
    chamadas.clear()

    def terminar(sessao, autoriza):
        with pytest.raises(OAuthError):
            oauth.terminar("tiktok-business", sessao, state, "c", autorizar_marca=autoriza)
        return len(chamadas)

    assert terminar(alheia, lambda m: True) == terminar(minha, lambda m: False) == 0
    assert terminar(minha, lambda m: m == "marca-a") == 1
    assert terminar(minha, lambda m: True) == 1
    destino[0] = destino[0].replace("www.tiktok.com", "golpe.exemplo.test")
    with pytest.raises(OAuthError):
        oauth.iniciar("tiktok-business", minha, marca_slug="marca-a")
