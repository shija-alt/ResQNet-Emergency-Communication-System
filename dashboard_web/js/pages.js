// The seven sidebar pages. mount(root) builds the page once and returns an
// update() that re-renders data when Firestore changes, plus an optional dispose().
import * as act from './actions.js';
import { HARDWARE, hardwareStatus } from './firebase.js';
import { doConfirm, openAssign, openReject, openSosDetails, routeText } from './details.js';
import {
  CATEGORY, CHAT_MAX_BYTES, MANUAL_AVAILABILITY, REPLY_STATE, STATUS, ago, conversations, decisionOf,
  filterHistory, fmtDate, fmtDateTime, fmtLocation, fmtTime, hasLocation, isActive, isClosed,
  nodeHealth, receivedAt, senderLabel, sortMessages, statusLabel, summarize, toDate,
  utf8Bytes, validatePersonnel, validateReply,
} from './model.js';
import { isOperator, listenSub, state, visibleRecords } from './store.js';
import {
  badge, batteryBadge, el, errorText, field, fill, openModal, statusBadge, table, toast,
} from './ui.js';

const sosLink = (id) => el('a', { href: '#', class: 'sos-id', onclick: (e) => { e.preventDefault(); openSosDetails(id); } }, `#${id}`);
const viewBtn = (id, full = false) => el('button', { class: 'btn small secondary', 'data-testid': `view-${id}`,
  onclick: () => openSosDetails(id, { full }) }, full ? 'View Full History' : 'View');
const highlight = new Set();   // new SOS IDs highlighted until viewed
export const markNew = (id) => { highlight.add(id); setTimeout(() => highlight.delete(id), 120000); };

function card(title, value, tone, sub, testid) {
  return el('div', { class: `card ${tone || ''}`, 'data-testid': testid },
    el('div', { class: 'card-title' }, title),
    el('div', { class: `card-value ${typeof value === 'number' ? '' : 'text'}` }, String(value)),
    sub ? el('div', { class: 'card-sub' }, sub) : null);
}

const sosColumns = (extra = []) => [
  { title: 'SOS ID', cell: (r) => sosLink(r.sosId) },
  { title: 'Received', cell: (r) => fmtDateTime(receivedAt(r)) },
  { title: 'Device ID', cell: (r) => r.meshUserId || '—' },
  { title: 'Location', cell: (r) => (hasLocation(r.location) ? fmtLocation(r.location) : el('span', { class: 'muted' }, 'Location unavailable')) },
  { title: 'Status', cell: (r) => el('span', {}, statusBadge(r.rescueStatus), r.simulated ? badge('DEMO', 'test') : null) },
  ...extra,
];

// Extra columns in live hardware mode: exactly what Node 4 reported.
const hardwareColumns = () => (HARDWARE ? [
  { title: 'Emergency', cell: (r) => CATEGORY[r.category] || 'Unknown' },
  { title: 'Initial message', cell: (r) => r.initialMessage || el('span', { class: 'muted' }, 'None yet') },
  { title: 'Message ID', cell: (r) => (r.mesh?.messageIds || []).join(', ') },
  { title: 'Session', cell: (r) => (r.mesh?.sessionIds || []).join(', ') },
  { title: 'Route', cell: (r) => (r.mesh?.routes || []).map((x) => (x === 'main' ? 'Node 2' : 'Node 3')).join(', ') || el('span', { class: 'muted' }, 'Not reported') },
  { title: 'Live location', cell: (r) => (r.liveLocation
    ? el('span', {}, fmtLocation(r.liveLocation), el('br'), badge(`updated ${ago(r.liveLocation.at)}`,
      Date.now() - r.liveLocation.at < 30000 ? 'green' : 'amber'))
    : el('span', { class: 'muted' }, 'None received')) },
] : []);

// ====================================================================== Overview

function nodeCard() {
  const n = { online: 0, offline: 0, unknown: 0 };
  hardwareStatus().nodes.forEach((x) => { n[x.state] += 1; });
  return card('ESP32 Nodes', `${n.online} online`, n.offline ? 'red' : n.online ? 'green' : '', `${n.offline} offline · ${n.unknown} unknown`, 'card-nodes');
}

