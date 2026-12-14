"""Phase 2 bridge: Firestore document builders (reuse of Phase 1 schema).

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import unittest
from datetime import datetime, timedelta, timezone

from rescue_centre import schema
from rescue_centre.bridge import mapper
from rescue_centre.packet_parser import parse_chat, parse_sos

from tests.bridge_fakes.helpers import SOS_GPS, SOS_NOGPS

T = datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc)


class SosDocTests(unittest.TestCase):
    def test_same_as_phase1_builder(self):
        d = mapper.sos_request_doc(SOS_GPS, session_id=5, mesh_user="USER_01", received_at=T)
        expected = schema.new_sos_request_from_mesh(parse_sos(SOS_GPS), session_id=5,
                                                    mesh_user="USER_01", received_at=T)
        self.assertEqual(d, expected)
        self.assertEqual(d["location"]["lat"], 12.9716)
        self.assertEqual(d["battery"], {"percent": 15, "isTest": False})
        self.assertEqual(d["category"], "MEDICAL")
        self.assertEqual(d["deviceCreatedAt"], datetime.fromtimestamp(1764590000, timezone.utc))
        self.assertEqual(d["rescueStatus"], "PENDING")
        self.assertEqual(d["meshMessage"], SOS_GPS)

    def test_nogps_never_gets_coordinates(self):
        d = mapper.sos_request_doc(SOS_NOGPS, session_id=5, mesh_user="U", received_at=T)
        self.assertIsNone(d["location"])
        self.assertEqual(d["battery"], {"percent": 42, "isTest": False})

    def test_unparseable_text_is_refused(self):
        with self.assertRaises(ValueError):
            mapper.sos_request_doc("HELP", session_id=5, mesh_user="U", received_at=T)


class MergeTests(unittest.TestCase):
    def new(self, text=SOS_GPS, session=2, at=T):
        return mapper.sos_request_doc(text, session_id=session, mesh_user="USER_01", received_at=at)

    def test_adds_session_and_keeps_staff_fields(self):
        existing = self.new(session=1)
        existing.update(rescueStatus="APPROVED", statusVersion=1, approvedBy="op1",
                        ownerUid="userA")
        later = T + timedelta(minutes=3)
        changes, mask, notes = mapper.merge_mesh_into_existing(
            existing, self.new(session=2, at=later), session_id=2, now=later)
        self.assertEqual(set(mask), {"mesh", "updatedAt"})
        self.assertEqual(changes["mesh"]["sessionIds"], [1, 2])
        self.assertEqual(changes["mesh"]["firstReceivedAt"], T)
        self.assertEqual(changes["mesh"]["lastSeenAt"], later)
        for f in ("rescueStatus", "statusVersion", "approvedBy", "ownerUid", "chat", "app"):
            self.assertNotIn(f, changes)
        self.assertTrue(set(mask) <= set(mapper.BRIDGE_MERGE_KEYS))

    def test_identical_copy_changes_nothing(self):
        existing = self.new(session=2)
        changes, mask, _ = mapper.merge_mesh_into_existing(existing, self.new(session=2),
                                                           session_id=2, now=T)
        self.assertEqual((changes, mask), ({}, []))

    def test_fills_empty_fields_only(self):
        staff_made = {"sosId": "A1B2C3D4", "rescueStatus": "PENDING", "statusVersion": 0,
                      "location": None, "battery": {"percent": 80, "isTest": False},
                      "mesh": None}
        changes, mask, _ = mapper.merge_mesh_into_existing(staff_made, self.new(), session_id=2,
                                                           now=T)
        self.assertEqual(changes["location"]["lat"], 12.9716)   # was empty
        self.assertNotIn("battery", changes)                     # phone value kept
        self.assertEqual(changes["mesh"]["sessionIds"], [2])
        self.assertIn("meshMessage", changes)

    def test_never_replaces_existing_location(self):
        existing = self.new(session=1)
        existing["location"] = {"lat": 1.0, "lon": 2.0, "source": "app_gps", "at": T}
        changes, _, _ = mapper.merge_mesh_into_existing(existing, self.new(), session_id=2, now=T)
        self.assertNotIn("location", changes)

    def test_nogps_copy_does_not_erase_location(self):
        existing = self.new(SOS_GPS, session=1)
        nogps = mapper.sos_request_doc(SOS_GPS.replace("@12.97160,77.59456", "@NOGPS"),
                                       session_id=2, mesh_user="USER_01", received_at=T)
        changes, _, _ = mapper.merge_mesh_into_existing(existing, nogps, session_id=2, now=T)
        self.assertNotIn("location", changes)

    def test_session_list_capped_at_20(self):
        existing = self.new(session=1)
        existing["mesh"]["sessionIds"] = list(range(1, 21))
        later = T + timedelta(seconds=5)
        changes, _, notes = mapper.merge_mesh_into_existing(existing, self.new(at=later),
                                                            session_id=99, now=later)
        self.assertEqual(len(changes["mesh"]["sessionIds"]), 20)
        self.assertTrue(any("20" in n for n in notes))

    def test_old_mesh_without_timestamps_is_completed(self):
        existing = {"mesh": {"receivedAtRescue": True, "sessionIds": [123456], "route": None}}
        changes, _, _ = mapper.merge_mesh_into_existing(existing, self.new(), session_id=2, now=T)
        self.assertEqual(changes["mesh"]["sessionIds"], [123456, 2])
        self.assertEqual(changes["mesh"]["firstReceivedAt"], T)


class OtherDocTests(unittest.TestCase):
    def test_tagged_chat_uses_phase1_id(self):
        doc_id, d = mapper.chat_message_doc("A1B2C3D4", parse_chat("[K7Q2] Water is rising"),
                                            session_id=5, mesh_message_id=9, created_at=T)
        self.assertEqual(doc_id, "u_K7Q2")
        self.assertEqual(d["text"], "Water is rising")
        self.assertEqual(set(d), set(mapper.MESH_MESSAGE_KEYS))
        self.assertIsNone(d["senderUid"])
        self.assertFalse(d["readByStaff"])

    def test_untagged_chat_uses_phase1_id(self):
        doc_id, d = mapper.chat_message_doc("A1B2C3D4", parse_chat("help us"),
                                            session_id=5, mesh_message_id=9, created_at=T)
        self.assertEqual(doc_id, schema.untagged_mesh_message_id(5, 9))
        self.assertEqual(d["text"], "help us")

    def test_location_uses_phase1_builder(self):
        d = mapper.location_doc("A1B2C3D4", session_id=5, lat=12.5, lon=77.5, fix_at=T,
                                observed_at=T)
        self.assertEqual(d["source"], "mesh_location")
        self.assertEqual(set(d), set(mapper.LOCATION_KEYS))
        with self.assertRaises(ValueError):
            mapper.location_doc("A1B2C3D4", session_id=5, lat=91, lon=0, fix_at=T, observed_at=T)

    def test_node4_doc_reports_only_observations(self):
        d = mapper.node4_doc(bridge_uid="b1", last_seen_at=None, last_poll_at=T,
                             last_poll_ok=False, last_error="x" * 500, now=T)
        self.assertIsNone(d["lastSeenAt"])
        self.assertEqual(len(d["lastError"]), 200)
        self.assertEqual(set(d), set(mapper.NODE_KEYS))


if __name__ == "__main__":
    unittest.main()
