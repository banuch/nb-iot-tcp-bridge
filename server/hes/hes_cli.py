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
  list devices|models|meters|objects|jobs [--model NAME] [--meter SERIAL] [--status S]
  enqueue SERIAL instant|profile|clock [--from T --to T]
                                             read a meter now (the HES service runs it)
  readings SERIAL                            latest value per object (Wh -> kWh, W -> kW),
                                             last clock drift, profile row counts
  status [--problems]                        per meter: online, last read, last error
                                             (--problems: offline, error or partial only)
  events [SERIAL] [--kind K] [--severity S] [--limit 50]
                                             meter event log, newest first
  import-devices devices.json                add / update boards from a broker devices.json
  export-devices [--out devices.json]        write the broker's devices.json (enabled
                                             boards only, atomic); the broker reloads it

The broker stays database-free: it reads devices.json and reloads it when the
file changes, so the DB can be down without dropping meters.
"""
import argparse
import getpass
import json
import os
import re
import secrets
import sys
import tempfile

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
    if a.what == "devices":
        rows = conn.execute("""SELECT d.device_id, d.enabled, d.local_port, m.serial, d.notes
                               FROM devices d LEFT JOIN meters m USING (device_id)
                               ORDER BY d.device_id""").fetchall()
        table(rows, ["device", "enabled", "legacy_port", "meter", "notes"])
    elif a.what == "models":
        rows = conn.execute("""SELECT mm.model, mm.manufacturer,
                                      count(o.obis) FILTER (WHERE o.enabled), count(o.obis),
                                      (SELECT count(*) FROM meters m WHERE m.model = mm.model)
                               FROM meter_models mm LEFT JOIN model_objects o USING (model)
                               GROUP BY mm.model, mm.manufacturer ORDER BY mm.model""").fetchall()
        table(rows, ["model", "manufacturer", "enabled_objects", "objects", "meters"])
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


def os_user():
    try:
        return getpass.getuser()
    except Exception:       # no user name in the environment (some containers)
        return None


def cmd_status(conn, a):
    rows = conn.execute(
        """SELECT serial, device_id,
                  CASE online WHEN true THEN 'online' WHEN false THEN 'offline' ELSE '?' END,
                  to_char(last_seen_at, 'YYYY-MM-DD HH24:MI'), read_status,
                  to_char(last_read_at, 'YYYY-MM-DD HH24:MI'), to_char(last_error_at, 'YYYY-MM-DD HH24:MI'),
                  left(coalesce(last_error, ''), 60)
           FROM meters WHERE enabled"""
        + (" AND (online IS NOT TRUE OR read_status IN ('error', 'partial'))" if a.problems else "")
        + " ORDER BY serial").fetchall()
    table(rows, ["meter", "device", "link", "seen", "read", "last_read", "last_error_at", "last_error"])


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
    row = conn.execute(
        """INSERT INTO jobs (meter_id, kind, params, priority, source, requested_by)
           VALUES (%s, %s, %s, 1, 'cli', %s)
           ON CONFLICT (meter_id, kind) WHERE status IN ('queued', 'running')
           DO UPDATE SET due_at = now(), priority = 1, params = EXCLUDED.params,
                         source = EXCLUDED.source, requested_by = EXCLUDED.requested_by
             WHERE jobs.status = 'queued'
           RETURNING job_id""", (mid, a.kind, json.dumps(params), os_user())).fetchone()
    if row:
        print(f"job {row[0]}: {a.kind} for meter {a.serial} queued now")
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
    s.add_argument("what", choices=["devices", "models", "meters", "objects", "jobs"]); s.add_argument("--model")
    s.add_argument("--meter", help="jobs: meter serial"); s.add_argument("--status", help="jobs: status")
    s.add_argument("--limit", type=int, default=50, help="jobs: rows (default 50)")

    s = sub.add_parser("enqueue"); s.set_defaults(fn=cmd_enqueue)
    s.add_argument("serial"); s.add_argument("kind", choices=["instant", "profile", "clock"])
    s.add_argument("--from", dest="start", help="profile range start, ISO time (default: last stored row)")
    s.add_argument("--to", dest="end", help="profile range end, ISO time (default: now)")

    s = sub.add_parser("readings"); s.set_defaults(fn=cmd_readings)
    s.add_argument("serial")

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
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        with connect(a.db) as conn:   # one transaction; commits on success
            a.fn(conn, a)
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
