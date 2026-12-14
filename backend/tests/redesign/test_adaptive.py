"""Owner-independent accounting, signal and risk invariants for the single paper book."""

from copy import deepcopy
from datetime import timedelta

import pytest

from nexus_next.domain import Quote, utcstamp
from nexus_next.execution.closing import REGISTER, append, finalize, overlay, value_close
from nexus_next.execution.costs import LATENCY_MS, TARIFF, estimate, impact_price
from nexus_next.execution.paper import apply_fill, match
from nexus_next.journal import new_book
from nexus_next.policy import ADAPTIVE, BASE, PAPER_ONLY, implementation, schedule_paper
from nexus_next.portfolio import submit_intent
from nexus_next.protection import assess, groups, intervene, limits_for, thresholds
from nexus_next.signals.adaptive import (
    afternoon, detect, economics, fresh_disclosures, protect, scan,
)
from nexus_next.signals.prediction import FEATURES, fit, predict
from nexus_next.signals.regime import analyze
from nexus_next.worker import PortfolioWorker

CAPITAL = 100_000_000
STRONG = {"valid": True, "condition": "strong", "cap": 0.95}
HISTORY = [0.01, -0.01] * 30


def book():
    state = new_book(CAPITAL, "monthly")
    state.update(adaptive=True, entries_authorized=True, tariff=TARIFF, cadence="signals",
                 last_session="2026-12-01", breakout_attempts={})
    return state


def quote(now, bid=100, size=4000):
    return Quote(at=now, last=bid, bid=bid, ask=bid + 0.05, bid_size=size, ask_size=size, lower=60, upper=140)


def holding(qty=200, price=10000, stop=9700):
    return {"qty": qty, "mark": price, "tick": 5, "cost": qty * price, "symbol": "TEST", "sector": "IT",
            "inherited": True, "inherited_stop": stop, "opened_session": "2026-11-30"}


def position(**overrides):
    result = holding()
    result.pop("inherited")
    result.pop("inherited_stop")
    result.update(opened_session="2026-12-01",
                  breakout={"entry": 10000, "target": 10400, "risk": 200, "stop": 9800,
                            "sessions": 1, "last_session": "2026-12-01", "setup": "breakout"})
    result.update(overrides)
    return result


def signal_inputs(inputs, now):
    session, snap, _ = inputs
    first = snap.rows[0].member.key
    prices = {"days": [str(session.prior)], "nifty_sma50": snap.index_close * 0.99,
              "nifty_adjusted": snap.index_close, "index_returns": HISTORY, "rows": {}}
    data = {"index": snap.index_close * 1.002, "index_at": now, "cutoff": now,
            "swing": {"inputs": {"last_poll": now.isoformat()}, "rows": {}}, "rows": {}}
    for c in snap.rows:
        key = c.member.key
        prices["rows"][key] = {"prior_price": 99.9, "relative": .03, "returns_60": HISTORY}
        data["rows"][key] = {"close": 100.9 if key == first else 100.0, "high": 100.0, "vwap": 100.0,
                             "low": 99.8, "low_tail": 99.9, "relative": 2.0, "typical_range": .03,
                             "candle_at": (now - timedelta(minutes=5)).isoformat()}
    return first, prices, data


@pytest.mark.parametrize("peak,minimum", [
    (1_030_000, 1_015_000), (1_050_000, 1_025_000),
    (1_100_000, 1_050_000), (1_200_000, 1_140_000),
])
def test_profit_lock_monotone_and_verified(peak, minimum):
    state = book()
    state.update(peak=peak * 100, closing_peak=peak * 100, equity=peak * 100)
    intervene(state, True)
    assert thresholds(state)["floor"] == state["protection_floor"] == minimum * 100
    state.update(peak=CAPITAL, closing_peak=CAPITAL, equity=minimum * 100)
    intervene(state, False)
    assert state["risk"] == "normal"
    intervene(state, True)
    assert state["risk"] == "reduce_only" and thresholds(state)["emergency"]
    state["equity"] *= 2
    intervene(state, True)
    assert state["risk"] == "reduce_only"


