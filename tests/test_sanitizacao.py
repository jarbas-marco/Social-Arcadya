"""Sanitização apaga credencial e preserva hash: recibo cortado trava a campanha para sempre."""
from __future__ import annotations

import unittest

from app.anuncios_canais import _SECRET_REDACT_RE as RE_CANAIS
from app.anuncios_meta import _SECRET_REDACT_RE as RE_META
from app.conectores import _SECRET_REDACT_RE as RE_CONECTORES
from app.google_ads_operacao import _SECRET_REDACT_RE as RE_GOOGLE
from app.meta_ads_api import _SECRET_REDACT_RE as RE_API
from app.meta_instagram import _SECRET_LEAK_RE as RE_INSTAGRAM


class SanitizacaoTest(unittest.TestCase):
    def test_apaga_token_e_preserva_sha256(self) -> None:
        hash_com_eaa = "498b784a7ece66ca70c9c8f670e88eaa" + "0123456789abcdef" * 2
        self.assertEqual(len(hash_com_eaa), 64)
        for nome, regra in (
            ("canais", RE_CANAIS), ("meta", RE_META), ("conectores", RE_CONECTORES), ("api", RE_API), ("instagram", RE_INSTAGRAM),
        ):
            with self.subTest(regra=nome):
                self.assertEqual(regra.sub("[X]", hash_com_eaa), hash_com_eaa)
                for prefixo in ("EAA", "IGA"):
                    token = prefixo + "G" + "s1nT3t1c0" * 3
                    self.assertNotIn(token, regra.sub("[X]", f"erro com {token} no meio"))

    def test_cabecalho_de_autorizacao_nao_sobra_no_erro(self) -> None:
        for nome, regra in (
            ("canais", RE_CANAIS), ("meta", RE_META), ("conectores", RE_CONECTORES), ("api", RE_API),
            ("instagram", RE_INSTAGRAM), ("google", RE_GOOGLE),
        ):
            with self.subTest(regra=nome):
                self.assertNotIn("abc123", regra.sub("[X]", "Authorization: Bearer abc123"))


if __name__ == "__main__":
    unittest.main()
