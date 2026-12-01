#!/usr/bin/env python3
"""HES provisioning CLI: database schema, boards, meter models and meters.

  python hes/hes_cli.py [--db URL] COMMAND ...

Database URL from --db or the HES_DB environment variable, e.g.
  postgresql://hes:PASSWORD@127.0.0.1:5432/hes

Commands:
  init-db                                    create / update the schema (idempotent)
  add-device ID [--secret S] [--local-port N] [--notes T]
                                             add a board; prints a generated secret
                                             if --secret is not given
  set-device ID [--secret S] [--local-port N|--no-local-port] [--enable|--disable]
  add-model NAME --list obis_list.json [--manufacturer M] [--description D] [--replace]
                                             model + its OBIS objects (obis_list.json format)
  add-meter SERIAL --model NAME [--device ID] [--client 32] [--server 1]
            [--auth low] [--password Hello] [--location T]
  set-meter SERIAL [--device ID|--no-device] [--password P] [--enable|--disable] ...
  list devices|models|meters|objects|jobs|groups|schedules|tokens [--model NAME] [--meter SERIAL] [--status S]
  enqueue SERIAL instant|profile|clock|objects [--from T --to T]
                                             read a meter now (the HES service runs it);
                                             objects: its association object list
  objects SERIAL [--class N] [--diff]        the meter's object list (from its last objects
                                             job) next to its model; --diff: differences only
  learn-model NAME --from-meter SERIAL [--manufacturer M] [--description D] [--prune]
                                             model from the meter's object list: readable
                                             classes only; electricity registers, clock,
                                             serial and block load profile enabled. An
                                             existing NAME is merged: its names and on/off
                                             choices are kept, new objects added; --prune
                                             also removes objects the meter does not have
  set-object MODEL OBIS [--enable|--disable] [--name T]
  set-model NAME [--instant-profile OBIS|--no-instant-profile] [--scaler-profile OBIS|--no-scaler-profile]
                                             instant jobs read all columns of that profile
                                             in one go (IS 15959: 1.0.94.91.0.255, scalers
                                             1.0.94.91.3.255); learn-model sets both when
                                             the meter has them
  forget-layout SERIAL                       drop the meter's cached profile columns and
                                             register scalers: the next read gets them again
  readings SERIAL                            latest value per object (Wh -> kWh, W -> kW),
                                             last clock drift, profile row counts
  add-group NAME [--description T]           meter group (schedule target)
  group-add NAME SERIAL...                   add meters to a group
  group-remove NAME SERIAL...                remove meters from a group
  add-schedule NAME --kind instant|profile|clock --every 4h [--at 00:30] [--spread 3h]
               [--group G | --meter SERIAL] [--priority N] [--disable]
                                             without --at: due `every` after the meter's
                                             last job of the kind finished; with --at:
                                             fixed slots at, at+every, ... (meter time
                                             zone), each meter at its own offset in
                                             --spread. Durations: 30s 15m 4h 1d
  set-schedule NAME [same options] [--no-at] [--all] [--enable|--disable]
  delete-schedule NAME                       its past jobs keep their history
  trace SERIAL --hours H | --off             store every frame of the meter's sessions
                                             for H hours (max 72); LLS password masked
  traces SERIAL [--visit last|UUID] [--visits] [--limit 200] [--full]
                                             frames of a traced session with the time
                                             since the previous frame; --visits lists them
  status [--problems]                        per meter: online, last read, last error
                                             (--problems: offline, error or partial only)
  events [SERIAL] [--kind K] [--severity S] [--limit 50]
                                             meter event log, newest first
  import-devices devices.json                add / update boards from a broker devices.json
  export-devices [--out devices.json]        write the broker's devices.json (enabled
                                             boards only, atomic); the broker reloads it
  add-token NAME --role viewer|operator|admin [--expires 90d]
                                             API token for hes_api.py; printed once, only
                                             its hash is stored
  revoke-token NAME                          the token stops working at once
  list tokens                                name, role, created, expires, last used, state
  audit [--actor A] [--action X] [--target T] [--limit 50]
                                             who changed what (CLI and API), newest first

Every command that changes something is written to the audit log (actor = OS user);
secrets and passwords are not.

The broker stays database-free: it reads devices.json and reloads it when the
file changes, so the DB can be down without dropping meters.
"""
import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
from datetime import time, timedelta

OBIS_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){5}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
SUPPORTED_CLASSES = {1: "instant", 3: "instant", 4: "instant", 5: "instant", 7: "profile", 8: "clock"}
SCHEMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


class UsageError(Exception):
    pass


# ---------------- pure helpers (tested without a database) ------------------

def parse_obis_list(items):
    """obis_list.json items -> [(obis, class_id, name, read_group, enabled, sort)]."""
    if not isinstance(items, list):
        raise UsageError("OBIS list must be a JSON array")
    out, seen = [], set()
    for i, it in enumerate(items):
        obis = str(it.get("obis", ""))
        if not OBIS_RE.match(obis) or any(int(p) > 255 for p in obis.split(".")):
            raise UsageError(f"entry {i}: bad OBIS code '{obis}'")
        if obis in seen:
            raise UsageError(f"entry {i}: duplicate OBIS code {obis}")
        seen.add(obis)
        try:
            cls = int(it.get("class", 3))
        except (TypeError, ValueError):
            raise UsageError(f"{obis}: bad class {it.get('class')!r}") from None
        if cls not in SUPPORTED_CLASSES:
            raise UsageError(f"{obis}: class {cls} is not supported (use {sorted(SUPPORTED_CLASSES)})")
        out.append((obis, cls, str(it.get("name", "")), SUPPORTED_CLASSES[cls],
                    bool(it.get("enabled", True)), i))
    return out


def devices_json(rows):
    """[(device_id, secret, local_port)] -> broker devices.json dict."""
    out = {}
    for device_id, secret, local_port in rows:
        cfg = {"secret": secret}
        if local_port:
            cfg["localPort"] = int(local_port)
        out[device_id] = cfg
    return out


def write_atomic(path, text):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".devices.", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def check_device_id(device_id):
    if not DEVICE_RE.match(device_id):
        raise UsageError(f"bad device ID '{device_id}' (letters, digits, _ . : - ; max 64)")


def check_secret(secret):
    if len(secret) < 8:
        raise UsageError("secret must be at least 8 characters")


DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd])$")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text):
    """'30s' / '15m' / '4h' / '1d' -> timedelta."""
    m = DURATION_RE.match(text.strip().lower())
    if not m:
        raise UsageError(f"bad duration {text!r}: use a number and s, m, h or d (e.g. 15m, 4h, 1d)")
    return timedelta(seconds=float(m.group(1)) * DURATION_UNITS[m.group(2)])


