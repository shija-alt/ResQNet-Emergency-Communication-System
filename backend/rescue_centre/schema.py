"""ResQNet Firestore data structure - single source of truth for Python code.

firestore.rules enforces the same statuses and transitions; the test
tests/test_schema.py checks that the two stay in sync. Full description:
docs/firestore_schema.md.

Design summary
--------------
sos_reports/{sosId}                 Phone's own copy ("inbox"). Written ONLY by the
                                    owner (anonymous Firebase user). Idempotent, so
                                    offline-queued writes can be replayed safely.
sos_requests/{sosId}                Canonical emergency record. Written by the bridge
                                    (Admin SDK) and staff (rules). Users may only read
                                    their own. Never deleted.
  messages/{messageId}              Conversation. Never deleted. Users lose access
                                    when the SOS is closed; staff keep it forever.
  status_history/v{n}               One immutable entry per status change.
  locations/{autoId}                GPS trail (only real coordinates).
mesh_sessions/{gatewaySessionId}    Gateway session -> SOS ID (CHAT/LOCATION packets
                                    only carry the session number).
nodes/{nodeId}                      ESP32 node status as actually observed by the bridge.
staff/{uid}                         Rescue Centre staff role. Written only with the
                                    Admin SDK (never from a browser or the app).
users/{uid}                         Optional user profile (name, phone).

rescue_teams/{teamId}               Rescue teams (staff managed, never deleted).
rescue_personnel/{personnelId}      Personnel, availability AVAILABLE/ASSIGNED/BUSY/UNAVAILABLE.
rescue_assignments/{assignmentId}   Team + personnel linked to one SOS (kept permanently).

Team assignment was removed before Phase 1 and re-added on 2026-12-02.
"""

from __future__ import annotations

from datetime import datetime

from .packet_parser import SOS_ID_RE, ParsedSos, is_valid_tag

# ---------------------------------------------------------------- collections

SOS_REPORTS = "sos_reports"
SOS_REQUESTS = "sos_requests"
MESSAGES = "messages"
STATUS_HISTORY = "status_history"
LOCATIONS = "locations"
MESH_SESSIONS = "mesh_sessions"
NODES = "nodes"
STAFF = "staff"
USERS = "users"

# ---------------------------------------------------------------- rescue status

PENDING = "PENDING"                    # SOS received
APPROVED = "APPROVED"                  # confirmed by staff
REJECTED = "REJECTED"
TEAM_ASSIGNED = "TEAM_ASSIGNED"        # rescue team + personnel assigned
RESCUE_DISPATCHED = "RESCUE_DISPATCHED"  # team dispatched
REACHED_LOCATION = "REACHED_LOCATION"  # team reached the location
RESCUE_IN_PROGRESS = "RESCUE_IN_PROGRESS"
RESOLVED = "RESOLVED"                  # rescue completed
CANCELLED = "CANCELLED"

STATUSES = (PENDING, APPROVED, REJECTED, TEAM_ASSIGNED, RESCUE_DISPATCHED,
            REACHED_LOCATION, RESCUE_IN_PROGRESS, RESOLVED, CANCELLED)

# Allowed next statuses. Anything not listed is refused (also by the rules).
# A rescue team must be assigned after confirmation (design decision,
# 2026-12-02: team assignment re-added).
TRANSITIONS: dict[str, tuple[str, ...]] = {
    PENDING: (APPROVED, REJECTED, CANCELLED),
    APPROVED: (TEAM_ASSIGNED, CANCELLED),
    TEAM_ASSIGNED: (RESCUE_DISPATCHED, CANCELLED),
    RESCUE_DISPATCHED: (REACHED_LOCATION, CANCELLED),
    REACHED_LOCATION: (RESCUE_IN_PROGRESS, CANCELLED),
    RESCUE_IN_PROGRESS: (RESOLVED, CANCELLED),
    REJECTED: (),
    RESOLVED: (),
    CANCELLED: (),
}

TERMINAL_STATUSES = tuple(s for s, nxt in TRANSITIONS.items() if not nxt)

# The user's chat is cleared/hidden once the SOS is closed. Records are kept.
CHAT_CLOSED_STATUSES = TERMINAL_STATUSES

# Fields a staff member must stamp for each new status (time = server time,
# "By" = their Firebase uid). Enforced by firestore.rules.
STATUS_STAMPS: dict[str, tuple[str, ...]] = {
    APPROVED: ("approvedAt", "approvedBy"),
    REJECTED: ("rejectedAt", "rejectedBy", "rejectionReason"),
    TEAM_ASSIGNED: ("assignedAt", "assignedBy", "currentAssignmentId", "assignedTeam",
                    "assignedPersonnelCount"),
    RESCUE_DISPATCHED: ("dispatchedAt", "dispatchedBy"),
    REACHED_LOCATION: ("reachedAt", "reachedBy"),
    RESCUE_IN_PROGRESS: ("inProgressAt", "inProgressBy"),
    RESOLVED: ("resolvedAt", "resolvedBy"),
    CANCELLED: ("cancelledAt", "cancelledBy"),
}
STATUS_BASE_FIELDS = ("rescueStatus", "statusVersion", "statusUpdatedAt",
                      "statusUpdatedBy", "updatedAt")
REJECTION_REASON_MIN = 3
REJECTION_REASON_MAX = 500


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, ())


def history_doc_id(version: int) -> str:
    return f"v{version}"


# ---------------------------------------------------------------- rescue teams

RESCUE_TEAMS = "rescue_teams"
RESCUE_PERSONNEL = "rescue_personnel"
RESCUE_ASSIGNMENTS = "rescue_assignments"

