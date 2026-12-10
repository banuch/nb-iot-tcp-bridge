#!/usr/bin/env python3
"""HES API: read meters, readings, profiles, events and jobs over HTTP; queue reads;
change the configuration (meters, groups, schedules, models, boards).

  python hes/hes_api.py [--db URL] [--host 127.0.0.1] [--port 8010] [--tz Asia/Kolkata]
                        [--devices-file ../devices.json]

Every request except GET /health and POST /login needs a bearer token:
  Authorization: Bearer hes_...    an API token from `hes_cli.py add-token` (scripts)
  Authorization: Bearer hesu_...   a sign-in: POST /login with a user name and password
                                   (people; users from `hes_cli.py add-user` or /users)
A sign-in ends after 12 h, after 8 h without a request, or with POST /logout. Five wrong
passwords in a row lock the account for 15 minutes. A user whose password was set by an
admin must choose a new one (POST /me/password) before anything else.

Roles: viewer   reads meters, readings, load profile, clock checks, events, jobs,
                groups, schedules, models and each meter's object list
       operator also queues reads (POST /meters/{serial}/jobs), turns a meter's
                trace on / off and reads traces; adds and changes meters
                (POST /meters, PATCH /meters/{serial}), groups and their members,
                and schedules; acknowledges alarms (POST /events/ack)
       admin    also changes meter models and their objects, the display names of
                OBIS codes (PUT / DELETE /names/{obis}), lists, adds and changes
                boards (/devices), manages users (/users), and reads the audit log (GET /audit)

Changes take the same checks as hes_cli.py (the same functions do the work). Answers:
400 bad input, 404 no such meter / group / schedule / model / board, 409 the name
exists. PATCH changes only the fields in the body; null clears a field where that
means something (a meter's device_id, a model's profiles, a board's local_port).
Meter LLS passwords and board secrets are never returned; a board secret generated
by POST /devices is returned once. With --devices-file, every board change rewrites
the broker's devices.json (enabled boards, atomic); the broker reloads it.

Lists come newest first (meters, groups and schedules: by name) as
  {"items": [...], "next": "<cursor>" | null}
pass ?cursor=<next> for the following page. ?limit= sets the page size (default
1000, at most 10000). ?format=csv streams the rows as CSV instead (default and
maximum 1,000,000 rows); at most --max-exports (2) CSV exports run at once, another
gets 429. A query stops after --statement-timeout seconds (30; a CSV export
--export-timeout, 300) and answers 503. Times are ISO 8601 with offset, in --tz; a time without an
offset in a query (?from=2026-12-01T00:00) is taken in --tz too. Values are stored
as the meter reports them (Wh, W, V ...), scaled.

Operator and admin actions are written to the audit log, also when refused (wrong
role, bad input, unknown meter, a read already running); secrets and passwords as ***.
GET /stats/summary, /stats/jobs, /stats/meters and /stats/events (viewer) count for the
dashboard in the database; their answers are cached for 15 s.
Interactive docs: /docs. The web pages (hes/ui/) are served at /ui/: the meter data dashboard
(/ui/dashboard/) and the device configuration (/ui/config/), one sign-in for both;
GET /me tells who is signed in (name, role).
Listens on 127.0.0.1 only by default: put a TLS proxy in front before opening it up.
"""
import argparse
import base64
import csv
import io
import json
import logging
import os
import re
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from time import monotonic
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg import errors as pg_errors
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hes_cli  # noqa: E402

API_SCHEMA_VERSION = 20
RANK = {"viewer": 0, "operator": 1, "admin": 2}
UI_DIR = os.path.join(HERE, "ui")
# the page: own scripts and styles only, no inline code, no framing
UI_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}
JSON_LIMIT, JSON_MAX, CSV_MAX = 1000, 10_000, 1_000_000
READ_KINDS = ("instant", "profile", "clock", "objects", "events", "nameplate", "tariff")
# an HES event (alias e) that still needs an operator: error / warning, not acknowledged
OPEN_EVENT = "(e.acked_at IS NULL AND e.severity IN ('warning', 'error'))"

SECRET_FIELDS = {"password", "secret"}
# database constraint -> plain answer ({} = the value from the constraint's detail)
CONSTRAINT_MESSAGES = {
    "meters_serial_key": "meter {} exists",
    "meters_device_id_key": "board {} is already used by another meter",
    "meters_device_id_fkey": "no board {}",
    "meters_model_fkey": "no model {}",
    "devices_pkey": "board {} exists",
    "devices_local_port_key": "legacy port {} is used by another board",
}

bearer = HTTPBearer(auto_error=False)
log = logging.getLogger("hes_api")


@dataclass
class Principal:
    token_id: Optional[int]          # API token; None for a signed-in user
    name: str                        # token name or user name (the audit log's actor)
    role: str
    kind: str = "token"              # "token" or "user"
    user_id: Optional[int] = None
    session_id: Optional[int] = None
    display_name: Optional[str] = None
    must_change: bool = False
    expires_at: Optional[datetime] = None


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

