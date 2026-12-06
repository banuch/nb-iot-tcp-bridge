#!/usr/bin/env node
// Local test for UDP devices (firmware server mode): a fake board announces
// over UDP, a router client talks to it, bad / replayed / spoofed announces are
// refused, and a silent board goes offline after UDP_OFFLINE_MS.
//   node test/test_udp_device.js
'use strict';
const net = require('net');
const dgram = require('dgram');
const http = require('http');
const crypto = require('crypto');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEV_PORT = 14300, ROUTER_PORT = 14301, STATUS_PORT = 14302, OFFLINE_MS = 1200;
const cfgPath = path.join(os.tmpdir(), 'bridge_udp_test_devices.json');
fs.writeFileSync(cfgPath, JSON.stringify({ DEV1: { secret: 's3cret' }, DEV2: { secret: 'other' } }));

const results = [];
const check = (name, ok, detail) => { results.push(ok); console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); if (!ok && detail !== undefined) console.log('      ' + JSON.stringify(detail)); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const broker = spawn(process.execPath, [path.join(__dirname, '..', 'bridge_broker.js'), cfgPath], {
  env: { ...process.env, DEVICE_PORT: DEV_PORT, DEVICE_HOST: '127.0.0.1', ROUTER_PORT, STATUS_PORT,
    UDP_OFFLINE_MS: OFFLINE_MS, LOG_FRAMES: '0', RELOAD_POLL_MS: '0' },
  stdio: ['ignore', 'pipe', 'inherit'] });
broker.logText = '';
broker.stdout.on('data', (d) => { broker.logText += d; });

const getJson = (p) => new Promise((resolve, reject) => {
  http.get({ host: '127.0.0.1', port: STATUS_PORT, path: p }, (res) => {
    let b = ''; res.on('data', (d) => { b += d; }); res.on('end', () => resolve(JSON.parse(b)));
  }).on('error', reject);
});
const status = async (id) => (await getJson('/devices')).find((d) => d.deviceId === id);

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

// Fake board: a UDP socket that announces itself and records datagrams it gets.
function board(id = 'DEV1', secret = 's3cret') {
  return new Promise((resolve) => {
    const s = dgram.createSocket('udp4');
    s.got = [];
    s.on('message', (d) => s.got.push(d));
    s.bootId = crypto.randomBytes(4).toString('hex');
    s.seq = 0;
    s.announce = (over = {}) => {
      const m = { type: 'BRIDGE_ANNOUNCE', deviceId: id, ip: '127.0.0.1', port: 4059, boot_id: s.bootId,
        seq: over.seq ?? ++s.seq, boot: { reason: 'power_on', uptime_s: 5, login: 1 }, ...over };
      m.signature = over.signature ?? crypto.createHmac('sha256', secret).update(`${m.deviceId}|${m.boot_id}|${m.seq}|${m.ip}`).digest('hex');
      s.send(JSON.stringify(m) + '\n', DEV_PORT, '127.0.0.1');
    };
    s.bind(0, '127.0.0.1', () => resolve(s));
  });
}

function routerClient(id) {
  return new Promise((resolve) => {
    const c = net.connect(ROUTER_PORT, '127.0.0.1', () => c.write(JSON.stringify({ type: 'OPEN', deviceId: id }) + '\n'));
    c.got = Buffer.alloc(0);
    let opened = false;
    c.on('error', () => {});
    c.on('data', (d) => {
      if (!opened) {
        const nl = d.indexOf(0x0a);
        c.reply = JSON.parse(d.subarray(0, nl).toString());
        opened = true;
        c.got = Buffer.concat([c.got, d.subarray(nl + 1)]);
        return resolve(c);
      }
      c.got = Buffer.concat([c.got, d]);
    });
    c.on('close', () => { if (!opened) resolve(c); });
  });
}

const closedWithin = (sock, ms) => new Promise((resolve) => {
  if (sock.destroyed) return resolve(true);
  sock.on('close', () => resolve(true));
  setTimeout(() => resolve(false), ms);
});

