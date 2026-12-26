"""“Precisa de você”: o que parou e só anda com uma pessoa. Cada item diz o que houve, o que fazer e tem um botão.

Só lê o banco. Os botões de conferir consultam a rede e nunca reenviam, criam ou ligam nada.
"""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from app.anuncios_canais import STATUS_REMOTOS_ATIVOS
from app.anuncios_meta import operacao_parada
from app.auth import AVISO_SENHA, SessaoAtiva
from app.config import AppConfig
from app.db import connect
from app.meta_instagram import AINDA_PROCESSANDO, avisos_instagram
from app.ordens import NAO_SAIU, NAO_SAIU_META, OK_PERDIDO_MARCA, OK_PERDIDO_PESSOA, _parse_utc_iso, aguarda_decisao, envio_parado
from app.redes_catalogo import obter_rede

# A rede costuma confirmar em minutos. Passado este prazo, vale a pessoa olhar.
CONFIRMACAO_ESPERADA_SEGUNDOS = 2 * 3600
MOTIVOS = {
    "conta_desconectada": "A conta está desconectada",
    "conta_ausente_ou_desabilitada_no_publicador": "A conta está desconectada",
    "modo_automatico_nao_autorizado": "Esta conta não publica sozinha",
    "direitos_dam_bloqueados": "O uso da imagem ou do vídeo não está liberado",
    "arquivo_ausente": "O arquivo do post sumiu",
    "hash_divergente": "O arquivo mudou depois do ok",
}
CANAIS = {"google_ads": ("google", "Google Ads"), "tiktok_ads": ("tiktok", "TikTok Ads")}


def _ver(texto: str, url: str) -> dict[str, str]:
    return {"botao": texto, "url": url, "metodo": "get"}


def _fazer(texto: str, url: str) -> dict[str, str]:
    return {"botao": texto, "url": url, "metodo": "post"}


def rotulo_detalhe(detalhe: str) -> str:
    """O motivo do bloqueio em palavras. Texto desconhecido fica para a tela do envio."""
    return MOTIVOS.get(detalhe.split(":", 1)[0], "Algo mudou depois do ok")


def _post(o: dict[str, Any], agora_ts: float) -> dict[str, Any] | None:
    status, detalhe = o["status"], o["detalhe"]
    if status == "bloqueada" and not aguarda_decisao(o):
        return None
    decidir = _ver("Resolver", f"/publicacao?marca={o['marca_slug']}#ordem-{o['id']}")
    conferir = _fazer("Conferir na rede", f"/ordens/{o['id']}/reconciliar") | {"alternativa": decidir["url"]}
    if status == "atrasado_decisao" and detalhe == OK_PERDIDO_PESSOA:
        return decidir | {
            "houve": f"{o['autorizado_por_nome']} deu o ok, mas perdeu o acesso. O post não saiu.",
            "fazer": "Escolha um horário para dar um novo ok, ou cancele.",
        }
    if status == "atrasado_decisao" and detalhe == OK_PERDIDO_MARCA:
        return decidir | {
            "houve": "A marca foi desativada. O post não saiu.",
            "fazer": "Escolha um horário para dar um novo ok, ou cancele.",
        }
    if status == "atrasado_decisao" and o["modo"] == "manual_assistido":
        return decidir | {
            "houve": "Passou da hora e falta dizer se você publicou.",
            "fazer": "Cole o link do post ou escolha outro horário.",
        }
    if status == "atrasado_decisao":
        return decidir | {"houve": "Passou da hora e o post não saiu.", "fazer": "Escolha outro horário, publique agora ou cancele."}
    if status == "falhou" and detalhe in NAO_SAIU:
        como = "O envio parou no meio, e a Meta confirmou" if detalhe == NAO_SAIU_META else "O envio parou antes de pedir a publicação"
        return decidir | {"houve": f"{como}: o post não saiu.", "fazer": "Pode mandar de novo, escolher outro horário ou cancelar."}
    if status == "falhou" and detalhe.startswith(AINDA_PROCESSANDO):
        return decidir | {"houve": detalhe, "fazer": "Pode mandar de novo, escolher outro horário ou cancelar."}
    if status == "falhou":
        return decidir | {"houve": "A rede recusou o post. Ele não saiu.", "fazer": "Veja o motivo e escolha o que fazer."}
    if status == "bloqueada":
        return decidir | {
            "houve": f"O post não saiu. {rotulo_detalhe(detalhe)}.", "fazer": "Corrija e escolha outro horário, ou cancele.",
        }
    if status == "incerta" or envio_parado(o, agora_ts):
        if o["story"] and o["conteiner_id"] is None:
            return decidir | {
                "houve": "O envio parou no meio. Não dá para saber daqui se o Story saiu.",
                "fazer": "Abra o Instagram e veja se ele está lá.",
            }
        return conferir | {
            "houve": "O envio parou no meio. Ainda não achamos o post na rede.",
            "fazer": "Procure de novo. Isso não publica nada.",
        }
    desde = _parse_utc_iso(o["agendado_para"]) or _parse_utc_iso(o["autorizado_em"])
    if status == "aceita" and desde and agora_ts - desde.timestamp() >= CONFIRMACAO_ESPERADA_SEGUNDOS:
        return conferir | {
            "houve": "A rede recebeu o post, mas não confirmou que ele foi ao ar.",
            "fazer": "Procure de novo. Isso não publica nada.",
        }
    return None


