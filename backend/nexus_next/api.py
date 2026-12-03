from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from hmac import compare_digest
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from . import ENGINE
from .data.market_view import DATA_ERRORS, MarketView
from .domain import IST
from .live import mode_state, readiness, switch
from .research.evaluate import metrics
from .runtime import Runtime
from .settings import Settings


class Mode(BaseModel):
    mode: Literal["paper", "live"]
    cap_inr: int = Field(default=0, ge=0)
    confirm_real_orders: bool = False


class Control(BaseModel):
    state: Literal["normal", "reduce_only", "stopped"]


class Filing(BaseModel):
    page: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=16000)
    cleared_for_processing: bool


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
        interval: Literal["1D", "15m"] = "1D",
        _=Depends(private),
    ):
        try:
            return await asyncio.wait_for(app.state.market.chart(key, interval), 12)
        except (*DATA_ERRORS, TimeoutError) as exc:
            raise HTTPException(503, "Upstox price history is temporarily unavailable") from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/dashboard")
    def dashboard(book: Literal["paper", "weekly"] = "paper", rt=Depends(private)):
        rev, state = rt.store.read(book)
        if not state:
            raise HTTPException(503, "Book unavailable")
        history = list(reversed(rt.store.events(book, "equity", 500)))
        closes = list(reversed(rt.store.events(book, "close", 260)))
        day = state["last_close"]
        daily = rt.store.get(f"research/{day}/daily") if day else None
        weekly = next(
            (
                note
                for c in reversed(closes[-7:])
                if (note := rt.store.get(f"research/{c['day']}/weekly"))
            ),
            None,
        )
        selected = mode_state(rt.store)[1]
        ready, reason = readiness(rt.store, datetime.now(IST))
        return {
            "engine": ENGINE,
            "book": book,
            "mode": selected["mode"],
            "revision": rev,
            "state": state,
            "health": rt.state,
            "history": history,
            "closes": closes,
            "fills": rt.store.events(book, "fill"),
            "order_events": rt.store.events(book, "order"),
            "risk_events": rt.store.events(book, "risk", 50),
            "control_events": rt.store.events(book, "control", 50),
            "review_events": [
                {key: item for key, item in row.items() if key != "decision"}
                for row in rt.store.events(book, "review")
            ],
            "metrics": metrics(
                [state["initial"]] + [c["equity"] for c in closes if c["observed"]]
            ),
            "news": rt.store.events("paper", "news", 1),
            "research": daily,
            "session_audit": rt.store.get(f"session-audit/{book}/{day}")
            if day
            else None,
            "weekly_research": weekly,
            "live": {
                "enabled": ready,
                "reason": reason,
                "cap": selected["cap"],
                "account": rt.store.read("live-account")[1],
            },
        }

    @app.get("/api/decisions")
    def decisions(
        book: Literal["paper", "weekly"] = "paper",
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
        book: Literal["paper", "weekly"] = "paper",
        rt=Depends(private),
    ):
        state = rt.worker.control(book, payload.state, datetime.now(IST))
        return {"control": state["control"], "open_orders": len(state["orders"])}

    @app.post("/api/risk/rearm")
    def rearm(book: Literal["paper", "weekly"] = "paper", rt=Depends(private)):
        try:
            state = rt.worker.rearm(book, datetime.now(IST))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"risk": state["risk"], "control": state["control"]}

    @app.post("/api/trading/mode")
    def mode(payload: Mode, rt=Depends(private)):
        try:
            return switch(
                rt.store,
                payload.mode,
                datetime.now(IST),
                payload.cap_inr * 100,
                payload.confirm_real_orders,
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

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
