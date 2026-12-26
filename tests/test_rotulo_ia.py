"""Rótulo de IA: quem propõe responde, a pessoa vê antes do ok, mudar derruba o ok, e a rede recebe."""
from __future__ import annotations

import hashlib
import io
import json
import re

import pytest

from app import demonstracao
from app.db import connect, init_db
from app.estudio import salvar_peca_estudio
from app.lotes import LoteValidacaoErro, importar_lote, registrar_decisao
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador, conectar_por_token
from app.ordens import OPCOES_VIDEO_TIKTOK, OrdemValidacaoErro, _montar_settings_postiz, criar_ordem_envio, processar_ordens
from app.publicador import RoteadorPublicador
from app.redes_catalogo import obter_rede
from tests.apoio_agente import Painel, foto
from tests.apoio_casa import TOKEN_IG, MetaSimulada, cfg_de_casa, entrar

MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomVIDEO_DE_TESTE"
COM, SEM = "Vai com o rótulo de IA", "Vai sem rótulo de IA."


@pytest.fixture
def painel(tmp_path):
    return Painel(tmp_path / "dados")


def salvar(painel, **campos) -> dict:
    dados = {"titulo": "Pão", "redes": ["instagram"], "legenda_padrao": "Saiu agora.", "lote_codigo": "fornada", "codigo_peca": "P01", **campos}
    if "arquivos_upload" not in dados and not painel.sql("SELECT 1 FROM lotes WHERE codigo = ?", dados["lote_codigo"]):
        dados["arquivos_upload"] = [("a.png", foto())]
    return salvar_peca_estudio(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", **dados)


def aprovar(painel, feito: dict) -> None:
    registrar_decisao(painel.cfg, sessao=painel.pessoa, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], acao="aprovar_sem_publicar")


def atual(painel, lote_id: int) -> tuple[int, str, int]:
    return tuple(painel.sql(
        "SELECT r.numero, r.status, p.feito_com_ia FROM lotes l JOIN lote_revisoes r ON r.id = l.revisao_atual_id"
        " JOIN lote_pecas p ON p.revisao_id = r.id WHERE l.id = ?", lote_id)[0])


# --- O campo e a versão ---


def test_banco_antigo_ganha_o_campo_e_as_pecas_ficam_sem_rotulo(painel):
    feito = salvar(painel)
    painel.sql("ALTER TABLE lote_pecas DROP COLUMN feito_com_ia")
    init_db(painel.cfg.db_path)
    assert atual(painel, feito["lote_id"]) == (1, "aguardando_decisao", 0)


def test_marcar_e_desmarcar_criam_versao_e_o_ok_cai(painel):
    feito = salvar(painel)
    for versao, marcado in ((2, True), (3, False), (4, True)):
        aprovar(painel, feito)
        feito = salvar(painel, feito_com_ia=marcado)
        assert atual(painel, feito["lote_id"]) == (versao, "aguardando_decisao", int(marcado)), "voltar atrás também é versão nova"
        tela = painel.abrir(f"/lotes/{feito['lote_id']}").text
        assert "O ok caiu porque o rótulo de IA mudou" in tela
    assert salvar(painel, feito_com_ia=True)["idempotente"], "salvar sem mudar nada não derruba nada"
    assert atual(painel, feito["lote_id"])[0] == 4


def test_a_chave_so_aparece_quando_e_verdadeira(painel):
    """As versões que já existem guardam o hash de antes: um campo novo com “false” mudaria todos."""
    salvar(painel)
    salvar(painel, feito_com_ia=True)
    sem, com = (json.loads(r["manifesto_json"]) for r in painel.sql("SELECT manifesto_json FROM lote_revisoes ORDER BY numero"))
    assert "feito_com_ia" not in sem["pecas"][0] and com["pecas"][0]["feito_com_ia"] is True
    del com["pecas"][0]["feito_com_ia"]
    assert com == sem


