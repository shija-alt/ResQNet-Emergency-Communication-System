// Rescue Centre server mode: stands in for actions.js (import map in index.html).
// Every change goes to backend/live_server.py (FastAPI). It saves it on this
// computer at once, tells the phone through the ESP32 mesh, and - when cloud sync
// is on - copies it to Firebase. expectedVersion stops two operators overwriting
// each other (the server answers 409 and the operator sees the current state).
import { api, pollNow } from './hardware-source.js';
import { MAX_PERSONNEL } from './model.js';

const sos = (id, what) => `/api/live/sos/${encodeURIComponent(id)}/${what}`;
const statusUrl = (id) => `/api/sos/${encodeURIComponent(id)}/status`;

async function send(path, body = {}, method = 'POST') {
  const result = await api(path, body, method);
  await pollNow();
  return result;
}

const setStatus = (rec, status, extra = {}) => send(statusUrl(rec.sosId),
  { status, expectedVersion: rec.statusVersion ?? 0, ...extra }, 'PATCH');

export const confirmSos = (_me, rec) => setStatus(rec, 'APPROVED');
export const rejectSos = (_me, rec, reason) => setStatus(rec, 'REJECTED', { note: (reason || '').trim() });
export const markRead = (_me, messages) => (messages.length ? send(sos(messages[0].sosId, 'read')) : null);

export async function assignTeam(_me, rec, team, people) {
  if (!team) throw new Error('Select a rescue team.');
  if (!people.length) throw new Error('Select at least one available person.');
  if (people.length > MAX_PERSONNEL) throw new Error(`At most ${MAX_PERSONNEL} people per assignment.`);
  return setStatus(rec, 'TEAM_ASSIGNED', { teamId: team.id, personnelIds: people.map((p) => p.id) });
}

/** Next operation step (Dispatched ... Resolved) or Cancel. release: free the assigned people. */
export const changeStatus = (_me, rec, to, { release = false } = {}) => setStatus(rec, to, { release });

// The same text typed again after an error keeps its ID, so it is never sent twice.
let pending = null;
export async function sendReply(_me, sosId, text) {
  if (!pending || pending.sosId !== sosId || pending.text !== text) {
    pending = { sosId, text, clientId: crypto.randomUUID() };
  }
  const r = await send(sos(sosId, 'reply'), { text, clientId: pending.clientId });
  pending = null;
  return r.id;
}

export const addPersonnel = (_me, p) => send('/api/personnel', {
  personnelId: p.id || null, name: p.name.trim(), phone: (p.phone || '').trim(), role: (p.role || '').trim(),
  teamId: p.teamId || null, availability: p.availability });

export function updatePersonnel(_me, current, changes) {
  const body = { ...changes };
  if ('teamId' in body) body.teamId = body.teamId || '';      // "" = no team
  return send(`/api/personnel/${encodeURIComponent(current.id)}`, body, 'PATCH');
}

export async function saveTeam(_me, team, { name, description = '', active = true }) {
  const n = (name || '').trim();
  if (!n) throw new Error('Team name is required.');
  if (team) {
    await send(`/api/rescue-teams/${encodeURIComponent(team.id)}`, { teamName: n, description, active }, 'PATCH');
    return team.id;
  }
  return (await send('/api/rescue-teams', { teamName: n, description, active })).teamId;
}

// Phone reports are linked by the server's cloud sync, not by the browser.
export const ingestReport = async () => false;
