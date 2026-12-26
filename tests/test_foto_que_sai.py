"""O que recebe ok tem de conseguir sair: foto real de celular, do Estúdio ou do agente até a rede. As fotos nascem aqui."""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image, ImageCms

from app import estudio, midia_publica
from app.db import connect
from app.estudio import EstudioErro, inspecionar_midia_bytes, registrar_ativo_dam, salvar_peca_estudio
from app.lotes import LoteValidacaoErro, importar_lote, registrar_decisao
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador, conectar_por_token
from app.midia_publica import preparar_midia_para_rede
from app.ordens import OrdemValidacaoErro, criar_ordem_envio, processar_ordens
from app.publicador import RoteadorPublicador
from app.redes_catalogo import obter_rede
from tests.apoio_agente import Painel
from tests.apoio_casa import TOKEN_IG, MetaSimulada, cfg_de_casa, entrar, porta_no_ar

VERMELHO, AZUL = (200, 30, 30), (30, 30, 200)


@pytest.fixture
def painel(tmp_path):
    return Painel(tmp_path / "dados")


def bytes_de(img: Image.Image, formato: str = "JPEG", **opcoes) -> bytes:
    buf = io.BytesIO()
    img.save(buf, formato, **opcoes)
    return buf.getvalue()


def exif_de_celular(orientacao: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[0x010F] = "Celular de teste"
    exif[0x0112] = orientacao
    exif.get_ifd(0x8825).update({1: "S", 2: (23.0, 33.0, 1.0), 3: "W", 4: (46.0, 38.0, 2.0)})
    return exif


def faixas(largura: int, altura: int) -> Image.Image:
    """Metade de cima vermelha, metade de baixo azul: dá para ver se girou."""
    img = Image.new("RGB", (largura, altura), VERMELHO)
    img.paste(AZUL, (0, altura // 2, largura, altura))
    return img


def de_celular(largura: int, altura: int) -> bytes:
    """Foto em pé como o celular grava: pontos deitados, EXIF 6 e o GPS de casa."""
    return bytes_de(faixas(largura, altura).transpose(Image.Transpose.ROTATE_90), exif=exif_de_celular(6))


def parecida(cor, outra, folga: int = 12) -> bool:
    return all(abs(a - b) <= folga for a, b in zip(cor, outra, strict=True))


def confere_na_meta(dados: bytes, *, story: bool = False) -> Image.Image:
    """A regra oficial, escrita à parte do código do painel."""
    assert len(dados) <= 8_000_000
    img = Image.open(io.BytesIO(dados))
    assert (img.format, img.mode) == ("JPEG", "RGB")
    assert img.width <= 1440
    if not story:
        assert 4 / 5 <= img.width / img.height <= 1.91
    assert not img.getexif() and not {"exif", "xmp", "icc_profile", "comment"} & set(img.info)
    assert b"Exif" not in dados and b"Celular de teste" not in dados
    return img.convert("RGB")


def preparar(cfg, dados: bytes, ext: str, mime: str, rede: str = "instagram") -> tuple[dict, bytes]:
    sha = hashlib.sha256(dados).hexdigest()
    rel = f"cafe-aurora/{sha}{ext}"
    destino = cfg.media_dir / rel
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(dados)
    pronta = preparar_midia_para_rede(
        cfg, src_path=destino, storage_relpath=rel, sha256_origem=sha, mime_origem=mime, nome_arquivo=f"foto{ext}", rede=obter_rede(rede),
    )
    saida = pronta["path"].read_bytes()
    assert hashlib.sha256(saida).hexdigest() == pronta["sha256"]
    return pronta, saida


# --- Na hora de publicar ---


def test_foto_em_pe_sai_em_pe_e_sem_o_endereco_de_casa(painel):
    pronta, dados = preparar(painel.cfg, de_celular(1536, 1920), ".jpg", "image/jpeg")
    img = confere_na_meta(dados)
    assert img.size == (1440, 1800)
    assert parecida(img.getpixel((720, 100)), VERMELHO) and parecida(img.getpixel((720, 1700)), AZUL)
    assert pronta["convertido"] and pronta["mime_type"] == "image/jpeg" and pronta["filename"] == "foto.jpg"


@pytest.mark.parametrize("orientacao", range(1, 9))
def test_as_oito_posicoes_do_exif_saem_como_se_ve(painel, orientacao):
    vista = Image.new("RGB", (400, 480), VERMELHO)
    vista.paste(AZUL, (0, 0, 100, 100))
    volta = {2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM", 5: "TRANSPOSE", 6: "ROTATE_90", 7: "TRANSVERSE", 8: "ROTATE_270"}
    gravada = vista.transpose(Image.Transpose[volta[orientacao]]) if orientacao > 1 else vista
    dados = bytes_de(gravada, exif=exif_de_celular(orientacao))
    medida = inspecionar_midia_bytes(dados, ".jpg")
    assert (medida["largura"], medida["altura"]) == (400, 480)
    img = confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1])
    assert img.size == (400, 480) and parecida(img.getpixel((50, 50)), AZUL) and parecida(img.getpixel((350, 430)), VERMELHO)


def test_webp_vira_jpeg(painel):
    img = confere_na_meta(preparar(painel.cfg, bytes_de(faixas(1080, 1350), "WEBP"), ".webp", "image/webp")[1])
    assert img.size == (1080, 1350)


@pytest.mark.parametrize("modo", ["RGBA", "LA", "P"])
def test_transparencia_vira_fundo_branco(painel, modo):
    img = Image.new("RGBA", (1000, 1000), (0, 0, 0, 0))
    img.paste((*VERMELHO, 255), (0, 0, 500, 1000))
    saida = confere_na_meta(preparar(painel.cfg, bytes_de(img.convert(modo), "PNG"), ".png", "image/png")[1])
    assert parecida(saida.getpixel((900, 500)), (255, 255, 255))
    assert not parecida(saida.getpixel((100, 500)), (255, 255, 255))


def test_cinza_de_16_bits_nao_vira_branco(painel):
    dados = bytes_de(Image.new("I;16", (500, 500), 128 * 256), "PNG")
    assert parecida(confere_na_meta(preparar(painel.cfg, dados, ".png", "image/png")[1]).getpixel((9, 9)), (128, 128, 128))


def test_jpeg_de_12_mb_cabe_no_limite(painel):
    dados = bytes_de(Image.effect_noise((3400, 3400), 90).convert("RGB"), quality=97, subsampling=0)
    assert len(dados) > 12_000_000
    assert confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1]).size == (1440, 1440)


