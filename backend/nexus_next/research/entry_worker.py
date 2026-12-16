"""Durable entry experiments, with no write path to paper permissions or orders."""

import asyncio
from datetime import date, datetime, timedelta
import json
from math import prod
import os
from pathlib import Path
import sys

from ..domain import IST, utcstamp
from ..data.final_closes import correction_key
from ..execution.closing import REGISTER
from ..journal import Event
from ..policy import ADAPTIVE, digest, implementation
from ..signals.entries import CORE, LABELS, PAPER_RULE, QUESTIONS, SHADOW
from ..signals.prediction import calibrated_fit
from ..store import identity
from .analysts import VERSION, analyze_day, evidence, finalized
from .entry_lab import fingerprint
from .evaluate import paired_excess

LAB = "entry-lab-v1"
MIN_PROSPECTIVE = 20
TTL = 900
STUDY_AFTER = "2026-12-16"
STUDY_SIZE = 60
STUDY_RULES = (PAPER_RULE, *SHADOW)


def study_day(report):
    """Keep the same eligible dates and opening cash for every intraday arm."""
    if (report["day"] <= STUDY_AFTER or not report["complete"] or report.get("start")
            or report.get("opening", 0) <= 0 or not report.get("data")):
        return None
    cases = report["cases"]
    fields = ("net", "double_cost_net", "stocks", "bought", "decisions", "drawdown")
    compact = {}
    for key in STUDY_RULES:
        row = cases.get(key, {})
        if (not row.get("flat") or row.get("opening") != report["opening"]
                or any(row.get(k) is None for k in fields)):
            return None
        compact[key] = {k: row[k] for k in fields}
    return {"data": report["data"], "cases": compact}


def fixed_study(days):
    """Descriptive only. Never feeds the proposal shortlist or trading permissions."""
    selected = sorted(days)[:STUDY_SIZE]
    result = {"after": STUDY_AFTER, "target": STUDY_SIZE, "matched": len(selected),
              "start": selected[0] if selected else None, "end": selected[-1] if selected else None,
              "rows": {}}
    if not selected:
        return result
    for key in STUDY_RULES:
        rows = [days[d]["cases"][key] for d in selected]
        totals = {k: sum(row[k] for row in rows) for k in ("net", "double_cost_net", "stocks", "bought")}
        result["rows"][key] = {
            **totals, "worst_day": min(row["net"] for row in rows),
            "changed": sum(row["decisions"] != days[d]["cases"][PAPER_RULE]["decisions"]
                           for d, row in zip(selected, rows, strict=True)),
            "net_bps": 10000 * totals["net"] / totals["bought"] if totals["bought"] else None,
            "worst_intraday_drawdown": max(row["drawdown"] for row in rows),
        }
    return result


def change(store, update, event=None):
    for _ in range(5):
        rev, state = store.read(LAB)
        new = update(state or {})
        if store.commit(LAB, rev, new, [event] if event else []):
            return new
    raise RuntimeError("Concurrent entry replay update")


def dated_reports(store, state, *, before=None, limit=60):
    keys = [k for day, k in sorted(state.get("reports", {}).items()) if not before or day < before]
    records = store.get_many(keys[-limit:])
    return [records[k] for k in keys[-limit:] if k in records and records[k]["build"] == implementation()]


def retained(store, cutoff):
    """Only hypotheses tested on later dates and known before validation may advance."""
    state = store.read(LAB)[1] or {}
    if state.get("build") != implementation():
        return []
    return sorted(k for k, item in state.get("board", {}).items()
                  if k in QUESTIONS and item.get("status") == "retained" and item["end"] < cutoff)


def public_view(state):
    if not state:
        return None
    active = state.get("build") == implementation()
    return {"work": state.get("work"), "labels": LABELS, "control": PAPER_RULE,
            "study": fixed_study(state.get("study_days", {}) if active else {}),
            "version_current": active, "latest": state.get("latest") if active else None,
            "model": state.get("model") if active else None, "board": state.get("board") if active else {},
            "sessions": len(state.get("reports", {})) if active else 0,
            "blocked": state.get("blocked", {})}


