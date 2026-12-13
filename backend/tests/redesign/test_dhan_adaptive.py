"""Only local test transports are used. No credential or broker network is required."""

from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json

from fastapi.testclient import TestClient
import httpx
import pytest

from nexus_next import ENGINE
from nexus_next.api import create_app
from nexus_next.data.dhan import DhanAccount
from nexus_next.domain import IST, Quote, utcstamp
from nexus_next.execution.costs import TARIFF
from nexus_next.journal import Event, new_book
from nexus_next.live import Feed, LivePilot, MARKET, publish, readiness, switch
from nexus_next.policy import ADAPTIVE, implementation
from nexus_next.portfolio import submit_intent
from nexus_next.settings import Settings
from nexus_next.signals.swing import price_inputs
from nexus_next.store import SQLiteStore


def heartbeat(now, **overrides):
    return {"at": now.isoformat(), "ready": True, "cash": 1000000, "open_orders": 0,
            "controls": {"kill": "inactive", "pnl": {"status": "inactive"}},
            "policy": ADAPTIVE, "build": implementation(), "account_key": "verified", **overrides}


def test_live_api_needs_owner_and_exact_account_but_no_paper_history(tmp_path):
    store = SQLiteStore(tmp_path / "api.db")
    settings = Settings(token="operator", scheduler=False)
    path = "/api/trading/mode"
    body = {"mode": "live", "account_key": "verified", "cap_inr": 10000, "confirm_real_orders": True}
    headers = {"Authorization": "Bearer operator"}
    with TestClient(create_app(settings, store=store)) as client:
        baseline = store.read("paper")
        assert baseline[1]["valid_sessions"] == baseline[1]["forward_reviews"] == 0
        assert client.post(path, json=body).status_code == 401
        assert client.post(path, json=body, headers=headers).status_code == 409
        assert store.commit("live-account", 0, heartbeat(datetime.now(IST)), [])
        dashboard = client.get("/api/dashboard", headers=headers).json()
        assert dashboard["live"]["session_requirement"] == 0 and dashboard["live"]["enabled"]
        assert not dashboard["signal_trial"]["can_approve"] and dashboard["mode"] == "paper"
        for override, status in [
            ({"cap_inr": -1}, 422), ({"cap_inr": True}, 422), ({"cap_inr": "100"}, 422),
            ({"cap_inr": 0}, 409), ({"cap_inr": 10001}, 409), ({"account_key": "changed"}, 409),
            ({"confirm_real_orders": 1}, 422), ({"confirm_real_orders": False}, 409),
        ]:
            assert client.post(path, headers=headers, json={**body, **override}).status_code == status
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 200 and response.json()["cap"] == 1000000
        assert client.post(path, headers=headers, json=body).status_code == 409
        assert store.commit("live-account", 1, heartbeat(datetime.now(IST) - timedelta(minutes=1)), [])
        assert client.post(path, headers=headers, json={"mode": "paper"}).json()["mode"] == "paper"
        assert store.read("paper") == baseline
        assert not store.read("live-ledger")[1]


def test_rearm_cannot_relabel_an_open_position_or_resume_after_emergency_without_review(rig):
    store, _, _, now = rig
    assert store.commit("live-account", 0, heartbeat(now, build="invalid"), [])
    assert not readiness(store, now)[0]
    assert store.commit("live-account", 1, heartbeat(now, positions={"A": {}}, locked_cap=1_100_000), [])
    with pytest.raises(ValueError, match="prior capital"):
        switch(store, "live", now, 1000, True, account_key="verified")
    # Re-enabling protective logic on open shares preserves the prior cap even
    # when the actual cash balance is lower due to those shares.
    assert switch(store, "live", now, 1_100_000, True, account_key="verified")
    switch(store, "paper", now)
    assert store.commit("live-account", 2, heartbeat(now, risk="reduce_only"), [])
    with pytest.raises(ValueError, match="emergency"):
        switch(store, "live", now, 1000, True, account_key="verified")
    assert switch(store, "live", now, 1000, True, account_key="verified", restart=True)["restart"]


def test_signal_cursor_returns_same_time_siblings_in_stable_order(tmp_path):
    store = SQLiteStore(tmp_path / "events.db")
    now = datetime.now(IST)
    book = new_book(100000000, "monthly")
    signals = [Event.make("signal", now, number=i, order_id=f"o{i}") for i in range(51)]
    assert store.commit("paper", 0, book, signals)
    assert store.commit("paper", 1, book, [Event.make("signal", now, number=51, order_id="o51"),
        Event.make("fill", now, order_id="o51", qty=2), Event.make("fill", now, order_id="o51", qty=4),
        Event.make("order", now, id="o51", status="cancelled", detail="Remainder expired")])
    with TestClient(create_app(Settings(token="t", scheduler=False), store=store)) as client:
        headers = {"Authorization": "Bearer t"}
        path = "/api/research/signals"
        assert client.get(path).status_code == 401
        assert client.get(path, headers=headers, params={"before": ".."}).status_code == 422
        seen = []
        params = {"limit": 25}
        while True:
            page = client.get(path, headers=headers, params=params).json()
            if not seen:
                assert page["items"][0]["filled_qty"] == 6
                assert page["items"][0]["cancelled"] == "Remainder expired"
            seen += [item["number"] for item in page["items"]]
            if not page["next"]:
                break
            params["before"] = page["next"]
        assert seen == list(reversed(range(52)))