export function overview(root) {
  const cards = el('div', { class: 'cards' });
  const recent = el('div');
  root.append(el('h1', {}, 'Overview'), cards, el('h2', {}, 'Recent SOS Requests'), recent);
  return () => {
    const recs = visibleRecords();
    const c = summarize(recs);
    const h = nodeHealth(state.node4);
    fill(cards, 
      card('Total SOS Requests', c.total, '', 'all time, never deleted', 'card-total'),
      card('Pending Requests', c.pending, c.pending ? 'red' : '', 'waiting for a decision', 'card-pending'),
      card('Confirmed Requests', c.confirmed, c.confirmed ? 'amber' : '', 'confirmed, team not yet assigned', 'card-confirmed'),
      card('Rejected Requests', c.rejected, '', '', 'card-rejected'),
      card('Active Rescue Operations', c.active, c.active ? 'blue' : '', 'team assigned → in progress', 'card-active'),
      card('Completed Rescues', c.completed, c.completed ? 'green' : '', '', 'card-completed'),
      HARDWARE ? nodeCard() : card('ESP32 Nodes Online', h.state === 'online' ? '1 of 4' : '0 of 4', h.state === 'online' ? 'green' : 'red',
        'Only Node 4 can be observed; Nodes 1-3 send no heartbeat', 'card-nodes'),
      card('Network Health', { online: 'Receiver reachable', offline: 'Receiver unreachable',
        stale: 'Unknown', unknown: 'No data' }[h.state], h.state === 'online' ? 'green' : 'red', h.text, 'card-health'));
    fill(recent, table(sosColumns([{ title: 'Action', cell: (r) => viewBtn(r.sosId) }]),
      recs.slice(0, 10), { empty: 'No SOS requests received yet.',
        rowAttrs: (r) => ({ class: highlight.has(r.sosId) ? 'new-row' : '' }) }));
  };
}

// ====================================================================== Incoming SOS

export function incoming(root) {
  const box = el('div');
  root.append(el('h1', {}, 'Incoming SOS Alerts'),
    el('p', { class: 'muted' }, HARDWARE
      ? 'Real packets from Node 4 (and SOS sent over the internet), updated every 2 seconds. Confirm first, then assign a rescue team. Before approval the user can send one message only.'
      : 'New requests appear automatically. Confirm first, then assign a rescue team.'), box);
  return () => {
    const recs = visibleRecords().filter((r) => r.rescueStatus === 'PENDING' || r.rescueStatus === 'APPROVED');
    const actions = {
      title: 'Actions',
      cell: (r) => el('div', { class: 'actions' }, viewBtn(r.sosId),
        isOperator() && r.rescueStatus === 'PENDING' && (!HARDWARE || r.hasSosId) ? [
          el('button', { class: 'btn small primary', 'data-testid': `confirm-${r.sosId}`, onclick: () => doConfirm(r) }, 'Confirm'),
          el('button', { class: 'btn small danger', 'data-testid': `reject-${r.sosId}`, onclick: () => openReject(r) }, 'Reject')] : null,
        isOperator() && r.rescueStatus === 'APPROVED'
          ? el('button', { class: 'btn small primary', 'data-testid': `assign-${r.sosId}`, onclick: () => openAssign(r) }, 'Assign Team') : null),
    };
    fill(box, table(sosColumns([...hardwareColumns(), { title: 'Battery', cell: (r) => batteryBadge(r.battery) }, actions]),
      recs, { empty: 'No incoming SOS requests.',
        rowAttrs: (r) => ({ class: highlight.has(r.sosId) ? 'new-row' : '', 'data-testid': `row-${r.sosId}` }) }));
  };
}

// ====================================================================== Live map

