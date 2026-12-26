"""Percorre todas as rotas do painel, com todos os papéis e com gente de outra marca.

Criou uma rota? Decida quem entra e escreva em ROTAS. Sem isso, `test_toda_rota_tem_decisao_de_acesso`
falha; com a decisão errada, falham os outros.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import re
import sqlite3

import pytest
from werkzeug.routing import IntegerConverter, Map, Rule

from app.anuncios_canais import criar_rascunho_canal
from app.anuncios_meta import criar_rascunho_campanha, registrar_midia_anuncio
from app.conectores import registrar_conector
from app.db import connect
from app.estudio import salvar_peca_estudio
from app.lotes import registrar_decisao
from app.meta_instagram import MetaInstagramClient
from app.ordens import criar_ordem_envio
from app.revisao_externa import criar_link_revisao_externa
from app.trafego import criar_link_utm
from tests import test_anuncios_canais as canais
from tests.lab_acesso import HOST, Lab, png

# Quem pode usar cada rota. Os papéis acumulam: aprovador faz o que editor faz, que faz o que leitura faz.
#   livre          sem login: ou é pública, ou confere o próprio token ou assinatura
#   retorno        chegada de uma rede social: sem login só mostra uma página de confirmação
#   pessoal        qualquer pessoa com login, só sobre ela mesma
#   leitura, editor, aprovador   dentro das marcas da pessoa
#   confirmacao    aprovador, e só com a prova que nasceu no começo da conexão com a rede
#   verba          aprovador que também pode liberar verba naquela conta (provado em test_acesso_anuncios.py)
#   administrador  cuida da instalação inteira
#   agente         só com chave de agente; login de pessoa não abre
ROTAS = {
    "livre": """
        assinatura_publica entrar meta_desautorizar meta_exclusao_dados meta_status_exclusao midia_publica_assinada
        privacidade redirecionar_link_curto revisao_externa_decidir_route revisao_externa_midia_route
        revisao_externa_page saude static_studio_css termos trocar_idioma""",
    "retorno": """
        conectores_retorno_oauth_google_route retorno_oauth retorno_oauth_instagram_unified retorno_oauth_tiktok""",
    "pessoal": "minha_senha_page minha_senha_route sair",
    "leitura": """
        agenda anuncio_canal_detalhe_pagina anuncio_detalhe_pagina
        anuncios_canal_pagina anuncios_midia_route anuncios_pagina api_agenda api_anuncio_canal_detalhe
        api_anuncio_detalhe api_anuncios_canal_config api_anuncios_canal_painel api_anuncios_config
        api_anuncios_painel api_lote_detalhe api_lotes api_ordens api_redes api_relatorio_semanal api_trafego_painel
        estudio_page lote_arquivo lote_detalhe lote_srt marca_detalhe painel_inicio relatorios_pagina
        trafego_pagina""",
    "editor": """
        anuncio_adicionar_variante_route anuncio_canal_editar_route anuncio_canal_metricas_route
        anuncio_canal_validar_route anuncio_editar_route anuncio_insights_route
        anuncio_remover_variante_route anuncios_canal_criar_route anuncios_criar_route estudio_direitos_route
        estudio_salvar_route agentes_recado marca_importar_lote
        relatorios_perfil_social_route trafego_criar_utm_route trafego_gerar_utm_peca_route trafego_importar_route
        trafego_remover_utm_route trafego_salvar_orcamento_route""",
    "aprovador": """
        agenda_decisao_peca agendar_perfis_route anuncio_aprovar_route anuncio_canal_aprovar_route
        anuncio_canal_ativar_route anuncio_canal_conter_pai_route anuncio_canal_pausar_route anuncio_pausar_route
        anuncio_canal_inspecionar_pai_route anuncio_canal_inspecionar_route anuncio_inspecionar_route
        anuncio_publicar_pausada_route cancelar_ordem_route conectores_iniciar_oauth_google_route
        conectores_registrar_route conectores_remover_route conectores_sincronizar_route criar_ordem_route
        decidir_atrasada_route executar_ordem_route iniciar_oauth iniciar_oauth_instagram_unified lote_decisao
        publicacao recibo_manual_route reconciliar_ordem_route redes redes_criar_conta_manual
        redes_instagram_unified_token redes_vincular_conta registrar_remocao_story_route
        trafego_atribuir_campanha_route anuncio_encerrar_route lote_criar_link_revisao_route lote_revogar_link_revisao_route""",
    "confirmacao": """
        confirmar_ads_google_samesite confirmar_ads_tiktok_samesite confirmar_oauth_postiz confirmar_oauth_tiktok""",
    "verba": """
        ads_consentir_canal anuncio_aceitar_botao_route anuncio_aplicar_ajuste_route anuncio_ativar_route
        anuncio_canal_publicar_pausada_route anuncios_ativos_pagina anuncios_canal_atribuir_route
        anuncios_canal_desautorizar_credencial_route anuncios_canal_salvar_credencial_route
        anuncios_canal_testar_credencial_route anuncios_cobranca_pagina anuncios_desautorizar_credencial_route
        anuncios_desvincular_pagina_route anuncios_salvar_credencial_route anuncios_testar_credencial_route
        anuncios_vincular_pagina_route""",
    "administrador": """
        conectores_salvar_oauth_google_app preparar_assinatura salvar_app_instagram_unified
        sistema_atualizar_marca_route sistema_atualizar_usuario_route sistema_criar_marca_route
        sistema_criar_usuario_route sistema_page sistema_responder_aviso_route
        agentes_tela agentes_revogar agentes_trocar agentes_criar agentes_regras
        anuncios_verba_page anuncios_verba_salvar_route redes_testar_midia_route""",
    "agente": """
        agente_criar_anuncio agente_criar_post agente_listar agente_mcp agente_midias agente_quem_sou agente_regras
        agente_ver agente_versao_anuncio agente_versao_post""",
}
DECISAO = {rota: quem for quem, rotas in ROTAS.items() for rota in rotas.split()}
NIVEL = {"leitura": 0, "editor": 1, "aprovador": 2, "confirmacao": 2, "verba": 2, "administrador": 3, "agente": 4}
# Além do papel, dependem de algo que este laboratório não tem, e a recusa pode vir por isso. A prova de quem
# consegue fica em outro teste: conta de anúncio ligada, em test_acesso_anuncios.py.
SEM_CONTROLE_AQUI = {"agentes_recado", "anuncio_canal_validar_route"}
VOLATEIS = {"sessoes", "auditoria_auth", "tentativas_login"}


class LabRotas(Lab):
    def extras(self):
        self.rede = []

        def transporte(*a, **k):
            self.rede.append("conector")
            raise OSError("sem rede")

        def fabrica(*a, **k):
            self.rede.append("anuncio")
            raise RuntimeError("sem rede")

        def graph(*a, **k):
            self.rede.append("instagram")
            return 400, b'{"error": {"message": "sem rede"}}'

        return {"meta_client": MetaInstagramClient(transport=graph, clock=self.relogio), "conector_transport": transporte, "meta_ads_api_factory": fabrica, "google_ads_factory": fabrica, "tiktok_ads_factory": fabrica}


def semear(lab) -> dict:
    """Uma coisa de cada tipo na marca A. Devolve os identificadores que as rotas pedem."""
    cfg, relogio, A = lab.cfg, lab.relogio, lab.a["id"]
    s = lab.entrar("aprovador_a")[1]
    lote, conta = lab.lote("a"), lab.conta("a")
    lab.lote("b")
    lab.conta("b")
    v = {"lote_id": lote["lote_id"], "revisao_id": lote["revisao_id"], "peca_id": lote["peca_id"], "conta_id": conta["id"],
         "codigo": "P01", "codigo_peca": "P01", "idx": 0, "indice": 0, "variante_id": 1, "usuario_id": lab.u["leitura_a"]["id"]}
    da_revisao = {k: v[k] for k in ("lote_id", "revisao_id")}
    v["jti"] = criar_link_revisao_externa(cfg, s, lote_id=v["lote_id"], destinatario_nome="CANARIOA pessoa", clock=relogio)["jti"]
    registrar_decisao(cfg, sessao=s, acao="aprovar_e_publicar", **da_revisao)
    v["ordem_id"] = criar_ordem_envio(cfg, s, peca_id=v["peca_id"], conta_id=conta["id"], clock=relogio, **da_revisao)["ordem"]["id"]
    v["pendente"] = lab.lote("a", "lote-2")
    v["link_id"] = criar_link_utm(cfg.db_path, marca_id=A, nome="CANARIOA link", url_destino="https://canarioa.exemplo.test/", utm_source="instagram",
                                  utm_medium="social", utm_campaign="canarioa", clock=relogio)["id"]
    salvar_peca_estudio(cfg, s, marca_slug="marca-a", lote_codigo="est-1", lote_nome="CANARIOA est", codigo_peca="E01", titulo="CANARIOA est",
                        redes=["instagram"], legenda_padrao="CANARIOA", arquivos_upload=[("canarioa.png", png("red"))])
    v["ativo_id"] = lab.sql("SELECT id FROM ativos_midia")[0]["id"]
    registrar_conector(cfg, marca_id=A, provedor="plausible_web", nome="CANARIOA conector", identificador_externo="canarioa.exemplo.test",
                       modo_auth="api_key", segredo_payload={"api_key": "x" * 30}, clock=relogio)
    v["conector_id"] = lab.sql("SELECT id FROM conectores_integracao")[0]["id"]
    midia = registrar_midia_anuncio(cfg, s, marca_slug="marca-a", nome_arquivo="canarioa.png", data=png("blue", (600, 600)), clock=relogio)
    v["midia_id"] = midia["id"]
    v["campanha_id"] = criar_rascunho_campanha(
        cfg, s, marca_slug="marca-a", nome="CANARIOA campanha", objetivo="trafego", url_destino="https://canarioa.exemplo.test/",
        orcamento_centavos=10000, inicio="2026-12-28T10:00", fim="2027-01-05T10:00", clock=relogio,
        variantes=[{"nome": "v1", "mensagem": "CANARIOA msg", "titulo": "CANARIOA", "cta": "LEARN_MORE", "midia_id": midia["id"], "capa_midia_id": None}],
    )["campanha_id"]
    for rede, detalhes in (("google", canais._detalhes_google_ok()), ("tiktok", canais._detalhes_tiktok_ok())):
        v[rede] = criar_rascunho_canal(
            cfg, s, canal=rede + "_ads", marca_slug="marca-a", nome="CANARIOA " + rede, url_destino="https://canarioa.exemplo.test/",
            teto_centavos=100000, inicio="2026-12-28T00:00:00", fim="2027-01-05T23:59:59", detalhes=detalhes, clock=relogio)["campanha_id"]
    _semear_o_resto(lab, A)
    v["vinculo_id"] = lab.sql("SELECT id FROM meta_ads_paginas_produto")[0]["id"]
    return v


def _semear_o_resto(lab, marca_id):
    """Tabela com marca e ainda vazia ganha uma linha CANARIOA, montada pelo desenho da própria tabela.

    Tabela com regra que este palpite não atende fica em `lab.sem_semente` e pede uma semente própria.
    """
    lab.sem_semente = []
    with connect(lab.cfg.db_path) as con:
        for tabela, sql in con.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%'").fetchall():
            cols = con.execute(f"PRAGMA table_info({tabela})").fetchall()
            chave = next((k for k in ("marca_id", "marca_origem_id", "marca_dona_id") if k in [c[1] for c in cols]), None)
            if not chave or con.execute(f"SELECT 1 FROM {tabela} WHERE {chave}=?", (marca_id,)).fetchone():
                continue
            externas = {f[3]: (f[2], f[4] or "id") for f in con.execute(f"PRAGMA foreign_key_list({tabela})")}
            vals = {}
            for _, nome, tipo, obrigatorio, padrao, pk in (tuple(c) for c in cols):
                opcoes = re.search(rf"\b{nome}\b[^,]*?CHECK\s*\(\s*{nome}\s+IN\s*\(\s*'?([^',)]+)", sql, re.S)
                if nome.startswith("marca_") and nome.endswith("_id"):
                    vals[nome] = marca_id
                elif (pk and "INT" in tipo) or (padrao is not None and "TEXT" not in tipo):
                    continue
                elif opcoes:
                    vals[nome] = opcoes[1]
                elif nome in externas:
                    alvo, coluna = externas[nome]
                    achado = con.execute(f"SELECT {coluna} FROM {alvo} LIMIT 1").fetchone()
                    if achado:
                        vals[nome] = achado[0]
                elif not obrigatorio and "TEXT" not in tipo:
                    continue
                elif "TEXT" not in tipo:
                    vals[nome] = 1
                elif nome.endswith("_json"):
                    vals[nome] = "{}"
                elif nome in ("data", "inicio", "fim"):
                    vals[nome] = "2026-12-20"
                elif "mes" in nome:
                    vals[nome] = "2026-12"
                elif nome.endswith("_em") or nome == "quando":
                    if obrigatorio:
                        vals[nome] = "2026-12-20T10:00:00Z"
                elif padrao in (None, "''"):
                    vals[nome] = f"CANARIOA-{tabela}-{nome}"
            try:
                con.execute(f"INSERT INTO {tabela} ({','.join(vals)}) VALUES ({','.join('?' for _ in vals)})", list(vals.values()))
            except sqlite3.IntegrityError:
                lab.sem_semente.append(tabela)


def despejo(lab) -> dict:
    """Tudo o que importa no banco e nos arquivos privados, para comparar antes e depois."""
    fora = {}
    with connect(lab.cfg.db_path) as con:
        for (tabela,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite%'").fetchall():
            if tabela not in VOLATEIS:
                fora[tabela] = {json.dumps(dict(r), sort_keys=True, default=str) for r in con.execute(f"SELECT * FROM {tabela}")}
    fora["#arquivos"] = {
        f"{p.name}:{hashlib.sha256(p.read_bytes()).hexdigest()[:12]}"
        for pasta in (lab.cfg.config_dir, lab.cfg.apps_dir) for p in pasta.rglob("*") if p.is_file()
    }
    return fora


def mudou(antes, depois) -> dict:
    return {t: (depois.get(t, set()) - antes[t], antes[t] - depois.get(t, set())) for t in antes if antes[t] != depois.get(t, set())}


def _toca_a_marca_a(lab, mudancas) -> list:
    achados = []
    for tabela, (novas, sumidas) in mudancas.items():
        for linha in novas | sumidas:
            if tabela == "#arquivos":
                achados.append((tabela, linha))
                continue
            dado = json.loads(linha)
            dona = dado.get("marca_id", dado.get("marca_origem_id", dado.get("marca_dona_id")))
            if dona == lab.a["id"] or "canarioa" in linha.lower() or (dona is None and linha in sumidas):
                achados.append((tabela, linha[:160]))
    return achados


def formulario(rota, v, marca) -> dict:
    """Corpo plausível, para o pedido de quem pode chegar até a ação."""
    ref = f"{v['lote_id']}:{v['revisao_id']}:{v['peca_id']}"
    campanha = {"nome": "novo nome", "url_destino": "https://x.exemplo.test/", "orcamento_reais": "50,00", "teto_reais": "1000,00", "inicio": "2026-12-28", "fim": "2027-01-06"}
    conta = {"conta_id": "act_12345"}
    utm = {"nome": "l", "url_destino": "https://x.exemplo.test/", "utm_source": "i", "utm_medium": "social", "utm_campaign": "c1"}
    especifico = {
        "agenda_decisao_peca": {"acao": "aprovar", "voltar_agenda": "/agenda"},
        "lote_decisao": {"acao": "pedir_ajuste", "comentario": "mudar isto"},
        "marca_importar_lote": {"pacote": (io.BytesIO(b"nao-zip"), "l.zip")},
        "criar_ordem_route": {"peca_ref": ref, "conta_id": v["conta_id"], "acao": "", "agendado_para": ""},
        "agendar_perfis_route": {"peca_ref": ref, "conta_id": v["conta_id"], "rede": "instagram", "modo": "automatico", "agendado_para": "2026-12-30T10:00"},
        "decidir_atrasada_route": {"decisao": "cancelar"},
        "recibo_manual_route": {"rede_url": "https://www.instagram.com/p/ABC123/", "observacao": "x"},
        "registrar_remocao_story_route": {"removido_no_instagram": "sim", "recibo": "x"},
        "redes_criar_conta_manual": {"rede": "kwai", "nome": "perfil x"},
        "redes_vincular_conta": {"rede": "instagram", "postiz_id": "acc-a"},
        "redes_instagram_unified_token": {"access_token": "x" * 60, "ig_user_id": "17841400000000001"},
        "relatorios_perfil_social_route": {"conta_id": v["conta_id"], "seguidores": "10", "data": "2026-12-22"},
        "trafego_atribuir_campanha_route": {**conta, "campanha_id": "1202", "marca_destino": marca},
        "trafego_criar_utm_route": {**utm, "lote_id": v["lote_id"]},
        "trafego_gerar_utm_peca_route": {"lote_id": v["lote_id"], "peca_id": v["peca_id"], "rede": "instagram", "url_destino": "https://x.exemplo.test/"},
        "trafego_importar_route": {"tipo": "midia", "plataforma": "meta_ads", "arquivo": (io.BytesIO(b"x"), "a.csv")},
        "trafego_salvar_orcamento_route": {"mes_ref": "2027-01", "orcamento_reais": "10"},
        "conectores_iniciar_oauth_google_route": {"provedor": "google_ga4", "identificador_externo": "123456789"},
        "conectores_registrar_route": {"provedor": "plausible_web", "nome": "n", "identificador_externo": "z.exemplo.test", "segredo_token": "k" * 30},
        "estudio_salvar_route": {"lote_codigo": "est-1", "lote_nome": "n", "codigo_peca": "E01", "titulo": "novo", "redes": "instagram", "legenda_padrao": "l",
                                 "ativos_ids": v["ativo_id"], "arquivos": (io.BytesIO(png()), "n.png")},
        "estudio_direitos_route": {"status_direitos": "expirado", "titular_direitos": "x"},
        "lote_criar_link_revisao_route": {"destinatario_nome": "Alguem"},
        "anuncios_salvar_credencial_route": {**conta, "access_token": "x" * 60, "nome": "n"},
        "anuncios_testar_credencial_route": conta,
        "anuncios_desautorizar_credencial_route": {**conta, "confirmar_desautorizacao": "1"},
        "anuncios_vincular_pagina_route": {**conta, "marca_produto": marca, "pagina_id": "100200300400500", "pagina_nome": "p"},
        "anuncios_criar_route": {**campanha, "objetivo": "trafego", "inicio": "2026-12-28T10:00", "fim": "2027-01-06T10:00", "v1_nome": "v",
                                 "v1_mensagem": "m", "v1_titulo": "t", "v1_midia": (io.BytesIO(png("red", (600, 600))), "a.png")},
        "anuncio_editar_route": {"nome": "novo nome"},
        "anuncio_adicionar_variante_route": {"nome": "v2", "mensagem": "m", "titulo": "t", "midia": (io.BytesIO(png("pink", (600, 600))), "a.png")},
        "anuncio_canal_editar_route": {"nome": "novo nome"},
        "anuncios_canal_criar_route": campanha,
        "anuncios_canal_atribuir_route": {"campanha_id": "1", "marca_destino": marca},
        "anuncio_canal_conter_pai_route": {"confirmar_contencao": "1"},
        "anuncio_aprovar_route": {"acao": "publicar_pausada", "confirmar_explicitamente": "1", "marca_slug": marca},
        "minha_senha_route": {"senha_atual": "errada-errada", "nova_senha": "outra-inventada-1"},
        "conectores_salvar_oauth_google_app": {"client_id": "123456789012-abcdefghijkl.apps.googleusercontent.com", "client_secret": "x" * 24},
        "salvar_app_instagram_unified": {"app_id": "123456789012345", "app_secret": "a" * 32, "config_id": "123456789012345"},
        "preparar_assinatura": {"assinatura": (io.BytesIO(b"tiktok-developers-site-verification=abc"), "tiktokabcdef.txt")},
        "sistema_responder_aviso_route": {"aviso": "senha:inventado"},
        "sistema_criar_marca_route": {"slug": "marca-nova", "nome": "Marca nova"},
        "sistema_atualizar_marca_route": {"ativa": "0"},
        "sistema_criar_usuario_route": {"username": "pessoa.nova", "nome": "Nova", "senha": "senha-inventada-9", "papel": "editor", "marcas": "marca-a"},
        "sistema_atualizar_usuario_route": {"papel": "editor", "ativo": "1", "marcas": "marca-a"},
    }
    dados = {"marca": marca, "revisao_id": v["revisao_id"], **especifico.get(rota, {})}
    if rota == "agenda_decisao_peca" or rota.startswith(("anuncio_canal", "anuncios_canal")):
        dados.pop("revisao_id")
    return dados


def pedidos(lab, v):
    """(nome, rota, método, endereço) com os identificadores da marca A."""
    mapa = lab.app.url_map.bind(HOST, url_scheme="https")
    for regra in sorted(lab.app.url_map.iter_rules(), key=lambda r: r.rule):
        for metodo in sorted(regra.methods & {"GET", "POST"}):
            for canal in ("google", "tiktok") if "canal_slug" in regra.arguments else (None,):
                fixos = {
                    "canal_slug": canal, "campanha_id": v[canal] if canal else v["campanha_id"], "slug": "marca-a", "marca_slug": "marca-a",
                    "rede": "google", "p": "threads" if "integrations" in regra.rule else "instagram-standalone",
                }
                inteiro = {a for a in regra.arguments if isinstance(regra._converters[a], IntegerConverter)}
                valores = {a: fixos.get(a, v.get(a, 1 if a in inteiro else "x" * 12)) for a in regra.arguments}
                if regra.endpoint == "agenda_decisao_peca":
                    valores = {k: v["pendente"][k] for k in ("lote_id", "revisao_id", "peca_id")}
                yield f"{metodo} {regra.rule}" + (f" [{canal}]" if canal else ""), regra.endpoint, metodo, mapa.build(regra.endpoint, valores, method=metodo)


def mandar(lab, v, rota, metodo, url, quem, marca):
    if metodo == "GET":
        q = {} if marca is None else {"marca": marca}
        if rota == "estudio_page":
            q["lote_id"] = v["lote_id"]
        if rota == "publicacao":
            q |= {"peca_ref": f"{v['lote_id']}:{v['revisao_id']}:{v['peca_id']}", "conta_id": v["conta_id"]}
        return lab.pedir("GET", url, quem, query_string=q)
    dados = formulario(rota, v, marca or "")
    if marca is None:
        dados.pop("marca")
    return lab.pedir("POST", url, quem, dados)


@pytest.fixture(scope="module")
def cena(tmp_path_factory):
    lab = LabRotas(tmp_path_factory.mktemp("rotas"))
    v = semear(lab)
    for nome in lab.u:
        lab.entrar(nome)
    foto = sqlite3.connect(":memory:")
    with sqlite3.connect(lab.cfg.db_path) as origem:
        origem.backup(foto)
    publicador = copy.deepcopy({k: w for k, w in vars(lab.pub).items() if isinstance(w, (dict, list, set))})

    def voltar():
        destino = sqlite3.connect(lab.cfg.db_path)
        foto.backup(destino)
        destino.close()
        vars(lab.pub).update(copy.deepcopy(publicador))
        for p in lab.cfg.apps_dir.glob("*"):
            p.unlink()
        lab.rede.clear()

    return lab, v, voltar


def _texto(resp) -> str:
    return resp.get_data(as_text=True).lower() if resp.mimetype.startswith(("text", "application/json")) else ""


def test_toda_rota_tem_decisao_de_acesso(cena):
    lab, _, _ = cena
    existentes = {r.endpoint for r in lab.app.url_map.iter_rules()}
    assert existentes - DECISAO.keys() == set(), "rota nova sem decisão: escreva em ROTAS quem pode usar"
    assert DECISAO.keys() - existentes == set(), "decisão sobre rota que não existe mais"
    assert sum(len(r.split()) for r in ROTAS.values()) == len(DECISAO), "rota com duas decisões"


def test_rota_nova_sem_decisao_e_barrada(cena):
    """O próprio alarme funciona: uma rota inventada aparece como sem decisão."""
    lab, _, _ = cena
    mapa = Map([r.empty() for r in lab.app.url_map.iter_rules()] + [Rule("/inventada", endpoint="rota_inventada")])
    assert {r.endpoint for r in mapa.iter_rules()} - DECISAO.keys() == {"rota_inventada"}


def test_sem_login_nenhuma_rota_abre(cena):
    lab, v, voltar = cena
    antes, falhas = despejo(lab), []
    for nome, rota, metodo, url in pedidos(lab, v):
        r = lab.pedir(metodo, url, data=formulario(rota, v, "marca-a") if metodo == "POST" else None)
        if DECISAO[rota] in ("livre", "retorno"):
            if "canarioa" in _texto(r) or (metodo == "GET" and mudou(antes, despejo(lab))):
                falhas.append((nome, r.status_code))
        elif r.status_code not in (303, 401, 403) or (r.status_code == 303 and not r.headers["Location"].startswith("/entrar")):
            falhas.append((nome, r.status_code))
        elif mudou(antes, despejo(lab)):
            falhas.append((nome, "mudou o banco"))
        voltar()
    assert not falhas, "\n".join(map(str, falhas))


def test_papel_abaixo_do_minimo_nao_faz_nada(cena):
    """E quem tem o papel passa: se a tabela exigir mais, ou menos, do que a rota exige, também falha."""
    lab, v, voltar = cena
    antes, falhas = despejo(lab), []
    for nome, rota, metodo, url in pedidos(lab, v):
        minimo = DECISAO[rota]
        if minimo in ("livre", "retorno", "pessoal"):
            continue
        for papel in ("leitura", "editor", "aprovador"):
            r = mandar(lab, v, rota, metodo, url, papel + "_a", "marca-a")
            mudancas = mudou(antes, despejo(lab))
            pode = NIVEL[papel] >= NIVEL[minimo]
            recusas = (401, 403, 404) if rota in SEM_CONTROLE_AQUI else (401, 403)
            if not pode and (r.status_code not in recusas or mudancas or lab.rede):
                falhas.append((nome, papel, r.status_code, "agiu sem poder", sorted(mudancas), lab.rede[:1]))
            if pode and r.status_code == 403 and minimo in ("leitura", "editor", "aprovador") and rota not in SEM_CONTROLE_AQUI:
                falhas.append((nome, papel, "tem o papel e não passou", re.sub(r"<[^>]+>|\s+", " ", _texto(r).rpartition("<main")[2])[:160]))
            if metodo == "GET" and mudancas:
                falhas.append((nome, papel, "abrir a página mudou o banco", sorted(mudancas)))
            if r.status_code >= 500:
                falhas.append((nome, papel, "erro 500"))
            voltar()
        if minimo == "administrador":
            r = mandar(lab, v, rota, metodo, url, "geral", "marca-a")
            if r.status_code == 403 or r.status_code >= 500:
                falhas.append((nome, "administrador não passou", r.status_code))
            voltar()
    assert not falhas, "\n".join(map(str, falhas))


def test_quem_e_de_outra_marca_nao_ve_nem_muda_nada(cena):
    lab, v, voltar = cena
    antes, falhas, total = despejo(lab), [], 0
    for nome, rota, metodo, url in pedidos(lab, v):
        if DECISAO[rota] in ("livre", "pessoal"):
            continue
        for papel in ("aprovador_b", "editor_b", "leitura_b"):
            for marca in ("marca-a", "marca-b", None):
                total += 1
                r = mandar(lab, v, rota, metodo, url, papel, marca)
                viu = "canarioa" in _texto(r) or (r.status_code == 200 and not r.mimetype.startswith(("text", "application/json")))
                mexeu = _toca_a_marca_a(lab, mudou(antes, despejo(lab)))
                if viu or mexeu or r.status_code >= 500:
                    falhas.append((nome, papel, marca, r.status_code, "viu" if viu else "", mexeu[:2]))
                voltar()
    assert not falhas, "\n".join(map(str, falhas))
    assert total > 900


def test_administrador_sem_a_marca_nao_ve_o_conteudo_dela(cena):
    """Cuidar da instalação não é ler a marca: para isso é preciso se dar o acesso, o que fica registrado."""
    lab, v, voltar = cena
    with connect(lab.cfg.db_path) as con:
        con.execute("UPDATE usuarios SET administrador = 1 WHERE username = 'aprovador_b'")
    r = lab.pedir("GET", f"/lotes/{v['lote_id']}", "aprovador_b")
    lista = lab.pedir("GET", "/api/lotes", "aprovador_b")
    voltar()
    assert r.status_code == 404 and "canarioa" not in _texto(lista)


def test_todo_envio_com_login_exige_origem_e_token(cena):
    lab, v, voltar = cena
    antes, falhas, total = despejo(lab), [], 0
    meu, de_outro = lab.entrar("aprovador_a")[1].csrf_token, lab.entrar("editor_a")[1].csrf_token
    casos = [({"Origin": "https://golpe.exemplo.test"}, meu), ({"Origin": "null"}, meu), ({"Origin": ""}, meu), ({}, ""), ({}, de_outro)]
    for nome, rota, metodo, url in pedidos(lab, v):
        if metodo != "POST" or DECISAO[rota] in ("livre", "agente"):
            continue
        total += 1
        for cabecalhos, token in casos:
            r = lab.pedir("POST", url, "aprovador_a", {**formulario(rota, v, "marca-a"), "csrf_token": token}, csrf=False, headers=cabecalhos)
            if r.status_code != 403:
                falhas.append((nome, cabecalhos, bool(token), r.status_code))
        if mudou(antes, despejo(lab)):
            falhas.append((nome, "mudou o banco"))
            voltar()
    assert not falhas, "\n".join(map(str, falhas))
    assert total > 60
