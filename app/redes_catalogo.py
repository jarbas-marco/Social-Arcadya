"""Catálogo declarativo das redes suportadas pelo social-arcadya (Postiz v2.26.0)."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

DATA_PATH = Path(__file__).resolve().parent / "data/redes_postiz_v2_26_0.json"

_ALIASES = {
    "instagram": "instagram",
    "instagram-standalone": "instagram",
    "instagram-unified": "instagram",
    "ig": "instagram",
    "tiktok": "tiktok",
    "tiktok-business": "tiktok",
    "tiktok business": "tiktok",
    "facebook": "facebook",
    "facebook pages": "facebook",
    "threads": "threads",
    "youtube": "youtube-shorts",
    "youtube shorts": "youtube-shorts",
    "youtube-shorts": "youtube-shorts",
    "linkedin": "linkedin",
    "linkedin-page": "linkedin",
    "pinterest": "pinterest",
    "x": "x",
    "x (twitter)": "x",
    "twitter": "x",
    "kwai": "kwai",
}

_RECEIPT_HOST_RULES = {
    "instagram": ({"instagram.com", "www.instagram.com"}, re.compile(r"^/(?:p|reel|reels)/[A-Za-z0-9_-]+/?$")),
    "tiktok": ({"tiktok.com", "www.tiktok.com"}, re.compile(r"^/@[A-Za-z0-9._-]+/video/[0-9]+/?$")),
    "facebook": ({"facebook.com", "www.facebook.com", "fb.watch"}, re.compile(r"^/.+/.+$")),
    "threads": ({"threads.net", "www.threads.net", "threads.com", "www.threads.com"}, re.compile(r"^/@[A-Za-z0-9._-]+/post/[A-Za-z0-9_-]+/?$")),
    "youtube-shorts": ({"youtube.com", "www.youtube.com", "youtu.be"}, re.compile(r"^/(?:shorts/[A-Za-z0-9_-]+|watch|[A-Za-z0-9_-]{6,})/?$")),
    "linkedin": ({"linkedin.com", "www.linkedin.com"}, re.compile(r"^/(?:feed/update/|posts/).+")),
    "pinterest": ({"pinterest.com", "www.pinterest.com", "br.pinterest.com", "pin.it"}, re.compile(r"^/(?:pin/[0-9]+|[A-Za-z0-9_-]+)/?$")),
    "x": ({"x.com", "www.x.com", "twitter.com", "www.twitter.com"}, re.compile(r"^/[A-Za-z0-9_]+/status/[0-9]+/?$")),
    "kwai": ({"kwai.com", "www.kwai.com", "k.kwai.com", "s.kw.ai"}, re.compile(r"^/.+")),
}


@lru_cache(maxsize=1)
def carregar_catalogo() -> dict:
    return json.loads(DATA_PATH.read_text(encoding="utf-8"))


def listar_redes() -> list[dict]:
    return [dict(r) for r in carregar_catalogo()["redes"]]


def normalizar_slug_rede(valor: str | None) -> str | None:
    if not isinstance(valor, str) or not valor.strip():
        return None
    key = valor.strip().lower()
    return _ALIASES.get(key)


def obter_rede(chave_ou_provedor: str | None) -> dict | None:
    slug = normalizar_slug_rede(chave_ou_provedor)
    if not slug:
        return None
    for item in carregar_catalogo()["redes"]:
        if item["slug"] == slug:
            return dict(item)
    return None


def obter_rede_por_provedor(provedor: str | None) -> dict | None:
    if not isinstance(provedor, str) or not provedor.strip():
        return None
    p = provedor.strip()
    for item in carregar_catalogo()["redes"]:
        if item.get("provedor") == p or p in (item.get("provedores_alternativos") or []):
            return dict(item)
    return None


def resolver_modo_efetivo(rede: dict, *, autorizar_gasto_x: bool = False) -> str:
    """Resolve se a rede opera em modo automatico ou manual_assistido.

    Kwai é permanentemente manual_assistido.
    X fica travado em manual_assistido a menos que autorizar_gasto_x=True (SOCIAL_AUTORIZAR_GASTO_X=1).
    """
    if not rede.get("provedor"):
        return "manual_assistido"
    if rede.get("requer_autorizacao_gasto"):
        return "automatico" if autorizar_gasto_x else "manual_assistido"
    return str(rede.get("modo_padrao") or "manual_assistido")


def listar_provedores_automaticos(*, autorizar_gasto_x: bool = False) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for rede in carregar_catalogo()["redes"]:
        provedor = rede.get("provedor")
        if provedor and resolver_modo_efetivo(rede, autorizar_gasto_x=autorizar_gasto_x) == "automatico":
            out[provedor] = dict(rede)
    return out


def listar_todos_provedores_postiz() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for rede in carregar_catalogo()["redes"]:
        if rede.get("provedor"):
            out[rede["provedor"]] = dict(rede)
    return out


def identidade_recibo(rede: str, url: str) -> tuple[str, str]:
    """Perfil, se exposto, e referência estável de um permalink já validado."""
    u = urlsplit(url)
    caminho = u.path.strip("/")
    partes = caminho.split("/")
    perfil = ""
    if rede in ("x", "threads", "tiktok") or (rede == "kwai" and caminho.startswith("@")):
        perfil = partes[0].removeprefix("@").casefold()
    if rede == "youtube-shorts" and caminho == "watch":
        return perfil, u.query.removeprefix("v=")
    if rede in ("instagram", "x", "threads", "tiktok", "youtube-shorts"):
        return perfil, partes[-1]
    if rede == "kwai" and caminho.startswith("@") and "/video/" in caminho:
        return perfil, partes[-1]
    return perfil, caminho


def validar_recibo_nativo(
    rede_ou_provedor: str,
    rede_post_id: str | None,
    rede_url: str | None,
    *,
    exigir_id: bool = True,
) -> bool:
    """Valida recibo nativo (permalink HTTPS específico do post + ID nativo quando exigido).

    Nunca aceita URL de perfil ou ID genérico do Postiz como comprovação de publicação.
    """
    rede = obter_rede(rede_ou_provedor) or obter_rede_por_provedor(rede_ou_provedor)
    if not rede:
        return False
    if exigir_id:
        if not isinstance(rede_post_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{3,128}", rede_post_id.strip()):
            return False
    if not isinstance(rede_url, str) or not rede_url.strip():
        return False
    try:
        u = urlsplit(rede_url.strip())
    except ValueError:
        return False
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.port is not None:
        return False
    # Para recibos automáticos, proíbe query/fragment exceto YouTube /watch?v=
    if rede["slug"] != "youtube-shorts" and (u.query or u.fragment):
        return False
    hosts, path_re = _RECEIPT_HOST_RULES[rede["slug"]]
    if u.hostname.lower() not in hosts:
        return False
    if not path_re.fullmatch(u.path or ""):
        return False
    if rede["slug"] == "tiktok" and rede_post_id:
        # Garante que o ID do vídeo na URL corresponde ao releaseId retornado
        if not u.path.rstrip("/").endswith("/video/" + rede_post_id.strip()):
            return False
    return True
