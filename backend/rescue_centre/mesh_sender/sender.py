"""Mesh sender engine.

Each cycle:
  discover  read open / recently changed mesh_delivery/{sosId} documents (least
            privilege: status, version, status note and session IDs only - never the
            SOS record itself); queue new status versions and staff replies whose
            meshDelivery is QUEUED.
  dispatch  POST each queued item to Node 4 /api/reply on the newest mesh
            session of that SOS (stable replyId, so re-posting never sends a
            second copy).
  track     read Node 4 /api/replies: ACKED = the Gateway sent a REPLY_ACK.
  publish   write the honest state back to Firestore (meshDelivery on the
            reply, user_notifications/{sosId} for status versions).

Nothing is ever reported as REACHED_GATEWAY without a REPLY_ACK, and nothing
claims the phone has read a message.
"""

from __future__ import annotations

import logging
import random
import time
import zlib

from ..bridge.errors import (AuthConfigError, NotFound, PermissionDenied, TransientError,
                             Unauthenticated)
from ..packet_parser import MESH_MESSAGE_MAX_BYTES, format_status_line, utf8_len
from ..schema import (MESH_DELIVERY, MESSAGES, SENDER_RESCUE, STATUSES, TERMINAL_STATUSES,
                      USER_NOTIFICATIONS, is_valid_sos_id)
from . import store as st
from .node4 import Node4Unavailable

log = logging.getLogger("resqnet.mesh_sender")

NON_TERMINAL = [s for s in STATUSES if s not in TERMINAL_STATUSES]
REPOST_IF_UNLISTED_AFTER = 30.0

WANT = {st.POSTED: "ACCEPTED_BY_RECEIVER", st.ACKED: "REACHED_GATEWAY", st.FAILED: "FAILED",
        st.NO_SESSION: "SESSION_UNAVAILABLE", st.DEAD: "FAILED"}


def backoff(attempts: int, base: float = 2.0, cap: float = 120.0) -> float:
    return min(cap, base * (2 ** min(attempts, 8))) * random.uniform(0.8, 1.2)


def sessions_of(fields: dict) -> list[int]:
    """Mesh sessions of an SOS, newest first (append-only lists).

    mesh_delivery shape: meshSessionIds / appSessionIds. The older sos_requests shape
    (mesh.sessionIds / app.sessionIds) is still understood (local adapter, old data)."""
    mesh = fields.get("meshSessionIds")
    if mesh is None:
        mesh = (fields.get("mesh") or {}).get("sessionIds") if isinstance(fields.get("mesh"), dict) else None
    app = fields.get("appSessionIds")
    if app is None:
        app = (fields.get("app") or {}).get("sessionIds") if isinstance(fields.get("app"), dict) else None
    seen: list[int] = []
    for src in (mesh or [], app or []):
        for s in src:
            if isinstance(s, int) and not isinstance(s, bool) and 0 < s <= 0xFFFFFFFF \
                    and s not in seen:
                seen.append(s)
    return list(reversed(seen))


