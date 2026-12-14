"""Private Dhan connection without order execution or an IP registration declaration."""

import argparse
import asyncio
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import sys
import time

import httpx
from pymongo.errors import PyMongoError

from .broker import ACCOUNT, MODE, account_details, collect_statement, process_control
from .data.dhan import DhanAccount
from .dhan_tokens import DhanSession, WindowsVault, credential_state
from .domain import IST, paise
from .live import TERMINAL, environment
from .policy import ADAPTIVE, implementation
from .settings import Settings
from .store import identity


STOP = Path(__file__).resolve().parents[1] / ".nexus" / "dhan-dashboard.stop"


class DashboardAccount(DhanAccount):
    """Handle the explicit empty-account replies from the free Dhan API."""

    async def read(self, resource, *, params=None):
        try:
            body = await super().read(resource, params=params)
        except httpx.HTTPStatusError as exc:
            if resource != "holdings" or exc.response.status_code != 500:
                raise
            error = exc.response.json()
            self.check_identity(error)
            if (error.get("errorCode") == "DH-1111" and error.get("errorType") == "HOLDING_ERROR"
                    and error.get("errorMessage") == "No holdings available"):
                return []
            raise
        if resource == "pnlExit" and isinstance(body, dict):
            self.check_identity(body)
            if (body.get("status") == "success" and body.get("message") == "No active PNL tracking found"
                    and "pnlExitStatus" not in body):
                return {"pnlExitStatus": "INACTIVE"}
        return body


class DashboardConnection:
    """Publish account status and handle short-lived, owner-confirmed controls only."""

    def __init__(self, store, account, auth, clock=None):
        self.store, self.account, self.auth = store, account, auth
        self.clock = clock or (lambda: datetime.now(IST))
        self.owner = identity()
        self.key = sha256(("Dhan/" + account.client_id).encode()).hexdigest()[:24]
        self.registration = "unknown"
        self.check_ip = None

    def eligible(self):
        mode, ledger = (self.store.read(name)[1] or {} for name in (MODE, "live-ledger"))
        if (mode.get("mode", "paper") != "paper" or ledger.get("pending")
                or (ledger.get("book") or {}).get("positions")
                or ledger.get("account_key", self.key) != self.key):
            return False
        return self.store.lease("dhan-worker", self.owner, self.clock().timestamp(), 45)

    def publish(self, data):
        rev, _ = self.store.read(ACCOUNT)
        if not self.eligible():
            return False
        now = self.clock()
        result = {**data, "at": now.isoformat(), "ready": False, "account_only": True,
                  "authorization": self.auth.status(now)}
        return self.store.commit(ACCOUNT, rev, result, [])

    async def refresh(self):
        if not self.eligible():
            return False
        await self.auth.maintain(self.clock())
        before = self.clock()
        data, controls = await asyncio.gather(self.account.reconcile(), self.account.controls())
        if self.check_ip is None or before >= self.check_ip:
            self.registration = await self.account.registration()
            self.check_ip = before + timedelta(minutes=15)
        if not self.eligible() or self.clock() - before >= timedelta(seconds=30):
            return False
        view = {
            "at": before.isoformat(), "account_key": self.key, "account_suffix": self.account.client_id[-4:],
            "policy": ADAPTIVE, "build": implementation(), "controls": controls, "ip_status": self.registration,
            "details": account_details(data), "cash": paise(data["cash"]), "managed_value": 0,
            "positions": {}, "unresolved": 0,
            "open_orders": sum(order.get("orderStatus") not in TERMINAL for order in data["orders"]),
            "open_positions": sum(int(pos["netQty"]) != 0 for pos in data["positions"]),
            "reason": "Account controls only. Connect the registered Dhan trading host to enable Live.",
        }
        await process_control(self.store, self.account, view, self.clock, self.owner, before)
        if self.publish(view):
            await collect_statement(self.store, self.account, self.key, self.clock())
        return True

    async def run(self, started):
        try:
            while not STOP.is_file() or STOP.stat().st_mtime_ns < started:
                try:
                    if not await self.refresh():
                        return
                except (ValueError, KeyError, TypeError, ArithmeticError, httpx.HTTPError) as exc:
                    self.auth.broker_error(exc)
                    if not self.publish({"reason": "Dhan account check failed. Check Dhan Web and token status."}):
                        return
                except PyMongoError:
                    # Do not contact the broker again until the shared lease is confirmed.
                    pass
                await asyncio.sleep(15)
        finally:
            if self.eligible():
                self.publish({"reason": "Dhan dashboard worker stopped. Reconnect on your private computer."})
            self.store.lease("dhan-worker", self.owner, self.clock().timestamp(), 0)


async def connect(prompt=False, remember=False):
    started = time.time_ns()
    cfg, env = Settings.load(), environment()
    client_id = env.get("DHAN_CLIENT_ID")
    if cfg.hosted or not cfg.mongo or not client_id:
        raise SystemExit("Use the private account computer with the shared journal and Dhan client ID.")
    vault = WindowsVault(client_id) if remember else None
    token = (vault.load() if vault else None) or env.get("DHAN_ACCESS_TOKEN")
    if prompt or credential_state(token) in {"expired", "missing"}:
        if not sys.stdin.isatty():
            raise SystemExit("Open a private terminal and supply a fresh Dhan Web token.")
        import getpass
        token = getpass.getpass("Dhan Web token (hidden) ").strip()
    if not token or credential_state(token) == "expired":
        raise SystemExit("A current Dhan Web token is required.")
    store = cfg.open_store()
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as http:
            account = DashboardAccount(http, client_id, token)
            auth = DhanSession(account, automatic=True, vault=vault)
            bridge = DashboardConnection(store, account, auth)
            await bridge.run(started)
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remember-token", action="store_true", help="Keep renewals in Windows Credential Manager")
    parser.add_argument("--prompt-token", action="store_true", help="Enter a fresh Web token privately")
    parser.add_argument("--stop", action="store_true", help="Stop this checkout's dashboard-only worker")
    args = parser.parse_args()
    if args.stop:
        STOP.parent.mkdir(parents=True, exist_ok=True)
        STOP.touch()
        print("Dashboard-only stop requested. Check Dhan on the website after 30 seconds.")
        raise SystemExit(0)
    print("Dhan account controls and renewal only. This process cannot submit strategy orders.")
    asyncio.run(connect(args.prompt_token, args.remember_token))