def evaluate_rule(rule, proposed, reports):
    # Same-day results are development only. A suggestion received after the
    # close cannot retrospectively earn independent credit for that session.
    days = [r for r in reports if r["day"] > proposed and r["complete"] and rule in r["cases"] and PAPER_RULE in r["cases"]]
    item = {"first_proposed": proposed, "matched": len(days), "required": MIN_PROSPECTIVE,
            "status": "collecting"}
    if not days:
        return item
    item["end"] = days[-1]["day"]
    if len(days) < MIN_PROSPECTIVE:
        return item
    # Freeze the first independent sample, including failures. A rolling window
    # must not turn repeated opportunities to fail into one lucky pass.
    days = days[:MIN_PROSPECTIVE]
    left = [r["cases"][rule] for r in days]
    right = [r["cases"][PAPER_RULE] for r in days]
    def curve(rows):
        path = {"0000-00-00": 1.0}
        level = 1.0
        for report, row in zip(days, rows):
            level *= 1 + row["net"] / row["opening"]
            path[report["day"]] = level
        return path
    def drawdown(rows):
        peak = level = 1
        worst = 0
        for row in rows:
            level *= 1 + row["net"] / row["opening"]
            peak = max(peak, level)
            worst = max(worst, 1 - level / peak, row["drawdown"])
        return worst
    def growth(rows, key="net"):
        return prod(1 + row[key] / row["opening"] for row in rows) - 1
    ci = paired_excess(curve(left), curve(right), block=5, samples=5000)
    mid = len(days) // 2
    checks = {
        "net": growth(left) > max(0, growth(right)),
        "stress": growth(left, "double_cost_net") > 0,
        "drawdown": drawdown(left) < .05 and drawdown(left) <= drawdown(right),
        "confidence": ci.get("interval_95", [0])[0] > 0,
        "both_halves": growth(left[:mid]) > growth(right[:mid]) and growth(left[mid:]) > growth(right[mid:]),
        "traded": sum(x["stocks"] for x in left) >= 20,
        "changed": sum(a["decisions"] != b["decisions"] for a, b in zip(left, right)) >= 5,
    }
    return {**item, "matched": len(days), "end": days[-1]["day"], "checks": checks, "confidence": ci,
            "status": "retained" if all(checks.values()) else "rejected"}


def feedback(reports):
    return {r["day"]: {k: [round(v["net"] / 100, 2), round(v["bought"] / 100, 2)]
                        for k, v in r["cases"].items() if v["flat"]} for r in reports[-2:]}


def plan(store, root, now):
    """Oldest outstanding recent sealed paper day. Never read a running session."""
    build = implementation()
    state = store.read(LAB)[1] or {}
    reports = state.get("reports", {}) if state.get("build") == build else {}
    closes = [x for x in store.events("paper", "close", 10) if x.get("strategy") == ADAPTIVE]
    for close in reversed(closes):
        day = close["day"]
        if (date.fromisoformat(day) > now.date() or not (root / day).is_dir()
                or not close.get("opening_equity")):
            continue
        if day in reports:
            if state.get("recordings", {}).get(day) == fingerprint(root / day):
                continue
        if day == str(now.date()) and not finalized(store, close, now):
            continue
        blocked = state.get("blocked", {}).get(day)
        if blocked and blocked.get("build") == build and now < datetime.fromisoformat(blocked["retry_at"]):
            continue
        if now < datetime.fromisoformat(close["at"]) + timedelta(minutes=2):
            continue
        if not any((root / day).glob("*.parquet")):
            continue
        return close
    return None


def make_spec(store, directory, close, capital, notes, now):
    state = store.read(LAB)[1] or {}
    day = close["day"]
    prior = dated_reports(store, state, before=day)
    proposals = dict(state.get("proposals", {})) if state.get("build") == implementation() else {}
    for note in notes:
        rule = note.get("proposal")
        if note.get("status") == "available" and rule in QUESTIONS:
            proposals.setdefault(rule, max(day, str(now.date())))
    active = sorted(k for k in proposals if k in QUESTIONS and (
        state.get("board", {}).get(k, {}).get("status") != "rejected"
        or any(n.get("proposal") == k for n in notes)))
    examples = [x for report in prior for x in report["labels"] if report["cases"]["baseline"]["flat"]]
    model = calibrated_fit(examples, day) or calibrated_fit(examples, day, pilot=True)
    # Start on the first actual paper-trial decision if the activation was
    # mid-session. Missing sessions must never masquerade as a flat day.
    transition = next((e for e in store.events("paper", "strategy_transition", 100)
                       if e.get("action") == "paper-trial" and str(datetime.fromisoformat(e["at"])
                          .astimezone(IST).date()) == day), None)
    start = transition["at"] if transition else None
    if start:
        hours = (store.get("nse-hours/" + day) or {}).get("hours")
        if hours and datetime.fromisoformat(start) <= datetime.fromisoformat(hours[0]) + timedelta(minutes=20):
            start = None
    opening = close["opening_equity"]
    earlier = [x for x in store.events("paper", "close", 5000) if x["day"] < day]
    peak = max([capital, opening, *(x["equity"] for x in earlier)])
    verified = (store.read(REGISTER)[1] or {}).get("days", {})
    final = verified.get(day) or {}
    opening = verified.get(close.get("prior"), {}).get("equity", opening)
    marks = None
    official = store.get("official-record/" + final["id"]) if final.get("id") else None
    if official:
        files = store.get("nse-final-close/" + day)
        if (files or {}).get("evidence") != official["evidence"]:
            files = store.get(correction_key(day, official["evidence"]))
        if files and files["evidence"] == official["evidence"]:
            marks = {"day": day, "id": final["id"], "closes": {
                k: v[4] for k, v in files["cash"].items() if v[0][:10] == day and v[4] > 0}}
    previous = prior[-1].get("carry") if prior and prior[-1]["complete"] else None
    return {"day": day, "data": fingerprint(directory), "marks": marks, "previous": previous, "build": implementation(), "capital": capital,
            "opening": opening, "peak": peak, "closing_peak": peak, "start": start,
            "rules": active, "model": model}, proposals, prior


