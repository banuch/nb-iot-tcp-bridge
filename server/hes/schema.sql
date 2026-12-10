-- =============================================================================
--  HES database schema (PostgreSQL 14+, TimescaleDB optional)
--
--  Idempotent: safe to run again (python hes/hes_cli.py init-db).
--  Values are stored in the units the meter reports (e.g. Wh, W) together
--  with the unit; conversion to kWh / kW happens at display / export time.
--  Secrets (board HMAC secret, LLS password) are stored as plain text: keep
--  the database local and its role password-protected. HLS keys go to a key
--  store in a later phase.
-- =============================================================================

CREATE TABLE IF NOT EXISTS schema_meta (
  key   text PRIMARY KEY,
  value text NOT NULL
);

-- NB-IoT bridge boards that dial in to the broker
CREATE TABLE IF NOT EXISTS devices (
  device_id  text PRIMARY KEY CHECK (device_id ~ '^[A-Za-z0-9_.:-]{1,64}$'),
  secret     text NOT NULL CHECK (length(secret) >= 8),
  local_port integer UNIQUE CHECK (local_port BETWEEN 1024 AND 65535),  -- optional legacy port
  enabled    boolean NOT NULL DEFAULT true,
  notes      text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Meter models and the objects read from each (replaces obis_list.json)
CREATE TABLE IF NOT EXISTS meter_models (
  model        text PRIMARY KEY,
  manufacturer text NOT NULL DEFAULT '',
  description  text NOT NULL DEFAULT '',
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS model_objects (
  model    text NOT NULL REFERENCES meter_models ON DELETE CASCADE,
  obis     text NOT NULL CHECK (obis ~ '^[0-9]{1,3}(\.[0-9]{1,3}){5}$'),
  class_id smallint NOT NULL,
  name     text NOT NULL DEFAULT '',
  -- which job reads it: instant (registers/data), profile (class 7), clock (class 8)
  read_group text NOT NULL CHECK (read_group IN ('instant', 'profile', 'clock')),
  enabled  boolean NOT NULL DEFAULT true,
  sort     integer NOT NULL DEFAULT 0,
  PRIMARY KEY (model, obis)
);

CREATE TABLE IF NOT EXISTS meters (
  meter_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  serial       text NOT NULL UNIQUE,
  model        text NOT NULL REFERENCES meter_models,
  device_id    text UNIQUE REFERENCES devices ON DELETE SET NULL,  -- one meter per board
  client_sap   smallint NOT NULL DEFAULT 32,
  server_addr  integer  NOT NULL DEFAULT 1,
  auth         text NOT NULL DEFAULT 'low' CHECK (auth IN ('none', 'low')),
  password     text NOT NULL DEFAULT '',
  enabled      boolean NOT NULL DEFAULT true,
  location     text NOT NULL DEFAULT '',
  installed_at date,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

-- One row per object per read (instantaneous values, registers, data)
CREATE TABLE IF NOT EXISTS readings (
  ts         timestamptz NOT NULL,             -- server time of the read
  meter_id   bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  obis       text NOT NULL,
  value      double precision,                 -- numeric value, scaled
  value_text text,                             -- non-numeric value (serial, octet string)
  unit       text,                             -- as reported by the meter (Wh, W, V, A ...)
  PRIMARY KEY (meter_id, obis, ts)
);

-- One row per profile capture period; channels as {"<obis>": value}
CREATE TABLE IF NOT EXISTS load_profile (
  ts           timestamptz NOT NULL,           -- capture time from the meter
  meter_id     bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  profile_obis text NOT NULL,                  -- e.g. 1.0.99.1.0.255 block load profile
  vals         jsonb NOT NULL,
  units        jsonb NOT NULL DEFAULT '{}',    -- {"<obis>": "Wh", ...}
  received_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, profile_obis, ts)
);

CREATE TABLE IF NOT EXISTS clock_checks (
  ts         timestamptz NOT NULL,             -- server time
  meter_id   bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  meter_time timestamptz,
  drift_s    double precision,                 -- meter - server, seconds
  PRIMARY KEY (meter_id, ts)
);

-- Work queue for DLMS workers (claimed with FOR UPDATE SKIP LOCKED)
CREATE TABLE IF NOT EXISTS jobs (
  job_id       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  meter_id     bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  kind         text NOT NULL CHECK (kind IN ('instant', 'profile', 'clock', 'objects')),
  params       jsonb NOT NULL DEFAULT '{}',
  status       text NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
  priority     smallint NOT NULL DEFAULT 0,
  due_at       timestamptz NOT NULL DEFAULT now(),
  attempts     smallint NOT NULL DEFAULT 0,
  max_attempts smallint NOT NULL DEFAULT 5,
  locked_by    text,
  started_at   timestamptz,
  finished_at  timestamptz,
  error        text,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (priority DESC, due_at) WHERE status = 'queued';
-- at most one open job of each kind per meter
CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_open ON jobs (meter_id, kind) WHERE status IN ('queued', 'running');

CREATE INDEX IF NOT EXISTS readings_ts ON readings (ts DESC);

-- TimescaleDB hypertables when the extension is installed and preloaded;
-- plain tables otherwise (fine for a pilot, can be converted later).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb') THEN
    BEGIN
      CREATE EXTENSION IF NOT EXISTS timescaledb;
      PERFORM create_hypertable('readings', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
      PERFORM create_hypertable('load_profile', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
      PERFORM create_hypertable('clock_checks', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
      INSERT INTO schema_meta VALUES ('timescaledb', 'on')
        ON CONFLICT (key) DO UPDATE SET value = 'on';
    EXCEPTION WHEN OTHERS THEN
      RAISE NOTICE 'timescaledb not usable (%), using plain tables', SQLERRM;
      INSERT INTO schema_meta VALUES ('timescaledb', 'off')
        ON CONFLICT (key) DO UPDATE SET value = 'off';
    END;
  ELSE
    INSERT INTO schema_meta VALUES ('timescaledb', 'off')
      ON CONFLICT (key) DO UPDATE SET value = 'off';
  END IF;
END $$;

-- ---- v2: job results, last-done lookup for the scheduler ----------------------
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS result jsonb;   -- objects read / failed, rows, duration, drift
CREATE INDEX IF NOT EXISTS jobs_last_finished ON jobs (meter_id, kind, finished_at DESC) WHERE finished_at IS NOT NULL;

-- ---- v3: meter status snapshot, meter event log, job provenance ---------------
-- Snapshot kept current by the HES service, so "which meters are failing?" needs
-- no scan of jobs. online: from the broker (NULL = unknown / no board).
ALTER TABLE meters ADD COLUMN IF NOT EXISTS online boolean;
ALTER TABLE meters ADD COLUMN IF NOT EXISTS last_seen_at timestamptz;   -- board last seen online
ALTER TABLE meters ADD COLUMN IF NOT EXISTS read_status text NOT NULL DEFAULT 'never'
  CHECK (read_status IN ('never', 'ok', 'partial', 'error'));            -- outcome of the last visit
ALTER TABLE meters ADD COLUMN IF NOT EXISTS last_read_at timestamptz;   -- last job done
ALTER TABLE meters ADD COLUMN IF NOT EXISTS last_error_at timestamptz;
ALTER TABLE meters ADD COLUMN IF NOT EXISTS last_error text;

-- Problems and notable changes per meter (not every successful read: jobs has those).
CREATE TABLE IF NOT EXISTS meter_events (
  ts       timestamptz NOT NULL DEFAULT now(),
  meter_id bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  kind     text NOT NULL,      -- read_partial, link_error, busy, association_failed, job_failed,
                               -- job_requeued, clock_drift, online, offline
  severity text NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warning', 'error')),
  message  text NOT NULL DEFAULT '',
  job_id   bigint,             -- no FK: finished jobs are pruned sooner than events
  data     jsonb
);
CREATE INDEX IF NOT EXISTS meter_events_meter ON meter_events (meter_id, ts DESC);
CREATE INDEX IF NOT EXISTS meter_events_ts ON meter_events (ts DESC);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_meta WHERE key = 'timescaledb' AND value = 'on') THEN
    PERFORM create_hypertable('meter_events', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
  END IF;
END $$;

-- Who / what created a job. batch_id: one scheduler pass. Older rows: 'unknown'.
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source text NOT NULL DEFAULT 'unknown'
  CHECK (source IN ('schedule', 'cli', 'api', 'unknown'));
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS batch_id uuid;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS requested_by text;
CREATE INDEX IF NOT EXISTS jobs_finished ON jobs (finished_at) WHERE finished_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_batch ON jobs (batch_id) WHERE batch_id IS NOT NULL;

-- ---- v4: meter groups and schedules as data -----------------------------------
CREATE TABLE IF NOT EXISTS meter_groups (
  group_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name        text NOT NULL UNIQUE CHECK (name ~ '^[A-Za-z0-9_.:-]{1,64}$'),
  description text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS meter_group_members (
  group_id bigint NOT NULL REFERENCES meter_groups ON DELETE CASCADE,
  meter_id bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  PRIMARY KEY (group_id, meter_id)
);
CREATE INDEX IF NOT EXISTS meter_group_members_meter ON meter_group_members (meter_id);

-- Two timing modes:
--   at IS NULL : due when the meter's last job of this kind finished more than `every` ago
--   at set     : fixed slots at `at`, `at + every`, ... in the meters' time zone, each meter
--                at its own fixed offset within `spread`; due once the slot has passed and
--                no job of this kind was created since.
-- "Already done" is per meter and job kind, whatever created the job, so overlapping
-- schedules never read a meter twice. Target: group_id, meter_id or neither (all meters).
CREATE TABLE IF NOT EXISTS schedules (
  schedule_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name        text NOT NULL UNIQUE CHECK (name ~ '^[A-Za-z0-9_.:-]{1,64}$'),
  kind        text NOT NULL CHECK (kind IN ('instant', 'profile', 'clock')),
  every       interval NOT NULL CHECK (every >= interval '1 minute'
                                       AND date_part('month', every) = 0 AND date_part('year', every) = 0),
  at          time,
  spread      interval NOT NULL DEFAULT interval '0',
  group_id    bigint REFERENCES meter_groups,           -- no cascade: a group in use cannot go
  meter_id    bigint REFERENCES meters,
  params      jsonb NOT NULL DEFAULT '{}',
  priority    smallint NOT NULL DEFAULT 0,
  enabled     boolean NOT NULL DEFAULT true,
  last_run_at timestamptz,                               -- last pass that created jobs
  last_jobs   integer,                                   -- jobs created by that pass
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  CHECK (num_nonnulls(group_id, meter_id) <= 1),
  CHECK (spread >= interval '0' AND spread < every),
  CHECK (at IS NOT NULL OR spread = interval '0')
);

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS schedule_id bigint REFERENCES schedules ON DELETE SET NULL;

-- Default schedules = the rules hes_service used to have built in. Seeded once: an
-- operator who deletes them does not get them back from the next init-db.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'schedules_seeded') THEN
    INSERT INTO schedules (name, kind, every, at, spread) VALUES
      ('instant-4h',    'instant', interval '4 hours', NULL,         interval '0'),
      ('profile-daily', 'profile', interval '1 day',   time '00:30', interval '3 hours')
    ON CONFLICT (name) DO NOTHING;
    INSERT INTO schema_meta VALUES ('schedules_seeded', 'yes');
  END IF;
END $$;

-- ---- v5: communication trace per meter ---------------------------------------
-- While trace_until is in the future the service stores every frame of the meter's
-- sessions (hes_cli.py trace SERIAL --hours 2). The LLS password is masked with '*'
-- in stored frames, so their HDLC checksum no longer matches.
ALTER TABLE meters ADD COLUMN IF NOT EXISTS trace_until timestamptz;

CREATE TABLE IF NOT EXISTS meter_traces (
  ts       timestamptz NOT NULL,
  meter_id bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  visit_id uuid NOT NULL,      -- one DLMS session
  job_id   bigint,             -- job running then; NULL during association / clock check
  seq      integer NOT NULL,   -- order within the visit
  dir      text NOT NULL CHECK (dir IN ('tx', 'rx', 'echo')),
  frame    bytea NOT NULL
);
CREATE INDEX IF NOT EXISTS meter_traces_meter ON meter_traces (meter_id, ts DESC);
CREATE INDEX IF NOT EXISTS meter_traces_visit ON meter_traces (visit_id, seq);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_meta WHERE key = 'timescaledb' AND value = 'on') THEN
    PERFORM create_hypertable('meter_traces', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
  END IF;
END $$;

-- ---- v6: API tokens and audit log --------------------------------------------
-- Tokens for hes_api.py, created with hes_cli.py add-token (shown once). Only the
-- SHA-256 of the token is stored: it is 32 random bytes, so a slow hash adds nothing.
-- Roles: viewer reads; operator also queues reads and traces; admin also reads the audit log.
CREATE TABLE IF NOT EXISTS api_tokens (
  token_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name         text NOT NULL UNIQUE CHECK (name ~ '^[A-Za-z0-9_.:-]{1,64}$'),
  role         text NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
  token_hash   bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
  created_by   text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz,
  last_used_at timestamptz,
  revoked_at   timestamptz
);

-- Changes made by people (CLI and API), not by the service: the service's own
-- record is jobs and meter_events. ok = false: the API refused the request.
CREATE TABLE IF NOT EXISTS audit_log (
  ts      timestamptz NOT NULL DEFAULT now(),
  actor   text NOT NULL,                -- OS user (cli), token or user name (api)
  source  text NOT NULL CHECK (source IN ('cli', 'api')),
  action  text NOT NULL,                -- CLI command or API action, e.g. enqueue, trace
  target  text,                         -- meter serial, group, schedule, device, token
  details jsonb,
  ok      boolean NOT NULL DEFAULT true
);
CREATE INDEX IF NOT EXISTS audit_log_ts ON audit_log (ts DESC);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM schema_meta WHERE key = 'timescaledb' AND value = 'on') THEN
    PERFORM create_hypertable('audit_log', 'ts', if_not_exists => TRUE, migrate_data => TRUE);
  END IF;
END $$;

-- ---- v7: object list per meter (learn a model from the meter) ----------------
-- What the meter's association object list (0.0.40.0.0.255) holds, from the last
-- 'objects' job; replaced as a whole each time. All classes are kept, readable or
-- not: hes_cli.py learn-model builds a model from the readable ones.
CREATE TABLE IF NOT EXISTS meter_objects (
  meter_id    bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  obis        text NOT NULL,
  class_id    smallint NOT NULL,
  version     smallint NOT NULL DEFAULT 0,
  description text NOT NULL DEFAULT '',
  seen_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, obis)
);
ALTER TABLE meters ADD COLUMN IF NOT EXISTS objects_read_at timestamptz;

-- ---- v8: instant values through the instantaneous profile ----------------------
-- With instant_profile set, an instant job reads that profile (IS 15959: 1.0.94.91.0.255)
-- in one go instead of each register; scaler_profile (1.0.94.91.3.255) gives the
-- scalers and units of all its columns in one read.
ALTER TABLE meter_models ADD COLUMN IF NOT EXISTS instant_profile text
  CHECK (instant_profile ~ '^[0-9]{1,3}(\.[0-9]{1,3}){5}$');
ALTER TABLE meter_models ADD COLUMN IF NOT EXISTS scaler_profile text
  CHECK (scaler_profile ~ '^[0-9]{1,3}(\.[0-9]{1,3}){5}$');

-- Per-meter caches of what rarely changes, so a read skips those round trips. Per meter,
-- not per model: firmware can differ. Re-read after --layout-max-age-days and dropped by
-- an objects job or hes_cli.py forget-layout.
CREATE TABLE IF NOT EXISTS meter_profile_columns (
  meter_id     bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  profile_obis text NOT NULL,
  columns      jsonb NOT NULL,           -- [{"obis": ..., "class_id": 3, "attr": 2}, ...]
  read_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, profile_obis)
);
CREATE TABLE IF NOT EXISTS meter_scalers (
  meter_id bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  obis     text NOT NULL,
  scaler   double precision NOT NULL,    -- multiplier, e.g. 0.01 for scaler -2
  unit     smallint NOT NULL,            -- DLMS unit enumeration (255 = none)
  read_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, obis)
);

-- ---- v9: network time next to meter time ---------------------------------------
-- load_profile.ts is the meter's own capture time (its clock, the billing record) and
-- stays the key. ts_net is the same instant in network (server, NTP) time:
-- ts - drift_s, drift_s = meter clock - server time from a clock check. time_src says
-- where drift_s came from: session (clock read in the same session), earlier (that read
-- failed: last check of the 24 h before), jump (the offset changed between two checks,
-- so rows captured in between are uncertain), backfill (rows stored before v9: the
-- check nearest to when they were received), none (no check: ts_net = ts).
ALTER TABLE load_profile ADD COLUMN IF NOT EXISTS ts_net timestamptz;
ALTER TABLE load_profile ADD COLUMN IF NOT EXISTS drift_s double precision;
ALTER TABLE load_profile ADD COLUMN IF NOT EXISTS time_src text
  CHECK (time_src IN ('session', 'earlier', 'jump', 'backfill', 'none'));
CREATE INDEX IF NOT EXISTS load_profile_net ON load_profile (meter_id, ts_net);
CREATE INDEX IF NOT EXISTS clock_checks_meter ON clock_checks (meter_id, ts DESC);
UPDATE load_profile l SET drift_s = c.d, ts_net = l.ts - make_interval(secs => c.d), time_src = 'backfill'
FROM (SELECT x.meter_id, x.profile_obis, x.ts,
             (SELECT cc.drift_s FROM clock_checks cc
              WHERE cc.meter_id = x.meter_id AND cc.drift_s IS NOT NULL
                AND cc.ts BETWEEN x.received_at - interval '24 hours' AND x.received_at + interval '24 hours'
              ORDER BY abs(extract(epoch FROM cc.ts - x.received_at)) LIMIT 1) AS d
      FROM load_profile x WHERE x.ts_net IS NULL) c
WHERE l.ts_net IS NULL AND c.d IS NOT NULL
  AND l.meter_id = c.meter_id AND l.profile_obis = c.profile_obis AND l.ts = c.ts;
UPDATE load_profile SET ts_net = ts, time_src = 'none' WHERE ts_net IS NULL;

-- ---- v10: billing and daily profiles ----------------------------------------------
-- Daily (1.0.99.2.0.255) and billing (1.0.98.1.0.255) profile rows go to load_profile
-- like the block load. A billing profile's time column is the billing date register
-- (0.0.0.1.2.255); read up to now it also returns the open period's running values,
-- stamped with the meter's current time: that row is kept here (one per meter and
-- profile, replaced on each read), not in load_profile.
CREATE TABLE IF NOT EXISTS billing_current (
  meter_id     bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  profile_obis text NOT NULL,
  ts           timestamptz NOT NULL,           -- meter time of the snapshot
  ts_net       timestamptz NOT NULL,
  vals         jsonb NOT NULL,
  units        jsonb NOT NULL DEFAULT '{}',
  received_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, profile_obis)
);

