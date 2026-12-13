from datetime import timedelta
import pytest
from nexus_next.live import mode_state, readiness, switch
from nexus_next.journal import new_book
from nexus_next.policy import ADAPTIVE, implementation


def test_explicit_activation_and_unconditional_return(rig):
    store, _, _, now = rig
    book = new_book(100000, "monthly")
    assert book["valid_sessions"] == 0 and book["forward_reviews"] == 0
    store.commit("paper", 0, book, [])
    assert not readiness(store, now)[0]
    account = {"at": now.isoformat(), "ready": True, "cash": 320000, "open_orders": 0,
               "controls": {"kill": "inactive", "pnl": {"status": "inactive"}},
               "policy": ADAPTIVE, "build": implementation(), "account_key": "verified"}
    store.commit("live-account", 0, account, [])
    assert readiness(store, now)[0]
    with pytest.raises(ValueError):
        switch(store, "live", now, 10000, account_key="verified")
    with pytest.raises(ValueError):
        switch(store, "live", now, 10000, True, account_key="changed")
    with pytest.raises(ValueError):
        switch(store, "live", now, 320001, True, account_key="verified")
    assert switch(store, "live", now, 10000, True, account_key="verified")["cap"] == 10000
    assert not readiness(store, now + timedelta(minutes=2))[0]
    switch(store, "paper", now + timedelta(minutes=2))
    assert mode_state(store)[1]["mode"] == "paper"
    assert store.read("live-account")[1] == account
