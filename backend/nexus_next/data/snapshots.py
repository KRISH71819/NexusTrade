import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

import httpx

from ..domain import IST, Bar, Member
from ..signals.price import build_snapshot
from .actions import actions, adjusted_bars
from .archive import archive_bars, read_bars
from .universe import CONSTITUENTS, INSTRUMENTS, members
from .upstox import INDEX


async def load_universe(session, http, store):
    cache = "nifty500/" + str(session.day)
    saved = store.get(cache)
    if saved is None:
        instruments = await http.get(INSTRUMENTS, follow_redirects=True)
        instruments.raise_for_status()
        directory = os.getenv("NEXUS_CONSTITUENTS_DIR")
        local = Path(directory) / (str(session.day) + ".csv") if directory else None
        if local and local.is_file():
            dated = members(local.read_text(encoding="utf-8-sig"), instruments.content)
            source = "operator-dated NSE constituent file"
        else:
            for source in (
                CONSTITUENTS,
                "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
            ):
                try:
                    response = await http.get(source, follow_redirects=True)
                    response.raise_for_status()
                    dated = members(response.text, instruments.content)
                    break
                except (httpx.HTTPError, KeyError, ValueError):
                    continue
            else:
                raise ValueError(
                    "Official universe unavailable. Supply a dated official constituent file."
                )
        saved = {
            "observed": datetime.now(IST).isoformat(),
            "source": source,
            "members": [m.model_dump() for m in dated],
        }
        store.put(cache, saved)
    return [Member.model_validate(m) for m in saved["members"]]


async def collect(session, provider, store, basis):
    universe = await load_universe(session, provider.http, store)
    prior = session.prior
    index_candles = await provider.candles(INDEX, prior)
    benchmark = [
        Bar(day=r[0][:10], close=r[4], adjusted=r[4], volume=r[5])
        for r in index_candles
    ]
    history, today_actions, failures = {}, {}, {}
    source = getattr(provider, "name", "Upstox")
    sem = asyncio.Semaphore(6)

    async def one(m):
        if m.key.startswith("unmapped:"):
            return
        async with sem:
            key = f"history/v2/{source}/{session.day}/{basis}/{m.isin}"
            record = await asyncio.to_thread(store.get, key)
            try:
                if record is None:
                    candles, company = await asyncio.gather(
                        provider.candles(m.key, prior), provider.actions(m.isin)
                    )
                    bars = adjusted_bars(candles, company, prior, basis)
                    current = actions(
                        company, session.day - timedelta(days=410), session.day
                    )
                    blocks = await asyncio.to_thread(archive_bars, store, bars)
                    record = {"blocks": blocks, "actions": current}
                    await asyncio.to_thread(store.put, key, record)
                else:
                    bars = await asyncio.to_thread(read_bars, store, record["blocks"])
                history[m.key] = bars
                if record["actions"]:
                    today_actions[m.key] = record["actions"]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403}:
                    raise
                failures[m.key] = f"provider HTTP {exc.response.status_code}"
            except (ValueError, KeyError, httpx.TransportError, RuntimeError) as exc:
                failures[m.key] = type(exc).__name__

    tasks = [asyncio.create_task(one(m)) for m in universe]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    snap = build_snapshot(
        session.day,
        prior,
        datetime.now(timezone.utc),
        universe,
        history,
        benchmark,
        source,
    )
    store.put(
        "evidence/" + snap.id,
        {
            "snapshot": snap.model_dump(mode="json"),
            "faults": failures,
            "actions": today_actions,
        },
    )
    return snap, today_actions
