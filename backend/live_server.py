"""ResQNet local Rescue Centre backend (no internet, no Firebase).

  Node 4 /alerts, /api/network  ->  this server (saved on disk)  ->  dashboard_web
  operator decision / reply     ->  Node 4 /api/reply -> mesh -> phone

Run (laptop on Wi-Fi ResQNet_Rescue):
    cd backend
    python -m rescue_centre.local.users add op1 --name "Your Name"     (once)
    python live_server.py
    open http://127.0.0.1:8010/

Everything that talks to Node 4 runs in ONE thread, because Node 4's web server
handles one request at a time. backend/main.py (the simulation) is not used:
every record here came from Node 4.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from rescue_centre.bridge import httpclient
from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.errors import Node4Error, TransientError
from rescue_centre.bridge.ingest import Ingestor
from rescue_centre.bridge.node4_client import Node4Client
from rescue_centre.cloud import api_model
from rescue_centre.cloud.firestore import make_client
from rescue_centre.cloud.sync import CloudSync
from rescue_centre.local import network
from rescue_centre.local.db import (APPROVED, BLOCKED, CHAT, DUPLICATE, INITIAL, PENDING, REJECTED,
                                    LocalDB, NotFoundError, WorkflowError, sos_key)
from rescue_centre.local.mesh import LocalStore
from rescue_centre.local.users import OPERATOR, Users
from rescue_centre.mesh_sender.node4 import Node4Replies
from rescue_centre.mesh_sender.sender import MeshSender
from rescue_centre.mesh_sender.store import SenderStore
from rescue_centre.packet_parser import parse_sos
from rescue_centre.schema import STATUS_STAMPS

BACKEND = Path(__file__).resolve().parent
WEB = BACKEND.parent / "dashboard_web"
DEFAULT_DB = BACKEND / "live_data" / "live_queue.db"
MAX_TRAIL = 300
NETWORK_INTERVAL = 10.0
COOKIE = "resqnet_session"
log = logging.getLogger("resqnet.live")
_MISMATCH_LOGGED: set[str] = set()


class Files:
    """The four local files live next to the packet queue."""

    def __init__(self, queue):
        self.queue = str(queue)
        d = Path(queue).parent
        self.centre, self.sender, self.users = (str(d / "rescue_centre.db"), str(d / "sender.db"),
                                                str(d / "users.db"))


def _rows(store: qs.QueueStore, kind: str, limit: int) -> list[qs.Row]:
    rows = store.conn.execute("SELECT * FROM outbox WHERE kind=? ORDER BY id DESC LIMIT ?",
                              (kind, limit)).fetchall()
    return [store._row(r) for r in reversed(rows)]


def build_state(store: qs.QueueStore, db: LocalDB, now: float, cloud: dict | None = None) -> dict:
    """Everything the dashboard shows. Only real packets and operator actions."""
    decisions = {r["sos_id"]: r for r in db.all("SELECT * FROM sos")}
    routes = {r["packet_key"]: r["via"] for r in db.all("SELECT * FROM routes")}
    records: dict[str, dict] = {}
    session_record: dict[int, str] = {}
    for r in _rows(store, "sos", 1000):
        key, real = sos_key(r.raw_message, r.session_id)
        p = parse_sos(r.raw_message or "")
        rec = records.get(key)
        if rec is None:
            rec = records[key] = {
                "sosId": key, "hasSosId": real, "meshUserId": r.mesh_user,
                "category": p.category if p.valid else None, "simulated": p.simulated,
                "meshMessage": r.raw_message,
                "deviceCreatedAt": p.device_time.timestamp() if p.device_time else None,
                "firstSeenAt": r.received_at,
                "location": {"lat": p.lat, "lon": p.lon, "at": r.received_at,
                             "source": "sos_packet"} if p.has_gps else None,
                "battery": {"percent": p.battery_percent, "isTest": p.battery_is_test}
                if p.battery_percent is not None else None,
                "sessionIds": [], "messageIds": [], "routes": [], "lastSeenAt": r.received_at,
                "initialMessage": None, "blockedMessages": 0}
        for field, value in (("sessionIds", r.session_id), ("messageIds", r.mesh_message_id),
                             ("routes", routes.get(r.dedupe_key))):
            if value is not None and value not in rec[field]:
                rec[field].append(value)
        rec["firstSeenAt"] = min(rec["firstSeenAt"], r.received_at)
        rec["lastSeenAt"] = max(rec["lastSeenAt"], r.received_at)
        session_record[r.session_id] = key

    for rec in records.values():
        rec["viaMesh"] = True
    # SOS that reached this server from the cloud (phone over internet, or another centre)
    for a_row in db.all("SELECT * FROM app_sos"):
        a = json.loads(a_row["data"])
        rec = records.get(a_row["sos_id"])
        if rec is None:
            first = a.get("firstSeenAt") or a_row["updated_at"]
            rec = records[a_row["sos_id"]] = {
                "sosId": a_row["sos_id"], "hasSosId": True, "meshUserId": a.get("meshUserId"),
                "category": a.get("category"), "simulated": bool(a.get("simulated")),
                "meshMessage": a.get("meshMessage"), "deviceCreatedAt": a.get("deviceCreatedAt"),
                "firstSeenAt": first, "location": a.get("location"), "battery": a.get("battery"),
                "sessionIds": [], "messageIds": [], "routes": [], "lastSeenAt": first,
                "initialMessage": None, "blockedMessages": 0, "viaMesh": bool(a.get("viaMesh"))}
        elif (a.get("meshMessage") or "").strip() != (rec.get("meshMessage") or "").strip():
            # The internet copy claims this SOS ID but its packed text differs from the radio
            # packet: never mix its data (owner, location, name, message) into the real SOS.
            rec["appMismatch"] = True
            if a_row["sos_id"] not in _MISMATCH_LOGGED:          # build_state runs on every poll
                _MISMATCH_LOGGED.add(a_row["sos_id"])
                log.warning("SOS #%s: internet copy does not match the radio packet - not merged",
                            a_row["sos_id"])
            continue
        elif rec.get("location") is None and a.get("location"):
            rec["location"] = a["location"]            # mesh packet had @NOGPS, the phone had a fix
        rec["viaApp"] = bool(a.get("viaApp"))
        rec["initialMessage"] = rec.get("initialMessage") or a.get("initialMessage")
        rec["userName"] = a.get("userName")
        rec["app"] = a.get("app")

    assignments = db.all("SELECT * FROM assignments ORDER BY assigned_at DESC")
    by_assignment = {a["id"]: a for a in assignments}
    history = db.all("SELECT * FROM history ORDER BY sos_id, version")
    for key, rec in records.items():
        d = decisions.get(key)
        rec["rescueStatus"] = d["status"] if d else PENDING
        rec["statusVersion"] = d["version"] if d else 0
        rec["decidedBy"], rec["decidedName"], rec["decidedAt"], rec["reason"] = (
            (d["decided_by"], d["decided_name"], d["decided_at"], d["reason"]) if d else (None,) * 4)
        a = by_assignment.get(d["assignment_id"]) if d else None
        rec["currentAssignmentId"] = a["id"] if a else None
        rec["assignedTeam"] = {"id": a["team_id"], "name": a["team_name"]} if a else None
        rec["assignedPersonnelCount"] = len(json.loads(a["personnel"])) if a else 0
        rec["cloudSynced"] = bool(d) and d["cloud_version"] >= d["version"]
        stamps = {}
        for h in history:
            if h["sos_id"] == key:
                names = STATUS_STAMPS.get(h["status"], ())
                if len(names) >= 2:
                    stamps[names[0]], stamps[names[1]] = h["at"], h["by_user"]
        rec["stamps"] = stamps

    locations: dict[str, list] = {}
    unlinked: dict[int, dict] = {}
    for r in _rows(store, "location", 5000):
        point = {"id": r.payload["docId"], "lat": r.payload["lat"], "lon": r.payload["lon"],
                 "at": r.payload["fixAt"], "sessionId": r.session_id}
        key = session_record.get(r.session_id)
        if key:
            locations.setdefault(key, []).append(point)
        else:
            unlinked[r.session_id] = {**point, "user": r.mesh_user}
    for key, points in locations.items():
        points.sort(key=lambda p: p["at"])
        locations[key] = points[-MAX_TRAIL:]
        records[key]["liveLocation"] = points[-1]

    verdicts = {r["dedupe_key"]: r for r in db.all("SELECT * FROM user_messages")}
    messages = []
    by_tag: dict[tuple, dict] = {}
    for r in _rows(store, "chat", 2000):
        key, v = session_record.get(r.session_id), verdicts.get(r.dedupe_key)
        if key is None or v is None or v["verdict"] == DUPLICATE:
            continue
        if v["verdict"] == BLOCKED:
            records[key]["blockedMessages"] += 1
            continue
        text = r.payload.get("text") or ""
        if v["verdict"] == INITIAL:
            records[key]["initialMessage"] = text
        msg = {"id": f"m_{r.session_id}_{r.mesh_message_id}", "sosId": key, "text": text,
               "senderRole": "user", "viaMesh": True, "createdAt": r.received_at,
               "initial": v["verdict"] == INITIAL, "meshSessionId": r.session_id,
               "meshMessageId": r.mesh_message_id, "meshUserId": r.mesh_user,
               "route": routes.get(r.dedupe_key), "readByStaff": v["read_by"] is not None}
        if v["tag"]:
            by_tag[(key, v["tag"])] = msg
        messages.append(msg)
    # Messages the phone sent over the internet. The same [TAG] over the mesh = one message.
    for m in db.all("SELECT * FROM app_messages ORDER BY created_at"):
        if m["sos_id"] not in records:
            continue
        same = by_tag.get((m["sos_id"], m["id"][2:])) if m["id"].startswith("u_") else None
        if same is not None:
            same["viaApp"] = True
            continue
        messages.append({"id": m["id"], "sosId": m["sos_id"], "text": m["text"], "senderRole": "user",
                         "viaMesh": bool(m["via_mesh"]), "viaApp": True, "createdAt": m["created_at"],
                         "meshUserId": records[m["sos_id"]].get("meshUserId"),
                         "readByStaff": m["read_by"] is not None})
    for r in db.all("SELECT * FROM replies"):
        messages.append({"id": r["id"], "sosId": r["sos_id"], "text": r["text"],
                         "senderRole": "rescue_centre", "senderUid": r["by_user"],
                         "senderName": r["by_name"], "createdAt": r["created_at"],
                         "meshDelivery": r["delivery"], "meshDeliveryNote": r["note"],
                         "meshSessionId": r["session_id"], "readByStaff": True})

    st = store.kv_get("node4_status", {}) or {}
    net = db.kv_get("network") or {}
    remembered = {r["node"]: r["last_seen"] for r in db.all("SELECT node, last_seen FROM devices")}
    return {
        "source": "hardware", "serverTime": now,
        "node4": {"lastPollOk": bool(st.get("last_poll_ok")), "lastPollAt": st.get("last_poll_at"),
                  "lastSeenAt": st.get("last_seen_at"), "lastError": st.get("last_error")},
        "nodes": network.compute(now, st, net.get("data"), net.get("at"), remembered,
                                 db.kv_get("last_packet_at")),
        "records": sorted(records.values(), key=lambda r: r["firstSeenAt"], reverse=True),
        "messages": messages, "locations": locations,
        "locationsWithoutSos": list(unlinked.values()),
        "history": history,
        "teams": [{"id": t["id"], "name": t["name"], "description": t["description"],
                   "active": bool(t["active"]), "createdAt": t["created_at"], "updatedAt": t["updated_at"]}
                  for t in db.all("SELECT * FROM teams ORDER BY name")],
        "personnel": [{"id": p["id"], "name": p["name"], "phone": p["phone"], "role": p["role"],
                       "teamId": p["team_id"], "availability": p["availability"],
                       "currentSosId": p["current_sos"], "currentAssignmentId": p["current_assignment"],
                       "updatedAt": p["updated_at"]}
                      for p in db.all("SELECT * FROM personnel ORDER BY name")],
        "assignments": [{"id": a["id"], "sosId": a["sos_id"], "teamId": a["team_id"], "teamName": a["team_name"],
                         "personnel": json.loads(a["personnel"]),
                         "personnelIds": [p["id"] for p in json.loads(a["personnel"])],
                         "status": a["status"], "assignedAt": a["assigned_at"], "assignedBy": a["assigned_by"],
                         "assignedByName": a["assigned_name"], "releasedAt": a["released_at"],
                         "releasedBy": a["released_by"]} for a in assignments],
        "conflicts": db.all("SELECT * FROM history_conflicts ORDER BY found_at DESC LIMIT 100"),
        "cloud": cloud,
        "notices": db.all("SELECT * FROM notices"),
        "activity": db.all("SELECT * FROM activity ORDER BY at DESC, id DESC LIMIT 300"),
        "malformed": store.counts()["MALFORMED"],
    }


class Worker:
    """The only thread that talks to Node 4: read packets, then send."""

    def __init__(self, files: Files, node4_url: str, interval: float = 2.0, timeout: float = 5.0,
                 network_interval: float = NETWORK_INTERVAL):
        self.files, self.interval, self.network_interval = files, interval, network_interval
        self.url = node4_url.rstrip("/")
        # RESQNET_NODE4_URL=off: cloud-hosted Rescue Centre (e.g. Render). Node 4 is on the
        # Rescue Centre's local Wi-Fi and cannot be reached from the internet; data then
        # arrives only through Firestore (cloud sync).
        self.enabled = self.url.lower() not in ("", "off", "none", "disabled")
        self.client = Node4Client(self.url, timeout)
        self.timeout = timeout
        self.raw: dict | None = None          # last real Node 4 answer, unchanged
        self.raw_at: float | None = None
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="node4", daemon=True)

    def start(self):
        qs.QueueStore(self.files.queue).close()
        LocalDB(self.files.centre).close()
        Users(self.files.users).close()
        if self.enabled:
            self._thread.start()
        else:
            log.info("Node 4 polling is OFF (cloud mode) - data comes from Firestore only")

    def stop(self):
        self._stop.set()
        self.wake.set()
        if self._thread.is_alive():
            self._thread.join(15)

    def _run(self):
        queue = qs.QueueStore(self.files.queue)
        db = LocalDB(self.files.centre)
        out = SenderStore(self.files.sender)
        sender = MeshSender(out, LocalStore(db, queue), Node4Replies(self.url, self.timeout),
                            discover_interval=0, min_gap=0.3)
        ingestor = Ingestor(queue)
        was_ok, next_net = None, 0.0
        db.process(queue)
        while not self._stop.is_set():
            ok, error = self._poll(queue, db, ingestor)
            if ok and time.time() >= next_net:
                next_net = time.time() + self.network_interval
                self._network(db)
            if ok:
                try:
                    sender.run_once()
                except Exception:  # noqa: BLE001 - items stay in the queue on disk
                    log.exception("sending to the phone failed; will be retried")
            self._devices(queue, db)
            if ok != was_ok:
                was_ok = ok
                print(datetime.now().strftime("%H:%M:%S"),
                      "Node 4 connected" if ok else f"Node 4 NOT reachable: {error}", flush=True)
            self.wake.wait(self.interval)
            self.wake.clear()
        for c in (queue, db, out):
            c.close()

    def _poll(self, queue, db, ingestor):
        now = time.time()
        st = queue.kv_get("node4_status", {}) or {}
        st["last_poll_at"] = now
        error = None
        try:
            data = self.client.fetch_alerts()
            report = ingestor.ingest(data, now)
            self.raw, self.raw_at = data, now
            db.note_routes(data.get("alerts"))
            db.process(queue)
            if report.new_total or report.held:
                r = queue.conn.execute("SELECT MAX(received_at) FROM outbox").fetchone()[0]
                db.kv_set("last_packet_at", r)
            st.update(last_poll_ok=True, last_seen_at=now, last_error=None)
        except Node4Error as e:
            error = str(e)[:200]
        except Exception as e:  # noqa: BLE001 - keep polling whatever happens
            log.exception("unexpected error while reading Node 4")
            error = f"{type(e).__name__}: {e}"[:200]
        if error:
            st.update(last_poll_ok=False, last_error=error)
        queue.kv_set("node4_status", st)
        return error is None, error

    def _network(self, db):
        """Optional page (Node 4 firmware v3.1). Older firmware: 404 = no data."""
        data = None
        try:
            r = httpclient.request("GET", f"{self.url}/api/network", timeout=self.timeout, use_proxy=False)
            d = r.json() if r.status == 200 else None
            if isinstance(d, dict) and d.get("node") == "receiver":
                data = d
        except TransientError as e:
            log.warning("Node 4 /api/network: %s", e)
            return
        db.kv_set("network", {"data": data, "at": time.time()})

    def _devices(self, queue, db):
        now = time.time()
        net = db.kv_get("network") or {}
        remembered = {r["node"]: r["last_seen"] for r in db.all("SELECT node, last_seen FROM devices")}
        network.remember(db, network.compute(now, queue.kv_get("node4_status", {}) or {},
                                             net.get("data"), net.get("at"), remembered,
                                             db.kv_get("last_packet_at")))


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=200)


class Reject(BaseModel):
    reason: str = Field(default="", max_length=500)


class Reply(BaseModel):
    text: str = Field(max_length=500)
    clientId: str = Field(min_length=8, max_length=64)


# ---------------------------------------------------------------- integration API bodies

_ID = r"^[A-Za-z0-9_.:-]{1,64}$"


class StatusChange(BaseModel):
    status: str = Field(max_length=32)            # APPROVED/ACCEPTED, REJECTED, TEAM_ASSIGNED ... RESOLVED, CANCELLED
    note: str = Field(default="", max_length=500)  # rejection reason / remark
    expectedVersion: int | None = Field(default=None, ge=0)
    teamId: str | None = Field(default=None, pattern=_ID)
    personnelIds: list[str] = Field(default_factory=list, max_length=8)
    release: bool = True                           # RESOLVED/CANCELLED: free the assigned people


class MessageIn(BaseModel):
    alertId: str = Field(pattern=_ID)
    message: str = Field(max_length=500)
    clientId: str = Field(min_length=8, max_length=64)   # same clientId again = same message (no duplicate)


class MemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    phone: str = Field(default="", max_length=30)
    role: str = Field(default="", max_length=40)


class TeamIn(BaseModel):
    teamName: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=300)
    active: bool = True
    members: list[MemberIn] = Field(default_factory=list, max_length=30)


class TeamPatch(BaseModel):
    teamName: str | None = Field(default=None, min_length=1, max_length=60)
    description: str | None = Field(default=None, max_length=300)
    active: bool | None = None


class PersonIn(BaseModel):
    personnelId: str | None = Field(default=None, max_length=40)   # only when adding; generated if empty
    name: str | None = Field(default=None, min_length=1, max_length=60)
    phone: str | None = Field(default=None, max_length=20)
    role: str | None = Field(default=None, max_length=40)
    teamId: str | None = Field(default=None, max_length=64)    # "" = no team
    availability: str | None = Field(default=None, max_length=16)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        # Same format as firestore.rules (rescue_personnel.phone), so a person saved here
        # stays valid when the record is synced to the cloud. Empty = not known.
        if v is not None and v.strip() and not re.fullmatch(r"[+0-9 ()-]{3,20}", v.strip()):
            raise ValueError("digits, spaces, + ( ) - only, 3-20 characters")
        return v.strip() if v is not None else v


STATUS_ALIASES = {"ACCEPT": APPROVED, "ACCEPTED": APPROVED, "REJECT": REJECTED, "RESOLVE": "RESOLVED"}


def current_nodes(files: Files) -> list[dict]:
    """The four ESP32 nodes as measured (local/network.py), for the API and the cloud copy."""
    queue, db = qs.QueueStore(files.queue), LocalDB(files.centre)
    try:
        net = db.kv_get("network") or {}
        remembered = {r["node"]: r["last_seen"] for r in db.all("SELECT node, last_seen FROM devices")}
        return network.compute(time.time(), queue.kv_get("node4_status", {}) or {}, net.get("data"),
                               net.get("at"), remembered, db.kv_get("last_packet_at"))
    finally:
        queue.close()
        db.close()


def _env_list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


class _HostCheck(TrustedHostMiddleware):
    """Host-header allow-list for everything except GET /health (no data), so a hosting
    platform's internal health probe works whatever Host header it sends."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def bootstrap_operator(files: Files) -> None:
    """Hosting without a persistent disk (Render free): create the operator account from
    RESQNET_ADMIN_USERNAME / RESQNET_ADMIN_PASSWORD (secret env vars) if it does not exist.
    The password is stored only as an scrypt hash; it is never logged."""
    username = os.environ.get("RESQNET_ADMIN_USERNAME", "").strip()
    password = os.environ.get("RESQNET_ADMIN_PASSWORD", "")
    if not username or not password:
        return
    with Users(files.users) as u:
        if u.conn.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            return
        u.add(username, os.environ.get("RESQNET_ADMIN_NAME", "Rescue Centre operator"), "operator", password)
        log.info("Operator account %s created from environment variables", username)


