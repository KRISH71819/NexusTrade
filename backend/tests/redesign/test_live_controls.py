from datetime import timedelta
import pytest
from nexus_next.live import mode_state, readiness, switch
from nexus_next.journal import new_book


def test_explicit_activation_and_unconditional_return(rig):
    store, _, _, now = rig
    book = new_book(100000, "monthly")
    book.update(valid_sessions=60, reviews=3)
    store.commit("paper", 0, book, [])
    assert not readiness(store, now)[0]
    account = {"at": now.isoformat(), "ready": True, "cash": 320000, "open_orders": 0}
    store.commit("live-account", 0, account, [])
    assert not readiness(store, now)[0]
    book["forward_reviews"] = 3
    assert store.commit("paper", 1, book, [])
    with pytest.raises(ValueError):
        switch(store, "live", now, 10000)
    assert switch(store, "live", now, 10000, True)["cap"] == 10000
    assert not readiness(store, now + timedelta(minutes=2))[0]
    switch(store, "paper", now + timedelta(minutes=2))
    assert mode_state(store)[1]["mode"] == "paper"
    assert store.read("live-account")[1] == account
