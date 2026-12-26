"""O agente propõe e lê. Só mexe no que é dele, e versão nova derruba o ok."""
from __future__ import annotations

import io
import threading

import pytest

from app import agentes, porta_agente
from app.agentes import PEDIDOS_POR_MINUTO
from app.contas import garantir_conta_manual_marca
from app.estudio import atualizar_direitos_ativo, salvar_peca_estudio
from app.ordens import criar_ordem_envio
from tests.apoio_agente import BASE, Painel, chave_da_tela, foto


@pytest.fixture
def painel(tmp_path):
    return Painel(tmp_path / "dados")


# --- Chave ---


def test_chave_aparece_uma_vez_e_fica_so_o_resumo(painel):
    tela = painel.clicar("/agentes/criar", nome="Claude da loja", marca="cafe-aurora")
    chave = chave_da_tela(tela.text)
    assert tela.headers["Cache-Control"].startswith("private, no-store")
    assert chave not in painel.abrir("/agentes").text
    assert "Claude da loja" in painel.abrir("/agentes").text and "nunca usada" in painel.abrir("/agentes").text
    for arquivo in painel.cfg.state_dir.rglob("*"):
        if arquivo.is_file():
            assert chave.encode() not in arquivo.read_bytes(), arquivo.name
    r = painel.pedir("GET", "/agente/v1/eu", chave)
    assert r.json["agente"] == "Claude da loja" and r.json["marca"]["nome"] == "Café Aurora"
    assert "Set-Cookie" not in r.headers
    assert "último uso em" in painel.abrir("/agentes").text


def test_trocar_e_revogar_param_a_chave_na_hora(painel):
    antiga = painel.chave()
    proposta = painel.post(antiga)["proposta"]
    ident = painel.sql("SELECT id FROM agentes_chaves")[0]["id"]
    nova = chave_da_tela(painel.clicar(f"/agentes/{ident}/trocar").text)
    assert painel.pedir("GET", "/agente/v1/eu", antiga).status_code == 401
    assert painel.pedir("GET", f"/agente/v1/propostas/{proposta}", nova).json["proposta"] == proposta
    codigo = agentes.abrir_envio(painel.cfg, agentes.reconhecer(painel.cfg, nova))
    assert painel.clicar(f"/agentes/{ident}/revogar").status_code == 200
    assert painel.pedir("GET", "/agente/v1/eu", nova).status_code == 401
    assert painel.pedir("POST", "/agente/v1/midias", codigo, data={"arquivo": (io.BytesIO(foto()), "a.png")}).status_code == 401


def test_marca_desativada_cala_a_chave(painel):
    chave = painel.chave()
    painel.sql("UPDATE marcas SET ativa = 0 WHERE slug = 'cafe-aurora'")
    assert painel.pedir("GET", "/agente/v1/eu", chave).status_code == 401


def test_tela_agentes_e_so_do_administrador(painel):
    from app.auth import autenticar_usuario, criar_usuario
    from tests.apoio_agente import SENHA

    criar_usuario(painel.cfg.db_path, username="edu", nome="Edu", senha=SENHA, papel="editor", marcas_slugs=["cafe-aurora"])
    token, sessao = autenticar_usuario(painel.cfg, username="edu", senha=SENHA, ip="127.0.0.1")
    navegador = painel.app.test_client()
    navegador.set_cookie(painel.cfg.cookie_name, token, domain="127.0.0.1")
    assert navegador.get("/agentes", base_url=BASE).status_code == 403
    r = navegador.post("/agentes/criar", base_url=BASE, headers={"Origin": BASE}, data={"csrf_token": sessao.csrf_token, "nome": "X1", "marca": "cafe-aurora"})
    assert r.status_code == 403 and painel.sql("SELECT COUNT(*) FROM agentes_chaves")[0][0] == 0


@pytest.mark.parametrize("nome", ["", "a", "x" * 41, "<script>", "agente:ana"])
def test_nome_ruim_volta_com_explicacao(painel, nome):
    r = painel.clicar("/agentes/criar", nome=nome, marca="cafe-aurora")
    assert r.status_code == 400 and "Dê um nome de 2 a 40 caracteres" in r.text


def test_nome_repetido_na_mesma_marca(painel):
    painel.chave("Claude")
    assert "Já existe um agente" in painel.clicar("/agentes/criar", nome="claude", marca="cafe-aurora").text
    assert painel.clicar("/agentes/criar", nome="claude", marca="horta-viva").status_code == 200


