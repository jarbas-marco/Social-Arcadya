"""Configuração canônica e gestão de segredos locais do social-arcadya."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import ipaddress
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

from app import idioma

DEFAULT_PORT = 3147
DEFAULT_PUBLIC_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
DEFAULT_MARCA_CENTRAL = "minha-marca"
RESPONSAVEL_PADRAO = "Responsável por esta instalação"
COOKIE_NAME = "__Host-social_arcadya"
# Navegador recusa o prefixo __Host- sem HTTPS. Este nome só existe em http:// de loopback.
COOKIE_NAME_LOCAL = "social_arcadya_local"
REQUIRED_SECRET_KEYS = ("session_hmac", "ip_hmac", "media_sign_key")
TOKEN_ENC_KEY_NAME = "token_enc_key"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_NOME_DE_SERVICO_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class ConfigErro(RuntimeError):
    """Erro de configuração ou segredo privado."""


def _is_loopback_host(host: str) -> bool:
    hostname = urlsplit("http://" + host).hostname or ""
    return hostname.lower() in LOOPBACK_HOSTS


def destino_postiz_permitido(url: str) -> bool:
    """HTTP em loopback ou no nome de um serviço da mesma rede do compose (sem ponto). Nunca um domínio."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "http" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    if parsed.path not in ("", "/"):
        return False
    return host in LOOPBACK_HOSTS or (not host.isdigit() and _NOME_DE_SERVICO_RE.fullmatch(host) is not None)


