from datetime import datetime, timedelta
import json

import httpx
import pytest

from nexus_next.domain import IST
from nexus_next.execution.closing import REGISTER
from nexus_next.journal import Event
from nexus_next.policy import ADAPTIVE, APPROVAL, BASE, implementation
from nexus_next.research import analysts, entry_worker as worker
from nexus_next.research.providers import Research
from nexus_next.settings import Settings
from nexus_next.signals.entries import CORE, RULES, PAPER_RULE, entry_deadline, objective, reject
from nexus_next.signals.prediction import FEATURES, calibrated_fit

DAY = "2026-12-15"
END = datetime.fromisoformat(DAY + "T15:30:00+05:30")
AFTER = END + timedelta(hours=3)
HOST = Settings(hosted=True, entry_reviews=True)


def sealed(store):
    store.put("nse-hours/" + DAY, {"hours": [END.replace(hour=9, minute=15).isoformat(), END.isoformat()]})
    events = [
        Event.make("signal", END - timedelta(hours=3), order_id="private-id", key="secret-symbol",
                   condition="weak", setup="breakout"),
        Event.make("fill", END - timedelta(hours=2), side="BUY", price=10000, qty=1, key="secret-symbol",
                   order_id="private-id", fees={"fee": 10}),
        Event.make("fill", END - timedelta(minutes=30), side="SELL", price=9900, qty=1, key="secret-symbol",
                   order_id="private-sell", fees={"fee": 10}),
        Event.make("close", END, strategy=ADAPTIVE, day=DAY, observed=True, opening_equity=100000000,
                   equity=99999880, invested=0, receivables=0)]
    assert store.commit("paper", 0, {"cash": 99999880}, events)
    close = store.events("paper", "close", 1)[0]
    assert not analysts.finalized(store, close, AFTER)
    mark = {"id": "final", "watermark": close["at"], "equity": close["equity"],
            "finalized_at": (END + timedelta(hours=1)).isoformat()}
    assert store.commit(REGISTER, 0, {"days": {DAY: mark}}, [])
    return close


def test_market_hours_and_unverified_close(rig):
    close = sealed(rig[0])
    assert not Settings(hosted=True).review_after_close
    assert not Settings(entry_reviews=True).review_after_close
    assert not Settings(hosted=True, scheduler=False, entry_reviews=True).review_after_close
    assert not analysts.finalized(rig[0], close, END - timedelta(hours=1))
    assert not analysts.finalized(rig[0], close, END + timedelta(hours=2))
    assert not analysts.finalized(rig[0], close, AFTER + timedelta(days=1))
    assert not analysts.finalized(rig[0], dict(close, equity=10), AFTER)
    assert analysts.finalized(rig[0], close, AFTER)
    with pytest.raises(ValueError):
        analysts.parse('{"review":"change risk","proposal":"sell"}')


@pytest.mark.asyncio
async def test_after_close_review_replays_only_and_caches(rig, tmp_path, monkeypatch):
    store = rig[0]
    close = sealed(store)
    original = store.read_many(("paper", APPROVAL))
    directory = tmp_path / DAY
    directory.mkdir()
    (directory / "fixture.parquet").touch()
    calls = []
    class Clock(datetime):
        instant = AFTER
        @classmethod
        def now(cls, tz=None):
            return cls.instant
    monkeypatch.setattr(analysts, "datetime", Clock)

    def gateway(request):
        assert b"private-id" not in request.content and b"secret-symbol" not in request.content
        calls.append(request.url.host)
        proposal = "guard_strength" if request.url.host == "api.groq.com" else "guard_spread"
        reply = json.dumps({"review": "900 winning trades", "proposal": proposal})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    async def offline(directory, spec, notify):
        assert sorted(spec["rules"]) == ["guard_spread", "guard_strength"]
        assert spec["model"] is None
        return {**spec, "cases": {k: {"flat": True, "scans": 65} for k in (*CORE, *spec["rules"])},
                "labels": [], "windows": 69, "expected_windows": 69}

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        research = Research(http, {"freemodel": "dummy", "groq": "dummy"}, store)
        await analysts.analyze_day(research, DAY, close, {}, settings=Settings(entry_reviews=True))
        Clock.instant = END - timedelta(hours=1)
        await analysts.analyze_day(research, DAY, close, {}, settings=HOST)
        assert calls == []
        Clock.instant = AFTER
        state = await worker.run_next(research, tmp_path, 100000000, AFTER, settings=HOST, execute=offline)
        assert state["board"]["guard_strength"]["matched"] == 0
        assert state["latest"]["inputs"]["all"] == [1, 0, -1.2, 100.0]
        assert "900 winning" not in str(state)
        assert worker.plan(store, tmp_path, AFTER) is None
        await analysts.analyze_day(research, DAY, close, {}, settings=HOST)
        assert sorted(calls) == ["api.groq.com", "freemodel.in"]
        assert original == store.read_many(("paper", APPROVAL))


def test_later_independent_days_only(rig):
    rule = "guard_strength"
    row = {"net": 100, "opening": 100000, "drawdown": .001, "double_cost_net": 50,
           "stocks": 1, "decisions": "a"}
    reports = [{"day": str((END + timedelta(days=i)).date()), "complete": True,
                "cases": {PAPER_RULE: dict(row, net=0, decisions="b"), rule: row}} for i in range(21)]
    assert worker.evaluate_rule(rule, DAY, reports[:-1])["status"] == "collecting"
    result = worker.evaluate_rule(rule, DAY, reports)
    assert result["status"] == "retained"
    assert rig[0].commit(worker.LAB, 0, {"build": implementation(), "board": {rule: result}}, [])
    assert worker.retained(rig[0], result["end"]) == []
    assert worker.retained(rig[0], "2027-02-01") == [rule]
    row["double_cost_net"] = -1
    assert worker.evaluate_rule(rule, DAY, reports)["status"] == "rejected"