def test_limite_por_minuto_e_por_chave(painel):
    chave, outra = painel.chave("Um"), painel.chave("Dois")
    painel.agora = 1_800_000_000 // 60 * 60 + 10
    for _ in range(PEDIDOS_POR_MINUTO):
        assert painel.pedir("GET", "/agente/v1/eu", chave).status_code == 200
    r = painel.pedir("GET", "/agente/v1/eu", chave)
    assert r.status_code == 429 and r.headers["Retry-After"] == "50" and "Espere 50 segundos" in r.json["como_corrigir"]
    assert painel.pedir("GET", "/agente/v1/eu", outra).status_code == 200
    painel.agora += 60
    assert painel.pedir("GET", "/agente/v1/eu", chave).status_code == 200


# --- Post ---


def test_post_nasce_esperando_ok_e_marcado_com_o_agente(painel):
    chave = painel.chave("Claude da loja")
    r = painel.post(chave, quando_sugerido="2030-03-15T09:00", redes=["instagram"])
    assert r["situacao"] == "esperando_ok" and "espera o ok da pessoa" in r["estado"]
    endereco = r["onde_a_pessoa_aprova"]
    assert endereco.startswith(BASE + "/lotes/")
    for tela in ("/", endereco.removeprefix(BASE)):
        assert "Proposto por Claude da loja" in painel.abrir(tela).text
    visto = painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json
    assert visto["conteudo"]["legenda"] == "Saiu agora do forno."
    assert visto["conteudo"]["quando_sugerido"] == "2030-03-15T09:00:00-03:00"
    assert visto["versao_atual_feita_por"] == "você"
    for tabela in ("ordens_envio", "intencoes_publicacao", "aprovacoes_peca", "decisoes_lote"):
        assert painel.sql(f"SELECT COUNT(*) FROM {tabela}")[0][0] == 0


def test_sem_conta_ligada_o_agente_sabe_que_nao_sai_sozinho(painel):
    chave = painel.chave()
    novo = painel.post(chave)
    assert "Instagram" in novo["falta_ligar_conta"] and "não sai sozinho" in novo["falta_ligar_conta"]
    painel.sql(
        "INSERT INTO contas_sociais (marca_id, rede_slug, provedor, postiz_id, nome, criado_em, atualizado_em)"
        " VALUES (1, 'instagram', 'instagram-unified', 'mig_1', 'Café', '', '')"
    )
    assert "falta_ligar_conta" not in painel.pedir("GET", f"/agente/v1/propostas/{novo['proposta']}", chave).json


def test_repetir_o_pedido_nao_duplica(painel):
    chave = painel.chave()
    midias = painel.enviar(chave, foto())
    assert painel.enviar(chave, foto()) == midias
    primeiro, segundo = painel.post(chave, midias=midias), painel.post(chave, midias=midias)
    assert segundo["proposta"] == primeiro["proposta"] and segundo["repetido"] is True
    assert painel.post(chave, midias=midias, pedido="outra vez")["proposta"] != primeiro["proposta"]
    assert painel.sql("SELECT COUNT(*) FROM lotes")[0][0] == 2


def test_dois_pedidos_iguais_ao_mesmo_tempo_viram_um(painel):
    chave = painel.chave()
    corpo = {"titulo": "Junto", "legenda": "Igual", "feito_com_ia": False, "midias": painel.enviar(chave, foto())}
    respostas = []

    def mandar():
        respostas.append(painel.app.test_client().post("/agente/v1/posts", base_url=BASE, json=corpo, headers={"Authorization": f"Bearer {chave}"}))

    linhas = [threading.Thread(target=mandar) for _ in range(4)]
    [t.start() for t in linhas]
    [t.join() for t in linhas]
    assert sorted(r.status_code for r in respostas) == [200, 200, 200, 201]
    assert painel.sql("SELECT COUNT(*) FROM lotes")[0][0] == 1


