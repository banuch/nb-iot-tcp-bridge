// Wintek HES web page: plain JavaScript, no build step. Talks to the HES API on the
// same origin with the API token kept in sessionStorage (this browser tab only).
// Every value from the API is inserted as text (never as HTML).
'use strict';

const RANK = { viewer: 0, operator: 1, admin: 2 };
const TOKEN_KEY = 'hes_token';
let me = null;               // {name, role}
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
    signOut('Your token is no longer valid (expired or revoked): sign in again.');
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

// columns: [header, value(row), td class]; a class of 'num' right-aligns
function table(columns, rows, emptyText = 'Nothing here yet.') {
  if (!rows.length) return empty(emptyText);
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('thead', {}, h('tr', {}, columns.map(c => h('th', { class: c[2] === 'num' ? 'num' : null, scope: 'col' }, c[0])))),
    h('tbody', {}, rows.map(r => h('tr', {}, columns.map(c => {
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
function pagedList(path, params, columns, emptyText, { onRows = null } = {}) {
  const wrap = h('div', {}, skeleton());
  const more = h('button', { type: 'button', hidden: true }, 'Load more');
  const count = h('span');
  const box = msgBox();
  let rows = [], next = null, pages = 0;
  const draw = () => wrap.replaceChildren(table(columns, rows, emptyText));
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

// ------------------------------------------------------------------ navigation model
// Each item: [id, label, icon, href or null (planned), minimum role, why planned]
const NAV = [
  ['Overview', [
    ['dashboard', 'Dashboard', 'dashboard', '#/dashboard', 'viewer'],
    ['network', 'Network overview', 'network', null, 'viewer', 'Needs per-board connection statistics from the broker.'],
    ['live', 'Live monitoring', 'activity', null, 'viewer', 'Needs a live event stream from the HES service.'],
  ]],
  ['Device management', [
    ['meters', 'Meter inventory', 'meter', '#/meters', 'viewer'],
    ['devices', 'Modems (boards)', 'modem', '#/devices', 'admin'],
    ['groups', 'Meter groups', 'groups', '#/groups', 'viewer'],
    ['models', 'Meter models', 'factory', '#/models', 'viewer'],
    ['comm-profiles', 'Communication profiles', 'sliders', null, 'viewer',
      'Client SAP, server address and authentication are set per meter today (meter settings).'],
  ]],
  ['Data acquisition', [
    ['instant', 'Instantaneous parameters', 'list', null, 'viewer', 'Per meter today: meter page → Instantaneous tab. A fleet-wide view is not available yet.'],
    ['billing', 'Billing data', 'file', '#/billing', 'viewer'],
    ['load-survey', 'Load survey', 'chart', null, 'viewer', 'Per meter today: meter page → Load profile tab (chart, table, CSV).'],
    ['daily-profile', 'Daily load profile', 'calendar', '#/daily', 'viewer'],
    ['meter-log', 'Meter event log', 'shield', '#/meter-log', 'viewer'],
    ['events', 'Alarm centre (events)', 'alert', '#/events', 'viewer'],
    ['push', 'Meter push messages', 'bell', null, 'viewer', 'Meter push (DLMS notifications) is not supported by the HES yet.'],
  ]],
  ['Operations', [
    ['on-demand', 'On-demand reading', 'play', '#/reads', 'operator'],
    ['schedules', 'Scheduled polling', 'clock', '#/schedules', 'viewer'],
    ['bulk', 'Bulk meter reading', 'copy', '#/reads?mode=group', 'operator'],
    ['jobs', 'Command queue', 'queue', '#/jobs', 'viewer'],
    ['sessions', 'Communication sessions', 'radio', '#/sessions', 'operator'],
    ['failed', 'Failed readings', 'failed', '#/failed', 'viewer'],
    ['firmware', 'Firmware management', 'upload', null, 'admin', 'Firmware upgrade is not supported by the HES.'],
  ]],
  ['Analytics', [
    ['an-success', 'Communication success rate', 'pie', null, 'viewer', 'The dashboard shows the daily success rate and success per read type; a per-meter and per-group analysis is not available yet.'],
    ['an-energy', 'Energy consumption', 'bars', null, 'viewer', 'Not available yet.'],
    ['an-availability', 'Meter availability', 'check', null, 'viewer', 'Not available yet.'],
    ['an-completeness', 'Data completeness', 'chart', null, 'viewer', 'Not available yet.'],
    ['an-events', 'Event analytics', 'alert', null, 'viewer', 'Not available yet.'],
  ]],
  ['Reports', [
    ['rp-reading', 'Meter reading reports', 'file', null, 'viewer', 'The API exports readings as CSV (format=csv) today.'],
    ['rp-comm', 'Communication reports', 'file', null, 'viewer', 'Not available yet.'],
    ['rp-billing', 'Billing reports', 'file', null, 'viewer', 'Needs billing profile reads first.'],
    ['rp-export', 'Export management', 'download', null, 'viewer', 'Not available yet.'],
  ]],
  ['Administration', [
    ['users', 'Users and roles', 'users', null, 'admin', 'API tokens are managed with hes_cli.py add-token / revoke-token today.'],
    ['dlms', 'DLMS configuration', 'settings', null, 'admin', 'Set per meter and per model today.'],
    ['obis', 'OBIS names', 'code', '#/names', 'viewer'],
    ['netcfg', 'Network configuration', 'globe', null, 'admin', 'Set in the broker configuration on the server today.'],
    ['audit', 'Audit logs', 'scroll', '#/audit', 'admin'],
    ['settings', 'System settings', 'settings', null, 'admin', 'Set by the service command lines on the server today.'],
  ]],
];
const NAV_ITEMS = NAV.flatMap(([section, items]) => items.map(i => ({
  id: i[0], label: i[1], icon: i[2], href: i[3], role: i[4], why: i[5], section })));
const navItem = id => NAV_ITEMS.find(i => i.id === id);

function renderNav(current) {
  const showPlanned = pref('show_planned', '1') === '1';
  $('nav').replaceChildren(...NAV.map(([section]) => {
    const items = NAV_ITEMS.filter(i => i.section === section && can(i.role) && (i.href || showPlanned));
    if (!items.length) return null;
    return h('div', { class: 'nav-section' }, h('div', { class: 'nav-title' }, section), items.map(i => {
      const href = i.href || '#/planned/' + i.id;
      return h('a', { class: 'nav-item' + (i.href ? '' : ' planned') + (i.id === current ? ' active' : ''), href,
        title: i.label + (i.href ? '' : ' (planned)'), 'aria-current': i.id === current ? 'page' : null },
        icon(i.icon), h('span', { class: 'nav-label' }, i.label), i.href ? null : h('span', { class: 'tag' }, 'planned'));
    }));
  }).filter(Boolean));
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
  const dark = t ? t === 'dark' : matchMedia('(prefers-color-scheme: dark)').matches;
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
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', applyTheme);
  $('theme').addEventListener('click', () => {
    const dark = document.documentElement.getAttribute('data-theme')
      ? document.documentElement.getAttribute('data-theme') === 'dark'
      : matchMedia('(prefers-color-scheme: dark)').matches;
    setPref('theme', dark ? 'light' : 'dark');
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
  const sp = $('show-planned');
  sp.checked = pref('show_planned', '1') === '1';
  sp.addEventListener('change', () => { setPref('show_planned', sp.checked ? '1' : '0'); route(); });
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
  tickClock();
  setInterval(tickClock, 15000);
}

// ------------------------------------------------------------------ sign in / out
function signOut(message) {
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

function renderLogin(message) {
  $('app').hidden = true;
  const login = $('login');
  login.hidden = false;
  const input = h('input', { type: 'password', autocomplete: 'off', placeholder: 'hes_…', 'aria-label': 'API token' });
  const box = msgBox();
  if (message) box.show(message, 'error');
  const btn = h('button', { type: 'submit', class: 'primary' }, icon('lock', 'sm'), 'Sign in');
  const form = h('form', { class: 'login-card', onsubmit: async e => {
    e.preventDefault();
    await run(btn, box, async () => {
      sessionStorage.setItem(TOKEN_KEY, input.value.trim());
      try {
        me = await api('GET', '/me');
      } catch (err) {
        sessionStorage.removeItem(TOKEN_KEY);
        throw err.status === 401 ? new Error('That token is not valid (wrong, expired or revoked).') : err;
      }
      if (!location.hash || location.hash === '#/login') go('#/dashboard');
      start();
    });
  } },
    h('div', { class: 'login-brand' }, h('span', { class: 'brand-mark' }, icon('meter')),
      h('div', { class: 'brand-text' }, h('span', { class: 'brand-name' }, 'Wintek HES'),
        h('span', { class: 'brand-sub' }, 'Smart Meter Head-End System'))),
    h('h2', {}, 'Sign in'),
    h('p', { class: 'muted small' }, 'Paste your API token. It is kept for this browser tab only. ',
      'Tokens come from ', h('code', {}, 'hes_cli.py add-token NAME --role viewer|operator|admin'), '.'),
    field('API token', input), h('div', { class: 'actions' }, btn), box);
  login.replaceChildren(h('div', {}, form, h('div', { class: 'login-foot' }, 'WINTEK SOLUTIONS')));
  input.focus();
}

// ------------------------------------------------------------------ routing
// [pattern, view, nav id, crumb from the match]
const ROUTES = [
  [/^#\/dashboard\/?$/, viewDashboard, 'dashboard'],
  [/^#\/meters\/?$/, viewMeters, 'meters'],
  [/^#\/meters\/new$/, viewMeterNew, 'meters', () => 'Add meter'],
  [/^#\/meters\/([^/]+)(?:\/([a-z]+))?$/, viewMeter, 'meters', s => s],
  [/^#\/groups\/?$/, viewGroups, 'groups'],
  [/^#\/groups\/([^/]+)$/, viewGroup, 'groups', s => s],
  [/^#\/schedules\/?$/, viewSchedules, 'schedules'],
  [/^#\/schedules\/new$/, () => viewSchedule(null), 'schedules', () => 'Add schedule'],
  [/^#\/schedules\/([^/]+)$/, viewSchedule, 'schedules', s => s],
  [/^#\/models\/?$/, viewModels, 'models'],
  [/^#\/models\/([^/]+)$/, viewModel, 'models', s => s],
  [/^#\/devices\/?$/, viewDevices, 'devices'],
  [/^#\/audit\/?$/, viewAudit, 'audit'],
  [/^#\/names\/?$/, viewNames, 'obis'],
  [/^#\/reads\/?$/, viewReads, 'on-demand'],
  [/^#\/reads\/([0-9a-f-]{36})$/, viewBatch, 'on-demand', id => 'Batch ' + id.slice(0, 8)],
  [/^#\/jobs\/?$/, () => viewJobs(), 'jobs'],
  [/^#\/failed\/?$/, () => viewJobs({ status: 'failed' }), 'failed'],
  [/^#\/events\/?$/, viewEvents, 'events'],
  [/^#\/billing\/?$/, viewBilling, 'billing'],
  [/^#\/daily\/?$/, viewDaily, 'daily-profile'],
  [/^#\/meter-log\/?$/, viewMeterLog, 'meter-log'],
  [/^#\/sessions\/?$/, viewSessions, 'sessions'],
  [/^#\/sessions\/([^/]+)\/([0-9a-f-]{36})$/, viewSession, 'sessions', (sn, v) => sn + ' · ' + v.slice(0, 8)],
  [/^#\/planned\/([^/]+)$/, viewPlanned, null],
];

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
  if (!location.hash || location.hash === '#/' || location.hash === '#/login') { go('#/dashboard'); return; }
  const view = $('view');
  const [path, query] = location.hash.split('?');
  routeQuery = new URLSearchParams(query || '');
  hideTip();
  for (const [re, fn, navId, crumb] of ROUTES) {
    const m = path.match(re);
    if (m) {
      const args = m.slice(1).map(decodeURIComponent);
      const id = navId || args[0];
      renderNav(id);
      renderCrumbs(id, crumb ? crumb(...args) : null);
      const item = navItem(id);
      document.title = (crumb ? crumb(...args) + ' · ' : '') + (item ? item.label + ' · ' : '') + 'Wintek HES';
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
  renderNav(null);
  renderCrumbs(null);
  view.replaceChildren(empty('No such page', 'Pick a module in the sidebar.', 'alert'));
}

function every(ms, fn) {
  const t = setInterval(fn, ms);
  cleanups.push(() => clearInterval(t));
}

// ------------------------------------------------------------------ planned modules
function viewPlanned(id) {
  const item = navItem(id);
  if (!item) return empty('No such page', '', 'alert');
  return h('div', { class: 'planned-page' }, h('span', { class: 'ident-icon' }, icon(item.icon, 'lg')),
    h('h1', {}, item.label), badge('Planned', 'warn'),
    h('p', { class: 'muted' }, item.why || 'Not available yet.'),
    h('p', { class: 'small muted' }, 'This module is listed so the navigation shows the full system. ',
      'It is not connected to the backend yet; nothing on this page reads or changes data.'));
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

async function viewDashboard() {
  let range = pref('dash_range', 'today');
  if (!DASH_RANGES.some(r => r[0] === range)) range = 'today';
  const body = h('div', {}, skeleton());
  const updated = h('span', { class: 'muted small updated' });
  const refreshBtn = h('button', { type: 'button', class: 'sm', title: 'Refresh now' }, icon('refresh', 'sm'), 'Refresh');
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Time range' }, DASH_RANGES.map(([k, label]) =>
    h('button', { type: 'button', 'aria-pressed': String(k === range), onclick: e => {
      range = k; setPref('dash_range', k);
      seg.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
      load(true);
    } }, label)));
  let models = 'model', last = 0, busy = false, data = null;

  async function load(force) {
    if (busy || (!force && Date.now() - last < 15000)) return;   // never more often than every 15 s
    busy = true;
    refreshBtn.disabled = true;
    try {
      const sum = await api('GET', '/stats/summary');
      const r = dashRange(range, sum.as_of);
      const [jobs, rateDays, meters, events] = await Promise.all([
        api('GET', '/stats/jobs' + qs({ from: r.from, bucket: r.bucket })),
        // the trend: 7 days by day (30 with the 30-day range)
        api('GET', '/stats/jobs' + qs({ from: dashRange(range === '30d' ? '30d' : '7d', sum.as_of).from, bucket: 'day' })),
        api('GET', '/stats/meters'),
        api('GET', '/stats/events' + qs({ from: r.from })),
      ]);
      data = { sum, jobs, rateDays, meters, events, r };
      last = Date.now();
      draw();
      updated.textContent = 'Updated ' + sum.as_of.slice(11, 19);
    } catch (e) {
      if (e.status !== 401) {
        if (data) toast('Dashboard refresh failed: ' + e.message, 'error');
        else body.replaceChildren(errorState(e.message, () => load(true)));
      }
    } finally {
      busy = false;
      refreshBtn.disabled = false;
    }
  }
  refreshBtn.addEventListener('click', () => load(true));

  function draw() {
    const { sum, jobs, rateDays, meters, events } = data;
    hideTip();
    const m = sum.meters, rd = sum.reads, qu = sum.queue, ev = sum.events, ck = sum.clock;
    const rangeLabel = DASH_RANGES.find(x => x[0] === range)[1].toLowerCase();
    const kpis = h('div', { class: 'kpis' },
      kpi({ label: 'Registered meters', value: fmtNum(m.total), ic: 'meter', href: '#/meters',
        sub: `${fmtNum(m.enabled)} enabled` }),
      kpi({ label: 'Online', value: fmtNum(m.online), ic: 'radio', tone: 'good', href: '#/meters?online=true',
        sub: m.enabled ? `${Math.round(100 * m.online / m.enabled)}% of enabled` : null }),
      kpi({ label: 'Offline', value: fmtNum(m.offline), ic: 'failed', tone: m.offline ? 'bad' : '', href: '#/meters?online=false',
        sub: `${fmtNum(m.link_unknown)} link unknown` }),
      kpi({ label: 'Reads in progress', value: fmtNum(qu.running), ic: 'activity',
        title: 'Reads the HES service is running now (the broker does not report its TCP sessions to the database)',
        sub: 'active sessions of the HES service' }),
      kpi({ label: 'Successful reads today', value: fmtNum(rd.done_today), ic: 'check', tone: 'good',
        tr: trend(rd.done_today, rd.done_prev, true) }),
      kpi({ label: 'Failed reads today', value: fmtNum(rd.failed_today), ic: 'alert', tone: rd.failed_today ? 'bad' : '',
        href: '#/meters?read_status=error', tr: trend(rd.failed_today, rd.failed_prev, false) }),
      kpi({ label: 'Success rate today', value: fmtPct(rd.success_rate_today), ic: 'pie',
        tone: rd.success_rate_today === null ? '' : rd.success_rate_today >= 95 ? 'good' : rd.success_rate_today >= 80 ? 'warn' : 'bad',
        tr: trend(rd.success_rate_today, rd.success_rate_prev, true, ' pts') }),
      kpi({ label: 'Pending commands', value: fmtNum(qu.queued_due + qu.queued_later), ic: 'queue',
        tone: qu.queued_due ? 'warn' : '', sub: `${fmtNum(qu.queued_due)} due now · ${fmtNum(qu.queued_later)} later` }),
      kpi({ label: 'Errors (24 h)', value: fmtNum(ev.errors_24h), ic: 'bell', tone: ev.errors_24h ? 'bad' : 'good',
        sub: `${fmtNum(ev.warnings_24h)} warnings`, tr: trend(ev.errors_24h, ev.errors_prev, false),
        title: 'Error-level HES events in the last 24 hours, compared with the 24 hours before' }),
      kpi({ label: 'Unacknowledged alarms', value: fmtNum(ev.open_errors + ev.open_warnings), ic: 'alert', href: '#/events',
        tone: ev.open_errors ? 'bad' : ev.open_warnings ? 'warn' : 'good',
        sub: `${fmtNum(ev.open_errors)} errors · ${fmtNum(ev.open_warnings)} warnings · ${plural(ev.open_meters, 'meter')}`,
        title: 'Error and warning events of any age that no operator has acknowledged yet' }),
      kpi({ label: 'Read coverage (24 h)', value: fmtPct(m.coverage_24h), ic: 'chart',
        tone: m.coverage_24h === null ? '' : m.coverage_24h >= 95 ? 'good' : m.coverage_24h >= 80 ? 'warn' : 'bad',
        sub: `${fmtNum(m.read_24h)} of ${fmtNum(m.enabled)} enabled meters read`,
        title: 'Enabled meters with a successful read in the last 24 hours' }),
      kpi({ label: 'Clock drift > 5 min', value: fmtNum(ck.drifting), ic: 'clock', tone: ck.drifting ? 'warn' : 'good',
        sub: `of ${fmtNum(ck.checked)} meters checked`,
        href: '#/meters' + qs({ drift_over: meters.drift_threshold_s || CLOCK_WARN_S }) }));

    const readsBody = jobs.buckets.length && (jobs.totals.done + jobs.totals.failed + jobs.totals.cancelled)
      ? h('div', {}, legend([['m-good', 'Successful'], ['m-bad', 'Failed'], ['m-none', 'Cancelled']]), readsChart(jobs.buckets, jobs.bucket))
      : empty('No reads finished in this range.', 'Reads appear here when the HES service runs them.', 'chart');
    const readsCard = card(`Reads per ${jobs.bucket}`, `${fmtNum(jobs.totals.done)} successful, ${fmtNum(jobs.totals.failed)} failed` +
      ` (${fmtPct(jobs.totals.success_rate)}) · ${rangeLabel}`, readsBody, null, 'span-8');

    const linkCard = card('Meter link state', 'Enabled meters, from the broker', h('div', {},
      splitBar([['m-good', 'Online', m.online, '#/meters?online=true'], ['m-bad', 'Offline', m.offline, '#/meters?online=false'],
        ['m-none', 'Unknown', m.link_unknown, null]]),
      h('h3', { class: 'sub-h' }, 'Last read'),
      splitBar([['m-good', 'OK', m.read_ok, '#/meters?read_status=ok'], ['m-warn', 'Partial', m.read_partial, '#/meters?read_status=partial'],
        ['m-bad', 'Error', m.read_error, '#/meters?read_status=error'], ['m-none', 'Never', m.read_never, '#/meters?read_status=never']])),
      null, 'span-4');

    const rateCard = card('Success rate trend', `Per day, last ${rateDays.buckets.length} days`,
      rateDays.totals.done + rateDays.totals.failed ? rateChart(rateDays.buckets)
        : empty('No reads finished in these days.', '', 'chart'), null, 'span-6');

    const KIND = { instant: 'Instant values', profile: 'Load profile', events: 'Event logs', nameplate: 'Name plate',
      tariff: 'Tariff zones', clock: 'Clock', objects: 'Object list' };
    const perfCard = card('Polling performance by read type', `Reads finished · ${rangeLabel}`, jobs.kinds.length ? table([
      ['Read type', k => KIND[k.kind] || k.kind], ['Successful', k => fmtNum(k.done), 'num'], ['Failed', k => fmtNum(k.failed), 'num'],
      ['Success rate', k => {
        const fill = h('span', { class: 'hbar-fill m-good' });
        fill.style.width = (k.success_rate || 0) + '%';
        return h('span', { class: 'rate-cell' }, h('span', { class: 'hbar-track' }, fill), fmtPct(k.success_rate));
      }],
      ['Median time', k => k.median_s === null ? '—' : k.median_s + ' s', 'num'],
    ], jobs.kinds) : empty('No reads finished in this range.', '', 'queue'), null, 'span-6');

    const modelBody = h('div');
    const drawModels = () => modelBody.replaceChildren(models === 'model'
      ? hbars(meters.by_model.map(x => [x.model, x.meters, [[null, 'Manufacturer', x.manufacturer || '(not set)'],
        [null, 'Enabled', fmtNum(x.enabled)], [null, 'Online', fmtNum(x.online)], [null, 'Last read OK', fmtNum(x.read_ok)]],
        '#/models/' + enc(x.model)]), 'No meters yet.')
      : hbars(meters.by_manufacturer.map(x => [x.manufacturer, x.meters, [[null, 'Models', fmtNum(x.models)],
        [null, 'Enabled', fmtNum(x.enabled)], [null, 'Online', fmtNum(x.online)], [null, 'Last read OK', fmtNum(x.read_ok)]]]), 'No meters yet.'));
    drawModels();
    const modelSeg = h('div', { class: 'seg sm', role: 'group', 'aria-label': 'Group meters by' },
      [['model', 'Model'], ['manufacturer', 'Manufacturer']].map(([k, label]) => h('button', { type: 'button',
        'aria-pressed': String(k === models), onclick: e => {
          models = k;
          modelSeg.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
          drawModels();
        } }, label)));
    const modelCard = card('Meters by model', 'Registered meters per model or manufacturer', modelBody, modelSeg, 'span-6');

    const sev = events.by_severity;
    const SEV = [['error', 'Errors', 'm-bad', 'failed'], ['warning', 'Warnings', 'm-warn', 'alert'], ['info', 'Info', 'm-none', 'bell']];
    const eventsCard = card('HES events', `By severity and kind · ${rangeLabel === 'today' ? 'today' : 'last ' + rangeLabel}`, h('div', {},
      h('div', { class: 'sev-row' }, SEV.map(([k, label, cls, ic]) => h('div', { class: 'sev ' + cls },
        icon(ic, 'sm'), h('span', {}, label), h('b', {}, fmtNum(sev[k]))))),
      h('h3', { class: 'sub-h' }, 'By kind'),
      hbars(events.by_kind.map(x => [x.kind.replace(/_/g, ' '), x.events, [[null, 'Meters', fmtNum(x.meters)],
        ['m-bad', 'Errors', fmtNum(x.errors)], ['m-warn', 'Warnings', fmtNum(x.warnings)], ['m-none', 'Info', fmtNum(x.info)]]]),
      'No events in this range.', 'm-accent')), null, 'span-6');

    const driftCard = card('Clock drift', `Meters off by more than ${Math.round(meters.drift_threshold_s / 60)} min (last check)`,
      table([
        ['Meter', x => h('a', { href: '#/meters/' + enc(x.serial), class: 'mono' }, x.serial)],
        ['Offset', x => driftBadge(x.drift_s)],
        ['Checked', x => fmtTime(x.checked_at)],
      ], meters.clock_drift, 'No meter clock is off by more than the threshold.'),
      meters.clock_drift.length ? h('a', { href: '#/meters' + qs({ drift_over: meters.drift_threshold_s }), class: 'small' }, 'All such meters')
        : null, 'span-6');

    body.replaceChildren(kpis, h('div', { class: 'dash-grid' }, readsCard, linkCard, rateCard, perfCard, modelCard, eventsCard, driftCard));
  }

  await load(true);
  live(() => load(false));
  return h('div', {},
    pageHead('Dashboard', { sub: 'Network health and data acquisition at a glance', actions: [seg, refreshBtn] }),
    h('div', { class: 'dash-meta' }, updated, h('span', { class: 'muted small' },
      ' · Times in the meter time zone · counts refresh with the header\'s auto-refresh (at most every 15 s)')),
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
    if (r.status === 401) { signOut('Your token is no longer valid (expired or revoked): sign in again.'); return; }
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

async function viewMeters() {
  const [groups, models, locs] = await Promise.all([api('GET', '/groups?limit=1000'), api('GET', '/models?limit=1000'),
    api('GET', '/meters/locations')]);
  const rq = k => routeQuery.get(k) || '';
  const st = { sort: rq('sort') || 'serial', dir: rq('dir') === 'desc' ? 'desc' : 'asc' };
  const search = h('input', { type: 'search', placeholder: 'Serial starts with…', value: rq('q'), 'aria-label': 'Search serial' });
  const loc = h('input', { type: 'search', list: 'meter-locations', placeholder: 'Any location', value: rq('location') });
  const problems = checkbox('Problems only', rq('problems') === 'true');
  const driftOver = Number(rq('drift_over')) || CLOCK_WARN_S;
  const clockOff = checkbox(`Clock off > ${fmtDrift(driftOver).replace(/^[+−]/, '')}`, rq('drift_over') !== '');
  const group = select([['', 'All groups'], ...groups.items.map(g => g.name)], rq('group'));
  const model = select([['', 'All models'], ...models.items.map(m => m.model)], rq('model'));
  const online = select([['', 'Any link state'], ['true', 'Online'], ['false', 'Offline']], rq('online'));
  const readStatus = select([['', 'Any last read'], ['ok', 'ok'], ['partial', 'partial'], ['error', 'error'], ['never', 'never']],
    rq('read_status'));
  const params = () => ({
    q: search.value.trim(), location: loc.value.trim(), group: group.value, model: model.value,
    online: online.value, read_status: readStatus.value, problems: problems[1].checked ? 'true' : '',
    drift_over: clockOff[1].checked ? driftOver : '',
    sort: st.sort === 'serial' ? '' : st.sort, dir: st.dir === 'desc' ? 'desc' : '',
  });

  // selection (operator): serials of the loaded rows; cleared when the filters change
  const selected = new Set();
  let rows = [];
  const bulk = can('operator');
  const allBox = h('input', { type: 'checkbox', 'aria-label': 'Select all loaded meters', onchange: () => {
    rows.forEach(m => allBox.checked ? selected.add(m.serial) : selected.delete(m.serial));
    list.redraw();
    updateBar();
  } });
  const bulkCount = h('strong');
  const bulkKind = select(READ_KIND_OPTIONS, 'instant', { 'aria-label': 'Read type' });
  const bulkBtn = h('button', { type: 'button', class: 'primary', onclick: async () => {
    const serials = [...selected];
    if (serials.length > 500) { toast('At most 500 meters per bulk read: select fewer.', 'error'); return; }
    if (!await ask(`Read ${serials.length} meter${serials.length === 1 ? '' : 's'} now?`,
      `Queues one ${readKindLabel(bulkKind.value)} read for each selected meter` +
      (bulkKind.value === 'profile' ? ' (from the last stored row to now)' : '') +
      '. Meters with this read already running are skipped.', { ok: 'Queue reads' })) return;
    run(bulkBtn, null, async () => {
      const r = await api('POST', '/jobs/bulk', { serials, kind: bulkKind.value });
      await checkService();
      const parts = [`${r.queued.length} read${r.queued.length === 1 ? '' : 's'} queued`];
      if (r.running.length) parts.push(`${r.running.length} skipped (already running)`);
      if (r.unknown.length) parts.push(`${r.unknown.length} unknown`);
      toast(parts.join(', ') + '.' + (serviceOk ? '' : ' The HES service is not running: the reads wait until it runs.'),
        r.queued.length ? 'ok' : 'info');
      selected.clear();
      list.redraw();
      updateBar();
    });
  } }, icon('play', 'sm'), 'Read now');
  const bulkBar = h('div', { class: 'bulk-bar', hidden: true, role: 'region', 'aria-label': 'Selected meters' },
    h('span', {}, bulkCount, ' selected'), field('Read', bulkKind), bulkBtn,
    h('button', { type: 'button', class: 'link', onclick: () => { selected.clear(); list.redraw(); updateBar(); } }, 'Clear selection'));
  function updateBar() {
    bulkCount.textContent = String(selected.size);
    bulkBar.hidden = !selected.size;
    allBox.checked = rows.length > 0 && rows.every(m => selected.has(m.serial));
    allBox.indeterminate = !allBox.checked && rows.some(m => selected.has(m.serial));
  }

  const sortHead = (label, key, firstDir = 'asc') => {
    const on = st.sort === key;
    return h('button', { type: 'button', class: 'th-sort' + (on ? ' on' : ''),
      title: on ? `Sorted ${st.dir === 'asc' ? 'ascending' : 'descending'}: click to reverse` : 'Sort by ' + label.toLowerCase(),
      onclick: () => {
        if (on) st.dir = st.dir === 'asc' ? 'desc' : 'asc';
        else { st.sort = key; st.dir = firstDir; }
        refresh();
      } }, label, h('span', { class: 'arrow', 'aria-hidden': 'true' }, on ? (st.dir === 'asc' ? '↑' : '↓') : '↕'));
  };
  const columns = () => [
    bulk ? [allBox, m => h('input', { type: 'checkbox', checked: selected.has(m.serial), 'aria-label': 'Select ' + m.serial,
      onchange: e => { if (e.target.checked) selected.add(m.serial); else selected.delete(m.serial); updateBar(); } }), 'sel'] : null,
    [sortHead('Serial', 'serial'), m => h('a', { href: '#/meters/' + enc(m.serial), class: 'mono' }, m.serial)],
    [sortHead('Model', 'model'), m => m.model],
    ['Board', m => m.device_id ? h('span', { class: 'mono' }, m.device_id) : h('span', { class: 'muted' }, '—')],
    ['Link', m => onlinePill(m.online)],
    [sortHead('Last seen', 'last_seen_at', 'desc'), m => fmtTime(m.last_seen_at)],
    ['Enabled', m => enabledPill(m.enabled)],
    ['Last read', m => statusBadge(m.read_status)],
    [sortHead('Read at', 'last_read_at', 'desc'), m => fmtTime(m.last_read_at)],
    [sortHead('Clock offset', 'clock_drift_s'), m => m.clock_drift_s === null ? '' :
      h('span', { class: Math.abs(m.clock_drift_s) > CLOCK_WARN_S ? 'warn-text' : '', title: Math.round(m.clock_drift_s) + ' s' },
        fmtDrift(m.clock_drift_s)), 'num'],
    [sortHead('Location', 'location'), m => m.location],
    ['Last error', m => m.last_error || '', 'wrap'],
  ].filter(Boolean);

  const listWrap = h('div');
  let list = null;
  function refresh() {
    history.replaceState(null, '', '#/meters' + qs(params()));
    selected.clear();
    rows = [];
    list = pagedList('/meters', params(), columns(), 'No meters match these filters.',
      { onRows: r => { rows = r; updateBar(); } });
    listWrap.replaceChildren(list);
    updateBar();
  }
  let t = null;
  const later = () => { clearTimeout(t); t = setTimeout(refresh, 300); };
  cleanups.push(() => clearTimeout(t));
  search.addEventListener('input', later);
  loc.addEventListener('input', later);
  [problems[1], clockOff[1], group, model, online, readStatus].forEach(el => el.addEventListener('change', refresh));
  const exportBtn = csvBtn(b => downloadCsv(b, '/meters', params(), 'meters.csv'));
  const reset = h('button', { type: 'button', class: 'link', onclick: () => {
    search.value = loc.value = group.value = model.value = online.value = readStatus.value = '';
    problems[1].checked = clockOff[1].checked = false;
    refresh();
  } }, 'Reset filters');
  refresh();
  return h('div', {},
    pageHead('Meter inventory', { sub: 'All registered meters, their link state and last read.',
      actions: [exportBtn, can('operator') ? primaryBtn('Add meter', () => go('#/meters/new')) : null] }),
    h('div', { class: 'panel toolbar' },
      h('label', { class: 'field search-field' }, 'Search', h('span', { class: 'input-icon' }, icon('search', 'sm'), search)),
      field('Location', loc), datalist('meter-locations', locs.items.map(l => l.location)),
      field('Group', group), field('Model', model), field('Link', online), field('Last read', readStatus), problems[0], clockOff[0], reset),
    bulk ? bulkBar : null,
    listWrap);
}

function meterForm(m, models, devices, isNew) {
  // devices: list of board ids (admin) or null (operator: typed in)
  const f = {
    serial: h('input', { value: m.serial || '', required: true, disabled: !isNew }),
    model: select(isNew ? [['', 'Choose…'], ...models] : models, m.model),
    device_id: devices
      ? select([['', '(no board)'], ...devices], m.device_id || '')
      : h('input', { value: m.device_id || '', placeholder: '(no board)' }),
    client_sap: h('input', { type: 'number', min: 0, value: m.client_sap ?? 32 }),
    server_addr: h('input', { type: 'number', min: 0, value: m.server_addr ?? 1 }),
    auth: select(['low', 'none'], m.auth || 'low'),
    password: h('input', { type: 'password', autocomplete: 'new-password',
      placeholder: isNew ? 'LLS password' : (m.password_set ? 'set (leave empty to keep)' : 'not set') }),
    location: h('input', { value: m.location || '' }),
  };
  const enabled = checkbox('Enabled (read by the schedules)', m.enabled !== false);
  if (!can('operator')) Object.values(f).concat([enabled[1]]).forEach(el => { el.disabled = true; });
  const grid = h('div', { class: 'form-grid' },
    field('Serial', f.serial), field('Model', f.model), field('Board (device ID)', f.device_id),
    field('Client SAP', f.client_sap), field('Server address', f.server_addr), field('Auth', f.auth),
    field('LLS password', f.password), field('Location', f.location));
  return {
    node: h('div', {}, grid, isNew ? null : h('div', { class: 'actions' }, enabled[0])),
    values() {            // all fields, typed
      return {
        serial: f.serial.value.trim(), model: f.model.value, device_id: f.device_id.value.trim() || null,
        client_sap: Number(f.client_sap.value), server_addr: Number(f.server_addr.value), auth: f.auth.value,
        password: f.password.value, location: f.location.value, enabled: enabled[1].checked,
      };
    },
  };
}

async function boardIds() {
  if (!can('admin')) return null;
  const d = await api('GET', '/devices?limit=1000');
  return d.items.map(x => x.device_id);
}

async function viewMeterNew() {
  if (!can('operator')) return empty('Adding meters needs the operator role.', '', 'lock');
  const [models, devices] = await Promise.all([api('GET', '/models?limit=1000'), boardIds()]);
  const form = meterForm({}, models.items.map(m => m.model), devices, true);
  const box = msgBox();
  const save = h('button', { type: 'submit', class: 'primary' }, 'Add meter');
  return h('div', {}, pageHead('Add meter', { back: ['#/meters', 'Meter inventory'] }),
    h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(save, box, async () => {
        const v = form.values();
        const body = { serial: v.serial, model: v.model, client_sap: v.client_sap, server_addr: v.server_addr,
          auth: v.auth, location: v.location };
        if (v.device_id) body.device_id = v.device_id;
        if (v.password) body.password = v.password;
        const m = await api('POST', '/meters', body);
        toast(`Meter ${m.serial} added.`, 'ok');
        go('#/meters/' + enc(m.serial));
      });
    } }, form.node, h('div', { class: 'actions' }, save, h('a', { href: '#/meters' }, 'Cancel')), box));
}

// ---- meter detail: identity strip, "Read now", tabs loaded when opened
const METER_TABS = [
  ['overview', 'Overview', 'viewer'], ['instant', 'Instantaneous', 'viewer'], ['profile', 'Load profile', 'viewer'],
  ['billing', 'Billing', 'viewer'], ['daily', 'Daily', 'viewer'], ['log', 'Event log', 'viewer'],
  ['events', 'HES events', 'viewer'], ['settings', 'DLMS settings', 'viewer'], ['comms', 'Communication', 'operator'],
  ['jobs', 'Jobs', 'viewer'], ['activity', 'Activity', 'admin'],
];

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
    list = pagedList('/events', params(), cols, emptyText, { onRows: (r, more) => { rows = r; bar(); if (onRows) onRows(r, more); } });
    wrap.replaceChildren(list);
    bar();
  }
  function done() { load(); if (onChange) onChange(); }
  load();
  return { node: h('div', {}, op ? selBar : null, wrap), reload: load, done };
}

async function viewMeter(serial, tab) {
  const m = await api('GET', '/meters/' + enc(serial));
  await loadNames(m.model);
  const tabs = METER_TABS.filter(t => can(t[2]));
  if (!tabs.some(t => t[0] === tab)) tab = 'overview';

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
    history.replaceState(null, '', '#/meters/' + enc(serial) + (id === 'overview' ? '' : '/' + id));
    bar.querySelectorAll('[role=tab]').forEach(b => {
      const on = b.dataset.tab === id;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
    });
    body.replaceChildren(skeleton());
    const g = gen;
    Promise.resolve(METER_TAB_VIEWS[id](ctx)).then(node => { if (g === gen) body.replaceChildren(node); })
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
    pageHead('Meter ' + serial, { back: ['#/meters', 'Meter inventory'], actions: [readCtl] }),
    ident, bar, body);
}

// --- tab: overview
async function meterOverview(ctx) {
  const { m, serial } = ctx;
  const status = panel('Status', h('dl', { class: 'kv' },
    h('dt', {}, 'Last error'), h('dd', {}, m.last_error ? `${fmtTime(m.last_error_at)} ${m.last_error}` : h('span', { class: 'muted' }, 'none')),
    h('dt', {}, 'Trace'), h('dd', {}, m.trace_until ? badge('on until ' + fmtTime(m.trace_until), 'info') : 'off'),
    h('dt', {}, 'Groups'), h('dd', {}, m.groups.length ? m.groups.map((g, i) =>
      [i ? ', ' : '', h('a', { href: '#/groups/' + enc(g) }, g)]) : h('span', { class: 'muted' }, 'none')),
    h('dt', {}, 'DLMS'), h('dd', {}, `client SAP ${m.client_sap}, server ${m.server_addr}, auth ${m.auth}`,
      m.auth !== 'none' && !m.password_set ? h('span', { class: 'bad' }, ' (no password set)') : null),
    h('dt', {}, 'Readings'), h('dd', {}, `${m.latest_readings.length} objects stored · `,
      h('button', { type: 'button', class: 'link', onclick: () => ctx.show('instant') }, 'view values'))));
  const jobsWrap = h('div'), evWrap = h('div');
  async function load() {
    const [j, e] = await Promise.all([api('GET', '/jobs' + qs({ serial, limit: 5 })), api('GET', '/events' + qs({ serial, limit: 5 }))]);
    jobsWrap.replaceChildren(table(JOB_COLUMNS.filter(c => c[0] !== 'Error'), j.items, 'No jobs yet.'));
    evWrap.replaceChildren(table(EVENT_COLUMNS.filter(c => c[0] !== 'Job'), e.items, 'No events.'));
  }
  await load();
  ctx.live(load);
  const more = (label, id) => h('button', { type: 'button', class: 'link small', onclick: () => ctx.show(id) }, label);
  return h('div', {}, status, nameplatePanel(ctx), tariffPanel(ctx), await clockPanel(ctx),
    h('div', { class: 'grid-2' },
      h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Recent jobs'), more('All jobs', 'jobs')), jobsWrap),
      h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Recent events'), more('All events', 'events')), evWrap)));
}

// name plate: who the meter is and how it is set up (nameplate jobs, once a day)
function nameplatePanel(ctx) {
  const np = ctx.m.nameplate;
  const head = h('div', { class: 'panel-head' }, h('h2', {}, 'Name plate'),
    np ? h('span', { class: 'small muted' }, `read ${fmtTime(np.read_at)} · last changed ${fmtTime(np.changed_at)}`) : null);
  if (!np) {
    return h('section', { class: 'panel' }, head, empty('No name plate read yet',
      can('operator') ? 'Choose "Name plate" next to Read now.' : 'It is read once a day.', 'inbox'));
  }
  // capture and demand periods (1.0.0.8.x) are seconds; the meter sends them without a unit
  const unit = v => v.unit || (v.obis.startsWith('1.0.0.8.') && typeof v.value === 'number' ? 's' : '');
  return h('section', { class: 'panel' }, head, h('dl', { class: 'kv' }, np.values.flatMap(v => [
    h('dt', { title: v.obis }, v.name || v.obis),
    h('dd', {}, String(v.value), unit(v) ? h('span', { class: 'muted' }, ' ' + unit(v)) : null)])));
}

// time-of-day zones (IS 15959 activity calendar, tariff jobs once a week). Zone n wears
// categorical slot n (--zone-n); labels, a legend and a table carry it too, never colour alone.
const zoneCls = z => 'zone-' + (z >= 1 && z <= 8 ? z : 'x');
const hhmm = t => { const [a, b] = t.split(':').map(Number); return a * 60 + b; };
function zoneBar(zones) {
  const bar = h('div', { class: 'zone-bar', role: 'img',
    'aria-label': zones.map(z => `zone ${z.zone} ${z.from} to ${z.to}`).join(', ') },
  zones.map(z => {
    const mins = hhmm(z.to) - hhmm(z.from);
    return h('span', { class: 'zone-seg ' + zoneCls(z.zone), style: `flex-grow:${mins}`,
      onmousemove: e => showTip(e, `Zone ${z.zone}`, [[zoneCls(z.zone), 'Hours', `${z.from}–${z.to}`]]),
      onmouseleave: hideTip }, mins >= 90 ? 'Z' + z.zone : '');
  }));
  const ticks = h('div', { class: 'zone-ticks small muted' }, ['00', '06', '12', '18', '24'].map(t => h('span', {}, t)));
  return [bar, ticks];
}
function tariffPanel(ctx) {
  const t = ctx.m.tariff;
  const head = h('div', { class: 'panel-head' }, h('h2', {}, 'Tariff zones'),
    t ? h('span', { class: 'small muted' }, `read ${fmtTime(t.read_at)} · last changed ${fmtTime(t.changed_at)}`) : null);
  if (!t) {
    return h('section', { class: 'panel' }, head, empty('No tariff calendar read yet',
      can('operator') ? 'Choose "Tariff zones" next to Read now.' : 'It is read once a week.', 'inbox'));
  }
  const cal = t.calendar ? t.data[t.calendar] : null;
  const act = cal?.active;
  const day = t.today;
  const zones = day ? [...new Set(day.zones.map(z => z.zone))].sort((a, b) => a - b) : [];
  const facts = h('dl', { class: 'kv' },
    h('dt', {}, 'Calendar'), h('dd', {}, act ? (act.name || h('span', { class: 'muted' }, 'no name')) :
      h('span', { class: 'muted' }, 'the meter did not answer for its calendar')),
    day ? [h('dt', {}, 'Today'), h('dd', {}, `${day.date} · season ${day.season || '?'} · week ${day.week || '?'} · day profile ${day.day_id}`)] : null,
    h('dt', {}, 'Zones numbered by'), h('dd', {}, t.zones_by === 'position'
      ? 'position of the switch in the day profile (model setting)' : 'script selector (IS 15959)'),
    h('dt', {}, 'Billing date'), h('dd', {}, t.schedules.length ? t.schedules.map(x => x.text).join('; ') :
      h('span', { class: 'muted' }, 'not read')),
    h('dt', {}, 'Next calendar'), h('dd', {}, t.pending ? [badge('pending', 'warn'), ` ${t.pending.name || 'no name'} ` +
      (t.pending.activate_at ? 'from ' + t.pending.activate_at : '(no activation time set)')]
      : h('span', { class: 'muted' }, 'none waiting')));
  // a switch as the meter lists it: no time = an unused slot; its zone by the model's setting
  const swText = s => !s.at || s.at.includes('*') ? `slot ${s.slot ?? '?'} unused`
    : `${s.at} zone ${t.zones_by === 'position' ? (s.slot ?? '?') : s.zone}`;
  const today = day ? [legend(zones.map(z => [zoneCls(z), `Zone ${z}`])), ...zoneBar(day.zones),
    table([['From', z => z.from], ['To', z => z.to], ['Zone', z => 'Zone ' + z.zone],
      ['Every day', z => t.zone_hours[z.zone] ? t.zone_hours[z.zone] : h('span', { class: 'muted' }, 'differs by day')]], day.zones)]
    : empty('No zones for today', 'The calendar does not say which day profile applies today.', 'chart');
  const details = act ? h('details', { class: 'tariff-details' }, h('summary', {}, 'Seasons, weeks and day profiles'),
    table([['Season', x => x.name], ['Starts', x => x.start], ['Week', x => x.week]], act.seasons || [], 'No seasons.'),
    table([['Week', x => x.name], ...['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].map((d, i) => [d, x => String(x.days[i])])],
      act.weeks || [], 'No weeks.'),
    table([['Day profile', x => String(x.id)], ['Switches', x => x.switches.map(swText).join(' · '), 'wrap']],
      act.days || [], 'No day profiles.')) : null;
  return h('section', { class: 'panel' }, head, facts, today, details);
}

// meter clock: offset at the last check, jumps, offset over 7 days. The HES never writes the
// meter clock (it needs a higher-level password): it keeps both times instead.
async function clockPanel(ctx) {
  const { m, serial } = ctx;
  const since = new Date(Date.now() - 7 * 86400000).toISOString();
  const [checks, jumps] = await Promise.all([
    api('GET', `/meters/${enc(serial)}/clock` + qs({ from: since, limit: 2000 })),
    api('GET', '/events' + qs({ serial, kind: 'clock_jump', limit: 5 })),
  ]);
  const last = checks.items[0];
  const pts = checks.items.filter(c => c.drift_s !== null).slice().reverse()
    .map(c => ({ t: Date.parse(c.ts), v: Math.round(c.drift_s), label: c.ts }));
  const facts = h('dl', { class: 'kv' },
    h('dt', {}, 'Offset'), h('dd', {}, driftBadge(m.clock_drift_s),
      m.clock_drift_s === null ? null : h('span', { class: 'muted small' }, ` ${Math.round(m.clock_drift_s)} s, meter minus network time`)),
    h('dt', {}, 'Last check'), h('dd', {}, last ? `${fmtTime(last.ts)} (meter showed ${fmtTime(last.meter_time)})` :
      h('span', { class: 'muted' }, 'none: checked on every instant or profile read')),
    h('dt', {}, 'Jumps'), h('dd', {}, jumps.items.length ? jumps.items.map((e, i) => [i ? '; ' : '', fmtTime(e.ts),
      ` ${fmtDrift(e.data?.previous_drift_s)} → ${fmtDrift(e.data?.drift_s)}`])
      : h('span', { class: 'muted' }, 'none recorded')),
    h('dt', {}, 'How times are kept'), h('dd', { class: 'small' }, 'The HES does not set the meter clock. Instant values are ' +
      'stamped with network time when read. Load profile rows keep the meter\'s own time and also get network time ' +
      '(meter time minus the offset of the same session\'s clock check).'));
  return h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Meter clock')), facts,
    pts.length > 1 ? [legend([['m-good', 'Offset (s), last 7 days']]), timeChart(pts, 'Clock offset', 's')] : null);
}

// --- tab: instantaneous values, grouped by phase (IEC 62056-61: OBIS C 21-40 L1, 41-60 L2, 61-80 L3)
const PHASES = [['r', 'R phase', 'L1'], ['y', 'Y phase', 'L2'], ['b', 'B phase', 'L3']];
const QTY = { 1: 'Active power import', 2: 'Active power export', 3: 'Reactive power import', 4: 'Reactive power export',
  9: 'Apparent power import', 10: 'Apparent power export', 11: 'Current', 12: 'Voltage', 13: 'Power factor', 14: 'Frequency' };
const QTY_ORDER = [12, 11, 13, 1, 2, 3, 4, 9, 10, 14];
const TOTAL_NAMES = {   // last-resort names (the API names nearly every IS 15959 code)
  '1.0.1.7.0.255': 'Active power import', '1.0.2.7.0.255': 'Active power export', '1.0.9.7.0.255': 'Apparent power import',
  '1.0.13.7.0.255': 'Power factor', '1.0.14.7.0.255': 'Frequency', '1.0.91.7.0.255': 'Neutral current',
  '1.0.1.8.0.255': 'Active energy import', '1.0.2.8.0.255': 'Active energy export',
  '1.0.9.8.0.255': 'Apparent energy import', '1.0.10.8.0.255': 'Apparent energy export',
};
const nf3 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 });
const fmtReading = r => typeof r.value === 'number' ? nf3.format(r.value) : (r.value_text ?? fmtVal(r.value));
function obisParts(obis) { return String(obis).split('.').map(Number); }

function meterInstant(ctx) {
  const readings = ctx.m.latest_readings;
  if (!readings.length) {
    return empty('No readings yet.', can('operator') ? 'Queue an instant values read with "Read now" above.' : '');
  }
  const phase = { r: [], y: [], b: [] }, totals = [], energy = [], other = [];
  for (const r of readings) {
    const [a, c, d] = (p => [p[0], p[2], p[3]])(obisParts(r.obis));
    if (a === 1 && c >= 21 && c <= 80) {
      const k = c <= 40 ? 'r' : c <= 60 ? 'y' : 'b';
      phase[k].push({ ...r, q: (c - 1) % 20 + 1 });
    } else if (a === 1 && d === 8) energy.push(r);
    else if (a === 1 && (d === 7 || c === 14 || c === 13 || c === 91)) totals.push(r);
    else other.push(r);
  }
  const label = r => r.name || (r.q && QTY[r.q]) || TOTAL_NAMES[r.obis] || r.obis;
  const line = r => h('div', { class: 'reading' },
    h('span', { class: 'reading-name', title: r.obis }, label(r)),
    h('span', { class: 'reading-val' }, fmtReading(r), r.unit ? h('span', { class: 'unit' }, ' ' + r.unit) : null),
    h('span', { class: 'reading-ts' }, fmtTime(r.ts)));
  const cards = [];
  for (const [k, name, ln] of PHASES) {
    if (!phase[k].length) continue;
    const rs = phase[k].sort((x, y) => (QTY_ORDER.indexOf(x.q) + 1 || 99) - (QTY_ORDER.indexOf(y.q) + 1 || 99));
    cards.push(h('section', { class: 'phase-card ph-' + k },
      h('div', { class: 'phase-head' }, h('span', { class: 'ph-dot' }), h('strong', {}, name), h('span', { class: 'muted small' }, ln)),
      rs.map(line)));
  }
  const group = (title, rs) => rs.length ? h('section', { class: 'phase-card ph-none' },
    h('div', { class: 'phase-head' }, h('strong', {}, title)), rs.map(line)) : null;
  const newest = readings.reduce((a, r) => (r.ts > a ? r.ts : a), '');
  return h('div', {},
    h('p', { class: 'muted small' }, 'Latest stored value of each object, each with the network time it was read at ' +
      '(not the meter clock', ctx.m.clock_drift_s !== null && Math.abs(ctx.m.clock_drift_s) > 60 ?
      [', which is ', fmtDrift(ctx.m.clock_drift_s), ' off'] : null, '). Newest read: ', fmtTime(newest), '.'),
    cards.length ? h('div', { class: 'phase-grid' }, cards) : null,
    h('div', { class: 'phase-grid' }, group('Totals', totals), group('Energy registers', energy)),
    other.length ? [h('div', { class: 'section-title' }, 'Other objects'), table([
      ['OBIS', r => h('span', { class: 'mono' }, r.obis)], ['Name', r => r.name || ''],
      ['Value', r => fmtReading(r), 'num'], ['Unit', r => r.unit || ''], ['Read at', r => fmtTime(r.ts)],
    ], other)] : null);
}

// --- tab: load profile
// 'YYYY-MM-DDTHH:MM' of an ISO time moved by ms, in the ISO time's own offset (the meter time zone)
function shiftLocal(iso, ms) {
  const m = String(iso).match(/([+-])(\d\d):(\d\d)$/);
  const off = m ? (m[1] === '-' ? -1 : 1) * (Number(m[2]) * 60 + Number(m[3])) : 0;
  return new Date(Date.parse(iso) + ms + off * 60000).toISOString().slice(0, 16);
}
function niceRange(lo, hi, count = 4) {
  if (lo >= 0 && lo < hi * 0.5) lo = 0;
  if (hi === lo) { hi = lo + 1; lo = lo > 0 ? lo - 1 : lo; }
  const raw = (hi - lo) / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(x => x * mag).find(x => x >= raw);
  const ticks = [];
  for (let v = Math.floor(lo / step) * step; v <= hi + step * 0.999; v += step) ticks.push(+v.toFixed(10));
  return ticks;
}
// Line over time; points [{t (ms), v, label}] ascending; the line breaks over gaps
function timeChart(points, name, unit) {
  return chartBox(`${name} over time`, w => {
    const H = 240, L = 56, R = 14, T = 10, B = 24, iw = w - L - R, ih = H - T - B;
    const ticks = niceRange(Math.min(...points.map(p => p.v)), Math.max(...points.map(p => p.v)));
    const lo = ticks[0], hi = ticks[ticks.length - 1];
    const t0 = points[0].t, t1 = points[points.length - 1].t;
    const x = t => L + (t1 === t0 ? iw / 2 : ((t - t0) / (t1 - t0)) * iw), y = v => T + ih - ((v - lo) / (hi - lo)) * ih;
    const svg = s('svg', { viewBox: `0 0 ${w} ${H}`, width: w, height: H, class: 'viz' });
    ticks.forEach(tk => svg.append(s('line', { x1: L, x2: w - R, y1: y(tk), y2: y(tk), class: tk === lo ? 'axis-line' : 'grid' }),
      s('text', { x: L - 6, y: y(tk) + 4, class: 'tick', 'text-anchor': 'end' }, nf3.format(tk))));
    const nLab = Math.max(2, Math.floor(iw / 110));
    for (let i = 0; i < nLab; i++) {
      const p = points[Math.round(i * (points.length - 1) / (nLab - 1))];
      svg.append(s('text', { x: x(p.t), y: H - 6, class: 'tick', 'text-anchor': i === 0 ? 'start' : i === nLab - 1 ? 'end' : 'middle' },
        p.label.slice(5, 16).replace('T', ' ')));
    }
    const steps = points.slice(1).map((p, i) => p.t - points[i].t).sort((a, b) => a - b);
    const gap = (steps[Math.floor(steps.length / 2)] || 0) * 1.5;
    let d = '';
    points.forEach((p, i) => { d += (i && p.t - points[i - 1].t <= gap ? 'L' : 'M') + x(p.t).toFixed(1) + ' ' + y(p.v).toFixed(1); });
    svg.append(s('path', { d, class: 'line' }));
    if (points.length <= 60) points.forEach(p => svg.append(s('circle', { cx: x(p.t), cy: y(p.v), r: 3, class: 'dot' })));
    const cross = s('line', { y1: T, y2: T + ih, class: 'crosshair', visibility: 'hidden' });
    const mark = s('circle', { r: 4.5, class: 'dot', visibility: 'hidden' });
    svg.append(cross, mark);
    const hit = s('rect', { x: L, y: T, width: iw, height: ih, class: 'hit' });
    hit.addEventListener('mousemove', e => {
      const box = svg.getBoundingClientRect(), px = (e.clientX - box.left) * (w / box.width);
      const t = t0 + ((px - L) / iw) * (t1 - t0);
      let best = points[0];
      for (const p of points) if (Math.abs(p.t - t) < Math.abs(best.t - t)) best = p;
      cross.setAttribute('x1', x(best.t)); cross.setAttribute('x2', x(best.t)); cross.setAttribute('visibility', 'visible');
      mark.setAttribute('cx', x(best.t)); mark.setAttribute('cy', y(best.v)); mark.setAttribute('visibility', 'visible');
      showTip(e, best.label.slice(0, 16).replace('T', ' '), [['m-good', name, nf3.format(best.v) + (unit ? ' ' + unit : '')]]);
    });
    hit.addEventListener('mouseleave', () => { hideTip(); cross.setAttribute('visibility', 'hidden'); mark.setAttribute('visibility', 'hidden'); });
    svg.append(hit);
    return svg;
  });
}

async function meterProfile(ctx) {
  const { serial, m } = ctx;
  const path = `/meters/${enc(serial)}/load-profile`;
  const recent = await api('GET', path + qs({ limit: 200 }));
  const opRead = can('operator');
  if (!recent.items.length) {
    const b = opRead ? h('button', { type: 'button', class: 'primary', onclick: () => ctx.queueRead(b, 'profile') },
      icon('play', 'sm'), 'Read load profile') : null;
    return h('div', {}, empty('No load profile stored yet.', opRead ? 'A profile read fetches it from the meter.' : ''),
      b ? h('div', { class: 'actions' }, b) : null);
  }
  const profiles = [...new Set(recent.items.map(r => r.profile_obis))];
  let tmode = 'network';
  const tcol = r => tmode === 'network' ? r.ts_net : r.ts;
  let latest = tcol(recent.items[0]);
  const prof = select(profiles.map(p => [p, nameOf(p) ? `${nameOf(p)} (${p})` : p]), profiles[0]);
  const from = h('input', { type: 'datetime-local', value: shiftLocal(latest, -86400000) });
  const to = h('input', { type: 'datetime-local', value: shiftLocal(latest, 60000) });
  const span = h('div', { class: 'seg sm' }, [['1 day', 1], ['7 days', 7], ['30 days', 30]].map(([l, days]) =>
    h('button', { type: 'button', onclick: () => { from.value = shiftLocal(latest, -days * 86400000); to.value = shiftLocal(latest, 60000); load(); } }, l)));
  const channel = select([], '');
  const out = h('div', {}, skeleton());
  const params = () => ({ profile: prof.value, from: from.value, to: to.value, time: tmode });
  const tseg = h('div', { class: 'seg sm', role: 'group', 'aria-label': 'Time base' });
  const drawSeg = () => tseg.replaceChildren(...[['network', 'Network time'], ['meter', 'Meter time']].map(([k, l]) =>
    h('button', { type: 'button', 'aria-pressed': k === tmode ? 'true' : 'false',
      title: k === 'network' ? 'Server (NTP) time: meter time minus the clock offset' : 'The meter\'s own clock, as it stamped the rows',
      onclick: () => {
        if (k === tmode) return;
        // keep the same instants: move from / to by the offset of the newest row
        const r0 = recent.items[0], d = Date.parse(r0.ts_net) - Date.parse(r0.ts);
        const mv = v => v ? shiftLocal(v + (r0.ts.match(/[+-]\d\d:\d\d$/) || [''])[0], k === 'network' ? d : -d) : v;
        from.value = mv(from.value); to.value = mv(to.value);
        tmode = k; latest = tcol(r0); drawSeg(); reload();
      } }, l)));
  drawSeg();
  let rows = [];
  const srcCell = r => r.time_src && r.time_src !== 'session'
    ? h('span', { title: TIME_SRC[r.time_src]?.[0] || r.time_src }, badge(r.time_src, TIME_SRC[r.time_src]?.[1] || '')) : '';
  function draw() {
    const ch = channel.value;
    const pts = rows.filter(r => typeof r.vals[ch] === 'number').map(r => ({ t: Date.parse(tcol(r)), v: r.vals[ch], label: tcol(r) }));
    const unit = rows.find(r => r.units && r.units[ch])?.units[ch] || '';
    const chans = channel.options.length ? [...channel.options].map(o => o.value) : [];
    const net = tmode === 'network';
    const tbl = table([[net ? 'Network time' : 'Meter time', r => fmtTime(tcol(r))],
      [net ? 'Meter time' : 'Network time', r => h('span', { class: 'muted' }, fmtTime(net ? r.ts : r.ts_net))],
      ['Clock', srcCell],
      ...chans.map(c => [`${nameOf(c) || c}${rows.find(r => r.units && r.units[c]) ? ' (' + rows.find(r => r.units && r.units[c]).units[c] + ')' : ''}`,
        r => typeof r.vals[c] === 'number' ? nf3.format(r.vals[c]) : fmtVal(r.vals[c]), 'num'])], rows, 'No rows in this range.');
    out.replaceChildren(
      pts.length ? h('section', { class: 'panel' }, h('div', { class: 'card-head' },
        h('div', {}, h('h2', {}, nameOf(ch) || ch), h('div', { class: 'muted small' }, `${pts.length} intervals`, unit ? ' · ' + unit : ''))),
      legend([['m-good', (nameOf(ch) || ch) + (unit ? ' (' + unit + ')' : '')]]), timeChart(pts, nameOf(ch) || ch, unit))
        : rows.length ? empty('This channel has no numeric values in the range.') : null,
      tbl);
  }
  async function load() {
    out.replaceChildren(skeleton());
    const d = await api('GET', path + qs({ ...params(), limit: 5000 }));
    rows = d.items.slice().reverse();
    const chans = [...new Set(rows.flatMap(r => Object.keys(r.vals || {})))];
    const keep = chans.includes(channel.value) ? channel.value : chans[0];
    channel.replaceChildren(...chans.map(c => h('option', { value: c, selected: c === keep ? true : null }, nameOf(c) ? `${nameOf(c)} (${c})` : c)));
    draw();
    if (d.next) toast('Showing the first 5000 intervals of this range: narrow it to see the rest.', 'info');
  }
  const reload = () => load().catch(e => { if (e.status !== 401) out.replaceChildren(errorState(e.message, reload)); });
  [prof, from, to].forEach(el => el.addEventListener('change', reload));
  channel.addEventListener('change', draw);
  const exp = csvBtn(b => downloadCsv(b, path, params(), `load-profile-${serial}.csv`));
  let readRange = null;
  if (opRead) {
    readRange = h('button', { type: 'button', title: 'Read this range from the meter again',
      onclick: () => ctx.queueRead(readRange, 'profile', { from: from.value || undefined, to: to.value || undefined, time: tmode }) },
    icon('play', 'sm'), 'Read range from meter');
  }
  reload();
  return h('div', {},
    h('div', { class: 'panel toolbar' }, profiles.length > 1 ? field('Profile', prof) : null, h('div', { class: 'field' }, 'Time', tseg), field('From', from), field('To', to),
      h('div', { class: 'field' }, 'Quick range', span), field('Channel', channel), h('div', { class: 'toolbar-end' }, readRange, exp)),
    out);
}

// ------------------------------------------------------------------ billing and daily profiles
const BILLING_OBIS = '1.0.98.1.0.255', DAILY_OBIS = '1.0.99.2.0.255';   // IS 15959
const KILO = { Wh: 'kWh', W: 'kW', VAh: 'kVAh', VA: 'kVA', varh: 'kvarh', var: 'kvar' };
// a stored value in display units: Wh -> kWh ...; [number or text, unit]
function dispVal(v, unit) {
  if (typeof v !== 'number') return [v, unit || ''];
  return KILO[unit] ? [v / 1000, KILO[unit]] : [v, unit || ''];
}
const nf2 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
function fmtReg(row, key) {
  const raw = row?.vals?.[key];
  if (raw === null || raw === undefined) return '';
  const [v, u] = dispVal(raw, row.units?.[key]);
  return typeof v === 'number' ? nf2.format(v) + (u ? ' ' + u : '') : String(v);
}
// channel names: the resolved name (NAMES), else IS 15959 rules from the OBIS code
const QTY_NAME = { 1: 'kWh import', 2: 'kWh export', 5: 'kvarh Q1', 6: 'kvarh Q2', 7: 'kvarh Q3', 8: 'kvarh Q4',
  9: 'kVAh import', 10: 'kVAh export', 3: 'kvarh import', 4: 'kvarh export' };
function chanName(key) {
  const named = nameOf(key);
  if (named) return named;
  const [obis, attr] = key.split(':');
  const [a, , c, d, e] = obisParts(obis);
  const zone = e ? ` zone ${e}` : '';
  if (obis === '0.0.0.1.2.255') return 'Billing date';
  if (obis === '0.0.94.91.13.255') return 'Power-on duration';
  if (a === 1 && c === 13 && d === 0) return 'Average power factor';
  if (a === 1 && d === 8 && QTY_NAME[c]) return QTY_NAME[c] + zone;
  if (a === 1 && d === 6 && (c === 1 || c === 9)) return `MD ${c === 1 ? 'kW' : 'kVA'}${zone}${attr === '5' ? ' time' : ''}`;
  if (obis.startsWith('0.0.96.99.') || obis.startsWith('0.1.96.99.')) return `Tariff setting ${obis}`;
  return obis + (attr ? ':' + attr : '');
}
// consumption between consecutive rows (ascending) of one counter, in display units
function deltas(rows, key) {
  const out = [];
  for (let i = 1; i < rows.length; i++) {
    const a = rows[i - 1].vals?.[key], b = rows[i].vals?.[key];
    if (typeof a !== 'number' || typeof b !== 'number') continue;
    const [v, u] = dispVal(b - a, rows[i].units?.[key] || rows[i - 1].units?.[key]);
    out.push({ row: rows[i], prev: rows[i - 1], v, unit: u });
  }
  return out;
}
// Single-series columns: items [{label, full, v}]
function columnChart(items, name, unit) {
  return chartBox(name, w => {
    const H = 220, L = 52, R = 8, T = 10, B = 24, iw = w - L - R, ih = H - T - B;
    const ticks = niceTicks(Math.max(1e-9, ...items.map(x => x.v)));
    const top = ticks[ticks.length - 1], y = v => T + ih - (Math.max(0, v) / top) * ih;
    const slot = iw / Math.max(1, items.length), bw = Math.max(2, Math.min(28, slot * 0.68));
    const svg = s('svg', { viewBox: `0 0 ${w} ${H}`, width: w, height: H, class: 'viz' });
    ticks.forEach(t => svg.append(s('line', { x1: L, x2: w - R, y1: y(t), y2: y(t), class: t ? 'grid' : 'axis-line' }),
      s('text', { x: L - 6, y: y(t) + 4, class: 'tick', 'text-anchor': 'end' }, nf2.format(t))));
    const every = Math.max(1, Math.ceil(52 / slot));
    items.forEach((x, i) => {
      const cx = L + slot * i + slot / 2;
      if (i % every === 0) svg.append(s('text', { x: cx, y: H - 6, class: 'tick', 'text-anchor': 'middle' }, x.label));
      const hh = Math.max(0, T + ih - y(x.v));
      if (hh) svg.append(s('path', { d: barPath(cx - bw / 2, y(x.v), bw, hh, 3), class: x.cls || 'm-accent' }));
      const hit = s('rect', { x: L + slot * i, y: T, width: slot, height: ih, class: 'hit' });
      hit.addEventListener('mousemove', e => showTip(e, x.full, [[x.cls || 'm-accent', name, nf2.format(x.v) + (unit ? ' ' + unit : '')]]));
      hit.addEventListener('mouseleave', hideTip);
      svg.append(hit);
    });
    return svg;
  });
}
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
// a billing row closes the period before its billing date: 2026-12-01 00:00 -> "Nov 2026"
function periodLabel(ts) {
  const y = Number(ts.slice(0, 4)), m = Number(ts.slice(5, 7)), d = Number(ts.slice(8, 10)), hm = ts.slice(11, 16);
  if (d === 1 && hm === '00:00') return m === 1 ? `Dec ${y - 1}` : `${MONTHS[m - 2]} ${y}`;
  return ts.slice(0, 10);
}

// --- tab: billing
async function meterBilling(ctx) {
  const { serial, m } = ctx;
  const path = `/meters/${enc(serial)}/billing`;
  const [hist, cur] = await Promise.all([api('GET', path + qs({ limit: 36 })), api('GET', path + '/current')]);
  const opRead = can('operator');
  const readBtn = opRead ? h('button', { type: 'button', class: 'primary', title: 'Read new billing periods and the open period',
    onclick: () => ctx.queueRead(readBtn, 'profile', { profiles: [BILLING_OBIS] }) }, icon('play', 'sm'), 'Read billing now') : null;
  const rows = hist.items.slice().reverse();          // oldest first
  const current = cur.current;
  if (!rows.length && !current) {
    return h('div', {}, empty('No billing data stored yet.',
      opRead ? 'A billing read fetches the stored periods (about a year) from the meter.' :
        'Billing periods appear after a profile read of the billing profile.'),
    readBtn ? h('div', { class: 'actions' }, readBtn) : null);
  }
  const KWH = '1.0.1.8.0.255', KVAH = '1.0.9.8.0.255', MDW = '1.0.1.6.0.255', MDVA = '1.0.9.6.0.255', PF = '1.0.13.0.0.255';
  const bars = deltas(current ? [...rows, current] : rows, KWH).map(d => ({
    label: d.row === current ? 'Now' : periodLabel(d.row.ts).replace(/ \d{4}$/, ''),
    full: d.row === current ? `Open period, so far (to ${fmtTime(d.row.ts)})` : `${periodLabel(d.row.ts)} (billing date ${fmtTime(d.row.ts)})`,
    v: d.v, unit: d.unit, cls: d.row === current ? 'm-none' : 'm-accent' }));
  const unit = bars[0]?.unit || 'kWh';
  const mdCell = (r, k) => r.vals?.[k] === undefined ? '' : h('span', {}, fmtReg(r, k), r.vals[k + ':5'] ?
    h('div', { class: 'muted small' }, fmtTime(r.vals[k + ':5'])) : null);
  const pick = select([...(current ? [['current', 'Open period (so far)']] : []),
    ...hist.items.map((r, i) => [String(i), `${periodLabel(r.ts)} · billing date ${fmtTime(r.ts)}`])], current ? 'current' : '0');
  const detail = h('div');
  function drawDetail() {
    const r = pick.value === 'current' ? current : hist.items[Number(pick.value)];
    const keys = Object.keys(r.vals || {}).filter(k => !k.endsWith(':5'));
    const grp = { energy: [], md: [], other: [] };
    for (const k of keys) {
      const [, , , d] = obisParts(k);
      (k.startsWith('1.') && d === 8 ? grp.energy : k.startsWith('1.') && d === 6 ? grp.md : grp.other).push(k);
    }
    const hours = ctx.m.tariff?.zone_hours || {};
    const zoneLabel = k => { const e = obisParts(k)[4]; return k.startsWith('1.') && e && hours[e] ? ` (${hours[e]})` : ''; };
    const kv = list => h('dl', { class: 'kv' }, list.flatMap(k => [h('dt', { title: k }, chanName(k) + zoneLabel(k)),
      h('dd', {}, fmtReg(r, k), r.vals[k + ':5'] !== undefined ? h('span', { class: 'muted small' },
        r.vals[k + ':5'] ? ' at ' + fmtTime(r.vals[k + ':5']) : ' (no demand)') : null)]));
    detail.replaceChildren(...[h('div', { class: 'grid-2' },
      panel('Energy', kv(grp.energy)), panel('Maximum demand', kv(grp.md))),
    grp.other.length ? panel('Other', kv(grp.other)) : null,
    h('p', { class: 'muted small' }, r === current
      ? `Running values of the open period as of ${fmtTime(r.ts)} (meter time), read ${fmtTime(r.received_at)}.`
      : `Billing date ${fmtTime(r.ts)} (meter time), network time ${fmtTime(r.ts_net)}.`)].filter(Boolean));
  }
  pick.addEventListener('change', drawDetail);
  drawDetail();
  const exp = csvBtn(b => downloadCsv(b, path, {}, `billing-${serial}.csv`));
  return h('div', {},
    h('div', { class: 'panel toolbar' }, h('span', { class: 'muted small' },
      `${hist.items.length} closed period${hist.items.length === 1 ? '' : 's'}`,
      current ? ` · open period read ${fmtTime(current.received_at)}` : ''),
    h('div', { class: 'toolbar-end' }, readBtn, exp)),
    bars.length ? h('section', { class: 'panel' }, h('div', { class: 'card-head' },
      h('div', {}, h('h2', {}, 'Consumption per billing period'), h('div', { class: 'muted small' }, unit + ' import, from the kWh register'))),
    legend([['m-accent', 'Closed period'], ...(current ? [['m-none', 'Open period so far']] : [])]),
    columnChart(bars, 'Consumption', unit)) : null,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Billing periods')),
      table([
        ['Period', r => periodLabel(r.ts)], ['Billing date', r => fmtTime(r.ts)],
        ['kWh import', r => fmtReg(r, KWH), 'num'], ['kVAh import', r => fmtReg(r, KVAH), 'num'],
        ['MD kW', r => mdCell(r, MDW), 'num'], ['MD kVA', r => mdCell(r, MDVA), 'num'],
        ['Avg PF', r => fmtReg(r, PF), 'num'],
        ['Clock', r => r.time_src && r.time_src !== 'session' ? badge(r.time_src, TIME_SRC[r.time_src]?.[1] || '') : ''],
      ], hist.items, 'No closed billing period stored yet.')),
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'All values'), field('Period', pick)), detail));
}

// --- tab: daily
async function meterDaily(ctx) {
  const { serial } = ctx;
  const path = `/meters/${enc(serial)}/daily`;
  const d = await api('GET', path + qs({ limit: 62 }));
  const opRead = can('operator');
  const readBtn = opRead ? h('button', { type: 'button', class: 'primary', title: 'Read new daily snapshots',
    onclick: () => ctx.queueRead(readBtn, 'profile', { profiles: [DAILY_OBIS] }) }, icon('play', 'sm'), 'Read daily now') : null;
  if (!d.items.length) {
    return h('div', {}, empty('No daily snapshots stored yet.', opRead ? 'A daily read fetches the stored days (about 45).' : ''),
      readBtn ? h('div', { class: 'actions' }, readBtn) : null);
  }
  const rows = d.items.slice().reverse();
  const keys = [...new Set(rows.flatMap(r => Object.keys(r.vals || {})))];
  const main = keys.includes('1.0.1.8.0.255') ? '1.0.1.8.0.255' : keys[0];
  const dl = deltas(rows, main);
  const unit = dl[0]?.unit || '';
  const byTs = new Map(dl.map(x => [x.row.ts, x]));
  const exp = csvBtn(b => downloadCsv(b, path, {}, `daily-${serial}.csv`));
  return h('div', {},
    h('div', { class: 'panel toolbar' }, h('span', { class: 'muted small' }, `${rows.length} daily snapshots (midnight, meter time)`),
      h('div', { class: 'toolbar-end' }, readBtn, exp)),
    dl.length ? h('section', { class: 'panel' }, h('div', { class: 'card-head' },
      h('div', {}, h('h2', {}, 'Consumption per day'), h('div', { class: 'muted small' },
        `${chanName(main)}: difference between two midnight snapshots`))),
    columnChart(dl.map(x => ({ label: x.prev.ts.slice(5, 10), full: `${x.prev.ts.slice(0, 10)} (to ${fmtTime(x.row.ts)})`, v: x.v })),
      'Consumption', unit)) : null,
    table([
      ['Snapshot', r => fmtTime(r.ts)],
      ...keys.map(k => [chanName(k), r => fmtReg(r, k), 'num']),
      ['Day before', r => byTs.has(r.ts) ? nf2.format(byTs.get(r.ts).v) + ' ' + unit : '', 'num'],
      ['Clock', r => r.time_src && r.time_src !== 'session' ? badge(r.time_src, TIME_SRC[r.time_src]?.[1] || '') : ''],
    ], d.items));
}

// --- meter event logs (IS 15959 0.0.99.98.x: the meter's own records)
const LOG_CATS = [['voltage', 'Voltage'], ['current', 'Current'], ['power', 'Power'], ['transaction', 'Transaction'],
  ['other', 'Other'], ['non_rollover', 'Non-roll-over'], ['control', 'Control']];
const catLabel = c => (LOG_CATS.find(x => x[0] === c) || [c, c || 'unknown'])[1];
const LOG_OBIS = LOG_CATS.map((c, i) => [`0.0.99.98.${i}.255`, catLabel(c[0]) + ' log']);
function logEvent(x) {
  return h('span', {}, x.name, x.action ? ' ' : null,
    x.action ? badge(x.action, x.action === 'occurred' ? (x.severity === 'info' || !x.severity ? 'info' : 'warn') : 'ok') : null);
}
function logValues(x) {
  const keys = Object.keys(x.vals || {});
  if (!keys.length) return '';
  return h('span', { class: 'small' }, keys.map(k => `${logChan(k)} ${fmtReg(x, k)}`).join(' · '));
}
// event log columns: IS 15959 phase quantities
function logChan(key) {
  const [a, , c, d] = obisParts(key);
  const ph = { 31: 'IR', 51: 'IY', 71: 'IB', 32: 'VR', 52: 'VY', 72: 'VB', 33: 'PF R', 53: 'PF Y', 73: 'PF B' };
  if (a === 1 && d === 7 && ph[c]) return ph[c];
  return chanName(key);
}
const LOG_COLUMNS = [
  ['Meter time', x => fmtTime(x.ts)], ['Event', logEvent, 'wrap'], ['Category', x => catLabel(x.category)],
  ['Code', x => h('span', { class: 'mono' }, x.code), 'num'],
  ['Alarm', x => x.severity ? sevBadge(x.severity) : ''],
  ['Values at the event', logValues, 'wrap'],
];
function openList(items, withMeter) {
  if (!items.length) return empty('No open condition.', 'Every logged condition has its restoration logged too.', 'check');
  return table([
    ...(withMeter ? [['Meter', x => h('a', { href: '#/meters/' + enc(x.serial) + '/log', class: 'mono' }, x.serial)]] : []),
    ['Condition', x => x.name], ['Since (meter time)', x => fmtTime(x.ts)],
    ['Alarm', x => x.severity ? sevBadge(x.severity) : ''], ['Category', x => catLabel(x.category)],
  ], items);
}

async function meterLog(ctx) {
  const { serial } = ctx;
  const path = `/meters/${enc(serial)}/logs`;
  const monthAgo = new Date(Date.now() - 30 * 86400000).toISOString();
  const [st, out] = await Promise.all([api('GET', path + '/open'), api('GET', path + '/outages' + qs({ from: monthAgo }))]);
  const opRead = can('operator');
  const readBtn = opRead ? h('button', { type: 'button', class: 'primary', title: 'Read the meter\'s event logs now',
    onclick: () => ctx.queueRead(readBtn, 'events') }, icon('play', 'sm'), 'Read event logs now') : null;
  if (!st.events) {
    return h('div', {}, empty('No meter events stored yet.', opRead
      ? 'An event logs read fetches every log of the meter\'s model (the events-6h schedule does it every 6 hours).'
      : 'Meter events appear after an event logs read.'), readBtn ? h('div', { class: 'actions' }, readBtn) : null);
  }
  const cat = select([['', 'All categories'], ...LOG_CATS], '');
  const lg = select([['', 'All logs'], ...LOG_OBIS], '');
  const listWrap = h('div');
  const params = () => ({ category: cat.value, log: lg.value });
  const refresh = () => listWrap.replaceChildren(pagedList(path, params(), LOG_COLUMNS, 'No meter events match.'));
  [cat, lg].forEach(el => el.addEventListener('change', refresh));
  refresh();
  const exp = csvBtn(b => downloadCsv(b, path, params(), `meter-log-${serial}.csv`));
  const outRows = out.items.slice(0, 10);
  return h('div', {},
    h('div', { class: 'panel toolbar' }, h('span', { class: 'muted small' },
      `${fmtNum(st.events)} meter events stored · newest ${fmtTime(st.last_at)} (meter time) · last read ${fmtTime(st.read_at)}`),
    h('div', { class: 'toolbar-end' }, readBtn, exp)),
    h('div', { class: 'grid-2' },
      panel('Open conditions', openList(st.open, false)),
      panel('Power outages, last 30 days',
        h('div', { class: 'muted small' }, `${out.count} outage${out.count === 1 ? '' : 's'} · ${nf2.format(out.minutes / 60)} h without supply` +
          (out.items.some(o => o.ongoing) ? ' · the last one has no restoration logged yet' : '')),
        outRows.length ? table([
          ['Failure (meter time)', o => fmtTime(o.start)], ['Restored', o => o.end ? fmtTime(o.end) : badge('not yet', 'warn')],
          ['Duration', o => o.minutes === null ? '' : o.minutes < 60 ? nf2.format(o.minutes) + ' min' : nf2.format(o.minutes / 60) + ' h', 'num'],
        ], outRows) : empty('No power failure logged in 30 days.', '', 'check'))),
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Events'), h('div', { class: 'toolbar-end' },
      field('Category', cat), field('Log', lg))), listWrap),
    h('p', { class: 'muted small' }, 'Times are the meter\'s clock. Event names follow IS 15959; codes the HES does not know show as "code N".'));
}

async function viewMeterLog() {
  const groups = await api('GET', '/groups?limit=1000');
  let range = routeQuery.get('range') || '7d';
  const rq = k => routeQuery.get(k) || '';
  const cat = select([['', 'All categories'], ...LOG_CATS], rq('category'));
  const sev = select([['', 'Any'], ['error', 'error'], ['warning', 'warning'], ['info', 'info']], rq('severity'));
  const group = select([['', 'All groups'], ...groups.items.map(g => g.name)], rq('group'));
  const serial = h('input', { type: 'search', placeholder: 'Exact serial', value: rq('serial') });
  const code = h('input', { type: 'number', min: 0, placeholder: 'Any', value: rq('code'), class: 'narrow' });
  const summary = h('div', {}, skeleton());
  const list = h('div');
  const params = () => ({ category: cat.value, severity: sev.value, group: group.value, serial: serial.value.trim(),
    code: code.value, from: isoAgo(rangeMs(range)) });
  async function loadSummary() {
    const d = await api('GET', '/stats/logs' + qs({ from: isoAgo(rangeMs(range)), group: group.value }));
    const href = extra => '#/meter-log' + qs({ range, group: group.value, ...extra });
    summary.replaceChildren(h('div', { class: 'dash-grid' },
      h('section', { class: 'panel span-4' }, h('h2', {}, 'By category'),
        hbars(d.by_category.map(c => [catLabel(c.category), c.events, null, href({ category: c.category })]),
          'No meter events in this range.')),
      h('section', { class: 'panel span-4' }, h('h2', {}, 'Most frequent events'),
        hbars(d.by_code.slice(0, 8).map(c => [c.name + (c.action ? ' · ' + c.action : ''), c.events, null, href({ code: c.code })]),
          'No meter events in this range.', 'm-accent')),
      h('section', { class: 'panel span-4' }, h('h2', {}, 'Open now (meters)'),
        d.open.length ? table([['Condition', x => x.name], ['Alarm', x => x.severity ? sevBadge(x.severity) : ''],
          ['Meters', x => h('a', { href: href({ code: x.code }) }, fmtNum(x.meters)), 'num']], d.open)
          : empty('No open condition.', '', 'check'))));
  }
  function refresh() {
    history.replaceState(null, '', '#/meter-log' + qs({ ...params(), from: '', range: range === '7d' ? '' : range }));
    list.replaceChildren(pagedList('/logs', params(), [
      LOG_COLUMNS[0], ['Meter', x => h('a', { href: '#/meters/' + enc(x.serial) + '/log', class: 'mono' }, x.serial)],
      ...LOG_COLUMNS.slice(1)], 'No meter events match.'));
    loadSummary().catch(e => summary.replaceChildren(errorState(e.message, refresh)));
  }
  [cat, sev, group, serial, code].forEach(el => el.addEventListener('change', refresh));
  refresh();
  live(loadSummary);
  return h('div', {},
    pageHead('Meter event log', { sub: 'What the meters recorded themselves (IS 15959 event logs): voltage and current conditions, ' +
      'power failures, tamper, configuration changes. Read every 6 hours; times are the meters\' clocks.',
    actions: [rangeSeg(range, k => { range = k; refresh(); }), csvBtn(b => downloadCsv(b, '/logs', params(), 'meter-log.csv'))] }),
    summary,
    h('div', { class: 'panel toolbar' }, field('Category', cat), field('Alarm', sev), field('Code', code), field('Group', group),
      field('Meter', serial)),
    list);
}

// --- fleet pages: one row per meter for a month (billing) or a day (daily)
function fleetPage({ title, sub, path, obis, keyParam, keyInput, columns, file }) {
  return async function () {
    const [groups, models] = await Promise.all([api('GET', '/groups?limit=10000'), api('GET', '/models?limit=10000')]);
    const rq = k => routeQuery.get(k) || '';
    if (rq(keyParam)) keyInput.value = rq(keyParam);
    const group = select([['', 'All groups'], ...groups.items.map(g => g.name)], rq('group'));
    const model = select([['', 'All models'], ...models.items.map(x => x.model)], rq('model'));
    const status = select([['', 'All meters'], ['false', 'With data'], ['true', 'Missing']], rq('missing'));
    const params = () => ({ [keyParam]: keyInput.value, group: group.value, model: model.value, missing: status.value });
    const listWrap = h('div');
    const box = msgBox();
    function refresh() {
      history.replaceState(null, '', location.hash.split('?')[0] + qs(params()));
      listWrap.replaceChildren(keyInput.value ? pagedList(path, params(), columns, 'No meters match these filters.')
        : empty('Pick a ' + keyParam + '.'));
    }
    [keyInput, group, model, status].forEach(el => el.addEventListener('change', refresh));
    let readMissing = null;
    if (can('operator')) {
      readMissing = h('button', { type: 'button', title: 'Queue a read of this profile for every meter without data (at most 500)',
        onclick: () => run(readMissing, box, async () => {
          const miss = await api('GET', path + qs({ ...params(), missing: 'true', limit: 500 }));
          const serials = miss.items.map(x => x.serial);
          if (!serials.length) { toast('No meter is missing data.', 'info'); return; }
          if (!await ask(`Read ${serials.length} meter${serials.length === 1 ? '' : 's'}?`,
            `Queues a read of ${obis} for each meter without data${miss.next ? ' (the first 500)' : ''}.`, { ok: 'Queue reads' })) return;
          const r = await api('POST', '/jobs/bulk', { serials, kind: 'profile', profiles: [obis] });
          await checkService();
          toast(`${r.queued.length} read${r.queued.length === 1 ? '' : 's'} queued` +
            (r.running.length ? `, ${r.running.length} already running` : '') + '.' +
            (serviceOk ? '' : ' The HES service is not running: the reads wait until it runs.'), r.queued.length ? 'ok' : 'info');
        }) }, icon('play', 'sm'), 'Read missing meters');
    }
    const exp = csvBtn(b => downloadCsv(b, path, params(), `${file}-${keyInput.value}.csv`));
    refresh();
    return h('div', {},
      pageHead(title, { sub, actions: [readMissing, exp] }),
      h('div', { class: 'panel toolbar' }, field(keyParam === 'month' ? 'Billing month' : 'Day', keyInput),
        field('Group', group), field('Model', model), field('Data', status)),
      box, listWrap);
  };
}
const fleetCols = (extra) => [
  ['Meter', x => h('a', { href: '#/meters/' + enc(x.serial) + '/' + extra.tab, class: 'mono' }, x.serial)],
  ['Model', x => x.model], ['Location', x => x.location || ''],
  [extra.when, x => x.missing ? badge('missing', 'warn') : fmtTime(x.ts)],
  ...extra.cols,
  ['Clock', x => x.time_src && x.time_src !== 'session' ? badge(x.time_src, TIME_SRC[x.time_src]?.[1] || '') : ''],
];
function thisMonth() { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`; }
function today() { const d = new Date(); return `${thisMonth()}-${String(d.getDate()).padStart(2, '0')}`; }
function viewBilling() {
  return fleetPage({
    title: 'Billing data', path: '/billing', obis: BILLING_OBIS, keyParam: 'month', file: 'billing',
    sub: 'Each meter\'s billing row of the month: the period closed on that month\'s billing date (meter time).',
    keyInput: h('input', { type: 'month', value: thisMonth(), required: true }),
    columns: fleetCols({ tab: 'billing', when: 'Billing date', cols: [
      ['Period', x => x.missing ? '' : periodLabel(x.ts)],
      ['kWh import', x => fmtReg(x, '1.0.1.8.0.255'), 'num'], ['kVAh import', x => fmtReg(x, '1.0.9.8.0.255'), 'num'],
      ['MD kW', x => fmtReg(x, '1.0.1.6.0.255'), 'num'], ['MD kVA', x => fmtReg(x, '1.0.9.6.0.255'), 'num'],
      ['Avg PF', x => fmtReg(x, '1.0.13.0.0.255'), 'num']] }),
  })();
}
function viewDaily() {
  return fleetPage({
    title: 'Daily load profile', path: '/daily', obis: DAILY_OBIS, keyParam: 'date', file: 'daily',
    sub: 'Each meter\'s daily snapshot (midnight, meter time) of the day.',
    keyInput: h('input', { type: 'date', value: today(), required: true }),
    columns: fleetCols({ tab: 'daily', when: 'Snapshot', cols: [
      ['kWh import', x => fmtReg(x, '1.0.1.8.0.255'), 'num'], ['kVAh import', x => fmtReg(x, '1.0.9.8.0.255'), 'num']] }),
  })();
}

// --- tab: events
function meterEvents(ctx) {
  const sev = select([['', 'Any severity'], ['error', 'error'], ['warning', 'warning'], ['info', 'info']], '');
  const status = select(EVENT_STATUS, 'all');
  const kind = h('input', { placeholder: 'e.g. link_error' });
  const from = h('input', { type: 'datetime-local' }), to = h('input', { type: 'datetime-local' });
  const list = h('div');
  const params = () => ({ serial: ctx.serial, severity: sev.value, status: status.value === 'all' ? '' : status.value,
    kind: kind.value.trim(), from: from.value, to: to.value });
  const refresh = () => list.replaceChildren(eventTable(params, EVENT_COLUMNS).node);
  [sev, status, kind, from, to].forEach(el => el.addEventListener('change', refresh));
  refresh();
  return h('div', {}, h('div', { class: 'panel toolbar' }, field('Severity', sev), field('Status', status), field('Kind', kind),
    field('From', from), field('To', to),
    h('div', { class: 'toolbar-end' }, csvBtn(b => downloadCsv(b, '/events', params(), `events-${ctx.serial}.csv`)))), list);
}

// --- tab: DLMS settings
async function meterSettings(ctx) {
  const { serial, m } = ctx;
  const [models, devices] = await Promise.all([api('GET', '/models?limit=1000'), boardIds()]);
  const form = meterForm(m, models.items.map(x => x.model), devices, false);
  const box = msgBox();
  const save = h('button', { type: 'submit', class: 'primary' }, 'Save changes');
  const settings = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(save, box, async () => {
      const v = form.values();
      const body = {};
      for (const k of ['model', 'client_sap', 'server_addr', 'auth', 'location', 'enabled'])
        if (v[k] !== m[k]) body[k] = v[k];
      if ((v.device_id || null) !== (m.device_id || null)) body.device_id = v.device_id;
      if (v.password) body.password = v.password;
      if (!Object.keys(body).length) { box.show('Nothing changed.', 'info'); return; }
      if (body.enabled === false && !await ask(`Disable meter ${serial}?`, 'The schedules stop reading it.',
        { ok: 'Disable', danger: true })) return;
      await api('PATCH', '/meters/' + enc(serial), body);
      toast(`Meter ${serial} saved.`, 'ok');
      route();
    });
  } }, h('h2', {}, 'DLMS and installation settings'), form.node,
    can('operator') ? h('div', { class: 'actions' }, save) : null, box);
  let cache = null;
  if (can('operator')) {
    const cbox = msgBox();
    const forget = h('button', { type: 'button', onclick: async () => {
      if (!await ask('Forget cached layout?', `Drop the cached profile columns and scalers of ${serial}? The next read fetches them again (slower).`,
        { ok: 'Forget layout' })) return;
      run(forget, cbox, async () => {
        const r = await api('POST', `/meters/${enc(serial)}/forget-layout`);
        cbox.show(`Dropped ${r.profile_column_lists} profile column list(s) and ${r.scalers} scaler(s).`, 'info');
      });
    } }, 'Forget cached layout');
    cache = panel('Cached meter layout', h('p', { class: 'muted small' },
      'The HES keeps the profile columns and scalers it read from this meter. Forget them after a firmware change or wrong scaled values.'),
    forget, cbox);
  }
  return h('div', {}, settings, cache);
}

// --- tab: communication (frame traces, operator)
async function meterComms(ctx) {
  const { serial, m } = ctx;
  const abox = msgBox();
  const hours = h('input', { type: 'number', min: 0.1, max: 72, step: 0.5, value: 2 });
  const traceOn = h('button', { type: 'button', onclick: () => run(traceOn, abox, async () => {
    const r = await api('POST', `/meters/${enc(serial)}/trace`, { hours: Number(hours.value) });
    toast(`Trace on until ${fmtTime(r.trace_until)}.`, 'ok');
    route();
  }) }, 'Trace on');
  const traceOff = h('button', { type: 'button', onclick: () => run(traceOff, abox, async () => {
    await api('POST', `/meters/${enc(serial)}/trace`, { off: true });
    toast('Trace off.', 'ok');
    route();
  }) }, 'Trace off');
  const ctl = panel('Frame trace', h('p', { class: 'muted small' },
    'While the trace is on, the HES stores every DLMS frame it sends to and gets from this meter. State: ',
    m.trace_until ? badge('on until ' + fmtTime(m.trace_until), 'info') : badge('off', 'plain'), '.'),
  h('div', { class: 'row' }, field('Trace hours (max 72)', hours), traceOn, traceOff), abox);
  const visits = await api('GET', `/meters/${enc(serial)}/traces?limit=50`);
  const frames = h('div');
  let picked = null;
  function openVisit(v) {
    picked = v.visit_id;
    visitList.replaceChildren(visitTable());
    frames.replaceChildren(framesView(serial, v.visit_id, `Frames of session ${fmtTime(v.start)} (${v.frames})`));
  }
  const visitTable = () => table([
    ['Session start', v => h('button', { type: 'button', class: 'link' + (v.visit_id === picked ? ' strong' : ''), onclick: () => openVisit(v) }, fmtTime(v.start))],
    ['Seconds', v => v.seconds, 'num'], ['Frames', v => v.frames, 'num'], ['Sent', v => v.tx, 'num'], ['Received', v => v.rx, 'num'],
    ['Jobs', v => v.jobs, 'num'],
  ], visits.items, 'No traced sessions. Turn the trace on, then read the meter.');
  const visitList = h('div', {}, visitTable());
  if (visits.items.length) openVisit(visits.items[0]);
  return h('div', {}, ctl, h('div', { class: 'section-title' }, 'Traced sessions (newest first)'), visitList, frames);
}

// --- tab: jobs
function meterJobs(ctx) {
  const status = select([['', 'Any status'], 'queued', 'running', 'done', 'failed', 'cancelled'], '');
  const kind = select([['', 'Any kind'], ...READ_KIND_OPTIONS], '');
  const list = h('div');
  const params = () => ({ serial: ctx.serial, status: status.value, kind: kind.value });
  const refresh = () => list.replaceChildren(pagedList('/jobs', params(), JOB_COLUMNS, 'No jobs match.'));
  [status, kind].forEach(el => el.addEventListener('change', refresh));
  refresh();
  // live: reload the first page only while nothing past it is shown
  ctx.live(async () => { if (list.firstChild && !list.firstChild.morePages()) refresh(); });
  return h('div', {}, h('div', { class: 'panel toolbar' }, field('Status', status), field('Kind', kind),
    h('div', { class: 'toolbar-end' }, csvBtn(b => downloadCsv(b, '/jobs', params(), `jobs-${ctx.serial}.csv`)))), list);
}

// --- tab: activity (audit entries for this meter, admin)
function meterActivity(ctx) {
  return h('div', {}, h('p', { class: 'muted small' }, 'Changes, reads and refused attempts on this meter from the API and the CLI.'),
    pagedList('/audit', { target: ctx.serial }, [
      ['Time', a => fmtTime(a.ts)], ['Who', a => a.actor], ['Action', a => h('span', { class: 'mono' }, a.action)],
      ['Result', a => a.ok ? badge('done', 'ok') : badge('refused', 'bad')],
      ['Details', a => a.details ? h('span', { class: 'mono small' }, JSON.stringify(a.details)) : '', 'details'],
      ['Via', a => a.source],
    ], 'No entries for this meter.'));
}

const METER_TAB_VIEWS = {
  overview: meterOverview, instant: meterInstant, profile: meterProfile, billing: meterBilling, daily: meterDaily,
  log: meterLog, events: meterEvents,
  settings: meterSettings, comms: meterComms, jobs: meterJobs, activity: meterActivity,
};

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

// ---- on-demand / bulk reading
async function viewReads() {
  if (!can('operator')) return empty('On-demand reads need the operator role.', '', 'lock');
  const groups = await api('GET', '/groups?limit=1000');
  let mode = routeQuery.get('mode') === 'list' ? 'list' : 'group';
  const group = select([['', 'Choose a group…'], ...groups.items.map(g => [g.name, `${g.name} (${plural(g.meters, 'meter')})`])], routeQuery.get('group') || '');
  const serials = h('textarea', { rows: 4, placeholder: 'Serials, separated by spaces, commas or new lines (at most 500)' });
  const count = h('span', { class: 'muted small' });
  serials.addEventListener('input', () => { const n = parseSerials(serials.value).length; count.textContent = n ? plural(n, 'meter') : ''; });
  const kind = select(READ_KIND_OPTIONS, 'instant');
  const groupRow = field('Group', group), listRow = h('div', { class: 'field' }, 'Meters', serials, count);
  const modeSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Read what' });
  const drawMode = () => {
    modeSeg.replaceChildren(...[['group', 'A group'], ['list', 'A list of meters']].map(([k, l]) =>
      h('button', { type: 'button', 'aria-pressed': k === mode ? 'true' : 'false', onclick: () => { mode = k; drawMode(); } }, l)));
    groupRow.hidden = mode !== 'group';
    listRow.hidden = mode !== 'list';
  };
  drawMode();
  const box = msgBox();
  const go_ = h('button', { type: 'submit', class: 'primary' }, icon('play', 'sm'), 'Read now');
  const form = h('form', { class: 'panel', onsubmit: async e => {
    e.preventDefault();
    box.clear();
    const body = { kind: kind.value };
    let what;
    if (mode === 'group') {
      if (!group.value) { box.show('Choose a group.'); return; }
      body.group = group.value;
      const g = groups.items.find(x => x.name === group.value);
      what = `all ${plural(g ? g.meters : 0, 'meter')} of group ${group.value}`;
    } else {
      body.serials = parseSerials(serials.value);
      if (!body.serials.length) { box.show('Give at least one serial.'); return; }
      what = plural(body.serials.length, 'meter');
    }
    if (!await ask(`Read ${what}?`, `Queues one ${readKindLabel(kind.value)} read for each meter` +
      (kind.value === 'profile' ? ' (from the last stored row to now)' : '') + '. Meters with this read already running are skipped.',
    { ok: 'Queue reads' })) return;
    run(go_, box, async () => {
      const r = await api('POST', '/jobs/bulk', body);
      await checkService();
      resultToast(r);
      if (r.unknown.length) box.show('Unknown serials: ' + r.unknown.slice(0, 50).join(', ') + (r.unknown.length > 50 ? ' …' : ''));
      if (r.batch_id) go('#/reads/' + r.batch_id);
    });
  } }, h('h2', {}, 'New read'), h('div', { class: 'row' }, modeSeg),
  h('div', { class: 'row' }, groupRow, listRow, field('Read', kind)), h('div', { class: 'actions' }, go_), box);

  const recentWrap = h('div', {}, skeleton());
  async function loadRecent() {
    const b = await api('GET', '/jobs/batches?source=api&limit=20');
    recentWrap.replaceChildren(table([
      ['Started', x => h('a', { href: '#/reads/' + x.batch_id }, fmtTime(x.created_at))], ['By', x => x.requested_by || ''],
      ['Read', x => x.kinds.join(', ')], ['Jobs', x => x.jobs, 'num'], ['Progress', x => miniBar(x)],
      ['Done', x => x.done, 'num'], ['Failed', x => x.failed, 'num'], ['Open', x => x.queued + x.running, 'num'],
      ['Cancelled', x => x.cancelled, 'num'],
    ], b.items, 'No bulk reads yet.'));
  }
  loadRecent().catch(e => recentWrap.replaceChildren(errorState(e.message, loadRecent)));
  live(loadRecent);
  return h('div', {},
    pageHead('On-demand and bulk reading', { sub: 'Read a group or a list of meters now. Each request is one batch you can follow and cancel.' }),
    form, h('div', { class: 'section-title' }, 'Recent bulk reads and retries'), recentWrap,
    h('p', { class: 'muted small' }, 'Single meters: "Read now" on the meter page. Batches whose jobs were all pruned are no longer listed.'));
}

const QUEUE_JOB_COLUMNS = [
  ['Job', x => x.job_id, 'num'], ['Meter', x => h('a', { href: '#/meters/' + enc(x.serial), class: 'mono' }, x.serial)],
  ['Kind', x => x.kind], ['Status', x => jobBadge(x.status)], ['Tries', x => `${x.attempts}/${x.max_attempts}`, 'num'],
  ['Created', x => fmtTime(x.created_at)], ['Due', x => x.status === 'queued' ? fmtTime(x.due_at) : ''],
  ['Started', x => fmtTime(x.started_at)], ['Finished', x => fmtTime(x.finished_at)],
  ['Took s', x => x.started_at && x.finished_at ? ((Date.parse(x.finished_at) - Date.parse(x.started_at)) / 1000).toFixed(1) : '', 'num'],
  ['By', x => h('span', {}, jobBy(x), x.batch_id && x.source === 'api' ? [' · ', batchLink(x.batch_id, 'batch')] : null)],
  ['Error', x => x.error || '', 'wrap'],
];

// A job list with checkboxes (operator): cancel queued, retry failed / cancelled
function jobTable(params, { emptyText = 'No jobs match.', onChange = null } = {}) {
  const op = can('operator');
  const selected = new Map();            // job_id -> status
  let rows = [], list = null;
  const allBox = h('input', { type: 'checkbox', 'aria-label': 'Select all loaded jobs', onchange: () => {
    rows.forEach(j => allBox.checked ? selected.set(j.job_id, j.status) : selected.delete(j.job_id));
    list.redraw(); bar();
  } });
  const nSel = h('strong');
  const cancelBtn = h('button', { type: 'button', class: 'danger', onclick: async () => {
    const ids = [...selected].filter(([, st]) => st === 'queued').map(([id]) => id);
    if (!await ask(`Cancel ${plural(ids.length, 'queued job')}?`, 'Running and finished jobs are not touched.', { ok: 'Cancel jobs', danger: true })) return;
    run(cancelBtn, null, async () => {
      const r = await api('POST', '/jobs/cancel', { job_ids: ids });
      toast(`${plural(r.cancelled.length, 'job')} cancelled` + (r.not_queued.length ? `, ${r.not_queued.length} had already started or finished` : '') + '.', 'ok');
      done();
    });
  } }, 'Cancel queued');
  const retryBtn = h('button', { type: 'button', class: 'primary', onclick: async () => {
    const ids = [...selected].filter(([, st]) => st === 'failed' || st === 'cancelled').map(([id]) => id);
    if (!await ask(`Retry ${plural(ids.length, 'job')}?`, 'Each is queued again with the same meter, kind and parameters, as one new batch.', { ok: 'Retry' })) return;
    run(retryBtn, null, async () => {
      const r = await api('POST', '/jobs/retry', { job_ids: ids });
      await checkService();
      resultToast(r, 'queued again');
      done();
    });
  } }, icon('refresh', 'sm'), 'Retry');
  const selBar = h('div', { class: 'bulk-bar', hidden: true }, h('span', {}, nSel, ' selected'), cancelBtn, retryBtn,
    h('button', { type: 'button', class: 'link', onclick: () => { selected.clear(); list.redraw(); bar(); } }, 'Clear selection'));
  function bar() {
    const ids = [...selected.values()];
    nSel.textContent = String(selected.size);
    selBar.hidden = !selected.size;
    const q = ids.filter(s => s === 'queued').length, r = ids.filter(s => s === 'failed' || s === 'cancelled').length;
    cancelBtn.hidden = !q; retryBtn.hidden = !r;
    cancelBtn.replaceChildren(`Cancel ${q} queued`);
    retryBtn.replaceChildren(icon('refresh', 'sm'), `Retry ${r}`);
    allBox.checked = rows.length > 0 && rows.every(j => selected.has(j.job_id));
    allBox.indeterminate = !allBox.checked && rows.some(j => selected.has(j.job_id));
  }
  const cols = [op ? [allBox, j => h('input', { type: 'checkbox', checked: selected.has(j.job_id), 'aria-label': 'Select job ' + j.job_id,
    onchange: e => { if (e.target.checked) selected.set(j.job_id, j.status); else selected.delete(j.job_id); bar(); } }), 'sel'] : null,
  ...QUEUE_JOB_COLUMNS].filter(Boolean);
  const wrap = h('div');
  function load() {
    selected.clear(); rows = [];
    list = pagedList('/jobs', params(), cols, emptyText, { onRows: r => { rows = r; bar(); } });
    wrap.replaceChildren(list);
    bar();
  }
  function done() { load(); if (onChange) onChange(); }
  load();
  return {
    node: h('div', {}, op ? selBar : null, wrap),
    reload: load,
    // reload only when the user is not busy with the list
    quietReload() { if (!selected.size && list && !list.morePages()) load(); },
  };
}

// ---- one batch
async function viewBatch(id) {
  const head = h('div', {}, skeleton());
  let b = null;
  const actions = h('div', { class: 'actions' });
  const jt = jobTable(() => ({ batch: id }), { onChange: () => loadHead() });
  async function loadHead() {
    b = await api('GET', '/jobs/batches/' + enc(id));
    const open = b.queued + b.running;
    head.replaceChildren(h('dl', { class: 'kv' },
      h('dt', {}, 'Started'), h('dd', {}, fmtTime(b.created_at), ' by ', b.requested_by || b.source),
      h('dt', {}, 'Read'), h('dd', {}, b.kinds.join(', ')),
      h('dt', {}, 'Jobs'), h('dd', {}, fmtNum(b.jobs), open ? h('span', { class: 'muted' }, ` · ${fmtNum(open)} still open`) : h('span', { class: 'ok' }, ' · all finished')),
      h('dt', {}, 'Last finished'), h('dd', {}, fmtTime(b.last_finished_at) || h('span', { class: 'muted' }, '—'))),
    h('div', { class: 'batch-bar' }, batchBar(b)));
    actions.replaceChildren();
    if (can('operator') && b.queued) {
      const c = h('button', { type: 'button', class: 'danger', onclick: async () => {
        if (!await ask(`Cancel ${plural(b.queued, 'queued job')} of this batch?`, 'Running jobs finish; finished ones are not touched.', { ok: 'Cancel queued', danger: true })) return;
        run(c, null, async () => {
          const r = await api('POST', '/jobs/cancel', { batch_id: id });
          toast(`${plural(r.cancelled.length, 'job')} cancelled.`, 'ok');
          await loadHead(); jt.reload();
        });
      } }, 'Cancel what is still queued');
      actions.append(c);
    }
    if (can('operator') && b.failed) {
      const r_ = h('button', { type: 'button', class: 'primary', onclick: async () => {
        if (!await ask(`Retry ${plural(b.failed, 'failed job')}?`, 'They are queued again as one new batch.', { ok: 'Retry failed' })) return;
        run(r_, null, async () => {
          const failed = await api('GET', '/jobs' + qs({ batch: id, status: 'failed', limit: 5000 }));
          const r = await api('POST', '/jobs/retry', { job_ids: failed.items.map(j => j.job_id) });
          await checkService();
          resultToast(r, 'queued again');
          if (r.batch_id) go('#/reads/' + r.batch_id);
        });
      } }, icon('refresh', 'sm'), 'Retry failed');
      actions.append(r_);
    }
    return open;
  }
  await loadHead();
  live(async () => {
    const wasOpen = b && b.queued + b.running;
    const open = await loadHead();
    if (wasOpen || open) jt.quietReload();
  });
  return h('div', {},
    pageHead('Batch ' + id.slice(0, 8), { sub: 'One bulk read or retry, followed live at the header\'s auto-refresh rate.',
      back: ['#/reads', 'On-demand and bulk reading'] }),
    h('section', { class: 'panel' }, head, actions), h('div', { class: 'section-title' }, 'Jobs'), jt.node);
}

// ---- command queue / failed readings
async function viewJobs(preset = {}) {
  const [groups, schedules] = await Promise.all([api('GET', '/groups?limit=1000'), api('GET', '/schedules?limit=1000')]);
  const rq = k => routeQuery.get(k) || preset[k] || '';
  const status = select([['', 'Any status'], 'queued', 'running', 'done', 'failed', 'cancelled'], rq('status'));
  const kind = select([['', 'Any kind'], ...READ_KIND_OPTIONS], rq('kind'));
  const source = select([['', 'Any source'], ['schedule', 'Schedule'], ['api', 'API / page'], ['cli', 'CLI']], rq('source'));
  const schedule = select([['', 'Any schedule'], ...schedules.items.map(s => s.name)], rq('schedule'));
  const group = select([['', 'Any group'], ...groups.items.map(g => g.name)], rq('group'));
  const serial = h('input', { type: 'search', placeholder: 'Exact serial', value: rq('serial') });
  const from = h('input', { type: 'datetime-local', value: rq('from') }), to = h('input', { type: 'datetime-local', value: rq('to') });
  const base = preset.status ? '#/failed' : '#/jobs';
  const params = () => ({ status: status.value, kind: kind.value, source: source.value, schedule: schedule.value,
    group: group.value, serial: serial.value.trim(), from: from.value, to: to.value });
  const counts = h('div', { class: 'status-counts' });
  async function loadCounts() {
    const { status: _s, ...p } = params();
    const c = await api('GET', '/jobs/counts' + qs(p));
    counts.replaceChildren(...['queued', 'running', 'done', 'failed', 'cancelled'].map(st =>
      h('button', { type: 'button', class: 'count-chip' + (status.value === st ? ' on' : ''), 'aria-pressed': status.value === st ? 'true' : 'false',
        onclick: () => { status.value = status.value === st ? '' : st; refresh(); } }, jobBadge(st), h('b', {}, fmtNum(c[st])))));
  }
  const jt = jobTable(params, { onChange: () => loadCounts() });
  function refresh() {
    history.replaceState(null, '', base + qs(params()));
    jt.reload();
    loadCounts().catch(() => {});
  }
  [status, kind, source, schedule, group, serial, from, to].forEach(el => el.addEventListener('change', refresh));
  loadCounts().catch(() => {});
  live(async () => { await loadCounts(); jt.quietReload(); });
  const exp = csvBtn(b => downloadCsv(b, '/jobs', params(), preset.status ? 'failed-jobs.csv' : 'jobs.csv'));
  return h('div', {},
    pageHead(preset.status === 'failed' ? 'Failed readings' : 'Command queue', {
      sub: preset.status === 'failed'
        ? 'Reads that failed after their attempts. Select them to retry.'
        : 'Every read job: queued, running and finished. Click a count to filter by status.',
      actions: [exp] }),
    h('div', { class: 'panel toolbar' }, field('Status', status), field('Kind', kind), field('Source', source),
      field('Schedule', schedule), field('Group', group), field('Meter', serial), field('Created from', from), field('Created to', to)),
    counts, jt.node,
    h('p', { class: 'muted small' }, 'Only queued jobs can be cancelled; the HES service drops finished jobs after a while, so old ones are no longer listed.'));
}

// ---- schedule statistics (on the schedules page)
function scheduleStats() {
  let range = '24h';
  const out = h('div', {}, skeleton());
  async function load() {
    const d = await api('GET', '/stats/schedules' + qs({ from: isoAgo(rangeMs(range)) }));
    out.replaceChildren(table([
      ['Schedule', s => h('a', { href: '#/schedules/' + enc(s.name) }, s.name)], ['Profile', s => s.kind],
      ['Status', s => s.enabled ? badge('Active', 'ok') : badge('Paused')],
      ['Jobs', s => s.jobs ? h('a', { href: '#/jobs' + qs({ schedule: s.name, from: '' }) }, fmtNum(s.jobs)) : '0', 'num'],
      ['Success', s => h('div', { class: 'rate-cell' }, h('span', { class: 'hbar-track' }, s.success_rate === null ? null
        : (f => { f.style.width = s.success_rate + '%'; return f; })(h('span', { class: 'hbar-fill' }))), fmtPct(s.success_rate))],
      ['Done', s => s.done, 'num'],
      ['Failed', s => s.failed ? h('a', { href: '#/failed' + qs({ schedule: s.name }) }, fmtNum(s.failed)) : '0', 'num'],
      ['Open', s => s.open, 'num'], ['Median s', s => s.median_s ?? '', 'num'],
      ['Last pass', s => s.last_run_at ? `${fmtTime(s.last_run_at)} (${plural(s.last_jobs ?? 0, 'job')})` : h('span', { class: 'muted' }, 'never')],
      ['Next slot', s => s.next_slot ? fmtTime(s.next_slot) : h('span', { class: 'muted' }, s.at ? '' : 'per meter, after its last read')],
    ], d.items, 'No schedules yet.'));
  }
  const reload = () => load().catch(e => out.replaceChildren(errorState(e.message, reload)));
  reload();
  live(load);
  return h('section', { class: 'panel' },
    h('div', { class: 'card-head' }, h('div', {}, h('h2', {}, 'Performance'),
      h('div', { class: 'muted small' }, 'Jobs each schedule created in the range. Success = done / (done + failed).')),
    rangeSeg(range, k => { range = k; reload(); })), out);
}

// ---- alarm centre (HES events)
async function viewEvents() {
  const groups = await api('GET', '/groups?limit=1000');
  let range = routeQuery.get('range') || '24h';
  const sev = select([['', 'Any severity'], ['error', 'error'], ['warning', 'warning'], ['info', 'info']], routeQuery.get('severity') || '');
  const kind = h('input', { type: 'search', list: 'event-kinds', placeholder: 'Any kind', value: routeQuery.get('kind') || '' });
  const kinds = h('datalist', { id: 'event-kinds' });
  const group = select([['', 'Any group'], ...groups.items.map(g => g.name)], routeQuery.get('group') || '');
  const serial = h('input', { type: 'search', placeholder: 'Exact serial', value: routeQuery.get('serial') || '' });
  const status = select(EVENT_STATUS, routeQuery.get('status') || 'open');
  const summary = h('div', {}, skeleton());
  const list = h('div');
  const op = can('operator');
  let asOf = null;           // server time when the list was loaded: "acknowledge all" stops there
  // Unacknowledged: open alarms of any age (the range applies to the summary only)
  const params = () => ({ severity: sev.value, kind: kind.value.trim(), group: group.value, serial: serial.value.trim(),
    status: status.value === 'all' ? '' : status.value, from: status.value === 'open' ? '' : isoAgo(rangeMs(range)) });
  const rangeNote = h('span', { class: 'muted small' });
  const ackAll = h('button', { type: 'button', hidden: true, onclick: async () => {
    const p = params();
    const what = [p.severity ? p.severity + 's' : 'errors and warnings', p.kind && `of kind ${p.kind}`, p.group && `of group ${p.group}`,
      p.serial && `of meter ${p.serial}`, p.from ? 'in the selected time range' : 'of any age'].filter(Boolean).join(' ');
    const note = await askNote(`Acknowledge ${ackAll.dataset.n} open events?`,
      `Every open ${what} up to ${fmtTime(asOf)} (when this list was loaded). Newer events stay open.`, 'Acknowledge all');
    if (note === null) return;
    run(ackAll, null, async () => {
      const r = await api('POST', '/events/ack', { severity: p.severity || null, kind: p.kind || null, group: p.group || null,
        serial: p.serial || null, from: p.from || null, to: asOf, note: note || null });
      toast(`${plural(r.acked, 'event')} acknowledged.`, 'ok');
      refresh();
    });
  } });
  function onRows(rows, more) {
    const n = rows.filter(e => e.open).length;
    ackAll.hidden = !op || !n || status.value === 'acked';
    ackAll.dataset.n = more ? `${fmtNum(n)}+` : fmtNum(n);
    ackAll.replaceChildren(icon('check', 'sm'), `Acknowledge all matching (${ackAll.dataset.n})`);
  }
  async function loadSummary() {
    const d = await api('GET', '/stats/events' + qs({ from: isoAgo(rangeMs(range)) }));
    kinds.replaceChildren(...d.by_kind.map(k => h('option', { value: k.kind })));
    const sevCard = (s, cls, ic) => h('button', { type: 'button', class: 'sev ' + cls + (sev.value === s ? ' on' : ''),
      'aria-pressed': sev.value === s ? 'true' : 'false', onclick: () => { sev.value = sev.value === s ? '' : s; refresh(); } },
    icon(ic, 'sm'), s, d.open_by_severity[s] ? h('span', { class: 'small' }, `${fmtNum(d.open_by_severity[s])} open`) : null,
    h('b', {}, fmtNum(d.by_severity[s])));
    summary.replaceChildren(h('div', { class: 'dash-grid' },
      h('section', { class: 'panel span-4' }, h('h2', {}, 'By severity'),
        h('div', { class: 'sev-col' }, sevCard('error', 'm-bad', 'failed'), sevCard('warning', 'm-warn', 'alert'), sevCard('info', 'm-none', 'bell'))),
      h('section', { class: 'panel span-4' }, h('h2', {}, 'By kind'),
        hbars(d.by_kind.slice(0, 8).map(k => [k.kind, k.events, [[null, 'Events', fmtNum(k.events)], [null, 'Meters', fmtNum(k.meters)],
          [null, 'Errors', fmtNum(k.errors)]], '#/events' + qs({ kind: k.kind, range })]), 'No events in this range.')),
      h('section', { class: 'panel span-4' }, h('h2', {}, 'Meters with most errors'),
        d.top_meters.length ? table([
          ['Meter', m => h('a', { href: '#/meters/' + enc(m.serial) + '/events', class: 'mono' }, m.serial)],
          ['Errors', m => m.errors, 'num'], ['Warnings', m => m.warnings, 'num'], ['Last', m => fmtTime(m.last_at)],
        ], d.top_meters) : empty('No errors or warnings in this range.', '', 'check'))));
    return d;
  }
  async function refresh() {
    history.replaceState(null, '', '#/events' + qs({ ...params(), from: '', status: status.value === 'open' ? '' : status.value,
      range: range === '24h' ? '' : range }));
    rangeNote.textContent = status.value === 'open' ? 'Open alarms of any age; the time range applies to the summary.' : '';
    ackAll.hidden = true;
    list.replaceChildren(skeleton());
    try {
      asOf = (await loadSummary()).to;
    } catch (e) {
      asOf = new Date().toISOString();
      if (e.status !== 401) summary.replaceChildren(errorState(e.message, refresh));
    }
    list.replaceChildren(eventTable(params, [
      ['Time', e => fmtTime(e.ts)], ['Meter', e => h('a', { href: '#/meters/' + enc(e.serial) + '/events', class: 'mono' }, e.serial)],
      ...EVENT_COLUMNS.slice(1)], { onRows, onChange: () => loadSummary().catch(() => {}) }).node);
  }
  [sev, kind, group, serial, status].forEach(el => el.addEventListener('change', refresh));
  refresh();
  live(loadSummary);
  return h('div', {},
    pageHead('Alarm centre', { sub: 'Events the HES service recorded: failed reads, link errors, clock drift and jumps, billing periods, link changes.',
      actions: [rangeSeg(range, k => { range = k; refresh(); }), csvBtn(b => downloadCsv(b, '/events', params(), 'events.csv'))] }),
    summary,
    h('div', { class: 'panel toolbar' }, field('Status', status), field('Severity', sev), field('Kind', kind), kinds, field('Group', group),
      field('Meter', serial), h('div', { class: 'toolbar-end' }, rangeNote, ackAll)),
    list,
    h('p', { class: 'muted small' }, 'Errors and warnings stay open until an operator acknowledges them (who, when and the note are kept). ',
      'A meter_alarm is a tamper or supply event newly read from the meter\'s own ',
      'event logs: all of them are in the ', h('a', { href: '#/meter-log' }, 'meter event log'), '.'));
}

// ---- DLMS frame decoding (HDLC, IEC 62056-46) for the trace viewer
const APDU = { 0x60: 'AARQ', 0x61: 'AARE', 0x62: 'RLRQ', 0x63: 'RLRE', 0xC0: 'GET.request', 0xC1: 'SET.request',
  0xC3: 'ACTION.request', 0xC4: 'GET.response', 0xC5: 'SET.response', 0xC7: 'ACTION.response', 0xC2: 'EventNotification',
  0x0F: 'DataNotification', 0xD8: 'ExceptionResponse', 0x0E: 'ConfirmedServiceError', 0xC8: 'glo-GET.request',
  0xCC: 'glo-GET.response', 0xDB: 'general-glo-ciphering', 0x21: 'glo-InitiateRequest', 0x28: 'glo-InitiateResponse' };
const APDU_SUB = { 0xC0: { 1: 'normal', 2: 'next block', 3: 'with list' }, 0xC4: { 1: 'normal', 2: 'data block', 3: 'with list' },
  0xC1: { 1: 'normal', 2: 'first block', 3: 'with list' }, 0xC3: { 1: 'normal', 2: 'next block', 3: 'with list' } };
const U_FRAMES = { 0x83: 'SNRM', 0x63: 'UA', 0x43: 'DISC', 0x0F: 'DM', 0x87: 'FRMR', 0x03: 'UI' };
function hdlcAddr(bytes) {
  const v = bytes.map(x => x >> 1);
  if (v.length === 1) return String(v[0]);
  if (v.length === 2) return `${v[0]}/${v[1]}`;
  if (v.length === 4) return `${(v[0] << 7) | v[1]}/${(v[2] << 7) | v[3]}`;
  return v.join('.');
}
function decodeFrame(hex) {
  const b = (String(hex || '').match(/[0-9a-f]{2}/gi) || []).map(x => parseInt(x, 16));
  if (!b.length) return { type: '', text: 'empty' };
  if (b[0] !== 0x7E || b.length < 9) return { type: '?', text: b[0] === 0x00 && b[1] === 0x01 ? 'wrapper (not HDLC)' : 'not a complete HDLC frame' };
  const fmt = (b[1] << 8) | b[2], len = fmt & 0x07FF, seg = !!(fmt & 0x0800);
  let i = 3;
  const addr = () => { const st = i; while (i < b.length - 1 && !(b[i] & 1)) i++; i++; return b.slice(st, i); };
  const dest = addr(), src = addr();
  const ctrl = b[i++];
  let type, text;
  if (!(ctrl & 1)) { type = 'I'; text = `I  N(S)=${(ctrl >> 1) & 7} N(R)=${(ctrl >> 5) & 7}`; }
  else if ((ctrl & 3) === 1) { type = { 1: 'RR', 5: 'RNR' }[ctrl & 0x0F] || 'S'; text = `${type}  N(R)=${(ctrl >> 5) & 7}`; }
  else { type = U_FRAMES[ctrl & 0xEF] || 'U'; text = type === 'U' ? `U 0x${ctrl.toString(16)}` : type; }
  const notes = [];
  if (ctrl & 0x10) notes.push('P/F');
  if (seg) notes.push('segmented');
  if (len !== b.length - 2) notes.push(`length ${len}, got ${b.length - 2}`);
  if (b[b.length - 1] !== 0x7E) notes.push('no closing flag');
  let apdu = null;
  const infoStart = i + 2;                    // after HCS
  if (b.length - 3 > infoStart) {
    let k = infoStart;
    if (b[k] === 0xE6 && (b[k + 1] === 0xE6 || b[k + 1] === 0xE7) && b[k + 2] === 0x00) k += 3;   // LLC
    if (type === 'I' && k < b.length - 3) {
      const tag = b[k], sub = APDU_SUB[tag] && APDU_SUB[tag][b[k + 1]];
      apdu = APDU[tag] ? APDU[tag] + (sub ? ` (${sub})` : '') : (k === infoStart ? 'continued segment' : `APDU 0x${tag.toString(16)}`);
    } else if (type === 'SNRM' || type === 'UA') apdu = 'link parameters';
  }
  return { type, text, apdu, notes, addr: `${hdlcAddr(dest)} ← ${hdlcAddr(src)}` };
}

// Frames of one traced session (decoded), with copy and CSV download
function framesView(serial, visit, title) {
  const copy = hex => {
    if (!navigator.clipboard) { toast('Copying needs HTTPS or localhost.', 'error'); return; }
    navigator.clipboard.writeText(hex).then(() => toast('Frame copied.', 'ok', 2000), () => toast('Could not copy.', 'error'));
  };
  const path = `/meters/${enc(serial)}/traces/${enc(visit)}`;
  return h('div', {},
    h('div', { class: 'panel-head frames-head' }, h('div', { class: 'section-title' }, title),
      csvBtn(b => downloadCsv(b, path, {}, `trace-${serial}-${visit.slice(0, 8)}.csv`))),
    pagedList(path, {}, [
      ['#', f => f.seq, 'num'], ['Time', f => String(f.ts).slice(11, 23)],
      ['+ms', f => f.ms_since_previous === null || f.ms_since_previous === undefined ? ''
        : h('span', { class: f.ms_since_previous >= 5000 ? 'gap long' : f.ms_since_previous >= 1000 ? 'gap' : '',
          title: f.ms_since_previous >= 5000 ? 'Long silence (radio paging, meter busy or a lost frame)' : null }, fmtNum(f.ms_since_previous)), 'num'],
      ['Dir', f => badge(f.dir === 'tx' ? 'HES → meter' : f.dir === 'rx' ? 'meter → HES' : f.dir, f.dir === 'tx' ? 'info plain' : 'plain')],
      ['Frame', f => { const d = decodeFrame(f.frame); return h('span', { class: 'frame-dec' },
        h('b', { class: 'mono' }, d.text), d.apdu ? h('span', {}, ' · ', d.apdu) : null,
        d.addr ? h('span', { class: 'muted small' }, '  ', d.addr) : null,
        d.notes && d.notes.length ? h('span', { class: 'muted small' }, '  [' + d.notes.join(', ') + ']') : null); }, 'wrap'],
      ['Bytes', f => f.bytes, 'num'], ['Job', f => f.job_id ?? '', 'num'],
      ['Hex', f => h('span', { class: 'hex' }, h('span', { class: 'mono small' }, f.frame),
        h('button', { type: 'button', class: 'icon-btn sm-btn', title: 'Copy hex', 'aria-label': 'Copy frame ' + f.seq,
          onclick: () => copy(f.frame) }, icon('copy', 'sm'))), 'details'],
    ], 'No frames.'),
    h('p', { class: 'muted small' }, 'Frame types are decoded in this page from the HDLC header (addresses: to ← from); the data inside a message is not decoded. Gaps of 1 s or more are marked, 5 s or more in red.'));
}

// ---- communication sessions (all meters)
async function viewSessions() {
  if (!can('operator')) return empty('Frame traces need the operator role.', '', 'lock');
  const serial = h('input', { type: 'search', placeholder: 'Exact serial', value: routeQuery.get('serial') || '' });
  let range = routeQuery.get('range') || '7d';
  const out = h('div', {}, skeleton());
  async function load() {
    history.replaceState(null, '', '#/sessions' + qs({ serial: serial.value.trim(), range: range === '7d' ? '' : range }));
    const d = await api('GET', '/traces' + qs({ serial: serial.value.trim(), from: isoAgo(rangeMs(range)), limit: 200 }));
    out.replaceChildren(table([
      ['Session start', v => h('a', { href: `#/sessions/${enc(v.serial)}/${v.visit_id}` }, fmtTime(v.start))],
      ['Meter', v => h('a', { href: '#/meters/' + enc(v.serial) + '/comms', class: 'mono' }, v.serial)],
      ['Seconds', v => v.seconds, 'num'], ['Frames', v => v.frames, 'num'], ['Sent', v => v.tx, 'num'],
      ['Received', v => v.rx, 'num'], ['Jobs', v => v.jobs, 'num'],
    ], d.items, 'No traced sessions in this range. Turn a meter\'s trace on (meter page → Communication), then read it.'));
  }
  const reload = () => load().catch(e => out.replaceChildren(errorState(e.message, reload)));
  serial.addEventListener('change', reload);
  reload();
  return h('div', {},
    pageHead('Communication sessions', { sub: 'DLMS sessions stored while a meter\'s frame trace was on, newest first (at most 200).',
      actions: [rangeSeg(range, k => { range = k; reload(); })] }),
    h('div', { class: 'panel toolbar' }, field('Meter', serial)), out);
}

async function viewSession(serial, visit) {
  if (!can('operator')) return empty('Frame traces need the operator role.', '', 'lock');
  const visits = await api('GET', '/traces' + qs({ serial, limit: 1000 }));
  const v = visits.items.find(x => x.visit_id === visit);
  return h('div', {},
    pageHead('Session ' + (v ? fmtTime(v.start) : visit.slice(0, 8)), { back: ['#/sessions', 'Communication sessions'],
      sub: v ? `Meter ${serial} · ${v.seconds} s · ${v.frames} frames (${v.tx} sent, ${v.rx} received)` : 'Meter ' + serial }),
    h('p', {}, h('a', { href: '#/meters/' + enc(serial) + '/comms' }, 'Meter ' + serial + ' → Communication')),
    framesView(serial, visit, 'Frames'));
}

// ------------------------------------------------------------------ groups
async function viewGroups() {
  const data = await api('GET', '/groups?limit=1000');
  const box = msgBox();
  const rows = table([
    ['Group', g => h('a', { href: '#/groups/' + enc(g.name) }, g.name)], ['Description', g => g.description, 'wrap'],
    ['Meters', g => g.meters, 'num'], ['Schedules', g => g.schedules, 'num'],
    ['', g => can('operator') ? h('button', { type: 'button', class: 'danger sm', onclick: async e => {
      const b = e.currentTarget;
      if (!await ask(`Delete group ${g.name}?`, `Its ${g.meters} meter(s) stay; only the membership goes.`,
        { ok: 'Delete group', danger: true })) return;
      run(b, box, async () => { await api('DELETE', '/groups/' + enc(g.name)); toast(`Group ${g.name} deleted.`, 'ok'); route(); });
    } }, 'Delete') : ''],
  ], data.items, 'No groups yet.');
  let create = null;
  if (can('operator')) {
    const name = h('input', { required: true, placeholder: 'e.g. feeder-12' });
    const desc = h('input', {});
    const cbox = msgBox();
    const btn = h('button', { type: 'submit', class: 'primary' }, 'Add group');
    create = h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(btn, cbox, async () => {
        await api('POST', '/groups', { name: name.value.trim(), description: desc.value });
        go('#/groups/' + enc(name.value.trim()));
      });
    } }, h('h2', {}, 'New group'), h('div', { class: 'row' }, field('Name', name), field('Description', desc), btn), cbox);
  }
  return h('div', {}, pageHead('Meter groups', { sub: 'Groups are targets for schedules and bulk reads.' }),
    create, rows, box);
}

async function viewGroup(name) {
  const [groups, members] = await Promise.all([api('GET', '/groups?limit=1000'),
    api('GET', `/groups/${enc(name)}/meters?limit=10000`)]);
  const g = groups.items.find(x => x.name === name);
  if (!g) return empty(`No group ${name}.`, '', 'alert');
  const box = msgBox();
  const remove = serials => run(null, box, async () => {
    await api('DELETE', `/groups/${enc(name)}/meters`, { serials });
    route();
  });
  const list = table([
    ['Serial', m => h('a', { href: '#/meters/' + enc(m.serial), class: 'mono' }, m.serial)], ['Model', m => m.model],
    ['Link', m => onlinePill(m.online)], ['Last read', m => statusBadge(m.read_status)], ['Location', m => m.location],
    ['', m => can('operator') ? h('button', { type: 'button', class: 'sm', onclick: () => remove([m.serial]) }, 'Remove') : ''],
  ], members.items, 'No meters in this group yet.');
  let addForm = null;
  if (can('operator')) {
    const all = await api('GET', '/meters?limit=10000');
    const inGroup = new Set(members.items.map(m => m.serial));
    const input = h('input', { list: 'serials', placeholder: 'serial(s), comma separated', required: true });
    const btn = h('button', { type: 'submit', class: 'primary' }, 'Add to group');
    addForm = h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(btn, box, async () => {
        const serials = input.value.split(/[\s,]+/).filter(Boolean);
        const r = await api('POST', `/groups/${enc(name)}/meters`, { serials });
        route();
        return r;
      });
    } }, h('h2', {}, 'Add meters'), h('div', { class: 'row' }, field('Meters', input), btn),
      datalist('serials', all.items.map(m => m.serial).filter(s => !inGroup.has(s))));
  }
  return h('div', {},
    pageHead('Group ' + name, { back: ['#/groups', 'Meter groups'],
      sub: `${g.description ? g.description + ' · ' : ''}${g.meters} meter(s), targeted by ${g.schedules} schedule(s)` }),
    addForm, list, box);
}

// ------------------------------------------------------------------ schedules
function scheduleTarget(s) {
  return s.group ? 'group ' + s.group : s.meter ? 'meter ' + s.meter : 'all meters';
}

async function viewSchedules() {
  const data = await api('GET', '/schedules?limit=1000');
  return h('div', {},
    pageHead('Scheduled polling', { sub: 'Recurring reads queued by the HES service.',
      actions: [can('operator') ? primaryBtn('Add schedule', () => go('#/schedules/new')) : null] }),
    table([
      ['Schedule', s => h('a', { href: '#/schedules/' + enc(s.name) }, s.name)], ['Profile', s => s.kind],
      ['Every', s => s.every], ['At', s => s.at || 'after last read'], ['Spread', s => s.at ? s.spread : ''],
      ['Target', s => scheduleTarget(s)], ['Priority', s => s.priority, 'num'],
      ['Status', s => s.enabled ? badge('Active', 'ok') : badge('Paused')],
      ['Last run', s => fmtTime(s.last_run_at)], ['Jobs queued', s => s.last_jobs ?? '', 'num'],
    ], data.items, 'No schedules yet.'),
    data.items.length ? scheduleStats() : null,
    h('p', { class: 'muted small' }, 'Without a fixed time, a meter is due "every" after its last job of the kind ',
      'finished. With one, slots run at that time, time + every, … in the meter time zone, each meter at its own ',
      'offset within "spread".'));
}

async function viewSchedule(name) {
  const isNew = name === null;
  const [list, groups, meters] = await Promise.all([api('GET', '/schedules?limit=1000'),
    api('GET', '/groups?limit=1000'), api('GET', '/meters?limit=10000')]);
  const s = isNew ? { kind: 'instant', every: '4h', at: null, spread: '0s', group: null, meter: null, priority: 0,
    enabled: true } : list.items.find(x => x.name === name);
  if (!s) return empty(`No schedule ${name}.`, '', 'alert');
  const ro = !can('operator');
  const f = {
    name: h('input', { value: isNew ? '' : name, disabled: !isNew, required: true }),
    kind: select([['instant', 'instant'], ['profile', 'profile'], ['events', 'events'], ['nameplate', 'nameplate'],
      ['tariff', 'tariff'], ['clock', 'clock']], s.kind),
    every: h('input', { value: s.every, required: true, placeholder: '15m, 4h, 1d' }),
    at: h('input', { type: 'time', value: s.at || '' }),
    spread: h('input', { value: s.at && s.spread !== '0s' ? s.spread : '', placeholder: 'e.g. 3h' }),
    priority: h('input', { type: 'number', value: s.priority }),
  };
  const targetKind = s.group ? 'group' : s.meter ? 'meter' : 'all';
  const target = select([['all', 'All meters'], ['group', 'A group'], ['meter', 'One meter']], targetKind);
  const group = select(groups.items.map(g => g.name), s.group || '');
  const meter = h('input', { list: 'sched-serials', value: s.meter || '', placeholder: 'serial' });
  const groupField = field('Group', group), meterField = field('Meter', meter);
  const showTarget = () => { groupField.hidden = target.value !== 'group'; meterField.hidden = target.value !== 'meter'; };
  target.addEventListener('change', showTarget);
  showTarget();
  const enabled = checkbox('Enabled', s.enabled);
  if (ro) [...Object.values(f), target, group, meter, enabled[1]].forEach(el => { el.disabled = true; });
  const box = msgBox();
  const save = h('button', { type: 'submit', class: 'primary' }, isNew ? 'Add schedule' : 'Save changes');
  const del = isNew || ro ? null : h('button', { type: 'button', class: 'danger', onclick: async () => {
    if (!await ask(`Delete schedule ${name}?`, 'Its past jobs keep their history.', { ok: 'Delete schedule', danger: true })) return;
    run(del, box, async () => { await api('DELETE', '/schedules/' + enc(name)); toast(`Schedule ${name} deleted.`, 'ok'); go('#/schedules'); });
  } }, 'Delete');
  const form = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(save, box, async () => {
      const v = { kind: f.kind.value, every: f.every.value.trim(), at: f.at.value || null,
        spread: f.spread.value.trim(), priority: Number(f.priority.value), enabled: enabled[1].checked };
      const tgt = target.value === 'group' ? { group: group.value }
        : target.value === 'meter' ? { meter: meter.value.trim() } : { all: true };
      if (target.value === 'group' && !tgt.group) throw new Error('Choose a group (add one under Meter groups first).');
      if (target.value === 'meter' && !tgt.meter) throw new Error('Enter the meter serial.');
      if (isNew) {
        const body = { name: f.name.value.trim(), kind: v.kind, every: v.every, priority: v.priority,
          enabled: v.enabled };
        if (v.at) body.at = v.at;
        if (v.spread) body.spread = v.spread;
        if (!tgt.all) Object.assign(body, tgt);
        const r = await api('POST', '/schedules', body);
        toast(`Schedule ${r.name} added.`, 'ok');
        go('#/schedules/' + enc(r.name));
        return;
      }
      const body = {};
      for (const k of ['kind', 'every', 'priority', 'enabled']) if (v[k] !== s[k]) body[k] = v[k];
      if ((v.at || null) !== (s.at || null)) body.at = v.at;
      const oldSpread = s.at && s.spread !== '0s' ? s.spread : '';
      if (v.spread !== oldSpread && v.spread) body.spread = v.spread;
      if (target.value !== targetKind || (tgt.group && tgt.group !== s.group) || (tgt.meter && tgt.meter !== s.meter))
        Object.assign(body, tgt);
      if (!Object.keys(body).length) { box.show('Nothing changed.', 'info'); return; }
      await api('PATCH', '/schedules/' + enc(name), body);
      toast(`Schedule ${name} saved.`, 'ok');
      route();
    });
  } },
    h('div', { class: 'form-grid' }, field('Name', f.name), field('Reading profile', f.kind), field('Every', f.every),
      field('At (empty: every after the last read)', f.at), field('Spread (with a fixed time)', f.spread),
      field('Priority', f.priority), field('Target', target), groupField, meterField),
    h('div', { class: 'actions' }, enabled[0]),
    ro ? null : h('div', { class: 'actions' }, save, del, h('a', { href: '#/schedules' }, 'Cancel')), box,
    datalist('sched-serials', meters.items.map(m => m.serial)));
  return h('div', {},
    pageHead(isNew ? 'Add schedule' : 'Schedule ' + name, { back: ['#/schedules', 'Scheduled polling'],
      sub: isNew ? null : `Last run ${fmtTime(s.last_run_at) || 'never'}` +
        (s.last_jobs !== null ? `, ${s.last_jobs} job(s) queued` : '') }),
    form);
}

// ------------------------------------------------------------------ models
async function viewModels() {
  const data = await api('GET', '/models?limit=1000');
  const parts = [pageHead('Meter models', { sub: 'Manufacturer models and the OBIS objects the HES reads from each.' }),
    table([
      ['Model', m => h('a', { href: '#/models/' + enc(m.model) }, m.model)], ['Manufacturer', m => m.manufacturer],
      ['Objects read', m => `${m.enabled_objects} of ${m.objects}`, 'num'], ['Meters', m => m.meters, 'num'],
      ['Instant values via', m => m.instant_profile ? h('span', { class: 'mono' }, m.instant_profile) : 'registers'],
      ['Description', m => m.description, 'wrap'],
    ], data.items, 'No models yet.')];
  if (can('admin')) {
    // upload an OBIS list
    const name = h('input', { required: true }), manu = h('input', {}), desc = h('input', {});
    const file = h('input', { type: 'file', accept: '.json,application/json', required: true });
    const replace = checkbox('Replace the OBIS list of an existing model', false);
    const ubox = msgBox();
    const ubtn = h('button', { type: 'submit', class: 'primary' }, 'Upload');
    const lname = h('input', { required: true }), serial = h('input', { list: 'learn-serials', required: true });
    const meters = await api('GET', '/meters?limit=10000');
    const prune = checkbox('Remove objects the meter does not have', false);
    const lbox = msgBox();
    const lbtn = h('button', { type: 'submit', class: 'primary' }, 'Learn');
    parts.push(h('div', { class: 'section-title' }, 'Add or update a model'), h('div', { class: 'grid-2' },
      h('form', { class: 'panel', onsubmit: e => {
        e.preventDefault();
        run(ubtn, ubox, async () => {
          if (!file.files[0]) throw new Error('Choose an obis_list.json file.');
          let objects;
          try { objects = JSON.parse(await file.files[0].text()); } catch (err) { throw new Error('Not valid JSON: ' + err.message); }
          const body = { name: name.value.trim(), objects, replace: replace[1].checked };
          if (manu.value) body.manufacturer = manu.value;
          if (desc.value) body.description = desc.value;
          const r = await api('POST', '/models', body);
          go('#/models/' + enc(r.model));
        });
      } }, h('h2', {}, 'From an OBIS list'),
        h('p', { class: 'muted small' }, 'A JSON array like dlms_worker/obis_list.json: ',
          h('code', {}, '[{"obis": "1.0.1.8.0.255", "class": 3, "name": "kWh import", "enabled": true}, …]')),
        h('div', { class: 'form-grid' }, field('Model name', name), field('Manufacturer', manu),
          field('Description', desc), field('OBIS list file', file)),
        h('div', { class: 'actions' }, replace[0], ubtn), ubox),
      h('form', { class: 'panel', onsubmit: e => {
        e.preventDefault();
        run(lbtn, lbox, async () => {
          const r = await api('POST', `/models/${enc(lname.value.trim())}/learn`,
            { from_meter: serial.value.trim(), prune: prune[1].checked });
          lbox.show(`Model ${r.model} ${r.created ? 'created' : 'merged'}: ${r.objects} objects, ${r.enabled} enabled` +
            (r.created ? '' : ` (${r.added} added, ${r.class_changed} class changed, ${r.kept} kept)`) +
            (r.not_in_meter.length ? `; ${r.not_in_meter.length} not in the meter, ${r.pruned ? 'removed' : 'kept'}` : '') +
            (r.instant_profile_set ? '; instant values via the instantaneous profile' : '') + '.', 'info');
        });
      } }, h('h2', {}, 'Learn from a meter'),
        h('p', { class: 'muted small' }, 'Uses the meter\'s object list (queue an "Object list" read on the meter first). ',
          'An existing model is merged: its names and on/off choices stay.'),
        h('div', { class: 'form-grid' }, field('Model name', lname), field('From meter', serial)),
        h('div', { class: 'actions' }, prune[0], lbtn), lbox,
        datalist('learn-serials', meters.items.map(m => m.serial)))));
  }
  return h('div', {}, parts);
}

async function viewModel(name) {
  const [models, objs] = await Promise.all([api('GET', '/models?limit=1000'),
    api('GET', `/models/${enc(name)}/objects?limit=10000`)]);
  const m = models.items.find(x => x.model === name);
  if (!m) return empty(`No model ${name}.`, '', 'alert');
  const admin = can('admin');
  const box = msgBox();
  const f = {
    manufacturer: h('input', { value: m.manufacturer || '' }), description: h('input', { value: m.description || '' }),
    instant_profile: h('input', { value: m.instant_profile || '', placeholder: 'e.g. 1.0.94.91.0.255' }),
    scaler_profile: h('input', { value: m.scaler_profile || '', placeholder: 'e.g. 1.0.94.91.3.255' }),
    tod_zones: select([['selector', 'Script selector (IS 15959)'], ['position', 'Position in the day profile (AVON)']],
      m.tod_zones || 'selector'),
  };
  if (!admin) Object.values(f).forEach(el => { el.disabled = true; });
  const save = h('button', { type: 'submit', class: 'primary' }, 'Save');
  const settings = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(save, box, async () => {
      const body = {};
      for (const k of ['manufacturer', 'description']) if (f[k].value !== (m[k] || '')) body[k] = f[k].value;
      for (const k of ['instant_profile', 'scaler_profile'])
        if (f[k].value.trim() !== (m[k] || '')) body[k] = f[k].value.trim() || null;
      if (f.tod_zones.value !== (m.tod_zones || 'selector')) body.tod_zones = f.tod_zones.value;
      if (!Object.keys(body).length) { box.show('Nothing changed.', 'info'); return; }
      await api('PATCH', '/models/' + enc(name), body);
      toast(`Model ${name} saved.`, 'ok');
      route();
    });
  } }, h('h2', {}, 'Settings'),
    h('div', { class: 'form-grid' }, field('Manufacturer', f.manufacturer), field('Description', f.description),
      field('Instant values through profile (empty: register by register)', f.instant_profile),
      field('Scaler profile of that profile', f.scaler_profile),
      field('Time-of-day zone of a switch', f.tod_zones)),
    admin ? h('div', { class: 'actions' }, save) : null, box);

  const obox = msgBox();
  const filter = h('input', { type: 'search', placeholder: 'Filter by OBIS or name', 'aria-label': 'Filter objects' });
  const listWrap = h('div');
  const patchObj = (o, body) => run(null, obox, async () => {
    const r = await api('PATCH', `/models/${enc(name)}/objects/${enc(o.obis)}`, body);
    Object.assign(o, r);
    if ('name' in body) forgetNames();
    toast(`${o.obis}: saved.`, 'ok', 2500);
  });
  let timer = null;
  const draw = () => {
    const q = filter.value.trim().toLowerCase();
    const rows = objs.items.filter(o => !q || o.obis.includes(q) || (o.name || '').toLowerCase().includes(q));
    listWrap.replaceChildren(table([
      ['Read', o => {
        const c = h('input', { type: 'checkbox', checked: o.enabled, disabled: !admin, 'aria-label': 'read ' + o.obis });
        c.addEventListener('change', () => patchObj(o, { enabled: c.checked }));
        return c;
      }],
      ['OBIS', o => h('span', { class: 'mono' }, o.obis)], ['Class', o => o.class_id, 'num'], ['Group', o => o.read_group],
      ['Name', o => {
        if (!admin) return o.name || '';
        const i = h('input', { value: o.name || '', 'aria-label': 'name of ' + o.obis });
        i.addEventListener('change', () => patchObj(o, { name: i.value }));
        return i;
      }, 'wrap'],
    ], rows, 'No objects match.'));
  };
  filter.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(draw, 150); });
  draw();
  return h('div', {},
    pageHead('Model ' + name, { back: ['#/models', 'Meter models'],
      sub: `${m.manufacturer ? m.manufacturer + ' · ' : ''}${m.enabled_objects} of ${m.objects} objects read; ${m.meters} meter(s) use this model` }),
    settings,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'OBIS objects'), filter),
      admin ? h('p', { class: 'muted small' }, 'Changes save at once: tick "Read" to read an object, edit a name and leave the field.') : null,
      obox, listWrap));
}

// ------------------------------------------------------------------ OBIS names
const NAME_SOURCES = { standard: ['IS 15959', ''], edited: ['edited', 'info'], custom: ['added', 'info'],
  model: ['model', 'warn'], object: ['model object', ''] };
async function viewNames() {
  const admin = can('admin');
  const models = await api('GET', '/models?limit=1000');
  const model = routeQuery.get('model') || '';
  if (model && !models.items.some(x => x.model === model)) return empty(`No model ${model}.`, '', 'alert');
  const data = await api('GET', '/names' + qs(model ? { model } : {}));
  const box = msgBox();
  const pick = select([['', 'All models (general names)'], ...models.items.map(x => [x.model, 'Model ' + x.model])], model);
  pick.addEventListener('change', () => go('#/names' + (pick.value ? '?model=' + enc(pick.value) : '')));
  const filter = h('input', { type: 'search', placeholder: 'Filter by OBIS or name', 'aria-label': 'Filter names' });
  const listWrap = h('div');
  const saved = (text) => { forgetNames(); toast(text, 'ok', 2500); };
  const putName = (obis, name, forModel) => api('PUT', '/names/' + enc(obis), forModel ? { name, model: forModel } : { name });
  const reload = async () => {
    const r = await api('GET', '/names' + qs(model ? { model } : {}));
    data.items = r.items;
    draw();
  };
  const draw = () => {
    const q = filter.value.trim().toLowerCase();
    const rows = data.items.filter(r => !q || r.obis.includes(q) || r.name.toLowerCase().includes(q));
    listWrap.replaceChildren(table([
      ['OBIS', r => h('span', { class: 'mono' }, r.obis)],
      ['Name', r => {
        // general page: edits the general name; model page: the model's own name
        if (!admin) return r.name;
        const i = h('input', { value: r.name, maxlength: 100, 'aria-label': 'name of ' + r.obis });
        i.addEventListener('change', () => run(null, box, async () => {
          const v = i.value.trim();
          if (!v) { i.value = r.name; box.show('A name cannot be empty: use Reset or Remove.', 'info'); return; }
          await putName(r.obis, v, model);
          saved(`${r.obis}: ${v}`);
          await reload();
        }));
        return i;
      }, 'wrap'],
      ['Source', r => badge(...(NAME_SOURCES[r.source] || [r.source, '']))],
      ['IS 15959 name', r => r.source === 'edited' ? r.std_name : '', 'wrap'],
      ...(admin ? [['', r => {
        const undo = r.source === 'edited' ? ['Reset', 'Back to the IS 15959 name'] : r.source === 'custom' ? ['Remove', 'Remove this name']
          : r.source === 'model' && model ? ['Remove', "Remove the model's own name"] : null;
        if (!undo) return '';
        const b = h('button', { type: 'button', class: 'sm', title: undo[1] }, undo[0]);
        b.addEventListener('click', () => run(b, box, async () => {
          await api('DELETE', '/names/' + enc(r.obis) + qs(r.source === 'model' ? { model } : {}));
          saved(`${r.obis}: ${undo[0] === 'Reset' ? 'IS 15959 name again' : 'name removed'}`);
          await reload();
        }));
        return b;
      }]] : []),
    ], rows, 'No names match.'));
  };
  let timer = null;
  filter.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(draw, 150); });
  draw();

  // a new name for any code (e.g. a manufacturer's own code)
  const addForm = () => {
    const obis = h('input', { required: true, placeholder: 'a.b.c.d.e.f', class: 'mono', 'aria-label': 'OBIS code' });
    const name = h('input', { required: true, maxlength: 100, 'aria-label': 'Name' });
    const btn = h('button', { type: 'submit', class: 'primary' }, 'Save name');
    return h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(btn, box, async () => {
        await putName(obis.value.trim(), name.value.trim(), model);
        saved(`${obis.value.trim()}: ${name.value.trim()}`);
        obis.value = ''; name.value = '';
        await reload();
      });
    } }, h('h2', {}, model ? `Name a code for model ${model}` : 'Name a code'),
      h('div', { class: 'form-grid' }, field('OBIS code', obis), field('Name', name)), h('div', { class: 'actions' }, btn));
  };

  // codes a meter has stored values for that have no name yet
  const meters = await api('GET', '/meters?limit=10000');
  const serial = select([['', 'Pick a meter'], ...meters.items.map(x => [x.serial, `${x.serial} (${x.model})`])], '');
  const unWrap = h('div');
  serial.addEventListener('change', async () => {
    if (!serial.value) { unWrap.replaceChildren(); return; }
    await run(null, box, async () => {
      const r = await api('GET', `/meters/${enc(serial.value)}/unnamed`);
      unWrap.replaceChildren(table([
        ['Code', x => h('span', { class: 'mono' }, x.key)], ['Stored in', x => x.source, 'wrap'],
        ...(admin ? [['Name', x => {
          if (x.key.includes(':')) return h('span', { class: 'muted small' }, 'name the code without :attribute');
          const i = h('input', { maxlength: 100, placeholder: 'name for all models', 'aria-label': 'name of ' + x.key });
          i.addEventListener('change', () => run(null, box, async () => {
            if (!i.value.trim()) return;
            await putName(x.key, i.value.trim(), '');
            saved(`${x.key}: ${i.value.trim()}`);
            i.disabled = true;
            await reload();
          }));
          return i;
        }, 'wrap']] : []),
      ], r.items, 'Every stored code of this meter has a name.'));
    });
  });

  return h('div', {},
    pageHead('OBIS names', { sub: 'Display names of OBIS codes on every page and in the API. A model\'s own name comes first, ' +
      'then the general name (IS 15959, as edited), then the model\'s object name.' }),
    box,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, model ? 'Names for model ' + model : 'General names'),
      h('div', { class: 'toolbar-end' }, pick, filter)),
      admin ? h('p', { class: 'muted small' }, model ? 'An edit here names the code for this model only.'
        : 'Changes save when you leave the field and apply to every model without a name of its own.') : null,
      h('p', { class: 'muted small' }, `${data.items.length} named codes`), listWrap),
    admin ? addForm() : null,
    h('section', { class: 'panel' }, h('div', { class: 'panel-head' }, h('h2', {}, 'Codes without a name'), serial),
      h('p', { class: 'muted small' }, 'Codes this meter has values stored for (readings, profiles, billing, logs, name plate) that no name covers.'),
      unWrap));
}

