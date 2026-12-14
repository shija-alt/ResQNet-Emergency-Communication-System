"""Sync queued items to Firestore.

Guarantees
  * A row is marked SYNCED only after Firestore confirmed the commit.
  * Retries can never create a duplicate: every document has a stable ID and
    is written create-only; "already exists" is resolved by reading the
    current document and merging, never by overwriting.
  * A crash between "Firestore accepted" and "mark SYNCED" is harmless: the
    retry finds the documents already there and simply marks the row SYNCED.
  * Staff decisions are never overwritten: merges change only mesh fields,
    with an optimistic lock on the document's updateTime.
  * No internet -> rows stay PENDING with backoff; nothing is dropped.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass

from ..packet_parser import parse_chat
from ..schema import is_valid_sos_id
from . import mapper
from . import queue_store as qs
from .errors import (AlreadyExists, AuthConfigError, InvalidRequest, NotFound,
                     PermissionDenied, PreconditionFailed, TransientError, Unauthenticated)

log = logging.getLogger("resqnet.bridge.sync")

MAX_BACKOFF = 60.0
REJECTED_RETRY = 600.0      # rules refused: retry every 10 min (rules/account may get fixed)
AUTH_RETRY = 60.0
MERGE_ATTEMPTS = 3


class _Outcome:
    SYNCED = "SYNCED"
    WAITING = "WAITING"


@dataclass
class SyncState:
    """What the status page / log shows about Firebase. Only real observations."""
    last_success_at: float | None = None
    last_error: str | None = None
    last_error_at: float | None = None
    online: bool | None = None          # None = not tried yet
    auth_ok: bool | None = None
    network_backoff_until: float = 0.0


def backoff(attempts: int, base: float = 1.0, cap: float = MAX_BACKOFF) -> float:
    return min(cap, base * (2 ** min(attempts, 10))) * random.uniform(0.8, 1.2)


class Syncer:
    def __init__(self, store: qs.QueueStore, fs, *, clock=time.time,
                 node_status_interval: float = 30.0):
        self.store = store
        self.fs = fs
        self.clock = clock
        self.state = SyncState()
        self.node_status_interval = node_status_interval
        self._last_node_push = 0.0
        self._last_node_signature = None

    # ------------------------------------------------------------------ loop

    def run_once(self, limit: int = 50) -> dict:
        """Process due rows. Stops early when the network is down."""
        now = self.clock()
        stats = {"synced": 0, "waiting": 0, "retry": 0, "rejected": 0, "dead": 0}
        if now < self.state.network_backoff_until:
            return stats
        for row in self.store.due(now, limit):
            try:
                outcome = self.sync_row(row)
            except (TransientError, Unauthenticated) as e:
                delay = backoff(row.attempts)
                self.store.mark_retry(row.id, qs.PENDING, str(e), delay)
                self._went_offline(str(e), delay)
                stats["retry"] += 1
                break  # network/server problem: do not hammer it with the rest
            except AuthConfigError as e:
                self.store.mark_retry(row.id, qs.PENDING, f"bridge sign-in: {e}", AUTH_RETRY)
                self.state.auth_ok = False
                self._went_offline(f"bridge sign-in failed: {e}", AUTH_RETRY)
                stats["retry"] += 1
                break
            except PermissionDenied as e:
                self.store.mark_retry(row.id, qs.REJECTED, f"refused by Firestore rules: {e}",
                                      REJECTED_RETRY)
                log.error("Row %s (%s) REJECTED by Firestore rules: %s. Kept locally; "
                          "check the bridge account and deployed rules.", row.id, row.kind, e)
                self._online()
                stats["rejected"] += 1
                continue
            except (InvalidRequest, ValueError, TypeError) as e:
                self.store.mark_dead(row.id, f"{type(e).__name__}: {e}")
                log.error("Row %s (%s) moved to DEAD: %s", row.id, row.kind, e)
                stats["dead"] += 1
                continue
            except Exception as e:  # noqa: BLE001 - never lose the row, never crash the loop
                self.store.mark_dead(row.id, f"unexpected {type(e).__name__}: {e}")
                log.exception("Row %s (%s) moved to DEAD after unexpected error", row.id, row.kind)
                stats["dead"] += 1
                continue

            self._online()
            if outcome == _Outcome.SYNCED:
                stats["synced"] += 1
            else:
                stats["waiting"] += 1
        return stats

    def _online(self) -> None:
        if self.state.online is False:
            log.info("Firebase reachable again - syncing queued items")
        self.state.online = True
        self.state.auth_ok = True
        self.state.last_success_at = self.clock()
        self.state.network_backoff_until = 0.0

    def _went_offline(self, error: str, delay: float) -> None:
        if self.state.online is not False:
            counts = self.store.counts()
            log.warning("Firebase NOT reachable (%s). %d item(s) kept in the local queue; "
                        "retrying automatically.", error, counts[qs.PENDING])
        self.state.online = False
        self.state.last_error = error
        self.state.last_error_at = self.clock()
        self.state.network_backoff_until = self.clock() + delay

    # ------------------------------------------------------------------ rows

    def sync_row(self, row: qs.Row) -> str:
        if row.kind == "sos":
            return self._sync_sos(row)
        if row.kind == "chat":
            return self._sync_chat(row)
        if row.kind == "location":
            return self._sync_location(row)
        raise ValueError(f"unknown row kind {row.kind!r}")

    # -- SOS --------------------------------------------------------------

    def _sync_sos(self, row: qs.Row) -> str:
        sos_id = row.sos_id
        if not is_valid_sos_id(sos_id or ""):
            raise ValueError("SOS row without a valid SOS ID must not be synced")
        received = mapper.utc(row.received_at)
        doc = mapper.sos_request_doc(row.raw_message or "", session_id=row.session_id,
                                     mesh_user=row.mesh_user or "", received_at=received)
        if doc["sosId"] != sos_id:
            raise ValueError("SOS ID in text does not match the queued SOS ID")
        sess = mapper.mesh_session_doc(row.session_id, sos_id, row.mesh_user or "", received)
        req_path = mapper.sos_request_path(sos_id)
        sess_path = mapper.mesh_session_path(row.session_id)

        # Fast path: brand-new SOS -> record + session mapping in one atomic commit.
        delivery_path = mapper.mesh_delivery_path(sos_id)
        try:
            self.fs.commit([self.fs.create_write(req_path, doc),
                            self.fs.create_write(sess_path, sess),
                            self.fs.merge_write(delivery_path, mapper.mesh_delivery_bridge_doc(
                                sos_id, doc["mesh"]["sessionIds"], mapper.utc(self.clock())))])
            return self._sos_done(row, sos_id, "created")
        except AlreadyExists:
            pass

        # Something already exists: SOS retried over a new session, the phone's
        # report was linked by staff first, or our own earlier commit succeeded
        # but the bridge stopped before marking the row. Read and merge.
        for _ in range(MERGE_ATTEMPTS):
            existing_sess = self.fs.get(sess_path)
            if existing_sess is not None and existing_sess.fields.get("sosId") != sos_id:
                raise ValueError(
                    f"Gateway session {row.session_id} is already mapped to SOS "
                    f"#{existing_sess.fields.get('sosId')} (session number collision)")
            current = self.fs.get(req_path)
            writes = []
            notes: list[str] = []
            if current is None:
                writes.append(self.fs.create_write(req_path, doc))
                sessions = doc["mesh"]["sessionIds"]
            else:
                changes, mask, notes = mapper.merge_mesh_into_existing(
                    current.fields, doc, session_id=row.session_id, now=mapper.utc(self.clock()))
                if changes:
                    writes.append(self.fs.update_write(req_path, changes, mask,
                                                       update_time=current.update_time))
                # only when the session list changes (a replay writes nothing twice)
                sessions = (changes.get("mesh") or {}).get("sessionIds") or []
            # Keep the mesh sender's minimal document in step with the record (same commit).
            if sessions:
                writes.append(self.fs.merge_write(delivery_path, mapper.mesh_delivery_bridge_doc(
                    sos_id, sessions, mapper.utc(self.clock()))))
            if existing_sess is None:
                writes.append(self.fs.create_write(sess_path, sess))
            for n in notes:
                log.warning("SOS #%s: %s", sos_id, n)
            if not writes:
                return self._sos_done(row, sos_id, "already in Firestore")
            try:
                self.fs.commit(writes)
                return self._sos_done(row, sos_id, "merged")
            except (AlreadyExists, PreconditionFailed, NotFound):
                continue  # changed under us (e.g. staff update): read again
        raise TransientError(f"SOS #{sos_id} kept changing during merge; will retry")

    def _sos_done(self, row: qs.Row, sos_id: str, how: str) -> str:
        self.store.set_session_sos(row.session_id, sos_id, "sos_packet")
        self.store.mark_synced(row.id, sos_id=sos_id)
        woke = self.store.wake_waiting(row.session_id)
        log.info("SOS #%s synced to Firestore (%s, session %s)%s", sos_id, how, row.session_id,
                 f"; {woke} waiting item(s) released" if woke else "")
        return _Outcome.SYNCED

    # -- session lookup ---------------------------------------------------

    def _sos_for_session(self, row: qs.Row) -> str | None:
        sos_id = self.store.session_sos(row.session_id)
        if sos_id:
            return sos_id
        doc = self.fs.get(mapper.mesh_session_path(row.session_id))
        if doc is not None and is_valid_sos_id(doc.fields.get("sosId") or ""):
            self.store.set_session_sos(row.session_id, doc.fields["sosId"], "firestore")
            return doc.fields["sosId"]
        return None

    def _wait(self, row: qs.Row) -> str:
        delay = backoff(row.attempts, base=2.0, cap=300.0)
        self.store.mark_retry(row.id, qs.WAITING_SESSION,
                              f"SOS for Gateway session {row.session_id} not synced yet", delay)
        return _Outcome.WAITING

    # -- CHAT -------------------------------------------------------------

    def _sync_chat(self, row: qs.Row) -> str:
        sos_id = self._sos_for_session(row)
        if not sos_id:
            return self._wait(row)
        parsed = parse_chat(row.raw_message or "")
        doc_id, data = mapper.chat_message_doc(sos_id, parsed, session_id=row.session_id,
                                               mesh_message_id=row.mesh_message_id or 0,
                                               created_at=mapper.utc(row.received_at))
        path = mapper.message_path(sos_id, doc_id)
        try:
            self.fs.commit([self.fs.create_write(path, data)])
        except AlreadyExists:
            # The phone already stored this message (same [TAG]), or our own
            # earlier attempt did: only mark that it also arrived via the mesh.
            merge = mapper.chat_merge_fields(row.session_id, row.mesh_message_id or 0)
            self.fs.commit([self.fs.update_write(path, merge, list(merge))])
        self.store.mark_synced(row.id, sos_id=sos_id)
        log.info("CHAT %s for SOS #%s synced", doc_id, sos_id)
        return _Outcome.SYNCED

    # -- LOCATION ---------------------------------------------------------

    def _sync_location(self, row: qs.Row) -> str:
        sos_id = self._sos_for_session(row)
        if not sos_id:
            return self._wait(row)
        p = row.payload
        data = mapper.location_doc(sos_id, session_id=row.session_id, lat=p["lat"], lon=p["lon"],
                                   fix_at=mapper.utc(p["fixAt"]),
                                   observed_at=mapper.utc(row.observed_at))
        try:
            self.fs.commit([self.fs.create_write(mapper.location_path(sos_id, p["docId"]), data)])
        except AlreadyExists:
            pass  # same fix already stored
        self.store.mark_synced(row.id, sos_id=sos_id)
        log.debug("LOCATION %s for SOS #%s synced", p["docId"], sos_id)
        return _Outcome.SYNCED

    # ------------------------------------------------------------------ node 4

    def push_node_status(self, force: bool = False) -> bool:
        """Write nodes/node4 (latest state wins; not queued). Returns True if written."""
        uid = getattr(self.fs.auth, "uid", None)
        st = self.store.kv_get("node4_status")
        if not st:
            return False
        now = self.clock()
        signature = (st.get("last_poll_ok"), st.get("last_seen_at"))
        changed = signature[0] != (self._last_node_signature or (None,))[0]
        if not force and not changed and now - self._last_node_push < self.node_status_interval:
            return False
        if now < self.state.network_backoff_until:
            return False
        try:
            token_uid = uid or (self.fs.auth.token() and self.fs.auth.uid)
            doc = mapper.node4_doc(
                bridge_uid=token_uid,
                last_seen_at=mapper.utc(st["last_seen_at"]) if st.get("last_seen_at") else None,
                last_poll_at=mapper.utc(st["last_poll_at"]) if st.get("last_poll_at") else None,
                last_poll_ok=bool(st.get("last_poll_ok")), last_error=st.get("last_error"),
                now=mapper.utc(now))
            self.fs.commit([self.fs.set_write(mapper.node_path(), doc)])
        except (TransientError, Unauthenticated, AuthConfigError) as e:
            self._went_offline(str(e), backoff(1))
            return False
        except PermissionDenied as e:
            log.error("Node 4 status write refused by Firestore rules: %s", e)
            self._last_node_push = now
            return False
        self._last_node_push = now
        self._last_node_signature = signature
        self._online()
        return True
