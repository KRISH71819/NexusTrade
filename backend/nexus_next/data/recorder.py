"""Private append-only market evidence. No account, auth or raw news in the tape."""

from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from threading import Lock
import time
from uuid import uuid4

from .phases import phase

SCHEMA = 1
MAX_BUFFERED = 260_000
COLUMNS = ("received", "sequence", "kind", "instrument", "phase", "exchange",
           "last", "bid", "ask", "bid_size", "ask_size", "lower", "upper", "detail")


def micros(at):
    if at.tzinfo is None:
        raise ValueError("Tape times require an offset")
    return round(at.timestamp() * 1_000_000)


def stamp(value):
    return datetime.fromtimestamp(value / 1_000_000, timezone.utc).isoformat()


def encode(rows):
    import pyarrow as pa
    import pyarrow.parquet as pq

    types = [pa.int64(), pa.int64(), pa.string(), pa.string(), pa.string(), pa.int64(),
             pa.float64(), pa.float64(), pa.float64(), pa.int64(), pa.int64(), pa.float64(),
             pa.float64(), pa.string()]
    table = pa.Table.from_arrays([pa.array(data, type=kind) for data, kind in zip(zip(*rows), types)],
                                 names=COLUMNS)
    buffer = pa.BufferOutputStream()
    pq.write_table(table, buffer, compression="zstd", compression_level=5,
                   use_dictionary=["kind", "instrument", "phase"])
    return buffer.getvalue().to_pybytes()


