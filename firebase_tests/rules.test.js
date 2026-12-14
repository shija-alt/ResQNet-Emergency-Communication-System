// Automated tests for ../firestore.rules.
// Runs ONLY against the local Firestore emulator with project "demo-resqnet"
// (a demo project ID cannot reach any real Firebase project).
//
//   cd firebase_tests
//   npm install        (first time)
//   npm test

import { readFileSync } from 'node:fs';
import { after, before, beforeEach, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import {
  assertFails,
  assertSucceeds,
  initializeTestEnvironment,
} from '@firebase/rules-unit-testing';
import {
  Timestamp,
  collection,
  collectionGroup,
  deleteDoc,
  doc,
  getDoc,
  getDocs,
  query,
  serverTimestamp,
  setDoc,
  updateDoc,
  where,
  writeBatch,
} from 'firebase/firestore';

const SOS = 'A1B2C3D4';      // phone report + canonical record (owned by userA)
const SOS_MESH = '0F1E2D3C'; // canonical record created by the bridge, no owner yet
const SOS_APP = 'BEEF1234';  // phone report only (not yet ingested)

let env;

const anon = (uid) => env.authenticatedContext(uid, {
  firebase: { sign_in_provider: 'anonymous' },
}).firestore();
const staffCtx = (uid) => env.authenticatedContext(uid, {
  email: `${uid}@rescue.test`,
  firebase: { sign_in_provider: 'password' },
}).firestore();
const nobody = () => env.unauthenticatedContext().firestore();

function report(uid, sosId = SOS, over = {}) {
  return {
    sosId,
    ownerUid: uid,
    meshUserId: 'USER_01',
    category: 'MEDICAL',
    simulated: false,
    meshMessage: `MEDICAL SOS #${sosId} @12.97160,77.59456 T1764590000 B15%`,
    deviceCreatedAt: Timestamp.fromMillis(1764590000000),
    location: { lat: 12.9716, lon: 77.59456, source: 'sos_packet' },
    battery: { percent: 15, isTest: false },
    gatewayAck: 'DELIVERED',
    sessionIds: [123456],
    updatedAt: serverTimestamp(),
    ...over,
  };
}

function canonical(sosId, ownerUid) {
  return {
    sosId,
    ownerUid,
    meshUserId: 'USER_01',
    category: 'MEDICAL',
    simulated: false,
    meshMessage: `MEDICAL SOS #${sosId} @NOGPS T1764590000`,
    deviceCreatedAt: Timestamp.fromMillis(1764590000000),
    firstSeenAt: Timestamp.now(),
    location: null,
    battery: null,
    app: null,
    mesh: { receivedAtRescue: true, sessionIds: [123456], route: null },
    rescueStatus: 'PENDING',
    statusVersion: 0,
    statusUpdatedAt: Timestamp.now(),
    statusUpdatedBy: null,
    chat: { lastMessageAt: null, lastSenderRole: null },
    updatedAt: Timestamp.now(),
  };
}

const STAMPS = {
  APPROVED: (u) => ({ approvedAt: serverTimestamp(), approvedBy: u }),
  REJECTED: (u, reason) => ({ rejectedAt: serverTimestamp(), rejectedBy: u, rejectionReason: reason }),
  RESCUE_DISPATCHED: (u) => ({ dispatchedAt: serverTimestamp(), dispatchedBy: u }),
  REACHED_LOCATION: (u) => ({ reachedAt: serverTimestamp(), reachedBy: u }),
  RESCUE_IN_PROGRESS: (u) => ({ inProgressAt: serverTimestamp(), inProgressBy: u }),
  RESOLVED: (u) => ({ resolvedAt: serverTimestamp(), resolvedBy: u }),
  CANCELLED: (u) => ({ cancelledAt: serverTimestamp(), cancelledBy: u }),
};

/** Status change exactly as the dashboard will do it: record + history in one batch. */
function changeStatus(db, uid, sosId, from, to, version, opts = {}) {
  const b = writeBatch(db);
  b.update(doc(db, 'sos_requests', sosId), {
    rescueStatus: to,
    statusVersion: version,
    statusUpdatedAt: serverTimestamp(),
    statusUpdatedBy: uid,
    updatedAt: serverTimestamp(),
    ...STAMPS[to](uid, opts.reason),
    ...(opts.extra || {}),
  });
  if (!opts.skipHistory) {
    b.set(doc(db, 'sos_requests', sosId, 'status_history', `v${version}`), {
      sosId,
      version,
      previousStatus: from,
      newStatus: to,
      changedBy: opts.historyBy || uid,
      changedByName: 'Test Operator',
      changedAt: serverTimestamp(),
      note: opts.reason || null,
    });
  }
  if (!opts.noDelivery) {          // as the dashboard does: mesh sender's minimal document, same batch
    b.set(doc(db, 'mesh_delivery', sosId), { sosId, rescueStatus: to, statusVersion: version,
      statusNote: opts.reason || null, updatedAt: serverTimestamp(), ...(opts.delivery || {}) }, { merge: true });
  }
  return b.commit();
}

/**
 * Team assignment exactly as the dashboard does it, in ONE batch:
 * SOS -> TEAM_ASSIGNED (+history), assignment created, personnel -> ASSIGNED.
 */
function assignTeam(db, uid, sosId, version, personnelIds, opts = {}) {
  const aid = opts.assignmentId || `a_${sosId}_${version}`;
  const team = opts.team || { id: 'alpha', name: 'Alpha Team' };
  const b = writeBatch(db);
  b.update(doc(db, 'sos_requests', sosId), {
    rescueStatus: 'TEAM_ASSIGNED',
    statusVersion: version,
    statusUpdatedAt: serverTimestamp(),
    statusUpdatedBy: uid,
    updatedAt: serverTimestamp(),
    assignedAt: serverTimestamp(),
    assignedBy: uid,
    currentAssignmentId: aid,
    assignedTeam: team,
    assignedPersonnelCount: opts.count ?? personnelIds.length,
  });
  b.set(doc(db, 'sos_requests', sosId, 'status_history', `v${version}`), {
    sosId, version, previousStatus: 'APPROVED', newStatus: 'TEAM_ASSIGNED',
    changedBy: uid, changedByName: 'Test Operator', changedAt: serverTimestamp(), note: team.name,
  });
  if (!opts.skipAssignment) {
    b.set(doc(db, 'rescue_assignments', aid), {
      sosId, teamId: team.id, teamName: team.name,
      personnelIds: opts.listedIds || personnelIds,
      personnel: (opts.listedIds || personnelIds).map((id) => ({ id, name: id, phone: '+91000' })),
      status: 'ACTIVE', assignedAt: serverTimestamp(), assignedBy: uid, assignedByName: 'Op',
    });
  }
  for (const pid of personnelIds) {
    b.update(doc(db, 'rescue_personnel', pid), {
      availability: 'ASSIGNED', currentSosId: sosId, currentAssignmentId: aid,
      updatedAt: serverTimestamp(), updatedBy: uid,
    });
  }
  if (!opts.noDelivery) {
    b.set(doc(db, 'mesh_delivery', sosId), { sosId, rescueStatus: 'TEAM_ASSIGNED', statusVersion: version,
      statusNote: team.name, updatedAt: serverTimestamp() }, { merge: true });
  }
  return b.commit();
}

async function walkToResolved(db) {
  const path = ['PENDING', 'APPROVED', 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED',
                'REACHED_LOCATION', 'RESCUE_IN_PROGRESS', 'RESOLVED'];
  for (let i = 1; i < path.length; i++) {
    if (path[i] === 'TEAM_ASSIGNED') {
      await assertSucceeds(assignTeam(db, 'op1', SOS, i, ['p1']));
    } else {
      await assertSucceeds(changeStatus(db, 'op1', SOS, path[i - 1], path[i], i));
    }
  }
}

const personnel = (name, availability, teamId = 'alpha') => ({
  name, phone: '+91 98000 00000', role: 'Rescuer', teamId, availability,
  currentSosId: null, currentAssignmentId: null,
  createdAt: Timestamp.now(), createdBy: 'op1', updatedAt: Timestamp.now(), updatedBy: 'op1',
});

const userMsg = (uid, text = 'Water is rising') => ({
  sosId: SOS, text, senderRole: 'user', senderUid: uid,
  clientCreatedAt: Timestamp.now(), viaApp: true,
});
const rescueMsg = (uid, text = 'Help is on the way') => ({
  sosId: SOS, text, senderRole: 'rescue_centre', senderUid: uid, senderName: 'Op',
  createdAt: serverTimestamp(), meshDelivery: 'QUEUED', readByStaff: true,
});

before(async () => {
  env = await initializeTestEnvironment({
    projectId: 'demo-resqnet',
    firestore: {
      rules: readFileSync(new URL('../firestore.rules', import.meta.url), 'utf8'),
      host: '127.0.0.1',
      port: 8080,
    },
  });
});

after(async () => { await env.cleanup(); });

beforeEach(async () => {
  await env.clearFirestore();
  await env.withSecurityRulesDisabled(async (ctx) => {
    const db = ctx.firestore();
    await setDoc(doc(db, 'staff/op1'), { role: 'operator', active: true, displayName: 'Op One' });
    await setDoc(doc(db, 'staff/op2'), { role: 'operator', active: true, displayName: 'Op Two' });
    await setDoc(doc(db, 'staff/view1'), { role: 'viewer', active: true, displayName: 'Viewer' });
    await setDoc(doc(db, 'staff/gone1'), { role: 'operator', active: false, displayName: 'Former' });
    await setDoc(doc(db, 'staff/anonStaff'), { role: 'operator', active: true });
    await setDoc(doc(db, 'sos_reports', SOS), { ...report('userA'), updatedAt: Timestamp.now() });
    await setDoc(doc(db, 'sos_reports', SOS_APP),
      { ...report('userA', SOS_APP), updatedAt: Timestamp.now() });
    await setDoc(doc(db, 'sos_requests', SOS), canonical(SOS, 'userA'));
    await setDoc(doc(db, 'sos_requests', SOS_MESH), canonical(SOS_MESH, null));
    await setDoc(doc(db, 'nodes/node4'), { role: 'Rescue Receiver', reachable: true });
    // Phase 2 bridge accounts (created with the Admin SDK in real use)
    await setDoc(doc(db, 'bridges/bridge1'), { active: true, displayName: 'Bridge' });
    await setDoc(doc(db, 'bridges/bridgeOff'), { active: false, displayName: 'Old bridge' });
    await setDoc(doc(db, 'bridges/anonBridge'), { active: true });
    // Rescue teams (re-added 2026-12-02)
    const t = { createdAt: Timestamp.now(), createdBy: 'op1', updatedAt: Timestamp.now(), updatedBy: 'op1' };
    await setDoc(doc(db, 'rescue_teams/alpha'), { name: 'Alpha Team', active: true, ...t });
    await setDoc(doc(db, 'rescue_teams/retired'), { name: 'Retired Team', active: false, ...t });
    await setDoc(doc(db, 'rescue_personnel/p1'), personnel('Anu', 'AVAILABLE'));
    await setDoc(doc(db, 'rescue_personnel/p2'), personnel('Bala', 'AVAILABLE'));
    await setDoc(doc(db, 'rescue_personnel/p3'), personnel('Chitra', 'BUSY'));
    await setDoc(doc(db, 'rescue_personnel/p4'), personnel('Dev', 'UNAVAILABLE'));
    for (let i = 5; i <= 13; i++) {
      await setDoc(doc(db, `rescue_personnel/p${i}`), personnel(`Member ${i}`, 'AVAILABLE'));
    }
    // Mesh sender accounts (Admin SDK in real use)
    await setDoc(doc(db, 'mesh_senders/sender1'), { active: true });
    await setDoc(doc(db, 'mesh_senders/senderOff'), { active: false });
  });
});

// ======================================================================

describe('unauthenticated access', () => {
  it('cannot read or write anything', async () => {
    const db = nobody();
    await assertFails(getDoc(doc(db, 'sos_requests', SOS)));
    await assertFails(getDoc(doc(db, 'sos_reports', SOS)));
    await assertFails(setDoc(doc(db, 'sos_reports', 'CAFE0001'), report('x', 'CAFE0001')));
    await assertFails(getDoc(doc(db, 'nodes/node4')));
  });
});

describe('phone user: sos_reports (offline-first inbox)', () => {
  it('creates its own report and can replay it (idempotent offline queue)', async () => {
    const db = anon('userB');
    const ref = doc(db, 'sos_reports', 'CAFE0001');
    await assertSucceeds(setDoc(ref, report('userB', 'CAFE0001'), { merge: true }));
    await assertSucceeds(setDoc(ref, report('userB', 'CAFE0001'), { merge: true }));
    await assertSucceeds(setDoc(ref, { gatewayAck: 'DELIVERED', sessionIds: [1, 2] }, { merge: true }));
  });

  it('cannot create a report for another user', async () => {
    await assertFails(setDoc(doc(anon('userB'), 'sos_reports', 'CAFE0001'), report('userA', 'CAFE0001')));
  });

  it('cannot set a rescue status or unknown fields', async () => {
    await assertFails(setDoc(doc(anon('userB'), 'sos_reports', 'CAFE0001'),
      report('userB', 'CAFE0001', { rescueStatus: 'RESOLVED' })));
  });

  it('cannot use an invalid SOS ID or mismatched sosId', async () => {
    await assertFails(setDoc(doc(anon('userB'), 'sos_reports', 'cafe0001'), report('userB', 'cafe0001')));
    await assertFails(setDoc(doc(anon('userB'), 'sos_reports', 'CAFE0001'), report('userB', 'CAFE0002')));
  });

  it('rejects impossible GPS and battery values', async () => {
    const db = anon('userB');
    await assertFails(setDoc(doc(db, 'sos_reports', 'CAFE0001'),
      report('userB', 'CAFE0001', { location: { lat: 95, lon: 10 } })));
    await assertFails(setDoc(doc(db, 'sos_reports', 'CAFE0001'),
      report('userB', 'CAFE0001', { battery: { percent: 150, isTest: false } })));
  });

  it('cannot read, overwrite or take over another user\'s report', async () => {
    const db = anon('userB');
    await assertFails(getDoc(doc(db, 'sos_reports', SOS)));
    await assertFails(setDoc(doc(db, 'sos_reports', SOS), report('userB'), { merge: true }));
  });

  it('nobody can delete a report', async () => {
    await assertFails(deleteDoc(doc(anon('userA'), 'sos_reports', SOS)));
    await assertFails(deleteDoc(doc(staffCtx('op1'), 'sos_reports', SOS)));
  });
});

describe('phone user: sos_requests (canonical record)', () => {
  it('reads only its own record', async () => {
    await assertSucceeds(getDoc(doc(anon('userA'), 'sos_requests', SOS)));
    await assertFails(getDoc(doc(anon('userB'), 'sos_requests', SOS)));
    await assertFails(getDoc(doc(anon('userA'), 'sos_requests', SOS_MESH)));
  });

  it('can list only with an ownerUid filter', async () => {
    const db = anon('userA');
    await assertSucceeds(getDocs(query(collection(db, 'sos_requests'), where('ownerUid', '==', 'userA'))));
    await assertFails(getDocs(collection(db, 'sos_requests')));
  });

  it('cannot create, change status or delete', async () => {
    const db = anon('userA');
    await assertFails(setDoc(doc(db, 'sos_requests', 'CAFE0001'), canonical('CAFE0001', 'userA')));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS), { rescueStatus: 'RESOLVED' }));
    await assertFails(changeStatus(db, 'userA', SOS, 'PENDING', 'APPROVED', 1));
    await assertFails(deleteDoc(doc(db, 'sos_requests', SOS)));
  });
});