def _anuncio_meta(c: dict[str, Any], agora_ts: float) -> dict[str, Any] | None:
    abrir = _ver("Abrir o anúncio", f"/anuncios/{c['id']}")
    if c["operacao_ativa_id"]:
        if not operacao_parada(c["iniciado_em"], agora_ts):
            return None
        houve = {
            "publicando": "A criação na Meta parou no meio. Nada foi ligado.",
            "ativando": "O pedido para ligar parou no meio. O anúncio pode estar ligado.",
            "pausando": "O pedido de pausa parou no meio. O anúncio pode estar ligado.",
        }.get(c["status"], "A mudança na Meta parou no meio.")
        return _fazer("Conferir na Meta", f"/anuncios/{c['id']}/inspecionar") | {
            "houve": houve, "fazer": "Veja como ficou. Isso não cria nem liga nada.",
        }
    if c["status"] != "pendente_conciliacao":
        return None
    try:
        remoto = json.loads(c["ultimo_estado_remoto_json"] or "{}").get("campanha") or {}
    except (ValueError, AttributeError):
        remoto = {}
    if str(remoto.get("status") or "").upper() == "ACTIVE":
        return _fazer("Pausar agora", f"/anuncios/{c['id']}/pausar") | {
            "alternativa": abrir["url"],
            "houve": "O anúncio está ligado na Meta, sem confirmação aqui. Ele pode gastar até o teto aprovado.",
            "fazer": "Pause. Para ligar de novo, dê um novo ok.",
        }
    if not c["meta_campaign_id"]:
        return abrir | {
            "houve": "Não sabemos se a campanha chegou a ser criada. Se foi, nasceu pausada e não gasta.",
            "fazer": "Procure por ela no Gerenciador da Meta.",
        }
    return abrir | {"houve": "O que está na Meta não bate com o que foi aprovado.", "fazer": "Veja a diferença e decida."}


def _ligado_la_fora(estado_json: str | None) -> bool:
    """A última conferência no Google ou no TikTok viu a campanha ligada, mesmo que o resto não batesse."""
    try:
        estado = json.loads(estado_json or "{}")
        visto = (estado.get("status_niveis") or {}).get("campanha") or estado.get("status")
    except (ValueError, AttributeError):
        return False
    return str(visto or "").upper() in STATUS_REMOTOS_ATIVOS


def _anuncio_canal(c: dict[str, Any], agora_ts: float) -> dict[str, Any] | None:
    parado = c["operacao_ativa_id"] and operacao_parada(c["iniciado_em"], agora_ts)
    if not parado and c["status"] != "pendente_conciliacao":
        return None
    slug, nome = CANAIS[c["provedor"]]
    if not parado and _ligado_la_fora(c["ultimo_estado_remoto_json"]):
        return _fazer("Pausar agora", f"/anuncios/{slug}/{c['id']}/pausar") | {
            "alternativa": f"/anuncios/{slug}/{c['id']}",
            "houve": f"O anúncio está ligado no {nome}, sem confirmação aqui. Ele pode gastar até o teto aprovado.",
            "fazer": "Pause. Para ligar de novo, dê um novo ok.",
        }
    return _ver("Abrir o anúncio", f"/anuncios/{slug}/{c['id']}") | {
        "houve": f"Falta confirmar como o anúncio ficou no {nome}.", "fazer": "Confira antes de fazer outra coisa.",
    }


def _senhas(cfg: AppConfig) -> list[dict[str, Any]]:
    with connect(cfg.db_path) as conn:
        trocas = conn.execute(
            """SELECT a.id, a.criado_em, COALESCE(NULLIF(u.nome, ''), u.username) AS quem FROM alertas a
                 JOIN usuarios u ON u.id = CAST(a.conta_id AS INTEGER)
                WHERE a.codigo = ? AND a.resolvido_em IS NULL ORDER BY a.criado_em""",
            (AVISO_SENHA,),
        ).fetchall()
    return [
        _fazer("Fui eu", "/sistema/avisos/responder") | {
            "campos": {"aviso": t["id"]}, "alternativa": "/sistema#equipe", "alternativa_texto": "Não fui eu",
            "marca": "", "onde": "Acesso", "nome": f"Senha de {t['quem']}", "nome_do_painel": True,
            "houve": f"A senha de {t['quem']} foi trocada por comando, ", "quando": t["criado_em"], "depois": ". Foi você?",
            "fazer": "Se não foi, alguém usou este computador.",
        }
        for t in trocas
    ]


