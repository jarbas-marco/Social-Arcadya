"""Quem administra, como a sessão começa e termina, e o freio de tentativas de senha."""
from __future__ import annotations

import concurrent.futures
import re

import pytest

from app import cli
from app.auth import AuthErro, LoginBloqueado, autenticar_usuario, criar_usuario, validar_sessao
from app.db import connect
from tests.lab_acesso import SENHA, Lab

NOVA = "outra-inventada-456"
ERRADA = "errada-errada"


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def _usuario(**mudancas):
    return {"username": "nova.pessoa", "nome": "Nova", "senha": SENHA, "papel": "editor", "marcas": ["marca-a"], **mudancas}


def _cookies(resp, nome):
    return [c.split("=", 1)[1].split(";")[0] for c in resp.headers.getlist("Set-Cookie") if c.startswith(nome + "=")]


# --- Administração -----------------------------------------------------------------------


def test_aprovador_nao_se_da_outra_marca(lab):
    lote = lab.lote("a")
    ver = f"/api/lotes/{lote['lote_id']}"
    assert lab.pedir("GET", ver, "aprovador_b").status_code == 404
    eu = lab.u["aprovador_b"]["id"]
    r = lab.pedir("POST", f"/sistema/usuarios/{eu}/atualizar", "aprovador_b", {"papel": "aprovador", "ativo": "1", "marcas": ["marca-a", "marca-b"]})
    assert r.status_code == 403
    assert lab.pedir("GET", ver, "aprovador_b").status_code == 404


def test_aprovador_nao_cria_usuario_nem_marca(lab):
    assert lab.pedir("POST", "/sistema/usuarios", "aprovador_b", _usuario(papel="aprovador")).status_code == 403
    assert lab.pedir("POST", "/sistema/marcas", "aprovador_b", {"slug": "marca-c", "nome": "Marca C"}).status_code == 403
    assert not lab.sql("SELECT 1 FROM usuarios WHERE username='nova.pessoa'") and not lab.sql("SELECT 1 FROM marcas WHERE slug='marca-c'")


def test_aprovador_nao_desativa_usuario_nem_marca_alheios(lab):
    lab.pedir("POST", f"/sistema/usuarios/{lab.u['aprovador_a']['id']}/atualizar", "aprovador_b", {"papel": "leitura", "ativo": "0", "marcas": ["marca-a"]})
    lab.pedir("POST", "/sistema/marcas/marca-a/atualizar", "aprovador_b", {"ativa": "0"})
    assert lab.sql("SELECT ativo FROM usuarios WHERE username='aprovador_a'")[0]["ativo"] == 1
    assert lab.sql("SELECT ativa FROM marcas WHERE slug='marca-a'")[0]["ativa"] == 1


def test_so_o_administrador_ve_sistema(lab):
    r = lab.pedir("GET", "/sistema", "aprovador_b")
    assert r.status_code == 403 and "CANARIOA" not in r.get_data(as_text=True)
    assert 'href="/sistema"' not in lab.pedir("GET", "/", "aprovador_b").get_data(as_text=True)
    assert lab.pedir("GET", "/sistema", "geral").status_code == 200
    assert 'href="/sistema"' in lab.pedir("GET", "/", "geral").get_data(as_text=True)


def test_a_primeira_marca_ganha_o_nome_da_pessoa_e_a_nova_dispensa_identificador(lab):
    tela = lab.pedir("GET", "/sistema", "geral").get_data(as_text=True)
    assert tela.count("Mudar nome ou fuso") == len(lab.sql("SELECT 1 FROM marcas"))
    assert lab.pedir("POST", "/sistema/marcas/marca-a/atualizar", "geral", {"nome": "Doce da Ana", "fuso_horario": "America/Manaus"}).status_code == 303
    marca = lab.sql("SELECT nome, fuso_horario, ativa FROM marcas WHERE slug = 'marca-a'")[0]
    assert (marca["nome"], marca["fuso_horario"], marca["ativa"]) == ("Doce da Ana", "America/Manaus", 1)

    assert lab.pedir("POST", "/sistema/marcas", "geral", {"nome": "Pão & Açúcar da Vovó"}).status_code == 303
    assert lab.sql("SELECT nome FROM marcas WHERE slug = 'pao-acucar-da-vovo'")[0]["nome"] == "Pão & Açúcar da Vovó"
    repetida = lab.pedir("POST", "/sistema/marcas", "geral", {"nome": "Pão, açúcar da vovó"})
    assert repetida.status_code == 400 and "pao-acucar-da-vovo" in repetida.get_data(as_text=True)