describe('staff authentication and roles', () => {
  it('operator and viewer can read all records and node status', async () => {
    for (const uid of ['op1', 'view1']) {
      const db = staffCtx(uid);
      await assertSucceeds(getDocs(collection(db, 'sos_requests')));
      await assertSucceeds(getDocs(collection(db, 'sos_reports')));
      await assertSucceeds(getDoc(doc(db, 'nodes/node4')));
    }
  });

  it('viewer cannot change a status', async () => {
    await assertFails(changeStatus(staffCtx('view1'), 'view1', SOS, 'PENDING', 'APPROVED', 1));
  });

  it('deactivated staff are locked out', async () => {
    await assertFails(getDocs(collection(staffCtx('gone1'), 'sos_requests')));
  });

  it('an anonymous account is never staff, even with a staff document', async () => {
    await assertFails(getDocs(collection(anon('anonStaff'), 'sos_requests')));
  });

  it('a normal account without a staff document is not staff', async () => {
    await assertFails(getDocs(collection(staffCtx('stranger'), 'sos_requests')));
  });

  it('no client can create or edit staff roles', async () => {
    await assertFails(setDoc(doc(staffCtx('op1'), 'staff/newguy'), { role: 'operator', active: true }));
    await assertFails(updateDoc(doc(staffCtx('view1'), 'staff/view1'), { role: 'operator' }));
    await assertFails(setDoc(doc(anon('userA'), 'staff/userA'), { role: 'operator', active: true }));
  });

  it('no client can write node status (real hardware data only)', async () => {
    await assertFails(setDoc(doc(staffCtx('op1'), 'nodes/node2'), { online: true }));
  });
});

