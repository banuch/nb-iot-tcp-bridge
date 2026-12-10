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
  set-device ID [--secret S] [--local-port N|--no-local-port] [--enable|--disable] [--notes T]
  rename-device ID NEW_ID                    give a board a new ID (its IMEI: the firmware
                                             logs in with it); its meter moves with it
  add-model NAME --list obis_list.json [--manufacturer M] [--description D] [--replace]
                                             model + its OBIS objects (obis_list.json format)
  add-meter SERIAL --model NAME [--device ID] [--client 32] [--server 1]
            [--auth low] [--password Hello] [--location T]
  set-meter SERIAL [--device ID|--no-device] [--password P] [--enable|--disable] ...
  list devices|models|meters|objects|jobs|groups|schedules|tokens|users [--model NAME] [--meter SERIAL] [--status S]
  enqueue SERIAL instant|profile|clock|objects|events|nameplate|tariff [--from T --to T] [--profile OBIS]
                                             read a meter now (the HES service runs it);
                                             objects: its association object list;
                                             events: its event logs (--profile: one log)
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
  nameplate SERIAL                           name plate and configuration (nameplate jobs)
  tariff SERIAL [--date YYYY-MM-DD]          time-of-day zones of a day (default today, meter
                                             time zone), the calendar and the billing date
  readings SERIAL                            latest value per object (Wh -> kWh, W -> kW),
                                             last clock drift, profile row counts
  names [--model M] [--search T] [--unnamed SERIAL]
                                             display names of OBIS codes: IS 15959 names,
                                             per-model overrides, model object names;
                                             --unnamed: the meter's stored codes with no name
  set-name OBIS NAME [--model M]             name a code (for all models, or one model)
  unset-name OBIS [--model M]                back to the IS 15959 name (or remove the name)
  add-group NAME [--description T]           meter group (schedule target)
  group-add NAME SERIAL...                   add meters to a group
  group-remove NAME SERIAL...                remove meters from a group
  delete-group NAME                          only when no schedule targets it; the
                                             meters stay, only the membership goes
  add-schedule NAME --kind instant|profile|clock|events --every 4h [--at 00:30] [--spread 3h]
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
  events [SERIAL] [--kind K] [--severity S] [--unacked] [--limit 50]
                                             HES events (failed reads, alarms ...), newest first;
                                             --unacked: open errors / warnings only
  ack [SERIAL] [--id N ...] [--kind K] [--severity S] [--group G] [--from T] [--to T]
      [--all] [--note T]                     acknowledge open error / warning events (by id,
                                             or all matching up to --to, default now)
  meter-log SERIAL [--log OBIS] [--limit 50]  the meter's own event log (events jobs), newest first
  import-devices devices.json                add / update boards from a broker devices.json
  export-devices [--out devices.json]        write the broker's devices.json (enabled
                                             boards only, atomic); the broker reloads it
  add-token NAME --role viewer|operator|admin [--expires 90d]
                                             API token for hes_api.py; printed once, only
                                             its hash is stored
  revoke-token NAME                          the token stops working at once
  list tokens                                name, role, created, expires, last used, state
  add-user NAME --role viewer|operator|admin [--display-name T] [--must-change] [--password-stdin]
                                             a person who signs in to the web page with a
                                             user name and password (typed twice, never on
                                             the command line; at least 10 characters).
                                             The first admin is made this way
  set-user NAME [--role R] [--display-name T] [--enable|--disable] [--unlock]
                                             a new role or --disable ends the user's sessions;
                                             --unlock clears a lock after 5 wrong passwords
  set-password NAME [--must-change] [--password-stdin]
                                             a new password; the user's sessions end
  revoke-sessions NAME                       sign the user out everywhere
  list users                                 user, role, state, last sign-in, open sessions
  audit [--actor A] [--action X] [--target T] [--limit 50]
                                             who changed what (CLI and API), newest first

Every command that changes something is written to the audit log (actor = OS user);
secrets and passwords are not.

The broker stays database-free: it reads devices.json and reloads it when the
file changes, so the DB can be down without dropping meters.
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

OBIS_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){5}$")
DEVICE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
SUPPORTED_CLASSES = {1: "instant", 3: "instant", 4: "instant", 5: "instant", 7: "profile", 8: "clock",
                     20: "tariff", 22: "tariff"}     # 20 activity calendar, 22 action schedule
EVENT_LOG_PREFIX = "0.0.99.98."         # IS 15959 event logs (class 7): read by events jobs
NAMEPLATE_PROFILE = "0.0.94.91.10.255"  # IS 15959 name plate profile (class 7): read by nameplate jobs
# Who the meter is and how it is set up: read once a day by nameplate jobs (labels for the
# page, the CLI and the schema 13 seed). The meter serial stays an instant object.
NAMEPLATE_LABELS = {
    NAMEPLATE_PROFILE: "Name plate profile",
    "0.0.96.1.0.255": "Meter serial number",
    "0.0.96.1.1.255": "Manufacturer",
    "0.0.96.1.2.255": "Device ID",
    "0.0.96.1.3.255": "Hardware version",
    "0.0.96.1.4.255": "Year of manufacture",
    "1.0.0.2.0.255": "Meter firmware",
    "0.0.94.91.9.255": "Meter type",
    "0.0.94.91.11.255": "Meter category",
    "0.0.94.91.12.255": "Current rating",
    "0.0.42.0.0.255": "Logical device name",
    "1.0.0.4.2.255": "CT ratio",
    "1.0.0.4.3.255": "PT ratio",
    "1.0.0.8.0.255": "Demand integration period",
    "1.0.0.8.4.255": "Block load capture period",
    "1.0.0.8.5.255": "Daily load capture period",
    "0.0.0.1.1.255": "Available billing periods",
}
SCHEMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql")


def read_group_of(obis, class_id):
    """Which job kind reads an object: by class, an IS 15959 event log by events jobs, the
    name plate profile and the configuration objects (NAMEPLATE_LABELS) by nameplate jobs."""
    if class_id == 7 and obis.startswith(EVENT_LOG_PREFIX):
        return "events"
    if obis in NAMEPLATE_LABELS and obis != SERIAL_OBIS and (class_id == 7) == (obis == NAMEPLATE_PROFILE):
        return "nameplate"
    return SUPPORTED_CLASSES[class_id]


class UsageError(Exception):
    """Bad input: the CLI prints it (exit 2), the API answers 400."""


class NotFound(UsageError):
    """No such meter / group / schedule / model / device (API: 404)."""


class Conflict(UsageError):
    """The name exists already (API: 409)."""


