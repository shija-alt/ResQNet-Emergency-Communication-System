// SOS details popup + the Confirm / Reject / Assign Team / status dialogs.
import * as act from './actions.js';
import { HARDWARE } from './firebase.js';
import {
  CATEGORY, MAX_PERSONNEL, NEXT_ACTION, REPLY_STATE, STAMPS, STATUS, TIMELINE, ago, fmtDateTime, fmtLocation,
  hasLocation, isActive, isClosed, receivedAt, sortMessages, senderLabel, statusLabel, toDate,
} from './model.js';
import { isOperator, listenSub, onChange, state } from './store.js';
import {
  badge, batteryBadge, confirmDialog, el, errorText, field, fill, openModal, statusBadge, table, toast,
} from './ui.js';

export const routeText = (r) => ({ main: 'Node 1 → Node 2 → Node 4', alt: 'Node 1 → Node 3 → Node 4' }[r] || r);
const who = (uid) => (uid ? state.staffNames[uid] || uid : '—');

function kv(label, ...value) {
  return el('div', { class: 'kv' }, el('span', { class: 'k' }, label), el('span', { class: 'v' }, ...value));
}

function timeline(rec, history) {
  const reached = TIMELINE.indexOf(rec.rescueStatus);
  const stampOf = (s) => (s === 'PENDING' ? receivedAt(rec) : toDate(rec[STAMPS[s]?.[0]]));
  const steps = TIMELINE.map((s, i) => {
    const done = reached >= i;
    return el('li', { class: `step ${done ? 'done' : ''} ${rec.rescueStatus === s ? 'current' : ''}` },
      el('span', { class: 'dot' }), el('span', { class: 'label' }, STATUS[s].step),
      el('span', { class: 'time' }, done ? fmtDateTime(stampOf(s)) : ''));
  });
  const end = ['REJECTED', 'CANCELLED'].includes(rec.rescueStatus)
    ? el('li', { class: 'step done current stop' }, el('span', { class: 'dot' }),
      el('span', { class: 'label' }, statusLabel(rec.rescueStatus)),
      el('span', { class: 'time' }, fmtDateTime(rec.rejectedAt || rec.cancelledAt)))
    : null;
  const log = history === null ? el('p', { class: 'muted' }, 'Loading status changes…')
    : table([
      { title: 'Time', cell: (h) => fmtDateTime(h.changedAt) },
      { title: 'Previous', cell: (h) => (h.previousStatus ? statusLabel(h.previousStatus) : '—') },
      { title: 'New status', cell: (h) => statusBadge(h.newStatus) },
      { title: 'Staff', cell: (h) => h.changedByName || who(h.changedBy) },
      { title: 'Note', cell: (h) => h.note || '' },
    ], history, { empty: 'No status changes yet (SOS received, waiting for a decision).' });
  return el('div', {}, el('ol', { class: 'timeline', 'data-testid': 'timeline' }, steps, end),
    el('h3', {}, 'Complete status-change log'), log);
}

function assignmentOf(rec) {
  return rec.currentAssignmentId ? state.assignments.find((a) => a.id === rec.currentAssignmentId) : null;
}

function conversationBlock(rec) {
  const msgs = sortMessages(state.messages.filter((m) => m.sosId === rec.sosId));
  if (!msgs.length) return el('p', { class: 'muted' }, 'No messages for this SOS.');
  return el('div', { class: 'thread compact' }, msgs.map((m) => el('div', { class: `msg ${m.senderRole === 'rescue_centre' ? 'out' : 'in'}` },
    el('div', { class: 'meta' }, senderLabel(m, state.staffNames), ' · ', fmtDateTime(m.createdAt || m.clientCreatedAt)),
    el('div', { class: 'text' }, m.text))));
}