@pytest.mark.parametrize("rota,dados", [
    ("/redes/instagram-unified/aplicativo", {"app_id": "123456789012345", "app_secret": "a" * 32, "config_id": "123456789012345"}),
    ("/redes/tiktok-business/verificar-dominio", {}),
    ("/conectores/oauth/google/app", {"client_id": "123456789012-abcdefghijkl.apps.googleusercontent.com", "client_secret": "x" * 24, "marca": "marca-b"}),
])
def test_aplicativo_de_rede_e_so_do_administrador(lab, rota, dados):
    assert lab.pedir("POST", rota, "aprovador_b", dados).status_code == 403
    assert lab.pedir("POST", rota, "geral", dados).status_code != 403


def test_telas_so_oferecem_o_aplicativo_a_quem_pode_salvar(tmp_path):
    lab = Lab(tmp_path, SOCIAL_POSTIZ_URL="http://postiz:5000")
    for quem, ve in (("aprovador_a", False), ("geral", True)):
        redes = lab.pedir("GET", "/redes", quem).get_data(as_text=True)
        trafego = lab.pedir("GET", "/trafego?marca=marca-a", quem).get_data(as_text=True)
        assert ('action="/redes/instagram-unified/aplicativo"' in redes) is ve
        assert ('action="/redes/tiktok-business/verificar-dominio"' in redes) is ve
        assert ('action="/conectores/oauth/google/app"' in trafego) is ve


def test_primeiro_usuario_e_administrador_e_os_outros_nao(lab):
    marcas = {u["username"]: u["administrador"] for u in lab.sql("SELECT username, administrador FROM usuarios")}
    assert marcas.pop("geral") == 1 and set(marcas.values()) == {0}


def test_ultimo_administrador_nao_sai(lab):
    eu = f"/sistema/usuarios/{lab.u['geral']['id']}/atualizar"
    base = {"papel": "aprovador", "ativo": "1", "marcas": ["marca-a", "marca-b"]}
    r = lab.pedir("POST", eu, "geral", {**base, "administrador": "0"})
    assert r.status_code == 400 and "administrador" in r.get_data(as_text=True)
    # Com outro administrador, passa. E esse outro vira o último.
    outro = f"/sistema/usuarios/{lab.u['aprovador_a']['id']}/atualizar"
    assert lab.pedir("POST", outro, "geral", {**base, "administrador": "1"}).status_code == 303
    assert lab.pedir("POST", eu, "geral", {**base, "administrador": "0"}).status_code == 303
    assert lab.pedir("GET", "/sistema", "geral").status_code == 403
    assert lab.pedir("POST", outro, "aprovador_a", {**base, "administrador": "0"}).status_code == 400
    assert lab.sql("SELECT username FROM usuarios WHERE administrador=1 AND ativo=1") == [{"username": "aprovador_a"}]


def test_administrador_desativado_nao_conta_como_ultimo(lab):
    base = {"papel": "aprovador", "marcas": ["marca-a"]}
    a = f"/sistema/usuarios/{lab.u['aprovador_a']['id']}/atualizar"
    assert lab.pedir("POST", a, "geral", {**base, "ativo": "1", "administrador": "1"}).status_code == 303
    assert lab.pedir("POST", a, "geral", {**base, "ativo": "0", "administrador": "1"}).status_code == 303
    r = lab.pedir("POST", f"/sistema/usuarios/{lab.u['geral']['id']}/atualizar", "geral", {**base, "ativo": "1", "administrador": "0"})
    assert r.status_code == 400


def test_salvar_marcas_sem_falar_de_administrador_nao_muda_a_marca(lab):
    from app.sistema import atualizar_usuario_sistema

    atualizar_usuario_sistema(lab.cfg, lab.entrar("geral")[1], alvo_usuario_id=lab.u["geral"]["id"], marcas_slugs=["marca-a"])
    assert lab.sql("SELECT administrador FROM usuarios WHERE username='geral'")[0]["administrador"] == 1


