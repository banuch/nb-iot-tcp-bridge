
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
    const seg = h('span', { class: 'zone-seg ' + zoneCls(z.zone),
      onmousemove: e => showTip(e, `Zone ${z.zone}`, [[zoneCls(z.zone), 'Hours', `${z.from}–${z.to}`]]),
      onmouseleave: hideTip }, mins >= 90 ? 'Z' + z.zone : '');
    seg.style.flexGrow = String(mins);      // CSSOM, not a style attribute: the page's CSP blocks those
    return seg;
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
// energy per day: only between snapshots one day apart (a gap of days is no one day's energy)
const dayDeltas = (rows, key) => deltas(rows, key).filter(x => Math.abs(Date.parse(x.row.ts) - Date.parse(x.prev.ts) - 864e5) < 3 * 3600e3);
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
  const dl = dayDeltas(rows, main);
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
// a meter event row by the alarm of its code: error red, warning amber
const logRowClass = x => x.severity === 'error' ? 'row-bad' : x.severity === 'warning' ? 'row-warn' : null;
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
      ? 'An event logs read fetches every log of the meter\'s model (the events-weekly schedule does it once a week; each instant read checks for new entries and reads the logs that changed).'
      : 'Meter events appear after an event logs read.'), readBtn ? h('div', { class: 'actions' }, readBtn) : null);
  }
  const cat = select([['', 'All categories'], ...LOG_CATS], '');
  const lg = select([['', 'All logs'], ...LOG_OBIS], routeQuery.get('log') || '');   // ?log=: from the Now tab
  const listWrap = h('div');
  const params = () => ({ category: cat.value, log: lg.value });
  const refresh = () => listWrap.replaceChildren(pagedList(path, params(), LOG_COLUMNS, 'No meter events match.',
    { rowClass: logRowClass }));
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
      ...LOG_COLUMNS.slice(1)], 'No meter events match.', { rowClass: logRowClass }));
    loadSummary().catch(e => summary.replaceChildren(errorState(e.message, refresh)));
  }
  [cat, sev, group, serial, code].forEach(el => el.addEventListener('change', refresh));
  const bar = filterBar([['Category', cat], ['Alarm', sev], ['Code', code], ['Group', group], ['Meter', serial]], { onReset: refresh });
  refresh();
  live(loadSummary);
  return h('div', {},
    pageHead('Meter event log', { sub: 'What the meters recorded themselves (IS 15959 event logs): voltage and current conditions, ' +
      'power failures, tamper, configuration changes. New entries are read when an instant read finds them, every log once a day; times are the meters\' clocks.',
    actions: [rangeSeg(range, k => { range = k; refresh(); }), csvBtn(b => downloadCsv(b, '/logs', params(), 'meter-log.csv'))] }),
    summary, bar, list);
}

// --- fleet pages: one row per meter for a month (billing) or a day (daily)
function fleetPage({ title, sub, path, obis, keyParam, keyInput, columns, file, usedLabel }) {
  return async function () {
    const [groups, models] = await Promise.all([api('GET', '/groups?limit=10000'), api('GET', '/models?limit=10000')]);
    const rq = k => routeQuery.get(k) || '';
    const keyDefault = keyInput.value;   // this month / today
    if (rq(keyParam)) keyInput.value = rq(keyParam);
    const group = select([['', 'All groups'], ...groups.items.map(g => g.name)], rq('group'));
    const model = select([['', 'All models'], ...models.items.map(x => x.model)], rq('model'));
    const status = select([['', 'All meters'], ['false', 'With data'], ['true', 'Missing']], rq('missing'));
    const params = () => ({ [keyParam]: keyInput.value, group: group.value, model: model.value, missing: status.value });
    const listWrap = h('div');
    const totals = h('div', { class: 'totals' });
    const box = msgBox();
    // totals of the loaded rows: meters with data / missing, and the energy used
    function onRows(rows, more) {
      const withData = rows.filter(x => !x.missing), used = rows.filter(x => x.used_kwh !== null && x.used_kwh !== undefined);
      const sum = used.reduce((a, x) => a + x.used_kwh, 0);
      const item = (label, value, cls = '') => h('span', { class: 'total ' + cls }, h('span', { class: 'muted' }, label), h('b', {}, value));
      totals.replaceChildren(...[
        item(more ? 'Meters shown' : 'Meters', fmtNum(rows.length) + (more ? '+' : '')),
        item('With data', fmtNum(withData.length), 'ok'),
        item('Missing', fmtNum(rows.length - withData.length), rows.length - withData.length ? 'warn' : ''),
        item(usedLabel + ' (total)', used.length ? nf2.format(sum) + ' kWh' : '—'),
        used.length ? item('Average per meter', nf2.format(sum / used.length) + ' kWh') : null,
        more ? h('span', { class: 'muted small' }, 'Totals of the meters loaded so far: load more for all.') : null].filter(Boolean));
    }
    function refresh() {
      history.replaceState(null, '', location.hash.split('?')[0] + qs(params()));
      totals.replaceChildren();
      listWrap.replaceChildren(keyInput.value ? pagedList(path, params(), columns, 'No meters match these filters.',
        { onRows, rowClass: x => x.missing ? 'row-warn' : null }) : empty('Pick a ' + keyParam + '.'));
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
      filterBar([[keyParam === 'month' ? 'Billing month' : 'Day', keyInput, keyDefault], ['Group', group], ['Model', model],
        ['Data', status]], { onReset: refresh }),
      box, totals, listWrap);
  };
}
const fleetCols = (extra) => [
  ['Meter', x => h('a', { href: '#/meters/' + enc(x.serial) + '/' + extra.tab, class: 'mono' }, x.serial)],
  ['Model', x => x.model], ['Location', x => x.location || ''],
  [extra.when, x => x.missing ? badge('missing', 'warn') : fmtTime(x.ts)],
  ...extra.cols,
  ['Clock', x => x.time_src && x.time_src !== 'session' ? badge(x.time_src, TIME_SRC[x.time_src]?.[1] || '') : ''],
];
// energy between the row and the previous (billing) or next (daily) row of the meter, from the API
const usedCell = x => x.used_kwh === null || x.used_kwh === undefined ? h('span', { class: 'muted' }, '—')
  : h('span', { title: 'Between ' + fmtTime(x.used_from_ts) + ' and ' + fmtTime(x.ts) }, nf2.format(x.used_kwh));