/** Full record: used by Incoming SOS "View" and Emergency History "View". */
export function openSosDetails(sosId, { full = false } = {}) {
  let history = null;
  const unsubHist = listenSub(sosId, 'status_history', (rows) => { history = rows; render(); }, 'version');
  const modal = openModal({ title: `SOS #${sosId}`, wide: true, testid: 'sos-details' });
  const unsub = onChange(() => render());
  const close = modal.close;
  modal.close = () => { unsub(); unsubHist(); close(); };
  modal.element.querySelector('.icon-btn').onclick = () => modal.close();

  function render() {
    if (!document.body.contains(modal.element)) { unsub(); unsubHist(); return; }
    const rec = state.byId[sosId];
    if (!rec) { modal.setBody(el('p', {}, 'Loading…')); modal.setActions([]); return; }
    const a = assignmentOf(rec);
    const notify = state.notifications[sosId];
    const sessions = rec.mesh?.sessionIds || [];
    modal.setBody(el('div', { class: 'details' },
      el('div', { class: 'details-head' }, statusBadge(rec.rescueStatus),
        badge(CATEGORY[rec.category] || rec.category || 'Unknown type', 'muted'),
        rec.simulated ? badge('DEMO', 'test', 'Sent from the app\'s Judge Demo mode') : null),
      el('div', { class: 'grid2' },
        el('section', {}, el('h3', {}, 'SOS information'),
          kv('SOS ID', rec.sosId),
          kv('Device ID', rec.meshUserId || '—'),
          kv('Received at Rescue Centre', fmtDateTime(receivedAt(rec))),
          kv('Phone time in SOS', fmtDateTime(rec.deviceCreatedAt)),
          kv('Emergency', CATEGORY[rec.category] || '—'),
          kv('Battery', batteryBadge(rec.battery)),
          kv('User location', fmtLocation(rec.location)),
          hasLocation(rec.location) ? kv('Latitude / Longitude', `${rec.location.lat} / ${rec.location.lon}`) : null,
          rec.liveLocation ? kv('Latest live location', `${fmtLocation(rec.liveLocation)} · updated ${ago(rec.liveLocation.at)}`) : null,
          kv('Original packet text', el('code', {}, rec.meshMessage || '—'))),
        el('section', {}, el('h3', {}, 'Message delivery'),
          kv('Received over ESP32 mesh', rec.mesh?.receivedAtRescue ? 'Yes (Node 4)' : 'No'),
          kv('Gateway sessions', sessions.length ? sessions.join(', ') : '—'),
          rec.mesh?.messageIds ? kv('Message ID', rec.mesh.messageIds.join(', ')) : null,
          kv('Relay route', rec.mesh?.routes?.length ? rec.mesh.routes.map(routeText).join(', ') : 'Not reported by the firmware'),
          HARDWARE ? kv('Initial message', rec.initialMessage || 'None yet') : null,
          HARDWARE && rec.blockedMessages ? kv('Not accepted', `${rec.blockedMessages} message(s) sent while chat was locked`) : null,
          kv('Received over the internet (phone app)', rec.app ? `Yes · Gateway ACK: ${rec.app.gatewayAck || '—'}` : 'No'),
          rec.appMismatch ? kv('Warning', 'An internet copy used this SOS ID but its SOS text does not match the radio '
            + 'packet. It was NOT merged into this SOS (possible misuse of the ID).') : null,
          kv('Last status sent to user', notify
            ? `${statusLabel(notify.status)} · ${REPLY_STATE[notify.state] || notify.state} · ${fmtDateTime(notify.at)}`
            : 'Not yet (mesh sender not running or nothing to send)'),
          el('h3', {}, 'Decision'),
          kv('Request decision', rec.rescueStatus === 'PENDING' ? 'Pending' : rec.rejectedAt ? 'Rejected' : rec.approvedAt ? 'Confirmed' : '—'),
          rec.approvedAt ? kv('Confirmed by', `${who(rec.approvedBy)} · ${fmtDateTime(rec.approvedAt)}`) : null,
          rec.rejectedAt ? kv('Rejected by', `${who(rec.rejectedBy)} · ${fmtDateTime(rec.rejectedAt)}`) : null,
          rec.rejectionReason ? kv('Rejection reason', rec.rejectionReason) : null,
          el('h3', {}, 'Rescue team'),
          a || rec.assignedTeam ? el('div', {},
            kv('Assigned team', rec.assignedTeam?.name || a?.teamName || '—'),
            kv('Assigned at', `${fmtDateTime(rec.assignedAt)} by ${who(rec.assignedBy)}`),
            a ? kv('Personnel', el('ul', { class: 'plain' }, (a.personnel || []).map((p) => el('li', {}, `${p.name} · ${p.role || ''} · ${p.phone}`)))) : null,
            a ? kv('Assignment', a.status === 'ACTIVE' ? 'Active' : `Released ${fmtDateTime(a.releasedAt)}`) : null)
            : el('p', { class: 'muted' }, 'No team assigned.'))),
      el('h3', {}, 'Operation timeline'), timeline(rec, history),
      full ? el('div', {}, el('h3', {}, 'Complete conversation'), conversationBlock(rec)) : null));
    modal.setActions(actionsFor(rec, modal));
  }
  render();
  return modal;
}

