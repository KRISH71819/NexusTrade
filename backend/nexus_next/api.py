from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from hmac import compare_digest
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from . import ENGINE
from .broker import (BrokerAction, EntryPause, StatementRequest, control_panel, pause_entries,
                     queue_control, request_statement, statement_view)
from .data.market_view import DATA_ERRORS, MarketView
from .domain import IST
from .live import mode_state, release_readiness, switch
from .research.evaluate import metrics
from .execution.closing import REGISTER, attribution, audit_view, overlay
from .policy import (ADAPTIVE, APPROVAL, COVERAGE, FORWARD, HISTORICAL, PAPER_ONLY, PAPER_RELEASE, approve,
                     eligible, implementation, permission, schedule_paper)
from .protection import assess
from .research.providers import attempt_key
from .risk import allocation_limits, scale
from .runtime import Runtime
from .settings import Settings
from .worker import BOOKS

PaperBook = Literal["paper", "weekly", "swing", "swing-technical", "momentum-reference", "previous-paper"]


class Mode(BaseModel):
    mode: Literal["paper", "live"]
    cap_inr: int = Field(default=0, ge=0, le=1_000_000_000, strict=True)
    confirm_real_orders: bool = Field(default=False, strict=True)
    restart_risk: bool = Field(default=False, strict=True)
    account_key: str | None = None


class Control(BaseModel):
    state: Literal["normal", "reduce_only", "stopped"]


class PaperStart(BaseModel, extra="forbid"):
    build: str = Field(pattern=r"^[0-9a-f]{64}$")
    start_day: date


class StrategyApproval(BaseModel):
    candidate_id: str = Field(pattern=r"^[0-9a-f]{20}$")
    reason: str = Field(min_length=1, max_length=500)


class Filing(BaseModel):
    page: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=16000)
    cleared_for_processing: bool


def paper_start_status(books, capital):
    selection = books[APPROVAL][1]
    if not selection or selection.get("kind") != PAPER_ONLY:
        return None
    state = books["paper"][1] or {}
    started = state.get("breakout_approval") == selection["id"]
    forward = books[FORWARD][1] or {}
    failed = forward.get("id") == selection["id"] and forward.get("complete") and not forward.get("passed")
    if not permission(books, capital) or state.get("initial") != capital or failed:
        status = "review"
    elif state.get("control") != "normal" or state.get("risk") != "normal":
        status = "paused"
    elif not started:
        status = "scheduled"
    elif not state.get("entries_authorized"):
        status = "waiting"
    else:
        status = "active"
    return {"status": status, "start_day": selection["start_day"],
            "started": state.get("breakout_started") if started else None,
            "session_requirement": 0, "id": selection["id"]}


