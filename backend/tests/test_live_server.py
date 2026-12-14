"""Local Rescue Centre backend with a FAKE Node 4 (firmware-shaped HTTP, not a board).

Run:  cd backend  &&  python -m unittest tests.test_live_server -v
"""

import http.cookiejar
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn

from live_server import create_app
from rescue_centre.bridge import queue_store as qs
from rescue_centre.local import network
from rescue_centre.local.db import LocalDB, WorkflowError
from rescue_centre.local.users import Users
from rescue_centre.packet_parser import parse_status_line
from tests.bridge_fakes.fake_node4 import FakeNode4
from tests.phase3_fakes.fake_node4_replies import FakeNode4Replies

SOS = "A1B2C3D4"
SOS_TEXT = f"MEDICAL SOS #{SOS} @12.97160,77.59456 T1764590000 B15%T"


class FakeBoard:
    """One address like the real Node 4: /alerts, /api/reply, /api/replies, /api/network."""

    def __init__(self):
        self.radio = FakeNode4()
        self.replies = FakeNode4Replies().start()
        self.network = None                   # None = old firmware (404)
        self.busy = self.max_busy = 0
        self.lock = threading.Lock()
        self.via = {}
        self.server = None
        self.port = 0

    def start(self):
        board = self

        class H(BaseHTTPRequestHandler):
            def _answer(self, code, body: bytes):
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _forward(self, data=None):
                try:
                    with urllib.request.urlopen(board.replies.url + self.path, data=data, timeout=5) as r:
                        self._answer(r.status, r.read())
                except urllib.error.HTTPError as e:
                    self._answer(e.code, e.read())

            def _handle(self, fn):
                with board.lock:
                    board.busy += 1
                    board.max_busy = max(board.max_busy, board.busy)
                try:
                    time.sleep(0.01)
                    fn()
                finally:
                    with board.lock:
                        board.busy -= 1

            def do_GET(self):  # noqa: N802
                def go():
                    if self.path == "/alerts":
                        d = board.radio.alerts_json()
                        for a in d["alerts"]:
                            if a["messageId"] in board.via:
                                a["via"] = board.via[a["messageId"]]
                        return self._answer(200, json.dumps(d).encode())
                    if self.path == "/api/network":
                        return self._answer(200 if board.network else 404,
                                            json.dumps(board.network or {}).encode())
                    self._forward()
                self._handle(go)

            def do_POST(self):  # noqa: N802
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._handle(lambda: self._forward(data))

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None

    def sent(self):
        return [p[2] for p in self.replies.packets_sent]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.board = FakeBoard().start()
        with Users(self.tmp / "users.db") as u:
            u.add("op1", "Asha", "operator", "correct-horse")
            u.add("view1", "Guest", "viewer", "only-looking")
        self.start()
        self.op = self.session("op1", "correct-horse")

    def start(self):
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(self.tmp / "live.db", self.board.url, interval=0.15, network_interval=0.2),
            host="127.0.0.1", port=0, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.05)
        self.url = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(20)

    def tearDown(self):
        self.stop()
        self.board.stop()
        self.board.replies.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session(self, user=None, password=None):
        o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        if user:
            self.assertEqual(self.post(o, "/api/auth/login", {"username": user, "password": password})[0], 200)
        return o

    def post(self, o, path, body=None, ctype="application/json", host=None):
        h = {"Content-Type": ctype}
        if host:
            h["Host"] = host
        try:
            with o.open(urllib.request.Request(self.url + path, data=json.dumps(body or {}).encode(),
                                               headers=h), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            text = e.read()
            return e.code, json.loads(text) if text.startswith(b"{") else text

    def get(self, path="/api/live/state", o=None):
        with (o or self.op).open(self.url + path, timeout=5) as r:
            return json.loads(r.read())

    def wait(self, check):
        end = time.time() + 10
        while time.time() < end:
            s = self.get()
            if check(s):
                return s
            time.sleep(0.1)
        self.fail(f"timed out; last state: {json.dumps(s)[:1500]}")

    def new_sos(self, session=111, mid=7, text=SOS_TEXT):
        self.board.radio.sos(session, mid, text)
        return self.wait(lambda s: any(session in r["sessionIds"] for r in s["records"]))

    def rec(self, s, sos=SOS):
        return next(r for r in s["records"] if r["sosId"] == sos)

    def approve(self, sos=SOS):
        return self.post(self.op, f"/api/live/sos/{sos}/approve")

    def reply(self, text, client="client-0001", o=None, sos=SOS):
        return self.post(o or self.op, f"/api/live/sos/{sos}/reply", {"text": text, "clientId": client})


class Data(Base):
    def test_real_fields_reach_the_api(self):
        self.board.via[7] = "alt"
        self.new_sos()
        self.board.radio.chat(111, 8, "[K7Q2] Water is rising")
        self.board.radio.location(111, 12.98, 77.6)
        s = self.wait(lambda x: x["messages"] and x["locations"])
        r = self.rec(s)
        self.assertEqual((r["category"], r["meshUserId"], r["rescueStatus"]), ("MEDICAL", "USER_01", "PENDING"))
        self.assertEqual((r["sessionIds"], r["messageIds"], r["routes"]), ([111], [7], ["alt"]))
        self.assertEqual(r["battery"], {"percent": 15, "isTest": True})
        self.assertEqual(r["liveLocation"]["lat"], 12.98)
        self.assertEqual(r["initialMessage"], "Water is rising")
        self.assertEqual(self.get("/api/live/alerts")["node4"]["alerts"][0]["messageId"], 7)

    def test_nothing_is_invented(self):
        self.new_sos(5, 1, "HELP")
        s = self.new_sos(6, 2, f"FIRE SOS #{SOS} @NOGPS T1764590000")
        self.assertFalse(self.rec(s, "session-5")["hasSosId"])
        self.assertIsNone(self.rec(s)["location"])
        self.assertEqual(self.rec(s)["routes"], [])        # old firmware: no route
        self.assertEqual(self.approve("session-5")[0], 409)
        self.assertEqual(self.board.sent(), [])

    def test_retry_on_new_session_is_one_record(self):
        self.new_sos(1, 1)
        s = self.new_sos(2, 2)
        self.assertEqual(len(s["records"]), 1)

    def test_page_served(self):
        with self.op.open(self.url + "/", timeout=5) as r:
            self.assertIn("source=hardware", r.url)


class Accounts(Base):
    def test_no_login_no_data(self):
        for path in ("/api/live/state", "/api/live/alerts", "/api/auth/me"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get(path, self.session())
            self.assertEqual(e.exception.code, 401)
        self.assertEqual(self.post(self.session(), f"/api/live/sos/{SOS}/approve")[0], 401)

    def test_viewer_cannot_decide_or_reply(self):
        self.new_sos()
        v = self.session("view1", "only-looking")
        self.assertEqual(self.post(v, f"/api/live/sos/{SOS}/approve")[0], 403)
        self.assertEqual(self.post(v, f"/api/live/sos/{SOS}/reject", {"reason": "x"})[0], 403)
        self.approve()
        self.assertEqual(self.reply("hi", o=v)[0], 403)
        self.assertEqual(self.get("/api/auth/me", v)["role"], "viewer")

    def test_wrong_password_and_slow_down(self):
        o = self.session()
        codes = [self.post(o, "/api/auth/login", {"username": "op1", "password": "bad"})[0] for _ in range(6)]
        self.assertEqual(codes, [401] * 5 + [429])

    def test_other_web_pages_cannot_use_the_login(self):
        self.new_sos()
        self.assertEqual(self.post(self.op, f"/api/live/sos/{SOS}/approve", ctype="text/plain")[0], 415)
        self.assertEqual(self.post(self.op, f"/api/live/sos/{SOS}/approve", host="evil.example")[0], 400)

    def test_logout_and_disabled_account(self):
        self.post(self.op, "/api/auth/logout")
        with self.assertRaises(urllib.error.HTTPError):
            self.get()
        self.op = self.session("op1", "correct-horse")
        with Users(self.tmp / "users.db") as u:
            u.disable("op1")
        with self.assertRaises(urllib.error.HTTPError):
            self.get()

    def test_password_is_not_stored(self):
        self.assertNotIn(b"correct-horse", (self.tmp / "users.db").read_bytes())


class Approval(Base):
    def test_ack_is_not_approval(self):
        self.new_sos()
        self.board.radio.location(111, 1.0, 2.0)
        s = self.wait(lambda x: x["locations"])
        self.assertEqual(self.rec(s)["rescueStatus"], "PENDING")
        self.assertEqual(self.board.sent(), [])

    def test_approve_sends_a_real_notice_and_records_who(self):
        self.new_sos()
        self.assertEqual(self.approve()[0], 200)
        s = self.wait(lambda x: x["notices"])
        self.assertEqual(self.board.sent(), [f"#{SOS} ST1 APPROVED"])
        self.assertEqual(parse_status_line(self.board.sent()[0]).status, "APPROVED")
        r = self.rec(s)
        self.assertEqual((r["rescueStatus"], r["decidedBy"], r["decidedName"]), ("APPROVED", "op1", "Asha"))
        self.assertTrue(r["decidedAt"])
        self.assertEqual(s["notices"][0]["state"], "ACCEPTED_BY_RECEIVER")
        self.board.replies.ack()
        self.wait(lambda x: x["notices"][0]["state"] == "REACHED_GATEWAY")

    def test_reject_with_reason_keeps_record_and_locks_chat(self):
        self.new_sos()
        self.assertEqual(self.post(self.op, f"/api/live/sos/{SOS}/reject", {"reason": "Test only"})[0], 200)
        s = self.wait(lambda x: x["notices"])
        self.assertEqual(self.board.sent(), [f"#{SOS} ST1 REJECTED Test only"])
        self.assertEqual((self.rec(s)["rescueStatus"], self.rec(s)["reason"]), ("REJECTED", "Test only"))
        self.assertEqual(self.reply("hello")[0], 409)
        self.board.radio.chat(111, 9, "[AAAA] hello?")
        s = self.wait(lambda x: self.rec(x)["blockedMessages"] == 1)
        self.assertEqual(s["messages"], [])

    def test_reject_reason_is_optional(self):
        self.new_sos()
        self.assertEqual(self.post(self.op, f"/api/live/sos/{SOS}/reject", {})[0], 200)

    def test_second_decision_is_refused(self):
        self.new_sos()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.approve()[0])) for _ in range(5)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), [200, 409, 409, 409, 409])
        self.assertEqual(self.post(self.op, f"/api/live/sos/{SOS}/reject", {})[0], 409)
        self.wait(lambda x: x["notices"])
        self.assertEqual(len(self.board.sent()), 1)

    def test_decisions_are_separate_per_sos(self):
        self.new_sos()
        self.new_sos(222, 9, "FIRE SOS #C0FFEE42 @NOGPS T1764590000")
        self.approve()
        s = self.get()
        self.assertEqual(self.rec(s, "C0FFEE42")["rescueStatus"], "PENDING")
        self.assertEqual(self.reply("x", sos="C0FFEE42")[0], 409)
        self.assertEqual(self.approve("DEADBEEF")[0], 404)

    def test_sos_seen_again_after_decision_stays_decided(self):
        self.new_sos()
        self.approve()
        s = self.new_sos(333, 12)
        self.assertEqual(self.rec(s)["rescueStatus"], "APPROVED")


