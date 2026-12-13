from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import time
from urllib.parse import quote as urlquote

import httpx

from ..domain import IST, Quote

INDEX = "NSE_INDEX|Nifty 500"


def millis(value):
    return datetime.fromtimestamp(int(value) / 1000, timezone.utc)


def parse_quotes(rows):
    quotes = {}
    for row in rows.values():
        try:
            bid, ask = row["depth"]["buy"][0], row["depth"]["sell"][0]
            q = Quote(
                at=datetime.fromisoformat(row["timestamp"]),
                last=row["last_price"],
                bid=bid["price"],
                ask=ask["price"],
                bid_size=bid["quantity"],
                ask_size=ask["quantity"],
                lower=row.get("lower_circuit_limit") or 0,
                upper=row.get("upper_circuit_limit") or 0,
            )
            quotes[row["instrument_token"]] = q
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return quotes


class Upstox:
    def __init__(self, token, http: httpx.AsyncClient):
        self.token, self.http = token, http
        self.lock = asyncio.Lock()
        self.next_call = 0.0

    async def get(self, path, params=None):
        if not self.token:
            raise ValueError("Upstox Analytics Token required")
        for attempt in range(3):
            async with self.lock:
                await asyncio.sleep(max(0, self.next_call - time.monotonic()))
                self.next_call = time.monotonic() + 0.40
            res = await self.http.get(
                "https://api.upstox.com" + path,
                params=params,
                headers={
                    "Authorization": "Bearer " + self.token,
                    "Accept": "application/json",
                },
            )
            if res.status_code != 429:
                res.raise_for_status()
                payload = res.json()
                if payload.get("status") != "success":
                    raise ValueError("Upstox returned an incomplete response")
                return payload["data"]
            if attempt < 2:
                await asyncio.sleep(min(60, float(res.headers.get("Retry-After", 5))))
        raise RuntimeError("Upstox rate limit")

    async def candles(self, key, day):
        start = day - timedelta(days=410)
        data = await self.get(
            f"/v3/historical-candle/{urlquote(key, safe='')}/days/1/{day}/{start}"
        )
        return data["candles"]

    async def chart_minutes(self, key, day, interval=15):
        instrument = urlquote(key, safe="")
        start = day - timedelta(days=10)
        daily_window = await self.get(
            f"/v3/historical-candle/{instrument}/minutes/{interval}/{day}/{start}"
        )
        return daily_window["candles"]

    async def current_minutes(self, key, interval=15):
        data = await self.get(
            f"/v3/historical-candle/intraday/{urlquote(key, safe='')}/minutes/{interval}"
        )
        return data["candles"]

    async def signal_history(self, key, day):
        instrument = urlquote(key, safe="")
        start = day - timedelta(days=27)
        route = f"/v3/historical-candle/{instrument}/minutes/5"
        rows = (await self.get(f"{route}/{day}/{start}"))["candles"]
        if len({row[0][:10] for row in rows if row[0][11:16] == "09:15"}) < 20:
            end = start - timedelta(days=1)
            rows.extend((await self.get(f"{route}/{end}/{end - timedelta(days=13)}"))["candles"])
        return rows

    async def current_day(self, key):
        data = await self.get(
            f"/v3/historical-candle/intraday/{urlquote(key, safe='')}/days/1"
        )
        return data["candles"]

    async def actions(self, isin):
        return await self.get(
            f"/v2/fundamentals/{urlquote(isin, safe='')}/corporate-actions"
        )

    async def quotes(self, keys):
        if not keys:
            return {}
        data = await self.get(
            "/v2/market-quote/quotes", {"instrument_key": ",".join(sorted(keys))}
        )
        return parse_quotes(data)

    async def news(self, keys):
        articles = []
        keys = sorted(keys)
        for i in range(0, len(keys), 30):
            rows = await self.get(
                "/v2/news",
                {
                    "category": "instrument_keys",
                    "instrument_keys": ",".join(keys[i : i + 30]),
                },
            )
            for instrument, group in rows.items():
                for row in group:
                    articles.append(
                        {
                            "title": row["heading"],
                            "url": row["article_link"],
                            "instrument": instrument,
                            "published": millis(row["published_time"]).isoformat(),
                            "source": "Upstox",
                        }
                    )
        return articles

    async def hours(self, day: date):
        rows = await self.get(f"/v2/market/timings/{day}")
        session = next((r for r in rows if r["exchange"] == "NSE"), None)
        if not session:
            return None
        start, end = (
            millis(session[k]).astimezone(IST) for k in ("start_time", "end_time")
        )
        if start.date() != day or end.date() != day:
            raise ValueError("Exchange calendar date mismatch")
        # Some timetable versions include pre-open. Cash continuous starts at 09:15.
        if (start.hour, start.minute) == (9, 0):
            start += timedelta(minutes=15)
        return [start.isoformat(), end.isoformat()]
