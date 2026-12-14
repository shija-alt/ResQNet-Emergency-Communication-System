// Unit tests for dashboard_web/js/model.js (pure logic, no browser needed).
// Run:  node --test dashboard_web/tests/
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  CHAT_MAX_BYTES, MAX_PERSONNEL, NEXT_ACTION, TIMELINE, TRANSITIONS, assignable, batteryInfo,
  canTransition, conversations, decisionOf, filterHistory, fmtDate, fmtLocation, isClosed,
  newTag, nodeHealth, receivedAt, senderLabel, sortMessages, summarize, teamIdFromName,
  utf8Bytes, validatePersonnel, validateReply,
} from '../js/model.js';

const ts = (iso) => ({ toDate: () => new Date(iso) });   // Firestore Timestamp stand-in

describe('status workflow', () => {
  it('team must be assigned after confirmation, then the 7 timeline steps in order', () => {
    assert.deepEqual(TIMELINE, ['PENDING', 'APPROVED', 'TEAM_ASSIGNED', 'RESCUE_DISPATCHED',
      'REACHED_LOCATION', 'RESCUE_IN_PROGRESS', 'RESOLVED']);
    for (let i = 1; i < TIMELINE.length; i += 1) assert.ok(canTransition(TIMELINE[i - 1], TIMELINE[i]));
    assert.equal(canTransition('APPROVED', 'RESCUE_DISPATCHED'), false);
    assert.equal(canTransition('PENDING', 'TEAM_ASSIGNED'), false);
  });
  it('every active step has exactly one next button, ending in Rescue Completed', () => {
    assert.equal(NEXT_ACTION.RESCUE_IN_PROGRESS.to, 'RESOLVED');
    for (const [from, a] of Object.entries(NEXT_ACTION)) assert.ok(canTransition(from, a.to), from);
  });
  it('closed statuses have no way out', () => {
    for (const s of ['REJECTED', 'RESOLVED', 'CANCELLED']) {
      assert.ok(isClosed(s));
      assert.deepEqual(TRANSITIONS[s], []);
    }
  });
});

describe('battery display', () => {
  it('levels and honest TEST marking', () => {
    assert.equal(batteryInfo({ percent: 42, isTest: false }).level, 'ok');
    assert.equal(batteryInfo({ percent: 15, isTest: false }).level, 'low');
    assert.equal(batteryInfo({ percent: 5, isTest: false }).level, 'critical');
    const t = batteryInfo({ percent: 5, isTest: true });
    assert.equal(t.test, true);
    assert.match(t.title, /not a real battery reading/);
  });
  it('missing battery is "Not reported", never 0%', () => {
    assert.equal(batteryInfo(null).text, 'Not reported');
    assert.equal(batteryInfo(undefined).level, 'none');
  });
});

describe('location', () => {
  it('real coordinates or "Location unavailable" - never invented', () => {
    assert.equal(fmtLocation({ lat: 12.9716, lon: 77.59456 }), '12.97160, 77.59456');
    assert.equal(fmtLocation(null), 'Location unavailable');
    assert.equal(fmtLocation({ lat: null, lon: null }), 'Location unavailable');
  });
});

describe('overview counts', () => {
  it('counts each status into one card', () => {
    const recs = ['PENDING', 'PENDING', 'APPROVED', 'REJECTED', 'TEAM_ASSIGNED', 'RESCUE_IN_PROGRESS',
      'RESOLVED', 'CANCELLED'].map((s) => ({ rescueStatus: s }));
    assert.deepEqual(summarize(recs), { total: 8, pending: 2, confirmed: 1, rejected: 1, active: 2,
      completed: 1, cancelled: 1 });
  });
  it('request decision column', () => {
    assert.equal(decisionOf({ rescueStatus: 'PENDING' }), 'Pending');
    assert.equal(decisionOf({ rescueStatus: 'REJECTED' }), 'Rejected');
    assert.equal(decisionOf({ rescueStatus: 'RESOLVED', approvedAt: ts('2026-12-02T10:00:00Z') }), 'Confirmed');
    assert.equal(decisionOf({ rescueStatus: 'CANCELLED' }), 'Cancelled before decision');
  });
});

describe('Node 4 health from the bridge report', () => {
  const now = new Date('2026-12-02T10:00:00Z');
  it('online / offline / stale / unknown', () => {
    assert.equal(nodeHealth(null, now).state, 'unknown');
    assert.equal(nodeHealth({ updatedAt: ts('2026-12-02T09:59:50Z'), lastPollOk: true,
      lastSeenAt: ts('2026-12-02T09:59:50Z') }, now).state, 'online');
    assert.equal(nodeHealth({ updatedAt: ts('2026-12-02T09:59:50Z'), lastPollOk: false,
      lastError: 'timeout' }, now).state, 'offline');
    // bridge stopped reporting: never claim "online" from old data
    assert.equal(nodeHealth({ updatedAt: ts('2026-12-02T09:00:00Z'), lastPollOk: true }, now).state, 'stale');
  });
});