def test_daily_intervention_half_risk_and_independent_emergency():
    state = book()
    levels = limits_for(state, STRONG)
    assert [levels[k] for k in ("trade_limit", "total_limit", "day_remaining", "group_limit",
                                "overnight_limit", "sector_limit", "name_limit", "gross_limit")] == [
                                    100000, 500000, 750000, 200000, 10000000, 15000000, 5000000, 95000000]
    state.update(peak=102_013_900, closing_peak=101_677_581, equity=100_574_065)
    reduced = limits_for(state, STRONG)
    assert reduced["risk_scale"] == 0.5 and reduced["profit_floor"] == 0
    assert reduced["total_limit"] == 251435
    state.update(peak=CAPITAL, closing_peak=CAPITAL, equity=98_000_000, prior_equity=98_000_000)
    assert thresholds(state)["risk_scale"] == 0.5
    state.update(equity=99_250_000, prior_equity=CAPITAL)
    intervene(state, True)
    assert state["risk"] == "daily_halt" and not assess(state)["available"]
    state.update(equity=95_000_000)
    intervene(state, True)
    assert state["risk"] == "reduce_only"


def test_small_breach_only_sells_the_offending_stock():
    state = book()
    state["positions"] = {str(i): position(qty=20, sector=str(i)) for i in range(20)}
    state["positions"]["0"].update(qty=501, breakout={"stop": 9950})
    before = deepcopy(state)
    result = assess(state, market=STRONG)
    assert state == before
    assert result["violations"] == ["Stock exposure"]
    assert [(r["key"], r["qty"]) for r in result["reductions"]] == [("0", 1)]
    state["positions"]["0"]["qty"] -= 1
    assert not assess(state, market=STRONG)["violations"]


def test_market_trim_is_sparse_deterministic_and_keeps_all_hard_limits():
    state = book()
    state["positions"] = {str(i): position(qty=20, sector=str(i)) for i in range(20)}
    market = {**STRONG, "cap": 0.03999}
    result = assess(state, market=market)
    assert result["violations"] == ["Market exposure"]
    assert 0 < len(result["reductions"]) < 20
    state["positions"] = dict(reversed(state["positions"].items()))
    assert {r["key"] for r in assess(state, market=market)["reductions"]} == {
        r["key"] for r in result["reductions"]}
    for item in result["reductions"]:
        state["positions"][item["key"]]["qty"] -= item["qty"]
    assert not assess(state, market=market)["violations"]
    for reason in ("daily_halt", "reduce_only"):
        state["risk"] = reason
        assert all(r["qty"] == r["held"] for r in assess(state, market=STRONG)["reductions"])
        assert len(assess(state, market=STRONG)["reductions"]) == 20


def test_targeted_sales_respect_sector_and_displayed_depth(inputs):
    session, _, _ = inputs
    state = book()
    state["positions"] = {k: position(qty=376 if k == "B" else 375, breakout={"stop": 9990}) for k in "ABCD"}
    state["positions"]["E"] = position(qty=50, sector="Health")
    quotes = {k: quote(session.opens, size=1 if k == "A" else 4000) for k in "ABCDE"}
    result = assess(state, market=STRONG, quotes=quotes)
    assert result["violations"] == ["Sector exposure"]
    assert all(r["key"] in "BCD" for r in result["reductions"])
    for item in result["reductions"]:
        state["positions"][item["key"]]["qty"] -= item["qty"]
    assert not assess(state, market=STRONG, quotes=quotes)["violations"]


def test_shared_pending_correlation_and_proportional_reduction(inputs):
    s, _, _ = inputs
    state = book()
    prices = {"rows": {k: {"returns_60": HISTORY} for k in "ABC"}}
    state["positions"] = {k: holding(qty=250) for k in "AB"}
    assert not assess(state, prices, STRONG)["violations"]
    submit_intent(state, "C", "TEST", "IT", 250, 10000, s.closes, s.opens, [], "test", 5,
                  breakout={"stop": 9700})
    risk = assess(state, prices, STRONG)
    assert risk["violations"] == ["Correlated stop risk"]
    assert risk["pending_cash"] > 2_500_000 and not risk["reductions"]
    state["orders"].clear()
    state["positions"]["C"] = holding(qty=250)
    preview = assess(state, prices, STRONG)
    assert len(preview["reductions"]) == 3
    assert len({r["qty"] for r in preview["reductions"]}) == 1
    for r in preview["reductions"]:
        state["positions"][r["key"]]["qty"] -= r["qty"]
    assert not assess(state, prices, STRONG)["violations"]
    assert not groups("AB", {})[1]
    assert not groups("AB", {"rows": {"A": {"returns_60": [0] * 60}}})[1]
    assert len(set(groups("AB", {"rows": {"A": {"returns_60": HISTORY},
                                          "B": {"returns_60": [-x for x in HISTORY]}}})[0].values())) == 2
    assert assess(state, prices, {**STRONG, "cap": 0})["gross_limit"] == 0