def test_criacao_de_usuario_registra_quem_criou(lab):
    assert lab.pedir("POST", "/sistema/usuarios", "geral", _usuario()).status_code == 303
    evento = lab.sql("SELECT * FROM auditoria_auth WHERE evento='usuario_criado' ORDER BY id DESC LIMIT 1")[0]
    assert "por=geral" in evento["detalhe"]


# --- Sessão ------------------------------------------------------------------------------


def _vivas(lab, quem):
    return lab.sql("SELECT 1 FROM sessoes WHERE usuario_id=? AND revogada_em IS NULL", lab.u[quem]["id"])


def test_sair_encerra_mesmo_quando_o_cookie_troca_no_pedido(lab):
    lab.entrar("aprovador_a")
    lab.agora += lab.cfg.session_renew_after_seconds + 1
    r = lab.pedir("POST", "/sair", "aprovador_a")
    assert r.status_code == 303 and not any(_cookies(r, lab.cfg.cookie_name)), "o /sair devolveu um cookie novo"
    assert not _vivas(lab, "aprovador_a")


def test_sair_por_aba_com_cookie_antigo_encerra_a_sessao_nova(lab):
    lab.entrar("aprovador_a")
    lab.agora += lab.cfg.session_renew_after_seconds + 1
    assert lab.pedir("GET", "/", "aprovador_a").status_code == 200
    lab.agora += 5
    assert lab.pedir("POST", "/sair", "aprovador_a").status_code == 303
    assert not _vivas(lab, "aprovador_a")


def test_sair_nao_derruba_outro_aparelho_da_mesma_pessoa(lab):
    lab.entrar("aprovador_a")
    outro, _ = autenticar_usuario(lab.cfg, username="aprovador_a", senha=SENHA, ip="192.0.2.2", clock=lab.relogio)
    lab.pedir("POST", "/sair", "aprovador_a")
    assert validar_sessao(lab.cfg, outro, clock=lab.relogio)


def test_sessao_tem_fim_absoluto_em_30_dias(lab):
    token, _ = lab.entrar("editor_a")
    inicio = lab.agora
    while (lab.agora - inicio) < 60 * 86400:
        lab.agora += 86400
        sessao = validar_sessao(lab.cfg, token, clock=lab.relogio)
        if sessao is None:
            break
        token = sessao.novo_cookie_token or token
    assert lab.agora - inicio == 30 * 86400


@pytest.mark.parametrize("quem", ["leitura_a", "editor_a", "aprovador_a"])
def test_cada_um_troca_a_propria_senha_e_continua_dentro(lab, quem):
    lab.entrar(quem)
    assert 'action="/minha-senha"' in lab.pedir("GET", "/minha-senha", quem).get_data(as_text=True)
    lab.agora += lab.cfg.session_renew_after_seconds + 1  # o cookie troca neste mesmo pedido
    r = lab.pedir("POST", "/minha-senha", quem, {"senha_atual": SENHA, "nova_senha": NOVA})
    assert r.status_code == 303
    cookies = _cookies(r, lab.cfg.cookie_name)
    assert len(cookies) == 1 and validar_sessao(lab.cfg, cookies[0], clock=lab.relogio)
    assert len(_vivas(lab, quem)) == 1
    assert lab.tentar_login(quem, NOVA).status_code == 303 and lab.tentar_login(quem, SENHA).status_code == 401


def test_sessao_roubada_nao_serve_para_adivinhar_a_senha_atual(lab):
    codigos = [lab.pedir("POST", "/minha-senha", "editor_a", {"senha_atual": ERRADA, "nova_senha": NOVA}).status_code for _ in range(6)]
    assert codigos == [400] * 5 + [429]
    assert lab.pedir("POST", "/minha-senha", "editor_a", {"senha_atual": SENHA, "nova_senha": NOVA}).status_code == 429


# --- Freio de tentativas -----------------------------------------------------------------


def test_cinco_erros_travam_o_endereco_e_so_ele(lab):
    assert [lab.tentar_login("aprovador_a", ERRADA, "198.51.100.7").status_code for _ in range(6)] == [401] * 4 + [429] * 2
    assert lab.tentar_login("aprovador_a", SENHA, "198.51.100.7").status_code == 429
    assert lab.tentar_login("aprovador_a", SENHA, "203.0.113.50").status_code == 303
    lab.agora += lab.cfg.lockout_window_seconds + 1
    assert lab.tentar_login("aprovador_a", SENHA, "198.51.100.7").status_code == 303


