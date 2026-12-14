"""Authenticated broker controls. Only the private Dhan worker contacts the account."""

from datetime import date, datetime, timedelta
from typing import Literal

import httpx
from pydantic import BaseModel, Field, model_validator

from .data.dhan import amount
from .domain import IST, utcstamp
from .journal import Event
from .policy import ADAPTIVE, digest, implementation

MODE = "operator-mode"
ACCOUNT = "live-account"
STATEMENTS = "dhan-statements"
LIFETIME = timedelta(seconds=45)
MAX_ROWS = 100


class Selection(BaseModel, extra="forbid"):
    account_key: str = Field(pattern=r"^[0-9a-f]{24}$")


class Confirmed(Selection):
    confirm_real_account: bool = Field(strict=True)
    epoch: int = Field(strict=True, ge=0)


class EntryPause(Confirmed):
    paused: bool = Field(strict=True)
    revision: int = Field(strict=True, ge=0)


class ExitLimits(BaseModel, extra="forbid"):
    profit_inr: int = Field(strict=True, gt=0, le=1_000_000_000)
    loss_inr: int = Field(strict=True, gt=0, le=1_000_000_000)
    enable_kill: bool = Field(strict=True)


class BrokerAction(Confirmed):
    action: Literal["kill_on", "kill_off", "pnl_set", "pnl_stop"]
    expected: str = Field(pattern=r"^[0-9a-f]{64}$")
    settings: ExitLimits | None = None

    @model_validator(mode="after")
    def limits(self):
        if (self.action == "pnl_set") != (self.settings is not None):
            raise ValueError("Set both limits only when configuring a P&L exit")
        return self


class StatementRequest(Selection):
    start: date
    end: date
    page: int = Field(strict=True, ge=0, le=9999)


def broker_version(account):
    return digest([account.get("account_key"), account.get("build"), account.get("controls")])


def connected(account, now):
    try:
        age = now - datetime.fromisoformat(account["at"])
        return (timedelta(0) <= age <= LIFETIME and account.get("policy") == ADAPTIVE
                and account.get("build") == implementation() and bool(account.get("account_key"))
                and account.get("controls") is not None)
    except (KeyError, TypeError, ValueError):
        return False


def selected(account, payload, now):
    if not connected(account, now) or account.get("account_key") != payload.account_key:
        raise ValueError("Reconnect the matching Dhan account and review its current status.")


def can_submit(payload, account):
    controls = account["controls"]
    if payload.expected != broker_version(account):
        raise ValueError("Dhan settings changed. Review the current state before confirming.")
    if payload.action == "kill_on":
        if controls["kill"] not in ("inactive", "unreported"):
            raise ValueError("Refresh the Dhan kill switch status first.")
        if (account.get("positions") or any(account.get(k) != 0 for k in
                                             ("open_positions", "open_orders", "unresolved"))):
            raise ValueError("Close Dhan positions and resolve all open orders before activating the kill switch.")
    elif payload.action == "kill_off":
        if controls["kill"] != "active":
            raise ValueError("Dhan must confirm the kill switch is active first.")
    elif payload.action == "pnl_set":
        if controls["kill"] != "inactive" or controls["pnl"]["status"] != "inactive":
            raise ValueError("Check the kill switch and stop any existing P&L exit before setting new limits.")
    elif payload.action == "pnl_stop" and controls["pnl"]["status"] != "active":
        raise ValueError("There is no verified active P&L exit.")


def action_status(command, now):
    if not command:
        return None
    if command["state"] in ("queued", "sent") and now >= datetime.fromisoformat(command["until"]):
        return {**command, "state": "unknown" if command["state"] == "sent" else "expired"}
    return command


def waiting(mode, now):
    item = action_status(mode.get("command"), now)
    return item and item["state"] in ("queued", "sent")


def control_pending(mode, account, now):
    command = action_status(mode.get("command"), now)
    if not command:
        return False
    if waiting(mode, now) or not connected(account, now):
        return True
    check_after = command.get("updated", command["requested"])
    if command["state"] in ("unknown", "expired"):
        check_after = command["until"]
    return datetime.fromisoformat(account["at"]) < datetime.fromisoformat(check_after)


def current(store):
    records = store.read_many((MODE, ACCOUNT))
    rev, mode = records[MODE]
    return rev, mode or {"mode": "paper", "cap": 0, "epoch": 0}, records[ACCOUNT][1] or {}