function actionsFor(rec, modal) {
  const list = [{ label: 'Close', close: true, testid: 'close' }];
  if (!isOperator() || isClosed(rec.rescueStatus)) return list;
  if (HARDWARE && !rec.hasSosId) return list;   // no SOS ID: the phone could not be told
  if (rec.rescueStatus === 'PENDING') {
    list.push({ label: 'Reject', tone: 'danger', testid: 'reject', onClick: () => openReject(rec) });
    list.push({ label: 'Confirm', tone: 'primary', testid: 'confirm', onClick: () => doConfirm(rec) });
  } else if (rec.rescueStatus === 'APPROVED') {
    list.push({ label: 'Cancel SOS', tone: 'secondary', testid: 'cancel-op', onClick: () => doAdvance(rec, 'CANCELLED') });
    list.push({ label: 'Assign Rescue Team', tone: 'primary', testid: 'assign', onClick: () => openAssign(rec) });
  } else if (isActive(rec.rescueStatus)) {
    const next = NEXT_ACTION[rec.rescueStatus];
    list.push({ label: 'Cancel operation', tone: 'secondary', testid: 'cancel-op', onClick: () => doAdvance(rec, 'CANCELLED') });
    list.push({ label: next.label, tone: 'primary', testid: 'next-step', onClick: () => doAdvance(rec, next.to) });
  }
  return list;
}

// ------------------------------------------------------------------ confirm / reject

export async function doConfirm(rec) {
  const ok = await confirmDialog({
    title: 'Confirm SOS request', testid: 'confirm-dialog', okLabel: 'Confirm SOS',
    message: `Confirm SOS #${rec.sosId} from ${rec.meshUserId || 'unknown device'}? `
      + (HARDWARE ? 'The user is told through the ESP32 mesh and can then chat. ' : '') + 'You will then assign a rescue team.',
  });
  if (!ok) return;
  try {
    await act.confirmSos(state.me, rec);
    toast(`SOS #${rec.sosId} confirmed.`, 'success');
    openAssign({ ...rec, rescueStatus: 'APPROVED', statusVersion: (rec.statusVersion || 0) + 1 });
  } catch (e) { toast(errorText(e), 'error', 10000); }
}

export function openReject(rec) {
  const reason = el('textarea', { rows: 3, maxlength: 500, 'data-testid': 'reject-reason',
    placeholder: 'Why is this request rejected? (saved permanently, shown in history)' });
  const err = el('small', { class: 'error' });
  openModal({
    title: `Reject SOS #${rec.sosId}`, testid: 'reject-dialog',
    body: el('div', {}, el('p', {}, 'The request stays in Emergency History permanently.'),
      field(HARDWARE ? 'Rejection reason (optional)' : 'Rejection reason', reason), err),
    actions: [
      { label: 'Cancel', close: true, testid: 'cancel' },
      { label: 'Confirm Rejection', tone: 'danger', testid: 'confirm-reject', onClick: async (close) => {
        try {
          await act.rejectSos(state.me, rec, reason.value);
          close();
          toast(`SOS #${rec.sosId} rejected.`, 'success');
        } catch (e) { err.textContent = e.code ? errorText(e) : e.message; }
      } },
    ],
  });
  reason.focus();
}

// ------------------------------------------------------------------ assign team