-- ---- v11: the meter's own event logs ----------------------------------------------
-- IS 15959 event logs (0.0.99.98.0..6.255: voltage, current, power, transaction, other,
-- non-roll-over, control) are read whole by 'events' jobs (the AVON meter ignores the
-- dates of a range read) into meter_log; rows already stored are skipped. meter_events
-- keeps the HES's own events; a new tamper / supply event raises a meter_alarm there.
-- v13 adds 'nameplate' (name plate and configuration reads), v15 'tariff' (time-of-day
-- calendar and action schedules)
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check
  CHECK (kind IN ('instant', 'profile', 'clock', 'objects', 'events', 'nameplate', 'tariff'));
ALTER TABLE schedules DROP CONSTRAINT IF EXISTS schedules_kind_check;
ALTER TABLE schedules ADD CONSTRAINT schedules_kind_check
  CHECK (kind IN ('instant', 'profile', 'clock', 'events', 'nameplate', 'tariff'));
ALTER TABLE model_objects DROP CONSTRAINT IF EXISTS model_objects_read_group_check;
ALTER TABLE model_objects ADD CONSTRAINT model_objects_read_group_check
  CHECK (read_group IN ('instant', 'profile', 'clock', 'events', 'nameplate', 'tariff'));
UPDATE model_objects SET read_group = 'events'
  WHERE class_id = 7 AND obis LIKE '0.0.99.98.%' AND read_group = 'profile';

