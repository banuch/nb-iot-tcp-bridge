#!/usr/bin/env node
// =============================================================================
//  bridge_broker.js -- server side of the NB-IoT DLMS transparent bridge
//
//  Devices dial IN on DEVICE_PORT (default 5000):
//    broker -> {"type":"CHALLENGE","nonce":"<32 hex>"}\n
//    device -> {"type":"BRIDGE_HELLO","deviceId":"..","signature":"<hex>"}\n
//              signature = HMAC-SHA256(secret, deviceId + "|" + nonce)
//              ..."boot":{..} (optional, firmware with a watchdog): why the
//              board last started and its counters {reason, uptime_s, login,
//              open_fails, reattaches, modem_restarts}; logged, in /devices
//              and in device_online (login 1 = first login after a restart)
//    broker -> {"status":"ok"}\n            (or {"status":"error",...} + close)
//  then raw bytes both ways.
//
//  Devices in UDP server mode (firmware LINK_MODE=1) use UDP_PORT (default =
//  DEVICE_PORT, UDP). The board's socket is tied to this port and it sends:
//    {"type":"BRIDGE_ANNOUNCE","deviceId":"..","ip":"<board ip>","port":4059,
//     "boot_id":"<8 hex>","seq":N,"boot":{..},"signature":"<hex>"}\n
//              signature = HMAC-SHA256(secret, deviceId|boot_id|seq|ip)
//  at open and every 2 min. A valid announce puts the device online at the
//  datagram's source address (the "ip" must be that address unless
//  UDP_CHECK_IP=0; within one boot_id the seq must grow, so a replay is
//  ignored). Other datagrams from that address are meter bytes; client bytes
//  go to it as datagrams of <= 512 B. No announce for UDP_OFFLINE_MS ->
//  offline (reason "idle"). To DLMS clients and the HES a UDP device looks
//  like any other: same router, events and /devices (plus "transport").
//
//  DLMS clients reach a meter in one of two ways:
//
//  1. Router port (ROUTER_PORT, default 4100) -- one port for all devices:
//       client -> {"type":"OPEN","deviceId":".."}\n
//       broker -> {"status":"ok"}\n                then raw bytes both ways
//              or {"status":"error","reason":"unknown|offline|busy|bad_request"}\n + close
//     One session per device: while a client is attached, others get "busy".
//
//  2. Legacy per-device port (optional "localPort" in devices.json), e.g.
//     127.0.0.1:4059 for Gurux Director. Raw HDLC from the first byte. The
//     newest legacy client replaces an older legacy client (a dead manual
//     session must not block the meter), but never a router session.
//
//  A client idle for CLIENT_IDLE_MS (no bytes either way) is closed, so a
//  stale session cannot hold a device forever. When the device drops, its
//  client is closed too.
//
//  Dead devices: TCP keepalive is OFF by default (DEVICE_KEEPALIVE_MS=0). Node
//  probes 10 times 1 s apart after the delay, and an idle NB-IoT radio cannot
//  answer that fast, so keepalive dropped healthy boards ~70 s after their last
//  byte. Instead a device that sends nothing for DEVICE_IDLE_MS (default 7 min;
//  the board refreshes its link after 5 min idle) is closed and reported
//  offline with reason "idle". A board that reconnects replaces its old link.
//
//  Status (STATUS_PORT, default 4101, HTTP on CLIENT_HOST):
//    GET /health   -> {"ok":true,...}
//    GET /devices  -> [{deviceId, online, since, peer, lastSeen, session}, ...]
//    GET /events   -> newline-delimited JSON stream of events:
//                     device_online, device_offline, device_rejected,
//                     session_open, session_close, config_reload, config_error
//
//  devices.json is reloaded when it changes (or on SIGHUP): new devices are
//  added, removed ones disconnected, legacy ports opened / closed. A bad file
//  is logged and the old configuration kept. `hes/hes_cli.py export-devices`
//  writes it from the HES database.
//
//  Usage:  node bridge_broker.js [devices.json]
//  Env:    DEVICE_PORT=5000  DEVICE_HOST=::  CLIENT_HOST=127.0.0.1
//          ROUTER_PORT=4100  STATUS_PORT=4101  (0 disables either)
//          CLIENT_IDLE_MS=300000  LOG_FRAMES=1 (0 = no per-frame hex log)
//          RELOAD_POLL_MS=2000 (0 = reload on SIGHUP only)
//          DEVICE_KEEPALIVE_MS=0 (TCP keepalive delay, 0 = off)
//          DEVICE_IDLE_MS=420000 (close a device silent this long, 0 = never)
//          UDP_PORT=<DEVICE_PORT> (0 = no UDP devices)  UDP_OFFLINE_MS=390000
//          UDP_CHECK_IP=1 (announce "ip" must equal the source address)
// =============================================================================
'use strict';
const net = require('net');
const dgram = require('dgram');
const http = require('http');
const fs = require('fs');
const crypto = require('crypto');