def test_mexer_num_post_do_pacote_nao_tira_o_rotulo_do_outro(painel):
    salvar(painel, feito_com_ia=True)
    feito = salvar(painel, codigo_peca="P02", arquivos_upload=[("b.png", foto("orange"))])
    pecas = painel.sql("SELECT codigo_peca, feito_com_ia FROM lote_pecas WHERE revisao_id = ? ORDER BY ordem", feito["revisao_id"])
    assert [tuple(p) for p in pecas] == [("P01", 1), ("P02", 0)]


def manifesto(pasta, **peca):
    pasta.mkdir(exist_ok=True)
    (pasta / "a.png").write_bytes(foto())
    corpo = {"codigo": "P01", "titulo": "Pão", "redes": ["instagram"], "caption": "Oi", "file": "a.png", "sha256": hashlib.sha256(foto()).hexdigest(), **peca}
    (pasta / "manifesto-tecnico.json").write_text(json.dumps({"marca": "cafe-aurora", "codigo": "zip", "pecas": [corpo]}), encoding="utf-8")
    return pasta


def test_por_arquivo_o_campo_entra_e_so_aceita_verdadeiro_ou_falso(painel, tmp_path):
    feito = importar_lote(painel.cfg, manifesto(tmp_path / "m"))
    assert atual(painel, feito["lote_id"]) == (1, "aguardando_decisao", 0)
    assert importar_lote(painel.cfg, manifesto(tmp_path / "m", feito_com_ia=False))["idempotente"], "dizer “não” não muda o hash"
    importar_lote(painel.cfg, manifesto(tmp_path / "m", feito_com_ia=True))
    assert atual(painel, feito["lote_id"]) == (2, "aguardando_decisao", 1)
    with pytest.raises(LoteValidacaoErro, match="feito_com_ia"):
        importar_lote(painel.cfg, manifesto(tmp_path / "m", feito_com_ia="false"))


# --- O agente responde ---


def test_agente_tem_de_dizer_por_http_e_por_mcp(painel):
    chave = painel.chave()
    corpo = {"titulo": "Bolo", "legenda": "Oi", "midias": painel.enviar(chave, foto())}
    r = painel.pedir("POST", "/agente/v1/posts", chave, json=corpo)
    assert r.status_code == 400 and "feito_com_ia: faltou" in r.json["estado"]
    assert "confundir com real" in r.json["campos"][0]["formato_aceito"]
    assert painel.ferramenta(chave, "criar_post", **corpo)["isError"] is True
    assert painel.pedir("POST", "/agente/v1/posts", chave, json={**corpo, "feito_com_ia": "sim"}).status_code == 400
    assert painel.sql("SELECT COUNT(*) FROM lotes")[0][0] == 0
    for valor in (True, False):
        feito = painel.post(chave, feito_com_ia=valor)
        assert painel.pedir("GET", f"/agente/v1/propostas/{feito['proposta']}", chave).json["conteudo"]["feito_com_ia"] is valor


def test_versao_nova_do_agente_mantem_o_que_estava(painel):
    chave = painel.chave()
    feito = painel.post(chave, feito_com_ia=True)
    lote = int(feito["onde_a_pessoa_aprova"].rsplit("/", 1)[1])

    def versao(numero: int, **campos) -> dict:
        return painel.pedir("POST", f"/agente/v1/posts/{feito['proposta']}/versoes", chave, json={"versao_atual": numero, **campos}).json

    versao(1, legenda="Outro texto.")
    assert atual(painel, lote) == (2, "aguardando_decisao", 1)
    assert "Nada mudou" in versao(2, feito_com_ia=True)["aviso"]
    aprovar(painel, {"lote_id": lote, "revisao_id": painel.sql("SELECT revisao_atual_id FROM lotes WHERE id = ?", lote)[0][0]})
    assert versao(2, feito_com_ia=False)["o_ok_caiu"] is True
    assert atual(painel, lote) == (3, "aguardando_decisao", 0)


# --- A pessoa vê ---


