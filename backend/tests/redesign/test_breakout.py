from datetime import datetime, timedelta
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from nexus_next.api import create_app
from nexus_next.data.stream import FeedResponse, decode_market
from nexus_next.data.upstox import INDEX
from nexus_next.domain import IST, IntradayBar, Quote
from nexus_next.journal import new_book
from nexus_next.research.breakout_replay import approve, summarize
from nexus_next.runtime import Runtime
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore
from nexus_next.policy import (ADAPTIVE, APPROVAL, BASE, HISTORICAL, PAPER_ONLY, candidate_id,
                               implementation, permission, schedule_paper)
from nexus_next.worker import PortfolioWorker


def quote(at, price):
    return Quote(at=at, last=price, bid=price - 0.02, ask=price + 0.02,
                 bid_size=4000, ask_size=4000, lower=80, upper=120)


def market_inputs(snapshot):
    return {
        "breadth": 0.8, "index_returns": [0.01, -0.01] * 30,
        "days": [str(snapshot.prior)], "nifty_sma50": snapshot.index_close * 0.99,
        "nifty_adjusted": snapshot.index_close,
        "rows": {r.member.key: {"prior_price": 99.9, "relative": 0.04, "returns_60": [0.01, -0.01] * 30}
                 for r in snapshot.rows},
    }


def disclosures(at):
    return {"rows": {}, "critical": {}, "inputs": {"last_poll": at.isoformat()}}


@pytest.mark.asyncio
@pytest.mark.parametrize("paper_start", [False, True])
async def test_single_book_scans_fills_and_exits_between_five_minute_bars(rig, inputs, monkeypatch, paper_start):
    store, _, _, _ = rig
    session, snapshot, _ = inputs
    key = snapshot.rows[-1].member.key
    store.commit("weekly", 0, new_book(100_000_000, "weekly"), [])
    async with httpx.AsyncClient() as client:
        rt = Runtime(Settings(), store, client)
        rt.connect()
        rt.session, rt.snapshot = session, snapshot
        rt.leased_until = time.monotonic() + 120
        rt.swing_prices = market_inputs(snapshot)
        monkeypatch.setattr(rt, "view", lambda *args: disclosures(session.opens))
        if paper_start:
            incomplete = {"status": "inconclusive", "passed": False, "matched": 0}
            assert store.commit(HISTORICAL, 0, incomplete, [])
            configured = schedule_paper(store, implementation(), session.day,
                                        session.opens - timedelta(days=1), rt.settings.capital)
        await rt.process(session.opens - timedelta(minutes=1))
        assert store.read("paper")[1]["strategy"] == "signal-monitoring"
        assert not store.events("paper", "review")
        if paper_start:
            await rt.process(session.opens)
            state = store.read("paper")[1]
            assert state["strategy"] == ADAPTIVE and state["entries_authorized"]
            assert state["trial_parameters"] == BASE and state["trial_kind"] == PAPER_ONLY
            assert state["breakout_approval"] == configured["id"]
            assert not state["orders"] and not store.read("operator-mode")[1]
        else:
            store.commit("breakout-historical", 0, {"id": "a" * 20, "passed": True}, [])
            approve(store, "a" * 20, "Synthetic execution test", session.opens - timedelta(days=1))
            assert permission(store.read_many((HISTORICAL, APPROVAL)), 100_000_000) is None
            rt.worker = PortfolioWorker(store, single_paper=True, research=BASE)
        at = session.opens + timedelta(minutes=20, seconds=1)
        rt.index[INDEX] = (at, snapshot.index_close * 1.002)
        for row in snapshot.rows:
            instrument = row.member.key
            rt.volume_profiles[instrument] = {"range": 0.03, "volume": {"15": 500}}
            for i in range(20):
                start = session.opens + timedelta(minutes=i)
                unusual = instrument == key and i >= 15
                last = 101 if unusual else 100
                candle = IntradayBar(at=start, open=last, high=last + 0.05, low=99.5,
                                     close=last, volume=220 if unusual else 100)
                rt.merge_minutes(instrument, [candle], session, at)
            rt.merge({instrument: quote(at, 101 if instrument == key else 100)})
        await rt.process(at)
        signal = store.events("paper", "signal")[0]
        assert signal["key"] == key and signal["status"] == "submitted"
        assert store.events("paper", "fill") == []
        rt.merge({key: quote(at + timedelta(seconds=2), 101)})
        await rt.process(at + timedelta(seconds=2))
        assert store.read("paper")[1]["positions"][key]["breakout"]["stop"] == 9950
        stop_at = at + timedelta(minutes=2)
        rt.merge({key: quote(stop_at, 98)})
        assert rt.needs_market_tick({key: rt.quotes[key]}, stop_at)
        await rt.process(stop_at)
        rt.merge({key: quote(stop_at + timedelta(seconds=2), 98)})
        await rt.process(stop_at + timedelta(seconds=2))
        fills = store.events("paper", "fill")
        assert [item["side"] for item in fills] == ["SELL", "BUY"]
        assert fills[0]["reason"] == "Breakout stop triggered"
        assert fills[0]["tariff"].startswith("dhan-nse-intraday")
        assert fills[0]["price"] < 9950
        assert store.read("paper")[1]["cash"] == store.read("paper")[1]["equity"]
        assert not store.events("weekly", "order")
        if paper_start:
            assert store.read(HISTORICAL) == (1, incomplete)
            assert not store.read("live-ledger")[1]
            assert len([e for e in store.events("paper", "strategy_transition")
                        if e["action"] == "paper-trial"]) == 1


