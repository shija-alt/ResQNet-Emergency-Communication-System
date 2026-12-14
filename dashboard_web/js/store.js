// Live Firestore data for the dashboard (real-time listeners, no polling).
import { collection, collectionGroup, db, doc, limit, limitToLast, onSnapshot, orderBy, query } from './firebase.js';

export const state = {
  me: null,            // { uid, email, name, role }
  showDemo: false,
  records: [],         // sos_requests, newest first
  byId: {},
  reports: [],         // sos_reports (phone copies, only when the phone had internet)
  node4: null,
  teams: [],
  personnel: [],
  assignments: [],
  messages: [],        // all conversations (staff keep them permanently)
  staffNames: {},
  notifications: {},   // user_notifications: last status line handed to Node 4
  loaded: {},
  errors: {},
};

const subs = new Set();
export function onChange(fn) { subs.add(fn); return () => subs.delete(fn); }
function emit(key) { for (const fn of [...subs]) { try { fn(key); } catch (e) { console.error(e); } } }

export const visibleRecords = () => state.records.filter((r) => state.showDemo || !r.simulated);
export const isOperator = () => state.me?.role === 'operator';

const unsubs = [];
const withId = (d) => ({ id: d.id, ...d.data() });

function listen(key, ref, apply, onAdded) {
  let first = true;
  unsubs.push(onSnapshot(ref, (snap) => {
    apply(snap);
    if (!first && onAdded) {
      for (const ch of snap.docChanges()) if (ch.type === 'added') onAdded(ch.doc);
    }
    first = false;
    state.loaded[key] = true;
    delete state.errors[key];
    emit(key);
  }, (err) => {
    console.error(key, err);
    state.errors[key] = err.code || err.message;
    emit(key);
  }));
}

export function start({ onNewSos, onNewMessage } = {}) {
  listen('records', query(collection(db, 'sos_requests'), orderBy('firstSeenAt', 'desc')), (snap) => {
    state.records = snap.docs.map(withId);
    state.byId = Object.fromEntries(state.records.map((r) => [r.id, r]));
  }, (d) => {
    const r = withId(d);
    if (r.rescueStatus === 'PENDING' && onNewSos) onNewSos(r);
  });

  listen('reports', collection(db, 'sos_reports'), (snap) => { state.reports = snap.docs.map(withId); });

  listen('node4', doc(db, 'nodes', 'node4'), (snap) => { state.node4 = snap.exists() ? snap.data() : null; });

  listen('teams', query(collection(db, 'rescue_teams'), orderBy('name')),
    (snap) => { state.teams = snap.docs.map(withId); });
  listen('personnel', query(collection(db, 'rescue_personnel'), orderBy('name')),
    (snap) => { state.personnel = snap.docs.map(withId); });
  listen('assignments', query(collection(db, 'rescue_assignments'), orderBy('assignedAt', 'desc'), limit(500)),
    (snap) => { state.assignments = snap.docs.map(withId); });

  listen('messages', collectionGroup(db, 'messages'), (snap) => {
    state.messages = snap.docs.map((d) => ({ id: d.id, path: d.ref.path, sosId: d.ref.parent.parent.id,
      ...d.data() }));
  }, (d) => {
    const m = d.data();
    if (m.senderRole === 'user' && onNewMessage) onNewMessage({ ...m, sosId: d.ref.parent.parent.id });
  });

  listen('staff', collection(db, 'staff'), (snap) => {
    state.staffNames = Object.fromEntries(snap.docs.map((d) => [d.id, d.data().displayName || d.id]));
  });

  listen('notifications', collection(db, 'user_notifications'), (snap) => {
    state.notifications = Object.fromEntries(snap.docs.map((d) => [d.id, d.data()]));
  });
}

export function stop() {
  while (unsubs.length) unsubs.pop()();
}

/** Listen to one SOS's sub-collection (status history, GPS trail). */
export function listenSub(sosId, sub, cb, order = 'changedAt', max = 200) {
  return onSnapshot(query(collection(db, 'sos_requests', sosId, sub), orderBy(order), limitToLast(max)),   // newest entries, oldest first
    (snap) => cb(snap.docs.map(withId)), (err) => cb(null, err));
}
