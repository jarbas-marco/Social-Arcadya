"""O que o Instagram aceita de foto, e a foto pronta para sair. A regra mora só aqui.

https://developers.facebook.com/documentation/instagram-platform/instagram-graph-api/reference/ig-user/media"""
from __future__ import annotations

import io
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageCms

MAX_PIXELS = 64_000_000  # do painel inteiro: porta do agente, Estúdio e conversão
MAX_BYTES = 8_000_000
LARGURA_MAX, ALTURA_MAX = 1440, 2560  # a largura é da Meta; a altura é a de um story nessa largura
FAIXA = "de 4:5 (0,8:1) a 1,91:1"

_GIRAR = {
    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180, 4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE, 8: Image.Transpose.ROTATE_90,
}
_MARCAS_HEIC = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1")
# Uma foto grande aberta ocupa centenas de MB: duas ao mesmo tempo não cabem no contêiner.
_UMA_POR_VEZ = threading.Lock()


class ImagemErro(ValueError):
    """A foto não serve; a mensagem diz por quê."""


class ImagemGrandeErro(ImagemErro):
    """Pontos demais para abrir com segurança."""


def eh_heic(inicio: bytes) -> bool:
    return inicio[4:8] == b"ftyp" and inicio[8:12] in _MARCAS_HEIC


@contextmanager
def _abrir(origem: Path | bytes) -> Iterator[Image.Image]:
    try:
        with Image.open(io.BytesIO(origem) if isinstance(origem, bytes) else origem, formats=("JPEG", "PNG", "WEBP")) as img:
            # O leitor de WEBP guarda quatro cópias da foto. JPEG e PNG, no máximo três.
            maximo = MAX_PIXELS // 2 if img.format == "WEBP" else MAX_PIXELS
            if img.width * img.height > maximo:
                raise ImagemGrandeErro(
                    f"A imagem tem {img.width}x{img.height} pixels. O máximo é {maximo // 10**6} milhões{' em WEBP' if img.format == 'WEBP' else ''}."
                )
            # Quem aprova veria o movimento, e a rede receberia só o primeiro quadro. JPEG com segunda foto dentro é normal em celular.
            if img.format in ("PNG", "WEBP") and getattr(img, "is_animated", False):
                raise ImagemErro("A imagem tem movimento. Use um vídeo.")
            yield img
    except ImagemErro:
        raise
    except Image.DecompressionBombError as exc:
        raise ImagemGrandeErro(f"A imagem tem pixels demais. O máximo é {MAX_PIXELS // 10**6} milhões.") from exc
    except Exception as exc:  # o decodificador levanta tipos variados para arquivo quebrado
        raise ImagemErro("A imagem não abre: parece cortada ou corrompida.") from exc


def _orientacao(img: Image.Image) -> int:
    """Só o EXIF, como o navegador. O Pillow também olharia o XMP."""
    exif = Image.Exif()
    exif.load(img.info.get("exif") or b"")
    valor = exif.get(0x0112, 1)
    return valor if valor in _GIRAR else 1


def _como_se_ve(img: Image.Image) -> tuple[int, int]:
    return img.size[::-1] if _orientacao(img) in (5, 6, 7, 8) else img.size


def medir(origem: Path | bytes, *, so_cabecalho: bool = False) -> tuple[int, int]:
    """Largura e altura já giradas pelo EXIF. Lê a foto inteira, porque arquivo pela metade tem cabeçalho bom."""
    with _UMA_POR_VEZ, _abrir(origem) as img:
        medida = _como_se_ve(img)
        if not so_cabecalho:
            img.draft(None, (1, 1))
            img.load()
        return medida


def _encaixar(largura: int, altura: int, proporcao: float | None = None) -> tuple[int, int]:
    """Maior recorte que o feed aceita, na proporção pedida quando houver. Dois pontos de folga são só arredondamento."""
    if proporcao and abs(largura - altura * proporcao) > 2:
        if largura > altura * proporcao:
            largura = round(altura * proporcao)
        else:
            altura = round(largura / proporcao)
    if largura * 5 < altura * 4:
        altura = largura * 5 // 4
    elif largura * 100 > altura * 191:
        largura = altura * 191 // 100
    return largura, altura


