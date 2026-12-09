// Wintek HES - Meter Data Dashboard: what the meters measured (instant values, energy,
// load profile, billing, the meters' own event logs) and the alarms. Read-only: changes
// are made in the configuration app. Shared code: ../common/core.js and ../common/meter.js.
'use strict';

const APP = {
  id: 'dashboard', name: 'HES Meter Data', sub: 'Readings, energy and alarms', home: '#/overview',
  NAV: [
    ['Overview', [
      ['overview', 'Energy overview', 'dashboard', '#/overview', 'viewer'],
      ['meters', 'Meters', 'meter', '#/meters', 'viewer'],
      ['events', 'Alarms', 'alert', '#/events', 'viewer'],
    ]],
    ['Data', [
      ['billing', 'Billing data', 'file', '#/billing', 'viewer'],
      ['daily-profile', 'Daily energy', 'calendar', '#/daily', 'viewer'],
      ['meter-log', 'Meter event log', 'shield', '#/meter-log', 'viewer'],
    ]],
  ],
  ROUTES: [
    [/^#\/overview\/?$/, () => viewOverview(), 'overview'],
    [/^#\/meters\/?$/, () => viewMeterList(), 'meters'],
    [/^#\/meters\/([^/]+)(?:\/([a-z]+))?$/, (s, t) => viewMeter(s, t), 'meters', s => s],
    [/^#\/events\/?$/, () => viewEvents(), 'events'],
    [/^#\/billing\/?$/, () => viewBilling(), 'billing'],
    [/^#\/daily\/?$/, () => viewDaily(), 'daily-profile'],
    [/^#\/meter-log\/?$/, () => viewMeterLog(), 'meter-log'],
  ],
  METER_TABS: [
    ['now', 'Now', 'viewer'], ['daily', 'Energy per day', 'viewer'], ['billing', 'Billing', 'viewer'],
    ['profile', 'Load profile', 'viewer'], ['events', 'Alarms', 'viewer'], ['log', 'Meter events', 'viewer'],
    ['about', 'Name plate', 'viewer'],
  ],
  METER_TAB_VIEWS: {
    now: c => meterNow(c), profile: c => meterProfile(c), daily: c => meterDaily(c),
    billing: c => meterBilling(c), log: c => meterLog(c), events: c => meterEvents(c), about: c => meterAbout(c),
    instant: c => meterNow(c),       // old links (#/meters/X/instant)
  },
  meterActions: ctx => can('operator') ? h('a', { class: 'button', href: appUrl('config', '#/meters/' + enc(ctx.serial)) },
    icon('settings', 'sm'), 'Configure') : null,
};

// ------------------------------------------------------------------ freshness
// how old a value is, in words: "4 min ago", "3 h ago", "2 days ago"
function ageText(iso) {
  if (!iso) return 'never';
  const s = Math.max(0, (Date.now() - Date.parse(iso)) / 1000);
  if (s < 90) return 'just now';
  if (s < 5400) return Math.round(s / 60) + ' min ago';
  if (s < 172800) return Math.round(s / 3600) + ' h ago';
  return Math.round(s / 86400) + ' days ago';
}
// a badge for the age of the last read: fresh (2 h), today-ish (26 h), stale, none
function freshBadge(iso) {
  if (!iso) return badge('No data', 'plain');
  const hrs = (Date.now() - Date.parse(iso)) / 3600000;
  const [text, cls] = hrs < 2 ? ['Fresh', 'ok'] : hrs < 26 ? ['Today', 'warn'] : ['Stale', 'bad'];
  return h('span', { class: 'fresh', title: 'Last read ' + fmtTime(iso) }, badge(text, cls),
    h('span', { class: 'muted small' }, ' ' + ageText(iso)));
}
const nfk = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const nfk2 = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const kwh = v => (v === null || v === undefined) ? '—' : nfk.format(v);

// ------------------------------------------------------------------ energy overview (home)
const DAY_SPANS = [['7', '7 days'], ['30', '30 days']];
async function viewOverview() {
  let span = pref('dash_energy_days', '7');
  if (!DAY_SPANS.some(x => x[0] === span)) span = '7';
  const body = h('div', {}, skeleton());
  const updated = h('span', { class: 'muted small updated' });
  let data = null;
  async function load() {
    const [en, sum, att] = await Promise.all([api('GET', '/stats/energy' + qs({ days: 30, months: 12 })),
      api('GET', '/stats/summary'), api('GET', '/stats/attention' + qs({ limit: 50 }))]);
    data = { en, sum, att };
    draw();
    updated.textContent = 'Updated ' + en.as_of.slice(11, 19);
  }
  function draw() {
    const { en, sum, att } = data;
    hideTip();
    const m = sum.meters, ev = sum.events;
    const days = en.days.slice(-Number(span));
    const yday = en.days[en.days.length - 1], before = en.days[en.days.length - 2];
    const month = en.months[en.months.length - 1], lastMonth = en.months[en.months.length - 2];
    const stale = Math.max(0, m.enabled - m.read_24h - m.read_never);
    const kpis = h('div', { class: 'kpis' },
      kpi({ label: 'Energy today', value: kwh(en.today.kwh) + ' kWh', ic: 'meter',
        sub: en.today.meters ? `so far, ${plural(en.today.meters, 'meter')} · ${ageText(en.today.read_at)}` : 'no reading today yet',
        title: 'Last active-energy reading today minus the midnight snapshot, summed over the meters that have both' }),
      kpi({ label: 'Yesterday', value: kwh(yday.kwh) + ' kWh', ic: 'calendar', href: '#/daily',
        sub: yday.meters ? plural(yday.meters, 'meter') : 'no daily snapshots',
        tr: yday.kwh !== null && before.kwh !== null ? dayTrend(yday.kwh, before.kwh) : null }),
      kpi({ label: 'This month so far', value: kwh(month.kwh) + ' kWh', ic: 'chart', href: '#/billing',
        sub: lastMonth && lastMonth.kwh !== null ? `last month ${kwh(lastMonth.kwh)} kWh` : 'from the meters\' billing registers' }),
      kpi({ label: 'Power now', value: en.power_now.meters ? nfk2.format(en.power_now.kw) + ' kW' : '—', ic: 'activity',
        sub: en.power_now.meters ? `${plural(en.power_now.meters, 'meter')} read in the last hour` : 'no meter read in the last hour' }),
      kpi({ label: 'Meters reporting', value: `${fmtNum(m.read_24h)} / ${fmtNum(m.enabled)}`, ic: 'radio', href: '#/meters',
        tone: !m.enabled ? '' : m.read_24h === m.enabled ? 'good' : m.read_24h >= 0.8 * m.enabled ? 'warn' : 'bad',
        sub: 'read in the last 24 hours' }),
      kpi({ label: 'Open alarms', value: fmtNum(ev.open_errors + ev.open_warnings), ic: 'alert', href: '#/events',
        tone: ev.open_errors ? 'bad' : ev.open_warnings ? 'warn' : 'good',
        sub: ev.open_errors + ev.open_warnings ? `on ${plural(ev.open_meters, 'meter')}` : 'nothing needs attention' }));

    const seg = h('div', { class: 'seg sm', role: 'group', 'aria-label': 'Days shown' }, DAY_SPANS.map(([k, label]) =>
      h('button', { type: 'button', 'aria-pressed': String(k === span), onclick: () => { span = k; setPref('dash_energy_days', k); draw(); } }, label)));
    const dayItems = days.map(d => ({ label: d.date.slice(8, 10) + ' ' + MONTHS[Number(d.date.slice(5, 7)) - 1],
      full: `${weekday(d.date)} ${d.date} · ${plural(d.meters, 'meter')}`, v: d.kwh || 0, cls: d.kwh === null ? 'm-none' : 'm-accent' }));
    const dayTotal = days.reduce((a, d) => a + (d.kwh || 0), 0);
    const daysCard = card('Energy per day', `All meters, kWh import · ${kwh(dayTotal)} kWh in ${days.length} days`,
      days.some(d => d.kwh !== null) ? columnChart(dayItems, 'Energy', 'kWh')
        : empty('No daily energy yet.', 'It appears once meters have two midnight snapshots one day apart.', 'chart'), seg, 'span-8');

    const freshCard = card('How fresh is the data?', 'Enabled meters by their last read', h('div', {},
      splitBar([['m-good', 'Read in 24 h', m.read_24h, '#/meters'], ['m-warn', 'Older', stale, '#/meters'],
        ['m-none', 'Never read', m.read_never, '#/meters']]),
      h('h3', { class: 'sub-h' }, 'Link to the meters now'),
      splitBar([['m-good', 'Online', m.online, '#/meters?online=true'], ['m-bad', 'Offline', m.offline, '#/meters?online=false'],
        ['m-none', 'Unknown', m.link_unknown, null]])), null, 'span-4');

    const months = en.months;
    const monthItems = months.map(x => ({ label: MONTHS[Number(x.month.slice(5, 7)) - 1], v: x.kwh || 0,
      full: `${MONTHS[Number(x.month.slice(5, 7)) - 1]} ${x.month.slice(0, 4)}${x.open ? ' (so far)' : ''} · ${plural(x.meters, 'meter')}`,
      cls: x.open ? 'm-none' : 'm-accent' }));
    const monthCard = card('Energy per month', 'All meters, kWh import, from the billing registers',
      months.some(x => x.kwh !== null) ? h('div', {}, legend([['m-accent', 'Closed month'], ['m-none', 'This month so far']]),
        columnChart(monthItems, 'Energy', 'kWh'))
        : empty('No billing data yet.', 'It appears after billing profile reads.', 'chart'), null, 'span-12');

    body.replaceChildren(kpis, h('div', { class: 'dash-grid' }, attentionCard(att), daysCard, freshCard, monthCard));
  }
  const first = () => load().catch(e => { if (e.status !== 401) body.replaceChildren(errorState(e.message, first)); });
  first();
  live(() => load());
  return h('div', {},
    pageHead('Energy overview', { sub: 'How much energy the meters measured, and how fresh their data is.', actions: [updated] }),
    body);
}
// meters that need a look, worst first: one row per meter, its issues as badges
function attentionCard(att) {
  const n = att.total;
  const sub = n ? `${plural(n, 'enabled meter')} with an open alarm, a meter condition, a failed or old read, or an offline link`
    : 'Every enabled meter was read in the last 24 hours, with no open alarm.';
  const body = n ? table([
    ['Meter', m => h('a', { href: '#/meters/' + enc(m.serial), class: 'mono' }, m.serial)],
    ['Location', m => m.location || h('span', { class: 'muted' }, '—')],
    ['Issues', m => h('span', { class: 'issues' }, m.issues.map(i => badge(i.text, i.severity)))],
    ['Alarms', m => m.open_errors + m.open_warnings
      ? h('a', { href: '#/events' + qs({ serial: m.serial }) }, String(m.open_errors + m.open_warnings)) : '0', 'num'],
    ['Link', m => onlinePill(m.online)],
    ['Last read', m => freshBadge(m.last_read_at)],
    ['Last error', m => m.last_error ? h('span', { class: 'muted small clip', title: m.last_error }, m.last_error) : '', 'wrap'],
  ], att.items, '', { rowClass: m => 'row-' + m.severity })
    : h('div', { class: 'all-good' }, icon('check', 'sm'), 'Nothing needs attention.');
  const foot = n > att.items.length ? h('div', { class: 'list-foot' }, `Showing the worst ${att.items.length} of ${n}.`) : null;
  return card('Meters needing attention', sub, h('div', {}, body, foot),
    n ? h('a', { class: 'button sm', href: '#/events' }, 'Alarm centre') : null, 'span-12');
}
function weekday(isoDate) { return ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][new Date(isoDate + 'T12:00:00Z').getUTCDay()]; }
function dayTrend(cur, prev) {
  if (!prev) return null;
  const pct = Math.round(100 * (cur - prev) / prev);
  if (pct === 0) return h('span', { class: 'trend' }, '= same as the day before');
  return h('span', { class: 'trend' }, (pct > 0 ? '▲ ' : '▼ ') + Math.abs(pct) + ' % vs the day before');
}

// ------------------------------------------------------------------ meters: a table (or cards)
const METER_SORT_KEYS = ['serial', 'location', 'energy_kwh', 'kvah', 'power_kw', 'md_kw', 'open_alarms', 'last_read_at'];
async function viewMeterList() {
  // filters and sort: from the link (#/meters?online=false) or else as left on the last visit
  const saved = routeQuery.toString() ? routeQuery : new URLSearchParams(pref('dash_meter_filter', ''));
  const search = h('input', { type: 'search', placeholder: 'Serial starts with…', value: saved.get('q') || '',
    'aria-label': 'Search serial' });
  const online = select([['', 'Any link state'], ['true', 'Online'], ['false', 'Offline']], saved.get('online') || '');
  const alarms = select([['', 'Any'], ['true', 'With open alarms'], ['false', 'No open alarms']], saved.get('alarms') || '');
  const stale = select([['', 'Any'], ['false', 'Read in 24 h'], ['true', 'Not read in 24 h']], saved.get('stale') || '');
  const st = { sort: METER_SORT_KEYS.includes(saved.get('sort')) ? saved.get('sort') : 'serial',
    dir: saved.get('dir') === 'desc' ? 'desc' : 'asc' };
  let mode = pref('dash_meter_view', 'table');
  const params = () => ({ q: search.value.trim(), online: online.value, alarms: alarms.value, stale: stale.value,
    sort: st.sort === 'serial' ? '' : st.sort, dir: st.dir === 'asc' ? '' : st.dir });
  const wrap = h('div');
  const modeSeg = h('div', { class: 'seg sm', role: 'group', 'aria-label': 'Show as' });
  const drawSeg = () => modeSeg.replaceChildren(...[['table', 'Table'], ['cards', 'Cards']].map(([k, label]) =>
    h('button', { type: 'button', 'aria-pressed': String(k === mode),
      onclick: () => { mode = k; setPref('dash_meter_view', k); drawSeg(); refresh(); } }, label)));
  drawSeg();
  const sortHead = (label, key, firstDir = 'desc', title = null) => {
    const on = st.sort === key;
    return h('button', { type: 'button', class: 'th-sort' + (on ? ' on' : ''),
      title: (title ? title + '. ' : '') + (on ? `Sorted ${st.dir === 'asc' ? 'ascending' : 'descending'}: click to reverse`
        : 'Sort by ' + label),
      onclick: () => {
        if (on) st.dir = st.dir === 'asc' ? 'desc' : 'asc';
        else { st.sort = key; st.dir = firstDir; }
        refresh();
      } }, label, h('span', { class: 'arrow', 'aria-hidden': 'true' }, on ? (st.dir === 'asc' ? '↑' : '↓') : '↕'));
  };
  const n2 = v => (v === null || v === undefined) ? '—' : nfk2.format(v);
  const n1 = v => (v === null || v === undefined) ? '—' : nfk.format(v);
  const three = (a, b, c) => [a, b, c].every(v => v === null || v === undefined) ? h('span', { class: 'muted' }, '—')
    : h('span', { class: 'ryb' }, [a, b, c].map((v, i) => h('span', { class: ['ph-r', 'ph-y', 'ph-b'][i] }, n1(v))));
  const columns = () => [
    [sortHead('Meter', 'serial', 'asc'), m => h('a', { href: '#/meters/' + enc(m.serial), class: 'mono strong' }, m.serial)],
    [sortHead('Location', 'location', 'asc'), m => m.location ? h('span', { class: 'clip', title: m.location }, m.location)
      : h('span', { class: 'muted' }, '—')],
    [sortHead('kWh', 'energy_kwh', 'desc', 'Active energy import'), m => n1(m.energy_kwh), 'num'],
    [sortHead('kVAh', 'kvah', 'desc', 'Apparent energy import'), m => n1(m.kvah), 'num'],
    [sortHead('kW', 'power_kw', 'desc', 'Active power, last read'), m => n2(m.power_kw), 'num'],
    [sortHead('MD kW', 'md_kw', 'desc', 'Maximum demand this billing month'), m => n2(m.md_kw), 'num'],
    [h('span', { title: 'Power factor, last read' }, 'PF'), m => n2(m.pf), 'num'],
    [h('span', { title: 'Phase voltage R / Y / B' }, 'V  R / Y / B'), m => three(m.v_r, m.v_y, m.v_b), 'num'],
    [h('span', { title: 'Phase current R / Y / B' }, 'A  R / Y / B'), m => three(m.i_r, m.i_y, m.i_b), 'num'],
    [sortHead('Alarms', 'open_alarms', 'desc', 'Open (not acknowledged) error and warning events'), m => m.open_alarms
      ? h('a', { href: '#/events' + qs({ serial: m.serial }), class: 'warn-text' }, String(m.open_alarms)) : '0', 'num'],
    ['Link', m => onlinePill(m.online)],
    [sortHead('Last read', 'last_read_at', 'desc'), m => freshBadge(m.last_read_at)],
  ];
  const rowClass = m => (m.online === false || m.read_status === 'error') ? 'row-bad'
    : (m.open_alarms || m.read_status === 'partial' || !m.last_read_at
      || Date.now() - Date.parse(m.last_read_at) > 86400000) ? 'row-warn' : null;
  function refresh() {
    const p = params();
    history.replaceState(null, '', '#/meters' + qs(p));
    setPref('dash_meter_filter', qs(p).replace(/^\?/, ''));
    wrap.replaceChildren(mode === 'table' ? h('div', { class: 'units' }, pagedList('/meters', { ...p, values: true }, columns(),
      'No meters match.', { rowClass })) : meterCards(p));
  }
  let t = null;
  search.addEventListener('input', () => { clearTimeout(t); t = setTimeout(refresh, 300); });
  cleanups.push(() => clearTimeout(t));
  [online, alarms, stale].forEach(x => x.addEventListener('change', refresh));
  const reset = h('button', { type: 'button', class: 'link', onclick: () => {
    search.value = ''; online.value = ''; alarms.value = ''; stale.value = ''; st.sort = 'serial'; st.dir = 'asc'; refresh();
  } }, 'Reset');
  refresh();
  return h('div', {},
    pageHead('Meters', { sub: 'Last values read from each meter. Click a column title to sort; open a meter for its details.' }),
    h('div', { class: 'panel toolbar' },
      h('label', { class: 'field search-field' }, 'Search', h('span', { class: 'input-icon' }, icon('search', 'sm'), search)),
      field('Link', online), field('Alarms', alarms), field('Data', stale),
      h('div', { class: 'field' }, 'Show as', modeSeg), h('div', { class: 'toolbar-end' }, reset)),
    wrap);
}

function meterCards(params) {
  const grid = h('div', { class: 'mcards' });
  const wrap = h('div', {}, skeleton());
  const more = h('button', { type: 'button', hidden: true }, 'Show more meters');
  const count = h('span', { class: 'muted small' });
  const box = msgBox();
  let next = null, n = 0;
  async function load() {
    const d = await api('GET', '/meters' + qs({ ...params, values: true, limit: 48, cursor: next }));
    next = d.next;
    n += d.items.length;
    grid.append(...d.items.map(meterCard));
    wrap.replaceChildren(n ? grid : empty('No meters match.', 'Change the search or the link filter.', 'meter'));
    count.textContent = n ? `Showing ${n}${next ? '+' : ''} meters` : '';
    more.hidden = !next;
  }
  more.addEventListener('click', () => run(more, box, load));
  const first = () => load().catch(e => { if (e.status !== 401) wrap.replaceChildren(errorState(e.message, first)); });
  first();
  return h('div', {}, wrap, h('div', { class: 'list-foot' }, count, more), box);
}
function meterCard(m) {
  return h('a', { class: 'mcard', href: '#/meters/' + enc(m.serial) },
    h('div', { class: 'mcard-head' }, h('span', { class: 'mcard-serial mono' }, m.serial), onlinePill(m.online)),
    h('div', { class: 'mcard-where muted small' }, m.location || 'No location set', ' · ', m.model),
    h('div', { class: 'mcard-vals' },
      h('div', {}, h('span', { class: 'mcard-label' }, 'Energy'),
        h('span', { class: 'mcard-num' }, m.energy_kwh === null ? '—' : nfk.format(m.energy_kwh), h('span', { class: 'unit' }, ' kWh'))),
      h('div', {}, h('span', { class: 'mcard-label' }, 'Power'),
        h('span', { class: 'mcard-num' }, m.power_kw === null ? '—' : nfk2.format(m.power_kw), h('span', { class: 'unit' }, ' kW')))),
    h('div', { class: 'mcard-foot' }, freshBadge(m.last_read_at),
      m.read_status === 'error' ? badge('last read failed', 'bad') : m.read_status === 'partial' ? badge('last read partial', 'warn') : null));
}

// ------------------------------------------------------------------ meter tab: now
// the instant values at a glance: tiles, one row per phase, then every stored value
const NOW_TILES = [
  ['1.0.1.8.0.255', 'Energy import', 'kWh', 'meter'], ['1.0.1.7.0.255', 'Active power', 'kW', 'activity'],
  ['1.0.9.7.0.255', 'Apparent power', 'kVA', 'chart'], ['1.0.13.7.0.255', 'Power factor', '', 'pie'],
  ['1.0.14.7.0.255', 'Frequency', 'Hz', 'radio'], ['1.0.1.6.0.255', 'Max demand (month)', 'kW', 'bars'],
];
const PHASE_ROWS = [['R', 'ph-r', 32, 31, 33], ['Y', 'ph-y', 52, 51, 53], ['B', 'ph-b', 72, 71, 73]];
async function meterNow(ctx) {
  const by = new Map(ctx.m.latest_readings.map(r => [r.obis, r]));
  if (!by.size) {
    return empty('No readings yet.', can('operator') ? 'Queue an instant values read with "Read now" above.'
      : 'Values appear after the first instant read.');
  }
  const val = (obis, unit) => {
    const r = by.get(obis);
    if (!r || typeof r.value !== 'number') return null;
    const [v, u] = unit && KILO[r.unit] === unit ? [r.value / 1000, unit] : [r.value, r.unit || ''];
    return { v, u: unit || u, ts: r.ts };
  };
  const newest = ctx.m.latest_readings.reduce((a, r) => (r.ts > a ? r.ts : a), '');
  const tiles = NOW_TILES.map(([obis, label, unit, ic]) => {
    const x = val(obis, unit);
    if (!x) return null;
    return kpi({ label, ic, value: h('span', {}, (obis === '1.0.1.8.0.255' ? nfk : nfk2).format(x.v), x.u ? h('span', { class: 'kpi-unit' }, ' ' + x.u) : null),
      title: obis + ' · read ' + fmtTime(x.ts) });
  }).filter(Boolean);
  const cell = (obis, unit) => { const x = val(obis, unit); return x ? nfk2.format(x.v) + (x.u ? ' ' + x.u : '') : '—'; };
  const phases = PHASE_ROWS.filter(([, , v, i]) => by.has(`1.0.${v}.7.0.255`) || by.has(`1.0.${i}.7.0.255`));
  const phaseTbl = phases.length ? h('section', { class: 'panel' }, h('div', { class: 'card-head' },
    h('div', {}, h('h2', {}, 'Per phase'), h('div', { class: 'muted small' }, 'Voltage, current and power factor of each phase'))),
  h('div', { class: 'phase-rows' }, phases.map(([name, cls, v, i, pf]) => h('div', { class: 'phase-row ' + cls },
    h('span', { class: 'phase-name' }, h('span', { class: 'ph-dot' }), name + ' phase'),
    h('span', {}, h('span', { class: 'muted small' }, 'Voltage '), h('b', {}, cell(`1.0.${v}.7.0.255`))),
    h('span', {}, h('span', { class: 'muted small' }, 'Current '), h('b', {}, cell(`1.0.${i}.7.0.255`))),
    h('span', {}, h('span', { class: 'muted small' }, 'PF '), h('b', {}, cell(`1.0.${pf}.7.0.255`))))))) : null;

  const recent = h('div', {}, skeleton());
  api('GET', `/meters/${enc(ctx.serial)}/daily` + qs({ limit: 15 })).then(d => {
    const rows = d.items.slice().reverse();
    const dl = dayDeltas(rows, '1.0.1.8.0.255');
    recent.replaceChildren(dl.length ? columnChart(dl.map(x => ({ label: x.prev.ts.slice(8, 10) + ' ' + MONTHS[Number(x.prev.ts.slice(5, 7)) - 1],
      full: `${weekday(x.prev.ts.slice(0, 10))} ${x.prev.ts.slice(0, 10)}`, v: x.v })), 'Energy', dl[0].unit)
      : empty('No daily energy yet.', 'Needs two midnight snapshots one day apart (a daily profile read).', 'calendar'));
  }).catch(e => { if (e.status !== 401) recent.replaceChildren(errorState(e.message)); });
  const regs = h('div', {}, skeleton());
  Promise.all([api('GET', `/meters/${enc(ctx.serial)}/billing/current`),
    api('GET', `/meters/${enc(ctx.serial)}/billing` + qs({ limit: 1 }))]).then(([cur, hist]) => {
    regs.replaceChildren(registerPanels(ctx, by, cur.current, hist.items[0] || null));
  }).catch(e => { if (e.status !== 401) regs.replaceChildren(errorState(e.message)); });
  const allVals = h('details', { class: 'all-vals' }, h('summary', {}, 'All stored values of this meter'));
  allVals.addEventListener('toggle', () => { if (allVals.open && allVals.childElementCount === 1) allVals.append(meterInstant(ctx)); });

  return h('div', {},
    h('div', { class: 'now-head' }, h('span', {}, 'Values as last read: '), freshBadge(newest || null),
      h('span', { class: 'muted small' }, newest ? ' (' + fmtTime(newest) + ', network time)' : '')),
    tiles.length ? h('div', { class: 'kpis' }, tiles) : null,
    phaseTbl,
    lastEventsPanel(ctx),
    regs,
    h('section', { class: 'panel' }, h('div', { class: 'card-head' },
      h('div', {}, h('h2', {}, 'Energy per day'), h('div', { class: 'muted small' }, 'Last two weeks, kWh import')),
      h('button', { type: 'button', class: 'sm', onclick: () => ctx.show('daily') }, 'All days')), recent),
    allVals);
}

// --- meter tab "now": the newest entry of each meter event log (IS 15959). The HES checks the
// logs' 0.0.96.11.x times with every instant read and reads a log only when it has new entries.
function lastEventsPanel(ctx) {
  const items = ctx.m.last_events || [];
  if (!items.length) return null;
  const checked = items.reduce((a, x) => (x.checked_at && x.checked_at > a ? x.checked_at : a), '');
  const none = x => x.code === null || x.code === undefined;
  const open = x => x.action === 'occurred' && (x.alarm === 'error' || x.alarm === 'warning');
  const evCell = x => {
    if (none(x)) return h('span', { class: 'muted' }, 'No event yet');
    const st = !x.action ? null : x.action === 'restored' ? badge('Restored', 'ok')
      : badge('Occurred', x.alarm === 'error' ? 'bad' : x.alarm === 'warning' ? 'warn' : 'info');
    return h('span', {}, x.name || 'code ' + x.code, st ? ' ' : null, st);
  };
  const status = x => x.pending ? badge('New events, read pending', 'warn')
    : h('span', { class: 'muted small' }, x.read_at ? 'read ' + fmtTime(x.read_at) : 'not read yet');
  return h('section', { class: 'panel' }, h('div', { class: 'card-head' },
    h('div', {}, h('h2', {}, 'Last event per category'),
      h('div', { class: 'muted small' }, 'Newest entry of each meter event log (meter time) · ' +
        (checked ? 'last checked ' + fmtTime(checked) : 'checked with every instant read')))),
  table([
    ['Category', x => h('span', { title: x.log }, catLabel(x.category))],
    ['Last event', evCell, 'wrap'],
    ['Code', x => none(x) ? '—' : h('span', { class: 'mono' }, x.code), 'num'],
    ['Meter time', x => x.ts ? fmtTime(x.ts) : '—'],
    ['Status', status],
    ['', x => h('a', { href: '#/meters/' + enc(ctx.serial) + '/log' + qs({ log: x.log }), class: 'small' }, 'All events')],
  ], items, '', { rowClass: x => open(x) ? (x.alarm === 'error' ? 'row-bad' : 'row-warn') : null }));
}

// --- meter tab "now": energy registers, maximum demand and TOD zones. by: the latest reading of
// each OBIS; cur: the open billing period's running values (null before a billing read); last:
// the newest closed billing period (null: none). "This month" = now minus the last billing date.
const REGISTERS = [['1.0.1.8.0.255', 'Active energy import'], ['1.0.9.8.0.255', 'Apparent energy import'],
  ['1.0.5.8.0.255', 'Reactive energy, lag (Q1)'], ['1.0.8.8.0.255', 'Reactive energy, lead (Q4)']];
const MD_REGS = [['1.0.1.6.0.255', 'Active (kW)'], ['1.0.9.6.0.255', 'Apparent (kVA)']];
const mdTime = t => (t && !/^(19|20)00-/.test(t)) ? t : null;  // the meter's 2000-01-01: no demand yet
function registerPanels(ctx, by, cur, last) {
  const fmt = (v, u) => v === null || v === undefined ? '—' : nf2.format(v) + (u ? ' ' + u : '');
  const regOf = (row, k) => row && typeof row.vals?.[k] === 'number' ? dispVal(row.vals[k], row.units?.[k]) : null;
  const nowOf = k => {
    const r = by.get(k);
    if (r && typeof r.value === 'number') return [...dispVal(r.value, r.unit), r.ts];
    const c = regOf(cur, k);
    return c ? [...c, cur.received_at] : null;
  };
  const since = (a, b) => a && b && a[1] === b[1] && a[0] >= b[0] ? [a[0] - b[0], a[1]] : null;
  const lastLabel = last ? `${periodLabel(last.ts)}, billing date ${fmtTime(last.ts)}` : 'no closed billing period stored';

  const regTable = table([
    ['Register', r => h('span', { title: r[0] }, r[1])],
    ['Now', r => { const x = nowOf(r[0]); return x ? fmt(x[0], x[1]) : '—'; }, 'num'],
    ['This month', r => { const x = since(nowOf(r[0]), regOf(last, r[0])); return x ? fmt(x[0], x[1]) : '—'; }, 'num'],
    ['At last billing date', r => { const x = regOf(last, r[0]); return x ? fmt(x[0], x[1]) : '—'; }, 'num'],
  ], REGISTERS.filter(r => nowOf(r[0]) || regOf(last, r[0])), 'No energy register read yet.');

  const mdCell = (row, k, fallback) => {
    const x = regOf(row, k) || fallback;
    if (!x) return '—';
    const t = mdTime(row?.vals?.[k + ':5']);
    return h('span', {}, fmt(x[0], x[1]), h('span', { class: 'reg-time' }, t ? 'at ' + fmtTime(t) : row ? 'no demand yet' : ''));
  };
  const mdTable = table([
    ['Demand', r => r[1]],
    ['This month', r => { const x = by.get(r[0]); return mdCell(cur, r[0], x && typeof x.value === 'number' ? dispVal(x.value, x.unit) : null); }, 'num'],
    ['Last month', r => mdCell(last, r[0], null), 'num'],
  ], MD_REGS, '');

  const left = h('section', { class: 'panel' }, h('div', { class: 'card-head' }, h('div', {}, h('h2', {}, 'Energy registers'),
    h('div', { class: 'muted small' }, 'Cumulative registers; this month = now minus the last billing date'))), regTable);
  const right = h('section', { class: 'panel' }, h('div', { class: 'card-head' }, h('div', {}, h('h2', {}, 'Maximum demand'),
    h('div', { class: 'muted small' }, 'Highest demand of the billing month and when it happened (meter time)'))), mdTable);

  // TOD zones: zone n = 1.0.1.8.n.255 (kWh), 1.0.9.8.n (kVAh), 1.0.1.6.n (MD kW)
  const hours = ctx.m.tariff?.zone_hours || {};
  const zones = [1, 2, 3, 4, 5, 6, 7, 8].map(z => {
    const k = `1.0.1.8.${z}.255`, kv = `1.0.9.8.${z}.255`, md = `1.0.1.6.${z}.255`;
    const e = since(regOf(cur, k), regOf(last, k)), a = since(regOf(cur, kv), regOf(last, kv));
    return { z, hours: hours[z] || null, kwh: e, kvah: a, md: regOf(cur, md), mdAt: mdTime(cur?.vals?.[md + ':5']), total: regOf(cur, k) };
  }).filter(x => x.total && (x.hours || x.total[0] > 0));
  let tod;
  if (!cur) {
    tod = empty('No billing read yet.', 'Energy per tariff zone appears after a billing profile read.', 'chart');
  } else if (!zones.length) {
    tod = empty('This meter reports no tariff zone registers.', '', 'chart');
  } else {
    const sum = zones.reduce((s, x) => s + (x.kwh ? x.kwh[0] : 0), 0);
    tod = h('div', {},
      sum > 0 ? h('div', { class: 'zone-share', 'aria-hidden': 'true' }, zones.filter(x => x.kwh && x.kwh[0] > 0).map(x =>
        h('span', { class: 'zone-seg zone-' + x.z, title: `Zone ${x.z}: ${Math.round(100 * x.kwh[0] / sum)} %`,
          'data-grow': x.kwh[0] }))) : null,
      table([
        ['Zone', x => h('span', { class: 'zone-name' }, h('span', { class: 'sw zone-' + x.z }), 'Zone ' + x.z)],
        ['Hours', x => x.hours || h('span', { class: 'muted' }, '—')],
        ['kWh this month', x => x.kwh ? nf2.format(x.kwh[0]) : '—', 'num'],
        ['Share', x => x.kwh && sum > 0 ? Math.round(100 * x.kwh[0] / sum) + ' %' : '—', 'num'],
        ['kVAh this month', x => x.kvah ? nf2.format(x.kvah[0]) : '—', 'num'],
        ['MD kW', x => x.md ? h('span', {}, fmt(x.md[0], ''), h('span', { class: 'reg-time' }, x.mdAt ? 'at ' + fmtTime(x.mdAt) : 'no demand yet')) : '—', 'num'],
        ['Register now', x => fmt(x.total[0], x.total[1]), 'num'],
      ], zones, ''));
  }
  const todPanel = h('section', { class: 'panel' }, h('div', { class: 'card-head' }, h('div', {}, h('h2', {}, 'Energy per tariff zone (TOD), this month'),
    h('div', { class: 'muted small' }, cur ? `As of the last billing read ${fmtTime(cur.received_at)} · since ${lastLabel}` : ''))), tod);
  const out = h('div', {}, h('div', { class: 'grid-2' }, left, right), todPanel);
  // segment widths: flex-grow from the zone's energy (no inline style attribute: the page CSP blocks it)
  out.querySelectorAll('.zone-share > span').forEach(sp => { sp.style.flexGrow = sp.dataset.grow; });
  return out;
}

// --- meter tab: name plate, tariff and clock (read-only)
async function meterAbout(ctx) {
  return h('div', {}, nameplatePanel(ctx), tariffPanel(ctx), await clockPanel(ctx));
}
