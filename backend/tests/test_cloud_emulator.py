"""Full cloud path against the REAL Firestore emulator (demo project, never a live project).

  phone -> Cloud API -> Firestore <-> Rescue Centre server (cloud sync) <- FAKE Node 4

Skipped unless FIRESTORE_EMULATOR_HOST is set:
  cd firebase_tests
  npx firebase emulators:exec --only firestore --project demo-resqnet --config ../firebase.json
      "cd ../backend && python -m unittest tests.test_cloud_emulator -v"
Phone sign-in is replaced by a test verifier (token text = uid); the Admin SDK
verification itself is not exercised here.
"""

import json
import os
import time
import unittest
import urllib.request

from fastapi.testclient import TestClient

from cloud_api import create_cloud_app
from live_server import create_app
from rescue_centre.bridge.errors import TransientError
from rescue_centre.bridge.firestore_rest import encode_fields
from tests.test_integration_api import Api
from tests.test_live_server import SOS, SOS_TEXT

HOST = os.environ.get("FIRESTORE_EMULATOR_HOST")
PROJECT = "demo-resqnet"
PHONE, OTHER = "phoneUid0001", "phoneUid0002"
APP_ONLY = "C3D4E5F6"


def phone_body(sos=SOS, **extra):
    # The packed text the phone sent over the mesh (for SOS: exactly what the fake Node 4 delivers).
    return {"sosId": sos, "meshUserId": "USER_01", "category": "MEDICAL", "meshMessage": SOS_TEXT.replace(SOS, sos),
            "latitude": 12.9716,
            "longitude": 77.59456, "deviceCreatedAt": 1764590000, "battery": {"percent": 15, "isTest": True},
            "gatewayAck": "DELIVERED", "sessionIds": [111], "message": "Leg injury, on the roof", **extra}


class Switch:
    """Wraps the Firestore client: offline=True behaves like no internet."""

    def __init__(self, fs):
        self.fs, self.offline = fs, False

    def __getattr__(self, name):
        attr = getattr(self.fs, name)
        if name in ("get", "commit", "run_query"):
            def call(*a, **k):
                if self.offline:
                    raise TransientError("test: internet switched off")
                return attr(*a, **k)
            return call
        return attr


