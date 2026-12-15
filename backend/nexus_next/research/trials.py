"""Private trial runner. The only production write surface is evidence, never orders."""

import argparse
from copy import deepcopy
from datetime import date, datetime
from itertools import product
import json
from pathlib import Path

from ..domain import IST
from ..execution.closing import REGISTER, overlay
from ..journal import Event
from ..policy import (ADAPTIVE, BASE, CAPITALS, COVERAGE, FORWARD, HISTORICAL, PAPER_ONLY, binding,
                      candidate_id, digest, implementation)
from ..settings import Settings
from ..signals.breakout import FIVE
from ..signals.prediction import calibrated_fit
from .entry_worker import retained
from ..store import SQLiteStore
from .backtest import REFERENCES, Simulator, run
from .tape import coverage, import_archive, inventory, require
from .validation import MINIMUM_HISTORY, compare, statistics

REGISTRY = "adaptive-experiments"
GAP = 5
DEVELOPMENT = 60
MINIMUM_TAPE = MINIMUM_HISTORY + GAP + DEVELOPMENT


def change(store, name, update):
    for _ in range(5):
        rev, current = store.read(name)
        value, events = update(current or {})
        if store.commit(name, rev, value, events):
            return value
    raise RuntimeError("Concurrent research update")


def record_coverage(store, reports, study=None):
    def update(old):
        days = {**old.get("days", {}), **{r["day"]: r for r in reports}}
        current = {**old, "days": days, "qualified": sum(bool(r["qualified"]) for r in days.values()),
                   "required": MINIMUM_HISTORY, "recorded": len(days)}
        usable = consecutive(days.values())
        current.update(consecutive=len(usable), development=DEVELOPMENT, embargo=GAP,
                       additional_with_development=max(0, MINIMUM_TAPE - len(usable)))
        if study:
            require(study.get("executable_sessions") == 0, "Candle evidence cannot qualify a session")
            current["candles"] = study
        return current, []
    return change(store, COVERAGE, update)


def month(day):
    d = date.fromisoformat(day)
    return d.year * 12 + d.month - 1


def windows(days):
    """Non-overlapping 6-month tests. Each boundary has a five-session embargo."""
    if not days:
        return
    first = month(days[0])
    for start in range(first, month(days[-1]) - 46, 6):
        training = [d for d in days if start <= month(d) < start + 36]
        validation = [d for d in days if start + 36 <= month(d) < start + 42]
        test = [d for d in days if start + 42 <= month(d) < start + 48]
        if (len(training) >= 36 * 15 and len(validation) >= 6 * 15 and len(test) >= 6 * 15
                and month(test[-1]) == start + 47):
            yield training[:-GAP], validation[:-GAP], test


def consecutive(reports):
    rows = {}
    prior = None
    for report in sorted(reports, key=lambda r: r["day"]):
        if not report.get("qualified") or (prior and (report["prior"] != prior["day"]
                or report["tri_prior"] != prior["tri"] or report["fund_prior"] != prior["fund"])):
            rows = {}
        if report.get("qualified"):
            rows[report["day"]] = report
            prior = report
        else:
            prior = None
    return rows


def variation(store, stage, days, params, capital, result, model=None):
    meta = {"stage": stage, "parameters": params, "capital": capital, "build": implementation(),
            "model": digest(model), "start": days[0], "end": days[-1], "count": len(days),
            "result": result}
    key = digest(meta)
    store.put(f"experiments/{key}", meta)
    def register(old):
        return {"count": old.get("count", 0) + 1, "last": key, "reserved": old.get("reserved", [])}, [
            Event.make("variation", datetime.now(IST), experiment=key, **meta)]
    change(store, REGISTRY, register)
    return key


def reserve(store, days, dataset, config):
    def register(old):
        # A failed or interrupted evaluation still consumed the unseen dates.
        ranges = old.get("reserved", [])
        if any(days[0] <= row["end"] and days[-1] >= row["start"] for row in ranges):
            raise ValueError("The final dates have been consumed. Reserve a fresh independent holdout.")
        item = {"start": days[0], "end": days[-1], "dataset": dataset, "build": implementation(),
                "configuration": digest(config)}
        return {**old, "reserved": [*ranges, item]}, [Event.make("holdout", datetime.now(IST), **item)]
    return change(store, REGISTRY, register)


