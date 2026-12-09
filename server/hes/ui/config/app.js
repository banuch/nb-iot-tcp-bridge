// Wintek HES - Device Configuration: meters, boards, models, groups, reads, schedules,
// the command queue and the audit log. Shared code: ../common/core.js and ../common/meter.js.
'use strict';

const APP = {
  id: 'config', name: 'HES Configuration', sub: 'Meters, boards and reads', home: '#/dashboard',
  NAV: [
    ['Overview', [
      ['dashboard', 'Operations overview', 'dashboard', '#/dashboard', 'viewer'],
      ['events', 'Alarm centre', 'alert', '#/events', 'viewer'],
    ]],
    ['Devices', [
      ['meters', 'Meter inventory', 'meter', '#/meters', 'viewer'],
      ['devices', 'Boards (modems)', 'modem', '#/devices', 'admin'],
      ['groups', 'Meter groups', 'groups', '#/groups', 'viewer'],
      ['models', 'Meter models', 'factory', '#/models', 'viewer'],
    ]],
    ['Reading', [
      ['on-demand', 'Read now', 'play', '#/reads', 'operator'],
      ['schedules', 'Schedules', 'clock', '#/schedules', 'viewer'],
      ['jobs', 'Command queue', 'queue', '#/jobs', 'viewer'],
      ['failed', 'Failed reads', 'failed', '#/failed', 'viewer'],
      ['sessions', 'Communication sessions', 'radio', '#/sessions', 'operator'],
    ]],
    ['Administration', [
      ['obis', 'OBIS names', 'code', '#/names', 'viewer'],
      ['users', 'Users', 'users', '#/users', 'admin'],
      ['audit', 'Audit log', 'scroll', '#/audit', 'admin'],
    ]],
  ],
  // [pattern, view, nav id, crumb from the match]
  ROUTES: [
    [/^#\/dashboard\/?$/, () => viewDashboard(), 'dashboard'],
    [/^#\/meters\/?$/, () => viewMeters(), 'meters'],
    [/^#\/meters\/new$/, () => viewMeterNew(), 'meters', () => 'Add meter'],
    [/^#\/meters\/([^/]+)(?:\/([a-z]+))?$/, (s, t) => viewMeter(s, t), 'meters', s => s],
    [/^#\/groups\/?$/, () => viewGroups(), 'groups'],
    [/^#\/groups\/([^/]+)$/, n => viewGroup(n), 'groups', s => s],
    [/^#\/schedules\/?$/, () => viewSchedules(), 'schedules'],
    [/^#\/schedules\/new$/, () => viewSchedule(null), 'schedules', () => 'Add schedule'],
    [/^#\/schedules\/([^/]+)$/, n => viewSchedule(n), 'schedules', s => s],
    [/^#\/models\/?$/, () => viewModels(), 'models'],
    [/^#\/models\/([^/]+)$/, n => viewModel(n), 'models', s => s],
    [/^#\/devices\/?$/, () => viewDevices(), 'devices'],
    [/^#\/audit\/?$/, () => viewAudit(), 'audit'],
    [/^#\/users\/?$/, () => viewUsers(), 'users'],
    [/^#\/names\/?$/, () => viewNames(), 'obis'],
    [/^#\/reads\/?$/, () => viewReads(), 'on-demand'],
    [/^#\/reads\/([0-9a-f-]{36})$/, id => viewBatch(id), 'on-demand', id => 'Batch ' + id.slice(0, 8)],
    [/^#\/jobs\/?$/, () => viewJobs(), 'jobs'],
    [/^#\/failed\/?$/, () => viewJobs({ status: 'failed' }), 'failed'],
    [/^#\/events\/?$/, () => viewEvents(), 'events'],
    [/^#\/sessions\/?$/, () => viewSessions(), 'sessions'],
    [/^#\/sessions\/([^/]+)\/([0-9a-f-]{36})$/, (s, v) => viewSession(s, v), 'sessions', (sn, v) => sn + ' · ' + v.slice(0, 8)],
  ],
  METER_TABS: [
    ['overview', 'Overview', 'viewer'], ['settings', 'DLMS settings', 'viewer'], ['events', 'HES events', 'viewer'],
    ['jobs', 'Jobs', 'viewer'], ['comms', 'Communication', 'operator'], ['activity', 'Activity', 'admin'],
  ],
  METER_TAB_VIEWS: {
    overview: c => meterOverview(c), settings: c => meterSettings(c), events: c => meterEvents(c),
    jobs: c => meterJobs(c), comms: c => meterComms(c), activity: c => meterActivity(c),
  },
  meterActions: ctx => h('a', { class: 'button', href: appUrl('dashboard', '#/meters/' + enc(ctx.serial)) },
    icon('chart', 'sm'), 'Meter data'),
};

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

// ------------------------------------------------------------------ users
const ROLE_OPTIONS = [['viewer', 'Viewer: reads only'], ['operator', 'Operator: also queues reads, edits meters'],
  ['admin', 'Admin: everything, users included']];
function userState(u) {
  if (!u.enabled) return badge('Disabled', 'plain');
  if (u.locked_until) return badge('Locked', 'bad');
  if (u.must_change_password) return badge('Must change password', 'warn');
  return badge('Active', 'ok');
}
async function viewUsers() {
  if (!can('admin')) return empty('Users need the admin role.', '', 'lock');
  const data = await api('GET', '/users?limit=10000');
  const editWrap = h('div');
  const box = msgBox();
  async function patch(u, body, done) {
    const r = await api('PATCH', '/users/' + enc(u.username), body);
    route();
    toast(done + (r.sessions_ended ? ` ${plural(r.sessions_ended, 'sign-in')} ended.` : ''), 'ok');
  }
  function edit(u) {
    const self = u.username === me.name;
    const role = select(ROLE_OPTIONS, u.role);
    const dname = h('input', { value: u.display_name || '', maxlength: 100 });
    const pw = h('input', { type: 'password', autocomplete: 'new-password', placeholder: 'leave empty to keep', minlength: 10 });
    const enabled = checkbox('Can sign in', u.enabled, { disabled: self });
    const ebox = msgBox();
    const save = h('button', { type: 'submit', class: 'primary' }, 'Save');
    editWrap.replaceChildren(h('form', { class: 'panel', onsubmit: e => {
      e.preventDefault();
      run(save, ebox, async () => {
        const body = {};
        if (role.value !== u.role) body.role = role.value;
        if (dname.value.trim() !== (u.display_name || '')) body.display_name = dname.value.trim();
        if (pw.value) body.password = pw.value;
        if (enabled[1].checked !== u.enabled) body.enabled = enabled[1].checked;
        if (!Object.keys(body).length) { ebox.show('Nothing changed.', 'info'); return; }
        if (body.password && !await ask(`Reset the password of ${u.username}?`,
          'Their sign-ins end and they must choose a new password when they next sign in. Tell them the new one in person or by phone.',
          { ok: 'Reset password', danger: true })) return;
        if (body.enabled === false && !await ask(`Disable ${u.username}?`,
          'They are signed out at once and cannot sign in until enabled again. The account and its audit trail stay.',
          { ok: 'Disable user', danger: true })) return;
        if (body.role && self && !await ask('Change your own role?', 'You are signed out and sign in again with the new role.',
          { ok: 'Change role', danger: true })) return;
        await patch(u, body, `User ${u.username} saved.`);
      });
    } }, h('h2', {}, 'User ', u.username),
      h('div', { class: 'form-grid' }, field('Role', role), field('Name shown', dname),
        field('New password (reset, at least 10 characters)', pw)),
      h('div', { class: 'actions' }, enabled[0], save,
        h('button', { type: 'button', onclick: () => editWrap.replaceChildren() }, 'Cancel')), ebox,
      self ? h('p', { class: 'muted small' }, 'This is your account: change your own password with the key button in the header.') : null));
    editWrap.scrollIntoView({ behavior: 'smooth' });
  }
  async function showSessions(u) {
    const r = await api('GET', '/users/' + enc(u.username) + '/sessions?limit=20');
    editWrap.replaceChildren(h('div', { class: 'panel' }, h('h2', {}, 'Sign-ins of ', u.username),
      table([
        ['Signed in', x => fmtTime(x.created_at)], ['Last used', x => fmtTime(x.last_seen_at)],
        ['State', x => x.state === 'open' ? badge('open', 'ok') : badge(x.state, 'plain')],
        ['From', x => h('span', { class: 'mono' }, x.ip || '')], ['Browser', x => x.user_agent || '', 'wrap'],
      ], r.items, 'Never signed in.'),
      h('div', { class: 'actions' }, h('button', { type: 'button', onclick: () => editWrap.replaceChildren() }, 'Close'))));
    editWrap.scrollIntoView({ behavior: 'smooth' });
  }
  const list = table([
    ['User', u => h('span', { class: 'mono' }, u.username)], ['Name', u => u.display_name || ''],
    ['Role', u => badge(u.role, u.role === 'admin' ? 'info' : 'plain')], ['State', u => userState(u)],
    ['Last sign-in', u => u.last_login_at ? fmtTime(u.last_login_at) : h('span', { class: 'muted' }, 'never')],
    ['Open sign-ins', u => u.sessions, 'num'],
    ['Password set', u => fmtTime(u.password_changed_at)], ['Added by', u => u.created_by || ''],
    ['', u => {
      const btns = [h('button', { type: 'button', class: 'sm', onclick: () => edit(u) }, 'Edit'), ' ',
        h('button', { type: 'button', class: 'sm', onclick: () => run(null, box, () => showSessions(u)) }, 'Sign-ins')];
      if (u.locked_until) {
        const b = h('button', { type: 'button', class: 'sm', title: `Locked until ${fmtTime(u.locked_until)}` }, 'Unlock');
        b.onclick = () => run(b, box, () => patch(u, { unlock: true }, `User ${u.username} unlocked.`));
        btns.push(' ', b);
      }
      if (u.sessions && u.username !== me.name) {
        const b = h('button', { type: 'button', class: 'sm' }, 'Sign out');
        b.onclick = async () => {
          if (!await ask(`Sign ${u.username} out everywhere?`, 'Their open sign-ins end at once.', { ok: 'Sign out', danger: true })) return;
          run(b, box, async () => {
            const r = await api('POST', '/users/' + enc(u.username) + '/logout');
            route();
            toast(`${plural(r.sessions_ended, 'sign-in')} of ${u.username} ended.`, 'ok');
          });
        };
        btns.push(' ', b);
      }
      return h('span', {}, btns);
    }],
  ], data.items, 'No users yet.', { rowClass: u => u.enabled ? '' : 'muted' });

  const uname = h('input', { required: true, autocomplete: 'off', placeholder: 'e.g. ravi.k', pattern: '[A-Za-z0-9_.\\-]{1,64}',
    title: '1-64 of a-z 0-9 _ . -' });
  const dname = h('input', { maxlength: 100, placeholder: 'e.g. Ravi Kumar' });
  const role = select(ROLE_OPTIONS, 'viewer');
  const pw = h('input', { type: 'password', autocomplete: 'new-password', required: true, minlength: 10 });
  const abox = msgBox();
  const addBtn = h('button', { type: 'submit', class: 'primary' }, icon('plus', 'sm'), 'Add user');
  const addForm = h('form', { class: 'panel', onsubmit: e => {
    e.preventDefault();
    run(addBtn, abox, async () => {
      const body = { username: uname.value.trim(), role: role.value, password: pw.value };
      if (dname.value.trim()) body.display_name = dname.value.trim();
      const r = await api('POST', '/users', body);
      route();
      toast(`User ${r.username} added: they choose their own password when they first sign in.`, 'ok');
    });
  } }, h('h2', {}, 'Add user'),
    h('div', { class: 'form-grid' }, field('User name', uname), field('Name shown', dname), field('Role', role),
      field('First password (at least 10 characters)', pw)),
    h('div', { class: 'actions' }, addBtn), abox,
    h('p', { class: 'muted small' }, 'The user must change the first password when they sign in. Users are never deleted: disable one to stop them signing in.'));
  return h('div', {}, pageHead('Users', {
    sub: 'People who sign in to the HES pages with a user name and password. Five wrong passwords lock an account for 15 minutes. Scripts use API tokens (hes_cli.py add-token).' }),
    list, box, editWrap, addForm);
}

// ------------------------------------------------------------------ audit
function viewAudit() {
  if (!can('admin')) return empty('The audit log needs the admin role.', '', 'lock');
  const actor = h('input', { placeholder: 'user / token / OS user' });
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

