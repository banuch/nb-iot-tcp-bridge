// Wintek HES - Meter Data Dashboard: what the meters measured (instant values, energy,
// load profile, billing, the meters' own event logs) and the alarms. Read-only: changes
// are made in the configuration app. Shared code: ../common/core.js and ../common/meter.js.
'use strict';

const APP = {
  id: 'dashboard', name: 'HES Meter Data', sub: 'Readings, energy and alarms', home: '#/meters',
  NAV: [
    ['Meters', [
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
    [/^#\/meters\/?$/, () => viewMeterList(), 'meters'],
    [/^#\/meters\/([^/]+)(?:\/([a-z]+))?$/, (s, t) => viewMeter(s, t), 'meters', s => s],
    [/^#\/events\/?$/, () => viewEvents(), 'events'],
    [/^#\/billing\/?$/, () => viewBilling(), 'billing'],
    [/^#\/daily\/?$/, () => viewDaily(), 'daily-profile'],
    [/^#\/meter-log\/?$/, () => viewMeterLog(), 'meter-log'],
  ],
  METER_TABS: [
    ['instant', 'Now', 'viewer'], ['profile', 'Load profile', 'viewer'], ['daily', 'Daily energy', 'viewer'],
    ['billing', 'Billing', 'viewer'], ['log', 'Meter events', 'viewer'], ['events', 'Alarms', 'viewer'],
    ['about', 'Name plate', 'viewer'],
  ],
  METER_TAB_VIEWS: {
    instant: c => meterInstant(c), profile: c => meterProfile(c), daily: c => meterDaily(c),
    billing: c => meterBilling(c), log: c => meterLog(c), events: c => meterEvents(c), about: c => meterAbout(c),
  },
  meterActions: ctx => can('operator') ? h('a', { class: 'button', href: appUrl('config', '#/meters/' + enc(ctx.serial)) },
    icon('settings', 'sm'), 'Configure') : null,
};

// ------------------------------------------------------------------ meters (data view)
async function viewMeterList() {
  const search = h('input', { type: 'search', placeholder: 'Serial starts with…', value: routeQuery.get('q') || '',
    'aria-label': 'Search serial' });
  const online = select([['', 'Any link state'], ['true', 'Online'], ['false', 'Offline']], routeQuery.get('online') || '');
  const params = () => ({ q: search.value.trim(), online: online.value });
  const wrap = h('div');
  function refresh() {
    history.replaceState(null, '', '#/meters' + qs(params()));
    wrap.replaceChildren(pagedList('/meters', params(), [
      ['Meter', m => h('a', { href: '#/meters/' + enc(m.serial), class: 'mono' }, m.serial)],
      ['Location', m => m.location || h('span', { class: 'muted' }, '—')],
      ['Model', m => m.model],
      ['Link', m => onlinePill(m.online)],
      ['Last read', m => statusBadge(m.read_status)],
      ['Read at', m => fmtTime(m.last_read_at)],
    ], 'No meters match.'));
  }
  let t = null;
  search.addEventListener('input', () => { clearTimeout(t); t = setTimeout(refresh, 300); });
  cleanups.push(() => clearTimeout(t));
  online.addEventListener('change', refresh);
  refresh();
  return h('div', {},
    pageHead('Meters', { sub: 'Open a meter to see what it measured: values now, energy per day, load profile, billing and its events.' }),
    h('div', { class: 'panel toolbar' },
      h('label', { class: 'field search-field' }, 'Search', h('span', { class: 'input-icon' }, icon('search', 'sm'), search)),
      field('Link', online)),
    wrap);
}

// --- meter tab: name plate, tariff and clock (read-only)
async function meterAbout(ctx) {
  return h('div', {}, nameplatePanel(ctx), tariffPanel(ctx), await clockPanel(ctx));
}
