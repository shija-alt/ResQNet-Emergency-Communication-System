"""Build Firestore documents for queued items.

Reuses Phase 1 code (schema.py, packet_parser.py) for everything that already
exists there; only bridge-specific documents are defined here. Field lists
must match the bridge section of firestore.rules
(checked by tests/test_bridge_rules_consistency.py).
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone

from .. import schema
from ..packet_parser import ParsedChat, parse_sos

BRIDGES = "bridges"
NODE4_DOC_ID = "node4"

MESH_KEYS = ("receivedAtRescue", "firstReceivedAt", "lastSeenAt", "sessionIds", "route")
MESH_SESSION_IDS_MAX = 20

# Fields the bridge may fill on an existing record, only while they are empty.
FILL_IF_EMPTY = ("location", "battery", "deviceCreatedAt", "meshMessage", "meshUserId")
# Everything the bridge may change on an existing record (rules: bridgeMergeOk).
BRIDGE_MERGE_KEYS = ("mesh", "updatedAt") + FILL_IF_EMPTY

MESH_MESSAGE_KEYS = ("sosId", "text", "senderRole", "senderUid", "createdAt", "viaMesh",
                     "meshSessionId", "meshMessageId", "readByStaff")
MESH_MESSAGE_MERGE_KEYS = ("viaMesh", "meshSessionId", "meshMessageId")
MESH_SESSION_KEYS = ("sessionId", "sosId", "meshUserId", "createdAt")
LOCATION_KEYS = ("sosId", "lat", "lon", "source", "at", "sessionId", "observedAt")
NODE_KEYS = ("nodeId", "role", "lastSeenAt", "lastPollAt", "lastPollOk", "lastError",
             "observedBy", "updatedAt")


def utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


# ------------------------------------------------------------------ paths

def sos_request_path(sos_id: str) -> str:
    return f"{schema.SOS_REQUESTS}/{sos_id}"


# What the bridge may write into mesh_delivery/{sosId} (firestore.rules: bridgeDeliveryOk).
MESH_DELIVERY_BRIDGE_KEYS = ("sosId", "meshSessionIds", "updatedAt")


def mesh_delivery_path(sos_id: str) -> str:
    return f"{schema.MESH_DELIVERY}/{sos_id}"


def mesh_delivery_bridge_doc(sos_id: str, session_ids: list, now: datetime) -> dict:
    """The bridge's part of the mesh sender's minimal document: the mesh session IDs,
    exactly as stored in sos_requests/{id}.mesh.sessionIds in the same commit."""
    return {"sosId": sos_id, "meshSessionIds": [int(s) for s in session_ids], "updatedAt": now}


def mesh_session_path(session_id: int) -> str:
    return f"{schema.MESH_SESSIONS}/{int(session_id)}"


def message_path(sos_id: str, message_doc_id: str) -> str:
    return f"{schema.SOS_REQUESTS}/{sos_id}/{schema.MESSAGES}/{message_doc_id}"


def location_path(sos_id: str, location_doc_id: str) -> str:
    return f"{schema.SOS_REQUESTS}/{sos_id}/{schema.LOCATIONS}/{location_doc_id}"


def node_path() -> str:
    return f"{schema.NODES}/{NODE4_DOC_ID}"


# ------------------------------------------------------------------ SOS

def sos_request_doc(raw_message: str, *, session_id: int, mesh_user: str,
                    received_at: datetime) -> dict:
    """Canonical record = Phase 1 schema.new_sos_request_from_mesh(), unchanged.

    @NOGPS -> location None (the Phase 1 builder never invents coordinates).
    """
    parsed = parse_sos(raw_message)
    return schema.new_sos_request_from_mesh(parsed, session_id=session_id,
                                            mesh_user=mesh_user, received_at=received_at)


def mesh_session_doc(session_id: int, sos_id: str, mesh_user: str, created_at: datetime) -> dict:
    return {"sessionId": int(session_id), "sosId": sos_id, "meshUserId": mesh_user,
            "createdAt": created_at}


def _as_dt(v) -> datetime | None:
    return v if isinstance(v, datetime) else None


def merge_mesh_into_existing(existing: dict, new_doc: dict, *, session_id: int,
                             now: datetime) -> tuple[dict, list[str], list[str]]:
    """Changes to apply to an EXISTING sos_requests record for another mesh copy.

    Returns (changes, mask, notes). Never touches rescue status, staff
    stamps, owner, app data or chat. Values that are already set (e.g. a
    location the phone reported) are never overwritten.
    """
    notes: list[str] = []
    changes: dict = {}
    new_mesh = new_doc["mesh"]
    received = new_mesh["firstReceivedAt"]

    old = existing.get("mesh")
    if not isinstance(old, dict):
        merged = copy.deepcopy(new_mesh)
        merged["sessionIds"] = [int(session_id)]
    else:
        ids = [i for i in (old.get("sessionIds") or []) if isinstance(i, int)]
        if int(session_id) not in ids:
            if len(ids) >= MESH_SESSION_IDS_MAX:
                notes.append(f"sessionIds already holds {MESH_SESSION_IDS_MAX} sessions; "
                             f"session {session_id} not added")
            else:
                ids.append(int(session_id))
        first = _as_dt(old.get("firstReceivedAt"))
        last = _as_dt(old.get("lastSeenAt"))
        merged = {
            "receivedAtRescue": True,
            "firstReceivedAt": min(first, received) if first else received,
            "lastSeenAt": max(last, received) if last else received,
            "sessionIds": ids,
            "route": None,  # the firmware does not report which relay was used
        }
        dropped = set(old) - set(MESH_KEYS)
        if dropped:
            notes.append(f"unknown mesh fields not kept: {sorted(dropped)}")
        if old.get("route") is not None:
            notes.append("existing mesh.route was not null; reset to null")
    if merged != old:
        changes["mesh"] = merged

    for key in FILL_IF_EMPTY:
        if existing.get(key) is None and new_doc.get(key) is not None:
            changes[key] = new_doc[key]

    if existing.get("category") not in (None, new_doc.get("category")):
        notes.append(f"category differs (record {existing.get('category')}, "
                     f"mesh {new_doc.get('category')}); record kept unchanged")

    if changes:
        changes["updatedAt"] = now
    return changes, sorted(changes), notes


# ------------------------------------------------------------------ CHAT

def chat_message_doc(sos_id: str, parsed: ParsedChat, *, session_id: int,
                     mesh_message_id: int, created_at: datetime) -> tuple[str, dict]:
    """Mesh copy of a user's message. ID follows Phase 1:
    [TAG] text -> u_TAG (merges with the phone's own copy), untagged ->
    m_<session>_<messageId>."""
    if parsed.tag:
        doc_id = schema.user_message_id(parsed.tag)
    else:
        doc_id = schema.untagged_mesh_message_id(session_id, mesh_message_id)
    return doc_id, {
        "sosId": sos_id,
        "text": parsed.text,
        "senderRole": schema.SENDER_USER,
        "senderUid": None,
        "createdAt": created_at,
        "viaMesh": True,
        "meshSessionId": int(session_id),
        "meshMessageId": int(mesh_message_id),
        "readByStaff": False,
    }


def chat_merge_fields(session_id: int, mesh_message_id: int) -> dict:
    return {"viaMesh": True, "meshSessionId": int(session_id),
            "meshMessageId": int(mesh_message_id)}


# ------------------------------------------------------------------ LOCATION

def location_doc(sos_id: str, *, session_id: int, lat: float, lon: float,
                 fix_at: datetime, observed_at: datetime) -> dict:
    d = schema.location_map(lat, lon, "mesh_location", fix_at)  # Phase 1 builder
    d.update({"sosId": sos_id, "sessionId": int(session_id), "observedAt": observed_at})
    return d


# ------------------------------------------------------------------ NODE 4

def node4_doc(*, bridge_uid: str, last_seen_at: datetime | None, last_poll_at: datetime | None,
              last_poll_ok: bool, last_error: str | None, now: datetime) -> dict:
    """Node 4 status exactly as observed by the bridge (no guessing)."""
    return {
        "nodeId": NODE4_DOC_ID,
        "role": "receiver",
        "lastSeenAt": last_seen_at,
        "lastPollAt": last_poll_at,
        "lastPollOk": bool(last_poll_ok),
        "lastError": (last_error or None) and last_error[:200],
        "observedBy": bridge_uid,
        "updatedAt": now,
    }
