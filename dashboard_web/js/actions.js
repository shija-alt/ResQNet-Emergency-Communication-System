// Every Firestore write made by the dashboard. Each action is ONE atomic
// batch/transaction shaped exactly as firestore.rules expects (see the rules
// tests in firebase_tests/rules.test.js). Nothing is ever deleted.
import { collection, db, doc, runTransaction, serverTimestamp, writeBatch } from './firebase.js';
import { MAX_PERSONNEL, TRANSITIONS, newTag, teamIdFromName } from './model.js';

const sosRef = (id) => doc(db, 'sos_requests', id);

function stamps(to, uid, extra = {}) {
  switch (to) {
    case 'APPROVED': return { approvedAt: serverTimestamp(), approvedBy: uid };
    case 'REJECTED': return { rejectedAt: serverTimestamp(), rejectedBy: uid, rejectionReason: extra.reason };
    case 'RESCUE_DISPATCHED': return { dispatchedAt: serverTimestamp(), dispatchedBy: uid };
    case 'REACHED_LOCATION': return { reachedAt: serverTimestamp(), reachedBy: uid };
    case 'RESCUE_IN_PROGRESS': return { inProgressAt: serverTimestamp(), inProgressBy: uid };
    case 'RESOLVED': return { resolvedAt: serverTimestamp(), resolvedBy: uid };
    case 'CANCELLED': return { cancelledAt: serverTimestamp(), cancelledBy: uid };
    default: throw new Error(`no stamps for ${to}`);
  }
}

/** Adds "status change + history entry" to a batch. Returns the new version. */
function addStatusChange(batch, me, rec, to, { extraFields = {}, note = null, reason } = {}) {
  if (!(TRANSITIONS[rec.rescueStatus] || []).includes(to)) {
    throw new Error(`${rec.rescueStatus} -> ${to} is not allowed`);
  }
  const version = (rec.statusVersion || 0) + 1;
  batch.update(sosRef(rec.sosId), {
    rescueStatus: to,
    statusVersion: version,
    statusUpdatedAt: serverTimestamp(),
    statusUpdatedBy: me.uid,
    updatedAt: serverTimestamp(),
    ...(to === 'TEAM_ASSIGNED' ? {} : stamps(to, me.uid, { reason })),
    ...extraFields,
  });
  batch.set(doc(db, 'sos_requests', rec.sosId, 'status_history', `v${version}`), {
    sosId: rec.sosId,
    version,
    previousStatus: rec.rescueStatus,
    newStatus: to,
    changedBy: me.uid,
    changedByName: me.name,
    changedAt: serverTimestamp(),
    note,
  });
  // The mesh sender's minimal document (no personal data). The rules check that it equals
  // the record and the history entry written in this same batch.
  batch.set(doc(db, 'mesh_delivery', rec.sosId), {
    sosId: rec.sosId,
    rescueStatus: to,
    statusVersion: version,
    statusNote: note,
    updatedAt: serverTimestamp(),
  }, { merge: true });
  return version;
}

export async function confirmSos(me, rec) {
  const b = writeBatch(db);
  addStatusChange(b, me, rec, 'APPROVED');
  await b.commit();
}

export async function rejectSos(me, rec, reason) {
  const r = (reason || '').trim();
  if (r.length < 3) throw new Error('Please give a rejection reason (at least 3 characters).');
  const b = writeBatch(db);
  addStatusChange(b, me, rec, 'REJECTED', { reason: r, note: r });
  await b.commit();
}

