"""Exchange-anchored opening-range signals and paper position management."""

from datetime import datetime, timedelta
from math import ceil, floor
from statistics import median, stdev

from ..data.upstox import INDEX
from ..domain import IST, IntradayBar, paise, utcstamp
from ..execution.costs import buy_cost, fees
from ..execution.paper import cancel
from ..journal import Event
from ..portfolio import MAX_SPREAD_BPS, submit_intent
from ..risk import allocation_limits, allowed_buy, buy_room, scale

BREAKOUT = "opening-range-breakout-v1"
MINUTE = timedelta(minutes=1)
FIVE = 5 * MINUTE
SCAN_GRACE = timedelta(seconds=45)


def from_rows(rows):
    result = []
    for row in rows:
        try:
            result.append(IntradayBar(at=datetime.fromisoformat(row[0]), open=row[1],
                                      high=row[2], low=row[3], close=row[4], volume=row[5]))
        except (IndexError, TypeError, ValueError):
            continue
    return result


def history_profile(rows, session):
    days = {}
    for bar in from_rows(rows):
        local = bar.at.astimezone(IST)
        if local.date() <= session.prior:
            days.setdefault(local.date(), {})[local.time()] = bar
    # Short special sessions (for example Muhurat) have a different clock.
    # Require twenty comparable openings rather than filling a gap with zero.
    comparable = [d for d in sorted(days) if session.opens.astimezone(IST).time() in days[d]][-20:]
    profile = {}
    for day in comparable:
        for offset in range(0, 375, 5):
            t = (session.opens + offset * MINUTE).astimezone(IST).time()
            if t in days[day]:
                profile.setdefault(str(offset), []).append(days[day][t].volume)
    ranges = []
    for day in comparable:
        times = [(session.opens + i * FIVE).astimezone(IST).time() for i in range(3)]
        if all(t in days[day] for t in times):
            bars = [days[day][t] for t in times]
            ranges.append((max(b.high for b in bars) - min(b.low for b in bars)) / bars[0].open)
    return {
        "days": [str(day) for day in comparable],
        "volume": {k: median(v) for k, v in profile.items() if len(v) == 20 and median(v) > 0},
        "range": median(ranges) if len(ranges) == 20 else 0,
    }


