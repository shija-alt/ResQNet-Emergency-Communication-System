"""Fake Node 4 reply API (protocol v3) for mesh-sender unit tests.

The end-to-end tests use the REAL firmware compiled for the host instead
(tests/test_e2e_firmware_sim.py); this fake only lets the sender logic be
tested quickly and deterministically.
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeNode4Replies:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions: set[int] = set()
        self.replies: dict[tuple[int, int], dict] = {}
        self.packets_sent: list[tuple[int, int, str]] = []   # what went on the air
        self.auto_ack = False
        self.radio_fails = False
        self.port = 0
        self._server = None

    # test controls
    def ack(self, session=None, reply_id=None):
        with self.lock:
            for (s, r), e in self.replies.items():
                if (session is None or s == session) and (reply_id is None or r == reply_id):
                    e["state"] = "ACKED"

    def fail_all(self):
        with self.lock:
            for e in self.replies.values():
                if e["state"] == "PENDING":
                    e["state"] = "FAILED"

    def reboot(self):
        with self.lock:
            self.sessions.clear()
            self.replies.clear()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def start(self, port=None):
        node = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):  # noqa: N802
                if self.path.startswith("/api/replies"):
                    with node.lock:
                        out = [{"replyId": r, "sessionId": s, "state": e["state"],
                                "sends": e["sends"], "ageSeconds": 0, "ackedAgoSeconds": None}
                               for (s, r), e in node.replies.items()]
                    return self._send(200, {"replies": out})
                self._send(404, {})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in urllib.parse.parse_qs(
                    self.rfile.read(n).decode()).items()}
                if self.path != "/api/reply":
                    return self._send(404, {})
                sid = int(form.get("sessionId", "0") or 0)
                msg = form.get("message", "").strip()
                rid = int(form.get("replyId", "0") or 0)
                if sid == 0 or not msg:
                    return self._send(400, {"error": "Missing sessionId or empty message"})
                with node.lock:
                    if sid not in node.sessions:
                        if form.get("allowUnknownSession") != "1":
                            return self._send(404, {"error": "Session not found"})
                        node.sessions.add(sid)
                    if node.radio_fails:
                        return self._send(500, {"sent": False, "error": "ESP-NOW send failed"})
                    e = node.replies.get((sid, rid))
                    if e is not None:
                        dup = True
                        if e["state"] == "FAILED":
                            e.update(state="PENDING", sends=e["sends"] + 1)
                            node.packets_sent.append((sid, rid, msg))
                    else:
                        dup = False
                        e = {"state": "ACKED" if node.auto_ack else "PENDING", "sends": 1}
                        node.replies[(sid, rid)] = e
                        node.packets_sent.append((sid, rid, msg))
                    return self._send(200, {"sent": True, "replyId": rid, "state": e["state"],
                                            "duplicate": dup})

            def log_message(self, *a):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port if port is not None else self.port), H)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
