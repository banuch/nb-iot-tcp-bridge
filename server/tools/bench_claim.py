"""Claim query benchmark: the claim before PR 4 (online ID array, per-meter subqueries)
against hes_service.Service.CLAIM_SQL (jobs side, index jobs_ready), on N seeded meters.

  python tools/bench_claim.py --db postgresql://postgres:PASSWORD@127.0.0.1:15432/hes_bench --meters 50000

The database must be a scratch database whose name contains "bench": its tables are
dropped and created again (hes_cli.py init-db). Cases, each with 4 finished jobs per
meter as history:
  all-due   every meter has an instant job due now (2 % of them asked for now, priority 10)
  few-due   200 meters have a job due now, the rest are due in 4 h
  half-off  every meter due, every second board offline
Each query runs inside EXPLAIN (ANALYZE, BUFFERS) in a transaction that is rolled back
(it locks a meter), --runs times; the table shows planning + execution time and shared
buffers touched (8 kB pages; hit = from memory).
"""
import argparse
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "hes"))
sys.path.insert(0, os.path.join(HERE, "..", "dlms_worker"))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

import hes_cli  # noqa: E402
import hes_service  # noqa: E402

OLD_SQL = """
    SELECT m.meter_id FROM meters m JOIN devices d USING (device_id)
     WHERE m.enabled AND d.enabled AND m.device_id = ANY(%(online)s)
       AND NOT m.meter_id = ANY(%(linked)s)
       AND EXISTS (SELECT 1 FROM jobs j WHERE j.meter_id = m.meter_id
                   AND j.status = 'queued' AND j.due_at <= now())
       AND NOT EXISTS (SELECT 1 FROM meter_leases l WHERE l.meter_id = m.meter_id
                       AND l.expires_at > now())
     ORDER BY (SELECT max(j.priority) FROM jobs j WHERE j.meter_id = m.meter_id
                 AND j.status = 'queued' AND j.due_at <= now()) DESC,
              (SELECT min(j.due_at) FROM jobs j WHERE j.meter_id = m.meter_id
                 AND j.status = 'queued' AND j.due_at <= now())
     LIMIT 1 FOR UPDATE OF m SKIP LOCKED"""


def seed(conn, n):
    print(f"seeding {n} boards and meters ...", flush=True)
    t = time.monotonic()
    conn.execute("INSERT INTO meter_models (model) VALUES ('BENCH')")
    conn.execute("""INSERT INTO devices (device_id, secret)
                    SELECT 'B' || g, 'secret-bench' FROM generate_series(1, %s) g""", (n,))
    conn.execute("""INSERT INTO meters (serial, model, device_id, online)
                    SELECT 'S' || g, 'BENCH', 'B' || g, true FROM generate_series(1, %s) g""", (n,))
    conn.execute("""INSERT INTO jobs (meter_id, kind, status, created_at, started_at, finished_at, due_at)
                    SELECT m.meter_id, 'instant', 'done', now() - k * interval '4 hours',
                           now() - k * interval '4 hours', now() - k * interval '4 hours' + interval '10 s',
                           now() - k * interval '4 hours'
                    FROM meters m, generate_series(1, 4) k""")
    print(f"  {time.monotonic() - t:.1f} s", flush=True)


def set_case(conn, case, n):
    conn.execute("DELETE FROM jobs WHERE status = 'queued'")
    conn.execute("UPDATE meters SET online = true")
    if case == "few-due":
        conn.execute("""INSERT INTO jobs (meter_id, kind, due_at)
                        SELECT meter_id, 'instant', CASE WHEN meter_id %% %s = 0 THEN now() - interval '1 minute'
                                                         ELSE now() + interval '4 hours' END
                        FROM meters""", (max(1, n // 200),))
    else:
        conn.execute("""INSERT INTO jobs (meter_id, kind, priority, due_at)
                        SELECT meter_id, 'instant', CASE WHEN meter_id % 50 = 0 THEN 10 ELSE 0 END,
                               now() - (meter_id % 600) * interval '1 second'
                        FROM meters""")
        if case == "half-off":
            conn.execute("UPDATE meters SET online = false WHERE meter_id % 2 = 0")
    conn.execute("ANALYZE jobs")
    conn.execute("ANALYZE meters")


def run(conn, sql, params, runs):
    times, bufs = [], []
    for _ in range(runs):
        out = {}
        try:
            with conn.transaction():
                plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params).fetchone()
                p = plan["QUERY PLAN"][0]
                out["ms"] = p["Planning Time"] + p["Execution Time"]
                top = p["Plan"]
                out["buf"] = top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)
                raise psycopg.Rollback()
        except psycopg.Rollback:
            pass
        times.append(out["ms"])
        bufs.append(out["buf"])
    times.sort()
    return statistics.median(times), times[max(0, int(len(times) * 0.95) - 1)], int(statistics.median(bufs))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="scratch database URL (its name must contain 'bench')")
    ap.add_argument("--meters", type=int, default=50000)
    ap.add_argument("--runs", type=int, default=15)
    a = ap.parse_args()
    if "bench" not in a.db.rsplit("/", 1)[-1]:
        raise SystemExit("refusing: the database name must contain 'bench' (its tables are dropped)")
    with psycopg.connect(a.db, autocommit=True) as c:
        c.execute("DROP SCHEMA public CASCADE")
        c.execute("CREATE SCHEMA public")
    if hes_cli.main(["--db", a.db, "init-db"]) != 0:
        raise SystemExit("init-db failed")
    conn = psycopg.connect(a.db, autocommit=True, row_factory=dict_row)
    seed(conn, a.meters)
    rows = []
    for case in ("all-due", "few-due", "half-off"):
        set_case(conn, case, a.meters)
        online = [r["device_id"] for r in conn.execute("SELECT device_id FROM meters WHERE online")]
        old = run(conn, OLD_SQL, {"online": online, "linked": []}, a.runs)
        new = run(conn, hes_service.Service.CLAIM_SQL, {"pend_on": [], "skip": [], "linked": []}, a.runs)
        rows.append((case, old, new))
        print(f"  {case}: old {old[0]:.1f} ms, new {new[0]:.2f} ms", flush=True)
    print(f"\n{a.meters} meters, {a.runs} runs each (ms = planning + execution; buffers = 8 kB pages)")
    print(f"{'case':10} {'old p50':>9} {'old p95':>9} {'old buf':>8} {'new p50':>9} {'new p95':>9} {'new buf':>8}")
    for case, old, new in rows:
        print(f"{case:10} {old[0]:9.1f} {old[1]:9.1f} {old[2]:8d} {new[0]:9.2f} {new[1]:9.2f} {new[2]:8d}")
    conn.close()


if __name__ == "__main__":
    main()
