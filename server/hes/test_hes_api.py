#!/usr/bin/env python3
"""Tests for hes_api.py (FastAPI TestClient against a scratch database).

  HES_TEST_DB=postgresql://postgres:test@127.0.0.1:55432/hes_test python hes/test_hes_api.py

HES_TEST_DB must point to an EMPTY scratch database: its tables are dropped.
Needs fastapi, psycopg_pool and httpx (pip install -r hes/requirements.txt httpx).
"""
import contextlib
import csv
import io
import json
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DB = os.environ.get("HES_TEST_DB")
if not DB:
    print("SKIP  HES API test (set HES_TEST_DB to an empty scratch database)")
    sys.exit(0)

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import hes_api  # noqa: E402
import hes_cli  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or detail == "" else f"   -> {detail}"))


def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hes_cli.main(["--db", DB, *argv])
    assert code == 0, (argv, err.getvalue())
    return out.getvalue()


def token(name, role):
    return cli("add-token", name, "--role", role).split("token: ")[1].split()[0]


def q(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


with psycopg.connect(DB, autocommit=True) as c:
    for t in ("meter_log_state", "meter_tariff", "obis_names", "meter_nameplate", "meter_log", "event_codes", "billing_current", "meter_scalers", "meter_profile_columns", "meter_objects", "audit_log", "user_sessions", "users", "api_tokens", "meter_traces", "meter_group_members", "jobs", "schedules", "meter_groups",
              "meter_events", "clock_checks", "load_profile", "readings", "meter_leases", "meters", "model_objects", "meter_models",
              "devices", "schema_meta"):
        c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")

cli("init-db")
with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "obis.json")
    with open(p, "w") as f:
        json.dump([{"obis": "1.0.1.8.0.255", "class": 3, "name": "kWh import"},
                   {"obis": "1.0.32.7.0.255", "class": 3, "name": "Voltage L1"},
                   {"obis": "0.0.1.0.0.255", "class": 8, "name": "Clock"}], f)
    cli("add-model", "M", "--list", p)
cli("add-device", "DEV1", "--secret", "dev1-secret")
cli("add-meter", "A1", "--model", "M", "--device", "DEV1", "--password", "SuperSecretPw")
cli("add-meter", "B2", "--model", "M")
cli("add-group", "pilot")
cli("group-add", "pilot", "A1")

VIEW, OPER, ADMIN = token("grafana", "viewer"), token("ops", "operator"), token("boss", "admin")
REVOKED, EXPIRED = token("old", "viewer"), token("late", "viewer")
cli("revoke-token", "old")

