# NB-IoT Transparent TCP Bridge for DLMS — Plan

Goal: the head-end (server) speaks DLMS/HDLC to the meter as if it were on a
local serial port. The ESP32-S3 + BC65 board forwards bytes both ways and
does not parse DLMS.

```
 DLMS client (server side)          NB-IoT (Jio, IPv6)           AMR board                     Meter
 ┌───────────────────────┐   TCP   ┌──────────┐  UART2 9600  ┌──────────────┐ UART1 9600  ┌────────┐
 │ dlms_worker / Gurux   │◄───────►│  BC65    │◄────────────►│  ESP32-S3    │◄───────────►│ RS-232 │
 │ (HDLC frames)         │         │ TX17 RX18│              │  bridge loop │ RX5 TX4 DTR6│  DLMS  │
 └───────────────────────┘         └──────────┘              └──────────────┘ (MAX3232)   └────────┘
```

## 1. Hardware (confirmed)

| Signal | GPIO | Source / note |
|---|---|---|
| Modem UART TX (ESP→BC65) | 17 | client/firmware/config.h |
| Modem UART RX (BC65→ESP) | 18 | config.h, tested: modem answers |
| Modem PWRKEY | 10 | modem.ino — 800 ms HIGH pulse = power on/off |
| Meter UART RX | 5 | firmware.ino `RXD1_DEFAULT` |
| Meter UART TX | 4 | firmware.ino `TXD1_DEFAULT` |
| Meter DTR | 6 | LOW = asserted (MAX3232 inverts), hold LOW while linked |
| HARD_RESET / WAKE_UP / POWER_FAIL / PUSH_DATA / NIC_READY | 47 / 48 / 38 / 36 / 37 | NIC interface |

Meter link: 9600 8N1, HDLC, client 0x20 (byte 0x41), server logical 1
(byte 0x03), LLS password.

Test meter (verified 2026-11-29 with `dlms_meter_test`): Avon Meters Pvt. Ltd.,
S/N 9120944, LLS password `Hello`. Negotiated: HDLC max info 128 bytes TX/RX,
window 1; AARE conformance 00 10 14 (get, set, selective access, block
transfer), **server max receive PDU 110 bytes**. So every request/reply is
one small HDLC frame and long profiles arrive as many blocks — each block is
one NB-IoT round trip, which sets the read time of a profile.

Notes:
- GPIO 19/20 are USB — never use them for UARTs (that was the boot loop).
- GPIO 33–37 are wired to the module's octal PSRAM. Pins 36/37 work only
  while PSRAM is disabled; client/firmware builds with `PSRAM=opi`, so these
  NIC pins conflict with that build. Needs a hardware decision.

## 2. Connection direction — device dials out

The EC200U bridge was a TCP **server** (head-end connects in). For NB-IoT
that is not practical: the operator normally blocks inbound connections, and
the modem sleeps (PSM/eDRX). So:

