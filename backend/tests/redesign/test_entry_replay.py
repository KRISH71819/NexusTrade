from datetime import time, timedelta
from pathlib import Path

import pytest

from nexus_next.signals import adaptive


@pytest.fixture
def replay(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from tools import entry_replay
    return entry_replay


def test_confirmations_use_only_completed_bars_and_time_remaining(replay):
    row = {"prior_close": 100, "high": 100, "relative": 2}
    remaining = timedelta(minutes=30)
    for filters in replay.CASES.values():
        assert not replay.reject(filters, "breakout", row, {"sector": .001}, remaining)
    assert replay.reject(("fresh",), "breakout", {**row, "prior_close": 101}, {}, remaining)
    assert replay.reject(("sector",), "breakout", row, {"sector": 0}, remaining)
    assert replay.reject(("volume",), "breakout", {**row, "relative": 1.99}, {}, remaining)
    assert not replay.reject(("volume",), "pullback", {}, {}, remaining)
    assert replay.reject(("time",), "pullback", {}, {}, remaining - timedelta(seconds=1))


def test_entry_replay_isolates_cases_and_restores_original(replay, inputs, monkeypatch, tmp_path):
    from .test_adaptive import CAPITAL, quote, signal_inputs

    session, snapshot, _ = inputs
    at = session.closes - timedelta(minutes=55)
    key, prices, data = signal_inputs(inputs, at)
    data["rows"][key].update(prior_close=100.1, relative=1.7)
    data["swing"]["critical"] = {}

    def recorded(_directory):
        for seconds in (0, 3, 1500, 1504, 1900):
            now = at + timedelta(seconds=seconds)
            yield dict(now=now, session=session, snapshot=snapshot, prices=prices,
                       data=data, context=None, actions={}, auction=None, quotes={key: quote(now, 100.85)})

    monkeypatch.setattr(replay, "frames", recorded)
    monkeypatch.setattr(replay, "evaluate", lambda *args: data["swing"])
    original = adaptive.evaluate_entry
    cases = replay.compare(tmp_path, time(9, 15), CAPITAL)["cases"]
    assert cases["baseline"]["noon_entries"] == cases["baseline"]["stocks"] == 1
    assert cases["sector"] == cases["baseline"]
    for rule in ("fresh", "volume", "time", "volume_time", "fresh_sector"):
        assert cases[rule]["stocks"] == 0
    assert adaptive.evaluate_entry is original
    with pytest.raises(ValueError, match="Missing valid"):
        replay.compare(tmp_path, time(15, 6), CAPITAL)
    assert adaptive.evaluate_entry is original