with psycopg.connect(DB, autocommit=True) as c:
    c.execute("UPDATE api_tokens SET expires_at = now() - interval '1 minute' WHERE name = 'late'")
    a1 = q(c, "SELECT meter_id FROM meters WHERE serial = 'A1'")[0][0]
    b2 = q(c, "SELECT meter_id FROM meters WHERE serial = 'B2'")[0][0]
    c.execute("UPDATE meters SET online = true, read_status = 'ok' WHERE meter_id = %s", (a1,))
    c.execute("UPDATE meters SET online = false, read_status = 'error', last_error = 'offline' WHERE meter_id = %s",
              (b2,))
    # 5 reads x 2 objects, 10 minutes apart, the last at 2026-12-01 12:00 +05:30
    for i in range(5):
        for obis, v, u in (("1.0.1.8.0.255", 1000.0 + i, "Wh"), ("1.0.32.7.0.255", 230.0 + i, "V")):
            c.execute("""INSERT INTO readings (ts, meter_id, obis, value, unit)
                         VALUES (timestamptz '2026-12-01 12:00+05:30' - %s * interval '10 minutes', %s, %s, %s, %s)""",
                      (i, a1, obis, v, u))
    c.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units)
                 VALUES ('2026-12-01 00:15+05:30', %s, '1.0.99.1.0.255', '{"1.0.1.29.0.255": 120}',
                         '{"1.0.1.29.0.255": "Wh"}')""", (a1,))
    c.execute("INSERT INTO clock_checks (ts, meter_id, meter_time, drift_s) VALUES (now(), %s, now(), -12.5)", (a1,))
    # three events in one transaction share their ts: paging must still return each once
    with c.transaction():
        for kind in ("busy", "link_error", "job_failed"):
            c.execute("INSERT INTO meter_events (meter_id, kind, severity, message) VALUES (%s, %s, 'warning', 'x')",
                      (b2, kind))
    visit = uuid.uuid4()
    base = q(c, "SELECT now() - interval '1 minute'")[0][0]
    for seq, (ms, d, frame) in enumerate(((0, "tx", "7ea00a"), (5100, "rx", "7ea01b"), (5300, "tx", "7ea00c"))):
        c.execute("""INSERT INTO meter_traces (ts, meter_id, visit_id, seq, dir, frame)
                     VALUES (%s + %s * interval '1 millisecond', %s, %s, %s, %s, %s)""",
                  (base, ms, a1, visit, seq, d, bytes.fromhex(frame)))

H = lambda t: {"Authorization": f"Bearer {t}"}  # noqa: E731


def all_pages(client, url, tok, **params):
    items, cursor, pages = [], None, 0
    while True:
        r = client.get(url, headers=H(tok), params={**params, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        body = r.json()
        items += body["items"]
        pages += 1
        cursor = body["next"]
        if not cursor:
            return items, pages


def audit_rows(conn, action=None):
    sql = "SELECT actor, source, action, target, ok, details FROM audit_log WHERE source = 'api'"
    return q(conn, sql + (" AND action = %s" if action else "") + " ORDER BY ts", *([action] if action else []))


DEVFILE = os.path.join(tempfile.mkdtemp(), "devices.json")
app = hes_api.create_app(DB, tz="Asia/Kolkata", devices_file=DEVFILE)
with TestClient(app) as client, psycopg.connect(DB, autocommit=True) as conn:
    # ---------------------------------------------------------------- auth
    r = client.get("/health")
    check("health: no token needed, schema 22", r.status_code == 200 and r.json() == {"ok": True, "schema": 22}, r.text)
    r = client.get("/meters")
    check("no token: 401 with WWW-Authenticate", r.status_code == 401 and r.headers.get("www-authenticate") == "Bearer")
    check("wrong token: 401", client.get("/meters", headers=H("hes_nope")).status_code == 401)
    check("revoked token: 401", client.get("/meters", headers=H(REVOKED)).status_code == 401)
    check("expired token: 401", client.get("/meters", headers=H(EXPIRED)).status_code == 401)
    check("basic auth scheme: 401",
          client.get("/meters", headers={"Authorization": "Basic Z3Vlc3Q6Z3Vlc3Q="}).status_code == 401)

    # ---------------------------------------------------------------- viewer reads
    r = client.get("/meters", headers=H(VIEW))
    body = r.json()
    check("viewer lists meters by serial", r.status_code == 200 and [m["serial"] for m in body["items"]] == ["A1", "B2"]
          and body["next"] is None, r.text)
    check("meter list never carries the LLS password, only password_set",
          "SuperSecretPw" not in r.text and all("password" not in m for m in body["items"])
          and body["items"][0]["password_set"] is True and body["items"][1]["password_set"] is False)
    check("last_used_at set on use",
          q(conn, "SELECT last_used_at IS NOT NULL FROM api_tokens WHERE name = 'grafana'")[0][0])
    a = body["items"][0]
    check("meter: status, drift and times with the +05:30 offset",
          a["online"] is True and a["read_status"] == "ok" and a["clock_drift_s"] == -12.5
          and a["clock_checked_at"].endswith("+05:30"), a)
    r = client.get("/meters", headers=H(VIEW), params={"problems": "true"})
    check("?problems=true: offline / error meters only", [m["serial"] for m in r.json()["items"]] == ["B2"], r.text)
    r = client.get("/meters", headers=H(VIEW), params={"group": "pilot"})
    check("?group=pilot", [m["serial"] for m in r.json()["items"]] == ["A1"], r.text)
    r = client.get("/meters/A1", headers=H(VIEW))
    m = r.json()
    check("meter detail: groups and latest reading per object",
          r.status_code == 200 and m["groups"] == ["pilot"]
          and {x["obis"]: x["value"] for x in m["latest_readings"]} == {"1.0.1.8.0.255": 1000.0, "1.0.32.7.0.255": 230.0}
          and m["latest_readings"][0]["name"] == "Active energy import", r.text)
    check("unknown meter: 404", client.get("/meters/NOPE", headers=H(VIEW)).status_code == 404)

    r = client.get("/meters/A1/readings", headers=H(VIEW))
    items = r.json()["items"]
    check("readings: newest first, all 10", len(items) == 10 and items[0]["ts"] == "2026-12-01T12:00:00+05:30"
          and items[0]["unit"] in ("Wh", "V"), items[:2])
    pages_items, pages = all_pages(client, "/meters/A1/readings", VIEW, limit=3)
    check("readings: paging with limit 3 gives 4 pages, every row once",
          pages == 4 and len(pages_items) == 10
          and len({(i["ts"], i["obis"]) for i in pages_items}) == 10, (pages, len(pages_items)))
    r = client.get("/meters/A1/readings", headers=H(VIEW),
                   params={"from": "2026-12-01T11:30:00", "to": "2026-12-01T12:00:00", "obis": "1.0.1.8.0.255"})
    check("readings: from/to without offset taken in --tz, obis filter",
          [i["value"] for i in r.json()["items"]] == [1001.0, 1002.0, 1003.0], r.text)
    r = client.get("/meters/A1/readings", headers=H(VIEW), params={"obis": ["1.0.1.8.0.255", "1.0.32.7.0.255"],
                                                                   "from": "2026-12-01T06:30:00Z"})
    check("readings: several obis, from with Z offset", len(r.json()["items"]) == 2, r.text)

    r = client.get("/meters/A1/readings", headers=H(VIEW), params={"format": "csv"})
    rows = list(csv.reader(io.StringIO(r.text)))
    check("csv: text/csv attachment, header + 10 rows",
          r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
          and "attachment" in r.headers.get("content-disposition", "")
          and rows[0] == ["ts", "obis", "name", "value", "value_text", "unit"] and len(rows) == 11, r.text[:300])
    exp = app.state.exports
    held = [exp.acquire(blocking=False), exp.acquire(blocking=False)]
    r = client.get("/meters/A1/readings", headers=H(VIEW), params={"format": "csv"})
    check("csv: both export places taken -> 429 with Retry-After", held == [True, True] and r.status_code == 429
          and r.headers.get("retry-after") == "30", (held, r.status_code, r.text))
    exp.release()
    exp.release()
    r1 = client.get("/meters/A1/readings", headers=H(VIEW), params={"format": "csv"})
    r2 = client.get("/meters/A1/load-profile", headers=H(VIEW), params={"format": "csv"})
    check("csv: places given back after each export", r1.status_code == r2.status_code == 200
          and exp.acquire(blocking=False) and exp.acquire(blocking=False), (r1.status_code, r2.status_code))
    exp.release()
    exp.release()
    with app.state.pool.connection() as c:
        st = c.execute("SHOW statement_timeout").fetchone()[0]
    check("pool connections carry the 30 s statement timeout", st == "30s", st)
    with TestClient(hes_api.create_app(DB, tz="Asia/Kolkata", statement_timeout_s=0.001)) as slow:
        r = slow.get("/meters", headers=H(VIEW), params={"values": "true", "sort": "serial"})
    check("statement timeout reached: 503, query stopped", r.status_code == 503 and "too long" in r.text, r.text)
    check("json limit over 10000: 400", client.get("/meters/A1/readings", headers=H(VIEW),
                                                   params={"limit": 20000}).status_code == 400)
    check("csv may go past 10000", client.get("/meters/A1/readings", headers=H(VIEW),
                                              params={"limit": 20000, "format": "csv"}).status_code == 200)
    check("bad cursor: 400", client.get("/meters/A1/readings", headers=H(VIEW),
                                        params={"cursor": "garbage"}).status_code == 400)
    check("bad format: 422", client.get("/meters", headers=H(VIEW), params={"format": "xml"}).status_code == 422)

    r = client.get("/meters/A1/load-profile", headers=H(VIEW))
    lp = r.json()["items"]
    check("load profile: channels as an object", len(lp) == 1 and lp[0]["vals"] == {"1.0.1.29.0.255": 120}, r.text)
    r = client.get("/meters/A1/load-profile", headers=H(VIEW), params={"format": "csv"})
    check("load profile csv: channels as JSON text", '"{""1.0.1.29.0.255"":120}"' in r.text, r.text)
    r = client.get("/meters/A1/clock", headers=H(VIEW))
    check("clock checks", r.json()["items"][0]["drift_s"] == -12.5, r.text)

    ev, pages = all_pages(client, "/events", VIEW, serial="B2", limit=1)
    check("events with the same ts: limit 1 pages through all 3 once",
          pages == 3 and sorted(e["kind"] for e in ev) == ["busy", "job_failed", "link_error"], ev)
    r = client.get("/events", headers=H(VIEW), params={"kind": "busy"})
    check("events ?kind=", [e["kind"] for e in r.json()["items"]] == ["busy"], r.text)
    r = client.get("/groups", headers=H(VIEW))
    check("groups with meter counts", r.json()["items"][0]["name"] == "pilot" and r.json()["items"][0]["meters"] == 1,
          r.text)
    r = client.get("/groups/pilot/meters", headers=H(VIEW))
    check("group members", [m["serial"] for m in r.json()["items"]] == ["A1"], r.text)
    check("unknown group: 404", client.get("/groups/nope/meters", headers=H(VIEW)).status_code == 404)
    r = client.get("/schedules", headers=H(VIEW))
    s = {x["name"]: x for x in r.json()["items"]}
    check("schedules: durations and time as text",
          s["instant-4h"]["every"] == "4h" and s["instant-4h"]["at"] is None
          and s["profile-daily"]["at"] == "00:30" and s["profile-daily"]["spread"] == "3h", r.text)

    # ---------------------------------------------------------------- models and object lists
    r = client.get("/models", headers=H(VIEW))
    mm = r.json()["items"]
    check("models with object and meter counts",
          r.status_code == 200 and mm[0]["model"] == "M" and mm[0]["objects"] == 3 and mm[0]["meters"] == 2
          and "instant_profile" in mm[0] and mm[0]["instant_profile"] is None, r.text)
    r = client.get("/models/M/objects", headers=H(VIEW))
    check("model objects in list order", [o["obis"] for o in r.json()["items"]]
          == ["1.0.1.8.0.255", "1.0.32.7.0.255", "0.0.1.0.0.255"], r.text)
    check("unknown model: 404", client.get("/models/NOPE/objects", headers=H(VIEW)).status_code == 404)
    check("no object list yet: 404", client.get("/meters/A1/objects", headers=H(VIEW)).status_code == 404)
    for obis, cls in (("0.0.40.0.0.255", 15), ("1.0.1.8.0.255", 3), ("1.0.32.7.0.255", 4), ("1.0.31.7.0.255", 3)):
        conn.execute("INSERT INTO meter_objects (meter_id, obis, class_id) VALUES (%s, %s, %s)", (a1, obis, cls))
    conn.execute("UPDATE meters SET objects_read_at = now() WHERE meter_id = %s", (a1,))
    r = client.get("/meters/A1/objects", headers=H(VIEW))
    st = {o["obis"]: o["status"] for o in r.json()["items"]}
    check("meter objects: status per OBIS, in OBIS order",
          st == {"0.0.1.0.0.255": "model_only", "0.0.40.0.0.255": "unreadable", "1.0.1.8.0.255": "same",
                 "1.0.31.7.0.255": "meter_only", "1.0.32.7.0.255": "class_differs"}
          and list(st) == ["0.0.1.0.0.255", "0.0.40.0.0.255", "1.0.1.8.0.255", "1.0.31.7.0.255", "1.0.32.7.0.255"],
          r.text)
    r = client.get("/meters/A1/objects", headers=H(VIEW), params={"diff": "true"})
    check("meter objects ?diff=true", sorted(o["status"] for o in r.json()["items"])
          == ["class_differs", "meter_only", "model_only"], r.text)
    r = client.get("/meters/A1/objects", headers=H(VIEW), params={"format": "csv", "class_id": 3})
    check("meter objects csv, ?class_id=3", r.text.splitlines()[0].startswith("obis,meter_class")
          and len(r.text.splitlines()) == 4, r.text)

    # ---------------------------------------------------------------- roles
    r = client.post("/meters/A1/jobs", headers=H(VIEW), json={"kind": "instant"})
    check("viewer cannot queue a read: 403", r.status_code == 403, r.text)
    refused = audit_rows(conn, "enqueue")
    check("refused role is audited (ok = false, actor = token name)",
          len(refused) == 1 and refused[0][0] == "grafana" and refused[0][3] == "A1" and refused[0][4] is False,
          refused)
    check("viewer cannot read traces: 403", client.get("/meters/A1/traces", headers=H(VIEW)).status_code == 403)
    check("operator cannot read the audit log: 403", client.get("/audit", headers=H(OPER)).status_code == 403)

    # ---------------------------------------------------------------- operator actions
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "instant"})
    job = r.json().get("job_id")
    check("operator queues an instant read: 202 with job id", r.status_code == 202 and job, r.text)
    jr = q(conn, "SELECT source, requested_by, status, priority FROM jobs WHERE job_id = %s", job)
    check("job: source api, requested_by token name, priority 10 (interactive)", jr == [("api", "ops", "queued", 10)], jr)
    r2 = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "instant"})
    check("queued again: same job moved to now, no duplicate", r2.status_code == 202 and r2.json()["job_id"] == job
          and q(conn, "SELECT count(*) FROM jobs WHERE meter_id = %s AND kind = 'instant'", a1)[0][0] == 1, r2.text)
    conn.execute("UPDATE jobs SET status = 'running' WHERE job_id = %s", (job,))
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "instant"})
    check("read already running: 409", r.status_code == 409, r.text)
    r = client.post("/meters/A1/jobs", headers=H(OPER),
                    json={"kind": "profile", "from": "2026-11-30T00:00:00", "to": "2026-12-01T00:00:00+05:30"})
    pj = r.json().get("job_id")
    params = q(conn, "SELECT params FROM jobs WHERE job_id = %s", pj)[0][0] if pj else None
    check("profile read with range: times stored with offset",
          r.status_code == 202 and params == {"from": "2026-11-30T00:00:00+05:30", "to": "2026-12-01T00:00:00+05:30"},
          (r.text, params))
    check("from/to on an instant read: 400", client.post("/meters/A1/jobs", headers=H(OPER),
          json={"kind": "instant", "from": "2026-11-30T00:00:00"}).status_code == 400)
    check("bad kind: 400", client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "learn"}).status_code == 400)
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "objects"})
    check("objects read can be queued", r.status_code == 202 and r.json()["kind"] == "objects", r.text)
    check("unknown meter: 404", client.post("/meters/NOPE/jobs", headers=H(OPER),
                                            json={"kind": "instant"}).status_code == 404)
    en = audit_rows(conn, "enqueue")
    oks = [(x[0], x[4]) for x in en]
    check("enqueue audit: 4 done, 5 refused (role, running, range, kind, meter)",
          oks.count(("ops", True)) == 4 and [x[4] for x in en].count(False) == 5
          and en[1][5].get("job_id") == job, en)

    r = client.post("/meters/A1/trace", headers=H(OPER), json={"hours": 2})
    until = r.json().get("trace_until")
    check("trace on for 2 h", r.status_code == 200 and until and until.endswith("+05:30")
          and q(conn, "SELECT trace_until > now() + interval '119 minutes' FROM meters WHERE meter_id = %s", a1)[0][0],
          r.text)
    check("trace over 72 h: 400", client.post("/meters/A1/trace", headers=H(OPER), json={"hours": 100}).status_code == 400)
    check("trace with neither hours nor off: 400",
          client.post("/meters/A1/trace", headers=H(OPER), json={}).status_code == 400)
    r = client.post("/meters/A1/trace", headers=H(OPER), json={"off": True})
    check("trace off", r.status_code == 200 and r.json()["trace_until"] is None
          and q(conn, "SELECT trace_until FROM meters WHERE meter_id = %s", a1)[0][0] is None, r.text)
    tr = audit_rows(conn, "trace")
    check("trace audit: 2 done, 2 refused", [x[4] for x in tr] == [True, False, False, True], tr)

    r = client.get("/meters/A1/traces", headers=H(OPER))
    v = r.json()["items"]
    check("trace visits", len(v) == 1 and v[0]["visit_id"] == str(visit) and v[0]["frames"] == 3 and v[0]["tx"] == 2,
          r.text)
    r = client.get("/meters/A1/traces/last", headers=H(OPER))
    fr = r.json()["items"]
    check("trace frames: hex, ms since previous",
          [f["frame"] for f in fr] == ["7ea00a", "7ea01b", "7ea00c"]
          and [f["ms_since_previous"] for f in fr] == [None, 5100, 200], r.text)
    fr2, pages = all_pages(client, f"/meters/A1/traces/{visit}", OPER, limit=2)
    check("trace frames paged: ms kept across the page boundary",
          pages == 2 and [f["ms_since_previous"] for f in fr2] == [None, 5100, 200], fr2)
    check("bad visit id: 400", client.get("/meters/A1/traces/xyz", headers=H(OPER)).status_code == 400)

    # ---------------------------------------------------------------- admin
    r = client.get("/audit", headers=H(ADMIN), params={"source": "api", "ok": "false"})
    au = r.json()["items"]
    check("admin reads the audit log, filtered", r.status_code == 200 and len(au) == 7
          and all(x["ok"] is False for x in au), r.text[:300])
    r = client.get("/audit", headers=H(ADMIN), params={"source": "cli", "action": "add-token", "format": "csv"})
    rows = list(csv.reader(io.StringIO(r.text)))
    check("audit csv: CLI token creations", rows[0][:5] == ["ts", "source", "actor", "action", "target"]
          and len(rows) == 6, rows)
    check("no token value anywhere in the audit log",
          not any(t in json.dumps([list(map(str, x)) for x in q(conn, "SELECT * FROM audit_log")])
                  for t in (VIEW, OPER, ADMIN)))

    # ---------------------------------------------------------------- configuration: meters (operator)
    def call(method, url, tok, body=None):
        return client.request(method, url, headers=H(tok), json=body)

    r = call("POST", "/meters", VIEW, {"serial": "C3", "model": "M"})
    check("viewer cannot add a meter: 403, audited",
          r.status_code == 403 and audit_rows(conn, "add-meter")[-1][4] is False, r.text)
    r = call("POST", "/meters", OPER, {"serial": "C3", "model": "M", "password": "pw-c3-secret", "location": "Pole 1"})
    m = r.json()
    check("operator adds a meter: 201, defaults, password_set, no password back",
          r.status_code == 201 and m["serial"] == "C3" and m["client_sap"] == 32 and m["server_addr"] == 1
          and m["auth"] == "low" and m["password_set"] is True and m["location"] == "Pole 1"
          and "pw-c3-secret" not in r.text, r.text)
    au = audit_rows(conn, "add-meter")[-1]
    check("add-meter audited: actor, target, password as ***",
          au[0] == "ops" and au[3] == "C3" and au[4] is True and au[5]["password"] == "***", au)
    r = call("POST", "/meters", OPER, {"serial": "C3", "model": "M"})
    check("duplicate serial: 409, plain message", r.status_code == 409 and r.json()["detail"] == "meter C3 exists", r.text)
    r = call("POST", "/meters", OPER, {"serial": "D4", "model": "NOPE"})
    check("unknown model: 400 naming it", r.status_code == 400 and r.json()["detail"] == "no model NOPE", r.text)
    check("bad auth: 400", call("POST", "/meters", OPER, {"serial": "D4", "model": "M", "auth": "hls"}).status_code == 400)
    check("bad serial: 400", call("POST", "/meters", OPER, {"serial": "bad serial", "model": "M"}).status_code == 400)
    check("refused adds are audited", [x[4] for x in audit_rows(conn, "add-meter")].count(False) == 5)

    r = call("PATCH", "/meters/C3", OPER, {"location": "Pole 7", "enabled": False, "auth": "none"})
    m = r.json()
    check("PATCH changes only the fields sent",
          r.status_code == 200 and m["location"] == "Pole 7" and m["enabled"] is False and m["auth"] == "none"
          and m["password_set"] is True and m["model"] == "M", r.text)
    check("PATCH with nothing to change: 400", call("PATCH", "/meters/C3", OPER, {}).status_code == 400)
    check("PATCH unknown meter: 404", call("PATCH", "/meters/NOPE", OPER, {"location": "x"}).status_code == 404)
    r = call("PATCH", "/meters/A1", OPER, {"device_id": None})
    check("device_id null takes the meter off its board", r.status_code == 200 and r.json()["device_id"] is None, r.text)
    r = call("PATCH", "/meters/C3", OPER, {"device_id": "DEV1"})
    check("meter onto the now free board", r.status_code == 200 and r.json()["device_id"] == "DEV1", r.text)
    r = call("PATCH", "/meters/A1", OPER, {"device_id": "DEV1"})
    check("board already used by another meter: 409", r.status_code == 409, r.text)
    call("PATCH", "/meters/C3", OPER, {"device_id": None})
    call("PATCH", "/meters/A1", OPER, {"device_id": "DEV1"})
    conn.execute("INSERT INTO meter_scalers (meter_id, obis, scaler, unit) VALUES (%s, '1.0.1.8.0.255', 1, 30)", (a1,))
    r = call("POST", "/meters/A1/forget-layout", OPER)
    check("forget-layout drops cached scalers", r.status_code == 200 and r.json()["scalers"] == 1, r.text)

    # ---------------------------------------------------------------- configuration: groups (operator)
    r = call("POST", "/groups", OPER, {"name": "east", "description": "east feeder"})
    check("add group: 201", r.status_code == 201 and r.json()["name"] == "east" and r.json()["meters"] == 0, r.text)
    check("duplicate group: 409", call("POST", "/groups", OPER, {"name": "east"}).status_code == 409)
    check("bad group name: 400", call("POST", "/groups", OPER, {"name": "a b"}).status_code == 400)
    r = call("POST", "/groups/east/meters", OPER, {"serials": ["A1", "C3"]})
    check("group-add two meters", r.status_code == 200 and r.json() == {"group": "east", "added": 2, "meters": 2},
          r.text)
    r = call("POST", "/groups/east/meters", OPER, {"serials": ["A1"]})
    check("group-add again: none added", r.json()["added"] == 0, r.text)
    r = call("POST", "/groups/east/meters", OPER, {"serials": ["B2", "NOPE"]})
    check("unknown serial: 404 and nothing added (one transaction)",
          r.status_code == 404 and client.get("/groups/east/meters", headers=H(VIEW)).json()["items"].__len__() == 2,
          r.text)
    r = call("DELETE", "/groups/east/meters", OPER, {"serials": ["C3"]})
    check("group-remove", r.status_code == 200 and r.json() == {"group": "east", "removed": 1, "meters": 1}, r.text)
    check("unknown group: 404", call("POST", "/groups/west/meters", OPER, {"serials": ["A1"]}).status_code == 404)

    # ---------------------------------------------------------------- configuration: schedules (operator)
    r = call("POST", "/schedules", OPER, {"name": "east-clock", "kind": "clock", "every": "1d", "at": "02:00",
                                          "spread": "1h", "group": "east"})
    sc = r.json()
    check("add schedule: fixed slots for a group",
          r.status_code == 201 and sc["every"] == "1d" and sc["at"] == "02:00" and sc["spread"] == "1h"
          and sc["group"] == "east" and sc["meter"] is None and sc["enabled"] is True, r.text)
    check("duplicate schedule: 409", call("POST", "/schedules", OPER, {"name": "east-clock", "kind": "clock",
                                                                     "every": "1d"}).status_code == 409)
    bad = [{"kind": "clock", "every": "30s"}, {"kind": "clock", "every": "1h", "spread": "5m"},
           {"kind": "learn", "every": "1h"}, {"kind": "clock", "every": "1h", "group": "east", "meter": "A1"},
           {"kind": "clock", "every": "4x"}, {"kind": "clock", "every": "1h", "at": "25:00"}]
    codes = [call("POST", "/schedules", OPER, {"name": "bad", **b}).status_code for b in bad]
    check("bad schedules: 400 (every < 1m, spread without at, kind, two targets, duration, time)",
          codes == [400] * 6, codes)
    r = call("PATCH", "/schedules/east-clock", OPER, {"at": None})
    check("PATCH at null: back to 'every after the last job', spread cleared",
          r.status_code == 200 and r.json()["at"] is None and r.json()["spread"] == "0s"
          and r.json()["every"] == "1d", r.text)
    r = call("PATCH", "/schedules/east-clock", OPER, {"meter": "C3", "priority": 3})
    check("PATCH target one meter", r.json()["meter"] == "C3" and r.json()["group"] is None
          and r.json()["priority"] == 3, r.text)
    r = call("PATCH", "/schedules/east-clock", OPER, {"all": True, "enabled": False})
    check("PATCH all meters, disabled", r.json()["meter"] is None and r.json()["group"] is None
          and r.json()["enabled"] is False, r.text)
    check("PATCH no change: 400", call("PATCH", "/schedules/east-clock", OPER, {"enabled": False}).status_code == 400)
    check("PATCH unknown schedule: 404", call("PATCH", "/schedules/nope", OPER, {"enabled": True}).status_code == 404)
    r = call("DELETE", "/schedules/east-clock", OPER)
    check("delete schedule, then 404", r.status_code == 200 and r.json()["deleted"] is True
          and call("DELETE", "/schedules/east-clock", OPER).status_code == 404, r.text)

    # ---------------------------------------------------------------- configuration: models (admin)
    objs = [{"obis": "1.0.1.8.0.255", "class": 3, "name": "kWh"}, {"obis": "0.0.1.0.0.255", "class": 8,
                                                                 "enabled": False}]
    check("operator cannot add a model: 403", call("POST", "/models", OPER, {"name": "M2", "objects": objs})
          .status_code == 403)
    check("operator cannot list boards: 403", client.get("/devices", headers=H(OPER)).status_code == 403)
    r = call("POST", "/models", ADMIN, {"name": "M2", "objects": objs, "manufacturer": "ACME"})
    check("admin adds a model from an OBIS list", r.status_code == 201 and r.json()["objects"] == 2
          and r.json()["enabled_objects"] == 1 and r.json()["manufacturer"] == "ACME", r.text)
    check("model exists: 409", call("POST", "/models", ADMIN, {"name": "M2", "objects": objs}).status_code == 409)
    r = call("POST", "/models", ADMIN, {"name": "M2", "objects": objs[:1], "replace": True})
    check("replace: OBIS list loaded again, manufacturer kept",
          r.status_code == 201 and r.json()["objects"] == 1 and r.json()["manufacturer"] == "ACME", r.text)
    check("bad OBIS in the list: 400", call("POST", "/models", ADMIN, {"name": "M3", "objects": [{"obis": "1.2.3"}]})
          .status_code == 400)
    check("add-model audit stores the object count, not the list",
          audit_rows(conn, "add-model")[-2][5]["objects"] == 1)
    r = call("PATCH", "/models/M2", ADMIN, {"instant_profile": "1.0.94.91.0.255", "scaler_profile": "1.0.94.91.3.255"})
    check("PATCH model profiles", r.json()["instant_profile"] == "1.0.94.91.0.255"
          and r.json()["scaler_profile"] == "1.0.94.91.3.255", r.text)
    r = call("PATCH", "/models/M2", ADMIN, {"instant_profile": None})
    check("PATCH instant_profile null: register by register, scaler profile kept",
          r.json()["instant_profile"] is None and r.json()["scaler_profile"] == "1.0.94.91.3.255", r.text)
    check("PATCH model: bad OBIS 400, unknown model 404",
          call("PATCH", "/models/M2", ADMIN, {"scaler_profile": "1.0"}).status_code == 400
          and call("PATCH", "/models/NOPE", ADMIN, {"description": "x"}).status_code == 404)
    r = call("PATCH", "/models/M2/objects/1.0.1.8.0.255", ADMIN, {"enabled": False, "name": "Import"})
    check("PATCH object: off and renamed", r.status_code == 200 and r.json()["enabled"] is False
          and r.json()["name"] == "Import", r.text)
    check("PATCH unknown object: 404", call("PATCH", "/models/M2/objects/9.9.9.9.9.9", ADMIN, {"enabled": True})
          .status_code == 404)
    r = call("POST", "/models/L/learn", ADMIN, {"from_meter": "A1"})
    check("learn a model from A1's object list: readable classes only",
          r.status_code == 200 and r.json()["created"] is True and r.json()["objects"] == 3
          and r.json()["object_list_read_at"].endswith("+05:30"), r.text)
    check("learn from a meter without an object list: 400",
          call("POST", "/models/L2/learn", ADMIN, {"from_meter": "B2"}).status_code == 400)

    # ---------------------------------------------------------------- configuration: boards (admin)
    def devfile():
        with open(DEVFILE, encoding="utf-8") as f:
            return json.load(f)

    r = client.get("/devices", headers=H(ADMIN))
    check("admin lists boards with their meter, no secret",
          r.status_code == 200 and r.json()["items"][0]["device_id"] == "DEV1" and r.json()["items"][0]["meter"] == "A1"
          and "dev1-secret" not in r.text and "secret" not in r.json()["items"][0], r.text)
    r = call("POST", "/devices", ADMIN, {"device_id": "DEV2", "notes": "pole 7"})
    d = r.json()
    gen = d.get("secret", "")
    check("add board: generated secret returned once, devices.json written",
          r.status_code == 201 and len(gen) == 32 and d["devices_file"].startswith("written (2")
          and devfile().get("DEV2") == {"secret": gen}, r.text)
    check("the generated secret is not listed afterwards", gen not in client.get("/devices", headers=H(ADMIN)).text)
    r = call("POST", "/devices", ADMIN, {"device_id": "DEV3", "secret": "my-own-secret-3", "local_port": 4061})
    check("add board with own secret: not echoed, legacy port in devices.json",
          r.status_code == 201 and "secret" not in r.json() and devfile()["DEV3"] == {"secret": "my-own-secret-3",
                                                                                   "localPort": 4061}, r.text)
    codes = [call("POST", "/devices", ADMIN, b).status_code for b in
             ({"device_id": "DEV2"}, {"device_id": "DEV4", "secret": "short"}, {"device_id": "bad id"},
              {"device_id": "DEV4", "local_port": 4061})]
    check("board: duplicate 409, short secret 400, bad id 400, port in use 409", codes == [409, 400, 400, 409], codes)
    r = call("PATCH", "/devices/DEV3", ADMIN, {"local_port": None, "secret": "rotated-secret-3"})
    check("PATCH board: legacy port removed, secret rotated, devices.json follows",
          r.status_code == 200 and r.json()["local_port"] is None and "rotated" not in r.text
          and devfile()["DEV3"] == {"secret": "rotated-secret-3"}, r.text)
    r = call("PATCH", "/devices/DEV3", ADMIN, {"enabled": False})
    check("disabled board leaves devices.json", r.status_code == 200 and "DEV3" not in devfile()
          and sorted(devfile()) == ["DEV1", "DEV2"], devfile())
    check("PATCH unknown board: 404", call("PATCH", "/devices/NOPE", ADMIN, {"enabled": True}).status_code == 404)
    IMEI = "861234567890123"
    conn.execute("UPDATE devices SET imei = %s, ip_addr = '2405:203::10', modem_seen_at = now() WHERE device_id = 'DEV1'",
                 (IMEI,))
    r = client.get("/meters/A1", headers=H(VIEW))
    check("meter: its board's IMEI and IP", r.status_code == 200 and r.json()["board_imei"] == IMEI
          and r.json()["board_ip"] == "2405:203::10", r.text)
    check("board rename: operator 403", call("POST", "/devices/DEV1/rename", OPER, {"new_id": IMEI}).status_code == 403)
    r = call("POST", "/devices/DEV1/rename", ADMIN, {"new_id": IMEI})
    check("board rename to its IMEI: meter moves, devices.json follows",
          r.status_code == 200 and r.json()["device_id"] == IMEI and r.json()["imei"] == IMEI
          and r.json()["meter"] == "A1" and "DEV1" not in devfile() and devfile()[IMEI] == {"secret": "dev1-secret"}
          and client.get("/meters/A1", headers=H(VIEW)).json()["device_id"] == IMEI, r.text)
    codes = [call("POST", "/devices/" + a + "/rename", ADMIN, {"new_id": b}).status_code
             for a, b in (("NOPE", "NOPE2"), (IMEI, "DEV2"), (IMEI, "bad id"))]
    check("board rename: unknown 404, existing 409, bad id 400", codes == [404, 409, 400], codes)
    check("board rename back", call("POST", "/devices/" + IMEI + "/rename", ADMIN, {"new_id": "DEV1"}).status_code == 200)
    check("devices.json is written owner-only (0600)", os.name == "nt" or (os.stat(DEVFILE).st_mode & 0o777) == 0o600)
    dump = json.dumps([list(map(str, x)) for x in q(conn, "SELECT * FROM audit_log")])
    check("no meter password or board secret in the audit log",
          not any(x in dump for x in ("pw-c3-secret", "my-own-secret-3", "rotated-secret-3", gen)))
    # ---------------------------------------------------------------- /me, group delete, the web page
    r = client.get("/me", headers=H(VIEW))
    check("/me: token name and role", r.status_code == 200 and r.json() == {
        "name": "grafana", "role": "viewer", "kind": "token", "display_name": None, "must_change_password": False,
        "expires_at": None}, r.text)
    check("/me without a token: 401", client.get("/me").status_code == 401)
    call("POST", "/schedules", OPER, {"name": "east-s", "kind": "clock", "every": "1d", "group": "east"})
    r = call("DELETE", "/groups/east", OPER)
    check("delete group targeted by a schedule: 409 naming it", r.status_code == 409 and "east-s" in r.text, r.text)
    check("viewer cannot delete a group: 403", call("DELETE", "/groups/east", VIEW).status_code == 403)
    call("DELETE", "/schedules/east-s", OPER)
    r = call("DELETE", "/groups/east", OPER)
    check("delete group: membership gone, meter A1 stays",
          r.status_code == 200 and r.json() == {"name": "east", "deleted": True, "members": 1}
          and client.get("/meters/A1", headers=H(VIEW)).status_code == 200
          and q(conn, "SELECT count(*) FROM meter_groups WHERE name = 'east'")[0][0] == 0, r.text)
    check("delete unknown group: 404", call("DELETE", "/groups/east", OPER).status_code == 404)
    r = client.get("/", follow_redirects=False)
    check("/ redirects to the page", r.status_code in (302, 307) and r.headers["location"] == "/ui/", r.headers)
    r = client.get("/ui/")
    csp = r.headers.get("content-security-policy", "")
    check("page served without a token, with a strict CSP",
          r.status_code == 200 and r.headers["content-type"].startswith("text/html")
          and 'href="dashboard/"' in r.text and 'href="config/"' in r.text
          and "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
          and r.headers.get("x-frame-options") == "DENY", (r.status_code, r.headers))
    pages = {a: client.get(f"/ui/{a}/") for a in ("dashboard", "config")}
    check("both apps served: their own script after the shared ones, with the CSP",
          all(p.status_code == 200 and 'src="../common/core.js"' in p.text and 'src="../common/meter.js"' in p.text
              and 'src="app.js"' in p.text and 'id="appswitch"' in p.text
              and "content-security-policy" in p.headers for p in pages.values()),
          {a: p.status_code for a, p in pages.items()})
    check("app scripts and shared code served",
          all(client.get(u).status_code == 200 for u in ("/ui/common/core.js", "/ui/common/meter.js", "/ui/common/landing.js",
                                                          "/ui/common/style.css", "/ui/config/app.js", "/ui/dashboard/app.js")))
    check("no inline script or style in the app pages",
          all("<script>" not in p.text and "style=" not in p.text and "<style" not in p.text for p in pages.values()))
    r = client.get("/ui/config/app.js")
    check("page script served with the CSP", r.status_code == 200 and "javascript" in r.headers["content-type"]
          and "content-security-policy" in r.headers, r.headers)
    check("API answers and /docs carry no page CSP",
          "content-security-policy" not in client.get("/meters", headers=H(VIEW)).headers
          and "content-security-policy" not in client.get("/docs").headers)
    check("no inline script or style in the page (CSP would block it)",
          "<script>" not in r.text and "style=" not in client.get("/ui/").text
          and "<style" not in client.get("/ui/").text)
    # ---------------------------------------------------------------- dashboard statistics
    check("/stats/summary needs a token", client.get("/stats/summary").status_code == 401)
    with TestClient(hes_api.create_app(DB, tz="Asia/Kolkata", stats_cache_s=0)) as live:
        def stats(url, **params):
            r = live.get(url, headers=H(VIEW), params=params)
            assert r.status_code == 200, (url, r.text)
            return r.json()

        before = stats("/stats/summary")
        cli("add-meter", "S1", "--model", "M")
        s1 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'S1'")[0][0]
        # today, the same stretch of yesterday (counted as *_prev), yesterday later in the day (neither)
        rows = [("instant", "done", "now()"), ("instant", "done", "now()"), ("profile", "done", "now()"),
                ("clock", "failed", "now()"),
                ("instant", "done", "date_trunc('day', now()) - interval '1 day' + (now() - date_trunc('day', now())) / 2"),
                ("instant", "failed", "date_trunc('day', now()) - interval '1 day' + (now() - date_trunc('day', now())) / 2"),
                ("instant", "done", "now() - interval '1 day' + interval '1 second'")]
        for kind, status, fin in rows:
            conn.execute(f"""INSERT INTO jobs (meter_id, kind, status, started_at, finished_at, source)
                             VALUES (%s, %s, %s, {fin} - interval '5 seconds', {fin}, 'api')""", (s1, kind, status))
        conn.execute("""INSERT INTO jobs (meter_id, kind, status, due_at, source) VALUES
                          (%s, 'instant', 'queued', now() - interval '1 minute', 'api'),
                          (%s, 'clock', 'queued', now() + interval '1 hour', 'api')""", (s1, s1))
        conn.execute("INSERT INTO jobs (meter_id, kind, status, started_at, source) VALUES (%s, 'profile', 'running', now(), 'api')",
                     (s1,))
        conn.execute("""INSERT INTO meter_events (ts, meter_id, kind, severity) VALUES
                          (now(), %s, 'job_failed', 'error'), (now(), %s, 'association_failed', 'error'),
                          (now() - interval '30 hours', %s, 'job_failed', 'error'),
                          (now(), %s, 'clock_drift', 'warning')""", (s1, s1, s1, s1))
        conn.execute("INSERT INTO clock_checks (ts, meter_id, meter_time, drift_s) VALUES (now(), %s, now(), -23961)", (s1,))
        after = stats("/stats/summary")
        att = stats("/stats/attention")
        att1 = next((x for x in att["items"] if x["serial"] == "S1"), None)
        check("attention: S1 listed with its open alarms (any age) and never read",
              att1 is not None and att1["severity"] == "bad" and (att1["open_errors"], att1["open_warnings"]) == (3, 1)
              and {i["kind"] for i in att1["issues"]} >= {"alarm", "never_read"}, att1)
        sev = [x["severity"] for x in att["items"]]
        check("attention: worst first, total counts every meter listed",
              sev == sorted(sev) and att["total"] >= len(att["items"]) > 0, sev)
        check("attention: limit", len(stats("/stats/attention", limit=1)["items"]) == 1)
        check("attention: only enabled meters", not ({x["serial"] for x in att["items"]}
              & {r[0] for r in q(conn, "SELECT serial FROM meters WHERE NOT enabled")}))
        d = lambda grp, key: after[grp][key] - before[grp][key]  # noqa: E731
        check("summary: reads today and the same stretch of yesterday",
              (d("reads", "done_today"), d("reads", "failed_today"), d("reads", "done_prev"), d("reads", "failed_prev"))
              == (3, 1, 1, 1), after["reads"])
        rd = after["reads"]
        check("summary: success rate = done / (done + failed)",
              rd["success_rate_today"] == round(100 * rd["done_today"] / (rd["done_today"] + rd["failed_today"]), 1), rd)
        check("summary: running, due and later jobs",
              (d("queue", "running"), d("queue", "queued_due"), d("queue", "queued_later")) == (1, 1, 1), after["queue"])
        check("summary: errors last 24 h vs the 24 h before",
              (d("events", "errors_24h"), d("events", "errors_prev"), d("events", "warnings_24h")) == (2, 1, 1),
              after["events"])
        check("summary: meter whose clock is off more than 5 min",
              d("clock", "drifting") == 1 and d("clock", "checked") == 1 and after["clock"]["threshold_s"] == 300,
              after["clock"])
        m = after["meters"]
        exp = q(conn, """SELECT count(*), count(*) FILTER (WHERE enabled), count(*) FILTER (WHERE enabled AND online),
                                count(*) FILTER (WHERE enabled AND online = false),
                                count(*) FILTER (WHERE enabled AND online IS NULL),
                                count(*) FILTER (WHERE enabled AND read_status = 'never') FROM meters""")[0]
        check("summary: meters by link and last-read state",
              (m["total"], m["enabled"], m["online"], m["offline"], m["link_unknown"], m["read_never"]) == exp, m)
        check("summary: as_of in --tz", after["as_of"].endswith("+05:30"), after["as_of"])

        # explicit past window: fixed numbers
        for i, (status, secs) in enumerate((("done", 10), ("done", 20), ("done", 60), ("failed", 5), ("cancelled", 1))):
            conn.execute("""INSERT INTO jobs (meter_id, kind, status, started_at, finished_at, source)
                            VALUES (%s, 'objects', %s, timestamptz '2026-01-10 10:20+05:30' - %s * interval '1 second',
                                    '2026-01-10 10:20+05:30', 'cli')""", (s1, status, secs))
        conn.execute("""INSERT INTO jobs (meter_id, kind, status, started_at, finished_at, source)
                        VALUES (%s, 'clock', 'done', '2026-01-10 23:59+05:30', '2026-01-10 23:59:30+05:30', 'cli')""", (s1,))
        j = stats("/stats/jobs", **{"from": "2026-01-10T00:00", "to": "2026-01-11T00:00"})
        b10 = [b for b in j["buckets"] if b["start"].startswith("2026-01-10T10:00")]
        check("jobs: 24 hour buckets from midnight in --tz, empty ones too",
              len(j["buckets"]) == 24 and j["buckets"][0]["start"] == "2026-01-10T00:00:00+05:30"
              and j["buckets"][1]["done"] == 0, j["buckets"][:2])
        check("jobs: bucket counts done / failed / cancelled and its success rate",
              b10 and (b10[0]["done"], b10[0]["failed"], b10[0]["cancelled"], b10[0]["success_rate"]) == (3, 1, 1, 75.0),
              b10)
        kinds = {k["kind"]: k for k in j["kinds"]}
        check("jobs: per kind with the median duration of done reads",
              kinds["objects"]["median_s"] == 20.0 and kinds["objects"]["done"] == 3 and kinds["clock"]["median_s"] == 30.0
              and j["totals"] == {"done": 4, "failed": 1, "cancelled": 1, "success_rate": 80.0}, j["kinds"])
        j = stats("/stats/jobs", bucket="day", **{"from": "2026-01-09T00:00", "to": "2026-01-12T00:00"})
        check("jobs: day buckets", [b["done"] for b in j["buckets"]] == [0, 4, 0]
              and j["buckets"][1]["start"] == "2026-01-10T00:00:00+05:30", j["buckets"])
        j = stats("/stats/jobs")
        check("jobs: default is today by the hour and matches the summary",
              j["buckets"][0]["start"].endswith("T00:00:00+05:30")
              and j["totals"]["done"] == stats("/stats/summary")["reads"]["done_today"], j["totals"])
        r = live.get("/stats/jobs", headers=H(VIEW), params={"from": "2026-01-01T00:00", "to": "2026-01-09T00:00"})
        check("jobs: hour buckets over more than 7 days -> 400", r.status_code == 400 and "7 days" in r.text, r.text)
        r = live.get("/stats/jobs", headers=H(VIEW), params={"from": "2026-01-02T00:00", "to": "2026-01-01T00:00"})
        check("jobs: to before from -> 400", r.status_code == 400, r.text)

        mm = stats("/stats/meters")
        models = {x["model"]: x for x in mm["by_model"]}
        check("meters: per model and manufacturer",
              models["M"]["meters"] == q(conn, "SELECT count(*) FROM meters WHERE model = 'M'")[0][0]
              and sum(x["meters"] for x in mm["by_manufacturer"]) == sum(x["meters"] for x in mm["by_model"]), mm)
        check("meters: worst clock drift listed", mm["clock_drift"] and mm["clock_drift"][0]["serial"] == "S1"
              and mm["clock_drift"][0]["drift_s"] == -23961 and all(x["serial"] != "A1" for x in mm["clock_drift"]),
              mm["clock_drift"])

        conn.execute("""INSERT INTO meter_events (ts, meter_id, kind, severity) VALUES
                          ('2026-01-10 08:00+05:30', %s, 'job_failed', 'error'),
                          ('2026-01-10 09:00+05:30', %s, 'job_failed', 'error'),
                          ('2026-01-10 09:30+05:30', %s, 'busy', 'info'),
                          ('2026-01-11 09:30+05:30', %s, 'busy', 'info')""", (s1, a1, s1, s1))
        ev = stats("/stats/events", **{"from": "2026-01-10T00:00", "to": "2026-01-11T00:00"})
        check("events: per severity and per kind in the window",
              ev["by_severity"] == {"error": 2, "warning": 0, "info": 1}
              and ev["by_kind"][0] == {"kind": "job_failed", "events": 2, "meters": 2, "errors": 2, "warnings": 0,
                                       "info": 0}, ev)
        check("events: default is the last 24 h", stats("/stats/events")["by_severity"]["error"] >= 2)

    # the main app caches stats answers for 15 s
    first = client.get("/stats/summary", headers=H(VIEW)).json()
    conn.execute("INSERT INTO meter_events (meter_id, kind, severity) VALUES (%s, 'job_failed', 'error')", (s1,))
    again = client.get("/stats/summary", headers=H(VIEW)).json()
    check("stats answers are cached (15 s)", again == first, (first["events"], again["events"]))

    # ---------------------------------------------------------------- HES service state (the page's banner)
    r = client.get("/service", headers=H(VIEW))
    check("/service: never ran -> not ok, with the due jobs",
          r.status_code == 200 and r.json()["ok"] is False and r.json()["state"] == "never"
          and r.json()["due_jobs"] >= 1, r.text)
    beat = """INSERT INTO schema_meta (key, value)
              VALUES ('service', json_build_object('state', %s::text, 'at', now() - %s * interval '1 second',
                                                   'host', 'h', 'pid', 1, 'every_s', 60, 'workers', 20)::text)
              ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"""
    conn.execute(beat, ("running", 30))
    r = client.get("/service", headers=H(VIEW))
    check("/service: recent heartbeat -> ok, last_seen in --tz",
          r.json()["ok"] is True and r.json()["message"] == "running" and r.json()["last_seen"].endswith("+05:30")
          and 25 <= r.json()["age_s"] <= 40, r.text)
    conn.execute(beat, ("running", 600))
    r = client.get("/service", headers=H(VIEW))
    check("/service: heartbeat 10 min old -> not ok (stopped or hung)",
          r.json()["ok"] is False and "10 min" in r.json()["message"], r.text)
    conn.execute(beat, ("stopped", 5))
    r = client.get("/service", headers=H(VIEW))
    check("/service: stopped -> not ok", r.json()["ok"] is False and r.json()["message"] == "the HES service was stopped",
          r.text)
    check("/service needs a token", client.get("/service").status_code == 401)
    check("page has the banner slot", 'id="banner"' in client.get("/ui/config/").text and 'id="banner"' in client.get("/ui/dashboard/").text)
    acts = {a: (oks.count(True), oks.count(False)) for a in ("set-meter", "group-add", "add-schedule", "set-device")
            for oks in [[x[4] for x in audit_rows(conn, a)]]}
    check("changes and refusals audited per action",
          acts == {"set-meter": (5, 3), "group-add": (2, 2), "add-schedule": (2, 7), "set-device": (2, 1)}, acts)

    # ---------------------------------------------------------------- inventory: search, location, sort, bulk
    for sn in ("Q10", "Q11", "Q12", "Q2_"):
        cli("add-meter", sn, "--model", "M")
    conn.execute("""UPDATE meters SET location = CASE serial WHEN 'Q10' THEN 'North Ward 3' WHEN 'Q11' THEN 'north ward 7'
                                                         ELSE '' END,
                                      last_read_at = CASE serial WHEN 'Q10' THEN now() - interval '1 hour'
                                                                 WHEN 'Q12' THEN now() END
                    WHERE serial LIKE 'Q%'""")
    serials = lambda r: [m["serial"] for m in r.json()["items"]]  # noqa: E731
    r = client.get("/meters", headers=H(VIEW), params={"q": "Q1"})
    check("?q=: serial prefix", serials(r) == ["Q10", "Q11", "Q12"], r.text)
    r = client.get("/meters", headers=H(VIEW), params={"q": "Q2_"})
    check("?q=: _ and % taken literally", serials(r) == ["Q2_"], r.text)
    r = client.get("/meters", headers=H(VIEW), params={"location": "WARD"})
    check("?location=: substring, any case", serials(r) == ["Q10", "Q11"], r.text)
    r = client.get("/meters/locations", headers=H(VIEW))
    locs = {x["location"]: x["meters"] for x in r.json()["items"]}
    check("/meters/locations: distinct non-empty with counts",
          locs.get("North Ward 3") == 1 and locs.get("north ward 7") == 1 and "" not in locs, r.text)
    r = client.get("/meters", headers=H(VIEW), params={"q": "Q", "sort": "last_read_at", "dir": "desc"})
    check("sort last_read_at desc: newest first, never-read last (ties: serial, same direction)",
          serials(r) == ["Q12", "Q10", "Q2_", "Q11"], r.text)
    r = client.get("/meters", headers=H(VIEW), params={"q": "Q", "sort": "last_read_at"})
    check("sort last_read_at asc: never-read still last", serials(r) == ["Q10", "Q12", "Q11", "Q2_"], r.text)
    for srt in ("location", "last_read_at", "model", "clock_drift_s", "last_seen_at"):
        for d in ("asc", "desc"):
            full = serials(client.get("/meters", headers=H(VIEW), params={"sort": srt, "dir": d}))
            paged, _n = all_pages(client, "/meters", VIEW, sort=srt, dir=d, limit=2)
            check(f"sort {srt} {d}: paging by 2 gives the same rows in the same order",
                  [m["serial"] for m in paged] == full and len(set(full)) == len(full), (full, paged))
    r = client.get("/meters", headers=H(VIEW), params={"sort": "location", "dir": "desc", "q": "Q"})
    check("sort location desc: empty locations last", serials(r)[2:] == ["Q2_", "Q12"], r.text)
    check("bad sort: 422", client.get("/meters", headers=H(VIEW), params={"sort": "password"}).status_code == 422)
    r = client.get("/meters", headers=H(VIEW), params={"q": "Q1", "sort": "location", "format": "csv"})
    check("csv keeps filters and drops cursor columns",
          r.text.splitlines()[0].startswith("serial,") and "_k" not in r.text and len(r.text.splitlines()) == 4, r.text)

    r = client.post("/jobs/bulk", headers=H(VIEW), json={"serials": ["Q10"], "kind": "instant"})
    check("bulk read: viewer 403", r.status_code == 403, r.text)
    r = client.post("/jobs/bulk", headers=H(OPER), json={"serials": ["Q10", "Q11", "Q10", "NOPE"], "kind": "clock"})
    b = r.json()
    check("bulk read: queued per meter, duplicates once, unknown listed",
          r.status_code == 202 and [x["serial"] for x in b["queued"]] == ["Q10", "Q11"] and b["unknown"] == ["NOPE"]
          and b["running"] == [], r.text)
    pr = q(conn, "SELECT priority FROM jobs WHERE job_id = ANY(%s) ORDER BY job_id", [x["job_id"] for x in b["queued"]])
    check("bulk read: priority 5 (bulk)", pr == [(5,), (5,)], pr)
    conn.execute("UPDATE jobs SET status = 'running' WHERE job_id = %s", (b["queued"][0]["job_id"],))
    r = client.post("/jobs/bulk", headers=H(OPER), json={"serials": ["Q10", "Q11"], "kind": "clock"})
    check("bulk read: running read skipped, queued one moved to now",
          r.json()["running"] == ["Q10"] and [x["serial"] for x in r.json()["queued"]] == ["Q11"]
          and r.json()["queued"][0]["job_id"] == b["queued"][1]["job_id"], r.text)
    check("bulk read: bad kind 400", client.post("/jobs/bulk", headers=H(OPER),
                                                 json={"serials": ["Q10"], "kind": "nope"}).status_code == 400)
    check("bulk read: empty list 400", client.post("/jobs/bulk", headers=H(OPER),
                                                   json={"serials": [], "kind": "clock"}).status_code == 400)
    check("bulk read: over 500 meters 400", client.post("/jobs/bulk", headers=H(OPER),
          json={"serials": [f"X{i}" for i in range(501)], "kind": "clock"}).status_code == 400)
    bulk = [x for x in audit_rows(conn, "enqueue") if x[5].get("bulk")]
    check("bulk read: one audit row per queued meter", sorted(x[3] for x in bulk) == ["Q10", "Q11", "Q11"], bulk)

    # ---------------------------------------------------------------- operations: group reads, batches, cancel, retry
    cli("add-group", "qgrp")
    for sn in ("Q10", "Q11", "Q12"):
        cli("group-add", "qgrp", sn)
    check("group read: viewer 403",
          client.post("/jobs/bulk", headers=H(VIEW), json={"group": "qgrp", "kind": "instant"}).status_code == 403)
    check("group read: unknown group 404",
          client.post("/jobs/bulk", headers=H(OPER), json={"group": "nope", "kind": "instant"}).status_code == 404)
    check("bulk: serials and group together 400", client.post("/jobs/bulk", headers=H(OPER),
          json={"group": "qgrp", "serials": ["Q10"], "kind": "instant"}).status_code == 400)
    check("bulk: neither serials nor group 400",
          client.post("/jobs/bulk", headers=H(OPER), json={"kind": "instant"}).status_code == 400)
    r = client.post("/jobs/bulk", headers=H(OPER), json={"group": "qgrp", "kind": "instant"})
    g = r.json()
    check("group read: one job per member, one batch",
          r.status_code == 202 and [x["serial"] for x in g["queued"]] == ["Q10", "Q11", "Q12"] and g["batch_id"]
          and g["group"] == "qgrp", r.text)
    batch = g["batch_id"]
    gids = {x["serial"]: x["job_id"] for x in g["queued"]}
    r = client.get("/jobs", headers=H(VIEW), params={"batch": batch})
    check("/jobs?batch=: the batch's jobs", sorted(j["job_id"] for j in r.json()["items"]) == sorted(gids.values())
          and all(j["batch_id"] == batch for j in r.json()["items"]), r.text)
    r = client.get(f"/jobs/batches/{batch}", headers=H(VIEW))
    check("batch summary: 3 queued", r.status_code == 200 and r.json()["jobs"] == 3 and r.json()["queued"] == 3
          and r.json()["kinds"] == ["instant"] and r.json()["requested_by"] == "ops", r.text)
    r = client.get("/jobs/batches", headers=H(VIEW))
    check("recent api batches, newest first", r.json()["items"][0]["batch_id"] == batch, r.text)
    check("unknown batch 404", client.get(f"/jobs/batches/{uuid.uuid4()}", headers=H(VIEW)).status_code == 404)
    check("bad batch id 422", client.get("/jobs/batches/xyz", headers=H(VIEW)).status_code == 422)
    r = client.get("/jobs", headers=H(VIEW), params={"group": "qgrp", "kind": "instant"})
    check("/jobs?group=: members' jobs only", {j["serial"] for j in r.json()["items"]} == {"Q10", "Q11", "Q12"}, r.text)
    r = client.get("/jobs", headers=H(VIEW), params={"from": "2099-01-01T00:00:00"})
    check("/jobs?from= in the future: none", r.json()["items"] == [], r.text)

    running_clock = q(conn, """SELECT job_id FROM jobs j JOIN meters m USING (meter_id)
                               WHERE m.serial = 'Q10' AND j.kind = 'clock' AND j.status = 'running'""")[0][0]
    check("cancel: viewer 403", client.post("/jobs/cancel", headers=H(VIEW), json={"job_ids": [gids["Q10"]]}).status_code == 403)
    check("cancel: ids and batch together 400", client.post("/jobs/cancel", headers=H(OPER),
          json={"job_ids": [gids["Q10"]], "batch_id": batch}).status_code == 400)
    check("cancel: nothing given 400", client.post("/jobs/cancel", headers=H(OPER), json={}).status_code == 400)
    r = client.post("/jobs/cancel", headers=H(OPER), json={"job_ids": [gids["Q10"], running_clock, 99999999]})
    c = r.json()
    check("cancel by id: queued cancelled, running left, unknown listed",
          r.status_code == 200 and c["cancelled"] == [gids["Q10"]]
          and c["not_queued"] == [{"job_id": running_clock, "status": "running"}] and c["unknown"] == [99999999], r.text)
    st = q(conn, "SELECT status, error, finished_at IS NOT NULL FROM jobs WHERE job_id = %s", gids["Q10"])[0]
    check("cancelled job: status, who, finished_at", st == ("cancelled", "cancelled by ops", True), st)
    r = client.post("/jobs/cancel", headers=H(OPER), json={"batch_id": batch})
    check("cancel by batch: the rest of it; the cancelled one reported as not queued",
          sorted(r.json()["cancelled"]) == sorted([gids["Q11"], gids["Q12"]])
          and r.json()["not_queued"] == [{"job_id": gids["Q10"], "status": "cancelled"}], r.text)
    r = client.get(f"/jobs/batches/{batch}", headers=H(VIEW))
    check("batch summary: 3 cancelled", r.json()["cancelled"] == 3 and r.json()["queued"] == 0, r.text)

    check("retry: viewer 403", client.post("/jobs/retry", headers=H(VIEW), json={"job_ids": [gids["Q10"]]}).status_code == 403)
    check("retry: batch_id not accepted 400",
          client.post("/jobs/retry", headers=H(OPER), json={"batch_id": batch}).status_code == 400)
    r = client.post("/jobs/retry", headers=H(OPER), json={"job_ids": [gids["Q10"], running_clock, 99999998]})
    t = r.json()
    check("retry: cancelled job queued again in a new batch, running not retryable, unknown listed",
          r.status_code == 202 and [x["job_id"] for x in t["queued"]] == [gids["Q10"]]
          and t["queued"][0]["new_job_id"] != gids["Q10"] and t["batch_id"] and t["batch_id"] != batch
          and t["not_retryable"] == [{"job_id": running_clock, "status": "running"}] and t["unknown"] == [99999998], r.text)
    nj = q(conn, "SELECT status, kind, source, requested_by, batch_id::text FROM jobs WHERE job_id = %s",
           t["queued"][0]["new_job_id"])[0]
    check("retried job: queued, same kind, by ops, in the retry batch", nj == ("queued", "instant", "api", "ops", t["batch_id"]), nj)
    acts = [x for x in audit_rows(conn) if x[2] in ("cancel", "retry") and x[4]]
    check("cancel and retry audited per job", sorted(x[2] for x in acts) == ["cancel", "cancel", "cancel", "retry"], acts)

    sid = q(conn, "SELECT schedule_id FROM schedules WHERE name = 'instant-4h'")[0][0]
    conn.execute("""INSERT INTO jobs (meter_id, kind, status, source, schedule_id, started_at, finished_at)
                    SELECT meter_id, 'instant', 'done', 'schedule', %s, now() - interval '30 s', now()
                    FROM meters WHERE serial = 'Q12'""", (sid,))
    conn.execute("""INSERT INTO jobs (meter_id, kind, status, source, schedule_id, finished_at)
                    SELECT meter_id, 'clock', 'failed', 'schedule', %s, now() FROM meters WHERE serial = 'Q12'""", (sid,))
    r = client.get("/stats/schedules", headers=H(VIEW))
    ss = {x["name"]: x for x in r.json()["items"]}
    check("schedule stats: counts, success rate, median duration",
          ss["instant-4h"]["done"] == 1 and ss["instant-4h"]["failed"] == 1 and ss["instant-4h"]["success_rate"] == 50.0
          and 29 <= ss["instant-4h"]["median_s"] <= 31 and ss["instant-4h"]["every"] == "4h", r.text)
    check("schedule stats: next slot only with at, in --tz",
          ss["instant-4h"]["next_slot"] is None and ss["profile-daily"]["next_slot"].endswith("+05:30")
          and ss["profile-daily"]["next_slot"][11:16] == "00:30", ss)
    r = client.get("/jobs", headers=H(VIEW), params={"schedule": "instant-4h"})
    check("/jobs?schedule=", len(r.json()["items"]) == 2 and all(j["schedule"] == "instant-4h" for j in r.json()["items"]), r.text)

    check("/traces: viewer 403", client.get("/traces", headers=H(VIEW)).status_code == 403)
    r = client.get("/traces", headers=H(OPER))
    tv = r.json()["items"]
    check("/traces: sessions of all meters with their serial", r.status_code == 200 and tv and tv[0]["serial"] == "A1"
          and tv[0]["frames"] == 3 and tv[0]["tx"] == 2, r.text)
    check("/traces?serial= of a meter without traces: none",
          client.get("/traces", headers=H(OPER), params={"serial": "B2"}).json()["items"] == [])

    r = client.get("/jobs/counts", headers=H(VIEW), params={"group": "qgrp"})
    jc = r.json()
    check("/jobs/counts: per status with the /jobs filters",
          r.status_code == 200 and jc["cancelled"] == 3 and jc["done"] == 1 and jc["failed"] == 1 and jc["queued"] >= 1
          and sum(jc.values()) == len(all_pages(client, "/jobs", VIEW, group="qgrp")[0]), jc)
    conn.execute("""INSERT INTO meter_events (meter_id, kind, severity, message)
                    SELECT meter_id, 'link_error', 'error', 'x' FROM meters WHERE serial IN ('Q10', 'Q11')""")
    conn.execute("""INSERT INTO meter_events (meter_id, kind, severity, message)
                    SELECT meter_id, 'link_error', 'error', 'x' FROM meters WHERE serial = 'Q11'""")
    r = client.get("/events", headers=H(VIEW), params={"group": "qgrp"})
    check("/events?group=", sorted(e["serial"] for e in r.json()["items"]) == ["Q10", "Q11", "Q11"], r.text)
    r = client.get("/stats/events", headers=H(VIEW), params={"from": "2000-01-01T00:00:00Z", "to": "2000-01-02T00:00:00Z"})
    check("/stats/events: top_meters present (empty range)", r.json()["top_meters"] == [], r.text)
    r = client.get("/stats/events", headers=H(VIEW), params={"from": "2026-01-01T00:00:00Z", "to": "2099-01-01T00:00:00Z"})
    check("/stats/events: range over 92 days 400", r.status_code == 400, r.text)
    r = client.get("/stats/events", headers=H(VIEW),
                   params={"from": q(conn, "SELECT now() - interval '1 hour'")[0][0].isoformat(),
                           "to": q(conn, "SELECT now() + interval '1 hour'")[0][0].isoformat()})
    top = r.json()["top_meters"]
    order = [x["serial"] for x in top]
    check("/stats/events: meters with most errors first", order.index("Q11") < order.index("Q10") < order.index("B2")
          and top[order.index("Q11")]["errors"] == 2 and all(a["errors"] >= b["errors"] for a, b in zip(top, top[1:])), top)

    # ---------------------------------------------------------------- clock: meter time and network time
    a1 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'A1'")[0][0]
    conn.execute("DELETE FROM load_profile WHERE meter_id = %s", (a1,))
    conn.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units, ts_net, drift_s, time_src)
                    SELECT timestamptz '2026-12-01 00:00+05:30' + i * interval '15 minutes', %s, '1.0.99.1.0.255',
                           jsonb_build_object('1.0.1.29.0.255', i), '{}',
                           timestamptz '2026-12-01 00:00+05:30' + i * interval '15 minutes' + interval '23962 s',
                           -23962, CASE WHEN i = 3 THEN 'jump' ELSE 'session' END
                    FROM generate_series(0, 3) i""", (a1,))
    r = client.get("/meters/A1/load-profile", headers=H(VIEW))
    lp = r.json()["items"]
    check("load profile: meter time, network time, offset and source per row",
          len(lp) == 4 and lp[0]["ts"] == "2026-12-01T00:45:00+05:30" and lp[0]["ts_net"] == "2026-12-01T07:24:22+05:30"
          and lp[0]["drift_s"] == -23962 and lp[0]["time_src"] == "jump" and lp[1]["time_src"] == "session", lp[:2])
    r = client.get("/meters/A1/load-profile", headers=H(VIEW),
                   params={"time": "network", "from": "2026-12-01T06:50:00", "to": "2026-12-01T07:20:00"})
    check("load profile ?time=network: from / to on network time",
          [x["ts"][11:16] for x in r.json()["items"]] == ["00:30", "00:15"], r.text)
    r = client.get("/meters/A1/load-profile", headers=H(VIEW), params={"from": "2026-12-01T06:50:00"})
    check("load profile default (meter time): same range finds nothing", r.json()["items"] == [], r.text)
    paged, _n = all_pages(client, "/meters/A1/load-profile", VIEW, time="network", limit=1)
    check("load profile ?time=network: paging by 1 gives all 4 once, newest first",
          [x["ts"][11:16] for x in paged] == ["00:45", "00:30", "00:15", "00:00"], paged)
    r = client.get("/meters/A1/load-profile", headers=H(VIEW), params={"format": "csv"})
    check("load profile csv: both times", r.text.splitlines()[0].startswith("ts,ts_net,drift_s,time_src,"), r.text[:200])
    check("load profile: bad time 422",
          client.get("/meters/A1/load-profile", headers=H(VIEW), params={"time": "x"}).status_code == 422)

    r = client.get("/meters", headers=H(VIEW), params={"drift_over": 10})
    check("/meters?drift_over=10: A1 (-12.5 s) and S1 (-6 h 39 m)",
          [m["serial"] for m in r.json()["items"]] == ["A1", "S1"], r.text)
    r = client.get("/meters", headers=H(VIEW), params={"drift_over": 20})
    check("/meters?drift_over=20: only S1", [m["serial"] for m in r.json()["items"]] == ["S1"], r.text)

    conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('queued', 'running')")
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "profile", "time": "network",
                                                              "from": "2026-12-01T10:00:00", "to": "2026-12-01T11:00:00"})
    jp = q(conn, "SELECT params FROM jobs WHERE job_id = %s", r.json()["job_id"])[0][0]
    check("profile read in network time: range turned into meter time with the last check (-12.5 s)",
          r.status_code == 202 and jp == {"from": "2026-12-01T09:59:47.500000+05:30", "to": "2026-12-01T10:59:47.500000+05:30"},
          (r.text, jp))
    r = client.post("/meters/B2/jobs", headers=H(OPER), json={"kind": "profile", "time": "network", "from": "2026-12-01T10:00:00"})
    check("profile read in network time without a clock check: 409", r.status_code == 409, r.text)
    r = client.post("/meters/B2/jobs", headers=H(OPER), json={"kind": "profile", "from": "2026-12-01T10:00:00"})
    check("profile read in meter time (default): unchanged", r.status_code == 202, r.text)

    # ---------------------------------------------------------------- billing and daily profiles
    BILL, DAY = "1.0.98.1.0.255", "1.0.99.2.0.255"
    for ts, kwh, md_t in (("2026-11-01 00:00+05:30", 1000, "2026-10-20T19:00:00+05:30"),
                          ("2026-12-01 00:00+05:30", 1200, None)):
        conn.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units, ts_net, drift_s, time_src)
                        VALUES (%s, %s, %s, %s, '{"1.0.1.8.0.255": "Wh"}', %s::timestamptz + interval '12.5 s',
                                -12.5, 'session')""",
                     (ts, a1, BILL, json.dumps({"1.0.1.8.0.255": kwh, "1.0.1.6.0.255:5": md_t}), ts))
    conn.execute("""INSERT INTO billing_current (meter_id, profile_obis, ts, ts_net, vals)
                    VALUES (%s, %s, '2026-12-02 15:51+05:30', '2026-12-02 15:51:12.5+05:30', '{"1.0.1.8.0.255": 1250}')""",
                 (a1, BILL))
    for k in range(3):
        conn.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units)
                        VALUES (timestamptz '2026-11-30 00:00+05:30' + %s * interval '1 day', %s, %s, %s, '{}')""",
                     (k, a1, DAY, json.dumps({"1.0.1.8.0.255": 2364000 + 100 * k, "1.0.9.8.0.255": 2449000 + 90 * k})))
    r = client.get("/meters/A1/billing", headers=H(VIEW))
    bl = r.json()["items"]
    check("meter billing: closed periods newest first, billing profile only",
          [x["ts"][:10] for x in bl] == ["2026-12-01", "2026-11-01"] and all(x["profile_obis"] == BILL for x in bl)
          and bl[1]["vals"]["1.0.1.6.0.255:5"] == "2026-10-20T19:00:00+05:30", bl)
    r = client.get("/meters/A1/billing/current", headers=H(VIEW))
    check("meter billing current: the open period", r.json()["current"]["vals"] == {"1.0.1.8.0.255": 1250}, r.text)
    check("meter billing current: none yet -> null",
          client.get("/meters/B2/billing/current", headers=H(VIEW)).json() == {"current": None})
    check("meter nameplate: none yet -> null",
          client.get("/meters/A1/nameplate", headers=H(VIEW)).json() == {"nameplate": None}
          and client.get("/meters/A1", headers=H(VIEW)).json()["nameplate"] is None)
    conn.execute("""INSERT INTO meter_nameplate (meter_id, vals, units, read_at, changed_at)
                    VALUES (%s, %s, '{}', '2026-12-06 10:00+05:30', '2026-12-01 09:00+05:30')""",
                 (a1, json.dumps({"1.0.0.8.4.255": 1800, "0.0.96.1.1.255": "AVON", "0.0.96.99.9.255": 5,
                                  "1.0.0.2.0.255": "V1.2"})))
    np = client.get("/meters/A1/nameplate", headers=H(VIEW)).json()["nameplate"]
    check("meter nameplate: labelled values first in OBIS order, then the others; read and changed times",
          [(v["obis"], v["name"], v["value"]) for v in np["values"]]
          == [("0.0.96.1.1.255", "Manufacturer", "AVON"), ("1.0.0.2.0.255", "Meter firmware", "V1.2"),
              ("1.0.0.8.4.255", "Block load capture period", 1800), ("0.0.96.99.9.255", "", 5)]
          and np["read_at"].startswith("2026-12-06T10:00") and np["changed_at"].startswith("2026-12-01T09:00"), np)
    check("meter detail carries the name plate",
          client.get("/meters/A1", headers=H(VIEW)).json()["nameplate"] == np)
    check("meter nameplate: unknown meter -> 404", client.get("/meters/NOPE/nameplate", headers=H(VIEW)).status_code == 404)
    check("meter tariff: none yet -> null",
          client.get("/meters/A1/tariff", headers=H(VIEW)).json() == {"tariff": None}
          and client.get("/meters/A1", headers=H(VIEW)).json()["tariff"] is None)
    sw = lambda *pairs: [{"at": a, "zone": z, "script": "0.0.10.0.100.255"} for a, z in pairs]  # noqa: E731
    cal = {"name": "TOD1", "seasons": [{"name": "S1", "start": "*-01-01", "week": "W1"}],
           "weeks": [{"name": "W1", "days": [1, 1, 1, 1, 1, 2, 2]}],
           "days": [{"id": 1, "switches": sw(("06:00", 2), ("18:00", 3), ("22:00", 1))},
                    {"id": 2, "switches": sw(("00:00", 1), ("22:00", 1))}]}
    pas = dict(cal, name="TOD2", weeks=[{"name": "W1", "days": [1] * 7}])
    conn.execute("""INSERT INTO meter_tariff (meter_id, data, read_at, changed_at)
                    VALUES (%s, %s, '2026-12-06 10:00+05:30', '2026-12-01 09:00+05:30')""",
                 (a1, json.dumps({"0.0.13.0.0.255": {"class": 20, "active": cal, "passive": pas,
                                                     "activate_at": "2027-04-01T00:00"},
                                  "0.0.15.0.0.255": {"class": 22, "script": "0.0.10.0.1.255", "selector": 1,
                                                     "type": 1, "times": [{"date": "*-*-01", "time": "00:00"}]}})))
    t = client.get("/meters/A1/tariff", headers=H(VIEW), params={"date": "2026-12-07"}).json()["tariff"]
    check("meter tariff: a weekday's zones (before the first switch the last zone runs on), the zone hours "
          "every day profile agrees on, the pending calendar and the billing date",
          t["calendar"] == "0.0.13.0.0.255" and t["today"]["date"] == "2026-12-07" and t["today"]["day_id"] == 1
          and [(z["from"], z["to"], z["zone"]) for z in t["today"]["zones"]]
          == [("00:00", "06:00", 1), ("06:00", "18:00", 2), ("18:00", "22:00", 3), ("22:00", "24:00", 1)]
          and t["zone_hours"] == {} and t["pending"] == {"name": "TOD2", "activate_at": "2027-04-01T00:00"}
          and t["schedules"] == [{"obis": "0.0.15.0.0.255", "text": "day 1 of every month at 00:00",
                                  "times": [{"date": "*-*-01", "time": "00:00"}]}]
          and t["read_at"].startswith("2026-12-06T10:00") and t["changed_at"].startswith("2026-12-01T09:00"), t)
    t = client.get("/meters/A1/tariff", headers=H(VIEW), params={"date": "2026-12-12"}).json()["tariff"]
    check("meter tariff: a Saturday uses day profile 2",
          t["today"]["day_id"] == 2 and [z["zone"] for z in t["today"]["zones"]] == [1, 1], t)
    check("meter detail carries the tariff with today's zones",
          client.get("/meters/A1", headers=H(VIEW)).json()["tariff"]["calendar"] == "0.0.13.0.0.255")
    # an AVON-shaped calendar: zones by position, unused slots without a time, the same
    # calendar in the passive part with no activation date, billing listed once per month
    sl = lambda *rows: [{"at": a, "zone": z, "slot": s, "script": "0.0.10.0.100.255"} for a, z, s in rows]  # noqa: E731
    avon = {"name": "CALENDAR_2010", "seasons": [{"name": "SUMMER", "start": "2002-12-04", "week": "SUMMER"},
                                                 {"name": "WINTER", "start": "2002-12-04", "week": "WINTER"}],
            "weeks": [{"name": "SUMMER", "days": [1] * 7}, {"name": "WINTER", "days": [1] * 7}],
            "days": [{"id": 1, "switches": sl(("*:*", 1, 7), ("*:*", 2, 8), ("00:00", 3, 1), ("06:00", 4, 2),
                                              ("10:00", 5, 3), ("14:00", 6, 4), ("18:00", 255, 5), ("22:00", 255, 6))}]}
    conn.execute("UPDATE meter_tariff SET data = %s WHERE meter_id = %s",
                 (json.dumps({"0.0.13.0.0.255": {"class": 20, "active": avon, "passive": dict(avon, name="CALENDAR_2011"),
                                                 "activate_at": "2000-*-*T00:00"},
                              "0.0.15.0.0.255": {"class": 22, "script": "0.0.10.0.1.255", "selector": 1, "type": 1,
                                                 "times": [{"date": f"*-{mo:02d}-01", "time": "00:00"}
                                                           for mo in range(1, 13)]}}), a1))
    t = client.get("/meters/A1/tariff", headers=H(VIEW), params={"date": "2026-12-06"}).json()["tariff"]
    check("meter tariff, zones by selector (default): unused slots left out, an identical passive calendar is "
          "not pending, 12 monthly billing entries are one line",
          t["zones_by"] == "selector" and [z["zone"] for z in t["today"]["zones"]] == [3, 4, 5, 6, 255, 255]
          and t["pending"] is None and t["schedules"][0]["text"] == "day 1 of every month at 00:00", t)
    r = call("PATCH", "/models/M", OPER, {"tod_zones": "position"})
    check("model tod_zones: operator -> 403", r.status_code == 403, r.text)
    r = call("PATCH", "/models/M", ADMIN, {"tod_zones": "position"})
    check("model tod_zones: admin sets position", r.status_code == 200 and r.json()["tod_zones"] == "position", r.text)
    check("model tod_zones: a bad value -> 422",
          call("PATCH", "/models/M", ADMIN, {"tod_zones": "slot"}).status_code == 422)
    t = client.get("/meters/A1/tariff", headers=H(VIEW), params={"date": "2026-12-06"}).json()["tariff"]
    check("meter tariff, zones by position: TZ1 00-06 ... TZ6 22-24, each with its hours",
          t["zones_by"] == "position"
          and [(z["from"], z["zone"]) for z in t["today"]["zones"]]
          == [("00:00", 1), ("06:00", 2), ("10:00", 3), ("14:00", 4), ("18:00", 5), ("22:00", 6)]
          and t["zone_hours"] == {"1": "00:00-06:00", "2": "06:00-10:00", "3": "10:00-14:00", "4": "14:00-18:00",
                                  "5": "18:00-22:00", "6": "22:00-24:00"}, t)
    check("models list carries tod_zones",
          [m["tod_zones"] for m in client.get("/models", headers=H(VIEW)).json()["items"] if m["model"] == "M"]
          == ["position"])
    call("PATCH", "/models/M", ADMIN, {"tod_zones": "selector"})
    check("meter tariff: bad date -> 422, unknown meter -> 404",
          client.get("/meters/A1/tariff", headers=H(VIEW), params={"date": "2026-13-01"}).status_code == 422
          and client.get("/meters/NOPE/tariff", headers=H(VIEW)).status_code == 404)
    r = client.get("/meters/A1/daily", headers=H(VIEW), params={"from": "2026-12-01"})
    check("meter daily: daily profile in range", [x["ts"][:10] for x in r.json()["items"]] == ["2026-12-02", "2026-12-01"], r.text)

    r = client.get("/billing", headers=H(VIEW), params={"month": "2026-12"})
    rows = {x["serial"]: x for x in r.json()["items"]}
    check("fleet billing: one row per meter, A1 with its December row, others missing",
          rows["A1"]["missing"] is False and rows["A1"]["vals"]["1.0.1.8.0.255"] == 1200
          and rows["B2"]["missing"] is True and rows["B2"]["vals"] is None
          and list(rows) == sorted(rows), r.text[:400])
    r = client.get("/billing", headers=H(VIEW), params={"month": "2026-12", "missing": "true"})
    check("fleet billing ?missing=true: only meters without a row",
          "A1" not in [x["serial"] for x in r.json()["items"]] and "B2" in [x["serial"] for x in r.json()["items"]], r.text)
    r = client.get("/billing", headers=H(VIEW), params={"month": "2026-12", "missing": "false", "format": "csv"})
    lines = r.text.splitlines()
    check("fleet billing csv: one column per register, values flattened",
          lines[0] == "serial,model,location,ts,ts_net,time_src,missing,1.0.1.6.0.255:5,1.0.1.8.0.255,used_kwh,used_from_ts"
          and lines[1].startswith("A1,") and ",1200,0.2," in lines[1] and len(lines) == 2, r.text)
    check("fleet billing: used_kwh = the period since the previous billing date (Wh -> kWh), none without one",
          rows["A1"]["used_kwh"] == 0.2 and rows["A1"]["used_from_ts"].startswith("2026-11-01")
          and rows["B2"]["used_kwh"] is None, rows["A1"])
    paged, _n = all_pages(client, "/billing", VIEW, month="2026-12", limit=1)
    check("fleet billing: paging by 1 gives every meter once",
          [x["serial"] for x in paged] == sorted({x["serial"] for x in paged}) and len(paged) == len(rows), paged)
    check("fleet billing: bad month 422 / 400",
          client.get("/billing", headers=H(VIEW), params={"month": "2026-1"}).status_code == 422
          and client.get("/billing", headers=H(VIEW), params={"month": "2026-13"}).status_code == 400)
    r = client.get("/daily", headers=H(VIEW), params={"date": "2026-12-01", "missing": "false"})
    check("fleet daily: the day's snapshot", [(x["serial"], x["vals"]["1.0.1.8.0.255"]) for x in r.json()["items"]]
          == [("A1", 2364100)], r.text)
    check("fleet daily: used_kwh = the day, to the next snapshot",
          [(x["used_kwh"], x["used_from_ts"][:10]) for x in r.json()["items"]] == [(0.1, "2026-12-02")], r.text)
    r = client.get("/daily", headers=H(VIEW), params={"date": "2026-12-02", "missing": "false"})
    check("fleet daily: no next snapshot -> used_kwh null", [x["used_kwh"] for x in r.json()["items"]] == [None], r.text)

    # ---------------------------------------------------------------- fleet energy (/stats/energy)
    # B2's rows are laid out around today (IST); the check compares with the answer before them
    with TestClient(hes_api.create_app(DB, tz="Asia/Kolkata", stats_cache_s=0)) as live:
        def energy():
            r = live.get("/stats/energy", headers=H(VIEW), params={"days": 10, "months": 3})
            assert r.status_code == 200, r.text
            return r.json()
        ist = ZoneInfo("Asia/Kolkata")
        today = datetime.now(ist).date()
        midnight = lambda d: datetime(d.year, d.month, d.day, tzinfo=ist)  # noqa: E731
        m_this = today.replace(day=1)
        m_prev = (m_this - timedelta(days=1)).replace(day=1)
        m_prev2 = (m_prev - timedelta(days=1)).replace(day=1)
        e0 = energy()
        b2 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'B2'")[0][0]
        for back, wh in ((6, 4990000), (3, 5000000), (2, 5004000), (1, 5009000), (0, 5015000)):
            conn.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units)
                            VALUES (%s, %s, %s, %s, '{"1.0.1.8.0.255": "Wh"}')""",
                         (midnight(today - timedelta(days=back)), b2, DAY, json.dumps({"1.0.1.8.0.255": wh})))
        for mo, wh in ((m_prev2, 4000000), (m_prev, 4600000), (m_this, 4990000)):
            conn.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units)
                            VALUES (%s, %s, %s, %s, '{"1.0.1.8.0.255": "Wh"}')""",
                         (midnight(mo), b2, BILL, json.dumps({"1.0.1.8.0.255": wh})))
        conn.execute("""INSERT INTO billing_current (meter_id, profile_obis, ts, ts_net, vals, units)
                        VALUES (%s, %s, now(), now(), '{"1.0.1.8.0.255": 5017500}', '{"1.0.1.8.0.255": "Wh"}')""", (b2, BILL))
        conn.execute("""INSERT INTO readings (ts, meter_id, obis, value, unit) VALUES
                          (now(), %s, '1.0.1.8.0.255', 5017.5, 'kWh'), (now(), %s, '1.0.1.7.0.255', 1500, 'W')""", (b2, b2))
        e1 = energy()
        diff = lambda a, b: round((b or 0) - (a or 0), 3)  # noqa: E731
        dd = {x["date"]: diff(y["kwh"], x["kwh"]) for x, y in zip(e1["days"], e0["days"])}
        dm = {x["date"]: x["meters"] - y["meters"] for x, y in zip(e1["days"], e0["days"])}
        day = lambda back: (today - timedelta(days=back)).isoformat()  # noqa: E731
        check("/stats/energy: 10 days before today, oldest first, every day listed",
              [x["date"] for x in e1["days"]] == [day(b) for b in range(10, 0, -1)] and e1["unit"] == "kWh", e1["days"])
        check("/stats/energy: a day's energy is the next snapshot minus its own; a gap of days counts nowhere",
              dd[day(3)] == 4.0 and dd[day(2)] == 5.0 and dd[day(1)] == 6.0 and dd[day(6)] == 0 and dd[day(4)] == 0
              and dm[day(3)] == dm[day(1)] == 1 and dm[day(6)] == 0, dd)
        check("/stats/energy: today = last reading (kWh) minus today's midnight snapshot",
              e1["today"]["date"] == today.isoformat() and diff(e0["today"]["kwh"], e1["today"]["kwh"]) == 2.5
              and e1["today"]["meters"] - e0["today"]["meters"] == 1, e1["today"])
        mm = {x["month"]: x for x in e1["months"]}
        m0 = {x["month"]: x for x in e0["months"]}
        check("/stats/energy: months named by the period they cover, the open one last",
              [x["month"] for x in e1["months"]][-3:] == [m_prev2.strftime("%Y-%m"), m_prev.strftime("%Y-%m"),
                                                          m_this.strftime("%Y-%m")]
              and len(e1["months"]) == 4 and e1["months"][-1]["open"] is True, e1["months"])
        check("/stats/energy: closed periods from billing dates, the open one from the running values",
              diff(m0[m_prev2.strftime("%Y-%m")]["kwh"], mm[m_prev2.strftime("%Y-%m")]["kwh"]) == 600.0
              and diff(m0[m_prev.strftime("%Y-%m")]["kwh"], mm[m_prev.strftime("%Y-%m")]["kwh"]) == 390.0
              and diff(m0[m_this.strftime("%Y-%m")]["kwh"], mm[m_this.strftime("%Y-%m")]["kwh"]) == 27.5, e1["months"])
        check("/stats/energy: power now, the sum of last hour's active power",
              diff(e0["power_now"]["kw"], e1["power_now"]["kw"]) == 1.5
              and e1["power_now"]["meters"] - e0["power_now"]["meters"] == 1, e1["power_now"])
        check("/stats/energy: days / months out of range 422",
              live.get("/stats/energy", headers=H(VIEW), params={"days": 93}).status_code == 422
              and live.get("/stats/energy", headers=H(VIEW), params={"months": 0}).status_code == 422)
    check("/stats/energy needs a token", client.get("/stats/energy").status_code == 401)
    r = client.get("/meters", headers=H(VIEW), params={"q": "B2", "values": "true"})
    mv = r.json()["items"][0]
    check("/meters?values=true: last energy and power read, converted to kWh / kW",
          mv["energy_kwh"] == 5017.5 and mv["power_kw"] == 1.5 and mv["values_at"], mv)
    check("/meters without values: no value columns",
          "energy_kwh" not in client.get("/meters", headers=H(VIEW), params={"q": "B2"}).json()["items"][0])
    b2 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'B2'")[0][0]
    for obis, v, unit in [("1.0.9.8.0.255", 6200000, "VAh"), ("1.0.1.6.0.255", 2400, "W"), ("1.0.13.7.0.255", 0.97, None),
                          ("1.0.32.7.0.255", 231.5, "V"), ("1.0.52.7.0.255", 229.0, "V"), ("1.0.71.7.0.255", 3.25, "A")]:
        conn.execute("INSERT INTO readings (ts, meter_id, obis, value, unit) VALUES (now(), %s, %s, %s, %s)", (b2, obis, v, unit))
    mv = client.get("/meters", headers=H(VIEW), params={"q": "B2", "values": "true"}).json()["items"][0]
    check("/meters?values=true: kVAh, MD kW, PF, phase voltage / current, open alarm count",
          (mv["kvah"], mv["md_kw"], mv["pf"], mv["v_r"], mv["v_y"], mv["v_b"], mv["i_b"]) == (6200.0, 2.4, 0.97, 231.5, 229.0, None, 3.25)
          and isinstance(mv["open_alarms"], int), mv)
    by_e = all_pages(client, "/meters", VIEW, sort="energy_kwh", dir="desc", limit=1)[0]
    ev = [x["energy_kwh"] for x in by_e]
    known = [x for x in ev if x is not None]
    check("/meters sort=energy_kwh desc: biggest first, no value last, pages by cursor",
          known == sorted(known, reverse=True) and ev == known + [None] * (len(ev) - len(known))
          and len(by_e) == len(all_pages(client, "/meters", VIEW)[0]) and "energy_kwh" in by_e[0], ev)
    by_a = all_pages(client, "/meters", VIEW, sort="open_alarms", dir="desc", limit=2)[0]
    check("/meters sort=open_alarms desc", [x["open_alarms"] for x in by_a] == sorted((x["open_alarms"] for x in by_a), reverse=True))
    with_a = {x["serial"] for x in all_pages(client, "/meters", VIEW, alarms="true", values="true")[0]}
    no_a = {x["serial"] for x in all_pages(client, "/meters", VIEW, alarms="false")[0]}
    check("/meters alarms=true / false split the meters by open alarms",
          with_a and not (with_a & no_a) and len(with_a | no_a) == len(all_pages(client, "/meters", VIEW)[0])
          and all(x["open_alarms"] > 0 for x in by_a if x["serial"] in with_a), (with_a, no_a))
    st = {x["serial"]: x for x in all_pages(client, "/meters", VIEW, stale="true")[0]}
    check("/meters stale=true: never read or not read in 24 h", all(
        x["last_read_at"] is None
        or datetime.fromisoformat(x["last_read_at"]).timestamp() < datetime.now().timestamp() - 86400
        for x in st.values()) and not (set(st) & {x["serial"] for x in all_pages(client, "/meters", VIEW, stale="false")[0]}), st)

    conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('queued', 'running')")
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "profile", "profiles": [BILL, BILL, DAY]})
    jp = q(conn, "SELECT params FROM jobs WHERE job_id = %s", r.json()["job_id"])[0][0]
    check("profile read of chosen profiles: params.profiles (no duplicates)",
          r.status_code == 202 and jp == {"profiles": [BILL, DAY]}, (r.text, jp))
    check("profiles: bad OBIS 400, not for instant 400",
          client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "profile", "profiles": ["x"]}).status_code == 400
          and client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "instant", "profiles": [BILL]}).status_code == 400)
    conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('queued', 'running')")
    r = client.post("/jobs/bulk", headers=H(OPER), json={"serials": ["A1", "B2"], "kind": "profile", "profiles": [BILL]})
    bp = [x[0] for x in q(conn, "SELECT params FROM jobs WHERE batch_id = %s", r.json()["batch_id"])]
    check("bulk read with profiles", r.status_code == 202 and bp == [{"profiles": [BILL]}] * 2, (r.text, bp))

    # ---------------------------------------------------------------- meter event logs
    VLOG, PLOG = "0.0.99.98.0.255", "0.0.99.98.2.255"
    for ts, log, code, vals in (("2026-11-20 10:00+05:30", VLOG, 1, {"1.0.32.7.0.255": 0.0}),
                                ("2026-11-20 12:00+05:30", VLOG, 2, {"1.0.32.7.0.255": 231.5}),
                                ("2026-11-28 09:00+05:30", VLOG, 57, {}),          # CT open, never restored
                                ("2026-12-01 01:40+05:30", PLOG, 101, {}),
                                ("2026-12-01 11:50+05:30", PLOG, 102, {}),
                                ("2026-12-02 01:00+05:30", PLOG, 101, {}),         # still out
                                ("2026-12-02 02:00+05:30", PLOG, 999, {})):        # unknown code
        conn.execute("""INSERT INTO meter_log (meter_id, log_obis, ts, code, ts_net, drift_s, time_src, vals)
                        VALUES (%s, %s, %s, %s, %s::timestamptz + interval '20 s', -20, 'session', %s)""",
                     (a1, log, ts, code, ts, json.dumps(vals)))
    r = client.get("/meters/A1/logs", headers=H(VIEW))
    lg = r.json()["items"]
    check("meter logs: newest first, names from event_codes, unknown code named",
          [x["code"] for x in lg] == [999, 101, 102, 101, 57, 2, 1] and lg[0]["name"] == "code 999"
          and lg[4]["name"] == "R-phase CT open" and lg[4]["category"] == "current" and lg[4]["action"] == "occurred"
          and lg[4]["severity"] == "warning" and lg[5]["vals"] == {"1.0.32.7.0.255": 231.5}, lg)
    r = client.get("/meters/A1/logs", headers=H(VIEW), params={"category": "voltage"})
    check("meter logs ?category", [x["code"] for x in r.json()["items"]] == [2, 1], r.text)
    r = client.get("/meters/A1/logs", headers=H(VIEW), params={"log": PLOG, "from": "2026-12-01T12:00"})
    check("meter logs ?log&from", [x["code"] for x in r.json()["items"]] == [999, 101], r.text)
    paged, _n = all_pages(client, "/meters/A1/logs", VIEW, limit=2)
    check("meter logs: paging by 2 gives every row once", len(paged) == 7, paged)
    op = client.get("/meters/A1/logs/open", headers=H(VIEW)).json()
    check("open conditions: CT open and the ongoing power failure, voltage restored",
          sorted(x["code"] for x in op["open"]) == [57, 101] and op["events"] == 7
          and next(x for x in op["open"] if x["code"] == 57)["severity"] == "warning", op)
    ma = client.get("/meters/A1", headers=H(VIEW)).json()
    open_ev = q(conn, """SELECT count(*) FILTER (WHERE severity = 'error'), count(*) FILTER (WHERE severity = 'warning')
                         FROM meter_events WHERE meter_id = (SELECT meter_id FROM meters WHERE serial = 'A1')
                           AND acked_at IS NULL""")[0]
    check("meter detail: open conditions and open alarm counts",
          sorted(x["code"] for x in ma["open_conditions"]) == [57, 101] and all(x["name"] for x in ma["open_conditions"])
          and (ma["open_alarms"]["errors"], ma["open_alarms"]["warnings"]) == tuple(open_ev), (ma["open_conditions"], ma["open_alarms"]))
    model_a1 = q(conn, "SELECT model FROM meters WHERE meter_id = %s", a1)[0][0]
    conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group) VALUES
                    (%s, %s, 7, 'Voltage events', 'events'), (%s, %s, 7, 'Power events', 'events'),
                    (%s, '0.0.99.98.4.255', 7, 'Other events', 'events')
                    ON CONFLICT (model, obis) DO UPDATE SET read_group = 'events', enabled = true""",
                 (model_a1, VLOG, model_a1, PLOG, model_a1))
    conn.execute("""INSERT INTO meter_log_state (meter_id, log_obis, reg_ts, last_ts, last_code, seen_ts, checked_at, read_at)
                    VALUES (%s, %s, '2026-12-02 02:00+05:30', '2026-12-02 02:00+05:30', 999,
                            '2026-12-02 03:00+05:30', now(), now() - interval '1 hour'),
                           (%s, %s, '2026-11-28 09:00+05:30', '2026-11-28 09:00+05:30', 57,
                            '2026-11-28 09:00+05:30', now(), now())""", (a1, PLOG, a1, VLOG))
    le = client.get("/meters/A1", headers=H(VIEW)).json()["last_events"]
    check("meter detail last_events: newest entry per log of the model, bookmark, pending check",
          [x["log"] for x in le] == [VLOG, PLOG, "0.0.99.98.4.255"]
          and (le[0]["code"], le[0]["name"], le[0]["action"], le[0]["alarm"], le[0]["pending"]) == (57, "R-phase CT open", "occurred", "warning", False)
          and (le[1]["code"], le[1]["name"], le[1]["category"], le[1]["pending"]) == (999, None, "power", True)
          and le[1]["ts"].startswith("2026-12-02") and le[1]["checked_at"] and le[1]["read_at"]
          and (le[2]["code"], le[2]["category"], le[2]["pending"], le[2]["checked_at"]) == (None, "other", False, None), le)
    conn.execute("DELETE FROM meter_log_state")
    ou = client.get("/meters/A1/logs/outages", headers=H(VIEW)).json()
    check("outages: failure paired with restoration, minutes; ongoing one open",
          ou["count"] == 2 and ou["items"][0]["ongoing"] and ou["items"][0]["end"] is None
          and ou["items"][1]["minutes"] == 610.0 and ou["minutes"] == 610.0, ou)
    r = client.get("/logs", headers=H(VIEW), params={"severity": "warning"})
    check("fleet logs ?severity=warning: tamper-type codes",
          [(x["serial"], x["code"]) for x in r.json()["items"]] == [("A1", 57), ("A1", 1)], r.text)
    r = client.get("/logs", headers=H(VIEW), params={"format": "csv", "code": 101})
    lines = r.text.splitlines()
    check("fleet logs csv", lines[0].startswith("ts,ts_net,time_src,serial,log_obis,code,name") and len(lines) == 3, r.text)
    st = client.get("/stats/logs", headers=H(VIEW), params={"from": "2026-11-01", "to": "2026-12-03"}).json()
    cats = {x["category"]: x["events"] for x in st["by_category"]}
    check("stats/logs: per category, per code, open conditions",
          cats == {"voltage": 2, "current": 1, "power": 3, "unknown": 1}
          and st["by_code"][0]["code"] == 101 and st["by_code"][0]["events"] == 2
          and sorted((x["code"], x["meters"]) for x in st["open"]) == [(57, 1), (101, 1)], st)
    r = client.get("/event-codes", headers=H(VIEW))
    check("event codes list", any(x["code"] == 251 and x["name"] == "Cover open" for x in r.json()["items"]), r.text[:200])
    check("meter logs: unknown meter 404", client.get("/meters/NOPE/logs", headers=H(VIEW)).status_code == 404)

    conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('queued', 'running')")
    r = client.post("/meters/A1/jobs", headers=H(OPER), json={"kind": "events", "profiles": [PLOG]})
    jp = q(conn, "SELECT kind, params FROM jobs WHERE job_id = %s", r.json()["job_id"])[0]
    check("events read of one log", r.status_code == 202 and jp == ("events", {"profiles": [PLOG]}), (r.text, jp))
    check("events read: from / to 400",
          client.post("/meters/A1/jobs", headers=H(OPER),
                      json={"kind": "events", "from": "2026-12-01T00:00"}).status_code == 400)
    conn.execute("UPDATE jobs SET status = 'done' WHERE status IN ('queued', 'running')")
    r = client.post("/jobs/bulk", headers=H(OPER), json={"serials": ["A1", "B2"], "kind": "events"})
    check("bulk events read", r.status_code == 202 and len(r.json()["queued"]) == 2, r.text)

    # ---------------------------------------------------------------- alarm acknowledge
    cli("add-meter", "K1", "--model", "M")
    cli("add-meter", "K2", "--model", "M")
    cli("add-group", "kgrp")
    cli("group-add", "kgrp", "K1")
    k1 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'K1'")[0][0]
    k2 = q(conn, "SELECT meter_id FROM meters WHERE serial = 'K2'")[0][0]
    ins ="INSERT INTO meter_events (ts, meter_id, kind, severity, message) VALUES (%s, %s, %s, %s, 'k') RETURNING event_id"
    e_old = q(conn, ins, "2026-11-01T10:00+05:30", k1, "job_failed", "error")[0][0]
    e_warn = q(conn, ins, q(conn, "SELECT now()")[0][0], k1, "link_error", "warning")[0][0]
    e_info = q(conn, ins, q(conn, "SELECT now()")[0][0], k1, "online", "info")[0][0]
    e_k2 = q(conn, ins, q(conn, "SELECT now()")[0][0], k2, "busy", "warning")[0][0]
    e_future = q(conn, ins, q(conn, "SELECT now() + interval '1 hour'")[0][0], k1, "busy", "warning")[0][0]
    check("events get ids from the sequence", len({e_old, e_warn, e_info, e_k2, e_future}) == 5)
    ev = {e["event_id"]: e for e in client.get("/events", headers=H(VIEW), params={"serial": "K1"}).json()["items"]}
    check("/events: id, open flag (errors / warnings only), no ack yet",
          ev[e_old]["open"] and ev[e_warn]["open"] and ev[e_info]["open"] is False
          and ev[e_old]["acked_at"] is None and ev[e_old]["acked_by"] is None, ev)
    r = client.get("/events", headers=H(VIEW), params={"serial": "K1", "status": "open"})
    check("/events?status=open", sorted(e["event_id"] for e in r.json()["items"]) == sorted([e_old, e_warn, e_future]), r.text)
    check("/events?status=bad: 422",
          client.get("/events", headers=H(VIEW), params={"status": "x"}).status_code == 422)

    r = client.post("/events/ack", headers=H(VIEW), json={"event_ids": [e_warn]})
    check("ack: viewer 403, refusal audited",
          r.status_code == 403 and audit_rows(conn, "ack")[-1][:5] == ("grafana", "api", "ack", None, False), r.text)
    r = client.post("/events/ack", headers=H(OPER), json={"event_ids": [e_warn, e_info, 987654321], "note": "cable fixed"})
    check("ack by ids: only the open one; info and unknown ids left alone",
          r.status_code == 200 and r.json() == {"acked": 1, "event_ids": [e_warn]}, r.text)
    row = q(conn, "SELECT acked_by, ack_note, acked_at IS NOT NULL FROM meter_events WHERE event_id = %s", e_warn)[0]
    check("ack stores who, note and time", row == ("ops", "cable fixed", True), row)
    check("info event never acknowledged",
          q(conn, "SELECT acked_at FROM meter_events WHERE event_id = %s", e_info)[0][0] is None)
    r = client.post("/events/ack", headers=H(OPER), json={"event_ids": [e_warn]})
    check("ack again: nothing changes, first ack kept", r.json()["acked"] == 0
          and q(conn, "SELECT ack_note FROM meter_events WHERE event_id = %s", e_warn)[0][0] == "cable fixed", r.text)
    au = audit_rows(conn, "ack")
    check("ack audited with the count", au[-2][:5] == ("ops", "api", "ack", None, True)
          and au[-2][5]["acked"] == 1 and au[-2][5]["note"] == "cable fixed", au[-2:])
    check("ack: no ids, no filter 400", client.post("/events/ack", headers=H(OPER), json={}).status_code == 400)
    check("ack: ids and a filter 400", client.post("/events/ack", headers=H(OPER),
                                                   json={"event_ids": [e_old], "serial": "K1"}).status_code == 400)
    check("ack: empty id list 400", client.post("/events/ack", headers=H(OPER), json={"event_ids": []}).status_code == 400)
    check("ack: severity info 422", client.post("/events/ack", headers=H(OPER), json={"severity": "info"}).status_code == 422)
    check("ack: long note 422", client.post("/events/ack", headers=H(OPER),
                                            json={"event_ids": [e_old], "note": "x" * 501}).status_code == 422)
    r = client.post("/events/ack", headers=H(OPER), json={"serial": "NOPE"})
    check("ack: unknown meter 404, audited", r.status_code == 404 and audit_rows(conn, "ack")[-1][4] is False, r.text)
    check("ack: unknown group 404", client.post("/events/ack", headers=H(OPER), json={"group": "nogrp"}).status_code == 404)

    now_s = q(conn, "SELECT now()")[0][0].isoformat()
    r = client.post("/events/ack", headers=H(OPER), json={"group": "kgrp", "to": now_s})
    check("ack by filter: the group's open events up to `to`; newer and other meters stay open",
          r.status_code == 200 and r.json() == {"acked": 1, "event_ids": None}
          and q(conn, "SELECT event_id FROM meter_events WHERE acked_at IS NULL AND meter_id IN (%s, %s) "
                      "AND severity <> 'info' ORDER BY event_id", k1, k2) == [(e_k2,), (e_future,)], r.text)
    r = client.get("/events", headers=H(VIEW), params={"serial": "K1", "status": "acked"})
    check("/events?status=acked", sorted(e["event_id"] for e in r.json()["items"]) == sorted([e_old, e_warn])
          and all(e["open"] is False for e in r.json()["items"]), r.text)
    r = client.post("/events/ack", headers=H(OPER), json={"serial": "K1", "severity": "warning", "from": now_s})
    check("ack by serial + severity + from", r.json()["acked"] == 1
          and q(conn, "SELECT acked_at IS NOT NULL FROM meter_events WHERE event_id = %s", e_future)[0][0], r.text)
    sum2 = client.get("/stats/summary", headers=H(VIEW)).json()["events"]
    want = q(conn, """SELECT count(*) FILTER (WHERE severity = 'error'), count(*) FILTER (WHERE severity = 'warning'),
                             count(DISTINCT meter_id)
                      FROM meter_events WHERE acked_at IS NULL AND severity IN ('error', 'warning')""")[0]
    check("summary open counts match at once after an ack (cache cleared)",
          (sum2["open_errors"], sum2["open_warnings"], sum2["open_meters"]) == want, (sum2, want))
    se = client.get("/stats/events", headers=H(VIEW)).json()
    check("/stats/events: open_by_severity", set(se["open_by_severity"]) == {"error", "warning"}
          and se["open_by_severity"]["warning"] >= 1, se.get("open_by_severity"))

    out = cli("events", "K2", "--unacked")
    check("cli events --unacked: id and open", str(e_k2) in out and " open " in out, out)
    out = cli("ack", "K2", "--note", "seen")
    check("cli ack SERIAL", "1 event(s) acknowledged" in out
          and q(conn, "SELECT acked_by IS NOT NULL, ack_note FROM meter_events WHERE event_id = %s", e_k2)[0] == (True, "seen"), out)
    check("cli ack audited", q(conn, "SELECT target, details->>'note' FROM audit_log WHERE source = 'cli' AND action = 'ack'")
          == [("K2", "seen")])
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code = hes_cli.main(["--db", DB, "ack"])
    check("cli ack without id / filter / --all: error", code == 2 and "--all" in err.getvalue(), err.getvalue())

    # OBIS names (schema 14)
    r = client.get("/names", headers=H(VIEW))
    nm = r.json()
    check("GET /names: IS 15959 names, rows with their source",
          r.status_code == 200 and nm["names"]["1.0.1.8.0.255"] == "Active energy import" and len(nm["items"]) >= 170
          and {x["obis"]: x["source"] for x in nm["items"]}["1.0.32.7.0.255"] == "standard", r.text[:300])
    r = client.get("/names", headers=H(VIEW), params={"model": "M", "search": "voltage r"})
    check("GET /names?model&search: general name before the model object name, search filters items",
          r.json()["names"]["1.0.32.7.0.255"] == "Voltage R" and [x["obis"] for x in r.json()["items"]]
          == ["1.0.32.7.0.255", "1.0.32.27.0.255"], r.text[:300])
    check("GET /names?model=NOPE: 404", client.get("/names", headers=H(VIEW), params={"model": "NOPE"}).status_code == 404)
    check("PUT /names: viewer and operator refused (403)",
          call("PUT", "/names/1.0.1.8.0.255", VIEW, {"name": "x"}).status_code == 403
          and call("PUT", "/names/1.0.1.8.0.255", OPER, {"name": "x"}).status_code == 403)
    r = call("PUT", "/names/1.0.1.8.0.255", ADMIN, {"name": "Import kWh"})
    check("PUT /names: admin edits the general name", r.status_code == 200 and r.json()["name"] == "Import kWh"
          and r.json()["std_name"] == "Active energy import" and r.json()["resolved"] == "Import kWh", r.text)
    lr = {x["obis"]: x["name"] for x in client.get("/meters/A1", headers=H(VIEW)).json()["latest_readings"]}
    rl = client.get("/meters/A1/readings", headers=H(VIEW), params={"obis": "1.0.1.8.0.255", "limit": 1}).json()["items"]
    check("readings carry the edited name (detail and list)", lr["1.0.1.8.0.255"] == "Import kWh"
          and rl[0]["name"] == "Import kWh", (lr, rl))
    r = call("PUT", "/names/1.0.1.8.0.255", ADMIN, {"name": "M kWh", "model": "M"})
    check("PUT /names with model: that model only", r.json()["resolved"] == "M kWh"
          and client.get("/names", headers=H(VIEW), params={"model": "M"}).json()["names"]["1.0.1.8.0.255"] == "M kWh"
          and client.get("/names", headers=H(VIEW)).json()["names"]["1.0.1.8.0.255"] == "Import kWh", r.text)
    check("PUT /names: bad code, empty name 400; unknown model 404",
          call("PUT", "/names/1.0.1", ADMIN, {"name": "x"}).status_code == 400
          and call("PUT", "/names/1.0.1.8.0.255", ADMIN, {"name": "  "}).status_code == 400
          and call("PUT", "/names/1.0.1.8.0.255", ADMIN, {"name": "x", "model": "NOPE"}).status_code == 404)
    r = client.delete("/names/1.0.1.8.0.255", headers=H(ADMIN), params={"model": "M"})
    check("DELETE /names?model: the model's name removed", r.json()["result"] == "removed"
          and r.json()["resolved"] == "Import kWh", r.text)
    r = client.delete("/names/1.0.1.8.0.255", headers=H(ADMIN))
    check("DELETE /names: general IS 15959 name reset", r.json()["result"] == "reset"
          and r.json()["name"] == "Active energy import", r.text)
    check("DELETE /names: no such name 404, viewer 403",
          client.delete("/names/9.9.9.9.9.9", headers=H(ADMIN)).status_code == 404
          and client.delete("/names/1.0.1.8.0.255", headers=H(VIEW)).status_code == 403)
    conn.execute("INSERT INTO readings (ts, meter_id, obis, value) VALUES (now(), %s, '1.0.0.140.14.255', 5)", (a1,))
    un = client.get("/meters/A1/unnamed", headers=H(VIEW)).json()["items"]
    check("GET /meters/A1/unnamed: stored codes without a name, with where they are stored",
          {"key": "1.0.0.140.14.255", "source": "readings"} in un and not any(x["key"] == "1.0.1.8.0.255" for x in un), un)
    call("PUT", "/names/1.0.0.140.14.255", ADMIN, {"name": "Avon 14"})
    un = client.get("/meters/A1/unnamed", headers=H(VIEW)).json()["items"]
    check("unnamed: gone once named", not any(x["key"] == "1.0.0.140.14.255" for x in un), un)
    check("unnamed: unknown meter 404", client.get("/meters/NOPE/unnamed", headers=H(VIEW)).status_code == 404)
    ar = [(x[2], x[3], x[4]) for x in audit_rows(conn) if x[2] in ("set-name", "unset-name")]
    check("names changes and refusals audited",
          ("set-name", "1.0.1.8.0.255", True) in ar and ("unset-name", "1.0.1.8.0.255", True) in ar
          and ("set-name", "1.0.1.8.0.255", False) in ar and ar.count(("set-name", "1.0.1.8.0.255", True)) == 2, ar)

    # ---------------------------------------------------------------- users: sign in with a password
    def add_user_cli(name, role, password, *extra):
        old = sys.stdin
        sys.stdin = io.StringIO(password + "\n")
        try:
            return cli("add-user", name, "--role", role, "--password-stdin", *extra)
        finally:
            sys.stdin = old

    def login(name, password):
        return client.post("/login", json={"username": name, "password": password})

    add_user_cli("chief", "admin", "chief-password-1", "--display-name", "Chief Admin")
    add_user_cli("viv", "viewer", "viewer-password-1")
    r = login("chief", "wrong-password")
    check("login: wrong password 401, plain message", r.status_code == 401
          and r.json()["detail"] == "wrong user name or password", r.text)
    check("login: unknown user, the same answer", login("nobody", "x" * 12).json() == r.json())
    r = login("Chief", "chief-password-1")
    lj = r.json()
    CHIEF = lj.get("token", "")
    check("login: a hesu_ session token, name, role, display name, end time",
          r.status_code == 200 and CHIEF.startswith("hesu_") and lj["name"] == "chief" and lj["role"] == "admin"
          and lj["display_name"] == "Chief Admin" and lj["must_change_password"] is False
          and lj["expires_at"].endswith("+05:30"), r.text)
    r = client.get("/me", headers=H(CHIEF))
    check("/me for a user: kind user, display name", r.json()["kind"] == "user" and r.json()["name"] == "chief"
          and r.json()["display_name"] == "Chief Admin", r.text)
    check("a session works like a token: admin reads meters and the audit log",
          client.get("/meters", headers=H(CHIEF)).status_code == 200
          and client.get("/audit", headers=H(CHIEF)).status_code == 200)
    VIV = login("viv", "viewer-password-1").json()["token"]
    check("viewer session: reads, but no admin pages, no reads queued",
          client.get("/meters", headers=H(VIV)).status_code == 200
          and client.get("/users", headers=H(VIV)).status_code == 403
          and call("POST", "/meters/A1/jobs", VIV, {"kind": "instant"}).status_code == 403)
    ar = [x for x in audit_rows(conn, "enqueue") if x[0] == "viv"]
    check("a refused user action is audited with the user name", ar and ar[-1][4] is False, ar)

    # admin creates a user: must choose a new password first
    r = call("POST", "/users", CHIEF, {"username": "Olga", "role": "operator", "password": "first-pass-123",
                                       "display_name": "Olga O"})
    check("POST /users: created, lower case, must change password, no hash returned",
          r.status_code == 201 and r.json()["username"] == "olga" and r.json()["must_change_password"] is True
          and "password_hash" not in r.text and "first-pass-123" not in r.text, r.text)
    check("POST /users: duplicate 409, short password 400, bad role 422, viewer 403",
          call("POST", "/users", CHIEF, {"username": "olga", "role": "viewer", "password": "x" * 12}).status_code == 409
          and call("POST", "/users", CHIEF, {"username": "pat", "role": "viewer", "password": "short"}).status_code == 400
          and call("POST", "/users", CHIEF, {"username": "pat", "role": "root", "password": "x" * 12}).status_code == 422
          and call("POST", "/users", VIV, {"username": "pat", "role": "viewer", "password": "x" * 12}).status_code == 403)
    check("POST /users: a token's name is refused", call("POST", "/users", CHIEF,
          {"username": "grafana", "role": "viewer", "password": "x" * 12}).status_code == 409)
    OLGA = login("olga", "first-pass-123").json()
    check("login: must_change_password flagged", OLGA["must_change_password"] is True, OLGA)
    OLGA = OLGA["token"]
    r = client.get("/meters", headers=H(OLGA))
    check("must change password: everything else 403 until changed", r.status_code == 403
          and "change your password" in r.json()["detail"]
          and client.get("/me", headers=H(OLGA)).json()["must_change_password"] is True, r.text)
    pw = lambda cur, new: call("POST", "/me/password", OLGA, {"current_password": cur, "new_password": new})  # noqa: E731
    check("change password: wrong current 400, same 400, too short 400, the user name 400",
          pw("nope-nope-nope", "second-pass-456").status_code == 400
          and pw("first-pass-123", "first-pass-123").status_code == 400
          and pw("first-pass-123", "short").status_code == 400
          and pw("first-pass-123", "OLGA").status_code == 400)
    r = pw("first-pass-123", "second-pass-456")
    check("change password: ok, this session keeps working", r.status_code == 200
          and client.get("/meters", headers=H(OLGA)).status_code == 200
          and client.get("/me", headers=H(OLGA)).json()["must_change_password"] is False, r.text)
    check("change password with an API token: 400",
          call("POST", "/me/password", VIEW, {"current_password": "a", "new_password": "b" * 12}).status_code == 400)

    # lockout
    codes = [login("viv", "wrong-password").status_code for _ in range(5)]
    r = login("viv", "viewer-password-1")
    check("5 wrong passwords lock the account: 429, also for the right one",
          codes == [401, 401, 401, 401, 429] and r.status_code == 429 and "try again in" in r.json()["detail"], (codes, r.text))
    users = {u["username"]: u for u in client.get("/users", headers=H(CHIEF)).json()["items"]}
    check("GET /users: locked shown, sessions counted, no hashes",
          users["viv"]["locked_until"] is not None and users["chief"]["sessions"] == 1
          and all("password_hash" not in u for u in users.values()) and list(users) == ["chief", "olga", "viv"], users)
    r = call("PATCH", "/users/viv", CHIEF, {"unlock": True})
    check("PATCH unlock: the right password works again", r.status_code == 200 and r.json()["locked_until"] is None
          and login("viv", "viewer-password-1").status_code == 200, r.text)
    check("old viewer session still open after unlock", client.get("/meters", headers=H(VIV)).status_code == 200)

    # role change, reset, disable end sessions
    r = call("PATCH", "/users/viv", CHIEF, {"role": "operator", "display_name": "Viv V"})
    check("PATCH role: the user's sessions end", r.status_code == 200 and r.json()["role"] == "operator"
          and r.json()["sessions_ended"] == 2 and client.get("/meters", headers=H(VIV)).status_code == 401, r.text)
    r = call("PATCH", "/users/viv", CHIEF, {"password": "reset-pass-789"})
    check("PATCH password (reset): must change at next sign-in",
          r.status_code == 200 and r.json()["must_change_password"] is True
          and login("viv", "viewer-password-1").status_code == 401
          and login("viv", "reset-pass-789").json()["must_change_password"] is True, r.text)
    r = call("PATCH", "/users/viv", CHIEF, {"enabled": False})
    check("PATCH enabled false: disabled, cannot sign in (same 401 as a wrong password)",
          r.status_code == 200 and r.json()["enabled"] is False and r.json()["sessions_ended"] == 1
          and login("viv", "reset-pass-789").json()["detail"] == "wrong user name or password", r.text)
    check("an admin cannot disable themself; the last admin keeps the role",
          call("PATCH", "/users/chief", CHIEF, {"enabled": False}).status_code == 400
          and call("PATCH", "/users/chief", CHIEF, {"role": "viewer"}).status_code == 400)
    check("PATCH: unknown user 404, nothing to change 400, operator 403",
          call("PATCH", "/users/nobody", CHIEF, {"role": "viewer"}).status_code == 404
          and call("PATCH", "/users/viv", CHIEF, {}).status_code == 400
          and call("PATCH", "/users/viv", OLGA, {"enabled": True}).status_code == 403)
    call("PATCH", "/users/viv", CHIEF, {"enabled": True})
    s = client.get("/users/viv/sessions", headers=H(CHIEF)).json()["items"]
    check("GET /users/{name}/sessions: newest first, ended ones marked",
          len(s) == 3 and all(x["state"] == "ended" for x in s) and s[0]["ip"] == "testclient", s)
    o2 = login("olga", "second-pass-456").json()["token"]
    r = client.post("/users/olga/logout", headers=H(CHIEF))
    check("POST /users/{name}/logout: signed out everywhere", r.status_code == 200 and r.json()["sessions_ended"] == 2
          and client.get("/me", headers=H(o2)).status_code == 401 and client.get("/me", headers=H(OLGA)).status_code == 401,
          r.text)

    # sign out, expiry, idle time
    t = login("olga", "second-pass-456").json()["token"]
    check("POST /logout: the token stops working", client.post("/logout", headers=H(t)).status_code == 200
          and client.get("/me", headers=H(t)).status_code == 401)
    check("POST /logout with an API token: 400", client.post("/logout", headers=H(VIEW)).status_code == 400)
    t = login("olga", "second-pass-456").json()["token"]
    conn.execute("UPDATE user_sessions SET last_seen_at = now() - interval '9 hours' WHERE token_hash = %s",
                 (hes_cli.hash_token(t),))
    check("idle 8 h: signed out", client.get("/me", headers=H(t)).status_code == 401)
    t = login("olga", "second-pass-456").json()["token"]
    conn.execute("UPDATE user_sessions SET expires_at = now() - interval '1 second' WHERE token_hash = %s",
                 (hes_cli.hash_token(t),))
    check("past its end (12 h): signed out", client.get("/me", headers=H(t)).status_code == 401)
    check("a made-up session token: 401", client.get("/me", headers=H("hesu_nope")).status_code == 401)

    ar = audit_rows(conn)
    logins = [(x[0], x[4], (x[5] or {}).get("reason")) for x in ar if x[2] == "login"]
    check("logins audited: ok and refused with the reason",
          ("chief", True, None) in logins and ("chief", False, "bad") in logins and ("viv", False, "locked") in logins
          and ("nobody", False, "bad") in logins, logins)
    acts = {x[2] for x in ar if x[0] in ("chief", "olga")}
    check("user changes, password change and sign-out audited",
          {"add-user", "set-user", "revoke-sessions", "change-password", "logout"} <= acts, acts)
    text = json.dumps([x[5] for x in ar])
    check("no password in the audit log",
          not any(p in text for p in ("chief-password-1", "first-pass-123", "second-pass-456", "reset-pass-789",
                                      "wrong-password", "viewer-password-1")) and '"password": "***"' in text)
    check("no password or session token stored as text",
          not q(conn, """SELECT 1 FROM users WHERE password_hash LIKE '%%pass%%' OR password_hash NOT LIKE 'scrypt$%%'"""))

ok = all(results)
print(f"\nALL {len(results)} PASSED" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
