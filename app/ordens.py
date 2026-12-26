"""Ordens de envio idempotentes, agenda por fuso da marca, atraso >2h e manual assistido."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import sys
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.auth import SessaoAtiva
from app.autorizacao import pessoa_decide
from app.config import AppConfig
from app.db import connect
from app.estudio import verificar_bloqueio_direitos_arquivos
from app.lotes import (
    PECA_APROVADA_SQL,
    consultar_sequencia_stories,
    eh_formato_story,
    inserir_aprovacao_peca,
    mapear_sequencias_stories,
)
from app.meta_instagram import (
    MEDIA_ID_RE,
    NATIVE_POST_PREFIX,
    NATIVE_PROVEDOR,
    STORY_MEDIA_TYPE,
    STORY_URL_FIELDS,
    eh_conta_nativa_meta,
)
from app.imagem import ImagemErro, conferir_para_instagram
from app.midia_publica import (
    MidiaPublicaErro,
    emitir_token_midia,
    limpar_tokens_expirados,
    preparar_midia_para_rede,
    revogar_tokens_ordem,
)
from app.publicador import (
    ContaDesconectadaErro,
    LimiteRedeErro,
    MidiaRecusadaErro,
    PublicadorErro,
    PublicadorIndisponivelErro,
    PublicadorSocial,
    PublicadorTimeoutErro,
    RoteadorPublicador,
)
from app.redes_catalogo import (
    identidade_recibo,
    normalizar_slug_rede,
    obter_rede,
    obter_rede_por_provedor,
    resolver_modo_efetivo,
    validar_recibo_nativo,
)

RECIBO_STORY_CONFIRMADO = "recibo_story_confirmado"
OPCOES_VIDEO_TIKTOK = {
    "duet": "Permitir duetos",
    "stitch": "Permitir costura",
    "comment": "Permitir comentários",
    "video_made_with_ai": "O vídeo contém conteúdo feito com IA",
    "brand_organic_toggle": "Divulga a própria marca",
    "brand_content_toggle": "Divulga outra marca em parceria",
}
STATUS_ORDEM_LABELS = {
    "intencao": "Intenção registrada",
    "reservada": "Enviando",
    "aceita": "Aceita no publicador (aguardando recibo)",
    "publicada": "Publicada (recibo confirmado)",
    "falhou": "Falhou",
    "bloqueada": "Bloqueada",
    "incerta": "Sem confirmação da rede",
    "atrasado_decisao": "Atrasada >2h (aguarda decisão)",
    "cancelada": "Cancelada",
    "removida": "Remoção informada",
    "substituida": "Substituída ao reagendar",
}


# Posts que não saíram e esperam o aprovador: passaram da tolerância de atraso ou a rede recusou o envio.
STATUS_AGUARDA_DECISAO = ("atrasado_decisao", "falhou")
# Barrada porque o ok caiu: o caminho é uma versão nova com um ok novo, e não insistir nesta ordem.
OK_RETIRADO = ("revisao_substituida_ou_nao_aprovada", "revisao_substituida_antes_do_envio")
# Quando a rede pede pausa, a ordem volta para a fila e tenta de novo neste intervalo, dentro da tolerância de atraso.
ESPERA_LIMITE_REDE_SEGUNDOS = 600
# Um envio normal termina em poucos minutos. Passou disto, o processo caiu: a ordem vira "incerta" e só é consultada.
ENVIO_PARADO_SEGUNDOS = 1800
# O ok caiu com quem o deu ou com a marca: a ordem espera outro aprovador.
OK_PERDIDO_PESSOA = "ok_perdido_pessoa"
OK_PERDIDO_MARCA = "ok_perdido_marca"
# O que o contêiner da Meta respondeu quando a resposta do envio se perdeu.
SAIU_SEM_LINK = "saiu_sem_link"
NAO_SAIU_META = "nao_saiu_meta_confirmou"
NAO_SAIU_PAROU_ANTES = "nao_saiu_parou_antes"
NAO_SAIU = (NAO_SAIU_META, NAO_SAIU_PAROU_ANTES)
# “Pronto, não publicado” só vale como “não saiu” quando o pedido já não pode estar a caminho.
PEDIDO_A_CAMINHO_SEGUNDOS = 300
PROCURAR_LINK_SEGUNDOS = 600
CONTEINER_VALE_SEGUNDOS = 86400
REVER_CONTEINER_SEGUNDOS = 600


def redes_sem_rotulo_de_ia(peca: dict[str, Any]) -> list[str]:
    """Redes do post a que o painel não consegue mandar o rótulo. No TikTok, a opção que existe é só de vídeo."""
    video = any(str(a.get("mime_type") or "").startswith("video/") for a in peca["arquivos"])
    com = {"instagram", "tiktok"} if video else {"instagram"}
    redes = dict.fromkeys(normalizar_slug_rede(r) or r for r in peca["redes"])
    return [(obter_rede(r) or {"nome": r})["nome"] for r in redes if r not in com]


class OrdemErro(RuntimeError):
    """Erro base de ordem de envio."""


class OrdemAcessoNegadoErro(OrdemErro):
    """Usuário sem permissão ou marca fora de escopo."""


class OrdemNaoEncontradaErro(OrdemErro):
    """Ordem ou entidade relacionada não encontrada."""


class OrdemConflitoErro(OrdemErro):
    """Conflito de unicidade ou estado incompatível."""


class OrdemValidacaoErro(OrdemErro):
    """Dados de agendamento, revisão ou recibo inválidos."""


class _EnvioBarrado(Exception):
    """O post não pode mais sair. Atravessa o conector, que por isso não publica; `motivo` diz como parar a ordem."""

    def __init__(self, motivo: dict[str, str]) -> None:
        super().__init__(motivo["evento"])
        self.motivo = motivo


def _iso_from_clock(clock: Callable[[], float]) -> str:
    return dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(valor: str | None) -> dt.datetime | None:
    if not valor or not isinstance(valor, str):
        return None
    raw = valor.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def parse_agendado_para(valor: str | None, fuso_marca: str) -> str | None:
    """Converte data/hora ISO ou local da marca para ISO-8601 UTC (`...Z`)."""
    if valor is None:
        return None
    raw = str(valor).strip()
    if not raw:
        return None
    iso_in = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = dt.datetime.fromisoformat(iso_in)
    except ValueError as exc:
        raise OrdemValidacaoErro(f"Data/hora de agendamento inválida: {valor}") from exc
    if parsed.tzinfo is None:
        try:
            tz = ZoneInfo(fuso_marca or "America/Sao_Paulo")
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("America/Sao_Paulo")
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def formatar_horario_marca(utc_iso: str | None, fuso_marca: str) -> tuple[str, str]:
    """Retorna `(texto_legivel, valor_datetime_local)` no fuso IANA da marca."""
    parsed = _parse_utc_iso(utc_iso)
    if not parsed:
        return "Imediato", ""
    try:
        tz = ZoneInfo(fuso_marca or "America/Sao_Paulo")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("America/Sao_Paulo")
    local = parsed.astimezone(tz)
    return f"{local.strftime('%d/%m/%Y %H:%M')} ({fuso_marca})", local.strftime("%Y-%m-%dT%H:%M")


def horarios_do_calendario(pecas, fuso_marca: str) -> list[dt.datetime]:
    """Resolve as previsões completas no fuso da marca, na ordem de publicação."""
    horarios = []
    for peca in pecas:
        previsto = peca["agendado_para"]
        if not previsto or len(previsto) <= 10:
            raise OrdemValidacaoErro("O calendário precisa ter data e hora para programar o envio.")
        horario = _parse_utc_iso(parse_agendado_para(previsto, fuso_marca))
        if horarios and horario < horarios[-1]:
            raise OrdemValidacaoErro("Os horários do calendário precisam seguir a ordem da sequência.")
        horarios.append(horario)
    return horarios


def _conferir_horario_calendario(pecas, confirmado: str | None, fuso_marca: str) -> None:
    horarios = horarios_do_calendario(pecas, fuso_marca)
    if confirmado != referencia_horarios_calendario(horarios):
        raise OrdemConflitoErro("O horário do calendário mudou ou não foi confirmado. Atualize a Agenda.")


def referencia_horarios_calendario(horarios: list[dt.datetime]) -> str:
    return ",".join(horario.isoformat().replace("+00:00", "Z") for horario in horarios)


def _auditar_ordem(
    conn,
    *,
    ordem_id: int,
    quando: str,
    evento: str,
    status_anterior: str = "",
    status_novo: str = "",
    usuario_id: int | None = None,
    username: str = "",
    detalhe: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO auditoria_ordens (
            ordem_id, quando, evento, status_anterior, status_novo,
            usuario_id, username, detalhe
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (ordem_id, quando, evento, status_anterior, status_novo, usuario_id, username, detalhe[:500]),
    )


def _registrar_alerta_conta(conn, *, conta_postiz_id: str, mensagem: str, quando: str) -> None:
    alerta_id = f"conta-desconectada:{conta_postiz_id}"
    conn.execute(
        """
        INSERT INTO alertas (id, origem, severidade, codigo, conta_id, mensagem, criado_em, resolvido_em)
        VALUES (?, 'ordens', 'critico', 'conta_desconectada', ?, ?, ?, NULL)
        ON CONFLICT(id) DO UPDATE SET
            severidade = 'critico',
            mensagem = excluded.mensagem,
            criado_em = excluded.criado_em,
            resolvido_em = NULL
        """,
        (alerta_id, conta_postiz_id, mensagem[:300], quando),
    )


def _selecionar_legenda(legendas: dict[str, str], rede_slug: str, provedor: str) -> str:
    if not isinstance(legendas, dict):
        return ""
    for key in (rede_slug, provedor):
        if key in legendas and isinstance(legendas[key], str):
            return legendas[key]
    for k, v in legendas.items():
        if normalizar_slug_rede(k) == rede_slug and isinstance(v, str):
            return v
    for v in legendas.values():
        if isinstance(v, str) and v.strip():
            return v
    return ""


def conta_aceita_story_automatico(conta_postiz_id: str, provedor: str) -> bool:
    return eh_conta_nativa_meta(conta_postiz_id) and provedor == NATIVE_PROVEDOR


def _validar_ordem_story_instagram(conta_postiz_id: str, provedor: str, arquivos: list[dict]) -> None:
    if not conta_aceita_story_automatico(conta_postiz_id, provedor):
        raise OrdemValidacaoErro("Story automático exige uma conta comercial no conector nativo do Instagram.")
    if len(arquivos) != 1:
        raise OrdemValidacaoErro("Cada Story leva uma imagem ou um vídeo.")
    mime = str(arquivos[0].get("mime_type") or "").strip().lower()
    if mime not in STORY_URL_FIELDS and mime not in ("image/png", "image/webp"):
        raise OrdemValidacaoErro("Story do Instagram aceita uma imagem JPEG, PNG ou WEBP, ou um vídeo MP4.")


def _validar_fotos_instagram(cfg: AppConfig, peca) -> None:
    """Última barreira: o Estúdio já resolve isto, mas ZIP e linha de comando não passam por ele."""
    fotos = [
        (str(a.get("nome") or "foto"), cfg.media_dir / str(a.get("storage_relpath") or ""))
        for a in json.loads(peca["arquivos_json"]) if str(a.get("mime_type") or "").startswith("image/")
    ]
    try:
        motivo = next((m for _, m in conferir_para_instagram(fotos, story=eh_formato_story(peca["formato"])) if m), "")
    except ImagemErro as exc:
        raise OrdemValidacaoErro(str(exc)) from exc
    if motivo:
        raise OrdemValidacaoErro(f"{motivo} Abra o post em “Editar no Estúdio” e salve: o painel corta, e você confere antes do ok.")


def _resolver_backend(publicador: PublicadorSocial, conta_postiz_id: str | None) -> PublicadorSocial:
    if isinstance(publicador, RoteadorPublicador):
        return publicador.resolver_por_conta(conta_postiz_id)
    return publicador


def _montar_settings_postiz(
    rede: dict[str, Any],
    peca: dict[str, Any],
    opcoes: dict[str, Any],
    *,
    conta_provedor: str | None = None,
) -> dict[str, Any]:
    provedor = conta_provedor or rede.get("provedor") or ""
    settings: dict[str, Any] = {"__type": provedor}
    if provedor == "instagram-unified":
        settings["formato"] = str(peca.get("peca_formato") or "").strip().lower()
        settings["alt_text"] = str(peca.get("texto_alternativo") or "").strip()
        settings["feito_com_ia"] = bool(peca.get("feito_com_ia"))
    elif provedor == "instagram-standalone":
        settings["post_type"] = opcoes.get("post_type") or "post"
    elif provedor == "tiktok-business":
        settings["privacy_level"] = opcoes.get("privacy_level") or "PUBLIC_TO_EVERYONE"
        settings["content_posting_method"] = opcoes.get("content_posting_method") or "DIRECT_POST"
        settings["duet"] = bool(opcoes.get("duet", False))
        settings["stitch"] = bool(opcoes.get("stitch", False))
        settings["comment"] = bool(opcoes.get("comment", True))
        for chave in ("video_made_with_ai", "brand_organic_toggle", "brand_content_toggle"):
            if chave in opcoes:
                settings[chave] = opcoes[chave]
        if peca.get("feito_com_ia"):
            settings["video_made_with_ai"] = True
        if opcoes.get("direitos_voz_musica_confirmados"):
            settings["autoAddMusic"] = "no"
    elif provedor == "youtube":
        settings["title"] = (opcoes.get("title") or peca.get("peca_titulo") or "")[:100]
        settings["type"] = opcoes.get("privacy") or "public"
    elif provedor == "pinterest":
        if opcoes.get("board"):
            settings["board"] = opcoes["board"]
        if peca.get("peca_titulo"):
            settings["title"] = str(peca["peca_titulo"])[:100]
    return settings


def _calcular_payload_hash(
    *,
    manifesto_hash: str,
    codigo_peca: str,
    conta_id: int,
    modo: str,
    legenda: str,
    agendado_para: str | None,
    opcoes: dict[str, Any],
) -> str:
    base = json.dumps(
        {
            "manifesto_hash": manifesto_hash,
            "codigo_peca": codigo_peca,
            "conta_id": conta_id,
            "modo": modo,
            "legenda": legenda,
            "agendado_para": agendado_para,
            "opcoes": opcoes,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def _contexto_peca_envio(
    conn, sessao: SessaoAtiva, lote_id: int, revisao_id: int, peca_id: int, *, aprovar_sequencia: bool = False,
):
    if not sessao.pode_decidir:
        raise OrdemAcessoNegadoErro("Somente aprovadores podem autorizar ordens de publicação.")

    lote = conn.execute(
        """
        SELECT l.*, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso, m.ativa AS marca_ativa
          FROM lotes l
          JOIN marcas m ON m.id = l.marca_id
         WHERE l.id = ?
        """,
        (lote_id,),
    ).fetchone()
    if not lote or not lote["marca_ativa"] or not sessao.tem_marca(int(lote["marca_id"])):
        raise OrdemAcessoNegadoErro("Post não encontrado.")

    if int(lote["revisao_atual_id"] or 0) != int(revisao_id):
        raise OrdemConflitoErro("Este post mudou. Só a versão atual pode sair.")

    revisao = conn.execute(
        "SELECT * FROM lote_revisoes WHERE id = ? AND lote_id = ?",
        (revisao_id, lote_id),
    ).fetchone()
    if not revisao:
        raise OrdemNaoEncontradaErro("Não achei esta versão.")
    peca = conn.execute(
        f"""
        SELECT p.*, {PECA_APROVADA_SQL} AS aprovada
          FROM lote_pecas p JOIN lote_revisoes r ON r.id = p.revisao_id
         WHERE p.id = ? AND r.id = ?
        """,
        (peca_id, revisao_id),
    ).fetchone()
    if not peca:
        raise OrdemNaoEncontradaErro("Post não encontrado nesta versão.")
    sequencia = consultar_sequencia_stories(conn, peca)
    if not aprovar_sequencia and any(not story["aprovada"] for story in sequencia):
        raise OrdemConflitoErro("Aprove a sequência de Stories na Agenda antes de programar este post.")
    return lote, revisao, peca, sequencia


def _registrar_ordem_envio(
    conn,
    cfg: AppConfig,
    sessao: SessaoAtiva,
    lote,
    revisao,
    peca,
    *,
    conta_id: int,
    agendado_para: str | None,
    opcoes: dict[str, Any] | None = None,
    rede_agenda: str | None = None,
    modo_agenda: str | None = None,
    aprovar_peca: bool = False,
    exigir_horario_futuro: bool = False,
    destino_unico: bool = False,
    usar_previsao: bool = False,
    clock: Callable[[], float],
) -> dict[str, Any]:
    lote_id, revisao_id, peca_id = lote["id"], revisao["id"], peca["id"]
    opcoes_norm = dict(opcoes or {})
    agora = _iso_from_clock(clock)
    precisa_aprovar = not peca["aprovada"]
    if precisa_aprovar and not (aprovar_peca and revisao["status"] == "aguardando_decisao"):
        raise OrdemValidacaoErro("Este post ainda não tem ok.")

    conta = conn.execute(
        "SELECT * FROM contas_sociais WHERE id = ? AND ativa = 1",
        (conta_id,),
    ).fetchone()
    if not conta:
        raise OrdemNaoEncontradaErro("Conta social não encontrada ou inativa.")
    if int(conta["marca_id"]) != int(lote["marca_id"]):
        raise OrdemAcessoNegadoErro("A conta social selecionada pertence a outra marca.")

    rede = obter_rede(conta["rede_slug"]) or obter_rede_por_provedor(conta["provedor"])
    if not rede:
        raise OrdemValidacaoErro(f"Rede da conta não reconhecida: {conta['provedor']}")
    # Vale em todo caminho que cria envio: o ok foi dado para as redes que o post dizia.
    redes_peca = json.loads(peca["redes_json"]) or ["instagram"]
    if (rede_agenda and rede["slug"] != rede_agenda) or rede["slug"] not in map(normalizar_slug_rede, redes_peca):
        raise OrdemValidacaoErro("Esta conta é de outra rede.")
    if conta["desconectada"]:
        raise OrdemValidacaoErro("A conta selecionada está desconectada.")

    modo_rede = resolver_modo_efetivo(rede, autorizar_gasto_x=cfg.autorizar_gasto_x)
    if conta["modo"] == "manual_assistido":
        modo = "manual_assistido"
    elif modo_rede != "automatico":
        raise OrdemValidacaoErro(
            f"A rede '{rede['nome']}' exige modo manual assistido na configuração atual."
        )
    else:
        modo = "automatico"
    if modo_agenda is not None and modo != modo_agenda:
        raise OrdemConflitoErro("O modo desta conta mudou. Atualize a Agenda antes de confirmar.")
    if rede["slug"] == "tiktok" and modo == "automatico" and any(
        arq.get("mime_type", "").startswith("video/") for arq in json.loads(peca["arquivos_json"])
    ):
        if (
            opcoes_norm.get("publico_tiktok") is not True
            or opcoes_norm.get("direitos_voz_musica_confirmados") is not True
            or any(type(opcoes_norm.get(k)) is not bool for k in OPCOES_VIDEO_TIKTOK)
        ):
            raise OrdemValidacaoErro(
                "Confirme que o vídeo do TikTok será público, os direitos e todas as opções do vídeo. "
                "As perguntas estão na Agenda, ao abrir o post."
            )

    if usar_previsao and not peca["agendado_para"]:
        raise OrdemValidacaoErro("Este post não tem horário previsto. Escolha um horário ou publique agora.")
    if exigir_horario_futuro and not agendado_para:
        raise OrdemValidacaoErro("Preencha a data e a hora antes de salvar o agendamento.")
    bruto_ag = agendado_para if agendado_para is not None else peca["agendado_para"]
    agendado_utc = parse_agendado_para(bruto_ag, lote["marca_fuso"]) if bruto_ag else None
    agenda_local = bool(agendado_utc) and modo == "automatico"
    if modo_agenda == "manual_assistido" and agendado_utc:
        raise OrdemValidacaoErro("A publicação manual não pode ser agendada aqui.")

    legendas = json.loads(peca["legendas_json"])
    legenda_rede = _selecionar_legenda(legendas, rede["slug"], conta["provedor"])
    payload_hash = _calcular_payload_hash(
        manifesto_hash=revisao["manifesto_hash"],
        codigo_peca=peca["codigo_peca"],
        conta_id=int(conta["id"]),
        modo=modo,
        legenda=legenda_rede,
        agendado_para=agendado_utc,
        opcoes=opcoes_norm,
    )

    existente = conn.execute(
        """SELECT * FROM ordens_envio
            WHERE peca_id = ? AND revisao_id = ? AND conta_id = ? AND status NOT IN ('removida', 'substituida')""",
        (peca_id, revisao_id, conta_id),
    ).fetchone()
    if existente:
        if destino_unico and existente["status"] == "cancelada":
            raise OrdemConflitoErro("O envio anterior foi cancelado. Revise a publicação antes de programar de novo.")
        if precisa_aprovar:
            raise OrdemConflitoErro("Este post já tinha um envio, e o ok dele caiu.")
        # O reagendamento altera a hora vigente sem reescrever o hash da intenção inicial.
        if existente["agendado_para"] == agendado_utc and hmac.compare_digest(existente["payload_sha256"], payload_hash):
            return {
                "ordem": dict(existente), "codigo_peca": peca["codigo_peca"], "marca_fuso": lote["marca_fuso"],
                "marca_slug": lote["marca_slug"],
                "criada": False, "idempotente": True,
            }
        if existente["status"] == "publicada" and existente["detalhe"] == RECIBO_STORY_CONFIRMADO:
            raise OrdemConflitoErro(
                "Este Story já foi publicado. Se você o apagou no Instagram, registre a remoção em Publicação antes de agendar novamente."
            )
        raise OrdemConflitoErro(
            "Este post já tem um envio nesta conta, com outro horário ou opção."
        )
    if destino_unico and conn.execute(
        """SELECT 1 FROM ordens_envio
            WHERE peca_id = ? AND revisao_id = ? AND rede_slug = ?
              AND status NOT IN ('removida', 'substituida', 'cancelada')""",
        (peca_id, revisao_id, rede["slug"]),
    ).fetchone():
        raise OrdemConflitoErro("Já existe um envio deste post neste destino. Confira a Agenda antes de tentar novamente.")

    if (
        not exigir_horario_futuro and eh_formato_story(peca["formato"])
        and conn.execute(
            """SELECT 1 FROM ordens_envio
                WHERE peca_id = ? AND revisao_id = ? AND conta_id = ? AND status = 'removida' LIMIT 1""",
            (peca_id, revisao_id, conta_id),
        ).fetchone()
    ):
        if not agendado_para or not agendado_utc:
            raise OrdemValidacaoErro("Escolha uma nova data e hora para republicar este Story.")
        exigir_horario_futuro = True

    if agendado_utc and _parse_utc_iso(agendado_utc).timestamp() <= clock():
        if agendado_para is None:
            raise OrdemValidacaoErro("O horário previsto deste post já passou. Escolha um novo horário ou publique agora.")
        raise OrdemValidacaoErro("Escolha uma data e hora futuras para salvar o agendamento.")
    if modo == "automatico":
        hoje_dam = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc).date().isoformat()
        motivo_dam = verificar_bloqueio_direitos_arquivos(
            conn, marca_id=int(lote["marca_id"]), arquivos=json.loads(peca["arquivos_json"] or "[]"), hoje_iso=hoje_dam
        )
        if motivo_dam:
            raise OrdemValidacaoErro(f"Publicação bloqueada: {motivo_dam}")
    if modo == "automatico" and rede["slug"] == "instagram" and eh_formato_story(peca["formato"]):
        _validar_ordem_story_instagram(conta["postiz_id"], conta["provedor"], json.loads(peca["arquivos_json"]))
    if modo == "automatico" and rede["slug"] == "instagram":
        _validar_fotos_instagram(cfg, peca)
        if peca["feito_com_ia"] and not eh_conta_nativa_meta(conta["postiz_id"]):
            raise OrdemValidacaoErro(
                "Esta conta está ligada pelo Postiz, que não manda o rótulo de IA ao Instagram. "
                "Ligue a conta direto em Redes, ou publique você pelo aplicativo."
            )

    if precisa_aprovar:
        inserir_aprovacao_peca(conn, sessao, peca_id, agora)
    cur = conn.execute(
        """
        INSERT INTO ordens_envio (
            marca_id, lote_id, revisao_id, peca_id, conta_id,
            rede_slug, modo, status, agendado_para, agendamento_local,
            autorizado_por_usuario_id, autorizado_por_username, autorizado_em,
            payload_sha256, opcoes_json, detalhe, criado_em, atualizado_em
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'intencao', ?, ?, ?, ?, ?, ?, ?, '', ?, ?)
        """,
        (
            int(lote["marca_id"]),
            lote_id,
            revisao_id,
            peca_id,
            int(conta["id"]),
            rede["slug"],
            modo,
            agendado_utc,
            int(agenda_local),
            sessao.usuario_id,
            sessao.username,
            agora,
            payload_hash,
            json.dumps(opcoes_norm, ensure_ascii=False, sort_keys=True),
            agora,
            agora,
        ),
    )
    ordem_id = int(cur.lastrowid)
    _auditar_ordem(
        conn,
        ordem_id=ordem_id,
        quando=agora,
        evento="criada",
        status_anterior="",
        status_novo="intencao",
        usuario_id=sessao.usuario_id,
        username=sessao.username,
        detalhe=f"modo={modo};rede={rede['slug']};agendado={agendado_utc or 'imediato'}",
    )
    row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
    return {
        "ordem": dict(row), "codigo_peca": peca["codigo_peca"], "marca_fuso": lote["marca_fuso"],
        "marca_slug": lote["marca_slug"],
        "criada": True, "idempotente": False,
    }


def criar_ordem_envio(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    revisao_id: int,
    peca_id: int,
    conta_id: int,
    agendado_para: str | None = None,
    opcoes: dict[str, Any] | None = None,
    rede_agenda: str | None = None,
    modo_agenda: str | None = None,
    aprovar_peca: bool = False,
    exigir_horario_futuro: bool = False,
    somente_avulsa: bool = False,
    horario_calendario: bool = False,
    usar_previsao: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cria ordem idempotente para uma peça da revisão vigente."""
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        lote, revisao, peca, sequencia = _contexto_peca_envio(conn, sessao, lote_id, revisao_id, peca_id)
        if somente_avulsa and sequencia:
            raise OrdemConflitoErro("Atualize a página e selecione a sequência de Stories inteira.")
        if horario_calendario:
            _conferir_horario_calendario([peca], agendado_para, lote["marca_fuso"])
        return _registrar_ordem_envio(
            conn, cfg, sessao, lote, revisao, peca, conta_id=conta_id, agendado_para=agendado_para,
            opcoes=opcoes, rede_agenda=rede_agenda, modo_agenda=modo_agenda,
            aprovar_peca=aprovar_peca, exigir_horario_futuro=exigir_horario_futuro or horario_calendario,
            destino_unico=somente_avulsa, usar_previsao=usar_previsao, clock=clock,
        )


