"""Local SQLite outbox for the mesh sender (same durability as the bridge).

One row per thing to deliver:
  reply:<firestore path>      a staff reply (r_XXXX)
  status:<sosId>:v<n>         one rescue status version

node_state  NEW -> POSTED (Node 4 accepted) -> ACKED (Gateway REPLY_ACK)
            FAILED (Node 4 gave up, retried later), NO_SESSION (no mesh
            session known yet), SUPERSEDED (newer status exists), DEAD.
fs_state    the meshDelivery value last written to Firestore.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

NEW, POSTED, ACKED, FAILED, NO_SESSION, SUPERSEDED, DEAD = (
    "NEW", "POSTED", "ACKED", "FAILED", "NO_SESSION", "SUPERSEDED", "DEAD")
OPEN_STATES = (NEW, POSTED, FAILED, NO_SESSION)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL CHECK (kind IN ('reply', 'status')),
    sos_id      TEXT NOT NULL,
    doc_path    TEXT,
    version     INTEGER,
    status      TEXT,
    text        TEXT NOT NULL,
    reply_id    INTEGER NOT NULL,
    sessions    TEXT NOT NULL,
    session_id  INTEGER,
    node_state  TEXT NOT NULL,
    fs_state    TEXT,
    detail      TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    next_at     REAL NOT NULL DEFAULT 0,
    posted_at   REAL,
    acked_at    REAL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS items_state ON items (node_state, next_at);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@dataclass
class Item:
    id: int
    key: str
    kind: str
    sos_id: str
    doc_path: str | None
    version: int | None
    status: str | None
    text: str
    reply_id: int
    sessions: list
    session_id: int | None
    node_state: str
    fs_state: str | None
    detail: str | None
    attempts: int
    next_at: float
    posted_at: float | None
    acked_at: float | None
    created_at: float


class SenderStore:
    def __init__(self, path, *, clock=time.time):
        self.clock = clock
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(_SCHEMA)

    def close(self):
        self.conn.close()

    @staticmethod
    def _item(r) -> Item:
        d = dict(r)
        d.pop("updated_at")
        d["sessions"] = json.loads(d["sessions"])
        return Item(**d)

    def add(self, *, key, kind, sos_id, text, reply_id, sessions, doc_path=None,
            version=None, status=None) -> bool:
        now = self.clock()
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO items (key, kind, sos_id, doc_path, version, status, text,"
            " reply_id, sessions, node_state, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, kind, sos_id, doc_path, version, status, text, reply_id,
             json.dumps(list(sessions)), NEW, now, now))
        return cur.rowcount == 1

    def get(self, key: str) -> Item | None:
        r = self.conn.execute("SELECT * FROM items WHERE key=?", (key,)).fetchone()
        return self._item(r) if r else None

    def exists(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM items WHERE key=?", (key,)).fetchone() is not None

    def update(self, item_id: int, **fields) -> None:
        if "sessions" in fields:
            fields["sessions"] = json.dumps(list(fields["sessions"]))
        fields["updated_at"] = self.clock()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE items SET {cols} WHERE id=?", (*fields.values(), item_id))

    def due(self, now: float | None = None) -> list[Item]:
        now = self.clock() if now is None else now
        rows = self.conn.execute(
            "SELECT * FROM items WHERE node_state IN (?,?,?) AND next_at <= ? ORDER BY id",
            (NEW, FAILED, NO_SESSION, now)).fetchall()
        return [self._item(r) for r in rows]

    def posted(self) -> list[Item]:
        rows = self.conn.execute("SELECT * FROM items WHERE node_state=? ORDER BY id",
                                 (POSTED,)).fetchall()
        return [self._item(r) for r in rows]

    def open_for_sos(self, sos_id: str) -> list[Item]:
        rows = self.conn.execute(
            "SELECT * FROM items WHERE sos_id=? AND node_state IN (?,?,?,?) ORDER BY id",
            (sos_id, *OPEN_STATES)).fetchall()
        return [self._item(r) for r in rows]

    def unpublished(self) -> list[Item]:
        rows = self.conn.execute("SELECT * FROM items ORDER BY id").fetchall()
        return [self._item(r) for r in rows]

    def latest_status_version(self, sos_id: str) -> int:
        r = self.conn.execute("SELECT MAX(version) FROM items WHERE kind='status' AND sos_id=?",
                              (sos_id,)).fetchone()[0]
        return r or 0

    def counts(self) -> dict:
        out = {s: 0 for s in (NEW, POSTED, ACKED, FAILED, NO_SESSION, SUPERSEDED, DEAD)}
        for r in self.conn.execute("SELECT node_state, COUNT(*) FROM items GROUP BY node_state"):
            out[r[0]] = r[1]
        return out

    def list(self, limit: int = 50) -> list[Item]:
        return [self._item(r) for r in self.conn.execute(
            "SELECT * FROM items ORDER BY id DESC LIMIT ?", (limit,))]

    def kv_get(self, key, default=None):
        r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, key, value):
        self.conn.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key)"
                          " DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
