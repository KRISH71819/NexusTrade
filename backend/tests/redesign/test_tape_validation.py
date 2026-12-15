"""Synthetic packets exercise replay mechanics only. No test data goes to the journal in Settings."""

from copy import deepcopy
from datetime import date, timedelta
import json

import pytest

from nexus_next.data.phases import continuous_end, phase
from nexus_next.data.recorder import Recorder, parts, read_events
from nexus_next.data.upstox import INDEX
from nexus_next.domain import IntradayBar, Quote
from nexus_next.execution.closing import REGISTER
from nexus_next.journal import Event, new_book
from nexus_next.policy import (ADAPTIVE, APPROVAL, BASE, CAPITALS, COVERAGE, FORWARD, HISTORICAL,
                               PAPER_ONLY, approve, binding, candidate_id, eligible, permission)
from nexus_next.research.backtest import REFERENCES, Simulator, run
from nexus_next.research.tape import coverage, frames, import_archive, inventory, validate_inputs
from nexus_next.research.trials import (actual_forward, consecutive, forward, historical, record_coverage, refresh_session,
                                        reserve, windows)
from nexus_next.research.validation import compare
from nexus_next.signals.swing import price_inputs

CAPITAL = CAPITALS[-1]


def test_auction_boundaries_are_instrument_and_date_specific(inputs):
    s = inputs[0]
    for day, expected in [(date(2026, 7, 31), 0), (date(2026, 8, 3), 15), (date(2026, 12, 7), 0)]:
        target = s.model_copy(update={"day": day})
        end = s.closes - timedelta(minutes=expected)
        assert continuous_end(target, "A", {"A"}) == end
        assert continuous_end(target, "B", {"A"}) == s.closes
        assert phase(target, end - timedelta(seconds=1), "A", {"A"}) == "continuous"
        assert phase(target, end, "A", {"A"}) != "continuous"


def test_post_close_restart_preserves_tape_and_never_invents_decisions(inputs, tmp_path):
    session = inputs[0]
    tape = Recorder(tmp_path)
    tape.prepare()
    tape.begin(session)
    tape.note(session.opens, "session", session.model_dump(mode="json"))
    tape.note(session.opens, "decision")
    tape.flush()
    after = session.closes + timedelta(minutes=20)
    other = Recorder(tmp_path)
    other.prepare()
    assert not other.resume_for_seal(session, after)
    tape.note(session.closes - timedelta(seconds=3), "decision")
    tape.flush()
    assert not other.resume_for_seal(session, session.closes)
    assert other.resume_for_seal(session, after)
    assert other.status["saved"] == 3 and other.status["state"] == "awaiting seal"
    other.note(after, "session_end", {"day": str(session.day), "dropped": 0})
    other.flush()
    third = Recorder(tmp_path)
    third.prepare()
    assert not third.resume_for_seal(session, after)
    assert other.status["counts"] == {"session": 1, "decision": 2, "session_end": 1}


def test_restart_immutable_chunks_and_checksum_guard(inputs, tmp_path):
    session = inputs[0]
    root = tmp_path / "tape"
    hosted = Recorder(root, hosted=True)
    hosted.prepare()
    assert not hosted.status.get("verified") and not root.exists()
    tape = Recorder(root)
    tape.prepare()
    tape.begin(session)
    tape.note(session.opens, "session", session.model_dump(mode="json"))
    bar = IntradayBar(at=session.opens, open=100, high=101, low=99, close=100, volume=1)
    tape.market(session.opens, {}, {}, {"A": [bar]})
    tape.flush()
    directory = root / str(session.day)
    assert tape.status["saved"] == 1
    assert not inventory(root)[0]["qualified"]
    second = Recorder(root)
    second.prepare()
    second.begin(session)
    second.market(session.opens + timedelta(minutes=1), {}, {}, {"A": [bar]})
    second.note(session.closes, "session_end", {"day": str(session.day), "dropped": 0})
    second.flush()
    assert len(parts(directory)) == 2
    assert [r["kind"] for r in read_events(directory)] == ["session", "minute", "session_end"]
    damaged = parts(directory)[0]
    damaged.write_bytes(damaged.read_bytes()[:-4])
    with pytest.raises(ValueError, match="checksum"):
        parts(directory)