def agendar_perfis(
    cfg: AppConfig, sessao: SessaoAtiva, *, lote_id: int, revisao_id: int, peca_id: int,
    conta_ids: list[int], rede: str, modo: str, agendado_para: str,
    opcoes: dict[str, bool], clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Uma seleção explícita de perfis; qualquer conflito desfaz todas as novas ordens."""
    if not 2 <= len(conta_ids) <= 50 or len(set(conta_ids)) != len(conta_ids):
        raise OrdemValidacaoErro("Selecione de 2 a 50 perfis diferentes.")
    if not obter_rede(rede) or modo not in ("automatico", "manual_assistido"):
        raise OrdemValidacaoErro("Confira a rede e o modo de publicação.")
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        lote, revisao, peca, sequencia = _contexto_peca_envio(conn, sessao, lote_id, revisao_id, peca_id)
        if sequencia:
            raise OrdemConflitoErro("Programe a sequência completa de Stories no envio individual.")
        horario = parse_agendado_para(agendado_para, lote["marca_fuso"])
        if not horario or _parse_utc_iso(horario).timestamp() <= clock():
            raise OrdemValidacaoErro("Escolha uma data e hora futuras para os perfis selecionados.")
        criadas = 0
        for conta_id in conta_ids:
            # A exclusividade aqui é por perfil, não por rede. Reutilize as mesmas
            # verificações de revisão, destino, direitos e opções da Agenda.
            resultado = _registrar_ordem_envio(
                conn, cfg, sessao, lote, revisao, peca, conta_id=conta_id,
                agendado_para=agendado_para, rede_agenda=rede,
                exigir_horario_futuro=True, opcoes=opcoes, clock=clock,
            )
            ordem = resultado["ordem"]
            if ordem["modo"] != modo or ordem["status"] != "intencao":
                raise OrdemConflitoErro("Confira o modo e o estado de cada perfil antes de agendar.")
            criadas += int(resultado["criada"])
        return {"marca_slug": lote["marca_slug"], "criadas": criadas}


def _substituir_stories_pendentes(conn, sessao, revisao_id, conta_id, sequencia, agora):
    """Libera apenas envios ainda locais que dependiam de um Story removido."""
    ordens = conn.execute(
        """SELECT id, peca_id, status, opcoes_json, postiz_post_id, rede_post_id, rede_url, publicada_em
             FROM ordens_envio WHERE revisao_id = ? AND conta_id = ? AND rede_slug = 'instagram'""",
        (revisao_id, conta_id),
    ).fetchall()
    pecas = {story["id"] for story in sequencia}
    historico = {ordem["id"] for ordem in ordens if ordem["status"] == "removida" and ordem["peca_id"] in pecas}
    if not historico:
        return

    vigentes = {ordem["peca_id"]: ordem for ordem in ordens if ordem["status"] not in ("removida", "substituida")}
    for story in sequencia:
        ordem = vigentes.get(story["id"])
        if not ordem or json.loads(ordem["opcoes_json"]).get("ordem_story_anterior") not in historico:
            continue
        if ordem["status"] not in ("intencao", "atrasado_decisao", "cancelada") or any(
            ordem[campo] for campo in ("postiz_post_id", "rede_post_id", "rede_url", "publicada_em")
        ):
            # Deixa qualquer envio iniciado/confirmado intacto; a unicidade impedirá novo agendamento.
            continue
        conn.execute(
            "UPDATE ordens_envio SET status = 'substituida', atualizado_em = ? WHERE id = ?",
            (agora, ordem["id"]),
        )
        _auditar_ordem(
            conn, ordem_id=ordem["id"], quando=agora, evento="story_pendente_substituido",
            status_anterior=ordem["status"], status_novo="substituida",
            usuario_id=sessao.usuario_id, username=sessao.username,
        )
        historico.add(ordem["id"])


def agendar_sequencia_stories(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    lote_id: int,
    revisao_id: int,
    peca_id: int,
    conta_id: int,
    agendado_para: str | None,
    horario_calendario: bool = False,
    aprovar_pecas: bool = False,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Agenda a sequência completa em ordem numa única transação."""
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        lote, revisao, _, sequencia = _contexto_peca_envio(
            conn, sessao, lote_id, revisao_id, peca_id, aprovar_sequencia=aprovar_pecas,
        )
        if not sequencia or sequencia[0]["id"] != peca_id:
            raise OrdemConflitoErro("A sequência selecionada mudou. Atualize a página.")
        if horario_calendario:
            _conferir_horario_calendario(sequencia, agendado_para, lote["marca_fuso"])

        _substituir_stories_pendentes(conn, sessao, revisao_id, conta_id, sequencia, _iso_from_clock(clock))
        anterior = None
        resultados = []
        for story in sequencia:
            try:
                resultado = _registrar_ordem_envio(
                    conn, cfg, sessao, lote, revisao, story,
                    conta_id=conta_id, agendado_para=story["agendado_para"] if horario_calendario else agendado_para,
                    exigir_horario_futuro=True,
                    rede_agenda="instagram" if horario_calendario else None,
                    modo_agenda="automatico" if horario_calendario else None,
                    destino_unico=True, aprovar_peca=aprovar_pecas,
                    opcoes={"ordem_story_anterior": anterior}, clock=clock,
                )
            except OrdemConflitoErro as err:
                raise OrdemConflitoErro(
                    f"Não foi possível salvar a sequência inteira. {story['titulo']}: {err}"
                ) from err
            anterior = resultado["ordem"]["id"]
            resultados.append(resultado)

        return {
            **resultados[0],
            "criada": any(resultado["criada"] for resultado in resultados),
            "idempotente": all(resultado["idempotente"] for resultado in resultados),
        }


def _carregar_contexto_ordem(conn, ordem_id: int):
    return conn.execute(
        f"""
        SELECT o.*,
               m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso, m.ativa AS marca_ativa,
               l.codigo AS lote_codigo, l.nome AS lote_nome, l.revisao_atual_id AS lote_revisao_atual_id,
               r.rotulo AS revisao_rotulo, r.manifesto_hash, {PECA_APROVADA_SQL} AS peca_aprovada,
               p.codigo_peca, p.titulo AS peca_titulo, p.formato AS peca_formato,
               p.legendas_json, p.texto_alternativo, p.srt, p.arquivos_json, p.primeiro_comentario AS peca_primeiro_comentario, p.feito_com_ia,
               c.postiz_id AS conta_postiz_id, c.provedor AS conta_provedor,
               c.nome AS conta_nome, c.ativa AS conta_ativa, c.desconectada AS conta_desconectada,
               c.modo AS conta_modo, c.marca_id AS conta_marca_id
          FROM ordens_envio o
          JOIN marcas m ON m.id = o.marca_id
          JOIN lotes l ON l.id = o.lote_id
          JOIN lote_revisoes r ON r.id = o.revisao_id AND r.lote_id = l.id
          JOIN lote_pecas p ON p.id = o.peca_id AND p.revisao_id = r.id
          JOIN contas_sociais c ON c.id = o.conta_id
         WHERE o.id = ?
        """,
        (ordem_id,),
    ).fetchone()


def aguarda_decisao(ordem) -> bool:
    """O post não saiu e nada foi publicado: atrasou, a rede recusou, ou a conta ou o arquivo barraram o envio."""
    if ordem["status"] == "bloqueada":
        return ordem["detalhe"] not in OK_RETIRADO and ordem["lote_revisao_atual_id"] == ordem["revisao_id"]
    return ordem["status"] in STATUS_AGUARDA_DECISAO


def _ok_perdido(conn, *, marca_id: int, marca_ativa: Any, autorizado_por: int) -> str:
    """Motivo pelo qual a autorização desta ordem não vale mais, ou texto vazio."""
    if not marca_ativa:
        return OK_PERDIDO_MARCA
    return "" if pessoa_decide(conn, marca_id, usuario_id=autorizado_por) else OK_PERDIDO_PESSOA


def _adiada_em(conn, ordem_id: int) -> dt.datetime | None:
    """Última vez em que a rede pediu pausa e a ordem voltou para a fila."""
    return _parse_utc_iso(conn.execute(
        "SELECT MAX(quando) FROM auditoria_ordens WHERE ordem_id = ? AND evento = 'adiada_limite_rede'", (ordem_id,)
    ).fetchone()[0])


def _por_que_nao_sai(conn, cfg: AppConfig, ctx, agora_ts: float) -> dict[str, str] | None:
    """A única conferência de “ainda pode sair?”. Devolve como parar a ordem, ou None se pode.

    É feita ao reservar, depois do upload e, dentro do conector, colada ao pedido que publica.
    """
    perdido = _ok_perdido(
        conn, marca_id=ctx["marca_id"], marca_ativa=ctx["marca_ativa"], autorizado_por=ctx["autorizado_por_usuario_id"]
    )
    if perdido:
        return {"status": "atrasado_decisao", "evento": "ok_perdido", "detalhe": perdido}
    if int(ctx["lote_revisao_atual_id"] or 0) != int(ctx["revisao_id"]) or not ctx["peca_aprovada"]:
        return {"status": "bloqueada", "evento": "bloqueada_revisao", "detalhe": "revisao_substituida_ou_nao_aprovada"}
    if not ctx["conta_ativa"] or ctx["conta_desconectada"] or ctx["conta_marca_id"] != ctx["marca_id"]:
        return {"status": "bloqueada", "evento": "bloqueada_conta", "detalhe": "conta_desconectada"}
    rede = obter_rede(ctx["rede_slug"]) or obter_rede_por_provedor(ctx["conta_provedor"])
    if (
        ctx["conta_modo"] != "automatico"
        or not rede
        or resolver_modo_efetivo(rede, autorizar_gasto_x=cfg.autorizar_gasto_x) != "automatico"
    ):
        return {"status": "bloqueada", "evento": "bloqueada_modo", "detalhe": "modo_automatico_nao_autorizado"}
    direitos = verificar_bloqueio_direitos_arquivos(
        conn, marca_id=int(ctx["marca_id"]), arquivos=json.loads(ctx["arquivos_json"] or "[]"),
        hoje_iso=dt.datetime.fromtimestamp(agora_ts, tz=dt.timezone.utc).date().isoformat(),
    )
    if direitos:
        return {"status": "bloqueada", "evento": "bloqueada_direitos_dam", "detalhe": f"direitos_dam_bloqueados:{direitos}"}
    # Máquina desligada, ou dormindo no meio do envio: com mais de 2h de atraso, NUNCA publica sozinho.
    # “Publicar agora” não tem horário: a tolerância conta a partir do ok.
    previsto = _parse_utc_iso(ctx["agendado_para"]) or _parse_utc_iso(ctx["autorizado_em"])
    atraso = agora_ts - previsto.timestamp() if previsto else 0
    if atraso > cfg.ordem_atraso_limite_segundos:
        detalhe = f"atraso_segundos={int(atraso)};limite={cfg.ordem_atraso_limite_segundos}"
        if _adiada_em(conn, ctx["id"]):
            detalhe = "limite_rede_gt_2h"
        return {"status": "atrasado_decisao", "evento": "atrasada_aguardando_decisao", "detalhe": detalhe}
    return None


def _parar_ordem(conn, ctx, *, status: str, evento: str, detalhe: str, quando: str) -> dict[str, Any]:
    """Tira a ordem de onde ela foi lida. Se nesse meio tempo ela andou, não mexe: quem chegou primeiro vale."""
    parou = conn.execute(
        "UPDATE ordens_envio SET status = ?, detalhe = ?, atualizado_em = ? WHERE id = ? AND status = ?",
        (status, detalhe, quando, ctx["id"], ctx["status"]),
    ).rowcount == 1
    if parou:
        _auditar_ordem(
            conn, ordem_id=ctx["id"], quando=quando, evento=evento,
            status_anterior=ctx["status"], status_novo=status, detalhe=detalhe,
        )
    row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ctx["id"],)).fetchone()
    return {"ordem": dict(row), "acao": status} if parou else {"ordem": dict(row), "acao": "ignorada", "motivo": "estado_mudou"}


