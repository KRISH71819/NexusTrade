import json
import httpx
import pytest
from nexus_next import ENGINE
from nexus_next.data.dhan import DhanAccount
from nexus_next.journal import new_book
from nexus_next.live import LivePilot, switch


@pytest.mark.asyncio
async def test_real_entrypoint_uses_mock_account_and_cash_cap(rig, inputs):
    store, _, _, now = rig
    session, snap, histories = inputs
    snap = snap.model_copy(update={"source": "Dhan"})
    mapping = {r.member.key: str(i + 1) for i, r in enumerate(snap.rows)}
    orders = []

    def transport(request):
        endpoint = request.url.path.split("/")[-1]
        if endpoint == "fundlimit":
            return httpx.Response(
                200, json={"availabelBalance": 30000, "collateralAmount": 0}
            )
        if endpoint == "quote":
            ids = json.loads(request.content)["NSE_EQ"]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "NSE_EQ": {
                            str(i): {
                                "last_trade_time": now.isoformat(),
                                "last_price": 100,
                                "depth": {
                                    "buy": [{"price": 99.95, "quantity": 500}],
                                    "sell": [{"price": 100.05, "quantity": 500}],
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
    paper.update(valid_sessions=60, reviews=3, forward_reviews=3)
    store.commit("paper", 0, paper, [])
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
        broker = LivePilot(
            store,
            DhanAccount(http, "test", "test"),
            {"account_id": "test", "engine": ENGINE},
            lambda: now,
        )
        await broker.cycle(now, session, snap, mapping)
        assert not orders
        switch(store, "live", now, cap=1000000, confirmed=True)
        await broker.cycle(now, session, snap, mapping)
        assert orders and all(
            o["orderType"] == "LIMIT" and o["productType"] == "CNC" for o in orders
        )
        assert sum(o["price"] * o["quantity"] for o in orders) <= 10000
        switch(store, "paper", now)
        before = len(orders)
        await broker.cycle(now, session, snap, mapping)
        assert len(orders) == before
