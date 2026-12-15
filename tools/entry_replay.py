"""Offline, single-session entry diagnostics. Run in a separate process.

With backend on PYTHONPATH, run python tools/entry_replay.py .nexus/tape/2026-12-14
--start 11:37:02. Starts flat and uses recorded decision times for every variant.
This exploratory comparison cannot authorize trading or certify a session.
"""

import argparse
from collections import Counter
from datetime import datetime, time, timedelta
import json
from pathlib import Path
from unittest.mock import patch

from nexus_next.data.phases import exit_start
from nexus_next.domain import IST
from nexus_next.policy import implementation
from nexus_next.research.backtest import Simulator, SWING, evaluate
from nexus_next.research.tape import frames
from nexus_next.signals import adaptive

CASES = {
    "baseline": (),
    "fresh": ("fresh",),
    "sector": ("sector",),
    "fresh_sector": ("fresh", "sector"),
    "volume": ("volume",),
    "time": ("time",),
    "volume_time": ("volume", "time"),
}


def reject(filters, setup, row, strength, remaining):
    if "time" in filters and remaining < timedelta(minutes=30):
        return "Under 30 minutes to scheduled exit"
    if setup == "breakout":
        if "fresh" in filters and row["prior_close"] > row["high"]:
            return "Prior close already above opening high"
        if "sector" in filters and strength["sector"] <= 0:
            return "Sector return not positive"
        if "volume" in filters and row["relative"] < 2:
            return "Volume below twice the same-time average"
    return None


def summary(sim):
    book = sim.store.book
    if book["positions"] or book["orders"]:
        raise ValueError(f"{sim.variant} has unresolved exposure")
    pnl, opened = Counter(), {}
    fees = bought = 0
    for event in sim.store.events:
        if event.kind != "fill":
            continue
        row = event.data
        key = row["key"]
        opened.setdefault(key, datetime.fromisoformat(event.at).astimezone(IST).time())
        sign = 1 if row["side"] == "SELL" else -1
        value = row["price"] * row["qty"]
        if sign < 0:
            bought += value
        charges = sum(row["fees"].values())
        fees += charges
        pnl[key] += sign * value - charges
    if fees != book["fees"] or sum(pnl.values()) != book["equity"] - book["initial"]:
        raise ValueError("Fill totals do not reconcile to equity and fees")
    afternoon = [pnl[k] for k, at in opened.items() if at >= time(12)]
    return {"net_paise": sum(pnl.values()), "fees_paise": fees, "bought_paise": bought,
            "stocks": len(opened), "winners": sum(v > 0 for v in pnl.values()),
            "noon_entries": len(afternoon), "noon_winners": sum(v > 0 for v in afternoon),
            "noon_entries_net_paise": sum(afternoon),
            "drawdown": sim.max_loss}


def compare(directory, start, capital):
    original = adaptive.evaluate_entry

    def filtered(candidate, row, strength, market, quote, setup, now, session, params, model):
        facts, reason = original(candidate, row, strength, market, quote, setup, now, session, params, model)
        return facts, reason or reject(CASES[sim.variant], setup, row, strength, exit_start(session) - now)

    variants = [Simulator(name, capital) for name in CASES]
    previous = None
    with patch.object(adaptive, "evaluate_entry", filtered):
        for frame in frames(directory):
            now = frame["now"]
            if now.astimezone(IST).time() < start:
                continue
            # Stop once entries have closed and every experiment has fully exited.
            # No official prices or later signals are used to decide a trade.
            if "official" in frame:
                raise ValueError("Missing flat intraday endpoint before final settlement")
            if now >= exit_start(frame["session"]) + timedelta(minutes=6) and all(
                not s.store.book["orders"] and not s.store.book["positions"] for s in variants
            ):
                break
            identity = frame["snapshot"].id, id(frame["context"])
            if identity != previous:
                views = {SWING: evaluate(frame["snapshot"], frame["prices"], frame["context"], now, SWING)}
                previous = identity
            for sim in variants:
                sim.tick(frame, views)
        else:
            raise ValueError("No complete intraday comparison")
    if not previous or not all(s.store.book.get("breakout_valid_scans") for s in variants):
        raise ValueError("Missing valid decision scans")
    return {"day": directory.name, "start_ist": start.isoformat(), "capital_paise": capital,
            "build": implementation(), "exploratory": True,
            "cases": {s.variant: summary(s) for s in variants}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--start", type=time.fromisoformat, default=time(9, 15))
    parser.add_argument("--rupees", type=int, default=1_000_000)
    args = parser.parse_args()
    print(json.dumps(compare(args.directory, args.start, args.rupees * 100), indent=2))