def session_view(session, now, candles, profiles, prices, index, swing, calendar):
    elapsed = (now - session.opens) // FIVE
    if elapsed < 1 or now >= session.closes:
        return {}
    cutoff = session.opens + elapsed * FIVE
    minutes = int((cutoff - session.opens) // MINUTE)
    offsets = [session.opens + i * MINUTE for i in range(minutes)]
    rows = {}
    for key, source in candles.items():
        if not all(t in source for t in offsets):
            continue
        bars = [source[t] for t in offsets]
        opening = bars[:15]
        current = bars[-5:]
        volume = sum(b.volume for b in bars)
        if volume <= 0:
            continue
        profile = profiles.get(key, {})
        typical = profile.get("volume", {}).get(str(minutes - 5), 0)
        prior = bars[-10:-5] or current
        previous_volume = volume - sum(b.volume for b in current)
        previous_value = sum((b.high + b.low + b.close) / 3 * b.volume for b in bars[:-5])
        rows[key] = {
            "high": max(b.high for b in opening),
            "low": min(b.low for b in opening),
            "close": current[-1].close,
            "open": bars[0].open,
            "prior_close": prior[-1].close,
            "prior_high": max(b.high for b in prior),
            "prior_low": min(b.low for b in prior),
            "prior_vwap": previous_value / previous_volume if previous_volume else None,
            "bar_low": min(b.low for b in current),
            "vwap": (previous_value + sum((b.high + b.low + b.close) / 3 * b.volume for b in current)) / volume,
            "relative": sum(b.volume for b in current) / typical if typical else 0,
            "low_tail": min(b.low for b in bars[-10:]),
            "typical_range": profile.get("range", 0),
            "close_at": utcstamp(cutoff),
            "candle_at": utcstamp(cutoff - FIVE),
        }
    returns = (prices or {}).get("index_returns", [])
    volatility_scale = min(1.0, stdev(returns) / max(stdev(returns[-10:]), 1e-5)) if len(returns) >= 60 else 0
    breadth = (prices or {}).get("breadth")
    mark = index.get(INDEX)
    live_index = mark[1] if mark and timedelta(0) <= now - mark[0] <= timedelta(seconds=20) else None
    return {
        "cutoff": cutoff, "rows": rows, "breadth": breadth,
        "risk_scale": volatility_scale * min(1, 2 * breadth) if breadth is not None else 0,
        "swing": swing, "index": live_index, "calendar": calendar,
        "index_at": mark[0] if mark else None,
    }


def plan_exit(book, key, pos, reason, session, now, events):
    current = book["orders"].get(key)
    if current and current["side"] == "SELL" and current["reason"] == reason:
        return
    if current:
        cancel(book, key, reason, now, events)
    pos["exit_due"] = reason
    tick = pos.get("tick", 1)
    submit_intent(book, key, pos["symbol"], pos["sector"], -pos["qty"], tick,
                  session.closes, now, events, reason, tick)


def protect(book, data, quotes, snapshot, prices, session, now, events):
    if not session.opens <= now < session.closes or book["control"] == "stopped":
        return
    day = str(session.day)
    market_rows = data.get("rows", {})
    for key, pos in book["positions"].items():
        plan = pos.get("breakout")
        row = market_rows.get(key)
        q = quotes.get(key)
        bid = paise(q.bid) if q and q.fresh(now) else None
        if reason := pos.get("exit_due"):
            plan_exit(book, key, pos, reason, session, now, events)
            continue
        if not plan:
            if not pos.get("inherited"):
                continue
            below = (prices or {}).get("rows", {}).get(key, {}).get("below_two")
            if below or (bid is not None and bid <= pos["inherited_stop"]):
                plan_exit(book, key, pos, "Inherited position risk exit", session, now, events)
            continue
        existing = book["orders"].get(key)
        if existing and existing["side"] == "SELL" and not existing.get("disclosure_incident"):
            continue
        reason = None
        if bid is not None and bid >= plan["target"]:
            reason = "Breakout target reached"
        elif bid is not None and bid <= plan["stop"]:
            reason = "Breakout stop triggered"
        if not reason and bid is not None and bid >= plan["entry"] + plan["risk"]:
            plan["trail"] = True
        if not reason and row and plan.get("trail"):
            # A freshly calculated stop can only act on a subsequent executable quote.
            plan["stop"] = max(plan["stop"], min(plan["target"] - pos["tick"], paise(row["low_tail"])))
        if not reason and now >= session.closes - 3 * FIVE:
            if pos["opened_session"] != day:
                reason = "One-session carry expired"
            elif plan.get("carry_day") != day:
                verified = data.get("swing") or {}
                blocked = verified.get("rows", {}).get(key, {}).get("event_block")
                calendar = data.get("calendar", {})
                eligible = (
                    bid is not None and row and snapshot and not blocked
                    and verified
                    and calendar.get("tomorrow") and calendar.get("earnings_known")
                    and key not in calendar.get("earnings", ())
                    and data.get("index", 0) is not None
                    and data.get("index", 0) > snapshot.index_close
                    and bid > paise(row["vwap"])
                    and bid * pos["qty"] - sum(fees(bid * pos["qty"], True).values()) > pos["cost"]
                )
                if eligible:
                    plan["carry_day"] = day
                    events.append(Event.make("signal_carry", now, key=key, symbol=pos["symbol"]))
                else:
                    reason = "Closing exit"
        if not reason and plan.get("carry_day") == day and now >= session.closes - 3 * FIVE:
            if (data.get("swing") or {}).get("rows", {}).get(key, {}).get("event_block"):
                reason = "Verified disclosure invalidated carry"
        if reason:
            plan_exit(book, key, pos, reason, session, now, events)


def scan(book, data, snapshot, quotes, session, now, events, issues, *, monitor_only=False):
    cutoff = data.get("cutoff")
    if not cutoff or cutoff < session.opens + 4 * FIVE or now >= session.closes - 3 * FIVE or cutoff > now:
        return
    stamp = utcstamp(cutoff)
    if stamp <= book.get("breakout_scan", ""):
        return
    rows = data["rows"]
    ranked = (data.get("swing") or {}).get("snapshot") or snapshot
    universe = ranked.rows if ranked else []
    covered = sum(r.member.key in rows and rows[r.member.key]["relative"] > 0 for r in universe)
    if not issues and covered < ceil(0.90 * len(universe)) and now - cutoff < SCAN_GRACE:
        return
    book["breakout_scan"] = stamp
    day = str(session.day)
    if issues or covered < ceil(0.90 * len(universe)) or now - cutoff >= SCAN_GRACE:
        book["breakout_status"] = "Market inputs incomplete or scan arrived late"
        events.append(Event.make("signal_scan", now, cutoff=stamp, covered=covered,
                                 eligible=len(universe), status="incomplete", issues=issues))
        return
    picks = {r.member.key for r in universe[:35]} | set(book["positions"])
    liquid = sorted(universe, key=lambda r: (-rows.get(r.member.key, {}).get("relative", 0), r.rank))
    picks.update(r.member.key for r in liquid[:20])
    blocked = (data.get("swing") or {}).get("rows", {})
    candidates = 0
    for candidate in liquid:
        member = candidate.member
        key = member.key
        row = rows.get(key)
        if key not in picks or not row:
            continue
        reversion = data.get("offline_vwap")
        triggered = (row["close"] <= row["vwap"] * 0.996 if reversion else
                     row["close"] > max(row["high"], row["vwap"]) and row["relative"] >= 1.5)
        if not triggered:
            continue
        if book["breakout_attempts"].get(key) == day or key in book["positions"]:
            continue
        candidates += 1
        book["breakout_attempts"][key] = day
        q = quotes.get(key)
        reason = "Verified disclosure blocks new buys" if blocked.get(key, {}).get("event_block") else None
        slots, target, _ = allocation_limits(book)
        pending = [o for o in book["orders"].values() if o["side"] == "BUY"]
        size = limit = stop = None
        expiry = min(cutoff + FIVE, session.closes - 3 * FIVE)
        if not reason and not allowed_buy(book):
            reason = "Portfolio risk blocks new entries"
        elif not reason and len(book["positions"]) + len(pending) >= slots:
            reason = "Position slots are full"
        elif not reason and (not q or not q.fresh(now) or (q.ask - q.bid) * 10_000 > MAX_SPREAD_BPS * q.bid):
            reason = "Executable quote missing or spread too wide"
        elif not reason:
            tick = max(1, paise(member.tick))
            limit = floor(paise(row["close"] * 1.001) / tick) * tick
            stop = floor(paise(row["close"] * 0.9965 if reversion else row["low"]) / tick) * tick
            room = min(target, buy_room(book, key, member.sector), int(candidate.daily_value),
                       q.ask_size // 4 * limit)
            if pending:
                reserved = sum(buy_cost(o["limit"], o["remaining"]) for o in pending)
                sector = sum(o["limit"] * o["remaining"] for o in pending if o["sector"] == member.sector)
                room = min(room, book["cash"] - reserved, buy_room(book, key, member.sector) - sector)
            loss = limit - stop
            drawdown = min(1.0, book["equity"] / max(book["peak"], 1)) ** 2
            budget = target * row["typical_range"] * data["risk_scale"] * drawdown * scale(book)
            costs = sum(fees(limit, False).values()) + sum(fees(stop, True, False).values())
            dp = sum(fees(stop, True).values()) - sum(fees(stop, True, False).values())
            size = max(0, min(room // max(limit, 1), int(max(0, budget - dp) // max(1, loss + costs))))
            while size and buy_cost(limit, size) > room:
                size -= 1
            if not size or loss <= 0:
                reason = "Risk or allocation budget did not cover one share"
            elif ceil(paise(q.ask) * 1.0005 / tick) * tick > limit:
                reason = "Ask moved above the maximum entry"
            elif not monitor_only:
                submit_intent(book, key, member.symbol, member.sector, size, limit,
                              expiry, now, events, "Volume-confirmed opening breakout",
                              tick, breakout={"stop": stop, "cutoff": stamp,
                                              **({"target": paise(row["vwap"])} if reversion else {})})
        events.append(Event.make(
            "signal", now, key=key, symbol=member.symbol, signal_at=stamp,
            candle_at=row["candle_at"], relative_volume=round(row["relative"], 3),
            entry=limit, stop=stop, target=(paise(row["vwap"]) if reversion else
                                           limit + 2 * (limit - stop)) if limit and stop else None,
            quantity=size if not reason else None, expires=utcstamp(expiry), reason=reason,
            order_id=book["orders"].get(key, {}).get("id") if not reason else None,
            status="skipped" if reason else "observed" if monitor_only else "submitted",
        ))
    events.append(Event.make("signal_scan", now, cutoff=stamp, covered=covered,
                             eligible=len(universe), signals=candidates, status="scanned"))
    book["breakout_status"] = f"{candidates} signals in latest scan"
    book["breakout_valid_scans"] = book.get("breakout_valid_scans", 0) + 1
