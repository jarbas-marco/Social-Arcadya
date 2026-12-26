"""Casos em que a promessa já falhou uma vez. Cada teste conta o que aconteceria sem a correção.

O laboratório (marcas inventadas, simuladores, queda do processo) vem de `test_promessa_hoje.py`.
"""
from __future__ import annotations

import unittest

from app import anuncios_meta as am
from app import trafego
from app.db import connect
from app.lotes import AcessoNegadoLoteErro, LoteErro
from app.ordens import OrdemErro
from app.revisao_externa import criar_link_revisao_externa, registrar_interacao_revisao_externa
from tests import test_promessa_hoje as lab

HORA = lab.HORA


class _MudaPessoas:
    """Tira o acesso direto no banco, como faria a tela de usuários."""

    def desativar(self, pessoa):
        self._gravar("UPDATE usuarios SET ativo = 0 WHERE id = ?", pessoa.usuario_id)

    def rebaixar(self, pessoa):
        self._gravar("UPDATE usuarios SET papel = 'editor' WHERE id = ?", pessoa.usuario_id)

    def tirar_da_marca(self, pessoa):
        self._gravar(
            "DELETE FROM usuario_marcas WHERE usuario_id = ? AND marca_id = "
            "(SELECT id FROM marcas WHERE slug = 'padaria-aurora')", pessoa.usuario_id,
        )

    def desativar_marca(self, _pessoa=None):
        self._gravar("UPDATE marcas SET ativa = 0 WHERE slug = 'padaria-aurora'")

    def _gravar(self, sql, *valores):
        with connect(self.cfg.db_path) as conn:
            conn.execute(sql, valores)


class SD02OrdemDeQuemPerdeuOAcesso(_MudaPessoas, lab.LaboratorioPosts):
    def _nao_sai_depois_de(self, mudar, motivo: str):
        for conta in self.contas:
            with self.subTest(conta=conta):
                lote = self.lote(f"lote-{conta.split()[0]}")
                self.decidir(lote, quem=self.caio)
                self.pela_agenda(lote, conta=conta, quando=self.hora(1), quem=self.bruna)
        mudar(self.bruna)
        self.agora += HORA + 60
        self.ciclo()
        self.assertEqual(
            self.envios(), 0,
            f"A ordem agendada deveria parar e pedir novo ok quando {motivo}. Ela foi enviada.",
        )

    def test_autorizador_desativado(self):
        self._nao_sai_depois_de(self.desativar, "quem autorizou foi desativado")

    def test_autorizador_rebaixado_a_editor(self):
        self._nao_sai_depois_de(self.rebaixar, "quem autorizou deixou de ser aprovador")

    def test_autorizador_fora_da_marca(self):
        self._nao_sai_depois_de(self.tirar_da_marca, "quem autorizou perdeu o acesso à marca")

    def test_marca_desativada(self):
        self._nao_sai_depois_de(self.desativar_marca, "a marca foi desativada")


class SD01AceitePorLink(lab.LaboratorioPosts):
    def _aceitar_pelo_link(self, lote: dict, acao: str):
        """A editora nem consegue criar o link; e o que a aprovadora cria comenta, mas não aprova."""
        dados = {"lote_id": lote["lote_id"], "destinatario_nome": "Cliente", "clock": self.relogio}
        with self.assertRaises(AcessoNegadoLoteErro):
            criar_link_revisao_externa(self.cfg, self.dora, **dados)
        link = criar_link_revisao_externa(self.cfg, self.bruna, **dados)
        with self.assertRaisesRegex(LoteErro, "não aprova"):
            registrar_interacao_revisao_externa(
                self.cfg, link["token"], acao=acao, codigo_peca="P01", clock=self.relogio
            )
        self.assertEqual(self.banco("SELECT * FROM aprovacoes_peca"), [])

    def _continua_sem_ok(self, acao: str):
        lote = self.lote("fornada")
        self._aceitar_pelo_link(lote, acao)
        try:
            self.ordem(lote)
        except OrdemErro:
            return
        self.fail(
            "O link serve só para comentar e pedir ajuste: a peça continua aguardando um aprovador. "
            "Ela entrou na fila de envio como aprovada."
        )

    def test_aceite_do_lote_por_link_nao_libera_envio(self):
        self._continua_sem_ok("aprovar_lote")

    def test_aceite_da_peca_por_link_nao_libera_envio(self):
        self._continua_sem_ok("aprovar_peca")

    def test_link_nao_devolve_o_ok_que_o_aprovador_retirou(self):
        """Aprovado e agendado; o aprovador pede ajuste; alguém tenta aceitar pelo link."""
        lote = self.lote("fornada")
        self.decidir(lote)
        self.pela_agenda(lote, quando=self.hora(2))
        self.decidir(lote, "pedir_ajuste")
        self._aceitar_pelo_link(lote, "aprovar_lote")
        self.agora += 2 * HORA + 60
        self.ciclo()
        self.assertEqual(
            self.envios(), 0,
            "PUBLICOU SEM OK: o aprovador tinha retirado a aprovação. O post só deveria sair com um novo ok dele; "
            "o link reativou a ordem antiga.",
        )


