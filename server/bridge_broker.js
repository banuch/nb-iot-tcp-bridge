#!/usr/bin/env node
// =============================================================================
//  bridge_broker.js -- server side of the NB-IoT DLMS transparent bridge
//
//  Devices dial IN on DEVICE_PORT (default 5000):
//    broker -> {"type":"CHALLENGE","nonce":"<32 hex>"}\n
//    device -> {"type":"BRIDGE_HELLO","deviceId":"..","signature":"<hex>"}\n
//              signature = HMAC-SHA256(secret, deviceId + "|" + nonce)
//    broker -> {"status":"ok"}\n            (or {"status":"error",...} + close)
//  then raw bytes both ways.
//
//  DLMS clients (Gurux Director, dlms_worker, ...) connect to the device's
//  local port from devices.json (e.g. 127.0.0.1:4059) and talk HDLC as if
//  the meter were on a TCP serial server. One client per device at a time;
//  a new client replaces the old one.
//
//  Usage:  node bridge_broker.js [devices.json]
//  Env:    DEVICE_PORT=5000  DEVICE_HOST=::  CLIENT_HOST=127.0.0.1
// =============================================================================
'use strict';
const net = require('net');
const fs = require('fs');
const crypto = require('crypto');

const DEVICE_PORT = parseInt(process.env.DEVICE_PORT || '5000', 10);
const DEVICE_HOST = process.env.DEVICE_HOST || '::';
const CLIENT_HOST = process.env.CLIENT_HOST || '127.0.0.1';
const HELLO_TIMEOUT_MS = 30000;   // NB-IoT is slow; challenge -> hello can take seconds
const devicesFile = process.argv[2] || __dirname + '/devices.json';

// devices.json: { "<deviceId>": { "secret": "...", "localPort": 4059 }, ... }
const devices = JSON.parse(fs.readFileSync(devicesFile, 'utf8'));

const log = (...a) => console.log(new Date().toISOString(), ...a);
const hex = (b, max = 64) => b.subarray(0, max).toString('hex').replace(/(..)/g, '$1 ').trim() + (b.length > max ? ' ...' : '');

// deviceId -> { dev: socket|null, client: socket|null }
const links = {};
for (const id of Object.keys(devices)) links[id] = { dev: null, client: null };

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
  sock.setKeepAlive(true, 60000);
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
    const cfg = devices[msg.deviceId];
    const want = cfg && crypto.createHmac('sha256', cfg.secret).update(`${msg.deviceId}|${nonce}`).digest('hex');
    if (msg.type !== 'BRIDGE_HELLO' || !cfg || !safeEqualHex(msg.signature, want)) {
      log(`device ${peer} rejected (id=${msg.deviceId})`);
      sock.end(JSON.stringify({ status: 'error', reason: 'auth' }) + '\n');
      return;
    }
    id = msg.deviceId;
    const link = links[id];
    if (link.dev) { log(`device ${id}: replacing old connection`); link.dev.destroy(); }
    link.dev = sock;
    sock.write(JSON.stringify({ status: 'ok' }) + '\n');
    log(`device ${id} online ${peer} -> clients on ${CLIENT_HOST}:${cfg.localPort}`);
    sock.removeListener('data', onHandshake);
    sock.on('data', (d) => {
      log(`${id} meter->client ${d.length} B: ${hex(d)}`);
      if (link.client) link.client.write(d);
      else log(`${id} no client connected - ${d.length} B dropped`);
    });
    if (rest.length) sock.emit('data', rest);
  };
  sock.on('data', onHandshake);
  sock.on('close', () => {
    clearTimeout(helloTimer);
    if (id && links[id].dev === sock) { links[id].dev = null; log(`device ${id} offline`); }
  });
  sock.on('error', (e) => log(`device ${id || peer} error ${e.message}`));
}).listen(DEVICE_PORT, DEVICE_HOST, () => log(`devices: listening on [${DEVICE_HOST}]:${DEVICE_PORT}`));

// ---------------- Client side (one port per device) ------------------------
for (const [id, cfg] of Object.entries(devices)) {
  net.createServer((c) => {
    const link = links[id];
    if (!link.dev) { log(`${id}: client refused - device offline`); c.end(); return; }
    // Newest client wins: a dead/half-closed old client must not block the meter.
    if (link.client) { log(`${id}: new client replaces old one`); link.client.destroy(); }
    link.client = c;
    c.setNoDelay(true);
    log(`${id}: client connected`);
    c.on('data', (d) => {
      log(`${id} client->meter ${d.length} B: ${hex(d)}`);
      if (link.dev) link.dev.write(d);
    });
    c.on('close', () => { if (link.client === c) link.client = null; log(`${id}: client closed`); });
    c.on('error', () => {});
  }).listen(cfg.localPort, CLIENT_HOST, () => log(`${id}: DLMS clients on ${CLIENT_HOST}:${cfg.localPort}`));
}