CREATE TABLE IF NOT EXISTS meter_log (
  meter_id    bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  log_obis    text NOT NULL,                  -- 0.0.99.98.x.255
  ts          timestamptz NOT NULL,           -- meter time of the event
  code        integer NOT NULL,               -- event code (event_codes)
  ts_net      timestamptz NOT NULL,           -- network time (see load_profile)
  drift_s     real,
  time_src    text NOT NULL DEFAULT 'none',
  vals        jsonb NOT NULL DEFAULT '{}',    -- values the meter captured with the event
  units       jsonb NOT NULL DEFAULT '{}',
  received_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (meter_id, log_obis, ts, code)
);
CREATE INDEX IF NOT EXISTS meter_log_meter_ts ON meter_log (meter_id, ts DESC);
CREATE INDEX IF NOT EXISTS meter_log_ts ON meter_log (ts DESC);
CREATE INDEX IF NOT EXISTS meter_log_code ON meter_log (code, ts DESC);

-- Event code names (IS 15959; a code missing here shows as "code N"). action: what the
-- code marks of a condition (occurred / restored; pair = the other code) or NULL for a
-- one-off. alarm: a newly read event with this code raises a meter_alarm event of this
-- severity (NULL: none). init-db only adds missing codes: edited rows are kept.
CREATE TABLE IF NOT EXISTS event_codes (
  code     integer PRIMARY KEY,
  category text NOT NULL CHECK (category IN ('voltage', 'current', 'power', 'transaction', 'other',
                                             'non_rollover', 'control')),
  name     text NOT NULL,
  action   text CHECK (action IN ('occurred', 'restored')),
  pair     integer,
  alarm    text CHECK (alarm IN ('info', 'warning', 'error'))
);
INSERT INTO event_codes (code, category, name, action, pair, alarm) VALUES
  (1, 'voltage', 'R-phase voltage missing', 'occurred', 2, 'warning'),
  (2, 'voltage', 'R-phase voltage missing', 'restored', 1, 'info'),
  (3, 'voltage', 'Y-phase voltage missing', 'occurred', 4, 'warning'),
  (4, 'voltage', 'Y-phase voltage missing', 'restored', 3, 'info'),
  (5, 'voltage', 'B-phase voltage missing', 'occurred', 6, 'warning'),
  (6, 'voltage', 'B-phase voltage missing', 'restored', 5, 'info'),
  (7, 'voltage', 'Over voltage', 'occurred', 8, 'info'),
  (8, 'voltage', 'Over voltage', 'restored', 7, NULL),
  (9, 'voltage', 'Low voltage', 'occurred', 10, 'info'),
  (10, 'voltage', 'Low voltage', 'restored', 9, NULL),
  (11, 'voltage', 'Voltage unbalance', 'occurred', 12, 'info'),
  (12, 'voltage', 'Voltage unbalance', 'restored', 11, NULL),
  (51, 'current', 'R-phase current reversed', 'occurred', 52, 'warning'),
  (52, 'current', 'R-phase current reversed', 'restored', 51, 'info'),
  (53, 'current', 'Y-phase current reversed', 'occurred', 54, 'warning'),
  (54, 'current', 'Y-phase current reversed', 'restored', 53, 'info'),
  (55, 'current', 'B-phase current reversed', 'occurred', 56, 'warning'),
  (56, 'current', 'B-phase current reversed', 'restored', 55, 'info'),
  (57, 'current', 'R-phase CT open', 'occurred', 58, 'warning'),
  (58, 'current', 'R-phase CT open', 'restored', 57, 'info'),
  (59, 'current', 'Y-phase CT open', 'occurred', 60, 'warning'),
  (60, 'current', 'Y-phase CT open', 'restored', 59, 'info'),
  (61, 'current', 'B-phase CT open', 'occurred', 62, 'warning'),
  (62, 'current', 'B-phase CT open', 'restored', 61, 'info'),
  (63, 'current', 'Current unbalance', 'occurred', 64, 'info'),
  (64, 'current', 'Current unbalance', 'restored', 63, NULL),
  (65, 'current', 'CT bypass', 'occurred', 66, 'warning'),
  (66, 'current', 'CT bypass', 'restored', 65, 'info'),
  (67, 'current', 'Over current', 'occurred', 68, 'info'),
  (68, 'current', 'Over current', 'restored', 67, NULL),
  (101, 'power', 'Power failure', 'occurred', 102, 'info'),
  (102, 'power', 'Power failure', 'restored', 101, 'info'),
  (151, 'transaction', 'Clock set', NULL, NULL, 'info'),
  (152, 'transaction', 'Demand integration period changed', NULL, NULL, 'info'),
  (153, 'transaction', 'Profile capture period changed', NULL, NULL, 'info'),
  (154, 'transaction', 'Billing date changed', NULL, NULL, 'info'),
  (155, 'transaction', 'Activity calendar (TOD zones) changed', NULL, NULL, 'info'),
  (157, 'transaction', 'New firmware activated', NULL, NULL, 'info'),
  (158, 'transaction', 'Load limit set', NULL, NULL, 'info'),
  (159, 'transaction', 'Load limit enabled', NULL, NULL, 'info'),
  (160, 'transaction', 'Load limit disabled', NULL, NULL, 'info'),
  (161, 'transaction', 'LLS secret changed', NULL, NULL, 'info'),
  (162, 'transaction', 'HLS key changed', NULL, NULL, 'info'),
  (166, 'transaction', 'MD reset', NULL, NULL, NULL),
  (201, 'other', 'Magnet', 'occurred', 202, 'warning'),
  (202, 'other', 'Magnet', 'restored', 201, 'info'),
  (203, 'other', 'Neutral disturbance', 'occurred', 204, 'warning'),
  (204, 'other', 'Neutral disturbance', 'restored', 203, 'info'),
  (205, 'other', 'Very low power factor', 'occurred', 206, 'info'),
  (206, 'other', 'Very low power factor', 'restored', 205, NULL),
  (251, 'non_rollover', 'Cover open', NULL, NULL, 'error'),
  (301, 'control', 'Load disconnected', NULL, NULL, 'info'),
  (302, 'control', 'Load connected', NULL, NULL, 'info')