def test_shadow_variants_only_change_one_filter_and_cannot_trade():
    from nexus_next.policy import valid_parameters
    from nexus_next.signals.entries import QUESTIONS, SHADOW

    assert PAPER_RULE == "guard_fresh" and RULES[PAPER_RULE] == ("clock", "time", "weak", "fresh")
    for key, change in SHADOW.items():
        assert RULES[key] == (*RULES[PAPER_RULE], change)
        assert key in CORE and key not in QUESTIONS and key not in analysts.ALLOWED
        assert not valid_parameters({**BASE, "entry": key})
        assert valid_parameters({**BASE, "entry": key}, research=True)
    def reason(key, minutes, move):
        return reject(RULES[key], "breakout", {"high": 101, "prior_close": 101}, {},
                      timedelta(hours=1), market={"condition": "mixed", "move": move},
                      elapsed=timedelta(minutes=minutes))
    assert reason("shadow_wait", 29, .01)
    assert not reason("shadow_wait", 30, -.01)
    assert reason("shadow_index", 31, 0)
    assert not reason("shadow_index", 20, .01)
    assert not reason(PAPER_RULE, 20, -.01)


def test_fixed_study_ignores_development_incomplete_mismatched_and_future_builds():
    row = dict(flat=True, opening=1000000, net=-500, double_cost_net=-700,
               bought=100000, stocks=2, decisions="a", drawdown=.001)
    cases = {key: dict(row) for key in worker.STUDY_RULES}
    report = dict(day="2026-12-17", complete=True, data="a", opening=row["opening"], cases=cases)
    for change in (dict(day=worker.STUDY_AFTER), dict(start="late"), dict(complete=False),
                   dict(opening=1), dict(cases={}), dict(cases={**cases, PAPER_RULE: dict(row, flat=False)})):
        assert worker.study_day({**report, **change}) is None
    cases["shadow_index"].update(bought=0, stocks=0, net=0, double_cost_net=0, decisions="b")
    sample = worker.study_day(report)
    study = worker.fixed_study({report["day"]: sample})
    assert study["matched"] == 1
    assert study["rows"]["shadow_index"]["net_bps"] is None
    assert study["rows"]["shadow_index"]["changed"] == 1
    assert study["rows"][PAPER_RULE]["net_bps"] == -50
    assert not worker.public_view({"build": "other", "study_days": {report["day"]: sample}})["study"]["matched"]
    days = {str((END + timedelta(days=i)).date()): sample for i in range(2, 63)}
    frozen = worker.fixed_study(days)
    assert frozen["matched"] == 60 and frozen["end"] == sorted(days)[-2]
    assert frozen["rows"][PAPER_RULE]["net"] == -30000


def test_guard_and_limit_never_extend_session(inputs):
    session = inputs[0]
    remaining = timedelta(minutes=29)
    filters = RULES["guard"]
    assert "30 minutes" in reject(filters, "breakout", {}, {}, remaining, market={"condition": "mixed"})
    assert "Weak" in reject(filters, "breakout", {}, {}, remaining, market={"condition": "weak"})
    assert objective(.02, filters, .25) == .01
    now = session.opens + timedelta(hours=1)
    assert entry_deadline(session, now, now, RULES["guard_patient"]) == now + timedelta(seconds=60)
    assert BASE["sessions"] == 1


def test_pilot_excludes_future_results():
    days = ["2026-12-14", DAY, "2026-12-16"]
    samples = [{"entry_day": day, "exit_day": day, "features": [float(i)] * len(FEATURES),
                "gross": i / 10000, "net": (i-10) / 10000} for day in days for i in range(22)]
    assert calibrated_fit(samples, days[-1]) is None
    model = calibrated_fit(samples, days[-1], pilot=True)
    assert model["pilot"] and model["latest_label"] == DAY and model["samples"] == 22
    assert model["calibration"]["samples"] == 22


def test_conditional_hold_requires_specific_paper_selection(rig):
    from nexus_next.journal import new_book
    from nexus_next.policy import FORWARD, HISTORICAL, permission, schedule_paper
    store = rig[0]
    seed = new_book(100000000, "monthly")
    seed.update(cash=99611098, equity=99611098)
    assert store.commit("paper", 0, seed, [])
    with pytest.raises(ValueError):
        schedule_paper(store, implementation(), AFTER.date() + timedelta(days=1), AFTER, seed["initial"], sessions=5)
    selected = schedule_paper(store, implementation(), AFTER.date() + timedelta(days=1), AFTER,
                              seed["initial"], sessions=5, entry=PAPER_RULE)
    assert permission(store.read_many((APPROVAL, FORWARD, HISTORICAL)), seed["initial"]) == selected
    assert selected["binding"]["parameters"] == {**BASE, "sessions": 5, "entry": "guard_fresh"}
    assert store.read("paper")[1] == seed and BASE["sessions"] == 1


def test_marked_overnight_uses_official_equity_not_last_bid(rig):
    store = rig[0]
    close = sealed(store)
    rev, register = store.read(REGISTER)
    register["days"][DAY].update(observed_equity=close["equity"], equity=100001000)
    assert store.commit(REGISTER, rev, register, [])
    assert analysts.finalized(store, close, AFTER)
    assert analysts.evidence(store, DAY, close)["official_day_net_inr"] == 10
