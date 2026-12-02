// HES configuration page: plain JavaScript, no build step. Talks to the HES API on the
// same origin with the API token kept in sessionStorage (this browser tab only).
// Every value from the API is inserted as text (never as HTML).
'use strict';

const RANK = { viewer: 0, operator: 1, admin: 2 };
const TOKEN_KEY = 'hes_token';
let me = null;               // {name, role}
let cleanups = [];           // timers of the current view, cleared on navigation

// ------------------------------------------------------------------ helpers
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
function statusBadge(s) {
  const cls = { ok: 'ok', partial: 'warn', error: 'bad' }[s] || 'muted';
  return h('span', { class: 'badge ' + cls }, s || 'never');
}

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

// A message box under a form: msgBox.show(text, 'error'|'info'), msgBox.clear()
function msgBox() {
  const el = h('div', { class: 'msg', hidden: true, role: 'status' });
  el.show = (text, kind = 'error') => { el.className = 'msg ' + kind; el.textContent = text; el.hidden = false; };
  el.clear = () => { el.hidden = true; el.textContent = ''; };
  return el;
}
// Run an async action from a button: disables it, shows errors in box
async function run(button, box, fn) {
  if (box) box.clear();
  if (button) button.disabled = true;
  try {
    return await fn();
  } catch (e) {
    if (e.status !== 401 && box) box.show(e.message, 'error');
    else if (e.status !== 401) alert(e.message);
  } finally {
    if (button) button.disabled = false;
  }
}

