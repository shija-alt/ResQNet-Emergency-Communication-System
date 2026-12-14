"""Phase 2 bridge: Firestore REST client and bridge-account sign-in.

Run:  cd backend  &&  python -m unittest discover -s tests -t . -v
"""

import logging
import unittest
from datetime import datetime, timezone

from rescue_centre.bridge import firestore_rest as fr
from rescue_centre.bridge.auth import FirebaseAuth
from rescue_centre.bridge.errors import (AlreadyExists, AuthConfigError, FirestoreTransient,
                                         InvalidRequest, NotFound, PermissionDenied,
                                         PreconditionFailed, TransientError, Unauthenticated)

from tests.bridge_fakes.fake_firebase import API_KEY
from tests.bridge_fakes.helpers import FakeClock, FirebaseTest


class EncodingTests(unittest.TestCase):
    def test_round_trip(self):
        data = {"n": None, "b": True, "i": 3141592653, "f": 12.5, "s": "ä #A1B2C3D4",
                "t": datetime(2026, 12, 2, 6, 1, 2, 345678, tzinfo=timezone.utc),
                "m": {"x": [1, "y", {"z": False}]}, "e": []}
        self.assertEqual(fr.decode_fields(fr.encode_fields(data)), data)

    def test_int_is_not_bool(self):
        self.assertEqual(fr.encode_value(True), {"booleanValue": True})
        self.assertEqual(fr.encode_value(1), {"integerValue": "1"})

    def test_naive_datetime_refused(self):
        with self.assertRaises(ValueError):
            fr.encode_value(datetime(2026, 1, 1))

    def test_nanosecond_timestamps_parse(self):
        self.assertEqual(fr.parse_timestamp("2026-12-02T06:01:02.123456789Z").microsecond, 123456)
        self.assertEqual(fr.parse_timestamp("2026-12-02T11:31:02+05:30").hour, 6)

    def test_unsafe_paths_refused(self):
        c = fr.FirestoreClient("demo-resqnet", auth=None)
        for bad in ("sos_requests", "a/b/c", "a/../b", "sos_requests/A B", "x/"):
            with self.assertRaises(ValueError):
                c.doc_name(bad)

    def test_error_mapping(self):
        cases = [(409, "ALREADY_EXISTS", AlreadyExists), (404, "NOT_FOUND", NotFound),
                 (400, "FAILED_PRECONDITION", PreconditionFailed),
                 (409, "ABORTED", PreconditionFailed),
                 (403, "PERMISSION_DENIED", PermissionDenied),
                 (401, "UNAUTHENTICATED", Unauthenticated),
                 (400, "INVALID_ARGUMENT", InvalidRequest),
                 (503, "UNAVAILABLE", FirestoreTransient), (500, "", FirestoreTransient),
                 (429, "RESOURCE_EXHAUSTED", FirestoreTransient),
                 (504, "DEADLINE_EXCEEDED", FirestoreTransient)]
        for code, status, exc in cases:
            with self.assertRaises(exc, msg=(code, status)):
                fr.raise_for_error(code, {"error": {"status": status, "message": "m"}}, "")
        self.assertTrue(issubclass(FirestoreTransient, TransientError))


class AuthTests(FirebaseTest):
    def test_sign_in_and_reuse_token(self):
        t1 = self.auth.token()
        t2 = self.auth.token()
        self.assertEqual(t1, t2)
        self.assertEqual(self.auth.uid, self.uid)
        self.assertEqual(self.fb.sign_ins, 1)

    def test_refresh_before_expiry(self):
        clock = FakeClock()
        auth = FirebaseAuth(API_KEY, "bridge@test.local", "pw-123456",
                            identity_url=self.fb.identity_url(), token_url=self.fb.token_url(),
                            use_proxy=False, clock=clock)
        t1 = auth.token()
        clock.advance(3600 - 200)          # inside the 5-minute refresh margin
        t2 = auth.token()
        self.assertNotEqual(t1, t2)
        self.assertEqual((self.fb.sign_ins, self.fb.refreshes), (1, 1))

    def test_expired_token_rejected_by_server_is_refreshed_once(self):
        self.fs.get("sos_requests/A1B2C3D4")
        self.fb.expire_all_tokens()
        self.assertIsNone(self.fs.get("sos_requests/A1B2C3D4"))  # works after re-auth

    def test_wrong_password_is_config_error_and_backs_off(self):
        auth = self.make_auth(password="wrong")
        with self.assertRaises(AuthConfigError):
            auth.token()
        with self.assertRaises(AuthConfigError):
            auth.token()                    # blocked: no hammering (account lockout)
        self.assertEqual(self.fb.sign_ins, 0)

    def test_disabled_account(self):
        self.fb.users["bridge@test.local"]["disabled"] = True
        with self.assertRaises(AuthConfigError):
            self.make_auth().token()

    def test_bad_api_key(self):
        auth = FirebaseAuth("wrong-key", "bridge@test.local", "pw-123456",
                            identity_url=self.fb.identity_url(), token_url=self.fb.token_url(),
                            use_proxy=False)
        with self.assertRaises(AuthConfigError):
            auth.token()

    def test_no_internet_is_transient(self):
        self.fb.stop()
        with self.assertRaises(TransientError):
            self.make_auth().token()

    def test_password_and_tokens_never_logged(self):
        with self.assertLogs("resqnet", logging.DEBUG) as cm:
            tok = self.auth.token()
            logging.getLogger("resqnet.test").debug("marker")
        joined = "\n".join(cm.output)
        self.assertNotIn("pw-123456", joined)
        self.assertNotIn(tok, joined)
        self.assertNotIn("pw-123456", repr(self.auth))

    def test_inactive_bridge_cannot_write(self):
        self.fb.seed(f"bridges/{self.uid}", {"active": False})
        with self.assertRaises(PermissionDenied):
            self.fs.commit([self.fs.set_write("nodes/node4", {"nodeId": "node4"})])


if __name__ == "__main__":
    unittest.main()
