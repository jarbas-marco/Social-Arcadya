"""Ok de anúncio que caiu não volta, e conferir nunca vira aprovação. Vale igual para Meta, Google e TikTok."""
from __future__ import annotations

import unittest

from app import anuncios_canais as ac
from app import anuncios_meta as am
from app.ads_alcada import conta_habilitada
from app.autorizacao import recolher_oks_de_anuncio
from app.db import connect
from app.pendencias import listar_pendencias
from app.web import create_app
from tests import test_ads_canais_contencao as canais
from tests import test_promessa_hoje as lab
from tests.test_correcoes import _MudaPessoas
from tests.test_link_revisao import ORIGEM

CLOCK_BASE = canais.CLOCK_BASE
REDES = ("google_ads", "tiktok_ads")
LIGADA = {"google_ads": "ENABLED", "tiktok_ads": "ENABLE"}


class NoPainel(lab.LaboratorioAnuncios, _MudaPessoas):
    """O administrador tira e devolve pela tela, sem o trabalhador rodar no meio."""

    def setUp(self):
        super().setUp()
        self.app = create_app(self.cfg, clock=self.relogio, publicador=lab.FakePublicador(), meta_ads_api_factory=self.api)
        self.token, sessao = lab.autenticar_usuario(
            self.cfg, username="bruna", senha=lab.SENHA, ip="127.0.0.1", clock=self.relogio
        )
        self.csrf = sessao.csrf_token

    def enviar(self, url, **dados):
        r = self.app.test_client(use_cookies=False).post(
            url, base_url=ORIGEM, data={"csrf_token": self.csrf, **dados},
            headers={"Cookie": f"{self.cfg.cookie_name}={self.token}", "Origin": ORIGEM},
        )
        self.assertEqual(r.status_code, 303, r.get_data(as_text=True)[-600:])

    def verba(self, *pessoas, conta=lab.CONTA_ADS):
        self.enviar("/anuncios/verba", contas=conta, libera_verba=list(pessoas), cuida_da_conta=["bruna"], senha=lab.SENHA)

    def _nao_volta(self, tirar, devolver):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar", quem=self.caio)
        tirar()
        devolver()
        self.assertTrue(conta_habilitada(self.cfg.config_dir, lab.CONTA_ADS))
        with self.assertRaises(am.AnuncioConflitoErro):
            self.ativar(campanha, ok)
        self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])
        self.ativar(campanha, self.aprovar(campanha, "ativar"))
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"], "Um ok novo vale normalmente.")

    def test_conta_de_anuncios_retirada_e_devolvida(self):
        self._nao_volta(lambda: self.verba("bruna", "caio", conta="act_11112222"), lambda: self.verba("bruna", "caio"))

    def test_quem_libera_verba_retirado_e_devolvido(self):
        self._nao_volta(lambda: self.verba("bruna"), lambda: self.verba("bruna", "caio"))

    def test_pessoa_desativada_e_reativada(self):
        def mudar(ativo):
            self.enviar(f"/sistema/usuarios/{self.caio.usuario_id}/atualizar", papel="aprovador", ativo=ativo,
                        marcas=["grupo-aurora", "padaria-aurora", "livraria-farol"])

        self._nao_volta(lambda: mudar("0"), lambda: mudar("1"))

    def test_marca_desligada_e_religada(self):
        self._nao_volta(*(lambda v=v: self.enviar("/sistema/marcas/padaria-aurora/atualizar", ativa=v) for v in "01"))

    def test_editor_nao_confere_nem_leitor_atualiza_numeros(self):
        campanha = self.pausada()
        self._gravar("UPDATE anuncios_campanhas SET status = 'pendente_conciliacao'")
        antes = len(self.meta["chamadas"])
        with self.assertRaises(am.AnuncioAcessoNegadoErro):
            am.inspecionar_campanha(self.cfg, self.dora, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio)
        self._gravar("UPDATE usuarios SET papel = 'leitura' WHERE username = 'dora'")
        leitora = lab.autenticar_usuario(self.cfg, username="dora", senha=lab.SENHA, ip="127.0.0.1", clock=self.relogio)[1]
        with self.assertRaises(am.AnuncioAcessoNegadoErro):
            am.consultar_insights_campanha(
                self.cfg, leitora, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio)
        self.assertEqual(len(self.meta["chamadas"]), antes, "Nada pode ter sido perguntado à Meta.")
        self.assertEqual(self.local(campanha)["status"], "pendente_conciliacao")


    def test_imagem_sem_direito_de_uso_segura_o_anuncio(self):
        campanha = self.pausada()
        self._gravar(
            "INSERT INTO ativos_midia (marca_id, sha256, nome_arquivo, rel_path, ext, mime_type, criado_em, atualizado_em)"
            " SELECT marca_id, sha256, 'cesta.png', 'x', '.png', 'image/png', '', '' FROM anuncios_midias LIMIT 1")
        ok = self.aprovar(campanha, "ativar")
        self._gravar("UPDATE ativos_midia SET status_direitos = 'restrito'")
        with self.assertRaisesRegex(am.AnuncioConflitoErro, "cesta.png"):
            self.ativar(campanha, ok)
        recolher_oks_de_anuncio(self.cfg, clock=self.relogio)
        with self.assertRaisesRegex(am.AnuncioMetaErro, "cesta.png"):
            self.aprovar(campanha, "ativar")
        self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])
        self._gravar("UPDATE ativos_midia SET status_direitos = 'liberado'")
        with self.assertRaises(am.AnuncioConflitoErro):
            self.ativar(campanha, ok)
        self.ativar(campanha, self.aprovar(campanha, "ativar"))
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"], "Um ok novo vale normalmente.")