ON CONFLICT (code) DO NOTHING;

-- The event logs are read every 6 hours (seeded once, like the v4 schedules).
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'events_schedule_seeded') THEN
    INSERT INTO schedules (name, kind, every, at, spread) VALUES
      ('events-6h', 'events', interval '6 hours', NULL, interval '0')
    ON CONFLICT (name) DO NOTHING;
    INSERT INTO schema_meta VALUES ('events_schedule_seeded', 'yes');
  END IF;
END $$;

-- ---- v12: alarm acknowledge ---------------------------------------------------------
-- event_id names one HES event (not unique-indexed: a hypertable needs ts in a unique
-- index; the sequence makes it unique). Error and warning events stay open until an
-- operator acknowledges them (acked_at / acked_by / ack_note); info events never need it.
-- Existing events get an id once and start open.
CREATE SEQUENCE IF NOT EXISTS meter_events_event_id_seq;
ALTER TABLE meter_events ADD COLUMN IF NOT EXISTS event_id bigint;
ALTER TABLE meter_events ADD COLUMN IF NOT EXISTS acked_at timestamptz;
ALTER TABLE meter_events ADD COLUMN IF NOT EXISTS acked_by text;
ALTER TABLE meter_events ADD COLUMN IF NOT EXISTS ack_note text;
UPDATE meter_events SET event_id = nextval('meter_events_event_id_seq') WHERE event_id IS NULL;
ALTER TABLE meter_events ALTER COLUMN event_id SET DEFAULT nextval('meter_events_event_id_seq');
ALTER TABLE meter_events ALTER COLUMN event_id SET NOT NULL;
ALTER SEQUENCE meter_events_event_id_seq OWNED BY meter_events.event_id;
CREATE INDEX IF NOT EXISTS meter_events_id ON meter_events (event_id);
CREATE INDEX IF NOT EXISTS meter_events_open ON meter_events (ts DESC)
  WHERE acked_at IS NULL AND severity IN ('warning', 'error');

