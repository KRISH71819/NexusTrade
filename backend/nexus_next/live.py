"""Manual Dhan release controls and the dedicated account worker. Never run on the paper Space."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import os
from copy import deepcopy
from hashlib import sha256

import httpx

from . import ENGINE
from .broker import account_details, collect_statement, control_pending, process_control, stop_if_locked
from .calendar import load_session
from .data.dhan import DhanAccount, security_map
from .data.upstox import Upstox
from .data.phases import continuous_end
from .dhan_tokens import DhanSession, WindowsVault, credential_state
from .execution.costs import TARIFF, buy_cost
from .execution.paper import apply_fill
from .policy import ADAPTIVE, BASE, implementation
from .signals import adaptive
from .signals.regime import analyze
from .domain import IST, Quote, Session, Snapshot, paise, utcstamp
from .protection import assess
from .execution.dhan import DhanExecution, available_budget
from .journal import Event, new_book
from .portfolio import limit_price
from .risk import mark
from .settings import Settings
from .store import identity

TERMINAL = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED"}


def mode_state(store):
    rev, state = store.read("operator-mode")
    return rev, state or {"mode": "paper", "cap": 0, "epoch": 0}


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



MARKET = "adaptive-market"
MASTER = "https://images.dhan.co/api-data/api-scrip-master-detailed.csv"


def readiness(store, now):
    return release_readiness(None, store.read("live-account")[1], now)


def release_readiness(paper, heartbeat, now):
    """The owner chooses when to take real risk. Paper validation is independent."""
    if not heartbeat:
        return False, "Connect the Dhan worker from your registered IP to verify the account."
    try:
        fresh = 0 <= (now - datetime.fromisoformat(heartbeat["at"])).total_seconds() <= 45
    except (KeyError, TypeError, ValueError):
        fresh = False
    if not fresh:
        return False, "Dhan connection expired. Reconnect the registered host."
    if heartbeat.get("authorization", {}).get("state") in {"expired", "sign_in"}:
        return False, "Dhan Web sign-in required. Reconnect privately on the registered host."
    if not heartbeat.get("ready"):
        return False, heartbeat.get("reason") or "Waiting for Dhan reconciliation."
    if (heartbeat.get("policy") != ADAPTIVE or heartbeat.get("build") != implementation()
            or not heartbeat.get("account_key")):
        return False, "Update the registered Dhan host to the same strategy version."
    if (heartbeat.get("controls") or {}).get("kill") != "inactive":
        return False, "Dhan must confirm the kill switch is inactive before Live trading."
    if heartbeat.get("unresolved") or heartbeat.get("open_orders"):
        return False, "Reconcile outstanding broker orders first."
    if heartbeat.get("cash", 0) <= 0 and not heartbeat.get("managed_value"):
        return False, "No available Dhan cash."
    if heartbeat.get("positions") and not heartbeat.get("locked_cap"):
        return False, "Reconcile the prior capital limit for open Dhan shares."
    return True, "Account verified. Live activation requires your cash limit and confirmation."


def switch(store, requested, now, cap=0, confirmed=False, *, account_key=None, restart=False):
    rev, current = mode_state(store)
    if requested not in {"live", "paper"}:
        raise ValueError("Unknown mode")
    if requested == "paper" and current["mode"] == "paper" and current.get("command"):
        return current
    state = {"mode": requested, "cap": 0, "epoch": current["epoch"] + 1}
    if requested == "live":
        account = store.read("live-account")[1]
        ready, reason = release_readiness(None, account, now)
        if not ready:
            raise ValueError(reason)
        if control_pending(current, account, now):
            raise ValueError("Wait for the Dhan worker to verify the broker change.")
        if current["mode"] == "live":
            raise ValueError("Return to Paper before changing a Live authorization.")
        if account_key != account["account_key"]:
            raise ValueError("The selected Dhan account changed. Review the current connection.")
        locked = account.get("locked_cap")
        if locked and cap != locked:
            raise ValueError("Retain the prior capital limit until managed holdings are flat.")
        if (confirmed is not True or type(cap) is not int or cap <= 0
                or (not locked and cap > account["cash"])):
            raise ValueError("Confirm real orders and a positive limit within available Dhan funds.")
        needs_review = account.get("risk") == "reduce_only" and not locked
        if needs_review and restart is not True:
            raise ValueError("Review the emergency stop before starting a new risk period.")
        state.update(cap=cap, account_key=account_key, policy=ADAPTIVE,
                     build=account["build"], activated_at=utcstamp(now), restart=needs_review)
    if not store.commit("operator-mode", rev, state, [Event.make("mode", now, **state)]):
        raise ValueError("Mode changed concurrently. Refresh account state.")
    return state


def publish(store, session, snapshot, data, now, quotes=None):
    """Publish observed inputs only. The registered host constructs its own orders."""
    if not snapshot or not data.get("cutoff") or not session.opens <= now < session.closes:
        return
    rev, prior = store.read(MARKET)
    if prior and datetime.fromisoformat(prior["at"]) >= now - timedelta(seconds=4):
        return
    payload = {"at": utcstamp(now), "session": session.model_dump(mode="json"),
               "snapshot": snapshot.id, "build": implementation(),
               "quotes": {k: q.model_dump(mode="json") for k, q in (quotes or {}).items()
                          if q.fresh(now) and session.opens <= q.at <= now and q.upper > q.lower > 0},
               "cutoff": utcstamp(data["cutoff"]), "rows": data["rows"],
               "index": data.get("index"), "index_at": utcstamp(data["index_at"]) if data.get("index_at") else None,
               "calendar": {k: utcstamp(v) if isinstance(v, datetime) else v
                            for k, v in (data.get("calendar") or {}).items()}}
    store.commit(MARKET, rev, payload, [])


class Feed:
    def __init__(self, store):
        self.store, self.snapshot = store, None
        self.prices, self.actions = {}, {}

    def read(self, now):
        from .signals.swing import SWING, evaluate

        records = self.store.read_many((MARKET, "swing-context"))
        frame = records[MARKET][1]
        if not frame or frame["build"] != implementation():
            return None, None, {}
        session = Session.model_validate(frame["session"])
        if session.day != now.astimezone(IST).date():
            return None, None, {}
        if not self.snapshot or frame["snapshot"] != self.snapshot.id:
            evidence = self.store.get("evidence/" + frame["snapshot"])
            if not evidence:
                return session, None, {}
            self.snapshot = Snapshot.model_validate(evidence["snapshot"])
            self.actions = evidence["actions"]
            self.prices = self.store.get("swing-prices/" + self.snapshot.id)
        if not 0 <= (now - datetime.fromisoformat(frame["at"])).total_seconds() <= 20:
            return session, self.snapshot, {}
        swing = evaluate(self.snapshot, self.prices, records["swing-context"][1] or {}, now, SWING)
        data = {"cutoff": datetime.fromisoformat(frame["cutoff"]), "rows": frame["rows"],
                "quotes": {k: Quote.model_validate(q) for k, q in frame.get("quotes", {}).items()},
                "index": frame.get("index"), "swing": swing, "calendar": frame["calendar"],
                "index_at": datetime.fromisoformat(frame["index_at"]) if frame.get("index_at") else None}
        return session, self.snapshot, data


class LivePilot:
    """Only a dedicated, owner-operated host may submit. No monthly allocation path."""

    def __init__(self, store, account, release, clock=None, *, owner_feed=None, auth=None):
        self.store, self.account, self.release = store, account, release
        self.execution = DhanExecution(account, store)
        self.owner_feed = owner_feed
        self.auth = auth or DhanSession(account)
        self.ip_status, self.next_ip_check = "unknown", None
        self.owner = identity()
        self.clock = clock or (lambda: datetime.now(IST))
        self.account_key = sha256(("Dhan/" + str(account.client_id)).encode()).hexdigest()[:24]
        self.auth.restore_renewal(self.store.read("live-account")[1], self.account_key, self.clock())

    def save(self, name, payload, now, event):
        rev, _ = self.store.read(name)
        if not self.store.commit(name, rev, payload, []):
            raise RuntimeError("Concurrent Dhan worker state change")

    async def reconcile_intents(self, ledger, account, now, events, armed):
        book = ledger.get("book")
        for ref, order in list(ledger["pending"].items()):
            path = "dhan-intent/" + ref
            rev, saved = self.store.read(path)
            if not saved:
                # The dispatch journal is committed before the request. No dispatch means
                # a stopped worker never attempted to place this order.
                if now >= datetime.fromisoformat(order["expires"]):
                    del ledger["pending"][ref]
                continue
            ack = await self.execution.recover(path, rev, saved, now, reconciled=account)
            await self.execution.cancel_expired(ack, now, disarmed=not armed and order["side"] == "BUY")
            for trade_id, fill in ack.get("fills", {}).items():
                if trade_id in order.get("seen", []):
                    continue
                if (str(fill.get("securityId")) != str(order["security_id"])
                        or fill.get("transactionType") != order["side"]
                        or fill.get("productType") != "CNC" or fill.get("exchangeSegment") != "NSE_EQ"):
                    raise ValueError("Mismatched Dhan trade")
                qty, price = int(fill["tradedQuantity"]), paise(float(fill["tradedPrice"]))
                if ((order["side"] == "BUY" and price > order["limit"])
                        or (order["side"] == "SELL" and price < order["limit"])):
                    raise ValueError("Broker price outside limit")
                charges, tariff, origin, pnl = apply_fill(book, order, price, qty, order["day"], price)
                if order["side"] == "BUY":
                    # Pin the broker identity at execution, before any master refresh.
                    position = book["positions"][order["key"]]
                    actual = str(fill["securityId"])
                    if position.setdefault("security_id", actual) != actual:
                        raise ValueError("Dhan security changed during a partial fill")
                order.setdefault("seen", []).append(trade_id)
                events.append(Event.make("broker_fill", now, key=order["key"], ref=ref, trade=trade_id,
                                         side=order["side"], price=price, qty=qty, estimated_fees=charges,
                                         tariff=tariff, origin=origin, realized_paise=pnl))
            matched = order["qty"] - order["remaining"]
            expected = order["qty"] if ack["status"] == "TRADED" else ack.get("filled_quantity")
            if ack["status"] == "REJECTED" and not matched:
                expected = 0
            if ack["status"] in TERMINAL and expected is not None and matched == expected:
                if ack["status"] == "REJECTED":
                    ledger["rejected"] = {"at": utcstamp(now), "key": order["key"],
                                          "side": order["side"], "epoch": order["epoch"]}
                del ledger["pending"][ref]

    def validate_positions(self, account, positions, mapping):
        unsettled = {}
        for item in account["positions"]:
            qty = int(item.get("netQty") or 0)
            if not qty:
                continue
            if item.get("productType") != "CNC" or item.get("exchangeSegment") != "NSE_EQ":
                return "Unmanaged positions need broker reconciliation"
            sid = str(item["securityId"])
            unsettled[sid] = unsettled.get(sid, 0) + qty
        held = {str(h["securityId"]): int(h.get("availableQty", 0)) for h in account["holdings"]
                if h.get("exchange", "NSE") in ("NSE", "ALL")}
        for key, pos in positions.items():
            sid = mapping.get(key)
            if not sid or sid != pos.get("security_id"):
                return "Verify the mapping of managed holdings"
            broker_qty = unsettled.pop(sid, 0)
            if not broker_qty and pos["opened_session"] != str(self.clock().astimezone(IST).date()):
                broker_qty = held.get(sid, 0)
            if broker_qty != pos["qty"]:
                return "Managed shares do not agree with Dhan"
        return "Unmanaged positions need broker reconciliation" if unsettled else None

    async def cycle(self, now, session, snapshot, mapping, *, data=None, prices=None, actions=None):
        if not self.store.lease("dhan-worker", self.owner, now.timestamp(), 45):
            return
        if self.release["account_id"] != self.account.client_id or self.release["engine"] != ENGINE:
            raise ValueError("Release account or engine mismatch")
        await self.auth.maintain(now)
        before_read = self.clock()
        if not self.next_ip_check or before_read >= self.next_ip_check:
            account, controls, self.ip_status = await asyncio.gather(
                self.account.reconcile(), self.account.controls(), self.account.registration())
            self.next_ip_check = before_read + timedelta(minutes=30 if self.ip_status == "registered" else 5)
        else:
            account, controls = await asyncio.gather(self.account.reconcile(), self.account.controls())
        now = self.clock()
        if not self.store.lease("dhan-worker", self.owner, now.timestamp(), 45):
            return
        rev, ledger = self.store.read("live-ledger")
        if ledger and ledger.get("account_key") != self.account_key:
            raise ValueError("Reconcile previous Dhan ledger before changing accounts")
        ledger = ledger or {"account_key": self.account_key, "pending": {}, "epoch": 0}
        stop_if_locked(self.store, {"account_key": self.account_key, "controls": controls}, now)
        _, control = mode_state(self.store)
        armed = bool(control["mode"] == "live" and control.get("account_key") == self.account_key
                     and control.get("build") == implementation() and control.get("policy") == ADAPTIVE
                     and controls["kill"] != "active")
        pause_buys = bool(control.get("buys_paused") or controls["kill"] != "inactive")
        events = []
        await self.reconcile_intents(ledger, account, now, events, armed and not pause_buys)
        cash = paise(account["cash"])
        book = ledger.get("book") or {}
        positions = book.get("positions", {})
        if book and not positions:
            mark(book, {}, now)
        open_orders = [o for o in account["orders"] if o.get("orderStatus") not in TERMINAL]
        reason = self.validate_positions(account, positions, mapping)
        if ledger["pending"] or open_orders:
            reason = "Reconcile outstanding broker orders before submitting new ones"
        rejected = ledger.get("rejected", {})
        blocked = armed and rejected.get("epoch") == control["epoch"]
        if not mapping:
            reason = "Dhan security master unavailable"
        if control["mode"] == "live" and not armed:
            reason = "Live authorization has changed. Return to Paper and review this build and account."
        in_session = bool(session and session.day == now.astimezone(IST).date()
                          and session.opens <= now < continuous_end(session, ""))
        marked = sum(p["qty"] * p["mark"] for p in positions.values())
        view = {
            "at": now.isoformat(), "ready": not reason and not blocked, "reason": reason or (
                "Dhan rejected an order. Check positions and resolve it at Dhan before rearming." if blocked else ""),
            "cash": cash, "managed_value": marked, "positions": deepcopy(positions),
            "locked_cap": ledger.get("cap") if positions else None,
            "open_orders": len(open_orders), "unresolved": len(ledger["pending"]),
            "open_positions": sum(int(p["netQty"]) != 0 for p in account["positions"]),
            "controls": controls, "authorization": self.auth.status(now), "ip_status": self.ip_status,
            "details": account_details(account),
            "account_suffix": self.account.client_id[-4:], "account_key": self.account_key,
            "build": implementation(), "policy": ADAPTIVE, "market_open": in_session,
            "risk": book.get("risk", "normal"),
            "quote_source": "Upstox" if self.owner_feed else "Dhan",
            "feed_current": bool(data and data.get("cutoff") and snapshot and
                                 (not self.owner_feed or any(q.fresh(now) for q in data.get("quotes", {}).values()))),
            "last_scan": book.get("breakout_scan"), "scan_status": book.get("breakout_status"),
            "risk_summary": book.get("risk_summary"),
        }
        await process_control(self.store, self.account, view, self.clock, self.owner, before_read)
        now = self.clock()
        view["at"] = now.isoformat()
        if view["controls"]["kill"] != "inactive":
            view.update(ready=False, reason=("Dhan kill switch active. Live trading is disarmed."
                        if view["controls"]["kill"] == "active" else
                        "Kill switch status unavailable. New broker entries are blocked."))
        if not self.store.lease("dhan-worker", self.owner, now.timestamp(), 45):
            return
        self.save("live-account", view, now, "reconcile")
        if not self.store.commit("live-ledger", rev, ledger, events):
            raise RuntimeError("Dhan reconciliation changed")
        rev += 1
        if reason or not armed or not in_session or mode_state(self.store)[1] != control:
            return True
        if ledger["epoch"] != control["epoch"]:
            if positions and (control["cap"] != ledger.get("cap") or not book):
                raise ValueError("Keep the prior capital limit until managed shares are reconciled")
            if not positions and (not book or ledger.get("cap") != control["cap"] or control.get("restart")):
                book = new_book(control["cap"], "monthly")
                book.update(cadence="signals", strategy=ADAPTIVE, adaptive=True, tariff=TARIFF)
                ledger["book"] = book
            ledger.update(epoch=control["epoch"], cap=control["cap"])
        if book.get("last_session") != str(session.day):
            if book["last_session"] and not positions:
                book["closing_peak"] = max(book.get("closing_peak", book["initial"]), book["equity"])
            book.update(prior_equity=book["equity"], last_session=str(session.day), prior_breakouts={},
                        breakout_attempts={}, entered={}, breakout_valid_scans=0, daily_turnover=0)
            if book["risk"] == "daily_halt":
                book["risk"] = "normal"
        data = data or {}
        inputs_ok = bool(snapshot and snapshot.source in {"Upstox", "Dhan"}
                         and not snapshot.issues(session, now, set(positions)) and data.get("cutoff"))
        keys = set(positions)
        if inputs_ok:
            keys.update(c.member.key for c in snapshot.rows if c.member.key in mapping)
        if not keys:
            return True
        if self.owner_feed:
            # Same operator and same private data as the paper worker. Direct
            # Upstox refresh is limited to existing holdings during a feed gap.
            quotes = {k: q for k, q in (data.get("quotes") or {}).items()
                      if k in keys and q.fresh(now)}
            missing = set(positions).difference(quotes)
            if missing:
                try:
                    quotes.update(await self.owner_feed.quotes(missing))
                except (httpx.HTTPError, ValueError, RuntimeError):
                    pass
        else:
            raw = await self.account.quotes([mapping[k] for k in sorted(keys)])
            quotes = dhan_quotes(raw, mapping)
        now = self.clock()
        quotes = {k: q for k, q in quotes.items() if k in keys and session.opens <= q.at <= now
                  and q.fresh(now) and q.upper > q.lower > 0}
        fresh = mark(book, quotes, now)
        market, strengths = analyze(snapshot, prices, data, now, BASE["exposure"], actions)
        book["entries_authorized"] = bool(inputs_ok and fresh and market["valid"] and not blocked and not pause_buys)
        events = []
        if not book["entries_authorized"] and not data and positions:
            for pos in positions.values():
                pos["exit_due"] = "Live market inputs unavailable"
        adaptive.protect(book, data, quotes, prices, market, strengths, session, now,
                         events, BASE, True, fresh)
        if book["entries_authorized"] and not book["orders"]:
            # Never trade a security in which the owner already has unrelated shares.
            unrelated = {str(h["securityId"]) for h in account["holdings"] if int(h.get("totalQty", 0))}
            allowed = {k: q for k, q in quotes.items() if mapping[k] not in unrelated}
            adaptive.scan(book, data, snapshot, prices, allowed, session, now, events, [],
                          BASE, market, strengths, monitor_only=False)
        budget = min(book["cash"], available_budget(cash, control["cap"], marked, fee_buffer=max(1, cash // 1000)))
        planned = []
        for key, order in list(book["orders"].items()):
            q = quotes.get(key)
            if (not q or not q.fresh(now) or not q.lower or not q.upper
                    or not session.opens <= q.at <= now < continuous_end(session, key)
                    or (blocked and key == rejected["key"] and rejected.get("side") == "SELL")):
                continue
            if order["side"] == "BUY":
                if pause_buys or not book["entries_authorized"]:
                    continue
                cost = buy_cost(order["limit"], order["qty"], tariff=TARIFF)
                if cost > budget or order["qty"] > q.ask_size // 4:
                    continue
                budget -= cost
            else:
                order["qty"] = order["remaining"] = min(order["qty"], q.bid_size // 4)
                if not order["qty"]:
                    continue
                order["limit"] = max(paise(q.lower), limit_price(q, order["tick"] / 100, True))
            if not paise(q.lower) <= order["limit"] <= paise(q.upper):
                continue
            order.update(security_id=mapping[key], day=str(session.day), epoch=control["epoch"],
                         expires=utcstamp(min(datetime.fromisoformat(order["expires"]), now + timedelta(seconds=15))))
            ref = sha256(order["id"].encode()).hexdigest()[:24]
            ledger["pending"][ref] = order
            planned.append(order)
        book["risk_summary"] = assess(book, prices, market, quotes, reductions=False)
        book["orders"] = {}
        events = [e for e in events if e.kind != "order"]
        if not fresh or (not quotes and positions):
            self.save("live-account", {**view, "ready": False,
                                        "reason": "Missing fresh broker marks. Check exits at Dhan."},
                      now, "stale")
        if not self.store.commit("live-ledger", rev, ledger, events):
            return
        for intent in planned:
            actual = self.clock()
            if (mode_state(self.store)[1] != control
                    or not session.opens <= actual < continuous_end(session, intent["key"])
                    or not self.store.lease("dhan-worker", self.owner, actual.timestamp(), 45)
                    or not quotes[intent["key"]].fresh(actual)):
                break
            await self.execution.submit(intent, actual, armed=True, session=session)
            await asyncio.sleep(0.15)
        return True


def environment():
    from dotenv import dotenv_values
    from pathlib import Path

    return {**dotenv_values(Path(__file__).resolve().parents[1] / ".env"), **os.environ}


def local_status(*, automatic=False, vault=None):
    env = environment()
    settings = Settings.load()
    saved = vault.load() if vault else None
    return {
        "execution": "offline check only",
        "build": implementation()[:12],
        "registered_host_declared": bool(not settings.hosted and env.get("NEXUS_DHAN_ROUTE") == "registered"),
        "shared_journal_configured": bool(settings.mongo),
        "client_id_configured": bool(env.get("DHAN_CLIENT_ID")),
        "broker_token": credential_state(saved or env.get("DHAN_ACCESS_TOKEN")),
        "automatic_renewal": bool(automatic or vault),
        "saved_in_windows": bool(saved),
        "quotes": env.get("NEXUS_LIVE_QUOTES", "upstox"),
        "analytics_token": credential_state(settings.upstox),
        "paper_sessions_required_for_live": 0,
    }


async def load_ids(http):
    response = await http.get(MASTER, follow_redirects=True, timeout=45)
    response.raise_for_status()
    ids = await asyncio.to_thread(security_map, response.text)
    if not ids or len(set(ids.values())) != len(ids):
        raise ValueError("Unverified instrument mapping")
    return {"NSE_EQ|" + isin: sid for isin, sid in ids.items()}


async def run(*, registered=False, prompt=False, automatic=False, vault=None):
    env = environment()
    cfg = Settings.load()
    if cfg.hosted or not (registered or env.get("NEXUS_DHAN_ROUTE") == "registered"):
        raise SystemExit("Run on the registered Dhan host with NEXUS_DHAN_ROUTE=registered")
    if not cfg.mongo or not env.get("DHAN_CLIENT_ID"):
        raise SystemExit("Provide the shared journal and Dhan client ID privately on this host")
    token = (vault.load() if vault else None) or env.get("DHAN_ACCESS_TOKEN")
    if prompt or (vault and credential_state(token) in {"expired", "missing"}):
        import getpass
        import sys
        if not sys.stdin.isatty():
            raise SystemExit("Use an interactive terminal for private token entry")
        token = getpass.getpass("Fresh Dhan Web token (hidden) ").strip()
    if not token or credential_state(token) == "expired":
        raise SystemExit("Start with a fresh Dhan Web token using --prompt-token.")
    source = env.get("NEXUS_LIVE_QUOTES", "upstox").lower()
    if source not in {"upstox", "dhan"} or (source == "upstox" and not cfg.upstox):
        raise SystemExit("Provide the private Upstox analytics token or select subscribed Dhan quotes.")
    store = cfg.open_store()
    feed = Feed(store)
    try:
        async with httpx.AsyncClient(timeout=12) as http:
            account = DhanAccount(http, env["DHAN_CLIENT_ID"], token)
            upstream = Upstox(cfg.upstox, http) if source == "upstox" else None
            auth = DhanSession(account, automatic=automatic, vault=vault)
            worker = LivePilot(store, account, {"account_id": account.client_id, "engine": ENGINE},
                               owner_feed=upstream, auth=auth)
            security_ids, master_day = {}, None
            checked_day = hours = master_task = statement_task = None
            retry_master = datetime.now(IST)
            try:
                while True:
                    now = datetime.now(IST)
                    try:
                        # The master and statements may be slow. Neither should hold
                        # up a kill switch request or Dhan Web token renewal.
                        if master_day != now.date() and not master_task and now >= retry_master:
                            security_ids = {}
                            master_task = asyncio.create_task(load_ids(http))
                        if master_task and master_task.done():
                            try:
                                security_ids = master_task.result()
                                master_day = now.date()
                            except (ValueError, httpx.HTTPError, KeyError, TypeError):
                                retry_master = now + timedelta(minutes=5)
                            finally:
                                master_task = None
                        try:
                            session, snapshot, data = feed.read(now)
                            if not session and upstream and mode_state(store)[1]["mode"] == "live":
                                if checked_day != now.date():
                                    hours = await load_session(now.date(), upstream, store)
                                    checked_day = now.date()
                                session = hours
                        except (ValueError, KeyError, TypeError, httpx.HTTPError, RuntimeError):
                            session, snapshot, data = None, None, {}
                        verified = await worker.cycle(now, session, snapshot, security_ids, data=data,
                                                      prices=feed.prices, actions=feed.actions)
                        if verified and (not statement_task or statement_task.done()):
                            if statement_task:
                                statement_task.result()
                            statement_task = asyncio.create_task(collect_statement(store, account, worker.account_key,
                                                                                  datetime.now(IST)))
                    except (httpx.HTTPError, ValueError, KeyError, RuntimeError, TypeError, ArithmeticError) as exc:
                        now = datetime.now(IST)
                        auth.broker_error(exc)
                        if store.lease("dhan-worker", worker.owner, now.timestamp(), 45):
                            worker.save("live-account", {"at": now.isoformat(), "ready": False,
                                        "authorization": auth.status(now),
                                        "reason": "Dhan reconciliation unavailable · " + type(exc).__name__},
                                        now, "blocked")
                    await asyncio.sleep(3 if mode_state(store)[1]["mode"] == "live" else 15)
            finally:
                pending = [t for t in (statement_task, master_task) if t]
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
    finally:
        store.close()


def main():
    import argparse
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Inspect local configuration without network access")
    parser.add_argument("--registered-ip", action="store_true",
                        help="I have registered this host's static public IP with Dhan")
    parser.add_argument("--prompt-token", action="store_true", help="Read a Dhan Web token in a hidden prompt")
    parser.add_argument("--auto-renew", action="store_true",
                        help="Renew an active Dhan Web token in memory before expiry")
    parser.add_argument("--remember-token", action="store_true",
                        help="Renew automatically and remember the token in Windows Credential Manager")
    parser.add_argument("--forget-token", action="store_true",
                        help="Remove the local Windows credential and exit")
    args = parser.parse_args()
    vault = None
    if args.remember_token or args.forget_token:
        client_id = environment().get("DHAN_CLIENT_ID")
        if not client_id or Settings.load().hosted:
            raise SystemExit("Configure DHAN_CLIENT_ID on the private Windows broker host")
        try:
            vault = WindowsVault(client_id)
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if args.forget_token:
        vault.forget()
        print("Local Dhan credential removed. Broker sessions are unchanged.")
        return
    if args.check:
        print(json.dumps(local_status(automatic=args.auto_renew, vault=vault), indent=2))
        return
    print("The owner worker follows the saved mode and limit on the private dashboard.")
    if args.auto_renew or vault:
        print("Renewal replaces the active Dhan Web token. Keep this worker running.")
    asyncio.run(run(registered=args.registered_ip, prompt=args.prompt_token,
                    automatic=args.auto_renew, vault=vault))


if __name__ == "__main__":
    main()
