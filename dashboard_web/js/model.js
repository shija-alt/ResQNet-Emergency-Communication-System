// ResQNet Rescue Centre dashboard - pure logic (no DOM, no Firebase).
// Unit-tested in dashboard_web/tests/model.test.js.
// TRANSITIONS / STAMPS must match backend/rescue_centre/schema.py and
// firestore.rules (checked by backend/tests/test_dashboard_consistency.py).

export const STATUS = {
  PENDING: { label: 'Pending Approval', step: 'SOS Received', tone: 'red' },
  APPROVED: { label: 'Confirmed', step: 'Confirmed', tone: 'amber' },
  REJECTED: { label: 'Rejected', step: 'Rejected', tone: 'grey' },
  TEAM_ASSIGNED: { label: 'Team Assigned', step: 'Team Assigned', tone: 'blue' },
  RESCUE_DISPATCHED: { label: 'Team Dispatched', step: 'Team Dispatched', tone: 'blue' },
  REACHED_LOCATION: { label: 'Team Reached Location', step: 'Team Reached Location', tone: 'blue' },
  RESCUE_IN_PROGRESS: { label: 'Rescue In Progress', step: 'Rescue In Progress', tone: 'blue' },
  RESOLVED: { label: 'Resolved', step: 'Rescue Completed', tone: 'green' },
  CANCELLED: { label: 'Cancelled', step: 'Cancelled', tone: 'grey' },
};

export const TRANSITIONS = /*JSON*/{
  "PENDING": ["APPROVED", "REJECTED", "CANCELLED"],
  "APPROVED": ["TEAM_ASSIGNED", "CANCELLED"],
  "TEAM_ASSIGNED": ["RESCUE_DISPATCHED", "CANCELLED"],
  "RESCUE_DISPATCHED": ["REACHED_LOCATION", "CANCELLED"],
  "REACHED_LOCATION": ["RESCUE_IN_PROGRESS", "CANCELLED"],
  "RESCUE_IN_PROGRESS": ["RESOLVED", "CANCELLED"],
  "REJECTED": [],
  "RESOLVED": [],
  "CANCELLED": []
}/*END*/;

// [timeField, byField] stamped on each status (TEAM_ASSIGNED has extra fields).
export const STAMPS = /*JSON*/{
  "APPROVED": ["approvedAt", "approvedBy"],
  "REJECTED": ["rejectedAt", "rejectedBy", "rejectionReason"],
  "TEAM_ASSIGNED": ["assignedAt", "assignedBy", "currentAssignmentId", "assignedTeam", "assignedPersonnelCount"],
  "RESCUE_DISPATCHED": ["dispatchedAt", "dispatchedBy"],
  "REACHED_LOCATION": ["reachedAt", "reachedBy"],
  "RESCUE_IN_PROGRESS": ["inProgressAt", "inProgressBy"],
  "RESOLVED": ["resolvedAt", "resolvedBy"],
  "CANCELLED": ["cancelledAt", "cancelledBy"]
}/*END*/;

export const TIMELINE = ['PENDING', 'APPROVED', 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED',
  'REACHED_LOCATION', 'RESCUE_IN_PROGRESS', 'RESOLVED'];

