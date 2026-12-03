from datetime import timedelta
from nexus_next.signals.price import build_snapshot


def test_future_bar_excluded(inputs):
    session, snap, histories = inputs
    first = next(iter(histories))
    raw = histories[first][-1]
    altered = {
        **histories,
        first: histories[first]
        + [
            raw.model_copy(
                update={"day": session.day, "close": 999999, "adjusted": 999999}
            )
        ],
    }
    result = build_snapshot(
        session.day,
        session.prior,
        snap.observed,
        [c.member for c in snap.rows],
        altered,
        histories[first],
        snap.source,
    )
    assert result.id == snap.id


def test_future_snapshot_and_missing_held_symbol_fail(rig, inputs):
    _, _, tick, now = rig
    snap = inputs[1]
    assert (
        tick(snapshot=snap.model_copy(update={"observed": now + timedelta(hours=1)}))[
            "status"
        ]
        == "incomplete_data"
    )
    assert snap.issues(inputs[0], now, {"missing"})


def test_no_quote_reuse_after_submission(rig, inputs):
    from nexus_next.research.replay import example_quotes

    store, _, tick, now = rig
    tick()
    tick(2, quotes=example_quotes(inputs[2], now))
    assert not store.events("paper", "fill")
