"""Uma origem por anunciante Google/TikTok. Remover token ou reimportar não transfere a conta."""
from __future__ import annotations

import re

CANAIS = ("google_ads", "tiktok_ads")


def chave(prov, valor):
    if prov not in CANAIS:
        return ""
    v = re.sub(r"[\s-]" if prov == "google_ads" else r"\s", "", str(valor or ""))
    padrao = r"[0-9]{7,14}" if prov == "google_ads" else r"[0-9]{5,32}"
    return v if re.fullmatch(padrao, v) else ""


def instalar(conn):
    """Backfill único e transacional. Conflito histórico fica em quarentena, nunca no primeiro produto."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_titular_canais_historico_v1'").fetchone():
        return
    conn.create_function("chave_ads_backfill", 2, chave, deterministic=True)
    conn.execute("""
        INSERT INTO trafego_canais_titulares(provedor, conta_id, marca_id)
        SELECT prov, chave, CASE WHEN min(marca)=max(marca) THEN min(marca) END
        FROM (
            SELECT provedor prov, chave_ads_backfill(provedor,conta_id) chave, marca_dona_id marca
              FROM ads_canais_credenciais
            UNION ALL
            SELECT provedor, chave_ads_backfill(provedor,identificador_externo), marca_id
              FROM conectores_integracao WHERE provedor IN ('google_ads','tiktok_ads')
            UNION ALL
            SELECT plataforma, chave_ads_backfill(plataforma,conta_id), marca_id
              FROM trafego_midia_diaria WHERE plataforma IN ('google_ads','tiktok_ads')
        ) WHERE chave <> '' GROUP BY prov,chave
        ON CONFLICT(provedor,conta_id) DO UPDATE SET marca_id =
          CASE WHEN trafego_canais_titulares.marca_id=excluded.marca_id THEN excluded.marca_id END
    """)
    conn.execute("CREATE INDEX idx_titular_canais_historico_v1 ON trafego_canais_titulares(marca_id,provedor)")


def permitido(conn, prov, conta, marca_id, *, config_dir=None, marca_central=None, registrar=False):
    """Usar dentro de BEGIN IMMEDIATE quando registrar. Histórico sobrevive à remoção do conector."""
    norm = chave(prov, conta)
    if not norm:
        return True  # CSV legado não identifica um anunciante; não pode servir de vínculo de gestão.
    row = conn.execute("SELECT marca_id FROM trafego_canais_titulares WHERE provedor=? AND conta_id=?",
                       (prov, norm)).fetchone()
    if row is not None and row[0] != int(marca_id):
        return False
    if config_dir is not None and marca_central:
        from app.ads_canais_alcada import conta_canal_habilitada
        if conta_canal_habilitada(config_dir, prov, norm):
            central = conn.execute("SELECT id FROM marcas WHERE slug=?", (marca_central,)).fetchone()
            if central and int(central[0]) != int(marca_id):
                return False
    if registrar and row is None:
        conn.execute("INSERT INTO trafego_canais_titulares(provedor,conta_id,marca_id) VALUES(?,?,?)",
                     (prov,norm,int(marca_id)))
    return True
