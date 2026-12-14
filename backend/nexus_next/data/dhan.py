"""Dhan API access on the registered account host. No tokens enter the shared store."""

import asyncio
import csv
import io
import math

import httpx

from ..domain import paise


API = "https://api.dhan.co/v2/"


def amount(value):
    return None if value is None else paise(float(value))


def normalize_exit(body):
    status = body.get("pnlExitStatus")
    # The free account API uses a message when tracking has never been set.
    if status == "INACTIVE" or ("pnlExitStatus" not in body and body.get("status") == "success"
                                and body.get("message") == "No active PNL tracking found"):
        return {"status": "inactive"}
    if status != "ACTIVE":
        raise ValueError("Unknown P&L exit state")
    products = body.get("productType")
    if isinstance(products, str):
        products = [products]
    if (not isinstance(products, list) or not products or set(products) - {"INTRADAY", "DELIVERY"}
            or type(body.get("enableKillSwitch")) is not bool):
        raise ValueError("Unknown P&L exit scope")
    return {"status": "active", "products": sorted(set(products)), "kill": body["enableKillSwitch"],
            "profit": amount(body["profit"]), "loss": amount(body["loss"])}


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

    def check_identity(self, body, *, required=False):
        if (not isinstance(body, dict)
                or (required or "dhanClientId" in body) and str(body.get("dhanClientId")) != self.client_id):
            raise ValueError("Dhan account identity mismatch")

    async def read(self, resource, *, params=None):
        res = await self.http.get(API + resource, params=params, headers=self.headers, follow_redirects=False)
        if resource == "holdings" and res.status_code == 500:
            # Dhan returns this specific error instead of [] for an empty demat
            # account. An outage, a different code or an ID mismatch must block.
            error = res.json()
            self.check_identity(error)
            if (error.get("errorCode") == "DH-1111" and error.get("errorType") == "HOLDING_ERROR"
                    and error.get("errorMessage") == "No holdings available"):
                return []
        res.raise_for_status()
        return res.json()

    async def registration(self):
        """Expose setup status without publishing IP addresses."""
        try:
            state = await self.read("ip/getIP")
            if isinstance(state, list) and len(state) == 1:
                state = state[0]
            self.check_identity(state)
            if "status" in state and str(state["status"]).lower() != "success":
                return "unknown"
            if not ({"primaryIP", "secondaryIP"} & state.keys()):
                return "unknown"
            if not any(state.get(key) for key in ("primaryIP", "secondaryIP")):
                return "missing"
            return "registered"
        except (httpx.HTTPError, ValueError):
            return "unknown"

    async def controls(self):
        async def fetch(resource):
            try:
                value = await self.read(resource)
                self.check_identity(value)
                if "status" in value and str(value["status"]).lower() != "success":
                    raise ValueError("Dhan control status unavailable")
                if resource == "killswitch":
                    if value.get("killSwitchStatus") == "" and "dhanClientId" in value:
                        # A verified account can return a blank flag. It may
                        # request a block, but cannot arm or remove one.
                        return "unreported"
                    return {"ACTIVE": "active", "INACTIVE": "inactive"}[value["killSwitchStatus"]]
                return normalize_exit(value)
            except (httpx.HTTPError, ValueError, TypeError, KeyError, ArithmeticError):
                return "unknown" if resource == "killswitch" else {"status": "unknown"}

        kill, pnl = await asyncio.gather(fetch("killswitch"), fetch("pnlExit"))
        return {"kill": kill, "pnl": pnl}

    async def update_control(self, action, settings):
        """Only fixed, reviewed operations. Success must be verified by a subsequent read."""
        if action in {"kill_on", "kill_off"}:
            res = await self.http.post(API + "killswitch", headers=self.headers, follow_redirects=False,
                params={"killSwitchStatus": "ACTIVATE" if action == "kill_on" else "DEACTIVATE"})
        elif action == "pnl_set":
            res = await self.http.post(API + "pnlExit", headers=self.headers, follow_redirects=False, json={
                "dhanClientId": self.client_id, "profitValue": settings["profit_inr"],
                "lossValue": settings["loss_inr"], "productType": ["INTRADAY"],
                "enableKillSwitch": settings["enable_kill"]})
        elif action == "pnl_stop":
            res = await self.http.delete(API + "pnlExit", headers=self.headers, follow_redirects=False)
        else:
            raise ValueError("Unknown Dhan control")
        res.raise_for_status()

    async def statements(self, start, end, page):
        trades, ledger = await asyncio.gather(
            self.read(f"trades/{start}/{end}/{page}"),
            self.read("ledger", params={"from-date": start, "to-date": end}))
        if not isinstance(trades, list) or not isinstance(ledger, list):
            raise ValueError("Dhan statement unavailable")
        for row in trades + ledger:
            self.check_identity(row)
        return trades, ledger

    async def reconcile(self):
        funds, holdings, positions, orders, trades = await asyncio.gather(
            *(
                self.read(p)
                for p in ("fundlimit", "holdings", "positions", "orders", "trades")
            )
        )
        if not all(isinstance(a, list) for a in (holdings, positions, orders, trades)):
            raise ValueError("Incomplete Dhan account")
        self.check_identity(funds, required=True)
        for rows in (holdings, positions, orders, trades):
            for row in rows:
                self.check_identity(row)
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
            "funds": {"available": amount(raw), "collateral": amount(collateral),
                      "withdrawable": amount(withdrawable), "used": amount(funds.get("utilizedAmount")),
                      "opening": amount(funds.get("sodLimit")), "payout": amount(funds.get("blockedPayoutAmount"))},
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