(async () => {
  await sleep(500);
  const h = await getJson('/health');
  check('/health shows UDP port and offline time', h.udpPort === DEV_PORT && h.udpOfflineMs === OFFLINE_MS, h);
  const ev = eventStream();
  await sleep(100);

  // ---- announce -> online
  const b1 = await board();
  b1.announce();
  await sleep(200);
  let st = await status('DEV1');
  check('valid announce puts the device online over udp', st.online && st.transport === 'udp' && st.boot && st.boot.reason === 'power_on', st);
  check('device_online event says transport udp',
    ev.events.some((e) => e.type === 'device_online' && e.deviceId === 'DEV1' && e.transport === 'udp'), ev.events);

  // ---- a router client talks to the board
  const c = await routerClient('DEV1');
  check('router OPEN accepted for a udp device', c.reply && c.reply.status === 'ok', c.reply);
  const snrm = Buffer.from('7ea0070341935a647e', 'hex');
  c.write(snrm);
  await sleep(200);
  check('client bytes reach the board as one datagram', b1.got.length === 1 && b1.got[0].equals(snrm), b1.got.map((g) => g.toString('hex')));
  const ua = Buffer.from('7ea01f0303735ac781801205017e', 'hex');
  b1.send(ua, DEV_PORT, '127.0.0.1');
  await sleep(200);
  check('board datagram reaches the client', c.got.equals(ua), c.got.toString('hex'));

  b1.got = [];
  c.write(Buffer.alloc(1200, 0x41));
  await sleep(300);
  check('1200 B from the client go out as 512 + 512 + 176 B datagrams',
    b1.got.map((g) => g.length).join(',') === '512,512,176', b1.got.map((g) => g.length));

  // ---- refused announces
  const b2 = await board('DEV2', 'wrong-secret');
  b2.announce();
  await sleep(200);
  check('bad signature: rejected, device stays offline', !(await status('DEV2')).online
    && ev.events.some((e) => e.type === 'device_rejected' && e.deviceId === 'DEV2'), ev.events.slice(-2));

  const b3 = await board('DEV2', 'other');
  b3.announce({ ip: '10.9.8.7' });
  await sleep(200);
  check('announce whose ip is not the source address: rejected', !(await status('DEV2')).online
    && /ip 10\.9\.8\.7 is not the source/.test(broker.logText));

  const logBefore = broker.logText.length;
  b1.announce({ seq: 1 });   // same boot, old seq
  await sleep(200);
  check('replayed announce (same boot, old seq) is ignored', /not newer than/.test(broker.logText.slice(logBefore)));

  const stray = await board();
  stray.send(Buffer.from('7e00', 'hex'), DEV_PORT, '127.0.0.1');
  await sleep(200);
  check('data from an address with no online device is dropped (client gets nothing)',
    /from no online device - dropped/.test(broker.logText) && c.got.equals(ua), c.got.toString('hex'));
  stray.close();

  // ---- the board moves: a new address with a new boot replaces the old one
  const b4 = await board();
  b4.announce();
  await sleep(200);
  st = await status('DEV1');
  check('announce from a new address takes over (old client closed)',
    st.online && st.peer.endsWith(`:${b4.address().port}`) && (await closedWithin(c, 500)), st);

  // ---- silence -> offline
  const t0 = Date.now();
  while (Date.now() - t0 < OFFLINE_MS + 1500 && (await status('DEV1')).online) await sleep(100);
  const took = Date.now() - t0;
  check(`no announce for ${OFFLINE_MS} ms -> offline (took ${took} ms)`, !(await status('DEV1')).online && took >= OFFLINE_MS - 300, took);
  check('offline event has reason "idle"',
    ev.events.some((e) => e.type === 'device_offline' && e.deviceId === 'DEV1' && e.reason === 'idle'), ev.events.slice(-3));

  // ---- a TCP login replaces a UDP device
  b4.announce();
  await sleep(200);
  const tcp = net.connect(DEV_PORT, '127.0.0.1');
  tcp.on('error', () => {});
  await new Promise((resolve) => {
    let buf = '';
    tcp.on('data', (d) => {
      buf += d;
      if (!buf.includes('\n')) return;
      const m = JSON.parse(buf.slice(0, buf.indexOf('\n'))); buf = '';
      if (m.type === 'CHALLENGE') {
        const sig = crypto.createHmac('sha256', 's3cret').update(`DEV1|${m.nonce}`).digest('hex');
        tcp.write(JSON.stringify({ type: 'BRIDGE_HELLO', deviceId: 'DEV1', signature: sig }) + '\n');
      } else resolve();
    });
  });
  await sleep(100);
  st = await status('DEV1');
  check('TCP login replaces the UDP device', st.online && st.transport === 'tcp', st);
  b4.got = [];
  const c2 = await routerClient('DEV1');
  c2.write(Buffer.from('7e01', 'hex'));
  await sleep(200);
  check('after that, client bytes no longer go to the UDP board', b4.got.length === 0);
  c2.destroy(); tcp.destroy();

  for (const s of [b1, b2, b3, b4]) s.close();
  ev.close();
  broker.kill();
  const ok = results.every(Boolean);
  console.log(ok ? `\nALL ${results.length} PASSED` : '\nFAILED\n--- broker log ---\n' + broker.logText);
  process.exit(ok ? 0 : 1);
})();