def _marca_desligada(nome: str, anuncio: bool) -> dict[str, Any]:
    """Sem o nome do post ou do anúncio: administrar não dá acesso ao conteúdo da marca."""
    return _ver("Abrir Sistema", "/sistema#marcas") | {
        "nome": nome, "onde": "Marca desativada",
        "houve": "Um anúncio ficou sem confirmação e pode estar ligado." if anuncio else "Um envio ficou sem confirmação. O post pode ter saído.",
        "fazer": "Ative a marca para conferir, ou olhe direto na rede.",
    }


def listar_pendencias(
    cfg: AppConfig, sessao: SessaoAtiva, *, marca_slug: str | None = None, clock: Callable[[], float] = time.time
) -> list[dict[str, Any]]:
    """O que espera uma pessoa, só nas marcas dela. Acesso primeiro; depois anúncio, porque envolve dinheiro."""
    saida = _senhas(cfg) if sessao.administrador and not marca_slug else []
    agora_ts = clock()
    if sessao.administrador and not marca_slug:
        # A marca desligada some das telas. O que pode ter saído ou estar gastando não some junto.
        sem_resposta = {
            (linha["marca_nome"], montar is not _post)
            for montar, linha, _ in _abertos(cfg, "m.ativa = 0", [], agora_ts)
            if montar is not _post or linha["status"] in ("incerta", "reservada", "aceita")
        }
        saida += [{"alternativa": "", "marca": ""} | _marca_desligada(*x) for x in sorted(sem_resposta)]
    if not sessao.marca_ids:
        return saida
    marcas = ",".join("?" for _ in sessao.marca_ids)
    escopo, valores = f"m.ativa = 1 AND m.id IN ({marcas})", list(sessao.marca_ids)
    if marca_slug:
        escopo, valores = f"{escopo} AND m.slug = ?", [*valores, marca_slug]
    for montar, linha, item in _abertos(cfg, escopo, valores, agora_ts):
        onde = "Anúncio"
        if montar is _post:
            onde = (obter_rede(linha["rede_slug"]) or {}).get("nome") or linha["rede_slug"]
        saida.append({"alternativa": "", **item, "nome": linha["nome"], "marca": linha["marca_nome"], "onde": onde})
    if sessao.pode_gerir_redes:
        with connect(cfg.db_path) as conn:
            no_filtro = [r["id"] for r in conn.execute(f"SELECT m.id FROM marcas m WHERE {escopo}", valores)]
        saida += [
            _ver("Abrir Redes", "/redes") | {
                "alternativa": "", "marca": "", "onde": "Instagram", "nome": a["titulo"], "nome_do_painel": True, "houve": "", "fazer": a["texto"],
            }
            for a in avisos_instagram(cfg, no_filtro, clock=clock) if a["sua_vez"]
        ]
    return saida


def _abertos(cfg: AppConfig, escopo: str, valores: list[Any], agora_ts: float) -> list[tuple[Callable, dict[str, Any], dict[str, Any]]]:
    """Anúncios e posts parados nas marcas do escopo: quem montou o aviso, a linha do banco e o aviso."""
    with connect(cfg.db_path) as conn:
        def ler(sql: str) -> list[dict[str, Any]]:
            return [dict(r) for r in conn.execute(sql.format(escopo=escopo), valores).fetchall()]

        anuncios = ler(
            """SELECT c.*, m.nome AS marca_nome, op.iniciado_em FROM anuncios_campanhas c
                 JOIN marcas m ON m.id = c.marca_id LEFT JOIN anuncios_operacoes op ON op.id = c.operacao_ativa_id
                WHERE {escopo} AND (c.operacao_ativa_id IS NOT NULL OR c.status = 'pendente_conciliacao')
                ORDER BY c.id"""
        )
        canais = ler(
            """SELECT c.*, m.nome AS marca_nome, op.iniciado_em FROM ads_canais_campanhas c
                 JOIN marcas m ON m.id = c.marca_id LEFT JOIN ads_canais_operacoes op ON op.id = c.operacao_ativa_id
                WHERE {escopo} AND (c.operacao_ativa_id IS NOT NULL OR c.status = 'pendente_conciliacao')
                ORDER BY c.id"""
        )
        posts = ler(
            """SELECT o.*, m.nome AS marca_nome, m.slug AS marca_slug, p.titulo AS nome,
                      lower(p.formato) IN ('story', 'stories') AS story, l.revisao_atual_id AS lote_revisao_atual_id,
                      COALESCE(NULLIF(u.nome, ''), o.autorizado_por_username) AS autorizado_por_nome
                 FROM ordens_envio o JOIN marcas m ON m.id = o.marca_id JOIN lote_pecas p ON p.id = o.peca_id
                 JOIN lotes l ON l.id = o.lote_id JOIN usuarios u ON u.id = o.autorizado_por_usuario_id
                WHERE {escopo} AND o.status IN ('atrasado_decisao', 'falhou', 'bloqueada', 'incerta', 'reservada', 'aceita')
                ORDER BY COALESCE(o.agendado_para, o.autorizado_em), o.id"""
        )
    return [
        (montar, linha, item)
        for linhas, montar in ((anuncios, _anuncio_meta), (canais, _anuncio_canal), (posts, _post))
        for linha in linhas if (item := montar(linha, agora_ts))
    ]
