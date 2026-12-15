"""Isolated one-session diagnostics. This module never loads operator settings.

The parent passes an opening balance, rules and a frozen model on stdin. Only
immutable market recordings are read. Each experiment owns its own Scratch book.
"""

from collections import Counter
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys

from ..data.phases import exit_start
from ..domain import IST
from ..journal import new_book
from ..policy import BASE, digest, implementation
from ..signals.entries import CORE, RULES, PAPER_RULE
from ..signals.prediction import predict
from .backtest import SWING, Simulator, evaluate, trade_labels
from .tape import coverage, frames, require


def fingerprint(directory):
    # Final marks can arrive separately. They cannot affect a flat intraday run.
    return digest(sorted(p.name for p in Path(directory).glob("*.parquet") if "-official-" not in p.name))


def summarize(sim, day, opening):
    book = sim.store.book
    groups = {}
    for event in sim.store.events:
        groups.setdefault(event.kind, []).append(event.data)
    fills = groups.get("fill", [])
    orders = [e for e in groups.get("order", []) if e["status"] == "submitted" and e["side"] == "BUY"]
    signals = {s["order_id"]: s for s in groups.get("signal", []) if s.get("order_id")}
    paid = Counter()
    bought = fees = friction = 0
    filled = Counter()
    for row in fills:
        value = row["price"] * row["qty"]
        cost = sum(row["fees"].values())
        fees += cost
        friction += row["slippage_paise"] + row["spread_paise"]
        if row["side"] == "BUY":
            bought += value
            filled[row["order_id"]] += row["qty"]
            paid[row["key"]] -= value + cost
        else:
            paid[row["key"]] += value - cost
    complete = not book["positions"] and not book["orders"]
    net = book["equity"] - opening
    require(fees == book["fees"], "Unreconciled replay fees")
    require(not complete or sum(paid.values()) == net == book["cash"] - opening, "Cash mismatch")
    summary = {
        "opening": opening, "net": net if complete else None, "fees": fees, "friction": friction,
        "bought": bought, "wins": sum(p > 0 for p in paid.values()) if complete else None,
        "stocks": len(paid), "fills": len(fills), "orders": len(orders),
        "missed": sum(not filled[o["id"]] for o in orders),
        "partial": sum(0 < filled[o["id"]] < o["qty"] for o in orders),
        "double_cost_net": net - fees - friction if complete else None,
        "drawdown": sim.max_loss, "flat": complete, "scans": book.get("breakout_valid_scans", 0),
        "decisions": digest([(o["key"], o["qty"], o["limit"], o["at"]) for o in orders]),
        "rejections": dict(Counter(s["reason"] for s in groups.get("signal", []) if s.get("reason"))),
    }
    labels = trade_labels(fills, signals, day, {}) if complete else []
    return summary, labels


def score_day(model, rows, day):
    """Score only completed out-of-sample baseline lots, never just accepted predictions."""
    if not model or not rows:
        return None
    errors, brier, base = [], [], []
    for row in rows:
        pred, info = predict(row["features"], 1, day, model, ridge=True)
        errors.append(abs(row["gross"] - pred))
        win = int(row["net"] > 0)
        brier.append((win - info["probability"]) ** 2)
        base.append((win - model["calibration"]["base_rate"]) ** 2)
    return {"lots": len(rows), "mae": sum(errors) / len(rows), "brier": sum(brier) / len(rows),
            "base_brier": sum(base) / len(rows), "pilot": model["pilot"], "trained_through": model["latest_label"]}


def paired_holds(spec, seed, prior_day):
    """Carry each arm's own positions, costs and cash over consecutive sessions."""
    previous = spec.get("previous") or {}
    if previous.get("day") != prior_day or spec.get("start"):
        previous = {}
    pair = {}
    for name, sessions in (("same_day", 1), ("five_sessions", 5)):
        saved = previous.get("books", {}).get(name)
        params = {**BASE, "entry": PAPER_RULE, "sessions": sessions}
        sim = Simulator(name, spec["capital"], parameters=params, seed=saved or seed)
        if saved:
            sim.peak = previous["peaks"][name]
            sim.max_loss = previous["summary"][name]["drawdown"]
        pair[name] = sim
    return pair, previous


