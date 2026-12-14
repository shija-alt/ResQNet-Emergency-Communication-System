"""Firestore over REST, signed in with the Firebase Admin service account.

Reuses the tested REST client of the bridge / mesh sender (StaffFirestore):
same retries, same error classes, same create-only and optimistic-lock writes.
Admin credentials bypass firestore.rules, so this runs ONLY on trusted
servers (the Rescue Centre laptop, the cloud API) - never in the app or browser.

Credentials: backend/rescue_centre/firebase_admin_init.py
(RESQNET_FIREBASE_CREDENTIALS, else %USERPROFILE%\resqnet-secrets\resqnet-admin-new.json).

Local testing: with FIRESTORE_EMULATOR_HOST set, the client talks to the
emulator as "owner" (admin) and never reaches a real project.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import timezone

from ..bridge.errors import AuthConfigError, TransientError
from ..bridge.firestore_rest import encode_fields
from ..mesh_sender.rest import StaffFirestore

log = logging.getLogger("resqnet.cloud")

SERVER_UID = "rescue-centre-server"


class AdminTokenAuth:
    """OAuth access token of the service account (the same object the Admin SDK uses)."""

    uid = SERVER_UID

    def __init__(self, credential, *, clock=time.time):
        self._cred = credential
        self._clock = clock
        self._token: str | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def __repr__(self) -> str:      # never show the token
        return "AdminTokenAuth(<service account>)"

    def token(self) -> str:
        with self._lock:
            if self._token and self._clock() < self._expires - 120:
                return self._token
            try:
                info = self._cred.get_access_token()
            except Exception as e:  # noqa: BLE001 - classify for the retry logic
                name = type(e).__name__
                if name in ("TransportError", "ConnectionError", "Timeout") or isinstance(e, OSError):
                    raise TransientError(f"Google sign-in not reachable ({name})") from None
                raise AuthConfigError(f"service account rejected ({name}); check the key file or the "
                                      "Cloud Run service identity") from None
            self._token = info.access_token
            exp = getattr(info, "expiry", None)          # google-auth: naive UTC datetime
            if exp is not None and exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            self._expires = exp.timestamp() if exp is not None else self._clock() + 3000
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token, self._expires = None, 0.0


class EmulatorOwner:
    """The Firestore emulator treats the token 'owner' as admin."""

    uid = SERVER_UID

    def token(self) -> str:
        return "owner"

    def invalidate(self) -> None:
        pass


class AdminFirestore(StaffFirestore):
    """StaffFirestore + one write the admin server needs."""

    def merge_write(self, path: str, data: dict) -> dict:
        """Create the document or change only these top-level fields (keeps the others)."""
        return {"update": {"name": self.doc_name(path), "fields": encode_fields(data)},
                "updateMask": {"fieldPaths": list(data)}}


def emulator_host() -> str | None:
    return os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip() or None


def make_client(*, timeout: float = 15.0) -> AdminFirestore:
    """Firestore client for this server. Raises FirebaseConfigError if no key."""
    host = emulator_host()
    if host:
        project = os.environ.get("RESQNET_FIREBASE_PROJECT_ID", "demo-resqnet")
        log.info("Using the Firestore EMULATOR at %s (project %s)", host, project)
        return AdminFirestore(project, EmulatorOwner(), base_url=f"http://{host}/v1",
                              timeout=timeout, use_proxy=False)
    from ..firebase_admin_init import init_firebase
    app = init_firebase()
    return AdminFirestore(app.project_id, AdminTokenAuth(app.credential), timeout=timeout)
