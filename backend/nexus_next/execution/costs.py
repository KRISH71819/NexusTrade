"""Versioned NSE delivery estimates. Monetary inputs and outputs are paise."""

from decimal import Decimal, ROUND_HALF_UP
from math import ceil, floor

VERSION = "dhan-nse-delivery-2026-12"
INTRADAY_VERSION = "dhan-nse-intraday-2026-12"
TARIFF = "dhan-nse-2026-12-v2"
LATENCY_MS = 500
DEPTH_FRACTION = 4
D = Decimal


def fees(turnover: int, sell: bool, first_instruction: bool = True, *, intraday=False,
         tariff=VERSION) -> dict[str, int]:
    t = D(turnover)
    exchange = t * D("0.000030699")
    sebi = t * D("0.000001")
    ipft = t * D("0.000000001" if tariff == TARIFF else "0.00000001")
    dp = D(1250 if sell and first_instruction and not intraday else 0)
    brokerage = min(D(2000), t * D("0.0003")) if intraday else D(0)
    parts = {
        "brokerage": brokerage,
        "stt": t * (D("0.00025" if sell else "0") if intraday else D("0.001")),
        "exchange": exchange,
        "sebi": sebi,
        "stamp": D(0) if sell else t * D("0.00003" if intraday else "0.00015"),
        "dp": dp,
        "ipft": ipft,
        "gst": (exchange + sebi + ipft + dp + brokerage) * D("0.18"),
    }
    # Keep old sealed records reproducible. For v2 use rupee rounding on the
    # cumulative order, then charge only the delta on a partial fill.
    if tariff == TARIFF:
        for k in ("stt", "stamp"):
            parts[k] = (parts[k] / 100).quantize(D(1), rounding=ROUND_HALF_UP) * 100
    return {k: int(v.quantize(D(1), rounding=ROUND_HALF_UP)) for k, v in parts.items()}


def buy_cost(price: int, qty: int, *, tariff=VERSION) -> int:
    value = price * qty
    return value + sum(fees(value, False, tariff=tariff).values())


def impact_price(inside, tick, qty, depth, sell):
    """Conservative 5–10 bps per side over the first quarter of visible depth."""
    share = min(1.0, qty * DEPTH_FRACTION / max(1, depth))
    impact = 0.0005 * (1 + share ** 2)
    return tick * (floor(inside * (1 - impact) / tick) if sell
                   else ceil(inside * (1 + impact) / tick))


def estimate(quote, qty, tick, *, delivery=False):
    """Estimate a round trip from the same observed mid. Prices and costs in paise."""
    from ..domain import paise

    if qty <= 0:
        return 0
    entry = impact_price(paise(quote.ask), tick, qty, quote.ask_size, False)
    exit_price = impact_price(paise(quote.bid), tick, qty, quote.bid_size, True)
    return ((entry - exit_price) * qty
            + sum(fees(entry * qty, False, intraday=not delivery, tariff=TARIFF).values())
            + sum(fees(exit_price * qty, True, intraday=not delivery, tariff=TARIFF).values()))
