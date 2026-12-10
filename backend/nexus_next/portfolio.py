from datetime import timedelta
from hashlib import sha256
import math

from .domain import paise, utcstamp
from .execution.costs import buy_cost
from .journal import Event
from .risk import MAX_POSITIONS, allocation_limits, allowed_buy, buy_room, scale

ENTRY_RANK, RETENTION_RANK = 20, 35
MAX_SPREAD_BPS, REBALANCE_BUFFER_BPS = 50, 25


def selected(snapshot, positions):
    held = [
        r
        for r in snapshot.rows
        if r.member.key in positions and r.rank <= RETENTION_RANK
    ][:MAX_POSITIONS]
    kept = {r.member.key for r in held}
    return (
        held
        + [
            r
            for r in snapshot.rows
            if r.rank <= ENTRY_RANK and r.member.key not in kept
        ]
    )[:MAX_POSITIONS]


def minimum_swing_hold(position, days):
    opened = position.get("opened_session")
    return bool(opened and sum(day >= opened for day in days) < 5)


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
    book, key, symbol, sector, delta, limit, expires, now, events, reason, tick=1,
    *, disclosure_incident=None, breakout=None,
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
    if disclosure_incident:
        book["orders"][key]["disclosure_incident"] = disclosure_incident
    if breakout:
        book["orders"][key]["breakout"] = breakout
    events.append(Event.make("order", now, **book["orders"][key], status="submitted"))