-- ---- v13: name plate and configuration ----------------------------------------------
-- 'nameplate' jobs read who the meter is and how it is set up: the IS 15959 name plate
-- profile (0.0.94.91.10.255, one row) and the model's other 'nameplate' objects (CT / PT
-- ratio, demand and capture periods ...), once a day. meter_nameplate keeps the latest
-- values per meter (replaced on each read); a change is a 'nameplate_changed' event.
-- (the 'nameplate' kind and read group are in the v11 checks above: init-db runs every block
-- again, so each check lists every kind of the current schema)

CREATE TABLE IF NOT EXISTS meter_nameplate (
  meter_id   bigint PRIMARY KEY REFERENCES meters ON DELETE CASCADE,
  vals       jsonb NOT NULL DEFAULT '{}',     -- {"<obis>": value}
  units      jsonb NOT NULL DEFAULT '{}',
  read_at    timestamptz NOT NULL,
  changed_at timestamptz NOT NULL             -- when the values last differed from the read before
);

-- Once: the name plate profile and the configuration objects the meters reported in
-- their object list become 'nameplate' objects of their model (enabled), and a daily
-- schedule reads them. Later edits on the configuration page are kept.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'nameplate_seeded') THEN
    INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
    SELECT DISTINCT ON (m.model, o.obis) m.model, o.obis, o.class_id, n.name, 'nameplate', true, 200 + n.ord
    FROM meter_objects o JOIN meters m USING (meter_id)
    JOIN (VALUES ('0.0.94.91.10.255', 7, 'Name plate profile', 0),
                 ('0.0.96.1.1.255', 1, 'Manufacturer', 1),
                 ('0.0.96.1.2.255', 1, 'Device ID', 2),
                 ('0.0.96.1.3.255', 1, 'Hardware version', 3),
                 ('0.0.96.1.4.255', 1, 'Year of manufacture', 4),
                 ('1.0.0.2.0.255', 1, 'Meter firmware', 5),
                 ('0.0.94.91.9.255', 1, 'Meter type', 6),
                 ('0.0.94.91.11.255', 1, 'Meter category', 7),
                 ('0.0.94.91.12.255', 1, 'Current rating', 8),
                 ('0.0.42.0.0.255', 1, 'Logical device name', 9),
                 ('1.0.0.4.2.255', 1, 'CT ratio', 10),
                 ('1.0.0.4.3.255', 1, 'PT ratio', 11),
                 ('1.0.0.8.0.255', 1, 'Demand integration period', 12),
                 ('1.0.0.8.4.255', 1, 'Block load capture period', 13),
                 ('1.0.0.8.5.255', 1, 'Daily load capture period', 14),
                 ('0.0.0.1.1.255', 1, 'Available billing periods', 15))
         AS n (obis, class_id, name, ord) ON n.obis = o.obis AND (n.class_id = 7) = (o.class_id = 7)
    ORDER BY m.model, o.obis
    ON CONFLICT (model, obis) DO UPDATE SET read_group = 'nameplate', enabled = true;
    INSERT INTO schedules (name, kind, every, at, spread) VALUES
      ('nameplate-daily', 'nameplate', interval '1 day', time '01:00', interval '3 hours')
    ON CONFLICT (name) DO NOTHING;
    INSERT INTO schema_meta VALUES ('nameplate_seeded', 'yes');
  END IF;
END $$;

