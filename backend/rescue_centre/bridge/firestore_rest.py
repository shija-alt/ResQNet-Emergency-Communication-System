"""Cloud Firestore REST client that authenticates as the bridge USER account.

Why REST instead of firebase-admin: the Admin SDK bypasses security rules.
Every request here carries the bridge account's Firebase ID token, so
firestore.rules decides what the bridge may do (Phase 2 requirement).

Only what the bridge needs: get a document, and commit an atomic list of
writes with preconditions (create-only, must-exist, or optimistic lock on
updateTime).
"""

from __future__ import annotations

import logging
import re
import threading
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone

from . import httpclient
from .errors import (AlreadyExists, FirestoreError, FirestoreTransient, InvalidRequest,
                     NotFound, PermissionDenied, PreconditionFailed, Unauthenticated)

log = logging.getLogger("resqnet.bridge.firestore")

DEFAULT_BASE_URL = "https://firestore.googleapis.com/v1"

# ---------------------------------------------------------------- value encoding

_TS_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$"
)


def format_timestamp(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware (UTC)")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_timestamp(text: str) -> datetime:
    m = _TS_RE.match(text)
    if not m:
        raise ValueError(f"bad timestamp {text!r}")
    y, mo, d, h, mi, s, frac, tz = m.groups()
    micro = int((frac or "0").ljust(6, "0")[:6])
    dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro, tzinfo=timezone.utc)
    if tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        from datetime import timedelta
        dt -= sign * timedelta(hours=int(tz[1:3]), minutes=int(tz[4:6]))
    return dt


def encode_value(v) -> dict:
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, datetime):
        return {"timestampValue": format_timestamp(v)}
    if isinstance(v, dict):
        return {"mapValue": {"fields": encode_fields(v)}}
    if isinstance(v, (list, tuple)):
        return {"arrayValue": {"values": [encode_value(x) for x in v]}}
    raise TypeError(f"cannot store {type(v).__name__} in Firestore")


def encode_fields(d: dict) -> dict:
    for k in d:
        if not isinstance(k, str):
            raise TypeError("field names must be strings")
    return {k: encode_value(v) for k, v in d.items()}


def decode_value(v: dict):
    if "nullValue" in v:
        return None
    if "booleanValue" in v:
        return bool(v["booleanValue"])
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return float(v["doubleValue"])
    if "stringValue" in v:
        return v["stringValue"]
    if "timestampValue" in v:
        return parse_timestamp(v["timestampValue"])
    if "mapValue" in v:
        return decode_fields(v["mapValue"].get("fields", {}))
    if "arrayValue" in v:
        return [decode_value(x) for x in v["arrayValue"].get("values", [])]
    if "referenceValue" in v:
        return v["referenceValue"]
    if "geoPointValue" in v:
        g = v["geoPointValue"]
        return {"lat": g.get("latitude"), "lon": g.get("longitude")}
    if "bytesValue" in v:
        return v["bytesValue"]
    raise ValueError(f"unknown Firestore value {list(v)}")


def decode_fields(fields: dict) -> dict:
    return {k: decode_value(v) for k, v in (fields or {}).items()}


# ---------------------------------------------------------------- client

_SAFE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,200}$")


def _check_path(path: str) -> None:
    parts = path.split("/")
    if len(parts) % 2 != 0 or not all(_SAFE_ID.match(p) for p in parts):
        raise ValueError(f"unsafe or invalid document path: {path!r}")


@dataclass
class Document:
    path: str
    fields: dict
    update_time: str


def raise_for_error(code: int, payload, text: str) -> None:
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, list) and err:
        err = err[0].get("error") if isinstance(err[0], dict) else None
    status = (err or {}).get("status", "") if isinstance(err, dict) else ""
    message = (err or {}).get("message", "") if isinstance(err, dict) else (text or "")[:200]

    if code >= 500 or code in (408, 429) or status in (
            "UNAVAILABLE", "DEADLINE_EXCEEDED", "RESOURCE_EXHAUSTED", "INTERNAL", "UNKNOWN"):
        raise FirestoreTransient(status or f"HTTP_{code}", message, code)
    if status == "ALREADY_EXISTS":
        raise AlreadyExists(status, message, code)
    if status in ("FAILED_PRECONDITION", "ABORTED"):
        raise PreconditionFailed(status, message, code)
    if status == "NOT_FOUND" or code == 404:
        raise NotFound(status or "NOT_FOUND", message, code)
    if status == "PERMISSION_DENIED" or code == 403:
        raise PermissionDenied(status or "PERMISSION_DENIED", message, code)
    if status == "UNAUTHENTICATED" or code == 401:
        raise Unauthenticated(status or "UNAUTHENTICATED", message, code)
    if code == 409:
        raise AlreadyExists(status or "ALREADY_EXISTS", message, code)
    raise InvalidRequest(status or f"HTTP_{code}", message, code)