def test_current_private_feed_is_bound_to_market_day_and_snapshot(rig, inputs):
    store, _, _, now = rig
    session, snap, history = inputs
    key = snap.rows[0].member.key
    store.put("evidence/" + snap.id, {"snapshot": snap.model_dump(mode="json"), "actions": {}})
    store.put("swing-prices/" + snap.id, price_inputs(snap, history, history[key]))
    data = {"cutoff": now, "rows": {}, "calendar": {"at": now}, "index_at": now, "index": 500}
    q = Quote(at=now, last=100, ask=100.05, bid=100, bid_size=200, ask_size=200, lower=60, upper=140)
    publish(store, session, snap, data, now, {key: q, "bad": q.model_copy(update={"upper": 0})})
    feed = Feed(store)
    observed, frozen, replay = feed.read(now)
    assert observed == session and frozen == snap and replay["quotes"] == {key: q}
    assert not feed.read(now + timedelta(seconds=21))[2]
    assert not feed.read(now + timedelta(days=1))[0]
    rev, packet = store.read(MARKET)
    packet["build"] = "stale"
    assert store.commit(MARKET, rev, packet, [])
    assert not feed.read(now)[0]


@pytest.mark.asyncio
async def test_dhan_reconciliation_refuses_other_account_and_borrowed_cash():
    response = {"dhanClientId": "wrong", "availabelBalance": 3000, "withdrawableBalance": 2000,
                "collateralAmount": 1500}
    def serve(r):
        assert r.method == "GET"
        return httpx.Response(200, json=response if r.url.path.endswith("/fundlimit") else [])
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as http:
        account = DhanAccount(http, "test", "test")
        with pytest.raises(ValueError, match="identity"):
            await account.reconcile()
        response["dhanClientId"] = "test"
        assert (await account.reconcile())["cash"] == 1500


@pytest.mark.asyncio
async def test_broker_partial_fills_recovery_and_disarm_cancel(rig, inputs):
    store, _, _, now = rig
    s = inputs[0]
    def mocked(request):
        assert request.method == "DELETE" and request.url.path.endswith("/orders/42")
        cancellations.append(str(request.url))
        return httpx.Response(200, json={})
    cancellations, events = [], []
    state = new_book(1_000_000, "monthly")
    state.update(tariff=TARIFF, cadence="signals", adaptive=True)
    submit_intent(state, "A", "TEST", "IT", 4, 10000, now + timedelta(seconds=15),
                  now, [], "Unit", 5, breakout={"setup": "pullback", "stop": 9900})
    order = state["orders"].pop("A")
    order.update(security_id="7", day=str(s.day), epoch=1)
    ref = sha256(order["id"].encode()).hexdigest()[:24]
    ledger = {"pending": {ref: order}, "book": state}
    saved = {"correlation": ref, "status": "unknown", "intent": deepcopy(order)}
    store.commit("dhan-intent/" + ref, 0, saved, [])
    trade = {"orderId": "42", "exchangeTradeId": "t1", "tradedQuantity": 1, "tradedPrice": 99.9,
             "securityId": "7", "productType": "CNC", "exchangeSegment": "NSE_EQ", "transactionType": "BUY"}
    status = {"orderId": "42", "orderStatus": "PART_TRADED", "filledQty": 1, "correlationId": ref}
    result = {"orders": [status], "trades": [trade]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(mocked)) as http:
        worker = LivePilot(store, DhanAccount(http, "test", "test"), {"account_id": "test", "engine": ENGINE})
        await worker.reconcile_intents(ledger, result, now, events, True)
        assert len(events) == 1 and order["remaining"] == 3
        ledger = json.loads(json.dumps(ledger))
        await worker.reconcile_intents(ledger, result, now, events, False)
        assert len(events) == 1 and len(cancellations) == 1
        result["trades"].append({**trade, "exchangeTradeId": "t2", "tradedQuantity": 2})
        status.update(orderStatus="CANCELLED", filledQty=3)
        await worker.reconcile_intents(ledger, result, now, events, False)
        assert not ledger["pending"] and len(events) == 2
        assert ledger["book"]["positions"]["A"]["qty"] == 3
        assert ledger["book"]["positions"]["A"]["origin"] == "pullback"
        positions = ledger["book"]["positions"]
        assert positions["A"]["security_id"] == "7"
        broker = {"positions": [{"netQty": 3, "securityId": "7", "productType": "CNC",
                                 "exchangeSegment": "NSE_EQ"}], "holdings": []}
        assert worker.validate_positions(broker, positions, {"A": "7"}) is None
        assert "mapping" in worker.validate_positions(broker, positions, {"A": "8"})
        assert ledger["book"]["cash"] == 1_000_000 - 9990 * 3 - ledger["book"]["fees"]