/** SOS -> TEAM_ASSIGNED, assignment record, personnel -> ASSIGNED, all in one batch. */
export async function assignTeam(me, rec, team, people) {
  if (!team) throw new Error('Select a rescue team.');
  if (!people.length) throw new Error('Select at least one available person.');
  if (people.length > MAX_PERSONNEL) throw new Error(`At most ${MAX_PERSONNEL} people per assignment.`);
  const unavailable = people.filter((p) => p.availability !== 'AVAILABLE');
  if (unavailable.length) throw new Error(`Not available: ${unavailable.map((p) => p.name).join(', ')}`);

  const assignmentRef = doc(collection(db, 'rescue_assignments'));
  const b = writeBatch(db);
  addStatusChange(b, me, rec, 'TEAM_ASSIGNED', {
    note: team.name,
    extraFields: {
      assignedAt: serverTimestamp(),
      assignedBy: me.uid,
      currentAssignmentId: assignmentRef.id,
      assignedTeam: { id: team.id, name: team.name },
      assignedPersonnelCount: people.length,
    },
  });
  b.set(assignmentRef, {
    sosId: rec.sosId,
    teamId: team.id,
    teamName: team.name,
    personnelIds: people.map((p) => p.id),
    personnel: people.map((p) => ({ id: p.id, name: p.name, phone: p.phone, role: p.role })),
    status: 'ACTIVE',
    assignedAt: serverTimestamp(),
    assignedBy: me.uid,
    assignedByName: me.name,
  });
  for (const p of people) {
    b.update(doc(db, 'rescue_personnel', p.id), {
      availability: 'ASSIGNED', currentSosId: rec.sosId, currentAssignmentId: assignmentRef.id,
      updatedAt: serverTimestamp(), updatedBy: me.uid,
    });
  }
  await b.commit();
  return assignmentRef.id;
}

/**
 * Next operation step. For RESOLVED / CANCELLED the active assignment is
 * closed, and (only if staff confirmed) its personnel become AVAILABLE again.
 */
export async function changeStatus(me, rec, to, { release = false, assignment = null, personnel = [], note = null } = {}) {
  const b = writeBatch(db);
  addStatusChange(b, me, rec, to, { note });
  if ((to === 'RESOLVED' || to === 'CANCELLED') && assignment && assignment.status === 'ACTIVE') {
    b.update(doc(db, 'rescue_assignments', assignment.id),
      { status: 'RELEASED', releasedAt: serverTimestamp(), releasedBy: me.uid });
    if (release) {
      for (const p of personnel) {
        if (p.availability === 'ASSIGNED' && p.currentAssignmentId === assignment.id) {
          b.update(doc(db, 'rescue_personnel', p.id), {
            availability: 'AVAILABLE', currentSosId: null, currentAssignmentId: null,
            updatedAt: serverTimestamp(), updatedBy: me.uid,
          });
        }
      }
    }
  }
  await b.commit();
}

// ------------------------------------------------------------------ messages

/** Staff reply. Stored permanently; the mesh sender hands it to Node 4. */
export async function sendReply(me, sosId, text, takenTags) {
  const t = text.trim();
  for (let attempt = 0; attempt < 5; attempt += 1) {
    const tag = newTag(takenTags);
    const ref = doc(db, 'sos_requests', sosId, 'messages', `r_${tag}`);
    // eslint-disable-next-line no-await-in-loop
    const created = await runTransaction(db, async (tx) => {
      if ((await tx.get(ref)).exists()) return false;
      tx.set(ref, { sosId, text: t, senderRole: 'rescue_centre', senderUid: me.uid, senderName: me.name,
        createdAt: serverTimestamp(), meshDelivery: 'QUEUED', readByStaff: true });
      return true;
    });
    if (created) {
      const b = writeBatch(db);
      b.update(sosRef(sosId), { chat: { lastMessageAt: serverTimestamp(), lastSenderRole: 'rescue_centre' },
        updatedAt: serverTimestamp() });
      await b.commit().catch(() => {}); // summary only; the message itself is saved
      return tag;
    }
    takenTags.add(tag);
  }
  throw new Error('Could not find a free message ID, please try again.');
}

