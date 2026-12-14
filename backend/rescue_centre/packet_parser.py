"""ResQNet mesh text formats: parse and build the 63-byte ESP-NOW message field.

Pure functions, no Firebase or network access. The ESP32 packet layout is NOT
changed: everything here lives inside the existing `char message[64]` field
(63 bytes + terminator). Limits are measured in UTF-8 BYTES, because the
firmware copies bytes (strncpy), so a non-ASCII character can take 2-4 bytes.

1. SOS (built by the Flutter app, lib/sos/sos_models.dart -> buildSosMessage):
       MEDICAL SOS #A1B2C3D4 @12.97160,77.59456 T1764590000 B15%
       FIRE DEMO #A1B2C3D4 @NOGPS T1764590000 B15%T
   category, SOS|DEMO, SOS ID (8 hex), GPS or @NOGPS, Unix time (UTC, phone
   clock), optional battery % with optional "T" = manually selected test value.

2. Chat with a unique message ID (both directions), for duplicate detection
   between the mesh copy and the Firestore copy of the same message:
       [K7Q2] Water is rising, we are on the roof
   The original text (without the tag) is what gets stored in Firestore.

3. Status line (Rescue Centre -> user, sent as a normal CHAT_REPLY):
       #A1B2C3D4 ST2 APPROVED
       #A1B2C3D4 ST1 REJECTED Duplicate of an earlier request
   ST<n> = status version, so repeats can be ignored and order is known.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone

MESH_MESSAGE_MAX_BYTES = 63

# ---------------------------------------------------------------- SOS

CATEGORIES = ("MEDICAL", "FIRE", "ACCIDENT", "OTHER")

_SOS_RE = re.compile(
    r"^(?P<category>MEDICAL|FIRE|ACCIDENT|OTHER) "
    r"(?P<kind>SOS|DEMO) "
    r"#(?P<sos_id>[0-9A-F]{8}) "
    r"@(?:NOGPS|(?P<lat>-?\d{1,2}\.\d{1,7}),(?P<lon>-?\d{1,3}\.\d{1,7})) "
    r"T(?P<unix>\d{1,10})"
    r"(?: B(?P<battery>\d{1,3})%(?P<battery_test>T?))?$"
)
_LOOSE_SOS_ID_RE = re.compile(r"#([0-9A-F]{8})(?![0-9A-Fa-f])")
SOS_ID_RE = re.compile(r"^[0-9A-F]{8}$")


@dataclass(frozen=True)
class ParsedSos:
    """Result of parsing an SOS packet's text.

    valid=False means the text did not match the app's format (for example the
    Gateway's own web form sends plain "HELP"). `sos_id` may still be set if
    an "#XXXXXXXX" ID was found, so the record can be grouped; nothing else is
    guessed. Coordinates are only ever taken from the text, never invented.
    """

    raw: str
    valid: bool
    error: str | None = None
    sos_id: str | None = None
    category: str | None = None
    simulated: bool = False
    lat: float | None = None
    lon: float | None = None
    device_time: datetime | None = None
    battery_percent: int | None = None
    battery_is_test: bool = False

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None


def parse_sos(text: str) -> ParsedSos:
    raw = text if isinstance(text, str) else ""
    stripped = raw.strip()
    m = _SOS_RE.match(stripped)
    if not m:
        loose = _LOOSE_SOS_ID_RE.search(stripped)
        return ParsedSos(
            raw=raw,
            valid=False,
            error="text does not match the ResQNet SOS format",
            sos_id=loose.group(1) if loose else None,
        )

    lat = lon = None
    if m.group("lat") is not None:
        lat = float(m.group("lat"))
        lon = float(m.group("lon"))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return ParsedSos(raw=raw, valid=False, error="GPS coordinates out of range",
                             sos_id=m.group("sos_id"))

    battery = None
    if m.group("battery") is not None:
        battery = int(m.group("battery"))
        if battery > 100:
            return ParsedSos(raw=raw, valid=False, error="battery percentage out of range",
                             sos_id=m.group("sos_id"))

    return ParsedSos(
        raw=raw,
        valid=True,
        sos_id=m.group("sos_id"),
        category=m.group("category"),
        simulated=m.group("kind") == "DEMO",
        lat=lat,
        lon=lon,
        device_time=datetime.fromtimestamp(int(m.group("unix")), tz=timezone.utc),
        battery_percent=battery,
        battery_is_test=battery is not None and m.group("battery_test") == "T",
    )


# ---------------------------------------------------------------- byte helpers

def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Cut to at most max_bytes without splitting a multi-byte character."""
    if max_bytes <= 0:
        return ""
    return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


