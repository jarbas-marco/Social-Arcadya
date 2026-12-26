"""Rotas HTTP modulares para operação de Google Ads (/anuncios/google) e TikTok Ads (/anuncios/tiktok).

Registrado em `app.web.create_app` via `registrar_rotas_anuncios_canais(...)`.
Reutiliza integralmente autenticação de sessão, verificação de Host/HTTPS, Origin,
CSRF (`csrf_token` / `X-CSRF-Token`) e headers de segurança (`CSP: script-src 'none'`,
`Cache-Control: private, no-store`) definidos no `before_request`/`after_request` de `app.web`.
"""
from __future__ import annotations

import time
from typing import Any, Callable
from urllib.parse import urlencode

from flask import Flask, abort, g, jsonify, redirect, render_template, request

from app.anuncios_canais import (
    CanalAdsAcessoNegadoErro,
    CanalAdsConflitoErro,
    CanalAdsErro,
    CanalAdsNaoEncontradoErro,
    aprovar_operacao_canal,
    ativar_campanha_canal,
    atribuir_campanha_canal_dona,
    consultar_metricas_campanha_canal,
    consultar_painel_canal,
    conter_campanha_pai_canal,
    criar_rascunho_canal,
    desautorizar_credencial_canal,
    editar_rascunho_canal,
    info_canal,
    inspecionar_campanha_canal,
    inspecionar_campanha_pai_canal,
    normalizar_provedor_canal,
    obter_configuracao_canal_publica,
    obter_detalhe_campanha_canal,
    parse_opcional_reais_para_centavos,
    parse_teto_reais_para_centavos,
    pausar_campanha_canal,
    publicar_campanha_pausada_canal,
    salvar_credencial_canal,
    testar_credencial_canal,
    validar_revisao_no_provedor,
)
from app.auth import listar_marcas_usuario
from app.config import AppConfig
from app.db import eh_id

MENSAGENS_CANAIS: dict[str, str] = {
    "credencial_salva": "Credencial operacional separada salva e cifrada (AES-256-GCM). Execute o teste sem gasto antes de operar.",
    "credencial_testada": "Conexão verificada com sucesso no provedor, sem criação nem gasto.",
    "credencial_desautorizada": "Chave apagada. Os rascunhos e o histórico continuam aqui.",
    "credencial_desautorizada_com_ativas": "Credencial desautorizada; existem campanhas ativas ou pendentes na conta — pause no provedor se quiser cessar gastos.",
    "rascunho_criado": "Rascunho local criado (nenhuma chamada externa realizada).",
    "revisao_salva": "Nova revisão imutável salva; aprovações e validações anteriores foram invalidadas.",
    "revisao_sem_alteracao": "Nenhuma alteração detectada em relação à revisão atual.",
    "validacao_ok": "Conferência concluída sem criar anúncio: simulação no Google; no TikTok, conferência da conta e dos ativos autorizados.",
    "aprovacao_registrada": "Ok registrado, só para esta versão.",
    "aprovacao_existente": "Esta versão já tinha ok.",
    "publicada_pausada": "Campanha publicada em estado PAUSADO no provedor e atribuída por ID nativo à marca.",
    "campanha_ativada": "Veiculação ativada no provedor após conferência remota e aprovação explícita.",
    "campanha_pausada": "Campanha pausada no provedor com sucesso.",
    "inspecao_ok": "Status remoto conferido com sucesso.",
    "inspecao_divergencia": "Status remoto retornou estado não reconhecido; mantenha cautela antes de ativar.",
    "inspecao_pai_pausada": "Inspeção da campanha pai confirmou estado pausado no provedor. Reenvio e ativação permanecem bloqueados.",
    "inspecao_pai_ativa": "Atenção: a campanha pai conhecida está ativa no provedor. Execute a contenção imediatamente.",
    "contencao_pai_ok": "Contenção confirmada: a campanha pai conhecida foi pausada e verificada no provedor. Reenvio e ativação permanecem bloqueados.",
    "metricas_atualizadas": "Métricas da campanha atualizadas.",
    "campanha_atribuida": "Campanha nativa atribuída ao produto selecionado sem duplicar despesas.",
    "campanha_desclassificada": "Atribuição removida; campanha voltou para Sem produto.",
}

