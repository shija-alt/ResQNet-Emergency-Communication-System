"""Public API shapes (the field names of the integration spec), built from stored data.

Nothing here is stored separately: emergency_alerts, devices and
emergency_history are VIEWS of sos_requests / nodes / status_history, so the
data exists once (no duplicate collections that could disagree).

Derived values are labelled as such:
  priority   from category, DEMO flag and a REAL (non-test) battery level
  relayPath  only from what Node 4 reported (firmware v3.1 'via'); otherwise null
"""

from __future__ import annotations

from datetime import datetime, timezone

from .. import schema

PRIORITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
_BASE_PRIORITY = {"MEDICAL": "HIGH", "FIRE": "HIGH", "ACCIDENT": "HIGH", "OTHER": "MEDIUM"}
CLOSED = schema.TERMINAL_STATUSES
ACTIVE_OPERATION = (schema.TEAM_ASSIGNED, schema.RESCUE_DISPATCHED, schema.REACHED_LOCATION,
                    schema.RESCUE_IN_PROGRESS)
_RELAY = {"main": "node2", "alt": "node3"}


def iso(t) -> str | None:
    """Unix seconds or datetime -> ISO 8601 UTC text (None stays None)."""
    if t is None:
        return None
    if isinstance(t, datetime):
        dt = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    elif isinstance(t, (int, float)) and not isinstance(t, bool):
        dt = datetime.fromtimestamp(t, tz=timezone.utc)
    else:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def priority(category: str | None, simulated: bool, battery: dict | None) -> str:
    """DEMO -> LOW. Medical/Fire/Accident -> HIGH, other -> MEDIUM.
    A real battery reading of 15 % or less raises it one level."""
    if simulated:
        return "LOW"
    p = _BASE_PRIORITY.get(category or "", "MEDIUM")
    pct = (battery or {}).get("percent")
    if isinstance(pct, int) and not (battery or {}).get("isTest") and pct <= 15:
        p = PRIORITIES[min(PRIORITIES.index(p) + 1, len(PRIORITIES) - 1)]
    return p


def relay_path(routes: list | None) -> list[str] | None:
    """['node1', 'node2'|'node3', 'node4'] when Node 4 reported ONE relay; else None."""
    known = [r for r in (routes or []) if r in _RELAY]
    if len(set(known)) != 1:
        return None
    return ["node1", _RELAY[known[0]], "node4"]


def source_of(rec: dict) -> str:
    mesh, app = rec.get("viaMesh", True), rec.get("viaApp", False)
    return "mesh+app" if mesh and app else "app" if app else "mesh"


def alert(rec: dict) -> dict:
    """emergency_alerts view of one record of live_server.build_state()."""
    loc = rec.get("liveLocation") or rec.get("location")
    team = rec.get("assignedTeam")
    return {
        "alertId": rec["sosId"],
        "userId": rec.get("meshUserId"),
        "userName": rec.get("userName"),
        "message": rec.get("initialMessage"),
        "rawPacket": rec.get("meshMessage"),
        "category": rec.get("category"),
        "latitude": loc.get("lat") if loc else None,
        "longitude": loc.get("lon") if loc else None,
        "locationSource": loc.get("source", "mesh_location") if loc else None,
        "timestamp": iso(rec.get("firstSeenAt")),
        "lastSeenAt": iso(rec.get("lastSeenAt")),
        "status": rec.get("rescueStatus"),
        "statusVersion": rec.get("statusVersion", 0),
        "priority": priority(rec.get("category"), bool(rec.get("simulated")), rec.get("battery")),
        "source": source_of(rec),
        "appCopyMismatch": bool(rec.get("appMismatch")),
        "deviceId": "node4" if rec.get("viaMesh", True) else None,
        "relayPath": relay_path(rec.get("routes")),
        "assignedTeam": {"teamId": team.get("id"), "teamName": team.get("name")} if team else None,
        "battery": rec.get("battery"),
        "simulated": bool(rec.get("simulated")),
        "sessionIds": rec.get("sessionIds", []),
        "hasSosId": rec.get("hasSosId", True),
    }


