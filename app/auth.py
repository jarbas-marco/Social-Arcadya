"""Autenticação individual, autorização por marca, freio de tentativas e auditoria."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.config import AppConfig
from app.db import connect, utc_now_iso

ROLES = ("leitura", "editor", "aprovador")
USERNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{1,46}[a-z0-9])?$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 128

_DUMMY_SALT = b"social-arcadya-timing-pad-01"

SESSAO_MAXIMA_SEGUNDOS = 30 * 86400
APARELHO_TTL_SEGUNDOS = 180 * 86400
# Por usuário, e por endereço que várias pessoas dividem, o limite é este tanto de vezes maior.
FOLGA_LIMITE_AMPLO = 10
MSG_BLOQUEIO = "Muitas tentativas. Aguarde 15 minutos e tente de novo."
MSG_CREDENCIAL = "Usuário ou senha incorretos. Confira os dados e tente de novo."
APARELHO_RE = re.compile(r"^([0-9]{1,12})\.([0-9]{1,12})\.([0-9a-f]{32})\.([0-9a-f]{64})$")


class AuthErro(ValueError):
    """Erro de validação/autenticação sem vazar segredos."""


class LoginBloqueado(AuthErro):
    """Tentativas demais nesta janela de tempo."""


@dataclass(frozen=True)
class SessaoAtiva:
    sessao_id: str
    usuario_id: int
    username: str
    nome: str
    papel: str
    csrf_token: str
    marca_ids: tuple[int, ...]
    expira_em: int
    novo_cookie_token: str | None = None
    # Cuida da instalação: marcas, usuários e aplicativos das redes. Não dá acesso ao conteúdo de marca nenhuma.
    administrador: bool = False
    # O que a pessoa escolheu no menu. Vazio: vale o padrão da casa ou o navegador.
    idioma: str = ""

    def tem_marca(self, marca_id: int) -> bool:
        return marca_id in self.marca_ids

    @property
    def pode_importar(self) -> bool:
        return self.papel in ("editor", "aprovador")

    @property
    def pode_editar(self) -> bool:
        return self.papel in ("editor", "aprovador")

    @property
    def pode_decidir(self) -> bool:
        return self.papel == "aprovador"

    @property
    def pode_gerir_redes(self) -> bool:
        return self.papel == "aprovador"


def validar_username(username: str) -> str:
    if not isinstance(username, str):
        raise AuthErro("Nome de usuário inválido.")
    u = username.strip().lower()
    if not USERNAME_RE.fullmatch(u):
        raise AuthErro(
            "Usuário inválido (3-48 caracteres: letras minúsculas, números, ponto, hífen ou underscore)."
        )
    return u


def validar_papel(papel: str) -> str:
    if papel not in ROLES:
        raise AuthErro(f"Papel inválido: esperado um de {', '.join(ROLES)}.")
    return papel


def validar_senha_plana(senha: str) -> None:
    if not isinstance(senha, str) or not (MIN_PASSWORD_LEN <= len(senha) <= MAX_PASSWORD_LEN):
        raise AuthErro(
            f"Senha deve ter entre {MIN_PASSWORD_LEN} e {MAX_PASSWORD_LEN} caracteres."
        )


def gerar_hash_senha(senha: str) -> str:
    validar_senha_plana(senha)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        senha.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verificar_hash_senha(senha_hash: str, senha: str) -> bool:
    if not isinstance(senha, str) or not senha or len(senha) > MAX_PASSWORD_LEN:
        return False
    try:
        algo, n_s, r_s, p_s, salt_hex, dk_hex = senha_hash.split("$")
        if algo != "scrypt":
            return False
        n, r, p = int(n_s), int(r_s), int(p_s)
        if n < 2**14 or r < 8 or p < 1:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except (ValueError, TypeError):
        return False
    if len(salt) < 16 or len(expected) < 32:
        return False
    computed = hashlib.scrypt(
        senha.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=max(SCRYPT_MAXMEM, 128 * n * r * 2),
        dklen=len(expected),
    )
    return hmac.compare_digest(computed, expected)


def _dummy_scrypt(senha: str) -> None:
    hashlib.scrypt(
        (senha or "x")[:MAX_PASSWORD_LEN].encode("utf-8"),
        salt=_DUMMY_SALT,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )


def _hmac_hex(key_hex: str, value: str) -> str:
    return hmac.digest(bytes.fromhex(key_hex), value.encode("utf-8"), "sha256").hex()


def registrar_auditoria(
    conn: sqlite3.Connection,
    *,
    evento: str,
    usuario_id: int | None,
    username: str,
    ip_hmac: str = "",
    detalhe: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO auditoria_auth (quando, evento, usuario_id, username, ip_hmac, detalhe)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (utc_now_iso(), evento, usuario_id, username, ip_hmac, detalhe[:300]),
    )


def criar_usuario(
    db_path: Path,
    *,
    username: str,
    senha: str,
    papel: str,
    marcas_slugs: list[str] | tuple[str, ...],
    nome: str | None = None,
    administrador: bool = False,
    criado_por: str = "linha de comando",
) -> dict:
    """Cria o usuário. O primeiro da instalação é sempre administrador."""
    u = validar_username(username)
    p = validar_papel(papel)
    nome_limpo = (nome or u).strip()
    if not (1 <= len(nome_limpo) <= 120):
        raise AuthErro("Nome exibido deve ter entre 1 e 120 caracteres.")
    slugs_unicos = sorted({s.strip() for s in marcas_slugs if isinstance(s, str) and s.strip()})
    if not slugs_unicos:
        raise AuthErro("Informe ao menos uma marca para o usuário.")

    senha_hash = gerar_hash_senha(senha)
    agora = utc_now_iso()

    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        placeholders = ",".join("?" for _ in slugs_unicos)
        rows = conn.execute(
            f"SELECT id, slug FROM marcas WHERE slug IN ({placeholders})",
            slugs_unicos,
        ).fetchall()
        encontradas = {r["slug"]: r["id"] for r in rows}
        faltantes = [s for s in slugs_unicos if s not in encontradas]
        if faltantes:
            raise AuthErro(f"Marca(s) não cadastrada(s): {', '.join(faltantes)}")
        administrador = administrador or conn.execute("SELECT 1 FROM usuarios LIMIT 1").fetchone() is None
        try:
            cur = conn.execute(
                """
                INSERT INTO usuarios (username, nome, senha_hash, papel, administrador, ativo, criado_em, atualizado_em)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (u, nome_limpo, senha_hash, p, int(administrador), agora, agora),
            )
        except sqlite3.IntegrityError as exc:
            raise AuthErro(f"Usuário já existe: {u}") from exc
        uid = cur.lastrowid
        for slug in slugs_unicos:
            conn.execute(
                "INSERT INTO usuario_marcas (usuario_id, marca_id, criado_em) VALUES (?, ?, ?)",
                (uid, encontradas[slug], agora),
            )
        registrar_auditoria(
            conn,
            evento="usuario_criado",
            usuario_id=uid,
            username=u,
            detalhe=f"por={criado_por}; papel={p}; administrador={int(administrador)}; marcas={','.join(slugs_unicos)}",
        )
        return {
            "id": uid,
            "username": u,
            "nome": nome_limpo,
            "papel": p,
            "administrador": administrador,
            "marcas": slugs_unicos,
            "ativo": True,
        }