describe('status workflow', () => {
  it('operator approves: record + history in one batch', async () => {
    const db = staffCtx('op1');
    await assertSucceeds(changeStatus(db, 'op1', SOS, 'PENDING', 'APPROVED', 1));
    const snap = await getDoc(doc(db, 'sos_requests', SOS, 'status_history', 'v1'));
    assert.equal(snap.data().newStatus, 'APPROVED');
    assert.equal(snap.data().changedBy, 'op1');
  });

  it('a status change without a history entry is refused', async () => {
    await assertFails(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'APPROVED', 1, { skipHistory: true }));
  });

  it('skipping steps is refused (PENDING -> RESOLVED)', async () => {
    await assertFails(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'RESOLVED', 1));
  });

  it('wrong version number is refused', async () => {
    await assertFails(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'APPROVED', 2));
  });

  it('two operators acting at once: the second one fails instead of overwriting', async () => {
    await assertSucceeds(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'APPROVED', 1));
    await assertFails(changeStatus(staffCtx('op2'), 'op2', SOS, 'PENDING', 'REJECTED', 1, { reason: 'dup' }));
  });

  it('cannot record the action as done by someone else', async () => {
    const db = staffCtx('op1');
    await assertFails(changeStatus(db, 'op1', SOS, 'PENDING', 'APPROVED', 1, { extra: { approvedBy: 'op2' } }));
    await assertFails(changeStatus(db, 'op1', SOS, 'PENDING', 'APPROVED', 1, { historyBy: 'op2' }));
  });

  it('rejection requires a reason', async () => {
    const db = staffCtx('op1');
    await assertFails(changeStatus(db, 'op1', SOS, 'PENDING', 'REJECTED', 1, { reason: '' }));
    await assertFails(changeStatus(db, 'op1', SOS, 'PENDING', 'REJECTED', 1, { reason: '  ' }));
    await assertSucceeds(changeStatus(db, 'op1', SOS, 'PENDING', 'REJECTED', 1,
      { reason: 'Duplicate request, already handled' }));
  });

  it('closed records cannot be reopened', async () => {
    const db = staffCtx('op1');
    await assertSucceeds(changeStatus(db, 'op1', SOS, 'PENDING', 'REJECTED', 1, { reason: 'Test drill' }));
    await assertFails(changeStatus(db, 'op1', SOS, 'REJECTED', 'APPROVED', 2));
  });

  it('full rescue path to RESOLVED', async () => {
    await walkToResolved(staffCtx('op1'));
    const snap = await getDoc(doc(staffCtx('view1'), 'sos_requests', SOS));
    assert.equal(snap.data().rescueStatus, 'RESOLVED');
    assert.equal(snap.data().statusVersion, 6);
  });

  it('status changes cannot touch emergency data at the same time', async () => {
    await assertFails(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'APPROVED', 1,
      { extra: { meshMessage: 'edited' } }));
  });

  it('history is immutable and nothing can be deleted', async () => {
    const db = staffCtx('op1');
    await assertSucceeds(changeStatus(db, 'op1', SOS, 'PENDING', 'APPROVED', 1));
    const h = doc(db, 'sos_requests', SOS, 'status_history', 'v1');
    await assertFails(updateDoc(h, { newStatus: 'REJECTED' }));
    await assertFails(deleteDoc(h));
    await assertFails(deleteDoc(doc(db, 'sos_requests', SOS)));
  });

  it('the owner can read the status timeline, others cannot', async () => {
    await assertSucceeds(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'APPROVED', 1));
    await assertSucceeds(getDocs(collection(anon('userA'), 'sos_requests', SOS, 'status_history')));
    await assertFails(getDocs(collection(anon('userB'), 'sos_requests', SOS, 'status_history')));
  });
});

describe('linking phone reports to records', () => {
  it('operator creates the record from a phone-only report with the right owner', async () => {
    const db = staffCtx('op1');
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_APP), canonical(SOS_APP, 'userB')));
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS_APP), canonical(SOS_APP, 'userA')));
  });

  it('a new record must start as PENDING version 0', async () => {
    const bad = { ...canonical(SOS_APP, 'userA'), rescueStatus: 'APPROVED' };
    await assertFails(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS_APP), bad));
  });

  it('owner can be linked once, only to the report owner', async () => {
    const db = staffCtx('op1');
    await env.withSecurityRulesDisabled(async (ctx) => {
      await setDoc(doc(ctx.firestore(), 'sos_reports', SOS_MESH),
        { ...report('userC', SOS_MESH), updatedAt: Timestamp.now() });
    });
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), { ownerUid: 'userA' }));
    await assertSucceeds(updateDoc(doc(db, 'sos_requests', SOS_MESH), { ownerUid: 'userC' }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS), { ownerUid: 'userC' }));
  });

  it('viewer cannot create or link records', async () => {
    await assertFails(setDoc(doc(staffCtx('view1'), 'sos_requests', SOS_APP), canonical(SOS_APP, 'userA')));
  });
});

