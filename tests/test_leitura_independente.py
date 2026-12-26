"""Achados menores da leitura independente do código, um teste para cada caso."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from app import ads_alcada, agentes, porta_agente
from app.asgi import LIMITE_CORPO, create_asgi_app
from app.auth import AuthErro
from app.db import connect
from app.midia_publica import emitir_token_midia
from app.web import create_app
from tests import test_link_revisao as web
from tests import test_promessa_hoje as lab
from tests.apoio_agente import BASE, Painel, foto

MIDIAS = "/agente/v1/midias"


@pytest.fixture
def painel(tmp_path):
    return Painel(tmp_path / "dados")


# --- Envio grande de agente ---


def _pedido(caminho: str, *cabecalhos, metodo: str = "POST", tamanho: int | None = None):
    cab = [(b"host", b"127.0.0.1:3147"), (b"content-type", b"multipart/form-data; boundary=x"), (b"origin", BASE.encode()), *cabecalhos]
    if tamanho is not None:
        cab.append((b"content-length", str(tamanho).encode()))
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": metodo, "scheme": "http", "path": caminho,
        "raw_path": caminho.encode(), "query_string": b"", "root_path": "", "headers": cab,
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 3147),
    }


async def _mandar(asgi, scope, receive) -> tuple[int, bytes]:
    status, corpo = [], bytearray()

    async def send(msg):
        if msg["type"] == "http.response.start":
            status.append(msg["status"])
        else:
            corpo.extend(msg.get("body", b""))

    await asgi(scope, receive, send)
    return status[0], bytes(corpo)


def _com_chave(chave: str):
    return (b"authorization", f"Bearer {chave}".encode())


def _enviar(painel, chave, **kw) -> tuple[int, int, bytes]:
    """Um envio de 3 MiB sem tamanho declarado. Devolve (pedaços lidos, status, resposta)."""
    lidos = [0]

    async def receive():
        lidos[0] += 1
        return {"type": "http.request", "body": b"x" * LIMITE_CORPO, "more_body": lidos[0] < 3}

    status, corpo = asyncio.run(_mandar(create_asgi_app(painel.app), _pedido(MIDIAS, _com_chave(chave), **kw), receive))
    return lidos[0], status, corpo


def test_envio_lento_de_agente_nao_segura_o_da_pessoa(painel):
    chaves = [painel.chave(n) for n in ("Um", "Dois", "Três")]
    cookie = (b"cookie", f"{painel.cfg.cookie_name}={painel.token}".encode())

    async def roteiro():
        asgi, parado = create_asgi_app(painel.app), asyncio.Event()

        async def nunca_termina():
            await parado.wait()
            return {"type": "http.disconnect"}

        async def rapido():
            return {"type": "http.request", "body": b"--x--\r\n", "more_body": False}

        presos = [asyncio.create_task(asgi(_pedido(MIDIAS, _com_chave(c)), nunca_termina, None)) for c in chaves]
        await asyncio.sleep(0.5)
        try:
            return await asyncio.wait_for(_mandar(asgi, _pedido("/estudio/salvar", cookie), rapido), 10)
        finally:
            parado.set()
            await asyncio.gather(*presos)

    status, _ = asyncio.run(roteiro())
    assert status in (303, 400, 403)


def test_limite_por_minuto_barra_antes_de_ler_o_corpo(painel):
    chave = painel.chave()
    painel.agora = 1_800_000_000 // 60 * 60 + 10
    for _ in range(agentes.PEDIDOS_POR_MINUTO):
        painel.pedir("GET", "/agente/v1/eu", chave)
    lidos, status, corpo = _enviar(painel, chave)
    assert (lidos, status) == (0, 429) and "Espere 50 segundos" in corpo.decode()


def test_cota_do_dia_barra_antes_de_ler_o_corpo(painel):
    chave = painel.chave()
    painel.enviar(chave, foto())
    with connect(painel.cfg.db_path) as conn:
        conn.execute("UPDATE agentes_midias SET bytes = ?", (2 * 1024**3 - 50 * 1024 * 1024,))
    assert _enviar(painel, chave, tamanho=60 * 1024 * 1024)[:2] == (0, 429), "Com o que declarou, passa de 2 GB."
    with connect(painel.cfg.db_path) as conn:
        conn.execute("UPDATE agentes_midias SET bytes = ?", (2 * 1024**3,))
    lidos, status, corpo = _enviar(painel, chave)
    assert (lidos, status) == (0, 429) and "2 GB" in corpo.decode()
    codigo = agentes.abrir_envio(painel.cfg, agentes.reconhecer(painel.cfg, chave), clock=lambda: painel.agora)
    assert _enviar(painel, codigo)[:2] == (0, 429), "O código de envio usa a cota da chave."


def test_so_post_ganha_vaga_de_envio(painel):
    lidos, status, _ = _enviar(painel, painel.chave(), metodo="GET")
    assert lidos <= 2 and status == 403


def test_envio_dentro_dos_limites_continua_passando(painel):
    lidos, status, _ = _enviar(painel, painel.chave())
    assert lidos == 3 and status == 400  # chegou à porta do agente, que não achou o campo “arquivo”


# --- Rascunho perdido no meio ---


def test_agente_novo_de_mesmo_nome_nao_herda_o_rascunho_do_antigo(painel, monkeypatch):
    antiga = painel.chave("Redator")
    with monkeypatch.context() as m:
        m.setattr(porta_agente.Porta, "_anotar", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("queda")))
        assert painel.pedir("POST", "/agente/v1/anuncios", antiga, json=painel.dados_anuncio(antiga)).status_code == 500
    orfa, = [r["id"] for r in painel.sql("SELECT id FROM anuncios_campanhas")]
    agentes.revogar_chave(painel.cfg, painel.pessoa, painel.sql("SELECT id FROM agentes_chaves")[0]["id"])
    nova = painel.chave("Redator")
    assert painel.pedir("POST", "/agente/v1/anuncios", nova, json=painel.dados_anuncio(nova)).status_code == 201
    assert painel.sql("SELECT campanha_id FROM agentes_propostas")[0]["campanha_id"] != orfa
    assert painel.sql("SELECT COUNT(*) AS n FROM anuncios_revisoes WHERE campanha_id = ?", orfa)[0]["n"] == 1


# --- 403 em qualquer método e endereço ---


def test_chave_de_agente_recebe_403_em_qualquer_metodo_e_endereco(painel):
    chave = painel.chave()
    for metodo in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"):
        assert painel.pedir(metodo, "/lotes/1", chave).status_code == 403, metodo
    for base in ("http://localhost:3147", "http://outro.example"):
        r = painel.web.get("/anuncios", base_url=base, headers={"Authorization": f"Bearer {chave}"})
        assert r.status_code == 403, base
    assert painel.pedir("GET", "/saude", chave).status_code == 200
    assert painel.pedir("DELETE", "/saude", chave).status_code == 403


def test_chave_de_agente_recebe_403_mesmo_sem_https(painel, tmp_path):
    from dataclasses import replace

    chave = painel.chave()
    cfg = replace(painel.cfg, public_url="https://social.exemplo.com.br", host="social.exemplo.com.br")
    r = create_app(cfg).test_client().get("/anuncios", base_url="http://social.exemplo.com.br", headers={"Authorization": f"Bearer {chave}"})
    assert r.status_code == 403


# --- Nada do endereço vira mensagem do painel ---


def test_texto_do_endereco_nao_aparece_em_tela_nenhuma(painel):
    painel.post(painel.chave())
    recado = "SUA-CONTA-FOI-BLOQUEADA"
    vistas = 0
    for regra in painel.app.url_map.iter_rules():
        if "GET" not in regra.methods or regra.arguments - {"lote_id", "slug"}:
            continue
        caminho = regra.rule.replace("<int:lote_id>", "1").replace("<slug>", "cafe-aurora")
        r = painel.navegador.get(caminho, base_url=BASE, query_string={c: recado for c in ("erro", "aviso", "msg", "motivo", "texto", "message")})
        if r.mimetype == "text/html":
            vistas += 1
            assert recado not in r.get_data(as_text=True), caminho
    assert vistas > 15


def test_erro_de_verdade_continua_aparecendo_no_estudio(painel):
    painel.enviar(painel.chave(), foto())
    r = painel.clicar("/estudio/ativos/1/direitos", marca="cafe-aurora", status_direitos="liberado", expira_em="31/12")
    assert r.status_code == 303 and "selo=" in r.headers["Location"]
    pagina = painel.navegador.get(r.headers["Location"], base_url=BASE).get_data(as_text=True)
    assert 'callout-danger" role="alert"' in pagina
    adulterado = r.headers["Location"].replace("erro=", "erro=Ligue+para+0800+")
    assert "Ligue para 0800" not in painel.navegador.get(adulterado, base_url=BASE).get_data(as_text=True)


@pytest.mark.parametrize("numero", ["9" * 5000, "9" * 20, "²", "-1", "abc"])
def test_numero_impossivel_num_formulario_nao_vira_erro_500(painel, numero):
    painel.app.config["PROPAGATE_EXCEPTIONS"] = False
    painel.post(painel.chave())
    pedidos = [
        painel.navegador.get("/estudio", base_url=BASE, query_string={"marca": "cafe-aurora", "lote_id": numero}),
        painel.navegador.get("/lotes/1", base_url=BASE, query_string={"revisao": numero}),
        painel.clicar("/estudio/salvar", marca="cafe-aurora", titulo="Pão", legenda_padrao="Pão", ativos_ids=numero, lote_id=numero),
        painel.clicar("/lotes/1/decisao", revisao_id=numero, acao="aprovar_sem_publicar"),
    ]
    assert [r.status_code for r in pedidos] == [200, 200, 400, 400]


@pytest.mark.parametrize("prazo", ["abc", "1.5", "-", "9" * 5000])
def test_prazo_invalido_no_link_de_comentar_e_recusado_com_explicacao(painel, prazo):
    painel.post(painel.chave())
    r = painel.clicar("/lotes/1/links-revisao", destinatario_nome="Cliente", ttl_horas=prazo)
    assert r.status_code == 400 and "prazo" in r.get_data(as_text=True)


# --- Senha de quem libera verba ---


class SenhaDaVerba(lab.Laboratorio):
    def test_tentativas_ao_mesmo_tempo_nao_furam_o_freio(self):
        conferidas, conferir = [], ads_alcada.verificar_hash_senha

        def contar(*a):
            conferidas.append(1)
            time.sleep(0.2)
            return conferir(*a)

        ads_alcada.verificar_hash_senha = contar
        self.addCleanup(setattr, ads_alcada, "verificar_hash_senha", conferir)
        saidas = self.ao_mesmo_tempo(*[
            lambda i=i: ads_alcada.confirmar_senha(self.cfg, self.bruna, f"errada-{i}", clock=self.relogio) for i in range(12)
        ])
        self.assertTrue(all(isinstance(s, AuthErro) for s in saidas), saidas)
        self.assertLessEqual(len(conferidas), self.cfg.lockout_max_failures)
        with self.assertRaisesRegex(AuthErro, "Espere 15 minutos"):
            ads_alcada.confirmar_senha(self.cfg, self.bruna, lab.SENHA, clock=self.relogio)

    def test_senha_certa_nao_gasta_tentativa(self):
        for _ in range(self.cfg.lockout_max_failures + 2):
            ads_alcada.confirmar_senha(self.cfg, self.bruna, lab.SENHA, clock=self.relogio)


# --- Destino e perguntas do TikTok, em todo caminho ---


class DestinoEmTodoCaminho(web.Navegador):
    def _aprovado(self, redes, video=False):
        import hashlib
        import json
        import tempfile

        from app.lotes import importar_lote

        pasta = Path(tempfile.mkdtemp(dir=self.base))
        dados = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomVIDEO" if video else lab._png("#884422")
        nome, mime = ("v.mp4", "video/mp4") if video else ("f.png", "image/png")
        (pasta / nome).write_bytes(dados)
        (pasta / "manifesto-tecnico.json").write_text(json.dumps({
            "marca": "padaria-aurora", "codigo": f"lote-{redes[0]}-{video}", "nome": "Fornada", "pecas": [{
                "codigo": "P01", "ordem": 1, "titulo": "Fornada", "formato": "video" if video else "imagem", "redes": redes,
                "legendas": {"padrao": "Pão quente"}, "texto_alternativo": "Pão",
                "arquivos": [{"arquivo": nome, "sha256": hashlib.sha256(dados).hexdigest(), "mime_type": mime, "width": 320, "height": 400}],
            }],
        }))
        lote = importar_lote(self.cfg, pasta, marca_slug="padaria-aurora")
        lote["peca_id"] = self.banco("SELECT id FROM lote_pecas WHERE revisao_id = ?", lote["revisao_id"])[0]["id"]
        self.decidir(lote)
        return lote

    def _pedir_ordem(self, lote, conta, **extra):
        return self.pedir("POST", "/ordens", "bruna", {
            "peca_ref": f"{lote['lote_id']}:{lote['revisao_id']}:{lote['peca_id']}", "conta_id": str(conta["id"]),
            "agendado_para": "", "acao": "publicar_agora", **extra,
        })

    def test_conta_de_rede_que_o_post_nao_previa(self):
        tiktok = self._conta("pz-tiktok", "tiktok-business", "@aurora.tok")
        r = self._pedir_ordem(self._aprovado(["Instagram"]), tiktok)
        self.assertEqual((r.status_code, self.banco("SELECT * FROM ordens_envio")), (400, []))

    def test_video_no_tiktok_sem_as_confirmacoes(self):
        from app.ordens import OPCOES_VIDEO_TIKTOK

        tiktok = self._conta("pz-tiktok", "tiktok-business", "@aurora.tok")
        lote = self._aprovado(["TikTok"], video=True)
        r = self._pedir_ordem(lote, tiktok)
        self.assertEqual((r.status_code, self.banco("SELECT * FROM ordens_envio")), (400, []))
        self.assertIn("Agenda", r.get_data(as_text=True), "A pessoa precisa saber onde responder.")
        respostas = {k: "nao" for k in OPCOES_VIDEO_TIKTOK} | {"publico_tiktok": "sim", "direitos_voz_musica_confirmados": "sim"}
        self.assertEqual(self._pedir_ordem(lote, tiktok, **respostas).status_code, 303)


# --- Link de mídia servido pelo próprio painel ---


class LinkNoPainel(web.Navegador):
    def test_a_regra_e_a_mesma_da_porta_de_midia(self):
        casos = {
            "marca desligada": "UPDATE marcas SET ativa = 0",
            "conta tirada": "UPDATE contas_sociais SET ativa = 0",
            "conta desconectada": "UPDATE contas_sociais SET desconectada = 1",
            "quem deu o ok saiu": "UPDATE usuarios SET ativo = 0 WHERE username = 'bruna'",
            "quem deu o ok não aprova mais": "UPDATE usuarios SET papel = 'editor' WHERE username = 'bruna'",
            "ok retirado": "UPDATE lote_revisoes SET status = 'ajuste_solicitado'",
            "conta virou manual": "UPDATE contas_sociais SET modo = 'manual_assistido'",
            "uso da foto negado": "UPDATE ativos_midia SET status_direitos = 'restrito'",
            "licença da foto venceu": "UPDATE ativos_midia SET expira_em = '2020-01-01'",
        }
        for caso, comando in casos.items():
            with self.subTest(caso=caso):
                self.setUp()
                lote = self.lote("fornada")
                self.decidir(lote)
                ordem = self.ordem(lote)
                self.ciclo_que_cai("antes")
                arquivo = self.banco("SELECT storage_relpath, mime_type, sha256 FROM midia_tokens")[0]
                link = emitir_token_midia(self.cfg, ordem_id=ordem["id"], revisao_id=lote["revisao_id"], clock=self.relogio, **arquivo)
                with connect(self.cfg.db_path) as conn:
                    conn.execute(
                        "INSERT INTO ativos_midia (marca_id, sha256, nome_arquivo, rel_path, ext, mime_type, criado_em, atualizado_em)"
                        " SELECT o.marca_id, json_extract(p.arquivos_json, '$[0].sha256'), 'foto', 'x', '.png', 'image/png', '', ''"
                        " FROM ordens_envio o JOIN lote_pecas p ON p.id = o.peca_id")
                caminho = f"/midia-pub/{link['signed_token']}"
                self.assertEqual(self.pedir("GET", caminho).status_code, 200)
                with connect(self.cfg.db_path) as conn:  # direto no banco: nenhum pedido do painel recolheu o link
                    conn.execute(comando)
                self.assertEqual(self.pedir("GET", caminho).status_code, 404)
