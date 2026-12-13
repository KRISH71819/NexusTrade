"""Replay point-in-time NSE inputs through the production paper worker."""

import argparse
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import prod
from pathlib import Path

from ..domain import IST, IntradayBar, Quote, Session, Snapshot, utcstamp
from ..journal import new_book
from ..settings import Settings
from ..signals.breakout import BREAKOUT, session_view
from ..signals.swing import MONTHLY, SWING, TECHNICAL, WEEKLY, evaluate
from ..store import SQLiteStore
from ..worker import PortfolioWorker
from .evaluate import metrics

BENCHMARKS = ("monthly", "weekly", "swing", "technical", "vwap")


def summarize(candidate, reference, index, minimum=60):
    days = sorted(set(candidate) & set(reference) & set(index))
    days = [d for d in days if candidate[d]["observed"] and reference[d]["observed"]]

    def pct(rows, subset, stress=0):
        ratio = prod((rows[d]["equity"] - stress * rows[d].get("cost_stress_paise", 0))
                     / rows[d]["opening_equity"] for d in subset)
        return 100 * (ratio - 1)

    def stats(rows):
        level = [1]
        for day in days:
            level.append(level[-1] * rows[day]["equity"] / rows[day]["opening_equity"])
        negative = [d for d in days if index[d]["close"] < index[d]["prior"]]
        return {
            **metrics(level), "stress_pct": pct(rows, days, 1),
            "down_market_pct": pct(rows, negative) if negative else None,
            "fees_paise": sum(rows[d].get("session_fees_paise", 0) for d in days),
            "turnover_paise": sum(rows[d].get("turnover", 0) for d in days),
            "same_day_fills": sum(rows[d].get("same_day_fills", 0) for d in days),
            "overnight_exit_fills": sum(rows[d].get("overnight_exit_fills", 0) for d in days),
            "missed_orders": sum(rows[d].get("missed_orders", 0) for d in days),
        }

    actual, baseline = stats(candidate), stats(reference)
    half = len(days) // 2
    changed = sum(candidate[d].get("decisions") != reference[d].get("decisions") for d in days)
    complete = len(days) >= minimum and changed >= 20
    outranks = lambda value, other: value is not None and other is not None and value > other
    checks = {
        "matched_sessions": len(days) >= minimum,
        "changed_decisions": changed >= 20,
        "positive_net": outranks(actual["return_pct"], 0),
        "both_halves": bool(half) and pct(candidate, days[:half]) > pct(reference, days[:half])
        and pct(candidate, days[half:]) > pct(reference, days[half:]),
        "cost_stress": outranks(actual["stress_pct"], baseline["stress_pct"]),
        "drawdown": bool(days) and actual["max_drawdown_pct"] <= baseline["max_drawdown_pct"],
        "down_market": outranks(actual["down_market_pct"], baseline["down_market_pct"]),
        "benchmark": bool(days) and outranks(
            actual["return_pct"], (prod(index[d]["close"] / index[d]["prior"] for d in days) - 1) * 100
        ),
    }
    return {
        "complete": complete, "passed": all(checks.values()), "matched": len(days),
        "changed": changed, "start": days[0] if days else None, "end": days[-1] if days else None,
        "checks": checks, "candidate": actual, "reference": baseline,
        "tri_pct": (prod(index[d]["close"] / index[d]["prior"] for d in days) - 1) * 100,
        "unmatched": sorted((set(candidate) | set(reference)) - set(days)),
    }


def closes(store, name, limit=100_000):
    result = {}
    for row in store.events(name, "close", limit):
        if row["day"] not in result:
            result[row["day"]] = row
    for kind in ("order", "fill"):
        orders_filled, submitted = {}, {}
        for row in store.events(name, kind, limit):
            day = str(datetime.fromisoformat(row["at"]).astimezone(IST).date())
            if day not in result:
                continue
            close = result[day]
            if kind == "order":
                if row["status"] == "submitted":
                    submitted.setdefault(day, set()).add(row["id"])
                    close.setdefault("decisions", set()).add((row["side"], row["key"]))
            else:
                orders_filled.setdefault(day, set()).add(row["order_id"])
                if row.get("tariff", "").startswith("dhan-nse-intraday"):
                    close["same_day_fills"] = close.get("same_day_fills", 0) + 1
                elif row["side"] == "SELL" and close.get("strategy") == BREAKOUT:
                    close["overnight_exit_fills"] = close.get("overnight_exit_fills", 0) + 1
        if kind == "order":
            submitted_by_day = submitted
        else:
            for day, ids in submitted_by_day.items():
                result[day]["missed_orders"] = len(ids - orders_filled.get(day, set()))
    for row in result.values():
        row["decisions"] = sorted(row.get("decisions", ()))
        row["observed"] = bool(
            row["observed"] and row["opening_equity"] > 0
            and row["source"] == "Upstox"
            and row["cash"] + row["invested"] + row["receivables"] == row["equity"]
        )
    return result


