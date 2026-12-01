#!/usr/bin/env node
// Local test for the broker's dead-device handling: TCP keepalive option and
// DEVICE_IDLE_MS (close a device that sends nothing for that long).
//   node test/test_device_idle.js
'use strict';
const net = require('net');
const http = require('http');
const crypto = require('crypto');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEV_PORT = 14200, ROUTER_PORT = 14201, STATUS_PORT = 14202, IDLE_MS = 800;
const cfgPath = path.join(os.tmpdir(), 'bridge_idle_test_devices.json');
fs.writeFileSync(cfgPath, JSON.stringify({ DEV1: { secret: 's3cret' } }));

const results = [];
const check = (name, ok, detail) => { results.push(ok); console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); if (!ok && detail) console.log('      ' + JSON.stringify(detail)); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function startBroker(extraEnv) {
  const p = spawn(process.execPath, [path.join(__dirname, '..', 'bridge_broker.js'), cfgPath], {
    env: { ...process.env, DEVICE_PORT: DEV_PORT, DEVICE_HOST: '127.0.0.1', ROUTER_PORT, STATUS_PORT,
      LOG_FRAMES: '0', RELOAD_POLL_MS: '0', ...extraEnv },
    stdio: ['ignore', 'pipe', 'inherit'] });
  p.logText = '';
  p.stdout.on('data', (d) => { p.logText += d; });
  return p;
}

function device() {
  return new Promise((resolve) => {
    const s = net.connect(DEV_PORT, '127.0.0.1');
    let buf = '', state = 'challenge';
    s.on('error', () => {});
    s.on('data', (d) => {
      if (state === 'raw') return;
      buf += d.toString();
      if (!buf.includes('\n')) return;
      const m = JSON.parse(buf.slice(0, buf.indexOf('\n'))); buf = '';
      if (state === 'challenge') {
        const sig = crypto.createHmac('sha256', 's3cret').update(`DEV1|${m.nonce}`).digest('hex');
        s.write(JSON.stringify({ type: 'BRIDGE_HELLO', deviceId: 'DEV1', signature: sig }) + '\n');
        state = 'hello';
      } else { state = 'raw'; resolve(s); }
    });
  });
}

const getJson = (p) => new Promise((resolve, reject) => {
  http.get({ host: '127.0.0.1', port: STATUS_PORT, path: p }, (res) => {
    let b = ''; res.on('data', (d) => { b += d; }); res.on('end', () => resolve(JSON.parse(b)));
  }).on('error', reject);
});

function eventStream() {
  const events = [];
  const req = http.get({ host: '127.0.0.1', port: STATUS_PORT, path: '/events' }, (res) => {
    let b = '';
    res.on('data', (d) => {
      b += d; let nl;
      while ((nl = b.indexOf('\n')) >= 0) { events.push(JSON.parse(b.slice(0, nl))); b = b.slice(nl + 1); }
    });
  });
  req.on('error', () => {});
  return { events, close: () => req.destroy() };
}

const closedWithin = (sock, ms) => new Promise((resolve) => {
  if (sock.destroyed) return resolve(true);
  sock.on('close', () => resolve(true));
  setTimeout(() => resolve(false), ms);
});
const online = async () => (await getJson('/devices'))[0].online;

(async () => {
  // ---- defaults: keepalive off, idle close on
  let broker = startBroker({ DEVICE_IDLE_MS: IDLE_MS });
  await sleep(500);
  const h = await getJson('/health');
  check('/health: keepalive off by default, idle close set', h.deviceKeepaliveMs === 0 && h.deviceIdleMs === IDLE_MS, h);
  check('startup log says keepalive off', /TCP keepalive off, idle close 800 ms/.test(broker.logText));
  const ev = eventStream();
  await sleep(100);

  // silent device is closed after DEVICE_IDLE_MS
  const t0 = Date.now();
  const d1 = await device();
  const closed = await closedWithin(d1, IDLE_MS + 1500);
  const took = Date.now() - t0;
  check(`silent device closed after ~${IDLE_MS} ms (took ${took} ms)`, closed && took >= IDLE_MS - 50, took);
  await sleep(100);
  check('silent device reported offline', !(await online()));
  check('offline event has reason "idle"',
    ev.events.some((e) => e.type === 'device_offline' && e.deviceId === 'DEV1' && e.reason === 'idle'), ev.events);

  // a device that keeps sending stays online
  const d2 = await device();
  const tick = setInterval(() => d2.write(Buffer.from([0x7e])), 300);
  await sleep(IDLE_MS * 3);
  check('device sending every 300 ms stays online', !d2.destroyed && (await online()));
  clearInterval(tick);

  // only bytes FROM the device count: client traffic to a silent device does not keep it
  const c = net.connect(ROUTER_PORT, '127.0.0.1', () => c.write('{"type":"OPEN","deviceId":"DEV1"}\n'));
  c.on('error', () => {});
  await sleep(150);
  const ctick = setInterval(() => { if (!c.destroyed) c.write(Buffer.from([0x7e])); }, 200);
  const cClosed = closedWithin(c, IDLE_MS + 1500);
  check('client traffic does not keep a silent device online', await closedWithin(d2, IDLE_MS + 1500));
  check('its client is closed with it', await cClosed);
  clearInterval(ctick);

  // reconnect replaces a stale connection
  const d3 = await device();
  const d4 = await device();
  await sleep(100);
  check('reconnect replaces the old connection, device stays online',
    (await closedWithin(d3, 500)) && !d4.destroyed && (await online()));
  d4.destroy();
  ev.close();
  broker.kill();
  await sleep(300);

  // ---- keepalive can be turned back on, idle close off
  broker = startBroker({ DEVICE_KEEPALIVE_MS: '60000', DEVICE_IDLE_MS: '0' });
  await sleep(500);
  const h2 = await getJson('/health');
  check('/health: keepalive 60000, idle close off', h2.deviceKeepaliveMs === 60000 && h2.deviceIdleMs === 0, h2);
  const d5 = await device();
  await sleep(IDLE_MS * 2);
  check('idle close off: silent device stays online', !d5.destroyed && (await online()));
  d5.destroy();
  broker.kill();

  const ok = results.every(Boolean);
  console.log(ok ? `\nALL ${results.length} PASSED` : '\nFAILED\n--- broker log ---\n' + broker.logText);
  process.exit(ok ? 0 : 1);
})();
