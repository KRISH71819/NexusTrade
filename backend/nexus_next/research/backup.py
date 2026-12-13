"""Portable book backup/checksum and isolated recovery verification. No production writes."""

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from bson import json_util

from ..journal import Event
from ..settings import Settings
from ..store import MongoStore, SQLiteStore


def export(store, destination):
    with destination.open("xb") as out:
        if isinstance(store, SQLiteStore):
            with tempfile.TemporaryDirectory() as temp:
                db = sqlite3.connect(str(Path(temp) / "snapshot.db"))
                try:
                    with store.lock:
                        store.db.backup(db)
                    db.execute("PRAGMA journal_mode=DELETE")
                    image = db.serialize()
                finally:
                    db.close()
            payload = {"engine": "sqlite", "database": base64.b64encode(image).decode()}
        else:
            # Run during a quiesced cutover. Include outboxes and immutable research artifacts.
            payload = {
                "engine": "mongo",
                "collections": {
                    c.name: list(c.find({}))
                    for c in (store.books, store.log, store.assets, store.leases)
                },
            }
        raw = json_util.dumps(payload).encode()
        digest = sha256(raw).hexdigest()
        out.write(
            json.dumps(
                {"sha256": digest, "body": base64.b64encode(raw).decode()}
            ).encode()
        )
    return digest


def unpack(path):
    envelope = json.loads(path.read_bytes())
    raw = base64.b64decode(envelope["body"], validate=True)
    if sha256(raw).hexdigest() != envelope["sha256"]:
        raise ValueError("Backup checksum mismatch")
    value = json_util.loads(raw)
    if value["engine"] not in {"sqlite", "mongo"}:
        raise ValueError("Unknown backup format")
    return envelope["sha256"], value


def verify(path):
    digest, value = unpack(path)
    if value["engine"] == "sqlite":
        db = sqlite3.connect(":memory:")
        try:
            db.deserialize(base64.b64decode(value["database"], validate=True))
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Database integrity check failed")
            return {
                "sha256": digest,
                "restored_books": db.execute("SELECT count(*) FROM books").fetchone()[
                    0
                ],
            }
        finally:
            db.close()
    return {
        "sha256": digest,
        "collections": {k: len(v) for k, v in value["collections"].items()},
        "restore": "Use a disposable Mongo database for the hosted restoration drill.",
    }


def disarm_restored_books(store):
    now = datetime.now(timezone.utc)
    for book, reset in (
        ("operator-mode", {"mode": "paper", "cap": 0}),
        ("live-account", {"ready": False, "controls": None, "reason": "Reconcile Dhan after restore"}),
        ("dhan-statements", {"state": "expired"}),
    ):
        revision, state = store.read(book)
        if not state:
            continue
        if book == "operator-mode":
            reset["epoch"] = state["epoch"] + 1
        if not store.commit(
            book, revision, reset, [Event.make("restore_disarm", now)]
        ):
            raise RuntimeError("Restore destination has an active writer")


def restore(path, target):
    from uuid import uuid4
    from pymongo import MongoClient

    verify(path)
    digest, value = unpack(path)
    if value["engine"] == "sqlite":
        if not target:
            raise ValueError("Supply a new destination file with --target")
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp) / "restore.db"
            stage.write_bytes(base64.b64decode(value["database"], validate=True))
            store = SQLiteStore(stage)
            try:
                with store.lock:
                    store.db.execute("DELETE FROM leases")
                disarm_restored_books(store)
                store.db.execute("PRAGMA journal_mode=DELETE")
            finally:
                store.close()
            with stage.open("rb") as source, Path(target).open("xb") as output:
                shutil.copyfileobj(source, output)
        return {"restored": target, "sha256": digest}
    cfg = Settings.load()
    if not cfg.mongo:
        raise ValueError("Configure the destination Mongo connection")
    collections = value["collections"]
    if set(collections) != {
        "next_books",
        "next_events",
        "next_artifacts",
        "next_leases",
    }:
        raise ValueError("Invalid collection set")
    destination = target or "nexus_restore_" + uuid4().hex[:16]
    if destination == cfg.database or not re.fullmatch(
        r"nexus_restore_[a-z0-9_]{1,40}", destination
    ):
        raise ValueError(
            "Mongo restoration requires a separate nexus_restore_ database"
        )
    with MongoClient(cfg.mongo, serverSelectionTimeoutMS=5000) as client:
        db = client[destination]
        if db.list_collection_names():
            raise FileExistsError("Restore destination must be empty")
        # Competing restore attempts for the same empty database share this unique marker.
        db.restore_control.insert_one({"_id": "restore", "status": "restoring"})
        for name, docs in collections.items():
            if name == "next_leases":
                continue
            if docs:
                db[name].insert_many(docs)
            if db[name].count_documents({}) != len(docs):
                raise ValueError("Restored record count mismatch")
        store = MongoStore(cfg.mongo, destination, restoring=True)
        try:
            disarm_restored_books(store)
        finally:
            store.close()
        db.restore_control.update_one({"_id": "restore"}, {"$set": {"status": "ready"}})
    return {"restored": destination, "sha256": digest}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("export", "verify", "restore"))
    p.add_argument("file", type=Path)
    p.add_argument(
        "--target",
        help="New SQLite file or an empty, dedicated nexus_restore_ Mongo database.",
    )
    opts = p.parse_args()
    if opts.action == "export":
        store = Settings.load().open_store()
        try:
            print(export(store, opts.file))
        finally:
            store.close()
    elif opts.action == "restore":
        print(json.dumps(restore(opts.file, opts.target)))
    else:
        print(json.dumps(verify(opts.file)))