const env = (k, d) => (process.env[k] === undefined || process.env[k] === '' ? d : process.env[k]);
const DEVICE_PORT = parseInt(env('DEVICE_PORT', '5000'), 10);
const DEVICE_HOST = env('DEVICE_HOST', '::');
const CLIENT_HOST = env('CLIENT_HOST', '127.0.0.1');
const ROUTER_PORT = parseInt(env('ROUTER_PORT', '4100'), 10);
const STATUS_PORT = parseInt(env('STATUS_PORT', '4101'), 10);
const CLIENT_IDLE_MS = parseInt(env('CLIENT_IDLE_MS', '300000'), 10);
const LOG_FRAMES = env('LOG_FRAMES', '1') !== '0';
const DEVICE_KEEPALIVE_MS = parseInt(env('DEVICE_KEEPALIVE_MS', '0'), 10);
const DEVICE_IDLE_MS = parseInt(env('DEVICE_IDLE_MS', '420000'), 10);
const UDP_PORT = parseInt(env('UDP_PORT', String(DEVICE_PORT)), 10);
const UDP_OFFLINE_MS = parseInt(env('UDP_OFFLINE_MS', '390000'), 10);   // 3 announces + margin
const UDP_CHECK_IP = env('UDP_CHECK_IP', '1') !== '0';
const UDP_MAX = 512;              // bytes per datagram to a board (BC65 AT+QIRD chunk)
const HELLO_TIMEOUT_MS = 30000;   // NB-IoT is slow; challenge -> hello can take seconds
const OPEN_TIMEOUT_MS = 10000;    // router client must send OPEN promptly (it is local)
const devicesFile = process.argv[2] || __dirname + '/devices.json';

const log = (...a) => console.log(new Date().toISOString(), ...a);
const hex = (b, max = 64) => b.subarray(0, max).toString('hex').replace(/(..)/g, '$1 ').trim() + (b.length > max ? ' ...' : '');
const has = (o, k) => typeof k === 'string' && Object.prototype.hasOwnProperty.call(o, k);

// devices.json: { "<deviceId>": { "secret": "...", "localPort": 4059 }, ... }  (localPort optional)
// Written by hand or by `hes_cli.py export-devices`. Reloaded when the file
// changes (polled every RELOAD_POLL_MS) or on SIGHUP; a bad file is logged
// and the previous configuration is kept.
function loadDevices() {
  const data = JSON.parse(fs.readFileSync(devicesFile, 'utf8'));
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('not an object');
  const ports = new Set();
  for (const [id, cfg] of Object.entries(data)) {
    if (!cfg || typeof cfg.secret !== 'string' || !cfg.secret) throw new Error(`${id}: missing secret`);
    if (cfg.localPort !== undefined && cfg.localPort !== null) {
      if (!Number.isInteger(cfg.localPort) || cfg.localPort < 1 || cfg.localPort > 65535) throw new Error(`${id}: bad localPort`);
      if (ports.has(cfg.localPort)) throw new Error(`${id}: localPort ${cfg.localPort} used twice`);
      ports.add(cfg.localPort);
    }
  }
  return data;
}
let devices = loadDevices();

