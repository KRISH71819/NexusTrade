"""Versioned NSE delivery estimates. Monetary inputs and outputs are paise."""

from decimal import Decimal, ROUND_HALF_UP

VERSION = "dhan-nse-delivery-2026-12"
D = Decimal


def fees(turnover: int, sell: bool, first_instruction: bool = True) -> dict[str, int]:
    t = D(turnover)
    exchange = t * D("0.000030699")
    sebi = t * D("0.000001")
    ipft = t * D("0.00000001")
    dp = D(1250 if sell and first_instruction else 0)
    parts = {
        "brokerage": D(0),
        "stt": t * D("0.001"),
        "exchange": exchange,
        "sebi": sebi,
        "stamp": D(0) if sell else t * D("0.00015"),
        "dp": dp,
        "ipft": ipft,
        "gst": (exchange + sebi + ipft + dp) * D("0.18"),
    }
    return {k: int(v.quantize(D(1), rounding=ROUND_HALF_UP)) for k, v in parts.items()}


def buy_cost(price: int, qty: int) -> int:
    value = price * qty
    return value + sum(fees(value, False).values())
