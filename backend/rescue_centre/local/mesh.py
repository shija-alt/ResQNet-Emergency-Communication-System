"""Runs the existing v3 mesh sender from the local database.

MeshSender expects a Firestore-like store; LocalStore answers the few calls it
makes from SQLite instead. No network, no Firebase.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..bridge.firestore_rest import Document      # plain data class only
from ..schema import MESH_DELIVERY, MESSAGES, SOS_REQUESTS, USER_NOTIFICATIONS
from .db import LocalDB, sos_key


class LocalStore:
    def __init__(self, db: LocalDB, queue):
        self.db = db
        self.queue = queue

    def _sessions(self, sos_id: str) -> list[int]:
        out: list[int] = []
        for r in self.queue.conn.execute("SELECT session_id, raw_message FROM outbox"
                                         " WHERE kind='sos' ORDER BY id"):
            if sos_key(r["raw_message"], r["session_id"])[0] == sos_id and r["session_id"] not in out:
                out.append(r["session_id"])
        return out

    def _sos(self, r) -> Document:
        return Document(f"{SOS_REQUESTS}/{r['sos_id']}", {
            "rescueStatus": r["status"], "statusVersion": r["version"],
            "updatedAt": datetime.fromtimestamp(r["updated_at"], tz=timezone.utc),
            "mesh": {"sessionIds": self._sessions(r["sos_id"])}}, "")

    def _delivery(self, r) -> Document:
        """mesh_delivery shape (what MeshSender reads): status, version, note, sessions."""
        h = self.db.one("SELECT note FROM history WHERE sos_id=? AND version=?", r["sos_id"], r["version"])
        return Document(f"{MESH_DELIVERY}/{r['sos_id']}", {
            "sosId": r["sos_id"], "rescueStatus": r["status"], "statusVersion": r["version"],
            "statusNote": h["note"] if h else None,
            "updatedAt": datetime.fromtimestamp(r["updated_at"], tz=timezone.utc),
            "meshSessionIds": self._sessions(r["sos_id"])}, "")

    def run_query(self, collection, *, where=(), all_descendants=False, limit=None, **_):
        if collection in (SOS_REQUESTS, MESH_DELIVERY):
            rows = self.db.all("SELECT * FROM sos WHERE has_sos_id=1 AND version>0")
            f, op, value = where[0]
            if f == "rescueStatus":
                rows = [r for r in rows if r["status"] in value]
            else:
                rows = [r for r in rows if r["updated_at"] >= value.timestamp()]
            make = self._delivery if collection == MESH_DELIVERY else self._sos
            return [make(r) for r in rows]
        if collection == MESSAGES:
            return [Document(f"{SOS_REQUESTS}/{r['sos_id']}/{MESSAGES}/{r['id']}", {"text": r["text"]}, "")
                    for r in self.db.all("SELECT * FROM replies WHERE delivery='QUEUED'"
                                         " ORDER BY created_at LIMIT ?", limit or 50)]
        raise ValueError(collection)

    def get(self, path: str):
        p = path.split("/")
        if p[0] == MESH_DELIVERY and len(p) == 2:
            r = self.db.one("SELECT * FROM sos WHERE sos_id=?", p[1])
            return self._delivery(r) if r else None
        if p[0] == SOS_REQUESTS and len(p) == 2:
            r = self.db.one("SELECT * FROM sos WHERE sos_id=?", p[1])
            return self._sos(r) if r else None
        if p[0] == SOS_REQUESTS and len(p) == 4:
            r = self.db.one("SELECT note FROM history WHERE sos_id=? AND version=?", p[1], int(p[3][1:]))
            return Document(path, {"note": r["note"]}, "") if r else None
        if p[0] == USER_NOTIFICATIONS:
            r = self.db.one("SELECT version, state FROM notices WHERE sos_id=?", p[1])
            return Document(path, r, "") if r else None
        raise ValueError(path)

    def update_now(self, path, data, mask, server_time, **_):
        return ("reply", path, data)

    def set_write(self, path, data):
        return ("notice", path, data)

    @staticmethod
    def with_server_time(write, fields):
        return write

    def commit(self, writes):
        for kind, path, d in writes:
            p = path.split("/")
            if kind == "reply":
                self.db.set_reply_delivery(p[1], p[3], d["meshDelivery"], d.get("meshDeliveryNote"),
                                           d.get("meshSessionId"))
            else:
                self.db.set_notice(p[1], d["version"], d["status"], d["state"], d.get("note"),
                                   d.get("sessionId"))