describe('messages', () => {
  it('user sends and reads messages on an active SOS', async () => {
    const db = anon('userA');
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userA')));
    await assertSucceeds(getDocs(collection(db, 'sos_requests', SOS, 'messages')));
  });

  it('user can message on a phone-only SOS before the Rescue Centre has linked it', async () => {
    const db = anon('userA');
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS_APP, 'messages', 'u_AB12'),
      { ...userMsg('userA'), sosId: SOS_APP }));
  });

  it('other users cannot read or post into someone else\'s conversation', async () => {
    const db = anon('userB');
    await assertFails(getDocs(collection(db, 'sos_requests', SOS, 'messages')));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userB')));
  });

  it('user cannot impersonate the Rescue Centre or another sender', async () => {
    const db = anon('userA');
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'r_K7Q2'), rescueMsg('userA')));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2'),
      { ...userMsg('userA'), senderUid: 'userB' }));
  });

  it('enforces the 56-character mesh text limit and non-empty text', async () => {
    const db = anon('userA');
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_AAAA'), userMsg('userA', 'x'.repeat(56))));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_BBBB'), userMsg('userA', 'x'.repeat(57))));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_CCCC'), userMsg('userA', '   ')));
  });

  it('invalid message IDs are refused', async () => {
    const db = anon('userA');
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'hello'), userMsg('userA')));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_k7q2'), userMsg('userA')));
  });

  it('operator replies; viewer cannot', async () => {
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'r_R001'), rescueMsg('op1')));
    await assertFails(setDoc(doc(staffCtx('view1'), 'sos_requests', SOS, 'messages', 'r_R002'), rescueMsg('view1')));
  });

  it('duplicate detection: phone merges onto the copy the bridge stored from the mesh', async () => {
    await env.withSecurityRulesDisabled(async (ctx) => {
      await setDoc(doc(ctx.firestore(), 'sos_requests', SOS, 'messages', 'u_K7Q2'), {
        sosId: SOS, text: 'Water is rising', senderRole: 'user', senderUid: null,
        createdAt: Timestamp.now(), viaMesh: true, meshSessionId: 123456,
      });
    });
    const db = anon('userA');
    const ref = doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2');
    await assertSucceeds(setDoc(ref, userMsg('userA'), { merge: true }));
    // same ID with different text = not a duplicate; original text is protected
    await assertFails(setDoc(ref, userMsg('userA', 'changed text'), { merge: true }));
    const snap = await getDoc(ref);
    assert.equal(snap.data().text, 'Water is rising');
    assert.equal(snap.data().viaMesh, true);
    assert.equal(snap.data().viaApp, true);
  });

  it('operators mark a message read (viewers cannot); nobody edits it', async () => {
    const db = staffCtx('op1');
    await env.withSecurityRulesDisabled(async (ctx) => {
      await setDoc(doc(ctx.firestore(), 'sos_requests', SOS, 'messages', 'u_K7Q2'),
        { ...userMsg('userA'), clientCreatedAt: Timestamp.now() });
    });
    const ref = doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2');
    await assertFails(updateDoc(doc(staffCtx('view1'), 'sos_requests', SOS, 'messages', 'u_K7Q2'),
      { readByStaff: true, readAt: serverTimestamp(), readBy: 'view1' }));
    await assertSucceeds(updateDoc(ref, { readByStaff: true, readAt: serverTimestamp(), readBy: 'op1' }));
    await assertFails(updateDoc(ref, { text: 'edited' }));
  });

  it('staff unread query across all conversations works; users cannot run it', async () => {
    const q = (db) => getDocs(query(collectionGroup(db, 'messages'),
      where('senderRole', '==', 'user'), where('readByStaff', '==', false)));
    await assertSucceeds(q(staffCtx('view1')));
    await assertFails(q(anon('userA')));
  });

  it('nobody can delete messages', async () => {
    await assertSucceeds(setDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userA')));
    await assertFails(deleteDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_K7Q2')));
    await assertFails(deleteDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'u_K7Q2')));
  });
});

describe('chat retention after the rescue is RESOLVED', () => {
  it('user loses access, Rescue Centre keeps the full conversation', async () => {
    const user = anon('userA');
    await assertSucceeds(setDoc(doc(user, 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userA')));
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'r_R001'), rescueMsg('op1')));

    await walkToResolved(staffCtx('op1'));

    // user: chat cleared (cannot read or send any more)
    await assertFails(getDocs(collection(user, 'sos_requests', SOS, 'messages')));
    await assertFails(setDoc(doc(user, 'sos_requests', SOS, 'messages', 'u_ZZZZ'), userMsg('userA')));
    // user can still see that the SOS was resolved
    const rec = await assertSucceeds(getDoc(doc(user, 'sos_requests', SOS)));
    assert.equal(rec.data().rescueStatus, 'RESOLVED');

    // Rescue Centre: full history remains
    const msgs = await assertSucceeds(getDocs(collection(staffCtx('view1'), 'sos_requests', SOS, 'messages')));
    assert.deepEqual(msgs.docs.map((d) => d.id).sort(), ['r_R001', 'u_K7Q2']);
    const hist = await assertSucceeds(getDocs(collection(staffCtx('view1'), 'sos_requests', SOS, 'status_history')));
    assert.equal(hist.size, 6);
  });

  it('rejected SOS also closes the user chat but stays in history', async () => {
    await assertSucceeds(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'REJECTED', 1, { reason: 'Test drill' }));
    await assertFails(getDocs(collection(anon('userA'), 'sos_requests', SOS, 'messages')));
    const rec = await assertSucceeds(getDoc(doc(staffCtx('view1'), 'sos_requests', SOS)));
    assert.equal(rec.data().rejectionReason, 'Test drill');
  });
});

describe('user profile', () => {
  it('own profile only, limited fields', async () => {
    const db = anon('userA');
    await assertSucceeds(setDoc(doc(db, 'users/userA'), { displayName: 'Asha', phone: '+919800000000' }));
    await assertFails(setDoc(doc(db, 'users/userB'), { displayName: 'X' }));
    await assertFails(setDoc(doc(db, 'users/userA'), { displayName: 'Asha', isStaff: true }));
    await assertSucceeds(getDoc(doc(staffCtx('op1'), 'users/userA')));
    await assertFails(getDoc(doc(staffCtx('view1'), 'users/userA')));       // phone numbers: not for viewers
  });
});

// ====================================================================== Phase 2
// Node 4 -> Firebase bridge: restricted account (bridges/{uid}), not Admin SDK.
// Document shapes mirror backend/rescue_centre/bridge/mapper.py.

const bridgeCtx = (uid = 'bridge1') => env.authenticatedContext(uid, {
  email: `${uid}@bridge.test`,
  firebase: { sign_in_provider: 'password' },
}).firestore();
const anonWithBridgeDoc = () => env.authenticatedContext('anonBridge', {
  firebase: { sign_in_provider: 'anonymous' },
}).firestore();

const SOS_NEW = 'C0FFEE42';
const SESSION = 3141592653;

