#!/usr/bin/env python3
"""HES service: schedules meter reads, runs them through the broker, stores results.

  python hes/hes_service.py [--db URL] [--workers 20] [--once] ...

One process with:
  * a broker follower  - GET /devices, then the /events stream: which boards are
                         online; a board coming online moves its overdue jobs first
  * a scheduler        - every 60 s: one bulk insert per enabled row of the schedules
                         table (hes_cli.py add-schedule / list schedules; defaults:
                         instant every 4 h after the last one, profile daily at 00:30
                         spread over 3 h); requeues 'running' jobs whose visit lost
                         its lease
  * scheduler, prune and offline warnings run in one process only: the one holding
    the scheduler advisory lock (others take over when it stops)
  * N worker threads   - claim a METER (all its due jobs), open one DLMS association
                         through the broker router port, check the clock, run the
                         jobs (clock -> instant -> profile), then any of the meter's
                         jobs that fell due meanwhile (at most 3 rounds), release

Leases: a worker claims a meter by taking its lease (meter_leases, one per meter =
one per board): a token valid for --lease-ttl s, renewed while the visit runs (every
--lease-renew s and at each commit), at most --max-visit minutes. The claimed jobs carry
the token (jobs.lease_token); every change to them checks the lease in the same
transaction (fencing), so a worker whose lease expired (stalled, cut off) changes
nothing and ends its visit (a lease_lost event). An expired lease is taken over by the
next claim (epoch + 1, a lease_expired warning) and its jobs run again. At start the
service frees the leases of earlier processes on this host that no longer run. The
broker OPEN carries the lease epoch: a newer lease takes the board over from a session
of an older one (whose worker then finds its link closed and its lease gone).

Results: readings (value or value_text + unit as the meter reports it),
load_profile (one row per capture period, upsert, gap-fill from the last stored
row), clock_checks (meter - server drift), jobs.result.

Status: meters.online / last_seen_at follow the broker; read_status, last_read_at,
last_error(_at) are the outcome of the meter's last visit. Problems go to
meter_events (partial read, link error, busy, association failed, job failed,
stuck job requeued, clock drift over --drift-warn once a day); board online /
offline changes only with --link-events (boards reconnect every few minutes).
Link writes: the workers see a board's online / offline change at once (in memory);
the database gets it in one batched statement every --link-flush s, an offline only
after it has lasted --link-debounce s (30): an idle board's relink (offline, online
again within seconds) writes nothing but its last_seen_at. A board's modem identity
is written only when it differs from what this service last saw for it.
Boards: a board_offline warning when a board has been offline for --offline-warn
minutes (once per outage); a bridge_restart warning when a board logs in for the
first time after a watchdog / crash / brown-out restart (its HELLO boot report).
Instant values: register by register, or with the model's instant_profile set
(IS 15959: 1.0.94.91.0.255) all columns of that profile in one read, scaled from
its scaler_profile (1.0.94.91.3.255); a refused profile falls back to the registers
(instant_profile_failed event). Profile column lists and register scalers are
cached per meter in the database (meter_profile_columns, meter_scalers) and read
again after --layout-max-age-days, after an objects job or hes_cli.py forget-layout.
Event logs: an 'events' job (default schedule events-weekly) reads the model's IS 15959
event logs (0.0.99.98.x, read group 'events') whole into meter_log, skipping rows
already stored; a new event whose code has an alarm severity (event_codes) raises a
meter_alarm event, except on the first read of a log (its history).
Event check: an instant job also reads the time of each log's newest entry (capture
time, attribute 5, of the log's code register 0.0.96.11.x) when the meter's last check
is older than --event-check-every hours (12), and always when the job is interactive
(priority 10: "read now"). A log whose time differs from
its bookmark (meter_log_state) gets an 'events' job for that log only, source
'event_check', run in the same visit; the bookmark moves when its rows are stored.
--no-event-check turns it off. (Entry reads are not used: the AVON meter's entry count
is wrong and a read past its real last entry streams without end.)
Objects: an 'objects' job (hes_cli.py enqueue SERIAL objects) reads the association
object list into meter_objects (all classes); objects that differ from the meter's
model raise a model_mismatch event. hes_cli.py learn-model builds a model from it.
Trace: while meters.trace_until is in the future (hes_cli.py trace SERIAL), every
frame of the meter's sessions goes to meter_traces with its time, also for failed
sessions; at most --trace-max-frames per visit, LLS password masked with '*'.
Retention: every --prune-every hours, finished jobs older than --keep-jobs-days,
events older than --keep-events-days, traces older than --keep-traces-days and
audit rows older than --keep-audit-days are deleted (0 = keep). Readings, profiles
and clock checks are never pruned.

Retries: busy -> again in --busy-retry min, attempt not counted; offline / link
error -> backoff --retry-base * 2^attempt (max 60 min), counted; association
rejected -> failed at once; after max_attempts -> failed.
Lost sessions: a stalled NB-IoT link makes the meter drop the session (it answers DM)
or a frame time out. During login that gets one more try; during the reads the
worker logs in again on a new broker session and reads the object again (finished
objects and jobs are not read twice), at most --reconnects times per visit, then
the backoff above. Each time a 'reconnect' event (info); jobs.result.reconnects.

--once: one scheduler pass, read the online boards, run every claimable job,
exit (tests, cron). Settings can also come from the environment: HES_DB,
HES_ROUTER, HES_BROKER_STATUS, HES_WORKERS, HES_METER_TZ.
"""
import argparse
import http.client
import json
import logging
import os
import random
import re
import signal
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "dlms_worker"))
sys.path.insert(0, HERE)

from gurux_dlms import GXDateTime, GXDLMSClient, GXDLMSException, GXReplyData  # noqa: E402
from gurux_dlms.enums import DateTimeSkips, ObjectType, Unit  # noqa: E402
from gurux_dlms.objects import GXDLMSActionSchedule, GXDLMSActivityCalendar, GXDLMSCaptureObject  # noqa: E402

from dlms_worker import DeviceUnavailable, LinkError  # noqa: E402
from obis_reader import READ_PLAN, Entry, ObisReader  # noqa: E402

from hes_cli import NAMEPLATE_LABELS, PRIORITY_INTERACTIVE, SERIAL_OBIS, SUPPORTED_CLASSES  # noqa: E402

log = logging.getLogger("hes")


# ---- time-of-day calendar to JSON (shape: see hes_cli "time-of-day calendar") ----------
def gx_text(v):
    """A calendar / season / week name: text when printable, else hex."""
    if isinstance(v, (bytes, bytearray)):
        b = bytes(v)
        return b.decode("ascii") if all(32 <= c < 127 for c in b) else b.hex()
    return "" if v is None else str(v)


def gx_hhmm(g):
    if g is None or getattr(g, "value", None) is None:
        return None
    sk = g.skip or 0
    hh = "*" if sk & DateTimeSkips.HOUR else f"{g.value.hour:02d}"
    mm = "*" if sk & DateTimeSkips.MINUTE else f"{g.value.minute:02d}"
    return f"{hh}:{mm}"


def gx_ymd(g):
    if g is None or getattr(g, "value", None) is None:
        return None
    sk = g.skip or 0
    return "-".join(("*" if sk & flag else fmt.format(x)) for flag, fmt, x in (
        (DateTimeSkips.YEAR, "{:04d}", g.value.year), (DateTimeSkips.MONTH, "{:02d}", g.value.month),
        (DateTimeSkips.DAY, "{:02d}", g.value.day)))


def _cal_part(name, seasons, weeks, days):
    return {"name": gx_text(name),
            "seasons": [{"name": gx_text(x.name), "start": gx_ymd(x.start), "week": gx_text(x.weekName)}
                        for x in seasons or []],
            "weeks": [{"name": gx_text(x.name), "days": [x.monday, x.tuesday, x.wednesday, x.thursday, x.friday,
                                                         x.saturday, x.sunday]} for x in weeks or []],
            # slot: the switch's place in the meter's list (some models number zones by it);
            # switches with a time first, by time, then those without (unused slots)
            "days": [{"id": x.dayId, "switches": sorted(
                ({"at": gx_hhmm(a.startTime), "zone": a.scriptSelector, "script": str(a.scriptLogicalName),
                  "slot": i + 1} for i, a in enumerate(x.daySchedules or [])),
                key=lambda y: ("*" in (y["at"] or "*"), y["at"] or ""))} for x in days or []]}


def _same_cal(a, b):
    """Two calendar parts alike apart from their names and switch slots."""
    strip = lambda c: None if c is None else dict(c, name=None, days=[dict(d, switches=[  # noqa: E731
        {k: v for k, v in s.items() if k != "slot"} for s in d.get("switches") or []]) for d in c.get("days") or []])
    return strip(a) == strip(b)


def calendar_json(c):
    pas = _cal_part(c.calendarNamePassive, c.seasonProfilePassive, c.weekProfileTablePassive,
                    c.dayProfileTablePassive)
    at = getattr(c, "time", None)
    at = f"{gx_ymd(at)}T{gx_hhmm(at)}" if at is not None and getattr(at, "value", None) is not None else None
    return {"class": 20,
            "active": _cal_part(c.calendarNameActive, c.seasonProfileActive, c.weekProfileTableActive,
                                c.dayProfileTableActive),
            "passive": pas if (pas["seasons"] or pas["days"]) else None,
            "activate_at": at}


def schedule_json(s):
    t = getattr(s, "target", None)
    return {"class": 22, "script": str(t.logicalName) if t is not None else None,
            "selector": getattr(s, "executedScriptSelector", None),
            "type": int(s.type_) if getattr(s, "type_", None) is not None else None,
            "times": [{"date": gx_ymd(x), "time": gx_hhmm(x)} for x in s.executionTime or []]}

SCHEMA_VERSION = 22
DEFAULT_CLOCK = "0.0.1.0.0.255"
REGISTERS = (ObjectType.REGISTER, ObjectType.EXTENDED_REGISTER, ObjectType.DEMAND_REGISTER)
UNITS = {Unit.ACTIVE_ENERGY: "Wh", Unit.ACTIVE_POWER: "W", Unit.VOLTAGE: "V", Unit.CURRENT: "A",
         Unit.FREQUENCY: "Hz", Unit.APPARENT_ENERGY: "VAh", Unit.REACTIVE_ENERGY: "varh",
         Unit.APPARENT_POWER: "VA", Unit.REACTIVE_POWER: "var"}
class LeaseLost(Exception):
    """This worker's lease on the meter expired or was taken over: it must change nothing more."""


