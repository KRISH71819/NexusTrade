import math
from datetime import datetime

from ..domain import paise, utcstamp
from ..journal import Event
from ..risk import allocation_limits, allowed_buy, buy_room
from .costs import VERSION, buy_cost, fees


def cancel(book, key, reason, now, events):
    order = book["orders"].pop(key)
    events.append(Event.make("order", now, **order, status="cancelled", detail=reason))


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
        if not session.continuous(now) or not q or not q.fresh(now):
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
        charges = fees(turnover, sell, order["qty"] == order["remaining"])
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
            pos["qty"] += qty
            pos["cost"] += turnover + total_fee
            book["cash"] -= turnover + total_fee
        book["fees"] += total_fee
        inside = paise(q.bid if sell else q.ask)
        slippage = max(0, inside - price if sell else price - inside) * qty
        book["session_slippage"] = book.get("session_slippage", 0) + slippage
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
            "tariff": VERSION,
            "quote_at": timestamp,
            "remaining": order["remaining"],
            "reason": order["reason"],
        }
        events.append(Event.make("fill", now, **trade))
        if order["remaining"] == 0:
            del book["orders"][key]
