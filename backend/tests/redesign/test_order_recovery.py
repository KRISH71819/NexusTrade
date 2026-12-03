from datetime import timedelta
import httpx
import pytest

from nexus_next.data.dhan import DhanAccount
from nexus_next.execution.dhan import DhanExecution, available_budget


@pytest.mark.asyncio
async def test_broker_timeout_after_acceptance(rig, inputs):
    store, _, _, now = rig
    submitted = []

    def route(req):
        if req.method == "POST":
            import json

            submitted.append(json.loads(req.content))
            raise httpx.ReadTimeout("ambiguous")
        if req.url.path.endswith("orders"):
            return httpx.Response(
                200,
                json=[
                    {
                        "orderId": "a",
                        "orderStatus": "TRADED",
                        "correlationId": submitted[0]["correlationId"],
                    }
                ],
            )
        return httpx.Response(200, json=[{"orderId": "a", "exchangeTradeId": "fill-1"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        broker = DhanExecution(DhanAccount(http, "test", "test"), store)
        intent = {
            "qty": 1,
            "side": "BUY",
            "limit": 51000,
            "id": "x",
            "security_id": "1",
            "expires": (now + timedelta(minutes=5)).isoformat(),
        }
        with pytest.raises(httpx.ReadTimeout):
            await broker.submit(intent, now, armed=True, session=inputs[0])
        saved = await broker.submit(intent, now, armed=True, session=inputs[0])
        assert (
            len(submitted) == 1
            and saved["status"] == "TRADED"
            and list(saved["fills"]) == ["fill-1"]
        )
        assert available_budget(55000, 50000, 30000, 1000, 1200, 500) == 18800
