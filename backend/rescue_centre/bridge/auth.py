"""Firebase Auth for the bridge account (e-mail/password, REST API).

The ID token lasts about one hour. It is refreshed automatically a few
minutes before it expires, and again whenever Firestore answers 401.
The password and tokens are never written to the log.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.parse

from . import httpclient
from .errors import AuthConfigError, TransientError

log = logging.getLogger("resqnet.bridge.auth")

IDENTITY_URL = "https://identitytoolkit.googleapis.com/v1"
TOKEN_URL = "https://securetoken.googleapis.com/v1"

# Answers that mean "this will not start working by itself" (fix the config).
_CONFIG_ERRORS = ("EMAIL_NOT_FOUND", "INVALID_PASSWORD", "INVALID_LOGIN_CREDENTIALS",
                  "USER_DISABLED", "INVALID_EMAIL", "API key not valid", "API_KEY",
                  "OPERATION_NOT_ALLOWED", "PROJECT_NOT_FOUND", "CONFIGURATION_NOT_FOUND",
                  "PASSWORD_LOGIN_DISABLED")


class FirebaseAuth:
    def __init__(self, api_key: str, email: str, password: str, *,
                 identity_url: str = IDENTITY_URL, token_url: str = TOKEN_URL,
                 timeout: float = 15.0, use_proxy: bool = True, clock=time.time,
                 refresh_margin: float = 300.0, config_error_backoff: float = 60.0):
        self.api_key = api_key
        self.email = email
        self._password = password
        self.identity_url = identity_url.rstrip("/")
        self.token_url = token_url.rstrip("/")
        self.timeout = timeout
        self.use_proxy = use_proxy
        self.clock = clock
        self.refresh_margin = refresh_margin
        self.config_error_backoff = config_error_backoff

        self._lock = threading.Lock()
        self._id_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at = 0.0
        self.uid: str | None = None
        self._blocked_until = 0.0
        self._last_config_error: str | None = None

    def __repr__(self) -> str:  # never show secrets
        return f"FirebaseAuth(email={self.email!r}, uid={self.uid!r})"

    # ------------------------------------------------------------------ public

    def token(self) -> str:
        with self._lock:
            now = self.clock()
            if self._id_token and now < self._expires_at - self.refresh_margin:
                return self._id_token
            if now < self._blocked_until:
                raise AuthConfigError(self._last_config_error or "bridge sign-in failed")
            if self._refresh_token:
                try:
                    self._refresh()
                    return self._id_token  # type: ignore[return-value]
                except AuthConfigError:
                    self._refresh_token = None  # fall through to a fresh sign-in
            self._sign_in()
            return self._id_token  # type: ignore[return-value]

    def invalidate(self) -> None:
        with self._lock:
            self._id_token = None
            self._expires_at = 0.0

    # ------------------------------------------------------------------ internals

    def _key(self) -> str:
        return urllib.parse.quote(self.api_key or "", safe="")

    def _fail_config(self, message: str):
        self._last_config_error = message
        self._blocked_until = self.clock() + self.config_error_backoff
        log.error("Bridge account cannot sign in: %s", message)
        raise AuthConfigError(message)

    @staticmethod
    def _error_message(resp) -> str:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                return str(err.get("message", ""))[:200]
            if isinstance(err, str):
                return err[:200]
        return f"HTTP {resp.status}"

    def _handle_error(self, resp) -> None:
        msg = self._error_message(resp)
        if resp.status >= 500 or resp.status == 429 or "TOO_MANY_ATTEMPTS" in msg:
            raise TransientError(f"Firebase Auth temporarily unavailable: {msg}")
        if any(token in msg for token in _CONFIG_ERRORS) or resp.status in (400, 401, 403):
            self._fail_config(msg)
        raise TransientError(f"Firebase Auth error: {msg}")

    def _sign_in(self) -> None:
        if not (self.api_key and self.email and self._password):
            self._fail_config("RESQNET_FIREBASE_API_KEY / RESQNET_BRIDGE_EMAIL / "
                              "RESQNET_BRIDGE_PASSWORD are not all set")
        resp = httpclient.request(
            "POST", f"{self.identity_url}/accounts:signInWithPassword?key={self._key()}",
            json_body={"email": self.email, "password": self._password,
                       "returnSecureToken": True},
            timeout=self.timeout, use_proxy=self.use_proxy)
        if resp.status != 200:
            self._handle_error(resp)
        data = resp.json() or {}
        if not data.get("idToken"):
            raise TransientError("Firebase Auth returned no token")
        self._store(data["idToken"], data.get("refreshToken"), data.get("expiresIn"),
                    data.get("localId"))
        log.info("Bridge signed in to Firebase as %s (uid %s)", self.email, self.uid)

    def _refresh(self) -> None:
        resp = httpclient.request(
            "POST", f"{self.token_url}/token?key={self._key()}",
            form={"grant_type": "refresh_token", "refresh_token": self._refresh_token or ""},
            timeout=self.timeout, use_proxy=self.use_proxy)
        if resp.status != 200:
            msg = self._error_message(resp)
            if resp.status >= 500 or resp.status == 429:
                raise TransientError(f"Firebase token refresh unavailable: {msg}")
            raise AuthConfigError(msg)  # caller retries with a full sign-in
        data = resp.json() or {}
        if not data.get("id_token"):
            raise TransientError("token refresh returned no token")
        self._store(data["id_token"], data.get("refresh_token"), data.get("expires_in"),
                    data.get("user_id"))
        log.debug("Bridge token refreshed")

    def _store(self, id_token, refresh_token, expires_in, uid) -> None:
        try:
            lifetime = float(expires_in)
        except (TypeError, ValueError):
            lifetime = 3600.0
        self._id_token = id_token
        if refresh_token:
            self._refresh_token = refresh_token
        self._expires_at = self.clock() + lifetime
        if uid:
            self.uid = uid
        self._blocked_until = 0.0
        self._last_config_error = None
