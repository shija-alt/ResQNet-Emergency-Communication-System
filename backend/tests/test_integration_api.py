"""Integration API of the Rescue Centre server (no Firebase, FAKE Node 4).

Covers: list/get SOS, Accept/Reject/Resolve through PATCH /api/sos/{id}/status,
team assignment + release, teams/personnel, messages, devices, history, stats,
roles. Run:  cd backend  &&  python -m unittest tests.test_integration_api -v
"""

import json
import unittest
import urllib.error
import urllib.request

from rescue_centre.cloud import api_model
from rescue_centre.packet_parser import parse_status_line
from tests.test_live_server import SOS, Base

SOS2 = "B2C3D4E5"
FIRE = f"FIRE SOS #{SOS2} @NOGPS T1764590000 B4%"


class Api(Base):
    def call(self, method, path, body=None, o=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with (o or self.op).open(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def status(self, to, sos=SOS, **extra):
        return self.call("PATCH", f"/api/sos/{sos}/status", {"status": to, **extra})

    def team_with_people(self, n=2):
        code, t = self.call("POST", "/api/rescue-teams", {
            "teamName": "Alpha Team", "members": [{"name": f"Person {i}", "role": "Medic"} for i in range(n)]})
        self.assertEqual(code, 201, t)
        teams = self.call("GET", "/api/rescue-teams")[1]["teams"]
        alpha = next(x for x in teams if x["teamId"] == t["teamId"])
        return alpha["teamId"], [m["personnelId"] for m in alpha["members"]]


class Alerts(Api):
    def test_alert_has_spec_fields_and_real_values(self):
        self.board.via[7] = "main"
        self.new_sos()
        code, body = self.call("GET", "/api/sos")
        self.assertEqual(code, 200)
        a = body["alerts"][0]
        for k in ("alertId", "userId", "userName", "message", "latitude", "longitude", "timestamp", "status",
                  "priority", "source", "deviceId", "relayPath", "assignedTeam"):
            self.assertIn(k, a)
        self.assertEqual(a["alertId"], SOS)
        self.assertEqual((a["latitude"], a["longitude"]), (12.9716, 77.59456))
        self.assertEqual(a["status"], "PENDING")
        self.assertEqual(a["source"], "mesh")
        self.assertEqual(a["priority"], "HIGH")          # medical; battery 15% is a TEST value -> no bump
        self.assertIsNone(a["userName"])                 # not known over the mesh: not invented

    def test_low_real_battery_raises_priority_and_nogps_stays_empty(self):
        self.new_sos(session=222, mid=1, text=FIRE)
        a = self.call("GET", f"/api/sos/{SOS2}")[1]
        self.assertEqual(a["priority"], "CRITICAL")
        self.assertIsNone(a["latitude"])
        self.assertIsNone(a["relayPath"])                # old firmware: route unknown, not guessed

    def test_unknown_alert_is_404(self):
        self.assertEqual(self.call("GET", "/api/sos/FFFFFFFF")[0], 404)

    def test_viewer_reads_but_cannot_change(self):
        self.new_sos()
        viewer = self.session("view1", "only-looking")
        self.assertEqual(self.call("GET", "/api/sos", o=viewer)[0], 200)
        self.assertEqual(self.call("PATCH", f"/api/sos/{SOS}/status", {"status": "APPROVED"}, o=viewer)[0], 403)
        self.assertEqual(self.call("POST", "/api/rescue-teams", {"teamName": "X"}, o=viewer)[0], 403)

    def test_no_login_no_data(self):
        anon = self.session()
        for path in ("/api/sos", "/api/messages", "/api/devices", "/api/history", "/api/dashboard/stats",
                     "/api/rescue-teams"):
            self.assertEqual(self.call("GET", path, o=anon)[0], 401, path)
        self.assertEqual(self.call("GET", "/health", o=anon)[0], 200)

    def test_personnel_phone_uses_the_same_format_as_firestore(self):
        bad = self.call("POST", "/api/personnel", {"name": "Ravi", "phone": "call me", "role": "Medic"})
        self.assertEqual(bad[0], 422)
        ok = self.call("POST", "/api/personnel", {"name": "Ravi", "phone": "+91 90000 00000", "role": "Medic"})
        self.assertIn(ok[0], (200, 201), ok)
        self.assertIn(self.call("POST", "/api/personnel", {"name": "Anu", "role": "Medic"})[0], (200, 201))  # unknown ok


class Workflow(Api):
    def test_accept_then_resolve_with_team_and_release(self):
        self.new_sos()
        team, people = self.team_with_people(2)
        self.assertEqual(self.status("ACCEPTED")[1]["status"], "APPROVED")      # alias of APPROVED
        self.assertEqual(self.status("RESOLVED")[0], 409)                         # must follow the steps
        code, r = self.status("TEAM_ASSIGNED", teamId=team, personnelIds=people)
        self.assertEqual(code, 200, r)
        a = self.call("GET", f"/api/sos/{SOS}")[1]
        self.assertEqual(a["assignedTeam"]["teamName"], "Alpha Team")
        busy = self.call("GET", "/api/rescue-teams")[1]["teams"][0]
        self.assertEqual(busy["availability"], "BUSY")
        self.assertEqual(len(busy["currentAssignment"]), 1)
        for step in ("RESCUE_DISPATCHED", "REACHED_LOCATION", "RESCUE_IN_PROGRESS", "RESOLVED"):
            self.assertEqual(self.status(step)[0], 200, step)
        free = self.call("GET", "/api/rescue-teams")[1]["teams"][0]
        self.assertEqual(free["availability"], "AVAILABLE")
        self.assertEqual(free["currentAssignment"], [])
        hist = self.call("GET", "/api/history")[1]["history"]
        self.assertEqual(hist[0]["finalStatus"], "RESOLVED")
        self.assertEqual([t["status"] for t in hist[0]["timeline"]],
                         ["APPROVED", "TEAM_ASSIGNED", "RESCUE_DISPATCHED", "REACHED_LOCATION",
                          "RESCUE_IN_PROGRESS", "RESOLVED"])
        self.assertIsNotNone(hist[0]["resolvedAt"])
        # the phone is told the final status over the mesh
        self.wait(lambda s: any((parse_status_line(t) or None) and parse_status_line(t).status == "RESOLVED"
                                for t in self.board.sent()))

    def test_reject_with_reason(self):
        self.new_sos()
        code, r = self.status("REJECT", note="Duplicate request")
        self.assertEqual((code, r["status"]), (200, "REJECTED"))
        self.assertEqual(self.status("APPROVED")[0], 409)
        h = self.call("GET", "/api/history")[1]["history"][0]
        self.assertEqual(h["timeline"][0]["note"], "Duplicate request")

    def test_two_operators_do_not_overwrite_each_other(self):
        self.new_sos()
        self.assertEqual(self.status("APPROVED", expectedVersion=0)[0], 200)
        self.assertEqual(self.status("CANCELLED", expectedVersion=0)[0], 409)

    def test_assigned_person_cannot_be_assigned_twice(self):
        self.new_sos()
        self.new_sos(session=222, mid=1, text=FIRE)
        team, people = self.team_with_people(1)
        for sos in (SOS, SOS2):
            self.status("APPROVED", sos=sos)
        self.assertEqual(self.status("TEAM_ASSIGNED", teamId=team, personnelIds=people)[0], 200)
        code, r = self.status("TEAM_ASSIGNED", sos=SOS2, teamId=team, personnelIds=people)
        self.assertEqual(code, 409)
        self.assertIn("Not available", r["detail"])

    def test_bad_input_is_refused(self):
        self.new_sos()
        self.assertEqual(self.status("FLYING")[0], 409)
        self.assertEqual(self.status("APPROVED", personnelIds=["x"] * 9)[0], 422)
        self.assertEqual(self.call("PATCH", f"/api/sos/{SOS}/status", {"status": "x" * 40})[0], 422)


class Messages(Api):
    def test_reply_via_api_goes_through_the_mesh_once(self):
        self.new_sos()
        self.status("APPROVED")
        body = {"alertId": SOS, "message": "Help is on the way", "clientId": "api-client-1"}
        c1, m1 = self.call("POST", "/api/messages", body)
        c2, m2 = self.call("POST", "/api/messages", body)
        self.assertEqual((c1, c2), (201, 201))
        self.assertEqual(m1["messageId"], m2["messageId"])            # same clientId -> same message
        self.wait(lambda s: "Help is on the way" in self.board.sent())
        self.assertEqual(self.board.sent().count("Help is on the way"), 1)
        msgs = self.call("GET", f"/api/messages?alertId={SOS}")[1]["messages"]
        mine = [m for m in msgs if m["messageType"] == "rescue_reply"]
        self.assertEqual(len(mine), 1)

    def test_reply_refused_before_accept_and_after_resolve(self):
        self.new_sos()
        body = {"alertId": SOS, "message": "hi", "clientId": "api-client-2"}
        self.assertEqual(self.call("POST", "/api/messages", body)[0], 409)
        self.status("REJECTED")
        self.assertEqual(self.call("POST", "/api/messages", {**body, "clientId": "api-client-3"})[0], 409)


class Teams(Api):
    def test_team_and_personnel_management(self):
        team, people = self.team_with_people(1)
        self.assertEqual(self.call("POST", "/api/rescue-teams", {"teamName": "Alpha team"})[0], 409)   # same ID
        self.assertEqual(self.call("PATCH", f"/api/rescue-teams/{team}", {"active": False})[0], 200)
        t = self.call("GET", "/api/rescue-teams")[1]["teams"][0]
        self.assertEqual((t["active"], t["availability"]), (False, "INACTIVE"))
        self.assertIsNone(t["latitude"])                                  # not tracked: not invented
        self.assertEqual(self.call("PATCH", f"/api/personnel/{people[0]}", {"availability": "ASSIGNED"})[0], 409)
        self.assertEqual(self.call("PATCH", f"/api/personnel/{people[0]}", {"availability": "BUSY"})[0], 200)
        code, p = self.call("POST", "/api/personnel", {"name": "Solo", "teamId": team})
        self.assertEqual(code, 201)


class DevicesAndStats(Api):
    def test_devices_are_measured_not_invented(self):
        self.new_sos()
        devs = self.call("GET", "/api/devices")[1]["devices"]
        self.assertEqual([d["deviceId"] for d in devs], ["node1", "node2", "node3", "node4"])
        n4 = devs[3]
        self.assertEqual((n4["nodeType"], n4["status"]), ("Rescue Receiver", "online"))
        self.assertIsNone(n4["batteryLevel"])
        self.assertIsNone(n4["macAddress"])
        self.assertEqual(devs[1]["status"], "unknown")                   # old firmware: no relay report

    def test_stats_count_real_records(self):
        self.new_sos()
        self.new_sos(session=222, mid=1, text=FIRE)
        self.status("APPROVED")
        s = self.call("GET", "/api/dashboard/stats")[1]
        self.assertEqual((s["totalAlerts"], s["pending"], s["accepted"]), (2, 1, 1))
        self.assertEqual(s["byPriority"]["CRITICAL"], 1)
        self.assertFalse(s["cloud"]["enabled"])                          # off unless RESQNET_CLOUD_SYNC=1


class Model(unittest.TestCase):
    def test_priority_rules(self):
        p = api_model.priority
        self.assertEqual(p("OTHER", False, None), "MEDIUM")
        self.assertEqual(p("OTHER", False, {"percent": 10, "isTest": False}), "HIGH")
        self.assertEqual(p("FIRE", False, {"percent": 10, "isTest": True}), "HIGH")
        self.assertEqual(p("FIRE", True, {"percent": 3}), "LOW")

    def test_relay_path_only_when_known(self):
        self.assertEqual(api_model.relay_path(["alt"]), ["node1", "node3", "node4"])
        self.assertIsNone(api_model.relay_path(["main", "alt"]))
        self.assertIsNone(api_model.relay_path([]))


if __name__ == "__main__":
    unittest.main()