def test_foto_dificil_desce_a_qualidade_ate_caber(painel):
    # Ruído colorido é o pior caso: no maior tamanho que sai daqui, a qualidade 95 passa de 8 MB.
    ruido = Image.merge("RGB", [Image.effect_noise((1440, 2560), 120) for _ in range(3)])
    assert len(bytes_de(ruido, quality=95, subsampling=0)) > 8_000_000
    dados = bytes_de(ruido, quality=98, subsampling=0, exif=exif_de_celular())
    assert confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1], story=True).size == (1440, 2560)


def test_cmyk_vira_rgb(painel):
    dados = bytes_de(faixas(1080, 1080).convert("CMYK"), quality=95)
    assert parecida(confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1]).getpixel((500, 100)), VERMELHO)


def test_perfil_de_cor_e_convertido_para_srgb(painel):
    """Um perfil XYZ tem cores que não são sRGB: sem usar o perfil, o vermelho sai outro."""
    srgb, xyz = ImageCms.createProfile("sRGB"), ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    trocado = _perfil_com_vermelho_e_verde_trocados(xyz.tobytes())
    como_se_ve = ImageCms.profileToProfile(Image.new("RGB", (8, 8), VERMELHO), ImageCms.ImageCmsProfile(io.BytesIO(trocado)), srgb).getpixel((1, 1))
    assert not parecida(como_se_ve, VERMELHO, 40)
    dados = bytes_de(Image.new("RGB", (1000, 1000), VERMELHO), icc_profile=trocado, quality=95)
    assert parecida(confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1]).getpixel((500, 500)), como_se_ve)


def _perfil_com_vermelho_e_verde_trocados(perfil: bytes) -> bytes:
    return perfil.replace(b"rXYZ", b"tXYZ").replace(b"gXYZ", b"rXYZ").replace(b"tXYZ", b"gXYZ")


def test_jpeg_com_segunda_imagem_dentro_sai_simples(painel):
    """Pixel e iPhone gravam uma segunda imagem no mesmo arquivo; o Pillow chama isso de MPO."""
    dados = bytes_de(faixas(2000, 2400), "MPO", save_all=True, append_images=[Image.new("RGB", (200, 240))])
    assert Image.open(io.BytesIO(dados)).format == "MPO"
    assert confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1]).size == (1440, 1728)