def queue_control(store, payload, now):
    rev, mode, account = current(store)
    if not payload.confirm_real_account:
        raise ValueError("Confirm this change to the real Dhan account.")
    body = payload.model_dump(mode="json")
    key = digest(body)
    previous = mode.get("command")
    if previous and previous["id"] == key:
        return action_status(previous, now)
    selected(account, payload, now)
    if mode["epoch"] != payload.epoch or control_pending(mode, account, now):
        raise ValueError("Another request changed the account. Refresh Dhan.")
    if mode["mode"] == "live" and (payload.action != "kill_on" or mode.get("account_key") != payload.account_key):
        raise ValueError("Return to Paper before changing Dhan exit settings or removing a trading block.")
    can_submit(payload, account)
    command = {**body, "id": key, "state": "queued", "build": implementation(),
               "requested": utcstamp(now), "until": utcstamp(now + LIFETIME)}
    # One atomic write both disarms the app and invalidates every in-flight
    # submission check. A broker action can never authorize Live trading.
    state = {"mode": "paper", "cap": 0, "epoch": mode["epoch"] + 1, "command": command}
    event = Event.make("broker_control", now, **command)
    if not store.commit(MODE, rev, state, [event]):
        raise ValueError("Account mode changed. Review the current Dhan state.")
    return command


def pause_entries(store, payload, now):
    rev, mode, account = current(store)
    if (not payload.confirm_real_account or mode["mode"] != "live" or mode["epoch"] != payload.epoch
            or mode.get("pause_revision", 0) != payload.revision
            or payload.account_key != mode.get("account_key")):
        raise ValueError("Review the current Live account and confirm the change.")
    if not payload.paused:
        selected(account, payload, now)
        if (account["controls"]["kill"] != "inactive" or not account.get("ready")
                or account.get("risk") != "normal" or mode.get("build") != implementation()):
            raise ValueError("Dhan reconciliation and normal risk limits are required before resuming buys.")
    if bool(mode.get("buys_paused")) != payload.paused:
        state = {**mode, "buys_paused": payload.paused, "pause_at": utcstamp(now),
                 "pause_revision": payload.revision + 1}
        event = Event.make("broker_entry_pause", now, paused=payload.paused, epoch=mode["epoch"])
        if not store.commit(MODE, rev, state, [event]):
            raise ValueError("Live account changed. Review the current state.")
    return {"buys_paused": payload.paused}


def matches(command, controls):
    action = command["action"]
    if action in ("kill_on", "kill_off"):
        return controls["kill"] == ("active" if action == "kill_on" else "inactive")
    if action == "pnl_stop":
        return controls["pnl"]["status"] == "inactive"
    limits = command["settings"]
    return controls["pnl"] == {"status": "active", "products": ["INTRADAY"],
                               "profit": limits["profit_inr"] * 100, "loss": limits["loss_inr"] * 100,
                               "kill": limits["enable_kill"]}


async def process_control(store, account, view, clock, owner, before_read):
    """Claim once before sending. After a crash or lost response, read back only."""
    rev, mode = store.read(MODE)
    command = (mode or {}).get("command")
    now = clock()
    if not command or command["state"] not in ("queued", "sent"):
        return

    def record(state):
        nonlocal rev, command, mode
        command = {**command, "state": state, "updated": utcstamp(clock())}
        mode = {**mode, "command": command}
        if not store.commit(MODE, rev, mode, [Event.make("broker_control", clock(), **command)]):
            return False
        rev += 1
        return True

    payload = BrokerAction.model_validate({k: command[k] for k in BrokerAction.model_fields})
    if (mode.get("mode") != "paper" or mode.get("epoch") != payload.epoch + 1
            or command.get("build") != implementation() or not payload.confirm_real_account
            or digest(payload.model_dump(mode="json")) != command["id"]
            or view["account_key"] != payload.account_key):
        record("rejected")
        return
    if command["state"] == "sent":
        if matches(command, view["controls"]):
            record("verified")
        elif now >= datetime.fromisoformat(command["until"]):
            record("unknown")
        return
    if (not timedelta(0) <= now - datetime.fromisoformat(command["requested"]) < LIFETIME
            or now >= datetime.fromisoformat(command["until"])
            or now.astimezone(IST).date() != datetime.fromisoformat(command["requested"]).astimezone(IST).date()):
        record("expired")
        return
    # If this request arrived during reconciliation, wait for a full
    # post-request broker snapshot. Never authorize from the page's copy.
    if before_read < datetime.fromisoformat(command["requested"]):
        return
    try:
        selected(view, payload, now)
        can_submit(payload, view)
    except ValueError:
        record("rejected")
        return
    if not store.lease("dhan-worker", owner, now.timestamp(), 45) or not record("sent"):
        return
    if store.read(MODE) != (rev, mode) or clock() >= datetime.fromisoformat(command["until"]):
        record("expired")
        return
    rejected = False
    try:
        await account.update_control(payload.action, command["settings"])
    except httpx.HTTPStatusError as exc:
        rejected = 400 <= exc.response.status_code < 500
    except httpx.HTTPError:
        pass
    view["controls"] = await account.controls()
    if matches(command, view["controls"]):
        record("verified")
    elif rejected:
        record("rejected")


