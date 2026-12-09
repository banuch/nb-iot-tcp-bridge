// Wintek HES web page: plain JavaScript, no build step. Talks to the HES API on the
// same origin. People sign in with a user name and password (POST /login); the sign-in
// token is kept in sessionStorage (this browser tab only) and sent as a bearer token.
// Every value from the API is inserted as text (never as HTML).
'use strict';

const RANK = { viewer: 0, operator: 1, admin: 2 };
const TOKEN_KEY = 'hes_token';
let me = null;               // GET /me: {name, role, kind, display_name, must_change_password, expires_at}
let cleanups = [];           // timers of the current view, cleared on navigation
let liveFns = [];            // live parts of the current view, refreshed at the auto-refresh rate
let routeQuery = new URLSearchParams();   // ?a=b after the route (#/meters?online=false)

// ------------------------------------------------------------------ small storage helpers (per browser)
function pref(key, fallback) {
  try { const v = localStorage.getItem('hes_' + key); return v === null ? fallback : v; } catch (e) { return fallback; }
}
function setPref(key, value) {
  try { if (value === null) localStorage.removeItem('hes_' + key); else localStorage.setItem('hes_' + key, value); } catch (e) { /* private window */ }
}

// ------------------------------------------------------------------ DOM helpers
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className = v;
    else if (k === 'value') el.value = v;
    else if (k === 'checked' || k === 'disabled' || k === 'hidden' || k === 'required') el[k] = !!v;
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  add(el, children);
  return el;
}
function add(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const can = role => me && RANK[me.role] >= RANK[role];
const enc = encodeURIComponent;
const go = hash => { location.hash = hash; };
const $ = id => document.getElementById(id);

// ------------------------------------------------------------------ icons (24×24 stroke paths)
const C = (x, y, r) => `M${x - r} ${y}a${r} ${r} 0 1 0 ${2 * r} 0a${r} ${r} 0 1 0 ${-2 * r} 0`;
const ICONS = {
  menu: 'M4 6h16M4 12h16M4 18h16',
  dashboard: 'M3 3h7v9H3zM14 3h7v5h-7zM14 12h7v9h-7zM3 16h7v5H3z',
  network: C(12, 5, 2) + C(5, 19, 2) + C(19, 19, 2) + 'M12 7v5M5 17v-2.5h14V17M12 12v2.5',
  activity: 'M3 12h4l3-8 4 16 3-8h4',
  meter: 'M13 2 4 14h7l-1 8 9-12h-7z',
  modem: 'M3 14h18v6H3zM7 17h.01M11 17h.01M17 14V9M13.5 6.5a5 5 0 0 1 7 0',
  groups: 'M12 3 2 8l10 5 10-5zM2 12.5l10 5 10-5M2 17l10 5 10-5',
  factory: 'M3 21V10l6 4v-4l6 4V4h6v17zM7 17h2M13 17h2',
  sliders: 'M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1' + C(15, 6, 2) + C(9, 12, 2) + C(17, 18, 2),
  list: 'M8 6h13M8 12h13M8 18h13M3.5 6h.01M3.5 12h.01M3.5 18h.01',
  file: 'M14 3H6v18h12V7zM14 3v4h4M9 13h6M9 17h6',
  chart: 'M3 3v18h18M7 15l4-4 3 3 5-6',
  calendar: 'M3 5h18v16H3zM3 10h18M8 3v4M16 3v4',
  alert: 'M12 3 2 20h20zM12 10v4.5M12 17.5h.01',
  bell: 'M6 16v-5a6 6 0 0 1 12 0v5l2 2H4zM10 21h4',
  play: 'M7 4l13 8-13 8z',
  clock: C(12, 12, 9) + 'M12 7v5l3 2',
  copy: 'M8 8h12v12H8zM4 16V4h12',
  queue: 'M3 6h12M3 12h12M3 18h7M15 17l2 2 4-4',
  radio: C(12, 12, 2) + 'M7.8 7.8a6 6 0 0 0 0 8.4M16.2 7.8a6 6 0 0 1 0 8.4M4.9 4.9a10 10 0 0 0 0 14.2M19.1 4.9a10 10 0 0 1 0 14.2',
  failed: C(12, 12, 9) + 'M15 9l-6 6M9 9l6 6',
  upload: 'M12 16V4M7 9l5-5 5 5M4 20h16',
  pie: 'M12 3a9 9 0 1 0 9 9h-9zM15 2.6A9 9 0 0 1 21.4 9H15z',
  bars: 'M5 20V11M11 20V5M17 20v-7M2 20h20',
  check: C(12, 12, 9) + 'M8 12l3 3 5-6',
  shield: 'M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z',
  code: 'M8 7l-5 5 5 5M16 7l5 5-5 5M14 4l-4 16',
  globe: C(12, 12, 9) + 'M3 12h18M12 3c3.5 3.5 3.5 14.5 0 18M12 3c-3.5 3.5-3.5 14.5 0 18',
  scroll: 'M5 3h11l3 3v15H5zM9 9h6M9 13h6M9 17h4',
  settings: C(12, 12, 3) + 'M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9 7 7M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1',
  users: C(9, 8, 4) + 'M2 21c0-4 3-6 7-6s7 2 7 6M16 4a4 4 0 0 1 0 8M22 21c0-3-1.5-5-4-5.6',
  cpu: 'M6 6h12v12H6zM9.5 9.5h5v5h-5zM9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4',
  download: 'M12 4v12M7 11l5 5 5-5M4 20h16',
  search: C(11, 11, 7) + 'M20.5 20.5 16 16',
  sun: C(12, 12, 4) + 'M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5 19 19M5 19l1.5-1.5M17.5 6.5 19 5',
  moon: 'M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z',
  logout: 'M9 21H5V3h4M16 17l5-5-5-5M21 12H9',
  collapse: 'M11 17l-5-5 5-5M18 17l-5-5 5-5',
  refresh: 'M20 5v5h-5M4 19v-5h5M5.6 9A7 7 0 0 1 18 7.5L20 10M4 14l2 2.5A7 7 0 0 0 18.4 15',
  user: C(12, 8, 4) + 'M4 21c0-4 3.6-6 8-6s8 2 8 6',
  plus: 'M12 5v14M5 12h14',
  back: 'M19 12H5M11 6l-6 6 6 6',
  inbox: 'M3 13l3-8h12l3 8v6H3zM3 13h5l1.5 2.5h5L16 13h5',
  lock: 'M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4',
  key: C(7.5, 15.5, 4.5) + 'M10.7 12.3 20 3M16 7l3 3M14 9l2 2',
};
function icon(name, size = '') {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('class', 'icon' + (size ? ' ' + size : ''));
  svg.setAttribute('aria-hidden', 'true');
  const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  p.setAttribute('d', ICONS[name] || ICONS.list);
  svg.append(p);
  return svg;
}

// ------------------------------------------------------------------ formatting
function fmtTime(iso) {          // the API answers in the meter time zone: show it as given
  if (!iso) return '';
  return String(iso).slice(0, 16).replace('T', ' ');
}
function fmtVal(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  if (typeof v === 'object') return JSON.stringify(v);
  return String(v);
}
function yesNo(v, goodWhenTrue = true) {
  if (v === null || v === undefined) return h('span', { class: 'muted' }, 'unknown');
  return h('span', { class: (v === goodWhenTrue) ? 'ok' : 'bad' }, v ? 'yes' : 'no');
}
function badge(text, cls = '') { return h('span', { class: 'badge ' + cls }, text); }
// meter clock offset (meter - network time, s) as "−6 h 39 m", "+12 s"
function fmtDrift(d) {
  if (d === null || d === undefined) return '';
  const a = Math.abs(d), sign = d < 0 ? '−' : d > 0 ? '+' : '';
  if (a < 60) return sign + Math.round(a) + ' s';
  const hh = Math.floor(a / 3600), mm = Math.floor((a % 3600) / 60), ss = Math.round(a % 60);
  return sign + (hh ? `${hh} h ${mm} m` : `${mm} m${ss ? ' ' + ss + ' s' : ''}`);
}
const CLOCK_WARN_S = 300;
function driftBadge(d) {
  if (d === null || d === undefined) return h('span', { class: 'muted' }, 'not checked');
  return badge(fmtDrift(d) + (d < 0 ? ' behind' : d > 0 ? ' ahead' : ''), Math.abs(d) > CLOCK_WARN_S ? 'warn' : 'good');
}
const TIME_SRC = {
  session: ['clock read in the same session', ''], earlier: ['offset from an earlier clock check (this session\'s read failed)', 'info'],
  jump: ['the clock offset changed since the last check: time uncertain', 'warn'],
  backfill: ['stored before network time existed: offset from the nearest clock check', 'info'],
  none: ['no clock check: network time = meter time', 'warn'],
};
function onlinePill(v) {
  if (v === null || v === undefined) return badge('Unknown');
  return v ? badge('Online', 'ok') : badge('Offline', 'bad');
}
function enabledPill(v) { return v ? badge('Enabled', 'info plain') : badge('Disabled', 'plain'); }
function statusBadge(s) {
  const cls = { ok: 'ok', partial: 'warn', error: 'bad' }[s] || '';
  return badge(s || 'never', cls);
}
function jobBadge(s) {
  return badge(s, { done: 'ok', failed: 'bad', running: 'info', queued: 'warn' }[s] || '');
}

// ------------------------------------------------------------------ API
class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(method, path, body) {
  const token = sessionStorage.getItem(TOKEN_KEY);
  const opts = { method, headers: { Authorization: 'Bearer ' + token } };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  let r;
  try {
    r = await fetch(path, opts);
  } catch (e) {
    throw new ApiError(0, 'cannot reach the HES API: ' + e.message);
  }
  let data = null;
  try { data = await r.json(); } catch (e) { /* not JSON */ }
  if (r.status === 401 && path !== '/me') {
    signOut('You were signed out (the session ended, was idle too long or was closed by an admin): sign in again.');
    throw new ApiError(401, 'signed out');
  }
  if (!r.ok) {
    let msg = data && data.detail !== undefined ? data.detail : r.statusText;
    if (Array.isArray(msg)) msg = msg.map(d => (d.loc || []).slice(1).join('.') + ': ' + d.msg).join('\n');
    throw new ApiError(r.status, String(msg));
  }
  return data;
}
const qs = params => {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== '' && v !== null && v !== undefined) p.append(k, v);
  const s = p.toString();
  return s ? '?' + s : '';
};

