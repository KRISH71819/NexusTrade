"""Append-only NSE close corrections. The original fills and live marks stay immutable."""

import asyncio
from datetime import date, datetime
from hashlib import sha256
import json

from ..data.final_closes import load_final_closes
from ..domain import IST, paise, utcstamp
from ..journal import Event

REGISTER = "official-marks/paper"


def quantities(state):
    return {key: pos["qty"] for key, pos in state["positions"].items()}


def value_close(row, held, files):
    if len(held) != row["positions"] or any(q <= 0 for q in held.values()):
        raise ValueError("Unreconciled closing positions")
    if row["cash"] + row["invested"] + row["receivables"] != row["equity"]:
        raise ValueError("Unreconciled closing balance")
    marks = {}
    for key in held:
        isin = key.split("|")[-1]
        quote = files["cash"].get(isin)
        if not quote or quote[0][:10] != row["day"] or quote[4] <= 0:
            raise ValueError("Missing official holding close")
        marks[key] = paise(quote[4])
    invested = sum(qty * marks[key] for key, qty in held.items())
    total = row["cash"] + invested + row["receivables"]
    return {
        "day": row["day"], "prior": row.get("prior"), "observed_equity": row["equity"],
        "equity": total, "invested": invested, "difference": total - row["equity"],
        "index": files["index"][4], "prices": marks, "quantities": held.copy(),
        "evidence": files["evidence"], "watermark": row["at"],
    }


def bases(store, state, closes):
    """Backfill old closes only through a continuous, cash-reconciling journal."""
    held = quantities(state) if state["last_session"] == state["last_close"] else None
    cash = state["cash"]
    historic = [c for c in closes if "closing_quantities" not in c]
    fills, changes = {}, set()
    if historic:
        for kind in ("fill", "shares_adjusted", "distribution", "distribution_paid"):
            for event in store.events("paper", kind, 10_000):
                day = str(datetime.fromisoformat(event["at"]).astimezone(IST).date())
                if kind == "fill":
                    fills.setdefault(day, []).append(event)
                else:
                    changes.add(day)
    for row in closes:
        day = row["day"]
        if "closing_quantities" in row:
            held = row["closing_quantities"].copy()
            cash = row["cash"]
        if held is None or row["cash"] != cash or len(held) != row["positions"]:
            held = None
            continue
        yield row, held.copy()
        if day in changes:
            held = None
            continue
        for item in fills.get(day, ()):
            key = item["key"]
            sign = 1 if item["side"] == "BUY" else -1
            held[key] = held.get(key, 0) - sign * item["qty"]
            if not held[key]:
                del held[key]
            cash += sign * item["qty"] * item["price"] + sum(item["fees"].values())