@pytest.mark.parametrize("tipo", ["post", "anuncio"])
def test_queda_no_meio_nao_duplica(painel, monkeypatch, tipo):
    chave = painel.chave()
    dados = painel.dados_anuncio(chave) if tipo == "anuncio" else {"titulo": "Um", "legenda": "Dois", "feito_com_ia": False, "midias": painel.enviar(chave, foto())}
    with monkeypatch.context() as m:
        m.setattr(porta_agente.Porta, "_anotar", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("queda")))
        r = painel.pedir("POST", f"/agente/v1/{tipo}s", chave, json=dados)
        assert r.status_code == 500 and "não duplica" in r.json["como_corrigir"] and "queda" not in r.text
    tabela = "lotes" if tipo == "post" else "anuncios_campanhas"
    assert painel.sql(f"SELECT COUNT(*) FROM {tabela}")[0][0] == 1
    assert painel.pedir("POST", f"/agente/v1/{tipo}s", chave, json=dados).status_code == 201
    assert painel.sql(f"SELECT COUNT(*) FROM {tabela}")[0][0] == 1


def test_ajuste_pedido_chega_ao_agente_e_a_versao_nova_volta_a_esperar(painel):
    chave = painel.chave()
    r = painel.post(chave)
    lote = int(r["onde_a_pessoa_aprova"].rsplit("/", 1)[1])
    rev = painel.sql("SELECT revisao_atual_id AS id FROM lotes")[0]["id"]
    painel.clicar(f"/lotes/{lote}/decisao", revisao_id=rev, acao="pedir_ajuste", comentario="Tira a palavra forno")
    lista = painel.pedir("GET", "/agente/v1/propostas?situacao=ajuste_pedido", chave).json["propostas"]
    assert [p["proposta"] for p in lista] == [r["proposta"]] and lista[0]["ultimo_comentario"]["texto"] == "Tira a palavra forno"
    nova = painel.pedir("POST", f"/agente/v1/posts/{r['proposta']}/versoes", chave, json={"versao_atual": 1, "legenda": "Saiu agora."})
    assert nova.status_code == 201 and nova.json["versao_atual"] == 2 and nova.json["situacao"] == "esperando_ok"
    assert "o_ok_caiu" not in nova.json
    conteudo = painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json["conteudo"]
    assert conteudo["legenda"] == "Saiu agora." and conteudo["titulo"] == "Bolo de fubá" and len(conteudo["midias"]) == 1


def test_versao_nova_derruba_o_ok_e_avisa(painel):
    chave = painel.chave()
    r = painel.post(chave)
    lote, rev = painel.sql("SELECT id, revisao_atual_id FROM lotes")[0]
    painel.clicar(f"/lotes/{lote}/decisao", revisao_id=rev, acao="aprovar_sem_publicar")
    assert painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json["situacao"] == "aprovado"
    caminho = f"/agente/v1/posts/{r['proposta']}/versoes"
    igual = painel.pedir("POST", caminho, chave, json={"versao_atual": 1, "legenda": "Saiu agora do forno."}).json
    assert igual["situacao"] == "aprovado" and "Nada mudou" in igual["aviso"]
    nova = painel.pedir("POST", caminho, chave, json={"versao_atual": 1, "legenda": "Saiu agora do forno!"}).json
    assert nova["o_ok_caiu"] is True and nova["situacao"] == "esperando_ok" and "precisa aprovar de novo" in nova["aviso"]
    # Voltar ao texto que tinha ok também nasce sem ok.
    volta = painel.pedir("POST", caminho, chave, json={"versao_atual": 2, "legenda": "Saiu agora do forno."}).json
    assert volta["versao_atual"] == 3 and volta["situacao"] == "esperando_ok"