// ------------------------------------------------------------------ boards
async function viewDevices() {
  if (!can('admin')) return empty('Boards need the admin role.', '', 'lock');
  const data = await api('GET', '/devices?limit=10000');
  const box = msgBox();
  const editWrap = h('div');
  function edit(d) {
    const secret = h('input', { type: 'password', autocomplete: 'new-password', placeholder: 'leave empty to keep' });
    const port = h('input', { type: 'number', min: 1024, max: 65535, value: d.local_port ?? '' });
    const notes = h('input', { value: d.notes || '' });
    const enabled = checkbox('Enabled (in the broker\'s devices.json)', d.enabled);
    const ebox = msgBox();
    const save = h('button', { type: 'submit', class: 'primary' }, 'Save');
    editWrap.replaceChildren(h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(save, ebox, async () => {
        const body = {};
        if (secret.value) body.secret = secret.value;
        const p = port.value === '' ? null : Number(port.value);
        if (p !== (d.local_port ?? null)) body.local_port = p;
        if (notes.value !== (d.notes || '')) body.notes = notes.value;
        if (enabled[1].checked !== d.enabled) body.enabled = enabled[1].checked;
        if (!Object.keys(body).length) { ebox.show('Nothing changed.', 'info'); return; }
        if (body.secret && !await ask(`Change the secret of ${d.device_id}?`,
          'The board logs in with the old one until its secrets.h / NVS is updated too.', { ok: 'Change secret', danger: true })) return;
        if (body.enabled === false && !await ask(`Disable board ${d.device_id}?`, 'The broker drops it from devices.json.',
          { ok: 'Disable board', danger: true })) return;
        const r = await api('PATCH', '/devices/' + enc(d.device_id), body);
        route();
        toast(`Board ${d.device_id} saved. devices.json: ${r.devices_file || 'not written (no --devices-file)'}`, 'ok');
      });
    } }, h('h2', {}, 'Board ', d.device_id),
      h('div', { class: 'form-grid' }, field('New secret (at least 8 characters)', secret),
        field('Legacy port (empty: none)', port), field('Notes', notes)),
      h('div', { class: 'actions' }, enabled[0], save,
        h('button', { type: 'button', onclick: () => editWrap.replaceChildren() }, 'Cancel')), ebox));
    editWrap.scrollIntoView({ behavior: 'smooth' });
  }
  // The firmware logs in with the modem's IMEI: a board still under an old ID can take it.
  async function useImei(d, btn) {
    if (!await ask(`Rename board ${d.device_id} to its IMEI ${d.imei}?`,
      'Its meter moves with it and devices.json is rewritten. Flash the IMEI firmware first: older firmware logs in with the old ID and is then refused.',
      { ok: 'Rename' })) return;
    run(btn, box, async () => {
      const r = await api('POST', '/devices/' + enc(d.device_id) + '/rename', { new_id: d.imei });
      route();
      toast(`Board ${d.device_id} is now ${r.device_id}. devices.json: ${r.devices_file || 'not written (no --devices-file)'}`, 'ok');
    });
  }
  const mono = v => v ? h('span', { class: 'mono' }, v) : h('span', { class: 'muted' }, '—');
  const list = table([
    ['Board', d => h('span', { class: 'mono' }, d.device_id)],
    ['Meter', d => d.meter ? h('a', { href: '#/meters/' + enc(d.meter), class: 'mono' }, d.meter) : h('span', { class: 'muted' }, '—')],
    ['IMEI', d => d.imei && d.imei !== d.device_id ? h('span', {}, mono(d.imei), ' ', badge('not the ID', 'warn')) : mono(d.imei)],
    ['IP address', d => mono(d.ip_addr)], ['SIM ICCID', d => mono(d.iccid)],
    ['Modem seen', d => d.modem_seen_at ? fmtTime(d.modem_seen_at) : h('span', { class: 'muted' }, '—')],
    ['State', d => enabledPill(d.enabled)], ['Legacy port', d => d.local_port ?? '', 'num'], ['Notes', d => d.notes, 'wrap'],
    ['Changed', d => fmtTime(d.updated_at)],
    ['', d => {
      const btns = [h('button', { type: 'button', class: 'sm', onclick: () => edit(d) }, 'Edit')];
      if (d.imei && d.imei !== d.device_id) {
        const b = h('button', { type: 'button', class: 'sm', title: 'Rename the board to its IMEI' }, 'Use IMEI as ID');
        b.onclick = () => useImei(d, b);
        btns.push(' ', b);
      }
      return h('span', {}, btns);
    }],
  ], data.items, 'No boards yet.');

  const id = h('input', { required: true, placeholder: 'the board\'s IMEI, e.g. 861234567890123' });
  const secret = h('input', { type: 'password', autocomplete: 'new-password', placeholder: 'empty: generate one' });
  const port = h('input', { type: 'number', min: 1024, max: 65535 });
  const notes = h('input', {});
  const abox = msgBox();
  const shown = h('div');
  const addBtn = h('button', { type: 'submit', class: 'primary' }, 'Add board');
  const addForm = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(addBtn, abox, async () => {
      const body = { device_id: id.value.trim() };
      if (secret.value) body.secret = secret.value;
      if (port.value) body.local_port = Number(port.value);
      if (notes.value) body.notes = notes.value;
      const r = await api('POST', '/devices', body);
      const parts = [h('p', {}, `Board ${r.device_id} added. devices.json: ${r.devices_file || 'not written (no --devices-file)'}.`)];
      if (r.secret) {
        const copy = h('button', { type: 'button', onclick: () => navigator.clipboard.writeText(r.secret)
          .then(() => { copy.textContent = 'Copied'; }, () => { copy.textContent = 'Copy failed: select it'; }) }, 'Copy');
        parts.push(h('p', { class: 'warn' }, 'Generated secret, shown only now: set the same in the board\'s secrets.h / NVS.'),
          h('div', { class: 'row' }, h('div', { class: 'secret' }, r.secret), copy));
      }
      shown.replaceChildren(h('div', { class: 'panel' }, parts,
        h('div', { class: 'actions' }, h('button', { type: 'button', onclick: () => route() }, 'Done'))));
      addForm.reset();
    });
  } }, h('h2', {}, 'Add board'),
    h('div', { class: 'form-grid' }, field('Device ID', id), field('Secret (at least 8 characters)', secret),
      field('Legacy port (optional)', port), field('Notes', notes)),
    h('div', { class: 'actions' }, addBtn), abox);
  return h('div', {}, pageHead('Modems (boards)',
    { sub: 'NB-IoT boards that carry meter traffic. Secrets are never shown; changes rewrite the broker\'s devices.json, which it reloads.' }),
    shown, list, box, editWrap, addForm);
}

