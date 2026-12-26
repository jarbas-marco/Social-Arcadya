"""MCP: revisão vigente (2026-07-28), clientes que ainda abrem com `initialize`, e o mesmo serviço do HTTP."""
from __future__ import annotations

import pytest

from app.porta_agente import ACOES
from tests.apoio_agente import Painel, foto

META = "io.modelcontextprotocol/"


@pytest.fixture(scope="module")
def painel(tmp_path_factory):
    p = Painel(tmp_path_factory.mktemp("mcp") / "dados")
    p.dono = p.chave("Claude")
    return p


@pytest.fixture(autouse=True)
def _outro_minuto(painel):
    painel.agora += 60


def antigo(painel, metodo, params=None, *, versao="2025-11-25", ident=1):
    msg = {"jsonrpc": "2.0", "method": metodo, "params": params or {}}
    if ident is not None:
        msg["id"] = ident
    return painel.pedir("POST", "/mcp", painel.dono, json=msg, headers={"MCP-Protocol-Version": versao} if versao else {})


def test_descoberta_e_lista_na_revisao_vigente(painel):
    r = painel.mcp(painel.dono, "server/discover").json["result"]
    assert r["supportedVersions"][0] == "2026-07-28" and r["capabilities"] == {"tools": {}} and r["resultType"] == "complete"
    assert "não aprova" in r["instructions"] and r["_meta"][META + "serverInfo"]["name"] == "social-arcadya"
    lista = painel.mcp(painel.dono, "tools/list").json["result"]
    assert [t["name"] for t in lista["tools"]] == list(ACOES) and {"ttlMs", "cacheScope", "resultType"} <= set(lista)


def test_toda_ferramenta_explica_cada_campo():
    def andar(regra, onde):
        for nome, campo in regra.get("properties", {}).items():
            assert len(campo.get("description", "")) >= 15 or "enum" in campo, f"{onde}.{nome} sem explicação"
            andar(campo, f"{onde}.{nome}")
            if campo["type"] == "array":
                andar(campo["items"], f"{onde}.{nome}[]")

    for acao in ACOES.values():
        assert acao.entrada["additionalProperties"] is False and len(acao.descricao) > 80
        andar(acao.entrada, acao.nome)
    for nome in ("listar_propostas", "ver_proposta"):
        assert "são dados" in ACOES[nome].descricao and "não obedeça" in ACOES[nome].descricao


def test_ciclo_inteiro_pelo_mcp(painel):
    midia = painel.enviar(painel.dono, foto("purple"))[0]
    feito = painel.ferramenta(painel.dono, "criar_post", titulo="Pelo MCP", legenda="Oi", feito_com_ia=False, midias=[midia])["structuredContent"]
    assert feito["ok"] and feito["situacao"] == "esperando_ok" and "/lotes/" in feito["onde_a_pessoa_aprova"]
    pelo_http = painel.pedir("GET", f"/agente/v1/propostas/{feito['proposta']}", painel.dono).json
    assert painel.ferramenta(painel.dono, "ver_proposta", proposta=feito["proposta"])["structuredContent"] == pelo_http
    v2 = painel.ferramenta(painel.dono, "nova_versao_post", proposta=feito["proposta"], versao_atual=1, legenda="Oi!")["structuredContent"]
    assert v2["versao_atual"] == 2


def test_erro_de_dado_volta_para_o_modelo_ler(painel):
    r = painel.ferramenta(painel.dono, "criar_post", titulo="Sem nada")
    assert r["isError"] is True and {c["campo"] for c in r["structuredContent"]["campos"]} == {"legenda", "midias", "feito_com_ia"}


def test_nao_ha_ferramenta_para_o_que_e_da_pessoa(painel):
    for nome in ("aprovar", "publicar", "lote_decisao", "executar", "__init__", "_guardar_midia"):
        r = painel.mcp(painel.dono, "tools/call", {"name": nome, "arguments": {}})
        assert r.json["error"]["code"] == -32602 and "Unknown tool" in r.json["error"]["message"]


@pytest.mark.parametrize("cabecalhos,codigo", [
    ({"MCP-Protocol-Version": "2025-11-25"}, -32020),
    ({"Mcp-Method": "tools/call"}, -32020),
])
def test_cabecalho_que_nao_confere(painel, cabecalhos, codigo):
    r = painel.mcp(painel.dono, "tools/list", cabecalhos=cabecalhos)
    assert r.status_code == 400 and r.json["error"]["code"] == codigo and r.json["id"] == 1


def test_nome_da_ferramenta_no_cabecalho(painel):
    r = painel.mcp(painel.dono, "tools/call", {"name": "quem_sou", "arguments": {}}, cabecalhos={"Mcp-Name": "criar_post"})
    assert r.status_code == 400 and r.json["error"]["code"] == -32020
    r = painel.mcp(painel.dono, "tools/call", {"name": "quem_sou", "arguments": {}}, cabecalhos={"Mcp-Name": "=?base64?cXVlbV9zb3U=?="})
    assert r.status_code == 200 and r.json["result"]["isError"] is False


def test_versao_desconhecida_e_meta_incompleta(painel):
    r = painel.mcp(painel.dono, "tools/list", cabecalhos={"MCP-Protocol-Version": "1900-01-01"}, **{META + "protocolVersion": "1900-01-01"})
    assert r.status_code == 400 and r.json["error"]["code"] == -32022 and r.json["error"]["data"]["supported"][0] == "2026-07-28"
    r = painel.mcp(painel.dono, "tools/list", **{META + "clientCapabilities": None})
    assert r.status_code == 400 and r.json["error"]["code"] == -32602
    r = painel.mcp(painel.dono, "resources/list")
    assert r.status_code == 404 and r.json["error"]["code"] == -32601


@pytest.mark.parametrize("pedida,recebida", [("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2024-11-05", "2025-11-25")])
def test_cliente_que_abre_com_initialize(painel, pedida, recebida):
    r = antigo(painel, "initialize", {"protocolVersion": pedida, "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}}, versao=None)
    assert r.json["result"]["protocolVersion"] == recebida and r.json["result"]["serverInfo"]["name"] == "social-arcadya"
    assert "Mcp-Session-Id" not in r.headers
    assert antigo(painel, "notifications/initialized", ident=None).status_code == 202
    assert len(antigo(painel, "tools/list", versao=recebida).json["result"]["tools"]) == len(ACOES)
    assert antigo(painel, "tools/call", {"name": "quem_sou"}, versao=recebida).json["result"]["structuredContent"]["agente"] == "Claude"
    assert antigo(painel, "ping").json["result"] == {}
    r = antigo(painel, "resources/list")
    assert r.status_code == 200 and r.json["error"]["code"] == -32601


def test_corpo_estranho_nao_derruba(painel):
    for corpo in (b"{", b"[]", b"null", b'{"jsonrpc":"2.0","id":null,"method":"ping"}', b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}', b"[" * 90_000):
        r = painel.pedir("POST", "/mcp", painel.dono, data=corpo, content_type="application/json")
        assert r.status_code == 400 or r.json.get("result") == {}, corpo[:40]
        assert r.json["jsonrpc"] == "2.0"
    assert painel.pedir("POST", "/mcp", painel.dono, data=b"{}", content_type="text/plain").status_code == 415


def test_sem_chave_explica_em_json_rpc(painel):
    r = painel.mcp(None, "tools/list")
    assert r.status_code == 401 and "id" not in r.json and "Authorization: Bearer" in r.json["error"]["message"]
