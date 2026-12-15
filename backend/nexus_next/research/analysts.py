"""Post-close entry diagnostics. Only anonymous, numeric aggregates leave the store."""

import asyncio
from datetime import datetime, timedelta
import json

import httpx

from ..domain import IST, utcstamp
from ..execution.closing import REGISTER
from ..policy import digest
from ..signals.entries import LABELS, QUESTIONS
from ..store import identity
from .providers import REPORT_OUTPUT_TOKENS

SERVICES = {
    "freemodel": ("https://freemodel.in/v1/chat/completions", "gpt-6.2-astra"),
    "groq": ("https://api.groq.com/openai/v1/chat/completions", "openai/gpt-oss-120b"),
}
VERSION = "entry-analysis-close-v2"
ALLOWED = {k: LABELS[k] for k in QUESTIONS}


def journal(store, day, kind):
    """Read a whole session, including fills outside the dashboard page."""
    before = None
    result = []
    while True:
        page = store.event_page("paper", kind, 500, before)
        for event in page["items"]:
            stamp = datetime.fromisoformat(event["at"]).astimezone(IST).date().isoformat()
            if stamp < day:
                return result[::-1]
            if stamp == day:
                result.append(event)
        if not page["next"]:
            return result[::-1]
        before = tuple(map(int, page["next"].split(".")))


def evidence(store, day, close):
    fills = journal(store, day, "fill")
    signals = journal(store, day, "signal")
    submitted = {s["order_id"]: s for s in signals if s.get("order_id")}
    marks = (store.read(REGISTER)[1] or {}).get("days", {})
    settled = marks.get(day, {})
    prior = marks.get(close.get("prior"), {})
    trades = {}
    for row in fills:
        buy = row["side"] == "BUY"
        key = row["key"]
        if buy and row["order_id"] in submitted and key not in trades:
            signal = submitted[row["order_id"]]
            trades[key] = {"signal": signal, "qty": 0, "net": 0, "fees": 0, "friction": 0, "value": 0}
        if key not in trades:
            continue
        trade = trades[key]
        trade["qty"] += row["qty"] if buy else -row["qty"]
        fees = sum(row["fees"].values())
        trade["fees"] += fees
        trade["friction"] += row.get("slippage_paise", 0) + row.get("spread_paise", 0)
        value = row["qty"] * row["price"]
        if buy:
            trade["value"] += value
        trade["net"] += (-value if buy else value) - fees
    done = [t for t in trades.values() if t["qty"] == 0]

    def group(rows):
        return [len(rows), sum(t["net"] > 0 for t in rows),
                round(sum(t["net"] for t in rows) / 100, 2),
                round(sum(t["value"] for t in rows) / 100, 2)]

    def late(s):
        if "seconds_left" in s:
            return s["seconds_left"] < 1800
        # Older signals predate the stored remaining-time field.
        return datetime.fromisoformat(s["at"]).astimezone(IST).strftime("%H:%M") >= "14:30"

    tests = {
        "weak": lambda s: s.get("condition") == "weak",
        "mixed": lambda s: s.get("condition") == "mixed",
        "late": late,
        "breakout": lambda s: s["setup"] == "breakout",
        "pullback": lambda s: s["setup"] == "pullback",
        "positive_sector": lambda s: s.get("strength", {}).get("sector", 0) > 0,
        "volume_2x": lambda s: s.get("relative_volume", 0) >= 2,
    }
    return {
        "date": day, "complete_session": bool(close.get("observed")),
        "official_day_net_inr": round((settled.get("equity", close["equity"]) -
                                      prior.get("equity", close["opening_equity"])) / 100, 2),
        "overnights": close.get("overnights", 0),
        "prior_position_sales": sum(f["side"] == "SELL" and f["key"] not in trades for f in fills),
        "signals": len(signals), "submitted_buys": len(submitted), "buy_fills": sum(f["side"] == "BUY" for f in fills),
        "unfilled_buys": len(set(submitted) - {f["order_id"] for f in fills}),
        "unclosed": len(trades) - len(done), "all": group(done),
        "groups": {name: group([t for t in done if test(t["signal"])]) for name, test in tests.items()},
        "fees_inr": round(sum(t["fees"] for t in done) / 100, 2),
        "impact_spread_inr": round(sum(t["friction"] for t in done) / 100, 2),
        "wins_before_friction": sum(t["net"] + t["fees"] + t["friction"] > 0 for t in done),
        "projected_move_inr": round(sum(t["value"] * t["signal"].get("expected_gross", 0) for t in done) / 100, 2),
    }


def prompt_for(provider, data, feedback):
    focus = ("price confirmation, false breakouts and market participation" if provider == "freemodel"
             else "execution drag, weak fills, time left and opportunity cost")
    def named(values):
        return dict(zip(("stocks", "wins", "netINR", "buysINR"), values, strict=True))
    evidence = {**data, "all": named(data["all"]), "groups": {
        k: named(v) for k, v in data["groups"].items()}}
    return (
        "NSE paper journal. Groups count only completed same-day trades. Open and prior positions affect official day P&L separately. Study " + focus + ". "
        'Only JSON {"proposal":"one exact menu key","review":"hypothesis and falsification in 40 words"}. '
        "Overlapping groups. Control needs fresh breakout or pullback, excludes weak markets, needs 30 minutes and 2x costs after time adjustment. "
        "Prior tests show [netINR,buysINR]. Less exposure is not proof. Do not repeat statistics or give orders. "
        + json.dumps({"menu": ALLOWED, "session": evidence, "prior": feedback}, separators=(",", ":"), allow_nan=False)
    )


