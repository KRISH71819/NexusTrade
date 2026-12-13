"""Dhan account and market reads for the operator-hosted live pilot."""

import csv
import io
import math


def security_map(text):
    mapping = {}
    for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff"))):
        if (
            row.get("EXCH_ID") == "NSE"
            and row.get("SEGMENT") == "E"
            and row.get("SERIES") == "EQ"
        ):
            isin, sid = row.get("ISIN"), row.get("SECURITY_ID")
            if isin and sid:
                if isin in mapping and mapping[isin] != sid:
                    raise ValueError("Ambiguous NSE equity mapping")
                mapping[isin] = str(sid)
    return mapping


class DhanAccount:
    def __init__(self, http, client_id, access_token):
        self.http, self.client_id = http, client_id
        self.headers = {"access-token": access_token, "client-id": client_id}

    async def read(self, resource):
        res = await self.http.get(
            "https://api.dhan.co/v2/" + resource, headers=self.headers
        )
        res.raise_for_status()
        return res.json()

    async def reconcile(self):
        import asyncio

        funds, holdings, positions, orders, trades = await asyncio.gather(
            *(
                self.read(p)
                for p in ("fundlimit", "holdings", "positions", "orders", "trades")
            )
        )
        if not all(isinstance(a, list) for a in (holdings, positions, orders, trades)):
            raise ValueError("Incomplete Dhan account")
        if not isinstance(funds, dict) or str(funds.get("dhanClientId", "")) != str(self.client_id):
            raise ValueError("Dhan account identity mismatch")
        raw = funds.get("availabelBalance", funds.get("availableBalance"))
        if raw is None or not math.isfinite(float(raw)):
            raise ValueError("Dhan spendable balance unavailable")
        # Use withdrawable cash if supplied to exclude pledged or unsettled funds.
        collateral = float(funds.get("collateralAmount") or 0)
        if not math.isfinite(collateral):
            raise ValueError("Unknown collateral balance")
        cash = max(0.0, float(raw) - max(0, collateral))
        withdrawable = funds.get("withdrawableBalance", funds.get("withdrawableAmount"))
        if withdrawable is not None:
            if not math.isfinite(float(withdrawable)):
                raise ValueError("Unknown withdrawal balance")
            cash = min(cash, max(0, float(withdrawable)))
        return {
            "cash": cash,
            "holdings": holdings,
            "positions": positions,
            "orders": orders,
            "trades": trades,
        }

    async def quotes(self, ids):
        res = await self.http.post(
            "https://api.dhan.co/v2/marketfeed/quote",
            headers=self.headers,
            json={"NSE_EQ": [int(i) for i in ids]},
        )
        res.raise_for_status()
        return res.json()["data"]["NSE_EQ"]
