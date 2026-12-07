"""Manual Dhan release controls and the dedicated account worker. Never run on the paper Space."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os
from pathlib import Path

import httpx

from . import ENGINE
from .data.dhan import DhanAccount
from .domain import IST, Quote, Session, Snapshot, paise
from .execution.dhan import DhanExecution, available_budget
from .journal import Event, new_book
from .portfolio import propose, reductions
from .risk import mark
from .settings import Settings
from .store import identity

TERMINAL = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}


def mode_state(store):
    rev, state = store.read("operator-mode")
    return rev, state or {"mode": "paper", "cap": 0, "epoch": 0}


def readiness(store, now):
    _, paper = store.read("paper")
    _, heartbeat = store.read("live-account")
    return release_readiness(paper, heartbeat, now)


def release_readiness(paper, heartbeat, now):
    if not paper or paper["valid_sessions"] < 60 or paper.get("forward_reviews", 0) < 3:
        return (
            False,
            "Forward paper review requires 60 observed sessions and three portfolio reviews.",
        )
    if (
        not heartbeat
        or not 0
        <= (now - datetime.fromisoformat(heartbeat["at"])).total_seconds()
        <= 45
    ):
        return (
            False,
            "Waiting for a fresh account reconciliation on the registered Dhan host.",
        )
    if not heartbeat["ready"]:
        return False, heartbeat["reason"]
    return True, "Dhan account and release evidence are ready for operator activation."


def switch(store, requested, now, cap=0, confirmed=False):
    rev, state = mode_state(store)
    if requested == "live":
        ready, reason = readiness(store, now)
        if not ready:
            raise ValueError(reason)
        if not confirmed or cap < 0:
            raise ValueError("Confirm the real Dhan account and cash cap")
    if requested not in {"live", "paper"}:
        raise ValueError("Unknown mode")
    state = {
        "mode": requested,
        "cap": cap if requested == "live" else 0,
        "epoch": state["epoch"] + 1,
    }
    if not store.commit(
        "operator-mode", rev, state, [Event.make("mode", now, **state)]
    ):
        raise ValueError("Mode changed concurrently. Refresh account state.")
    return state


def dhan_quotes(raw, mapping):
    result = {}
    for key, sid in mapping.items():
        row = raw.get(str(sid))
        if not row:
            continue
        try:
            at = datetime.fromisoformat(row["last_trade_time"])
            if at.tzinfo is None:
                at = at.replace(tzinfo=IST)
            bid, ask = row["depth"]["buy"][0], row["depth"]["sell"][0]
            result[key] = Quote(
                at=at,
                last=row["last_price"],
                bid=bid["price"],
                ask=ask["price"],
                bid_size=bid["quantity"],
                ask_size=ask["quantity"],
                lower=row.get("lower_circuit_limit") or 0,
                upper=row.get("upper_circuit_limit") or 0,
            )
        except (ValueError, IndexError, KeyError, TypeError):
            continue
    return result


class LivePilot:
    def __init__(self, store, account, release, clock=None):
        self.store, self.account, self.release = store, account, release
        self.execution = DhanExecution(account, store)
        self.owner = identity()
        self.clock = clock or (lambda: datetime.now(IST))

    def save(self, name, payload, now, event):
        rev, _ = self.store.read(name)
        if not self.store.commit(
            name,
            rev,
            payload,
            [Event.make(event, now, status=payload.get("status", event))],
        ):
            raise RuntimeError("Concurrent Dhan worker state change")

    async def cycle(self, now, session, snapshot, mapping):
        if not self.store.lease("dhan-worker", self.owner, now.timestamp(), 45):
            return
        if (
            self.release["account_id"] != self.account.client_id
            or self.release["engine"] != ENGINE
        ):
            raise ValueError("Release account or engine mismatch")
        account = await self.account.reconcile()
        rev, ledger = self.store.read("live-ledger")
        ledger = ledger or {
            "intents": {},
            "reviews": [],
            "peak": 0,
            "prior_equity": 0,
            "day": "",
            "risk": "normal",
            "opening": {},
            "initialized": False,
        }
        # Existing positions belong to the operator until explicitly imported.
        pending = []
        active_orders = [
            o for o in account["orders"] if o.get("orderStatus") not in TERMINAL
        ]
        held = {
            str(h["securityId"]): h
            for h in account["holdings"]
            if h.get("exchange", "NSE") in ("NSE", "ALL")
        }
        if not ledger["initialized"]:
            ledger["opening"] = {
                str(k): int(v)
                for k, v in self.release.get("managed_opening", {}).items()
            }
            if any(
                v < 0 or v > int(held.get(k, {}).get("totalQty", 0))
                for k, v in ledger["opening"].items()
            ):
                raise ValueError("Managed opening exceeds broker shares")
            ledger["initialized"] = True
        managed = dict(ledger["opening"])
        for intent in ledger["intents"].values():
            if not intent.get("terminal"):
                from hashlib import sha256

                ref = sha256(intent["id"].encode()).hexdigest()[:24]
                key = "dhan-intent/" + ref
                version, existing = self.store.read(key)
                if existing:
                    ack = await self.execution.recover(key, version, existing, now)
                    await self.execution.cancel_expired(ack, now)
                    intent["fills"] = ack.get("fills", {})
                    observed_qty = sum(
                        int(t["tradedQuantity"]) for t in intent["fills"].values()
                    )
                    expected_fills = ack.get("filled_quantity")
                    intent["terminal"] = ack["status"] in TERMINAL and (
                        observed_qty == intent["qty"]
                        if ack["status"] == "TRADED"
                        else expected_fills is not None
                        and observed_qty == expected_fills
                    )
                    if not intent["terminal"]:
                        pending.append(ref)
                elif now >= datetime.fromisoformat(intent["expires"]):
                    intent["terminal"] = True
                    intent["status"] = "expired_before_dispatch"
                else:
                    pending.append(ref)
            for t in intent.get("fills", {}).values():
                sid = intent["security_id"]
                managed[sid] = managed.get(sid, 0) + int(t["tradedQuantity"]) * (
                    1 if intent["side"] == "BUY" else -1
                )
        cash = paise(account["cash"])
        _, control = mode_state(self.store)
        reason = ""
        reverse = {str(v): k for k, v in mapping.items()}
        owned = {k: v for k, v in managed.items() if v}
        if pending or active_orders:
            reason = "Reconcile outstanding orders before new submissions"
        if any(
            v < 0 or k not in reverse or v > int(held.get(k, {}).get("availableQty", 0))
            for k, v in owned.items()
        ):
            reason = "Managed quantity differs from available Dhan delivery holdings"
        if any(int(p.get("netQty") or 0) for p in account["positions"]):
            reason = "Intraday or unsettled broker positions require reconciliation"
        if not snapshot or not session or not session.continuous(now):
            reason = (
                reason
                or "Waiting for validated live inputs during the exchange session"
            )
        if snapshot and session:
            issues = snapshot.issues(
                session, now, {reverse[k] for k in owned if k in reverse}
            )
            if issues or snapshot.source != "Dhan":
                reason = "Dhan snapshot incomplete or unverified"
        quotes, positions = {}, {}
        if not reason:
            rows = {r.member.key: r for r in snapshot.rows}
            keys = {r.member.key for r in snapshot.rows[:35]} | {
                reverse[k] for k in owned
            }
            if keys - mapping.keys():
                reason = "Incomplete Dhan security mapping"
            else:
                quotes = dhan_quotes(
                    await self.account.quotes([mapping[k] for k in keys]), mapping
                )
                if any(k not in quotes or not quotes[k].fresh(now) for k in keys):
                    reason = "Waiting for fresh Dhan depth"
                else:
                    for sid, qty in owned.items():
                        key = reverse[sid]
                        m = rows[key].member
                        positions[key] = {
                            "symbol": m.symbol,
                            "sector": m.sector,
                            "qty": qty,
                            "tick": paise(m.tick),
                            "mark": paise(quotes[key].last),
                            "cost": paise(
                                float(held[sid].get("avgCostPrice", 0)) * qty
                            ),
                        }
        marked = sum(p["qty"] * p["mark"] for p in positions.values())
        account_view = {
            "at": now.isoformat(),
            "ready": not reason,
            "reason": reason,
            "cash": cash,
            "managed_value": marked if not reason else None,
            "positions": positions,
            "open_orders": len(active_orders),
            "unresolved": len(pending),
            "account_suffix": self.account.client_id[-4:],
        }
        self.save("live-account", account_view, now, "reconcile")
        if reason or control["mode"] != "live":
            if not self.store.commit("live-ledger", rev, ledger, []):
                raise RuntimeError("Live ledger changed")
            return
        budget = available_budget(
            cash, control["cap"], marked, fee_buffer=max(1, cash // 1000)
        )
        equity = budget + marked
        if not equity:
            return
        book = new_book(equity, "monthly")
        if str(session.day) != ledger["day"]:
            ledger.update(
                prior_equity=ledger.get("last_equity", equity), day=str(session.day)
            )
            if ledger["risk"] == "daily_halt":
                ledger["risk"] = "normal"
        book.update(
            positions=positions,
            cash=budget,
            equity=equity,
            formed=bool(ledger["reviews"]),
            peak=max(ledger["peak"], equity),
            prior_equity=ledger["prior_equity"],
            risk=ledger["risk"],
        )
        mark(book, quotes, now)
        ledger.update(peak=book["peak"], risk=book["risk"], last_equity=book["equity"])
        period = str(session.day)[:7]
        eligible = (
            not ledger["reviews"]
            or session.month_first
            and period not in ledger["reviews"]
        )
        if session.window(now) and eligible and book["risk"] == "normal":
            valid, _ = propose(book, snapshot, quotes, session, now, [])
            if valid:
                ledger["reviews"].append(period)
        reductions(book, quotes, session, now, [])
        intents = list(book["orders"].values())
        for order in intents:
            order["security_id"] = mapping[order["key"]]
            ledger["intents"][order["id"]] = order
        if not self.store.commit(
            "live-ledger", rev, ledger, [Event.make("planned", now, count=len(intents))]
        ):
            return
        for intent in intents:
            actual = self.clock()
            if mode_state(self.store)[1] != control or not self.store.lease(
                "dhan-worker", self.owner, actual.timestamp(), 45
            ):
                break
            if not quotes[intent["key"]].fresh(actual):
                break
            await self.execution.submit(intent, actual, armed=True, session=session)


async def run():
    if os.getenv("SPACE_ID") or os.getenv("NEXUS_DHAN_ROUTE") != "registered":
        raise SystemExit("Dedicated Dhan-registered host required")
    release = json.loads(
        Path(os.environ["NEXUS_LIVE_RELEASE"]).read_text(encoding="utf-8")
    )
    if not all(
        release.get(k)
        for k in (
            "operator_review",
            "net_excess_verified",
            "routing_verified",
            "data_parity_verified",
            "drawdown_verified",
        )
    ):
        raise SystemExit("Live release evidence incomplete")
    cfg = Settings.load()
    if not cfg.mongo:
        raise SystemExit("Shared protected NEXUS_MONGO_URI required")
    store = cfg.open_store()
    source = Path(os.environ["NEXUS_DHAN_INPUT_DIR"])
    async with httpx.AsyncClient(timeout=10) as http:
        account = DhanAccount(
            http, os.environ["DHAN_CLIENT_ID"], os.environ["DHAN_ACCESS_TOKEN"]
        )
        worker = LivePilot(store, account, release)
        while True:
            now = datetime.now(IST)
            path = source / (str(now.date()) + ".json")
            try:
                packet = (
                    json.loads(path.read_text(encoding="utf-8"))
                    if path.is_file()
                    else {}
                )
                await worker.cycle(
                    now,
                    Session.model_validate(packet["session"]) if packet else None,
                    Snapshot.model_validate(packet["snapshot"]) if packet else None,
                    packet.get("mapping", {}),
                )
            except (httpx.HTTPError, ValueError, KeyError, RuntimeError) as exc:
                worker.save(
                    "live-account",
                    {
                        "at": now.isoformat(),
                        "ready": False,
                        "reason": type(exc).__name__,
                    },
                    now,
                    "blocked",
                )
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(run())
