"""Cloud API hardening that needs no Firestore: validation, sizes, rate limits, docs, ADC.

LOCAL tests (no emulator, no network). Claim checks and the Firestore-backed limiter
run against the emulator in tests/test_cloud_emulator.py.
"""

import os
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import cloud_api
from cloud_api import ProfileIn, SosIn, MessageIn, create_cloud_app
from rescue_centre.cloud.ratelimit import FirestoreLimiter, MemoryLimiter, RateLimited, hash_key

SOS = "A1B2C3D4"
TEXT = f"MEDICAL SOS #{SOS} @12.97160,77.59456 T1764590000 B15%T"


def body(**extra):
    return {"sosId": SOS, "meshUserId": "USER_01", "category": "MEDICAL", "meshMessage": TEXT,
            "latitude": 12.9716, "longitude": 77.59456, "deviceCreatedAt": 1764590000, **extra}


class NoFirestore:
    """Any database call fails the test: these checks must happen before Firestore."""

    def __getattr__(self, name):
        raise AssertionError(f"Firestore was used ({name})")


def app(env=None):
    with mock.patch.dict(os.environ, env or {}):
        return TestClient(create_cloud_app(NoFirestore(), verify=lambda token: token))


def auth(uid="phoneA", **headers):
    return {"Authorization": f"Bearer {uid}", **headers}


class Validation(unittest.TestCase):
    def test_sos_text_must_carry_the_same_sos_id(self):
        SosIn(**body())
        for bad in ({"meshMessage": TEXT.replace(SOS, "FFFFFFFF")},     # another SOS ID
                    {"meshMessage": None}, {"meshMessage": ""},          # missing proof
                    {"category": "FIRE"},                                # text says MEDICAL
                    {"simulated": True},                                 # text says SOS, not DEMO
                    {"meshMessage": TEXT + "x" * 20},                    # longer than the mesh field
                    {"message": "hi\x00there"}):                         # control characters
            with self.assertRaises(ValueError, msg=bad):
                SosIn(**body(**bad))
        nogps = f"MEDICAL SOS #{SOS} @NOGPS T1764590000"
        SosIn(**body(meshMessage=nogps, latitude=None, longitude=None))

    def test_gps(self):
        for bad in ({"latitude": 91.0}, {"longitude": -181.0}, {"latitude": 0.0, "longitude": 0.0},
                    {"latitude": None}):
            with self.assertRaises(ValueError, msg=bad):
                SosIn(**body(**bad))

    def test_profile_phone_and_contact(self):
        ProfileIn(name="Asha", phone="+91 98765 43210", emergencyContact="Ravi +91 9876543210")
        ProfileIn()                                                       # everything optional
        for bad in ({"phone": "call me"}, {"phone": "12"}, {"phone": "+" + "1" * 25},
                    {"emergencyContact": "a\x07b"}, {"name": "x" * 61}):
            with self.assertRaises(ValueError, msg=bad):
                ProfileIn(**bad)

    def test_chat_text_uses_the_mesh_byte_limit(self):
        MessageIn(alertId=SOS, tag="AB12", message="x" * 56)
        for bad in ("x" * 57, "é" * 29, "   ", "a\x1bb"):                 # 58 bytes / blank / ESC
            with self.assertRaises(ValueError, msg=bad):
                MessageIn(alertId=SOS, tag="AB12", message=bad)

    def test_api_refuses_bad_input_before_touching_firestore(self):
        c = app()
        self.assertEqual(c.post("/api/sos", json=body(meshMessage=None), headers=auth()).status_code, 422)
        self.assertEqual(c.post("/api/sos", json=body()).status_code, 401)            # no token
        self.assertEqual(c.put("/api/users/me", json={"phone": "abc"}, headers=auth()).status_code, 422)


class Surface(unittest.TestCase):
    def test_no_api_docs_or_schema(self):
        c = app()
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(c.get(path).status_code, 404, path)
        h = c.get("/health")
        self.assertEqual(h.json(), {"status": "ok", "service": "resqnet-cloud-api"})
        self.assertEqual(h.headers["cache-control"], "no-store")

    def test_large_bodies_are_refused(self):
        c = app()
        big = body(message="x" * 200)
        big["padding"] = "y" * 20000
        self.assertEqual(c.post("/api/sos", json=big, headers=auth()).status_code, 413)

        def chunks():                                       # no Content-Length (chunked upload)
            yield b'{"sosId": "' + b"A" * 9000
            yield b"B" * 9000 + b'"}'
        r = c.post("/api/sos", content=chunks(), headers=auth(**{"Content-Type": "application/json"}))
        self.assertEqual(r.status_code, 413)

        def small():                                        # a small chunked body still arrives intact
            yield b'{"name": "Asha", '
            yield b'"phone": "not a phone"}'
        r = c.put("/api/users/me", content=small(), headers=auth(**{"Content-Type": "application/json"}))
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"][0]["loc"], ["body", "phone"])

    def test_no_cors_unless_configured(self):
        r = app().options("/api/sos", headers={"Origin": "https://evil.example",
                                               "Access-Control-Request-Method": "POST"})
        self.assertNotIn("access-control-allow-origin", r.headers)