class OneMessageRule(Base):
    def test_only_one_message_before_approval(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] first")
        self.board.radio.chat(111, 9, "[BBBB] second")
        self.board.radio.chat(111, 10, "third, no tag")
        s = self.wait(lambda x: self.rec(x)["blockedMessages"] == 2)
        self.assertEqual([m["text"] for m in s["messages"]], ["first"])
        self.assertTrue(s["messages"][0]["initial"])

    def test_retry_of_the_first_message_is_not_a_second_one(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] first")
        self.board.radio.chat(111, 9, "[AAAA] first")      # same tag, new packet number
        self.wait(lambda x: x["messages"])
        time.sleep(0.6)
        s = self.get()
        self.assertEqual((len(s["messages"]), self.rec(s)["blockedMessages"]), (1, 0))

    def test_chat_opens_after_approval_and_blocked_stays_blocked(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] first")
        self.board.radio.chat(111, 9, "[BBBB] too early")
        self.wait(lambda x: self.rec(x)["blockedMessages"] == 1)
        self.approve()
        self.board.radio.chat(111, 10, "[CCCC] after approval")
        s = self.wait(lambda x: len(x["messages"]) == 2)
        self.assertEqual([m["text"] for m in s["messages"]], ["first", "after approval"])

    def test_message_under_another_user_id_is_not_accepted(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] hi", user="SOMEONE")
        self.wait(lambda x: self.rec(x)["blockedMessages"] == 1)


