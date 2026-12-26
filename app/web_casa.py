"""Rotas de quem instala em casa: endereço de mídia e quem libera verba. Todas só do administrador."""
from __future__ import annotations

import io
import secrets
import sqlite3
import time
from typing import Callable

import requests
from PIL import Image
from flask import Flask, abort, g, redirect, render_template, request

from app import saida_midia
from app.ads_alcada import definir_alcadas, eh_administrador, ler_definicao
from app.auth import AuthErro
from app.autorizacao import recolher_oks_de_anuncio
from app.config import AppConfig, ConfigErro
from app.midia_publica import _assinar_token
from app.ordens import recolher_ordens_sem_ok

AVISOS_MIDIA = {
    "ok": ("ok", "O endereço de mídia chega na porta certa. Falta conferir de fora: abra-o no celular, sem o Wi-Fi. "
                 "Página não encontrada, ou em branco, é o esperado."),
    "sem_endereco": ("danger", "Falta preencher SOCIAL_MEDIA_PUBLIC_URL no arquivo .env e subir de novo."),
    "sem_resposta": ("danger", "O endereço de mídia não respondeu. Confira se o túnel está ligado e se o nome está certo."),
    "outro_lugar": ("danger", "O endereço respondeu, mas não chegou na porta de mídia. O túnel precisa apontar para a "
                              "porta de mídia, nunca para a do painel."),
}


def conferir_endereco_de_midia(
    cfg: AppConfig,
    *,
    buscar: Callable[[str], bytes] | None = None,
    clock: Callable[[], float] = time.time,
) -> str:
    """Põe um ponto branco na saída, busca pela internet, compara e apaga. Não envolve post nenhum."""
    if not cfg.media_public_url:
        return "sem_endereco"
    token_id, expira = secrets.token_hex(16), int(clock()) + 60
    nome = f"{token_id}.{expira}.{_assinar_token(cfg.load_secrets(), token_id, expira)}"
    imagem = io.BytesIO()
    Image.new("L", (1, 1), 255).save(imagem, "PNG")
    prova = imagem.getvalue() + secrets.token_bytes(16)
    saida_midia.por_prova(cfg, nome, prova)
    try:
        chegou = (buscar or _buscar)(f"{cfg.media_public_url}/midia-pub/{nome}")
    except requests.RequestException:
        return "sem_resposta"
    finally:
        saida_midia.apagar(cfg, [token_id])
    return "ok" if chegou == prova else "outro_lugar"


def _buscar(url: str) -> bytes:
    with requests.Session() as sessao:
        sessao.trust_env = False
        with sessao.get(url, timeout=(5, 10), allow_redirects=False, stream=True) as resposta:
            return resposta.raw.read(4096)


def registrar_rotas_casa(app: Flask, config: AppConfig, *, clock: Callable[[], float] = time.time) -> None:
    def so_administrador() -> None:
        if not eh_administrador(config, g.sessao):
            abort(403)

    app.jinja_env.globals["eh_administrador"] = lambda sessao: eh_administrador(config, sessao)
    app.jinja_env.globals["midia_base_url"] = config.midia_base_url if config.midia_alcancavel else ""
    app.jinja_env.globals["midia_separada"] = bool(config.media_public_url)
    app.jinja_env.globals["painel_local"] = config.acesso_local
    app.jinja_env.globals["verba_definida"] = lambda: bool(ler_definicao(config)["contas"])

    @app.after_request
    def _recolher_links(resposta):
        # Todo ok retirado, versão nova, cancelamento, conta desligada ou acesso perdido chega por um pedido que
        # escreve. Conferir aqui, antes de responder, cobre todos sem depender de cada tela lembrar.
        if request.method not in ("GET", "HEAD"):
            try:
                saida_midia.recolher_links_sem_ok(config, clock=clock)
            except (sqlite3.Error, OSError):
                app.logger.exception("Não recolhi os links agora; o trabalhador recolhe no próximo ciclo.")
            if g.get("sessao") is not None and g.sessao.administrador and resposta.status_code < 400:
                # Só o administrador muda acesso, marca e verba. Quem perde um deles perde já os oks que deu: devolver não os traz de volta.
                try:
                    recolher_oks_de_anuncio(config, clock=clock)
                    recolher_ordens_sem_ok(config, clock=clock)
                except sqlite3.Error:
                    app.logger.exception("Não recolhi os oks agora; o trabalhador recolhe no próximo ciclo.")
        return resposta

    @app.context_processor
    def _aviso_midia():
        return {"aviso_midia": AVISOS_MIDIA.get(request.args.get("midia") or "") if request.path == "/redes" else None}

    @app.post("/redes/midia/testar")
    def redes_testar_midia_route():
        so_administrador()
        return redirect(f"/redes?midia={conferir_endereco_de_midia(config, clock=clock)}#midia", 303)

    @app.get("/anuncios/verba")
    def anuncios_verba_page():
        so_administrador()
        return render_template(
            "anuncios_verba.html", sessao=g.sessao, definicao=ler_definicao(config),
            salvo=request.args.get("aviso") == "salvo", erro=None,
        )

    @app.post("/anuncios/verba")
    def anuncios_verba_salvar_route():
        so_administrador()
        contas = request.form.get("contas") or ""
        liberam = request.form.getlist("libera_verba")
        cuidam = request.form.getlist("cuida_da_conta")
        try:
            definir_alcadas(
                config, g.sessao, contas=contas, liberam_verba=liberam, cuidam_da_conta=cuidam,
                senha=request.form.get("senha") or "", clock=clock,
            )
        except (AuthErro, ConfigErro, OSError) as err:
            # Devolve o que a pessoa marcou; a senha nunca volta para a tela.
            atual = ler_definicao(config)
            for pessoa in atual["pessoas"]:
                pessoa["libera_verba"] = pessoa["username"] in liberam
                pessoa["cuida_da_conta"] = pessoa["username"] in cuidam
            atual["contas"] = contas.split()
            motivo = str(err) if isinstance(err, AuthErro) else "Não consegui gravar. Nada foi mudado."
            return render_template(
                "anuncios_verba.html", sessao=g.sessao, definicao=atual, salvo=False, erro=motivo
            ), 400
        return redirect("/anuncios/verba?aviso=salvo", 303)