def test_paper_start_is_authenticated_audited_and_bound_to_the_intraday_build(tmp_path):
    store = SQLiteStore(tmp_path / "paper.db")
    auth = {"Authorization": "Bearer operator"}
    today = datetime.now(IST).date()
    payload = {"start_day": str(today + timedelta(days=1)), "build": implementation()}
    url = "/api/paper/start"
    with TestClient(create_app(Settings(token="operator", scheduler=False), store=store)) as client:
        before = store.read("paper")
        assert client.post(url, json=payload).status_code == 401
        for change, status in [({"mode": "live"}, 422), ({"start_day": str(today)}, 409),
                               ({"build": "0" * 64}, 409), ({"sessions": 5}, 422)]:
            assert client.post(url, headers=auth, json={**payload, **change}).status_code == status
        assert not store.read(APPROVAL)[1]
        result = client.post(url, json=payload, headers=auth).json()
        assert result["kind"] == PAPER_ONLY and result["binding"]["dataset"] is None
        assert client.post(url, json=payload, headers=auth).json() == result
        assert len(store.events(APPROVAL, "paper_start_scheduled")) == 1
        d = client.get("/api/dashboard", headers=auth).json()
        trial = d["signal_trial"]
        assert not trial["can_approve"] and not trial["historical"]
        assert trial["paper_start"]["status"] == "scheduled"
        assert trial["paper_start"]["start_day"] == payload["start_day"]
        assert payload["start_day"] in d["state"]["reason"]
        assert client.get("/api/research/evaluation", headers=auth).json()["paper_start"] == trial["paper_start"]
        assert d["mode"] == "paper" and store.read("paper") == before
        assert not store.read("operator-mode")[1] and not store.read("live-ledger")[1]
        records = store.read_many((HISTORICAL, APPROVAL))
        assert permission(records, before[1]["initial"]) == result
        assert not permission(records, 1_000_000)
        for field, wrong in (("implementation", "f" * 64), ("parameters", {**BASE, "sessions": 5})):
            bad = {**result, "binding": {**result["binding"], field: wrong}}
            bad["id"] = candidate_id(bad)
            assert permission({**records, APPROVAL: (1, bad)}, before[1]["initial"]) is None


