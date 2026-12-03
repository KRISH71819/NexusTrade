from datetime import date, datetime, timedelta
import pytest
from nexus_next.calendar import load_session
from nexus_next.domain import IST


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
