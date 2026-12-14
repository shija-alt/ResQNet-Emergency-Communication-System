"""Persistent local queue (SQLite) - nothing received from Node 4 is lost.

Every packet is written here and committed to disk (journal WAL,
synchronous=FULL) BEFORE any network call is made. A row only becomes
SYNCED after Firestore has confirmed the write. Rows are never deleted.

Row status
  PENDING          waiting to be sent to Firestore (or retrying after an error)
  WAITING_SESSION  CHAT / LOCATION whose SOS (Gateway session) is not known yet
  HELD             kept locally only, never sent (e.g. SOS without an SOS ID)
  REJECTED         Firestore rules refused it; retried slowly (rules/account may be fixed)
  DEAD             unexpected/invalid request; kept, re-queue with the CLI
  SYNCED           confirmed by Firestore

Each thread opens its own QueueStore (SQLite connections are per thread).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

PENDING = "PENDING"
WAITING_SESSION = "WAITING_SESSION"
HELD = "HELD"
REJECTED = "REJECTED"
DEAD = "DEAD"
SYNCED = "SYNCED"
STATUSES = (PENDING, WAITING_SESSION, HELD, REJECTED, DEAD, SYNCED)
RETRYABLE = (PENDING, WAITING_SESSION, REJECTED)

KINDS = ("sos", "chat", "location")

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT    NOT NULL CHECK (kind IN ('sos', 'chat', 'location')),
    dedupe_key      TEXT    NOT NULL UNIQUE,
    session_id      INTEGER NOT NULL,
    mesh_message_id INTEGER,
    sos_id          TEXT,
    mesh_user       TEXT,
    raw_message     TEXT,
    payload         TEXT    NOT NULL,
    received_at     REAL    NOT NULL,
    observed_at     REAL    NOT NULL,
    status          TEXT    NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL    NOT NULL DEFAULT 0,
    last_error      TEXT,
    synced_at       REAL,
    updated_at      REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_status_idx ON outbox (status, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS outbox_session_idx ON outbox (session_id);

CREATE TABLE IF NOT EXISTS malformed (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_hash   TEXT NOT NULL UNIQUE,
    raw        TEXT NOT NULL,
    reason     TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS session_map (
    session_id INTEGER PRIMARY KEY,
    sos_id     TEXT NOT NULL,
    source     TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS location_state (
    session_id INTEGER PRIMARY KEY,
    lat        REAL NOT NULL,
    lon        REAL NOT NULL,
    fix_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass
class Row:
    id: int
    kind: str
    dedupe_key: str
    session_id: int
    mesh_message_id: int | None
    sos_id: str | None
    mesh_user: str | None
    raw_message: str | None
    payload: dict
    received_at: float
    observed_at: float
    status: str
    attempts: int
    next_attempt_at: float
    last_error: str | None
    synced_at: float | None


class QueueStore:
    def __init__(self, path: str | os.PathLike, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(_SCHEMA)
        self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                          (str(SCHEMA_VERSION),))

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------- helpers

    def _tx(self):
        return _Tx(self.conn)

    @staticmethod
    def _row(r: sqlite3.Row) -> Row:
        d = dict(r)
        d.pop("updated_at", None)
        d["payload"] = json.loads(d["payload"])
        return Row(**d)

    # ------------------------------------------------------------- outbox

    def enqueue(self, *, kind: str, dedupe_key: str, session_id: int,
                mesh_message_id: int | None, sos_id: str | None, mesh_user: str | None,
                raw_message: str | None, payload: dict, received_at: float,
                status: str = PENDING, last_error: str | None = None,
                location_state: tuple[float, float, float] | None = None) -> bool:
        """Insert once. Returns False if this packet is already queued (duplicate).

        The row (and, for locations, the per-session "last fix" marker) are
        committed in one transaction, so a crash can never record the marker
        without the row.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        now = self.clock()
        with self._tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO outbox (kind, dedupe_key, session_id, mesh_message_id,"
                " sos_id, mesh_user, raw_message, payload, received_at, observed_at, status,"
                " last_error, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (kind, dedupe_key, session_id, mesh_message_id, sos_id, mesh_user, raw_message,
                 json.dumps(payload, sort_keys=True), received_at, now, status, last_error, now))
            inserted = cur.rowcount == 1
            if location_state is not None:
                lat, lon, fix_at = location_state
                c.execute("INSERT INTO location_state (session_id, lat, lon, fix_at) VALUES (?,?,?,?)"
                          " ON CONFLICT(session_id) DO UPDATE SET lat=excluded.lat,"
                          " lon=excluded.lon, fix_at=excluded.fix_at",
                          (session_id, lat, lon, fix_at))
        return inserted

    def exists(self, dedupe_key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM outbox WHERE dedupe_key=?",
                                 (dedupe_key,)).fetchone() is not None

    def get(self, row_id: int) -> Row | None:
        r = self.conn.execute("SELECT * FROM outbox WHERE id=?", (row_id,)).fetchone()
        return self._row(r) if r else None

    def by_key(self, dedupe_key: str) -> Row | None:
        r = self.conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (dedupe_key,)).fetchone()
        return self._row(r) if r else None

    def due(self, now: float | None = None, limit: int = 50) -> list[Row]:
        """Retryable rows whose backoff has expired, oldest first."""
        now = self.clock() if now is None else now
        rows = self.conn.execute(
            "SELECT * FROM outbox WHERE status IN (?,?,?) AND next_attempt_at <= ?"
            " ORDER BY id LIMIT ?", (*RETRYABLE, now, limit)).fetchall()
        return [self._row(r) for r in rows]

    def next_due_time(self) -> float | None:
        r = self.conn.execute("SELECT MIN(next_attempt_at) FROM outbox WHERE status IN (?,?,?)",
                              RETRYABLE).fetchone()
        return r[0]

    def mark_synced(self, row_id: int, *, sos_id: str | None = None) -> None:
        now = self.clock()
        with self._tx() as c:
            c.execute("UPDATE outbox SET status=?, synced_at=?, last_error=NULL, updated_at=?,"
                      " attempts=attempts+1, sos_id=COALESCE(?, sos_id) WHERE id=?",
                      (SYNCED, now, now, sos_id, row_id))

    def mark_retry(self, row_id: int, status: str, error: str, delay: float) -> None:
        if status not in RETRYABLE:
            raise ValueError(f"{status} is not a retryable status")
        now = self.clock()
        with self._tx() as c:
            c.execute("UPDATE outbox SET status=?, attempts=attempts+1, next_attempt_at=?,"
                      " last_error=?, updated_at=? WHERE id=?",
                      (status, now + max(0.0, delay), (error or "")[:500], now, row_id))

    def mark_dead(self, row_id: int, error: str) -> None:
        now = self.clock()
        with self._tx() as c:
            c.execute("UPDATE outbox SET status=?, attempts=attempts+1, last_error=?,"
                      " updated_at=? WHERE id=?", (DEAD, (error or "")[:500], now, row_id))

    def requeue(self, statuses: tuple[str, ...] = (DEAD, REJECTED)) -> int:
        """Manual re-queue (CLI). HELD and SYNCED rows are never touched."""
        bad = set(statuses) - {DEAD, REJECTED, WAITING_SESSION}
        if bad:
            raise ValueError(f"cannot re-queue {sorted(bad)}")
        now = self.clock()
        with self._tx() as c:
            cur = c.execute(
                f"UPDATE outbox SET status=?, next_attempt_at=0, updated_at=?"
                f" WHERE status IN ({','.join('?' * len(statuses))})",
                (PENDING, now, *statuses))
            return cur.rowcount

    def wake_waiting(self, session_id: int) -> int:
        """A session became known: retry its waiting CHAT/LOCATION rows now."""
        with self._tx() as c:
            cur = c.execute("UPDATE outbox SET status=?, next_attempt_at=0 WHERE status=?"
                            " AND session_id=?", (PENDING, WAITING_SESSION, session_id))
            return cur.rowcount

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for r in self.conn.execute("SELECT status, COUNT(*) FROM outbox GROUP BY status"):
            out[r[0]] = r[1]
        out["MALFORMED"] = self.conn.execute("SELECT COUNT(*) FROM malformed").fetchone()[0]
        return out

    def list(self, status: str | None = None, limit: int = 50) -> list[Row]:
        if status:
            rows = self.conn.execute("SELECT * FROM outbox WHERE status=? ORDER BY id LIMIT ?",
                                     (status, limit))
        else:
            rows = self.conn.execute("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
        return [self._row(r) for r in rows]

    def oldest_unsynced_age(self) -> float | None:
        r = self.conn.execute("SELECT MIN(observed_at) FROM outbox WHERE status IN (?,?,?)",
                              RETRYABLE).fetchone()[0]
        return None if r is None else max(0.0, self.clock() - r)

    # ------------------------------------------------------------- malformed

    def add_malformed(self, raw_hash: str, raw: str, reason: str) -> bool:
        """Returns True the first time this exact malformed item is seen."""
        now = self.clock()
        with self._tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO malformed (raw_hash, raw, reason, first_seen,"
                            " last_seen) VALUES (?,?,?,?,?)",
                            (raw_hash, raw[:2000], reason[:300], now, now))
            if cur.rowcount == 1:
                return True
            c.execute("UPDATE malformed SET last_seen=?, seen_count=seen_count+1 WHERE raw_hash=?",
                      (now, raw_hash))
            return False

    def list_malformed(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT raw, reason, first_seen, seen_count FROM malformed ORDER BY id DESC LIMIT ?",
            (limit,))]

    # ------------------------------------------------------------- sessions

    def session_sos(self, session_id: int) -> str | None:
        r = self.conn.execute("SELECT sos_id FROM session_map WHERE session_id=?",
                              (session_id,)).fetchone()
        return r[0] if r else None

    def set_session_sos(self, session_id: int, sos_id: str, source: str) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO session_map (session_id, sos_id, source, updated_at)"
                      " VALUES (?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET"
                      " sos_id=excluded.sos_id, source=excluded.source,"
                      " updated_at=excluded.updated_at",
                      (session_id, sos_id, source, self.clock()))

    def location_state(self, session_id: int) -> tuple[float, float, float] | None:
        r = self.conn.execute("SELECT lat, lon, fix_at FROM location_state WHERE session_id=?",
                              (session_id,)).fetchone()
        return (r[0], r[1], r[2]) if r else None

    # ------------------------------------------------------------- kv

    def kv_get(self, key: str, default=None):
        r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, key: str, value) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key)"
                      " DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def integrity_ok(self) -> bool:
        return self.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


class _Tx:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