def create_app(db_url, tz="Asia/Kolkata", pool_size=10, devices_file=None, stats_cache_s=15,
               statement_timeout_s=30, export_timeout_s=300, max_exports=2):
    zone = ZoneInfo(tz)
    export_lock = threading.Lock()
    # CSV exports hold a pool connection and an open snapshot while they stream: only a
    # few at once, so they cannot take the pool from the pages or hold back vacuum long
    exports = threading.BoundedSemaphore(max(1, max_exports))

    def configure(conn):
        conn.execute("SELECT set_config('timezone', %s, false)", (tz,))
        if statement_timeout_s > 0:     # a runaway query must not hold a connection and the database
            conn.execute("SELECT set_config('statement_timeout', %s, false)", (f"{int(statement_timeout_s * 1000)}ms",))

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
    app.state.exports = exports

    @app.exception_handler(pg_errors.QueryCanceled)
    async def query_too_long(request: Request, exc):
        """--statement-timeout reached: the query was stopped, nothing changed."""
        return JSONResponse({"detail": "the query took too long and was stopped; narrow it (dates, limit)"},
                            status_code=503)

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
        if cred.credentials.startswith(hes_cli.SESSION_PREFIX):
            return session_principal(cred.credentials)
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

    def session_principal(token):
        """A sign-in token (POST /login): open, not past its end, used within the idle
        time, and its user not disabled."""
        with pool.connection() as conn:
            row = conn.execute(
                """SELECT s.session_id, s.last_seen_at < now() - interval '1 minute', s.expires_at,
                          u.user_id, u.username, u.role, u.display_name, u.must_change_password
                   FROM user_sessions s JOIN users u USING (user_id)
                   WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > now()
                     AND s.last_seen_at > now() - %s * interval '1 hour' AND u.disabled_at IS NULL""",
                (hes_cli.hash_token(token), hes_cli.SESSION_IDLE_HOURS)).fetchone()
            if not row:
                raise HTTPException(401, "signed out (session ended, expired or idle too long)",
                                    headers={"WWW-Authenticate": "Bearer"})
            if row[1]:
                conn.execute("UPDATE user_sessions SET last_seen_at = now() WHERE session_id = %s", (row[0],))
        return Principal(None, row[4], row[5], "user", row[3], row[0], row[6], row[7], row[2])

    def signed_in(cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
        """Dependency: any valid token or session, also one that must change its password."""
        return authenticate(cred)

    def require(role, action=None):
        """Dependency: a valid token with at least `role`. With `action`, a refusal for
        the role is written to the audit log. A user who must change their password
        gets 403 until they have."""
        def dep(request: Request, cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
            p = authenticate(cred)
            if p.must_change:
                raise HTTPException(403, "change your password first (POST /me/password)")
            if RANK[p.role] < RANK[role]:
                if action:
                    target = next(iter(request.path_params.values()), None)
                    write_audit(p.name, action, target, {"reason": f"needs role {role}", "role": p.role}, False)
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

    class ExportSlot:
        """One of the --max-exports places, held until the CSV stream ends, is closed, or is
        dropped without being started (a client gone before the body began)."""
        def __init__(self):
            self.held = exports.acquire(blocking=False)

        def release(self):
            if self.held:
                self.held = False
                exports.release()

        __del__ = release

    def stream_csv(sql, vals, filename):
        slot = ExportSlot()
        if not slot.held:
            raise HTTPException(429, "export busy: other CSV exports are running, try again shortly",
                                headers={"Retry-After": "30"})

        def gen():
            try:
                with pool.connection() as conn, conn.transaction(), conn.cursor(name="csv_export") as cur:
                    if export_timeout_s > 0:
                        conn.execute("SELECT set_config('statement_timeout', %s, true)",
                                     (f"{int(export_timeout_s * 1000)}ms",))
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
            finally:
                slot.release()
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
    @app.middleware("http")
    async def ui_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/ui" or request.url.path.startswith("/ui/"):
            response.headers.update(UI_HEADERS)
        return response

    if os.path.isdir(UI_DIR):
        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/ui/")

    @app.get("/me")
    def me(p: Principal = Depends(signed_in)):
        """Who is signed in: name, role, kind (user or token); for a user also the display
        name, whether a new password must be chosen first and when the session ends."""
        return {"name": p.name, "role": p.role, "kind": p.kind, "display_name": p.display_name,
                "must_change_password": p.must_change, "expires_at": cell(p.expires_at)}

    # ------------------------------------------------------------ sign in / out (users)
    def client_ip(request):
        host = request.client.host if request.client else None
        # behind the nginx proxy on this machine: it sets X-Real-IP to the caller's address
        if host in ("127.0.0.1", "::1") and request.headers.get("x-real-ip"):
            return request.headers["x-real-ip"][:64]
        return host

    class LoginRequest(BaseModel):
        username: str = Field(..., max_length=200)
        password: str = Field(..., max_length=1024)

    @app.post("/login")
    def login(body: LoginRequest, request: Request):
        """Sign in with a user name and password. Answers {token, expires_at, name, role,
        display_name, must_change_password}: send the token as `Authorization: Bearer`.
        The session ends after 12 h, or 8 h without a request. 401 wrong name or
        password (also for a disabled account); 429 locked after 5 wrong passwords in a
        row (15 min, or until an admin unlocks it). Every attempt is in the audit log."""
        ip = client_ip(request)
        typed = body.username.strip().lower()[:64] or "?"
        try:
            with pool.connection() as conn:
                r = hes_cli.login_user(conn, body.username, body.password, ip, request.headers.get("user-agent"))
        except hes_cli.LoginRefused as e:
            write_audit(typed, "login", typed, {"ip": ip, "reason": e.reason}, False)
            raise HTTPException(429 if e.reason == "locked" else 401, str(e)) from None
        write_audit(r["username"], "login", r["username"], {"ip": ip}, True)
        return {"token": r["token"], "expires_at": cell(r["expires_at"]), "name": r["username"], "role": r["role"],
                "display_name": r["display_name"], "must_change_password": r["must_change_password"]}

    @app.post("/logout")
    def logout(p: Principal = Depends(signed_in)):
        """End this sign-in (the token stops working at once)."""
        if p.kind != "user":
            raise HTTPException(400, "an API token is revoked with hes_cli.py revoke-token")
        with pool.connection() as conn:
            conn.execute("UPDATE user_sessions SET revoked_at = now() WHERE session_id = %s AND revoked_at IS NULL",
                         (p.session_id,))
            hes_cli.audit(conn, p.name, "api", "logout", p.name, None)
        return {"ok": True}

    class PasswordChange(BaseModel):
        current_password: str = Field(..., max_length=1024)
        new_password: str = Field(..., max_length=1024)

    @app.post("/me/password")
    def change_password(body: PasswordChange, p: Principal = Depends(signed_in)):
        """A signed-in user changes their own password (at least 10 characters, not the
        user name, not the current one). Their other sessions end; this one stays."""
        if p.kind != "user":
            raise HTTPException(400, "only a signed-in user has a password")
        n = change(p, "change-password", p.name, {},
                   lambda c: hes_cli.change_own_password(c, p.user_id, body.current_password, body.new_password,
                                                         p.session_id))
        return {"ok": True, "other_sessions_ended": n}

    @app.get("/service")
    def service(_=Depends(viewer)):
        """Is the HES service (hes_service.py) running? It records each scheduler pass
        (every --schedule-every s); ok = running and seen within 3 passes (at least 3 min).
        Queued reads wait while it is not running."""
        with pool.connection() as conn:
            row = conn.execute("""SELECT v, extract(epoch FROM now() - (v->>'at')::timestamptz)::float8
                                  FROM (SELECT value::jsonb AS v FROM schema_meta WHERE key = 'service') s""").fetchone()
            queued = conn.execute("SELECT count(*) FROM jobs WHERE status = 'queued' AND due_at <= now()").fetchone()[0]
        if not row:
            return {"ok": False, "state": "never", "last_seen": None, "age_s": None, "due_jobs": queued,
                    "message": "the HES service has never run against this database"}
        v, age = row
        stale_after = max(3 * int(v.get("every_s") or 60), 180)
        ok = v.get("state") == "running" and age <= stale_after
        if ok:
            msg = "running"
        elif v.get("state") == "stopped":
            msg = "the HES service was stopped"
        else:
            msg = f"no sign of the HES service for {int(age // 60)} min (stopped or hung)"
        return {"ok": ok, "state": v.get("state"), "last_seen": cell(datetime.fromisoformat(v["at"]).astimezone(zone)),
                "age_s": round(age), "host": v.get("host"), "pid": v.get("pid"), "workers": v.get("workers"),
                "due_jobs": queued, "message": msg}

    # ------------------------------------------------------------ dashboard statistics (read-only)
    stats_cache, stats_lock = {}, threading.Lock()

    def cached(key, build):
        """Answer from a per-process cache for stats_cache_s seconds (many open dashboards,
        one query)."""
        if stats_cache_s <= 0:
            return build()
        now = monotonic()
        with stats_lock:
            hit = stats_cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = build()
        with stats_lock:
            if len(stats_cache) > 256:
                stats_cache.clear()
            stats_cache[key] = (now + stats_cache_s, value)
        return value

    def dicts(conn, sql, vals=()):
        cur = conn.execute(sql, vals)
        names = [d.name for d in cur.description]
        return [{n: cell(v) for n, v in zip(names, r)} for r in cur]

    def rate(ok, bad):
        return round(100.0 * ok / (ok + bad), 1) if ok + bad else None

    def stats_range(start, end, default_back, max_span):
        """from / to of a stats query (no offset -> --tz); default from: today 00:00
        (default_back None) or now - default_back; default to: now."""
        with pool.connection() as conn:
            now, t0 = conn.execute("SELECT now(), date_trunc('day', now())").fetchone()
        s = local(start) or (t0 if default_back is None else now - default_back)
        e = local(end) or now
        if e <= s:
            raise HTTPException(400, "to must be after from")
        if e - s > max_span:
            raise HTTPException(400, f"at most {max_span.days} days")
        return s, e

    @app.get("/stats/summary")
    def stats_summary(drift_s: int = Query(300, ge=1, description="clock drift threshold in seconds"),
                      _=Depends(viewer)):
        """Dashboard counts. Meters by link and last-read state (enabled meters), reads
        finished today (since midnight in --tz) and the same stretch of yesterday (*_prev),
        reads in progress and waiting, error / warning events of the last 24 h and the 24 h
        before, open (not acknowledged) error / warning events of any age and their meters,
        meters whose last clock check is off by more than drift_s."""
        def build():
            with pool.connection() as conn:
                as_of = conn.execute("SELECT now()").fetchone()[0]
                meters = dicts(conn, """
                    SELECT count(*) AS total, count(*) FILTER (WHERE enabled) AS enabled,
                           count(*) FILTER (WHERE enabled AND online) AS online,
                           count(*) FILTER (WHERE enabled AND online = false) AS offline,
                           count(*) FILTER (WHERE enabled AND online IS NULL) AS link_unknown,
                           count(*) FILTER (WHERE enabled AND read_status = 'ok') AS read_ok,
                           count(*) FILTER (WHERE enabled AND read_status = 'partial') AS read_partial,
                           count(*) FILTER (WHERE enabled AND read_status = 'error') AS read_error,
                           count(*) FILTER (WHERE enabled AND read_status = 'never') AS read_never,
                           count(*) FILTER (WHERE enabled AND last_read_at >= now() - interval '24 hours')
                             AS read_24h
                    FROM meters""")[0]
                reads = dicts(conn, """
                    SELECT count(*) FILTER (WHERE status = 'done' AND finished_at >= d.t0) AS done_today,
                           count(*) FILTER (WHERE status = 'failed' AND finished_at >= d.t0) AS failed_today,
                           count(*) FILTER (WHERE status = 'done' AND finished_at < now() - interval '1 day')
                             AS done_prev,
                           count(*) FILTER (WHERE status = 'failed' AND finished_at < now() - interval '1 day')
                             AS failed_prev
                    FROM jobs, (SELECT date_trunc('day', now()) AS t0) d
                    WHERE finished_at >= d.t0 - interval '1 day' AND status IN ('done', 'failed')""")[0]
                queue = dicts(conn, """
                    SELECT count(*) FILTER (WHERE status = 'running') AS running,
                           count(*) FILTER (WHERE status = 'queued' AND due_at <= now()) AS queued_due,
                           count(*) FILTER (WHERE status = 'queued' AND due_at > now()) AS queued_later
                    FROM jobs WHERE status IN ('queued', 'running')""")[0]
                events = dicts(conn, """
                    SELECT count(*) FILTER (WHERE severity = 'error' AND ts >= now() - interval '24 hours')
                             AS errors_24h,
                           count(*) FILTER (WHERE severity = 'error' AND ts < now() - interval '24 hours')
                             AS errors_prev,
                           count(*) FILTER (WHERE severity = 'warning' AND ts >= now() - interval '24 hours')
                             AS warnings_24h,
                           count(*) FILTER (WHERE severity = 'warning' AND ts < now() - interval '24 hours')
                             AS warnings_prev
                    FROM meter_events WHERE ts >= now() - interval '48 hours'""")[0]
                events.update(dicts(conn, f"""
                    SELECT count(*) FILTER (WHERE e.severity = 'error') AS open_errors,
                           count(*) FILTER (WHERE e.severity = 'warning') AS open_warnings,
                           count(DISTINCT e.meter_id) AS open_meters
                    FROM meter_events e WHERE {OPEN_EVENT}""")[0])
                clock = dicts(conn, """
                    SELECT count(*) AS checked, count(*) FILTER (WHERE abs(c.drift_s) > %s) AS drifting
                    FROM meters m CROSS JOIN LATERAL (
                      SELECT drift_s FROM clock_checks cc WHERE cc.meter_id = m.meter_id ORDER BY ts DESC LIMIT 1) c
                    WHERE m.enabled""", (drift_s,))[0]
            reads["success_rate_today"] = rate(reads["done_today"], reads["failed_today"])
            reads["success_rate_prev"] = rate(reads["done_prev"], reads["failed_prev"])
            meters["coverage_24h"] = (round(100.0 * meters["read_24h"] / meters["enabled"], 1)
                                      if meters["enabled"] else None)
            clock["threshold_s"] = drift_s
            return {"as_of": cell(as_of.astimezone(zone)), "meters": meters, "reads": reads, "queue": queue,
                    "events": events, "clock": clock}
        return cached(("summary", drift_s), build)

    @app.get("/stats/jobs")
    def stats_jobs(start: Optional[datetime] = Query(None, alias="from", description="default: today 00:00"),
                   end: Optional[datetime] = Query(None, alias="to", description="default: now"),
                   bucket: str = Query("hour", pattern="^(hour|day)$"), _=Depends(viewer)):
        """Reads finished from..to: done / failed / cancelled per hour or day (every bucket,
        also empty ones; buckets start at whole hours / midnights in --tz), and per read
        kind with the median duration of the done ones. Hour buckets: at most 7 days; day
        buckets: at most 92 days."""
        def build():
            s, e = stats_range(start, end, None, timedelta(days=7 if bucket == "hour" else 92))
            p = {"b": bucket, "s": s, "e": e, "step": "1 " + bucket}
            with pool.connection() as conn:
                buckets = dicts(conn, """
                    WITH b AS (SELECT t FROM generate_series(date_trunc(%(b)s, %(s)s::timestamptz),
                                                             %(e)s::timestamptz, %(step)s::interval) t
                               WHERE t < %(e)s)
                    SELECT b.t AS start,
                           count(j.job_id) FILTER (WHERE j.status = 'done') AS done,
                           count(j.job_id) FILTER (WHERE j.status = 'failed') AS failed,
                           count(j.job_id) FILTER (WHERE j.status = 'cancelled') AS cancelled
                    FROM b LEFT JOIN jobs j
                      ON j.finished_at >= greatest(b.t, %(s)s::timestamptz)
                     AND j.finished_at < least(b.t + %(step)s::interval, %(e)s::timestamptz)
                    GROUP BY b.t ORDER BY b.t""", p)
                kinds = dicts(conn, """
                    SELECT kind, count(*) FILTER (WHERE status = 'done') AS done,
                           count(*) FILTER (WHERE status = 'failed') AS failed,
                           count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
                           round((percentile_cont(0.5) WITHIN GROUP (
                                    ORDER BY extract(epoch FROM finished_at - started_at))
                                  FILTER (WHERE status = 'done' AND started_at IS NOT NULL))::numeric, 1) AS median_s
                    FROM jobs WHERE finished_at >= %s AND finished_at < %s
                    GROUP BY kind ORDER BY kind""", (s, e))
            for r in buckets + kinds:
                r["success_rate"] = rate(r["done"], r["failed"])
            totals = {x: sum(b[x] for b in buckets) for x in ("done", "failed", "cancelled")}
            totals["success_rate"] = rate(totals["done"], totals["failed"])
            return {"from": cell(s.astimezone(zone)), "to": cell(e.astimezone(zone)), "bucket": bucket,
                    "buckets": buckets, "kinds": kinds, "totals": totals}
        return cached(("jobs", start, end, bucket), build)

    @app.get("/stats/meters")
    def stats_meters(drift_s: int = Query(300, ge=1, description="clock drift threshold in seconds"),
                     _=Depends(viewer)):
        """Meters per model and per manufacturer (with how many are enabled, online and read
        ok), and the 10 enabled meters whose last clock check is furthest off (> drift_s)."""
        def build():
            with pool.connection() as conn:
                models = dicts(conn, """
                    SELECT m.model, mm.manufacturer, count(*) AS meters,
                           count(*) FILTER (WHERE m.enabled) AS enabled,
                           count(*) FILTER (WHERE m.enabled AND m.online) AS online,
                           count(*) FILTER (WHERE m.enabled AND m.read_status = 'ok') AS read_ok
                    FROM meters m JOIN meter_models mm USING (model)
                    GROUP BY m.model, mm.manufacturer ORDER BY count(*) DESC, m.model""")
                drift = dicts(conn, """
                    SELECT m.serial, c.drift_s, c.ts AS checked_at
                    FROM meters m CROSS JOIN LATERAL (
                      SELECT drift_s, ts FROM clock_checks cc WHERE cc.meter_id = m.meter_id ORDER BY ts DESC LIMIT 1) c
                    WHERE m.enabled AND abs(c.drift_s) > %s ORDER BY abs(c.drift_s) DESC, m.serial LIMIT 10""",
                              (drift_s,))
            makers = {}
            for r in models:
                k = r["manufacturer"] or "(not set)"
                t = makers.setdefault(k, {"manufacturer": k, "models": 0, "meters": 0, "enabled": 0, "online": 0,
                                          "read_ok": 0})
                t["models"] += 1
                for x in ("meters", "enabled", "online", "read_ok"):
                    t[x] += r[x]
            return {"by_model": models,
                    "by_manufacturer": sorted(makers.values(), key=lambda t: (-t["meters"], t["manufacturer"])),
                    "clock_drift": drift, "drift_threshold_s": drift_s}
        return cached(("meters", drift_s), build)

    @app.get("/stats/events")
    def stats_events(start: Optional[datetime] = Query(None, alias="from", description="default: 24 h ago"),
                     end: Optional[datetime] = Query(None, alias="to", description="default: now"),
                     _=Depends(viewer)):
        """HES events from..to (at most 92 days) per severity, per kind (top 20) and the meters
        with the most errors and warnings (top 10); open_by_severity: of those, the error /
        warning events not acknowledged yet."""
        def build():
            s, e = stats_range(start, end, timedelta(days=1), timedelta(days=92))
            with pool.connection() as conn:
                sev = dicts(conn, f"""SELECT e.severity, count(*) AS events, count(*) FILTER (WHERE {OPEN_EVENT}) AS open
                                      FROM meter_events e WHERE e.ts >= %s AND e.ts < %s GROUP BY e.severity""", (s, e))
                kinds = dicts(conn, """
                    SELECT kind, count(*) AS events, count(DISTINCT meter_id) AS meters,
                           count(*) FILTER (WHERE severity = 'error') AS errors,
                           count(*) FILTER (WHERE severity = 'warning') AS warnings,
                           count(*) FILTER (WHERE severity = 'info') AS info
                    FROM meter_events WHERE ts >= %s AND ts < %s
                    GROUP BY kind ORDER BY count(*) DESC, kind LIMIT 20""", (s, e))
                top = dicts(conn, """
                    SELECT m.serial, count(*) AS events,
                           count(*) FILTER (WHERE x.severity = 'error') AS errors,
                           count(*) FILTER (WHERE x.severity = 'warning') AS warnings, max(x.ts) AS last_at
                    FROM meter_events x JOIN meters m USING (meter_id)
                    WHERE x.ts >= %s AND x.ts < %s AND x.severity IN ('error', 'warning')
                    GROUP BY m.serial ORDER BY count(*) FILTER (WHERE x.severity = 'error') DESC, count(*) DESC, m.serial
                    LIMIT 10""", (s, e))
            by_sev = {x: 0 for x in ("error", "warning", "info")}
            by_sev.update({r["severity"]: r["events"] for r in sev})
            open_sev = {"error": 0, "warning": 0}
            open_sev.update({r["severity"]: r["open"] for r in sev if r["severity"] in open_sev})
            return {"from": cell(s.astimezone(zone)), "to": cell(e.astimezone(zone)), "by_severity": by_sev,
                    "open_by_severity": open_sev, "by_kind": kinds, "top_meters": top}
        return cached(("events", start, end), build)

    @app.get("/stats/schedules")
    def stats_schedules(start: Optional[datetime] = Query(None, alias="from", description="default: now - 24 h"),
                        end: Optional[datetime] = Query(None, alias="to", description="default: now"),
                        _=Depends(viewer)):
        """Per schedule: jobs it created from..to by status, success rate, median duration of
        the done ones, last pass and (schedules with `at`) the start of the next slot."""
        def build():
            s_, e_ = stats_range(start, end, timedelta(days=1), timedelta(days=92))
            with pool.connection() as conn:
                items = dicts(conn, """
                    SELECT s.name, s.kind, s.enabled, s.every, s.at, s.spread, g.name AS "group", m.serial,
                           s.last_run_at, s.last_jobs,
                           CASE WHEN s.at IS NOT NULL THEN
                             (date_bin(s.every, now() AT TIME ZONE %(tz)s, timestamp '2000-01-01' + s.at) + s.every)
                               AT TIME ZONE %(tz)s END AS next_slot,
                           count(j.job_id) AS jobs,
                           count(j.job_id) FILTER (WHERE j.status = 'done') AS done,
                           count(j.job_id) FILTER (WHERE j.status = 'failed') AS failed,
                           count(j.job_id) FILTER (WHERE j.status = 'cancelled') AS cancelled,
                           count(j.job_id) FILTER (WHERE j.status IN ('queued', 'running')) AS open,
                           round((percentile_cont(0.5) WITHIN GROUP (
                                    ORDER BY extract(epoch FROM j.finished_at - j.started_at))
                                  FILTER (WHERE j.status = 'done' AND j.started_at IS NOT NULL))::numeric, 1) AS median_s
                    FROM schedules s LEFT JOIN meter_groups g USING (group_id) LEFT JOIN meters m ON m.meter_id = s.meter_id
                    LEFT JOIN jobs j ON j.schedule_id = s.schedule_id AND j.created_at >= %(s)s AND j.created_at < %(e)s
                    GROUP BY s.schedule_id, g.name, m.serial ORDER BY s.name""", {"tz": tz, "s": s_, "e": e_})
            for r in items:
                r["success_rate"] = rate(r["done"], r["failed"])
            return {"from": cell(s_.astimezone(zone)), "to": cell(e_.astimezone(zone)), "items": items}
        return cached(("schedules", start, end), build)

    # energy: active import 1.0.1.8.0.255 (cumulative), in kWh whatever unit the meter reports
    KWH_OBIS = "1.0.1.8.0.255"

    def to_kwh(vals, units):
        return f"""(({vals}->>'{KWH_OBIS}')::float8 * CASE {units} WHEN 'kWh' THEN 1 WHEN 'MWh' THEN 1000
                                                                 ELSE 0.001 END)"""

    @app.get("/stats/energy")
    def stats_energy(days: int = Query(30, ge=1, le=92, description="days before today"),
                     months: int = Query(12, ge=1, le=36, description="months before this one"),
                     _=Depends(viewer)):
        """Fleet energy (active import, kWh). days: per day (meter time) the sum over meters of
        the energy between two daily snapshots one day apart (meters: how many had both);
        today: the latest reading minus today's midnight snapshot. months: per billing period
        (named by the month it covers) the energy between two billing dates one month apart;
        the open period from the meter's running billing values. power_now: the sum of the
        last instant active power read in the last hour."""
        def build():
            with pool.connection() as conn:
                as_of = conn.execute("SELECT now()").fetchone()[0]
                today = as_of.astimezone(zone).date()
                d0 = today - timedelta(days=days)
                t0 = datetime(d0.year, d0.month, d0.day, tzinfo=zone)
                t1 = datetime(today.year, today.month, today.day, tzinfo=zone) + timedelta(days=1)
                p = {"tz": tz, "p": DAILY_PROFILE, "b": BILLING_PROFILE, "s": t0, "e": t1, "k": KWH_OBIS}
                per_day = {r["day"]: r for r in dicts(conn, f"""
                    WITH s AS (SELECT meter_id, (ts AT TIME ZONE %(tz)s)::date AS d,
                                      {to_kwh('vals', f"units->>'{KWH_OBIS}'")} AS kwh
                               FROM load_profile WHERE profile_obis = %(p)s AND ts >= %(s)s AND ts < %(e)s
                                 AND vals ? %(k)s),
                         x AS (SELECT lag(d) OVER w AS day, d - lag(d) OVER w AS gap, kwh - lag(kwh) OVER w AS used
                               FROM s WINDOW w AS (PARTITION BY meter_id ORDER BY d))
                    SELECT day, round(sum(used)::numeric, 3) AS kwh, count(*) AS meters
                    FROM x WHERE gap = 1 AND used >= 0 GROUP BY day""", p)}
                day_rows = []
                for i in range(days):
                    d = (d0 + timedelta(days=i)).isoformat()
                    r = per_day.get(d)
                    day_rows.append({"date": d, "kwh": r["kwh"] if r else None, "meters": r["meters"] if r else 0})
                today_row = dicts(conn, f"""
                    SELECT round(sum(r.kwh - s.kwh)::numeric, 3) AS kwh, count(*) AS meters, max(r.ts) AS read_at
                    FROM (SELECT meter_id, {to_kwh('vals', f"units->>'{KWH_OBIS}'")} AS kwh FROM load_profile
                          WHERE profile_obis = %(p)s AND ts >= %(t)s AND ts < %(e)s AND vals ? %(k)s
                            AND ts = (SELECT min(ts) FROM load_profile l2 WHERE l2.meter_id = load_profile.meter_id
                                        AND l2.profile_obis = %(p)s AND l2.ts >= %(t)s AND l2.ts < %(e)s)) s
                    JOIN LATERAL (SELECT ts, value * CASE unit WHEN 'kWh' THEN 1 WHEN 'MWh' THEN 1000 ELSE 0.001 END AS kwh
                                  FROM readings WHERE meter_id = s.meter_id AND obis = %(k)s AND ts >= %(t)s
                                  ORDER BY ts DESC LIMIT 1) r ON true
                    WHERE r.kwh >= s.kwh""", {**p, "t": t1 - timedelta(days=1)})[0]
                m0 = today.replace(day=1)
                for _i in range(months):
                    m0 = (m0 - timedelta(days=1)).replace(day=1)
                b0 = datetime(m0.year, m0.month, 1, tzinfo=zone)
                per_month = {r["month"]: r for r in dicts(conn, f"""
                    WITH s AS (SELECT meter_id, date_trunc('month', ts AT TIME ZONE %(tz)s)::date AS mo,
                                      {to_kwh('vals', f"units->>'{KWH_OBIS}'")} AS kwh
                               FROM load_profile WHERE profile_obis = %(b)s AND ts >= %(s)s AND vals ? %(k)s),
                         x AS (SELECT lag(mo) OVER w AS m1, mo, kwh - lag(kwh) OVER w AS used
                               FROM s WINDOW w AS (PARTITION BY meter_id ORDER BY mo))
                    SELECT to_char(m1, 'YYYY-MM') AS month, round(sum(used)::numeric, 3) AS kwh, count(*) AS meters
                    FROM x WHERE m1 + interval '1 month' = mo AND used >= 0 GROUP BY m1""", {**p, "s": b0})}
                open_row = dicts(conn, f"""
                    SELECT round(sum(c.kwh - l.kwh)::numeric, 3) AS kwh, count(*) AS meters, max(c.ts) AS read_at
                    FROM (SELECT meter_id, ts, {to_kwh('vals', f"units->>'{KWH_OBIS}'")} AS kwh FROM billing_current
                          WHERE profile_obis = %(b)s AND vals ? %(k)s) c
                    JOIN LATERAL (SELECT {to_kwh('vals', f"units->>'{KWH_OBIS}'")} AS kwh FROM load_profile
                                  WHERE meter_id = c.meter_id AND profile_obis = %(b)s AND ts <= c.ts AND vals ? %(k)s
                                    AND date_trunc('month', ts AT TIME ZONE %(tz)s) = date_trunc('month', %(m)s::timestamp)
                                  ORDER BY ts DESC LIMIT 1) l ON true
                    WHERE c.kwh >= l.kwh""", {**p, "m": datetime(today.year, today.month, 1)})[0]
                power = dicts(conn, """
                    SELECT round(sum(r.value * CASE r.unit WHEN 'kW' THEN 1 WHEN 'MW' THEN 1000 ELSE 0.001 END)::numeric, 3)
                             AS kw, count(*) AS meters
                    FROM meters m JOIN LATERAL (SELECT value, unit FROM readings
                                                WHERE meter_id = m.meter_id AND obis = '1.0.1.7.0.255'
                                                  AND ts >= now() - interval '1 hour' ORDER BY ts DESC LIMIT 1) r ON true
                    WHERE m.enabled""")[0]
                reporting = conn.execute("""SELECT count(*) FILTER (WHERE enabled),
                                                   count(*) FILTER (WHERE enabled AND last_read_at >= now() - interval '24 hours')
                                            FROM meters""").fetchone()
            month_rows = []
            mo = m0
            for _i in range(months):
                k = mo.strftime("%Y-%m")
                r = per_month.get(k)
                month_rows.append({"month": k, "kwh": r["kwh"] if r else None, "meters": r["meters"] if r else 0})
                mo = (mo + timedelta(days=32)).replace(day=1)
            month_rows.append({"month": today.strftime("%Y-%m"), "kwh": open_row["kwh"], "meters": open_row["meters"],
                               "open": True, "read_at": open_row["read_at"]})
            return {"as_of": cell(as_of.astimezone(zone)), "unit": "kWh", "days": day_rows,
                    "today": {"date": today.isoformat(), **today_row}, "months": month_rows,
                    "power_now": power, "meters": {"enabled": reporting[0], "read_24h": reporting[1]}}
        return cached(("energy", days, months), build)

    @app.get("/health")
    def health():
        with pool.connection() as conn:
            v = conn.execute("SELECT value FROM schema_meta WHERE key = 'version'").fetchone()
        return {"ok": True, "schema": int(v[0]) if v else None}

    # ------------------------------------------------------------ viewer
    METER_COLS = """m.serial, m.model, m.device_id, m.enabled, m.location, m.client_sap, m.server_addr, m.auth,
                    m.password <> '' AS password_set, m.online, m.last_seen_at, m.read_status,
                    m.last_read_at, m.last_error_at, m.last_error,
                    CASE WHEN m.trace_until > now() THEN m.trace_until END AS trace_until,
                    c.drift_s AS clock_drift_s, c.ts AS clock_checked_at,
                    bd.imei AS board_imei, bd.ip_addr AS board_ip, bd.iccid AS board_iccid"""
    METER_FROM = """FROM meters m LEFT JOIN LATERAL (
                      SELECT ts, drift_s FROM clock_checks cc WHERE cc.meter_id = m.meter_id ORDER BY ts DESC LIMIT 1
                    ) c ON true LEFT JOIN devices bd ON bd.device_id = m.device_id"""

    # sort name -> (expression, cast, neutral value for NULL / empty, empty test or None)
    METER_SORTS = {
        "serial": ("m.serial", "text", None, None),
        "model": ("m.model", "text", None, None),
        "location": ("m.location", "text", "''", "m.location = ''"),
        "last_read_at": ("m.last_read_at", "timestamptz", "'epoch'::timestamptz", "m.last_read_at IS NULL"),
        "last_seen_at": ("m.last_seen_at", "timestamptz", "'epoch'::timestamptz", "m.last_seen_at IS NULL"),
        "clock_drift_s": ("abs(c.drift_s)", "float8", "0", "c.drift_s IS NULL"),
    }
    # values=true: column -> (OBIS, value in kilo units: kWh, kVAh, kW). The order fixes the join aliases v0, v1, ...
    METER_VALUES = {
        "energy_kwh": (KWH_OBIS, True), "kvah": ("1.0.9.8.0.255", True), "power_kw": ("1.0.1.7.0.255", True),
        "md_kw": ("1.0.1.6.0.255", True), "pf": ("1.0.13.7.0.255", False),
        "v_r": ("1.0.32.7.0.255", False), "v_y": ("1.0.52.7.0.255", False), "v_b": ("1.0.72.7.0.255", False),
        "i_r": ("1.0.31.7.0.255", False), "i_y": ("1.0.51.7.0.255", False), "i_b": ("1.0.71.7.0.255", False),
    }
    def meter_value(name):
        """SQL of a METER_VALUES column from its join v<i> (kilo values scaled from the unit's prefix)."""
        i = list(METER_VALUES).index(name)
        kilo = METER_VALUES[name][1]
        return (f"v{i}.value * CASE WHEN v{i}.unit LIKE 'k%%' THEN 1 WHEN v{i}.unit LIKE 'M%%' THEN 1000 ELSE 0.001 END"
                if kilo else f"v{i}.value")
    VALUE_SORTS = {n: (meter_value(n), "float8", "0", f"v{list(METER_VALUES).index(n)}.value IS NULL")
                   for n in ("energy_kwh", "kvah", "power_kw", "md_kw")}
    VALUE_SORTS["open_alarms"] = ("coalesce(oa.n, 0)", "bigint", None, None)
    METER_SORTS.update(VALUE_SORTS)

    @app.get("/meters/locations")
    def meter_locations(_=Depends(viewer)):
        """Distinct non-empty meter locations with their meter counts."""
        with pool.connection() as conn:
            rows = conn.execute("""SELECT location, count(*) FROM meters WHERE location <> ''
                                   GROUP BY location ORDER BY location""").fetchall()
        return {"items": [{"location": r[0], "meters": r[1]} for r in rows], "next": None}

    @app.get("/meters")
    def meters(problems: bool = Query(False, description="enabled meters offline / unknown link, or last read error / partial"),
               group: Optional[str] = None, model: Optional[str] = None,
               read_status: Optional[str] = Query(None, pattern="^(never|ok|partial|error)$"),
               online: Optional[bool] = None,
               alarms: Optional[bool] = Query(None, description="true: with open error / warning events; false: none"),
               stale: Optional[bool] = Query(None, description="true: never read or not read in 24 h; false: read in 24 h"),
               q: Optional[str] = Query(None, description="serial starts with this"),
               drift_over: Optional[float] = Query(None, ge=0, description="last clock check off by more than this many seconds"),
               location: Optional[str] = Query(None, description="location contains this (any case)"),
               sort: str = Query("serial", pattern="^(" + "|".join(METER_SORTS) + ")$",
                                 description="sort column; empty values sort last, clock_drift_s by size"),
               dir: str = Query("asc", pattern="^(asc|desc)$"),
               values: bool = Query(False, description="add the last values read: " + ", ".join(METER_VALUES)
                                                       + "; when (values_at, the newest) and open_alarms "
                                                         "(open error / warning events)"),
               format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        where, vals = [], []
        if q:
            where.append("m.serial LIKE %s"); vals.append(q.replace("\\", "\\\\").replace("%", "\\%")
                                                           .replace("_", "\\_") + "%")
        if drift_over is not None:
            where.append("abs(c.drift_s) > %s"); vals.append(drift_over)
        if location:
            where.append("m.location ILIKE %s"); vals.append("%" + location.replace("\\", "\\\\")
                                                              .replace("%", "\\%").replace("_", "\\_") + "%")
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
        if alarms is not None:
            where.append(("" if alarms else "NOT ") + f"""EXISTS (SELECT 1 FROM meter_events e
                                                        WHERE e.meter_id = m.meter_id AND {OPEN_EVENT})""")
        if stale is not None:
            where.append(("" if stale else "NOT ") + "(m.last_read_at IS NULL OR m.last_read_at < now() - interval '24 hours')")
        expr, cast, neutral, is_empty = METER_SORTS[sort]
        desc = dir == "desc"
        keys = []
        if is_empty:  # empty values last in both directions: the flag sorts in the page direction too
            keys.append((f"({is_empty}) = {'false' if desc else 'true'}", "boolean"))
            expr = f"coalesce({expr}, {neutral})" if neutral != "''" else expr
        if sort != "serial":
            keys.append((expr, cast))
        keys.append(("m.serial", "text"))
        kcols = ", ".join(f"{e} AS _k{i}" for i, (e, _c) in enumerate(keys))
        cols, frm = METER_COLS, METER_FROM
        if values or sort in VALUE_SORTS:  # a value sort needs the value columns
            sel, joins = [], []
            for i, (name, (obis, _kilo)) in enumerate(METER_VALUES.items()):
                sel.append(f"round(({meter_value(name)})::numeric, 3) AS {name}")
                joins.append(f"""LEFT JOIN LATERAL (SELECT ts, value, unit FROM readings WHERE meter_id = m.meter_id
                                   AND obis = '{obis}' ORDER BY ts DESC LIMIT 1) v{i} ON true""")
            cols += ", " + ", ".join(sel) + ", greatest(" + ", ".join(f"v{i}.ts" for i in range(len(METER_VALUES)))                 + ") AS values_at, coalesce(oa.n, 0) AS open_alarms"
            frm += " " + " ".join(joins) + f""" LEFT JOIN LATERAL (SELECT count(*) AS n FROM meter_events e
                                                  WHERE e.meter_id = m.meter_id AND {OPEN_EVENT}) oa ON true"""
        return page(f"SELECT {cols}, {kcols} {frm}", where, vals, keys,
                    desc, format, limit, cursor, "meters")

    @app.get("/meters/{serial}")
    def meter(serial: str, _=Depends(viewer)):  # also called after a change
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
                """SELECT DISTINCT ON (r.obis) r.obis, obis_name(r.obis, m.model) AS name, r.value,
                          r.value_text, r.unit, r.ts
                   FROM readings r JOIN meters m USING (meter_id)
                   WHERE m.serial = %s ORDER BY r.obis, r.ts DESC""", (serial,))
            names = [d.name for d in cur.description]
            out["latest_readings"] = [{n: cell(v) for n, v in zip(names, r)} for r in cur]
            mid, model = meter_row(conn, serial)
            out["nameplate"] = nameplate_out(conn, mid, model)
            out["tariff"] = tariff_out(conn, mid)
            out["open_alarms"] = dicts(conn, f"""
                SELECT count(*) FILTER (WHERE e.severity = 'error') AS errors,
                       count(*) FILTER (WHERE e.severity = 'warning') AS warnings
                FROM meter_events e WHERE e.meter_id = %s AND {OPEN_EVENT}""", (mid,))[0]
            out["open_conditions"] = dicts(conn, "SELECT o.ts, o.ts_net, o.code, o.name, o.category, o.severity FROM ("
                                           + OPEN_SQL.format(where="l.meter_id = %s") + ") o ORDER BY o.ts DESC", (mid,))
            out["last_events"] = last_events_out(conn, mid, model)
        return out

    def last_events_out(conn, mid, model):
        """The newest stored entry of each event log of the meter's model, with its bookmark
        (meter_log_state): [{log, log_name, ts, ts_net, code, name, action, category, alarm,
        checked_at, read_at, pending}]. pending: the last event check saw a newer entry
        than the last read of the log stored (its read is queued or failed)."""
        return dicts(conn, """
            SELECT o.obis AS log, o.name AS log_name, l.ts, l.ts_net, l.code, c.name, c.action,
                   ec.category, c.alarm,
                   s.checked_at, s.read_at,
                   (s.seen_ts IS NOT NULL AND s.seen_ts IS DISTINCT FROM s.reg_ts) AS pending
            FROM model_objects o
            LEFT JOIN meter_log_state s ON s.meter_id = %(mid)s AND s.log_obis = o.obis
            LEFT JOIN LATERAL (SELECT ts, ts_net, code FROM meter_log
                               WHERE meter_id = %(mid)s AND log_obis = o.obis
                               ORDER BY ts DESC, received_at DESC LIMIT 1) l ON true
            LEFT JOIN event_codes c ON c.code = l.code
            LEFT JOIN LATERAL (SELECT (ARRAY['voltage', 'current', 'power', 'transaction', 'other',
                                             'non_rollover', 'control'])[split_part(o.obis, '.', 5)::int + 1]
                               AS category) ec ON true
            WHERE o.model = %(model)s AND o.enabled AND o.read_group = 'events' AND o.obis LIKE '0.0.99.98.%%'
            ORDER BY o.obis""", {"mid": mid, "model": model})

    def nameplate_out(conn, mid, model):
        """The meter's latest name plate as {read_at, changed_at, values: [{obis, name, value,
        unit}]} (labelled codes first), or None before the first nameplate read."""
        np = hes_cli.nameplate_of(conn, mid)
        if np is None:
            return None
        names = hes_cli.names_of_keys(conn, mid, list(np["vals"]))
        order = lambda kv: (kv[0] not in hes_cli.NAMEPLATE_LABELS,  # noqa: E731
                            hes_cli.obis_key(kv[0].split(":")[0]), kv[0])
        values = [{"obis": k, "name": names.get(k) or "", "value": v,
                   "unit": np["units"].get(k)} for k, v in sorted(np["vals"].items(), key=order)]
        return {"read_at": cell(np["read_at"]), "changed_at": cell(np["changed_at"]), "values": values}

    def tariff_out(conn, mid, day=None):
        """The meter's time-of-day calendar and schedules from the last tariff read, or None:
        {read_at, changed_at, data (as stored), calendar: obis, zones_by: selector | position
        (the model's tod_zones), today: {date, season, week,
        day_id, zones: [{from, to, zone}]}, zone_hours: {zone: "06:00-10:00"}, pending:
        {name, activate_at} | null, schedules: [{obis, text, times}]}."""
        t = hes_cli.tariff_of(conn, mid)
        if t is None:
            return None
        day = day or datetime.now(zone).date()
        by = hes_cli.tod_zones_of(conn, mid)
        obis, cal = hes_cli.calendar_of(t["data"])
        act = (cal or {}).get("active")
        today = hes_cli.tariff_day(act, day, by)
        return {"read_at": cell(t["read_at"]), "changed_at": cell(t["changed_at"]), "data": t["data"],
                "calendar": obis, "zones_by": by, "today": dict(today, date=day.isoformat()) if today else None,
                "zone_hours": {str(z): h for z, h in hes_cli.zone_hours(act, by).items()},
                "pending": hes_cli.pending_of(cal),
                "schedules": [{"obis": o, "text": hes_cli.schedule_text(e), "times": e.get("times") or []}
                              for o, e in sorted(t["data"].items()) if e.get("class") == 22]}

    @app.get("/meters/{serial}/tariff")
    def meter_tariff(serial: str, day: Optional[date] = Query(None, alias="date",
                                                              description="zones of this day (default today)"),
                     _=Depends(viewer)):
        """Time-of-day zones from the last tariff read (null: none yet)."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            return {"tariff": tariff_out(conn, mid, day)}

    @app.get("/meters/{serial}/nameplate")
    def meter_nameplate(serial: str, _=Depends(viewer)):
        """Who the meter is and how it is set up, from the last nameplate read (null: none yet)."""
        with pool.connection() as conn:
            mid, model = meter_row(conn, serial)
            return {"nameplate": nameplate_out(conn, mid, model)}

    @app.get("/names")
    def names(model: Optional[str] = None, search: Optional[str] = None, _=Depends(viewer)):
        """Display names of OBIS codes. names: {code: name} for the model (its own names,
        then the IS 15959 / edited general names, then its object names; no model: the
        general names). items: the same as rows with their source (standard, edited,
        custom, model, object) and the IS 15959 name; search filters items. A key
        "code:5" is named "<name> time", "code:N" "<name> (attribute N)"."""
        with pool.connection() as conn:
            try:
                hes_cli.check_model(conn, model)
            except hes_cli.NotFound as e:
                raise HTTPException(404, str(e))
            items = hes_cli.names_list(conn, model or "")
        found = [dict(r, updated_at=cell(r["updated_at"])) for r in items]
        if search:
            t = search.lower()
            found = [r for r in found if t in r["obis"] or t in r["name"].lower()]
        return {"model": model, "names": {r["obis"]: r["name"] for r in items}, "items": found}

    @app.get("/meters/{serial}/unnamed")
    def unnamed(serial: str, _=Depends(viewer)):
        """Codes the meter has stored values for (readings, profiles, billing, logs, name
        plate) that have no name: [{key, source}]."""
        with pool.connection() as conn:
            mid, model = meter_row(conn, serial)
            return {"model": model, "items": hes_cli.unnamed_keys(conn, mid)}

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
        return page("""SELECT r.ts, r.obis, obis_name(r.obis, %s) AS name, r.value, r.value_text, r.unit,
                              r.ts AS _k0, r.obis AS _k1
                       FROM readings r""",
                    where, [model] + vals, [("r.ts", "timestamptz"), ("r.obis", "text")], True,
                    format, limit, cursor, f"readings-{serial}")

    @app.get("/meters/{serial}/load-profile")
    def load_profile(serial: str, start: Optional[datetime] = Query(None, alias="from"),
                     end: Optional[datetime] = Query(None, alias="to"), profile: Optional[str] = None,
                     time: str = Query("meter", pattern="^(meter|network)$",
                                       description="which time from / to and the order use: meter (ts, the "
                                                   "meter's clock) or network (ts_net, ts - drift_s)"),
                     format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                     _=Depends(viewer)):
        """Profile rows: ts is the meter's own capture time, ts_net the same instant in network
        time (ts - drift_s); time_src says where drift_s came from (session, earlier, jump,
        backfill, none)."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
        col = "coalesce(ts_net, ts)" if time == "network" else "ts"
        where, vals = ["meter_id = %s"], [mid]
        time_range(col, start, end, where, vals)
        if profile:
            where.append("profile_obis = %s"); vals.append(profile)
        keys = [(col, "timestamptz"), ("profile_obis", "text")] + ([("ts", "timestamptz")] if time == "network" else [])
        kcols = ", ".join(f"{e} AS _k{i}" for i, (e, _c) in enumerate(keys))
        return page(f"""SELECT ts, coalesce(ts_net, ts) AS ts_net, drift_s, time_src, profile_obis, vals, units,
                               received_at, {kcols}
                        FROM load_profile""", where, vals, keys, True,
                    format, limit, cursor, f"load-profile-{serial}")

    BILLING_PROFILE, DAILY_PROFILE = "1.0.98.1.0.255", "1.0.99.2.0.255"     # IS 15959

    @app.get("/meters/{serial}/billing")
    def meter_billing(serial: str, start: Optional[datetime] = Query(None, alias="from"),
                      end: Optional[datetime] = Query(None, alias="to"),
                      profile: Optional[str] = Query(None, pattern=r"^\d{1,3}(\.\d{1,3}){5}$",
                                                     description=f"billing profile (default {BILLING_PROFILE})"),
                      time: str = Query("meter", pattern="^(meter|network)$"),
                      format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                      _=Depends(viewer)):
        """Closed billing periods, newest first: ts is the billing date (meter time). The open
        period's running values are at /meters/{serial}/billing/current."""
        return load_profile(serial, start, end, profile or BILLING_PROFILE, time, format, limit, cursor)

    @app.get("/meters/{serial}/billing/current")
    def meter_billing_current(serial: str, profile: Optional[str] = Query(None, pattern=r"^\d{1,3}(\.\d{1,3}){5}$"),
                              _=Depends(viewer)):
        """The open billing period's values as of the last billing read (null: none yet)."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            cur = conn.execute("""SELECT ts, ts_net, profile_obis, vals, units, received_at FROM billing_current
                                  WHERE meter_id = %s AND profile_obis = %s""", (mid, profile or BILLING_PROFILE))
            names = [d.name for d in cur.description]
            row = cur.fetchone()
        return {"current": {n: cell(v) for n, v in zip(names, row)} if row else None}

    @app.get("/meters/{serial}/daily")
    def meter_daily(serial: str, start: Optional[datetime] = Query(None, alias="from"),
                    end: Optional[datetime] = Query(None, alias="to"),
                    time: str = Query("meter", pattern="^(meter|network)$"),
                    format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                    _=Depends(viewer)):
        """Daily load profile (midnight energy snapshots), newest first."""
        return load_profile(serial, start, end, DAILY_PROFILE, time, format, limit, cursor)

    def fleet_profile(obis, start, end, latest, group, model, q, missing, format, limit, cursor, filename, used="prev"):
        """One row per meter (serial order) with its profile row in [start, end) meter time
        (the latest or the first one), or none (missing). CSV: one column per channel.
        used_kwh: active import energy between the row and the meter's previous row of the
        profile (used='prev': the period the billing row closes) or its next row (used='next':
        the day that starts at a daily snapshot); null without both."""
        where, vals = [], []
        if q:
            where.append("m.serial LIKE %s"); vals.append(q.replace("\\", "\\\\").replace("%", "\\%")
                                                           .replace("_", "\\_") + "%")
        if group:
            where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                    WHERE gm.meter_id = m.meter_id AND g.name = %s)"""); vals.append(group)
        if model:
            where.append("m.model = %s"); vals.append(model)
        if missing is not None:
            where.append("l.ts IS NULL" if missing else "l.ts IS NOT NULL")
        cols = "l.vals, l.units"
        lvals = [obis, start, end]
        if format == "csv":
            with pool.connection() as conn:
                chans = [r[0] for r in conn.execute(
                    """SELECT DISTINCT k FROM load_profile, jsonb_object_keys(vals) k
                       WHERE profile_obis = %s AND ts >= %s AND ts < %s ORDER BY k LIMIT 300""", lvals).fetchall()]
            cols = ", ".join(f"l.vals->>'{c}' AS \"{c}\"" for c in chans if re.fullmatch(r"[0-9.:]+", c)) or "l.vals"
        nb = "<" if used == "prev" else ">"
        kwh_l = to_kwh("l.vals", "l.units->>'%s'" % KWH_OBIS)
        kwh_p = to_kwh("p.vals", "p.units->>'%s'" % KWH_OBIS)
        used_sql = (f"round(({kwh_l} - {kwh_p})::numeric, 3)" if used == "prev"
                    else f"round(({kwh_p} - {kwh_l})::numeric, 3)")
        return page(f"""SELECT m.serial, m.model, m.location, l.ts, coalesce(l.ts_net, l.ts) AS ts_net, l.time_src,
                               l.ts IS NULL AS missing, {cols}, {used_sql} AS used_kwh, p.ts AS used_from_ts,
                               m.serial AS _k0
                        FROM meters m LEFT JOIN LATERAL (
                          SELECT ts, ts_net, time_src, vals, units FROM load_profile
                          WHERE meter_id = m.meter_id AND profile_obis = %s AND ts >= %s AND ts < %s
                          ORDER BY ts {'DESC' if latest else 'ASC'} LIMIT 1) l ON true
                        LEFT JOIN LATERAL (
                          SELECT ts, vals, units FROM load_profile
                          WHERE meter_id = m.meter_id AND profile_obis = %s AND ts {nb} l.ts AND vals ? %s
                          ORDER BY ts {'DESC' if used == 'prev' else 'ASC'} LIMIT 1) p ON true""",
                    where, lvals + [obis, KWH_OBIS] + vals, [("m.serial", "text")], False, format, limit, cursor, filename)

    def month_range(month):
        try:
            y, mo = (int(x) for x in month.split("-"))
            a = datetime(y, mo, 1, tzinfo=zone)
        except ValueError:
            raise HTTPException(400, "month must be YYYY-MM")
        return a, (a + timedelta(days=32)).replace(day=1)

    @app.get("/billing")
    def billing(month: str = Query(..., pattern=r"^\d{4}-\d{2}$",
                                   description="billing date in this month (meter time), e.g. 2026-12 for "
                                               "the period closed on 1 December"),
                group: Optional[str] = None, model: Optional[str] = None,
                q: Optional[str] = Query(None, description="serial starts with this"),
                missing: Optional[bool] = Query(None, description="true: only meters without a billing row; false: only with"),
                profile: Optional[str] = Query(None, pattern=r"^\d{1,3}(\.\d{1,3}){5}$"),
                format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        """Each meter's billing row of a month (the latest billing date in it), or missing;
        used_kwh: the energy of the period it closes (since the previous billing date)."""
        a, b = month_range(month)
        return fleet_profile(profile or BILLING_PROFILE, a, b, True, group, model, q, missing,
                             format, limit, cursor, f"billing-{month}")

    @app.get("/daily")
    def daily(date_: date = Query(..., alias="date", description="day (meter time)"),
              group: Optional[str] = None, model: Optional[str] = None,
              q: Optional[str] = Query(None, description="serial starts with this"),
              missing: Optional[bool] = None,
              format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        """Each meter's daily snapshot of a day (the first one, normally midnight), or missing;
        used_kwh: the energy of that day (to the next snapshot)."""
        a = datetime(date_.year, date_.month, date_.day, tzinfo=zone)
        return fleet_profile(DAILY_PROFILE, a, a + timedelta(days=1), False, group, model, q, missing,
                             format, limit, cursor, f"daily-{date_.isoformat()}", used="next")

    LOG_CATEGORIES = ("voltage", "current", "power", "transaction", "other", "non_rollover", "control")
    LOG_SELECT = """SELECT l.ts, coalesce(l.ts_net, l.ts) AS ts_net, l.time_src, m.serial, l.log_obis, l.code,
                           coalesce(c.name, 'code ' || l.code) AS name, c.category, c.action, c.alarm AS severity,
                           l.vals, l.units, l.received_at,
                           l.ts AS _k0, l.meter_id AS _k1, l.log_obis AS _k2, l.code AS _k3
                    FROM meter_log l JOIN meters m USING (meter_id) LEFT JOIN event_codes c USING (code)"""
    LOG_KEYS = [("l.ts", "timestamptz"), ("l.meter_id", "bigint"), ("l.log_obis", "text"), ("l.code", "integer")]
    LogFrom = Query(None, alias="from", description="event time (meter time) at or after")
    LogTo = Query(None, alias="to", description="event time (meter time) before")
    LogObis = Query(None, pattern=r"^\d{1,3}(\.\d{1,3}){5}$", description="one event log, e.g. 0.0.99.98.2.255")
    LogCategory = Query(None, pattern="^(" + "|".join(LOG_CATEGORIES) + ")$")

    def log_filter(where, vals, log, category, code, severity, start, end):
        if log:
            where.append("l.log_obis = %s"); vals.append(log)
        if category:
            where.append("c.category = %s"); vals.append(category)
        if code is not None:
            where.append("l.code = %s"); vals.append(code)
        if severity:
            where.append("c.alarm = %s"); vals.append(severity)
        time_range("l.ts", start, end, where, vals)

    @app.get("/meters/{serial}/logs")
    def meter_logs(serial: str, log: Optional[str] = LogObis, category: Optional[str] = LogCategory,
                   code: Optional[int] = None,
                   severity: Optional[str] = Query(None, pattern="^(info|warning|error)$",
                                                   description="events whose code raises alarms of this severity"),
                   start: Optional[datetime] = LogFrom, end: Optional[datetime] = LogTo,
                   format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                   _=Depends(viewer)):
        """The meter's own event log (IS 15959 0.0.99.98.x, read by events jobs), newest first:
        event code and its name, category, occurred / restored, the values captured with it."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
        where, vals = ["l.meter_id = %s"], [mid]
        log_filter(where, vals, log, category, code, severity, start, end)
        return page(LOG_SELECT, where, vals, LOG_KEYS, True, format, limit, cursor, f"meter-log-{serial}")

    OPEN_SQL = """SELECT * FROM (
                    SELECT DISTINCT ON (l.meter_id, least(c.code, c.pair))
                           l.meter_id, l.ts, coalesce(l.ts_net, l.ts) AS ts_net, l.log_obis, l.code, c.name,
                           c.category, c.action, (SELECT a.alarm FROM event_codes a
                                                  WHERE a.code = least(c.code, c.pair)) AS severity, l.vals
                    FROM meter_log l JOIN event_codes c USING (code)
                    WHERE c.pair IS NOT NULL AND {where}
                    ORDER BY l.meter_id, least(c.code, c.pair), l.ts DESC, (c.action = 'restored') DESC) x
                  WHERE x.action = 'occurred'"""

    @app.get("/meters/{serial}/logs/open")
    def meter_logs_open(serial: str, _=Depends(viewer)):
        """Conditions the meter logged as occurred and not (yet) as restored: the latest
        event of each occurred / restored pair is an occurrence."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            cur = conn.execute(OPEN_SQL.format(where="l.meter_id = %s") + " ORDER BY x.ts DESC", (mid,))
            names = [d.name for d in cur.description]
            rows = cur.fetchall()
            summary = conn.execute(
                """SELECT count(*) AS events, max(l.ts) AS last_at, max(l.received_at) AS read_at
                   FROM meter_log l WHERE l.meter_id = %s""", (mid,)).fetchone()
        return {"open": [{n: cell(v) for n, v in zip(names, r) if n != "meter_id"} for r in rows],
                "events": summary[0], "last_at": cell(summary[1]), "read_at": cell(summary[2])}

    @app.get("/stats/attention")
    def stats_attention(limit: int = Query(50, ge=1, le=500), _=Depends(viewer)):
        """Enabled meters that need a look, worst first: open (not acknowledged) error / warning
        events, conditions the meter logged as occurred and not restored (tamper, supply),
        link offline, last read failed / partial, never read or not read in 24 h.
        Each item has issues: [{kind, text, severity: bad | warn}]; total counts all such meters."""
        def build():
            with pool.connection() as conn:
                as_of = conn.execute("SELECT now()").fetchone()[0]
                rows = dicts(conn, f"""
                    WITH ev AS (SELECT e.meter_id, count(*) FILTER (WHERE e.severity = 'error') AS open_errors,
                                       count(*) FILTER (WHERE e.severity = 'warning') AS open_warnings
                                FROM meter_events e WHERE {OPEN_EVENT} AND e.meter_id IS NOT NULL GROUP BY e.meter_id),
                         cond AS (SELECT o.meter_id, array_agg(o.name ORDER BY o.ts DESC) AS conditions,
                                         bool_or(o.severity = 'error') AS cond_error
                                  FROM ({OPEN_SQL.format(where="true")}) o GROUP BY o.meter_id)
                    SELECT m.serial, m.location, m.online, m.read_status, m.last_read_at, m.last_error,
                           coalesce(ev.open_errors, 0) AS open_errors, coalesce(ev.open_warnings, 0) AS open_warnings,
                           coalesce(cond.conditions, '{{}}') AS conditions, coalesce(cond.cond_error, false) AS cond_error,
                           coalesce(m.last_read_at < now() - interval '24 hours', false) AS stale
                    FROM meters m LEFT JOIN ev USING (meter_id) LEFT JOIN cond USING (meter_id)
                    WHERE m.enabled AND (ev.meter_id IS NOT NULL OR cond.meter_id IS NOT NULL OR m.online = false
                                         OR m.read_status IN ('error', 'partial', 'never')
                                         OR m.last_read_at < now() - interval '24 hours')""")
            items = []
            for r in rows:
                issues = []
                if r["open_errors"]:
                    issues.append({"kind": "alarm", "severity": "bad",
                                   "text": f"{r['open_errors']} open error{'s' if r['open_errors'] > 1 else ''}"})
                if r["open_warnings"]:
                    issues.append({"kind": "alarm", "severity": "warn",
                                   "text": f"{r['open_warnings']} open warning{'s' if r['open_warnings'] > 1 else ''}"})
                for name in r["conditions"]:
                    issues.append({"kind": "condition", "severity": "bad" if r["cond_error"] else "warn", "text": name})
                if r["online"] is False:
                    issues.append({"kind": "offline", "severity": "bad", "text": "link offline"})
                if r["read_status"] == "never":
                    issues.append({"kind": "never_read", "severity": "warn", "text": "never read"})
                elif r["read_status"] == "error":
                    issues.append({"kind": "read_failed", "severity": "bad", "text": "last read failed"})
                elif r["read_status"] == "partial":
                    issues.append({"kind": "read_partial", "severity": "warn", "text": "last read partial"})
                if r["stale"]:
                    issues.append({"kind": "stale", "severity": "warn", "text": "not read in 24 h"})
                if not issues:
                    continue
                bad = sum(i["severity"] == "bad" for i in issues)
                items.append(((-bad, -len(issues), r["serial"]),
                              {**{k: v for k, v in r.items() if k not in ("cond_error", "stale")},
                               "severity": "bad" if bad else "warn", "issues": issues}))
            items = [x for _k, x in sorted(items, key=lambda t: t[0])]
            return {"as_of": cell(as_of.astimezone(zone)), "total": len(items), "items": items[:limit]}
        return cached(("attention", limit), build)

    @app.get("/meters/{serial}/logs/outages")
    def meter_outages(serial: str, start: Optional[datetime] = LogFrom, end: Optional[datetime] = LogTo,
                      _=Depends(viewer)):
        """Power failures (101) paired with the next restoration (102), meter time, newest
        first (at most 500): start, end (null while still out) and minutes."""
        with pool.connection() as conn:
            mid, _model = meter_row(conn, serial)
            where, vals = ["meter_id = %s", "code IN (101, 102)"], [mid]
            time_range("ts", start, end, where, vals)
            rows = conn.execute(f"""SELECT ts, code FROM meter_log WHERE {' AND '.join(where)}
                                    ORDER BY ts, code""", vals).fetchall()
        out, open_at = [], None
        for ts, code in rows:
            if code == 101:
                if open_at is not None:                 # a failure with no restoration logged
                    out.append({"start": open_at, "end": None})
                open_at = ts
            elif open_at is not None:
                out.append({"start": open_at, "end": ts})
                open_at = None
        if open_at is not None:
            out.append({"start": open_at, "end": None, "ongoing": True})
        items = [{"start": cell(o["start"]), "end": cell(o["end"]), "ongoing": o.get("ongoing", False),
                  "minutes": round((o["end"] - o["start"]).total_seconds() / 60, 1) if o["end"] else None}
                 for o in reversed(out)][:500]
        done = [i["minutes"] for i in items if i["minutes"] is not None]
        return {"items": items, "count": len(items), "minutes": round(sum(done), 1)}

    @app.get("/logs")
    def fleet_logs(serial: Optional[str] = None, group: Optional[str] = None, model: Optional[str] = None,
                   log: Optional[str] = LogObis, category: Optional[str] = LogCategory, code: Optional[int] = None,
                   severity: Optional[str] = Query(None, pattern="^(info|warning|error)$",
                                                   description="events whose code raises alarms of this severity"),
                   start: Optional[datetime] = LogFrom, end: Optional[datetime] = LogTo,
                   format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                   _=Depends(viewer)):
        """Meter event log rows of all meters, newest first (meter time)."""
        where, vals = [], []
        if serial:
            where.append("m.serial = %s"); vals.append(serial)
        if model:
            where.append("m.model = %s"); vals.append(model)
        if group:
            where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                    WHERE gm.meter_id = l.meter_id AND g.name = %s)"""); vals.append(group)
        log_filter(where, vals, log, category, code, severity, start, end)
        return page(LOG_SELECT, where, vals, LOG_KEYS, True, format, limit, cursor, "meter-log")

    @app.get("/stats/logs")
    def stats_logs(start: Optional[datetime] = Query(None, alias="from", description="default: 7 days ago"),
                   end: Optional[datetime] = Query(None, alias="to", description="default: now"),
                   group: Optional[str] = None, _=Depends(viewer)):
        """Meter event log rows from..to (meter time, at most 400 days) per category and per
        code (top 30), and the conditions open now (all time) per code."""
        def build():
            s, e = stats_range(start, end, timedelta(days=7), timedelta(days=400))
            gw, gv = "", []
            if group:
                gw = """ AND EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                     WHERE gm.meter_id = l.meter_id AND g.name = %s)"""
                gv = [group]
            with pool.connection() as conn:
                cats = dicts(conn, f"""SELECT coalesce(c.category, 'unknown') AS category, count(*) AS events,
                                              count(DISTINCT l.meter_id) AS meters
                                       FROM meter_log l LEFT JOIN event_codes c USING (code)
                                       WHERE l.ts >= %s AND l.ts < %s{gw}
                                       GROUP BY 1 ORDER BY count(*) DESC""", (s, e, *gv))
                codes = dicts(conn, f"""SELECT l.code, coalesce(c.name, 'code ' || l.code) AS name, c.category,
                                               c.action, c.alarm AS severity, count(*) AS events,
                                               count(DISTINCT l.meter_id) AS meters, max(l.ts) AS last_at
                                        FROM meter_log l LEFT JOIN event_codes c USING (code)
                                        WHERE l.ts >= %s AND l.ts < %s{gw}
                                        GROUP BY l.code, c.name, c.category, c.action, c.alarm
                                        ORDER BY count(*) DESC, l.code LIMIT 30""", (s, e, *gv))
                opened = dicts(conn, "SELECT y.code, y.name, y.category, y.severity, count(*) AS meters FROM ("
                               + OPEN_SQL.format(where="true" + gw)
                               + ") y GROUP BY y.code, y.name, y.category, y.severity ORDER BY count(*) DESC, y.code",
                               gv)
            return {"from": cell(s.astimezone(zone)), "to": cell(e.astimezone(zone)), "by_category": cats,
                    "by_code": codes, "open": opened}
        return cached(("logs", start, end, group), build)

    @app.get("/event-codes")
    def event_codes(_=Depends(viewer)):
        """Event code names (IS 15959): category, occurred / restored and its pair, alarm severity."""
        with pool.connection() as conn:
            return {"items": dicts(conn, "SELECT code, category, name, action, pair, alarm FROM event_codes ORDER BY code")}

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
               group: Optional[str] = Query(None, description="events of the group's meters (members now)"),
               status: Optional[str] = Query(None, pattern="^(open|acked)$",
                                             description="open: errors / warnings not acknowledged yet; "
                                                         "acked: acknowledged ones; default all events"),
               start: Optional[datetime] = Query(None, alias="from"), end: Optional[datetime] = Query(None, alias="to"),
               format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        """HES events, newest first. Error and warning events are open until acknowledged
        (POST /events/ack); open = true marks them. Info events are never open."""
        where, vals = [], []
        if serial:
            where.append("m.serial = %s"); vals.append(serial)
        if kind:
            where.append("e.kind = %s"); vals.append(kind)
        if severity:
            where.append("e.severity = %s"); vals.append(severity)
        if group:
            where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                    WHERE gm.meter_id = e.meter_id AND g.name = %s)"""); vals.append(group)
        if status == "open":
            where.append(OPEN_EVENT)
        elif status == "acked":
            where.append("e.acked_at IS NOT NULL")
        time_range("e.ts", start, end, where, vals)
        return page(f"""SELECT e.event_id, e.ts, m.serial, e.severity, e.kind, e.message, e.job_id, e.data,
                               {OPEN_EVENT} AS open, e.acked_at, e.acked_by, e.ack_note,
                               e.ts AS _k0, e.event_id AS _k1
                        FROM meter_events e JOIN meters m USING (meter_id)""", where, vals,
                    [("e.ts", "timestamptz"), ("e.event_id", "bigint")], True, format, limit, cursor, "events")

    class AckRequest(BaseModel):
        event_ids: Optional[list[int]] = Field(None, description=f"1..{hes_cli.ACK_IDS_MAX} event ids")
        serial: Optional[str] = Field(None, description="or a filter: events of this meter")
        kind: Optional[str] = None
        severity: Optional[str] = Field(None, pattern="^(warning|error)$")
        group: Optional[str] = Field(None, description="events of the group's meters (members now)")
        start: Optional[datetime] = Field(None, alias="from", description="events at or after this time")
        end: Optional[datetime] = Field(None, alias="to", description="events before this time")
        note: Optional[str] = Field(None, max_length=hes_cli.ACK_NOTE_MAX, description="why, shown with the event")

    @app.post("/events/ack")
    def ack_events(body: AckRequest, p: Principal = Depends(require("operator", "ack"))):
        """Acknowledge open error / warning events: by event_ids, or every open event
        matching the filters (at least one; pass `to` = when the list was loaded, so newer
        events stay open). Events already acknowledged, info events and unknown ids are
        left as they are. One audit row; answers how many were acknowledged."""
        details = body.model_dump(by_alias=True, exclude_none=True, mode="json")
        if "event_ids" in details and len(details["event_ids"]) > 20:
            details["event_ids"] = len(details["event_ids"])
        target = body.serial or body.group
        filters = {"serial": body.serial, "kind": body.kind, "severity": body.severity, "group": body.group,
                   "start": local(body.start), "end": local(body.end)}
        try:
            with pool.connection() as conn, conn.transaction():
                rows = hes_cli.ack_events(conn, p.name, body.event_ids, body.note, **filters)
                hes_cli.audit(conn, p.name, "api", "ack", target, {**details, "acked": len(rows)})
        except hes_cli.NotFound as e:
            refuse(p, "ack", target, details, 404, str(e))
        except hes_cli.UsageError as e:
            refuse(p, "ack", target, details, 400, str(e))
        with stats_lock:
            stats_cache.clear()
        return {"acked": len(rows), "event_ids": [r[0] for r in rows] if body.event_ids is not None else None}

    JOBS_FROM = """FROM jobs j JOIN meters m USING (meter_id) LEFT JOIN schedules s ON s.schedule_id = j.schedule_id"""

    def job_filter(serial, status, kind, source, batch, schedule, group, start, end):
        where, vals = [], []
        for col, val in (("m.serial", serial), ("j.status", status), ("j.kind", kind), ("j.source", source),
                         ("j.batch_id", batch), ("s.name", schedule)):
            if val:
                where.append(f"{col} = %s"); vals.append(val)
        if group:
            where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                    WHERE gm.meter_id = j.meter_id AND g.name = %s)"""); vals.append(group)
        time_range("j.created_at", start, end, where, vals)
        return where, vals

    JobStatus = Query(None, pattern="^(queued|running|done|failed|cancelled)$")
    JobBatch = Query(None, description="jobs of one batch (a bulk read, a retry or a scheduler pass)")
    JobSchedule = Query(None, description="jobs a schedule created")
    JobGroup = Query(None, description="jobs of the group's meters (members now)")
    JobFrom = Query(None, alias="from", description="created at or after")
    JobTo = Query(None, alias="to", description="created before")

    @app.get("/jobs")
    def jobs(serial: Optional[str] = None, status: Optional[str] = JobStatus,
             kind: Optional[str] = None, source: Optional[str] = None, batch: Optional[UUID] = JobBatch,
             schedule: Optional[str] = JobSchedule, group: Optional[str] = JobGroup,
             start: Optional[datetime] = JobFrom, end: Optional[datetime] = JobTo,
             format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(viewer)):
        where, vals = job_filter(serial, status, kind, source, batch, schedule, group, start, end)
        return page(f"""SELECT j.job_id, m.serial, j.kind, j.status, j.priority, j.attempts, j.max_attempts,
                               j.created_at, j.due_at, j.started_at, j.finished_at, j.source, j.requested_by,
                               s.name AS schedule, j.batch_id, j.params, j.error, j.result, j.job_id AS _k0
                        {JOBS_FROM}""", where, vals,
                    [("j.job_id", "bigint")], True, format, limit, cursor, "jobs")

    @app.get("/jobs/counts")
    def job_counts(serial: Optional[str] = None, kind: Optional[str] = None, source: Optional[str] = None,
                   batch: Optional[UUID] = JobBatch, schedule: Optional[str] = JobSchedule,
                   group: Optional[str] = JobGroup, start: Optional[datetime] = JobFrom,
                   end: Optional[datetime] = JobTo, _=Depends(viewer)):
        """Jobs per status with the same filters as GET /jobs (status aside)."""
        where, vals = job_filter(serial, None, kind, source, batch, schedule, group, start, end)
        with pool.connection() as conn:
            rows = conn.execute(f"SELECT j.status, count(*) {JOBS_FROM}"
                                + (" WHERE " + " AND ".join(where) if where else "") + " GROUP BY j.status", vals).fetchall()
        out = {x: 0 for x in ("queued", "running", "done", "failed", "cancelled")}
        out.update(dict(rows))
        return out

    BATCH_COLS = """j.batch_id, min(j.created_at) AS created_at, max(j.finished_at) AS last_finished_at,
                    min(j.source) AS source, min(j.requested_by) AS requested_by,
                    array_agg(DISTINCT j.kind ORDER BY j.kind) AS kinds, count(*) AS jobs,
                    count(*) FILTER (WHERE j.status = 'queued') AS queued,
                    count(*) FILTER (WHERE j.status = 'running') AS running,
                    count(*) FILTER (WHERE j.status = 'done') AS done,
                    count(*) FILTER (WHERE j.status = 'failed') AS failed,
                    count(*) FILTER (WHERE j.status = 'cancelled') AS cancelled"""

    @app.get("/jobs/batches")
    def job_batches(source: str = Query("api", pattern="^(api|schedule|cli|unknown)$"),
                    requested_by: Optional[str] = None, limit: int = Query(20, ge=1, le=200), _=Depends(viewer)):
        """Recent batches (bulk reads and retries; source=schedule: scheduler passes) with counts per status."""
        where, vals = ["j.batch_id IS NOT NULL", "j.source = %s"], [source]
        if requested_by:
            where.append("j.requested_by = %s"); vals.append(requested_by)
        with pool.connection() as conn:
            items = dicts(conn, f"""SELECT {BATCH_COLS} FROM jobs j WHERE {' AND '.join(where)}
                                   GROUP BY j.batch_id ORDER BY min(j.created_at) DESC LIMIT %s""", vals + [limit])
        return {"items": items, "next": None}

    @app.get("/jobs/batches/{batch_id}")
    def job_batch(batch_id: UUID, _=Depends(viewer)):
        """Counts per status of one batch (jobs pruned since are not counted)."""
        with pool.connection() as conn:
            rows = dicts(conn, f"SELECT {BATCH_COLS} FROM jobs j WHERE j.batch_id = %s GROUP BY j.batch_id", (batch_id,))
        if not rows:
            raise HTTPException(404, f"no jobs in batch {batch_id}")
        return rows[0]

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
                              mm.tod_zones,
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
        kind: str = Field(description="instant, profile, clock, objects (the association object list) "
                                      "or events (the meter's event logs)")
        start: Optional[datetime] = Field(None, alias="from", description="profile only: range start")
        end: Optional[datetime] = Field(None, alias="to", description="profile only: range end")
        time: str = Field("meter", pattern="^(meter|network)$",
                          description="from / to in meter time (the meter's clock), or network time: "
                                      "turned into meter time with the last clock check")
        profiles: Optional[list[str]] = Field(None, max_length=20,
                                              description="profile / events only: read just these profiles "
                                                          "or event logs (OBIS), default all of the model's")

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
        if body.profiles:
            if any(not OBIS_RE.fullmatch(o) for o in body.profiles):
                refuse(p, "enqueue", serial, details, 400, "profiles must be OBIS codes like 1.0.98.1.0.255")
            params["profiles"] = list(dict.fromkeys(body.profiles))
        if (params.keys() - {"profiles"} and body.kind != "profile"
                or "profiles" in params and body.kind not in ("profile", "events")):
            refuse(p, "enqueue", serial, details, 400,
                   "from / to only apply to profile reads, profiles to profile and events reads")
        with pool.connection() as conn:
            row = conn.execute("SELECT meter_id FROM meters WHERE serial = %s", (serial,)).fetchone()
            if not row:
                refuse(p, "enqueue", serial, details, 404, f"no meter {serial}")
            if (body.start or body.end) and body.time == "network":
                # the meter selects rows by its own clock: meter time = network time + drift
                chk = conn.execute("""SELECT drift_s FROM clock_checks WHERE meter_id = %s AND drift_s IS NOT NULL
                                      ORDER BY ts DESC LIMIT 1""", (row[0],)).fetchone()
                if not chk:
                    refuse(p, "enqueue", serial, details, 409,
                           f"no clock check of meter {serial} yet: give from / to in meter time (or read its clock first)")
                shift = timedelta(seconds=chk[0])
                for k, v in (("from", body.start), ("to", body.end)):
                    if v:
                        params[k] = (local(v) + shift).astimezone(zone).isoformat()
                details["drift_s"] = chk[0]
            with conn.transaction():
                job_id = hes_cli.enqueue_job(conn, row[0], body.kind, params, "api", p.name)
                if job_id:
                    hes_cli.audit(conn, p.name, "api", "enqueue", serial, {**details, "job_id": job_id})
        if not job_id:
            refuse(p, "enqueue", serial, details, 409, f"a {body.kind} read of meter {serial} is already running")
        return {"job_id": job_id, "serial": serial, "kind": body.kind, "status": "queued"}

    BULK_MAX, GROUP_MAX, JOB_IDS_MAX = 500, 5000, 5000
    OBIS_RE = re.compile(r"\d{1,3}(\.\d{1,3}){5}")

    class BulkJobRequest(BaseModel):
        serials: Optional[list[str]] = Field(None, description=f"meters to read (1..{BULK_MAX})")
        group: Optional[str] = Field(None, description=f"or: every meter of this group (at most {GROUP_MAX})")
        kind: str = Field(description="instant, profile (after the last stored row), clock or objects")
        profiles: Optional[list[str]] = Field(None, max_length=20,
                                              description="profile / events only: just these profiles / logs")

    @app.post("/jobs/bulk", status_code=202)
    def queue_bulk(body: BulkJobRequest, p: Principal = Depends(require("operator", "enqueue"))):
        """Queue one read per meter (a list of serials, or a group), all in one new batch.
        Meters with that read already running are skipped."""
        details = {"kind": body.kind, **({"group": body.group} if body.group else {})}
        if (body.serials is None) == (body.group is None):
            refuse(p, "enqueue", body.group, details, 400, "give either serials or group")
        if body.kind not in READ_KINDS:
            refuse(p, "enqueue", body.group, details, 400, f"kind must be one of {', '.join(READ_KINDS)}")
        params = {}
        if body.profiles:
            details["profiles"] = body.profiles
            if body.kind not in ("profile", "events") or any(not OBIS_RE.fullmatch(o) for o in body.profiles):
                refuse(p, "enqueue", body.group, details, 400, "profiles: OBIS codes, for profile and events reads only")
            params["profiles"] = list(dict.fromkeys(body.profiles))
        queued, running, unknown = [], [], []
        batch = uuid4()
        with pool.connection() as conn:
            if body.group is not None:
                g = conn.execute("SELECT group_id FROM meter_groups WHERE name = %s", (body.group,)).fetchone()
                if not g:
                    refuse(p, "enqueue", body.group, details, 404, f"no group {body.group}")
                pairs = conn.execute("""SELECT m.serial, m.meter_id FROM meters m JOIN meter_group_members gm USING (meter_id)
                                        WHERE gm.group_id = %s ORDER BY m.serial""", (g[0],)).fetchall()
                if not pairs:
                    refuse(p, "enqueue", body.group, details, 400, f"group {body.group} has no meters")
                if len(pairs) > GROUP_MAX:
                    refuse(p, "enqueue", body.group, details, 400, f"group has {len(pairs)} meters: at most {GROUP_MAX}")
                serials, ids = [x[0] for x in pairs], dict(pairs)
            else:
                serials = list(dict.fromkeys(x for x in body.serials if x))  # unique, in order
                if not 1 <= len(serials) <= BULK_MAX:
                    refuse(p, "enqueue", None, {**details, "meters": len(serials)}, 400, f"give 1..{BULK_MAX} serials")
                ids = dict(conn.execute("SELECT serial, meter_id FROM meters WHERE serial = ANY(%s)", (serials,)).fetchall())
            with conn.transaction():
                for sn in serials:
                    if sn not in ids:
                        unknown.append(sn)
                        continue
                    job_id = hes_cli.enqueue_job(conn, ids[sn], body.kind, params, "api", p.name, batch,
                                                 priority=hes_cli.PRIORITY_BULK)
                    if job_id:
                        queued.append({"serial": sn, "job_id": job_id})
                        hes_cli.audit(conn, p.name, "api", "enqueue", sn,
                                      {"kind": body.kind, "job_id": job_id, "bulk": True, "batch_id": str(batch),
                                       **({"group": body.group} if body.group else {})})
                    else:
                        running.append(sn)
        return {"kind": body.kind, "batch_id": str(batch) if queued else None, "group": body.group,
                "queued": queued, "running": running, "unknown": unknown}

    class JobsRequest(BaseModel):
        job_ids: Optional[list[int]] = Field(None, description=f"1..{JOB_IDS_MAX} job ids")
        batch_id: Optional[UUID] = Field(None, description="cancel only: every job of this batch")

    def check_job_ids(p, action, body, allow_batch):
        details = body.model_dump(mode="json", exclude_none=True)
        if "job_ids" in details and len(details["job_ids"]) > 20:
            details["job_ids"] = len(details["job_ids"])
        if allow_batch and (body.job_ids is None) == (body.batch_id is None):
            refuse(p, action, None, details, 400, "give either job_ids or batch_id")
        if not allow_batch and (body.job_ids is None or body.batch_id is not None):
            refuse(p, action, None, details, 400, "give job_ids")
        if body.job_ids is not None and not 1 <= len(set(body.job_ids)) <= JOB_IDS_MAX:
            refuse(p, action, None, details, 400, f"give 1..{JOB_IDS_MAX} job ids")

    @app.post("/jobs/cancel")
    def cancel_jobs(body: JobsRequest, p: Principal = Depends(require("operator", "cancel"))):
        """Cancel queued jobs (by id, or every queued job of a batch). Running and finished
        jobs are left as they are and listed in not_queued."""
        check_job_ids(p, "cancel", body, True)
        why = f"cancelled by {p.name}"
        if body.batch_id:
            cond, val = "j.batch_id = %s", body.batch_id
        else:
            cond, val = "j.job_id = ANY(%s)", sorted(set(body.job_ids))
        with pool.connection() as conn, conn.transaction():
            rows = conn.execute(f"""UPDATE jobs j SET status = 'cancelled', finished_at = now(), locked_by = NULL,
                                                      error = %s
                                    FROM meters m WHERE m.meter_id = j.meter_id AND {cond} AND j.status = 'queued'
                                    RETURNING j.job_id, m.serial, j.kind""", (why, val)).fetchall()
            done = {r[0] for r in rows}
            others = conn.execute(f"SELECT j.job_id, j.status FROM jobs j WHERE {cond} AND NOT (j.job_id = ANY(%s::bigint[]))",
                                  (val, list(done))).fetchall()
            for job_id, serial, kind in rows:
                hes_cli.audit(conn, p.name, "api", "cancel", serial,
                              {"job_id": job_id, "kind": kind, **({"batch_id": str(body.batch_id)} if body.batch_id else {})})
        found = done | {r[0] for r in others}
        return {"cancelled": sorted(done),
                "not_queued": [{"job_id": r[0], "status": r[1]} for r in sorted(others)],
                "unknown": sorted(set(body.job_ids) - found) if body.job_ids else []}

    @app.post("/jobs/retry", status_code=202)
    def retry_jobs(body: JobsRequest, p: Principal = Depends(require("operator", "retry"))):
        """Queue failed or cancelled jobs again (same meter, kind and parameters), in one new batch.
        Others are listed in not_retryable; a read already running is listed in running."""
        check_job_ids(p, "retry", body, False)
        batch = uuid4()
        queued, running = [], []
        with pool.connection() as conn:
            rows = conn.execute("""SELECT j.job_id, j.meter_id, m.serial, j.kind, j.params, j.status
                                   FROM jobs j JOIN meters m USING (meter_id) WHERE j.job_id = ANY(%s)
                                   ORDER BY j.job_id""", (sorted(set(body.job_ids)),)).fetchall()
            bad = [{"job_id": r[0], "status": r[5]} for r in rows if r[5] not in ("failed", "cancelled")]
            with conn.transaction():
                for job_id, mid, serial, kind, params, status in rows:
                    if status not in ("failed", "cancelled"):
                        continue
                    new_id = hes_cli.enqueue_job(conn, mid, kind, params or {}, "api", p.name, batch,
                                                  priority=hes_cli.PRIORITY_BULK)
                    if new_id:
                        queued.append({"job_id": job_id, "new_job_id": new_id, "serial": serial})
                        hes_cli.audit(conn, p.name, "api", "retry", serial,
                                      {"job_id": job_id, "new_job_id": new_id, "kind": kind, "batch_id": str(batch)})
                    else:
                        running.append({"job_id": job_id, "serial": serial})
        return {"batch_id": str(batch) if queued else None, "queued": queued, "running": running,
                "not_retryable": bad, "unknown": sorted(set(body.job_ids) - {r[0] for r in rows})}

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

    @app.get("/traces")
    def traces(serial: Optional[str] = None,
               start: Optional[datetime] = Query(None, alias="from"), end: Optional[datetime] = Query(None, alias="to"),
               limit: int = Query(100, ge=1, le=1000), _=Depends(require("operator"))):
        """Traced sessions of all meters (or one), newest first."""
        where, vals = [], []
        if serial:
            where.append("m.serial = %s"); vals.append(serial)
        time_range("t.ts", start, end, where, vals)
        cond = ("WHERE " + " AND ".join(where)) if where else ""
        with pool.connection() as conn:
            items = dicts(conn, f"""
                SELECT t.visit_id, m.serial, min(t.ts) AS start, max(t.ts) AS "end",
                       round(extract(epoch FROM max(t.ts) - min(t.ts))::numeric, 3) AS seconds, count(*) AS frames,
                       count(*) FILTER (WHERE t.dir = 'tx') AS tx, count(*) FILTER (WHERE t.dir = 'rx') AS rx,
                       count(DISTINCT t.job_id) AS jobs
                FROM meter_traces t JOIN meters m USING (meter_id) {cond}
                GROUP BY t.visit_id, m.serial ORDER BY min(t.ts) DESC LIMIT %s""", vals + [limit])
        return {"items": items, "next": None}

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

    # ------------------------------------------------------------ configuration changes
    def masked(body, **extra):
        """Request body (fields the client sent) for the audit log, secrets as ***."""
        d = body.model_dump(exclude_unset=True, mode="json") if body is not None else {}
        d.update(extra)
        return {k: ("***" if k in SECRET_FIELDS and v is not None else v) for k, v in d.items()}

    def change(p, action, target, details, fn):
        """Run fn(conn) in one transaction with its audit row; a refusal is audited too.
        UsageError -> 400, NotFound -> 404, Conflict / unique key -> 409, other constraint -> 400."""
        try:
            with pool.connection() as conn, conn.transaction():
                result = fn(conn)
                hes_cli.audit(conn, p.name, "api", action, target, details or None)
            return result
        except hes_cli.UsageError as e:
            status = 404 if isinstance(e, hes_cli.NotFound) else 409 if isinstance(e, hes_cli.Conflict) else 400
            refuse(p, action, target, details, status, str(e))
        except pg_errors.IntegrityError as e:
            m = re.search(r"\)=\((.*)\)", e.diag.message_detail or "")
            if e.diag.constraint_name in CONSTRAINT_MESSAGES and m:
                msg = CONSTRAINT_MESSAGES[e.diag.constraint_name].format(m.group(1))
            else:
                msg = e.diag.message_primary or str(e).strip()
                if e.diag.message_detail:
                    msg += f" ({e.diag.message_detail})"
            refuse(p, action, target, details, 409 if isinstance(e, pg_errors.UniqueViolation) else 400, msg)

    def write_devices_file():
        """After a board change: the broker's devices.json, when --devices-file is set."""
        if not devices_file:
            return None
        try:
            with export_lock, pool.connection() as conn:
                n = hes_cli.export_devices(conn, devices_file)
            return f"written ({n} enabled boards)"
        except OSError as e:
            log.error("devices file %s not written: %s", devices_file, e)
            return f"not written: {e}"

    def one(select, vals, what):
        with pool.connection() as conn:
            cur = conn.execute(select, vals)
            names = [d.name for d in cur.description]
            row = cur.fetchone()
        if not row:
            raise HTTPException(404, f"no {what}")
        return {n: cell(v) for n, v in zip(names, row) if not n.startswith("_k")}

    # meters (operator) ------------------------------------------------
    class MeterFields(BaseModel):
        model: Optional[str] = None
        device_id: Optional[str] = Field(None, description="board; PATCH null takes the meter off its board")
        client_sap: Optional[int] = Field(None, ge=0, le=32767, description="DLMS client SAP (32)")
        server_addr: Optional[int] = Field(None, ge=0, description="DLMS server address (1)")
        auth: Optional[str] = Field(None, description="none or low")
        password: Optional[str] = Field(None, description="LLS password (never returned)")
        location: Optional[str] = None

    class MeterCreate(MeterFields):
        serial: str
        model: str

    class MeterUpdate(MeterFields):
        enabled: Optional[bool] = None

    def meter_fields(body):
        return {k: getattr(body, k) for k in hes_cli.METER_FIELDS}

    @app.post("/meters", status_code=201)
    def add_meter(body: MeterCreate, p: Principal = Depends(require("operator", "add-meter"))):
        change(p, "add-meter", body.serial, masked(body),
               lambda c: hes_cli.add_meter(c, body.serial, meter_fields(body), body.device_id,
                                            "api", p.name))
        return meter(body.serial)

    @app.patch("/meters/{serial}")
    def update_meter(serial: str, body: MeterUpdate, p: Principal = Depends(require("operator", "set-meter"))):
        dev = body.device_id if "device_id" in body.model_fields_set else hes_cli.KEEP
        change(p, "set-meter", serial, masked(body),
               lambda c: hes_cli.update_meter(c, serial, meter_fields(body), dev, body.enabled))
        return meter(serial)

    @app.post("/meters/{serial}/forget-layout")
    def forget_layout(serial: str, p: Principal = Depends(require("operator", "forget-layout"))):
        """Drop the meter's cached profile columns and scalers: the next read gets them again."""
        n, n2 = change(p, "forget-layout", serial, {}, lambda c: hes_cli.forget_layout(c, serial))
        return {"serial": serial, "profile_column_lists": n, "scalers": n2}

    # groups (operator) ------------------------------------------------
    class GroupCreate(BaseModel):
        name: str
        description: Optional[str] = None

    class Serials(BaseModel):
        serials: list[str] = Field(description="meter serials")

    GROUP_ONE = """SELECT g.name, g.description,
                          (SELECT count(*) FROM meter_group_members gm WHERE gm.group_id = g.group_id) AS meters,
                          (SELECT count(*) FROM schedules s WHERE s.group_id = g.group_id) AS schedules,
                          g.created_at FROM meter_groups g WHERE g.name = %s"""

    @app.post("/groups", status_code=201)
    def add_group(body: GroupCreate, p: Principal = Depends(require("operator", "add-group"))):
        change(p, "add-group", body.name, masked(body), lambda c: hes_cli.add_group(c, body.name, body.description))
        return one(GROUP_ONE, (body.name,), f"group {body.name}")

    def members(name, body, p, add):
        action = "group-add" if add else "group-remove"
        n, total = change(p, action, name, masked(body),
                          lambda c: hes_cli.group_members(c, name, body.serials, add))
        return {"group": name, "added" if add else "removed": n, "meters": total}

    @app.post("/groups/{name}/meters")
    def group_add(name: str, body: Serials, p: Principal = Depends(require("operator", "group-add"))):
        """Add meters to the group (meters already in it are skipped)."""
        return members(name, body, p, True)

    @app.delete("/groups/{name}/meters")
    def group_remove(name: str, body: Serials, p: Principal = Depends(require("operator", "group-remove"))):
        """Remove meters from the group (body: {"serials": [...]})."""
        return members(name, body, p, False)

    @app.delete("/groups/{name}")
    def delete_group(name: str, p: Principal = Depends(require("operator", "delete-group"))):
        """Only when no schedule targets it (else 409). The meters stay; only the membership goes."""
        n = change(p, "delete-group", name, {}, lambda c: hes_cli.delete_group(c, name))
        return {"name": name, "deleted": True, "members": n}

    # schedules (operator) ---------------------------------------------
    class ScheduleFields(BaseModel):
        kind: Optional[str] = Field(None, description="instant, profile, clock or events")
        every: Optional[str] = Field(None, description="30s, 15m, 4h, 1d")
        at: Optional[str] = Field(None, description="HH:MM (meter time zone): fixed slots at, at+every, ...; "
                                                    "PATCH null: back to 'every after the last job'")
        spread: Optional[str] = Field(None, description="fixed slots only: meters spread over this (e.g. 3h)")
        group: Optional[str] = Field(None, description="target: a group")
        meter: Optional[str] = Field(None, description="target: one meter (serial)")
        all: Optional[bool] = Field(None, description="PATCH: target all meters again")
        priority: Optional[int] = None
        enabled: Optional[bool] = None

    class ScheduleCreate(ScheduleFields):
        name: str
        kind: str
        every: str

    SCHEDULE_ONE = """SELECT s.name, s.kind, s.every, s.at, s.spread, g.name AS "group", m.serial AS meter,
                             s.priority, s.enabled, s.last_run_at, s.last_jobs
                      FROM schedules s LEFT JOIN meter_groups g USING (group_id)
                      LEFT JOIN meters m ON m.meter_id = s.meter_id WHERE s.name = %s"""

    def schedule_changes(body):
        ch = {k: getattr(body, k) for k in hes_cli.SCHEDULE_OPTS if k != "no_at"}
        ch["no_at"] = "at" in body.model_fields_set and body.at is None
        return ch

    @app.post("/schedules", status_code=201)
    def add_schedule(body: ScheduleCreate, p: Principal = Depends(require("operator", "add-schedule"))):
        change(p, "add-schedule", body.name, masked(body),
               lambda c: hes_cli.add_schedule(c, body.name, schedule_changes(body)))
        return one(SCHEDULE_ONE, (body.name,), f"schedule {body.name}")

    @app.patch("/schedules/{name}")
    def update_schedule(name: str, body: ScheduleFields,
                        p: Principal = Depends(require("operator", "set-schedule"))):
        change(p, "set-schedule", name, masked(body),
               lambda c: hes_cli.update_schedule(c, name, schedule_changes(body)))
        return one(SCHEDULE_ONE, (name,), f"schedule {name}")

    @app.delete("/schedules/{name}")
    def delete_schedule(name: str, p: Principal = Depends(require("operator", "delete-schedule"))):
        """Its past jobs keep their history."""
        change(p, "delete-schedule", name, {}, lambda c: hes_cli.delete_schedule(c, name))
        return {"name": name, "deleted": True}

    # models (admin) ---------------------------------------------------
    class ModelCreate(BaseModel):
        name: str
        objects: list[dict] = Field(description='obis_list.json entries: {"obis", "class", "name", "enabled"}')
        manufacturer: Optional[str] = None
        description: Optional[str] = None
        replace: bool = Field(False, description="load the OBIS list of an existing model again")

    class ModelUpdate(BaseModel):
        instant_profile: Optional[str] = Field(None, description="instant reads through this profile; null: "
                                                                 "register by register")
        scaler_profile: Optional[str] = Field(None, description="scalers of the instant profile's columns; null: none")
        manufacturer: Optional[str] = None
        description: Optional[str] = None
        tod_zones: Optional[Literal["selector", "position"]] = Field(
            None, description="a day profile switch's zone: its script selector (IS 15959) or its position (AVON)")

    class ObjectUpdate(BaseModel):
        enabled: Optional[bool] = None
        name: Optional[str] = None

    class LearnRequest(BaseModel):
        from_meter: str = Field(description="serial of a meter whose object list was read (objects job)")
        manufacturer: Optional[str] = None
        description: Optional[str] = None
        prune: bool = Field(False, description="remove model objects the meter does not have")

    MODEL_ONE = """SELECT mm.model, mm.manufacturer, mm.description, mm.instant_profile, mm.scaler_profile,
                          mm.tod_zones,
                          (SELECT count(*) FROM model_objects o WHERE o.model = mm.model) AS objects,
                          (SELECT count(*) FROM model_objects o WHERE o.model = mm.model AND o.enabled)
                            AS enabled_objects,
                          (SELECT count(*) FROM meters m WHERE m.model = mm.model) AS meters, mm.created_at
                   FROM meter_models mm WHERE mm.model = %s"""

    @app.post("/models", status_code=201)
    def add_model(body: ModelCreate, p: Principal = Depends(require("admin", "add-model"))):
        details = masked(body)
        details["objects"] = len(body.objects)      # the count, not the whole list
        change(p, "add-model", body.name, details,
               lambda c: hes_cli.save_model(c, body.name, body.objects, body.manufacturer, body.description,
                                            body.replace))
        return one(MODEL_ONE, (body.name,), f"model {body.name}")

    @app.patch("/models/{name}")
    def update_model(name: str, body: ModelUpdate, p: Principal = Depends(require("admin", "set-model"))):
        fs = body.model_fields_set
        change(p, "set-model", name, masked(body),
               lambda c: hes_cli.update_model(
                   c, name, body.instant_profile if "instant_profile" in fs else hes_cli.KEEP,
                   body.scaler_profile if "scaler_profile" in fs else hes_cli.KEEP,
                   body.manufacturer, body.description, body.tod_zones))
        return one(MODEL_ONE, (name,), f"model {name}")

    @app.patch("/models/{name}/objects/{obis}")
    def update_object(name: str, obis: str, body: ObjectUpdate,
                      p: Principal = Depends(require("admin", "set-object"))):
        change(p, "set-object", name, masked(body, obis=obis),
               lambda c: hes_cli.update_object(c, name, obis, body.enabled, body.name))
        return one("SELECT obis, class_id, name, read_group, enabled, sort FROM model_objects "
                   "WHERE model = %s AND obis = %s", (name, obis), f"object {obis} in model {name}")

    @app.post("/models/{name}/learn")
    def learn_model(name: str, body: LearnRequest, p: Principal = Depends(require("admin", "learn-model"))):
        """Model from the meter's object list: readable classes only; electricity registers,
        clock, serial and block load profile enabled. An existing model is merged: its names
        and on/off choices are kept, new objects added."""
        r = change(p, "learn-model", name, masked(body),
                   lambda c: hes_cli.learn_model(c, name, body.from_meter, body.manufacturer, body.description,
                                                 body.prune))
        return {k: cell(v) for k, v in r.items()}

    class NameFields(BaseModel):
        name: str = Field(description="display name, 1-100 characters")
        model: Optional[str] = Field(None, description="only for this model (default: every model)")

    def name_out(obis, model):
        with pool.connection() as conn:
            row = conn.execute("""SELECT obis, model, name, std_name, updated_at FROM obis_names
                                  WHERE obis = %s AND model = %s""", (obis, model or "")).fetchone()
            resolved = conn.execute("SELECT obis_name(%s, %s)", (obis, model or "")).fetchone()[0]
        out = {"obis": obis, "model": model, "resolved": resolved}
        if row:
            out.update(name=row[2], std_name=row[3], updated_at=cell(row[4]))
        return out

    @app.put("/names/{obis}")
    def set_name(obis: str, body: NameFields, p: Principal = Depends(require("admin", "set-name"))):
        """Name a code for every model, or (model) for one model only."""
        change(p, "set-name", obis, masked(body),
               lambda c: hes_cli.set_name(c, obis, body.name, body.model or ""))
        return name_out(obis, body.model)

    @app.delete("/names/{obis}")
    def unset_name(obis: str, model: Optional[str] = None,
                   p: Principal = Depends(require("admin", "unset-name"))):
        """A general name goes back to its IS 15959 name; a model's own name or a custom
        name is removed. Answers {obis, model, result: reset|removed, resolved}."""
        r = change(p, "unset-name", obis, {"model": model} if model else {},
                   lambda c: hes_cli.unset_name(c, obis, model or ""))
        return dict(name_out(obis, model), result=r)

    # boards (admin) ---------------------------------------------------
    class DeviceFields(BaseModel):
        secret: Optional[str] = Field(None, description="HMAC login secret, at least 8 characters (never returned)")
        local_port: Optional[int] = Field(None, description="optional legacy port 1024-65535; PATCH null removes it")
        notes: Optional[str] = None

    class DeviceCreate(DeviceFields):
        device_id: str
        secret: Optional[str] = Field(None, description="omit to have one generated: returned once")

    class DeviceUpdate(DeviceFields):
        enabled: Optional[bool] = None

    DEVICE_SELECT = """SELECT d.device_id, d.enabled, d.local_port, m.serial AS meter, d.notes,
                              d.imei, d.ip_addr, d.iccid, d.modem_seen_at,
                              d.created_at, d.updated_at, d.device_id AS _k0
                       FROM devices d LEFT JOIN meters m USING (device_id)"""

    @app.get("/devices")
    def devices(format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor,
                _=Depends(admin)):
        """Boards (secrets are never returned)."""
        return page(DEVICE_SELECT, [], [], [("d.device_id", "text")], False, format, limit, cursor, "devices")

    @app.post("/devices", status_code=201)
    def add_device(body: DeviceCreate, p: Principal = Depends(require("admin", "add-device"))):
        secret = change(p, "add-device", body.device_id, masked(body),
                        lambda c: hes_cli.add_device(c, body.device_id, body.secret, body.local_port, body.notes))
        out = one(DEVICE_SELECT + " WHERE d.device_id = %s", (body.device_id,), f"device {body.device_id}")
        if secret:
            out["secret"] = secret      # generated here: shown this once
        out["devices_file"] = write_devices_file()
        return out

    @app.patch("/devices/{device_id}")
    def update_device(device_id: str, body: DeviceUpdate, p: Principal = Depends(require("admin", "set-device"))):
        port = body.local_port if "local_port" in body.model_fields_set else hes_cli.KEEP
        change(p, "set-device", device_id, masked(body),
               lambda c: hes_cli.update_device(c, device_id, body.secret, port, body.enabled, body.notes))
        out = one(DEVICE_SELECT + " WHERE d.device_id = %s", (device_id,), f"device {device_id}")
        out["devices_file"] = write_devices_file()
        return out

    class DeviceRename(BaseModel):
        new_id: str = Field(..., description="the board's new ID, normally its IMEI")

    @app.post("/devices/{device_id}/rename")
    def rename_device(device_id: str, body: DeviceRename, p: Principal = Depends(require("admin", "rename-device"))):
        """The board gets a new ID (its IMEI, which the firmware logs in with); its meter moves with it."""
        change(p, "rename-device", device_id, {"new_id": body.new_id},
               lambda c: hes_cli.rename_device(c, device_id, body.new_id))
        out = one(DEVICE_SELECT + " WHERE d.device_id = %s", (body.new_id,), f"device {body.new_id}")
        out["devices_file"] = write_devices_file()
        return out

    # users (admin) --------------------------------------------------
    USER_SELECT = f"""SELECT u.username, u.display_name, u.role, u.disabled_at IS NULL AS enabled, u.disabled_at,
                              CASE WHEN u.locked_until > now() THEN u.locked_until END AS locked_until,
                              u.failed_logins, u.must_change_password, u.created_by, u.created_at, u.updated_at,
                              u.password_changed_at, u.last_login_at,
                              (SELECT count(*) FROM user_sessions s WHERE s.user_id = u.user_id
                                 AND s.revoked_at IS NULL AND s.expires_at > now()
                                 AND s.last_seen_at > now() - interval '{hes_cli.SESSION_IDLE_HOURS} hours') AS sessions,
                              u.username AS _k0
                       FROM users u"""

    class UserFields(BaseModel):
        role: Optional[Literal["viewer", "operator", "admin"]] = None
        display_name: Optional[str] = Field(None, description="the person's name; PATCH null or empty clears it")

    class UserCreate(UserFields):
        username: str = Field(..., description="1-64 of a-z 0-9 _ . - (stored in lower case)")
        role: Literal["viewer", "operator", "admin"]
        password: str = Field(..., max_length=1024,
                              description="first password, at least 10 characters: the user must change it at sign-in")

    class UserUpdate(UserFields):
        enabled: Optional[bool] = Field(None, description="false: cannot sign in, sessions end")
        unlock: Optional[bool] = Field(None, description="true: clear a lock after too many wrong passwords")
        password: Optional[str] = Field(None, max_length=1024,
                                        description="reset: the user must change it at the next sign-in; sessions end")

    def user_out(username):
        return one(USER_SELECT + " WHERE u.username = %s", (username,), f"user {username}")

    @app.get("/users")
    def users(format: str = Fmt, limit: Optional[int] = Limit, cursor: Optional[str] = Cursor, _=Depends(admin)):
        """People who sign in with a password (passwords are never returned), by user name."""
        return page(USER_SELECT, [], [], [("u.username", "text")], False, format, limit, cursor, "users")

    @app.post("/users", status_code=201)
    def add_user(body: UserCreate, p: Principal = Depends(require("admin", "add-user"))):
        name = body.username.strip().lower()
        change(p, "add-user", name, masked(body),
               lambda c: hes_cli.add_user(c, body.username, body.role, body.password, body.display_name, p.name,
                                          must_change=True))
        return user_out(name)

    @app.patch("/users/{username}")
    def update_user(username: str, body: UserUpdate, p: Principal = Depends(require("admin", "set-user"))):
        """Change a user's role or name, disable / enable, unlock, or reset the password.
        The last enabled admin keeps the role; an admin cannot disable their own account."""
        name = username.strip().lower()
        f = body.model_fields_set
        n = change(p, "set-user", name, masked(body),
                   lambda c: hes_cli.update_user(
                       c, name, role=body.role,
                       display_name=(body.display_name or "") if "display_name" in f else hes_cli.KEEP,
                       enabled=body.enabled, password=body.password,
                       must_change=True if body.password is not None else None,
                       unlock=bool(body.unlock), actor_user_id=p.user_id))
        return dict(user_out(name), sessions_ended=n)

    @app.post("/users/{username}/logout")
    def sign_out_user(username: str, p: Principal = Depends(require("admin", "revoke-sessions"))):
        """Sign the user out everywhere."""
        name = username.strip().lower()
        n = change(p, "revoke-sessions", name, {},
                   lambda c: hes_cli.revoke_sessions(c, hes_cli.user_row(c, name)[0]))
        return {"username": name, "sessions_ended": n}

    @app.get("/users/{username}/sessions")
    def user_sessions(username: str, limit: int = Query(50, ge=1, le=1000), _=Depends(admin)):
        """The user's sign-ins, newest first: when, from where, and whether still open."""
        with pool.connection() as conn:
            try:
                uid = hes_cli.user_row(conn, username)[0]
            except hes_cli.UsageError as e:
                raise HTTPException(404 if isinstance(e, hes_cli.NotFound) else 400, str(e)) from None
            cur = conn.execute(
                f"""SELECT created_at, last_seen_at, expires_at, revoked_at, ip, user_agent,
                           CASE WHEN revoked_at IS NOT NULL THEN 'ended'
                                WHEN expires_at <= now() OR last_seen_at <= now() - interval
                                     '{hes_cli.SESSION_IDLE_HOURS} hours' THEN 'expired' ELSE 'open' END AS state
                    FROM user_sessions WHERE user_id = %s ORDER BY created_at DESC LIMIT %s""", (uid, limit))
            names = [d.name for d in cur.description]
            return {"items": [{n: cell(v) for n, v in zip(names, r)} for r in cur.fetchall()]}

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
    p.add_argument("--devices-file", default=os.environ.get("HES_DEVICES_FILE"),
                   help="broker devices.json rewritten after each board change (default $HES_DEVICES_FILE; "
                        "unset: not written, run hes_cli.py export-devices)")
    p.add_argument("--statement-timeout", type=float, default=30,
                   help="seconds a query may run before it is stopped (30, 0 = no limit)")
    p.add_argument("--export-timeout", type=float, default=300,
                   help="seconds a CSV export's query may run (300, 0 = no limit)")
    p.add_argument("--max-exports", type=int, default=2, help="CSV exports at once; more get 429 (2)")
    p.add_argument("--log-level", default="info")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if not a.db:
        print("error: no database: pass --db URL or set HES_DB", file=sys.stderr)
        return 2
    import uvicorn
    logging.basicConfig(level=a.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(a.db, a.tz, a.pool, a.devices_file, statement_timeout_s=a.statement_timeout,
                           export_timeout_s=a.export_timeout, max_exports=a.max_exports), host=a.host, port=a.port, log_level=a.log_level,
                proxy_headers=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