_CAMPOS_ID_NATIVO_PROIBIDOS = (
    "id",
    "nativo_id",
    "campanha_nativa_id",
    "campanha_pai_id",
    "campaign_id",
    "pai_id",
    "adgroup_id",
    "grupo_id",
    "ad_id",
    "anuncio_id",
    "external_id",
    "campanha_nome",
    "nome_remoto",
    "recibo",
    "recibo_nativo",
    "recibo_nativo_json",
)


def _uma(form: Any, chave: str) -> str:
    vals = form.getlist(chave) if hasattr(form, "getlist") else []
    if len(vals) > 1:
        raise CanalAdsErro(f"Parâmetro duplicado não permitido: '{chave}'.")
    return str(vals[0]) if vals else ""


def _data_form(prov, form, campo):
    valor = _uma(form, campo)
    if prov != "google_ads":
        return valor
    from datetime import date
    try:
        dia = date.fromisoformat(valor)
        if dia.isoformat() != valor: raise ValueError
    except ValueError:
        raise CanalAdsErro("Na pesquisa Google, escolha dias completos de início e término.") from None
    return valor + ("T00:00:00" if campo == "inicio" else "T23:59:59")


def _rejeitar_substituicao_id_nativo(form: Any) -> None:
    for campo in _CAMPOS_ID_NATIVO_PROIBIDOS:
        if campo in form:
            raise CanalAdsErro(
                "ID nativo e recibo são controlados exclusivamente pelo servidor e não podem ser informados pelo navegador."
            )


def _extrair_detalhes_form(provedor: str, form: Any) -> dict[str, Any]:
    formato_inf = _uma(form, "formato").strip()
    if provedor == "google_ads":
        titulos: list[str] = []
        for idx in range(1, 16):
            t_val = _uma(form, f"titulo_{idx}").strip()
            if t_val:
                titulos.append(t_val)
        extras_t = _uma(form, "titulos_extras").strip()
        if extras_t:
            titulos.extend(ln.strip() for ln in extras_t.splitlines() if ln.strip())

        descricoes: list[str] = []
        for idx in range(1, 5):
            d_val = _uma(form, f"descricao_{idx}").strip()
            if d_val:
                descricoes.append(d_val)

        cpc_raw = _uma(form, "cpc_maximo_reais").strip()
        cpc_cent = parse_opcional_reais_para_centavos(cpc_raw, campo="CPC máximo") if cpc_raw else None
        return {
            "formato": formato_inf or "search_responsiva",
            "palavras_chave": _uma(form, "palavras_chave"),
            "correspondencia": _uma(form, "correspondencia") or "frase",
            "palavras_negativas": _uma(form, "palavras_negativas"),
            "titulos": titulos,
            "descricoes": descricoes,
            "caminho_exibicao_1": _uma(form, "caminho_exibicao_1"),
            "caminho_exibicao_2": _uma(form, "caminho_exibicao_2"),
            "paises": _uma(form, "paises") or "BR",
            "idioma": _uma(form, "idioma") or "pt",
            "estrategia_lance": _uma(form, "estrategia_lance") or "maximizar_cliques",
            "cpc_maximo_centavos": cpc_cent,
        }

    # tiktok_ads
    return {
        "formato": formato_inf or "trafego_video_existente",
        "video_id": _uma(form, "video_id"),
        "identidade_tipo": _uma(form, "identidade_tipo") or "conta_tiktok",
        "identidade_nome": _uma(form, "identidade_nome"),
        "identidade_id": _uma(form, "identidade_id"),
        "identity_authorized_bc_id": _uma(form, "identity_authorized_bc_id"),
        "texto_anuncio": _uma(form, "texto_anuncio"),
        "cta": _uma(form, "cta") or "LEARN_MORE",
        "paises": _uma(form, "paises") or "BR",
        "faixa_etaria": _uma(form, "faixa_etaria") or "todas_18_mais",
        "idioma": _uma(form, "idioma") or "todos",
    }


def _extrair_credencial_form(provedor: str, form: Any) -> dict[str, Any]:
    if provedor == "google_ads":
        return {
            "client_id": _uma(form, "client_id"),
            "client_secret": _uma(form, "client_secret"),
            "refresh_token": _uma(form, "refresh_token"),
            "login_customer_id": _uma(form, "login_customer_id"),
        }
    return {
        "access_token": _uma(form, "access_token"),
        "app_id": _uma(form, "app_id"),
        "secret": _uma(form, "secret"),
    }