def factual_review(data, rule):
    stocks, wins, pnl, _ = data["all"]
    costs = data["fees_inr"] + data["impact_spread_inr"]
    return (f"{wins} of {stocks} same-day trades profitable. Net INR {pnl:,.2f} after INR {costs:,.2f} "
            f"in simulated costs. Proposed comparison: {LABELS[rule]}. "
            "Compare net results, trading activity and drawdown on later sessions.")


def parse(content):
    if not isinstance(content, str) or len(content) > 8000:
        raise ValueError("Invalid research reply")
    raw = content.strip()
    if raw.startswith("```") and raw.endswith("```"):
        raw = raw[3:-3].strip().removeprefix("json").strip()
    result = json.loads(raw)
    if (not isinstance(result, dict) or set(result) != {"review", "proposal"}
            or not isinstance(result["review"], str) or not result["review"].strip()
            or not isinstance(result["proposal"], str) or result["proposal"] not in ALLOWED):
        raise ValueError("Unrecognized entry hypothesis")
    return result["review"].strip()[:1500], result["proposal"]


def finalized(store, close, now):
    day = close["day"]
    if str(now.astimezone(IST).date()) != day or not close.get("observed"):
        return False
    hours = (store.get("nse-hours/" + day) or {}).get("hours")
    mark = (store.read(REGISTER)[1] or {}).get("days", {}).get(day)
    return bool(hours and len(hours) == 2 and mark and mark.get("id")
                and mark.get("watermark") == close["at"]
                and mark.get("observed_equity", mark.get("equity")) == close["equity"]
                and datetime.fromisoformat(hours[1]) <= datetime.fromisoformat(close["at"]) <= now
                and datetime.fromisoformat(hours[1]) + timedelta(hours=2, minutes=30) <= now
                and datetime.fromisoformat(mark["finalized_at"]) <= now)


async def consult(research, provider, data, feedback, *, settings, close):
    """One cached, budgeted call per provider and day. Never execute a response."""
    store, day = research.store, data["date"]
    key = f"{VERSION}/{day}/{provider}"
    url, model = SERVICES[provider]
    prompt = prompt_for(provider, data, feedback)
    now = datetime.now(IST)
    if (not settings.review_after_close or day != close["day"]
            or not await asyncio.to_thread(finalized, store, close, now)):
        return {"provider": provider, "status": "skipped"}
    basis = {"day": day, "provider": provider, "model": model, "input": digest(prompt)}
    saved = await asyncio.to_thread(store.get, key)
    if saved:
        return saved
    if not research.keys.get(provider):
        return {**basis, "status": "unavailable", "reason": "API key unavailable"}
    if not await asyncio.to_thread(store.lease, key, identity(), now.timestamp(), 480):
        return {**basis, "status": "pending"}
    saved = await asyncio.to_thread(store.get, key)
    if saved:
        return saved
    attempt_key = "attempt/" + key
    rev, previous = await asyncio.to_thread(store.read, attempt_key)
    # No provider retries on timeout or restart. The next day's review gets
    # new evidence. The independent numerical replay still runs today.
    if previous:
        return previous
    if await asyncio.to_thread(store.get, f"entry-analysis-v1/{day}/{provider}"):
        return {**basis, "status": "skipped", "reason": "Previous development review excluded"}
    if provider == "freemodel":
        reason = await asyncio.to_thread(research.reserve_freemodel, day + "/entries", prompt)
        if reason:
            return {**basis, "status": "unavailable", "reason": reason}
    attempt = {**basis, "status": "unavailable", "reason": "Interrupted request"}
    if not await asyncio.to_thread(store.commit, attempt_key, rev, attempt, []):
        return {**basis, "status": "pending"}
    try:
        response = await research.http.post(
            url, headers={"Authorization": "Bearer " + research.keys[provider]},
            json={"model": model, "messages": [{"role": "user", "content": prompt}],
                  "max_tokens": 600 if provider == "freemodel" else REPORT_OUTPUT_TOKENS},
            follow_redirects=False, timeout=150)
        response.raise_for_status()
        body = response.json()
        text, proposal = parse(body["choices"][0]["message"]["content"])
        usage = body.get("usage") or {}
        result = {**basis, "status": "available", "text": text, "proposal": proposal,
                  "at": utcstamp(datetime.now(IST)),
                  "usage": {k: usage[k] for k in ("total_tokens", "prompt_tokens", "completion_tokens")
                            if isinstance(usage, dict) and type(usage.get(k)) is int}}
    except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError, ArithmeticError) as exc:
        attempt["reason"] = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        await asyncio.to_thread(store.commit, attempt_key, rev + 1, attempt, [])
        return attempt
    await asyncio.to_thread(store.put, key, result)
    return result


async def analyze_day(research, day, close, feedback, *, settings):
    data = await asyncio.to_thread(evidence, research.store, day, close)
    if not settings.review_after_close or not data["complete_session"]:
        return data, []
    notes = await asyncio.gather(*(consult(research, name, data, feedback, settings=settings, close=close)
                                   for name in SERVICES))
    notes = [dict(note) for note in notes]
    for note in notes:
        if note.get("status") == "available":
            # Keep the original response in the private immutable cache. Human-
            # facing figures and all comparisons come from reconciled events.
            note["text"] = factual_review(data, note["proposal"])
    return data, notes
