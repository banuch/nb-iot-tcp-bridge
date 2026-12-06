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

### Server mode (optional, LINK_MODE=1): UDP

In server mode the board does not dial the broker over TCP. Instead it keeps a **UDP socket** open, and the server can send to it at any time. A build flag picks the mode (`firmware\build.bat nb_iot_bridge COM22 all server`, or `-DLINK_MODE=1`). A setting in NVS `amr_cfg` wins over the build flag. To change it, use the USB serial commands below; the board saves the setting and restarts.

**Why UDP and not TCP.** On 2026-12-06 we tested the board:
- **No TCP listener.** BC65PBR02A02 lists `"TCP LISTENER"` in `AT+QIOPEN=?`, but rejects every form with `+CME ERROR: 53`. We tried bind addresses `::`, `127.0.0.1` and its own IP, IPv4 and IPv6, and remote ports 0 and 1.
- **UDP works both ways.** A UDP socket on local port 4059 received datagrams that the VM sent unasked; Jio delivers them because the SIMs are whitelisted to the VM. The board's datagrams reached the VM too.

| Command | Effect |
|---|---|
| `show` | print IP address, mode, UDP port, peer |
| `mode client` / `mode server` | NVS `link_mode` |
| `port 4059` | NVS `listen_port`, the board's UDP port (default 4059) |
| `peer <ip> [port]` | NVS `peer_ip` / `peer_port`, the broker (default banuch IPv6, UDP 5000) |
| `restart` | restart the board |
| `ip` | ask the modem and print the board's IP address (also printed as `[NET] IP address` at every attach and by `show`) |
| `hold` / `run` | pause / resume the bridge (modem left alone, for debugging) |
| `at <AT command>` | send one AT command to the modem, print its lines for 5 s |

- **The socket.** After attach, the board runs `AT+QIOPEN=1,0,"UDP","<peer_ip>",<peer_port>,<listen_port>,0,1`. The socket is tied to the peer. Together with Jio's whitelist this works as the allow list: the board cannot see who sent a datagram, because `+QIRD` does not report the sender.
- **Data.** Each datagram goes to the meter. The meter's reply is collected until there is `BRIDGE_SILENCE_MS` of silence, then sent back in datagrams of at most 512 B. Meter DTR is on while the socket is open. HDLC frames delimit themselves, and the DLMS client retries a lost datagram.
- **Announce.** At open and every 2 minutes, the board sends one line from the same socket:
  `{"type":"BRIDGE_ANNOUNCE","deviceId":..,"ip":..,"port":4059,"boot_id":"<8 hex>","seq":N,"boot":{..},"signature":HMAC(secret, deviceId|boot_id|seq|ip)}`.
  - `boot_id` is random for each ESP32 start, and `seq` counts up.
  - `boot` is the same report as in the HELLO.
  - The broker learns the board's address from the announce, so a new address after a re-attach is picked up by itself.
- **Health check.** Every 2 minutes, while quiet, the board checks the socket with `AT+QISTATE` and expects state 2. If the socket is gone, or `pdpdeact` arrives, the board re-attaches and reopens it. The recovery steps are the same as in client mode.
- **Broker.** `bridge_broker.js` also listens on **UDP `UDP_PORT`** (default: the same number as `DEVICE_PORT`, 5000).
  - **Accepting an announce:** the deviceId must be known, the signature must be correct, `ip` must equal the source address (`UDP_CHECK_IP=1`), and within one `boot_id` the `seq` must grow. A valid announce puts the device online at the source address and port.
  - **Data:** other datagrams from that address are meter bytes.
  - **Offline:** after `UDP_OFFLINE_MS` (390 s) without an announce, the board goes offline with reason `idle`.
  - **For clients and the HES** a UDP board looks like any other device: the same router, events and `/devices`, plus a `transport` field. **The HES needs no change.**
  - **Switching transport:** a TCP login replaces a UDP device, and the other way round.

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

### Link recovery