class Limits(unittest.TestCase):
    def test_per_user_limit_answers_429_with_retry_after(self):
        c = app({"RESQNET_RL_READ_PER_USER": "3"})
        codes = [c.get("/api/sos/nothex00", headers=auth()).status_code for _ in range(4)]
        self.assertEqual(codes, [404, 404, 404, 429])
        r = c.get("/api/sos/nothex00", headers=auth())
        self.assertEqual(r.status_code, 429)
        self.assertGreater(int(r.headers["retry-after"]), 0)
        self.assertEqual(c.get("/api/sos/nothex00", headers=auth("phoneB")).status_code, 404)   # other user ok

    def test_per_ip_limit_stops_many_anonymous_accounts(self):
        c = app({"RESQNET_RL_READ_PER_IP": "3"})
        codes = [c.get("/api/sos/nothex00", headers=auth(f"anon{i}")).status_code for i in range(4)]
        self.assertEqual(codes, [404, 404, 404, 429])

    def test_client_ip_behind_cloud_run(self):
        req = mock.Mock(headers={"x-forwarded-for": "6.6.6.6, 203.0.113.9"}, client=mock.Mock(host="10.0.0.1"))
        with mock.patch.dict(os.environ, {"RESQNET_TRUSTED_PROXY_HOPS": "1"}):
            self.assertEqual(cloud_api.client_ip(req), "203.0.113.9")      # forged first entry ignored
        with mock.patch.dict(os.environ, {"RESQNET_TRUSTED_PROXY_HOPS": "0"}):
            self.assertEqual(cloud_api.client_ip(req), "10.0.0.1")         # header not trusted locally

    def test_memory_limiter_window_and_memory_guard(self):
        t = [0.0]
        m = MemoryLimiter(2, 60, clock=lambda: t[0])
        m.check("a"), m.check("a")
        with self.assertRaises(RateLimited):
            m.check("a")
        t[0] = 61
        m.check("a")                                         # window moved on
        with mock.patch("rescue_centre.cloud.ratelimit.MAX_KEYS", 10):
            for i in range(50):
                m.check(f"k{i}")
            self.assertLessEqual(len(m.hits), 12)

    def test_firestore_limiter_fails_open_when_firestore_is_down(self):
        from rescue_centre.bridge.errors import TransientError

        class Down:
            def get(self, path):
                raise TransientError("offline")
        FirestoreLimiter(lambda: Down(), "sos_uid", 1, 600).check("u")     # no exception: SOS not blocked

    def test_keys_are_hashed(self):
        self.assertNotIn("203.0.113.9", hash_key("203.0.113.9"))
        self.assertEqual(len(hash_key("x")), 40)


class Credentials(unittest.TestCase):
    def test_adc_mode_never_reads_a_key_file(self):
        from rescue_centre import firebase_admin_init as fa
        with mock.patch.dict(os.environ, {"RESQNET_FIREBASE_AUTH": "adc", "RESQNET_FIREBASE_PROJECT_ID": "demo-x",
                                          "RESQNET_FIREBASE_CREDENTIALS": "/nonexistent/key.json"}), \
                mock.patch.object(fa, "_app", None), \
                mock.patch.object(fa, "_load_and_validate", side_effect=AssertionError("key file read")), \
                mock.patch.object(fa.credentials, "ApplicationDefault", return_value="ADC") as adc, \
                mock.patch.object(fa.firebase_admin, "initialize_app", return_value="APP") as init:
            self.assertEqual(fa.init_firebase(), "APP")
            adc.assert_called_once()
            init.assert_called_once_with("ADC", {"projectId": "demo-x"}, name=fa.APP_NAME)

    def test_key_lookup_order_env_then_external_then_legacy(self):
        import tempfile
        from pathlib import Path

        from rescue_centre import firebase_admin_init as fa
        with tempfile.TemporaryDirectory() as d:
            external, legacy, other = Path(d, "ext.json"), Path(d, "legacy.json"), Path(d, "env.json")
            env = {k: v for k, v in os.environ.items() if k != fa.CREDENTIALS_ENV_VAR}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(fa, "EXTERNAL_CREDENTIALS_PATH", external), \
                    mock.patch.object(fa, "DEFAULT_CREDENTIALS_PATH", legacy):
                self.assertEqual(fa.credentials_path(), legacy)          # nothing outside yet
                external.write_text("{}")
                self.assertEqual(fa.credentials_path(), external)        # external key preferred
                with mock.patch.dict(os.environ, {fa.CREDENTIALS_ENV_VAR: str(other)}):
                    self.assertEqual(fa.credentials_path(), other.resolve())   # env var still wins

    def test_legacy_in_project_key_logs_a_warning(self):
        import tempfile
        from pathlib import Path

        from rescue_centre import firebase_admin_init as fa
        with tempfile.TemporaryDirectory() as d:
            env = {k: v for k, v in os.environ.items() if k not in (fa.CREDENTIALS_ENV_VAR, fa.AUTH_MODE_ENV_VAR)}
            legacy = Path(d, "serviceAccountKey.json")
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fa, "_app", None), \
                    mock.patch.object(fa, "EXTERNAL_CREDENTIALS_PATH", Path(d, "missing.json")), \
                    mock.patch.object(fa, "DEFAULT_CREDENTIALS_PATH", legacy), \
                    self.assertLogs("resqnet.firebase", "WARNING") as logs:
                with self.assertRaises(fa.FirebaseConfigError) as err:     # file absent -> clear error
                    fa.init_firebase()
            self.assertIn("inside the project", logs.output[0])
            self.assertIn("outside the project", str(err.exception))

    def test_adc_mode_needs_the_project_id(self):
        from rescue_centre import firebase_admin_init as fa
        env = {k: v for k, v in os.environ.items() if k not in ("RESQNET_FIREBASE_PROJECT_ID", "GOOGLE_CLOUD_PROJECT")}
        env["RESQNET_FIREBASE_AUTH"] = "adc"
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fa, "_app", None):
            with self.assertRaises(fa.FirebaseConfigError):
                fa.init_firebase()


if __name__ == "__main__":
    unittest.main()
