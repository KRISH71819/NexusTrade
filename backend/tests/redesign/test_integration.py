from datetime import date, timedelta
from fastapi.testclient import TestClient
import pytest

from nexus_next.api import create_app
from nexus_next.journal import Event
from nexus_next.research.audit import seal
from nexus_next.research.backup import export, verify
from nexus_next.research.replay import demo_packets, replay, example_quotes
from nexus_next.research.scorecard import compare
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore
from nexus_next.worker import PortfolioWorker


def test_saved_replay_to_public_entrypoint_and_restoration(tmp_path):
    path = tmp_path / "journal.db"
    store = SQLiteStore(path)
    packets = list(demo_packets())
    for packet in packets:
        if packet["snapshot"]:
            packet["snapshot"]["source"] = "Upstox"
    replay(PortfolioWorker(store), packets)
    day = date.fromisoformat(store.read("paper")[1]["last_close"])
    assert seal(store, "paper", day)["filled_orders"] == 20
    saved = tmp_path / "private.backup"
    export(store, saved)
    assert verify(saved)["restored_books"] == 2
    store.close()
    with TestClient(
        create_app(Settings(token="secret", sqlite=str(path), scheduler=False))
    ) as client:
        view = client.get(
            "/api/dashboard", headers={"Authorization": "Bearer secret"}
        ).json()
        assert len(view["fills"]) == 20 and len(view["state"]["positions"]) == 20
        assert view["session_audit"]["day"] == str(day)
        assert view["session_audit"]["cash_reconciled"]
        assert not view["session_audit"]["forward_observed"]
        assert view["state"]["valid_sessions"] == 0
        assert view["state"]["forward_reviews"] == 0
        assert "decision" not in view["review_events"][0]
        assert client.get("/api/decisions").status_code == 401
        headers = {"Authorization": "Bearer secret"}
        evidence = client.get("/api/decisions", headers=headers).json()
        trace = evidence["review"]["decision"]
        assert trace["eligible"] == len(evidence["ranked"])
        assert len([row for row in trace["rows"] if row["order_id"]]) == 20
        assert all(row["action"] == "buy" for row in trace["rows"])
        current = client.get("/api/decisions?at=current", headers=headers).json()
        assert current["review"] is None and current["snapshot"]["day"] == str(day)
        assert view["mode"] == "paper" and view["state"]["cash"] > 0


def test_risk_reduction_without_ai_or_dashboard(rig, inputs):
    _, _, tick, now = rig
    tick()
    filled = tick(2)
    before = {k: p["qty"] for k, p in filled["positions"].items()}
    at = now + timedelta(hours=1)
    quotes = {
        k: q.model_copy(
            update={"last": q.last * 0.75, "bid": q.bid * 0.75, "ask": q.ask * 0.75}
        )
        for k, q in example_quotes(inputs[2], at).items()
    }
    reduced = tick(3600, quotes=quotes)
    assert reduced["risk"] == "reduce_only" and set(reduced["orders"]) == set(before)
    assert all(o["side"] == "SELL" for o in reduced["orders"].values())


@pytest.mark.asyncio
async def test_documented_upstox_market_shapes():
    from nexus_next.pilot import probe

    assert (await probe(Settings(), None))["status"] == "awaiting_credentials"


def test_per_sector_cash_reserved_before_dispatch(rig, inputs):
    store, _, tick, _ = rig
    snap = inputs[1]
    rows = [
        r.model_copy(update={"member": r.member.model_copy(update={"sector": "same"})})
        for r in snap.rows
    ]
    state = tick(snapshot=snap.model_copy(update={"rows": rows}))
    assert (
        sum(o["qty"] * o["limit"] for o in state["orders"].values())
        <= state["equity"] * 0.25
    )
    trace = store.events("paper", "review")[0]["decision"]
    assert any("Sector headroom limited" in row["reason"] for row in trace["rows"])


def test_scorecard_aligns_dates_and_charges_extra_costs(rig):
    store, _, tick, now = rig
    book = tick()
    assert store.commit(
        "paper",
        store.read("paper")[0],
        book,
        [
            Event.make(
                "close",
                now + timedelta(days=i),
                day=str((now + timedelta(days=i)).date()),
                observed=True,
                equity=100_000 + 100 * i,
                fees=100 * i,
                invested=50_000,
            )
            for i in range(12)
        ],
    )
    reference = [
        {
            "date": str((now + timedelta(days=i)).date()),
            "tri": 1000 + i,
            "passive": 1000 + i,
        }
        for i in range(12)
    ]
    base = compare(store, reference)["paper"]
    stress = compare(store, reference, monthly_infra=1, cost_multiplier=1.5)["paper"]
    assert base["matched"] == 12 and base["status"] == "insufficient_evidence"
    assert stress["matched_period"]["return_pct"] < base["matched_period"]["return_pct"]
    assert (
        base["passive_exposure_matched"]["mean_daily_excess"]
        > base["passive"]["mean_daily_excess"]
    )
    current, book = store.read("paper")
    last_close = now + timedelta(days=11)
    assert store.commit(
        "paper",
        current,
        book,
        [
            Event.make(
                "close",
                last_close,
                day=str(last_close.date()),
                observed=True,
                forward_observed=True,
                equity=101_100,
                fees=1100,
                invested=50_000,
            )
        ],
    )
    forward = compare(store, reference)["paper"]
    assert forward["matched"] == forward["matched_forward"] == 1
    assert forward["observation_type"] == "forward"