def append(store, record, now):
    digest = sha256(json.dumps(record, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    store.put("official-record/" + digest, record)
    day = record["day"]
    for _ in range(4):
        rev, state = store.read(REGISTER)
        state = state or {"days": {}}
        previous = state["days"].get(day, {}).get("id")
        if previous == digest:
            return
        summary = {k: v for k, v in record.items() if k not in ("quantities", "prices", "evidence")}
        state["days"][day] = {**summary, "id": digest, "finalized_at": utcstamp(now)}
        event = Event.make("official_close", now, day=day, record=digest, previous=previous)
        if store.commit(REGISTER, rev, state, [event]):
            return
    raise RuntimeError("Concurrent closing reconciliation")


async def finalize(store, http, now, *, force=False):
    """Use the official final file after the close. Missing evidence stays provisional."""
    records = await asyncio.to_thread(store.read_many, ("paper", REGISTER))
    state = records["paper"][1]
    if not state or not state.get("last_close"):
        return {}
    saved = (records[REGISTER][1] or {}).get("days", {})
    closes = await asyncio.to_thread(store.events, "paper", "close", 520)
    # A missed scan or a recording outage excludes the day from research.
    # Reconciled holdings still need a final mark for the next session's loss budget.
    pending = [r for r in closes if (r.get("observed") or r.get("reconciled_holdings"))
               and (force or r["day"] not in saved)]
    missing = []
    if pending:
        oldest = min(row["day"] for row in pending)
        rows = await asyncio.to_thread(lambda: list(bases(store, state, [c for c in closes if c["day"] >= oldest])))
        waiting = {r["day"] for r in pending}
        for row, held in rows:
            if row["day"] not in waiting:
                continue
            try:
                files = await load_final_closes(date.fromisoformat(row["day"]), http, store, refresh=force)
                record = value_close(row, held, files)
            except ValueError:
                continue
            await asyncio.to_thread(append, store, record, now)
            waiting.remove(row["day"])
        missing = sorted(waiting)
    current = (await asyncio.to_thread(store.read, REGISTER))[1] or {}
    return {"verified": len(current.get("days", {})), "pending": missing}


def overlay(closes, register, initial):
    result = []
    days = (register or {}).get("days", {})
    for row in closes:
        final = days.get(row["day"])
        if not final or final["watermark"] != row["at"]:
            result.append({**row, "finalized": False})
            continue
        prior = days.get(row.get("prior"), {})
        opening = prior.get("equity", initial if row.get("opening_equity") == initial else None)
        result.append({**row, "observed_equity": row["equity"], "equity": final["equity"],
                       "invested": final["invested"], "opening_equity": opening, "marks": "NSE official",
                       "finalized": True, "correction": final["difference"], "official_id": final["id"]})
    return result


def audit_view(audit, close):
    if not audit or not close or not close.get("finalized"):
        return audit
    opening = close["opening_equity"]
    net = close["equity"] - opening if opening else None
    return {**audit, "marks": "NSE official", "observed_net_pnl_paise": audit.get("net_pnl_paise"),
            "net_pnl_paise": net, "gross_pnl_paise": net + audit.get("fill_fees_paise", 0) if net is not None else None,
            "net_return_pct": round(100 * net / opening, 3) if opening else None,
            "exposure_pct": round(100 * close["invested"] / max(1, close["equity"]), 3)}


def preview(store, basis):
    from ..data.archive import held_returns
    from ..protection import assess

    records = store.read_many(("paper", REGISTER))
    book = records["paper"][1]
    days = (records[REGISTER][1] or {}).get("days", {})
    final = days.get(book.get("last_session"))
    if not final or book["last_close"] != book["last_session"]:
        return None
    record = store.get("official-record/" + final["id"])
    if not record or record["quantities"] != quantities(book):
        return None
    prices = held_returns(store, book, basis)
    watermark = book.get("risk_rearmed_at", "")
    book["closing_peak"] = max([book.get("closing_peak", book["initial"])] +
                               [d["equity"] for d in days.values() if d["watermark"] > watermark])
    book["prior_equity"] = days.get(final.get("prior"), {}).get("equity", book["prior_equity"])
    for key, p in book["positions"].items():
        p["mark"] = record["prices"][key]
    book["equity"] = final["equity"]
    market = book.get("market")
    return {**assess(book, prices, market), "basis": "NSE official", "day": final["day"],
            "mark_id": final["id"], "prices": record["prices"], "equity": book["equity"]}


def attribution(book, marks=None):
    """Net since inception by origin, including prior realized results and distributions."""
    result = {}
    marks = marks or {}
    for origin, value in book.get("realized", {}).items():
        result[origin] = {"realized": value, "open": 0, "positions": 0}
    for key, pos in book["positions"].items():
        origin = pos.get("origin", "inherited")
        item = result.setdefault(origin, {"realized": 0, "open": 0, "positions": 0})
        item["open"] += marks.get(key, pos["mark"]) * pos["qty"] - pos["cost"]
        item["positions"] += 1
    equity = book["equity"] + sum((marks.get(k, p["mark"]) - p["mark"]) * p["qty"]
                                  for k, p in book["positions"].items())
    remainder = equity - book["initial"] - sum(x["open"] + x["realized"] for x in result.values())
    # Older ledgers did not tag realized returns. They predate every adaptive fill.
    prior = result.setdefault("inherited", {"realized": 0, "open": 0, "positions": 0})
    prior["realized"] += remainder
    for item in result.values():
        item["total"] = item["realized"] + item["open"]
    return result