class SD03AprovacaoDeAnuncioVencida(_MudaPessoas, lab.LaboratorioAnuncios):
    def _recusa_ativar(self, campanha: dict, ok: int, regra: str):
        try:
            self.ativar(campanha, ok, quem=self.caio)
        except (am.AnuncioMetaErro, am.AnuncioAcessoNegadoErro):
            self.assertEqual(self.na_meta()["campanhas"], ["PAUSED"])
            return
        self.fail(f"{regra} Outro aprovador ativou a campanha com a aprovação antiga.")

    def _autor_perde(self, mudar, motivo: str):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar", quem=self.bruna)
        mudar(self.bruna)
        self._recusa_ativar(campanha, ok, f"A aprovação deveria cair quando quem aprovou {motivo}.")

    def test_autor_desativado(self):
        self._autor_perde(self.desativar, "foi desativado")

    def test_autor_rebaixado(self):
        self._autor_perde(self.rebaixar, "deixou de ser aprovador")

    def test_autor_fora_da_marca(self):
        self._autor_perde(self.tirar_da_marca, "perdeu o acesso à marca")

    def test_autor_sem_alcada_de_verba(self):
        self._autor_perde(lambda _p: self.escrever_alcadas(["caio"]), "perdeu a alçada de verba")

    def test_ativar_com_ok_de_mais_de_24_horas(self):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar")
        self.agora += 25 * HORA
        self._recusa_ativar(campanha, ok, "Aprovação para gastar deveria vencer em 24 horas.")

    def test_criar_na_meta_com_ok_de_mais_de_24_horas(self):
        campanha = self.rascunho()
        ok = self.aprovar(campanha, "publicar_pausada")
        self.agora += 25 * HORA
        try:
            self.publicar(campanha, ok)
        except (am.AnuncioMetaErro, am.AnuncioAcessoNegadoErro):
            return
        self.fail("Aprovação para criar a campanha deveria vencer em 24 horas. Ela continuou valendo.")


class SD04PostInterrompido(lab.LaboratorioPosts):
    def _cair(self, momento: str) -> dict:
        lote = self.lote("fornada")
        self.decidir(lote)
        ordem = self.ordem(lote)
        self.ciclo_que_cai(momento)
        self.agora += 3 * HORA
        self.ciclo()
        return ordem

    def test_queda_antes_do_envio_avisa_a_pessoa(self):
        ordem = self._cair("antes")
        self.assertEqual(self.envios(), 0)
        self.assertIn(
            ordem["id"], self.avisos(),
            "O post não saiu: três horas depois, ele deveria aparecer na Agenda pedindo decisão. "
            f"Ficou como '{self.status(ordem)}' sem aviso.",
        )

    def test_queda_depois_do_envio_encontra_o_post_que_saiu(self):
        ordem = self._cair("depois")
        self.assertEqual(self.envios(), 1, "A conferência nunca pode reenviar.")
        self.assertIn(
            self.status(ordem), ("aceita", "publicada"),
            "O provedor aceitou o post: o ciclo seguinte deveria consultar, sem reenviar, e registrar o recibo.",
        )