def propose(book, snapshot, quotes, session, now, events, *, trace=None, swing=None, expires=None):
    pool = swing["targets"] if swing else selected(snapshot, book["positions"])
    slots, target, _ = allocation_limits(book)
    aim = int(target * scale(book))
    targets, unaffordable = [], []
    if slots == MAX_POSITIONS:
        targets = pool
    else:
        protected = {
            key for key, position in book["positions"].items()
            if swing and minimum_swing_hold(position, swing["days"])
        }
        for row in pool:
            key = row.member.key
            if len(targets) >= slots and key not in protected:
                continue
            quote = quotes.get(key)
            if key not in book["positions"] and quote and quote.fresh(now):
                price = limit_price(quote, row.member.tick, False)
                budget = min(aim, row.daily_value * 100 * 0.01)
                if buy_cost(price, 1) > budget:
                    unaffordable.append({
                        "key": key, "symbol": row.member.symbol, "rank": row.rank,
                        "entry_block": "One share plus estimated charges exceeds the position budget",
                    })
                    continue
            targets.append(row)
    target_keys = {r.member.key for r in targets}
    keys = target_keys | set(book["positions"])
    candidates = {r.member.key: r for r in snapshot.rows}
    stale = sorted(k for k in keys if k not in quotes or not quotes[k].fresh(now))
    if trace is not None:
        trace.update(
            session=str(session.day),
            cutoff=str(snapshot.prior),
            source=snapshot.source,
            expected=snapshot.expected,
            eligible=len(snapshot.rows),
            selected=len(targets),
            risk_scale=scale(book),
            cash=book["cash"],
            equity=book["equity"],
            entry_rank=ENTRY_RANK,
            retention_rank=RETENTION_RANK,
            max_positions=slots,
            target_position_paise=aim,
            entry_exclusions=unaffordable,
            spread_limit_bps=MAX_SPREAD_BPS,
            rebalance_buffer_bps=REBALANCE_BUFFER_BPS,
            blockers=[candidates[k].member.symbol for k in stale],
            rows=[],
        )
        if swing:
            trace.update(
                strategy=swing["version"],
                evidence_cutoff=swing["cutoff"],
                swing_ranks=[[row.member.key, row.score] for row in snapshot.rows],
                market=swing["market"],
                inputs=swing["inputs"],
                entry_exclusions=unaffordable + [
                    {"key": row.member.key, "symbol": row.member.symbol,
                     "rank": row.rank, **swing["rows"][row.member.key]}
                    for row in snapshot.rows[:35]
                    if swing["rows"][row.member.key]["entry_block"]
                ],
            )
    if stale:
        return False, "waiting for fresh quotes for targets and holdings"
    target_qty, reasons, wide = {}, [], set()
    for r in targets:
        key, q = r.member.key, quotes[r.member.key]
        if (q.ask - q.bid) / q.bid > MAX_SPREAD_BPS / 10_000:
            target_qty[key] = book["positions"].get(key, {}).get("qty", 0)
            wide.add(key)
            reasons.append(f"{r.member.symbol}: spread exceeds 50 bps")
            continue
        price = limit_price(q, r.member.tick, False)
        qty = int(min(aim, r.daily_value * 100 * 0.01) // price)
        if swing:
            owned = book["positions"].get(key, {}).get("qty", 0)
            if qty > owned:
                factor = 0 if swing["rows"][key]["entry_block"] else swing["market"]["buy_scale"]
                qty = owned + int((qty - owned) * factor)
        target_qty[key] = qty
    expiry = expires or session.review_closes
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
            -candidates[k].score if k in target_keys else 0,
            k,
        ),
    ):
        candidate = candidates[key]
        m = candidate.member
        owned = book["positions"].get(key, {}).get("qty", 0)
        delta = target_qty.get(key, 0) - owned
        q = quotes[key]
        price = limit_price(q, m.tick, delta < 0)
        detail = {
            "key": key,
            "rank": candidate.rank,
            "symbol": m.symbol,
            "sector": m.sector,
            "selection": ("retain" if owned else "entry")
            if key in target_keys
            else "exit",
            "owned": owned,
            "target": target_qty.get(key, 0),
            "spread_bps": round(10_000 * (q.ask - q.bid) / q.bid, 2),
            "quote_at": utcstamp(q.at),
            "limit": price,
            "qty": 0,
            "order_id": None,
            "action": "hold",
            "reason": "Spread exceeded the entry limit"
            if key in wide
            else "Already at target",
        }
        if swing:
            detail["signals"] = swing["rows"][key]
            if key not in target_keys and owned:
                detail["exit_signal"] = (
                    "Two closes below the 50-day average"
                    if detail["signals"]["below_two"] else "Outside the retention rank"
                )
            elif detail["signals"]["entry_block"] and not delta:
                detail["reason"] = detail["signals"]["entry_block"]
        if (
            key in target_keys
            and not owned
            and not detail["target"]
            and key not in wide
            and (not swing or not swing["rows"][key]["entry_block"])
        ):
            detail["reason"] = "Target budget did not cover one share"
        if trace is not None:
            trace["rows"].append(detail)
        if (
            owned
            and target_qty.get(key, 0)
            and abs(delta) * price < REBALANCE_BUFFER_BPS / 10_000 * book["equity"]
        ):
            if delta:
                detail["reason"] = "Share change was inside the rebalance buffer"
            continue
        requested = abs(delta)
        constraint = None
        if delta > 0:
            if not allowed_buy(book):
                detail["reason"] = "New buys were halted by portfolio controls"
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
            limits = {
                "Available cash": cash_left,
                "Session turnover": turnover_left,
                "Sector headroom": sector_left,
                "Portfolio exposure": gross_left,
                "Existing position and portfolio limits": buy_room(book, key, m.sector),
            }
            constraint = min(limits, key=limits.__getitem__)
            room = limits[constraint]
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
            constraint = "Session turnover"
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
        if abs(delta) < requested:
            detail["reason"] = f"{constraint} limited the requested share change"
        elif delta:
            detail["reason"] = "Move toward the ranked allocation"
        if delta and key in book["orders"]:
            order = book["orders"][key]
            detail.update(
                order_id=order["id"], action=order["side"].lower(), qty=order["qty"]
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
        _, target, _ = allocation_limits(book)
        target_value = 0 if severe else target * scale(book)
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