// deviceId -> { dev, peer, since, lastSeen, client, session, transport }
//   dev = TCP socket, or a UDP device object with the same write()/destroy()
//   session = { via: 'router'|'legacy', peer, since, up, down } while a client is attached
const links = {};
const newLink = () => ({ dev: null, peer: null, since: null, lastSeen: null, client: null, session: null, transport: null });
for (const id of Object.keys(devices)) links[id] = newLink();

// ---------------- Events ----------------------------------------------------
const listeners = new Set();
function emit(type, fields) {
  const ev = { ts: new Date().toISOString(), type, ...fields };
  const line = JSON.stringify(ev) + '\n';
  for (const res of listeners) res.write(line);
}

// The board's boot report, cleaned: a short reason word and small counters only.
const BOOT_COUNTS = ['uptime_s', 'login', 'open_fails', 'reattaches', 'modem_restarts'];
function cleanBoot(b) {
  if (!b || typeof b !== 'object' || Array.isArray(b)) return null;
  const out = { reason: typeof b.reason === 'string' && /^[a-z_]{1,24}$/.test(b.reason) ? b.reason : 'unknown' };
  for (const k of BOOT_COUNTS) if (Number.isInteger(b[k]) && b[k] >= 0 && b[k] < 1e9) out[k] = b[k];
  return out;
}

function safeEqualHex(a, b) {
  const x = Buffer.from(a || '', 'hex'), y = Buffer.from(b || '', 'hex');
  return x.length === y.length && x.length > 0 && crypto.timingSafeEqual(x, y);
}

// ---------------- Device side ----------------------------------------------
net.createServer((sock) => {
  const peer = `[${sock.remoteAddress}]:${sock.remotePort}`;
  const nonce = crypto.randomBytes(16).toString('hex');
  let buf = Buffer.alloc(0);
  let id = null;
  sock.setNoDelay(true);
  if (DEVICE_KEEPALIVE_MS > 0) sock.setKeepAlive(true, DEVICE_KEEPALIVE_MS);
  else sock.setKeepAlive(false);
  let idleTimer = null;
  let goneReason = 'offline';
  const armIdle = () => {
    if (DEVICE_IDLE_MS <= 0) return;
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      log(`device ${id || peer} sent nothing for ${DEVICE_IDLE_MS} ms - closing`);
      goneReason = 'idle';
      sock.destroy();
    }, DEVICE_IDLE_MS);
  };
  log(`device connect ${peer}`);
  sock.write(JSON.stringify({ type: 'CHALLENGE', nonce }) + '\n');

  const helloTimer = setTimeout(() => { log(`device ${peer} hello timeout`); sock.destroy(); }, HELLO_TIMEOUT_MS);

  const onHandshake = (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    const nl = buf.indexOf(0x0a);
    if (nl < 0) { if (buf.length > 1024) sock.destroy(); return; }
    const line = buf.subarray(0, nl).toString('utf8');
    const rest = buf.subarray(nl + 1);
    clearTimeout(helloTimer);
    let msg;
    try { msg = JSON.parse(line); } catch { msg = {}; }
    const cfg = has(devices, msg.deviceId) ? devices[msg.deviceId] : null;
    const want = cfg && crypto.createHmac('sha256', cfg.secret).update(`${msg.deviceId}|${nonce}`).digest('hex');
    if (msg.type !== 'BRIDGE_HELLO' || !cfg || !safeEqualHex(msg.signature, want)) {
      log(`device ${peer} rejected (id=${msg.deviceId})`);
      emit('device_rejected', { deviceId: typeof msg.deviceId === 'string' ? msg.deviceId : null, peer });
      sock.end(JSON.stringify({ status: 'error', reason: 'auth' }) + '\n');
      return;
    }
    id = msg.deviceId;
    const link = links[id];
    if (link.dev) {
      log(`device ${id}: replacing old connection`);
      const old = link.dev;
      link.dev = null;
      old.destroy();
      dropClient(id, 'device reconnected');
    }
    link.dev = sock;
    link.transport = 'tcp';
    link.peer = peer;
    link.since = link.lastSeen = new Date().toISOString();
    link.boot = cleanBoot(msg.boot);
    sock.write(JSON.stringify({ status: 'ok' }) + '\n');
    const b = link.boot;
    logOnline(id, peer, 'tcp');
    emit('device_online', b ? { deviceId: id, peer, transport: 'tcp', boot: b } : { deviceId: id, peer, transport: 'tcp' });
    sock.removeListener('data', onHandshake);
    armIdle();
    sock.on('data', (d) => {
      armIdle();
      link.lastSeen = new Date().toISOString();
      if (LOG_FRAMES) log(`${id} meter->client ${d.length} B: ${hex(d)}`);
      if (link.client) { link.client.write(d); link.session.down += d.length; }
      else log(`${id} no client connected - ${d.length} B dropped`);
    });
    if (rest.length) sock.emit('data', rest);
  };
  sock.on('data', onHandshake);
  sock.on('close', () => {
    clearTimeout(helloTimer);
    clearTimeout(idleTimer);
    if (id && has(links, id) && links[id].dev === sock) deviceGone(id, goneReason);
  });
  sock.on('error', (e) => log(`device ${id || peer} error ${e.message}`));
}).listen(DEVICE_PORT, DEVICE_HOST, () => log(`devices: listening on [${DEVICE_HOST}]:${DEVICE_PORT}`
  + ` (TCP keepalive ${DEVICE_KEEPALIVE_MS > 0 ? DEVICE_KEEPALIVE_MS + ' ms' : 'off'},`
  + ` idle close ${DEVICE_IDLE_MS > 0 ? DEVICE_IDLE_MS + ' ms' : 'off'})`));

