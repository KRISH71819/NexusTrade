from datetime import datetime, timezone
import os
from urllib.parse import urlparse
from uuid import uuid4

from pymongo import MongoClient
import pytest

from nexus_next.data.archive import archive_bars, read_bars
from nexus_next.journal import Event
from nexus_next.research.backup import export, restore
from nexus_next.store import MongoStore, SQLiteStore


def test_overlapping_history_blocks_reused(rig, inputs):
    store = rig[0]
    bars = next(iter(inputs[2].values()))
    keys = archive_bars(store, bars)
    assert archive_bars(store, bars) == keys
    assert read_bars(store, keys) == bars


def seed_broker_state(store):
    now = datetime.now(timezone.utc)
    store.commit(
        "operator-mode",
        0,
        {"epoch": 7, "mode": "live", "cap": 50_000},
        [Event.make("mode", now, mode="live")],
    )
    store.commit("live-account", 0, {"ready": True, "at": now.isoformat()}, [])
    assert store.lease("dhan-worker", "original", 100, 3600)


def assert_disarmed(store):
    assert store.read("operator-mode")[1] == {"epoch": 8, "mode": "paper", "cap": 0}
    assert store.events("operator-mode", "mode")[0]["mode"] == "live"
    assert len(store.events("operator-mode", "restore_disarm")) == 1
    assert not store.read("live-account")[1]["ready"]
    assert store.lease("dhan-worker", "restored", 100, 30)


def test_sqlite_restore_disarms_copied_broker_state(tmp_path, rig):
    source = rig[0]
    seed_broker_state(source)
    backup, target = tmp_path / "original.backup", tmp_path / "new.db"
    export(source, backup)
    restore(backup, str(target))
    copied = SQLiteStore(target)
    try:
        assert_disarmed(copied)
        assert source.read("operator-mode")[1]["mode"] == "live"
        with pytest.raises(FileExistsError):
            restore(backup, str(target))
    finally:
        copied.close()


def test_mongo_crash_recovery_and_restore(tmp_path, monkeypatch):
    uri = os.getenv("NEXUS_QA_MONGO_URI")
    if not uri:
        pytest.skip("Set NEXUS_QA_MONGO_URI to an isolated local MongoDB instance")
    parsed = urlparse(uri)
    assert parsed.scheme == "mongodb" and parsed.hostname in {"127.0.0.1", "localhost"}
    assert "," not in parsed.netloc and not parsed.username

    suffix = uuid4().hex[:16]
    source, target = f"nexus_test_{suffix}", f"nexus_restore_{suffix}"
    monkeypatch.setenv("NEXUS_MONGO_URI", uri)
    monkeypatch.setenv("NEXUS_DATABASE", source)
    with MongoClient(uri, serverSelectionTimeoutMS=4000) as client:
        writer = MongoStore(uri, source)
        reader = MongoStore(uri, source)
        try:
            seed_broker_state(writer)
            event = Event.make("fill", datetime.now(timezone.utc), qty=3)

            def interrupted(_):
                raise ConnectionError(
                    "Simulate an interruption before publishing outbox"
                )

            with monkeypatch.context() as interrupt:
                interrupt.setattr(writer, "_flush", interrupted)
                with pytest.raises(ConnectionError):
                    writer.commit("paper", 0, {"cash": 42}, [event])
            assert reader.read("paper") == (1, {"cash": 42})
            assert reader.events("paper", "fill") == [{"at": event.at, "qty": 3}]
            assert not writer.commit("paper", 0, {"cash": 0}, [])
            writer.put("proof", {"id": 7})
            assert reader.get("proof") == {"id": 7}

            with monkeypatch.context() as interrupt:
                interrupt.setattr(writer, "_flush", interrupted)
                with pytest.raises(ConnectionError):
                    writer.commit("weekly", 0, {"cash": 98}, [event])
            backup = tmp_path / "mongo.backup"
            checksum = export(writer, backup)
            assert restore(backup, target) == {"restored": target, "sha256": checksum}
            with pytest.raises(FileExistsError):
                restore(backup, target)
            copied = MongoStore(uri, target)
            try:
                assert_disarmed(copied)
                assert copied.events("paper", "fill") == [{"at": event.at, "qty": 3}]
                assert copied.events("weekly", "fill") == [{"at": event.at, "qty": 3}]
                assert copied.get("proof") == {"id": 7}
                assert writer.read("operator-mode")[1]["mode"] == "live"
            finally:
                copied.close()
            client[target].restore_control.update_one(
                {"_id": "restore"}, {"$set": {"status": "restoring"}}
            )
            with pytest.raises(ValueError, match="restore destination is not ready"):
                MongoStore(uri, target)
        finally:
            reader.close()
            writer.close()
            client.drop_database(target)
            client.drop_database(source)
