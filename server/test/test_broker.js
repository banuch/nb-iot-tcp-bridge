#!/usr/bin/env node
// Local test for bridge_broker.js: fake devices (act as meters) + DLMS clients
// on the legacy per-device port and on the router port, plus the status API.
//   node test/test_broker.js   (or: npm test)
'use strict';
const net = require('net');
const http = require('http');
const crypto = require('crypto');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEV_PORT = 14100, CLI_PORT = 14059, ROUTER_PORT = 14101, STATUS_PORT = 14102, IDLE_MS = 1500;
const cfgPath = path.join(os.tmpdir(), 'bridge_test_devices.json');
fs.writeFileSync(cfgPath, JSON.stringify({
  DEV1: { secret: 's3cret', localPort: CLI_PORT },
  DEV2: { secret: 'other' },                       // router only, no legacy port
}));

const SNRM = Buffer.from('7EA00703419 35A647E'.replace(/ /g, ''), 'hex');
const UA = Buffer.from('7EA020410373 3E9D818014050200800602008007040000000108040000 0001CE6A7E'.replace(/ /g, ''), 'hex');

const broker = spawn(process.execPath, [path.join(__dirname, '..', 'bridge_broker.js'), cfgPath], {
  env: { ...process.env, DEVICE_PORT: DEV_PORT, DEVICE_HOST: '127.0.0.1', ROUTER_PORT, STATUS_PORT,
    CLIENT_IDLE_MS: IDLE_MS, LOG_FRAMES: '0', RELOAD_POLL_MS: 200 },
  stdio: ['ignore', 'pipe', 'inherit'] });
let brokerLog = '';
broker.stdout.on('data', (d) => { brokerLog += d; });

