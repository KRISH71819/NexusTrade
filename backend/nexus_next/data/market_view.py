"""Private browsing data for the trading terminal."""

import asyncio
from collections import OrderedDict
from datetime import datetime
from math import isfinite
import time

import httpx

from ..domain import IST
from .universe import INSTRUMENTS, equity_instruments
from .upstox import INDEX

BENCHMARK = {"key": INDEX, "symbol": "NIFTY 500", "name": "Nifty 500 Index"}
DATA_ERRORS = (httpx.HTTPError, ValueError, RuntimeError, KeyError, TypeError)


def chart_bars(rows, today, daily):
    bars = {}
    for row in rows:
        try:
            stamp = datetime.fromisoformat(row[0])
            if stamp.tzinfo is None:
                continue
            stamp = stamp.astimezone(IST)
            o, h, low, c, volume = (float(value) for value in row[1:6])
            if (
                stamp.date() > today
                or not all(isfinite(x) for x in (o, h, low, c, volume))
                or not 0 < low <= min(o, c) <= max(o, c) <= h
                or volume < 0
            ):
                continue
            key = stamp.date().isoformat() if daily else int(stamp.timestamp())
            bars[key] = {
                "time": key, "open": o, "high": h, "low": low, "close": c,
                "volume": int(volume),
            }
        except (IndexError, TypeError, ValueError, OverflowError):
            continue
    return [bars[key] for key in sorted(bars)]


class MarketView:
    def __init__(self, provider):
        self.provider = provider
        self.directory_lock = asyncio.Lock()
        self.chart_lock = asyncio.Lock()
        self.instruments = {INDEX: BENCHMARK}
        self.directory_until = 0
        self.directory_status = "unavailable"
        self.charts = OrderedDict()

    async def directory(self):
        async with self.directory_lock:
            if time.monotonic() >= self.directory_until:
                try:
                    res = await self.provider.http.get(INSTRUMENTS, follow_redirects=True)
                    res.raise_for_status()
                    equities = {
                        r["instrument_key"]: {
                            "key": r["instrument_key"], "symbol": r["trading_symbol"],
                            "name": r.get("name") or r["trading_symbol"],
                        }
                        for r in equity_instruments(res.content)
                        if r.get("instrument_key", "").startswith("NSE_EQ|")
                        and r.get("trading_symbol")
                    }
                    if not equities:
                        raise ValueError("Empty NSE equity directory")
                    self.instruments = {INDEX: BENCHMARK, **equities}
                    self.directory_status = "current"
                    self.directory_until = time.monotonic() + 6 * 3600
                except DATA_ERRORS:
                    self.directory_status = "stale" if len(self.instruments) > 1 else "unavailable"
                    self.directory_until = time.monotonic() + 30
        return {"status": self.directory_status, "instruments": list(self.instruments.values())}

    async def chart(self, key, interval, session=None):
        if key not in self.instruments:
            await self.directory()
        if key not in self.instruments:
            raise LookupError("Stock is outside the available NSE equity directory")
        at = datetime.now(IST)
        today = at.date()
        daily = interval == "1D"
        active_day = bool(session and session.day == today and session.opens <= at)
        cache_key = (key, interval, today)
        async with self.chart_lock:
            now = time.monotonic()
            saved = self.charts.get(cache_key)
            if saved and saved[0] > now:
                self.charts.move_to_end(cache_key)
                return saved[1]
            if daily:
                records = await self.provider.candles(key, today)
                current = None
                bars = chart_bars(records, today, daily=True)
                if active_day and (not bars or bars[-1]["time"] != str(today)):
                    try:
                        latest = chart_bars(await self.provider.current_day(key), today, daily=True)
                    except DATA_ERRORS:
                        latest = []
                    if latest and latest[-1]["time"] == str(today):
                        bars.append(latest[-1])
                        current = "provisional"
                    else:
                        current = "unavailable"
            else:
                minutes = 5 if interval == "5m" else 15
                records = await self.provider.chart_minutes(key, today, minutes)
                try:
                    records = [*records, *await self.provider.current_minutes(key, minutes)]
                    current = "available"
                except DATA_ERRORS:
                    current = "unavailable"
                bars = chart_bars(records, today, daily=False)
            payload = {
                "instrument": self.instruments[key], "interval": interval,
                "source": "Upstox", "current_intraday": current,
                "bars": bars,
            }
            ttl = 180 if daily and not active_day else 30
            self.charts[cache_key] = (time.monotonic() + ttl, payload)
            self.charts.move_to_end(cache_key)
            if len(self.charts) > 96:
                self.charts.popitem(last=False)
            return payload
