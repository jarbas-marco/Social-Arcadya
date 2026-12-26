"""Consultas explícitas de uma única conta; nada financeiro no painel editorial ou em jobs."""
import json
from app.ads_alcada import alcada_ativa, conta_habilitada
from app.conectores import _aad_conector
from app.config import carregar_token_enc_key, ConfigErro
from app.cripto import CriptoErro, decifrar_segredo
from app.ads_cobranca import CobrancaInvalida
from app.ads_ativos import CatalogoInvalido
from app.meta_ads_api import ErroMetaAds
from app.marcas import obter_marca_por_slug
from app.db import connect
from app.anuncios_meta import (
    AnuncioMetaErro, AnuncioAcessoNegadoErro, AnuncioNaoEncontradoErro,
    _exigir_conector_leitura_dona, _carregar_credencial_escrita_ativa, _instanciar_meta_ads_api,
)


def cliente_conta(cfg, sessao, marca_slug, capacidade, *, conta_id=None, api_factory=None, transport=None):
    if not alcada_ativa(cfg.config_dir, sessao, capacidade):
        raise AnuncioAcessoNegadoErro("Seu perfil não tem autorização para esta operação na conta de anúncios.")
    marca = obter_marca_por_slug(cfg.db_path, marca_slug)
    if not marca or not marca["ativa"] or not sessao.tem_marca(int(marca["id"])):
        raise AnuncioNaoEncontradoErro("Marca não encontrada ou fora do seu escopo.")
    with connect(cfg.db_path) as conn:
        ref = _exigir_conector_leitura_dona(conn, marca_dona_id=marca["id"], conta_id=conta_id)
        if not conta_habilitada(cfg.config_dir, ref["conta_id"]):
            raise AnuncioAcessoNegadoErro("Esta conta não foi habilitada para a operação no Social.")
        if capacidade == "consultar_cobranca":
            row = conn.execute("SELECT credencial_cifrada FROM conectores_integracao WHERE id=? AND marca_id=? AND provedor='meta_ads' AND ativo=1",
                               (ref["id"], marca["id"])).fetchone()
            if not row:
                raise AnuncioMetaErro("Conector de leitura da conta central não disponível.")
            try:
                dados = json.loads(decifrar_segredo(row["credencial_cifrada"], carregar_token_enc_key(cfg.config_dir),
                                                     aad=_aad_conector(ref["id"], marca["id"], "meta_ads")))
                token = dados["access_token"]
                if not isinstance(token, str) or not token.strip():
                    raise ValueError
            except (CriptoErro, ConfigErro, KeyError, TypeError, ValueError) as exc:
                raise AnuncioMetaErro("Não foi possível utilizar o conector de leitura da conta central.") from exc
        else:
            _, token = _carregar_credencial_escrita_ativa(cfg, conn, marca_dona_id=marca["id"], conta_id=ref["conta_id"])
    return _instanciar_meta_ads_api(token, ref["conta_id"], api_factory=api_factory, transport=transport)


def consultar_cobranca(cfg, sessao, marca_slug, **opts):
    api = cliente_conta(cfg, sessao, marca_slug, "consultar_cobranca", **opts)
    try:
        return api.cobranca()
    except (ErroMetaAds, CobrancaInvalida) as exc:
        raise AnuncioMetaErro("A Meta não confirmou a cobrança da conta agora. Nenhum valor foi presumido nem alterado.") from exc


def _catalogo(api):
    try:
        try:
            return api.paginas_anunciaveis(instagram=True)
        except ErroMetaAds as e:
            # Se o acesso opcional ao Instagram foi negado, ainda é possível usar a Página confirmada.
            if e.codigo_meta not in (10, 100, 200):
                raise
            return api.paginas_anunciaveis(instagram=False)
    except (ErroMetaAds, CatalogoInvalido) as exc:
        raise AnuncioMetaErro("Não foi possível confirmar na Meta quais páginas esta conta pode anunciar.") from exc

def catalogo_conta(cfg, sessao, marca_slug, **opts):
    return _catalogo(cliente_conta(cfg, sessao, marca_slug, "administrar_conta", **opts))


def confirmar_pagina_conta(cfg, sessao, marca_slug, pagina_id, **opts):
    api = cliente_conta(cfg, sessao, marca_slug, "administrar_conta", **opts)
    item = next((p for p in _catalogo(api) if p["pagina_id"] == pagina_id), None)
    if item is None:
        raise AnuncioAcessoNegadoErro("Esta página não foi confirmada pela Meta para a conta central.")
    if item.get("exige_previa"):
        try:
            return {**item, **api.confirmar_previa_pagina(pagina_id)}
        except (ErroMetaAds, CatalogoInvalido) as exc:
            raise AnuncioMetaErro("A Meta não confirmou o vínculo desta página na conta. Nenhum vínculo foi salvo; tente novamente depois.") from exc
    return item