def test_risk_halt_cancels_pending_buys_preserves_unfilled_exit_and_retries(inputs):
    session = inputs[0]
    state = book()
    state.update(equity=94_000_000, positions={"A": holding()})
    submit_intent(state, "B", "TEST", "IT", 1, 10000, session.closes, session.opens, [], "buy")
    events = []
    now = session.opens + timedelta(minutes=45)
    protect(state, {}, {}, {}, STRONG, {}, session, now, events, BASE, True, True)
    assert list(state["orders"]) == ["A"] and state["orders"]["A"]["side"] == "SELL"
    assert state["positions"]["A"]["exit_due"] and state["risk"] == "reduce_only"
    match(state, {"A": quote(now, 90, 0)}, session, now, events, True)
    assert state["positions"]["A"]["qty"] == 200
    later = now + timedelta(seconds=10)
    match(state, {"A": quote(later, 90, 160)}, session, later, events, True)
    assert state["positions"]["A"]["qty"] == 160
    assert next(e.data for e in events if e.kind == "fill")["price"] < 9000
    match(state, {"A": quote(later, 90, 160)}, session, later, events, True)
    assert state["positions"]["A"]["qty"] == 160
    match(state, {}, session, session.closes, events, False)
    assert not state["orders"] and state["positions"]["A"]["exit_due"]


def test_delayed_partial_entries_and_circuit_changes(inputs):
    session = inputs[0]
    state = book()
    events = []
    prices = {"rows": {"A": {"returns_60": HISTORY}}}
    now = session.opens + timedelta(minutes=20)
    submit_intent(state, "A", "TEST", "IT", 20, 10030, session.closes, now, events,
                  "test", 5, breakout={"stop": 9800, "cutoff": utcstamp(now)})
    def attempt(at, **updates):
        q = quote(at, size=40).model_copy(update=updates)
        match(state, {"A": q}, session, max(at, now), events, True, prices=prices, market=STRONG)
    attempt(now - timedelta(seconds=1))
    attempt(now + timedelta(milliseconds=LATENCY_MS - 1))
    assert not state["positions"]
    when = now + timedelta(milliseconds=LATENCY_MS)
    attempt(when)
    attempt(when)
    assert state["positions"]["A"]["qty"] == 10 and state["orders"]["A"]["remaining"] == 10
    attempt(when + timedelta(seconds=1), upper=100.10)
    assert not state["orders"] and state["positions"]["A"]["qty"] == 10
    assert impact_price(10000, 5, 1000, 4000, True) <= impact_price(10000, 5, 1, 4000, True)
    assert estimate(quote(when), 500, 5) > 0
    with pytest.raises(ValueError):
        apply_fill(state, {"key": "A", "side": "SELL", "remaining": 40, "tick": 5}, 9800, 30,
                   str(session.day), 9800)


def test_patterns_require_completed_break_then_controlled_recovery(inputs):
    now = inputs[0].opens + timedelta(minutes=20)
    state = book()
    row = {"close": 101, "high": 100.5, "vwap": 100, "relative": 1.49}
    assert detect(state, "A", row, now, BASE) is None
    row["relative"] = 1.5
    assert detect(state, "A", row, now, BASE) == "breakout"
    row.update(relative=1.1, prior_vwap=100, prior_low=99.9, prior_high=100.6, prior_close=100.2)
    assert detect(state, "A", row, now + timedelta(minutes=5), BASE) is None
    assert detect(state, "A", row, now + timedelta(minutes=10), BASE) == "pullback"
    row["prior_low"] = 94
    assert detect(state, "A", row, now + timedelta(minutes=15), BASE) is None


