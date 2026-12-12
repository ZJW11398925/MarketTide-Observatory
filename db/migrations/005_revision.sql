SET LOCAL search_path = r13, public;

-- Freeze the exact projection that was visible to v1, independently of future reparses.
ALTER TABLE legacy_source_map ADD COLUMN exited_at timestamptz;
GRANT UPDATE(exited_at) ON legacy_source_map TO tide_writer;
CREATE TABLE legacy_projection (
 observation_id bigint PRIMARY KEY REFERENCES legacy_observation_map(observation_id),
 version int NOT NULL,
 FOREIGN KEY(observation_id,version) REFERENCES projection
);
GRANT SELECT,INSERT ON legacy_projection TO tide_writer;

-- Pre-upgrade v2_only exits have no certified exit clock. Their only original
-- legacy projection was v1. Never fabricate an exit timestamp from migration time.
INSERT INTO legacy_projection
 SELECT m.observation_id,1 FROM legacy_observation_map m
 JOIN observation o ON o.id=m.observation_id JOIN binding b ON b.id=o.binding_id
 WHERE b.mode='v2_only';

CREATE OR REPLACE VIEW compatible_observation AS
 SELECT m.source_id,m.external_key,
 CASE WHEN c.evidence_id IS NOT NULL THEN c.published_at ELSE o.observed_at END observed_at,
 o.imported_at,o.url evidence_url,coalesce(c.title,e.payload->>'source_label') label,
 o.grade evidence_grade,p.price,p.in_stock
 FROM legacy_observation_map m JOIN observation o ON o.id=m.observation_id
 LEFT JOIN legacy_projection f ON f.observation_id=o.id
 JOIN evidence e ON e.observation_id=o.id AND e.version=coalesce(f.version,o.current_version)
 LEFT JOIN content_seen c ON c.evidence_id=e.id LEFT JOIN product_snapshot p ON p.evidence_id=e.id
 WHERE e.kind<>'engagement.sample';

CREATE OR REPLACE VIEW watchlist AS
 SELECT b.id,b.adapter,t.market,t.label,b.target,b.enabled,b.paused,b.last_success,
        bo.offer_id,h.content_id,h.hit_id
 FROM binding b JOIN topic t ON t.id=b.topic_id
 LEFT JOIN binding_offer bo ON bo.binding_id=b.id AND bo.ends IS NULL AND EXISTS (
   SELECT 1 FROM product_snapshot p JOIN current_evidence e ON e.id=p.evidence_id
   WHERE e.binding_id=b.id AND p.offer_id=bo.offer_id)
 LEFT JOIN handoff h ON h.binding_id=b.id
 WHERE b.ends IS NULL AND b.mode IN ('dual','v2_only') AND (bo.offer_id IS NOT NULL OR h.hit_id IS NOT NULL);

-- The service may fix an unactivated migration, never rewrite live binding metadata.
CREATE FUNCTION revise_staging(bid uuid, settings jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
 UPDATE r13.binding SET config=settings WHERE id=bid AND mode='staging' AND ends IS NULL;
 IF NOT FOUND THEN RAISE EXCEPTION 'binding already active'; END IF;
END $$;
REVOKE ALL ON FUNCTION revise_staging(uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION revise_staging(uuid,jsonb) TO tide_writer;
