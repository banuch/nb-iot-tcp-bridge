#!/usr/bin/env python3
"""End-to-end test for hes_service.py.

Real bridge_broker.js + fake boards that dial in (HMAC) and act as the Gurux
fake meter of dlms_worker/test_worker.py + the HES service against a scratch
PostgreSQL database.

  HES_TEST_DB=postgresql://postgres:PASSWORD@127.0.0.1:55432/hes_test python hes/test_hes_service.py

HES_TEST_DB must point to an EMPTY scratch database: its tables are dropped.
Without it the test is skipped.
"""
import contextlib
import hashlib
import hmac
import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(SERVER, "dlms_worker"))
sys.path.insert(0, os.path.join(SERVER, "sim"))

DB = os.environ.get("HES_TEST_DB")
if not DB:
    print("SKIP  HES service test (set HES_TEST_DB to an empty scratch database)")
    sys.exit(0)

import psycopg  # noqa: E402
from gurux_dlms import GXDateTime  # noqa: E402
from gurux_dlms.enums import DataType, Unit  # noqa: E402
from gurux_dlms.objects import (GXDLMSActionSchedule, GXDLMSActivityCalendar, GXDLMSCaptureObject,  # noqa: E402
                                GXDLMSClock, GXDLMSData, GXDLMSExtendedRegister, GXDLMSRegister)

import hes_cli  # noqa: E402
import hes_service  # noqa: E402
from meter_sim import (Faults, FakeMeter, FakeProfile, LastEventRegister, fill_billing_schedule, fill_calendar,  # noqa: E402
                       serve_conn)

DEV_PORT, ROUTER_PORT, STATUS_PORT = 15100, 15101, 15102
INST_PROFILE, SCALER_PROFILE = "1.0.94.91.20.255", "1.0.94.91.21.255"
BLOCK, BLOCK_SCALERS = "1.0.99.1.0.255", "1.0.94.91.4.255"      # IS 15959 block load + its scalers
DAILY, BILLING = "1.0.99.2.0.255", "1.0.98.1.0.255"              # IS 15959 daily load, billing
VOLT_LOG, POWER_LOG, EVENT_SCALERS = "0.0.99.98.0.255", "0.0.99.98.2.255", "1.0.94.91.7.255"   # IS 15959 events
TZ = "Asia/Kolkata"
NAMEPLATE, FIRMWARE, CT_RATIO = "0.0.94.91.10.255", "1.0.0.2.0.255", "1.0.0.4.2.255"
SECRETS = {f"DEV{i}": f"secret-dev-{i}" for i in range(1, 9)}
results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
    if not ok and detail:
        print(f"      {detail}")