export function openAssign(rec) {
  const teams = state.teams.filter((t) => t.active);
  const selected = new Set();
  const teamSel = el('select', { 'data-testid': 'team-select' },
    el('option', { value: '' }, '— Select rescue team —'),
    teams.map((t) => el('option', { value: t.id }, t.name)));
  const listBox = el('div', { class: 'people' });
  const counter = el('span', { class: 'muted' });
  const err = el('small', { class: 'error', 'data-testid': 'assign-error' });

  function renderPeople() {
    const teamId = teamSel.value;
    const people = [...state.personnel].sort((a, b) => (b.teamId === teamId) - (a.teamId === teamId)
      || (a.availability !== 'AVAILABLE') - (b.availability !== 'AVAILABLE') || a.name.localeCompare(b.name));
    fill(listBox, table([
      { title: '', cell: (p) => el('input', { type: 'checkbox', disabled: p.availability !== 'AVAILABLE',
        checked: selected.has(p.id), 'data-testid': `pick-${p.id}`,
        title: p.availability === 'AVAILABLE' ? 'Select' : `Cannot assign: ${p.availability}`,
        onchange: (e) => { if (e.target.checked) selected.add(p.id); else selected.delete(p.id); update(); } }) },
      { title: 'Name', cell: (p) => p.name },
      { title: 'Role', cell: (p) => p.role },
      { title: 'Contact', cell: (p) => p.phone },
      { title: 'Team', cell: (p) => state.teams.find((t) => t.id === p.teamId)?.name || '—' },
      { title: 'Availability', cell: (p) => badge(p.availability, p.availability === 'AVAILABLE' ? 'green' : 'grey') },
    ], people, { empty: 'No rescue personnel yet. Add them on the Rescue Team page.' }));
  }
  function update() {
    counter.textContent = `${selected.size} selected (max ${MAX_PERSONNEL})`;
  }
  teamSel.addEventListener('change', renderPeople);
  renderPeople();
  update();

  openModal({
    title: 'Assign Rescue Team', wide: true, testid: 'assign-dialog',
    body: el('div', {},
      el('div', { class: 'grid2' }, kv('SOS ID', rec.sosId), kv('Emergency location', fmtLocation(rec.location))),
      field('Rescue team', teamSel),
      teams.length ? null : el('p', { class: 'error' }, 'No active rescue team. Create one on the Rescue Team page.'),
      el('h3', {}, 'Personnel ', counter), listBox,
      el('p', { class: 'muted' }, 'Only AVAILABLE personnel can be selected. Assigned, Busy and Unavailable people are shown but locked.'),
      err),
    actions: [
      { label: 'Later', close: true, testid: 'cancel' },
      { label: 'ASSIGN TEAM', tone: 'primary', testid: 'assign-team', onClick: async (close) => {
        err.textContent = '';
        const team = state.teams.find((t) => t.id === teamSel.value);
        const people = state.personnel.filter((p) => selected.has(p.id));
        const fresh = state.byId[rec.sosId] || rec;
        try {
          await act.assignTeam(state.me, fresh.rescueStatus === 'APPROVED' ? fresh : rec, team, people);
          close();
          toast(`${team.name} assigned to SOS #${rec.sosId}.`, 'success');
        } catch (e) { err.textContent = e.code ? errorText(e) : e.message; }
      } },
    ],
  });
}

// ------------------------------------------------------------------ operation steps

export async function doAdvance(rec, to) {
  const a = assignmentOf(rec);
  const assigned = a ? state.personnel.filter((p) => p.currentAssignmentId === a.id) : [];
  const release = el('input', { type: 'checkbox', checked: true, 'data-testid': 'release-personnel' });
  const closing = to === 'RESOLVED' || to === 'CANCELLED';
  const extra = closing && assigned.length
    ? el('label', { class: 'check' }, release,
      ` Release ${assigned.length} assigned personnel (${assigned.map((p) => p.name).join(', ')}) to Available`)
    : null;
  const msg = to === 'RESOLVED'
    ? `Mark the rescue for SOS #${rec.sosId} as completed? The SOS becomes RESOLVED, the user's chat is cleared on the phone, and all records stay in Emergency History.`
    : to === 'CANCELLED' ? `Cancel SOS #${rec.sosId}? This cannot be undone; the record stays in history.`
      : `Change SOS #${rec.sosId} from "${statusLabel(rec.rescueStatus)}" to "${statusLabel(to)}"?`;
  const ok = await confirmDialog({ title: statusLabel(to), message: msg, extra, testid: 'status-dialog',
    okLabel: to === 'CANCELLED' ? 'Cancel SOS' : 'Confirm', tone: to === 'CANCELLED' ? 'danger' : 'primary' });
  if (!ok) return;
  try {
    await act.changeStatus(state.me, rec, to, { release: !!extra && release.checked, assignment: a, personnel: assigned });
    toast(`SOS #${rec.sosId}: ${statusLabel(to)}.`, 'success');
  } catch (e) { toast(errorText(e), 'error', 10000); }
}