def save(store, spec, result, proposals, prior, data, notes, close):
    day = spec["day"]
    if any(result[k] != spec[k] for k in ("build", "day", "data", "opening")):
        raise ValueError("Incompatible entry replay")
    rows = result["cases"]
    if not set((*CORE, *spec["rules"])).issubset(rows):
        raise ValueError("Missing entry comparisons")
    complete = (bool(close.get("observed")) and not result.get("start")
                and all(row["flat"] and row["scans"] >= .90 * max(1, result["expected_windows"] - 4)
                        for row in rows.values()))
    report = {**result, "complete": complete, "inputs": data, "notes": notes,
              "model_id": digest(spec["model"]), "request": digest(spec)}
    # The model trained *after* this replay can first be used on a later day.
    labels = [x for r in [*prior, report] for x in r["labels"] if r["cases"]["baseline"]["flat"]]
    cutoff = str(date.fromisoformat(day) + timedelta(days=1))
    next_model = calibrated_fit(labels, cutoff) or calibrated_fit(labels, cutoff, pilot=True)
    if next_model:
        store.put("entry-model/" + digest(next_model), next_model)
    model_status = {"labels": len(labels), "days": len(set(r["entry_day"] for r in labels)),
                    "status": "collecting", "score": report["model"]}
    if next_model:
        model_status.update(status="pilot" if next_model["pilot"] else "validation",
                            id=digest(next_model), trained=next_model["samples"],
                            calibrated=next_model["calibration"]["samples"], cutoff=next_model["cutoff"])
    key = "entry-result/" + digest(report)
    store.put(key, report)
    board = {}
    old = store.read(LAB)[1] or {}
    for rule, proposed in proposals.items():
        saved = old.get("board", {}).get(rule, {})
        if old.get("build") == spec["build"] and saved.get("status") in ("retained", "rejected"):
            board[rule] = saved
        else:
            board[rule] = evaluate_rule(rule, proposed, [*prior, report])
    event = Event.make("entry_comparison", datetime.now(IST), day=day, result=key,
                       build=spec["build"], data=spec["data"], cases=list(rows))
    def publish(state):
        same_build = state.get("build") == spec["build"]
        reports = dict(state.get("reports", {})) if same_build else {}
        study = dict(state.get("study_days", {})) if same_build else {}
        # A corrected recording replaces its date. Never use a moving lookback
        # or select a different set of days per variant.
        if len(study) < STUDY_SIZE or day in study:
            study.pop(day, None)
            sample = study_day(report)
            if sample and not any(x["data"] == sample["data"] for x in study.values()):
                study[day] = sample
        reports[day] = key
        recordings = dict(state.get("recordings", {})) if state.get("build") == spec["build"] else {}
        recordings[day] = spec["data"]
        blocked = {k: v for k, v in state.get("blocked", {}).items() if k != day}
        if day < max(reports):
            return {**state, "blocked": blocked, "reports": reports, "recordings": recordings, "study_days": study,
                    "work": {"stage": "complete", "day": day, "percent": 100}}
        return {"build": spec["build"], "reports": reports, "recordings": recordings, "board": board, "proposals": proposals,
                "study_days": study,
                "blocked": blocked,
                "model": model_status, "work": {"stage": "complete", "day": day, "percent": 100},
                "latest": {"carry": (report.get("carry") or {}).get("summary"), "day": day, "complete": complete, "cases": rows, "notes": notes,
                           "inputs": data, "data": spec["data"], "result": key,
                           "windows": result["windows"], "expected_windows": result["expected_windows"]}}
    return change(store, publish, event)


