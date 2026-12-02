#!/usr/bin/env python3
"""HES API: read meters, readings, profiles, events and jobs over HTTP; queue reads.

  python hes/hes_api.py [--db URL] [--host 127.0.0.1] [--port 8010] [--tz Asia/Kolkata]

Every request except GET /health needs a token from `hes_cli.py add-token`:
  Authorization: Bearer hes_...

Roles: viewer   reads meters, readings, load profile, clock checks, events, jobs,
                groups, schedules, models and each meter's object list
       operator also queues reads (POST /meters/{serial}/jobs), turns a meter's
                trace on / off and reads traces
       admin    also reads the audit log (GET /audit)

Lists come newest first (meters, groups and schedules: by name) as
  {"items": [...], "next": "<cursor>" | null}
pass ?cursor=<next> for the following page. ?limit= sets the page size (default
1000, at most 10000). ?format=csv streams the rows as CSV instead (default and
maximum 1,000,000 rows). Times are ISO 8601 with offset, in --tz; a time without an
offset in a query (?from=2026-12-01T00:00) is taken in --tz too. Values are stored
as the meter reports them (Wh, W, V ...), scaled.

Operator actions are written to the audit log, also when refused (wrong role,
unknown meter, a read already running). Interactive docs: /docs.
Listens on 127.0.0.1 only by default: put a TLS proxy in front before opening it up.
"""
import argparse
import base64
import csv
import io
import json
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hes_cli  # noqa: E402

API_SCHEMA_VERSION = 8
RANK = {"viewer": 0, "operator": 1, "admin": 2}
JSON_LIMIT, JSON_MAX, CSV_MAX = 1000, 10_000, 1_000_000
READ_KINDS = ("instant", "profile", "clock", "objects")

bearer = HTTPBearer(auto_error=False)


@dataclass
class Principal:
    token_id: int
    name: str
    role: str


# ---------------------------------------------------------------- value conversion

