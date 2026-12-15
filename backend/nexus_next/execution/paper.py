import math
from datetime import datetime, timedelta
from functools import partial

from ..data.phases import continuous_end
from ..domain import paise, utcstamp
from ..journal import Event
from ..protection import assess
from ..risk import allocation_limits, allowed_buy, buy_room
from ..signals.entries import RULES
from .costs import DEPTH_FRACTION, INTRADAY_VERSION, LATENCY_MS, TARIFF, VERSION, buy_cost, fees, impact_price


def cancel(book, key, reason, now, events):
    order = book["orders"].pop(key)
    events.append(Event.make("order", now, **order, status="cancelled", detail=reason))


def fill_charges(book, order, pos, turnover, qty, day):
    sell = order["side"] == "SELL"
    current_tariff = book.get("tariff") == TARIFF
    if book.get("cadence") != "signals" and not current_tariff:
        return fees(turnover, sell, order["qty"] == order["remaining"]), VERSION
    calculate = partial(fees, tariff=TARIFF if current_tariff else VERSION)
    lot = pos.get("opening_trade") if pos else None
    same_day = bool(sell and lot and pos["opened_session"] == day)
    before = order.get("turnover", 0)
    order["turnover"] = before + turnover
    dp_keys = book.setdefault("delivery_sales", {})
    dp_date = dp_keys.get(order["key"])
    first_instruction = sell and not same_day and (dp_date != day or bool(before and order.get("paid_dp")))
    if first_instruction:
        dp_keys[order["key"]] = day
        order["paid_dp"] = True
    current = calculate(before + turnover, sell, first_instruction, intraday=same_day)
    prior = calculate(before, sell, first_instruction and bool(before), intraday=same_day)
    charges = {key: value - prior[key] for key, value in current.items()}
    if same_day:
        matched = round(lot["value"] * qty / pos["qty"])
        provisional = round(lot["fees"] * qty / pos["qty"])
        matched_before = lot.get("matched", 0)
        buy_total = sum(calculate(matched_before + matched, False, intraday=True).values())
        buy_before = sum(calculate(matched_before, False, intraday=True).values())
        charges["buy_reclassification"] = buy_total - buy_before - provisional
        lot["value"] -= matched
        lot["fees"] -= provisional
        lot["matched"] = matched_before + matched
        return charges, INTRADAY_VERSION + ("-v2" if current_tariff else "")
    return charges, TARIFF if current_tariff else VERSION


def apply_fill(book, order, price, qty, day, mark):
    """Account for one simulated or confirmed broker fill. Never infer a fill from an ack."""
    key, tick = order["key"], order["tick"]
    sell = order["side"] == "SELL"
    pos = book["positions"].get(key)
    current_tariff = book.get("tariff") == TARIFF
    if (not 0 < qty <= order["remaining"] or price <= 0 or
            (sell and (not pos or pos["qty"] < qty))):
        raise ValueError("Fill exceeds the reconciled quantity")
    turnover = price * qty
    charges, tariff = fill_charges(book, order, pos, turnover, qty, day)
    total_fee = sum(charges.values())
    origin = (pos or {}).get("origin", "inherited" if (pos or {}).get("inherited") else
                              order.get("breakout", {}).get("setup", "legacy"))
    realized = 0
    if sell:
        old_qty = pos["qty"]
        basis = round(pos["cost"] * qty / old_qty)
        pos["cost"] -= basis
        realized = turnover - total_fee - basis
        if current_tariff:
            ledger = book.setdefault("realized", {})
            ledger[origin] = ledger.get(origin, 0) + realized
        pos["qty"] -= qty
        book["cash"] += turnover - total_fee
        if pos["qty"] == 0:
            del book["positions"][key]
    else:
        if pos is None:
            pos = {
                "symbol": order["symbol"],
                "sector": order["sector"],
                "tick": tick,
                "qty": 0,
                "cost": 0,
                "mark": mark,
                "opened_session": day,
                **({"origin": origin} if current_tariff else {}),
            }
            book["positions"][key] = pos
        if intent := order.get("breakout"):
            old = pos.get("breakout")
            entry = round((old["entry"] * pos["qty"] + price * qty) / (pos["qty"] + qty)) if old else price
            risk = max(tick, entry - intent["stop"])
            pos["breakout"] = {
                "entry": entry, "risk": risk,
                "stop": max(intent["stop"], old["stop"] if old else 0),
                "target": intent.get("target", entry + 2 * risk),
                "trail": bool(old and old.get("trail")),
                "trailing_only": intent.get("trailing_only", False),
                "sessions": 1,
                "last_session": day,
                "setup": intent.get("setup", "breakout"),
            }
            lot = pos.setdefault("opening_trade", {"value": 0, "fees": 0})
            lot["value"] += turnover
            lot["fees"] += total_fee
        pos["qty"] += qty
        pos["cost"] += turnover + total_fee
        book["cash"] -= turnover + total_fee
    book["fees"] += total_fee
    book["daily_turnover"] += turnover
    book["turnover"] += turnover
    order["remaining"] -= qty
    return charges, tariff, origin, realized