-- ---- v14: names for OBIS codes -------------------------------------------------------
-- One editable list of names for every code the HES stores (readings, profile and billing
-- columns, event-log values, name plate). model '' = any meter; a model's own row wins over
-- it. The page, the API and the CLI show: the model's name here, the general name here, the
-- model object's name, the bare code (obis_name()). init-db adds missing codes and keeps
-- edited names; std_name is the IS 15959 name an edited general row goes back to.
CREATE TABLE IF NOT EXISTS obis_names (
  obis       text NOT NULL CHECK (obis ~ '^[0-9]{1,3}(\.[0-9]{1,3}){5}$'),
  model      text NOT NULL DEFAULT '',
  name       text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
  std_name   text,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (obis, model)
);
-- IS 15959 names (from the AMR client firmware's obis_names.h; phases as R / Y / B)
INSERT INTO obis_names (obis, name, std_name)
SELECT obis, name, name FROM (VALUES
  ('0.0.0.1.0.255', 'Billing count'),
  ('0.0.0.1.1.255', 'Available billing periods'),
  ('0.0.0.1.2.255', 'Billing date'),
  ('0.0.1.0.0.255', 'Clock'),
  ('0.0.40.0.0.255', 'Current association'),
  ('0.0.40.0.1.255', 'Association PC'),
  ('0.0.40.0.2.255', 'Association MR'),
  ('0.0.40.0.3.255', 'Association US'),
  ('0.0.42.0.0.255', 'Logical device name'),
  ('0.0.22.0.0.255', 'HDLC setup'),
  ('0.0.43.0.0.255', 'Security setup'),
  ('0.0.43.1.0.255', 'Frame counter'),
  ('0.0.10.0.1.255', 'Billing script table'),
  ('0.0.10.0.100.255', 'Tariff script'),
  ('0.0.13.0.0.255', 'Activity calendar'),
  ('0.0.15.0.0.255', 'Single action schedule'),
  ('0.0.17.0.0.255', 'Limiter'),
  ('0.0.25.9.0.255', 'Push setup'),
  ('0.0.25.0.0.255', 'TCP/UDP setup'),
  ('0.0.25.1.0.255', 'IPv4 setup'),
  ('0.0.25.2.0.255', 'MAC address setup'),
  ('0.0.96.3.10.255', 'Disconnect control'),
  ('0.0.96.1.0.255', 'Meter serial number'),
  ('0.0.96.1.1.255', 'Manufacturer'),
  ('0.0.96.1.2.255', 'Device ID'),
  ('0.0.96.1.3.255', 'Hardware version'),
  ('0.0.96.1.4.255', 'Year of manufacture'),
  ('0.0.96.1.5.255', 'Firmware ID'),
  ('1.0.0.2.0.255', 'Meter firmware'),
  ('0.0.94.91.9.255', 'Meter type'),
  ('0.0.94.91.11.255', 'Meter category'),
  ('0.0.94.91.12.255', 'Current rating'),
  ('0.0.96.2.0.255', 'Programming count'),
  ('0.0.96.5.4.255', 'Status register'),
  ('0.0.96.7.0.255', 'Power failure count'),
  ('0.0.94.91.0.255', 'Tamper count'),
  ('0.0.94.91.8.255', 'Power-off duration'),
  ('0.0.94.91.14.255', 'Power-on duration'),
  ('0.0.96.11.0.255', 'Event code: voltage'),
  ('0.0.96.11.1.255', 'Event code: current'),
  ('0.0.96.11.2.255', 'Event code: power'),
  ('0.0.96.11.3.255', 'Event code: transaction'),
  ('0.0.96.11.4.255', 'Event code: other'),
  ('0.0.96.11.5.255', 'Event code: Non-roll'),
  ('0.0.96.11.6.255', 'Event code: control'),
  ('0.0.99.98.0.255', 'Event log: voltage'),
  ('0.0.99.98.1.255', 'Event log: current'),
  ('0.0.99.98.2.255', 'Event log: power'),
  ('0.0.99.98.3.255', 'Event log: transaction'),
  ('0.0.99.98.4.255', 'Event log: other'),
  ('0.0.99.98.5.255', 'Event log: Non-roll'),
  ('0.0.99.98.6.255', 'Event log: control'),
  ('1.0.0.4.2.255', 'CT ratio'),
  ('1.0.0.4.3.255', 'PT ratio'),
  ('1.0.0.8.0.255', 'Demand integration period'),
  ('1.0.0.8.4.255', 'Block load capture period'),
  ('1.0.0.8.5.255', 'Daily load capture period'),
  ('1.0.12.7.0.255', 'Voltage'),
  ('1.0.11.7.0.255', 'Phase current'),
  ('1.0.91.7.0.255', 'Neutral current'),
  ('1.0.32.7.0.255', 'Voltage R'),
  ('1.0.52.7.0.255', 'Voltage Y'),
  ('1.0.72.7.0.255', 'Voltage B'),
  ('1.0.31.7.0.255', 'Current R'),
  ('1.0.51.7.0.255', 'Current Y'),
  ('1.0.71.7.0.255', 'Current B'),
  ('1.0.33.7.0.255', 'Power factor R'),
  ('1.0.53.7.0.255', 'Power factor Y'),
  ('1.0.73.7.0.255', 'Power factor B'),
  ('1.0.21.7.0.255', 'Active power R'),
  ('1.0.41.7.0.255', 'Active power Y'),
  ('1.0.61.7.0.255', 'Active power B'),
  ('1.0.36.7.0.255', 'Signed active power R'),
  ('1.0.56.7.0.255', 'Signed active power Y'),
  ('1.0.76.7.0.255', 'Signed active power B'),
  ('1.0.23.7.0.255', 'Reactive power R'),
  ('1.0.43.7.0.255', 'Reactive power Y'),
  ('1.0.63.7.0.255', 'Reactive power B'),
  ('1.0.13.7.0.255', 'Power factor'),
  ('1.0.14.7.0.255', 'Frequency'),
  ('1.0.1.7.0.255', 'Active power'),
  ('1.0.2.7.0.255', 'Active power export'),
  ('1.0.3.7.0.255', 'Reactive power'),
  ('1.0.9.7.0.255', 'Apparent power'),
  ('1.0.1.8.0.255', 'Active energy import'),
  ('1.0.2.8.0.255', 'Active energy export'),
  ('1.0.5.8.0.255', 'Reactive energy lag'),
  ('1.0.8.8.0.255', 'Reactive energy lead'),
  ('1.0.9.8.0.255', 'Apparent energy import'),
  ('1.0.10.8.0.255', 'Apparent energy export'),
  ('1.0.6.8.0.255', 'Reactive energy Q2'),
  ('1.0.7.8.0.255', 'Reactive energy Q3'),
  ('0.0.94.91.13.255', 'Billing Power-on duration'),
  ('1.0.94.91.1.255', 'Reactive energy high voltage'),
  ('1.0.94.91.2.255', 'Reactive energy low voltage'),
  ('1.0.1.8.1.255', 'kWh zone 1'),
  ('1.0.1.8.2.255', 'kWh zone 2'),
  ('1.0.1.8.3.255', 'kWh zone 3'),
  ('1.0.1.8.4.255', 'kWh zone 4'),
  ('1.0.1.8.5.255', 'kWh zone 5'),
  ('1.0.1.8.6.255', 'kWh zone 6'),
  ('1.0.1.8.7.255', 'kWh zone 7'),
  ('1.0.1.8.8.255', 'kWh zone 8'),
  ('1.0.9.8.1.255', 'kVAh zone 1'),
  ('1.0.9.8.2.255', 'kVAh zone 2'),
  ('1.0.9.8.3.255', 'kVAh zone 3'),
  ('1.0.9.8.4.255', 'kVAh zone 4'),
  ('1.0.9.8.5.255', 'kVAh zone 5'),
  ('1.0.9.8.6.255', 'kVAh zone 6'),
  ('1.0.9.8.7.255', 'kVAh zone 7'),
  ('1.0.9.8.8.255', 'kVAh zone 8'),
  ('1.0.1.6.0.255', 'MD kW'),
  ('1.0.2.6.0.255', 'MD kW export'),
  ('1.0.9.6.0.255', 'MD kVA'),
  ('1.0.1.2.0.255', 'Cumulative MD kW'),
  ('1.0.9.2.0.255', 'Cumulative MD kVA'),
  ('1.0.13.0.0.255', 'Billing avg power factor'),
  ('1.0.10.6.0.255', 'MD kVA export'),
  ('1.0.10.2.0.255', 'Cumulative MD kVA export'),
  ('1.0.10.6.1.255', 'MD kVA export zone 1'),
  ('1.0.10.6.2.255', 'MD kVA export zone 2'),
  ('1.0.10.6.3.255', 'MD kVA export zone 3'),
  ('1.0.10.6.4.255', 'MD kVA export zone 4'),
  ('1.0.10.6.5.255', 'MD kVA export zone 5'),
  ('1.0.10.6.6.255', 'MD kVA export zone 6'),
  ('1.0.10.6.7.255', 'MD kVA export zone 7'),
  ('1.0.10.6.8.255', 'MD kVA export zone 8'),
  ('1.0.1.6.1.255', 'MD kW zone 1'),
  ('1.0.1.6.2.255', 'MD kW zone 2'),
  ('1.0.1.6.3.255', 'MD kW zone 3'),
  ('1.0.1.6.4.255', 'MD kW zone 4'),
  ('1.0.9.6.1.255', 'MD kVA zone 1'),
  ('1.0.9.6.2.255', 'MD kVA zone 2'),
  ('1.0.9.6.3.255', 'MD kVA zone 3'),
  ('1.0.9.6.4.255', 'MD kVA zone 4'),
  ('1.0.1.6.5.255', 'MD kW zone 5'),
  ('1.0.1.6.6.255', 'MD kW zone 6'),
  ('1.0.1.6.7.255', 'MD kW zone 7'),
  ('1.0.1.6.8.255', 'MD kW zone 8'),
  ('1.0.9.6.5.255', 'MD kVA zone 5'),
  ('1.0.9.6.6.255', 'MD kVA zone 6'),
  ('1.0.9.6.7.255', 'MD kVA zone 7'),
  ('1.0.9.6.8.255', 'MD kVA zone 8'),
  ('1.0.12.27.0.255', 'Avg voltage'),
  ('1.0.11.27.0.255', 'Avg current'),
  ('1.0.32.27.0.255', 'Avg voltage R'),
  ('1.0.52.27.0.255', 'Avg voltage Y'),
  ('1.0.72.27.0.255', 'Avg voltage B'),
  ('1.0.31.27.0.255', 'Avg current R'),
  ('1.0.51.27.0.255', 'Avg current Y'),
  ('1.0.71.27.0.255', 'Avg current B'),
  ('1.0.1.29.0.255', 'Block kWh'),
  ('1.0.2.29.0.255', 'Block kWh export'),
  ('1.0.5.29.0.255', 'Block kvarh lag'),
  ('1.0.8.29.0.255', 'Block kvarh lead'),
  ('1.0.6.29.0.255', 'Block kvarh Q2'),
  ('1.0.7.29.0.255', 'Block kvarh Q3'),
  ('1.0.9.29.0.255', 'Block kVAh'),
  ('1.0.10.29.0.255', 'Block kVAh export'),
  ('1.0.13.27.0.255', 'Avg power factor'),
  ('1.0.14.27.0.255', 'Avg frequency'),
  ('1.0.16.29.0.255', 'Block kWh net'),
  ('1.0.94.91.0.255', 'Instantaneous profile'),
  ('1.0.94.91.3.255', 'Scalers: instantaneous'),
  ('1.0.94.91.4.255', 'Scalers: block load'),
  ('1.0.94.91.5.255', 'Scalers: daily load'),
  ('1.0.94.91.6.255', 'Scalers: billing'),
  ('1.0.94.91.7.255', 'Scalers: events'),
  ('1.0.98.1.0.255', 'Billing profile'),
  ('1.0.99.1.0.255', 'Block load profile'),
  ('1.0.99.2.0.255', 'Daily load profile'),
  ('0.0.94.91.10.255', 'Name plate profile')
) AS v (obis, name)
ON CONFLICT (obis, model) DO UPDATE SET std_name = EXCLUDED.std_name;

-- Name of a stored key: an OBIS code, or code:attribute (a demand register's :5 is the
-- time of the maximum). NULL when nothing names it.
CREATE OR REPLACE FUNCTION obis_name(k text, mdl text) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT x.name || CASE WHEN position(':' IN k) = 0 THEN ''
                        WHEN split_part(k, ':', 2) = '5' THEN ' time'
                        ELSE ' (attribute ' || split_part(k, ':', 2) || ')' END
  FROM (SELECT name, 1 AS p FROM obis_names WHERE obis = split_part(k, ':', 1) AND model = mdl
        UNION ALL
        SELECT name, 2 FROM obis_names WHERE obis = split_part(k, ':', 1) AND model = ''
        UNION ALL
        SELECT name, 3 FROM model_objects WHERE obis = split_part(k, ':', 1) AND model = mdl AND name <> '') x
  ORDER BY x.p LIMIT 1
$$;

-- ---- v15: time-of-day calendar ---------------------------------------------------------
-- 'tariff' jobs read the activity calendar (class 20, IS 15959 0.0.13.0.0.255: which
-- tariff zone runs when; active and passive calendar, activation time) and the action
-- schedules (class 22, 0.0.15.0.0.255: the billing date), once a week. meter_tariff keeps
-- the latest per object as JSON (see hes_service.calendar_json); a changed active calendar
-- or billing date is a 'tariff_changed' event, a passive calendar waiting to take over a
-- 'tariff_pending' event. (The 'tariff' kind and read group are in the v11 checks above.)
CREATE TABLE IF NOT EXISTS meter_tariff (
  meter_id   bigint PRIMARY KEY REFERENCES meters ON DELETE CASCADE,
  data       jsonb NOT NULL DEFAULT '{}',     -- {"<obis>": {calendar or schedule}}
  read_at    timestamptz NOT NULL,
  changed_at timestamptz NOT NULL
);

-- Once: the calendar and action schedules the meters reported in their object list
-- become 'tariff' objects of their model (enabled), and a weekly schedule reads them.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'tariff_seeded') THEN
    INSERT INTO model_objects (model, obis, class_id, name, read_group, enabled, sort)
    SELECT DISTINCT ON (m.model, o.obis) m.model, o.obis, o.class_id,
           CASE o.class_id WHEN 20 THEN 'Activity calendar' ELSE 'Action schedule' END, 'tariff', true,
           CASE o.class_id WHEN 20 THEN 230 ELSE 231 END
    FROM meter_objects o JOIN meters m USING (meter_id)
    WHERE o.class_id IN (20, 22)
    ORDER BY m.model, o.obis
    ON CONFLICT (model, obis) DO UPDATE SET read_group = 'tariff', enabled = true;
    INSERT INTO schedules (name, kind, every, at, spread) VALUES
      ('tariff-weekly', 'tariff', interval '7 days', time '02:00', interval '3 hours')
    ON CONFLICT (name) DO NOTHING;
    INSERT INTO schema_meta VALUES ('tariff_seeded', 'yes');
  END IF;
