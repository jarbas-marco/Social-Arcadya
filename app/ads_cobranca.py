"""Resumo de cobrança da conta BRL, não uma fatura nem uma ordem de pagamento."""
import re

class CobrancaInvalida(ValueError):
    pass


def ler_resumo_brl(dados: dict, conta: str) -> dict:
    if not isinstance(dados, dict) or dados.get("id") != conta or dados.get("currency") != "BRL":
        raise CobrancaInvalida("A Meta não confirmou a conta de cobrança em reais.")
    saida = {}
    for campo in ("balance", "amount_spent", "spend_cap"):
        valor = dados.get(campo)
        if valor is None or valor == "":
            saida[campo] = None
        elif type(valor) in (str, int) and re.fullmatch(r"-?[0-9]{1,16}", str(valor)):
            saida[campo] = int(valor)
        else:
            raise CobrancaInvalida("Valor de cobrança em formato inesperado. Não foi possível confirmar o resumo.")
    if all(v is None for v in saida.values()):
        raise CobrancaInvalida("A Meta não disponibilizou os valores de cobrança para esta credencial.")
    return saida


def rotulo_reais(centavos: int | None) -> str:
    if centavos is None:
        return "Não informado pela Meta"
    sinal = "−" if centavos < 0 else ""
    unidades, cent = divmod(abs(centavos), 100)
    return f"{sinal}R$ " + f"{unidades:,}".replace(",", ".") + f",{cent:02d}"