function meshRecord(sosId = SOS_NEW, over = {}) {
  const t = Timestamp.now();
  return {
    sosId,
    ownerUid: null,
    meshUserId: 'USER_01',
    category: 'FIRE',
    simulated: false,
    meshMessage: `FIRE SOS #${sosId} @NOGPS T1764590000 B42%`,
    deviceCreatedAt: Timestamp.fromMillis(1764590000000),
    firstSeenAt: t,
    location: null,
    battery: { percent: 42, isTest: false },
    app: null,
    mesh: { receivedAtRescue: true, firstReceivedAt: t, lastSeenAt: t,
            sessionIds: [SESSION], route: null },
    rescueStatus: 'PENDING',
    statusVersion: 0,
    statusUpdatedAt: t,
    statusUpdatedBy: null,
    chat: { lastMessageAt: null, lastSenderRole: null },
    updatedAt: t,
    ...over,
  };
}
const meshSession = (sid = SESSION, sosId = SOS_NEW) => ({
  sessionId: sid, sosId, meshUserId: 'USER_01', createdAt: Timestamp.now(),
});
const meshMsg = (sosId = SOS, text = 'Water is rising', over = {}) => ({
  sosId, text, senderRole: 'user', senderUid: null, createdAt: Timestamp.now(),
  viaMesh: true, meshSessionId: SESSION, meshMessageId: 7, readByStaff: false, ...over,
});
const meshLoc = (sosId = SOS, over = {}) => ({
  sosId, lat: 12.9716, lon: 77.5946, source: 'mesh_location', at: Timestamp.now(),
  sessionId: SESSION, observedAt: Timestamp.now(), ...over,
});
const LOC_ID = `s${SESSION}_1764590000_a1b2c3`;
const node4Doc = (uid = 'bridge1', over = {}) => ({
  nodeId: 'node4', role: 'receiver', lastSeenAt: Timestamp.now(), lastPollAt: Timestamp.now(),
  lastPollOk: true, lastError: null, observedBy: uid, updatedAt: Timestamp.now(), ...over,
});

describe('Phase 2 bridge account', () => {
  it('creates a new PENDING record and its session map in one batch', async () => {
    const db = bridgeCtx();
    const b = writeBatch(db);
    b.set(doc(db, 'sos_requests', SOS_NEW), meshRecord());
    b.set(doc(db, 'mesh_sessions', String(SESSION)), meshSession());
    await assertSucceeds(b.commit());
  });

  it('cannot create a record with a status, owner, staff stamp or bad ID', async () => {
    const db = bridgeCtx();
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_NEW), meshRecord(SOS_NEW, { rescueStatus: 'APPROVED' })));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_NEW), meshRecord(SOS_NEW, { statusVersion: 1 })));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_NEW), meshRecord(SOS_NEW, { ownerUid: 'userA' })));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_NEW), meshRecord(SOS_NEW, { approvedBy: 'bridge1' })));
    await assertFails(setDoc(doc(db, 'sos_requests', 'c0ffee42'), meshRecord('c0ffee42')));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS_NEW),
      meshRecord(SOS_NEW, { location: { lat: 95, lon: 0, source: 'sos_packet' } })));
  });

  it('inactive bridge, anonymous user, operator and phone user cannot act as bridge', async () => {
    await assertFails(setDoc(doc(bridgeCtx('bridgeOff'), 'sos_requests', SOS_NEW), meshRecord()));
    await assertFails(setDoc(doc(anonWithBridgeDoc(), 'sos_requests', SOS_NEW), meshRecord()));
    await assertFails(setDoc(doc(bridgeCtx('nobodyBridge'), 'sos_requests', SOS_NEW), meshRecord()));
    await assertFails(setDoc(doc(staffCtx('op1'), 'mesh_sessions', String(SESSION)), meshSession()));
    await assertFails(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'locations', LOC_ID), meshLoc()));
    await assertFails(setDoc(doc(anon('userA'), 'nodes/node4'), node4Doc('userA')));
  });

  it('merges a repeated SOS (new session) without touching rescue status', async () => {
    const db = bridgeCtx();
    await assertSucceeds(updateDoc(doc(db, 'sos_requests', SOS_MESH), {
      mesh: { receivedAtRescue: true, firstReceivedAt: Timestamp.now(), lastSeenAt: Timestamp.now(),
              sessionIds: [123456, 999], route: null },
      updatedAt: Timestamp.now(),
    }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), { rescueStatus: 'APPROVED' }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), { statusVersion: 5 }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), { ownerUid: 'userA' }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), { chat: { lastMessageAt: null } }));
  });

  it('cannot drop session IDs from the mesh history', async () => {
    await assertFails(updateDoc(doc(bridgeCtx(), 'sos_requests', SOS_MESH), {
      mesh: { receivedAtRescue: true, firstReceivedAt: Timestamp.now(), lastSeenAt: Timestamp.now(),
              sessionIds: [999], route: null },
    }));
  });

  it('fills an empty location/battery but never overwrites existing values', async () => {
    const db = bridgeCtx();
    // SOS_MESH has location null and battery null -> may be filled once
    await assertSucceeds(updateDoc(doc(db, 'sos_requests', SOS_MESH), {
      location: { lat: 12.97, lon: 77.59, source: 'sos_packet' },
      battery: { percent: 30, isTest: false },
    }));
    await assertFails(updateDoc(doc(db, 'sos_requests', SOS_MESH), {
      location: { lat: 1, lon: 1, source: 'sos_packet' },
    }));
  });

  it('stores mesh copies of user messages (u_TAG <= 56, m_<s>_<id> <= 63)', async () => {
    const db = bridgeCtx();
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2'), meshMsg()));
    await assertSucceeds(setDoc(doc(db, 'sos_requests', SOS, 'messages', `m_${SESSION}_7`),
      meshMsg(SOS, 'y'.repeat(63))));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_AAAA'), meshMsg(SOS, 'x'.repeat(57))));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_BBBB'),
      meshMsg(SOS, 'hi', { senderRole: 'rescue_centre' })));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'r_CCCC'), meshMsg()));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_DDDD'),
      meshMsg(SOS, 'hi', { senderUid: 'userA' })));
  });

  it('phone merges onto the bridge copy; bridge marks a phone copy as via mesh only', async () => {
    await assertSucceeds(setDoc(doc(bridgeCtx(), 'sos_requests', SOS, 'messages', 'u_K7Q2'), meshMsg()));
    const ref = doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_K7Q2');
    await assertSucceeds(setDoc(ref, userMsg('userA'), { merge: true }));

    await assertSucceeds(setDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_PH01'), userMsg('userA')));
    const bref = doc(bridgeCtx(), 'sos_requests', SOS, 'messages', 'u_PH01');
    await assertSucceeds(updateDoc(bref, { viaMesh: true, meshSessionId: SESSION, meshMessageId: 9 }));
    await assertFails(updateDoc(bref, { text: 'changed by bridge' }));
  });

  it('GPS trail: create-only, real coordinates, correct ID', async () => {
    const db = bridgeCtx();
    const ref = doc(db, 'sos_requests', SOS, 'locations', LOC_ID);
    await assertSucceeds(setDoc(ref, meshLoc()));
    await assertFails(setDoc(ref, meshLoc(SOS, { lat: 13 })));          // no overwrite
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'locations', 'auto123'), meshLoc()));
    await assertFails(setDoc(doc(db, 'sos_requests', SOS, 'locations', `s${SESSION}_1764590001_a1b2c3`),
      meshLoc(SOS, { lat: -91 })));
    await assertFails(deleteDoc(ref));
    await assertSucceeds(getDoc(doc(staffCtx('view1'), 'sos_requests', SOS, 'locations', LOC_ID)));
  });

  it('session map is create-only and must match its ID', async () => {
    const db = bridgeCtx();
    await assertFails(setDoc(doc(db, 'mesh_sessions', '777'), meshSession(778)));
    await assertSucceeds(setDoc(doc(db, 'mesh_sessions', '777'), meshSession(777)));
    await assertFails(setDoc(doc(db, 'mesh_sessions', '777'), meshSession(777, 'DEADBEEF')));
    await assertSucceeds(getDoc(doc(db, 'mesh_sessions', '777')));
  });

  it('writes Node 4 status as itself only', async () => {
    const db = bridgeCtx();
    await assertSucceeds(setDoc(doc(db, 'nodes/node4'), node4Doc()));
    await assertFails(setDoc(doc(db, 'nodes/node4'), node4Doc('someoneElse')));
    await assertFails(setDoc(doc(db, 'nodes/node2'), { ...node4Doc(), nodeId: 'node2' }));
    await assertFails(setDoc(doc(db, 'nodes/node4'), { ...node4Doc(), reachable: true }));
    await assertFails(setDoc(doc(staffCtx('op1'), 'nodes/node4'), node4Doc('op1')));
  });

  it('cannot read private data, cannot delete, cannot edit bridge accounts', async () => {
    const db = bridgeCtx();
    await assertSucceeds(getDoc(doc(db, 'sos_requests', SOS)));
    await assertFails(getDoc(doc(db, 'sos_reports', SOS)));
    await assertFails(getDoc(doc(db, 'users/userA')));
    await assertFails(getDoc(doc(db, 'staff/op1')));
    await assertFails(getDocs(collection(db, 'sos_requests', SOS, 'messages')));
    await assertFails(deleteDoc(doc(db, 'sos_requests', SOS)));
    await assertFails(deleteDoc(doc(db, 'mesh_sessions', '123456')));
    await assertFails(setDoc(doc(db, 'bridges/bridge1'), { active: true, displayName: 'x' }));
    await assertFails(setDoc(doc(db, 'bridges/newBridge'), { active: true }));
    await assertSucceeds(getDoc(doc(db, 'bridges/bridge1')));
    await assertFails(getDoc(doc(db, 'bridges/bridgeOff')));
  });
});