// ------------------------------------------------------------------ feedback: messages, toasts, dialogs
// A message box under a form: msgBox.show(text, 'error'|'info'), msgBox.clear()
function msgBox() {
  const el = h('div', { class: 'msg', hidden: true, role: 'status' });
  el.show = (text, kind = 'error') => { el.className = 'msg ' + kind; el.textContent = text; el.hidden = false; };
  el.clear = () => { el.hidden = true; el.textContent = ''; };
  return el;
}
function toast(text, kind = 'info', ms = 6000) {
  const t = h('div', { class: 'toast ' + kind, role: kind === 'error' ? 'alert' : 'status' },
    icon(kind === 'error' ? 'alert' : kind === 'ok' ? 'check' : 'bell', 'sm'), h('span', {}, text));
  $('toasts').append(t);
  setTimeout(() => t.remove(), ms);
}
// A confirmation dialog: resolves true when the user confirms.
function ask(title, text, { ok = 'Confirm', danger = false } = {}) {
  const dlg = $('dialog');
  return new Promise(resolve => {
    const cancel = h('button', { type: 'button', value: 'cancel' }, 'Cancel');
    const yes = h('button', { type: 'submit', class: danger ? 'danger solid' : 'primary', value: 'ok' }, ok);
    const form = h('form', { method: 'dialog' }, h('h2', {}, title), text ? h('p', {}, text) : null,
      h('div', { class: 'actions' }, cancel, yes));
    cancel.addEventListener('click', () => dlg.close('cancel'));
    dlg.replaceChildren(form);
    dlg.returnValue = '';
    dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok'), { once: true });
    dlg.showModal();
    (danger ? cancel : yes).focus();
  });
}
// Run an async action from a button: disables it, shows errors in box (or a toast)
async function run(button, box, fn) {
  if (box) box.clear();
  if (button) button.disabled = true;
  try {
    return await fn();
  } catch (e) {
    if (e.status !== 401 && box) box.show(e.message, 'error');
    else if (e.status !== 401) toast(e.message, 'error');
  } finally {
    if (button) button.disabled = false;
  }
}

// ------------------------------------------------------------------ shared components
function pageHead(title, { sub = null, back = null, actions = [] } = {}) {
  return h('div', { class: 'page-head' },
    h('div', {},
      back ? h('a', { class: 'back', href: back[0] }, icon('back', 'sm'), back[1]) : null,
      h('h1', {}, title), sub ? h('div', { class: 'sub' }, sub) : null),
    actions.filter(Boolean).length ? h('div', { class: 'page-actions' }, actions) : null);
}
function panel(title, ...children) {
  return h('section', { class: 'panel' }, title ? h('h2', {}, title) : null, children);
}
function empty(title, text = '', ic = 'inbox') {
  return h('div', { class: 'empty' }, icon(ic, 'lg'), h('strong', {}, title), text ? h('span', { class: 'small' }, text) : null);
}
function skeleton() {
  return h('div', { class: 'skeleton', 'aria-label': 'Loading' }, h('div', { class: 'sk h' }),
    h('div', { class: 'sk block' }), h('div', { class: 'sk' }), h('div', { class: 'sk' }), h('div', { class: 'sk' }));
}
function errorState(message, retry) {
  return h('div', { class: 'msg error state-error' }, h('span', {}, message),
    retry ? h('button', { type: 'button', class: 'sm', onclick: retry }, icon('refresh', 'sm'), 'Retry') : null);
}
function primaryBtn(label, onclick, ic = 'plus') {
  return h('button', { type: 'button', class: 'primary', onclick }, icon(ic, 'sm'), label);
}

// columns: [header, value(row), td class]; a class of 'num' right-aligns. rowClass(row): a class
// for the row, e.g. 'row-bad' (a status edge)
function table(columns, rows, emptyText = 'Nothing here yet.', { rowClass = null } = {}) {
  if (!rows.length) return empty(emptyText);
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('thead', {}, h('tr', {}, columns.map(c => h('th', { class: c[2] === 'num' ? 'num' : null, scope: 'col' }, c[0])))),
    h('tbody', {}, rows.map(r => h('tr', { class: rowClass ? rowClass(r) : null }, columns.map(c => {
      const v = c[1](r);
      return h('td', { class: c[2] || null }, v instanceof Node ? v : fmtVal(v));
    }))))));
}

function field(label, input) { return h('label', { class: 'field' }, label, input); }
function checkbox(label, checked, attrs = {}) {
  const box = h('input', { type: 'checkbox', checked, ...attrs });
  return [h('label', { class: 'check' }, box, label), box];
}
function select(options, value, attrs = {}) {
  // options: [value] or [[value, label]]
  return h('select', attrs, options.map(o => {
    const [v, l] = Array.isArray(o) ? o : [o, o];
    return h('option', { value: v, selected: String(v) === String(value ?? '') ? true : null }, l);
  }));
}
function datalist(id, values) { return h('datalist', { id }, values.map(v => h('option', { value: v }))); }

// A list that loads page by page (API cursor). onRows(rows) after each page; the element has
// redraw() (render the loaded rows again) and morePages() (true once a second page is shown).
function pagedList(path, params, columns, emptyText, { onRows = null, rowClass = null } = {}) {
  const wrap = h('div', {}, skeleton());
  const more = h('button', { type: 'button', hidden: true }, 'Load more');
  const count = h('span');
  const box = msgBox();
  let rows = [], next = null, pages = 0;
  const draw = () => wrap.replaceChildren(table(columns, rows, emptyText, { rowClass }));
  async function load() {
    const data = await api('GET', path + qs({ ...params, limit: 200, cursor: next }));
    rows = rows.concat(data.items);
    next = data.next;
    pages++;
    draw();
    count.textContent = rows.length ? `Showing ${rows.length}${next ? '+' : ''}` : '';
    more.hidden = !next;
    if (onRows) onRows(rows, !!next);
  }
  more.addEventListener('click', () => run(more, box, load));
  const first = () => load().catch(e => {
    if (e.status !== 401) wrap.replaceChildren(errorState(e.message, () => { wrap.replaceChildren(skeleton()); first(); }));
  });
  first();
  const el = h('div', {}, wrap, h('div', { class: 'list-foot' }, count, more), box);
  el.redraw = () => { if (pages) draw(); };
  el.morePages = () => pages > 1;
  return el;
}