export const ACTIVE = ['TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 'REACHED_LOCATION', 'RESCUE_IN_PROGRESS'];
export const CLOSED = ['REJECTED', 'RESOLVED', 'CANCELLED'];

// The single "next step" button shown for an operation in progress.
export const NEXT_ACTION = {
  TEAM_ASSIGNED: { to: 'RESCUE_DISPATCHED', label: 'Mark Team Dispatched' },
  RESCUE_DISPATCHED: { to: 'REACHED_LOCATION', label: 'Mark Team Reached Location' },
  REACHED_LOCATION: { to: 'RESCUE_IN_PROGRESS', label: 'Mark Rescue In Progress' },
  RESCUE_IN_PROGRESS: { to: 'RESOLVED', label: 'Mark Rescue Completed' },
};

export const AVAILABILITY = ['AVAILABLE', 'ASSIGNED', 'BUSY', 'UNAVAILABLE'];
export const MANUAL_AVAILABILITY = ['AVAILABLE', 'BUSY', 'UNAVAILABLE'];
export const MAX_PERSONNEL = 8;
export const CHAT_MAX_BYTES = 56;   // 63-byte ESP-NOW field minus "[TAG] "
export const CATEGORY = { MEDICAL: 'Medical', FIRE: 'Fire', ACCIDENT: 'Accident', OTHER: 'Other' };

export const statusLabel = (s) => STATUS[s]?.label ?? (s || 'Unknown');
export const statusTone = (s) => STATUS[s]?.tone ?? 'grey';
export const isActive = (s) => ACTIVE.includes(s);
export const isClosed = (s) => CLOSED.includes(s);
export const canTransition = (from, to) => (TRANSITIONS[from] || []).includes(to);

// ------------------------------------------------------------------ time

export function toDate(v) {
  if (!v) return null;
  if (v instanceof Date) return Number.isNaN(v.getTime()) ? null : v;
  if (typeof v.toDate === 'function') return v.toDate();
  if (typeof v.seconds === 'number') return new Date(v.seconds * 1000);
  return null;
}
const pad = (n) => String(n).padStart(2, '0');
export function fmtDate(v) {
  const d = toDate(v);
  return d ? `${pad(d.getDate())}-${pad(d.getMonth() + 1)}-${d.getFullYear()}` : '—';
}
export function fmtTime(v) {
  const d = toDate(v);
  return d ? `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}` : '—';
}
export const fmtDateTime = (v) => (toDate(v) ? `${fmtDate(v)} ${fmtTime(v)}` : '—');
export function ago(v, now = new Date()) {
  const d = toDate(v);
  if (!d) return 'never';
  const s = Math.max(0, Math.round((now - d) / 1000));
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

// Best known time the SOS reached the Rescue Centre.
export const receivedAt = (r) => toDate(r?.mesh?.firstReceivedAt) || toDate(r?.firstSeenAt);

// ------------------------------------------------------------------ data display

export function fmtLocation(loc) {
  if (!loc || typeof loc.lat !== 'number' || typeof loc.lon !== 'number') return 'Location unavailable';
  return `${loc.lat.toFixed(5)}, ${loc.lon.toFixed(5)}`;
}
export const hasLocation = (loc) => !!loc && typeof loc.lat === 'number' && typeof loc.lon === 'number';

/** Battery from the SOS packet. Manually chosen test values are never shown as real. */
export function batteryInfo(b) {
  if (!b || typeof b.percent !== 'number') {
    return { text: 'Not reported', level: 'none', test: false, title: 'The SOS did not include a battery level' };
  }
  const level = b.percent <= 5 ? 'critical' : b.percent <= 15 ? 'low' : 'ok';
  return {
    text: `${b.percent}%`, level, test: !!b.isTest,
    title: b.isTest ? 'TEST value chosen manually on the phone - not a real battery reading'
      : level === 'critical' ? 'Critically low battery (5% or less)'
        : level === 'low' ? 'Low battery (15% or less)' : 'Battery level reported by the phone',
  };
}

export function decisionOf(r) {
  if (r.rescueStatus === 'PENDING') return 'Pending';
  if (r.rescueStatus === 'REJECTED') return 'Rejected';
  if (r.approvedAt || TIMELINE.indexOf(r.rescueStatus) >= 1) return 'Confirmed';
  if (r.rescueStatus === 'CANCELLED') return 'Cancelled before decision';
  return 'Pending';
}

// ------------------------------------------------------------------ overview

export function summarize(records) {
  const c = { total: 0, pending: 0, confirmed: 0, rejected: 0, active: 0, completed: 0, cancelled: 0 };
  for (const r of records) {
    c.total += 1;
    const s = r.rescueStatus;
    if (s === 'PENDING') c.pending += 1;
    else if (s === 'APPROVED') c.confirmed += 1;
    else if (s === 'REJECTED') c.rejected += 1;
    else if (isActive(s)) c.active += 1;
    else if (s === 'RESOLVED') c.completed += 1;
    else if (s === 'CANCELLED') c.cancelled += 1;
  }
  return c;
}

/**
 * Node 4 status as reported by the bridge (nodes/node4). Only real
 * observations: if the bridge itself stopped reporting, the state is "stale".
 */
export function nodeHealth(node4, now = new Date(), staleAfterSec = 120) {
  if (!node4) return { state: 'unknown', text: 'No report yet (bridge not running?)' };
  const updated = toDate(node4.updatedAt);
  if (!updated || (now - updated) / 1000 > staleAfterSec) {
    return { state: 'stale', text: `Bridge last reported ${ago(updated, now)} - status unknown` };
  }
  if (node4.lastPollOk) return { state: 'online', text: `Online - last seen ${ago(node4.lastSeenAt, now)}` };
  return { state: 'offline', text: `Not reachable${node4.lastError ? ` (${node4.lastError})` : ''}` };
}

// ------------------------------------------------------------------ history filters

export function filterHistory(records, f = {}) {
  const q = (f.q || '').trim().toUpperCase().replace(/^#/, '');
  const from = f.from ? new Date(`${f.from}T00:00:00`) : null;
  const to = f.to ? new Date(`${f.to}T23:59:59.999`) : null;
  return records.filter((r) => {
    if (q && !(r.sosId || '').includes(q)) return false;
    const t = receivedAt(r);
    if (from && (!t || t < from)) return false;
    if (to && (!t || t > to)) return false;
    if (f.status && r.rescueStatus !== f.status) return false;
    if (f.team && r.assignedTeam?.id !== f.team) return false;
    return true;
  });
}

// ------------------------------------------------------------------ messages

export function utf8Bytes(s) {
  return new TextEncoder().encode(s || '').length;
}

export function validateReply(text) {
  const t = (text || '').trim();
  if (!t) return 'Type a message first.';
  const n = utf8Bytes(t);
  if (n > CHAT_MAX_BYTES) return `Too long for the mesh: ${n} of ${CHAT_MAX_BYTES} bytes.`;
  return null;
}

const TAG_CHARS = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ';
export function newTag(taken = new Set(), random = Math.random) {
  for (let i = 0; i < 1000; i += 1) {
    let t = '';
    for (let j = 0; j < 4; j += 1) t += TAG_CHARS[Math.floor(random() * TAG_CHARS.length)];
    if (!taken.has(t)) return t;
  }
  throw new Error('no free message tag');
}

export const messageTime = (m) => toDate(m.createdAt) || toDate(m.clientCreatedAt);

export function senderLabel(m, staffNames = {}) {
  if (m.senderRole === 'rescue_centre') {
    return `Rescue Centre${m.senderName ? ` (${m.senderName})` : staffNames[m.senderUid] ? ` (${staffNames[m.senderUid]})` : ''}`;
  }
  const via = [m.viaApp && 'app', m.viaMesh && 'mesh'].filter(Boolean).join(' + ');
  return `User${via ? ` · via ${via}` : ''}`;
}

export const REPLY_STATE = {
  QUEUED: 'Waiting for the mesh sender',
  ACCEPTED_BY_RECEIVER: 'Sent - accepted by Node 4, waiting for the Gateway to confirm',
  REACHED_GATEWAY: 'Delivered to the Gateway (Node 1 confirmed) - not proof the phone read it',
  SESSION_UNAVAILABLE: 'Not sent: Node 4 no longer holds this session',
  FAILED: 'Failed - not confirmed by the Gateway, the mesh sender keeps retrying',
};

/** One conversation per SOS that has messages, newest first. */
export function conversations(messages, recordsById = {}) {
  const by = new Map();
  for (const m of messages) {
    if (!m.sosId) continue;
    const c = by.get(m.sosId) || { sosId: m.sosId, count: 0, unread: 0, last: null, lastAt: null };
    c.count += 1;
    if (m.senderRole === 'user' && m.readByStaff === false) c.unread += 1;
    const t = messageTime(m);
    if (!c.lastAt || (t && t > c.lastAt)) { c.last = m; c.lastAt = t; }
    by.set(m.sosId, c);
  }
  return [...by.values()].map((c) => {
    const r = recordsById[c.sosId];
    return { ...c, deviceId: r?.meshUserId || '—', status: r?.rescueStatus || 'UNKNOWN',
      closed: isClosed(r?.rescueStatus) };
  }).sort((a, b) => (b.lastAt?.getTime() || 0) - (a.lastAt?.getTime() || 0));
}

export const sortMessages = (ms) => [...ms].sort(
  (a, b) => (messageTime(a)?.getTime() || 0) - (messageTime(b)?.getTime() || 0));

// ------------------------------------------------------------------ personnel / teams

export function validatePersonnel(p, { isNew = true, existingIds = new Set() } = {}) {
  const e = {};
  if (isNew) {
    if (!/^[A-Za-z0-9_-]{1,40}$/.test(p.id || '')) e.id = 'Use 1-40 letters, digits, - or _';
    else if (existingIds.has(p.id)) e.id = 'This Personnel ID already exists';
  }
  if (!(p.name || '').trim() || p.name.length > 60) e.name = 'Name is required (max 60)';
  if (!/^[+0-9 ()-]{3,20}$/.test(p.phone || '')) e.phone = 'Contact number: digits, +, spaces, () or -';
  if (!(p.role || '').trim() || p.role.length > 40) e.role = 'Role is required (max 40)';
  if (!MANUAL_AVAILABILITY.includes(p.availability) && !(p.availability === 'ASSIGNED' && !isNew)) {
    e.availability = 'Choose Available, Busy or Unavailable';
  }
  return e;
}

export function teamIdFromName(name) {
  return (name || '').trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
}

/** Personnel that may be ticked in the Assign Team popup. */
export function assignable(personnel) {
  return personnel.filter((p) => p.availability === 'AVAILABLE');
}
