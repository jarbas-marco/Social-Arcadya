"""Camada SQLite (WAL + foreign keys) do social-arcadya."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

_ORDENS_ENVIO_SQL = """
CREATE TABLE IF NOT EXISTS ordens_envio (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    peca_id INTEGER NOT NULL REFERENCES lote_pecas(id) ON DELETE CASCADE,
    conta_id INTEGER NOT NULL REFERENCES contas_sociais(id) ON DELETE RESTRICT,
    rede_slug TEXT NOT NULL,
    modo TEXT NOT NULL CHECK (modo IN ('automatico', 'manual_assistido')),
    status TEXT NOT NULL DEFAULT 'intencao'
        CHECK (status IN (
            'intencao', 'reservada', 'aceita', 'publicada',
            'falhou', 'bloqueada', 'incerta', 'atrasado_decisao', 'cancelada', 'removida', 'substituida'
        )),
    agendado_para TEXT,
    autorizado_por_usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    agendamento_local INTEGER NOT NULL DEFAULT 0 CHECK (agendamento_local IN (0, 1)),
    autorizado_por_username TEXT NOT NULL,
    autorizado_em TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    opcoes_json TEXT NOT NULL DEFAULT '{}',
    postiz_post_id TEXT,
    rede_post_id TEXT,
    rede_url TEXT,
    publicada_em TEXT,
    conteiner_id TEXT,
    conteiner_visto_em TEXT,
    detalhe TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
)
"""
_INDICES_ORDENS_ENVIO = (
    "CREATE INDEX IF NOT EXISTS idx_ordens_envio_marca_status ON ordens_envio(marca_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_ordens_envio_agenda ON ordens_envio(agendado_para)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ordens_postiz_post_id"
    " ON ordens_envio(postiz_post_id) WHERE postiz_post_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_ordens_peca_revisao_conta_vigente"
    " ON ordens_envio(peca_id, revisao_id, conta_id) WHERE status NOT IN ('removida', 'substituida')",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS marcas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    nome TEXT NOT NULL,
    fuso_horario TEXT NOT NULL DEFAULT 'America/Sao_Paulo',
    ativa INTEGER NOT NULL DEFAULT 1 CHECK (ativa IN (0, 1)),
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    nome TEXT NOT NULL,
    senha_hash TEXT NOT NULL,
    papel TEXT NOT NULL CHECK (papel IN ('leitura', 'editor', 'aprovador')),
    administrador INTEGER NOT NULL DEFAULT 0 CHECK (administrador IN (0, 1)),
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usuario_marcas (
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    criado_em TEXT NOT NULL,
    PRIMARY KEY (usuario_id, marca_id)
);

CREATE TABLE IF NOT EXISTS sessoes (
    id TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL,
    familia TEXT NOT NULL,
    iniciada_em INTEGER NOT NULL,
    criado_em INTEGER NOT NULL,
    atualizado_em INTEGER NOT NULL,
    expira_em INTEGER NOT NULL,
    revogada_em INTEGER,
    rotacionada_ate INTEGER,
    ip_hmac TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessoes_usuario ON sessoes(usuario_id);
CREATE INDEX IF NOT EXISTS idx_sessoes_expira ON sessoes(expira_em);
CREATE INDEX IF NOT EXISTS idx_sessoes_familia ON sessoes(familia);

CREATE TABLE IF NOT EXISTS tentativas_login (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    escopo TEXT NOT NULL,
    chave TEXT NOT NULL,
    criado_em INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tentativas_chave ON tentativas_login(escopo, chave, criado_em);

CREATE TABLE IF NOT EXISTS auditoria_auth (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quando TEXT NOT NULL,
    evento TEXT NOT NULL,
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL,
    ip_hmac TEXT NOT NULL DEFAULT '',
    detalhe TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auditoria_auth_quando ON auditoria_auth(quando DESC);

CREATE TABLE IF NOT EXISTS lotes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    codigo TEXT NOT NULL,
    semana TEXT NOT NULL DEFAULT '',
    nome TEXT NOT NULL,
    resumo TEXT NOT NULL DEFAULT '',
    revisao_atual_id INTEGER,
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    UNIQUE (marca_id, codigo)
);
CREATE INDEX IF NOT EXISTS idx_lotes_marca ON lotes(marca_id);

CREATE TABLE IF NOT EXISTS lote_revisoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    numero INTEGER NOT NULL,
    rotulo TEXT NOT NULL,
    manifesto_hash TEXT NOT NULL,
    manifesto_json TEXT NOT NULL,
    origem_revisao TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'aguardando_decisao'
        CHECK (status IN ('aguardando_decisao', 'aprovado', 'ajuste_solicitado', 'aprovado_para_publicar')),
    criado_em TEXT NOT NULL,
    UNIQUE (lote_id, numero),
    UNIQUE (lote_id, manifesto_hash)
);
CREATE INDEX IF NOT EXISTS idx_lote_revisoes_lote ON lote_revisoes(lote_id);

CREATE TABLE IF NOT EXISTS lote_pecas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    codigo_peca TEXT NOT NULL,
    ordem INTEGER NOT NULL DEFAULT 1,
    titulo TEXT NOT NULL,
    formato TEXT NOT NULL DEFAULT '',
    redes_json TEXT NOT NULL,
    legendas_json TEXT NOT NULL,
    texto_alternativo TEXT NOT NULL DEFAULT '',
    srt TEXT,
    direitos TEXT NOT NULL DEFAULT '',
    acao_desejada TEXT NOT NULL DEFAULT '',
    agendado_para TEXT,
    arquivos_json TEXT NOT NULL,
    UNIQUE (revisao_id, codigo_peca)
);
CREATE INDEX IF NOT EXISTS idx_lote_pecas_revisao ON lote_pecas(revisao_id, ordem);

CREATE TABLE IF NOT EXISTS aprovacoes_peca (
    peca_id INTEGER PRIMARY KEY REFERENCES lote_pecas(id) ON DELETE CASCADE,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    username TEXT NOT NULL,
    quando TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisoes_lote (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    username TEXT NOT NULL,
    quando TEXT NOT NULL,
    acao TEXT NOT NULL CHECK (acao IN ('aprovar_sem_publicar', 'pedir_ajuste', 'aprovar_e_publicar')),
    comentario TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_decisoes_lote ON decisoes_lote(lote_id, quando DESC);

CREATE TABLE IF NOT EXISTS intencoes_publicacao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    decisao_id INTEGER NOT NULL REFERENCES decisoes_lote(id) ON DELETE CASCADE,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    username TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pendente_envio'
        CHECK (status IN ('pendente_envio', 'enfileirada', 'cancelada')),
    destinos_json TEXT NOT NULL DEFAULT '{}',
    criado_em TEXT NOT NULL,
    UNIQUE (revisao_id, decisao_id)
);

CREATE TABLE IF NOT EXISTS contas_sociais (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    rede_slug TEXT NOT NULL DEFAULT '',
    provedor TEXT NOT NULL,
    postiz_id TEXT NOT NULL UNIQUE,
    nome TEXT NOT NULL DEFAULT '',
    identificador_rede TEXT NOT NULL DEFAULT '',
    modo TEXT NOT NULL DEFAULT 'automatico' CHECK (modo IN ('automatico', 'manual_assistido')),
    ativa INTEGER NOT NULL DEFAULT 1 CHECK (ativa IN (0, 1)),
    desconectada INTEGER NOT NULL DEFAULT 0 CHECK (desconectada IN (0, 1)),
    expira_em TEXT,
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contas_sociais_marca ON contas_sociais(marca_id);

CREATE TABLE IF NOT EXISTS contas_credenciais_nativas (
    conta_id INTEGER PRIMARY KEY REFERENCES contas_sociais(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL,
    api_host TEXT NOT NULL,
    ig_user_id TEXT NOT NULL,
    access_token_enc TEXT NOT NULL,
    refresh_token_enc TEXT,
    token_tipo TEXT NOT NULL,
    expira_em TEXT,
    escopos_json TEXT,
    atualizado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contas_renovacao_token (
    conta_id INTEGER PRIMARY KEY REFERENCES contas_sociais(id) ON DELETE CASCADE,
    falhou_em INTEGER NOT NULL,
    falhas INTEGER NOT NULL DEFAULT 1,
    definitiva INTEGER NOT NULL DEFAULT 0 CHECK (definitiva IN (0, 1)),
    motivo TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS oauth_states (
    digest TEXT PRIMARY KEY,
    operator_hash TEXT NOT NULL,
    usuario_id INTEGER NOT NULL DEFAULT 0,
    binding_hash TEXT NOT NULL DEFAULT '',
    provedor TEXT NOT NULL,
    marca_slug TEXT NOT NULL,
    expira_em INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_states_expira ON oauth_states(expira_em);

""" + _ORDENS_ENVIO_SQL + ";\n" + ";\n".join(_INDICES_ORDENS_ENVIO) + ";\n" + """

CREATE TABLE IF NOT EXISTS auditoria_ordens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ordem_id INTEGER NOT NULL REFERENCES ordens_envio(id) ON DELETE CASCADE,
    quando TEXT NOT NULL,
    evento TEXT NOT NULL,
    status_anterior TEXT NOT NULL DEFAULT '',
    status_novo TEXT NOT NULL DEFAULT '',
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT '',
    detalhe TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auditoria_ordens_ordem ON auditoria_ordens(ordem_id, id DESC);

-- Tentativas que a rede recusou e a pessoa mandou refazer. A conferência não pode confundi-las com a nova.
CREATE TABLE IF NOT EXISTS ordens_tentativas_encerradas (
    postiz_post_id TEXT PRIMARY KEY,
    ordem_id INTEGER NOT NULL REFERENCES ordens_envio(id) ON DELETE CASCADE,
    encerrada_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS midia_tokens (
    token_id TEXT PRIMARY KEY,
    ordem_id INTEGER NOT NULL REFERENCES ordens_envio(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    storage_relpath TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    criado_em INTEGER NOT NULL,
    expira_em INTEGER NOT NULL,
    revogado_em INTEGER
);
CREATE INDEX IF NOT EXISTS idx_midia_tokens_ordem ON midia_tokens(ordem_id);
CREATE INDEX IF NOT EXISTS idx_midia_tokens_vivos ON midia_tokens(ordem_id) WHERE revogado_em IS NULL;

CREATE TABLE IF NOT EXISTS auditoria_midia_publica (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quando TEXT NOT NULL,
    evento TEXT NOT NULL,
    token_id TEXT NOT NULL,
    ordem_id INTEGER,
    ip_hmac TEXT NOT NULL DEFAULT '',
    detalhe TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_auditoria_midia_quando ON auditoria_midia_publica(quando DESC);

CREATE TABLE IF NOT EXISTS alertas (
    id TEXT PRIMARY KEY,
    origem TEXT NOT NULL DEFAULT '',
    severidade TEXT NOT NULL DEFAULT 'aviso',
    codigo TEXT NOT NULL DEFAULT '',
    conta_id TEXT NOT NULL DEFAULT '',
    mensagem TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    resolvido_em TEXT
);

CREATE TABLE IF NOT EXISTS meta_callbacks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo TEXT NOT NULL CHECK (tipo IN ('desautorizar', 'exclusao_dados')),
    confirmation_code TEXT NOT NULL UNIQUE,
    meta_user_id TEXT NOT NULL DEFAULT '',
    recebido_em TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'registrado'
);

CREATE TABLE IF NOT EXISTS metricas_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    ordem_id INTEGER NOT NULL REFERENCES ordens_envio(id) ON DELETE CASCADE,
    rede_slug TEXT NOT NULL,
    janela_horas INTEGER NOT NULL CHECK (janela_horas IN (24, 72)),
    nome_metrica_nativa TEXT NOT NULL,
    valor REAL NOT NULL,
    unidade TEXT NOT NULL DEFAULT '',
    coletado_em TEXT NOT NULL,
    origem TEXT NOT NULL DEFAULT 'postiz',
    bruto_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE (ordem_id, janela_horas, nome_metrica_nativa)
);
CREATE INDEX IF NOT EXISTS idx_metricas_posts_marca_ordem ON metricas_posts(marca_id, ordem_id, janela_horas);

-- Consultas de métricas que voltaram sem dados: guarda quando tentar de novo.
CREATE TABLE IF NOT EXISTS metricas_tentativas (
    ordem_id INTEGER PRIMARY KEY REFERENCES ordens_envio(id) ON DELETE CASCADE,
    tentativas INTEGER NOT NULL,
    proxima_em TEXT NOT NULL,
    detalhe TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS trafego_links_utm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    codigo TEXT NOT NULL,
    nome TEXT NOT NULL,
    url_destino TEXT NOT NULL,
    utm_source TEXT NOT NULL,
    utm_medium TEXT NOT NULL,
    utm_campaign TEXT NOT NULL,
    utm_content TEXT NOT NULL DEFAULT '',
    utm_term TEXT NOT NULL DEFAULT '',
    url_final TEXT NOT NULL,
    lote_id INTEGER REFERENCES lotes(id) ON DELETE SET NULL,
    peca_id INTEGER REFERENCES lote_pecas(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    UNIQUE (marca_id, codigo)
);
-- Código removido fica aqui para sempre: um link que já saiu num post não pode levar a outro lugar.
CREATE TABLE IF NOT EXISTS trafego_codigos_aposentados (
    codigo TEXT PRIMARY KEY,
    aposentado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trafego_links_utm_marca ON trafego_links_utm(marca_id, id DESC);

CREATE TABLE IF NOT EXISTS trafego_revisoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    recibo TEXT NOT NULL,
    tipo TEXT NOT NULL CHECK (tipo IN ('midia_paga', 'web_analytics')),
    plataforma TEXT NOT NULL CHECK (plataforma IN ('meta_ads', 'google_ads', 'tiktok_ads', 'linkedin_ads', 'web_geral')),
    moeda TEXT NOT NULL DEFAULT 'BRL',
    inicio TEXT NOT NULL,
    fim TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    arquivo BLOB NOT NULL,
    metadados_json TEXT NOT NULL DEFAULT '{}',
    importado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    importado_por_username TEXT NOT NULL DEFAULT '',
    importado_em TEXT NOT NULL,
    UNIQUE (marca_id, recibo),
    UNIQUE (marca_id, tipo, plataforma, sha256)
);
CREATE INDEX IF NOT EXISTS idx_trafego_revisoes_marca ON trafego_revisoes(marca_id, tipo, plataforma, id DESC);

CREATE TABLE IF NOT EXISTS trafego_midia_diaria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES trafego_revisoes(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    plataforma TEXT NOT NULL,
    conta_id TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL,
    campanha_id TEXT NOT NULL DEFAULT '',
    campanha_nome TEXT NOT NULL,
    conjunto_nome TEXT NOT NULL DEFAULT '',
    anuncio_nome TEXT NOT NULL DEFAULT '',
    utm_campaign TEXT NOT NULL DEFAULT '',
    investimento_centavos INTEGER NOT NULL DEFAULT 0,
    receita_centavos INTEGER,
    conversoes REAL NOT NULL DEFAULT 0,
    cliques INTEGER NOT NULL DEFAULT 0,
    impressoes INTEGER NOT NULL DEFAULT 0,
    frequencia REAL
);
CREATE INDEX IF NOT EXISTS idx_trafego_midia_marca_data ON trafego_midia_diaria(marca_id, plataforma, data, revisao_id);

CREATE TABLE IF NOT EXISTS trafego_termos_busca (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES trafego_revisoes(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    plataforma TEXT NOT NULL,
    data TEXT NOT NULL,
    campanha_nome TEXT NOT NULL DEFAULT '',
    termo TEXT NOT NULL,
    investimento_centavos INTEGER NOT NULL DEFAULT 0,
    conversoes REAL NOT NULL DEFAULT 0,
    cliques INTEGER NOT NULL DEFAULT 0,
    impressoes INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_trafego_termos_marca_data ON trafego_termos_busca(marca_id, plataforma, data, revisao_id);

CREATE TABLE IF NOT EXISTS trafego_web_diario (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES trafego_revisoes(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    canal TEXT NOT NULL,
    utm_source TEXT NOT NULL DEFAULT '',
    utm_medium TEXT NOT NULL DEFAULT '',
    utm_campaign TEXT NOT NULL DEFAULT '',
    pagina_destino TEXT NOT NULL DEFAULT '/',
    sessoes INTEGER NOT NULL DEFAULT 0,
    usuarios INTEGER NOT NULL DEFAULT 0,
    conversoes REAL NOT NULL DEFAULT 0,
    rejeicao_pct REAL
);
CREATE INDEX IF NOT EXISTS idx_trafego_web_marca_data ON trafego_web_diario(marca_id, data, revisao_id);

CREATE TABLE IF NOT EXISTS conectores_integracao (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ga4', 'google_ads', 'meta_ads', 'tiktok_ads', 'plausible_web')),
    nome TEXT NOT NULL,
    identificador_externo TEXT NOT NULL,
    modo_auth TEXT NOT NULL CHECK (modo_auth IN ('service_account', 'oauth2', 'token_sistema', 'api_key')),
    credencial_cifrada TEXT NOT NULL,
    config_publica_json TEXT NOT NULL DEFAULT '{}',
    auto_sync INTEGER NOT NULL DEFAULT 0 CHECK (auto_sync IN (0, 1)),
    intervalo_horas INTEGER NOT NULL DEFAULT 24,
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    status_ultimo_sync TEXT NOT NULL DEFAULT 'pendente' CHECK (status_ultimo_sync IN ('pendente', 'ok', 'erro')),
    ultimo_sync_em TEXT,
    ultimo_recibo TEXT NOT NULL DEFAULT '',
    ultimo_erro TEXT NOT NULL DEFAULT '',
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    UNIQUE (marca_id, provedor, identificador_externo)
);
CREATE INDEX IF NOT EXISTS idx_conectores_marca ON conectores_integracao(marca_id, ativo, id DESC);

CREATE TABLE IF NOT EXISTS conectores_oauth_apps (
    provedor TEXT PRIMARY KEY CHECK (provedor IN ('google')),
    client_id TEXT NOT NULL,
    client_secret_cifrado TEXT NOT NULL,
    atualizado_por_username TEXT NOT NULL DEFAULT '',
    atualizado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conectores_oauth_states (
    state TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL,
    identificador_externo TEXT NOT NULL,
    nome TEXT NOT NULL DEFAULT '',
    config_publica_json TEXT NOT NULL DEFAULT '{}',
    code_verifier_cifrado TEXT NOT NULL,
    binding_hash TEXT NOT NULL,
    expira_em INTEGER NOT NULL,
    usado_em INTEGER
);
CREATE INDEX IF NOT EXISTS idx_conectores_oauth_states_exp ON conectores_oauth_states(expira_em);

CREATE INDEX IF NOT EXISTS idx_trafego_links_codigo ON trafego_links_utm(codigo, id DESC);

CREATE TABLE IF NOT EXISTS trafego_cliques_diarios (
    link_id INTEGER NOT NULL REFERENCES trafego_links_utm(id) ON DELETE CASCADE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    humanos INTEGER NOT NULL DEFAULT 0,
    bots INTEGER NOT NULL DEFAULT 0,
    atualizado_em TEXT NOT NULL,
    PRIMARY KEY (link_id, data)
);
CREATE INDEX IF NOT EXISTS idx_trafego_cliques_marca_data ON trafego_cliques_diarios(marca_id, data);

CREATE TABLE IF NOT EXISTS contas_metricas_diarias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    conta_id INTEGER NOT NULL REFERENCES contas_sociais(id) ON DELETE CASCADE,
    rede_slug TEXT NOT NULL,
    data TEXT NOT NULL,
    seguidores INTEGER,
    alcance_perfil INTEGER,
    visitas_perfil INTEGER,
    cliques_bio INTEGER,
    origem TEXT NOT NULL DEFAULT 'manual',
    coletado_em TEXT NOT NULL,
    UNIQUE (conta_id, data)
);
CREATE INDEX IF NOT EXISTS idx_contas_metricas_marca_data ON contas_metricas_diarias(marca_id, rede_slug, data);

CREATE INDEX IF NOT EXISTS idx_ordens_marca_pub_status ON ordens_envio(marca_id, status, publicada_em, atualizado_em);
CREATE INDEX IF NOT EXISTS idx_lotes_marca_rev ON lotes(marca_id, revisao_atual_id);
CREATE INDEX IF NOT EXISTS idx_trafego_midia_cov ON trafego_midia_diaria(marca_id, data, plataforma, revisao_id DESC);
CREATE INDEX IF NOT EXISTS idx_trafego_termos_cov ON trafego_termos_busca(marca_id, data, plataforma, termo, revisao_id DESC);
CREATE INDEX IF NOT EXISTS idx_trafego_web_cov ON trafego_web_diario(marca_id, data, revisao_id DESC);
CREATE INDEX IF NOT EXISTS idx_auditoria_ordens_quando ON auditoria_ordens(quando DESC, id DESC);

CREATE TABLE IF NOT EXISTS ativos_midia (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    sha256 TEXT NOT NULL,
    nome_arquivo TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0,
    largura INTEGER,
    altura INTEGER,
    duracao_segundos REAL,
    proporcao TEXT NOT NULL DEFAULT '',
    pilar_editorial TEXT NOT NULL DEFAULT '',
    gancho_tag TEXT NOT NULL DEFAULT '',
    status_direitos TEXT NOT NULL DEFAULT 'liberado'
        CHECK (status_direitos IN ('liberado', 'pendente', 'restrito', 'expirado')),
    titular_direitos TEXT NOT NULL DEFAULT '',
    expira_em TEXT,
    notas_direitos TEXT NOT NULL DEFAULT '',
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    UNIQUE (marca_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_ativos_midia_marca ON ativos_midia(marca_id, status_direitos, id DESC);

CREATE TABLE IF NOT EXISTS aprovacao_links_externos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    jti TEXT NOT NULL UNIQUE,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    lote_id INTEGER NOT NULL REFERENCES lotes(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    destinatario_nome TEXT NOT NULL,
    token_hmac_sha256 TEXT NOT NULL,
    expira_em INTEGER NOT NULL,
    revogado_em TEXT,
    usos_count INTEGER NOT NULL DEFAULT 0,
    ultimo_uso_em TEXT,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_aprov_links_lote ON aprovacao_links_externos(lote_id, revisao_id, id DESC);

CREATE TABLE IF NOT EXISTS revisao_comentarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES lote_revisoes(id) ON DELETE CASCADE,
    peca_id INTEGER REFERENCES lote_pecas(id) ON DELETE CASCADE,
    autor_nome TEXT NOT NULL,
    autor_tipo TEXT NOT NULL DEFAULT 'interno' CHECK (autor_tipo IN ('interno', 'socio_link')),
    timestamp_seg INTEGER,
    acao TEXT NOT NULL DEFAULT 'comentario' CHECK (acao IN ('comentario', 'pedir_ajuste', 'aprovar_peca', 'aprovar_lote')),
    texto TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rev_comentarios_rev ON revisao_comentarios(revisao_id, id ASC);

CREATE TABLE IF NOT EXISTS trafego_orcamentos_mensais (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    mes_ref TEXT NOT NULL,
    plataforma TEXT NOT NULL DEFAULT 'todas',
    orcamento_centavos INTEGER NOT NULL DEFAULT 0,
    teto_cpa_centavos INTEGER,
    roas_minimo REAL,
    atualizado_por_username TEXT NOT NULL DEFAULT '',
    atualizado_em TEXT NOT NULL,
    UNIQUE (marca_id, mes_ref, plataforma)
);
CREATE INDEX IF NOT EXISTS idx_trafego_orc_marca ON trafego_orcamentos_mensais(marca_id, mes_ref DESC);

CREATE TABLE IF NOT EXISTS trafego_canais_titulares (
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads','tiktok_ads')),
    conta_id TEXT NOT NULL,
    marca_id INTEGER REFERENCES marcas(id),
    PRIMARY KEY (provedor,conta_id)
);

CREATE TABLE IF NOT EXISTS trafego_meta_titulares (
    conta_id TEXT PRIMARY KEY,
    marca_id INTEGER REFERENCES marcas(id)
);
CREATE TABLE IF NOT EXISTS trafego_meta_vigencia (
    marca_id INTEGER NOT NULL REFERENCES marcas(id),
    conta_id TEXT NOT NULL, data TEXT NOT NULL,
    revisao_id INTEGER NOT NULL REFERENCES trafego_revisoes(id),
    PRIMARY KEY(marca_id,conta_id,data)
);

CREATE TABLE IF NOT EXISTS trafego_campanha_atribuicoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_origem_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    plataforma TEXT NOT NULL CHECK (plataforma IN ('meta_ads', 'google_ads', 'tiktok_ads', 'linkedin_ads')),
    conta_id TEXT NOT NULL,
    campanha_id TEXT NOT NULL,
    marca_destino_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    atualizado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    atualizado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    UNIQUE (marca_origem_id, plataforma, conta_id, campanha_id)
);
CREATE INDEX IF NOT EXISTS idx_trafego_camp_atrib_origem ON trafego_campanha_atribuicoes(marca_origem_id, plataforma, conta_id);
CREATE INDEX IF NOT EXISTS idx_trafego_camp_atrib_destino ON trafego_campanha_atribuicoes(marca_destino_id, plataforma, marca_origem_id);

CREATE TABLE IF NOT EXISTS meta_ads_credenciais_escrita (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_dona_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    conta_id TEXT NOT NULL UNIQUE,
    nome TEXT NOT NULL DEFAULT '',
    token_cifrado TEXT NOT NULL DEFAULT '',
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    moeda_conta TEXT NOT NULL DEFAULT '',
    fuso_conta TEXT NOT NULL DEFAULT '',
    status_conta TEXT NOT NULL DEFAULT '',
    ultimo_teste_em TEXT,
    ultimo_teste_ok INTEGER CHECK (ultimo_teste_ok IN (0, 1)),
    ultimo_teste_detalhe TEXT NOT NULL DEFAULT '',
    atualizado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    atualizado_por_username TEXT NOT NULL DEFAULT '',
    desautorizado_em TEXT,
    desautorizado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_meta_ads_cred_escrita_dona ON meta_ads_credenciais_escrita(marca_dona_id, ativo);

CREATE TABLE IF NOT EXISTS meta_ads_paginas_produto (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_dona_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    conta_id TEXT NOT NULL,
    marca_produto_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    pagina_id TEXT NOT NULL,
    pagina_nome TEXT NOT NULL,
    instagram_id TEXT NOT NULL DEFAULT '',
    instagram_handle TEXT NOT NULL DEFAULT '',
    ativa INTEGER NOT NULL DEFAULT 1 CHECK (ativa IN (0, 1)),
    vinculado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    vinculado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_meta_ads_pagina_unica_ativa
    ON meta_ads_paginas_produto(conta_id, pagina_id) WHERE ativa = 1;
CREATE INDEX IF NOT EXISTS idx_meta_ads_paginas_produto
    ON meta_ads_paginas_produto(marca_produto_id, ativa);

CREATE TABLE IF NOT EXISTS anuncios_midias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE CASCADE,
    tipo TEXT NOT NULL CHECK (tipo IN ('imagem', 'video')),
    nome_arquivo TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    ext TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL DEFAULT 0,
    largura INTEGER,
    altura INTEGER,
    duracao_segundos REAL,
    capa_midia_id INTEGER REFERENCES anuncios_midias(id) ON DELETE SET NULL,
    criado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    UNIQUE (marca_id, sha256, tipo)
);
CREATE INDEX IF NOT EXISTS idx_anuncios_midias_marca ON anuncios_midias(marca_id, id DESC);

CREATE TABLE IF NOT EXISTS anuncios_campanhas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    marca_dona_id INTEGER REFERENCES marcas(id) ON DELETE RESTRICT,
    conta_id TEXT NOT NULL DEFAULT '',
    pagina_vinculo_id INTEGER REFERENCES meta_ads_paginas_produto(id) ON DELETE SET NULL,
    nome TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'rascunho'
        CHECK (status IN ('rascunho', 'publicando', 'pausada', 'ativando', 'ativa', 'pausando', 'ajustando', 'pendente_conciliacao', 'erro')),
    revisao_atual_id INTEGER,
    revisao_publicada_id INTEGER,
    meta_campaign_id TEXT,
    meta_adset_id TEXT,
    operacao_ativa_id INTEGER,
    fence_epoch INTEGER NOT NULL DEFAULT 0,
    pausa_epoch INTEGER NOT NULL DEFAULT 0,
    ultima_pausa_confirmada_em TEXT,
    pendente_motivo TEXT NOT NULL DEFAULT '',
    ultimo_estado_remoto_json TEXT NOT NULL DEFAULT '{}',
    ultimo_estado_em TEXT,
    criado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_anuncios_campanhas_meta_id
    ON anuncios_campanhas(conta_id, meta_campaign_id)
    WHERE meta_campaign_id IS NOT NULL AND meta_campaign_id != '';
CREATE INDEX IF NOT EXISTS idx_anuncios_campanhas_marca
    ON anuncios_campanhas(marca_id, status, id DESC);

CREATE TABLE IF NOT EXISTS anuncios_revisoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    numero INTEGER NOT NULL,
    fingerprint_sha256 TEXT NOT NULL,
    spec_canonico_json TEXT NOT NULL,
    nome TEXT NOT NULL,
    objetivo TEXT NOT NULL CHECK (objetivo IN ('trafego', 'vendas', 'leads', 'instalacoes')),
    conta_id TEXT NOT NULL DEFAULT '',
    pagina_vinculo_id INTEGER REFERENCES meta_ads_paginas_produto(id) ON DELETE SET NULL,
    pagina_id TEXT NOT NULL DEFAULT '',
    instagram_id TEXT NOT NULL DEFAULT '',
    url_destino TEXT NOT NULL DEFAULT '',
    orcamento_centavos INTEGER NOT NULL CHECK (orcamento_centavos > 0),
    inicio_iso TEXT NOT NULL,
    fim_iso TEXT NOT NULL,
    paises_json TEXT NOT NULL DEFAULT '["BR"]',
    idade_min INTEGER NOT NULL DEFAULT 18 CHECK (idade_min >= 18 AND idade_min <= 65),
    idade_max INTEGER NOT NULL DEFAULT 65 CHECK (idade_max >= 18 AND idade_max <= 65),
    pixel_id TEXT NOT NULL DEFAULT '',
    evento TEXT NOT NULL DEFAULT '',
    app_id TEXT NOT NULL DEFAULT '',
    loja_url TEXT NOT NULL DEFAULT '',
    categoria_especial TEXT NOT NULL DEFAULT 'nenhuma' CHECK (categoria_especial = 'nenhuma'),
    publico_detalhado_json TEXT NOT NULL DEFAULT '',
    variantes_count INTEGER NOT NULL DEFAULT 0,
    criado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    UNIQUE (campanha_id, numero)
);
CREATE INDEX IF NOT EXISTS idx_anuncios_revisoes_camp ON anuncios_revisoes(campanha_id, numero DESC);

CREATE TABLE IF NOT EXISTS anuncios_revisao_variantes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    revisao_id INTEGER NOT NULL REFERENCES anuncios_revisoes(id) ON DELETE CASCADE,
    ordem INTEGER NOT NULL,
    chave_variante TEXT NOT NULL,
    nome TEXT NOT NULL,
    mensagem TEXT NOT NULL,
    titulo TEXT NOT NULL,
    cta TEXT NOT NULL,
    tipo TEXT NOT NULL CHECK (tipo IN ('imagem', 'video')),
    midia_id INTEGER NOT NULL REFERENCES anuncios_midias(id) ON DELETE RESTRICT,
    capa_midia_id INTEGER REFERENCES anuncios_midias(id) ON DELETE RESTRICT,
    meta_midia_id TEXT,
    meta_capa_hash TEXT,
    meta_creative_id TEXT,
    meta_ad_id TEXT,
    meta_creative_externo_id TEXT,
    cta_externo TEXT NOT NULL DEFAULT '',
    UNIQUE (revisao_id, ordem)
);
CREATE INDEX IF NOT EXISTS idx_anuncios_var_revisao ON anuncios_revisao_variantes(revisao_id, ordem ASC);

CREATE TABLE IF NOT EXISTS anuncios_aprovacoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES anuncios_revisoes(id) ON DELETE CASCADE,
    fingerprint_sha256 TEXT NOT NULL,
    acao TEXT NOT NULL CHECK (acao IN ('publicar_pausada', 'ativar', 'retomar', 'aplicar_ajuste')),
    conta_id TEXT NOT NULL,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    pagina_id TEXT NOT NULL,
    orcamento_centavos INTEGER NOT NULL,
    inicio_iso TEXT NOT NULL,
    fim_iso TEXT NOT NULL,
    variantes_count INTEGER NOT NULL,
    aprovado_por_usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    aprovado_por_username TEXT NOT NULL,
    confirmacao_texto TEXT NOT NULL DEFAULT '',
    aprovado_em TEXT NOT NULL,
    pausa_epoch INTEGER NOT NULL DEFAULT 0,
    consumida_em TEXT,
    operacao_id INTEGER,
    invalidada_em TEXT,
    invalidada_motivo TEXT NOT NULL DEFAULT '',
    invalidada_por_op_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_anuncios_aprov_camp ON anuncios_aprovacoes(campanha_id, revisao_id, acao, id DESC);

CREATE TABLE IF NOT EXISTS anuncios_operacoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES anuncios_revisoes(id) ON DELETE CASCADE,
    fingerprint_sha256 TEXT NOT NULL,
    aprovacao_id INTEGER REFERENCES anuncios_aprovacoes(id) ON DELETE SET NULL,
    acao TEXT NOT NULL CHECK (acao IN ('publicar_pausada', 'ativar', 'retomar', 'pausar', 'aplicar_ajuste', 'inspecionar', 'conciliar')),
    chave_idempotencia TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('em_andamento', 'concluida', 'incerta', 'falhou')),
    etapa_atual TEXT NOT NULL DEFAULT '',
    checkpoints_json TEXT NOT NULL DEFAULT '{}',
    detalhe TEXT NOT NULL DEFAULT '',
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT '',
    iniciado_em TEXT NOT NULL,
    finalizado_em TEXT
);
CREATE INDEX IF NOT EXISTS idx_anuncios_ops_camp ON anuncios_operacoes(campanha_id, id DESC);

CREATE TABLE IF NOT EXISTS anuncios_insights_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    inicio TEXT NOT NULL,
    fim TEXT NOT NULL,
    resumo_json TEXT NOT NULL DEFAULT '{}',
    por_anuncio_json TEXT NOT NULL DEFAULT '[]',
    coletado_por_username TEXT NOT NULL DEFAULT '',
    coletado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_anuncios_insights_camp ON anuncios_insights_snapshots(campanha_id, id DESC);

CREATE TABLE IF NOT EXISTS anuncios_auditoria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER REFERENCES anuncios_campanhas(id) ON DELETE CASCADE,
    marca_id INTEGER REFERENCES marcas(id) ON DELETE SET NULL,
    revisao_id INTEGER,
    operacao_id INTEGER,
    quando TEXT NOT NULL,
    evento TEXT NOT NULL,
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT '',
    detalhe TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_anuncios_aud_camp ON anuncios_auditoria(campanha_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_anuncios_aud_marca ON anuncios_auditoria(marca_id, id DESC);

CREATE TABLE IF NOT EXISTS ads_canais_credenciais (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    marca_dona_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    conta_id TEXT NOT NULL,
    nome TEXT NOT NULL DEFAULT '',
    credencial_cifrada TEXT NOT NULL DEFAULT '',
    credencial_hash TEXT NOT NULL DEFAULT '',
    ativo INTEGER NOT NULL DEFAULT 1 CHECK (ativo IN (0, 1)),
    moeda_conta TEXT NOT NULL DEFAULT '',
    fuso_conta TEXT NOT NULL DEFAULT '',
    status_conta TEXT NOT NULL DEFAULT '',
    ultimo_teste_em TEXT,
    ultimo_teste_ok INTEGER CHECK (ultimo_teste_ok IN (0, 1)),
    ultimo_teste_detalhe TEXT NOT NULL DEFAULT '',
    atualizado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    atualizado_por_username TEXT NOT NULL DEFAULT '',
    desautorizado_em TEXT,
    desautorizado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL,
    UNIQUE (provedor, conta_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ads_canais_cred_ativa_unica
    ON ads_canais_credenciais(provedor) WHERE ativo = 1;
CREATE INDEX IF NOT EXISTS idx_ads_canais_cred_dona
    ON ads_canais_credenciais(provedor, marca_dona_id, ativo);

CREATE TABLE IF NOT EXISTS ads_canais_campanhas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    marca_dona_id INTEGER REFERENCES marcas(id) ON DELETE RESTRICT,
    conta_id TEXT NOT NULL DEFAULT '',
    nome TEXT NOT NULL,
    formato TEXT NOT NULL CHECK (formato IN ('search_responsiva', 'trafego_video_existente')),
    status TEXT NOT NULL DEFAULT 'rascunho'
        CHECK (status IN ('rascunho', 'publicando', 'pausada', 'ativando', 'ativa', 'pausando', 'pendente_conciliacao', 'erro')),
    revisao_atual_id INTEGER,
    revisao_publicada_id INTEGER,
    campanha_nativa_id TEXT,
    recibo_nativo_json TEXT NOT NULL DEFAULT '{}',
    operacao_ativa_id INTEGER,
    fence_epoch INTEGER NOT NULL DEFAULT 0,
    pausa_epoch INTEGER NOT NULL DEFAULT 0,
    ultima_pausa_confirmada_em TEXT,
    pendente_motivo TEXT NOT NULL DEFAULT '',
    ultimo_estado_remoto_json TEXT NOT NULL DEFAULT '{}',
    ultimo_estado_em TEXT,
    criado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    atualizado_em TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ads_canais_camp_nativa
    ON ads_canais_campanhas(provedor, conta_id, campanha_nativa_id)
    WHERE campanha_nativa_id IS NOT NULL AND campanha_nativa_id != '';
CREATE INDEX IF NOT EXISTS idx_ads_canais_camp_marca
    ON ads_canais_campanhas(provedor, marca_id, status, id DESC);

CREATE TABLE IF NOT EXISTS ads_canais_revisoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES ads_canais_campanhas(id) ON DELETE CASCADE,
    numero INTEGER NOT NULL,
    fingerprint_sha256 TEXT NOT NULL,
    spec_canonico_json TEXT NOT NULL,
    nome TEXT NOT NULL,
    url_destino TEXT NOT NULL,
    teto_centavos INTEGER NOT NULL CHECK (teto_centavos > 0),
    inicio_iso TEXT NOT NULL,
    fim_iso TEXT NOT NULL,
    detalhes_json TEXT NOT NULL DEFAULT '{}',
    validada_nativa_em TEXT,
    validada_conta_id TEXT NOT NULL DEFAULT '',
    validada_cred_hash TEXT NOT NULL DEFAULT '',
    validada_detalhe TEXT NOT NULL DEFAULT '',
    criado_por_usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    criado_por_username TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL,
    UNIQUE (campanha_id, numero)
);
CREATE INDEX IF NOT EXISTS idx_ads_canais_rev_camp
    ON ads_canais_revisoes(campanha_id, numero DESC);

CREATE TABLE IF NOT EXISTS ads_canais_aprovacoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES ads_canais_campanhas(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES ads_canais_revisoes(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    fingerprint_sha256 TEXT NOT NULL,
    acao TEXT NOT NULL CHECK (acao IN ('publicar_pausada', 'ativar', 'retomar')),
    conta_id TEXT NOT NULL,
    marca_id INTEGER NOT NULL REFERENCES marcas(id) ON DELETE RESTRICT,
    teto_centavos INTEGER NOT NULL,
    inicio_iso TEXT NOT NULL,
    fim_iso TEXT NOT NULL,
    aprovado_por_usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE RESTRICT,
    aprovado_por_username TEXT NOT NULL,
    confirmacao_texto TEXT NOT NULL DEFAULT '',
    aprovado_em TEXT NOT NULL,
    fence_epoch INTEGER NOT NULL DEFAULT 0,
    pausa_epoch INTEGER NOT NULL DEFAULT 0,
    consumida_em TEXT,
    operacao_id INTEGER,
    invalidada_em TEXT,
    invalidada_motivo TEXT NOT NULL DEFAULT '',
    invalidada_por_op_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ads_canais_aprov_camp
    ON ads_canais_aprovacoes(campanha_id, revisao_id, acao, id DESC);

CREATE TABLE IF NOT EXISTS ads_canais_operacoes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES ads_canais_campanhas(id) ON DELETE CASCADE,
    revisao_id INTEGER NOT NULL REFERENCES ads_canais_revisoes(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    fingerprint_sha256 TEXT NOT NULL,
    aprovacao_id INTEGER REFERENCES ads_canais_aprovacoes(id) ON DELETE SET NULL,
    acao TEXT NOT NULL CHECK (acao IN ('validar', 'publicar_pausada', 'ativar', 'retomar', 'pausar', 'inspecionar', 'metricas')),
    chave_idempotencia TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('em_andamento', 'concluida', 'incerta', 'falhou')),
    detalhe TEXT NOT NULL DEFAULT '',
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT '',
    iniciado_em TEXT NOT NULL,
    finalizado_em TEXT
);
CREATE INDEX IF NOT EXISTS idx_ads_canais_ops_camp
    ON ads_canais_operacoes(campanha_id, id DESC);

CREATE TABLE IF NOT EXISTS ads_canais_metricas_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campanha_id INTEGER NOT NULL REFERENCES ads_canais_campanhas(id) ON DELETE CASCADE,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    campanha_nativa_id TEXT NOT NULL,
    inicio TEXT NOT NULL DEFAULT '',
    fim TEXT NOT NULL DEFAULT '',
    gasto_centavos INTEGER NOT NULL DEFAULT 0,
    impressoes INTEGER NOT NULL DEFAULT 0,
    cliques INTEGER NOT NULL DEFAULT 0,
    conversoes REAL NOT NULL DEFAULT 0,
    detalhe_json TEXT NOT NULL DEFAULT '{}',
    coletado_por_username TEXT NOT NULL DEFAULT '',
    coletado_em TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ads_canais_met_camp
    ON ads_canais_metricas_snapshots(campanha_id, id DESC);

CREATE TABLE IF NOT EXISTS ads_canais_auditoria (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provedor TEXT NOT NULL CHECK (provedor IN ('google_ads', 'tiktok_ads')),
    campanha_id INTEGER REFERENCES ads_canais_campanhas(id) ON DELETE CASCADE,
    marca_id INTEGER REFERENCES marcas(id) ON DELETE SET NULL,
    revisao_id INTEGER,
    operacao_id INTEGER,
    quando TEXT NOT NULL,
    evento TEXT NOT NULL,
    usuario_id INTEGER REFERENCES usuarios(id) ON DELETE SET NULL,
    username TEXT NOT NULL DEFAULT '',
    detalhe TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ads_canais_aud_camp
    ON ads_canais_auditoria(campanha_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_ads_canais_aud_marca
    ON ads_canais_auditoria(provedor, marca_id, id DESC);
"""