def fmt_duration(td):
    if td is None:
        return None
    s = int(td.total_seconds())
    for unit in ("d", "h", "m"):
        if s and s % DURATION_UNITS[unit] == 0:
            return f"{s // DURATION_UNITS[unit]}{unit}"
    return f"{s}s"


def parse_at(text):
    try:
        return time.fromisoformat(text)
    except ValueError:
        raise UsageError(f"bad time {text!r}: use HH:MM") from None


# Interface classes by id, for listings (the CLI does not load Gurux).
CLASS_NAMES = {1: "Data", 3: "Register", 4: "ExtendedRegister", 5: "DemandRegister", 7: "ProfileGeneric",
               8: "Clock", 9: "ScriptTable", 11: "SpecialDaysTable", 15: "AssociationLN", 17: "SapAssignment",
               18: "ImageTransfer", 20: "ActivityCalendar", 21: "RegisterMonitor", 22: "ActionSchedule",
               23: "IecHdlcSetup", 40: "PushSetup", 41: "TcpUdpSetup", 42: "Ipv4Setup", 64: "SecuritySetup",
               70: "DisconnectControl", 71: "Limiter"}
SERIAL_OBIS = "0.0.96.1.0.255"
BLOCK_LOAD_OBIS = "1.0.99.1.0.255"
INSTANT_PROFILE_OBIS = "1.0.94.91.0.255"        # IS 15959 instantaneous profile
SCALER_PROFILE_OBIS = "1.0.94.91.3.255"         # its scaler profile


def class_label(class_id):
    return CLASS_NAMES.get(class_id, str(class_id))


def obis_key(obis):
    return tuple(int(p) for p in obis.split("."))


def default_enabled(obis, class_id):
    """learn-model: read by default? Electricity registers (A = 1), the clock, the meter
    serial and the block load profile; everything else is stored disabled."""
    if class_id == 8 or obis in (SERIAL_OBIS, BLOCK_LOAD_OBIS):
        return True
    return class_id in (3, 4, 5) and obis.startswith("1.")


def object_name(description):
    """Gurux description -> model object name: one line, without the 'Ch. 0' prefix."""
    text = " ".join(description.split())
    return re.sub(r"^Ch\. \d+ ", "", text)


def check_obis(obis):
    if not OBIS_RE.match(obis) or any(int(p) > 255 for p in obis.split(".")):
        raise UsageError(f"bad OBIS code {obis!r} (want a.b.c.d.e.f)")


def check_name(name, what):
    if not DEVICE_RE.match(name):
        raise UsageError(f"bad {what} name {name!r}: 1-64 of A-Z a-z 0-9 _ . : -")


ROLES = ("viewer", "operator", "admin")
TOKEN_PREFIX = "hes_"
MAX_TRACE_HOURS = 72


def new_token():
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token):
    return hashlib.sha256(token.encode()).digest()


def table(rows, headers):
    rows = [["" if v is None else str(v) for v in r] for r in rows]
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    line = lambda r: "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip()
    print(line(headers))
    print(line(["-" * w for w in widths]))
    for r in rows:
        print(line(r))
    print(f"({len(rows)} rows)")


# ---------------- commands --------------------------------------------------

def connect(url):
    try:
        import psycopg
    except ImportError:
        raise UsageError("psycopg is not installed: pip install -r hes/requirements.txt") from None
    if not url:
        raise UsageError("no database: pass --db URL or set HES_DB")
    return psycopg.connect(url)


def cmd_init_db(conn, a):
    with open(SCHEMA, encoding="utf-8") as f:
        conn.execute(f.read())
    ts = conn.execute("SELECT value FROM schema_meta WHERE key = 'timescaledb'").fetchone()[0]
    print(f"schema ready (timescaledb {ts})")


def cmd_add_device(conn, a):
    check_device_id(a.id)
    generated = a.secret is None
    secret = a.secret if not generated else secrets.token_hex(16)
    check_secret(secret)
    conn.execute("INSERT INTO devices (device_id, secret, local_port, notes) VALUES (%s, %s, %s, %s)",
                 (a.id, secret, a.local_port, a.notes or ""))
    print(f"device {a.id} added" + (f", legacy port {a.local_port}" if a.local_port else ""))
    if generated:
        print(f"secret: {secret}   (set the same in the board's secrets.h / NVS)")


def cmd_set_device(conn, a):
    sets, vals = [], []
    if a.secret is not None:
        check_secret(a.secret)
        sets.append("secret = %s"); vals.append(a.secret)
    if a.no_local_port:
        sets.append("local_port = NULL")
    elif a.local_port is not None:
        sets.append("local_port = %s"); vals.append(a.local_port)
    if a.enabled is not None:
        sets.append("enabled = %s"); vals.append(a.enabled)
    if not sets:
        raise UsageError("nothing to change")
    cur = conn.execute(f"UPDATE devices SET {', '.join(sets)}, updated_at = now() WHERE device_id = %s",
                       (*vals, a.id))
    if cur.rowcount != 1:
        raise UsageError(f"no device {a.id}")
    print(f"device {a.id} updated")