def test_depois_de_autorizado_o_agente_nao_mexe(painel):
    chave = painel.chave()
    r = painel.post(chave)
    lote, rev = painel.sql("SELECT id, revisao_atual_id FROM lotes")[0]
    peca = painel.sql("SELECT id FROM lote_pecas")[0]["id"]
    painel.clicar(f"/lotes/{lote}/decisao", revisao_id=rev, acao="aprovar_sem_publicar")
    conta = garantir_conta_manual_marca(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", rede_slug="instagram", nome="cafe")
    criar_ordem_envio(painel.cfg, painel.pessoa, lote_id=lote, revisao_id=rev, peca_id=peca, conta_id=conta["id"], agendado_para="2030-01-01T10:00", opcoes={})
    nova = painel.pedir("POST", f"/agente/v1/posts/{r['proposta']}/versoes", chave, json={"versao_atual": 1, "legenda": "Outra"})
    assert nova.status_code == 409 and nova.json["erro"] == "ja_autorizado"
    assert painel.sql("SELECT COUNT(*) FROM lote_revisoes")[0][0] == 1


def test_nao_passa_por_cima_de_mudanca_da_pessoa(painel):
    chave = painel.chave()
    r = painel.post(chave)
    codigo = painel.sql("SELECT codigo FROM lotes")[0]["codigo"]
    salvar_peca_estudio(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", lote_codigo=codigo, codigo_peca="P01", titulo="Da pessoa", redes=["instagram"], legenda_padrao="Texto dela")
    nova = painel.pedir("POST", f"/agente/v1/posts/{r['proposta']}/versoes", chave, json={"versao_atual": 1, "legenda": "Meu"})
    assert nova.status_code == 409 and nova.json["erro"] == "versao_velha"
    visto = painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json
    assert visto["versao_atual_feita_por"] == "uma pessoa, no painel" and visto["conteudo"]["legenda"] == "Texto dela"


# --- Só o que é dele ---


def test_um_agente_nao_ve_nem_muda_o_do_outro(painel):
    dono, vizinho, de_fora = painel.chave("Dono"), painel.chave("Vizinho"), painel.chave("Fora", "horta-viva")
    r = painel.post(dono)
    midia = painel.enviar(dono, foto("red"))[0]
    for chave in (vizinho, de_fora):
        assert painel.pedir("GET", "/agente/v1/propostas", chave).json["propostas"] == []
        visto = painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave)
        inexistente = painel.pedir("GET", "/agente/v1/propostas/9999", chave)
        assert visto.status_code == inexistente.status_code == 404
        assert visto.json["erro"] == inexistente.json["erro"]
        assert painel.pedir("POST", f"/agente/v1/posts/{r['proposta']}/versoes", chave, json={"versao_atual": 1, "legenda": "x"}).status_code == 404
        usou = painel.pedir("POST", "/agente/v1/posts", chave, json={"titulo": "a", "legenda": "b", "feito_com_ia": False, "midias": [midia]})
        assert usou.status_code == 400 and usou.json["erro"] == "midia_nao_encontrada"


def test_enviar_o_mesmo_arquivo_nao_libera_direitos(painel):
    um, dois = painel.chave("Um"), painel.chave("Dois")
    painel.enviar(um, foto())
    ativo = painel.sql("SELECT id FROM ativos_midia")[0]["id"]
    atualizar_direitos_ativo(painel.cfg, painel.pessoa, ativo_id=ativo, status_direitos="restrito", expira_em="2026-01-01")
    r = painel.pedir("POST", "/agente/v1/midias", dois, data={"arquivo": (io.BytesIO(foto()), "x.png")})
    assert "não liberado" in r.json["midias"][0]["aviso"]
    assert tuple(painel.sql("SELECT status_direitos, expira_em FROM ativos_midia")[0]) == ("restrito", "2026-01-01")


# --- Mídia ---


def test_codigo_de_envio_so_envia_e_vence(painel):
    chave = painel.chave()
    r = painel.ferramenta(chave, "preparar_envio_de_midia")["structuredContent"]
    codigo = r["comando"].split("Bearer ")[1].split('"')[0]
    assert codigo.startswith("sae_") and chave not in str(r) and r["comando"].endswith("/agente/v1/midias")
    enviado = painel.pedir("POST", "/agente/v1/midias", codigo, data={"arquivo": (io.BytesIO(foto()), "a.png")})
    assert enviado.status_code == 201
    assert painel.post(chave, midias=[enviado.json["midias"][0]["midia"]])["situacao"] == "esperando_ok"
    assert painel.pedir("GET", "/agente/v1/eu", codigo).status_code == 403
    assert painel.mcp(codigo, "tools/list").status_code == 403
    painel.agora += agentes.ENVIO_VALE_SEGUNDOS + 1
    assert painel.pedir("POST", "/agente/v1/midias", codigo, data={"arquivo": (io.BytesIO(foto()), "a.png")}).status_code == 401


@pytest.mark.parametrize("dados,erro", [
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script/></svg>", "arquivo_nao_aceito"),
    (b"", "arquivo_nao_aceito"),
    (b"GIF89a" + b"\0" * 40, "arquivo_nao_aceito"),
    (foto()[:120], "arquivo_quebrado"),
])
def test_arquivo_ruim_e_recusado_e_nada_do_envio_entra(painel, dados, erro):
    r = painel.pedir("POST", "/agente/v1/midias", painel.chave(), data={"arquivo": [(io.BytesIO(foto()), "boa.png"), (io.BytesIO(dados), "ruim.png")]})
    assert r.status_code == 400 and r.json["erro"] == erro and "PNG, JPG ou WEBP" in r.json["como_corrigir"]
    assert painel.sql("SELECT COUNT(*) FROM ativos_midia")[0][0] == 0


def test_imagem_grande_demais(painel, monkeypatch):
    monkeypatch.setattr(porta_agente, "MAX_IMAGEM_BYTES", 100)
    r = painel.pedir("POST", "/agente/v1/midias", painel.chave(), data={"arquivo": (io.BytesIO(foto()), "a.png")})
    assert r.status_code == 413 and r.json["erro"] == "arquivo_grande"


# --- Erro ensina ---


def test_erro_lista_tudo_o_que_faltou_com_o_formato(painel):
    r = painel.pedir("POST", "/agente/v1/anuncios", painel.chave(), json={"nome": "X", "teto_total_reais": "150", "objetivo": "curtidas", "verba": 1})
    campos = {c["campo"]: c for c in r.json["campos"]}
    assert r.status_code == 400 and {"link", "inicio", "fim", "pecas", "trata_de_assunto_sensivel", "teto_total_reais", "objetivo", "verba"} <= set(campos)
    assert "https://" in campos["link"]["formato_aceito"] and "AAAA-MM-DDTHH:MM" in campos["fim"]["formato_aceito"]
    assert campos["objetivo"]["formato_aceito"] == "um destes: trafego, vendas, leads, instalacoes"
    assert r.json["estado"].startswith("Nada foi gravado")


@pytest.mark.parametrize("mudanca,trecho", [
    ({"quando_sugerido": "amanhã"}, "inválida"),
    ({"quando_sugerido": "2020-01-01T10:00"}, "já passou"),
    ({"quando_sugerido": "2030-01-01"}, "precisa ter hora"),
    ({"formato": "carrossel"}, "não combina"),
    ({"legenda": "a" * 2201}, "2201 caracteres"),
    ({"legenda": "#a " * 31}, "31 hashtags"),
    ({"legenda": "texto\u202eodiurbnoc"}, "caractere invisível"),
    ({"legendas_por_rede": {"linkedin": "oi"}}, "não está em “redes”"),
])
def test_post_errado_explica(painel, mudanca, trecho):
    chave = painel.chave()
    corpo = {"titulo": "T", "legenda": "L", "feito_com_ia": False, "midias": painel.enviar(chave, foto()), **mudanca}
    r = painel.pedir("POST", "/agente/v1/posts", chave, json=corpo)
    assert r.status_code == 400 and trecho in r.json["estado"] and r.json["como_corrigir"]
    assert painel.sql("SELECT COUNT(*) FROM lotes")[0][0] == 0


# --- Anúncio ---


def test_anuncio_nasce_rascunho_com_teto_e_prazo(painel):
    chave = painel.chave("Claude")
    r = painel.anuncio(chave)
    assert r["situacao"] == "esperando_ok" and "nada gasta" in r["estado"] and "página da Meta" in r["falta_a_pessoa"]
    camp = painel.sql("SELECT c.status, c.meta_campaign_id, r.orcamento_centavos FROM anuncios_campanhas c JOIN anuncios_revisoes r ON r.id = c.revisao_atual_id")[0]
    assert tuple(camp) == ("rascunho", None, 15000)
    for tela in ("/anuncios?marca=cafe-aurora", r["onde_a_pessoa_aprova"].removeprefix(BASE)):
        assert "Proposto por Claude" in painel.abrir(tela).text
    for tabela in ("anuncios_aprovacoes", "anuncios_operacoes"):
        assert painel.sql(f"SELECT COUNT(*) FROM {tabela}")[0][0] == 0
    assert painel.anuncio(chave)["repetido"] is True


def test_assunto_sensivel_e_recusado(painel):
    chave = painel.chave()
    r = painel.pedir("POST", "/agente/v1/anuncios", chave, json=painel.dados_anuncio(chave, trata_de_assunto_sensivel=True))
    assert r.status_code == 400 and r.json["erro"] == "assunto_sensivel"
    feito = painel.anuncio(chave)
    r = painel.pedir("POST", f"/agente/v1/anuncios/{feito['proposta']}/versoes", chave, json={"versao_atual": 1, "link": "https://a.example/vagas"})
    assert r.status_code == 400 and "trata_de_assunto_sensivel" in r.json["estado"]


def test_recado_no_anuncio_e_versao_que_derruba_o_ok(painel):
    chave = painel.chave()
    r = painel.anuncio(chave)
    camp = int(r["onde_a_pessoa_aprova"].rsplit("/", 1)[1])
    assert painel.clicar(f"/agentes/propostas/{r['proposta']}/recado", texto="Baixa o teto").status_code == 303
    visto = painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json
    assert visto["situacao"] == "ajuste_pedido" and visto["comentarios"][0]["texto"] == "Baixa o teto"
    assert "Baixa o teto" in painel.abrir(f"/anuncios/{camp}").text
    caminho = f"/agente/v1/anuncios/{r['proposta']}/versoes"
    v2 = painel.pedir("POST", caminho, chave, json={"versao_atual": 1, "teto_total_reais": 100}).json
    assert v2["versao_atual"] == 2 and v2["situacao"] == "esperando_ok"
    rev = painel.sql("SELECT revisao_atual_id FROM anuncios_campanhas")[0][0]
    painel.sql(
        "INSERT INTO anuncios_aprovacoes (campanha_id, revisao_id, fingerprint_sha256, acao, conta_id, marca_id, pagina_id, orcamento_centavos,"
        " inicio_iso, fim_iso, variantes_count, aprovado_por_usuario_id, aprovado_por_username, aprovado_em)"
        " SELECT campanha_id, id, fingerprint_sha256, 'publicar_pausada', '', 1, '', orcamento_centavos, inicio_iso, fim_iso, 1, 1, 'ana', criado_em"
        " FROM anuncios_revisoes WHERE id = ?", rev,
    )
    assert painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json["situacao"] == "aprovado"
    painel.agora += 24 * 3600
    assert painel.pedir("GET", f"/agente/v1/propostas/{r['proposta']}", chave).json["situacao"] == "esperando_ok"
    painel.agora -= 24 * 3600
    v3 = painel.pedir("POST", caminho, chave, json={"versao_atual": 2, "teto_total_reais": 90}).json
    assert v3["o_ok_caiu"] is True and v3["situacao"] == "esperando_ok"
    assert painel.sql("SELECT invalidada_motivo FROM anuncios_aprovacoes")[0][0] == "revisao_substituida"


def test_anuncio_que_ja_foi_para_a_meta_e_so_da_pessoa(painel):
    chave = painel.chave()
    r = painel.anuncio(chave)
    painel.sql("UPDATE anuncios_campanhas SET status = 'pausada', meta_campaign_id = '123456'")
    nova = painel.pedir("POST", f"/agente/v1/anuncios/{r['proposta']}/versoes", chave, json={"versao_atual": 1, "teto_total_reais": 900})
    assert nova.status_code == 409 and "só da pessoa" in nova.json["estado"]
    assert painel.sql("SELECT COUNT(*) FROM anuncios_revisoes")[0][0] == 1


def test_regras_da_marca_chegam_so_ao_agente_dela(painel):
    painel.clicar("/agentes/regras", marca="cafe-aurora", texto="Nunca prometer prazo.")
    meu = painel.pedir("GET", "/agente/v1/regras", painel.chave()).json
    outro = painel.pedir("GET", "/agente/v1/regras", painel.chave("Fora", "horta-viva")).json
    assert meu["regras"] == "Nunca prometer prazo." and outro["regras"] == ""
    assert meu["anuncio"]["objetivos"]["trafego"]["botoes"][0] == "LEARN_MORE"


def test_arquivo_grande_so_com_chave_boa(painel):
    chave = painel.chave()
    codigo = agentes.abrir_envio(painel.cfg, agentes.reconhecer(painel.cfg, chave), clock=lambda: painel.agora)

    def pode(caminho: str, segredo: str) -> bool:
        return any(f("POST", caminho, {"authorization": f"Bearer {segredo}"}, None) for f in painel.app.extensions["envio_autorizado"])

    assert pode("/agente/v1/midias", chave) and pode("/agente/v1/midias", codigo)
    assert not pode("/agente/v1/midias", "sag_" + "A" * 43) and not pode("/agente/v1/midias", "")
    assert not pode("/estudio/salvar", chave) and not pode("/mcp", chave)
    painel.agora += agentes.ENVIO_VALE_SEGUNDOS + 1
    assert not pode("/agente/v1/midias", codigo)
