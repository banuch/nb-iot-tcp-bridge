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
    for t in ("meter_scalers", "meter_profile_columns", "meter_objects", "audit_log", "api_tokens", "meter_traces", "meter_group_members", "jobs", "schedules", "meter_groups",
              "meter_events", "clock_checks", "load_profile", "readings", "meters", "model_objects", "meter_models",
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


app = hes_api.create_app(DB, tz="Asia/Kolkata")
with TestClient(app) as client, psycopg.connect(DB, autocommit=True) as conn:
    # ---------------------------------------------------------------- auth
    r = client.get("/health")
    check("health: no token needed, schema 8", r.status_code == 200 and r.json() == {"ok": True, "schema": 8}, r.text)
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
    check("meter list never carries the LLS password", "SuperSecretPw" not in r.text and "password" not in r.text)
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
          and m["latest_readings"][0]["name"] == "kWh import", r.text)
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
    check("job: source api, requested_by token name, priority 1", jr == [("api", "ops", "queued", 1)], jr)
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

ok = all(results)
print(f"\nALL {len(results)} PASSED" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