KEEP = object()     # update_*: leave this field as it is (None means: clear it)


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
        out.append((obis, cls, str(it.get("name", "")), read_group_of(obis, cls),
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
    serial, the block load profile, the event logs, the name plate objects and the
    time-of-day calendar / action schedules; everything
    else is stored disabled."""
    if class_id == 8 or obis in (SERIAL_OBIS, BLOCK_LOAD_OBIS) or read_group_of(obis, class_id) in (
            "events", "nameplate", "tariff"):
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


# ---------------- users and passwords --------------------------------------------
# People sign in with a user name and password (hes_api POST /login). The password is
# stored as a salted scrypt hash (Python's hashlib, no extra package).
USERNAME_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")
SESSION_PREFIX = "hesu_"            # sign-in tokens; API tokens start with "hes_"
PASSWORD_MIN, PASSWORD_MAX = 10, 256
DISPLAY_NAME_MAX = 100
LOGIN_TRIES, LOCK_MINUTES = 5, 15   # wrong passwords in a row -> locked for LOCK_MINUTES
SESSION_HOURS, SESSION_IDLE_HOURS = 12, 8
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1     # 32 MiB, about 0.1 s a check


def _b64(b):
    return base64.b64encode(b).decode()


def scrypt_mem(n, r):
    return 128 * n * r * 2 + (1 << 20)


def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32,
                        maxmem=scrypt_mem(SCRYPT_N, SCRYPT_R))
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password, stored):
    try:
        kind, n, r, p, salt, dk = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(dk)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(want), maxmem=scrypt_mem(int(n), int(r)))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# compared against when the user name is unknown: a wrong name takes as long as a wrong password
DUMMY_HASH = hash_password(secrets.token_hex(16))


def norm_username(name):
    name = (name or "").strip().lower()
    if not USERNAME_RE.match(name):
        raise UsageError(f"bad user name {name!r}: 1-64 of a-z 0-9 _ . -")
    return name


def check_password(username, password):
    if not isinstance(password, str) or len(password) < PASSWORD_MIN:
        raise UsageError(f"password: at least {PASSWORD_MIN} characters")
    if len(password) > PASSWORD_MAX:
        raise UsageError(f"password: at most {PASSWORD_MAX} characters")
    if password.strip().lower() == username.lower():
        raise UsageError("password: must not be the user name")


def check_user_display_name(text):
    if text is None:
        return None
    if len(text) > DISPLAY_NAME_MAX:
        raise UsageError(f"display name: at most {DISPLAY_NAME_MAX} characters")
    return text.strip() or None


def user_row(conn, username):
    row = conn.execute("SELECT user_id, role, disabled_at IS NOT NULL FROM users WHERE username = %s",
                       (norm_username(username),)).fetchone()
    if not row:
        raise NotFound(f"no user {username}")
    return row


def active_admins(conn, except_user_id=None):
    return conn.execute("""SELECT count(*) FROM users WHERE role = 'admin' AND disabled_at IS NULL
                           AND user_id IS DISTINCT FROM %s""", (except_user_id,)).fetchone()[0]


def add_user(conn, username, role, password, display_name=None, created_by=None, must_change=False):
    """A new person who can sign in. Returns user_id."""
    username = norm_username(username)
    if role not in ROLES:
        raise UsageError(f"role must be one of {', '.join(ROLES)}")
    check_password(username, password)
    display_name = check_user_display_name(display_name)
    if conn.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone():
        raise Conflict(f"user {username} exists")
    if conn.execute("SELECT 1 FROM api_tokens WHERE name = %s", (username,)).fetchone():
        raise Conflict(f"an API token is named {username}: pick another user name")
    return conn.execute("""INSERT INTO users (username, display_name, role, password_hash, must_change_password, created_by)
                           VALUES (%s, %s, %s, %s, %s, %s) RETURNING user_id""",
                        (username, display_name, role, hash_password(password), must_change, created_by)).fetchone()[0]


def revoke_sessions(conn, user_id, keep_session_id=None):
    """End the user's open sessions (except keep_session_id). Returns how many."""
    return conn.execute("""UPDATE user_sessions SET revoked_at = now()
                           WHERE user_id = %s AND revoked_at IS NULL AND expires_at > now()
                             AND session_id IS DISTINCT FROM %s""", (user_id, keep_session_id)).rowcount


def update_user(conn, username, role=None, display_name=KEEP, enabled=None, password=None,
                must_change=None, unlock=False, actor_user_id=None):
    """Change a user. A new password, a new role or disabling ends the user's sessions.
    The last enabled admin cannot lose the role or be disabled; actor_user_id (the admin
    making the change in the API) cannot disable themself. Returns sessions ended."""
    user_id, old_role, disabled = user_row(conn, username)
    username = norm_username(username)
    sets, vals = [], []
    if role is not None:
        if role not in ROLES:
            raise UsageError(f"role must be one of {', '.join(ROLES)}")
        if role != old_role:
            sets.append("role = %s"); vals.append(role)
    if display_name is not KEEP:
        sets.append("display_name = %s"); vals.append(check_user_display_name(display_name))
    if enabled is not None and enabled == disabled:          # a change
        if not enabled and actor_user_id == user_id:
            raise UsageError("you cannot disable your own account")
        sets.append("disabled_at = " + ("NULL" if enabled else "now()"))
    if password is not None:
        check_password(username, password)
        sets += ["password_hash = %s", "password_changed_at = now()", "failed_logins = 0", "locked_until = NULL"]
        vals.append(hash_password(password))
    if must_change is not None:
        sets.append("must_change_password = %s"); vals.append(must_change)
    if unlock:
        sets += ["failed_logins = 0", "locked_until = NULL"]
    if not sets:
        raise UsageError("nothing to change")
    losing_admin = old_role == "admin" and not disabled and ((role is not None and role != "admin")
                                                             or enabled is False)
    if losing_admin and active_admins(conn, user_id) == 0:
        raise UsageError(f"{username} is the last enabled admin: add or enable another admin first")
    conn.execute(f"UPDATE users SET {', '.join(sets)}, updated_at = now() WHERE user_id = %s", (*vals, user_id))
    if password is not None or (role is not None and role != old_role) or enabled is False:
        return revoke_sessions(conn, user_id)
    return 0


class LoginRefused(Exception):
    """reason: 'bad' (wrong name or password, or disabled) or 'locked'."""
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def login_user(conn, username, password, ip=None, user_agent=None):
    """Check a user name and password; on success open a session. Returns
    {token, session_id, user_id, username, role, display_name, must_change_password, expires_at}.
    Raises LoginRefused. Wrong passwords are counted (and lock) whether or not the
    caller commits: each statement here runs on its own in an autocommit connection."""
    generic = "wrong user name or password"
    try:
        username = norm_username(username)
    except UsageError:
        verify_password(password or "", DUMMY_HASH)
        raise LoginRefused("bad", generic) from None
    row = conn.execute("""SELECT user_id, password_hash, role, display_name, must_change_password,
                                 disabled_at IS NOT NULL, ceil(extract(epoch FROM locked_until - now()) / 60)
                          FROM users WHERE username = %s""", (username,)).fetchone()
    if not row:
        verify_password(password or "", DUMMY_HASH)
        raise LoginRefused("bad", generic)
    user_id, phash, role, display_name, must_change, disabled, locked_min = row
    if locked_min is not None and locked_min > 0:
        raise LoginRefused("locked", f"too many wrong passwords: try again in {int(locked_min)} min "
                                     "(or ask an admin to unlock the account)")
    if not verify_password(password or "", phash):
        locked = conn.execute(
            """UPDATE users SET failed_logins = CASE WHEN failed_logins + 1 >= %s THEN 0 ELSE failed_logins + 1 END,
                                locked_until = CASE WHEN failed_logins + 1 >= %s
                                                    THEN now() + %s * interval '1 minute' END
               WHERE user_id = %s RETURNING locked_until IS NOT NULL""",
            (LOGIN_TRIES, LOGIN_TRIES, LOCK_MINUTES, user_id)).fetchone()[0]
        if locked and not disabled:
            raise LoginRefused("locked", f"too many wrong passwords: the account is locked for {LOCK_MINUTES} min")
        raise LoginRefused("bad", generic)
    if disabled:
        raise LoginRefused("bad", generic)
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    conn.execute("UPDATE users SET failed_logins = 0, locked_until = NULL, last_login_at = now() WHERE user_id = %s",
                 (user_id,))
    # ended sessions are kept a while (who signed in from where), then removed
    conn.execute("DELETE FROM user_sessions WHERE expires_at < now() - interval '30 days'")
    sid, expires = conn.execute(
        """INSERT INTO user_sessions (user_id, token_hash, expires_at, ip, user_agent)
           VALUES (%s, %s, now() + %s * interval '1 hour', %s, %s) RETURNING session_id, expires_at""",
        (user_id, hash_token(token), SESSION_HOURS, ip, (user_agent or "")[:300] or None)).fetchone()
    return {"token": token, "session_id": sid, "user_id": user_id, "username": username, "role": role,
            "display_name": display_name, "must_change_password": must_change, "expires_at": expires}


def change_own_password(conn, user_id, current, new, keep_session_id=None):
    """A signed-in user changes their password: the current one is checked, the new one
    must differ. Other sessions of the user end. Returns sessions ended."""
    username, phash = conn.execute("SELECT username, password_hash FROM users WHERE user_id = %s",
                                   (user_id,)).fetchone()
    if not verify_password(current or "", phash):
        raise UsageError("the current password is wrong")
    check_password(username, new)
    if verify_password(new, phash):
        raise UsageError("the new password must differ from the current one")
    conn.execute("""UPDATE users SET password_hash = %s, password_changed_at = now(), must_change_password = false,
                                     updated_at = now() WHERE user_id = %s""", (hash_password(new), user_id))
    return revoke_sessions(conn, user_id, keep_session_id)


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


# Each change is a plain function (validates, raises UsageError / NotFound / Conflict,
# does not print, does not commit): the cmd_* wrappers print, hes_api.py answers JSON.
# Both write the audit row in the same transaction.

def add_device(conn, device_id, secret=None, local_port=None, notes=None):
    """Returns the secret when it was generated here (shown once), else None."""
    check_device_id(device_id)
    generated = secret is None
    secret = secrets.token_hex(16) if generated else secret
    check_secret(secret)
    conn.execute("INSERT INTO devices (device_id, secret, local_port, notes) VALUES (%s, %s, %s, %s)",
                 (device_id, secret, local_port, notes or ""))
    return secret if generated else None


def update_device(conn, device_id, secret=None, local_port=KEEP, enabled=None, notes=None):
    """local_port None: no legacy port."""
    sets, vals = [], []
    if secret is not None:
        check_secret(secret)
        sets.append("secret = %s"); vals.append(secret)
    if local_port is not KEEP:
        sets.append("local_port = %s"); vals.append(local_port)
    if enabled is not None:
        sets.append("enabled = %s"); vals.append(enabled)
    if notes is not None:
        sets.append("notes = %s"); vals.append(notes)
    if not sets:
        raise UsageError("nothing to change")
    cur = conn.execute(f"UPDATE devices SET {', '.join(sets)}, updated_at = now() WHERE device_id = %s",
                       (*vals, device_id))
    if cur.rowcount != 1:
        raise NotFound(f"no device {device_id}")


def rename_device(conn, old_id, new_id):
    """A board gets a new device ID (e.g. its IMEI, which the firmware now logs in with):
    the row keeps its secret, legacy port, modem identity and notes, and its meter moves
    with it. Re-export devices.json afterwards so the broker accepts the new ID."""
    check_device_id(new_id)
    if old_id == new_id:
        raise UsageError("the new device ID is the same as the old one")
    row = conn.execute("SELECT local_port FROM devices WHERE device_id = %s FOR UPDATE", (old_id,)).fetchone()
    if row is None:
        raise NotFound(f"no device {old_id}")
    if conn.execute("SELECT 1 FROM devices WHERE device_id = %s", (new_id,)).fetchone():
        raise Conflict(f"board {new_id} exists")
    conn.execute("UPDATE devices SET local_port = NULL WHERE device_id = %s", (old_id,))   # port is UNIQUE
    conn.execute("""INSERT INTO devices (device_id, secret, local_port, enabled, notes, created_at,
                                         imei, ip_addr, iccid, modem_seen_at)
                    SELECT %s, secret, %s, enabled, notes, created_at, imei, ip_addr, iccid, modem_seen_at
                    FROM devices WHERE device_id = %s""", (new_id, row[0], old_id))
    n = conn.execute("UPDATE meters SET device_id = %s, updated_at = now() WHERE device_id = %s",
                     (new_id, old_id)).rowcount
    conn.execute("DELETE FROM devices WHERE device_id = %s", (old_id,))
    return n


def export_devices(conn, path):
    """Write the broker's devices.json (enabled boards, atomic). Returns the count."""
    rows = conn.execute("SELECT device_id, secret, local_port FROM devices WHERE enabled ORDER BY device_id").fetchall()
    write_atomic(path, json.dumps(devices_json(rows), indent=2) + "\n")
    return len(rows)


def cmd_add_device(conn, a):
    secret = add_device(conn, a.id, a.secret, a.local_port, a.notes)
    print(f"device {a.id} added" + (f", legacy port {a.local_port}" if a.local_port else ""))
    if secret:
        print(f"secret: {secret}   (set the same in the board's secrets.h / NVS)")


def cmd_set_device(conn, a):
    update_device(conn, a.id, secret=a.secret, enabled=a.enabled, notes=a.notes,
                  local_port=None if a.no_local_port else (a.local_port if a.local_port is not None else KEEP))
    print(f"device {a.id} updated")


def cmd_rename_device(conn, a):
    n = rename_device(conn, a.id, a.new_id)
    print(f"device {a.id} renamed to {a.new_id}" + (f" ({n} meter moved)" if n else ""))
    print("now run export-devices (or let hes_api write devices.json) so the broker accepts it")


def save_model(conn, name, items, manufacturer=None, description=None, replace=False):
    """Model + its objects from an obis_list.json array. Returns (objects, enabled)."""
    check_name(name, "model")
    objs = parse_obis_list(items)
    exists = conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (name,)).fetchone()
    if exists and not replace:
        raise Conflict(f"model {name} exists (replace it to load its OBIS list again)")
    conn.execute("""INSERT INTO meter_models (model, manufacturer, description) VALUES (%s, %s, %s)
                    ON CONFLICT (model) DO UPDATE SET
                      manufacturer = COALESCE(NULLIF(EXCLUDED.manufacturer, ''), meter_models.manufacturer),
                      description  = COALESCE(NULLIF(EXCLUDED.description, ''), meter_models.description)""",
                 (name, manufacturer or "", description or ""))
    conn.execute("DELETE FROM model_objects WHERE model = %s", (name,))
    with conn.cursor() as cur:
        cur.executemany("""INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)""", [(name, *o) for o in objs])
    return len(objs), sum(1 for o in objs if o[4])


def cmd_add_model(conn, a):
    with open(a.list, encoding="utf-8") as f:
        items = json.load(f)
    n, on = save_model(conn, a.name, items, a.manufacturer, a.description, a.replace)
    print(f"model {a.name}: {n} objects ({on} enabled)")


METER_FIELDS = ("model", "client_sap", "server_addr", "auth", "password", "location")
AUTHS = ("none", "low")


def meter_sets(fields):
    """{column: value} (None = not given) -> ([column], [value]), validated."""
    cols, vals = [], []
    for col in METER_FIELDS:
        val = fields.get(col)
        if val is None:
            continue
        if col == "auth" and val not in AUTHS:
            raise UsageError(f"auth must be one of {', '.join(AUTHS)}")
        cols.append(col); vals.append(val)
    return cols, vals


def add_meter(conn, serial, fields, device_id=None, source="unknown", requested_by=None):
    """fields: {model, client_sap, server_addr, auth, password, location}. Returns meter_id.
    When the model has name plate or tariff objects, a first read of each is queued."""
    check_name(serial, "meter serial")
    if not fields.get("model"):
        raise UsageError("model is required")
    cols, vals = meter_sets(fields)
    if device_id:
        check_device_id(device_id)
        cols.append("device_id"); vals.append(device_id)
    names = ", ".join(["serial", *cols])
    marks = ", ".join(["%s"] * (len(cols) + 1))
    mid = conn.execute(f"INSERT INTO meters ({names}) VALUES ({marks}) RETURNING meter_id",
                       (serial, *vals)).fetchone()[0]
    for kind in ("nameplate", "tariff"):
        if conn.execute("""SELECT 1 FROM model_objects WHERE model = %s AND read_group = %s AND enabled
                           LIMIT 1""", (fields["model"], kind)).fetchone():
            enqueue_job(conn, mid, kind, {}, source, requested_by, priority=PRIORITY_BULK)
    return mid


def update_meter(conn, serial, fields, device_id=KEEP, enabled=None):
    """device_id None: take the meter off its board."""
    cols, vals = meter_sets(fields)
    sets = [f"{c} = %s" for c in cols]
    if device_id is not KEEP:
        if device_id is not None:
            check_device_id(device_id)
        sets.append("device_id = %s"); vals.append(device_id)
    if enabled is not None:
        sets.append("enabled = %s"); vals.append(enabled)
    if not sets:
        raise UsageError("nothing to change")
    cur = conn.execute(f"UPDATE meters SET {', '.join(sets)}, updated_at = now() WHERE serial = %s",
                       (*vals, serial))
    if cur.rowcount != 1:
        raise NotFound(f"no meter {serial}")


def meter_args(a):
    return {"model": a.model, "client_sap": a.client, "server_addr": a.server, "auth": a.auth,
            "password": a.password, "location": a.location}


def cmd_add_meter(conn, a):
    meter_id = add_meter(conn, a.serial, meter_args(a), a.device, "cli", os_user())
    print(f"meter {a.serial} added (meter_id {meter_id})" + (f" on device {a.device}" if a.device else ""))


def cmd_set_meter(conn, a):
    update_meter(conn, a.serial, meter_args(a), enabled=a.enabled,
                 device_id=None if a.no_device else (a.device or KEEP))
    print(f"meter {a.serial} updated")


def cmd_list(conn, a):
    if a.what == "tokens":
        list_tokens(conn)
    elif a.what == "users":
        list_users(conn)
    elif a.what == "devices":
        rows = conn.execute("""SELECT d.device_id, d.enabled, d.local_port, m.serial, d.imei, d.ip_addr,
                                      d.iccid, d.notes
                               FROM devices d LEFT JOIN meters m USING (device_id)
                               ORDER BY d.device_id""").fetchall()
        table(rows, ["device", "enabled", "legacy_port", "meter", "imei", "ip", "iccid", "notes"])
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
        raise NotFound(f"no meter {serial}")
    return row[0]


def group_id_of(conn, name):
    row = conn.execute("SELECT group_id FROM meter_groups WHERE name = %s", (name,)).fetchone()
    if not row:
        raise NotFound(f"no group {name}")
    return row[0]


def add_group(conn, name, description=None):
    check_name(name, "group")
    if conn.execute("SELECT 1 FROM meter_groups WHERE name = %s", (name,)).fetchone():
        raise Conflict(f"group {name} exists")
    conn.execute("INSERT INTO meter_groups (name, description) VALUES (%s, %s)", (name, description or ""))


def group_members(conn, name, serials, add):
    """Add (add=True) or remove meters. Returns (changed, meters in the group)."""
    gid = group_id_of(conn, name)
    if not serials:
        raise UsageError("no meters given")
    mids = [meter_id_of(conn, s) for s in serials]
    n = 0
    for mid in mids:
        if add:
            n += conn.execute("""INSERT INTO meter_group_members (group_id, meter_id) VALUES (%s, %s)
                                 ON CONFLICT DO NOTHING""", (gid, mid)).rowcount
        else:
            n += conn.execute("DELETE FROM meter_group_members WHERE group_id = %s AND meter_id = %s",
                              (gid, mid)).rowcount
    total = conn.execute("SELECT count(*) FROM meter_group_members WHERE group_id = %s", (gid,)).fetchone()[0]
    return n, total


def delete_group(conn, name):
    """Delete a group no schedule targets. Returns the number of members it had."""
    gid = group_id_of(conn, name)
    used = [r[0] for r in conn.execute("SELECT name FROM schedules WHERE group_id = %s ORDER BY name", (gid,))]
    if used:
        raise Conflict(f"group {name} is the target of schedule(s) {', '.join(used)}: "
                       "change or delete them first")
    n = conn.execute("SELECT count(*) FROM meter_group_members WHERE group_id = %s", (gid,)).fetchone()[0]
    conn.execute("DELETE FROM meter_groups WHERE group_id = %s", (gid,))
    return n


def cmd_delete_group(conn, a):
    n = delete_group(conn, a.name)
    print(f"group {a.name} deleted ({n} meter(s) were in it; the meters stay)")


def cmd_add_group(conn, a):
    add_group(conn, a.name, a.description)
    print(f"group {a.name} added")


def cmd_group_members(conn, a):
    n, total = group_members(conn, a.name, a.serials, a.cmd == "group-add")
    print(f"group {a.name}: {n} meter(s) {'added' if a.cmd == 'group-add' else 'removed'}, {total} in the group")


SCHEDULE_KINDS = ("instant", "profile", "clock", "events", "nameplate", "tariff")


def schedule_values(conn, ch, cur):
    """Apply the changes to the current values (dict), validate, return the new dict.
    ch keys (missing / None = keep): kind, every ('4h'), at ('HH:MM'), no_at, spread ('3h'),
    all (target all meters), group, meter (serial), priority, enabled."""
    g = lambda k: ch.get(k)  # noqa: E731
    v = dict(cur)
    if g("kind"):
        if g("kind") not in SCHEDULE_KINDS:
            raise UsageError(f"kind must be one of {', '.join(SCHEDULE_KINDS)}")
        v["kind"] = g("kind")
    if g("every"):
        v["every"] = parse_duration(g("every"))
    if g("no_at"):
        v["at"] = None
        if not g("spread"):
            v["spread"] = timedelta(0)
    if g("at"):
        v["at"] = parse_at(g("at"))
    if g("spread"):
        v["spread"] = parse_duration(g("spread"))
    if sum(bool(g(k)) for k in ("all", "group", "meter")) > 1:
        raise UsageError("give one target: all, group or meter")
    if g("all"):
        v["group_id"] = v["meter_id"] = None
    if g("group"):
        v["group_id"], v["meter_id"] = group_id_of(conn, g("group")), None
    if g("meter"):
        v["group_id"], v["meter_id"] = None, meter_id_of(conn, g("meter"))
    if g("priority") is not None:
        v["priority"] = g("priority")
    if g("enabled") is not None:
        v["enabled"] = g("enabled")
    if not v.get("kind"):
        raise UsageError("kind is required")
    if v.get("every") is None:
        raise UsageError("every is required")
    if v["every"] < timedelta(minutes=1):
        raise UsageError("every must be at least 1m")
    if v["at"] is None and v["spread"]:
        raise UsageError("spread needs at (fixed slots)")
    if v["spread"] >= v["every"]:
        raise UsageError("spread must be shorter than every")
    return v


SCHEDULE_DEFAULTS = {"kind": None, "every": None, "at": None, "spread": timedelta(0), "group_id": None,
                     "meter_id": None, "priority": 0, "enabled": True}
SCHEDULE_COLS = list(SCHEDULE_DEFAULTS)
SCHEDULE_OPTS = ("kind", "every", "at", "no_at", "spread", "all", "group", "meter", "priority", "enabled")


def add_schedule(conn, name, ch):
    check_name(name, "schedule")
    if conn.execute("SELECT 1 FROM schedules WHERE name = %s", (name,)).fetchone():
        raise Conflict(f"schedule {name} exists (change it instead)")
    v = schedule_values(conn, ch, SCHEDULE_DEFAULTS)
    conn.execute(f"""INSERT INTO schedules (name, {', '.join(SCHEDULE_COLS)})
                     VALUES (%s, {', '.join(['%s'] * len(SCHEDULE_COLS))})""",
                 (name, *(v[c] for c in SCHEDULE_COLS)))


def update_schedule(conn, name, ch):
    row = conn.execute(f"SELECT {', '.join(SCHEDULE_COLS)} FROM schedules WHERE name = %s",
                       (name,)).fetchone()
    if not row:
        raise NotFound(f"no schedule {name}")
    cur = dict(zip(SCHEDULE_COLS, row))
    v = schedule_values(conn, ch, cur)
    if v == cur:
        raise UsageError("nothing to change")
    conn.execute(f"""UPDATE schedules SET {', '.join(f'{c} = %s' for c in SCHEDULE_COLS)}, updated_at = now()
                     WHERE name = %s""", (*(v[c] for c in SCHEDULE_COLS), name))


def delete_schedule(conn, name):
    if conn.execute("DELETE FROM schedules WHERE name = %s", (name,)).rowcount != 1:
        raise NotFound(f"no schedule {name}")


def schedule_args(a):
    return {k: getattr(a, k, None) for k in SCHEDULE_OPTS}


def cmd_add_schedule(conn, a):
    add_schedule(conn, a.name, schedule_args(a))
    print(f"schedule {a.name} added")


def cmd_set_schedule(conn, a):
    update_schedule(conn, a.name, schedule_args(a))
    print(f"schedule {a.name} updated")


def cmd_delete_schedule(conn, a):
    delete_schedule(conn, a.name)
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


ACK_IDS_MAX, ACK_NOTE_MAX = 500, 500
ACK_FILTERS = ("serial", "kind", "severity", "group", "start", "end")


def ack_events(conn, actor, event_ids=None, note=None, **filters):
    """Acknowledge open (error / warning, not yet acknowledged) HES events: the given
    event_ids, or every open event matching filters (serial, kind, severity, group,
    start <= ts < end). Returns [(event_id, serial)] of the events acknowledged now.
    Does not write the audit row (the caller does, with its own target)."""
    filters = {k: v for k, v in filters.items() if v not in (None, "")}
    if filters.keys() - set(ACK_FILTERS):
        raise UsageError("unknown filter: " + ", ".join(sorted(filters.keys() - set(ACK_FILTERS))))
    if (event_ids is None) == (not filters):
        raise UsageError("give either event ids or at least one filter")
    if note is not None and len(note) > ACK_NOTE_MAX:
        raise UsageError(f"note: at most {ACK_NOTE_MAX} characters")
    if filters.get("severity") not in (None, "warning", "error"):
        raise UsageError("only error and warning events are acknowledged")
    where = ["e.acked_at IS NULL", "e.severity IN ('warning', 'error')"]
    vals = []
    if event_ids is not None:
        ids = sorted(set(event_ids))
        if not 1 <= len(ids) <= ACK_IDS_MAX:
            raise UsageError(f"give 1..{ACK_IDS_MAX} event ids")
        where.append("e.event_id = ANY(%s)"); vals.append(ids)
    if "serial" in filters:
        where.append("e.meter_id = %s"); vals.append(meter_id_of(conn, filters["serial"]))
    if "group" in filters:
        if not conn.execute("SELECT 1 FROM meter_groups WHERE name = %s", (filters["group"],)).fetchone():
            raise NotFound(f"no group {filters['group']}")
        where.append("""EXISTS (SELECT 1 FROM meter_group_members gm JOIN meter_groups g USING (group_id)
                                WHERE gm.meter_id = e.meter_id AND g.name = %s)"""); vals.append(filters["group"])
    for key, col in (("kind", "e.kind = %s"), ("severity", "e.severity = %s"),
                     ("start", "e.ts >= %s"), ("end", "e.ts < %s")):
        if key in filters:
            where.append(col); vals.append(filters[key])
    rows = conn.execute(
        """UPDATE meter_events e SET acked_at = now(), acked_by = %s, ack_note = %s
           FROM meters m WHERE m.meter_id = e.meter_id AND """ + " AND ".join(where)
        + " RETURNING e.event_id, m.serial", (actor or "unknown", note or None, *vals)).fetchall()
    return sorted(rows)


# Job priorities: the claim takes the meter with the highest due priority first.
PRIORITY_INTERACTIVE = 10     # one meter read asked for now (page, API, CLI)
PRIORITY_BULK = 5             # reads of many meters at once, retries, first reads of a new meter
# (an event-check follow-up runs at 5; scheduled jobs take their schedule's priority, default 0)


def enqueue_job(conn, meter_id, kind, params, source, requested_by, batch_id=None, priority=PRIORITY_INTERACTIVE):
    """Queue a read now. Returns the job id, or None when one is already running.
    An already queued job of the kind is moved to now instead of adding a second one
    (and joins batch_id when one is given); its priority only goes up."""
    row = conn.execute(
        """INSERT INTO jobs (meter_id, kind, params, priority, source, requested_by, batch_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (meter_id, kind) WHERE status IN ('queued', 'running')
           DO UPDATE SET due_at = now(), priority = greatest(jobs.priority, EXCLUDED.priority), params = EXCLUDED.params,
                         source = EXCLUDED.source, requested_by = EXCLUDED.requested_by,
                         batch_id = coalesce(EXCLUDED.batch_id, jobs.batch_id)
             WHERE jobs.status = 'queued'
           RETURNING job_id""", (meter_id, kind, json.dumps(params), priority, source, requested_by, batch_id)).fetchone()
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
        raise NotFound(f"no meter {serial}")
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


def learn_model(conn, name, serial, manufacturer=None, description=None, prune=False):
    """Model from the meter's object list (readable classes). An existing model is merged:
    its names and on/off choices are kept, new objects added; prune removes objects the
    meter does not have. Returns a summary dict."""
    check_name(name, "model")
    mid, _model, read_at = meter_model_of(conn, serial)
    if read_at is None:
        raise UsageError(f"no object list for meter {serial} yet: queue an objects read "
                         f"(hes_cli.py enqueue {serial} objects)")
    meter = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT obis, class_id, description FROM meter_objects WHERE meter_id = %s", (mid,))
        if r[1] in SUPPORTED_CLASSES}
    if not meter:
        raise UsageError(f"meter {serial} has no object of a readable class")
    exists = conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (name,)).fetchone()
    conn.execute("""INSERT INTO meter_models (model, manufacturer, description) VALUES (%s, %s, %s)
                    ON CONFLICT (model) DO UPDATE SET
                      manufacturer = COALESCE(NULLIF(EXCLUDED.manufacturer, ''), meter_models.manufacturer),
                      description  = COALESCE(NULLIF(EXCLUDED.description, ''), meter_models.description)""",
                 (name, manufacturer or "", description or f"learned from meter {serial}"))
    model = {r[0]: r[1] for r in conn.execute("SELECT obis, class_id FROM model_objects WHERE model = %s",
                                                (name,))}
    # IS 15959 instantaneous + scaler profile: instant jobs read them (unless set already)
    instant_profile_set = bool(
        meter.get(INSTANT_PROFILE_OBIS, (0,))[0] == 7 and meter.get(SCALER_PROFILE_OBIS, (0,))[0] == 7
        and conn.execute("""UPDATE meter_models SET instant_profile = %s, scaler_profile = %s
                            WHERE model = %s AND instant_profile IS NULL""",
                         (INSTANT_PROFILE_OBIS, SCALER_PROFILE_OBIS, name)).rowcount)
    sort = conn.execute("SELECT coalesce(max(sort), -1) FROM model_objects WHERE model = %s",
                        (name,)).fetchone()[0]
    added = changed = 0
    for obis in sorted(meter, key=obis_key):
        cls, desc = meter[obis]
        if obis not in model:
            sort += 1
            conn.execute("""INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                         (name, obis, cls, object_name(desc), read_group_of(obis, cls), default_enabled(obis, cls),
                          sort))
            added += 1
        elif model[obis] != cls:        # the meter is the authority on the class
            conn.execute("UPDATE model_objects SET class_id = %s, read_group = %s WHERE model = %s AND obis = %s",
                         (cls, read_group_of(obis, cls), name, obis))
            changed += 1
    gone = sorted((o for o in model if o not in meter), key=obis_key)
    if gone and prune:
        conn.execute("DELETE FROM model_objects WHERE model = %s AND obis = ANY(%s)", (name, gone))
    total, on = conn.execute("SELECT count(*), count(*) FILTER (WHERE enabled) FROM model_objects WHERE model = %s",
                             (name,)).fetchone()
    return {"model": name, "created": not exists, "from_meter": serial, "object_list_read_at": read_at,
            "objects": total, "enabled": on, "added": added, "class_changed": changed,
            "kept": len(model) - changed - len(gone), "not_in_meter": gone, "pruned": bool(gone and prune),
            "instant_profile_set": instant_profile_set}


def cmd_learn_model(conn, a):
    r = learn_model(conn, a.name, a.from_meter, a.manufacturer, a.description, a.prune)
    if r["instant_profile_set"]:
        print(f"  instant reads through the instantaneous profile {INSTANT_PROFILE_OBIS} "
              f"(scalers {SCALER_PROFILE_OBIS}); set-model {a.name} --no-instant-profile to read registers")
    print(f"model {a.name} {'created' if r['created'] else 'merged'} from meter {a.from_meter} "
          f"(object list read {r['object_list_read_at']:%Y-%m-%d %H:%M}): {r['objects']} objects, "
          f"{r['enabled']} enabled")
    if not r["created"]:
        print(f"  {r['added']} added, {r['class_changed']} class changed, {r['kept']} kept as they were")
    gone = r["not_in_meter"]
    if gone:
        print(f"  {len(gone)} not in the meter, {'removed' if a.prune else 'kept (--prune removes them)'}: "
              + ", ".join(gone[:10]) + (" ..." if len(gone) > 10 else ""))
    print(f"  tune with: hes_cli.py set-object {a.name} OBIS --enable|--disable;  list objects --model {a.name}")


def update_object(conn, model, obis, enabled=None, name=None):
    sets, vals = [], []
    if enabled is not None:
        sets.append("enabled = %s"); vals.append(enabled)
    if name is not None:
        sets.append("name = %s"); vals.append(name)
    if not sets:
        raise UsageError("nothing to change: enabled or name")
    if conn.execute(f"UPDATE model_objects SET {', '.join(sets)} WHERE model = %s AND obis = %s",
                    (*vals, model, obis)).rowcount != 1:
        raise NotFound(f"no object {obis} in model {model}")


def cmd_set_object(conn, a):
    update_object(conn, a.model, a.obis, a.enabled, a.label)
    print(f"model {a.model}: {a.obis} updated")


def update_model(conn, name, instant_profile=KEEP, scaler_profile=KEEP, manufacturer=None, description=None,
                 tod_zones=None):
    """Profiles: an OBIS code, or None to clear; tod_zones: 'selector' / 'position'.
    Returns (instant_profile, scaler_profile, tod_zones)."""
    sets, vals = [], []
    for col, val in (("instant_profile", instant_profile), ("scaler_profile", scaler_profile)):
        if val is KEEP:
            continue
        if val is not None:
            check_obis(val)
        sets.append(f"{col} = %s"); vals.append(val)
    if manufacturer is not None:
        sets.append("manufacturer = %s"); vals.append(manufacturer)
    if description is not None:
        sets.append("description = %s"); vals.append(description)
    if tod_zones is not None:
        if tod_zones not in TOD_ZONES:
            raise UsageError(f"tod_zones must be one of {', '.join(TOD_ZONES)}")
        sets.append("tod_zones = %s"); vals.append(tod_zones)
    if not sets:
        raise UsageError("nothing to change")
    row = conn.execute(f"UPDATE meter_models SET {', '.join(sets)} WHERE model = %s "
                       "RETURNING instant_profile, scaler_profile, tod_zones", (*vals, name)).fetchone()
    if not row:
        raise NotFound(f"no model {name}")
    return row


def cmd_set_model(conn, a):
    pick = lambda val, off: None if off else (val or KEEP)  # noqa: E731
    row = update_model(conn, a.name, pick(a.instant_profile, a.no_instant_profile),
                       pick(a.scaler_profile, a.no_scaler_profile), a.manufacturer, a.description, a.tod_zones)
    print(f"model {a.name} updated: instant reads "
          + (f"through profile {row[0]}" + (f", scalers from {row[1]}" if row[1] else "") if row[0]
             else "register by register") + f"; time-of-day zones by {row[2]}")


def forget_layout(conn, serial):
    """Drop the meter's cached profile columns and scalers. Returns (column lists, scalers)."""
    mid = meter_id_of(conn, serial)
    n = conn.execute("DELETE FROM meter_profile_columns WHERE meter_id = %s", (mid,)).rowcount
    n2 = conn.execute("DELETE FROM meter_scalers WHERE meter_id = %s", (mid,)).rowcount
    return n, n2


def cmd_forget_layout(conn, a):
    n, n2 = forget_layout(conn, a.serial)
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
    if a.unacked:
        where.append("e.acked_at IS NULL AND e.severity IN ('warning', 'error')")
    rows = conn.execute(
        """SELECT e.event_id, to_char(e.ts, 'YYYY-MM-DD HH24:MI:SS'), m.serial, e.severity, e.kind, e.job_id,
                  CASE WHEN e.acked_at IS NOT NULL THEN e.acked_by
                       WHEN e.severity IN ('warning', 'error') THEN 'open' END,
                  left(e.message, 80)
           FROM meter_events e JOIN meters m USING (meter_id)"""
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY e.ts DESC LIMIT %s", (*vals, a.limit)).fetchall()
    table(rows, ["id", "time", "meter", "severity", "kind", "job", "ack", "message"])


def cmd_ack(conn, a):
    filters = {"serial": a.serial, "kind": a.kind, "severity": a.severity, "group": a.group,
               "start": a.start, "end": a.end}
    if a.ids:
        if any(v for v in filters.values()) or a.all:
            raise UsageError("--id cannot be combined with filters or --all")
        rows = ack_events(conn, os_user(), a.ids, a.note)
    else:
        if not any(v for v in filters.values()) and not a.all:
            raise UsageError("give --id, a filter (SERIAL, --kind, --severity, --group, --from, --to) or --all")
        if a.end is None:
            filters["end"] = conn.execute("SELECT now()").fetchone()[0]
        rows = ack_events(conn, os_user(), None, a.note, **filters)
    print(f"{len(rows)} event(s) acknowledged")


def cmd_meter_log(conn, a):
    where, vals = ["l.meter_id = %s"], [meter_id_of(conn, a.serial)]
    if a.log:
        check_obis(a.log)
        where.append("l.log_obis = %s"); vals.append(a.log)
    rows = conn.execute(
        """SELECT to_char(l.ts, 'YYYY-MM-DD HH24:MI:SS'), l.log_obis, l.code,
                  coalesce(c.name || coalesce(' - ' || c.action, ''), 'code ' || l.code)
           FROM meter_log l LEFT JOIN event_codes c USING (code)
           WHERE """ + " AND ".join(where) + " ORDER BY l.ts DESC, l.code LIMIT %s", (*vals, a.limit)).fetchall()
    table(rows, ["meter time", "log", "code", "event"])


def cmd_enqueue(conn, a):
    mid = meter_id_of(conn, a.serial)
    params = {}
    if a.start:
        params["from"] = a.start
    if a.end:
        params["to"] = a.end
    if a.profiles:
        for o in a.profiles:
            check_obis(o)
        params["profiles"] = a.profiles
    if a.kind not in ("profile", "events") and params or a.kind == "events" and (a.start or a.end):
        raise UsageError("--from / --to only apply to profile jobs, --profile to profile and events jobs")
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
        """SELECT DISTINCT ON (r.obis) r.obis, coalesce(obis_name(r.obis, m.model), ''), r.value,
                  r.value_text, r.unit, to_char(r.ts, 'YYYY-MM-DD HH24:MI:SS')
           FROM readings r JOIN meters m USING (meter_id)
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


def nameplate_of(conn, meter_id):
    """The meter's latest name plate: {vals, units, read_at, changed_at} or None."""
    row = conn.execute("SELECT vals, units, read_at, changed_at FROM meter_nameplate WHERE meter_id = %s",
                       (meter_id,)).fetchone()
    if row is None:
        return None
    return {"vals": row[0], "units": row[1], "read_at": row[2], "changed_at": row[3]}


def cmd_nameplate(conn, a):
    mid = meter_id_of(conn, a.serial)
    np = nameplate_of(conn, mid)
    if np is None:
        print(f"no name plate read yet for meter {a.serial} (hes_cli.py enqueue {a.serial} nameplate)")
        return
    names = names_of_keys(conn, mid, list(np["vals"]))
    out = []
    order = lambda kv: (kv[0] not in NAMEPLATE_LABELS, obis_key(kv[0].split(":")[0]))  # noqa: E731
    for obis, v in sorted(np["vals"].items(), key=order):
        out.append((obis, names.get(obis) or "", v, np["units"].get(obis, "")))
    table(out, ["obis", "name", "value", "unit"])
    print(f"read {np['read_at']:%Y-%m-%d %H:%M:%S %Z}, last changed {np['changed_at']:%Y-%m-%d %H:%M:%S %Z}")


# ---------------- time-of-day calendar (tariff jobs) ---------------------------
# meter_tariff.data: {"<obis>": entry}. A calendar (class 20) entry:
#   {"class": 20, "active": cal, "passive": cal | null, "activate_at": "YYYY-MM-DDTHH:MM" | null}
#   cal = {"name": str, "seasons": [{"name", "start": "YYYY-MM-DD" ('*' = any), "week"}],
#          "weeks": [{"name", "days": [id Mon .. id Sun]}],
#          "days": [{"id", "switches": [{"at": "HH:MM", "zone": n, "script": obis}]}]}
# An action schedule (class 22): {"class": 22, "script", "selector", "type",
#   "times": [{"date": "YYYY-MM-DD" ('*' = any), "time": "HH:MM"}]}
# A switch also has "slot", its place in the meter's list (1 = first). Its zone is the script
# selector (IS 15959: the tariff number of 0.0.10.0.100.255), or the slot when the model's
# tod_zones is 'position' (schema 16, AVON). A switch with no time ("*:*") is unused.
TOD_ZONES = ("selector", "position")

def tariff_of(conn, meter_id):
    """The meter's latest calendar / schedules: {data, read_at, changed_at} or None."""
    row = conn.execute("SELECT data, read_at, changed_at FROM meter_tariff WHERE meter_id = %s",
                       (meter_id,)).fetchone()
    if row is None:
        return None
    return {"data": row[0], "read_at": row[1], "changed_at": row[2]}


def calendar_of(data):
    """The (first) activity calendar entry of meter_tariff.data, or None."""
    for obis in sorted(data or {}, key=obis_key):
        if data[obis].get("class") == 20:
            return obis, data[obis]
    return None, None


def tod_zones_of(conn, meter_id):
    """How the meter's model numbers its zones: 'selector' (default) or 'position'."""
    row = conn.execute("""SELECT mm.tod_zones FROM meters m LEFT JOIN meter_models mm USING (model)
                          WHERE m.meter_id = %s""", (meter_id,)).fetchone()
    return (row and row[0]) or "selector"


def _switches(prof, by="selector"):
    """[(at, zone)] of a day profile's switches that have a time, by time. Position: the
    meter's slot (older reads have none: the place among the timed switches)."""
    sw = sorted((x for x in prof.get("switches") or [] if x.get("at") and "*" not in x["at"]),
                key=lambda x: x["at"])
    if by == "position":
        return [(x["at"], x.get("slot") or i + 1) for i, x in enumerate(sw)]
    return [(x["at"], x["zone"]) for x in sw]


def pending_of(cal):
    """A passive calendar that differs from the active one: {"name", "activate_at"} (None
    when no real activation time is set), else None."""
    pas = (cal or {}).get("passive")
    if not pas or not pas.get("days"):
        return None
    strip = lambda c: None if c is None else dict(c, name=None, days=[dict(d, switches=[  # noqa: E731
        {k: v for k, v in s.items() if k != "slot"} for s in d.get("switches") or []]) for d in c.get("days") or []])
    if strip(pas) == strip(cal.get("active")):
        return None
    at = cal.get("activate_at")
    return {"name": pas.get("name"), "activate_at": at if at and "*" not in at else None}


def _md(start):
    """(month, day) of a season start "YYYY-MM-DD" ('*' parts: 1)."""
    parts = (start or "*-*-*").split("-")
    num = lambda x: int(x) if x.isdigit() else 1  # noqa: E731
    return num(parts[1]), num(parts[2])


def tariff_day(cal, day, by="selector"):
    """Zones of one date under calendar `cal`: {"season", "week", "day_id", "zones":
    [{"from": "HH:MM", "to": "HH:MM", "zone": n}]} covering the day, or None when the
    calendar does not say. Before the first switch the day's last zone runs on (the
    switch of the evening before)."""
    if not cal or not cal.get("seasons"):
        return None
    seasons = sorted(cal["seasons"], key=lambda x: _md(x.get("start")))
    today = (day.month, day.day)
    season = next((x for x in reversed(seasons) if _md(x.get("start")) <= today), seasons[-1])
    week = next((w for w in cal.get("weeks", []) if w.get("name") == season.get("week")), None)
    if week is None or len(week.get("days", [])) != 7:
        return None
    day_id = week["days"][day.weekday()]
    prof = next((d for d in cal.get("days", []) if d.get("id") == day_id), None)
    sw = _switches(prof, by) if prof else []
    if not sw:
        return None
    zones = []
    if sw[0][0] != "00:00":
        zones.append({"from": "00:00", "to": sw[0][0], "zone": sw[-1][1]})
    for i, (at, z) in enumerate(sw):
        zones.append({"from": at, "to": sw[i + 1][0] if i + 1 < len(sw) else "24:00", "zone": z})
    return {"season": season.get("name"), "week": week.get("name"), "day_id": day_id, "zones": zones}


def zone_hours(cal, by="selector"):
    """{zone: "06:00-10:00, 18:00-22:00"} for the zones every day profile of the calendar
    gives the same hours (used for billing labels); a zone that differs by day is left out."""
    if not cal or not cal.get("days"):
        return {}
    per_day = []
    for prof in cal["days"]:
        sw = _switches(prof, by)
        if not sw:
            continue
        spans = {}
        if sw[0][0] != "00:00":
            spans.setdefault(sw[-1][1], []).append(("00:00", sw[0][0]))
        for i, (at, z) in enumerate(sw):
            spans.setdefault(z, []).append((at, sw[i + 1][0] if i + 1 < len(sw) else "24:00"))
        merged = {}
        for z, lst in spans.items():          # 22:00-24:00 + 00:00-06:00 -> 22:00-06:00
            lst = sorted(lst)
            if len(lst) > 1 and lst[0][0] == "00:00" and lst[-1][1] == "24:00":
                lst = lst[1:-1] + [(lst[-1][0], lst[0][1])]
            merged[z] = ", ".join(f"{a}-{b}" for a, b in lst)
        per_day.append(merged)
    if not per_day:
        return {}
    out = {}
    for z in set().union(*per_day):
        vals = {d.get(z) for d in per_day}
        if len(vals) == 1:
            out[z] = vals.pop()
    return dict(sorted(out.items()))


def schedule_text(entry):
    """'day 1 of every month at 00:00' style text of an action schedule's times."""
    out, times = [], list(entry.get("times") or [])

    def yearly(t):          # (day, time) of a "*-MM-DD" entry, else None
        y, mo, d = (t.get("date") or "*-*-*").split("-")
        return (d, t.get("time")) if y == "*" and mo.isdigit() and d.isdigit() else None

    # the same day and time in each of the 12 months (AVON): one "day 1 of every month"
    months = {}
    for t in times:
        if yearly(t):
            months.setdefault(yearly(t), set()).add(int(t["date"].split("-")[1]))
    for (d, tm), got in months.items():
        if got == set(range(1, 13)):
            times = [t for t in times if yearly(t) != (d, tm)] + [{"date": f"*-*-{d}", "time": tm}]
    for t in times:
        y, mo, d = (t.get("date") or "*-*-*").split("-")
        when = (f"{y}-{mo}-{d}" if "*" not in (y, mo, d) else
                f"day {int(d)} of every month" if mo == "*" and d != "*" else
                f"{int(d)} {MONTHS[int(mo) - 1]} every year" if y == "*" and "*" not in (mo, d) else
                f"date {y}-{mo}-{d}")
        out.append(f"{when} at {t.get('time') or '*'}")
    return "; ".join(out)


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def cmd_tariff(conn, a):
    mid = meter_id_of(conn, a.serial)
    t = tariff_of(conn, mid)
    if t is None:
        print(f"no calendar read yet for meter {a.serial} (hes_cli.py enqueue {a.serial} tariff)")
        return
    try:
        day = date.fromisoformat(a.date) if a.date else datetime.now(ZoneInfo(os.environ.get("HES_METER_TZ", "Asia/Kolkata"))).date()
    except ValueError:
        raise UsageError(f"bad date {a.date!r}: use YYYY-MM-DD") from None
    obis, cal = calendar_of(t["data"])
    by = tod_zones_of(conn, mid)
    if cal:
        act = cal.get("active") or {}
        td = tariff_day(act, day, by)
        print(f"calendar {obis} '{act.get('name') or ''}'")
        if td:
            print(f"{day} ({day:%a}): season {td['season']}, week {td['week']}, day profile {td['day_id']}")
            table([(z["from"], z["to"], z["zone"]) for z in td["zones"]], ["from", "to", "zone"])
        else:
            print(f"{day}: the calendar does not give the zones")
        hours = zone_hours(act, by)
        if hours:
            print(f"zone hours (zones by {by}): " + "; ".join(f"zone {z} {h}" for z, h in hours.items()))
        pend = pending_of(cal)
        if pend:
            print(f"passive calendar '{pend['name'] or ''}' takes over "
                  + (f"at {pend['activate_at']}" if pend["activate_at"] else "(no activation time set)"))
    for o in sorted(t["data"], key=obis_key):
        e = t["data"][o]
        if e.get("class") == 22:
            print(f"schedule {o}: {schedule_text(e) or 'no times'}")
    print(f"read {t['read_at']:%Y-%m-%d %H:%M:%S %Z}, last changed {t['changed_at']:%Y-%m-%d %H:%M:%S %Z}")


# ---------------- OBIS names -------------------------------------------------
# obis_names (schema 14): model '' = every model, std_name = the IS 15959 name init-db
# seeds (kept across init-db; name may be edited). obis_name(key, model) in the database
# resolves a code or "code:attr": the model's row, the general row, the model object name.

MAX_NAME_LEN = 100


def check_display_name(name):
    name = (name or "").strip()
    if not 1 <= len(name) <= MAX_NAME_LEN:
        raise UsageError(f"name must be 1-{MAX_NAME_LEN} characters")
    return name


def check_model(conn, model):
    if model and conn.execute("SELECT 1 FROM meter_models WHERE model = %s", (model,)).fetchone() is None:
        raise NotFound(f"no model {model}")


def names_map(conn, model=""):
    """Every named code for this model ('' = general names only): {obis: name}."""
    rows = conn.execute(
        """SELECT obis, name FROM model_objects WHERE model = %s AND name <> ''
           UNION ALL SELECT obis, name FROM obis_names WHERE model = ''
           UNION ALL SELECT obis, name FROM obis_names WHERE model = %s AND model <> ''""",
        (model, model)).fetchall()
    return dict(rows)    # later rows win: model row > general row > model object name


def names_list(conn, model="", search=None):
    """Rows for the names page: obis, name, source (model / standard / edited / custom /
    object), std_name, updated_at; sorted by code."""
    rows = conn.execute(
        """SELECT obis, name, CASE WHEN model <> '' THEN 'model'
                                   WHEN std_name IS NULL THEN 'custom'
                                   WHEN name = std_name THEN 'standard' ELSE 'edited' END,
                  std_name, updated_at, 1 AS p
           FROM obis_names WHERE model IN ('', %s)
           UNION ALL
           SELECT obis, name, 'object', NULL, NULL, 2 FROM model_objects WHERE model = %s AND name <> ''""",
        (model, model)).fetchall()
    best = {}
    for obis, name, source, std, upd, p in rows:
        cur = best.get(obis)
        if cur is None or (p, source != "model") < (cur["p"], cur["source"] != "model"):
            best[obis] = {"obis": obis, "name": name, "source": source, "std_name": std,
                          "updated_at": upd, "p": p}
    out = sorted(best.values(), key=lambda r: obis_key(r["obis"]))
    if search:
        t = search.lower()
        out = [r for r in out if t in r["obis"] or t in r["name"].lower()]
    for r in out:
        del r["p"]
    return out


def set_name(conn, obis, name, model=""):
    check_obis(obis)
    name = check_display_name(name)
    check_model(conn, model)
    conn.execute("""INSERT INTO obis_names (obis, model, name) VALUES (%s, %s, %s)
                    ON CONFLICT (obis, model) DO UPDATE SET name = EXCLUDED.name, updated_at = now()""",
                 (obis, model or "", name))
    return name


def unset_name(conn, obis, model=""):
    """A general row with an IS 15959 name goes back to it ('reset'); any other row is
    removed ('removed')."""
    check_obis(obis)
    check_model(conn, model)
    row = conn.execute("SELECT std_name FROM obis_names WHERE obis = %s AND model = %s",
                       (obis, model or "")).fetchone()
    if row is None:
        raise NotFound(f"no name for {obis}" + (f" in model {model}" if model else ""))
    if not model and row[0] is not None:
        conn.execute("""UPDATE obis_names SET name = std_name, updated_at = now()
                        WHERE obis = %s AND model = ''""", (obis,))
        return "reset"
    conn.execute("DELETE FROM obis_names WHERE obis = %s AND model = %s", (obis, model or ""))
    return "removed"


def names_of_keys(conn, meter_id, keys):
    """{key: resolved name or None} for codes / "code:attr" keys of this meter's model."""
    if not keys:
        return {}
    rows = conn.execute("""SELECT k, obis_name(k, m.model) FROM unnest(%s::text[]) k,
                           meters m WHERE m.meter_id = %s""", (list(keys), meter_id)).fetchall()
    return dict(rows)


def unnamed_keys(conn, meter_id):
    """The meter's stored codes (readings, profiles, billing, logs, name plate) with no
    name: [{key, source}], sorted by code."""
    rows = conn.execute(
        """WITH k AS (
             SELECT DISTINCT obis AS key, 'readings' AS source FROM readings WHERE meter_id = %(m)s
             UNION SELECT DISTINCT jsonb_object_keys(vals), profile_obis FROM
               (SELECT DISTINCT ON (profile_obis) profile_obis, vals FROM load_profile
                WHERE meter_id = %(m)s ORDER BY profile_obis, ts DESC) lp
             UNION SELECT DISTINCT jsonb_object_keys(vals), profile_obis FROM billing_current WHERE meter_id = %(m)s
             UNION SELECT DISTINCT jsonb_object_keys(vals), log_obis FROM
               (SELECT DISTINCT ON (log_obis) log_obis, vals FROM meter_log
                WHERE meter_id = %(m)s ORDER BY log_obis, ts DESC) ml
             UNION SELECT jsonb_object_keys(vals), 'nameplate' FROM meter_nameplate WHERE meter_id = %(m)s)
           SELECT k.key, string_agg(DISTINCT k.source, ', ') FROM k, meters m
           WHERE m.meter_id = %(m)s AND obis_name(k.key, m.model) IS NULL
           GROUP BY k.key""", {"m": meter_id}).fetchall()
    rows.sort(key=lambda r: (obis_key(r[0].split(":")[0]), r[0]))
    return [{"key": k, "source": src} for k, src in rows]


def cmd_names(conn, a):
    if a.unnamed:
        mid = meter_id_of(conn, a.unnamed)
        rows = unnamed_keys(conn, mid)
        table([(r["key"], r["source"]) for r in rows], ["obis", "stored_in"])
        return
    check_model(conn, a.model)
    rows = names_list(conn, a.model or "", a.search)
    table([(r["obis"], r["name"], r["source"], r["std_name"] if r["source"] == "edited" else "")
           for r in rows], ["obis", "name", "source", "standard_name"])


def cmd_set_name(conn, a):
    name = set_name(conn, a.obis, a.name, a.model or "")
    print(f"{a.obis}" + (f" (model {a.model})" if a.model else "") + f": {name}")


def cmd_unset_name(conn, a):
    what = unset_name(conn, a.obis, a.model or "")
    print(f"{a.obis}" + (f" (model {a.model})" if a.model else "") + f": name {what}")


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
    n = export_devices(conn, a.out)
    print(f"{n} enabled devices written to {a.out}")


def cmd_add_token(conn, a):
    check_name(a.name, "token")
    if conn.execute("SELECT 1 FROM api_tokens WHERE name = %s", (a.name,)).fetchone():
        raise Conflict(f"token {a.name} exists (revoke it and add one with another name)")
    if conn.execute("SELECT 1 FROM users WHERE username = %s", (a.name.lower(),)).fetchone():
        raise Conflict(f"a user is named {a.name}: pick another token name")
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
        raise NotFound(f"no active token {a.name}")
    print(f"token {a.name} revoked")


def list_tokens(conn):
    rows = conn.execute(
        """SELECT name, role, created_by, to_char(created_at, 'YYYY-MM-DD HH24:MI'),
                  to_char(expires_at, 'YYYY-MM-DD HH24:MI'), to_char(last_used_at, 'YYYY-MM-DD HH24:MI'),
                  CASE WHEN revoked_at IS NOT NULL THEN 'revoked'
                       WHEN expires_at <= now() THEN 'expired' ELSE 'active' END
           FROM api_tokens ORDER BY name""").fetchall()
    table(rows, ["token", "role", "created_by", "created", "expires", "last_used", "state"])


def read_password(a, prompt="Password"):
    """--password-stdin: one line from standard input; else typed twice (not echoed)."""
    if a.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    pw = getpass.getpass(f"{prompt}: ")
    if getpass.getpass(f"{prompt} again: ") != pw:
        raise UsageError("the two passwords differ")
    return pw


def cmd_add_user(conn, a):
    pw = read_password(a)
    add_user(conn, a.username, a.role, pw, a.display_name, os_user(), a.must_change)
    print(f"user {norm_username(a.username)} ({a.role}) added"
          + (": must choose a new password at the first sign-in" if a.must_change else ""))


def cmd_set_user(conn, a):
    n = update_user(conn, a.username, role=a.role,
                    display_name=KEEP if a.display_name is None else a.display_name,
                    enabled=None if a.state is None else a.state == "enabled", unlock=a.unlock)
    print(f"user {norm_username(a.username)} updated" + (f", {n} session(s) ended" if n else ""))


def cmd_set_password(conn, a):
    pw = read_password(a, "New password")
    n = update_user(conn, a.username, password=pw, must_change=a.must_change)
    print(f"password of {norm_username(a.username)} set" + (f", {n} session(s) ended" if n else "")
          + (": must choose a new one at the next sign-in" if a.must_change else ""))


def cmd_revoke_sessions(conn, a):
    user_id = user_row(conn, a.username)[0]
    print(f"{revoke_sessions(conn, user_id)} session(s) of {norm_username(a.username)} ended")


def list_users(conn):
    rows = conn.execute(
        """SELECT u.username, u.role, u.display_name,
                  CASE WHEN u.disabled_at IS NOT NULL THEN 'disabled'
                       WHEN u.locked_until > now() THEN 'locked'
                       WHEN u.must_change_password THEN 'must change password' ELSE 'active' END,
                  to_char(u.last_login_at, 'YYYY-MM-DD HH24:MI'),
                  (SELECT count(*) FROM user_sessions s WHERE s.user_id = u.user_id AND s.revoked_at IS NULL
                     AND s.expires_at > now() AND s.last_seen_at > now() - %s * interval '1 hour'),
                  u.created_by, to_char(u.created_at, 'YYYY-MM-DD HH24:MI')
           FROM users u ORDER BY u.username""", (SESSION_IDLE_HOURS,)).fetchall()
    table(rows, ["user", "role", "name", "state", "last_login", "sessions", "created_by", "created"])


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
AUDITED = {"init-db": None, "add-device": "id", "set-device": "id", "rename-device": "id","add-model": "name", "add-meter": "serial",
           "set-meter": "serial", "enqueue": "serial", "add-group": "name", "group-add": "name",
           "group-remove": "name", "add-schedule": "name", "set-schedule": "name", "delete-schedule": "name", "delete-group": "name",
           "trace": "serial", "import-devices": "file", "export-devices": "out", "add-token": "name",
           "revoke-token": "name", "learn-model": "name", "set-object": "model",
           "set-model": "name", "forget-layout": "serial", "ack": "serial", "set-name": "obis",
           "unset-name": "obis",
           "add-user": "username", "set-user": "username", "set-password": "username",
           "revoke-sessions": "username"}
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
    s.add_argument("--notes")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="enabled", action="store_const", const=True)
    g.add_argument("--disable", dest="enabled", action="store_const", const=False)

    s = sub.add_parser("rename-device"); s.set_defaults(fn=cmd_rename_device)
    s.add_argument("id"); s.add_argument("new_id")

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
                                      "tokens", "users"])
    s.add_argument("--model")
    s.add_argument("--meter", help="jobs: meter serial"); s.add_argument("--status", help="jobs: status")
    s.add_argument("--limit", type=int, default=50, help="jobs: rows (default 50)")

    s = sub.add_parser("enqueue"); s.set_defaults(fn=cmd_enqueue)
    s.add_argument("serial"); s.add_argument("kind", choices=["instant", "profile", "clock", "objects", "events",
                                                               "nameplate", "tariff"])
    s.add_argument("--from", dest="start", help="profile range start, ISO time (default: last stored row)")
    s.add_argument("--to", dest="end", help="profile range end, ISO time (default: now)")
    s.add_argument("--profile", dest="profiles", action="append", metavar="OBIS",
                   help="read only this profile / event log (repeat for more; default: all of the model's)")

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
    s.add_argument("--tod-zones", choices=TOD_ZONES,
                   help="a day profile switch's zone: its script selector (IS 15959) or its position (AVON)")

    s = sub.add_parser("forget-layout"); s.set_defaults(fn=cmd_forget_layout)
    s.add_argument("serial")

    s = sub.add_parser("nameplate"); s.set_defaults(fn=cmd_nameplate)
    s.add_argument("serial")

    s = sub.add_parser("tariff"); s.set_defaults(fn=cmd_tariff)
    s.add_argument("serial"); s.add_argument("--date", help="this day's zones (YYYY-MM-DD, default today)")

    s = sub.add_parser("readings"); s.set_defaults(fn=cmd_readings)
    s.add_argument("serial")

    s = sub.add_parser("names"); s.set_defaults(fn=cmd_names)
    s.add_argument("--model", help="with this model's own names and object names")
    s.add_argument("--search", metavar="T", help="code or name containing T")
    s.add_argument("--unnamed", metavar="SERIAL", help="the meter's stored codes that have no name")

    s = sub.add_parser("set-name"); s.set_defaults(fn=cmd_set_name)
    s.add_argument("obis"); s.add_argument("name")
    s.add_argument("--model", help="only for this model (default: all models)")

    s = sub.add_parser("unset-name"); s.set_defaults(fn=cmd_unset_name)
    s.add_argument("obis")
    s.add_argument("--model", help="the model's own name (default: the general name)")

    s = sub.add_parser("add-group"); s.set_defaults(fn=cmd_add_group)
    s.add_argument("name"); s.add_argument("--description")
    for name in ("group-add", "group-remove"):
        s = sub.add_parser(name); s.set_defaults(fn=cmd_group_members)
        s.add_argument("name"); s.add_argument("serials", nargs="+", metavar="SERIAL")

    for name, fn in (("add-schedule", cmd_add_schedule), ("set-schedule", cmd_set_schedule)):
        s = sub.add_parser(name); s.set_defaults(fn=fn)
        s.add_argument("name")
        s.add_argument("--kind", choices=list(SCHEDULE_KINDS), required=(name == "add-schedule"))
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

    s = sub.add_parser("delete-group"); s.set_defaults(fn=cmd_delete_group)
    s.add_argument("name")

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

    s = sub.add_parser("meter-log"); s.set_defaults(fn=cmd_meter_log)
    s.add_argument("serial"); s.add_argument("--log", metavar="OBIS", help="one event log, e.g. 0.0.99.98.2.255")
    s.add_argument("--limit", type=int, default=50, help="rows (default 50)")

    s = sub.add_parser("events"); s.set_defaults(fn=cmd_events)
    s.add_argument("serial", nargs="?"); s.add_argument("--kind")
    s.add_argument("--severity", choices=["info", "warning", "error"])
    s.add_argument("--unacked", action="store_true", help="open errors and warnings only (not acknowledged)")
    s.add_argument("--limit", type=int, default=50, help="rows (default 50)")

    s = sub.add_parser("ack"); s.set_defaults(fn=cmd_ack)
    s.add_argument("serial", nargs="?")
    s.add_argument("--id", dest="ids", type=int, action="append", metavar="EVENT_ID",
                   help="acknowledge this event (repeat for more; ids from `events`)")
    s.add_argument("--kind"); s.add_argument("--severity", choices=["warning", "error"])
    s.add_argument("--group", help="events of this group's meters")
    s.add_argument("--from", dest="start", help="events at or after this ISO time")
    s.add_argument("--to", dest="end", help="events before this ISO time (default: now)")
    s.add_argument("--all", action="store_true", help="every open event (no filter)")
    s.add_argument("--note", help=f"why (at most {ACK_NOTE_MAX} characters)")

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

    s = sub.add_parser("add-user"); s.set_defaults(fn=cmd_add_user)
    s.add_argument("username"); s.add_argument("--role", choices=ROLES, required=True)
    s.add_argument("--display-name", help="the person's name, shown in the page header")
    s.add_argument("--must-change", action="store_true", help="must choose a new password at the first sign-in")
    s.add_argument("--password-stdin", action="store_true", help="read the password from standard input (one line)")
    s = sub.add_parser("set-user"); s.set_defaults(fn=cmd_set_user)
    s.add_argument("username"); s.add_argument("--role", choices=ROLES)
    s.add_argument("--display-name", help="empty: none")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--enable", dest="state", action="store_const", const="enabled")
    g.add_argument("--disable", dest="state", action="store_const", const="disabled",
                   help="cannot sign in any more (sessions end); the account and its audit trail stay")
    s.add_argument("--unlock", action="store_true", help="clear a lock after too many wrong passwords")
    s = sub.add_parser("set-password"); s.set_defaults(fn=cmd_set_password)
    s.add_argument("username")
    s.add_argument("--must-change", action="store_true", help="must choose a new password at the next sign-in")
    s.add_argument("--password-stdin", action="store_true", help="read the password from standard input (one line)")
    s = sub.add_parser("revoke-sessions"); s.set_defaults(fn=cmd_revoke_sessions)
    s.add_argument("username")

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
