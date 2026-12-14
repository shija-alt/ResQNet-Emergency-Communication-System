"""Phase 2 bridge: firestore.rules <-> bridge code consistency, CLI, safety.

Like Phase 1's RulesConsistencyTests: parse firestore.rules and compare the
bridge field lists with mapper.py, so the two cannot drift apart silently.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import contextlib
import io
import re
import unittest
from pathlib import Path

from rescue_centre.bridge import mapper
from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.__main__ import main as cli
from rescue_centre.bridge.config import ConfigError, load_config

from tests.bridge_fakes import fake_rules
from tests.bridge_fakes.helpers import TempDirTest

ROOT = Path(__file__).resolve().parents[2]
RULES = (ROOT / "firestore.rules").read_text(encoding="utf-8")
BRIDGE_PKG = ROOT / "backend" / "rescue_centre" / "bridge"


def list_after(anchor: str, text: str = RULES) -> set[str]:
    """The ['a', 'b'] list that follows `anchor` in the rules file."""
    i = text.index(anchor)
    body = text[i:text.index("]", i)]
    return set(re.findall(r"'([A-Za-z_]+)'", body))


def function_body(name: str) -> str:
    m = re.search(rf"function {name}\([^)]*\) \{{(.*?)\n    \s*\}}", RULES, re.DOTALL)
    return m.group(1)


class RulesMatchCode(unittest.TestCase):
    def test_mesh_keys(self):
        self.assertEqual(list_after("function meshKeys()"), set(mapper.MESH_KEYS))

    def test_create_keys_match_phase1_builder(self):
        from datetime import datetime, timezone
        doc = mapper.sos_request_doc("FIRE SOS #C0FFEE42 @NOGPS T1764590000", session_id=1,
                                     mesh_user="U", received_at=datetime.now(timezone.utc))
        rule_keys = list_after("d.keys().hasOnly(['sosId', 'ownerUid'",
                               function_body("bridgeCreateOk"))
        self.assertEqual(set(doc), rule_keys)
        self.assertEqual(rule_keys, fake_rules.CREATE_KEYS)

    def test_merge_keys(self):
        rule = list_after("changed.hasOnly(['mesh'", function_body("bridgeMergeOk"))
        self.assertEqual(rule, set(mapper.BRIDGE_MERGE_KEYS))
        self.assertEqual(rule, fake_rules.MERGE_KEYS)
        for forbidden in ("rescueStatus", "statusVersion", "ownerUid", "chat", "app"):
            self.assertNotIn(forbidden, rule)

    def test_message_keys(self):
        self.assertEqual(list_after("d.keys().hasOnly(['sosId', 'text', 'senderRole', 'senderUid', 'createdAt'"),
                         set(mapper.MESH_MESSAGE_KEYS))
        self.assertEqual(list_after(".hasOnly(['viaMesh'"), set(mapper.MESH_MESSAGE_MERGE_KEYS))

    def test_location_session_node_keys(self):
        self.assertEqual(list_after("['sosId', 'lat', 'lon'"), set(mapper.LOCATION_KEYS))
        self.assertEqual(list_after("hasOnly(['sessionId', 'sosId'"), set(mapper.MESH_SESSION_KEYS))
        self.assertEqual(list_after("['nodeId', 'role'"), set(mapper.NODE_KEYS))
        self.assertIn(f"nodeId == '{mapper.NODE4_DOC_ID}'", RULES)

    def test_bridge_never_gets_delete_or_status_rights(self):
        self.assertNotRegex(RULES, r"isBridge\(\)[^;]*delete")
        self.assertIn("match /bridges/{bridgeUid}", RULES)
        bridges_block = RULES[RULES.index("match /bridges/{bridgeUid}"):]
        self.assertIn("allow write: if false;", bridges_block[:300])

    def test_location_id_format_matches_rules(self):
        from rescue_centre.bridge.ingest import location_doc_id
        pattern = re.search(r"locationId\.matches\('([^']+)'\)", RULES).group(1)
        self.assertRegex(location_doc_id(4294967295, 1796000000.7, -33.5, 151.2), pattern)


class SafetyTests(unittest.TestCase):
    def test_bridge_does_not_use_admin_sdk_or_service_key(self):
        for f in BRIDGE_PKG.glob("*.py"):
            if f.name == "setup_bridge_account.py":
                continue  # one-time Admin setup tool, run manually with --confirm
            src = f.read_text(encoding="utf-8")
            self.assertNotIn("firebase_admin", src, f.name)
            self.assertNotIn("serviceAccountKey", src, f.name)

    def test_setup_tool_dry_run_changes_nothing(self):
        from rescue_centre.bridge import setup_bridge_account
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(setup_bridge_account.main(["--email", "b@x.local"]), 0)
        self.assertIn("Dry run only", out.getvalue())

    def test_secret_files_are_git_ignored(self):
        gi = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("backend/bridge.env", gi)
        self.assertIn("backend/bridge_data/", gi)


class ConfigAndCliTests(TempDirTest):
    def write_env(self, extra=""):
        env = self.tmp / "bridge.env"
        env.write_text("RESQNET_FIREBASE_PROJECT_ID=demo-resqnet\nRESQNET_FIREBASE_API_KEY=k\n"
                       "RESQNET_BRIDGE_EMAIL=b@x.local\nRESQNET_BRIDGE_PASSWORD='secret pw'\n"
                       f"RESQNET_BRIDGE_DB={self.db_path}\n{extra}", encoding="utf-8")
        return env

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli(["--env", str(self.write_env()), *args])
        return code, out.getvalue()

    def test_env_file_and_overrides(self):
        cfg = load_config(self.write_env(), environ={"RESQNET_POLL_INTERVAL": "3"})
        self.assertEqual((cfg.project_id, cfg.password, cfg.poll_interval),
                         ("demo-resqnet", "secret pw", 3.0))
        self.assertEqual(cfg.missing(), [])
        self.assertNotIn("secret pw", repr(cfg))
        self.assertNotIn("secret pw", str(cfg.describe()))

    def test_emulator_hosts(self):
        cfg = load_config(self.write_env(), environ={"FIRESTORE_EMULATOR_HOST": "127.0.0.1:8080"})
        self.assertEqual(cfg.firestore_base_url, "http://127.0.0.1:8080/v1")

    def test_bad_values(self):
        with self.assertRaises(ConfigError):
            load_config(self.write_env("RESQNET_POLL_INTERVAL=abc\n"), environ={})
        with self.assertRaises(ConfigError):
            load_config(self.write_env("RESQNET_POLL_INTERVAL=0.1\n"), environ={})

    def test_cli_status_list_requeue(self):
        s = self.open_store()
        s.enqueue(kind="sos", dedupe_key="pkt:1:1", session_id=1, mesh_message_id=1, sos_id=None,
                  mesh_user="U", raw_message="HELP", payload={}, received_at=1, status=qs.HELD,
                  last_error="held locally")
        s.enqueue(kind="sos", dedupe_key="pkt:2:2", session_id=2, mesh_message_id=2,
                  sos_id="A1B2C3D4", mesh_user="U", raw_message="x", payload={}, received_at=1)
        s.mark_dead(s.due()[0].id, "boom")
        code, out = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn('"HELD": 1', out)
        code, out = self.run_cli("list", "HELD")
        self.assertIn("'HELP'", out)
        code, out = self.run_cli("requeue")
        self.assertIn("1 item(s)", out)
        self.assertEqual(s.counts()[qs.PENDING], 1)
        self.assertEqual(s.counts()[qs.HELD], 1)         # held never requeued


if __name__ == "__main__":
    unittest.main()