def test_no_estudio_a_caixa_guarda_e_volta_marcada(painel):
    campos = {"marca": "cafe-aurora", "titulo": "Pão", "redes": "instagram", "legenda_padrao": "Oi", "feito_com_ia": "1"}
    assert "Feito com IA e parece real" in painel.abrir("/estudio?marca=cafe-aurora").text
    marcada = re.compile(r'name="feito_com_ia" value="1" checked')
    sem_foto = painel.clicar("/estudio/salvar", **campos)
    assert sem_foto.status_code == 400 and marcada.search(sem_foto.text), "o erro não apaga o que a pessoa marcou"
    r = painel.clicar("/estudio/salvar", **campos, arquivos=(io.BytesIO(foto()), "a.png"))
    lote = int(re.search(r"/lotes/(\d+)", r.headers["Location"]).group(1))
    assert atual(painel, lote) == (1, "aguardando_decisao", 1)
    assert marcada.search(painel.abrir(f"/estudio?marca=cafe-aurora&lote_id={lote}&peca=P01").text)


@pytest.mark.parametrize(("redes", "video", "marcado", "frase"), [
    (["instagram"], False, False, SEM),
    (["instagram"], False, True, COM + "."),
    (["instagram", "tiktok"], True, True, COM + "."),
    (["instagram", "tiktok"], False, True, COM + ", menos no TikTok: lá, marque você."),
    (["linkedin", "threads"], False, True, "Feito com IA, mas o painel não manda o rótulo no LinkedIn nem no Threads: lá, marque você."),
])
def test_a_tela_do_ok_diz_a_verdade_de_cada_rede(painel, redes, video, marcado, frase):
    arquivo = ("a.mp4", MP4) if video else ("a.png", foto())
    feito = salvar(painel, redes=redes, arquivos_upload=[arquivo], feito_com_ia=marcado, agendado_para="2030-03-15T12:00:00Z")
    [peca] = painel.sql("SELECT id FROM lote_pecas WHERE revisao_id = ?", feito["revisao_id"])
    agenda = f"/agenda?marca=cafe-aurora&dia=2030-03-15&item={feito['lote_id']}-{feito['revisao_id']}-P01"
    for tela in (f"/lotes/{feito['lote_id']}", agenda):
        html = painel.abrir(tela).text
        assert frase in html, (tela, peca["id"])
        assert html.index(frase) < html.index('id="decisao"'), "antes do botão"


def test_sequencia_de_stories_diz_quantos_vao_com_rotulo(painel):
    for n, cor in enumerate(("teal", "orange", "navy"), start=1):
        feito = salvar(
            painel, codigo_peca=f"FORNADA-STORY-{n:02d}", titulo=f"Fornada · Story {n}/3", formato="story", feito_com_ia=n < 3,
            arquivos_upload=[("a.png", foto(cor))], agendado_para=f"2030-03-15T12:0{n}:00Z",
        )
    tela = painel.abrir(f"/agenda?marca=cafe-aurora&dia=2030-03-15&item={feito['lote_id']}-{feito['revisao_id']}-FORNADA-STORY-01").text
    assert "Aprovar os 3 Stories" in tela and "2 de 3 Stories vão com o rótulo de IA." in tela


# --- A rede recebe ---


class Rede(MetaSimulada):
    """Guarda o que chega em cada contêiner. Cada um tem o seu número."""

    def __init__(self):
        super().__init__()
        self.pedidos: list[dict] = []

    def __call__(self, metodo, url, **kw):
        if metodo == "POST" and url.endswith("/media"):
            self.pedidos.append(dict(kw["data"]))
            return 200, b'{"id": "18000000000000001"}'
        return super().__call__(metodo, url, **kw)


