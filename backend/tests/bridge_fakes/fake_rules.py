"""Python mirror of the BRIDGE part of firestore.rules, used by FakeFirebase.

This is a test oracle so the fake refuses the same bridge writes the real
rules refuse. It is NOT a substitute for the emulator tests in
firebase_tests/rules.test.js, which run the real rules file.
"""

from __future__ import annotations

import re
from datetime import datetime

SOS_ID = re.compile(r"^[0-9A-F]{8}$")
MESH_KEYS = {"receivedAtRescue", "firstReceivedAt", "lastSeenAt", "sessionIds", "route"}
CREATE_KEYS = {"sosId", "ownerUid", "meshUserId", "category", "simulated", "meshMessage",
               "deviceCreatedAt", "firstSeenAt", "location", "battery", "app", "mesh",
               "rescueStatus", "statusVersion", "statusUpdatedAt", "statusUpdatedBy", "chat",
               "updatedAt"}
MERGE_KEYS = {"mesh", "updatedAt", "location", "battery", "deviceCreatedAt", "meshMessage",
              "meshUserId"}
MSG_KEYS = {"sosId", "text", "senderRole", "senderUid", "createdAt", "viaMesh",
            "meshSessionId", "meshMessageId", "readByStaff"}
MSG_MERGE_KEYS = {"viaMesh", "meshSessionId", "meshMessageId"}
LOC_KEYS = {"sosId", "lat", "lon", "source", "at", "sessionId", "observedAt"}
SESSION_KEYS = {"sessionId", "sosId", "meshUserId", "createdAt"}
DELIVERY_KEYS = {"sosId", "rescueStatus", "statusVersion", "statusNote", "meshSessionIds",
                 "appSessionIds", "updatedAt"}
DELIVERY_BRIDGE_KEYS = {"sosId", "meshSessionIds", "updatedAt"}
NODE_KEYS = {"nodeId", "role", "lastSeenAt", "lastPollAt", "lastPollOk", "lastError",
             "observedBy", "updatedAt"}


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _ts(v):
    return isinstance(v, datetime)


def valid_location(l):
    return l is None or (isinstance(l, dict) and _num(l.get("lat")) and -90 <= l["lat"] <= 90
                         and _num(l.get("lon")) and -180 <= l["lon"] <= 180)


def valid_battery(b):
    return b is None or (isinstance(b, dict) and _int(b.get("percent"))
                         and 0 <= b["percent"] <= 100 and isinstance(b.get("isTest"), bool))


def valid_mesh(m):
    return (isinstance(m, dict) and set(m) <= MESH_KEYS and m.get("receivedAtRescue") is True
            and _ts(m.get("firstReceivedAt")) and _ts(m.get("lastSeenAt"))
            and isinstance(m.get("sessionIds"), list) and 1 <= len(m["sessionIds"]) <= 20
            and m.get("route") is None)


def affected(before: dict, after: dict) -> set:
    keys = set(before) | set(after)
    return {k for k in keys if before.get(k, _MISSING) != after.get(k, _MISSING)}


_MISSING = object()


def bridge_can_read(path: list[str]) -> bool:
    if len(path) == 2 and path[0] in ("sos_requests", "mesh_sessions"):
        return True
    if len(path) == 2 and path[0] == "bridges":
        return True  # own doc only; the fake checks uid separately
    return False


