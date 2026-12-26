"""Vigência dos relatórios de conta Meta. Recibo é histórico; a cobertura aponta o saldo atual."""
from __future__ import annotations

from datetime import date, timedelta
import re

# Valores de coluna só de código, nunca da requisição. Concilia formatos legados numérico e act_ID.
def chave_sql(coluna: str) -> str:
    s = f"lower(trim({coluna}))"
    return f"(CASE WHEN {s} <> '' AND {s} NOT GLOB '*[^0-9]*' THEN 'act_' || {s} ELSE {s} END)"


def conta_real(conta: str) -> bool:
    return re.fullmatch(r"act_[0-9]{5,32}", conta) is not None


def instalar(conn):
    if "id_meta_explicito" not in {r[1] for r in conn.execute("PRAGMA table_info(trafego_midia_diaria)")}:
        conn.execute("ALTER TABLE trafego_midia_diaria ADD COLUMN id_meta_explicito INTEGER CHECK(id_meta_explicito IN (0,1))")
    # O índice é também o marcador transacional do único backfill de donos históricos.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_meta_titular_historico_v1'").fetchone():
        return
    k = chave_sql("conta_id")
    conn.execute(f"""
        INSERT OR IGNORE INTO trafego_meta_titulares(conta_id, marca_id)
        SELECT {k}, CASE WHEN MIN(marca_id)=MAX(marca_id) THEN MIN(marca_id) ELSE NULL END
          FROM trafego_midia_diaria WHERE plataforma='meta_ads'
           AND substr({k},1,4)='act_' AND substr({k},5) <> '' AND substr({k},5) NOT GLOB '*[^0-9]*'
         GROUP BY {k}
    """)
    conn.execute(f"CREATE INDEX idx_meta_titular_historico_v1 ON trafego_midia_diaria({k}, marca_id, data, revisao_id) WHERE plataforma='meta_ads'")


def pode_usar(conn, marca_id, conta):
    if not conta_real(conta):
        return True
    historico = conn.execute("SELECT marca_id FROM trafego_meta_titulares WHERE conta_id=?", (conta,)).fetchone()
    if historico is not None and historico[0] != marca_id:
        return False
    k = chave_sql("identificador_externo")
    ativos = conn.execute(f"""
        SELECT COUNT(*) AS n, MIN(marca_id) AS dona FROM conectores_integracao
         WHERE provedor='meta_ads' AND ativo=1 AND {k}=?
    """, (conta,)).fetchone()
    return ativos[0] == 0 or (ativos[0] == 1 and ativos[1] == marca_id)


def marcar_vigencia(conn, marca_id, revisao_id, pares):
    if not pares:
        return
    # O mesmo arquivo pode voltar a ser a versão vigente (A → B → A) sem duplicar o recibo.
    conn.executemany("INSERT OR IGNORE INTO trafego_meta_titulares(conta_id,marca_id) VALUES(?,?)",
                     ((c,marca_id) for c in {c for c,_ in pares} if conta_real(c)))
    conn.executemany("""
        INSERT INTO trafego_meta_vigencia(marca_id,conta_id,data,revisao_id) VALUES(?,?,?,?)
        ON CONFLICT(marca_id,conta_id,data) DO UPDATE SET revisao_id=excluded.revisao_id
         WHERE trafego_meta_vigencia.revisao_id<>excluded.revisao_id
    """, ((marca_id,c,d,revisao_id) for c,d in pares))


def cobertura(conta, inicio, fim):
    a,b=date.fromisoformat(inicio),date.fromisoformat(fim)
    if not conta_real(conta) or not 0 <= (b-a).days <= 366:
        raise ValueError("Conta ou período de sincronização Meta inválido.")
    return {(conta,(a+timedelta(days=i)).isoformat()) for i in range((b-a).days+1)}
