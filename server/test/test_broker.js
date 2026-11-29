#!/usr/bin/env node
// Local test for bridge_broker.js: fake device (acts as meter) + DLMS client.
//   node test/test_broker.js   (or: npm test)
'use strict';
const net = require('net');
const crypto = require('crypto');
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEV_PORT = 14100, CLI_PORT = 14059;
const cfgPath = path.join(os.tmpdir(), 'bridge_test_devices.json');
fs.writeFileSync(cfgPath, JSON.stringify({ DEV1: { secret: 's3cret', localPort: CLI_PORT } }));

const SNRM = Buffer.from('7EA00703419 35A647E'.replace(/ /g, ''), 'hex');
const UA = Buffer.from('7EA020410373 3E9D818014050200800602008007040000000108040000 0001CE6A7E'.replace(/ /g, ''), 'hex');

const broker = spawn(process.execPath, [path.join(__dirname, '..', 'bridge_broker.js'), cfgPath], {
  env: { ...process.env, DEVICE_PORT: DEV_PORT, DEVICE_HOST: '127.0.0.1' }, stdio: ['ignore', 'pipe', 'inherit'] });
let brokerLog = '';
broker.stdout.on('data', (d) => { brokerLog += d; });

const results = [];
const check = (name, ok) => { results.push(ok); console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function fakeDevice(secret, meterReply) {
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
        const sig = crypto.createHmac('sha256', secret).update(`DEV1|${m.nonce}`).digest('hex');
        s.write(JSON.stringify({ type: 'BRIDGE_HELLO', deviceId: 'DEV1', signature: sig }) + '\n');
        state = 'hello';
      } else if (state === 'hello') {
        state = 'raw';
        resolve({ sock: s, status: m.status });
      }
    });
    s.on('close', () => resolve({ sock: s, status: 'closed' }));
  });
}

(async () => {
  await sleep(500);

  const bad = await fakeDevice('wrong', UA);
  check('wrong secret is rejected', bad.status === 'error');
  bad.sock.destroy();

  const dev = await fakeDevice('s3cret', UA);
  check('right secret is accepted', dev.status === 'ok');
  await sleep(100);

  const reply = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1', () => c.write(SNRM));
    let got = Buffer.alloc(0);
    c.on('data', (d) => { got = Buffer.concat([got, d]); if (got.length >= UA.length) { c.end(); resolve(got); } });
    setTimeout(() => { c.destroy(); resolve(got); }, 2000);
  });
  check('client SNRM reaches meter and UA comes back byte-identical', reply.equals(UA));

  // binary safety: all 256 byte values round-trip device -> client
  const all = Buffer.from([...Array(256).keys()]);
  const echo = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1');
    let got = Buffer.alloc(0);
    c.on('data', (d) => { got = Buffer.concat([got, d]); if (got.length >= all.length) { c.end(); resolve(got); } });
    c.on('connect', () => setTimeout(() => dev.sock.write(all), 100));
    setTimeout(() => { c.destroy(); resolve(got); }, 2000);
  });
  check('all 256 byte values pass unchanged', echo.equals(all));

  dev.sock.destroy();
  await sleep(200);
  const refused = await new Promise((resolve) => {
    const c = net.connect(CLI_PORT, '127.0.0.1');
    c.on('close', () => resolve(true));
    setTimeout(() => resolve(false), 1500);
  });
  check('client refused while device offline', refused);

  broker.kill();
  const ok = results.every(Boolean);
  console.log(ok ? `\nALL ${results.length} PASSED` : '\nFAILED\n--- broker log ---\n' + brokerLog);
  process.exit(ok ? 0 : 1);
})();
