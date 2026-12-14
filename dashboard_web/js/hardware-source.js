// Rescue Centre server mode (index.html?source=hardware): stands in for firebase.js
// (import map in index.html) and feeds the SAME dashboard pages with data from
// backend/live_server.py (FastAPI): real Node 4 packets, plus SOS that phones
// sent over the internet when its cloud sync is on. Works with no internet.
// Logins and every change: the server's API (hardware-actions.js).

export const EMULATOR = false;
export const HARDWARE = true;
export const auth = {};
export const db = {};

const POLL_MS = 2000;
let data = null;
let problem = null;
const watchers = new Set();
const date = (t) => (typeof t === 'number' ? new Date(t * 1000) : null);

// ------------------------------------------------------------------ data

function toRecord(r) {
  // Per-status time/by stamps (approvedAt, dispatchedAt, resolvedAt ...) come from the status history.
  const stamps = Object.fromEntries(Object.entries(r.stamps || {}).map(([k, v]) => [k, k.endsWith('At') ? date(v) : v]));
  return {
    ...r,
    ...stamps,
    deviceCreatedAt: date(r.deviceCreatedAt),
    firstSeenAt: date(r.firstSeenAt),
    location: r.location ? { ...r.location, at: date(r.location.at) } : null,
    liveLocation: r.liveLocation ? { ...r.liveLocation, at: date(r.liveLocation.at) } : null,
    mesh: r.viaMesh === false ? null : { receivedAtRescue: true, firstReceivedAt: date(r.firstSeenAt),
      lastSeenAt: date(r.lastSeenAt), sessionIds: r.sessionIds, messageIds: r.messageIds, routes: r.routes, route: null },
    app: r.app || null,
    rejectionReason: r.rescueStatus === 'REJECTED' ? r.reason : null,
  };
}

const withDates = (o, keys) => ({ ...o, ...Object.fromEntries(keys.map((k) => [k, date(o[k])])) });

function rows(ref) {
  const p = ref.path;
  if (ref.group === 'messages') {
    return data.messages.map((m) => ({ id: m.id, path: `sos_requests/${m.sosId}/messages/${m.id}`,
      parentId: m.sosId, value: { ...m, createdAt: date(m.createdAt) } }));
  }
  if (p === 'sos_requests') return data.records.map((r) => ({ id: r.sosId, path: `${p}/${r.sosId}`, value: toRecord(r) }));
  if (p === 'rescue_teams') return (data.teams || []).map((t) => ({ id: t.id, path: `${p}/${t.id}`, value: withDates(t, ['createdAt', 'updatedAt']) }));
  if (p === 'rescue_personnel') return (data.personnel || []).map((x) => ({ id: x.id, path: `${p}/${x.id}`, value: withDates(x, ['updatedAt']) }));
  if (p === 'rescue_assignments') {
    return (data.assignments || []).map((a) => ({ id: a.id, path: `${p}/${a.id}`, value: withDates(a, ['assignedAt', 'releasedAt']) }));
  }
  if (p === 'user_notifications') {
    return data.notices.map((n) => ({ id: n.sos_id, path: `${p}/${n.sos_id}`,
      value: { version: n.version, status: n.status, state: n.state, note: n.note, at: date(n.at) } }));
  }
  if (p === 'staff') {
    const names = Object.fromEntries(data.history.map((h) => [h.by_user, h.by_name]));
    return Object.entries(names).map(([id, displayName]) => ({ id, path: `${p}/${id}`, value: { displayName } }));
  }
  const hist = /^sos_requests\/([^/]+)\/status_history$/.exec(p);
  if (hist) {
    return data.history.filter((h) => h.sos_id === hist[1]).map((h) => ({ id: `v${h.version}`, path: `${p}/v${h.version}`,
      value: { version: h.version, previousStatus: h.previous, newStatus: h.status, changedBy: h.by_user,
        changedByName: h.by_name, changedAt: date(h.at), note: h.note } }));
  }
  const loc = /^sos_requests\/([^/]+)\/locations$/.exec(p);
  if (loc) {
    return (data.locations[loc[1]] || []).map((l) => ({ id: l.id, path: `${p}/${l.id}`, value: { ...l, at: date(l.at) } }));
  }
  return [];
}

