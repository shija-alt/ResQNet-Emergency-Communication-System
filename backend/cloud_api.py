"""ResQNet Cloud API - the internet path for phones (FastAPI + Firebase Admin).

The ESP32 mesh is ALWAYS the first path for an SOS and never needs this. When
the phone also has internet, it reports the same SOS here; the SOS ID made by
the phone is the document ID, so mesh + internet copies are ONE record.

  Phone (Firebase anonymous sign-in, ID token)
     -> POST /api/sos, POST /api/messages, PUT /api/users/me      (writes)
     -> GET  /api/sos/{id}, GET /api/messages?alertId=, GET /api/sos   (own data only)
  Server: verifies the ID token with the Admin SDK, validates every field,
          writes Firestore with the service account (never shipped to the app).

Security
  * Every /api endpoint needs a Firebase ID token (anonymous sign-in on the phone);
    /health is the only public route. No OpenAPI schema or docs are served.
  * A phone only ever reads its own SOS. A mesh-only SOS (no owner yet) can only
    be claimed by sending the EXACT packed SOS text the mesh delivered, and the
    text must carry the same SOS ID.
  * Rate limits per user AND per client IP: in memory for every request, plus a
    Firestore counter shared by all Cloud Run instances for writes
    (RESQNET_RATE_LIMIT_BACKEND=firestore). See rescue_centre/cloud/ratelimit.py.
  * Request bodies over 16 KiB are refused (413).

Run locally:
    cd backend
    set RESQNET_CORS_ORIGINS=            (empty: phones need no CORS)
    python -m uvicorn cloud_api:app --host 0.0.0.0 --port 8080

Deploy: backend/Dockerfile + docs/cloud_run_deployment.md (Cloud Run, no key file:
RESQNET_FIREBASE_AUTH=adc uses the service's own identity).
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from rescue_centre import schema
from rescue_centre.bridge.errors import (AlreadyExists, AuthConfigError, NotFound, PermissionDenied,
                                         PreconditionFailed, TransientError, Unauthenticated)
from rescue_centre.cloud.api_model import iso, priority
from rescue_centre.cloud.ratelimit import FirestoreLimiter, Limits, MemoryLimiter, RateLimited
from rescue_centre.packet_parser import CATEGORIES, is_valid_tag, parse_sos

log = logging.getLogger("resqnet.cloud_api")

SOS_PATH = schema.SOS_REQUESTS
CHAT_OPEN = ("APPROVED", "TEAM_ASSIGNED", "RESCUE_DISPATCHED", "REACHED_LOCATION", "RESCUE_IN_PROGRESS")
MESH_USER = re.compile(r"^[A-Za-z0-9_\-]{1,23}$")
PHONE = re.compile(r"^\+?[0-9 ()-]{6,20}$")            # same rule as the app's profile screen
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
EARLIEST = datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()
MAX_BODY = 16 * 1024                                     # bytes; the largest real request is < 2 KiB
CHAT_TEXT_BYTES = 56                                     # 63-byte mesh field minus "[TAG] "
CLAIM_REFUSED = "This SOS ID cannot be linked to this phone."


def _no_control(v: str | None) -> str | None:
    if v is not None and CONTROL.search(v):
        raise ValueError("control characters are not allowed")
    return v


# ---------------------------------------------------------------- request bodies (validation)

class Battery(BaseModel):
    percent: int = Field(ge=0, le=100)
    isTest: bool = False


class SosIn(BaseModel):
    sosId: str = Field(pattern=r"^[0-9A-F]{8}$")
    meshUserId: str = Field(max_length=23)
    category: str
    simulated: bool = False
    message: str | None = Field(default=None, max_length=200)
    userName: str | None = Field(default=None, max_length=60)      # from the phone's profile (optional)
    # The packed SOS text the phone sent over the mesh (always <= 63 bytes). Required: it proves
    # this phone made the SOS when the mesh copy is already in the cloud.
    meshMessage: str = Field(min_length=1, max_length=63)
    latitude: float | None = None
    longitude: float | None = None
    accuracy: float | None = Field(default=None, ge=0, le=100000)
    locationAt: float | None = None
    deviceCreatedAt: float | None = None
    battery: Battery | None = None
    gatewayAck: str = Field(default="PENDING")
    sessionIds: list[int] = Field(default_factory=list, max_length=10)

    @field_validator("meshUserId")
    @classmethod
    def _user(cls, v):
        if not MESH_USER.match(v):
            raise ValueError("letters, digits, _ or - only")
        return v

    @field_validator("message", "userName", "meshMessage")
    @classmethod
    def _text(cls, v):
        return _no_control(v)

    @field_validator("category")
    @classmethod
    def _cat(cls, v):
        if v not in CATEGORIES:
            raise ValueError(f"one of {', '.join(CATEGORIES)}")
        return v

    @field_validator("gatewayAck")
    @classmethod
    def _ack(cls, v):
        if v not in schema.GATEWAY_ACK_STATES:
            raise ValueError(f"one of {', '.join(schema.GATEWAY_ACK_STATES)}")
        return v

    @field_validator("sessionIds")
    @classmethod
    def _sessions(cls, v):
        if any(not 0 < s <= 0xFFFFFFFF for s in v):
            raise ValueError("session IDs are 1..4294967295")
        return v

    @model_validator(mode="after")
    def _gps(self):
        lat, lon = self.latitude, self.longitude
        if (lat is None) != (lon is None):
            raise ValueError("send both latitude and longitude, or neither")
        if lat is not None:
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("coordinates out of range")
            if lat == 0 and lon == 0:
                raise ValueError("0,0 is not a real GPS fix; send no location instead")
        now = time.time()
        for name in ("deviceCreatedAt", "locationAt"):
            t = getattr(self, name)
            if t is not None and not EARLIEST <= t <= now + 86400:
                raise ValueError(f"{name} is not a plausible Unix time")
        packed = parse_sos(self.meshMessage)
        if packed.sos_id != self.sosId:
            raise ValueError("meshMessage does not carry this SOS ID")
        if packed.valid and (packed.category != self.category or packed.simulated != self.simulated):
            raise ValueError("meshMessage does not match category / simulated")
        if len(self.meshMessage.encode("utf-8")) > 63:
            raise ValueError("meshMessage is longer than the 63-byte mesh field")
        return self


class MessageIn(BaseModel):
    alertId: str = Field(pattern=r"^[0-9A-F]{8}$")
    tag: str = Field(min_length=4, max_length=4)   # same [TAG] as the mesh copy -> one message
    message: str = Field(min_length=1, max_length=CHAT_TEXT_BYTES)
    clientCreatedAt: float | None = None

    @field_validator("tag")
    @classmethod
    def _tag(cls, v):
        if not is_valid_tag(v):
            raise ValueError("invalid message tag")
        return v

    @field_validator("message")
    @classmethod
    def _message(cls, v):
        _no_control(v)
        if not v.strip():
            raise ValueError("empty message")
        if len(v.encode("utf-8")) > CHAT_TEXT_BYTES:
            raise ValueError(f"longer than {CHAT_TEXT_BYTES} bytes (the mesh limit)")
        return v

    @field_validator("clientCreatedAt")
    @classmethod
    def _when(cls, v):
        if v is not None and not EARLIEST <= v <= time.time() + 86400:
            raise ValueError("clientCreatedAt is not a plausible Unix time")
        return v


class ProfileIn(BaseModel):
    name: str = Field(default="", max_length=60)
    phone: str = Field(default="", max_length=20)
    emergencyContact: str = Field(default="", max_length=60)

    @field_validator("name", "emergencyContact")
    @classmethod
    def _text(cls, v):
        return _no_control(v)

    @field_validator("phone")
    @classmethod
    def _phone(cls, v):
        v = v.strip()
        if v and not PHONE.match(v):
            raise ValueError("digits, spaces, + ( ) - only, 6-20 characters")
        return v


# ---------------------------------------------------------------- helpers

def utc(t: float | None) -> datetime | None:
    return datetime.fromtimestamp(t, tz=timezone.utc) if t is not None else None


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def client_ip(request: Request) -> str:
    """Client address. Behind Cloud Run's front end set RESQNET_TRUSTED_PROXY_HOPS=1: the
    real client is then the LAST X-Forwarded-For entry (earlier entries are client-supplied
    and can be forged)."""
    hops = _int_env("RESQNET_TRUSTED_PROXY_HOPS", 0)
    if hops > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


def build_limits(fs_fn) -> Limits:
    """Per user and per IP. Window 10 min. Numbers from environment (see the deployment guide).

    Per IP is generous on purpose: in a disaster many phones share one mobile-carrier IP (CGNAT)."""
    w = 600
    limits = Limits()
    mem = {  # every request, this instance
        "sos": [("uid", _int_env("RESQNET_RL_SOS_PER_USER", 20)), ("ip", _int_env("RESQNET_RL_SOS_PER_IP", 120))],
        "write": [("uid", _int_env("RESQNET_RL_WRITE_PER_USER", 60)), ("ip", _int_env("RESQNET_RL_WRITE_PER_IP", 600))],
        "read": [("uid", _int_env("RESQNET_RL_READ_PER_USER", 600)), ("ip", _int_env("RESQNET_RL_READ_PER_IP", 6000))],
    }
    for name, rules in mem.items():
        for scope, limit in rules:
            limits.add(f"{name}:{scope}", MemoryLimiter(limit, w))
    if os.environ.get("RESQNET_RATE_LIMIT_BACKEND", "memory").strip().lower() == "firestore":
        for name in ("sos", "write"):                       # shared across instances, writes only
            for scope, limit in mem[name]:
                limits.add(f"{name}:{scope}", FirestoreLimiter(fs_fn, f"{name}_{scope}", limit, w))
    return limits


def firebase_verifier() -> Callable[[str], str]:
    """ID token -> uid, using the Admin SDK (checks signature, expiry, project)."""
    from firebase_admin import auth

    from rescue_centre.firebase_admin_init import get_app
    app = get_app()

    def verify(token: str) -> str:
        try:
            return auth.verify_id_token(token, app=app)["uid"]
        except auth.CertificateFetchError:
            raise TransientError("cannot fetch Google sign-in certificates") from None
        except (ValueError, auth.InvalidIdTokenError):
            raise Unauthenticated("INVALID_TOKEN", "sign-in token not valid") from None
    return verify


def status_view(sos_id: str, f: dict) -> dict:
    team = f.get("assignedTeam") or None
    status = f.get("rescueStatus") or schema.PENDING
    return {
        "alertId": sos_id,
        "status": status,
        "statusVersion": f.get("statusVersion") or 0,
        "closed": status in schema.TERMINAL_STATUSES,
        "statusUpdatedAt": iso(f.get("statusUpdatedAt")),
        "assignedTeam": {"teamName": team.get("name")} if isinstance(team, dict) else None,
        "rejectionReason": f.get("rejectionReason") if status == schema.REJECTED else None,
        "priority": priority(f.get("category"), bool(f.get("simulated")), f.get("battery")),
        "receivedByRescueCentre": bool((f.get("mesh") or {}).get("receivedAtRescue")),
        "createdAt": iso(f.get("firstSeenAt")),
    }


# ---------------------------------------------------------------- app

def create_cloud_app(fs=None, verify: Callable[[str], str] | None = None, limits: Limits | None = None) -> FastAPI:
    state = {"fs": fs, "verify": verify}

    def client():
        if state["fs"] is None:
            from rescue_centre.cloud.firestore import make_client
            state["fs"] = make_client(timeout=float(_int_env("RESQNET_FIRESTORE_TIMEOUT", 8)))
        return state["fs"]

    limits = limits or build_limits(client)

    def uid(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Sign-in token missing.")
        if state["verify"] is None:
            state["verify"] = firebase_verifier()
        return state["verify"](authorization[7:].strip())

    def limit(kind: str, me: str, request: Request) -> None:
        limits.check(f"{kind}:uid", me)
        limits.check(f"{kind}:ip", client_ip(request))

    app = FastAPI(title="ResQNet Cloud API", docs_url=None, redoc_url=None, openapi_url=None)
    origins = [o.strip() for o in os.environ.get("RESQNET_CORS_ORIGINS", "").split(",") if o.strip()]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False,
                           allow_methods=["GET", "POST", "PUT"], allow_headers=["Authorization", "Content-Type"])

    @app.middleware("http")
    async def headers(request: Request, call_next):
        size = request.headers.get("content-length")
        if size is not None and (not size.isdigit() or int(size) > MAX_BODY):
            return JSONResponse({"detail": "Request too large."}, status_code=413)
        if size is None and request.method in ("POST", "PUT", "PATCH"):
            body = b""
            async for chunk in request.stream():           # no length given: count while reading
                body += chunk
                if len(body) > MAX_BODY:
                    return JSONResponse({"detail": "Request too large."}, status_code=413)
            request._body = body                            # starlette re-uses the cached body
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(TransientError)
    async def _offline(_r, e):
        log.warning("Firestore/Google not reachable: %s", e)
        return JSONResponse({"detail": "The cloud database is not reachable. Your SOS still goes over the "
                                       "ESP32 mesh; the app retries automatically."}, status_code=503)

    @app.exception_handler(RateLimited)
    async def _limited(_r, e: RateLimited):
        return JSONResponse({"detail": "Too many requests. Your SOS still goes over the ESP32 mesh; "
                                       "the app retries automatically."},
                            status_code=429, headers={"Retry-After": str(e.retry_after)})

    @app.exception_handler(PermissionDenied)
    @app.exception_handler(AuthConfigError)
    async def _server_config(_r, e):
        log.error("Cloud API cannot use Firestore (check the service identity / IAM): %s", type(e).__name__)
        return JSONResponse({"detail": "The cloud service is not available right now. Your SOS still goes "
                                       "over the ESP32 mesh; the app retries automatically."}, status_code=503)

    @app.exception_handler(Unauthenticated)
    async def _unauth(_r, _e):
        return JSONResponse({"detail": "Sign-in token not valid. The app signs in again automatically."},
                            status_code=401)

    @app.get("/health")
    def health():
        return {"status": "ok", "service": "resqnet-cloud-api"}

    def owned(path: str, me: str):
        d = client().get(path)
        if d is None or d.fields.get("ownerUid") != me:
            raise HTTPException(404, "No SOS with this ID for this phone.")
        return d

    # ---------------------------------------------------------------- SOS

    @app.post("/api/sos")
    def post_sos(body: SosIn, request: Request, me: str = Depends(uid)):
        limit("sos", me, request)
        fs = client()
        path = f"{SOS_PATH}/{body.sosId}"
        location = None
        if body.latitude is not None:
            location = {"lat": float(body.latitude), "lon": float(body.longitude), "source": "app_gps",
                        "at": utc(body.locationAt) or utc(time.time()), "accuracy": body.accuracy}
        battery = body.battery.model_dump() if body.battery else None
        app_info = {"gatewayAck": body.gatewayAck, "sessionIds": body.sessionIds, "via": "cloud_api",
                    "message": body.message, "userName": (body.userName or "").strip() or None,
                    "reportedAt": utc(time.time())}
        doc = {"sosId": body.sosId, "ownerUid": me, "meshUserId": body.meshUserId, "category": body.category,
               "simulated": body.simulated, "meshMessage": body.meshMessage,
               "deviceCreatedAt": utc(body.deviceCreatedAt), "location": location, "battery": battery,
               "app": app_info, "mesh": None, "source": "app", "rescueStatus": schema.PENDING,
               "statusVersion": 0, "statusUpdatedBy": None,
               "chat": {"lastMessageAt": None, "lastSenderRole": None}}
        # Gateway sessions the phone knows: copied to the mesh sender's minimal document.
        delivery = ([fs.merge_write(f"{schema.MESH_DELIVERY}/{body.sosId}", {
            "sosId": body.sosId, "appSessionIds": body.sessionIds, "updatedAt": utc(time.time())})]
            if body.sessionIds else [])
        try:
            fs.commit([fs.create_now(path, {**doc, "firstSeenAt": None, "statusUpdatedAt": None, "updatedAt": None},
                                     ["firstSeenAt", "statusUpdatedAt", "updatedAt"])] + delivery)
            log.info("SOS #%s created from the app (uid=%s)", body.sosId, me)
            return JSONResponse({**status_view(body.sosId, {**doc}), "duplicate": False}, status_code=201)
        except AlreadyExists:
            pass
        # Already there: the mesh copy arrived first, or the app retried. Merge, never overwrite.
        for _ in range(3):
            cur = fs.get(path)
            if cur is None:
                raise TransientError("record changed during merge")
            f = cur.fields
            owner = f.get("ownerUid")
            if owner not in (None, me):
                log.warning("SOS #%s: claim by another phone refused (uid=%s)", body.sosId, me)
                raise HTTPException(409, CLAIM_REFUSED)
            if owner is None and (f.get("meshMessage") or "").strip() != body.meshMessage.strip():
                # Mesh-only SOS: only the phone that made it knows the exact packed text
                # (SOS ID + GPS + its own clock). Knowing the 8-character ID is not enough.
                log.warning("SOS #%s: claim with a different SOS text refused (uid=%s)", body.sosId, me)
                raise HTTPException(409, CLAIM_REFUSED)
            changes = {"ownerUid": me, "app": app_info}
            for k, v in (("location", location), ("battery", battery),
                         ("deviceCreatedAt", utc(body.deviceCreatedAt)), ("meshUserId", body.meshUserId)):
                if f.get(k) is None and v is not None:
                    changes[k] = v
            try:
                fs.commit([fs.update_now(path, {**changes, "updatedAt": None}, [*changes, "updatedAt"],
                                         ["updatedAt"], update_time=cur.update_time)] + delivery)
            except (PreconditionFailed, NotFound):
                continue
            log.info("SOS #%s merged with the app report (uid=%s)", body.sosId, me)
            return {**status_view(body.sosId, {**f, **changes}), "duplicate": True}
        raise TransientError("record kept changing; retry")

    @app.get("/api/sos")
    def my_sos(request: Request, me: str = Depends(uid)):
        limit("read", me, request)
        docs = client().run_query(SOS_PATH, where=[("ownerUid", "==", me)], limit=50)
        rows = [status_view(d.path.split("/")[-1], d.fields) for d in docs]
        return {"alerts": sorted(rows, key=lambda r: r["createdAt"] or "", reverse=True)}

    @app.get("/api/sos/{alert_id}")
    def one_sos(alert_id: str, request: Request, me: str = Depends(uid)):
        limit("read", me, request)
        if not schema.is_valid_sos_id(alert_id):
            raise HTTPException(404, "No SOS with this ID for this phone.")
        return status_view(alert_id, owned(f"{SOS_PATH}/{alert_id}", me).fields)

    # ---------------------------------------------------------------- messages

    @app.post("/api/messages")
    def post_message(body: MessageIn, request: Request, me: str = Depends(uid)):
        limit("write", me, request)
        fs = client()
        sos = owned(f"{SOS_PATH}/{body.alertId}", me)
        status = sos.fields.get("rescueStatus")
        if status in schema.TERMINAL_STATUSES:
            raise HTTPException(409, f"This emergency is closed ({status}).")
        path = f"{SOS_PATH}/{body.alertId}/{schema.MESSAGES}/u_{body.tag}"
        if status not in CHAT_OPEN:     # before approval: one message only (same rule as the mesh)
            mine = [m for m in fs.run_query(schema.MESSAGES, parent=f"{SOS_PATH}/{body.alertId}",
                                            where=[("senderRole", "==", schema.SENDER_USER)], limit=5)
                    if m.path != path]
            if mine:
                raise HTTPException(409, "Wait until the Rescue Centre confirms the SOS before sending more.")
        data = {"sosId": body.alertId, "text": body.message.strip(), "senderRole": schema.SENDER_USER,
                "senderUid": me, "clientCreatedAt": utc(body.clientCreatedAt), "viaApp": True, "viaMesh": False,
                "readByStaff": False}
        try:
            fs.commit([fs.create_now(path, {**data, "createdAt": None}, ["createdAt"]),
                       fs.update_now(f"{SOS_PATH}/{body.alertId}",
                                     {"chat": {"lastMessageAt": utc(time.time()), "lastSenderRole": "user"},
                                      "updatedAt": None}, ["chat", "updatedAt"], ["updatedAt"])])
            created = True
        except AlreadyExists:
            created = False                          # the same message sent again: kept once
        return JSONResponse({"messageId": f"u_{body.tag}", "alertId": body.alertId, "duplicate": not created},
                            status_code=201 if created else 200)

    @app.get("/api/messages")
    def my_messages(request: Request, alertId: str = Query(pattern=r"^[0-9A-F]{8}$"), me: str = Depends(uid)):
        limit("read", me, request)
        sos = owned(f"{SOS_PATH}/{alertId}", me)
        if sos.fields.get("rescueStatus") in schema.TERMINAL_STATUSES:
            return {"messages": [], "closed": True}
        out = []
        for m in client().run_query(schema.MESSAGES, parent=f"{SOS_PATH}/{alertId}", limit=200):
            f = m.fields
            out.append({"messageId": m.path.split("/")[-1], "alertId": alertId, "message": f.get("text"),
                        "messageType": "user" if f.get("senderRole") == schema.SENDER_USER else "rescue_reply",
                        "senderId": f.get("senderUid") if f.get("senderRole") == schema.SENDER_USER else "rescue_centre",
                        "timestamp": iso(f.get("createdAt") or f.get("clientCreatedAt")),
                        "deliveryStatus": "RECEIVED" if f.get("senderRole") == schema.SENDER_USER else "SENT"})
        out.sort(key=lambda m: m["timestamp"] or "")
        return {"messages": out, "closed": False}

    # ---------------------------------------------------------------- profile (users collection)

    @app.put("/api/users/me")
    def put_profile(body: ProfileIn, request: Request, me: str = Depends(uid)):
        limit("write", me, request)
        fs = client()
        data = {"userId": me, "name": body.name.strip(), "phone": body.phone.strip(),
                "emergencyContact": body.emergencyContact.strip()}
        path = f"{schema.USERS}/{me}"
        try:
            fs.commit([fs.create_now(path, {**data, "createdAt": None, "updatedAt": None}, ["createdAt", "updatedAt"])])
        except AlreadyExists:
            fs.commit([fs.update_now(path, {**data, "updatedAt": None}, [*data, "updatedAt"], ["updatedAt"])])
        return {**data}

    @app.get("/api/users/me")
    def get_profile(request: Request, me: str = Depends(uid)):
        limit("read", me, request)
        d = client().get(f"{schema.USERS}/{me}")
        f = d.fields if d else {}
        return {"userId": me, "name": f.get("name", ""), "phone": f.get("phone", ""),
                "emergencyContact": f.get("emergencyContact", ""), "createdAt": iso(f.get("createdAt"))}

    return app


app = create_cloud_app()

if __name__ == "__main__":
    import uvicorn

    from rescue_centre.cloud.logs import setup_logging
    # Cloud Run sets K_SERVICE: JSON log lines on stdout (Cloud Logging), nothing written to disk.
    setup_logging(stdout_json=bool(os.environ.get("K_SERVICE")) or os.environ.get("RESQNET_LOG_JSON") == "1")
    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")),
                access_log=False,                 # Cloud Run already logs every request
                server_header=False, proxy_headers=False,   # client IP: see client_ip()
                timeout_keep_alive=5, timeout_graceful_shutdown=8)
