CREATE TABLE IF NOT EXISTS source (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('feed', 'watch')),
    external_id text NOT NULL,
    market text NOT NULL CHECK (market IN ('child-art-ai', 'campus-ai')),
    topic text NOT NULL CHECK (trim(topic) <> ''),
    url text NOT NULL,
    currency text CHECK (currency ~ '^[A-Z]{3}$'),
    cursor_value bigint NOT NULL DEFAULT 0,
    last_success timestamptz,
    last_error text,
    UNIQUE(kind, external_id)
);

CREATE TABLE IF NOT EXISTS observation (
    source_id bigint NOT NULL REFERENCES source,
    external_key text NOT NULL,
    observed_at timestamptz NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now(),
    evidence_url text NOT NULL,
    label text NOT NULL,
    evidence_grade char(1) NOT NULL DEFAULT 'C' CHECK (evidence_grade IN ('A','B','C')),
    price numeric CHECK (price >= 0),
    in_stock boolean,
    PRIMARY KEY(source_id, external_key)
);
CREATE INDEX IF NOT EXISTS observation_time ON observation(observed_at);
ALTER TABLE source ADD COLUMN IF NOT EXISTS enabled boolean NOT NULL DEFAULT true;
GRANT SELECT, INSERT, UPDATE ON source TO tide_writer;
GRANT USAGE ON SEQUENCE source_id_seq TO tide_writer;
GRANT SELECT, INSERT ON observation TO tide_writer;
GRANT SELECT ON observation, source TO tide_reader;
