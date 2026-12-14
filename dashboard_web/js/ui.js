// Small DOM helpers. Everything is inserted as TEXT (never innerHTML), so
// text coming from the mesh or from users can never run as HTML/script.
import { batteryInfo, statusLabel, statusTone } from './model.js';

export function el(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'dataset') Object.assign(n.dataset, v);
    else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
    else if (k === 'value') n.value = v;
    else if (k === 'checked' || k === 'disabled' || k === 'selected') n[k] = !!v;
    else n.setAttribute(k, v === true ? '' : String(v));
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

export const clear = (n) => { while (n.firstChild) n.removeChild(n.firstChild); return n; };

/** Replace a node's children. Like el(): arrays are flattened, null/false skipped,
 *  strings become text (DOM replaceChildren() would print arrays as text). */
export function fill(n, ...children) {
  clear(n);
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

export const badge = (text, tone = 'grey', title) => el('span', { class: `badge ${tone}`, title }, text);
export const statusBadge = (s) => badge(statusLabel(s), statusTone(s));

export function batteryBadge(b) {
  const i = batteryInfo(b);
  const tone = i.level === 'critical' ? 'red' : i.level === 'low' ? 'amber' : i.level === 'none' ? 'muted' : 'green';
  return el('span', { class: 'battery', title: i.title, 'data-testid': 'battery' },
    badge(i.text, tone, i.title), i.test ? badge('TEST', 'test', i.title) : null);
}

export function table(columns, rows, { empty = 'Nothing to show.', rowAttrs } = {}) {
  const head = el('tr', {}, columns.map((c) => el('th', {}, c.title)));
  const body = rows.length
    ? rows.map((r) => el('tr', rowAttrs ? rowAttrs(r) : {}, columns.map((c) => el('td', {}, c.cell(r)))))
    : [el('tr', {}, el('td', { colspan: columns.length, class: 'empty' }, empty))];
  return el('div', { class: 'table-wrap' }, el('table', {}, el('thead', {}, head), el('tbody', {}, body)));
}

// ------------------------------------------------------------------ toasts

export function toast(message, tone = 'info', ms = 6000) {
  const box = document.getElementById('toasts');
  const t = el('div', { class: `toast ${tone}`, role: 'status' }, message);
  box.append(t);
  setTimeout(() => t.remove(), ms);
}

// ------------------------------------------------------------------ modals

let modalStack = 0;

/** Opens a dialog. actions: [{label, tone, onClick(close) | close:true, testid}] */
export function openModal({ title, body, actions = [], wide = false, testid }) {
  const backdrop = el('div', { class: 'modal-backdrop' });
  const content = el('div', { class: 'modal-body' });
  const footer = el('div', { class: 'modal-actions' });
  const box = el('div', { class: `modal ${wide ? 'wide' : ''}`, role: 'dialog', 'aria-modal': 'true',
    'aria-label': title, 'data-testid': testid },
  el('div', { class: 'modal-head' }, el('h2', {}, title),
    el('button', { class: 'icon-btn', 'aria-label': 'Close', onclick: () => close() }, '×')),
  content, footer);
  backdrop.append(box);
  document.body.append(backdrop);
  modalStack += 1;

  function close() {
    backdrop.remove();
    modalStack -= 1;
  }
  function setBody(node) {
    clear(content).append(node);
  }
  function setActions(list) {
    clear(footer);
    for (const a of list) {
      footer.append(el('button', { class: `btn ${a.tone || 'secondary'}`, 'data-testid': a.testid,
        disabled: a.disabled,
        onclick: async (ev) => {
          if (a.close) { close(); return; }
          const btn = ev.currentTarget;
          btn.disabled = true;
          try { await a.onClick(close); } finally { btn.disabled = false; }
        } }, a.label));
    }
  }
  setBody(body || el('div'));
  setActions(actions);
  backdrop.addEventListener('keydown', (e) => { if (e.key === 'Escape') close(); });
  return { close, setBody, setActions, element: box };
}

/** Resolves true (OK) or false (Cancel). */
export function confirmDialog({ title, message, okLabel = 'Confirm', tone = 'primary', extra, testid }) {
  return new Promise((resolve) => {
    let done = false;
    const m = openModal({
      title, testid,
      body: el('div', {}, el('p', {}, message), extra || null),
      actions: [
        { label: 'Cancel', testid: 'cancel', onClick: (close) => { done = true; close(); resolve(false); } },
        { label: okLabel, tone, testid: 'ok', onClick: (close) => { done = true; close(); resolve(true); } },
      ],
    });
    const obs = new MutationObserver(() => {
      if (!document.body.contains(m.element) && !done) { obs.disconnect(); resolve(false); }
    });
    obs.observe(document.body, { childList: true });
  });
}

export function field(label, input, error) {
  return el('label', { class: 'field' }, el('span', {}, label), input,
    error ? el('small', { class: 'error' }, error) : null);
}

/** Readable message for a Firestore error. */
export function errorText(e) {
  if (e?.code === 'permission-denied') {
    return 'Not saved: refused by the security rules. The record may have been changed by '
      + 'someone else, or your account lacks permission. Please review and try again.';
  }
  if (e?.code === 'unavailable') return 'Not saved: no connection to Firebase. Check the internet.';
  return `Not saved: ${e?.message || e}`;
}