// ------------------------------------------------------------------ the two apps
// Each app's own script (dashboard/app.js, config/app.js) sets APP before the page starts:
//   { id, name, sub, icon, home,                  home: the hash opened by default
//     NAV: [[section, [[id, label, icon, href, minimum role], ...]], ...],
//     ROUTES: [[pattern, view, nav id, crumb from the match], ...],
//     METER_TABS: [[id, label, minimum role], ...], METER_TAB_VIEWS: {id: view(ctx)},
//     meterActions(ctx): extra buttons on the meter page (optional) }
const APPS = [
  ['dashboard', 'Meter data', 'chart', 'Readings, energy, alarms'],
  ['config', 'Configuration', 'settings', 'Meters, boards, reads, schedules'],
];
const appUrl = (id, hash = '') => `/ui/${id}/${hash}`;
let navCache = null;
function navItems() {
  return navCache || (navCache = APP.NAV.flatMap(([section, items]) => items.map(i => ({
    id: i[0], label: i[1], icon: i[2], href: i[3], role: i[4], section }))));
}
const navItem = id => navItems().find(i => i.id === id);

function renderNav(current) {
  $('nav').replaceChildren(...APP.NAV.map(([section]) => {
    const items = navItems().filter(i => i.section === section && can(i.role));
    if (!items.length) return null;
    return h('div', { class: 'nav-section' }, h('div', { class: 'nav-title' }, section), items.map(i =>
      h('a', { class: 'nav-item' + (i.id === current ? ' active' : ''), href: i.href, title: i.label,
        'aria-current': i.id === current ? 'page' : null },
      icon(i.icon), h('span', { class: 'nav-label' }, i.label))));
  }).filter(Boolean));
}

// The switch between the two apps (top bar); the sign-in is shared (same browser tab).
function renderAppSwitch() {
  $('appswitch').replaceChildren(...APPS.map(([id, label, ic, sub]) => h('a', {
    class: 'app-tab' + (id === APP.id ? ' on' : ''), href: appUrl(id), title: sub,
    'aria-current': id === APP.id ? 'page' : null }, icon(ic, 'sm'), h('span', {}, label))));
}

function renderCrumbs(current, extra) {
  const item = navItem(current);
  const parts = [];
  if (item) parts.push(h('li', {}, item.section));
  if (item) parts.push(h('li', {}, extra && item.href ? h('a', { href: item.href }, item.label) : item.label));
  if (extra) parts.push(h('li', {}, extra));
  $('crumbs').replaceChildren(...parts);
}

// ------------------------------------------------------------------ header tools
function applyTheme() {
  const t = pref('theme', null);
  if (t) document.documentElement.setAttribute('data-theme', t);
  else document.documentElement.removeAttribute('data-theme');
  const dark = t === 'dark';   // light unless the user picked dark (office desktops)
  $('theme').replaceChildren(icon(dark ? 'sun' : 'moon'));
  $('theme').title = dark ? 'Switch to light theme' : 'Switch to dark theme';
  return dark;
}
function tickClock() {
  const now = new Date();
  $('clock').textContent = now.toLocaleDateString(undefined, { day: '2-digit', month: 'short' }) + ' ' +
    now.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false });
  $('clock').title = 'This computer\'s time (' + Intl.DateTimeFormat().resolvedOptions().timeZone + '). Times in tables are in the meter time zone.';
}
let liveTimer = null;
function setLiveRate() {
  clearInterval(liveTimer);
  const s = Number($('refresh').value);
  setPref('refresh', String(s));
  if (s > 0) liveTimer = setInterval(() => liveFns.forEach(f => f()), s * 1000);
}
// register a live part of the current view: refreshed at the header's auto-refresh rate
function live(fn) { liveFns.push(() => fn().catch(() => {})); }

function setupShell() {
  $('brand-mark').replaceChildren(icon('meter'));
  $('menu').replaceChildren(icon('menu'));
  $('collapse').replaceChildren(icon('collapse'));
  $('gsearch-icon').replaceChildren(icon('search', 'sm'));
  $('refresh-icon').replaceChildren(icon('refresh', 'sm'));
  $('user-icon').replaceChildren(icon('user', 'sm'));
  $('signout').replaceChildren(icon('logout'));
  applyTheme();
  $('theme').addEventListener('click', () => {
    setPref('theme', document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
    applyTheme();
  });
  const app = $('app');
  app.classList.toggle('collapsed', pref('collapsed', '0') === '1');
  $('collapse').addEventListener('click', () => {
    const c = !app.classList.contains('collapsed');
    app.classList.toggle('collapsed', c);
    setPref('collapsed', c ? '1' : '0');
    $('collapse').title = c ? 'Expand sidebar' : 'Collapse sidebar';
    $('collapse').setAttribute('aria-label', $('collapse').title);
  });
  const closeNav = () => { app.classList.remove('nav-open'); $('backdrop').hidden = true; };
  $('menu').addEventListener('click', () => { app.classList.add('nav-open'); $('backdrop').hidden = false; });
  $('backdrop').addEventListener('click', closeNav);
  $('nav').addEventListener('click', e => { if (e.target.closest('a')) closeNav(); });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') closeNav();
    if (e.key === '/' && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName) && !$('app').hidden) {
      e.preventDefault(); $('gsearch-input').focus();
    }
  });
  $('brand').href = APP.home;
  $('brand-name').textContent = APP.name;
  $('brand-sub').textContent = APP.sub;
  renderAppSwitch();
  $('refresh').value = pref('refresh', '5');
  $('refresh').addEventListener('change', setLiveRate);
  $('gsearch').addEventListener('submit', async e => {
    e.preventDefault();
    const s = $('gsearch-input').value.trim();
    if (!s) return;
    try {
      await api('GET', '/meters/' + enc(s));
      $('gsearch-input').value = '';
      $('gsearch-input').blur();
      go('#/meters/' + enc(s));
    } catch (err) {
      if (err.status === 404) toast(`No meter with serial ${s}.`, 'error');
      else if (err.status !== 401) toast(err.message, 'error');
    }
  });
  $('signout').addEventListener('click', () => signOut());
  const pw = h('button', { type: 'button', id: 'chpw', class: 'icon-btn', title: 'Change password',
    'aria-label': 'Change password', hidden: true, onclick: () => changePasswordDialog() }, icon('key'));
  $('signout').before(pw);
  tickClock();
  setInterval(tickClock, 15000);
}