# Mesh sender (staff replies + status lines -> Node 4 /api/reply)
MESH_SENDERS = "mesh_senders"
# Minimal per-SOS document for the mesh sender (least privilege): status, version,
# status note and mesh/app session IDs only - no owner, location, phone, names or text.
MESH_DELIVERY = "mesh_delivery"
MESH_DELIVERY_KEYS = ("sosId", "rescueStatus", "statusVersion", "statusNote",
                      "meshSessionIds", "appSessionIds", "updatedAt")
USER_NOTIFICATIONS = "user_notifications"   # last status line handed to Node 4, per SOS

AVAILABLE = "AVAILABLE"
ASSIGNED = "ASSIGNED"
BUSY = "BUSY"
UNAVAILABLE = "UNAVAILABLE"
AVAILABILITY = (AVAILABLE, ASSIGNED, BUSY, UNAVAILABLE)
# ASSIGNED is only ever set by an assignment, never chosen by hand.
MANUAL_AVAILABILITY = (AVAILABLE, BUSY, UNAVAILABLE)

ASSIGNMENT_ACTIVE = "ACTIVE"
ASSIGNMENT_RELEASED = "RELEASED"
MAX_PERSONNEL_PER_ASSIGNMENT = 8

# ---------------------------------------------------------------- staff roles

ROLE_OPERATOR = "operator"   # can approve, reject, update status, reply
ROLE_VIEWER = "viewer"       # read-only access to records and history
STAFF_ROLES = (ROLE_OPERATOR, ROLE_VIEWER)

# ---------------------------------------------------------------- delivery states

# Phone side: result of POST /api/sos on the Gateway (end-to-end ACK from Node 4)
GATEWAY_ACK_STATES = ("PENDING", "DELIVERED", "NOT_CONFIRMED")

# Rescue Centre reply -> mesh. REACHED_GATEWAY (protocol v3) = Node 1 confirmed
# with a REPLY_ACK that the reply is stored there for the phone. It does NOT
# mean the phone fetched or read it.
MESH_REPLY_STATES = ("QUEUED", "ACCEPTED_BY_RECEIVER", "FAILED", "SESSION_UNAVAILABLE",
                     "REACHED_GATEWAY")

SENDER_USER = "user"
SENDER_RESCUE = "rescue_centre"

# ---------------------------------------------------------------- message IDs


def user_message_id(tag: str) -> str:
    if not is_valid_tag(tag):
        raise ValueError(f"invalid tag {tag!r}")
    return f"u_{tag}"


def rescue_message_id(tag: str) -> str:
    if not is_valid_tag(tag):
        raise ValueError(f"invalid tag {tag!r}")
    return f"r_{tag}"


def untagged_mesh_message_id(session_id: int, message_id: int) -> str:
    """Untagged CHAT packets (dashboard.py era, Gateway web form): use the
    receiver's own duplicate key (session, messageId)."""
    return f"m_{int(session_id)}_{int(message_id)}"


def is_valid_sos_id(sos_id: str) -> bool:
    return isinstance(sos_id, str) and bool(SOS_ID_RE.match(sos_id))


# ---------------------------------------------------------------- builders


def location_map(lat: float, lon: float, source: str, at: datetime) -> dict:
    """source: 'sos_packet' | 'mesh_location' | 'app_gps'. Real values only."""
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError("coordinates out of range")
    return {"lat": float(lat), "lon": float(lon), "source": source, "at": at}


def new_sos_request_from_mesh(parsed: ParsedSos, *, session_id: int, mesh_user: str,
                              received_at: datetime) -> dict:
    """Canonical sos_requests document for an SOS first seen on the mesh.

    Only data present in the packet is stored. Missing GPS stays None, the
    route stays None (the firmware does not report which relay was used).
    """
    if not parsed.valid or not is_valid_sos_id(parsed.sos_id or ""):
        raise ValueError("cannot build an SOS record from an unparsed packet")

    location = None
    if parsed.has_gps:
        location = location_map(parsed.lat, parsed.lon, "sos_packet",
                                parsed.device_time or received_at)

    battery = None
    if parsed.battery_percent is not None:
        battery = {"percent": parsed.battery_percent, "isTest": parsed.battery_is_test}

    return {
        "sosId": parsed.sos_id,
        "ownerUid": None,              # filled when the phone's report is linked
        "meshUserId": mesh_user,
        "category": parsed.category,
        "simulated": parsed.simulated,
        "meshMessage": parsed.raw,
        "deviceCreatedAt": parsed.device_time,   # phone clock, from the packet
        "firstSeenAt": received_at,
        "location": location,
        "battery": battery,
        "app": None,
        "mesh": {
            "receivedAtRescue": True,
            "firstReceivedAt": received_at,
            "lastSeenAt": received_at,
            "sessionIds": [int(session_id)],
            "route": None,
        },
        "rescueStatus": PENDING,
        "statusVersion": 0,
        "statusUpdatedAt": received_at,
        "statusUpdatedBy": None,
        "chat": {"lastMessageAt": None, "lastSenderRole": None},
        "updatedAt": received_at,
    }


def status_history_entry(*, sos_id: str, version: int, previous: str | None, new: str,
                         changed_by: str | None, changed_at: datetime,
                         changed_by_name: str | None = None, note: str | None = None) -> dict:
    if new not in STATUSES:
        raise ValueError(f"unknown status {new!r}")
    return {
        "sosId": sos_id,
        "version": version,
        "previousStatus": previous,
        "newStatus": new,
        "changedBy": changed_by,
        "changedByName": changed_by_name,
        "changedAt": changed_at,
        "note": note,
    }