export function liveMap(root) {
  const mapDiv = el('div', { id: 'map', class: 'map' });
  const info = el('div', { class: 'panel', 'data-testid': 'map-info' }, el('p', { class: 'muted' }, 'Click an SOS marker to see its details.'));
  const noLoc = el('div');
  root.append(el('h1', {}, 'Live Emergency Map'),
    el('div', { class: 'map-layout' }, mapDiv, el('div', {}, el('h2', {}, 'Selected emergency'), info,
      el('h2', {}, 'SOS without location'), noLoc)),
    el('p', { class: 'muted' }, 'Positions are real GPS fixes from the SOS packet and the phone\'s location updates. '
      + 'ESP32 node positions are not reported by the firmware, so they are not drawn. Map tiles need internet.'));

  let map = null;
  const markers = new Map();
  const trails = new Map();   // sosId -> {unsub, points, line}
  if (window.L) {
    map = window.L.map(mapDiv).setView([20.59, 78.96], 5);
    window.L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
      { maxZoom: 19, attribution: '© OpenStreetMap contributors' }).addTo(map);
  } else {
    mapDiv.append(el('p', { class: 'error' }, 'Map library could not be loaded (no internet?). Coordinates are still listed.'));
  }
  let fitted = false;
  let selectedId = null;

  function select(r, pos) {
    selectedId = r.sosId;
    fill(info, 
      el('div', { class: 'kv' }, el('span', { class: 'k' }, 'SOS ID'), el('span', { class: 'v' }, sosLink(r.sosId))),
      ...[['Device ID', r.meshUserId || '—'], ['Latitude', pos.lat.toFixed(6)], ['Longitude', pos.lon.toFixed(6)],
        ['Position from', pos.from], ['Received', fmtDateTime(receivedAt(r))]]
        .map(([k, v]) => el('div', { class: 'kv' }, el('span', { class: 'k' }, k), el('span', { class: 'v' }, v))),
      el('div', { class: 'kv' }, el('span', { class: 'k' }, 'Status'), el('span', { class: 'v' }, statusBadge(r.rescueStatus))));
  }

  function latestPos(r) {
    const t = trails.get(r.sosId);
    const last = t?.points?.[t.points.length - 1];
    if (last) return { lat: last.lat, lon: last.lon, from: `live location ${ago(last.at)}` };
    if (hasLocation(r.location)) return { lat: r.location.lat, lon: r.location.lon, from: 'SOS packet' };
    return null;
  }

  function update() {
    const recs = visibleRecords().filter((r) => !isClosed(r.rescueStatus));
    const ids = new Set(recs.map((r) => r.sosId));
    for (const [id, t] of trails) if (!ids.has(id)) { t.unsub(); t.line?.remove(); trails.delete(id); }
    for (const r of recs) {
      if (!trails.has(r.sosId)) {
        const t = { points: [], line: null, unsub: null };
        trails.set(r.sosId, t);
        t.unsub = listenSub(r.sosId, 'locations', (rows) => {
          t.points = (rows || []).map((p) => ({ lat: p.lat, lon: p.lon, at: toDate(p.at) }));
          drawTrail(r.sosId);
          update();
        }, 'at', 300);
      }
    }
    const without = [];
    for (const r of recs) {
      const pos = latestPos(r);
      if (!pos) { without.push(r); continue; }
      if (!map) continue;
      let m = markers.get(r.sosId);
      if (!m) {
        m = window.L.circleMarker([pos.lat, pos.lon], { radius: 9, weight: 2, color: '#fff', fillOpacity: 0.95 }).addTo(map);
        markers.set(r.sosId, m);
      }
      m.setLatLng([pos.lat, pos.lon]);
      m.setStyle({ fillColor: r.rescueStatus === 'PENDING' ? '#c62828' : isActive(r.rescueStatus) ? '#1565c0' : '#ef8f00' });
      m.off('click').on('click', () => select(r, pos));
      m.bindTooltip(`#${r.sosId}`);
      if (selectedId === r.sosId) select(r, pos);   // keep the open panel current
    }
    for (const [id, m] of markers) if (!ids.has(id) || !latestPos(state.byId[id] || {})) { m.remove(); markers.delete(id); }
    if (map && !fitted && markers.size) {
      map.fitBounds(window.L.featureGroup([...markers.values()]).getBounds().pad(0.3), { maxZoom: 15 });
      fitted = true;
    }
    fill(noLoc, without.length ? el('ul', { class: 'plain' }, without.map((r) =>
      el('li', {}, sosLink(r.sosId), ' — Location unavailable'))) : el('p', { class: 'muted' }, 'None.'));
  }
  function drawTrail(id) {
    const t = trails.get(id);
    if (!map || !t) return;
    t.line?.remove();
    if (t.points.length > 1) t.line = window.L.polyline(t.points.map((p) => [p.lat, p.lon]), { color: '#1565c0', weight: 3 }).addTo(map);
  }
  update.dispose = () => { for (const t of trails.values()) t.unsub?.(); map?.remove(); };
  return update;
}

// ====================================================================== Device network