# ---------------- fake meter with a 3-row profile ending ~now ------------------
NOW_LOCAL = datetime.now(ZoneInfo(TZ)).replace(tzinfo=None, second=0, microsecond=0)
P0 = NOW_LOCAL.replace(minute=NOW_LOCAL.minute // 15 * 15) - timedelta(minutes=45)


def block_load_objects():
    """Block load like the AVON meter's: its channels are not in the object list (their
    scalers cannot be read one by one); the block load scaler profile has them, except
    the current channel here."""
    clock = GXDLMSClock("0.0.1.0.0.255")
    v, i, pf = (GXDLMSRegister("1.0.32.27.0.255"), GXDLMSRegister("1.0.31.27.0.255"),
                GXDLMSExtendedRegister("1.0.13.27.0.255"))
    bl = FakeProfile(BLOCK)
    for o in (clock, v, i, pf):
        bl.captureObjects.append((o, GXDLMSCaptureObject(2, 0)))
    bl.capturePeriod, bl.profileEntries = 1800, 10
    for n in range(3):
        bl.buffer.append([GXDateTime(P0 + timedelta(minutes=15 * n)), 23050 + n, 512, 998])
    bl.entriesInUse = len(bl.buffer)
    sc = FakeProfile(BLOCK_SCALERS)
    for o in (GXDLMSClock("0.0.1.0.0.255"), GXDLMSRegister("1.0.32.27.0.255"),
              GXDLMSExtendedRegister("1.0.13.27.0.255")):
        o.getDataType = lambda index: DataType.NONE     # cell types from the values ([0, 255] for the clock)
        sc.captureObjects.append((o, GXDLMSCaptureObject(3, 0)))
    sc.buffer.append([[0, 255], [-2, 35], [-3, 255]])
    sc.entriesInUse, sc.profileEntries = 1, 1
    return [bl, sc]


def octets(dt):
    """DLMS date-time octet string, as the AVON billing date register sends it."""
    return bytes([dt.year >> 8, dt.year & 0xFF, dt.month, dt.day, 0xFF, dt.hour, dt.minute, dt.second,
                  0xFF, 0x80, 0x00, 0x00])


def month_start(k):
    d = NOW_LOCAL.replace(day=1, hour=0, minute=0)
    for _ in range(k):
        d = (d - timedelta(days=1)).replace(day=1)
    return d


# closed billing periods [billing date, kWh TOD 1, MD W, MD time]; the test adds one later
BILLING_ROWS = [[month_start(k), 1000 + 100 * (3 - k), 3600 + k, month_start(k) + timedelta(days=5, hours=19)]
                for k in (2, 1)]
BILL_PROFILES = []          # the billing profiles of the test meters, to add a period to


def daily_billing_objects():
    """Daily load (clock + kVAh) and billing (billing date register first, a register, a
    maximum demand with its time). The billing profile also returns the open period's
    running values, stamped with the meter's current time, when read up to now."""
    clock = GXDLMSClock("0.0.1.0.0.255")
    vah = GXDLMSRegister("1.0.9.8.0.255")
    vah.scaler, vah.unit, vah.value = 1, Unit.APPARENT_ENERGY, 0
    daily = FakeProfile(DAILY)
    for o in (clock, vah):
        daily.captureObjects.append((o, GXDLMSCaptureObject(2, 0)))
    daily.capturePeriod, daily.profileEntries = 86400, 45
    midnight = NOW_LOCAL.replace(hour=0, minute=0)
    for k in (3, 2, 1):
        daily.buffer.append([GXDateTime(midnight - timedelta(days=k)), 2449000 + 100 * (3 - k)])
    daily.entriesInUse = len(daily.buffer)

    bdate = GXDLMSRegister("0.0.0.1.2.255")
    bdate.getDataType = lambda index: DataType.OCTET_STRING if index == 2 else DataType.NONE
    tod1 = GXDLMSRegister("1.0.1.8.1.255")
    tod1.scaler, tod1.unit, tod1.value = 1, Unit.ACTIVE_ENERGY, 0
    md = GXDLMSExtendedRegister("1.0.1.6.0.255")
    md.scaler, md.unit, md.value = 1, Unit.ACTIVE_POWER, 0
    bill = FakeProfile(BILLING)
    for o, attr in ((bdate, 2), (tod1, 2), (md, 2), (md, 5)):
        bill.captureObjects.append((o, GXDLMSCaptureObject(attr, 0)))
    bill.capturePeriod, bill.profileEntries = 0, 12
    bill.buffer[:] = [[octets(d), e, w, GXDateTime(t)] for d, e, w, t in BILLING_ROWS]
    bill.entriesInUse = len(bill.buffer)
    meter_now = datetime.now(ZoneInfo(TZ)).replace(tzinfo=None, microsecond=0) - timedelta(seconds=90)
    BILL_PROFILES.append(bill)
    bill.current_row = lambda: [octets(meter_now), 1400, 3100, GXDateTime(meter_now - timedelta(hours=2))]
    return [vah, daily, bdate, tod1, md, bill]


# [meter time, code, R current raw]: voltage log rows (event scaler: current x 0.01 A)
VOLT_ROWS = [[NOW_LOCAL - timedelta(days=400), 7, 150], [NOW_LOCAL - timedelta(days=399), 8, 0],
             [NOW_LOCAL - timedelta(days=3), 1, 275]]
POWER_ROWS = [[NOW_LOCAL - timedelta(days=2, hours=5), 101], [NOW_LOCAL - timedelta(days=2, hours=1), 102]]
EVENT_LOGS = []
FAULTS = Faults()           # link faults of DEV8 (lost sessions)
# request bytes: Get of the power / voltage log buffer (class 7, attribute 2), the AARQ
POWER_ATTR2 = bytes.fromhex("0007" "0000636202ff" "02")
VOLT_ATTR2 = bytes.fromhex("0007" "0000636200ff" "02")
AARQ = bytes.fromhex("60857405080101")             # (voltage log, power log) of the test meters, to add events to


def event_log_objects():
    """Voltage event log (clock, event code, R-phase current) with its IS 15959 event
    scaler profile, and the power log (clock, event code). Read whole, like the AVON's."""
    clock = GXDLMSClock("0.0.1.0.0.255")
    cur = GXDLMSRegister("1.0.31.7.0.255")
    cur.scaler, cur.unit, cur.value = 1, Unit.CURRENT, 0           # the register says x1, the profile x0.01
    vcode, pcode = LastEventRegister("0.0.96.11.0.255"), LastEventRegister("0.0.96.11.2.255")
    vcode.value = pcode.value = 0
    vlog = FakeProfile(VOLT_LOG)
    for o in (clock, vcode, cur):
        vlog.captureObjects.append((o, GXDLMSCaptureObject(2, 0)))
    vlog.buffer[:] = [[GXDateTime(t), c, a] for t, c, a in VOLT_ROWS]
    vlog.capturePeriod, vlog.profileEntries, vlog.entriesInUse = 0, 40, len(VOLT_ROWS)
    plog = FakeProfile(POWER_LOG)
    for o in (clock, pcode):
        plog.captureObjects.append((o, GXDLMSCaptureObject(2, 0)))
    plog.buffer[:] = [[GXDateTime(t), c] for t, c in POWER_ROWS]
    plog.capturePeriod, plog.profileEntries, plog.entriesInUse = 0, 20, len(POWER_ROWS)
    vcode.log, pcode.log = vlog, plog                # capture time = newest entry's
    sc = FakeProfile(EVENT_SCALERS)
    sc.captureObjects.append((cur, GXDLMSCaptureObject(3, 0)))
    sc.buffer.append([[-2, 33]])
    sc.entriesInUse, sc.profileEntries = 1, 1
    EVENT_LOGS.append((vlog, plog))
    return [cur, vcode, pcode, vlog, plog, sc]


NAMEPLATES = []             # name plate profiles of the test meters, to change values in
CALENDARS = []              # activity calendars of the test meters, to change in
CALENDAR, BILLING_SCHEDULE = "0.0.13.0.0.255", "0.0.15.0.0.255"


def nameplate_objects():
    """Name plate profile (serial "M7", manufacturer, firmware, block capture period) and a
    CT ratio that is not in it. Both block-load boards (M7, M8) report serial M7 there; the
    simulator's own serial register (read when the profile is off) says 9120944."""
    serial, maker, fw, period = (GXDLMSData(o) for o in ("0.0.96.1.0.255", "0.0.96.1.1.255", FIRMWARE,
                                                           "1.0.0.8.4.255"))
    serial.value, maker.value, fw.value, period.value = "M7", "FAKE METERS", "V1.0", 900
    ct = GXDLMSData(CT_RATIO)
    ct.value = 1
    np = FakeProfile(NAMEPLATE)
    for o in (serial, maker, fw, period):
        np.captureObjects.append((o, GXDLMSCaptureObject(2, 0)))
    np.buffer.append(["M7", "FAKE METERS", "V1.0", 900])
    np.entriesInUse, np.profileEntries = 1, 1
    NAMEPLATES.append(np)
    return [maker, fw, period, ct, np]


def tariff_objects():
    """The simulator's TOD calendar (zones 1-4, the same every day) and billing on day 1."""
    cal = fill_calendar(GXDLMSActivityCalendar(CALENDAR))
    CALENDARS.append(cal)
    return [cal, fill_billing_schedule(GXDLMSActionSchedule(BILLING_SCHEDULE))]


def make_meter_bl():
    return make_meter(block=True)


def make_meter(block=False):
    volt = GXDLMSRegister("1.0.32.7.0.255")
    volt.scaler, volt.unit, volt.value = 0.1, Unit.VOLTAGE, 2305       # 230.5 V
    clock = GXDLMSClock("0.0.1.0.0.255")
    pg = FakeProfile("1.0.94.91.0.255")
    pg.captureObjects.append((clock, GXDLMSCaptureObject(2, 0)))
    pg.captureObjects.append((volt, GXDLMSCaptureObject(2, 0)))
    pg.capturePeriod = 900
    pg.profileEntries = 10
    for i in range(3):
        pg.buffer.append([GXDateTime(P0 + timedelta(minutes=15 * i)), 2300 + i])
    pg.entriesInUse = len(pg.buffer)
    # instantaneous profile (one row of current values) + its scaler profile. The scaler
    # profile says x10 for energy while the register itself says x100: the stored value
    # shows which one was used.
    energy = GXDLMSRegister("1.0.1.8.0.255")
    energy.scaler, energy.unit, energy.value = 100, Unit.ACTIVE_ENERGY, 2364
    fails = GXDLMSData("0.0.96.7.0.255")
    fails.value = 43
    inst = FakeProfile(INST_PROFILE)
    for obj in (clock, volt, energy, fails):
        inst.captureObjects.append((obj, GXDLMSCaptureObject(2, 0)))
    inst.buffer.append([GXDateTime(NOW_LOCAL), 2305, 2364, 43])
    inst.entriesInUse, inst.profileEntries = 1, 1
    scal = FakeProfile(SCALER_PROFILE)
    for obj in (volt, energy):
        scal.captureObjects.append((obj, GXDLMSCaptureObject(3, 0)))
    scal.buffer.append([[-1, 35], [1, 30]])
    scal.entriesInUse, scal.profileEntries = 1, 1
    meter = FakeMeter(extra=[volt, pg, energy, fails, inst, scal]
                      + (block_load_objects() + daily_billing_objects() + event_log_objects() + nameplate_objects()
                         + tariff_objects()
                         if block else []))
    for it in meter.items:                   # meter clock 90 s behind the server
        if it.logicalName == "0.0.1.0.0.255":
            it.time = GXDateTime(datetime.now(ZoneInfo(TZ)).replace(tzinfo=None) - timedelta(seconds=90))
    return meter


class Board:
    """Fake NB-IoT board: dials in, answers the HMAC challenge, then is the meter
    (mode 'meter') or drops the link at the first meter byte (mode 'drop')."""

    def __init__(self, device_id, mode="meter", first_delay=0.0, meter=make_meter, faults=None):
        self.device_id, self.mode, self.first_delay, self.meter = device_id, mode, first_delay, meter
        self.faults = faults
        self.sock = socket.create_connection(("127.0.0.1", DEV_PORT))
        f = self.sock.makefile("rb")
        nonce = json.loads(f.readline())["nonce"]
        sig = hmac.new(SECRETS[device_id].encode(), f"{device_id}|{nonce}".encode(), hashlib.sha256).hexdigest()
        self.sock.sendall((json.dumps({"type": "BRIDGE_HELLO", "deviceId": device_id, "signature": sig}) + "\n").encode())
        assert json.loads(f.readline())["status"] == "ok", device_id
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            if self.mode == "drop":
                self.sock.recv(1)
                self.sock.close()
            else:
                serve_conn(self.sock, False, self.meter, first_delay=self.first_delay, faults=self.faults)
        except OSError:
            pass
        except Exception:                   # a fake meter that dies silently looks like a dead link
            import traceback
            print(f"--- fake meter {self.device_id} crashed ---", file=sys.stderr)
            traceback.print_exc()

    def close(self):
        # shutdown first: close() alone keeps the connection open while the
        # serving thread's makefile() reader still holds the socket
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self.sock.close()


def cli(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = hes_cli.main(["--db", DB, *argv])
    return code, out.getvalue()


def wait_online(devices, timeout=5):
    import urllib.request
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        data = json.load(urllib.request.urlopen(f"http://127.0.0.1:{STATUS_PORT}/devices"))
        if {d["deviceId"] for d in data if d["online"]} >= set(devices):
            return True
        time.sleep(0.1)
    return False


def service(*extra):
    cfg = hes_service.build_parser().parse_args([
        "--db", DB, "--router", f"127.0.0.1:{ROUTER_PORT}", "--broker-status", f"http://127.0.0.1:{STATUS_PORT}",
        "--workers", "4", "--meter-tz", TZ, "--retry-base", "0", "--busy-retry", "5", "--frame-timeout", "5",
        "--poll", "0.3", "--drift-warn", "60", *extra])
    return hes_service.Service(cfg)


def q(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


def jobs_of(conn, serial):
    return {r[0]: r[1:] for r in q(conn, """SELECT j.kind, j.status, j.attempts, j.error, j.priority,
                                                   j.due_at > now() + interval '4 minutes', j.result
                                            FROM jobs j JOIN meters m USING (meter_id)
                                            WHERE m.serial = %s ORDER BY j.job_id""", serial)}


def main():
    logging.basicConfig(level=logging.WARNING, format="      %(levelname)s %(message)s")
    logging.getLogger("hes").setLevel(os.environ.get("HES_TEST_LOG", "WARNING"))
    with psycopg.connect(DB, autocommit=True) as c:
        for t in ("meter_tariff", "obis_names", "meter_nameplate", "meter_log", "event_codes", "billing_current", "meter_scalers", "meter_profile_columns", "meter_objects", "audit_log", "user_sessions", "users", "api_tokens", "meter_traces", "meter_group_members", "meter_leases", "jobs", "schedules", "meter_groups", "meter_events", "clock_checks", "load_profile", "readings", "meters", "model_objects",
                  "meter_models", "devices", "schema_meta"):
            c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")

    tmp = tempfile.mkdtemp()
    devices_json = os.path.join(tmp, "devices.json")
    with open(devices_json, "w") as f:
        json.dump({d: {"secret": s} for d, s in SECRETS.items()}, f)
    obis_list = os.path.join(tmp, "obis.json")
    with open(obis_list, "w") as f:
        json.dump([{"obis": "0.0.96.1.0.255", "class": 1, "name": "Serial"},
                   {"obis": "0.0.1.0.0.255", "class": 8, "name": "Clock"},
                   {"obis": "1.0.32.7.0.255", "class": 3, "name": "Voltage R"},
                   {"obis": "1.0.1.8.5.255", "class": 3, "name": "Energy 5"},
                   {"obis": "1.0.94.91.0.255", "class": 7, "name": "Profile"}], f)

    assert cli("init-db")[0] == 0
    assert cli("import-devices", devices_json)[0] == 0
    # default schedules; profile slot at midnight with no spread so it is due now
    assert cli("set-schedule", "profile-daily", "--at", "00:00", "--spread", "1s")[0] == 0
    assert cli("add-model", "FAKE", "--list", obis_list)[0] == 0
    for i in range(1, 7):
        pw = "wrong" if i == 2 else "Hello"
        assert cli("add-meter", f"M{i}", "--model", "FAKE", "--device", f"DEV{i}", "--password", pw)[0] == 0

    # The broker log goes to a file: a pipe nobody reads until the end fills up and
    # blocks the broker mid-test.
    broker_log = open(os.path.join(tmp, "broker.log"), "w+", encoding="utf-8")
    broker = subprocess.Popen(
        ["node", os.path.join(SERVER, "bridge_broker.js"), devices_json],
        env={**os.environ, "DEVICE_PORT": str(DEV_PORT), "DEVICE_HOST": "127.0.0.1", "ROUTER_PORT": str(ROUTER_PORT),
             "STATUS_PORT": str(STATUS_PORT), "LOG_FRAMES": "0", "RELOAD_POLL_MS": "0"},
        stdout=broker_log, stderr=subprocess.STDOUT, text=True)
    boards = []
    try:
        time.sleep(0.8)
        boards = [Board("DEV1"), Board("DEV2"), Board("DEV4", "drop"), Board("DEV5"),
                  Board("DEV6", first_delay=7.0),       # first reply 7 s > --frame-timeout 5
                  Board("DEV7", meter=make_meter_bl),   # block load (meter M7 from the profile scalers test on)
                  Board("DEV8", meter=make_meter_bl, faults=FAULTS)]    # link faults (M8)
        wait_online(["DEV1", "DEV2", "DEV4", "DEV5", "DEV6", "DEV7", "DEV8"])
        holder = socket.create_connection(("127.0.0.1", ROUTER_PORT))   # keeps DEV5 busy
        holder.sendall(b'{"type":"OPEN","deviceId":"DEV5"}\n')
        holder.recv(100)

        # ---- first pass: schedule + run everything claimable
        t0 = time.monotonic()
        service("--once").run_once()
        print(f"      first pass {time.monotonic() - t0:.1f} s")
        conn = psycopg.connect(DB, autocommit=True)

        j1 = jobs_of(conn, "M1")
        check("scheduler created instant + profile jobs", set(j1) == {"instant", "profile"}, j1)
        check("M1: both jobs done in one visit", all(v[0] == "done" for v in j1.values()), j1)
        rd = {r[0]: r[1:] for r in q(conn, """SELECT obis, value, value_text, unit FROM readings r
                                             JOIN meters m USING (meter_id) WHERE m.serial = 'M1'""")}
        check("M1: register scaled, unit stored (230.5 V)", rd.get("1.0.32.7.0.255") == (230.5, None, "V"), rd)
        check("M1: energy in meter units (5000 Wh)", rd.get("1.0.1.8.5.255") == (5000.0, None, "Wh"), rd)
        check("M1: serial stored as text", rd.get("0.0.96.1.0.255") == (None, "9120944", None), rd)
        check("M1: clock is not stored as a reading", "0.0.1.0.0.255" not in rd, rd)
        clk = q(conn, "SELECT meter_time, drift_s FROM clock_checks c JOIN meters m USING (meter_id) WHERE m.serial='M1'")
        check("M1: clock check stored, drift ~ -90 s", len(clk) == 1 and -120 < clk[0][1] < -85, clk)
        lp = q(conn, """SELECT ts, vals, units FROM load_profile l JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' ORDER BY ts""")
        want_ts = [(P0 + timedelta(minutes=15 * i)).replace(tzinfo=ZoneInfo(TZ)) for i in range(3)]
        check("M1: 3 profile rows at meter-local times", [r[0] for r in lp] == want_ts, [r[0] for r in lp])
        net = q(conn, """SELECT ts, ts_net, drift_s, time_src FROM load_profile l JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M1' ORDER BY ts""")
        check("M1: profile rows keep meter time, get network time = meter time - offset (meter 90 s behind)",
              all(r[3] == "session" and r[2] == clk[0][1] and r[1] == r[0] - timedelta(seconds=r[2])
                  and 85 < (r[1] - r[0]).total_seconds() < 120 for r in net), net)
        check("M1: profile column scaled with unit",
              [r[1] for r in lp] == [{"1.0.32.7.0.255": v} for v in (230.0, 230.1, 230.2)]
              and lp[0][2] == {"1.0.32.7.0.255": "V"}, lp)
        res = j1["instant"][5]
        check("M1: job result has counts, drift, duration",
              res and res.get("read") == 3 and res.get("errors") == {} and "drift_s" in res and "seconds" in res, res)

        j2 = jobs_of(conn, "M2")
        check("M2 wrong password: failed at once, 1 attempt",
              all(v[0] == "failed" and v[1] == 1 and v[2].startswith("association") for v in j2.values()), j2)
        j3 = jobs_of(conn, "M3")
        check("M3 offline board: jobs not claimed (queued, 0 attempts)",
              set(j3) == {"instant", "profile"} and all(v[0] == "queued" and v[1] == 0 for v in j3.values()), j3)
        j4 = jobs_of(conn, "M4")
        check("M4 dropped link: backoff, failed after max_attempts (5)",
              all(v[0] == "failed" and v[1] == 5 for v in j4.values()), j4)
        j5 = jobs_of(conn, "M5")
        check("M5 busy: requeued ~5 min later, attempt not counted",
              all(v[0] == "queued" and v[1] == 0 and v[4] and "busy" in v[2] for v in j5.values()), j5)
        j6 = jobs_of(conn, "M6")
        check("M6 slow first reply (7 s): first-frame timeout waits, jobs done",
              j6 and all(v[0] == "done" for v in j6.values()), j6)
        holder.close()

        # ---- v3: status snapshot, events, provenance
        st = {r[0]: r[1:] for r in q(conn, """SELECT serial, online, read_status, last_read_at IS NOT NULL,
                                                     last_error FROM meters""")}
        ev = q(conn, """SELECT m.serial, e.kind, e.severity, e.job_id IS NOT NULL FROM meter_events e
                        JOIN meters m USING (meter_id) ORDER BY e.ts""")
        kinds = lambda s: [e[1] for e in ev if e[0] == s]     # noqa: E731
        check("status M1: online, read ok, last read set", st["M1"][:3] == (True, "ok", True), st["M1"])
        check("status M2: association error recorded",
              st["M2"][1] == "error" and st["M2"][3].startswith("association")
              and kinds("M2") == ["association_failed"], (st["M2"], kinds("M2")))
        check("status M3: board offline, never read", st["M3"][:2] == (False, "never"), st["M3"])
        check("status M4: link errors, one job_failed per job after max attempts",
              st["M4"][1] == "error" and kinds("M4").count("job_failed") == 2
              and kinds("M4").count("link_error") == 5, kinds("M4"))
        check("status M5: busy is an info event, not an error",
              st["M5"][1] == "never" and kinds("M5") == ["busy"]
              and all(e[2] == "info" for e in ev if e[0] == "M5"), (st["M5"], kinds("M5")))
        check("clock drift -90 s over --drift-warn 60: one warning event",
              kinds("M1") == ["clock_drift"] and kinds("M6") == ["clock_drift"], (kinds("M1"), kinds("M6")))
        pv = q(conn, """SELECT j.source, j.requested_by, j.batch_id FROM jobs j JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1'""")
        check("scheduled jobs: source schedule, one batch per pass",
              all(p[0] == "schedule" and p[1] == "scheduler" and p[2] for p in pv)
              and len({p[2] for p in pv}) == 1, pv)

        # ---- gap-fill: a second profile read adds nothing
        code, out = cli("enqueue", "M1", "profile")
        service("--once").run_once()
        j1 = jobs_of(conn, "M1")
        n = q(conn, "SELECT count(*) FROM load_profile l JOIN meters m USING (meter_id) WHERE m.serial = 'M1'")[0][0]
        check("gap-fill: second profile read done, no duplicate rows",
              code == 0 and j1["profile"][0] == "done" and j1["profile"][5]["rows"] == 0 and n == 3, (out, j1, n))
        pv = q(conn, """SELECT j.source, j.requested_by FROM jobs j JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND j.kind = 'profile' ORDER BY j.job_id DESC LIMIT 1""")
        check("cli enqueue: source cli, requested_by the OS user", pv and pv[0][0] == "cli" and pv[0][1], pv)
        n = q(conn, """SELECT count(*) FROM meter_events e JOIN meters m USING (meter_id)
                       WHERE m.serial = 'M1' AND e.kind = 'clock_drift'""")[0][0]
        check("clock drift: no second event within a day", n == 1, n)

        # ---- clock jump: the offset of the last check differs by far more than --clock-jump
        prev_meter = q(conn, """INSERT INTO clock_checks (ts, meter_id, meter_time, drift_s)
                                SELECT now(), meter_id, now() - interval '2000 s', -2000
                                FROM meters WHERE serial = 'M1' RETURNING meter_time""")[0][0]
        conn.execute("DELETE FROM load_profile WHERE meter_id = (SELECT meter_id FROM meters WHERE serial = 'M1')")
        cli("enqueue", "M1", "profile")
        service("--once").run_once()
        ev = q(conn, """SELECT e.severity, e.data FROM meter_events e JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND e.kind = 'clock_jump'""")
        check("clock jump: one clock_jump warning with both offsets",
              len(ev) == 1 and ev[0][0] == "warning" and ev[0][1]["previous_drift_s"] == -2000
              and -120 < ev[0][1]["drift_s"] < -85, ev)
        net = q(conn, """SELECT ts, time_src FROM load_profile l JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M1' ORDER BY ts""")
        check("clock jump: rows captured after the previous check marked jump, older ones session",
              len(net) == 3 and all(src == ("jump" if ts > prev_meter else "session") for ts, src in net)
              and any(src == "jump" for _, src in net), (net, prev_meter))

        # ---- exclusive claim: 8 workers race for one meter with two due jobs
        cli("enqueue", "M1", "instant")
        cli("enqueue", "M1", "profile")
        svc = service()
        svc.online = {"DEV1"}
        got, barrier = [], threading.Barrier(8)

        def racer(i):
            with svc.connect_db() as c:
                barrier.wait()
                got.append(svc.claim(c, f"race:{i}"))
        ts = [threading.Thread(target=racer, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        visits = [g for g in got if isinstance(g, dict)]
        check("claim: one worker gets the meter, with both jobs",
              len(visits) == 1 and sorted(j["kind"] for j in visits[0]["jobs"]) == ["instant", "profile"],
              got)
        conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = now() WHERE status = 'running'")
        svc.release_lease(conn, visits[0]["meter"])     # what the worker does when a visit ends

        # ---- running service: board comes online -> its waiting jobs run first
        check("--once runs leave no service heartbeat",
              not q(conn, "SELECT 1 FROM schema_meta WHERE key = 'service'"))
        svc = service("--link-events", "--link-debounce", "1", "--link-flush", "0.3")
        th = threading.Thread(target=svc.run, daemon=True)
        th.start()
        time.sleep(1.5)
        hb = q(conn, """SELECT value::jsonb->>'state', now() - (value::jsonb->>'at')::timestamptz < interval '1 minute',
                               (value::jsonb->>'workers')::int > 0
                        FROM schema_meta WHERE key = 'service'""")
        check("running service records a heartbeat each scheduler pass", hb == [("running", True, True)], hb)
        dev3 = Board("DEV3")
        boards.append(dev3)
        end = time.monotonic() + 20
        while time.monotonic() < end and not all(v[0] == "done" for v in jobs_of(conn, "M3").values()):
            time.sleep(0.3)
        j3 = jobs_of(conn, "M3")
        check("device online event: M3 jobs run now, their priority kept",
              all(v[0] == "done" and v[3] == 0 for v in j3.values()), j3)
        t0 = time.monotonic()
        with svc.lock:
            svc.offline_at["DEVX"] = t0 - 60
            svc.offline_at["DEVY"] = t0 - 601
        check("bump: an idle relink (1 min offline) moves no jobs, 10 min offline does, unknown does",
              (svc.back_from_outage("DEVX", t0), svc.back_from_outage("DEVY", t0), svc.back_from_outage("DEVZ", t0))
              == (False, True, True) and "DEVX" not in svc.offline_at, svc.offline_at)
        st = q(conn, "SELECT online, read_status, last_seen_at IS NOT NULL FROM meters WHERE serial = 'M3'")[0]
        check("M3 status: online, read ok, seen", st == (True, "ok", True), st)
        dev3.close()
        end = time.monotonic() + 10
        while time.monotonic() < end and q(conn, "SELECT online FROM meters WHERE serial = 'M3'")[0][0]:
            time.sleep(0.2)
        st = q(conn, "SELECT online FROM meters WHERE serial = 'M3'")[0][0]
        lk = [r[0] for r in q(conn, """SELECT e.kind FROM meter_events e JOIN meters m USING (meter_id)
                                       WHERE m.serial = 'M3' AND e.kind IN ('online', 'offline') ORDER BY e.ts""")]
        check("board offline: M3 marked offline, --link-events logged online + offline",
              st is False and lk == ["online", "offline"], (st, lk))
        svc.stop.set()
        th.join(15)
        hb = q(conn, "SELECT value::jsonb->>'state' FROM schema_meta WHERE key = 'service'")
        check("stopped service records the stop", hb == [("stopped",)], hb)

        # ---- batched row inserts: load_profile in batches of PROFILE_BATCH, readings in one statement
        mid = q(conn, "SELECT meter_id FROM meters WHERE serial = 'M1'")[0][0]
        BOB = "0.0.98.1.9.255"
        t_b = datetime(2026, 1, 1, tzinfo=timezone.utc)
        prow = lambda i: (t_b + timedelta(days=i), mid, BOB, {"1.0.1.8.0.255": i * 1.5}, {"1.0.1.8.0.255": "Wh"})  # noqa: E731
        bsv = service()
        saved, hes_service.PROFILE_BATCH = hes_service.PROFILE_BATCH, 2
        try:
            with bsv.connect_db() as sc:
                res1 = {"_profile": [prow(0)], "rows": 1}
                bsv.store(sc, {"meter_id": mid}, {"job_id": None}, res1)
                res2 = {"_profile": [prow(0), prow(1), prow(2), prow(2), prow(3), prow(4)], "rows": 6,
                        "_billing": {BOB}, "_readings": [(t_b, mid, "9.9.9.9.9.1", 7, None, "Wh"),
                                                         (t_b, mid, "9.9.9.9.9.2", 2.5, None, "W"),
                                                         (t_b, mid, "9.9.9.9.9.3", None, "abc", None)]}
                bsv.store(sc, {"meter_id": mid}, {"job_id": None}, res2)
        finally:
            hes_service.PROFILE_BATCH = saved
        bp = [r[0] for r in q(conn, """SELECT e.data->>'billing_date' FROM meter_events e
                                       WHERE e.meter_id = %s AND e.kind = 'billing_period'
                                         AND e.data->>'profile' = %s ORDER BY e.event_id""", mid, BOB)]
        stored_p = q(conn, "SELECT count(*), sum((vals->>'1.0.1.8.0.255')::float) FROM load_profile "
                           "WHERE meter_id = %s AND profile_obis = %s", mid, BOB)[0]
        rd = q(conn, "SELECT obis, value, value_text FROM readings WHERE meter_id = %s AND obis LIKE '9.9.9.9.9.%%' "
                     "ORDER BY obis", mid)
        check("batched inserts: profile rows across batches, a repeated and an old row skipped, "
              "one billing event per new row in order; readings with int, float and text values",
              res2["rows"] == 4 and res2["rows_received"] == 6 and stored_p == (5, 15.0)
              and bp == [(t_b + timedelta(days=i)).isoformat() for i in (0, 1, 2, 3, 4)][1:]
              and rd == [("9.9.9.9.9.1", 7.0, None), ("9.9.9.9.9.2", 2.5, None), ("9.9.9.9.9.3", None, "abc")],
              (res2.get("rows"), stored_p, bp, rd))

        # ---- retention
        conn.execute("""INSERT INTO jobs (meter_id, kind, status, finished_at)
                        VALUES (%s, 'clock', 'done', now() - interval '40 days')""", (mid,))
        conn.execute("""INSERT INTO meter_events (ts, meter_id, kind, message)
                        VALUES (now() - interval '200 days', %s, 'busy', 'old')""", (mid,))
        before_jobs = q(conn, "SELECT count(*) FROM jobs")[0][0]
        before_ev = q(conn, "SELECT count(*) FROM meter_events")[0][0]
        pj, pe, _, _ = service().prune(conn)
        check("retention: old job and old event deleted, recent kept",
              (pj, pe) == (1, 1) and q(conn, "SELECT count(*) FROM jobs")[0][0] == before_jobs - 1
              and q(conn, "SELECT count(*) FROM meter_events")[0][0] == before_ev - 1, (pj, pe))
        code, out = cli("status", "--problems")
        check("cli status --problems: M2 listed, M1 not",
              code == 0 and "M2" in out and "association" in out and "\nM1 " not in out, out)
        code, out = cli("events", "M2")
        check("cli events: M2 association_failed", code == 0 and "association_failed" in out and "(1 rows)" in out, out)

        # ---- schedules as data (scheduler only: no boards needed)
        for i in (7, 8, 9):
            assert cli("add-device", f"SD{i}", "--secret", "secret-sched")[0] == 0
            assert cli("add-meter", f"S{i}", "--model", "FAKE", "--device", f"SD{i}")[0] == 0
        for name in ("instant-4h", "profile-daily", "events-weekly"):
            assert cli("set-schedule", name, "--disable")[0] == 0
        assert cli("add-group", "G1")[0] == 0
        assert cli("group-add", "G1", "S7", "S8")[0] == 0
        for argv in (("g1-instant", "--kind", "instant", "--every", "1h", "--group", "G1"),
                     ("s9-clock", "--kind", "clock", "--every", "4h", "--at", "00:00", "--meter", "S9"),
                     ("g1-instant-2h", "--kind", "instant", "--every", "2h", "--group", "G1"),   # overlaps
                     ("off", "--kind", "profile", "--every", "1d", "--disable")):
            assert cli("add-schedule", *argv)[0] == 0, argv
        sv = service()
        sconn = sv.connect_db()
        sjobs = lambda: q(conn, """SELECT m.serial, j.kind, s.name, j.status FROM jobs j
                                   JOIN meters m USING (meter_id) LEFT JOIN schedules s USING (schedule_id)
                                   WHERE m.serial LIKE 'S_' ORDER BY j.job_id""")  # noqa: E731
        created, _ = sv.schedule(sconn)
        got = sjobs()
        check("schedules: group target only its members, single-meter target, no overlap duplicates",
              created == {"g1-instant": 2, "s9-clock": 1}
              and sorted(g[:3] for g in got) == [("S7", "instant", "g1-instant"), ("S8", "instant", "g1-instant"),
                                                 ("S9", "clock", "s9-clock")], (created, got))
        check("schedules: disabled defaults and disabled schedule create nothing",
              not q(conn, "SELECT 1 FROM jobs j JOIN meters m USING (meter_id) WHERE m.serial LIKE 'S_' "
                          "AND j.kind = 'profile'"), got)
        created, _ = sv.schedule(sconn)
        check("schedules: second pass creates nothing (open jobs)", created == {}, created)
        conn.execute("""UPDATE jobs SET status = 'done', finished_at = now()
                        WHERE meter_id IN (SELECT meter_id FROM meters WHERE serial LIKE 'S_')""")
        created, _ = sv.schedule(sconn)
        check("schedules: done just now -> not due again", created == {}, created)
        conn.execute("""UPDATE jobs SET finished_at = now() - interval '90 minutes'
                        WHERE meter_id = (SELECT meter_id FROM meters WHERE serial = 'S7')""")
        created, _ = sv.schedule(sconn)
        check("schedules: 'every 1h after last' due again after 90 min, for S7 only",
              created == {"g1-instant": 1}, created)
        # fixed slots every 4 h from 00:00 local: a job created just before the current slot -> due
        now_local = datetime.now(ZoneInfo(TZ)).replace(tzinfo=None)
        slot = now_local.replace(hour=now_local.hour // 4 * 4, minute=0, second=0, microsecond=0)
        slot = slot.replace(tzinfo=ZoneInfo(TZ))
        s9 = "(SELECT meter_id FROM meters WHERE serial = 'S9')"
        conn.execute(f"UPDATE jobs SET created_at = %s WHERE meter_id = {s9}", (slot - timedelta(minutes=1),))
        created, _ = sv.schedule(sconn)
        check("schedules: 'every 4h at 00:00' due again once the current slot has passed",
              created == {"s9-clock": 1}, (created, slot))
        conn.execute(f"UPDATE jobs SET status = 'done', finished_at = now(), created_at = %s WHERE meter_id = {s9}",
                     (slot + timedelta(seconds=1),))
        created, _ = sv.schedule(sconn)
        check("schedules: job already created in the current slot -> not due", created == {}, created)
        last = q(conn, "SELECT last_jobs, last_run_at IS NOT NULL FROM schedules WHERE name = 'g1-instant'")[0]
        check("schedules: last_run_at / last_jobs recorded", last == (1, True), last)
        n = q(conn, "SELECT count(*) FROM jobs j JOIN schedules s USING (schedule_id) WHERE s.name = 'g1-instant'")[0][0]
        code, _ = cli("delete-schedule", "g1-instant")
        kept = q(conn, """SELECT count(*) FROM jobs j JOIN meters m USING (meter_id)
                          WHERE m.serial IN ('S7', 'S8') AND j.kind = 'instant' AND j.schedule_id IS NULL""")[0][0]
        check("delete-schedule: its jobs are kept, schedule_id cleared", code == 0 and n == 3 and kept == 3, (n, kept))
        # an interval schedule's job joins a visit the meter has anyway after --join-after of its period
        s7, s8 = (q(conn, "SELECT meter_id FROM meters WHERE serial = %s", x)[0][0] for x in ("S7", "S8"))
        conn.execute("""UPDATE jobs SET status = 'done', finished_at = now() - interval '100 minutes'
                        WHERE meter_id = ANY(%s)""", ([s7, s8],))
        created, _ = sv.schedule(sconn)
        check("join: 100 min after a 2 h instant, nothing else due -> not yet", created == {}, created)
        conn.execute("UPDATE jobs SET finished_at = now() - interval '60 minutes' WHERE meter_id = %s", (s8,))
        conn.execute("INSERT INTO jobs (meter_id, kind) VALUES (%s, 'clock'), (%s, 'clock')", (s7, s8))
        created, _ = service("--join-after", "1").schedule(sconn)
        check("join: --join-after 1 turns it off", created == {}, created)
        created, _ = sv.schedule(sconn)
        joined = q(conn, """SELECT meter_id FROM jobs WHERE kind = 'instant' AND status = 'queued'
                            AND meter_id = ANY(%s)""", [s7, s8])
        check("join: past 3/4 of the period with another job due -> created now (S7), not at 1/2 (S8)",
              created == {"g1-instant-2h": 1} and joined == [(s7,)], (created, joined))
        conn.execute("UPDATE jobs SET status = 'cancelled', finished_at = now() WHERE meter_id = ANY(%s) "
                     "AND status = 'queued'", ([s7, s8],))
        # schema 21: the daily / weekly defaults share the profile's 00:30 slot, edited ones stay
        slots = lambda: dict(q(conn, """SELECT name, to_char(at, 'HH24:MI') FROM schedules WHERE name IN
                                        ('nameplate-daily', 'tariff-weekly', 'events-weekly')"""))  # noqa: E731
        check("schema 21: name plate, tariff and event log schedules at 00:30",
              slots() == {"nameplate-daily": "00:30", "tariff-weekly": "00:30", "events-weekly": "00:30"}, slots())
        assert cli("set-schedule", "nameplate-daily", "--at", "01:00")[0] == 0
        assert cli("set-schedule", "tariff-weekly", "--at", "05:00")[0] == 0
        conn.execute("DELETE FROM schema_meta WHERE key = 'one_daily_slot'")
        assert cli("init-db")[0] == 0
        check("schema 21: moves a schedule at its seeded time, not one an operator set",
              slots() == {"nameplate-daily": "00:30", "tariff-weekly": "05:00", "events-weekly": "00:30"}, slots())
        assert cli("set-schedule", "tariff-weekly", "--at", "00:30")[0] == 0
        sconn.close()

        # ---- communication trace
        check("redact masks every copy of the password",
              hes_service.redact(b"HelloHello", b"Hello") == b"**********"
              and hes_service.redact(b"", b"Hello") == b""
              and hes_service.redact(b"Hello", b"") == b"Hello")
        S = hes_service.Service
        t = datetime(2026, 12, 2, 12, 0, tzinfo=ZoneInfo(TZ))
        check("network_time: none / session / jump",
              S.network_time(t, {"drift": None, "src": "none", "jump_after": None}) == (t, None, "none")
              and S.network_time(t, {"drift": -100.0, "src": "session", "jump_after": None})
              == (t + timedelta(seconds=100), -100.0, "session")
              and S.network_time(t, {"drift": -100.0, "src": "session", "jump_after": t - timedelta(minutes=1)})[2] == "jump"
              and S.network_time(t, {"drift": -100.0, "src": "session", "jump_after": t})[2] == "session")
        now_ = datetime.now(timezone.utc)
        check("earlier_clock: last check up to 24 h old, else none",
              S.earlier_clock({"ts": now_ - timedelta(hours=2), "drift_s": -5.0})
              == {"drift": -5.0, "src": "earlier", "jump_after": None}
              and S.earlier_clock({"ts": now_ - timedelta(hours=30), "drift_s": -5.0})["src"] == "none"
              and S.earlier_clock(None)["src"] == "none")
        for serial in ("M1", "M2", "M6"):
            assert cli("trace", serial, "--hours", "1")[0] == 0
        conn.execute("UPDATE meters SET trace_until = now() - interval '1 minute' WHERE serial = 'M6'")  # expired
        for serial in ("M1", "M2", "M5", "M6"):
            cli("enqueue", serial, "instant")
        service("--once").run_once()
        tr = lambda serial: q(conn, """SELECT t.visit_id, t.seq, t.dir, t.job_id, t.frame, t.ts
                                       FROM meter_traces t JOIN meters m USING (meter_id)
                                       WHERE m.serial = %s ORDER BY t.ts, t.seq""", serial)  # noqa: E731
        t1 = tr("M1")
        job1 = q(conn, """SELECT max(job_id) FROM jobs j JOIN meters m USING (meter_id)
                          WHERE m.serial = 'M1' AND j.kind = 'instant'""")[0][0]
        check("trace M1: one visit, tx and rx frames in order from the SNRM",
              t1 and len({r[0] for r in t1}) == 1 and [r[1] for r in t1] == list(range(len(t1)))
              and {r[2] for r in t1} >= {"tx", "rx"} and t1[0][2] == "tx" and bytes(t1[0][4])[:1] == b"~",
              [(r[1], r[2], len(r[4])) for r in t1[:4]])
        check("trace M1: association frames without job, read frames with the instant job",
              t1[0][3] is None and job1 in {r[3] for r in t1}, {r[3] for r in t1})
        check("trace: the LLS password is never stored",
              all(b"Hello" not in bytes(r[4]) for r in t1 + tr("M2"))
              and any(b"*****" in bytes(r[4]) for r in t1 if r[2] == "tx"))
        check("trace M2: failed association still traced", len(tr("M2")) >= 2, len(tr("M2")))
        check("trace: expired (M6) and untraced (M5) meters store nothing", not tr("M6") and not tr("M5"),
              (len(tr("M6")), len(tr("M5"))))
        cli("enqueue", "M1", "clock")
        service("--once", "--trace-max-frames", "3").run_once()
        visits = {}
        for r in tr("M1"):
            visits.setdefault(r[0], []).append(r)
        ev = q(conn, """SELECT e.message FROM meter_events e JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND e.kind = 'trace_truncated'""")
        check("trace cap: 3 frames kept, trace_truncated event",
              len(visits) == 2 and sorted(len(v) for v in visits.values())[0] == 3 and len(ev) == 1,
              ([len(v) for v in visits.values()], ev))
        code, out = cli("traces", "M1")
        check("cli traces: last visit, ms between frames", code == 0 and "visit " in out and " tx " in out
              and "+" in out and "(3 rows)" in out, out)
        code, out = cli("traces", "M1", "--visits")
        check("cli traces --visits: both sessions", code == 0 and "(2 rows)" in out, out)
        code, out = cli("status")
        check("cli status shows trace_until", code == 0 and "trace_until" in out, out)
        code, _ = cli("trace", "M1", "--hours", "100")
        code2, _ = cli("trace", "M1", "--off")
        check("cli trace: over 72 h rejected, --off clears",
              code == 2 and code2 == 0 and q(conn, "SELECT trace_until FROM meters WHERE serial = 'M1'")[0][0] is None)
        # age the first visit (a hypertable row cannot move chunks by UPDATE: copy + delete)
        conn.execute("""INSERT INTO meter_traces (ts, meter_id, visit_id, job_id, seq, dir, frame)
                        SELECT ts - interval '8 days', meter_id, visit_id, job_id, seq, dir, frame
                        FROM meter_traces WHERE visit_id = %s""", (t1[0][0],))
        conn.execute("DELETE FROM meter_traces WHERE visit_id = %s AND ts > now() - interval '1 day'", (t1[0][0],))
        _, _, pt, _ = service().prune(conn)
        check("retention: traces older than 7 days deleted", pt == len(t1) and len(tr("M1")) == 3, (pt, len(t1)))

        # ---- objects job: the association object list
        cli("enqueue", "M1", "objects")
        service("--once").run_once()
        jo = q(conn, """SELECT j.status, j.result FROM jobs j JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND j.kind = 'objects'""")
        mo = {r[0]: r[1:] for r in q(conn, """SELECT o.obis, o.class_id, o.description FROM meter_objects o
                                             JOIN meters m USING (meter_id) WHERE m.serial = 'M1'""")}
        check("objects job: done, every object of the meter stored (39)",
              jo and jo[0][0] == "done" and len(mo) == 39 and jo[0][1]["objects"] == 39
              and jo[0][1]["readable"] == 38, (jo, len(mo)))
        check("objects job: classes and descriptions stored",
              mo.get("1.0.94.91.0.255", (0,))[0] == 7 and mo.get("0.0.40.0.0.255", (0,))[0] == 15
              and mo["0.0.1.0.0.255"][1] != "", mo.get("0.0.1.0.0.255"))
        ev = q(conn, """SELECT e.severity, e.data FROM meter_events e JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND e.kind = 'model_mismatch'""")
        check("objects job: model_mismatch event lists the 33 objects not in the model (info)",
              len(ev) == 1 and ev[0][0] == "info" and len(ev[0][1]["new"]) == 33 and ev[0][1]["missing"] == []
              and jo[0][1]["model"] == {"missing": 0, "new": 33, "class_differs": 0}, ev)
        check("objects job: objects_read_at set",
              q(conn, "SELECT objects_read_at IS NOT NULL FROM meters WHERE serial = 'M1'")[0][0])
        conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group)
                        VALUES ('FAKE', '1.0.72.7.0.255', 3, 'Voltage B', 'instant')""")
        cli("enqueue", "M1", "objects")
        service("--once").run_once()
        ev = q(conn, """SELECT e.severity, e.data FROM meter_events e JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND e.kind = 'model_mismatch' ORDER BY e.ts""")
        n = q(conn, "SELECT count(*) FROM meter_objects o JOIN meters m USING (meter_id) WHERE m.serial = 'M1'")[0][0]
        check("second objects read replaces the list; object missing from the meter is a warning",
              n == 39 and len(ev) == 2 and ev[1][0] == "warning" and ev[1][1]["missing"] == ["1.0.72.7.0.255"], ev)
        conn.execute("DELETE FROM model_objects WHERE model = 'FAKE' AND obis = '1.0.72.7.0.255'")
        code, out = cli("learn-model", "FAKE-L", "--from-meter", "M1")
        check("learn-model from a real object list: 38 readable, registers + clock + serial on",
              code == 0 and "38 objects, 34 enabled" in out, out)

        # ---- instant values through the instantaneous profile
        assert cli("set-model", "FAKE", "--instant-profile", INST_PROFILE, "--scaler-profile", SCALER_PROFILE)[0] == 0
        assert cli("trace", "M1", "--hours", "1")[0] == 0
        inst_jobs = lambda: q(conn, """SELECT j.job_id, j.status, j.result FROM jobs j JOIN meters m USING (meter_id)
                                       WHERE m.serial = 'M1' AND j.kind = 'instant' ORDER BY j.job_id""")  # noqa: E731
        tx_frames = lambda job: q(conn, "SELECT count(*) FROM meter_traces WHERE job_id = %s AND dir = 'tx'",
                                  job)[0][0]  # noqa: E731
        latest = lambda: {r[0]: r[1:] for r in q(conn, """SELECT DISTINCT ON (obis) obis, value, value_text, unit
                                                         FROM readings r JOIN meters m USING (meter_id)
                                                         WHERE m.serial = 'M1' ORDER BY obis, ts DESC""")}  # noqa: E731
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        j = inst_jobs()[-1]
        rd = latest()
        check("instant via profile: all columns but the clock + model objects not in it, job result says via",
              j[1] == "done" and j[2]["via"] == INST_PROFILE and j[2]["read"] == 5 and "_columns" not in j[2], j)
        check("instant via profile: scaled with units, energy from the scaler profile (x10), Data as is",
              rd["1.0.32.7.0.255"] == (230.5, None, "V") and rd["1.0.1.8.0.255"] == (23640.0, None, "Wh")
              and rd["0.0.96.7.0.255"] == (43.0, None, None) and rd["0.0.96.1.0.255"] == (None, "9120944", None)
              and rd["1.0.1.8.5.255"] == (5000.0, None, "Wh"), rd)
        cols = q(conn, """SELECT profile_obis, jsonb_array_length(columns) FROM meter_profile_columns c
                          JOIN meters m USING (meter_id) WHERE m.serial = 'M1' ORDER BY 1""")
        sc = {r[0]: r[1:] for r in q(conn, """SELECT obis, scaler, unit FROM meter_scalers s
                                             JOIN meters m USING (meter_id) WHERE m.serial = 'M1'""")}
        check("layout cached in the database: both profiles' columns, register scalers",
              dict(cols).get(INST_PROFILE) == 4 and dict(cols).get(SCALER_PROFILE) == 2
              and sc.get("1.0.1.8.0.255") == (10.0, 30) and sc.get("1.0.32.7.0.255") == (0.1, 35), (cols, sc))
        first_tx = tx_frames(j[0])
        cli("enqueue", "M1", "instant")
        service("--once").run_once()            # a new service: only the database cache is left
        j2 = inst_jobs()[-1]
        # tx frames include the closing DISC. First: 2 x columns, scaler profile, profile, 1 register scaler
        # (the objects job emptied the cache), 2 registers, DISC = 8; then profile + 2 registers + DISC = 4
        check("second instant read: one profile request, columns and scalers from the cache",
              j2[1] == "done" and j2[2]["read"] == 5 and tx_frames(j2[0]) == 4 and first_tx == 8,
              (first_tx, tx_frames(j2[0])))
        conn.execute("""UPDATE meter_profile_columns SET columns = columns - 3
                        WHERE profile_obis = %s""", (INST_PROFILE,))      # stale cache: a column short
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        j3 = inst_jobs()[-1]
        cols = q(conn, "SELECT jsonb_array_length(columns) FROM meter_profile_columns WHERE profile_obis = %s",
                 INST_PROFILE)
        check("stale cached columns: read again, job still done", j3[1] == "done" and j3[2]["read"] == 5
              and cols == [(4,)], (j3, cols))
        assert cli("set-model", "FAKE", "--instant-profile", "1.0.94.91.99.255")[0] == 0   # not in the meter
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        j4 = inst_jobs()[-1]
        ev = q(conn, """SELECT e.message FROM meter_events e JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M1' AND e.kind = 'instant_profile_failed'""")
        check("profile refused: registers read instead, instant_profile_failed event",
              j4[1] == "done" and j4[2].get("via") is None and j4[2]["read"] == 3 and len(ev) == 1, (j4, ev))
        fails = lambda: q(conn, """SELECT count(*) FROM meter_events e JOIN meters m USING (meter_id)
                                   WHERE m.serial = 'M1' AND e.kind = 'instant_profile_failed'""")[0][0]
        for _ in range(2):
            cli("enqueue", "M1", "instant")
            service("--once").run_once()
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        j4b = inst_jobs()[-1]
        check("profile failed 3 times: the next read skips it, registers only, no new failure",
              fails() == 3 and j4b[1] == "done" and j4b[2].get("profile_skipped") == "1.0.94.91.99.255"
              and j4b[2]["read"] == 3, (fails(), j4b))
        # older copies, then the originals out: on a hypertable an UPDATE of ts cannot cross a chunk edge
        conn.execute("""INSERT INTO meter_events (ts, meter_id, kind, severity, message, job_id, data)
                        SELECT ts - interval '25 hours', meter_id, kind, severity, message, job_id, data
                        FROM meter_events WHERE kind = 'instant_profile_failed' AND ts > now() - interval '1 hour'""")
        conn.execute("""DELETE FROM meter_events WHERE kind = 'instant_profile_failed'
                        AND ts > now() - interval '1 hour'""")
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        j4c = inst_jobs()[-1]
        check("a day after the last failure the profile is tried again",
              fails() == 4 and j4c[1] == "done" and "profile_skipped" not in j4c[2], (fails(), j4c))
        assert cli("set-model", "FAKE", "--no-instant-profile", "--no-scaler-profile")[0] == 0
        conn.execute("DELETE FROM meter_scalers WHERE obis = '1.0.32.7.0.255'")
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        cli("enqueue", "M1", "instant")
        service("--once").run_once()
        assert cli("trace", "M1", "--off")[0] == 0
        j5, j6 = inst_jobs()[-2:]
        check("register path: a missing scaler is read once, then comes from the cache (one request less)",
              j5[1] == j6[1] == "done" and tx_frames(j5[0]) == tx_frames(j6[0]) + 1 == 5
              and q(conn, "SELECT count(*) FROM meter_scalers WHERE obis = '1.0.32.7.0.255'")[0][0] == 1,
              (j5, j6, tx_frames(j5[0]), tx_frames(j6[0])))
        cli("enqueue", "M1", "objects")
        service("--once").run_once()
        check("objects job drops the meter's layout cache",
              q(conn, """SELECT count(*) FROM meter_scalers s JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M1'""")[0][0] == 0)

        # ---- block load: scalers from its IS 15959 scaler profile, an unreadable one remembered,
        # the model's instantaneous profile left to the instant jobs, an open link not claimable
        bl_list = os.path.join(tmp, "bl.json")
        with open(bl_list, "w") as f:
            json.dump([{"obis": "0.0.1.0.0.255", "class": 8, "name": "Clock"},
                       {"obis": INST_PROFILE, "class": 7, "name": "Instantaneous profile"},
                       {"obis": BLOCK, "class": 7, "name": "Block load"}], f)
        assert cli("add-model", "FAKE-BL", "--list", bl_list)[0] == 0
        assert cli("set-model", "FAKE-BL", "--instant-profile", INST_PROFILE, "--scaler-profile", SCALER_PROFILE)[0] == 0
        assert cli("add-meter", "M7", "--model", "FAKE-BL", "--device", "DEV7", "--password", "Hello")[0] == 0
        assert cli("trace", "M7", "--hours", "1")[0] == 0
        pjobs = lambda: q(conn, """SELECT j.job_id, j.status, j.result FROM jobs j JOIN meters m USING (meter_id)
                                   WHERE m.serial = 'M7' AND j.kind = 'profile' ORDER BY j.job_id""")  # noqa: E731
        cli("enqueue", "M7", "profile")
        service("--once").run_once()
        p1 = pjobs()[-1]
        lp = q(conn, """SELECT profile_obis, vals, units FROM load_profile l JOIN meters m USING (meter_id)
                        WHERE m.serial = 'M7' ORDER BY ts""")
        check("profile job: block load only, the model's instantaneous profile is left to instant jobs",
              p1[1] == "done" and p1[2]["rows"] == 3 and {r[0] for r in lp} == {BLOCK}, (p1, [r[0] for r in lp]))
        last = lp[-1] if lp else (None, {}, {})
        check("block load scaled from its scaler profile, with units; unreadable scaler stored raw",
              last[1].get("1.0.32.27.0.255") == 230.52 and last[1].get("1.0.13.27.0.255") == 0.998
              and last[1].get("1.0.31.27.0.255") == 512 and last[2].get("1.0.32.27.0.255") == "V"
              and "1.0.31.27.0.255" not in last[2], last)
        sc = {r[0]: r[1:] for r in q(conn, """SELECT obis, scaler, unit FROM meter_scalers s
                                             JOIN meters m USING (meter_id) WHERE m.serial = 'M7'""")}
        check("scalers cached: block load channels, the unreadable one as 'no scaler'",
              sc.get("1.0.32.27.0.255") == (0.01, 35) and sc.get("1.0.31.27.0.255") == (1.0, 255), sc)
        first_tx = tx_frames(p1[0])
        cli("enqueue", "M7", "profile", "--from", (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat())
        service("--once").run_once()
        p2 = pjobs()[-1]
        # first: columns, scaler profile columns + buffer, the unreadable scaler, rows, DISC;
        # then rows + DISC only
        check("second profile read: no scaler requests (the failed one is remembered)",
              p2[1] == "done" and tx_frames(p2[0]) == 2 and first_tx >= 6, (first_tx, tx_frames(p2[0])))
        assert cli("trace", "M7", "--off")[0] == 0
        sv = service()
        mid7 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'M7'")[0][0]
        cli("enqueue", "M7", "instant")
        sv.online = {"DEV7"}
        sv.linked = {mid7}
        with sv.connect_db() as sconn:
            blocked = sv.claim(sconn, "test")
            sv.linked.clear()
            got = sv.claim(sconn, "test")
            held = mid7 in sv.linked
            sconn.execute("UPDATE jobs SET status = 'cancelled' WHERE meter_id = %s AND status = 'running'", (mid7,))
            if isinstance(got, dict):
                sv.release_lease(sconn, got["meter"])
        check("meter with an open link not claimable; a claim marks it linked",
              blocked is None and isinstance(got, dict) and got["meter"]["serial"] == "M7" and held, (blocked, got))
        s1 = service("--once")
        cli("enqueue", "M7", "instant")
        s1.run_once()
        check("after the visit the link is released", not s1.linked and
              q(conn, """SELECT j.status FROM jobs j JOIN meters m USING (meter_id) WHERE m.serial = 'M7'
                         AND j.kind = 'instant' ORDER BY j.job_id DESC LIMIT 1""")[0][0] == "done", s1.linked)

        # ---- daily and billing profiles
        conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group) VALUES
                        ('FAKE-BL', %s, 7, 'Daily load', 'profile'), ('FAKE-BL', %s, 7, 'Billing', 'profile')""",
                     (DAILY, BILLING))
        n_block = q(conn, "SELECT count(*) FROM load_profile WHERE profile_obis = %s", BLOCK)[0][0]
        code, out = cli("enqueue", "M7", "instant", "--profile", DAILY)
        check("cli enqueue --profile: profile jobs only", code != 0 and "only apply to profile" in out, out)
        cli("enqueue", "M7", "profile", "--profile", DAILY, "--profile", BILLING)
        service("--once").run_once()
        p3 = pjobs()[-1]
        rows = lambda obis: q(conn, """SELECT ts, vals, units, time_src FROM load_profile l JOIN meters m USING (meter_id)
                                        WHERE m.serial = 'M7' AND profile_obis = %s ORDER BY ts""", obis)  # noqa: E731
        d, b = rows(DAILY), rows(BILLING)
        tz = ZoneInfo(TZ)
        check("--profile: only the listed profiles read (block load untouched)",
              p3[1] == "done" and q(conn, "SELECT count(*) FROM load_profile WHERE profile_obis = %s", BLOCK)[0][0]
              == n_block, p3)
        check("daily profile: first read goes back past --backfill-days (3 midnights), kVAh with unit",
              len(d) == 3 and d[-1][1] == {"1.0.9.8.0.255": 2449200.0} and d[-1][2] == {"1.0.9.8.0.255": "VAh"}
              and d[-1][0] == NOW_LOCAL.replace(hour=0, minute=0, tzinfo=tz) - timedelta(days=1), d)
        check("billing: billing date register is the row time, all closed periods stored",
              [r[0] for r in b] == [BILLING_ROWS[0][0].replace(tzinfo=tz), BILLING_ROWS[1][0].replace(tzinfo=tz)]
              and all(r[3] == "session" for r in b), b)
        md_t = (BILLING_ROWS[1][3]).replace(tzinfo=tz).isoformat()
        check("billing values: energy, maximum demand and its time (ISO), units",
              b[-1][1] == {"1.0.1.8.1.255": 1200.0,
                           "1.0.1.6.0.255": 3601.0, "1.0.1.6.0.255:5": md_t}
              and b[-1][2].get("1.0.1.8.1.255") == "Wh" and b[-1][2].get("1.0.1.6.0.255") == "W", b[-1])
        cur = q(conn, """SELECT c.ts, c.ts_net, c.vals FROM billing_current c JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M7' AND c.profile_obis = %s""", BILLING)
        check("billing: the open period's row kept apart in billing_current, network time from the clock check",
              len(cur) == 1 and cur[0][2]["1.0.1.8.1.255"] == 1400.0 and p3[2]["current"] == 1
              and 80 < (cur[0][1] - cur[0][0]).total_seconds() < 120, (cur, p3[2]))
        bev = lambda: q(conn, """SELECT e.data FROM meter_events e JOIN meters m USING (meter_id)
                                 WHERE m.serial = 'M7' AND e.kind = 'billing_period' ORDER BY e.ts""")  # noqa: E731
        check("billing: first read of the history is no billing_period event", bev() == [], bev())
        for bp in BILL_PROFILES:
            bp.buffer.append([octets(month_start(0)), 1300, 3500, GXDateTime(month_start(0) + timedelta(hours=7))])
        cli("enqueue", "M7", "profile", "--profile", BILLING)
        service("--once").run_once()
        p4, b2, ev = pjobs()[-1], rows(BILLING), bev()
        check("billing: next read from the last stored period gets only the new one, and a billing_period event",
              p4[1] == "done" and p4[2]["rows"] == 1 and len(b2) == 3 and len(ev) == 1
              and ev[0][0]["billing_date"] == month_start(0).replace(tzinfo=tz).isoformat(), (p4, ev))
        check("billing_current replaced, still one row",
              q(conn, """SELECT count(*) FROM billing_current c JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M7'""")[0][0] == 1)
        sv = service()
        check("cell_time: octets, zeros, GXDateTime, before 2000",
              sv.cell_time(octets(datetime(2026, 11, 1))) == datetime(2026, 11, 1, tzinfo=tz)
              and sv.cell_time(bytes(12)) is None and sv.cell_time(b"\xff" * 12) is None
              and sv.cell_time(GXDateTime(datetime(2026, 1, 2, 3, 4))) == datetime(2026, 1, 2, 3, 4, tzinfo=tz)
              and sv.cell_time(GXDateTime(datetime(1999, 1, 1))) is None and sv.cell_time("x") is None)
        check("event_time: the AVON's 2000-01-01 00:00 and zeros mean an empty log",
              sv.event_time(GXDateTime(datetime(2000, 1, 1))) is None and sv.event_time(bytes(12)) is None
              and sv.event_time(GXDateTime(datetime(2000, 1, 1, 0, 0, 1))) == datetime(2000, 1, 1, 0, 0, 1, tzinfo=tz)
              and sv.event_time(GXDateTime(datetime(2026, 12, 9, 13, 12, 56))) == datetime(2026, 12, 9, 13, 12, 56, tzinfo=tz))

        # ---- event logs
        check("read group: IS 15959 event logs are read by events jobs",
              hes_cli.read_group_of(VOLT_LOG, 7) == "events" and hes_cli.read_group_of(BILLING, 7) == "profile"
              and hes_cli.read_group_of("0.0.99.98.1.255", 1) == "instant")
        conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group) VALUES
                        ('FAKE-BL', %s, 7, 'Voltage events', 'events'), ('FAKE-BL', %s, 7, 'Power events', 'events')""",
                     (VOLT_LOG, POWER_LOG))
        code, out = cli("enqueue", "M7", "events", "--from", "2026-01-01T00:00")
        check("cli enqueue events: no --from / --to", code != 0 and "only apply" in out, out)
        cli("enqueue", "M7", "events")
        service("--once").run_once()
        ejobs = lambda: q(conn, """SELECT j.job_id, j.status, j.result FROM jobs j JOIN meters m USING (meter_id)
                                   WHERE m.serial = 'M7' AND j.kind = 'events' ORDER BY j.job_id""")  # noqa: E731
        mlog = lambda: q(conn, """SELECT l.log_obis, l.ts, l.code, l.vals, l.units, l.ts_net, l.time_src
                                  FROM meter_log l JOIN meters m USING (meter_id)
                                  WHERE m.serial = 'M7' ORDER BY l.ts, l.code""")  # noqa: E731
        alarms = lambda: q(conn, """SELECT e.severity, e.message, e.data FROM meter_events e JOIN meters m USING (meter_id)
                                    WHERE m.serial = 'M7' AND e.kind = 'meter_alarm' ORDER BY e.ts, e.message""")  # noqa: E731
        e1, rows1 = ejobs()[-1], mlog()
        check("events job: both logs read whole, every row stored (also 400 days old)",
              e1[1] == "done" and e1[2]["events"] == 5 and len(rows1) == 5
              and [r[2] for r in rows1] == [7, 8, 1, 101, 102]
              and rows1[0][1] == VOLT_ROWS[0][0].replace(tzinfo=tz), (e1, rows1))
        check("events: captured values scaled with the event scaler profile, unit, network time",
              rows1[2][3] == {"1.0.31.7.0.255": 2.75} and rows1[2][4] == {"1.0.31.7.0.255": "A"}
              and rows1[-1][3] == {} and rows1[2][6] == "session"
              and 80 < (rows1[2][5] - rows1[2][1]).total_seconds() < 130, rows1[2])
        check("events job result: the meter's entry count next to the rows it sent",
              e1[2]["logs"] == {VOLT_LOG: {"rows": 3}, POWER_LOG: {"rows": 2}},
              e1[2])
        check("events: first read of a log is history, no meter_alarm", alarms() == [], alarms())
        for vlog, plog in EVENT_LOGS:
            vlog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(hours=1)), 57, 0])     # code 57: R-phase CT open
            plog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(minutes=30)), 101])
        cli("enqueue", "M7", "events")
        service("--once").run_once()
        e2, al = ejobs()[-1], alarms()
        check("events: the next read stores only the new rows",
              e2[1] == "done" and e2[2]["events"] == 2 and e2[2]["events_received"] == 7 and len(mlog()) == 7, e2)
        check("events: new events raise meter_alarm events with the code's severity",
              [(a[0], a[1].split(" at ")[0]) for a in al] == [("info", "Power failure occurred"),
                                                              ("warning", "R-phase CT open occurred")]
              and al[1][2]["code"] == 57 and al[1][2]["log"] == VOLT_LOG and e2[2]["alarms"] == 2, al)
        cli("enqueue", "M7", "events", "--profile", POWER_LOG)
        service("--once").run_once()
        e3 = ejobs()[-1]
        check("events --profile: one log only; nothing new, no alarm",
              e3[1] == "done" and e3[2]["events"] == 0 and list(e3[2]["logs"]) == [POWER_LOG] and len(alarms()) == 2, e3)
        for _vlog, plog in EVENT_LOGS:
            for k in range(hes_service.ALARM_MAX + 2):
                plog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(minutes=29 - k)), 102 if k % 2 else 101])
        cli("enqueue", "M7", "events")
        service("--once").run_once()
        al = alarms()
        check("events: more than ALARM_MAX new alarms make one summary event",
              len(al) == 3 and al[-1][1].startswith(f"{hes_service.ALARM_MAX + 2} new meter events")
              and al[-1][2]["counts"] == {"Power failure occurred": 11, "Power failure restored": 11}, al[-1:])
        code, out = cli("meter-log", "M7", "--log", VOLT_LOG)
        check("cli meter-log: names from event_codes", code == 0 and "R-phase CT open - occurred" in out
              and "Over voltage - restored" in out and "(4 rows)" in out, out)

        # ---- lost sessions (the meter answers DM, or the reply comes too late): log in again
        assert cli("add-meter", "M8", "--model", "FAKE-BL", "--device", "DEV8", "--password", "Hello")[0] == 0
        assert cli("trace", "M8", "--hours", "1")[0] == 0
        mid8 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'M8'")[0][0]
        j8 = lambda: q(conn, """SELECT job_id, status, attempts, error, result FROM jobs
                                WHERE meter_id = %s ORDER BY job_id DESC LIMIT 1""", mid8)[0]  # noqa: E731
        rc8 = lambda job: [r[0] for r in q(conn, """SELECT message FROM meter_events WHERE meter_id = %s
                                                   AND kind = 'reconnect' AND job_id IS NOT DISTINCT FROM %s
                                                   ORDER BY ts""", mid8, job)]  # noqa: E731
        tx8 = lambda job: [bytes(r[0]) for r in q(conn, """SELECT frame FROM meter_traces WHERE meter_id = %s
                                                          AND job_id = %s AND dir = 'tx' ORDER BY ts, seq""",
                                                  mid8, job)]  # noqa: E731
        FAULTS.set(("dm", POWER_ATTR2, 1))
        cli("enqueue", "M8", "events")
        service("--once").run_once()
        ja = j8()
        sent = tx8(ja[0])
        check("lost session (DM) mid-job: logged in again, the job is done with both logs",
              ja[1] == "done" and ja[4]["errors"] == {} and ja[4]["reconnects"] == 1
              and set(ja[4]["logs"]) == {VOLT_LOG, POWER_LOG}, ja)
        check("lost session: only the lost read is sent again",
              sum(POWER_ATTR2 in f for f in sent) == 2 and sum(VOLT_ATTR2 in f for f in sent) == 1,
              (sum(POWER_ATTR2 in f for f in sent), sum(VOLT_ATTR2 in f for f in sent)))
        check("lost session: a 'reconnect' info event for the job",
              len(rc8(ja[0])) == 1 and "logged in again (1 of 2)" in rc8(ja[0])[0], rc8(ja[0]))
        check("lost session: the trace keeps every frame as tx / rx",
              {r[0] for r in q(conn, "SELECT DISTINCT dir FROM meter_traces WHERE meter_id = %s", mid8)} <= {"tx", "rx"})
        FAULTS.set(("stall", VOLT_ATTR2, 1, 6.5))         # later than --frame-timeout 5
        cli("enqueue", "M8", "events")
        service("--once").run_once()
        jb = j8()
        check("stalled link (late reply): logged in again, the job is done",
              jb[1] == "done" and jb[4]["errors"] == {} and jb[4]["reconnects"] == 1, jb)
        FAULTS.set(("dm", AARQ, 1))
        before = len(rc8(None))
        cli("enqueue", "M8", "instant")
        service("--once").run_once()
        jc = j8()
        check("lost session at login: one more try, the job is done",
              jc[1] == "done" and len(rc8(None)) == before + 1 and "login failed" in rc8(None)[-1],
              (jc, rc8(None)[before:]))
        FAULTS.set(("dm", POWER_ATTR2, -1))
        cli("enqueue", "M8", "events")
        service("--once").run_once()
        jd = j8()
        check("session lost every time: --reconnects per attempt, then the normal backoff until failed",
              jd[1] == "failed" and jd[2] == 5 and "after 2 reconnect(s)" in (jd[3] or "") and len(rc8(jd[0])) == 10,
              (jd[:4], len(rc8(jd[0]))))
        FAULTS.set()

        # ---- event check: each instant job reads the logs' newest-entry times, reads only changed logs
        state7 = lambda: {r[0]: r[1:] for r in q(conn, """SELECT s.log_obis, s.reg_ts, s.last_ts, s.last_code,
                                                                  s.seen_ts, s.checked_at IS NOT NULL
                                                           FROM meter_log_state s JOIN meters m USING (meter_id)
                                                           WHERE m.serial = 'M7'""")}  # noqa: E731
        ijob7 = lambda: q(conn, """SELECT j.job_id, j.status, j.result FROM jobs j JOIN meters m USING (meter_id)
                                   WHERE m.serial = 'M7' AND j.kind = 'instant' ORDER BY j.job_id DESC LIMIT 1""")[0]  # noqa: E731
        ecjobs = lambda: q(conn, """SELECT j.job_id, j.status, j.params, j.result, j.requested_by
                                    FROM jobs j JOIN meters m USING (meter_id)
                                    WHERE m.serial = 'M7' AND j.source = 'event_check' ORDER BY j.job_id""")  # noqa: E731
        st = state7()
        newest = {obis: max(r[1] for r in mlog() if r[0] == obis) for obis in (VOLT_LOG, POWER_LOG)}
        check("bookmarks: an events read marks each log's newest entry (time and code)",
              set(st) == {VOLT_LOG, POWER_LOG} and all(st[o][1] == newest[o] and st[o][0] == newest[o] for o in st)
              and st[VOLT_LOG][2] == 57, st)
        cli("enqueue", "M7", "instant")
        service("--once").run_once()
        i1 = ijob7()
        check("event check: nothing new, no log read",
              i1[1] == "done" and i1[2]["event_check"] == {"logs": 2, "changed": []} and ecjobs() == []
              and state7()[POWER_LOG][3] == newest[POWER_LOG] and state7()[POWER_LOG][4], (i1[2], ecjobs()))
        for _vlog, plog in EVENT_LOGS:
            plog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(minutes=5)), 101])
        cli("enqueue", "M7", "instant")
        service("--once").run_once()
        i2, ec = ijob7(), ecjobs()
        new_ts = (NOW_LOCAL - timedelta(minutes=5)).replace(tzinfo=tz)
        check("event check: a changed log gets an events job for that log only, in the same visit",
              i2[2]["event_check"]["changed"] == [POWER_LOG] and len(ec) == 1 and ec[0][1] == "done"
              and ec[0][2] == {"profiles": [POWER_LOG]} and list(ec[0][3]["logs"]) == [POWER_LOG]
              and ec[0][3]["events"] == 1 and ec[0][4] == "event-check", (i2[2], ec))
        check("event check: the bookmark moves to the new entry; its alarm is raised",
              state7()[POWER_LOG][:3] == (new_ts, new_ts, 101) and alarms()[-1][2]["code"] == 101
              and alarms()[-1][2]["log"] == POWER_LOG, (state7()[POWER_LOG], alarms()[-1:]))
        for _vlog, plog in EVENT_LOGS:          # the same code again: only its time tells it is new
            plog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(minutes=2)), 101])
        cli("enqueue", "M7", "instant")
        service("--once").run_once()
        ec = ecjobs()
        check("event check: the same code with a new time is caught",
              len(ec) == 2 and ec[1][1] == "done" and ec[1][3]["events"] == 1
              and state7()[POWER_LOG][1] == (NOW_LOCAL - timedelta(minutes=2)).replace(tzinfo=tz), ec[-1:])
        conn.execute("DELETE FROM meter_log_state")
        cli("enqueue", "M7", "instant")
        service("--once").run_once()
        st = state7()
        check("event check: no bookmark yet starts one from the newest stored row, no read",
              len(ecjobs()) == 2 and set(st) == {VOLT_LOG, POWER_LOG}
              and st[POWER_LOG][0] == st[POWER_LOG][1] == (NOW_LOCAL - timedelta(minutes=2)).replace(tzinfo=tz)
              and st[VOLT_LOG][2] == 57, st)
        for _vlog, plog in EVENT_LOGS:
            plog.buffer.append([GXDateTime(NOW_LOCAL - timedelta(minutes=1)), 102])
        cli("enqueue", "M7", "instant")
        cli("enqueue", "M7", "events")
        service("--once").run_once()
        check("event check: a visit with an events job already reads every log, no extra job",
              len(ecjobs()) == 2 and state7()[POWER_LOG][2] == 102
              and ijob7()[2]["event_check"]["changed"] == [POWER_LOG], (ecjobs()[-1:], state7()[POWER_LOG]))
        mid7 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'M7'")[0][0]
        service().store_event_check(conn, {"meter_id": mid7}, {"_event_seen": {"0.0.99.98.5.255": None},
                                                                "_event_changed": []})
        check("event check: an empty log (no time) gets a bookmark without times",
              state7().get("0.0.99.98.5.255", ())[:4] == (None, None, None, None), state7().get("0.0.99.98.5.255"))
        conn.execute("DELETE FROM meter_log_state WHERE log_obis = '0.0.99.98.5.255'")
        cli("enqueue", "M7", "instant")
        service("--once", "--no-event-check").run_once()
        check("--no-event-check: instant jobs skip the check", "event_check" not in ijob7()[2], ijob7()[2])
        sched7 = lambda: conn.execute("""INSERT INTO jobs (meter_id, kind, source, requested_by)
                                         VALUES (%s, 'instant', 'schedule', 'scheduler')""", (mid7,))  # noqa: E731
        sched7()
        service("--once").run_once()
        check("--event-check-every: a scheduled instant job skips a check made less than 12 h ago",
              ijob7()[1] == "done" and "event_check" not in ijob7()[2], ijob7()[2])
        conn.execute("UPDATE meter_log_state SET checked_at = now() - interval '13 hours' WHERE meter_id = %s", (mid7,))
        sched7()
        service("--once").run_once()
        check("--event-check-every: a scheduled instant job checks when the last check is older",
              ijob7()[2].get("event_check", {}).get("logs") == 2, ijob7()[2])
        sched7()
        service("--once", "--event-check-every", "0").run_once()
        check("--event-check-every 0: every instant job checks", "event_check" in ijob7()[2], ijob7()[2])
        cli("enqueue", "M7", "instant")
        service("--once").run_once()
        check("--event-check-every: an interactive instant job always checks", "event_check" in ijob7()[2], ijob7()[2])
        # a job asked for during a visit runs on the open session, not in a new visit
        sv = service("--once")
        logins, store0, login0 = [], sv.store, sv.login
        sv.login = lambda *a: (logins.append(1), login0(*a))[1]

        def store_and_ask(*a):
            store0(*a)
            if a[2]["kind"] == "instant" and not logins[1:]:
                logins.append("asked")
                assert cli("enqueue", "M7", "clock")[0] == 0
        sv.store = store_and_ask
        cli("enqueue", "M7", "instant")
        sv.run_once()
        clk = q(conn, """SELECT j.status FROM jobs j JOIN meters m USING (meter_id)
                         WHERE m.serial = 'M7' AND j.kind = 'clock' ORDER BY j.job_id DESC LIMIT 1""")
        check("late job: a read asked for during the visit runs in it (one login)",
              clk == [("done",)] and logins == [1, "asked"], (clk, logins))
        # ---- leases: a visit holds its meter's lease; every job change checks it (fencing)
        lease7 = lambda: q(conn, """SELECT owner, epoch, expires_at > now(), token FROM meter_leases
                                    WHERE meter_id = %s""", mid7)  # noqa: E731
        ev7 = lambda kind: q(conn, "SELECT message, data FROM meter_events WHERE meter_id = %s AND kind = %s "
                                   "ORDER BY event_id", mid7, kind)  # noqa: E731
        check("lease: a finished visit leaves its lease released (owner cleared, expired), epoch counted",
              lease7() and lease7()[0][0] is None and lease7()[0][2] is False and lease7()[0][1] >= 1, lease7())
        # another worker takes the meter over while this one reads: its commit changes nothing
        sv = service("--once")
        read0 = sv.read_instant_any

        def read_then_taken(*a):
            r = read0(*a)
            conn.execute("""WITH l AS (UPDATE meter_leases SET token = gen_random_uuid(), owner = 'otherhost:1:w0',
                                              epoch = epoch + 1, expires_at = now() + interval '1 hour'
                                           WHERE meter_id = %s RETURNING token)
                            UPDATE jobs SET lease_token = l.token FROM l
                            WHERE jobs.meter_id = %s AND jobs.status = 'running'""", (mid7, mid7))
            return r
        sv.read_instant_any = read_then_taken
        n_read = q(conn, "SELECT count(*) FROM readings WHERE meter_id = %s", mid7)[0][0]
        cli("enqueue", "M7", "instant")
        sv.run_once()
        jl = ijob7()
        check("fencing: a visit whose lease was taken over stores nothing and leaves the job alone",
              jl[1] == "running" and q(conn, "SELECT count(*) FROM readings WHERE meter_id = %s", mid7)[0][0] == n_read
              and len(ev7("lease_lost")) == 1 and lease7()[0][0] == "otherhost:1:w0" and lease7()[0][2],
              (jl[:2], ev7("lease_lost"), lease7()))
        service("--once").run_once()
        check("fencing: a meter with a live lease of another worker is not claimed", ijob7()[1] == "running", ijob7()[:2])
        epoch0 = lease7()[0][1]
        conn.execute("UPDATE meter_leases SET expires_at = now() - interval '1 second' WHERE meter_id = %s", (mid7,))
        service("--once").run_once()
        ex = ev7("lease_expired")
        # (the --once run's scheduler pass requeues the job first, the claim then takes the lease over)
        check("takeover: an expired lease is taken over (epoch + 1, lease_expired), its job runs again",
              ijob7()[1] == "done" and len(ex) == 1 and ex[0][1]["owner"] == "otherhost:1:w0"
              and lease7()[0][1] == epoch0 + 1, (ijob7()[:2], ex, lease7()))
        # the scheduler requeues running jobs whose lease expired (the meter may be offline: no claim)
        sv = service()
        sv.online = {"DEV7"}
        cli("enqueue", "M7", "instant")
        with sv.connect_db() as sconn:
            v = sv.claim(sconn, "test")
            sconn.execute("UPDATE meter_leases SET expires_at = now() - interval '1 second' WHERE meter_id = %s",
                          (mid7,))
            sv.schedule(sconn)
        jl = ijob7()
        check("scheduler: a running job without a live lease is requeued (job_requeued)",
              isinstance(v, dict) and jl[1] == "queued"
              and q(conn, "SELECT error FROM jobs WHERE job_id = %s", jl[0])[0][0] == "requeued: its visit lost the lease"
              and any("lost the lease" in e[0] for e in q(conn, "SELECT message FROM meter_events WHERE job_id = %s "
                                                                "AND kind = 'job_requeued'", jl[0])), jl[:2])
        service("--once").run_once()
        # keeper: renews this process's leases; one it cannot renew, or a visit past --max-visit, is lost
        sv = service("--lease-ttl", "120")
        sv.online = {"DEV7"}
        cli("enqueue", "M7", "instant")
        with sv.connect_db() as sconn:
            v = sv.claim(sconn, "test")
            tok = v["meter"]["_lease"]["token"]
            sconn.execute("UPDATE meter_leases SET expires_at = now() + interval '5 seconds' WHERE meter_id = %s",
                          (mid7,))
            sv.renew_leases(sconn)
            renewed = q(conn, "SELECT expires_at > now() + interval '100 seconds' FROM meter_leases "
                              "WHERE meter_id = %s", mid7)[0][0] and tok not in sv.lost
            sv.leases[tok]["t0"] -= 3601
            sv.renew_leases(sconn)
            too_long = tok in sv.lost
            sv.lost.clear()
            sv.leases[tok]["t0"] += 3601
            sconn.execute("UPDATE meter_leases SET expires_at = now() - interval '1 second' WHERE meter_id = %s",
                          (mid7,))
            sv.renew_leases(sconn)
            expired = tok in sv.lost
            sv.release_lease(sconn, v["meter"])
        check("keeper: renews a live lease; marks lost one past --max-visit or expired",
              renewed and too_long and expired, (renewed, too_long, expired))
        service("--once").run_once()
        # claim: candidates from the jobs side and meters.online; this process's newer view wins
        def claim_once(sv):
            with sv.connect_db() as sconn:
                v = sv.claim(sconn, "test")
                if isinstance(v, dict):         # put it back for the next case
                    sv.requeue_busy(sconn, v["meter"], v["jobs"], "test")
                    sconn.execute("UPDATE jobs SET due_at = now() WHERE meter_id = %s AND status = 'queued'",
                                  (mid7,))
                    sv.release_lease(sconn, v["meter"])
                    sv.linked.discard(mid7)     # (the worker does this when its link is closed)
                return v if not isinstance(v, dict) else v["meter"]["serial"]
        cli("enqueue", "M7", "instant")
        sv = service()
        sv.online = {"DEV7"}
        conn.execute("UPDATE meters SET online = false WHERE serial = 'M7'")
        c_dboff = claim_once(sv)
        sv.queue_link("DEV7", True)
        c_pendon = claim_once(sv)
        sv.pending_links.clear()
        conn.execute("UPDATE meters SET online = true WHERE serial = 'M7'")
        c_on = claim_once(sv)
        sv.online = {"DEV7", "DEV1"}
        sv.queue_link("DEV7", False)
        c_pendoff = claim_once(sv)
        sv.pending_links.clear()
        sv.online = {"DEV1"}
        c_memoff = claim_once(sv)
        check("claim: database offline not claimed; an online not yet written is; online is; "
              "an offline not yet written is not; offline in this process (other boards online) is not",
              (c_dboff, c_pendon, c_on, c_pendoff, c_memoff) == (None, "M7", "M7", None, None),
              (c_dboff, c_pendon, c_on, c_pendoff, c_memoff))
        service("--once").run_once()
        # one scheduler: the process holding the advisory lock; another takes over when it ends
        a_, b_ = service(), service()
        ca, cb = a_.connect_db(), b_.connect_db()
        lead = (a_.try_leader(ca), b_.try_leader(cb), a_.try_leader(ca))
        cli("enqueue", "M7", "instant")
        jid = ijob7()[0]
        conn.execute("UPDATE jobs SET status = 'running', lease_token = NULL WHERE job_id = %s", (jid,))
        service("--once").run_once()            # not the leader: no scheduler pass, the orphan stays
        nonleader = q(conn, "SELECT status FROM jobs WHERE job_id = %s", jid)[0][0]
        ca.close()
        took = b_.try_leader(cb)
        cb.close()
        service("--once").run_once()            # leader now: requeues the orphan, then runs it
        leader = q(conn, "SELECT status FROM jobs WHERE job_id = %s", jid)[0][0]
        check("scheduler lock: one holder; a --once run without it skips the scheduler pass; "
              "freed when the holder's session ends",
              lead == (True, False, True) and nonleader == "running" and took and leader == "done",
              (lead, nonleader, took, leader))
        # restart on this host: leases of processes that no longer run are freed at once, live ones kept
        host = socket.gethostname()
        sv = service()
        sv.online = {"DEV7", "DEV1"}
        cli("enqueue", "M7", "instant")
        cli("enqueue", "M1", "instant")
        with sv.connect_db() as sconn:
            dead = sv.claim(sconn, f"{host}:999999:w0")
            alive = sv.claim(sconn, f"{host}:{os.getppid()}:w0")
            sv.free_dead_leases(sconn)
        live = {r[0]: r[1] for r in q(conn, """SELECT m.serial, l.expires_at > now() FROM meter_leases l
                                              JOIN meters m USING (meter_id) WHERE m.serial IN ('M1', 'M7')""")}
        check("restart: a lease of a stopped process on this host is freed, a running one's kept",
              isinstance(dead, dict) and isinstance(alive, dict) and {dead["meter"]["serial"], alive["meter"]["serial"]}
              == {"M1", "M7"} and live[dead["meter"]["serial"]] is False and live[alive["meter"]["serial"]] is True,
              (live, dead and dead["meter"]["serial"]))
        with sv.connect_db() as sconn:
            sv.release_lease(sconn, alive["meter"])
        service("--once").run_once()
        # kill -9 a second service process mid-visit: nothing committed twice, the meter free after the lease
        FAULTS.set(("stall", VOLT_ATTR2, 1, 8))
        cli("enqueue", "M8", "events")
        other = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "hes_service.py"), "--db", DB, "--router", f"127.0.0.1:{ROUTER_PORT}",
             "--broker-status", f"http://127.0.0.1:{STATUS_PORT}", "--meter-tz", TZ, "--workers", "1",
             "--frame-timeout", "60", "--lease-ttl", "6", "--once"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ev8 = lambda: q(conn, """SELECT j.job_id, j.status, j.attempts, l.owner FROM jobs j
                                 LEFT JOIN meter_leases l ON l.meter_id = j.meter_id AND l.token = j.lease_token
                                 WHERE j.meter_id = %s AND j.kind = 'events' ORDER BY j.job_id DESC LIMIT 1""", mid8)  # noqa: E731
        end = time.monotonic() + 15
        while time.monotonic() < end and not (ev8() and ev8()[0][1] == "running" and ev8()[0][3]):
            time.sleep(0.2)
        running = ev8()[0]
        t_claim = time.monotonic()
        time.sleep(1.5)
        other.kill()
        other.wait()
        sv = service()
        sv.online = {"DEV8"}
        with sv.connect_db() as sconn:
            blocked = sv.claim(sconn, "test")
        check("kill -9 mid-visit: the job stays running under the dead worker's live lease, meter not claimable",
              running[1] == "running" and f":{other.pid}:" in (running[3] or "") and blocked is None,
              (running, blocked))
        time.sleep(max(0.0, t_claim + 7 - time.monotonic()))
        before = len(q(conn, "SELECT 1 FROM meter_log WHERE meter_id = %s", mid8))
        service("--once").run_once()
        done = ev8()[0]
        ex8 = q(conn, "SELECT data FROM meter_events WHERE meter_id = %s AND kind = 'lease_expired' "
                      "ORDER BY event_id DESC LIMIT 1", mid8)
        check("kill -9 mid-visit: after the lease the next claim takes over and the job is done once",
              done[0] == running[0] and done[1] == "done" and done[2] == 0 and ex8
              and f":{other.pid}:" in ex8[0][0]["owner"]
              and len(q(conn, "SELECT 1 FROM meter_log WHERE meter_id = %s", mid8)) >= before, (done, ex8))
        FAULTS.set()
        # a stalled (not killed) worker: after its lease the next claim takes the board over in the
        # broker (higher epoch); the stalled worker finds its link gone and its lease lost, stores nothing
        FAULTS.set(("stall", VOLT_ATTR2, 1, 12))
        cli("enqueue", "M8", "events")
        other = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "hes_service.py"), "--db", DB, "--router", f"127.0.0.1:{ROUTER_PORT}",
             "--broker-status", f"http://127.0.0.1:{STATUS_PORT}", "--meter-tz", TZ, "--workers", "1",
             "--frame-timeout", "60", "--lease-ttl", "6", "--once"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.monotonic() + 15
        while time.monotonic() < end and not (ev8() and ev8()[0][1] == "running" and ev8()[0][3]):
            time.sleep(0.2)
        stalled = ev8()[0]
        epoch8 = q(conn, "SELECT epoch FROM meter_leases WHERE meter_id = %s", mid8)[0][0]
        time.sleep(7.5)                         # the stalled worker's lease (6 s) is over
        lost0 = len(q(conn, "SELECT 1 FROM meter_events WHERE meter_id = %s AND kind = 'lease_lost'", mid8))
        service("--once", "--first-frame-timeout", "30").run_once()
        done = ev8()[0]
        try:
            other.wait(timeout=30)
        except subprocess.TimeoutExpired:
            other.kill()
        lost = q(conn, "SELECT message FROM meter_events WHERE meter_id = %s AND kind = 'lease_lost' "
                       "ORDER BY event_id", mid8)[lost0:]
        broker_log.flush()
        broker_log.seek(0)
        took = f"DEV8: epoch {epoch8 + 1} takes over the session of epoch {epoch8}" in broker_log.read()
        broker_log.seek(0, 2)
        check("broker epoch: a newer lease takes the board over from a stalled worker's session",
              stalled[1] == "running" and f":{other.pid}:" in (stalled[3] or "") and took, (stalled, epoch8, took))
        check("broker epoch: the job is done once by the new visit; the stalled worker loses its lease, stores nothing",
              done[0] == stalled[0] and done[1] == "done" and done[2] == 0 and len(lost) == 1
              and other.returncode is not None, (done, lost, other.returncode))
        FAULTS.set()
        cli("enqueue", "M8", "events")           # M8 has the new power rows too: bring it up to date
        service("--once").run_once()

        # ---- name plate and configuration
        conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group) VALUES
                        ('FAKE-BL', %s, 7, 'Name plate', 'nameplate'), ('FAKE-BL', %s, 1, 'CT ratio', 'nameplate'),
                        ('FAKE-BL', '0.0.96.1.1.255', 1, 'Manufacturer', 'nameplate')""", (NAMEPLATE, CT_RATIO))
        npj = lambda serial: q(conn, """SELECT j.job_id, j.status, j.error, j.result FROM jobs j JOIN meters m
                                        USING (meter_id) WHERE m.serial = %s AND j.kind = 'nameplate'
                                        ORDER BY j.job_id DESC LIMIT 1""", serial)[0]  # noqa: E731
        npv = lambda serial: q(conn, """SELECT n.vals, n.units, n.read_at, n.changed_at FROM meter_nameplate n
                                        JOIN meters m USING (meter_id) WHERE m.serial = %s""", serial)  # noqa: E731
        npev = lambda serial, kind: q(conn, """SELECT e.severity, e.message, e.data FROM meter_events e
                                               JOIN meters m USING (meter_id) WHERE m.serial = %s AND e.kind = %s
                                               ORDER BY e.ts""", serial, kind)  # noqa: E731
        cli("enqueue", "M7", "nameplate")
        service("--once").run_once()
        j, v = npj("M7"), npv("M7")
        check("nameplate job: the name plate profile in one read, the CT ratio on its own",
              j[1] == "done" and j[3]["via"] == NAMEPLATE and j[3]["errors"] == {} and j[3]["values"] == 5
              and v and v[0][0] == {"0.0.96.1.0.255": "M7", "0.0.96.1.1.255": "FAKE METERS", FIRMWARE: "V1.0",
                                    "1.0.0.8.4.255": 900, CT_RATIO: 1}, (j, v))
        check("nameplate: first read, no change and no serial event",
              npev("M7", "nameplate_changed") == [] and npev("M7", "serial_mismatch") == [])
        first_changed = v[0][3]
        for np in NAMEPLATES:
            np.buffer[0][2] = "V1.1"
        cli("enqueue", "M7", "nameplate")
        service("--once").run_once()
        v, ev = npv("M7"), npev("M7", "nameplate_changed")
        check("nameplate: a new meter firmware is a warning event with old and new value, changed_at moves",
              v[0][0][FIRMWARE] == "V1.1" and v[0][3] > first_changed and len(ev) == 1 and ev[0][0] == "warning"
              and "Meter firmware V1.0 -> V1.1" in ev[0][1] and ev[0][2]["changed"] == {FIRMWARE: ["V1.0", "V1.1"]},
              (v, ev))
        cli("enqueue", "M7", "nameplate")
        service("--once").run_once()
        check("nameplate: the same values again, no new event, changed_at kept",
              len(npev("M7", "nameplate_changed")) == 1 and npv("M7")[0][3] == v[0][3])
        code, out = cli("nameplate", "M7")
        check("cli nameplate: labelled values", code == 0 and "Meter firmware" in out and "V1.1" in out
              and "CT ratio" in out, out)
        assert cli("add-meter", "M8NP", "--model", "FAKE-BL")[0] == 0     # no board: the job just waits
        check("add-meter: a first nameplate read is queued for a model with name plate objects",
              npj("M8NP")[1] == "queued")
        FAULTS.set(("dm", bytes.fromhex("0007" "00005e5b0aff" "02"), 1))
        cli("enqueue", "M8", "nameplate")
        service("--once").run_once()
        j, mm = npj("M8"), npev("M8", "serial_mismatch")
        check("nameplate: a lost session is retried; the meter's serial differs from M8: a warning",
              j[1] == "done" and j[3].get("reconnects") == 1 and len(mm) == 1 and mm[0][0] == "warning"
              and mm[0][2] == {"meter_serial": "M7", "registered": "M8"}, (j, mm))
        cli("enqueue", "M8", "nameplate")
        service("--once").run_once()
        check("serial mismatch: raised once, not on every read", len(npev("M8", "serial_mismatch")) == 1)
        conn.execute("UPDATE model_objects SET enabled = false WHERE model = 'FAKE-BL' AND obis = %s", (NAMEPLATE,))
        conn.execute("DELETE FROM meter_nameplate WHERE meter_id = (SELECT meter_id FROM meters WHERE serial = 'M7')")
        cli("enqueue", "M7", "nameplate")
        service("--once").run_once()
        j, v = npj("M7"), npv("M7")
        check("nameplate without the profile: the objects one by one, the serial register for the check",
              j[1] == "done" and j[3]["via"] is None and v[0][0] == {"0.0.96.1.1.255": "FAKE METERS", CT_RATIO: 1,
                                                                    "0.0.96.1.0.255": "9120944"}
              and [e[2]["meter_serial"] for e in npev("M7", "serial_mismatch")] == ["9120944"], (j, v))
        FAULTS.set()

        # ---- time-of-day tariff (activity calendar + billing schedule)
        conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group) VALUES
                        ('FAKE-BL', %s, 20, 'Activity calendar', 'tariff'),
                        ('FAKE-BL', %s, 22, 'Action schedule', 'tariff')""", (CALENDAR, BILLING_SCHEDULE))
        tj = lambda serial: q(conn, """SELECT j.job_id, j.status, j.error, j.result FROM jobs j JOIN meters m
                                       USING (meter_id) WHERE m.serial = %s AND j.kind = 'tariff'
                                       ORDER BY j.job_id DESC LIMIT 1""", serial)[0]  # noqa: E731
        tv = lambda serial: q(conn, """SELECT t.data, t.read_at, t.changed_at FROM meter_tariff t
                                       JOIN meters m USING (meter_id) WHERE m.serial = %s""", serial)  # noqa: E731
        cli("enqueue", "M7", "tariff")
        service("--once").run_once()
        j, v = tj("M7"), tv("M7")
        act = v[0][0][CALENDAR]["active"] if v else {}
        check("tariff job: the calendar and the billing schedule, with names, seasons, weeks and switches",
              j[1] == "done" and j[3]["objects"] == 2 and j[3]["errors"] == {}
              and act.get("name") == "TOD1" and act["seasons"] == [{"name": "S1", "start": "*-01-01", "week": "W1"}]
              and act["weeks"] == [{"name": "W1", "days": [1] * 7}]
              and [(x["at"], x["zone"]) for x in act["days"][0]["switches"]]
              == [("00:00", 1), ("06:00", 2), ("09:00", 3), ("12:00", 2), ("18:00", 4), ("22:00", 1)]
              and v[0][0][CALENDAR]["passive"] is None
              and v[0][0][BILLING_SCHEDULE] == {"class": 22, "script": "0.0.10.0.1.255", "selector": 1, "type": 1,
                                                 "times": [{"date": "*-*-01", "time": "00:00"}]}, (j, v))
        check("tariff: each switch keeps its slot in the meter's list",
              [x["slot"] for x in act["days"][0]["switches"]] == [1, 2, 3, 4, 5, 6], act)
        tev = lambda serial, kind: q(conn, """SELECT e.message, e.data FROM meter_events e JOIN meters m
                                              USING (meter_id) WHERE m.serial = %s AND e.kind = %s
                                              ORDER BY e.ts""", serial, kind)  # noqa: E731
        check("tariff: first read, no event", tev("M7", "tariff_changed") == [] and tev("M7", "tariff_pending") == [])
        first_changed = v[0][2]
        conn.execute("""UPDATE meter_tariff SET data = jsonb_set(data, '{%s,active,days,0,switches}',
                          (SELECT jsonb_agg(s - 'slot') FROM jsonb_array_elements(
                             data #> '{%s,active,days,0,switches}') s))""" % (CALENDAR, CALENDAR))
        cli("enqueue", "M7", "tariff")
        service("--once").run_once()
        check("tariff: the same calendar again (also after a read stored without slots), no event, "
              "changed_at kept",
              tev("M7", "tariff_changed") == [] and tv("M7")[0][2] == first_changed)
        code, out = cli("tariff", "M7", "--date", "2026-12-07")
        check("cli tariff: the day's zones, the zone hours and the billing date",
              code == 0 and "2026-12-07 (Mon): season S1, week W1, day profile 1" in out
              and "zone 1 22:00-06:00" in out and "zone 2 06:00-09:00, 12:00-18:00" in out
              and "day 1 of every month at 00:00" in out, out)
        later = datetime.now(ZoneInfo(TZ)).replace(tzinfo=None, second=0, microsecond=0) + timedelta(days=30)
        for cal in CALENDARS:
            fill_calendar(cal, switches=(("00:00", 1), ("17:00", 3), ("23:00", 1)),
                          passive=(("00:00", 1), ("18:00", 2)), activate_at=later)
        cli("enqueue", "M7", "tariff")
        service("--once").run_once()
        ch, pe, v = tev("M7", "tariff_changed"), tev("M7", "tariff_pending"), tv("M7")
        check("tariff: a new active calendar is an event with old and new, changed_at moves; a passive calendar "
              "due later is a pending event",
              len(ch) == 1 and ch[0][1]["obis"] == CALENDAR and v[0][2] > first_changed
              and len(pe) == 1 and pe[0][1]["activate_at"] == later.strftime("%Y-%m-%dT%H:%M")
              and pe[0][1]["passive"]["name"] == "TOD2", (ch, pe))
        cli("enqueue", "M7", "tariff")
        service("--once").run_once()
        check("tariff: the same pending calendar is not raised again",
              len(tev("M7", "tariff_pending")) == 1 and len(tev("M7", "tariff_changed")) == 1)
        assert cli("add-meter", "M8TF", "--model", "FAKE-BL")[0] == 0
        check("add-meter: a first tariff read is queued for a model with tariff objects", tj("M8TF")[1] == "queued")
        FAULTS.set(("dm", bytes.fromhex("0014" "00000d0000ff" "05"), 1))
        cli("enqueue", "M8", "tariff")
        service("--once").run_once()
        j = tj("M8")
        check("tariff: a lost session mid-calendar is retried and the read completes",
              j[1] == "done" and j[3].get("reconnects") == 1 and j[3]["objects"] == 2, j)
        FAULTS.set()

        # ---- boards: restart report and long outage
        svc = service()
        bev = lambda serial, kind: q(conn, """SELECT e.severity, e.message, e.data FROM meter_events e
                                              JOIN meters m USING (meter_id) WHERE m.serial = %s AND e.kind = %s
                                              ORDER BY e.ts""", serial, kind)  # noqa: E731
        with svc.connect_db() as sc:
            svc.board_boot(sc, "DEV1", {"reason": "task_watchdog", "uptime_s": 40, "login": 1, "open_fails": 3})
            svc.board_boot(sc, "DEV1", {"reason": "task_watchdog", "uptime_s": 400, "login": 2})
            svc.board_boot(sc, "DEV1", {"reason": "power_on", "uptime_s": 30, "login": 1})
            svc.board_boot(sc, "DEV1", None)
        ev = bev("M1", "bridge_restart")
        check("board restart: a warning on the first login after a watchdog restart only (not later logins, "
              "not power-on, not old firmware)",
              len(ev) == 1 and ev[0][0] == "warning" and "watchdog" in ev[0][1]
              and ev[0][2] == {"device_id": "DEV1", "reason": "task_watchdog", "uptime_s": 40, "login": 1,
                               "open_fails": 3}, ev)
        conn.execute("""UPDATE meters SET online = false, last_seen_at = now() - interval '40 minutes'
                        WHERE serial = 'M1'""")
        conn.execute("""UPDATE meters SET online = false, last_seen_at = now() - interval '10 minutes'
                        WHERE serial = 'M2'""")
        with svc.connect_db() as sc:
            svc.check_offline(sc)
            svc.check_offline(sc)
        off1, off2 = bev("M1", "board_offline"), bev("M2", "board_offline")
        check("board offline: a warning after --offline-warn (30) minutes, once per outage; none for a short drop",
              len(off1) == 1 and off1[0][0] == "warning" and "offline for 40 min" in off1[0][1]
              and off1[0][2]["device_id"] == "DEV1" and off2 == [], (off1, off2))
        conn.execute("UPDATE meters SET last_seen_at = now() - interval '2 hours' WHERE serial = 'M2'")
        quiet = service("--offline-warn", "0")
        with quiet.connect_db() as sc:
            quiet.check_offline(sc)
        check("board offline: --offline-warn 0 turns it off", bev("M2", "board_offline") == [])
        with svc.connect_db() as sc:
            sc.execute("UPDATE meters SET online = true WHERE serial IN ('M1', 'M2')")
            svc.set_online(sc, "DEV1", False)
        check("board going offline: last seen now (the outage counts from there)",
              q(conn, "SELECT now() - last_seen_at < interval '1 minute' FROM meters WHERE serial = 'M1'")[0][0])
        conn.execute("UPDATE meters SET online = true WHERE serial IN ('M1', 'M2')")

        # ---- link writes: debounced and batched (an idle board relinks every few minutes)
        lsv = service("--link-events", "--link-debounce", "30")
        on12 = lambda: dict(q(conn, "SELECT serial, online FROM meters WHERE serial IN ('M1', 'M2')"))  # noqa: E731
        seen1 = lambda: q(conn, "SELECT last_seen_at FROM meters WHERE serial = 'M1'")[0][0]  # noqa: E731
        linkev = lambda: len(q(conn, "SELECT 1 FROM meter_events e JOIN meters m USING (meter_id) "  # noqa: E731
                                     "WHERE m.serial IN ('M1', 'M2') AND e.kind IN ('online', 'offline')"))
        ev0 = linkev()
        conn.execute("UPDATE meters SET last_seen_at = now() - interval '5 minutes' WHERE serial = 'M1'")
        with lsv.connect_db() as sc:
            lsv.queue_link("DEV1", False)
            n_off = lsv.flush_links(sc)
            still = on12()["M1"]
            lsv.queue_link("DEV1", True)                # back within the debounce: a relink
            n_on = lsv.flush_links(sc)
        check("link debounce: an offline shorter than --link-debounce is not written; the relink only "
              "refreshes last_seen_at, no online / offline event",
              n_off == 0 and still is True and n_on == 1 and on12()["M1"] is True and linkev() == ev0
              and datetime.now(timezone.utc) - seen1() < timedelta(minutes=1), (n_off, still, n_on, linkev() - ev0))
        with lsv.connect_db() as sc:
            lsv.queue_link("DEV1", False)
            lsv.queue_link("DEV2", False)
            t_off = lsv.pending_links["DEV1"][1]
            n_early = lsv.flush_links(sc)
            n_late = lsv.flush_links(sc, time.monotonic() + 31)
        check("link debounce: an offline that lasted --link-debounce is written, both boards in one flush, "
              "last seen = the event time",
              n_early == 0 and n_late == 2 and on12() == {"M1": False, "M2": False} and seen1() == t_off
              and linkev() == ev0 + 2 and not lsv.pending_links, (n_early, n_late, on12(), seen1(), t_off))
        with lsv.connect_db() as sc:
            lsv.queue_link("DEV1", True)
            lsv.queue_link("DEV2", True)
            n = lsv.flush_links(sc)
        check("link writes: online is written at the next flush (batched)",
              n == 2 and on12() == {"M1": True, "M2": True} and linkev() == ev0 + 4, (n, on12()))

        # ---- boards: modem identity (IMEI, IP, ICCID) from the login
        dev = lambda d: q(conn, "SELECT imei, ip_addr, iccid, modem_seen_at IS NOT NULL FROM devices "  # noqa: E731
                                "WHERE device_id = %s", d)[0]
        IMEI, IMEI2 = "861234567890123", "869999999999999"
        with svc.connect_db() as sc:
            svc.board_modem(sc, "DEV1", None)
            check("modem: old firmware (no modem) leaves the device row alone", dev("DEV1") == (None, None, None, False))
            svc.board_modem(sc, "DEV1", {"imei": IMEI, "ip": "2405:203::10", "iccid": "89910000000000000001"})
        check("modem: the first login records IMEI, IP and ICCID without an event",
              dev("DEV1") == (IMEI, "2405:203::10", "89910000000000000001", True)
              and bev("M1", "ip_changed") == [] and bev("M1", "modem_changed") == [], dev("DEV1"))
        with svc.connect_db() as sc:
            svc.board_modem(sc, "DEV1", {"imei": IMEI, "ip": "2405:203::10", "iccid": "89910000000000000001"})
            svc.board_modem(sc, "DEV1", {"imei": IMEI, "ip": "2405:203::22", "iccid": "89910000000000000001"})
        ipc = bev("M1", "ip_changed")
        check("modem: a new IP is one info event (same IP again: none)",
              len(ipc) == 1 and ipc[0][0] == "info" and ipc[0][2]["old"] == "2405:203::10"
              and ipc[0][2]["new"] == "2405:203::22" and dev("DEV1")[1] == "2405:203::22", ipc)
        with svc.connect_db() as sc:
            svc.board_modem(sc, "DEV1", {"imei": IMEI2, "ip": "bad ip!", "iccid": "89910000000000000002"})
        mc, sc_ = bev("M1", "modem_changed"), bev("M1", "sim_changed")
        check("modem: a new IMEI or ICCID is a warning; a bad value is ignored",
              len(mc) == 1 and mc[0][0] == "warning" and IMEI2 in mc[0][1]
              and len(sc_) == 1 and sc_[0][0] == "warning"
              and dev("DEV1") == (IMEI2, "2405:203::22", "89910000000000000002", True), (mc, sc_, dev("DEV1")))
        with svc.connect_db() as sc:
            svc.board_modem(sc, "NO_SUCH_BOARD", {"imei": IMEI})
        check("modem: an unknown board is ignored", True)
        with svc.connect_db() as sc:
            svc.board_modem(sc, "DEV1", {"imei": IMEI2, "ip": "2405:203::22", "iccid": "89910000000000000002"})
        conn.execute("UPDATE devices SET modem_seen_at = now() - interval '1 hour' WHERE device_id = 'DEV1'")
        with svc.connect_db() as sc:
            svc.board_modem(sc, "DEV1", {"imei": IMEI2, "ip": "2405:203::22", "iccid": "89910000000000000002"})
        check("modem: the same identity again (an idle relink) writes nothing",
              q(conn, "SELECT modem_seen_at < now() - interval '30 minutes' FROM devices WHERE device_id = 'DEV1'")[0][0])

        code, out = cli("readings", "M1")
        check("cli readings: kWh display, drift and profile summary",
              code == 0 and "5.0" in out and "kWh" in out and "clock checked" in out
              and "profile 1.0.94.91.0.255: 3 rows" in out, out)
        code, out = cli("list", "jobs", "--meter", "M2")
        check("cli list jobs", code == 0 and "failed" in out and "association" in out, out)
        conn.close()
    finally:
        for b in boards:
            b.close()
        broker.terminate()
        broker.wait(timeout=10)
        broker_log.seek(0)
        log = broker_log.read()
        broker_log.close()
        if not all(results):
            print("--- broker log (tail) ---\n" + "\n".join(log.splitlines()[-40:]))

    ok = all(results)
    print(f"\nALL {len(results)} PASSED" if ok else "\nFAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