function docValue(path) {
  if (path === 'nodes/node4') {
    const n = data.node4;
    return { nodeId: 'node4', lastPollOk: n.lastPollOk, lastError: n.lastError,
      lastSeenAt: date(n.lastSeenAt), updatedAt: date(n.lastPollAt) };
  }
  return null;
}

const asDoc = (r) => ({ id: r.id, data: () => r.value, exists: () => true,
  ref: { path: r.path, parent: { parent: { id: r.parentId } } } });

function deliver(w) {
  if (w.stopped) return;
  if (problem) w.onError?.({ code: problem });
  if (!data || problem) return;
  if (w.ref.isDoc) {
    const v = docValue(w.ref.path);
    w.next({ exists: () => !!v, data: () => v });
    return;
  }
  const docs = rows(w.ref).map(asDoc);
  const added = docs.filter((d) => !w.seen.has(d.ref.path));
  docs.forEach((d) => w.seen.add(d.ref.path));
  w.next({ docs, docChanges: () => added.map((doc) => ({ type: 'added', doc })) });
}

let timer = null;
export async function pollNow() {
  clearTimeout(timer);
  if (!me) return;
  try {
    const r = await fetch('/api/live/state', { cache: 'no-store' });
    if (r.status === 401) { setUser(null); return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    data = await r.json();
    problem = null;
  } catch (e) {
    problem = 'backend not answering - is live_server.py running?';
  }
  for (const w of [...watchers]) deliver(w);
  clearTimeout(timer);
  timer = setTimeout(pollNow, POLL_MS);
}

/** Send JSON to the local server (POST by default); throws an Error with a readable message. */
export async function api(path, body, method = 'POST') {
  let r;
  try {
    r = await fetch(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  } catch (e) {
    throw new Error('The local backend does not answer.');
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401 && me) setUser(null);
    const detail = Array.isArray(j.detail) ? j.detail.map((d) => d.msg).join('; ') : j.detail;
    throw new Error(typeof detail === 'string' && detail ? detail : `HTTP ${r.status}`);
  }
  return j;
}

export const hardwareStatus = () => ({ problem, node4: data?.node4 || null, nodes: data?.nodes || [],
  activity: data?.activity || [], cloud: data?.cloud || null, mode: data?.mode || 'local', conflicts: data?.conflicts || [] });

// ------------------------------------------------------------------ the parts of the Firebase API the dashboard uses

export const collection = (_db, ...parts) => ({ path: parts.join('/') });
export const collectionGroup = (_db, group) => ({ group, path: group });
export const doc = (_db, ...parts) => ({ path: parts.join('/'), isDoc: true });
export const query = (ref) => ref;
export const orderBy = () => null;
export const limit = () => null;
export const limitToLast = () => null;

export function onSnapshot(ref, next, onError) {
  const w = { ref, next, onError, seen: new Set(), stopped: false };
  watchers.add(w);
  queueMicrotask(() => deliver(w));
  return () => { w.stopped = true; watchers.delete(w); };
}

// ------------------------------------------------------------------ login (local accounts)

let me = null;
let onUser = null;
function setUser(user) {
  me = user;
  data = null;
  clearTimeout(timer);
  onUser?.(user ? { uid: user.username, email: user.username } : null);
  if (user) pollNow();
}
export function onAuthStateChanged(_auth, cb) {
  onUser = cb;
  fetch('/api/auth/me', { cache: 'no-store' }).then((r) => (r.ok ? r.json() : null)).catch(() => null).then(setUser);
}
export async function getDoc() {
  const v = { active: true, role: me?.role, displayName: me?.name };
  return { exists: () => !!me, data: () => v };
}
export async function signInWithEmailAndPassword(_auth, username, password) {
  setUser(await api('/api/auth/login', { username, password }));
}
export async function signOut() { await api('/api/auth/logout', {}).catch(() => {}); setUser(null); }

const readOnly = () => { throw new Error('Not available in the local hardware dashboard.'); };
export const writeBatch = readOnly;
export const runTransaction = async () => readOnly();
export const serverTimestamp = readOnly;