export function devices(root) {
  const box = el('div');
  root.append(el('h1', {}, 'Device Network'), box);
  const NS = 'http://www.w3.org/2000/svg';
  function svgNode(x, y, label, sub, ok) {
    const g = document.createElementNS(NS, 'g');
    const r = document.createElementNS(NS, 'rect');
    Object.entries({ x: x - 85, y: y - 30, width: 170, height: 60, rx: 8,
      class: `node ${ok === true ? 'on' : ok === false ? 'off' : 'unknown'}` }).forEach(([k, v]) => r.setAttribute(k, v));
    const t1 = document.createElementNS(NS, 'text');
    t1.setAttribute('x', x); t1.setAttribute('y', y - 4); t1.setAttribute('class', 'n1'); t1.textContent = label;
    const t2 = document.createElementNS(NS, 'text');
    t2.setAttribute('x', x); t2.setAttribute('y', y + 16); t2.setAttribute('class', 'n2'); t2.textContent = sub;
    g.append(r, t1, t2);
    return g;
  }
  function line(x1, y1, x2, y2, dashed) {
    const l = document.createElementNS(NS, 'line');
    Object.entries({ x1, y1, x2, y2, class: dashed ? 'link alt' : 'link' }).forEach(([k, v]) => l.setAttribute(k, v));
    return l;
  }
  function hardware() {
    const nodes = hardwareStatus().nodes;
    const at = { node1: [100, 130], node2: [450, 60], node3: [450, 200], node4: [800, 130] };
    const tone = { online: true, offline: false, unknown: null };
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 900 260');
    svg.setAttribute('class', 'topology');
    svg.append(line(185, 130, 365, 60), line(185, 130, 365, 200, true), line(535, 60, 715, 130), line(535, 200, 715, 130, true),
      ...nodes.map((n) => svgNode(...at[n.id], `${n.name} · ${n.role.replace('Alternative', 'Alt.').replace('Rescue ', '')}`, n.state, tone[n.state])));
    const last = visibleRecords().find((r) => r.mesh?.routes?.length);
    fill(box, svg, table([
      { title: 'Node', cell: (n) => n.name }, { title: 'Role', cell: (n) => n.role },
      { title: 'Status', cell: (n) => badge(n.state.toUpperCase(), { online: 'green', offline: 'red', unknown: 'grey' }[n.state]) },
      { title: 'Last seen', cell: (n) => (n.lastSeen ? `${fmtDateTime(new Date(n.lastSeen * 1000))} (${ago(new Date(n.lastSeen * 1000))})` : 'Never') },
      { title: 'How we know', cell: (n) => n.detail },
      { title: 'Signal at Node 4', cell: (n) => (n.rssi === null ? 'Not measured' : `${n.rssi} dBm (measured)`) },
    ], nodes, { rowAttrs: (n) => ({ 'data-testid': `node-${n.id}` }) }),
    el('div', { class: 'panel' }, el('h3', {}, 'Route of the latest SOS'),
      el('p', {}, last ? `#${last.sosId}: ${last.mesh.routes.map(routeText).join(', ')}` : 'Not reported by the firmware on Node 4.'),
      el('p', { class: 'muted' }, 'Online needs real contact in the last 30 seconds. Unknown means there is no measurement, not that the node is off.')),
    diagnostics());
  }
  /** Firebase cloud copy, exactly as the server measured it. Never "connected" without a real success. */
  function diagnostics() {
    const c = hardwareStatus().cloud;
    const waiting = c ? Object.entries(c.pending || {}).filter(([k]) => k !== 'packetsRejected')
      .reduce((n, [, v]) => n + (v || 0), 0) : 0;
    const [text, tone, detail] = !c ? ['Not reported', 'grey', 'This server version does not report the cloud state.']
      : !c.enabled ? ['Off – local only', 'grey', 'Cloud sync is off (start the server with RESQNET_CLOUD_SYNC=1). All data stays on this laptop.']
      : c.online === true ? ['Connected', 'green', c.lastSuccessAt ? `Last successful sync ${ago(new Date(c.lastSuccessAt * 1000))}.` : '']
      : c.online === false ? ['Not connected', 'red', c.lastError || 'No internet or Firebase not reachable.']
      : ['Checking…', 'grey', 'No sync attempt has finished yet.'];
    return el('div', { class: 'panel', 'data-testid': 'diagnostics' },
      el('h3', {}, 'Diagnostics'),
      table([{ title: 'Service', cell: (r) => r.name }, { title: 'State', cell: (r) => r.state }, { title: 'Details', cell: (r) => r.detail }], [
        { name: 'Firebase cloud copy', state: badge(text, tone), detail },
        ...(c?.enabled ? [
          { name: 'Firebase project', state: c.project || '—', detail: '' },
          { name: 'Waiting to upload', state: String(waiting), detail: c.pending?.packetsRejected
            ? `${c.pending.packetsRejected} packet(s) refused by the cloud – see the server log` : 'Kept on this laptop until the upload succeeds.' },
        ] : []),
      ]));
  }
  return () => {
    if (HARDWARE) { hardware(); return; }
    const h = nodeHealth(state.node4);
    const n4 = h.state === 'online' ? true : h.state === 'offline' ? false : null;
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 900 260');
    svg.setAttribute('class', 'topology');
    svg.append(line(185, 130, 365, 60), line(185, 130, 365, 200, true), line(535, 60, 715, 130), line(535, 200, 715, 130, true),
      svgNode(100, 130, 'Node 1 · Gateway', 'status not reported', null),
      svgNode(450, 60, 'Node 2 · Main Relay', 'status not reported', null),
      svgNode(450, 200, 'Node 3 · Alt. Relay', 'status not reported', null),
      svgNode(800, 130, 'Node 4 · Receiver', n4 === true ? 'online' : n4 === false ? 'offline' : 'unknown', n4));
    const rows = [
      { name: 'Node 1', role: 'Gateway (phone Wi-Fi ResQNet_Gateway)', status: 'Not reported', last: '—' },
      { name: 'Node 2', role: 'Main Relay', status: 'Not reported', last: '—' },
      { name: 'Node 3', role: 'Alternative Relay', status: 'Not reported', last: '—' },
      { name: 'Node 4', role: 'Rescue Receiver (Wi-Fi ResQNet_Rescue)', status: h.text,
        last: state.node4?.lastSeenAt ? `${fmtDateTime(state.node4.lastSeenAt)} (${ago(state.node4.lastSeenAt)})` : '—' },
    ];
    fill(box, svg,
      table([
        { title: 'Node', cell: (r) => r.name }, { title: 'Role', cell: (r) => r.role },
        { title: 'Online / offline', cell: (r) => (r.name === 'Node 4'
          ? badge(r.status, h.state === 'online' ? 'green' : h.state === 'offline' ? 'red' : 'grey') : badge(r.status, 'muted')) },
        { title: 'Last communication', cell: (r) => r.last },
        { title: 'Link quality', cell: () => 'Not reported' },
      ], rows),
      el('div', { class: 'panel' },
        el('h3', {}, 'Current message route'),
        el('p', {}, 'Main route: Node 1 → Node 2 → Node 4. Alternative route: Node 1 → Node 3 → Node 4 (used when the main relay does not ACK).'),
        el('p', { class: 'muted' }, 'Which relay carried each SOS is not reported by the current firmware (it would need a Node 4 change), '
          + 'and Nodes 1-3 send no heartbeat. Their status is therefore shown as "Not reported" instead of guessing. '
          + 'Node 4 status comes from the Node 4 → Firebase bridge.')));
  };
}

