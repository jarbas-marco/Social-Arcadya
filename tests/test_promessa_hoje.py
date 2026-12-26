"""A promessa: nada vai pro ar e nada gasta sem o ok de uma pessoa habilitada.

Nenhum teste fala com provedor real:
as publicações usam `FakePublicador`; os anúncios, os simuladores da Meta dos testes do projeto.

Já coberto por outros testes, e por isso não repetido aqui:
- mudança feita direto na Meta trava a ativação:
  test_anuncios_meta.py::test_ativacao_bloqueia_troca_ids_filhos_extras_verba_datas_e_falha_parcial
- resposta perdida em anúncio não recria nada:
  test_anuncios_meta.py::test_timeout_ambiguo_idempotencia_concorrencia_e_conciliacao
- resposta perdida em post vira "incerta" e é conciliada:
  test_publicacao.py::test_resposta_perdida_incerta_sem_reenvio_no_escuro_e_reconciliacao
- atraso maior que o limite e as três decisões possíveis:
  test_publicacao.py::test_atraso_maior_que_2h_aguarda_decisao_e_3_decisoes
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import multiprocessing
import os
import tempfile
import threading
import unittest
from pathlib import Path

from PIL import Image

from app import anuncios_meta as am
from app.auth import autenticar_usuario, criar_usuario
from app.conectores import registrar_conector
from app.config import gerar_segredos, load_config
from app.contas import ContaErro, marcar_conta_desconectada, vincular_conta_marca
from app.db import connect, init_db
from app.lotes import importar_lote, registrar_decisao
from app.marcas import criar_marca
from app.ordens import (
    OrdemValidacaoErro,
    agendar_perfis,
    criar_ordem_envio,
    executar_ordem,
    listar_agenda_usuario,
    processar_ordens,
)
from app.publicador import FakePublicador
from tests.test_anuncios_meta import FakeMetaAdsAPI
from tests.test_meta_ads_api_operacao import TOKEN_SINTETICO, ServidorMetaSintetico

SENHA = "Senha-De-Laboratorio-2026!"
CONTA_ADS = "act_9876543210"
INICIO, FIM = "2026-12-12T09:00:00-03:00", "2026-12-19T23:59:00-03:00"
HORA = 3600


class QuedaDoProcesso(BaseException):
    """Simula o processo morto: não é `Exception`, então nenhum tratamento de erro do sistema roda."""


class PublicadorQueCai(FakePublicador):
    """Derruba o processo antes ou depois de o provedor aceitar o post."""

    queda: str | None = None

    def criar_post(self, **dados):
        if self.queda == "antes":
            raise QuedaDoProcesso
        resposta = super().criar_post(**dados)
        if self.queda == "depois":
            raise QuedaDoProcesso
        return resposta


class MetaQueCai(FakeMetaAdsAPI):
    """Derruba o processo antes ou depois de a Meta aceitar uma etapa, ex.: ("criar_conjunto", "depois")."""

    def _etapa(self, nome, chamar):
        if self.st.get("queda") == (nome, "antes"):
            raise QuedaDoProcesso
        resposta = chamar()
        if self.st.get("queda") == (nome, "depois"):
            raise QuedaDoProcesso
        return resposta

    def criar_campanha(self, *a, **k):
        return self._etapa("criar_campanha", lambda: super(MetaQueCai, self).criar_campanha(*a, **k))

    def criar_conjunto(self, *a, **k):
        return self._etapa("criar_conjunto", lambda: super(MetaQueCai, self).criar_conjunto(*a, **k))

    def enviar_midia(self, *a, **k):
        return self._etapa("enviar_midia", lambda: super(MetaQueCai, self).enviar_midia(*a, **k))

    def criar_criativo(self, *a, **k):
        return self._etapa("criar_criativo", lambda: super(MetaQueCai, self).criar_criativo(*a, **k))

    def criar_anuncio(self, *a, **k):
        return self._etapa("criar_anuncio", lambda: super(MetaQueCai, self).criar_anuncio(*a, **k))

    def definir_status(self, tipo, obj_id, status):
        return self._etapa(
            f"{status}:{tipo}", lambda: super(MetaQueCai, self).definir_status(tipo, obj_id, status)
        )


def _png(cor: str) -> bytes:
    saida = io.BytesIO()
    Image.new("RGB", (320, 400), cor).save(saida, "PNG")
    return saida.getvalue()


class Laboratorio(unittest.TestCase):
    """Marcas, pessoas e contas inventadas, em pasta temporária."""

    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.base = Path(pasta.name)
        self.ambiente = {
            "SOCIAL_PUBLIC_URL": "http://127.0.0.1:3147",
            "SOCIAL_ALLOW_HTTP_LOOPBACK": "1",
            "SOCIAL_INSECURE_TEST_COOKIES": "1",
            "SOCIAL_CONFIG_DIR": str(self.base / "config"),
            "SOCIAL_STATE_DIR": str(self.base / "state"),
            "SOCIAL_POSTIZ_URL": "http://127.0.0.1:19999",
        }
        self.cfg = load_config(self.ambiente)
        gerar_segredos(self.cfg.config_dir)
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        self.agora = dt.datetime(2026, 12, 10, 12, tzinfo=dt.timezone.utc).timestamp()

        self.dona = criar_marca(self.cfg.db_path, slug="grupo-aurora", nome="Grupo Aurora")
        for slug, nome in (("padaria-aurora", "Padaria Aurora"), ("livraria-farol", "Livraria Farol")):
            criar_marca(self.cfg.db_path, slug=slug, nome=nome)
        todas = ["grupo-aurora", "padaria-aurora", "livraria-farol"]
        self.bruna = self._pessoa("bruna", "aprovador", todas)
        self.caio = self._pessoa("caio", "aprovador", todas)
        self.dora = self._pessoa("dora", "editor", ["padaria-aurora"])
        self.escrever_alcadas(["bruna", "caio"])

    def relogio(self) -> float:
        return self.agora

    def hora(self, horas: float) -> str:
        return dt.datetime.fromtimestamp(self.agora + horas * HORA, dt.timezone.utc).isoformat()

    def _pessoa(self, username: str, papel: str, marcas: list[str]):
        criar_usuario(
            self.cfg.db_path, username=username, nome=username.title(), senha=SENHA, papel=papel, marcas_slugs=marcas
        )
        return autenticar_usuario(self.cfg, username=username, senha=SENHA, ip="127.0.0.1", clock=self.relogio)[1]

    def escrever_alcadas(self, verba: list[str]) -> None:
        arquivo = self.cfg.config_dir / "alcadas-meta-ads.json"
        arquivo.write_text(json.dumps({
            "versao": 1, "contas": [CONTA_ADS], "administrar_conta": ["bruna"],
            "consultar_cobranca": [], "autorizar_verba": verba,
        }))
        arquivo.chmod(0o600)

    def banco(self, sql: str, *valores):
        with connect(self.cfg.db_path) as conn:
            return [dict(linha) for linha in conn.execute(sql, valores).fetchall()]

    def ao_mesmo_tempo(self, *acoes):
        """Dispara as ações juntas; devolve o que cada uma retornou ou o erro que levantou."""
        largada, saidas = threading.Barrier(len(acoes)), [None] * len(acoes)

        def correr(i, acao):
            largada.wait()
            try:
                saidas[i] = acao()
            except Exception as erro:  # noqa: BLE001 - o erro é o resultado observado
                saidas[i] = erro

        linhas = [threading.Thread(target=correr, args=par) for par in enumerate(acoes)]
        for linha in linhas:
            linha.start()
        for linha in linhas:
            linha.join(30)
            self.assertFalse(linha.is_alive(), "Uma das confirmações simultâneas travou.")
        return saidas


class LaboratorioPosts(Laboratorio):
    def setUp(self):
        super().setUp()
        self.pub = PublicadorQueCai(public_url="http://127.0.0.1:3147")
        # "direta": Instagram pelo conector próprio. "via postiz": pelo agendador externo.
        self.contas = {
            "direta": self._conta("meta-ig:178410000000001", "instagram-unified", "@padaria.aurora"),
            "via postiz": self._conta("pz-aurora", "instagram-standalone", "@aurora.cafe"),
        }

    def _conta(self, id_externo: str, provedor: str, nome: str) -> dict:
        self.pub.adicionar_conta(id_externo, provedor, nome)
        return vincular_conta_marca(
            self.cfg, self.bruna, marca_slug="padaria-aurora", rede_ou_provedor=provedor,
            postiz_id=id_externo, nome=nome,
        )

    def lote(self, codigo: str, *, legenda="Pão quente às 7h: https://aurora.example/pao", cor="#884422",
             quando: str | None = None) -> dict:
        pasta = Path(tempfile.mkdtemp(dir=self.base))
        dados = _png(cor)
        (pasta / "foto.png").write_bytes(dados)
        (pasta / "manifesto-tecnico.json").write_text(json.dumps({
            "marca": "padaria-aurora", "codigo": codigo, "nome": codigo,
            "pecas": [{
                "codigo": "P01", "ordem": 1, "titulo": "Fornada", "formato": "imagem", "redes": ["Instagram"],
                "legendas": {"Instagram": legenda}, "texto_alternativo": "Pão na bancada", "agendado_para": quando,
                "arquivos": [{"arquivo": "foto.png", "sha256": hashlib.sha256(dados).hexdigest(),
                              "mime_type": "image/png", "width": 320, "height": 400}],
            }],
        }))
        lote = importar_lote(self.cfg, pasta, marca_slug="padaria-aurora")
        lote["peca_id"] = self.banco("SELECT id FROM lote_pecas WHERE revisao_id = ?", lote["revisao_id"])[0]["id"]
        return lote

    def decidir(self, lote: dict, acao: str = "aprovar_e_publicar", quem=None) -> None:
        registrar_decisao(
            self.cfg, sessao=quem or self.bruna, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            acao=acao, comentario="Conferido no laboratório",
        )

    def ordem(self, lote: dict, *, quando: str | None = None, conta="direta", quem=None, **opcoes) -> dict:
        return criar_ordem_envio(
            self.cfg, quem or self.bruna, lote_id=lote["lote_id"], revisao_id=lote["revisao_id"],
            peca_id=lote["peca_id"], conta_id=self.contas[conta]["id"], agendado_para=quando,
            clock=self.relogio, **opcoes,
        )["ordem"]

    def pela_agenda(self, lote: dict, **opcoes) -> dict:
        """O caminho da tela Agenda: a ordem espera aqui dentro até a hora."""
        return self.ordem(lote, rede_agenda="instagram", modo_agenda="automatico", **opcoes)

    def ciclo(self) -> None:
        """Uma volta do trabalhador que publica."""
        processar_ordens(self.cfg, self.pub, clock=self.relogio, coletar_metricas=False)

    def ciclo_que_cai(self, momento: str) -> None:
        self.pub.queda = momento
        with self.assertRaises(QuedaDoProcesso):
            self.ciclo()
        self.pub.queda = None

    def status(self, ordem: dict) -> str:
        return self.banco("SELECT status FROM ordens_envio WHERE id = ?", ordem["id"])[0]["status"]

    def envios(self) -> int:
        return sum(1 for nome, _ in self.pub.chamadas if nome == "criar_post")

    def avisos(self) -> list[int]:
        """Ordens que a Agenda destaca para a pessoa resolver."""
        return [o["id"] for o in listar_agenda_usuario(self.cfg, self.bruna)["atrasadas"]]


class LaboratorioAnuncios(Laboratorio):
    token = "token-inventado-de-escrita-0001"

    def setUp(self):
        super().setUp()
        self.meta = {
            "seq": 0, "chamadas": [], "falhas": {}, "campanhas": {}, "conjuntos": {}, "criativos": {},
            "anuncios": {}, "extras_membros": {}, "insights_por_campanha": {},
        }
        registrar_conector(
            self.cfg, marca_id=self.dona["id"], provedor="meta_ads", nome="Leitura", modo_auth="token_sistema",
            identificador_externo=CONTA_ADS, segredo_payload={"access_token": "token-inventado-de-leitura-01"},
            username="bruna", clock=self.relogio,
        )
        am.salvar_credencial_escrita_meta(
            self.cfg, self.bruna, marca_dona_slug="grupo-aurora", conta_id=CONTA_ADS,
            access_token=self.token, nome="Escrita", clock=self.relogio,
        )
        am.testar_credencial_escrita_meta(
            self.cfg, self.bruna, marca_dona_slug="grupo-aurora", conta_id=CONTA_ADS,
            api_factory=self.api, clock=self.relogio,
        )
        self.pagina = self.vincular_pagina("100200300400500")

    def api(self, token, conta_id, transport=None):
        return MetaQueCai(token, conta_id, transport=transport, estado_compartilhado=self.meta)

    def vincular_pagina(self, pagina_id: str) -> dict:
        return am.vincular_pagina_produto(
            self.cfg, self.bruna, marca_dona_slug="grupo-aurora", conta_id=CONTA_ADS,
            marca_produto_slug="padaria-aurora", pagina_id=pagina_id, api_factory=self.api, clock=self.relogio,
        )

    def variante(self, cor="#884422", mensagem="Encomende o seu bolo.") -> dict:
        midia = am.registrar_midia_anuncio(
            self.cfg, self.bruna, marca_slug="padaria-aurora", nome_arquivo="bolo.png", data=_png(cor),
            clock=self.relogio,
        )
        return {"nome": "Bolo", "mensagem": mensagem, "titulo": "Bolo da casa", "cta": "LEARN_MORE",
                "midia_id": midia["id"]}

    def rascunho(self, nome="Bolos de dezembro") -> dict:
        return am.criar_rascunho_campanha(
            self.cfg, self.dora, marca_slug="padaria-aurora", nome=nome, objetivo="trafego",
            url_destino="https://aurora.example/bolos", orcamento_centavos=20000, inicio=INICIO, fim=FIM,
            pagina_vinculo_id=self.pagina["id"], variantes=[self.variante()], clock=self.relogio,
        )

    def aprovar(self, campanha: dict, acao: str, quem=None) -> int:
        return am.aprovar_operacao_campanha(
            self.cfg, quem or self.bruna, campanha_id=campanha["campanha_id"], revisao_id=campanha["revisao_id"],
            fingerprint_sha256=campanha["fingerprint_sha256"], acao=acao, marca_slug="padaria-aurora",
            conta_id=CONTA_ADS, orcamento_centavos=20000, inicio_iso=INICIO, fim_iso=FIM, variantes_count=1,
            confirmar_explicitamente=True, clock=self.relogio,
        )["aprovacao_id"]

    def executar(self, funcao, campanha: dict, aprovacao: int | None, quem=None, **extra) -> dict:
        extra = extra or {"api_factory": self.api}
        return funcao(
            self.cfg, quem or self.bruna, campanha_id=campanha["campanha_id"], revisao_id=campanha["revisao_id"],
            fingerprint_sha256=campanha["fingerprint_sha256"], aprovacao_id=aprovacao, clock=self.relogio, **extra,
        )

    def publicar(self, campanha, aprovacao=None, quem=None, **extra):
        return self.executar(am.publicar_campanha_pausada, campanha, aprovacao, quem, **extra)

    def ativar(self, campanha, aprovacao=None, quem=None):
        return self.executar(am.ativar_campanha, campanha, aprovacao, quem)

    def pausada(self) -> dict:
        campanha = self.rascunho()
        self.publicar(campanha, self.aprovar(campanha, "publicar_pausada"))
        return campanha

    def cair_em(self, etapa: tuple[str, str], acao) -> None:
        self.meta["queda"] = etapa
        with self.assertRaises(QuedaDoProcesso):
            acao()
        self.meta["queda"] = None

    def local(self, campanha: dict) -> dict:
        return self.banco("SELECT * FROM anuncios_campanhas WHERE id = ?", campanha["campanha_id"])[0]

    def na_meta(self) -> dict[str, list[str]]:
        return {t: [o["status"] for o in self.meta[t].values()] for t in ("campanhas", "conjuntos", "anuncios")}

    def chamadas(self, prefixo: str) -> int:
        return sum(1 for c in self.meta["chamadas"] if c[0].startswith(prefixo))


class PostMudouDepoisDoOk(LaboratorioPosts):
    def test_controle_sem_mudanca_o_post_aprovado_sai_uma_vez(self):
        """Sem este controle, os bloqueios abaixo poderiam passar por outro motivo."""
        for conta in self.contas:
            with self.subTest(conta=conta):
                antes = self.envios()
                lote = self.lote(f"lote-{conta.split()[0]}", quando=self.hora(1))
                self.decidir(lote)
                self.pela_agenda(lote, conta=conta, quando=self.hora(1))
                self.ciclo()
                self.assertEqual(self.envios(), antes, "Saiu antes da hora.")
                self.agora += HORA + 60
                self.ciclo()
                self.ciclo()
                self.assertEqual(self.envios(), antes + 1)

    def test_legenda_link_midia_ou_data_nova_derruba_o_ok(self):
        mudancas = {
            "legenda": {"legenda": "Hoje não tem pão: https://aurora.example/pao"},
            "link": {"legenda": "Pão quente às 7h: https://aurora.example/outra-pagina"},
            "midia": {"cor": "#113355"},
            "data": {"quando": self.hora(5)},
        }
        for conta in self.contas:
            for campo, mudanca in mudancas.items():
                with self.subTest(conta=conta, campo=campo):
                    codigo = f"lote-{conta.split()[0]}-{campo}"
                    original = {"quando": self.hora(1)}
                    lote = self.lote(codigo, **original)
                    self.decidir(lote)
                    ordem = self.pela_agenda(lote, conta=conta, quando=self.hora(1))
                    self.lote(codigo, **{**original, **mudanca})
                    self.agora += HORA + 60
                    self.ciclo()
                    self.assertEqual(self.status(ordem), "bloqueada", f"Mudar {campo} deveria derrubar o ok.")
        self.assertEqual(self.envios(), 0, "Nada poderia ter saído depois da mudança.")

    def test_na_conta_direta_o_agendado_tambem_espera_e_confere_o_ok_na_hora(self):
        """A ordem espera na nossa fila e as conferências são refeitas no horário."""
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, quando=self.hora(2))
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("intencao", 0))
        self.lote("fornada", legenda="Mudou")
        self.agora += 2 * HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))

    def test_pedido_de_ajuste_derruba_o_ok(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.pela_agenda(lote, quando=self.hora(1))
        self.decidir(lote, "pedir_ajuste", quem=self.caio)
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))

    def test_arquivo_trocado_no_disco_nao_sai(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote)
        arquivo = json.loads(self.banco("SELECT arquivos_json FROM lote_pecas WHERE id = ?", lote["peca_id"])[0]
                             ["arquivos_json"])[0]
        caminho = self.cfg.media_dir / arquivo["storage_relpath"]
        caminho.chmod(0o600)
        caminho.write_bytes(_png("#000000"))
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))

    def test_conta_trocada_nao_herda_o_ok(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.pela_agenda(lote, quando=self.hora(1))
        marcar_conta_desconectada(self.cfg.db_path, self.contas["direta"]["id"])
        self._conta("meta-ig:178410000000002", "instagram-unified", "@aurora.nova")
        with self.assertRaises(ContaErro, msg="A conta de uma marca não pode passar para outra."):
            vincular_conta_marca(
                self.cfg, self.bruna, marca_slug="livraria-farol", rede_ou_provedor="instagram-unified",
                postiz_id="meta-ig:178410000000001", nome="@livraria.farol",
            )
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("bloqueada", 0))


class AnuncioMudouDepoisDoOk(LaboratorioAnuncios):
    def _editar(self, campanha, **mudanca):
        return am.editar_campanha_criar_revisao(
            self.cfg, self.dora, campanha_id=campanha["campanha_id"], clock=self.relogio, **mudanca
        )

    def test_editar_o_rascunho_derruba_o_ok_de_levar_para_a_meta(self):
        mudancas = {
            "legenda": lambda: {"variantes": [self.variante(mensagem="Outra legenda.")]},
            "midia": lambda: {"variantes": [self.variante(cor="#113355")]},
            "link": lambda: {"url_destino": "https://aurora.example/outra-pagina"},
            "publico": lambda: {"idade_min": 40},
            "verba": lambda: {"orcamento_centavos": 90000},
            "data": lambda: {"fim": "2026-12-30T23:59:00-03:00"},
        }
        for campo, mudanca in mudancas.items():
            with self.subTest(campo=campo):
                antiga = self.rascunho(campo)
                ok = self.aprovar(antiga, "publicar_pausada")
                nova = self._editar(antiga, **mudanca())
                self.assertNotEqual(nova["revisao_id"], antiga["revisao_id"])
                for revisao in (antiga, nova):
                    with self.assertRaises(am.AnuncioConflitoErro, msg=f"Mudar {campo} deveria derrubar o ok."):
                        self.publicar(revisao, ok)
        self.assertEqual(self.chamadas("criar_"), 0)

    def test_ajustar_a_campanha_pausada_derruba_o_ok_de_gastar(self):
        for campo, mudanca in {
            "verba": {"orcamento_centavos": 90000},
            "data": {"fim": "2026-12-30T23:59:00-03:00"},
            "publico": {"paises": ["PT"]},
        }.items():
            with self.subTest(campo=campo):
                antiga = self.pausada()
                ok = self.aprovar(antiga, "ativar")
                nova = self._editar(antiga, **mudanca)
                for revisao in (antiga, nova):
                    with self.assertRaises(am.AnuncioConflitoErro, msg=f"Mudar {campo} deveria derrubar o ok."):
                        self.ativar(revisao, ok)
        self.assertEqual(self.chamadas("definir_status"), 0)

    def test_conta_desligada_da_marca_derruba_o_ok(self):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar")
        am.desvincular_pagina_produto(
            self.cfg, self.bruna, marca_dona_slug="grupo-aurora", vinculo_id=self.pagina["id"], clock=self.relogio
        )
        with self.assertRaises((am.AnuncioMetaErro, am.AnuncioAcessoNegadoErro)):
            self.ativar(campanha, ok)
        self.assertEqual(self.chamadas("definir_status"), 0)


class DoisAprovadoresAoMesmoTempo(LaboratorioPosts):
    def test_duas_confirmacoes_do_mesmo_post_geram_um_envio(self):
        for conta in self.contas:
            with self.subTest(conta=conta):
                antes = self.envios()
                lote = self.lote(f"lote-{conta.split()[0]}")
                self.decidir(lote)
                a, b = self.ao_mesmo_tempo(
                    lambda: self.ordem(lote, conta=conta, quem=self.bruna),
                    lambda: self.ordem(lote, conta=conta, quem=self.caio),
                )
                self.assertEqual(a["id"], b["id"], "As duas confirmações deveriam cair na mesma ordem.")
                self.ao_mesmo_tempo(*[lambda: executar_ordem(self.cfg, a["id"], self.pub, clock=self.relogio)] * 2)
                self.assertEqual(self.envios() - antes, 1)


class DoisAprovadoresDeAnuncio(LaboratorioAnuncios):
    def test_duas_confirmacoes_geram_uma_campanha_e_uma_ativacao(self):
        campanha = self.rascunho()
        for acao, executar in (("publicar_pausada", self.publicar), ("ativar", self.ativar)):
            oks = self.ao_mesmo_tempo(
                lambda: self.aprovar(campanha, acao, self.bruna), lambda: self.aprovar(campanha, acao, self.caio)
            )
            self.assertEqual(oks[0], oks[1], "O segundo ok deveria reaproveitar o primeiro.")
            saidas = self.ao_mesmo_tempo(
                lambda: executar(campanha, oks[0], self.bruna), lambda: executar(campanha, oks[0], self.caio)
            )
            recusas = [s for s in saidas if isinstance(s, am.AnuncioConflitoErro)]
            self.assertEqual(len(recusas), 1, f"Só uma das duas deveria valer em '{acao}': {saidas}")
        self.assertEqual(self.na_meta(), {t: ["ACTIVE"] for t in ("campanhas", "conjuntos", "anuncios")})
        self.assertEqual(self.chamadas("definir_status"), 3)


class HorarioVencido(LaboratorioPosts):
    def test_telas_de_agendar_recusam_horario_no_passado(self):
        lote = self.lote("fornada")
        self.decidir(lote)
        base = {"lote_id": lote["lote_id"], "revisao_id": lote["revisao_id"], "peca_id": lote["peca_id"]}
        tentativas = {
            "Agenda": lambda: self.pela_agenda(lote, quando=self.hora(-1)),
            "Salvar agendamento": lambda: self.ordem(lote, quando=self.hora(-1), exigir_horario_futuro=True),
            "Vários perfis": lambda: agendar_perfis(
                self.cfg, self.bruna, conta_ids=[c["id"] for c in self.contas.values()], rede="instagram",
                modo="automatico", agendado_para=self.hora(-1), opcoes={}, clock=self.relogio, **base,
            ),
        }
        for tela, tentar in tentativas.items():
            with self.subTest(tela=tela), self.assertRaises(OrdemValidacaoErro):
                tentar()
        self.ciclo()
        self.assertEqual(self.envios(), 0)

    def test_maquina_desligada_alem_do_limite_espera_a_pessoa(self):
        for conta in self.contas:
            with self.subTest(conta=conta):
                lote = self.lote(f"lote-{conta.split()[0]}")
                self.decidir(lote)
                ordem = self.pela_agenda(lote, conta=conta, quando=self.hora(1))
                self.agora += HORA + self.cfg.ordem_atraso_limite_segundos + 60
                self.ciclo()
                self.assertEqual((self.status(ordem), self.envios()), ("atrasado_decisao", 0))
                self.assertIn(ordem["id"], self.avisos())


class AnuncioNascePausado(LaboratorioAnuncios):
    token = TOKEN_SINTETICO

    def test_cliente_real_da_meta_cria_tudo_pausado_com_teto_e_fim(self):
        """Usa o cliente de produção; só o transporte HTTP é simulado."""
        servidor = ServidorMetaSintetico(conta_num=CONTA_ADS.removeprefix("act_"))
        campanha = self.rascunho()
        try:
            self.publicar(campanha, self.aprovar(campanha, "publicar_pausada"), transport=servidor)
        except am.AnuncioIncertoErro:
            pass  # A releitura do simulador é parcial; o que importa aqui é o que foi enviado.
        criados = {}
        for chamada in servidor.chamadas:
            tipo = chamada["path"].rsplit("/", 1)[-1]
            corpo = chamada["json"] or {}
            if chamada["method"] == "POST" and tipo in ("campaigns", "adsets", "ads"):
                if corpo.get("execution_options") != ["validate_only"]:
                    criados.setdefault(tipo, []).append(corpo)
        self.assertEqual({t: len(c) for t, c in criados.items()}, {"campaigns": 1, "adsets": 1, "ads": 1})
        for tipo, corpos in criados.items():
            self.assertEqual(corpos[0]["status"], "PAUSED", tipo)
            self.assertNotIn("daily_budget", corpos[0], tipo)
        conjunto = criados["adsets"][0]
        self.assertEqual(conjunto["lifetime_budget"], 20000)
        self.assertEqual(dt.datetime.fromisoformat(conjunto["end_time"]), dt.datetime.fromisoformat(FIM))
        estados = [o["status"] for t in (servidor.campanhas, servidor.conjuntos, servidor.anuncios) for o in t.values()]
        self.assertEqual(estados, ["PAUSED"] * 3)


def _publicar_e_morrer(ambiente: dict, ordem_id: int, contas: dict, momento: str, marcador: str, agora: float):
    """Roda em outro processo e morre de verdade, sem limpeza, no ponto pedido."""

    class Mortal(FakePublicador):
        def criar_post(self, **dados):
            if momento == "antes":
                os._exit(9)
            super().criar_post(**dados)
            Path(marcador).write_text("aceito")
            os._exit(9)

    publicador = Mortal(public_url="http://127.0.0.1:3147")
    publicador.contas = contas
    executar_ordem(load_config(ambiente), ordem_id, publicador, clock=lambda: agora)


class QuedaNaoDuplicaPost(LaboratorioPosts):
    """Depois da queda, nenhum reenvio cego. O aviso à pessoa está em test_correcoes.py."""

    def test_queda_simulada_nao_reenvia(self):
        for conta in self.contas:
            for momento, aceitos in (("antes", 0), ("depois", 1)):
                with self.subTest(conta=conta, momento=momento):
                    posts = len(self.pub.posts)
                    lote = self.lote(f"lote-{conta.split()[0]}-{momento}")
                    self.decidir(lote)
                    ordem = self.ordem(lote, conta=conta)
                    self.ciclo_que_cai(momento)
                    self.assertEqual(self.status(ordem), "reservada")
                    for _ in range(3):
                        self.agora += 3 * HORA
                        self.ciclo()
                    self.assertEqual(len(self.pub.posts) - posts, aceitos, "O ciclo seguinte reenviou às cegas.")

    def test_processo_morto_de_verdade_nao_reenvia(self):
        for momento in ("antes", "depois"):
            with self.subTest(momento=momento):
                lote = self.lote(f"lote-{momento}")
                self.decidir(lote)
                ordem = self.ordem(lote)
                marcador = self.base / f"aceito-{momento}"
                filho = multiprocessing.get_context("spawn").Process(
                    target=_publicar_e_morrer,
                    args=(self.ambiente, ordem["id"], self.pub.contas, momento, str(marcador), self.agora),
                )
                filho.start()
                filho.join(60)
                self.assertEqual(filho.exitcode, 9, "O processo filho deveria ter morrido no envio.")
                self.assertEqual(marcador.exists(), momento == "depois")
                self.agora += 3 * HORA
                self.ciclo()
                self.assertEqual(self.envios(), 0, "O ciclo seguinte reenviou às cegas.")


class QuedaNaMetaNaoGastaNemDuplica(LaboratorioAnuncios):
    """Depois da queda, nada gasta nem se repete. O aviso à pessoa está em test_correcoes.py."""

    def test_queda_em_qualquer_etapa_da_criacao_deixa_tudo_pausado_e_nao_repete(self):
        etapas = ("criar_campanha", "criar_conjunto", "enviar_midia", "criar_criativo", "criar_anuncio")
        for etapa in etapas:
            for momento in ("antes", "depois"):
                with self.subTest(etapa=etapa, momento=momento):
                    for tipo in ("campanhas", "conjuntos", "anuncios"):
                        self.meta[tipo].clear()
                    campanha = self.rascunho(f"{etapa} {momento}")
                    ok = self.aprovar(campanha, "publicar_pausada")
                    self.cair_em((etapa, momento), lambda: self.publicar(campanha, ok))
                    depois_da_queda = self.na_meta()
                    self.agora += HORA
                    with self.assertRaises(am.AnuncioConflitoErro, msg="Repetir deveria ser recusado."):
                        self.publicar(campanha, ok)
                    self.assertEqual(self.na_meta(), depois_da_queda, "A repetição criou algo a mais.")
                    self.assertLessEqual({s for lista in depois_da_queda.values() for s in lista}, {"PAUSED"})

    def test_queda_antes_de_ligar_a_campanha_nao_gasta_e_nao_repete(self):
        for etapa in (("ACTIVE:anuncio", "antes"), ("ACTIVE:anuncio", "depois"), ("ACTIVE:conjunto", "antes"),
                      ("ACTIVE:conjunto", "depois"), ("ACTIVE:campanha", "antes")):
            with self.subTest(etapa=etapa):
                self.meta["campanhas"].clear()
                campanha = self.pausada()
                ok = self.aprovar(campanha, "ativar")
                self.cair_em(etapa, lambda: self.ativar(campanha, ok))
                with self.assertRaises(am.AnuncioConflitoErro, msg="Repetir deveria ser recusado."):
                    self.ativar(campanha, ok)
                self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"], "Com a campanha pausada, nada gasta.")

    def test_queda_depois_de_ligar_ainda_deixa_a_pessoa_pausar(self):
        """A campanha tinha ok, teto e prazo. O registro fica para trás, mas o botão Pausar segue valendo."""
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar")
        self.cair_em(("ACTIVE:campanha", "depois"), lambda: self.ativar(campanha, ok))
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"])
        self.assertEqual(self.local(campanha)["status"], "ativando")
        with self.assertRaises(am.AnuncioConflitoErro):
            self.ativar(campanha, ok)
        detalhe = am.obter_detalhe_campanha(
            self.cfg, self.bruna, campanha_id=campanha["campanha_id"], clock=self.relogio
        )
        self.assertTrue(detalhe["pode_pausar"])
        am.pausar_campanha(
            self.cfg, self.bruna, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio
        )
        self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])


if __name__ == "__main__":
    unittest.main()