class FirestoreClient:
    """auth: object with .token() -> str and .invalidate() (see auth.py)."""

    def __init__(self, project_id: str, auth, *, base_url: str = DEFAULT_BASE_URL,
                 timeout: float = 15.0, use_proxy: bool = True):
        if not re.match(r"^[a-z0-9\-]{4,40}$", project_id or ""):
            raise ValueError(f"invalid Firebase project id {project_id!r}")
        self.project_id = project_id
        self.auth = auth
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.use_proxy = use_proxy
        self._lock = threading.Lock()

    @property
    def root(self) -> str:
        return f"projects/{self.project_id}/databases/(default)/documents"

    def doc_name(self, path: str) -> str:
        _check_path(path)
        return f"{self.root}/{path}"

    # -- low level --------------------------------------------------------

    def _call(self, method: str, url: str, body=None):
        for attempt in (1, 2):
            token = self.auth.token()
            resp = httpclient.request(method, url, json_body=body, timeout=self.timeout,
                                      use_proxy=self.use_proxy,
                                      headers={"Authorization": f"Bearer {token}"})
            if 200 <= resp.status < 300:
                return resp.json()
            payload = resp.json()
            try:
                raise_for_error(resp.status, payload, resp.text)
            except Unauthenticated:
                if attempt == 1:
                    log.info("Firebase token rejected; refreshing and retrying once")
                    self.auth.invalidate()
                    continue
                raise
        raise FirestoreError("UNAUTHENTICATED", "token refresh did not help")  # pragma: no cover

    # -- operations -------------------------------------------------------

    def get(self, path: str) -> Document | None:
        url = f"{self.base_url}/{urllib.parse.quote(self.doc_name(path), safe='/()')}"
        try:
            data = self._call("GET", url)
        except NotFound:
            return None
        return Document(path=path, fields=decode_fields(data.get("fields", {})),
                        update_time=data.get("updateTime", ""))

    def commit(self, writes: list[dict]) -> list[dict]:
        """Atomic: either every write is applied or none is."""
        if not writes:
            return []
        url = f"{self.base_url}/{urllib.parse.quote(self.root, safe='/()')}:commit"
        data = self._call("POST", url, {"writes": writes})
        return (data or {}).get("writeResults", [])

    # -- write builders ---------------------------------------------------

    def create_write(self, path: str, data: dict) -> dict:
        """Create-only: fails with ALREADY_EXISTS if the document exists."""
        return {"update": {"name": self.doc_name(path), "fields": encode_fields(data)},
                "currentDocument": {"exists": False}}

    def update_write(self, path: str, data: dict, mask: list[str], *,
                     update_time: str | None = None) -> dict:
        """Change only the listed top-level fields of an EXISTING document.

        With update_time, the write fails if anyone changed the document since
        it was read (optimistic lock), so a staff status change made at the
        same moment can never be overwritten.
        """
        for f in mask:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", f):
                raise ValueError(f"unsupported field path {f!r}")
        pre = {"updateTime": update_time} if update_time else {"exists": True}
        return {"update": {"name": self.doc_name(path),
                           "fields": encode_fields({k: data[k] for k in mask if k in data})},
                "updateMask": {"fieldPaths": list(mask)},
                "currentDocument": pre}

    def merge_write(self, path: str, data: dict) -> dict:
        """Create the document or change only these top-level fields (keeps the others)."""
        return {"update": {"name": self.doc_name(path), "fields": encode_fields(data)},
                "updateMask": {"fieldPaths": list(data)}}

    def set_write(self, path: str, data: dict) -> dict:
        """Create or fully replace (used only for the nodes/node4 status doc)."""
        return {"update": {"name": self.doc_name(path), "fields": encode_fields(data)}}