def test_market_context_fails_closed_and_ignores_future_data(inputs):
    session, snap, _ = inputs
    now = session.opens + timedelta(minutes=20)
    key, prices, data = signal_inputs(inputs, now)
    analyze_at = lambda d, **kw: analyze(snap, prices, d, now, **kw)[0]
    assert analyze_at(data)["condition"] == "moderate"
    assert analyze_at({**data, "index": snap.index_close * 1.01})["cap"] == 0.95
    assert analyze_at({**data, "index": snap.index_close * 0.96}, mode="continuous")["cap"] == 0
    assert not analyze_at({**data, "index_at": now - timedelta(seconds=21)})["valid"]
    assert not analyze_at({**data, "cutoff": now + timedelta(seconds=1)})["valid"]
    assert not analyze_at({**data, "rows": {key: data["rows"][key]}})["valid"]
    split = {key: [{"kind": "split", "numerator": 2, "denominator": 1, "day": str(session.day)}]}
    prior = prices["rows"][key]["prior_price"]
    prices["rows"][key]["prior_price"] = prior * 2
    assert analyze(snap, prices, data, now, actions=split)[1][key]["vs_index"] > 0


def test_one_book_monitors_and_only_submits_after_authorization(rig, inputs):
    store, _, _, clock = rig
    now = clock + timedelta(minutes=5)
    session, snap, _ = inputs
    key, prices, data = signal_inputs(inputs, now)
    quotes = {key: quote(now, 100.85)}
    worker = PortfolioWorker(store, CAPITAL, single_paper=True, forward=True)
    def visit(at, **kw):
        return worker.tick("paper", session, snap, quotes, at, intraday=data, prices=prices, **kw)
    disabled = visit(now)
    assert disabled["cadence"] == "signals" and not disabled["orders"]
    assert not store.read("weekly")[1] and not store.read("swing")[1]
    signal = store.events("paper", "signal", 1)[0]
    assert signal["status"] == "observed" and signal["expected_net"] > 0
    assert signal["risk_paise"] <= 100000 and signal["cost_paise"] > 0
    visit(now + timedelta(seconds=1))
    assert len(store.events("paper", "signal", 5)) == 1
    approval = {"id": "unit", "approved_day": str(session.prior), "binding": {"parameters": BASE}, "reason": "test"}
    stopped = visit(now + timedelta(seconds=2), approval=approval, recording_ok=False)
    assert not stopped.get("breakout_approval")
    enabled = visit(now + timedelta(seconds=3), approval=approval)
    assert enabled["entries_authorized"] and enabled["breakout_approval"] == "unit"
    assert not visit(now + timedelta(seconds=4), approval=approval, forward_result={
        "id": "unit", "passed": False, "complete": True})["entries_authorized"]


def test_paper_start_never_trades_on_an_earlier_session(rig, inputs):
    store = rig[0]
    session, snap, _ = inputs
    assert store.commit("paper", 0, new_book(CAPITAL, "monthly"), [])
    worker = PortfolioWorker(store, CAPITAL, single_paper=True, forward=True)
    approval = schedule_paper(store, implementation(), session.day + timedelta(days=1),
                              session.opens - timedelta(days=3), CAPITAL)
    now = session.opens + timedelta(minutes=20)
    key, prices, data = signal_inputs(inputs, now)
    result = worker.tick("paper", session, snap, {key: quote(now, 100.85)}, now,
                         intraday=data, prices=prices, approval=approval)
    assert result["strategy"] == "signal-monitoring"
    assert not result.get("breakout_started") and not result["entries_authorized"]
    assert not store.events("paper", "order")


