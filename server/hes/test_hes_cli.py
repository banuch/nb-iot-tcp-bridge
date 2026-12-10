#!/usr/bin/env python3
"""Tests for hes_cli.py.

  python hes/test_hes_cli.py

Pure checks always run. Database checks run only when HES_TEST_DB points to
an EMPTY scratch PostgreSQL database (its tables are dropped first), e.g.
  HES_TEST_DB=postgresql://postgres:test@127.0.0.1:5432/hes_test
"""
import contextlib
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hes_cli  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok or detail == "" else f"   -> {detail}"))


def raises(fn, *args):
    try:
        fn(*args)
    except hes_cli.UsageError:
        return True
    return False


def run(*argv):
    """Run the CLI, return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hes_cli.main(["--db", DB, *argv])
    return code, out.getvalue(), err.getvalue()


HERE = os.path.dirname(os.path.abspath(__file__))
EXAMPLE = os.path.join(HERE, "..", "dlms_worker", "obis_list.example.json")

# ---------------- pure ------------------------------------------------------
with open(EXAMPLE, encoding="utf-8") as f:
    objs = hes_cli.parse_obis_list(json.load(f))
groups = {o[0]: o[3] for o in objs}
check("example OBIS list parses", len(objs) == 15)
check("read groups by class (register/clock/profile)",
      groups["1.0.32.7.0.255"] == "instant" and groups["0.0.1.0.0.255"] == "clock"
      and groups["1.0.99.1.0.255"] == "profile")
check("disabled entries kept as disabled", [o[4] for o in objs if o[0] == "1.0.99.1.0.255"] == [False])
check("bad OBIS rejected", raises(hes_cli.parse_obis_list, [{"obis": "1.0.32.7.0"}]))
check("OBIS part > 255 rejected", raises(hes_cli.parse_obis_list, [{"obis": "1.0.32.7.0.256"}]))
check("duplicate OBIS rejected", raises(hes_cli.parse_obis_list, [{"obis": "1.0.1.8.0.255"}] * 2))
check("unsupported class rejected", raises(hes_cli.parse_obis_list, [{"obis": "0.0.40.0.0.255", "class": 15}]))
check("read groups: name plate profile and configuration objects -> nameplate, the serial stays instant",
      hes_cli.read_group_of("0.0.94.91.10.255", 7) == "nameplate" and hes_cli.read_group_of("1.0.0.4.2.255", 1) == "nameplate"
      and hes_cli.read_group_of("1.0.0.2.0.255", 1) == "nameplate" and hes_cli.read_group_of("0.0.96.1.0.255", 1) == "instant"
      and hes_cli.read_group_of("0.0.94.91.9.255", 7) == "profile" and hes_cli.read_group_of("0.0.99.98.0.255", 7) == "events")
check("learn-model enables name plate objects", hes_cli.default_enabled("1.0.0.8.4.255", 1)
      and hes_cli.default_enabled("0.0.94.91.10.255", 7) and not hes_cli.default_enabled("0.0.96.2.0.255", 1))
check("durations parse: 30s 15m 4h 1d 1.5h",
      [hes_cli.parse_duration(x).total_seconds() for x in ("30s", "15m", "4h", "1d", "1.5h")]
      == [30, 900, 14400, 86400, 5400])
check("bad durations rejected", all(raises(hes_cli.parse_duration, x) for x in ("4", "4w", "h", "-1h", "")))
check("durations print compactly",
      [hes_cli.fmt_duration(hes_cli.parse_duration(x)) for x in ("240m", "1d", "90s", "1.5h")]
      == ["4h", "1d", "90s", "90m"])


def argparse_rejects(*argv):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            hes_cli.build_parser().parse_args(list(argv))
    except SystemExit:
        return True
    return False


check("schedule target: --group and --meter together rejected",
      argparse_rejects("add-schedule", "x", "--kind", "clock", "--every", "1h", "--group", "G", "--meter", "M"))
check("add-schedule needs --kind and --every", argparse_rejects("add-schedule", "x", "--every", "1h")
      and argparse_rejects("add-schedule", "x", "--kind", "clock"))
check("bad device ID rejected", raises(hes_cli.check_device_id, "bad id!"))
check("short secret rejected", raises(hes_cli.check_secret, "short"))
check("devices.json shape (localPort only when set)",
      hes_cli.devices_json([("A", "secret-a1", 4059), ("B", "secret-b1", None)])
      == {"A": {"secret": "secret-a1", "localPort": 4059}, "B": {"secret": "secret-b1"}})

with tempfile.TemporaryDirectory() as d:
    p = os.path.join(d, "devices.json")
    hes_cli.write_atomic(p, '{"x": 1}\n')
    hes_cli.write_atomic(p, '{"x": 2}\n')
    with open(p, encoding="utf-8") as f:
        check("atomic write replaces file, no temp left", f.read() == '{"x": 2}\n' and os.listdir(d) == ["devices.json"])

# ---------------- database --------------------------------------------------
DB = os.environ.get("HES_TEST_DB")
if not DB:
    print("SKIP  database tests (set HES_TEST_DB to an empty scratch database)")
else:
    import psycopg
    with psycopg.connect(DB, autocommit=True) as c:
        for t in ("meter_tariff", "obis_names", "meter_nameplate", "meter_log", "event_codes", "billing_current", "meter_scalers", "meter_profile_columns", "meter_objects", "audit_log", "user_sessions", "users", "api_tokens", "meter_traces", "meter_group_members", "meter_leases", "jobs", "schedules", "meter_groups", "meter_events", "clock_checks", "load_profile", "readings", "meters", "model_objects",
                  "meter_models", "devices", "schema_meta"):
            c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")

    code, out, _ = run("init-db")
    check("init-db creates schema", code == 0 and "schema ready" in out)
    check("init-db is idempotent", run("init-db")[0] == 0)

    code, out, _ = run("add-device", "DEV1")
    secret = out.split("secret: ")[1].split()[0] if "secret: " in out else ""
    check("add-device generates a 32-hex secret", code == 0 and len(secret) == 32)
    check("add-device with secret and legacy port", run("add-device", "DEV2", "--secret", "devtwo-secret",
                                                        "--local-port", "4060")[0] == 0)
    check("duplicate device fails cleanly", run("add-device", "DEV1")[0] == 1)
    check("duplicate legacy port fails cleanly",
          run("add-device", "DEV3", "--secret", "devthree-secret", "--local-port", "4060")[0] == 1)

    check("add-model from obis_list.json", run("add-model", "AVON-3P", "--list", EXAMPLE,
                                               "--manufacturer", "Avon")[0] == 0)
    check("add-model again without --replace fails", run("add-model", "AVON-3P", "--list", EXAMPLE)[0] == 2)
    check("add-model --replace", run("add-model", "AVON-3P", "--list", EXAMPLE, "--replace")[0] == 0)

    check("add-meter on DEV1", run("add-meter", "9120944", "--model", "AVON-3P", "--device", "DEV1",
                                   "--password", "Hello")[0] == 0)
    check("second meter on the same board fails", run("add-meter", "9120945", "--model", "AVON-3P",
                                                      "--device", "DEV1")[0] == 1)
    check("meter with unknown model fails", run("add-meter", "9120946", "--model", "NOPE")[0] == 1)
    code, out, _ = run("nameplate", "9120944")
    check("nameplate: none read yet", code == 0 and "no name plate read yet" in out, out)
    with psycopg.connect(DB, autocommit=True) as c:
        jobs_np = lambda serial: c.execute("""SELECT j.kind, j.source FROM jobs j JOIN meters m USING (meter_id)
                                              WHERE m.serial = %s AND j.kind = 'nameplate'""", (serial,)).fetchall()  # noqa: E731
        check("add-meter: no name plate objects in the model, no nameplate job", jobs_np("9120944") == [])
        c.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group)
                     VALUES ('AVON-3P', '0.0.94.91.10.255', 7, 'Name plate', 'nameplate')""")
        check("add-meter: a model with name plate objects queues a first nameplate read",
              run("add-meter", "NP1", "--model", "AVON-3P")[0] == 0 and jobs_np("NP1") == [("nameplate", "cli")],
              jobs_np("NP1"))
        mid = c.execute("SELECT meter_id FROM meters WHERE serial = '9120944'").fetchone()[0]
        c.execute("""INSERT INTO meter_nameplate (meter_id, vals, units, read_at, changed_at)
                     VALUES (%s, '{"1.0.0.2.0.255": "V1.2", "0.0.96.99.1.255": 7}', '{}', now(), now())""", (mid,))
        code, out, _ = run("nameplate", "9120944")
        check("nameplate: labelled values, then the others, with the read time",
              code == 0 and out.index("Meter firmware") < out.index("0.0.96.99.1.255") and "V1.2" in out
              and "last changed" in out, out)
        c.execute("DELETE FROM meter_nameplate")
        c.execute("DELETE FROM jobs WHERE kind = 'nameplate'")
        c.execute("DELETE FROM meters WHERE serial = 'NP1'")
        c.execute("DELETE FROM model_objects WHERE read_group = 'nameplate'")
    check("set-meter moves meter to DEV2", run("set-meter", "9120944", "--device", "DEV2")[0] == 0)

    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "devices.json")
        check("set-device --disable", run("set-device", "DEV1", "--disable")[0] == 0)
        run("export-devices", "--out", p)
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        check("export-devices: enabled boards only, with legacy port",
              data == {"DEV2": {"secret": "devtwo-secret", "localPort": 4060}})

        with open(p, "w", encoding="utf-8") as f:
            json.dump({"DEV9": {"secret": "devnine-secret", "localPort": 4070}}, f)
        check("import-devices", run("import-devices", p)[0] == 0)

    code, out, _ = run("list", "devices")
    check("list devices shows boards and meter", code == 0 and "DEV9" in out and "9120944" in out and "(3 rows)" in out)
    IMEI = "861234567890123"
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute("UPDATE devices SET imei = %s, ip_addr = '2405:203::10' WHERE device_id = 'DEV2'", (IMEI,))
    code, out, _ = run("rename-device", "DEV2", IMEI)
    with psycopg.connect(DB, autocommit=True) as c:
        moved = c.execute("""SELECT d.device_id, d.secret, d.local_port, d.imei, m.serial
                             FROM devices d LEFT JOIN meters m USING (device_id)
                             WHERE d.device_id IN ('DEV2', %s)""", (IMEI,)).fetchall()
    check("rename-device: the board keeps its secret, port and modem identity; its meter moves",
          code == 0 and moved == [(IMEI, "devtwo-secret", 4060, IMEI, "9120944")], (out, moved))
    check("rename-device: to an existing board is refused", run("rename-device", IMEI, "DEV9")[0] != 0)
    check("rename-device: an unknown board is refused", run("rename-device", "NOPE", "NOPE2")[0] != 0)
    code, out, _ = run("list", "devices")
    check("list devices shows IMEI and IP", code == 0 and IMEI in out and "2405:203::10" in out, out)
    check("rename-device back", run("rename-device", IMEI, "DEV2")[0] == 0)
    code, out, _ = run("list", "objects", "--model", "AVON-3P")
    check("list objects", code == 0 and "1.0.99.1.0.255" in out and "(15 rows)" in out)
    code, out, _ = run("list", "models")
    check("list models counts objects and meters", code == 0 and "AVON-3P" in out)

    code, out, _ = run("list", "schedules")
    check("init-db seeds the five default schedules, the daily / weekly ones in one 00:30 slot (schema 21)",
          code == 0 and "instant-4h" in out and "after last" in out and "profile-daily" in out
          and "3h" in out and "all meters" in out and "events-weekly" in out
          and "nameplate-daily" in out and "tariff-weekly" in out and "7d" in out
          and out.count("00:30") == 4 and not any(t in out for t in ("01:00", "02:00", "03:00"))
          and "(5 rows)" in out, out)
    check("add-group", run("add-group", "pilot", "--description", "first meters")[0] == 0)
    check("duplicate group rejected", run("add-group", "pilot")[0] == 2)
    code, out, _ = run("group-add", "pilot", "9120944")
    check("group-add", code == 0 and "1 meter(s) added, 1 in the group" in out)
    check("group-add unknown meter rejected", run("group-add", "pilot", "nope")[0] == 2)
    check("add-schedule for a group", run("add-schedule", "pilot-clock", "--kind", "clock", "--every", "4h",
                                          "--at", "00:00", "--spread", "30m", "--group", "pilot")[0] == 0)
    check("spread >= every rejected", run("add-schedule", "bad1", "--kind", "clock", "--every", "1h",
                                          "--at", "00:00", "--spread", "1h")[0] == 2)
    check("spread without --at rejected", run("add-schedule", "bad2", "--kind", "clock", "--every", "1h",
                                              "--spread", "5m")[0] == 2)
    check("every under 1m rejected", run("add-schedule", "bad3", "--kind", "clock", "--every", "30s")[0] == 2)
    check("set-schedule --no-at clears the spread", run("set-schedule", "pilot-clock", "--no-at")[0] == 0)
    check("set-schedule with no change rejected", run("set-schedule", "pilot-clock", "--no-at")[0] == 2)
    check("set-schedule --meter / --disable", run("set-schedule", "pilot-clock", "--meter", "9120944",
                                                  "--disable")[0] == 0)
    code, out, _ = run("list", "schedules")
    check("list schedules shows target and state",
          code == 0 and "meter 9120944" in out and "False" in out and "(6 rows)" in out)
    code, out, _ = run("list", "groups")
    check("list groups", code == 0 and "pilot" in out and "first meters" in out)
    code, out, _ = run("group-remove", "pilot", "9120944")
    check("group-remove", code == 0 and "1 meter(s) removed, 0 in the group" in out)
    check("delete-schedule", run("delete-schedule", "instant-4h")[0] == 0
          and run("delete-schedule", "instant-4h")[0] == 2)
    run("add-group", "tmp"); run("group-add", "tmp", "9120944")
    run("add-schedule", "tmp-clock", "--kind", "clock", "--every", "1d", "--group", "tmp")
    code, _, err = run("delete-group", "tmp")
    check("delete-group refused while a schedule targets it", code == 2 and "tmp-clock" in err, err)
    run("delete-schedule", "tmp-clock")
    code, out, _ = run("delete-group", "tmp")
    check("delete-group: membership goes, the meter stays",
          code == 0 and "1 meter(s) were in it" in out and run("delete-group", "tmp")[0] == 2
          and "9120944" in run("list", "meters")[1], out)
    run("init-db")
    code, out, _ = run("list", "schedules")
    check("init-db does not bring a deleted default back", "instant-4h" not in out and "profile-daily" in out)

    # ---- object lists and learned models (meter_objects filled as an objects job would)
    code, _, err = run("objects", "9120944")
    check("objects before any objects read: hint to enqueue one", code == 2 and "enqueue 9120944 objects" in err)
    check("enqueue objects accepted", run("enqueue", "9120944", "objects")[0] == 0)
    meter_list = [("0.0.40.0.0.255", 15, "Ch. 0 Current association"), ("0.0.96.1.0.255", 1, "Ch. 0 Device ID 1"),
                  ("0.0.1.0.0.255", 8, "Ch. 0 Clock object  #1"),
                  ("1.0.1.8.0.255", 3, "Ch. 0 Sum Li Active power+ (QI+QIV) Time integral 1"),
                  ("1.0.32.7.0.255", 3, "Ch. 0 L1 Voltage\n Inst. value"),
                  ("1.0.13.7.0.255", 4, "Ch. 0 Sum Li Power factor Inst. value"),     # class 3 in AVON-3P
                  ("0.0.96.11.0.255", 4, "Ch. 0 Event code  #1"),
                  ("1.0.99.1.0.255", 7, "Ch. 0 Load profile with recording period 1"),
                  ("1.0.99.2.0.255", 7, "Ch. 0 Load profile with recording period 2")]
    with psycopg.connect(DB) as c:
        mid = c.execute("SELECT meter_id FROM meters WHERE serial = '9120944'").fetchone()[0]
        for obis, cls, desc in meter_list:
            c.execute("INSERT INTO meter_objects (meter_id, obis, class_id, description) VALUES (%s, %s, %s, %s)",
                      (mid, obis, cls, desc))
        c.execute("UPDATE meters SET objects_read_at = now() WHERE meter_id = %s", (mid,))
    code, out, _ = run("objects", "9120944")
    check("objects: every object with its status against the model",
          code == 0 and "unreadable" in out and "AssociationLN" in out and "model_only" in out
          and "class_differs" in out and "meter_only" in out, out)
    code, out, _ = run("objects", "9120944", "--diff")
    lines = [ln for ln in out.splitlines() if ln[:1].isdigit()]
    check("objects --diff: no 'same' or unreadable rows, OBIS order",
          code == 0 and "unreadable" not in out and " same " not in out
          and lines[0].startswith("0.0.96.11.0.255") and any(ln.startswith("1.0.13.7.0.255") for ln in lines), out)
    code, out, _ = run("objects", "9120944", "--class", "7")
    check("objects --class 7: profiles only", code == 0 and "1.0.99.2.0.255" in out and "1.0.32.7.0.255" not in out,
          out)

    code, out, _ = run("learn-model", "L1", "--from-meter", "9120944", "--manufacturer", "Avon")
    check("learn-model creates a model from the readable objects", code == 0 and "8 objects, 6 enabled" in out, out)
    with psycopg.connect(DB) as c:
        lo = {r[0]: r[1:] for r in c.execute("SELECT obis, class_id, name, read_group, enabled, sort "
                                             "FROM model_objects WHERE model = 'L1'")}
    check("learn-model: AssociationLN left out, classes from the meter",
          "0.0.40.0.0.255" not in lo and lo["1.0.13.7.0.255"][0] == 4 and lo["1.0.99.1.0.255"][2] == "profile")
    check("learn-model: registers, clock, serial, block load on; event code, daily profile off",
          {o for o, v in lo.items() if v[3]} == {"0.0.96.1.0.255", "0.0.1.0.0.255", "1.0.1.8.0.255",
                                                 "1.0.32.7.0.255", "1.0.13.7.0.255", "1.0.99.1.0.255"}, lo)
    check("learn-model: names from the description, one line, no 'Ch. 0'",
          lo["1.0.32.7.0.255"][1] == "L1 Voltage Inst. value" and lo["0.0.1.0.0.255"][1] == "Clock object #1", lo)
    check("learn-model: sorted in OBIS order", sorted(lo, key=lambda o: lo[o][4])[:2] == ["0.0.1.0.0.255",
                                                                                          "0.0.96.1.0.255"], lo)
    check("learn-model: bad name rejected", run("learn-model", "bad name", "--from-meter", "9120944")[0] == 2)

    check("set-object --enable --name", run("set-object", "L1", "1.0.99.2.0.255", "--enable",
                                            "--name", "Daily load")[0] == 0)
    check("set-object --disable", run("set-object", "L1", "0.0.96.1.0.255", "--disable")[0] == 0)
    check("set-object unknown object / nothing to change rejected",
          run("set-object", "L1", "9.9.9.9.9.9", "--enable")[0] == 2 and run("set-object", "L1", "1.0.1.8.0.255")[0] == 2)
    with psycopg.connect(DB) as c:      # the meter's list changes: L1 voltage gone, L1 current new
        c.execute("DELETE FROM meter_objects WHERE meter_id = %s AND obis = '1.0.32.7.0.255'", (mid,))
        c.execute("""INSERT INTO meter_objects (meter_id, obis, class_id, description)
                     VALUES (%s, '1.0.31.7.0.255', 3, 'Ch. 0 L1 Current Inst. value')""", (mid,))
    code, out, _ = run("learn-model", "L1", "--from-meter", "9120944")
    with psycopg.connect(DB) as c:
        lo = {r[0]: r[1:] for r in c.execute("SELECT obis, name, enabled FROM model_objects WHERE model = 'L1'")}
    check("learn-model again merges: new object added, your choices kept, missing one kept",
          code == 0 and "merged" in out and "1 added" in out and "1 not in the meter, kept" in out
          and lo["1.0.99.2.0.255"] == ("Daily load", True) and lo["0.0.96.1.0.255"][1] is False
          and lo["1.0.31.7.0.255"][1] is True and "1.0.32.7.0.255" in lo, (out, lo))
    code, out, _ = run("learn-model", "L1", "--from-meter", "9120944", "--prune")
    with psycopg.connect(DB) as c:
        gone = c.execute("SELECT count(*) FROM model_objects WHERE model = 'L1' AND obis = '1.0.32.7.0.255'").fetchone()[0]
        au = c.execute("SELECT action, target FROM audit_log WHERE action IN ('learn-model', 'set-object')").fetchall()
    check("learn-model --prune removes objects the meter no longer has", code == 0 and "removed" in out and gone == 0,
          out)
    with psycopg.connect(DB) as c:
        c.execute("""INSERT INTO meter_objects (meter_id, obis, class_id) VALUES (%s, '1.0.94.91.0.255', 7),
                     (%s, '1.0.94.91.3.255', 7)""", (mid, mid))
        c.execute("INSERT INTO meter_scalers (meter_id, obis, scaler, unit) VALUES (%s, '1.0.32.7.0.255', 0.01, 35)",
                  (mid,))
    code, out, _ = run("learn-model", "L2", "--from-meter", "9120944")
    check("learn-model: IS 15959 instant + scaler profile set when the meter has both",
          code == 0 and "instantaneous profile 1.0.94.91.0.255" in out, out)
    code, out, _ = run("list", "models")
    check("list models: instant_via column", code == 0 and "instant_via" in out and "1.0.94.91.0.255" in out
          and "registers" in out, out)
    code, out, _ = run("set-model", "L1", "--instant-profile", "1.0.94.91.0.255")
    check("set-model --instant-profile", code == 0 and "through profile 1.0.94.91.0.255" in out, out)
    code, out, _ = run("set-model", "L1", "--no-instant-profile")
    check("set-model --no-instant-profile", code == 0 and "register by register" in out, out)
    code, out, _ = run("set-model", "L1", "--tod-zones", "position")
    check("set-model --tod-zones position", code == 0 and "time-of-day zones by position" in out, out)
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            bad = run("set-model", "L1", "--tod-zones", "slot")[0]
    except SystemExit as ex:          # argparse rejects a value outside its choices
        bad = ex.code
    check("set-model --tod-zones: only selector / position", bad == 2)
    check("set-model: bad OBIS, unknown model, nothing to change rejected",
          run("set-model", "L1", "--instant-profile", "1.0.94")[0] == 2
          and run("set-model", "NOPE", "--no-instant-profile")[0] == 2 and run("set-model", "L1")[0] == 2)
    code, out, _ = run("forget-layout", "9120944")
    check("forget-layout drops the meter's cached scalers", code == 0 and "1 scaler(s) dropped" in out, out)
    check("learn-model and set-object are audited",
          au.count(("learn-model", "L1")) == 3 and au.count(("set-object", "L1")) == 2, au)
    with psycopg.connect(DB) as c:
        au = c.execute("SELECT action, target FROM audit_log WHERE action IN ('set-model', 'forget-layout')").fetchall()
    check("set-model and forget-layout are audited",
          au.count(("set-model", "L1")) == 3 and au.count(("forget-layout", "9120944")) == 1, au)

    code, out, _ = run("add-token", "grafana", "--role", "viewer", "--expires", "90d")
    token = out.split("token: ")[1].split()[0] if "token: " in out else ""
    check("add-token prints an hes_ token once", code == 0 and token.startswith("hes_") and len(token) > 40
          and "expires in 90d" in out)
    check("duplicate token name rejected", run("add-token", "grafana", "--role", "admin")[0] == 2)
    check("bad token name rejected", run("add-token", "bad name", "--role", "viewer")[0] == 2)
    check("unknown role rejected", argparse_rejects("add-token", "x", "--role", "root"))
    with psycopg.connect(DB) as c:
        h = c.execute("SELECT token_hash FROM api_tokens WHERE name = 'grafana'").fetchone()[0]
    check("only the SHA-256 of the token is stored", bytes(h) == hes_cli.hash_token(token))
    run("add-token", "ops", "--role", "operator")
    check("revoke-token", run("revoke-token", "ops")[0] == 0 and run("revoke-token", "ops")[0] == 2)
    code, out, _ = run("list", "tokens")
    check("list tokens shows role and state", code == 0 and "grafana" in out and "viewer" in out
          and "active" in out and "revoked" in out and "(2 rows)" in out)

    with psycopg.connect(DB) as c:
        rows = c.execute("SELECT actor, source, action, target, details::text, ok FROM audit_log").fetchall()
    actions = [r[2] for r in rows]
    check("audit: one row per successful change, none for failed ones",
          actions.count("add-device") == 2 and actions.count("add-meter") == 2 and actions.count("add-token") == 2
          and actions.count("revoke-token") == 1 and "list" not in actions and "audit" not in actions)
    check("audit: actor is the OS user, source cli, target named",
          all(r[0] == (hes_cli.os_user() or "unknown") and r[1] == "cli" and r[5] for r in rows)
          and ("add-meter", "9120944") in [(r[2], r[3]) for r in rows])
    text = " ".join(r[4] or "" for r in rows)
    check("audit: no secrets, passwords or tokens in details",
          "devtwo-secret" not in text and "Hello" not in text and token not in text and '"password": "***"' in text)
    code, out, _ = run("audit", "--action", "add-token")
    check("audit command filters by action", code == 0 and "grafana" in out and "(2 rows)" in out)

    with psycopg.connect(DB) as c:
        mid = c.execute("SELECT meter_id FROM meters WHERE serial = '9120944'").fetchone()[0]
        c.execute("INSERT INTO jobs (meter_id, kind) VALUES (%s, 'instant')", (mid,))
        try:
            with c.transaction():
                c.execute("INSERT INTO jobs (meter_id, kind) VALUES (%s, 'instant')", (mid,))
            dup = False
        except psycopg.errors.UniqueViolation:
            dup = True
        check("jobs: one open job per meter and kind", dup)
        c.execute("INSERT INTO readings (ts, meter_id, obis, value, unit) VALUES (now(), %s, '1.0.1.8.0.255', 23640810, 'Wh')",
                  (mid,))
        c.execute("""INSERT INTO load_profile (ts, meter_id, profile_obis, vals, units)
                     VALUES ('2026-11-30 00:15+05:30', %s, '1.0.99.1.0.255', '{"1.0.1.29.0.255": 120}', '{"1.0.1.29.0.255": "Wh"}')""",
                  (mid,))
        check("readings and load_profile accept rows", True)
        c.execute("INSERT INTO readings (ts, meter_id, obis, value) VALUES (now(), %s, '1.0.0.140.14.255', 5)", (mid,))
        c.commit()
        name = lambda k, m="": c.execute("SELECT obis_name(%s, %s)", (k, m)).fetchone()[0]  # noqa: E731
        check("obis_names: IS 15959 names seeded", c.execute("SELECT count(*) FROM obis_names").fetchone()[0] >= 170
              and name("1.0.1.8.0.255") == "Active energy import" and name("1.0.32.7.0.255") == "Voltage R")
        check("obis_name: :5 is the time, other attributes named", name("1.0.1.6.0.255:5") == "MD kW time"
              and name("1.0.1.6.0.255:2") == "MD kW (attribute 2)" and name("1.0.0.140.14.255") is None)

    code, out, _ = run("readings", "9120944")
    check("readings: names from obis_names", code == 0 and "Active energy import" in out, out)
    code, out, _ = run("names", "--search", "voltage r")
    check("names --search", code == 0 and "1.0.32.7.0.255" in out and "standard" in out and "(2 rows)" in out, out)
    code, out, _ = run("names", "--unnamed", "9120944")
    check("names --unnamed: stored codes without a name", code == 0 and "1.0.0.140.14.255" in out
          and "1.0.1.8.0.255" not in out and "(1 rows)" in out, out)
    check("set-name: bad code, empty name, unknown model refused",
          run("set-name", "1.0.1.8", "x")[0] == 2 and run("set-name", "1.0.1.8.0.255", " ")[0] == 2
          and run("set-name", "1.0.1.8.0.255", "x", "--model", "NOPE")[0] == 2)
    check("set-name edits the general name", run("set-name", "1.0.1.8.0.255", "Import kWh")[0] == 0)
    code, out, _ = run("names", "--search", "1.0.1.8.0")
    check("names: edited row keeps its IS 15959 name", "Import kWh" in out and "edited" in out
          and "Active energy import" in out, out)
    run("init-db")
    check("init-db keeps an edited name", "Import kWh" in run("readings", "9120944")[1])
    check("set-name --model overrides for that model", run("set-name", "1.0.1.8.0.255", "AVON kWh", "--model", "AVON-3P")[0] == 0
          and "AVON kWh" in run("readings", "9120944")[1] and "model" in run("names", "--model", "AVON-3P", "--search", "1.0.1.8.0")[1])
    code, out, _ = run("unset-name", "1.0.1.8.0.255", "--model", "AVON-3P")
    check("unset-name --model removes the model's name", code == 0 and "removed" in out
          and "Import kWh" in run("readings", "9120944")[1])
    code, out, _ = run("unset-name", "1.0.1.8.0.255")
    check("unset-name of an IS 15959 code resets it", code == 0 and "reset" in out
          and "Active energy import" in run("readings", "9120944")[1])
    check("set-name names an unknown code", run("set-name", "1.0.0.140.14.255", "Avon register 14")[0] == 0
          and "(0 rows)" in run("names", "--unnamed", "9120944")[1])
    code, out, _ = run("unset-name", "1.0.0.140.14.255")
    check("unset-name removes a custom name; again: not found", code == 0 and "removed" in out
          and run("unset-name", "1.0.0.140.14.255")[0] == 2)
    with psycopg.connect(DB) as c:
        acts = [r[0] for r in c.execute("SELECT action FROM audit_log WHERE action IN ('set-name', 'unset-name') AND ok")]
    check("set-name / unset-name audited", acts.count("set-name") == 3 and acts.count("unset-name") == 3, acts)

    # ---------------- users (username + password sign-in) ----------------
    def run_pw(password, *argv):
        old = sys.stdin
        sys.stdin = io.StringIO(password + "\n")
        try:
            return run(*argv, "--password-stdin")
        finally:
            sys.stdin = old

    code, out, _ = run_pw("first-admin-pw", "add-user", "Root", "--role", "admin", "--display-name", "First Admin")
    check("add-user: the first admin, name stored in lower case", code == 0 and "user root (admin) added" in out, out)
    with psycopg.connect(DB) as c:
        ph, mc, dn = c.execute("SELECT password_hash, must_change_password, display_name FROM users WHERE username = 'root'").fetchone()
    check("only a salted scrypt hash of the password is stored",
          ph.startswith("scrypt$") and "first-admin-pw" not in ph and hes_cli.verify_password("first-admin-pw", ph)
          and not hes_cli.verify_password("first-admin-px", ph) and mc is False and dn == "First Admin")
    check("same password, different hash (salt)", hes_cli.hash_password("abcdefghijk") != hes_cli.hash_password("abcdefghijk"))
    check("password rules: short, the user name -> refused",
          run_pw("short", "add-user", "ann", "--role", "viewer")[0] == 2
          and run_pw("annannannann", "add-user", "annannannann", "--role", "viewer")[0] == 2)
    check("bad user name refused", run_pw("good-password-1", "add-user", "bad name", "--role", "viewer")[0] == 2)
    check("duplicate user refused (any case)", run_pw("good-password-1", "add-user", "ROOT", "--role", "viewer")[0] == 2)
    check("user name of an existing token refused, and token name of a user",
          run_pw("good-password-1", "add-user", "grafana", "--role", "viewer")[0] == 2
          and run("add-token", "root", "--role", "viewer")[0] == 2)
    check("add-user --must-change", run_pw("operator-pw-1", "add-user", "ann", "--role", "operator", "--must-change")[0] == 0)
    check("set-user --role / --display-name", run("set-user", "ann", "--role", "viewer", "--display-name", "Ann B")[0] == 0)
    check("the last admin cannot be demoted or disabled",
          run("set-user", "root", "--role", "viewer")[0] == 2 and run("set-user", "root", "--disable")[0] == 2)
    with psycopg.connect(DB, autocommit=True) as c:
        r = hes_cli.login_user(c, "ann", "operator-pw-1", "10.0.0.1", "test")
        check("login_user: a session token, must change password",
              r["token"].startswith("hesu_") and r["role"] == "viewer" and r["must_change_password"] is True)
        sh = c.execute("SELECT token_hash FROM user_sessions WHERE session_id = %s", (r["session_id"],)).fetchone()[0]
        check("only the SHA-256 of the session token is stored", bytes(sh) == hes_cli.hash_token(r["token"]))
        for _ in range(4):
            try:
                hes_cli.login_user(c, "ann", "wrong-password")
            except hes_cli.LoginRefused as e:
                last = e.reason
        check("4 wrong passwords: refused, not locked", last == "bad")
        try:
            hes_cli.login_user(c, "ann", "wrong-password")
        except hes_cli.LoginRefused as e:
            last = e.reason
        check("5th wrong password locks the account", last == "locked")
        try:
            hes_cli.login_user(c, "ann", "operator-pw-1"); last = "ok"
        except hes_cli.LoginRefused as e:
            last = e.reason
        check("locked: even the right password is refused", last == "locked")
    code, out, _ = run("list", "users")
    check("list users: state locked, one session", code == 0 and "locked" in out and "root" in out, out)
    check("set-user --unlock", run("set-user", "ann", "--unlock")[0] == 0)
    with psycopg.connect(DB, autocommit=True) as c:
        check("unlocked: the right password works", hes_cli.login_user(c, "ann", "operator-pw-1")["username"] == "ann")
        n_open = c.execute("SELECT count(*) FROM user_sessions WHERE revoked_at IS NULL").fetchone()[0]
    code, out, _ = run_pw("new-password-22", "set-password", "ann")
    check("set-password ends the user's sessions", code == 0 and f"{n_open} session(s) ended" in out, out)
    with psycopg.connect(DB, autocommit=True) as c:
        try:
            hes_cli.login_user(c, "ann", "operator-pw-1"); last = "ok"
        except hes_cli.LoginRefused as e:
            last = e.reason
        check("old password refused after set-password", last == "bad")
        hes_cli.login_user(c, "ann", "new-password-22")
    check("revoke-sessions", "1 session(s) of ann ended" in run("revoke-sessions", "ann")[1])
    check("set-user --disable", run("set-user", "ann", "--disable")[0] == 0)
    with psycopg.connect(DB, autocommit=True) as c:
        try:
            hes_cli.login_user(c, "ann", "new-password-22"); last = "ok"
        except hes_cli.LoginRefused as e:
            last = e.reason
        check("disabled: the right password is refused like a wrong one", last == "bad")
        try:
            hes_cli.login_user(c, "nobody", "whatever-pass"); last = "ok"
        except hes_cli.LoginRefused as e:
            last = (e.reason, str(e))
        check("unknown user: the same answer", last == ("bad", "wrong user name or password"))
        rows = c.execute("""SELECT action, target, details::text FROM audit_log
                            WHERE action IN ('add-user', 'set-user', 'set-password', 'revoke-sessions')
                            ORDER BY ts""").fetchall()
    text = " ".join(r[2] or "" for r in rows)
    check("user changes audited, passwords never",
          [r[0] for r in rows].count("add-user") == 2 and ("set-password", "ann") in [(r[0], r[1]) for r in rows]
          and '"state": "disabled"' in text and "pw" not in text.replace("password_stdin", ""), rows)

ok = all(results)
print(f"\nALL {len(results)} PASSED" if ok else "\nFAILED")
sys.exit(0 if ok else 1)
