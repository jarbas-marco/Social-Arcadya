"""Arquivo malformado, corpo grande, resposta externa e endereço interno: o que chega de fora tem limite."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import re
import socket
import stat
import struct
import threading
import time
import tracemalloc
import zipfile

import PIL
import pytest
import requests
from PIL import EpsImagePlugin, Image
from urllib3 import HTTPResponse

from app import conectores, url_segura
from app.asgi import create_asgi_app
from app.lotes import LoteErro, importar_lote_zip
from app.midia_publica import MidiaPublicaErro, preparar_midia_para_rede
from tests.lab_acesso import BASE, HOST, Lab, png

MIB = 1024 * 1024
LIMITE_CORPO = MIB


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def _pico(fn):
    tracemalloc.start()
    try:
        return fn(), tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _lote_zip(conteudo: bytes, nome="capa.png", **peca) -> bytes:
    base = {
        "codigo": "P01", "titulo": "Peça", "redes": ["Instagram"],
        "arquivos": [{"arquivo": nome, "sha256": hashlib.sha256(conteudo).hexdigest()}], **peca,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifesto-tecnico.json", json.dumps({"codigo": "lote-1", "nome": "Lote", "pecas": [base]}))
        zf.writestr(nome, conteudo)
    return buf.getvalue()


def _imagem(formato: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buf, formato)
    return buf.getvalue()


# --- Corpo do pedido ---------------------------------------------------------------------


def _asgi(app, caminho, *, blocos, tipo=b"application/json", cabecalhos=(), bloco=b"x" * MIB, espera=0.0):
    """Manda `blocos` pedaços de 1 MiB e devolve (pedaços lidos, status, corpo da resposta)."""
    lidos, status, resposta = [0], [], bytearray()

    async def receive():
        lidos[0] += 1
        if espera:
            await asyncio.sleep(espera)
        return {"type": "http.request", "body": bloco, "more_body": lidos[0] < blocos}

    async def send(msg):
        if msg["type"] == "http.response.start":
            status.append(msg["status"])
        else:
            resposta.extend(msg.get("body", b""))

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": caminho, "raw_path": caminho.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", HOST.encode()), (b"content-type", tipo), (b"origin", BASE.encode()),
                    (b"x-forwarded-proto", b"https"), *cabecalhos],
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 3147),
    }
    asyncio.run(create_asgi_app(app)(scope, receive, send))
    return lidos[0], status, bytes(resposta).decode()


ENVIO = b"multipart/form-data; boundary=x"


@pytest.mark.parametrize("caminho", ["/entrar", "/meta/desautorizar", "/revisao/x/decidir", "/rota-que-nao-existe"])
@pytest.mark.parametrize("tipo", [b"application/json", ENVIO])
def test_corpo_grande_sem_login_e_cortado_cedo(lab, caminho, tipo):
    lidos, status, _ = _asgi(lab.app, caminho, blocos=160, tipo=tipo)
    assert lidos <= 2 and status[0] in (403, 413)


def test_tamanho_declarado_grande_e_recusado_sem_ler_nada(lab):
    lidos, status, _ = _asgi(lab.app, "/entrar", blocos=160, cabecalhos=[(b"content-length", str(LIMITE_CORPO + 1).encode())])
    assert (lidos, status) == (0, [413])


def _cookie(lab, token):
    return (b"cookie", f"{lab.cfg.cookie_name}={token}".encode())


def test_envio_grande_so_com_sessao_viva(lab):
    token, _ = lab.entrar("editor_a")
    lidos, status, texto = _asgi(lab.app, "/marcas/marca-a/importar", blocos=3, tipo=ENVIO, cabecalhos=[_cookie(lab, token)])
    assert lidos == 3 and status == [403]  # passou do limite e parou no csrf, já dentro do painel
    lidos, status, texto = _asgi(lab.app, "/marcas/marca-a/importar", blocos=3, tipo=ENVIO, cabecalhos=[_cookie(lab, "A" * 43)])
    assert lidos <= 2 and status == [403] and "Entre de novo" in texto
    lab.pedir("POST", "/sair", "editor_a")
    assert _asgi(lab.app, "/marcas/marca-a/importar", blocos=3, tipo=ENVIO, cabecalhos=[_cookie(lab, token)])[0] <= 2


def test_envio_acima_do_teto_para_mesmo_com_sessao(lab, monkeypatch):
    import app.asgi as asgi

    monkeypatch.setattr(asgi, "LIMITE_ENVIO", 4 * MIB)
    token, _ = lab.entrar("editor_a")
    lidos, status, _ = _asgi(lab.app, "/estudio/salvar", blocos=20, tipo=ENVIO, cabecalhos=[_cookie(lab, token)])
    assert lidos == 5 and status == [413]


def test_corpo_que_nao_chega_nao_segura_a_vaga(lab, monkeypatch):
    import app.asgi as asgi

    monkeypatch.setattr(asgi, "PRAZO_CORPO", 0.2)
    inicio = time.monotonic()
    _, status, _ = _asgi(lab.app, "/entrar", blocos=1000, bloco=b"x", espera=0.05)
    assert status == [408] and time.monotonic() - inicio < 5


# --- Resposta de fora: tamanho, prazo e endereço -----------------------------------------


def test_resposta_de_conector_e_cortada_durante_a_leitura(monkeypatch):
    comprimido = gzip.compress(b"\0" * (96 * MIB))

    def falso(self, request, **kw):
        r = requests.Response()
        r.status_code = 200
        r.raw = HTTPResponse(io.BytesIO(comprimido), headers={"Content-Encoding": "gzip"}, status=200, preload_content=False)
        return r

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", falso)

    def consultar():
        with pytest.raises(conectores.ConectorErro, match="10 MiB"):
            conectores._transport_padrao("POST", "https://estatistica.exemplo.test/api", {}, b"", 5.0)

    _, pico = _pico(consultar)
    assert pico < 40 * MIB, f"{pico // MIB} MiB"


def test_resposta_que_pinga_tem_prazo_total():
    servidor = socket.create_server(("127.0.0.1", 0))
    fim = threading.Event()

    def gotejar():
        con, _ = servidor.accept()
        with con:
            con.recv(4096)
            con.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
            while not fim.wait(0.1):
                try:
                    con.sendall(b"a")
                except OSError:
                    return

    threading.Thread(target=gotejar, daemon=True).start()
    inicio = time.monotonic()
    with requests.get(f"http://127.0.0.1:{servidor.getsockname()[1]}/", stream=True, timeout=5) as resp:
        with pytest.raises(url_segura.RespostaExcedidaErro):
            url_segura.ler_corpo_limitado(resp, maximo=MIB, prazo=1.0)
    fim.set()
    servidor.close()
    assert time.monotonic() - inicio < 4


def _dns_que_troca(monkeypatch, respostas):
    """Cada consulta ao DNS recebe a próxima resposta; a última se repete. Conta quem chega em 127.0.0.1."""
    servidor = socket.create_server(("127.0.0.1", 0))
    porta = servidor.getsockname()[1]
    chegou = threading.Event()

    def aceitar():
        try:
            servidor.accept()[0].close()
            chegou.set()
        except OSError:
            pass

    threading.Thread(target=aceitar, daemon=True).start()
    fila, real, conectar = list(respostas), socket.getaddrinfo, socket.socket.connect
    monkeypatch.setattr(socket.socket, "connect", lambda s, d: conectar(s, d) if str(d[0]).startswith("127.") else (_ for _ in ()).throw(OSError("fora")))

    def resolver(host, port, *a, **k):
        if re.fullmatch(r"[0-9.]+", str(host)):
            return real(host, port, *a, **k)
        ip = fila.pop(0) if len(fila) > 1 else fila[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, porta if ip.startswith("127.") else port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    return servidor, chegou


def test_troca_de_dns_nao_leva_a_endereco_interno(monkeypatch):
    """O nome aponta para fora na conferência e para dentro na hora de conectar."""
    servidor, chegou = _dns_que_troca(monkeypatch, ["93.184.216.34", "127.0.0.1"])
    destino = url_segura.validar_url_publica_segura("https://troca.exemplo.test/")
    with pytest.raises(conectores.ConectorErro):
        conectores._transport_padrao("GET", destino, {}, None, 2.0)
    time.sleep(0.2)
    servidor.close()
    assert not chegou.is_set()


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::1", "fd00::1", "::ffff:127.0.0.1", "224.0.0.1"])
def test_endereco_interno_e_recusado(monkeypatch, ip):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 443))])
    with pytest.raises(url_segura.UrlInseguraErro):
        url_segura.validar_url_publica_segura("https://x.exemplo.test/")
    with pytest.raises(conectores.ConectorErro):
        conectores._transport_padrao("GET", "https://x.exemplo.test/", {}, None, 2.0)


def test_conector_nao_segue_redirecionamento_nem_usa_proxy_do_ambiente(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    idas = []

    def falso(self, req, **k):
        idas.append((req.url, dict(k.get("proxies") or {})))
        r = requests.Response()
        r.status_code, r.raw = 302, HTTPResponse(io.BytesIO(b""), preload_content=False)
        r.headers["Location"], r.request, r.url = "https://interno.exemplo.test/", req, req.url
        return r

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", falso)
    assert conectores._transport_padrao("GET", "https://publico.exemplo.test/", {}, None, 2.0).status_code == 302
    assert idas == [("https://publico.exemplo.test/", {})]


def test_certificado_continua_conferido_pelo_nome(monkeypatch):
    """A conexão vai ao IP conferido, mas quem é conferido no certificado é o nome."""
    visto = {}

    def criar(destino, timeout=None, **k):
        visto["destino"] = destino
        raise OSError("parou aqui")

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443))])
    monkeypatch.setattr(socket, "create_connection", criar)
    with url_segura.sessao_publica() as sessao:
        with pytest.raises(requests.ConnectionError):
            sessao.get("https://nome.exemplo.test/", timeout=1)
        pool = sessao.get_adapter("https://nome.exemplo.test/").poolmanager.connection_from_url("https://nome.exemplo.test/")
        con = pool._new_conn()
    assert visto["destino"] == ("93.184.216.34", 443)
    assert con.host == "nome.exemplo.test" and pool.cert_reqs in (None, "CERT_REQUIRED") and con.assert_hostname is None


# --- Arquivo enviado ---------------------------------------------------------------------


@pytest.mark.parametrize("formato", ["TIFF", "BMP", "GIF", "JPEG"])
def test_importacao_recusa_png_que_nao_e_png(lab, formato):
    with pytest.raises(LoteErro, match="não corresponde"):
        importar_lote_zip(lab.cfg, _lote_zip(_imagem(formato)), marca_slug="marca-a")


@pytest.mark.parametrize("nome,conteudo", [
    ("v.mp4", b"#EXTM3U\n#EXTINF:1,\nhttps://interno.exemplo.test/x\n"), ("v.mov", b"ffconcat version 1.0\nfile /etc/hostname\n"),
    ("i.webp", b"RIFF0000AVI LIST"), ("i.gif", b"<svg xmlns='x'/>"), ("i.jpg", b"%!PS-Adobe-3.0 EPSF-3.0"),
])
def test_estudio_e_importacao_conferem_o_conteudo(lab, nome, conteudo):
    with pytest.raises(LoteErro, match="não corresponde"):
        importar_lote_zip(lab.cfg, _lote_zip(conteudo, nome), marca_slug="marca-a")
    r = lab.pedir("POST", "/estudio/salvar", "editor_a", {
        "marca": "marca-a", "titulo": "T", "redes": "instagram", "legenda_padrao": "x", "lote_codigo": "l1",
        "lote_nome": "L", "codigo_peca": "P01", "arquivos": (io.BytesIO(conteudo), nome)})
    assert "corresponde" in (r.headers.get("Location", "") + r.get_data(as_text=True)) and not lab.sql("SELECT 1 FROM ativos_midia")


def _preparar(lab, conteudo: bytes):
    sha = hashlib.sha256(conteudo).hexdigest()
    pasta = lab.cfg.media_dir / "marca-a"
    pasta.mkdir(parents=True, exist_ok=True)
    arquivo = pasta / f"{sha}.png"
    arquivo.write_bytes(conteudo)
    return preparar_midia_para_rede(
        lab.cfg, src_path=arquivo, storage_relpath=f"marca-a/{sha}.png", sha256_origem=sha,
        mime_origem="image/png", nome_arquivo="capa.png", rede={"requires_jpeg_for_png": True})


@pytest.mark.parametrize("formato", ["TIFF", "BMP", "GIF"])
def test_conversao_so_abre_png_de_verdade(lab, formato):
    with pytest.raises(MidiaPublicaErro):
        _preparar(lab, _imagem(formato))


def test_png_falso_nao_chega_ao_ghostscript(lab, monkeypatch):
    chamado = []
    monkeypatch.setattr(EpsImagePlugin, "Ghostscript", lambda *a, **k: chamado.append(True))
    with pytest.raises(MidiaPublicaErro):
        _preparar(lab, _imagem("EPS"))
    assert not chamado


def test_conversao_recusa_imagem_gigante(lab):
    buf = io.BytesIO()
    Image.new("L", (9000, 9000)).save(buf, "PNG")
    with pytest.raises(MidiaPublicaErro, match="64 milhões"):
        _preparar(lab, buf.getvalue())
    assert _preparar(lab, png())["mime_type"] == "image/jpeg"


def test_pillow_sem_falha_conhecida_no_que_usamos():
    assert tuple(int(x) for x in PIL.__version__.split(".")[:2]) >= (13, 0)


def _caixas(n: int) -> bytes:
    corpo = b""
    for _ in range(n):
        corpo = struct.pack(">I", len(corpo) + 8) + b"moov" + corpo
    return struct.pack(">I", 16) + b"ftypisom\0\0\0\0" + corpo


def _zip_conflito(*nomes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for nome in nomes:
            zf.writestr(nome, b"1")
    return buf.getvalue()


def _zip_manifesto(texto: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifesto-tecnico.json", texto)
    return buf.getvalue()


@pytest.mark.parametrize("pacote", [
    _zip_conflito("a", "a/b"), _zip_conflito("a/b", "a"), _lote_zip(png(), ordem="primeira"), _lote_zip(png(), ordem=[1]),
    _zip_manifesto("[" * 30000), _zip_conflito("x" * 300), _zip_conflito("a/" * 3000 + "b"),
], ids=["arquivo-e-pasta", "pasta-e-arquivo", "ordem-texto", "ordem-lista", "json-aninhado", "nome-longo", "caminho-longo"])
def test_zip_malformado_vira_recusa_e_nao_erro(lab, pacote):
    lab.app.config["PROPAGATE_EXCEPTIONS"] = False
    r = lab.pedir("POST", "/marcas/marca-a/importar", "editor_a", {"pacote": (io.BytesIO(pacote), "l.zip")})
    assert r.status_code == 400


def test_mp4_com_caixas_aninhadas_nao_derruba_o_pedido(lab):
    lab.app.config["PROPAGATE_EXCEPTIONS"] = False
    r = lab.pedir("POST", "/estudio/salvar", "editor_a", {
        "marca": "marca-a", "titulo": "T", "redes": "instagram", "legenda_padrao": "x", "lote_codigo": "l1",
        "lote_nome": "L", "codigo_peca": "P01", "arquivos": (io.BytesIO(_caixas(3000)), "v.mp4")})
    assert r.status_code < 500


@pytest.mark.parametrize("nome", ["../fora.png", "/tmp/fora.png", "a\\..\\fora.png"])
def test_zip_do_lote_recusa_caminho_fora(lab, nome):
    with pytest.raises(LoteErro):
        importar_lote_zip(lab.cfg, _zip_conflito(nome), marca_slug="marca-a")


def test_zip_do_lote_recusa_link_simbolico(lab):
    buf = io.BytesIO()
    info = zipfile.ZipInfo("capa.png")
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(info, "/etc/hostname")
    with pytest.raises(LoteErro):
        importar_lote_zip(lab.cfg, buf.getvalue(), marca_slug="marca-a")


@pytest.mark.parametrize("rota,campos", [
    ("/anuncios/criar", {"nome": "n", "objetivo": "trafego", "url_destino": "https://x.exemplo.test/", "orcamento_reais": "nan",
                         "inicio": "2026-12-28T10:00", "fim": "2027-01-06T10:00"}),
    ("/trafego/orcamento", {"mes_ref": "2027-01", "orcamento_reais": "inf"}),
    ("/trafego/orcamento", {"mes_ref": "2027-01", "orcamento_reais": "9" * 27}),
])
def test_numero_impossivel_vira_recusa_e_nao_erro(lab, rota, campos):
    lab.app.config["PROPAGATE_EXCEPTIONS"] = False
    r = lab.pedir("POST", rota, "aprovador_a", {"marca": "marca-a", **campos})
    assert r.status_code == 400 and not lab.sql("SELECT 1 FROM anuncios_campanhas") and not lab.sql("SELECT 1 FROM trafego_orcamentos_mensais")


# --- O que sai ---------------------------------------------------------------------------

MARCADO = '"><script>alert(1)</script><img src=x onerror=alert(1)>'


def _link(lab, lote, quem="aprovador_a"):
    r = lab.pedir("POST", f"/lotes/{lote['lote_id']}/links-revisao", quem, {"destinatario_nome": "Pessoa Inventada"})
    assert r.status_code == 303
    pagina = lab.pedir("GET", r.headers["Location"], quem).get_data(as_text=True)
    return r.headers["Location"], re.search(r"/revisao/[a-f0-9]{24}\.[a-f0-9]{64}", pagina).group(0)


def test_midia_do_link_externo_sai_em_partes(lab):
    _, link = _link(lab, lab.lote("a"))
    r = lab.pedir("GET", link + "/midia/P01/0", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and len(r.data) == 10
    inteiro = lab.pedir("GET", link + "/midia/P01/0")
    assert inteiro.status_code == 200 and inteiro.data == png("navy") and inteiro.headers["Accept-Ranges"] == "bytes"


def test_link_de_revisao_nao_viaja_no_endereco_da_volta(lab):
    volta, link = _link(lab, lab.lote("a"))
    assert "revisao/" not in volta and "revisao%2F" not in volta and link.rpartition(".")[2] not in volta


@pytest.mark.parametrize("valor", ["https://golpe.exemplo.test/revisao/x", BASE + "/revisao/" + "a" * 24 + "." + "b" * 64, "a" * 24])
def test_tela_nao_mostra_como_gerado_link_que_veio_no_endereco(lab, valor):
    lote = lab.lote("a")
    html = lab.pedir("GET", f"/lotes/{lote['lote_id']}", "aprovador_a", query_string={"link_revisao": valor}).get_data(as_text=True)
    assert valor not in html and "Link de aprovação gerado" not in html


def test_volta_nao_remonta_link_de_outra_marca_nem_de_outro_lote(lab):
    volta, link = _link(lab, lab.lote("a"))
    identificador = link.rpartition("/")[2].partition(".")[0]
    segredo = link.rpartition(".")[2]
    outro, da_b = lab.lote("a", "lote-2"), lab.lote("b")
    for quem, lote in (("aprovador_a", outro), ("aprovador_b", da_b), ("leitura_a", {"lote_id": 1})):
        r = lab.pedir("GET", f"/lotes/{lote['lote_id']}?link_revisao={identificador}", quem)
        assert r.status_code == 200 and segredo not in r.get_data(as_text=True)


@pytest.mark.parametrize("caminho", ["/revisao/SEGREDO-INVENTADO-123456", "/midia-pub/SEGREDO-INVENTADO-123456"])
def test_token_do_endereco_nao_vai_para_o_registro(lab, monkeypatch, caplog, capfd, caminho):
    import app.web as web

    lab.app.config["PROPAGATE_EXCEPTIONS"] = False

    def quebra(*a, **k):
        raise RuntimeError("falha simulada")

    monkeypatch.setattr(web, "consultar_contexto_revisao_externa", quebra)
    monkeypatch.setattr(web, "verificar_token_midia", quebra)
    assert lab.pedir("GET", caminho, environ_overrides={"REQUEST_URI": caminho, "RAW_URI": caminho}).status_code == 500
    tudo = caplog.text + "".join(capfd.readouterr())
    assert "SEGREDO-INVENTADO" not in tudo and "falha simulada" in tudo and "<token>" in tudo


def test_volta_do_google_sem_sessao_nao_poe_codigo_no_login(lab):
    r = lab.pedir("GET", "/integrations/conectores/google/callback?state=abc&code=CODIGO-INVENTADO")
    assert r.status_code == 200 and "Location" not in r.headers and r.headers["Referrer-Policy"] == "no-referrer"
    assert 'name="code" value="CODIGO-INVENTADO"' in r.get_data(as_text=True)
    # Quem continua sem sessão para aqui, sem que o código vá parar em outro endereço.
    r = lab.pedir("GET", "/integrations/conectores/google/callback?state=abc&code=CODIGO-INVENTADO&retorno_local=1")
    assert r.status_code == 403 and "CODIGO-INVENTADO" not in r.get_data(as_text=True)


def test_texto_de_terceiro_sai_escapado(lab):
    lote = importar_lote_zip(lab.cfg, _lote_zip(
        png(), titulo=MARCADO, legendas={"Instagram": MARCADO}, texto_alternativo=MARCADO, direitos=MARCADO), marca_slug="marca-a")
    for caminho in (f"/lotes/{lote['lote_id']}", "/", "/agenda", "/publicacao", "/estudio?marca=marca-a&erro=<script>alert(1)</script>"):
        r = lab.pedir("GET", caminho, "aprovador_a")
        html = r.get_data(as_text=True)
        assert r.status_code == 200 and "<script>alert(1)" not in html and "<img src=x" not in html, caminho


def test_cabecalhos_da_pagina_com_login(lab):
    h = lab.pedir("GET", "/", "editor_a").headers
    csp = h["Content-Security-Policy"]
    assert "no-store" in h["Cache-Control"] and h["X-Content-Type-Options"] == "nosniff" and h["X-Frame-Options"] == "DENY"
    assert all(x in csp for x in ("script-src 'none'", "frame-ancestors 'none'", "object-src 'none'", "base-uri 'none'"))
    assert h["Strict-Transport-Security"]


def test_banco_segredo_e_midia_so_para_o_dono(lab):
    lab.lote("a")
    modo = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
    assert modo(lab.cfg.db_path) == modo(lab.cfg.config_dir / "segredos.json") == 0o600
    assert {modo(p) for p in (lab.cfg.state_dir, lab.cfg.media_dir, lab.cfg.apps_dir)} == {0o700}
    assert {modo(p) for p in lab.cfg.media_dir.rglob("*.png")} == {0o600}


@pytest.mark.parametrize("segredo", ["Bearer abc.def", "EAAabcdefghijkl", "ya29.abcdef", "client_secret=abc", "refresh_token=abc", "GOCSPX-abc"])
def test_erro_de_conector_esconde_segredo(segredo):
    assert segredo not in conectores.sanitizar_erro_conector(f"falha {segredo} fim")
