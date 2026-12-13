"""Private, resumable, point-in-time candle import. Never creates executable quotes."""

import argparse
import asyncio
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import quote

import httpx

from ..data.upstox import INDEX, Upstox
from ..domain import IST, Snapshot
from ..settings import Settings
from ..signals.breakout import from_rows
from ..store import SQLiteStore


def dated_inputs(store, start, end):
    day = start
    while day <= end:
        key = store.get("session-snapshot/" + str(day))
        if key:
            evidence = store.get("evidence/" + key)
            membership = store.get("nifty500/" + str(day))
            snapshot = Snapshot.model_validate(evidence["snapshot"])
            if (not membership or snapshot.day != day or snapshot.id != key
                    or datetime.fromisoformat(membership["observed"]) > snapshot.observed
                    or not {r.member.key for r in snapshot.rows} <= {m["key"] for m in membership["members"]}):
                raise ValueError(f"Missing dated membership evidence for {day}")
            yield snapshot, store.get("swing-prices/" + key)
        day += timedelta(days=1)


def blocks(start, end):
    while start <= end:
        through = min(start + timedelta(days=27), end)
        yield start, through
        start = through + timedelta(days=1)


def save_block(path, key, start, end, interval, rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    bars = sorted(from_rows(rows), key=lambda b: b.at)
    if not bars or len(bars) != len(rows) or len({b.at for b in bars}) != len(bars):
        raise ValueError("Missing, duplicate or invalid candles")
    if any(not start <= b.at.astimezone(IST).date() <= end for b in bars):
        raise ValueError("Unexpected candle date")
    table = pa.table({
        "instrument": [key] * len(bars), "interval_min": [interval] * len(bars),
        "at": pa.array([b.at for b in bars], type=pa.timestamp("us", tz="UTC")),
        **{field: [getattr(b, field) for b in bars] for field in ("open", "high", "low", "close", "volume")},
    })
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(".partial")
    pq.write_table(table, temp, compression="zstd", compression_level=5)
    temp.replace(path)


def file_info(path):
    import pyarrow.parquet as pq

    return {"sha256": sha256(path.read_bytes()).hexdigest(), "rows": pq.read_metadata(path).num_rows}


async def download(store, start, end, root, provider):
    if end >= datetime.now(IST).date():
        raise ValueError("Only completed historical dates may be imported")
    inputs = list(dated_inputs(store, start, end))
    if not inputs:
        raise ValueError("Collect or import dated snapshot evidence first")
    instruments = {r.member.key for snap, _ in inputs for r in snap.rows} | {INDEX}
    windows = [(1, a, b) for a, b in blocks(start, end)]
    # Separate five-minute history is only used for time-of-day volume baselines.
    windows.extend((5, a, b) for a, b in blocks(start - timedelta(days=42), end - timedelta(days=1)))
    jobs = [(key, interval, a, b) for interval, a, b in windows for key in sorted(instruments)
            if key != INDEX or interval == 1]
    result = {"source": "Upstox V3", "scope": "candle research only", "executable_sessions": 0,
              "sessions": [str(s.day) for s, _ in inputs], "files": {}, "failures": {}}
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    queue = asyncio.Queue()
    for job in jobs:
        queue.put_nowait(job)

    async def run():
        while not queue.empty():
            key, interval, begin, through = queue.get_nowait()
            name = f"{interval}m/{begin}_{through}/{sha256(key.encode()).hexdigest()}.parquet"
            target = root / name
            try:
                if not target.exists():
                    route = f"/v3/historical-candle/{quote(key, safe='')}/minutes/{interval}/{through}/{begin}"
                    data = await provider.get(route)
                    await asyncio.to_thread(save_block, target, key, begin, through, interval, data["candles"])
                result["files"][name] = await asyncio.to_thread(file_info, target)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403):
                    raise ValueError("Historical data access is unavailable") from None
                result["failures"][name] = f"HTTP {exc.response.status_code}"
            except (httpx.HTTPError, ValueError, KeyError, RuntimeError) as exc:
                result["failures"][name] = type(exc).__name__
            if (len(result["files"]) + len(result["failures"])) % 100 == 0:
                print(len(result["files"]), "files saved,", len(result["failures"]), "gaps", flush=True)
    await asyncio.gather(*(run() for _ in range(4)))
    manifest = root / f"{start}_{end}.json"
    manifest.write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    return manifest


def inspect(path):
    import duckdb

    data = json.loads(path.read_text(encoding="utf-8"))
    files = []
    for name, info in data["files"].items():
        file = (path.parent / name).resolve()
        if not file.is_relative_to(path.parent.resolve()) or file_info(file) != info:
            raise ValueError("Candle archive verification failed")
        files.append(str(file))
    if not files:
        raise ValueError("No usable historical bars")
    with duckdb.connect(config={"threads": 2, "memory_limit": "768MB"}) as db:
        rows = db.execute("""SELECT interval_min, count(*), count(distinct instrument), min("at"), max("at")
                             FROM read_parquet(?) GROUP BY interval_min ORDER BY interval_min""", [files]).fetchall()
    return {"inventory": [{"minutes": i, "bars": size, "instruments": n,
                            "first": a.isoformat(), "last": b.isoformat()} for i, size, n, a, b in rows],
            "dated_sessions": data["sessions"], "failed_files": len(data["failures"]),
            "executable_sessions": 0, "status": "Exploratory candles only"}


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat)
    parser.add_argument("--cache", type=Path, help="Read an existing private SQLite snapshot cache")
    parser.add_argument("--output", type=Path, default=Path(".nexus/candles"))
    args = parser.parse_args()
    cfg = Settings.load()
    store = SQLiteStore(args.cache) if args.cache else cfg.open_store()
    try:
        async with httpx.AsyncClient(timeout=40) as http:
            path = await download(store, args.start, args.end, args.output, Upstox(cfg.upstox, http))
        print(json.dumps(inspect(path), indent=2))
    finally:
        store.close()


if __name__ == "__main__":
    asyncio.run(main())
