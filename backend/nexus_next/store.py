"""Atomic per-book compare-and-swap with an append-only journal and isolated artifacts."""

from __future__ import annotations

from dataclasses import asdict
import json
import sqlite3
from threading import RLock
from uuid import uuid4

from .journal import Event


class SQLiteStore:
    def __init__(self, path):
        self.lock = RLock()
        self.db = sqlite3.connect(
            str(path), isolation_level=None, check_same_thread=False, timeout=10
        )
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS books(id TEXT PRIMARY KEY, rev INTEGER, state TEXT);
            CREATE TABLE IF NOT EXISTS events(book TEXT, rev INTEGER, seq INTEGER, kind TEXT,
                at TEXT, data TEXT, PRIMARY KEY(book,rev,seq));
            CREATE INDEX IF NOT EXISTS event_lookup ON events(book,kind,at);
            CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS leases(id TEXT PRIMARY KEY, owner TEXT, until_ts REAL);
        """)

    def read(self, book):
        with self.lock:
            row = self.db.execute(
                "SELECT rev,state FROM books WHERE id=?", (book,)
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else (0, None)

    def commit(self, book, rev, state, events: list[Event]):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                if self.read(book)[0] != rev:
                    self.db.rollback()
                    return False
                self.db.execute(
                    "INSERT OR REPLACE INTO books VALUES(?,?,?)",
                    (book, rev + 1, json.dumps(state, allow_nan=False)),
                )
                self.db.executemany(
                    "INSERT INTO events VALUES(?,?,?,?,?,?)",
                    [
                        (
                            book,
                            rev + 1,
                            i,
                            e.kind,
                            e.at,
                            json.dumps(e.data, allow_nan=False),
                        )
                        for i, e in enumerate(events)
                    ],
                )
                self.db.commit()
                return True
            except BaseException:
                self.db.rollback()
                raise

    def events(self, book, kind, limit=100):
        with self.lock:
            rows = self.db.execute(
                "SELECT at,data FROM events WHERE book=? AND kind=? "
                "ORDER BY rev DESC,seq DESC LIMIT ?",
                (book, kind, limit),
            ).fetchall()
        return [{**json.loads(r[1]), "at": r[0]} for r in rows]

    def event_page(self, book, kind, limit, before=None):
        cursor = "AND (rev,seq)<(?,?) " if before else ""
        with self.lock:
            rows = self.db.execute(
                "SELECT at,data,rev,seq FROM events WHERE book=? AND kind=? "
                + cursor + "ORDER BY rev DESC,seq DESC LIMIT ?",
                (book, kind, *(before or ()), limit + 1),
            ).fetchall()
        return page_result([(at, json.loads(data), rev, seq) for at, data, rev, seq in rows], limit)

    def signal_orders(self, book, ids):
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self.lock:
            rows = self.db.execute(
                f"SELECT kind,data FROM events WHERE book=? AND ((kind='fill' AND "
                f"json_extract(data,'$.order_id') IN ({placeholders})) OR (kind='order' AND "
                f"json_extract(data,'$.id') IN ({placeholders})))",
                (book, *ids, *ids),
            ).fetchall()
        return [(kind, json.loads(data)) for kind, data in rows]

    def read_many(self, names):
        with self.lock:
            return {name: self.read(name) for name in names}

    def event_groups(self, requests, omit=None):
        with self.lock:
            result = {}
            for key, (book, kind, limit) in requests.items():
                result[key] = self.events(book, kind, limit)
                for row in result[key]:
                    for field in (omit or {}).get(key, ()):
                        row.pop(field, None)
            return result

    def put(self, key, value):
        with self.lock:
            self.db.execute(
                "INSERT OR IGNORE INTO artifacts VALUES(?,?)", (key, json.dumps(value))
            )

    def get(self, key):
        with self.lock:
            row = self.db.execute(
                "SELECT data FROM artifacts WHERE id=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def get_many(self, keys):
        with self.lock:
            return {key: value for key in keys if (value := self.get(key)) is not None}

    def lease(self, name, owner, ts, ttl):
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO leases VALUES(?,?,?) ON CONFLICT(id) DO UPDATE "
                "SET owner=excluded.owner,until_ts=excluded.until_ts WHERE owner=? OR until_ts<=?",
                (name, owner, ts + ttl, owner, ts),
            )
        return cur.rowcount == 1

    def close(self):
        self.db.close()


class MongoStore:
    # Materialize each committed outbox before allowing the next revision.
    def __init__(self, uri, database, *, restoring=False):
        from pymongo import MongoClient
        from pymongo.write_concern import WriteConcern

        self.client = MongoClient(uri, serverSelectionTimeoutMS=4000, timeoutMS=8000)
        db = self.client.get_database(
            database, write_concern=WriteConcern(w="majority")
        )
        self.books, self.log = db.next_books, db.next_events
        self.assets, self.leases = db.next_artifacts, db.next_leases
        try:
            if database.startswith("nexus_restore_") and not restoring:
                marker = db.restore_control.find_one({"_id": "restore"})
                if not marker or marker["status"] != "ready":
                    raise ValueError("Mongo restore destination is not ready")
            self.log.create_index([("book", 1), ("kind", 1), ("rev", -1), ("seq", -1)])
        except Exception:
            self.client.close()
            raise

    def _flush(self, doc):
        for i, e in enumerate(doc.get("outbox", [])):
            key = f"{doc['_id']}/{doc['rev']}/{i}"
            self.log.update_one(
                {"_id": key},
                {
                    "$setOnInsert": {
                        **e,
                        "book": doc["_id"],
                        "rev": doc["rev"],
                        "seq": i,
                    }
                },
                upsert=True,
            )
        if "outbox" in doc:
            self.books.update_one(
                {"_id": doc["_id"], "rev": doc["rev"]}, {"$unset": {"outbox": 1}}
            )

    def read(self, book):
        doc = self.books.find_one({"_id": book})
        if doc is None:
            return 0, None
        self._flush(doc)
        return doc["rev"], doc["state"]

    def read_many(self, names):
        result = dict.fromkeys(names, (0, None))
        for doc in self.books.find({"_id": {"$in": list(result)}}):
            self._flush(doc)
            result[doc["_id"]] = doc["rev"], doc["state"]
        return result

    def commit(self, book, rev, state, events):
        from pymongo.errors import DuplicateKeyError

        doc = {"_id": book, "rev": rev + 1, "state": state}
        if events:
            doc["outbox"] = [asdict(e) for e in events]
        try:
            result = self.books.replace_one(
                {"_id": book, "rev": rev, "outbox": {"$exists": False}},
                doc,
                upsert=rev == 0,
            )
        except DuplicateKeyError:
            return False
        ok = result.matched_count == 1 or result.upserted_id is not None
        if ok:
            self._flush(doc)
        return ok

    def events(self, book, kind, limit=100):
        self.read(book)
        cursor = (
            self.log.find({"book": book, "kind": kind})
            .sort([("rev", -1), ("seq", -1)])
            .limit(limit)
        )
        return [{**e["data"], "at": e["at"]} for e in cursor]

    def event_page(self, book, kind, limit, before=None):
        self.read(book)
        query = {"book": book, "kind": kind}
        if before:
            query["$or"] = [{"rev": {"$lt": before[0]}}, {"rev": before[0], "seq": {"$lt": before[1]}}]
        cursor = self.log.find(query).sort([("rev", -1), ("seq", -1)]).limit(limit + 1)
        return page_result([(e["at"], e["data"], e["rev"], e["seq"]) for e in cursor], limit)

    def signal_orders(self, book, ids):
        if not ids:
            return []
        cursor = self.log.find({"book": book, "$or": [
            {"kind": "fill", "data.order_id": {"$in": list(ids)}},
            {"kind": "order", "data.id": {"$in": list(ids)}},
        ]}, {"kind": 1, "data": 1})
        return [(row["kind"], row["data"]) for row in cursor]

    def event_groups(self, requests, omit=None):
        if not requests:
            return {}
        # Recover any committed events before querying the indexed journal, just
        # as events() does for a single book.
        self.read_many({book for book, _, _ in requests.values()})
        pipelines = []
        for key, (book, kind, limit) in requests.items():
            stages = [
                {"$match": {"book": book, "kind": kind}},
                {"$sort": {"rev": -1, "seq": -1}},
                {"$limit": limit},
                {"$project": {
                    "_id": 0, "rev": 1, "seq": 1, "data": 1, "at": 1,
                    "group": {"$literal": key},
                }},
            ]
            fields = (omit or {}).get(key, ())
            if fields:
                stages.append({"$unset": [f"data.{field}" for field in fields]})
            pipelines.append(stages)
        pipeline = pipelines[0] + [
            {"$unionWith": {"coll": self.log.name, "pipeline": stages}}
            for stages in pipelines[1:]
        ]
        rows = {key: [] for key in requests}
        for doc in self.log.aggregate(pipeline):
            rows[doc["group"]].append(doc)
        return {
            key: [
                {**doc["data"], "at": doc["at"]}
                for doc in sorted(group, key=lambda doc: (doc["rev"], doc["seq"]), reverse=True)
            ]
            for key, group in rows.items()
        }

    def put(self, key, value):
        self.assets.update_one(
            {"_id": key}, {"$setOnInsert": {"value": value}}, upsert=True
        )

    def get(self, key):
        doc = self.assets.find_one({"_id": key})
        return doc["value"] if doc else None

    def get_many(self, keys):
        keys = list(keys)
        if not keys:
            return {}
        return {
            doc["_id"]: doc["value"]
            for doc in self.assets.find({"_id": {"$in": keys}})
        }

    def lease(self, name, owner, ts, ttl):
        from pymongo.errors import DuplicateKeyError

        try:
            result = self.leases.update_one(
                {"_id": name, "$or": [{"owner": owner}, {"until": {"$lte": ts}}]},
                {"$set": {"owner": owner, "until": ts + ttl}},
                upsert=True,
            )
            return bool(result.matched_count or result.upserted_id is not None)
        except DuplicateKeyError:
            return False

    def close(self):
        self.client.close()


def page_result(rows, limit):
    return {
        "items": [{**data, "at": at, "cursor": f"{rev}.{seq}"} for at, data, rev, seq in rows[:limit]],
        "next": f"{rows[limit - 1][2]}.{rows[limit - 1][3]}" if len(rows) > limit else None,
    }


def identity():
    return uuid4().hex
