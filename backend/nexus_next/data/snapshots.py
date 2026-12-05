import asyncio
from datetime import datetime, timedelta, timezone

import httpx

from ..domain import Bar, Member
from ..signals.price import build_snapshot
from ..signals.swing import price_inputs
from .actions import actions, adjusted_bars
from .archive import archive_bars, read_bars
from .final_closes import load_final_closes
from .universe import fetch_universe
from .upstox import INDEX


async def load_universe(session, http, store):
    cache = "nifty500/" + str(session.day)
    saved = await asyncio.to_thread(store.get, cache)
    if saved is None:
        await asyncio.to_thread(
            store.put, cache, await fetch_universe(session.day, http)
        )
        saved = await asyncio.to_thread(store.get, cache)
    return [Member.model_validate(m) for m in saved["members"]]


async def collect(session, provider, store, basis):
    universe = await load_universe(session, provider.http, store)
    prior = session.prior
    prior_text = str(prior)
    source = getattr(provider, "name", "Upstox")
    final_lock = asyncio.Lock()
    fallback = None
    fallback_error = None

    async def final_closes():
        nonlocal fallback, fallback_error
        async with final_lock:
            if fallback is None and fallback_error is None:
                try:
                    fallback = await load_final_closes(prior, provider.http, store)
                except ValueError as exc:
                    fallback_error = exc
            if fallback_error:
                raise fallback_error
            return fallback

    index_candles = await provider.candles(INDEX, prior)
    index_supplemented = not any(row[0][:10] == prior_text for row in index_candles)
    if index_supplemented:
        if source != "Upstox":
            raise ValueError("Missing finalized reference close")
        index_candles = [*index_candles, (await final_closes())["index"]]
    benchmark = [
        Bar(day=r[0][:10], close=r[4], adjusted=r[4], volume=r[5])
        for r in index_candles
    ]
    history, today_actions, failures, supplemented_keys = {}, {}, {}, set()
    sem = asyncio.Semaphore(6)

    async def one(m):
        if m.key.startswith("unmapped:"):
            return
        async with sem:
            key = f"history/v3/{source}/{session.day}/{basis}/{m.isin}"
            record = await asyncio.to_thread(store.get, key)
            try:
                if record is None:
                    candles, company = await asyncio.gather(
                        provider.candles(m.key, prior), provider.actions(m.isin)
                    )
                    current = actions(
                        company, session.day - timedelta(days=410), session.day
                    )
                    supplemented = False
                    if not any(row[0][:10] == prior_text for row in candles):
                        adjusted_event = basis in {
                            "split_adjusted",
                            "total_return",
                        } and any(
                            row["day"] == prior_text
                            and row["kind"] in {"split", "bonus"}
                            for row in current
                        )
                        if source != "Upstox" or adjusted_event:
                            raise ValueError("Missing compatible vendor close")
                        official = (await final_closes())["cash"].get(m.isin)
                        if official is None:
                            raise ValueError("Missing finalized equity close")
                        candles = [*candles, official]
                        supplemented = True
                    bars = adjusted_bars(candles, company, prior, basis)
                    blocks = await asyncio.to_thread(archive_bars, store, bars)
                    record = {
                        "blocks": blocks,
                        "actions": current,
                        "nse_final": supplemented,
                    }
                    await asyncio.to_thread(store.put, key, record)
                else:
                    bars = await asyncio.to_thread(read_bars, store, record["blocks"])
                history[m.key] = bars
                if record["nse_final"]:
                    supplemented_keys.add(m.key)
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
    closing_source = None
    if index_supplemented or supplemented_keys:
        files = fallback or await final_closes()
        closing_source = {
            **files["evidence"],
            "index_supplemented": index_supplemented,
            "equities_supplemented": len(supplemented_keys),
        }
    store.put(
        "evidence/" + snap.id,
        {
            "snapshot": snap.model_dump(mode="json"),
            "universe_ref": "nifty500/" + str(session.day),
            "faults": failures,
            "closing_source": closing_source,
            "actions": today_actions,
        },
    )
    swing = price_inputs(snap, history, benchmark)
    if swing:
        store.put("swing-prices/" + snap.id, swing)
    return snap, today_actions
