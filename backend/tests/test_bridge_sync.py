"""Phase 2 bridge: queue -> Firestore scenarios (fake Firebase over real HTTP).

Covers: successful delivery, internet loss, restart persistence, reconnection,
duplicates, @NOGPS, multiple queued SOS, failed writes + retry, rules
rejection, staff-status protection, chat/location ordering, Node 4 status.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import unittest

from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.firestore_rest import FirestoreClient
from rescue_centre.bridge.ingest import Ingestor
from rescue_centre.bridge.sync import Syncer

from tests.bridge_fakes.helpers import (SESSION_A, SESSION_B, SOS_DEMO, SOS_GPS, SOS_NOGPS,
                                        FirebaseTest, alert)

REQ_A = "sos_requests/A1B2C3D4"


class DeliveryTests(FirebaseTest):
    def test_sos_delivered_with_all_fields(self):
        self.ingest(alert(SESSION_A, 10, SOS_GPS, ago=4))
        self.assertEqual(self.sync_all()["synced"], 1)
        d = self.fb.get_doc(REQ_A)
        self.assertEqual(d["sosId"], "A1B2C3D4")
        self.assertEqual(d["category"], "MEDICAL")
        self.assertEqual((d["location"]["lat"], d["location"]["lon"]), (12.9716, 77.59456))
        self.assertEqual(d["location"]["source"], "sos_packet")
        self.assertEqual(d["battery"], {"percent": 15, "isTest": False})
        self.assertEqual(int(d["deviceCreatedAt"].timestamp()), 1764590000)
        self.assertEqual(d["meshMessage"], SOS_GPS)
        self.assertEqual(d["rescueStatus"], "PENDING")
        self.assertEqual(d["statusVersion"], 0)
        self.assertIsNone(d["ownerUid"])
        self.assertEqual(d["mesh"]["sessionIds"], [SESSION_A])
        self.assertEqual(d["mesh"]["firstReceivedAt"].timestamp(), self.clock() - 4)
        self.assertIsNone(d["mesh"]["route"])
        self.assertEqual(self.fb.get_doc(f"mesh_sessions/{SESSION_A}")["sosId"], "A1B2C3D4")
        row = self.store.list(qs.SYNCED)[0]
        self.assertIsNotNone(row.synced_at)

    def test_nogps_sos_has_no_location(self):
        self.ingest(alert(SESSION_A, 11, SOS_NOGPS))
        self.sync_all()
        d = self.fb.get_doc("sos_requests/C0FFEE42")
        self.assertIsNone(d["location"])
        self.assertEqual(d["battery"]["percent"], 42)

    def test_demo_sos_marked_simulated(self):
        self.ingest(alert(SESSION_A, 12, SOS_DEMO))
        self.sync_all()
        d = self.fb.get_doc("sos_requests/0BADF00D")
        self.assertTrue(d["simulated"])
        self.assertEqual(d["battery"], {"percent": 5, "isTest": True})

    def test_held_sos_never_reaches_firestore(self):
        self.ingest(alert(SESSION_A, 13, "HELP"))
        self.sync_all()
        self.assertEqual(self.fb.paths("sos_requests"), [])
        self.assertEqual(self.fb.paths("mesh_sessions"), [])
        self.assertEqual(self.statuses(), {qs.HELD: 1})

    def test_multiple_queued_sos_all_delivered(self):
        for i in range(12):
            self.ingest(alert(SESSION_A + i, 100 + i,
                              f"OTHER SOS #{i:08X} @NOGPS T1764590000 B{50 + i}%"))
        self.sync_all()
        self.assertEqual(len(self.fb.paths("sos_requests/")), 12)
        self.assertEqual(len(self.fb.paths("mesh_sessions/")), 12)
        self.assertEqual(self.statuses(), {qs.SYNCED: 12})


class OfflineTests(FirebaseTest):
    def test_internet_down_keeps_everything_then_syncs_on_reconnect(self):
        port = self.fb.port
        self.fb.stop()                                  # internet gone
        self.ingest(alert(SESSION_A, 1, SOS_GPS), alert(SESSION_B, 2, SOS_NOGPS))
        stats = self.syncer.run_once()
        self.assertEqual(stats["retry"], 1)             # stopped after the first failure
        self.assertEqual(self.statuses(), {qs.PENDING: 2})
        self.assertFalse(self.syncer.state.online)
        self.assertEqual(self.store.list(qs.PENDING)[0].attempts, 1)
        self.assertIn("URLError", self.store.list(qs.PENDING)[0].last_error)

        # backoff respected: nothing tried before it expires
        self.assertEqual(self.syncer.run_once()["retry"], 0)

        self.fb.start(port)                             # internet back
        self.clock.advance(120)
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 2})
        self.assertTrue(self.syncer.state.online)
        self.assertIsNotNone(self.fb.get_doc(REQ_A))

    def test_queue_survives_bridge_restart_while_offline(self):
        port = self.fb.port
        self.fb.stop()
        self.ingest(alert(SESSION_A, 1, SOS_GPS), alert(SESSION_A, 2, "[K7Q2] Hi", ptype=3))
        self.syncer.run_once()
        self.store.close()                              # bridge process ends

        self.fb.start(port)
        store2 = self.open_store()                      # bridge started again
        syncer2 = Syncer(store2, self.fs, clock=self.clock)
        self.clock.advance(120)
        for _ in range(3):
            syncer2.run_once()
        self.assertEqual(store2.counts()[qs.SYNCED], 2)
        self.assertIsNotNone(self.fb.get_doc(f"{REQ_A}/messages/u_K7Q2"))

    def test_server_errors_and_timeouts_are_retried(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        for code, status in ((503, "UNAVAILABLE"), (500, "INTERNAL"),
                             (429, "RESOURCE_EXHAUSTED")):
            self.fb.fail_next(1, code, status)
            self.assertEqual(self.syncer.run_once()["retry"], 1, status)
            self.assertEqual(self.statuses(), {qs.PENDING: 1})
            self.clock.advance(120)
        self.fb.delay = 3.0                             # longer than the 2 s client timeout
        self.assertEqual(self.syncer.run_once()["retry"], 1)
        self.fb.delay = 0
        self.clock.advance(120)
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})
        self.assertEqual(len(self.fb.paths("sos_requests/")), 1)

    def test_timeout_after_write_applied_does_not_duplicate(self):
        """Firestore applied the commit but the answer was lost (timeout)."""
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.auth.token()                                # signed in already
        self.fb.reply_delay = 3.0                        # commit applied, reply too late
        self.assertEqual(self.syncer.run_once()["retry"], 1)
        self.fb.reply_delay = 0
        self.assertEqual(self.statuses(), {qs.PENDING: 1})  # not claimed as synced
        self.assertEqual(self.fb.commits, 1)                # ...although it was applied
        self.assertIsNotNone(self.fb.get_doc(REQ_A))
        self.clock.advance(120)
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})
        self.assertEqual(self.fb.get_doc(REQ_A)["mesh"]["sessionIds"], [SESSION_A])

    def test_crash_between_commit_and_mark_synced(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        row = self.store.due()[0]
        self.syncer.sync_row(row)                        # write done ...
        self.store.mark_retry(row.id, qs.PENDING, "simulated crash", 0)  # ... mark lost
        commits = self.fb.commits
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})
        self.assertEqual(self.fb.commits, commits)       # nothing written twice


class DuplicateTests(FirebaseTest):
    def test_same_packet_polled_many_times_one_record(self):
        a = alert(SESSION_A, 1, SOS_GPS)
        for _ in range(5):
            self.ingest(a)
            self.sync_all()
        self.assertEqual(self.fb.paths("sos_requests/"), [REQ_A])
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})

    def test_mesh_sender_minimal_document_follows_the_sessions(self):
        delivery = REQ_A.replace("sos_requests/", "mesh_delivery/")
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        d = self.fb.get_doc(delivery)
        self.assertEqual(set(d), {"sosId", "meshSessionIds", "updatedAt"})     # nothing personal
        self.assertEqual(d["meshSessionIds"], [SESSION_A])
        self.clock.advance(30)
        self.ingest(alert(SESSION_B, 2, SOS_GPS))
        self.sync_all()
        self.assertEqual(self.fb.get_doc(delivery)["meshSessionIds"], [SESSION_A, SESSION_B])
        self.assertEqual(self.fb.get_doc(delivery)["meshSessionIds"],
                         self.fb.get_doc(REQ_A)["mesh"]["sessionIds"])

    def test_sos_retried_on_new_session_merges_into_one_record(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        self.clock.advance(30)
        self.ingest(alert(SESSION_B, 2, SOS_GPS))
        self.sync_all()
        self.assertEqual(self.fb.paths("sos_requests/"), [REQ_A])
        d = self.fb.get_doc(REQ_A)
        self.assertEqual(d["mesh"]["sessionIds"], [SESSION_A, SESSION_B])
        self.assertEqual(d["mesh"]["lastSeenAt"].timestamp() - d["mesh"]["firstReceivedAt"]
                         .timestamp(), 30)
        self.assertEqual(self.fb.get_doc(f"mesh_sessions/{SESSION_B}")["sosId"], "A1B2C3D4")
        self.assertEqual(self.statuses(), {qs.SYNCED: 2})

    def test_queue_restart_does_not_resend_synced(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        commits = self.fb.commits
        self.store.close()
        store2 = self.open_store()
        Ingestor(store2).ingest({"alerts": [alert(SESSION_A, 1, SOS_GPS)], "sessions": []},
                                self.clock())
        Syncer(store2, self.fs, clock=self.clock).run_once()
        self.assertEqual(self.fb.commits, commits)

    def test_session_number_collision_is_not_merged(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        # a different SOS arriving with the same Gateway session number
        self.ingest(alert(SESSION_A, 2, SOS_NOGPS))
        self.sync_all()
        self.assertIsNone(self.fb.get_doc("sos_requests/C0FFEE42"))
        dead = self.store.list(qs.DEAD)
        self.assertEqual(len(dead), 1)
        self.assertIn("collision", dead[0].last_error)


class StaffProtectionTests(FirebaseTest):
    def staff_record(self, **over):
        rec = {"sosId": "A1B2C3D4", "ownerUid": "userA", "rescueStatus": "APPROVED",
               "statusVersion": 1, "approvedBy": "op1", "location": None,
               "battery": {"percent": 77, "isTest": False}, "app": {"gatewayAck": "DELIVERED"},
               "mesh": {"receivedAtRescue": True, "sessionIds": [123456], "route": None}}
        rec.update(over)
        self.fb.seed(REQ_A, rec)

    def test_merge_never_touches_staff_decision_or_phone_data(self):
        self.staff_record()
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        d = self.fb.get_doc(REQ_A)
        self.assertEqual((d["rescueStatus"], d["statusVersion"], d["approvedBy"], d["ownerUid"]),
                         ("APPROVED", 1, "op1", "userA"))
        self.assertEqual(d["battery"]["percent"], 77)               # phone value kept
        self.assertEqual(d["location"]["lat"], 12.9716)             # was empty -> filled
        self.assertEqual(d["mesh"]["sessionIds"], [123456, SESSION_A])

    def test_concurrent_staff_update_is_not_overwritten(self):
        self.staff_record()
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        original_get = self.fs.get
        calls = {"n": 0}

        def get_then_staff_changes(path):
            doc = original_get(path)
            if path == REQ_A and calls["n"] == 0:
                calls["n"] += 1
                cur = self.fb.get_doc(REQ_A)
                cur.update(rescueStatus="RESCUE_DISPATCHED", statusVersion=2)
                self.fb.seed(REQ_A, cur)              # staff wrote in between
            return doc

        self.fs.get = get_then_staff_changes
        self.sync_all()
        d = self.fb.get_doc(REQ_A)
        self.assertEqual((d["rescueStatus"], d["statusVersion"]), ("RESCUE_DISPATCHED", 2))
        self.assertIn(SESSION_A, d["mesh"]["sessionIds"])
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})


class RulesRejectionTests(FirebaseTest):
    def test_rules_refusal_is_kept_and_retried_slowly(self):
        self.fb.seed(f"bridges/{self.uid}", {"active": False})   # e.g. rules/account not ready
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        stats = self.syncer.run_once()
        self.assertEqual(stats["rejected"], 1)
        self.assertEqual(self.statuses(), {qs.REJECTED: 1})
        self.clock.advance(60)
        self.assertEqual(self.syncer.run_once()["rejected"], 0)    # slow retry
        self.fb.seed(f"bridges/{self.uid}", {"active": True})     # fixed
        self.clock.advance(600)
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 1})

    def test_wrong_password_never_dead_letters(self):
        self.syncer.fs = FirestoreClient(self.fb.project, self.make_auth(password="bad"),
                                         base_url=self.fb.firestore_url(), use_proxy=False)
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.syncer.run_once()
        self.assertEqual(self.statuses(), {qs.PENDING: 1})
        self.assertFalse(self.syncer.state.auth_ok)
        self.assertIn("sign-in", self.store.list(qs.PENDING)[0].last_error)


class ChatLocationTests(FirebaseTest):
    def loc(self, session=SESSION_A, lat=12.9716, lon=77.5946, ago=0):
        return {"sessionId": session, "user": "USER_01", "hasLocation": True,
                "lat": lat, "lon": lon, "locationAgoSeconds": ago}

    def test_chat_and_location_after_sos(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS),
                    alert(SESSION_A, 2, "[K7Q2] Water is rising", ptype=3),
                    alert(SESSION_A, 3, "no tag", ptype=3),
                    sessions=[self.loc()])
        self.sync_all()
        m = self.fb.get_doc(f"{REQ_A}/messages/u_K7Q2")
        self.assertEqual((m["text"], m["senderRole"], m["viaMesh"]), ("Water is rising", "user", True))
        self.assertIsNotNone(self.fb.get_doc(f"{REQ_A}/messages/m_{SESSION_A}_3"))
        locs = self.fb.paths(f"{REQ_A}/locations/")
        self.assertEqual(len(locs), 1)
        self.assertEqual(self.fb.get_doc(locs[0])["source"], "mesh_location")
        self.assertEqual(self.statuses(), {qs.SYNCED: 4})

    def test_chat_before_its_sos_waits_then_syncs(self):
        self.ingest(alert(SESSION_A, 2, "[K7Q2] first", ptype=3), sessions=[self.loc()])
        self.syncer.run_once()
        self.assertEqual(self.statuses(), {qs.WAITING_SESSION: 2})
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.SYNCED: 3})

    def test_session_known_only_in_firestore(self):
        self.fb.seed(f"mesh_sessions/{SESSION_A}", {"sessionId": SESSION_A, "sosId": "A1B2C3D4"})
        self.ingest(alert(SESSION_A, 2, "[K7Q2] hi", ptype=3))
        self.sync_all()
        self.assertIsNotNone(self.fb.get_doc(f"{REQ_A}/messages/u_K7Q2"))

    def test_chat_for_held_sos_waits_and_is_never_lost(self):
        self.ingest(alert(SESSION_A, 1, "HELP"), alert(SESSION_A, 2, "still here", ptype=3))
        self.sync_all()
        self.assertEqual(self.statuses(), {qs.HELD: 1, qs.WAITING_SESSION: 1})
        self.assertEqual(self.fb.paths("sos_requests"), [])

    def test_phone_copy_already_there_is_marked_via_mesh(self):
        self.ingest(alert(SESSION_A, 1, SOS_GPS))
        self.sync_all()
        self.fb.seed(f"{REQ_A}/messages/u_K7Q2",
                     {"sosId": "A1B2C3D4", "text": "Water is rising", "senderRole": "user",
                      "senderUid": "userA", "viaApp": True})
        self.ingest(alert(SESSION_A, 2, "[K7Q2] Water is rising", ptype=3))
        self.sync_all()
        m = self.fb.get_doc(f"{REQ_A}/messages/u_K7Q2")
        self.assertEqual((m["senderUid"], m["viaApp"], m["viaMesh"]), ("userA", True, True))
        self.assertEqual(m["meshSessionId"], SESSION_A)

    def test_location_trail_no_duplicates(self):
        self.ingest(alert(SESSION_A, 1, SOS_NOGPS), sessions=[self.loc(lat=12.0)])
        self.sync_all()
        for i in range(3):
            self.clock.advance(5)
            self.ingest(sessions=[self.loc(lat=12.0 + (i + 1) / 1000)])
            self.ingest(sessions=[self.loc(lat=12.0 + (i + 1) / 1000, ago=2)])  # re-poll
        self.sync_all()
        self.assertEqual(len(self.fb.paths("sos_requests/C0FFEE42/locations/")), 4)
        # the SOS record itself keeps location None: @NOGPS is never overwritten by the trail
        self.assertIsNone(self.fb.get_doc("sos_requests/C0FFEE42")["location"])


class NodeStatusTests(FirebaseTest):
    def test_node4_status_written_when_seen(self):
        self.store.kv_set("node4_status", {"last_poll_ok": True, "last_seen_at": self.clock(),
                                           "last_poll_at": self.clock(), "last_error": None})
        self.assertTrue(self.syncer.push_node_status())
        d = self.fb.get_doc("nodes/node4")
        self.assertTrue(d["lastPollOk"])
        self.assertEqual(d["observedBy"], self.uid)
        self.assertEqual(d["lastSeenAt"].timestamp(), self.clock())
        self.assertFalse(self.syncer.push_node_status())        # throttled
        self.store.kv_set("node4_status", {"last_poll_ok": False, "last_seen_at": self.clock(),
                                           "last_poll_at": self.clock() + 3,
                                           "last_error": "Node 4 not reachable"})
        self.assertTrue(self.syncer.push_node_status())          # change -> immediate
        self.assertFalse(self.fb.get_doc("nodes/node4")["lastPollOk"])

    def test_never_seen_node4_has_null_last_seen(self):
        self.store.kv_set("node4_status", {"last_poll_ok": False, "last_poll_at": self.clock(),
                                           "last_error": "timeout"})
        self.syncer.push_node_status(force=True)
        self.assertIsNone(self.fb.get_doc("nodes/node4")["lastSeenAt"])

    def test_node_status_offline_is_not_fatal(self):
        self.store.kv_set("node4_status", {"last_poll_ok": True, "last_seen_at": self.clock(),
                                           "last_poll_at": self.clock(), "last_error": None})
        self.fb.stop()
        self.assertFalse(self.syncer.push_node_status(force=True))


if __name__ == "__main__":
    unittest.main()
