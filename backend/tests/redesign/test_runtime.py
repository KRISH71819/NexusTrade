from datetime import datetime, timedelta
import httpx
import pytest

import nexus_next.runtime as runtime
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
        rt = runtime.Runtime(Settings(token="unit", upstox="unit"), store, http)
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
        rt = runtime.Runtime(Settings(), store, http)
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