def test_endereco_ipv6_conta_pela_rede_do_cliente(lab):
    codigos = [lab.tentar_login("aprovador_a", ERRADA, f"2001:db8:1:2::{i:x}").status_code for i in range(1, 7)]
    assert codigos[-1] == 429
    assert lab.tentar_login("aprovador_a", SENHA, "2001:db8:1:3::1").status_code == 303


def test_cinquenta_erros_travam_o_usuario_em_qualquer_endereco(lab, monkeypatch):
    _senha_barata(monkeypatch)
    codigos = [lab.tentar_login("editor_a", ERRADA, f"198.51.100.{i}").status_code for i in range(1, 51)]
    assert codigos == [401] * 49 + [429]
    assert lab.tentar_login("editor_a", SENHA, "203.0.113.1").status_code == 429
    assert lab.tentar_login("leitura_a", SENHA, "203.0.113.1").status_code == 303


def test_resposta_nao_revela_se_o_usuario_existe(lab, monkeypatch):
    _senha_barata(monkeypatch)
    respostas = []
    for base, nome in ((0, "aprovador_a"), (100, "nao.existe")):
        mesmo = [lab.tentar_login(nome, ERRADA, f"198.51.100.{base + 1}") for _ in range(6)]
        varios = [lab.tentar_login(nome, ERRADA, f"198.51.100.{base + i}") for i in range(2, 60)]
        respostas.append([(r.status_code, r.get_data(as_text=True).replace(nome, "U")) for r in mesmo + varios])
    assert respostas[0] == respostas[1]


def test_navegador_conhecido_entra_mesmo_com_a_conta_sob_ataque(lab, monkeypatch):
    _senha_barata(monkeypatch)
    nome = lab.cfg.cookie_name + "_aparelho"
    aparelho = _cookies(lab.tentar_login("editor_a", SENHA, "203.0.113.1"), nome)[0]
    for i in range(1, 51):
        lab.tentar_login("editor_a", ERRADA, f"198.51.100.{i}")
    assert lab.tentar_login("editor_a", SENHA, "203.0.113.1").status_code == 429
    assert lab.tentar_login("editor_a", SENHA, "203.0.113.1", Cookie=f"{nome}={aparelho}").status_code == 303
    # A marca vale só para quem ela nasceu, não aceita alteração e tem o próprio limite de cinco.
    for outro in ("aprovador_a", "editor_a"):
        valor = aparelho if outro == "aprovador_a" else aparelho[:-1] + ("0" if aparelho[-1] != "0" else "1")
        for i in range(60, 111):
            lab.tentar_login("aprovador_a", ERRADA, f"198.51.100.{i}")
        assert lab.tentar_login(outro, SENHA, "203.0.113.1", Cookie=f"{nome}={valor}").status_code == 429
    codigos = [lab.tentar_login("editor_a", ERRADA, "203.0.113.1", Cookie=f"{nome}={aparelho}").status_code for _ in range(6)]
    assert codigos == [401] * 4 + [429] * 2


def test_cabecalho_so_vale_de_proxy_declarado(tmp_path, monkeypatch):
    """Sem proxy declarado, quem ataca não ganha um endereço novo escrevendo o cabeçalho."""
    _senha_barata(monkeypatch)
    lab = Lab(tmp_path, SOCIAL_PROXIES_CONFIAVEIS="")
    direto = {"environ_overrides": {"REMOTE_ADDR": "198.51.100.7", "wsgi.url_scheme": "https"}}
    codigos = [
        lab.pedir("POST", "/entrar", data={"usuario": f"alvo{i}", "senha": ERRADA}, headers={"X-Forwarded-For": f"203.0.113.{i}", "CF-Connecting-IP": f"203.0.113.{i}"}, **direto).status_code
        for i in range(6)
    ]
    assert codigos == [401] * 4 + [429] * 2