// ====================================================================== Rescue teams
// Team assignment re-added 2026-12-02. Dashboard: dashboard_web/js/actions.js

async function approve(db = staffCtx('op1')) {
  await assertSucceeds(changeStatus(db, 'op1', SOS, 'PENDING', 'APPROVED', 1));
}
const pData = async (id) => (await getDoc(doc(staffCtx('view1'), 'rescue_personnel', id))).data();

describe('rescue team assignment', () => {
  it('assigns a team with two available people in one batch', async () => {
    await approve();
    await assertSucceeds(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1', 'p2']));
    const rec = (await getDoc(doc(staffCtx('view1'), 'sos_requests', SOS))).data();
    assert.equal(rec.rescueStatus, 'TEAM_ASSIGNED');
    assert.deepEqual(rec.assignedTeam, { id: 'alpha', name: 'Alpha Team' });
    assert.equal((await pData('p1')).availability, 'ASSIGNED');
    assert.equal((await pData('p2')).currentSosId, SOS);
  });

  it('the phone owner sees the assigned team on the SOS record', async () => {
    await approve();
    await assertSucceeds(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1']));
    const rec = await assertSucceeds(getDoc(doc(anon('userA'), 'sos_requests', SOS)));
    assert.equal(rec.data().assignedTeam.name, 'Alpha Team');
    await assertFails(getDoc(doc(anon('userA'), 'rescue_personnel', 'p1')));   // no staff contacts
  });

  it('cannot assign before the SOS is confirmed', async () => {
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 1, ['p1']));
  });

  it('APPROVED cannot skip assignment straight to dispatched', async () => {
    await approve();
    await assertFails(changeStatus(staffCtx('op1'), 'op1', SOS, 'APPROVED', 'RESCUE_DISPATCHED', 2));
  });

  it('BUSY or UNAVAILABLE personnel cannot be assigned', async () => {
    await approve();
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1', 'p3']));
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p4']));
  });

  it('someone already ASSIGNED to another SOS cannot be assigned again', async () => {
    await approve();
    await assertSucceeds(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1']));
    await env.withSecurityRulesDisabled(async (ctx) => {
      await setDoc(doc(ctx.firestore(), 'sos_requests', SOS_MESH),
        { ...canonical(SOS_MESH, null), rescueStatus: 'APPROVED', statusVersion: 1 });
    });
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS_MESH, 2, ['p1']));
  });

  it('every listed person must really be switched to ASSIGNED', async () => {
    await approve();
    // lists p3 (busy) in the assignment but does not update p3's own record
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1'], { listedIds: ['p1', 'p3'], count: 2 }));
  });

  it('status cannot point at a missing assignment, or with a wrong count', async () => {
    await approve();
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, [], { skipAssignment: true }));
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1'], { count: 3 }));
  });

  it('inactive team or wrong team name is refused', async () => {
    await approve();
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1'], { team: { id: 'retired', name: 'Retired Team' } }));
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, ['p1'], { team: { id: 'alpha', name: 'Fake' } }));
  });

  it('allows up to 8 people, refuses 9', async () => {
    await approve();
    const nine = ['p1', 'p2', 'p5', 'p6', 'p7', 'p8', 'p9', 'p10', 'p11'];
    await assertFails(assignTeam(staffCtx('op1'), 'op1', SOS, 2, nine));
    await assertSucceeds(assignTeam(staffCtx('op1'), 'op1', SOS, 2, nine.slice(0, 8)));
  });

  it('viewer cannot assign', async () => {
    await approve();
    await assertFails(assignTeam(staffCtx('view1'), 'view1', SOS, 2, ['p1']));
  });

  it('on completion the assignment is released and people become AVAILABLE again', async () => {
    const db = staffCtx('op1');
    await walkToResolved(db);
    const aid = `a_${SOS}_2`;
    const b = writeBatch(db);
    b.update(doc(db, 'rescue_assignments', aid),
      { status: 'RELEASED', releasedAt: serverTimestamp(), releasedBy: 'op1' });
    b.update(doc(db, 'rescue_personnel', 'p1'), { availability: 'AVAILABLE', currentSosId: null,
      currentAssignmentId: null, updatedAt: serverTimestamp(), updatedBy: 'op1' });
    await assertSucceeds(b.commit());
    assert.equal((await pData('p1')).availability, 'AVAILABLE');
    // the assignment record stays forever and cannot be re-opened or deleted
    const a = doc(db, 'rescue_assignments', aid);
    assert.equal((await getDoc(a)).data().sosId, SOS);
    await assertFails(updateDoc(a, { status: 'ACTIVE' }));
    await assertFails(deleteDoc(a));
  });
});

