"""Fake Node 4 receiver: GET /alerts exactly like node4_receiver.ino.

Behaviour copied from the firmware:
  * storeAlert(): ignore duplicates (sessionId, messageId); keep the newest 40
  * sessions table: max 8, latest lat/lon per session, LRU replacement
  * receivedAt = millis() since boot; seconds_ago = (now - receivedAt) / 1000
  * no ACK / reply logic needed: the bridge only reads /alerts

Test controls: advance(seconds), reboot(), mode = ok | http500 | garbage |
not_object | slow, stop()/start() to simulate Node 4 being unreachable.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_ALERTS = 40
MAX_SESSIONS = 8
PACKET_SOS = 1
PACKET_CHAT = 3


class FakeNode4:
    def __init__(self):
        self.lock = threading.Lock()
        self.alerts: list[dict] = []
        self.sessions: dict[int, dict] = {}
        self.uptime_ms = 60_000
        self.mode = "ok"
        self.raw_body: bytes | None = None
        self.slow_seconds = 3.0
        self.requests = 0
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    # ---------------------------------------------------------------- radio side

    def advance(self, seconds: float) -> None:
        with self.lock:
            self.uptime_ms += int(seconds * 1000)

    def reboot(self) -> None:
        with self.lock:
            self.alerts.clear()
            self.sessions.clear()
            self.uptime_ms = 1_000

    def receive(self, ptype: int, session: int, message_id: int, user: str, message: str) -> bool:
        """Like processPacket()+storeAlert(). Returns False for a duplicate."""
        with self.lock:
            for a in self.alerts:
                if a["sessionId"] == session and a["messageId"] == message_id:
                    return False
            if len(self.alerts) >= MAX_ALERTS:
                self.alerts.pop(0)
            self.alerts.append({"sessionId": session, "messageId": message_id,
                                "user": user[:23], "message": message, "type": ptype,
                                "receivedAt": self.uptime_ms})
            self._touch_session(session, user)
            return True

    def sos(self, session, message_id, message, user="USER_01"):
        return self.receive(PACKET_SOS, session, message_id, user, message)

    def chat(self, session, message_id, message, user="USER_01"):
        return self.receive(PACKET_CHAT, session, message_id, user, message)

    def location(self, session, lat, lon, user="USER_01"):
        with self.lock:
            s = self._touch_session(session, user)
            s.update(hasLocation=True, lat=lat, lon=lon, locationAt=self.uptime_ms)

    def _touch_session(self, session, user):
        if session not in self.sessions:
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=lambda k: self.sessions[k]["lastSeen"])
                del self.sessions[oldest]
            self.sessions[session] = {"user": user, "hasLocation": False}
        self.sessions[session]["lastSeen"] = self.uptime_ms
        return self.sessions[session]

    # ---------------------------------------------------------------- HTTP

    def alerts_json(self) -> dict:
        with self.lock:
            now = self.uptime_ms
            alerts = [{"sessionId": a["sessionId"], "id": a["messageId"],
                       "messageId": a["messageId"], "user": a["user"], "message": a["message"],
                       "type": a["type"], "receivedAt": a["receivedAt"],
                       "seconds_ago": (now - a["receivedAt"]) // 1000} for a in self.alerts]
            sessions = []
            for sid, s in self.sessions.items():
                d = {"sessionId": sid, "user": s["user"], "hasLocation": s["hasLocation"]}
                if s["hasLocation"]:
                    d.update(lat=round(s["lat"], 6), lon=round(s["lon"], 6),
                             locationAgoSeconds=(now - s["locationAt"]) // 1000)
                sessions.append(d)
            return {"alerts": alerts, "sessions": sessions}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, port: int | None = None) -> "FakeNode4":
        node = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                node.requests += 1
                if self.path != "/alerts":
                    self.send_error(404)
                    return
                if node.mode == "slow":
                    time.sleep(node.slow_seconds)
                if node.mode == "http500":
                    body, code = b"error", 500
                elif node.mode == "garbage":
                    body, code = node.raw_body or b"<html>not json", 200
                elif node.mode == "not_object":
                    body, code = b"[1,2,3]", 200
                else:
                    body, code = json.dumps(node.alerts_json()).encode(), 200
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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