1. ESP32 opens TCP to the bridge server (`AT+QIOPEN`, IPv6).
2. First message = **HELLO** line: `{"type":"BRIDGE_HELLO","deviceId":..,"ts":..,"signature":..}\n`
   (HMAC-SHA256 with the device secret, same scheme as today's TIME_SYNC).
3. Server answers `{"status":"ok"}\n`. From here the socket is **raw bytes**.
4. Server-side broker maps deviceId → socket; the DLMS worker writes HDLC
   frames into it and reads the replies.
5. Idle keep-alive every N min (HDLC-free: server ignores while idle, or a
   short TCP-level ping line before the raw phase). On drop → reconnect with
   backoff.

## 3. Device bridge loop

```
TCP rx (+QIURC "recv") ── AT+QIRD ──► bytes ──► assert DTR ──► Meter UART TX
Meter UART RX ──► buffer ──► 200 ms silence (or 0x7E close + length match)
              ──► AT+QISEND=0,<len> ──► TCP
```

- Frame end: 200 ms UART silence (proven on EC200U). Optional faster path:
  HDLC length field says the frame is complete → send at once.
- Binary safety: use `AT+QISEND=0,<len>` (length-delimited) and
  `AT+QIRD=0,<n>`; if 0x1A/0x0D bytes cause trouble, switch to hex mode
  (`AT+QICFG="dataformat",1,1`) — verify on BC65 firmware BC65PBR02A02.
- Max chunk per QISEND: keep ≤ 512 bytes (check BC65 limit); split longer
  meter replies.
- No DLMS parsing on the device. DTR held LOW while the link is up.
- Power: modem in PSM between read windows is a later step; first version
  stays connected.

## 4. Server side

- Add a **reverse-connect listener** to the DLMS worker (or a small broker):
  accepts device sockets, verifies HELLO, exposes each device as a stream
  (or a local TCP port per device, like the Director relay on :4059).
- Increase DLMS timeouts: NB-IoT RTT is 1–10 s. Use HDLC wait ≥ 15 s,
  1–2 retries, smaller max info field (e.g. 256) so each frame fits one send.

## 5. Test steps

| # | Test | Sketch / tool | Pass |
|---|---|---|---|
| 1 | Modem + network + TCP | `nb_iot_test` | `+QIOPEN: 0,0`, SEND OK |
| 2 | Meter RS-232 + DLMS | `dlms_meter_test` option 1 | UA, AARE accepted, serial no. read — **PASSED 2026-11-29** |
| 3 | Transparent path over USB | `dlms_meter_test` option `b` + Gurux Director on the COM port | Director reads the meter — **PASSED 2026-11-29** (PC script replayed SNRM/AARQ/GET/GET/DISC: 5/5 replies byte-identical, 270–350 ms each incl. 200 ms silence) |
| 4 | Transparent path over NB-IoT | `nb_iot_bridge` + `bridge_broker.js` on banuch:5000 + `dlms_replay.js` | same reads over TCP — **PASSED 2026-11-29**: SNRM/AARQ/GET sn/GET clock/DISC all answered, FCS ok, S/N 9120944, 1.0–1.2 s per round trip |
| 5 | Soak | `server/tools/soak.js` (dlms_replay every 15 min, CSV + summary) + `firmware/tools/board_log.ps1` (board serial log) | ≥ 95 % reads ok, never 2 failures in a row — started 2026-11-29 |
| 6 | Association view via Gurux | `server/dlms_worker/dlms_worker.py` (`npm run objects`) through the broker | every object of 0.0.40.0.0.255 listed with OBIS, class, version, description — offline test vs fake Gurux meter passes (`npm run test:worker`); live run pending |
| 7 | Read chosen OBIS codes via Gurux | `server/dlms_worker/obis_reader.py` (`npm run read`, list in `dlms_worker/obis_list.json`) through the broker | serial, clock, V/I/PF/Hz, kWh/kVAh, MD read with scaler/unit; profile generic by date range (`--from/--to`) — offline test vs fake Gurux meter passes (`npm run test:reader`) — **live PASSED 2026-11-30**: all 13 objects of `obis_list.example.json` read from S/N 9120944 through the broker in 32.5 s (association 2.4 s); class ids match the meter. Energy/MD come in Wh / W (DLMS units), e.g. 23640810 Wh = 23 640.81 kWh, MD 380 W; meter clock read 14:11:07 vs server 15:20:20 — check the meter time; profiles not yet read live |

## 6. Deploy (test 4)

Broker runs on `banuch` (Vultr, `2401:c080:2400:1480:5400:6ff:fe3d:7402` / 65.20.77.137); IPv6 inbound must work, Jio NB-IoT is IPv6-only, devices on TCP **5000** (`DEVICE_PORT=5000`).

1. Copy the `server/` folder (with your `devices.json`) to the server.
2. Open inbound TCP 5000 (IPv6) in the server firewall / cloud network security group.
3. `DEVICE_PORT=5000 node bridge_broker.js devices.json` — wait for `device TEST_DEVICE_001 online`.
4. On the server: `node tools/dlms_replay.js 4059 Hello` (or `npm run replay`) → expect `TEST 4 PASSED`.
   Gurux Director instead: from a PC, `ssh -N -L 4059:localhost:4059 <user>@<server>`,
   then Director → TCP `localhost:4059`, HDLC, client 32 / server 1, LLS `Hello`,
   wait time ≥ 15 s.
5. Object list (all OBIS codes): `pip install -r dlms_worker/requirements.txt`, then `npm run objects`
   (`--values` also reads Data/Register/Clock values, `--csv objects.csv` saves the list, `--trace` shows frames).
6. Chosen OBIS codes: `cp dlms_worker/obis_list.example.json dlms_worker/obis_list.json`, edit the list
   (OBIS + class id; take class ids from `npm run objects -- --csv objects.csv`), then `npm run read`
   (`--obis 1.0.32.7.0.255:3` adds one code, `--from/--to` reads a profile range, `--csv`/`--json` save,
   `--loop 900` repeats every 15 min). Each attribute is one NB-IoT round trip (~1 s).

`server/devices.json` and `firmware/nb_iot_bridge/secrets.h` hold the test secret (both git-ignored); for
production, put per-device credentials in NVS `amr_cfg` (`device_id`,
`shared_secret`) instead.

## 7. Open questions

1. ~~Bridge server host/port~~ — decided: banuch (Vultr), device port 5000 (passes the Vultr IPv6 firewall; 4100 does not).
2. HELLO auth: reuse the existing device secret / NVS `amr_cfg` keys?
3. Is the modem on this board always BC65, or also EC200U (client/firmware)? AT sets differ.
4. PSRAM vs NIC pins 36/37 (see §1).