def cmd_add_model(conn, a):
    with open(a.list, encoding="utf-8") as f:
        objs = parse_obis_list(json.load(f))
    exists = conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (a.name,)).fetchone()
    if exists and not a.replace:
        raise UsageError(f"model {a.name} exists (use --replace to load its OBIS list again)")
    conn.execute("""INSERT INTO meter_models (model, manufacturer, description) VALUES (%s, %s, %s)
                    ON CONFLICT (model) DO UPDATE SET
                      manufacturer = COALESCE(NULLIF(EXCLUDED.manufacturer, ''), meter_models.manufacturer),
                      description  = COALESCE(NULLIF(EXCLUDED.description, ''), meter_models.description)""",
                 (a.name, a.manufacturer or "", a.description or ""))
    conn.execute("DELETE FROM model_objects WHERE model = %s", (a.name,))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""", [(a.name, *o) for o in objs])
    on = sum(1 for o in objs if o[4])
    print(f"model {a.name}: {len(objs)} objects ({on} enabled)")


def meter_fields(a):
    sets, vals = [], []
    for col, val in (("model", a.model), ("client_sap", a.client), ("server_addr", a.server),
                     ("auth", a.auth), ("password", a.password), ("location", a.location)):
        if val is not None:
            sets.append(col); vals.append(val)
    return sets, vals


def cmd_add_meter(conn, a):
    if a.device:
        check_device_id(a.device)
    sets, vals = meter_fields(a)
    if a.device:
        sets.append("device_id"); vals.append(a.device)
    cols = ", ".join(["serial", *sets])
    marks = ", ".join(["%s"] * (len(sets) + 1))
    meter_id = conn.execute(f"INSERT INTO meters ({cols}) VALUES ({marks}) RETURNING meter_id",
                            (a.serial, *vals)).fetchone()[0]
    print(f"meter {a.serial} added (meter_id {meter_id})" + (f" on device {a.device}" if a.device else ""))


def cmd_set_meter(conn, a):
    cols, vals = meter_fields(a)
    sets = [f"{c} = %s" for c in cols]
    if a.no_device:
        sets.append("device_id = NULL")
    elif a.device:
        check_device_id(a.device)
        sets.append("device_id = %s"); vals.append(a.device)
    if a.enabled is not None:
        sets.append("enabled = %s"); vals.append(a.enabled)
    if not sets:
        raise UsageError("nothing to change")
    cur = conn.execute(f"UPDATE meters SET {', '.join(sets)}, updated_at = now() WHERE serial = %s",
                       (*vals, a.serial))
    if cur.rowcount != 1:
        raise UsageError(f"no meter {a.serial}")
    print(f"meter {a.serial} updated")


def cmd_list(conn, a):
    if a.what == "tokens":
        list_tokens(conn)
    elif a.what == "devices":
        rows = conn.execute("""SELECT d.device_id, d.enabled, d.local_port, m.serial, d.notes
                               FROM devices d LEFT JOIN meters m USING (device_id)
                               ORDER BY d.device_id""").fetchall()
        table(rows, ["device", "enabled", "legacy_port", "meter", "notes"])
    elif a.what == "models":
        rows = conn.execute("""SELECT mm.model, mm.manufacturer,
                                      count(o.obis) FILTER (WHERE o.enabled), count(o.obis),
                                      (SELECT count(*) FROM meters m WHERE m.model = mm.model),
                                      coalesce(mm.instant_profile, 'registers'), mm.scaler_profile
                               FROM meter_models mm LEFT JOIN model_objects o USING (model)
                               GROUP BY mm.model ORDER BY mm.model""").fetchall()
        table(rows, ["model", "manufacturer", "enabled_objects", "objects", "meters", "instant_via",
                     "scaler_profile"])
    elif a.what == "meters":
        rows = conn.execute("""SELECT meter_id, serial, model, device_id, enabled, client_sap, server_addr,
                                      auth, location FROM meters ORDER BY serial""").fetchall()
        table(rows, ["id", "serial", "model", "device", "enabled", "client", "server", "auth", "location"])
    elif a.what == "jobs":
        where, vals = [], []
        if a.meter:
            where.append("m.serial = %s"); vals.append(a.meter)
        if a.status:
            where.append("j.status = %s"); vals.append(a.status)
        rows = conn.execute(
            """SELECT j.job_id, m.serial, j.kind, j.status, j.priority, j.attempts,
                      to_char(j.due_at, 'YYYY-MM-DD HH24:MI:SS'), to_char(j.finished_at, 'YYYY-MM-DD HH24:MI:SS'),
                      j.source || coalesce(':' || j.requested_by, ''), left(coalesce(j.error, ''), 60)
               FROM jobs j JOIN meters m USING (meter_id)"""
            + (" WHERE " + " AND ".join(where) if where else "")
            + " ORDER BY j.job_id DESC LIMIT %s", (*vals, a.limit)).fetchall()
        table(rows, ["job", "meter", "kind", "status", "prio", "tries", "due", "finished", "by", "error"])
    elif a.what == "groups":
        rows = conn.execute("""SELECT g.name, count(gm.meter_id),
                                      (SELECT count(*) FROM schedules s WHERE s.group_id = g.group_id), g.description
                               FROM meter_groups g LEFT JOIN meter_group_members gm USING (group_id)
                               GROUP BY g.group_id ORDER BY g.name""").fetchall()
        table(rows, ["group", "meters", "schedules", "description"])
    elif a.what == "schedules":
        rows = conn.execute(
            """SELECT s.name, s.kind, s.every, to_char(s.at, 'HH24:MI'), s.spread,
                      coalesce('group ' || g.name, 'meter ' || m.serial, 'all meters'), s.priority, s.enabled,
                      to_char(s.last_run_at, 'YYYY-MM-DD HH24:MI'), s.last_jobs
               FROM schedules s LEFT JOIN meter_groups g USING (group_id) LEFT JOIN meters m ON m.meter_id = s.meter_id
               ORDER BY s.name""").fetchall()
        rows = [(n, k, fmt_duration(e), at or "after last", fmt_duration(sp) if at else "", *rest)
                for n, k, e, at, sp, *rest in rows]
        table(rows, ["schedule", "kind", "every", "at", "spread", "target", "prio", "enabled",
                     "last_run", "jobs"])
    else:  # objects
        q = "SELECT model, obis, class_id, read_group, enabled, name FROM model_objects"
        rows = conn.execute(q + (" WHERE model = %s" if a.model else "") + " ORDER BY model, sort",
                            (a.model,) if a.model else ()).fetchall()
        table(rows, ["model", "obis", "class", "group", "enabled", "name"])


def meter_id_of(conn, serial):
    row = conn.execute("SELECT meter_id FROM meters WHERE serial = %s", (serial,)).fetchone()
    if not row:
        raise UsageError(f"no meter {serial}")
    return row[0]


def group_id_of(conn, name):
    row = conn.execute("SELECT group_id FROM meter_groups WHERE name = %s", (name,)).fetchone()
    if not row:
        raise UsageError(f"no group {name}")
    return row[0]


def cmd_add_group(conn, a):
    check_name(a.name, "group")
    if conn.execute("SELECT 1 FROM meter_groups WHERE name = %s", (a.name,)).fetchone():
        raise UsageError(f"group {a.name} exists")
    conn.execute("INSERT INTO meter_groups (name, description) VALUES (%s, %s)", (a.name, a.description or ""))
    print(f"group {a.name} added")


def cmd_group_members(conn, a):
    gid = group_id_of(conn, a.name)
    mids = [meter_id_of(conn, s) for s in a.serials]
    n = 0
    for mid in mids:
        if a.cmd == "group-add":
            n += conn.execute("""INSERT INTO meter_group_members (group_id, meter_id) VALUES (%s, %s)
                                 ON CONFLICT DO NOTHING""", (gid, mid)).rowcount
        else:
            n += conn.execute("DELETE FROM meter_group_members WHERE group_id = %s AND meter_id = %s",
                              (gid, mid)).rowcount
    total = conn.execute("SELECT count(*) FROM meter_group_members WHERE group_id = %s", (gid,)).fetchone()[0]
    print(f"group {a.name}: {n} meter(s) {'added' if a.cmd == 'group-add' else 'removed'}, {total} in the group")


def schedule_values(conn, a, cur):
    """Apply the options to the current values (dict), validate, return the new dict."""
    v = dict(cur)
    if a.kind:
        v["kind"] = a.kind
    if a.every:
        v["every"] = parse_duration(a.every)
    if getattr(a, "no_at", False):
        v["at"] = None
        if not a.spread:
            v["spread"] = timedelta(0)
    if a.at:
        v["at"] = parse_at(a.at)
    if a.spread:
        v["spread"] = parse_duration(a.spread)
    if getattr(a, "all", False):
        v["group_id"] = v["meter_id"] = None
    if a.group:
        v["group_id"], v["meter_id"] = group_id_of(conn, a.group), None
    if a.meter:
        v["group_id"], v["meter_id"] = None, meter_id_of(conn, a.meter)
    if a.priority is not None:
        v["priority"] = a.priority
    if a.enabled is not None:
        v["enabled"] = a.enabled
    if not v.get("kind"):
        raise UsageError("--kind is required")
    if v.get("every") is None:
        raise UsageError("--every is required")
    if v["every"] < timedelta(minutes=1):
        raise UsageError("--every must be at least 1m")
    if v["at"] is None and v["spread"]:
        raise UsageError("--spread needs --at (fixed slots)")
    if v["spread"] >= v["every"]:
        raise UsageError("--spread must be shorter than --every")
    return v


SCHEDULE_DEFAULTS = {"kind": None, "every": None, "at": None, "spread": timedelta(0), "group_id": None,
                     "meter_id": None, "priority": 0, "enabled": True}
SCHEDULE_COLS = list(SCHEDULE_DEFAULTS)


def cmd_add_schedule(conn, a):
    check_name(a.name, "schedule")
    if conn.execute("SELECT 1 FROM schedules WHERE name = %s", (a.name,)).fetchone():
        raise UsageError(f"schedule {a.name} exists (use set-schedule)")
    v = schedule_values(conn, a, SCHEDULE_DEFAULTS)
    conn.execute(f"""INSERT INTO schedules (name, {', '.join(SCHEDULE_COLS)})
                     VALUES (%s, {', '.join(['%s'] * len(SCHEDULE_COLS))})""",
                 (a.name, *(v[c] for c in SCHEDULE_COLS)))
    print(f"schedule {a.name} added")


def cmd_set_schedule(conn, a):
    row = conn.execute(f"SELECT {', '.join(SCHEDULE_COLS)} FROM schedules WHERE name = %s",
                       (a.name,)).fetchone()
    if not row:
        raise UsageError(f"no schedule {a.name}")
    cur = dict(zip(SCHEDULE_COLS, row))
    v = schedule_values(conn, a, cur)
    if v == cur:
        raise UsageError("nothing to change")
    conn.execute(f"""UPDATE schedules SET {', '.join(f'{c} = %s' for c in SCHEDULE_COLS)}, updated_at = now()
                     WHERE name = %s""", (*(v[c] for c in SCHEDULE_COLS), a.name))
    print(f"schedule {a.name} updated")


def cmd_delete_schedule(conn, a):
    if conn.execute("DELETE FROM schedules WHERE name = %s", (a.name,)).rowcount != 1:
        raise UsageError(f"no schedule {a.name}")
    print(f"schedule {a.name} deleted")


def os_user():
    try:
        return getpass.getuser()
    except Exception:       # no user name in the environment (some containers)
        return None


def audit(conn, actor, source, action, target=None, details=None, ok=True):
    conn.execute("INSERT INTO audit_log (actor, source, action, target, details, ok) VALUES (%s, %s, %s, %s, %s, %s)",
                 (actor or "unknown", source, action, target,
                  None if details is None else json.dumps(details, default=str), ok))


def enqueue_job(conn, meter_id, kind, params, source, requested_by):
    """Queue a read now. Returns the job id, or None when one is already running.
    An already queued job of the kind is moved to now instead of adding a second one."""
    row = conn.execute(
        """INSERT INTO jobs (meter_id, kind, params, priority, source, requested_by)
           VALUES (%s, %s, %s, 1, %s, %s)
           ON CONFLICT (meter_id, kind) WHERE status IN ('queued', 'running')
           DO UPDATE SET due_at = now(), priority = 1, params = EXCLUDED.params,
                         source = EXCLUDED.source, requested_by = EXCLUDED.requested_by
             WHERE jobs.status = 'queued'
           RETURNING job_id""", (meter_id, kind, json.dumps(params), source, requested_by)).fetchone()
    return row[0] if row else None


def set_trace(conn, meter_id, hours):
    """hours None: trace off. Returns trace_until (None when off)."""
    if hours is None:
        conn.execute("UPDATE meters SET trace_until = NULL WHERE meter_id = %s", (meter_id,))
        return None
    if not 0 < hours <= MAX_TRACE_HOURS:
        raise UsageError(f"hours must be more than 0 and at most {MAX_TRACE_HOURS}")
    return conn.execute("""UPDATE meters SET trace_until = now() + %s * interval '1 hour'
                           WHERE meter_id = %s RETURNING trace_until""", (hours, meter_id)).fetchone()[0]


def objects_query(meter_id, model):
    """(sql, params): the meter's object list next to its model, one row per OBIS.
    status: same, class_differs, meter_only (readable, not in the model), unreadable
    (meter only, a class the HES does not read), model_only."""
    return ("""SELECT coalesce(mo.obis, o.obis) AS obis, mo.class_id AS meter_class, o.class_id AS model_class,
                      mo.version, mo.description, o.name AS model_name, o.enabled AS model_enabled, o.read_group,
                      CASE WHEN o.obis IS NULL AND mo.class_id <> ALL(%s) THEN 'unreadable'
                           WHEN o.obis IS NULL THEN 'meter_only'
                           WHEN mo.obis IS NULL THEN 'model_only'
                           WHEN o.class_id <> mo.class_id THEN 'class_differs'
                           ELSE 'same' END AS status
               FROM (SELECT * FROM meter_objects WHERE meter_id = %s) mo
               FULL JOIN (SELECT * FROM model_objects WHERE model = %s) o ON o.obis = mo.obis""",
            [sorted(SUPPORTED_CLASSES), meter_id, model])


DIFF_STATUSES = ("meter_only", "model_only", "class_differs")


def meter_model_of(conn, serial):
    row = conn.execute("SELECT meter_id, model, objects_read_at FROM meters WHERE serial = %s", (serial,)).fetchone()
    if not row:
        raise UsageError(f"no meter {serial}")
    return row


def cmd_objects(conn, a):
    mid, model, read_at = meter_model_of(conn, a.serial)
    if read_at is None:
        raise UsageError(f"no object list for meter {a.serial} yet: hes_cli.py enqueue {a.serial} objects")
    sql, params = objects_query(mid, model)
    cur = conn.execute(f"SELECT * FROM ({sql}) t", params)
    names = [d.name for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    if a.class_id is not None:
        rows = [r for r in rows if a.class_id in (r["meter_class"], r["model_class"])]
    if a.diff:
        rows = [r for r in rows if r["status"] in DIFF_STATUSES]
    rows.sort(key=lambda r: obis_key(r["obis"]))
    out = []
    for r in rows:
        cls = r["meter_class"] if r["meter_class"] is not None else r["model_class"]
        state = "" if r["model_enabled"] is None else ("enabled" if r["model_enabled"] else "disabled")
        out.append((r["obis"], cls, class_label(cls), r["status"], state,
                    (r["model_name"] or object_name(r["description"] or ""))[:60]))
    print(f"meter {a.serial}, model {model}, object list read {read_at:%Y-%m-%d %H:%M}")
    table(out, ["obis", "class", "class_name", "status", "in_model", "name"])


def cmd_learn_model(conn, a):
    check_name(a.name, "model")
    mid, _model, read_at = meter_model_of(conn, a.from_meter)
    if read_at is None:
        raise UsageError(f"no object list for meter {a.from_meter} yet: hes_cli.py enqueue {a.from_meter} objects")
    meter = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT obis, class_id, description FROM meter_objects WHERE meter_id = %s", (mid,))
        if r[1] in SUPPORTED_CLASSES}
    if not meter:
        raise UsageError(f"meter {a.from_meter} has no object of a readable class")
    exists = conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (a.name,)).fetchone()
    conn.execute("""INSERT INTO meter_models (model, manufacturer, description) VALUES (%s, %s, %s)
                    ON CONFLICT (model) DO UPDATE SET
                      manufacturer = COALESCE(NULLIF(EXCLUDED.manufacturer, ''), meter_models.manufacturer),
                      description  = COALESCE(NULLIF(EXCLUDED.description, ''), meter_models.description)""",
                 (a.name, a.manufacturer or "", a.description or f"learned from meter {a.from_meter}"))
    model = {r[0]: r[1] for r in conn.execute("SELECT obis, class_id FROM model_objects WHERE model = %s",
                                                (a.name,))}
    # IS 15959 instantaneous + scaler profile: instant jobs read them (unless set already)
    if (meter.get(INSTANT_PROFILE_OBIS, (0,))[0] == 7 and meter.get(SCALER_PROFILE_OBIS, (0,))[0] == 7
            and conn.execute("""UPDATE meter_models SET instant_profile = %s, scaler_profile = %s
                                WHERE model = %s AND instant_profile IS NULL""",
                             (INSTANT_PROFILE_OBIS, SCALER_PROFILE_OBIS, a.name)).rowcount):
        print(f"  instant reads through the instantaneous profile {INSTANT_PROFILE_OBIS} "
              f"(scalers {SCALER_PROFILE_OBIS}); set-model {a.name} --no-instant-profile to read registers")
    sort = conn.execute("SELECT coalesce(max(sort), -1) FROM model_objects WHERE model = %s",
                        (a.name,)).fetchone()[0]
    added = changed = 0
    for obis in sorted(meter, key=obis_key):
        cls, desc = meter[obis]
        if obis not in model:
            sort += 1
            conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                         (a.name, obis, cls, object_name(desc), SUPPORTED_CLASSES[cls], default_enabled(obis, cls),
                          sort))
            added += 1
        elif model[obis] != cls:        # the meter is the authority on the class
            conn.execute("UPDATE model_objects SET class_id = %s, read_group = %s WHERE model = %s AND obis = %s",
                         (cls, SUPPORTED_CLASSES[cls], a.name, obis))
            changed += 1
    gone = sorted((o for o in model if o not in meter), key=obis_key)
    if gone and a.prune:
        conn.execute("DELETE FROM model_objects WHERE model = %s AND obis = ANY(%s)", (a.name, gone))
    total, on = conn.execute("SELECT count(*), count(*) FILTER (WHERE enabled) FROM model_objects WHERE model = %s",
                             (a.name,)).fetchone()
    print(f"model {a.name} {'merged' if exists else 'created'} from meter {a.from_meter} "
          f"(object list read {read_at:%Y-%m-%d %H:%M}): {total} objects, {on} enabled")
    if exists:
        print(f"  {added} added, {changed} class changed, {len(model) - changed - len(gone)} kept as they were")
    if gone:
        print(f"  {len(gone)} not in the meter, {'removed' if a.prune else 'kept (--prune removes them)'}: "
              + ", ".join(gone[:10]) + (" ..." if len(gone) > 10 else ""))
    print(f"  tune with: hes_cli.py set-object {a.name} OBIS --enable|--disable;  list objects --model {a.name}")


def cmd_set_object(conn, a):
    sets, vals = [], []
    if a.enabled is not None:
        sets.append("enabled = %s"); vals.append(a.enabled)
    if a.label is not None:
        sets.append("name = %s"); vals.append(a.label)
    if not sets:
        raise UsageError("nothing to change: --enable, --disable or --name")
    if conn.execute(f"UPDATE model_objects SET {', '.join(sets)} WHERE model = %s AND obis = %s",
                    (*vals, a.model, a.obis)).rowcount != 1:
        raise UsageError(f"no object {a.obis} in model {a.model}")
    print(f"model {a.model}: {a.obis} updated")


def cmd_set_model(conn, a):
    sets, vals = [], []
    for col, val, off in (("instant_profile", a.instant_profile, a.no_instant_profile),
                          ("scaler_profile", a.scaler_profile, a.no_scaler_profile)):
        if off:
            sets.append(f"{col} = NULL")
        elif val:
            check_obis(val)
            sets.append(f"{col} = %s"); vals.append(val)
    if a.manufacturer is not None:
        sets.append("manufacturer = %s"); vals.append(a.manufacturer)
    if a.description is not None:
        sets.append("description = %s"); vals.append(a.description)
    if not sets:
        raise UsageError("nothing to change")
    row = conn.execute(f"UPDATE meter_models SET {', '.join(sets)} WHERE model = %s "
                       "RETURNING instant_profile, scaler_profile", (*vals, a.name)).fetchone()
    if not row:
        raise UsageError(f"no model {a.name}")
    print(f"model {a.name} updated: instant reads "
          + (f"through profile {row[0]}" + (f", scalers from {row[1]}" if row[1] else "") if row[0]
             else "register by register"))


def cmd_forget_layout(conn, a):
    mid = meter_id_of(conn, a.serial)
    n = conn.execute("DELETE FROM meter_profile_columns WHERE meter_id = %s", (mid,)).rowcount
    n2 = conn.execute("DELETE FROM meter_scalers WHERE meter_id = %s", (mid,)).rowcount
    print(f"meter {a.serial}: {n} cached profile column list(s) and {n2} scaler(s) dropped")


def cmd_status(conn, a):
    rows = conn.execute(
        """SELECT serial, device_id,
                  CASE online WHEN true THEN 'online' WHEN false THEN 'offline' ELSE '?' END,
                  to_char(last_seen_at, 'YYYY-MM-DD HH24:MI'), read_status,
                  to_char(last_read_at, 'YYYY-MM-DD HH24:MI'), to_char(last_error_at, 'YYYY-MM-DD HH24:MI'),
                  left(coalesce(last_error, ''), 60),
                  CASE WHEN trace_until > now() THEN to_char(trace_until, 'YYYY-MM-DD HH24:MI') END
           FROM meters WHERE enabled"""
        + (" AND (online IS NOT TRUE OR read_status IN ('error', 'partial'))" if a.problems else "")
        + " ORDER BY serial").fetchall()
    table(rows, ["meter", "device", "link", "seen", "read", "last_read", "last_error_at", "last_error",
                 "trace_until"])


def cmd_trace(conn, a):
    mid = meter_id_of(conn, a.serial)
    if a.off:
        set_trace(conn, mid, None)
        print(f"trace off for meter {a.serial}")
        return
    until = set_trace(conn, mid, a.hours)
    print(f"trace on for meter {a.serial} until {until:%Y-%m-%d %H:%M:%S}: the next sessions are stored "
          f"(hes_cli.py traces {a.serial})")


def cmd_traces(conn, a):
    mid = meter_id_of(conn, a.serial)
    if a.visits:
        rows = conn.execute(
            """SELECT visit_id, to_char(min(ts), 'YYYY-MM-DD HH24:MI:SS'),
                      round(extract(epoch FROM max(ts) - min(ts))::numeric, 1), count(*),
                      count(*) FILTER (WHERE dir = 'tx'), count(*) FILTER (WHERE dir = 'rx')
               FROM meter_traces WHERE meter_id = %s GROUP BY visit_id ORDER BY min(ts) DESC LIMIT %s""",
            (mid, a.limit)).fetchall()
        table(rows, ["visit", "start", "seconds", "frames", "tx", "rx"])
        return
    if a.visit in (None, "last"):
        row = conn.execute("""SELECT visit_id FROM meter_traces WHERE meter_id = %s
                              ORDER BY ts DESC LIMIT 1""", (mid,)).fetchone()
        if not row:
            raise UsageError(f"no trace for meter {a.serial} (turn it on: hes_cli.py trace {a.serial} --hours 2)")
        visit = row[0]
    else:
        visit = a.visit
    try:
        rows = conn.execute("""SELECT ts, job_id, dir, frame FROM meter_traces
                               WHERE meter_id = %s AND visit_id = %s ORDER BY seq LIMIT %s""",
                            (mid, visit, a.limit)).fetchall()
    except Exception as e:
        if type(e).__name__ == "InvalidTextRepresentation":
            raise UsageError(f"bad visit id {visit!r}") from None
        raise
    if not rows:
        raise UsageError(f"no frames for meter {a.serial} in visit {visit}")
    print(f"visit {visit}")
    out, prev = [], None
    for ts, job, d, frame in rows:
        delta = "" if prev is None else f"+{(ts - prev).total_seconds() * 1000:.0f}"
        prev = ts
        hexs = bytes(frame).hex(" ")
        if not a.full and len(frame) > 32:
            hexs = bytes(frame[:32]).hex(" ") + f" ... ({len(frame) - 32} more)"
        out.append((ts.strftime("%H:%M:%S.%f")[:-3], delta, d, job, len(frame), hexs))
    table(out, ["time", "ms", "dir", "job", "bytes", "frame"])


def cmd_events(conn, a):
    where, vals = [], []
    if a.serial:
        where.append("e.meter_id = %s"); vals.append(meter_id_of(conn, a.serial))
    if a.kind:
        where.append("e.kind = %s"); vals.append(a.kind)
    if a.severity:
        where.append("e.severity = %s"); vals.append(a.severity)
    rows = conn.execute(
        """SELECT to_char(e.ts, 'YYYY-MM-DD HH24:MI:SS'), m.serial, e.severity, e.kind, e.job_id,
                  left(e.message, 80)
           FROM meter_events e JOIN meters m USING (meter_id)"""
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY e.ts DESC LIMIT %s", (*vals, a.limit)).fetchall()
    table(rows, ["time", "meter", "severity", "kind", "job", "message"])


def cmd_enqueue(conn, a):
    mid = meter_id_of(conn, a.serial)
    params = {}
    if a.start:
        params["from"] = a.start
    if a.end:
        params["to"] = a.end
    if params and a.kind != "profile":
        raise UsageError("--from / --to only apply to profile jobs")
    job_id = enqueue_job(conn, mid, a.kind, params, "cli", os_user())
    if job_id:
        print(f"job {job_id}: {a.kind} for meter {a.serial} queued now")
    else:
        print(f"a {a.kind} job for meter {a.serial} is already running")


# Display units: the database keeps what the meter reports (Wh, W ...).
DISPLAY_UNITS = {"Wh": ("kWh", 1000), "W": ("kW", 1000), "varh": ("kvarh", 1000), "var": ("kvar", 1000),
                 "VAh": ("kVAh", 1000), "VA": ("kVA", 1000)}


def display_value(value, unit):
    if value is None or unit not in DISPLAY_UNITS:
        return value, unit
    du, div = DISPLAY_UNITS[unit]
    return round(value / div, 6), du


def cmd_readings(conn, a):
    mid = meter_id_of(conn, a.serial)
    rows = conn.execute(
        """SELECT DISTINCT ON (r.obis) r.obis, coalesce(o.name, ''), r.value, r.value_text, r.unit,
                  to_char(r.ts, 'YYYY-MM-DD HH24:MI:SS')
           FROM readings r JOIN meters m USING (meter_id)
           LEFT JOIN model_objects o ON o.model = m.model AND o.obis = r.obis
           WHERE r.meter_id = %s ORDER BY r.obis, r.ts DESC""", (mid,)).fetchall()
    out = []
    for obis, name, value, text, unit, ts in rows:
        v, u = display_value(value, unit)
        out.append((obis, name, text if v is None else v, u or "", ts))
    table(out, ["obis", "name", "value", "unit", "read_at"])
    clk = conn.execute("""SELECT to_char(ts, 'YYYY-MM-DD HH24:MI:SS'), round(drift_s::numeric, 1)
                          FROM clock_checks WHERE meter_id = %s ORDER BY ts DESC LIMIT 1""", (mid,)).fetchone()
    if clk:
        print(f"clock checked {clk[0]}: meter - server = {clk[1]} s")
    lp = conn.execute("""SELECT profile_obis, count(*), to_char(max(ts), 'YYYY-MM-DD HH24:MI')
                         FROM load_profile WHERE meter_id = %s GROUP BY profile_obis""", (mid,)).fetchall()
    for obis, n, last in lp:
        print(f"profile {obis}: {n} rows, last {last}")


def cmd_import_devices(conn, a):
    with open(a.file, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise UsageError("devices.json must be an object {deviceId: {secret, localPort}}")
    for device_id, cfg in data.items():
        check_device_id(device_id)
        check_secret(cfg.get("secret", ""))
        conn.execute("""INSERT INTO devices (device_id, secret, local_port) VALUES (%s, %s, %s)
                        ON CONFLICT (device_id) DO UPDATE SET secret = EXCLUDED.secret,
                          local_port = EXCLUDED.local_port, updated_at = now()""",
                     (device_id, cfg["secret"], cfg.get("localPort")))
    print(f"{len(data)} devices imported")


def cmd_export_devices(conn, a):
    rows = conn.execute("SELECT device_id, secret, local_port FROM devices WHERE enabled ORDER BY device_id").fetchall()
    write_atomic(a.out, json.dumps(devices_json(rows), indent=2) + "\n")
    print(f"{len(rows)} enabled devices written to {a.out}")


def cmd_add_token(conn, a):
    check_name(a.name, "token")
    if conn.execute("SELECT 1 FROM api_tokens WHERE name = %s", (a.name,)).fetchone():
        raise UsageError(f"token {a.name} exists (revoke it and add one with another name)")
    expires = parse_duration(a.expires) if a.expires else None
    token = new_token()
    conn.execute("""INSERT INTO api_tokens (name, role, token_hash, created_by, expires_at)
                    VALUES (%s, %s, %s, %s, now() + %s)""", (a.name, a.role, hash_token(token), os_user(), expires))
    print(f"token {a.name} ({a.role})" + (f", expires in {fmt_duration(expires)}" if expires else ", no expiry"))
    print(f"token: {token}")
    print("shown only now: store it where the API client keeps its secrets")


def cmd_revoke_token(conn, a):
    if conn.execute("UPDATE api_tokens SET revoked_at = now() WHERE name = %s AND revoked_at IS NULL",
                    (a.name,)).rowcount != 1:
        raise UsageError(f"no active token {a.name}")
    print(f"token {a.name} revoked")


def list_tokens(conn):
    rows = conn.execute(
        """SELECT name, role, created_by, to_char(created_at, 'YYYY-MM-DD HH24:MI'),
                  to_char(expires_at, 'YYYY-MM-DD HH24:MI'), to_char(last_used_at, 'YYYY-MM-DD HH24:MI'),
                  CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                       WHEN expires_at <= now() THEN 'expired' ELSE 'active' END
           FROM api_tokens ORDER BY name""").fetchall()
    table(rows, ["token", "role", "created_by", "created", "expires", "last_used", "state"])


def cmd_audit(conn, a):
    where, vals = [], []
    for col, val in (("actor", a.actor), ("action", a.action), ("target", a.target)):
        if val:
            where.append(f"{col} = %s"); vals.append(val)
    rows = conn.execute(
        """SELECT to_char(ts, 'YYYY-MM-DD HH24:MI:SS'), source, actor, action, target,
                  CASE WHEN ok THEN 'ok' ELSE 'refused' END, left(coalesce(details::text, ''), 80)
           FROM audit_log""" + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY ts DESC LIMIT %s", (*vals, a.limit)).fetchall()
    table(rows, ["time", "source", "actor", "action", "target", "result", "details"])


# Commands that change something: an audit_log row in the same transaction, so a
# change and its audit row are committed together. Value: the argument naming the target.
AUDITED = {"init-db": None, "add-device": "id", "set-device": "id", "add-model": "name", "add-meter": "serial",
           "set-meter": "serial", "enqueue": "serial", "add-group": "name", "group-add": "name",
           "group-remove": "name", "add-schedule": "name", "set-schedule": "name", "delete-schedule": "name",
           "trace": "serial", "import-devices": "file", "export-devices": "out", "add-token": "name",
           "revoke-token": "name", "learn-model": "name", "set-object": "model",
           "set-model": "name", "forget-layout": "serial"}
SECRET_ARGS = {"secret", "password"}


def audit_details(a):
    """The command's options without the connection, the target and any secret."""
    target = AUDITED.get(a.cmd)
    out = {}
    for k, v in vars(a).items():
        if k in ("fn", "db", "cmd", target) or v is None or v is False:
            continue
        out[k] = "***" if k in SECRET_ARGS else v
    return out or None


