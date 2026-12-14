"""Firebase Admin SDK initialisation for the ResQNet Rescue Centre.

SERVER SIDE ONLY. The service account key grants full access to the Firebase
project and bypasses Firestore security rules. It must never be copied into
the Flutter app (lib/) or the web dashboard.

Credential location (first match wins):
  0. RESQNET_FIREBASE_AUTH=adc -> Application Default Credentials (Cloud Run:
     the service's own identity, NO key file). Needs RESQNET_FIREBASE_PROJECT_ID
     (or GOOGLE_CLOUD_PROJECT).
  0b. RESQNET_FIREBASE_CREDENTIALS_JSON -> the key itself in a SECRET environment variable
     (raw JSON or base64 of it). For hosts without secret files; never logged.
  1. Environment variable RESQNET_FIREBASE_CREDENTIALS (absolute path; e.g. a Render
     secret file /etc/secrets/firebase-admin.json)
  2. %USERPROFILE%\resqnet-secrets\resqnet-admin-new.json - kept OUTSIDE the project,
     so it can never be committed, copied into a backup or served by accident
  3. backend/serviceAccountKey.json (legacy in-project location; a warning is logged)

Usage:
    from rescue_centre.firebase_admin_init import get_firestore
    db = get_firestore()
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

import firebase_admin
from firebase_admin import credentials, firestore

log = logging.getLogger("resqnet.firebase")

APP_NAME = "resqnet-rescue-centre"
CREDENTIALS_ENV_VAR = "RESQNET_FIREBASE_CREDENTIALS"
CREDENTIALS_JSON_ENV_VAR = "RESQNET_FIREBASE_CREDENTIALS_JSON"
AUTH_MODE_ENV_VAR = "RESQNET_FIREBASE_AUTH"          # "adc" = Application Default Credentials
PROJECT_ENV_VARS = ("RESQNET_FIREBASE_PROJECT_ID", "GOOGLE_CLOUD_PROJECT")
DEFAULT_CREDENTIALS_PATH = Path(__file__).resolve().parent.parent / "serviceAccountKey.json"   # legacy
EXTERNAL_CREDENTIALS_PATH = Path.home() / "resqnet-secrets" / "resqnet-admin-new.json"

_REQUIRED_FIELDS = ("type", "project_id", "private_key", "client_email", "token_uri")

_lock = threading.Lock()
_app: firebase_admin.App | None = None


class FirebaseConfigError(RuntimeError):
    """Raised when the service account file is missing or invalid.

    Messages never contain any part of the key file's contents.
    """


def uses_adc() -> bool:
    return os.environ.get(AUTH_MODE_ENV_VAR, "").strip().lower() == "adc"


def adc_project_id() -> str:
    for name in PROJECT_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    raise FirebaseConfigError(
        f"{AUTH_MODE_ENV_VAR}=adc needs the Firebase project ID in RESQNET_FIREBASE_PROJECT_ID.")


def credentials_path() -> Path:
    override = os.environ.get(CREDENTIALS_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if EXTERNAL_CREDENTIALS_PATH.is_file():
        return EXTERNAL_CREDENTIALS_PATH
    return DEFAULT_CREDENTIALS_PATH


def _validate(data, label: str) -> dict:
    if not isinstance(data, dict):
        raise FirebaseConfigError(f"{label} is not a JSON object.")
    missing = [k for k in _REQUIRED_FIELDS if not data.get(k)]
    if missing:
        raise FirebaseConfigError(f"{label} is missing fields: {', '.join(missing)}")
    if data["type"] != "service_account":
        raise FirebaseConfigError(f"{label} is not a service account key.")
    return data


def credentials_from_env() -> dict | None:
    """The key from RESQNET_FIREBASE_CREDENTIALS_JSON (raw JSON or base64), or None if unset.
    Error messages never contain any part of the value."""
    raw = os.environ.get(CREDENTIALS_JSON_ENV_VAR, "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):
            import base64
            raw = base64.b64decode(raw, validate=True).decode("utf-8")
        data = json.loads(raw)
    except Exception as e:  # noqa: BLE001 - never echo the secret
        raise FirebaseConfigError(
            f"{CREDENTIALS_JSON_ENV_VAR} is not valid JSON or base64 JSON ({type(e).__name__})."
        ) from None
    return _validate(data, CREDENTIALS_JSON_ENV_VAR)


def _load_and_validate(path: Path) -> dict:
    if not path.is_file():
        raise FirebaseConfigError(
            f"Firebase service account file not found at: {path}\n"
            f"Place it at {EXTERNAL_CREDENTIALS_PATH} (outside the project) or set {CREDENTIALS_ENV_VAR}."
        )
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        # Do not include the exception text: a JSON error can echo file content.
        raise FirebaseConfigError(
            f"Could not read {path.name} as JSON ({type(e).__name__})."
        ) from None

    if not isinstance(data, dict):
        raise FirebaseConfigError(f"{path.name} is not a JSON object.")

    missing = [k for k in _REQUIRED_FIELDS if not data.get(k)]
    if missing:
        raise FirebaseConfigError(f"{path.name} is missing fields: {', '.join(missing)}")
    if data["type"] != "service_account":
        raise FirebaseConfigError(f"{path.name} is not a service account key.")
    return data


def init_firebase() -> firebase_admin.App:
    """Initialise the Admin SDK once (thread safe) and return the app."""
    global _app
    if _app is not None:
        return _app
    with _lock:
        if _app is not None:
            return _app
        if uses_adc():
            # Cloud Run / GCE: the runtime service account, tokens from the metadata
            # server. No key file exists anywhere in the container.
            project = adc_project_id()
            _app = firebase_admin.initialize_app(
                credentials.ApplicationDefault(), {"projectId": project}, name=APP_NAME
            )
            log.info("Firebase Admin initialised for project %s (Application Default Credentials)", project)
            return _app
        env_info = credentials_from_env()
        if env_info is not None:
            _app = firebase_admin.initialize_app(
                credentials.Certificate(env_info), {"projectId": env_info["project_id"]}, name=APP_NAME
            )
            log.info("Firebase Admin initialised for project %s (key from %s)",
                     env_info["project_id"], CREDENTIALS_JSON_ENV_VAR)
            return _app
        path = credentials_path()
        if path == DEFAULT_CREDENTIALS_PATH:
            log.warning("Using the key file inside the project (%s). Move it to %s.",
                        path.name, EXTERNAL_CREDENTIALS_PATH)
        info = _load_and_validate(path)
        cred = credentials.Certificate(info)
        _app = firebase_admin.initialize_app(
            cred, {"projectId": info["project_id"]}, name=APP_NAME
        )
        log.info("Firebase Admin initialised for project %s", info["project_id"])
        return _app


def get_app() -> firebase_admin.App:
    return init_firebase()


def project_id() -> str:
    return get_app().project_id


def get_firestore():
    """Firestore client bound to the Rescue Centre app."""
    return firestore.client(app=get_app())