def test_recorder_does_not_hold_up_paper_or_mix_sessions_while_retrying_writes(inputs, tmp_path):
    first = inputs[0]
    next_day = first.model_copy(update={"day": first.day + timedelta(days=1)})
    recorder = Recorder(tmp_path)
    recorder.prepare()
    recorder.begin(first)
    recorder.note(first.opens, "session", first.model_dump(mode="json"))
    recorder.begin(next_day, defer_pending=True)
    assert recorder.due and recorder.status["waiting_for"] == str(next_day.day)
    recorder.note(next_day.opens, "decision")
    recorder.market(next_day.opens, {}, {INDEX: (next_day.opens, 100.0)})
    recorder.flush()
    assert [r["kind"] for r in read_events(tmp_path / str(first.day))] == ["session"]
    recorder.begin(next_day, defer_pending=True)
    assert recorder.session == next_day and "waiting_for" not in recorder.status
    recorder.note(next_day.opens, "session", next_day.model_dump(mode="json"))
    recorder.flush()
    assert [r["kind"] for r in read_events(tmp_path / str(next_day.day))] == ["session"]


def full_inputs(inputs):
    session, snapshot, histories = inputs
    # Short special session to exercise the entire open-to-close cycle on CPU.
    session = session.model_copy(update={"closes": session.opens + timedelta(minutes=65)})
    base = snapshot.rows[0]
    members = [base.member.model_copy(update={"key": f"NSE_EQ|TEST{i:08}", "symbol": f"T{i}",
               "sector": f"S{i % 8}", "isin": f"TEST{i:08}"}) for i in range(500)]
    prices = price_inputs(snapshot, histories, histories[base.member.key])
    copy = prices["rows"][base.member.key]
    prices["rows"] = {m.key: {**copy, "prior_price": 99.9, "close": 99.9, "sma50": 98.5} for m in members}
    prices["nifty_sma50"] = snapshot.index_close * .98
    prices["index_returns"] = [.01, -.01] * 30
    prices["breadth"] = .8
    snapshot = snapshot.model_copy(update={"source": "Upstox", "expected": 500,
                                          "rows": [base.model_copy(update={"rank": i+1, "member": m})
                                                   for i, m in enumerate(members)]})
    return session, {"prices": prices, "actions": {}, "snapshot": snapshot.model_dump(mode="json"),
                     "roster": {"observed": snapshot.observed.isoformat(), "instrument_sha256": "1"*64,
                                "roster_sha256": "2"*64, "members": [m.model_dump(mode="json") for m in members]}}


def test_old_or_future_evidence_cannot_qualify(inputs):
    session, value = full_inputs(inputs)
    validate_inputs(value, session, session.opens)
    future = (session.opens + timedelta(days=1)).isoformat()
    for field, change in (
        ("roster", {"observed": future}), ("prices", {"days": [str(session.day)]}),
        ("snapshot", {"source": "synthetic"}), ("snapshot", {"expected": 40}),
        ("prices", {"index_returns": []}), ("roster", {"members": value["roster"]["members"][1:]}),
    ):
        with pytest.raises(ValueError):
            validate_inputs({**value, field: {**value[field], **change}}, session, session.opens)
    value["actions"]["A"] = [{"day": future[:10], "kind": "split"}]
    with pytest.raises(ValueError):
        validate_inputs(value, session, session.opens)


