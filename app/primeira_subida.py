"""Primeira subida: segredos, banco, marca e usuário inicial. Rodar de novo não altera nada."""
from __future__ import annotations

import fcntl
import os
import secrets

from app import idioma
from app.auth import criar_usuario
from app.config import AppConfig, gerar_segredos
from app.db import connect, init_db
from app.idioma import tr
from app.marcas import criar_marca, listar_marcas
from app.saida_midia import arrumar_saida

USUARIO_INICIAL = "admin"
NOME_MARCA_INICIAL = "Minha marca"


def _no_idioma_da_casa(cfg: AppConfig, frase: str, **valores: str) -> str:
    # Na primeira subida ainda não há navegador nem pessoa: vale SOCIAL_IDIOMA.
    with idioma.em(cfg.idioma):
        return tr(frase, **valores)


def iniciar(cfg: AppConfig) -> str | None:
    """Prepara o volume. Devolve a senha só na vez em que cria o primeiro usuário; ela não é guardada."""
    cfg.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(cfg.config_dir, 0o700)
    cfg.ensure_dirs()
    fd = os.open(cfg.config_dir / ".iniciar.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not (cfg.config_dir / "segredos.json").exists():
            gerar_segredos(cfg.config_dir)
        cfg.resolve_token_enc_key()
        init_db(cfg.db_path)
        arrumar_saida(cfg)
        with connect(cfg.db_path) as conn:
            tem_usuario = conn.execute("SELECT 1 FROM usuarios LIMIT 1").fetchone() is not None
        if tem_usuario:
            return None
        if not listar_marcas(cfg.db_path):
            criar_marca(cfg.db_path, slug=cfg.marca_central, nome=_no_idioma_da_casa(cfg, NOME_MARCA_INICIAL))
        senha = secrets.token_urlsafe(15)
        criar_usuario(
            cfg.db_path,
            username=USUARIO_INICIAL,
            nome=_no_idioma_da_casa(cfg, "Administrador"),
            senha=senha,
            papel="aprovador",
            marcas_slugs=[m["slug"] for m in listar_marcas(cfg.db_path)],
            administrador=True,
            criado_por="primeira subida",
        )
        return senha
    finally:
        os.close(fd)


def texto_da_senha_inicial(cfg: AppConfig, senha: str) -> str:
    linha = "=" * 60
    texto = _no_idioma_da_casa(
        cfg,
        "  Social Arcadya: {endereco}\n"
        "  Usuário: {usuario}\n"
        "  Senha:   {senha}\n"
        "  Ela aparece só agora. Troque em Minha senha, no menu.",
        endereco=cfg.public_url, usuario=USUARIO_INICIAL, senha=senha,
    )
    return f"{linha}\n{texto}\n{linha}"