// ====================================================================== Rescue team

export function team(root) {
  const head = el('div', { class: 'page-head' }, el('h1', {}, 'Rescue Team'),
    el('div', { class: 'actions' },
      el('button', { class: 'btn secondary', 'data-testid': 'add-team', onclick: () => teamForm(null), disabled: !isOperator() }, 'Add Team'),
      el('button', { class: 'btn primary', 'data-testid': 'add-personnel', onclick: () => personForm(null), disabled: !isOperator() }, 'ADD PERSONNEL')));
  const people = el('div');
  const teams = el('div');
  const assigns = el('div');
  root.append(head, people, el('h2', {}, 'Teams'), teams, el('h2', {}, 'Assignments (kept permanently)'), assigns);
  const teamName = (id) => state.teams.find((t) => t.id === id)?.name || '—';
  return () => {
    fill(people, table([
      { title: 'Personnel ID', cell: (p) => p.id },
      { title: 'Name', cell: (p) => p.name },
      { title: 'Contact Number', cell: (p) => p.phone },
      { title: 'Role', cell: (p) => p.role },
      { title: 'Team Name', cell: (p) => teamName(p.teamId) },
      { title: 'Availability', cell: (p) => (isOperator() && p.availability !== 'ASSIGNED'
        ? el('select', { 'data-testid': `avail-${p.id}`, onchange: async (e) => {
          try { await act.updatePersonnel(state.me, p, { availability: e.target.value }); toast(`${p.name}: ${e.target.value}`, 'success'); } catch (er) { toast(errorText(er), 'error'); }
        } }, MANUAL_AVAILABILITY.map((a) => el('option', { value: a, selected: a === p.availability }, a)))
        : badge(p.availability, p.availability === 'AVAILABLE' ? 'green' : p.availability === 'ASSIGNED' ? 'blue' : 'grey')) },
      { title: 'Current Assignment', cell: (p) => (p.currentSosId ? sosLink(p.currentSosId) : '—') },
      { title: '', cell: (p) => (isOperator() ? el('button', { class: 'btn small secondary', 'data-testid': `edit-${p.id}`, onclick: () => personForm(p) }, 'Edit') : null) },
    ], state.personnel, { empty: 'No rescue personnel yet. Use ADD PERSONNEL.' }));
    fill(teams, table([
      { title: 'Team', cell: (t) => t.name }, { title: 'Description', cell: (t) => t.description || '' },
      { title: 'Members', cell: (t) => String(state.personnel.filter((p) => p.teamId === t.id).length) },
      { title: 'Status', cell: (t) => badge(t.active ? 'Active' : 'Inactive', t.active ? 'green' : 'grey') },
      { title: '', cell: (t) => (isOperator() ? el('button', { class: 'btn small secondary', onclick: () => teamForm(t) }, 'Edit') : null) },
    ], state.teams, { empty: 'No teams yet. Use Add Team.' }));
    fill(assigns, table([
      { title: 'SOS', cell: (a) => sosLink(a.sosId) }, { title: 'Team', cell: (a) => a.teamName },
      { title: 'Personnel', cell: (a) => (a.personnel || []).map((p) => p.name).join(', ') },
      { title: 'Assigned', cell: (a) => `${fmtDateTime(a.assignedAt)} · ${a.assignedByName || ''}` },
      { title: 'State', cell: (a) => (a.status === 'ACTIVE' ? badge('Active', 'blue') : badge(`Released ${fmtDateTime(a.releasedAt)}`, 'grey')) },
    ], state.assignments, { empty: 'No assignments yet.' }));
  };
}