def match(book, quotes, session, now, events, all_holdings_fresh, *, prices=None, market=None,
          auction_keys=None, latency_ms=LATENCY_MS):
    current_tariff = book.get("tariff") == TARIFF
    for key, order in list(book["orders"].items()):
        sell = order["side"] == "SELL"
        if (
            now >= datetime.fromisoformat(order["expires"])
            or book["control"] == "stopped"
        ):
            cancel(book, key, "expired or stopped", now, events)
            continue
        if not sell and not allowed_buy(book):
            cancel(book, key, "new risk halted", now, events)
            continue
        q = quotes.get(key)
        end = continuous_end(session, key, auction_keys)
        trading = (
            session.opens <= now < end
            if sell and book.get("cadence") == "signals" else session.continuous(now)
        )
        if not trading or not q or not q.fresh(now) or not session.opens <= q.at < end:
            continue
        if not sell:
            slots, _, _ = allocation_limits(book)
            if not all_holdings_fresh or (not book.get("adaptive") and key not in book["positions"]
                                          and len(book["positions"]) >= slots):
                continue
            if book.get("adaptive"):
                plan = order["breakout"]
                filters = RULES[plan.get("entry_rule", "baseline")]
                if ("weak" in filters and (market or {}).get("condition") in ("weak", "stress")
                        or paise(q.bid) <= plan.get("confirm_bid", 0)
                        or "spread" in filters and (q.ask - q.bid) * 10000 > 5 * q.bid):
                    cancel(book, key, "Entry confirmation lost before fill", now, events)
                    continue
                room = assess(book, prices, market, quotes, reductions=False)
                if (not room["correlations_complete"] or not room["market_known"] or room["violations"]
                        or not q.lower or not q.upper or paise(q.upper) < order["limit"]
                        or paise(q.lower) >= order["breakout"]["stop"]
                        or not book.get("entries_authorized") or paise(q.bid) <= order["breakout"]["stop"]):
                    cancel(book, key, "Entry no longer within risk limits", now, events)
                    continue
        timestamp = utcstamp(q.at)
        if timestamp <= (order["last_quote"] or order["at"]):
            continue
        if current_tariff and q.at < datetime.fromisoformat(order["at"]) + timedelta(milliseconds=latency_ms):
            continue
        order["last_quote"] = timestamp
        tick = order["tick"]
        depth = q.bid_size if sell else q.ask_size
        qty = min(order["remaining"], depth // DEPTH_FRACTION)
        if not qty:
            continue
        price = impact_price(paise(q.bid if sell else q.ask), tick, qty, depth, sell) if current_tariff else (
            math.floor(paise(q.bid) * 0.9995 / tick)
            if sell
            else math.ceil(paise(q.ask) * 1.0005 / tick)
        ) * tick
        if (
            price <= 0
            or (sell and price < order["limit"])
            or (not sell and price > order["limit"])
        ):
            continue
        if (q.lower and price < paise(q.lower)) or (q.upper and price > paise(q.upper)):
            continue
        pos = book["positions"].get(key)
        if sell:
            qty = min(qty, pos["qty"] if pos else 0)
        else:
            room = book["cash"] if book.get("adaptive") else buy_room(book, key, order["sector"])
            qty = min(qty, room // price)
            while qty and buy_cost(price, qty, tariff=book.get("tariff", VERSION)) > room:
                qty -= 1
        if not qty:
            continue
        charges, tariff, origin, realized = apply_fill(
            book, order, price, qty, str(session.day), paise(q.last)
        )
        inside = paise(q.bid if sell else q.ask)
        slippage = max(0, inside - price if sell else price - inside) * qty
        spread = (paise(q.ask) - paise(q.bid)) * qty // 2
        book["session_slippage"] = book.get("session_slippage", 0) + slippage
        book["session_spread"] = book.get("session_spread", 0) + spread
        trade = {
            "id": f"{order['id']}/{order['qty'] - order['remaining']}",
            "order_id": order["id"],
            "key": key,
            "symbol": order["symbol"],
            "side": order["side"],
            "qty": qty,
            "price": price,
            "fees": charges,
            "slippage_paise": slippage,
            "tariff": tariff,
            "quote_at": timestamp,
            "remaining": order["remaining"],
            "reason": order["reason"],
            **({"origin": origin, "realized_paise": realized, "spread_paise": spread,
                "latency_ms": latency_ms, "depth": depth} if current_tariff else {}),
            **({"signal_at": order["breakout"]["cutoff"]} if order.get("breakout") else {}),
        }
        events.append(Event.make("fill", now, **trade))
        if order["remaining"] == 0:
            del book["orders"][key]
