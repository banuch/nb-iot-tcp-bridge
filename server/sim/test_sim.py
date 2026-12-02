#!/usr/bin/env python3
"""Test of the meter simulator + load test: 3 simulated meters with a 0.3 s round trip
go through the real broker and hes_service.py; then a run where half the visits lose
the link and one board stays offline: the online meters' jobs must all end done.

  HES_TEST_DB=postgresql://postgres:PASSWORD@127.0.0.1:55432/hes_test python sim/test_sim.py

HES_TEST_DB must point to an EMPTY scratch database: its tables are dropped.
Without it the test is skipped.
"""
import contextlib
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DB = os.environ.get("HES_TEST_DB")
if not DB:
    print("SKIP  simulator test (set HES_TEST_DB to an empty scratch database)")
    sys.exit(0)

import psycopg  # noqa: E402

import load_test  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
    if not ok and detail:
        print(f"      {detail}")


def run(out, *argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = load_test.main(["--db", DB, "--port", "15200", "--out", out, "--sample", "0.5", *argv])
    with open(out + ".json", encoding="utf-8") as f:
        return code, json.load(f), buf.getvalue()


def q(sql, *args):
    with psycopg.connect(DB) as c:
        return c.execute(sql, args).fetchall()


def main():
    with psycopg.connect(DB, autocommit=True) as c:
        for t in load_test.HES_TABLES:
            c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    tmp = tempfile.mkdtemp()

    # ---- guard: a database with real meters is refused
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute("CREATE TABLE meters (serial text)")
        c.execute("INSERT INTO meters VALUES ('9120944')")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            load_test.main(["--db", DB, "--meters", "1"])
        refused = False
    except SystemExit as ex:
        refused = "not SIM meters" in str(ex)
    check("database with real meters is refused", refused)
    with psycopg.connect(DB, autocommit=True) as c:
        c.execute("DROP TABLE meters")

    # ---- 3 meters, 0.3 s per reply, 2 cycles
    code, rep, out = run(os.path.join(tmp, "a"), "--meters", "3", "--rtt", "0.3", "--jitter", "0", "--workers", "2",
                         "--cycles", "2")
    cyc = rep["cycles"]
    check("exit 0, two cycles", code == 0 and len(cyc) == 2, out[-2000:])
    check("all 6 jobs done in each cycle", all(c["done"] == 6 and c["failed"] == 0 for c in cyc),
          [(c["done"], c["failed"], c["errors"]) for c in cyc])
    check("each cycle stores 58 instant values per meter", all(c["rows"]["readings"] == 3 * 58 for c in cyc),
          [c["rows"] for c in cyc])
    check("cycle 1 backfills a day of block load rows (48-49 per meter + instant row)",
          3 * 48 <= cyc[0]["rows"]["load_profile"] <= 3 * 51, cyc[0]["rows"])
    v1, v2 = cyc[0]["visit_s"]["p50"], cyc[1]["visit_s"]["p50"]
    check("round trip delay applied (visit >= 10 x 0.3 s)", v2 and v2 >= 3.0, (v1, v2))
    check("cached layout: steady visit shorter than the first", v1 and v2 and v2 < v1, (v1, v2))
    rd = dict((r[0], r[1:]) for r in q("""SELECT r.obis, r.value, r.value_text, r.unit FROM readings r
                                         JOIN meters m USING (meter_id) WHERE m.serial = 'SIM00002'
                                         ORDER BY r.ts DESC"""))
    check("serial read from the simulated meter", rd.get("0.0.96.1.0.255", (None, None))[1] == "SIM00002", rd.get("0.0.96.1.0.255"))
    volt = rd.get("1.0.32.7.0.255", (None,))[0]
    check("voltage scaled and plausible (150-300 V)", volt is not None and 150 <= volt <= 300, rd.get("1.0.32.7.0.255"))
    drift = q("SELECT max(abs(drift_s)) FROM clock_checks")[0][0]
    check("meter clocks within the simulated drift", drift is not None and drift <= 25, drift)
    check("report written", os.path.exists(os.path.join(tmp, "a.md")) and "What the last cycle means" in
          open(os.path.join(tmp, "a.md"), encoding="utf-8").read())

    # ---- link drops on half the visits: retries still finish everything
    code, rep, out = run(os.path.join(tmp, "b"), "--meters", "4", "--rtt", "0.1", "--jitter", "0", "--workers", "3",
                         "--cycles", "1", "--kinds", "instant", "--drop-rate", "0.5", "--offline", "0.25",
                         "--seed", "7", "--", "--retry-base", "1", "--frame-timeout", "3")
    c = rep["cycles"][0] if rep["cycles"] else {}
    check("drops: every job of the 3 online meters done after retries",
          code == 0 and c.get("done") == 3 and c.get("failed") == 0, (c.get("done"), c.get("failed"), c.get("errors")))
    check("offline meter: its job left waiting, cycle still ends", c.get("offline_left") == 1, c.get("offline_left"))
    check("drops: some jobs needed a retry", c.get("retried", 0) >= 1, c.get("errors"))

    print(f"\nALL {len(results)} PASSED" if all(results) else f"\n{results.count(False)} of {len(results)} FAILED")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