AVISO_SENHA = "senha_trocada_por_comando"


def alterar_senha(db_path: Path, *, username: str, nova_senha: str, clock: Callable[[], float] = time.time) -> dict:
    """Troca por comando, sem pedir a senha antiga. Não dá para impedir quem tem o computador; dá para contar."""
    u = validar_username(username)
    novo_hash = gerar_hash_senha(nova_senha)
    agora_iso = utc_now_iso()
    agora_ts = int(clock())
    with connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, username FROM usuarios WHERE username = ?", (u,)).fetchone()
        if not row:
            raise AuthErro(f"Usuário não encontrado: {u}")
        conn.execute(
            """
            UPDATE usuarios
               SET senha_hash = ?, atualizado_em = ?
             WHERE id = ?
            """,
            (novo_hash, agora_iso, row["id"]),
        )
        conn.execute(
            "UPDATE sessoes SET revogada_em = COALESCE(revogada_em, ?), rotacionada_ate = NULL WHERE usuario_id = ?",
            (agora_ts, row["id"]),
        )
        liberar_entrada(conn)
        registrar_auditoria(
            conn,
            evento="senha_alterada",
            usuario_id=row["id"],
            username=u,
            detalhe="sessoes_anteriores_revogadas",
        )
        conn.execute(
            "INSERT INTO alertas (id, origem, codigo, conta_id, criado_em) VALUES (?, 'acesso', ?, ?, ?)",
            (f"senha:{secrets.token_hex(8)}", AVISO_SENHA, str(row["id"]), agora_iso),
        )
        return {"id": row["id"], "username": u, "atualizado_em": agora_iso}