function logOnline(id, peer, transport) {
  const b = links[id].boot, cfg = devices[id];
  log(`device ${id} online (${transport}) ${peer}` + (cfg.localPort ? ` -> legacy clients on ${CLIENT_HOST}:${cfg.localPort}` : '')
    + (b ? ` (boot: ${b.reason}, up ${b.uptime_s ?? '?'} s, login ${b.login ?? '?'}, open fails ${b.open_fails ?? '?'},`
      + ` re-attaches ${b.reattaches ?? '?'}, modem restarts ${b.modem_restarts ?? '?'})` : ''));
}

// ---------------- Device side, UDP (firmware server mode) --------------------
// Canonical text form of an address, so "2405:203:4B3C:6F::10" from the board
// equals Node's "2405:203:4b3c:6f::10"; IPv4-mapped "::ffff:1.2.3.4" -> "1.2.3.4".
function canonIp(ip) {
  if (typeof ip !== 'string') return '';
  ip = ip.trim().replace(/^::ffff:(?=\d+\.\d+\.\d+\.\d+$)/i, '');
  if (net.isIPv4(ip)) return ip;
  if (!net.isIPv6(ip)) return '';
  try { return new URL(`http://[${ip}]/`).hostname.slice(1, -1); } catch { return ''; }
}

const udpPeers = new Map();       // "address|port" -> deviceId, for boards online over UDP
let udpSock = null;
let udpUnknownLogged = 0;

function udpDevice(id, address, port) {
  const key = `${address}|${port}`;
  const dev = {
    transport: 'udp', key, timer: null, destroyed: false,
    write(d) { for (let i = 0; i < d.length; i += UDP_MAX) udpSock.send(d.subarray(i, i + UDP_MAX), port, address); },
    destroy() {
      if (dev.destroyed) return;
      dev.destroyed = true;
      clearTimeout(dev.timer);
      if (udpPeers.get(key) === id) udpPeers.delete(key);
    },
    arm() {
      clearTimeout(dev.timer);
      if (UDP_OFFLINE_MS <= 0) return;
      dev.timer = setTimeout(() => {
        if (has(links, id) && links[id].dev === dev) {
          log(`device ${id}: no announce for ${UDP_OFFLINE_MS} ms`);
          deviceGone(id, 'idle');
        }
        dev.destroy();
      }, UDP_OFFLINE_MS);
    },
  };
  return dev;
}