function personForm(p) {
  const isNew = !p;
  const f = {
    id: el('input', { value: p?.id || '', disabled: !isNew, 'data-testid': 'p-id', placeholder: 'e.g. RT-001' }),
    name: el('input', { value: p?.name || '', 'data-testid': 'p-name' }),
    phone: el('input', { value: p?.phone || '', 'data-testid': 'p-phone', placeholder: '+91 98xxx xxxxx' }),
    role: el('input', { value: p?.role || '', 'data-testid': 'p-role', placeholder: 'Paramedic, Diver, Driver…' }),
    teamId: el('select', { 'data-testid': 'p-team' }, el('option', { value: '' }, '— No team —'),
      state.teams.map((t) => el('option', { value: t.id, selected: t.id === p?.teamId }, t.name))),
    availability: p?.availability === 'ASSIGNED'
      ? el('input', { value: 'ASSIGNED (set by the assignment)', disabled: true })
      : el('select', { 'data-testid': 'p-availability' }, MANUAL_AVAILABILITY.map((a) => el('option', { value: a, selected: a === (p?.availability || 'AVAILABLE') }, a))),
  };
  const errs = el('div', { class: 'error', 'data-testid': 'p-errors' });
  openModal({
    title: isNew ? 'Add Personnel' : `Edit ${p.name}`, testid: 'person-dialog',
    body: el('div', { class: 'form' }, field('Personnel ID', f.id), field('Name', f.name), field('Contact Number', f.phone),
      field('Role', f.role), field('Team', f.teamId), field('Availability', f.availability), errs),
    actions: [{ label: 'Cancel', close: true }, { label: 'Save', tone: 'primary', testid: 'p-save', onClick: async (close) => {
      const v = { id: f.id.value.trim(), name: f.name.value, phone: f.phone.value, role: f.role.value,
        teamId: f.teamId.value || null, availability: p?.availability === 'ASSIGNED' ? 'ASSIGNED' : f.availability.value };
      const e = validatePersonnel(v, { isNew, existingIds: new Set(state.personnel.map((x) => x.id)) });
      if (Object.keys(e).length) { errs.textContent = Object.values(e).join(' · '); return; }
      try {
        if (isNew) await act.addPersonnel(state.me, v);
        else {
          const ch = { name: v.name.trim(), phone: v.phone.trim(), role: v.role.trim(), teamId: v.teamId };
          if (p.availability !== 'ASSIGNED') ch.availability = v.availability;
          await act.updatePersonnel(state.me, p, ch);
        }
        close();
        toast(`Saved ${v.name}.`, 'success');
      } catch (er) { errs.textContent = er.code ? errorText(er) : er.message; }
    } }],
  });
}

function teamForm(t) {
  const name = el('input', { value: t?.name || '', 'data-testid': 't-name' });
  const desc = el('input', { value: t?.description || '', 'data-testid': 't-desc' });
  const active = el('input', { type: 'checkbox', checked: t ? t.active : true });
  const err = el('div', { class: 'error' });
  openModal({
    title: t ? `Edit ${t.name}` : 'Add Team', testid: 'team-dialog',
    body: el('div', { class: 'form' }, field('Team name', name), field('Description', desc),
      el('label', { class: 'check' }, active, ' Active (can be assigned)'), err),
    actions: [{ label: 'Cancel', close: true }, { label: 'Save', tone: 'primary', testid: 't-save', onClick: async (close) => {
      try { await act.saveTeam(state.me, t, { name: name.value, description: desc.value, active: active.checked }); close(); toast('Team saved.', 'success'); } catch (e) { err.textContent = e.code ? errorText(e) : e.message; }
    } }],
  });
}

