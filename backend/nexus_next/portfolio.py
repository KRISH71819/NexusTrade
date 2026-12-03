from datetime import timedelta
from hashlib import sha256
import math

from .domain import paise, utcstamp
from .execution.costs import buy_cost
from .journal import Event
from .risk import allowed_buy, buy_room, scale


def selected(snapshot, positions):
    held = [r for r in snapshot.rows if r.member.key in positions and r.rank <= 35][:20]
    kept = {r.member.key for r in held}
    return (
        held + [r for r in snapshot.rows if r.rank <= 20 and r.member.key not in kept]
    )[:20]


def limit_price(q, tick, sell):
    unit = max(1, paise(tick))
    raw = paise(q.bid if sell else q.ask)
    # Ten basis points of price protection, rounded away from the spread.
    return max(
        unit,
        (math.floor(raw * 0.999 / unit) if sell else math.ceil(raw * 1.001 / unit))
        * unit,
    )


def submit_intent(
    book, key, symbol, sector, delta, limit, expires, now, events, reason, tick=1
):
    if delta == 0 or key in book["orders"]:
        return
    token = sha256(
        f"{book['cadence']}:{utcstamp(now)}:{key}:{reason}".encode()
    ).hexdigest()[:24]
    book["orders"][key] = {
        "id": token,
        "key": key,
        "symbol": symbol,
        "sector": sector,
        "side": "SELL" if delta < 0 else "BUY",
        "qty": abs(delta),
        "remaining": abs(delta),
        "limit": limit,
        "tick": tick,
        "at": utcstamp(now),
        "expires": utcstamp(expires),
        "reason": reason,
        "last_quote": None,
    }
    events.append(Event.make("order", now, **book["orders"][key], status="submitted"))


def propose(book, snapshot, quotes, session, now, events):
    targets = selected(snapshot, book["positions"])
    keys = {r.member.key for r in targets} | set(book["positions"])
    if any(k not in quotes or not quotes[k].fresh(now) for k in keys):
        return False, "waiting for fresh quotes for targets and holdings"
    aim = min(0.05, 0.95 / 20) * scale(book) * book["equity"]
    target_qty, reasons = {}, []
    for r in targets:
        key, q = r.member.key, quotes[r.member.key]
        if (q.ask - q.bid) / q.bid > 0.005:
            target_qty[key] = book["positions"].get(key, {}).get("qty", 0)
            reasons.append(f"{r.member.symbol}: spread exceeds 50 bps")
            continue
        price = limit_price(q, r.member.tick, False)
        target_qty[key] = int(min(aim, r.daily_value * 100 * 0.01) // price)
    by_key = {r.member.key: r.member for r in snapshot.rows}
    expiry = min(
        session.opens + timedelta(minutes=45), session.closes - timedelta(minutes=15)
    )
    cash_left = book["cash"]
    planned_by_sector = {}
    gross = sum(p["mark"] * p["qty"] for p in book["positions"].values())
    gross_left = max(0, int(0.95 * scale(book) * book["equity"]) - gross)
    turnover_left = max(
        0,
        int(book["equity"] * (0.95 if not book["formed"] else 0.25))
        - book["daily_turnover"],
    )
    for key in sorted(
        keys,
        key=lambda k: (
            target_qty.get(k, 0) > book["positions"].get(k, {}).get("qty", 0),
            -next((r.score for r in targets if r.member.key == k), 0),
            k,
        ),
    ):
        m = by_key[key]
        owned = book["positions"].get(key, {}).get("qty", 0)
        delta = target_qty.get(key, 0) - owned
        q = quotes[key]
        price = limit_price(q, m.tick, delta < 0)
        if (
            owned
            and target_qty.get(key, 0)
            and abs(delta) * price < 0.0025 * book["equity"]
        ):
            continue
        if delta > 0:
            if not allowed_buy(book):
                continue
            sector_owned = sum(
                p["qty"] * p["mark"]
                for p in book["positions"].values()
                if p["sector"] == m.sector
            )
            sector_left = max(
                0,
                int(0.25 * book["equity"])
                - sector_owned
                - planned_by_sector.get(m.sector, 0),
            )
            room = min(
                cash_left,
                turnover_left,
                sector_left,
                gross_left,
                buy_room(book, key, m.sector),
            )
            delta = min(delta, room // price)
            while delta and buy_cost(price, delta) > room:
                delta -= 1
            cash_left -= buy_cost(price, delta)
            gross_left -= delta * price
            planned_by_sector[m.sector] = (
                planned_by_sector.get(m.sector, 0) + delta * price
            )
        elif delta < 0:
            delta = -min(-delta, turnover_left // price)
        turnover_left -= abs(delta) * price
        submit_intent(
            book,
            key,
            m.symbol,
            m.sector,
            delta,
            price,
            expiry,
            now,
            events,
            "scheduled allocation",
            max(1, paise(m.tick)),
        )
    return True, "; ".join(reasons) or (
        "target differences submitted"
        if book["orders"]
        else "within buffers, available cash or risk limits"
    )


def reductions(book, quotes, session, now, events):
    if book["control"] == "stopped" or not session.continuous(now):
        return
    severe = book["risk"] == "reduce_only"
    if not severe and scale(book) == 1.0:
        return
    for key, pos in book["positions"].items():
        q = quotes.get(key)
        if not q or not q.fresh(now):
            continue
        target_value = 0 if severe else book["equity"] * 0.95 / 40
        sell = pos["qty"] - int(target_value // pos["mark"])
        if sell > 0:
            tick = pos.get("tick", 1)
            submit_intent(
                book,
                key,
                pos["symbol"],
                pos["sector"],
                -sell,
                limit_price(q, tick / 100, True),
                session.closes - timedelta(minutes=15),
                now,
                events,
                "drawdown reduction",
                tick,
            )
