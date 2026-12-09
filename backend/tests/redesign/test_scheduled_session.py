from datetime import timedelta

from nexus_next.risk import allocation_limits
from nexus_next.domain import utcstamp
from nexus_next.execution.costs import fees
from nexus_next.research.replay import example_quotes
from nexus_next.worker import PortfolioWorker


def test_allocation_fill_journal_and_repeated_tick(rig):
    store, _, tick, now = rig
    cold = tick(snapshot=None)
    assert cold["status"] == "incomplete_data" and not cold["formed"]
    planned = tick(2)
    assert planned["reviews"] == 1 and 0 < len(planned["orders"]) <= 20
    assert planned["cash"] == planned["initial"]
    filled = tick(5)
    fills = store.events("paper", "fill")
    assert fills and filled["positions"]
    expected = sum(t["price"] * t["qty"] + sum(t["fees"].values()) for t in fills)
    assert filled["cash"] == filled["initial"] - expected
    assert filled["equity"] == filled["cash"] + sum(
        p["mark"] * p["qty"] for p in filled["positions"].values()
    )
    assert filled["equity_mark"] == {
        "day": str(now.date()),
        "at": utcstamp(now + timedelta(seconds=5)),
        "fresh": True,
    }
    tick(5)
    assert store.events("paper", "fill") == fills
    assert (
        sum(p["qty"] * p["mark"] for p in filled["positions"].values())
        <= 0.95 * filled["initial"]
    )


def test_stale_depth_never_creates_order(rig, inputs):
    store, _, tick, now = rig
    book = tick(quotes=example_quotes(inputs[2], now - timedelta(seconds=21)))
    assert not book["orders"] and not book["formed"]
    assert not store.events("paper", "review")
    blockers = book["review_gate"]["quote_blockers"]
    missed = tick(30 * 60)
    assert blockers
    assert missed["review_gate"]["state"] == "missed"
    assert missed["review_gate"]["quote_blockers"] == blockers


def test_small_book_uses_affordable_candidates_and_holds_four_positions(rig, inputs):
    store, _, _, now = rig
    session, snap, history = inputs
    rows = [row.model_copy(update={"member": row.member.model_copy(update={"sector": str(row.rank)})}) for row in snap.rows]
    snap = snap.model_copy(update={"rows": rows})
    costly = rows[0].member.key
    quotes = example_quotes(history, now)
    quotes[costly] = quotes[costly].model_copy(update={"last": 3000, "bid": 2999, "ask": 3001})
    worker = PortfolioWorker(store, 1_000_000)
    planned = worker.tick("paper", session, snap, quotes, now)
    assert allocation_limits(planned) == (4, 237_500, 237_500)
    assert len(planned["orders"]) == 4 and costly not in planned["orders"]
    review = store.events("paper", "review")[0]["decision"]
    assert review["max_positions"] == 4 and review["entry_exclusions"][0]["key"] == costly
    later = now + timedelta(seconds=10)
    book = worker.tick("paper", session, snap, example_quotes(history, later), later)
    assert len(book["positions"]) == 4
    assert all(position["cost"] <= 237_500 for position in book["positions"].values())
    assert allocation_limits({"equity": 100_000_000}) == (20, 4_750_000, 5_000_000)


def test_expire_partial_and_no_backfill(rig):
    store, _, tick, _ = rig
    tick()
    partial = tick(1, quantity=8)
    assert all(o["remaining"] == o["qty"] - 2 for o in partial["orders"].values())
    done = tick(30 * 60)
    assert not done["orders"]
    assert all(f["qty"] == 2 for f in store.events("paper", "fill"))


def test_documented_delivery_charges():
    assert fees(459000, False) == {
        "brokerage": 0,
        "stt": 459,
        "exchange": 14,
        "sebi": 0,
        "stamp": 69,
        "dp": 0,
        "ipft": 0,
        "gst": 3,
    }
    assert fees(459000, True)["dp"] == 1250 and fees(459000, True, False)["dp"] == 0