describe('emergency history filters', () => {
  const recs = [
    { sosId: 'A1B2C3D4', rescueStatus: 'RESOLVED', assignedTeam: { id: 'alpha' }, firstSeenAt: ts('2026-12-01T08:00:00') },
    { sosId: 'BEEF0001', rescueStatus: 'REJECTED', firstSeenAt: ts('2026-12-02T08:00:00') },
    { sosId: 'CAFE0002', rescueStatus: 'PENDING', mesh: { firstReceivedAt: ts('2026-12-03T08:00:00') } },
  ];
  it('search by SOS ID (with or without #, any case)', () => {
    assert.deepEqual(filterHistory(recs, { q: '#beef' }).map((r) => r.sosId), ['BEEF0001']);
  });
  it('filter by date range, status and team', () => {
    assert.deepEqual(filterHistory(recs, { from: '2026-12-02', to: '2026-12-03' }).map((r) => r.sosId), ['BEEF0001', 'CAFE0002']);
    assert.deepEqual(filterHistory(recs, { status: 'REJECTED' }).map((r) => r.sosId), ['BEEF0001']);
    assert.deepEqual(filterHistory(recs, { team: 'alpha' }).map((r) => r.sosId), ['A1B2C3D4']);
  });
  it('received time prefers the mesh receive time', () => {
    assert.equal(fmtDate(receivedAt(recs[2])), '03-12-2026');
  });
});

describe('messages', () => {
  it('reply limit is 56 UTF-8 BYTES (ESP-NOW field), not characters', () => {
    assert.equal(CHAT_MAX_BYTES, 56);
    assert.equal(validateReply('x'.repeat(56)), null);
    assert.match(validateReply('x'.repeat(57)), /Too long/);
    assert.equal(utf8Bytes('സ'), 3);
    assert.match(validateReply('സ'.repeat(19)), /57 of 56/);
    assert.match(validateReply('   '), /Type a message/);
  });
  it('message tags are unique within a conversation', () => {
    const taken = new Set(['AAAA']);
    let calls = 0;
    const seq = () => { calls += 1; return calls <= 4 ? 0.28 : 0.5; };   // first try = "AAAA"
    const t = newTag(taken, seq);
    assert.match(t, /^[0-9A-Z]{4}$/);
    assert.notEqual(t, 'AAAA');
  });
  it('conversation list: latest message, unread count, closed state', () => {
    const msgs = [
      { sosId: 'A1B2C3D4', senderRole: 'user', readByStaff: false, text: 'help', createdAt: ts('2026-12-02T10:00:00Z') },
      { sosId: 'A1B2C3D4', senderRole: 'rescue_centre', readByStaff: true, text: 'coming', createdAt: ts('2026-12-02T10:01:00Z') },
      { sosId: 'BEEF0001', senderRole: 'user', readByStaff: true, text: 'old', createdAt: ts('2026-12-01T10:00:00Z') },
    ];
    const convs = conversations(msgs, { A1B2C3D4: { rescueStatus: 'TEAM_ASSIGNED', meshUserId: 'USER_01' },
      BEEF0001: { rescueStatus: 'RESOLVED' } });
    assert.equal(convs[0].sosId, 'A1B2C3D4');
    assert.equal(convs[0].unread, 1);
    assert.equal(convs[0].last.text, 'coming');
    assert.equal(convs[1].closed, true);   // resolved: kept for staff
  });
  it('messages in time order and sender identity', () => {
    const s = sortMessages([{ createdAt: ts('2026-12-02T10:01:00Z'), t: 2 }, { clientCreatedAt: ts('2026-12-02T10:00:00Z'), t: 1 }]);
    assert.deepEqual(s.map((m) => m.t), [1, 2]);
    assert.equal(senderLabel({ senderRole: 'user', viaMesh: true, viaApp: true }), 'User · via app + mesh');
    assert.equal(senderLabel({ senderRole: 'rescue_centre', senderName: 'Op One' }), 'Rescue Centre (Op One)');
  });
});

describe('rescue team', () => {
  it('only AVAILABLE personnel can be selected', () => {
    const ppl = ['AVAILABLE', 'ASSIGNED', 'BUSY', 'UNAVAILABLE'].map((a, i) => ({ id: `p${i}`, availability: a }));
    assert.deepEqual(assignable(ppl).map((p) => p.id), ['p0']);
    assert.equal(MAX_PERSONNEL, 8);
  });
  it('personnel validation', () => {
    const ok = { id: 'RT-001', name: 'Anu', phone: '+91 98000 00000', role: 'Paramedic', availability: 'AVAILABLE' };
    assert.deepEqual(validatePersonnel(ok), {});
    assert.ok(validatePersonnel({ ...ok, phone: 'call me' }).phone);
    assert.ok(validatePersonnel({ ...ok, availability: 'ASSIGNED' }).availability);
    assert.ok(validatePersonnel(ok, { existingIds: new Set(['RT-001']) }).id);
    assert.ok(validatePersonnel({ ...ok, id: 'bad id!' }).id);
  });
  it('team IDs from names', () => {
    assert.equal(teamIdFromName('  Alpha Team (Boats) '), 'alpha-team-boats');
  });
});
