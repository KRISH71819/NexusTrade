from datetime import datetime, timedelta
import json
import time
import httpx
import pytest

import nexus_next.runtime as runtime
from nexus_next.domain import utcstamp
from nexus_next.settings import Settings
from nexus_next.research.replay import example_quotes


@pytest.mark.asyncio
async def test_production_timer_resumes_persisted_snapshot(rig, inputs, monkeypatch):
    store, _, _, now = rig
    session, snap, history = inputs

    class Clock(datetime):
        instant = None

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    Clock.instant = now

    async def hours(*args):
        return session

    monkeypatch.setattr(runtime, "datetime", Clock)
    monkeypatch.setattr(runtime, "load_session", hours)
    store.put(
        "evidence/" + snap.id, {"snapshot": snap.model_dump(mode="json"), "actions": {}}
    )
    store.put("session-snapshot/" + str(session.day), snap.id)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))
    ) as http:
        rt = runtime.Runtime(Settings(token="unit", upstox="unit", single_paper=False), store, http)
        rt.connect()
        monkeypatch.setattr(rt, "background", lambda *args: None)
        await rt.cycle()
        assert store.read("paper")[1]["status"] == "incomplete_data"
        for offset in (1, 4):
            Clock.instant = now + timedelta(seconds=offset)
            rt.merge(example_quotes(history, Clock.instant))
            await rt.cycle()
        assert len(store.events("paper", "fill")) == 20
        assert len(store.events("weekly", "review")) == 1
        assert rt.state["last_cycle"] == Clock.instant.isoformat()


@pytest.mark.asyncio
async def test_stream_requests_persistence_for_fill_or_risk_event(rig, inputs):
    store, _, tick, now = rig
    session, _, history = inputs
    pending = tick()
    async with httpx.AsyncClient() as http:
        rt = runtime.Runtime(Settings(single_paper=False), store, http)
        rt.session = session
        rt.book_states = {"paper": pending}
        at = now + timedelta(seconds=5)
        rt.quotes = example_quotes(history, at)
        assert rt.needs_market_tick(rt.quotes, at)
        rt.book_states["paper"] = tick(5, quotes=rt.quotes)
        assert not rt.needs_market_tick(rt.quotes, at)
        at += timedelta(seconds=3)
        rt.quotes = {
            k: quote.model_copy(update={"last": quote.last * 0.70})
            for k, quote in example_quotes(history, at).items()
        }
        assert rt.needs_market_tick(rt.quotes, at)
        assert store.read("paper")[1]["risk"] == "normal"


@pytest.mark.asyncio
async def test_worker_uses_the_time_of_the_quote_batch_after_storage_reads(rig, inputs, monkeypatch):
    store, _, _, now = rig
    session, snapshot, history = inputs

    class Clock(datetime):
        instant = None

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    Clock.instant = now
    monkeypatch.setattr(runtime, "datetime", Clock)
    async with httpx.AsyncClient() as http:
        rt = runtime.Runtime(Settings(single_paper=False), store, http)
        rt.connect()
        rt.session, rt.snapshot = session, snapshot
        rt.leased_until = time.monotonic() + 60
        read = rt.strategies.read

        def advance_during_read():
            Clock.instant += timedelta(seconds=3)
            rt.merge(example_quotes(history, Clock.instant))
            return read()

        monkeypatch.setattr(rt.strategies, "read", advance_during_read)
        await rt.process()
    for name in ("paper", "weekly"):
        assert store.read(name)[1]["orders"]
        assert store.events(name, "review")[0]["at"] == utcstamp(Clock.instant)


@pytest.mark.asyncio
async def test_closed_session_audits_both_books_and_redacts_model_input(rig, inputs):
    store, _, _, now = rig
    original, snapshot, history = inputs
    calls = []

    def gateway(req):
        calls.append((req.url.host, json.loads(req.content)["messages"][0]["content"]))
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Measure the fill rate."}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        rt = runtime.Runtime(Settings(freemodel="fixture", groq="fixture", single_paper=False), store, http)
        rt.connect()
        rt.session = original.model_copy(update={"week_last": True})
        rt.snapshot = snapshot.model_copy(update={"source": "Upstox"})
        rt.leased_until = time.monotonic() + 60
        rt.merge(example_quotes(history, now))
        await rt.process(now)
        fill_at = now + timedelta(seconds=5)
        rt.merge(example_quotes(history, fill_at, 8))
        await rt.process(fill_at)
        await rt.process(original.closes + timedelta(hours=1))
        paper = store.get(f"session-audit/paper/{original.day}")
        weekly = store.get(f"session-audit/weekly/{original.day}")
        assert paper["cash_reconciled"] and weekly["cash_reconciled"]
        assert paper["forward_observed"] and weekly["forward_observed"]
        assert store.read("paper")[1]["valid_sessions"] == 1
        assert store.read("paper")[1]["forward_reviews"] == 1
        assert paper["intended_exposure_pct"] > paper["exposure_pct"]
        assert paper["partially_filled_orders"] and paper["fill_fees_paise"] > 0
        assert (
            paper["gross_pnl_paise"]
            == paper["net_pnl_paise"] + paper["fill_fees_paise"]
        )
        assert not calls
        await rt.report(rt.session)
        await rt.report(rt.session)
    assert [host for host, _ in calls] == ["freemodel.in", "api.groq.com"]
    for _, payload in calls:
        assert "monthly_paper" in payload and "weekly_shadow" in payload
        assert all(symbol not in payload for symbol in paper["submitted_symbols"])
        assert "fill_fees_paise" not in payload and "net_pnl_paise" not in payload


@pytest.mark.asyncio
async def test_previous_session_daily_and_weekly_recover_from_journal(rig, inputs, monkeypatch):
    store, _, _, now = rig
    original, snapshot, history = inputs
    session = original.model_copy(update={"week_last": True})
    calls = []

    def gateway(req):
        calls.append(req.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Check order coverage."}}]})

    async def load(day, *_):
        assert day == session.day
        return session

    monkeypatch.setattr(runtime, "load_session", load)
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        rt = runtime.Runtime(Settings(freemodel="fixture", groq="fixture", single_paper=False), store, http)
        rt.connect()
        rt.session = session
        rt.snapshot = snapshot
        rt.leased_until = time.monotonic() + 60
        rt.merge(example_quotes(history, now))
        await rt.process(now)
        await rt.process(session.closes + timedelta(hours=1))
        restarted = runtime.Runtime(rt.settings, store, http)
        restarted.connect()
        later = session.closes + timedelta(days=1)
        await restarted.recover_reports(later)
        await restarted.recover_reports(later)
        assert store.get(f"research/{session.day}/daily")["status"] == "available"
        assert store.get(f"research/{session.day}/weekly")["status"] == "available"
        assert not store.events("paper-strategy", "experiment_proposal")
    assert calls == ["freemodel.in", "api.groq.com"]
