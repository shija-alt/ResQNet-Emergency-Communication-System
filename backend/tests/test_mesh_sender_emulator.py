"""Bridge + mesh sender against the REAL Firestore emulator + firestore.rules.

Fake Node 4 (not the real boards) -> real bridge -> emulator -> staff change
-> real mesh sender -> fake Node 4. Skipped unless FIRESTORE_EMULATOR_HOST is
set. Never touches a real Firebase project (demo- project ID).

  cd firebase_tests
  npx firebase emulators:exec --only firestore --project demo-resqnet --config ../firebase.json
      "cd ../backend && python -m unittest tests.test_mesh_sender_emulator -v"
"""

import base64
import json
import os
import time
import unittest
from datetime import datetime, timezone

from rescue_centre.bridge import httpclient
from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.errors import PermissionDenied
from rescue_centre.bridge.firestore_rest import FirestoreClient, encode_fields
from rescue_centre.bridge.ingest import Ingestor
from rescue_centre.bridge.sync import Syncer
from rescue_centre.mesh_sender import store as st
from rescue_centre.mesh_sender.node4 import Node4Replies
from rescue_centre.mesh_sender.rest import StaffFirestore
from rescue_centre.mesh_sender.sender import MeshSender
from tests.phase3_fakes.fake_node4_replies import FakeNode4Replies

HOST = os.environ.get("FIRESTORE_EMULATOR_HOST")
PROJECT = "demo-resqnet"
BASE = f"http://{HOST}/v1"
ROOT = f"projects/{PROJECT}/databases/(default)/documents"
SOS = "A1B2C3D4"


def _jwt(uid):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    now = int(time.time())
    return b64({"alg": "none", "typ": "JWT"}) + "." + b64({
        "iss": f"https://securetoken.google.com/{PROJECT}", "aud": PROJECT, "auth_time": now,
        "user_id": uid, "sub": uid, "iat": now, "exp": now + 3600, "email": f"{uid}@t.test",
        "firebase": {"sign_in_provider": "password", "identities": {}}}) + "."


class _Auth:
    def __init__(self, uid):
        self.uid = uid

    def token(self):
        return _jwt(self.uid)

    def invalidate(self):
        pass


def _seed(path, data, mask=None):
    w = {"update": {"name": f"{ROOT}/{path}", "fields": encode_fields(data)}}
    if mask:
        w["updateMask"] = {"fieldPaths": mask}
    r = httpclient.request("POST", f"{BASE}/{ROOT}:commit", json_body={"writes": [w]},
                           use_proxy=False, headers={"Authorization": "Bearer owner"})
    assert r.status == 200, r.text


def _fields(path):
    r = httpclient.request("GET", f"{BASE}/{ROOT}/{path}", use_proxy=False,
                           headers={"Authorization": "Bearer owner"})
    return r.json().get("fields", {}) if r.status == 200 else None


