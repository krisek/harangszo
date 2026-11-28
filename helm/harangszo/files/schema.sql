-- schema of the webapp; the chart runs it on first Postgres init
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS locations (
    szervegyseg_id BIGINT PRIMARY KEY,
    type           TEXT NOT NULL CHECK (type IN ('church', 'other-location')),
    title          TEXT NOT NULL,
    address        TEXT,
    gps_lat        DOUBLE PRECISION,
    gps_lng        DOUBLE PRECISION,
    location       GEOGRAPHY(Point, 4326),
    contacts       JSONB NOT NULL DEFAULT '{}'::jsonb,
    synced_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS locations_location_idx ON locations USING gist (location);

CREATE TABLE IF NOT EXISTS events (
    id            BIGSERIAL PRIMARY KEY,
    location_id   BIGINT NOT NULL REFERENCES locations(szervegyseg_id) ON DELETE CASCADE,
    ics_uid       TEXT NOT NULL,
    title         TEXT NOT NULL,
    starts_at     TIMESTAMPTZ NOT NULL,
    ends_at       TIMESTAMPTZ,
    all_day       BOOLEAN NOT NULL DEFAULT false,
    description   TEXT,
    location_text TEXT,
    recurring     BOOLEAN NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS events_starts_idx ON events (starts_at);
CREATE INDEX IF NOT EXISTS events_location_starts_idx ON events (location_id, starts_at);