describe('rescue personnel and teams management', () => {
  const newPerson = (over = {}) => ({
    name: 'Esha', phone: '+91 90000 11111', role: 'Paramedic', teamId: 'alpha',
    availability: 'AVAILABLE', currentSosId: null, currentAssignmentId: null,
    createdAt: serverTimestamp(), createdBy: 'op1', updatedAt: serverTimestamp(), updatedBy: 'op1',
    ...over,
  });

  it('operator adds and edits personnel; viewer and users cannot', async () => {
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'rescue_personnel', 'pNew'), newPerson()));
    await assertSucceeds(updateDoc(doc(staffCtx('op1'), 'rescue_personnel', 'pNew'),
      { phone: '+91 90000 22222', availability: 'BUSY', updatedAt: serverTimestamp(), updatedBy: 'op1' }));
    await assertFails(setDoc(doc(staffCtx('view1'), 'rescue_personnel', 'pX'), newPerson({ createdBy: 'view1', updatedBy: 'view1' })));
    await assertFails(getDoc(doc(anon('userA'), 'rescue_personnel', 'p1')));
  });

  it('ASSIGNED can never be set by hand', async () => {
    await assertFails(setDoc(doc(staffCtx('op1'), 'rescue_personnel', 'pNew'), newPerson({ availability: 'ASSIGNED' })));
    await assertFails(updateDoc(doc(staffCtx('op1'), 'rescue_personnel', 'p1'),
      { availability: 'ASSIGNED', currentSosId: SOS, currentAssignmentId: 'fake',
        updatedAt: serverTimestamp(), updatedBy: 'op1' }));
  });

  it('rejects invalid personnel data and unknown teams', async () => {
    const db = staffCtx('op1');
    await assertFails(setDoc(doc(db, 'rescue_personnel', 'pNew'), newPerson({ phone: 'call me' })));
    await assertFails(setDoc(doc(db, 'rescue_personnel', 'pNew'), newPerson({ name: '' })));
    await assertFails(setDoc(doc(db, 'rescue_personnel', 'pNew'), newPerson({ teamId: 'nosuchteam' })));
    await assertFails(setDoc(doc(db, 'rescue_personnel', 'pNew'), newPerson({ salary: 1 })));
  });

  it('personnel and teams are never deleted', async () => {
    await assertFails(deleteDoc(doc(staffCtx('op1'), 'rescue_personnel', 'p1')));
    await assertFails(deleteDoc(doc(staffCtx('op1'), 'rescue_teams', 'alpha')));
  });

  it('operator creates and renames teams', async () => {
    const db = staffCtx('op1');
    await assertSucceeds(setDoc(doc(db, 'rescue_teams', 'bravo'), { name: 'Bravo Team', active: true,
      createdAt: serverTimestamp(), createdBy: 'op1', updatedAt: serverTimestamp(), updatedBy: 'op1' }));
    await assertSucceeds(updateDoc(doc(db, 'rescue_teams', 'bravo'),
      { name: 'Bravo (Boats)', updatedAt: serverTimestamp(), updatedBy: 'op1' }));
    await assertFails(updateDoc(doc(db, 'rescue_teams', 'bravo'),
      { createdBy: 'someoneElse', updatedAt: serverTimestamp(), updatedBy: 'op1' }));
    await assertFails(setDoc(doc(staffCtx('view1'), 'rescue_teams', 'x'), { name: 'X', active: true,
      createdAt: serverTimestamp(), createdBy: 'view1', updatedAt: serverTimestamp(), updatedBy: 'view1' }));
  });
});

// ====================================================================== Mesh sender
// backend/rescue_centre/mesh_sender: staff replies + status lines -> Node 4 /api/reply

const senderCtx = (uid = 'sender1') => env.authenticatedContext(uid, {
  email: `${uid}@sender.test`, firebase: { sign_in_provider: 'password' },
}).firestore();

describe('mesh sender account', () => {
  it('reads only mesh_delivery, staff replies and its notifications (least privilege)', async () => {
    await approve();
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'r_R001'), rescueMsg('op1')));
    await assertSucceeds(setDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userA')));
    await assertSucceeds(setDoc(doc(anon('userA'), 'users/userA'), { displayName: 'Asha', phone: '+919800000000' }));
    const db = senderCtx();
    // allowed: exactly what delivery needs
    const d = await getDoc(doc(db, 'mesh_delivery', SOS));
    assert.deepEqual(Object.keys(d.data()).sort(), ['rescueStatus', 'sosId', 'statusNote', 'statusVersion', 'updatedAt']);
    await assertSucceeds(getDocs(query(collection(db, 'mesh_delivery'), where('rescueStatus', 'in', ['APPROVED']))));
    await assertSucceeds(getDocs(query(collectionGroup(db, 'messages'),
      where('senderRole', '==', 'rescue_centre'), where('meshDelivery', '==', 'QUEUED'))));
    await assertSucceeds(getDoc(doc(db, 'sos_requests', SOS, 'messages', 'r_R001')));
    // denied: full records, history, personal data, user messages, locations, teams
    await assertFails(getDoc(doc(db, 'sos_requests', SOS)));
    await assertFails(getDocs(query(collection(db, 'sos_requests'), where('rescueStatus', 'in', ['APPROVED']))));
    await assertFails(getDoc(doc(db, 'sos_requests', SOS, 'status_history', 'v1')));
    await assertFails(getDocs(collectionGroup(db, 'status_history')));
    await assertFails(getDoc(doc(db, 'sos_requests', SOS, 'messages', 'u_K7Q2')));
    await assertFails(getDoc(doc(db, 'sos_reports', SOS)));
    await assertFails(getDoc(doc(db, 'users/userA')));
    await assertFails(getDocs(collection(db, 'sos_requests', SOS, 'locations')));
    await assertFails(getDoc(doc(db, 'rescue_personnel', 'p1')));
    await assertFails(getDoc(doc(db, 'rescue_teams', 'alpha')));
    await assertFails(getDoc(doc(db, 'staff', 'op1')));
    // and it cannot write the minimal document or any status
    await assertFails(setDoc(doc(db, 'mesh_delivery', SOS), { sosId: SOS, rescueStatus: 'RESOLVED',
      statusVersion: 9, updatedAt: serverTimestamp() }, { merge: true }));
    await assertFails(deleteDoc(doc(db, 'mesh_delivery', SOS)));
  });

  it('records reply delivery honestly and nothing else', async () => {
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'r_R001'), rescueMsg('op1')));
    const ref = doc(senderCtx(), 'sos_requests', SOS, 'messages', 'r_R001');
    await assertFails(updateDoc(ref, { meshDelivery: 'DELIVERED', meshDeliveryAt: serverTimestamp() }));
    await assertFails(updateDoc(ref, { text: 'changed', meshDelivery: 'ACCEPTED_BY_RECEIVER', meshDeliveryAt: serverTimestamp() }));
    await assertSucceeds(updateDoc(ref, { meshDelivery: 'ACCEPTED_BY_RECEIVER', meshDeliveryAt: serverTimestamp(),
      meshSessionId: 123456, meshDeliveryNote: null }));
    await assertSucceeds(updateDoc(ref, { meshDelivery: 'REACHED_GATEWAY', meshDeliveryAt: serverTimestamp(), meshReplyId: 77 }));
    await assertFails(updateDoc(ref, { meshReplyId: 'x', meshDeliveryAt: serverTimestamp() }));
  });

  it('records status-line delivery separately and cannot touch the SOS record', async () => {
    await approve();
    const db = senderCtx();
    const n = doc(db, 'user_notifications', SOS);
    const note = (over = {}) => ({ sosId: SOS, version: 1, status: 'APPROVED',
      state: 'ACCEPTED_BY_RECEIVER', at: serverTimestamp(), note: null, sessionId: 123456, ...over });
    await assertSucceeds(setDoc(n, note()));
    await assertSucceeds(setDoc(n, note({ state: 'REACHED_GATEWAY', replyId: 77 })));
    await assertFails(setDoc(n, note({ version: 9 })));                 // future version
    await assertFails(setDoc(n, note({ state: 'DELIVERED' })));         // no ACK exists for replies
    await assertFails(deleteDoc(n));
    await assertSucceeds(getDoc(doc(staffCtx('view1'), 'user_notifications', SOS)));
    await assertFails(getDoc(doc(anon('userA'), 'user_notifications', SOS)));
    const rec = doc(db, 'sos_requests', SOS);
    await assertFails(updateDoc(rec, { rescueStatus: 'RESOLVED' }));
    await assertFails(updateDoc(rec, { userNotify: { version: 1 } }));
    await assertFails(deleteDoc(rec));
  });

  it('inactive sender, bridge and phone users have none of these rights', async () => {
    await assertSucceeds(setDoc(doc(staffCtx('op1'), 'sos_requests', SOS, 'messages', 'r_R001'), rescueMsg('op1')));
    const upd = { meshDelivery: 'ACCEPTED_BY_RECEIVER', meshDeliveryAt: serverTimestamp() };
    await assertFails(updateDoc(doc(senderCtx('senderOff'), 'sos_requests', SOS, 'messages', 'r_R001'), upd));
    await assertFails(updateDoc(doc(bridgeCtx(), 'sos_requests', SOS, 'messages', 'r_R001'), upd));
    await assertFails(updateDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'r_R001'), upd));
    await assertFails(setDoc(doc(senderCtx(), 'mesh_senders/sender1'), { active: true }));
  });
});

