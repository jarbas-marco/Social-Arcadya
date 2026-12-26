"""Aplicação Flask do Social Arcadya: marcas, lotes, aprovação, agenda, publicação, anúncios e acesso individual."""
from __future__ import annotations

import base64
import calendar
import datetime as dt
import gzip
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from datetime import datetime, timezone
from decimal import InvalidOperation
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, Response, abort, current_app, g, jsonify, redirect, render_template, request, url_for
from werkzeug.http import parse_cookie

from app import APP_NAME, APP_VERSION
from app.porta_agente_web import chave_fora_da_porta, eh_da_porta, registrar as registrar_porta_agente
from app import config_social, idioma
from app.idioma import tr, traduzir
from app.auth import (
    responder_aviso_de_senha,
    AuthErro,
    LoginBloqueado,
    APARELHO_TTL_SEGUNDOS,
    autenticar_usuario,
    emitir_aparelho,
    guardar_idioma,
    encerrar_sessao,
    sessao_viva,
    listar_marcas_usuario,
    usuario_tem_marca,
    validar_sessao,
)
from app.config import RESPONSAVEL_PADRAO, AppConfig, ConfigErro, LOOPBACK_HOSTS, load_config
from app.db import connect, db_health_check, eh_id, get_db_state_signature, init_db, utc_now_iso
from app.lotes import (
    AcessoNegadoLoteErro,
    EXT_TO_MIME,
    LoteErro,
    LoteValidacaoErro,
    PECA_APROVADA_SQL,
    RevisaoDesatualizadaErro,
    eh_formato_story,
    importar_lote_zip,
    listar_intencoes_usuario,
    listar_lotes_usuario,
    mapear_sequencias_stories,
    obter_detalhe_lote,
    registrar_aprovacao_peca,
    registrar_decisao,
    resolver_arquivo_peca,
    sequencia_stories,
)
from app.marcas import obter_marca_por_slug
from app.relatorios import RelatorioAcessoNegadoErro, RelatorioErro, gerar_relatorio_semanal
from app.conectores import (
    ConectorAcessoNegadoErro,
    ConectorConflitoErro,
    ConectorErro,
    ConectorTransportFn,
    GOOGLE_OAUTH_BIND_COOKIE,
    GOOGLE_OAUTH_CALLBACK_PATH,
    GOOGLE_OAUTH_TTL,
    concluir_oauth_google_conector,
    iniciar_oauth_google_conector,
    registrar_conector,
    remover_conector,
    salvar_app_oauth_google,
    sincronizar_conector,
)
from app.estudio import (
    EstudioAcessoNegadoErro,
    EstudioErro,
    atualizar_direitos_ativo,
    consultar_grade_3x3_instagram,
    listar_ativos_marca,
    salvar_peca_estudio,
    sugerir_melhores_horarios_marca,
)
from app.pendencias import MOTIVOS, listar_pendencias
from app.historia_post import historia_do_post, oks_que_cairam
from app.revisao_externa import (
    RevisaoExternaErro,
    calcular_diff_revisoes,
    consultar_contexto_revisao_externa,
    criar_link_revisao_externa,
    csrf_revisao_externa,
    listar_comentarios_revisao,
    listar_links_revisao_lote,
    registrar_interacao_revisao_externa,
    resolver_midia_revisao_externa,
    revogar_link_revisao_externa,
    url_link_revisao,
)
from app.inteligencia_midia import salvar_orcamento_mensal
from app.sistema import (
    SistemaAcessoNegadoErro,
    SistemaErro,
    alterar_minha_senha_sistema,
    atualizar_marca_sistema,
    atualizar_usuario_sistema,
    consultar_painel_sistema,
    criar_marca_sistema,
    criar_usuario_sistema,
)
from app.metricas import MetricaAcessoNegadoErro, MetricaErro, registrar_metrica_conta_diaria
from app.atribuicao_midia import (
    AtribuicaoAcessoNegadoErro,
    AtribuicaoErro,
    AtribuicaoNaoEncontradaErro,
    atribuir_campanha_meta,
)
from app.trafego import (
    MAX_TRAFEGO_BYTES,
    TrafegoAcessoNegadoErro,
    TrafegoErro,
    consultar_painel_trafego,
    contar_alertas_trafego_usuario,
    criar_link_utm,
    gerar_ou_obter_utm_peca,
    importar_trafego,
    listar_utms_mapa_pecas,
    listar_utms_peca,
    remover_link_utm,
    resolver_e_contar_clique_curto,
)
from app.anuncios_meta import (
    SEM_RESPOSTA_CATEGORIA,
    AnuncioAcessoNegadoErro,
    AnuncioConflitoErro,
    AnuncioMetaErro,
    AnuncioNaoEncontradoErro,
    adicionar_variante_rascunho,
    aceitar_botao_trocado,
    aplicar_ajuste_campanha,
    aprovar_operacao_campanha,
    ativar_campanha,
    consultar_insights_campanha,
    consultar_painel_anuncios,
    encerrar_campanha_interrompida,
    criar_rascunho_campanha,
    desautorizar_credencial_escrita_meta,
    desvincular_pagina_produto,
    editar_campanha_criar_revisao,
    inspecionar_campanha,
    obter_configuracao_escrita_publica,
    obter_detalhe_campanha,
    parse_orcamento_reais_para_centavos,
    pausar_campanha,
    publicar_campanha_pausada,
    registrar_midia_anuncio,
    remover_variante_rascunho,
    resolver_midia_anuncio,
    salvar_credencial_escrita_meta,
    testar_credencial_escrita_meta,
    vincular_pagina_produto,
)
from app.contas import (
    ContaAcessoErro,
    ContaErro,
    garantir_conta_manual_marca,
    listar_contas_usuario,
    vincular_conta_marca,
)
from app.meta_instagram import (
    avisos_instagram,
    MetaInstagramClient,
    MetaInstagramErro,
    MetaInstagramPublicador,
    OAUTH_BIND_COOKIE_NAME as IG_UNIFIED_BIND_COOKIE,
    OAUTH_CALLBACK_PATH as IG_UNIFIED_CALLBACK_PATH,
    OAUTH_STATE_TTL as IG_UNIFIED_STATE_TTL,
    concluir_oauth_unificado,
    conectar_por_token,
    iniciar_oauth_unificado,
    sanitizar_mensagem_meta,
    verificar_estado_oauth_unificado,
)
from app.midia_publica import verificar_token_midia
from app.oauth_social import (
    OAuthError,
    PROVIDERS,
    SocialOAuth,
    TTL as SOCIAL_OAUTH_TTL,
    state_valido as estado_postiz_valido,
)
from app.ordens import (
    OPCOES_VIDEO_TIKTOK,
    OrdemAcessoNegadoErro,
    OrdemConflitoErro,
    OrdemErro,
    OrdemNaoEncontradaErro,
    OrdemValidacaoErro,
    NAO_SAIU_META,
    NAO_SAIU_PAROU_ANTES,
    OK_PERDIDO_MARCA,
    OK_PERDIDO_PESSOA,
    OK_RETIRADO,
    RECIBO_STORY_CONFIRMADO,
    SAIU_SEM_LINK,
    STATUS_ORDEM_LABELS,
    _parse_utc_iso,
    _selecionar_legenda,
    agendar_perfis,
    agendar_sequencia_stories,
    cancelar_ordem,
    conta_aceita_story_automatico,
    criar_ordem_envio,
    decidir_ordem_atrasada,
    executar_ordem,
    formatar_horario_marca,
    parse_agendado_para,
    horarios_do_calendario,
    listar_agenda_usuario,
    listar_ordens_usuario,
    listar_pecas_aprovadas_usuario,
    referencia_horarios_calendario,
    reconciliar_ordem,
    redes_sem_rotulo_de_ia,
    registrar_recibo_manual,
    registrar_remocao_story,
)
from app.publicador import PublicadorErro, PublicadorSocial, RoteadorPublicador, publicador_postiz
from app.redes_catalogo import (
    listar_provedores_automaticos,
    listar_redes,
    normalizar_slug_rede,
    obter_rede,
    resolver_modo_efetivo,
)


_STUDIO_CSS_FILES = (
    "_styles.css",
    "design/01-tokens.css",
    "design/02-tipo-espaco.css",
    "design/03-cor-forma.css",
    "design/04-areas.css",
    "design/05-movimento.css",
    "design/06-acabamento.css",
    "design/07-v200-agency.css",
)
_STUDIO_CSS_BUNDLE_CACHE: tuple[int, str, bytes, bytes] | None = None


def _compilar_studio_css(templates_dir: Path) -> tuple[str, bytes, bytes]:
    global _STUDIO_CSS_BUNDLE_CACHE
    max_mtime = max(
        (int((templates_dir / rel).stat().st_mtime_ns) for rel in _STUDIO_CSS_FILES if (templates_dir / rel).is_file()),
        default=0,
    )
    if _STUDIO_CSS_BUNDLE_CACHE is not None and _STUDIO_CSS_BUNDLE_CACHE[0] == max_mtime:
        return _STUDIO_CSS_BUNDLE_CACHE[1:]
    partes: list[str] = []
    for rel in _STUDIO_CSS_FILES:
        arq = templates_dir / rel
        if arq.is_file():
            txt = arq.read_text(encoding="utf-8")
            # Remove comentários de bloco e espaços supérfluos sem alterar semântica CSS
            txt = re.sub(r"/\*.*?\*/", "", txt, flags=re.S)
            txt = re.sub(r"\n\s*\n+", "\n", txt).strip()
            partes.append(txt)
    bruto = ("\n".join(partes) + "\n").encode("utf-8")
    digest = hashlib.sha256(bruto).hexdigest()[:12]
    comprimido = gzip.compress(bruto, compresslevel=9)
    _STUDIO_CSS_BUNDLE_CACHE = (max_mtime, digest, bruto, comprimido)
    return (digest, bruto, comprimido)

MENSAGENS_TRAFEGO = {
    "utm_criada": "Link UTM padronizado salvo no catálogo da marca.",
    "utm_removida": "Link UTM removido do catálogo.",
    "trafego_importado": "Relatório de tráfego importado.",
    "trafego_idempotente": "Arquivo já importado anteriormente; nada foi duplicado.",
    "conector_salvo": "Conector salvo.",
    "conector_sincronizado": "Conector atualizado.",
    "conector_removido": "Conector removido da marca.",
    "oauth_app_salvo": "Credenciais do aplicativo Google OAuth salvas com sucesso.",
    "oauth_conectado": "Conta Google autorizada e vinculada com token offline cifrado.",
    "orcamento_salvo": "Meta mensal de orçamento atualizada.",
    "campanha_atribuida": "Campanha Meta Ads atribuída ao produto selecionado.",
    "campanha_desclassificada": "Classificação removida; campanha voltou para Sem produto.",
    "campanha_atribuicao_idempotente": "Campanha já estava classificada com este destino; nada foi alterado.",
}
MENSAGENS_ANUNCIOS = {
    "credencial_salva": "Chave guardada, cifrada.",
    "credencial_testada": "A conta respondeu. Nada foi criado nem gasto.",
    "credencial_desautorizada": "Chave apagada. Os rascunhos e o histórico continuam aqui.",
    "credencial_desautorizada_com_ativas": (
        "Chave apagada. Atenção: havia campanhas ligadas ou por conferir nesta conta. "
        "Daqui não dá mais para pausá-las até você pôr outra chave."
    ),
    "pagina_vinculada_ig_pendente": "Página do Facebook vinculada. A Meta limitou a consulta do Instagram; selecione a mesma página mais tarde para confirmá-lo.",
    "pagina_vinculada": "Página ligada a esta marca.",
    "pagina_desvinculada": "Página desligada desta marca.",
    "rascunho_criado": "Rascunho salvo. Nada foi para a Meta.",
    "revisao_salva": "Versão nova salva. Se havia ok, ele caiu.",
    "revisao_sem_alteracao": "Nada mudou.",
    "variante_adicionada": "Adicionado. Isso criou uma versão nova.",
    "variante_removida": "Tirado. Isso criou uma versão nova.",
    "aprovacao_registrada": "Ok registrado, só para esta versão. Vale por 24 horas.",
    "aprovacao_existente": "Esta versão já tinha ok.",
    "publicada_pausada": "Está na Meta, pausado. Não gasta nada até você ligar.",
    "ajuste_aplicado": "A mudança está na Meta. Continua pausado.",
    "campanha_ativada": "Campanha ativada na Meta (anúncios e conjunto antes do pai) após conferência integral.",
    "campanha_pausada": "A Meta confirmou: está pausado.",
    "botao_aceito": "Botão trocado na Meta aceito. Inspecione o estado para liberar a campanha.",
    "criacao_encerrada": "Anúncio encerrado. Nada foi apagado nem criado na Meta.",
    "inspecao_ok": "Conferido: o que está na Meta é o que foi aprovado.",
    "inspecao_divergencia": "Conferido na Meta. Veja abaixo o que falta decidir.",
    "insights_atualizados": "Insights por anúncio e CPA atualizados com sucesso.",
}
TIKTOK_OAUTH_PROVIDER = "tiktok-business"
TIKTOK_CALLBACK_PATH = PROVIDERS[TIKTOK_OAUTH_PROVIDER][1]
TIKTOK_BIND_COOKIE_PREFIX = "social_tiktok_oauth_bind_"
POSTIZ_BIND_COOKIE_PREFIX = "social_postiz_oauth_bind_"
MENSAGENS_REDES = {
    "assinatura": "Arquivo disponível neste domínio. Volte ao console do TikTok para verificar.",
    "vinculada": "Conta confirmada pelo publicador e vinculada à marca escolhida. Nenhuma publicação foi iniciada.",
    "conta_reutilizada": "A conexão existente foi confirmada. Nenhum vínculo foi alterado.",
    "conta_vinculada": "Conta social vinculada à marca com sucesso.",
    "conta_manual": "Conta em modo manual assistido ativada para a marca.",
    "ig_token_conectada": "Conta Instagram conectada via token da Meta com credencial cifrada. Nenhuma postagem foi disparada.",
    "ig_unified_salvo": "Aplicativo Meta Unified Login salvo com sucesso. Você já pode conectar via Unified Login.",
    "ig_unified_conectada": "Conta Instagram conectada via Meta Unified Login com sucesso. Nenhuma postagem foi disparada.",
    "recusada": "A conexão não foi concluída. Sua conta não foi autorizada por esta tentativa.",
    "invalida": "A autorização expirou ou não foi confirmada. Confira as contas abaixo antes de iniciar uma nova conexão.",
}
MENSAGENS_PUBLICACAO = {
    "utm_gerada": "Link criado.",
    "ordem_criada": "Envio salvo na fila.",
    "ordem_idempotente": "Este envio já estava na fila. Nada foi duplicado.",
    "agendamento_salvo": "Agendamento salvo.",
    "perfis_agendados": "Agendamentos salvos. Confira a ordem de cada perfil abaixo.",
    "perfis_manuais": "Kits manuais registrados por perfil. Não há envio automático.",
    "perfis_existentes": "Essas ordens já estavam registradas. Nenhuma foi duplicada.",
    "agendamento_existente": "Este agendamento já estava salvo. Nenhum envio foi duplicado.",
    "sequencia_agendada": "Agendamento da sequência de Stories salvo.",
    "ordem_executada": "Envio encaminhado para a rede.",
    "ordem_nao_enviada": "O post não foi enviado. Veja o motivo abaixo.",
    "envio_achado": "Achamos: o post saiu.",
    "envio_recebido": "A rede recebeu o post, mas ainda não confirmou que ele foi ao ar.",
    "envio_nao_saiu": "O post não saiu. Pode mandar de novo.",
    "envio_nao_achado": "Não achamos o post na rede. Nada foi enviado de novo.",
    "ordem_cancelada": "Envio cancelado.",
    "recibo_manual": "Recibo manual registrado e ordem marcada como publicada.",
    "story_removido": "Remoção registrada. Nenhum envio foi programado.",
    "atrasada_publicar_agora": "Envio liberado para publicação.",
    "atrasada_reagendar": "Novo horário salvo.",
    "atrasada_cancelar": "Envio cancelado.",
}
MENSAGENS_LOTE = {
    "aprovar_sem_publicar": "Aprovado. Nada foi publicado. Se alguém mudar o post, este ok cai.",
    "pedir_ajuste": "Pedido enviado. O post não sai até chegar uma versão nova com o seu ok.",
    "aprovar_e_publicar": "Aprovado. Nada foi publicado. Se alguém mudar o post, este ok cai.",
    "importado": "Salvo. Nada foi publicado.",
    "idempotente": "Este pacote já estava aqui. Nada mudou.",
}
AVISOS_PAINEL = {**MENSAGENS_PUBLICACAO, **MENSAGENS_LOTE}
MENSAGENS_PECA_AGENDA = {
    "utm_gerada": "Link criado.",
    "peca_aprovada": "Aprovado. Nada foi publicado. Se alguém mudar o post, este ok cai.",
    "sequencia_aprovada": "Stories aprovados. Nada foi publicado. Se alguém mudar um deles, este ok cai.",
    "peca_na_fila": "Envio deste post registrado na fila.",
    "agenda_post_programado": "Post programado no horário do calendário.",
    "agenda_sequencia_programada": "Sequência de Stories programada conforme o calendário.",
    "peca_manual": "Kit deste post preparado. A publicação é manual.",
    "peca_ordem_existente": "O envio deste post já tinha sido registrado. Não foi criado outro.",
}
MENSAGENS_RELATORIO = {
    "perfil_salvo": "Indicadores diários do perfil registrados.",
}
ESPERANDO_OK = "Esperando o seu ok"
STATUS_LABELS = {
    "aguardando_decisao": ESPERANDO_OK,
    "aprovado": "Aprovado",
    "ajuste_solicitado": "Ajuste pedido",
    "aprovado_para_publicar": "Aprovado",
}
ACAO_LABELS = {
    "aprovar_sem_publicar": "Aprovou",
    "pedir_ajuste": "Pediu ajuste",
    "aprovar_e_publicar": "Aprovou",
}
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

MODO_LABELS = {
    "manual_assistido": "Manual assistida",
    "automatico": "Automática",
}
PAPEL_LABELS = {
    "aprovador": "Aprovador",
    "editor": "Editor",
    "leitura": "Somente leitura",
}
INTENCAO_STATUS_LABELS = {
    "pendente_envio": "Aguardando programação",
    "enviada": "Enviada",
    "cancelada": "Cancelada",
}
DETALHE_ORDEM_LABELS = {
    RECIBO_STORY_CONFIRMADO: "Story confirmado pela Meta",
    "manual_atrasado_gt_2h": "Passou mais de 2h do horário sem registro manual",
    "atrasado_gt_2h": "Passou mais de 2h do horário programado",
    OK_PERDIDO_PESSOA: "Quem deu o ok perdeu o acesso a esta marca",
    OK_PERDIDO_MARCA: "A marca foi desativada depois do ok",
    "revisao_substituida_ou_nao_aprovada": "O ok caiu: o post mudou ou alguém pediu ajuste",
    "revisao_substituida_antes_do_envio": "O ok caiu: o post mudou ou alguém pediu ajuste",
    "envio_interrompido": "O envio parou no meio",
    SAIU_SEM_LINK: "A Meta confirmou que saiu. O link não apareceu na busca",
    NAO_SAIU_META: "A Meta confirmou que não saiu",
    NAO_SAIU_PAROU_ANTES: "O envio parou antes de pedir a publicação",
    "encerrada_sem_confirmacao": "Encerrada sem saber se saiu",
    "cancelada_por_aprovador": "Cancelada por quem aprova",
    "limite_rede_gt_2h": "A rede pediu pausa por excesso de chamadas e passou de 2h do horário",
    "restaurada_de_copia": "Voltou de uma cópia de segurança. Confira na rede se já saiu antes de publicar",
}
REDE_NOME_LABELS = {
    "instagram": "Instagram",
    "instagram-standalone": "Instagram",
    "instagram-unified": "Instagram",
    "tiktok": "TikTok",
    "tiktok-business": "TikTok",
    "facebook": "Facebook Pages",
    "threads": "Threads",
    "youtube": "YouTube Shorts",
    "linkedin": "LinkedIn",
    "pinterest": "Pinterest",
    "x": "X (Twitter)",
    "kwai": "Kwai",
    "todas": "Todas as redes",
}
FORMATO_LABELS = {
    "imagem": "Imagem",
    "carrossel": "Carrossel",
    "video": "Vídeo",
    "reels": "Reels",
    "story": "Story",
    "stories": "Story",
    "shorts": "Shorts",
    "texto": "Texto",
    "indefinido": "A definir",
}


_EM_PALAVRAS = [
    (re.compile(p, re.I), troca) for p, troca in (
        (r"\s*\(fingerprint[^)]*\)", ""), (r"\b(or[çc]amento|teto)( total)? vital[íi]cio", r"\1 total"), (r"\s*vital[íi]cio", " total"),
        (r"pendentes? de concilia[çc][ãa]o|em concilia[çc][ãa]o", "por conferir"), (r"concilia[çc][ãa]o", "conferência"), (r"\bfp=\w+\s*", ""),
        (r"\brevis[ãa]o r(\d+)", r"versão \1"), (r"\brevis[ãa]o\b", "versão"), (r"\brevis[õo]es\b", "versões"), (r"\br(\d+)\b", r"versão \1"),
        (r"\bPAUSED\b", "pausada"), (r"\bal[çc]adas?\b", "permissão"), (r"credencial de escrita", "chave que cria anúncios"),
        (r"Gateway central de escrita Meta Ads não está ativo no momento", "Falta ligar a conta de anúncios"),
        (r"P[áa]gina Meta autorizada", "página do Facebook"), (r"\bfingerprint\b", "conteúdo"), (r"Google Search responsiva", "Pesquisa do Google"),
        (r"\ba este produto\b", "a esta marca"), (r"\beste produto\b", "esta marca"),
        (r"arquivo privado de permissão \([^)]*\)", "arquivo de permissões"),
    )
]


def em_palavras(texto: str | None) -> str:
    """Troca o vocabulário interno por palavras na hora de mostrar. O registro no banco continua como foi escrito."""
    saida = str(texto or "")
    # A frase é reconhecida como o código a escreveu; só depois troca o vocabulário.
    if (pronta := traduzir(saida)) != saida:
        return idioma.registro(pronta)
    for padrao, troca in _EM_PALAVRAS:
        saida = padrao.sub(troca, saida)
    return idioma.registro(traduzir(saida))


# Os filtros que escolhem o que a tela mostra. O botão de idioma volta com eles, e só com eles.
FILTROS_DE_TELA = frozenset(
    "marca mes visao dia sem_horario item destino lote_id peca codigo_peca peca_ref revisao slide rede plataforma visao_midia inicio fim status evento tipo usuario".split()
)

EVENTOS_LABELS = {
    "login_sucesso": "Entrou", "login_falha": "Errou a senha", "logout": "Saiu", "sessao_renovada": "Continuou conectado", "usuario_criado": "Acesso criado",
    "usuario_atualizado": "Acesso mudado", "senha_alterada": "Senha trocada por comando", "minha_senha_alterada": "Trocou a própria senha",
    "aviso_de_senha_respondido": "Disse que a troca de senha foi sua", "marca_criada": "Marca criada", "marca_atualizada": "Marca mudada",
    "campanha_rascunho_criada": "Rascunho criado",
}


def label_evento(valor: str | None) -> str:
    raw = str(valor or "")
    if raw not in EVENTOS_LABELS and (pronto := idioma.codigo(raw)):
        return pronto
    return traduzir(EVENTOS_LABELS.get(raw) or em_palavras(raw.replace("_", " ")).capitalize())


def label_modo(valor: str | None) -> str:
    raw = str(valor or "").strip()
    return traduzir(MODO_LABELS.get(raw, raw or "—"))


def label_papel(valor: str | None) -> str:
    raw = str(valor or "").strip()
    return traduzir(PAPEL_LABELS.get(raw, raw or "—"))


def label_intencao(valor: str | None) -> str:
    raw = str(valor or "").strip()
    return traduzir(INTENCAO_STATUS_LABELS.get(raw, raw or "—"))


def label_detalhe_ordem(valor: str | None) -> str:
    raw = str(valor or "").strip()
    if raw.startswith("atraso_segundos="):
        raw = "atrasado_gt_2h"
    motivo = MOTIVOS.get(raw.split(":", 1)[0])
    return idioma.registro(traduzir(motivo or DETALHE_ORDEM_LABELS.get(raw, raw)))


def label_rede(valor: str | None) -> str:
    raw = str(valor or "").strip()
    if not raw:
        return "—"
    return traduzir(REDE_NOME_LABELS.get(raw.lower(), raw))


def label_formato(valor: str | None) -> str:
    raw = str(valor or "").strip()
    if not raw:
        return "—"
    return traduzir(FORMATO_LABELS.get(raw.lower(), raw))


def fmt_data_br(valor: str | None) -> str:
    raw = str(valor or "").strip()
    if not raw:
        return "—"
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m and idioma.atual() == "en" and 1 <= int(m.group(2)) <= 12:
        return f"{int(m.group(3))} {mes_abrev(int(m.group(2)))} {m.group(1)}"
    if m:
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return raw


def fmt_datahora(valor: str | None, fuso: str = "America/Sao_Paulo") -> str:
    """Data e hora de um registro no relógio da pessoa. O banco guarda em UTC."""
    raw = str(valor or "").strip()
    if not raw:
        return "—"
    instante = _parse_utc_iso(raw)
    if instante is None:
        return raw
    local = formatar_horario_marca(instante.isoformat(), fuso)[1]
    quando = datetime.fromisoformat(local)
    if idioma.atual() == "en":
        return f"{quando.day} {mes_abrev(quando.month)} {quando:%Y %H:%M}"
    return quando.strftime("%d/%m/%Y %H:%M")


def titulo_peca_limpo(codigo: str | None, titulo: str | None) -> str:
    cod = str(codigo or "").strip()
    tit = str(titulo or "").strip()
    if not tit:
        return cod
    if not cod:
        return tit
    cod_norm = re.sub(r"[\s_-]+", "", cod).lower()
    m = re.match(r"^([A-Za-z0-9_-]+(?:\s+[A-Za-z0-9_-]+)?)\s*[·\-—:/]\s*(.+)$", tit)
    if m:
        pref_norm = re.sub(r"[\s_-]+", "", m.group(1)).lower()
        if pref_norm == cod_norm:
            return tit
    if tit.lower().startswith(cod.lower()):
        resto = tit[len(cod):]
        if not resto or resto[0] in (" ", "·", "-", "—", ":", "/"):
            return tit
    return f"{cod} · {tit}"


