import json
from datetime import timedelta
import httpx
import pytest
from nexus_next import ENGINE
from nexus_next.broker import EntryPause, pause_entries
from nexus_next.data.dhan import DhanAccount
from nexus_next.domain import Quote
from nexus_next.journal import new_book
from nexus_next.live import LivePilot, switch


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["Upstox", "Dhan"])
async def test_real_entrypoint_uses_mock_account_and_cash_cap(rig, inputs, source):
    store, _, _, now = rig
    session, snap, histories = inputs
    now += timedelta(minutes=5)
    snap = snap.model_copy(update={"source": source})
    mapping = {r.member.key: str(i + 1) for i, r in enumerate(snap.rows)}
    orders = []
    key = snap.rows[0].member.key
    prices = {"days": [str(session.prior)], "nifty_sma50": snap.index_close * 0.99,
              "nifty_adjusted": snap.index_close, "index_returns": [0.01, -0.01] * 30,
              "rows": {r.member.key: {"prior_price": 99.9, "relative": 0.03, "returns_60": [0.01,-0.01] * 30}
                       for r in snap.rows}}
    view = {"index": snap.index_close * 1.002, "index_at": now, "cutoff": now,
            "swing": {"inputs": {"last_poll": now.isoformat()}, "rows": {}},
            "rows": {r.member.key: {"close": 100.9 if r.member.key == key else 100, "high": 100,
                                    "vwap": 100, "relative": 2, "low": 99.8, "typical_range": 0.03,
                                    "candle_at": (now-timedelta(minutes=5)).isoformat()}
                     for r in snap.rows}}

    if source == "Upstox":
        view["quotes"] = {k: Quote(at=now, last=100.9, bid=100.85, ask=100.9, bid_size=500,
                                  ask_size=500, lower=80, upper=120) for k in mapping}

    def transport(request):
        endpoint = request.url.path.split("/")[-1]
        if endpoint == "killswitch":
            return httpx.Response(200, json={"dhanClientId": "test", "killSwitchStatus": "INACTIVE"})
        if endpoint == "pnlExit":
            return httpx.Response(200, json={"pnlExitStatus": "INACTIVE"})
        if endpoint == "fundlimit":
            return httpx.Response(
                200, json={"availabelBalance": 30000, "collateralAmount": 0, "dhanClientId": "test"}
            )
        if endpoint == "quote":
            assert source == "Dhan"
            ids = json.loads(request.content)["NSE_EQ"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "NSE_EQ": {
                            str(i): {
                                "last_trade_time": now.isoformat(),
                                "last_price": 100.9, "lower_circuit_limit": 80, "upper_circuit_limit": 120,
                                "depth": {
                                    "buy": [{"price": 100.85, "quantity": 500}],
                                    "sell": [{"price": 100.90, "quantity": 500}],
                                },
                            }
                            for i in ids
                        }
                    }
                },
            )
        if endpoint == "orders" and request.method == "POST":
            order = json.loads(request.content)
            orders.append(order)
            return httpx.Response(
                200, json={"orderId": str(len(orders)), "orderStatus": "PENDING"}
            )
        return httpx.Response(200, json=[])

    paper = new_book(100000000, "monthly")
    store.commit("paper", 0, paper, [])
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        broker = LivePilot(
            store,
            DhanAccount(http, "test", "test"),
            {"account_id": "test", "engine": ENGINE},
            lambda: now,
            owner_feed=object() if source == "Upstox" else None,
        )
        await broker.cycle(now, session, snap, mapping)
        assert not orders
        armed = switch(store, "live", now, cap=1000000, confirmed=True, account_key=broker.account_key)
        await broker.cycle(now, session, snap, mapping)
        assert not orders  # A rank alone cannot activate a monthly order.
        pause = EntryPause(account_key=broker.account_key, paused=True, epoch=armed["epoch"],
                           revision=0, confirm_real_account=True)
        pause_entries(store, pause, now)
        await broker.cycle(now, session, snap, mapping, data=view, prices=prices)
        assert not orders and not store.read("live-ledger")[1]["pending"]
        pause_entries(store, pause.model_copy(update={"paused": False, "revision": 1}), now)
        await broker.cycle(now, session, snap, mapping, data=view, prices=prices)
        assert orders and all(
            o["orderType"] == "LIMIT" and o["productType"] == "CNC" for o in orders
        )
        assert sum(o["price"] * o["quantity"] for o in orders) <= 10000
        assert store.read("paper")[1] == paper
        switch(store, "paper", now)
        before = len(orders)
        await broker.cycle(now, session, snap, mapping)
        assert len(orders) == before