@pytest.mark.asyncio
async def test_paper_start_reduces_inherited_risk_and_waits_for_the_effective_session(rig, inputs):
    store = rig[0]
    session, snap, _ = inputs
    key = snap.rows[0].member.key
    state = new_book(CAPITAL, "monthly")
    state.update(cadence="signals", strategy="signal-monitoring", cash=CAPITAL - 10_000_000,
                 last_session=str(session.prior), last_close=str(session.prior),
                 positions={key: holding(qty=1000, stop=9000)})
    assert store.commit("paper", 0, state, [])
    worker = PortfolioWorker(store, CAPITAL, single_paper=True, forward=True)
    approval = schedule_paper(store, implementation(), session.day, session.opens - timedelta(days=3), CAPITAL)
    marks = {str(session.prior): {"day": str(session.prior), "equity": CAPITAL - 25_000,
                                  "watermark": utcstamp(session.opens - timedelta(days=1))}}
    _, prices, _ = signal_inputs(inputs, session.opens)
    def visit(seconds, *, official=marks):
        now = session.opens + timedelta(seconds=seconds)
        return worker.tick("paper", session, snap, {key: quote(now)}, now, prices=prices,
                           approval=approval, official=official, recording_ok=False)

    assert not visit(-1)["entries_authorized"]
    assert not visit(0, official={})["entries_authorized"]
    started = visit(1)
    assert started["strategy"] == ADAPTIVE and started["trial_kind"] == PAPER_ONLY
    assert started["breakout_seed"]["equity"] == CAPITAL - 25_000
    assert started["orders"][key]["side"] == "SELL"
    assert started["orders"][key]["reason"] == "Proportional risk reduction"
    assert started["positions"][key]["qty"] == 1000
    assert started["risk_summary"]["entry_reserve"] == started["risk_summary"]["trade_limit"] > 0
    filled = visit(3)
    assert 0 < filled["positions"][key]["qty"] < 1000
    assert filled["cash"] > state["cash"] and not filled["orders"]
    assert filled["entries_authorized"] and not filled["risk_summary"]["violations"]
    assert filled["risk_summary"]["entry_reserve"] == 0
    assert not store.read("operator-mode")[1]
    assert len(store.events("paper", "strategy_transition")) == 1
    assert not visit(4)["orders"]

    # An incomplete recording cannot add to evidence or strand the next session
    # without a trusted opening value when the holdings are reconciled.
    soon = session.closes + timedelta(hours=1)
    closed = visit(int((soon - session.opens).total_seconds()))
    row, = store.events("paper", "close")
    assert row["reconciled_holdings"] and row["trial_kind"] == PAPER_ONLY
    assert not row["observed"] and not row["forward_observed"] and closed["valid_sessions"] == 0
    day = str(session.day)
    store.put("nse-final-close/" + day, {"cash": {key.split("|")[-1]: [day, 0, 0, 0, 101]},
                                        "index": [day, 0, 0, 0, 100], "evidence": {}})
    assert await finalize(store, None, soon) == {"verified": 1, "pending": []}
    final = overlay([row], store.read(REGISTER)[1], CAPITAL)[0]
    assert final["finalized"] and not final["forward_observed"]
    assert final["equity"] == closed["cash"] + 10100 * closed["positions"][key]["qty"]

    delta = timedelta(days=1)
    tomorrow = session.model_copy(update={"prior": session.day, "day": session.day + delta,
                                          "opens": session.opens + delta, "closes": session.closes + delta})
    updated = snap.model_copy(update={"prior": session.day, "day": tomorrow.day})
    for offset in (0, 2):
        now = tomorrow.opens + timedelta(seconds=offset)
        result = worker.tick("paper", tomorrow, updated, {key: quote(now)}, now, approval=approval,
                             prices=prices, official=store.read(REGISTER)[1]["days"], recording_ok=False)
    assert result["entries_authorized"] and result["prior_equity"] == final["equity"]
    opening, = store.events("paper", "comparison_open")
    assert opening["seed"]["equity"] == final["equity"] and "breakout_seed" not in opening["seed"]
    assert opening["trial_id"] == approval["id"] and opening["day"] == str(tomorrow.day)


def test_earnings_outage_and_verified_events_reject_signals(inputs):
    session, snap, _ = inputs
    now = session.opens + timedelta(minutes=20)
    key, prices, data = signal_inputs(inputs, now)
    quotes = {key: quote(now, 100.85)}
    market, strengths = analyze(snap, prices, data, now)
    for expected, patch in [
        ("Imminent earnings", {"calendar": {"earnings": [key]}}),
        ("Verified disclosure", {"swing": {"rows": {key: {"event_block": True}}}}),
        ("Verified disclosure feed", {"swing": {"inputs": {"last_poll": now.isoformat(),
                                                          "coverage": {"unavailable": ["NSE"]}}}}),
    ]:
        state, events = book(), []
        scan(state, {**data, **patch}, snap, prices, quotes, session, now, events, [], BASE,
             market, strengths, monitor_only=False)
        assert not state["orders"]
        assert next(e.data["reason"] for e in events if e.kind == "signal").startswith(expected)
    assert not fresh_disclosures(data, now + timedelta(minutes=31))
    facts = {"entry": 10100, "tick": 5, "stop": 9800, "expected_gross": .00001}
    assert "twice" in economics(facts, quotes[key], 50)


