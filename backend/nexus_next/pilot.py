"""Read-only account feasibility check. Prints metadata only."""

import argparse
import asyncio
from datetime import date, datetime, timedelta
import json

import httpx

from .data.upstox import INDEX, Upstox
from .data.universe import fetch_universe
from .domain import IST
from .settings import Settings


async def probe(cfg, http, now=None):
    if not cfg.upstox:
        return {"status": "awaiting_credentials", "missing": ["UPSTOX_ANALYTICS_TOKEN"]}
    provider = Upstox(cfg.upstox, http)
    now = (now or datetime.now(IST)).astimezone(IST)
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
    results, values = {}, {}
    for name, task in reads.items():
        try:
            data = await task
            values[name] = data
            results[name] = {"count": len(data) if data is not None else 0}
            if name in {"stock", "index"}:
                dates = sorted({date.fromisoformat(row[0][:10]) for row in data})
                results[name].update(
                    count=len(dates),
                    first_session=dates[0].isoformat() if dates else None,
                    last_session=dates[-1].isoformat() if dates else None,
                )
            elif name == "quote" and data.get(key):
                quote = data[key]
                results[name].update(
                    quote_at=quote.at.isoformat(), fresh=quote.fresh(now)
                )
        except Exception as exc:
            results[name] = {"error": type(exc).__name__}

    failures = [name for name, result in results.items() if result.get("error")]
    for name in ("stock", "index"):
        if name not in failures and results[name]["count"] < 253:
            failures.append(name)
    if results["stock"].get("last_session") != results["index"].get("last_session"):
        failures.append("missing_aligned_market_close")
    hours = values.get("exchange")
    observing = hours and (
        datetime.fromisoformat(hours[0]) <= now < datetime.fromisoformat(hours[1])
    )
    if observing and not results["quote"].get("fresh"):
        failures.append("market_quote_not_current")
    return {
        "status": "provider_checks_failed" if failures else "inspect_sample",
        "symbol": key,
        "checked_at": now.isoformat(),
        "market_open": bool(observing),
        "failed": failures,
        "checks": results,
        "pending": [
            "verify candle adjustment basis",
            "verify full universe and persistence",
        ],
    }


async def universe_probe(http, day):
    try:
        result = await fetch_universe(day, http)
    except (OSError, httpx.HTTPError, KeyError, ValueError) as exc:
        return {"status": "public_universe_unavailable", "error": type(exc).__name__}
    members = result.pop("members")
    mapped = sum(not m["key"].startswith("unmapped:") for m in members)
    return {
        "status": "public_universe_ready"
        if mapped >= len(members) * 0.95
        else "incomplete_mapping",
        "date": str(day),
        "constituents": len(members),
        "mapped": mapped,
        **result,
    }


async def main(universe):
    async with httpx.AsyncClient(timeout=15) as client:
        result = (
            await universe_probe(client, datetime.now(IST).date())
            if universe
            else await probe(Settings.load(), client)
        )
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--universe",
        action="store_true",
        help="Probe public roster and instrument master",
    )
    asyncio.run(main(parser.parse_args().universe))
