"""Contemporaneous Nifty 500, breadth and sector-relative returns."""

from collections import defaultdict
from datetime import timedelta
from math import ceil
from statistics import mean, median, stdev

from ..domain import utcstamp
from ..policy import EXPOSURE


def analyze(snapshot, prices, data, now, mode="regimes", actions=None):
    cutoff, mark, at = data.get("cutoff"), data.get("index"), data.get("index_at")
    unavailable = {"valid": False, "condition": "unavailable", "cap": 0,
                   "cutoff": utcstamp(cutoff) if cutoff else None}
    if (not cutoff or not snapshot or not prices or not mark or not at or not snapshot.index_close
            or not timedelta(0) <= now - at <= timedelta(seconds=20)
            or not timedelta(0) <= now - cutoff < timedelta(minutes=5, seconds=45)
            or snapshot.observed > now or (prices.get("days") or [None])[-1] != str(snapshot.prior)):
        return unavailable, {}
    history = prices.get("index_returns", ())
    if len(history) < 60 or not prices.get("nifty_sma50") or not prices.get("nifty_adjusted"):
        return unavailable, {}
    returns, sectors = {}, defaultdict(list)
    for c in snapshot.rows:
        key = c.member.key
        row = data.get("rows", {}).get(key)
        p = prices.get("rows", {}).get(key, {})
        previous = p.get("prior_price", p.get("close"))
        if not row or not previous or "relative" not in p:
            continue
        # Align ex-day reference prices before calculating breadth and relative strength.
        for action in (actions or {}).get(key, ()):
            if action["day"] == str(snapshot.day):
                if action["kind"] in ("split", "bonus"):
                    previous *= action["denominator"] / action["numerator"]
                elif action["kind"] == "dividend":
                    previous -= action["amount"]
        if previous <= 0:
            continue
        change = row["close"] / previous - 1
        returns[key] = change
        sectors[c.member.sector].append(change)
    if not returns or len(returns) < ceil(0.90 * len(snapshot.rows)):
        return unavailable, {}
    sector_returns = {sector: median(changes) for sector, changes in sectors.items()}
    move = mark / snapshot.index_close - 1
    moving = prices["nifty_sma50"]
    above = mark > moving
    breadth = mean(r > 0 for r in returns.values())
    volatility = stdev(history[-10:]) / max(stdev(history[-60:]), 1e-5)
    if move <= -0.03 or breadth < 0.12 or volatility >= 2.5:
        condition = "stress"
    elif move <= -0.01 or breadth < 0.35 or volatility >= 1.6 or (not above and move < 0):
        condition = "weak"
    elif above and move >= 0.005 and breadth >= 0.65 and volatility <= 1.2:
        condition = "strong"
    elif above and move > 0 and breadth >= 0.5:
        condition = "moderate"
    else:
        condition = "mixed"
    continuous = min(0.95, max(0.0, (0.25 + 0.7 * breadth) * (1 if above else 0.65)
                              * max(0.0, min(1.1, 1 + 20 * move)) / max(volatility, 0.65)))
    if condition == "stress":
        continuous = 0
    market = {
        "valid": True, "condition": condition, "cutoff": utcstamp(cutoff), "move": move,
        "index": mark, "sma50": moving, "breadth": breadth, "volatility_ratio": volatility,
        "cap": EXPOSURE[condition] if mode == "regimes" else continuous, "mode": mode,
        "continuous_cap": continuous, "sectors": sector_returns, "covered": len(returns),
    }
    strengths = {}
    for c in snapshot.rows:
        k, sector = c.member.key, c.member.sector
        if k in returns:
            strengths[k] = {
                "vs_index": returns[k] - move, "vs_sector": returns[k] - sector_returns[sector],
                "sector": sector_returns[sector], "sector_63": prices["rows"][k]["relative"],
            }
    return market, strengths
