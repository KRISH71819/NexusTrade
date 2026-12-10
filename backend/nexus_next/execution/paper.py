import math
from datetime import datetime

from ..domain import paise, utcstamp
from ..journal import Event
from ..risk import allocation_limits, allowed_buy, buy_room
from .costs import INTRADAY_VERSION, VERSION, buy_cost, fees


def cancel(book, key, reason, now, events):
    order = book["orders"].pop(key)
    events.append(Event.make("order", now, **order, status="cancelled", detail=reason))


def fill_charges(book, order, pos, turnover, qty, day):
    sell = order["side"] == "SELL"
    if book.get("cadence") != "signals":
        return fees(turnover, sell, order["qty"] == order["remaining"]), VERSION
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
    current = fees(before + turnover, sell, first_instruction, intraday=same_day)
    prior = fees(before, sell, first_instruction and bool(before), intraday=same_day)
    charges = {key: value - prior[key] for key, value in current.items()}
    if same_day:
        matched = round(lot["value"] * qty / pos["qty"])
        provisional = round(lot["fees"] * qty / pos["qty"])
        matched_before = lot.get("matched", 0)
        buy_total = sum(fees(matched_before + matched, False, intraday=True).values())
        buy_before = sum(fees(matched_before, False, intraday=True).values())
        charges["buy_reclassification"] = buy_total - buy_before - provisional
        lot["value"] -= matched
        lot["fees"] -= provisional
        lot["matched"] = matched_before + matched
        return charges, INTRADAY_VERSION
    return charges, VERSION


def match(book, quotes, session, now, events, all_holdings_fresh):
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
        trading = (
            session.opens <= now < session.closes
            if sell and book.get("cadence") == "signals" else session.continuous(now)
        )
        if not trading or not q or not q.fresh(now):
            continue
        if not sell:
            slots, _, _ = allocation_limits(book)
            if not all_holdings_fresh or (key not in book["positions"] and len(book["positions"]) >= slots):
                continue
        timestamp = utcstamp(q.at)
        if timestamp <= (order["last_quote"] or order["at"]):
            continue
        order["last_quote"] = timestamp
        tick = order["tick"]
        # Allow for 5 bps of adverse impact at the observed inside market.
        price = (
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
        qty = min(order["remaining"], (q.bid_size if sell else q.ask_size) // 4)
        pos = book["positions"].get(key)
        if sell:
            qty = min(qty, pos["qty"] if pos else 0)
        else:
            room = buy_room(book, key, order["sector"])
            qty = min(qty, room // price)
            while qty and buy_cost(price, qty) > room:
                qty -= 1
        if not qty:
            continue
        turnover = price * qty
        charges, tariff = fill_charges(book, order, pos, turnover, qty, str(session.day))
        total_fee = sum(charges.values())
        if sell:
            old_qty = pos["qty"]
            pos["cost"] -= round(pos["cost"] * qty / old_qty)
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
                    "mark": paise(q.last),
                    "opened_session": str(session.day),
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
                }
                lot = pos.setdefault("opening_trade", {"value": 0, "fees": 0})
                lot["value"] += turnover
                lot["fees"] += total_fee
            pos["qty"] += qty
            pos["cost"] += turnover + total_fee
            book["cash"] -= turnover + total_fee
        book["fees"] += total_fee
        inside = paise(q.bid if sell else q.ask)
        slippage = max(0, inside - price if sell else price - inside) * qty
        spread = (paise(q.ask) - paise(q.bid)) * qty // 2
        book["session_slippage"] = book.get("session_slippage", 0) + slippage
        book["session_spread"] = book.get("session_spread", 0) + spread
        book["daily_turnover"] += turnover
        book["turnover"] += turnover
        order["remaining"] -= qty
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
            **({"signal_at": order["breakout"]["cutoff"]} if order.get("breakout") else {}),
        }
        events.append(Event.make("fill", now, **trade))
        if order["remaining"] == 0:
            del book["orders"][key]
