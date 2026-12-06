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
  actor   text NOT NULL,                -- OS user (cli) or token name (api)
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
-- v13 adds 'nameplate' (name plate and configuration reads)
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check
  CHECK (kind IN ('instant', 'profile', 'clock', 'objects', 'events', 'nameplate'));
ALTER TABLE schedules DROP CONSTRAINT IF EXISTS schedules_kind_check;
ALTER TABLE schedules ADD CONSTRAINT schedules_kind_check
  CHECK (kind IN ('instant', 'profile', 'clock', 'events', 'nameplate'));
ALTER TABLE model_objects DROP CONSTRAINT IF EXISTS model_objects_read_group_check;
ALTER TABLE model_objects ADD CONSTRAINT model_objects_read_group_check
  CHECK (read_group IN ('instant', 'profile', 'clock', 'events', 'nameplate'));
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
                 ('0.0.96.1.2.255', 1, 'Device type', 2),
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

INSERT INTO schema_meta VALUES ('version', '13') ON CONFLICT (key) DO UPDATE SET value = '13';
