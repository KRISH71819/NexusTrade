"""Single-account, price-protected order transport for an explicitly enabled future live worker."""

from datetime import datetime
from hashlib import sha256

from ..journal import Event


def available_budget(
    cash, cap, managed_value, reserved_cash=0, cap_committed=0, fee_buffer=0
):
    spendable = max(0, cash - reserved_cash - fee_buffer)
    return (
        min(spendable, max(0, cap - managed_value - cap_committed))
        if cap > 0
        else spendable
    )


class DhanExecution:
    def __init__(self, account, store):
        self.account, self.store = account, store

    async def submit(self, intent, now, *, armed, session):
        if (
            not armed
            or not session.continuous(now)
            or now >= datetime.fromisoformat(intent["expires"])
        ):
            raise ValueError("Live route disarmed or outside execution window")
        if (
            intent["qty"] < 1
            or intent["limit"] <= 0
            or intent["side"] not in {"BUY", "SELL"}
        ):
            raise ValueError("Invalid protected order")
        ref = sha256(intent["id"].encode()).hexdigest()[:24]
        book = "dhan-intent/" + ref
        rev, existing = self.store.read(book)
        if existing is not None:
            return await self.recover(book, rev, existing, now)
        state = {"correlation": ref, "status": "unknown", "intent": intent}
        if not self.store.commit(
            book, 0, state, [Event.make("dispatch", now, correlation=ref)]
        ):
            raise RuntimeError("Concurrent live submission")
        payload = {
            "dhanClientId": self.account.client_id,
            "correlationId": ref,
            "transactionType": intent["side"],
            "exchangeSegment": "NSE_EQ",
            "productType": "CNC",
            "orderType": "LIMIT",
            "validity": "DAY",
            "securityId": str(intent["security_id"]),
            "quantity": intent["qty"],
            "price": intent["limit"] / 100,
        }
        # A timeout can mean accepted. The durable unknown state prevents blind resubmission.
        response = await self.account.http.post(
            "https://api.dhan.co/v2/orders", headers=self.account.headers, json=payload
        )
        response.raise_for_status()
        body = response.json()
        state.update(
            order_id=body["orderId"], status=body.get("orderStatus", "submitted")
        )
        self.store.commit(
            book, 1, state, [Event.make("ack", now, order_id=state["order_id"])]
        )
        return state

    async def cancel_expired(self, state, now):
        if (
            not state.get("order_id")
            or now < datetime.fromisoformat(state["intent"]["expires"])
            or state["status"] not in {"PENDING", "TRANSIT", "PART_TRADED"}
        ):
            return
        result = await self.account.http.delete(
            "https://api.dhan.co/v2/orders/" + str(state["order_id"]),
            headers=self.account.headers,
        )
        result.raise_for_status()

    async def recover(self, book, rev, state, now):
        orders = await self.account.read("orders")
        matches = [o for o in orders if o.get("correlationId") == state["correlation"]]
        if len(matches) == 1:
            row = matches[0]
            trades = await self.account.read("trades")
            fills = {
                str(t["exchangeTradeId"]): t
                for t in trades
                if str(t["orderId"]) == str(row["orderId"])
            }
            updated = {
                **state,
                "order_id": row["orderId"],
                "status": row["orderStatus"],
                "fills": fills,
                "filled_quantity": int(row["filledQty"])
                if row.get("filledQty") is not None
                else None,
            }
            if updated != state:
                self.store.commit(
                    book,
                    rev,
                    updated,
                    [Event.make("broker_reconcile", now, status=updated["status"])],
                )
            return updated
        return state