async def child(directory, spec, notify):
    # No provider keys, account details or database credentials go into the
    # offline interpreter. Restrict native math threads as well as process count.
    env = {k: v for k, v in os.environ.items() if k.upper() in
           ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "LANG", "VIRTUAL_ENV", "PYTHONPATH")}
    if env.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.pathsep.join(str(Path(d).resolve()) for d in env["PYTHONPATH"].split(os.pathsep))
    env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", PYTHONIOENCODING="utf8")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-m", "nexus_next.research.entry_lab", str(directory.resolve()),
        cwd=str(Path(__file__).resolve().parents[2]), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=4 * 1024 * 1024)
    try:
        proc.stdin.write(json.dumps(spec, allow_nan=False).encode())
        await proc.stdin.drain()
        proc.stdin.close()
        result = None
        while True:
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), 45)
            except asyncio.TimeoutError:
                await notify({})
                continue
            if not line:
                break
            message = json.loads(line)
            if "result" in message:
                result = message["result"]
            else:
                await notify(message)
        if await proc.wait() or not result:
            raise ValueError("Replay incomplete. Check sealed recording, benchmarks and available resources.")
        return result
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def review_close(research, settings, now):
    """Run independently of the CPU replay queue, only after today's official close."""
    if not settings.review_after_close:
        return
    store = research.store
    day = str(now.astimezone(IST).date())
    key = f"{VERSION}/{day}/bundle"
    saved = await asyncio.to_thread(store.get, key)
    if saved:
        return saved
    closes = await asyncio.to_thread(store.events, "paper", "close", 1)
    if not closes or closes[0].get("strategy") != ADAPTIVE or closes[0]["day"] != day:
        return
    close = closes[0]
    if not await asyncio.to_thread(finalized, store, close, now):
        return
    if not await asyncio.to_thread(store.lease, key, identity(), now.timestamp(), TTL):
        return
    state = (await asyncio.to_thread(store.read, LAB))[1] or {}
    history = await asyncio.to_thread(dated_reports, store, state, before=day, limit=2)
    data, notes = await analyze_day(research, day, close, feedback(history), settings=settings)
    bundle = {"data": data, "notes": notes}
    primary = next((n for n in notes if n.get("status") == "available"), None)
    if primary:
        await asyncio.to_thread(store.put, f"research/{day}/daily",
                                {**primary, "role": "daily", "entry_analysis": True})
    await asyncio.to_thread(store.put, key, bundle)
    return bundle


async def run_next(research, root, capital, now, *, settings, execute=child):
    """One durable job per invocation. Interrupted jobs resume by replaying a whole day."""
    store, owner = research.store, identity()
    root = Path(root)
    close = await asyncio.to_thread(plan, store, root, now)
    if not close:
        return
    day = close["day"]
    if not await asyncio.to_thread(store.lease, LAB, owner, datetime.now(IST).timestamp(), TTL):
        return
    status = {"stage": "reviewing", "day": day, "percent": 0}
    async def notify(fields):
        if not await asyncio.to_thread(store.lease, LAB, owner, datetime.now(IST).timestamp(), TTL):
            raise RuntimeError("Research lease lost")
        status.update(fields, updated=utcstamp(datetime.now(IST)))
        await asyncio.to_thread(change, store, lambda state: {**state, "work": dict(status)})
    try:
        # A second worker can see the old plan just before lease handover.
        current = await asyncio.to_thread(plan, store, root, now)
        if not current or current["day"] != day:
            return
        await notify({})
        bundle = await asyncio.to_thread(store.get, f"{VERSION}/{day}/bundle")
        if not bundle and settings.review_after_close and day == str(now.astimezone(IST).date()):
            bundle = await review_close(research, settings, now)
            if not bundle:  # Another scheduler owns the daily review.
                return
        if bundle:
            data, notes = bundle["data"], bundle["notes"]
        else:
            data, notes = await asyncio.to_thread(evidence, store, day, close), []
        await notify({"stage": "preparing", "notes": notes})
        spec, proposals, prior = await asyncio.to_thread(make_spec, store, root / day, close, capital, notes, now)
        result = await asyncio.wait_for(execute(root / day, spec, notify), timeout=3 * 3600)
        await notify({"stage": "checking"})
        if spec["marks"] and not result.get("carry"):
            raise ValueError("Missing overnight comparison")
        if await asyncio.to_thread(fingerprint, root / day) != spec["data"]:
            raise ValueError("Recording changed")
        return await asyncio.to_thread(save, store, spec, result, proposals, prior, data, notes, close)
    except (ValueError, OSError, TimeoutError, KeyError, TypeError, ArithmeticError) as exc:
        await notify({"stage": "retry", "error": type(exc).__name__})
        reason = {"error": type(exc).__name__, "build": implementation(),
                  "retry_at": utcstamp(datetime.now(IST) + timedelta(minutes=30))}
        await asyncio.to_thread(change, store, lambda s: {
            **s, "blocked": {**s.get("blocked", {}), day: reason}})
        raise
    finally:
        await asyncio.to_thread(store.lease, LAB, owner, datetime.now(IST).timestamp(), 0)
