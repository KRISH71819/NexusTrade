from fractions import Fraction

from ..domain import paise
from ..journal import Event
from .paper import cancel


def corporate_actions(book, actions, session, now, events):
    day = str(session.day)
    through = book.get("actions_through", book["last_session"] or day)
    receivables = book.setdefault("receivables", [])
    if through < day:
        adjustments = []
        for key, pos in book["positions"].items():
            qty = pos["qty"]
            tick = pos["mark"]
            for a in sorted(actions.get(key, []), key=lambda x: x["day"]):
                if not through < a["day"] <= day:
                    continue
                if a["kind"] in ("split", "bonus"):
                    ratio = Fraction(a["numerator"], a["denominator"])
                    result = qty * ratio
                    if result.denominator != 1:
                        return False, "fractional entitlement requires reconciliation"
                    qty, tick = int(result), round(tick / ratio)
                else:
                    adjustments.append(
                        (
                            "cash",
                            key,
                            {
                                "value": paise(a["amount"] * qty),
                                "ex": a["day"],
                                "payment": a.get("payment"),
                            },
                        )
                    )
            adjustments.append(("shares", key, {"qty": qty, "mark": tick}))
        for kind, key, data in adjustments:
            if kind == "cash":
                receivables.append({"key": key, **data})
                if book.get("adaptive"):
                    origin = book["positions"][key].get("origin", "inherited")
                    ledger = book.setdefault("realized", {})
                    ledger[origin] = ledger.get(origin, 0) + data["value"]
                events.append(Event.make("distribution", now, key=key, **data))
            elif book["positions"][key]["qty"] != data["qty"]:
                if key in book["orders"]:
                    cancel(book, key, "corporate action", now, events)
                ratio = Fraction(data["qty"], book["positions"][key]["qty"])
                for target in book.get("event_reductions", {}).values():
                    if target["key"] == key:
                        scaled = target["quantity"] * ratio
                        target["quantity"] = -(-scaled.numerator // scaled.denominator)
                position = book["positions"][key]
                if position.get("inherited_stop"):
                    position["inherited_stop"] = round(position["inherited_stop"] / ratio)
                if plan := position.get("breakout"):
                    for level in ("entry", "stop", "risk", "target"):
                        plan[level] = max(position["tick"], round(plan[level] / ratio))
                    if "gap_stop" in plan:
                        plan["gap_stop"] = round(plan["gap_stop"] / ratio)
                book["positions"][key].update(data)
                events.append(Event.make("shares_adjusted", now, key=key, **data))
    for receivable in list(receivables):
        if receivable["payment"] and receivable["payment"] <= day:
            book["cash"] += receivable["value"]
            receivables.remove(receivable)
            events.append(Event.make("distribution_paid", now, **receivable))
    book["actions_through"] = day
    return True, ""
