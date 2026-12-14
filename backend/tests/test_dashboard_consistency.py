"""The web dashboard (dashboard_web/js/model.js) must use the same status
workflow and stamp fields as schema.py (which test_schema.py ties to
firestore.rules), so the dashboard can never offer a step the rules refuse."""

import json
import re
import unittest
from pathlib import Path

from rescue_centre import schema
from rescue_centre.packet_parser import CHAT_TEXT_MAX_BYTES

MODEL = (Path(__file__).resolve().parents[2] / "dashboard_web" / "js" / "model.js").read_text(encoding="utf-8")


def js_json(name):
    m = re.search(rf"export const {name} = /\*JSON\*/(.*?)/\*END\*/;", MODEL, re.S)
    return json.loads(m.group(1))


class DashboardConsistencyTests(unittest.TestCase):
    def test_transitions(self):
        self.assertEqual({k: tuple(v) for k, v in js_json("TRANSITIONS").items()}, schema.TRANSITIONS)

    def test_stamps(self):
        self.assertEqual({k: tuple(v) for k, v in js_json("STAMPS").items()}, schema.STATUS_STAMPS)

    def test_reply_limit(self):
        self.assertIn(f"CHAT_MAX_BYTES = {CHAT_TEXT_MAX_BYTES};", MODEL)

    def test_personnel_limit_and_availability(self):
        self.assertIn(f"MAX_PERSONNEL = {schema.MAX_PERSONNEL_PER_ASSIGNMENT};", MODEL)
        self.assertIn("MANUAL_AVAILABILITY = ['AVAILABLE', 'BUSY', 'UNAVAILABLE'];", MODEL)
        self.assertEqual(schema.MANUAL_AVAILABILITY, ("AVAILABLE", "BUSY", "UNAVAILABLE"))

    def test_phone_app_knows_every_status(self):
        dart = (Path(__file__).resolve().parents[2] / "lib" / "sos" / "sos_models.dart").read_text(encoding="utf-8")
        listed = re.search(r"rescueStatuses = \[(.*?)\];", dart, re.S).group(1)
        self.assertEqual(set(re.findall(r"'([A-Z_]+)'", listed)), set(schema.STATUSES))
        closed = re.search(r"closedStatuses = \[(.*?)\];", dart, re.S).group(1)
        self.assertEqual(set(re.findall(r"'([A-Z_]+)'", closed)), set(schema.CHAT_CLOSED_STATUSES))
        for st in schema.STATUSES:
            self.assertIn(f"case '{st}':", dart)

    def test_dashboard_knows_every_reply_state(self):
        for st in schema.MESH_REPLY_STATES:
            self.assertIn(f"  {st}: ", MODEL)

    def test_no_inner_html_anywhere_in_the_dashboard(self):
        js_dir = Path(__file__).resolve().parents[2] / "dashboard_web" / "js"
        for f in js_dir.glob("*.js"):
            text = f.read_text(encoding="utf-8")
            self.assertNotIn(".innerHTML", text, f.name)
            self.assertNotIn("insertAdjacentHTML(", text, f.name)


if __name__ == "__main__":
    unittest.main()
