"""Mesh sender (protocol v3) tests: no Firebase, no hardware.

Ported from the Phase 3 package to this project's collections
(user_notifications, mesh_senders, dashboard statuses). FakeNode4Replies
answers like the v3 node4_receiver.ino; it is NOT the real firmware.

Run:  cd backend  &&  python -m unittest tests.test_mesh_sender -v
"""

import logging
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from rescue_centre.bridge.errors import TransientError
from rescue_centre.bridge.firestore_rest import Document
from rescue_centre.mesh_sender import store as st
from rescue_centre.mesh_sender.config import ConfigError, load_config
from rescue_centre.mesh_sender.node4 import Node4Replies
from rescue_centre.mesh_sender.sender import MeshSender, sessions_of
from rescue_centre.packet_parser import parse_status_line
from tests.bridge_fakes.helpers import FakeClock
from tests.phase3_fakes.fake_node4_replies import FakeNode4Replies

logging.getLogger("resqnet").addHandler(logging.NullHandler())

SOS = "A1B2C3D4"
S1, S2 = 3141592653, 2718281828
T = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class FakeFs:
    """In-memory Firestore with the few operations the sender uses."""

    def __init__(self):
        self.docs = {}
        self.down = False
        self.reads = []          # every path / collection the sender read (least-privilege checks)

    def _up(self):
        if self.down:
            raise TransientError("no internet")

    def get(self, path):
        self._up()
        self.reads.append(path)
        f = self.docs.get(path)
        return None if f is None else Document(path, dict(f), "t")

    def run_query(self, collection, *, parent=None, where=(), order_by=None, descending=False,
                  limit=None, all_descendants=False):
        self._up()
        self.reads.append(f"query:{collection}")
        ops = {"==": lambda a, b: a == b, "in": lambda a, b: a in b,
               ">=": lambda a, b: a is not None and a >= b}
        out = []
        for path, f in self.docs.items():
            parts = path.split("/")
            if parts[-2] != collection or (len(parts) > 2 and not all_descendants):
                continue
            if all(ops[op](f.get(k), v) for k, op, v in where):
                out.append(Document(path, dict(f), "t"))
        return out[:limit]

    def update_now(self, path, data, mask, server_time, *, update_time=None):
        return ("update", path, dict(data), server_time)

    def set_write(self, path, data):
        return ("set", path, dict(data), [])

    @staticmethod
    def with_server_time(write, fields):
        return (*write[:3], fields)

    def commit(self, writes):
        self._up()
        for kind, path, data, times in writes:
            base = dict(self.docs[path]) if kind == "update" else {}
            base.update(data)
            base.update({t: T for t in times})
            self.docs[path] = base


class Base(unittest.TestCase):
    sessions = (S1,)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clock = FakeClock()
        self.fs = FakeFs()
        self.node4 = FakeNode4Replies().start()
        self.seed("PENDING", 0)
        self.open_sender()

    def tearDown(self):
        self.store.close()
        self.node4.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open_sender(self):
        self.store = st.SenderStore(self.tmp / "s.db", clock=self.clock)
        self.sender = MeshSender(self.store, self.fs, Node4Replies(self.node4.url, 2),
                                 clock=self.clock, discover_interval=0)

    def seed(self, status, version, sessions=None):
        # Full record (as in Firestore) - the sender must NOT read it ...
        self.fs.docs[f"sos_requests/{SOS}"] = {
            "sosId": SOS, "rescueStatus": status, "statusVersion": version, "ownerUid": "phoneUid",
            "location": {"lat": 12.97, "lon": 77.59}, "meshMessage": "MEDICAL SOS ...",
            "mesh": {"sessionIds": list(self.sessions if sessions is None else sessions)},
            "updatedAt": datetime.now(timezone.utc)}
        # ... it reads only this minimal document.
        self.fs.docs[f"mesh_delivery/{SOS}"] = {
            "sosId": SOS, "rescueStatus": status, "statusVersion": version, "statusNote": None,
            "meshSessionIds": list(self.sessions if sessions is None else sessions),
            "updatedAt": datetime.now(timezone.utc)}

    def status(self, status, version, note=None):
        self.seed(status, version)
        self.fs.docs[f"mesh_delivery/{SOS}"]["statusNote"] = note
        self.fs.docs[f"sos_requests/{SOS}/status_history/v{version}"] = {"note": note, "changedByName": "Asha"}

    def reply(self, text, tag="K7Q2"):
        p = f"sos_requests/{SOS}/messages/r_{tag}"
        self.fs.docs[p] = {"text": text, "senderRole": "rescue_centre", "meshDelivery": "QUEUED"}
        return p

    def cycle(self, n=1):
        for _ in range(n):
            self.sender.run_once()

    def texts(self):
        return [p[2] for p in self.node4.packets_sent]

    def note(self):
        return self.fs.docs[f"user_notifications/{SOS}"]