// ====================================================================== Emergency history

export function history(root) {
  const f = {
    q: el('input', { placeholder: 'Search SOS ID', 'data-testid': 'h-search' }),
    from: el('input', { type: 'date', 'data-testid': 'h-from' }),
    to: el('input', { type: 'date', 'data-testid': 'h-to' }),
    status: el('select', { 'data-testid': 'h-status' }, el('option', { value: '' }, 'All statuses'),
      Object.keys(STATUS).map((s) => el('option', { value: s }, statusLabel(s)))),
    team: el('select', { 'data-testid': 'h-team' }),
  };
  const count = el('span', { class: 'muted' });
  const box = el('div');
  const activity = el('div', { 'data-testid': 'activity' });
  root.append(el('h1', {}, 'Emergency History'),
    el('p', { class: 'muted' }, 'Every SOS is kept permanently: pending, confirmed, rejected, in progress, completed and cancelled.'),
    el('div', { class: 'filters' }, f.q, field('From', f.from), field('To', f.to), f.status, f.team, count), box, HARDWARE ? el('h2', {}, 'Activity') : '', activity);
  for (const i of Object.values(f)) i.addEventListener('input', () => update());
  let teamsShown = null;
  function update() {
    // Rebuild the team options only when the team list changes, so live
    // updates never close a dropdown the operator is using.
    const sig = state.teams.map((t) => `${t.id}:${t.name}`).join('|');
    if (sig !== teamsShown) {
      const keep = f.team.value;
      fill(f.team, el('option', { value: '' }, 'All teams'),
        state.teams.map((t) => el('option', { value: t.id, selected: t.id === keep }, t.name)));
      teamsShown = sig;
    }
    const rows = filterHistory(visibleRecords(), { q: f.q.value, from: f.from.value, to: f.to.value,
      status: f.status.value, team: f.team.value });
    count.textContent = `${rows.length} record(s)`;
    if (HARDWARE) {
      fill(activity, table([
        { title: 'Time', cell: (a) => fmtDateTime(new Date(a.at * 1000)) },
        { title: 'SOS', cell: (a) => (a.sos_id ? sosLink(a.sos_id) : '—') },
        { title: 'What happened', cell: (a) => a.text },
        { title: 'Who', cell: (a) => a.actor || '—' },
      ], hardwareStatus().activity, { empty: 'No activity yet.' }));
    }
    fill(box, table([
      { title: 'SOS ID', cell: (r) => sosLink(r.sosId) },
      { title: 'Device ID', cell: (r) => r.meshUserId || '—' },
      { title: 'Date', cell: (r) => fmtDate(receivedAt(r)) },
      { title: 'Time', cell: (r) => fmtTime(receivedAt(r)) },
      { title: 'Location', cell: (r) => fmtLocation(r.location) },
      { title: 'Request Decision', cell: (r) => decisionOf(r) },
      { title: 'Assigned Rescue Team', cell: (r) => r.assignedTeam?.name || '—' },
      { title: 'Final Operation Status', cell: (r) => statusBadge(r.rescueStatus) },
      { title: 'Action', cell: (r) => viewBtn(r.sosId, true) },
    ], rows, { empty: 'No records match the filters.', rowAttrs: (r) => ({ 'data-testid': `hrow-${r.sosId}` }) }));
  }
  return update;
}

// ====================================================================== Messages