def simulate(records, capital, *, seed=None, variants=None):
    store = SQLiteStore(":memory:")
    legacy = PortfolioWorker(store, capital)
    signal = PortfolioWorker(store, capital, single_paper=True, reference=True)
    names = variants or {
        "breakout": "paper", "vwap": "paper", "monthly": "paper",
        "weekly": "weekly", "swing": "swing", "technical": "swing-technical",
    }
    # Each strategy gets a private, short-lived database so the same worker code
    # can be reused with its normal Main Paper key.
    if len(names) > 1:
        store.close()
        return {name: simulate(records, capital, variants={name: book})[name] for name, book in names.items()}
    try:
        variant, name = next(iter(names.items()))
        is_signal = variant in {"breakout", "vwap"}
        version = {"weekly": WEEKLY, "swing": SWING, "technical": TECHNICAL}.get(variant, MONTHLY)
        if is_signal:
            state = new_book(capital, "monthly")
            state.update(cadence="signals", strategy=BREAKOUT, breakout_attempts={})
        else:
            state = seed or new_book(capital, "weekly" if variant == "weekly" else "monthly")
            state.update(strategy=version)
        store.commit(name, 0, state, [])
        for now_record in records():
            session = Session.model_validate(now_record["session"])
            snapshot = Snapshot.model_validate(now_record["snapshot"])
            actions, prices = now_record["actions"], now_record["prices"]
            context = now_record["context"]
            profiles = now_record["profiles"]
            previous, candles, quotes, index = session.opens - timedelta(minutes=30), {}, {}, {}
            for packet in now_record["packets"]:
                at = datetime.fromisoformat(packet["at"])
                if not previous < at < session.closes + timedelta(minutes=5):
                    raise ValueError("Replay packets must be chronological and inside the session")
                previous = at
                for key, items in packet.get("minutes", {}).items():
                    group = candles.setdefault(key, {})
                    for item in items:
                        bar = IntradayBar.model_validate(item)
                        if bar.at + timedelta(minutes=1) > at or not session.opens <= bar.at < session.closes:
                            raise ValueError("Replay contains a bar before its availability")
                        group[bar.at] = bar
                for key, item in packet.get("quotes", {}).items():
                    quote = Quote.model_validate(item)
                    if not session.opens <= quote.at <= at:
                        raise ValueError("Replay contains a quote outside its availability")
                    if key not in quotes or quote.at > quotes[key].at:
                        quotes[key] = quote
                for key, item in packet.get("index", {}).items():
                    observed = datetime.fromisoformat(item[0])
                    if not session.opens <= observed <= at or item[1] <= 0:
                        raise ValueError("Invalid index observation")
                    index[key] = (observed, item[1])
                swing = evaluate(snapshot, prices, context, at, SWING if is_signal else version) if is_signal or variant in {"swing", "technical"} else None
                if is_signal:
                    intraday = session_view(session, at, candles, profiles, prices, index, swing,
                                            packet.get("calendar", {}))
                    if intraday and variant == "vwap":
                        intraday["offline_vwap"] = True
                    signal.tick(name, session, snapshot, quotes, at, actions, swing=swing,
                                intraday=intraday, prices=prices)
                else:
                    legacy.tick(name, session, snapshot, quotes, at, actions, swing=swing)
            worker = signal if is_signal else legacy
            worker.tick(name, session, snapshot, quotes, session.closes + timedelta(minutes=60), actions)
        return {variant: closes(store, name)}
    finally:
        store.close()


def records_from(path):
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def inspect_records(path):
    previous = None
    index = {}
    for record in records_from(path):
        session = Session.model_validate(record["session"])
        day = str(session.day)
        if previous and str(session.prior) != previous:
            raise ValueError("Replay must include consecutive exchange sessions")
        if min(record["tri_prior"], record["tri"]) <= 0:
            raise ValueError("Missing Nifty 500 total-return marks")
        index[day] = {"prior": record["tri_prior"], "close": record["tri"]}
        previous = day
    if not index:
        raise ValueError("No replay records supplied")
    return index


def approve(store, candidate_id, reason, now):
    _, evaluation = store.read("breakout-historical")
    if not evaluation or not evaluation["passed"] or evaluation["id"] != candidate_id:
        raise ValueError("A passing historical evaluation is required")
    rev, existing = store.read("breakout-approval")
    if existing:
        if existing["id"] == candidate_id:
            return existing
        raise ValueError("A paper trial has already been approved")
    if not reason.strip():
        raise ValueError("Enter a reason for starting the paper trial")
    value = {"id": candidate_id, "reason": reason.strip(), "at": utcstamp(now),
             "approved_day": str(now.astimezone(IST).date())}
    if not store.commit("breakout-approval", rev, value, []):
        raise ValueError("The paper approval changed. Reload Research.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("--publish", choices=("historical", "forward"))
    args = parser.parse_args()
    index = inspect_records(args.input)

    def records():
        return records_from(args.input)
    store = Settings.load().open_store() if args.publish else None
    try:
        if args.publish == "forward":
            _, book = store.read("paper")
            if not book or book.get("breakout_started") != next(iter(index)) or not book.get("breakout_seed"):
                raise ValueError("Supply matched data from the first approved trial session")
            seed = book["breakout_seed"]
            reference = simulate(records, seed["initial"], seed=seed, variants={"monthly": "paper"})["monthly"]
            actual = {day: row for day, row in closes(store, "paper").items()
                      if day >= book["breakout_started"] and row.get("forward_observed") and row["strategy"] == BREAKOUT}
            result = summarize(actual, reference, index)
        else:
            results = {}
            for capital in (1_000_000, 100_000_000):
                variants = simulate(records, capital)
                results[str(capital // 100)] = {
                    name: summarize(variants["breakout"], variants[name], index, minimum=120)
                    for name in BENCHMARKS
                }
            result = {**results["1000000"]["monthly"], "comparisons": results}
        digest = sha256()
        with args.input.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1_048_576), b""):
                digest.update(chunk)
        result.update(id=digest.hexdigest()[:20], version=BREAKOUT)
        if store:
            name = "breakout-" + args.publish
            if not store.commit(name, store.read(name)[0], result, []):
                raise ValueError("Evaluation changed concurrently. Retry.")
        print(json.dumps(result, indent=2))
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    main()