def resumo_lote_limpo(resumo: str | None, codigo: str | None = None) -> str:
    raw = str(resumo or "").strip()
    if not raw:
        return str(codigo or "").strip()
    limpo = re.sub(r"\s*\(mes_referencia\)", "", raw)
    return limpo.strip() or raw


def conta_label_limpo(rede_nome: str | None, conta_nome: str | None) -> str:
    rede = str(rede_nome or "").strip()
    conta = str(conta_nome or "").strip()
    if not conta:
        return rede or "—"
    if not rede:
        return conta
    if conta.lower().startswith(rede.lower()):
        return conta
    return f"{rede} · {conta}"


MESES_ABREV_PT = (
    "",
    "jan",
    "fev",
    "mar",
    "abr",
    "mai",
    "jun",
    "jul",
    "ago",
    "set",
    "out",
    "nov",
    "dez",
)
MESES_NOME_PT = (
    "",
    "Janeiro",
    "Fevereiro",
    "Março",
    "Abril",
    "Maio",
    "Junho",
    "Julho",
    "Agosto",
    "Setembro",
    "Outubro",
    "Novembro",
    "Dezembro",
)

def mes_abrev(mes: int) -> str:
    return (idioma.MESES_EN if idioma.atual() == "en" else MESES_ABREV_PT)[mes]


FUSO_LABELS = {
    "America/Sao_Paulo": "Horário de Brasília",
    "America/Recife": "Horário de Recife",
    "America/Manaus": "Horário de Manaus",
    "America/Fortaleza": "Horário de Fortaleza",
    "America/Bahia": "Horário da Bahia",
    "America/Belem": "Horário de Belém",
    "America/Cuiaba": "Horário de Cuiabá",
    "America/Porto_Velho": "Horário de Porto Velho",
    "America/Rio_Branco": "Horário do Acre",
    "UTC": "Horário UTC",
}
FORMATO_PLURAL_PT = {
    "imagem": ("imagem", "imagens"),
    "carrossel": ("carrossel", "carrosséis"),
    "video": ("vídeo", "vídeos"),
    "reels": ("reel", "reels"),
    "story": ("story", "stories"),
    "shorts": ("short", "shorts"),
    "texto": ("texto", "textos"),
}
REDE_CANONICA_MAP = {
    "instagram": "instagram",
    "instagram-standalone": "instagram",
    "instagram-unified": "instagram",
    "tiktok": "tiktok",
    "tiktok-business": "tiktok",
    "facebook": "facebook",
    "facebook pages": "facebook",
    "threads": "threads",
    "youtube": "youtube-shorts",
    "youtube-shorts": "youtube-shorts",
    "youtube shorts": "youtube-shorts",
    "linkedin": "linkedin",
    "linkedin-page": "linkedin",
    "pinterest": "pinterest",
    "x": "x",
    "x (twitter)": "x",
    "twitter": "x",
    "kwai": "kwai",
}
DIREITOS_ALERTA_TOKENS = (
    "não registra liberação",
    "nao registra liberacao",
    "direitos de voz",
    "voz e imagem",
    "imagem e voz",
    "liberação formal",
    "liberacao formal",
    "sem liberação",
    "sem liberacao",
    "pendente",
)


plural = idioma.plural


def nome_da_variante(nome: str) -> str:
    """“Peça 1” é o nome que o painel dá quando o agente não manda um. Qualquer outro é de quem escreveu."""
    return nome.replace("Peça", "Ad", 1) if idioma.atual() == "en" and re.fullmatch(r"Peça \d+", nome or "") else nome


def rede_slug_canonico(valor: str | None) -> str:
    raw = str(valor or "").strip().lower()
    if not raw:
        return "instagram"
    if raw in REDE_CANONICA_MAP:
        return REDE_CANONICA_MAP[raw]
    norm = normalizar_slug_rede(raw)
    return norm or raw


def _fmt_intervalo_curto_pt(d1_iso: str, d2_iso: str) -> str:
    try:
        d1 = dt.date.fromisoformat(d1_iso)
        d2 = dt.date.fromisoformat(d2_iso)
    except ValueError:
        return tr("{de} a {ate}", de=d1_iso, ate=d2_iso)
    if d1.month == d2.month and d1.year == d2.year:
        return tr("{de} a {ate}", de=d1.day, ate=f"{d2.day} {mes_abrev(d2.month)}")
    return tr("{de} a {ate}", de=f"{d1.day} {mes_abrev(d1.month)}", ate=f"{d2.day} {mes_abrev(d2.month)}")


def titulo_lote_limpo(nome: str | None) -> str:
    raw = str(nome or "").strip()
    if not raw:
        return ""
    m = re.match(
        r"^(?:Calendário\s*·\s*)?(Semana\s+\d+)\s*\((\d{4}-\d{2}-\d{2})\s+a\s+(\d{4}-\d{2}-\d{2})\)$",
        raw,
    )
    if m:
        return f"{m.group(1)} · {_fmt_intervalo_curto_pt(m.group(2), m.group(3))}"
    return re.sub(
        r"\((\d{4}-\d{2}-\d{2})\s+a\s+(\d{4}-\d{2}-\d{2})\)",
        lambda mm: f"· {_fmt_intervalo_curto_pt(mm.group(1), mm.group(2))}",
        raw,
    )


def resumo_lote_editorial(
    resumo: str | None,
    total_pecas: int = 0,
    redes: list[str] | None = None,
    formatos: dict[str, int] | None = None,
) -> str:
    raw = str(resumo or "").strip()
    eh_boilerplate = (not raw) or ("lote gerado automaticamente do calendário" in raw.lower()) or raw.endswith("Estúdio Web")
    if not eh_boilerplate:
        return resumo_lote_limpo(raw)

    redes_nomes: list[str] = []
    for r in redes or []:
        nome = label_rede(r)
        if nome and nome != "—" and nome not in redes_nomes:
            redes_nomes.append(nome)

    partes = [tr("Pacote com {n} posts", n=total_pecas)] if total_pecas > 1 else []
    if redes_nomes:
        partes.append(idioma.lista(redes_nomes))
    base = " · ".join(partes) or "Post"

    ordem_fmt = ("imagem", "carrossel", "video", "reels", "story", "shorts", "texto")
    partes_fmt: list[str] = []
    fmt_map = formatos or {}
    chaves_ord = [k for k in ordem_fmt if fmt_map.get(k)] + [
        k for k in fmt_map if k not in ordem_fmt and fmt_map.get(k)
    ]
    for chave in chaves_ord:
        qtd = int(fmt_map[chave])
        sing, plur = FORMATO_PLURAL_PT.get(chave.lower(), (chave, f"{chave}s"))
        partes_fmt.append(plural(qtd, sing, plur) if total_pecas > 1 else tr(sing).capitalize())

    return f"{base} · {idioma.lista(partes_fmt)}" if partes_fmt else base


def fmt_data_curta_pt(valor: str | None, fuso: str = "America/Sao_Paulo") -> str:
    raw = str(valor or "").strip()
    if not raw:
        return "—"
    m_date = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m_date:
        try:
            d = dt.date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
            return f"{d.day} {mes_abrev(d.month)}"
        except ValueError:
            return raw
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt_val = datetime.fromisoformat(iso)
    except ValueError:
        return raw
    try:
        tz = ZoneInfo(fuso or "America/Sao_Paulo")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("America/Sao_Paulo")
    if dt_val.tzinfo is not None:
        dt_val = dt_val.astimezone(tz)
    return f"{dt_val.day} {mes_abrev(dt_val.month)} · {dt_val.strftime('%H:%M' if idioma.atual() == 'en' else '%Hh%M')}"


def label_fuso(fuso: str | None) -> str:
    raw = str(fuso or "").strip()
    if not raw:
        return tr("Horário de Brasília")
    return traduzir(FUSO_LABELS.get(raw, raw))


def tem_alerta_direitos(direitos: str | None) -> bool:
    raw = str(direitos or "").strip().lower()
    if not raw:
        return False
    return any(tok in raw for tok in DIREITOS_ALERTA_TOKENS)


def fmt_duracao(segundos: float | int | None) -> str:
    if segundos is None:
        return ""
    try:
        total = max(1, int(round(float(segundos))))
    except (TypeError, ValueError):
        return ""
    mins, secs = divmod(total, 60)
    return f"{mins}:{secs:02d}"


def fmt_moeda_brl(valor: float | int | None) -> str:
    if valor is None:
        return "—"
    if idioma.atual() == "en":
        return f"R$ {float(valor):,.2f}"
    inteiro, frac = f"{float(valor):,.2f}".split(".")
    inteiro_br = inteiro.replace(",", ".")
    return f"R$ {inteiro_br},{frac}"


def _decimal(texto: str) -> str:
    return texto if idioma.atual() == "en" else texto.replace(".", ",")


def fmt_pct(valor: float | int | None) -> str:
    if valor is None:
        return "—"
    v = float(valor)
    txt = f"{v:.2f}".rstrip("0").rstrip(".")
    return f"{_decimal(txt)}%"


def fmt_delta_sinal(valor: float | int | None) -> str:
    if valor is None:
        return "—"
    v = float(valor)
    sinal = "+" if v > 0 else ""
    txt = _decimal(f"{v:.1f}".rstrip("0").rstrip("."))
    return f"{sinal}{txt}%"


def fmt_num_limpo(valor: float | int | None) -> str:
    if valor is None:
        return "0"
    v = float(valor)
    if v.is_integer():
        return str(int(v))
    return _decimal(f"{v:.2f}".rstrip("0").rstrip("."))


def fmt_dia_hora(valor: str | None, fuso: str = "America/Sao_Paulo") -> str:
    """“24 dez, às 14h20”."""
    return fmt_data_curta_pt(valor, fuso).replace(" · ", " at " if idioma.atual() == "en" else ", às ", 1)


def _hora_no_campo(valor: str | None, fuso: str) -> str:
    """Horário guardado no post como ele deve aparecer num campo de data e hora."""
    if not valor or len(valor) <= 10:
        return ""
    try:
        return formatar_horario_marca(parse_agendado_para(valor, fuso), fuso)[1]
    except OrdemValidacaoErro:
        return ""


def _hoje_local_date(clock: Callable[[], float], fuso: str = "America/Sao_Paulo") -> dt.date:
    try:
        tz = ZoneInfo(fuso or "America/Sao_Paulo")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("America/Sao_Paulo")
    return dt.datetime.fromtimestamp(clock(), tz=tz).date()


def _ordenar_lotes_editorial(lotes: list[dict[str, Any]], hoje: dt.date) -> list[dict[str, Any]]:
    """Ordena lotes para visualização editorial: pendentes da semana atual e próximas semanas primeiro."""
    inicio_semana = hoje - dt.timedelta(days=hoje.weekday())
    fim_semana = inicio_semana + dt.timedelta(days=6)

    def _chave(lote: dict[str, Any]):
        status = str(lote.get("revisao_status") or "")
        grupo_status = 0 if status in ("aguardando_decisao", "ajuste_solicitado") else 1
        sem_raw = str(lote.get("semana") or "").strip()
        sem_dt: dt.date | None = None
        if sem_raw:
            try:
                sem_dt = dt.date.fromisoformat(sem_raw[:10])
            except ValueError:
                sem_dt = None
        eh_cal = "-cal-" in str(lote.get("codigo") or "")
        if sem_dt is not None:
            if inicio_semana <= sem_dt <= fim_semana:
                return (grupo_status, 0, sem_dt.toordinal(), 1 if eh_cal else 0, int(lote.get("id") or 0))
            if sem_dt > fim_semana:
                return (grupo_status, 1, sem_dt.toordinal(), 1 if eh_cal else 0, int(lote.get("id") or 0))
            return (grupo_status, 2, -sem_dt.toordinal(), 1 if eh_cal else 0, int(lote.get("id") or 0))
        return (grupo_status, 3, 0, 0, -int(lote.get("id") or 0))

    ordenados = sorted(lotes, key=_chave)
    for lote in ordenados:
        sem_raw = str(lote.get("semana") or "").strip()
        eh_atual = False
        if sem_raw:
            try:
                sem_dt = dt.date.fromisoformat(sem_raw[:10])
                eh_atual = inicio_semana <= sem_dt <= fim_semana
            except ValueError:
                eh_atual = False
        lote["eh_semana_atual"] = eh_atual
    return ordenados


def _ordem_programada(ordem, agora: dt.datetime) -> bool:
    instante = _parse_utc_iso(ordem["agendado_para"])
    return bool(instante and instante > agora and ordem["status"] in ("intencao", "aceita")
                and ordem["modo"] == "automatico")


def _ordens_resumo_lotes(conn, rev_ids: list[int]) -> dict[int, list]:
    """Busca só os campos de exibição das ordens das revisões já no escopo do usuário."""
    if not rev_ids:
        return {}
    placeholders = ",".join("?" for _ in rev_ids)
    rows = conn.execute(
        f"""SELECT revisao_id, status, modo, agendado_para
              FROM ordens_envio
             WHERE revisao_id IN ({placeholders}) AND status IN ('publicada', 'intencao', 'aceita')""",
        rev_ids,
    )
    por_revisao: dict[int, list] = {}
    for row in rows:
        por_revisao.setdefault(int(row["revisao_id"]), []).append(row)
    return por_revisao


def _estado_exibido_lote(status: str, pecas: list[dict], ordens: list, agora: dt.datetime) -> dict:
    """Resume o andamento sem alterar a decisão editorial gravada da revisão."""
    if status == "aguardando_decisao" and pecas and all(p["aprovada"] for p in pecas):
        status = "pecas_aprovadas"
    aprovado = status in ("aprovado", "aprovado_para_publicar", "pecas_aprovadas")
    rotulo = "Aprovado" if status == "pecas_aprovadas" else STATUS_LABELS.get(status, status)
    if aprovado:
        publicadas = sum(o["status"] == "publicada" for o in ordens)
        programadas = sum(_ordem_programada(o, agora) for o in ordens)
        partes = [
            plural(n, singular, muitos)
            for n, singular, muitos in (
                (publicadas, "publicada", "publicadas"),
                (programadas, "programada", "programadas"),
            )
            if n
        ]
        if partes:
            rotulo = " · ".join(partes)
    return {"status": status, "rotulo": rotulo, "aprovado": aprovado}


def _enriquecer_lotes_midia(
    db_path: Path, lotes: list[dict[str, Any]], agora: dt.datetime,
) -> list[dict[str, Any]]:
    """Anexa miniaturas, texto editorial e estado de exibição em consultas read-only agrupadas."""
    if not lotes:
        return []
    rev_ids = sorted({int(l["revisao_atual_id"]) for l in lotes if l.get("revisao_atual_id")})
    pecas_por_rev: dict[int, list[dict[str, Any]]] = {}
    ordens_por_rev: dict[int, list] = {}
    cairam: set[int] = set()
    if rev_ids:
        placeholders = ",".join("?" for _ in rev_ids)
        with connect(db_path) as conn:
            rows = conn.execute(
                f"""
                SELECT p.revisao_id, p.codigo_peca, p.titulo, p.formato, p.redes_json, p.direitos, p.agendado_para,
                       p.arquivos_json, {PECA_APROVADA_SQL} AS aprovada
                  FROM lote_pecas p
                  JOIN lote_revisoes r ON r.id = p.revisao_id
                 WHERE p.revisao_id IN ({placeholders})
                 ORDER BY p.revisao_id, p.ordem, p.id
                """,
                rev_ids,
            ).fetchall()
            ordens_por_rev = _ordens_resumo_lotes(conn, rev_ids)
            cairam = oks_que_cairam(conn, rev_ids)
        for r in rows:
            pecas_por_rev.setdefault(int(r["revisao_id"]), []).append(dict(r))

    enriquecidos: list[dict[str, Any]] = []
    for lote in lotes:
        item = dict(lote)
        rev_id = int(item.get("revisao_atual_id") or 0)
        pecas = pecas_por_rev.get(rev_id, [])
        thumbs: list[dict[str, Any]] = []
        redes_unicas: list[str] = []
        formatos_counts: dict[str, int] = {}
        tem_alerta_dir = False

        for p in pecas:
            fmt = str(p.get("formato") or "imagem").strip().lower()
            formatos_counts[fmt] = formatos_counts.get(fmt, 0) + 1
            if tem_alerta_direitos(p.get("direitos")):
                tem_alerta_dir = True
            try:
                redes_p = json.loads(p["redes_json"] or "[]")
            except ValueError:
                redes_p = []
            rede_principal = rede_slug_canonico(redes_p[0]) if redes_p else "instagram"
            for r_raw in redes_p:
                slug = rede_slug_canonico(r_raw)
                if slug not in redes_unicas:
                    redes_unicas.append(slug)

            if len(thumbs) < 4:
                try:
                    arqs = json.loads(p["arquivos_json"] or "[]")
                except ValueError:
                    arqs = []
                if arqs:
                    arq0 = arqs[0]
                    mime = str(arq0.get("mime_type") or "").lower()
                    thumbs.append(
                        {
                            "url": f"/lotes/{item['id']}/revisoes/{rev_id}/pecas/{p['codigo_peca']}/arquivos/0",
                            "is_video": mime.startswith("video/"),
                            "slides_count": len(arqs),
                            "duration_label": fmt_duracao(arq0.get("duration_seconds")),
                            "codigo_peca": p["codigo_peca"],
                            "titulo": p["titulo"],
                            "rede_slug": rede_principal,
                        }
                    )

        item["estado_exibido"] = _estado_exibido_lote(
            item["revisao_status"], pecas, ordens_por_rev.get(rev_id, []), agora,
        )
        if rev_id in cairam and item["estado_exibido"]["status"] == "aguardando_decisao":
            item["estado_exibido"]["rotulo"] = "O ok caiu"
        item["quando"] = min((p["agendado_para"] for p in pecas if p["agendado_para"]), default="")
        item["thumbs"] = thumbs
        item["redes_unicas"] = redes_unicas
        item["formatos_counts"] = formatos_counts
        item["titulo_limpo"] = (pecas[0]["titulo"] if len(pecas) == 1 else "") or titulo_lote_limpo(item.get("nome"))
        item["resumo_editorial"] = resumo_lote_editorial(
            item.get("resumo"),
            total_pecas=int(item.get("total_pecas") or len(pecas)),
            redes=redes_unicas,
            formatos=formatos_counts,
        )
        item["tem_alerta_direitos"] = tem_alerta_dir
        enriquecidos.append(item)
    return enriquecidos


def _miniaturas(db_path: Path, marca_id: int, shas: list[str]) -> dict[str, str]:
    """Endereço de cada imagem do banco, pelo post que a usa. Assim não há rota nova para mídia."""
    if not shas:
        return {}
    marcas = ",".join("?" for _ in shas)
    with connect(db_path) as conn:
        linhas = conn.execute(
            f"""
            SELECT COALESCE(json_extract(a.value, '$.cortada_de'), json_extract(a.value, '$.sha256')) AS sha, r.lote_id, p.revisao_id, p.codigo_peca, a.key AS i
              FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id JOIN lotes l ON l.id = r.lote_id, json_each(p.arquivos_json) a
             WHERE l.marca_id = ? AND sha IN ({marcas}) ORDER BY p.id
            """,
            (marca_id, *shas),
        ).fetchall()
    return {r["sha"]: f"/lotes/{r['lote_id']}/revisoes/{r['revisao_id']}/pecas/{r['codigo_peca']}/arquivos/{r['i']}" for r in linhas}


DIAS_AGENDA = ("Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo")
DIAS_AGENDA_CURTOS = ("Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom")


def _data_agenda(valor: str | None) -> dt.date | None:
    if not valor or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", valor):
        return None
    try:
        data = dt.date.fromisoformat(valor)
    except ValueError:
        return None
    # Uma célula pode precisar mostrar também a semana do mês vizinho.
    return data if 2 <= data.year <= 9998 else None


def _formato_agenda(rede: str, formato: str) -> tuple[str, str]:
    if rede != "instagram":
        return "rede", REDE_NOME_LABELS.get(rede, rede)
    if eh_formato_story(formato):
        return "stories", "Stories"
    if formato.strip().casefold() in ("reel", "reels", "video", "vídeo"):
        return "reels", "Reels"
    return "feed", "Feed"


def _destinos_agenda(
    db_path: Path,
    sessao,
    *,
    ordens: list[dict],
    marca_slug: str | None,
    rede_slug: str | None,
    agora: dt.datetime,
) -> tuple[dict, dict]:
    destinos: dict = {}

    def adicionar(item, rede, data, hora, status, rotulo, *, grupo, ordem=None, dia_previsto=None):
        lote, revisao, codigo = item["lote_id"], item["revisao_id"], item["codigo_peca"]
        chave = f"{lote}-{revisao}-{codigo}"
        tipo, formato = _formato_agenda(rede, item["formato"])
        cartao = destinos.setdefault(data, {}).setdefault(
            chave, {"id": chave, "lote": lote, "revisao": revisao, "codigo": codigo, "destinos": []},
        )
        cartao["destinos"].append({
            "id": str(ordem["id"]) if ordem else rede,
            "item": chave,
            "tipo": tipo, "formato": formato, "rede": rede,
            "rede_nome": REDE_NOME_LABELS.get(rede, rede), "formato_original": item["formato"],
            "hora": hora, "dia_previsto": dia_previsto, "fuso": item["marca_fuso"],
            "status": status, "rotulo": rotulo,
            "grupo": grupo, "ordem": ordem,
        })

    redes_com_ordem = set()
    for ordem in ordens:
        rede = rede_slug_canonico(ordem["rede_slug"])
        status = ordem["status"]
        if status in ("removida", "substituida"):
            continue  # Ordens históricas ficam em Publicação, não no calendário editorial.
        if status != "cancelada":
            redes_com_ordem.add((ordem["revisao_id"], ordem["codigo_peca"], rede))

        agendado = ordem["agendado_para"]
        marca_fuso = ordem["marca_fuso"]
        _, horario_local = formatar_horario_marca(
            (ordem["publicada_em"] if status == "publicada" else None) or agendado, marca_fuso
        )
        data = _data_agenda(horario_local[:10])
        grupo = "outros"
        rotulo = ordem["status_label"]
        if _ordem_programada(ordem, agora):
            status, rotulo, grupo = "programada", "Programada", "programadas"
        elif status == "publicada":
            rotulo = "Publicada"
        adicionar(
            {**ordem, "formato": ordem["peca_formato"]}, rede, data, horario_local[11:16],
            status, rotulo, grupo=grupo, ordem=ordem,
        )

    if not sessao.marca_ids:
        return destinos

    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    extra = ""
    if marca_slug:
        extra = " AND m.slug = ?"
        params.append(marca_slug)

    with connect(db_path) as conn:
        pecas = conn.execute(
            f"""
            SELECT l.id AS lote_id, r.id AS revisao_id, r.status, m.fuso_horario AS marca_fuso,
                   p.codigo_peca, p.titulo, p.formato, p.redes_json, p.agendado_para, {PECA_APROVADA_SQL} AS aprovada
              FROM lotes l
              JOIN marcas m ON m.id = l.marca_id
              JOIN lote_revisoes r ON r.id = l.revisao_atual_id
              JOIN lote_pecas p ON p.revisao_id = r.id
             WHERE l.marca_id IN ({placeholders}) AND m.ativa = 1 {extra}
             ORDER BY p.agendado_para, l.id, p.ordem
            """,
            params,
        ).fetchall()
        revisoes_antigas = {
            o["revisao_id"] for o in ordens if eh_formato_story(o["peca_formato"])
        } - {p["revisao_id"] for p in pecas}
        partes_antigas = []
        if revisoes_antigas:
            marcadores = ",".join("?" for _ in revisoes_antigas)
            partes_antigas = conn.execute(
                f"SELECT revisao_id, codigo_peca, titulo, formato FROM lote_pecas"
                f" WHERE revisao_id IN ({marcadores})",
                tuple(revisoes_antigas),
            ).fetchall()

    for peca in pecas:
        redes = dict.fromkeys(map(rede_slug_canonico, json.loads(peca["redes_json"] or "[]") or ["instagram"]))
        horario = str(peca["agendado_para"] or "").strip()
        data, hora = _data_agenda(horario[:10]), ""
        if data and len(horario) > 10:
            try:
                instante = datetime.fromisoformat(horario)
            except ValueError:
                instante = None
            if instante and instante.tzinfo is not None:
                _, local = formatar_horario_marca(horario, peca["marca_fuso"])
                data, hora = _data_agenda(local[:10]), local[11:16]
            elif instante:
                hora = instante.strftime("%H:%M")
        status = peca["status"]
        if status == "aguardando_decisao" and peca["aprovada"]:
            status = "aprovado"
        grupo = "revisoes" if status in ("aguardando_decisao", "ajuste_solicitado") else "outros"
        rotulo = {
            "aprovado": "Aprovado · falta programar",
            "aprovado_para_publicar": "Aprovado · falta programar",
        }.get(status, STATUS_LABELS.get(status, status))
        for rede in redes:
            if rede_slug and rede_slug != rede:
                continue
            if (peca["revisao_id"], peca["codigo_peca"], rede) not in redes_com_ordem:
                adicionar(
                    peca, rede, data if hora else None, hora, status, rotulo,
                    grupo=grupo, dia_previsto=data if not hora else None,
                )

    stories_por_revisao = {}
    for peca in pecas + partes_antigas:
        if eh_formato_story(peca["formato"]):
            stories_por_revisao.setdefault(peca["revisao_id"], []).append(peca)
    sequencias = {rev: mapear_sequencias_stories(stories) for rev, stories in stories_por_revisao.items()}
    for cartoes in destinos.values():
        for cartao in cartoes.values():
            dados = sequencias.get(cartao["revisao"], {}).get(cartao["codigo"])
            if dados:
                primeiro, pauta, total = dados
                cartao["sequencia"] = {
                    "id": f"{cartao['lote']}-{cartao['revisao']}-{primeiro}",
                    "pauta": pauta,
                    "total": total,
                }

    return destinos


