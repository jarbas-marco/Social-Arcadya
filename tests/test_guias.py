"""Os guias só citam tela que existe. Mudou o nome de um botão, este teste aponta o guia que ficou velho."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

from app.config import load_config

RAIZ = Path(__file__).parents[1]
NOMES = {
    "conectar-instagram.md": (
        "Redes", "Conectar com token ou Unified Login", "Token da Meta", "ID da conta Instagram", "Conectar Instagram",
        "Contas vinculadas", "Endereço de mídia", "Testar endereço de mídia", "Publicação",
    ),
    "conectar-anuncios-meta.md": (
        "Anúncios", "Quem libera verba", "Contas de anúncios da Meta", "Libera verba", "Cuida da conta", "Sua senha, de novo",
        "Salvar", "Tráfego", "Conectar Meta Ads, TikTok Ads ou Plausible (Token / API Key)", "Plataforma", "Meta Ads (Graph API)",
        "ID da conta ou domínio", "Token de leitura ou API Key", "Salvar conector cifrado", "Gateway central de escrita Meta Ads",
        "Token System User com ads_management", "Salvar credencial de escrita", "Testar conexão sem gasto",
        "Escolher página autorizada na Meta", "Vincular ao produto", "Aprovar publicação pausada", "Publicar pausada na Meta",
        "Aprovar ativação com teto", "Ativar veiculação na Meta", "Inspecionar estado na Meta",
    ),
    "copia-de-seguranca.md": ("Agenda",),
}


class GuiasTest(unittest.TestCase):
    def test_nome_de_tela_existe_no_codigo_e_no_guia(self) -> None:
        telas = "\n".join(p.read_text(encoding="utf-8") for p in (RAIZ / "app/templates").glob("*.html"))
        for guia, nomes in NOMES.items():
            texto = (RAIZ / "docs" / guia).read_text(encoding="utf-8")
            for nome in nomes:
                with self.subTest(guia=guia, nome=nome):
                    self.assertIn(f"**{nome}**", texto)
                    self.assertIn(nome, telas)

    def test_porta_arquivos_e_endereco_citados_sao_os_de_verdade(self) -> None:
        instagram = (RAIZ / "docs/conectar-instagram.md").read_text(encoding="utf-8")
        compose = (RAIZ / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn('"127.0.0.1:${SOCIAL_MEDIA_PORTA:-3148}:3148"', compose)
        self.assertIn("tailscale funnel --bg 3148", instagram)
        self.assertIn("http://localhost:3148", instagram)
        variavel, = re.findall(r"^(SOCIAL_\w+)=https", instagram, re.M)
        self.assertEqual(load_config({"SOCIAL_DATA_DIR": "/tmp/x", variavel: "https://midia.exemplo.com.br"}).midia_base_url, "https://midia.exemplo.com.br")
        self.assertIn(variavel, compose)
        for guia in NOMES:
            texto = (RAIZ / "docs" / guia).read_text(encoding="utf-8")
            for alvo in re.findall(r"\]\(([\w-]+\.md)\)", texto) + re.findall(r"(?:sh )(ops/[\w-]+\.sh)", texto):
                self.assertTrue((RAIZ / "docs" / alvo).exists() or (RAIZ / alvo).exists(), alvo)

    def test_link_interno_e_comando_citados_existem(self) -> None:
        documentos = [*RAIZ.glob("*.md"), *(RAIZ / "docs").glob("*.md")]
        self.assertIn(RAIZ / "README.md", documentos)
        cli = (RAIZ / "app/cli.py").read_text(encoding="utf-8")
        for doc in documentos:
            texto = doc.read_text(encoding="utf-8")
            alvos = re.findall(r"\]\(([^)\s]+)\)", texto) + re.findall(r'<img src="([^"]+)"', texto)
            for alvo in alvos:
                arquivo, _, ancora = alvo.partition("#")
                if re.match(r"https?:", alvo) or (arquivo.startswith("docs/imagens/") and not (RAIZ / "docs/imagens").exists()):
                    continue
                with self.subTest(doc=doc.name, alvo=alvo):
                    destino = doc.parent / arquivo if arquivo else doc
                    self.assertTrue(destino.exists())
                    if ancora:
                        titulos = re.findall(r"^#+ (.+)$", destino.read_text(encoding="utf-8"), re.M)
                        self.assertIn(ancora, [re.sub(r"[^\w -]", "", t.lower()).replace(" ", "-") for t in titulos])
            for comando in re.findall(r"python -m app\.cli ([a-z-]+)", texto):
                with self.subTest(doc=doc.name, comando=comando):
                    self.assertRegex(cli, rf'add_parser\(\s*"{comando}"')


if __name__ == "__main__":
    unittest.main()
