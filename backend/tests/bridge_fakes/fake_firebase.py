"""Fake Firebase (Auth + Firestore REST) on localhost, standard library only.

Implements what the bridge uses, with the real semantics:
  Auth   POST /identitytoolkit.googleapis.com/v1/accounts:signInWithPassword
         POST /securetoken.googleapis.com/v1/token
  Store  GET  /v1/projects/{p}/databases/(default)/documents/{path}
         POST /v1/projects/{p}/databases/(default)/documents:commit
           - atomic (all writes or none)
           - currentDocument.exists=false -> 409 ALREADY_EXISTS
           - currentDocument.exists=true  -> 404 NOT_FOUND if missing
           - currentDocument.updateTime   -> 400 FAILED_PRECONDITION if changed
           - updateMask (top-level fields)
  Security: ID token required; writes/reads checked with fake_rules (bridge
  part of firestore.rules); inactive/missing bridges/{uid} -> 403.

Failure injection: fail_next(), delay, deny_all, stop()/start().
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rescue_centre.bridge.firestore_rest import decode_fields, encode_fields, format_timestamp

from . import fake_rules

API_KEY = "fake-api-key"


class FakeFirebase:
    def __init__(self, project: str = "demo-resqnet"):
        self.project = project
        self.lock = threading.Lock()
        self.docs: dict[str, dict] = {}        # path -> {"fields", "updateTime"}
        self.users: dict[str, dict] = {}       # email -> {password, uid, disabled}
        self.tokens: dict[str, tuple[str, float]] = {}
        self.refresh_tokens: dict[str, str] = {}
        self.token_lifetime = 3600
        self.failures: list[tuple[int, str]] = []
        self.delay = 0.0          # before handling any request
        self.reply_delay = 0.0    # after a commit was APPLIED (lost/late answer)
        self.deny_all = False
        self.commits = 0
        self.sign_ins = 0
        self.refreshes = 0
        self.request_log: list[str] = []
        self._tick = 0
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    # ---------------------------------------------------------------- setup helpers

    def add_bridge_user(self, email="bridge@test.local", password="pw-123456",
                        uid="bridgeUid1", active=True) -> str:
        self.users[email] = {"password": password, "uid": uid, "disabled": False}
        self.seed(f"bridges/{uid}", {"active": active, "displayName": "Bridge"})
        return uid

    def seed(self, path: str, data: dict) -> None:
        """Write directly, bypassing rules (like withSecurityRulesDisabled)."""
        with self.lock:
            self.docs[path] = {"fields": encode_fields(data), "updateTime": self._next_time()}

    def get_doc(self, path: str) -> dict | None:
        with self.lock:
            d = self.docs.get(path)
            return decode_fields(d["fields"]) if d else None

    def paths(self, prefix: str = "") -> list[str]:
        with self.lock:
            return sorted(p for p in self.docs if p.startswith(prefix))

    def fail_next(self, n: int = 1, code: int = 503, status: str = "UNAVAILABLE") -> None:
        self.failures.extend([(code, status)] * n)

    def expire_all_tokens(self) -> None:
        with self.lock:
            self.tokens.clear()

    def _next_time(self) -> str:
        self._tick += 1
        base = datetime(2026, 12, 2, tzinfo=timezone.utc) + timedelta(microseconds=self._tick)
        return format_timestamp(base)

    # ---------------------------------------------------------------- server

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def identity_url(self):
        return f"{self.url}/identitytoolkit.googleapis.com/v1"

    def token_url(self):
        return f"{self.url}/securetoken.googleapis.com/v1"

    def firestore_url(self):
        return f"{self.url}/v1"

    def start(self, port: int | None = None) -> "FakeFirebase":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # client already gave up (timeout test)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def do_GET(self):  # noqa: N802
                fake._route(self, "GET")

            def do_POST(self):  # noqa: N802
                fake._route(self, "POST")

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port if port is not None else self.port),
                                           Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ---------------------------------------------------------------- routing

    @staticmethod
    def _err(h, code, status, message=""):
        h._send(code, {"error": {"code": code, "status": status, "message": message or status}})

    def _route(self, h, method):
        parsed = urllib.parse.urlparse(h.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        body = h._body()
        self.request_log.append(f"{method} {path}")
        if self.delay:
            time.sleep(self.delay)

        if path.startswith("/identitytoolkit.googleapis.com/") or path.startswith(
                "/securetoken.googleapis.com/"):
            return self._auth(h, path, query, body)

        if self.failures:
            code, status = self.failures.pop(0)
            return self._err(h, code, status, "injected failure")

        uid = self._uid(h)
        if uid is None:
            return self._err(h, 401, "UNAUTHENTICATED", "missing or expired token")

        root = f"/v1/projects/{self.project}/databases/(default)/documents"
        if method == "POST" and path == root + ":commit":
            return self._commit(h, uid, json.loads(body or b"{}"))
        if method == "GET" and path.startswith(root + "/"):
            return self._get(h, uid, path[len(root) + 1:])
        return self._err(h, 404, "NOT_FOUND", "no such endpoint")

    # ---------------------------------------------------------------- auth

    def _auth(self, h, path, query, body):
        if query.get("key", [""])[0] != API_KEY:
            return h._send(400, {"error": {"code": 400,
                                           "message": "API key not valid. Please pass a valid API key."}})
        if path.endswith("accounts:signInWithPassword"):
            req = json.loads(body or b"{}")
            u = self.users.get(req.get("email"))
            if not u or u["password"] != req.get("password"):
                return h._send(400, {"error": {"code": 400, "message": "INVALID_LOGIN_CREDENTIALS"}})
            if u["disabled"]:
                return h._send(400, {"error": {"code": 400, "message": "USER_DISABLED"}})
            self.sign_ins += 1
            tok, ref = self._issue(u["uid"])
            return h._send(200, {"idToken": tok, "refreshToken": ref,
                                 "expiresIn": str(self.token_lifetime), "localId": u["uid"]})
        if path.endswith("/token"):
            form = urllib.parse.parse_qs(body.decode())
            ref = form.get("refresh_token", [""])[0]
            uid = self.refresh_tokens.get(ref)
            if not uid:
                return h._send(400, {"error": {"code": 400, "message": "INVALID_REFRESH_TOKEN"}})
            self.refreshes += 1
            tok, new_ref = self._issue(uid)
            return h._send(200, {"id_token": tok, "refresh_token": new_ref,
                                 "expires_in": str(self.token_lifetime), "user_id": uid})
        return self._err(h, 404, "NOT_FOUND")

    def _issue(self, uid):
        tok = "tok_" + secrets.token_hex(8)
        ref = "ref_" + secrets.token_hex(8)
        with self.lock:
            self.tokens[tok] = (uid, time.time() + self.token_lifetime)
            self.refresh_tokens[ref] = uid
        return tok, ref

    def _uid(self, h):
        auth = h.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        with self.lock:
            t = self.tokens.get(auth[7:])
        if not t or t[1] < time.time():
            return None
        return t[0]

    def _is_bridge(self, uid):
        d = self.docs.get(f"bridges/{uid}")
        return bool(d) and decode_fields(d["fields"]).get("active") is True

    # ---------------------------------------------------------------- firestore

    def _get(self, h, uid, path):
        parts = path.split("/")
        with self.lock:
            allowed = (not self.deny_all and self._is_bridge(uid)
                       and fake_rules.bridge_can_read(parts)
                       and (parts[0] != "bridges" or parts[1] == uid))
            if parts[0] == "bridges" and len(parts) == 2 and parts[1] == uid:
                allowed = not self.deny_all  # own bridges doc is readable even if inactive
            if not allowed:
                return self._err(h, 403, "PERMISSION_DENIED", "Missing or insufficient permissions.")
            d = self.docs.get(path)
            if d is None:
                return self._err(h, 404, "NOT_FOUND", f"Document {path} not found")
            return h._send(200, {"name": path, "fields": d["fields"], "updateTime": d["updateTime"]})

    def _commit(self, h, uid, req):
        root = f"projects/{self.project}/databases/(default)/documents/"
        with self.lock:
            staged = {}
            for w in req.get("writes", []):
                upd = w["update"]
                path = upd["name"][len(root):]
                before_raw = staged.get(path, self.docs.get(path))
                pre = w.get("currentDocument") or {}
                if pre.get("exists") is False and before_raw is not None:
                    return self._err(h, 409, "ALREADY_EXISTS", f"Document already exists: {path}")
                if pre.get("exists") is True and before_raw is None:
                    return self._err(h, 404, "NOT_FOUND", f"No document to update: {path}")
                if "updateTime" in pre and (before_raw is None
                                            or before_raw["updateTime"] != pre["updateTime"]):
                    return self._err(h, 400, "FAILED_PRECONDITION",
                                     "the stored version does not match the required base version")
                fields = dict(upd.get("fields", {}))
                if "updateMask" in w:
                    new_fields = dict(before_raw["fields"]) if before_raw else {}
                    for f in w["updateMask"]["fieldPaths"]:
                        if "." in f:
                            return self._err(h, 400, "INVALID_ARGUMENT", "fake: nested masks unsupported")
                        if f in fields:
                            new_fields[f] = fields[f]
                        else:
                            new_fields.pop(f, None)
                else:
                    new_fields = fields
                before = decode_fields(before_raw["fields"]) if before_raw else None
                after = decode_fields(new_fields)
                if self.deny_all or not self._is_bridge(uid) or not fake_rules.bridge_can_write(
                        uid, path.split("/"), before, after):
                    return self._err(h, 403, "PERMISSION_DENIED",
                                     f"Missing or insufficient permissions ({path}).")
                staged[path] = {"fields": new_fields, "updateTime": None}
            results = []
            for path, d in staged.items():
                d["updateTime"] = self._next_time()
                self.docs[path] = d
                results.append({"updateTime": d["updateTime"]})
            self.commits += 1
            commit_time = self._next_time()
        if self.reply_delay:
            time.sleep(self.reply_delay)
        return h._send(200, {"writeResults": results, "commitTime": commit_time})
