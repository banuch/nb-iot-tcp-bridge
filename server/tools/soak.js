#!/usr/bin/env node
// Test 5: soak test. Runs dlms_replay.js every INTERVAL for DURATION and logs
// one CSV row per read, then prints a summary.
//   node tools/soak.js [port=4059] [password=Hello] [hours=24] [minutes=15] [broker.log]
// If broker.log is given, the summary also counts device reconnects in it.
// Output: soak_<start>.csv in the current folder; progress on stdout.
'use strict';
const { execFile } = require('child_process');
const fs = require('fs');
const path = require('path');

const PORT = process.argv[2] || '4059';
const PASSWORD = process.argv[3] || 'Hello';
const HOURS = parseFloat(process.argv[4] || '24');
const MINUTES = parseFloat(process.argv[5] || '15');
const BROKER_LOG = process.argv[6] || '';

const start = new Date();
const stamp = start.toISOString().replace(/[:.]/g, '-').slice(0, 19);
const csvPath = path.join(process.cwd(), `soak_${stamp}.csv`);
fs.writeFileSync(csvPath, 'time,result,failed_steps,total_ms,max_rtt_ms,echoes,serial,meter_clock\n');

const runs = [];
const endAt = start.getTime() + HOURS * 3600e3;
const log = (...a) => console.log(new Date().toISOString(), ...a);

function readOnce() {
  return new Promise((resolve) => {
    const t0 = Date.now();
    execFile(process.execPath, [path.join(__dirname, 'dlms_replay.js'), PORT, PASSWORD],
      { timeout: 240000 }, (err, stdout) => {
        const out = String(stdout || '');
        const rtts = [...out.matchAll(/^\S+(?: \S+)?\s+(\d+) ms  FCS/gm)].map((m) => +m[1]);
        const failed = [...out.matchAll(/^FAIL  (.+)$/gm)].map((m) => m[1].trim());
        const r = {
          time: new Date(t0).toISOString(),
          ok: !err && /TEST 4 PASSED/.test(out),
          failed: failed.join('; ') || (err && !/TEST 4/.test(out) ? (err.killed ? 'timeout' : 'no session') : ''),
          total: Date.now() - t0,
          maxRtt: rtts.length ? Math.max(...rtts) : '',
          echoes: (out.match(/ECHO of request/g) || []).length,
          serial: (out.match(/serial number = (.*)/) || [])[1] || '',
          clock: (out.match(/meter clock\s+= (.*)/) || [])[1] || '',
        };
        fs.appendFileSync(csvPath, [r.time, r.ok ? 'PASS' : 'FAIL', `"${r.failed}"`, r.total, r.maxRtt,
          r.echoes, r.serial, r.clock].join(',') + '\n');
        resolve(r);
      });
  });
}

function summary() {
  const pass = runs.filter((r) => r.ok).length;
  const rtts = runs.map((r) => r.maxRtt).filter((x) => x !== '').sort((a, b) => a - b);
  const pct = (p) => (rtts.length ? rtts[Math.min(rtts.length - 1, Math.floor(p * rtts.length))] : '-');
  let longestFail = 0, cur = 0;
  for (const r of runs) { cur = r.ok ? 0 : cur + 1; longestFail = Math.max(longestFail, cur); }
  console.log('\n===== SOAK SUMMARY =====');
  console.log(`period      ${start.toISOString()} .. ${new Date().toISOString()}`);
  console.log(`reads       ${runs.length}, passed ${pass}, failed ${runs.length - pass} (${runs.length ? (100 * pass / runs.length).toFixed(1) : 0}% ok)`);
  console.log(`worst RTT   median ${pct(0.5)} ms, p95 ${pct(0.95)} ms, max ${rtts.length ? rtts[rtts.length - 1] : '-'} ms`);
  console.log(`longest run of failed reads: ${longestFail}`);
  if (BROKER_LOG && fs.existsSync(BROKER_LOG)) {
    const b = fs.readFileSync(BROKER_LOG, 'utf8').split('\n').filter((l) => l.slice(0, 24) >= start.toISOString());
    console.log(`broker log  device online x${b.filter((l) => / online /.test(l)).length}, offline x${b.filter((l) => / offline$/.test(l)).length}`);
  }
  console.log(`csv         ${csvPath}`);
  const verdict = runs.length && longestFail <= 1 && pass / runs.length >= 0.95;
  console.log(verdict ? '\nTEST 5 PASSED' : '\nTEST 5 FAILED');
  console.log('(pass = at least 95% of reads ok and never two failures in a row)');
}

process.on('SIGINT', () => { summary(); process.exit(0); });
process.on('SIGTERM', () => { summary(); process.exit(0); });

(async () => {
  log(`soak: read every ${MINUTES} min for ${HOURS} h on 127.0.0.1:${PORT}, csv ${csvPath}`);
  let next = Date.now();
  while (next < endAt) {
    const r = await readOnce();
    runs.push(r);
    const okN = runs.filter((x) => x.ok).length;
    log(`#${runs.length} ${r.ok ? 'PASS' : 'FAIL ' + r.failed}  ${r.total} ms  max RTT ${r.maxRtt} ms  (${okN}/${runs.length} ok)`);
    next += MINUTES * 60e3;
    const wait = next - Date.now();
    if (wait > 0 && next < endAt) await new Promise((res) => setTimeout(res, wait));
  }
  summary();
})();