def test_full_private_tape_qualification_and_matched_execution(inputs, rig, tmp_path):
    store = rig[0]
    session, saved = full_inputs(inputs)
    day, root = str(session.day), tmp_path / "private"
    recorder = Recorder(root)
    recorder.prepare()
    recorder.begin(session)
    start = session.opens - timedelta(minutes=1)
    recorder.note(start, "session", session.model_dump(mode="json"))
    recorder.note(start, "inputs", saved)
    keys = list(saved["prices"]["rows"])
    for key in keys:
        recorder.note(start, "profile", {"key": key, "profile": {"days": saved["prices"]["days"][-20:],
                      "volume": {str(i * 5): 500 for i in range(14)}, "range": .03}})
    for minute in range(65):
        now = session.opens + timedelta(minutes=minute, seconds=1)
        if minute % 15 == 0:
            recorder.note(now, "context", {"last_poll": now.isoformat()})
        if minute:
            at = session.opens + timedelta(minutes=minute - 1)
            normal = IntradayBar(at=at, open=100, high=100.05, low=99.8, close=100, volume=100)
            first = IntradayBar(at=at, open=100, high=101, low=99.8, close=100.9,
                                volume=200) if minute >= 16 else normal
            recorder.market(now, {}, {}, {k: [first if k == keys[0] else normal] for k in keys})
        # Both the original breakout and the candidate must get a fill.
        # The legacy signal has an order ID but no model feature vector.
        price = 100.80 if minute >= 20 else 100
        q = Quote(at=now, last=100, bid=100, ask=100.05, bid_size=1000, ask_size=1000, lower=70, upper=130)
        quotes = {k: q for k in keys}
        quotes[keys[0]] = q.model_copy(update={"bid": price, "last": price, "ask": price + 0.05})
        recorder.market(now, quotes, {INDEX: (now, saved["snapshot"]["index_close"] * 1.002)})
        recorder.note(now, "decision")
    recorder.note(session.closes, "session_end", {"day": day, "dropped": 0})
    recorder.flush()
    after_restart = Recorder(root)
    after_restart.prepare()
    official = {"day": day, "closes": {k.split("|")[1]: 100 for k in keys},
                "tri": 100, "tri_prior": 101, "fund": 10, "fund_prior": 10.1,
                "evidence": {"cash_sha256": "a"*64, "index_sha256": "b"*64}}
    for i in (1, 2):
        assert after_restart.finalize(day, session.closes + timedelta(hours=i), official)
    folder = root / day
    assert len(parts(folder)) == 2
    report = coverage(folder)
    assert report["qualified"], report
    assert report["decisions"] == 65 and report["quote_windows"] == report["expected_windows"]
    from nexus_next.research.entry_lab import compare as entry_compare, fingerprint, paired_holds
    from nexus_next.policy import implementation
    spec = {"day": day, "data": fingerprint(folder), "build": implementation(), "capital": CAPITAL,
            "opening": CAPITAL, "rules": ["guard_hold"], "marks": official}
    experiment = entry_compare(folder, spec)
    pair = experiment["carry"]
    assert pair["summary"]["sessions"] == 1 and pair["summary"]["difference"] == 0
    assert pair["books"]["same_day"]["cash"] == pair["books"]["five_sessions"]["cash"]
    assert experiment["cases"]["baseline"]["fills"] == 2
    restored, prior = paired_holds({**spec, "previous": pair}, new_book(CAPITAL, "monthly"), day)
    assert prior and restored["five_sessions"].opening == pair["summary"]["five_sessions"]["equity"]
    assert not paired_holds({**spec, "previous": pair}, new_book(CAPITAL, "monthly"), "missing")[1]
    studies = [Simulator(name, CAPITAL) for name in ("candidate", *REFERENCES)]
    results = run([folder], studies)
    assert all(day in rows for rows in results.values())
    candidate = results["candidate"][day]
    assert candidate["observed"] and candidate["positions"] == 0 and candidate["fills"] == 2
    assert candidate["cost_stress_paise"] >= candidate["session_fees_paise"] > 0
    reference = results["breakout_v1"][day]
    assert reference["observed"] and reference["fills"] == 2 and reference["session_fees_paise"] > 0
    by_name = {sim.variant: sim for sim in studies}
    assert len(by_name["candidate"].labels) == 1 and by_name["candidate"].labels[0]["features"]
    assert not by_name["breakout_v1"].labels
    assert not store.read("paper")[1]
    refresh_session(store, root, day, CAPITAL)
    assert store.read(COVERAGE)[1]["qualified"] == 1
    rev, result = store.read(HISTORICAL)
    assert result["status"] == "inconclusive" and not result["passed"]
    refresh_session(store, root, day, CAPITAL)
    assert store.read(HISTORICAL)[0] == rev

    # Publishing a real paper close alongside the same recording starts the
    # comparison without replacing the independent historical study.
    seed = new_book(CAPITAL, "monthly")
    account = {**seed, "last_close": day, "strategy": ADAPTIVE, "breakout_seed": seed,
               "trial_kind": PAPER_ONLY, "breakout_approval": "early", "breakout_started": day}
    close = Event.make("close", session.closes + timedelta(hours=1), day=day, trial_id="early",
                       strategy=ADAPTIVE, equity=CAPITAL, invested=0, opening_equity=CAPITAL,
                       forward_observed=True, cost_stress_paise=0)
    assert store.commit("paper", 0, account, [close])
    mark = {"id": "unit", "day": day, "watermark": close.at, "equity": CAPITAL,
            "invested": 0, "difference": 0}
    assert store.commit(REGISTER, 0, {"days": {day: mark}}, [])
    refresh_session(store, root, day, CAPITAL)
    rev_forward, trial = store.read(FORWARD)
    assert trial["matched"] == 1 and trial["trial_kind"] == PAPER_ONLY
    assert not trial["complete"] and trial["required"] == 60
    assert store.read(HISTORICAL) == (rev, result)
    refresh_session(store, root, day, CAPITAL)
    assert store.read(FORWARD)[0] == rev_forward

    # An earlier outage cannot qualify as a return or leave an exploratory
    # comparison stuck indefinitely. Reuse an exact pre-trade snapshot only.
    gap = str(session.prior)
    reports = [{"day": gap, "qualified": False}, report]
    interrupted = {**account, "breakout_started": gap, "breakout_approval": "resumed"}
    another = Event.make("close", session.closes + timedelta(hours=1),
                         **{**close.data, "trial_id": "resumed"})
    assert store.commit("paper", 1, interrupted, [another])
    assert not forward(store, root, reports)["matched"]
    opening = Event.make("comparison_open", session.opens, day=day, trial_id="resumed", seed=seed)
    assert store.commit("paper", 2, interrupted, [opening])
    resumed = forward(store, root, reports)
    assert resumed["restarted"] and resumed["start"] == day and resumed["matched"] == 1
    assert not resumed["passed"] and resumed["required"] == 60
    assert store.commit("paper", 3, {**interrupted, "trial_kind": "validated"}, [])
    assert not forward(store, root, reports)["matched"]
    last = after_restart
    last.begin(session)
    late = session.closes + timedelta(hours=3)
    last.note(late, "loss", {})
    last.flush()
    assert not coverage(folder)["qualified"]