// ------------------------------------------------------------------ sign in / out
function signOut(message) {
  const token = sessionStorage.getItem(TOKEN_KEY);
  // end the session on the server too (an API token pasted in an older page is left alone)
  if (token && token.startsWith('hesu_')) {
    fetch('/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + token } }).catch(() => {});
  }
  sessionStorage.removeItem(TOKEN_KEY);
  me = null;
  clearInterval(serviceTimer);
  clearInterval(liveTimer);
  $('banner').hidden = true;
  renderLogin(message);
}

// ------------------------------------------------------------------ HES service health (header dot and banner)
let serviceTimer = null;
let serviceOk = true;

async function checkService() {
  const banner = $('banner'), health = $('health');
  let s;
  try { s = await api('GET', '/service'); } catch (e) {
    health.className = 'health bad';
    health.querySelector('.health-text').textContent = 'API unreachable';
    return;
  }
  serviceOk = s.ok;
  health.className = 'health ' + (s.ok ? 'ok' : 'bad');
  health.querySelector('.health-text').textContent = s.ok ? 'Service running' : 'Service down';
  health.title = s.ok ? `HES service running on ${s.host || '?'} (${s.workers || '?'} workers), last seen ${fmtTime(s.last_seen)}`
    : s.message;
  if (s.ok) { banner.hidden = true; return; }
  banner.replaceChildren(icon('alert'), h('div', {},
    'HES service not running: queued reads wait until it runs',
    s.due_jobs ? ` (${s.due_jobs} waiting).` : '.',
    h('span', { class: 'muted' }, ' ', s.message[0].toUpperCase() + s.message.slice(1),
      s.last_seen ? `, last seen ${fmtTime(s.last_seen)}` : '', '.',
      can('operator') ? ' Start it on the server: systemctl enable --now hes-service' : '')));
  banner.hidden = false;
}

function loginBrand() {
  return h('div', { class: 'login-brand' }, h('span', { class: 'brand-mark' }, icon('meter')),
    h('div', { class: 'brand-text' }, h('span', { class: 'brand-name' }, 'Wintek HES'),
      h('span', { class: 'brand-sub' }, 'Smart Meter Head-End System')));
}
function showLoginCard(card) {
  $('app').hidden = true;
  const login = $('login');
  login.hidden = false;
  login.replaceChildren(h('div', {}, card, h('div', { class: 'login-foot' }, 'WINTEK SOLUTIONS')));
}

function renderLogin(message) {
  const user = h('input', { autocomplete: 'username', required: true, autocapitalize: 'none', spellcheck: 'false' });
  const pass = h('input', { type: 'password', autocomplete: 'current-password', required: true });
  const box = msgBox();
  if (message) box.show(message, 'error');
  const btn = h('button', { type: 'submit', class: 'primary' }, icon('lock', 'sm'), 'Sign in');
  const form = h('form', { class: 'login-card', onsubmit: async e => {
    e.preventDefault();
    await run(btn, box, async () => {
      let r, data = null;
      try {
        r = await fetch('/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ username: user.value.trim(), password: pass.value }) });
      } catch (err) {
        throw new Error('cannot reach the HES API: ' + err.message);
      }
      try { data = await r.json(); } catch (err) { /* not JSON */ }
      if (!r.ok) {
        pass.value = '';
        pass.focus();
        throw new Error(data && typeof data.detail === 'string' ? data.detail[0].toUpperCase() + data.detail.slice(1) + '.'
          : 'Sign-in failed (' + r.status + ').');
      }
      sessionStorage.setItem(TOKEN_KEY, data.token);
      me = await api('GET', '/me');
      afterSignIn();
    });
  } },
    loginBrand(), h('h2', {}, 'Sign in'),
    field('User name', user), field('Password', pass), h('div', { class: 'actions' }, btn), box,
    h('p', { class: 'muted small' }, 'You stay signed in in this browser tab until you sign out, for at most 12 hours ',
      '(8 hours without using the page). Forgot your password? Ask an administrator to reset it.'));
  showLoginCard(form);
  user.focus();
}

function afterSignIn() {
  if (me.must_change_password) { renderChangePassword(true); return; }
  if (!location.hash || location.hash === '#/login') go(APP.home);
  start();
}

// A form to change the signed-in user's own password. forced: shown instead of the app
// (an admin set the password); otherwise inside a dialog.
function passwordForm(forced, done) {
  const cur = h('input', { type: 'password', autocomplete: 'current-password', required: true });
  const nw = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10 });
  const again = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10 });
  const box = msgBox();
  const btn = h('button', { type: 'submit', class: 'primary' }, icon('key', 'sm'), 'Change password');
  const form = h('form', { class: forced ? 'login-card' : '', onsubmit: e => {
    e.preventDefault();
    run(btn, box, async () => {
      if (nw.value !== again.value) throw new Error('The two new passwords differ.');
      const r = await api('POST', '/me/password', { current_password: cur.value, new_password: nw.value });
      done(r);
    });
  } },
    forced ? loginBrand() : null,
    h('h2', {}, forced ? 'Choose a new password' : 'Change password'),
    forced ? h('p', { class: 'muted small' }, 'Your password was set by an administrator: choose your own before you go on.') : null,
    field(forced ? 'Password you were given' : 'Current password', cur),
    field('New password (at least 10 characters)', nw), field('New password again', again),
    h('div', { class: 'actions' },
      forced ? null : h('button', { type: 'button', onclick: () => $('dialog').close() }, 'Cancel'), btn), box,
    h('p', { class: 'muted small' }, 'Use a long password you use nowhere else; a few unrelated words work well. ',
      'Your other sign-ins end; this one stays.'),
    forced ? h('div', { class: 'actions' }, h('button', { type: 'button', onclick: () => signOut() }, 'Sign out')) : null);
  return [form, cur];
}
function renderChangePassword() {
  const [form, cur] = passwordForm(true, () => {
    me.must_change_password = false;
    toast('Password changed.', 'ok');
    afterSignIn();
  });
  showLoginCard(form);
  cur.focus();
}
function changePasswordDialog() {
  const dlg = $('dialog');
  const [form, cur] = passwordForm(false, r => {
    dlg.close();
    toast('Password changed.' + (r.other_sessions_ended ? ` ${plural(r.other_sessions_ended, 'other sign-in')} ended.` : ''), 'ok');
  });
  dlg.replaceChildren(form);
  dlg.showModal();
  cur.focus();
}

// ------------------------------------------------------------------ OBIS names (GET /names)
// IS 15959 names, admin edits, per-model names and model object names, resolved by the API.
// NAMES is the map of the page on screen: the general one, or the open meter's model's.
const nameMaps = {};
let NAMES = {};
function loadNames(model) {
  if (!nameMaps[model]) {
    nameMaps[model] = api('GET', '/names' + qs(model ? { model } : {})).then(r => r.names)
      .catch(e => { delete nameMaps[model]; if (e.status === 401) throw e; return {}; });
  }
  return nameMaps[model].then(n => { NAMES = n; return n; });
}
function forgetNames() { for (const k of Object.keys(nameMaps)) delete nameMaps[k]; }
// "code" or "code:attr" (attribute 5 of a demand register: its time)
function nameOf(key) {
  const [obis, attr] = String(key).split(':');
  const n = NAMES[obis];
  if (!n) return null;
  return attr === undefined ? n : attr === '5' ? n + ' time' : `${n} (attribute ${attr})`;
}

function route() {
  cleanups.forEach(f => f());
  cleanups = [];
  liveFns = [];
  if (!me) return;
  if (!location.hash || location.hash === '#/' || location.hash === '#/login') { location.replace(APP.home); return; }
  const view = $('view');
  const [path, query] = location.hash.split('?');
  routeQuery = new URLSearchParams(query || '');
  hideTip();
  for (const [re, fn, navId, crumb] of APP.ROUTES) {
    const m = path.match(re);
    if (m) {
      sessionStorage.removeItem('hes_bounced');
      const args = m.slice(1).map(decodeURIComponent);
      const id = navId || args[0];
      renderNav(id);
      renderCrumbs(id, crumb ? crumb(...args) : null);
      const item = navItem(id);
      document.title = (crumb ? crumb(...args) + ' · ' : '') + (item ? item.label + ' · ' : '') + APP.name + ' · Wintek HES';
      view.replaceChildren(skeleton());
      loadNames('').then(() => fn(...args)).then(node => {
        if (node) view.replaceChildren(node);
      }).catch(e => {
        if (e.status !== 401) view.replaceChildren(errorState(e.message, route));
      });
      window.scrollTo(0, 0);
      return;
    }
  }
  // Not a page of this app: the other app may have it (old links, links between the apps).
  // Once only: a hash neither app knows stops at "No such page".
  if (sessionStorage.getItem('hes_bounced') !== location.hash) {
    sessionStorage.setItem('hes_bounced', location.hash);
    location.replace(appUrl(APPS.find(a => a[0] !== APP.id)[0], location.hash));
    return;
  }
  renderNav(null);
  renderCrumbs(null);
  view.replaceChildren(empty('No such page', 'Pick a page in the sidebar.', 'alert'));
}

function every(ms, fn) {
  const t = setInterval(fn, ms);
  cleanups.push(() => clearInterval(t));
}

