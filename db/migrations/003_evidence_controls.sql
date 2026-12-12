SET LOCAL search_path = r13, public;
CREATE INDEX observation_timeline ON observation(binding_id,observed_at DESC);
CREATE INDEX content_history ON content_seen(content_id,evidence_id);
CREATE INDEX engagement_history ON engagement_snapshot(content_id,evidence_id);
CREATE INDEX price_history ON product_snapshot(offer_id,evidence_id);
ALTER TABLE binding ADD COLUMN last_attempt timestamptz, ADD COLUMN upstream_checked timestamptz;
GRANT UPDATE(last_attempt,upstream_checked) ON binding TO tide_writer;
ALTER TABLE projection ADD COLUMN contract_version text NOT NULL DEFAULT '2.0';
UPDATE projection SET contract_version='legacy' WHERE parser='legacy-v1';
ALTER TABLE event ALTER COLUMN at DROP NOT NULL, ADD COLUMN recorded_at timestamptz NOT NULL DEFAULT now();

-- Initial native identity is scoped to the immutable binding generation.
ALTER TABLE offer ADD COLUMN namespace text NOT NULL DEFAULT 'binding', ADD COLUMN native_key text;
UPDATE offer SET native_key=binding_id::text FROM binding_offer WHERE offer_id=offer.id;
ALTER TABLE offer ALTER COLUMN native_key SET NOT NULL, ADD UNIQUE(namespace,native_key);
ALTER TABLE product_snapshot ADD UNIQUE(offer_id,evidence_id);
CREATE TABLE product_review (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 offer_id uuid NOT NULL, peer_id uuid NOT NULL, CHECK(offer_id<>peer_id),
 evidence_id bigint NOT NULL, peer_evidence bigint NOT NULL,
 product_id uuid NOT NULL REFERENCES product,
 decision text NOT NULL CHECK(decision IN ('candidate','confirmed','rejected','revoked')),
 reviewer text NOT NULL CHECK(trim(reviewer)<>''), reason text NOT NULL CHECK(trim(reason)<>''),
 at timestamptz NOT NULL DEFAULT clock_timestamp(), replaces bigint UNIQUE REFERENCES product_review,
 FOREIGN KEY(offer_id,evidence_id) REFERENCES product_snapshot(offer_id,evidence_id),
 FOREIGN KEY(peer_id,peer_evidence) REFERENCES product_snapshot(offer_id,evidence_id)
);
CREATE VIEW reviewed_offer AS
 SELECT o.*,coalesce(m.product_id,o.product_id) AS resolved_product_id FROM offer o
 LEFT JOIN LATERAL (
    SELECT CASE WHEN decision='confirmed' THEN product_id END AS product_id
    FROM product_review WHERE offer_id=o.id AND decision<>'candidate' ORDER BY at DESC,id DESC LIMIT 1
 ) m ON true;
GRANT SELECT ON reviewed_offer,product_review TO tide_reader,tide_writer;

-- An archived definition keeps its exact meaning. Only close, retire or revoke it.
CREATE FUNCTION freeze_definition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (OLD.metric_id,OLD.version,OLD.source_version,OLD.valid_from,OLD.definition,OLD.supersedes)
    IS DISTINCT FROM (NEW.metric_id,NEW.version,NEW.source_version,NEW.valid_from,NEW.definition,NEW.supersedes)
    OR (OLD.valid_to IS NOT NULL AND NEW.valid_to IS DISTINCT FROM OLD.valid_to)
    OR (OLD.status='revoked' AND NEW.status<>'revoked')
    OR (OLD.status='retired' AND NEW.status NOT IN ('retired','revoked'))
 THEN RAISE EXCEPTION 'immutable metric definition'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER metric_frozen BEFORE UPDATE ON metric_definition FOR EACH ROW EXECUTE FUNCTION freeze_definition();

CREATE VIEW snapshot_clock AS
 SELECT e.id,e.kind,e.observed_at,e.imported_at,e.time_basis,e.grade,e.url,o.source_hash,
 o.unavailable,o.source->>'built' AS source_build,p.parser,p.contract_version,p.output_hash
 FROM current_evidence e JOIN observation o ON o.id=e.observation_id
 JOIN projection p ON p.observation_id=e.observation_id AND p.version=e.version;
GRANT SELECT ON snapshot_clock TO tide_reader,tide_writer;