@unittest.skipUnless(HOST, "Firestore emulator not running")
class FullPathEmulatorTests(unittest.TestCase):
    def setUp(self):
        httpclient.request("DELETE", f"http://{HOST}/emulator/v1/projects/{PROJECT}/databases/(default)/documents",
                           use_proxy=False)
        self.node = FakeNode4Replies().start()
        _seed("mesh_senders/sender1", {"active": True})
        _seed("bridges/bridge1", {"active": True})
        self.store = st.SenderStore(":memory:")
        self.queue = qs.QueueStore(":memory:")

    def tearDown(self):
        self.node.stop()
        self.store.close()
        self.queue.close()

    def sender(self, uid="sender1"):
        return MeshSender(self.store, StaffFirestore(PROJECT, _Auth(uid), base_url=BASE, use_proxy=False),
                          Node4Replies(self.node.url, 3), discover_interval=0)

    def bridge_poll(self, alerts):
        Ingestor(self.queue).ingest({"alerts": alerts, "sessions": []}, time.time())
        sync = Syncer(self.queue, FirestoreClient(PROJECT, _Auth("bridge1"), base_url=BASE, use_proxy=False))
        for _ in range(3):
            sync.run_once()

    def test_sos_and_chat_up_then_status_and_reply_down(self):
        def alert(mid, typ, msg):
            return {"sessionId": 111, "id": mid, "messageId": mid, "user": "USER_01", "message": msg,
                    "type": typ, "receivedAt": 1000, "seconds_ago": 1}
        self.bridge_poll([alert(1, 1, f"MEDICAL SOS #{SOS} @12.97160,77.59456 T1764590000 B15%T"),
                          alert(2, 3, "[K7Q2] Water is rising")])
        self.assertEqual(_fields(f"sos_requests/{SOS}")["rescueStatus"]["stringValue"], "PENDING")
        self.assertEqual(_fields(f"sos_requests/{SOS}/messages/u_K7Q2")["text"]["stringValue"], "Water is rising")
        # the bridge (real rules) wrote the sender's minimal document in the same commit
        d = _fields(f"mesh_delivery/{SOS}")
        self.assertEqual(set(d), {"sosId", "meshSessionIds", "updatedAt"})
        self.assertEqual([int(v["integerValue"]) for v in d["meshSessionIds"]["arrayValue"]["values"]], [111])

        now = datetime.now(timezone.utc)
        # staff decision (what the dashboard batch writes: record + history + mesh_delivery)
        _seed(f"sos_requests/{SOS}", {"rescueStatus": "TEAM_ASSIGNED", "statusVersion": 2, "updatedAt": now},
              ["rescueStatus", "statusVersion", "updatedAt"])
        _seed(f"sos_requests/{SOS}/status_history/v2", {"sosId": SOS, "version": 2, "note": "Alpha Team",
                                                        "newStatus": "TEAM_ASSIGNED", "changedAt": now})
        _seed(f"mesh_delivery/{SOS}", {"rescueStatus": "TEAM_ASSIGNED", "statusVersion": 2,
                                       "statusNote": "Alpha Team", "updatedAt": now},
              ["rescueStatus", "statusVersion", "statusNote", "updatedAt"])
        _seed(f"sos_requests/{SOS}/messages/r_R001", {"sosId": SOS, "text": "Team is coming",
              "senderRole": "rescue_centre", "senderUid": "op1", "createdAt": now,
              "meshDelivery": "QUEUED", "readByStaff": True})
        s = self.sender()
        s.run_once()
        self.assertEqual({(p[0], p[2]) for p in self.node.packets_sent},
                         {(111, f"#{SOS} ST2 TEAM_ASSIGNED Alpha Team"), (111, "Team is coming")})
        m = _fields(f"sos_requests/{SOS}/messages/r_R001")
        self.assertEqual(m["meshDelivery"]["stringValue"], "ACCEPTED_BY_RECEIVER")
        self.node.ack()
        s.run_once()
        m = _fields(f"sos_requests/{SOS}/messages/r_R001")
        self.assertEqual(m["meshDelivery"]["stringValue"], "REACHED_GATEWAY")
        self.assertIn("timestampValue", m["meshDeliveryAt"])
        n = _fields(f"user_notifications/{SOS}")
        self.assertEqual((n["status"]["stringValue"], n["state"]["stringValue"]),
                         ("TEAM_ASSIGNED", "REACHED_GATEWAY"))

    def test_sender_cannot_read_records_history_reports_or_profiles(self):
        _seed(f"sos_requests/{SOS}", {"sosId": SOS, "rescueStatus": "APPROVED", "statusVersion": 1,
                                      "ownerUid": "phoneUid", "location": {"lat": 12.9, "lon": 77.5}})
        _seed(f"sos_requests/{SOS}/status_history/v1", {"sosId": SOS, "version": 1, "changedByName": "Asha"})
        _seed(f"sos_reports/{SOS}", {"sosId": SOS, "ownerUid": "phoneUid"})
        _seed("users/phoneUid", {"phone": "+919000000000"})
        _seed(f"sos_requests/{SOS}/locations/s1_1_abcdef", {"sosId": SOS, "lat": 1.0, "lon": 2.0})
        _seed(f"mesh_delivery/{SOS}", {"sosId": SOS, "rescueStatus": "APPROVED", "statusVersion": 1,
                                       "meshSessionIds": [111]})
        fs = self.sender().fs
        for path in (f"sos_requests/{SOS}", f"sos_requests/{SOS}/status_history/v1", f"sos_reports/{SOS}",
                     "users/phoneUid", f"sos_requests/{SOS}/locations/s1_1_abcdef", "staff/op1"):
            with self.assertRaises(PermissionDenied, msg=path):
                fs.get(path)
        self.assertEqual(fs.get(f"mesh_delivery/{SOS}").fields["statusVersion"], 1)      # allowed
        with self.assertRaises(PermissionDenied):
            fs.run_query("sos_requests", where=[("rescueStatus", "in", ["APPROVED"])])
        with self.assertRaises(PermissionDenied):
            fs.run_query("status_history", all_descendants=True)

    def test_other_accounts_are_refused(self):
        s = self.sender("someoneElse")
        s.run_once()
        self.assertIs(s.firebase_ok, False)
        self.assertEqual(self.node.packets_sent, [])
        with self.assertRaises(PermissionDenied):
            s.fs.get("sos_requests/A1B2C3D4")


if __name__ == "__main__":
    unittest.main()