class SD05AnuncioInterrompido(lab.LaboratorioAnuncios):
    def _estado_depois_de_inspecionar(self, campanha: dict) -> str:
        """Uma hora depois, a pessoa usa a única saída que a tela oferece: Inspecionar."""
        self.agora += HORA
        try:
            am.inspecionar_campanha(
                self.cfg, self.bruna, campanha_id=campanha["campanha_id"], api_factory=self.api, clock=self.relogio
            )
        except am.AnuncioMetaErro:
            pass
        painel = am.consultar_painel_anuncios(
            self.cfg, self.bruna, marca_slug="padaria-aurora", clock=self.relogio
        )
        return painel["campanhas"][0]["status"]

    def _queda_na_criacao(self, etapa: str):
        campanha = self.rascunho()
        ok = self.aprovar(campanha, "publicar_pausada")
        self.cair_em((etapa, "depois"), lambda: self.publicar(campanha, ok))
        self.assertIn(
            self._estado_depois_de_inspecionar(campanha), ("pausada", "pendente_conciliacao"),
            "Ficou campanha pausada na Meta: o painel deveria reconhecer ou pedir conciliação. "
            "Mostrou 'Publicando pausada'.",
        )

    def test_queda_com_a_campanha_criada_e_sem_id_gravado(self):
        """O pior ponto: nem Pausar nem Inspecionar funcionam, porque o painel não sabe o ID."""
        self._queda_na_criacao("criar_campanha")

    def test_queda_com_o_conjunto_criado(self):
        self._queda_na_criacao("criar_conjunto")

    def test_queda_com_o_anuncio_criado(self):
        self._queda_na_criacao("criar_anuncio")

    def test_campanha_ligada_antes_da_queda_aparece_como_ligada_ou_pendente(self):
        campanha = self.pausada()
        ok = self.aprovar(campanha, "ativar")
        self.cair_em(("ACTIVE:campanha", "depois"), lambda: self.ativar(campanha, ok))
        self.assertEqual(self.na_meta()["campanhas"], ["ACTIVE"])
        self.assertIn(
            self._estado_depois_de_inspecionar(campanha), ("ativa", "pendente_conciliacao"),
            "A campanha está ligada na Meta, dentro do ok, do teto e do prazo: o painel deveria dizer isso ou pedir "
            "conciliação. Mostrou 'Ativando na Meta', mesmo depois de inspecionar.",
        )


class SD08PostJaEntregueAoAgendadorExterno(lab.LaboratorioPosts):
    """O agendador externo não devolve o post quando o ok cai. Por isso ele só recebe na hora."""

    def _retirado_do_agendador(self, retirar, motivo: str):
        lote = self.lote("fornada")
        self.decidir(lote)
        self.ordem(lote, conta="via postiz", quando=self.hora(24))
        self.ciclo()
        retirar(lote)
        self.agora += HORA
        self.ciclo()
        na_fila = [p["id"] for p in self.pub.posts.values() if p["state"] == "QUEUE"]
        self.assertEqual(
            na_fila, [],
            f"O ok caiu 23 horas antes do horário ({motivo}): o post não deveria seguir na fila do Postiz. "
            "A versão antiga sairia mesmo assim.",
        )

    def test_pedido_de_ajuste_tira_o_post_da_fila(self):
        self._retirado_do_agendador(lambda lote: self.decidir(lote, "pedir_ajuste"), "o aprovador pediu ajuste")

    def test_revisao_nova_tira_o_post_da_fila(self):
        self._retirado_do_agendador(lambda _l: self.lote("fornada", legenda="Mudou"), "o conteúdo mudou")


class SD09PrevisaoVencida(lab.LaboratorioPosts):
    def test_usar_previsao_vencida_nao_publica_na_hora(self):
        """Quem clica em 'usar previsão' não pediu para publicar agora."""
        lote = self.lote("fornada", quando=self.hora(-1))
        self.decidir(lote)
        try:
            self.ordem(lote, somente_avulsa=True)
        except OrdemErro:
            return
        self.ciclo()
        self.assertEqual(
            self.envios(), 0,
            "A previsão já passou: o sistema deveria pedir um novo horário ou um 'publicar agora' explícito. "
            "O post saiu no ciclo seguinte.",
        )


class SD10LinkCurtoTrocado(lab.LaboratorioPosts):
    def test_link_curto_aprovado_nao_muda_de_destino(self):
        """O texto aprovado cita /ir/<código>; o editor remove o link e refaz o mesmo código."""
        marca = self.banco("SELECT id FROM marcas WHERE slug = 'padaria-aurora'")[0]["id"]

        def criar(destino):
            return trafego.criar_link_utm(
                self.cfg.db_path, marca_id=marca, nome="Pão", url_destino=destino,
                utm_source="instagram", utm_medium="social", utm_campaign="fornada", username="dora",
            )

        link = criar("https://aurora.example/pao")
        lote = self.lote("fornada", legenda=f"Pão quente: http://127.0.0.1:3147/ir/{link['codigo']}")
        self.decidir(lote)
        self.pela_agenda(lote, quando=self.hora(1))
        try:
            trafego.remover_link_utm(self.cfg.db_path, marca_id=marca, link_id=link["id"])
            criar("https://outro-destino.example/pagina")
        except ValueError:
            pass  # Recusar a remoção ou o reuso do código também resolve.
        self.agora += HORA + 60
        self.ciclo()
        destino = trafego.resolver_e_contar_clique_curto(
            self.cfg.db_path, codigo=link["codigo"], user_agent="Mozilla/5.0", clock=self.relogio
        )
        self.assertFalse(
            self.envios() and destino and "outro-destino" in destino["url_final"],
            "O destino mudou depois do ok: ou o código não pode ser reaproveitado, ou o ok deveria cair. "
            "O post saiu com o ok antigo e leva para a página nova.",
        )


if __name__ == "__main__":
    unittest.main()