# ---------------- main -------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=os.environ.get("HES_DB"), help="PostgreSQL URL (default $HES_DB)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db").set_defaults(fn=cmd_init_db)

    s = sub.add_parser("add-device"); s.set_defaults(fn=cmd_add_device)
    s.add_argument("id"); s.add_argument("--secret"); s.add_argument("--local-port", type=int)
    s.add_argument("--notes")

    s = sub.add_parser("set-device"); s.set_defaults(fn=cmd_set_device)
    s.add_argument("id"); s.add_argument("--secret")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--local-port", type=int); g.add_argument("--no-local-port", action="store_true")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="enabled", action="store_const", const=True)
    g.add_argument("--disable", dest="enabled", action="store_const", const=False)

    s = sub.add_parser("add-model"); s.set_defaults(fn=cmd_add_model)
    s.add_argument("name"); s.add_argument("--list", required=True)
    s.add_argument("--manufacturer"); s.add_argument("--description")
    s.add_argument("--replace", action="store_true")

    for name, fn in (("add-meter", cmd_add_meter), ("set-meter", cmd_set_meter)):
        s = sub.add_parser(name); s.set_defaults(fn=fn)
        s.add_argument("serial")
        s.add_argument("--model", required=(name == "add-meter"))
        s.add_argument("--device")
        s.add_argument("--client", type=int); s.add_argument("--server", type=int)
        s.add_argument("--auth", choices=["none", "low"]); s.add_argument("--password")
        s.add_argument("--location")
        if name == "set-meter":
            s.add_argument("--no-device", action="store_true")
            g = s.add_mutually_exclusive_group()
            g.add_argument("--enable", dest="enabled", action="store_const", const=True)
            g.add_argument("--disable", dest="enabled", action="store_const", const=False)

    s = sub.add_parser("list"); s.set_defaults(fn=cmd_list)
    s.add_argument("what", choices=["devices", "models", "meters", "objects", "jobs", "groups", "schedules",
                                      "tokens"])
    s.add_argument("--model")
    s.add_argument("--meter", help="jobs: meter serial"); s.add_argument("--status", help="jobs: status")
    s.add_argument("--limit", type=int, default=50, help="jobs: rows (default 50)")

    s = sub.add_parser("enqueue"); s.set_defaults(fn=cmd_enqueue)
    s.add_argument("serial"); s.add_argument("kind", choices=["instant", "profile", "clock", "objects"])
    s.add_argument("--from", dest="start", help="profile range start, ISO time (default: last stored row)")
    s.add_argument("--to", dest="end", help="profile range end, ISO time (default: now)")

    s = sub.add_parser("objects"); s.set_defaults(fn=cmd_objects)
    s.add_argument("serial")
    s.add_argument("--class", dest="class_id", type=int, help="only this interface class (e.g. 7)")
    s.add_argument("--diff", action="store_true", help="only objects that differ from the model")

    s = sub.add_parser("learn-model"); s.set_defaults(fn=cmd_learn_model)
    s.add_argument("name"); s.add_argument("--from-meter", required=True, metavar="SERIAL")
    s.add_argument("--manufacturer"); s.add_argument("--description")
    s.add_argument("--prune", action="store_true", help="remove model objects the meter does not have")

    s = sub.add_parser("set-object"); s.set_defaults(fn=cmd_set_object)
    s.add_argument("model"); s.add_argument("obis")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="enabled", action="store_const", const=True)
    g.add_argument("--disable", dest="enabled", action="store_const", const=False)
    s.add_argument("--name", dest="label", help="display name")

    s = sub.add_parser("set-model"); s.set_defaults(fn=cmd_set_model)
    s.add_argument("name")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--instant-profile", metavar="OBIS", help="read instant values through this profile")
    g.add_argument("--no-instant-profile", action="store_true", help="read instant values register by register")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--scaler-profile", metavar="OBIS", help="scalers of the instant profile's columns")
    g.add_argument("--no-scaler-profile", action="store_true")
    s.add_argument("--manufacturer"); s.add_argument("--description")

    s = sub.add_parser("forget-layout"); s.set_defaults(fn=cmd_forget_layout)
    s.add_argument("serial")

    s = sub.add_parser("readings"); s.set_defaults(fn=cmd_readings)
    s.add_argument("serial")

    s = sub.add_parser("add-group"); s.set_defaults(fn=cmd_add_group)
    s.add_argument("name"); s.add_argument("--description")
    for name in ("group-add", "group-remove"):
        s = sub.add_parser(name); s.set_defaults(fn=cmd_group_members)
        s.add_argument("name"); s.add_argument("serials", nargs="+", metavar="SERIAL")

    for name, fn in (("add-schedule", cmd_add_schedule), ("set-schedule", cmd_set_schedule)):
        s = sub.add_parser(name); s.set_defaults(fn=fn)
        s.add_argument("name")
        s.add_argument("--kind", choices=["instant", "profile", "clock"], required=(name == "add-schedule"))
        s.add_argument("--every", required=(name == "add-schedule"), help="30s, 15m, 4h, 1d")
        g = s.add_mutually_exclusive_group()
        g.add_argument("--at", help="HH:MM, meter time zone: fixed slots at, at+every, ...")
        if name == "set-schedule":
            g.add_argument("--no-at", action="store_true", help="back to 'every after the last job'")
        s.add_argument("--spread", help="fixed slots only: meters spread over this (e.g. 3h)")
        g = s.add_mutually_exclusive_group()
        g.add_argument("--group"); g.add_argument("--meter", help="meter serial")
        if name == "set-schedule":
            g.add_argument("--all", action="store_true", help="target all meters")
        s.add_argument("--priority", type=int)
        g = s.add_mutually_exclusive_group()
        if name == "set-schedule":
            g.add_argument("--enable", dest="enabled", action="store_const", const=True)
        g.add_argument("--disable", dest="enabled", action="store_const", const=False)

    s = sub.add_parser("delete-schedule"); s.set_defaults(fn=cmd_delete_schedule)
    s.add_argument("name")

    s = sub.add_parser("trace"); s.set_defaults(fn=cmd_trace)
    s.add_argument("serial")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--hours", type=float, help=f"hours to trace (max {MAX_TRACE_HOURS})")
    g.add_argument("--off", action="store_true")

    s = sub.add_parser("traces"); s.set_defaults(fn=cmd_traces)
    s.add_argument("serial")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--visit", help="'last' (default) or a visit id from --visits")
    g.add_argument("--visits", action="store_true", help="list the traced sessions")
    s.add_argument("--limit", type=int, default=200, help="frames / sessions shown (200)")
    s.add_argument("--full", action="store_true", help="whole frames, not the first 32 bytes")

    s = sub.add_parser("status"); s.set_defaults(fn=cmd_status)
    s.add_argument("--problems", action="store_true", help="offline / unknown link, error or partial read only")

    s = sub.add_parser("events"); s.set_defaults(fn=cmd_events)
    s.add_argument("serial", nargs="?"); s.add_argument("--kind")
    s.add_argument("--severity", choices=["info", "warning", "error"])
    s.add_argument("--limit", type=int, default=50, help="rows (default 50)")

    s = sub.add_parser("import-devices"); s.set_defaults(fn=cmd_import_devices)
    s.add_argument("file")

    s = sub.add_parser("export-devices"); s.set_defaults(fn=cmd_export_devices)
    s.add_argument("--out", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                 "devices.json"))

    s = sub.add_parser("add-token"); s.set_defaults(fn=cmd_add_token)
    s.add_argument("name"); s.add_argument("--role", choices=ROLES, required=True)
    s.add_argument("--expires", help="lifetime, e.g. 90d (default: no expiry)")
    s = sub.add_parser("revoke-token"); s.set_defaults(fn=cmd_revoke_token)
    s.add_argument("name")

    s = sub.add_parser("audit"); s.set_defaults(fn=cmd_audit)
    s.add_argument("--actor"); s.add_argument("--action", help="command / API action, e.g. enqueue")
    s.add_argument("--target", help="meter serial, group, schedule, device or token")
    s.add_argument("--limit", type=int, default=50, help="rows (default 50)")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        with connect(a.db) as conn:   # one transaction; commits on success
            a.fn(conn, a)
            if a.cmd in AUDITED:
                target = AUDITED[a.cmd]
                audit(conn, os_user(), "cli", a.cmd, getattr(a, target) if target else None, audit_details(a))
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # psycopg errors: constraint violations etc.
        if type(e).__module__.startswith("psycopg"):
            print(f"database error: {str(e).strip()}", file=sys.stderr)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
