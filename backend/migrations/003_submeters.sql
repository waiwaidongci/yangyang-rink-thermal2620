CREATE TABLE submeter_streams (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    run_id uuid NOT NULL REFERENCES runs(id),
    window_start integer NOT NULL CHECK (window_start BETWEEN 0 AND 100000),
    window_end integer NOT NULL CHECK (window_end BETWEEN 0 AND 100000),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (window_start <= window_end)
);
CREATE TABLE submeter_readings (
    id uuid PRIMARY KEY,
    stream_id uuid NOT NULL REFERENCES submeter_streams(id) ON DELETE CASCADE,
    reading_id text NOT NULL,
    start_slot integer NOT NULL CHECK (start_slot BETWEEN 0 AND 100000),
    end_slot integer NOT NULL CHECK (end_slot BETWEEN 0 AND 100000),
    total_kwh double precision NOT NULL CHECK (total_kwh >= 0),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (stream_id, reading_id),
    CHECK (start_slot <= end_slot)
);
CREATE TABLE shift_sheets (
    id uuid PRIMARY KEY,
    stream_id uuid NOT NULL REFERENCES submeter_streams(id) ON DELETE CASCADE,
    window_start integer NOT NULL CHECK (window_start BETWEEN 0 AND 100000),
    window_end integer NOT NULL CHECK (window_end BETWEEN 0 AND 100000),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open','closed')),
    locked_windows jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(locked_windows) = 'array'),
    carry jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(carry) = 'array'),
    settlement_kwh double precision,
    created_by uuid REFERENCES users(id),
    closed_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    CHECK (window_start <= window_end),
    CHECK ((state = 'closed') = (closed_at IS NOT NULL)),
    CHECK ((state = 'closed') = (settlement_kwh IS NOT NULL))
);
CREATE UNIQUE INDEX shift_sheets_one_open ON shift_sheets (stream_id) WHERE state = 'open';
CREATE INDEX submeter_readings_stream_order ON submeter_readings (stream_id, start_slot, end_slot);
CREATE INDEX shift_sheets_stream_order ON shift_sheets (stream_id, window_start, created_at);