The modem is a BC65 (`BC65PBR02A02`) on the IPv6-only APN `JioIPIoT`. Checked on
the board on 2026-12-06: PSM and eDRX are off (`+CPSMS: 0`, `+CEDRXS: 0,...`), and
`AT+QIACT`/`AT+QIDEACT` are not supported. A pulse on `HARD_RESET` (GPIO47, active
low) restarts the modem (`RDY`).

A failed connect is first closed with `AT+QICLOSE=0`, because otherwise the modem
keeps retrying the same connection. The firmware waits up to 60 s for `+QIOPEN`.
The firmware counts failed connects in a row and resets the count after a
successful login:

| Failures | Action |
|----------|--------|
| 1-2 | retry (5 s, 10 s, ... up to 120 s) |
| 3 | re-attach: `AT+CFUN=0`, `AT+CFUN=1`, registration, `AT+CGATT=1` (only when the modem was registered and the open failed) |
| 5 | modem restart: full bring-up with the `HARD_RESET` pulse (PWRKEY if silent), and the count starts again |

Only boot and the restart step pulse `HARD_RESET`. A bring-up after "not registered"
leaves the modem searching, and registration may take up to 180 s (NB-IoT search
took over 2 minutes on 2026-12-06).

`+QIURC: "pdpdeact"` (the network dropped the data context) closes the link, and
the next attempt re-attaches first. Each bring-up logs the signal (`+CSQ`), the
serving cell (`+QENG`) and the address (`+CGPADDR`).

Seen on 2026-12-06: with a good signal (CSQ 26), the server received the
board's SYN and answered, but the SYN-ACK never reached the modem (half-open on
the server). Later, the SYN did not reach the server at all (`+QIOPEN: 0,566`).
These are operator-side faults that the firmware can only ride out.

### Watchdog and restart reports

Seen on 2026-12-06: the board logged in at 11:37:40 UTC and then went silent. It
did not run its 5-minute idle refresh, and it did not notice when the broker
closed the idle link at 11:44:40. It came back only after a manual reset (12:00:53).
The log capture stopped at the same moment, so the cause is not known. Since then:

- **Task watchdog.** When `loop()` makes no progress for 120 s (`WDT_TIMEOUT_MS`),
  the ESP32 restarts, and the modem comes up again with the `HARD_RESET` pulse.
  Every modem wait (each AT read, the registration loop, sends and reads) feeds
  the watchdog, so slow but working steps never trip it.
- **The USB log never blocks.** It uses a TX timeout of 0 and a 4 KB buffer, so
  a host that holds the port open but stops reading only loses log lines.
- **Link check.** While the link is up and quiet, the board asks for the socket
  state every 2 minutes (`AT+QISTATE=1,0`). If the modem no longer has the
  socket, or it is not connected, the board reopens it at once. An `ERROR`
  answer is ignored.
- **Restart report.** The HELLO carries
  `"boot":{"reason","uptime_s","login","open_fails","reattaches","modem_restarts"}`:
  - the ESP32 reset reason, for example `power_on` (also the reset button),
    `task_watchdog`, `panic` or `brownout`
  - the logins since boot (1 = the first after the restart)
  - the recovery counts since boot

  The broker logs it with the "online" line and shows it in `/devices` and in
  `device_online`. On the first login after a watchdog, crash or brown-out
  restart, the HES raises a `bridge_restart` warning on the board's meters.
  Older firmware sends no report, and nothing changes for it.
- **Long outages.** A board offline for longer than `--offline-warn` minutes (30)
  gets one `board_offline` warning per outage. Going offline sets `last_seen_at`,
  and the outage is counted from then. Short drops, such as the 5-minute idle
  refresh, raise nothing.

Test build: `-DWDT_TEST_HANG` hangs 3 minutes after the first login. The
watchdog must then restart the board, and the next HELLO reports `task_watchdog`.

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
3. ~~Is the modem on this board always BC65?~~ This board: BC65 (see §3, Link recovery). The client firmware's EC200U uses other AT commands.
4. PSRAM vs NIC pins 36/37 (see §1).