function table(columns, rows, empty = 'Nothing here yet.') {
  if (!rows.length) return h('p', { class: 'muted' }, empty);
  return h('div', { class: 'table-wrap' }, h('table', {},
    h('thead', {}, h('tr', {}, columns.map(c => h('th', {}, c[0])))),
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

// A list that loads page by page (API cursor)
function pagedList(path, params, columns, empty) {
  const wrap = h('div');
  const more = h('button', { type: 'button', hidden: true }, 'Load more');
  const box = msgBox();
  let rows = [], next = null;
  async function load() {
    const data = await api('GET', path + qs({ ...params, limit: 200, cursor: next }));
    rows = rows.concat(data.items);
    next = data.next;
    wrap.replaceChildren(table(columns, rows, empty));
    more.hidden = !next;
  }
  more.addEventListener('click', () => run(more, box, load));
  run(null, box, load);
  return h('div', {}, wrap, h('div', { class: 'actions' }, more), box);
}

// ------------------------------------------------------------------ sign in / out
function signOut(message) {
  sessionStorage.removeItem(TOKEN_KEY);
  me = null;
  clearInterval(serviceTimer);
  document.getElementById('banner').hidden = true;
  renderLogin(message);
}

// ------------------------------------------------------------------ HES service banner
let serviceTimer = null;
let serviceOk = true;

async function checkService() {
  const banner = document.getElementById('banner');
  let s;
  try { s = await api('GET', '/service'); } catch (e) { return; }
  serviceOk = s.ok;
  if (s.ok) { banner.hidden = true; return; }
  banner.replaceChildren(
    'HES service not running: queued reads wait until it runs',
    s.due_jobs ? ` (${s.due_jobs} waiting).` : '.',
    h('span', { class: 'muted' }, ' ', s.message[0].toUpperCase() + s.message.slice(1),
      s.last_seen ? `, last seen ${fmtTime(s.last_seen)}` : '', '.',
      can('operator') ? ' Start it on the server: systemctl enable --now hes-service' : ''));
  banner.hidden = false;
}

function renderLogin(message) {
  document.getElementById('top').hidden = true;
  const input = h('input', { type: 'password', autocomplete: 'off', placeholder: 'hes_…', 'aria-label': 'API token' });
  const box = msgBox();
  if (message) box.show(message, 'error');
  const btn = h('button', { type: 'submit', class: 'primary' }, 'Sign in');
  const form = h('form', { class: 'panel login', onsubmit: async e => {
    e.preventDefault();
    await run(btn, box, async () => {
      sessionStorage.setItem(TOKEN_KEY, input.value.trim());
      try {
        me = await api('GET', '/me');
      } catch (err) {
        sessionStorage.removeItem(TOKEN_KEY);
        throw err.status === 401 ? new Error('That token is not valid (wrong, expired or revoked).') : err;
      }
      if (!location.hash || location.hash === '#/login') go('#/meters');
      start();
    });
  } },
    h('h1', {}, 'HES configuration'),
    h('p', { class: 'muted' }, 'Paste your API token. It is kept for this browser tab only. ',
      'Tokens come from ', h('code', {}, 'hes_cli.py add-token NAME --role viewer|operator|admin'), '.'),
    input, h('div', { class: 'actions' }, btn), box);
  document.getElementById('view').replaceChildren(form);
  input.focus();
}

// ------------------------------------------------------------------ layout and routing
const NAV = [
  ['#/meters', 'Meters', 'viewer'], ['#/groups', 'Groups', 'viewer'], ['#/schedules', 'Schedules', 'viewer'],
  ['#/models', 'Models', 'viewer'], ['#/devices', 'Boards', 'admin'], ['#/audit', 'Audit', 'admin'],
];

function renderNav() {
  const top = document.getElementById('top');
  top.hidden = false;
  const cur = location.hash.split('/')[1] || 'meters';
  document.getElementById('nav').replaceChildren(...NAV.filter(n => can(n[2])).map(([href, label]) =>
    h('a', { href, class: href === '#/' + cur ? 'active' : null }, label)));
  document.getElementById('who').textContent = `${me.name} (${me.role})`;
}

const ROUTES = [
  [/^#\/meters\/?$/, viewMeters],
  [/^#\/meters\/new$/, viewMeterNew],
  [/^#\/meters\/([^/]+)$/, viewMeter],
  [/^#\/groups\/?$/, viewGroups],
  [/^#\/groups\/([^/]+)$/, viewGroup],
  [/^#\/schedules\/?$/, viewSchedules],
  [/^#\/schedules\/new$/, s => viewSchedule(null)],
  [/^#\/schedules\/([^/]+)$/, viewSchedule],
  [/^#\/models\/?$/, viewModels],
  [/^#\/models\/([^/]+)$/, viewModel],
  [/^#\/devices\/?$/, viewDevices],
  [/^#\/audit\/?$/, viewAudit],
];

function route() {
  cleanups.forEach(f => f());
  cleanups = [];
  if (!me) return;
  if (!location.hash || location.hash === '#/' || location.hash === '#/login') { go('#/meters'); return; }
  renderNav();
  const view = document.getElementById('view');
  for (const [re, fn] of ROUTES) {
    const m = location.hash.match(re);
    if (m) {
      view.replaceChildren(h('p', { class: 'muted' }, 'Loading…'));
      Promise.resolve(fn(...m.slice(1).map(decodeURIComponent))).then(node => {
        if (node) view.replaceChildren(node);
      }).catch(e => {
        if (e.status !== 401) view.replaceChildren(h('div', { class: 'msg error' }, e.message));
      });
      window.scrollTo(0, 0);
      return;
    }
  }
  view.replaceChildren(h('p', {}, 'No such page. ', h('a', { href: '#/meters' }, 'Meters')));
}

function every(ms, fn) {
  const t = setInterval(fn, ms);
  cleanups.push(() => clearInterval(t));
}

// ------------------------------------------------------------------ meters
async function viewMeters() {
  const [groups, models] = await Promise.all([api('GET', '/groups?limit=1000'), api('GET', '/models?limit=1000')]);
  const problems = checkbox('Problems only', false);
  const group = select([['', 'All groups'], ...groups.items.map(g => g.name)], '');
  const model = select([['', 'All models'], ...models.items.map(m => m.model)], '');
  const online = select([['', 'Online or not'], ['true', 'Online'], ['false', 'Offline']], '');
  const list = h('div');
  const columns = [
    ['Serial', m => h('a', { href: '#/meters/' + enc(m.serial) }, m.serial)],
    ['Model', m => m.model], ['Board', m => m.device_id || ''],
    ['Enabled', m => yesNo(m.enabled)], ['Online', m => yesNo(m.online)],
    ['Last read', m => statusBadge(m.read_status)], ['At', m => fmtTime(m.last_read_at)],
    ['Clock drift s', m => m.clock_drift_s === null ? '' : Math.round(m.clock_drift_s)],
    ['Location', m => m.location], ['Last error', m => m.last_error || '', 'wrap'],
  ];
  const refresh = () => list.replaceChildren(pagedList('/meters', {
    problems: problems[1].checked ? 'true' : '', group: group.value, model: model.value, online: online.value,
  }, columns, 'No meters match.'));
  [problems[1], group, model, online].forEach(el => el.addEventListener('change', refresh));
  refresh();
  return h('div', {},
    h('div', { class: 'row spread' }, h('h1', {}, 'Meters'),
      can('operator') ? h('button', { type: 'button', class: 'primary', onclick: () => go('#/meters/new') }, 'Add meter') : null),
    h('div', { class: 'panel row' }, problems[0], group, model, online),
    list);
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
  if (!can('operator')) return h('p', {}, 'Adding meters needs the operator role.');
  const [models, devices] = await Promise.all([api('GET', '/models?limit=1000'), boardIds()]);
  const form = meterForm({}, models.items.map(m => m.model), devices, true);
  const box = msgBox();
  const save = h('button', { type: 'submit', class: 'primary' }, 'Add meter');
  return h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(save, box, async () => {
      const v = form.values();
      const body = { serial: v.serial, model: v.model, client_sap: v.client_sap, server_addr: v.server_addr,
        auth: v.auth, location: v.location };
      if (v.device_id) body.device_id = v.device_id;
      if (v.password) body.password = v.password;
      const m = await api('POST', '/meters', body);
      go('#/meters/' + enc(m.serial));
    });
  } }, h('h1', {}, 'Add meter'), form.node, h('div', { class: 'actions' }, save, h('a', { href: '#/meters' }, 'Cancel')), box);
}

async function viewMeter(serial) {
  const [m, models, devices] = await Promise.all([
    api('GET', '/meters/' + enc(serial)), api('GET', '/models?limit=1000'), boardIds()]);
  const page = h('div');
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
      if (body.enabled === false && !confirm(`Disable meter ${serial}? The schedules stop reading it.`)) return;
      await api('PATCH', '/meters/' + enc(serial), body);
      route();
    });
  } }, h('h2', {}, 'Settings'), form.node,
    can('operator') ? h('div', { class: 'actions' }, save) : null, box);

  const status = h('div', { class: 'panel' }, h('h2', {}, 'Status'), h('dl', { class: 'kv' },
    h('dt', {}, 'Online'), h('dd', {}, yesNo(m.online), ' ', h('span', { class: 'muted' }, fmtTime(m.last_seen_at))),
    h('dt', {}, 'Last read'), h('dd', {}, statusBadge(m.read_status), ' ', fmtTime(m.last_read_at)),
    h('dt', {}, 'Last error'), h('dd', {}, m.last_error ? `${fmtTime(m.last_error_at)} ${m.last_error}` : ''),
    h('dt', {}, 'Clock drift'), h('dd', {}, m.clock_drift_s === null ? '' :
      `${Math.round(m.clock_drift_s)} s (checked ${fmtTime(m.clock_checked_at)})`),
    h('dt', {}, 'Trace'), h('dd', {}, m.trace_until ? 'on until ' + fmtTime(m.trace_until) : 'off'),
    h('dt', {}, 'Groups'), h('dd', {}, m.groups.length ? m.groups.map((g, i) =>
      [i ? ', ' : '', h('a', { href: '#/groups/' + enc(g) }, g)]) : h('span', { class: 'muted' }, 'none'))));

  // actions (operator)
  let actions = null;
  if (can('operator')) {
    const abox = msgBox();
    const kind = select([['instant', 'Instant values'], ['profile', 'Load profile'], ['clock', 'Clock'],
      ['objects', 'Object list']], 'instant');
    const from = h('input', { type: 'datetime-local' });
    const to = h('input', { type: 'datetime-local' });
    const range = h('span', { class: 'row', hidden: true }, field('From (empty: after the last stored row)', from),
      field('To (empty: now)', to));
    kind.addEventListener('change', () => { range.hidden = kind.value !== 'profile'; });
    const readBtn = h('button', { type: 'button', class: 'primary', onclick: () => run(readBtn, abox, async () => {
      const body = { kind: kind.value };
      if (kind.value === 'profile') { if (from.value) body.from = from.value; if (to.value) body.to = to.value; }
      const j = await api('POST', `/meters/${enc(serial)}/jobs`, body);
      await checkService();
      abox.show(`Read queued (job ${j.job_id}). ` + (serviceOk
        ? 'The HES service runs it; the job list below follows it.'
        : 'The HES service is not running: the read waits until it runs (see the banner above).'), 'info');
      loadJobs();
    }) }, 'Read now');
    const hours = h('input', { type: 'number', min: 0.1, max: 72, step: 0.5, value: 2 });
    const traceOn = h('button', { type: 'button', onclick: () => run(traceOn, abox, async () => {
      await api('POST', `/meters/${enc(serial)}/trace`, { hours: Number(hours.value) });
      route();
    }) }, 'Trace on');
    const traceOff = h('button', { type: 'button', onclick: () => run(traceOff, abox, async () => {
      await api('POST', `/meters/${enc(serial)}/trace`, { off: true });
      route();
    }) }, 'Trace off');
    const forget = h('button', { type: 'button', onclick: () => {
      if (!confirm(`Drop the cached profile columns and scalers of ${serial}? The next read fetches them again (slower).`)) return;
      run(forget, abox, async () => {
        const r = await api('POST', `/meters/${enc(serial)}/forget-layout`);
        abox.show(`Dropped ${r.profile_column_lists} profile column list(s) and ${r.scalers} scaler(s).`, 'info');
      });
    } }, 'Forget cached layout');
    actions = h('div', { class: 'panel' }, h('h2', {}, 'Actions'),
      h('div', { class: 'row' }, field('Read', kind), range, readBtn),
      h('div', { class: 'row actions' }, field('Trace hours (max 72)', hours), traceOn, traceOff, forget), abox);
  }

  const jobsWrap = h('div');
  async function loadJobs() {
    const j = await api('GET', '/jobs' + qs({ serial, limit: 10 }));
    jobsWrap.replaceChildren(table([
      ['Job', x => x.job_id], ['Kind', x => x.kind], ['Status', x => h('span', {
        class: { done: 'ok', failed: 'bad', running: 'warn' }[x.status] || 'muted' }, x.status)],
      ['Created', x => fmtTime(x.created_at)], ['Finished', x => fmtTime(x.finished_at)],
      ['By', x => x.schedule ? 'schedule ' + x.schedule : `${x.source}${x.requested_by ? ':' + x.requested_by : ''}`],
      ['Error', x => x.error || '', 'wrap'],
    ], j.items, 'No jobs yet.'));
  }
  await loadJobs();
  every(5000, () => loadJobs().catch(() => {}));

  const readings = table([
    ['OBIS', r => h('span', { class: 'mono' }, r.obis)], ['Name', r => r.name || ''],
    ['Value', r => r.value ?? r.value_text ?? ''], ['Unit', r => r.unit || ''], ['At', r => fmtTime(r.ts)],
  ], m.latest_readings, 'No readings yet.');

  add(page, [h('div', { class: 'row spread' }, h('h1', {}, 'Meter ', serial), h('a', { href: '#/meters' }, '← all meters')),
    status, settings, actions, h('h2', {}, 'Recent jobs'), jobsWrap, h('h2', {}, 'Latest readings'), readings]);
  return page;
}

// ------------------------------------------------------------------ groups
async function viewGroups() {
  const data = await api('GET', '/groups?limit=1000');
  const box = msgBox();
  const rows = table([
    ['Group', g => h('a', { href: '#/groups/' + enc(g.name) }, g.name)], ['Description', g => g.description, 'wrap'],
    ['Meters', g => g.meters], ['Schedules', g => g.schedules],
    ['', g => can('operator') ? h('button', { type: 'button', class: 'danger', onclick: e => {
      if (!confirm(`Delete group ${g.name}? Its ${g.meters} meter(s) stay; only the membership goes.`)) return;
      run(e.target, box, async () => { await api('DELETE', '/groups/' + enc(g.name)); route(); });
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
  return h('div', {}, h('h1', {}, 'Groups'), rows, box, create);
}

async function viewGroup(name) {
  const [groups, members] = await Promise.all([api('GET', '/groups?limit=1000'),
    api('GET', `/groups/${enc(name)}/meters?limit=10000`)]);
  const g = groups.items.find(x => x.name === name);
  if (!g) return h('div', { class: 'msg error' }, `No group ${name}.`);
  const box = msgBox();
  const remove = serials => run(null, box, async () => {
    await api('DELETE', `/groups/${enc(name)}/meters`, { serials });
    route();
  });
  const list = table([
    ['Serial', m => h('a', { href: '#/meters/' + enc(m.serial) }, m.serial)], ['Model', m => m.model],
    ['Online', m => yesNo(m.online)], ['Last read', m => statusBadge(m.read_status)], ['Location', m => m.location],
    ['', m => can('operator') ? h('button', { type: 'button', onclick: () => remove([m.serial]) }, 'Remove') : ''],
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
    h('div', { class: 'row spread' }, h('h1', {}, 'Group ', name), h('a', { href: '#/groups' }, '← all groups')),
    g.description ? h('p', { class: 'muted' }, g.description) : null,
    h('p', {}, `${g.meters} meter(s), targeted by ${g.schedules} schedule(s).`),
    addForm, list, box);
}

// ------------------------------------------------------------------ schedules
function scheduleTarget(s) {
  return s.group ? 'group ' + s.group : s.meter ? 'meter ' + s.meter : 'all meters';
}

async function viewSchedules() {
  const data = await api('GET', '/schedules?limit=1000');
  return h('div', {},
    h('div', { class: 'row spread' }, h('h1', {}, 'Schedules'),
      can('operator') ? h('button', { type: 'button', class: 'primary', onclick: () => go('#/schedules/new') }, 'Add schedule') : null),
    table([
      ['Schedule', s => h('a', { href: '#/schedules/' + enc(s.name) }, s.name)], ['Kind', s => s.kind],
      ['Every', s => s.every], ['At', s => s.at || 'after last read'], ['Spread', s => s.at ? s.spread : ''],
      ['Target', s => scheduleTarget(s)], ['Priority', s => s.priority], ['Enabled', s => yesNo(s.enabled)],
      ['Last run', s => fmtTime(s.last_run_at)], ['Jobs', s => s.last_jobs ?? ''],
    ], data.items, 'No schedules yet.'),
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
  if (!s) return h('div', { class: 'msg error' }, `No schedule ${name}.`);
  const ro = !can('operator');
  const f = {
    name: h('input', { value: isNew ? '' : name, disabled: !isNew, required: true }),
    kind: select([['instant', 'instant'], ['profile', 'profile'], ['clock', 'clock']], s.kind),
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
  const del = isNew || ro ? null : h('button', { type: 'button', class: 'danger', onclick: () => {
    if (!confirm(`Delete schedule ${name}? Its past jobs keep their history.`)) return;
    run(del, box, async () => { await api('DELETE', '/schedules/' + enc(name)); go('#/schedules'); });
  } }, 'Delete');
  const form = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(save, box, async () => {
      const v = { kind: f.kind.value, every: f.every.value.trim(), at: f.at.value || null,
        spread: f.spread.value.trim(), priority: Number(f.priority.value), enabled: enabled[1].checked };
      const tgt = target.value === 'group' ? { group: group.value }
        : target.value === 'meter' ? { meter: meter.value.trim() } : { all: true };
      if (target.value === 'group' && !tgt.group) throw new Error('Choose a group (add one under Groups first).');
      if (target.value === 'meter' && !tgt.meter) throw new Error('Enter the meter serial.');
      if (isNew) {
        const body = { name: f.name.value.trim(), kind: v.kind, every: v.every, priority: v.priority,
          enabled: v.enabled };
        if (v.at) body.at = v.at;
        if (v.spread) body.spread = v.spread;
        if (!tgt.all) Object.assign(body, tgt);
        const r = await api('POST', '/schedules', body);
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
      box.show('Saved.', 'info');
      route();
    });
  } },
    h('div', { class: 'form-grid' }, field('Name', f.name), field('Kind', f.kind), field('Every', f.every),
      field('At (empty: every after the last read)', f.at), field('Spread (with a fixed time)', f.spread),
      field('Priority', f.priority), field('Target', target), groupField, meterField),
    h('div', { class: 'actions' }, enabled[0]),
    ro ? null : h('div', { class: 'actions' }, save, del, h('a', { href: '#/schedules' }, 'Cancel')), box,
    datalist('sched-serials', meters.items.map(m => m.serial)));
  return h('div', {}, h('div', { class: 'row spread' },
    h('h1', {}, isNew ? 'Add schedule' : 'Schedule ' + name), h('a', { href: '#/schedules' }, '← all schedules')),
    isNew ? null : h('p', { class: 'muted' }, `Last run ${fmtTime(s.last_run_at) || 'never'}`,
      s.last_jobs !== null ? `, ${s.last_jobs} job(s) queued` : ''),
    form);
}

// ------------------------------------------------------------------ models
async function viewModels() {
  const data = await api('GET', '/models?limit=1000');
  const parts = [h('h1', {}, 'Meter models'), table([
    ['Model', m => h('a', { href: '#/models/' + enc(m.model) }, m.model)], ['Manufacturer', m => m.manufacturer],
    ['Objects', m => `${m.enabled_objects} of ${m.objects} read`], ['Meters', m => m.meters],
    ['Instant values via', m => m.instant_profile || 'registers'], ['Description', m => m.description, 'wrap'],
  ], data.items, 'No models yet.')];
  if (can('admin')) {
    // upload an OBIS list
    const name = h('input', { required: true }), manu = h('input', {}), desc = h('input', {});
    const file = h('input', { type: 'file', accept: '.json,application/json', required: true });
    const replace = checkbox('Replace the OBIS list of an existing model', false);
    const ubox = msgBox();
    const ubtn = h('button', { type: 'submit', class: 'primary' }, 'Upload');
    parts.push(h('form', { class: 'panel', onsubmit: e => {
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
    } }, h('h2', {}, 'Add a model from an OBIS list'),
      h('p', { class: 'muted small' }, 'A JSON array like dlms_worker/obis_list.json: ',
        h('code', {}, '[{"obis": "1.0.1.8.0.255", "class": 3, "name": "kWh import", "enabled": true}, …]')),
      h('div', { class: 'form-grid' }, field('Model name', name), field('Manufacturer', manu),
        field('Description', desc), field('OBIS list file', file)),
      h('div', { class: 'actions' }, replace[0], ubtn), ubox));
    // learn from a meter
    const meters = await api('GET', '/meters?limit=10000');
    const lname = h('input', { required: true }), serial = h('input', { list: 'learn-serials', required: true });
    const prune = checkbox('Remove objects the meter does not have', false);
    const lbox = msgBox();
    const lbtn = h('button', { type: 'submit', class: 'primary' }, 'Learn');
    parts.push(h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(lbtn, lbox, async () => {
        const r = await api('POST', `/models/${enc(lname.value.trim())}/learn`,
          { from_meter: serial.value.trim(), prune: prune[1].checked });
        lbox.show(`Model ${r.model} ${r.created ? 'created' : 'merged'}: ${r.objects} objects, ${r.enabled} enabled` +
          (r.created ? '' : ` (${r.added} added, ${r.class_changed} class changed, ${r.kept} kept)`) +
          (r.not_in_meter.length ? `; ${r.not_in_meter.length} not in the meter, ${r.pruned ? 'removed' : 'kept'}` : '') +
          (r.instant_profile_set ? '; instant values via the instantaneous profile' : '') + '.', 'info');
      });
    } }, h('h2', {}, 'Learn a model from a meter'),
      h('p', { class: 'muted small' }, 'Uses the meter\'s object list (queue an "Object list" read on the meter first). ',
        'An existing model is merged: its names and on/off choices stay.'),
      h('div', { class: 'row' }, field('Model name', lname), field('From meter', serial), prune[0], lbtn), lbox,
      datalist('learn-serials', meters.items.map(m => m.serial))));
  }
  return h('div', {}, parts);
}

async function viewModel(name) {
  const [models, objs] = await Promise.all([api('GET', '/models?limit=1000'),
    api('GET', `/models/${enc(name)}/objects?limit=10000`)]);
  const m = models.items.find(x => x.model === name);
  if (!m) return h('div', { class: 'msg error' }, `No model ${name}.`);
  const admin = can('admin');
  const box = msgBox();
  const f = {
    manufacturer: h('input', { value: m.manufacturer || '' }), description: h('input', { value: m.description || '' }),
    instant_profile: h('input', { value: m.instant_profile || '', placeholder: 'e.g. 1.0.94.91.0.255' }),
    scaler_profile: h('input', { value: m.scaler_profile || '', placeholder: 'e.g. 1.0.94.91.3.255' }),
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
      if (!Object.keys(body).length) { box.show('Nothing changed.', 'info'); return; }
      await api('PATCH', '/models/' + enc(name), body);
      route();
    });
  } }, h('h2', {}, 'Settings'),
    h('div', { class: 'form-grid' }, field('Manufacturer', f.manufacturer), field('Description', f.description),
      field('Instant values through profile (empty: register by register)', f.instant_profile),
      field('Scaler profile of that profile', f.scaler_profile)),
    admin ? h('div', { class: 'actions' }, save) : null, box);

  const obox = msgBox();
  const filter = h('input', { type: 'search', placeholder: 'Filter by OBIS or name' });
  const listWrap = h('div');
  const patchObj = (o, body) => run(null, obox, async () => {
    const r = await api('PATCH', `/models/${enc(name)}/objects/${enc(o.obis)}`, body);
    Object.assign(o, r);
    obox.show(`${o.obis}: saved.`, 'info');
  });
  const draw = () => {
    const q = filter.value.trim().toLowerCase();
    const rows = objs.items.filter(o => !q || o.obis.includes(q) || (o.name || '').toLowerCase().includes(q));
    listWrap.replaceChildren(table([
      ['Read', o => {
        const c = h('input', { type: 'checkbox', checked: o.enabled, disabled: !admin, 'aria-label': 'read ' + o.obis });
        c.addEventListener('change', () => patchObj(o, { enabled: c.checked }));
        return c;
      }],
      ['OBIS', o => h('span', { class: 'mono' }, o.obis)], ['Class', o => o.class_id], ['Group', o => o.read_group],
      ['Name', o => {
        if (!admin) return o.name || '';
        const i = h('input', { value: o.name || '', 'aria-label': 'name of ' + o.obis });
        i.addEventListener('change', () => patchObj(o, { name: i.value }));
        return i;
      }, 'wrap'],
    ], rows, 'No objects match.'));
  };
  filter.addEventListener('input', draw);
  draw();
  return h('div', {},
    h('div', { class: 'row spread' }, h('h1', {}, 'Model ', name), h('a', { href: '#/models' }, '← all models')),
    h('p', {}, `${m.enabled_objects} of ${m.objects} objects read; ${m.meters} meter(s) use this model.`),
    settings, h('h2', {}, 'Objects'),
    admin ? h('p', { class: 'muted small' }, 'Changes save at once: tick "Read" to read an object, edit a name and leave the field.') : null,
    h('div', { class: 'actions' }, filter), obox, listWrap);
}

// ------------------------------------------------------------------ boards
async function viewDevices() {
  if (!can('admin')) return h('p', {}, 'Boards need the admin role.');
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
        if (body.secret && !confirm(`Change the secret of ${d.device_id}? The board logs in with the old one until its secrets.h / NVS is updated too.`)) return;
        if (body.enabled === false && !confirm(`Disable board ${d.device_id}? The broker drops it from devices.json.`)) return;
        const r = await api('PATCH', '/devices/' + enc(d.device_id), body);
        route();
        setTimeout(() => alert(`Board ${d.device_id} saved. devices.json: ${r.devices_file || 'not written (no --devices-file)'}`), 50);
      });
    } }, h('h2', {}, 'Board ', d.device_id),
      h('div', { class: 'form-grid' }, field('New secret (at least 8 characters)', secret),
        field('Legacy port (empty: none)', port), field('Notes', notes)),
      h('div', { class: 'actions' }, enabled[0], save,
        h('button', { type: 'button', onclick: () => editWrap.replaceChildren() }, 'Cancel')), ebox));
    editWrap.scrollIntoView({ behavior: 'smooth' });
  }
  const list = table([
    ['Board', d => h('span', { class: 'mono' }, d.device_id)],
    ['Meter', d => d.meter ? h('a', { href: '#/meters/' + enc(d.meter) }, d.meter) : ''],
    ['Enabled', d => yesNo(d.enabled)], ['Legacy port', d => d.local_port ?? ''], ['Notes', d => d.notes, 'wrap'],
    ['Changed', d => fmtTime(d.updated_at)],
    ['', d => h('button', { type: 'button', onclick: () => edit(d) }, 'Edit')],
  ], data.items, 'No boards yet.');

  const id = h('input', { required: true, placeholder: 'e.g. BOARD_002' });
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
  return h('div', {}, h('h1', {}, 'Boards'),
    h('p', { class: 'muted' }, 'Secrets are never shown. Board changes rewrite the broker\'s devices.json, which it reloads.'),
    shown, list, box, editWrap, addForm);
}