def responder_aviso_de_senha(db_path: Path, sessao: SessaoAtiva, aviso_id: str) -> None:
    """O administrador diz que a troca por comando foi dele. O aviso sai e a resposta fica no registro."""
    with connect(db_path) as conn:
        feito = conn.execute(
            "UPDATE alertas SET resolvido_em = ? WHERE id = ? AND codigo = ? AND resolvido_em IS NULL",
            (utc_now_iso(), aviso_id, AVISO_SENHA),
        )
        if feito.rowcount:
            registrar_auditoria(
                conn, evento="aviso_de_senha_respondido", usuario_id=sessao.usuario_id, username=sessao.username, detalhe=aviso_id
            )


def guardar_idioma(db_path: Path, sessao: SessaoAtiva, idioma: str) -> None:
    with connect(db_path) as conn:
        conn.execute("UPDATE usuarios SET idioma = ? WHERE id = ?", (idioma, sessao.usuario_id))


def listar_marcas_usuario(db_path: Path, usuario_id: int) -> list[dict]:
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT m.*
              FROM marcas m
              JOIN usuario_marcas um ON um.marca_id = m.id
             WHERE um.usuario_id = ? AND m.ativa = 1
             ORDER BY m.nome COLLATE NOCASE, m.id
            """,
            (usuario_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def usuario_tem_marca(db_path: Path, usuario_id: int, marca_id: int) -> bool:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM usuario_marcas um
              JOIN marcas m ON m.id = um.marca_id
             WHERE um.usuario_id = ? AND um.marca_id = ? AND m.ativa = 1
            """,
            (usuario_id, marca_id),
        ).fetchone()
        return row is not None


# --- Freio de tentativas de senha --------------------------------------------------------
#
# Cada tentativa é contada antes de a senha ser conferida e descontada se der certo; assim, pedidos
# ao mesmo tempo não passam do limite. A contagem vale igual para usuário que existe e que não existe.


def chave_usuario(segredos: dict[str, str], username: str) -> str:
    return _hmac_hex(segredos["ip_hmac"], f"usuario:{username}")


def liberar_entrada(conn: sqlite3.Connection, *, chave: str | None = None) -> None:
    """Esquece as tentativas erradas: de um usuário, ou todas."""
    if chave is None:
        conn.execute("DELETE FROM tentativas_login")
    else:
        conn.execute("DELETE FROM tentativas_login WHERE escopo = 'usuario' AND chave = ?", (chave,))


def tentativas_recentes(conn: sqlite3.Connection, escopo: str, chave: str, desde: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM tentativas_login WHERE escopo = ? AND chave = ? AND criado_em > ?",
        (escopo, chave, desde),
    ).fetchone()[0]


def reservar_tentativa(
    conn: sqlite3.Connection, limites: list[tuple[str, str, int]], agora: int, janela: int
) -> list[int] | None:
    """Conta a tentativa em cada limite (escopo, chave, máximo). None: algum já estourou. Exige transação de escrita."""
    conn.execute("DELETE FROM tentativas_login WHERE criado_em <= ?", (agora - janela,))
    if any(tentativas_recentes(conn, escopo, chave, agora - janela) >= maximo for escopo, chave, maximo in limites):
        return None
    return [
        conn.execute(
            "INSERT INTO tentativas_login (escopo, chave, criado_em) VALUES (?, ?, ?)", (escopo, chave, agora)
        ).lastrowid
        for escopo, chave, _ in limites
    ]


def descontar_tentativa(conn: sqlite3.Connection, reserva: list[int]) -> None:
    conn.executemany("DELETE FROM tentativas_login WHERE id = ?", [(i,) for i in reserva])