def test_paper_maintenance_preserves_trial_and_requires_an_exact_review(rig, monkeypatch):
    from nexus_next import policy

    store, _, _, now = rig
    capital = 100_000_000
    old = "b" * 64
    build = implementation()
    assert store.commit("paper", 0, new_book(capital, "monthly"), [])
    with monkeypatch.context() as patch:
        patch.setattr(policy, "implementation", lambda: old)
        selected = schedule_paper(store, old, now.date() + timedelta(days=1), now, capital)
    original = store.read(APPROVAL)
    book = store.read("paper")
    keys = (APPROVAL, policy.PAPER_RELEASE, HISTORICAL)
    assert permission(store.read_many(keys), capital) is None
    args = [store, selected["id"], old, build, "Calendar redirect", now, capital]
    for index, value in [(1, "wrong"), (2, "0" * 64), (3, old), (4, " "), (6, 1_000_000)]:
        with pytest.raises(ValueError):
            policy.review_paper_release(*args[:index], value, *args[index+1:])
    assert not store.read(policy.PAPER_RELEASE)[1]
    review = policy.review_paper_release(*args)
    assert policy.review_paper_release(*args) == review
    assert len(store.events(policy.PAPER_RELEASE, "paper_release_reviewed")) == 1
    current = store.read_many(keys)
    approved = permission(current, capital)
    assert approved["id"] == selected["id"] and approved["release_review"] == review["id"]
    assert approved["binding"]["implementation"] == build
    assert store.read("paper") == book and store.read(APPROVAL) == original
    assert store.read("operator-mode") == (0, None)
    assert not permission({**current, policy.PAPER_RELEASE: (1, {**review, "reason": "changed"})}, capital)
    for key, value in [("implementation", lambda: "c" * 64), ("TARIFF", "changed"),
                       ("BASE", {**BASE, "sessions": 2})]:
        with monkeypatch.context() as patch:
            patch.setattr(policy, key, value)
            assert not permission(current, capital)
            changed = [*args]
            changed[3] = policy.implementation()
            if key != "implementation":
                with pytest.raises(ValueError):
                    policy.review_paper_release(*changed)
    assert store.commit("operator-mode", 0, {"mode": "live"}, [])
    with pytest.raises(ValueError):
        policy.review_paper_release(*args)
    assert store.commit("operator-mode", 1, {"mode": "paper"}, [])
    assert store.commit(policy.FORWARD, 0, {"id": selected["id"], "complete": True, "passed": False}, [])
    with pytest.raises(ValueError):
        policy.review_paper_release(*args)


def test_fresh_paper_ignores_an_inflight_close_from_the_old_account(rig, inputs):
    from nexus_next.domain import utcstamp

    store, _, _, now = rig
    session, snapshot, _ = inputs
    capital = 100_000_000
    start = utcstamp(now - timedelta(seconds=1))
    book = {**new_book(capital, "monthly"), "paper_started_at": start, "risk_rearmed_at": start,
            "cadence": "signals", "strategy": "signal-monitoring", "breakout_attempts": {}}
    store.commit("paper", 0, book, [])
    approval = schedule_paper(store, implementation(), session.day, now - timedelta(days=1), capital)
    old = {str(session.prior): {"equity": 100_574_065, "day": str(session.prior),
                               "watermark": utcstamp(now - timedelta(days=1))}}
    worker = PortfolioWorker(store, capital, single_paper=True, forward=True)
    current = worker.tick("paper", session, snapshot, {}, now, approval=approval, official=old)
    assert current["entries_authorized"] and current["prior_equity"] == current["peak"] == capital
    assert current["breakout_seed"]["equity"] == current["breakout_seed"]["cash"] == capital
    assert current["risk_summary"]["total_limit"] == 500_000
    assert not current["orders"] and not current["positions"]


def test_candle_wire_fields_follow_upstox_schema(inputs):
    session, snapshot, _ = inputs
    packet = FeedResponse()
    packet.kind = 0
    packet.timestamp = int((session.opens + timedelta(minutes=1)).timestamp() * 1000)
    pair = packet.feeds.add()
    pair.key = snapshot.rows[0].member.key
    pair.feed.full.cash.candles.rows.add(interval="I1", open=100, high=102, low=99,
                                        close=101, volume=234, at=int(session.opens.timestamp() * 1000))
    quotes, index, bars = decode_market(packet.SerializeToString())
    assert not quotes and not index
    assert bars[pair.key][0].volume == 234
    assert bars[pair.key][0].at == session.opens


