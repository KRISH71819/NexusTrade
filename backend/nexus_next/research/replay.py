"""Offline replay using the deployed book worker. No network calls in this module."""

import argparse
from datetime import date, datetime, time, timedelta
import json
import math
from pathlib import Path

from ..domain import IST, Bar, Member, Quote, Session, Snapshot
from ..signals.price import build_snapshot
from ..store import SQLiteStore
from ..worker import PortfolioWorker


def example():
    day = date(2026, 12, 1)
    times = []
    d = day
    while len(times) < 253:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            times.append(d)
    times.reverse()
    cohort, histories = [], {}
    for i in range(44):
        key = f"SYNTH|{i:03d}"
        m = Member(
            key=key,
            isin=f"SYNTH{i:07d}",
            symbol=f"Example {i + 1:02d}",
            sector=f"Sector {i % 7}",
        )
        cohort.append(m)
        bars = []
        for j, t in enumerate(times):
            price = round(
                (80 + i)
                * math.exp((0.0003 + i * 0.00005) * j + 0.02 * math.sin(j + i)),
                2,
            )
            bars.append(Bar(day=t, close=price, adjusted=price, volume=500000))
        histories[key] = bars
    now = datetime.combine(day, time(8, 45), IST)
    snapshot = build_snapshot(
        day, times[-1], now, cohort, histories, histories[cohort[0].key], "synthetic"
    )
    session = Session(
        day=day,
        prior=times[-1],
        opens=now.replace(hour=9, minute=15),
        closes=now.replace(hour=15, minute=30),
        month_first=True,
        week_first=False,
        week_last=False,
    )
    return session, snapshot, histories


def example_quotes(history, at, size=2000):
    return {
        k: Quote(
            at=at,
            last=bars[-1].close,
            bid=round(bars[-1].close - 0.05, 2),
            ask=round(bars[-1].close + 0.05, 2),
            bid_size=size,
            ask_size=size,
        )
        for k, bars in history.items()
    }


def replay(worker, packets):
    tally = 0
    for p in packets:
        now = datetime.fromisoformat(p["at"])
        session = Session.model_validate(p["session"]) if p["session"] else None
        snapshot = Snapshot.model_validate(p["snapshot"]) if p.get("snapshot") else None
        if snapshot:
            worker.store.put(
                "evidence/" + snapshot.id,
                {
                    "snapshot": snapshot.model_dump(mode="json"),
                    "actions": p.get("actions", {}),
                },
            )
        quotes = {k: Quote.model_validate(v) for k, v in p["quotes"].items()}
        for name in ("paper", "weekly"):
            worker.tick(name, session, snapshot, quotes, now, p.get("actions"))
        tally += 1
    return tally


def demo_packets():
    session, snap, history = example()
    for minutes, seconds, include in [
        (-30, 0, False),
        (15, 0, False),
        (15, 3, True),
        (15, 8, True),
        (15, 12, True),
        (45, 0, True),
        (374, 0, True),
        (435, 0, True),
    ]:
        now = session.opens + timedelta(minutes=minutes, seconds=seconds)
        yield {
            "at": now.isoformat(),
            "session": session.model_dump(mode="json"),
            "snapshot": snap.model_dump(mode="json") if include else None,
            "quotes": {
                k: q.model_dump(mode="json")
                for k, q in example_quotes(history, now).items()
            },
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo", action="store_true")
    source.add_argument(
        "--input", type=Path, help="Chronological JSONL session packets"
    )
    parser.add_argument(
        "--db", default=":memory:", help="Dedicated replay SQLite journal"
    )
    args = parser.parse_args()
    if args.db != ":memory:" and Path(args.db).exists():
        parser.error("Use a new file for an isolated replay")
    store = SQLiteStore(args.db)
    file = None
    try:
        if args.demo:
            packets = demo_packets()
        else:
            file = args.input.open(encoding="utf8")
            packets = (json.loads(line) for line in file if line.strip())
        count = replay(PortfolioWorker(store), packets)
        summary = {}
        for name in ("paper", "weekly"):
            _, b = store.read(name)
            if b:
                summary[name] = {
                    "cash_inr": b["cash"] / 100,
                    "equity_inr": b["equity"] / 100,
                    "fees_inr": b["fees"] / 100,
                    "holdings": len(b["positions"]),
                    "reviews": b["reviews"],
                    "fills": len(store.events(name, "fill", 10000)),
                }
        print(
            json.dumps(
                {
                    "source": "synthetic" if args.demo else "operator replay",
                    "packets": count,
                    "books": summary,
                },
                indent=2,
            )
        )
    finally:
        if file:
            file.close()
        store.close()


if __name__ == "__main__":
    main()