const results = [];
const check = (name, ok) => { results.push(ok); console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function fakeDevice(id, secret, meterReply, boot, modem) {
  return new Promise((resolve) => {
    const s = net.connect(DEV_PORT, '127.0.0.1');
    let buf = '', state = 'challenge';
    s.on('data', (d) => {
      if (state === 'raw') {                      // act as meter
        if (d.equals(SNRM)) s.write(meterReply);
        return;
      }
      buf += d.toString();
      if (!buf.includes('\n')) return;
      const line = buf.slice(0, buf.indexOf('\n')); buf = '';
      const m = JSON.parse(line);
      if (state === 'challenge') {
        const sig = crypto.createHmac('sha256', secret).update(`${id}|${m.nonce}`).digest('hex');
        s.write(JSON.stringify({ type: 'BRIDGE_HELLO', deviceId: id, signature: sig, ...(boot ? { boot } : {}), ...(modem ? { modem } : {}) }) + '\n');
        state = 'hello';
      } else if (state === 'hello') {
        state = 'raw';
        resolve({ sock: s, status: m.status });
      }
    });
    s.on('error', () => {});
    s.on('close', () => resolve({ sock: s, status: 'closed' }));
  });
}

// Router client: sends OPEN (optionally with payload in the same write) and
// resolves with { status, reason, sock, data() } once the reply line arrives.
function routerOpen(deviceId, payload, raw) {
  return new Promise((resolve) => {
    const c = net.connect(ROUTER_PORT, '127.0.0.1', () => {
      const open = raw !== undefined ? Buffer.from(raw) : Buffer.from(JSON.stringify({ type: 'OPEN', deviceId }) + '\n');
      c.write(payload ? Buffer.concat([open, payload]) : open);
    });
    let buf = Buffer.alloc(0), reply = null, closed = false;
    c.on('error', () => {});
    c.on('close', () => { closed = true; if (!reply) resolve({ status: 'closed', sock: c }); });
    c.on('data', (d) => {
      buf = Buffer.concat([buf, d]);
      if (reply) return;
      const nl = buf.indexOf(0x0a);
      if (nl < 0) return;
      reply = JSON.parse(buf.subarray(0, nl).toString());
      buf = buf.subarray(nl + 1);
      resolve({ ...reply, sock: c, data: () => buf, closed: () => closed });
    });
  });
}

const waitClose = (sock, ms) => new Promise((resolve) => {
  if (sock.destroyed) return resolve(true);
  sock.on('close', () => resolve(true));
  setTimeout(() => resolve(false), ms);
});

function getJson(p) {
  return new Promise((resolve, reject) => {
    http.get({ host: '127.0.0.1', port: STATUS_PORT, path: p }, (res) => {
      let body = '';
      res.on('data', (d) => { body += d; });
      res.on('end', () => resolve(JSON.parse(body)));
    }).on('error', reject);
  });
}

function eventStream() {
  const events = [];
  const req = http.get({ host: '127.0.0.1', port: STATUS_PORT, path: '/events' }, (res) => {
    let buf = '';
    res.on('data', (d) => {
      buf += d;
      let nl;
      while ((nl = buf.indexOf('\n')) >= 0) { events.push(JSON.parse(buf.slice(0, nl))); buf = buf.slice(nl + 1); }
    });
  });
  req.on('error', () => {});
  return { events, close: () => req.destroy() };
}

(async () => {
  await sleep(500);
  const ev = eventStream();
  await sleep(100);

  // ---- router before the device is online
  check('router: unknown device -> "unknown"', (await routerOpen('NOPE')).reason === 'unknown');
  check('router: device offline -> "offline"', (await routerOpen('DEV1')).reason === 'offline');
  check('router: garbage OPEN line -> "bad_request"', (await routerOpen(null, null, 'hello\n')).reason === 'bad_request');

  // ---- device auth
  const bad = await fakeDevice('DEV1', 'wrong', UA);
  check('wrong secret is rejected', bad.status === 'error');
  bad.sock.destroy();

  const dev = await fakeDevice('DEV1', 's3cret', UA);
  check('right secret is accepted', dev.status === 'ok');
  await sleep(100);

  // ---- legacy port (unchanged behaviour)
  const reply = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1', () => c.write(SNRM));
    let got = Buffer.alloc(0);
    c.on('data', (d) => { got = Buffer.concat([got, d]); if (got.length >= UA.length) { c.end(); resolve(got); } });
    setTimeout(() => { c.destroy(); resolve(got); }, 2000);
  });
  check('legacy: client SNRM reaches meter and UA comes back byte-identical', reply.equals(UA));

  const all = Buffer.from([...Array(256).keys()]);
  const echo = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1');
    let got = Buffer.alloc(0);
    c.on('data', (d) => { got = Buffer.concat([got, d]); if (got.length >= all.length) { c.end(); resolve(got); } });
    c.on('connect', () => setTimeout(() => dev.sock.write(all), 100));
    setTimeout(() => { c.destroy(); resolve(got); }, 2000);
  });
  check('legacy: all 256 byte values pass unchanged', echo.equals(all));
  await sleep(100);

  const l1 = net.connect(CLI_PORT, '127.0.0.1'); l1.on('error', () => {});
  await sleep(150);
  const l2 = net.connect(CLI_PORT, '127.0.0.1'); l2.on('error', () => {});
  check('legacy: newest legacy client replaces the older one', await waitClose(l1, 1000));
  l2.destroy();
  await sleep(150);

  // ---- router session
  const r1 = await routerOpen('DEV1', SNRM);          // SNRM in the same packet as OPEN
  await sleep(300);
  check('router: OPEN ok', r1.status === 'ok');
  check('router: bytes after OPEN line reach meter, UA comes back byte-identical', r1.data().equals(UA));

  check('router: second router client -> "busy"', (await routerOpen('DEV1')).reason === 'busy');
  const lx = net.connect(CLI_PORT, '127.0.0.1'); lx.on('error', () => {});
  check('legacy client cannot take over a router session', await waitClose(lx, 1000) && !r1.closed());

  const st = await getJson('/devices');
  const d1 = st.find((d) => d.deviceId === 'DEV1'), d2 = st.find((d) => d.deviceId === 'DEV2');
  check('/devices: DEV1 online with router session, DEV2 offline',
    d1 && d1.online && d1.session && d1.session.via === 'router' && d2 && !d2.online);
  const h = await getJson('/health');
  check('/health: 2 devices, 1 online', h.ok && h.devices === 2 && h.online === 1);

  // ---- idle timeout frees the device
  check(`router: idle client closed after ${IDLE_MS} ms`, await waitClose(r1.sock, IDLE_MS + 1500));
  await sleep(100);
  let r2 = await routerOpen('DEV1');
  check('router: device free again after idle close', r2.status === 'ok');

  // ---- epoch: a newer HES lease takes the device over from an older session
  const openEpoch = (epoch, payload) => routerOpen('DEV1', payload,
    JSON.stringify({ type: 'OPEN', deviceId: 'DEV1', epoch }) + '\n');
  check('epoch: a session without an epoch is never taken over -> "busy"',
    (await openEpoch(5)).reason === 'busy' && !r2.closed());
  r2.sock.destroy();
  await sleep(150);
  const e3 = await openEpoch(3);
  check('epoch: OPEN with epoch 3 ok', e3.status === 'ok');
  check('epoch: a lower epoch -> "busy", the session stays', (await openEpoch(2)).reason === 'busy' && !e3.closed());
  check('epoch: an OPEN without epoch -> "busy"', (await routerOpen('DEV1')).reason === 'busy' && !e3.closed());
  check('epoch: not a non-negative integer -> "bad_request"',
    (await openEpoch(-1)).reason === 'bad_request' && (await openEpoch('7')).reason === 'bad_request');
  const se = (await getJson('/devices')).find((d) => d.deviceId === 'DEV1');
  check('/devices: the session shows its epoch', se.session && se.session.epoch === 3);
  const e4 = await openEpoch(4, SNRM);
  await sleep(300);
  check('epoch: a higher epoch takes the device over, the old session is closed',
    e4.status === 'ok' && await waitClose(e3.sock, 1000));
  check('epoch: the new session reaches the meter', e4.data().equals(UA));
  const e4b = await openEpoch(4);
  check('epoch: the same epoch takes over too (the lease holder logging in again)',
    e4b.status === 'ok' && await waitClose(e4.sock, 1000));
  r2 = e4b;

  // ---- device drop closes the client
  dev.sock.destroy();
  check('device offline closes its client', await waitClose(r2.sock, 1000));
  await sleep(200);

  const refused = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1');
    c.on('error', () => {});
    c.on('close', () => resolve(true));
    setTimeout(() => resolve(false), 1500);
  });
  check('legacy: client refused while device offline', refused);

  // ---- router-only device
  const dev2 = await fakeDevice('DEV2', 'other', UA);
  const r3 = await routerOpen('DEV2', SNRM);
  await sleep(300);
  check('router: device without localPort is reachable', r3.status === 'ok' && r3.data().equals(UA));
  r3.sock.destroy();
  await sleep(200);

  // ---- devices.json reload: add DEV3, remove DEV2 (connected), move DEV1's legacy port
  const portOpen = (port) => new Promise((resolve) => {
    const c = net.connect(port, '127.0.0.1');
    c.on('connect', () => { c.destroy(); resolve(true); });
    c.on('error', () => resolve(false));
  });
  const NEW_CLI_PORT = CLI_PORT + 1;
  fs.writeFileSync(cfgPath, JSON.stringify({
    DEV1: { secret: 's3cret', localPort: NEW_CLI_PORT },
    DEV3: { secret: 'third-secret' },
    DEV4: { secret: 'fourth-secret' },
  }));
  await sleep(1200);
  check('reload: removed device is disconnected', dev2.sock.destroyed || await waitClose(dev2.sock, 1000));
  check('reload: removed device -> router "unknown"', (await routerOpen('DEV2')).reason === 'unknown');
  const dev3 = await fakeDevice('DEV3', 'third-secret', UA,
    { reason: 'task_watchdog', uptime_s: 40, login: 1, reattaches: 2, open_fails: -1, extra: 'x' },
    { imei: '861234567890123', ip: '2405:203:4B3C:6F::10', iccid: 'bad"iccid', extra: 'x' });
  const st3 = await new Promise((resolve) => http.get(`http://127.0.0.1:${STATUS_PORT}/devices`, (res) => {
    let b = ''; res.on('data', (d) => { b += d; }); res.on('end', () => resolve(JSON.parse(b)));
  }));
  check('/devices: the boot report of an online board',
    st3.find((d) => d.deviceId === 'DEV3').boot.reason === 'task_watchdog');
  check('/devices: the modem identity of an online board',
    st3.find((d) => d.deviceId === 'DEV3').modem.imei === '861234567890123');
  check('reload: added device can log in', dev3.status === 'ok');
  const dev4 = await fakeDevice('DEV4', 'fourth-secret', UA, null, { imei: '861234567890124', ip: '', iccid: '' });
  dev4.sock.destroy();
  check('reload: legacy port moved (old closed, new open)', !(await portOpen(CLI_PORT)) && await portOpen(NEW_CLI_PORT));

  fs.writeFileSync(cfgPath, '{ broken json');
  await sleep(1000);
  const r4 = await routerOpen('DEV3');
  check('reload: bad file keeps the old config', r4.status === 'ok');
  r4.sock.destroy();
  dev3.sock.destroy();
  await sleep(300);

  // ---- events
  const types = ev.events.map((e) => `${e.type}:${e.deviceId || ''}`);
  const has = (t) => types.includes(t);
  check('/events: online, offline, rejected, session open/close seen',
    has('hello:') && has('device_online:DEV1') && has('device_offline:DEV1') && has('device_rejected:DEV1') &&
    has('session_open:DEV1') && has('session_close:DEV1') && has('device_online:DEV2'));
  const close = ev.events.find((e) => e.type === 'session_close' && e.via === 'router' && e.up > 0);
  check('/events: session_close carries byte counts', !!close && close.up === SNRM.length && close.down === UA.length);
  const rl = ev.events.find((e) => e.type === 'config_reload');
  check('/events: config_reload lists added / removed / changed',
    !!rl && rl.added.includes('DEV3') && rl.removed.includes('DEV2') && rl.changed.includes('DEV1'));
  check('/events: config_error on bad file', ev.events.some((e) => e.type === 'config_error'));
  const bo = ev.events.find((e) => e.type === 'device_online' && e.deviceId === 'DEV3');
  check('/events: device_online carries the cleaned boot report (bad and unknown fields dropped)',
    !!bo && JSON.stringify(bo.boot) === JSON.stringify({ reason: 'task_watchdog', uptime_s: 40, login: 1, reattaches: 2 }));
  check('/events: device_online carries the cleaned modem identity (bad and unknown fields dropped)',
    !!bo && JSON.stringify(bo.modem) === JSON.stringify({ imei: '861234567890123', ip: '2405:203:4b3c:6f::10' }));
  const b4 = ev.events.find((e) => e.type === 'device_online' && e.deviceId === 'DEV4');
  check('/events: no IP from the modem -> the connection\'s source address',
    !!b4 && b4.modem.imei === '861234567890124' && b4.modem.ip === '127.0.0.1' && b4.modem.ip_src === 'peer');
  check('/events: no modem identity from older firmware',
    ev.events.some((e) => e.type === 'device_online' && e.deviceId === 'DEV1' && !('modem' in e)));
  check('/events: no boot report from older firmware',
    ev.events.some((e) => e.type === 'device_online' && e.deviceId === 'DEV1' && !('boot' in e)));
  check('/events: removed device reported offline with reason',
    ev.events.some((e) => e.type === 'device_offline' && e.deviceId === 'DEV2' && e.reason === 'removed'));
  ev.close();

  broker.kill();
  const ok = results.every(Boolean);
  console.log(ok ? `\nALL ${results.length} PASSED` : '\nFAILED\n--- broker log ---\n' + brokerLog);
  process.exit(ok ? 0 : 1);
})();