# ---------------------------------------------------------------- chat tags

TAG_LENGTH = 4
TAG_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_TAG_RE = re.compile(r"^[0-9A-Z]{4}$")
_CHAT_RE = re.compile(r"^\[(?P<tag>[0-9A-Z]{4})\] (?P<text>.+)$", re.DOTALL)
CHAT_PREFIX_BYTES = TAG_LENGTH + 3  # "[" + tag + "]" + " "
CHAT_TEXT_MAX_BYTES = MESH_MESSAGE_MAX_BYTES - CHAT_PREFIX_BYTES  # 56


def new_tag() -> str:
    """Random 4-character message ID (36^4 = 1.6 million values).

    Uniqueness within one SOS is guaranteed by the creator (the app checks its
    own history; the dashboard uses a create-only Firestore write), not by luck.
    """
    return "".join(secrets.choice(TAG_ALPHABET) for _ in range(TAG_LENGTH))


def is_valid_tag(tag: str) -> bool:
    return isinstance(tag, str) and bool(_TAG_RE.match(tag))


@dataclass(frozen=True)
class ParsedChat:
    raw: str
    text: str
    tag: str | None  # None = untagged (older app, Gateway web form, dashboard.py)


def parse_chat(raw: str) -> ParsedChat:
    raw = raw if isinstance(raw, str) else ""
    m = _CHAT_RE.match(raw)
    if m:
        return ParsedChat(raw=raw, text=m.group("text"), tag=m.group("tag"))
    return ParsedChat(raw=raw, text=raw, tag=None)


def format_chat(tag: str, text: str) -> str:
    """Build "[TAG] text". Raises ValueError instead of silently cutting the
    user's words: the original text must be preserved exactly."""
    if not is_valid_tag(tag):
        raise ValueError(f"invalid message tag: {tag!r}")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("message text is empty")
    if utf8_len(text) > CHAT_TEXT_MAX_BYTES:
        raise ValueError(
            f"message is {utf8_len(text)} bytes; the mesh allows {CHAT_TEXT_MAX_BYTES}"
        )
    return f"[{tag}] {text}"


# ---------------------------------------------------------------- status lines

_STATUS_RE = re.compile(
    r"^#(?P<sos_id>[0-9A-F]{8}) ST(?P<version>\d{1,4}) (?P<status>[A-Z_]+)(?: (?P<note>.+))?$",
    re.DOTALL,
)


@dataclass(frozen=True)
class ParsedStatusLine:
    sos_id: str
    version: int
    status: str
    note: str | None


def parse_status_line(raw: str) -> ParsedStatusLine | None:
    """Returns None for anything that is not a status line (e.g. normal chat)."""
    from .schema import STATUSES  # local import keeps schema the single source

    if not isinstance(raw, str):
        return None
    m = _STATUS_RE.match(raw)
    if not m or m.group("status") not in STATUSES:
        return None
    return ParsedStatusLine(
        sos_id=m.group("sos_id"),
        version=int(m.group("version")),
        status=m.group("status"),
        note=m.group("note"),
    )


def format_status_line(sos_id: str, version: int, status: str, note: str | None = None) -> str:
    """Build a status line that always fits in 63 bytes.

    Only the optional note is shortened (with "..."); the full text stays in
    Firestore. SOS ID, version and status are never cut.
    """
    from .schema import STATUSES

    if not SOS_ID_RE.match(sos_id or ""):
        raise ValueError(f"invalid SOS ID: {sos_id!r}")
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status!r}")
    if not isinstance(version, int) or not 0 <= version <= 9999:
        raise ValueError(f"invalid status version: {version!r}")

    line = f"#{sos_id} ST{version} {status}"
    note = " ".join((note or "").split())  # one line, single spaces
    if note:
        room = MESH_MESSAGE_MAX_BYTES - utf8_len(line) - 1
        if utf8_len(note) > room:
            note = truncate_utf8(note, room - 3).rstrip() + "..."
        if room > 3 and note.strip(". "):
            line = f"{line} {note}"
    assert utf8_len(line) <= MESH_MESSAGE_MAX_BYTES
    return line
