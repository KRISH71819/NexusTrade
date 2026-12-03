"""Portable book backup/checksum and isolated recovery verification. No production writes."""

import argparse
import base64
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import tempfile
from bson import json_util

from ..settings import Settings
from ..store import SQLiteStore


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


def restore(path, target):
    from uuid import uuid4
    from pymongo import MongoClient

    verify(path)
    digest, value = unpack(path)
    if value["engine"] == "sqlite":
        if not target:
            raise ValueError("Supply a new destination file with --target")
        with Path(target).open("xb") as output:
            output.write(base64.b64decode(value["database"], validate=True))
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
    destination = "nexus_restore_" + uuid4().hex[:16]
    with MongoClient(cfg.mongo, serverSelectionTimeoutMS=5000) as client:
        db = client[destination]
        for name, docs in collections.items():
            if docs:
                db[name].insert_many(docs)
            if db[name].count_documents({}) != len(docs):
                raise ValueError("Restored record count mismatch")
    return {"restored": destination, "sha256": digest}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("export", "verify", "restore"))
    p.add_argument("file", type=Path)
    p.add_argument(
        "--target",
        help="New SQLite destination. Mongo drills always use a fresh database.",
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
