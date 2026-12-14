"""Phase 2 bridge: reading Node 4 /alerts into the local queue.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import unittest

from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.errors import Node4BadResponse
from rescue_centre.bridge.ingest import Ingestor

from tests.bridge_fakes.helpers import (SESSION_A, SESSION_B, SOS_DEMO, SOS_GPS, SOS_NOGPS,
                                        TempDirTest, alert, response)


class IngestTests(TempDirTest):
    def setUp(self):
        super().setUp()
        self.store = self.open_store()
        self.ing = Ingestor(self.store)

    def run_ingest(self, alerts=(), sessions=()):
        return self.ing.ingest(response(alerts, sessions), self.clock())

    # ----------------------------------------------------------- SOS

    def test_valid_sos_is_queued_with_estimated_receive_time(self):
        rep = self.run_ingest([alert(SESSION_A, 10, SOS_GPS, ago=7)])
        self.assertEqual(rep.new_sos, 1)
        row = self.store.due()[0]
        self.assertEqual((row.kind, row.sos_id, row.status), ("sos", "A1B2C3D4", qs.PENDING))
        self.assertEqual(row.received_at, self.clock() - 7)
        self.assertEqual(row.raw_message, SOS_GPS)  # stored exactly as received

    def test_nogps_sos_is_queued(self):
        rep = self.run_ingest([alert(SESSION_A, 11, SOS_NOGPS)])
        self.assertEqual(rep.new_sos, 1)
        self.assertEqual(self.store.due()[0].sos_id, "C0FFEE42")

    def test_demo_sos_is_queued_as_is(self):
        self.run_ingest([alert(SESSION_A, 12, SOS_DEMO)])
        self.assertEqual(self.store.due()[0].sos_id, "0BADF00D")

    def test_sos_without_sos_id_is_held_locally_not_sent(self):
        rep = self.run_ingest([alert(SESSION_A, 13, "HELP")])
        self.assertEqual((rep.new_sos, rep.held), (0, 1))
        self.assertEqual(self.store.due(), [])
        held = self.store.list(qs.HELD)
        self.assertEqual(len(held), 1)
        self.assertIsNone(held[0].sos_id)
        self.assertEqual(held[0].raw_message, "HELP")
        self.assertIn("no SOS ID", held[0].last_error)

    def test_broken_sos_with_id_is_held_not_guessed(self):
        bad_gps = "MEDICAL SOS #A1B2C3D4 @99.00000,77.59456 T1764590000"
        self.run_ingest([alert(SESSION_A, 14, bad_gps)])
        held = self.store.list(qs.HELD)[0]
        self.assertIsNone(held.sos_id)
        self.assertEqual(held.payload["looseSosId"], "A1B2C3D4")
        self.assertIn("out of range", held.last_error)

    def test_same_packet_on_every_poll_is_queued_once(self):
        a = alert(SESSION_A, 10, SOS_GPS)
        self.run_ingest([a])
        self.clock.advance(2)
        rep = self.run_ingest([dict(a, seconds_ago=2)])
        self.assertEqual((rep.new_sos, rep.duplicates), (0, 1))
        self.assertEqual(self.store.counts()[qs.PENDING], 1)

    def test_sos_retry_over_new_session_is_a_separate_mesh_copy(self):
        self.run_ingest([alert(SESSION_A, 10, SOS_GPS), alert(SESSION_B, 11, SOS_GPS)])
        rows = self.store.due()
        self.assertEqual([r.sos_id for r in rows], ["A1B2C3D4", "A1B2C3D4"])
        self.assertEqual({r.session_id for r in rows}, {SESSION_A, SESSION_B})

    def test_multiple_sos_keep_order(self):
        msgs = [f"OTHER SOS #0000000{i} @NOGPS T1764590000" for i in range(5)]
        self.run_ingest([alert(SESSION_A + i, i, m) for i, m in enumerate(msgs)])
        self.assertEqual([r.sos_id for r in self.store.due()], [f"0000000{i}" for i in range(5)])

    # ----------------------------------------------------------- CHAT

    def test_chat_tagged_and_untagged(self):
        rep = self.run_ingest([alert(SESSION_A, 20, "[K7Q2] Water is rising", ptype=3),
                               alert(SESSION_A, 21, "no tag here", ptype=3)])
        self.assertEqual(rep.new_chat, 2)
        a, b = self.store.due()
        self.assertEqual((a.payload["tag"], a.payload["text"]), ("K7Q2", "Water is rising"))
        self.assertEqual((b.payload["tag"], b.payload["text"]), (None, "no tag here"))

    def test_empty_chat_is_malformed(self):
        rep = self.run_ingest([alert(SESSION_A, 22, "   ", ptype=3)])
        self.assertEqual((rep.new_chat, rep.malformed), (0, 1))

    # ----------------------------------------------------------- malformed

    def test_malformed_responses_raise(self):
        for bad in (None, [], "text", {"alerts": "x"}, {"sessions": []}):
            with self.assertRaises(Node4BadResponse):
                self.ing.ingest(bad, self.clock())

    def test_malformed_alerts_are_skipped_and_others_kept(self):
        good = alert(SESSION_A, 30, SOS_GPS)
        bad = [
            "not an object",
            dict(good, sessionId=0),
            dict(good, sessionId=-5),
            dict(good, sessionId=2 ** 32),
            dict(good, sessionId="123"),
            dict(good, sessionId=True),
            dict(good, messageId=None),
            dict(good, type=2),                 # ACK never appears in /alerts
            dict(good, type=99),
            dict(good, message=None),
            dict(good, message="x" * 64),       # longer than the 63-byte field
            dict(good, user=None),
            dict(good, seconds_ago=-1),
            {k: v for k, v in good.items() if k != "seconds_ago"},
        ]
        rep = self.run_ingest(bad + [good])
        self.assertEqual(rep.malformed, len(bad))
        self.assertEqual(rep.new_sos, 1)
        self.assertEqual(self.store.counts()["MALFORMED"], len(bad))

    def test_malformed_item_logged_only_once(self):
        bad = dict(alert(SESSION_A, 1, SOS_GPS), type=99)
        with self.assertLogs("resqnet.bridge.ingest", "WARNING") as cm:
            self.run_ingest([bad])
            self.run_ingest([bad])
        self.assertEqual(sum("Malformed" in m for m in cm.output), 1)

    # ----------------------------------------------------------- locations

    def loc(self, session=SESSION_A, lat=12.9716, lon=77.5946, ago=0, **kw):
        d = {"sessionId": session, "user": "USER_01", "hasLocation": True,
             "lat": lat, "lon": lon, "locationAgoSeconds": ago}
        d.update(kw)
        return d

    def test_location_fix_queued_once_despite_polling_jitter(self):
        self.run_ingest(sessions=[self.loc(ago=1)])
        for step in range(5):                     # same fix seen on later polls
            self.clock.advance(2)
            self.run_ingest(sessions=[self.loc(ago=1 + 2 * (step + 1) + (step % 2))])
        self.assertEqual(self.store.counts()[qs.PENDING], 1)

    def test_new_fix_same_place_is_new_point(self):
        self.run_ingest(sessions=[self.loc(ago=0)])
        self.clock.advance(10)
        self.run_ingest(sessions=[self.loc(ago=0)])  # fresh LOCATION packet, same coords
        self.assertEqual(self.store.counts()[qs.PENDING], 2)

    def test_moved_is_new_point_and_ids_are_stable(self):
        self.run_ingest(sessions=[self.loc(lat=12.0)])
        self.clock.advance(5)
        self.run_ingest(sessions=[self.loc(lat=12.001)])
        a, b = self.store.due()
        self.assertNotEqual(a.payload["docId"], b.payload["docId"])
        self.assertRegex(a.payload["docId"], r"^s3141592653_\d+_[0-9a-f]{6}$")

    def test_session_without_location_creates_nothing(self):
        rep = self.run_ingest(sessions=[{"sessionId": SESSION_A, "user": "U", "hasLocation": False}])
        self.assertEqual(rep.new_locations, 0)
        self.assertEqual(self.store.counts()[qs.PENDING], 0)

    def test_invalid_coordinates_are_malformed_never_stored(self):
        rep = self.run_ingest(sessions=[self.loc(lat=91), self.loc(lon="77"), self.loc(lat=None),
                                        self.loc(ago=-3), self.loc(lat=float("nan"))])
        self.assertEqual((rep.new_locations, rep.malformed), (0, 5))

    def test_location_marker_survives_restart(self):
        self.run_ingest(sessions=[self.loc(ago=3)])
        self.store.close()
        self.store = self.open_store()
        self.ing = Ingestor(self.store)
        self.clock.advance(2)
        self.run_ingest(sessions=[self.loc(ago=5)])
        self.assertEqual(self.store.counts()[qs.PENDING], 1)

    # ----------------------------------------------------------- gaps

    def test_node4_reboot_is_warned(self):
        self.run_ingest([alert(SESSION_A, 1, SOS_GPS, received_ms=600_000, ago=0)])
        self.clock.advance(5)
        with self.assertLogs("resqnet.bridge.ingest", "WARNING") as cm:
            self.run_ingest([alert(SESSION_B, 2, SOS_NOGPS, received_ms=2_000, ago=0)])
        self.assertTrue(any("restarted" in m for m in cm.output))

    def test_full_list_of_new_alerts_is_warned(self):
        self.run_ingest([alert(SESSION_A, 1, SOS_GPS)])
        batch = [alert(SESSION_B, 100 + i, f"[A{i:03d}] hi", ptype=3) for i in range(40)]
        with self.assertLogs("resqnet.bridge.ingest", "WARNING") as cm:
            self.run_ingest(batch)
        self.assertTrue(any("pushed out" in m for m in cm.output))


if __name__ == "__main__":
    unittest.main()