// ------------------------------------------------------------------ charts (hand-drawn SVG / HTML, no library)
const SVGNS = 'http://www.w3.org/2000/svg';
function s(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v !== null && v !== undefined) el.setAttribute(k, v);
  for (const c of kids.flat(Infinity)) if (c !== null && c !== undefined && c !== false)
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}
const nf = new Intl.NumberFormat();
const fmtNum = v => (v === null || v === undefined) ? '—' : nf.format(v);
const fmtPct = v => (v === null || v === undefined) ? '—' : v.toFixed(1) + ' %';

function niceTicks(max, count = 4) {
  if (!(max > 0)) return [0, 1];
  const raw = max / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(st => st >= raw);
  const ticks = [];
  for (let v = 0; v <= max + step * 0.001 || ticks.length < 2; v += step) ticks.push(+v.toFixed(10));
  if (ticks[ticks.length - 1] < max) ticks.push(ticks[ticks.length - 1] + step);
  return ticks;
}

// one shared tooltip; rows: [swatch class or null, label, value]
function showTip(evt, title, rows) {
  const tip = $('tip');
  tip.replaceChildren(h('div', { class: 'tip-title' }, title), ...rows.map(([cls, label, value]) =>
    h('div', { class: 'tip-row' }, cls ? h('span', { class: 'sw ' + cls }) : h('span', { class: 'sw none' }),
      h('span', {}, label), h('b', {}, value))));
  tip.hidden = false;
  const pad = 14, r = tip.getBoundingClientRect();
  let x = evt.clientX + pad, y = evt.clientY + pad;
  if (x + r.width > innerWidth - 8) x = evt.clientX - r.width - pad;
  if (y + r.height > innerHeight - 8) y = evt.clientY - r.height - pad;
  tip.style.left = Math.max(8, x) + 'px';
  tip.style.top = Math.max(8, y) + 'px';
}
function hideTip() { $('tip').hidden = true; }

// A box that draws its chart at its own width (and again when that changes)
function chartBox(label, draw) {
  const box = h('div', { class: 'chart', role: 'img', 'aria-label': label });
  let w = 0;
  const ro = new ResizeObserver(() => {
    const nw = Math.floor(box.clientWidth);
    if (nw > 0 && nw !== w) { w = nw; box.replaceChildren(draw(w)); }
  });
  ro.observe(box);
  cleanups.push(() => ro.disconnect());
  return box;
}
function legend(items) {   // [[class, label]]
  return h('div', { class: 'legend' }, items.map(([cls, label]) => h('span', {}, h('span', { class: 'sw ' + cls }), label)));
}
// rectangle with rounded top corners (data end), square at the baseline
function barPath(x, y, w, hgt, r) {
  r = Math.min(r, w / 2, hgt);
  return `M${x} ${y + hgt}V${y + r}Q${x} ${y} ${x + r} ${y}H${x + w - r}Q${x + w} ${y} ${x + w} ${y + r}V${y + hgt}Z`;
}

// Stacked columns: successful / failed / cancelled reads per bucket
function readsChart(buckets, bucket) {
  const series = [['done', 'Successful', 'm-good'], ['failed', 'Failed', 'm-bad'], ['cancelled', 'Cancelled', 'm-none']];
  const label = b => bucket === 'hour' ? b.start.slice(11, 16) : b.start.slice(5, 10);
  const full = b => bucket === 'hour' ? b.start.slice(0, 16).replace('T', ' ') : b.start.slice(0, 10);
  return chartBox('Reads per ' + bucket + ': successful, failed and cancelled', w => {
    const H = 220, L = 40, R = 8, T = 10, B = 24, iw = w - L - R, ih = H - T - B;
    const ticks = niceTicks(Math.max(1, ...buckets.map(b => b.done + b.failed + b.cancelled)));
    const top = ticks[ticks.length - 1], y = v => T + ih - (v / top) * ih;
    const slot = iw / Math.max(1, buckets.length), bw = Math.max(2, Math.min(24, slot * 0.68));
    const svg = s('svg', { viewBox: `0 0 ${w} ${H}`, width: w, height: H, class: 'viz' });
    ticks.forEach(t => svg.append(s('line', { x1: L, x2: w - R, y1: y(t), y2: y(t), class: t ? 'grid' : 'axis-line' }),
      s('text', { x: L - 6, y: y(t) + 4, class: 'tick', 'text-anchor': 'end' }, fmtNum(t))));
    const every = Math.max(1, Math.ceil(52 / slot));
    buckets.forEach((b, i) => {
      const cx = L + slot * i + slot / 2;
      if (i % every === 0) svg.append(s('text', { x: cx, y: H - 6, class: 'tick', 'text-anchor': 'middle' }, label(b)));
      let base = 0;
      const segs = series.filter(([k]) => b[k] > 0);
      segs.forEach(([k, , cls], j) => {
        const y0 = y(base), y1 = y(base + b[k]);
        const gap = j > 0 ? 2 : 0;                    // 2px surface gap between stacked segments
        const hh = Math.max(0, y0 - y1 - gap);
        svg.append(j === segs.length - 1
          ? s('path', { d: barPath(cx - bw / 2, y1, bw, hh, 3), class: cls })
          : s('rect', { x: cx - bw / 2, y: y1, width: bw, height: hh, class: cls }));
        base += b[k];
      });
      const hit = s('rect', { x: L + slot * i, y: T, width: slot, height: ih, class: 'hit' });
      hit.addEventListener('mousemove', e => showTip(e, full(b), [
        ...series.map(([k, name, cls]) => [cls, name, fmtNum(b[k])]),
        [null, 'Success rate', fmtPct(b.success_rate)]]));
      hit.addEventListener('mouseleave', hideTip);
      svg.append(hit);
    });
    return svg;
  });
}