END $$;

-- ---- v16: how a model numbers its time-of-day zones ---------------------------
-- selector: a day profile switch's script selector is the zone (IS 15959). position: the
-- switch's place in the day profile is the zone (1st = TZ1), as AVON meters do: their
-- selectors are 3..6, 255 while the billing registers TZ1..TZ6 fill up.
ALTER TABLE meter_models ADD COLUMN IF NOT EXISTS tod_zones text NOT NULL DEFAULT 'selector'
  CHECK (tod_zones IN ('selector', 'position'));

-- ---- v17: the board's modem identity ------------------------------------------
-- The bridge firmware logs in with its modem's IMEI as the device ID and reports the
-- IMEI, IP address and SIM ICCID in every login (broker device_online "modem").
-- hes_service keeps the latest here: a new IP is an 'ip_changed' info event, a new IMEI
-- ('modem_changed') or ICCID ('sim_changed') a warning on the board's meter. The login
-- itself is never refused for it (the broker checks only the secret).
ALTER TABLE devices ADD COLUMN IF NOT EXISTS imei text CHECK (imei ~ '^[0-9]{15}$');
ALTER TABLE devices ADD COLUMN IF NOT EXISTS ip_addr text;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS iccid text;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS modem_seen_at timestamptz;   -- last login that reported them
CREATE INDEX IF NOT EXISTS devices_imei ON devices (imei);

-- ---- v18: read only the newest meter events -----------------------------------------
-- IS 15959 keeps the code of each event log's newest entry in 0.0.96.11.e.255 (class 4;
-- e = the log's 0.0.99.98.e.255) and its time in the register's capture time (attribute 5).
-- Each instant job reads those times ("event check"); a log whose time differs from the
-- one seen at its last read gets an 'events' job (source 'event_check') for that log
-- only, run in the same visit. meter_log_state is the bookmark per meter and log: reg_ts
-- the register time the last log read caught up with, last_ts / last_code the newest
-- entry stored. It moves only after the new entries are stored. The whole-log schedule
-- becomes daily (a safety net).
CREATE TABLE IF NOT EXISTS meter_log_state (
  meter_id   bigint NOT NULL REFERENCES meters ON DELETE CASCADE,
  log_obis   text NOT NULL,                   -- 0.0.99.98.x.255
  reg_ts     timestamptz,                     -- 0.0.96.11.x capture time at the last log read
  last_ts    timestamptz,                     -- newest entry stored (meter time)
  last_code  integer,
  seen_ts    timestamptz,                     -- capture time at the last check
  checked_at timestamptz,                     -- last event check
  read_at    timestamptz,                     -- last read of the log
  PRIMARY KEY (meter_id, log_obis)
);
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_source_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_source_check
  CHECK (source IN ('schedule', 'cli', 'api', 'event_check', 'unknown'));
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'events_daily') THEN
    UPDATE schedules SET name = 'events-daily', every = interval '1 day', at = time '03:00',
                         spread = interval '3 hours'
      WHERE name = 'events-6h' AND every = interval '6 hours'
        AND NOT EXISTS (SELECT 1 FROM schedules WHERE name = 'events-daily');
    INSERT INTO schema_meta VALUES ('events_daily', 'yes');
  END IF;
END $$;