def emitir_aparelho(cfg: AppConfig, usuario_id: int, *, clock: Callable[[], float] = time.time) -> str:
    """Marca o navegador que já entrou com a senha certa. Não abre sessão: só dá a ele uma contagem própria."""
    corpo = f"{int(usuario_id)}.{int(clock()) + APARELHO_TTL_SEGUNDOS}.{secrets.token_hex(16)}"
    return f"{corpo}.{_hmac_hex(cfg.load_secrets()['session_hmac'], 'aparelho:v1:' + corpo)}"


def _aparelho_de(segredos: dict[str, str], valor: str | None, usuario_id: int, agora: int) -> str | None:
    m = APARELHO_RE.fullmatch(valor or "")
    if not m or int(m[1]) != usuario_id or int(m[2]) <= agora:
        return None
    assinatura = _hmac_hex(segredos["session_hmac"], "aparelho:v1:" + valor.rpartition(".")[0])
    return m[3] if hmac.compare_digest(assinatura, m[4]) else None


# --- Sessão ------------------------------------------------------------------------------


def abrir_sessao(
    conn: sqlite3.Connection,
    cfg: AppConfig,
    segredos: dict[str, str],
    *,
    usuario_id: int,
    agora: int,
    ip_hash: str,
    user_agent: str,
    continua: sqlite3.Row | None = None,
) -> tuple[str, str, str, int]:
    """Grava uma sessão nova, ou a continuação de outra. Devolve (token, id, csrf, expira_em)."""
    token = secrets.token_urlsafe(32)
    sessao_id = _hmac_hex(segredos["session_hmac"], token)
    csrf = continua["csrf_token"] if continua else secrets.token_urlsafe(24)
    familia = continua["familia"] if continua else secrets.token_hex(16)
    iniciada_em = int(continua["iniciada_em"]) if continua else agora
    expira_em = min(agora + cfg.session_ttl_seconds, iniciada_em + SESSAO_MAXIMA_SEGUNDOS)
    conn.execute(
        """
        INSERT INTO sessoes (id, usuario_id, csrf_token, familia, iniciada_em, criado_em, atualizado_em, expira_em, ip_hmac, user_agent)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sessao_id, usuario_id, csrf, familia, iniciada_em, agora, agora, expira_em, ip_hash, (user_agent or "")[:200]),
    )
    return token, sessao_id, csrf, expira_em


def _revogar_familia(conn: sqlite3.Connection, sessao_id: str, agora: int) -> None:
    """Encerra a sessão e todas as que vieram da mesma entrada."""
    conn.execute(
        """
        UPDATE sessoes SET revogada_em = COALESCE(revogada_em, ?), rotacionada_ate = NULL
         WHERE familia = (SELECT familia FROM sessoes WHERE id = ?)
        """,
        (agora, sessao_id),
    )


def _marcas_ativas(conn: sqlite3.Connection, usuario_id: int) -> tuple[int, ...]:
    return tuple(
        int(r["marca_id"])
        for r in conn.execute(
            """
            SELECT um.marca_id
              FROM usuario_marcas um
              JOIN marcas m ON m.id = um.marca_id
             WHERE um.usuario_id = ? AND m.ativa = 1
             ORDER BY um.marca_id
            """,
            (usuario_id,),
        )
    )


def autenticar_usuario(
    cfg: AppConfig,
    *,
    username: str,
    senha: str,
    ip: str,
    ip_compartilhado: bool = False,
    aparelho: str | None = None,
    user_agent: str = "",
    token_anterior: str | None = None,
    clock: Callable[[], float] = time.time,
) -> tuple[str, SessaoAtiva]:
    """Confere a senha com freio de tentativas e abre a sessão.

    Limites a cada 15 minutos: 5 erros por endereço e 50 por usuário. Quando o endereço não separa uma
    pessoa da outra (`ip_compartilhado`), ele também vai a 50. O navegador que já entrou nesta conta
    conta à parte, com 5: erro de outra pessoa não o tranca.
    """
    segredos = cfg.load_secrets()
    ip_hash = _hmac_hex(segredos["ip_hmac"], ip or "unknown")
    agora = int(clock())
    maximo = cfg.lockout_max_failures

    nome = (username or "").strip().lower()
    if not nome or len(nome) > 64 or not isinstance(senha, str) or not (1 <= len(senha) <= MAX_PASSWORD_LEN):
        raise AuthErro(MSG_CREDENCIAL)

    def auditar(conn: sqlite3.Connection, evento: str, detalhe: str) -> None:
        registrar_auditoria(
            conn, evento=evento, usuario_id=usuario["id"] if usuario else None, username=nome, ip_hmac=ip_hash, detalhe=detalhe
        )

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        usuario = conn.execute("SELECT * FROM usuarios WHERE username = ?", (nome,)).fetchone()
        conhecido = _aparelho_de(segredos, aparelho, int(usuario["id"]), agora) if usuario else None
        if conhecido:
            limites = [("aparelho", conhecido, maximo)]
        else:
            limites = [
                ("endereco", ip_hash, maximo * FOLGA_LIMITE_AMPLO if ip_compartilhado else maximo),
                ("usuario", chave_usuario(segredos, nome), maximo * FOLGA_LIMITE_AMPLO),
            ]
        reserva = reservar_tentativa(conn, limites, agora, cfg.lockout_window_seconds)
        if reserva is None:
            auditar(conn, "login_bloqueado", "limite_atingido")
    if reserva is None:
        raise LoginBloqueado(MSG_BLOQUEIO)

    if usuario and usuario["ativo"]:
        senha_ok = verificar_hash_senha(usuario["senha_hash"], senha)
    else:
        _dummy_scrypt(senha)
        senha_ok = False

    bloqueou = False
    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if senha_ok:
            # A conta pode ter mudado enquanto a senha era conferida.
            atual = conn.execute("SELECT * FROM usuarios WHERE id = ?", (usuario["id"],)).fetchone()
            senha_ok = bool(atual and atual["ativo"] and atual["senha_hash"] == usuario["senha_hash"])
        if not senha_ok:
            desde = agora - cfg.lockout_window_seconds
            bloqueou = any(tentativas_recentes(conn, escopo, chave, desde) >= limite for escopo, chave, limite in limites)
            auditar(conn, "login_bloqueado" if bloqueou else "login_falha", "credencial_invalida")
        else:
            descontar_tentativa(conn, reserva)
            if token_anterior and TOKEN_RE.fullmatch(token_anterior):
                _revogar_familia(conn, _hmac_hex(segredos["session_hmac"], token_anterior), agora)
            token, sessao_id, csrf_token, expira_em = abrir_sessao(
                conn, cfg, segredos, usuario_id=atual["id"], agora=agora, ip_hash=ip_hash, user_agent=user_agent
            )
            auditar(conn, "login_sucesso", f"papel={atual['papel']}")
            sessao = SessaoAtiva(
                sessao_id=sessao_id,
                usuario_id=atual["id"],
                username=atual["username"],
                nome=atual["nome"],
                papel=atual["papel"],
                csrf_token=csrf_token,
                marca_ids=_marcas_ativas(conn, atual["id"]),
                expira_em=expira_em,
                administrador=bool(atual["administrador"]),
            )
    if not senha_ok:
        raise LoginBloqueado(MSG_BLOQUEIO) if bloqueou else AuthErro(MSG_CREDENCIAL)
    return token, sessao


def validar_sessao(
    cfg: AppConfig,
    token: str,
    *,
    ip: str = "",
    user_agent: str = "",
    clock: Callable[[], float] = time.time,
) -> SessaoAtiva | None:
    """Valida cookie de sessão no banco e faz renovação segura com rotação de token."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return None
    segredos = cfg.load_secrets()
    sessao_id = _hmac_hex(segredos["session_hmac"], token)
    agora = int(clock())

    with connect(cfg.db_path) as conn:
        row = conn.execute(
            """
            SELECT s.id, s.usuario_id, s.csrf_token, s.familia, s.iniciada_em, s.criado_em, s.expira_em,
                   s.revogada_em, s.rotacionada_ate, u.username, u.nome, u.papel, u.ativo, u.administrador, u.idioma
              FROM sessoes s
              JOIN usuarios u ON u.id = s.usuario_id
             WHERE s.id = ?
            """,
            (sessao_id,),
        ).fetchone()
        if not row or row["expira_em"] <= agora or not row["ativo"]:
            return None
        em_graca_rotacao = False
        if row["revogada_em"] is not None:
            if row["rotacionada_ate"] is not None and agora <= int(row["rotacionada_ate"]):
                em_graca_rotacao = True
            else:
                return None

        novo_token: str | None = None
        sessao_id_efetivo = row["id"]
        expira_efetivo = row["expira_em"]
        csrf_efetivo = row["csrf_token"]

        if not em_graca_rotacao and (agora - int(row["criado_em"])) >= cfg.session_renew_after_seconds:
            conn.execute("BEGIN IMMEDIATE")
            check = conn.execute(
                "SELECT revogada_em, rotacionada_ate FROM sessoes WHERE id = ?",
                (sessao_id,),
            ).fetchone()
            if check["revogada_em"] is not None and check["rotacionada_ate"] is None:
                return None  # alguém saiu enquanto este pedido chegava
            if check["revogada_em"] is None:
                graca_ate = agora + max(0, int(cfg.session_rotation_grace_seconds))
                ip_hash = _hmac_hex(segredos["ip_hmac"], ip or "unknown")
                conn.execute(
                    "UPDATE sessoes SET revogada_em = ?, rotacionada_ate = ? WHERE id = ?",
                    (agora, graca_ate, sessao_id),
                )
                novo_token, novo_id, csrf_efetivo, expira_efetivo = abrir_sessao(
                    conn, cfg, segredos, usuario_id=row["usuario_id"], agora=agora, ip_hash=ip_hash,
                    user_agent=user_agent, continua=row,
                )
                registrar_auditoria(
                    conn,
                    evento="sessao_renovada",
                    usuario_id=row["usuario_id"],
                    username=row["username"],
                    ip_hmac=ip_hash,
                    detalhe="rotacao_segura",
                )
                sessao_id_efetivo = novo_id

        return SessaoAtiva(
            sessao_id=sessao_id_efetivo,
            usuario_id=int(row["usuario_id"]),
            username=row["username"],
            nome=row["nome"],
            papel=row["papel"],
            csrf_token=csrf_efetivo,
            marca_ids=_marcas_ativas(conn, row["usuario_id"]),
            expira_em=int(expira_efetivo),
            novo_cookie_token=novo_token,
            administrador=bool(row["administrador"]),
            idioma=row["idioma"],
        )


def sessao_viva(cfg: AppConfig, token: str, *, clock: Callable[[], float] = time.time) -> bool:
    """Só responde se o cookie é de uma sessão que ainda vale. Não renova nem grava."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return False
    agora = int(clock())
    with connect(cfg.db_path) as conn:
        return conn.execute(
            """
            SELECT 1 FROM sessoes s JOIN usuarios u ON u.id = s.usuario_id
             WHERE s.id = ? AND u.ativo = 1 AND s.expira_em > ? AND (s.revogada_em IS NULL OR s.rotacionada_ate >= ?)
            """,
            (_hmac_hex(cfg.load_secrets()["session_hmac"], token), agora, agora),
        ).fetchone() is not None


def encerrar_sessao(
    cfg: AppConfig,
    token: str,
    *,
    ip: str = "",
    clock: Callable[[], float] = time.time,
) -> bool:
    """Encerra a sessão, com todas as que vieram da mesma entrada, e registra a saída."""
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return False
    segredos = cfg.load_secrets()
    sessao_id = _hmac_hex(segredos["session_hmac"], token)
    ip_hash = _hmac_hex(segredos["ip_hmac"], ip or "unknown")
    agora = int(clock())

    with connect(cfg.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT s.id, s.usuario_id, u.username, s.revogada_em, s.rotacionada_ate
              FROM sessoes s
              JOIN usuarios u ON u.id = s.usuario_id
             WHERE s.id = ? AND (s.revogada_em IS NULL OR (s.rotacionada_ate IS NOT NULL AND s.rotacionada_ate >= ?))
            """,
            (sessao_id, agora),
        ).fetchone()
        if not row:
            return False
        _revogar_familia(conn, sessao_id, agora)
        registrar_auditoria(
            conn,
            evento="logout",
            usuario_id=row["usuario_id"],
            username=row["username"],
            ip_hmac=ip_hash,
            detalhe="encerrada_pelo_usuario",
        )
        return True


def listar_auditoria_auth(db_path: Path, *, limite: int = 100) -> list[dict]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM auditoria_auth ORDER BY id DESC LIMIT ?",
            (int(limite),),
        ).fetchall()
        return [dict(r) for r in rows]
