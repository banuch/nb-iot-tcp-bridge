# Runbook: NB-IoT bridge + HES

How to set up, run, check and troubleshoot the whole system: board firmware,
broker, HES database and HES service. Server commands are for `banuch` (Ubuntu,
`ssh vultr-vm`, root, repo in `~/nb-iot-tcp-bridge`). Board commands are for the
Windows PC with the AMR board on USB (COM22).

## 1. The system at a glance

```
meter ──RS-232── ESP32-S3 + BC65 board ──NB-IoT / IPv6──► broker (node)        ──► HES service (python) ──► PostgreSQL
        9600 8N1   dials OUT to banuch:5000                 :5000 boards               reads meters                hes
        RX5 TX4 DTR6  HMAC challenge login                  :4100 router (by ID)      on a schedule
                                                            :4101 status / events     hes_cli.py: provisioning, reports
```

| Port on banuch | Bound to | Used by |
|---|---|---|
| 5000 | all, **IPv6 must be open in every firewall** (Jio is IPv6-only) | boards dial in |
| 4100 | 127.0.0.1 | HES service, `--device` CLIs: `{"type":"OPEN","deviceId":".."}` then raw DLMS |
| 4101 | 127.0.0.1 | `GET /health`, `/devices`, `/events` |
| 4059 (per device, optional) | 127.0.0.1 | Gurux Director (raw HDLC, legacy) |
| 5432 | localhost | PostgreSQL (`hes`, `hes_test`) |

Files on the server (`~/nb-iot-tcp-bridge/server`):

| File | What |
|---|---|
| `devices.json` | board ID → secret (+ optional `localPort`). Git-ignored. Written by `hes_cli.py export-devices` |
| `.hes_env` | `HES_DB` / `HES_TEST_DB` URLs with the DB password. Mode 600, git-ignored. Load with `set -a; . ./.hes_env; set +a` |
| `broker.log`, `hes.log` | logs |
| `.venv/` | Python venv (gurux_dlms, psycopg) |

## 2. One-time server setup

Done on `banuch` already; repeat on a new server.

```bash
apt install -y nodejs postgresql python3-venv
git clone https://github.com/banuch/nb-iot-tcp-bridge.git ~/nb-iot-tcp-bridge
cd ~/nb-iot-tcp-bridge/server
python3 -m venv .venv
.venv/bin/pip install -r dlms_worker/requirements.txt -r hes/requirements.txt

# database: role + DB + scratch DB for tests, URL in .hes_env
PW=$(openssl rand -hex 16)
sudo -u postgres psql -c "CREATE ROLE hes LOGIN PASSWORD '$PW'" \
  -c "CREATE DATABASE hes OWNER hes" -c "CREATE DATABASE hes_test OWNER hes"
umask 077; printf 'HES_DB=postgresql://hes:%s@127.0.0.1:5432/hes\nHES_TEST_DB=postgresql://hes:%s@127.0.0.1:5432/hes_test\n' "$PW" "$PW" > .hes_env

set -a; . ./.hes_env; set +a
.venv/bin/python hes/hes_cli.py init-db          # schema, safe to re-run (also upgrades)
```

TimescaleDB is optional: `init-db` uses it when installed, plain tables otherwise.

Update the code later with `git pull` on `master`. Restart the broker only if
`server/bridge_broker.js` changed; restart the HES service if `server/hes/` or
`server/dlms_worker/` changed.

## 3. Add a board and its meter

```bash
cd ~/nb-iot-tcp-bridge/server && set -a; . ./.hes_env; set +a
H=".venv/bin/python hes/hes_cli.py"

$H add-device BOARD_0002                          # prints a new secret: put it in the board
$H export-devices                                 # writes devices.json; the broker reloads it within 2 s
$H add-model AVON-3P --list dlms_worker/obis_list.json --manufacturer Avon   # once per meter model
$H add-meter 9120945 --model AVON-3P --device BOARD_0002 --password Hello
$H list devices                                   # also: meters, models, objects
```

The model's OBIS list: one entry per object (`obis`, `class`, `name`). Class 7
(profile generic) is read daily, class 8 is the clock (checked every visit),
the rest every 4 h. `"enabled": false` skips an entry. To change a model, edit
the list and run `add-model NAME --list FILE --replace`.

Disable a board without deleting it: `$H set-device BOARD_0002 --disable` and
`$H export-devices` (the broker disconnects it).

## 4. Board firmware (Windows PC)

Close the Arduino IDE Serial Monitor first, or uploads fail with "port busy".

```powershell
copy firmware\nb_iot_bridge\secrets.example.h firmware\nb_iot_bridge\secrets.h   # set BRIDGE_DEVICE_ID / BRIDGE_SHARED_SECRET
firmware\build.bat nb_iot_bridge COM22 upload       # compile + flash
firmware\build.bat nb_iot_bridge COM22 monitor      # log at 115200
```

NVS namespace `amr_cfg` (`device_id`, `shared_secret`) overrides `secrets.h`.
The server address is `BRIDGE_HOST` in `nb_iot_bridge.ino`.

