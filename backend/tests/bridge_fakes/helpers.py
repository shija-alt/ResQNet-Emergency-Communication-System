"""Shared helpers for the bridge tests."""

from __future__ import annotations

import logging
import shutil
import tempfile
import unittest
from pathlib import Path

from rescue_centre.bridge import queue_store as qs
from rescue_centre.bridge.auth import FirebaseAuth
from rescue_centre.bridge.firestore_rest import FirestoreClient
from rescue_centre.bridge.ingest import Ingestor
from rescue_centre.bridge.sync import Syncer

from .fake_firebase import API_KEY, FakeFirebase

# Keep test output clean (warnings are still captured by assertLogs).
logging.getLogger("resqnet").addHandler(logging.NullHandler())

T0 = 1_796_000_000.0          # a fixed "now" (2026-12-01 UTC)
SESSION_A = 3141592653
SESSION_B = 2718281828
SOS_GPS = "MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%"
SOS_NOGPS = "FIRE SOS #C0FFEE42 @NOGPS T1764590000 B42%"
SOS_DEMO = "ACCIDENT DEMO #0BADF00D @NOGPS T1764590000 B5%T"


class FakeClock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def alert(session, msg_id, message, *, ptype=1, user="USER_01", ago=0, received_ms=50_000):
    return {"sessionId": session, "id": msg_id, "messageId": msg_id, "user": user,
            "message": message, "type": ptype, "receivedAt": received_ms, "seconds_ago": ago}


def response(alerts=(), sessions=()):
    return {"alerts": list(alerts), "sessions": list(sessions)}


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="resqnet_bridge_test_"))
        self.db_path = self.tmp / "queue.db"
        self.clock = FakeClock()
        self._stores = []

    def tearDown(self):
        for s in self._stores:
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open_store(self) -> qs.QueueStore:
        s = qs.QueueStore(self.db_path, clock=self.clock)
        self._stores.append(s)
        return s


class FirebaseTest(TempDirTest):
    """Store + ingestor + syncer wired to a FakeFirebase over real HTTP."""

    def setUp(self):
        super().setUp()
        self.fb = FakeFirebase().start()
        self.uid = self.fb.add_bridge_user()
        self.store = self.open_store()
        self.ingestor = Ingestor(self.store)
        self.auth = self.make_auth()
        self.fs = FirestoreClient(self.fb.project, self.auth, base_url=self.fb.firestore_url(),
                                  timeout=2.0, use_proxy=False)
        self.syncer = Syncer(self.store, self.fs, clock=self.clock)

    def tearDown(self):
        self.fb.stop()
        super().tearDown()

    def make_auth(self, password="pw-123456", email="bridge@test.local"):
        # Token expiry uses real time (the fake server checks real time too).
        return FirebaseAuth(API_KEY, email, password, identity_url=self.fb.identity_url(),
                            token_url=self.fb.token_url(), timeout=2.0, use_proxy=False)

    def ingest(self, *alerts, sessions=()):
        return self.ingestor.ingest(response(alerts, sessions), self.clock())

    def sync_all(self, rounds: int = 5) -> dict:
        """Run the syncer until nothing more is due (advancing past backoffs)."""
        total = {"synced": 0, "waiting": 0, "retry": 0, "rejected": 0, "dead": 0}
        for _ in range(rounds):
            stats = self.syncer.run_once()
            for k in total:
                total[k] += stats[k]
            if not any(stats.values()):
                break
        return total

    def statuses(self) -> dict:
        c = self.store.counts()
        return {k: v for k, v in c.items() if v}
