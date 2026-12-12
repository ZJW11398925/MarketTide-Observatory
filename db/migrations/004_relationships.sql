SET LOCAL search_path = r13, public;
CREATE TABLE market (code text PRIMARY KEY);
INSERT INTO market VALUES ('campus-ai'),('child-art-ai');
ALTER TABLE topic ADD FOREIGN KEY(market) REFERENCES market, ADD COLUMN code uuid GENERATED ALWAYS AS (id) STORED;
ALTER TABLE discovery_query ADD FOREIGN KEY(market) REFERENCES market;
ALTER TABLE content_topic ADD COLUMN basis text NOT NULL DEFAULT 'binding';
ALTER TABLE product_topic ADD COLUMN basis text NOT NULL DEFAULT 'binding';
ALTER TABLE event_topic ADD COLUMN basis text NOT NULL DEFAULT 'manual';
ALTER TABLE event ADD COLUMN revised_at timestamptz NOT NULL DEFAULT now();
CREATE TABLE event_content (
 event_id uuid REFERENCES event, content_id bigint REFERENCES content, PRIMARY KEY(event_id,content_id)
);
CREATE TABLE event_product (
 event_id uuid REFERENCES event, product_id uuid REFERENCES product, PRIMARY KEY(event_id,product_id)
);
CREATE VIEW event_sources AS
 SELECT id AS event_id,primary_evidence AS evidence_id FROM event WHERE primary_evidence IS NOT NULL
 UNION SELECT event_id,evidence_id FROM event_evidence;
GRANT SELECT ON market,event_content,event_product,event_sources TO tide_writer,tide_reader;
GRANT SELECT ON event,event_topic,event_evidence,content_product TO tide_reader;