export function messages(root) {
  let current = null;
  const marking = new Set();
  const list = el('div', { class: 'conv-list', 'data-testid': 'conv-list' });
  const thread = el('div', { class: 'thread', 'data-testid': 'thread' });
  const header = el('div', { class: 'thread-head' });
  const input = el('textarea', { rows: 2, 'data-testid': 'reply-input', placeholder: 'Reply to the user (sent over the ESP32 mesh)' });
  const counter = el('small', { class: 'muted' });
  const sendBtn = el('button', { class: 'btn primary', 'data-testid': 'reply-send' }, 'Send');
  const note = el('small', { class: 'muted' });
  const composer = el('div', { class: 'composer' }, input, el('div', { class: 'composer-bar' }, counter, note, sendBtn));
  root.append(el('h1', {}, 'Messages'), el('div', { class: 'messages-layout' }, list,
    el('div', { class: 'conv' }, header, thread, composer)));

  input.addEventListener('input', () => {
    const n = utf8Bytes(input.value.trim());
    counter.textContent = `${n}/${CHAT_MAX_BYTES} bytes`;
    counter.className = n > CHAT_MAX_BYTES ? 'error' : 'muted';
  });
  sendBtn.addEventListener('click', async () => {
    const err = validateReply(input.value);
    if (err) { toast(err, 'error'); return; }
    sendBtn.disabled = true;
    try {
      const taken = new Set(state.messages.filter((m) => m.sosId === current).map((m) => m.id.slice(2)));
      await act.sendReply(state.me, current, input.value, taken);
      input.value = '';
      counter.textContent = '';
    } catch (e) { toast(errorText(e), 'error'); } finally { sendBtn.disabled = false; }
  });

  function update() {
    const convs = conversations(state.messages, state.byId);
    if (HARDWARE) {   // an approved SOS can be written to before the user writes
      const have = new Set(convs.map((c) => c.sosId));
      for (const r of visibleRecords()) {
        if (r.rescueStatus !== 'PENDING' && !isClosed(r.rescueStatus) && !have.has(r.sosId)) {
          convs.push({ sosId: r.sosId, unread: 0, last: null, lastAt: receivedAt(r), deviceId: r.meshUserId || '—', status: r.rescueStatus, closed: false });
        }
      }
    }
    if (!current && convs.length) current = convs[0].sosId;
    fill(list, convs.length ? convs.map((c) => el('button', {
      class: `conv-item ${c.sosId === current ? 'active' : ''}`, 'data-testid': `conv-${c.sosId}`,
      onclick: () => { current = c.sosId; update(); },
    }, el('div', { class: 'row' }, el('strong', {}, `#${c.sosId}`), c.unread ? badge(String(c.unread), 'red', 'unread') : null),
    el('div', { class: 'row muted' }, c.deviceId, ' · ', statusLabel(c.status)),
    el('div', { class: 'last' }, c.last?.text || ''),
    el('div', { class: 'row muted' }, fmtDateTime(c.lastAt), c.closed ? badge('Closed', 'grey') : badge('Active', 'green'))))
      : el('p', { class: 'muted' }, 'No conversations yet.'));

    if (!current) { fill(header); fill(thread); composer.hidden = true; return; }
    const rec = state.byId[current];
    const msgs = sortMessages(state.messages.filter((m) => m.sosId === current));
    fill(header, el('strong', {}, `SOS #${current}`), ' ', rec ? statusBadge(rec.rescueStatus) : null,
      ' ', el('span', { class: 'muted' }, rec?.meshUserId || ''), ' ',
      el('button', { class: 'btn small secondary', onclick: () => openSosDetails(current) }, 'View SOS'));
    fill(thread, ...msgs.map((m) => el('div', { class: `msg ${m.senderRole === 'rescue_centre' ? 'out' : 'in'}` },
      el('div', { class: 'meta' }, senderLabel(m, state.staffNames), ' · ', fmtDateTime(m.createdAt || m.clientCreatedAt), m.initial ? ' · initial message' : ''),
      el('div', { class: 'text' }, m.text),
      m.senderRole === 'rescue_centre' ? el('div', { class: 'state', title: m.meshDeliveryNote || '' },
        REPLY_STATE[m.meshDelivery] || m.meshDelivery || '') : null)));
    thread.scrollTop = thread.scrollHeight;
    const closed = isClosed(rec?.rescueStatus);
    const locked = HARDWARE && rec?.rescueStatus === 'PENDING';
    composer.hidden = false;
    input.disabled = sendBtn.disabled = !isOperator() || closed || locked;
    note.textContent = !isOperator() ? 'Viewer accounts cannot reply.'
      : locked ? 'Locked until the SOS is confirmed.'
      : closed ? 'This SOS is closed: the user\'s chat was cleared on the phone. History is kept here.' : '';
    if (isOperator()) {
      const unread = msgs.filter((m) => m.senderRole === 'user' && m.readByStaff === false && !marking.has(m.path));
      if (unread.length) {
        unread.forEach((m) => marking.add(m.path));
        act.markRead(state.me, unread).catch((e) => {
          unread.forEach((m) => marking.delete(m.path));
          console.warn('mark read', e);
        });
      }
    }
  }
  return update;
}

export const PAGES = {
  overview: { title: 'Overview', mount: overview },
  map: { title: 'Live Emergency Map', mount: liveMap },
  devices: { title: 'Device Network', mount: devices },
  incoming: { title: 'Incoming SOS Alerts', mount: incoming },
  team: { title: 'Rescue Team', mount: team },
  history: { title: 'Emergency History', mount: history },
  messages: { title: 'Messages', mount: messages },
};