def atomic_write_private(path: Path, content: str) -> None:
    """Grava arquivo privado (0600) em diretório privado (0700) atomicamente."""
    if path.is_symlink():
        raise ConfigErro(f"Destino simbólico recusado: {path}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def gerar_segredos(config_dir: Path, *, force: bool = False) -> dict[str, object]:
    """Gera segredos novos e independentes em segredos.json (0600)."""
    path = Path(config_dir) / "segredos.json"
    if path.exists() and not force:
        raise ConfigErro(
            "Arquivo segredos.json já existe; use --force apenas para rotação explícita."
        )
    payload = {
        "session_hmac": secrets.token_hex(32),
        "ip_hmac": secrets.token_hex(32),
        "media_sign_key": secrets.token_hex(32),
        TOKEN_ENC_KEY_NAME: secrets.token_hex(32),
        "rotation_id": secrets.token_hex(16),
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    atomic_write_private(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return {
        "path": str(path),
        "rotation_id": payload["rotation_id"],
        "created_at": payload["created_at"],
        "keys": list(REQUIRED_SECRET_KEYS),
    }


def _validar_token_enc_key_hex(val: object) -> bytes:
    if not isinstance(val, str) or len(val) != 64:
        raise ConfigErro(f"Chave {TOKEN_ENC_KEY_NAME} inválida em segredos.json (esperado 32 bytes hex).")
    try:
        raw = bytes.fromhex(val)
    except ValueError as exc:
        raise ConfigErro(f"Chave {TOKEN_ENC_KEY_NAME} não hexadecimal em segredos.json.") from exc
    if len(raw) != 32:
        raise ConfigErro(f"Chave {TOKEN_ENC_KEY_NAME} deve ter exatamente 32 bytes.")
    return raw


_SEGREDOS_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}


def carregar_segredos(config_dir: Path) -> dict[str, str]:
    """Lê e valida segredos.json (0600) com cache em memória invalidado por stat (inode/mtime/size)."""
    path = Path(config_dir) / "segredos.json"
    try:
        st = path.stat()
    except OSError as exc:
        raise ConfigErro(
            f"Segredos ausentes em {path}. Execute `python -m app.cli gerar-segredos`."
        ) from exc
    if st.st_mode & 0o077:
        _SEGREDOS_CACHE.pop(str(path), None)
        raise ConfigErro(f"Permissões inseguras em {path}; esperado 0600.")
    sig = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    chave_cache = str(path)
    hit = _SEGREDOS_CACHE.get(chave_cache)
    if hit is not None and hit[0] == sig:
        return dict(hit[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigErro("Arquivo segredos.json ilegível ou inválido.") from exc
    if not isinstance(data, dict):
        raise ConfigErro("Arquivo segredos.json inválido.")
    for key in REQUIRED_SECRET_KEYS:
        val = data.get(key)
        if not isinstance(val, str) or len(val) < 64:
            raise ConfigErro(f"Chave obrigatória ausente ou fraca em segredos.json: {key}")
        try:
            bytes.fromhex(val)
        except ValueError as exc:
            raise ConfigErro(f"Chave inválida (não hexadecimal) em segredos.json: {key}") from exc
    if TOKEN_ENC_KEY_NAME in data and data[TOKEN_ENC_KEY_NAME] is not None:
        _validar_token_enc_key_hex(data[TOKEN_ENC_KEY_NAME])
    if len(_SEGREDOS_CACHE) > 32:
        _SEGREDOS_CACHE.clear()
    _SEGREDOS_CACHE[chave_cache] = (sig, dict(data))
    return data


def carregar_token_enc_key(config_dir: Path) -> bytes:
    """Lê `token_enc_key` (32B hex) de segredos.json em modo estritamente read-only (nunca cria/modifica arquivos)."""
    data = carregar_segredos(Path(config_dir))
    existing = data.get(TOKEN_ENC_KEY_NAME)
    if existing is None:
        raise ConfigErro(
            f"Chave {TOKEN_ENC_KEY_NAME} ausente em segredos.json. "
            "Execute `python -m app.cli garantir-chave-tokens` ou conecte uma conta nativa."
        )
    return _validar_token_enc_key_hex(existing)


def garantir_token_enc_key(config_dir: Path) -> bytes:
    """Garante `token_enc_key` (32B hex) em segredos.json SEM rotacionar chaves existentes."""
    cfg_dir = Path(config_dir)
    data = carregar_segredos(cfg_dir)
    existing = data.get(TOKEN_ENC_KEY_NAME)
    if existing is not None:
        return _validar_token_enc_key_hex(existing)

    lock_path = cfg_dir / ".segredos.lock"
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise ConfigErro(
            "Não foi possível inicializar token_enc_key em segredos.json (diretório sem escrita). "
            "Execute `python -m app.cli garantir-chave-tokens`."
        ) from exc
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            atual = carregar_segredos(cfg_dir)
            if atual.get(TOKEN_ENC_KEY_NAME) is not None:
                return _validar_token_enc_key_hex(atual[TOKEN_ENC_KEY_NAME])
            nova_hex = secrets.token_hex(32)
            atualizado = dict(atual)
            atualizado[TOKEN_ENC_KEY_NAME] = nova_hex
            atomic_write_private(
                cfg_dir / "segredos.json",
                json.dumps(atualizado, indent=2, sort_keys=True) + "\n",
            )
            return bytes.fromhex(nova_hex)
    except OSError as exc:
        raise ConfigErro(
            "Não foi possível gravar token_enc_key em segredos.json. "
            "Execute `python -m app.cli garantir-chave-tokens`."
        ) from exc


@dataclass(frozen=True)
class AppConfig:
    config_dir: Path
    state_dir: Path
    db_path: Path
    media_dir: Path
    apps_dir: Path
    public_url: str
    host: str
    port: int
    postiz_url: str
    postiz_key_path: Path
    session_ttl_seconds: int
    session_renew_after_seconds: int
    lockout_max_failures: int
    lockout_window_seconds: int
    session_rotation_grace_seconds: int = 15
    meta_app_secret: str | None = None
    autorizar_gasto_x: bool = False
    media_pub_ttl_seconds: int = 1200
    ordem_atraso_limite_segundos: int = 7200
    redirect_hosts: tuple[str, ...] = ()
    marca_central: str = DEFAULT_MARCA_CENTRAL
    proxies_confiaveis: tuple[str, ...] = ()
    responsavel: str = RESPONSAVEL_PADRAO
    media_public_url: str = ""
    saida_dir: Path | None = None
    # Padrão da casa: vale para quem ainda não escolheu no menu. Vazio segue o navegador.
    idioma: str = ""

    @property
    def saida_midia_dir(self) -> Path:
        """Pasta com as cópias que a rede vai buscar. É a única coisa que a porta de mídia enxerga."""
        return self.saida_dir or self.state_dir / "saida"

    @property
    def midia_base_url(self) -> str:
        """Onde a rede social busca a mídia: o endereço só de mídia ou, sem ele, o do painel."""
        return self.media_public_url or self.public_url

    @property
    def midia_alcancavel(self) -> bool:
        """A Meta só baixa por HTTPS público; painel local sem endereço de mídia não serve."""
        return self.midia_base_url.startswith("https://")

    @property
    def acesso_local(self) -> bool:
        """Verdadeiro só quando o endereço público E o host servido são http:// em loopback."""
        publico = urlsplit(self.public_url)
        return (
            publico.scheme == "http"
            and (publico.hostname or "").lower() in LOOPBACK_HOSTS
            and _is_loopback_host(self.host)
        )

    @property
    def cookie_name(self) -> str:
        return COOKIE_NAME_LOCAL if self.acesso_local else COOKIE_NAME

    @property
    def cookie_secure(self) -> bool:
        return not self.acesso_local

    @property
    def require_https(self) -> bool:
        return not self.acesso_local

    @property
    def postiz_configurado(self) -> bool:
        return bool(self.postiz_url)

    def ensure_dirs(self) -> None:
        for directory in (self.state_dir, self.media_dir, self.apps_dir, self.db_path.parent, self.saida_midia_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)

    def load_secrets(self) -> dict[str, str]:
        return carregar_segredos(self.config_dir)

    def load_token_enc_key(self) -> bytes:
        return carregar_token_enc_key(self.config_dir)

    def resolve_token_enc_key(self) -> bytes:
        return garantir_token_enc_key(self.config_dir)

    def resolve_meta_app_secrets(self) -> list[str]:
        """Retorna lista ordenada e deduplicada de App Secrets Meta configurados (inclui instagram-unified)."""
        found: list[str] = []

        def _add(val: object) -> None:
            if isinstance(val, str) and val and val not in found:
                found.append(val)

        _add(self.meta_app_secret)
        try:
            _add(carregar_segredos(self.config_dir).get("meta_app_secret"))
        except ConfigErro:
            pass
        for fname in ("instagram-unified.json", "instagram-standalone.json"):
            ig_file = self.apps_dir / fname
            if ig_file.is_file():
                try:
                    data = json.loads(ig_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        _add(data.get("secret"))
                except (OSError, ValueError):
                    pass
        return found

    def resolve_meta_app_secret(self) -> str | None:
        secrets_list = self.resolve_meta_app_secrets()
        return secrets_list[0] if secrets_list else None


def _endereco_de_midia(bruto: str) -> str:
    """Endereço público só de mídia. Vazio quando não foi informado."""
    url = bruto.strip().rstrip("/")
    if not url:
        return ""
    try:
        partes = urlsplit(url)
        host = (partes.hostname or "").lower()
        _ = partes.port
    except ValueError as exc:
        raise ConfigErro("SOCIAL_MEDIA_PUBLIC_URL inválido.") from exc
    if (
        partes.scheme != "https" or "." not in host or host in LOOPBACK_HOSTS
        or partes.username is not None or partes.path or partes.query or partes.fragment
    ):
        raise ConfigErro(
            "SOCIAL_MEDIA_PUBLIC_URL precisa ser o endereço https:// do túnel, sem nada depois do nome "
            "(ex.: https://midia.exemplo.com.br)."
        )
    return f"https://{partes.netloc.lower()}"


def load_config(environ: dict[str, str] | None = None) -> AppConfig:
    """Carrega configuração a partir de variáveis de ambiente + runtime.env opcional."""
    env = dict(os.environ if environ is None else environ)
    data_dir = Path(env.get("SOCIAL_DATA_DIR") or "dados").expanduser().absolute()
    config_dir = Path(env.get("SOCIAL_CONFIG_DIR") or (data_dir / "config")).expanduser()

    runtime_env_path = config_dir / "runtime.env"
    if runtime_env_path.is_file():
        file_values = dotenv_values(runtime_env_path)
        for key, value in file_values.items():
            if value is not None and key not in env:
                env[key] = value

    state_dir = Path(env.get("SOCIAL_STATE_DIR") or (data_dir / "estado")).expanduser()
    db_path = Path(env.get("SOCIAL_DB_PATH") or (state_dir / "social.sqlite3")).expanduser()
    media_dir = Path(env.get("SOCIAL_MEDIA_DIR") or (state_dir / "midia")).expanduser()
    apps_dir = Path(env.get("SOCIAL_APPS_DIR") or (state_dir / "apps")).expanduser()

    public_url = (env.get("SOCIAL_PUBLIC_URL") or DEFAULT_PUBLIC_URL).rstrip("/")
    parsed_public = urlsplit(public_url)
    if parsed_public.scheme not in ("https", "http") or not parsed_public.netloc:
        raise ConfigErro("SOCIAL_PUBLIC_URL inválido.")
    host = (env.get("SOCIAL_HOST") or parsed_public.netloc).strip()

    try:
        port = int(env.get("SOCIAL_PORT") or DEFAULT_PORT)
    except ValueError as exc:
        raise ConfigErro("SOCIAL_PORT inválido.") from exc

    if parsed_public.scheme == "http" and not (
        (parsed_public.hostname or "").lower() in LOOPBACK_HOSTS and _is_loopback_host(host)
    ):
        raise ConfigErro(
            "SOCIAL_PUBLIC_URL sem HTTPS só vale para endereço local (127.0.0.1 ou localhost). "
            "Com domínio, use https://."
        )

    # Postiz é opcional. Sem SOCIAL_POSTIZ_URL, as redes que dependem dele ficam desligadas.
    postiz_url = (env.get("SOCIAL_POSTIZ_URL") or "").strip().rstrip("/")
    if postiz_url and not destino_postiz_permitido(postiz_url):
        raise ConfigErro(
            "SOCIAL_POSTIZ_URL deve ser http:// em loopback ou o nome de um serviço da mesma rede do compose."
        )
    postiz_key_path = Path(env.get("SOCIAL_POSTIZ_KEY_PATH") or (config_dir / "postiz-api-key")).expanduser()

    marca_central = (env.get("SOCIAL_MARCA_CENTRAL") or DEFAULT_MARCA_CENTRAL).strip()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", marca_central) or len(marca_central) > 64:
        raise ConfigErro("SOCIAL_MARCA_CENTRAL inválido: use letras minúsculas, números e hífen.")

    proxies: list[str] = []
    for item in (env.get("SOCIAL_PROXIES_CONFIAVEIS") or "").split(","):
        if not item.strip():
            continue
        try:
            rede = ipaddress.ip_network(item.strip(), strict=True)
        except ValueError as exc:
            raise ConfigErro(f"Rede inválida em SOCIAL_PROXIES_CONFIAVEIS: {item.strip()!r}") from exc
        if rede.prefixlen == 0:
            raise ConfigErro("SOCIAL_PROXIES_CONFIAVEIS não aceita a internet inteira.")
        proxies.append(str(rede))

    idioma_da_casa = (env.get("SOCIAL_IDIOMA") or "").strip().lower()
    if idioma_da_casa and not idioma.valido(idioma_da_casa):
        raise ConfigErro(f"SOCIAL_IDIOMA inválido: use {' ou '.join(idioma.IDIOMAS)}.")

    session_ttl = int(env.get("SOCIAL_SESSION_TTL_SECONDS") or (7 * 86400))
    session_renew = int(env.get("SOCIAL_SESSION_RENEW_AFTER_SECONDS") or (session_ttl // 2))
    lockout_max = int(env.get("SOCIAL_LOCKOUT_MAX_FAILURES") or 5)
    lockout_window = int(env.get("SOCIAL_LOCKOUT_WINDOW_SECONDS") or 900)
    meta_app_secret = env.get("SOCIAL_META_APP_SECRET") or None
    raw_redirect = env.get("SOCIAL_REDIRECT_HOSTS") or ""
    redirect_hosts_list: list[str] = []
    for item in raw_redirect.split(","):
        h = item.strip().lower()
        if not h:
            continue
        if any(c in h for c in ("/", "\\", " ", "@", "?", "#")) or any(ord(c) < 32 for c in h):
            raise ConfigErro(f"Host inválido em SOCIAL_REDIRECT_HOSTS: {item!r}")
        if h != host.lower() and h not in redirect_hosts_list:
            redirect_hosts_list.append(h)
    if parsed_public.scheme == "http":
        # No modo local, quem digita localhost cai no endereço configurado em vez de um 404.
        porta = f":{parsed_public.port}" if parsed_public.port else ""
        for nome in ("127.0.0.1", "localhost"):
            alternativo = nome + porta
            if alternativo != host.lower() and alternativo not in redirect_hosts_list:
                redirect_hosts_list.append(alternativo)

    return AppConfig(
        config_dir=config_dir,
        state_dir=state_dir,
        db_path=db_path,
        media_dir=media_dir,
        apps_dir=apps_dir,
        public_url=public_url,
        host=host,
        port=port,
        postiz_url=postiz_url,
        postiz_key_path=postiz_key_path,
        session_ttl_seconds=session_ttl,
        session_renew_after_seconds=session_renew,
        lockout_max_failures=lockout_max,
        lockout_window_seconds=lockout_window,
        session_rotation_grace_seconds=int(env.get("SOCIAL_SESSION_ROTATION_GRACE_SECONDS") or 15),
        meta_app_secret=meta_app_secret,
        autorizar_gasto_x=env.get("SOCIAL_AUTORIZAR_GASTO_X") == "1",
        media_pub_ttl_seconds=max(60, int(env.get("SOCIAL_MEDIA_PUB_TTL_SECONDS") or 1200)),
        ordem_atraso_limite_segundos=max(60, int(env.get("SOCIAL_ORDEM_ATRASO_LIMITE_SEGUNDOS") or 7200)),
        redirect_hosts=tuple(redirect_hosts_list),
        marca_central=marca_central,
        idioma=idioma_da_casa,
        proxies_confiaveis=tuple(proxies),
        saida_dir=Path(env["SOCIAL_SAIDA_DIR"]) if env.get("SOCIAL_SAIDA_DIR") else None,
        media_public_url=_endereco_de_midia(env.get("SOCIAL_MEDIA_PUBLIC_URL") or ""),
        responsavel=(env.get("SOCIAL_RESPONSAVEL") or RESPONSAVEL_PADRAO).strip()[:160],
    )