class MeshSender:
    def __init__(self, store: st.SenderStore, fs, node4, *, clock=time.time,
                 discover_interval: float = 5.0, lookback_hours: float = 24.0,
                 min_gap: float = 0.0, sleep=time.sleep):
        self.store = store
        self.fs = fs
        self.node4 = node4
        self.clock = clock
        self.discover_interval = discover_interval
        self.lookback = lookback_hours * 3600
        self.min_gap = min_gap      # Node 4's web server is single-threaded
        self.sleep = sleep
        self._last_post = 0.0
        self._next_discover = 0.0
        self.firebase_ok: bool | None = None
        self.node4_ok: bool | None = None
        self.last_error: str | None = None

    # ------------------------------------------------------------------ loop

    def run_once(self) -> None:
        if self.clock() >= self._next_discover:
            self._next_discover = self.clock() + self.discover_interval
            self.discover()
        self.dispatch()
        self.track()
        self.publish()

    # ------------------------------------------------------------------ discover

    def _reply_id(self, key: str) -> int:
        salt = 0
        while True:
            rid = zlib.crc32(f"{key}#{salt}".encode()) & 0xFFFFFFFF
            if rid and not self.store.conn.execute(
                    "SELECT 1 FROM items WHERE reply_id=? AND key<>?", (rid, key)).fetchone():
                return rid
            salt += 1

    def discover(self) -> None:
        from datetime import datetime, timezone
        try:
            docs = {}
            for d in self.fs.run_query(MESH_DELIVERY, where=[("rescueStatus", "in", NON_TERMINAL)]):
                docs[d.path] = d
            since = datetime.fromtimestamp(self.clock() - self.lookback, tz=timezone.utc)
            for d in self.fs.run_query(MESH_DELIVERY, where=[("updatedAt", ">=", since)]):
                docs[d.path] = d
            for d in docs.values():
                self._discover_sos(d)
            self._discover_replies({d.path.split("/")[1]: d for d in docs.values()})
            self._firebase(True)
        except (TransientError, Unauthenticated, AuthConfigError, PermissionDenied) as e:
            self._firebase(False, f"{type(e).__name__}: {e}")

    def _discover_sos(self, doc) -> None:
        sos_id = doc.path.split("/")[1]
        if not is_valid_sos_id(sos_id):
            return
        f = doc.fields
        sessions = sessions_of(f)
        for it in self.store.open_for_sos(sos_id):
            if it.sessions != sessions:
                changes = {"sessions": sessions}
                if it.node_state == st.NO_SESSION and sessions:
                    changes["next_at"] = 0
                self.store.update(it.id, **changes)

        version, status = f.get("statusVersion"), f.get("rescueStatus")
        if isinstance(version, int) and version > 0 and status in STATUSES \
                and version > self.store.latest_status_version(sos_id):
            note = f.get("statusNote")
            self._queue_status(sos_id, version, status, sessions, note if isinstance(note, str) else None)

    def _discover_replies(self, known: dict) -> None:
        """One collection-group query for all waiting staff replies (instead of
        one query per SOS: keeps Firestore reads inside the free quota)."""
        for m in self.fs.run_query(MESSAGES, all_descendants=True, limit=50,
                                   where=[("senderRole", "==", SENDER_RESCUE),
                                          ("meshDelivery", "==", "QUEUED")]):
            parts = m.path.split("/")
            if len(parts) != 4 or not is_valid_sos_id(parts[1]):
                continue
            sos_id, msg_id = parts[1], parts[3]
            key = f"reply:{m.path}"
            if not msg_id.startswith("r_") or self.store.exists(key):
                continue
            sos = known.get(sos_id) or self.fs.get(f"{MESH_DELIVERY}/{sos_id}")
            sessions = sessions_of(sos.fields) if sos else []
            text = m.fields.get("text")
            ok = isinstance(text, str) and text.strip() and utf8_len(text) <= MESH_MESSAGE_MAX_BYTES
            self.store.add(key=key, kind="reply", sos_id=sos_id, doc_path=m.path,
                           text=text if isinstance(text, str) else "",
                           reply_id=self._reply_id(key), sessions=sessions)
            item = self.store.get(key)
            if not ok:
                self.store.update(item.id, node_state=st.DEAD,
                                  detail="reply text empty or longer than 63 bytes")
                log.error("Reply %s cannot be sent over the mesh (empty or > 63 bytes)", m.path)
            else:
                log.info("Reply %s queued for SOS #%s", msg_id, sos_id)

    def _queue_status(self, sos_id: str, version: int, status: str, sessions: list,
                      note: str | None = None) -> None:
        key = f"status:{sos_id}:v{version}"
        ms = self.fs.get(f"{USER_NOTIFICATIONS}/{sos_id}")
        done = (ms is not None and isinstance(ms.fields.get("version"), int)
                and ms.fields["version"] >= version
                and ms.fields.get("state") == "REACHED_GATEWAY")
        # The note (team name / rejection reason) comes from mesh_delivery.statusNote, which
        # the rules force to equal status_history/v{version}.note - no history read needed.
        text = format_status_line(sos_id, version, status, note)
        self.store.add(key=key, kind="status", sos_id=sos_id, version=version, status=status,
                       text=text, reply_id=self._reply_id(key), sessions=sessions)
        item = self.store.get(key)
        if done:  # already delivered before (e.g. local queue was reset)
            self.store.update(item.id, node_state=st.ACKED, fs_state="REACHED_GATEWAY")
        for old in self.store.open_for_sos(sos_id):
            if old.kind == "status" and (old.version or 0) < version:
                self.store.update(old.id, node_state=st.SUPERSEDED,
                                  detail=f"superseded by status v{version}")
        log.info("Status v%d %s queued for SOS #%s: %r", version, status, sos_id, text)

    # ------------------------------------------------------------------ dispatch

    def dispatch(self) -> None:
        now = self.clock()
        for it in self.store.due(now):
            if not it.sessions:
                self.store.update(it.id, node_state=st.NO_SESSION, next_at=now + 30,
                                  detail="no mesh session known for this SOS yet "
                                         "(SOS not received over the mesh)")
                continue
            session = it.sessions[0]
            wait = self._last_post + self.min_gap - self.clock()
            if 0 < wait <= self.min_gap:
                self.sleep(wait)
            self._last_post = self.clock()
            try:
                res = self.node4.post_reply(session, it.text, it.reply_id,
                                            allow_unknown_session=True)
            except Node4Unavailable as e:
                self.store.update(it.id, next_at=now + backoff(it.attempts),
                                  attempts=it.attempts + 1, detail=str(e)[:200])
                self._node4(False, str(e))
                break
            self._node4(True)
            if res.http_status == 200 and res.state == "ACKED":
                self.store.update(it.id, node_state=st.ACKED, session_id=session, acked_at=now,
                                  attempts=it.attempts + 1, detail="REPLY_ACK from Gateway")
            elif res.http_status == 200 and res.state in ("PENDING", "FAILED"):
                self.store.update(it.id, node_state=st.POSTED, session_id=session, posted_at=now,
                                  attempts=it.attempts + 1,
                                  detail="accepted by Node 4, waiting for Gateway REPLY_ACK")
            elif res.http_status == 404:
                self.store.update(it.id, node_state=st.NO_SESSION, next_at=now + 30,
                                  attempts=it.attempts + 1,
                                  detail="Node 4 does not know the session (old firmware?)")
            elif res.http_status == 400:
                self.store.update(it.id, node_state=st.DEAD, attempts=it.attempts + 1,
                                  detail=f"Node 4 refused: {res.error or 'bad request'}")
            else:
                self.store.update(it.id, node_state=st.FAILED, attempts=it.attempts + 1,
                                  next_at=now + backoff(it.attempts),
                                  detail=f"Node 4 HTTP {res.http_status}: {res.error or ''}"[:200])

    # ------------------------------------------------------------------ track

    def track(self) -> None:
        posted = self.store.posted()
        if not posted:
            return
        try:
            table = self.node4.replies()
        except Node4Unavailable as e:
            self._node4(False, str(e))
            return
        self._node4(True)
        now = self.clock()
        for it in posted:
            e = table.get((it.session_id, it.reply_id))
            if e is None:
                if now - (it.posted_at or now) > REPOST_IF_UNLISTED_AFTER:
                    self.store.update(it.id, node_state=st.NEW, next_at=0,
                                      detail="Node 4 no longer lists this reply (restarted?); "
                                             "sending again")
            elif e.get("state") == "ACKED":
                self.store.update(it.id, node_state=st.ACKED, acked_at=now,
                                  detail="REPLY_ACK from Gateway")
                log.info("%s for SOS #%s reached the Gateway", it.key, it.sos_id)
            elif e.get("state") == "FAILED":
                self.store.update(it.id, node_state=st.FAILED,
                                  next_at=now + backoff(it.attempts, base=10, cap=300),
                                  detail="Gateway did not confirm (no REPLY_ACK after 5 sends); "
                                         "will retry")
                log.warning("%s for SOS #%s: no REPLY_ACK from the Gateway", it.key, it.sos_id)

    # ------------------------------------------------------------------ publish

    def publish(self) -> None:
        for it in self.store.unpublished():
            want = WANT.get(it.node_state)
            if it.kind == "status" and it.node_state == st.NEW:
                want = "QUEUED"
            if want is None or want == it.fs_state:
                continue
            if it.kind == "status" and it.version != self.store.latest_status_version(it.sos_id):
                continue
            try:
                if it.kind == "reply":
                    data = {"meshDelivery": want,
                            "meshDeliveryNote": (it.detail or None) and it.detail[:200],
                            "meshSessionId": it.session_id, "meshReplyId": it.reply_id}
                    self.fs.commit([self.fs.update_now(it.doc_path, data, list(data),
                                                       ["meshDeliveryAt"])])
                else:
                    self.fs.commit([self.fs.with_server_time(
                        self.fs.set_write(f"{USER_NOTIFICATIONS}/{it.sos_id}", {
                            "sosId": it.sos_id, "version": it.version, "status": it.status,
                            "state": want, "sessionId": it.session_id, "replyId": it.reply_id,
                            "note": (it.detail or None) and it.detail[:200]}), ["at"])])
            except NotFound:
                self.store.update(it.id, fs_state=want, detail="Firestore document missing")
                continue
            except PermissionDenied as e:
                self._firebase(False, f"PermissionDenied: {e}")
                log.error("Firestore refused delivery update for %s: %s", it.key, e)
                continue
            except (TransientError, Unauthenticated, AuthConfigError) as e:
                self._firebase(False, f"{type(e).__name__}: {e}")
                return
            self.store.update(it.id, fs_state=want)
            self._firebase(True)

    # ------------------------------------------------------------------ health

    def _firebase(self, ok: bool, error: str | None = None) -> None:
        if ok and self.firebase_ok is False:
            log.info("Firebase reachable again")
        if not ok and self.firebase_ok is not False:
            log.warning("Firebase not reachable: %s", error)
        self.firebase_ok = ok
        if error:
            self.last_error = error

    def _node4(self, ok: bool, error: str | None = None) -> None:
        if ok and self.node4_ok is False:
            log.info("Node 4 reachable again")
        if not ok and self.node4_ok is not False:
            log.warning("Node 4 not reachable: %s", error)
        self.node4_ok = ok
        if error:
            self.last_error = error

    def status(self) -> dict:
        return {"items": self.store.counts(), "firebaseOk": self.firebase_ok,
                "node4Ok": self.node4_ok, "lastError": self.last_error}