A healthy start logs: `[MDM] registered + attached` → `[TCP] connected` →
`[AUTH] accepted` → `[BRIDGE] up - transparent mode`. The board reconnects by
itself after a drop (5 s, doubling to 120 s on repeated failures) and refreshes
its link after 5 min without traffic.

| Sketch | Use |
|---|---|
| `nb_iot_bridge` | production: dial-out transparent bridge |
| `tests\nb_iot_test` | modem checks; menu `2` = modem init, `5` = AT passthrough (`exit` to leave) |
| `tests\dlms_meter_test` | talk DLMS to the meter directly, no server |

Flashing a test sketch takes the meter offline until `nb_iot_bridge` is flashed back.

## 5. Start, stop, check

### Broker

```bash
cd ~/nb-iot-tcp-bridge/server
pgrep -af "node bridge_broker"                                       # running?
setsid -f node bridge_broker.js devices.json >> broker.log 2>&1 < /dev/null   # start
kill $(pgrep -f "node bridge_broker")                                # stop
curl -s 127.0.0.1:4101/health                                        # {"ok":true,"devices":1,"online":1,...}
curl -s 127.0.0.1:4101/devices                                       # per board: online, since, peer, session
curl -sN 127.0.0.1:4101/events                                       # live event stream (Ctrl+C)
grep -v -E "meter->client|client->meter" broker.log | tail -20       # log without the frame dumps
```

Settings (environment, set before `node`):

| Variable | Default | Meaning |
|---|---|---|
| `DEVICE_PORT` / `ROUTER_PORT` / `STATUS_PORT` | 5000 / 4100 / 4101 | ports (0 disables router/status) |
| `DEVICE_IDLE_MS` | 420000 | close a board that sent nothing for 7 min |
| `DEVICE_KEEPALIVE_MS` | 0 (off) | TCP keepalive; leave off (it dropped idle NB-IoT boards at ~70 s) |
| `CLIENT_IDLE_MS` | 300000 | close a DLMS client idle 5 min |
| `LOG_FRAMES` | 1 | `0` = no per-frame hex log |
| `RELOAD_POLL_MS` | 2000 | how often `devices.json` is checked for changes |

Do not start the broker with `cmd && setsid … &` over ssh: the session hangs.
Use `setsid -f` as a plain command, as above.

### HES service

```bash
cd ~/nb-iot-tcp-bridge/server && set -a; . ./.hes_env; set +a
pgrep -af "hes/hes_service.py"                                       # running?
setsid -f .venv/bin/python hes/hes_service.py >> hes.log 2>&1 < /dev/null    # start
pkill -f hes/hes_service.py                                          # stop (a cut-off read is retried on the next start)
tail -f hes.log                                                      # one line per meter visit
.venv/bin/python hes/hes_service.py --once                           # one pass, then exit (testing)
```

Main options (`--help` for all):

| Option | Default | Meaning |
|---|---|---|
| `--workers` | 20 | parallel meter visits |
| `--instant-every` | 240 | minutes between instant reads |
| `--profile-at` / `--profile-spread` | 00:30 / 180 | daily profile read, meter time zone, spread per meter (minutes) |
| `--backfill-days` | 2 | how far the first profile read goes back |
| `--frame-timeout` / `--first-frame-timeout` | 30 / 90 | seconds per DLMS frame / for the first frame of a session (radio paging) |
| `--busy-retry` / `--retry-base` | 5 min / 60 s | retry a busy meter / backoff base for link errors (max 60 min, 5 attempts) |
| `--meter-tz` | Asia/Kolkata | zone of meter clocks |

Neither the broker nor the HES service starts again after a server reboot yet
(no systemd units). After a reboot, start both by hand.

Only one program should read a meter at a time. A manual `obis_reader.py` /
Gurux session while the HES service runs makes the HES see "busy" (retried in
5 min). Stop the service for long manual tests.

## 6. Daily use

```bash
cd ~/nb-iot-tcp-bridge/server && set -a; . ./.hes_env; set +a
H=".venv/bin/python hes/hes_cli.py"
$H readings 9120944                    # latest values (kWh / kW), last clock drift, profile row count
$H enqueue 9120944 instant             # read now; also: profile [--from 2026-11-30T00:00 --to ...], clock
$H list jobs --limit 20                # also: --meter SERIAL --status failed
psql "$HES_DB" -c "SELECT ts, vals FROM load_profile ORDER BY ts DESC LIMIT 5"
```

Manual read without the HES (stop the service first):

```bash
.venv/bin/python dlms_worker/obis_reader.py --device TEST_DEVICE_001 --list dlms_worker/obis_list.json
.venv/bin/python dlms_worker/dlms_worker.py --device TEST_DEVICE_001          # meter's object list
```

Values are stored as the meter reports them (Wh, W); `readings` shows kWh/kW.
Meter times (profile rows, clock) are stored as meter local time
(`--meter-tz`); a wrong meter clock means wrong profile times (see 9).

## 7. Tests

On the PC or the server, from `server/`:

```bash
npm test                                            # broker: 29 + 11
python dlms_worker/test_worker.py                   # DLMS client vs fake meter
python dlms_worker/test_obis_reader.py
HES_TEST_DB=<empty scratch DB URL> python hes/test_hes_cli.py       # 32 checks
HES_TEST_DB=<empty scratch DB URL> python hes/test_hes_service.py   # 20 checks, end to end (needs node)
```