def test_proxy_declarado_vale_o_ultimo_endereco_que_ele_escreveu(lab):
    """O que vem antes na lista, ou em outro cabeçalho, foi escrito por quem pediu."""
    codigos = [
        lab.tentar_login("aprovador_a", ERRADA, f"203.0.113.{i}, 198.51.100.7", **{"CF-Connecting-IP": f"203.0.113.{i}"}).status_code
        for i in range(6)
    ]
    assert codigos == [401] * 4 + [429] * 2


def test_endereco_compartilhado_nao_tranca_com_cinco_mas_tem_freio(tmp_path, monkeypatch):
    """No Docker sem proxy, todo mundo chega do mesmo endereço interno."""
    _senha_barata(monkeypatch)
    lab = Lab(tmp_path, SOCIAL_PROXIES_CONFIAVEIS="")

    def tentar(usuario, senha, cookie=""):
        return lab.pedir("POST", "/entrar", data={"usuario": usuario, "senha": senha}, headers={"Cookie": cookie},
                         environ_overrides={"REMOTE_ADDR": "172.30.0.1", "wsgi.url_scheme": "https"})

    nome = lab.cfg.cookie_name + "_aparelho"
    dono = _cookies(tentar("geral", SENHA), nome)[0]
    assert {tentar("aprovador_a", ERRADA).status_code for _ in range(6)} == {401}
    assert tentar("aprovador_a", SENHA).status_code == 303 and tentar("geral", SENHA).status_code == 303
    # Uma senha em muitos nomes também para, em 50.
    codigos = [tentar(f"nome{i}", ERRADA).status_code for i in range(44)]
    assert codigos == [401] * 43 + [429]
    assert tentar("geral", SENHA).status_code == 429
    assert tentar("geral", SENHA, f"{nome}={dono}").status_code == 303


def test_tentativas_ao_mesmo_tempo_nao_passam_do_limite(lab, monkeypatch):
    import app.auth as auth

    conferidas = []
    real = auth.verificar_hash_senha
    monkeypatch.setattr(auth, "verificar_hash_senha", lambda h, s: conferidas.append(1) or real(h, s))

    def uma(_):
        try:
            autenticar_usuario(lab.cfg, username="editor_a", senha=ERRADA, ip="198.51.100.9", clock=lab.relogio)
        except LoginBloqueado:
            return "bloqueado"
        except AuthErro:
            return "erro"

    with concurrent.futures.ThreadPoolExecutor(10) as grupo:
        list(grupo.map(uma, range(20)))
    assert len(conferidas) == 5


def test_quem_tem_a_maquina_libera_a_entrada(lab, monkeypatch, capsys):
    for _ in range(5):
        lab.tentar_login("aprovador_a", ERRADA, "198.51.100.7")
    for chave, valor in lab.env.items():
        monkeypatch.setenv(chave, valor)
    assert cli.main(["liberar-entrada"]) == 0
    assert lab.tentar_login("aprovador_a", SENHA, "198.51.100.7").status_code == 303


def test_painel_mostra_quem_esta_travado_e_salvar_libera(lab, monkeypatch):
    _senha_barata(monkeypatch)
    for i in range(1, 51):
        lab.tentar_login("editor_a", ERRADA, f"198.51.100.{i}")
    assert "Entrada travada" in lab.pedir("GET", "/sistema", "geral").get_data(as_text=True)
    r = lab.pedir("POST", f"/sistema/usuarios/{lab.u['editor_a']['id']}/atualizar", "geral", {"papel": "editor", "ativo": "1", "marcas": ["marca-a"]})
    assert r.status_code == 303 and lab.tentar_login("editor_a", SENHA, "203.0.113.9").status_code == 303


def test_banco_nao_guarda_endereco_nem_usuario_digitado_nas_tentativas(lab):
    lab.tentar_login("nome.digitado", ERRADA, "198.51.100.77")
    linhas = str(lab.sql("SELECT * FROM tentativas_login"))
    assert "198.51.100.77" not in linhas and "nome.digitado" not in linhas and re.search(r"[0-9a-f]{64}", linhas)


def _senha_barata(monkeypatch):
    """Os testes de contagem fazem dezenas de tentativas; o scrypt verdadeiro só os deixaria lentos."""
    import app.auth as auth

    monkeypatch.setattr(auth, "_dummy_scrypt", lambda senha: None)
    monkeypatch.setattr(auth, "verificar_hash_senha", lambda _hash, senha: senha == SENHA)
