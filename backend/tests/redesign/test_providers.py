import json
from datetime import date, datetime, timedelta
import httpx
import pytest

from nexus_next.data.actions import actions, adjusted_bars
from nexus_next.data.stream import FeedResponse, decode
from nexus_next.data.upstox import Upstox
from nexus_next.data.universe import CONSTITUENTS, INSTRUMENTS
from nexus_next.pilot import probe, universe_probe
from nexus_next.domain import IST
from nexus_next.research import providers
from nexus_next.research.providers import Research, attempt_key
from nexus_next.settings import Settings


def test_stream_wire_depth():
    msg = FeedResponse(kind=1, timestamp=1733090400000)
    f = msg.feeds.add(key="NSE_EQ|test").feed.full.cash
    f.trade.last = 300
    f.depth.levels.add(bp=299, ap=301, bq=10, aq=20)
    quotes, _ = decode(msg.SerializeToString())
    assert quotes["NSE_EQ|test"].ask_size == 20
    msg.kind = 0
    assert decode(msg.SerializeToString()) == ({}, {})


def test_adjustment_basis_and_future_dividend():
    data = [["2026-11-27", 100, 100, 100, 100, 3], ["2026-11-30", 95, 95, 95, 95, 5]]
    div = [
        {
            "name": "Dividend",
            "event_details": [
                {"name": "Ex dividend date", "value": "30 Nov 2026"},
                {"name": "Amount", "value": "5"},
            ],
        }
    ]
    bars = adjusted_bars(data, div, date(2026, 11, 30), "raw")
    assert bars[0].close == 100 and bars[0].adjusted == bars[1].adjusted == 95
    assert adjusted_bars(data, div, date(2026, 11, 27), "unverified")[0].adjusted == 100
    with pytest.raises(ValueError):
        adjusted_bars(data, div, date(2026, 11, 30), "unverified")


def test_corporate_action_uses_verified_top_level_metadata():
    event = {"name": "Dividend", "expiry_date": "30 Nov 2026", "amount": "5.5"}
    day = date(2026, 11, 30)
    assert actions([event], day, day) == [
        {"day": "2026-11-30", "kind": "dividend", "amount": 5.5}
    ]
    event["event_details"] = [{"name": "Ex dividend date", "value": "1 Dec 2026"}]
    with pytest.raises(ValueError, match="Conflicting ex-dates"):
        actions([event], day, day)


@pytest.mark.asyncio
async def test_model_roles_and_cache(rig):
    store = rig[0]
    calls = []

    def route(req):
        calls.append(req.url.host)
        if req.url.host == "freemodel.in":
            return httpx.Response(429)
        if req.url.host == "generativelanguage.googleapis.com":
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": json.dumps(
                                            {
                                                "label": "binding_award",
                                                "passage": "fabricated quotation",
                                            }
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Review spreads."}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as client:
        api = Research(client, dict(freemodel="f", gemini="g", groq="r"), store)
        for _ in range(2):
            assert (await api.note("2026-12-01", {}))["provider"] == "groq"
        assert (await api.filing("Our board met today.", 1))["label"] == "abstain"
    assert calls == [
        "freemodel.in",
        "api.groq.com",
        "generativelanguage.googleapis.com",
    ]


def test_freemodel_budget_is_shared_and_reserved_once(rig):
    store = rig[0]
    reports = Research(None, {}, store)
    assert reports.reserve_freemodel("2026-12-01", "sample") is None
    assert (
        reports.reserve_freemodel("2026-12-01", "sample")
        == "daily allocation already used"
    )
    assert (
        reports.reserve_freemodel("2026-12-02", "a" * 221_000)
        == "monthly allocation exhausted"
    )
    assert reports.reserve_freemodel("2027-01-01", "sample") is None


@pytest.mark.asyncio
async def test_failed_report_retries_after_restart_without_reusing_freemodel_budget(rig, monkeypatch):
    store = rig[0]
    calls = []

    class Clock(datetime):
        now_at = datetime(2026, 12, 1, 18, tzinfo=IST)

        @classmethod
        def now(cls, tz=None):
            return cls.now_at.astimezone(tz)

    def route(req):
        calls.append(req.url.host)
        if len(calls) <= 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Check order coverage."}}]})

    monkeypatch.setattr(providers, "datetime", Clock)
    keys = {"freemodel": "fixture", "groq": "fixture"}
    day = Clock.now_at.date()
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        deferred = await Research(http, keys, store).note(day, {})
        assert deferred["status"] == "deferred"
        assert store.read(attempt_key(day, "daily"))[1] == deferred
        assert not store.get(f"research/{day}/daily")
        restart = Research(http, keys, store)
        assert await restart.note(day, {}) == deferred and len(calls) == 2
        Clock.now_at += timedelta(days=1)
        recovered = await restart.note(day, {})
        assert recovered["status"] == "available" and recovered["provider"] == "groq"
        assert {"provider": "freemodel", "reason": "HTTP 503"} in recovered["earlier_attempts"]
        assert await restart.note(day, {}) == recovered
    assert calls == ["freemodel.in", "api.groq.com", "api.groq.com"]


@pytest.mark.asyncio
async def test_news_query_uses_distinct_key_groups():
    groups = []

    def handler(req):
        groups.append(req.url.params["instrument_keys"].split(","))
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    groups[-1][0]: [
                        {
                            "heading": "a",
                            "article_link": "https://example.org",
                            "published_time": 1700000000000,
                        }
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert len(await Upstox("token", client).news(set(map(str, range(31))))) == 2
    assert list(map(len, groups)) == [30, 1]


@pytest.mark.asyncio
async def test_account_probe_surfaces_denied_entitlements():
    def denied(_):
        return httpx.Response(403)

    async with httpx.AsyncClient(transport=httpx.MockTransport(denied)) as http:
        report = await probe(Settings(upstox="fixture"), http)
    assert report["status"] == "provider_checks_failed"
    assert set(report["failed"]) == {
        "stock",
        "index",
        "quote",
        "actions",
        "news",
        "exchange",
    }
    assert all(
        check.get("error") == "HTTPStatusError" for check in report["checks"].values()
    )


@pytest.mark.asyncio
async def test_public_universe_probe_fallback_keeps_unmapped_constituents(monkeypatch):
    monkeypatch.delenv("NEXUS_CONSTITUENTS_DIR", raising=False)
    isins = [f"INE{i:09d}" for i in range(501)]
    csv = "Company Name,Industry,Symbol,Series,ISIN Code\n" + "".join(
        f"Company{i},Industry,TEST{i},EQ,{isin}\n" for i, isin in enumerate(isins)
    )
    instruments = [
        {
            "segment": "NSE_EQ",
            "instrument_type": "EQ",
            "isin": isin,
            "instrument_key": "NSE_EQ|" + isin,
            "tick_size": 5,
        }
        for isin in isins[:495]
    ]
    calls = []

    def route(req):
        url = str(req.url)
        calls.append(url)
        if url == INSTRUMENTS:
            return httpx.Response(200, json=instruments)
        if url == CONSTITUENTS[0]:
            return httpx.Response(200, text="unexpected content")
        return httpx.Response(
            200, text=csv, headers={"Last-Modified": "Thu, 03 Dec 2026 03:30:52 GMT"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        result = await universe_probe(http, date(2026, 12, 3))
    assert calls == [INSTRUMENTS, *CONSTITUENTS[:2]]
    assert result["status"] == "public_universe_ready"
    assert result["mapped"] == 495 and result["constituents"] == 501
    assert result["last_modified"] and len(result["roster_sha256"]) == 64
