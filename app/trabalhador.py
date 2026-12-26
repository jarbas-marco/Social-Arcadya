"""Trabalhador: publica o que já foi aprovado e programado, confere recibos e sincroniza leituras."""
from __future__ import annotations

import datetime as dt
import json
import signal
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.config import AppConfig
    from app.publicador import PublicadorSocial

ARQUIVO_SINAL = "trabalhador.json"
SINAL_VENCE_SEGUNDOS = 600


def montar_publicador(cfg: AppConfig) -> PublicadorSocial:
    """Instagram pelo conector próprio; as demais redes pelo Postiz, quando configurado."""
    from app.meta_instagram import MetaInstagramPublicador
    from app.publicador import RoteadorPublicador, publicador_postiz

    def esperar(segundos: float) -> None:
        _dar_sinal(cfg)  # esperar a Meta processar um vídeo não é estar parado
        time.sleep(segundos)

    return RoteadorPublicador(postiz=publicador_postiz(cfg), meta_ig=MetaInstagramPublicador(cfg, sleep_fn=esperar))


def _dar_sinal(cfg: AppConfig, erro: str = "") -> None:
    from app.config import atomic_write_private

    agora = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    atomic_write_private(cfg.state_dir / ARQUIVO_SINAL, json.dumps({"em": agora, "erro": erro}) + "\n")


def executar_ciclo(cfg: AppConfig) -> dict[str, Any]:
    from app.autorizacao import recolher_oks_de_anuncio
    from app.conectores import sincronizar_conectores_pendentes
    from app.meta_instagram import renovar_tokens_instagram
    from app.ordens import processar_ordens
    from app.saida_midia import arrumar_saida

    recolhidos = recolher_oks_de_anuncio(cfg)
    try:
        res = processar_ordens(cfg, montar_publicador(cfg))
    finally:
        arrumar_saida(cfg)  # mesmo que a fila falhe, link sem ok ou vencido não fica na saída
    chaves = renovar_tokens_instagram(cfg)  # depois da fila: um defeito aqui não segura post
    if recolhidos:
        res["oks_de_anuncio_recolhidos"] = recolhidos
    leituras = sincronizar_conectores_pendentes(cfg, apenas_auto=True)
    if leituras["sincronizados"] or leituras["erros"]:
        res["conectores_auto"] = leituras
    if any(chaves.values()):
        res["chaves_instagram"] = chaves
    return res


def rodar(cfg: AppConfig, *, intervalo: int = 45, parar: threading.Event | None = None) -> int:
    """Repete o ciclo até receber SIGTERM. Um ciclo com erro não derruba os próximos."""
    fim = parar or threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sinal in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sinal, lambda *_: fim.set())
    espera = max(5, min(3600, int(intervalo)))
    ultimo = ""
    while not fim.is_set():
        erro = ""
        try:
            resumo = json.dumps(executar_ciclo(cfg), ensure_ascii=False, sort_keys=True)
            if resumo != ultimo:
                print(resumo, flush=True)
                ultimo = resumo
        except Exception as exc:  # noqa: BLE001 - o motivo fica no registro e o próximo ciclo tenta de novo
            erro = type(exc).__name__
            print(f"Ciclo com erro: {erro}", file=sys.stderr, flush=True)
        _dar_sinal(cfg, erro)
        fim.wait(espera)
    return 0


def ler_sinal(state_dir: Path, *, agora: float | None = None) -> dict[str, Any]:
    """Estado do trabalhador para a tela Sistema e para o healthcheck."""
    caminho = Path(state_dir) / ARQUIVO_SINAL
    try:
        idade = (time.time() if agora is None else agora) - caminho.stat().st_mtime
        dados = json.loads(caminho.read_text(encoding="utf-8"))
        return {"ativo": idade <= SINAL_VENCE_SEGUNDOS, "em": str(dados["em"]), "erro": str(dados.get("erro") or "")}
    except (OSError, ValueError, KeyError, TypeError):
        return {"ativo": False, "em": "", "erro": ""}


if __name__ == "__main__":  # healthcheck do contêiner
    from app.config import load_config

    raise SystemExit(0 if ler_sinal(load_config().state_dir)["ativo"] else 1)