def cell(v):
    """Database value -> JSON value."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, time):
        return v.isoformat(timespec="minutes")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, timedelta):
        return hes_cli.fmt_duration(v)
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return v


def csv_cell(v):
    v = cell(v)
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(",", ":"))
    return v


def encode_cursor(values):
    raw = json.dumps([None if v is None else str(cell(v)) for v in values]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(text, n):
    try:
        values = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        if not isinstance(values, list) or len(values) != n:
            raise ValueError
        return values
    except ValueError:
        raise HTTPException(400, "bad cursor") from None


# ---------------------------------------------------------------- app

def create_app(db_url, tz="Asia/Kolkata", pool_size=10):
    zone = ZoneInfo(tz)

    def configure(conn):
        conn.execute("SELECT set_config('timezone', %s, false)", (tz,))

    pool = ConnectionPool(db_url, min_size=1, max_size=pool_size, open=False,
                          kwargs={"autocommit": True}, configure=configure)

    @asynccontextmanager
    async def lifespan(app):
        pool.open(wait=True, timeout=30)
        try:
            yield
        finally:
            pool.close()

    app = FastAPI(title="HES API", version=str(API_SCHEMA_VERSION), lifespan=lifespan,
                  description=__doc__.split("\n\n", 1)[1])
    app.state.pool = pool

    # ------------------------------------------------------------ helpers
    def local(dt):
        """Query time: no offset -> --tz."""
        if dt is None:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=zone)

    def write_audit(actor, action, target, details, ok):
        with pool.connection() as conn:
            hes_cli.audit(conn, actor, "api", action, target, details, ok)

    def authenticate(cred):
        if cred is None or cred.scheme.lower() != "bearer" or not cred.credentials:
            raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        with pool.connection() as conn:
            row = conn.execute(
                """SELECT token_id, name, role, revoked_at IS NOT NULL,
                          expires_at IS NOT NULL AND expires_at <= now()
                   FROM api_tokens WHERE token_hash = %s""", (hes_cli.hash_token(cred.credentials),)).fetchone()
            if not row or row[3] or row[4]:
                raise HTTPException(401, "invalid, expired or revoked token", headers={"WWW-Authenticate": "Bearer"})
            conn.execute("""UPDATE api_tokens SET last_used_at = now() WHERE token_id = %s
                            AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')""", (row[0],))
        return Principal(row[0], row[1], row[2])

    def require(role, action=None):
        """Dependency: a valid token with at least `role`. With `action`, a refusal for
        the role is written to the audit log."""
        def dep(request: Request, cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
            p = authenticate(cred)
            if RANK[p.role] < RANK[role]:
                if action:
                    write_audit(p.name, action, request.path_params.get("serial"),
                                {"reason": f"needs role {role}", "role": p.role}, False)
                raise HTTPException(403, f"needs role {role} (token {p.name} has {p.role})")
            return p
        return dep

    viewer, admin = require("viewer"), require("admin")

    def meter_row(conn, serial):
        row = conn.execute("SELECT meter_id, model FROM meters WHERE serial = %s", (serial,)).fetchone()
        if not row:
            raise HTTPException(404, f"no meter {serial}")
        return row

    def page(select, where, vals, keys, desc, fmt, limit, cursor, filename):
        """Keyset-paged list. select: 'SELECT ..., <key> AS _k0, ... FROM ...'; keys: [(expr, cast)];
        columns named _k* are cursor values, not output."""
        csv_out = fmt == "csv"
        if fmt not in ("json", "csv"):
            raise HTTPException(400, "format must be json or csv")
        cap = CSV_MAX if csv_out else JSON_MAX
        limit = limit if limit is not None else (CSV_MAX if csv_out else JSON_LIMIT)
        if not 1 <= limit <= cap:
            raise HTTPException(400, f"limit must be 1..{cap}")
        where, vals = list(where), list(vals)
        if cursor:
            cv = decode_cursor(cursor, len(keys))
            lhs = ", ".join(e for e, _ in keys)
            rhs = ", ".join(f"%s::{c}" for _, c in keys)
            where.append(f"({lhs}) {'<' if desc else '>'} ({rhs})")
            vals += cv
        order = ", ".join(f"{e} {'DESC' if desc else 'ASC'}" for e, _ in keys)
        sql = select + (" WHERE " + " AND ".join(where) if where else "") + f" ORDER BY {order} LIMIT %s"
        if csv_out:
            return stream_csv(sql, vals + [limit], filename)
        with pool.connection() as conn:
            cur = conn.execute(sql, vals + [limit + 1])
            names = [d.name for d in cur.description]
            rows = cur.fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        kidx = [i for i, n in enumerate(names) if n.startswith("_k")]
        items = [{n: cell(v) for n, v in zip(names, r) if not n.startswith("_k")} for r in rows]
        nxt = encode_cursor([rows[-1][i] for i in kidx]) if more else None
        return {"items": items, "next": nxt}

    def stream_csv(sql, vals, filename):
        def gen():
            with pool.connection() as conn, conn.transaction(), conn.cursor(name="csv_export") as cur:
                cur.itersize = 2000
                cur.execute(sql, vals)
                names = [d.name for d in cur.description]
                keep = [i for i, n in enumerate(names) if not n.startswith("_k")]
                buf = io.StringIO()
                w = csv.writer(buf, lineterminator="\n")
                w.writerow([names[i] for i in keep])
                for r in cur:
                    w.writerow([csv_cell(r[i]) for i in keep])
                    if buf.tell() > 65536:
                        yield buf.getvalue()
                        buf.seek(0)
                        buf.truncate()
                yield buf.getvalue()
        return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{filename}.csv"'})

    def time_range(col, start, end, where, vals):
        if start is not None:
            where.append(f"{col} >= %s"); vals.append(local(start))
        if end is not None:
            where.append(f"{col} < %s"); vals.append(local(end))

    Fmt = Query("json", pattern="^(json|csv)$", description="json or csv")
    Limit = Query(None, description="rows per page (json default 1000, max 10000; csv max 1000000)")
    Cursor = Query(None, description="`next` from the previous page")

    # ------------------------------------------------------------ public
    @app.get("/health")
    def health():
        with pool.connection() as conn:
            v = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
        return {"ok": True, "schema": int(v[0]) if v else None}

    # ------------------------------------------------------------ viewer
    METER_COLS = """m.serial, m.model, m.device_id, m.enabled, m.location, m.online, m.last_seen_at, m.read_status,
                    m.last_read_at, m.last_error_at, m.last_error,
                    CASE WHEN m.trace_until > now() THEN m.trace_until END AS trace_until,
                    c.drift_s AS clock_drift_s, c.ts AS clock_checked_at"""
    METER_FROM = """FROM meters m LEFT JOIN LATERAL (
                      SELECT ts, drift_s FROM clock_checks cc WHERE cc.meter_id = m.meter_id ORDER BY ts DESC LIMIT 1
                    ) c ON true"""

    @app.get("/meters")
    def meters(problems: bool = Query(False, description="enabled meters offline / unknown link, or last read error / partial"),
               group: Optional[str] = None, model: Optional[str] = None,
               read_status: Optional[str] = Query(None, pattern="^(never|ok|partial|error)$"),
               online: Optional[bool] = None,
               format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        where, vals = [], []
        if problems:
            where.append("m.enabled AND (m.online IS NOT TRUE OR m.read_status IN ('error', 'partial'))")
        if group:
            where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                    WHERE gm.meter_id = m.meter_id AND g.name = %s)"""); vals.append(group)
        if model:
            where.append("m.model = %s"); vals.append(model)
        if read_status:
            where.append("m.read_status = %s"); vals.append(read_status)
        if online is not None:
            where.append("m.online = %s"); vals.append(online)
        return page(f"SELECT {METER_COLS}, m.serial AS _k0 {METER_FROM}", where, vals, [("m.serial", "text")],
                    False, format, limit, cursor, "meters")

    @app.get("/meters/{serial}")
    def meter(serial: str, _=Depends(viewer)):
        with pool.connection() as conn:
            cur = conn.execute(f"SELECT {METER_COLS} {METER_FROM} WHERE m.serial = %s", (serial,))
            names = [d.name for d in cur.description]
            row = cur.fetchone()
            if not row:
                raise HTTPException(404, f"no meter {serial}")
            out = {n: cell(v) for n, v in zip(names, row)}
            out["groups"] = [r[0] for r in conn.execute(
                """SELECT g.name FROM meter_groups g JOIN meter_group_members gm USING (group_id)
                   JOIN meters m USING (meter_id) WHERE m.serial = %s ORDER BY g.name""", (serial,))]
            cur = conn.execute(
                """SELECT DISTINCT ON (r.obis) r.obis, o.name, r.value, r.value_text, r.unit, r.ts
                   FROM readings r JOIN meters m USING (meter_id)
                   LEFT JOIN model_objects o ON o.model = m.model AND o.obis = r.obis
                   WHERE m.serial = %s ORDER BY r.obis, r.ts DESC""", (serial,))
            names = [d.name for d in cur.description]
            out["latest_readings"] = [{n: cell(v) for n, v in zip(names, r)} for r in cur]
        return out

    @app.get("/meters/{serial}/readings")
    def readings(serial: str, start: Optional[datetime] = Query(None, alias="from"),
                 end: Optional[datetime] = Query(None, alias="to"),
                 obis: Optional[list[str]] = Query(None, description="repeat for several"),
                 format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        with pool.connection() as conn:
            mid, model = meter_row(conn, serial)
        where, vals = ["r.meter_id = %s"], [mid]
        time_range("r.ts", start, end, where, vals)
        if obis:
            where.append("r.obis = ANY(%s)"); vals.append(obis)
        return page("""SELECT r.ts, r.obis, o.name, r.value, r.value_text, r.unit, r.ts AS _k0, r.obis AS _k1
                       FROM readings r LEFT JOIN model_objects o ON o.model = %s AND o.obis = r.obis""",
                    where, [model] + vals, [("r.ts", "timestamptz"), ("r.obis", "text")], True,
                    format, limit, cursor, f"readings-{serial}")

    @app.get("/meters/{serial}/load-profile")
    def load_profile(serial: str, start: Optional[datetime] = Query(None, alias="from"),
                     end: Optional[datetime] = Query(None, alias="to"), profile: Optional[str] = None,
                     format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                     _=Depends(viewer)):
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
        where, vals = ["meter_id = %s"], [mid]
        time_range("ts", start, end, where, vals)
        if profile:
            where.append("profile_obis = %s"); vals.append(profile)
        return page("""SELECT ts, profile_obis, vals, units, received_at, ts AS _k0, profile_obis AS _k1
                       FROM load_profile""", where, vals, [("ts", "timestamptz"), ("profile_obis", "text")], True,
                    format, limit, cursor, f"load-profile-{serial}")

    @app.get("/meters/{serial}/clock")
    def clock(serial: str, start: Optional[datetime] = Query(None, alias="from"),
              end: Optional[datetime] = Query(None, alias="to"),
              format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
        where, vals = ["meter_id = %s"], [mid]
        time_range("ts", start, end, where, vals)
        return page("SELECT ts, meter_time, drift_s, ts AS _k0 FROM clock_checks", where, vals,
                    [("ts", "timestamptz")], True, format, limit, cursor, f"clock-{serial}")

    @app.get("/events")
    def events(serial: Optional[str] = None, kind: Optional[str] = None,
               severity: Optional[str] = Query(None, pattern="^(info|warning|error)$"),
               start: Optional[datetime] = Query(None, alias="from"), end: Optional[datetime] = Query(None, alias="to"),
               format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        where, vals = [], []
        if serial:
            where.append("m.serial = %s"); vals.append(serial)
        if kind:
            where.append("e.kind = %s"); vals.append(kind)
        if severity:
            where.append("e.severity = %s"); vals.append(severity)
        time_range("e.ts", start, end, where, vals)
        return page("""SELECT e.ts, m.serial, e.severity, e.kind, e.message, e.job_id, e.data,
                              e.ts AS _k0, e.meter_id AS _k1, e.kind AS _k2, coalesce(e.job_id, 0) AS _k3
                       FROM meter_events e JOIN meters m USING (meter_id)""", where, vals,
                    [("e.ts", "timestamptz"), ("e.meter_id", "bigint"), ("e.kind", "text"),
                     ("coalesce(e.job_id, 0)", "bigint")], True, format, limit, cursor, "events")

    @app.get("/jobs")
    def jobs(serial: Optional[str] = None,
             status: Optional[str] = Query(None, pattern="^(queued|running|done|failed|cancelled)$"),
             kind: Optional[str] = None, source: Optional[str] = None,
             format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        where, vals = [], []
        for col, val in (("m.serial", serial), ("j.status", status), ("j.kind", kind), ("j.source", source)):
            if val:
                where.append(f"{col} = %s"); vals.append(val)
        return page("""SELECT j.job_id, m.serial, j.kind, j.status, j.priority, j.attempts, j.max_attempts,
                              j.created_at, j.due_at, j.started_at, j.finished_at, j.source, j.requested_by,
                              s.name AS schedule, j.params, j.error, j.result, j.job_id AS _k0
                       FROM jobs j JOIN meters m USING (meter_id)
                       LEFT JOIN schedules s ON s.schedule_id = j.schedule_id""", where, vals,
                    [("j.job_id", "bigint")], True, format, limit, cursor, "jobs")

    @app.get("/meters/{serial}/objects")
    def meter_objects(serial: str, diff: bool = Query(False, description="only objects that differ from the model"),
                      class_id: Optional[int] = None, format: str = Fmt, _=Depends(viewer)):
        """The meter's association object list (last objects job) next to its model, in OBIS order.
        status: same, class_differs, meter_only, model_only, unreadable (a class the HES does not read)."""
        with pool.connection() as conn:
            row = conn.execute("SELECT meter_id, model, objects_read_at FROM meters WHERE serial = %s",
                               (serial,)).fetchone()
            if not row:
                raise HTTPException(404, f"no meter {serial}")
            if row[2] is None:
                raise HTTPException(404, f"no object list for meter {serial} yet: queue an objects read")
            sql, params = hes_cli.objects_query(row[0], row[1])
            where = []
            if diff:
                where.append("status = ANY(%s)"); params.append(list(hes_cli.DIFF_STATUSES))
            if class_id is not None:
                where.append("(meter_class = %s OR model_class = %s)"); params += [class_id, class_id]
            cur = conn.execute(f"SELECT * FROM ({sql}) t" + (" WHERE " + " AND ".join(where) if where else "")
                               + " ORDER BY string_to_array(obis, '.')::int[]", params)
            names = [d.name for d in cur.description]
            rows = cur.fetchall()
        if format == "csv":
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(names)
            w.writerows([[csv_cell(v) for v in r] for r in rows])
            return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv; charset=utf-8",
                                     headers={"Content-Disposition": f'attachment; filename="objects-{serial}.csv"'})
        return {"serial": serial, "model": row[1], "read_at": cell(row[2]),
                "items": [{n: cell(v) for n, v in zip(names, r)} for r in rows], "next": None}

    @app.get("/models")
    def models(format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        return page("""SELECT mm.model, mm.manufacturer, mm.description, mm.instant_profile, mm.scaler_profile,
                              (SELECT count(*) FROM model_objects o WHERE o.model = mm.model) AS objects,
                              (SELECT count(*) FROM model_objects o WHERE o.model = mm.model AND o.enabled)
                                AS enabled_objects,
                              (SELECT count(*) FROM meters m WHERE m.model = mm.model) AS meters,
                              mm.created_at, mm.model AS _k0
                       FROM meter_models mm""", [], [], [("mm.model", "text")], False, format, limit, cursor, "models")

    @app.get("/models/{name}/objects")
    def model_objects(name: str, format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                      _=Depends(viewer)):
        with pool.connection() as conn:
            if not conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (name,)).fetchone():
                raise HTTPException(404, f"no model {name}")
        return page("""SELECT obis, class_id, name, read_group, enabled, sort, sort AS _k0, obis AS _k1
                       FROM model_objects""", ["model = %s"], [name], [("sort", "integer"), ("obis", "text")],
                    False, format, limit, cursor, f"model-{name}")

    @app.get("/groups")
    def groups(format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        return page("""SELECT g.name, g.description,
                              (SELECT count(*) FROM meter_group_members gm WHERE gm.group_id = g.group_id) AS meters,
                              (SELECT count(*) FROM schedules s WHERE s.group_id = g.group_id) AS schedules,
                              g.created_at, g.name AS _k0
                       FROM meter_groups g""", [], [], [("g.name", "text")], False, format, limit, cursor, "groups")

    @app.get("/groups/{name}/meters")
    def group_meters(name: str, format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                     _=Depends(viewer)):
        with pool.connection() as conn:
            row = conn.execute("SELECT group_id FROM meter_groups WHERE name = %s", (name,)).fetchone()
        if not row:
            raise HTTPException(404, f"no group {name}")
        return page(f"SELECT {METER_COLS}, m.serial AS _k0 {METER_FROM}",
                    ["m.meter_id IN (SELECT meter_id FROM meter_group_members WHERE group_id = %s)"], [row[0]],
                    [("m.serial", "text")], False, format, limit, cursor, f"group-{name}")

    @app.get("/schedules")
    def schedules(format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                  _=Depends(viewer)):
        return page("""SELECT s.name, s.kind, s.every, s.at, s.spread, g.name AS "group", m.serial AS meter,
                              s.priority, s.enabled, s.last_run_at, s.last_jobs, s.name AS _k0
                       FROM schedules s LEFT JOIN meter_groups g USING (group_id)
                       LEFT JOIN meters m ON m.meter_id = s.meter_id""", [], [], [("s.name", "text")], False,
                    format, limit, cursor, "schedules")

    # ------------------------------------------------------------ operator
    class JobRequest(BaseModel):
        kind: str = Field(description="instant, profile, clock or objects (the association object list)")
        start: Optional[datetime] = Field(None, alias="from", description="profile only: range start")
        end: Optional[datetime] = Field(None, alias="to", description="profile only: range end")

    class TraceRequest(BaseModel):
        hours: Optional[float] = Field(None, description=f"trace for this long (max {hes_cli.MAX_TRACE_HOURS})")
        off: bool = False

    def refuse(p, action, serial, details, status, message):
        write_audit(p.name, action, serial, {**details, "error": message}, False)
        raise HTTPException(status, message)

    @app.post("/meters/{serial}/jobs", status_code=202)
    def queue_read(serial: str, body: JobRequest, p: Principal = Depends(require("operator", "enqueue"))):
        details = body.model_dump(by_alias=True, exclude_none=True, mode="json")
        if body.kind not in READ_KINDS:
            refuse(p, "enqueue", serial, details, 400, f"kind must be one of {', '.join(READ_KINDS)}")
        params = {}
        if body.start:
            params["from"] = local(body.start).isoformat()
        if body.end:
            params["to"] = local(body.end).isoformat()
        if params and body.kind != "profile":
            refuse(p, "enqueue", serial, details, 400, "from / to only apply to profile reads")
        with pool.connection() as conn:
            row = conn.execute("SELECT meter_id FROM meters WHERE serial = %s", (serial,)).fetchone()
            if not row:
                refuse(p, "enqueue", serial, details, 404, f"no meter {serial}")
            with conn.transaction():
                job_id = hes_cli.enqueue_job(conn, row[0], body.kind, params, "api", p.name)
                if job_id:
                    hes_cli.audit(conn, p.name, "api", "enqueue", serial, {**details, "job_id": job_id})
        if not job_id:
            refuse(p, "enqueue", serial, details, 409, f"a {body.kind} read of meter {serial} is already running")
        return {"job_id": job_id, "serial": serial, "kind": body.kind, "status": "queued"}

    @app.post("/meters/{serial}/trace")
    def trace(serial: str, body: TraceRequest, p: Principal = Depends(require("operator", "trace"))):
        details = body.model_dump(exclude_none=True)
        if body.off == (body.hours is not None):
            refuse(p, "trace", serial, details, 400, "give either hours or off: true")
        with pool.connection() as conn:
            row = conn.execute("SELECT meter_id FROM meters WHERE serial = %s", (serial,)).fetchone()
            if not row:
                refuse(p, "trace", serial, details, 404, f"no meter {serial}")
            try:
                with conn.transaction():
                    until = hes_cli.set_trace(conn, row[0], None if body.off else body.hours)
                    hes_cli.audit(conn, p.name, "api", "trace", serial, details)
            except hes_cli.UsageError as e:
                refuse(p, "trace", serial, details, 400, str(e))
        return {"serial": serial, "trace_until": cell(until)}

    @app.get("/meters/{serial}/traces")
    def trace_visits(serial: str, limit: int = Query(50, ge=1, le=1000), _=Depends(require("operator"))):
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            cur = conn.execute(
                """SELECT visit_id, min(ts) AS start, max(ts) AS "end",
                          round(extract(epoch FROM max(ts) - min(ts))::numeric, 3) AS seconds, count(*) AS frames,
                          count(*) FILTER (WHERE dir = 'tx') AS tx, count(*) FILTER (WHERE dir = 'rx') AS rx,
                          count(DISTINCT job_id) AS jobs
                   FROM meter_traces WHERE meter_id = %s GROUP BY visit_id ORDER BY min(ts) DESC LIMIT %s""",
                (mid, limit))
            names = [d.name for d in cur.description]
            return {"items": [{n: cell(v) for n, v in zip(names, r)} for r in cur], "next": None}

    @app.get("/meters/{serial}/traces/{visit}")
    def trace_frames(serial: str, visit: str, format: str = Fmt, limit: Optional[int] = Limit,
                     cursor: Optional[str] = Cursor, _=Depends(require("operator"))):
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            if visit == "last":
                row = conn.execute("SELECT visit_id FROM meter_traces WHERE meter_id = %s ORDER BY ts DESC LIMIT 1",
                                   (mid,)).fetchone()
                if not row:
                    raise HTTPException(404, f"no trace for meter {serial}")
                visit = str(row[0])
        try:
            visit = str(UUID(visit))
        except ValueError:
            raise HTTPException(400, "visit must be 'last' or a visit id") from None
        return page("""SELECT * FROM (
                         SELECT seq, ts, round((extract(epoch FROM ts - lag(ts) OVER (ORDER BY seq)) * 1000)::numeric)::integer
                                  AS ms_since_previous,
                                job_id, dir, length(frame) AS bytes, frame, seq AS _k0
                         FROM meter_traces WHERE meter_id = %s AND visit_id = %s) t""",
                    [], [mid, visit], [("t.seq", "integer")], False, format, limit, cursor, f"trace-{visit}")

    # ------------------------------------------------------------ admin
    @app.get("/audit")
    def audit_log(actor: Optional[str] = None, action: Optional[str] = None, target: Optional[str] = None,
                  source: Optional[str] = Query(None, pattern="^(cli|api)$"), ok: Optional[bool] = None,
                  start: Optional[datetime] = Query(None, alias="from"), end: Optional[datetime] = Query(None, alias="to"),
                  format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(admin)):
        where, vals = [], []
        for col, val in (("actor", actor), ("action", action), ("target", target), ("source", source)):
            if val:
                where.append(f"{col} = %s"); vals.append(val)
        if ok is not None:
            where.append("ok = %s"); vals.append(ok)
        time_range("ts", start, end, where, vals)
        return page("""SELECT ts, source, actor, action, target, ok, details,
                              ts AS _k0, actor AS _k1, action AS _k2, coalesce(target, '') AS _k3
                       FROM audit_log""", where, vals,
                    [("ts", "timestamptz"), ("actor", "text"), ("action", "text"), ("coalesce(target, '')", "text")],
                    True, format, limit, cursor, "audit")

    return app


# ---------------------------------------------------------------- main

def build_parser():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--db", default=os.environ.get("HES_DB"), help="PostgreSQL URL (default $HES_DB)")
    p.add_argument("--host", default="127.0.0.1", help="listen address (127.0.0.1: this machine only)")
    p.add_argument("--port", type=int, default=8010)
    p.add_argument("--tz", default=os.environ.get("HES_METER_TZ") or "Asia/Kolkata",
                   help="time zone of times in answers and of queries without an offset (default $HES_METER_TZ)")
    p.add_argument("--pool", type=int, default=10, help="database connections (10)")
    p.add_argument("--log-level", default="info")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if not a.db:
        print("error: no database: pass --db URL or set HES_DB", file=sys.stderr)
        return 2
    import uvicorn
    uvicorn.run(create_app(a.db, a.tz, a.pool), host=a.host, port=a.port, log_level=a.log_level,
                proxy_headers=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
