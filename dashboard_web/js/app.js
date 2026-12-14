// App shell: staff sign-in, persistent sidebar, routing, notifications.
import { ingestReport } from './actions.js';
import { EMULATOR, HARDWARE, auth, db, doc, getDoc, hardwareStatus, onAuthStateChanged, signInWithEmailAndPassword, signOut } from './firebase.js';
import { ago, conversations } from './model.js';
import { PAGES, markNew } from './pages.js';
import * as store from './store.js';
import { clear, el, toast } from './ui.js';

const $ = (id) => document.getElementById(id);
let page = null;   // { key, update }

// ------------------------------------------------------------------ login

$('login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const msg = $('login-error');
  msg.textContent = '';
  try {
    await signInWithEmailAndPassword(auth, $('email').value.trim(), $('password').value);
  } catch (err) {
    msg.textContent = HARDWARE ? err.message : err.code === 'auth/invalid-credential' || err.code === 'auth/wrong-password'
      ? 'Wrong e-mail or password.' : `Sign-in failed: ${err.code || err.message}`;
  }
});
$('signout').addEventListener('click', () => signOut(auth));
$('show-demo').addEventListener('change', (e) => { store.state.showDemo = e.target.checked; refresh(); });
if (HARDWARE) {
  // Production Rescue Centre server: no environment banner. Cloud (Firebase) state is shown
  // under Device Network → Diagnostics, only as the server measured it.
  $('email').type = 'text';
  $('email').previousElementSibling.textContent = 'Username';
  document.querySelector('.login-box .muted').textContent = 'Local Rescue Centre account (no internet needed).';
}
if (EMULATOR) {
  $('env-badge').hidden = false;
  window.__resqState = store.state;   // local emulator test runs only (inspection)
}

onAuthStateChanged(auth, async (user) => {
  store.stop();
  if (!user) { showLogin(); return; }
  let staff = null;
  try {
    const snap = await getDoc(doc(db, 'staff', user.uid));
    staff = snap.exists() ? snap.data() : null;
  } catch (e) {
    staff = null;
  }
  if (!staff || staff.active !== true || !['operator', 'viewer'].includes(staff.role)) {
    await signOut(auth);
    showLogin('This account is not an active Rescue Centre staff account. Ask an administrator to add it.');
    return;
  }
  store.state.me = { uid: user.uid, email: user.email, name: staff.displayName || user.email, role: staff.role };
  showApp();
});

function showLogin(message = '') {
  $('app').hidden = true;
  $('login').hidden = false;
  $('login-error').textContent = message;
}

function showApp() {
  const me = store.state.me;
  $('login').hidden = true;
  $('app').hidden = false;
  $('me').textContent = `${me.name} · ${me.role === 'operator' ? 'Operator' : 'Viewer (read-only)'}`;
  store.start({
    onNewSos: (r) => {
      if (r.simulated && !store.state.showDemo) return;
      markNew(r.sosId);
      toast(`NEW SOS #${r.sosId} from ${r.meshUserId || 'unknown device'}`, 'alert', 15000);
      notifyBrowser(`New SOS #${r.sosId}`, `${r.category || ''} ${r.meshUserId || ''}`);
      beep();
    },
    onNewMessage: (m) => {
      toast(`New message for SOS #${m.sosId}: ${m.text}`, 'info', 8000);
      notifyBrowser(`Message · SOS #${m.sosId}`, m.text);
    },
  });
  if ('Notification' in window && Notification.permission === 'default') Notification.requestPermission();
  route();
}

// ------------------------------------------------------------------ routing

window.addEventListener('hashchange', route);

function route() {
  if (!store.state.me) return;
  const key = (window.location.hash.slice(1) || 'overview');
  const def = PAGES[key] || PAGES.overview;
  const k = PAGES[key] ? key : 'overview';
  if (page?.update?.dispose) page.update.dispose();
  const root = clear($('main'));
  root.dataset.page = k;
  page = { key: k, update: def.mount(root) };
  for (const a of document.querySelectorAll('#nav a')) a.classList.toggle('active', a.dataset.page === k);
  document.title = `${def.title} · ResQNet Rescue Centre`;
  refresh();
}

