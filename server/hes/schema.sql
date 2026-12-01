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

INSERT INTO schema_meta VALUES ('version', '2') ON CONFLICT (key) DO UPDATE SET value = '2';