function onAnnounce(msg, rinfo, key, peer) {
  const id = msg && msg.deviceId;
  const cfg = has(devices, id) ? devices[id] : null;
  const shape = cfg && typeof msg.boot_id === 'string' && /^[0-9a-f]{8}$/.test(msg.boot_id)
    && Number.isInteger(msg.seq) && msg.seq > 0 && typeof msg.ip === 'string' && msg.ip.length <= 64;
  const want = shape && crypto.createHmac('sha256', cfg.secret).update(`${id}|${msg.boot_id}|${msg.seq}|${msg.ip}`).digest('hex');
  const ipOk = !UDP_CHECK_IP || (shape && canonIp(msg.ip) !== '' && canonIp(msg.ip) === canonIp(rinfo.address));
  if (!shape || !safeEqualHex(msg.signature, want) || !ipOk) {
    log(`udp ${peer} announce rejected (id=${id}${shape && !ipOk ? `, ip ${msg.ip} is not the source` : ''})`);
    emit('device_rejected', { deviceId: typeof id === 'string' ? id : null, peer, transport: 'udp' });
    return;
  }
  const link = links[id];
  if (link.udpBoot === msg.boot_id && msg.seq <= link.udpSeq) {
    log(`udp ${id} announce seq ${msg.seq} not newer than ${link.udpSeq} - ignored`);
    return;
  }
  const now = new Date().toISOString();
  link.udpBoot = msg.boot_id;
  link.udpSeq = msg.seq;
  link.boot = cleanBoot(msg.boot);
  link.lastSeen = now;
  const cur = link.dev;
  if (cur && cur.transport === 'udp' && cur.key === key) { cur.arm(); return; }   // still online there
  if (cur) {
    log(`device ${id}: replacing old connection`);
    link.dev = null;
    cur.destroy();
    dropClient(id, 'device reconnected');
  }
  const dev = udpDevice(id, rinfo.address, rinfo.port);
  udpPeers.set(key, id);
  link.dev = dev;
  link.transport = 'udp';
  link.peer = peer;
  link.since = now;
  dev.arm();
  logOnline(id, peer, 'udp');
  const b = link.boot;
  emit('device_online', b ? { deviceId: id, peer, transport: 'udp', boot: b } : { deviceId: id, peer, transport: 'udp' });
}

const ANNOUNCE_PREFIX = Buffer.from('{"type":"BRIDGE_ANNOUNCE"');

if (UDP_PORT > 0) {
  udpSock = dgram.createSocket({ type: net.isIPv6(DEVICE_HOST) ? 'udp6' : 'udp4' });
  udpSock.on('error', (e) => log(`udp error ${e.message}`));
  udpSock.on('message', (d, rinfo) => {
    const key = `${rinfo.address}|${rinfo.port}`;
    const peer = `[${rinfo.address}]:${rinfo.port}`;
    if (d.length >= ANNOUNCE_PREFIX.length && d.subarray(0, ANNOUNCE_PREFIX.length).equals(ANNOUNCE_PREFIX)) {
      let msg = null;
      try { msg = JSON.parse(d.toString('utf8')); } catch { /* rejected below */ }
      return onAnnounce(msg || {}, rinfo, key, peer);
    }
    const id = udpPeers.get(key);
    const link = id && has(links, id) ? links[id] : null;
    if (!link || !link.dev || link.dev.key !== key) {
      if (Date.now() - udpUnknownLogged > 60000) { udpUnknownLogged = Date.now(); log(`udp ${peer}: ${d.length} B from no online device - dropped`); }
      return;
    }
    link.dev.arm();
    link.lastSeen = new Date().toISOString();
    if (LOG_FRAMES) log(`${id} meter->client ${d.length} B: ${hex(d)}`);
    if (link.client) { link.client.write(d); link.session.down += d.length; }
    else log(`${id} no client connected - ${d.length} B dropped`);
  });
  udpSock.bind(UDP_PORT, DEVICE_HOST, () => log(`devices: UDP on [${DEVICE_HOST}]:${UDP_PORT}`
    + ` (offline after ${UDP_OFFLINE_MS} ms without announce, ip check ${UDP_CHECK_IP ? 'on' : 'off'})`));
}

function deviceGone(id, reason) {
  const link = links[id];
  const peer = link.peer;
  link.dev = null;
  link.transport = null;
  link.peer = link.since = null;
  log(`device ${id} ${reason}`);
  emit('device_offline', { deviceId: id, peer, reason });
  dropClient(id, `device ${reason}`);
}

