"""Vídeo que a Meta leva minutos para processar: o painel espera até 5, pergunta cada vez menos e, se desistir, diz que nada saiu."""
from __future__ import annotations

import json

import pytest

from app import trabalhador
from app.db import connect
from app.lotes import registrar_decisao
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador, conectar_por_token
from app.ordens import ENVIO_PARADO_SEGUNDOS, criar_ordem_envio, processar_ordens
from app.publicador import RoteadorPublicador
from app.trabalhador import SINAL_VENCE_SEGUNDOS, ler_sinal
from tests.apoio_casa import TOKEN_IG, MetaSimulada, cfg_de_casa, entrar
from tests.test_meta_instagram_unified import _criar_lote_pecas, _FakeClock


class MetaDemorada(MetaSimulada):
    """Cada contêiner fica pronto tantos segundos depois de criado."""

    def __init__(self, relogio, demora: float):
        super().__init__()
        self.relogio, self.demora, self.prontos, self.perguntas = relogio, demora, {}, []

    def __call__(self, metodo, url, **kw):
        fim = url.rsplit("/", 1)[1]
        if metodo == "POST" and fim == "media":
            cid = str(18100000000000000 + len(self.prontos))
            self.prontos[cid] = self.relogio() + self.demora
            return 200, json.dumps({"id": cid}).encode()
        if fim in self.prontos:
            self.perguntas.append(self.relogio())
            return 200, json.dumps({"status_code": "FINISHED" if self.relogio() >= self.prontos[fim] else "IN_PROGRESS"}).encode()
        return super().__call__(metodo, url, **kw)


class Casa:
    def __init__(self, pasta, demora: float, **lote):
        self.relogio = _FakeClock()
        self.cfg = cfg_de_casa(pasta)
        self.dona, self.meta = entrar(self.cfg, clock=self.relogio), MetaDemorada(self.relogio, demora)
        cliente = MetaInstagramClient(transport=self.meta, clock=self.relogio)
        conta = conectar_por_token(self.cfg, self.dona, marca_slug="cafe-aurora", access_token=TOKEN_IG, client=cliente, clock=self.relogio)["conta"]
        self.lote = _criar_lote_pecas(self.cfg, pasta, self.dona, codigo="video", **{"formato": "reels", "com_video": True, **lote})
        self.oid = int(criar_ordem_envio(
            self.cfg, self.dona, lote_id=self.lote["lote_id"], revisao_id=self.lote["revisao_id"], peca_id=self.lote["peca_id"],
            conta_id=conta["id"], clock=self.relogio,
        )["ordem"]["id"])
        self.pub = RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(
            self.cfg, client=cliente, clock=self.relogio, sleep_fn=self.dormir,
        ))

    def dormir(self, segundos: float) -> None:
        self.relogio.advance(segundos)

    def rodar(self) -> tuple[str, str]:
        processar_ordens(self.cfg, self.pub, clock=self.relogio, coletar_metricas=False)
        with connect(self.cfg.db_path) as conn:
            return tuple(conn.execute("SELECT status, detalhe FROM ordens_envio WHERE id = ?", (self.oid,)).fetchone())


@pytest.mark.parametrize("demora", [0, 50, 90, 200, 299])
def test_video_que_leva_ate_cinco_minutos_sai(tmp_path, demora):
    casa = Casa(tmp_path, demora)
    assert casa.rodar()[0] == "publicada"
    assert casa.meta.quantas("/media_publish") == 1


def test_as_perguntas_vao_se_espacando(tmp_path):
    casa = Casa(tmp_path, 10_000)
    casa.rodar()
    horas = casa.meta.perguntas
    pausas = [b - a for a, b in zip(horas, horas[1:])]
    assert pausas == sorted(pausas) and sum(pausas) == 300
    assert pausas[0] <= 2 and pausas[-1] == 60, "a foto não espera à toa, e no fim é uma por minuto, como a Meta pede"
    assert len(horas) <= 15


def test_passou_de_cinco_minutos_diz_que_nada_saiu(tmp_path):
    casa = Casa(tmp_path, 10_000)
    status, detalhe = casa.rodar()
    assert (status, casa.meta.quantas("/media_publish")) == ("falhou", 0)
    assert "ainda estava processando" in detalhe and "Nada saiu" in detalhe
    assert casa.rodar()[0] == "falhou" and casa.meta.quantas("/media_publish") == 0, "sozinho, não tenta de novo"


def test_a_pessoa_le_que_estava_processando_e_nao_que_foi_recusado(tmp_path):
    from app.pendencias import listar_pendencias

    casa = Casa(tmp_path, 10_000)
    casa.rodar()
    [aviso] = listar_pendencias(casa.cfg, casa.dona, clock=casa.relogio)
    assert "ainda estava processando" in aviso["houve"] and "Nada saiu" in aviso["houve"] and "recusou" not in aviso["houve"]


def test_o_ok_que_cai_no_quarto_minuto_ainda_impede_o_post(tmp_path):
    casa = Casa(tmp_path, 290)

    def dormir(segundos: float) -> None:
        antes = casa.relogio()
        casa.relogio.advance(segundos)
        if antes - inicio < 240 <= casa.relogio() - inicio:
            registrar_decisao(casa.cfg, sessao=casa.dona, lote_id=casa.lote["lote_id"], revisao_id=casa.lote["revisao_id"],
                              acao="pedir_ajuste", comentario="Troque a legenda")

    inicio, casa.pub.meta_ig.sleep_fn = casa.relogio(), dormir
    assert casa.rodar() == ("bloqueada", "revisao_substituida_ou_nao_aprovada")
    assert casa.meta.quantas("/media_publish") == 0


def test_carrossel_nao_soma_a_espera_de_cada_item(tmp_path):
    """Os itens são processados juntos. Um por vez, dez vídeos passariam da meia hora em que o envio é dado como parado."""
    casa = Casa(tmp_path, 250, formato="carrossel", slides=10)
    inicio = casa.relogio()
    assert casa.rodar()[0] == "publicada"
    assert casa.relogio() - inicio <= 600 < ENVIO_PARADO_SEGUNDOS


def test_esperar_video_nao_faz_o_trabalhador_parecer_parado(tmp_path, monkeypatch):
    casa = Casa(tmp_path, 0)
    monkeypatch.setattr(trabalhador.time, "sleep", lambda s: None)
    assert not ler_sinal(casa.cfg.state_dir)["ativo"]
    trabalhador.montar_publicador(casa.cfg).meta_ig.sleep_fn(60)
    assert ler_sinal(casa.cfg.state_dir)["ativo"] and SINAL_VENCE_SEGUNDOS > 60
