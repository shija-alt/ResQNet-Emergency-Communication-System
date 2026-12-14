"""Phase 2 bridge end-to-end: real bridge threads + fake Node 4 + fake Firebase.

Everything goes over real HTTP on localhost, exactly as on the Rescue
Centre laptop, only with fakes instead of the ESP32 and Google servers.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import json
import socket
import time
import unittest
import urllib.request

from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.config import BridgeConfig
from rescue_centre.bridge.runner import Bridge

from tests.bridge_fakes.fake_firebase import API_KEY, FakeFirebase
from tests.bridge_fakes.fake_node4 import FakeNode4
from tests.bridge_fakes.helpers import SESSION_A, SESSION_B, SOS_GPS, SOS_NOGPS, TempDirTest


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until(pred, timeout=20.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class EndToEndTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.node4 = FakeNode4().start()
        self.fb = FakeFirebase().start()
        self.uid = self.fb.add_bridge_user()
        self.bridges = []

    def tearDown(self):
        for b in self.bridges:
            b.stop()
        self.node4.stop()
        self.fb.stop()
        super().tearDown()

    def cfg(self, status_port=0) -> BridgeConfig:
        return BridgeConfig(
            project_id=self.fb.project, api_key=API_KEY, email="bridge@test.local",
            password="pw-123456", node4_url=self.node4.url, poll_interval=0.5,
            node4_timeout=1.0, firestore_timeout=1.5, db_path=str(self.db_path),
            status_port=status_port, node_status_interval=1.0,
            firestore_base_url=self.fb.firestore_url(), identity_url=self.fb.identity_url(),
            token_url=self.fb.token_url(), use_proxy_for_firebase=False)

    def start_bridge(self, **kw) -> Bridge:
        b = Bridge(self.cfg(**kw))
        b.start()
        self.bridges.append(b)
        return b

    def counts(self):
        s = qs.QueueStore(self.db_path)
        try:
            return s.counts()
        finally:
            s.close()

    # ------------------------------------------------------------------

    def test_full_flow_sos_chat_location_node_status_and_status_page(self):
        port = free_port()
        self.node4.sos(SESSION_A, 10, SOS_GPS)
        self.node4.chat(SESSION_A, 11, "[K7Q2] Water is rising")
        self.node4.location(SESSION_A, 12.97161, 77.59457)
        self.start_bridge(status_port=port)

        self.assertTrue(wait_until(lambda: self.counts()[qs.SYNCED] == 3), self.counts())
        self.assertEqual(self.fb.get_doc("sos_requests/A1B2C3D4")["rescueStatus"], "PENDING")
        self.assertIsNotNone(self.fb.get_doc("sos_requests/A1B2C3D4/messages/u_K7Q2"))
        self.assertEqual(len(self.fb.paths("sos_requests/A1B2C3D4/locations/")), 1)
        self.assertTrue(wait_until(lambda: self.fb.get_doc("nodes/node4") is not None))
        self.assertTrue(self.fb.get_doc("nodes/node4")["lastPollOk"])

        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/status", timeout=5) as r:
            status = json.loads(r.read())
        self.assertEqual(status["queue"]["SYNCED"], 3)
        self.assertTrue(status["node4"]["lastPollOk"])
        self.assertTrue(status["firebase"]["online"])

    def test_internet_loss_ack_honesty_and_automatic_resync(self):
        fb_port = self.fb.port
        self.fb.stop()                                   # no internet at the Rescue Centre
        self.start_bridge()
        self.node4.sos(SESSION_A, 10, SOS_GPS)          # Node 4 has it = Gateway got its ACK
        self.node4.sos(SESSION_B, 20, SOS_NOGPS)
        self.assertTrue(wait_until(lambda: self.counts()[qs.PENDING] == 2))
        time.sleep(1.5)
        c = self.counts()
        self.assertEqual(c[qs.SYNCED], 0)               # never reported as synced
        self.assertEqual(c[qs.PENDING], 2)

        self.fb.start(fb_port)                           # internet back
        self.assertTrue(wait_until(lambda: self.counts()[qs.SYNCED] == 2, timeout=30),
                        self.counts())
        self.assertEqual(len(self.fb.paths("sos_requests/")), 2)

    def test_restart_while_offline_then_sync_without_duplicates(self):
        fb_port = self.fb.port
        self.fb.stop()
        b1 = self.start_bridge()
        self.node4.sos(SESSION_A, 10, SOS_GPS)
        self.node4.chat(SESSION_A, 11, "[K7Q2] hi")
        self.assertTrue(wait_until(lambda: self.counts()[qs.PENDING] == 2))
        b1.stop()
        self.bridges.remove(b1)                          # laptop/app restarted

        self.fb.start(fb_port)
        self.start_bridge()                              # same queue file
        self.assertTrue(wait_until(lambda: self.counts()[qs.SYNCED] == 2, timeout=30),
                        self.counts())
        time.sleep(1.5)                                  # more polls of the same packets
        self.assertEqual(self.counts()[qs.SYNCED], 2)
        self.assertEqual(self.fb.paths("sos_requests/"),
                         ["sos_requests/A1B2C3D4", "sos_requests/A1B2C3D4/messages/u_K7Q2"])

    def test_node4_unreachable_then_back(self):
        n_port = self.node4.port
        self.node4.stop()
        self.start_bridge()
        self.assertTrue(wait_until(lambda: (self.fb.get_doc("nodes/node4") or {})
                                   .get("lastPollOk") is False))
        self.assertIsNone(self.fb.get_doc("nodes/node4")["lastSeenAt"])  # never seen yet
        self.node4.start(n_port)
        self.node4.sos(SESSION_A, 10, SOS_GPS)
        self.assertTrue(wait_until(lambda: self.counts()[qs.SYNCED] == 1))
        self.assertTrue(wait_until(lambda: (self.fb.get_doc("nodes/node4") or {})
                                   .get("lastPollOk") is True))

    def test_garbage_from_node4_does_not_stop_the_bridge(self):
        self.node4.mode = "garbage"
        b = self.start_bridge()
        self.assertTrue(wait_until(lambda: self.node4.requests >= 3))
        self.assertTrue(all(t.is_alive() for t in b._threads))
        self.node4.mode = "ok"
        self.node4.sos(SESSION_A, 10, SOS_GPS)
        self.assertTrue(wait_until(lambda: self.counts()[qs.SYNCED] == 1))

    def test_node4_reboot_keeps_already_queued_packets(self):
        self.fb.stop()
        self.start_bridge()
        self.node4.sos(SESSION_A, 10, SOS_GPS)
        self.assertTrue(wait_until(lambda: self.counts()[qs.PENDING] == 1))
        self.node4.reboot()                              # Node 4 loses its RAM list
        self.node4.sos(SESSION_B, 20, SOS_NOGPS)
        self.assertTrue(wait_until(lambda: self.counts()[qs.PENDING] == 2))

    def test_held_sos_from_web_form_stays_local(self):
        self.start_bridge()
        self.node4.sos(SESSION_A, 10, "HELP")
        self.assertTrue(wait_until(lambda: self.counts()[qs.HELD] == 1))
        time.sleep(1.0)
        self.assertEqual(self.fb.paths("sos_requests"), [])


if __name__ == "__main__":
    unittest.main()
