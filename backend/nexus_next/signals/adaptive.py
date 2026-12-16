"""One cash-only decision stream shared by monitoring, replay and the approved trial."""

from copy import deepcopy
from datetime import datetime, timedelta
from math import ceil, floor

from ..data.phases import exit_start
from ..domain import paise, utcstamp
from ..execution.costs import TARIFF, estimate, fees, impact_price
from ..execution.paper import cancel
from ..journal import Event
from ..portfolio import MAX_SPREAD_BPS, submit_intent
from ..protection import assess, intervene, planned, size_entry
from ..risk import allowed_buy
from .breakout import FIVE, SCAN_GRACE, plan_exit
from .entries import RULES, entry_deadline, objective, patient_limit, reject, time_fraction, trigger
from .prediction import features, predict

NAMES = {
    "breakout": "Opening high and VWAP cleared on unusual volume",
    "pullback": "VWAP pullback recovered above the prior five-minute high",
    "orb": "Reference opening range break",
    "vwap": "Reference close crossed above VWAP",
}


def fresh_disclosures(data, now):
    inputs = (data.get("swing") or {}).get("inputs", {})
    poll = inputs.get("last_poll")
    unavailable = inputs.get("coverage", {}).get("unavailable", ())
    return bool("NSE" not in unavailable and poll
                and timedelta(0) <= now - datetime.fromisoformat(poll) <= timedelta(minutes=30))


def afternoon(book, key, pos, bid, row, data, market, strength, prices, quotes, session, now, params):
    plan = pos["breakout"]
    if plan["sessions"] >= params["sessions"]:
        return "Intraday exit" if params["sessions"] == 1 else "Maximum holding period reached"
    calendar = data.get("calendar") or {}
    stamp = calendar.get("at")
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp)
    if (not calendar.get("tomorrow") or session.week_last or session.day.weekday() >= 4
            or not calendar.get("earnings_known") or not stamp
            or not timedelta(0) <= now - stamp <= timedelta(minutes=15) or not fresh_disclosures(data, now)
            or key in calendar.get("earnings", ())):
        return "Overnight calendar or event risk"
    if (not bid or not row or not strength or not market["valid"]
            or market["condition"] not in {"strong", "moderate"} or bid <= paise(row["vwap"])
            or strength["vs_sector"] <= 0 or strength["vs_index"] <= 0 or strength["sector"] <= 0):
        return "Insufficient closing strength or fresh data"
    q = quotes[key]
    if q.bid_size < 4 or q.ask_size < 4 or (q.ask - q.bid) * 10000 > MAX_SPREAD_BPS * q.bid:
        return "Insufficient closing liquidity"
    exit_value = impact_price(bid, pos["tick"], pos["qty"], q.bid_size, True) * pos["qty"]
    if exit_value - sum(fees(exit_value, True, tariff=TARIFF).values()) <= pos["cost"]:
        return "No net profit after delivery charges"
    previous = plan.get("carry_day")
    plan["carry_day"] = str(session.day)
    # Reserve the more adverse of the stop and the documented overnight gap scenario.
    changes = (prices or {}).get("rows", {}).get(key, {}).get("gaps_60", [])
    if len(changes) != 60:
        plan["carry_day"] = previous
        return "Overnight gap history unavailable"
    plan["gap_stop"] = max(0, floor(pos["mark"] * (1 + min(-0.02, min(changes)))))
    room = assess(book, prices, market, quotes, reductions=False)
    if (not room["correlations_complete"] or room["violations"] or room["overnight"] > room["overnight_limit"]):
        plan["carry_day"] = previous
        plan.pop("gap_stop", None)
        return "Overnight gap, exposure or shared risk budget"
    return None


