// End-to-end test of the Rescue Centre web dashboard (dashboard_web/) in a
// real browser (installed Chrome/Edge via playwright-core) against the LOCAL
// Firestore + Auth emulators with the real firestore.rules.
// Never touches the live project (demo- project ID).
//
//   cd firebase_tests
//   npm run test:dashboard

import { readFileSync, existsSync } from 'node:fs';
import { createServer } from 'node:http';
import { extname, join, normalize } from 'node:path';
import { fileURLToPath } from 'node:url';
import { after, before, describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { initializeTestEnvironment } from '@firebase/rules-unit-testing';
import { Timestamp, collection, doc, getDoc, getDocs, setDoc } from 'firebase/firestore';
import { chromium } from 'playwright-core';

const PROJECT = 'demo-resqnet';
const AUTH = 'http://127.0.0.1:9099';
const WEB_ROOT = fileURLToPath(new URL('../dashboard_web/', import.meta.url));
const BROWSERS = [
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
];

let env; let server; let baseUrl; let browser;
const users = {};

// ------------------------------------------------------------------ helpers

async function authUser(email, password = 'test-pass-123') {
  const r = await fetch(`${AUTH}/identitytoolkit.googleapis.com/v1/accounts:signUp?key=demo-api-key`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password, returnSecureToken: true }),
  });
  const j = await r.json();
  assert.ok(j.localId, JSON.stringify(j));
  return j.localId;
}

// withSecurityRulesDisabled() does not return the callback's value, so capture it.
async function admin(fn) {
  let out;
  await env.withSecurityRulesDisabled(async (ctx) => { out = await fn(ctx.firestore()); });
  return out;
}
const read = (path) => admin(async (db) => (await getDoc(doc(db, path))).data());

function sosDoc(sosId, over = {}) {
  const now = Timestamp.now();
  return {
    sosId, ownerUid: null, meshUserId: 'USER_01', category: 'MEDICAL', simulated: false,
    meshMessage: `MEDICAL SOS #${sosId} @12.97160,77.59456 T1764590000 B15%T`,
    deviceCreatedAt: Timestamp.fromMillis(1764590000000), firstSeenAt: now,
    location: { lat: 12.9716, lon: 77.59456, source: 'sos_packet', at: now },
    battery: { percent: 15, isTest: true }, app: null,
    mesh: { receivedAtRescue: true, firstReceivedAt: now, lastSeenAt: now, sessionIds: [111], route: null },
    rescueStatus: 'PENDING', statusVersion: 0, statusUpdatedAt: now, statusUpdatedBy: null,
    chat: { lastMessageAt: null, lastSenderRole: null }, updatedAt: now, ...over,
  };
}

