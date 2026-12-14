from datetime import date, datetime, timedelta
import httpx
import pytest
from nexus_next.calendar import load_session
from nexus_next.domain import IST
from nexus_next.runtime import Runtime
from nexus_next.settings import Settings


@pytest.mark.asyncio
async def test_first_session_after_holiday_and_weekend(rig):
    class Feed:
        async def hours(self, d):
            if d.weekday() > 4 or d == date(2026, 5, 1):
                return None
            a = datetime(d.year, d.month, d.day, 9, 15, tzinfo=IST)
            return [a.isoformat(), (a + timedelta(hours=6, minutes=15)).isoformat()]

    session = await load_session(date(2026, 5, 4), Feed(), rig[0])
    assert (
        session.month_first
        and session.week_first
        and str(session.prior) == "2026-04-30"
    )
    assert await load_session(date(2026, 5, 1), Feed(), rig[0]) is None


@pytest.mark.asyncio
async def test_earnings_redirect_retries_only_known_nse_host_with_original_dates(rig, inputs):
    session, snapshot, _ = inputs
    member = snapshot.rows[0].member
    tomorrow = session.day + timedelta(days=1)
    seen = []

    def exchange(request):
        seen.append(request.url.host)
        assert request.url.path == "/api/event-calendar"
        assert dict(request.url.params) == {"index": "equities", "from_date": session.day.strftime("%d-%m-%Y"),
                                           "to_date": tomorrow.strftime("%d-%m-%Y")}
        if request.url.host == "www.nseindia.com":
            return httpx.Response(301, headers={"Location": "https://untrusted.invalid/unrelated"})
        return httpx.Response(200, json=[{"symbol": member.symbol, "purpose": "Financial results",
                                         "date": tomorrow.strftime("%d-%b-%Y")}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
        runtime = Runtime(Settings(scheduler=False), rig[0], client)
        runtime.session, runtime.snapshot = session, snapshot
        await runtime.refresh_earnings(session)
        assert seen == ["www.nseindia.com", "www.nseindia.in"]
        assert runtime.earnings["earnings_known"]
        assert runtime.earnings["earnings"] == [member.key]