import threading

_POOL_LOCAL = threading.local()
_VERIFIED_DIRS: set[str] = set()
_WRITE_EPOCH = 0
_EPOCH_LOCK = threading.Lock()


def bump_db_write_epoch() -> int:
    global _WRITE_EPOCH
    with _EPOCH_LOCK:
        _WRITE_EPOCH += 1
        return _WRITE_EPOCH


def get_db_state_signature(db_path: Path) -> tuple[int, int, int, int, int]:
    """Assinatura O(1) do estado do SQLite + WAL para invalidação instantânea de cache."""
    p_str = str(db_path)
    try:
        st_db = os.stat(p_str)
        db_m, db_s = int(st_db.st_mtime_ns), int(st_db.st_size)
    except OSError:
        db_m, db_s = 0, 0
    try:
        st_wal = os.stat(p_str + "-wal")
        wal_m, wal_s = int(st_wal.st_mtime_ns), int(st_wal.st_size)
    except OSError:
        wal_m, wal_s = 0, 0
    return (_WRITE_EPOCH, db_m, db_s, wal_m, wal_s)


def _garantir_parent_privado(parent: Path) -> None:
    chave = str(parent)
    if chave in _VERIFIED_DIRS and parent.is_dir():
        return
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(parent, 0o700)
    if len(_VERIFIED_DIRS) > 64:
        _VERIFIED_DIRS.clear()
    _VERIFIED_DIRS.add(chave)