class StatusDelivery(Base):
    def test_every_dashboard_status_becomes_a_line_the_phone_can_parse(self):
        steps = ["APPROVED", "TEAM_ASSIGNED", "RESCUE_DISPATCHED", "REACHED_LOCATION",
                 "RESCUE_IN_PROGRESS", "RESOLVED"]
        for v, s in enumerate(steps, 1):
            self.status(s, v, "Alpha Team" if s == "TEAM_ASSIGNED" else None)
            self.cycle()
            self.assertEqual(parse_status_line(self.texts()[-1]).status, s)
        self.assertEqual(self.texts()[1], f"#{SOS} ST2 TEAM_ASSIGNED Alpha Team")
        self.assertEqual(len(self.texts()), 6)

    def test_reached_gateway_only_after_reply_ack(self):
        self.status("APPROVED", 1)
        self.cycle(3)
        self.assertEqual(self.note()["state"], "ACCEPTED_BY_RECEIVER")
        self.node4.ack()
        self.cycle()
        self.assertEqual(self.note()["state"], "REACHED_GATEWAY")

    def test_no_reply_ack_is_failed_then_retried_with_the_same_id(self):
        self.status("APPROVED", 1)
        self.cycle()
        self.node4.fail_all()
        self.cycle()
        self.assertEqual(self.note()["state"], "FAILED")
        self.clock.advance(400)
        self.cycle()
        self.assertEqual(len(self.node4.packets_sent), 2)
        self.assertEqual(self.node4.packets_sent[0][1], self.node4.packets_sent[1][1])

    def test_only_newest_of_several_waiting_statuses(self):
        self.node4.stop()
        self.status("APPROVED", 1)
        self.cycle()
        self.status("TEAM_ASSIGNED", 2, "Alpha Team")
        self.cycle()
        self.node4.start(self.node4.port)
        self.clock.advance(300)
        self.cycle()
        self.assertEqual(self.texts(), [f"#{SOS} ST2 TEAM_ASSIGNED Alpha Team"])


class ReplyDelivery(Base):
    sessions = (S2, S1)

    def test_plain_text_on_newest_session_and_tracked(self):
        p = self.reply("Help is 10 minutes away")
        self.cycle()
        sid, rid, text = self.node4.packets_sent[0]
        self.assertEqual((sid, text), (S1, "Help is 10 minutes away"))
        self.assertEqual((self.fs.docs[p]["meshDelivery"], self.fs.docs[p]["meshReplyId"]),
                         ("ACCEPTED_BY_RECEIVER", rid))
        self.node4.ack()
        self.cycle()
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "REACHED_GATEWAY")
        self.assertEqual(self.fs.docs[p]["meshDeliveryAt"], T)     # server time

    def test_node4_down_keeps_queued(self):
        port = self.node4.port
        self.node4.stop()
        p = self.reply("Stay there")
        self.cycle(2)
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "QUEUED")
        self.node4.start(port)
        self.clock.advance(300)
        self.cycle()
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "ACCEPTED_BY_RECEIVER")

    def test_internet_lost_after_ack_is_published_later(self):
        p = self.reply("On our way")
        self.cycle()
        self.node4.ack()
        self.fs.down = True
        self.cycle()
        self.assertFalse(self.sender.firebase_ok)
        self.fs.down = False
        self.cycle()
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "REACHED_GATEWAY")

    def test_restart_does_not_send_twice(self):
        self.reply("Hold on")
        self.cycle()
        self.store.close()
        self.open_sender()
        self.cycle(2)
        self.assertEqual(len(self.node4.packets_sent), 1)

    def test_node4_reboot_reposts_same_reply_id(self):
        self.reply("Hold on")
        self.cycle()
        self.node4.reboot()
        self.clock.advance(31)
        self.cycle(2)
        self.assertEqual(len({p[1] for p in self.node4.packets_sent}), 1)
        self.assertEqual(len(self.node4.packets_sent), 2)

    def test_no_session_is_honest_and_recovers(self):
        self.seed("APPROVED", 0, sessions=())
        p = self.reply("Hello")
        self.cycle()
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "SESSION_UNAVAILABLE")
        self.seed("APPROVED", 0, sessions=(S2,))
        self.clock.advance(31)
        self.cycle()
        self.assertEqual(self.node4.packets_sent[0][0], S2)

    def test_too_long_is_failed_not_cut(self):
        p = self.reply("x" * 70)
        self.cycle()
        self.assertEqual(self.node4.packets_sent, [])
        self.assertEqual(self.fs.docs[p]["meshDelivery"], "FAILED")

    def test_user_messages_are_never_sent_back(self):
        self.fs.docs[f"sos_requests/{SOS}/messages/u_K7Q2"] = {
            "text": "hi", "senderRole": "user", "meshDelivery": "QUEUED"}
        self.cycle()
        self.assertEqual(self.node4.packets_sent, [])