def test_jpeg_que_ja_cumpre_a_regra_vai_como_esta(painel):
    dados = bytes_de(faixas(1080, 1350), quality=88)
    pronta, saida = preparar(painel.cfg, dados, ".jpg", "image/jpeg")
    assert saida == dados and not pronta["convertido"]


def test_outras_redes_ficam_como_estao(painel):
    for dados, ext, mime in ((de_celular(900, 1200), ".jpg", "image/jpeg"), (bytes_de(faixas(90, 90), "GIF"), ".gif", "image/gif")):
        assert preparar(painel.cfg, dados, ext, mime, "linkedin")[1] == dados


# --- A medida e o máximo ---


def test_medida_e_a_que_se_ve(painel):
    medida = inspecionar_midia_bytes(de_celular(1200, 1600), ".jpg")
    assert (medida["largura"], medida["altura"], medida["proporcao"]) == (1200, 1600, "3:4")


def test_o_maximo_de_pontos_e_um_so_nas_tres_portas(painel, monkeypatch):
    from app import imagem

    assert imagem.MAX_PIXELS == 64_000_000
    monkeypatch.setattr(imagem, "MAX_PIXELS", 10_000)
    dados = bytes_de(faixas(120, 120), "PNG")
    r = painel.pedir("POST", "/agente/v1/midias", painel.chave(), data={"arquivo": (io.BytesIO(dados), "a.png")})
    assert painel.pedir("GET", "/agente/v1/eu", painel.chave("Outro")).json["limites"]["imagem_milhoes_de_pixels"] == 64
    assert r.status_code == 400 and r.json["erro"] == "imagem_grande" and "120x120" in r.json["estado"]
    with pytest.raises(EstudioErro, match="120x120"):
        registrar_ativo_dam(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", nome_arquivo="a.png", data=dados)
    with pytest.raises(midia_publica.MidiaPublicaErro, match="120x120"):
        preparar(painel.cfg, dados, ".png", "image/png")


def test_webp_enorme_e_recusado_na_entrada(painel, monkeypatch):
    """Aberto, ele ocupa o dobro de um PNG igual: o limite de memória é o mesmo, o de pontos é a metade."""
    from app import imagem

    monkeypatch.setattr(imagem, "MAX_PIXELS", 20_000)
    assert imagem.medir(bytes_de(faixas(120, 120), "PNG")) == (120, 120)
    with pytest.raises(imagem.ImagemGrandeErro, match="WEBP"):
        imagem.medir(bytes_de(faixas(120, 120), "WEBP"))


def test_foto_de_50_milhoes_de_pontos_nao_estoura_a_memoria(tmp_path):
    """Num processo à parte, para medir o pico só da conversão."""
    foto = tmp_path / "grande.jpg"
    Image.new("RGB", (8160, 6144), "teal").save(foto, quality=70)
    pico = subprocess.run(
        [sys.executable, "-c", "import re, sys; from pathlib import Path; from app.imagem import para_jpeg; para_jpeg(Path(sys.argv[1]));"
         "print(int(re.search(r'VmHWM:\\s+(\\d+)', Path('/proc/self/status').read_text())[1]) // 1024)", str(foto)],
        cwd=Path(__file__).parents[1], capture_output=True, text=True, check=True,
    )
    assert int(pico.stdout) < 250


def test_story_altissimo_sai_menor_em_vez_de_falhar(painel):
    """JPEG não passa de 65.500 pontos de altura: falhava depois do ok, com a ordem já reservada."""
    img = confere_na_meta(preparar(painel.cfg, bytes_de(faixas(50, 65501), "PNG"), ".png", "image/png")[1], story=True)
    assert img.height == 2560
    img = confere_na_meta(preparar(painel.cfg, bytes_de(faixas(1080, 2400), "PNG"), ".png", "image/png")[1], story=True)
    assert img.size == (1080, 2400), "captura de tela de celular vai no tamanho dela"


def test_duas_fotos_altas_ao_mesmo_tempo_cabem_na_memoria(tmp_path):
    foto = tmp_path / "alta.png"
    Image.new("RGBA", (1440, 44000), (200, 30, 30, 128)).save(foto)
    pico = subprocess.run(
        [sys.executable, "-c", "import re, sys, threading; from pathlib import Path; from app.imagem import para_jpeg\n"
         "ts = [threading.Thread(target=para_jpeg, args=(Path(sys.argv[1]),)) for _ in range(2)]\n"
         "[t.start() for t in ts]; [t.join() for t in ts]\n"
         "print(int(re.search(r'VmHWM:\\s+(\\d+)', Path('/proc/self/status').read_text())[1]) // 1024)", str(foto)],
        cwd=Path(__file__).parents[1], capture_output=True, text=True, check=True,
    )
    assert int(pico.stdout) < 700, "o trabalhador tem 1 GB"


@pytest.mark.parametrize("valor", [0, 9, 300])
def test_giro_que_nao_existe_e_ignorado_como_no_navegador(painel, valor):
    dados = bytes_de(faixas(1080, 1350), exif=exif_de_celular(valor))
    medida = inspecionar_midia_bytes(dados, ".jpg")
    img = confere_na_meta(preparar(painel.cfg, dados, ".jpg", "image/jpeg")[1])
    assert img.size == (medida["largura"], medida["altura"]) == (1080, 1350)
    assert parecida(img.getpixel((500, 100)), VERMELHO)


@pytest.mark.parametrize("formato", ["PNG", "WEBP"])
def test_imagem_com_movimento_nao_entra(painel, formato):
    """Quem aprova veria o movimento, e a rede receberia só o primeiro quadro."""
    dados = bytes_de(faixas(1080, 1350), formato, save_all=True, append_images=[Image.new("RGB", (1080, 1350), AZUL)])
    with pytest.raises(EstudioErro, match="movimento"):
        salvar(painel, (f"a.{formato.lower()}", dados))
    r = painel.pedir("POST", "/agente/v1/midias", painel.chave(), data={"arquivo": (io.BytesIO(dados), f"a.{formato.lower()}")})
    assert r.status_code == 400


# --- No Estúdio: a pessoa vê o corte antes do ok ---


def salvar(painel, *arquivos: tuple[str, bytes], **campos) -> dict:
    dados = {"titulo": "Pão", "redes": ["instagram"], "legenda_padrao": "Saiu agora.", **campos}
    rec = salvar_peca_estudio(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", arquivos_upload=list(arquivos), **dados)
    peca = painel.sql("SELECT * FROM lote_pecas WHERE revisao_id = ? AND codigo_peca = ?", rec["revisao_id"], rec["codigo_peca"])[0]
    return {**rec, "peca_id": peca["id"], "arquivos": json.loads(peca["arquivos_json"])}


def test_foto_em_pe_e_cortada_pelo_centro_e_a_tela_diz(painel):
    original = de_celular(1200, 1600)
    feito = salvar(painel, ("casa.jpg", original))
    [arquivo] = feito["arquivos"]
    guardado = (painel.cfg.media_dir / arquivo["storage_relpath"]).read_bytes()
    img = confere_na_meta(guardado)
    assert img.size == (arquivo["width"], arquivo["height"]) == (1200, 1500)
    assert parecida(img.getpixel((600, 740)), VERMELHO, 25) and parecida(img.getpixel((600, 760)), AZUL, 25), "o centro continua no centro"
    assert (arquivo["mime_type"], arquivo["ext"], arquivo["bytes"]) == ("image/jpeg", ".jpg", len(guardado))
    assert "Cortamos pelo centro" in painel.abrir(f"/lotes/{feito['lote_id']}").text
    # A original continua na galeria, inteira e com miniatura.
    [ativo] = painel.sql("SELECT * FROM ativos_midia")
    assert (painel.cfg.media_dir / ativo["rel_path"]).read_bytes() == original and (ativo["largura"], ativo["altura"]) == (1200, 1600)
    assert f"/lotes/{feito['lote_id']}/revisoes/" in painel.abrir("/estudio?marca=cafe-aurora").text
    # O que a pessoa viu é o que sai, byte por byte.
    assert preparar(painel.cfg, guardado, ".jpg", "image/jpeg")[1] == guardado


def test_foto_deitada_demais_tambem_e_cortada(painel):
    [arquivo] = salvar(painel, ("faixa.png", bytes_de(faixas(3000, 1000), "PNG")))["arquivos"]
    assert confere_na_meta((painel.cfg.media_dir / arquivo["storage_relpath"]).read_bytes()).size == (1440, 754)


def test_foto_na_regra_nao_e_tocada_nem_avisada(painel):
    dados = bytes_de(faixas(1080, 1350), "PNG")
    feito = salvar(painel, ("ok.png", dados))
    assert feito["arquivos"][0]["sha256"] == hashlib.sha256(dados).hexdigest()
    assert "Cortamos" not in painel.abrir(f"/lotes/{feito['lote_id']}").text


def test_carrossel_segue_a_proporcao_da_primeira(painel):
    feito = salvar(painel, ("a.png", bytes_de(faixas(1080, 1080), "PNG")), ("b.png", bytes_de(faixas(1080, 1350), "PNG")), ("c.jpg", de_celular(1200, 1600)))
    assert [(a["width"], a["height"]) for a in feito["arquivos"]] == [(1080, 1080), (1080, 1080), (1200, 1200)]
    assert ["cortada_de" in a for a in feito["arquivos"]] == [False, True, True]


@pytest.mark.parametrize("campos", [{"formato": "story"}, {"redes": ["linkedin"]}])
def test_story_e_outra_rede_passam_sem_corte(painel, campos):
    dados = bytes_de(faixas(1080, 1920), "PNG")
    assert salvar(painel, ("em-pe.png", dados), **campos)["arquivos"][0]["sha256"] == hashlib.sha256(dados).hexdigest()


def test_salvar_de_novo_nao_corta_outra_vez(painel):
    """Todo corte cabe na própria regra, com qualquer medida: editar a legenda não pode mexer na foto."""
    fotos = [("a.png", bytes_de(faixas(1441, 1853), "PNG")), ("b.png", bytes_de(faixas(1501, 977), "PNG")), ("c.png", bytes_de(faixas(733, 1999), "PNG"))]
    antes = salvar(painel, *fotos, lote_codigo="padaria", codigo_peca="P01")
    depois = salvar(painel, lote_codigo="padaria", codigo_peca="P01", legenda_padrao="Outra legenda.")
    assert depois["revisao_numero"] == 2 and depois["arquivos"] == antes["arquivos"]


def test_direito_negado_na_original_segura_a_cortada(painel):
    feito = salvar(painel, ("casa.jpg", de_celular(1200, 1600)))
    with connect(painel.cfg.db_path) as conn:
        conn.execute("UPDATE ativos_midia SET status_direitos = 'restrito'")
        marca_id = conn.execute("SELECT id FROM marcas WHERE slug = 'cafe-aurora'").fetchone()[0]
        assert "restrito" in estudio.verificar_bloqueio_direitos_arquivos(conn, marca_id=marca_id, arquivos=feito["arquivos"], hoje_iso="2026-12-24")


@pytest.mark.parametrize("campos,trecho", [
    ({"formato": "reels"}, "um vídeo só"),
    ({"formato": "story", "arquivos_upload": [("a.jpg", None), ("b.jpg", None)]}, "Cada Story"),
    ({"legenda_padrao": "Pão " + " ".join(f"#pao{i}" for i in range(31))}, "31 hashtags"),
    ({"legenda_padrao": "Obrigada " + " ".join(f"@casa{i}" for i in range(21))}, "21 contas"),
])
def test_o_que_a_rede_recusaria_para_antes_do_ok(painel, campos, trecho):
    foto_boa = bytes_de(faixas(1080, 1350))
    campos = {"arquivos_upload": [("a.jpg", None)], "legenda_padrao": "Pão quente.", **campos}
    campos["arquivos_upload"] = [(nome, foto_boa) for nome, _ in campos["arquivos_upload"]]
    with pytest.raises(EstudioErro, match=trecho):
        salvar_peca_estudio(painel.cfg, painel.pessoa, marca_slug="cafe-aurora", titulo="Pão", redes=["instagram"], **campos)
    assert not painel.sql("SELECT 1 FROM lotes")


def test_erro_ao_salvar_nao_apaga_o_que_a_pessoa_escreveu(painel):
    escrito = {
        "marca": "cafe-aurora", "titulo": "Bolo de sábado", "redes": ["instagram", "linkedin"], "legenda_padrao": "Saiu do forno.\n\nVem buscar.",
        "legenda_linkedin": "Só para o LinkedIn", "primeiro_comentario": "Link na bio", "agendado_para": "2030-01-10T08:00", "formato": "reels",
    }
    r = painel.clicar("/estudio/salvar", **escrito, arquivos=(io.BytesIO(bytes_de(faixas(1080, 1350))), "bolo.jpg"))
    pagina = r.get_data(as_text=True)
    assert r.status_code == 400 and "um vídeo só" in pagina and "continua aqui." in pagina
    for trecho in ('value="Bolo de sábado"', "Saiu do forno.\n\nVem buscar.</textarea>", "Só para o LinkedIn</textarea>", 'value="Link na bio"', 'value="2030-01-10T08:00"'):
        assert trecho in pagina.replace("\r\n", "\n"), trecho
    assert re.search(r'value="linkedin" checked', pagina) and re.search(r'value="reels" selected', pagina)
    # A foto já entrou na galeria: fica marcada, e basta trocar o formato.
    ativo = re.search(r'name="ativos_ids" value="(\d+)" checked', pagina).group(1)
    r = painel.clicar("/estudio/salvar", **{**escrito, "formato": "imagem", "ativos_ids": ativo})
    assert r.status_code == 303 and "/lotes/" in r.headers["Location"]


def test_arquivo_que_nao_entrou_e_pedido_de_novo(painel):
    r = painel.clicar("/estudio/salvar", marca="cafe-aurora", titulo="Bolo", redes="instagram", legenda_padrao="Pão", arquivos=(io.BytesIO(b"nada"), "bolo.heic"))
    pagina = r.get_data(as_text=True)
    assert r.status_code == 400 and "iPhone" in pagina and "escolha a imagem de novo" in pagina and 'value="Bolo"' in pagina


def test_editar_mostra_o_texto_que_e_so_de_uma_rede(painel):
    rec = salvar_peca_estudio(
        painel.cfg, painel.pessoa, marca_slug="cafe-aurora", titulo="Bolo", redes=["instagram", "linkedin"], legenda_padrao="Geral",
        legendas_por_rede={"linkedin": "Texto do LinkedIn"}, arquivos_upload=[("a.jpg", bytes_de(faixas(1080, 1350)))],
    )
    pagina = painel.abrir(f"/estudio?marca=cafe-aurora&lote_id={rec['lote_id']}&peca=P01").get_data(as_text=True)
    assert "Texto do LinkedIn</textarea>" in pagina and "Editar “Bolo”" in pagina


@pytest.mark.parametrize("formato,segundos,passa", [("story", 60.2, True), ("story", 75, False), ("reels", 2, False), ("reels", 75, True), ("reels", 901, False)])
def test_duracao_do_video_se_confere_antes_do_ok(formato, segundos, passa):
    video = [{"mime_type": "video/mp4", "duration_seconds": segundos}]
    if passa:
        return estudio._conferir_duracao_no_instagram(video, formato)
    with pytest.raises(EstudioErro, match="3 segundos"):
        estudio._conferir_duracao_no_instagram(video, formato)


def test_gif_nao_vai_para_o_instagram(painel):
    gif = bytes_de(faixas(1080, 1080), "GIF")
    for formato in ("", "story"):
        with pytest.raises(EstudioErro, match="GIF.*vídeo"):
            salvar(painel, ("anima.gif", gif), formato=formato)
    assert salvar(painel, ("anima.gif", gif), redes=["linkedin"])["arquivos"][0]["mime_type"] == "image/gif"


@pytest.mark.parametrize("nome", ["IMG_0001.HEIC", "IMG_0001.jpg"])
def test_heic_diz_que_e_foto_de_iphone(painel, nome):
    dados = b"\0\0\0\x18ftypheic\0\0\0\0mif1heic" + b"\0" * 64
    with pytest.raises(EstudioErro, match="iPhone.*JPG"):
        salvar(painel, (nome, dados))
    r = painel.pedir("POST", "/agente/v1/midias", painel.chave(), data={"arquivo": (io.BytesIO(dados), nome)})
    assert r.status_code == 400 and "iPhone" in r.json["estado"] and "JPG" in r.json["como_corrigir"]


def test_foto_pela_metade_nao_entra(painel):
    inteira = bytes_de(Image.effect_noise((800, 1000), 60).convert("RGB"))
    with pytest.raises(EstudioErro, match="não abre"):
        salvar(painel, ("cortada.jpg", inteira[: len(inteira) // 2]))


def test_foto_pela_metade_tambem_nao_entra_por_zip(painel, tmp_path):
    inteira = bytes_de(Image.effect_noise((800, 1000), 60).convert("RGB"))
    for nome, dados, entra in (("boa", inteira, True), ("cortada", inteira[: len(inteira) // 2], False)):
        pasta = tmp_path / nome
        pasta.mkdir()
        (pasta / "foto.jpg").write_bytes(dados)
        (pasta / "manifesto-tecnico.json").write_text(json.dumps({
            "marca": "cafe-aurora", "lote": nome, "nome": nome,
            "pecas": [{
                "id": "P01", "titulo": "Pão", "formato": "imagem", "redes": ["instagram"], "legendas": {"padrao": "Pão"},
                "arquivos": [{"arquivo": "foto.jpg", "sha256": hashlib.sha256(dados).hexdigest()}],
            }],
        }))
        if entra:
            assert importar_lote(painel.cfg, pasta, marca_slug="cafe-aurora")["lote_id"]
        else:
            with pytest.raises(LoteValidacaoErro, match="foto.jpg: A imagem não abre"):
                importar_lote(painel.cfg, pasta, marca_slug="cafe-aurora")


# --- O agente corta sozinho: o painel ensina ---


def propor(painel, chave: str, fotos: list[bytes], **campos):
    corpo = {"titulo": "Pão", "legenda": "Saiu agora.", "feito_com_ia": False, "midias": painel.enviar(chave, *fotos), **campos}
    return painel.pedir("POST", "/agente/v1/posts", chave, json=corpo)


def test_agente_aprende_a_proporcao(painel):
    chave = painel.chave()
    r = propor(painel, chave, [de_celular(1200, 1600)])
    assert r.status_code == 400
    for trecho in ("1200x1600", "0,750", "4:5", "1,91:1", "1080x1350"):
        assert trecho in r.json["estado"], trecho
    r = propor(painel, chave, [bytes_de(faixas(1080, 1080), "PNG"), bytes_de(faixas(1080, 1350), "PNG")])
    assert r.status_code == 400 and "primeira" in r.json["estado"]
    assert painel.sql("SELECT COUNT(*) FROM lotes")[0][0] == 0
    assert propor(painel, chave, [bytes_de(faixas(1080, 1350), "PNG")]).status_code == 201
    assert propor(painel, chave, [bytes_de(faixas(1080, 1920), "PNG")], formato="story").status_code == 201
    assert propor(painel, chave, [bytes_de(faixas(1080, 1921), "PNG")], redes=["linkedin"]).status_code == 201


def test_agente_sem_ferramenta_pede_o_corte_ao_painel(painel):
    chave = painel.chave()
    r = propor(painel, chave, [de_celular(1200, 1600)])
    assert "cortar_pelo_centro" in r.json["estado"]
    r = propor(painel, chave, [de_celular(1200, 1600)], cortar_pelo_centro=True)
    assert r.status_code == 201 and "conferir o corte" in r.json["foto_cortada"]
    lote = r.json["onde_a_pessoa_aprova"].removeprefix("http://127.0.0.1:3147")
    assert "Cortamos pelo centro" in painel.abrir(lote).get_data(as_text=True)
    # A versão que só muda o texto guarda o corte e o número da foto que o agente mandou.
    antes = painel.pedir("GET", f"/agente/v1/propostas/{r.json['proposta']}", chave).json
    nova = painel.pedir("POST", f"/agente/v1/posts/{r.json['proposta']}/versoes", chave, json={"versao_atual": 1, "legenda": "Outro texto."})
    assert nova.status_code == 201 and "foto_cortada" in nova.json
    depois = painel.pedir("GET", f"/agente/v1/propostas/{r.json['proposta']}", chave).json
    assert depois["conteudo"]["midias"] == antes["conteudo"]["midias"] and depois["conteudo"]["midias"][0]["midia"]
    assert "foto_cortada" not in propor(painel, chave, [bytes_de(faixas(1080, 1350), "PNG")], cortar_pelo_centro=True).json


# --- A última barreira ---


def conta_ig(painel) -> int:
    agora = "2026-12-24T00:00:00Z"
    with connect(painel.cfg.db_path) as conn:
        return conn.execute(
            "INSERT INTO contas_sociais (marca_id, rede_slug, provedor, postiz_id, nome, criado_em, atualizado_em)"
            " SELECT id, 'instagram', 'instagram-unified', 'meta-ig:17841400000000001', 'Café', ?, ? FROM marcas"
            " WHERE slug = 'cafe-aurora'", (agora, agora),
        ).lastrowid


@pytest.mark.parametrize(("foto", "formato", "motivo"), [
    (faixas(1200, 1600), "PNG", "alta demais"), (faixas(3000, 1000), "PNG", "larga demais"), (faixas(500, 500), "GIF", "GIF"),
])
def test_ordem_para_o_instagram_recusa_o_que_nao_sairia(painel, monkeypatch, foto, formato, motivo):
    """Como se o post tivesse entrado por ZIP ou pela linha de comando, sem passar pelo Estúdio."""
    monkeypatch.setattr(estudio, "_ajustar_ao_instagram", lambda cfg, slug, arquivos, formato, **k: arquivos, raising=False)
    feito = salvar(painel, (f"foto.{formato.lower()}", bytes_de(foto, formato)))
    registrar_decisao(painel.cfg, sessao=painel.pessoa, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], acao="aprovar_sem_publicar")
    with pytest.raises(OrdemValidacaoErro, match=motivo):
        criar_ordem_envio(
            painel.cfg, painel.pessoa, lote_id=feito["lote_id"], revisao_id=feito["revisao_id"], peca_id=feito["peca_id"], conta_id=conta_ig(painel),
        )
    assert painel.sql("SELECT COUNT(*) FROM ordens_envio")[0][0] == 0


# --- O ciclo inteiro ---


@pytest.mark.parametrize(("formato", "tamanho"), [("", (1440, 1800)), ("story", (1440, 1920))])
def test_do_celular_ao_instagram(tmp_path, formato, tamanho):
    """Estúdio, ok, programar e enviar, com a Meta simulada baixando pela porta de mídia de verdade."""
    from app.web import create_app

    cfg = cfg_de_casa(tmp_path)
    sessao = entrar(cfg)
    meta = MetaSimulada()
    cliente = MetaInstagramClient(transport=meta)
    conta = conectar_por_token(cfg, sessao, marca_slug="cafe-aurora", access_token=TOKEN_IG, client=cliente)["conta"]
    tela = create_app(cfg).test_client()
    base = "http://127.0.0.1:3147"
    assert tela.post("/entrar", base_url=base, headers={"Origin": base}, data={"usuario": "dona", "senha": "SenhaDeTeste!2026"}).status_code == 303
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', tela.get("/", base_url=base).text).group(1)

    r = tela.post("/estudio/salvar", base_url=base, headers={"Origin": base}, data={
        "csrf_token": csrf, "marca": "cafe-aurora", "titulo": "Pão", "redes": "instagram", "legenda_padrao": "Saiu agora.", "formato": formato,
        "arquivos": (io.BytesIO(de_celular(3072, 4096)), "PXL_0001.jpg"),
    })
    assert r.status_code == 303 and "erro=" not in r.headers["Location"], r.headers["Location"]
    lote_id = int(re.search(r"/lotes/(\d+)", r.headers["Location"]).group(1))
    assert ("Cortamos pelo centro" in tela.get(f"/lotes/{lote_id}", base_url=base).text) is (formato == "")
    with connect(cfg.db_path) as conn:
        peca = conn.execute("SELECT p.id, p.revisao_id FROM lote_pecas p JOIN lotes l ON l.revisao_atual_id = p.revisao_id WHERE l.id = ?", (lote_id,)).fetchone()
    r = tela.post(f"/lotes/{lote_id}/decisao", base_url=base, headers={"Origin": base}, data={
        "csrf_token": csrf, "revisao_id": peca["revisao_id"], "acao": "aprovar_sem_publicar",
    })
    assert r.status_code == 303
    criar_ordem_envio(cfg, sessao, lote_id=lote_id, revisao_id=peca["revisao_id"], peca_id=peca["id"], conta_id=conta["id"], clock=time.time)
    with porta_no_ar(cfg) as porta:
        meta.porta = porta
        feito = processar_ordens(cfg, RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(cfg, client=cliente)), coletar_metricas=False)
    assert feito["publicadas_confirmadas"] == 1
    [(_, status, tipo, entregue)] = meta.baixados
    assert (status, tipo) == (200, "image/jpeg")
    img = confere_na_meta(entregue, story=formato == "story")
    assert img.size == tamanho
    assert parecida(img.getpixel((700, 200)), VERMELHO) and parecida(img.getpixel((700, tamanho[1] - 200)), AZUL)
