import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.ads_alcada import ARQUIVO, alcada_ativa, exigir_alcada, conta_habilitada
from app.auth import SessaoAtiva


class TestAlcadasPagas(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.arq = self.root / ARQUIVO

    def sessao(self, nome, papel="aprovador"):
        return SessaoAtiva("fixture", 1, nome, "Operador de teste", papel, "csrf", (1,), 1234567)

    def escrever(self, **campos):
        self.arq.write_text(json.dumps({"versao": 1, **campos}))
        self.arq.chmod(0o600)

    def test_instalacao_fechada_sem_escalar_papeis_existentes(self):
        self.assertFalse(alcada_ativa(self.root, self.sessao("editorial"), "autorizar_verba"))
        self.escrever(administrar_conta=["operador"], autorizar_verba=["responsavel"])
        self.assertTrue(alcada_ativa(self.root, self.sessao("operador"), "administrar_conta"))
        self.assertFalse(alcada_ativa(self.root, self.sessao("operador"), "autorizar_verba"))
        self.assertFalse(alcada_ativa(self.root, self.sessao("responsavel", "editor"), "autorizar_verba"))
        exigir_alcada(self.root, self.sessao("responsavel"), "autorizar_verba")
        self.escrever(administrar_conta=["operador"])
        with self.assertRaises(PermissionError):
            exigir_alcada(self.root, self.sessao("responsavel"), "autorizar_verba")

    def test_marca_ou_usuario_nao_habilita_outra_conta(self):
        self.escrever(administrar_conta=["operador"],contas=["act_123456"])
        self.assertTrue(conta_habilitada(self.root,"act_123456"))
        self.assertFalse(conta_habilitada(self.root,"act_654321"))
        self.escrever(administrar_conta=["operador"],contas=["*"])
        self.assertFalse(alcada_ativa(self.root,self.sessao("operador"),"administrar_conta"))

    def test_arquivo_invalido_ou_nao_confiavel_nao_concede_acesso(self):
        self.escrever(autorizar_verba=["responsavel"])
        self.arq.chmod(0o666)
        self.assertFalse(alcada_ativa(self.root, self.sessao("responsavel"), "autorizar_verba"))
        destino = self.arq.rename(self.root/"config-outro")
        destino.chmod(0o600)
        self.arq.symlink_to(destino)
        self.assertFalse(alcada_ativa(self.root, self.sessao("responsavel"), "autorizar_verba"))