// ---------------- Client sessions -------------------------------------------
function dropClient(id, reason) {
  const c = has(links, id) && links[id].client;
  if (c) { log(`${id}: closing client (${reason})`); c.destroy(); }
}

// Attach socket c (already past any OPEN line) as the device's client; `rest`
// holds bytes that arrived after the OPEN line and go to the meter.
function attachClient(id, c, via, rest) {
  const link = links[id];
  const peer = `[${c.remoteAddress}]:${c.remotePort}`;
  const session = { via, peer, since: new Date().toISOString(), up: 0, down: 0 };
  const started = Date.now();
  link.client = c;
  link.session = session;
  c.setNoDelay(true);
  if (CLIENT_IDLE_MS > 0) {
    c.setTimeout(CLIENT_IDLE_MS, () => { log(`${id}: client idle ${CLIENT_IDLE_MS} ms - closing`); c.destroy(); });
  }
  log(`${id}: client connected via ${via} ${peer}`);
  emit('session_open', { deviceId: id, via, peer });
  const toMeter = (d) => {
    if (LOG_FRAMES) log(`${id} client->meter ${d.length} B: ${hex(d)}`);
    if (link.dev) { link.dev.write(d); session.up += d.length; }
  };
  c.on('data', toMeter);
  c.on('close', () => {
    if (link.client === c) { link.client = null; link.session = null; }
    log(`${id}: client closed (${session.up} B up, ${session.down} B down)`);
    emit('session_close', { deviceId: id, via, peer, up: session.up, down: session.down, ms: Date.now() - started });
  });
  c.on('error', () => {});
  if (rest && rest.length) toMeter(rest);
}

// Router port: {"type":"OPEN","deviceId":".."}\n then raw bytes
function routerReply(c, status, reason) {
  c.end(JSON.stringify(reason ? { status, reason } : { status }) + '\n');
}

if (ROUTER_PORT > 0) net.createServer((c) => {
  let buf = Buffer.alloc(0);
  c.on('error', () => {});
  const timer = setTimeout(() => routerReply(c, 'error', 'bad_request'), OPEN_TIMEOUT_MS);
  const onOpen = (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    const nl = buf.indexOf(0x0a);
    if (nl < 0) {
      if (buf.length > 1024) { clearTimeout(timer); c.removeListener('data', onOpen); routerReply(c, 'error', 'bad_request'); }
      return;
    }
    clearTimeout(timer);
    c.removeListener('data', onOpen);
    let msg;
    try { msg = JSON.parse(buf.subarray(0, nl).toString('utf8')); } catch { msg = {}; }
    const id = msg && msg.deviceId;
    if (!msg || msg.type !== 'OPEN' || typeof id !== 'string') return routerReply(c, 'error', 'bad_request');
    if (!has(links, id)) return routerReply(c, 'error', 'unknown');
    const link = links[id];
    if (!link.dev) { log(`${id}: router client refused - device offline`); return routerReply(c, 'error', 'offline'); }
    if (link.client) { log(`${id}: router client refused - busy (${link.session.via})`); return routerReply(c, 'error', 'busy'); }
    c.write(JSON.stringify({ status: 'ok' }) + '\n');
    attachClient(id, c, 'router', buf.subarray(nl + 1));
  };
  c.on('data', onOpen);
}).listen(ROUTER_PORT, CLIENT_HOST, () => log(`router: DLMS clients on ${CLIENT_HOST}:${ROUTER_PORT}`));

// Legacy: one port per device that has "localPort".  deviceId -> { port, server }
const legacy = {};

function openLegacy(id, port) {
  const server = net.createServer((c) => {
    c.on('error', () => {});
    const link = has(links, id) && links[id];
    if (!link || !link.dev) { log(`${id}: client refused - device offline`); c.end(); return; }
    if (link.client) {
      if (link.session.via !== 'legacy') { log(`${id}: legacy client refused - busy (${link.session.via})`); c.end(); return; }
      // Newest legacy client wins: a dead/half-closed old one must not block the meter.
      log(`${id}: new client replaces old one`);
      link.client.destroy();
    }
    attachClient(id, c, 'legacy');
  });
  server.on('error', (e) => log(`${id}: legacy port ${port} error ${e.message}`));
  server.listen(port, CLIENT_HOST, () => log(`${id}: legacy DLMS clients on ${CLIENT_HOST}:${port}`));
  legacy[id] = { port, server };
}