// ------------------------------------------------------------------ audit
function viewAudit() {
  if (!can('admin')) return h('p', {}, 'The audit log needs the admin role.');
  const actor = h('input', { placeholder: 'token / OS user' });
  const action = h('input', { placeholder: 'e.g. set-meter' });
  const target = h('input', { placeholder: 'meter, group, …' });
  const ok = select([['', 'Done or refused'], ['true', 'Done'], ['false', 'Refused']], '');
  const list = h('div');
  const refresh = () => list.replaceChildren(pagedList('/audit',
    { actor: actor.value.trim(), action: action.value.trim(), target: target.value.trim(), ok: ok.value }, [
      ['Time', a => fmtTime(a.ts)], ['Who', a => a.actor], ['Action', a => a.action], ['Target', a => a.target || '', 'brk'],
      ['Result', a => h('span', { class: a.ok ? 'ok' : 'bad' }, a.ok ? 'done' : 'refused')],
      ['Details', a => a.details ? h('span', { class: 'mono small' }, JSON.stringify(a.details)) : '', 'details'],
      ['Via', a => a.source],
    ], 'No entries match.'));
  [actor, action, target].forEach(el => el.addEventListener('change', refresh));
  ok.addEventListener('change', refresh);
  refresh();
  return h('div', {}, h('h1', {}, 'Audit log'),
    h('div', { class: 'panel row' }, field('Who', actor), field('Action', action), field('Target', target), field('Result', ok)),
    list);
}

// ------------------------------------------------------------------ start
async function start() {
  window.removeEventListener('hashchange', route);
  window.addEventListener('hashchange', route);
  route();
  clearInterval(serviceTimer);
  checkService();
  serviceTimer = setInterval(checkService, 60000);
}

document.addEventListener('DOMContentLoaded', async () => {
  document.getElementById('signout').addEventListener('click', () => signOut());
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