function refresh() {
  if (!store.state.me) return;
  page?.update?.();
  const recs = store.visibleRecords();
  const pending = recs.filter((r) => r.rescueStatus === 'PENDING').length;
  const unread = conversations(store.state.messages, store.state.byId).reduce((n, c) => n + c.unread, 0);
  setBadge('incoming', pending);
  setBadge('messages', unread);
  const errs = Object.entries(store.state.errors);
  $('sync-state').textContent = errs.length ? `Sync problem: ${errs.map(([k, v]) => `${k} (${v})`).join(', ')}` : 'Live · synced with Firebase';
  $('sync-state').className = errs.length ? 'sync bad' : 'sync ok';
  if (HARDWARE) {
    const hw = hardwareStatus();
    const n = hw.node4;
    if (hw.mode === 'cloud' && !hw.problem) {
      // Hosted Rescue Centre: Node 4 is on the local Wi-Fi; data arrives through Firebase.
      const c = hw.cloud;
      const cbad = !c?.enabled || c.online === false;
      $('sync-state').textContent = cbad ? `Cloud Rescue Centre · Firebase not connected${c?.lastError ? ` – ${c.lastError}` : ''}`
        : (c.online ? 'Cloud Rescue Centre · live via Firebase' : 'Cloud Rescue Centre · connecting to Firebase…');
      $('sync-state').className = cbad ? 'sync bad' : 'sync ok';
      document.title = `${pending ? `(${pending}) ` : ''}${PAGES[page?.key]?.title || 'ResQNet'} · ResQNet Rescue Centre`;
      return;
    }
    const bad = hw.problem || (n && !n.lastPollOk ? `Node 4 not reachable - join Wi-Fi ResQNet_Rescue. ${n.lastSeenAt ? `Last data: ${ago(new Date(n.lastSeenAt * 1000))}` : 'No data received yet'}` : null);
    $('sync-state').textContent = bad || (n ? 'Node 4 connected · live' : 'Connecting to the Rescue Centre server…');
    $('sync-state').className = bad ? 'sync bad' : 'sync ok';
  }
  document.title = `${pending ? `(${pending}) ` : ''}${PAGES[page?.key]?.title || 'ResQNet'} · ResQNet Rescue Centre`;
}

function setBadge(key, n) {
  const b = document.querySelector(`#nav a[data-page="${key}"] .count`);
  if (!b) return;
  b.textContent = String(n);
  b.hidden = !n;
}

// Live updates + phone-report linking (operators only).
const ingesting = new Set();
store.onChange(() => {
  refresh();
  if (store.state.me?.role !== 'operator' || !store.state.loaded.records || !store.state.loaded.reports) return;
  for (const rep of store.state.reports) {
    const existing = store.state.byId[rep.sosId];
    if ((existing && existing.ownerUid) || ingesting.has(rep.sosId)) continue;
    ingesting.add(rep.sosId);
    ingestReport(rep, existing).catch((e) => console.warn('report link', rep.sosId, e))
      .finally(() => setTimeout(() => ingesting.delete(rep.sosId), 30000));
  }
});
setInterval(refresh, 30000);   // keeps "x min ago" texts and node staleness current

// ------------------------------------------------------------------ alerts

function notifyBrowser(title, body) {
  try {
    if ('Notification' in window && Notification.permission === 'granted' && document.hidden) {
      new Notification(title, { body });
    }
  } catch (e) { /* not supported */ }
}

function beep() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const o = ctx.createOscillator();
    o.frequency.value = 880;
    o.connect(ctx.destination);
    o.start();
    o.stop(ctx.currentTime + 0.25);
  } catch (e) { /* audio blocked until the page is clicked */ }
}

export { el };