def registrar_rotas_anuncios_canais(
    app: Flask,
    config: AppConfig,
    *,
    clock: Callable[[], float] = time.time,
    google_ads_factory: Callable[[dict[str, Any], str], Any] | None = None,
    tiktok_ads_factory: Callable[[dict[str, Any], str], Any] | None = None,
) -> None:
    """Registra as rotas HTML e API de `/anuncios/google` e `/anuncios/tiktok` no app Flask."""

    def _factory_para(provedor: str) -> Callable[[dict[str, Any], str], Any] | None:
        return google_ads_factory if provedor == "google_ads" else tiktok_ads_factory

    def _exigir_aprovador() -> None:
        if not g.sessao or not g.sessao.pode_decidir:
            abort(403)

    def _erro_canal_resp(err: Exception, *, canal_slug: str, back_url: str | None = None, back_label: str | None = None):
        if isinstance(err, CanalAdsNaoEncontradoErro):
            abort(404)
        rotulo = info_canal(canal_slug)["rotulo"] if canal_slug in ("google", "tiktok") else "Anúncios"
        destino = back_url or f"/anuncios/{canal_slug}"
        etiqueta = back_label or f"Voltar para {rotulo}"
        if isinstance(err, CanalAdsAcessoNegadoErro):
            return render_template("erro.html", message=str(err), back_url=destino, back_label=etiqueta), 403
        if isinstance(err, CanalAdsConflitoErro):
            return render_template("erro.html", message=str(err), back_url=destino, back_label=etiqueta), 409
        return render_template("erro.html", message=str(err), back_url=destino, back_label=etiqueta), 400

    def _validar_canal_slug(canal_slug: str) -> tuple[str, str]:
        if canal_slug not in ("google", "tiktok"):
            abort(404)
        return canal_slug, normalizar_provedor_canal(canal_slug)

    @app.get("/anuncios/<any(google,tiktok):canal_slug>")
    def anuncios_canal_pagina(canal_slug: str):
        slug, prov = _validar_canal_slug(canal_slug)
        filtro_marca = (request.args.get("marca") or "").strip() or None
        try:
            painel = consultar_painel_canal(config, g.sessao, canal=prov, marca_slug=filtro_marca, clock=clock)
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug)
        return render_template(
            "anuncios_canal.html",
            sessao=g.sessao,
            painel=painel,
            aviso=MENSAGENS_CANAIS.get(request.args.get("aviso") or ""),
            erro=None,
        )

    @app.get("/api/anuncios/<any(google,tiktok):canal_slug>/config")
    def api_anuncios_canal_config(canal_slug: str):
        _, prov = _validar_canal_slug(canal_slug)
        marca_slug = (request.args.get("marca") or "").strip()
        if not marca_slug:
            marcas_u = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
            if not marcas_u:
                return jsonify({"error": "sem_marca"}), 404
            marca_slug = str(marcas_u[0]["slug"])
        try:
            dados = obter_configuracao_canal_publica(config, g.sessao, canal=prov, marca_slug=marca_slug)
        except CanalAdsNaoEncontradoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except CanalAdsAcessoNegadoErro as err:
            return jsonify({"error": str(err)}), 403
        except CanalAdsErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(dados)

    @app.get("/api/anuncios/<any(google,tiktok):canal_slug>/painel")
    def api_anuncios_canal_painel(canal_slug: str):
        _, prov = _validar_canal_slug(canal_slug)
        filtro_marca = (request.args.get("marca") or "").strip() or None
        try:
            painel = consultar_painel_canal(config, g.sessao, canal=prov, marca_slug=filtro_marca, clock=clock)
        except CanalAdsNaoEncontradoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except CanalAdsAcessoNegadoErro as err:
            return jsonify({"error": str(err)}), 403
        except CanalAdsErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(painel)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/credencial")
    def anuncios_canal_salvar_credencial_route(canal_slug: str):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios/{slug}?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else f"/anuncios/{slug}"
        try:
            salvar_credencial_canal(
                config,
                g.sessao,
                canal=prov,
                marca_dona_slug=marca_slug,
                conta_id=_uma(request.form, "conta_id"),
                credencial=_extrair_credencial_form(prov, request.form),
                nome=_uma(request.form, "nome"),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url)
        return redirect(f"/anuncios/{slug}?{urlencode({'marca': marca_slug, 'aviso': 'credencial_salva'})}#gateway-central", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/credencial/testar")
    def anuncios_canal_testar_credencial_route(canal_slug: str):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios/{slug}?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else f"/anuncios/{slug}"
        try:
            testar_credencial_canal(
                config,
                g.sessao,
                canal=prov,
                marca_dona_slug=marca_slug,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url)
        return redirect(f"/anuncios/{slug}?{urlencode({'marca': marca_slug, 'aviso': 'credencial_testada'})}#gateway-central", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/credencial/desautorizar")
    def anuncios_canal_desautorizar_credencial_route(canal_slug: str):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios/{slug}?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else f"/anuncios/{slug}"
        try:
            res = desautorizar_credencial_canal(
                config,
                g.sessao,
                canal=prov,
                marca_dona_slug=marca_slug,
                confirmar_desautorizacao=_uma(request.form, "confirmar_desautorizacao") == "1",
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url)
        aviso_cod = (
            "credencial_desautorizada_com_ativas"
            if int(res.get("campanhas_ativas_no_momento") or 0) > 0
            else "credencial_desautorizada"
        )
        return redirect(f"/anuncios/{slug}?{urlencode({'marca': marca_slug, 'aviso': aviso_cod})}#gateway-central", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/atribuir")
    def anuncios_canal_atribuir_route(canal_slug: str):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios/{slug}?{urlencode({'marca': marca_slug})}#atribuicao-central" if marca_slug else f"/anuncios/{slug}"
        try:
            res = atribuir_campanha_canal_dona(
                config,
                g.sessao,
                canal=prov,
                marca_origem_slug=marca_slug,
                campanha_nativa_id=_uma(request.form, "campanha_id"),
                marca_destino_slug=_uma(request.form, "marca_destino"),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url)
        aviso_cod = "campanha_desclassificada" if res.get("acao") == "desclassificada" else "campanha_atribuida"
        return redirect(f"/anuncios/{slug}?{urlencode({'marca': marca_slug, 'aviso': aviso_cod})}#atribuicao-central", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/criar")
    def anuncios_canal_criar_route(canal_slug: str):
        if not g.sessao.pode_editar:
            abort(403)
        slug, prov = _validar_canal_slug(canal_slug)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios/{slug}?{urlencode({'marca': marca_slug})}#novo-rascunho" if marca_slug else f"/anuncios/{slug}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            teto_cent = parse_teto_reais_para_centavos(_uma(request.form, "teto_reais"))
            detalhes = _extrair_detalhes_form(prov, request.form)
            res = criar_rascunho_canal(
                config,
                g.sessao,
                canal=prov,
                marca_slug=marca_slug,
                nome=_uma(request.form, "nome"),
                url_destino=_uma(request.form, "url_destino"),
                teto_centavos=teto_cent,
                inicio=_data_form(prov,request.form,"inicio"),
                fim=_data_form(prov,request.form,"fim"),
                detalhes=detalhes,
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url)
        return redirect(f"/anuncios/{slug}/{res['campanha_id']}?aviso=rascunho_criado", 303)

    @app.get("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>")
    def anuncio_canal_detalhe_pagina(canal_slug: str, campanha_id: int):
        slug, prov = _validar_canal_slug(canal_slug)
        try:
            detalhe = obter_detalhe_campanha_canal(
                config, g.sessao, canal=prov, campanha_id=campanha_id, clock=clock
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug)
        return render_template(
            "anuncio_canal_detalhe.html",
            sessao=g.sessao,
            detalhe=detalhe,
            aviso=MENSAGENS_CANAIS.get(request.args.get("aviso") or ""),
            erro=None,
        )

    @app.get("/api/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>")
    def api_anuncio_canal_detalhe(canal_slug: str, campanha_id: int):
        _, prov = _validar_canal_slug(canal_slug)
        try:
            detalhe = obter_detalhe_campanha_canal(
                config, g.sessao, canal=prov, campanha_id=campanha_id, clock=clock
            )
        except CanalAdsNaoEncontradoErro:
            return jsonify({"error": "campanha_nao_encontrada"}), 404
        except CanalAdsAcessoNegadoErro as err:
            return jsonify({"error": str(err)}), 403
        except CanalAdsErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(detalhe)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/editar")
    def anuncio_canal_editar_route(canal_slug: str, campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            teto_raw = _uma(request.form, "teto_reais").strip()
            teto_cent = parse_teto_reais_para_centavos(teto_raw) if teto_raw else None
            detalhes = _extrair_detalhes_form(prov, request.form)
            res = editar_rascunho_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                nome=_uma(request.form, "nome") if "nome" in request.form else None,
                url_destino=_uma(request.form, "url_destino") if "url_destino" in request.form else None,
                teto_centavos=teto_cent,
                inicio=_data_form(prov,request.form,"inicio") if "inicio" in request.form else None,
                fim=_data_form(prov,request.form,"fim") if "fim" in request.form else None,
                detalhes=detalhes,
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "revisao_sem_alteracao" if res.get("idempotente") else "revisao_salva"
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso={aviso_cod}", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/validar")
    def anuncio_canal_validar_route(canal_slug: str, campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            validar_revisao_no_provedor(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=validacao_ok#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/aprovar")
    def anuncio_canal_aprovar_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            teto_c = int(_uma(request.form, "teto_centavos") or 0)
            res = aprovar_operacao_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                acao=_uma(request.form, "acao"),
                marca_slug=_uma(request.form, "marca_slug"),
                conta_id=_uma(request.form, "conta_id"),
                conta_ref_hash=_uma(request.form, "conta_ref_hash"),
                teto_centavos=teto_c,
                inicio_iso=_uma(request.form, "inicio_iso"),
                fim_iso=_uma(request.form, "fim_iso"),
                confirmar_explicitamente=_uma(request.form, "confirmar_explicitamente") == "1",
                confirmacao_texto=_uma(request.form, "confirmacao_texto"),
                clock=clock,
            )
        except ValueError as err:
            erro_obj = err if isinstance(err, CanalAdsErro) else CanalAdsErro(str(err))
            return _erro_canal_resp(erro_obj, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "aprovacao_existente" if res.get("idempotente") else "aprovacao_registrada"
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso={aviso_cod}#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/publicar-pausada")
    def anuncio_canal_publicar_pausada_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            ap_raw = _uma(request.form, "aprovacao_id").strip()
            ap_id = int(ap_raw) if eh_id(ap_raw) else None
            publicar_campanha_pausada_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                aprovacao_id=ap_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except ValueError as err:
            erro_obj = err if isinstance(err, CanalAdsErro) else CanalAdsErro(str(err))
            return _erro_canal_resp(erro_obj, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=publicada_pausada#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/ativar")
    def anuncio_canal_ativar_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            ap_raw = _uma(request.form, "aprovacao_id").strip()
            ap_id = int(ap_raw) if eh_id(ap_raw) else None
            ativar_campanha_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                aprovacao_id=ap_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except ValueError as err:
            erro_obj = err if isinstance(err, CanalAdsErro) else CanalAdsErro(str(err))
            return _erro_canal_resp(erro_obj, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=campanha_ativada#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/pausar")
    def anuncio_canal_pausar_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            pausar_campanha_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=campanha_pausada#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/inspecionar")
    def anuncio_canal_inspecionar_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            res = inspecionar_campanha_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "inspecao_ok" if res.get("ok") else "inspecao_divergencia"
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso={aviso_cod}#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/inspecionar-pai")
    def anuncio_canal_inspecionar_pai_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            res = inspecionar_campanha_pai_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "inspecao_pai_pausada" if res.get("confirmada_pausada") else "inspecao_pai_ativa"
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso={aviso_cod}#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/conter-pai")
    def anuncio_canal_conter_pai_route(canal_slug: str, campanha_id: int):
        _exigir_aprovador()
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            conter_campanha_pai_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                confirmar_contencao=_uma(request.form, "confirmar_contencao") == "1",
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=contencao_pai_ok#governanca-acoes", 303)

    @app.post("/anuncios/<any(google,tiktok):canal_slug>/<int:campanha_id>/metricas")
    def anuncio_canal_metricas_route(canal_slug: str, campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        slug, prov = _validar_canal_slug(canal_slug)
        back_url = f"/anuncios/{slug}/{campanha_id}"
        try:
            _rejeitar_substituicao_id_nativo(request.form)
            consultar_metricas_campanha_canal(
                config,
                g.sessao,
                canal=prov,
                campanha_id=campanha_id,
                operacao_factory=_factory_para(prov),
                clock=clock,
            )
        except (CanalAdsNaoEncontradoErro, CanalAdsAcessoNegadoErro, CanalAdsConflitoErro, CanalAdsErro) as err:
            return _erro_canal_resp(err, canal_slug=slug, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{slug}/{campanha_id}?aviso=metricas_atualizadas#metricas-campanha", 303)