@pytest.mark.parametrize("marcado", [True, False])
@pytest.mark.parametrize(("formato", "arquivos", "tipo"), [
    ("imagem", [("a.png", foto())], None),
    ("reels", [("a.mp4", MP4)], "REELS"),
    ("story", [("a.png", foto())], "STORIES"),
    ("story", [("a.mp4", MP4)], "STORIES"),
    ("carrossel", [("a.png", foto()), ("b.png", foto("orange")), ("c.mp4", MP4)], "CAROUSEL"),
])
def test_instagram_recebe_o_rotulo_so_no_conteiner_do_post(tmp_path, formato, arquivos, tipo, marcado):
    cfg = cfg_de_casa(tmp_path)
    dona, rede = entrar(cfg), Rede()
    cliente = MetaInstagramClient(transport=rede)
    conta = conectar_por_token(cfg, dona, marca_slug="cafe-aurora", access_token=TOKEN_IG, client=cliente)["conta"]
    feito = salvar_peca_estudio(
        cfg, dona, marca_slug="cafe-aurora", titulo="Pão", redes=["instagram"], legenda_padrao="Oi", formato=formato,
        arquivos_upload=arquivos, feito_com_ia=marcado,
    )
    registrar_decisao(cfg, sessao=dona, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], acao="aprovar_sem_publicar")
    with connect(cfg.db_path) as conn:
        [peca] = conn.execute("SELECT id FROM lote_pecas WHERE revisao_id = ?", (feito["revisao_id"],)).fetchall()
    criar_ordem_envio(cfg, dona, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], peca_id=peca["id"], conta_id=conta["id"])
    pub = RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(cfg, client=cliente))
    assert processar_ordens(cfg, pub, coletar_metricas=False)["publicadas_confirmadas"] == 1
    *filhos, post = rede.pedidos
    assert post.get("media_type") == tipo and len(filhos) == (3 if formato == "carrossel" else 0)
    assert post.get("is_ai_generated") == ("true" if marcado else None)
    assert not any("is_ai_generated" in f for f in filhos), "a Meta recusa o campo no filho do carrossel"


@pytest.mark.parametrize(("ia", "escolha", "vai"), [(1, False, True), (1, True, True), (0, True, True), (0, False, False)])
def test_tiktok_liga_o_rotulo_sozinho(ia, escolha, vai):
    opcoes = {**dict.fromkeys(OPCOES_VIDEO_TIKTOK, False), "video_made_with_ai": escolha}
    s = _montar_settings_postiz(obter_rede("tiktok"), {"feito_com_ia": ia}, opcoes, conta_provedor="tiktok-business")
    assert s["video_made_with_ai"] is vai


def conta(painel, *, provedor: str, modo: str = "automatico") -> int:
    with connect(painel.cfg.db_path) as conn:
        return conn.execute(
            "INSERT INTO contas_sociais (marca_id, rede_slug, provedor, postiz_id, nome, modo, criado_em, atualizado_em)"
            " SELECT id, 'instagram', ?, 'conta-1', 'Café', ?, '2026-12-24T00:00:00Z', '2026-12-24T00:00:00Z' FROM marcas WHERE slug = 'cafe-aurora'",
            (provedor, modo),
        ).lastrowid


def programar(painel, conta_id: int, marcado: bool) -> dict:
    feito = salvar(painel, feito_com_ia=marcado)
    aprovar(painel, feito)
    [peca] = painel.sql("SELECT id FROM lote_pecas WHERE revisao_id = ?", feito["revisao_id"])
    return criar_ordem_envio(
        painel.cfg, painel.pessoa, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], peca_id=peca["id"], conta_id=conta_id
    )


def test_instagram_pelo_postiz_nao_sai_sem_o_rotulo_prometido(painel):
    pelo_postiz = conta(painel, provedor="instagram-standalone")
    with pytest.raises(OrdemValidacaoErro, match="não manda o rótulo de IA"):
        programar(painel, pelo_postiz, True)
    assert programar(painel, pelo_postiz, False)["criada"]


def test_quem_publica_pelo_aplicativo_e_lembrado_de_marcar(painel):
    programar(painel, conta(painel, provedor="instagram-standalone", modo="manual_assistido"), True)
    assert "Ao publicar, marque que foi feito com IA." in painel.abrir("/agenda?marca=cafe-aurora").text


def test_fotos_da_demonstracao_vao_marcadas(painel):
    demonstracao.criar(painel.cfg)
    assert {r[0] for r in painel.sql(
        "SELECT p.feito_com_ia FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id JOIN lotes l ON l.id = r.lote_id WHERE l.codigo LIKE 'DEMO-%'"
    )} == {1}