def summarize(rows):
    days = sorted(rows)
    stats = statistics(rows, days, [])
    stats["verified"] = sum(rows[d]["observed"] for d in days)
    return stats


def rank(stats):
    if (stats["verified"] != stats["sessions"] or stats["failed_exits"] or not stats["fills"]
            or stats["max_drawdown_pct"] >= 5 or stats["double_cost_pct"] <= 0):
        return float("-inf")
    return stats["return_pct"] - stats["max_drawdown_pct"]


def choose(store, folders, days, capital, model=None):
    settings = [{**BASE, "setup": setup, "exit": exit_mode, "exposure": exposure}
                for setup, exit_mode, exposure in product(("breakout", "pullback", "both"),
                                                          ("target", "trail"), ("regimes", "continuous"))]
    settings.extend({**BASE, "entry": rule} for rule in
                    ("guard", "guard_fresh", "guard_patient", "fresh_sector", *retained(store, days[0])))
    contenders = [Simulator(str(i), capital, parameters=p, model=model) for i, p in enumerate(settings)]
    scores = run([folders[d] for d in days], contenders)
    ranked = []
    for i, p in enumerate(settings):
        result = summarize(scores[str(i)])
        variation(store, "validation", days, p, capital, result, model)
        ranked.append((rank(result), -i, p, result))
    score, _, selected, stats = max(ranked)
    if score == float("-inf"):
        return None
    if model:
        challenger = {**selected, "ridge": True}
        sim = Simulator("ridge", capital, parameters=challenger, model=model)
        run([folders[d] for d in days], [sim])
        row = summarize(sim.rows)
        variation(store, "validation-ridge", days, challenger, capital, row, model)
        if rank(row) > score and row["return_pct"] > stats["return_pct"]:
            score, selected, stats = rank(row), challenger, row
    # Overnight selection has its own matched intraday control.
    challengers = [Simulator(str(n), capital, parameters={**selected, "sessions": n}, model=model)
                   for n in range(2, 6)]
    results = run([folders[d] for d in days], challengers)
    intraday = stats
    for length, series in results.items():
        p = {**selected, "sessions": int(length)}
        row = summarize(series)
        variation(store, "validation-carry", days, p, capital, row, model)
        if (row["overnights"] and rank(row) > score and row["return_pct"] > intraday["return_pct"]
                and row["max_drawdown_pct"] <= intraday["max_drawdown_pct"]):
            score, selected, stats = rank(row), p, row
    return selected