// Line: daily success rate, 0–100 %, crosshair + tooltip
function rateChart(buckets) {
  return chartBox('Daily read success rate', w => {
    const H = 200, L = 40, R = 12, T = 10, B = 24, iw = w - L - R, ih = H - T - B;
    const n = buckets.length, x = i => L + (n <= 1 ? iw / 2 : (i / (n - 1)) * iw), y = v => T + ih - (v / 100) * ih;
    const svg = s('svg', { viewBox: `0 0 ${w} ${H}`, width: w, height: H, class: 'viz' });
    [0, 25, 50, 75, 100].forEach(t => svg.append(s('line', { x1: L, x2: w - R, y1: y(t), y2: y(t), class: t ? 'grid' : 'axis-line' }),
      s('text', { x: L - 6, y: y(t) + 4, class: 'tick', 'text-anchor': 'end' }, t + '%')));
    const every = Math.max(1, Math.ceil(56 / (iw / Math.max(1, n - 1))));
    buckets.forEach((b, i) => { if (i % every === 0 || i === n - 1) svg.append(s('text', { x: x(i), y: H - 6, class: 'tick', 'text-anchor': i === n - 1 ? 'end' : 'middle' }, b.start.slice(5, 10))); });
    // line broken where a day had no reads
    let d = '', pen = false;
    buckets.forEach((b, i) => {
      if (b.success_rate === null) { pen = false; return; }
      d += (pen ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(b.success_rate).toFixed(1);
      pen = true;
    });
    svg.append(s('path', { d, class: 'line' }));
    buckets.forEach((b, i) => { if (b.success_rate !== null) svg.append(s('circle', { cx: x(i), cy: y(b.success_rate), r: 4, class: 'dot' })); });
    const cross = s('line', { y1: T, y2: T + ih, class: 'crosshair', visibility: 'hidden' });
    svg.append(cross);
    const hit = s('rect', { x: L, y: T, width: iw, height: ih, class: 'hit' });
    hit.addEventListener('mousemove', e => {
      const box = svg.getBoundingClientRect(), px = (e.clientX - box.left) * (w / box.width);
      const i = Math.max(0, Math.min(n - 1, Math.round(n <= 1 ? 0 : ((px - L) / iw) * (n - 1))));
      const b = buckets[i];
      cross.setAttribute('x1', x(i)); cross.setAttribute('x2', x(i)); cross.setAttribute('visibility', 'visible');
      showTip(e, b.start.slice(0, 10), [['m-good', 'Success rate', fmtPct(b.success_rate)],
        [null, 'Successful', fmtNum(b.done)], [null, 'Failed', fmtNum(b.failed)]]);
    });
    hit.addEventListener('mouseleave', () => { hideTip(); cross.setAttribute('visibility', 'hidden'); });
    svg.append(hit);
    return svg;
  });
}

// Horizontal bars (HTML): rows [label, value, tooltip rows, href]
function hbars(rows, emptyText, cls = 'm-good') {
  if (!rows.length) return empty(emptyText, '', 'bars');
  const max = Math.max(1, ...rows.map(r => r[1]));
  return h('div', { class: 'hbars' }, rows.map(([label, value, tip, href]) => {
    const fill = h('span', { class: 'hbar-fill ' + cls });
    fill.style.width = Math.max(1, (value / max) * 100) + '%';
    const row = h(href ? 'a' : 'div', { class: 'hbar', href: href || null },
      h('span', { class: 'hbar-label', title: label }, label), h('span', { class: 'hbar-track' }, fill),
      h('span', { class: 'hbar-val' }, fmtNum(value)));
    if (tip) {
      row.addEventListener('mousemove', e => showTip(e, label, tip));
      row.addEventListener('mouseleave', hideTip);
    }
    return row;
  }));
}

// One 100 % bar split into parts: [[class, label, value, href]]
function splitBar(parts, unit = 'Meters') {
  const total = parts.reduce((a, p) => a + p[2], 0);
  const bar = h('div', { class: 'split' });
  parts.filter(p => p[2] > 0).forEach(([cls, label, v]) => {
    const seg = h('span', { class: 'split-seg ' + cls });
    seg.style.flexGrow = String(v);
    seg.addEventListener('mousemove', e => showTip(e, label, [[cls, unit, fmtNum(v)],
      [null, 'Share', fmtPct(total ? 100 * v / total : null)]]));
    seg.addEventListener('mouseleave', hideTip);
    bar.append(seg);
  });
  if (!total) bar.append(h('span', { class: 'split-seg m-none' }));
  return h('div', {}, bar, h('div', { class: 'split-legend' }, parts.map(([cls, label, v, href]) =>
    h(href ? 'a' : 'span', { class: 'split-item', href: href || null }, h('span', { class: 'sw ' + cls }),
      h('span', { class: 'muted' }, label), h('b', {}, fmtNum(v)),
      h('span', { class: 'muted small' }, total ? ' ' + Math.round(100 * v / total) + '%' : '')))));
}

// ------------------------------------------------------------------ dashboard
const DASH_RANGES = [['today', 'Today'], ['24h', '24 h'], ['7d', '7 days'], ['30d', '30 days']];

// from / bucket for a range, from the API's own clock and time zone (summary.as_of)
function dashRange(range, asOf) {
  const day = asOf.slice(0, 10), off = asOf.slice(19).replace(/^\.\d+/, '') || 'Z';
  const minusDays = n => {
    const d = new Date(day + 'T00:00:00Z');
    d.setUTCDate(d.getUTCDate() - n);
    return d.toISOString().slice(0, 10) + 'T00:00:00' + off;
  };
  if (range === '24h') {
    const t = new Date(Date.now() - 864e5);
    t.setSeconds(0, 0);
    return { from: t.toISOString(), bucket: 'hour' };
  }
  if (range === '7d') return { from: minusDays(6), bucket: 'day' };
  if (range === '30d') return { from: minusDays(29), bucket: 'day' };
  return { from: minusDays(0), bucket: 'hour' };
}

function trend(cur, prev, upIsGood, unit = '') {
  if (prev === null || prev === undefined || cur === null || cur === undefined) return null;
  const d = Math.round((cur - prev) * 10) / 10;
  if (d === 0) return h('span', { class: 'trend' }, '= same as yesterday');
  const good = (d > 0) === upIsGood;
  return h('span', { class: 'trend ' + (good ? 'ok' : 'bad') }, (d > 0 ? '▲ ' : '▼ ') + fmtNum(Math.abs(d)) + unit + ' vs yesterday');
}
function kpi({ label, value, ic, tone = '', sub = null, tr = null, href = null, title = null }) {
  return h(href ? 'a' : 'div', { class: 'kpi ' + tone, href, title },
    h('div', { class: 'kpi-top' }, h('span', { class: 'kpi-icon' }, icon(ic, 'sm')), h('span', { class: 'kpi-label' }, label)),
    h('div', { class: 'kpi-value' }, value), sub ? h('div', { class: 'kpi-sub' }, sub) : null, tr);
}
function card(title, sub, body, extra = null, cls = '') {
  return h('section', { class: 'panel card ' + cls },
    h('div', { class: 'card-head' }, h('div', {}, h('h2', {}, title), sub ? h('div', { class: 'muted small' }, sub) : null), extra),
    body);
}

// ------------------------------------------------------------------ meters
// Download a CSV export from the API (the token goes in a header, so not a plain link)
async function downloadCsv(button, path, params, filename) {
  await run(button, null, async () => {
    let r;
    try {
      r = await fetch(path + qs({ ...params, format: 'csv' }),
        { headers: { Authorization: 'Bearer ' + sessionStorage.getItem(TOKEN_KEY) } });
    } catch (e) { throw new Error('cannot reach the HES API: ' + e.message); }
    if (r.status === 401) { signOut('You were signed out: sign in again.'); return; }
    if (!r.ok) {
      let msg = r.statusText;
      try { const d = await r.json(); if (d.detail !== undefined) msg = typeof d.detail === 'string' ? d.detail : JSON.stringify(d.detail); } catch (e) { /* not JSON */ }
      throw new Error(msg);
    }
    const url = URL.createObjectURL(await r.blob());
    const a = h('a', { href: url, download: filename, hidden: true });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    toast(`Downloaded ${filename}.`, 'ok', 3000);
  });
}
function csvBtn(onclick) {
  const b = h('button', { type: 'button', onclick: () => onclick(b) }, icon('download', 'sm'), 'Export CSV');
  return b;
}

const READ_KIND_OPTIONS = [['instant', 'Instant values'], ['profile', 'Load profile'], ['events', 'Event logs'],
  ['nameplate', 'Name plate'], ['tariff', 'Tariff zones'], ['clock', 'Clock'], ['objects', 'Object list']];
const readKindLabel = k => (READ_KIND_OPTIONS.find(o => o[0] === k) || [k, k])[1].toLowerCase();

function jobBy(x) {
  return x.schedule ? 'schedule ' + x.schedule : `${x.source}${x.requested_by ? ':' + x.requested_by : ''}`;
}
const JOB_COLUMNS = [
  ['Job', x => x.job_id, 'num'], ['Kind', x => x.kind], ['Status', x => jobBadge(x.status)],
  ['Created', x => fmtTime(x.created_at)], ['Finished', x => fmtTime(x.finished_at)], ['By', jobBy],
  ['Error', x => x.error || '', 'wrap'],
];
function sevBadge(s) { return badge(s, { error: 'bad', warning: 'warn', info: 'info' }[s] || ''); }
// error / warning events stay open until an operator acknowledges them; info events never need it
function ackCell(e) {
  if (e.open) return badge('Open', e.severity === 'error' ? 'bad' : 'warn');
  if (!e.acked_at) return '';
  return h('span', { class: 'ack', title: e.ack_note ? 'Note: ' + e.ack_note : null },
    badge('Acknowledged', 'ok plain'), h('span', { class: 'muted small' }, ` ${e.acked_by} · ${fmtTime(e.acked_at)}`),
    e.ack_note ? h('div', { class: 'muted small' }, e.ack_note) : null);
}
const EVENT_COLUMNS = [
  ['Time', e => fmtTime(e.ts)], ['Severity', e => sevBadge(e.severity)], ['Kind', e => h('span', { class: 'mono' }, e.kind)],
  ['Message', e => e.message || '', 'wrap'], ['Status', ackCell, 'wrap'], ['Job', e => e.job_id ?? '', 'num'],
];
const EVENT_STATUS = [['open', 'Unacknowledged'], ['acked', 'Acknowledged'], ['all', 'All']];

// Ask for an optional note: resolves the note ('' when none) or null when cancelled.
function askNote(title, text, ok) {
  const dlg = $('dialog');
  return new Promise(resolve => {
    const note = h('textarea', { rows: 3, maxlength: 500, placeholder: 'Optional: why, what was done (shown with the event)' });
    const cancel = h('button', { type: 'button', value: 'cancel' }, 'Cancel');
    const yes = h('button', { type: 'submit', class: 'primary', value: 'ok' }, ok);
    const form = h('form', { method: 'dialog' }, h('h2', {}, title), text ? h('p', {}, text) : null,
      field('Note', note), h('div', { class: 'actions' }, cancel, yes));
    cancel.addEventListener('click', () => dlg.close('cancel'));
    dlg.replaceChildren(form);
    dlg.returnValue = '';
    dlg.addEventListener('close', () => resolve(dlg.returnValue === 'ok' ? note.value.trim() : null), { once: true });
    dlg.showModal();
    note.focus();
  });
}

// An event list; operators tick open events and acknowledge them. onRows(rows, more) after each page.
function eventTable(params, columns, { emptyText = 'No events match.', onChange = null, onRows = null } = {}) {
  const op = can('operator');
  const selected = new Set();            // event_id of open events
  let rows = [], list = null;
  const openRows = () => rows.filter(e => e.open);
  const allBox = h('input', { type: 'checkbox', 'aria-label': 'Select all loaded open events', onchange: () => {
    openRows().forEach(e => allBox.checked ? selected.add(e.event_id) : selected.delete(e.event_id));
    list.redraw(); bar();
  } });
  const nSel = h('strong');
  const ackBtn = h('button', { type: 'button', class: 'primary', onclick: async () => {
    const ids = [...selected];
    const note = await askNote(`Acknowledge ${plural(ids.length, 'event')}?`,
      'They stop counting as open alarms. Your name, the time and the note are kept with each event.', 'Acknowledge');
    if (note === null) return;
    run(ackBtn, null, async () => {
      const r = await api('POST', '/events/ack', { event_ids: ids, note: note || null });
      toast(`${plural(r.acked, 'event')} acknowledged` + (r.acked < ids.length ? `, ${ids.length - r.acked} had been acknowledged already` : '') + '.', 'ok');
      done();
    });
  } }, icon('check', 'sm'), 'Acknowledge');
  const selBar = h('div', { class: 'bulk-bar', hidden: true }, h('span', {}, nSel, ' selected'), ackBtn,
    h('button', { type: 'button', class: 'link', onclick: () => { selected.clear(); list.redraw(); bar(); } }, 'Clear selection'));
  function bar() {
    nSel.textContent = String(selected.size);
    selBar.hidden = !selected.size;
    ackBtn.replaceChildren(icon('check', 'sm'), `Acknowledge ${selected.size}`);
    const o = openRows();
    allBox.disabled = !o.length;
    allBox.checked = o.length > 0 && o.every(e => selected.has(e.event_id));
    allBox.indeterminate = !allBox.checked && o.some(e => selected.has(e.event_id));
  }
  const cols = [op ? [allBox, e => e.open ? h('input', { type: 'checkbox', checked: selected.has(e.event_id), 'aria-label': 'Select event ' + e.event_id,
    onchange: ev => { if (ev.target.checked) selected.add(e.event_id); else selected.delete(e.event_id); bar(); } }) : '', 'sel'] : null,
  ...columns].filter(Boolean);
  const wrap = h('div');
  function load() {
    selected.clear(); rows = [];
    list = pagedList('/events', params(), cols, emptyText, { onRows: (r, more) => { rows = r; bar(); if (onRows) onRows(r, more); },
      rowClass: eventRowClass });
    wrap.replaceChildren(list);
    bar();
  }
  function done() { load(); if (onChange) onChange(); }
  load();
  return { node: h('div', {}, op ? selBar : null, wrap), reload: load, done };
}

// an event row: open errors red, open warnings amber, acknowledged ones muted
function eventRowClass(e) {
  if (!e.open) return e.severity === 'error' || e.severity === 'warning' ? 'row-acked' : null;
  return e.severity === 'error' ? 'row-bad' : e.severity === 'warning' ? 'row-warn' : null;
}

// The filter bar of a list page: the fields, then (right) extra items and a Reset button that
// shows only while a filter differs from its default. fields: [[label, element, default], ...]
// (default '' when left out); onReset() after the fields are back to their defaults.
function filterBar(fields, { end = [], onReset = null } = {}) {
  const els = fields.map(f => f[1]);
  const isSet = () => fields.some(([, el, def = '']) => el.value !== def);
  const reset = h('button', { type: 'button', class: 'link', title: 'Back to the default filters', onclick: () => {
    fields.forEach(([, el, def = '']) => { el.value = def; });
    sync();
    if (onReset) onReset();
  } }, icon('refresh', 'sm'), 'Reset filters');
  const sync = () => { reset.hidden = !isSet(); };
  els.forEach(el => { el.addEventListener('change', sync); el.addEventListener('input', sync); });
  sync();
  const bar = h('div', { class: 'panel toolbar filter-bar' }, fields.map(([label, el]) => label ? field(label, el) : el),
    h('div', { class: 'toolbar-end' }, ...end.filter(Boolean), reset));
  bar.sync = sync;
  return bar;
}

// open alarms (HES events, not acknowledged) and conditions the meter logged as occurred and
// not restored (tamper, supply), above the meter's tabs. goTab(id): a click handler or null.
function alertStrip(m, goTab) {
  const al = m.open_alarms || { errors: 0, warnings: 0 }, conds = m.open_conditions || [];
  if (!al.errors && !al.warnings && !conds.length) {
    return h('div', { class: 'alert-strip ok' }, icon('check', 'sm'), 'No open alarms and no open meter conditions.');
  }
  const link = (id, text) => { const f = goTab(id); return f ? h('button', { type: 'button', class: 'link', onclick: f }, text) : text; };
  const parts = [];
  if (al.errors) parts.push(badge(`${al.errors} open error${al.errors === 1 ? '' : 's'}`, 'bad'));
  if (al.warnings) parts.push(badge(`${al.warnings} open warning${al.warnings === 1 ? '' : 's'}`, 'warn'));
  const condBadges = conds.map(c => h('span', { title: `${c.category} · code ${c.code} · since ${fmtTime(c.ts)} (meter time)` },
    badge(`${c.name} since ${fmtTime(c.ts)}`, c.severity === 'error' ? 'bad' : 'warn')));
  return h('div', { class: 'alert-strip ' + (al.errors || conds.some(c => c.severity === 'error') ? 'bad' : 'warn') },
    icon('alert', 'sm'),
    parts.length ? h('span', { class: 'alert-group' }, h('b', {}, 'Alarms'), ...parts, link('events', 'See alarms')) : null,
    conds.length ? h('span', { class: 'alert-group' }, h('b', {}, 'Meter conditions'), ...condBadges, link('log', 'See meter events')) : null);
}
async function viewMeter(serial, tab) {
  const m = await api('GET', '/meters/' + enc(serial));
  await loadNames(m.model);
  const tabs = APP.METER_TABS.filter(t => can(t[2]));
  if (!tabs.some(t => t[0] === tab)) tab = tabs[0][0];

  const ident = h('section', { class: 'panel' }, h('div', { class: 'ident' },
    h('div', { class: 'ident-main' }, h('span', { class: 'ident-icon' }, icon('meter')),
      h('div', {}, h('div', { class: 'ident-title mono' }, serial),
        h('div', { class: 'muted small' }, m.model, m.location ? ' · ' + m.location : ''))),
    h('div', { class: 'ident-facts' },
      h('div', { class: 'fact' }, h('span', {}, 'Link'), h('span', {}, onlinePill(m.online),
        m.last_seen_at ? h('span', { class: 'muted small' }, ' ', fmtTime(m.last_seen_at)) : null)),
      h('div', { class: 'fact' }, h('span', {}, 'Last read'), h('span', {}, statusBadge(m.read_status), ' ',
        h('span', { class: 'muted small' }, fmtTime(m.last_read_at)))),
      h('div', { class: 'fact' }, h('span', {}, 'Board'), h('span', { class: 'mono' }, m.device_id || '—')),
      m.board_imei && m.board_imei !== m.device_id
        ? h('div', { class: 'fact' }, h('span', {}, 'IMEI'), h('span', { class: 'mono' }, m.board_imei)) : null,
      m.board_ip ? h('div', { class: 'fact', title: 'The board\'s modem address at its last login' },
        h('span', {}, 'IP address'), h('span', { class: 'mono' }, m.board_ip)) : null,
      m.board_iccid ? h('div', { class: 'fact' }, h('span', {}, 'SIM ICCID'), h('span', { class: 'mono' }, m.board_iccid)) : null,
      h('div', { class: 'fact' }, h('span', {}, 'State'), h('span', {}, enabledPill(m.enabled))),
      h('div', { class: 'fact', title: 'Meter clock minus network time at the last clock check. The HES never sets the meter clock.' },
        h('span', {}, 'Meter clock'), h('span', {}, driftBadge(m.clock_drift_s))),
      m.trace_until ? h('div', { class: 'fact' }, h('span', {}, 'Trace'), badge('on until ' + fmtTime(m.trace_until), 'info')) : null)));

  const body = h('div', { class: 'tab-body', role: 'tabpanel' });
  const bar = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Meter sections' });
  let gen = 0, current = null;
  const ctx = {
    serial, m,
    // a live part of the current tab: stops when another tab opens
    live(fn) { const g = gen; live(() => g === gen ? fn() : Promise.resolve()); },
    show(id) { showTab(id); },
    async queueRead(button, kind, extra = {}) {
      await run(button, null, async () => {
        const j = await api('POST', `/meters/${enc(serial)}/jobs`, { kind, ...extra });
        await checkService();
        toast(`${readKindLabel(kind)[0].toUpperCase() + readKindLabel(kind).slice(1)} read queued (job ${j.job_id}).` +
          (serviceOk ? '' : ' The HES service is not running: the read waits until it runs.'), serviceOk ? 'ok' : 'info');
        if (current === 'overview' || current === 'jobs') showTab(current);
      });
    },
  };
  function showTab(id) {
    gen++;
    current = id;
    history.replaceState(null, '', '#/meters/' + enc(serial) + (id === tabs[0][0] ? '' : '/' + id));
    bar.querySelectorAll('[role=tab]').forEach(b => {
      const on = b.dataset.tab === id;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
    });
    body.replaceChildren(skeleton());
    const g = gen;
    Promise.resolve(APP.METER_TAB_VIEWS[id](ctx)).then(node => { if (g === gen) body.replaceChildren(node); })
      .catch(e => { if (g === gen && e.status !== 401) body.replaceChildren(errorState(e.message, () => showTab(id))); });
  }
  tabs.forEach(([id, label]) => bar.append(h('button', { type: 'button', role: 'tab', 'data-tab': id, class: 'tab',
    onclick: () => showTab(id) }, label)));
  bar.addEventListener('keydown', e => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return;
    const ids = tabs.map(t => t[0]);
    const i = (ids.indexOf(current) + (e.key === 'ArrowRight' ? 1 : -1) + ids.length) % ids.length;
    showTab(ids[i]);
    bar.querySelector(`[data-tab="${ids[i]}"]`).focus();
  });

  let readCtl = null;
  if (can('operator')) {
    const kind = select(READ_KIND_OPTIONS, 'instant', { 'aria-label': 'Read type' });
    const btn = h('button', { type: 'button', class: 'primary', title: 'Profile: from the last stored row to now',
      onclick: () => ctx.queueRead(btn, kind.value) }, icon('play', 'sm'), 'Read now');
    readCtl = h('div', { class: 'read-ctl' }, kind, btn);
  }
  showTab(tab);
  return h('div', {},
    pageHead('Meter ' + serial, { back: ['#/meters', navItem('meters') ? navItem('meters').label : 'Meters'],
      actions: [APP.meterActions ? APP.meterActions(ctx) : null, readCtl] }),
    ident, alertStrip(m, id => tabs.some(t => t[0] === id) ? () => showTab(id) : null), bar, body);
}
// ------------------------------------------------------------------ operations and diagnostics
const isoAgo = ms => new Date(Date.now() - ms).toISOString();
const RANGES = [['24h', '24 h', 86400000], ['7d', '7 days', 7 * 86400000], ['30d', '30 days', 30 * 86400000]];
function rangeSeg(value, onPick) {
  const seg = h('div', { class: 'seg sm', role: 'group', 'aria-label': 'Time range' });
  const draw = v => seg.replaceChildren(...RANGES.map(([k, l]) => h('button', { type: 'button', 'aria-pressed': k === v ? 'true' : 'false',
    onclick: () => { draw(k); onPick(k); } }, l)));
  draw(value);
  return seg;
}
const rangeMs = k => (RANGES.find(r => r[0] === k) || RANGES[0])[2];
function plural(n, word) { return `${fmtNum(n)} ${word}${n === 1 ? '' : 's'}`; }
function batchLink(id, text) { return id ? h('a', { href: '#/reads/' + id, class: 'mono small' }, text || id.slice(0, 8)) : ''; }
function batchBar(b) {
  return splitBar([['m-good', 'Done', b.done], ['m-bad', 'Failed', b.failed], ['m-warn', 'Running', b.running],
    ['m-none', 'Queued', b.queued], ['m-cancel', 'Cancelled', b.cancelled]], 'Jobs');
}
function miniBar(b) {      // a compact progress bar for tables
  const total = b.jobs || 0;
  const bar = h('div', { class: 'split mini', title: `${b.done} done, ${b.failed} failed, ${b.running} running, ${b.queued} queued, ${b.cancelled} cancelled` });
  [['m-good', b.done], ['m-bad', b.failed], ['m-warn', b.running], ['m-none', b.queued], ['m-cancel', b.cancelled]]
    .filter(x => x[1] > 0).forEach(([cls, v]) => { const sg = h('span', { class: 'split-seg ' + cls }); sg.style.flexGrow = String(v); bar.append(sg); });
  if (!total) bar.append(h('span', { class: 'split-seg m-none' }));
  return bar;
}
function parseSerials(text) { return [...new Set(text.split(/[\s,;]+/).map(x => x.trim()).filter(Boolean))]; }
function resultToast(r, verb = 'queued') {
  const parts = [`${plural(r.queued.length, 'read')} ${verb}`];
  if (r.running && r.running.length) parts.push(`${r.running.length} skipped (already running)`);
  if (r.unknown && r.unknown.length) parts.push(`${r.unknown.length} unknown`);
  if (r.not_retryable && r.not_retryable.length) parts.push(`${r.not_retryable.length} not failed or cancelled`);
  toast(parts.join(', ') + '.' + (serviceOk ? '' : ' The HES service is not running: the reads wait until it runs.'),
    r.queued.length ? 'ok' : 'info');
}

// ------------------------------------------------------------------ start
async function start() {
  $('login').hidden = true;
  $('app').hidden = false;
  $('who').textContent = me.display_name || me.name;
  $('role').textContent = me.role;
  $('who').title = me.kind === 'user'
    ? `Signed in as ${me.name}` + (me.expires_at ? ` until ${fmtTime(me.expires_at)} at the latest` : '')
    : `API token ${me.name}`;
  $('chpw').hidden = me.kind !== 'user';
  window.removeEventListener('hashchange', route);
  window.addEventListener('hashchange', route);
  route();
  setLiveRate();
  clearInterval(serviceTimer);
  checkService();
  serviceTimer = setInterval(checkService, 60000);
}

document.addEventListener('DOMContentLoaded', async () => {
  setupShell();
  if (!sessionStorage.getItem(TOKEN_KEY)) { renderLogin(); return; }
  try {
    me = await api('GET', '/me');
  } catch (e) {
    sessionStorage.removeItem(TOKEN_KEY);
    renderLogin(e.status === 401 ? 'Sign in again.' : e.message);
    return;
  }
  afterSignIn();
});