def _montar_agenda(destinos: dict, *, hoje: dt.date, args) -> dict:
    mes = _data_agenda(f'{args.get("mes", "")}-01')
    visao = args.get("visao") if args.get("visao") in ("semana", "mes") else ("mes" if mes else "semana")
    selecionado = _data_agenda(args.get("dia"))
    if selecionado is None:
        selecionado = hoje if not mes or (hoje.year, hoje.month) == (mes.year, mes.month) else mes

    sem_horario_ativo = args.get("sem_horario") == "1"
    item_id, destino_id = args.get("item"), args.get("destino", "")
    if item_id and destino_id.isdecimal():
        # Um envio imediato pode ganhar data quando chega o recibo da rede.
        for dia, itens in destinos.items():
            cartao_ordem = itens.get(item_id)
            if cartao_ordem and any(i["id"] == destino_id for i in cartao_ordem["destinos"]):
                sem_horario_ativo = dia is None
                selecionado = dia or selecionado
                break

    def ordenar(itens):
        return sorted(itens, key=lambda d: (d["hora"] or "24:00", d["rede"], d["id"]))

    ordem_grupos = ("programadas", "revisoes", "outros")

    def principal(itens):
        return min(itens, key=lambda d: ordem_grupos.index(d["grupo"]))

    def id_publicacao(cartao):
        return cartao["sequencia"]["id"] if "sequencia" in cartao else cartao["id"]

    def resumir_sequencia(itens, total):
        por_rede = {}
        for item in itens:
            por_rede.setdefault(item["rede"], []).append(item)
        linhas = []
        for destinos_rede in por_rede.values():
            linha = destinos_rede[0]
            if len({d["status"] for d in destinos_rede}) > 1 or len({d["item"] for d in destinos_rede}) < total:
                linha = {**linha, "status": "misto", "rotulo": "Cada um num estado"}
            linhas.append(linha)
        return linhas

    def cartoes(data):
        reunidos = {}
        for cartao in destinos.get(data, {}).values():
            chave = id_publicacao(cartao)
            unidade = reunidos.setdefault(chave, {**cartao, "id": chave, "destinos": []})
            unidade["destinos"].extend(cartao["destinos"])
        grupos = {grupo: [] for grupo in ordem_grupos}
        for cartao in reunidos.values():
            itens = ordenar(cartao["destinos"])
            destaque = principal(itens)
            sequencia = cartao.get("sequencia")
            linhas = resumir_sequencia(itens, sequencia["total"]) if sequencia else itens
            grupos[destaque["grupo"]].append({
                **cartao, "destinos": itens, "principal": destaque, "linhas": linhas,
            })
        for grupo in grupos.values():
            grupo.sort(key=lambda c: c["principal"]["hora"] or "24:00")
        return grupos

    semana = selecionado - dt.timedelta(days=selecionado.weekday())
    if visao == "semana":
        dias = [semana + dt.timedelta(days=i) for i in range(7)]
        periodo = f"{fmt_data_curta_pt(dias[0].isoformat())} – {fmt_data_curta_pt(dias[-1].isoformat())}"
        anterior, proximo = selecionado - dt.timedelta(days=7), selecionado + dt.timedelta(days=7)
    else:
        dias = list(calendar.Calendar().itermonthdates(selecionado.year, selecionado.month))
        inicio = selecionado.replace(day=1)
        anterior = (inicio - dt.timedelta(days=1)).replace(day=1)
        proximo = (inicio + dt.timedelta(days=32)).replace(day=1)
        periodo = f"{tr(MESES_NOME_PT[selecionado.month])} {selecionado.year}"

    def rotulo_dia(data):
        semana, mes = tr(DIAS_AGENDA[data.weekday()]), tr(MESES_NOME_PT[data.month])
        return f"{semana}, {data.day} {mes}" if idioma.atual() == "en" else f"{semana}, {data.day} de {mes.lower()}"

    grade = []
    for dia in dias:
        itens = ordenar(i for grupo in cartoes(dia).values() for c in grupo for i in c["linhas"])
        grade.append({
            "data": dia, "dia_curto": tr(DIAS_AGENDA_CURTOS[dia.weekday()]), "rotulo": rotulo_dia(dia),
            "fora_mes": visao == "mes" and dia.month != selecionado.month,
            "itens": itens[:3], "total": len(itens),
        })

    grupos = cartoes(selecionado)
    revisoes_mistas = [
        (cartao, destino)
        for cartao in grupos["programadas"]
        for destino in cartao["destinos"]
        if destino["grupo"] == "revisoes" and "sequencia" not in cartao
    ]
    proxima_programada = None
    if selecionado == hoje and not grupos["programadas"]:
        proxima_programada = min(
            ((dia, item["hora"], item["rede_nome"]) for dia, cards in destinos.items()
             if dia and dia > hoje for card in cards.values() for item in card["destinos"]
             if item["grupo"] == "programadas"),
            default=None,
        )
    proxima_para_aprovar = None
    if not any(grupos.values()):
        esperando = [
            (dia, item["hora"], item["item"]) for dia, cards in destinos.items() if dia
            for card in cards.values() for item in card["destinos"] if item["status"] == "aguardando_decisao"
        ]
        proxima_para_aprovar = min((e for e in esperando if e[0] >= hoje), default=min(esperando, default=None))
    sem_horario = cartoes(None)
    cartoes_do_dia = [c for grupo in grupos.values() for c in grupo]
    sem_horario = [c for grupo in sem_horario.values() for c in grupo]
    data_cartao = None if sem_horario_ativo else selecionado
    cartao = destinos.get(data_cartao, {}).get(item_id)
    sem_horario_ativo = bool(cartao and sem_horario_ativo)
    destino = None
    if not cartao:
        padrao = next(iter(grupos["revisoes"] or cartoes_do_dia), None)
        if padrao:
            cartao = destinos[selecionado][padrao["principal"]["item"]]
            data_cartao = selecionado
    atalhos_stories = {}
    if cartao:
        itens = ordenar(cartao["destinos"])
        cartao = {**cartao, "destinos": itens}
        destino = next((i for i in itens if i["id"] == destino_id), principal(itens))
        if "sequencia" in cartao:
            publicacao = id_publicacao(cartao)
            candidatos = [
                (dia, parte["codigo"], item)
                for dia, no_dia in destinos.items() for parte in no_dia.values()
                if id_publicacao(parte) == publicacao
                for item in parte["destinos"]
            ]
            candidatos.sort(key=lambda c: (
                c[2]["rede"] != destino["rede"], c[0] != data_cartao, c[2]["status"] == "cancelada",
            ))
            for dia, codigo, item in candidatos:
                atalhos_stories.setdefault(codigo, {"dia": dia, "destino": item})
    return {
        "hoje": hoje, "dia": selecionado, "dia_rotulo": rotulo_dia(selecionado),
        "visao": visao, "periodo": periodo, "grade": grade, "anterior": anterior, "proximo": proximo,
        "grupos": grupos, "sem_horario": sem_horario, "sem_horario_ativo": sem_horario_ativo,
        "revisoes_mistas": revisoes_mistas, "proxima_programada": proxima_programada, "proxima_para_aprovar": proxima_para_aprovar,
        "cartao": cartao, "destino": destino,
        "publicacao": id_publicacao(cartao) if cartao else None, "atalhos_stories": atalhos_stories,
    }


def _previa_agenda(config, sessao, cartao, destino, *, agora):
    if not cartao:
        return None
    detalhe = obter_detalhe_lote(config, sessao, cartao["lote"], revisao_id=cartao["revisao"])
    if not detalhe:
        return None
    peca = next((p for p in detalhe["pecas"] if p["codigo_peca"] == cartao["codigo"]), None)
    if not peca:
        return None
    contas_por_rede = {}
    if any(not item["ordem"] for item in cartao["destinos"]):
        for conta in listar_contas_usuario(config.db_path, sessao, marca_slug=detalhe["lote"]["marca_slug"]):
            if not conta["desconectada"]:
                contas_por_rede.setdefault(rede_slug_canonico(conta["rede_slug"]), []).append(conta)

    contas = {}
    provedor = ""
    for item in cartao["destinos"]:
        ordem = item["ordem"]
        candidatas = contas_por_rede.get(item["rede"], [])
        conta = ordem["conta_nome"] if ordem else (candidatas[0]["nome"] if len(candidatas) == 1 else "")
        contas[item["id"]] = conta
        if item is destino and len(candidatas) == 1:
            provedor = candidatas[0]["provedor"]

    ordem, rede = destino["ordem"], destino["rede"]
    pode_decidir = sessao.pode_decidir and detalhe["eh_revisao_atual"] and detalhe["revisao"]["status"] != "ajuste_solicitado"
    sequencia = sequencia_stories(peca, detalhe["pecas"])
    sequencia_pendente = any(not story["aprovada"] for story in sequencia)
    pode_enviar = pode_decidir and not ordem
    conta_rede = obter_rede(rede)
    contas_envio = []
    conta_story_incompativel = False
    if pode_enviar and conta_rede:
        modo_rede = resolver_modo_efetivo(conta_rede, autorizar_gasto_x=config.autorizar_gasto_x)
        for conta in contas_por_rede.get(rede, []):
            if conta["modo"] == "manual_assistido":
                contas_envio.append(conta)
            elif modo_rede == "automatico":
                if rede == "instagram" and eh_formato_story(peca["formato"]) and not conta_aceita_story_automatico(
                    conta["postiz_id"], conta["provedor"]
                ):
                    conta_story_incompativel = True
                else:
                    contas_envio.append(conta)
    contas_calendario = [c for c in contas_envio if c["modo"] == "automatico" and (not sequencia or rede == "instagram")]
    previsao = horario_previsto = None
    horarios_stories = []
    motivo_sem_previsao = None
    if contas_calendario:
        pecas = sequencia or [peca]
        try:
            horarios = horarios_do_calendario(pecas, destino["fuso"])
            if horarios[0] <= agora:
                raise OrdemValidacaoErro("O horário do calendário já passou.")
            previsao = referencia_horarios_calendario(horarios)
            rotulos = [fmt_data_curta_pt(h.isoformat(), destino["fuso"]) for h in horarios]
            horario_previsto = rotulos[0]
            if sequencia:
                horarios_stories = rotulos
        except OrdemValidacaoErro as err:
            motivo_sem_previsao = str(err)
    marca_id_prev = int(detalhe["lote"]["marca_id"])
    marca_slug_prev = str(detalhe["lote"]["marca_slug"])
    utms_existentes = listar_utms_peca(
        config.db_path,
        marca_id=marca_id_prev,
        peca_id=int(peca["id"]),
        rede_slug=rede,
    )
    return {
        "peca": peca,
        "historia": historia_do_post(config.db_path, cartao["lote"], cartao["revisao"]),
        "posts_no_pacote": len(detalhe["pecas"]),
        "utm_peca": utms_existentes[0] if utms_existentes else None,
        "marca_slug": marca_slug_prev,
        "lote_nome": titulo_lote_limpo(detalhe["lote"]["nome"]),
        "pode_aprovar": pode_decidir and (sequencia_pendente if sequencia else not peca["aprovada"]),
        "sequencia_stories": sequencia,
        "contas_envio": contas_envio,
        "sem_conta_envio": pode_enviar and not contas_envio,
        "conta_story_incompativel": conta_story_incompativel,
        "contas_calendario": contas_calendario,
        "previsao": previsao,
        "horario_previsto": horario_previsto,
        "horarios_stories": horarios_stories,
        "motivo_sem_previsao": motivo_sem_previsao,
        "opcoes_tiktok": OPCOES_VIDEO_TIKTOK if rede == "tiktok" and any(
            arq.get("mime_type", "").startswith("video/") for arq in peca["arquivos"]
        ) else {},
        "contas": contas,
        "legenda": ordem["legenda_rede"] if ordem else _selecionar_legenda(peca["legendas"], rede, provedor),
        "fixa": peca["codigo_peca"].lower().endswith("-fixado"),
        "permite_perfil": rede == "instagram" and destino["tipo"] in ("feed", "reels"),
    }


def _construir_svg_barras_loja(
    dias: list[dict[str, Any]],
    *,
    cor_barra: str,
    nome_loja: str,
    unidade_label: str,
) -> dict[str, Any]:
    """Pré-calcula geometria numérica limpa para gráfico SVG inline server-side (ZERO JS, ZERO |safe)."""
    valores_validos = [int(d["valor"]) for d in dias if d.get("valor") is not None]
    max_val = max(valores_validos) if valores_validos else 0

    width = 540
    height = 178
    pad_left = 58 if max_val >= 10000 else (48 if max_val >= 1000 else 34)
    pad_right = 14
    pad_top = 24
    pad_bottom = 34
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    y_base = pad_top + plot_h
    max_y = max(max_val, 2)
    if max_y <= 4:
        tick_vals = list(range(0, max_y + 1))
    else:
        step = max(1, (max_y + 3) // 4)
        tick_vals = list(range(0, max_y + 1, step))
        if tick_vals[-1] != max_y:
            tick_vals.append(max_y)

    y_ticks = []
    for tv in tick_vals:
        y_pos = round(y_base - (tv / max_y) * plot_h, 1)
        y_ticks.append({"valor": tv, "y": y_pos})

    n = len(dias)
    slot_w = plot_w / max(n, 1)
    bar_w = round(min(26.0, max(6.0, slot_w * 0.64)), 1)
    step_x = 1 if n <= 8 else (2 if n <= 16 else 5)

    barras = []
    tem_null = False
    for idx, d in enumerate(dias):
        data_iso = str(d.get("data") or "")
        data_br = fmt_data_br(data_iso)
        data_curta = f"{data_iso[8:10]}/{data_iso[5:7]}" if len(data_iso) == 10 else data_iso
        cx = round(pad_left + (idx + 0.5) * slot_w, 1)
        x = round(cx - bar_w / 2, 1)
        val = d.get("valor")
        show_x = (
            (idx == n - 1)
            or (idx % step_x == 0 and (n - 1 - idx) >= max(1, step_x - 1))
        )

        if val is None:
            tem_null = True
            barras.append(
                {
                    "kind": "null",
                    "x": x,
                    "cx": cx,
                    "y": round(y_base - 14, 1),
                    "w": bar_w,
                    "h": 14,
                    "label_x": data_curta if show_x else "",
                    "tooltip": f"{data_br} · {nome_loja}: - ({tr('NULL, sem valor divulgado')})",
                }
            )
        elif int(val) == 0:
            barras.append(
                {
                    "kind": "zero",
                    "x": x,
                    "cx": cx,
                    "y": round(y_base - 2, 1),
                    "w": bar_w,
                    "h": 2,
                    "label_x": data_curta if show_x else "",
                    "tooltip": f"{data_br} · {nome_loja}: 0 {unidade_label}",
                }
            )
        else:
            iv = int(val)
            bh = round(max(8.0, (iv / max_y) * plot_h), 1)
            by = round(y_base - bh, 1)
            barras.append(
                {
                    "kind": "bar",
                    "x": x,
                    "cx": cx,
                    "y": by,
                    "w": bar_w,
                    "h": bh,
                    "valor": iv,
                    "valor_y": round(by - 5, 1),
                    "label_x": data_curta if show_x else "",
                    "tooltip": f"{data_br} · {nome_loja}: {iv} {unidade_label}",
                }
            )

    return {
        "width": width,
        "height": height,
        "pad_left": pad_left,
        "pad_right": pad_right,
        "y_base": y_base,
        "x_end": width - pad_right,
        "cor_barra": cor_barra,
        "y_ticks": y_ticks,
        "barras": barras,
        "tem_dados": bool(dias),
        "tem_null": tem_null,
    }


TIKTOK_SIG_RE = re.compile(r"^/tiktok[A-Za-z0-9_-]{4,96}\.txt$", re.IGNORECASE | re.ASCII)
META_CODE_RE = re.compile(r"^[0-9a-f]{16,64}$")


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + pad)


ALLOWED_SERVE_MIMES = frozenset(EXT_TO_MIME.values())
# Faixas que não identificam uma pessoa: esta máquina e redes internas, como a do Docker.
REDES_INTERNAS = tuple(
    ipaddress.ip_network(r)
    for r in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "::1/128", "fc00::/7", "fe80::/10")
)


def _ler_ip(valor: str | None):
    try:
        ip = ipaddress.ip_address((valor or "").strip())
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _eh_proxy_declarado(ip) -> bool:
    return ip is not None and any(ip in rede for rede in current_app.config.get("PROXIES_CONFIAVEIS", ()))


def _from_trusted_proxy() -> bool:
    """Só o que está em SOCIAL_PROXIES_CONFIAVEIS, nem esta máquina escapa: cabeçalho qualquer um escreve."""
    return _eh_proxy_declarado(_ler_ip(request.remote_addr))


def _validar_meta_signed_request(signed_request: str, secret: str | None) -> tuple[dict | None, int]:
    if not secret:
        return None, 503
    if not isinstance(signed_request, str) or "." not in signed_request:
        return None, 400
    parts = signed_request.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None, 400
    encoded_sig, encoded_payload = parts
    try:
        sig = _b64url_decode(encoded_sig)
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
    except Exception:
        return None, 400
    if not isinstance(payload, dict):
        return None, 400
    algo = str(payload.get("algorithm") or "HMAC-SHA256").upper()
    if algo != "HMAC-SHA256":
        return None, 400
    expected = hmac.digest(secret.encode("utf-8"), encoded_payload.encode("ascii"), "sha256")
    if not hmac.compare_digest(sig, expected):
        return None, 403
    return payload, 200


def _origem_do_pedido() -> tuple[str, bool]:
    """Endereço de quem pede e se várias pessoas podem estar chegando por ele.

    De proxy declarado vale o último endereço de X-Forwarded-For que não seja outro proxy declarado: é o que
    o proxy viu. Os anteriores, e qualquer outro cabeçalho, podem ter sido escritos por quem pede.
    """
    ip = _ler_ip(request.remote_addr)
    if ip is None:
        return "unknown", True
    informado = False
    if _eh_proxy_declarado(ip):
        for item in reversed(request.headers.get("X-Forwarded-For", "").split(",")):
            anterior = _ler_ip(item)
            if anterior is None:
                break
            ip = anterior
            if not _eh_proxy_declarado(ip):
                informado = not ip.is_loopback
                break
    compartilhado = not informado and any(ip in rede for rede in REDES_INTERNAS)
    if ip.version == 6:  # cada casa recebe um /64 inteiro
        return str(ipaddress.ip_network((ip, 64), strict=False)), compartilhado
    return str(ip), compartilhado


def _client_ip() -> str:
    return _origem_do_pedido()[0]


def _uma(mapping, chave: str) -> str:
    vals = mapping.getlist(chave)
    if len(vals) > 1:
        abort(400)
    return vals[0] if vals else ""


def _opcoes_video_tiktok():
    opcoes = {}
    for opcao in (*OPCOES_VIDEO_TIKTOK, "publico_tiktok", "direitos_voz_musica_confirmados"):
        escolha = _uma(request.form, opcao)
        if escolha in ("sim", "nao"):
            opcoes[opcao] = escolha == "sim"
    return opcoes


