from datetime import timedelta

import pytest

from nexus_next.research.replay import example, example_quotes
from nexus_next.store import SQLiteStore
from nexus_next.worker import PortfolioWorker


@pytest.fixture(scope="session")
def inputs():
    return example()


@pytest.fixture
def rig(inputs, tmp_path):
    session, snap, history = inputs
    store = SQLiteStore(tmp_path / "book.db")
    worker = PortfolioWorker(store)
    now = session.opens + timedelta(minutes=15)

    def tick(offset=0, *, snapshot=snap, quotes=None, name="paper", quantity=2000):
        at = now + timedelta(seconds=offset)
        return worker.tick(
            name,
            session,
            snapshot,
            example_quotes(history, at, quantity) if quotes is None else quotes,
            at,
        )

    yield store, worker, tick, now
    store.close()