// ====================================================================== 2026-12-14
// Least privilege: viewer read-only, mesh_delivery consistency, bridge write scope.

describe('viewer is read-only', () => {
  it('reads emergency data (records, locations, teams, personnel, messages, history, notifications)', async () => {
    await approve();
    await env.withSecurityRulesDisabled(async (ctx) => {
      const a = ctx.firestore();
      await setDoc(doc(a, 'sos_requests', SOS, 'locations', 's1_1_abcdef'), { sosId: SOS, lat: 1, lon: 2 });
      await setDoc(doc(a, 'user_notifications', SOS), { sosId: SOS, version: 1, status: 'APPROVED' });
    });
    await assertSucceeds(setDoc(doc(anon('userA'), 'sos_requests', SOS, 'messages', 'u_K7Q2'), userMsg('userA')));
    const v = staffCtx('view1');
    for (const path of [['sos_requests', SOS], ['sos_reports', SOS], ['sos_requests', SOS, 'locations', 's1_1_abcdef'],
      ['rescue_teams', 'alpha'], ['rescue_personnel', 'p1'], ['sos_requests', SOS, 'messages', 'u_K7Q2'],
      ['sos_requests', SOS, 'status_history', 'v1'], ['user_notifications', SOS], ['mesh_delivery', SOS]]) {
      await assertSucceeds(getDoc(doc(v, ...path)));
    }
    await assertSucceeds(getDocs(collectionGroup(v, 'status_history')));
  });

  it('cannot approve, reject, change status, assign, edit personnel, message, mark read or delete', async () => {
    const v = staffCtx('view1');
    await assertFails(changeStatus(v, 'view1', SOS, 'PENDING', 'APPROVED', 1));
    await assertFails(changeStatus(v, 'view1', SOS, 'PENDING', 'REJECTED', 1, { reason: 'duplicate' }));
    await approve();
    await assertFails(assignTeam(v, 'view1', SOS, 2, ['p1']));
    await assertFails(updateDoc(doc(v, 'rescue_personnel', 'p1'), { ...personnel('Anu', 'BUSY'),
      updatedAt: serverTimestamp(), updatedBy: 'view1' }));
    await assertFails(setDoc(doc(v, 'rescue_teams', 'x'), { name: 'X', active: true,
      createdAt: serverTimestamp(), createdBy: 'view1', updatedAt: serverTimestamp(), updatedBy: 'view1' }));
    await assertFails(setDoc(doc(v, 'sos_requests', SOS, 'messages', 'r_V001'), rescueMsg('view1')));
    await assertFails(setDoc(doc(v, 'mesh_delivery', SOS), { sosId: SOS, rescueStatus: 'APPROVED',
      statusVersion: 1, statusNote: null, updatedAt: serverTimestamp() }, { merge: true }));
    await assertFails(deleteDoc(doc(v, 'sos_requests', SOS)));
    for (const col of ['staff', 'bridges', 'mesh_senders']) {
      await assertFails(setDoc(doc(v, col, 'newAccount'), { active: true, role: 'operator' }));
    }
  });
});

describe('mesh_delivery (mesh sender minimal document)', () => {
  it('operator status batches write it; it must equal the record and the history note', async () => {
    const op = staffCtx('op1');
    await assertSucceeds(changeStatus(op, 'op1', SOS, 'PENDING', 'APPROVED', 1));
    await assertSucceeds(assignTeam(op, 'op1', SOS, 2, ['p1', 'p2']));
    const d = (await getDoc(doc(op, 'mesh_delivery', SOS))).data();
    assert.equal(d.rescueStatus, 'TEAM_ASSIGNED');
    assert.equal(d.statusVersion, 2);
    assert.equal(d.statusNote, 'Alpha Team');
    // inconsistent copies are refused (the whole batch fails)
    await assertFails(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3, { delivery: { statusVersion: 4 } }));
    await assertFails(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3, { delivery: { rescueStatus: 'RESOLVED' } }));
    await assertFails(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3, { delivery: { statusNote: 'forged' } }));
    await assertFails(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3, { delivery: { meshSessionIds: [1] } }));
    await assertFails(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3, { delivery: { phone: '+91' } }));
    // a status cannot be pushed through mesh_delivery alone
    await assertFails(setDoc(doc(op, 'mesh_delivery', SOS), { sosId: SOS, rescueStatus: 'RESOLVED',
      statusVersion: 3, statusNote: null, updatedAt: serverTimestamp() }, { merge: true }));
    await assertSucceeds(changeStatus(op, 'op1', SOS, 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED', 3));
    await assertFails(deleteDoc(doc(op, 'mesh_delivery', SOS)));
  });

  it('a rejection reason reaches it as the note', async () => {
    await assertSucceeds(changeStatus(staffCtx('op1'), 'op1', SOS, 'PENDING', 'REJECTED', 1, { reason: 'Duplicate report' }));
    const d = (await getDoc(doc(staffCtx('view1'), 'mesh_delivery', SOS))).data();
    assert.equal(d.statusNote, 'Duplicate report');
  });

  it('nobody else can read or write it', async () => {
    await approve();
    for (const db of [anon('userA'), nobody(), bridgeCtx(), senderCtx('senderOff')]) {
      await assertFails(getDoc(doc(db, 'mesh_delivery', SOS)));
    }
    await assertFails(setDoc(doc(anon('userA'), 'mesh_delivery', SOS), { sosId: SOS, rescueStatus: 'RESOLVED',
      statusVersion: 2, updatedAt: serverTimestamp() }, { merge: true }));
  });
});

describe('bridge and mesh_delivery (no new read rights)', () => {
  it('writes only the session IDs, equal to the record it writes in the same commit', async () => {
    const db = bridgeCtx();
    const b = writeBatch(db);
    b.set(doc(db, 'sos_requests', SOS_NEW), meshRecord());
    b.set(doc(db, 'mesh_delivery', SOS_NEW), { sosId: SOS_NEW, meshSessionIds: [SESSION], updatedAt: Timestamp.now() }, { merge: true });
    await assertSucceeds(b.commit());
    // wrong sessions, status fields or extra data are refused
    await assertFails(setDoc(doc(db, 'mesh_delivery', SOS_NEW), { sosId: SOS_NEW, meshSessionIds: [1, 2],
      updatedAt: Timestamp.now() }, { merge: true }));
    await assertFails(setDoc(doc(db, 'mesh_delivery', SOS_NEW), { sosId: SOS_NEW, meshSessionIds: [SESSION],
      rescueStatus: 'APPROVED', statusVersion: 1, updatedAt: Timestamp.now() }, { merge: true }));
    await assertFails(setDoc(doc(db, 'mesh_delivery', SOS_NEW), { sosId: SOS_NEW, meshSessionIds: [SESSION],
      location: { lat: 1, lon: 2 }, updatedAt: Timestamp.now() }, { merge: true }));
    // still no read of it, of user data, staff or status history
    await assertFails(getDoc(doc(db, 'mesh_delivery', SOS_NEW)));
    await assertFails(getDoc(doc(db, 'users/userA')));
    await assertFails(getDoc(doc(db, 'sos_requests', SOS, 'status_history', 'v1')));
    await assertFails(deleteDoc(doc(db, 'mesh_delivery', SOS_NEW)));
  });
});