class Recorder:
    def __init__(self, root, hosted=False):
        self.root = Path(root) if root else None
        self.hosted = hosted
        self.rows = []
        self._write_lock = Lock()
        self._guard = Lock()
        self.sequence = 0
        self.session = None
        self.auction_keys = None
        self.last_write = time.monotonic()
        self.id = uuid4().hex
        self.counts = Counter()
        self.seen = {}
        self.status = {"state": "disabled" if not root else "waiting", "saved": 0, "dropped": 0}

    def prepare(self):
        if not self.root:
            return
        mounted = self.root.is_mount()
        if self.hosted and not mounted and Path("/proc/self/mountinfo").is_file():
            mounted = any(line.split()[4] == str(self.root) for line in Path("/proc/self/mountinfo").read_text().splitlines())
        if self.hosted and (not self.root.is_absolute() or not mounted):
            self.status["state"] = "mount unavailable"
            return
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # An empty mount directory can exist even when its remote storage is offline.
        # Persist and read a small account-free schema probe outside dated recordings.
        probe = self.root / f"_nexus_schema_{SCHEMA}.parquet"
        try:
            if not probe.exists():
                data = encode([(0, 0, "schema", "", "closed", None, None, None, None,
                                None, None, None, None, str(SCHEMA))])
                with probe.open("xb") as stream:
                    stream.write(data)
            import pyarrow.parquet as pq
            if tuple(pq.read_schema(probe).names) != COLUMNS:
                raise ValueError("Recording schema mismatch")
        except (ValueError, OSError):
            self.status["state"] = "storage unavailable"
            return
        self.status.update(state="ready", verified=True, schema=SCHEMA)

    def finalize(self, day, now, official):
        """Attach official marks even after a restart. Never synthesize missing session data."""
        if not self.status.get("verified") or str(official["day"]) != str(day):
            return False
        directory = self.root / str(day)
        if self.session and str(self.session.day) == str(day):
            self.flush()
        if not directory.is_dir() or not any(directory.glob("*.parquet")):
            return False
        body = json.dumps(official, allow_nan=False, separators=(",", ":"), sort_keys=True)
        # Object stores have no atomic rename. A separate content-addressed part
        # also keeps the previous close when a correction arrives later.
        fingerprint = sha256(body.encode()).hexdigest()
        if not any(directory.glob(f"*-official-{fingerprint}-*.parquet")):
            receipt = micros(now)
            data = encode([(receipt, 1, "official", "", "closed", None, None, None,
                            None, None, None, None, None, body)])
            path = directory / f"{receipt}-official-{fingerprint}-{sha256(data).hexdigest()}.parquet"
            with path.open("xb") as stream:
                stream.write(data)
            if path.stat().st_size != len(data):
                raise OSError("Incomplete official close")
        if self.session and str(self.session.day) == str(day):
            self.status["state"] = "finalized" if not self.status.get("dropped") else "incomplete"
        return True

    def resume_for_seal(self, session, now):
        """Restore persisted counters after the feed stops. Never recreate market events."""
        if (not self.status.get("verified") or self.session is not None
                or session.observing(now) or now < session.closes or self.rows):
            return False
        directory = self.root / str(session.day)
        if not directory.is_dir():
            return False
        import duckdb
        files = parts(directory)
        paths = [str(p) for p in files]
        with duckdb.connect(config={"threads": 2, "memory_limit": "512MB"}) as db:
            headers = db.execute("SELECT detail FROM read_parquet(?) WHERE kind='session'", [paths]).fetchall()
            if not headers or any(json.loads(raw) != session.model_dump(mode="json") for raw, in headers):
                raise ValueError("Inconsistent recording session")
            counts = dict(db.execute("SELECT kind,count(*) FROM read_parquet(?) GROUP BY kind", [paths]).fetchall())
            last, decision = db.execute("""SELECT max(received),max(received) FILTER (WHERE kind='decision')
                                          FROM read_parquet(?)""", [paths]).fetchone()
        if (counts.get("session_end") or counts.get("loss") or not decision or last > micros(now)
                or decision < micros(session.closes) - 60_000_000):
            return False
        size = sum(p.stat().st_size for p in files)
        if self.session is not None:
            return False
        self.session = session
        self.counts = Counter(counts)
        self.status.update(state="awaiting seal", day=str(session.day), saved=sum(counts.values()),
                           bytes=size, chunks=len(paths), counts=counts, last_saved=stamp(last))
        return True

    def begin(self, session, auction_keys=None, *, defer_pending=False):
        if not self.root or not self.status.get("verified"):
            return
        if self.session and self.session.day == session.day:
            return
        if self.session:
            if defer_pending:
                # The hosted worker drains the old buffer in a background job.
                # Never mix today's observations with an unsaved prior session.
                if self._write_lock.locked() or self.rows:
                    self.status["waiting_for"] = str(session.day)
                    return
            else:
                self.flush()
        self.session = session
        self.auction_keys = auction_keys
        self.status.pop("waiting_for", None)
        self.seen.clear()
        self.counts.clear()
        self.status.update(state="recording", day=str(session.day), saved=0, dropped=0,
                           bytes=0, chunks=0, counts={}, loss_marker=False)

    def _append(self, rows):
        if not rows:
            return
        with self._guard:
            if len(self.rows) + len(rows) > MAX_BUFFERED:
                self.status["dropped"] += len(rows)
                self.status["state"] = "incomplete"
                if not self.status.get("loss_marker"):
                    self.sequence += 1
                    self.rows.append((rows[0][0], self.sequence, "loss", "", "closed", None, None,
                                      None, None, None, None, None, None, "{}"))
                    self.status["loss_marker"] = True
                return
            self.rows.extend(rows)

    def market(self, now, quotes, index, bars=None):
        if not self.session or self.status.get("waiting_for"):
            return
        receipt = micros(now)
        rows = []
        for key, q in quotes.items():
            self.sequence += 1
            rows.append((receipt, self.sequence, "quote", key, phase(self.session, q.at, key, self.auction_keys),
                         micros(q.at), q.last, q.bid, q.ask, q.bid_size, q.ask_size, q.lower, q.upper, None))
        for key, (at, value) in index.items():
            self.sequence += 1
            rows.append((receipt, self.sequence, "index", key, phase(self.session, at, key, ()),
                         micros(at), value, None, None, None, None, None, None, None))
        for key, items in (bars or {}).items():
            for bar in items:
                if micros(bar.at) + 60_000_000 > receipt:
                    continue
                self.sequence += 1
                rows.append((receipt, self.sequence, "minute", key,
                             phase(self.session, bar.at, key, self.auction_keys), micros(bar.at), bar.close,
                             None, None, None, None, None, None, bar.model_dump_json()))
        self._append(rows)

    def note(self, now, kind, value=None, *, unique=False):
        if not self.session or self.status.get("waiting_for"):
            return
        body = json.dumps(value, default=lambda d: d.isoformat(), allow_nan=False,
                          sort_keys=True, separators=(",", ":")) if value is not None else None
        if unique and kind in self.seen and self.seen[kind] == body:
            return
        self.seen[kind] = body
        self.sequence += 1
        self._append([(micros(now), self.sequence, kind, "", phase(self.session, now, "", ()),
                       None, None, None, None, None, None, None, None, body)])

    @property
    def due(self):
        return bool(self.rows) and (bool(self.status.get("waiting_for")) or len(self.rows) >= 50_000
                                    or time.monotonic() - self.last_write >= 60)

    def flush(self):
        with self._write_lock:
            with self._guard:
                rows, self.rows = self.rows, []
            if not rows:
                return
            try:
                data = encode(rows)
                directory = self.root / str(self.session.day)
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                digest = sha256(data).hexdigest()
                target = directory / f"{rows[0][0]}-{self.id}-{rows[0][1]}-{digest}.parquet"
                # Content-addressed immutable parts work on object mounts without rename.
                if not target.exists():
                    with target.open("xb") as stream:
                        stream.write(data)
                if target.stat().st_size != len(data):
                    # Retry as a distinct part. A truncated object is always rejected on replay.
                    self.id = uuid4().hex
                    raise OSError("Incomplete recording")
            except Exception:
                with self._guard:
                    self.rows = rows + self.rows
                self.status["state"] = "write failed"
                raise
            self.last_write = time.monotonic()
            self.counts.update(row[2] for row in rows)
            self.status.update(state="incomplete" if self.status["dropped"] else "recording",
                               saved=self.status["saved"] + len(rows), counts=dict(self.counts),
                               bytes=self.status["bytes"] + len(data), last_saved=stamp(rows[-1][0]),
                               chunks=self.status["chunks"] + 1)


def parts(directory):
    """Verify byte integrity and order before a DuckDB scan, including after a restart."""
    files = sorted(Path(directory).glob("*.parquet"))
    if not files:
        raise ValueError("No private Parquet evidence found")
    for item in files:
        if sha256(item.read_bytes()).hexdigest() != item.stem.split("-")[-1]:
            raise ValueError("Recording checksum mismatch")
    return files


def read_events(directory):
    import duckdb

    with duckdb.connect(config={"threads": 2, "memory_limit": "512MB"}) as connection:
        previous = None
        for item in parts(directory):
            cursor = connection.execute("SELECT * FROM read_parquet(?) ORDER BY sequence", [str(item)])
            if tuple(c[0] for c in cursor.description) != COLUMNS:
                raise ValueError("Unexpected tape schema")
            while batch := cursor.fetchmany(4096):
                for row in batch:
                    if previous and row[0] < previous:
                        raise ValueError("Non-monotone receipt clock")
                    previous = row[0]
                    yield dict(zip(COLUMNS, row))
