from datetime import datetime, timedelta

import httpx
from fastapi.testclient import TestClient
from nexus_next.api import create_app
from nexus_next.data import market_view
from nexus_next.domain import IST
from nexus_next.journal import Event
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore


def test_private_dashboard_and_default_paper(tmp_path):
    store = SQLiteStore(tmp_path / "test.db")
    with TestClient(
        create_app(
            Settings(token="operator-test", monitor_token="watcher", scheduler=False),
            store=store,
        )
    ) as c:
        assert c.get("/ping").json() == {"ok": True}
        assert c.get("/api/dashboard").status_code == 401
        monitor = {"X-Nexus-Monitor-Token": "watcher"}
        assert c.get("/ops/heartbeat").status_code == 401
        health = c.get("/ops/heartbeat", headers=monitor).json()
        assert health["storage"] == "connected" and "account" not in health
        assert c.get("/api/dashboard", headers=monitor).status_code == 401
        h = {"Authorization": "Bearer operator-test"}
        response = c.get("/api/dashboard", headers=h).json()
        assert response["mode"] == "paper" and response["state"]["initial"] == 100000000
        assert response["allocation_limits"]["positions"] == 20
        path = "/api/strategy/promotion/approve"
        approval = {"candidate_id": "0" * 20, "reason": "Check verified results"}
        assert c.post(path, json=approval).status_code == 401
        assert c.post(path, headers=h, json=approval).status_code == 409
        now = datetime.now(IST)
        rev, state = store.read("paper")
        store.commit("paper", rev, state, [
            Event.make("review", now - timedelta(seconds=1), snapshot="", decision={"rows": [{"key": "old"}]}),
            Event.make("review", now, snapshot="", decision={"rows": [{"key": "new"}]}),
        ])
        reviews = c.get("/api/dashboard", headers=h).json()["review_events"]
        assert [row["at"] for row in reviews] == sorted((row["at"] for row in reviews), reverse=True)
        assert all("decision" not in row for row in reviews)
        assert c.get("/api/decisions", headers=h).json()["review"]["decision"] == {"rows": [{"key": "new"}]}
        assert c.post("/api/risk/rearm", headers=h).status_code == 409
        assert (
            c.post("/api/trading/mode", headers=h, json={"mode": "live"}).status_code
            == 409
        )
        assert (
            c.post("/api/control", headers=h, json={"state": "stopped"}).json()[
                "control"
            ]
            == "stopped"
        )
        assert c.post("/api/research/filing", headers=h, json={}).status_code == 404
        assert c.get("/api/portfolio", headers=h).status_code == 404
        assert c.get("/api/trades", headers=h).status_code == 200


def test_dashboard_tabs_only_fetch_needed_journals(tmp_path, monkeypatch):
    store = SQLiteStore(tmp_path / "views.db")
    groups = store.event_groups
    seen = []
    def observe(requests, omit=None):
        if "signal" in requests:
            assert requests["signal"][2] == (1 if "signal_scan" in requests else 100)
        seen.append(set(requests))
        return groups(requests, omit=omit)
    monkeypatch.setattr(store, "event_groups", observe)
    with TestClient(create_app(Settings(token="unit", scheduler=False), store=store)) as c:
        for view, required in [
            ("Dhan", set()), ("Market", {"news", "signal", "fill", "close"}),
            ("Rankings", {"review"}), ("Portfolio", {"close", "equity", "review"}),
            ("Research", {"close", "news"}),
            ("Activity", {"order", "fill", "risk", "control", "signal", "signal_scan", "review"}),
        ]:
            response = c.get("/api/dashboard", params={"view": view}, headers={"Authorization": "Bearer unit"})
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["view"] == view and data["books"] == ["paper"] and seen[-1] == required
            assert ("ranks" in data["state"]) == (view == "Market")
            assert data["mode"] == "paper" and not data["live"]["enabled"]
        assert c.get("/api/dashboard?view=bad", headers={"Authorization": "Bearer unit"}).status_code == 422


def test_private_market_chart_accepts_only_nse_equities_and_normalizes_bars(tmp_path):
    stock = "NSE_EQ|INE002A01018"
    now_bar = ["2025-12-01T09:15:00+05:30", 100, 104, 99, 103, 500]
    calls = []

    def reply(request):
        path = request.url.path
        calls.append(path)
        if path.endswith("NSE.json.gz"):
            return httpx.Response(200, json=[
                {"segment": "NSE_EQ", "instrument_type": "EQ", "isin": "INE002A01018",
                 "instrument_key": stock, "trading_symbol": "RELIANCE", "name": "Reliance Industries"},
                {"segment": "BSE_EQ", "instrument_type": "EQ", "isin": "INE002A01018",
                 "instrument_key": "BSE_EQ|INE002A01018", "trading_symbol": "RELIANCE"},
            ])
        if "/intraday/" in path:
            rows = [now_bar]
        else:
            rows = [[*now_bar[:4], 102, 400], ["2025-12-02T09:15:00+05:30", 100, 101, 99, 105, 500]]
        return httpx.Response(200, json={"status": "success", "data": {"candles": rows}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    app = create_app(Settings(token="test", upstox="fixture", scheduler=False),
                     store=SQLiteStore(tmp_path / "browse.db"), http=http)
    with TestClient(app) as client:
        assert client.get("/api/market/instruments").status_code == 401
        assert client.get("/api/market/chart", params={"key": stock}).status_code == 401
        assert not calls
        headers = {"Authorization": "Bearer test"}
        listing = client.get("/api/market/instruments", headers=headers).json()
        assert {row["key"] for row in listing["instruments"]} == {stock, "NSE_INDEX|Nifty 500"}
        params = {"key": stock, "interval": "15m"}
        response = client.get("/api/market/chart", params=params, headers=headers)
        assert response.status_code == 200
        bars = response.json()["bars"]
        assert len(bars) == 1 and bars[0]["close"] == 103 and bars[0]["volume"] == 500
        assert isinstance(bars[0]["time"], int)
        assert client.get("/api/market/chart", params=params, headers=headers).json() == response.json()
        assert len(calls) == 3
        assert client.get("/api/market/chart", params={"key": "BSE_EQ|INE002A01018"}, headers=headers).status_code == 404


def test_daily_market_chart_appends_the_current_session_candle(tmp_path, inputs, monkeypatch):
    session, _, _ = inputs
    now = session.closes + timedelta(minutes=15)
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(market_view, "datetime", Clock)

    def reply(request):
        path = request.url.path
        calls.append(path)
        day = session.day if "/intraday/" in path else session.prior
        return httpx.Response(200, json={"status": "success", "data": {
            "candles": [[f"{day}T00:00:00+05:30", 100, 104, 99, 103, 500]],
        }})

    http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
    app = create_app(Settings(token="test", upstox="fixture", scheduler=False),
                     store=SQLiteStore(tmp_path / "daily.db"), http=http)
    with TestClient(app) as client:
        app.state.runtime.session = session
        response = client.get(
            "/api/market/chart", params={"key": "NSE_INDEX|Nifty 500", "interval": "1D"},
            headers={"Authorization": "Bearer test"},
        )
        assert response.status_code == 200
        chart = response.json()
        assert [bar["time"] for bar in chart["bars"]] == [str(session.prior), str(session.day)]
        assert chart["current_intraday"] == "provisional"
        assert len(calls) == 2 and calls[-1].endswith("/days/1")