export async function markRead(me, messages) {
  const unread = messages.filter((m) => m.senderRole === 'user' && m.readByStaff === false);
  for (let i = 0; i < unread.length; i += 400) {
    const b = writeBatch(db);
    for (const m of unread.slice(i, i + 400)) {
      b.update(doc(db, m.path), { readByStaff: true, readAt: serverTimestamp(), readBy: me.uid });
    }
    // eslint-disable-next-line no-await-in-loop
    await b.commit();
  }
  return unread.length;
}

// ------------------------------------------------------------------ personnel / teams

export async function addPersonnel(me, p) {
  const ref = doc(db, 'rescue_personnel', p.id);
  await runTransaction(db, async (tx) => {
    if ((await tx.get(ref)).exists()) throw new Error(`Personnel ID ${p.id} already exists.`);
    tx.set(ref, {
      name: p.name.trim(), phone: p.phone.trim(), role: p.role.trim(), teamId: p.teamId || null,
      availability: p.availability, currentSosId: null, currentAssignmentId: null,
      createdAt: serverTimestamp(), createdBy: me.uid, updatedAt: serverTimestamp(), updatedBy: me.uid,
    });
  });
}

export async function updatePersonnel(me, current, changes) {
  const b = writeBatch(db);
  const next = { ...changes, updatedAt: serverTimestamp(), updatedBy: me.uid };
  if (next.availability && next.availability !== 'ASSIGNED' && current.availability === 'ASSIGNED') {
    next.currentSosId = null;          // manual release from an assignment
    next.currentAssignmentId = null;
  }
  b.update(doc(db, 'rescue_personnel', current.id), next);
  await b.commit();
}

export async function saveTeam(me, team, { name, description = '', active = true }) {
  const n = (name || '').trim();
  if (!n) throw new Error('Team name is required.');
  if (team) {
    const b = writeBatch(db);
    b.update(doc(db, 'rescue_teams', team.id), { name: n, description, active,
      updatedAt: serverTimestamp(), updatedBy: me.uid });
    await b.commit();
    return team.id;
  }
  const id = teamIdFromName(n);
  if (!id) throw new Error('Use letters or digits in the team name.');
  const ref = doc(db, 'rescue_teams', id);
  await runTransaction(db, async (tx) => {
    if ((await tx.get(ref)).exists()) throw new Error(`A team with the ID "${id}" already exists.`);
    tx.set(ref, { name: n, description, active, createdAt: serverTimestamp(), createdBy: me.uid,
      updatedAt: serverTimestamp(), updatedBy: me.uid });
  });
  return id;
}

// ------------------------------------------------------------------ phone reports

/**
 * SOS that reached Firebase only from the phone (internet, no mesh path):
 * create the canonical record from the phone's report, or link the owner.
 */
export async function ingestReport(report, existing) {
  const ref = sosRef(report.sosId);
  if (existing) {
    if (existing.ownerUid) return false;
    const b = writeBatch(db);
    b.update(ref, { ownerUid: report.ownerUid, app: { gatewayAck: report.gatewayAck,
      sessionIds: report.sessionIds || [] }, updatedAt: serverTimestamp() });
    await b.commit();
    return true;
  }
  return runTransaction(db, async (tx) => {
    if ((await tx.get(ref)).exists()) return false;
    tx.set(ref, {
      sosId: report.sosId, ownerUid: report.ownerUid, meshUserId: report.meshUserId || null,
      category: report.category, simulated: !!report.simulated, meshMessage: report.meshMessage || null,
      deviceCreatedAt: report.deviceCreatedAt || null, firstSeenAt: serverTimestamp(),
      location: report.location || null, battery: report.battery || null,
      app: { gatewayAck: report.gatewayAck, sessionIds: report.sessionIds || [] }, mesh: null,
      rescueStatus: 'PENDING', statusVersion: 0, statusUpdatedAt: serverTimestamp(), statusUpdatedBy: null,
      chat: { lastMessageAt: null, lastSenderRole: null }, updatedAt: serverTimestamp(),
    });
    return true;
  });
}