class Replies(Base):
    def test_reply_goes_through_the_mesh_once_with_real_states(self):
        self.new_sos()
        self.assertEqual(self.reply("too soon")[0], 409)
        self.approve()
        self.assertEqual(self.reply("Help is coming")[1]["delivery"], "QUEUED")
        self.reply("Help is coming")                        # same click twice
        s = self.wait(lambda x: any(m.get("meshDelivery") == "ACCEPTED_BY_RECEIVER" for m in x["messages"]))
        self.assertEqual(self.board.sent().count("Help is coming"), 1)
        self.assertEqual({p[0] for p in self.board.replies.packets_sent}, {111})
        self.assertEqual(s["messages"][-1]["senderName"], "Asha")
        self.board.replies.ack()
        self.wait(lambda x: x["messages"][-1]["meshDelivery"] == "REACHED_GATEWAY")

    def test_not_shown_as_sent_while_node4_is_away(self):
        self.new_sos()
        self.approve()
        self.wait(lambda x: x["notices"])
        self.board.stop()
        self.wait(lambda x: not x["node4"]["lastPollOk"])
        self.reply("Are you safe?")
        time.sleep(0.6)
        self.assertEqual(self.get()["messages"][-1]["meshDelivery"], "QUEUED")
        self.board.start()
        self.wait(lambda x: x["messages"][-1]["meshDelivery"] == "ACCEPTED_BY_RECEIVER")

    def test_gateway_silence_is_failed_not_delivered(self):
        self.new_sos()
        self.approve()
        self.reply("hello")
        self.wait(lambda x: x["messages"] and x["messages"][-1]["meshDelivery"] == "ACCEPTED_BY_RECEIVER")
        self.board.replies.fail_all()
        self.wait(lambda x: x["messages"][-1]["meshDelivery"] == "FAILED")

    def test_bad_texts(self):
        self.new_sos()
        self.approve()
        for i, text in enumerate(("  ", "x" * 57, "സ" * 19, "a\nb", f"#{SOS} ST9 RESOLVED")):
            self.assertEqual(self.reply(text, f"client-bad-{i}")[0], 409, text)

    def test_one_request_at_a_time_to_node4(self):
        self.new_sos()
        self.approve()
        for i in range(4):
            self.reply(f"m{i}", f"client-000{i}")
        self.wait(lambda x: sum(m.get("meshDelivery") == "ACCEPTED_BY_RECEIVER" for m in x["messages"]) == 4)
        self.assertEqual([t for t in self.board.sent() if t.startswith("m")], ["m0", "m1", "m2", "m3"])
        self.assertEqual(self.board.max_busy, 1)

    def test_read_mark(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] first")
        self.wait(lambda x: x["messages"] and not x["messages"][0]["readByStaff"])
        self.post(self.op, f"/api/live/sos/{SOS}/read")
        self.assertTrue(self.get()["messages"][0]["readByStaff"])