def conferir_para_instagram(fotos: list[tuple[str, Path]], *, story: bool) -> list[tuple[tuple[int, int], str]]:
    """Para cada foto (nome, caminho), o recorte que o Instagram aceita e por que ela não vai como está, ou vazio."""
    saida: list[tuple[tuple[int, int], str]] = []
    for nome, caminho in fotos:
        if caminho.suffix == ".gif":
            raise ImagemErro("O Instagram não aceita GIF. Use um vídeo.")
        # Só o cabeçalho: a foto já foi lida inteira ao entrar, e quem cria a ordem está com o banco travado.
        medida = largura, altura = medir(caminho, so_cabecalho=True)
        # Story não tem faixa. No carrossel, a Meta corta todas pela primeira.
        recorte = medida if story else _encaixar(largura, altura, saida[0][0][0] / saida[0][0][1] if saida else None)
        motivo = ""
        if recorte != medida:
            proporcao = f"{largura / altura:.3f}:1".replace(".", ",")
            motivo = f"“{nome}” tem {largura}x{altura}, proporção {proporcao}. "
            if _encaixar(largura, altura) == medida:
                motivo += "É diferente da primeira, e o Instagram corta o carrossel todo pela primeira."
            else:
                motivo += f"É {'alta' if largura < altura else 'larga'} demais: no feed, o Instagram aceita {FAIXA}."
        saida.append((recorte, motivo))
    return saida


def ja_cumpre(caminho: Path) -> bool:
    """JPEG no tamanho certo e sem nenhum metadado, nem o que diria para girar."""
    with _abrir(caminho) as img:
        return (
            (img.format, img.mode) == ("JPEG", "RGB") and img.width <= LARGURA_MAX and img.height <= ALTURA_MAX and caminho.stat().st_size <= MAX_BYTES
            and {nome for nome, _ in img.applist} <= {"APP0", "APP14"}
        )


def para_jpeg(origem: Path, recorte: tuple[int, int] | None = None) -> bytes:
    """A mesma imagem em JPEG sRGB, em pé, dentro de 1440x2560 e 8 MB, sem EXIF nem GPS. `recorte` corta pelo centro."""
    # Tudo aqui dentro: qualquer falha vira ImagemErro, e só uma foto grande ocupa a memória por vez.
    with _UMA_POR_VEZ, _abrir(origem) as img:
        orientacao, perfil = _orientacao(img), img.info.get("icc_profile")
        corte = recorte or _como_se_ve(img)
        escala = min(1.0, LARGURA_MAX / corte[0], ALTURA_MAX / corte[1])
        tamanho = max(1, round(corte[0] * escala)), max(1, round(corte[1] * escala))
        if orientacao >= 5:  # daqui até girar, as contas são nos pontos do arquivo
            corte, tamanho = corte[::-1], tamanho[::-1]
        largura, altura = img.size
        # O JPEG já é lido menor, o que poupa memória; o dobro do tamanho final preserva a nitidez.
        img.draft(None, (max(1, round(largura * escala * 2)), max(1, round(altura * escala * 2))))
        img.load()
        if img.mode.startswith("I;16"):
            foto = img.point(lambda ponto: ponto * (1 / 256)).convert("L")
        elif img.has_transparency_data and img.mode not in ("RGBA", "LA"):
            foto = img.convert("RGBA")
        else:
            foto = img.convert("RGB") if img.mode in ("P", "1") else img
        x, y = (largura - corte[0]) / 2 * img.width / largura, (altura - corte[1]) / 2 * img.height / altura
        foto = foto.resize(tamanho, Image.Resampling.LANCZOS, box=(x, y, img.width - x, img.height - y))
        if foto.mode in ("RGBA", "LA"):
            frente = foto.convert("RGBA")
            foto = Image.new("RGB", foto.size, "white")
            foto.paste(frente, mask=frente.getchannel("A"))
        foto = _para_srgb(foto, perfil)
        if orientacao in _GIRAR:
            foto = foto.transpose(_GIRAR[orientacao])
        foto.info.clear()
        for qualidade in range(95, 25, -10):
            saida = io.BytesIO()
            # Sem `optimize`: com ele, o Pillow reserva memória de menos e foto muito ruidosa falha.
            foto.save(saida, "JPEG", quality=qualidade, subsampling=0)
            if saida.tell() <= MAX_BYTES:
                return saida.getvalue()
        raise ImagemErro(f"A imagem não cabe em {MAX_BYTES // 10**6} MB, o limite do Instagram.")


def _para_srgb(foto: Image.Image, perfil: bytes | None) -> Image.Image:
    if perfil:
        try:
            origem = ImageCms.ImageCmsProfile(io.BytesIO(perfil))
            return ImageCms.profileToProfile(foto, origem, ImageCms.createProfile("sRGB"), outputMode="RGB")
        except (ImageCms.PyCMSError, OSError):
            pass  # perfil quebrado ou de outro tipo de cor: vale a conversão comum
    return foto.convert("RGB")