@pytest.mark.parametrize("minutes,known,observed", [(0, True, True), (110, True, False), (0, False, False)])
def test_paper_evaluation_keeps_fills_but_excludes_a_late_start(rig, inputs, tmp_path, minutes, known, observed):
    store, session = rig[0], inputs[0]
    day = str(session.day)
    if known:
        store.put("nse-hours/" + day, {"hours": [session.opens.isoformat(), session.closes.isoformat()]})
    seed = new_book(CAPITAL, "monthly")
    book = {**seed, "last_close": day, "strategy": ADAPTIVE, "breakout_seed": seed,
            "trial_kind": PAPER_ONLY, "breakout_approval": "trial", "breakout_started": day}
    at = session.opens + timedelta(minutes=minutes)
    transition = Event.make("strategy_transition", at, action="paper-trial", approval="trial")
    fill = Event.make("fill", at + timedelta(minutes=20), side="BUY", key="A", qty=1)
    close = Event.make("close", session.closes + timedelta(hours=1), day=day, trial_id="trial",
                       strategy=ADAPTIVE, equity=CAPITAL, invested=0, opening_equity=CAPITAL,
                       forward_observed=True)
    assert store.commit("paper", 0, book, [transition, fill, close])
    mark = {"id": "unit", "day": day, "watermark": close.at, "equity": CAPITAL,
            "invested": 0, "difference": 0}
    assert store.commit(REGISTER, 0, {"days": {day: mark}}, [])
    row = actual_forward(store, "trial")[day]
    assert row["observed"] is observed and row["fills"] == 1 and row["finalized"]
    if not observed:
        result = forward(store, tmp_path, [{"day": day, "qualified": True}])
        assert not result["matched"] and "full matched day" in result["reason"]
    assert store.read("paper")[1] == book