@unittest.skipUnless(HOST, "needs the Firestore emulator (FIRESTORE_EMULATOR_HOST)")
class Cloud(Api):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("RESQNET_FIREBASE_PROJECT_ID", PROJECT)

    def setUp(self):
        req = urllib.request.Request(f"http://{HOST}/emulator/v1/projects/{PROJECT}/databases/(default)/documents",
                                     method="DELETE")
        urllib.request.urlopen(req, timeout=10).close()
        from rescue_centre.cloud.firestore import make_client
        self.fs = make_client()
        self.net = Switch(self.fs)
        self.phone = TestClient(create_cloud_app(self.fs, verify=lambda token: token))
        super().setUp()

    def start(self):                      # Base.start + cloud sync to the emulator
        import threading

        import uvicorn
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(self.tmp / "live.db", self.board.url, interval=0.15, network_interval=0.2,
                       cloud_fs=self.net, cloud_interval=0.2),
            host="127.0.0.1", port=0, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            time.sleep(0.05)
        self.url = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    # -------------------------------------------------------------- helpers

    def doc(self, path):
        d = self.fs.get(path)
        return d.fields if d else None

    def until(self, check, what="condition", timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            v = check()
            if v:
                return v
            time.sleep(0.15)
        self.fail(f"timed out waiting for {what}")

    def as_phone(self, method, path, uid=PHONE, **kw):
        return self.phone.request(method, path, headers={"Authorization": f"Bearer {uid}"}, **kw)

    def cloud_status(self, path, status):
        return lambda: (self.doc(path) or {}).get("rescueStatus") == status

    # -------------------------------------------------------------- 1, 3, 4, 12, 13: app SOS

    def test_firebase_connection(self):
        self.fs.commit([self.fs.set_write("diagnostics/ping", {"ok": True})])
        self.assertEqual(self.doc("diagnostics/ping"), {"ok": True})

    def test_app_sos_stored_validated_and_not_duplicated(self):
        r = self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY))
        self.assertEqual(r.status_code, 201, r.text)
        self.assertFalse(r.json()["duplicate"])
        again = self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY))
        self.assertEqual((again.status_code, again.json()["duplicate"]), (200, True))
        d = self.doc(f"sos_requests/{APP_ONLY}")
        self.assertEqual((d["ownerUid"], d["rescueStatus"], d["statusVersion"]), (PHONE, "PENDING", 0))
        self.assertEqual((d["location"]["lat"], d["location"]["source"]), (12.9716, "app_gps"))
        self.assertIsNotNone(d["firstSeenAt"])                               # server timestamp
        self.assertEqual(self.as_phone("POST", "/api/sos", uid=OTHER, json=phone_body(APP_ONLY)).status_code, 409)
        self.assertEqual(self.as_phone("GET", f"/api/sos/{APP_ONLY}", uid=OTHER).status_code, 404)
        self.assertEqual(self.phone.post("/api/sos", json=phone_body(APP_ONLY)).status_code, 401)

    def test_gps_is_validated(self):
        for bad in ({"latitude": 95.0}, {"longitude": 200.0}, {"latitude": 0.0, "longitude": 0.0},
                    {"latitude": None}, {"sosId": "a1b2c3d4"}, {"category": "FLOOD"},
                    {"deviceCreatedAt": 100}):
            r = self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY, **bad))
            self.assertEqual(r.status_code, 422, bad)
        ok = self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY, latitude=None, longitude=None))
        self.assertEqual(ok.status_code, 201)
        self.assertIsNone(self.doc(f"sos_requests/{APP_ONLY}")["location"])   # no fix -> no location

    def test_mesh_and_app_copies_are_one_record(self):
        # 5, 6: Node 4 packet -> this server -> Firestore
        self.new_sos()
        path = f"sos_requests/{SOS}"
        self.until(lambda: self.doc(path), "mesh SOS in Firestore")
        r = self.as_phone("POST", "/api/sos", json=phone_body())
        self.assertTrue(r.json()["duplicate"])
        d = self.doc(path)
        self.assertEqual(d["mesh"]["sessionIds"], [111])
        self.assertEqual((d["ownerUid"], d["app"]["gatewayAck"]), (PHONE, "DELIVERED"))
        self.until(lambda: self.call("GET", f"/api/sos/{SOS}")[1]["source"] == "mesh+app", "merged source")
        self.assertEqual(self.call("GET", "/api/sos")[1]["count"], 1)

    def test_app_only_sos_reaches_the_dashboard(self):
        # 7: internet-only SOS (no mesh path) shows on the Rescue Centre dashboard
        self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY))
        a = self.until(lambda: next((x for x in self.call("GET", "/api/sos")[1]["alerts"]
                                     if x["alertId"] == APP_ONLY), None), "app SOS on the dashboard")
        self.assertEqual((a["source"], a["latitude"], a["message"]), ("app", 12.9716, "Leg injury, on the roof"))
        self.assertIsNone(a["deviceId"])

    # -------------------------------------------------------------- 8, 9, 10: decisions reach Firestore + phone

    def test_accept_to_resolve_reaches_firestore_and_the_phone(self):
        self.new_sos()
        self.as_phone("POST", "/api/sos", json=phone_body())
        path = f"sos_requests/{SOS}"
        self.until(lambda: self.doc(path), "SOS in Firestore")
        team, people = self.team_with_people(1)
        self.status("ACCEPTED")
        self.until(self.cloud_status(path, "APPROVED"), "APPROVED in Firestore")
        self.assertEqual(self.as_phone("GET", f"/api/sos/{SOS}").json()["status"], "APPROVED")
        v1 = self.doc(f"{path}/status_history/v1")
        self.assertEqual((v1["previousStatus"], v1["newStatus"], v1["changedByName"]), ("PENDING", "APPROVED", "Asha"))
        self.assertEqual(self.doc(path)["approvedBy"], "local:op1")
        self.status("TEAM_ASSIGNED", teamId=team, personnelIds=people)
        for step in ("RESCUE_DISPATCHED", "REACHED_LOCATION", "RESCUE_IN_PROGRESS", "RESOLVED"):
            self.status(step)
        self.until(self.cloud_status(path, "RESOLVED"), "RESOLVED in Firestore")
        d = self.doc(path)
        self.assertEqual((d["statusVersion"], d["assignedTeam"]["name"]), (6, "Alpha Team"))
        self.assertIsNotNone(d["resolvedAt"])
        self.until(lambda: (self.doc(f"rescue_assignments/{d['currentAssignmentId']}") or {}).get("status") == "RELEASED",
                   "assignment released in Firestore")
        self.until(lambda: (self.doc(f"rescue_personnel/{people[0]}") or {}).get("availability") == "AVAILABLE",
                   "person available again")
        phone = self.as_phone("GET", f"/api/sos/{SOS}").json()
        self.assertEqual((phone["status"], phone["closed"], phone["assignedTeam"]["teamName"]),
                         ("RESOLVED", True, "Alpha Team"))

    def test_reject_reaches_the_phone_with_reason(self):
        self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY))
        self.until(lambda: self.call("GET", f"/api/sos/{APP_ONLY}")[0] == 200, "app SOS local")
        self.status("REJECTED", sos=APP_ONLY, note="Test request")
        self.until(self.cloud_status(f"sos_requests/{APP_ONLY}", "REJECTED"), "REJECTED in Firestore")
        r = self.as_phone("GET", f"/api/sos/{APP_ONLY}").json()
        self.assertEqual((r["status"], r["rejectionReason"]), ("REJECTED", "Test request"))

    # -------------------------------------------------------------- 11: messages both ways

    def test_messages_both_ways_without_duplicates(self):
        self.as_phone("POST", "/api/sos", json=phone_body(APP_ONLY))
        self.until(lambda: self.call("GET", f"/api/sos/{APP_ONLY}")[0] == 200, "app SOS local")
        self.status("APPROVED", sos=APP_ONLY)
        self.until(self.cloud_status(f"sos_requests/{APP_ONLY}", "APPROVED"), "APPROVED")
        m = {"alertId": APP_ONLY, "tag": "K7Q2", "message": "Water is rising"}
        self.assertEqual(self.as_phone("POST", "/api/messages", json=m).status_code, 201)
        self.assertTrue(self.as_phone("POST", "/api/messages", json=m).json()["duplicate"])
        got = self.until(lambda: [x for x in self.call("GET", f"/api/messages?alertId={APP_ONLY}")[1]["messages"]
                                  if x["message"] == "Water is rising"], "user message on the dashboard")
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["viaApp"])
        self.call("POST", "/api/messages", {"alertId": APP_ONLY, "message": "Team coming", "clientId": "cloud-test-1"})
        self.until(lambda: any(x["message"] == "Team coming" for x in
                               self.as_phone("GET", f"/api/messages?alertId={APP_ONLY}").json()["messages"]),
                   "reply visible to the phone")

    # -------------------------------------------------------------- 14, 15: no internet, then recovery

    def test_no_internet_keeps_everything_and_syncs_later(self):
        self.net.offline = True
        self.new_sos()
        self.assertEqual(self.status("APPROVED")[0], 200)                    # works without internet
        st = self.until(lambda: (lambda s: s if s["online"] is False else None)(self.call("GET", "/api/cloud/status")[1]),
                        "offline status")
        self.assertIn("internet switched off", st["lastError"])
        self.until(lambda: self.call("GET", "/api/cloud/status")[1]["pending"].get("statusChanges") == 1,
                   "pending count")
        self.assertIsNone(self.doc(f"sos_requests/{SOS}"))
        self.net.offline = False
        self.until(self.cloud_status(f"sos_requests/{SOS}", "APPROVED"), "synced after recovery", timeout=90)
        self.until(lambda: self.call("GET", "/api/cloud/status")[1]["online"] is True, "online again", timeout=90)

    # -------------------------------------------------------------- Firebase-mode dashboard changes

    def _cloud_decision(self, sos, status, version, by="staffUid0000000000000000001"):
        path = f"sos_requests/{sos}"
        cur = self.fs.get(path)
        self.fs.commit([
            self.fs.update_now(path, {"rescueStatus": status, "statusVersion": version},
                               ["rescueStatus", "statusVersion", "updatedAt"], ["updatedAt"],
                               update_time=cur.update_time),
            self.fs.create_write(f"{path}/status_history/v{version}", {
                "sosId": sos, "version": version, "previousStatus": "PENDING", "newStatus": status,
                "changedBy": by, "changedByName": "Cloud Staff", "changedAt": None, "note": None})])

    def test_cloud_dashboard_decision_reaches_the_laptop(self):
        self.new_sos()
        self.until(lambda: self.doc(f"sos_requests/{SOS}"), "SOS in Firestore")
        self._cloud_decision(SOS, "APPROVED", 1)
        self.until(lambda: self.rec(self.get())["rescueStatus"] == "APPROVED", "imported status")
        self.assertEqual(self.get()["history"][0]["by_name"], "Cloud Staff")

    def test_conflict_cloud_wins_and_local_change_is_kept(self):
        self.new_sos()
        self.until(lambda: self.doc(f"sos_requests/{SOS}"), "SOS in Firestore")
        self.net.offline = True
        self.status("REJECTED", note="offline decision")
        self._cloud_decision(SOS, "APPROVED", 1)
        self.net.offline = False
        self.until(lambda: self.rec(self.get())["rescueStatus"] == "APPROVED", "cloud decision kept", timeout=90)
        s = self.get()
        self.assertEqual([c["status"] for c in s["conflicts"]], ["REJECTED"])
        self.assertTrue(any(a["kind"] == "conflict" for a in s["activity"]))
        self.assertEqual(self.doc(f"sos_requests/{SOS}")["rescueStatus"], "APPROVED")

    # -------------------------------------------------------------- 16: devices, profile

    def test_device_status_in_firestore(self):
        self.new_sos()
        n4 = self.until(lambda: (lambda d: d if d and d.get("state") == "online" else None)(self.doc("nodes/node4")),
                        "node4 online in Firestore")
        self.assertTrue(n4["lastPollOk"])
        self.assertEqual(self.doc("nodes/node2")["state"], "unknown")

    def test_user_profile(self):
        r = self.as_phone("PUT", "/api/users/me", json={"name": "Ravi", "phone": "+91 90000 00000",
                                                        "emergencyContact": "Mother +91 90000 00001"})
        self.assertEqual(r.status_code, 200)
        d = self.doc(f"users/{PHONE}")
        self.assertEqual((d["name"], d["emergencyContact"]), ("Ravi", "Mother +91 90000 00001"))
        self.assertIsNotNone(d["createdAt"])
        self.assertEqual(self.as_phone("GET", "/api/users/me").json()["name"], "Ravi")

    # -------------------------------------------------------------- security (2026-12-11)

    def test_mesh_only_sos_can_only_be_claimed_with_the_exact_sos_text(self):
        self.new_sos()
        path = f"sos_requests/{SOS}"
        self.until(lambda: (self.doc(path) or {}).get("mesh"), "mesh SOS in Firestore")
        forged = SOS_TEXT.replace("12.97160", "13.00000")          # right ID, wrong text
        r = self.as_phone("POST", "/api/sos", uid=OTHER, json=phone_body(meshMessage=forged))
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "This SOS ID cannot be linked to this phone."))
        bare = phone_body()
        del bare["meshMessage"]                                     # knowing only the ID
        self.assertEqual(self.as_phone("POST", "/api/sos", uid=OTHER, json=bare).status_code, 422)
        self.assertIsNone(self.doc(path).get("ownerUid"))
        r = self.as_phone("POST", "/api/sos", json=phone_body())    # the phone that made the SOS
        self.assertEqual((r.status_code, r.json()["duplicate"]), (200, True))
        self.assertEqual(self.doc(path)["ownerUid"], PHONE)
        r = self.as_phone("POST", "/api/sos", uid=OTHER, json=phone_body())   # exact text, but owned now
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.doc(path)["ownerUid"], PHONE)

    def test_internet_copy_with_other_text_is_not_merged_on_the_laptop(self):
        forged = SOS_TEXT.replace("12.97160,77.59456", "13.00000,77.00000")
        r = self.as_phone("POST", "/api/sos", uid=OTHER, json=phone_body(meshMessage=forged, latitude=13.0,
                                                                          longitude=77.0, userName="Someone"))
        self.assertEqual(r.status_code, 201)                        # the cloud cannot know yet
        self.new_sos()                                              # the real radio packet arrives
        s = self.wait(lambda s: self.rec(s).get("appMismatch") and s)
        rec = self.rec(s)
        self.assertEqual(rec["location"]["lat"], 12.9716)           # radio packet data kept
        self.assertFalse(rec.get("viaApp"))
        self.assertIsNone(rec.get("userName"))
        self.assertTrue(self.call("GET", f"/api/sos/{SOS}")[1]["appCopyMismatch"])

    def test_teams_and_personnel_sync_both_ways(self):
        from datetime import datetime, timezone
        from unittest import mock
        with mock.patch("rescue_centre.cloud.sync.MIRROR_INTERVAL", 0.5):
            team, people = self.team_with_people(2)
            t = self.until(lambda: self.doc(f"rescue_teams/{team}"), "team in Firestore")
            self.assertEqual((t["name"], t["active"]), ("Alpha Team", True))
            p = self.until(lambda: self.doc(f"rescue_personnel/{people[0]}"), "person in Firestore")
            self.assertEqual((p["teamId"], p["availability"], p["role"]), (team, "AVAILABLE", "Medic"))
            # an edit made in the cloud (e.g. a second Rescue Centre) reaches this laptop
            later = datetime.fromtimestamp(time.time() + 5, tz=timezone.utc)
            self.fs.commit([self.fs.merge_write(f"rescue_teams/{team}", {"name": "Alpha Boats", "updatedAt": later,
                                                                         "updatedBy": "cloudOp"})])
            self.until(lambda: any(x["teamName"] == "Alpha Boats"
                                   for x in self.call("GET", "/api/rescue-teams")[1]["teams"]), "cloud edit on laptop")

    def test_firestore_rate_limit_is_shared_by_all_instances(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"RESQNET_RATE_LIMIT_BACKEND": "firestore", "RESQNET_RL_SOS_PER_USER": "2"}):
            a = TestClient(create_cloud_app(self.fs, verify=lambda token: token))
            b = TestClient(create_cloud_app(self.fs, verify=lambda token: token))
        h = {"Authorization": f"Bearer {PHONE}"}
        self.assertEqual(a.post("/api/sos", json=phone_body(APP_ONLY), headers=h).status_code, 201)
        self.assertEqual(b.post("/api/sos", json=phone_body(APP_ONLY), headers=h).status_code, 200)
        r = a.post("/api/sos", json=phone_body(APP_ONLY), headers=h)   # this instance saw only 1 request
        self.assertEqual(r.status_code, 429)
        self.assertIn("retry-after", r.headers)
        docs = self.fs.run_query("rate_limits", limit=20)
        self.assertTrue(docs)
        for d in docs:                                              # uid / IP never stored in clear
            self.assertNotIn(PHONE, d.path)
            self.assertNotIn("testclient", d.path)
            self.assertIsNotNone(d.fields["expireAt"])


if __name__ == "__main__":
    unittest.main()