def create_app(settings=None, *, store=None, http=None):
    cfg = settings or Settings.load()

    @asynccontextmanager
    async def lifespan(app):
        rt = Runtime(cfg, store, http)
        app.state.runtime = rt
        app.state.market = MarketView(rt.provider)
        try:
            await asyncio.to_thread(rt.connect)
        except Exception as exc:
            rt.state["storage"] = "unavailable"
            rt.state["errors"]["storage"] = type(exc).__name__
        rt.start()
        try:
            yield
        finally:
            await rt.stop()

    app = FastAPI(title="NexusTrade", version=ENGINE, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.origins),
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def private(authorization: str = Header(default="")):
        if not cfg.token:
            raise HTTPException(503, "Configure NEXUS_OPERATOR_TOKEN on the backend")
        if not authorization.startswith("Bearer ") or not compare_digest(
            authorization[7:].encode(), cfg.token.encode()
        ):
            raise HTTPException(401, "Operator authorization required")
        rt = app.state.runtime
        if rt.state.get("storage") != "connected":
            raise HTTPException(503, "Private durable journal unavailable")
        return rt

    @app.get("/ping")
    def ping():
        return {"ok": True}

    @app.get("/ops/heartbeat")
    def heartbeat(x_nexus_monitor_token: str = Header(default="")):
        if not cfg.monitor_token or not compare_digest(
            x_nexus_monitor_token.encode(), cfg.monitor_token.encode()
        ):
            raise HTTPException(401, "Monitor authorization required")
        state = app.state.runtime.state
        fields = (
            "storage",
            "worker",
            "last_cycle",
            "last_frame",
            "last_rest",
            "holdings_feed",
            "snapshot",
            "session",
            "review_progress",
            "report_due",
            "report_progress",
        )
        return {field: state.get(field) for field in fields}

    @app.get("/api/health")
    def health(rt=Depends(private)):
        return {
            "engine": ENGINE,
            **rt.state,
            "trading_mode": mode_state(rt.store)[1]["mode"],
        }

    @app.get("/api/market/instruments")
    async def market_instruments(_=Depends(private)):
        return await app.state.market.directory()

    @app.get("/api/market/chart")
    async def market_chart(
        key: str = Query(min_length=1, max_length=64),
        interval: Literal["1D", "5m", "15m"] = "1D",
        rt=Depends(private),
    ):
        try:
            return await asyncio.wait_for(app.state.market.chart(key, interval, rt.session), 12)
        except (*DATA_ERRORS, TimeoutError) as exc:
            raise HTTPException(503, "Upstox price history is temporarily unavailable") from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/dashboard")
    def dashboard(book: PaperBook = "paper", rt=Depends(private)):
        books = rt.store.read_many((*BOOKS, "operator-mode", "live-account",
                                    "paper-strategy", "swing-context", HISTORICAL, FORWARD,
                                    APPROVAL, PAPER_RELEASE, REGISTER, COVERAGE))
        rev, state = books[book]
        if not state:
            raise HTTPException(503, "Book unavailable")
        seed_day = state.get("strategy_seed_day", "")
        groups = rt.store.event_groups({
            "equity": (book, "equity", 500),
            "close": (book, "close", 260),
            "fill": (book, "fill", 100),
            "order": (book, "order", 100),
            "risk": (book, "risk", 50),
            "control": (book, "control", 50),
            "review": (book, "review", 100),
            "signal": (book, "signal", 100),
            "signal_scan": (book, "signal_scan", 1),
            "disclosure_reduction": (book, "disclosure_reduction", 30),
            "news": ("paper", "news", 1),
            "transition": ("paper", "strategy_transition", 20),
            "proposal": ("paper-strategy", "experiment_proposal", 10),
            "approval": ("paper-strategy", "promotion_approved", 10),
            "withdrawal": ("paper-strategy", "promotion_withdrawn", 10),
        }, omit={"review": ("decision",)})

        def events(kind):
            return [
                row for row in groups[kind]
                if row.get("day", row["at"][:10]) >= seed_day
            ]

        history = list(reversed(events("equity")))
        closes = list(reversed(events("close")))
        main = cfg.single_paper and book == "paper"
        if main:
            closes = overlay(closes, books[REGISTER][1], state["initial"])
        day = state["last_close"]
        daily_key = f"research/{day}/daily"
        audit_key = f"session-audit/{book}/{day}"
        calendar_key = f"nse-hours/{state['last_session']}"
        weekly_keys = [f"research/{close['day']}/weekly" for close in reversed(closes[-7:])]
        keys = [calendar_key, *weekly_keys]
        if day:
            keys.extend((daily_key, audit_key))
        if main:
            for close in closes:
                keys.extend((f"nifty500-tri/{close['day']}", f"amfi/147625/{close['day']}"))
        artifacts = rt.store.get_many(keys)
        retry_keys = [key for key in ([daily_key] if day else []) + weekly_keys if key not in artifacts]
        retry_books = {key: attempt_key(*key.split("/")[1:]) for key in retry_keys}
        attempts = rt.store.read_many(retry_books.values()) if retry_books else {}
        for key, name in retry_books.items():
            if attempt := attempts[name][1]:
                artifacts[key] = attempt
        hours = (artifacts.get(calendar_key) or {}).get("hours")
        session = rt.state.get("session")
        equity_session = (
            {"day": state["last_session"], "opens": hours[0], "closes": hours[1]}
            if hours
            else session if session and session["day"] == state["last_session"] else None
        )
        weekly = next((artifacts[key] for key in weekly_keys if artifacts.get(key)), None)
        selected = books["operator-mode"][1] or {"mode": "paper", "cap": 0}
        heartbeat = books["live-account"][1]
        now = datetime.now(IST)
        panel = control_panel(selected, heartbeat, now)
        ready, reason = release_readiness(books["paper"][1], heartbeat, now)
        if panel["pending"]:
            ready, reason = False, "Waiting for Dhan to verify the requested change."
        if selected["mode"] == "live" and (selected.get("build") != implementation() or
                                            selected.get("account_key") != (heartbeat or {}).get("account_key")):
            ready, reason = False, "Live account or build changed. Return to Paper and review the connection."
        registry = books["paper-strategy"][1] or {}
        context = books["swing-context"][1] or {}
        slots, target, issuer_limit = allocation_limits(state)
        saved = rt.official_preview if main else None
        final = closes[-1] if closes and closes[-1].get("finalized") else None
        if saved and (not final or saved["mark_id"] != final["official_id"]
                      or saved["day"] != state["last_session"]):
            saved = None
        marks = saved.get("prices") if saved else None
        protection = (saved or state.get("risk_summary") or assess(state)) if main else None
        trial = books[HISTORICAL][1]
        start = paper_start_status(books, cfg.capital) if main else None
        display = {key: value for key, value in state.items() if key != "breakout_seed"}
        if start and start["status"] == "scheduled" and state.get("status") != "incomplete_data":
            # A sealed pre-selection session can still contain the retired gate's text.
            display["reason"] = ("Automatic intraday paper trading scheduled from "
                                 + start["start_day"] + ". Historical verification runs separately.")
        review = artifacts.get(audit_key)
        if main:
            review = audit_view(review, final)
            for close in closes:
                close["tri"] = (artifacts.get(f"nifty500-tri/{close['day']}") or {}).get("value")
                close["fund"] = (artifacts.get(f"amfi/147625/{close['day']}") or {}).get("value")
                close.pop("closing_quantities", None)
        return {
            "engine": ENGINE,
            "book": book,
            "books": ["paper"] if cfg.single_paper else [
                name for name in BOOKS if name in {"paper", "weekly"} or books[name][1]
            ],
            "archived_books": [
                {"name": name, "archived_at": books[name][1].get("archived_at")}
                for name in BOOKS[1:] if cfg.single_paper and books[name][1]
            ],
            "single_paper": cfg.single_paper,
            "mode": selected["mode"],
            "valuation": {"estimated": state["equity"], "official": final["equity"] if final else None,
                          "day": day, "change": final["equity"] - final["opening_equity"]
                          if final and final.get("opening_equity") else None,
                          "difference": final["correction"] if final else None} if main else None,
            "protection": protection,
            "attribution": attribution(state, marks) if main else {},
            "revision": rev,
            "state": display,
            "allocation_limits": {
                "positions": slots, "target_paise": int(target * scale(state)),
                "issuer_limit_paise": issuer_limit,
            },
            "health": rt.state,
            "history": history,
            "closes": closes,
            "equity_session": equity_session,
            "fills": events("fill"),
            "order_events": events("order"),
            "risk_events": events("risk"),
            "control_events": events("control"),
            "review_events": events("review"),
            "signals": events("signal"),
            "latest_scan": next(iter(events("signal_scan")), None),
            "signal_trial": {
                "historical": trial,
                "can_approve": eligible(trial, state["initial"]) and book == "paper",
                "paper_start": start,
                "forward": books[FORWARD][1],
                "approval": books[APPROVAL][1],
                "paper_release": books[PAPER_RELEASE][1],
                "coverage": books[COVERAGE][1] or {},
                "version": ADAPTIVE, "build": implementation(),
            } if cfg.single_paper else None,
            "metrics": metrics(
                [state["initial"]] + [c["equity"] for c in closes if c["observed"]
                                      and (not main or c.get("finalized"))]
            ),
            "news": groups["news"],
            "research": artifacts.get(daily_key),
            "session_audit": review,
            "weekly_research": weekly,
            "strategy": registry,
            "strategy_history": [*groups["transition"], *groups["proposal"], *groups["approval"], *groups["withdrawal"]],
            "disclosure_reductions": events("disclosure_reduction"),
            "strategy_inputs": {
                "macro": context.get("macro", {}),
                "coverage": context.get("coverage", {}),
                "last_poll": context.get("last_poll"),
                "events": sorted(context.get("events", []), key=lambda e: e["published"], reverse=True)[:20],
                "reviews": sorted(context.get("reviews", []), key=lambda e: e["published"], reverse=True)[:20],
            },
            "live": {
                "enabled": ready,
                "reason": reason,
                "policy": ADAPTIVE,
                "session_requirement": 0,
                "cap": selected["cap"],
                "account": heartbeat,
                "panel": panel,
            },
        }

    @app.get("/api/research/signals")
    def signals(
        before: str | None = Query(default=None, pattern=r"^[0-9]{1,15}\.[0-9]{1,9}$"),
        limit: int = Query(50, ge=1, le=200), rt=Depends(private),
    ):
        cursor = tuple(map(int, before.split("."))) if before else None
        page = rt.store.event_page("paper", "signal", limit, cursor)
        by_id = {row["order_id"]: row for row in page["items"] if row.get("order_id")}
        for kind, data in rt.store.signal_orders("paper", by_id):
            if kind == "fill":
                row = by_id[data["order_id"]]
                row["filled_qty"] = row.get("filled_qty", 0) + data["qty"]
            elif data["status"] == "cancelled":
                by_id[data["id"]]["cancelled"] = data["detail"]
        return page

    @app.get("/api/research/evaluation")
    def evaluation(rt=Depends(private)):
        results = rt.store.read_many(("paper", HISTORICAL, FORWARD, APPROVAL, PAPER_RELEASE, COVERAGE))
        return {"policy": ADAPTIVE, "build": implementation(), "recording": rt.recorder.status,
                "paper_start": paper_start_status(results, cfg.capital),
                "historical": results[HISTORICAL][1], "forward": results[FORWARD][1],
                "approval": results[APPROVAL][1], "paper_release": results[PAPER_RELEASE][1],
                "coverage": results[COVERAGE][1],
                "experiments": rt.store.events("adaptive-experiments", "variation", 100)}

    @app.get("/api/decisions")
    def decisions(
        book: PaperBook = "paper",
        at: str | None = Query(default=None, max_length=40),
        rt=Depends(private),
    ):
        recent = (
            [] if at == "current" else rt.store.events(book, "review", 50 if at else 1)
        )
        review = next((row for row in recent if at is None or row["at"] == at), None)
        if review is None and at and at != "current":
            raise HTTPException(
                404, "This allocation review is outside the available history"
            )
        _, state = rt.store.read(book)
        key = review["snapshot"] if review else (state or {}).get("snapshot", "")
        bundle = (rt.store.get("evidence/" + key) or {}) if key else {}
        snapshot = bundle.get("snapshot", {})
        if review and (decision := review.get("decision", {})):
            if decision.get("swing_ranks"):
                by_key = {row["member"]["key"]: row for row in snapshot.get("rows", [])}
                snapshot = {**snapshot, "rows": [
                    {**by_key[key], "rank": rank, "score": score}
                    for rank, (key, score) in enumerate(decision["swing_ranks"], 1) if key in by_key
                ]}
            intents = {row["order_id"]: row for row in decision["rows"] if row.get("order_id")}
            if intents:
                for fill in rt.store.events(book, "fill", 1000):
                    if item := intents.get(fill["order_id"]):
                        item.setdefault("fills", []).append(fill)
                for order in rt.store.events(book, "order", 1000):
                    if order["status"] == "cancelled" and (item := intents.get(order["id"])):
                        item["cancelled_reason"] = order["detail"]
        elif state and rt.snapshot and rt.snapshot.id == key:
            view = rt.view(datetime.now(IST), state.get("strategy", ""), state.get("strategy_changes", []))
            if view:
                snapshot = view["snapshot"].model_dump(mode="json")
        universe = rt.store.get("nifty500/" + str(snapshot.get("day", ""))) or {}
        tickers = {item["key"]: item["symbol"] for item in universe.get("members", [])}
        exclusions = [
            {
                "key": key,
                "stock": tickers.get(key, key),
                "reason": reason,
                "input_error": bundle.get("faults", {}).get(key),
            }
            for key, reason in snapshot.get("exclusions", {}).items()
        ]
        return {
            "review": review,
            "snapshot": {
                k: snapshot.get(k)
                for k in ("day", "prior", "expected", "source", "observed")
            }
            if snapshot
            else None,
            "ranked": snapshot.get("rows", []),
            "exclusions": exclusions,
            "closing_source": bundle.get("closing_source"),
        }

    @app.get("/api/portfolio")
    def portfolio(rt=Depends(private)):
        book = rt.store.read("paper")[1]
        return {
            "cash": book["cash"] / 100,
            "total_value": book["equity"] / 100,
            "initial_balance": book["initial"] / 100,
            "holdings": book["positions"],
            "mode": "paper",
        }

    @app.get("/api/trades")
    def trades(limit: int = Query(100, ge=1, le=1000), rt=Depends(private)):
        return rt.store.events("paper", "fill", limit)

    @app.post("/api/control")
    def control(
        payload: Control,
        book: PaperBook = "paper",
        rt=Depends(private),
    ):
        try:
            state = rt.worker.control(book, payload.state, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"control": state["control"], "open_orders": len(state["orders"])}

    @app.post("/api/risk/rearm")
    def rearm(book: PaperBook = "paper", rt=Depends(private)):
        try:
            state = rt.worker.rearm(book, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"risk": state["risk"], "control": state["control"]}

    @app.post("/api/paper/start")
    def start_paper(payload: PaperStart, rt=Depends(private)):
        if not cfg.single_paper:
            raise HTTPException(409, "The single Main Paper worker is required.")
        try:
            return schedule_paper(rt.store, payload.build, payload.start_day, datetime.now(IST), cfg.capital)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/strategy/promotion/approve")
    def approve_strategy(payload: StrategyApproval, rt=Depends(private)):
        try:
            if cfg.single_paper:
                pending = approve(rt.store, payload.candidate_id, payload.reason, datetime.now(IST))
            else:
                pending = rt.strategies.approve_promotion(payload.candidate_id, payload.reason, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"transition": pending}

    @app.post("/api/trading/mode")
    def mode(payload: Mode, rt=Depends(private)):
        try:
            return switch(
                rt.store,
                payload.mode,
                datetime.now(IST),
                payload.cap_inr * 100,
                payload.confirm_real_orders,
                account_key=payload.account_key,
                restart=payload.restart_risk,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/dhan/control", status_code=202)
    def dhan_control(payload: BrokerAction, rt=Depends(private)):
        try:
            return queue_control(rt.store, payload, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/dhan/entries")
    def dhan_entries(payload: EntryPause, rt=Depends(private)):
        try:
            return pause_entries(rt.store, payload, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/dhan/statements", status_code=202)
    def dhan_statements(payload: StatementRequest, rt=Depends(private)):
        try:
            return request_statement(rt.store, payload, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/dhan/statements")
    def dhan_statement_result(rt=Depends(private)):
        current = rt.store.read("live-account")[1] or {}
        return {"report": statement_view(rt.store, current.get("account_key"), datetime.now(IST))}

    @app.post("/api/research/filing")
    async def filing(payload: Filing, rt=Depends(private)):
        if not payload.cleared_for_processing:
            raise HTTPException(422, "Only submit cleared filing excerpts")
        try:
            return await rt.research.filing(payload.text, payload.page)
        except (httpx.HTTPError, KeyError, ValueError, IndexError):
            raise HTTPException(503, "Filing research unavailable")

    return app


app = create_app()
