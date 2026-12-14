"""Local database of the Rescue Centre: approvals, replies, activity log.

Received packets stay in the bridge's queue file (QueueStore). This file adds
what people decide about them. Nothing is ever deleted.

Rules enforced here (not only in the screens):
  * an SOS starts PENDING; only an operator can make it APPROVED or REJECTED,
    once, and an ESP32 ACK never changes it
  * before approval exactly one user message per SOS is accepted (INITIAL);
    every further one is kept but BLOCKED
  * replies are possible only while the SOS is APPROVED
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path

from .. import schema
from ..bridge import queue_store as qs
from ..packet_parser import CHAT_TEXT_MAX_BYTES, new_tag, parse_chat, parse_sos, parse_status_line, utf8_len

PENDING, APPROVED, REJECTED = "PENDING", "APPROVED", "REJECTED"
TEAM_ASSIGNED, RESOLVED, CANCELLED = schema.TEAM_ASSIGNED, schema.RESOLVED, schema.CANCELLED
INITIAL, CHAT, BLOCKED, DUPLICATE = "INITIAL", "CHAT", "BLOCKED", "DUPLICATE"
REASON_MAX = 200
NOTE_MAX = 200
# Statuses in which the user and the Rescue Centre can chat (approved, operation running).
CHAT_OPEN = (APPROVED, schema.TEAM_ASSIGNED, schema.RESCUE_DISPATCHED, schema.REACHED_LOCATION,
             schema.RESCUE_IN_PROGRESS)
ACTIVE, RELEASED = schema.ASSIGNMENT_ACTIVE, schema.ASSIGNMENT_RELEASED

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sos (
    sos_id TEXT PRIMARY KEY, has_sos_id INTEGER NOT NULL, mesh_user TEXT,
    status TEXT NOT NULL, version INTEGER NOT NULL, decided_by TEXT, decided_name TEXT,
    decided_at REAL, reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS history (
    sos_id TEXT NOT NULL, version INTEGER NOT NULL, previous TEXT, status TEXT NOT NULL,
    by_user TEXT NOT NULL, by_name TEXT NOT NULL, at REAL NOT NULL, note TEXT,
    PRIMARY KEY (sos_id, version));
CREATE TABLE IF NOT EXISTS user_messages (
    dedupe_key TEXT PRIMARY KEY, sos_id TEXT NOT NULL, tag TEXT, verdict TEXT NOT NULL,
    at REAL NOT NULL, read_by TEXT, read_at REAL);
CREATE TABLE IF NOT EXISTS replies (
    id TEXT NOT NULL, sos_id TEXT NOT NULL, text TEXT NOT NULL, by_user TEXT NOT NULL,
    by_name TEXT NOT NULL, created_at REAL NOT NULL, client_id TEXT UNIQUE,
    delivery TEXT NOT NULL, note TEXT, session_id INTEGER, delivery_at REAL,
    PRIMARY KEY (sos_id, id));
CREATE TABLE IF NOT EXISTS notices (
    sos_id TEXT PRIMARY KEY, version INTEGER NOT NULL, status TEXT NOT NULL,
    state TEXT NOT NULL, note TEXT, session_id INTEGER, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS routes (packet_key TEXT PRIMARY KEY, via TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS devices (
    node TEXT PRIMARY KEY, state TEXT NOT NULL, last_seen REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, at REAL NOT NULL,
    kind TEXT NOT NULL, sos_id TEXT, actor TEXT, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS teams (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, updated_by TEXT,
    cloud_at REAL);
CREATE TABLE IF NOT EXISTS personnel (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, phone TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '',
    team_id TEXT, availability TEXT NOT NULL, current_sos TEXT, current_assignment TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, updated_by TEXT, cloud_at REAL);
CREATE TABLE IF NOT EXISTS assignments (
    id TEXT PRIMARY KEY, sos_id TEXT NOT NULL, team_id TEXT NOT NULL, team_name TEXT NOT NULL,
    personnel TEXT NOT NULL, status TEXT NOT NULL, assigned_at REAL NOT NULL, assigned_by TEXT,
    assigned_name TEXT, released_at REAL, released_by TEXT, updated_at REAL NOT NULL, cloud_at REAL);
CREATE TABLE IF NOT EXISTS app_sos (
    sos_id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS app_messages (
    id TEXT NOT NULL, sos_id TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL,
    via_mesh INTEGER NOT NULL DEFAULT 0, read_by TEXT, read_at REAL, PRIMARY KEY (sos_id, id));
CREATE TABLE IF NOT EXISTS history_conflicts (
    sos_id TEXT NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL, by_user TEXT NOT NULL,
    by_name TEXT NOT NULL, at REAL NOT NULL, note TEXT, found_at REAL NOT NULL);
"""

