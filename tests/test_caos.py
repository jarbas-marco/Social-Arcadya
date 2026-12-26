"""Um pedaço da prova do caos em cada bateria. A prova inteira, com os critérios, está em tests/prova_caos.py."""
from __future__ import annotations

import unittest

from tests.prova_caos import VIOLACOES, resumir, rodar

RODADAS = 150


class CaosTest(unittest.TestCase):
    def test_painel_nao_duplica_nao_fura_o_ok_nao_mente_e_nao_esquece(self):
        r = resumir(rodar(RODADAS, semente=2026))
        self.assertEqual([(x["n"], x["falhas"], x["painel"]) for x in r["erradas"]["painel"]], [])
        self.assertEqual({c: r["painel"][c] for c in VIOLACOES}, dict.fromkeys(VIOLACOES, 0))
        # Se nem o robô comum errasse, a prova é que estaria cega.
        for conta in ("duplicado", "ok_caido", "tarde"):
            self.assertGreater(r["robo"][conta], 0, conta)
        self.assertEqual(sum(r["painel"]["fim"].values()), RODADAS)


if __name__ == "__main__":
    unittest.main()
