"""Tests for rescue_centre.packet_parser.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v

SOS fixtures are copied from the Flutter app's own tests
(test/widget_test.dart -> buildSosMessage), so both sides agree on the format.
"""

import unittest
from datetime import datetime, timezone

from rescue_centre.packet_parser import (
    CHAT_TEXT_MAX_BYTES,
    MESH_MESSAGE_MAX_BYTES,
    format_chat,
    format_status_line,
    is_valid_tag,
    new_tag,
    parse_chat,
    parse_sos,
    parse_status_line,
    truncate_utf8,
    utf8_len,
)


class ParseSosTests(unittest.TestCase):
    def test_full_sos_from_flutter_test(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%")
        self.assertTrue(p.valid)
        self.assertEqual(p.sos_id, "A1B2C3D4")
        self.assertEqual(p.category, "MEDICAL")
        self.assertFalse(p.simulated)
        self.assertAlmostEqual(p.lat, 12.97160)
        self.assertAlmostEqual(p.lon, 77.59456)
        self.assertTrue(p.has_gps)
        self.assertEqual(p.device_time, datetime.fromtimestamp(1764590000, tz=timezone.utc))
        self.assertEqual(p.battery_percent, 15)
        self.assertFalse(p.battery_is_test)

    def test_test_battery_marker(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%T")
        self.assertTrue(p.valid)
        self.assertEqual(p.battery_percent, 15)
        self.assertTrue(p.battery_is_test)

    def test_nogps_is_never_turned_into_coordinates(self):
        p = parse_sos("FIRE SOS #0F1E2D3C @NOGPS T1764590000 B42%T")
        self.assertTrue(p.valid)
        self.assertIsNone(p.lat)
        self.assertIsNone(p.lon)
        self.assertFalse(p.has_gps)

    def test_demo_is_marked_simulated(self):
        p = parse_sos("OTHER DEMO #A1B2C3D4 @NOGPS T1764590000")
        self.assertTrue(p.valid)
        self.assertTrue(p.simulated)
        self.assertIsNone(p.battery_percent)

    def test_worst_case_negative_coordinates_and_100_percent(self):
        msg = "ACCIDENT SOS #FFFFFFFF @-89.12346,-179.12346 T4102444799 B100%T"
        self.assertLessEqual(utf8_len(msg), MESH_MESSAGE_MAX_BYTES)
        p = parse_sos(msg)
        self.assertTrue(p.valid)
        self.assertAlmostEqual(p.lat, -89.12346)
        self.assertAlmostEqual(p.lon, -179.12346)
        self.assertEqual(p.battery_percent, 100)

    def test_short_timestamp_used_by_flutter_tests(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 @NOGPS T1")
        self.assertTrue(p.valid)
        self.assertEqual(p.device_time.year, 1970)

    def test_every_category(self):
        for c in ("MEDICAL", "FIRE", "ACCIDENT", "OTHER"):
            self.assertEqual(parse_sos(f"{c} SOS #A1B2C3D4 @NOGPS T1764590000").category, c)

    def test_plain_gateway_form_text_is_not_parsed(self):
        for text in ("HELP", "SOS", "", "   "):
            p = parse_sos(text)
            self.assertFalse(p.valid)
            self.assertIsNone(p.sos_id)
            self.assertIsNone(p.lat)

    def test_malformed_text_keeps_only_the_sos_id(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 something else")
        self.assertFalse(p.valid)
        self.assertEqual(p.sos_id, "A1B2C3D4")
        self.assertIsNone(p.lat)
        self.assertIsNone(p.category)

    def test_out_of_range_gps_is_rejected(self):
        p = parse_sos("MEDICAL SOS #A1B2C3D4 @95.00000,77.59456 T1764590000")
        self.assertFalse(p.valid)
        self.assertIsNone(p.lat)

    def test_battery_over_100_is_rejected(self):
        self.assertFalse(parse_sos("MEDICAL SOS #A1B2C3D4 @NOGPS T1 B150%").valid)

    def test_lowercase_or_short_ids_are_rejected(self):
        self.assertFalse(parse_sos("MEDICAL SOS #a1b2c3d4 @NOGPS T1").valid)
        self.assertFalse(parse_sos("MEDICAL SOS #A1B2C3 @NOGPS T1").valid)

    def test_non_string_input(self):
        self.assertFalse(parse_sos(None).valid)


class ChatTagTests(unittest.TestCase):
    def test_new_tags_are_valid_and_vary(self):
        tags = {new_tag() for _ in range(200)}
        self.assertTrue(all(is_valid_tag(t) for t in tags))
        self.assertGreater(len(tags), 190)

    def test_round_trip_preserves_original_text(self):
        text = "Water is rising, we are on the roof"
        raw = format_chat("K7Q2", text)
        self.assertEqual(raw, "[K7Q2] Water is rising, we are on the roof")
        parsed = parse_chat(raw)
        self.assertEqual(parsed.tag, "K7Q2")
        self.assertEqual(parsed.text, text)

    def test_max_length_fits_the_packet(self):
        text = "x" * CHAT_TEXT_MAX_BYTES
        self.assertEqual(utf8_len(format_chat("AAAA", text)), MESH_MESSAGE_MAX_BYTES)
        with self.assertRaises(ValueError):
            format_chat("AAAA", text + "x")

    def test_limit_counts_bytes_not_characters(self):
        text = "സ" * 19  # Malayalam letter = 3 bytes in UTF-8 -> 57 bytes
        self.assertEqual(len(text), 19)
        with self.assertRaises(ValueError):
            format_chat("AAAA", text)
        self.assertLessEqual(utf8_len(format_chat("AAAA", text[:18])), MESH_MESSAGE_MAX_BYTES)

    def test_text_is_never_silently_cut(self):
        with self.assertRaises(ValueError):
            format_chat("AAAA", "a" * 100)

    def test_empty_and_bad_tag(self):
        with self.assertRaises(ValueError):
            format_chat("AAAA", "   ")
        for bad in ("aaaa", "AAA", "AAAAA", "A-A1", None):
            with self.assertRaises(ValueError):
                format_chat(bad, "hi")

    def test_untagged_legacy_text(self):
        p = parse_chat("hello from dashboard.py")
        self.assertIsNone(p.tag)
        self.assertEqual(p.text, "hello from dashboard.py")

    def test_tag_like_text_without_space_is_untagged(self):
        self.assertIsNone(parse_chat("[K7Q2]no space").tag)

    def test_sos_text_is_not_a_chat_tag(self):
        self.assertIsNone(parse_chat("MEDICAL SOS #A1B2C3D4 @NOGPS T1").tag)


class StatusLineTests(unittest.TestCase):
    def test_round_trip(self):
        line = format_status_line("A1B2C3D4", 2, "APPROVED")
        self.assertEqual(line, "#A1B2C3D4 ST2 APPROVED")
        p = parse_status_line(line)
        self.assertEqual((p.sos_id, p.version, p.status, p.note), ("A1B2C3D4", 2, "APPROVED", None))

    def test_long_rejection_reason_is_shortened_to_fit(self):
        reason = "Duplicate of an earlier request from the same location, team already on site"
        line = format_status_line("A1B2C3D4", 1, "REJECTED", reason)
        self.assertLessEqual(utf8_len(line), MESH_MESSAGE_MAX_BYTES)
        self.assertTrue(line.startswith("#A1B2C3D4 ST1 REJECTED Duplicate"))
        self.assertTrue(line.endswith("..."))
        self.assertEqual(parse_status_line(line).status, "REJECTED")

    def test_multibyte_note_never_exceeds_63_bytes(self):
        line = format_status_line("A1B2C3D4", 9999, "RESCUE_IN_PROGRESS", "സ" * 40)
        self.assertLessEqual(utf8_len(line), MESH_MESSAGE_MAX_BYTES)
        line.encode("utf-8").decode("utf-8")  # still valid UTF-8

    def test_longest_status_fits(self):
        line = format_status_line("FFFFFFFF", 9999, "RESCUE_IN_PROGRESS")
        self.assertLessEqual(utf8_len(line), MESH_MESSAGE_MAX_BYTES)

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            format_status_line("A1B2C3D4", 1, "RESCUE_ASSIGNED")  # removed status
        with self.assertRaises(ValueError):
            format_status_line("bad", 1, "APPROVED")
        with self.assertRaises(ValueError):
            format_status_line("A1B2C3D4", -1, "APPROVED")

    def test_chat_and_unknown_statuses_are_not_status_lines(self):
        self.assertIsNone(parse_status_line("[K7Q2] hello"))
        self.assertIsNone(parse_status_line("#A1B2C3D4 ST2 TEAM_ON_MOON"))
        self.assertIsNone(parse_status_line("MEDICAL SOS #A1B2C3D4 @NOGPS T1"))


class Utf8Tests(unittest.TestCase):
    def test_truncate_never_splits_a_character(self):
        s = "abസസ"  # 2 + 3 + 3 bytes
        self.assertEqual(truncate_utf8(s, 4), "ab")
        self.assertEqual(truncate_utf8(s, 5), "abസ")
        self.assertEqual(truncate_utf8(s, 0), "")


if __name__ == "__main__":
    unittest.main()
