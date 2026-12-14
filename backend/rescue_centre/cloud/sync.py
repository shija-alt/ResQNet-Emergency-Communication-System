"""Rescue Centre server <-> Firestore synchronisation (both directions).

Runs inside backend/live_server.py when RESQNET_CLOUD_SYNC=1. The laptop's
local database stays the working copy, so the Rescue Centre keeps working with
no internet; this thread catches up whenever Firestore is reachable.

  UP   mesh packets (SOS / chat / GPS)  -> the tested bridge Syncer (create-only, no duplicates)
       status changes + history          -> sos_requests/{id} + status_history/v{n}, version-checked
       replies + their mesh delivery     -> sos_requests/{id}/messages/r_XXXX
       teams, personnel, assignments     -> rescue_teams / rescue_personnel / rescue_assignments
       ESP32 node states                 -> nodes/node1..node4
       last status line sent to phone    -> user_notifications/{id}
  DOWN SOS sent by phones over internet  -> local record (same SOS ID = same record)
       status changes made in the Firebase-mode dashboard (cloud wins a conflict; the
       local change is kept in history_conflicts and logged)
       replies typed in the Firebase-mode dashboard (then sent through Node 4 here)
       user messages sent over the internet

Never deletes anything in Firestore.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from .. import schema
from ..bridge import queue_store as qs
from ..bridge.errors import (AlreadyExists, AuthConfigError, NotFound, PermissionDenied,
                             PreconditionFailed, TransientError, Unauthenticated)
from ..bridge.sync import Syncer, backoff
from ..local.db import LocalDB
from ..schema import MESSAGES, SOS_REQUESTS, STATUS_HISTORY, is_valid_sos_id

log = logging.getLogger("resqnet.cloud.sync")

PULL_OVERLAP = 120.0       # re-read this many seconds back (clock skew, late server timestamps)
PULL_LIMIT = 200
MIRROR_INTERVAL = 60.0     # full re-read of the (small) team collections
NODE_INTERVAL = 30.0
OFFLINE_ERRORS = (TransientError, Unauthenticated, AuthConfigError)


def ts(v) -> float | None:
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return None


def dt(t) -> datetime | None:
    return datetime.fromtimestamp(t, tz=timezone.utc) if isinstance(t, (int, float)) else None


def _json_safe(v):
    if isinstance(v, datetime):
        return ts(v)
    if isinstance(v, dict):
        return {k: _json_safe(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_json_safe(x) for x in v]
    return v


def _local(user: str | None) -> str | None:
    """Local usernames are marked so they never look like Firebase uids."""
    if not user:
        return None
    if user.startswith(("local:", "cloud", "sync", "rescue-centre")) or (len(user) == 28 and user.isalnum()):
        return user                       # already marked, or a Firebase uid (28 letters/digits)
    return f"local:{user}"


class CloudSync:
    def __init__(self, files, fs, *, nodes_fn=None, clock=time.time, interval: float = 5.0):
        self.files, self.fs, self.clock, self.interval = files, fs, clock, interval
        self.nodes_fn = nodes_fn            # () -> list of node dicts (local/network.py)
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="cloud-sync", daemon=True)
        self._last_mirror_pull = 0.0
        self._last_nodes = (0.0, None)
        self._fails = 0
        self.status = {"enabled": True, "online": None, "lastSuccessAt": None, "lastError": None,
                       "lastErrorAt": None, "pending": {}, "project": getattr(fs, "project_id", None)}

    # ------------------------------------------------------------------ thread

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.wake.set()
        self._thread.join(20)

    def _run(self) -> None:
        queue, db = qs.QueueStore(self.files.queue), LocalDB(self.files.centre)
        syncer = Syncer(queue, self.fs, clock=self.clock)
        try:
            while not self._stop.is_set():
                ok = self.run_once(queue, db, syncer)
                self._fails = 0 if ok else self._fails + 1
                self.wake.wait(self.interval if ok else min(60.0, backoff(self._fails, base=self.interval)))
                self.wake.clear()
        finally:
            queue.close()
            db.close()

    # ------------------------------------------------------------------ one round

    def run_once(self, queue: qs.QueueStore, db: LocalDB, syncer: Syncer) -> bool:
        try:
            syncer.run_once()
            if syncer.state.online is False and self.clock() < syncer.state.network_backoff_until:
                raise TransientError(syncer.state.last_error or "Firestore not reachable")
            self._mirror(db)
            self._pull(db)
            self._push_status(db)
            self._push_replies(db)
            self._push_notices(db)
            self._push_nodes()
        except OFFLINE_ERRORS as e:
            self._offline(f"{type(e).__name__}: {e}")
            return False
        except PermissionDenied as e:      # admin should never see this: wrong project / key
            self._offline(f"refused by Firestore: {e}")
            return False
        except Exception as e:  # noqa: BLE001 - keep the thread alive, data stays local
            log.exception("cloud sync round failed")
            self._offline(f"{type(e).__name__}: {e}")
            return False
        finally:
            self._count(queue, db)
        if self.status["online"] is not True:
            log.info("Firestore reachable - cloud copy is up to date")
            print(datetime.now().strftime("%H:%M:%S"), "Cloud sync: Firestore connected", flush=True)
        self.status.update(online=True, lastSuccessAt=self.clock(), lastError=None)
        return True

    def _offline(self, error: str) -> None:
        if self.status["online"] is not False:
            print(datetime.now().strftime("%H:%M:%S"),
                  f"Cloud sync: Firestore NOT reachable ({error[:120]}). Data is kept on this laptop "
                  "and uploaded automatically later.", flush=True)
        self.status.update(online=False, lastError=error[:300], lastErrorAt=self.clock())

    def _count(self, queue, db) -> None:
        try:
            c = queue.counts()
            self.status["pending"] = {
                "packets": c[qs.PENDING] + c[qs.WAITING_SESSION],
                "packetsRejected": c[qs.REJECTED] + c[qs.DEAD],
                "statusChanges": len(db.status_to_push()),
                "replies": len(db.replies_to_push()),
                "teamRecords": sum(len(db.to_push(t)) for t in ("teams", "personnel", "assignments")),
            }
        except Exception:  # noqa: BLE001 - status only
            log.debug("count failed", exc_info=True)

    # ------------------------------------------------------------------ teams / personnel / assignments

    _MAP = {"teams": "rescue_teams", "personnel": "rescue_personnel", "assignments": "rescue_assignments"}

    def _mirror(self, db: LocalDB) -> None:
        for table in ("teams", "personnel", "assignments"):
            for row in db.to_push(table):
                self.fs.commit([self.fs.merge_write(f"{self._MAP[table]}/{row['id']}", self._up(table, row))])
                db.mark_pushed(table, row["id"], row["updated_at"])
        if self.clock() - self._last_mirror_pull < MIRROR_INTERVAL:
            return
        for table, coll in self._MAP.items():
            for d in self.fs.run_query(coll, limit=1000):
                row = self._down(table, d.path.split("/")[-1], d.fields)
                if row and db.upsert_from_cloud(table, row):
                    log.info("%s %s updated from the cloud", table, row["id"])
        self._last_mirror_pull = self.clock()

    @staticmethod
    def _up(table: str, r: dict) -> dict:
        if table == "teams":
            return {"name": r["name"], "description": r["description"] or "", "active": bool(r["active"]),
                    "createdAt": dt(r["created_at"]), "updatedAt": dt(r["updated_at"]),
                    "updatedBy": _local(r["updated_by"])}
        if table == "personnel":
            return {"name": r["name"], "phone": r["phone"], "role": r["role"], "teamId": r["team_id"],
                    "availability": r["availability"], "currentSosId": r["current_sos"],
                    "currentAssignmentId": r["current_assignment"], "createdAt": dt(r["created_at"]),
                    "updatedAt": dt(r["updated_at"]), "updatedBy": _local(r["updated_by"])}
        people = json.loads(r["personnel"])
        return {"sosId": r["sos_id"], "teamId": r["team_id"], "teamName": r["team_name"],
                "personnelIds": [p["id"] for p in people], "personnel": people, "status": r["status"],
                "assignedAt": dt(r["assigned_at"]), "assignedBy": _local(r["assigned_by"]),
                "assignedByName": r["assigned_name"], "releasedAt": dt(r["released_at"]),
                "releasedBy": _local(r["released_by"]), "updatedAt": dt(r["updated_at"])}

    def _down(self, table: str, doc_id: str, f: dict) -> dict | None:
        stamp = max(filter(None, (ts(f.get("updatedAt")), ts(f.get("releasedAt")), ts(f.get("assignedAt")),
                                  ts(f.get("createdAt")))), default=None)
        if stamp is None:
            return None
        if table == "teams":
            if not f.get("name"):
                return None
            return {"id": doc_id, "name": f["name"], "description": f.get("description") or "",
                    "active": int(bool(f.get("active"))), "created_at": ts(f.get("createdAt")) or stamp,
                    "updated_at": stamp, "updated_by": f.get("updatedBy")}
        if table == "personnel":
            if not f.get("name") or f.get("availability") not in schema.AVAILABILITY:
                return None
            return {"id": doc_id, "name": f["name"], "phone": f.get("phone") or "", "role": f.get("role") or "",
                    "team_id": f.get("teamId"), "availability": f["availability"],
                    "current_sos": f.get("currentSosId"), "current_assignment": f.get("currentAssignmentId"),
                    "created_at": ts(f.get("createdAt")) or stamp, "updated_at": stamp,
                    "updated_by": f.get("updatedBy")}
        if not f.get("sosId") or not f.get("teamId"):
            return None
        return {"id": doc_id, "sos_id": f["sosId"], "team_id": f["teamId"], "team_name": f.get("teamName") or "",
                "personnel": json.dumps(f.get("personnel") or []), "status": f.get("status") or "ACTIVE",
                "assigned_at": ts(f.get("assignedAt")) or stamp, "assigned_by": f.get("assignedBy"),
                "assigned_name": f.get("assignedByName"), "released_at": ts(f.get("releasedAt")),
                "released_by": f.get("releasedBy"), "updated_at": stamp}

    # ------------------------------------------------------------------ DOWN: cloud -> laptop

    def _pull(self, db: LocalDB) -> None:
        since = db.kv_get("cloud_pull_at", 0.0) or 0.0
        start = dt(max(0.0, since - PULL_OVERLAP))
        docs = self.fs.run_query(SOS_REQUESTS, where=[("updatedAt", ">=", start)],
                                 order_by="updatedAt", limit=PULL_LIMIT)
        newest = since
        for d in docs:
            sid = d.path.split("/")[-1]
            f = d.fields
            newest = max(newest, ts(f.get("updatedAt")) or newest)
            if not is_valid_sos_id(sid):
                continue
            local = db.one("SELECT origin, cloud_version FROM sos WHERE sos_id=?", sid)
            if local is None or f.get("app"):
                if db.upsert_app_sos(sid, self._intake(f)):
                    log.info("SOS #%s received from the cloud (%s)", sid, "phone app" if f.get("app") else "cloud")
                local = db.one("SELECT origin, cloud_version FROM sos WHERE sos_id=?", sid)
            cv = f.get("statusVersion") if isinstance(f.get("statusVersion"), int) else 0
            if cv > local["cloud_version"] and f.get("rescueStatus") in schema.STATUSES:
                entries = [{**h.fields, "version": h.fields.get("version"), "changedAt": ts(h.fields.get("changedAt"))}
                           for h in self.fs.run_query(STATUS_HISTORY, parent=d.path)
                           if isinstance(h.fields.get("version"), int)]
                result = db.import_cloud_status(sid, status=f["rescueStatus"], version=cv, entries=entries,
                                                assignment_id=f.get("currentAssignmentId"))
                if result == "conflict":
                    log.warning("SOS #%s: changed in the cloud and here at the same time - cloud kept", sid)
            last_msg = ts((f.get("chat") or {}).get("lastMessageAt"))
            if last_msg is not None and last_msg >= since - PULL_OVERLAP:
                self._pull_messages(db, sid, d.path)
        if newest > since:
            db.kv_set("cloud_pull_at", newest)

    @staticmethod
    def _intake(f: dict) -> dict:
        loc = f.get("location") if isinstance(f.get("location"), dict) else None
        return _json_safe({
            "meshUserId": f.get("meshUserId"), "userName": (f.get("app") or {}).get("userName"),
            "category": f.get("category"), "simulated": bool(f.get("simulated")),
            "meshMessage": f.get("meshMessage"), "deviceCreatedAt": f.get("deviceCreatedAt"),
            "firstSeenAt": f.get("firstSeenAt"), "location": loc, "battery": f.get("battery"),
            "app": f.get("app"), "viaApp": bool(f.get("app")), "viaMesh": bool(f.get("mesh")),
            "ownerUid": f.get("ownerUid"), "initialMessage": (f.get("app") or {}).get("message"),
        })

    def _pull_messages(self, db: LocalDB, sid: str, path: str) -> None:
        for m in self.fs.run_query(MESSAGES, parent=path):
            mid, mf = m.path.split("/")[-1], m.fields
            created = ts(mf.get("createdAt")) or ts(mf.get("clientCreatedAt")) or self.clock()
            if mid.startswith("r_") and mf.get("senderRole") == schema.SENDER_RESCUE:
                if db.import_cloud_reply(sid, mid, mf.get("text") or "", mf.get("senderUid"),
                                         mf.get("senderName"), created, mf.get("meshDelivery")):
                    log.info("Reply %s for SOS #%s from the cloud dashboard", mid, sid)
            elif mf.get("senderRole") == schema.SENDER_USER and mf.get("viaApp") and mf.get("text"):
                db.add_app_message(sid, mid, mf["text"], created, bool(mf.get("viaMesh")))

    # ------------------------------------------------------------------ UP: laptop -> cloud

    def _push_status(self, db: LocalDB) -> None:
        for s in db.status_to_push():
            sid = s["sos_id"]
            path = f"{SOS_REQUESTS}/{sid}"
            doc = self.fs.get(path)
            if doc is None:
                continue                      # packet not uploaded yet: next round
            cv = doc.fields.get("statusVersion") if isinstance(doc.fields.get("statusVersion"), int) else 0
            if cv > s["cloud_version"]:
                continue                      # cloud changed too: the next pull resolves it (cloud wins)
            # Exactly the entries up to the version written below (an operator may be
            # changing the SOS right now; newer entries go in the next round).
            hist = db.all("SELECT * FROM history WHERE sos_id=? AND version>? AND version<=? ORDER BY version",
                          sid, cv, s["version"])
            if not hist or hist[0]["version"] != cv + 1 or hist[-1]["version"] != s["version"]:
                log.warning("SOS #%s: local history does not continue cloud version %s", sid, cv)
                continue
            last = hist[-1]
            fields = {"rescueStatus": s["status"], "statusVersion": s["version"],
                      "statusUpdatedAt": dt(last["at"]), "statusUpdatedBy": _local(last["by_user"])}
            for h in hist:
                fields.update(self._stamps(db, h))
            writes = [self.fs.update_now(path, {**fields, "updatedAt": None}, list(fields) + ["updatedAt"],
                                         ["updatedAt"], update_time=doc.update_time)]
            # mesh sender's minimal document (status + note of the newest version)
            writes.append(self.fs.merge_write(f"{schema.MESH_DELIVERY}/{sid}", {
                "sosId": sid, "rescueStatus": s["status"], "statusVersion": s["version"],
                "statusNote": last["note"], "updatedAt": dt(last["at"])}))
            for h in hist:
                writes.append(self.fs.create_write(f"{path}/{STATUS_HISTORY}/v{h['version']}", schema.status_history_entry(
                    sos_id=sid, version=h["version"], previous=h["previous"], new=h["status"],
                    changed_by=_local(h["by_user"]), changed_by_name=h["by_name"], changed_at=dt(h["at"]),
                    note=h["note"])))
            try:
                self.fs.commit(writes)
            except (PreconditionFailed, AlreadyExists, NotFound):
                continue                      # changed under us: re-read next round
            db.mark_status_pushed(sid, s["version"])
            log.info("SOS #%s status %s (v%s) saved in Firestore", sid, s["status"], s["version"])

    @staticmethod
    def _stamps(db: LocalDB, h: dict) -> dict:
        names = schema.STATUS_STAMPS.get(h["status"], ())
        out = {}
        if h["status"] == schema.TEAM_ASSIGNED:
            a = db.one("SELECT * FROM assignments WHERE sos_id=? ORDER BY assigned_at DESC", h["sos_id"])
            out.update(assignedAt=dt(h["at"]), assignedBy=_local(h["by_user"]),
                       currentAssignmentId=a["id"] if a else None,
                       assignedTeam={"id": a["team_id"], "name": a["team_name"]} if a else None,
                       assignedPersonnelCount=len(json.loads(a["personnel"])) if a else 0)
            return out
        if len(names) >= 2:
            out[names[0]], out[names[1]] = dt(h["at"]), _local(h["by_user"])
        if h["status"] == schema.REJECTED:
            out["rejectionReason"] = h["note"]
        return out

    def _push_replies(self, db: LocalDB) -> None:
        pushed = {r["sos_id"]: r["cloud_version"] for r in db.all("SELECT sos_id, cloud_version FROM sos")}
        for r in db.replies_to_push():
            if not pushed.get(r["sos_id"]):
                continue                      # SOS status not in the cloud yet
            path = f"{SOS_REQUESTS}/{r['sos_id']}/{MESSAGES}/{r['id']}"
            delivery = {"meshDelivery": r["delivery"], "meshDeliveryNote": r["note"],
                        "meshSessionId": r["session_id"], "meshDeliveryAt": dt(r["delivery_at"])}
            try:
                if r["cloud_state"] is None and not (r["client_id"] or "").startswith("cloud:"):
                    self.fs.commit([self.fs.create_write(path, {
                        "sosId": r["sos_id"], "text": r["text"], "senderRole": schema.SENDER_RESCUE,
                        "senderUid": _local(r["by_user"]), "senderName": r["by_name"],
                        "createdAt": dt(r["created_at"]), "readByStaff": True, "viaApp": False,
                        "viaMesh": True, **delivery})])
                else:
                    self.fs.commit([self.fs.update_write(path, delivery, list(delivery))])
            except AlreadyExists:
                self.fs.commit([self.fs.update_write(path, delivery, list(delivery))])
            except NotFound:
                continue
            db.mark_reply_pushed(r["sos_id"], r["id"], r["delivery"])

    def _push_notices(self, db: LocalDB) -> None:
        done = db.kv_get("cloud_notices", {}) or {}
        for n in db.all("SELECT * FROM notices"):
            key = f"{n['version']}:{n['state']}"
            if done.get(n["sos_id"]) == key:
                continue
            self.fs.commit([self.fs.set_write(f"{schema.USER_NOTIFICATIONS}/{n['sos_id']}", {
                "version": n["version"], "status": n["status"], "state": n["state"], "note": n["note"],
                "sessionId": n["session_id"], "at": dt(n["at"])})])
            done[n["sos_id"]] = key
            db.kv_set("cloud_notices", done)

    def _push_nodes(self) -> None:
        if self.nodes_fn is None:
            return
        nodes = self.nodes_fn()
        sig = tuple((n["id"], n["state"]) for n in nodes)
        now = self.clock()
        if sig == self._last_nodes[1] and now - self._last_nodes[0] < NODE_INTERVAL:
            return
        writes = []
        for n in nodes:
            doc = {"nodeId": n["id"], "name": n["name"], "role": n["role"], "state": n["state"],
                   "lastSeenAt": dt(n.get("lastSeen")), "detail": n.get("detail"), "rssi": n.get("rssi"),
                   "observedBy": "rescue-centre-server", "updatedAt": dt(now)}
            if n["id"] == "node4":            # fields the Firebase-mode dashboard already reads
                doc.update(lastPollOk=n["state"] == "online",
                           lastError=None if n["state"] == "online" else (n.get("detail") or "")[:200])
            writes.append(self.fs.set_write(f"{schema.NODES}/{n['id']}", doc))
        self.fs.commit(writes)
        self._last_nodes = (now, sig)