class Restart(Base):
    def test_everything_survives_a_restart(self):
        self.new_sos()
        self.board.radio.chat(111, 8, "[AAAA] first")
        self.board.radio.chat(111, 9, "[BBBB] second")
        self.wait(lambda x: self.rec(x)["blockedMessages"] == 1)
        self.approve()
        self.reply("On our way")
        self.wait(lambda x: len(self.board.sent()) == 2)
        before = self.get()
        self.stop()
        self.start()
        time.sleep(0.6)
        s = self.get()
        self.assertEqual(self.rec(s)["decidedName"], "Asha")
        self.assertEqual([m["text"] for m in s["messages"]], [m["text"] for m in before["messages"]])
        self.assertEqual(self.rec(s)["blockedMessages"], 1)
        self.assertGreaterEqual(len(s["activity"]), 5)
        self.assertEqual(len(self.board.sent()), 2)          # nothing sent again
        self.assertEqual(self.reply("again", "client-0002")[0], 200)

    def test_decision_made_while_node4_is_off_is_sent_later(self):
        self.new_sos()
        self.board.stop()
        self.wait(lambda x: not x["node4"]["lastPollOk"])
        self.approve()
        self.stop()
        self.start()
        self.board.start()
        self.wait(lambda x: x["notices"])
        self.assertEqual(self.board.sent(), [f"#{SOS} ST1 APPROVED"])