def test_monitoring_records_a_qualified_signal_without_creating_an_order(rig, inputs):
    from nexus_next.domain import utcstamp
    from nexus_next.worker import PortfolioWorker

    store, _, _, _ = rig
    session, snapshot, _ = inputs
    key = snapshot.rows[0].member.key
    cutoff = session.opens + timedelta(minutes=20)
    now = cutoff + timedelta(seconds=1)
    view = {
        "cutoff": cutoff, "risk_scale": 1,
        "index": snapshot.index_close * 1.002, "index_at": now, "swing": disclosures(now),
        "rows": {
            row.member.key: {
                "close": 101 if row.member.key == key else 100, "high": 100,
                "low": 99.5, "vwap": 100, "relative": 2, "typical_range": 0.03,
                "candle_at": utcstamp(cutoff - timedelta(minutes=5)),
            }
            for row in snapshot.rows
        },
    }
    worker = PortfolioWorker(store, single_paper=True)
    paper = worker.tick("paper", session, snapshot, {key: quote(now, 101)}, now, intraday=view,
                        prices=market_inputs(snapshot))
    assert paper["strategy"] == "signal-monitoring"
    assert not paper["orders"] and not store.events("paper", "order")
    signal, = store.events("paper", "signal")
    assert signal["status"] == "observed" and signal["quantity"] > 0


def test_archived_books_have_read_access_but_cannot_trade_or_take_controls(tmp_path):
    store = SQLiteStore(tmp_path / "books.db")
    store.commit("weekly", 0, new_book(100_000_000, "weekly"), [])
    with TestClient(create_app(Settings(token="operator", scheduler=False), store=store)) as client:
        headers = {"Authorization": "Bearer operator"}
        dashboard = client.get("/api/dashboard", headers=headers).json()
        assert dashboard["books"] == ["paper"]
        assert [entry["name"] for entry in dashboard["archived_books"]] == ["weekly"]
        assert client.get("/api/dashboard", params={"book": "weekly"}, headers=headers).is_success
        assert client.post("/api/control?book=weekly", json={"state": "normal"}, headers=headers).status_code == 409
        assert client.post("/api/strategy/promotion/approve", headers=headers,
                           json={"candidate_id": "a" * 20, "reason": "test"}).status_code == 409


def test_cutover_preserves_a_sealed_session(rig, inputs):
    from nexus_next.journal import Event
    from nexus_next.worker import PortfolioWorker

    store, _, _, _ = rig
    session, snapshot, _ = inputs
    day = str(session.day)
    now = session.closes + timedelta(hours=1)
    legacy = new_book(100_000_000, "monthly")
    key = snapshot.rows[0].member.key
    legacy["positions"][key] = {"qty": 10, "mark": 10_000, "cost": 100_000}
    legacy.update(last_session=day, last_close=day, cash=99_900_000, actions_through=day)
    store.commit("paper", 0, legacy, [Event.make("close", now, day=day)])

    worker = PortfolioWorker(store, single_paper=True)
    updated = worker.tick("paper", session, snapshot, {}, now + timedelta(seconds=5))
    assert updated["strategy"] == "signal-monitoring"
    assert updated["positions"][key]["inherited"]
    assert updated["positions"][key]["qty"] == 10 and updated["cash"] == 99_900_000
    assert len(store.events("paper", "close")) == 1


@pytest.mark.asyncio
async def test_cutover_finishes_legacy_close_before_archiving(rig, inputs):
    store, _, tick, _ = rig
    session, snapshot, _ = inputs
    tick(name="weekly")
    account = store.read("weekly")[1]
    async with httpx.AsyncClient() as client:
        runtime = Runtime(Settings(), store, client)
        runtime.connect()
        runtime.session, runtime.snapshot = session, snapshot
        runtime.leased_until = time.monotonic() + 60
        await runtime.process(session.closes + timedelta(minutes=1))
        assert not store.read("weekly")[1].get("archived_at")
        assert not store.events("weekly", "close")
        await runtime.process(session.closes + timedelta(hours=1))
        assert store.read("weekly")[1]["archived_at"]
        assert store.read("weekly")[1]["cash"] == account["cash"]
        assert len(store.events("weekly", "close")) == 1
        assert store.get(f"session-audit/weekly/{session.day}")


def test_forward_evaluation_cannot_pass_without_observed_matched_sessions():
    record = {"observed": False, "equity": 101, "opening_equity": 100}
    index = {"prior": 100, "close": 99}
    result = summarize({"1": record}, {"1": record}, {"1": index})
    assert result["matched"] == 0
    assert not result["complete"] and not result["passed"]
