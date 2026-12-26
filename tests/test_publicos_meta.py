"""Catálogo e comparação de públicos detalhados da Meta; tudo local, sem rede."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.anuncios_meta import _montar_spec_canonico_e_fingerprint
from app.db import init_db
from app.meta_ads_api import _publico_complementar_meta, _validar_targeting_readback
from app.publicos_meta import (
    ARQUIVO_LISTAS,
    PublicoMetaErro,
    catalogo_da_marca,
    lista_liberada,
    mesmos_grupos,
    normalizar_grupos,
    resolver_publico,
)

from tests.apoio import CHAVE_INTERESSE, gravar_publicos, grupos_interesse, item_interesse

GRUPOS = grupos_interesse()
REMOTO = {
    "age_min": 18, "age_max": 65, "user_age_unknown": True, "targeting_automation": {"advantage_audience": 0},
    "geo_locations": {"countries": ["BR"], "location_types": ["frequently_in", "home", "recent"]},
    "flexible_spec": [
        {"interests": [{"id": "6000000000003", "name": "Vegetable gardens"}, {"id": "6000000000002", "name": "x"}]},
        {"behaviors": [{"id": "6000000000001", "name": "y"}]},
    ],
}


def _divergencias(remoto: dict, publico: object, listas: object = None) -> list[str]:
    return _validar_targeting_readback(
        remoto, paises_esperados=["BR"], idade_min=18, idade_max=65, publico_detalhado=publico, publico_listas=listas
    )


def _item(**mudancas: object) -> dict:
    return {"chave": "clientes-parceira", "marca": "produto-alfa", "nome": "Clientes da parceira", "descricao": "Ex-clientes.",
            "listas": [{"id": "120001112223334", "name": "Lista"}], **mudancas}


class TestPublicosMeta(unittest.TestCase):
    def test_publico_por_interesse_vem_do_arquivo_e_vale_so_para_a_marca(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pasta = Path(tmp)
            self.assertEqual(catalogo_da_marca(pasta, "produto-alfa"), {}, "nenhum público vem de fábrica")
            gravar_publicos(pasta, item_interesse(), _item())
            self.assertEqual(set(catalogo_da_marca(pasta, "produto-alfa")), {CHAVE_INTERESSE, "clientes-parceira"})
            self.assertEqual(catalogo_da_marca(pasta, "produto-beta"), {})
            publico = resolver_publico(CHAVE_INTERESSE, config_dir=pasta, marca_slug="produto-alfa")
            self.assertEqual(publico["grupos"], GRUPOS)
            self.assertNotIn("listas", publico)
            self.assertFalse(lista_liberada(pasta, "produto-alfa", [{"id": "6000000000001"}]), "interesse não é lista")
            with self.assertRaises(PublicoMetaErro):
                resolver_publico(CHAVE_INTERESSE, config_dir=pasta, marca_slug="produto-beta")
            for nome, ruim in (
                ("grupo vazio", item_interesse(grupos=[])),
                ("critério inventado", item_interesse(grupos=[{"inventado": [{"id": "6000000000001"}]}])),
                ("grupos e listas juntos", item_interesse(listas=[{"id": "120001112223334"}])),
            ):
                with self.subTest(caso=nome):
                    gravar_publicos(pasta, ruim)
                    self.assertEqual(catalogo_da_marca(pasta, "produto-alfa"), {})
        for aberto in (None, "", " Aberto "):
            self.assertIsNone(resolver_publico(aberto))
        with self.assertRaises(PublicoMetaErro):
            resolver_publico("inventado")

    def test_compara_por_id_e_ignora_nome_e_ordem(self) -> None:
        self.assertTrue(mesmos_grupos(REMOTO["flexible_spec"], GRUPOS))
        self.assertFalse(mesmos_grupos(REMOTO["flexible_spec"][:1], GRUPOS))
        self.assertFalse(mesmos_grupos(None, GRUPOS))
        junto = [{**REMOTO["flexible_spec"][0], **REMOTO["flexible_spec"][1]}]
        self.assertFalse(mesmos_grupos(junto, GRUPOS), "OU no lugar de E muda o público")

    def test_lista_vale_so_para_a_marca_do_arquivo_privado(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pasta, arquivo = Path(tmp), Path(tmp) / ARQUIVO_LISTAS

            def gravar(obj: object, modo: int = 0o600) -> None:
                arquivo.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
                os.chmod(arquivo, modo)

            def liberadas() -> set[str]:
                return set(catalogo_da_marca(pasta, "produto-alfa"))

            self.assertEqual(liberadas(), set(), "sem arquivo, nenhum")
            gravar({"versao": 1, "publicos": [_item(), _item(chave="outra", marca="produto-beta", listas=[{"id": "120009998887776"}])]})
            self.assertEqual(liberadas(), {"clientes-parceira"})
            publico = resolver_publico("clientes-parceira", config_dir=pasta, marca_slug="produto-alfa")
            self.assertEqual(sorted(publico), ["chave", "descricao", "grupos", "listas", "nome"])
            self.assertEqual(publico["grupos"], [], "a versão anterior só olha `grupos`: vazio ela recusa, ausente ela abriria o público")
            self.assertTrue(lista_liberada(pasta, "produto-alfa", publico["listas"]))
            self.assertFalse(lista_liberada(pasta, "produto-beta", publico["listas"]))
            for marca, onde in (("produto-beta", pasta), ("produto-alfa", None)):
                with self.assertRaises(PublicoMetaErro):
                    resolver_publico("clientes-parceira", config_dir=onde, marca_slug=marca)

            valido = {"versao": 1, "publicos": [_item()]}
            for nome, conteudo, modo in (
                ("aberto a outros usuários", valido, 0o644),
                ("texto quebrado", "{", 0o600),
                ("outra versão", {**valido, "versao": 2}, 0o600),
                ("campo a mais", {**valido, "extra": 1}, 0o600),
                ("item com campo a mais", {"versao": 1, "publicos": [_item(extra=1)]}, 0o600),
                ("sem marca", {"versao": 1, "publicos": [_item(marca="")]}, 0o600),
                ("marca que não é texto", {"versao": 1, "publicos": [_item(marca=None)]}, 0o600),
                ("chave repetida", {"versao": 1, "publicos": [_item(), _item()]}, 0o600),
                ("chave já usada por interesse", {"versao": 1, "publicos": [item_interesse(), _item(chave=CHAVE_INTERESSE)]}, 0o600),
                ("chave reservada", {"versao": 1, "publicos": [_item(chave="aberto")]}, 0o600),
                ("chave malformada", {"versao": 1, "publicos": [_item(chave="Com Espaço")]}, 0o600),
                ("lista vazia", {"versao": 1, "publicos": [_item(listas=[])]}, 0o600),
                ("ID inválido", {"versao": 1, "publicos": [_item(listas=[{"id": "abc"}])]}, 0o600),
                ("mesma lista em duas marcas", {"versao": 1, "publicos": [_item(), _item(chave="b", marca="produto-beta")]}, 0o600),
                ("versão que não é número", {**valido, "versao": True}, 0o600),
                ("campo repetido", json.dumps(valido).replace('"versao": 1', '"versao": 1, "versao": 1'), 0o600),
                ("marca repetida no item", json.dumps(valido).replace('"marca":', '"marca": "produto-beta", "marca":'), 0o600),
                ("aninhado demais", "[" * 60000, 0o600),
                ("não é objeto", [1], 0o600),
                ("um item ruim derruba todos", {"versao": 1, "publicos": [_item(), _item(chave="b", listas=[{"id": "x"}])]}, 0o600),
            ):
                with self.subTest(caso=nome):
                    gravar(conteudo, modo)
                    self.assertEqual(liberadas(), set())
            gravar({"versao": 1, "publicos": [_item(), _item(chave="b")]})
            self.assertEqual(liberadas(), {"clientes-parceira", "b"}, "na mesma marca, a lista pode entrar em mais de um público")
            gravar(valido)
            os.rename(arquivo, pasta / "outro.json")
            os.symlink(pasta / "outro.json", arquivo)
            self.assertEqual(liberadas(), set(), "atalho não vale")

    def test_leitura_de_volta_de_lista(self) -> None:
        listas = [{"id": "120001112223334", "name": "Lista"}, {"id": "120009998887776", "name": "Parecidos"}]
        remoto = {**{k: v for k, v in REMOTO.items() if k != "flexible_spec"}, "user_age_unknown": False,
                  "custom_audiences": [{"id": "120009998887776", "name": "outro nome"}, {"id": "120001112223334"}],
                  "targeting_relaxation_types": {"lookalike": 0, "custom_audience": 0}}  # como a Meta devolve
        self.assertEqual(_divergencias(remoto, None, listas), [])
        self.assertTrue(_publico_complementar_meta(remoto), "quem frequenta o país entra: precisa do aceite próprio")
        self.assertTrue(_divergencias(remoto, None), "lista que ninguém aprovou é divergência")
        self.assertTrue(_divergencias(remoto, GRUPOS), "lista no lugar do interesse aprovado é divergência")
        for nome, mudou in {
            "sem a lista": {k: v for k, v in remoto.items() if k != "custom_audiences"},
            "lista a menos": {**remoto, "custom_audiences": remoto["custom_audiences"][:1]},
            "lista a mais": {**remoto, "custom_audiences": [*remoto["custom_audiences"], {"id": "120005554443332"}]},
            "com interesse junto": {**remoto, "flexible_spec": REMOTO["flexible_spec"]},
            "com exclusão": {**remoto, "excluded_custom_audiences": [{"id": "120005554443332"}]},
            "ampliação não informada": {k: v for k, v in remoto.items() if k != "targeting_relaxation_types"},
            "ampliação só dos parecidos informada": {**remoto, "targeting_relaxation_types": {"lookalike": 0}},
            "ampliação ilegível": {**remoto, "targeting_relaxation_types": {"custom_audience": False, "lookalike": 0}},
            "ampliação ligada": {**remoto, "targeting_relaxation_types": {"custom_audience": 1, "lookalike": 0}},
            "parecidos ampliados": {**remoto, "targeting_relaxation_types": {"custom_audience": 0, "lookalike": 1}},
        }.items():
            with self.subTest(caso=nome):
                self.assertTrue(_divergencias(mudou, None, listas))

    def test_recusa_formato_invalido(self) -> None:
        for ruim in (None, [], [{}], [{"interests": []}], [{"inventado": [{"id": "6000000000003"}]}], [{"interests": [{"id": "abc"}]}],
                     [{"interests": [{"id": True}]}], [{"interests": [{"id": "6000000000003"}, {"id": 6000000000003}]}]):
            with self.subTest(ruim=ruim), self.assertRaises(PublicoMetaErro):
                normalizar_grupos(ruim)

    def test_leitura_de_volta(self) -> None:
        self.assertEqual(_divergencias(REMOTO, GRUPOS), [])
        self.assertTrue(_publico_complementar_meta(REMOTO))
        self.assertEqual(_divergencias({**REMOTO, "targeting_optimization": "none", "targeting_as_signal": 0,
                                        "targeting_relaxation_types": {"lookalike": 0, "custom_audience": 0}}, GRUPOS), [])
        self.assertTrue(_divergencias(REMOTO, None), "público que ninguém aprovou é divergência")
        aberto = {k: v for k, v in REMOTO.items() if k != "flexible_spec"}
        self.assertEqual(_divergencias(aberto, None), [])
        self.assertTrue(_divergencias(aberto, GRUPOS))
        for chave, valor in (("targeting_as_signal", 3), ("targeting_optimization", "expansion_all"), ("exclusions", {"interests": [{"id": "1"}]})):
            with self.subTest(chave=chave):
                self.assertTrue(_divergencias({**copy.deepcopy(REMOTO), chave: valor}, GRUPOS))

    def test_leitura_com_entrega_por_clique(self) -> None:
        """Formato que a Meta devolve com clique e público específico, igual antes e depois de ativar o conjunto."""
        remoto = copy.deepcopy({**REMOTO, "user_age_unknown": False})
        self.assertEqual(_divergencias(remoto, GRUPOS), [])
        self.assertTrue(_publico_complementar_meta(remoto), "quem frequenta o país entra: precisa do aceite próprio")
        aberto = {k: v for k, v in remoto.items() if k != "flexible_spec"}
        self.assertFalse(_publico_complementar_meta(aberto))
        self.assertTrue(_divergencias(aberto, None), "sem público específico, a combinação continua sendo divergência")

    def test_leitura_com_entrega_por_alcance(self) -> None:
        """Formato que a Meta devolve com entrega por alcance e a campanha pausada."""
        remoto = {
            "age_max": 65, "age_min": 18, "user_age_unknown": False, "targeting_automation": {"advantage_audience": 0},
            "geo_locations": {"countries": ["BR"], "location_types": ["home", "recent"]},
            "flexible_spec": [
                {"behaviors": [{"id": "6000000000001", "name": "Gardening page admins"}]},
                {"interests": [{"id": "6000000000003", "name": "Vegetable gardens"},
                               {"id": "6000000000002", "name": "Plantas de interior (casa e jardim)"}]},
            ],
        }
        self.assertEqual(_divergencias(remoto, GRUPOS), [])
        self.assertFalse(_publico_complementar_meta(remoto), "sem idade desconhecida não há critério adicional para aceitar")
        self.assertTrue(_divergencias({**remoto, "user_age_unknown": True}, GRUPOS), "ligada, só vale com o aceite do perfil completo")

    def test_revisao_sem_publico_mantem_a_impressao_digital(self) -> None:
        base = dict(marca_slug="m", conta_id="act_1", pagina_id="1", instagram_id="", nome="n", orcamento_centavos=1000,
                    objetivo_info={"objetivo": "trafego", "url_destino": "https://x.example", "pixel_id": "", "evento": "", "app_id": "", "loja_url": ""},
                    inicio_iso="a", fim_iso="b", paises=["BR"], idade_min=18, idade_max=65, variantes=[])
        aberta, fp_aberta = _montar_spec_canonico_e_fingerprint(**base)
        self.assertNotIn("publico_detalhado", aberta)
        self.assertEqual(fp_aberta, "891873df4d7ecb97539a6840a1305008f82b5b32dd395deee3661be961622a97")
        self.assertNotEqual(fp_aberta, _montar_spec_canonico_e_fingerprint(**base, publico={**item_interesse(), "grupos": GRUPOS})[1])

    def test_banco_antigo_ganha_a_coluna(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            banco = Path(tmp) / "social.sqlite3"
            init_db(banco)
            novas = (("anuncios_revisoes", "publico_detalhado_json"), ("anuncios_revisao_variantes", "meta_creative_externo_id"),
                     ("anuncios_revisao_variantes", "cta_externo"))
            with sqlite3.connect(banco) as conn:
                for tabela, coluna in novas:
                    conn.execute(f"ALTER TABLE {tabela} DROP COLUMN {coluna}")
            init_db(banco)
            with sqlite3.connect(banco) as conn:
                for tabela, coluna in novas:
                    self.assertIn(coluna, {l[1] for l in conn.execute(f"PRAGMA table_info({tabela})")})


if __name__ == "__main__":
    unittest.main()