def pid_alive(pid):
    """Whether process pid runs on this host (Windows: OpenProcess; else signal 0)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259          # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


CLAIM_TRIES = 20                                             # picks per claim skipped as offline here
SCHEDULER_LOCK = 0x4845535F53434844                          # pg advisory lock: one scheduler ("HES_SCHD")
PROFILE_BATCH = 1000                                         # load_profile rows per INSERT
LATE_ROUNDS = 3                                              # late-job rounds per visit
JOB_ORDER = {"clock": 0, "instant": 1, "profile": 2, "events": 3, "nameplate": 4, "tariff": 5, "objects": 6}
FIRMWARE = "1.0.0.2.0.255"                                  # active firmware identifier
# IS 15959: the scaler profile of each profile (the instantaneous profile's is the model's
# scaler_profile). Block load verified on the AVON meter; the others are the standard's.
DAILY_PROFILE = "1.0.99.2."                                  # IS 15959 daily load profile
SCALER_PROFILES = {"1.0.99.1.0.255": "1.0.94.91.4.255",      # block load
                   "1.0.99.2.0.255": "1.0.94.91.5.255",      # daily load
                   "1.0.98.1.0.255": "1.0.94.91.6.255",      # billing
                   **{f"0.0.99.98.{i}.255": "1.0.94.91.7.255" for i in range(7)}}   # event logs
EVENT_CODE = "0.0.96.11."                                    # event code column of an event log
EVENT_LOG = "0.0.99.98."                                     # IS 15959 event logs
ALARM_MAX = 20            # more new alarm events in one read: one summary event instead


# ---------------- value helpers ----------------------------------------------

def unit_text(obj):
    """Unit of a register-like object as text (Wh, W, V ...), None when it has none."""
    if obj.objectType not in REGISTERS:
        return None
    u = getattr(obj, "unit", None)
    if u is None:
        return None
    try:
        u = Unit(int(u))
    except (TypeError, ValueError):
        return str(u)
    if u in (Unit.NONE, Unit.NO_UNIT):
        return None
    return UNITS.get(u, u.name)


def split_value(v):
    """DLMS value -> (number or None, text or None)."""
    if v is None:
        return None, None
    if isinstance(v, bool):
        return None, str(v).lower()
    if isinstance(v, (int, float)):
        return float(v), None
    if isinstance(v, (bytes, bytearray)):
        b = bytes(v)
        return None, b.decode("ascii") if b and all(32 <= c < 127 for c in b) else b.hex()
    return None, str(v)


def redact(frame, secret):
    """Mask every copy of the secret (LLS password) in a frame with '*'.
    A very short password also masks unrelated bytes that happen to match."""
    return frame.replace(secret, b"*" * len(secret)) if secret else frame


class TraceRecorder:
    """trace_sink for one visit: frames in memory with their time, written at the end."""

    def __init__(self, secret, max_frames):
        self.secret = secret
        self.max_frames = max_frames
        self.job_id = None              # job running now; None during association / clock check
        self.frames = []                # (ts, job_id, dir, frame)
        self.dropped = 0

    def __call__(self, tag, data):
        if len(self.frames) >= self.max_frames:
            self.dropped += 1
            return
        self.frames.append((datetime.now(timezone.utc), self.job_id, tag.lower(), redact(bytes(data), self.secret)))


def octet_time(b):
    """12-byte DLMS date-time octet string -> naive datetime, None when unset or invalid."""
    b = bytes(b)
    if len(b) != 12:
        return None
    year, month, day, hour, minute, sec = (b[0] << 8) | b[1], b[2], b[3], b[5], b[6], b[7]
    if year in (0, 0xFFFF) or month in (0, 0xFF) or day in (0, 0xFF):
        return None
    try:
        return datetime(year, month, day, 0 if hour == 0xFF else hour, 0 if minute == 0xFF else minute,
                        0 if sec == 0xFF else sec)
    except ValueError:
        return None


def round_scaled(x):
    return round(x, 6) if isinstance(x, float) else x   # 2301 * 0.1 = 230.10000000000002


class Service:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.meter_tz)
        rh, rp = cfg.router.rsplit(":", 1)
        self.router = (rh, int(rp))
        self.online = set()
        self.modems = {}            # deviceId -> modem identity, from /devices
        self.linked = set()          # meter_ids whose DLMS link a worker still holds
        self.offline_at = {}         # deviceId -> time.monotonic() of its last device_offline event
        self.pending_links = {}      # deviceId -> (online, event time, monotonic): DB write to come
        self.modem_known = {}        # deviceId -> modem identity last written / confirmed
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.host = socket.gethostname()
        self.leases = {}             # token -> {"meter_id", "t0" (monotonic)}: leases this process holds
        self.lost = set()            # tokens the keeper could not renew

    def connect_db(self):
        return psycopg.connect(self.cfg.db, autocommit=True, row_factory=dict_row)

    # ------------------------------------------------------------ time helpers
    @staticmethod
    def earlier_clock(prev):
        """The offset to use when this session's clock read fails: the last check, if it is
        at most a day old."""
        if prev is not None and prev["ts"] > datetime.now(timezone.utc) - timedelta(hours=24):
            return {"drift": prev["drift_s"], "src": "earlier", "jump_after": None}
        return {"drift": None, "src": "none", "jump_after": None}

    def meter_time(self, value):
        """GXDateTime / datetime from the meter -> aware datetime in the meter's zone.
        Meter clocks are local time; the deviation the meter sends is not trusted."""
        dt = value.value if isinstance(value, GXDateTime) else value
        if not isinstance(dt, datetime):
            return None
        return dt.replace(tzinfo=None).replace(tzinfo=self.tz)

    def cell_time(self, value):
        """A time cell of a profile (clock, billing date register, maximum demand time):
        aware datetime in the meter's zone, None when unset (zeros) or not a time."""
        if isinstance(value, (bytes, bytearray)):
            dt = octet_time(value)
        else:
            try:
                dt = value.value if isinstance(value, GXDateTime) else value
            except Exception:
                return None
        if not isinstance(dt, datetime) or dt.year < 2000:
            return None
        return dt.replace(tzinfo=None).replace(tzinfo=self.tz)

    def parse_param_time(self, text):
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=self.tz)

    def local_naive(self, dt):
        return dt.astimezone(self.tz).replace(tzinfo=None)

    # ------------------------------------------------------------ broker state
    def status_request(self, path, timeout=10):
        u = urlparse(self.cfg.broker_status)
        c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        c.request("GET", path)
        return c, c.getresponse()

    def fetch_devices(self):
        c, r = self.status_request("/devices")
        try:
            data = json.loads(r.read())
        finally:
            c.close()
        with self.lock:
            self.online = {d["deviceId"] for d in data if d.get("online")}
            self.modems = {d["deviceId"]: d["modem"] for d in data if d.get("online") and d.get("modem")}
        return set(self.online)

    def follow_broker(self):
        """Keep self.online current from /events; reconnect when the stream drops."""
        conn = None
        while not self.stop.is_set():
            c = None
            try:
                if conn is None or conn.closed:
                    conn = self.connect_db()
                online = self.fetch_devices()
                log.info("broker: %d devices online", len(online))
                with self.lock:
                    self.pending_links.clear()      # the full list below is newer
                self.sync_online(conn, online)
                with self.lock:
                    modems = dict(self.modems)
                for dev in online:          # anything may have come online while we were away
                    self.board_modem(conn, dev, modems.get(dev))
                    self.bump(conn, dev)
                c, r = self.status_request("/events", timeout=None)
                while not self.stop.is_set():
                    line = r.readline()
                    if not line:
                        raise ConnectionError("event stream closed")
                    ev = json.loads(line)
                    dev = ev.get("deviceId")
                    if ev.get("type") == "device_online" and dev:
                        with self.lock:
                            self.online.add(dev)
                        self.queue_link(dev, True)
                        self.board_boot(conn, dev, ev.get("boot"))
                        self.board_modem(conn, dev, ev.get("modem"))
                        if self.back_from_outage(dev):
                            self.bump(conn, dev)
                    elif ev.get("type") == "device_offline" and dev:
                        with self.lock:
                            self.online.discard(dev)
                            self.offline_at[dev] = time.monotonic()
                        self.queue_link(dev, False)
            except Exception as e:
                if self.stop.is_set():
                    break
                log.warning("broker status unavailable (%s), retry in 5 s", e)
                with self.lock:
                    self.online.clear()     # unknown: claim nothing rather than hammer offline meters
                if conn is not None and conn.broken:
                    conn = None
                if conn is not None:
                    try:
                        conn.execute("UPDATE meters SET online = NULL WHERE online IS NOT NULL")
                    except psycopg.Error:
                        conn = None
                self.stop.wait(5)
            finally:
                if c is not None:
                    c.close()

    def back_from_outage(self, device_id, now=None):
        """A device_online event that ends an outage: the board was offline at least
        --bump-after-offline minutes, or this service did not see it go (just started).
        Boards also relink every few minutes when idle: those events move no jobs, so
        backoffs and busy retries keep their times."""
        with self.lock:
            went = self.offline_at.pop(device_id, None)
        if went is None:
            return True
        now = time.monotonic() if now is None else now
        return now - went >= getattr(self.cfg, "bump_after_offline", 10) * 60

    def bump(self, conn, device_id):
        """Device back online: its waiting jobs run now. Their priority stays: the claim
        orders by it, so on-demand reads still go before scheduled ones."""
        n = conn.execute("""UPDATE jobs SET due_at = now()
                            WHERE status = 'queued' AND due_at > now()
                              AND meter_id IN (SELECT meter_id FROM meters WHERE device_id = %s)""",
                         (device_id,)).rowcount
        if n:
            log.info("device %s online: %d job(s) moved up", device_id, n)
            self.wake.set()

    # ------------------------------------------------------------ status / events
    def event(self, conn, meter_id, kind, severity="info", message="", job_id=None, data=None):
        conn.execute("""INSERT INTO meter_events (meter_id, kind, severity, message, job_id, data)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (meter_id, kind, severity, (message or "")[:1000], job_id,
                      Jsonb(data) if data is not None else None))

    def link_changes(self, conn, rows):
        """Online / offline events for the rows whose flag changed (only with --link-events)."""
        if not self.cfg.link_events:
            return
        for r in rows:
            if r["changed"]:
                self.event(conn, r["meter_id"], "online" if r["now_on"] else "offline")

    def sync_online(self, conn, online):
        """Broker (re)connected: every board's online flag from the full device list."""
        rows = conn.execute(
            """WITH s AS (SELECT meter_id, online AS was, device_id = ANY(%(on)s) AS now_on
                          FROM meters WHERE device_id IS NOT NULL)
               UPDATE meters m SET online = s.now_on,
                                   last_seen_at = CASE WHEN s.now_on THEN now() ELSE m.last_seen_at END
               FROM s WHERE m.meter_id = s.meter_id AND (s.was IS DISTINCT FROM s.now_on OR s.now_on)
               RETURNING m.meter_id, s.now_on, s.was IS DISTINCT FROM s.now_on AS changed""",
            {"on": list(online)}).fetchall()
        self.link_changes(conn, rows)

    def set_online(self, conn, device_id, on):
        """One board came online / went offline, written now (see queue_link)."""
        self.write_links(conn, [(device_id, on, datetime.now(timezone.utc))])

    def write_links(self, conn, changes):
        """Boards' online / offline changes [(deviceId, online, event time)] in one
        statement. last_seen_at is refreshed at most once a minute while online; going
        offline sets it to the event time (seen until then): --offline-warn counts from there."""
        if not changes:
            return
        rows = conn.execute(
            """WITH v AS (SELECT * FROM unnest(%(d)s::text[], %(on)s::boolean[], %(ts)s::timestamptz[])
                          AS v(device_id, now_on, ts)),
                    s AS (SELECT m.meter_id, m.online AS was, v.now_on, v.ts FROM meters m JOIN v USING (device_id))
               UPDATE meters m SET online = s.now_on,
                                   last_seen_at = CASE WHEN s.now_on OR s.was THEN s.ts ELSE m.last_seen_at END
               FROM s WHERE m.meter_id = s.meter_id
                 AND (s.was IS DISTINCT FROM s.now_on
                      OR (s.now_on AND (m.last_seen_at IS NULL OR m.last_seen_at < s.ts - interval '1 minute')))
               RETURNING m.meter_id, s.now_on, s.was IS DISTINCT FROM s.now_on AS changed""",
            {"d": [c[0] for c in changes], "on": [c[1] for c in changes], "ts": [c[2] for c in changes]}).fetchall()
        self.link_changes(conn, rows)

    def queue_link(self, device_id, on):
        """A device_online / device_offline event for the database (flush_links); the
        newest event of a board wins, so an offline followed by an online is a relink."""
        with self.lock:
            self.pending_links[device_id] = (on, datetime.now(timezone.utc), time.monotonic())

    def flush_links(self, conn, now=None):
        """Write the queued link changes: online ones now, offline ones once they have
        lasted --link-debounce s (a relink within that never reaches the database).
        Returns the number written."""
        now = time.monotonic() if now is None else now
        debounce = getattr(self.cfg, "link_debounce", 0)
        with self.lock:
            due = {d: v for d, v in self.pending_links.items() if v[0] or now - v[2] >= debounce}
            for d in due:
                del self.pending_links[d]
        self.write_links(conn, [(d, v[0], v[1]) for d, v in due.items()])
        return len(due)

    def link_writer(self):
        conn = None
        while not self.stop.wait(self.cfg.link_flush):
            try:
                if conn is None or conn.closed:
                    conn = self.connect_db()
                self.flush_links(conn)
            except psycopg.Error as e:
                log.error("link writer: database error: %s", e)
                conn = None

    # resets of the board's ESP32 that mean something went wrong (not power-on / reset button)
    RESTART_ALARM = {"task_watchdog": "the watchdog restarted it (it had stopped)",
                     "int_watchdog": "the interrupt watchdog restarted it", "watchdog": "a watchdog restarted it",
                     "panic": "it crashed and restarted", "cpu_lockup": "it locked up and restarted",
                     "brownout": "its supply dropped (brown-out)", "power_glitch": "its supply glitched"}

    def board_boot(self, conn, device_id, boot):
        """A board's boot report (firmware with a watchdog). On its first login after a
        watchdog / crash / brown-out restart: a bridge_restart warning on its meters."""
        if not isinstance(boot, dict) or boot.get("login") != 1:
            return
        reason = str(boot.get("reason") or "unknown")
        if reason not in self.RESTART_ALARM:
            log.info("board %s started (%s)", device_id, reason)
            return
        log.warning("board %s restarted: %s", device_id, reason)
        for r in conn.execute("SELECT meter_id FROM meters WHERE device_id = %s", (device_id,)).fetchall():
            self.event(conn, r["meter_id"], "bridge_restart", "warning",
                       f"board {device_id}: {self.RESTART_ALARM[reason]}", data={"device_id": device_id, **boot})

    # modem identity fields: device column, how a value must look, event kind, severity, text
    MODEM_FIELDS = (("imei", re.compile(r"^[0-9]{15}$"), "modem_changed", "warning", "modem IMEI"),
                    ("iccid", re.compile(r"^[0-9A-Fa-f]{10,22}$"), "sim_changed", "warning", "SIM ICCID"),
                    ("ip_addr", re.compile(r"^[0-9a-fA-F:.]{2,45}$"), "ip_changed", "info", "IP address"))

    def board_modem(self, conn, device_id, modem):
        """A board's modem identity from its login (broker "modem": imei, ip, iccid): kept on
        the device row. A value that differs from the one on record is an event on the
        board's meter: a new IP is info, a new IMEI (modem / board swapped) or ICCID (SIM
        swapped) a warning. The first value seen is only recorded."""
        if not isinstance(modem, dict):
            return
        new = {"imei": modem.get("imei"), "iccid": modem.get("iccid"), "ip_addr": modem.get("ip")}
        new = {k: v for k, v in new.items() if isinstance(v, str)}
        new = {col: new[col] for col, rx, *_ in self.MODEM_FIELDS if col in new and rx.match(new[col])}
        if not new:
            return
        with self.lock:
            if self.modem_known.get(device_id) == new:
                return                  # an idle relink: same modem, nothing to write
        old = conn.execute("SELECT imei, iccid, ip_addr FROM devices WHERE device_id = %s",
                           (device_id,)).fetchone()
        if old is None:
            return
        meters = [r["meter_id"] for r in
                  conn.execute("SELECT meter_id FROM meters WHERE device_id = %s", (device_id,)).fetchall()]
        for col, _, kind, severity, label in self.MODEM_FIELDS:
            was, now = old[col], new.get(col)
            if now is None or was is None or now == was:
                continue
            log.log(logging.WARNING if severity == "warning" else logging.INFO,
                    "board %s: %s changed %s -> %s", device_id, label, was, now)
            for meter_id in meters:
                self.event(conn, meter_id, kind, severity, f"board {device_id}: {label} changed {was} -> {now}",
                           data={"device_id": device_id, "field": col, "old": was, "new": now})
        if "imei" in new and new["imei"] != device_id:
            log.info("board %s: device ID is not its IMEI %s", device_id, new["imei"])
        sets = ", ".join(f"{col} = %({col})s" for col in new)
        conn.execute(f"UPDATE devices SET {sets}, modem_seen_at = now() WHERE device_id = %(d)s",
                     {**new, "d": device_id})
        with self.lock:
            self.modem_known[device_id] = new

    def check_offline(self, conn):
        """A board_offline warning for each meter whose board has been offline longer than
        --offline-warn minutes, once per outage (none since it was last seen)."""
        if self.cfg.offline_warn <= 0:
            return
        for r in conn.execute(
                """SELECT m.meter_id, m.device_id, m.last_seen_at,
                          round(extract(epoch FROM now() - m.last_seen_at) / 60) AS mins
                   FROM meters m
                   WHERE m.enabled AND m.device_id IS NOT NULL AND m.online = false
                     AND m.last_seen_at < now() - %s * interval '1 minute'
                     AND NOT EXISTS (SELECT 1 FROM meter_events e WHERE e.meter_id = m.meter_id
                                     AND e.kind = 'board_offline' AND e.ts >= m.last_seen_at)""",
                (self.cfg.offline_warn,)).fetchall():
            self.event(conn, r["meter_id"], "board_offline", "warning",
                       f"board {r['device_id']} offline for {int(r['mins'])} min",
                       data={"device_id": r["device_id"], "last_seen_at": r["last_seen_at"].isoformat()})

    def read_done(self, conn, m, partial):
        """A job of this visit finished: the meter answered."""
        conn.execute("""UPDATE meters SET read_status = %s, last_read_at = now(), last_seen_at = now(), online = true
                        WHERE meter_id = %s""", ("partial" if partial else "ok", m["meter_id"]))

    def read_failed(self, conn, m, kind, severity, error, job_id=None):
        """The visit failed: status snapshot + event."""
        conn.execute("""UPDATE meters SET read_status = 'error', last_error_at = now(), last_error = %s
                        WHERE meter_id = %s""", (error[:1000], m["meter_id"]))
        self.event(conn, m["meter_id"], kind, severity, error, job_id)

    # ------------------------------------------------------------ scheduler
    def schedule(self, conn):
        batch = uuid.uuid4()        # one scheduler pass
        created = {}
        # One transaction: the pass's jobs become claimable together, so a meter's jobs
        # due now are in one visit. Slot schedules first: an interval schedule's job can
        # join a visit the meter has anyway (see run_schedule).
        with conn.transaction():
            for s in conn.execute("""SELECT schedule_id, name, kind, every, at, spread, group_id, meter_id,
                                            params, priority FROM schedules WHERE enabled
                                     ORDER BY at IS NULL, priority DESC, schedule_id""").fetchall():
                n = self.run_schedule(conn, s, batch)
                if n:
                    conn.execute("UPDATE schedules SET last_run_at = now(), last_jobs = %s WHERE schedule_id = %s",
                                 (n, s["schedule_id"]))
                    created[s["name"]] = n
        requeued = self.requeue_orphans(conn)
        for j in requeued:
            self.event(conn, j["meter_id"], "job_requeued", "warning",
                       f"{j['kind']} job requeued: its visit lost the lease", j["job_id"])
        stale = len(requeued)
        if created or stale:
            log.info("scheduler: %s, %d stale requeued",
                     ", ".join(f"+{n} {name}" for name, n in created.items()) or "no new jobs", stale)
            self.wake.set()
        return created, stale

    def run_schedule(self, conn, s, batch):
        """Jobs for one schedule row, in one statement. A meter gets one when it is a
        target, enabled with an enabled board, its model has enabled objects for the
        kind (clock: always), it has no open job of the kind, and it is due:
          at NULL : its last job of the kind finished more than `every` ago, or more than
                    --join-after * `every` ago while the meter has another job due now or
                    running (the job joins that visit and saves a session)
          at set  : its current slot (at + k*every, meter time zone, + per-meter
                    offset in `spread`) has passed and no job of the kind was created since."""
        if s["at"] is None:
            due_from = """, LATERAL (SELECT coalesce(max(j.finished_at), '-infinity') AS last FROM jobs j
                                     WHERE j.meter_id = m.meter_id AND j.kind = %(kind)s
                                       AND j.finished_at IS NOT NULL) l"""
            due = """(l.last < now() - %(every)s
                      OR (l.last < now() - %(every)s * %(join)s
                          AND EXISTS (SELECT 1 FROM jobs j WHERE j.meter_id = m.meter_id AND j.kind <> %(kind)s
                                      AND (j.status = 'running'
                                           OR (j.status = 'queued' AND j.due_at <= now())))))"""
        else:
            due_from = """, LATERAL (SELECT (date_bin(%(every)s, now() AT TIME ZONE %(tz)s,
                                                     timestamp '2000-01-01' + %(at)s::time)
                                            + make_interval(secs => (m.meter_id * 7919) %% %(spread)s))
                                           AT TIME ZONE %(tz)s AS slot) s"""
            due = """now() >= s.slot AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.meter_id = m.meter_id
                                                     AND j.kind = %(kind)s AND j.created_at >= s.slot)"""
        return conn.execute(
            f"""INSERT INTO jobs (meter_id, kind, params, priority, source, batch_id, requested_by, schedule_id)
                SELECT m.meter_id, %(kind)s, %(params)s, %(priority)s, 'schedule', %(batch)s, 'scheduler', %(sid)s
                FROM meters m JOIN devices d USING (device_id){due_from}
                WHERE m.enabled AND d.enabled
                  AND (%(group)s::bigint IS NULL OR m.meter_id IN
                       (SELECT meter_id FROM meter_group_members WHERE group_id = %(group)s))
                  AND (%(meter)s::bigint IS NULL OR m.meter_id = %(meter)s)
                  AND (%(kind)s = 'clock'
                       OR (%(kind)s = 'instant' AND EXISTS (SELECT 1 FROM meter_models mm WHERE mm.model = m.model
                                                            AND mm.instant_profile IS NOT NULL))
                       OR EXISTS (SELECT 1 FROM model_objects o WHERE o.model = m.model
                                  AND o.read_group = %(kind)s AND o.enabled))
                  AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.meter_id = m.meter_id AND j.kind = %(kind)s
                                  AND j.status IN ('queued', 'running'))
                  AND {due}
                ON CONFLICT DO NOTHING""",
            {"kind": s["kind"], "every": s["every"], "at": s["at"], "tz": self.cfg.meter_tz,
             "join": min(1.0, max(0.0, getattr(self.cfg, "join_after", 1.0))),
             "spread": max(1, int(s["spread"].total_seconds())), "params": Jsonb(s["params"] or {}),
             "priority": s["priority"], "batch": batch, "sid": s["schedule_id"],
             "group": s["group_id"], "meter": s["meter_id"]}).rowcount

    @staticmethod
    def requeue_orphans(conn, meter_id=None, error="requeued: its visit lost the lease"):
        """'running' jobs without a live lease (expired, released, taken over, or from
        before leases) back to the queue, due now; attempts are not counted."""
        return conn.execute(
            """UPDATE jobs j SET status = 'queued', locked_by = NULL, lease_token = NULL, due_at = now(),
                                 error = %s
               WHERE j.status = 'running' AND (%s::bigint IS NULL OR j.meter_id = %s)
                 AND NOT EXISTS (SELECT 1 FROM meter_leases l WHERE l.meter_id = j.meter_id
                                 AND l.token = j.lease_token AND l.expires_at > now())
               RETURNING j.job_id, j.meter_id, j.kind""", (error, meter_id, meter_id)).fetchall()

    def free_dead_leases(self, conn):
        """At start: leases of earlier processes on this host that no longer run are
        released and their jobs requeued now, without waiting for the lease to expire.
        Other live processes on this host keep theirs."""
        dead = []
        for r in conn.execute("""SELECT meter_id, owner FROM meter_leases
                                 WHERE expires_at > now() AND owner LIKE %s""", (self.host + ":%",)).fetchall():
            parts = r["owner"].split(":")
            pid = int(parts[-2]) if len(parts) >= 3 and parts[-2].isdigit() else -1
            if pid != os.getpid() and not pid_alive(pid):
                dead.append(r["meter_id"])
        if not dead:
            return
        with conn.transaction():
            conn.execute("""UPDATE meter_leases SET owner = NULL, expires_at = now()
                            WHERE meter_id = ANY(%s) AND expires_at > now()""", (dead,))
            n = len(self.requeue_orphans(conn, None, "requeued: service restarted"))
        log.info("freed %d lease(s) of stopped processes on %s, %d job(s) requeued", len(dead), self.host, n)

    # ------------------------------------------------------------ leases
    def fence(self, conn, m):
        """Inside a transaction that changes the visit's jobs: the lease must still be ours
        and live, else LeaseLost (the transaction rolls back). Renews it too, unless the
        visit is older than --max-visit. The row lock holds off a takeover until commit."""
        lease = m["_lease"]
        if lease["token"] in self.lost:
            raise LeaseLost(f"lease of meter {m['serial']} not renewed")
        extend = time.monotonic() - lease["t0"] < self.cfg.max_visit * 60
        row = conn.execute(
            """UPDATE meter_leases SET expires_at = CASE WHEN %s THEN greatest(expires_at,
                                                         now() + %s * interval '1 second') ELSE expires_at END
               WHERE meter_id = %s AND token = %s AND expires_at > now() RETURNING epoch""",
            (extend, self.cfg.lease_ttl, m["meter_id"], lease["token"])).fetchone()
        if not row:
            raise LeaseLost(f"lease of meter {m['serial']} expired or taken over")

    def release_lease(self, conn, m):
        """End of the visit: the lease row stays (its epoch keeps counting), owner cleared."""
        lease = m.get("_lease")
        if lease:
            conn.execute("""UPDATE meter_leases SET owner = NULL, expires_at = least(expires_at, now())
                            WHERE meter_id = %s AND token = %s""", (m["meter_id"], lease["token"]))

    def renew_leases(self, conn):
        """Keeper: one UPDATE renews this process's leases of visits younger than
        --max-visit; a lease it cannot renew (expired, taken over) or a visit past
        --max-visit is marked lost, and its worker stops at its next step."""
        now = time.monotonic()
        with self.lock:
            held = dict(self.leases)
        young = [t for t, v in held.items() if now - v["t0"] < self.cfg.max_visit * 60]
        kept = set()
        if young:
            kept = {r["token"] for r in conn.execute(
                """UPDATE meter_leases SET expires_at = greatest(expires_at, now() + %s * interval '1 second')
                   WHERE token = ANY(%s) AND expires_at > now() RETURNING token""",
                (self.cfg.lease_ttl, young)).fetchall()}
        with self.lock:
            for t in set(held) - kept:
                if t in self.leases and t not in self.lost:
                    log.warning("meter_id %s: lease %s", held[t]["meter_id"],
                                "lost" if t in young else "not renewed: visit longer than --max-visit")
                    self.lost.add(t)

    def keeper(self):
        conn = None
        while not self.stop.wait(self.cfg.lease_renew):
            try:
                if conn is None or conn.closed:
                    conn = self.connect_db()
                self.renew_leases(conn)
            except psycopg.Error as e:
                log.error("lease keeper: database error: %s", e)
                conn = None

    # ------------------------------------------------------------ queue
    CLAIM_SQL = """
        SELECT j.meter_id, m.device_id FROM jobs j
          JOIN meters m ON m.meter_id = j.meter_id
          JOIN devices d ON d.device_id = m.device_id
         WHERE j.status = 'queued' AND j.due_at <= now()
           AND m.enabled AND d.enabled
           AND (m.online OR m.device_id = ANY(%(pend_on)s))     -- online, or online not yet written
           AND NOT m.device_id = ANY(%(skip)s)                  -- offline, not yet written
           AND NOT m.meter_id = ANY(%(linked)s)                 -- a worker is still closing its link
           AND NOT EXISTS (SELECT 1 FROM meter_leases l WHERE l.meter_id = m.meter_id
                           AND l.expires_at > now())
         ORDER BY j.priority DESC, j.due_at
         LIMIT 1 FOR UPDATE OF m SKIP LOCKED"""

    def claim(self, conn, worker_id):
        """Lock one online meter with due jobs and mark all of them running.
        Returns a visit dict, None when nothing is claimable, or 'retry' on a lost race.
        The candidate comes from the jobs side (index jobs_ready: priority, due time) and
        meters.online; the arrays sent are only the few boards whose online change is not
        written yet (flush_links). A pick whose board this process sees offline is skipped."""
        with self.lock:
            online = set(self.online)
            linked = list(self.linked)
            pend_on = [d for d, v in self.pending_links.items() if v[0]]
            skip = [d for d, v in self.pending_links.items() if not v[0]]
        if not online:
            return None
        with conn.transaction():
            for _ in range(CLAIM_TRIES):
                row = conn.execute(self.CLAIM_SQL, {"pend_on": pend_on, "skip": skip,
                                                    "linked": linked}).fetchone()
                if not row:
                    return None
                if row["device_id"] in online:
                    break
                skip.append(row["device_id"])          # offline here, not in the database yet
            else:
                return None
            mid = row["meter_id"]
            # New statement, new snapshot: a lease committed since the query above shows here.
            old = conn.execute("""SELECT owner, epoch, expires_at > now() AS live FROM meter_leases
                                  WHERE meter_id = %s FOR UPDATE""", (mid,)).fetchone()
            if old and old["live"]:
                return "retry"
            token = uuid.uuid4()
            epoch = conn.execute(
                """INSERT INTO meter_leases (meter_id, owner, token, epoch, acquired_at, expires_at)
                   VALUES (%(m)s, %(o)s, %(t)s, 1, now(), now() + %(ttl)s * interval '1 second')
                   ON CONFLICT (meter_id) DO UPDATE SET owner = EXCLUDED.owner, token = EXCLUDED.token,
                     epoch = meter_leases.epoch + 1, acquired_at = now(), expires_at = EXCLUDED.expires_at
                   RETURNING epoch""", {"m": mid, "o": worker_id, "t": token, "ttl": self.cfg.lease_ttl}
            ).fetchone()["epoch"]
            orphans = self.requeue_orphans(conn, mid)
            if old and old["owner"]:
                self.event(conn, mid, "lease_expired", "warning",
                           f"lease of {old['owner']} expired, taken over"
                           + (f"; {len(orphans)} running job(s) run again" if orphans else ""),
                           data={"owner": old["owner"], "epoch": old["epoch"],
                                 "jobs": [j["job_id"] for j in orphans]})
            jobs = conn.execute(
                """UPDATE jobs SET status = 'running', locked_by = %s, lease_token = %s, started_at = now(),
                                   error = NULL
                   WHERE meter_id = %s AND status = 'queued' AND due_at <= now()
                   RETURNING job_id, kind, params, attempts, max_attempts, priority""",
                (worker_id, token, mid)).fetchall()
            meter = conn.execute(
                """SELECT m.meter_id, m.serial, m.model, m.device_id, m.client_sap, m.server_addr, m.auth,
                          m.password, m.trace_until, mm.instant_profile, mm.scaler_profile
                   FROM meters m JOIN meter_models mm USING (model) WHERE m.meter_id = %s""", (mid,)).fetchone()
            objects = conn.execute(
                """SELECT obis, class_id, name, read_group FROM model_objects
                   WHERE model = %s AND enabled ORDER BY sort""", (meter["model"],)).fetchall()
        jobs.sort(key=lambda j: JOB_ORDER.get(j["kind"], 9))
        meter["_lease"] = {"token": token, "epoch": epoch, "t0": time.monotonic()}
        with self.lock:
            self.linked.add(mid)         # until the link is closed, see worker()
            self.leases[token] = {"meter_id": mid, "t0": meter["_lease"]["t0"]}
        return {"meter": meter, "jobs": jobs, "objects": objects, "worker": worker_id}

    def late_jobs(self, conn, m, visit, jobs):
        """Jobs of this meter that fell due during the visit (a read asked for meanwhile, a
        scheduled job that joined it): claimed into the visit and run on the open session
        instead of a new one after it. Adds them to jobs; True when there were any."""
        with conn.transaction():
            self.fence(conn, m)
            more = conn.execute(
                """UPDATE jobs SET status = 'running', locked_by = %s, lease_token = %s, started_at = now(),
                                   error = NULL
                   WHERE meter_id = %s AND status = 'queued' AND due_at <= now()
                   RETURNING job_id, kind, params, attempts, max_attempts, priority""",
                (visit.get("worker") or self.host, m["_lease"]["token"], m["meter_id"])).fetchall()
        if more:
            log.info("meter %s: %s due during the visit, reading on this session",
                     m["serial"], ", ".join(j["kind"] for j in more))
            jobs.extend(sorted(more, key=lambda j: JOB_ORDER.get(j["kind"], 9)))
        return bool(more)

    # Job changes of a visit: only while it is 'running' under this visit's lease (a job
    # cancelled meanwhile or taken over by another visit stays as it is); callers fence first.
    def finish(self, conn, m, job, status, result=None, error=None):
        conn.execute("""UPDATE jobs SET status = %s, finished_at = now(), locked_by = NULL, lease_token = NULL,
                                        result = %s, error = %s
                        WHERE job_id = %s AND status = 'running' AND lease_token = %s""",
                     (status, Jsonb(result) if result is not None else None, error, job["job_id"],
                      m["_lease"]["token"]))

    def link_failed(self, conn, m, jobs, error):
        """Offline / link error: back off (counted); failed after max_attempts."""
        if not jobs:
            return
        with conn.transaction():
            self.fence(conn, m)
            self.read_failed(conn, m, "link_error", "warning", error,
                             jobs[0]["job_id"] if len(jobs) == 1 else None)
            failed = conn.execute(
                """UPDATE jobs SET attempts = attempts + 1, locked_by = NULL, lease_token = NULL, error = %s,
                     status = CASE WHEN attempts + 1 >= max_attempts THEN 'failed' ELSE 'queued' END,
                     finished_at = CASE WHEN attempts + 1 >= max_attempts THEN now() END,
                     due_at = now() + least(make_interval(secs => %s * power(2, attempts)),
                                            interval '60 minutes')
                   WHERE job_id = ANY(%s) AND status = 'running' AND lease_token = %s
                   RETURNING job_id, kind, attempts, status""",
                (error, self.cfg.retry_base, [j["job_id"] for j in jobs], m["_lease"]["token"])).fetchall()
            for j in failed:
                if j["status"] == "failed":
                    self.event(conn, m["meter_id"], "job_failed", "error",
                               f"{j['kind']} job failed after {j['attempts']} attempts: {error}", j["job_id"])

    def requeue_busy(self, conn, m, jobs, error):
        with conn.transaction():
            self.fence(conn, m)
            conn.execute("""UPDATE jobs SET status = 'queued', locked_by = NULL, lease_token = NULL, error = %s,
                                            due_at = now() + %s * interval '1 minute'
                            WHERE job_id = ANY(%s) AND status = 'running' AND lease_token = %s""",
                         (error, self.cfg.busy_retry, [j["job_id"] for j in jobs], m["_lease"]["token"]))

    def fail_all(self, conn, m, jobs, error):
        with conn.transaction():
            self.fence(conn, m)
            conn.execute("""UPDATE jobs SET status = 'failed', attempts = attempts + 1, finished_at = now(),
                                            locked_by = NULL, lease_token = NULL, error = %s
                            WHERE job_id = ANY(%s) AND status = 'running' AND lease_token = %s""",
                         (error, [j["job_id"] for j in jobs], m["_lease"]["token"]))

    # ------------------------------------------------------------ one visit
    def run_visit(self, conn, visit):
        """One visit; with the meter's trace on, its frames are stored whatever the outcome."""
        m = visit["meter"]
        rec = None
        if m.get("trace_until") and m["trace_until"] > datetime.now(timezone.utc):
            secret = m["password"].encode() if m["auth"] != "none" and m["password"] else b""
            rec = TraceRecorder(secret, self.cfg.trace_max_frames)
        try:
            self.visit(conn, visit, rec)
        finally:
            self.save_layout(conn, m)
            if rec is not None:
                self.save_trace(conn, m, rec)

    def save_trace(self, conn, m, rec):
        visit_id = uuid.uuid4()
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany("""INSERT INTO meter_traces (ts, meter_id, visit_id, job_id, seq, dir, frame)
                               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                            [(ts, m["meter_id"], visit_id, job_id, i, d, f)
                             for i, (ts, job_id, d, f) in enumerate(rec.frames)])
            if rec.dropped:
                self.event(conn, m["meter_id"], "trace_truncated", "info",
                           f"trace kept the first {len(rec.frames)} frames, {rec.dropped} more not stored",
                           data={"visit_id": str(visit_id)})
        log.info("meter %s: trace of %d frame(s) stored, visit %s", m["serial"], len(rec.frames), visit_id)

    def visit(self, conn, visit, rec):
        m, jobs, objects = visit["meter"], list(visit["jobs"]), visit["objects"]
        tag = f"meter {m['serial']} ({m['device_id']})"
        args = SimpleNamespace(host=self.router[0], port=self.router[1], device=m["device_id"],
                               client=m["client_sap"], server=m["server_addr"], auth=m["auth"],
                               password=m["password"], timeout=self.cfg.frame_timeout,
                               first_timeout=self.cfg.first_frame_timeout,
                               epoch=m["_lease"]["epoch"],      # the broker lets a newer lease take over
                               trace=False, verbose=False)
        w = ObisReader(args)
        w.trace_sink = rec
        w.reconnects, w.job_id = 0, None
        w.reopen = lambda err: self.reopen(conn, m, w, err)
        t0 = time.monotonic()
        try:
            self.login(conn, m, w)
        except DeviceUnavailable as e:
            w.close()
            if e.reason == "busy":
                log.info("%s busy, retry in %s min", tag, self.cfg.busy_retry)
                self.requeue_busy(conn, m, jobs, str(e))
                self.event(conn, m["meter_id"], "busy", "info", str(e))
            else:
                log.info("%s: %s", tag, e)
                self.link_failed(conn, m, jobs, str(e))
            return
        except LinkError as e:
            w.close()
            log.warning("%s link error: %s", tag, e)
            self.link_failed(conn, m, jobs, str(e))
            return
        except Exception as e:      # association rejected: wrong password, addresses ...
            w.close()
            log.warning("%s association failed: %s: %s", tag, type(e).__name__, e)
            error = f"association: {type(e).__name__}: {e}"
            self.fail_all(conn, m, jobs, error)
            self.read_failed(conn, m, "association_failed", "error", error)
            return

        summary = []
        partial = False
        lost = False
        try:
            drift = self.retrying(w, lambda: self.clock_check(conn, w, m, objects))
            rounds = 0
            while True:
                if not jobs:        # jobs that fell due meanwhile run on this session
                    if rounds >= LATE_ROUNDS or not self.late_jobs(conn, m, visit, jobs):
                        break
                    rounds += 1
                job = jobs[0]
                if m["_lease"]["token"] in self.lost:
                    raise LeaseLost(f"lease of meter {m['serial']} not renewed")
                if rec is not None:
                    rec.job_id = job["job_id"]
                w.job_id = job["job_id"]
                n0 = w.reconnects
                t = time.monotonic()
                if job["kind"] == "instant":
                    result = self.read_instant_any(conn, w, m, objects)
                    if self.event_check_due(conn, m, job):
                        result.update(self.read_event_times(conn, w, m, objects))
                elif job["kind"] == "profile":
                    result = self.read_profile(w, m, objects, job["params"] or {})
                elif job["kind"] == "clock":
                    result = {}
                elif job["kind"] == "events":
                    result = self.read_events(w, m, objects, job["params"] or {})
                elif job["kind"] == "nameplate":
                    result = self.read_nameplate(w, m, objects)
                elif job["kind"] == "tariff":
                    result = self.read_tariff(w, m, objects)
                elif job["kind"] == "objects":
                    result = self.retrying(w, lambda: self.read_objects(w))
                else:
                    result = {"errors": {"job": f"kind {job['kind']} not supported by this service"}}
                result["drift_s"] = drift
                result["seconds"] = round(time.monotonic() - t, 1)
                if w.reconnects > n0:
                    result["reconnects"] = w.reconnects - n0
                errors = result.get("errors")
                partial = partial or bool(errors)
                with conn.transaction():
                    self.fence(conn, m)
                    self.store(conn, m, job, result)
                    self.finish(conn, m, job, "done", {k: v for k, v in result.items() if not k.startswith("_")},
                                f"{len(errors)} object(s) failed" if errors else None)
                    self.read_done(conn, m, partial)
                    if errors:
                        self.event(conn, m["meter_id"], "read_partial", "warning",
                                   f"{job['kind']}: {len(errors)} object(s) failed", job["job_id"], errors)
                summary.append(self.describe(job["kind"], result))
                jobs.pop(0)
                if result.get("_event_changed"):
                    more = self.event_check_job(conn, m, visit.get("worker") or self.host, jobs,
                                                result["_event_changed"])
                    if more:
                        jobs.append(more)
                        jobs.sort(key=lambda j: JOB_ORDER.get(j["kind"], 9))
        except LeaseLost:
            lost = True
            raise
        except LinkError as e:
            log.warning("%s link lost after %.1f s: %s", tag, time.monotonic() - t0, e)
            self.link_failed(conn, m, jobs, str(e))
        except psycopg.Error:
            raise
        except Exception as e:
            log.exception("%s: unexpected error", tag)
            self.link_failed(conn, m, jobs, f"{type(e).__name__}: {e}")
        finally:
            if w.sock and not lost:
                w.release()         # a fenced worker only drops the link: the meter is someone else's
            w.close()
        if summary:
            log.info("%s: %s, %.1f s", tag, ", ".join(summary), time.monotonic() - t0)

    def login(self, conn, m, w):
        """Connect through the broker and open the association. A lost session or a frame
        timeout (a stalled link, not a refusal) gets one more try on a new session."""
        for attempt in (0, 1):
            try:
                w.connect()
                w.open_association()
                return
            except DeviceUnavailable:
                raise
            except LinkError as e:
                w.close()
                if attempt:
                    raise
                log.info("meter %s: login failed (%s), trying again", m["serial"], e)
                self.event(conn, m["meter_id"], "reconnect", "info", f"login failed ({e}); tried again")

    def reopen(self, conn, m, w, err):
        """The session was lost during the reads: log in again on a new broker session (no
        DISC first: the meter has dropped it already). Raises LinkError once --reconnects
        are used up or when logging in fails."""
        while True:
            if w.reconnects >= self.cfg.reconnects:
                raise LinkError(f"{err} (after {w.reconnects} reconnect(s))")
            w.reconnects += 1
            log.info("meter %s: session lost (%s), logging in again (%d of %d)",
                     m["serial"], err, w.reconnects, self.cfg.reconnects)
            self.event(conn, m["meter_id"], "reconnect", "info",
                       f"session lost ({err}); logged in again ({w.reconnects} of {self.cfg.reconnects})", w.job_id)
            w.close()
            try:
                w.connect()
                w.open_association()
                return
            except DeviceUnavailable:
                raise
            except LinkError as e:
                err = e
            except GXDLMSException as e:
                raise LinkError(f"login after a lost session failed: {e}") from e

    @staticmethod
    def retrying(w, fn):
        """fn() on the meter's session; when the session is lost (DM, frame timeout, broker
        link closed) log in again (w.reopen, which gives up after --reconnects) and call
        fn again. fn must not change anything before its reads are done."""
        while True:
            try:
                return fn()
            except DeviceUnavailable:
                raise
            except LinkError as e:
                reopen = getattr(w, "reopen", None)
                if reopen is None:
                    raise
                reopen(e)

    @staticmethod
    def describe(kind, r):
        if kind == "instant":
            via = (f" via {r['via']}" if r.get("via")
                   else f", profile {r['profile_skipped']} resting" if r.get("profile_skipped") else "")
            ec = r.get("event_check")
            chk = (f", event check {len(ec['changed'])}/{ec['logs']} changed" if ec else "")
            return f"instant {r['read']}/{r['read'] + len(r['errors'])}{via}{chk}"
        if kind == "profile":
            return (f"profile {r['rows']} new row(s)" + (", current billing values" if r.get("current") else "")
                    + (f", {len(r['errors'])} failed" if r["errors"] else ""))
        if kind == "objects":
            return f"objects {r['objects']} ({r['readable']} readable)"
        if kind == "nameplate":
            return (f"nameplate {r['values']} value(s)" + (f" via {r['via']}" if r.get("via") else "")
                    + (f", {len(r['errors'])} failed" if r["errors"] else ""))
        if kind == "tariff":
            return (f"tariff {r['objects']} object(s)" + (", calendar changed" if r.get("changed") else "")
                    + (f", {len(r['errors'])} failed" if r["errors"] else ""))
        if kind == "events":
            return (f"events {r['events']} new" + (f", {r['alarms']} alarm(s)" if r.get("alarms") else "")
                    + (f", {len(r['errors'])} failed" if r["errors"] else ""))
        d = r.get("drift_s")
        return "clock " + (f"{d:+.0f} s" if d is not None else "?")

    def clock_check(self, conn, w, m, objects):
        """Read the meter clock: stores a clock check and sets m["_clock"], the offset the
        session's meter-timed rows get their network time from (see store_profile)."""
        prev = conn.execute("""SELECT ts, meter_time, drift_s FROM clock_checks
                               WHERE meter_id = %s AND drift_s IS NOT NULL ORDER BY ts DESC LIMIT 1""",
                            (m["meter_id"],)).fetchone()
        m["_clock"] = self.earlier_clock(prev)
        obis = next((o["obis"] for o in objects if o["read_group"] == "clock"), DEFAULT_CLOCK)
        e = Entry(obis, 8)
        try:
            value = w.read_attribute(e.obj, 2)
        except GXDLMSException as ex:
            log.info("meter %s: clock not readable: %s", m["serial"], ex)
            return None
        server = datetime.now(timezone.utc)
        meter = self.meter_time(value)
        if meter is None:
            return None
        drift = round((meter - server).total_seconds(), 1)
        conn.execute("INSERT INTO clock_checks (ts, meter_id, meter_time, drift_s) VALUES (%s, %s, %s, %s)"
                     " ON CONFLICT DO NOTHING", (server, m["meter_id"], meter, drift))
        m["_clock"] = {"drift": drift, "src": "session", "jump_after": None}
        jump = self.cfg.clock_jump
        if prev is not None and jump > 0 and abs(drift - prev["drift_s"]) > jump:
            # set by someone, or the RTC was reset: rows captured since the last check are uncertain
            m["_clock"]["jump_after"] = prev["meter_time"]
            self.event(conn, m["meter_id"], "clock_jump", "warning",
                       f"meter clock offset changed from {prev['drift_s']:+.0f} s to {drift:+.0f} s "
                       f"since the check of {self.local_naive(prev['ts']):%Y-%m-%d %H:%M}",
                       data={"drift_s": drift, "previous_drift_s": prev["drift_s"],
                             "previous_check": prev["ts"].isoformat()})
        limit = self.cfg.drift_warn
        if limit > 0 and abs(drift) > limit and not conn.execute(
                """SELECT 1 FROM meter_events WHERE meter_id = %s AND kind = 'clock_drift'
                   AND ts > now() - interval '1 day'""", (m["meter_id"],)).fetchone():
            self.event(conn, m["meter_id"], "clock_drift", "warning",
                       f"meter clock {drift:+.0f} s off server time (limit {limit:g} s)", data={"drift_s": drift})
        return drift

    def read_value(self, w, m, o):
        """One object's value (attribute 2; a register's scaler first, from the cache when
        known). Returns (Entry, value)."""
        e = Entry(o["obis"], o["class_id"], o.get("name", ""))
        v = None
        for idx in READ_PLAN[e.type]:
            if idx != 2 and e.type in REGISTERS:
                if self.known_scaler(m, e.obj):
                    continue
                w.read_attribute(e.obj, idx)
                self.remember_scaler(m, e.obj)
                continue
            v = w.read_attribute(e.obj, idx)
        return e, v

    def read_instant(self, w, m, objects):
        ts = datetime.now(timezone.utc)
        rows, errors = [], {}
        for o in objects:
            if o["read_group"] != "instant":
                continue
            try:
                e, v = self.retrying(w, lambda: self.read_value(w, m, o))
                num, text = split_value(round_scaled(v))
                rows.append((ts, m["meter_id"], o["obis"], num, text, unit_text(e.obj)))
            except LinkError:
                raise
            except GXDLMSException as ex:          # no access, undefined object ...
                errors[o["obis"]] = str(ex)
            except Exception as ex:                # parse error on one object: keep going
                errors[o["obis"]] = f"{type(ex).__name__}: {ex}"
        return {"read": len(rows), "errors": errors, "_readings": rows}

    def read_objects(self, w):
        """The association object list (0.0.40.0.0.255): every object the meter has."""
        objs = w.read_object_list()
        rows, seen = [], set()
        for o in objs:
            obis = str(o.logicalName)
            if obis in seen:
                continue
            seen.add(obis)
            rows.append((obis, int(o.objectType), int(o.version or 0), " ".join(str(o.description or "").split())))
        readable = sum(1 for r in rows if r[1] in SUPPORTED_CLASSES)
        return {"objects": len(rows), "readable": readable, "_objects": rows}

    def store_objects(self, conn, m, job, result):
        """Replace the meter's object list; compare it with the meter's model."""
        rows = result["_objects"]
        mid = m["meter_id"]
        conn.execute("DELETE FROM meter_objects WHERE meter_id = %s", (mid,))
        with conn.cursor() as cur:
            cur.executemany("""INSERT INTO meter_objects (meter_id, obis, class_id, version, description)
                               VALUES (%s, %s, %s, %s, %s)""", [(mid, *r) for r in rows])
        conn.execute("UPDATE meters SET objects_read_at = now() WHERE meter_id = %s", (mid,))
        self.forget_layout(conn, m)          # the meter may have been reconfigured
        model = {r["obis"]: r["class_id"] for r in conn.execute(
            "SELECT obis, class_id FROM model_objects WHERE model = %s", (m["model"],))}
        have = {r[0]: r[1] for r in rows}
        missing = sorted(o for o in model if o not in have)
        new = sorted(o for o, c in have.items() if o not in model and c in SUPPORTED_CLASSES)
        changed = sorted(o for o in model if o in have and have[o] != model[o])
        result["model"] = {"missing": len(missing), "new": len(new), "class_differs": len(changed)}
        if missing or new or changed:
            parts = [f"{n} {what}" for n, what in ((len(missing), "in the model but not in the meter"),
                                                  (len(new), "readable in the meter but not in the model"),
                                                  (len(changed), "with another class")) if n]
            self.event(conn, mid, "model_mismatch", "warning" if missing or changed else "info",
                       f"model {m['model']}: " + ", ".join(parts), job["job_id"],
                       {"missing": missing[:100], "new": new[:100], "class_differs": changed[:100]})

    # ------------------------------------------------------------ layout cache
    def load_layout(self, conn, m):
        """Cached profile columns and register scalers of the meter, newer than the max age."""
        age = self.cfg.layout_max_age_days
        fresh = "(%s <= 0 OR read_at > now() - %s * interval '1 day')"
        m["_scalers"] = {r["obis"]: (r["scaler"], r["unit"]) for r in conn.execute(
            f"SELECT obis, scaler, unit FROM meter_scalers WHERE meter_id = %s AND {fresh}",
            (m["meter_id"], age, age))}
        m["_columns"] = {r["profile_obis"]: r["columns"] for r in conn.execute(
            f"SELECT profile_obis, columns FROM meter_profile_columns WHERE meter_id = %s AND {fresh}",
            (m["meter_id"], age, age))}
        m["_new_scalers"], m["_new_columns"] = {}, {}

    def save_layout(self, conn, m):
        mid = m["meter_id"]
        try:
            with conn.transaction(), conn.cursor() as cur:
                if m.get("_new_scalers"):
                    cur.executemany("""INSERT INTO meter_scalers (meter_id, obis, scaler, unit) VALUES (%s, %s, %s, %s)
                                       ON CONFLICT (meter_id, obis) DO UPDATE SET scaler = EXCLUDED.scaler,
                                         unit = EXCLUDED.unit, read_at = now()""",
                                    [(mid, o, sc, u) for o, (sc, u) in m["_new_scalers"].items()])
                if m.get("_new_columns"):
                    cur.executemany("""INSERT INTO meter_profile_columns (meter_id, profile_obis, columns)
                                       VALUES (%s, %s, %s)
                                       ON CONFLICT (meter_id, profile_obis) DO UPDATE SET columns = EXCLUDED.columns,
                                         read_at = now()""",
                                    [(mid, o, Jsonb(c)) for o, c in m["_new_columns"].items()])
        except psycopg.Error as e:
            log.warning("meter %s: layout cache not saved: %s", m["serial"], e)
        m["_new_scalers"], m["_new_columns"] = {}, {}

    def forget_layout(self, conn, m, profile=None):
        """Drop the meter's cache (one profile's columns, or everything)."""
        if profile:
            conn.execute("DELETE FROM meter_profile_columns WHERE meter_id = %s AND profile_obis = %s",
                         (m["meter_id"], profile))
            for key in ("_columns", "_new_columns"):
                m.get(key, {}).pop(profile, None)
            return
        conn.execute("DELETE FROM meter_profile_columns WHERE meter_id = %s", (m["meter_id"],))
        conn.execute("DELETE FROM meter_scalers WHERE meter_id = %s", (m["meter_id"],))
        m["_scalers"], m["_columns"], m["_new_scalers"], m["_new_columns"] = {}, {}, {}, {}

    @staticmethod
    def known_scaler(m, obj):
        """Give a register its cached scaler / unit. False when not cached."""
        s = m.get("_scalers", {}).get(obj.logicalName)
        if s is None:
            return False
        obj.scaler = s[0]
        try:
            obj.unit = Unit(s[1])
        except ValueError:
            obj.unit = s[1]
        return True

    @staticmethod
    def remember_scaler(m, obj):
        try:
            unit = int(obj.unit) if obj.unit is not None else 255
        except (TypeError, ValueError):
            unit = 255
        v = (float(obj.scaler if obj.scaler is not None else 1), unit)
        m.setdefault("_scalers", {})[obj.logicalName] = v
        m.setdefault("_new_scalers", {})[obj.logicalName] = v

    def apply_scaler(self, w, m, obj, co):
        """Give a profile column's register its scaler / unit so the buffer comes back scaled."""
        if co.attributeIndex != 2 or obj.objectType not in REGISTERS or self.known_scaler(m, obj):
            return
        try:
            w.read_attribute(obj, 4 if obj.objectType == ObjectType.DEMAND_REGISTER else 3)
        except GXDLMSException:
            # not readable (e.g. a block load channel missing from the object list): remember
            # "no scaler" so later visits do not ask again; re-read after --layout-max-age-days
            obj.scaler, obj.unit = 1, 255
        self.remember_scaler(m, obj)

    def profile_columns(self, w, m, pg, refresh=False):
        """pg.captureObjects from the meter's cache, or read (attribute 3) and cached.
        Returns True when they were read now."""
        obis = pg.logicalName
        cols = None if refresh else m.setdefault("_columns", {}).get(obis)
        pg.captureObjects.clear()
        if cols:
            for c in cols:
                try:
                    obj = GXDLMSClient.createObject(ObjectType(c["class_id"]))
                except ValueError:
                    obj = GXDLMSClient.createObject(ObjectType.DATA)
                obj.logicalName = c["obis"]
                pg.captureObjects.append((obj, GXDLMSCaptureObject(c["attr"], 0)))
            return False
        w.read_attribute(pg, 3)
        cols = [{"obis": o.logicalName, "class_id": int(o.objectType), "attr": co.attributeIndex}
                for o, co in pg.captureObjects]
        m.setdefault("_columns", {})[obis] = cols
        m.setdefault("_new_columns", {})[obis] = cols
        return True

    def scaler_profile_of(self, m, obis):
        if obis == m.get("instant_profile"):
            return m.get("scaler_profile")
        return SCALER_PROFILES.get(obis)

    def read_scaler_profile(self, w, m, obis):
        """IS 15959 scaler profile: one row of [scaler, unit] per register column."""
        sp = Entry(obis, 7).obj
        self.profile_columns(w, m, sp)
        w.read_attribute(sp, 2)
        if not sp.buffer:
            return 0
        n = 0
        for (obj, co), v in zip(sp.captureObjects, sp.buffer[-1]):
            if obj.objectType not in REGISTERS or co.attributeIndex not in (3, 4):
                continue
            try:
                scaler, unit = list(v)[:2]
                obj.scaler, obj.unit = 10 ** int(scaler), int(unit)
            except (TypeError, ValueError):
                continue
            self.remember_scaler(m, obj)
            n += 1
        return n

    def profile_scalers(self, w, m, pg):
        """Scalers for the profile's register columns: cache, then its scaler profile (once
        per visit), then one read per register still missing."""
        need = [o for i, (o, co) in enumerate(pg.captureObjects)      # column 0 is the time: no scaler
                if i and co.attributeIndex == 2 and o.objectType in REGISTERS and not self.known_scaler(m, o)]
        sp = self.scaler_profile_of(m, pg.logicalName)
        tried = m.setdefault("_scaler_profiles_read", set())
        if need and sp and sp not in tried:
            tried.add(sp)
            try:
                self.read_scaler_profile(w, m, sp)
            except GXDLMSException as ex:
                log.info("meter %s: scaler profile %s not readable: %s", m["serial"], sp, ex)
            need = [o for o in need if not self.known_scaler(m, o)]
        for o in need:
            self.apply_scaler(w, m, o, GXDLMSCaptureObject(2, 0))

    def read_instant_profile(self, w, m):
        """All columns of the instantaneous profile in one read (attribute 2, whole buffer)."""
        obis = m["instant_profile"]
        ts = datetime.now(timezone.utc)
        pg, row = self.read_profile_row(w, m, obis)
        rows = []
        for (obj, co), v in zip(pg.captureObjects, row):
            if obj.objectType == ObjectType.CLOCK:
                continue                            # the clock check has it
            key = obj.logicalName if co.attributeIndex == 2 else f"{obj.logicalName}:{co.attributeIndex}"
            num, text = split_value(round_scaled(v))
            rows.append((ts, m["meter_id"], key, num, text, unit_text(obj) if co.attributeIndex == 2 else None))
        return {"read": len(rows), "errors": {}, "via": obis, "_readings": rows,
                "_columns": {o.logicalName for o, _ in pg.captureObjects}}

    def read_profile_row(self, w, m, obis):
        """The newest row of a one-row profile (instantaneous, name plate) and the profile:
        columns from the cache, read again when the row does not fit them. Returns (pg, row)."""
        for attempt in (0, 1):
            pg = Entry(obis, 7).obj
            fresh = self.profile_columns(w, m, pg, refresh=attempt == 1)
            self.profile_scalers(w, m, pg)
            try:
                w.read_attribute(pg, 2)
            except (LinkError, GXDLMSException):
                raise
            except Exception:
                if fresh or attempt == 1:
                    raise
                log.info("meter %s: %s did not parse with the cached columns, reading them again",
                         m["serial"], obis)
                continue
            row = pg.buffer[-1] if pg.buffer else None
            if row is not None and len(row) == len(pg.captureObjects):
                break
            if fresh or attempt == 1:
                raise ValueError(f"profile {obis}: row of {len(row) if row is not None else 0} values for "
                                 f"{len(pg.captureObjects)} columns")
            log.info("meter %s: %s columns changed, reading them again", m["serial"], obis)
        return pg, row

    def read_nameplate(self, w, m, objects):
        """Who the meter is and how it is set up: the model's name plate profile (one row,
        one read) and its other 'nameplate' objects one by one; the meter serial too when
        neither has it (for the serial check)."""
        vals, units, errors, via = {}, {}, {}, None
        mine = [o for o in objects if o["read_group"] == "nameplate"]
        for o in mine:
            if o["class_id"] != 7:
                continue
            try:
                pg, row = self.retrying(w, lambda: self.read_profile_row(w, m, o["obis"]))
            except LinkError:
                raise
            except GXDLMSException as ex:
                errors[o["obis"]] = str(ex)
                continue
            except Exception as ex:
                errors[o["obis"]] = f"{type(ex).__name__}: {ex}"
                continue
            via = o["obis"]
            for (obj, co), v in zip(pg.captureObjects, row):
                if obj.objectType == ObjectType.CLOCK:
                    continue
                key = obj.logicalName if co.attributeIndex == 2 else f"{obj.logicalName}:{co.attributeIndex}"
                num, text = split_value(round_scaled(v))
                if num is None and text is None:
                    continue
                vals[key] = text if num is None else num
                if co.attributeIndex == 2 and (u := unit_text(obj)):
                    units[key] = u
        singles = [o for o in mine if o["class_id"] != 7 and o["obis"] not in vals]
        extra = SERIAL_OBIS not in vals and not any(o["obis"] == SERIAL_OBIS for o in singles)
        if extra:
            singles.append({"obis": SERIAL_OBIS, "class_id": 1, "name": "Meter serial number"})
        for o in singles:
            try:
                e, v = self.retrying(w, lambda: self.read_value(w, m, o))
            except LinkError:
                raise
            except Exception as ex:
                if not (extra and o["obis"] == SERIAL_OBIS):        # the serial is only a check
                    errors[o["obis"]] = str(ex) if isinstance(ex, GXDLMSException) else f"{type(ex).__name__}: {ex}"
                continue
            num, text = split_value(round_scaled(v))
            if num is None and text is None:
                continue
            vals[o["obis"]] = text if num is None else num
            if u := unit_text(e.obj):
                units[o["obis"]] = u
        return {"values": len(vals), "via": via, "errors": errors, "_nameplate": (vals, units)}

    # attributes of the activity calendar (class 20) and an action schedule (class 22)
    CALENDAR_ATTRS = ((2, "calendarNameActive"), (3, "seasonProfileActive"), (4, "weekProfileTableActive"),
                      (5, "dayProfileTableActive"), (6, "calendarNamePassive"), (7, "seasonProfilePassive"),
                      (8, "weekProfileTablePassive"), (9, "dayProfileTablePassive"), (10, "time"))
    SCHEDULE_ATTRS = ((2, "target"), (3, "type_"), (4, "executionTime"))

    def read_tariff(self, w, m, objects):
        """The model's 'tariff' objects: activity calendars and action schedules, attribute
        by attribute (a passive part the meter refuses does not lose the active one)."""
        data, errors = {}, {}
        for o in objects:
            if o["read_group"] != "tariff" or o["class_id"] not in (20, 22):
                continue
            cal = o["class_id"] == 20
            obj = GXDLMSActivityCalendar(o["obis"]) if cal else GXDLMSActionSchedule(o["obis"])
            got = set()
            for idx, _ in (self.CALENDAR_ATTRS if cal else self.SCHEDULE_ATTRS):
                try:
                    self.retrying(w, lambda: w.read_attribute(obj, idx))
                    got.add(idx)
                except LinkError:
                    raise
                except GXDLMSException as ex:
                    errors[f"{o['obis']}:{idx}"] = str(ex)
                except Exception as ex:
                    errors[f"{o['obis']}:{idx}"] = f"{type(ex).__name__}: {ex}"
            need = {3, 4, 5} if cal else {4}
            if need <= got:
                data[o["obis"]] = calendar_json(obj) if cal else schedule_json(obj)
        return {"objects": len(data), "errors": errors, "_tariff": data}

    def store_tariff(self, conn, m, job, result):
        """Merge into meter_tariff; a changed active calendar or schedule time is a
        tariff_changed event, a new passive calendar due later a tariff_pending event."""
        data = result["_tariff"]
        if not data:
            return
        mid = m["meter_id"]
        prev = conn.execute("SELECT data FROM meter_tariff WHERE meter_id = %s", (mid,)).fetchone()
        old = prev["data"] if prev else {}
        changed = [o for o, e in data.items() if o in old and
                   (not _same_cal(e.get("active"), old[o].get("active")) or e.get("times") != old[o].get("times"))]
        result["changed"] = changed
        conn.execute("""INSERT INTO meter_tariff (meter_id, data, read_at, changed_at)
                        VALUES (%s, %s, now(), now())
                        ON CONFLICT (meter_id) DO UPDATE SET data = meter_tariff.data || EXCLUDED.data,
                          read_at = now(),
                          changed_at = CASE WHEN %s THEN now() ELSE meter_tariff.changed_at END""",
                     (mid, Jsonb(data), bool(changed)))
        for o in changed:
            self.event(conn, mid, "tariff_changed", "info", f"{o}: time-of-day calendar or schedule changed",
                       job["job_id"], {"obis": o, "old": old[o], "new": data[o]})
        now = datetime.now(self.tz).strftime("%Y-%m-%dT%H:%M")
        for o, e in data.items():
            at, pas = e.get("activate_at"), e.get("passive")
            if (e.get("class") == 20 and pas and pas.get("days") and at and "*" not in at and at > now
                    and not _same_cal(pas, e.get("active"))
                    and (o not in old or old[o].get("activate_at") != at)):
                self.event(conn, mid, "tariff_pending", "info",
                           f"{o}: passive calendar '{pas.get('name') or ''}' takes over at {at.replace('T', ' ')}",
                           job["job_id"], {"obis": o, "activate_at": at, "passive": pas})

    @staticmethod
    def serial_text(v):
        return str(v).strip().lstrip("0") if v is not None else None

    def store_nameplate(self, conn, m, job, result):
        """Merge the values into meter_nameplate (a value not read this time is kept); a
        changed value is a nameplate_changed event (warning when the firmware changed), a
        meter serial that differs from the registered one a serial_mismatch warning."""
        vals, units = result["_nameplate"]
        if not vals:
            return
        mid = m["meter_id"]
        prev = conn.execute("SELECT vals FROM meter_nameplate WHERE meter_id = %s", (mid,)).fetchone()
        old = prev["vals"] if prev else {}
        changed = {k: [old[k], v] for k, v in vals.items() if k in old and old[k] != v}
        conn.execute("""INSERT INTO meter_nameplate (meter_id, vals, units, read_at, changed_at)
                        VALUES (%s, %s, %s, now(), now())
                        ON CONFLICT (meter_id) DO UPDATE SET vals = meter_nameplate.vals || EXCLUDED.vals,
                          units = meter_nameplate.units || EXCLUDED.units, read_at = now(),
                          changed_at = CASE WHEN %s THEN now() ELSE meter_nameplate.changed_at END""",
                     (mid, Jsonb(vals), Jsonb(units), bool(changed)))
        if changed:
            text = ", ".join(f"{NAMEPLATE_LABELS.get(k, k)} {a} -> {b}" for k, (a, b) in sorted(changed.items()))
            self.event(conn, mid, "nameplate_changed", "warning" if FIRMWARE in changed else "info",
                       f"name plate changed: {text}", job["job_id"], {"changed": changed})
        serial = vals.get(SERIAL_OBIS)
        if (serial is not None and self.serial_text(serial) != self.serial_text(m["serial"])
                and (SERIAL_OBIS not in old or old[SERIAL_OBIS] != serial)):
            self.event(conn, mid, "serial_mismatch", "warning",
                       f"the meter reports serial {serial}, registered as {m['serial']}", job["job_id"],
                       {"meter_serial": serial, "registered": m["serial"]})

    # An instant profile that failed this often lately is not asked for on every visit:
    # registers are read straight away, and the profile is tried again once a day.
    PROFILE_FAILS, PROFILE_FAIL_DAYS, PROFILE_RETRY_H = 3, 7, 24

    def instant_profile_resting(self, conn, m):
        """True when the meter's instant profile failed PROFILE_FAILS times in the last
        PROFILE_FAIL_DAYS days, the last failure under PROFILE_RETRY_H hours ago, and no
        instant read went through it since. Only failures of this profile count (a model
        given another profile starts afresh)."""
        r = conn.execute(
            """SELECT count(*) AS n, max(ts) AS last FROM meter_events
               WHERE meter_id = %s AND kind = 'instant_profile_failed' AND message LIKE %s
                 AND ts > now() - %s * interval '1 day'""",
            (m["meter_id"], m["instant_profile"].replace("%", "") + ":%", self.PROFILE_FAIL_DAYS)).fetchone()
        if r["n"] < self.PROFILE_FAILS or r["last"] < datetime.now(timezone.utc) - timedelta(hours=self.PROFILE_RETRY_H):
            return False
        return not conn.execute(
            """SELECT 1 FROM jobs WHERE meter_id = %s AND kind = 'instant' AND finished_at > %s
                 AND result->>'via' = %s LIMIT 1""", (m["meter_id"], r["last"], m["instant_profile"])).fetchone()

    def read_instant_any(self, conn, w, m, objects):
        if m.get("instant_profile") and self.instant_profile_resting(conn, m):
            result = self.read_instant(w, m, objects)
            result["profile_skipped"] = m["instant_profile"]
            return result
        if m.get("instant_profile"):
            try:
                result = self.retrying(w, lambda: self.read_instant_profile(w, m))
                # enabled instant objects of the model that are not profile columns (e.g. the serial)
                have = {r[2] for r in result["_readings"]}
                extra = [o for o in objects if o["read_group"] == "instant" and o["obis"] not in have
                         and o["obis"] not in result.get("_columns", ())]
                if extra:
                    more = self.read_instant(w, m, extra)
                    result["read"] += more["read"]
                    result["errors"].update(more["errors"])
                    result["_readings"] += more["_readings"]
                result.pop("_columns", None)
                return result
            except LinkError:
                raise
            except Exception as ex:                 # refused or unparsable: the registers still work
                msg = f"{m['instant_profile']}: {type(ex).__name__}: {ex}"
                log.warning("meter %s: instant profile failed (%s), reading registers", m["serial"], msg)
                self.forget_layout(conn, m, m["instant_profile"])
                self.event(conn, m["meter_id"], "instant_profile_failed", "warning",
                           f"{msg}; registers read instead")
        return self.read_instant(w, m, objects)

    def read_profile(self, w, m, objects, params):
        """Rows of the model's profiles (or of params["profiles"]) from the last stored row
        (or params from / to) to now. The first column is the row time: the clock, or for a
        billing profile the billing date register. A billing profile's newest row, stamped
        with about the meter's current time, is the open period: returned apart (_current).
        _billing: billing profiles that had stored periods before (their new rows are news)."""
        rows, errors, current, billing = [], {}, [], set()
        now = datetime.now(timezone.utc)
        wanted = set(params.get("profiles") or [])
        clk = m.get("_clock") or {}
        meter_now = now + timedelta(seconds=clk.get("drift") or 0)
        for o in objects:
            # the model's instantaneous profile is read by instant jobs already
            if o["read_group"] != "profile" or o["obis"] == m.get("instant_profile"):
                continue
            if wanted and o["obis"] not in wanted:
                continue
            try:
                if params.get("from"):
                    start0 = self.parse_param_time(params["from"])
                elif o["obis"] in m.get("_last", {}):
                    start0 = m["_last"][o["obis"]]
                else:
                    start0 = None         # first read: depends on the profile (below)
                end = self.parse_param_time(params["to"]) if params.get("to") else now

                def fetch(o=o, start=start0, end=end):
                    for attempt in (0, 1):
                        e = Entry(o["obis"], o["class_id"], o["name"])
                        fresh = self.profile_columns(w, m, e.obj, refresh=attempt == 1)   # capture objects (cached)
                        cols = e.obj.captureObjects
                        if not cols or cols[0][0].objectType not in (ObjectType.CLOCK, ObjectType.REGISTER,
                                                                     ObjectType.DATA):
                            raise ValueError("first capture object is not a clock or a date register")
                        self.profile_scalers(w, m, e.obj)
                        if start is None:
                            # billing: all stored periods (about a year); daily: --daily-backfill-days
                            days = (400 if cols[0][0].objectType != ObjectType.CLOCK
                                    else self.cfg.daily_backfill_days if o["obis"].startswith(DAILY_PROFILE)
                                    else self.cfg.backfill_days)
                            start = now - timedelta(days=days)
                        reply = GXReplyData()
                        w.read_data_block(w.client.readRowsByRange(e.obj, self.local_naive(start),
                                                                   self.local_naive(end)), reply)
                        try:
                            w.client.updateValue(e.obj, 2, reply.value)
                            ok = all(len(r) == len(cols) for r in e.obj.buffer)
                        except Exception:
                            if fresh:
                                raise
                            ok = False              # parsed with stale cached columns: read them again
                        if ok or fresh:
                            return e, cols
                        log.info("meter %s: %s columns changed, reading them again", m["serial"], o["obis"])
                    return e, cols

                e, cols = self.retrying(w, fetch)
                keys = [obj.logicalName if co.attributeIndex == 2 else f"{obj.logicalName}:{co.attributeIndex}"
                        for obj, co in cols]
                units = {k: u for k, (obj, _) in zip(keys[1:], cols[1:]) if (u := unit_text(obj))}
                is_billing = cols[0][0].objectType != ObjectType.CLOCK
                got = []
                for r in e.obj.buffer:
                    ts = self.cell_time(r[0])
                    if ts is None:
                        continue
                    vals = {}
                    for k, v, (obj, co) in zip(keys[1:], r[1:], cols[1:]):
                        if isinstance(v, GXDateTime) or (co.attributeIndex == 5 and obj.objectType in REGISTERS):
                            t = self.cell_time(v)     # maximum demand time; unset (zeros) -> null
                            vals[k] = t.isoformat() if t else None
                            continue
                        num, text = split_value(round_scaled(v))
                        vals[k] = num if text is None else text
                    got.append((ts, m["meter_id"], o["obis"], vals, units))
                if is_billing and o["obis"] in m.get("_last", {}):
                    billing.add(o["obis"])            # periods stored before: a new row is a new period
                if is_billing:
                    if got and got[-1][0] >= meter_now - timedelta(minutes=15) and not params.get("to"):
                        current.append(got.pop())
                rows.extend(got)
            except LinkError:
                raise
            except GXDLMSException as ex:
                errors[o["obis"]] = str(ex)
            except Exception as ex:
                errors[o["obis"]] = f"{type(ex).__name__}: {ex}"
        return {"rows": len(rows), "errors": errors, "_profile": rows, "_current": current, "_billing": billing}

    def read_events(self, w, m, objects, params):
        """The model's event logs (or params["profiles"]), each read whole: the AVON meter
        ignores the dates of a range read, and a log holds at most a few hundred entries.
        Column 0 is the event time, the 0.0.96.11.x column the event code, the others the
        values the meter captured with the event (scaled with the event scaler profile)."""
        rows, errors, logs, detail = [], {}, [], {}
        wanted = set(params.get("profiles") or [])
        for o in objects:
            if o["read_group"] != "events" or (wanted and o["obis"] not in wanted):
                continue
            def fetch(o=o):
                for attempt in (0, 1):
                    e = Entry(o["obis"], o["class_id"], o["name"])
                    fresh = self.profile_columns(w, m, e.obj, refresh=attempt == 1)
                    cols = e.obj.captureObjects
                    if not cols or cols[0][0].objectType != ObjectType.CLOCK:
                        raise ValueError("first capture object is not the clock")
                    self.profile_scalers(w, m, e.obj)
                    try:
                        w.read_attribute(e.obj, 2)
                        ok = all(len(r) == len(cols) for r in e.obj.buffer)
                    except (LinkError, GXDLMSException):
                        raise
                    except Exception:
                        if fresh:
                            raise
                        ok = False              # parsed with stale cached columns: read them again
                    if ok or fresh:
                        break
                    log.info("meter %s: %s columns changed, reading them again", m["serial"], o["obis"])
                # no attribute 7 (entries in use): one more round trip per log, kept only to
                # compare with the rows sent, and the AVON meter's count did not always match
                return e, cols

            try:
                e, cols = self.retrying(w, fetch)
                keys = [obj.logicalName if co.attributeIndex == 2 else f"{obj.logicalName}:{co.attributeIndex}"
                        for obj, co in cols]
                ci = next((i for i, (obj, _) in enumerate(cols) if obj.logicalName.startswith(EVENT_CODE)), 1)
                if ci >= len(cols):
                    raise ValueError("no event code column")
                units = {k: u for i, (k, (obj, _)) in enumerate(zip(keys, cols))
                         if i not in (0, ci) and (u := unit_text(obj))}
                for r in e.obj.buffer:
                    ts, code = self.cell_time(r[0]), r[ci]
                    if ts is None or isinstance(code, bool) or not isinstance(code, int):
                        continue
                    vals = {}
                    for i, (k, v) in enumerate(zip(keys, r)):
                        if i in (0, ci):
                            continue
                        num, text = split_value(round_scaled(v))
                        vals[k] = num if text is None else text
                    rows.append((ts, o["obis"], int(code), vals, units))
                logs.append(o["obis"])
                detail[o["obis"]] = {"rows": len(e.obj.buffer)}
            except LinkError:
                raise
            except GXDLMSException as ex:
                errors[o["obis"]] = str(ex)
            except Exception as ex:
                errors[o["obis"]] = f"{type(ex).__name__}: {ex}"
        return {"events": len(rows), "logs": detail, "errors": errors, "_log": rows, "_logs": logs}

    def event_time(self, value):
        """An event code register's capture time; None when its log is empty: zeros, or
        2000-01-01 00:00:00, which the AVON meter reports for a log without entries."""
        ts = self.cell_time(value)
        if ts is not None and ts.replace(tzinfo=None) == datetime(2000, 1, 1):
            return None
        return ts

    def event_check_due(self, conn, m, job):
        """Whether this instant job runs the event check: always for an interactive job
        (priority >= 10: "read now" shows new alarms at once), else when the meter's oldest
        log check is older than --event-check-every hours (0 = every instant job)."""
        if not getattr(self.cfg, "event_check", True):
            return False
        every = getattr(self.cfg, "event_check_every", 0)
        if not every or (job.get("priority") or 0) >= PRIORITY_INTERACTIVE:
            return True
        row = conn.execute("""SELECT min(checked_at) < now() - %s * interval '1 hour' AS due, count(*) AS n
                              FROM meter_log_state WHERE meter_id = %s""", (every, m["meter_id"])).fetchone()
        return not row["n"] or bool(row["due"])

    def read_event_times(self, conn, w, m, objects):
        """Event check: the capture time of each enabled event log's code register
        (0.0.96.11.x, attribute 5) = the time of the log's newest entry. Compared with the
        bookmark (meter_log_state.reg_ts; none yet: the newest stored row): logs that
        differ go to _event_changed. Errors here do not make the instant job partial."""
        logs = [o["obis"] for o in objects if o["read_group"] == "events" and o["obis"].startswith(EVENT_LOG)]
        if not logs:
            return {}
        mid = m["meter_id"]
        state = {r["log_obis"]: r["reg_ts"] for r in conn.execute(
            "SELECT log_obis, reg_ts FROM meter_log_state WHERE meter_id = %s", (mid,))}
        stored = {r["log_obis"]: r["ts"] for r in conn.execute(
            "SELECT log_obis, max(ts) AS ts FROM meter_log WHERE meter_id = %s GROUP BY log_obis", (mid,))}
        seen, changed, errors = {}, [], {}
        for obis in logs:
            reg = Entry(EVENT_CODE + obis.split(".")[4] + ".255", ObjectType.EXTENDED_REGISTER)
            try:
                v = self.retrying(w, lambda: w.read_attribute(reg.obj, 5))
            except LinkError:
                raise
            except GXDLMSException as ex:
                errors[obis] = str(ex)
                continue
            except Exception as ex:
                errors[obis] = f"{type(ex).__name__}: {ex}"
                continue
            ts = self.event_time(v)
            seen[obis] = ts
            known = state[obis] if obis in state else stored.get(obis)
            if ts is not None and ts != known:
                changed.append(obis)
        m["_event_seen"] = seen
        out = {"event_check": {"logs": len(seen), "changed": changed},
               "_event_seen": seen, "_event_changed": changed}
        if errors:
            out["event_check"]["errors"] = errors
        return out

    def store_event_check(self, conn, m, result):
        """Bookmarks after an event check: seen_ts / checked_at for every log checked; a log
        without a bookmark that did not change starts one from its newest stored row."""
        mid = m["meter_id"]
        changed = set(result.get("_event_changed") or ())
        with conn.cursor() as cur:
            for obis, ts in result["_event_seen"].items():
                cur.execute(
                    """INSERT INTO meter_log_state (meter_id, log_obis, reg_ts, last_ts, last_code, seen_ts, checked_at)
                       SELECT %(mid)s, %(log)s, CASE WHEN %(new)s THEN NULL ELSE %(ts)s::timestamptz END, l.ts, l.code,
                              %(ts)s::timestamptz, now()
                       FROM (SELECT 1) one LEFT JOIN LATERAL
                            (SELECT ts, code FROM meter_log WHERE meter_id = %(mid)s AND log_obis = %(log)s
                             ORDER BY ts DESC, received_at DESC LIMIT 1) l ON true
                       ON CONFLICT (meter_id, log_obis) DO UPDATE SET seen_ts = EXCLUDED.seen_ts,
                                                                      checked_at = EXCLUDED.checked_at""",
                    {"mid": mid, "log": obis, "ts": ts, "new": obis in changed})

    def event_check_job(self, conn, m, worker, jobs, changed):
        """An 'events' job for the changed logs, running in this visit (claimed by this
        worker). None when the visit already has an events job (it reads every log) or
        the meter has an open one (the unique index): that job catches up."""
        if any(j["kind"] == "events" for j in jobs):
            return None
        with conn.transaction():
            self.fence(conn, m)
            job = conn.execute(
                """INSERT INTO jobs (meter_id, kind, params, priority, source, requested_by,
                                     status, locked_by, lease_token, started_at)
                   VALUES (%s, 'events', %s, 5, 'event_check', 'event-check', 'running', %s, %s, now())
                   ON CONFLICT DO NOTHING
                   RETURNING job_id, kind, params, attempts, max_attempts, priority""",
                (m["meter_id"], Jsonb({"profiles": changed}), worker, m["_lease"]["token"])).fetchone()
        if job:
            log.info("meter %s: new events in %s, reading them", m["serial"], ", ".join(changed))
        return job

    def store_events(self, conn, m, job, result):
        """New event log rows into meter_log; meter_alarm events for the new rows of logs
        that had rows stored before (a first read is history, not news)."""
        mid, rows = m["meter_id"], result["_log"]
        clk = m.get("_clock") or {"drift": None, "src": "none", "jump_after": None}
        new = []
        if rows:
            known = {r["log_obis"] for r in conn.execute(
                """SELECT o AS log_obis FROM unnest(%s::text[]) o
                   WHERE EXISTS (SELECT 1 FROM meter_log WHERE meter_id = %s AND log_obis = o)""",
                (result["_logs"], mid))}
            have = {(r["log_obis"], r["ts"], r["code"]) for r in conn.execute(
                """SELECT log_obis, ts, code FROM meter_log
                   WHERE meter_id = %s AND log_obis = ANY(%s) AND ts >= %s""",
                (mid, result["_logs"], min(r[0] for r in rows)))}
            seen = set()
            for ts, obis, code, vals, units in rows:
                if (obis, ts, code) in have or (obis, ts, code) in seen:
                    continue
                seen.add((obis, ts, code))
                new.append((ts, obis, code, vals, units))
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO meter_log (meter_id, log_obis, ts, code, ts_net, drift_s, time_src, vals, units)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    [(mid, obis, ts, code, *self.network_time(ts, clk), Jsonb(vals), Jsonb(units))
                     for ts, obis, code, vals, units in new])
            codes = {r["code"]: r for r in conn.execute(
                "SELECT code, name, action, alarm FROM event_codes WHERE alarm IS NOT NULL")}
            alarms = sorted((r for r in new if r[1] in known and r[2] in codes), key=lambda r: r[0])
            rank = {"info": 0, "warning": 1, "error": 2}
            if len(alarms) > ALARM_MAX:
                counts = {}
                for r in alarms:
                    c = codes[r[2]]
                    label = c["name"] + (f" {c['action']}" if c["action"] else "")
                    counts[label] = counts.get(label, 0) + 1
                worst = max((codes[r[2]]["alarm"] for r in alarms), key=rank.get)
                self.event(conn, mid, "meter_alarm", worst,
                           f"{len(alarms)} new meter events: " + ", ".join(f"{n} x {k}" for k, n in counts.items()),
                           job.get("job_id"), {"events": len(alarms), "counts": counts})
            else:
                for ts, obis, code, vals, _units in alarms:
                    c = codes[code]
                    self.event(conn, mid, "meter_alarm", c["alarm"],
                               c["name"] + (f" {c['action']}" if c["action"] else "")
                               + f" at {self.local_naive(ts):%Y-%m-%d %H:%M:%S} (meter time)",
                               job.get("job_id"), {"log": obis, "code": code, "ts": ts.isoformat(),
                                                   "ts_net": self.network_time(ts, clk)[0].isoformat()})
            result["alarms"] = len(alarms)
        result["events_received"] = result["events"]
        result["events"] = len(new)
        self.move_bookmarks(conn, m, result)

    def move_bookmarks(self, conn, m, result):
        """After the rows of a log read are stored: its bookmark = the newest entry read
        (last_ts / last_code) and the code register time this visit saw (reg_ts; none
        checked: the newest entry's time, which the register matches)."""
        newest = {}
        for ts, obis, code, _vals, _units in result["_log"]:
            if obis not in newest or ts >= newest[obis][0]:
                newest[obis] = (ts, code)
        seen = m.get("_event_seen") or {}
        with conn.cursor() as cur:
            for obis in result["_logs"]:
                ts, code = newest.get(obis, (None, None))
                cur.execute(
                    """INSERT INTO meter_log_state (meter_id, log_obis, reg_ts, last_ts, last_code, read_at)
                       VALUES (%s, %s, %s, %s, %s, now())
                       ON CONFLICT (meter_id, log_obis) DO UPDATE SET reg_ts = EXCLUDED.reg_ts,
                         last_ts = EXCLUDED.last_ts, last_code = EXCLUDED.last_code, read_at = EXCLUDED.read_at""",
                    (m["meter_id"], obis, seen.get(obis, ts), ts, code))

    def store(self, conn, m, job, result):
        if "_objects" in result:
            self.store_objects(conn, m, job, result)
        if "_log" in result:
            self.store_events(conn, m, job, result)
        if "_event_seen" in result:
            self.store_event_check(conn, m, result)
        if "_nameplate" in result:
            self.store_nameplate(conn, m, job, result)
        if "_tariff" in result:
            self.store_tariff(conn, m, job, result)
        with conn.cursor() as cur:
            if result.get("_readings"):
                cols = [list(c) for c in zip(*result["_readings"])]    # lists: sent as arrays
                cols[3] = [None if v is None else float(v) for v in cols[3]]   # one array type
                cur.execute("""INSERT INTO readings (ts, meter_id, obis, value, value_text, unit)
                               SELECT * FROM unnest(%s::timestamptz[], %s::bigint[], %s::text[],
                                                    %s::float8[], %s::text[], %s::text[])
                               ON CONFLICT DO NOTHING""", cols)
            if "_profile" in result:
                clk = m.get("_clock") or {"drift": None, "src": "none", "jump_after": None}
                rows = result["_profile"]
                stored = set()
                for i in range(0, len(rows), PROFILE_BATCH):    # one statement per batch of rows
                    part = rows[i:i + PROFILE_BATCH]
                    net = [self.network_time(r[0], clk) for r in part]
                    stored.update((r["profile_obis"], r["ts"]) for r in cur.execute(
                        """INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units,
                                                     ts_net, drift_s, time_src)
                           SELECT ts, meter_id, obis, vals::jsonb, units::jsonb, ts_net, drift, src
                           FROM unnest(%s::timestamptz[], %s::bigint[], %s::text[], %s::text[], %s::text[],
                                       %s::timestamptz[], %s::float8[], %s::text[])
                                AS v(ts, meter_id, obis, vals, units, ts_net, drift, src)
                           ON CONFLICT DO NOTHING RETURNING profile_obis, ts""",
                        ([r[0] for r in part], [r[1] for r in part], [r[2] for r in part],
                         [json.dumps(r[3]) for r in part], [json.dumps(r[4]) for r in part],
                         [n[0] for n in net], [None if n[1] is None else float(n[1]) for n in net],
                         [n[2] for n in net])).fetchall())
                new = len(stored)
                billing = result.get("_billing", ())
                closed = list(dict.fromkeys((obis, ts) for ts, _, obis, _, _ in rows    # row order, once
                                            if obis in billing and (obis, ts) in stored))
                for ts, mid, obis, vals, units in result.get("_current", []):
                    ts_net = self.network_time(ts, clk)[0]
                    cur.execute("""INSERT INTO billing_current (meter_id, profile_obis, ts, ts_net, vals, units)
                                   VALUES (%s, %s, %s, %s, %s, %s)
                                   ON CONFLICT (meter_id, profile_obis) DO UPDATE SET ts = EXCLUDED.ts,
                                     ts_net = EXCLUDED.ts_net, vals = EXCLUDED.vals, units = EXCLUDED.units,
                                     received_at = now()""", (mid, obis, ts, ts_net, Jsonb(vals), Jsonb(units)))
                if closed:
                    for obis, ts in closed:
                        self.event(conn, m["meter_id"], "billing_period", "info",
                                   f"billing period closed {self.local_naive(ts):%Y-%m-%d %H:%M} ({obis})",
                                   job.get("job_id"), {"profile": obis, "billing_date": ts.isoformat()})
                result["rows_received"] = result["rows"]
                result["rows"] = new
                result["current"] = len(result.get("_current", []))

    @staticmethod
    def network_time(ts, clk):
        """(ts_net, drift_s, time_src) of a row the meter stamped with its own clock ts."""
        if clk["drift"] is None:
            return ts, None, "none"
        src = "jump" if clk["jump_after"] is not None and ts > clk["jump_after"] else clk["src"]
        return ts - timedelta(seconds=clk["drift"]), clk["drift"], src

    def last_profile_rows(self, conn, meter):
        """Start of the next profile read per profile object: last stored capture + 1 s."""
        rows = conn.execute("""SELECT profile_obis, max(ts) AS last FROM load_profile
                               WHERE meter_id = %s GROUP BY profile_obis""", (meter["meter_id"],)).fetchall()
        meter["_last"] = {r["profile_obis"]: r["last"] + timedelta(seconds=1) for r in rows}

    # ------------------------------------------------------------ threads
    def worker(self, n):
        wid = f"{self.host}:{os.getpid()}:w{n}"
        conn = None
        while not self.stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = self.connect_db()
                visit = self.claim(conn, wid)
                if visit == "retry":            # lost a race for a meter: let the winner commit
                    self.stop.wait(random.uniform(0.02, 0.2))
                    continue
                if visit is None:
                    if self.cfg.once:
                        return
                    if self.wake.wait(self.cfg.poll):
                        self.wake.clear()
                    continue
                m = visit["meter"]
                try:
                    self.last_profile_rows(conn, m)
                    self.load_layout(conn, m)
                    self.run_visit(conn, visit)
                except LeaseLost as e:
                    log.warning("meter %s: %s, visit stopped (its jobs belong to the next visit)", m["serial"], e)
                    self.event(conn, m["meter_id"], "lease_lost", "warning", f"{e}; visit stopped")
                finally:
                    # jobs are done before the closing DISC: only now may the meter be
                    # claimed again (else the broker answers busy and the job waits)
                    with self.lock:
                        self.linked.discard(m["meter_id"])
                        self.leases.pop(m["_lease"]["token"], None)
                        self.lost.discard(m["_lease"]["token"])
                    if not conn.closed and not conn.broken:
                        self.release_lease(conn, m)
                    self.wake.set()
            except psycopg.Error as e:
                log.error("worker %s: database error: %s", n, e)
                if conn is not None:
                    conn.close()
                conn = None
                self.stop.wait(5)
        if conn is not None:
            conn.close()

    def prune(self, conn):
        """Retention: delete finished jobs and events past their age. Jobs go in batches
        so a big first run does not hold one long transaction."""
        c = self.cfg
        jobs = events = 0
        if c.keep_jobs_days > 0:
            while True:
                n = conn.execute(
                    """DELETE FROM jobs WHERE job_id IN (
                         SELECT job_id FROM jobs WHERE finished_at < now() - %s * interval '1 day'
                           AND status IN ('done', 'failed', 'cancelled') LIMIT 10000)""",
                    (c.keep_jobs_days,)).rowcount
                jobs += n
                if n < 10000:
                    break
        if c.keep_events_days > 0:
            events = conn.execute("DELETE FROM meter_events WHERE ts < now() - %s * interval '1 day'",
                                  (c.keep_events_days,)).rowcount
        traces = 0
        if c.keep_traces_days > 0:
            traces = conn.execute("DELETE FROM meter_traces WHERE ts < now() - %s * interval '1 day'",
                                  (c.keep_traces_days,)).rowcount
        audit = 0
        if c.keep_audit_days > 0:
            audit = conn.execute("DELETE FROM audit_log WHERE ts < now() - %s * interval '1 day'",
                                 (c.keep_audit_days,)).rowcount
        if jobs or events or traces or audit:
            log.info("retention: deleted %d finished job(s), %d event(s), %d trace frame(s), %d audit row(s)",
                     jobs, events, traces, audit)
        return jobs, events, traces, audit

    def heartbeat(self, conn, state="running"):
        """schema_meta 'service': this service's state and the database time of its last
        scheduler pass (the API and the web page warn when it goes stale)."""
        conn.execute("""INSERT INTO schema_meta (key, value)
                        VALUES ('service', json_build_object('state', %s::text, 'at', now(), 'host', %s::text,
                                                             'pid', %s::int, 'every_s', %s::int,
                                                             'workers', %s::int)::text)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                     (state, socket.gethostname(), os.getpid(), int(self.cfg.schedule_every), self.cfg.workers))

    @staticmethod
    def try_leader(conn):
        """The scheduler lock (session-level advisory lock, held while conn lives): only
        the process holding it schedules, requeues, warns of offline boards and prunes."""
        return conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (SCHEDULER_LOCK,)).fetchone()["ok"]

    def scheduler(self):
        conn = None
        next_prune = 0.0
        leader = False
        while not self.stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = self.connect_db()
                    leader = False
                if not leader:
                    leader = self.try_leader(conn)
                    if leader:
                        log.info("scheduler: this process schedules (holds the scheduler lock)")
                if not leader:
                    self.stop.wait(self.cfg.schedule_every)
                    continue
                self.schedule(conn)
                self.check_offline(conn)
                self.heartbeat(conn)
                if self.cfg.prune_every > 0 and time.monotonic() >= next_prune:
                    self.prune(conn)
                    next_prune = time.monotonic() + self.cfg.prune_every * 3600
            except psycopg.Error as e:
                log.error("scheduler: database error: %s", e)
                if conn is not None:
                    conn.close()        # a new session: the lock is gone with the old one
                conn = None
            self.stop.wait(self.cfg.schedule_every)
        if conn is not None:
            conn.close()                # frees the scheduler lock for another process

    def check_schema(self):
        with self.connect_db() as conn:
            try:
                v = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
            except psycopg.errors.UndefinedTable:
                v = None
            if not v or int(v["value"]) < SCHEMA_VERSION:
                raise SystemExit(f"database schema is older than v{SCHEMA_VERSION}: run hes/hes_cli.py init-db")
            self.free_dead_leases(conn)

    def run_once(self):
        """One scheduler pass, then run every claimable job and return."""
        self.check_schema()
        with self.connect_db() as conn:
            leader = self.try_leader(conn)      # another running service schedules otherwise
            if leader:
                self.schedule(conn)
                if self.cfg.prune_every > 0:
                    self.prune(conn)
            online = self.fetch_devices()
            self.sync_online(conn, online)
            if leader:
                self.check_offline(conn)
        log.info("once: %d device(s) online", len(online))
        threads = [threading.Thread(target=self.worker, args=(i,), daemon=True) for i in range(self.cfg.workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def run(self):
        self.check_schema()
        threads = [threading.Thread(target=self.follow_broker, name="broker", daemon=True),
                   threading.Thread(target=self.scheduler, name="scheduler", daemon=True),
                   threading.Thread(target=self.keeper, name="leases", daemon=True),
                   threading.Thread(target=self.link_writer, name="links", daemon=True)]
        threads += [threading.Thread(target=self.worker, args=(i,), name=f"w{i}", daemon=True)
                    for i in range(self.cfg.workers)]
        for t in threads:
            t.start()
        log.info("HES service running: %d workers, router %s:%d, broker status %s",
                 self.cfg.workers, *self.router, self.cfg.broker_status)
        self.stop.wait()
        log.info("stopping (sessions in progress are requeued at the next start)")
        try:
            with self.connect_db() as conn:
                self.heartbeat(conn, "stopped")
        except psycopg.Error as e:
            log.warning("could not record the stop: %s", e)
        deadline = time.monotonic() + 10
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))


def env(name, default):
    v = os.environ.get(name)
    return default if v in (None, "") else v


def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=env("HES_DB", None), help="PostgreSQL URL (default $HES_DB)")
    p.add_argument("--router", default=env("HES_ROUTER", "127.0.0.1:4100"), help="broker router host:port")
    p.add_argument("--broker-status", default=env("HES_BROKER_STATUS", "http://127.0.0.1:4101"),
                   help="broker status URL")
    p.add_argument("--workers", type=int, default=int(env("HES_WORKERS", "20")), help="worker threads")
    p.add_argument("--meter-tz", default=env("HES_METER_TZ", "Asia/Kolkata"), help="time zone of meter clocks")
    p.add_argument("--backfill-days", type=float, default=2, help="first profile read goes back this far (2)")
    p.add_argument("--daily-backfill-days", type=float, default=45,
                   help="first daily profile read goes back this far (45; billing: all stored periods)")
    p.add_argument("--lease-ttl", type=float, default=300,
                   help="seconds a meter lease is valid without renewal: a stopped worker's meter is free "
                        "again after this (300)")
    p.add_argument("--lease-renew", type=float, default=60, help="seconds between lease renewals (60)")
    p.add_argument("--max-visit", type=float, default=60,
                   help="minutes a visit may hold its meter; then its lease is no longer renewed (60)")
    p.add_argument("--frame-timeout", type=float, default=30, help="seconds to wait per DLMS frame (30)")
    p.add_argument("--reconnects", type=int, default=2,
                   help="times per visit to log in again after the meter dropped the session (2)")
    p.add_argument("--first-frame-timeout", type=float, default=90,
                   help="seconds to wait for the meter's first frame of a session: the idle NB-IoT radio "
                        "has to be paged first, seen live up to ~31 s (90)")
    p.add_argument("--retry-base", type=float, default=60, help="seconds, backoff = base * 2^attempt (60)")
    p.add_argument("--busy-retry", type=float, default=5, help="minutes before retrying a busy meter (5)")
    p.add_argument("--schedule-every", type=float, default=60, help="seconds between scheduler passes (60)")
    p.add_argument("--poll", type=float, default=2, help="seconds an idle worker waits before looking again (2)")
    p.add_argument("--bump-after-offline", type=float, default=10,
                   help="minutes a board must have been offline for its waiting jobs to run as it comes back"
                        " (10); shorter gaps are idle relinks")
    p.add_argument("--clock-jump", type=float, default=60,
                   help="seconds the meter clock offset may change between two checks before a "
                        "clock_jump event and the rows in between are marked uncertain (60, 0 = off)")
    p.add_argument("--drift-warn", type=float, default=120,
                   help="seconds of clock drift that raise a clock_drift event, at most one a day (120, 0 = off)")
    p.add_argument("--offline-warn", type=float, default=30,
                   help="minutes a board may stay offline before a board_offline warning (30, 0 = off)")
    p.add_argument("--link-debounce", type=float, default=30,
                   help="seconds a board must stay offline before the database marks it offline: an "
                        "idle relink shorter than this writes nothing (30)")
    p.add_argument("--link-flush", type=float, default=2,
                   help="seconds between batched online / offline writes (2)")
    p.add_argument("--link-events", action="store_true",
                   help="also log board online / offline changes as meter events (frequent: off by default)")
    p.add_argument("--keep-jobs-days", type=float, default=30, help="delete finished jobs older than this (30, 0 = keep)")
    p.add_argument("--keep-traces-days", type=float, default=7,
                   help="delete trace frames older than this (7, 0 = keep)")
    p.add_argument("--trace-max-frames", type=int, default=5000,
                   help="frames stored per traced visit, the rest is counted only (5000)")
    p.add_argument("--keep-events-days", type=float, default=180,
                   help="delete meter events older than this (180, 0 = keep)")
    p.add_argument("--layout-max-age-days", type=float, default=30,
                   help="read cached profile columns and register scalers again after this (30, 0 = never)")
    p.add_argument("--keep-audit-days", type=float, default=365,
                   help="delete audit log rows (CLI / API changes) older than this (365, 0 = keep)")
    p.add_argument("--prune-every", type=float, default=24, help="hours between retention runs (24, 0 = never)")
    p.add_argument("--no-event-check", dest="event_check", action="store_false",
                   help="do not read the event logs' newest-entry times with instant jobs")
    p.add_argument("--event-check-every", type=float, default=12,
                   help="hours between event checks of a meter; interactive instant jobs always check "
                        "(12, 0 = with every instant job)")
    p.add_argument("--join-after", type=float, default=0.75,
                   help="an interval schedule's job (instant-4h) is created early, after this share of its "
                        "period, when the meter has another job due now: it runs in that visit (0.75, 1 = off)")
    p.add_argument("--once", action="store_true", help="one pass: schedule, prune, run claimable jobs, exit")
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv=None):
    cfg = build_parser().parse_args(argv)
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)s %(threadName)s %(message)s")
    if not cfg.db:
        print("error: no database: pass --db URL or set HES_DB", file=sys.stderr)
        return 2
    svc = Service(cfg)
    if cfg.once:
        svc.run_once()
        return 0
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: svc.stop.set())
    svc.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