async function waitUntil(fn, what, ms = 15000) {
  const end = Date.now() + ms;
  let last;
  while (Date.now() < end) {
    try { last = await fn(); if (last) return last; } catch (e) { last = e; }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error(`Timed out waiting for: ${what} (last: ${last})`);
}

async function text(page, sel) { return (await page.locator(sel).first().textContent()) || ''; }

async function login(page, email) {
  await page.goto(`${baseUrl}/index.html?emulator=1`);
  await page.fill('#email', email);
  await page.fill('#password', 'test-pass-123');
  await page.getByTestId('login-submit').click();
}

async function openPage(page, key) {
  await page.click(`#nav a[data-page="${key}"]`);
  await page.waitForSelector(`main[data-page="${key}"]`);
}

// ------------------------------------------------------------------ setup

before(async () => {
  env = await initializeTestEnvironment({ projectId: PROJECT, firestore: {
    rules: readFileSync(new URL('../firestore.rules', import.meta.url), 'utf8'), host: '127.0.0.1', port: 8080 } });
  await env.clearFirestore();
  await fetch(`${AUTH}/emulator/v1/projects/${PROJECT}/accounts`, { method: 'DELETE' });

  users.op = await authUser('op@rescue.test');
  users.viewer = await authUser('viewer@rescue.test');
  users.stranger = await authUser('stranger@rescue.test');

  const t = { createdAt: Timestamp.now(), createdBy: 'seed', updatedAt: Timestamp.now(), updatedBy: 'seed' };
  const person = (name, availability, teamId = 'alpha') => ({ name, phone: '+91 98000 00001', role: 'Rescuer',
    teamId, availability, currentSosId: null, currentAssignmentId: null, ...t });
  await admin(async (db) => {
    await setDoc(doc(db, 'staff', users.op), { role: 'operator', active: true, displayName: 'Op One' });
    await setDoc(doc(db, 'staff', users.viewer), { role: 'viewer', active: true, displayName: 'View Only' });
    await setDoc(doc(db, 'rescue_teams/alpha'), { name: 'Alpha Team', active: true, ...t });
    await setDoc(doc(db, 'rescue_personnel/RT-001'), person('Anu', 'AVAILABLE'));
    await setDoc(doc(db, 'rescue_personnel/RT-002'), person('Bala', 'AVAILABLE'));
    await setDoc(doc(db, 'rescue_personnel/RT-003'), person('Chitra', 'BUSY'));
    await setDoc(doc(db, 'sos_requests/A1B2C3D4'), sosDoc('A1B2C3D4'));
    await setDoc(doc(db, 'sos_requests/0F1E2D3C'), sosDoc('0F1E2D3C', {
      category: 'FIRE', location: null, battery: null,
      meshMessage: 'FIRE SOS #0F1E2D3C @NOGPS T1764590000' }));
    await setDoc(doc(db, 'nodes/node4'), { nodeId: 'node4', role: 'receiver', lastSeenAt: Timestamp.now(),
      lastPollAt: Timestamp.now(), lastPollOk: true, lastError: null, observedBy: 'bridge1', updatedAt: Timestamp.now() });
  });

  server = createServer((req, res) => {
    const p = normalize(decodeURIComponent(new URL(req.url, 'http://x').pathname)).replace(/^([/\\])+/, '');
    const file = join(WEB_ROOT, p || 'index.html');
    if (!file.startsWith(WEB_ROOT) || !existsSync(file)) { res.writeHead(404); res.end(); return; }
    const type = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' }[extname(file)] || 'application/octet-stream';
    res.writeHead(200, { 'Content-Type': `${type}; charset=utf-8` });
    res.end(readFileSync(file));
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  baseUrl = `http://127.0.0.1:${server.address().port}`;
  const exe = BROWSERS.find((b) => existsSync(b));
  assert.ok(exe, 'Chrome or Edge must be installed');
  browser = await chromium.launch({ executablePath: exe, headless: true });
});

after(async () => {
  await browser?.close();
  server?.close();
  await env?.cleanup();
});

// ------------------------------------------------------------------ tests

describe('Rescue Centre dashboard (browser, emulators, real rules)', () => {
  let page;
  const errors = [];

  it('refuses an account that is not Rescue Centre staff', async () => {
    const p = await browser.newPage();
    await login(p, 'stranger@rescue.test');
    await waitUntil(async () => /not an active Rescue Centre staff/.test(await text(p, '#login-error')), 'non-staff refusal');
    assert.equal(await p.isVisible('#app'), false);
    await p.close();
  });

  it('operator signs in and the overview shows real counts', async () => {
    page = await browser.newPage();
    page.on('pageerror', (e) => errors.push(String(e)));
    page.on('dialog', (d) => d.dismiss());
    await login(page, 'op@rescue.test');
    await page.waitForSelector('#app:not([hidden])');
    await waitUntil(async () => (await text(page, '[data-testid="card-pending"] .card-value')) === '2', 'pending = 2');
    assert.equal(await text(page, '[data-testid="card-total"] .card-value'), '2');
    assert.match(await text(page, '[data-testid="card-health"]'), /Receiver reachable/);
    assert.match(await text(page, '#me'), /Op One · Operator/);
    assert.equal(await page.locator('#nav a').count(), 7);   // + Device Network (2026-12-11)
    assert.equal(await text(page, '#nav a[data-page="incoming"] .count'), '2');
  });

  it('a new SOS arriving live: notification, highlight and counters update', async () => {
    await admin((db) => setDoc(doc(db, 'sos_requests/C0FFEE42'), sosDoc('C0FFEE42',
      { meshMessage: 'ACCIDENT SOS #C0FFEE42 <img src=x onerror="window.__xss=1"> T1', category: 'ACCIDENT' })));
    await waitUntil(async () => /NEW SOS #C0FFEE42/.test(await text(page, '#toasts')), 'new SOS toast');
    await waitUntil(async () => (await text(page, '#nav a[data-page="incoming"] .count')) === '3', 'badge 3');
    await openPage(page, 'incoming');
    await waitUntil(async () => (await page.locator('[data-testid="row-C0FFEE42"].new-row').count()) === 1, 'highlighted row');
  });

  it('View opens SOS details with real data, battery TEST badge, and no HTML injection', async () => {
    await page.getByTestId('view-C0FFEE42').click();
    const d = page.getByTestId('sos-details');
    await d.waitFor();
    const body = await d.textContent();
    assert.match(body, /12\.97160, 77\.59456/);
    assert.match(body, /15%TEST/);
    assert.match(body, /<img src=x onerror="window.__xss=1">/);   // shown as text
    assert.equal(await page.evaluate(() => window.__xss), undefined);
    assert.match(body, /Relay route\s*Not reported by the firmware/);
    await d.getByTestId('close').click();
  });

  it('Reject requires a reason, then stores it permanently', async () => {
    await page.getByTestId('reject-0F1E2D3C').click();
    const dlg = page.getByTestId('reject-dialog');
    await dlg.getByTestId('confirm-reject').click();
    await waitUntil(async () => /rejection reason/.test(await dlg.textContent()), 'reason required');
    await dlg.getByTestId('reject-reason').fill('Test drill, not a real emergency');
    await dlg.getByTestId('confirm-reject').click();
    await waitUntil(async () => (await read('sos_requests/0F1E2D3C')).rescueStatus === 'REJECTED', 'rejected in Firestore');
    const r = await read('sos_requests/0F1E2D3C');
    assert.equal(r.rejectionReason, 'Test drill, not a real emergency');
    assert.equal(r.rejectedBy, users.op);
    assert.equal((await read('sos_requests/0F1E2D3C/status_history/v1')).newStatus, 'REJECTED');
  });

  it('Confirm -> Assign Rescue Team popup opens; unavailable personnel are locked', async () => {
    await page.getByTestId('confirm-A1B2C3D4').click();
    await page.getByTestId('confirm-dialog').getByTestId('ok').click();
    const dlg = page.getByTestId('assign-dialog');
    await dlg.waitFor();
    await waitUntil(async () => (await read('sos_requests/A1B2C3D4')).rescueStatus === 'APPROVED', 'approved');
    assert.equal((await read('sos_requests/A1B2C3D4')).approvedBy, users.op);
    assert.equal(await dlg.getByTestId('pick-RT-003').isDisabled(), true);       // BUSY
    // no team chosen -> error, nothing saved
    await dlg.getByTestId('pick-RT-001').check();
    await dlg.getByTestId('assign-team').click();
    await waitUntil(async () => /Select a rescue team/.test(await text(page, '[data-testid="assign-error"]')), 'team required');
    await dlg.getByTestId('team-select').selectOption('alpha');
    await dlg.getByTestId('pick-RT-002').check();
    await dlg.getByTestId('assign-team').click();
    await waitUntil(async () => (await read('sos_requests/A1B2C3D4')).rescueStatus === 'TEAM_ASSIGNED', 'team assigned');
    const rec = await read('sos_requests/A1B2C3D4');
    assert.deepEqual(rec.assignedTeam, { id: 'alpha', name: 'Alpha Team' });
    assert.equal(rec.assignedPersonnelCount, 2);
    assert.equal((await read('rescue_personnel/RT-001')).availability, 'ASSIGNED');
    assert.equal((await read(`rescue_assignments/${rec.currentAssignmentId}`)).status, 'ACTIVE');
  });

  it('Messages: unread count, read marking, 56-byte limit, reply stored for the mesh sender', async () => {
    await admin((db) => setDoc(doc(db, 'sos_requests/A1B2C3D4/messages/u_K7Q2'), {
      sosId: 'A1B2C3D4', text: 'Water <b>rising</b>', senderRole: 'user', senderUid: null,
      createdAt: Timestamp.now(), viaMesh: true, meshSessionId: 111, meshMessageId: 7, readByStaff: false }));
    await waitUntil(async () => (await text(page, '#nav a[data-page="messages"] .count')) === '1', 'unread badge');
    await openPage(page, 'messages');
    const conv = page.getByTestId('conv-A1B2C3D4');
    await conv.waitFor();
    const convText = await conv.textContent();
    assert.match(convText, /#A1B2C3D4/);
    assert.match(convText, /USER_01/);
    assert.match(convText, /Water <b>rising<\/b>/);              // latest message, as text
    await waitUntil(async () => /Water <b>rising<\/b>/.test(await text(page, '[data-testid="thread"]')), 'message shown as text');
    await waitUntil(async () => (await read('sos_requests/A1B2C3D4/messages/u_K7Q2')).readByStaff === true, 'marked read');
    await page.getByTestId('reply-input').fill('x'.repeat(57));
    assert.match(await text(page, '.composer-bar small'), /57\/56 bytes/);
    await page.getByTestId('reply-send').click();
    await waitUntil(async () => /Too long for the mesh/.test(await text(page, '#toasts')), 'too long refused');
    await page.getByTestId('reply-input').fill('Team Alpha is coming');
    await page.getByTestId('reply-send').click();
    const replies = await waitUntil(async () => {
      const s = await admin((db) => getDocs(collection(db, 'sos_requests/A1B2C3D4/messages')));
      const r = s.docs.filter((d) => d.id.startsWith('r_'));
      return r.length ? r : null;
    }, 'reply stored');
    assert.equal(replies[0].data().meshDelivery, 'QUEUED');
    assert.equal(replies[0].data().text, 'Team Alpha is coming');
    await waitUntil(async () => /Waiting for the mesh sender/.test(await text(page, '[data-testid="thread"]')), 'honest reply state');
  });

  it('operation timeline: dispatched -> reached -> in progress -> completed, personnel released', async () => {
    await openPage(page, 'overview');
    await page.getByTestId('view-A1B2C3D4').click();
    const d = page.getByTestId('sos-details');
    for (const expect of ['RESCUE_DISPATCHED', 'REACHED_LOCATION', 'RESCUE_IN_PROGRESS', 'RESOLVED']) {
      await d.getByTestId('next-step').click();
      const dlg = page.getByTestId('status-dialog');
      if (expect === 'RESOLVED') assert.equal(await dlg.getByTestId('release-personnel').isChecked(), true);
      await dlg.getByTestId('ok').click();
      await waitUntil(async () => (await read('sos_requests/A1B2C3D4')).rescueStatus === expect, expect);
    }
    const rec = await read('sos_requests/A1B2C3D4');
    assert.equal(rec.statusVersion, 6);
    assert.equal(rec.resolvedBy, users.op);
    assert.equal((await read('rescue_personnel/RT-001')).availability, 'AVAILABLE');
    assert.equal((await read(`rescue_assignments/${rec.currentAssignmentId}`)).status, 'RELEASED');
    await waitUntil(async () => (await d.locator('.timeline .step.done').count()) === 7, 'all 7 steps done');
    assert.equal(await d.getByTestId('next-step').count(), 0);
    await d.getByTestId('close').click();
  });

  it('after RESOLVED the conversation stays for staff but replies are closed', async () => {
    await openPage(page, 'messages');
    await waitUntil(async () => /Team Alpha is coming/.test(await text(page, '[data-testid="thread"]')), 'kept');
    assert.equal(await page.getByTestId('reply-input').isDisabled(), true);
    assert.match(await text(page, '.composer-bar'), /chat was cleared on the phone/);
  });

  it('Emergency History: search, filters and full record with timeline + conversation', async () => {
    await openPage(page, 'history');
    await waitUntil(async () => (await page.locator('[data-testid^="hrow-"]').count()) === 3, '3 records');
    await page.getByTestId('h-status').selectOption('REJECTED');
    await waitUntil(async () => (await page.locator('[data-testid^="hrow-"]').count()) === 1, 'rejected only');
    assert.match(await text(page, '[data-testid="hrow-0F1E2D3C"]'), /Rejected/);
    await page.getByTestId('h-status').selectOption('');
    await page.getByTestId('h-team').selectOption('alpha');
    await waitUntil(async () => (await page.locator('[data-testid^="hrow-"]').count()) === 1, 'team filter');
    await page.getByTestId('h-team').selectOption('');
    await page.getByTestId('h-search').fill('#a1b2');
    await waitUntil(async () => (await page.locator('[data-testid^="hrow-"]').count()) === 1, 'search');
    await page.getByTestId('view-A1B2C3D4').click();
    const d = page.getByTestId('sos-details');
    await waitUntil(async () => /Team Alpha is coming/.test(await d.textContent()), 'full conversation');
    const body = await d.textContent();
    assert.match(body, /Alpha Team/);
    assert.match(body, /Anu/);
    await waitUntil(async () => (await d.locator('.table-wrap tbody tr').count()) >= 6, 'status log rows');
    await d.getByTestId('close').click();
  });

  it('Rescue Team: add personnel (with validation), change availability, add team', async () => {
    await openPage(page, 'team');
    await page.getByTestId('add-personnel').click();
    const dlg = page.getByTestId('person-dialog');
    await dlg.getByTestId('p-id').fill('RT-010');
    await dlg.getByTestId('p-name').fill('Esha');
    await dlg.getByTestId('p-phone').fill('call me');
    await dlg.getByTestId('p-role').fill('Paramedic');
    await dlg.getByTestId('p-save').click();
    await waitUntil(async () => /Contact number/.test(await text(page, '[data-testid="p-errors"]')), 'phone validation');
    await dlg.getByTestId('p-phone').fill('+91 90000 11111');
    await dlg.getByTestId('p-team').selectOption('alpha');
    await dlg.getByTestId('p-save').click();
    await waitUntil(async () => (await read('rescue_personnel/RT-010'))?.name === 'Esha', 'person saved');
    await page.getByTestId('avail-RT-010').selectOption('UNAVAILABLE');
    await waitUntil(async () => (await read('rescue_personnel/RT-010')).availability === 'UNAVAILABLE', 'availability');
    assert.equal(await page.locator('[data-testid="avail-RT-010"] option[value="ASSIGNED"]').count(), 0);
    await page.getByTestId('add-team').click();
    await page.getByTestId('t-name').fill('Bravo Boats');
    await page.getByTestId('t-save').click();
    await waitUntil(async () => (await read('rescue_teams/bravo-boats'))?.name === 'Bravo Boats', 'team saved');
  });

  it('Live map shows the real GPS marker and lists SOS without location', async () => {
    await admin((db) => setDoc(doc(db, 'sos_requests/BEEF0001'), sosDoc('BEEF0001', { location: null })));
    await openPage(page, 'map');
    await waitUntil(async () => (await page.locator('.leaflet-interactive').count()) >= 1, 'marker');
    assert.match(await text(page, 'main'), /#BEEF0001 — Location unavailable/);
    await page.locator('.leaflet-interactive').first().click({ force: true });
    await waitUntil(async () => /12\.971600/.test(await text(page, '[data-testid="map-info"]')), 'marker info');
  });

  it('Device Network shows Node 4 from the bridge and never invents Nodes 1-3', async () => {
    await page.evaluate(() => { window.location.hash = 'devices'; });
    await page.waitForSelector('main[data-page="devices"]');
    const body = await text(page, 'main');
    assert.match(body, /Node 4 · Receiver/);
    assert.match(body, /Online - last seen/);
    assert.equal((body.match(/Not reported/g) || []).length >= 3, true);
    assert.deepEqual(errors, [], `page errors: ${errors.join('\n')}`);
  });

  it('no page shows broken values ([object …], undefined, NaN)', async () => {
    for (const key of ['overview', 'map', 'incoming', 'team', 'history', 'messages']) {
      await openPage(page, key);
      await page.waitForTimeout(300);
      const t = await text(page, 'main');
      assert.doesNotMatch(t, /\[object |undefined|NaN/, `page ${key}`);
      for (const s of await page.locator('main select').all()) {
        assert.doesNotMatch(await s.textContent(), /\[object /, `select on ${key}`);
      }
    }
    assert.deepEqual(errors, [], `page errors: ${errors.join('\n')}`);
  });

  it('viewer account is read-only', async () => {
    const p = await browser.newPage();
    await login(p, 'viewer@rescue.test');
    await p.waitForSelector('#app:not([hidden])');
    await p.click('#nav a[data-page="incoming"]');
    await waitUntil(async () => (await p.locator('[data-testid="row-C0FFEE42"]').count()) === 1, 'row visible');
    assert.equal(await p.getByTestId('confirm-C0FFEE42').count(), 0);
    await p.click('#nav a[data-page="team"]');
    await p.waitForSelector('main[data-page="team"]');
    assert.equal(await p.getByTestId('add-personnel').isDisabled(), true);
    await p.close();
  });
});