def protect(book, data, quotes, prices, market, strengths, session, now, events, params, active, fresh):
    if not session.opens <= now < session.closes or book["control"] == "stopped":
        return
    day = str(session.day)
    closing = now >= exit_start(session)
    book["closing_risk"] = closing
    if active:
        intervene(book, fresh)
    if closing or not allowed_buy(book) or not book.get("entries_authorized") or not market.get("valid"):
        for key, order in list(book["orders"].items()):
            if order["side"] == "BUY":
                cancel(book, key, "Entry window or portfolio restriction", now, events)
    for key, pos in book["positions"].items():
        plan = pos.get("breakout")
        row = data.get("rows", {}).get(key)
        quote = quotes.get(key)
        bid = paise(quote.bid) if quote and quote.fresh(now) else None
        event = (data.get("swing") or {}).get("rows", {}).get(key, {}).get("event_block")
        reason = pos.get("exit_due")
        if active and book["risk"] == "reduce_only":
            reason = "Portfolio protection level reached"
        elif active and book["risk"] == "daily_halt":
            reason = "Daily loss intervention"
        elif event and (active or plan):
            reason = "Verified adverse disclosure"
        elif not reason and pos.get("inherited"):
            if (prices or {}).get("rows", {}).get(key, {}).get("below_two") or (
                    bid is not None and bid <= pos["inherited_stop"]):
                reason = "Inherited position risk exit"
        elif not reason and plan:
            if plan.get("last_session", pos.get("opened_session")) != day:
                if plan.get("carry_day") != str(session.prior):
                    reason = "Unfinished prior-session exit"
                plan["sessions"] = plan.get("sessions", 1) + 1
                plan["last_session"] = day
                plan.pop("gap_stop", None)
            if bid is not None and bid <= plan["stop"]:
                reason = "Breakout stop triggered"
            elif bid is not None and not plan.get("trailing_only") and bid >= plan["target"]:
                reason = "Breakout target reached"
            elif row and plan.get("setup") == "vwap" and row["close"] < row["vwap"]:
                reason = "Reference close crossed below VWAP"
            if bid is not None and bid >= plan["entry"] + plan["risk"]:
                plan["trail"] = True
            cutoff = data.get("cutoff")
            if (plan["trail"] and row and row.get("low_tail") and cutoff and cutoff <= now and
                    utcstamp(cutoff) > plan.get("trail_at", "")):
                tick = pos["tick"]
                plan["stop"] = max(plan["stop"], paise(row["low_tail"]) // tick * tick)
                plan["trail_at"] = utcstamp(cutoff)
                if bid is not None and bid <= plan["stop"]:
                    reason = "Trailing stop reached"
            if closing and not reason:
                carried = plan.get("carry_day") == day
                if not active or not book.get("entries_authorized") or not fresh:
                    reason = "Overnight approval or risk inputs unavailable"
                else:
                    reason = afternoon(book, key, pos, bid, row, data, market, strengths.get(key),
                                       prices, quotes, session, now, params)
                if not reason and not carried:
                    events.append(Event.make("signal_carry", now, key=key, symbol=pos["symbol"],
                                             sessions=plan["sessions"], reason="Profitable, strong and inside gap budget"))
        if reason:
            plan_exit(book, key, pos, reason, session, now, events)
        pos["decision"] = reason or ("Waiting for a fresh bid" if bid is None else
                                    "Inherited stop intact" if pos.get("inherited") else
                                    "Overnight checks passed" if closing else
                                    "Trailing stop active" if plan and plan.get("trail") else "Protective stop intact")
    if not active or not fresh or book["risk"] != "normal":
        return
    summary = assess(book, prices, market, quotes)
    if summary["violations"]:
        for key, order in list(book["orders"].items()):
            if order["side"] == "BUY":
                cancel(book, key, "Shared risk limit", now, events)
        # Never stack another wave of reductions while earlier sells remain outstanding.
        if any(o["side"] == "SELL" for o in book["orders"].values()):
            return
        inherited = any(p.get("inherited") for p in book["positions"].values())
        reason = "Proportional risk reduction" if inherited else "Targeted risk reduction"
        for item in summary["reductions"]:
            key = item["key"]
            pos = book["positions"][key]
            submit_intent(book, key, pos["symbol"], pos["sector"], -item["qty"], pos["tick"],
                          session.closes, now, events, reason, pos["tick"])
            pos["decision"] = reason


def detect(book, key, row, cutoff, config):
    seen = book.setdefault("prior_breakouts", {})
    setup = config["setup"]
    previous = row.get("prior_vwap")
    cross = previous and row["prior_close"] <= previous and row["close"] > row["vwap"]
    if setup == "vwap":
        return "vwap" if cross else None
    if setup == "orb":
        return "orb" if row["close"] > row["high"] else None
    breakout = row["close"] > max(row["high"], row["vwap"]) and row["relative"] >= 1.5
    pullback = (
        key in seen and previous and seen[key] <= utcstamp(cutoff - 2 * FIVE)
        and previous * 0.995 <= row["prior_low"] <= previous * 1.002
        and row["prior_close"] >= previous * 0.997
        and row["close"] > max(row["vwap"], row["prior_high"])
    )
    if breakout:
        seen.setdefault(key, utcstamp(cutoff))
    if pullback and setup in ("pullback", "both"):
        return "pullback"
    if breakout and setup in ("breakout", "both"):
        return "breakout"
    return None


def evaluate_entry(candidate, row, strength, market, q, setup, now, session, params, model):
    rule = params.get("entry", "baseline")
    filters = RULES[rule]
    patient = "patient" in filters
    tick = max(1, paise(candidate.member.tick))
    limit = floor(paise(row["close"] * 1.0015) / tick) * tick
    if patient and q and q.fresh(now):
        limit = patient_limit(q, tick, limit)
    low = row["low"] if setup in ("breakout", "orb") else row["low_tail"]
    stop = max(tick, floor(paise(low) / tick) * tick)
    risk = limit - stop
    remaining = exit_start(session) - now
    fraction = time_fraction(session, now)
    values = features(candidate, row, strength, market, setup, fraction=fraction, quote=q)
    raw, reliability = predict(values, risk / max(tick, limit), str(session.day), model, ridge=params["ridge"])
    gross = objective(raw, filters, fraction, fitted=params["ridge"])
    facts = {
        "entry": limit, "stop": stop, "tick": tick, "target": None if params["exit"] == "trail" else limit + 2 * risk,
        "expected_gross": gross, "raw_objective": raw, "entry_rule": rule,
        "forecast": "ridge" if params["ridge"] else "time-adjusted objective" if "clock" in filters else "rule objective",
        "seconds_left": int(remaining.total_seconds()), "execution": "patient" if patient else "standard",
        "cost_multiple": 3 if "cost" in filters else 2,
        "reliability": reliability, "features": values, "strength": strength,
        "cost_paise": None, "risk_paise": None, "expected_net": None, "net_per_risk": None,
    }
    if not q or not q.fresh(now) or q.at < session.opens or min(q.bid_size, q.ask_size) < 4:
        return facts, "Missing fresh executable depth"
    if risk <= 0 or stop >= paise(q.bid):
        return facts, "Invalid protective stop"
    if (q.ask - q.bid) * 10_000 > MAX_SPREAD_BPS * q.bid:
        return facts, "Spread too wide"
    if (not q.upper or not q.lower or paise(q.upper) < limit or paise(q.lower) >= stop):
        return facts, "Price bands unavailable or restrictive"
    if not patient and impact_price(paise(q.ask), tick, 1, q.ask_size, False) > limit:
        return facts, "Ask moved above the entry limit"
    if setup not in ("vwap", "orb") and (strength["vs_index"] <= 0 or strength["vs_sector"] <= 0):
        return facts, "Stock did not outperform both sector and index"
    if setup == "pullback" and (strength["sector"] <= 0 or market["move"] <= 0
                                or market["condition"] in ("weak", "stress")):
        return facts, "Market or sector did not confirm recovery"
    return facts, reject(filters, setup, row, strength, remaining, market=market, quote=q,
                         elapsed=now - session.opens)


def economics(facts, q, qty):
    limit, tick, stop = facts["entry"], facts["tick"], facts["stop"]
    risk = planned(limit, stop, tick, qty, pending=True, quote=q, intraday=True)
    costs = estimate(q, qty, tick)
    expected = round(facts["expected_gross"] * limit * qty)
    facts.update(cost_paise=costs, risk_paise=risk, expected_net=(expected - costs) / (limit * qty),
                 expected_net_paise=expected - costs, net_per_risk=(expected - costs) / max(1, risk))
    multiple = facts.get("cost_multiple", 2)
    if expected < multiple * costs or expected <= 0:
        return "Expected move does not cover " + ("twice" if multiple == 2 else "three times") + " estimated costs"
    if facts.get("execution") != "patient" and impact_price(paise(q.ask), tick, qty, q.ask_size, False) > limit:
        return "Insufficient depth within the price limit"
    return None


def scan(book, data, snapshot, prices, quotes, session, now, events, issues, params, market, strengths,
         *, model=None, monitor_only=True):
    cutoff = data.get("cutoff")
    if not cutoff or cutoff < session.opens + 4 * FIVE or cutoff > now or now >= exit_start(session):
        return
    stamp, day = utcstamp(cutoff), str(session.day)
    if stamp <= book.get("breakout_scan", ""):
        return
    rows = data.get("rows", {})
    universe = snapshot.rows if snapshot else []
    covered = sum(c.member.key in rows and rows[c.member.key]["relative"] > 0 for c in universe)
    problems = list(issues)
    if not market["valid"]:
        problems.append("Missing current index or aligned sector data")
    if covered < ceil(0.90 * len(universe)):
        problems.append("Incomplete five-minute bars or same-time volume history")
    if now - cutoff >= SCAN_GRACE:
        problems.append("Signal cutoff missed")
    if problems and now - cutoff < SCAN_GRACE:
        return
    book["breakout_scan"] = stamp
    if problems:
        book["breakout_status"] = ", ".join(problems)
        events.append(Event.make("signal_scan", now, cutoff=stamp, covered=covered,
                                 eligible=len(universe), status="incomplete", issues=problems))
        return
    proposed = []
    for candidate in universe:
        key = candidate.member.key
        row, strength = rows.get(key), strengths.get(key)
        if not row or not strength or row["relative"] <= 0:
            continue
        setup = detect(book, key, row, cutoff, params)
        attempt = f"{key}/{setup}"
        if (not setup or book["breakout_attempts"].get(attempt) == day or key in book["positions"]
                or key in book["orders"] or book.get("entered", {}).get(key) == day):
            continue
        book["breakout_attempts"][attempt] = day
        q = quotes.get(key)
        facts, reason = evaluate_entry(candidate, row, strength, market, q, setup, now, session, params, model)
        facts.update(key=key, symbol=candidate.member.symbol, setup=setup, signal_at=stamp,
                     candle_at=row["candle_at"], relative_volume=round(row["relative"], 3),
                     rationale=NAMES[setup], condition=market["condition"])
        if q and q.fresh(now) and q.ask_size >= 4 and q.bid_size >= 4 and facts["stop"] < facts["entry"]:
            indicative = max(1, min(q.ask_size // 4, q.bid_size // 4, int(candidate.daily_value) // facts["entry"],
                                    book["equity"] // 20 // facts["entry"]))
            facts["estimate_qty"] = indicative
            economics(facts, q, indicative)
        if (data.get("swing") or {}).get("rows", {}).get(key, {}).get("event_block"):
            reason = "Verified disclosure blocks new buys"
        elif key in (data.get("calendar") or {}).get("earnings", ()):
            reason = "Imminent earnings"
        elif not fresh_disclosures(data, now):
            reason = "Verified disclosure feed unavailable or stale"
        elif not allowed_buy(book):
            reason = "Portfolio risk or operator control blocks buys"
        if not reason:
            qty, reason = size_entry(book, quotes, prices, market, candidate, facts["entry"], facts["stop"], facts["tick"])
            if qty:
                facts["estimate_qty"] = qty
                reason = economics(facts, q, qty)
        proposed.append((candidate, facts, reason))
    proposed.sort(key=lambda x: (-(x[1]["net_per_risk"] or 0), x[0].rank, x[1]["key"]))
    # Reserve hypothetical orders in a throwaway copy to make monitoring match live sizing.
    work = deepcopy(book) if monitor_only else book
    filters = RULES[params.get("entry", "baseline")]
    expiry = entry_deadline(session, now, cutoff, filters)
    for candidate, facts, reason in proposed:
        key = facts["key"]
        qty = None
        if not reason and expiry <= now:
            reason = "No time remaining for a fresh fill"
        if not reason:
            qty, reason = size_entry(work, quotes, prices, market, candidate, facts["entry"], facts["stop"], facts["tick"])
            if qty:
                facts["estimate_qty"] = qty
                reason = economics(facts, quotes[key], qty)
        if not reason:
            submit_intent(work, key, facts["symbol"], candidate.member.sector, qty, facts["entry"],
                          expiry, now, [] if monitor_only else events, facts["rationale"], facts["tick"],
                          breakout={"stop": facts["stop"], "cutoff": stamp, "setup": facts["setup"],
                                    "entry_rule": facts["entry_rule"],
                                    "confirm_bid": paise(trigger(rows[key], facts["setup"])) if "hold" in filters else 0,
                                    "trailing_only": params["exit"] == "trail", "features": facts["features"]})
            work.setdefault("entered", {})[key] = day
        events.append(Event.make(
            "signal", now, **facts, quantity=qty if not reason else None, expires=utcstamp(expiry),
            reason=reason, order_id=work["orders"][key]["id"] if not reason and not monitor_only else None,
            status="skipped" if reason else "observed" if monitor_only else "submitted",
        ))
    events.append(Event.make("signal_scan", now, cutoff=stamp, covered=covered, eligible=len(universe),
                             signals=len(proposed), status="scanned", condition=market["condition"],
                             cap=market["cap"], breadth=market["breadth"]))
    book["breakout_status"] = f"{len(proposed)} signals in latest scan"
    book["breakout_valid_scans"] = book.get("breakout_valid_scans", 0) + 1
