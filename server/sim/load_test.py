#!/usr/bin/env python3
"""Load test: N simulated meters through the real broker and HES service.

Sets up a scratch database (SIM meters on an AVON-like model that reads instant values
through the instantaneous profile), starts its own broker on other ports, the meter
simulator (sim/meter_sim.py) and hes_service.py, then runs read cycles: each cycle
queues one job of each --kinds for every meter at once and waits until all are done
or failed. The report (markdown + JSON) gives per cycle: job and visit times, queue
wait, throughput, worker use, CPU per visit (service, Postgres), memory, rows and
bytes stored, events, and what that means for --target meters.

  python sim/load_test.py --db postgresql://hes:...@127.0.0.1/hes_test --meters 100 --rtt 5.1 --workers 20

The database must be a scratch one: its HES tables are dropped. The test refuses a
database that holds meters whose serial does not start with SIM. Cycle 1 reads the
profile layouts (columns, scalers) and caches them; later cycles show steady state.
"""
import argparse
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone

import psycopg

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(SERVER, "hes"))
sys.path.insert(0, HERE)

import hes_cli  # noqa: E402
from meter_sim import load_fixture  # noqa: E402

HES_TABLES = ("meter_scalers", "meter_profile_columns", "meter_objects", "audit_log", "api_tokens", "meter_traces",
              "meter_group_members", "jobs", "schedules", "meter_groups", "meter_events", "clock_checks",
              "load_profile", "readings", "meters", "model_objects", "meter_models", "devices", "schema_meta")
SIZE_TABLES = ("readings", "load_profile", "clock_checks", "jobs", "meter_events")
MODEL = "SIM-AVON"


# ------------------------------------------------------------------ process stats
class Proc:
    """CPU seconds and RSS of a process (Linux /proc, else psutil, else None)."""
    TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

    def __init__(self, pid):
        self.pid = pid

    def cpu(self):
        try:
            with open(f"/proc/{self.pid}/stat") as f:
                p = f.read().rsplit(")", 1)[1].split()
            return (int(p[11]) + int(p[12])) / self.TICK
        except OSError:
            pass
        try:
            import psutil
            t = psutil.Process(self.pid).cpu_times()
            return t.user + t.system
        except Exception:
            return None

    def rss_mb(self):
        try:
            with open(f"/proc/{self.pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024
        except OSError:
            pass
        try:
            import psutil
            return psutil.Process(self.pid).memory_info().rss / 2**20
        except Exception:
            return None


def postgres_cpu():
    """CPU seconds of all local postgres processes (Linux only; None elsewhere)."""
    if not os.path.isdir("/proc/self"):
        return None
    total, found = 0.0, False
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                s = f.read()
        except OSError:
            continue
        name = s[s.index("(") + 1:s.rindex(")")]
        if name.startswith("postgres"):
            p = s.rsplit(")", 1)[1].split()
            total += (int(p[11]) + int(p[12])) / Proc.TICK
            found = True
    return total if found else None


def pct(values, p):
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, max(0, math.ceil(p / 100 * len(v)) - 1))]


def r1(x):
    return None if x is None else round(x, 1)


# ------------------------------------------------------------------ setup
def wipe(conn):
    has = conn.execute("SELECT to_regclass('meters') IS NOT NULL").fetchone()[0]
    if has:
        n = conn.execute("SELECT count(*) FROM meters WHERE serial NOT LIKE 'SIM%'").fetchone()[0]
        if n:
            raise SystemExit(f"refusing: this database has {n} meter(s) that are not SIM meters")
    for t in HES_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")


def cli(db, *argv):
    code = hes_cli.main(["--db", db, *argv])
    if code:
        raise SystemExit(f"hes_cli {' '.join(argv)} failed ({code})")