def historical(store, root, reports, capital):
    require(capital in CAPITALS, "A separate validation is needed for this starting capital")
    index = consecutive(reports)
    days = sorted(index)
    missing = MINIMUM_TAPE - len(days)
    if missing > 0:
        return {"status": "inconclusive", "qualified": len(days), "matched": 0, "passed": False,
                "complete": False, "required": MINIMUM_HISTORY, "additional_with_development": missing,
                "reason": "Need independent development, embargo and final executable sessions"}
    development = days[:-MINIMUM_HISTORY - GAP]
    holdout = days[-MINIMUM_HISTORY:]
    folders = {d: root / d for d in days}
    folds = list(windows(development))
    if not folds:
        # With short histories, compare deterministic rules only. No in-sample model.
        folds = [([], development, [])]
    evidence = []
    for training, validation, test in folds:
        model = None
        if training:
            trainer = Simulator("training", capital, parameters=BASE)
            run([folders[d] for d in training], [trainer])
            model = calibrated_fit(trainer.labels, validation[0])
            variation(store, "training", training, BASE, capital, summarize(trainer.rows), model)
        selected = choose(store, folders, validation, capital, model)
        if not selected:
            evidence.append({"start": validation[0], "end": validation[-1], "selected": None})
            continue
        summary = {"start": validation[0], "end": validation[-1], "selected": selected}
        if test:
            sim = Simulator("walk", capital, parameters=selected, model=model)
            run([folders[d] for d in test], [sim])
            summary["test"] = summarize(sim.rows)
            variation(store, "walk-forward", test, selected, capital, summary["test"], model)
        evidence.append(summary)
    if not selected:
        return {"passed": False, "status": "failed", "complete": False, "qualified": len(days), "matched": 0,
                "reason": "No development variant survived costs and risk limits", "folds": evidence}
    dataset = digest([index[d]["data"] for d in days])
    bound = binding(selected, dataset, model)
    reserve(store, holdout, dataset, bound)
    combined = {}
    tests = {d: index[d] for d in holdout}
    engines = []
    for size in CAPITALS:
        engines.append(Simulator("candidate", size, parameters=selected, model=model))
        engines.extend(Simulator(name, size) for name in REFERENCES)
        if selected["sessions"] > 1:
            engines.append(Simulator("intraday", size, parameters={**selected, "sessions": 1}, model=model))
        if selected["ridge"]:
            engines.append(Simulator("rules", size, parameters={**selected, "ridge": False}, model=model))
    run([folders[d] for d in holdout], engines)
    for size in CAPITALS:
        rows = {sim.variant: sim.rows for sim in engines if sim.worker.capital == size}
        combined[str(size // 100)] = compare(rows, tests, size)
        for name, series in rows.items():
            variation(store, "untouched-" + name, holdout, selected if name == "candidate" else {"reference": name},
                      size, summarize(series), model if name == "candidate" else None)
    primary = combined[str(capital // 100)]
    metrics = primary["metrics"]
    def improves(name):
        return bool(name in metrics and primary["complete"] and
                    metrics["candidate"]["return_pct"] > metrics[name]["return_pct"] and
                    metrics["candidate"]["max_drawdown_pct"] <= metrics[name]["max_drawdown_pct"])
    ridge = bool(selected["ridge"] and improves("rules"))
    carry = bool(selected["sessions"] > 1 and improves("intraday") and metrics["candidate"]["overnights"])
    complete = all(case["complete"] for case in combined.values())
    passed = complete and primary["passed"] and (not selected["ridge"] or ridge) and (selected["sessions"] == 1 or carry)
    result = {**primary, "passed": passed, "complete": complete, "independent": True, "version": ADAPTIVE, "model": model,
              "binding": bound, "capital_paise": capital, "comparisons": combined, "folds": evidence,
              "overnight_validated": carry, "ridge_validated": ridge}
    result["status"] = ("passed" if passed else "failed") if complete else "inconclusive"
    result["id"] = candidate_id(result)
    return result


def comparison_after_gap(store, ident, index, rows):
    """Find the first available pre-trade snapshot in the latest complete run."""
    eligible = {d for d in index if rows.get(d, {}).get("observed")}
    if not eligible:
        return None, None
    first, before, chosen, seed = min(eligible), None, None, None
    while True:
        page = store.event_page("paper", "comparison_open", 25, before)
        for event in page["items"]:
            day = event["day"]
            if day < first:
                return chosen, seed
            if (day in eligible and event["trial_id"] == ident
                    and event["seed"]["equity"] == rows[day]["opening_equity"]):
                chosen, seed = day, event["seed"]
        if not page["next"]:
            break
        before = tuple(map(int, page["next"].split(".")))
    return chosen, seed


def forward(store, root, reports):
    _, book = store.read("paper")
    require(book and book.get("breakout_approval") and book.get("breakout_seed"),
            "An owner-approved trial must start first")
    ident = book["breakout_approval"]
    current = store.read(FORWARD)[1]
    if current and current.get("id") == ident and current["complete"]:
        return current
    seed = book["breakout_seed"]
    capital = book["initial"]
    start = book["breakout_started"]
    records = [r for r in reports if start <= r["day"] <= book["last_close"]]
    rows = actual_forward(store, ident)
    exploratory = book.get("trial_kind") == PAPER_ONLY
    if exploratory:
        # An unavailable recording may never be scored as a flat day. Resume
        # both controls together on a fresh consecutive sample. The original
        # approved version still requires uninterrupted evidence from its start.
        records = [{**r, "qualified": bool(r.get("qualified") and rows.get(r["day"], {}).get("observed"))}
                   for r in records]
    index = consecutive(records)
    restarted = False
    if exploratory and index and min(index) != start:
        day, seed = comparison_after_gap(store, ident, index, rows)
        if day:
            index = {d: r for d, r in index.items() if d >= day}
            restarted = True
    if not index or not seed or (min(index) != start and not restarted):
        reason = ("Waiting for a complete recording and matching paper close"
                  if exploratory else "Missing evidence from the first approved session")
        if exploratory and rows.get(start, {}).get("partial_start"):
            reason = "Paper was active for only part of its first session. Waiting for a full matched day."
        return {"id": ident, "complete": False, "passed": False, "matched": 0, "changed": 0,
                "status": "inconclusive", "reason": reason}
    comparisons = [Simulator(name, capital, seed=seed) for name in ("breakout_v1", "monthly")]
    # Replay a new day only once. A changed day, seed or implementation
    # invalidates every subsequent checkpoint, including for the other control.
    chain = digest([ident, implementation(), seed])
    for day in sorted(index):
        chain = digest([chain, index[day]["data"]])
        key = "forward-control/" + chain
        saved = store.get(key)
        if saved:
            for sim in comparisons:
                item = saved[sim.variant]
                sim.store.book = item["book"]
                sim.peak, sim.max_loss, sim.opening = item["peak"], item["loss"], item["row"]["equity"]
                sim.last_fraction = item["fraction"]
                sim.rows[day] = item["row"]
        else:
            run([root / day], comparisons)
            store.put(key, {sim.variant: {"book": sim.store.book, "row": sim.rows[day], "peak": sim.peak,
                                          "fraction": sim.last_fraction, "loss": sim.max_loss}
                            for sim in comparisons})
        for sim in comparisons:
            sim.rows[day]["decisions"] = [tuple(d) for d in sim.rows[day]["decisions"]]
    results = {sim.variant: sim.rows for sim in comparisons}
    results["candidate"] = rows
    result = {**compare(results, index, capital, forward=True), "id": ident, "version": ADAPTIVE}
    if restarted:
        result.update(restarted=True, reason=f"Paper comparison restarted on {min(index)} after incomplete evidence.")
    return result


def actual_forward(store, ident):
    book = store.read("paper")[1]
    closes = overlay(store.events("paper", "close", 5000), store.read(REGISTER)[1], book["initial"])
    rows = {}
    for row in closes:
        if not (row.get("trial_id") == ident and row.get("strategy") == ADAPTIVE):
            continue
        rows[row["day"]] = {**row, "decisions": [], "fills": 0, "orders": 0,
                            "exposure": row.get("exposure", row["invested"] / row["equity"]),
                            "observed": bool(row.get("forward_observed") and row.get("finalized")
                                             and row.get("opening_equity"))}
    # A healthy market recorder can cover the whole day while the owner-selected
    # strategy began later. Do not compare a partial trial to full-day controls.
    for event in store.events("paper", "strategy_transition", 5000):
        if event.get("action") != "paper-trial" or event.get("approval") != ident:
            continue
        at = datetime.fromisoformat(event["at"]).astimezone(IST)
        day = str(at.date())
        if day in rows:
            hours = (store.get("nse-hours/" + day) or {}).get("hours")
            if not hours or at > datetime.fromisoformat(hours[0]) + 4 * FIVE:
                rows[day].update(observed=False, partial_start=True)
    for kind in ("fill", "order"):
        before = None
        while True:
            page = store.event_page("paper", kind, 500, before)
            for event in page["items"]:
                day = str(datetime.fromisoformat(event["at"]).astimezone(IST).date())
                if day not in rows:
                    continue
                if kind == "fill":
                    rows[day]["fills"] += 1
                elif event.get("status") == "submitted":
                    rows[day]["orders"] += 1
                    rows[day]["decisions"].append((event["side"], event["key"], event["qty"]))
            if not page["next"]:
                break
            before = tuple(map(int, page["next"].split(".")))
    for row in rows.values():
        row["decisions"].sort()
    return rows


def publish_result(store, kind, result):
    require(kind in {FORWARD, HISTORICAL}, "Unknown evaluation")
    def save(old):
        if kind == HISTORICAL and old.get("passed") and not result.get("id"):
            return old, []
        if old.get("id") == result.get("id") and old.get("complete") and kind == FORWARD:
            return old, []
        return result, [Event.make("evaluation", datetime.now(IST), evaluation=result.get("id"),
                                   status=result["status"], matched=result["matched"])]
    return change(store, kind, save)


def refresh_session(store, root, day, capital):
    """Check sealed evidence in a background thread. Never issue a trial permission."""
    root = Path(root)
    directory = root / day
    if not directory.is_dir():
        return
    current = store.read(COVERAGE)[1] or {}
    fingerprint = digest(sorted(p.name for p in directory.glob("*.parquet")))
    saved = current.get("days", {}).get(day) or {}
    if saved.get("data") != fingerprint or saved.get("build") != implementation():
        try:
            report = coverage(directory)
        except (KeyError, ValueError, TypeError, OSError, IndexError) as exc:
            report = {"day": day, "qualified": False, "data": fingerprint,
                      "issues": [str(exc)[:120] if isinstance(exc, ValueError) else type(exc).__name__]}
        report["build"] = implementation()
        current = record_coverage(store, [report])
    # Only use dates available in this root. A separate import never gets
    # silently interleaved with the mounted private tape.
    reports = [r for d, r in sorted(current["days"].items()) if d <= day and (root / d).is_dir()]
    stamp = digest([implementation(), [r.get("data") for r in reports]])
    # The current paper comparison and the independent selection study can
    # run on the same recorder. Neither gets to authorize a different strategy.
    try:
        state = store.read("paper")[1] or {}
        if state.get("strategy") == ADAPTIVE and state.get("breakout_approval"):
            previous = store.read(FORWARD)[1] or {}
            current = previous.get("id") == state["breakout_approval"]
            if not current or not (previous.get("complete") or previous.get("tape") == stamp):
                result = forward(store, root, reports)
                publish_result(store, FORWARD, {**result, "tape": stamp, "trial_kind": state.get("trial_kind")})
    finally:
        refresh_historical(store, root, reports, capital, stamp)


def refresh_historical(store, root, reports, capital, stamp):
    previous = store.read(HISTORICAL)[1] or {}
    if previous.get("id") or previous.get("tape") == stamp:
        return
    if len(consecutive(reports)) >= MINIMUM_TAPE:
        key = "historical-evaluation"
        from ..store import identity
        if not store.lease(key, identity(), datetime.now(IST).timestamp(), 86400):
            return
    result = historical(store, root, reports, capital)
    if not result.get("id"):
        result["tape"] = stamp
    publish_result(store, HISTORICAL, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("inspect", "historical", "forward", "import"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--study", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--license-inr", type=float)
    parser.add_argument("--budget-inr", type=float)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    if args.task == "import":
        require(args.source, "Specify the normalized licensed sample")
        print(json.dumps(import_archive(args.source, args.root, fees_inr=args.license_inr,
                                        budget_inr=args.budget_inr), indent=2))
        return
    cfg = Settings.load()
    if args.publish:
        store = cfg.open_store()
    else:
        args.root.mkdir(parents=True, exist_ok=True)
        store = SQLiteStore(args.root / "_experiments.db")
    try:
        reports = inventory(args.root)
        study = json.loads(args.study.read_text(encoding="utf-8")) if args.study else None
        result = record_coverage(store, reports, study)
        if args.task == "historical":
            result = historical(store, args.root, reports, cfg.capital)
            publish_result(store, HISTORICAL, result)
        elif args.task == "forward":
            result = forward(store, args.root, reports)
            publish_result(store, FORWARD, result)
        print(json.dumps(result, indent=2, allow_nan=False))
    finally:
        store.close()


if __name__ == "__main__":
    main()