// a maximum demand register with the time it happened under it (the meter's 2000-01-01: none yet)
function mdWithTime(row, key) {
  const v = fmtReg(row, key);
  if (!v) return '';
  const t = row.vals?.[key + ':5'];
  return h('span', {}, v, t && !/^(19|20)00-/.test(t) ? h('span', { class: 'reg-time' }, fmtTime(t)) : null);
}
function thisMonth() { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`; }
function today() { const d = new Date(); return `${thisMonth()}-${String(d.getDate()).padStart(2, '0')}`; }
function viewBilling() {
  return fleetPage({
    title: 'Billing data', path: '/billing', obis: BILLING_OBIS, keyParam: 'month', file: 'billing',
    sub: 'Each meter\'s billing row of the month: the period closed on that month\'s billing date (meter time).',
    keyInput: h('input', { type: 'month', value: thisMonth(), required: true }), usedLabel: 'kWh used in the period',
    columns: fleetCols({ tab: 'billing', when: 'Billing date', cols: [
      ['Period', x => x.missing ? '' : periodLabel(x.ts)],
      ['kWh used', usedCell, 'num'],
      ['kWh import', x => fmtReg(x, '1.0.1.8.0.255'), 'num'], ['kVAh import', x => fmtReg(x, '1.0.9.8.0.255'), 'num'],
      ['MD kW', x => mdWithTime(x, '1.0.1.6.0.255'), 'num'], ['MD kVA', x => mdWithTime(x, '1.0.9.6.0.255'), 'num'],
      ['Avg PF', x => fmtReg(x, '1.0.13.0.0.255'), 'num']] }),
  })();
}
function viewDaily() {
  return fleetPage({
    title: 'Daily load profile', path: '/daily', obis: DAILY_OBIS, keyParam: 'date', file: 'daily',
    sub: 'Each meter\'s daily snapshot (midnight, meter time) of the day.',
    keyInput: h('input', { type: 'date', value: today(), required: true }), usedLabel: 'kWh used that day',
    columns: fleetCols({ tab: 'daily', when: 'Snapshot', cols: [
      ['kWh used that day', usedCell, 'num'],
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
  return h('div', {}, filterBar([['Status', status, 'all'], ['Severity', sev], ['Kind', kind], ['From', from], ['To', to]],
    { end: [csvBtn(b => downloadCsv(b, '/events', params(), `events-${ctx.serial}.csv`))], onReset: refresh }), list);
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
    summary, kinds,
    filterBar([['Status', status, 'open'], ['Severity', sev], ['Kind', kind], ['Group', group], ['Meter', serial]],
      { end: [rangeNote, ackAll], onReset: refresh }),
    list,
    h('p', { class: 'muted small' }, 'Errors and warnings stay open until an operator acknowledges them (who, when and the note are kept). ',
      'A meter_alarm is a tamper or supply event newly read from the meter\'s own ',
      'event logs: all of them are in the ', h('a', { href: '#/meter-log' }, 'meter event log'), '.'));
}