def _pool_map() -> dict[tuple[str, str | None], list[tuple[int, sqlite3.Connection]]]:
    pool = getattr(_POOL_LOCAL, "idle", None)
    if pool is None:
        pool = {}
        _POOL_LOCAL.idle = pool
    return pool


def _abrir_conexao_otimizada(path: Path, isolation_level: str | None) -> tuple[int, sqlite3.Connection]:
    conn = sqlite3.connect(path, timeout=10.0, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    # FULL espera o disco a cada gravação. Com NORMAL, um corte de energia apagaria a reserva de um envio já pedido
    # à rede, e a ordem voltaria para a fila.
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -16000")
    conn.execute("PRAGMA mmap_size = 67108864")
    try:
        ino = int(os.stat(path).st_ino)
    except OSError:
        ino = 0
    return ino, conn


def eh_id(texto: str | None) -> bool:
    """Só algarismos comuns, e cabe num INTEGER. `isdigit` sozinho aceita “²” e número sem fim."""
    return bool(texto) and texto.isascii() and texto.isdigit() and len(texto) <= 18


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


@contextmanager
def connect(db_path: Path, *, isolation_level: str | None = "") -> Iterator[sqlite3.Connection]:
    path = Path(db_path)
    _garantir_parent_privado(path.parent)
    chave = (str(path), isolation_level)
    pool = _pool_map()

    atual_ino = -1
    try:
        atual_ino = int(os.stat(path).st_ino)
    except OSError:
        atual_ino = -1

    conn: sqlite3.Connection | None = None
    conn_ino = 0
    bucket = pool.get(chave)
    while bucket:
        cand_ino, cand_conn = bucket.pop()
        if atual_ino > 0 and cand_ino == atual_ino:
            conn = cand_conn
            conn_ino = cand_ino
            break
        try:
            cand_conn.close()
        except sqlite3.Error:
            pass

    if conn is None:
        conn_ino, conn = _abrir_conexao_otimizada(path, isolation_level)

    saudavel = True
    teve_escrita = False
    tx_changes_antes = conn.total_changes
    try:
        if conn.in_transaction:
            conn.rollback()
        yield conn
        if conn.in_transaction:
            conn.commit()
            teve_escrita = True
        elif conn.total_changes != tx_changes_antes:
            teve_escrita = True
    except Exception:
        saudavel = False
        try:
            if conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        if teve_escrita:
            bump_db_write_epoch()
        if saudavel and conn_ino > 0:
            # Evita acúmulo de FDs em suítes com muitos diretórios temporários
            if chave not in pool and len(pool) >= 8:
                antiga_k = next(iter(pool))
                for _, c_old in pool.pop(antiga_k, ()):
                    try:
                        c_old.close()
                    except sqlite3.Error:
                        pass
            b = pool.setdefault(chave, [])
            if len(b) < 2:
                b.append((conn_ino, conn))
            else:
                conn.close()
        else:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _migrar_unicidade_ordens_envio(conn: sqlite3.Connection) -> None:
    # SQLite não permite trocar o UNIQUE da tabela por um índice parcial sem reconstruí-la.
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    if any(row["origin"] == "u" for row in conn.execute("PRAGMA index_list(ordens_envio)")):
        ultimo_id = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'ordens_envio'").fetchone()
        conn.execute(_ORDENS_ENVIO_SQL.replace("IF NOT EXISTS ordens_envio", "ordens_envio_nova", 1))
        colunas = ", ".join(row["name"] for row in conn.execute("PRAGMA table_info(ordens_envio_nova)"))
        conn.execute(f"INSERT INTO ordens_envio_nova ({colunas}) SELECT {colunas} FROM ordens_envio")
        conn.execute("DROP TABLE ordens_envio")
        conn.execute("ALTER TABLE ordens_envio_nova RENAME TO ordens_envio")
        for indice in _INDICES_ORDENS_ENVIO:
            conn.execute(indice)
        if ultimo_id is not None:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'ordens_envio'")
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('ordens_envio', ?)", (ultimo_id[0],))
        if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Vínculos inválidos ao migrar as ordens de envio.")
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")



def _garantir_indice_meta_ads_unico(conn: sqlite3.Connection) -> None:
    """Cria índice único parcial para impedir duplicar a mesma conta Meta Ads entre marcas (aditivo e retrocompatível)."""
    from app.meta_vigencia import chave_sql

    conta = chave_sql("identificador_externo")
    dup = conn.execute(f"""
        SELECT 1 FROM conectores_integracao WHERE provedor='meta_ads' AND ativo=1
         GROUP BY {conta} HAVING COUNT(*) > 1 LIMIT 1
    """).fetchone()
    if not dup:
        conn.execute(f"""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_conectores_meta_ads_conta_unica
                ON conectores_integracao(provedor, {conta})
             WHERE provedor='meta_ads' AND ativo=1
        """)


def init_db(db_path: Path) -> None:
    path = Path(db_path)
    with connect(path, isolation_level=None) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA_SQL)
        # Web e worker podem iniciar juntos; a leitura e alteração das colunas precisam ser atômicas.
        conn.execute("BEGIN IMMEDIATE")
        for tabela in ("usuarios", "marcas"):
            # Idioma escolhido. Vazio segue o padrão da casa e o navegador; app/idioma.py decide.
            if "idioma" not in {row["name"] for row in conn.execute(f"PRAGMA table_info({tabela})").fetchall()}:
                conn.execute(f"ALTER TABLE {tabela} ADD COLUMN idioma TEXT NOT NULL DEFAULT ''")
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(sessoes)").fetchall()}
        if "rotacionada_ate" not in cols:
            conn.execute("ALTER TABLE sessoes ADD COLUMN rotacionada_ate INTEGER")
        ccols = {row["name"] for row in conn.execute("PRAGMA table_info(contas_sociais)").fetchall()}
        if "rede_slug" not in ccols:
            conn.execute("ALTER TABLE contas_sociais ADD COLUMN rede_slug TEXT NOT NULL DEFAULT ''")
        if "modo" not in ccols:
            conn.execute("ALTER TABLE contas_sociais ADD COLUMN modo TEXT NOT NULL DEFAULT 'automatico'")
        if "desconectada" not in ccols:
            conn.execute("ALTER TABLE contas_sociais ADD COLUMN desconectada INTEGER NOT NULL DEFAULT 0")
        ocols = {row["name"] for row in conn.execute("PRAGMA table_info(ordens_envio)").fetchall()}
        if "publicada_em" not in ocols:
            conn.execute("ALTER TABLE ordens_envio ADD COLUMN publicada_em TEXT")
        if "conteiner_id" not in ocols:
            conn.execute("ALTER TABLE ordens_envio ADD COLUMN conteiner_id TEXT")
        if "conteiner_visto_em" not in ocols:
            conn.execute("ALTER TABLE ordens_envio ADD COLUMN conteiner_visto_em TEXT")
        if "agendamento_local" not in ocols:
            conn.execute("ALTER TABLE ordens_envio ADD COLUMN agendamento_local INTEGER NOT NULL DEFAULT 0 CHECK (agendamento_local IN (0, 1))")
        # "meta-agendada" era só uma marca interna: o post ainda não tinha ido para a rede. Agora a espera é uma só.
        conn.execute(
            "UPDATE ordens_envio SET status = 'intencao', postiz_post_id = NULL, agendamento_local = 1"
            " WHERE status = 'aceita' AND postiz_post_id LIKE 'meta-agendada:%'"
        )
        oscols = {row["name"] for row in conn.execute("PRAGMA table_info(oauth_states)").fetchall()}
        if "usuario_id" not in oscols:
            conn.execute("ALTER TABLE oauth_states ADD COLUMN usuario_id INTEGER NOT NULL DEFAULT 0")
        if "binding_hash" not in oscols:
            conn.execute("ALTER TABLE oauth_states ADD COLUMN binding_hash TEXT NOT NULL DEFAULT ''")
        lpcols = {row["name"] for row in conn.execute("PRAGMA table_info(lote_pecas)").fetchall()}
        if "primeiro_comentario" not in lpcols:
            conn.execute("ALTER TABLE lote_pecas ADD COLUMN primeiro_comentario TEXT NOT NULL DEFAULT ''")
        if "evergreen" not in lpcols:
            conn.execute("ALTER TABLE lote_pecas ADD COLUMN evergreen INTEGER NOT NULL DEFAULT 0 CHECK (evergreen IN (0, 1))")
        if "pilar_editorial" not in lpcols:
            conn.execute("ALTER TABLE lote_pecas ADD COLUMN pilar_editorial TEXT NOT NULL DEFAULT ''")
        if "gancho_tag" not in lpcols:
            conn.execute("ALTER TABLE lote_pecas ADD COLUMN gancho_tag TEXT NOT NULL DEFAULT ''")
        if "feito_com_ia" not in lpcols:
            conn.execute("ALTER TABLE lote_pecas ADD COLUMN feito_com_ia INTEGER NOT NULL DEFAULT 0 CHECK (feito_com_ia IN (0, 1))")
        tmcols = {row["name"] for row in conn.execute("PRAGMA table_info(trafego_midia_diaria)").fetchall()}
        if "criativo_chave" not in tmcols:
            conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN criativo_chave TEXT NOT NULL DEFAULT ''")
        if "video_views_3s" not in tmcols:
            conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN video_views_3s INTEGER NOT NULL DEFAULT 0")
        if "thruplays_15s" not in tmcols:
            conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN thruplays_15s INTEGER NOT NULL DEFAULT 0")
        if "formato_criativo" not in tmcols:
            conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN formato_criativo TEXT NOT NULL DEFAULT ''")
        if "angulo_criativo" not in tmcols:
            conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN angulo_criativo TEXT NOT NULL DEFAULT ''")
        accols = {row["name"] for row in conn.execute("PRAGMA table_info(anuncios_campanhas)").fetchall()}
        if "fence_epoch" not in accols:
            conn.execute("ALTER TABLE anuncios_campanhas ADD COLUMN fence_epoch INTEGER NOT NULL DEFAULT 0")
        if "pausa_epoch" not in accols:
            conn.execute("ALTER TABLE anuncios_campanhas ADD COLUMN pausa_epoch INTEGER NOT NULL DEFAULT 0")
        if "ultima_pausa_confirmada_em" not in accols:
            conn.execute("ALTER TABLE anuncios_campanhas ADD COLUMN ultima_pausa_confirmada_em TEXT")
        apcols = {row["name"] for row in conn.execute("PRAGMA table_info(anuncios_aprovacoes)").fetchall()}
        if "pausa_epoch" not in apcols:
            conn.execute("ALTER TABLE anuncios_aprovacoes ADD COLUMN pausa_epoch INTEGER NOT NULL DEFAULT 0")
        if "invalidada_em" not in apcols:
            conn.execute("ALTER TABLE anuncios_aprovacoes ADD COLUMN invalidada_em TEXT")
        if "invalidada_motivo" not in apcols:
            conn.execute("ALTER TABLE anuncios_aprovacoes ADD COLUMN invalidada_motivo TEXT NOT NULL DEFAULT ''")
        if "invalidada_por_op_id" not in apcols:
            conn.execute("ALTER TABLE anuncios_aprovacoes ADD COLUMN invalidada_por_op_id INTEGER")
        arcols = {row["name"] for row in conn.execute("PRAGMA table_info(anuncios_revisoes)").fetchall()}
        if "publico_detalhado_json" not in arcols:
            conn.execute("ALTER TABLE anuncios_revisoes ADD COLUMN publico_detalhado_json TEXT NOT NULL DEFAULT ''")
        avcols = {row["name"] for row in conn.execute("PRAGMA table_info(anuncios_revisao_variantes)").fetchall()}
        if "meta_creative_externo_id" not in avcols:
            conn.execute("ALTER TABLE anuncios_revisao_variantes ADD COLUMN meta_creative_externo_id TEXT")
        if "cta_externo" not in avcols:
            conn.execute("ALTER TABLE anuncios_revisao_variantes ADD COLUMN cta_externo TEXT NOT NULL DEFAULT ''")
        cr_cols = {row["name"] for row in conn.execute("PRAGMA table_info(ads_canais_credenciais)").fetchall()}
        if cr_cols and "credencial_hash" not in cr_cols:
            conn.execute("ALTER TABLE ads_canais_credenciais ADD COLUMN credencial_hash TEXT NOT NULL DEFAULT ''")
        rev_c_cols = {row["name"] for row in conn.execute("PRAGMA table_info(ads_canais_revisoes)").fetchall()}
        if rev_c_cols and "validada_cred_hash" not in rev_c_cols:
            conn.execute("ALTER TABLE ads_canais_revisoes ADD COLUMN validada_cred_hash TEXT NOT NULL DEFAULT ''")
        conn.commit()
        _migrar_unicidade_ordens_envio(conn)
        _garantir_indice_meta_ads_unico(conn)
        from app.meta_vigencia import instalar as instalar_vigencia_meta
        instalar_vigencia_meta(conn)
        from app.titularidade_canais import instalar as instalar_titulares_canais
        instalar_titulares_canais(conn)
        from app.agentes import instalar as instalar_agentes
        instalar_agentes(conn)
    os.chmod(path, 0o600)


def db_health_check(db_path: Path) -> bool:
    try:
        with connect(db_path, isolation_level=None) as conn:
            row = conn.execute("SELECT 1").fetchone()
            return bool(row and row[0] == 1)
    except sqlite3.Error:
        return False