def hold_results(pair, previous, day):
    summary = {"start": previous.get("summary", {}).get("start", day), "end": day,
               "sessions": previous.get("summary", {}).get("sessions", 0) + 1}
    for name, sim in pair.items():
        row = sim.rows[day]
        old = previous.get("summary", {}).get(name, {})
        summary[name] = {"equity": row["equity"], "drawdown": row["drawdown"],
                         "net": old.get("net", 0) + row["equity"] - row["opening_equity"],
                         "fees": old.get("fees", 0) + row["session_fees_paise"],
                         "carries": old.get("carries", 0) + row["overnights"],
                         "failed_exits": old.get("failed_exits", 0) + row["failed_exits"],
                         "open": row["positions"], "observed": row["observed"] and old.get("observed", True)}
    summary["difference"] = summary["five_sessions"]["net"] - summary["same_day"]["net"]
    return {"day": day, "summary": summary,
            "books": {k: sim.store.book for k, sim in pair.items()},
            "peaks": {k: sim.peak for k, sim in pair.items()}}


def compare(directory, spec, progress=lambda _: None):
    directory = Path(directory)
    day = directory.name
    require(day == spec["day"] and implementation() == spec["build"], "Version mismatch")
    require(fingerprint(directory) == spec["data"], "Recording changed")
    report = coverage(directory, intraday_only=True)
    require(report["diagnostic_ready"], "Insufficient sealed intraday evidence")
    start = datetime.fromisoformat(spec["start"]) if spec.get("start") else None
    model = spec.get("model")
    if model:
        require(model["latest_label"] < day and model["cutoff"] <= day, "Model includes future data")
    capital, opening = spec["capital"], spec["opening"]
    require(capital > 0 and opening > 0, "Invalid cash")
    seed = new_book(capital, "monthly")
    seed.update(cash=opening, equity=opening, prior_equity=opening, peak=max(capital, opening, spec.get("peak", 0)),
                closing_peak=max(capital, spec.get("closing_peak", 0)), protection_floor=spec.get("floor", 0))
    pair, previous = paired_holds(spec, seed, report["prior"]) if spec.get("marks") else ({}, {})
    variants = {}
    for key in dict.fromkeys([*CORE, *spec["rules"]]):
        require(key in RULES, "Unknown entry experiment")
        params = BASE if key == "baseline" else {**BASE, "entry": key}
        variants[key] = Simulator(key, capital, parameters=params, seed=seed)
    if model:
        variants["calibrated"] = Simulator("calibrated", capital, seed=seed, model=model,
                                           parameters={**BASE, "entry": PAPER_RULE, "ridge": True})
    prior = None
    progress({"stage": "replaying", "percent": 0, "cases": list(variants)})
    # Match the worker's recorded decisions, including partial fills between scans.
    # Independent multi-session validation separately tests urgent quote reactions.
    for i, frame in enumerate(frames(directory, diagnostic_close=spec.get("marks"))):
        now = frame["now"]
        if start and now < start:
            continue
        if "official" in frame:
            for sim in pair.values():
                sim.tick(frame, {})
            break
        if not pair and now >= exit_start(frame["session"]) + timedelta(minutes=6) and all(
                not s.store.book["orders"] and not s.store.book["positions"] for s in variants.values()):
            break
        identity = (frame["snapshot"].id, id(frame["context"]))
        if prior != identity:
            views = {SWING: evaluate(frame["snapshot"], frame["prices"], frame["context"], now, SWING)}
            prior = identity
        for sim in (*variants.values(), *pair.values()):
            sim.tick(frame, views)
        if i % 120 == 0:
            progress({"stage": "replaying", "percent": min(99, int(100 * i / report["decisions"])),
                      "through": now.astimezone(IST).strftime("%H:%M")})
    require(prior and now >= exit_start(frame["session"]), "Incomplete session")
    require(fingerprint(directory) == spec["data"], "Recording changed during replay")
    results, labels = {}, []
    for name, sim in variants.items():
        summary, examples = summarize(sim, day, opening)
        results[name] = summary
        if name == "baseline":
            labels = examples
    require(results["baseline"]["scans"] > 0, "No valid entry scans")
    return {"day": day, "prior": report["prior"], "data": spec["data"], "build": spec["build"],
            "carry": hold_results(pair, previous, day) if pair else None,
            "cases": results, "model": score_day(model, labels, day), "labels": labels,
            "diagnostic": True, "start": spec.get("start"), "opening": opening,
            "windows": report["quote_windows"], "expected_windows": report["expected_windows"]}


def main():
    if hasattr(os, "nice"):
        os.nice(10)
    spec = json.load(sys.stdin)
    def emit(update):
        print(json.dumps(update, separators=(",", ":"), allow_nan=False), flush=True)
    result = compare(Path(sys.argv[1]), spec, emit)
    emit({"result": result})


if __name__ == "__main__":
    main()