def bridge_can_write(uid: str, path: list[str], before: dict | None, after: dict) -> bool:
    col = path[0]
    if col == "sos_requests" and len(path) == 2:
        sos_id = path[1]
        if before is None:
            d = after
            return (bool(SOS_ID.match(sos_id)) and set(d) <= CREATE_KEYS
                    and d.get("sosId") == sos_id and d.get("ownerUid") is None
                    and d.get("app") is None
                    and d.get("category") in ("MEDICAL", "FIRE", "ACCIDENT", "OTHER")
                    and isinstance(d.get("simulated"), bool)
                    and isinstance(d.get("meshMessage"), str) and len(d["meshMessage"]) <= 63
                    and isinstance(d.get("meshUserId"), str) and len(d["meshUserId"]) <= 24
                    and (d.get("deviceCreatedAt") is None or _ts(d["deviceCreatedAt"]))
                    and _ts(d.get("firstSeenAt")) and d.get("rescueStatus") == "PENDING"
                    and d.get("statusVersion") == 0 and d.get("statusUpdatedBy") is None
                    and _ts(d.get("statusUpdatedAt")) and _ts(d.get("updatedAt"))
                    and valid_location(d.get("location")) and valid_battery(d.get("battery"))
                    and valid_mesh(d.get("mesh")))
        ch = affected(before, after)
        if not ch <= MERGE_KEYS:
            return False
        if "mesh" in ch:
            if not valid_mesh(after["mesh"]):
                return False
            old = before.get("mesh")
            if isinstance(old, dict) and not set(old.get("sessionIds", [])) <= set(
                    after["mesh"]["sessionIds"]):
                return False
        for k, check in (("location", valid_location), ("battery", valid_battery),
                         ("deviceCreatedAt", _ts),
                         ("meshMessage", lambda v: isinstance(v, str) and len(v) <= 63),
                         ("meshUserId", lambda v: isinstance(v, str) and len(v) <= 24)):
            if k in ch and (before.get(k) is not None or not check(after.get(k))):
                return False
        return True

    if col == "sos_requests" and len(path) == 4 and path[2] == "messages":
        sos_id, mid = path[1], path[3]
        if before is None:
            d = after
            tagged = bool(re.match(r"^u_[0-9A-Z]{4}$", mid))
            untagged = bool(re.match(r"^m_[0-9]{1,10}_[0-9]{1,10}$", mid))
            text = d.get("text")
            return ((tagged or untagged) and set(d) <= MSG_KEYS and d.get("sosId") == sos_id
                    and isinstance(text, str) and len(text.strip()) >= 1
                    and len(text) <= (56 if tagged else 63)
                    and d.get("senderRole") == "user" and d.get("senderUid") is None
                    and _ts(d.get("createdAt")) and d.get("viaMesh") is True
                    and _int(d.get("meshSessionId")) and _int(d.get("meshMessageId"))
                    and d.get("readByStaff") is False)
        return (before.get("senderRole") == "user" and affected(before, after) <= MSG_MERGE_KEYS
                and after.get("viaMesh") is True and _int(after.get("meshSessionId"))
                and _int(after.get("meshMessageId")))

    if col == "sos_requests" and len(path) == 4 and path[2] == "locations":
        d = after
        return (before is None
                and bool(re.match(r"^s[0-9]{1,10}_[0-9]{1,12}_[0-9a-f]{6}$", path[3]))
                and set(d) <= LOC_KEYS and d.get("sosId") == path[1] and valid_location(d)
                and d.get("source") == "mesh_location" and _ts(d.get("at"))
                and _ts(d.get("observedAt")) and _int(d.get("sessionId")))

    if col == "mesh_sessions" and len(path) == 2:
        d = after
        return (before is None and bool(re.match(r"^[1-9][0-9]{0,9}$", path[1]))
                and set(d) <= SESSION_KEYS and d.get("sessionId") == int(path[1])
                and bool(SOS_ID.match(d.get("sosId") or "")) and _ts(d.get("createdAt")))

    if col == "mesh_delivery" and len(path) == 2:
        # firestore.rules bridgeDeliveryOk (the "equals the record's mesh.sessionIds in the
        # same commit" part is checked by the emulator tests against the real rules)
        d = after
        sessions = d.get("meshSessionIds")
        return (bool(SOS_ID.match(path[1])) and set(d) <= DELIVERY_KEYS and d.get("sosId") == path[1]
                and affected(before or {}, d) <= DELIVERY_BRIDGE_KEYS and _ts(d.get("updatedAt"))
                and isinstance(sessions, list) and all(_int(x) for x in sessions))

    if col == "nodes" and len(path) == 2:
        d = after
        return (path[1] == "node4" and set(d) <= NODE_KEYS and d.get("nodeId") == "node4"
                and d.get("observedBy") == uid and isinstance(d.get("lastPollOk"), bool)
                and (d.get("lastSeenAt") is None or _ts(d["lastSeenAt"]))
                and (d.get("lastError") is None
                     or (isinstance(d["lastError"], str) and len(d["lastError"]) <= 200))
                and _ts(d.get("updatedAt")))
    return False
