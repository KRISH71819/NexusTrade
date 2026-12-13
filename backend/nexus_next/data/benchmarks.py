"""Matched official Nifty 500 TRI and investable direct-growth NAV evidence."""

import asyncio
from datetime import datetime, timedelta
from math import isfinite

from .swing_financials import refresh_tri

SCHEME = "147625"
ISIN = "INF247L01957"
NAV = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx"
FUND = "Motilal Oswal Nifty 500 Index Fund · Direct Growth"


def parse_nav(text):
    rows = {}
    for raw in text.splitlines():
        columns = [c.strip() for c in raw.split(";")]
        if columns[0] != SCHEME or ISIN not in columns:
            continue
        when = datetime.strptime(columns[-1], "%d-%b-%Y").date()
        value = float(columns[-2])
        if not isfinite(value) or value <= 0 or when in rows:
            raise ValueError("Invalid benchmark fund series")
        rows[when] = value
    if not rows:
        raise ValueError("AMFI direct growth NAV unavailable")
    return rows


async def refresh_fund(http, store, day, prior):
    keys = [f"amfi/{SCHEME}/{when}" for when in (prior, day)]
    existing = await asyncio.to_thread(store.get_many, keys)
    if all(key in existing for key in keys):
        return
    start = day - timedelta(days=45)
    response = await http.get(NAV, params={"frmdt": start.strftime("%d-%b-%Y"),
                                           "todt": day.strftime("%d-%b-%Y"), "mf": "55"},
                              follow_redirects=True, timeout=30)
    response.raise_for_status()
    series = parse_nav(response.text)

    def save():
        for when, value in series.items():
            if start <= when <= day:
                store.put(f"amfi/{SCHEME}/{when}", {"value": value, "source": NAV, "isin": ISIN})
        if not all(store.get(k) for k in keys):
            raise ValueError("Missing official fund observations")
    await asyncio.to_thread(save)


async def collect_benchmarks(http, store, day, prior):
    await asyncio.gather(refresh_tri(http, store, day, prior), refresh_fund(http, store, day, prior))
    keys = {field: f"{prefix}/{when}" for field, prefix, when in [
        ("tri", "nifty500-tri", day), ("tri_prior", "nifty500-tri", prior),
        ("fund", f"amfi/{SCHEME}", day), ("fund_prior", f"amfi/{SCHEME}", prior),
    ]}
    data = await asyncio.to_thread(store.get_many, keys.values())
    return {field: data[key]["value"] for field, key in keys.items()}