# Columns added after the first release; added to existing files on open.
_COLUMNS = {
    "sos": {"origin": "TEXT NOT NULL DEFAULT 'mesh'", "cloud_version": "INTEGER NOT NULL DEFAULT 0",
            "assignment_id": "TEXT"},
    "history": {"origin": "TEXT NOT NULL DEFAULT 'local'"},
    "replies": {"cloud_state": "TEXT"},
}


class WorkflowError(Exception):
    """The action is not allowed now (shown to the operator)."""


class NotFoundError(WorkflowError):
    pass


def sos_key(raw_message: str | None, session_id: int) -> tuple[str, bool]:
    """(ID, real?). A packet without a valid SOS ID is shown under its session
    number; no SOS ID is made up."""
    p = parse_sos(raw_message or "")
    return (p.sos_id, True) if p.valid else (f"session-{session_id}", False)


class LocalDB:
    def __init__(self, path, *, clock=time.time):
        self.clock = clock
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(_SCHEMA)
        for table, cols in _COLUMNS.items():
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in cols.items():
                if name not in have:
                    try:
                        self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    except sqlite3.OperationalError as e:   # another connection added it first
                        if "duplicate column" not in str(e):
                            raise

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def _tx(self):
        return qs._Tx(self.conn)

    def one(self, sql, *args):
        r = self.conn.execute(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql, *args):
        return [dict(r) for r in self.conn.execute(sql, args)]

    def log(self, kind, text, *, sos_id=None, actor=None, key=None, at=None):
        self.conn.execute("INSERT OR IGNORE INTO activity (key, at, kind, sos_id, actor, text)"
                          " VALUES (?,?,?,?,?,?)",
                          (key, self.clock() if at is None else at, kind, sos_id, actor, text))

    # ------------------------------------------------------------- incoming

    def process(self, queue: qs.QueueStore) -> None:
        """Register new SOS and decide about new user messages, in the order
        Node 4 received them. Safe to call again at any time."""
        sessions: dict[int, str] = {}
        for r in queue.conn.execute("SELECT session_id, mesh_user, raw_message, received_at"
                                    " FROM outbox WHERE kind='sos' ORDER BY id"):
            key, real = sos_key(r["raw_message"], r["session_id"])
            sessions[r["session_id"]] = key
            with self._tx() as c:
                cur = c.execute("INSERT OR IGNORE INTO sos (sos_id, has_sos_id, mesh_user, status,"
                                " version, created_at, updated_at) VALUES (?,?,?,?,0,?,?)",
                                (key, int(real), r["mesh_user"], PENDING, r["received_at"],
                                 r["received_at"]))
                c.execute("UPDATE sos SET mesh_user=? WHERE sos_id=? AND mesh_user IS NULL",
                          (r["mesh_user"], key))
                if cur.rowcount:
                    self.log("sos", f"SOS received: {r['raw_message']}", sos_id=key,
                             actor=r["mesh_user"], key=f"sos:{key}", at=r["received_at"])

        known = {r[0] for r in self.conn.execute("SELECT dedupe_key FROM user_messages")}
        for r in queue.conn.execute("SELECT dedupe_key, session_id, mesh_user, raw_message,"
                                    " received_at FROM outbox WHERE kind='chat' ORDER BY id"):
            key = sessions.get(r["session_id"])
            if key is None or r["dedupe_key"] in known:
                continue
            self._judge(r, key)

    def _judge(self, r, key: str) -> None:
        tag = parse_chat(r["raw_message"] or "").tag
        with self._tx() as c:
            sos = c.execute("SELECT status, mesh_user FROM sos WHERE sos_id=?", (key,)).fetchone()
            prior = c.execute("SELECT tag, verdict FROM user_messages WHERE sos_id=?", (key,)).fetchall()
            if tag is not None and any(p["tag"] == tag for p in prior):
                verdict = DUPLICATE          # a retry of a message we already have
            elif r["mesh_user"] != sos["mesh_user"]:
                verdict = BLOCKED
            elif sos["status"] in CHAT_OPEN:
                verdict = CHAT
            elif sos["status"] == PENDING and not any(p["verdict"] == INITIAL for p in prior):
                verdict = INITIAL
            else:
                verdict = BLOCKED
            c.execute("INSERT OR IGNORE INTO user_messages (dedupe_key, sos_id, tag, verdict, at)"
                      " VALUES (?,?,?,?,?)", (r["dedupe_key"], key, tag, verdict, r["received_at"]))
            if verdict != DUPLICATE:
                text = {INITIAL: "Initial message received", CHAT: "User message received",
                        BLOCKED: f"User message not accepted (SOS is {sos['status'].lower()})"}[verdict]
                self.log("message", text, sos_id=key, actor=r["mesh_user"],
                         key=f"msg:{r['dedupe_key']}", at=r["received_at"])

    def note_routes(self, alerts) -> None:
        """Relay that delivered each packet (Node 4 firmware v3.1 only)."""
        for a in alerts if isinstance(alerts, list) else []:
            if isinstance(a, dict) and a.get("via") in ("main", "alt"):
                self.conn.execute("INSERT OR IGNORE INTO routes VALUES (?,?)",
                                  (f"pkt:{a.get('sessionId')}:{a.get('messageId')}", a["via"]))

    # ------------------------------------------------------------- decisions

    def decide(self, sos_id: str, status: str, user: dict, reason: str | None = None) -> None:
        """Approve or reject a PENDING SOS (the first decision)."""
        if status not in (APPROVED, REJECTED):
            raise WorkflowError("unknown decision")
        self.change_status(sos_id, status, user, note=reason)

    def change_status(self, sos_id: str, to: str, user: dict, *, note: str | None = None,
                      expected_version: int | None = None, team_id: str | None = None,
                      personnel_ids: list[str] | None = None, release: bool = False) -> int:
        """One step of the rescue workflow (schema.TRANSITIONS). Returns the new version.

        TEAM_ASSIGNED needs team_id + personnel_ids (all AVAILABLE). RESOLVED /
        CANCELLED close the active assignment; release=True makes its people
        AVAILABLE again. expected_version stops two operators overwriting each other.
        """
        if to not in schema.STATUSES or to == PENDING:
            raise WorkflowError(f"Unknown status {to!r}.")
        note = " ".join((note or "").split()) or None
        limit = REASON_MAX if to == REJECTED else NOTE_MAX
        if note and len(note) > limit:
            raise WorkflowError(f"The {'reason' if to == REJECTED else 'note'} is too long "
                                f"(max {limit} characters).")
        now = self.clock()
        with self._tx() as c:
            s = c.execute("SELECT * FROM sos WHERE sos_id=?", (sos_id,)).fetchone()
            if s is None:
                raise NotFoundError("This SOS does not exist.")
            if not s["has_sos_id"]:
                raise WorkflowError("This packet has no SOS ID, so the phone could not be told. "
                                    "It cannot be approved or rejected.")
            if s["status"] != PENDING and to in (APPROVED, REJECTED):
                raise WorkflowError(f"Already {s['status'].lower()} by {s['decided_name'] or 'another operator'}.")
            if expected_version is not None and expected_version != s["version"]:
                raise WorkflowError("Someone else changed this SOS just now. Check it again.")
            if not schema.can_transition(s["status"], to):
                raise WorkflowError(f"Not possible: {s['status']} -> {to}.")
            v = s["version"] + 1
            assignment_id = s["assignment_id"]
            if to == TEAM_ASSIGNED:
                assignment_id, note = self._assign(c, sos_id, team_id, personnel_ids or [], user, now)
            elif to in (RESOLVED, CANCELLED) and assignment_id:
                self._release(c, assignment_id, user, now, release)
            decided = to in (APPROVED, REJECTED)
            c.execute("UPDATE sos SET status=?, version=?, updated_at=?, assignment_id=?,"
                      " decided_by=CASE WHEN ? THEN ? ELSE decided_by END,"
                      " decided_name=CASE WHEN ? THEN ? ELSE decided_name END,"
                      " decided_at=CASE WHEN ? THEN ? ELSE decided_at END,"
                      " reason=CASE WHEN ? THEN ? ELSE reason END WHERE sos_id=?",
                      (to, v, now, assignment_id, decided, user["username"], decided, user["name"],
                       decided, now, to == REJECTED, note, sos_id))
            c.execute("INSERT INTO history (sos_id, version, previous, status, by_user, by_name, at, note)"
                      " VALUES (?,?,?,?,?,?,?,?)",
                      (sos_id, v, s["status"], to, user["username"], user["name"], now, note))
            label = {APPROVED: "Approved", REJECTED: "Rejected"}.get(to, f"Status {to}")
            self.log("decision", label + (f": {note}" if note else ""), sos_id=sos_id,
                     actor=user["name"], at=now)
        return v

    def _assign(self, c, sos_id, team_id, personnel_ids, user, now) -> tuple[str, str]:
        team = c.execute("SELECT * FROM teams WHERE id=?", (team_id,)).fetchone() if team_id else None
        if team is None or not team["active"]:
            raise WorkflowError("Select an active rescue team.")
        ids = list(dict.fromkeys(personnel_ids))
        if not 1 <= len(ids) <= schema.MAX_PERSONNEL_PER_ASSIGNMENT:
            raise WorkflowError(f"Select 1 to {schema.MAX_PERSONNEL_PER_ASSIGNMENT} people.")
        people = []
        for pid in ids:
            p = c.execute("SELECT * FROM personnel WHERE id=?", (pid,)).fetchone()
            if p is None:
                raise WorkflowError(f"Unknown person {pid}.")
            if p["availability"] != schema.AVAILABLE:
                raise WorkflowError(f"Not available: {p['name']} ({p['availability']}).")
            people.append({"id": p["id"], "name": p["name"], "phone": p["phone"], "role": p["role"]})
        aid = f"a_{sos_id}_{new_tag()}"
        c.execute("INSERT INTO assignments (id, sos_id, team_id, team_name, personnel, status, assigned_at,"
                  " assigned_by, assigned_name, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (aid, sos_id, team["id"], team["name"], json.dumps(people), ACTIVE, now,
                   user["username"], user["name"], now))
        for p in people:
            c.execute("UPDATE personnel SET availability=?, current_sos=?, current_assignment=?,"
                      " updated_at=?, updated_by=? WHERE id=?",
                      (schema.ASSIGNED, sos_id, aid, now, user["username"], p["id"]))
        return aid, team["name"]

    def _release(self, c, assignment_id, user, now, release_people: bool) -> None:
        c.execute("UPDATE assignments SET status=?, released_at=?, released_by=?, updated_at=?"
                  " WHERE id=? AND status=?", (RELEASED, now, user["username"], now, assignment_id, ACTIVE))
        if release_people:
            c.execute("UPDATE personnel SET availability=?, current_sos=NULL, current_assignment=NULL,"
                      " updated_at=?, updated_by=? WHERE current_assignment=? AND availability=?",
                      (schema.AVAILABLE, now, user["username"], assignment_id, schema.ASSIGNED))

    # ------------------------------------------------------------- teams / personnel

    def save_team(self, user: dict, name: str, description: str = "", active: bool = True,
                  team_id: str | None = None) -> str:
        name = " ".join((name or "").split())[:60]
        if not name:
            raise WorkflowError("Team name is required.")
        now = self.clock()
        with self._tx() as c:
            if team_id:
                if c.execute("UPDATE teams SET name=?, description=?, active=?, updated_at=?, updated_by=?"
                             " WHERE id=?", (name, (description or "")[:300], int(bool(active)), now,
                                             user["username"], team_id)).rowcount != 1:
                    raise NotFoundError("This team does not exist.")
                return team_id
            tid = team_id_from_name(name)
            if not tid:
                raise WorkflowError("Use letters or digits in the team name.")
            if c.execute("SELECT 1 FROM teams WHERE id=?", (tid,)).fetchone():
                raise WorkflowError(f'A team with the ID "{tid}" already exists.')
            c.execute("INSERT INTO teams (id, name, description, active, created_at, updated_at, updated_by)"
                      " VALUES (?,?,?,?,?,?,?)", (tid, name, (description or "")[:300], int(bool(active)),
                                                  now, now, user["username"]))
            self.log("team", f"Rescue team created: {name}", actor=user["name"], at=now)
            return tid

    def save_person(self, user: dict, *, person_id: str | None = None, name=None, phone=None, role=None,
                    team_id=None, availability=None, new_id: str | None = None) -> str:
        """Add a person (person_id None; optional new_id typed by the operator) or change one."""
        now = self.clock()
        if availability is not None and availability not in schema.MANUAL_AVAILABILITY:
            raise WorkflowError("Availability must be AVAILABLE, BUSY or UNAVAILABLE "
                                "(ASSIGNED is set only by a team assignment).")
        with self._tx() as c:
            if team_id and not c.execute("SELECT 1 FROM teams WHERE id=?", (team_id,)).fetchone():
                raise WorkflowError("Unknown team.")
            cur = c.execute("SELECT * FROM personnel WHERE id=?", (person_id,)).fetchone() if person_id else None
            if person_id and cur is None:
                raise NotFoundError("This person does not exist.")
            if cur is None:
                name = " ".join((name or "").split())[:60]
                if not name:
                    raise WorkflowError("Name is required.")
                pid = (new_id or "").strip() or f"p_{new_tag()}{new_tag()}".lower()
                if not re.match(r"^[A-Za-z0-9_-]{1,40}$", pid):
                    raise WorkflowError("Personnel ID: 1-40 letters, digits, - or _.")
                if c.execute("SELECT 1 FROM personnel WHERE id=?", (pid,)).fetchone():
                    raise WorkflowError(f"Personnel ID {pid} already exists.")
                c.execute("INSERT INTO personnel (id, name, phone, role, team_id, availability, created_at,"
                          " updated_at, updated_by) VALUES (?,?,?,?,?,?,?,?,?)",
                          (pid, name, (phone or "")[:30], (role or "")[:40], team_id or None,
                           availability or schema.AVAILABLE, now, now, user["username"]))
                return pid
            fields = {"name": " ".join((name or "").split())[:60] if name is not None else None,
                      "phone": (phone or "")[:30] if phone is not None else None,
                      "role": (role or "")[:40] if role is not None else None,
                      "team_id": team_id, "availability": availability}
            sets = {k: v for k, v in fields.items() if v is not None}
            if sets.get("team_id") == "":
                sets["team_id"] = None                                    # "" = no team
            if availability is not None and cur["availability"] == schema.ASSIGNED:
                sets.update(current_sos=None, current_assignment=None)   # manual release
            sets.update(updated_at=now, updated_by=user["username"])
            c.execute(f"UPDATE personnel SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                      (*sets.values(), person_id))
            return person_id

    def add_reply(self, sos_id: str, text: str, user: dict, client_id: str) -> str:
        text = (text or "").strip()
        if not text:
            raise WorkflowError("Type a message first.")
        if utf8_len(text) > CHAT_TEXT_MAX_BYTES:
            raise WorkflowError(f"Too long for the mesh ({CHAT_TEXT_MAX_BYTES} bytes).")
        if any(ord(ch) < 32 for ch in text):
            raise WorkflowError("Use one line of plain text.")
        if parse_status_line(text):
            raise WorkflowError("This text looks like a status command.")
        with self._tx() as c:
            done = c.execute("SELECT id, sos_id FROM replies WHERE client_id=?", (client_id,)).fetchone()
            if done:
                return done["id"]            # same click sent twice
            s = c.execute("SELECT status FROM sos WHERE sos_id=?", (sos_id,)).fetchone()
            if s is None:
                raise NotFoundError("This SOS does not exist.")
            if s["status"] in schema.TERMINAL_STATUSES:
                raise WorkflowError(f"Chat is closed: the SOS is {s['status'].lower()}.")
            if s["status"] not in CHAT_OPEN:
                raise WorkflowError("Chat is locked: the SOS is not approved.")
            taken = {r[0] for r in c.execute("SELECT id FROM replies WHERE sos_id=?", (sos_id,))}
            rid = f"r_{new_tag()}"
            while rid in taken:
                rid = f"r_{new_tag()}"
            c.execute("INSERT INTO replies (id, sos_id, text, by_user, by_name, created_at, client_id,"
                      " delivery) VALUES (?,?,?,?,?,?,?, 'QUEUED')",
                      (rid, sos_id, text, user["username"], user["name"], self.clock(), client_id))
            self.log("reply", "Operator reply saved for sending", sos_id=sos_id, actor=user["name"])
        return rid

    def mark_read(self, sos_id: str, user: dict) -> None:
        for table in ("user_messages", "app_messages"):
            self.conn.execute(f"UPDATE {table} SET read_by=?, read_at=? WHERE sos_id=? AND read_by IS NULL",
                              (user["username"], self.clock(), sos_id))

    # ------------------------------------------------------------- delivery results (mesh sender)

    def set_reply_delivery(self, sos_id, reply_id, state, note, session_id):
        cur = self.conn.execute("UPDATE replies SET delivery=?, note=?, session_id=?, delivery_at=?"
                                " WHERE sos_id=? AND id=? AND delivery<>?",
                                (state, note, session_id, self.clock(), sos_id, reply_id, state))
        if cur.rowcount:
            self.log("delivery", f"Reply: {DELIVERY_TEXT.get(state, state)}", sos_id=sos_id)

    def set_notice(self, sos_id, version, status, state, note, session_id):
        old = self.one("SELECT version, state FROM notices WHERE sos_id=?", sos_id)
        self.conn.execute("INSERT OR REPLACE INTO notices VALUES (?,?,?,?,?,?,?)",
                          (sos_id, version, status, state, note, session_id, self.clock()))
        if old is None or (old["version"], old["state"]) != (version, state):
            self.log("delivery", f"{status.title()} notice to phone: {DELIVERY_TEXT.get(state, state)}",
                     sos_id=sos_id)

    # ------------------------------------------------------------- data from the cloud (cloud_sync.py)

    def upsert_app_sos(self, sos_id: str, data: dict) -> bool:
        """An SOS the phone sent over the internet (cloud API -> Firestore).
        Same SOS ID as the mesh packet, so both paths give ONE record. True if new."""
        now = self.clock()
        first = data.get("firstSeenAt") or now
        with self._tx() as c:
            c.execute("INSERT OR REPLACE INTO app_sos VALUES (?,?,?)", (sos_id, json.dumps(data), now))
            cur = c.execute("INSERT OR IGNORE INTO sos (sos_id, has_sos_id, mesh_user, status, version,"
                            " created_at, updated_at, origin) VALUES (?,1,?,?,0,?,?,'app')",
                            (sos_id, data.get("meshUserId"), PENDING, first, now))
            c.execute("UPDATE sos SET mesh_user=? WHERE sos_id=? AND mesh_user IS NULL",
                      (data.get("meshUserId"), sos_id))
            if cur.rowcount:
                self.log("sos", "SOS received over the internet (phone app)", sos_id=sos_id,
                         actor=data.get("meshUserId"), key=f"sos:{sos_id}", at=first)
        return bool(cur.rowcount)

    def add_app_message(self, sos_id: str, msg_id: str, text: str, created_at: float,
                        via_mesh: bool = False) -> bool:
        cur = self.conn.execute("INSERT OR IGNORE INTO app_messages (id, sos_id, text, created_at, via_mesh)"
                                " VALUES (?,?,?,?,?)", (msg_id, sos_id, text[:500], created_at, int(via_mesh)))
        if cur.rowcount:
            self.log("message", "User message received over the internet", sos_id=sos_id,
                     key=f"app:{sos_id}:{msg_id}", at=created_at)
        return bool(cur.rowcount)

    def import_cloud_reply(self, sos_id, reply_id, text, by_uid, by_name, created_at, delivery) -> bool:
        """A reply typed in the Firebase-mode dashboard. If still QUEUED, this
        server sends it through Node 4 like its own replies."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO replies (id, sos_id, text, by_user, by_name, created_at, client_id,"
            " delivery, cloud_state) VALUES (?,?,?,?,?,?,?,?,?)",
            (reply_id, sos_id, text, by_uid or "cloud", by_name or "Rescue Centre (cloud)", created_at,
             f"cloud:{sos_id}:{reply_id}", delivery or "QUEUED", delivery or "QUEUED"))
        return bool(cur.rowcount)

    def replies_to_push(self) -> list[dict]:
        return self.all("SELECT * FROM replies WHERE cloud_state IS NULL OR cloud_state<>delivery")

    def mark_reply_pushed(self, sos_id, reply_id, state) -> None:
        self.conn.execute("UPDATE replies SET cloud_state=? WHERE sos_id=? AND id=?", (state, sos_id, reply_id))

    def status_to_push(self) -> list[dict]:
        return self.all("SELECT * FROM sos WHERE has_sos_id=1 AND version>cloud_version")

    def mark_status_pushed(self, sos_id: str, version: int) -> None:
        self.conn.execute("UPDATE sos SET cloud_version=MAX(cloud_version, ?) WHERE sos_id=?", (version, sos_id))

    def import_cloud_status(self, sos_id: str, *, status: str, version: int, entries: list[dict],
                            assignment_id: str | None) -> str:
        """Status changes made in Firestore (Firebase-mode dashboard).

        entries: its status_history docs (version, previousStatus, newStatus,
        changedBy, changedByName, changedAt as Unix time, note). If this server
        has changes the cloud has not got yet, the CLOUD wins: the local
        entries are moved to history_conflicts (kept, never deleted) and logged.
        Returns 'none' | 'applied' | 'conflict' | 'missing'.
        """
        if status not in schema.STATUSES:
            raise ValueError(f"unknown status {status!r}")
        now = self.clock()
        with self._tx() as c:
            s = c.execute("SELECT * FROM sos WHERE sos_id=?", (sos_id,)).fetchone()
            if s is None:
                return "missing"
            if version <= s["cloud_version"] or version <= 0:
                return "none"
            result = "applied"
            if s["version"] > s["cloud_version"]:
                result = "conflict"
                lost = c.execute("SELECT * FROM history WHERE sos_id=? AND version>?",
                                 (sos_id, s["cloud_version"])).fetchall()
                for h in lost:
                    c.execute("INSERT INTO history_conflicts VALUES (?,?,?,?,?,?,?,?)",
                              (sos_id, h["version"], h["status"], h["by_user"], h["by_name"], h["at"],
                               h["note"], now))
                    if h["status"] == TEAM_ASSIGNED and s["assignment_id"]:
                        self._release(c, s["assignment_id"], {"username": "sync"}, now, True)
                c.execute("DELETE FROM history WHERE sos_id=? AND version>?", (sos_id, s["cloud_version"]))
                self.log("conflict", "Changed in the cloud dashboard at the same time; the cloud decision "
                         f"was kept. Local change(s) {', '.join(h['status'] for h in lost)} saved as conflicts.",
                         sos_id=sos_id, at=now)
            for e in sorted(entries, key=lambda e: e["version"]):
                if e["version"] <= s["cloud_version"] or e["version"] > version:
                    continue
                c.execute("INSERT OR REPLACE INTO history (sos_id, version, previous, status, by_user, by_name,"
                          " at, note, origin) VALUES (?,?,?,?,?,?,?,?, 'cloud')",
                          (sos_id, e["version"], e.get("previousStatus"), e["newStatus"],
                           e.get("changedBy") or "cloud", e.get("changedByName") or "Rescue Centre (cloud)",
                           e.get("changedAt") or now, e.get("note")))
                if e["newStatus"] in (APPROVED, REJECTED):
                    c.execute("UPDATE sos SET decided_by=?, decided_name=?, decided_at=?, reason=? WHERE sos_id=?",
                              (e.get("changedBy"), e.get("changedByName") or "Rescue Centre (cloud)",
                               e.get("changedAt") or now,
                               e.get("note") if e["newStatus"] == REJECTED else None, sos_id))
            c.execute("UPDATE sos SET status=?, version=?, cloud_version=?, assignment_id=?, updated_at=?"
                      " WHERE sos_id=?", (status, version, version, assignment_id, now, sos_id))
            if result == "applied":
                self.log("decision", f"Status {status} (changed in the cloud dashboard)", sos_id=sos_id, at=now)
        return result

    def upsert_from_cloud(self, table: str, row: dict) -> bool:
        """Team / person / assignment from Firestore. Newer updated_at wins."""
        if table not in ("teams", "personnel", "assignments"):
            raise ValueError(table)
        old = self.one(f"SELECT updated_at FROM {table} WHERE id=?", row["id"])
        if old and old["updated_at"] >= row["updated_at"]:
            return False
        row = {**row, "cloud_at": row["updated_at"]}
        if old is None and "created_at" in _TABLE_COLS[table]:
            row.setdefault("created_at", row["updated_at"])
        cols = [k for k in row if k in _TABLE_COLS[table]]
        updates = ", ".join(f"{k}=excluded.{k}" for k in cols if k != "id")
        self.conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
                          f" ON CONFLICT(id) DO UPDATE SET {updates}", [row[k] for k in cols])
        return True

    def to_push(self, table: str) -> list[dict]:
        if table not in ("teams", "personnel", "assignments"):
            raise ValueError(table)
        return self.all(f"SELECT * FROM {table} WHERE cloud_at IS NULL OR updated_at>cloud_at")

    def mark_pushed(self, table: str, row_id: str, updated_at: float) -> None:
        if table not in ("teams", "personnel", "assignments"):
            raise ValueError(table)
        self.conn.execute(f"UPDATE {table} SET cloud_at=? WHERE id=?", (updated_at, row_id))

    # ------------------------------------------------------------- misc

    def kv_get(self, key, default=None):
        r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value)))


_TABLE_COLS = {
    "teams": ("id", "name", "description", "active", "created_at", "updated_at", "updated_by", "cloud_at"),
    "personnel": ("id", "name", "phone", "role", "team_id", "availability", "current_sos",
                  "current_assignment", "created_at", "updated_at", "updated_by", "cloud_at"),
    "assignments": ("id", "sos_id", "team_id", "team_name", "personnel", "status", "assigned_at",
                    "assigned_by", "assigned_name", "released_at", "released_by", "updated_at", "cloud_at"),
}


def team_id_from_name(name: str) -> str:
    """Same rule as teamIdFromName() in dashboard_web/js/model.js."""
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()))[:40]


DELIVERY_TEXT = {
    "QUEUED": "waiting to be sent", "ACCEPTED_BY_RECEIVER": "sent by Node 4",
    "REACHED_GATEWAY": "delivered to the Gateway", "FAILED": "not confirmed, will be retried",
    "SESSION_UNAVAILABLE": "no session known",
}
