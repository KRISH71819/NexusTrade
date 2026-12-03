from datetime import timedelta

import pytest

from nexus_next.journal import new_book
from nexus_next.store import SQLiteStore


def test_two_writers_and_restart(tmp_path):
    path = tmp_path / "saved.db"
    a, b = SQLiteStore(path), SQLiteStore(path)
    try:
        state = new_book(10_000, "monthly")
        assert a.commit("paper", 0, state, [])
        assert not b.commit("paper", 0, state, [])
        assert a.lease("worker", "a", 100, 10) and not b.lease("worker", "b", 105, 10)
        assert b.lease("worker", "b", 110, 10)
    finally:
        a.close()
        b.close()
    recovered = SQLiteStore(path)
    assert recovered.read("paper") == (1, state)
    recovered.close()


def test_data_failure_after_submit_cannot_fill(rig):
    store, _, tick, _ = rig
    tick()
    state = tick(3, snapshot=None)
    assert not state["orders"] and not store.events("paper", "fill")


def test_holiday_and_out_of_order_ticks(rig, inputs):
    store, worker, tick, now = rig
    tick()
    version = store.read("paper")[0]
    worker.tick("paper", None, inputs[1], {}, now + timedelta(seconds=1))
    tick(-1)
    assert store.read("paper")[0] == version


def test_flat_manual_rearm_preserves_cash_and_overall_returns(rig):
    store, worker, _, now = rig
    state = new_book(100_000, "monthly")
    state.update(risk="reduce_only", cash=80_000, equity=80_000)
    store.commit("paper", 0, state, [])
    with pytest.raises(ValueError):
        worker.rearm("paper", now)
    worker.control("paper", "reduce_only", now)
    recovered = worker.rearm("paper", now)
    assert recovered["initial"] == 100_000 and recovered["equity"] == 80_000
    assert recovered["peak"] == 80_000 and recovered["risk"] == "normal"
    assert recovered["control"] == "reduce_only"
    assert store.events("paper", "risk_rearm")[0]["previous_peak"] == 100_000


def test_no_repeated_writes_after_close(rig, inputs):
    store, _, tick, now = rig
    close = inputs[0].closes + timedelta(minutes=60)
    seconds = int((close - now).total_seconds())
    tick(seconds)
    version = store.read("paper")[0]
    tick(seconds + 5)
    assert store.read("paper")[0] == version
    assert len(store.events("paper", "close")) == 1