def _safe_next_path(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return "/"
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or any(ord(c) < 32 for c in raw):
        return "/"
    parsed = urlsplit(raw)
    if parsed.scheme or parsed.netloc:
        return "/"
    return raw


def _construir_url_redirect_segura(public_url: str, raw_path: str, raw_query: bytes) -> str:
    """Constrói destino seguro em `public_url`, bloqueando open redirect (`//evil.com`, `\\`, CRLF)."""
    pub = urlsplit(public_url)
    path = raw_path if isinstance(raw_path, str) else "/"
    if (
        not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
    ):
        return public_url + "/"
    p_check = urlsplit(path)
    if p_check.scheme or p_check.netloc:
        return public_url + "/"

    qs = raw_query.decode("latin-1", "ignore") if raw_query else ""
    if qs and (any(ord(c) < 32 or ord(c) == 127 for c in qs) or "\\" in qs):
        qs = ""
    destino = public_url + path + (f"?{qs}" if qs else "")
    dest_parsed = urlsplit(destino)
    if dest_parsed.scheme != pub.scheme or dest_parsed.netloc.lower() != pub.netloc.lower():
        return public_url + "/"
    return destino


def _stream_file_with_range(path: Path, mime_type: str, filename: str, *, as_attachment: bool) -> Response:
    size = path.stat().st_size
    range_header = request.headers.get("Range")
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": mime_type,
    }
    if as_attachment:
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename or path.name)
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'

    start = 0
    end = size - 1
    status = 200

    if range_header:
        match = RANGE_RE.fullmatch(range_header.strip())
        if not match or size == 0:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
        start_s, end_s = match.groups()
        if not start_s and not end_s:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
        if start_s == "":
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return Response(status=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
            start = max(0, size - suffix_len)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
            if start >= size or end < start:
                return Response(status=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
            end = min(end, size - 1)
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = max(0, end - start + 1) if size > 0 else 0
    headers["Content-Length"] = str(length)

    if request.method == "HEAD":
        return Response(b"", status=status, headers=headers)

    def _generate():
        remaining = length
        with path.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                chunk = handle.read(min(128 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return Response(_generate(), status=status, headers=headers)


def create_app(
    cfg: AppConfig | None = None,
    *,
    clock: Callable[[], float] = time.time,
    oauth_service=None,
    publicador: PublicadorSocial | None = None,
    meta_client: MetaInstagramClient | None = None,
    conector_transport: ConectorTransportFn | None = None,
    meta_ads_api_factory: Callable[..., Any] | None = None,
    meta_ads_transport: Any = None,
    google_ads_factory: Callable[[dict[str, Any], str], Any] | None = None,
    tiktok_ads_factory: Callable[[dict[str, Any], str], Any] | None = None,
) -> Flask:
    config = cfg or load_config()
    config.ensure_dirs()
    init_db(config.db_path)

    templates_dir = Path(__file__).resolve().parent / "templates"
    app = Flask(__name__, template_folder=str(templates_dir), static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024
    app.extensions["social_config"] = config

    def _navegador_com_sessao(metodo: str, _caminho: str, cabecalhos: dict[str, str], _tamanho: int | None) -> str | None:
        token = parse_cookie(cabecalhos.get("cookie", "")).get(config.cookie_name, "")
        return "pessoa" if metodo == "POST" and sessao_viva(config, token, clock=clock) else None

    # Quem pode mandar arquivo acima de 1 MiB. app/asgi.py pergunta antes de ler o corpo.
    app.extensions["envio_autorizado"] = [_navegador_com_sessao]

    def _registrar_erro(exc_info) -> None:
        # O caminho pode levar o token de um link; no registro vai só o desenho da rota.
        app.logger.error("Erro em %s [%s]", request.url_rule or "rota desconhecida", request.method, exc_info=exc_info)

    app.log_exception = _registrar_erro
    app.config["PROXIES_CONFIAVEIS"] = tuple(ipaddress.ip_network(r) for r in config.proxies_confiaveis)
    app.jinja_env.filters["label_modo"] = label_modo
    app.jinja_env.filters["label_papel"] = label_papel
    app.jinja_env.filters["label_intencao"] = label_intencao
    app.jinja_env.filters["label_detalhe_ordem"] = label_detalhe_ordem
    app.jinja_env.filters["label_rede"] = label_rede
    app.jinja_env.filters["label_formato"] = label_formato
    app.jinja_env.filters["fmt_data_br"] = fmt_data_br
    def fuso_painel() -> str:
        """Relógio das telas que juntam marcas: o da marca principal ou o único que elas usam."""
        if "fuso_painel" not in g:
            sessao = g.get("sessao")
            marcas = listar_marcas_usuario(config.db_path, sessao.usuario_id) if sessao else []
            principal = {m["fuso_horario"] for m in marcas if m["slug"] == config.marca_central}
            fusos = principal or {m["fuso_horario"] for m in marcas}
            g.fuso_painel = fusos.pop() if len(fusos) == 1 else "America/Sao_Paulo"
        return g.fuso_painel

    app.jinja_env.globals["fuso_painel"] = fuso_painel
    app.jinja_env.filters["fmt_datahora"] = lambda valor, fuso=None: fmt_datahora(valor, fuso or fuso_painel())
    app.jinja_env.filters["fmt_data_curta_pt"] = fmt_data_curta_pt
    app.jinja_env.filters["em_palavras"] = em_palavras
    app.jinja_env.filters["label_evento"] = label_evento
    app.jinja_env.filters["fmt_dia_hora"] = fmt_dia_hora
    # Quem só vê não tem ok para dar.
    app.jinja_env.filters["para_quem_ve"] = lambda rotulo: traduzir(
        rotulo if g.get("sessao") and g.sessao.pode_decidir else str(rotulo).replace(ESPERANDO_OK, "Esperando o ok")
    )
    app.jinja_env.filters["traduzir"] = traduzir
    app.jinja_env.filters["nome_da_variante"] = nome_da_variante
    app.jinja_env.filters["fmt_local"] = lambda valor: traduzir(idioma.datas(valor))
    app.jinja_env.globals.update(
        tr=tr, tr_html=idioma.tr_html, IDIOMAS=idioma.IDIOMAS, lista=idioma.lista, idioma_atual=idioma.atual, CODIGO_HTML=idioma.CODIGO_HTML,
    )
    app.jinja_env.filters["label_fuso"] = label_fuso
    app.jinja_env.filters["titulo_lote_limpo"] = titulo_lote_limpo
    app.jinja_env.filters["rede_slug_canonico"] = rede_slug_canonico
    app.jinja_env.filters["fmt_duracao"] = fmt_duracao
    app.jinja_env.filters["fmt_moeda_brl"] = fmt_moeda_brl
    app.jinja_env.filters["fmt_pct"] = fmt_pct
    app.jinja_env.filters["fmt_delta_sinal"] = fmt_delta_sinal
    app.jinja_env.filters["fmt_num_limpo"] = fmt_num_limpo
    app.jinja_env.globals["titulo_peca_limpo"] = titulo_peca_limpo
    app.jinja_env.globals["resumo_lote_limpo"] = resumo_lote_limpo
    app.jinja_env.globals["conta_label_limpo"] = conta_label_limpo
    app.jinja_env.globals["plural"] = plural
    app.jinja_env.globals["titulo_lote_limpo"] = titulo_lote_limpo
    app.jinja_env.globals["resumo_lote_editorial"] = resumo_lote_editorial
    app.jinja_env.globals["fmt_data_curta_pt"] = fmt_data_curta_pt
    app.jinja_env.globals["label_fuso"] = label_fuso
    app.jinja_env.globals["tem_alerta_direitos"] = tem_alerta_direitos
    app.jinja_env.globals["redes_sem_rotulo_de_ia"] = redes_sem_rotulo_de_ia
    css_hash, studio_css_raw, studio_css_gz = _compilar_studio_css(templates_dir)
    studio_css_path = f"/static/studio.{css_hash}.css"
    app.jinja_env.globals["rede_slug_canonico"] = rede_slug_canonico
    app.jinja_env.globals["public_url"] = config.public_url
    app.jinja_env.globals["studio_css_url"] = studio_css_path
    _shell_cache: dict[tuple[Any, ...], dict[str, Any]] = {}

    @app.context_processor
    def _shell_ctx():
        sessao = getattr(g, "sessao", None)
        if not sessao or request.path.startswith("/api/") or request.path.startswith("/static/"):
            return {"shell": None}
        if not sessao.marca_ids:
            return {
                "shell": {
                    "lotes_pendentes": 0,
                    "lotes_total": 0,
                    "lotes_aprovados": 0,
                    "lotes_ajustes": 0,
                    "contas_ativas": 0,
                    "ordens_atrasadas": 0,
                    "ordens_abertas": 0,
                    "alertas_trafego": 0,
                    "marcas_shell": [],
                    "proximo_lote_id": None,
                }
            }
        hoje_ref = _hoje_local_date(clock)
        cache_key = (
            get_db_state_signature(config.db_path),
            int(sessao.usuario_id),
            sessao.marca_ids,
            hoje_ref.isoformat(),
        )
        cached_val = _shell_cache.get(cache_key)
        if cached_val is not None:
            return {"shell": cached_val}

        placeholders = ",".join("?" for _ in sessao.marca_ids)
        params = list(sessao.marca_ids)
        with connect(config.db_path) as conn:
            marcas_shell = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT m.*
                      FROM marcas m
                      JOIN usuario_marcas um ON um.marca_id = m.id
                     WHERE um.usuario_id = ? AND m.ativa = 1
                     ORDER BY m.nome COLLATE NOCASE, m.id
                    """,
                    (sessao.usuario_id,),
                ).fetchall()
            ]
            lote_rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT l.id, l.codigo, l.semana, l.atualizado_em,
                           CASE WHEN r.status = 'aguardando_decisao' AND EXISTS (SELECT 1 FROM lote_pecas p WHERE p.revisao_id = r.id)
                                 AND NOT EXISTS (SELECT 1 FROM lote_pecas p WHERE p.revisao_id = r.id
                                                    AND NOT EXISTS (SELECT 1 FROM aprovacoes_peca a WHERE a.peca_id = p.id))
                                THEN 'aprovado' ELSE r.status END AS revisao_status
                      FROM lotes l
                      JOIN marcas m ON m.id = l.marca_id
                      JOIN lote_revisoes r ON r.id = l.revisao_atual_id
                     WHERE l.marca_id IN ({placeholders}) AND m.ativa = 1
                    """,
                    params,
                ).fetchall()
            ]
            contadores = conn.execute(
                f"""
                SELECT
                    (SELECT COUNT(*) FROM contas_sociais c JOIN marcas m ON m.id = c.marca_id
                      WHERE c.marca_id IN ({placeholders}) AND m.ativa = 1 AND c.ativa = 1 AND c.desconectada = 0) AS contas_ativas,
                    (SELECT COUNT(*) FROM ordens_envio o JOIN marcas m ON m.id = o.marca_id JOIN lotes l ON l.id = o.lote_id
                      WHERE o.marca_id IN ({placeholders}) AND m.ativa = 1 AND (
                        o.status IN ('atrasado_decisao', 'falhou')
                        OR (o.status = 'bloqueada' AND o.revisao_id = l.revisao_atual_id
                            AND o.detalhe NOT IN {OK_RETIRADO!r}))) AS ordens_atrasadas,
                    (SELECT COUNT(*) FROM ordens_envio o JOIN marcas m ON m.id = o.marca_id
                      WHERE o.marca_id IN ({placeholders}) AND m.ativa = 1
                        AND o.status IN ('intencao', 'reservada', 'aceita', 'atrasado_decisao', 'incerta')) AS ordens_abertas
                """,
                params * 3,
            ).fetchone()

        lotes_ord = _ordenar_lotes_editorial(lote_rows, hoje_ref)
        lotes_pendentes = sum(1 for l in lotes_ord if l["revisao_status"] == "aguardando_decisao")
        lotes_aprovados = sum(1 for l in lotes_ord if l["revisao_status"] in ("aprovado", "aprovado_para_publicar"))
        lotes_ajustes = sum(1 for l in lotes_ord if l["revisao_status"] == "ajuste_solicitado")
        prox = next((int(l["id"]) for l in lotes_ord if l["revisao_status"] == "aguardando_decisao"), None)
        shell_payload = {
            "lotes_pendentes": lotes_pendentes,
            "lotes_total": len(lotes_ord),
            "lotes_aprovados": lotes_aprovados,
            "lotes_ajustes": lotes_ajustes,
            "contas_ativas": int(contadores["contas_ativas"] or 0),
            "ordens_atrasadas": int(contadores["ordens_atrasadas"] or 0),
            "ordens_abertas": int(contadores["ordens_abertas"] or 0),
            "alertas_trafego": contar_alertas_trafego_usuario(config.db_path, sessao, clock=clock),
            "marcas_shell": marcas_shell,
            "proximo_lote_id": prox,
            "avisos_conexao": avisos_instagram(config, sessao.marca_ids, clock=clock) if sessao.pode_gerir_redes else [],
        }
        if len(_shell_cache) >= 64:
            _shell_cache.clear()
        _shell_cache[cache_key] = shell_payload
        return {"shell": shell_payload}

    def _get_oauth():
        if oauth_service is not None:
            return oauth_service
        if "social_oauth" not in app.extensions:
            app.extensions["social_oauth"] = SocialOAuth(
                db=config.state_dir / "oauth-social.sqlite",
                key_path=config.postiz_key_path,
                base=config.postiz_url,
                public_url=config.public_url,
                clock=clock,
            )
        return app.extensions["social_oauth"]

    def _get_meta_client() -> MetaInstagramClient:
        if meta_client is not None:
            return meta_client
        if "social_meta_client" not in app.extensions:
            app.extensions["social_meta_client"] = MetaInstagramClient(clock=clock)
        return app.extensions["social_meta_client"]

    def _get_publicador() -> PublicadorSocial:
        if publicador is not None:
            return publicador
        if "social_publicador_v2" not in app.extensions:
            app.extensions["social_publicador_v2"] = RoteadorPublicador(
                postiz=publicador_postiz(config),
                meta_ig=MetaInstagramPublicador(
                    config,
                    client=_get_meta_client(),
                    clock=clock,
                ),
            )
        return app.extensions["social_publicador_v2"]

    cookie_aparelho = config.cookie_name + "_aparelho"
    cookie_idioma = config.cookie_name + "_idioma"

    def _usar_idioma(da_pessoa: str = "") -> None:
        """A escolha da pessoa vem primeiro; depois a deste navegador, o padrão da casa e o Accept-Language.

        No link de opinião quem lê é de fora: o navegador dela diz mais do que o padrão da casa.
        """
        do_navegador = idioma.do_navegador(request.headers.get("Accept-Language"))
        padroes = (do_navegador, config.idioma) if request.path.startswith("/revisao/") else (config.idioma, do_navegador)
        idioma.usar(idioma.escolher(da_pessoa, request.cookies.get(cookie_idioma), *padroes))

    def volta_do_idioma() -> str:
        """Para onde o botão de idioma volta: a tela de agora, com os filtros dela. O resto do endereço não entra na página."""
        if request.method != "GET":
            return "/"
        filtros = {
            k: v for k, v in request.args.items()
            if (k in FILTROS_DE_TELA and re.fullmatch(r"[\w .:-]{0,120}", v)) or (k == "proximo" and v != "/" and _safe_next_path(v) == v)
        }
        return _safe_next_path(request.path + (f"?{urlencode(filtros)}" if filtros else ""))

    app.jinja_env.globals["volta_do_idioma"] = volta_do_idioma

    def idioma_do_pedido(cabecalhos: dict[str, str]) -> str:
        """O idioma da resposta que app/asgi.py dá sozinho, antes de o painel saber quem pede."""
        return idioma.escolher(
            parse_cookie(cabecalhos.get("cookie", "")).get(cookie_idioma), config.idioma,
            idioma.do_navegador(cabecalhos.get("accept-language")),
        )

    app.extensions["idioma_do_pedido"] = idioma_do_pedido

    @app.teardown_request
    def _idioma_padrao(_erro=None) -> None:
        idioma.usar(None)

    def _set_cookie(resp: Response, token: str) -> None:
        g.cookie_definido = True
        resp.set_cookie(
            config.cookie_name,
            token,
            max_age=config.session_ttl_seconds,
            secure=config.cookie_secure,
            httponly=True,
            samesite="Strict",
            path="/",
        )

    def _clear_cookie(resp: Response) -> None:
        g.cookie_definido = True
        resp.delete_cookie(
            config.cookie_name,
            path="/",
            secure=config.cookie_secure,
            httponly=True,
            samesite="Strict",
        )

    def _set_ig_oauth_bind_cookie(resp: Response, nonce: str) -> None:
        resp.set_cookie(
            IG_UNIFIED_BIND_COOKIE,
            nonce,
            max_age=IG_UNIFIED_STATE_TTL,
            secure=config.cookie_secure,
            httponly=True,
            samesite="Lax",
            path=IG_UNIFIED_CALLBACK_PATH,
        )

    def _clear_ig_oauth_bind_cookie(resp: Response) -> None:
        resp.delete_cookie(
            IG_UNIFIED_BIND_COOKIE,
            path=IG_UNIFIED_CALLBACK_PATH,
            secure=config.cookie_secure,
            httponly=True,
            samesite="Lax",
        )

    def _postiz_oauth_binding(provedor: str, state: str) -> str:
        key = bytes.fromhex(config.load_secrets()["session_hmac"])
        return hmac.new(key, f"oauth-postiz-browser:{provedor}:{state}".encode(), "sha256").hexdigest()

    def _postiz_oauth_cookie_name(provedor: str, state: str) -> str:
        if provedor == TIKTOK_OAUTH_PROVIDER:
            return TIKTOK_BIND_COOKIE_PREFIX + hashlib.sha256(state.encode()).hexdigest()[:24]
        return POSTIZ_BIND_COOKIE_PREFIX + hashlib.sha256(f"{provedor}:{state}".encode()).hexdigest()[:24]

    def _postiz_oauth_csrf(provedor: str, state: str) -> str:
        if provedor not in PROVIDERS or not estado_postiz_valido(provedor, state):
            return ""
        binding = request.cookies.get(_postiz_oauth_cookie_name(provedor, state), "")
        if not binding or not hmac.compare_digest(binding.encode(), _postiz_oauth_binding(provedor, state).encode()):
            return ""
        return hashlib.sha256(f"oauth-postiz-confirm:{binding}".encode()).hexdigest()

    def _host_permitido_para_saude() -> bool:
        req_host = (request.host or "").lower()
        if req_host == config.host.lower():
            return True
        try:
            req_hostname = (urlsplit("http://" + req_host).hostname or "").lower()
        except ValueError:
            return False
        return req_hostname in LOOPBACK_HOSTS

    @app.before_request
    def _security_gate():
        g.sessao = None
        _usar_idioma()
        # Chave de agente fora da porta dela é 403 em qualquer método, endereço e nome de máquina. Só ler /saude é de todos.
        if chave_fora_da_porta() and not (request.path == "/saude" and request.method in ("GET", "HEAD")):
            return app.extensions["porta_agente"]()
        req_host = (request.host or "").strip().lower()
        try:
            parsed_req_host = urlsplit("http://" + req_host)
        except ValueError:
            abort(404)
        req_hostname = (
            (parsed_req_host.hostname or "").lower()
            if (parsed_req_host.username is None and parsed_req_host.password is None)
            else ""
        )
        if config.redirect_hosts and req_hostname and (
            req_host in config.redirect_hosts or req_hostname in config.redirect_hosts
        ):
            # Redireciona endereço antigo ou alternativo sem ler/emitir cookie ou abrir sessão
            raw_uri = request.environ.get("RAW_URI") or request.environ.get("REQUEST_URI") or ""
            raw_path = raw_uri.split("?", 1)[0] if raw_uri else (request.path or "/")
            destino = _construir_url_redirect_segura(config.public_url, raw_path, request.query_string)
            code = 301 if request.method in ("GET", "HEAD") else 308
            resp = redirect(destino, code)
            resp.headers["Referrer-Policy"] = "no-referrer"
            return resp

        if request.method not in ("GET", "HEAD", "POST"):
            abort(405)

        if request.path == "/saude" and request.method in ("GET", "HEAD"):
            if not _host_permitido_para_saude():
                abort(404)
            return None

        if req_host != config.host.lower():
            abort(404)

        is_https = request.is_secure or (_from_trusted_proxy() and request.headers.get("X-Forwarded-Proto") == "https")
        if config.require_https and not is_https:
            return redirect(config.public_url + request.path, 308)

        # A porta do agente é decidida aqui, antes de rota pública, Origin e sessão.
        if eh_da_porta():
            return app.extensions["porta_agente"]()

        # Rotas públicas institucionais e webhooks Meta (server-to-server)
        if request.path in ("/privacidade", "/termos") and request.method in ("GET", "HEAD"):
            return None
        if request.path.startswith("/static/") and request.method in ("GET", "HEAD"):
            return None
        if request.path.startswith("/ir/") and len(request.path) > 4 and request.method in ("GET", "HEAD"):
            return None
        if request.path in ("/meta/desautorizar", "/meta/exclusao-dados") and request.method == "POST":
            return None
        if request.path.startswith("/meta/exclusao-dados/") and request.method in ("GET", "HEAD"):
            return None
        if TIKTOK_SIG_RE.fullmatch(request.path) and request.method in ("GET", "HEAD"):
            return None
        if request.path in ("/midia-pub", "/midia-pub/"):
            abort(404)
        if request.path.startswith("/midia-pub/") and request.method in ("GET", "HEAD"):
            return None

        # Valida Origin em todo POST vindo do navegador
        if request.method == "POST":
            origin = request.headers.get("Origin")
            if origin != config.public_url:
                abort(403)

        if request.path.startswith("/revisao/") and len(request.path) > 10:
            return None

        token_sessao = request.cookies.get(config.cookie_name, "")
        if token_sessao:
            g.sessao = validar_sessao(
                config,
                token_sessao,
                ip=_client_ip(),
                user_agent=request.headers.get("User-Agent", ""),
                clock=clock,
            )

        if g.sessao:
            _usar_idioma(g.sessao.idioma)

        if request.path == "/entrar":
            return None
        # Página pública não conhece a sessão: sem o token do formulário, a troca só vale para este navegador.
        if request.path == "/idioma" and request.method == "POST" and not (g.sessao and "csrf_token" in request.form):
            g.sessao = None
            return None

        from app import ads_canais_oauth as consent_ads
        tik_gestao = (request.path.rstrip("/") == TIKTOK_CALLBACK_PATH.rstrip("/") and (request.args.get("state") or "").startswith("adc1t_"))
        if request.method in ("GET", "HEAD") and not tik_gestao and request.path in (
            IG_UNIFIED_CALLBACK_PATH,
            IG_UNIFIED_CALLBACK_PATH + "/",
            TIKTOK_CALLBACK_PATH,
            TIKTOK_CALLBACK_PATH.rstrip("/"),
        ):
            return None

        if request.method in ("GET", "HEAD") and request.endpoint == "retorno_oauth":
            return None  # A chegada cross-site só renderiza a confirmação, nunca consome state.

        if not g.sessao:
            if (tik_gestao or
                (request.path == GOOGLE_OAUTH_CALLBACK_PATH and (request.args.get("state") or "").startswith("adc1g_"))):
                # No retorno cross-site legítimo o cookie principal SameSite=Strict pode
                # não acompanhar a primeira navegação. Uma confirmação iniciada neste
                # próprio documento volta a enviá-lo; não criamos sessão alternativa.
                from app.ads_canais_oauth import COOKIE as cookie_ads
                tk = tik_gestao
                nonce = request.cookies.get(cookie_ads + ("_tiktok" if tk else "_google"), "")
                if (request.method == "GET" and not request.args.get("retorno_local") and
                    re.fullmatch(r"[A-Za-z0-9_-]{32,128}", nonce) and
                    len(request.args.getlist("state")) == 1 and
                    re.fullmatch(r"adc1[gt]_[A-Za-z0-9_-]{20,128}", request.args.get("state",""))):
                    chave = "auth_code" if tk else "code"
                    campos = {k:request.args[k] for k in ("state",chave,"error") if k in request.args}
                    if all(len(request.args.getlist(k))==1 and len(v)<=4096 for k,v in campos.items()):
                        prov_ads = "tiktok_ads" if tk else "google_ads"
                        campos["csrf_token"] = consent_ads.confirmar_csrf(prov_ads,nonce,campos["state"])
                        resp = Response(render_template("ads_retomar_consentimento.html",destino=consent_ads.confirmar_caminho(prov_ads),campos=campos),status=200)
                        resp.headers["Cache-Control"]="no-store";resp.headers["Referrer-Policy"]="origin"
                        return resp
                # Jamais copiar o código para o parâmetro "próximo" do login.
                r = Response(tr("Sessão do Social expirada. Entre e reinicie a conexão."), status=403)
                r.headers["Cache-Control"] = "no-store"
                r.headers["Referrer-Policy"] = "no-referrer"
                return r
            if request.path.startswith("/api/"):
                return jsonify({"error": "nao_autenticado"}), 401
            if request.method == "POST":
                abort(403)
            if request.path == GOOGLE_OAUTH_CALLBACK_PATH:
                # Vindo do Google, o cookie SameSite=Strict não acompanha. Um clique nesta página já o traz de volta.
                if request.args.get("retorno_local"):
                    r = Response(tr("Sessão do Social expirada. Entre e reinicie a conexão."), status=403)
                else:
                    campos = {k: _uma(request.args, k)[:4096] for k in ("state", "code", "error") if k in request.args}
                    r = Response(render_template("google_retomar.html", destino=request.path, campos=campos))
                r.headers["Cache-Control"] = "no-store"
                r.headers["Referrer-Policy"] = "no-referrer"
                return r
            proximo = _safe_next_path(request.full_path.rstrip("?"))
            destino = "/entrar" if proximo == "/" else "/entrar?" + urlencode({"proximo": proximo})
            return redirect(destino, 303)

        # Defense-in-depth CSRF para todo POST autenticado
        if request.method == "POST":
            csrf_enviado = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            csrf_esperado = g.sessao.csrf_token
            if request.endpoint in ("confirmar_oauth_tiktok", "confirmar_oauth_postiz"):
                p = TIKTOK_OAUTH_PROVIDER if request.endpoint == "confirmar_oauth_tiktok" else request.view_args["p"]
                estado = _uma(request.form, "oauth_token" if p == "x" else "state")
                csrf_esperado = _postiz_oauth_csrf(p, estado)
            if request.endpoint in ("confirmar_ads_google_samesite","confirmar_ads_tiktok_samesite"):
                rede = "google" if request.endpoint=="confirmar_ads_google_samesite" else "tiktok"
                csrf_esperado = consent_ads.confirmar_csrf(rede+"_ads",request.cookies.get(consent_ads.COOKIE+"_"+rede,""),_uma(request.form,"state"))
            if not csrf_esperado or not hmac.compare_digest(csrf_enviado.encode(), csrf_esperado.encode()):
                abort(403)

    @app.after_request
    def _security_headers(resp: Response) -> Response:
        sessao = getattr(g, "sessao", None)
        # Entrar, sair e trocar a senha já decidiram o cookie desta resposta.
        if sessao is not None and sessao.novo_cookie_token and not getattr(g, "cookie_definido", False):
            _set_cookie(resp, sessao.novo_cookie_token)

        eh_static_imutavel = request.path == studio_css_path and resp.status_code in (200, 304)
        if eh_static_imutavel:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            resp.headers["Cache-Control"] = "private, no-store, max-age=0"
            resp.headers["Cloudflare-CDN-Cache-Control"] = "no-store"

        # Compressão automática HTTP gzip para HTML/JSON/texto >= 512B quando suportada pelo cliente
        if (
            not resp.direct_passthrough
            and resp.status_code not in (204, 304)
            and "Content-Encoding" not in resp.headers
            and (resp.mimetype or "") in ("text/html", "application/json", "text/plain", "text/css")
        ):
            resp.vary.add("Accept-Encoding")
            ae = (request.headers.get("Accept-Encoding") or "").lower()
            if "gzip" in ae and request.method != "HEAD":
                corpo = resp.get_data()
                if len(corpo) >= 512:
                    gz = gzip.compress(corpo, compresslevel=5)
                    if len(gz) < len(corpo):
                        resp.set_data(gz)
                        resp.headers["Content-Encoding"] = "gzip"
                        resp.headers["Content-Length"] = str(len(gz))
        resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        if "Referrer-Policy" not in resp.headers:
            resp.headers["Referrer-Policy"] = (
                "no-referrer"
                if (
                    request.path.startswith("/integrations/social/")
                    or request.path.startswith(GOOGLE_OAUTH_CALLBACK_PATH)
                )
                else "same-origin"
            )
        form_action = (
            "form-action 'self' https://accounts.google.com"
            if request.path in ("/trafego", "/conectores/oauth/google/iniciar")
            else "form-action 'self'"
        )
        resp.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src 'none'; object-src 'none'; base-uri 'none'; "
            f"frame-ancestors 'none'; {form_action}; img-src 'self' data:; media-src 'self'; "
            f"style-src 'self' 'unsafe-inline'"
        )
        if not config.acesso_local:
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        return resp

    # --- Rotas públicas obrigatórias ---

    @app.get("/static/studio.<hash_req>.css")
    def static_studio_css(hash_req: str):
        if hash_req != css_hash:
            abort(404)
        etag_val = f'"{css_hash}"'
        inm = request.headers.get("If-None-Match") or ""
        if etag_val in inm or css_hash in inm:
            r304 = Response(status=304)
            r304.headers["ETag"] = etag_val
            return r304
        ae = (request.headers.get("Accept-Encoding") or "").lower()
        if "gzip" in ae and request.method != "HEAD":
            resp = Response(studio_css_gz, status=200, mimetype="text/css; charset=utf-8")
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers["Content-Length"] = str(len(studio_css_gz))
        else:
            resp = Response(studio_css_raw, status=200, mimetype="text/css; charset=utf-8")
            resp.headers["Content-Length"] = str(len(studio_css_raw))
        resp.headers["ETag"] = etag_val
        resp.vary.add("Accept-Encoding")
        return resp

    @app.get("/saude")
    def saude():
        db_ok = db_health_check(config.db_path)
        payload = {
            "ok": db_ok,
            "service": APP_NAME,
            "version": APP_VERSION,
            "db_ok": db_ok,
            "time": utc_now_iso(),
        }
        return jsonify(payload), (200 if db_ok else 503)

    def responsavel_visivel() -> str:
        # Só o texto de fábrica se traduz; o nome que a pessoa escreveu fica como está.
        return tr(RESPONSAVEL_PADRAO) if config.responsavel == RESPONSAVEL_PADRAO else config.responsavel

    @app.get("/privacidade")
    def privacidade():
        return render_template("privacidade.html", public_url=config.public_url, responsavel_visivel=responsavel_visivel())

    @app.get("/termos")
    def termos():
        return render_template("termos.html", public_url=config.public_url, responsavel_visivel=responsavel_visivel())

    def _processar_meta_webhook(tipo: str):
        secrets_list = config.resolve_meta_app_secrets()
        if not secrets_list:
            return jsonify({"error": "meta_webhook_nao_configurado"}), 503
        signed_req = ""
        if request.is_json:
            body = request.get_json(silent=True) or {}
            if isinstance(body, dict):
                signed_req = body.get("signed_request", "")
        else:
            signed_req = _uma(request.form, "signed_request")
        payload = None
        last_status = 403
        for sec in secrets_list:
            cand_payload, cand_status = _validar_meta_signed_request(signed_req, sec)
            if cand_status == 200 and cand_payload is not None:
                payload = cand_payload
                last_status = 200
                break
            if cand_status == 400:
                last_status = 400
                break
            last_status = cand_status
        if last_status != 200 or payload is None:
            return jsonify({"error": "signed_request_invalido"}), last_status
        code = secrets.token_hex(12)
        meta_uid = str(payload.get("user_id") or "")[:128]
        with connect(config.db_path) as conn:
            conn.execute(
                """
                INSERT INTO meta_callbacks (tipo, confirmation_code, meta_user_id, recebido_em, status)
                VALUES (?, ?, ?, ?, 'registrado')
                """,
                (tipo, code, meta_uid, utc_now_iso()),
            )
        return jsonify(
            {
                "url": f"{config.public_url}/meta/exclusao-dados/{code}",
                "confirmation_code": code,
            }
        )

    @app.post("/meta/desautorizar")
    def meta_desautorizar():
        return _processar_meta_webhook("desautorizar")

    @app.post("/meta/exclusao-dados")
    def meta_exclusao_dados():
        return _processar_meta_webhook("exclusao_dados")

    @app.get("/meta/exclusao-dados/<codigo>")
    def meta_status_exclusao(codigo: str):
        if not META_CODE_RE.fullmatch(codigo):
            abort(404)
        with connect(config.db_path) as conn:
            row = conn.execute(
                "SELECT tipo, confirmation_code, recebido_em, status FROM meta_callbacks WHERE confirmation_code = ?",
                (codigo,),
            ).fetchone()
        if not row:
            abort(404)
        return jsonify(dict(row))

    # --- Autenticação individual ---

    @app.route("/entrar", methods=["GET", "POST"])
    def entrar():
        proximo = _safe_next_path(request.args.get("proximo") or request.form.get("proximo"))
        if request.method == "GET":
            if g.sessao:
                return redirect(proximo, 303)
            return render_template("entrar.html", proximo=proximo, error=None)
        if request.mimetype != "application/x-www-form-urlencoded":
            abort(415)
        username = _uma(request.form, "usuario").strip()
        senha = _uma(request.form, "senha")
        endereco, compartilhado = _origem_do_pedido()
        try:
            token, sessao_nova = autenticar_usuario(
                config,
                username=username,
                senha=senha,
                ip=endereco,
                ip_compartilhado=compartilhado,
                aparelho=request.cookies.get(cookie_aparelho),
                user_agent=request.headers.get("User-Agent", ""),
                token_anterior=request.cookies.get(config.cookie_name),
                clock=clock,
            )
        except LoginBloqueado as err:
            return render_template("entrar.html", proximo=proximo, usuario=username, error=str(err)), 429
        except AuthErro as err:
            return render_template("entrar.html", proximo=proximo, usuario=username, error=str(err)), 401

        resp = redirect(proximo, 303)
        _set_cookie(resp, token)
        # Não abre nada: só dá a este navegador uma contagem própria de tentativas de senha.
        resp.set_cookie(
            cookie_aparelho,
            emitir_aparelho(config, sessao_nova.usuario_id, clock=clock),
            max_age=APARELHO_TTL_SEGUNDOS,
            secure=config.cookie_secure,
            httponly=True,
            samesite="Strict",
            path="/",
        )
        return resp

    @app.post("/sair")
    def sair():
        tok = request.cookies.get(config.cookie_name, "")
        if tok:
            encerrar_sessao(config, tok, ip=_client_ip(), clock=clock)
        resp = redirect("/entrar", 303)
        _clear_cookie(resp)
        return resp

    @app.post("/idioma")
    def trocar_idioma():
        escolhido = idioma.valido(_uma(request.form, "idioma")) or abort(400)
        if g.sessao:
            guardar_idioma(config.db_path, g.sessao, escolhido)
        resp = redirect(_safe_next_path(_uma(request.form, "proximo")), 303)
        resp.set_cookie(
            cookie_idioma, escolhido, max_age=365 * 86400, secure=config.cookie_secure, httponly=True, samesite="Lax", path="/",
        )
        return resp

    # --- Painel de marcas e lotes ---

    @app.get("/")
    def painel_inicio():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = (request.args.get("marca") or "").strip() or None
        if filtro_marca and not any(m["slug"] == filtro_marca for m in marcas):
            abort(404)
        lotes_raw = listar_lotes_usuario(config, g.sessao, marca_slug=filtro_marca)
        lotes = _enriquecer_lotes_midia(
            config.db_path,
            _ordenar_lotes_editorial(lotes_raw, _hoje_local_date(clock)),
            dt.datetime.fromtimestamp(clock(), timezone.utc),
        )
        return render_template(
            "painel.html",
            sessao=g.sessao,
            marcas=marcas,
            marca_ativa=filtro_marca,
            lotes=lotes,
            status_labels=STATUS_LABELS,
            aviso=AVISOS_PAINEL.get(request.args.get("aviso")),
            pendencias=listar_pendencias(config, g.sessao, marca_slug=filtro_marca, clock=clock),
        )

    @app.get("/marcas/<slug>")
    def marca_detalhe(slug: str):
        marca = obter_marca_por_slug(config.db_path, slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        lotes_raw = listar_lotes_usuario(config, g.sessao, marca_slug=marca["slug"])
        lotes = _enriquecer_lotes_midia(
            config.db_path,
            _ordenar_lotes_editorial(lotes_raw, _hoje_local_date(clock, marca["fuso_horario"])),
            dt.datetime.fromtimestamp(clock(), timezone.utc),
        )
        return render_template(
            "painel.html",
            sessao=g.sessao,
            marcas=marcas,
            marca_ativa=marca["slug"],
            marca_obj=marca,
            lotes=lotes,
            status_labels=STATUS_LABELS,
            aviso=MENSAGENS_LOTE.get(request.args.get("aviso")),
            pendencias=listar_pendencias(config, g.sessao, marca_slug=marca["slug"], clock=clock),
        )

    @app.post("/marcas/<slug>/importar")
    def marca_importar_lote(slug: str):
        if not g.sessao.pode_importar:
            abort(403)
        marca = obter_marca_por_slug(config.db_path, slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        arq = request.files.get("pacote")
        if request.mimetype != "multipart/form-data" or not arq:
            return render_template("erro.html", message="Escolha um pacote .zip."), 400
        try:
            resultado = importar_lote_zip(config, arq.read(), marca_slug=marca["slug"])
        except LoteErro as err:
            return render_template("erro.html", message=str(err)), 400
        aviso = "idempotente" if resultado["idempotente"] else "importado"
        return redirect(f"/lotes/{resultado['lote_id']}?aviso={aviso}", 303)

    @app.get("/lotes/<int:lote_id>")
    def lote_detalhe(lote_id: int):
        rev_param = request.args.get("revisao")
        revisao_id = int(rev_param) if eh_id(rev_param) else None
        detalhe = obter_detalhe_lote(config, g.sessao, lote_id, revisao_id=revisao_id)
        if not detalhe:
            abort(404)
        lotes_ord = _ordenar_lotes_editorial(
            listar_lotes_usuario(config, g.sessao),
            _hoje_local_date(clock, detalhe["lote"].get("marca_fuso") or "America/Sao_Paulo"),
        )
        idx_atual = next((i for i, l in enumerate(lotes_ord) if int(l["id"]) == lote_id), -1)
        lotes_nav = {
            "anterior": lotes_ord[idx_atual - 1] if idx_atual > 0 else None,
            "proximo": lotes_ord[idx_atual + 1] if (0 <= idx_atual < len(lotes_ord) - 1) else None,
            "posicao": idx_atual + 1 if idx_atual >= 0 else 1,
            "total": len(lotes_ord) or 1,
        }
        max_chars_por_rede: dict[str, int] = {}
        for r in listar_redes():
            mc = int(r.get("max_chars") or 2200)
            max_chars_por_rede[r["slug"]] = mc
            max_chars_por_rede[r["nome"].lower()] = mc
        voltar_agenda = _safe_next_path(request.args.get("voltar_agenda"))
        rev_id = int(detalhe["revisao"]["id"])
        with connect(config.db_path) as conn:
            ordens = _ordens_resumo_lotes(conn, [rev_id]).get(rev_id, [])
        estado_exibido = _estado_exibido_lote(
            detalhe["revisao"]["status"], detalhe["pecas"], ordens,
            dt.datetime.fromtimestamp(clock(), timezone.utc),
        )
        if not detalhe["eh_revisao_atual"]:
            estado_exibido = {"status": "antiga", "rotulo": "Versão antiga", "aprovado": False}
        return render_template(
            "lote.html",
            estado_exibido=estado_exibido,
            sessao=g.sessao,
            detalhe=detalhe,
            voltar_agenda=voltar_agenda if urlsplit(voltar_agenda).path == url_for("agenda") else None,
            lotes_nav=lotes_nav,
            max_chars_por_rede=max_chars_por_rede,
            historia=historia_do_post(config.db_path, lote_id, rev_id),
            comentarios_link=listar_comentarios_revisao(config.db_path, rev_id),
            links_revisao=listar_links_revisao_lote(config, g.sessao, lote_id=lote_id, clock=clock),
            link_recem_criado=url_link_revisao(config, g.sessao, lote_id=lote_id, jti=request.args.get("link_revisao") or ""),
            aviso=MENSAGENS_LOTE.get(request.args.get("aviso")),
            erro=None,
        )

    @app.post("/lotes/<int:lote_id>/decisao")
    def lote_decisao(lote_id: int):
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        if not g.sessao.pode_decidir:
            abort(403)
        if "voltar_agenda" in request.form:
            # Formulários de Agenda ainda abertos da versão anterior não devem decidir o lote.
            return render_template("erro.html", message="Atualize a Agenda para aprovar só este post."), 409
        rev_raw = _uma(request.form, "revisao_id").strip()
        if not eh_id(rev_raw):
            return render_template("erro.html", message="Não achei esta versão."), 400
        acao = _uma(request.form, "acao").strip()
        comentario = _uma(request.form, "comentario")
        try:
            registrar_decisao(
                config,
                sessao=g.sessao,
                lote_id=lote_id,
                revisao_id=int(rev_raw),
                acao=acao,
                comentario=comentario,
            )
        except AcessoNegadoLoteErro:
            abort(404)
        except RevisaoDesatualizadaErro as err:
            return render_template("erro.html", message=str(err)), 409
        except LoteValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect(f"/lotes/{lote_id}?aviso={acao}", 303)

    @app.route(
        "/lotes/<int:lote_id>/revisoes/<int:revisao_id>/pecas/<codigo>/arquivos/<int:idx>",
        methods=["GET", "HEAD"],
    )
    def lote_arquivo(lote_id: int, revisao_id: int, codigo: str, idx: int):
        res = resolver_arquivo_peca(
            config,
            g.sessao,
            lote_id=lote_id,
            revisao_id=revisao_id,
            codigo_peca=codigo,
            arquivo_idx=idx,
        )
        if not res:
            abort(404)
        full_path, arq = res
        mime = str(arq.get("mime_type") or "").strip().lower()
        as_attachment = request.args.get("download") == "1"
        if mime not in ALLOWED_SERVE_MIMES:
            mime = "application/octet-stream"
            as_attachment = True
        return _stream_file_with_range(
            full_path,
            mime,
            arq.get("nome") or full_path.name,
            as_attachment=as_attachment,
        )

    @app.get("/lotes/<int:lote_id>/revisoes/<int:revisao_id>/pecas/<codigo>/legendas.srt")
    def lote_srt(lote_id: int, revisao_id: int, codigo: str):
        detalhe = obter_detalhe_lote(config, g.sessao, lote_id, revisao_id=revisao_id)
        if not detalhe:
            abort(404)
        peca = next((p for p in detalhe["pecas"] if p["codigo_peca"] == codigo), None)
        if not peca or not peca.get("srt"):
            abort(404)
        safe_code = re.sub(r"[^A-Za-z0-9._-]", "_", codigo)
        return Response(
            peca["srt"],
            content_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{safe_code}.srt"'},
        )

    # --- API JSON autenticada com escopo por marca ---

    @app.get("/api/lotes")
    def api_lotes():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        if filtro_marca and not any(m["slug"] == filtro_marca for m in marcas):
            return jsonify({"error": "marca_nao_encontrada"}), 404
        return jsonify({"lotes": listar_lotes_usuario(config, g.sessao, marca_slug=filtro_marca)})

    @app.get("/api/lotes/<int:lote_id>")
    def api_lote_detalhe(lote_id: int):
        detalhe = obter_detalhe_lote(config, g.sessao, lote_id)
        if not detalhe:
            return jsonify({"error": "lote_nao_encontrado"}), 404
        return jsonify(detalhe)

    # --- Mídia pública assinada ---

    @app.route("/midia-pub/<token>", methods=["GET", "HEAD"])
    def midia_publica_assinada(token: str):
        caminho = "/midia-pub/" + token
        raw = request.environ.get("RAW_URI") or request.environ.get("REQUEST_URI") or request.path
        if request.query_string or raw != caminho:
            abort(404)
        info = verificar_token_midia(config, token, ip=_client_ip(), clock=clock)
        if not info:
            abort(404)
        resp = _stream_file_with_range(
            info["path"],
            info["mime_type"],
            info["filename"],
            as_attachment=False,
        )
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # --- Agenda e APIs JSON com escopo estrito por marca ---

    def _catalogo_enriquecido() -> list[dict]:
        itens = []
        for rede in listar_redes():
            r = dict(rede)
            r["modo_efetivo"] = resolver_modo_efetivo(r, autorizar_gasto_x=config.autorizar_gasto_x)
            # Só o Instagram tem conector próprio; as outras dependem do Postiz e são experimentais.
            r["experimental"] = r["slug"] != "instagram"
            r["ligada"] = not r["experimental"] or (bool(r.get("provedor")) and config.postiz_configurado)
            r["callback_url"] = (
                config.public_url + r["callback_path"] if r.get("callback_path") else None
            )
            itens.append(r)
        return itens

    def _verificar_marca_filtro(marcas: list[dict]) -> str | None:
        filtro_marca = (request.args.get("marca") or "").strip() or None
        if filtro_marca and not any(m["slug"] == filtro_marca for m in marcas):
            return "__FORBIDDEN__"
        return filtro_marca

    @app.get("/agenda")
    def agenda():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            abort(404)
        filtro_rede_raw = (request.args.get("rede") or "").strip() or None
        filtro_rede = normalizar_slug_rede(filtro_rede_raw) if filtro_rede_raw else None
        if filtro_rede_raw and not filtro_rede:
            abort(404)
        dados_agenda = listar_agenda_usuario(
            config,
            g.sessao,
            marca_slug=filtro_marca,
            rede_slug=filtro_rede,
        )
        agora = datetime.fromtimestamp(clock(), timezone.utc)
        marca_contexto = next((m for m in marcas if m["slug"] == filtro_marca), None)
        if not marca_contexto and len(marcas) == 1:
            marca_contexto = marcas[0]
        fusos = {m["fuso_horario"] for m in marcas}
        um_fuso = marca_contexto["fuso_horario"] if marca_contexto else (fusos.pop() if len(fusos) == 1 else None)
        fuso = um_fuso or "America/Sao_Paulo"
        hoje = _hoje_local_date(clock, fuso)
        destinos = _destinos_agenda(
            config.db_path,
            g.sessao,
            ordens=dados_agenda["ordens"],
            marca_slug=filtro_marca,
            rede_slug=filtro_rede,
            agora=agora,
        )
        calendario = _montar_agenda(destinos, hoje=hoje, args=request.args)
        previa = _previa_agenda(config, g.sessao, calendario["cartao"], calendario["destino"], agora=agora)
        if previa:
            previa["modo"] = "perfil" if previa["permite_perfil"] and request.args.get("previa") == "perfil" else "peca"
            total = len(previa["peca"]["arquivos"])
            previa["slide"] = min(max(request.args.get("slide", 1, type=int), 1), total) if total else 0
            sequencia = previa["sequencia_stories"]
            previa["todos"] = bool(sequencia or total > 1) and request.args.get("slide") == "todos"
            if sequencia:
                previa["story_atual"] = sequencia.index(previa["peca"]) + 1

        parametros = {
            "marca": filtro_marca, "rede": filtro_rede,
            "visao": calendario["visao"], "dia": calendario["dia"].isoformat(),
        }

        def agenda_url(**alteracoes):
            return url_for("agenda", **(parametros | alteracoes))

        return render_template(
            "agenda.html",
            sessao=g.sessao,
            marcas=marcas,
            marca_ativa=filtro_marca,
            rede_ativa=filtro_rede,
            catalogo_redes=_catalogo_enriquecido(),
            agenda=dados_agenda,
            calendario=calendario,
            previa=previa,
            fuso_agenda=label_fuso(fuso) if um_fuso else "No horário de cada marca",
            agenda_url=agenda_url,
            aviso=MENSAGENS_PUBLICACAO.get(request.args.get("aviso")),
            aviso_peca=MENSAGENS_PECA_AGENDA.get(request.args.get("aviso")),
        )

    @app.post("/agenda/lotes/<int:lote_id>/revisoes/<int:revisao_id>/pecas/<int:peca_id>/decisao")
    def agenda_decisao_peca(lote_id: int, revisao_id: int, peca_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        if not all(0 < id_ < 2**63 for id_ in (lote_id, revisao_id, peca_id)):
            abort(404)
        retorno = urlsplit(_safe_next_path(_uma(request.form, "voltar_agenda")))
        if retorno.path != url_for("agenda"):
            abort(400)
        parametros = parse_qs(retorno.query)
        acao = _uma(request.form, "acao")
        try:
            if acao in ("aprovar", "aprovar_sequencia"):
                codigo = registrar_aprovacao_peca(
                    config, g.sessao, lote_id=lote_id, revisao_id=revisao_id, peca_id=peca_id,
                    aprovar_sequencia=acao == "aprovar_sequencia",
                )
                aviso = "sequencia_aprovada" if acao == "aprovar_sequencia" else "peca_aprovada"
            elif acao in ("publicar", "aprovar_e_publicar", "programar_calendario", "aprovar_e_programar"):
                horario_calendario = acao in ("programar_calendario", "aprovar_e_programar")
                aprovar_peca = acao in ("aprovar_e_publicar", "aprovar_e_programar")
                conta = _uma(request.form, "conta_id")
                rede = normalizar_slug_rede(_uma(request.form, "rede"))
                modo = "automatico" if horario_calendario else _uma(request.form, "modo")
                if not (0 < len(conta) <= 19 and conta.isascii() and conta.isdecimal() and 0 < int(conta) < 2**63 and rede):
                    raise OrdemValidacaoErro("Selecione uma conta do destino deste post.")
                if modo not in ("automatico", "manual_assistido"):
                    raise OrdemValidacaoErro("Modo de publicação não reconhecido.")
                sequencia = horario_calendario and _uma(request.form, "sequencia") == "1"
                argumentos = dict(
                    lote_id=lote_id, revisao_id=revisao_id, peca_id=peca_id, conta_id=int(conta),
                    agendado_para=_uma(request.form, "agendado_para").strip(),
                    horario_calendario=horario_calendario, clock=clock,
                )
                if sequencia:
                    if rede != "instagram":
                        raise OrdemValidacaoErro("A sequência de Stories só pode ser programada para o Instagram.")
                    resultado = agendar_sequencia_stories(config, g.sessao, aprovar_pecas=aprovar_peca, **argumentos)
                else:
                    opcoes = _opcoes_video_tiktok() if rede == "tiktok" and modo == "automatico" else {}
                    resultado = criar_ordem_envio(
                        config, g.sessao, rede_agenda=rede, modo_agenda=modo, aprovar_peca=aprovar_peca,
                        somente_avulsa=True, opcoes=opcoes, **argumentos,
                    )
                codigo, ordem = resultado["codigo_peca"], resultado["ordem"]
                _, local = formatar_horario_marca(
                    ordem["publicada_em"] or ordem["agendado_para"], resultado["marca_fuso"],
                )
                parametros["destino"] = [str(ordem["id"])]
                if local:
                    parametros["dia"] = [local[:10]]
                    parametros.pop("sem_horario", None)
                else:
                    parametros["sem_horario"] = ["1"]
                if not resultado["criada"]:
                    aviso = "peca_ordem_existente"
                elif horario_calendario:
                    aviso = "agenda_sequencia_programada" if sequencia else "agenda_post_programado"
                else:
                    aviso = "peca_manual" if ordem["modo"] == "manual_assistido" else "peca_na_fila"
            else:
                abort(400)
        except (AcessoNegadoLoteErro, OrdemAcessoNegadoErro, OrdemNaoEncontradaErro):
            abort(404)
        except (RevisaoDesatualizadaErro, OrdemConflitoErro) as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400
        parametros.update(item=[f"{lote_id}-{revisao_id}-{codigo}"], aviso=[aviso])
        return redirect(retorno._replace(query=urlencode(parametros, doseq=True), fragment="previa-peca").geturl(), 303)

    @app.get("/api/ordens")
    def api_ordens():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            return jsonify({"error": "marca_nao_encontrada"}), 404
        filtro_rede = (request.args.get("rede") or "").strip() or None
        filtro_status = (request.args.get("status") or "").strip() or None
        ordens = listar_ordens_usuario(
            config,
            g.sessao,
            marca_slug=filtro_marca,
            rede_slug=filtro_rede,
            status=filtro_status,
        )
        return jsonify({"ordens": ordens})

    @app.get("/api/agenda")
    def api_agenda():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            return jsonify({"error": "marca_nao_encontrada"}), 404
        filtro_rede = (request.args.get("rede") or "").strip() or None
        return jsonify(
            listar_agenda_usuario(config, g.sessao, marca_slug=filtro_marca, rede_slug=filtro_rede)
        )

    @app.get("/api/redes")
    def api_redes():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            return jsonify({"error": "marca_nao_encontrada"}), 404
        contas_marca = listar_contas_usuario(config.db_path, g.sessao, marca_slug=filtro_marca)
        return jsonify({"redes": _catalogo_enriquecido(), "contas": contas_marca})

    # --- Rotas /redes, /publicacao e /ordens (somente aprovador, escopo por marca) ---

    def _exigir_aprovador():
        if not g.sessao or not g.sessao.pode_gerir_redes:
            abort(403)

    def _exigir_administrador():
        if not g.sessao or not g.sessao.administrador:
            abort(403)

    def _contas_postiz():
        try:
            return _get_publicador().listar_contas(), True
        except Exception:
            return [], False

    def _ordem_no_escopo(ordem_id: int) -> bool:
        with connect(config.db_path) as conn:
            row = conn.execute("SELECT marca_id FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
        return bool(row and g.sessao.tem_marca(int(row["marca_id"])))

    @app.get("/redes")
    def redes():
        _exigir_aprovador()
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            abort(404)
        if filtro_marca:
            marcas = [marca for marca in marcas if marca["slug"] == filtro_marca]
        ligadas, disponivel = _contas_postiz()
        contas_marca = listar_contas_usuario(config.db_path, g.sessao, marca_slug=filtro_marca)
        for conta in contas_marca:
            matches = [row for row in ligadas if row.get("id") == conta["postiz_id"]]
            if conta["modo"] == "manual_assistido":
                estado = "manual"
            elif conta["desconectada"] or (
                len(matches) == 1 and matches[0].get("identifier") == conta["provedor"] and matches[0].get("disabled")
            ):
                estado = "desconectada"
            elif len(matches) == 1 and matches[0].get("identifier") == conta["provedor"]:
                estado = "confirmada"
            else:
                estado = "nao_confirmada"
            conta["estado_vinculo"] = estado
        return render_template(
            "redes.html",
            sessao=g.sessao,
            marcas=marcas,
            marca_atual=filtro_marca,
            catalogo_redes=_catalogo_enriquecido(),
            contas_marca=contas_marca,
            postiz_ligado=config.postiz_configurado,
            apps_nativos=config_social.status_aplicativos_nativos(base_dir=config.apps_dir),
            callback_ig_unified=config.public_url + IG_UNIFIED_CALLBACK_PATH,
            disponivel=disponivel,
            aviso=MENSAGENS_REDES.get(request.args.get("aviso")),
            callbacks={p: config.public_url + v[1] for p, v in PROVIDERS.items()},
            assinatura=config_social.verificacao(base_dir=config.apps_dir)[0],
            public_host=config.host,
        )

    @app.post("/redes/instagram-unified/token")
    def redes_instagram_unified_token():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        marca_slug = _uma(request.form, "marca").strip()
        access_token = _uma(request.form, "access_token").strip()
        ig_user_id = _uma(request.form, "ig_user_id").strip() or None
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            conectar_por_token(
                config,
                g.sessao,
                marca_slug=marca_slug,
                access_token=access_token,
                ig_user_id=ig_user_id,
                client=_get_meta_client(),
                clock=clock,
            )
        except ContaAcessoErro:
            abort(404)
        except ContaErro as err:
            msg = sanitizar_mensagem_meta(str(err))
            if access_token and access_token in msg:
                msg = msg.replace(access_token, "[REDACTED]")
            return render_template("erro.html", message=msg), 409
        except (MetaInstagramErro, PublicadorErro, ConfigErro) as err:
            msg = sanitizar_mensagem_meta(str(err))
            if access_token and access_token in msg:
                msg = msg.replace(access_token, "[REDACTED]")
            return render_template("erro.html", message=msg), 400
        return redirect("/redes?aviso=ig_token_conectada", 303)

    @app.post("/redes/instagram-unified/aplicativo")
    def salvar_app_instagram_unified():
        _exigir_administrador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        try:
            config_social.salvar_aplicativo_nativo(
                "instagram-unified",
                _uma(request.form, "app_id").strip(),
                _uma(request.form, "app_secret").strip(),
                _uma(request.form, "config_id").strip(),
                base_dir=config.apps_dir,
            )
        except ValueError:
            return render_template(
                "erro.html",
                message="Confira o Meta App ID, App Secret e Configuration ID (somente dígitos).",
            ), 409
        return redirect("/redes?aviso=ig_unified_salvo", 303)

    @app.post("/redes/instagram-unified/conectar")
    def iniciar_oauth_instagram_unified():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        marca_slug = _uma(request.form, "marca").strip()
        if not marca_slug and len(marcas) == 1:
            marca_slug = marcas[0]["slug"]
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            url, bind_nonce = iniciar_oauth_unificado(
                config,
                g.sessao,
                marca_slug=marca["slug"],
                client=_get_meta_client(),
                clock=clock,
            )
        except ContaAcessoErro:
            abort(404)
        except MetaInstagramErro as err:
            return render_template("erro.html", message=sanitizar_mensagem_meta(str(err))), 409
        resp = _pagina_autorizacao_social("Instagram", url)
        _set_ig_oauth_bind_cookie(resp, bind_nonce)
        return resp

    @app.get("/integrations/social/instagram-unified", strict_slashes=False)
    def retorno_oauth_instagram_unified():
        bind_nonce = request.cookies.get(IG_UNIFIED_BIND_COOKIE, "")
        has_error = "error" in request.args or "error_description" in request.args

        if not g.sessao:
            # Chegada cross-site vinda da Meta: cookie __Host-social_arcadya (SameSite=Strict) é omitido pelo browser.
            # Nunca consome oauth_states nem troca code sem aprovador autenticado, e nunca expõe code em /entrar?proximo=.
            if has_error:
                if bind_nonce:
                    resp = Response(
                        render_template("oauth_ig_confirmar.html", cancelado=True),
                        status=200,
                        mimetype="text/html",
                    )
                    _clear_ig_oauth_bind_cookie(resp)
                    return resp
                return redirect("/entrar", 303)
            state_val = _uma(request.args, "state")
            code = _uma(request.args, "code")
            pendente = verificar_estado_oauth_unificado(
                config,
                state=state_val,
                binding_nonce=bind_nonce,
                clock=clock,
            )
            if not pendente or not code.strip() or len(code) > 4096:
                return redirect("/entrar", 303)
            marca = obter_marca_por_slug(config.db_path, pendente["marca_slug"])
            if not marca or not marca["ativa"]:
                return redirect("/entrar", 303)
            return render_template(
                "oauth_ig_confirmar.html",
                cancelado=False,
                marca_nome=marca["nome"],
                state=state_val,
                code=code,
                sessao_ausente=(_uma(request.args, "confirmar") == "1"),
            )

        _exigir_aprovador()
        if has_error:
            resp = redirect("/redes?aviso=recusada", 303)
            _clear_ig_oauth_bind_cookie(resp)
            return resp
        state_val = _uma(request.args, "state")
        code = _uma(request.args, "code")
        try:
            concluir_oauth_unificado(
                config,
                g.sessao,
                state=state_val,
                code=code,
                binding_nonce=bind_nonce,
                client=_get_meta_client(),
                clock=clock,
            )
        except (MetaInstagramErro, PublicadorErro, ContaErro, ContaAcessoErro, ConfigErro):
            resp = redirect("/redes?aviso=invalida", 303)
            if bind_nonce and not verificar_estado_oauth_unificado(
                config,
                state=state_val,
                binding_nonce=bind_nonce,
                clock=clock,
            ):
                _clear_ig_oauth_bind_cookie(resp)
            return resp
        resp = redirect("/redes?aviso=ig_unified_conectada", 303)
        _clear_ig_oauth_bind_cookie(resp)
        return resp

    @app.post("/redes/contas/vincular")
    def redes_vincular_conta():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        marca_slug = _uma(request.form, "marca").strip()
        rede = _uma(request.form, "rede").strip()
        postiz_id = _uma(request.form, "postiz_id").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        # ID enviado pelo formulário não é prova de titularidade. Para uma
        # integração ainda sem marca, use OAuth vinculado à marca, não a listagem
        # global da organização. Revisar um vínculo existente não altera a fila.
        conta = next((
            item for item in listar_contas_usuario(config.db_path, g.sessao, marca_slug=marca_slug)
            if item["postiz_id"] == postiz_id and item["rede_slug"] == rede and item["modo"] == "automatico"
        ), None)
        if conta is None:
            abort(404)
        ligadas, disponivel = _contas_postiz()
        matches = [row for row in ligadas if row.get("id") == postiz_id]
        if (
            conta["desconectada"] or not disponivel or len(matches) != 1
            or matches[0].get("identifier") != conta["provedor"] or matches[0].get("disabled")
        ):
            return render_template("erro.html", message="Conexão não confirmada. Confira o vínculo antes de reconectar."), 409
        return redirect(url_for("redes", marca=marca_slug, aviso="conta_reutilizada"), 303)

    @app.post("/redes/contas/manual")
    def redes_criar_conta_manual():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        marca_slug = _uma(request.form, "marca").strip()
        rede = _uma(request.form, "rede").strip()
        nome = _uma(request.form, "nome").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            garantir_conta_manual_marca(
                config,
                g.sessao,
                marca_slug=marca_slug,
                rede_slug=rede,
                nome=nome,
            )
        except ContaErro as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect(url_for("redes", marca=marca_slug, aviso="conta_manual"), 303)

    @app.post("/redes/tiktok-business/verificar-dominio")
    def preparar_assinatura():
        _exigir_administrador()
        arq = request.files.get("assinatura")
        if request.mimetype != "multipart/form-data" or not arq:
            return render_template("erro.html", message="Selecione o arquivo de verificação fornecido pelo TikTok."), 409
        try:
            config_social.salvar_verificacao(arq.filename, arq.stream.read(1025), base_dir=config.apps_dir)
        except ValueError:
            return render_template("erro.html", message="Use o arquivo .txt original de verificação de domínio do TikTok."), 409
        return redirect("/redes?aviso=assinatura", 303)

    @app.get("/<nome>.txt")
    def assinatura_publica(nome: str):
        nome_real, conteudo = config_social.verificacao(base_dir=config.apps_dir)
        if nome + ".txt" != nome_real or request.query_string:
            abort(404)
        return Response(conteudo, content_type="text/plain; charset=us-ascii")

    def _provedor_postiz(p):
        rede = listar_provedores_automaticos(autorizar_gasto_x=config.autorizar_gasto_x).get(p)
        if p not in PROVIDERS or not rede:
            abort(404)
        if rede.get("is_between_steps") and p != "youtube":
            abort(409, description=tr("Conexão automática indisponível: esta rede exige seleção e confirmação da página."))
        return rede

    def _marca_para_conexao():
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        slug = _uma(request.form, "marca").strip()
        if not slug and "marca" not in request.form and len(marcas) == 1:
            slug = marcas[0]["slug"]
        if not any(m["slug"] == slug and g.sessao.tem_marca(int(m["id"])) for m in marcas):
            abort(404)
        return slug

    def _pagina_autorizacao_social(nome, url):
        resp = Response(render_template("oauth_social.html", nome=nome, url=url), mimetype="text/html")
        resp.headers["Refresh"] = f"0; url={url}"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    @app.post("/redes/<p>/conectar")
    def iniciar_oauth(p: str):
        _exigir_aprovador()
        rede = _provedor_postiz(p)
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        marca_slug = _marca_para_conexao()
        if not config.postiz_configurado and oauth_service is None:
            return render_template(
                "erro.html",
                message="Esta rede é experimental e está desligada: ela precisa do Postiz (SOCIAL_POSTIZ_URL).",
                back_url="/redes",
                back_label="Voltar para Redes",
            ), 409
        try:
            # O token CSRF identifica a mesma sessão lógica após a rotação do cookie.
            url = _get_oauth().iniciar(p, g.sessao.csrf_token, marca_slug=marca_slug)
        except OAuthError as err:
            return render_template("erro.html", message=str(err)), 409

        param = "oauth_token" if p == "x" else "state"
        state = parse_qs(urlsplit(url).query)[param][0]
        resp = _pagina_autorizacao_social(rede["nome"], url)
        resp.set_cookie(
            _postiz_oauth_cookie_name(p, state),
            _postiz_oauth_binding(p, state),
            max_age=SOCIAL_OAUTH_TTL,
            secure=config.cookie_secure,
            httponly=True,
            samesite="Lax",
            path=PROVIDERS[p][1].rstrip("/"),
        )
        return resp

    def _retorno_oauth_postiz(p: str):
        rede = _provedor_postiz(p)
        if request.method != "GET":
            abort(405)
        if "error" in request.args or "error_description" in request.args or "denied" in request.args:
            return render_template("oauth_social.html", nome=rede["nome"], erro=MENSAGENS_REDES["recusada"])

        campo_estado = "oauth_token" if p == "x" else "state"
        campo_codigo = "oauth_verifier" if p == "x" else ("auth_code" if p == TIKTOK_OAUTH_PROVIDER else "code")
        state = _uma(request.args, campo_estado)
        codes = request.args.getlist(campo_codigo)
        if p == TIKTOK_OAUTH_PROVIDER:
            codes += request.args.getlist("code")
        confirmation_csrf = _postiz_oauth_csrf(p, state)
        if not confirmation_csrf or len(codes) != 1 or not 1 <= len(codes[0]) <= 4096:
            return render_template("oauth_social.html", nome=rede["nome"], erro=MENSAGENS_REDES["invalida"]), 400

        resp = Response(render_template(
            "oauth_social.html", nome=rede["nome"], destino=PROVIDERS[p][1],
            campo_estado=campo_estado, state=state, campo_codigo=campo_codigo, code=codes[0],
            confirmation_csrf=confirmation_csrf,
        ), mimetype="text/html")
        # O POST local recupera a sessão SameSite=Strict. O código não vai para
        # a URL de login nem autoriza qualquer troca no GET.
        resp.headers["Referrer-Policy"] = "origin"
        return resp

    @app.get(TIKTOK_CALLBACK_PATH, strict_slashes=False)
    def retorno_oauth_tiktok():
        if (request.args.get("state") or "").startswith("adc1t_"):
            return retornar_consent_ads("tiktok")
        return _retorno_oauth_postiz(TIKTOK_OAUTH_PROVIDER)

    @app.get("/integrations/social/<p>", strict_slashes=False)
    def retorno_oauth(p: str):
        return _retorno_oauth_postiz(p)

    def _confirmar_oauth_postiz(p: str):
        _exigir_aprovador()
        _provedor_postiz(p)
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        state = _uma(request.form, "oauth_token" if p == "x" else "state")
        code = _uma(request.form, "oauth_verifier" if p == "x" else ("auth_code" if p == TIKTOK_OAUTH_PROVIDER else "code"))

        def marca_autorizada(slug):
            marca = obter_marca_por_slug(config.db_path, slug)
            return bool(
                marca and marca["ativa"] and g.sessao.tem_marca(int(marca["id"]))
                and usuario_tem_marca(config.db_path, g.sessao.usuario_id, int(marca["id"]))
            )

        try:
            conta = _get_oauth().terminar(p, g.sessao.csrf_token, state, code, autorizar_marca=marca_autorizada)
            vincular_conta_marca(
                config, g.sessao,
                marca_slug=conta["marca_slug"], rede_ou_provedor=p, postiz_id=conta["id"], nome=conta["name"],
                provedor_forcado=p, modo_forcado="automatico",
                id_nativo_confirmado=conta["provider_account_id"], registrar_id_nativo=True,
            )
            aviso = "vinculada"
        except (OAuthError, ContaErro, ContaAcessoErro):
            aviso = "invalida"
        resp = redirect(f"/redes?aviso={aviso}", 303)
        resp.delete_cookie(
            _postiz_oauth_cookie_name(p, state),
            path=PROVIDERS[p][1].rstrip("/"),
            secure=config.cookie_secure,
            httponly=True,
            samesite="Lax",
        )
        return resp

    @app.post(TIKTOK_CALLBACK_PATH, strict_slashes=False)
    def confirmar_oauth_tiktok():
        return _confirmar_oauth_postiz(TIKTOK_OAUTH_PROVIDER)

    @app.post("/integrations/social/<p>", strict_slashes=False)
    def confirmar_oauth_postiz(p: str):
        return _confirmar_oauth_postiz(p)

    def _grupos_perfis(pecas, contas):
        grupos = {}
        for conta in contas:
            if not conta["desconectada"]:
                chave = (conta["marca_id"], conta["rede_slug"], conta["modo"])
                grupos.setdefault(chave, []).append(conta)
        for (marca_id, rede, modo), perfis in grupos.items():
            if len(perfis) < 2:
                continue
            por_video = {}
            for peca in pecas:
                if peca["marca_id"] != marca_id or peca.get("sequencia"):
                    continue
                if rede not in map(normalizar_slug_rede, peca["redes"] or ["instagram"]):
                    continue
                video = rede == "tiktok" and modo == "automatico" and peca["tem_video"]
                por_video.setdefault(video, []).append(peca)
            for video, aprovadas in por_video.items():
                yield dict(perfis=perfis, rede=rede, modo=modo, pecas=aprovadas,
                           opcoes=OPCOES_VIDEO_TIKTOK if video else None)

    @app.get("/publicacao")
    def publicacao():
        _exigir_aprovador()
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        filtro_marca = _verificar_marca_filtro(marcas)
        if filtro_marca == "__FORBIDDEN__":
            abort(404)
        _ligadas, disponivel = _contas_postiz()
        intencoes = listar_intencoes_usuario(config, g.sessao, marca_slug=filtro_marca)
        lotes = listar_lotes_usuario(config, g.sessao, marca_slug=filtro_marca)
        pecas_aprovadas = listar_pecas_aprovadas_usuario(config, g.sessao, marca_slug=filtro_marca, agrupar_sequencias=True)
        contas_marca = listar_contas_usuario(config.db_path, g.sessao, marca_slug=filtro_marca)
        ordens = listar_ordens_usuario(config, g.sessao, marca_slug=filtro_marca)
        aviso = request.args.get("aviso")
        envio = request.args.get("envio")
        peca_ref_ativa = request.args.get("peca_ref")
        conta_id_ativa = request.args.get("conta_id")
        conta_disponivel = any(conta_id_ativa == str(c["id"]) and not c["desconectada"] for c in contas_marca)
        escolher_novo_envio = aviso == "story_removido" and not (
            any(
                peca_ref_ativa == f"{p['lote_id']}:{p['revisao_id']}:{p['peca_id']}" + (":sequencia" if p.get("sequencia") else "")
                for p in pecas_aprovadas
            )
            and conta_disponivel
        )
        agendamento_salvo = None
        if aviso in ("agendamento_salvo", "agendamento_existente", "sequencia_agendada"):
            agendamento_salvo = next((ordem for ordem in ordens if str(ordem["id"]) == envio), None)
        utms_ordens = listar_utms_mapa_pecas(
            config.db_path,
            peca_ids=[int(o["peca_id"]) for o in ordens if o.get("peca_id")],
        )
        return render_template(
            "publicacao.html",
            utms_ordens=utms_ordens,
            sessao=g.sessao,
            marcas=marcas,
            marca_ativa=filtro_marca,
            lotes=lotes,
            intencoes=intencoes,
            pecas_aprovadas=pecas_aprovadas,
            grupos_perfis=list(_grupos_perfis(pecas_aprovadas, contas_marca)),
            peca_ref_ativa=None if escolher_novo_envio else peca_ref_ativa,
            conta_id_ativa=conta_id_ativa if conta_disponivel and not escolher_novo_envio else None,
            escolher_conta=escolher_novo_envio or (
                not conta_disponivel and (len(contas_marca) > 1 or conta_id_ativa is not None)
            ),
            escolher_novo_envio=escolher_novo_envio,
            contas_marca=contas_marca,
            disponivel=disponivel,
            ordens=ordens,
            status_labels=STATUS_LABELS,
            status_ordem_labels=STATUS_ORDEM_LABELS,
            aviso=MENSAGENS_PUBLICACAO.get(aviso),
            agendamento_salvo=agendamento_salvo,
        )

    @app.post("/ordens/perfis")
    def agendar_perfis_route():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        ref = _uma(request.form, "peca_ref").split(":")
        contas = request.form.getlist("conta_id")
        if len(ref) != 3 or len(contas) > 50 or not all(
            re.fullmatch(r"[1-9][0-9]{0,18}", n) and int(n) < 2**63 for n in ref + contas
        ):
            return render_template("erro.html", message="Confira o post e os perfis."), 400
        rede, modo = _uma(request.form, "rede"), _uma(request.form, "modo")
        opcoes = _opcoes_video_tiktok() if rede == "tiktok" and modo == "automatico" else {}
        try:
            resultado = agendar_perfis(
                config, g.sessao, lote_id=int(ref[0]), revisao_id=int(ref[1]), peca_id=int(ref[2]),
                conta_ids=[int(n) for n in contas], rede=rede, modo=modo,
                agendado_para=_uma(request.form, "agendado_para").strip(), opcoes=opcoes, clock=clock,
            )
        except (OrdemAcessoNegadoErro, OrdemNaoEncontradaErro):
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400
        aviso = "perfis_manuais" if modo == "manual_assistido" else "perfis_agendados"
        if not resultado["criadas"]:
            aviso = "perfis_existentes"
        return redirect(url_for("publicacao", marca=resultado["marca_slug"], aviso=aviso), 303)

    @app.post("/ordens")
    def criar_ordem_route():
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        peca_ref = _uma(request.form, "peca_ref").strip()
        sequencia = False
        if peca_ref:
            parts = peca_ref.split(":")
            if len(parts) == 4 and parts[-1] == "sequencia":
                sequencia = True
                parts = parts[:3]
            if len(parts) != 3 or not all(eh_id(p) for p in parts):
                return render_template("erro.html", message="Não achei este post."), 400
            lote_id, revisao_id, peca_id = int(parts[0]), int(parts[1]), int(parts[2])
        else:
            l_s = _uma(request.form, "lote_id").strip()
            r_s = _uma(request.form, "revisao_id").strip()
            p_s = _uma(request.form, "peca_id").strip()
            if not (eh_id(l_s) and eh_id(r_s) and eh_id(p_s)):
                return render_template("erro.html", message="Escolha um post."), 400
            lote_id, revisao_id, peca_id = int(l_s), int(r_s), int(p_s)

        conta_s = _uma(request.form, "conta_id").strip()
        if not eh_id(conta_s):
            return render_template("erro.html", message="Conta social inválida."), 400
        agendado = _uma(request.form, "agendado_para").strip() or None
        acao = _uma(request.form, "acao")
        if sequencia and acao != "salvar_agendamento":
            return render_template("erro.html", message="Escolha uma data e hora e salve a sequência de Stories."), 400
        if acao in ("usar_previsao", "publicar_agora") and agendado:
            return render_template("erro.html", message="Use Salvar agendamento para a data e hora preenchidas."), 400
        if acao == "publicar_agora":
            agendado = ""  # Sem horário nenhum, nem o previsto no post.

        try:
            registrar = agendar_sequencia_stories if sequencia else criar_ordem_envio
            opcoes = {} if sequencia else {
                "exigir_horario_futuro": acao == "salvar_agendamento",
                "usar_previsao": acao == "usar_previsao",
                "somente_avulsa": True,
                "opcoes": _opcoes_video_tiktok(),
            }
            res = registrar(
                config,
                g.sessao,
                lote_id=lote_id,
                revisao_id=revisao_id,
                peca_id=peca_id,
                conta_id=int(conta_s),
                agendado_para=agendado,
                clock=clock,
                **opcoes,
            )
        except OrdemAcessoNegadoErro:
            abort(404)
        except OrdemNaoEncontradaErro:
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400

        if acao == "salvar_agendamento":
            aviso = "agendamento_existente" if res["idempotente"] else "agendamento_salvo"
            if sequencia and not res["idempotente"]:
                aviso = "sequencia_agendada"
            return redirect(
                url_for("publicacao", marca=res["marca_slug"], aviso=aviso, envio=res["ordem"]["id"]), 303,
            )
        aviso = "ordem_idempotente" if res["idempotente"] else "ordem_criada"
        return redirect(f"/publicacao?aviso={aviso}", 303)

    @app.post("/ordens/<int:ordem_id>/executar")
    def executar_ordem_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        if not _ordem_no_escopo(ordem_id):
            abort(404)
        try:
            res = executar_ordem(config, ordem_id, _get_publicador(), clock=clock)
        except OrdemNaoEncontradaErro:
            abort(404)
        except (OrdemErro, PublicadorErro) as err:
            return render_template("erro.html", message=str(err)), 409
        aviso = "ordem_executada" if res["acao"] in ("aceita", "publicada", "incerta") else "ordem_nao_enviada"
        return redirect(f"/publicacao?aviso={aviso}", 303)

    @app.post("/ordens/<int:ordem_id>/reconciliar")
    def reconciliar_ordem_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        if not _ordem_no_escopo(ordem_id):
            abort(404)
        try:
            ordem = reconciliar_ordem(config, ordem_id, _get_publicador(), clock=clock)["ordem"]
        except OrdemNaoEncontradaErro:
            abort(404)
        except (OrdemErro, PublicadorErro) as err:
            return render_template("erro.html", message=str(err)), 409
        aviso = {
            SAIU_SEM_LINK: "envio_achado", NAO_SAIU_META: "envio_nao_saiu", NAO_SAIU_PAROU_ANTES: "envio_nao_saiu",
            "publicada": "envio_achado", "aceita": "envio_recebido",
        }
        aviso = aviso.get(ordem["detalhe"]) or aviso.get(ordem["status"], "envio_nao_achado")
        proximo = _safe_next_path(_uma(request.form, "proximo") or "/publicacao")
        return redirect(f"{proximo}{'&' if '?' in proximo else '?'}aviso={aviso}", 303)

    @app.post("/ordens/<int:ordem_id>/atrasada")
    def decidir_atrasada_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        decisao = _uma(request.form, "decisao").strip()
        novo_ag = _uma(request.form, "novo_agendamento").strip() or None
        proximo = _safe_next_path(_uma(request.form, "proximo") or "/agenda")
        try:
            decidir_ordem_atrasada(
                config,
                g.sessao,
                ordem_id=ordem_id,
                decisao=decisao,
                novo_agendamento=novo_ag,
                clock=clock,
            )
        except OrdemAcessoNegadoErro:
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400
        sep = "&" if "?" in proximo else "?"
        return redirect(f"{proximo}{sep}aviso=atrasada_{decisao}", 303)

    @app.post("/ordens/<int:ordem_id>/recibo-manual")
    def recibo_manual_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        rede_url = _uma(request.form, "rede_url").strip()
        rede_post_id = _uma(request.form, "rede_post_id").strip() or None
        observacao = _uma(request.form, "observacao").strip()
        proximo = _safe_next_path(_uma(request.form, "proximo") or "/publicacao")
        try:
            registrar_recibo_manual(
                config,
                g.sessao,
                ordem_id=ordem_id,
                rede_url=rede_url,
                rede_post_id=rede_post_id,
                observacao=observacao,
                clock=clock,
            )
        except OrdemAcessoNegadoErro:
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemValidacaoErro as err:
            return render_template("erro.html", message=str(err)), 400
        sep = "&" if "?" in proximo else "?"
        return redirect(f"{proximo}{sep}aviso=recibo_manual", 303)

    @app.post("/ordens/<int:ordem_id>/remocao-story")
    def registrar_remocao_story_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        if _uma(request.form, "removido_no_instagram") != "sim":
            return render_template("erro.html", message="Confirme que você já apagou o Story no Instagram."), 400
        try:
            contexto = registrar_remocao_story(
                config, g.sessao, ordem_id=ordem_id, recibo=_uma(request.form, "recibo").strip(), clock=clock,
            )
        except OrdemAcessoNegadoErro:
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        return redirect(url_for(
            "publicacao", marca=contexto["marca_slug"], aviso="story_removido",
            peca_ref=contexto["peca_ref"], conta_id=contexto["conta_id"],
        ), 303)

    @app.post("/ordens/<int:ordem_id>/cancelar")
    def cancelar_ordem_route(ordem_id: int):
        _exigir_aprovador()
        if request.mimetype != "application/x-www-form-urlencoded" or request.files:
            abort(415)
        proximo = _safe_next_path(_uma(request.form, "proximo") or "/publicacao")
        try:
            cancelar_ordem(
                config,
                g.sessao,
                ordem_id=ordem_id,
                publicador=_get_publicador(),
                clock=clock,
            )
        except OrdemAcessoNegadoErro:
            abort(404)
        except OrdemConflitoErro as err:
            return render_template("erro.html", message=str(err)), 409
        except OrdemErro as err:
            return render_template("erro.html", message=str(err)), 502
        sep = "&" if "?" in proximo else "?"
        return redirect(f"{proximo}{sep}aviso=ordem_cancelada", 303)

    # --- Relatório semanal ---

    @app.get("/relatorios")
    def relatorios_pagina():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        inicio = (request.args.get("inicio") or "").strip() or None
        fim = (request.args.get("fim") or "").strip() or None
        try:
            relatorio = gerar_relatorio_semanal(
                config,
                g.sessao,
                marca_slug=filtro_marca,
                inicio=inicio,
                fim=fim,
                clock=clock,
            )
        except RelatorioAcessoNegadoErro:
            abort(404)
        except RelatorioErro as err:
            return render_template("erro.html", message=str(err)), 400
        return render_template(
            "relatorio.html",
            sessao=g.sessao,
            relatorio=relatorio,
            aviso=MENSAGENS_RELATORIO.get(request.args.get("aviso")),
            erro=None,
        )

    @app.get("/api/relatorios/semanal")
    def api_relatorio_semanal():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        inicio = (request.args.get("inicio") or "").strip() or None
        fim = (request.args.get("fim") or "").strip() or None
        try:
            relatorio = gerar_relatorio_semanal(
                config,
                g.sessao,
                marca_slug=filtro_marca,
                inicio=inicio,
                fim=fim,
                clock=clock,
            )
        except RelatorioAcessoNegadoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except RelatorioErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(relatorio)

    # --- Tráfego e Aquisição (/trafego) ---

    @app.get("/trafego")
    def trafego_pagina():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        inicio = (request.args.get("inicio") or "").strip() or None
        fim = (request.args.get("fim") or "").strip() or None
        plataforma = (request.args.get("plataforma") or "").strip() or None
        visao_midia = (request.args.get("visao_midia") or "").strip() or None
        try:
            painel = consultar_painel_trafego(
                config,
                g.sessao,
                marca_slug=filtro_marca,
                inicio=inicio,
                fim=fim,
                plataforma=plataforma,
                visao_midia=visao_midia,
                clock=clock,
            )
        except TrafegoAcessoNegadoErro:
            abort(404)
        except TrafegoErro as err:
            return render_template("erro.html", message=str(err)), 400

        svg_midia = None
        if painel.get("tem_midia") and painel.get("serie_diaria_midia"):
            svg_midia = _construir_svg_barras_loja(
                painel["serie_diaria_midia"],
                cor_barra="#0F172A",
                nome_loja=tr("Mídia paga"),
                unidade_label="R$",
            )
        return render_template(
            "trafego.html",
            sessao=g.sessao,
            painel=painel,
            svg_midia=svg_midia,
            callback_google_oauth=config.public_url + GOOGLE_OAUTH_CALLBACK_PATH,
            aviso=MENSAGENS_TRAFEGO.get(request.args.get("aviso") or ""),
            erro=None,
        )

    @app.get("/api/trafego/painel")
    def api_trafego_painel():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        inicio = (request.args.get("inicio") or "").strip() or None
        fim = (request.args.get("fim") or "").strip() or None
        plataforma = (request.args.get("plataforma") or "").strip() or None
        visao_midia = (request.args.get("visao_midia") or "").strip() or None
        try:
            painel = consultar_painel_trafego(
                config,
                g.sessao,
                marca_slug=filtro_marca,
                inicio=inicio,
                fim=fim,
                plataforma=plataforma,
                visao_midia=visao_midia,
                clock=clock,
            )
        except TrafegoAcessoNegadoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except TrafegoErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(painel)

    @app.post("/trafego/campanhas/atribuir")
    def trafego_atribuir_campanha_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        plataforma_camp = _uma(request.form, "plataforma").strip() or "meta_ads"
        conta_id = _uma(request.form, "conta_id").strip()
        campanha_id = _uma(request.form, "campanha_id").strip()
        marca_destino = _uma(request.form, "marca_destino").strip()
        back_url = f"/trafego?{urlencode({'marca': marca_slug})}" if marca_slug else "/trafego"
        try:
            res = atribuir_campanha_meta(
                config,
                g.sessao,
                marca_origem_slug=marca_slug,
                plataforma=plataforma_camp,
                conta_id=conta_id,
                campanha_id=campanha_id,
                marca_destino_slug=marca_destino,
                clock=clock,
            )
        except AtribuicaoNaoEncontradaErro:
            abort(404)
        except AtribuicaoAcessoNegadoErro as err:
            return render_template("erro.html", message=str(err), back_url=back_url, back_label="Voltar para Tráfego"), 403
        except AtribuicaoErro as err:
            return render_template("erro.html", message=str(err), back_url=back_url, back_label="Voltar para Tráfego"), 400

        if res["idempotente"]:
            aviso = "campanha_atribuicao_idempotente"
        elif res["acao"] == "desclassificada":
            aviso = "campanha_desclassificada"
        else:
            aviso = "campanha_atribuida"

        params: dict[str, Any] = {"marca": res["marca_origem_slug"], "aviso": aviso}
        for campo_f in ("inicio", "fim", "visao_midia", "plataforma_filtro"):
            val_f = _uma(request.form, campo_f).strip()
            if val_f:
                params["plataforma" if campo_f == "plataforma_filtro" else campo_f] = val_f
        return redirect(f"/trafego?{urlencode(params)}#conta-central-meta", 303)

    @app.post("/trafego/utm/criar")
    def trafego_criar_utm_route():
        if not g.sessao.pode_importar:
            abort(403)
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        lote_raw = _uma(request.form, "lote_id").strip()
        lote_id = int(lote_raw) if eh_id(lote_raw) else None
        try:
            criar_link_utm(
                config.db_path,
                marca_id=int(marca["id"]),
                nome=_uma(request.form, "nome"),
                url_destino=_uma(request.form, "url_destino"),
                utm_source=_uma(request.form, "utm_source"),
                utm_medium=_uma(request.form, "utm_medium"),
                utm_campaign=_uma(request.form, "utm_campaign"),
                utm_content=_uma(request.form, "utm_content"),
                utm_term=_uma(request.form, "utm_term"),
                lote_id=lote_id,
                username=g.sessao.username,
                clock=clock,
            )
        except TrafegoErro as err:
            return render_template("erro.html", message=str(err)), 400
        qs = urlencode({"marca": marca["slug"], "aviso": "utm_criada"})
        return redirect(f"/trafego?{qs}#utms", 303)

    @app.post("/trafego/utm/<int:link_id>/remover")
    def trafego_remover_utm_route(link_id: int):
        if not g.sessao.pode_importar:
            abort(403)
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            remover_link_utm(config.db_path, marca_id=int(marca["id"]), link_id=link_id, clock=clock)
        except TrafegoErro as err:
            return render_template("erro.html", message=str(err)), 409
        qs = urlencode({"marca": marca["slug"], "aviso": "utm_removida"})
        return redirect(f"/trafego?{qs}#utms", 303)

    @app.post("/trafego/importar")
    def trafego_importar_route():
        if not g.sessao.pode_importar:
            abort(403)
        if request.mimetype != "multipart/form-data":
            abort(415)
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        arq = request.files.get("arquivo")
        raw = arq.read(MAX_TRAFEGO_BYTES + 1) if (arq and arq.filename) else b""
        try:
            res = importar_trafego(
                config,
                marca_slug=marca["slug"],
                tipo=_uma(request.form, "tipo"),
                plataforma=_uma(request.form, "plataforma"),
                arquivo_bytes=raw,
                usuario_id=g.sessao.usuario_id,
                username=g.sessao.username,
                clock=clock,
            )
        except TrafegoErro as err:
            return render_template("erro.html", message=str(err)), 400
        aviso = "trafego_idempotente" if res["idempotente"] else "trafego_importado"
        qs = urlencode({"marca": marca["slug"], "inicio": res["inicio"], "fim": res["fim"], "aviso": aviso})
        return redirect(f"/trafego?{qs}", 303)


    @app.post("/trafego/utm/gerar-peca")
    def trafego_gerar_utm_peca_route():
        if not g.sessao.pode_importar:
            abort(403)
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        lote_raw = _uma(request.form, "lote_id").strip()
        peca_raw = _uma(request.form, "peca_id").strip()
        if not (eh_id(lote_raw) and eh_id(peca_raw)):
            return render_template("erro.html", message="Não achei este post."), 400
        try:
            gerar_ou_obter_utm_peca(
                config.db_path,
                marca_id=int(marca["id"]),
                marca_slug=str(marca["slug"]),
                lote_id=int(lote_raw),
                peca_id=int(peca_raw),
                rede_slug=_uma(request.form, "rede") or "instagram",
                url_destino=_uma(request.form, "url_destino"),
                username=g.sessao.username,
                clock=clock,
            )
        except TrafegoErro as err:
            return render_template("erro.html", message=str(err)), 400

        voltar = _safe_next_path(_uma(request.form, "voltar_para"))
        sp = urlsplit(voltar)
        qs_dict = {k: v[-1] for k, v in parse_qs(sp.query, keep_blank_values=False).items() if v}
        qs_dict["aviso"] = "utm_gerada"
        frag = f"#{sp.fragment}" if sp.fragment else ("#previa-peca" if sp.path == "/agenda" else "")
        return redirect(f"{sp.path}?{urlencode(qs_dict)}{frag}", 303)

    # --- Conectores de leitura e OAuth 2.0 do Google ---

    @app.post("/conectores/oauth/google/app")
    def conectores_salvar_oauth_google_app():
        _exigir_administrador()
        marca_slug = _uma(request.form, "marca").strip()
        try:
            salvar_app_oauth_google(
                config,
                client_id=_uma(request.form, "client_id"),
                client_secret=_uma(request.form, "client_secret"),
                username=g.sessao.username,
                clock=clock,
            )
        except ConectorErro as err:
            return render_template("erro.html", message=str(err), back_url=f"/trafego?{urlencode({'marca': marca_slug})}" if marca_slug else "/trafego", back_label="Voltar para Tráfego"), 400
        return redirect(f"/trafego?{urlencode({'marca': marca_slug, 'aviso': 'oauth_app_salvo'})}#conectores-trafego", 303)

    @app.post("/conectores/oauth/google/iniciar")
    def conectores_iniciar_oauth_google_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            url_auth, bind_nonce = iniciar_oauth_google_conector(
                config,
                g.sessao,
                marca_id=int(marca["id"]),
                provedor=_uma(request.form, "provedor"),
                identificador_externo=_uma(request.form, "identificador_externo"),
                nome=_uma(request.form, "nome"),
                login_customer_id=_uma(request.form, "login_customer_id"),
                clock=clock,
            )
        except ConectorAcessoNegadoErro:
            abort(403)
        except ConectorConflitoErro as err:
            return (
                render_template(
                    "erro.html",
                    message=str(err),
                    back_url=f"/trafego?{urlencode({'marca': marca['slug']})}#conectores-trafego",
                    back_label="Voltar para Tráfego",
                ),
                409,
            )
        except ConectorErro as err:
            return render_template("erro.html", message=str(err), back_url=f"/trafego?{urlencode({'marca': marca['slug']})}", back_label="Voltar para Tráfego"), 400

        resp = redirect(url_auth, 303)
        resp.set_cookie(
            GOOGLE_OAUTH_BIND_COOKIE,
            bind_nonce,
            max_age=GOOGLE_OAUTH_TTL,
            httponly=True,
            secure=config.cookie_secure,
            samesite="Lax",
            path=GOOGLE_OAUTH_CALLBACK_PATH,
        )
        return resp

    @app.get(GOOGLE_OAUTH_CALLBACK_PATH)
    def conectores_retorno_oauth_google_route():
        if (request.args.get("state") or "").startswith("adc1g_"):
            return retornar_consent_ads("google")
        _exigir_aprovador()
        if request.args.get("error"):
            resp_err = Response(render_template("erro.html", message="Autorização Google cancelada ou recusada."), status=400, mimetype="text/html; charset=utf-8")
            resp_err.delete_cookie(GOOGLE_OAUTH_BIND_COOKIE, path=GOOGLE_OAUTH_CALLBACK_PATH)
            return resp_err
        bind_nonce = request.cookies.get(GOOGLE_OAUTH_BIND_COOKIE, "")
        try:
            res = concluir_oauth_google_conector(
                config,
                g.sessao,
                state=request.args.get("state") or "",
                code=request.args.get("code") or "",
                bind_nonce=bind_nonce,
                transport=conector_transport,
                clock=clock,
            )
        except ConectorAcessoNegadoErro:
            abort(403)
        except ConectorConflitoErro as err:
            r_conf = Response(
                render_template("erro.html", message=str(err), back_url="/trafego#conectores-trafego", back_label="Voltar para Tráfego"),
                status=409,
                mimetype="text/html; charset=utf-8",
            )
            r_conf.delete_cookie(GOOGLE_OAUTH_BIND_COOKIE, path=GOOGLE_OAUTH_CALLBACK_PATH)
            return r_conf
        except ConectorErro as err:
            resp_fail = render_template("erro.html", message=str(err))
            r_obj = Response(resp_fail, status=400, mimetype="text/html; charset=utf-8")
            r_obj.delete_cookie(GOOGLE_OAUTH_BIND_COOKIE, path=GOOGLE_OAUTH_CALLBACK_PATH)
            return r_obj

        with connect(config.db_path) as conn:
            m_row = conn.execute("SELECT slug FROM marcas WHERE id = ?", (int(res["marca_id"]),)).fetchone()
        m_slug = str(m_row["slug"]) if m_row else ""
        destino = f"/trafego?{urlencode({'marca': m_slug, 'aviso': 'oauth_conectado'})}#conectores-trafego"
        resp = redirect(destino, 303)
        resp.delete_cookie(GOOGLE_OAUTH_BIND_COOKIE, path=GOOGLE_OAUTH_CALLBACK_PATH)
        return resp

    @app.post("/conectores/registrar")
    def conectores_registrar_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        provedor = _uma(request.form, "provedor").strip().lower()
        modo_form = _uma(request.form, "modo_auth").strip().lower()
        if not modo_form:
            modo_form = "api_key" if provedor == "plausible_web" else "token_sistema"

        segredo: dict[str, Any] = {}
        cfg_pub: dict[str, Any] = {}

        if modo_form == "service_account":
            segredo["service_account_json"] = _uma(request.form, "service_account_json")
        elif modo_form == "api_key":
            segredo["api_key"] = _uma(request.form, "segredo_token")
            if _uma(request.form, "plausible_base_url").strip():
                cfg_pub["base_url"] = _uma(request.form, "plausible_base_url").strip()
        else:
            segredo["access_token"] = _uma(request.form, "segredo_token")

        try:
            registrar_conector(
                config,
                marca_id=int(marca["id"]),
                provedor=provedor,
                nome=_uma(request.form, "nome"),
                identificador_externo=_uma(request.form, "identificador_externo"),
                modo_auth=modo_form,
                segredo_payload=segredo,
                config_publica=cfg_pub,
                auto_sync=_uma(request.form, "auto_sync") == "1",
                username=g.sessao.username,
                clock=clock,
            )
        except ConectorConflitoErro as err:
            return (
                render_template(
                    "erro.html",
                    message=str(err),
                    back_url=f"/trafego?{urlencode({'marca': marca['slug']})}#conectores-trafego",
                    back_label="Voltar para Tráfego",
                ),
                409,
            )
        except ConectorErro as err:
            return render_template("erro.html", message=str(err)), 400

        return redirect(f"/trafego?{urlencode({'marca': marca['slug'], 'aviso': 'conector_salvo'})}#conectores-trafego", 303)

    @app.post("/conectores/<int:conector_id>/sincronizar")
    def conectores_sincronizar_route(conector_id: int):
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        try:
            sincronizar_conector(
                config,
                marca_slug=marca["slug"],
                conector_id=conector_id,
                transport=conector_transport,
                username=g.sessao.username,
                clock=clock,
            )
        except ConectorConflitoErro as err:
            return (
                render_template(
                    "erro.html",
                    message=str(err),
                    back_url=f"/trafego?{urlencode({'marca': marca['slug']})}#conectores-trafego",
                    back_label="Voltar para Tráfego",
                ),
                409,
            )
        except ConectorErro as err:
            return render_template("erro.html", message=str(err)), 400

        return redirect(f"/trafego?{urlencode({'marca': marca['slug'], 'aviso': 'conector_sincronizado'})}#conectores-trafego", 303)

    @app.post("/conectores/<int:conector_id>/remover")
    def conectores_remover_route(conector_id: int):
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        marca = obter_marca_por_slug(config.db_path, marca_slug)
        if not marca or not marca["ativa"] or not g.sessao.tem_marca(int(marca["id"])):
            abort(404)
        remover_conector(config.db_path, marca_id=int(marca["id"]), conector_id=conector_id)
        return redirect(f"/trafego?{urlencode({'marca': marca['slug'], 'aviso': 'conector_removido'})}#conectores-trafego", 303)

    MENSAGENS_SISTEMA = {
        "marca_criada": "Marca criada e liberada no seu perfil.",
        "marca_atualizada": "Marca atualizada.",
        "usuario_criado": "Conta criada com escopo configurado.",
        "usuario_atualizado": "Permissões atualizadas.",
    }

    @app.route("/ir/<codigo>", methods=["GET", "HEAD"])
    @app.route("/ir/<marca_slug>/<codigo>", methods=["GET", "HEAD"])
    def redirecionar_link_curto(codigo: str, marca_slug: str | None = None):
        resolvido = resolver_e_contar_clique_curto(
            config.db_path,
            codigo=codigo,
            marca_slug=marca_slug,
            user_agent=request.headers.get("User-Agent", ""),
            registrar_clique=(request.method == "GET"),
            clock=clock,
        )
        if not resolvido:
            abort(404)
        resp = redirect(resolvido["url_final"], 302)
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    # --- Estúdio (/estudio), direitos de mídia e revisão por link (/revisao/<token>) ---

    def _selar(texto: str) -> str:
        return hmac.digest(config.load_secrets()["session_hmac"].encode(), b"erro-na-tela:" + texto.encode(), "sha256").hex()

    def _erro_selado() -> str | None:
        """O endereço carrega a mensagem, mas só aparece a que o próprio painel escreveu."""
        texto = request.args.get("erro") or ""
        return texto if texto and hmac.compare_digest(_selar(texto), (request.args.get("selo") or "").encode("ascii", "replace").decode()) else None

    @app.get("/estudio")
    def estudio_page():
        return _tela_do_estudio(request.args)

    def _tela_do_estudio(pedido, *, erro: str | None = None, digitado: dict[str, Any] | None = None, enviadas: set[str] = frozenset()):
        """A tela, vazia, com um post para editar ou, se salvar deu erro, com o que a pessoa já tinha escrito."""
        marcas = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
        if not marcas:
            return render_template("erro.html", message="Nenhuma marca liberada para este usuário."), 403
        m_slug = (pedido.get("marca") or "").strip()
        marca_atual = next((m for m in marcas if m["slug"] == m_slug), None)
        if m_slug and not marca_atual:
            abort(404)
        marca_atual = marca_atual or marcas[0]

        lote_edit = None
        peca_edit = None
        lote_id_arg = (pedido.get("lote_id") or "").strip()
        peca_cod_arg = (pedido.get("peca") or pedido.get("codigo_peca") or "").strip()
        if eh_id(lote_id_arg):
            det = obter_detalhe_lote(config, g.sessao, int(lote_id_arg))
            if det and det["lote"]["marca_slug"] == marca_atual["slug"]:
                lote_edit = det["lote"]
                if peca_cod_arg:
                    alvo_p = next((x for x in det["pecas"] if x["codigo_peca"] == peca_cod_arg), None)
                    if alvo_p:
                        legs = alvo_p.get("legendas") or {}
                        arqs = alvo_p.get("arquivos") or []
                        peca_edit = {
                            **alvo_p,
                            "legenda_padrao": legs.get("padrao") or next(iter(legs.values()), ""),
                            "agendado_input": _hora_no_campo(alvo_p.get("agendado_para"), marca_atual["fuso_horario"]),
                            "preview_url": (
                                f"/lotes/{lote_edit['id']}/revisoes/{det['revisao']['id']}/pecas/{alvo_p['codigo_peca']}/arquivos/0"
                                if arqs
                                else ""
                            ),
                            "preview_is_video": bool(arqs and str(arqs[0].get("mime_type") or "").startswith("video/")),
                        }

        ativos = listar_ativos_marca(config, g.sessao, marca_atual["slug"])
        hora = pedido.get("hora") or ""
        campos = {
            "redes": ["instagram"],
            "agendado_input": f"{_hoje_local_date(clock) + dt.timedelta(days=1)}T{hora}" if re.fullmatch(r"\d{2}:\d{2}", hora) else "",
        } | (peca_edit or {}) | (digitado or {})
        if digitado:
            # A foto que chegou a entrar já está na galeria: fica marcada, para não precisar mandar de novo.
            campos["ativos_ids"] = [a["id"] for a in ativos if a["id"] in digitado["ativos_ids"] or a["sha256"] in enviadas]
        grade_3x3 = consultar_grade_3x3_instagram(config, g.sessao, marca_atual["slug"])
        horarios = sugerir_melhores_horarios_marca(config, g.sessao, marca_atual["slug"])
        msg_map = {
            "peca_salva": "Salvo. Nada foi publicado.",
            "direitos_salvos": "Direitos atualizados.",
        }
        return render_template(
            "estudio.html",
            sessao=g.sessao,
            marcas=marcas,
            marca_atual=marca_atual,
            lote_edit=lote_edit,
            peca_edit=peca_edit,
            campos=campos,
            digitado=bool(digitado),
            faltou_arquivo=bool(enviadas - {a["sha256"] for a in ativos}),
            ativos=ativos,
            miniaturas=_miniaturas(config.db_path, int(marca_atual["id"]), [a["sha256"] for a in ativos]),
            grade_3x3=grade_3x3,
            horarios=horarios,
            msg=msg_map.get(pedido.get("msg") or ""),
            erro=erro or _erro_selado(),
        )

    @app.post("/estudio/salvar")
    def estudio_salvar_route():
        marca_slug = _uma(request.form, "marca")
        uploads: list[tuple[str, bytes]] = []
        for fobj in request.files.getlist("arquivos"):
            if fobj and fobj.filename:
                data = fobj.read()
                if data:
                    uploads.append((fobj.filename, data))
        ids_dam = [int(v) for v in request.form.getlist("ativos_ids") if eh_id(v)]
        legs_rede: dict[str, str] = {}
        if _uma(request.form, "legenda_linkedin"):
            legs_rede["linkedin"] = _uma(request.form, "legenda_linkedin").replace("\r\n", "\n")
        if _uma(request.form, "legenda_shorts"):
            legs_rede["youtube-shorts"] = _uma(request.form, "legenda_shorts")

        marca = obter_marca_por_slug(config.db_path, marca_slug.strip().lower())
        try:
            # A pessoa digita no relógio da marca; o banco guarda em UTC.
            ag_iso = parse_agendado_para(_uma(request.form, "agendado_para"), marca["fuso_horario"] if marca else "")
            rec = salvar_peca_estudio(
                config,
                g.sessao,
                marca_slug=marca_slug,
                lote_codigo=_uma(request.form, "lote_codigo"),
                lote_nome=_uma(request.form, "lote_nome"),
                codigo_peca=_uma(request.form, "codigo_peca"),
                titulo=_uma(request.form, "titulo"),
                redes=request.form.getlist("redes"),
                # O navegador manda \r\n; guardar assim faria toda edição parecer mudança de texto.
                legenda_padrao=_uma(request.form, "legenda_padrao").replace("\r\n", "\n"),
                legendas_por_rede=legs_rede,
                primeiro_comentario=_uma(request.form, "primeiro_comentario"),
                formato=_uma(request.form, "formato"),
                pilar_editorial=_uma(request.form, "pilar_editorial"),
                gancho_tag=_uma(request.form, "gancho_tag"),
                evergreen=(_uma(request.form, "evergreen") == "1"),
                feito_com_ia=(_uma(request.form, "feito_com_ia") == "1"),
                agendado_para=ag_iso,
                status_direitos_dam=_uma(request.form, "status_direitos_dam") or "liberado",
                arquivos_upload=uploads,
                ativos_ids=ids_dam,
            )
        except EstudioAcessoNegadoErro as err:
            return render_template("erro.html", message=str(err)), 403
        except (EstudioErro, OrdemValidacaoErro) as err:
            digitado = {c: request.form.get(c, "") for c in (
                "titulo", "formato", "legenda_padrao", "primeiro_comentario", "pilar_editorial", "gancho_tag",
                "status_direitos_dam", "lote_codigo", "lote_nome",
            )} | {
                "redes": request.form.getlist("redes"), "legendas": legs_rede, "agendado_input": request.form.get("agendado_para", ""),
                "evergreen": request.form.get("evergreen") == "1", "feito_com_ia": request.form.get("feito_com_ia") == "1",
                "ativos_ids": ids_dam,
            }
            enviadas = {hashlib.sha256(dados).hexdigest() for _, dados in uploads}
            return _tela_do_estudio(request.form, erro=str(err), digitado=digitado, enviadas=enviadas), 400
        return redirect(f"/lotes/{rec['lote_id']}?aviso=importado", 303)

    @app.post("/estudio/ativos/<int:ativo_id>/direitos")
    def estudio_direitos_route(ativo_id: int):
        marca_slug = _uma(request.form, "marca")
        try:
            atualizar_direitos_ativo(
                config,
                g.sessao,
                ativo_id=ativo_id,
                status_direitos=_uma(request.form, "status_direitos"),
                titular_direitos=_uma(request.form, "titular_direitos"),
                expira_em=_uma(request.form, "expira_em") or None,
            )
        except EstudioAcessoNegadoErro as err:
            return render_template("erro.html", message=str(err)), 403
        except EstudioErro as err:
            return redirect("/estudio?" + urlencode({"marca": marca_slug, "erro": str(err), "selo": _selar(str(err))}), 303)
        return redirect("/estudio?" + urlencode({"marca": marca_slug, "msg": "direitos_salvos"}), 303)

    @app.post("/lotes/<int:lote_id>/links-revisao")
    def lote_criar_link_revisao_route(lote_id: int):
        try:
            ttl_horas = int(_uma(request.form, "ttl_horas") or "72")
        except ValueError:
            return render_template("erro.html", message="O prazo do link precisa ser um número inteiro de horas."), 400
        try:
            lnk = criar_link_revisao_externa(
                config,
                g.sessao,
                lote_id=lote_id,
                destinatario_nome=_uma(request.form, "destinatario_nome"),
                ttl_horas=ttl_horas,
                clock=clock,
            )
        except AcessoNegadoLoteErro as err:
            return render_template("erro.html", message=str(err)), 403
        except LoteErro as err:
            return render_template("erro.html", message=str(err)), 400
        # Só o identificador vai no endereço: o link inteiro ficaria no histórico e nos registros.
        return redirect(f"/lotes/{lote_id}?" + urlencode({"link_revisao": lnk["jti"]}) + "#link-revisao", 303)

    @app.post("/lotes/<int:lote_id>/links-revisao/<jti>/revogar")
    def lote_revogar_link_revisao_route(lote_id: int, jti: str):
        try:
            revogar_link_revisao_externa(config, g.sessao, lote_id=lote_id, jti=jti)
        except AcessoNegadoLoteErro as err:
            return render_template("erro.html", message=str(err)), 403
        except LoteErro as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect(f"/lotes/{lote_id}", 303)

    def _pagina_revisao(token: str, *, erro: str = "", texto: str = "", codigo: int = 200):
        try:
            ctx = consultar_contexto_revisao_externa(config, token, clock=clock)
        except RevisaoExternaErro as err:
            return render_template("erro.html", message=str(err)), 403
        mensagens = {
            "pedir_ajuste": "Pedido enviado. O post não sai até alguém da equipe aprovar de novo.",
            "comentario": "Comentário enviado.",
        }
        return render_template(
            "revisao_externa.html",
            token=token,
            ctx=ctx,
            csrf_ext=csrf_revisao_externa(config, token),
            msg=mensagens.get(request.args.get("msg") or ""),
            erro=erro,
            texto=texto,
            peca_do_erro=_uma(request.form, "codigo_peca") if erro else "",
        ), codigo

    @app.get("/revisao/<token>")
    def revisao_externa_page(token: str):
        return _pagina_revisao(token)

    @app.post("/revisao/<token>/decidir")
    def revisao_externa_decidir_route(token: str):
        csrf_env = _uma(request.form, "csrf_token")
        csrf_esp = csrf_revisao_externa(config, token)
        if not csrf_env or not hmac.compare_digest(csrf_env.encode(), csrf_esp.encode()):
            abort(403)
        try:
            res = registrar_interacao_revisao_externa(
                config,
                token,
                acao=_uma(request.form, "acao"),
                codigo_peca=_uma(request.form, "codigo_peca"),
                texto=_uma(request.form, "texto"),
                timestamp_str=_uma(request.form, "timestamp_str"),
                clock=clock,
            )
        except RevisaoExternaErro as err:
            return render_template("erro.html", message=str(err)), 403
        except LoteErro as err:
            return _pagina_revisao(token, erro=str(err), texto=_uma(request.form, "texto"), codigo=400)
        return redirect(f"/revisao/{token}?" + urlencode({"msg": res["acao"]}), 303)

    @app.get("/revisao/<token>/midia/<codigo_peca>/<int:indice>")
    def revisao_externa_midia_route(token: str, codigo_peca: str, indice: int):
        try:
            caminho, mime = resolver_midia_revisao_externa(
                config, token, codigo_peca=codigo_peca, indice=indice, clock=clock
            )
        except RevisaoExternaErro:
            abort(404)
        return _stream_file_with_range(caminho, mime, caminho.name, as_attachment=False)

    # --- Ritmo do orçamento ---

    @app.post("/trafego/orcamento")
    def trafego_salvar_orcamento_route():
        marca_slug = _uma(request.form, "marca")
        teto_raw = _uma(request.form, "teto_cpa_reais")
        try:
            salvar_orcamento_mensal(
                config,
                g.sessao,
                marca_slug=marca_slug,
                mes_ref=_uma(request.form, "mes_ref"),
                orcamento_reais=float(_uma(request.form, "orcamento_reais") or "0"),
                teto_cpa_reais=float(teto_raw) if teto_raw else None,
            )
        except PermissionError as err:
            return render_template("erro.html", message=str(err)), 403
        except ValueError as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect("/trafego?" + urlencode({"marca": marca_slug, "aviso": "orcamento_salvo"}), 303)

    # --- Sistema: marcas, equipe e auditoria ---

    @app.get("/sistema")
    def sistema_page():
        _exigir_administrador()
        painel = consultar_painel_sistema(
            config,
            g.sessao,
            filtro_tipo=request.args.get("tipo") or "todos",
            filtro_usuario=request.args.get("usuario") or "",
            filtro_evento=request.args.get("evento") or "",
            clock=clock,
        )
        aviso = MENSAGENS_SISTEMA.get(request.args.get("aviso") or "")
        return render_template("sistema.html", sessao=g.sessao, painel=painel, aviso_sistema=aviso)

    @app.post("/sistema/avisos/responder")
    def sistema_responder_aviso_route():
        _exigir_administrador()
        responder_aviso_de_senha(config.db_path, g.sessao, _uma(request.form, "aviso"))
        return redirect("/", 303)

    @app.post("/sistema/marcas")
    def sistema_criar_marca_route():
        _exigir_administrador()
        try:
            criar_marca_sistema(
                config,
                g.sessao,
                slug=_uma(request.form, "slug"),
                nome=_uma(request.form, "nome"),
                fuso_horario=_uma(request.form, "fuso_horario") or "America/Sao_Paulo",
            )
        except (SistemaErro, SistemaAcessoNegadoErro) as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect("/sistema?aviso=marca_criada#marcas", 303)

    @app.post("/sistema/marcas/<slug>/atualizar")
    def sistema_atualizar_marca_route(slug: str):
        _exigir_administrador()
        ativa_raw = _uma(request.form, "ativa")
        ativa_val = None if ativa_raw == "" else (ativa_raw == "1")
        try:
            atualizar_marca_sistema(
                config,
                g.sessao,
                slug=slug,
                nome=_uma(request.form, "nome") or None,
                fuso_horario=_uma(request.form, "fuso_horario") or None,
                ativa=ativa_val,
                idioma=_uma(request.form, "idioma") if "idioma" in request.form else None,
            )
        except (SistemaErro, SistemaAcessoNegadoErro) as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect("/sistema?aviso=marca_atualizada#marcas", 303)

    @app.post("/sistema/usuarios")
    def sistema_criar_usuario_route():
        _exigir_administrador()
        marcas_sel = [m.strip() for m in request.form.getlist("marcas") if m.strip()]
        try:
            criar_usuario_sistema(
                config,
                g.sessao,
                username=_uma(request.form, "username"),
                nome=_uma(request.form, "nome"),
                senha=_uma(request.form, "senha"),
                papel=_uma(request.form, "papel") or "editor",
                marcas_slugs=marcas_sel,
                administrador=_uma(request.form, "administrador") == "1",
            )
        except (SistemaErro, SistemaAcessoNegadoErro) as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect("/sistema?aviso=usuario_criado#equipe", 303)

    @app.post("/sistema/usuarios/<int:usuario_id>/atualizar")
    def sistema_atualizar_usuario_route(usuario_id: int):
        _exigir_administrador()
        marcas_sel = [m.strip() for m in request.form.getlist("marcas") if m.strip()]
        ativo_flag = _uma(request.form, "ativo") == "1"
        try:
            atualizar_usuario_sistema(
                config,
                g.sessao,
                alvo_usuario_id=usuario_id,
                papel=_uma(request.form, "papel") or None,
                ativo=ativo_flag,
                marcas_slugs=marcas_sel,
                administrador=_uma(request.form, "administrador") == "1",
                clock=clock,
            )
        except (SistemaErro, SistemaAcessoNegadoErro) as err:
            return render_template("erro.html", message=str(err)), 400
        return redirect("/sistema?aviso=usuario_atualizado#equipe", 303)

    @app.get("/minha-senha")
    def minha_senha_page():
        trocada = request.args.get("aviso") == "senha_atualizada"
        return render_template("minha_senha.html", sessao=g.sessao, trocada=trocada, erro=None)

    @app.post("/minha-senha")
    def minha_senha_route():
        try:
            novo_token = alterar_minha_senha_sistema(
                config,
                g.sessao,
                senha_atual=_uma(request.form, "senha_atual"),
                nova_senha=_uma(request.form, "nova_senha"),
                ip=_client_ip(),
                user_agent=request.headers.get("User-Agent", ""),
                clock=clock,
            )
        except LoginBloqueado as err:
            return render_template("minha_senha.html", sessao=g.sessao, trocada=False, erro=str(err)), 429
        except SistemaErro as err:
            return render_template("minha_senha.html", sessao=g.sessao, trocada=False, erro=str(err)), 400
        resp = redirect("/minha-senha?aviso=senha_atualizada", 303)
        _set_cookie(resp, novo_token)
        return resp

    @app.post("/relatorios/perfil-social")
    def relatorios_perfil_social_route():
        if not g.sessao.pode_importar:
            abort(403)
        marca_slug = _uma(request.form, "marca").strip()
        conta_raw = _uma(request.form, "conta_id").strip()
        if not eh_id(conta_raw):
            return render_template("erro.html", message="Conta social inválida."), 400
        try:
            registrar_metrica_conta_diaria(
                config,
                g.sessao,
                conta_id=int(conta_raw),
                data=_uma(request.form, "data") or None,
                seguidores=_uma(request.form, "seguidores"),
                alcance_perfil=_uma(request.form, "alcance_perfil"),
                visitas_perfil=_uma(request.form, "visitas_perfil"),
                cliques_bio=_uma(request.form, "cliques_bio"),
                origem="manual_web",
                clock=clock,
            )
        except MetricaAcessoNegadoErro:
            abort(403)
        except MetricaErro as err:
            return render_template("erro.html", message=str(err)), 400
        qs = urlencode({"marca": marca_slug, "aviso": "perfil_salvo"}) if marca_slug else urlencode({"aviso": "perfil_salvo"})
        return redirect(f"/relatorios?{qs}#perfil-social", 303)

    # --- Operação de Campanhas Meta Ads (/anuncios) ---

    def _erro_anuncio_resp(err: Exception, *, back_url: str = "/anuncios", back_label: str = "Voltar para Anúncios Meta"):
        if isinstance(err, AnuncioNaoEncontradoErro):
            abort(404)
        if isinstance(err, AnuncioAcessoNegadoErro):
            return render_template("erro.html", message=str(err), back_url=back_url, back_label=back_label), 403
        if isinstance(err, AnuncioConflitoErro):
            return render_template("erro.html", message=str(err), back_url=back_url, back_label=back_label), 409
        return render_template("erro.html", message=str(err), back_url=back_url, back_label=back_label), 400

    @app.get("/anuncios")
    def anuncios_pagina():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        try:
            painel = consultar_painel_anuncios(
                config,
                g.sessao,
                marca_slug=filtro_marca,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err)
        return render_template(
            "anuncios.html",
            sessao=g.sessao,
            painel=painel,
            aviso=MENSAGENS_ANUNCIOS.get(request.args.get("aviso") or ""),
            aviso_extra=None,
            erro=None,
        )

    @app.get("/anuncios/cobranca")
    def anuncios_cobranca_pagina():
        from app.ads_painel_conta import consultar_cobranca
        from app.ads_cobranca import rotulo_reais
        slug = (request.args.get("marca") or "").strip()
        try:
            v = consultar_cobranca(config, g.sessao, slug, api_factory=meta_ads_api_factory, transport=meta_ads_transport)
        except (AnuncioMetaErro, AnuncioAcessoNegadoErro, AnuncioNaoEncontradoErro) as err:
            return _erro_anuncio_resp(err)
        valores = [("Saldo da conta", rotulo_reais(v["balance"]), "Saldo informado pela Meta, sem detalhamento de fatura."),
                   ("Gasto acumulado", rotulo_reais(v["amount_spent"]), "Total da conta, não o valor a pagar."),
                   ("Limite da conta", ("Sem limite cadastrado" if v["spend_cap"] == 0 else rotulo_reais(v["spend_cap"])), "Limite cadastrado na Meta, não o orçamento de uma campanha.")]
        resposta = app.make_response(render_template("anuncios_cobranca.html", marca=slug, valores=valores, sessao=g.sessao))
        resposta.headers["Cache-Control"] = "private, no-store"
        return resposta

    @app.get("/anuncios/ativos")
    def anuncios_ativos_pagina():
        from app.ads_painel_conta import catalogo_conta
        slug = (request.args.get("marca") or "").strip()
        try:
            paginas = catalogo_conta(config, g.sessao, slug, api_factory=meta_ads_api_factory, transport=meta_ads_transport)
            central = obter_configuracao_escrita_publica(config, g.sessao, marca_slug=slug)
        except (AnuncioMetaErro, AnuncioAcessoNegadoErro, AnuncioNaoEncontradoErro) as err:
            return _erro_anuncio_resp(err)
        return render_template("anuncios_ativos.html", marca=slug, paginas=paginas, central=central, sessao=g.sessao)

    @app.get("/api/anuncios/config")
    def api_anuncios_config():
        marca_slug = (request.args.get("marca") or "").strip()
        if not marca_slug:
            marcas_u = listar_marcas_usuario(config.db_path, g.sessao.usuario_id)
            if not marcas_u:
                return jsonify({"error": "sem_marca"}), 404
            marca_slug = str(marcas_u[0]["slug"])
        try:
            dados = obter_configuracao_escrita_publica(config, g.sessao, marca_slug=marca_slug)
        except AnuncioNaoEncontradoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except AnuncioAcessoNegadoErro as err:
            return jsonify({"error": str(err)}), 403
        except AnuncioMetaErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(dados)

    @app.get("/api/anuncios/painel")
    def api_anuncios_painel():
        filtro_marca = (request.args.get("marca") or "").strip() or None
        try:
            painel = consultar_painel_anuncios(config, g.sessao, marca_slug=filtro_marca, clock=clock)
        except AnuncioNaoEncontradoErro:
            return jsonify({"error": "marca_nao_encontrada"}), 404
        except AnuncioMetaErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(painel)

    @app.get("/anuncios/midia/<marca_slug>/<int:midia_id>")
    def anuncios_midia_route(marca_slug: str, midia_id: int):
        try:
            caminho, meta = resolver_midia_anuncio(config, g.sessao, marca_slug=marca_slug, midia_id=midia_id)
        except AnuncioNaoEncontradoErro:
            abort(404)
        mime = str(meta["mime_type"])
        if mime not in ("image/png", "image/jpeg", "image/webp", "video/mp4", "video/quicktime"):
            abort(404)
        return _stream_file_with_range(caminho, mime, str(meta["nome_arquivo"]), as_attachment=False)

    @app.post("/anuncios/credencial")
    def anuncios_salvar_credencial_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else "/anuncios"
        try:
            salvar_credencial_escrita_meta(
                config,
                g.sessao,
                marca_dona_slug=marca_slug,
                conta_id=_uma(request.form, "conta_id"),
                access_token=_uma(request.form, "access_token"),
                nome=_uma(request.form, "nome"),
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        return redirect(f"/anuncios?{urlencode({'marca': marca_slug, 'aviso': 'credencial_salva'})}#gateway-central", 303)

    @app.post("/anuncios/credencial/testar")
    def anuncios_testar_credencial_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else "/anuncios"
        try:
            testar_credencial_escrita_meta(
                config,
                g.sessao,
                marca_dona_slug=marca_slug,
                conta_id=_uma(request.form, "conta_id"),
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        return redirect(f"/anuncios?{urlencode({'marca': marca_slug, 'aviso': 'credencial_testada'})}#gateway-central", 303)

    @app.post("/anuncios/credencial/desautorizar")
    def anuncios_desautorizar_credencial_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else "/anuncios"
        try:
            res = desautorizar_credencial_escrita_meta(
                config,
                g.sessao,
                marca_dona_slug=marca_slug,
                conta_id=_uma(request.form, "conta_id"),
                confirmar_desautorizacao=_uma(request.form, "confirmar_desautorizacao") == "1",
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        aviso_cod = (
            "credencial_desautorizada_com_ativas"
            if int(res.get("campanhas_ativas_no_momento") or 0) > 0
            else "credencial_desautorizada"
        )
        return redirect(f"/anuncios?{urlencode({'marca': marca_slug, 'aviso': aviso_cod})}#gateway-central", 303)

    @app.post("/anuncios/paginas/vincular")
    def anuncios_vincular_pagina_route():
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else "/anuncios"
        try:
            resultado = vincular_pagina_produto(
                config,
                g.sessao,
                marca_dona_slug=marca_slug,
                conta_id=_uma(request.form, "conta_id"),
                marca_produto_slug=_uma(request.form, "marca_produto"),
                pagina_id=_uma(request.form, "pagina_id"),
                pagina_nome=_uma(request.form, "pagina_nome"),
                api_factory=meta_ads_api_factory, transport=meta_ads_transport,
                instagram_id=_uma(request.form, "instagram_id"),
                instagram_handle=_uma(request.form, "instagram_handle"),
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        aviso = "pagina_vinculada_ig_pendente" if resultado.get("instagram_pendente") else "pagina_vinculada"
        return redirect(f"/anuncios?{urlencode({'marca': marca_slug, 'aviso': aviso})}#gateway-central", 303)

    @app.post("/anuncios/paginas/<int:vinculo_id>/desvincular")
    def anuncios_desvincular_pagina_route(vinculo_id: int):
        _exigir_aprovador()
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#gateway-central" if marca_slug else "/anuncios"
        try:
            desvincular_pagina_produto(
                config,
                g.sessao,
                marca_dona_slug=marca_slug,
                vinculo_id=vinculo_id,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        return redirect(f"/anuncios?{urlencode({'marca': marca_slug, 'aviso': 'pagina_desvinculada'})}#gateway-central", 303)

    @app.post("/anuncios/criar")
    def anuncios_criar_route():
        if not g.sessao.pode_editar:
            abort(403)
        marca_slug = _uma(request.form, "marca").strip()
        back_url = f"/anuncios?{urlencode({'marca': marca_slug})}#novo-rascunho" if marca_slug else "/anuncios"
        try:
            url_remota_bloqueada = (
                _uma(request.form, "midia_url")
                or _uma(request.form, "v1_midia_url")
                or _uma(request.form, "v2_midia_url")
            )
            if url_remota_bloqueada.strip():
                raise AnuncioMetaErro(
                    "Importação por URL externa não é permitida. Envie o arquivo real de imagem ou vídeo."
                )

            variantes_payload: list[dict[str, Any]] = []
            for idx_v in (1, 2):
                f_midia = request.files.get(f"v{idx_v}_midia")
                if idx_v == 1 and (f_midia is None or not f_midia.filename):
                    raise AnuncioMetaErro("Envie o arquivo real de criativo (imagem ou vídeo) da variante 1.")
                if f_midia is None or not f_midia.filename:
                    continue
                raw_midia = f_midia.read()
                f_capa = request.files.get(f"v{idx_v}_capa")
                capa_nome = f_capa.filename if (f_capa and f_capa.filename) else None
                capa_bytes = f_capa.read() if (f_capa and f_capa.filename) else None
                midia_reg = registrar_midia_anuncio(
                    config,
                    g.sessao,
                    marca_slug=marca_slug,
                    nome_arquivo=f_midia.filename or f"criativo-{idx_v}",
                    data=raw_midia,
                    capa_nome=capa_nome,
                    capa_bytes=capa_bytes,
                    clock=clock,
                )
                variantes_payload.append(
                    {
                        "nome": _uma(request.form, f"v{idx_v}_nome") or tr("Criativo {idx_v}", idx_v=f"{idx_v:02d}"),
                        "mensagem": _uma(request.form, f"v{idx_v}_mensagem"),
                        "titulo": _uma(request.form, f"v{idx_v}_titulo"),
                        "cta": _uma(request.form, f"v{idx_v}_cta") or "LEARN_MORE",
                        "midia_id": int(midia_reg["id"]),
                        "capa_midia_id": midia_reg["capa_midia_id"],
                    }
                )

            orc_centavos = parse_orcamento_reais_para_centavos(_uma(request.form, "orcamento_reais"))
            pv_raw = _uma(request.form, "pagina_vinculo_id").strip()
            pv_id = int(pv_raw) if eh_id(pv_raw) else None

            res = criar_rascunho_campanha(
                config,
                g.sessao,
                marca_slug=marca_slug,
                nome=_uma(request.form, "nome"),
                objetivo=_uma(request.form, "objetivo"),
                url_destino=_uma(request.form, "url_destino"),
                orcamento_centavos=orc_centavos,
                inicio=_uma(request.form, "inicio"),
                fim=_uma(request.form, "fim"),
                variantes=variantes_payload,
                pagina_vinculo_id=pv_id,
                paises=_uma(request.form, "paises") or "BR",
                idade_min=int(_uma(request.form, "idade_min") or 18),
                idade_max=int(_uma(request.form, "idade_max") or 65),
                pixel_id=_uma(request.form, "pixel_id"),
                evento=_uma(request.form, "evento"),
                app_id=_uma(request.form, "app_id"),
                loja_url=_uma(request.form, "loja_url"),
                categoria_especial=_uma(request.form, "categoria_especial") or SEM_RESPOSTA_CATEGORIA,
                publico=_uma(request.form, "publico"),
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url)
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url)
        return redirect(f"/anuncios/{res['campanha_id']}?aviso=rascunho_criado", 303)

    @app.get("/anuncios/<int:campanha_id>")
    def anuncio_detalhe_pagina(campanha_id: int):
        try:
            detalhe = obter_detalhe_campanha(config, g.sessao, campanha_id=campanha_id, clock=clock)
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err)
        return render_template(
            "anuncio_detalhe.html",
            sessao=g.sessao,
            detalhe=detalhe,
            aviso=MENSAGENS_ANUNCIOS.get(request.args.get("aviso") or ""),
            erro=None,
        )

    @app.get("/api/anuncios/<int:campanha_id>")
    def api_anuncio_detalhe(campanha_id: int):
        try:
            detalhe = obter_detalhe_campanha(config, g.sessao, campanha_id=campanha_id, clock=clock)
        except AnuncioNaoEncontradoErro:
            return jsonify({"error": "campanha_nao_encontrada"}), 404
        except AnuncioAcessoNegadoErro as err:
            return jsonify({"error": str(err)}), 403
        except AnuncioMetaErro as err:
            return jsonify({"error": str(err)}), 400
        return jsonify(detalhe)

    @app.post("/anuncios/<int:campanha_id>/editar")
    def anuncio_editar_route(campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        back_url = f"/anuncios/{campanha_id}"
        try:
            orc_raw = _uma(request.form, "orcamento_reais").strip()
            orc_centavos = parse_orcamento_reais_para_centavos(orc_raw) if orc_raw else None
            pv_raw = _uma(request.form, "pagina_vinculo_id").strip()
            pv_id = int(pv_raw) if eh_id(pv_raw) else None
            imin_raw = _uma(request.form, "idade_min").strip()
            imax_raw = _uma(request.form, "idade_max").strip()
            res = editar_campanha_criar_revisao(
                config,
                g.sessao,
                campanha_id=campanha_id,
                nome=_uma(request.form, "nome") if "nome" in request.form else None,
                objetivo=_uma(request.form, "objetivo") if "objetivo" in request.form else None,
                url_destino=_uma(request.form, "url_destino") if "url_destino" in request.form else None,
                orcamento_centavos=orc_centavos,
                inicio=_uma(request.form, "inicio") if "inicio" in request.form else None,
                fim=_uma(request.form, "fim") if "fim" in request.form else None,
                pagina_vinculo_id=pv_id,
                paises=_uma(request.form, "paises") if "paises" in request.form else None,
                idade_min=int(imin_raw) if imin_raw else None,
                idade_max=int(imax_raw) if imax_raw else None,
                pixel_id=_uma(request.form, "pixel_id") if "pixel_id" in request.form else None,
                evento=_uma(request.form, "evento") if "evento" in request.form else None,
                app_id=_uma(request.form, "app_id") if "app_id" in request.form else None,
                loja_url=_uma(request.form, "loja_url") if "loja_url" in request.form else None,
                categoria_especial=_uma(request.form, "categoria_especial") if "categoria_especial" in request.form else None,
                publico=_uma(request.form, "publico") if "publico" in request.form else None,
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url, back_label="Voltar para a campanha")
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "revisao_sem_alteracao" if res.get("idempotente") else "revisao_salva"
        return redirect(f"/anuncios/{campanha_id}?aviso={aviso_cod}", 303)

    @app.post("/anuncios/<int:campanha_id>/variantes/adicionar")
    def anuncio_adicionar_variante_route(campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        back_url = f"/anuncios/{campanha_id}"
        try:
            detalhe = obter_detalhe_campanha(config, g.sessao, campanha_id=campanha_id, clock=clock)
            f_midia = request.files.get("midia")
            if f_midia is None or not f_midia.filename:
                raise AnuncioMetaErro("Envie o arquivo real de imagem ou vídeo para a nova variante.")
            f_capa = request.files.get("capa")
            midia_reg = registrar_midia_anuncio(
                config,
                g.sessao,
                marca_slug=str(detalhe["marca"]["slug"]),
                nome_arquivo=f_midia.filename,
                data=f_midia.read(),
                capa_nome=f_capa.filename if (f_capa and f_capa.filename) else None,
                capa_bytes=f_capa.read() if (f_capa and f_capa.filename) else None,
                url_remota_bloqueada=_uma(request.form, "midia_url"),
                clock=clock,
            )
            adicionar_variante_rascunho(
                config,
                g.sessao,
                campanha_id=campanha_id,
                nome=_uma(request.form, "nome") or tr("Nova variante"),
                mensagem=_uma(request.form, "mensagem"),
                titulo=_uma(request.form, "titulo"),
                cta=_uma(request.form, "cta") or "LEARN_MORE",
                midia_id=int(midia_reg["id"]),
                capa_midia_id=midia_reg["capa_midia_id"],
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=variante_adicionada#criativos-revisao", 303)

    @app.post("/anuncios/<int:campanha_id>/variantes/<int:variante_id>/remover")
    def anuncio_remover_variante_route(campanha_id: int, variante_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        back_url = f"/anuncios/{campanha_id}"
        try:
            remover_variante_rascunho(
                config, g.sessao, campanha_id=campanha_id, variante_id=variante_id, clock=clock
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=variante_removida#criativos-revisao", 303)

    @app.post("/anuncios/<int:campanha_id>/aprovar")
    def anuncio_aprovar_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            orc_c = int(_uma(request.form, "orcamento_centavos") or 0)
            v_cnt = int(_uma(request.form, "variantes_count") or 0)
            res = aprovar_operacao_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                acao=_uma(request.form, "acao"),
                marca_slug=_uma(request.form, "marca_slug"),
                conta_id=_uma(request.form, "conta_id"),
                conta_ref_hash=_uma(request.form, "conta_ref_hash"),
                orcamento_centavos=orc_c,
                inicio_iso=_uma(request.form, "inicio_iso"),
                fim_iso=_uma(request.form, "fim_iso"),
                variantes_count=v_cnt,
                confirmar_explicitamente=_uma(request.form, "confirmar_explicitamente") == "1",
                confirmacao_texto=_uma(request.form, "confirmacao_texto"),
                confirmar_publico_meta=_uma(request.form, "confirmar_publico_meta") == "1",
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url, back_label="Voltar para a campanha")
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        aviso_cod = "aprovacao_existente" if res.get("idempotente") else "aprovacao_registrada"
        return redirect(f"/anuncios/{campanha_id}?aviso={aviso_cod}#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/publicar-pausada")
    def anuncio_publicar_pausada_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            ap_raw = _uma(request.form, "aprovacao_id").strip()
            ap_id = int(ap_raw) if eh_id(ap_raw) else None
            publicar_campanha_pausada(
                config,
                g.sessao,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                aprovacao_id=ap_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url, back_label="Voltar para a campanha")
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=publicada_pausada#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/aplicar-ajuste")
    def anuncio_aplicar_ajuste_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            ap_raw = _uma(request.form, "aprovacao_id").strip()
            ap_id = int(ap_raw) if eh_id(ap_raw) else None
            aplicar_ajuste_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                aprovacao_id=ap_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url, back_label="Voltar para a campanha")
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=ajuste_aplicado#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/ativar")
    def anuncio_ativar_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            rev_id = int(_uma(request.form, "revisao_id") or 0)
            ap_raw = _uma(request.form, "aprovacao_id").strip()
            ap_id = int(ap_raw) if eh_id(ap_raw) else None
            ativar_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                revisao_id=rev_id,
                fingerprint_sha256=_uma(request.form, "fingerprint_sha256"),
                aprovacao_id=ap_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except ValueError as err:
            return _erro_anuncio_resp(AnuncioMetaErro(str(err)) if not isinstance(err, AnuncioMetaErro) else err, back_url=back_url, back_label="Voltar para a campanha")
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=campanha_ativada#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/pausar")
    def anuncio_pausar_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            pausar_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=campanha_pausada#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/inspecionar")
    def anuncio_inspecionar_route(campanha_id: int):
        _exigir_aprovador()
        back_url = f"/anuncios/{campanha_id}"
        try:
            res = inspecionar_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        resolvido = res.get("ok") and res.get("status_local") != "pendente_conciliacao"
        aviso_cod = "inspecao_ok" if resolvido else "inspecao_divergencia"
        return redirect(f"/anuncios/{campanha_id}?aviso={aviso_cod}{'#governanca-acoes' if resolvido else ''}", 303)

    @app.post("/anuncios/<int:campanha_id>/encerrar")
    def anuncio_encerrar_route(campanha_id: int):
        _exigir_aprovador()
        try:
            encerrar_campanha_interrompida(
                config, g.sessao, campanha_id=campanha_id,
                api_factory=meta_ads_api_factory, transport=meta_ads_transport, clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=f"/anuncios/{campanha_id}", back_label="Voltar para o anúncio")
        return redirect(f"/anuncios/{campanha_id}?aviso=criacao_encerrada", 303)

    @app.post("/anuncios/<int:campanha_id>/aceitar-botao")
    def anuncio_aceitar_botao_route(campanha_id: int):
        _exigir_aprovador()
        try:
            aceitar_botao_trocado(
                config,
                g.sessao,
                campanha_id=campanha_id,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=f"/anuncios/{campanha_id}", back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=botao_aceito#governanca-acoes", 303)

    @app.post("/anuncios/<int:campanha_id>/insights")
    def anuncio_insights_route(campanha_id: int):
        if not g.sessao.pode_editar:
            abort(403)
        back_url = f"/anuncios/{campanha_id}"
        try:
            consultar_insights_campanha(
                config,
                g.sessao,
                campanha_id=campanha_id,
                inicio=_uma(request.form, "inicio").strip() or None,
                fim=_uma(request.form, "fim").strip() or None,
                api_factory=meta_ads_api_factory,
                transport=meta_ads_transport,
                clock=clock,
            )
        except (AnuncioNaoEncontradoErro, AnuncioAcessoNegadoErro, AnuncioConflitoErro, AnuncioMetaErro) as err:
            return _erro_anuncio_resp(err, back_url=back_url, back_label="Voltar para a campanha")
        return redirect(f"/anuncios/{campanha_id}?aviso=insights_atualizados#insights-anuncios", 303)

    # --- Operação de Campanhas Google Ads e TikTok Ads (/anuncios/google, /anuncios/tiktok) ---
    from app.web_anuncios_canais import registrar_rotas_anuncios_canais

    registrar_rotas_anuncios_canais(
        app,
        config,
        clock=clock,
        google_ads_factory=google_ads_factory,
        tiktok_ads_factory=tiktok_ads_factory,
    )

    from app.web_casa import registrar_rotas_casa

    registrar_rotas_casa(app, config, clock=clock)

    # --- Tratamento de erros ---

    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(429)
    @app.errorhandler(503)
    def _failure(err):
        messages = {
            403: "Seu acesso não tem permissão para esta ação. Volte aos posts ou fale com o administrador.",
            404: "Esta página não existe ou não é sua. Confira o endereço ou abra a lista de posts.",
            429: "Muitas tentativas seguidas. Aguarde 15 minutos antes de tentar de novo.",
            503: "O painel está temporariamente indisponível. Aguarde um instante e atualize a página.",
        }
        return render_template("erro.html", message=messages[err.code]), err.code

    @app.errorhandler(OverflowError)
    @app.errorhandler(InvalidOperation)
    def _numero_impossivel(_err):
        return render_template("erro.html", message="Um dos números deste pedido não é válido. Volte e confira."), 400

    from app.ads_canais_oauth_web import registrar as registrar_consentimento_ads
    retornar_consent_ads = registrar_consentimento_ads(app, config, clock)
    registrar_porta_agente(app, config, clock)

    return app