// ------------------------------------------------------------------ audit
function viewAudit() {
  if (!can('admin')) return empty('The audit log needs the admin role.', '', 'lock');
  const actor = h('input', { placeholder: 'token / OS user' });
  const action = h('input', { placeholder: 'e.g. set-meter' });
  const target = h('input', { placeholder: 'meter, group, …' });
  const ok = select([['', 'Done or refused'], ['true', 'Done'], ['false', 'Refused']], '');
  const list = h('div');
  const refresh = () => list.replaceChildren(pagedList('/audit',
    { actor: actor.value.trim(), action: action.value.trim(), target: target.value.trim(), ok: ok.value }, [
      ['Time', a => fmtTime(a.ts)], ['Who', a => a.actor], ['Action', a => h('span', { class: 'mono' }, a.action)],
      ['Target', a => a.target || '', 'brk'],
      ['Result', a => a.ok ? badge('done', 'ok') : badge('refused', 'bad')],
      ['Details', a => a.details ? h('span', { class: 'mono small' }, JSON.stringify(a.details)) : '', 'details'],
      ['Via', a => a.source],
    ], 'No entries match.'));
  [actor, action, target].forEach(el => el.addEventListener('change', refresh));
  ok.addEventListener('change', refresh);
  refresh();
  return h('div', {}, pageHead('Audit logs', { sub: 'Every change and every refused attempt, from the API and the CLI.' }),
    h('div', { class: 'panel toolbar' }, field('Who', actor), field('Action', action), field('Target', target), field('Result', ok)),
    list);
}

// ------------------------------------------------------------------ start
async function start() {
  $('login').hidden = true;
  $('app').hidden = false;
  $('who').textContent = me.name;
  $('role').textContent = me.role;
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
  start();
});
