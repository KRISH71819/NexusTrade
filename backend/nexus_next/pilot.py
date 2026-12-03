"""Read-only account feasibility check. Prints metadata only."""

import asyncio
from datetime import datetime, timedelta
import json

import httpx

from .data.upstox import INDEX, Upstox
from .domain import IST
from .settings import Settings


async def probe(cfg, http):
    if not cfg.upstox:
        return {"status": "awaiting_credentials", "missing": ["UPSTOX_ANALYTICS_TOKEN"]}
    provider = Upstox(cfg.upstox, http)
    now = datetime.now(IST)
    prior = now.date() - timedelta(days=1)
    key = "NSE_EQ|INE002A01018"
    reads = {
        "stock": provider.candles(key, prior),
        "index": provider.candles(INDEX, prior),
        "actions": provider.actions("INE002A01018"),
        "news": provider.news({key}),
        "quote": provider.quotes({key}),
        "exchange": provider.hours(now.date()),
    }
    results = {}
    for name, task in reads.items():
        try:
            data = await task
            results[name] = {
                "count": len(data) if data else 0,
                "checked": now.isoformat(),
            }
        except Exception as exc:
            results[name] = {"error": type(exc).__name__}
    return {"status": "inspect_sample", "symbol": key, "checks": results}


async def main():
    async with httpx.AsyncClient(timeout=15) as client:
        print(json.dumps(await probe(Settings.load(), client), indent=2))


if __name__ == "__main__":
    asyncio.run(main())
