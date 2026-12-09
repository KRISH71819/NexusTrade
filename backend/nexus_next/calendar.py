import asyncio
from datetime import datetime, timedelta

from .domain import Session


async def load_session(day, provider, store):
    async def hours(d):
        key = "nse-hours/" + str(d)
        record = await asyncio.to_thread(store.get, key)
        if record is None:
            record = {"hours": await provider.hours(d)}
            await asyncio.to_thread(store.put, key, record)
        return record["hours"]

    times = await hours(day)
    if not times:
        return None

    async def neighbor(step):
        for offset in range(1, 15):
            d = day + timedelta(days=step * offset)
            if await hours(d):
                return d
        raise ValueError("Exchange session boundary unavailable")

    prior, after = await neighbor(-1), await neighbor(1)
    return Session(
        day=day,
        prior=prior,
        opens=datetime.fromisoformat(times[0]),
        closes=datetime.fromisoformat(times[1]),
        month_first=prior.month != day.month,
        week_first=prior.isocalendar()[:2] != day.isocalendar()[:2],
        week_last=after.isocalendar()[:2] != day.isocalendar()[:2],
    )