def setup(a, tmp):
    with psycopg.connect(a.db, autocommit=True) as c:
        wipe(c)
    cli(a.db, "init-db")
    fx = load_fixture(a.fixture)
    serials = [f"SIM{i:05d}" for i in range(1, a.meters + 1)]
    with psycopg.connect(a.db) as c:
        c.execute("DELETE FROM schedules")              # cycles are queued by this script
        c.execute("""INSERT INTO meter_models (model, manufacturer, description, instant_profile, scaler_profile)
                     VALUES (%s, 'simulated', 'AVON 3-phase layout (sim/avon3p.json)', %s, %s)""",
                  (MODEL, fx["instant_profile"]["obis"], fx["scaler_profile"]["obis"]))
        with c.cursor() as cur:
            cur.executemany("""INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
                               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                            [(MODEL, o, cls, name, grp, en, i) for i, (o, cls, name, grp, en) in enumerate(fx["model"])])
            cur.executemany("INSERT INTO devices (device_id, secret) VALUES (%s, %s)",
                            [(s, f"sim-secret-{s}") for s in serials])
            cur.executemany("""INSERT INTO meters (serial, model, device_id, password)
                               VALUES (%s, %s, %s, 'Hello')""", [(s, MODEL, s) for s in serials])
    devices = os.path.join(tmp, "devices.json")
    cli(a.db, "export-devices", "--out", devices)
    return devices, serials


def start(a, tmp, devices):
    dev, router, status = a.port, a.port + 1, a.port + 2
    logs = {k: open(os.path.join(tmp, f"{k}.log"), "w+", encoding="utf-8") for k in ("broker", "sim", "service")}
    procs = {}
    procs["broker"] = subprocess.Popen(
        ["node", os.path.join(SERVER, "bridge_broker.js"), devices],
        env={**os.environ, "DEVICE_PORT": str(dev), "DEVICE_HOST": "127.0.0.1", "ROUTER_PORT": str(router),
             "STATUS_PORT": str(status), "LOG_FRAMES": "0", "RELOAD_POLL_MS": "0", "DEVICE_IDLE_MS": "0"},
        stdout=logs["broker"], stderr=subprocess.STDOUT)
    time.sleep(1.0)
    procs["sim"] = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "meter_sim.py"), "--devices", devices, "--broker", f"127.0.0.1:{dev}",
         "--rtt", str(a.rtt), "--jitter", str(a.jitter), "--first-delay", str(a.first_delay),
         "--drop-rate", str(a.drop_rate),
         "--mute-rate", str(a.mute_rate), "--offline", str(a.offline), "--ramp", str(min(30.0, a.meters * 0.05)),
         "--fixture", a.fixture, "--seed", str(a.seed), "--stats-every", "30"],
        stdout=logs["sim"], stderr=subprocess.STDOUT)
    want = a.meters - round(a.meters * a.offline)
    end = time.monotonic() + 60 + a.meters * 0.1
    online = 0
    while time.monotonic() < end:
        try:
            data = json.load(urllib.request.urlopen(f"http://127.0.0.1:{status}/devices", timeout=5))
            online = sum(1 for d in data if d["online"])
        except OSError:
            pass
        if online >= want:
            break
        time.sleep(0.5)
    print(f"boards online: {online}/{a.meters}")
    procs["service"] = subprocess.Popen(
        [sys.executable, os.path.join(SERVER, "hes", "hes_service.py"), "--db", a.db,
         "--router", f"127.0.0.1:{router}", "--broker-status", f"http://127.0.0.1:{status}",
         "--workers", str(a.workers), "--schedule-every", "3600", "--prune-every", "0",
         "--backfill-days", "1", *a.service_args],
        stdout=logs["service"], stderr=subprocess.STDOUT)
    time.sleep(3.0)                   # service connects, follows the broker's online list
    return procs, logs, online


def stop(procs):
    for k in ("service", "sim", "broker"):
        p = procs.get(k)
        if p and p.poll() is None:
            p.terminate()
    for p in procs.values():
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()


# ------------------------------------------------------------------ cycles
def table_bytes(c):
    return {t: c.execute("SELECT pg_total_relation_size(%s)", (t,)).fetchone()[0] for t in SIZE_TABLES}


def counts(c):
    return {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("readings", "load_profile", "clock_checks")}


SEEN_ONLINE = set()          # boards that have been online at some point of the run


def online_devices(a):
    try:
        data = json.load(urllib.request.urlopen(f"http://127.0.0.1:{a.port + 2}/devices", timeout=5))
        return [d["deviceId"] for d in data if d["online"]]
    except OSError:
        return []


def run_cycle(a, c, n, procs):
    kinds = [k.strip() for k in a.kinds.split(",") if k.strip()]
    svc, broker = Proc(procs["service"].pid), Proc(procs["broker"].pid)
    before_bytes, before_rows = table_bytes(c), counts(c)
    first_job = c.execute("SELECT coalesce(max(job_id), 0) + 1 FROM jobs").fetchone()[0]
    events_from = c.execute("SELECT now()").fetchone()[0]
    cpu0, pg0, t0 = svc.cpu(), postgres_cpu(), time.monotonic()
    with c.transaction():
        for k in kinds:
            c.execute("""INSERT INTO jobs (meter_id, kind, due_at)
                         SELECT meter_id, %s, now() + random() * %s * interval '1 second' FROM meters""",
                      (k, a.spread))
    total = c.execute("SELECT count(*) FROM jobs WHERE job_id >= %s", (first_job,)).fetchone()[0]
    print(f"cycle {n}: {total} jobs queued ({', '.join(kinds)} x {a.meters} meters)")
    running, last_print, rss = [], 0.0, []
    while True:
        SEEN_ONLINE.update(online_devices(a))     # a board that dropped its link counts as online
        online = sorted(SEEN_ONLINE)
        row = c.execute("""SELECT count(*) FILTER (WHERE j.status = 'queued' AND m.device_id = ANY(%s)),
                                  count(*) FILTER (WHERE j.status = 'queued'),
                                  count(DISTINCT j.meter_id) FILTER (WHERE j.status = 'running'),
                                  count(*) FILTER (WHERE j.status = 'done'),
                                  count(*) FILTER (WHERE j.status = 'failed')
                           FROM jobs j JOIN meters m USING (meter_id) WHERE j.job_id >= %s""",
                        (online, first_job)).fetchone()
        queued, queued_all, run, done, failed = row
        running.append(run)
        rss.append(svc.rss_mb())
        el = time.monotonic() - t0
        if el - last_print >= 30:
            print(f"  {el:6.0f} s  queued {queued_all}  running visits {run}  done {done}  failed {failed}")
            last_print = el
        if queued + run == 0 and el > 1:          # what is left belongs to meters never online
            break
        if el > a.cycle_timeout:
            print(f"  cycle timeout after {el:.0f} s")
            break
        if procs["service"].poll() is not None:
            print("  service exited")
            break
        time.sleep(a.sample)
    wall = time.monotonic() - t0
    cpu1, pg1 = svc.cpu(), postgres_cpu()
    after_bytes, after_rows = table_bytes(c), counts(c)

    jobs = c.execute("""SELECT meter_id, kind, status, attempts,
                               extract(epoch FROM finished_at - started_at),
                               extract(epoch FROM started_at - due_at), started_at, finished_at, due_at, error
                        FROM jobs WHERE job_id >= %s""", (first_job,)).fetchall()
    enq = c.execute("SELECT min(created_at) FROM jobs WHERE job_id >= %s", (first_job,)).fetchone()[0]
    done_jobs = [j for j in jobs if j[2] == "done"]
    per_kind = {}
    for k in kinds:
        d = [float(j[4]) for j in done_jobs if j[1] == k and j[4] is not None]
        per_kind[k] = {"done": len(d), "p50_s": r1(pct(d, 50)), "p95_s": r1(pct(d, 95)), "max_s": r1(max(d, default=None))}
    visits = {}
    for j in done_jobs:
        key = (j[0], j[6])
        s, f = visits.get(key, (j[6], j[7]))
        visits[key] = (min(s, j[6]), max(f, j[7]))
    vtimes = [(f - s).total_seconds() for s, f in visits.values()]
    waits = [float(j[5]) for j in jobs if j[3] == 0 and j[5] is not None and j[2] == "done"]
    last_finish = max((j[7] for j in jobs if j[7]), default=None)
    cycle_s = (last_finish - enq).total_seconds() if last_finish else wall
    meters_done = len({j[0] for j in done_jobs})
    events = dict(c.execute("""SELECT kind || '/' || severity, count(*) FROM meter_events WHERE ts >= %s
                               GROUP BY 1 ORDER BY 2 DESC""", (events_from,)).fetchall())
    errors = dict(c.execute("""SELECT left(coalesce(error, '?'), 80), count(*) FROM jobs
                               WHERE job_id >= %s AND (status = 'failed' OR attempts > 0) GROUP BY 1 ORDER BY 2 DESC
                               LIMIT 8""", (first_job,)).fetchall())
    offline_left = queued_all - queued        # jobs of meters that were never online
    nvis = len(visits) or 1
    busy = statistics.mean(running) if running else 0
    res = {
        "cycle": n, "jobs": total, "done": len(done_jobs), "failed": sum(1 for j in jobs if j[2] == "failed"),
        "not_finished": sum(1 for j in jobs if j[2] in ("queued", "running")) - offline_left,
        "offline_left": offline_left,
        "retried": sum(1 for j in jobs if j[3] > 0), "meters_done": meters_done, "visits_ok": len(visits),
        "cycle_s": r1(cycle_s), "meters_per_min": r1(meters_done / cycle_s * 60 if cycle_s else None),
        "job_s": per_kind,
        "visit_s": {"mean": r1(statistics.mean(vtimes)) if vtimes else None, "p50": r1(pct(vtimes, 50)),
                    "p95": r1(pct(vtimes, 95)), "max": r1(max(vtimes, default=None))},
        "wait_s": {"p50": r1(pct(waits, 50)), "p95": r1(pct(waits, 95)), "max": r1(max(waits, default=None))},
        "workers": a.workers, "busy_mean": r1(busy), "busy_peak": max(running, default=0),
        "busy_pct": r1(100 * busy / a.workers),
        "service_cpu_s": r1(cpu1 - cpu0) if cpu0 is not None and cpu1 is not None else None,
        "service_cpu_ms_per_visit": (round(1000 * (cpu1 - cpu0) / nvis) if cpu0 is not None and cpu1 is not None
                                     else None),
        "postgres_cpu_ms_per_visit": round(1000 * (pg1 - pg0) / nvis) if pg0 is not None and pg1 is not None else None,
        "service_rss_mb": r1(max((x for x in rss if x is not None), default=None)),
        "broker_rss_mb": r1(broker.rss_mb()),
        "rows": {t: after_rows[t] - before_rows[t] for t in after_rows},
        "bytes": {t: after_bytes[t] - before_bytes[t] for t in after_bytes},
        "events": events, "errors": errors,
    }
    print(f"  done in {res['cycle_s']} s: {res['done']}/{total} jobs, {res['failed']} failed, "
          f"visit p50 {res['visit_s']['p50']} s, workers busy {res['busy_pct']}%")
    return res


# ------------------------------------------------------------------ report
def extrapolate(a, cycles):
    """What the steady-state cycle means for --target meters."""
    c = cycles[-1]
    v = c["visit_s"]["mean"]
    if not v:
        return {}
    t = a.target
    out = {"target": t, "visit_mean_s": v}
    for label, period_h in (("instant every 15 min", 0.25), ("instant every 4 h", 4), ("once a day", 24)):
        conc = t * v / (period_h * 3600)
        row = {"concurrent_visits": round(conc)}
        if c["service_cpu_ms_per_visit"] is not None:
            row["service_cores"] = round(t * c["service_cpu_ms_per_visit"] / 1000 / (period_h * 3600), 2)
        if c["postgres_cpu_ms_per_visit"] is not None:
            row["postgres_cores"] = round(t * c["postgres_cpu_ms_per_visit"] / 1000 / (period_h * 3600), 2)
        out[label] = row
    out[f"one cycle with {a.workers} workers_h"] = round(t * v / a.workers / 3600, 1)
    done = max(c["meters_done"], 1)
    b = c["bytes"]
    out["bytes_per_meter_per_cycle"] = round(sum(b.values()) / done)
    if "instant" in a.kinds:
        out["readings_bytes_per_instant_read"] = round(b["readings"] / done)
    return out


def md_report(a, meta, cycles, ext):
    L = [f"# HES load test: {a.meters} simulated meters", "",
         f"{meta['started']} on {meta['host']}. Round trip {a.rtt} s +/- {a.jitter} (first reply of a visit "
         f"+{a.first_delay} s), {a.workers} workers, "
         f"jobs {a.kinds}, drop {a.drop_rate:.0%}, mute {a.mute_rate:.0%}, offline {a.offline:.0%}. "
         f"Boards online {meta['online']}/{a.meters}.", ""]
    hdr = ["", *[f"cycle {c['cycle']}" for c in cycles]]
    rows = [
        ("jobs done / failed / unfinished", lambda c: f"{c['done']} / {c['failed']} / {c['not_finished']}"),
        ("jobs waiting on offline meters", lambda c: c["offline_left"]),
        ("jobs retried", lambda c: c["retried"]),
        ("cycle time", lambda c: f"{c['cycle_s']} s"),
        ("meters per minute", lambda c: c["meters_per_min"]),
        ("visit p50 / p95 / max", lambda c: f"{c['visit_s']['p50']} / {c['visit_s']['p95']} / {c['visit_s']['max']} s"),
        *[(f"{k} job p50 / p95", (lambda k: lambda c: f"{c['job_s'][k]['p50_s']} / {c['job_s'][k]['p95_s']} s")(k))
          for k in a.kinds.split(",")],
        ("queue wait p50 / p95 / max", lambda c: f"{c['wait_s']['p50']} / {c['wait_s']['p95']} / {c['wait_s']['max']} s"),
        ("workers busy mean / peak", lambda c: f"{c['busy_pct']}% / {c['busy_peak']} of {c['workers']}"),
        ("service CPU per visit", lambda c: f"{c['service_cpu_ms_per_visit']} ms"),
        ("Postgres CPU per visit", lambda c: f"{c['postgres_cpu_ms_per_visit']} ms"),
        ("service / broker memory", lambda c: f"{c['service_rss_mb']} / {c['broker_rss_mb']} MB"),
        ("rows readings / load_profile", lambda c: f"{c['rows']['readings']} / {c['rows']['load_profile']}"),
        ("bytes stored (all tables)", lambda c: f"{sum(c['bytes'].values()) // 1024} kB"),
    ]
    L.append("| " + " | ".join(hdr) + " |")
    L.append("|" + "---|" * len(hdr))
    for name, f in rows:
        L.append("| " + " | ".join([name, *[str(f(c)) for c in cycles]]) + " |")
    for c in cycles:
        if c["events"] or c["errors"]:
            L += ["", f"Cycle {c['cycle']} events: " + (", ".join(f"{k} {v}" for k, v in c["events"].items()) or "none")]
            if c["errors"]:
                L.append(f"Cycle {c['cycle']} job errors: " + "; ".join(f"{k} ({v})" for k, v in c["errors"].items()))
    if ext:
        L += ["", f"## What the last cycle means for {ext['target']} meters", "",
              f"Mean visit {ext['visit_mean_s']} s. One cycle of {ext['target']} meters with {a.workers} workers: "
              f"{ext[f'one cycle with {a.workers} workers_h']} h.", "",
              "| reading every | visits at once | service cores | Postgres cores |", "|---|---|---|---|"]
        for label in ("instant every 15 min", "instant every 4 h", "once a day"):
            r = ext[label]
            L.append(f"| {label} | {r['concurrent_visits']} | {r.get('service_cores', '?')} | {r.get('postgres_cores', '?')} |")
        L += ["", f"Stored per meter per cycle: {ext['bytes_per_meter_per_cycle']} bytes."]
    return "\n".join(L) + "\n"


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=os.environ.get("HES_LOAD_DB"), help="scratch PostgreSQL URL ($HES_LOAD_DB)")
    p.add_argument("--meters", type=int, default=100)
    p.add_argument("--workers", type=int, default=20)
    p.add_argument("--rtt", type=float, default=5.1)
    p.add_argument("--jitter", type=float, default=0.3)
    p.add_argument("--first-delay", type=float, default=2.3, help="extra on a visit's first reply (2.3: live 7.4 s)")
    p.add_argument("--drop-rate", type=float, default=0.0)
    p.add_argument("--mute-rate", type=float, default=0.0)
    p.add_argument("--offline", type=float, default=0.0)
    p.add_argument("--kinds", default="instant,profile", help="job kinds per meter per cycle (instant,profile)")
    p.add_argument("--cycles", type=int, default=2, help="cycle 1 = cold caches, later = steady state (2)")
    p.add_argument("--spread", type=float, default=0, help="seconds over which a cycle's jobs fall due (0 = all at once)")
    p.add_argument("--cycle-timeout", type=float, default=3600)
    p.add_argument("--sample", type=float, default=2.0, help="seconds between progress samples (2)")
    p.add_argument("--port", type=int, default=5100, help="broker device port; router +1, status +2 (5100)")
    p.add_argument("--target", type=int, default=50000, help="meter count to extrapolate to (50000)")
    p.add_argument("--fixture", default=os.path.join(HERE, "avon3p.json"))
    p.add_argument("--seed", default="1")
    p.add_argument("--out", help="report file name without extension (default load-<time>)")
    p.add_argument("--keep-logs", action="store_true", help="print where the broker/sim/service logs are")
    p.add_argument("service_args", nargs="*", help="after --: extra hes_service.py options")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if not a.db:
        raise SystemExit("--db or $HES_LOAD_DB: a scratch database")
    random.seed(a.seed)
    tmp = tempfile.mkdtemp(prefix="hes-load-")
    meta = {"started": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "host": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "?"),
            "args": {k: v for k, v in vars(a).items() if k != "db"}}
    SEEN_ONLINE.clear()
    devices, _ = setup(a, tmp)
    procs, logs, online = start(a, tmp, devices)
    meta["online"] = online
    cycles = []
    try:
        with psycopg.connect(a.db, autocommit=True) as c:
            for n in range(1, a.cycles + 1):
                cycles.append(run_cycle(a, c, n, procs))
                if procs["service"].poll() is not None:
                    break
    finally:
        stop(procs)
        for f in logs.values():
            f.close()
    ext = extrapolate(a, cycles) if cycles else {}
    out = a.out or f"load-{datetime.now().strftime('%Y%m%d-%H%M')}"
    md = md_report(a, meta, cycles, ext)
    with open(out + ".md", "w", encoding="utf-8") as f:
        f.write(md)
    with open(out + ".json", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "cycles": cycles, "extrapolation": ext}, f, indent=1, default=str)
    print("\n" + md)
    print(f"report: {out}.md / {out}.json" + (f"; logs in {tmp}" if a.keep_logs else ""))
    ok = cycles and all(c["not_finished"] == 0 for c in cycles)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
