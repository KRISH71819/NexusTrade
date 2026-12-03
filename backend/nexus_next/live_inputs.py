"""Prepare a dated live snapshot on the dedicated host. Reads market data only."""

import argparse
import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path

import httpx

from .calendar import load_session
from .data.dhan import DhanAccount, security_map
from .data.snapshots import collect, load_universe
from .data.upstox import INDEX, Upstox
from .domain import IST
from .settings import Settings

MASTER = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"


class DhanHistory:
    name = "Dhan"

    def __init__(self, account, discovery, mapping, index_id):
        self.account, self.discovery = account, discovery
        self.http = account.http
        self.mapping, self.index_id = mapping, index_id
        self.lock = asyncio.Lock()

    async def actions(self, isin):
        return await self.discovery.actions(isin)

    async def candles(self, key, prior):
        is_index = key == INDEX
        body = {
            "securityId": self.index_id if is_index else self.mapping[key],
            "exchangeSegment": "IDX_I" if is_index else "NSE_EQ",
            "instrument": "INDEX" if is_index else "EQUITY",
            "fromDate": str(prior - timedelta(days=410)),
            "toDate": str(prior + timedelta(days=1)),
            "expiryCode": 0,
            "oi": False,
        }
        async with self.lock:
            await asyncio.sleep(0.25)
            res = await self.http.post(
                "https://api.dhan.co/v2/charts/historical",
                headers=self.account.headers,
                json=body,
            )
        res.raise_for_status()
        data = res.json()
        fields = ("timestamp", "open", "high", "low", "close", "volume")
        rows = zip(*(data[k] for k in fields), strict=True)
        return [
            [
                datetime.fromtimestamp(ts, IST).isoformat(),
                open_,
                high,
                low,
                close,
                volume,
            ]
            for ts, open_, high, low, close, volume in rows
        ]


async def prepare(directory):
    cfg = Settings.load()
    if cfg.hosted:
        raise ValueError("Prepare the live inputs on the registered Dhan host")
    store = cfg.open_store()
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            discovery = Upstox(cfg.upstox, http)
            today = datetime.now(IST).date()
            session = await load_session(today, discovery, store)
            if session is None:
                return "Exchange closed"
            universe = await load_universe(session, http, store)
            res = await http.get(MASTER, follow_redirects=True)
            res.raise_for_status()
            securities = security_map(res.text)
            mapping = {
                m.key: securities[m.isin] for m in universe if m.isin in securities
            }
            account = DhanAccount(
                http, os.environ["DHAN_CLIENT_ID"], os.environ["DHAN_ACCESS_TOKEN"]
            )
            provider = DhanHistory(
                account, discovery, mapping, os.environ["NEXUS_DHAN_INDEX_ID"]
            )
            snap, actions = await collect(session, provider, store, "split_adjusted")
            issues = snap.issues(session, datetime.now(IST), set())
            if issues:
                raise ValueError(", ".join(issues))
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / (str(today) + ".json")
            draft = target.with_suffix(".tmp")
            draft.write_text(
                json.dumps(
                    {
                        "session": session.model_dump(mode="json"),
                        "snapshot": snap.model_dump(mode="json"),
                        "mapping": mapping,
                        "actions": actions,
                    }
                ),
                encoding="utf8",
            )
            draft.replace(target)
            return f"Prepared {len(snap.rows)} ranked equities"
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    print(asyncio.run(prepare(parser.parse_args().output)))
