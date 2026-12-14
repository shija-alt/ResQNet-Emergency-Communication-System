"""Tests for rescue_centre.schema, including a consistency check against
firestore.rules so the Python model and the security rules never drift apart.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import re
import unittest
from datetime import datetime, timezone
from pathlib import Path

from rescue_centre import schema
from rescue_centre.packet_parser import parse_sos

RULES_PATH = Path(__file__).resolve().parents[2] / "firestore.rules"
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


class StatusModelTests(unittest.TestCase):
    # Requirement changed 2026-12-02 (team assignment re-added): previously this
    # test asserted that NO assignment status existed.
    def test_team_must_be_assigned_after_confirmation(self):
        self.assertEqual(schema.TRANSITIONS["APPROVED"], ("TEAM_ASSIGNED", "CANCELLED"))
        self.assertFalse(schema.can_transition("APPROVED", "RESCUE_DISPATCHED"))
        self.assertEqual(schema.TRANSITIONS["TEAM_ASSIGNED"], ("RESCUE_DISPATCHED", "CANCELLED"))
        self.assertNotIn("ASSIGNED", schema.MANUAL_AVAILABILITY)

    def test_transitions_cover_every_status(self):
        self.assertEqual(set(schema.TRANSITIONS), set(schema.STATUSES))
        for targets in schema.TRANSITIONS.values():
            self.assertTrue(set(targets) <= set(schema.STATUSES))

    def test_happy_path(self):
        path = ["PENDING", "APPROVED", "TEAM_ASSIGNED", "RESCUE_DISPATCHED",
                "REACHED_LOCATION", "RESCUE_IN_PROGRESS", "RESOLVED"]
        for a, b in zip(path, path[1:]):
            self.assertTrue(schema.can_transition(a, b), f"{a}->{b}")

    def test_forbidden_jumps(self):
        self.assertFalse(schema.can_transition("PENDING", "RESOLVED"))
        self.assertFalse(schema.can_transition("REJECTED", "APPROVED"))
        self.assertFalse(schema.can_transition("RESOLVED", "PENDING"))
        self.assertFalse(schema.can_transition("APPROVED", "APPROVED"))

    def test_terminal_statuses_close_user_chat(self):
        self.assertEqual(set(schema.TERMINAL_STATUSES), {"REJECTED", "RESOLVED", "CANCELLED"})
        self.assertEqual(set(schema.CHAT_CLOSED_STATUSES), set(schema.TERMINAL_STATUSES))

    def test_every_non_pending_status_has_stamps(self):
        self.assertEqual(set(schema.STATUS_STAMPS), set(schema.STATUSES) - {"PENDING"})


class RulesConsistencyTests(unittest.TestCase):
    """Parses firestore.rules and compares it with schema.py."""

    @classmethod
    def setUpClass(cls):
        cls.rules = RULES_PATH.read_text(encoding="utf-8")

    def _ternary_map(self, function_name):
        body = re.search(rf"function {function_name}\(s\) \{{(.*?)\n    \}}",
                         self.rules, re.DOTALL).group(1)
        return {m.group(1): tuple(re.findall(r"'([A-Za-z_]+)'", m.group(2)))
                for m in re.finditer(r"s == '([A-Z_]+)' \? \[([^\]]*)\]", body)}

    def test_transitions_match_rules(self):
        rules_map = self._ternary_map("allowedNext")
        expected = {s: t for s, t in schema.TRANSITIONS.items() if t}
        self.assertEqual(rules_map, expected)

    def test_stamps_match_rules(self):
        self.assertEqual(self._ternary_map("stampFields"), schema.STATUS_STAMPS)

    def test_chat_closed_matches_rules(self):
        body = re.search(r"function chatClosed\(s\) \{ return s in \[([^\]]*)\]", self.rules).group(1)
        self.assertEqual(set(re.findall(r"'([A-Z_]+)'", body)), set(schema.CHAT_CLOSED_STATUSES))

    def test_text_limit_matches_parser(self):
        from rescue_centre.packet_parser import CHAT_TEXT_MAX_BYTES
        self.assertIn(f"d.text.size() <= {CHAT_TEXT_MAX_BYTES}", self.rules)

    def test_no_client_deletes(self):
        for m in re.finditer(r"allow ([a-z, ]*delete[a-z, ]*): if (.*?);", self.rules):
            if "fcm_tokens" in self.rules[max(0, m.start() - 200):m.start()]:
                continue  # notification tokens may be removed by their owner
            self.assertEqual(m.group(2).strip(), "false", m.group(0))


class BuilderTests(unittest.TestCase):
    def test_sos_request_from_mesh_uses_only_packet_data(self):
        p = parse_sos("FIRE SOS #0F1E2D3C @NOGPS T1764590000 B42%T")
        doc = schema.new_sos_request_from_mesh(p, session_id=123456, mesh_user="USER_01",
                                               received_at=NOW)
        self.assertEqual(doc["sosId"], "0F1E2D3C")
        self.assertIsNone(doc["location"])          # NOGPS stays empty
        self.assertIsNone(doc["mesh"]["route"])     # firmware does not report the relay
        self.assertEqual(doc["battery"], {"percent": 42, "isTest": True})
        self.assertEqual(doc["rescueStatus"], "PENDING")
        self.assertEqual(doc["statusVersion"], 0)
        self.assertIsNone(doc["ownerUid"])
        self.assertEqual(doc["mesh"]["sessionIds"], [123456])

    def test_sos_request_location_from_packet(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%")
        doc = schema.new_sos_request_from_mesh(p, session_id=1, mesh_user="USER_01",
                                               received_at=NOW)
        self.assertEqual(doc["location"]["lat"], 12.97160)
        self.assertEqual(doc["location"]["source"], "sos_packet")

    def test_unparsed_packet_is_refused(self):
        with self.assertRaises(ValueError):
            schema.new_sos_request_from_mesh(parse_sos("HELP"), session_id=1,
                                             mesh_user="X", received_at=NOW)

    def test_message_ids(self):
        self.assertEqual(schema.user_message_id("K7Q2"), "u_K7Q2")
        self.assertEqual(schema.rescue_message_id("K7Q2"), "r_K7Q2")
        self.assertEqual(schema.untagged_mesh_message_id(99, 7), "m_99_7")
        with self.assertRaises(ValueError):
            schema.user_message_id("bad")

    def test_history_entry(self):
        e = schema.status_history_entry(sos_id="A1B2C3D4", version=1, previous="PENDING",
                                        new="APPROVED", changed_by="uid1", changed_at=NOW)
        self.assertEqual(schema.history_doc_id(e["version"]), "v1")
        with self.assertRaises(ValueError):
            schema.status_history_entry(sos_id="A1B2C3D4", version=1, previous="PENDING",
                                        new="RESCUE_ASSIGNED", changed_by="u", changed_at=NOW)

    def test_location_range(self):
        with self.assertRaises(ValueError):
            schema.location_map(91, 0, "app_gps", NOW)


if __name__ == "__main__":
    unittest.main()
