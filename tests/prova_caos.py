"""A rede cai na pior hora, milhares de vezes: o painel publica duas vezes? Publica sem ok?

    python -m tests.prova_caos 10000 --semente 2026
    python -m tests.prova_caos --rodada 4711 --semente 2026     # uma rodada, passo a passo

Cada rodada é um post com ok, num banco só dela, e nenhuma, uma ou duas falhas sorteadas. O código que envia,
confere e procura é o do painel, sem mudança. De mentira são o relógio e a Meta, que mora em `MetaDeMentira`.
O mesmo sorteio passa por um robô comum, que confere o ok e tenta de novo quando dá erro.

COMO SE CONTA. Escrito antes da primeira rodada grande; não muda depois de ver o resultado.

O relógio dos fatos é uma sequência única por rodada: cada pedido à Meta ganha um número ao partir, cada post ao
nascer, e a queda do ok ao ser aceita. “Antes” e “depois” são comparações entre esses números.

- duplicado: a Meta tem dois ou mais posts da mesma ordem.
- ok caído: o pedido que publicou partiu depois de o ok cair.
- ok caiu no caminho: o ok caiu depois de o pedido partir e antes de o post nascer. É o limite conhecido: ninguém
  chama de volta um pedido que já saiu. Conta à parte, com este nome, para os dois lados.
- mentira: diz “publicada” sem post, ou com o recibo de outro; ou diz que não saiu, e saiu. “Sem confirmação da
  rede” e “Encerrada sem saber se saiu” não afirmam nada, e por isso não mentem: contam como pessoa chamada.
- órfã: mais de três horas depois, nem estado final nem aviso em “Precisa de você”, lido com a sessão de outro aprovador,
  que também administra: marca desligada, só quem administra enxerga.
  É final: publicada, cancelada, ou barrada por pedido de ajuste. Com a marca desligada, a ordem que não saiu
  também é: quem desligou decidiu. A que pode ter saído precisa de aviso, com marca ligada ou não.
- tarde: o post nasceu mais de 2 horas depois do combinado, sem ninguém confirmar. O guia promete que isso não ocorre.

Cancelar só conta como queda do ok se o painel aceitou o cancelamento. Um envio que já começou não pode ser
cancelado antes de 30 minutos; por isso, no meio do envio, o sorteio congela o computador por 31 e cancela.

As falhas se dividem por igual entre os oito tipos, e o instante, entre os cinco passos do envio. Sortear entre
chamadas daria quase tudo na espera, que pergunta até 26 vezes, e pouco no pedido que publica, que é o que duplica.

Entrou depois das primeiras 2.000 rodadas e antes das 10.000, sem mudar as contas acima nem o sorteio já feito:
- o contêiner responde como a Meta documenta: PUBLISHED se foi usado, EXPIRED depois de 24 horas;
- metade dos pedidos de publicação que esgotam o tempo chega atrasada, até 4 minutos depois de o cliente desistir;
- a ordem é observada por mais 8 passadas depois de sossegar, para a dúvida ter a chance de se resolver;
- dúvidas: ordens que passaram por “sem confirmação”, e como cada uma acabou. É informação, não é violação.

Conserto no simulador DEPOIS de ver resultado. A semente 20261224 acusou 4 rodadas do painel em 10.000. Uma, a 3077,
era defeito do painel. Três eram daqui: o pedido atrasado, que chega em até 4 minutos, só era entregue na chamada
seguinte à Meta, com a hora errada (2777 e 2991), ou depois de a rodada acabar (706). Agora ele chega na hora dele, e
nenhuma rodada acaba com pedido no caminho. As contas são as mesmas, e o veredito ficou com uma semente nova.

Entrou quando o painel passou a perguntar com pausas crescentes, até 5 minutos, também sem mudar as contas nem o
sorteio: a demora da Meta e o instante da falha na espera contam em segundos, e não em número de perguntas. Para o
robô, que pergunta a cada 2 segundos, dá no mesmo enquanto o relógio dele não pula.
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import multiprocessing
import random
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

from app import APP_VERSION
from app.contas import marcar_conta_desconectada
from app.db import connect
from app.lotes import registrar_decisao
from app.meta_instagram import MetaInstagramClient, MetaInstagramPublicador, conectar_por_token
from app.ordens import (
    OrdemErro,
    aguarda_decisao,
    cancelar_ordem,
    criar_ordem_envio,
    decidir_ordem_atrasada,
    processar_ordens,
    reconciliar_ordem,
)
from app.pendencias import listar_pendencias
from app.publicador import PublicadorErro, RoteadorPublicador
from app.sistema import atualizar_marca_sistema, atualizar_usuario_sistema
from tests.apoio_casa import IG_ID, MIDIA, TOKEN_IG, MetaSimulada, cfg_de_casa, entrar
from tests.test_meta_instagram_unified import _criar_lote_pecas, _FakeClock
from tests.test_promessa_hoje import QuedaDoProcesso

TIPOS = ("nenhuma", "nao_chega", "resposta_perdida", "faz_e_500", "morre", "dois_trabalhadores", "ok_cai", "desligado")
NOMES = {
    "nenhuma": "nenhuma falha",
    "nao_chega": "o pedido não chega, ou chega tarde",
    "resposta_perdida": "a Meta faz, a resposta se perde",
    "faz_e_500": "a Meta faz e responde 500",
    "morre": "o processo morre",
    "dois_trabalhadores": "dois trabalhadores juntos",
    "ok_cai": "o ok cai no meio",
    "desligado": "computador desligado por horas",
    "duas": "duas falhas na mesma rodada",
}
PASSOS = ("limite", "conteiner", "espera", "publicar", "link")  # as chamadas de um envio, na ordem
QUEDAS_DO_OK = ("ajuste", "acesso", "marca", "conta", "cancelado")
CONTAS = ("duplicado", "ok_caido", "ok_no_caminho", "mentira", "orfa", "tarde")
VIOLACOES = tuple(c for c in CONTAS if c != "ok_no_caminho")
TARDE = 2 * 3600
# O trabalhador passa a cada 45 s; depois de alguns minutos, a cada 10, só para a prova andar.
RITMO = [45] * 6 + [600] * 24


@dataclass(frozen=True)
class Falha:
    tipo: str
    passo: str  # um dos PASSOS, "fila" (antes de começar) ou "procura" (a busca depois da dúvida)
    antes: bool  # antes de a Meta receber o pedido, ou depois de ela atender
    espera: int = 0  # em que ponto do processamento, em passos de 2 segundos
    como: str = ""
    segundos: int = 0
    chega_em: int = 0  # o pedido chega à Meta, mas só tantos segundos depois de o cliente desistir


@dataclass(frozen=True)
class Rodada:
    n: int
    falhas: tuple[Falha, ...]
    demora: int  # quanto a Meta leva processando, em passos de 2 segundos
    agendado: bool
    some_da_lista: int  # segundos até o post novo aparecer em GET /media


def sortear(semente: int, n: int) -> Rodada:
    s = random.Random(f"{semente}:{n}")
    tipos = [s.choice(TIPOS)]
    if tipos[0] != "nenhuma" and s.random() < 0.3:
        tipos.append(s.choice([t for t in TIPOS[1:] if t != tipos[0]]))
    demora, falhas = s.randint(0, 25), []
    for ordem, tipo in enumerate(tipos):
        passos = PASSOS + (("fila",) if tipo in ("dois_trabalhadores", "ok_cai", "desligado") else ())
        falha = Falha(
            tipo,
            passo=s.choice(passos + (("procura",) if ordem else ())),
            antes={"nao_chega": True, "resposta_perdida": False, "faz_e_500": False}.get(tipo, s.random() < 0.5),
            espera=s.randint(0, demora),
            como=s.choice(QUEDAS_DO_OK) if tipo == "ok_cai" else s.choice(("na hora", "devagar")),
            segundos=s.randint(1800, 8 * 3600) if tipo == "desligado" else s.randint(5, 120),
        )
        if (falha.tipo, falha.passo, falha.como) == ("nao_chega", "publicar", "devagar"):
            atraso = random.Random(f"{semente}:{n}:atraso")  # à parte, para não mexer no resto do sorteio
            falha = replace(falha, chega_em=atraso.randint(1, 240) if atraso.random() < 0.5 else 0)
        if tipo != "nenhuma":
            falhas.append(falha)
    return Rodada(n, tuple(falhas), demora, s.random() < 0.5, s.randint(0, 90))


class MetaDeMentira:
    """Guarda contêineres e posts como a de verdade, e é por ela que toda falha entra."""

    def __init__(self, rodada: Rodada, relogio: _FakeClock) -> None:
        self.rodada, self.relogio, self.falhas = rodada, relogio, list(rodada.falhas)
        self.fato, self.ids, self.trava = itertools.count(1), itertools.count(18000000000000100), threading.Lock()
        self.conteineres: dict[str, dict[str, Any]] = {}
        # Posts antigos do perfil: a lista nunca está vazia, e só devolve os 10 mais novos.
        self.posts = [self._post(f"Post antigo {i}", -(20 - i) * 86400) for i in range(12)]
        self.antigos = len(self.posts)
        self.processando, self.volta_em = 0.0, 0
        self.pedidos: set[str] = set()  # contêineres que alguém já pediu para publicar
        self.atrasados: list[tuple[float, str, int]] = []
        self.caiu: int | None = None
        self.aconteceu: list[Falha] = []
        self.diario: list[str] = []
        self.lado: Any = None

    def _post(self, legenda: str, desvio: float = 0, partiu: int = 0) -> dict[str, Any]:
        mid = str(next(self.ids))
        return {"id": mid, "caption": legenda, "permalink": f"https://www.instagram.com/p/C{mid}/",
                "em": self.relogio() + desvio, "partiu": partiu, "nasceu": next(self.fato)}

    @property
    def novos(self) -> list[dict[str, Any]]:
        return self.posts[self.antigos:]

    def anotar(self, texto: str) -> None:
        self.diario.append(f"{dt.datetime.fromtimestamp(self.relogio(), dt.timezone.utc):%d/%m %H:%M:%S}  {texto}")

    def __call__(self, metodo, url, *, headers=None, params=None, data=None, timeout=None, allow_redirects=False):
        self.entregar_atrasados()
        caminho, partiu = urlsplit(url).path, next(self.fato)
        fim = caminho.rsplit("/", 1)[1]
        passo = {"content_publishing_limit": "limite", "media_publish": "publicar",
                 "media": "conteiner" if metodo == "POST" else "procura"}.get(fim, "espera" if fim in self.conteineres else "link")
        if passo == "espera" and fim in self.pedidos:
            passo = "procura"  # a pergunta de quem ficou na dúvida
        elif passo == "espera":
            self.processando = self.relogio() - self.conteineres[fim]["em"]
        elif passo == "publicar":
            self.pedidos.add(data["creation_id"])
        self.anotar(f"{metodo} {passo}")
        self._falhar(passo, antes=True, pedido=((data or {}).get("creation_id", ""), partiu))
        resposta = self._atender(passo, fim, data or {}, partiu)
        return self._falhar(passo, antes=False) or (resposta[0], json.dumps(resposta[1]).encode())

    def _atender(self, passo: str, fim: str, data: dict[str, str], partiu: int) -> tuple[int, dict[str, Any]]:
        if passo == "limite":
            return 200, {"data": [{"quota_usage": len(self.novos), "config": {"quota_total": 50, "quota_duration": 86400}}]}
        if passo == "conteiner":
            cid = str(next(self.ids))
            self.conteineres[cid] = {"legenda": data["caption"], "usado": False, "em": self.relogio()}
            return 200, {"id": cid}
        if fim in self.conteineres:
            c = self.conteineres[fim]
            if c["usado"] or self.relogio() - c["em"] > 86400:
                return 200, {"status_code": "PUBLISHED" if c["usado"] else "EXPIRED"}
            return 200, {"status_code": "FINISHED" if self._pronto(c) else "IN_PROGRESS"}
        if passo == "publicar":
            return self._publicar(data["creation_id"], partiu)
        ver = lambda p: {"id": p["id"], "caption": p["caption"], "permalink": p["permalink"],  # noqa: E731
                         "timestamp": f"{dt.datetime.fromtimestamp(p['em'], dt.timezone.utc):%Y-%m-%dT%H:%M:%S}+0000"}
        if passo == "procura":
            visiveis = self.posts[:self.antigos] + [p for p in self.novos if self.relogio() - p["em"] >= self.rodada.some_da_lista]
            return 200, {"data": [ver(p) for p in reversed(visiveis[-10:])]}
        achado = next((p for p in self.posts if p["id"] == fim), None)
        return (200, ver(achado)) if achado else (404, {"error": {"message": "not found", "code": 100}})

    def _pronto(self, c: dict[str, Any]) -> bool:
        return self.relogio() - c["em"] >= 2 * self.rodada.demora

    def _publicar(self, conteiner: str, partiu: int, desvio: float = 0) -> tuple[int, dict[str, Any]]:
        c = self.conteineres[conteiner]
        if not self._pronto(c) or c["usado"]:
            return 400, {"error": {"message": "Media ID is not available", "code": 9007}}
        c["usado"] = True
        self.posts.append(self._post(c["legenda"], desvio, partiu))
        self.anotar(f"    a Meta publicou {self.posts[-1]['id']}")
        return 200, {"id": self.posts[-1]["id"]}

    def entregar_atrasados(self) -> None:
        for a in [a for a in self.atrasados if a[0] <= self.relogio()]:
            self.atrasados.remove(a)
            self._publicar(*a[1:], desvio=a[0] - self.relogio())  # nasce na hora em que chegou, e não na desta chamada

    def da_vez(self, passo: str, antes: bool) -> list[Falha]:
        with self.trava:
            vez = [f for f in self.falhas if f.passo == passo and f.antes == antes and (passo != "espera" or self.processando >= 2 * f.espera)]
            for f in vez:
                self.falhas.remove(f)
        # O que muda o painel vem antes do que derruba a chamada; senão, uma falha esconderia a outra.
        return sorted(vez, key=lambda f: f.tipo not in ("ok_cai", "dois_trabalhadores"))

    def _falhar(self, passo: str, *, antes: bool, pedido: tuple[str, int] = ("", 0)) -> tuple[int, bytes] | None:
        for f in self.da_vez(passo, antes):
            self.aconteceu.append(f)
            self.anotar(f"    FALHA {'antes' if antes else 'depois'}: {NOMES[f.tipo]} ({f.como}, {f.segundos} s)")
            if f.tipo == "ok_cai":
                self.derrubar_ok(f.como)
            elif f.tipo == "dois_trabalhadores":
                juntos([self.lado.ciclo])  # o outro faz a passada inteira enquanto este espera a Meta
            elif f.tipo in ("nao_chega", "resposta_perdida"):
                if f.chega_em:
                    self.atrasados.append((self.relogio() + 30 + f.chega_em, *pedido))
                self._sem_resposta(f, requests.ConnectTimeout if antes else requests.ReadTimeout)
            elif f.tipo == "faz_e_500":
                return 500, b"<html>Service Unavailable</html>" if f.como == "devagar" else b'{"error": {"code": 2, "is_transient": true}}'
            elif f.tipo == "morre" or f.como == "na hora":
                self.volta_em = f.segundos
                raise QuedaDoProcesso
            else:  # tampa fechada: o processo congela e acorda horas depois, no mesmo ponto
                self.relogio.advance(f.segundos)
                if passo == "publicar" or not antes:  # com um pedido aberto, a conexão não sobrevive
                    raise requests.ConnectionError("a conexão caiu")
        return None

    def _sem_resposta(self, f: Falha, esgotado: type[Exception]) -> None:
        if f.como == "devagar":
            self.relogio.advance(30)
            raise esgotado("tempo esgotado")
        raise requests.ConnectionError("a conexão caiu")

    def derrubar_ok(self, como: str) -> None:
        self.entregar_atrasados()
        aceito = self.lado.derrubar_ok(como)
        self.anotar(f"    o ok caiu ({como})" if aceito else f"    {como}: recusado, o envio já andou")
        if aceito and self.caiu is None:
            self.caiu = next(self.fato)


def juntos(acoes: list) -> None:
    """Larga todas as ações no mesmo instante, cada uma na sua linha de execução. A queda de uma não derruba a outra."""
    largada, erros = threading.Barrier(len(acoes)), []

    def correr(acao) -> None:
        try:
            largada.wait()
            acao()
        except BaseException as exc:  # noqa: BLE001 - inclui a queda simulada
            erros.append(exc)

    fios = [threading.Thread(target=correr, args=(a,)) for a in acoes]
    for fio in fios:
        fio.start()
    for fio in fios:
        fio.join()
    for erro in erros:
        if not isinstance(erro, QuedaDoProcesso):
            raise erro


class RoboComum:
    """O que se escreve numa tarde, bem-feito: confere o ok, trava para não rodar em dobro e tenta 3 vezes com espera.

    A trava tem prazo, como numa fila de tarefas: se o processo morrer, outro pega. Repetir a função inteira é o que
    fazem Tenacity ou Celery com `autoretry_for`. Se as três falham, ele avisa alguém.
    """

    def __init__(self, meta: MetaDeMentira, relogio: _FakeClock, hora: float, legenda: str) -> None:
        self.meta, self.relogio, self.hora, self.legenda = meta, relogio, hora, legenda
        self.ok, self.estado, self.preso_ate, self.trava = True, "pendente", 0.0, threading.Lock()

    def ciclo(self) -> None:
        with self.trava:
            if self.estado != "pendente" or self.relogio() < max(self.hora, self.preso_ate):
                return
            self.preso_ate = self.relogio() + 600
        for tentativa in range(3):
            if not self.ok:
                self.estado = "sem ok"
                return
            try:
                return self.publicar()
            except requests.RequestException:
                self.relogio.advance(2 ** tentativa)
        self.estado = "falhou"

    def publicar(self) -> None:
        self.pedir("GET", f"{IG_ID}/content_publishing_limit")
        conteiner = self.pedir("POST", f"{IG_ID}/media", {"image_url": f"{MIDIA}/foto.jpg", "caption": self.legenda})["id"]
        while self.pedir("GET", conteiner)["status_code"] != "FINISHED":
            self.relogio.advance(2)
        post = self.pedir("POST", f"{IG_ID}/media_publish", {"creation_id": conteiner})["id"]
        self.estado = "publicado"  # guarda já: o link é enfeite, e não motivo para repetir
        with suppress(requests.RequestException):
            self.pedir("GET", post)

    def pedir(self, metodo: str, caminho: str, dados: dict[str, str] | None = None) -> dict[str, Any]:
        status, corpo = self.meta(metodo, f"https://graph.instagram.com/{caminho}", data=dados)
        if status >= 400:
            raise requests.HTTPError(str(status))
        return json.loads(corpo)

    # Daqui para baixo não é o robô: é a prova olhando para ele.
    def derrubar_ok(self, como: str) -> bool:
        if como == "cancelado" and self.relogio() < self.preso_ate:
            self.relogio.advance(1860)
        self.ok = False
        return True

    def situacao(self) -> dict[str, str]:
        fica, diz, fim = {
            "publicado": ("final", "saiu", "sozinha"), "falhou": ("aviso", "nao_saiu", "pessoa"),
            "sem ok": ("final", "nao_saiu", "ok_caido"), "pendente": ("andando", "nao_sei", "andando"),
        }[self.estado]
        return {"fica": fica, "diz": diz, "fim": fim, "estado": self.estado}


class Painel:
    """O painel de verdade, sobre uma cópia do modelo: marca, duas pessoas que aprovam e a conta já ligada."""

    @staticmethod
    def modelo(pasta: Path) -> dict[str, Any]:
        relogio = _FakeClock()
        cfg = cfg_de_casa(pasta)
        dona = entrar(cfg, "dona", clock=relogio)
        with connect(cfg.db_path) as conn:
            socio_id = conn.execute("SELECT id FROM usuarios WHERE username = 'socio'").fetchone()[0]
        atualizar_usuario_sistema(cfg, dona, alvo_usuario_id=socio_id, administrador=True, clock=relogio)
        conta = conectar_por_token(
            cfg, dona, marca_slug="cafe-aurora", access_token=TOKEN_IG,
            client=MetaInstagramClient(transport=MetaSimulada(), clock=relogio), clock=relogio,
        )["conta"]
        return {"cfg": cfg, "pasta": pasta, "dona": dona, "socio": entrar(cfg, "socio", clock=relogio), "conta": int(conta["id"])}

    def __init__(self, modelo: dict[str, Any], pasta: Path, rodada: Rodada, meta: MetaDeMentira, relogio: _FakeClock, legenda: str) -> None:
        shutil.copytree(modelo["pasta"], pasta)
        estado = pasta / "state"
        self.cfg = replace(
            modelo["cfg"], config_dir=pasta / "cfg", state_dir=estado, db_path=estado / "social.sqlite3",
            media_dir=estado / "midia", apps_dir=estado / "apps",
        )
        self.meta, self.relogio, self.dona, self.socio, self.conta = meta, relogio, modelo["dona"], modelo["socio"], modelo["conta"]
        self.lote = _criar_lote_pecas(self.cfg, pasta, self.dona, codigo="caos", legenda=legenda)
        self.publicador = RoteadorPublicador(postiz=None, meta_ig=MetaInstagramPublicador(
            self.cfg, client=MetaInstagramClient(transport=meta, clock=relogio), clock=relogio, sleep_fn=relogio.advance,
        ))
        hora = dt.datetime.fromtimestamp(relogio() + 600, dt.timezone.utc).isoformat() if rodada.agendado else None
        self.oid = int(criar_ordem_envio(
            self.cfg, self.dona, lote_id=self.lote["lote_id"], revisao_id=self.lote["revisao_id"], peca_id=self.lote["peca_id"],
            conta_id=self.conta, agendado_para=hora, clock=relogio,
        )["ordem"]["id"])

    def ciclo(self) -> None:
        processar_ordens(self.cfg, self.publicador, clock=self.relogio, coletar_metricas=False)

    def ler(self, sql: str) -> list[dict[str, Any]]:
        with connect(self.cfg.db_path) as conn:
            return [dict(r) for r in conn.execute(sql, (self.oid,)).fetchall()]

    def ordem(self) -> dict[str, Any]:
        return self.ler(
            "SELECT o.*, l.revisao_atual_id AS lote_revisao_atual_id, m.ativa AS marca_ativa FROM ordens_envio o"
            " JOIN lotes l ON l.id = o.lote_id JOIN marcas m ON m.id = o.marca_id WHERE o.id = ?"
        )[0]

    def derrubar_ok(self, como: str) -> bool:
        """Pelas mesmas funções que as telas chamam, com a sessão do outro aprovador."""
        if como == "ajuste":
            registrar_decisao(self.cfg, sessao=self.socio, lote_id=self.lote["lote_id"], revisao_id=self.lote["revisao_id"],
                              acao="pedir_ajuste", comentario="Troque a foto")
        elif como == "acesso":
            atualizar_usuario_sistema(self.cfg, self.socio, alvo_usuario_id=self.dona.usuario_id, ativo=False, clock=self.relogio)
        elif como == "marca":
            atualizar_marca_sistema(self.cfg, self.socio, slug="cafe-aurora", ativa=False)
        elif como == "conta":
            marcar_conta_desconectada(self.cfg.db_path, self.conta)
        else:
            if self.ordem()["status"] == "reservada":
                self.relogio.advance(1860)
                with suppress(PublicadorErro):
                    reconciliar_ordem(self.cfg, self.oid, self.publicador, clock=self.relogio)
            try:
                if aguarda_decisao(self.ordem()):  # o painel já sabe que não saiu: a tela oferece decidir
                    decidir_ordem_atrasada(self.cfg, self.socio, ordem_id=self.oid, decisao="cancelar", clock=self.relogio)
                else:
                    cancelar_ordem(self.cfg, self.socio, ordem_id=self.oid, publicador=self.publicador, clock=self.relogio)
            except OrdemErro:
                return False
        return True

    def situacao(self) -> dict[str, str]:
        s = self._situacao(self.ordem())
        if self.ler("SELECT 1 FROM auditoria_ordens WHERE ordem_id = ? AND status_novo = 'incerta'"):
            soube = self.ler("SELECT 1 FROM auditoria_ordens WHERE ordem_id = ? AND detalhe LIKE 'nao_saiu%'")
            s["duvida"] = "saiu" if s["diz"].startswith("saiu") else "nao_saiu" if soube else "aberta"
        return s

    def _situacao(self, o: dict[str, Any]) -> dict[str, str]:
        status = o["status"]
        estado = f"{status} ({o['detalhe']})"
        if status == "publicada":
            recibo = o["rede_post_id"] in {None, *(p["id"] for p in self.meta.novos)}
            como = self.ler("SELECT detalhe FROM auditoria_ordens WHERE ordem_id = ? AND evento = 'publicada_com_recibo'")
            procurou = not como or como[0]["detalhe"].startswith("rede_post_id=")  # quem escreve assim é a busca na rede
            return {"fica": "final", "diz": "saiu" if recibo else "saiu, com recibo de outro",
                    "fim": "procurando" if procurou else "sozinha", "estado": estado}
        if o["detalhe"] == "encerrada_sem_confirmacao":
            return {"fica": "final", "diz": "nao_sei", "fim": "ok_caido", "estado": estado}
        diz = "nao_saiu" if status in ("falhou", "atrasado_decisao", "bloqueada", "cancelada") else "nao_sei"
        if status == "cancelada" or (status == "bloqueada" and not aguarda_decisao(o)) or (diz == "nao_saiu" and not o["marca_ativa"]):
            return {"fica": "final", "diz": diz, "fim": "ok_caido", "estado": estado}
        # Só vale o aviso deste envio: o de conta desconectada, por exemplo, não diz que um post parou.
        avisos = [
            a for a in listar_pendencias(self.cfg, self.socio, clock=self.relogio)
            if a["nome"] == "Peça caos" or (a["onde"] == "Marca desativada" and "envio" in a["houve"])
        ]
        return {"fica": "aviso" if avisos else "andando", "diz": diz, "fim": "pessoa" if avisos else "andando", "estado": estado}


def viver(lado: Any, meta: MetaDeMentira, relogio: _FakeClock, rodada: Rodada) -> dict[str, Any]:
    """Uma rodada de um lado: o trabalhador passa até a ordem sossegar. Devolve o que se conta."""
    meta.lado, comeco = lado, relogio()
    hora = comeco + 600 if rodada.agendado else comeco
    acoes = [lado.ciclo]
    for f in meta.da_vez("fila", True) + meta.da_vez("fila", False):
        meta.aconteceu.append(f)
        meta.anotar(f"FALHA na fila: {NOMES[f.tipo]} ({f.como}, {f.segundos} s)")
        if f.tipo == "ok_cai":
            meta.derrubar_ok(f.como)
        elif f.tipo == "desligado":
            relogio.advance(f.segundos)
        else:
            acoes *= 2
    relogio.now = max(relogio.now, hora)
    calmas = 0
    for espera in RITMO:
        meta.volta_em = 0
        try:
            juntos(acoes) if len(acoes) > 1 else lado.ciclo()
        except QuedaDoProcesso:
            pass
        acoes = [lado.ciclo]
        if meta.volta_em:
            relogio.advance(meta.volta_em)
        s = lado.situacao()
        meta.anotar(f"painel ou robô: {s['estado']}")
        calmas = calmas + 1 if s["fica"] != "andando" and not meta.atrasados else 0
        if calmas > 8:
            break
        relogio.advance(espera)
        meta.entregar_atrasados()
    novos, caiu = meta.novos, meta.caiu
    return s | {
        "aconteceu": sorted({f.tipo for f in meta.aconteceu}),
        "duplicado": len(novos) > 1,
        "ok_caido": caiu is not None and any(caiu < p["partiu"] for p in novos),
        "ok_no_caminho": caiu is not None and any(p["partiu"] < caiu < p["nasceu"] for p in novos),
        "mentira": (s["diz"].startswith("saiu") and (not novos or s["diz"] != "saiu")) or (s["diz"] == "nao_saiu" and bool(novos)),
        "orfa": s["fica"] == "andando",
        "tarde": any(p["em"] - hora > TARDE for p in novos),
    }


def uma_rodada(semente: int, n: int, modelo: dict[str, Any], *, contar: bool = False) -> dict[str, Any]:
    rodada, legenda = sortear(semente, n), f"Fornada {semente}-{n}: pão quente às sete."
    resultado: dict[str, Any] = {"n": n, "falhas": [asdict(f) for f in rodada.falhas]}
    for nome in ("painel", "robo"):
        relogio = _FakeClock()
        meta = MetaDeMentira(rodada, relogio)
        with tempfile.TemporaryDirectory(dir=modelo["pasta"].parent) as pasta:
            if nome == "painel":
                lado: Any = Painel(modelo, Path(pasta) / "p", rodada, meta, relogio, legenda)
            else:
                lado = RoboComum(meta, relogio, relogio() + 600 * rodada.agendado, legenda)
            resultado[nome] = viver(lado, meta, relogio, rodada)
            if contar:
                print(f"\n== {nome}", *meta.diario, sep="\n")
                if nome == "painel":
                    for a in lado.ler("SELECT quando, evento, status_novo, detalhe FROM auditoria_ordens WHERE ordem_id = ? ORDER BY id"):
                        print("  registro do painel:", *a.values())
                print("  contas:", ", ".join(c for c in CONTAS if resultado[nome][c]) or "nada")
    return resultado


_MODELO: dict[str, Any] = {}


def _preparar(raiz: str) -> None:
    _MODELO.update(Painel.modelo(Path(tempfile.mkdtemp(dir=raiz)) / "modelo"))


def _uma(pedido: tuple[int, int]) -> dict[str, Any]:
    return uma_rodada(*pedido, _MODELO)


def rodar(total: int, semente: int, processos: int = 1) -> list[dict[str, Any]]:
    pedidos = [(semente, n) for n in range(1, total + 1)]
    with tempfile.TemporaryDirectory(prefix="prova-caos-") as raiz:
        if processos == 1:
            _preparar(raiz)
            return [_uma(p) for p in pedidos]
        with multiprocessing.Pool(processos, _preparar, (raiz,)) as grupo:
            return list(grupo.imap(_uma, pedidos, chunksize=20))


def resumir(rodadas: list[dict[str, Any]]) -> dict[str, Any]:
    def somar(lado: str, parte: list[dict[str, Any]]) -> dict[str, int]:
        return {c: sum(r[lado][c] for r in parte) for c in CONTAS}

    grupos: dict[str, list[dict[str, Any]]] = {t: [] for t in NOMES}
    for r in rodadas:
        tipos = [f["tipo"] for f in r["falhas"]]
        grupos["duas" if len(tipos) > 1 else tipos[0] if tipos else "nenhuma"].append(r)
    return {
        "rodadas": len(rodadas),
        **{lado: somar(lado, rodadas) | {"fim": dict(Counter(r[lado]["fim"] for r in rodadas))} for lado in ("painel", "robo")},
        "duvidas": dict(Counter(r["painel"]["duvida"] for r in rodadas if "duvida" in r["painel"])),
        "duvidas_abertas": {r["n"]: r["painel"]["estado"] for r in rodadas if r["painel"].get("duvida") == "aberta"},
        "por_falha": {t: {"rodadas": len(g), "painel": somar("painel", g), "robo": somar("robo", g)} for t, g in grupos.items()},
        # Uma falha sorteada para depois do fim da rodada não acontece: aqui só as que aconteceram.
        "aconteceram": {lado: dict(Counter(t for r in rodadas for t in r[lado]["aconteceu"])) for lado in ("painel", "robo")},
        "erradas": {
            "painel": [r for r in rodadas if any(r["painel"][c] for c in VIOLACOES)],
            "robo": {c: [r["n"] for r in rodadas if r["robo"][c]] for c in CONTAS},
        },
    }


def tabela(r: dict[str, Any]) -> str:
    rotulos = {
        "duplicado": "saiu duas vezes", "ok_caido": "saiu com o ok já caído", "mentira": "disse uma coisa, e era outra",
        "orfa": "parada, sem aviso", "tarde": "saiu mais de 2 h depois, sem confirmar",
        "ok_no_caminho": "ok caiu com o pedido no caminho",
    }
    fins = {"sozinha": "saiu sozinha", "procurando": "confirmada perguntando à rede", "pessoa": "foi para uma pessoa decidir",
            "ok_caido": "parou porque o ok caiu", "andando": "ficou no ar"}
    linhas = [f"{r['rodadas']} rodadas, semente {r['semente']}, versão {r['versao']}", "", f"{'':42}{'painel':>9}{'robô':>9}"]
    linhas += [f"{rotulos[c]:42}{r['painel'][c]:9}{r['robo'][c]:9}" for c in rotulos]
    linhas += ["", "Como terminou"] + [
        f"{nome:42}{r['painel']['fim'].get(f, 0):9}{r['robo']['fim'].get(f, 0):9}" for f, nome in fins.items()
    ]
    d = r["duvidas"]
    linhas += ["", f"{'Dúvidas do painel, quando a resposta some':42}{sum(d.values()):9}"] + [
        f"{nome:42}{d.get(k, 0):9}" for k, nome in
        (("saiu", "  a rede respondeu: saiu"), ("nao_saiu", "  a rede respondeu: não saiu"), ("aberta", "  sem resposta, a pessoa olha"))
    ]
    linhas += ["", f"{'Duplicados por falha sorteada':42}{'painel':>9}{'robô':>9}{'rodadas':>9}"] + [
        f"{NOMES[t]:42}{g['painel']['duplicado']:9}{g['robo']['duplicado']:9}{g['rodadas']:9}" for t, g in r["por_falha"].items()
    ]
    return "\n".join(linhas)


def versao() -> str:
    git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True, cwd=Path(__file__).parent).stdout.strip()  # noqa: E731
    try:
        return f"{APP_VERSION} {git('rev-parse', '--short', 'HEAD')}{' com mudanças' if git('status', '--porcelain', '-uno') else ''}".strip()
    except OSError:
        return APP_VERSION


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m tests.prova_caos", description="Falhas sorteadas no envio, no painel e num robô comum.")
    p.add_argument("total", type=int, nargs="?", default=1000)
    p.add_argument("--semente", type=int, default=2026)
    p.add_argument("--rodada", type=int, help="roda só esta e conta o que houve")
    p.add_argument("--processos", type=int, default=min(4, multiprocessing.cpu_count()))
    p.add_argument("--json", type=Path, help="grava tudo neste arquivo")
    a = p.parse_args()
    if a.rodada:
        with tempfile.TemporaryDirectory(prefix="prova-caos-") as raiz:
            _preparar(raiz)
            r = uma_rodada(a.semente, a.rodada, _MODELO, contar=True)
        return int(any(r["painel"][c] for c in VIOLACOES))
    inicio = time.monotonic()
    r = {"versao": versao(), "semente": a.semente} | resumir(rodar(a.total, a.semente, max(1, a.processos)))
    r["segundos"] = round(time.monotonic() - inicio)
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps(r, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(tabela(r), f"\n{r['segundos']} segundos")
    if ruins := r["erradas"]["painel"]:
        print("Rodadas em que o painel errou:", *(x["n"] for x in ruins[:40]))
    return int(bool(ruins))


if __name__ == "__main__":
    raise SystemExit(main())