def stop_if_locked(store, view, now):
    """A Dhan-side block must not silently rearm the strategy when Dhan resets it."""
    if view["controls"]["kill"] != "active":
        return
    rev, mode = store.read(MODE)
    if mode and mode["mode"] == "live" and mode.get("account_key") == view["account_key"]:
        state = {"mode": "paper", "cap": 0, "epoch": mode["epoch"] + 1}
        if not store.commit(MODE, rev, state, [Event.make("broker_kill_disarm", now)]):
            raise RuntimeError("Broker mode changed while trading was blocked")


def control_panel(mode, account, now):
    account = account or {}
    command = action_status(mode.get("command"), now)
    if command and command.get("account_key") != account.get("account_key"):
        command = None
    return {"connected": connected(account, now), "expected": broker_version(account),
            "epoch": mode.get("epoch", 0), "buys_paused": bool(mode.get("buys_paused")),
            "pause_revision": mode.get("pause_revision", 0), "account_key": mode.get("account_key"),
            "pending": control_pending(mode, account, now),
            "command": command}


def trade_row(row):
    return {"symbol": row.get("tradingSymbol") or row.get("customSymbol"),
            "time": row.get("exchangeTime") or row.get("createTime"),
            "product": row.get("productType"), "side": row.get("transactionType"),
            "qty": row.get("tradedQuantity"), "price": amount(row.get("tradedPrice"))}


def account_details(data):
    """Publish display fields only. Broker identifiers and raw responses stay private."""
    def recent(group):
        return sorted(data[group], key=lambda x: x.get("updateTime") or x.get("createTime") or "", reverse=True)[:MAX_ROWS]

    return {
        "funds": data["funds"],
        "counts": {name: len(data[name]) for name in ("positions", "holdings", "orders", "trades")},
        "holdings": [{"symbol": r.get("tradingSymbol"), "total": r.get("totalQty"),
                      "available": r.get("availableQty"), "avg": amount(r.get("avgCostPrice")),
                      "last": amount(r.get("lastTradedPrice"))} for r in data["holdings"][:MAX_ROWS]],
        "positions": [{"symbol": r.get("tradingSymbol"), "product": r.get("productType"),
                       "qty": r.get("netQty"), "realized": amount(r.get("realizedProfit")),
                       "unrealized": amount(r.get("unrealizedProfit"))} for r in data["positions"][:MAX_ROWS]],
        "orders": [{"symbol": r.get("tradingSymbol"), "product": r.get("productType"),
                    "status": r.get("orderStatus"), "side": r.get("transactionType"),
                    "qty": r.get("quantity"), "filled": r.get("filledQty"),
                    "price": amount(r.get("price")), "time": r.get("updateTime")} for r in recent("orders")],
        "trades": [trade_row(r) for r in recent("trades")],
    }


def request_statement(store, payload, now):
    selected(store.read(ACCOUNT)[1], payload, now)
    if payload.end > now.astimezone(IST).date() or not 0 <= (payload.end - payload.start).days <= 30:
        raise ValueError("Choose up to 31 calendar days ending today or earlier.")
    rev, previous = store.read(STATEMENTS)
    if previous and previous.get("state") == "queued" and datetime.fromisoformat(previous["until"]) > now:
        raise ValueError("A Dhan statement is already being fetched.")
    request = {**payload.model_dump(mode="json"), "state": "queued", "at": utcstamp(now),
               "until": utcstamp(now + timedelta(seconds=90))}
    if not store.commit(STATEMENTS, rev, request, []):
        raise ValueError("A more recent statement was requested.")
    return request


def statement_view(store, account_key, now):
    item = store.read(STATEMENTS)[1]
    if not account_key or not item or item.get("account_key") != account_key:
        return None
    if item["state"] == "queued" and now >= datetime.fromisoformat(item["until"]):
        return {**item, "state": "expired"}
    return item


async def collect_statement(store, account, account_key, now):
    rev, row = store.read(STATEMENTS)
    if (not row or row["state"] != "queued" or row["account_key"] != account_key
            or now >= datetime.fromisoformat(row["until"])):
        return
    try:
        request = StatementRequest.model_validate({k: row[k] for k in StatementRequest.model_fields})
        if not 0 <= (request.end - request.start).days <= 30 or request.end > now.astimezone(IST).date():
            raise ValueError("Invalid dates")
        trades, ledger = await account.statements(row["start"], row["end"], row["page"])
        charges = ("sebiTax", "stt", "brokerageCharges", "serviceTax", "exchangeTransactionCharges", "stampDuty")
        result = {**row, "state": "ready", "ledger_count": len(ledger), "trade_count": len(trades),
                  "trades": [{**trade_row(r), "charges": sum(amount(r.get(k)) or 0 for k in charges)
                              if any(r.get(k) is not None for k in charges) else None} for r in trades[:500]],
                  "ledger": [{"day": r.get("voucherdate"), "type": r.get("voucherdesc"),
                              "credit": amount(r.get("credit")), "debit": amount(r.get("debit")),
                              "balance": amount(r.get("runbal"))} for r in ledger[:500]]}
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError):
        result = {**row, "state": "unavailable"}
    store.commit(STATEMENTS, rev, result, [])