def create_app(db_path=None, node4_url: str | None = None, interval: float = 2.0,
               network_interval: float = NETWORK_INTERVAL, cloud_fs=None,
               cloud_interval: float = 5.0) -> FastAPI:
    files = Files(db_path or os.environ.get("RESQNET_LIVE_DB") or DEFAULT_DB)
    worker = Worker(files, node4_url or os.environ.get("RESQNET_NODE4_URL", "http://192.168.4.1"),
                    interval, network_interval=network_interval)
    failures = {"count": 0, "until": 0.0}

    # Optional cloud copy. Off unless RESQNET_CLOUD_SYNC=1 (or a client is given by a test):
    # turning it on uploads this laptop's records to the live Firebase project.
    cloud = None
    cloud_off = {"enabled": False, "online": None,
                 "lastError": "Cloud sync is off (set RESQNET_CLOUD_SYNC=1 to copy data to Firebase)."}
    if cloud_fs is not None or os.environ.get("RESQNET_CLOUD_SYNC", "").strip().lower() in ("1", "true", "yes"):
        from rescue_centre.firebase_admin_init import FirebaseConfigError   # only when the cloud is on
        try:
            cloud = CloudSync(files, cloud_fs or make_client(),
                              # cloud mode measures no node, so it never overwrites the laptop's node status
                              nodes_fn=(lambda: current_nodes(files)) if worker.enabled else None,
                              interval=cloud_interval)
        except FirebaseConfigError as e:
            cloud_off["lastError"] = f"Cloud sync NOT started: {e}"
            print(cloud_off["lastError"], flush=True)

    def cloud_status() -> dict:
        return dict(cloud.status) if cloud else dict(cloud_off)

    bootstrap_operator(files)

    @asynccontextmanager
    async def lifespan(_app):
        worker.start()
        if cloud:
            cloud.start()
        yield
        worker.stop()
        if cloud:
            cloud.stop()

    app = FastAPI(title="ResQNet Rescue Centre server", lifespan=lifespan)
    app.add_middleware(_HostCheck,
                       allowed_hosts=_env_list("RESQNET_ALLOWED_HOSTS", "127.0.0.1,localhost"))
    secure_cookie = os.environ.get("RESQNET_COOKIE_SECURE", "").strip() == "1"   # set when served over HTTPS

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def user(request: Request) -> dict:
        with Users(files.users) as u:
            me = u.who(request.cookies.get(COOKIE))
        if me is None:
            raise HTTPException(401, "Please sign in.")
        return me

    def operator(request: Request, me: dict = Depends(user)) -> dict:
        if me["role"] != OPERATOR:
            raise HTTPException(403, "Viewer accounts are read-only.")
        # With the SameSite cookie, this stops other web pages using the session.
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise HTTPException(415, "JSON only")
        return me

    def act(fn):
        try:
            with LocalDB(files.centre) as db:
                result = fn(db)
        except NotFoundError as e:
            raise HTTPException(404, str(e)) from None
        except WorkflowError as e:
            raise HTTPException(409, str(e)) from None
        worker.wake.set()                    # send now, not at the next tick
        return result

    @app.get("/")
    def home():
        return RedirectResponse("/index.html?source=hardware")

    @app.post("/api/auth/login")
    def login(body: Login, response: Response):
        if time.time() < failures["until"]:
            raise HTTPException(429, "Too many wrong passwords. Wait 30 seconds.")
        with Users(files.users) as u:
            if not u.count():
                raise HTTPException(409, "No account exists yet. In the backend folder run: "
                                         "python -m rescue_centre.local.users add op1")
            token = u.login(body.username.strip(), body.password)
            if token is None:
                failures["count"] += 1
                if failures["count"] % 5 == 0:
                    failures["until"] = time.time() + 30
                raise HTTPException(401, "Wrong username or password.")
            failures["count"] = 0
            me = u.who(token)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=12 * 3600,
                            secure=secure_cookie)
        log.info("login ok user=%s role=%s", me["username"], me["role"])
        return me

    @app.post("/api/auth/logout")
    def logout(request: Request, response: Response):
        with Users(files.users) as u:
            u.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE)
        return {}

    @app.get("/api/auth/me")
    def me(who: dict = Depends(user)):
        return who

    def state() -> dict:
        store, db = qs.QueueStore(files.queue), LocalDB(files.centre)
        try:
            s = build_state(store, db, time.time(), cloud_status())
            if not worker.enabled:          # cloud mode: never claim a Node 4 connection
                s["node4"] = None
                s["mode"] = "cloud"
            return s
        finally:
            store.close()
            db.close()

    def changed(what: str, me: dict, **details):
        log.info("%s by=%s %s", what, me["username"], " ".join(f"{k}={v}" for k, v in details.items()))
        if cloud:
            cloud.wake.set()                 # copy to Firebase now, not at the next tick

    @app.get("/api/live/state")
    def live_state(_me: dict = Depends(user)):
        return state()

    @app.get("/api/live/alerts")
    def raw_alerts(_me: dict = Depends(user)):
        """Last answer of Node 4 exactly as received (null = none since start)."""
        return {"receivedAt": worker.raw_at, "node4": worker.raw}

    @app.post("/api/live/sos/{sos_id}/approve")
    def approve(sos_id: str, me: dict = Depends(operator)):
        act(lambda db: db.decide(sos_id, APPROVED, me))
        return {"status": APPROVED}

    @app.post("/api/live/sos/{sos_id}/reject")
    def reject(sos_id: str, body: Reject, me: dict = Depends(operator)):
        act(lambda db: db.decide(sos_id, REJECTED, me, body.reason))
        return {"status": REJECTED}

    @app.post("/api/live/sos/{sos_id}/reply")
    def reply(sos_id: str, body: Reply, me: dict = Depends(operator)):
        return {"id": act(lambda db: db.add_reply(sos_id, body.text, me, body.clientId)),
                "delivery": "QUEUED"}

    @app.post("/api/live/sos/{sos_id}/read")
    def read(sos_id: str, me: dict = Depends(operator)):
        act(lambda db: db.mark_read(sos_id, me))
        return {}

    # ------------------------------------------------------------ integration API
    # Same data as the dashboard, in the field names of the integration spec
    # (rescue_centre/cloud/api_model.py). Viewers read, operators change.

    def find(s: dict, alert_id: str) -> dict:
        rec = next((r for r in s["records"] if r["sosId"] == alert_id), None)
        if rec is None:
            raise HTTPException(404, "No SOS with this ID.")
        return rec

    @app.get("/health")
    def health():
        """No login: is the server up, does it reach Node 4 and Firebase (no data)."""
        return {"status": "ok", "node4Reachable": worker.raw_at is not None and time.time() - worker.raw_at < 15,
                "cloudOnline": cloud_status().get("online")}

    @app.get("/api/sos")
    def list_sos(status: str | None = Query(default=None, max_length=32), includeDemo: bool = False,
                 limit: int = Query(default=200, ge=1, le=1000), _me: dict = Depends(user)):
        alerts = [api_model.alert(r) for r in state()["records"] if includeDemo or not r.get("simulated")]
        if status:
            alerts = [a for a in alerts if a["status"] == STATUS_ALIASES.get(status.upper(), status.upper())]
        return {"alerts": alerts[:limit], "count": len(alerts)}

    @app.get("/api/sos/{alert_id}")
    def get_sos(alert_id: str, _me: dict = Depends(user)):
        s = state()
        rec = find(s, alert_id)
        return {**api_model.alert(rec), "timeline": api_model.history(rec, s["history"])["timeline"],
                "messages": [api_model.message(m) for m in s["messages"] if m["sosId"] == alert_id],
                "locationTrail": s["locations"].get(alert_id, [])}

    @app.patch("/api/sos/{alert_id}/status")
    def set_status(alert_id: str, body: StatusChange, me: dict = Depends(operator)):
        to = STATUS_ALIASES.get(body.status.strip().upper(), body.status.strip().upper())
        version = act(lambda db: db.change_status(
            alert_id, to, me, note=body.note, expected_version=body.expectedVersion, team_id=body.teamId,
            personnel_ids=body.personnelIds, release=body.release))
        changed("status", me, sos=alert_id, to=to, version=version)
        return {"alertId": alert_id, "status": to, "statusVersion": version}

    @app.post("/api/messages", status_code=201)
    def post_message(body: MessageIn, me: dict = Depends(operator)):
        rid = act(lambda db: db.add_reply(body.alertId, body.message, me, body.clientId))
        changed("reply", me, sos=body.alertId, id=rid)
        return {"messageId": rid, "alertId": body.alertId, "deliveryStatus": "QUEUED"}

    @app.get("/api/messages")
    def get_messages(alertId: str | None = Query(default=None, max_length=64), _me: dict = Depends(user)):
        msgs = [m for m in state()["messages"] if alertId is None or m["sosId"] == alertId]
        msgs.sort(key=lambda m: m.get("createdAt") or 0)
        return {"messages": [api_model.message(m) for m in msgs]}

    @app.get("/api/rescue-teams")
    def get_teams(_me: dict = Depends(user)):
        s = state()
        return {"teams": [api_model.team(t, s["personnel"], s["assignments"]) for t in s["teams"]]}

    @app.post("/api/rescue-teams", status_code=201)
    def post_team(body: TeamIn, me: dict = Depends(operator)):
        def do(db):
            tid = db.save_team(me, body.teamName, body.description, body.active)
            for m in body.members:
                db.save_person(me, name=m.name, phone=m.phone, role=m.role, team_id=tid)
            return tid
        tid = act(do)
        changed("team created", me, team=tid, members=len(body.members))
        return {"teamId": tid}

    @app.patch("/api/rescue-teams/{team_id}")
    def patch_team(team_id: str, body: TeamPatch, me: dict = Depends(operator)):
        def do(db):
            t = db.one("SELECT * FROM teams WHERE id=?", team_id)
            if t is None:
                raise NotFoundError("This team does not exist.")
            return db.save_team(me, body.teamName if body.teamName is not None else t["name"],
                                body.description if body.description is not None else t["description"],
                                body.active if body.active is not None else bool(t["active"]), team_id=team_id)
        act(do)
        changed("team updated", me, team=team_id)
        return {"teamId": team_id}

    @app.post("/api/personnel", status_code=201)
    def post_person(body: PersonIn, me: dict = Depends(operator)):
        pid = act(lambda db: db.save_person(me, name=body.name, phone=body.phone, role=body.role,
                                            team_id=body.teamId, availability=body.availability,
                                            new_id=body.personnelId))
        changed("person added", me, id=pid)
        return {"personnelId": pid}

    @app.patch("/api/personnel/{person_id}")
    def patch_person(person_id: str, body: PersonIn, me: dict = Depends(operator)):
        act(lambda db: db.save_person(me, person_id=person_id, name=body.name, phone=body.phone, role=body.role,
                                      team_id=body.teamId, availability=body.availability))
        changed("person updated", me, id=person_id)
        return {"personnelId": person_id}

    @app.get("/api/devices")
    def get_devices(_me: dict = Depends(user)):
        return {"devices": [api_model.device(n) for n in current_nodes(files)]}

    @app.get("/api/history")
    def get_history(all: bool = False, _me: dict = Depends(user)):  # noqa: A002 - query name
        s = state()
        rows = [api_model.history(r, s["history"]) for r in s["records"]]
        return {"history": rows if all else [h for h in rows if h["closed"]]}

    @app.get("/api/dashboard/stats")
    def get_stats(includeDemo: bool = False, _me: dict = Depends(user)):
        return api_model.stats(state(), include_demo=includeDemo)

    @app.get("/api/cloud/status")
    def get_cloud(_me: dict = Depends(user)):
        return cloud_status()

    app.mount("/", StaticFiles(directory=WEB, html=True), name="dashboard")
    return app


if __name__ == "__main__":
    import uvicorn

    from rescue_centre.cloud.logs import setup_logging
    hosted = bool(os.environ.get("RENDER") or os.environ.get("K_SERVICE"))   # set by Render / Cloud Run
    if hosted:
        setup_logging(stdout_json=True)            # platform log viewer; nothing written to disk
    else:
        setup_logging(BACKEND / "live_data" / "server.log")
    host = os.environ.get("RESQNET_HOST", "0.0.0.0" if hosted else "127.0.0.1")
    port = int(os.environ.get("PORT") or os.environ.get("RESQNET_PORT", "8010"))
    print(f"Dashboard: http://{'127.0.0.1' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/   "
          "(Ctrl+C to stop)", flush=True)
    # Default 127.0.0.1 only: not visible to other computers on the Wi-Fi.
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