-- Event codes of IS 15959 Part 1 Amd 1-6, Part 2 Amd 1 and Part 3 not named above.
INSERT INTO event_codes (code, category, name, action, pair, alarm) VALUES
  (69, 'current', 'Earth loading', 'occurred', 70, 'warning'),
  (70, 'current', 'Earth loading', 'restored', 69, 'info'),
  (156, 'transaction', 'RS485 device address changed', NULL, NULL, 'info'),
  (163, 'transaction', 'HLS key (firmware upgrade) changed', NULL, NULL, 'info'),
  (164, 'transaction', 'Global key changed', NULL, NULL, 'info'),
  (165, 'transaction', 'Event status word filter changed', NULL, NULL, 'info'),
  (167, 'transaction', 'Metering mode changed', NULL, NULL, 'info'),
  (169, 'transaction', 'Image activation scheduled', NULL, NULL, 'info'),
  (177, 'transaction', 'Configured: forwarded only', NULL, NULL, 'info'),
  (178, 'transaction', 'Configured: import and export', NULL, NULL, 'info'),
  (207, 'other', 'Single wire operation (neutral missing)', 'occurred', 208, 'warning'),
  (208, 'other', 'Single wire operation (neutral missing)', 'restored', 207, 'info'),
  (209, 'other', 'Communication module removed', 'occurred', 210, 'warning'),
  (210, 'other', 'Communication module removed', 'restored', 209, 'info'),
  (211, 'other', 'Configured: post-paid', NULL, NULL, 'info'),
  (212, 'other', 'Configured: pre-paid', NULL, NULL, 'info'),
  (213, 'other', 'Configured: forwarded only', NULL, NULL, 'info'),
  (214, 'other', 'Configured: import and export', NULL, NULL, 'info'),
  (215, 'other', 'Overload', 'occurred', 216, 'info'),
  (216, 'other', 'Overload', 'restored', 215, NULL)
ON CONFLICT (code) DO NOTHING;

-- IS 15959 calls 0.0.96.1.2.255 the device ID (manufacturer code + serial). Only the
-- standard name is changed: a name edited on the names page is kept.
UPDATE obis_names SET name = 'Device ID' WHERE obis = '0.0.96.1.2.255' AND name = 'Device type';
UPDATE model_objects SET name = 'Device ID' WHERE obis = '0.0.96.1.2.255' AND name = 'Device type';

-- ---- v19: people sign in with a user name and password ------------------------------
-- users: one row per person. The password is stored as a salted scrypt hash
-- ("scrypt$n$r$p$salt$hash", hes_cli.hash_password), never as text. Roles as api_tokens
-- (viewer, operator, admin). must_change_password: set by an admin (API) or with
-- --must-change (CLI); the person must choose a new one before anything else.
-- failed_logins counts wrong passwords since the last good one; 5 in a row lock the
-- account for 15 minutes (locked_until). A disabled account (disabled_at) cannot sign in
-- and keeps its audit trail: users are never deleted. User names and token names never
-- clash (hes_cli checks both), so the audit log's actor names one of them.
CREATE TABLE IF NOT EXISTS users (
  user_id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  username             text NOT NULL UNIQUE CHECK (username ~ '^[a-z0-9_.-]{1,64}$'),
  display_name         text CHECK (length(display_name) <= 100),
  role                 text NOT NULL CHECK (role IN ('viewer', 'operator', 'admin')),
  password_hash        text NOT NULL CHECK (password_hash LIKE 'scrypt$%'),
  must_change_password boolean NOT NULL DEFAULT false,
  failed_logins        integer NOT NULL DEFAULT 0,
  locked_until         timestamptz,
  disabled_at          timestamptz,
  created_by           text,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now(),
  password_changed_at  timestamptz NOT NULL DEFAULT now(),
  last_login_at        timestamptz
);

-- A sign-in (POST /login): the browser sends its token as a bearer token like an API
-- token. Only the SHA-256 of the token is stored (32 random bytes). A session ends at
-- expires_at (12 h after sign-in), after 8 h without a request (last_seen_at), or when
-- revoked (sign out, password change, the account disabled or its role changed).
CREATE TABLE IF NOT EXISTS user_sessions (
  session_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id      bigint NOT NULL REFERENCES users ON DELETE CASCADE,
  token_hash   bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  revoked_at   timestamptz,
  ip           text,
  user_agent   text
);
CREATE INDEX IF NOT EXISTS user_sessions_user ON user_sessions (user_id);

-- ---- v20: event logs read weekly ---------------------------------------------------
-- Every instant read checks the time of each log's newest entry (the event code
-- registers) and reads the logs that changed, so the daily read of every whole log
-- mostly re-read what was stored. It becomes a weekly reconciliation (a weekly slot
-- falls on Saturdays: slots count from 2000-01-01). Only a schedule still at its
-- defaults changes: one an operator edited is left alone.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'events_weekly') THEN
    UPDATE schedules SET name = 'events-weekly', every = interval '7 days', updated_at = now()
      WHERE name = 'events-daily' AND every = interval '1 day' AND at = time '03:00'
        AND spread = interval '3 hours' AND group_id IS NULL AND meter_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM schedules WHERE name = 'events-weekly');
    INSERT INTO schema_meta VALUES ('events_weekly', 'yes');
  END IF;
END $$;

-- ---- v21: one daily slot per meter ------------------------------------------------
-- Every visit pays ~9 s to connect and open the association. The name plate (01:00),
-- tariff (02:00) and event log (03:00) schedules move to the profile's 00:30: with the
-- same spread (the per-meter offset is the same) their jobs fall due in the same
-- scheduler pass as the profile job and run in one visit. Only a schedule still at its
-- seeded time and spread changes: one an operator edited is left alone.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schema_meta WHERE key = 'one_daily_slot') THEN
    UPDATE schedules SET at = time '00:30', updated_at = now()
      WHERE spread = interval '3 hours' AND group_id IS NULL AND meter_id IS NULL
        AND ((name = 'nameplate-daily' AND at = time '01:00')
          OR (name = 'tariff-weekly' AND at = time '02:00')
          OR (name = 'events-weekly' AND at = time '03:00'));
    INSERT INTO schema_meta VALUES ('one_daily_slot', 'yes');
  END IF;
END $$;

-- ---- v22: a lease per meter (= per board: one meter per board) ------------------------
-- A worker claims a meter by taking its lease: a token that only it holds while
-- expires_at is in the future (--lease-ttl, renewed while the visit runs). Its jobs
-- run with jobs.lease_token = that token, and every change to them checks the lease
-- first (fencing): a worker whose lease expired (stalled, cut off) changes nothing.
-- epoch counts the leases of the meter (the broker uses it to cut an older session).
-- A released lease keeps its row (owner NULL, expired), so epoch keeps counting.
CREATE TABLE IF NOT EXISTS meter_leases (
  meter_id    bigint PRIMARY KEY REFERENCES meters ON DELETE CASCADE,
  owner       text,                           -- host:pid:worker, NULL once released
  token       uuid NOT NULL,
  epoch       bigint NOT NULL DEFAULT 1,
  acquired_at timestamptz NOT NULL DEFAULT now(),
  expires_at  timestamptz NOT NULL
);
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS lease_token uuid;

INSERT INTO schema_meta VALUES ('version', '22') ON CONFLICT (key) DO UPDATE SET value = '22';