def test_license_data_sequence_and_future_price_rejections(inputs, tmp_path):
    s = inputs[0]
    path = tmp_path / "in.jsonl"
    header = {"session": s.model_dump(mode="json"), "source": "licensed-nse", "provider": "test",
              "at": s.opens.isoformat(), "license_id": "synthetic unit test"}
    path.write_text(json.dumps(header))
    with pytest.raises(ValueError, match="entitlement"):
        import_archive(path, tmp_path / "v1")
    header["personal_research"] = True
    row = {"at": s.opens.isoformat(), "sequence": 2, "key": "A", "kind": "quote", "value": {
        "at": (s.opens + timedelta(seconds=1)).isoformat(), "bid": 99.9, "ask": 100.1,
        "last": 100, "bid_size": 10, "ask_size": 10, "lower": 90, "upper": 110}}
    path.write_text(json.dumps(header) + "\n" + json.dumps(row))
    with pytest.raises(ValueError, match="sequence"):
        import_archive(path, tmp_path / "v2")
    row["sequence"] = 1
    path.write_text(json.dumps(header) + "\n" + json.dumps(row))
    with pytest.raises(ValueError, match="quote"):
        import_archive(path, tmp_path / "v3")


def test_paper_comparison_and_history_refresh_independently(rig, tmp_path, monkeypatch):
    from nexus_next.research import trials

    store, _, _, now = rig
    state = new_book(CAPITAL, "monthly")
    state.update(strategy=ADAPTIVE, breakout_approval="early", trial_kind=PAPER_ONLY)
    assert store.commit("paper", 0, state, [])
    root = tmp_path / "tape"
    reports, _ = simulated(3)
    for i, (day, entry) in enumerate(reports.items()):
        (root / day).mkdir(parents=True)
        report = {**entry, "tri": entry["tri_prior"], "fund": entry["fund_prior"],
                  "qualified": True, "data": trials.digest([])}
        monkeypatch.setattr(trials, "coverage", lambda _: report)
        def evaluate(*_):
            if i == 2:
                raise ValueError("Missing comparison input")
            return {"id": "early", "complete": i == 0, "passed": False, "status": "failed", "matched": 60}
        monkeypatch.setattr(trials, "forward", evaluate)
        if i == 2:
            state["breakout_approval"] = "new"
            assert store.commit("paper", 1, state, [])
            with pytest.raises(ValueError, match="Missing comparison"):
                refresh_session(store, root, day, CAPITAL)
        else:
            refresh_session(store, root, day, CAPITAL)
        assert store.read(HISTORICAL)[1]["qualified"] == i + 1
        assert store.read(COVERAGE)[1]["qualified"] == i + 1
        assert store.read(FORWARD)[0] == 1
        assert store.read(FORWARD)[1]["trial_kind"] == PAPER_ONLY
        assert not store.read(APPROVAL)[1]


