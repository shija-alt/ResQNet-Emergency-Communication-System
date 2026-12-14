"""Free hosting (Render) mode of the Rescue Centre server - LOCAL tests, no network, no Firebase.

Cloud mode (RESQNET_NODE4_URL=off), operator account from environment variables, Firebase key
from a secret environment variable, host allow-list with the /health exemption.
The full cloud path (Firestore emulator) is exercised in tests/test_cloud_emulator.py.
"""

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import live_server
from rescue_centre import firebase_admin_init as fa


def env_without(*names):
    return {k: v for k, v in os.environ.items() if k not in names}


class CloudMode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name, "live", "live_queue.db")       # folder does not exist yet (Render)

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, extra_env, host="resqnet-rescue-centre.onrender.com"):
        env = env_without("RESQNET_CLOUD_SYNC") | {"RESQNET_ALLOWED_HOSTS": "*.onrender.com"} | extra_env
        with mock.patch.dict(os.environ, env, clear=True):
            app = live_server.create_app(self.db, "off")
        return TestClient(app, base_url=f"https://{host}")

    def test_operator_from_env_can_log_in_and_password_is_hashed(self):
        env = {"RESQNET_ADMIN_USERNAME": "duty", "RESQNET_ADMIN_PASSWORD": "a-long-secret-pass"}
        with self.client(env) as c:
            r = c.post("/api/auth/login", json={"username": "duty", "password": "a-long-secret-pass"})
            self.assertEqual(r.status_code, 200, r.text)
            state = c.get("/api/live/state").json()
            self.assertEqual(state["mode"], "cloud")
            self.assertIsNone(state["node4"])                       # never claims a Node 4 connection
            self.assertEqual(c.post("/api/auth/login", json={"username": "duty", "password": "wrong"}).status_code, 401)
        raw = Path(self.db.parent, "users.db").read_bytes()
        self.assertNotIn(b"a-long-secret-pass", raw)                 # only the scrypt hash is stored
        with self.client(env) as c:                                  # restart: account not duplicated
            self.assertEqual(c.post("/api/auth/login",
                                    json={"username": "duty", "password": "a-long-secret-pass"}).status_code, 200)

    def test_no_operator_without_both_variables(self):
        with self.client({"RESQNET_ADMIN_USERNAME": "duty"}) as c:
            # no account was created -> the existing "no account yet" answer (409)
            self.assertEqual(c.post("/api/auth/login", json={"username": "duty", "password": "x"}).status_code, 409)

    def test_host_allow_list_and_public_health(self):
        with self.client({}) as c:
            self.assertEqual(c.get("/health").json()["status"], "ok")
            self.assertFalse(c.get("/health").json()["node4Reachable"])
        with self.client({}, host="evil.example") as c:
            self.assertEqual(c.get("/api/live/state").status_code, 400)   # wrong Host refused
            self.assertEqual(c.get("/").status_code, 400)
            self.assertEqual(c.get("/health").status_code, 200)      # platform probe still works

    def test_protected_routes_still_need_login(self):
        with self.client({}) as c:
            for method, path in (("GET", "/api/sos"), ("GET", "/api/history"), ("GET", "/api/messages"),
                                 ("PATCH", "/api/sos/A1B2C3D4/status"), ("POST", "/api/messages")):
                self.assertEqual(c.request(method, path, json={}).status_code, 401, path)


class KeyFromEnvironment(unittest.TestCase):
    KEY = {"type": "service_account", "project_id": "demo-x", "private_key": "-----not a real key-----",
           "client_email": "x@demo-x.iam.gserviceaccount.com", "token_uri": "https://oauth2.googleapis.com/token"}

    def run_init(self, value):
        env = env_without(fa.CREDENTIALS_ENV_VAR, fa.AUTH_MODE_ENV_VAR) | {fa.CREDENTIALS_JSON_ENV_VAR: value}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fa, "_app", None), \
                mock.patch.object(fa, "_load_and_validate", side_effect=AssertionError("file read")), \
                mock.patch.object(fa.credentials, "Certificate", return_value="CERT") as cert, \
                mock.patch.object(fa.firebase_admin, "initialize_app", return_value="APP") as init:
            self.assertEqual(fa.init_firebase(), "APP")
            cert.assert_called_once_with(self.KEY)
            init.assert_called_once_with("CERT", {"projectId": "demo-x"}, name=fa.APP_NAME)

    def test_raw_json_and_base64(self):
        self.run_init(json.dumps(self.KEY))
        self.run_init(base64.b64encode(json.dumps(self.KEY).encode()).decode())

    def test_bad_value_error_never_echoes_the_secret(self):
        secret = "SECRET-MATERIAL-123"
        env = env_without(fa.AUTH_MODE_ENV_VAR) | {fa.CREDENTIALS_JSON_ENV_VAR: "{" + secret}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fa, "_app", None):
            with self.assertRaises(fa.FirebaseConfigError) as err:
                fa.init_firebase()
        self.assertNotIn(secret, str(err.exception))
        env[fa.CREDENTIALS_JSON_ENV_VAR] = json.dumps({"type": "service_account"})
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fa, "_app", None):
            with self.assertRaises(fa.FirebaseConfigError):
                fa.init_firebase()


if __name__ == "__main__":
    unittest.main()