class PostTambem(lab.LaboratorioPosts, _MudaPessoas):
    def test_quem_autorizou_o_post_sai_e_volta_entre_dois_ciclos(self):
        """A mesma regra dos anúncios: o painel recolhe na hora, sem esperar o trabalhador."""
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote, quando=self.hora(2), quem=self.caio)
        app = create_app(self.cfg, clock=self.relogio, publicador=self.pub)
        token, sessao = lab.autenticar_usuario(self.cfg, username="bruna", senha=lab.SENHA, ip="127.0.0.1", clock=self.relogio)
        for ativo in "01":
            r = app.test_client(use_cookies=False).post(
                f"/sistema/usuarios/{self.caio.usuario_id}/atualizar", base_url=ORIGEM,
                data={"csrf_token": sessao.csrf_token, "papel": "aprovador", "ativo": ativo, "marcas": ["padaria-aurora"]},
                headers={"Cookie": f"{self.cfg.cookie_name}={token}", "Origin": ORIGEM},
            )
            self.assertEqual(r.status_code, 303)
        self.agora += 2 * lab.HORA + 60
        self.ciclo()
        self.assertEqual((self.status(ordem), self.envios()), ("atrasado_decisao", 0))


class GoogleETikTok(unittest.TestCase):
    def setUp(self):
        self.c = canais.TestAdsCanaisContencao("_conectar")
        self.c.setUp()
        self.addCleanup(self.c.tearDown)
        self.cfg, self.st = self.c.cfg, self.c.st_fake
        for rede in REDES:
            self.c._conectar(rede)
        self.helena = self.c._sessao("helena", "SenhaHelenaSegura!2026")
        self.editor = self.c._sessao("editor_alfa", "SenhaEditorSegura!2026")

    def linha(self, info):
        with connect(self.cfg.db_path) as conn:
            return dict(conn.execute("SELECT * FROM ads_canais_campanhas WHERE id = ?", (info["campanha_id"],)).fetchone())

    def gravar(self, sql, *valores):
        with connect(self.cfg.db_path) as conn:
            conn.execute(sql, valores)

    def conferir(self, rede, info, quem=None):
        return ac.inspecionar_campanha_canal(
            self.cfg, quem or self.helena, canal=rede, campanha_id=info["campanha_id"],
            operacao_factory=self.c._factory(rede), clock=lambda: CLOCK_BASE)

    def ativar(self, rede, info):
        return ac.ativar_campanha_canal(
            self.cfg, self.helena, canal=rede, campanha_id=info["campanha_id"], revisao_id=info["revisao_id"],
            fingerprint_sha256=info["fingerprint_sha256"], aprovacao_id=info["aprovacao_ativar_id"],
            operacao_factory=self.c._factory(rede), clock=lambda: CLOCK_BASE)

    def alcada(self, *, verba=("helena",), conta=True):
        def bloco(numero):
            return {"contas": [numero] if conta else [], "administrar_conta": ["admin_tec"], "autorizar_verba": list(verba)}

        self.c._gravar_alcadas({"versao": 1, "google_ads": bloco(self.c.google_conta), "tiktok_ads": bloco(self.c.tiktok_conta)})

    def test_ok_nao_volta_quando_a_pessoa_ou_a_conta_volta(self):
        for rede in REDES:
            for caso, tirada in (("pessoa", {"verba": ("admin_tec",)}), ("conta", {"conta": False})):
                with self.subTest(rede=rede, caso=caso):
                    self.setUp()
                    info = self.c._preparar_campanha_pausada(rede)
                    self.alcada(**tirada)
                    self.assertEqual(recolher_oks_de_anuncio(self.cfg, clock=lambda: CLOCK_BASE), 1)
                    self.alcada()
                    with self.assertRaises(ac.CanalAdsConflitoErro):
                        self.ativar(rede, info)
                    self.assertEqual(self.linha(info)["status"], "pausada")

    def test_ok_vencido_e_recolhido(self):
        self.c._preparar_campanha_pausada("google_ads")
        self.assertEqual(recolher_oks_de_anuncio(self.cfg, clock=lambda: CLOCK_BASE + 86000), 0)
        self.assertEqual(recolher_oks_de_anuncio(self.cfg, clock=lambda: CLOCK_BASE + 86400), 1)

    def test_ligada_la_fora_sem_ok_usado_fica_em_precisa_de_voce_com_pausar(self):
        for rede in REDES:
            for local in ("pendente_conciliacao", "pausada"):
                with self.subTest(rede=rede, local=local):
                    self.setUp()
                    info = self.c._preparar_campanha_pausada(rede)
                    self.st["remotos"][(rede, info["campanha_nativa_id"])] = LIGADA[rede]
                    self.gravar("UPDATE ads_canais_campanhas SET status = ? WHERE id = ?", local, info["campanha_id"])
                    self.assertFalse(self.conferir(rede, info)["ok"])
                    linha = self.linha(info)
                    self.assertEqual(linha["status"], "pendente_conciliacao", "Conferir carimbou como ligada com ok.")
                    self.assertIn("ligado", linha["pendente_motivo"])
                    item, = listar_pendencias(self.cfg, self.helena, clock=lambda: CLOCK_BASE)
                    self.assertEqual((item["botao"], item["metodo"]), ("Pausar agora", "post"))
                    self.assertTrue(item["url"].endswith(f"/{info['campanha_id']}/pausar"))
                    ac.pausar_campanha_canal(
                        self.cfg, self.helena, canal=rede, campanha_id=info["campanha_id"],
                        operacao_factory=self.c._factory(rede), clock=lambda: CLOCK_BASE)
                    self.assertEqual(self.linha(info)["status"], "pausada")
                    self.assertEqual(listar_pendencias(self.cfg, self.helena, clock=lambda: CLOCK_BASE), [])

    def test_ligada_com_ok_usado_continua_ligada(self):
        for rede in REDES:
            with self.subTest(rede=rede):
                info = self.c._preparar_campanha_pausada(rede, ativar=True)
                self.assertTrue(self.conferir(rede, info)["ok"])
                self.assertEqual(self.linha(info)["status"], "ativa")

    def test_diferenca_vira_pendencia_e_volta_quando_bate(self):
        for rede in REDES:
            for local in (False, True):
                with self.subTest(rede=rede, ligada=local):
                    self.setUp()
                    info = self.c._preparar_campanha_pausada(rede, ativar=local)
                    chave = (rede, info["campanha_nativa_id"])
                    certo = self.st["remotos"][chave]
                    self.st["remotos"][chave] = "DIVERGENTE"
                    self.assertFalse(self.conferir(rede, info)["ok"])
                    linha = self.linha(info)
                    self.assertEqual(linha["status"], "pendente_conciliacao")
                    self.assertIn("não bate", linha["pendente_motivo"])
                    self.st["remotos"][chave] = certo
                    self.conferir(rede, info)
                    self.assertEqual(self.linha(info)["status"], "pendente_conciliacao" if local else "pausada")

    def test_editor_nao_confere_e_leitor_nao_atualiza_numeros(self):
        for rede in REDES:
            with self.subTest(rede=rede):
                info = self.c._preparar_campanha_pausada(rede)
                antes = len(self.st["chamadas"])
                for conferir in (ac.inspecionar_campanha_canal, ac.inspecionar_campanha_pai_canal):
                    with self.assertRaises(ac.CanalAdsAcessoNegadoErro):
                        conferir(self.cfg, self.editor, canal=rede, campanha_id=info["campanha_id"],
                                 operacao_factory=self.c._factory(rede), clock=lambda: CLOCK_BASE)
                self.gravar("UPDATE usuarios SET papel = 'leitura' WHERE username = 'editor_alfa'")
                leitor = self.c._sessao("editor_alfa", "SenhaEditorSegura!2026")
                with self.assertRaises(ac.CanalAdsAcessoNegadoErro):
                    ac.consultar_metricas_campanha_canal(
                        self.cfg, leitor, canal=rede, campanha_id=info["campanha_id"],
                        operacao_factory=self.c._factory(rede), clock=lambda: CLOCK_BASE)
                self.gravar("UPDATE usuarios SET papel = 'editor' WHERE username = 'editor_alfa'")
                self.assertEqual(len(self.st["chamadas"]), antes, "Nada pode ter sido perguntado à rede.")

    def test_operacao_que_morreu_no_meio_e_solta_ao_conferir(self):
        """O processo caiu depois de pedir para ligar: a pessoa confere, vê que está ligado e pausa."""
        info = self.c._preparar_campanha_pausada("google_ads")

        def cair(fake, *_a):
            fake.estado["remotos"][("google_ads", info["campanha_nativa_id"])] = "ENABLED"
            raise lab.QuedaDoProcesso

        self.st["hooks"][("google_ads", "ativar")] = cair
        with self.assertRaises(lab.QuedaDoProcesso):
            self.ativar("google_ads", info)
        self.assertEqual(self.linha(info)["status"], "ativando")
        self.conferir("google_ads", info)
        linha = self.linha(info)
        self.assertEqual((linha["status"], linha["operacao_ativa_id"]), ("pendente_conciliacao", None))
        with self.assertRaises(ac.CanalAdsConflitoErro):
            self.ativar("google_ads", info)


if __name__ == "__main__":
    unittest.main()
