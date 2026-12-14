"""Independent long-only portfolio limits, also used at the simulated matching venue.

All monetary amounts are integer paise. The current quote-to-stop loss is separate
from realized losses already counted by the daily and portfolio floors.
"""

from collections import defaultdict
from functools import lru_cache
from math import isfinite
from statistics import correlation, StatisticsError

from .domain import paise
from .execution.costs import DEPTH_FRACTION, TARIFF, buy_cost, fees, impact_price

LIMITS_BPS = {
    "trade": 10, "total": 50, "cluster": 20, "day": 75, "half_drawdown": 200,
    "emergency": 500, "name": 500, "sector": 1500, "overnight": 1000, "gross": 9500,
    "early_profit": 100, "lock_profit": 300,
}
CORRELATION = 0.70


def amount(value, name):
    return max(0, value * LIMITS_BPS[name] // 10_000)


def thresholds(book):
    base = book.get("risk_base", book["initial"])
    equity = book["equity"]
    closing = max(base, book.get("closing_peak", base))
    peak = max(base, closing, book["peak"])
    profit = closing - base
    preserve = base + (profit + 1) // 2 if profit >= amount(base, "lock_profit") else 0
    floor = max(book.get("protection_floor", 0), peak - amount(peak, "emergency"), preserve)
    half = (peak - equity >= amount(peak, "half_drawdown")
            or profit > amount(base, "early_profit") and (equity - base) * 2 <= profit)
    previous = book["prior_equity"]
    daily_floor = previous - amount(previous, "day")
    return {
        "floor": floor, "closing_peak": closing, "peak": peak, "profit_floor": preserve,
        "peak_profit": peak - base, "closing_profit": profit, "profit": equity - base,
        "daily_floor": daily_floor, "day_budget": amount(previous, "day"),
        "day_remaining": max(0, min(amount(previous, "day"), equity - daily_floor)),
        "risk_scale": 0.5 if half else 1.0,
        "emergency": equity <= floor or book["risk"] == "reduce_only",
        "daily_halt": equity <= daily_floor or book["risk"] == "daily_halt",
    }


def intervene(book, fresh):
    """Only a complete mark can ratchet protection or trigger a portfolio liquidation."""
    if not fresh:
        return
    limits = thresholds(book)
    book["protection_floor"] = limits["floor"]
    if limits["emergency"]:
        book["risk"] = "reduce_only"
    elif limits["daily_halt"]:
        book["risk"] = "daily_halt"


@lru_cache(maxsize=8192)
def linked(a, b):
    if len(a) != 60 or len(b) != 60:
        return True
    try:
        value = correlation(a, b)
        return not isfinite(value) or value > CORRELATION
    except StatisticsError:
        return True


def groups(keys, prices):
    """Connected components include transitive exposure and outstanding buys."""
    keys = sorted(keys)
    rows = (prices or {}).get("rows", {})
    returns = {k: tuple(rows.get(k, {}).get("returns_60", ())) for k in keys}
    complete = all(len(values) == 60 and len(set(values)) > 1 and all(map(isfinite, values))
                   for values in returns.values())
    ids = {k: k for k in keys}
    for i, left in enumerate(keys):
        for right in keys[:i]:
            if ids[left] != ids[right] and linked(returns[left], returns[right]):
                a, b = ids[left], ids[right]
                for key in keys:
                    if ids[key] == a:
                        ids[key] = b
    return ids, complete


def planned(mark, stop, tick, qty, *, pending=False, quote=None, intraday=False):
    """Reserve exit impact, spread, rounding and the relevant disposal charges."""
    if not qty:
        return 0
    spread = max(0, paise(quote.ask) - paise(quote.bid)) if quote else tick
    # A quarter of displayed size is the maximum assumed participation.
    inside = max(0, min(mark, stop) - spread)
    exit_price = max(0, impact_price(inside, tick, qty, 1, True))
    charge = sum(fees(exit_price * qty, True, tariff=TARIFF, intraday=intraday).values())
    if pending:
        charge += sum(fees(mark * qty, False, tariff=TARIFF, intraday=intraday).values())
    return (mark - exit_price) * qty + charge


def exposures(book, quotes, scale=1.0):
    risks, values, sectors = defaultdict(int), defaultdict(int), {}
    reserved = raw = overnight = 0
    for key, pos in book["positions"].items():
        qty = int(pos["qty"] * scale)
        plan = pos.get("breakout", {})
        stop = plan.get("stop", pos.get("inherited_stop", 0))
        if plan.get("gap_stop") is not None and plan.get("carry_day") == book.get("last_session"):
            stop = min(stop, plan["gap_stop"])
        raw += max(0, pos["mark"] - stop) * qty
        intraday = (bool(plan) and pos.get("opened_session") == book["last_session"]
                    and plan.get("carry_day") != book["last_session"])
        risks[key] += planned(pos["mark"], stop, pos.get("tick", 1), qty, quote=quotes.get(key), intraday=intraday)
        values[key] += pos["mark"] * qty
        sectors[key] = pos["sector"]
        if pos.get("inherited") or (plan.get("carry_day") and plan["carry_day"] == book.get("last_session")):
            overnight += pos["mark"] * qty
    for key, order in book["orders"].items():
        if order["side"] != "BUY":
            continue
        qty, price = order["remaining"], order["limit"]
        stop = order.get("breakout", {}).get("stop", 0)
        risks[key] += planned(price, stop, order["tick"], qty, pending=True, quote=quotes.get(key), intraday=True)
        values[key] += price * qty
        sectors[key] = order["sector"]
        reserved += buy_cost(price, qty, tariff=TARIFF)
    return risks, values, sectors, reserved, raw, overnight


def limits_for(book, market):
    levels = thresholds(book)
    equity = max(0, book["equity"])
    scale = levels["risk_scale"]
    # Missing regime blocks entries. It cannot force a portfolio fire sale by itself.
    known = market and market.get("valid")
    regime_cap = market["cap"] if known else 0.95
    total = min(int(amount(equity, "total") * scale), levels["day_remaining"],
                max(0, equity - levels["floor"]))
    if levels["emergency"] or levels["daily_halt"]:
        total = 0
    return {
        **levels, "trade_limit": int(amount(equity, "trade") * scale), "total_limit": total,
        "group_limit": int(amount(equity, "cluster") * scale),
        "gross_limit": int(min(amount(equity, "gross"), regime_cap * equity) * scale),
        "name_limit": amount(equity, "name"), "sector_limit": amount(equity, "sector"),
        "overnight_limit": int(amount(equity, "overnight") * scale),
        "market_known": bool(known),
    }


def utilization(book, quotes, limits, components, fraction=1.0):
    risks, values, sectors, reserved, raw, overnight = exposures(book, quotes, fraction)
    grouped, sector_values = defaultdict(int), defaultdict(int)
    for key in values:
        grouped[components[key]] += risks[key]
        sector_values[sectors[key]] += values[key]
    total, gross = sum(risks.values()), sum(values.values())
    violations = [title for bad, title in (
        (total > limits["total_limit"], "Combined stop risk"),
        (max(risks.values(), default=0) > limits["trade_limit"], "Individual stop risk"),
        (max(grouped.values(), default=0) > limits["group_limit"], "Correlated stop risk"),
        (max(values.values(), default=0) > limits["name_limit"], "Stock exposure"),
        (max(sector_values.values(), default=0) > limits["sector_limit"], "Sector exposure"),
        (gross > limits["gross_limit"], "Market exposure"),
        (book.get("closing_risk") and overnight > limits["overnight_limit"], "Overnight exposure"),
        (reserved > book["cash"], "Available cash"),
    ) if bad]
    return {
        "raw_stop": raw, "planned_loss": total, "pending_cash": reserved, "gross": gross,
        "available": max(0, limits["total_limit"] - total), "overnight": overnight,
        "largest_group": max(grouped.values(), default=0), "violations": violations,
        "risks": dict(risks), "sectors": dict(sector_values), "group_risks": dict(grouped),
    }


def _selective_sizes(clean, quotes, limits, components, held, fraction):
    """Start from the safe proportional plan and undo unnecessary whole-share sales."""
    original = clean["positions"]
    sizes = {k: int(p["qty"] * fraction) for k, p in original.items()}
    if (len(sizes) < 2 or limits["emergency"] or limits["daily_halt"]
            or any(p.get("inherited") for p in original.values())):
        return sizes
    positions = {k: {**p, "qty": sizes[k]} for k, p in original.items()}
    proposed = {**clean, "positions": positions}
    safe = utilization(proposed, quotes, limits, components)
    if safe["violations"]:
        return dict.fromkeys(sizes, 0)
    # Keep a small cushion on breached shared budgets to avoid retriggering
    # on the next tick. Never require extra sales beyond the original plan.
    target = dict(limits)
    for field, cap in (("gross", "gross_limit"), ("planned_loss", "total_limit"),
                       ("largest_group", "group_limit")):
        if held[field] > limits[cap]:
            target[cap] = max(safe[field], limits[cap] * 995 // 1000)

    def priority(key):
        # Restore small trims first. Prefer leaving executable, risk-efficient
        # reductions on the book. No forecast or future price is used.
        qty = original[key]["qty"] - sizes[key]
        quote = quotes.get(key)
        liquid = bool(quote and quote.bid_size >= qty * DEPTH_FRACTION)
        relief = held["risks"][key] - safe["risks"][key]
        return liquid, qty, relief, key

    for key in sorted(original, key=priority):
        low, high = sizes[key], original[key]["qty"]
        while low < high:
            mid = (low + high + 1) // 2
            positions[key]["qty"] = mid
            if utilization(proposed, quotes, target, components)["violations"]:
                high = mid - 1
            else:
                low = mid
        positions[key]["qty"] = low
    if utilization(proposed, quotes, limits, components)["violations"]:
        return sizes
    return {k: p["qty"] for k, p in positions.items()}


def assess(book, prices=None, market=None, quotes=None, *, reductions=True):
    quotes = quotes or {}
    limits = limits_for(book, market)
    keys = set(book["positions"]) | {k for k, o in book["orders"].items() if o["side"] == "BUY"}
    components, complete = groups(keys, prices)
    used = utilization(book, quotes, limits, components)
    reduce = []
    entry_reserve = 0
    if reductions and used["violations"] and book["positions"]:
        # Model cancelling pending buys first. Use the largest common fraction
        # that fits every limit, recomputing fixed DP charges at each integer size.
        clean = {**book, "orders": {}}
        low, high = 0.0, 1.0
        held = utilization(clean, quotes, limits, components)
        if not held["violations"]:
            sizes = {k: p["qty"] for k, p in clean["positions"].items()}
        else:
            # A minimum trim can leave nearly the entire risk budget in the old
            # portfolio. During the initial transition only, leave one trade's
            # share of the current budget free when a trim is already required.
            starting = not book.get("breakout_started") or book["breakout_started"] == book["last_session"]
            if (starting and held["planned_loss"] > limits["total_limit"]
                    and all(p.get("inherited") for p in book["positions"].values())):
                share = limits["total_limit"] * LIMITS_BPS["trade"] // LIMITS_BPS["total"]
                entry_reserve = min(share, limits["trade_limit"])
            target = {**limits, "total_limit": limits["total_limit"] - entry_reserve}
            for _ in range(21):
                mid = (low + high) / 2
                if utilization(clean, quotes, target, components, mid)["violations"]:
                    high = mid
                else:
                    low = mid
            sizes = _selective_sizes(clean, quotes, target, components, held, low)
        for key, pos in book["positions"].items():
            sell = pos["qty"] - sizes[key]
            if sell > 0:
                reduce.append({"key": key, "symbol": pos["symbol"], "qty": sell,
                               "value": sell * pos["mark"], "held": pos["qty"]})
    return {**limits, **used, "reductions": reduce, "entry_reserve": entry_reserve, "correlations_complete": complete,
            "groups": components}


def size_entry(book, quotes, prices, market, candidate, price, stop, tick):
    """Reserve the complete order before submission. Return a reason on every rejection."""
    key, sector = candidate.member.key, candidate.member.sector
    q = quotes[key]
    room = assess(book, prices, market, quotes, reductions=False)
    if room["violations"]:
        return 0, ", ".join(room["violations"]) + " over limit"
    if not room["market_known"] or not room["gross_limit"]:
        return 0, "Market risk blocks new exposure"
    if room["emergency"] or room["daily_halt"] or not room["available"]:
        return 0, "Portfolio loss limit"
    if price <= stop or stop <= 0:
        return 0, "Invalid protective stop"
    components, known = groups(set(room["risks"]) | {key}, prices)
    if not known:
        return 0, "Missing aligned 60-session returns"
    shared = sum(v for k, v in room["risks"].items() if components[k] == components[key])
    risk_limit = min(room["trade_limit"], room["available"], room["group_limit"] - shared)
    cash_limit = min(book["cash"] - room["pending_cash"], room["gross_limit"] - room["gross"],
                     room["sector_limit"] - room["sectors"].get(sector, 0), room["name_limit"],
                     int(candidate.daily_value))  # 1% of median daily rupee turnover, in paise
    low, high = 0, max(0, min(q.ask_size // 4, q.bid_size // 4, cash_limit // price))
    while low < high:
        qty = (low + high + 1) // 2
        if (buy_cost(price, qty, tariff=TARIFF) <= cash_limit
                and planned(price, stop, tick, qty, pending=True, quote=q, intraday=True) <= risk_limit):
            low = qty
        else:
            high = qty - 1
    return low, None if low else "Insufficient shared risk, liquidity or cash for one share"
