from datetime import timedelta
from fastapi.testclient import TestClient
import pytest

from nexus_next.api import create_app
from nexus_next.journal import Event
from nexus_next.research.backup import export, verify
from nexus_next.research.replay import demo_packets, replay, example_quotes
from nexus_next.research.scorecard import compare
from nexus_next.settings import Settings
from nexus_next.store import SQLiteStore
from nexus_next.worker import PortfolioWorker


def test_saved_replay_to_public_entrypoint_and_restoration(tmp_path):
    path = tmp_path / "journal.db"
    store = SQLiteStore(path)
    replay(PortfolioWorker(store), demo_packets())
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
        assert view["state"]["valid_sessions"] == 0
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
    _, _, tick, _ = rig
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