function closeLegacy(id) {
  const l = legacy[id];
  if (!l) return;
  l.server.close();
  delete legacy[id];
  log(`${id}: legacy port ${l.port} closed`);
}

// Bring links and legacy ports in line with `devices`. Removed devices are
// disconnected; a changed secret applies from the device's next connect.
function applyDevices(next) {
  const added = [], removed = [], changed = [];
  for (const id of Object.keys(links)) {
    if (has(next, id)) continue;
    removed.push(id);
    if (links[id].dev) { const s = links[id].dev; deviceGone(id, 'removed'); s.destroy(); }
    closeLegacy(id);
    delete links[id];
  }
  for (const [id, cfg] of Object.entries(next)) {
    if (!has(links, id)) { links[id] = newLink(); added.push(id); }
    else if (devices[id].secret !== cfg.secret || (devices[id].localPort || null) !== (cfg.localPort || null)) changed.push(id);
  }
  devices = next;
  // close changed ports first so a port can move from one device to another
  for (const id of Object.keys(legacy)) {
    if (legacy[id].port !== (devices[id] && devices[id].localPort)) closeLegacy(id);
  }
  for (const [id, cfg] of Object.entries(devices)) {
    if (cfg.localPort && !legacy[id]) openLegacy(id, cfg.localPort);
  }
  return { added, removed, changed };
}

applyDevices(devices);

function reload(why) {
  let next;
  try { next = loadDevices(); } catch (e) {
    log(`reload (${why}) failed, keeping old config: ${e.message}`);
    emit('config_error', { error: e.message });
    return;
  }
  const r = applyDevices(next);
  log(`reload (${why}): ${Object.keys(devices).length} devices, +${r.added.length} -${r.removed.length} ~${r.changed.length}`);
  emit('config_reload', { devices: Object.keys(devices).length, ...r });
}

const RELOAD_POLL_MS = parseInt(env('RELOAD_POLL_MS', '2000'), 10);
if (RELOAD_POLL_MS > 0) {
  fs.watchFile(devicesFile, { interval: RELOAD_POLL_MS }, (cur, prev) => {
    if (cur.mtimeMs !== prev.mtimeMs || cur.size !== prev.size) reload('file changed');
  });
}
process.on('SIGHUP', () => reload('SIGHUP'));

// ---------------- Status HTTP -----------------------------------------------
function deviceStatus(id) {
  const l = links[id];
  return {
    deviceId: id, online: !!l.dev, transport: l.transport, since: l.since, peer: l.peer, lastSeen: l.lastSeen,
    session: l.session ? { via: l.session.via, since: l.session.since } : null,
    boot: l.boot || null,
  };
}

if (STATUS_PORT > 0) http.createServer((req, res) => {
  const json = (code, body) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(body)); };
  if (req.method !== 'GET') return json(405, { error: 'method' });
  const url = req.url.split('?')[0];
  if (url === '/health') {
    const all = Object.keys(links);
    return json(200, { ok: true, devices: all.length, online: all.filter((id) => links[id].dev).length,
      deviceKeepaliveMs: DEVICE_KEEPALIVE_MS, deviceIdleMs: DEVICE_IDLE_MS, udpPort: UDP_PORT, udpOfflineMs: UDP_OFFLINE_MS });
  }
  if (url === '/devices') return json(200, Object.keys(links).map(deviceStatus));
  if (url === '/events') {
    res.writeHead(200, { 'Content-Type': 'application/x-ndjson', 'Cache-Control': 'no-cache' });
    res.write(JSON.stringify({ ts: new Date().toISOString(), type: 'hello' }) + '\n');
    listeners.add(res);
    req.on('close', () => listeners.delete(res));
    return;
  }
  json(404, { error: 'not found' });
}).listen(STATUS_PORT, CLIENT_HOST, () => log(`status: http://${CLIENT_HOST}:${STATUS_PORT}/devices`));