def message(m: dict) -> dict:
    user = m.get("senderRole") == schema.SENDER_USER
    return {
        "messageId": m["id"],
        "alertId": m.get("sosId"),
        "senderId": m.get("meshUserId") if user else (m.get("senderUid") or "rescue_centre"),
        "receiverId": "rescue_centre" if user else None,
        "message": m.get("text"),
        "timestamp": iso(m.get("createdAt")),
        "messageType": "user" if user else "rescue_reply",
        "deliveryStatus": ("RECEIVED" if user else m.get("meshDelivery") or "QUEUED"),
        "viaMesh": bool(m.get("viaMesh")),
        "viaApp": bool(m.get("viaApp")),
        "readByStaff": bool(m.get("readByStaff")),
    }


def team(t: dict, personnel: list[dict], assignments: list[dict]) -> dict:
    members = [p for p in personnel if p.get("teamId") == t["id"]]
    active = [a for a in assignments if a.get("teamId") == t["id"] and a.get("status") == schema.ASSIGNMENT_ACTIVE]
    free = sum(1 for p in members if p.get("availability") == schema.AVAILABLE)
    return {
        "teamId": t["id"],
        "teamName": t.get("name"),
        "description": t.get("description", ""),
        "active": bool(t.get("active")),
        "members": [{"personnelId": p["id"], "name": p.get("name"), "role": p.get("role"),
                     "phone": p.get("phone"), "availability": p.get("availability")} for p in members],
        # derived: AVAILABLE if at least one member can be assigned
        "availability": ("INACTIVE" if not t.get("active") else "AVAILABLE" if free
                         else "BUSY" if members else "NO_MEMBERS"),
        "latitude": None,      # team positions are not tracked (no GPS source for teams)
        "longitude": None,
        "currentAssignment": [{"assignmentId": a["id"], "alertId": a.get("sosId")} for a in active],
    }


def device(n: dict) -> dict:
    return {
        "deviceId": n["id"],
        "nodeType": n.get("role"),
        "name": n.get("name"),
        "macAddress": None,     # not reported by the firmware over the mesh
        "status": n.get("state"),
        "batteryLevel": None,   # ESP32 boards are mains/USB powered; no battery sensor
        "lastSeen": iso(n.get("lastSeen")),
        "connectionQuality": n.get("rssi"),   # RSSI dBm when Node 4 measured it, else null
        "detail": n.get("detail"),
    }


def history(rec: dict, entries: list[dict]) -> dict:
    """emergency_history view: one row per SOS."""
    mine = sorted((h for h in entries if h.get("sos_id") == rec["sosId"]), key=lambda h: h["version"])
    closed = next((h for h in reversed(mine) if h["status"] in CLOSED), None)
    team_ = rec.get("assignedTeam")
    return {
        "alertId": rec["sosId"],
        "userId": rec.get("meshUserId"),
        "finalStatus": rec.get("rescueStatus"),
        "closed": rec.get("rescueStatus") in CLOSED,
        "assignedTeam": {"teamId": team_.get("id"), "teamName": team_.get("name")} if team_ else None,
        "createdAt": iso(rec.get("firstSeenAt")),
        "resolvedAt": iso(closed["at"]) if closed else None,
        "resolvedBy": closed["by_name"] if closed else None,
        "timeline": [{"version": h["version"], "status": h["status"], "by": h["by_name"],
                      "at": iso(h["at"]), "note": h.get("note")} for h in mine],
    }


def stats(state: dict, include_demo: bool = False) -> dict:
    recs = [r for r in state["records"] if include_demo or not r.get("simulated")]
    by = lambda *s: sum(1 for r in recs if r.get("rescueStatus") in s)  # noqa: E731
    unread = sum(1 for m in state["messages"] if m.get("senderRole") == schema.SENDER_USER
                 and not m.get("readByStaff"))
    nodes = state.get("nodes") or []
    return {
        "totalAlerts": len(recs),
        "pending": by(schema.PENDING),
        "accepted": by(schema.APPROVED),
        "rejected": by(schema.REJECTED),
        "activeOperations": by(*ACTIVE_OPERATION),
        "resolved": by(schema.RESOLVED),
        "cancelled": by(schema.CANCELLED),
        "byPriority": {p: sum(1 for r in recs if r.get("rescueStatus") not in CLOSED and
                              priority(r.get("category"), bool(r.get("simulated")), r.get("battery")) == p)
                       for p in PRIORITIES},
        "unreadMessages": unread,
        "devicesOnline": sum(1 for n in nodes if n.get("state") == "online"),
        "devicesTotal": len(nodes),
        "cloud": state.get("cloud"),
        "serverTime": iso(state.get("serverTime")),
    }