def _tem_tentativa_anterior(cfg: AppConfig, ordem_id: int, agora_ts: float) -> bool:
    """A pessoa mandou de novo. O “não saiu” era verdade na hora, e o pedido pode ter chegado depois."""
    desde = _iso_from_clock(lambda: agora_ts - CONTEINER_VALE_SEGUNDOS)
    with connect(cfg.db_path) as conn:
        return conn.execute(
            "SELECT 1 FROM ordens_envio o JOIN auditoria_ordens a ON a.ordem_id = o.id AND a.evento = 'pediu_para_publicar'"
            " WHERE o.id = ? AND o.status = 'intencao' AND o.conteiner_id <> '' AND a.quando >= ?", (ordem_id, desde),
        ).fetchone() is not None


def executar_ordem(
    cfg: AppConfig,
    ordem_id: int,
    publicador: PublicadorSocial,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Envia uma ordem automática na hora dela, conferindo de novo pessoa, marca, versão e conta."""
    agora = _iso_from_clock(clock)
    now_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)
    try:
        sem_resposta = False
        if _tem_tentativa_anterior(cfg, ordem_id, clock()):
            anterior = reconciliar_ordem(cfg, ordem_id, publicador, clock=clock)
            if anterior["alterada"]:
                return {"ordem": anterior["ordem"], "acao": anterior["ordem"]["status"]}
    except PublicadorErro:
        sem_resposta = True

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx:
            raise OrdemNaoEncontradaErro(f"Ordem {ordem_id} não encontrada.")

        if ctx["modo"] != "automatico":
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": "manual_assistido"}
        if ctx["status"] != "intencao":
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": f"status:{ctx['status']}"}

        ag_dt = _parse_utc_iso(ctx["agendado_para"])
        # A espera é sempre aqui dentro: nenhuma rede ou agendador externo recebe o post antes da hora.
        if ag_dt is not None and ag_dt > now_dt:
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": "aguardando_horario"}

        motivo = _por_que_nao_sai(conn, cfg, ctx, clock())
        if motivo:
            return _parar_ordem(conn, ctx, **motivo, quando=agora)
        if sem_resposta:
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": "tentativa_anterior_sem_resposta"}

        adiada_em = _adiada_em(conn, ordem_id)
        if adiada_em is not None and (now_dt - adiada_em).total_seconds() < ESPERA_LIMITE_REDE_SEGUNDOS:
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": "aguardando_limite_rede"}

        opcoes = json.loads(ctx["opcoes_json"] or "{}")
        anterior = opcoes.get("ordem_story_anterior")
        if anterior and not conn.execute(
            """SELECT 1 FROM ordens_envio
                 WHERE id = ? AND revisao_id = ? AND conta_id = ? AND status = 'publicada'""",
            (anterior, ctx["revisao_id"], ctx["conta_id"]),
        ).fetchone():
            return {"ordem": dict(ctx), "acao": "ignorada", "motivo": "aguardando_story_anterior"}

        cur = conn.execute(
            "UPDATE ordens_envio SET status = 'reservada', atualizado_em = ?, conteiner_id = ? WHERE id = ? AND status = 'intencao'",
            (agora, "" if eh_conta_nativa_meta(ctx["conta_postiz_id"]) else None, ordem_id),  # vazio: nenhum pedido partiu
        )
        if cur.rowcount != 1:
            row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return {"ordem": dict(row), "acao": "ignorada", "motivo": "reserva_concorrente"}
        _auditar_ordem(
            conn,
            ordem_id=ordem_id,
            quando=agora,
            evento="reservada",
            status_anterior="intencao",
            status_novo="reservada",
        )
        reserva = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        ctx_dict = dict(ctx)
        rede = obter_rede(ctx["rede_slug"]) or obter_rede_por_provedor(ctx["conta_provedor"])

    def _reserva_e_minha(c, atual) -> bool:
        """Enquanto este processo dormia, outro pode ter reservado a ordem de novo: o estado é igual, a reserva não."""
        return atual["status"] == "reservada" and reserva == c.execute(
            "SELECT MAX(id) FROM auditoria_ordens WHERE ordem_id = ? AND evento = 'reservada'", (ordem_id,)
        ).fetchone()[0]

    def _finalizar(
        novo_status: str,
        evento: str,
        detalhe: str = "",
        *,
        revogar: bool = True,
        postiz_post_id: str | None = None,
        rede_post_id: str | None = None,
        rede_url: str | None = None,
        publicada_em: str | None = None,
        marcar_desconectada: bool = False,
    ):
        ts = _iso_from_clock(clock)
        with connect(cfg.db_path) as c:
            c.execute("BEGIN IMMEDIATE")
            atual = c.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            # Um recibo da rede vale mais que qualquer espera: descartá-lo levaria a pessoa a publicar de novo.
            # Menos o da tentativa que já falhou: ele tomaria o lugar da que a pessoa acabou de mandar.
            encerrada = c.execute(
                "SELECT 1 FROM ordens_tentativas_encerradas WHERE postiz_post_id = ?", (postiz_post_id,)
            ).fetchone()
            prova_tardia = bool(rede_post_id or (postiz_post_id and not encerrada)) and atual["status"] in (
                "incerta", "cancelada", "falhou", "bloqueada", "atrasado_decisao", "intencao", "reservada",
            )
            if not _reserva_e_minha(c, atual) and not prova_tardia:
                # A ordem foi dada como parada e resolvida enquanto este envio demorava. Nunca volta para a fila.
                _auditar_ordem(
                    c, ordem_id=ordem_id, quando=ts, evento="resultado_tardio_ignorado",
                    status_anterior=atual["status"], status_novo=atual["status"], detalhe=f"{evento}: {detalhe}",
                )
                return {"ordem": dict(atual), "acao": "ignorada", "motivo": "resultado_tardio"}
            if novo_status == "publicada" and rede_post_id:
                c.execute(
                    """
                    UPDATE ordens_envio
                       SET status = 'publicada',
                           postiz_post_id = COALESCE(?, postiz_post_id),
                           rede_post_id = ?,
                           rede_url = ?,
                           publicada_em = COALESCE(publicada_em, ?),
                           detalhe = ?,
                           atualizado_em = ?
                     WHERE id = ?
                    """,
                    (
                        postiz_post_id,
                        rede_post_id,
                        rede_url,
                        publicada_em or ts,
                        detalhe[:500],
                        ts,
                        ordem_id,
                    ),
                )
            elif postiz_post_id is not None:
                c.execute(
                    "UPDATE ordens_envio SET status = ?, postiz_post_id = ?, detalhe = ?, atualizado_em = ? WHERE id = ?",
                    (novo_status, postiz_post_id, detalhe[:500], ts, ordem_id),
                )
            else:
                c.execute(
                    "UPDATE ordens_envio SET status = ?, detalhe = ?, atualizado_em = ? WHERE id = ?",
                    (novo_status, detalhe[:500], ts, ordem_id),
                )
            if marcar_desconectada:
                c.execute(
                    "UPDATE contas_sociais SET desconectada = 1, atualizado_em = ? WHERE id = ?",
                    (ts, int(ctx_dict["conta_id"])),
                )
                _registrar_alerta_conta(
                    c,
                    conta_postiz_id=str(ctx_dict["conta_postiz_id"]),
                    mensagem=f"Conta {ctx_dict['conta_nome']} ({ctx_dict['rede_slug']}) desconectada no publicador.",
                    quando=ts,
                )
            if revogar:
                revogar_tokens_ordem(cfg, ordem_id, motivo=evento, clock=clock, conn=c)
            _auditar_ordem(
                c,
                ordem_id=ordem_id,
                quando=ts,
                evento=evento,
                status_anterior=atual["status"],
                status_novo=novo_status,
                detalhe=detalhe,
            )
            row = c.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return {"ordem": dict(row), "acao": novo_status}

    def _exigir_que_ainda_possa_sair(c) -> None:
        vivo = _carregar_contexto_ordem(c, ordem_id)
        motivo = _por_que_nao_sai(c, cfg, vivo, clock())
        if not _reserva_e_minha(c, vivo):
            # Alguém já resolveu a ordem enquanto o envio demorava. `_finalizar` só registra; o estado fica como está.
            motivo = {"status": "bloqueada", "evento": "envio_parou_antes_de_publicar", "detalhe": vivo["status"]}
        if motivo:
            raise _EnvioBarrado(motivo)

    def _antes_de_publicar(conteiner: str | None = None) -> None:
        """Confere pela última vez e, na mesma transação, anota a quem perguntar se a resposta se perder."""
        with connect(cfg.db_path) as c:
            c.execute("BEGIN IMMEDIATE")
            _exigir_que_ainda_possa_sair(c)
            c.execute("UPDATE ordens_envio SET conteiner_id = ? WHERE id = ?", (conteiner, ordem_id))
            _auditar_ordem(
                c, ordem_id=ordem_id, quando=_iso_from_clock(clock), evento="pediu_para_publicar",
                status_anterior="reservada", status_novo="reservada", detalhe=f"conteiner={conteiner or ''}",
            )

    def _adiar(evento: str, detalhe: str):
        """Devolve a ordem ao estado anterior à reserva, para uma próxima execução tentar de novo."""
        return _finalizar("intencao", evento, detalhe)

    backend = _resolver_backend(publicador, str(ctx_dict["conta_postiz_id"]))
    eh_nativa = eh_conta_nativa_meta(ctx_dict["conta_postiz_id"])
    story_instagram = ctx_dict["rede_slug"] == "instagram" and eh_formato_story(ctx_dict["peca_formato"])
    arquivos = json.loads(ctx_dict["arquivos_json"])
    if story_instagram:
        try:
            _validar_ordem_story_instagram(ctx_dict["conta_postiz_id"], ctx_dict["conta_provedor"], arquivos)
        except OrdemValidacaoErro as exc:
            return _finalizar("bloqueada", "bloqueada_story_invalido", str(exc))

    try:
        contas_vivas = backend.listar_contas()
    except PublicadorIndisponivelErro as exc:
        return _adiar("adiada_publicador_indisponivel", str(exc))
    except PublicadorErro as exc:
        return _finalizar("falhou", "erro_listar_contas", str(exc), revogar=True)

    conta_viva = next((c for c in contas_vivas if c.get("id") == ctx_dict["conta_postiz_id"]), None)
    if not conta_viva or conta_viva.get("disabled"):
        return _finalizar(
            "bloqueada",
            "bloqueada_conta_desconectada",
            "conta_ausente_ou_desabilitada_no_publicador",
            revogar=True,
            marcar_desconectada=True,
        )

    media_root = cfg.media_dir.resolve()

    midias_postiz: list[dict[str, Any]] = []
    try:
        for arq in arquivos:
            rel = str(arq.get("storage_relpath") or "")
            src = (media_root / rel).resolve()
            if not src.is_relative_to(media_root) or not src.is_file() or (media_root / rel).is_symlink():
                return _finalizar("bloqueada", "bloqueada_midia_ausente", f"arquivo_ausente:{rel}", revogar=True)
            with src.open("rb") as h:
                atual_sha = hashlib.file_digest(h, "sha256").hexdigest()
            if not hmac.compare_digest(atual_sha, str(arq.get("sha256") or "").lower()):
                return _finalizar("bloqueada", "bloqueada_midia_hash", f"hash_divergente:{rel}", revogar=True)

            prep = preparar_midia_para_rede(
                cfg,
                src_path=src,
                storage_relpath=rel,
                sha256_origem=atual_sha,
                mime_origem=str(arq.get("mime_type") or ""),
                nome_arquivo=str(arq.get("nome") or src.name),
                rede=rede,
            )
            token_info = emitir_token_midia(
                cfg,
                ordem_id=ordem_id,
                revisao_id=int(ctx_dict["revisao_id"]),
                storage_relpath=prep["storage_relpath"],
                mime_type=prep["mime_type"],
                sha256=prep["sha256"],
                clock=clock,
            )
            if eh_nativa:
                midias_postiz.append(
                    {
                        "id": token_info["token_id"],
                        "path": token_info["url"],
                        "midia_pub_url": token_info["url"],
                        "token_id": token_info["token_id"],
                        "mime_type": prep["mime_type"],
                    }
                )
            else:
                dados_midia = prep["path"].read_bytes()
                enviado = backend.enviar_midia(dados_midia, prep["filename"], prep["mime_type"])
                midias_postiz.append(
                    {
                        "id": enviado["id"],
                        "path": enviado["path"],
                        "midia_pub_url": token_info["url"],
                        "token_id": token_info["token_id"],
                        "mime_type": prep["mime_type"],
                    }
                )
    except MidiaPublicaErro as exc:
        return _finalizar("bloqueada", "bloqueada_preparo_midia", str(exc), revogar=True)
    except MidiaRecusadaErro as exc:
        return _finalizar("falhou", "falha_midia_recusada", str(exc), revogar=True)
    except PublicadorErro as exc:
        return _finalizar("falhou", "falha_upload_midia", str(exc), revogar=True)

    legendas = json.loads(ctx_dict["legendas_json"])
    legenda = _selecionar_legenda(legendas, rede["slug"], ctx_dict["conta_provedor"])
    settings = _montar_settings_postiz(
        rede,
        ctx_dict,
        opcoes,
        conta_provedor=str(ctx_dict["conta_provedor"]),
    )

    prim_com = str(opcoes.get("primeiro_comentario") or ctx_dict.get("peca_primeiro_comentario") or "").strip()
    if prim_com:
        settings = dict(settings or {})
        settings["__primeiro_comentario"] = prim_com

    midias_envio = (
        [
            {
                "id": m["id"],
                "path": m["path"],
                "midia_pub_url": m["midia_pub_url"],
                "mime_type": m["mime_type"],
            }
            for m in midias_postiz
        ]
        if eh_nativa
        else [{"id": m["id"], "path": m["path"]} for m in midias_postiz]
    )

    try:
        with connect(cfg.db_path) as conn:
            _exigir_que_ainda_possa_sair(conn)  # o upload pode ter demorado
        res = backend.criar_post(
            conta_id=str(ctx_dict["conta_postiz_id"]),
            provedor=str(ctx_dict["conta_provedor"]),
            texto=legenda,
            midias=midias_envio,
            agendado_para=None,
            tipo="now",
            settings=settings,
            antes_de_publicar=_antes_de_publicar,
        )
    except _EnvioBarrado as exc:
        return _finalizar(exc.motivo["status"], exc.motivo["evento"], exc.motivo["detalhe"])
    except ContaDesconectadaErro as exc:
        return _finalizar(
            "bloqueada",
            "bloqueada_conta_desconectada",
            str(exc),
            revogar=True,
            marcar_desconectada=True,
        )
    except PublicadorTimeoutErro as exc:
        # Resposta perdida -> incerta, NUNCA reenvia no escuro
        return _finalizar("incerta", "incerta_resposta_perdida", str(exc), revogar=False)
    except LimiteRedeErro as exc:
        return _adiar("adiada_limite_rede", str(exc))
    except MidiaRecusadaErro as exc:
        return _finalizar("falhou", "falha_midia_recusada", str(exc), revogar=True)
    except PublicadorErro as exc:
        return _finalizar("falhou", "falha_criar_post", str(exc), revogar=True)

    if story_instagram:
        rel_id = str(res.get("rede_post_id") or "")
        postiz_id = res.get("postiz_id")
        if (
            res.get("state") == "PUBLISHED"
            and res.get("media_type") == STORY_MEDIA_TYPE
            and res.get("integration_id") == ctx_dict["conta_postiz_id"]
            and MEDIA_ID_RE.fullmatch(rel_id)
            and postiz_id == f"{NATIVE_POST_PREFIX}{rel_id}"
        ):
            return _finalizar(
                "publicada",
                "publicada_com_recibo",
                RECIBO_STORY_CONFIRMADO,
                postiz_post_id=postiz_id,
                rede_post_id=rel_id,
            )
        return _finalizar("incerta", "incerta_recibo_story", "Story sem recibo confirmado pela Meta.", revogar=False)

    if eh_nativa:
        rel_id = res.get("rede_post_id")
        rel_url = res.get("rede_url")
        if validar_recibo_nativo(ctx_dict["rede_slug"], rel_id, rel_url, exigir_id=True):
            return _finalizar(
                "publicada",
                "publicada_com_recibo",
                "recibo_nativo_confirmado",
                revogar=True,
                postiz_post_id=str(res["postiz_id"]),
                rede_post_id=str(rel_id).strip(),
                rede_url=str(rel_url).strip(),
            )
        return _finalizar(
            "aceita",
            "aceita_meta_aguardando_recibo",
            "publicada_aguardando_permalink",
            revogar=True,
            postiz_post_id=str(res["postiz_id"]),
        )

    return _finalizar(
        "aceita",
        "aceita_publicador",
        "tipo=now",
        revogar=False,
        postiz_post_id=str(res["postiz_id"]),
    )


def envio_parado(ordem, agora_ts: float) -> bool:
    """O envio começou e não terminou: o processo caiu entre reservar a ordem e gravar a resposta da rede."""
    desde = _parse_utc_iso(ordem["atualizado_em"])
    return ordem["status"] == "reservada" and (
        desde is None or agora_ts - desde.timestamp() >= ENVIO_PARADO_SEGUNDOS
    )


def _o_post_saiu(ordem: dict[str, Any], backend: PublicadorSocial, desde_o_pedido: float) -> bool | None:
    """Pergunta ao contêiner, como a Meta manda fazer quando a resposta se perde. None: ainda não dá para saber."""
    if ordem["detalhe"] == SAIU_SEM_LINK:
        return True
    if not ordem["conteiner_id"]:
        return False
    estado = backend.consultar_conteiner(str(ordem["conta_postiz_id"]), ordem["conteiner_id"])
    if estado == "PUBLISHED":
        return True
    if estado in ("EXPIRED", "ERROR") or (estado == "FINISHED" and desde_o_pedido >= PEDIDO_A_CAMINHO_SEGUNDOS):
        return False
    return None


def _gravar_resposta_do_conteiner(
    conn, cfg: AppConfig, ordem, *, saiu: bool, procurar_link: bool, agora: str, clock: Callable[[], float]
) -> dict[str, Any]:
    status, detalhe = "falhou", NAO_SAIU_META if ordem["conteiner_id"] else NAO_SAIU_PAROU_ANTES
    if saiu:
        status, detalhe = "aceita" if procurar_link else "publicada", SAIU_SEM_LINK
    if (ordem["status"], ordem["detalhe"]) == (status, detalhe):
        return {"ordem": dict(ordem), "alterada": False}
    if status == "publicada":
        conn.execute("UPDATE ordens_envio SET publicada_em = COALESCE(publicada_em, ?) WHERE id = ?", (agora, ordem["id"]))
    revogar_tokens_ordem(cfg, ordem["id"], motivo=detalhe, clock=clock, conn=conn)
    parada = _parar_ordem(conn, ordem, status=status, evento="conteiner_respondeu", detalhe=detalhe, quando=agora)
    return {"ordem": parada["ordem"], "alterada": True}


def reconciliar_ordem(
    cfg: AppConfig,
    ordem_id: int,
    publicador: PublicadorSocial,
    *,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Procura na rede o que aconteceu com um envio aceito, incerto ou parado no meio. Só lê: nunca reenvia."""
    now_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx:
            raise OrdemNaoEncontradaErro(f"Ordem {ordem_id} não encontrada.")
        if envio_parado(ctx, clock()):
            _parar_ordem(
                conn, ctx, status="incerta", evento="envio_interrompido", detalhe="envio_interrompido", quando=agora
            )
            ctx = _carregar_contexto_ordem(conn, ordem_id)
        ctx_dict = dict(ctx)
        reservada_em, pedido_em = conn.execute(
            "SELECT MAX(CASE evento WHEN 'reservada' THEN quando END), MAX(CASE evento WHEN 'pediu_para_publicar' THEN quando END)"
            " FROM auditoria_ordens WHERE ordem_id = ?", (ordem_id,)
        ).fetchone()

    # Já resolvida, ou mandada de novo: o contêiner só tem voz se disser que o post saiu.
    revendo = ctx_dict["status"] in ("falhou", "cancelada", "intencao") and ctx_dict["conteiner_id"] and not ctx_dict["postiz_post_id"]
    if ctx_dict["modo"] != "automatico" or (ctx_dict["status"] not in ("aceita", "incerta") and not revendo):
        return {"ordem": ctx_dict, "alterada": False}
    legendas = json.loads(ctx_dict["legendas_json"])
    legenda = _selecionar_legenda(legendas, ctx_dict["rede_slug"], ctx_dict["conta_provedor"])
    backend = _resolver_backend(publicador, str(ctx_dict["conta_postiz_id"]))
    desde_o_pedido = clock() - pedido.timestamp() if (pedido := _parse_utc_iso(pedido_em)) else 0.0
    saiu = None
    if not ctx_dict["postiz_post_id"] and ctx_dict["conteiner_id"] is not None:
        if revendo:
            with connect(cfg.db_path) as conn:
                conn.execute("UPDATE ordens_envio SET conteiner_visto_em = ? WHERE id = ?", (agora, ordem_id))
        saiu = _o_post_saiu(ctx_dict, backend, desde_o_pedido)
        if saiu is None or (revendo and not saiu):
            return {"ordem": ctx_dict, "alterada": False}
    # Sem ID, a busca é pela legenda: Story e post sem texto confirmariam outra publicação.
    da_para_procurar = bool(ctx_dict["postiz_post_id"]) or (
        bool(legenda.strip()) and not (ctx_dict["rede_slug"] == "instagram" and eh_formato_story(ctx_dict["peca_formato"]))
    )
    if saiu is None and not da_para_procurar:
        return {"ordem": ctx_dict, "alterada": False}

    base_dt = _parse_utc_iso(ctx_dict["agendado_para"]) or _parse_utc_iso(ctx_dict["criado_em"]) or now_dt
    inicio = (min(base_dt, now_dt) - dt.timedelta(days=1)).isoformat().replace("+00:00", "Z")
    if not ctx_dict["postiz_post_id"] and (envio_dt := _parse_utc_iso(reservada_em)):
        # Um post com a mesma legenda, publicado antes desta tentativa, não é este.
        inicio = (envio_dt - dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    fim = (max(base_dt, now_dt) + dt.timedelta(days=30)).isoformat().replace("+00:00", "Z")

    with connect(cfg.db_path) as conn:
        reivindicados: set[str] = set()
        for r in conn.execute(
            "SELECT postiz_post_id, rede_post_id FROM ordens_envio WHERE (postiz_post_id IS NOT NULL OR rede_post_id IS NOT NULL) AND id != ?",
            (ordem_id,),
        ).fetchall():
            if r["postiz_post_id"]:
                reivindicados.add(str(r["postiz_post_id"]))
            if r["rede_post_id"]:
                reivindicados.add(str(r["rede_post_id"]))
        # Inclui as desta ordem: a tentativa que falhou não responde pela nova.
        reivindicados |= {str(r[0]) for r in conn.execute("SELECT postiz_post_id FROM ordens_tentativas_encerradas")}

    info = None
    try:
        if da_para_procurar and saiu is not False:
            info = backend.consultar_post(
                ctx_dict["postiz_post_id"],
                conta_id=str(ctx_dict["conta_postiz_id"]),
                provedor=str(ctx_dict["conta_provedor"]),
                inicio=inicio,
                fim=fim,
                texto_busca=legenda,
                excluir_ids=reivindicados,
            )
    except PublicadorErro:
        if not saiu:
            raise  # o contêiner já disse que saiu: falhar a busca do link não apaga isso

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        atual = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
        abertas = (ctx_dict["status"],) if revendo else ("aceita", "incerta")
        if not atual or atual["status"] not in abertas or atual["conteiner_id"] != ctx_dict["conteiner_id"]:
            return {"ordem": dict(atual) if atual else ctx_dict, "alterada": False}

        status_ant = atual["status"]
        if saiu is not None and not info:
            return _gravar_resposta_do_conteiner(
                conn, cfg, atual, saiu=saiu, agora=agora, clock=clock,
                procurar_link=da_para_procurar and desde_o_pedido < PROCURAR_LINK_SEGUNDOS,
            )
        if not info:
            ultimo = conn.execute(
                "SELECT evento FROM auditoria_ordens WHERE ordem_id = ? ORDER BY id DESC LIMIT 1", (ordem_id,)
            ).fetchone()
            if not ultimo or ultimo["evento"] != "reconciliacao_sem_correspondencia":
                _auditar_ordem(
                    conn,
                    ordem_id=ordem_id,
                    quando=agora,
                    evento="reconciliacao_sem_correspondencia",
                    status_anterior=status_ant,
                    status_novo=status_ant,
                    detalhe="post_nao_encontrado_no_publicador",
                )
            return {"ordem": dict(atual), "alterada": False}

        state = str(info.get("state") or "").upper()
        pid = str(info.get("id") or atual["postiz_post_id"] or "") or None
        rel_id = info.get("release_id")
        rel_url = info.get("release_url")

        if pid:
            dono = conn.execute(
                "SELECT id FROM ordens_envio WHERE postiz_post_id = ? AND id != ?",
                (pid, ordem_id),
            ).fetchone()
            if dono:
                _auditar_ordem(
                    conn,
                    ordem_id=ordem_id,
                    quando=agora,
                    evento="reconciliacao_colisao_postiz_id",
                    status_anterior=status_ant,
                    status_novo=status_ant,
                    detalhe=f"postiz_post_id={pid};ja_pertence_ordem={dono['id']}",
                )
                return {"ordem": dict(atual), "alterada": False}

        if state == "PUBLISHED":
            if validar_recibo_nativo(atual["rede_slug"], rel_id, rel_url, exigir_id=True):
                conn.execute(
                    """
                    UPDATE ordens_envio
                       SET status = 'publicada',
                           postiz_post_id = COALESCE(?, postiz_post_id),
                           rede_post_id = ?,
                           rede_url = ?,
                           publicada_em = COALESCE(publicada_em, ?),
                           detalhe = 'recibo_nativo_confirmado',
                           atualizado_em = ?
                     WHERE id = ?
                    """,
                    (pid, str(rel_id).strip(), str(rel_url).strip(), agora, agora, ordem_id),
                )
                revogar_tokens_ordem(cfg, ordem_id, motivo="ordem_publicada", clock=clock, conn=conn)
                _auditar_ordem(
                    conn,
                    ordem_id=ordem_id,
                    quando=agora,
                    evento="publicada_com_recibo",
                    status_anterior=status_ant,
                    status_novo="publicada",
                    detalhe=f"rede_post_id={rel_id}",
                )
                row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
                return {"ordem": dict(row), "alterada": True}

            novo_st = "aceita" if pid else status_ant
            conn.execute(
                """
                UPDATE ordens_envio
                   SET status = ?,
                       postiz_post_id = COALESCE(?, postiz_post_id),
                       detalhe = 'recibo_nativo_ausente_ou_invalido',
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (novo_st, pid, agora, ordem_id),
            )
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="recibo_nativo_invalido",
                status_anterior=status_ant,
                status_novo=novo_st,
                detalhe="postiz_published_sem_recibo_valido",
            )
            row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return {"ordem": dict(row), "alterada": novo_st != status_ant}

        if state in ("ERROR", "FAILED", "CANCELLED"):
            novo_st = "cancelada" if state == "CANCELLED" else "falhou"
            conn.execute(
                """
                UPDATE ordens_envio
                   SET status = ?,
                       postiz_post_id = COALESCE(?, postiz_post_id),
                       detalhe = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (novo_st, pid, f"estado_publicador={state}", agora, ordem_id),
            )
            revogar_tokens_ordem(cfg, ordem_id, motivo=f"reconciliacao_{novo_st}", clock=clock, conn=conn)
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="reconciliada_encerrada",
                status_anterior=status_ant,
                status_novo=novo_st,
                detalhe=f"estado_publicador={state}",
            )
            row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return {"ordem": dict(row), "alterada": True}

        if status_ant == "incerta" and pid:
            conn.execute(
                """
                UPDATE ordens_envio
                   SET status = 'aceita',
                       postiz_post_id = ?,
                       detalhe = ?,
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (pid, f"reconciliada_em_{state or 'QUEUE'}", agora, ordem_id),
            )
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="incerta_reconciliada_aceita",
                status_anterior="incerta",
                status_novo="aceita",
                detalhe=f"postiz_post_id={pid};state={state}",
            )
            row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return {"ordem": dict(row), "alterada": True}

        return {"ordem": dict(atual), "alterada": False}


def decidir_ordem_atrasada(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ordem_id: int,
    decisao: str,
    novo_agendamento: str | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Aprovador decide o destino do post que não saiu: publicar_agora, reagendar ou cancelar."""
    if not sessao.pode_decidir:
        raise OrdemAcessoNegadoErro("Somente aprovadores podem decidir ordens atrasadas.")
    if decisao not in ("publicar_agora", "reagendar", "cancelar"):
        raise OrdemValidacaoErro("Decisão inválida. Use publicar_agora, reagendar ou cancelar.")

    agora = _iso_from_clock(clock)
    now_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx or not sessao.tem_marca(int(ctx["marca_id"])):
            raise OrdemAcessoNegadoErro("Ordem não encontrada ou fora do escopo da marca.")
        status_anterior = ctx["status"]
        if not aguarda_decisao(ctx):
            raise OrdemConflitoErro("Esta ordem não está aguardando decisão.")

        if decisao == "cancelar":
            conn.execute(
                "UPDATE ordens_envio SET status = 'cancelada', detalhe = 'cancelada_apos_atraso', atualizado_em = ? WHERE id = ?",
                (agora, ordem_id),
            )
            revogar_tokens_ordem(cfg, ordem_id, motivo="cancelada_apos_atraso", clock=clock, conn=conn)
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="decisao_atrasada_cancelar",
                status_anterior=status_anterior,
                status_novo="cancelada",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
            )
            row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
            return dict(row)

        if (
            int(ctx["lote_revisao_atual_id"] or 0) != int(ctx["revisao_id"])
            or not ctx["peca_aprovada"]
        ):
            raise OrdemConflitoErro("O post mudou ou perdeu o ok.")

        if ctx["rede_post_id"] or ctx["rede_url"] or ctx["publicada_em"] or (
            ctx["postiz_post_id"] and status_anterior != "falhou"
        ):
            raise OrdemConflitoErro("A rede já confirmou este post. Confira lá antes de publicar de novo.")
        if ctx["postiz_post_id"]:
            conn.execute(
                "INSERT OR IGNORE INTO ordens_tentativas_encerradas (postiz_post_id, ordem_id, encerrada_em) VALUES (?, ?, ?)",
                (ctx["postiz_post_id"], ordem_id, agora),
            )

        if decisao == "publicar_agora":
            conn.execute(
                """
                UPDATE ordens_envio
                   SET status = 'intencao',
                       postiz_post_id = NULL,
                       agendado_para = NULL,
                       autorizado_por_usuario_id = ?,
                       autorizado_por_username = ?,
                       autorizado_em = ?,
                       detalhe = 'reautorizada_publicar_agora',
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (sessao.usuario_id, sessao.username, agora, agora, ordem_id),
            )
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="decisao_atrasada_publicar_agora",
                status_anterior=status_anterior,
                status_novo="intencao",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
            )
        else:
            if not novo_agendamento or not str(novo_agendamento).strip():
                raise OrdemValidacaoErro("Informe a nova data/hora para reagendar.")
            novo_utc = parse_agendado_para(novo_agendamento, ctx["marca_fuso"])
            novo_dt = _parse_utc_iso(novo_utc)
            if not novo_dt or novo_dt <= now_dt:
                raise OrdemValidacaoErro("O novo agendamento deve estar no futuro.")
            conn.execute(
                """
                UPDATE ordens_envio
                   SET status = 'intencao',
                       postiz_post_id = NULL,
                       agendado_para = ?,
                       autorizado_por_usuario_id = ?,
                       autorizado_por_username = ?,
                       autorizado_em = ?,
                       detalhe = 'reagendada_apos_atraso',
                       atualizado_em = ?
                 WHERE id = ?
                """,
                (novo_utc, sessao.usuario_id, sessao.username, agora, agora, ordem_id),
            )
            _auditar_ordem(
                conn,
                ordem_id=ordem_id,
                quando=agora,
                evento="decisao_atrasada_reagendar",
                status_anterior=status_anterior,
                status_novo="intencao",
                usuario_id=sessao.usuario_id,
                username=sessao.username,
                detalhe=f"novo_agendamento={novo_utc}",
            )

        row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
        return dict(row)


def registrar_recibo_manual(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ordem_id: int,
    rede_url: str,
    rede_post_id: str | None = None,
    observacao: str = "",
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra o link que a pessoa conferiu: publicação manual, ou automática que ficou sem confirmação da rede."""
    if not sessao.pode_decidir:
        raise OrdemAcessoNegadoErro("Somente aprovadores podem registrar recibo manual.")

    agora = _iso_from_clock(clock)
    url_limpa = (rede_url or "").strip()
    pid_limpo = (rede_post_id or "").strip() or None
    obs = (observacao or "").strip()[:400]

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx or not sessao.tem_marca(int(ctx["marca_id"])):
            raise OrdemAcessoNegadoErro("Ordem não encontrada ou fora do escopo da marca.")
        sem_confirmacao = ctx["modo"] == "automatico" and ctx["status"] in ("aceita", "incerta")
        if ctx["modo"] != "manual_assistido" and not sem_confirmacao:
            raise OrdemConflitoErro("Somente ordens em modo manual assistido aceitam recibo manual.")
        if ctx["status"] not in ("intencao", "atrasado_decisao") and not sem_confirmacao:
            raise OrdemConflitoErro("Esta ordem não está aberta para registro de recibo manual.")
        if not validar_recibo_nativo(ctx["rede_slug"], pid_limpo, url_limpa, exigir_id=False):
            raise OrdemValidacaoErro(
                f"URL de recibo inválida para a rede {ctx['rede_slug']}. Informe o link HTTPS direto da publicação."
            )

        rede = ctx["rede_slug"]
        perfil, referencia = identidade_recibo(rede, url_limpa)
        nome = ctx["conta_nome"].strip()
        if perfil and nome.startswith("@") and nome[1:].strip().casefold() != perfil:
            raise OrdemValidacaoErro("O perfil do link não corresponde ao desta ordem.")
        # Compare no escopo da marca, sob a mesma trava da gravação. Hosts
        # alternativos e barras finais não transformam um post em dois recibos.
        anteriores = conn.execute(
            """SELECT rede_post_id, rede_url FROM ordens_envio
               WHERE marca_id=? AND rede_slug=? AND id<>? AND status='publicada'""",
            (ctx["marca_id"], rede, ordem_id),
        )
        for anterior in anteriores:
            if (pid_limpo and anterior["rede_post_id"] == pid_limpo) or (
                anterior["rede_url"] and identidade_recibo(rede, anterior["rede_url"])[1] == referencia
            ):
                raise OrdemConflitoErro("Este recibo já foi usado em outra ordem desta marca.")

        status_ant = ctx["status"]
        conn.execute(
            """
            UPDATE ordens_envio
               SET status = 'publicada',
                   rede_url = ?,
                   rede_post_id = ?,
                   publicada_em = COALESCE(publicada_em, ?),
                   detalhe = ?,
                   atualizado_em = ?
             WHERE id = ?
            """,
            (url_limpa, pid_limpo, agora, obs or "recibo_manual_registrado", agora, ordem_id),
        )
        revogar_tokens_ordem(cfg, ordem_id, motivo="recibo_manual", clock=clock, conn=conn)
        _auditar_ordem(
            conn,
            ordem_id=ordem_id,
            quando=agora,
            evento="recibo_manual_registrado",
            status_anterior=status_ant,
            status_novo="publicada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
            detalhe=f"url={url_limpa}" + (f";obs={obs}" if obs else ""),
        )
        row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
        return dict(row)


def _story_com_recibo_nativo(ordem) -> bool:
    recibo = str(ordem["rede_post_id"] or "")
    return (
        ordem["rede_slug"] == "instagram" and ordem["modo"] == "automatico"
        and eh_formato_story(ordem["peca_formato"]) and ordem["detalhe"] == RECIBO_STORY_CONFIRMADO
        and MEDIA_ID_RE.fullmatch(recibo) is not None and ordem["postiz_post_id"] == f"{NATIVE_POST_PREFIX}{recibo}"
    )


def registrar_remocao_story(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ordem_id: int,
    recibo: str,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Registra o que o operador fez no Instagram; não apaga nem agenda mídia."""
    if not sessao.pode_decidir:
        raise OrdemAcessoNegadoErro("Somente aprovadores podem registrar a remoção de um Story.")

    agora = _iso_from_clock(clock)
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx or not sessao.tem_marca(ctx["marca_id"]):
            raise OrdemAcessoNegadoErro("Ordem não encontrada ou fora do escopo da marca.")
        if (
            ctx["status"] not in ("publicada", "removida") or not _story_com_recibo_nativo(ctx)
            or ctx["rede_post_id"] != recibo
        ):
            raise OrdemConflitoErro("Só é possível registrar a remoção deste Story com o recibo da publicação.")

        if ctx["status"] == "publicada":
            conn.execute(
                "UPDATE ordens_envio SET status = 'removida', atualizado_em = ? WHERE id = ?",
                (agora, ordem_id),
            )
            _auditar_ordem(
                conn, ordem_id=ordem_id, quando=agora, evento="remocao_story_informada",
                status_anterior="publicada", status_novo="removida",
                usuario_id=sessao.usuario_id, username=sessao.username, detalhe=f"recibo={recibo}",
            )

        sequencia = consultar_sequencia_stories(
            conn, {"revisao_id": ctx["revisao_id"], "formato": ctx["peca_formato"],
                   "codigo_peca": ctx["codigo_peca"], "titulo": ctx["peca_titulo"]},
        )
        ref = f"{ctx['lote_id']}:{ctx['revisao_id']}:{sequencia[0]['id'] if sequencia else ctx['peca_id']}"
        return {
            "marca_slug": ctx["marca_slug"], "conta_id": ctx["conta_id"],
            "peca_ref": f"{ref}:sequencia" if sequencia else ref,
        }


def cancelar_ordem(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    ordem_id: int,
    publicador: PublicadorSocial | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Cancela uma ordem ainda não publicada (e solicita cancelamento no Postiz se já aceita).

    Uma ordem incerta é só encerrada: o post pode ter saído, então ela não volta para a fila.
    """
    if not sessao.pode_decidir:
        raise OrdemAcessoNegadoErro("Somente aprovadores podem cancelar ordens.")
    agora = _iso_from_clock(clock)

    with connect(cfg.db_path) as conn:
        ctx = _carregar_contexto_ordem(conn, ordem_id)
        if not ctx or not sessao.tem_marca(int(ctx["marca_id"])):
            raise OrdemAcessoNegadoErro("Ordem não encontrada ou fora do escopo da marca.")
        if ctx["status"] not in ("intencao", "atrasado_decisao", "aceita", "incerta"):
            raise OrdemConflitoErro(f"Não é possível cancelar ordem no estado '{ctx['status']}'.")
        if ctx["detalhe"] == SAIU_SEM_LINK:
            raise OrdemConflitoErro("Este post já saiu. Para tirar do ar, apague no Instagram.")
        postiz_pid = ctx["postiz_post_id"]
        status_ant = ctx["status"]

    if status_ant == "aceita" and postiz_pid:
        if publicador is None:
            raise OrdemConflitoErro("Publicador obrigatório para cancelar ordem já aceita externamente.")
        try:
            cancelado = publicador.cancelar_post(str(postiz_pid))
        except PublicadorErro as exc:
            raise OrdemErro(f"Falha ao cancelar post no publicador: {exc}") from exc
        if cancelado is not True:
            raise OrdemConflitoErro(
                "O publicador não confirmou o cancelamento deste post (pode já ter sido publicado ou removido)."
            )

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE ordens_envio
               SET status = 'cancelada',
                   detalhe = ?,
                   atualizado_em = ?
             WHERE id = ?
               AND status = ?
               AND postiz_post_id IS ?
            """,
            (
                "encerrada_sem_confirmacao" if status_ant == "incerta" else "cancelada_por_aprovador",
                agora, ordem_id, status_ant, postiz_pid,
            ),
        )
        if cur.rowcount != 1:
            raise OrdemConflitoErro(
                "O estado da ordem mudou em paralelo; recarregue e verifique antes de cancelar."
            )
        revogar_tokens_ordem(cfg, ordem_id, motivo="cancelada_por_aprovador", clock=clock, conn=conn)
        _auditar_ordem(
            conn,
            ordem_id=ordem_id,
            quando=agora,
            evento="cancelada_manual",
            status_anterior=status_ant,
            status_novo="cancelada",
            usuario_id=sessao.usuario_id,
            username=sessao.username,
        )
        row = conn.execute("SELECT * FROM ordens_envio WHERE id = ?", (ordem_id,)).fetchone()
        return dict(row)


def recolher_ordens_sem_ok(cfg: AppConfig, *, clock: Callable[[], float] = time.time) -> int:
    """Para já as ordens cujo ok caiu com a pessoa ou a marca, sem esperar a hora: dá tempo de outro dar um novo ok."""
    paradas = 0
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")  # lê e para sob a mesma trava: ninguém reserva uma ordem no meio
        for o in conn.execute(
            """
            SELECT o.id, o.status, o.marca_id, o.autorizado_por_usuario_id, m.ativa AS marca_ativa
              FROM ordens_envio o JOIN marcas m ON m.id = o.marca_id
             WHERE o.modo = 'automatico' AND o.status = 'intencao' ORDER BY o.id
            """
        ).fetchall():
            perdido = _ok_perdido(
                conn, marca_id=o["marca_id"], marca_ativa=o["marca_ativa"], autorizado_por=o["autorizado_por_usuario_id"]
            )
            if perdido:
                _parar_ordem(
                    conn, o, status="atrasado_decisao", evento="ok_perdido", detalhe=perdido, quando=_iso_from_clock(clock)
                )
                paradas += 1
    return paradas


def _avisar_defeito(ordem_id: int, exc: Exception) -> None:
    # Só o tipo: a mensagem de uma falha de rede pode trazer a chave no endereço.
    print(f"Ordem {ordem_id} com erro: {type(exc).__name__}", file=sys.stderr, flush=True)


def processar_ordens(
    cfg: AppConfig,
    publicador: PublicadorSocial,
    *,
    clock: Callable[[], float] = time.time,
    coletar_metricas: bool = True,
) -> dict[str, Any]:
    """Ciclo do trabalhador: recolhe ordens sem ok válido, envia as da hora e confere o que saiu."""
    expirados = limpar_tokens_expirados(cfg, clock=clock)
    recolher_ordens_sem_ok(cfg, clock=clock)
    agora = _iso_from_clock(clock)
    now_dt = dt.datetime.fromtimestamp(clock(), tz=dt.timezone.utc)

    atrasadas_manuais = 0
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        manuais = conn.execute(
            "SELECT id, agendado_para FROM ordens_envio WHERE modo = 'manual_assistido' AND status = 'intencao' AND agendado_para IS NOT NULL"
        ).fetchall()
        for m in manuais:
            ag_dt = _parse_utc_iso(m["agendado_para"])
            if ag_dt and (now_dt - ag_dt).total_seconds() > cfg.ordem_atraso_limite_segundos:
                conn.execute(
                    "UPDATE ordens_envio SET status = 'atrasado_decisao', detalhe = 'manual_atrasado_gt_2h', atualizado_em = ? WHERE id = ? AND status = 'intencao'",
                    (agora, int(m["id"])),
                )
                _auditar_ordem(
                    conn,
                    ordem_id=int(m["id"]),
                    quando=agora,
                    evento="atrasada_aguardando_decisao",
                    status_anterior="intencao",
                    status_novo="atrasado_decisao",
                    detalhe="manual_atrasado_gt_2h",
                )
                atrasadas_manuais += 1

        intencoes_ids = [
            int(o["id"]) for o in conn.execute(
                "SELECT id, agendado_para FROM ordens_envio WHERE modo = 'automatico' AND status = 'intencao' ORDER BY id"
            ).fetchall()
            if (ag := _parse_utc_iso(o["agendado_para"])) is None or ag <= now_dt
        ]

    executadas: dict[str, int] = {}
    publicadas = 0
    for oid in intencoes_ids:
        try:
            res = executar_ordem(cfg, oid, publicador, clock=clock)
        except Exception as exc:  # um defeito num post não segura os outros; este fica “sem confirmação” e chama a pessoa
            _avisar_defeito(oid, exc)
            res = {"acao": "erro"}
        acao = str(res.get("acao") or "desconhecida")
        executadas[acao] = executadas.get(acao, 0) + 1
        if acao == "publicada":
            publicadas += 1

    with connect(cfg.db_path) as conn:
        reconciliar_ids = [
            int(r["id"])
            for r in conn.execute(
                """
                SELECT id, status, atualizado_em FROM ordens_envio
                 WHERE modo = 'automatico' AND (
                       status IN ('aceita', 'incerta', 'reservada')
                       -- Dada como não enviada: um pedido congelado ainda pode chegar enquanto o contêiner viver.
                    OR (status IN ('falhou', 'cancelada') AND conteiner_id <> '' AND postiz_post_id IS NULL AND atualizado_em >= ?
                        AND (atualizado_em >= ? OR conteiner_visto_em IS NULL OR conteiner_visto_em <= ?)))
                 ORDER BY id ASC
                """,
                [_iso_from_clock(lambda s=s: clock() - s)
                 for s in (CONTEINER_VALE_SEGUNDOS, ENVIO_PARADO_SEGUNDOS, REVER_CONTEINER_SEGUNDOS)],
            ).fetchall()
            if r["status"] != "reservada" or envio_parado(r, clock())
        ]

    reconciliadas = 0
    for oid in reconciliar_ids:
        try:
            res = reconciliar_ordem(cfg, oid, publicador, clock=clock)
            if res.get("alterada"):
                reconciliadas += 1
                if res["ordem"]["status"] == "publicada":
                    publicadas += 1
        except PublicadorErro:
            continue
        except Exception as exc:
            _avisar_defeito(oid, exc)

    resumo_metricas: dict[str, Any] = {"coleta_ativa": False}
    if coletar_metricas:
        from app.metricas import coletar_metricas_posts

        try:
            resumo_metricas = coletar_metricas_posts(cfg, publicador, clock=clock)
        except Exception as exc:
            resumo_metricas = {"erro": str(exc)}

    return {
        "tokens_expirados_limpos": expirados,
        "atrasadas_manuais": atrasadas_manuais,
        "executadas": executadas,
        "reconciliadas_verificadas": len(reconciliar_ids),
        "reconciliadas_alteradas": reconciliadas,
        "publicadas_confirmadas": publicadas,
        "metricas": resumo_metricas,
    }


def listar_ordens_usuario(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    rede_slug: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Lista ordens estritamente dentro das marcas do usuário, com horários no fuso da marca e kit manual."""
    if not sessao.marca_ids:
        return []
    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    clauses = [f"o.marca_id IN ({placeholders})", "m.ativa = 1"]
    if marca_slug:
        clauses.append("m.slug = ?")
        params.append(marca_slug)
    if rede_slug:
        norm_rede = normalizar_slug_rede(rede_slug) or rede_slug
        clauses.append("o.rede_slug = ?")
        params.append(norm_rede)
    if status:
        clauses.append("o.status = ?")
        params.append(status)

    where = " AND ".join(clauses)
    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT o.*,
                   m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso,
                   l.codigo AS lote_codigo, l.nome AS lote_nome, l.revisao_atual_id AS lote_revisao_atual_id,
                   r.rotulo AS revisao_rotulo, r.status AS revisao_status,
                   p.codigo_peca, p.titulo AS peca_titulo, p.formato AS peca_formato,
                   p.legendas_json, p.texto_alternativo, p.srt, p.arquivos_json, p.feito_com_ia,
                   c.nome AS conta_nome, c.provedor AS conta_provedor, c.desconectada AS conta_desconectada
              FROM ordens_envio o
              JOIN marcas m ON m.id = o.marca_id
              JOIN lotes l ON l.id = o.lote_id
              JOIN lote_revisoes r ON r.id = o.revisao_id
              JOIN lote_pecas p ON p.id = o.peca_id
              JOIN contas_sociais c ON c.id = o.conta_id
             WHERE {where}
             ORDER BY COALESCE(o.agendado_para, o.criado_em) ASC, o.id DESC
            """,
            params,
        ).fetchall()

    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        rede_obj = obter_rede(item["rede_slug"])
        item["rede_nome"] = rede_obj["nome"] if rede_obj else item["rede_slug"]
        item["status_label"] = STATUS_ORDEM_LABELS.get(item["status"], item["status"])
        item["aguarda_decisao"] = aguarda_decisao(item)
        item["ok_perdido"] = item["detalhe"] in (OK_PERDIDO_PESSOA, OK_PERDIDO_MARCA)
        if item["ok_perdido"] and item["status"] == "atrasado_decisao":
            item["status_label"] = "Precisa de um novo ok"
        if item["detalhe"] in (SAIU_SEM_LINK, *NAO_SAIU):
            item["status_label"] = "Publicada, sem link" if item["detalhe"] == SAIU_SEM_LINK else "Não saiu"
        item["pode_registrar_remocao_story"] = (
            sessao.pode_decidir and item["status"] == "publicada" and _story_com_recibo_nativo(item)
        )
        ag_local, ag_input = formatar_horario_marca(item["agendado_para"], item["marca_fuso"])
        item["agendado_local"] = ag_local
        item["agendado_local_input"] = ag_input
        legendas = json.loads(item.pop("legendas_json"))
        item["legenda_rede"] = _selecionar_legenda(legendas, item["rede_slug"], item["conta_provedor"])
        arquivos_raw = json.loads(item.pop("arquivos_json"))
        arquivos_kit = []
        for idx, arq in enumerate(arquivos_raw):
            arquivos_kit.append(
                {
                    "nome": arq.get("nome"),
                    "mime_type": arq.get("mime_type"),
                    "bytes": arq.get("bytes"),
                    "url_download": (
                        f"/lotes/{item['lote_id']}/revisoes/{item['revisao_id']}"
                        f"/pecas/{item['codigo_peca']}/arquivos/{idx}?download=1"
                    ),
                }
            )
        item["arquivos"] = arquivos_kit
        item["url_srt"] = (
            f"/lotes/{item['lote_id']}/revisoes/{item['revisao_id']}/pecas/{item['codigo_peca']}/legendas.srt"
            if item.get("srt")
            else None
        )
        out.append(item)
    return out


def listar_pecas_aprovadas_usuario(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    agrupar_sequencias: bool = False,
) -> list[dict[str, Any]]:
    """Lista aprovações vigentes, agrupando as sequências de Stories para o agendamento."""
    if not sessao.marca_ids:
        return []
    placeholders = ",".join("?" for _ in sessao.marca_ids)
    params: list[object] = list(sessao.marca_ids)
    clauses = [
        f"l.marca_id IN ({placeholders})",
        "m.ativa = 1",
    ]
    if not agrupar_sequencias:
        clauses.append(PECA_APROVADA_SQL)
    if marca_slug:
        clauses.append("m.slug = ?")
        params.append(marca_slug)
    where = " AND ".join(clauses)
    with connect(cfg.db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT p.id AS peca_id, p.codigo_peca, p.titulo, p.formato,
                   p.agendado_para, p.redes_json,
                   EXISTS (SELECT 1 FROM json_each(p.arquivos_json) a
                           WHERE json_extract(a.value, '$.mime_type') LIKE 'video/%') AS tem_video,
                   {PECA_APROVADA_SQL} AS aprovada,
                   r.id AS revisao_id, r.rotulo AS revisao_rotulo, r.status AS revisao_status,
                   l.id AS lote_id, l.codigo AS lote_codigo, l.nome AS lote_nome,
                   m.id AS marca_id, m.slug AS marca_slug, m.nome AS marca_nome, m.fuso_horario AS marca_fuso
              FROM lotes l
              JOIN marcas m ON m.id = l.marca_id
              JOIN lote_revisoes r ON r.id = l.revisao_atual_id
              JOIN lote_pecas p ON p.revisao_id = r.id
             WHERE {where}
             ORDER BY l.atualizado_em DESC, p.ordem ASC
            """,
            params,
        ).fetchall()
    sequencias = {}
    if agrupar_sequencias:
        por_revisao = {}
        for row in rows:
            por_revisao.setdefault(row["revisao_id"], []).append(row)
        for revisao_id, pecas in por_revisao.items():
            grupos = mapear_sequencias_stories(pecas)
            incompletas = {
                grupos[p["codigo_peca"]][0]
                for p in pecas
                if not p["aprovada"] and p["codigo_peca"] in grupos
            }
            sequencias[revisao_id] = (grupos, incompletas)
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if not item.pop("aprovada"):
            continue
        item["peca_titulo"] = item.pop("titulo")
        if agrupar_sequencias:
            grupos, incompletas = sequencias[item["revisao_id"]]
            grupo = grupos.get(item["codigo_peca"])
            if grupo:
                codigo, pauta, total = grupo
                if codigo != item["codigo_peca"] or codigo in incompletas:
                    continue
                item["sequencia"] = {"titulo": pauta, "total": total}
        item["redes"] = json.loads(item.pop("redes_json"))
        ag_local, ag_input = formatar_horario_marca(item["agendado_para"], item["marca_fuso"])
        item["agendado_local"] = ag_local
        item["agendado_local_input"] = ag_input
        out.append(item)
    return out


def listar_agenda_usuario(
    cfg: AppConfig,
    sessao: SessaoAtiva,
    *,
    marca_slug: str | None = None,
    rede_slug: str | None = None,
) -> dict[str, Any]:
    """Visão de agenda agrupada por data no fuso da marca, com destaque para atrasadas e manuais."""
    ordens = listar_ordens_usuario(cfg, sessao, marca_slug=marca_slug, rede_slug=rede_slug)
    atrasadas = [o for o in ordens if o["aguarda_decisao"] or o["status"] == "incerta"]
    manuais_abertas = [
        o for o in ordens if o["modo"] == "manual_assistido" and o["status"] in ("intencao", "atrasado_decisao")
    ]
    grupos: dict[str, list[dict[str, Any]]] = {}
    for o in ordens:
        chave = o["agendado_local"].split(" ")[0] if o["agendado_para"] else "Sem horário fixo (imediato)"
        grupos.setdefault(chave, []).append(o)
    return {
        "ordens": ordens,
        "atrasadas": atrasadas,
        "manuais_abertas": manuais_abertas,
        "grupos": [{"dia": dia, "itens": itens} for dia, itens in grupos.items()],
    }
