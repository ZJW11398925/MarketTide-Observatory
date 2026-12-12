SET LOCAL search_path = r13, public;
CREATE TABLE discovery_query (
 code text, version int CHECK(version>0), market text NOT NULL, topic text NOT NULL,
 platform text NOT NULL, kind text NOT NULL CHECK(kind IN ('search','hot')),
 spec jsonb NOT NULL, rights text NOT NULL, PRIMARY KEY(code,version)
);
CREATE TABLE discovery_run (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), code text NOT NULL, version int NOT NULL,
 slot timestamptz NOT NULL, observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 built_at timestamptz, status text NOT NULL CHECK(status IN ('failed','partial','complete')),
 page_limit int NOT NULL, returned int, upstream_total int, source_path text, error text,
 UNIQUE(code,version,slot), FOREIGN KEY(code,version) REFERENCES discovery_query
);
CREATE TABLE discovery_hit (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, run_id uuid NOT NULL REFERENCES discovery_run,
 page_number int NOT NULL, position int NOT NULL CHECK(position>0), rank int, rank_basis text NOT NULL,
 native_id text, title text NOT NULL, evidence_url text, source jsonb NOT NULL, source_hash text NOT NULL,
 heat_raw text, heat_basis text, UNIQUE(run_id,page_number,position),
 CHECK(heat_raw IS NULL OR heat_basis IS NOT NULL)
);
CREATE TABLE handoff (
 hit_id bigint PRIMARY KEY REFERENCES discovery_hit, binding_id uuid NOT NULL REFERENCES binding,
 content_id bigint NOT NULL REFERENCES content, reviewed_by text NOT NULL CHECK(trim(reviewed_by)<>''),
 reviewed_at timestamptz NOT NULL DEFAULT now()
);
CREATE VIEW watchlist AS
 SELECT b.id,b.adapter,t.market,t.label,b.target,b.enabled,b.paused,b.last_success,
        bo.offer_id, h.content_id, h.hit_id
 FROM binding b JOIN topic t ON t.id=b.topic_id LEFT JOIN binding_offer bo ON bo.binding_id=b.id
 LEFT JOIN handoff h ON h.binding_id=b.id
 WHERE b.ends IS NULL AND (bo.offer_id IS NOT NULL OR h.hit_id IS NOT NULL);
GRANT SELECT ON discovery_query,discovery_run,discovery_hit,handoff,watchlist TO tide_reader,tide_writer;
GRANT INSERT ON discovery_query,discovery_run,discovery_hit,handoff TO tide_writer;
GRANT UPDATE ON discovery_run TO tide_writer;
GRANT USAGE ON SEQUENCE discovery_hit_id_seq TO tide_writer;
