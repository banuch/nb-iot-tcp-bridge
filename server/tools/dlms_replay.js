#!/usr/bin/env node
// Test 4: DLMS session through the broker's local port (meter over NB-IoT).
//   node tools/dlms_replay.js [port=4059] [password=Hello] [host=127.0.0.1]
// Sends SNRM, AARQ (LLS), GET serial number, GET clock, DISC and checks
// each reply's HDLC FCS. Prints round-trip time per frame.
'use strict';
const net = require('net');

const PORT = parseInt(process.argv[2] || '4059', 10);
const PASSWORD = process.argv[3] || 'Hello';
const HOST = process.argv[4] || '127.0.0.1';
const FRAME_TIMEOUT_MS = 30000;          // NB-IoT RTT is seconds, not ms
const SERVER = 0x03, CLIENT = 0x41;      // logical 1, client 0x20 (lowest-level addr bytes)

function fcs16(buf) {
  let f = 0xffff;
  for (const b of buf) { f ^= b; for (let i = 0; i < 8; i++) f = f & 1 ? (f >>> 1) ^ 0x8408 : f >>> 1; }
  return (~f) & 0xffff;
}
function frame(ctrl, info) {
  const hasInfo = info && info.length;
  const len = 7 + (hasInfo ? info.length + 2 : 0);
  const hdr = Buffer.from([0xa0 | ((len >> 8) & 7), len & 0xff, SERVER, CLIENT, ctrl]);
  const parts = [hdr];
  let f = fcs16(hdr);
  if (hasInfo) {
    parts.push(Buffer.from([f & 0xff, f >> 8]), info);
    f = fcs16(Buffer.concat(parts));
  }
  parts.push(Buffer.from([f & 0xff, f >> 8]));
  return Buffer.concat([Buffer.from([0x7e]), ...parts, Buffer.from([0x7e])]);
}
const hex = (b) => b.toString('hex').replace(/(..)/g, '$1 ').trim();
const iCtrl = (rs, ss) => (rs << 5) | 0x10 | (ss << 1);

function aarq(pw) {
  const p = Buffer.from(pw, 'ascii');
  const body = Buffer.concat([
    Buffer.from('a109060760857405080101', 'hex'),
    Buffer.from('8a0207808b0760857405080201', 'hex'),
    Buffer.from([0xac, p.length + 2, 0x80, p.length]), p,
    Buffer.from('be10040e01000000065f1f040000181dffff', 'hex'),
  ]);
  return Buffer.concat([Buffer.from('e6e600', 'hex'), Buffer.from([0x60, body.length]), body]);
}
const get = (cls, obis, attr) => Buffer.concat([
  Buffer.from('e6e600c001c1', 'hex'), Buffer.from([0, cls]), Buffer.from(obis), Buffer.from([attr, 0])]);

const sock = net.connect(PORT, HOST);
let rx = Buffer.alloc(0), waiter = null;
sock.on('data', (d) => { rx = Buffer.concat([rx, d]); if (waiter) waiter(); });
sock.on('close', () => { if (waiter) waiter(); });
sock.on('error', (e) => { console.log('socket error', e.message); process.exit(2); });

function takeFrame() {                    // one complete HDLC frame from rx, or null
  const s = rx.indexOf(0x7e);
  if (s < 0 || rx.length < s + 3) return null;
  const len = ((rx[s + 1] & 7) << 8) | rx[s + 2];
  if (rx.length < s + len + 2) return null;
  const f = rx.subarray(s, s + len + 2);
  rx = rx.subarray(s + len + 2);
  return f;
}
function exchange(name, req) {
  return new Promise((resolve) => {
    const t0 = Date.now();
    const timer = setTimeout(() => { waiter = null; resolve(null); }, FRAME_TIMEOUT_MS);
    waiter = () => {
      const f = takeFrame();
      if (!f) { if (sock.destroyed) { clearTimeout(timer); waiter = null; resolve(null); } return; }
      if (f.equals(req)) {                  // line echo of our own request: note it, keep waiting
        console.log(`${name.padEnd(8)} ${String(Date.now() - t0).padStart(6)} ms  ECHO of request (ignored)`);
        return waiter();
      }
      clearTimeout(timer); waiter = null;
      const body = f.subarray(1, f.length - 3), fcs = f[f.length - 3] | (f[f.length - 2] << 8);
      const ok = fcs16(body) === fcs;
      console.log(`${name.padEnd(8)} ${String(Date.now() - t0).padStart(6)} ms  FCS ${ok ? 'ok ' : 'BAD'}  ${hex(f)}`);
      resolve(ok ? f : null);
    };
    console.log(`${name.padEnd(8)} -> ${hex(req)}`);
    sock.write(req);
  });
}
const infoOf = (f) => f.subarray(8, f.length - 3);    // 7E A0 len dst src ctrl HCS(2) | info | FCS(2) 7E

(async () => {
  await new Promise((r) => sock.once('connect', r));
  console.log(`connected to ${HOST}:${PORT}, password "${PASSWORD}"\n`);
  const results = [];
  const step = (n, ok) => { results.push([n, ok]); return ok; };

  const ua = await exchange('SNRM', frame(0x93));
  if (!step('SNRM -> UA', ua && ua[5] === 0x73)) return done(results);

  const aare = await exchange('AARQ', frame(iCtrl(0, 0), aarq(PASSWORD)));
  const aInfo = aare ? infoOf(aare) : Buffer.alloc(0);
  const ri = aInfo.indexOf(Buffer.from('a203020100', 'hex'));
  if (!step('AARE accepted', ri >= 0)) return done(results);

  const sn = await exchange('GET sn', frame(iCtrl(1, 1), get(1, [0, 0, 96, 1, 0, 255], 2)));
  const sInfo = sn ? infoOf(sn) : Buffer.alloc(0);
  const snOk = sInfo.length > 7 && sInfo[3] === 0xc4 && sInfo[6] === 0x00;
  if (snOk) {
    const d = sInfo.subarray(7);
    const v = d[0] === 0x09 || d[0] === 0x0a ? d.subarray(2, 2 + d[1]).toString('latin1')
            : d[0] === 0x06 ? String(d.readUInt32BE(1)) : hex(d);
    console.log(`         serial number = ${v}`);
  }
  step('GET serial number', snOk);

  const clk = await exchange('GET clk', frame(iCtrl(2, 2), get(8, [0, 0, 1, 0, 0, 255], 2)));
  const cInfo = clk ? infoOf(clk) : Buffer.alloc(0);
  const cOk = cInfo.length > 8 && cInfo[3] === 0xc4 && cInfo[6] === 0x00;
  if (cOk && cInfo[7] === 0x09 && cInfo[8] >= 12) {
    const c = cInfo.subarray(9);
    console.log(`         meter clock   = ${c.readUInt16BE(0)}-${c[2]}-${c[3]} ${c[5]}:${String(c[6]).padStart(2, '0')}:${String(c[7]).padStart(2, '0')}`);
  }
  step('GET clock', cOk);

  const dm = await exchange('DISC', frame(0x53));
  step('DISC -> UA/DM', dm && (dm[5] === 0x73 || dm[5] === 0x1f));
  done(results);
})();

function done(results) {
  console.log('');
  for (const [n, ok] of results) console.log(`${ok ? 'PASS' : 'FAIL'}  ${n}`);
  const ok = results.length === 5 && results.every((r) => r[1]);
  console.log(ok ? '\nTEST 4 PASSED' : '\nTEST 4 FAILED');
  sock.destroy();
  process.exit(ok ? 0 : 1);
}