The `HES_TEST_DB` database is emptied by the tests: never point it at `hes`.
On `banuch` use `$HES_TEST_DB` from `.hes_env`. On the PC a throwaway
TimescaleDB container works:

```powershell
docker run -d --rm --name hes-test-db -e POSTGRES_PASSWORD=hes_test_only -e POSTGRES_DB=hes_test -p 127.0.0.1:55432:5432 timescale/timescaledb:latest-pg17
```

`HES_TEST_DB=postgresql://postgres:hes_test_only@127.0.0.1:55432/hes_test`;
`docker stop hes-test-db` deletes it.

## 8. Modem checks and the eDRX experiment

### Read the modem settings

Flash `tests\nb_iot_test`, open the monitor, send `2`, then `5`, then:

| Command | Shows | Seen on the Jio SIM (2026-12-01) |
|---|---|---|
| `ATI`, `AT+CGMR` | module, firmware | BC65, BC65PBR02A02 |
| `AT+CGDCONT?`, `AT+CGPADDR` | APN, IP | JioIPIoT, `2405:203:4B3C:6F::10` |
| `AT+CSQ`, `AT+CEREG?` | signal, registration | 25 (about −63 dBm), registered |
| `AT+QIOPEN=?` | socket types | includes `TCP LISTENER` |
| `AT+CPSMS?` | power saving mode | 0 (off) |
| `AT+CEDRXS?` | eDRX requested | was `1,5,"0101"`, set to `0` |
| `AT+CEDRXRDP` | eDRX granted by the network | was `"0101"` cycle, `"0011"` window; `0` when off |

eDRX cycle values for NB-IoT (`AT+CEDRXS=1,5,"<value>"`):

| Value | Cycle |
|---|---|
| `"0010"` | 20.48 s |
| `"0011"` | 40.96 s |
| `"0101"` | 81.92 s |
| `"1001"` | 163.84 s |

`AT+CEDRXS=0` turns eDRX off. The setting survives a modem reboot. With
eDRX on, data to an idle board waits for its listening window (with `"0101"`:
10.24 s out of every 81.92 s).

### A/B test: one instant read per setting

1. Stop the HES service (section 5).
2. Set the eDRX value with the test sketch (above), check `AT+CEDRXRDP`.
3. Flash `nb_iot_bridge` back, wait for `transparent mode`.
4. On `banuch`: `curl -s 127.0.0.1:4101/devices` (online), then
   `time .venv/bin/python dlms_worker/obis_reader.py --device TEST_DEVICE_001 --list dlms_worker/obis_list.json`.
5. Per-frame timing: `grep -E "client->meter|meter->client" broker.log | tail -30 | cut -c1-60`.
6. Optional, reachability after silence (about 8 min):
   `.venv/bin/python -u tools/idle_reads.py --delays 60 120 240`.

| eDRX | Granted | Instant read | First reply | Per round trip | After 240 s idle |
|---|---|---|---|---|---|
| on, `"0101"` (until 2026-12-01) | 81.92 s / 10.24 s | 28 s | 1–31 s | ~1 s | failed (no reply in 60 s) |
| off (since 2026-12-01) | 0 | 135–140 s | 7.3 s | ~5.1 s | not run |
| `"0010"` | | | | | |

Restart the HES service when done.

## 9. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `EADDRINUSE :::5000` when starting the broker | already running: `pgrep -af "node bridge_broker"` |
| Upload: `could not open COM22 … Access is denied` | another program has the port: close the Arduino IDE Serial Monitor |
| `/health` shows `"online":0` | board not connected: check the board log (`monitor`), signal, `devices.json` ID/secret; broker log `rejected (id=…)` = wrong secret |
| HES log: `busy, retry in 5 min` | another client has the meter (manual read, Gurux); wait or stop it |
| `no reply within 90 s` | radio unreachable (eDRX window, coverage); retried with backoff |
| `association failed … Authentication failure` | wrong LLS password in `meters` (`set-meter SERIAL --password …`); fails at once, no retry |
| Link drops every ~70 s with `ETIMEDOUT` | old broker with TCP keepalive on: run `master`, `DEVICE_KEEPALIVE_MS=0` |
| Jobs stuck `queued` | board offline (jobs wait for it), or HES service not running |
| Profile times hours off | meter clock wrong: `readings SERIAL` shows the drift; clock sync is not built yet |
| `database schema is older than v2` | run `hes_cli.py init-db` |

## 10. Known open items (2026-12-01)

- Meter 9120944's clock is about 6 h 39 min behind; its profile times are early.
  Clock sync is planned, not approved.
- With eDRX off, each DLMS round trip takes ~5.1 s (an instant read ~135 s);
  with eDRX `"0101"` it was ~1 s but the first reply could take up to 82 s.
  The A/B test (section 8) decides the setting.
- No systemd units yet: broker and HES service do not start after a reboot.
- Not built yet: read API (PR 4), simulator and 100-meter load test (PR 5).