def test_trailing_never_loosens_and_adverse_event_forces_exit(inputs):
    session = inputs[0]
    pos = position()
    state = book()
    state["positions"]["A"] = pos
    for minute, low, stop in [(25, 100.9, 10090), (30, 99, 10090), (35, 101.1, 10110)]:
        at = session.opens + timedelta(minutes=minute)
        protect(state, {"cutoff": at, "rows": {"A": {"low_tail": low}}}, {"A": quote(at, 102.2)},
                {"rows": {"A": {"returns_60": HISTORY}}}, STRONG, {}, session, at, [], BASE, True, True)
        assert pos["breakout"]["trail"] and pos["breakout"]["stop"] == stop
    data = {"swing": {"rows": {"A": {"event_block": True}}}}
    protect(state, data, {}, {}, STRONG, {}, session, at, [], BASE, True, False)
    assert state["orders"]["A"]["reason"] == "Verified adverse disclosure"


def test_overnight_requires_all_checks_and_expires_in_five_sessions(inputs):
    session = inputs[0]
    at = session.closes - timedelta(minutes=25)
    pos = position(mark=10300, qty=100, cost=1_000_000)
    state = book()
    state["positions"]["A"] = pos
    data = {"calendar": {"tomorrow": True, "at": at, "earnings_known": True},
            "swing": {"inputs": {"last_poll": at.isoformat()}}}
    strength = {"vs_sector": .01, "vs_index": .02, "sector": .01}
    prices = {"rows": {"A": {"returns_60": HISTORY, "gaps_60": [-0.01] * 60}}}
    def check(day=session, info=data):
        return afternoon(state, "A", pos, 10300, {"vwap": 102}, info, STRONG, strength, prices,
                         {"A": quote(at, 103)}, day, at, {**BASE, "sessions": 5})
    assert check() is None
    assert check(info={}) and check(day=session.model_copy(update={"week_last": True}))
    prices["rows"]["A"]["gaps_60"] = [-.20] * 60
    assert "gap" in check()
    pos["breakout"]["sessions"] = 5
    assert "Maximum" in check()


def test_ridge_fits_only_finished_labels_and_never_uses_future_outcomes():
    samples = [{"entry_day": "2026-01-01", "exit_day": "2026-01-02",
                "features": [i / 101] * len(FEATURES), "net": .01, "gross": .02} for i in range(100)]
    samples.append({**samples[0], "exit_day": "2026-02-01", "gross": 100.0})
    assert fit(samples, "2026-01-02") is None
    model = fit(samples, "2026-02-01")
    assert model["samples"] == 100 and model["mean"] == pytest.approx(.02)
    predicted, reliability = predict(samples[0]["features"], .03, "2026-02-01", model, ridge=True)
    assert predicted == pytest.approx(.02) and reliability["positive"] == reliability["count"]
    with pytest.raises(ValueError):
        predict(samples[0]["features"], .03, "2026-01-02", model, ridge=True)


def test_official_corrections_are_append_only_and_require_matching_ledgers(rig):
    store, _, _, now = rig
    day = str(now.date())
    row = {"day": day, "at": utcstamp(now), "cash": 98000, "invested": 2000, "positions": 1,
           "receivables": 0, "equity": 100000, "opening_equity": 100000}
    files = {"cash": {"ISIN": [day, 0, 0, 0, 11]}, "index": [day, 0, 0, 0, 120], "evidence": {}}
    held = {"NSE_EQ|ISIN": 2}
    append(store, value_close(row, held, files), now)
    first = deepcopy(store.read(REGISTER)[1])
    files["cash"]["ISIN"][4] = 12
    append(store, value_close(row, held, files), now + timedelta(seconds=1))
    second = store.read(REGISTER)[1]
    assert overlay([row], second, 100000)[0]["equity"] == 100400
    assert store.get("official-record/" + first["days"][day]["id"])["equity"] == 100200
    assert row["equity"] == 100000 and len(store.events(REGISTER, "official_close", 5)) == 2
    with pytest.raises(ValueError):
        value_close(row, {}, files)
    with pytest.raises(ValueError):
        value_close({**row, "cash": 90000}, held, files)