class Network(Base):
    def test_old_firmware_means_unknown(self):
        s = self.wait(lambda x: x["node4"]["lastPollOk"])
        self.assertEqual([n["state"] for n in s["nodes"]], ["unknown", "unknown", "unknown", "online"])

    def test_states_come_from_measurements(self):
        self.board.network = {"node": "receiver", "protocol": 3,
                              "gateway": {"heardAgo": 4, "heartbeat": True, "via": "main"},
                              "main": {"probeOkAgo": 3, "probeFails": 0, "forwardedAgo": 4, "rssi": -51},
                              "alt": {"probeOkAgo": None, "probeFails": 5, "forwardedAgo": None, "rssi": None}}
        s = self.wait(lambda x: x["nodes"][1]["state"] == "online")
        self.assertEqual([n["state"] for n in s["nodes"]], ["online", "online", "offline", "online"])
        self.assertEqual((s["nodes"][1]["rssi"], s["nodes"][2]["rssi"]), (-51, None))
        self.wait(lambda x: any("Node 3" in a["text"] and "offline" in a["text"] for a in x["activity"]))
        self.board.stop()
        s = self.wait(lambda x: x["nodes"][3]["state"] == "offline")
        self.assertEqual([n["state"] for n in s["nodes"]][:3], ["unknown"] * 3)
        self.assertTrue(s["nodes"][1]["lastSeen"])


class NetworkRules(unittest.TestCase):
    NOW = 1_800_000_000.0

    def states(self, gw=None, main=None, alt=None, up=True, age=0.0):
        net = {"gateway": gw or {}, "main": main or {}, "alt": alt or {}}
        n4 = {"last_poll_ok": up, "last_seen_at": self.NOW - 1, "last_poll_at": self.NOW}
        return {n["id"]: n for n in network.compute(self.NOW, n4, net, self.NOW - age, {}, None)}

    def test_old_contact_is_not_online(self):
        s = self.states(main={"probeOkAgo": 45, "probeFails": 0})
        self.assertEqual(s["node2"]["state"], "unknown")
        self.assertEqual(s["node2"]["lastSeen"], self.NOW - 45)

    def test_gateway_is_never_online_just_because_node4_is(self):
        self.assertEqual(self.states()["node1"]["state"], "unknown")

    def test_gateway_offline_only_if_its_heartbeat_stopped_and_a_relay_works(self):
        gw = {"heardAgo": 90, "heartbeat": True, "via": "main"}
        self.assertEqual(self.states(gw)["node1"]["state"], "unknown")
        self.assertEqual(self.states(gw, {"probeOkAgo": 2})["node1"]["state"], "offline")
        self.assertEqual(self.states({**gw, "heartbeat": False}, {"probeOkAgo": 2})["node1"]["state"], "unknown")

    def test_stale_report_is_not_used(self):
        self.assertEqual(self.states(main={"probeOkAgo": 1}, age=60)["node2"]["state"], "unknown")

    def test_nonsense_values(self):
        self.assertEqual(self.states(main={"probeOkAgo": "x", "probeFails": None})["node2"]["state"], "unknown")


class Units(unittest.TestCase):
    def test_empty_database_and_reason_limit(self):
        with LocalDB(":memory:") as db:
            q = qs.QueueStore(":memory:")
            db.process(q)
            with self.assertRaises(WorkflowError):
                db.decide("X", "APPROVED", {"username": "a", "name": "A"})
            with self.assertRaises(WorkflowError):
                db.decide("X", "RESOLVED", {"username": "a", "name": "A"})
            q.close()

    def test_local_mode_never_loads_firebase(self):
        import subprocess
        code = ("import sys, live_server; live_server.create_app('x/q.db'); "
                "print([m for m in sys.modules if m.startswith(('firebase_admin', 'google.cloud'))])")
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr)


if __name__ == "__main__":
    unittest.main()