class Helpers(unittest.TestCase):
    def test_sessions_newest_first_and_valid_only(self):
        self.assertEqual(sessions_of({"meshSessionIds": [5, 7], "appSessionIds": [9, 5]}), [9, 7, 5])
        self.assertEqual(sessions_of({"mesh": {"sessionIds": [5, 7]}, "app": {"sessionIds": [9, 5]}}),
                         [9, 7, 5])
        self.assertEqual(sessions_of({"mesh": {"sessionIds": [0, -1, True, "3", 2 ** 32]}}), [])
        self.assertEqual(sessions_of({"mesh": None, "app": None}), [])

    def test_posts_to_single_threaded_node4_are_spaced(self):
        waits = []
        node = FakeNode4Replies().start()
        clock, fs = FakeClock(), FakeFs()
        store = st.SenderStore(":memory:", clock=clock)
        try:
            s = MeshSender(store, fs, Node4Replies(node.url, 2), clock=clock, discover_interval=0,
                           min_gap=1.5, sleep=waits.append)
            for i in range(3):
                store.add(key=f"reply:{i}", kind="reply", sos_id=SOS, text="x", reply_id=i + 1,
                          sessions=[S1], doc_path="d")
            s.dispatch()
        finally:
            store.close()
            node.stop()
        self.assertEqual(len(waits), 2)

    def test_config(self):
        cfg = load_config("does-not-exist.env", environ={"FIRESTORE_EMULATOR_HOST": "127.0.0.1:8080"})
        self.assertEqual(len(cfg.missing()), 4)
        self.assertEqual(cfg.firestore_base_url, "http://127.0.0.1:8080/v1")
        with self.assertRaises(ConfigError):
            load_config("does-not-exist.env", environ={"RESQNET_SENDER_MIN_GAP": "0.1"})



class LeastPrivilege(Base):
    def test_sender_reads_only_its_minimal_documents(self):
        self.users = self.fs.docs["users/phoneUid"] = {"phone": "+91 90000 00000"}
        self.status("TEAM_ASSIGNED", 2, "Alpha Team")
        self.reply("Team is coming")
        self.fs.docs[f"sos_requests/{SOS}/messages/u_K7Q2"] = {"text": "help", "senderRole": "user"}
        self.cycle(2)
        self.assertEqual(sorted(self.texts()), sorted([f"#{SOS} ST2 TEAM_ASSIGNED Alpha Team", "Team is coming"]))
        for r in self.fs.reads:
            self.assertFalse(r == f"sos_requests/{SOS}" or "status_history" in r or r.startswith("users/")
                             or r.endswith("u_K7Q2") or r in ("query:sos_requests", "query:status_history"), r)
        allowed = ("query:mesh_delivery", "query:messages", f"mesh_delivery/{SOS}", f"user_notifications/{SOS}")
        self.assertTrue(set(self.fs.reads) <= set(allowed), set(self.fs.reads) - set(allowed))


if __name__ == "__main__":
    unittest.main()