def simulated(days):
    start = date(2024, 1, 1)
    index, results = {}, {k: {} for k in ("candidate", *REFERENCES)}
    for i in range(days):
        when = start + timedelta(days=i)
        day = str(when)
        index[day] = {"day": day, "prior": str(when - timedelta(days=1)), "tri": 100.05 if i%2 else 99.95,
                      "tri_prior": 100, "fund": 10.01, "fund_prior": 10}
        for name in results:
            candidate = name == "candidate"
            results[name][day] = {
                "observed": True, "equity": 100100 if candidate else 99990, "opening_equity": 100000,
                "cost_stress_paise": 20, "exposure": .3, "fills": 1, "decisions": [name]}
    return index, results


def test_independent_acceptance_refuses_incomplete_stress_failures_and_reused_dates(rig):
    store = rig[0]
    index, results = simulated(120)
    passed = compare(results, index, CAPITAL)
    assert passed["complete"] and passed["passed"] and passed["confidence"]["interval_95"][0] > 0
    assert compare(results, index, CAPITAL, forward=True)["passed"]
    for row in results["candidate"].values():
        row["cost_stress_paise"] = 250
        row["decisions"] = ["breakout_v1"]
    assert not compare(results, index, CAPITAL)["checks"]["double_costs"]
    assert not compare(results, index, CAPITAL, forward=True)["complete"]
    results["weekly"][max(index)]["observed"] = False
    assert compare(results, index, CAPITAL)["matched"] == 119
    reserve(store, list(index), "a"*64, BASE)
    with pytest.raises(ValueError, match="consumed"):
        reserve(store, list(index)[-5:], "b"*64, BASE)
    assert historical(store, None, [], CAPITAL)["additional_with_development"] == 185
    with pytest.raises(ValueError):
        record_coverage(store, [], {"executable_sessions": 120})


def test_frozen_approval_uses_code_data_costs_parameters_and_both_capitals(rig):
    store, _, _, now = rig
    index, series = simulated(120)
    summary = compare(series, index, CAPITAL)
    result = {**summary, "version": ADAPTIVE, "capital_paise": CAPITAL, "independent": True,
              "binding": binding(dict(BASE), "a"*64), "comparisons": {str(c//100): deepcopy(summary) for c in CAPITALS}}
    result["id"] = candidate_id(result)
    assert eligible(result, CAPITAL)
    for field in ("dataset", "implementation", "cost_model", "model", "parameters"):
        bad = deepcopy(result)
        bad["binding"][field] = "invalid"
        assert not eligible(bad, CAPITAL)
    partial = deepcopy(result)
    partial["comparisons"].pop("10000")
    partial["id"] = candidate_id(partial)
    assert not eligible(partial, CAPITAL)
    assert store.commit("paper", 0, new_book(CAPITAL, "monthly"), [])
    assert store.commit(HISTORICAL, 0, result, [])
    assert not permission(store.read_many((HISTORICAL, APPROVAL)), CAPITAL)
    with pytest.raises(ValueError):
        approve(store, result["id"], "   ", now)
    approve(store, result["id"], "Reviewed independent results", now)
    assert permission(store.read_many((HISTORICAL, APPROVAL)), CAPITAL)["id"] == result["id"]
    assert not permission(store.read_many((HISTORICAL, APPROVAL)), CAPITALS[0])
    assert store.commit(HISTORICAL, 1, partial, [])
    assert not permission(store.read_many((HISTORICAL, APPROVAL)), CAPITAL)


def test_chronological_36_6_6_folds_have_five_session_embargo():
    start = date(2021, 1, 1)
    days = [str(start + timedelta(days=i)) for i in range(1600) if (start + timedelta(days=i)).weekday() < 5]
    train, validation, test = next(windows(days))
    assert days.index(validation[0]) - days.index(train[-1]) == 6
    assert days.index(test[0]) - days.index(validation[-1]) == 6
    assert not list(windows(days[:900]))
    reports = [{"day": str(i), "prior": str(i-1), "qualified": True, "fund": 1, "fund_prior": 1,
                "tri": 1, "tri_prior": 1} for i in range(8)]
    reports[3]["qualified"] = False
    assert list(consecutive(reports)) == ["4", "5", "6", "7"]
