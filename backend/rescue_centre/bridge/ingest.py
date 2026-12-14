"""Turn one Node 4 GET /alerts response into queued items.

Node 4 response (node4_receiver.ino, handleAlerts):
  {"alerts":[{"sessionId","id","messageId","user","message","type",
              "receivedAt" (ms since Node 4 boot),"seconds_ago"}],
   "sessions":[{"sessionId","user","hasLocation","lat","lon","locationAgoSeconds"}]}

Rules applied here:
  * Duplicate key for SOS/CHAT = (sessionId, messageId) - the same key Node 4
    and the Gateway use. Seeing a packet again on the next poll is a no-op.
  * Time: Node 4 has no clock, "receivedAt" is uptime. The bridge estimates
    the real receive time as (bridge clock - seconds_ago).
  * SOS text is parsed with the Phase 1 parser. Only a fully valid packet
    with an 8-hex SOS ID is queued for Firestore. Anything else (Gateway web
    form "HELP", broken GPS ...) is HELD locally - never sent, never deleted,
    no ID is invented.
  * GPS is only ever taken from the packet text or Node 4's own session
    table. @NOGPS stays "no location".
  * Malformed items are stored in the 'malformed' table and logged once.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field

from ..packet_parser import MESH_MESSAGE_MAX_BYTES, parse_chat, parse_sos, utf8_len
from ..schema import is_valid_sos_id
from . import queue_store as qs
from .errors import Node4BadResponse

log = logging.getLogger("resqnet.bridge.ingest")

PACKET_SOS = 1
PACKET_CHAT = 3
NODE4_MAX_ALERTS = 40            # node4_receiver.ino MAX_ALERTS
USER_ID_MAX_BYTES = 23           # char userId[24]
LOCATION_SAME_FIX_TOLERANCE = 5.0  # seconds; poll jitter when re-estimating a fix time
REBOOT_TOLERANCE = 30.0          # seconds of Node 4 uptime drift before calling it a reboot


@dataclass
class IngestReport:
    new_sos: int = 0
    new_chat: int = 0
    new_locations: int = 0
    held: int = 0
    malformed: int = 0
    duplicates: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def new_total(self) -> int:
        return self.new_sos + self.new_chat + self.new_locations


def _uint32(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 0xFFFFFFFF


def _nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def location_doc_id(session_id: int, fix_at: float, lat: float, lon: float) -> str:
    """Stable ID for one GPS fix, so a retry can never create a second copy."""
    h = hashlib.sha1(f"{lat:.6f},{lon:.6f}".encode()).hexdigest()[:6]
    return f"s{session_id}_{int(fix_at)}_{h}"


class Ingestor:
    def __init__(self, store: qs.QueueStore):
        self.store = store

    # ------------------------------------------------------------------ main

    def ingest(self, response, now: float) -> IngestReport:
        if not isinstance(response, dict):
            raise Node4BadResponse("Node 4 /alerts did not return a JSON object")
        alerts = response.get("alerts")
        sessions = response.get("sessions", [])
        if not isinstance(alerts, list) or not isinstance(sessions, list):
            raise Node4BadResponse("Node 4 /alerts JSON has no 'alerts'/'sessions' lists")

        rep = IngestReport()
        valid_alerts = 0
        already_known = 0
        uptime_estimates = []

        for a in alerts:
            outcome = self._alert(a, now, rep)
            if outcome is None:
                continue
            valid_alerts += 1
            if outcome == "dup":
                already_known += 1
            if _nonneg_int(a.get("receivedAt")):
                uptime_estimates.append(a["receivedAt"] / 1000.0 + a["seconds_ago"])

        for s in sessions:
            self._session(s, now, rep)

        self._check_gaps(now, valid_alerts, already_known, uptime_estimates, rep)
        for w in rep.warnings:
            log.warning(w)
        return rep

    # ------------------------------------------------------------------ alerts

    def _malformed(self, item, reason: str, rep: IngestReport) -> None:
        rep.malformed += 1
        raw = json.dumps(item, sort_keys=True, default=str) if not isinstance(item, str) else item
        if self.store.add_malformed(_hash(item), raw, reason):
            log.warning("Malformed item from Node 4 ignored (%s): %s", reason, raw[:200])

    def _alert(self, a, now: float, rep: IngestReport):
        if not isinstance(a, dict):
            return self._malformed(a, "alert is not an object", rep)
        session = a.get("sessionId")
        msg_id = a.get("messageId")
        ptype = a.get("type")
        user = a.get("user")
        message = a.get("message")
        ago = a.get("seconds_ago")
        if not (_uint32(session) and session != 0):
            return self._malformed(a, "missing/invalid sessionId", rep)
        if not _uint32(msg_id):
            return self._malformed(a, "missing/invalid messageId", rep)
        if not _nonneg_int(ago):
            return self._malformed(a, "missing/invalid seconds_ago", rep)
        if not isinstance(user, str) or utf8_len(user) > USER_ID_MAX_BYTES:
            return self._malformed(a, "missing/invalid user", rep)
        if not isinstance(message, str) or utf8_len(message) > MESH_MESSAGE_MAX_BYTES:
            return self._malformed(a, "missing/invalid message", rep)
        if ptype not in (PACKET_SOS, PACKET_CHAT) or isinstance(ptype, bool):
            return self._malformed(a, f"unexpected packet type {ptype!r}", rep)

        received_at = now - ago
        key = f"pkt:{session}:{msg_id}"
        if self.store.exists(key):
            rep.duplicates += 1
            return "dup"

        if ptype == PACKET_SOS:
            return self._sos(a, key, session, msg_id, user, message, received_at, rep)
        return self._chat(a, key, session, msg_id, user, message, received_at, rep)

    def _sos(self, a, key, session, msg_id, user, message, received_at, rep):
        parsed = parse_sos(message)
        payload = {"seconds_ago": a["seconds_ago"], "node4ReceivedAtMs": a.get("receivedAt")}
        if parsed.valid and is_valid_sos_id(parsed.sos_id or ""):
            status, sos_id, err = qs.PENDING, parsed.sos_id, None
            gps = "GPS" if parsed.has_gps else "NOGPS"
            log.info("SOS #%s queued (session %s, %s %s)", sos_id, session, parsed.category, gps)
        else:
            status, sos_id = qs.HELD, None
            err = (f"held locally: {parsed.error or 'invalid SOS'}"
                   + ("" if parsed.sos_id else "; no SOS ID in text (e.g. Gateway web form)")
                   + "; not sent to Firestore")
            payload["looseSosId"] = parsed.sos_id
            log.warning("SOS from session %s HELD locally (%s): %r", session, err, message)
        inserted = self.store.enqueue(kind="sos", dedupe_key=key, session_id=session,
                                      mesh_message_id=msg_id, sos_id=sos_id, mesh_user=user,
                                      raw_message=message, payload=payload,
                                      received_at=received_at, status=status, last_error=err)
        if not inserted:
            rep.duplicates += 1
            return "dup"
        if status == qs.HELD:
            rep.held += 1
        else:
            rep.new_sos += 1
        return "new"

    def _chat(self, a, key, session, msg_id, user, message, received_at, rep):
        parsed = parse_chat(message)
        if not parsed.text.strip():
            return self._malformed(a, "empty chat text", rep)
        payload = {"tag": parsed.tag, "text": parsed.text, "seconds_ago": a["seconds_ago"]}
        inserted = self.store.enqueue(kind="chat", dedupe_key=key, session_id=session,
                                      mesh_message_id=msg_id, sos_id=None, mesh_user=user,
                                      raw_message=message, payload=payload,
                                      received_at=received_at)
        if not inserted:
            rep.duplicates += 1
            return "dup"
        rep.new_chat += 1
        log.info("CHAT queued (session %s, message %s)", session, msg_id)
        return "new"

    # ------------------------------------------------------------------ locations

    def _session(self, s, now: float, rep: IngestReport) -> None:
        if not isinstance(s, dict):
            return self._malformed(s, "session is not an object", rep)
        session = s.get("sessionId")
        if not (_uint32(session) and session != 0):
            return self._malformed(s, "missing/invalid sessionId", rep)
        if s.get("hasLocation") is not True:
            return None  # no GPS for this session: nothing to store, nothing invented
        lat, lon, ago = s.get("lat"), s.get("lon"), s.get("locationAgoSeconds")
        if not (_number(lat) and _number(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            return self._malformed(s, "invalid coordinates", rep)
        if not _nonneg_int(ago):
            return self._malformed(s, "missing/invalid locationAgoSeconds", rep)

        lat, lon = float(lat), float(lon)
        fix_at = now - ago
        last = self.store.location_state(session)
        if last is not None:
            same_place = abs(last[0] - lat) < 1e-7 and abs(last[1] - lon) < 1e-7
            if same_place and abs(fix_at - last[2]) <= LOCATION_SAME_FIX_TOLERANCE:
                return None  # the same fix seen again on this poll
            if fix_at < last[2] - LOCATION_SAME_FIX_TOLERANCE:
                # older than what we already have: Node 4 only keeps the latest
                log.debug("Ignoring older location for session %s", session)
                return None

        doc_id = location_doc_id(session, fix_at, lat, lon)
        payload = {"lat": lat, "lon": lon, "fixAt": fix_at, "docId": doc_id,
                   "locationAgoSeconds": ago}
        user = s.get("user") if isinstance(s.get("user"), str) else None
        inserted = self.store.enqueue(kind="location", dedupe_key=f"loc:{doc_id}",
                                      session_id=session, mesh_message_id=None, sos_id=None,
                                      mesh_user=user, raw_message=None, payload=payload,
                                      received_at=fix_at, location_state=(lat, lon, fix_at))
        if inserted:
            rep.new_locations += 1
        else:
            rep.duplicates += 1
        return None

    # ------------------------------------------------------------------ gaps

    def _check_gaps(self, now, valid_alerts, already_known, uptime_estimates, rep) -> None:
        polled_before = self.store.kv_get("node4_polled_before", False)
        if (polled_before and valid_alerts >= NODE4_MAX_ALERTS and already_known == 0):
            rep.warnings.append(
                "Node 4 returned a full list of 40 alerts that are ALL new: older packets may "
                "have been pushed out of Node 4's memory before the bridge saw them.")
        if uptime_estimates:
            uptime = max(uptime_estimates)
            prev = self.store.kv_get("node4_uptime")
            if prev is not None:
                expected = prev["uptime"] + (now - prev["at"])
                if uptime < expected - REBOOT_TOLERANCE:
                    rep.warnings.append(
                        "Node 4 appears to have restarted (its uptime went backwards). Packets it "
                        "received but the bridge had not polled before the restart are lost.")
            self.store.kv_set("node4_uptime", {"uptime": uptime, "at": now})
        if not polled_before:
            self.store.kv_set("node4_polled_before", True)
