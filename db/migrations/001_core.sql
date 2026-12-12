CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public;
SET LOCAL search_path = r13, public;

CREATE TABLE topic (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), market text NOT NULL, label text NOT NULL,
 UNIQUE(market,label)
);
CREATE TABLE binding (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), adapter text NOT NULL, instance text NOT NULL,
 upstream text NOT NULL, generation int NOT NULL DEFAULT 1 CHECK(generation>0),
 starts timestamptz NOT NULL DEFAULT '-infinity', ends timestamptz,
 topic_id uuid NOT NULL REFERENCES topic, target text NOT NULL, currency text,
 config jsonb NOT NULL, rights text NOT NULL CHECK(trim(rights)<>''),
 mode text NOT NULL CHECK(mode IN ('staging','dual','v2_only','legacy')),
 enabled boolean NOT NULL DEFAULT true, paused text, failures int NOT NULL DEFAULT 0,
 retry_at timestamptz, last_success timestamptz, last_error text, issues jsonb,
 UNIQUE(adapter,instance,upstream,generation), CHECK(ends IS NULL OR starts<ends),
 EXCLUDE USING gist(adapter WITH =, instance WITH =, upstream WITH =,
                    tstzrange(starts,ends,'[)') WITH &&)
);
CREATE TABLE checkpoint (
 binding_id uuid PRIMARY KEY REFERENCES binding, revision bigint NOT NULL DEFAULT 0,
 codec text NOT NULL, version int NOT NULL, state jsonb NOT NULL,
 token uuid, expires timestamptz, slot timestamptz,
 CHECK((token IS NULL)=(expires IS NULL))
);
CREATE TABLE incident (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, binding_id uuid REFERENCES binding,
 at timestamptz NOT NULL DEFAULT now(), reason text NOT NULL, detail jsonb
);
CREATE TABLE observation (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, binding_id uuid NOT NULL REFERENCES binding,
 record_key text NOT NULL, subject jsonb NOT NULL, observed_at timestamptz NOT NULL,
 imported_at timestamptz NOT NULL DEFAULT clock_timestamp(), time_basis text NOT NULL,
 url text NOT NULL, grade char(1) NOT NULL CHECK(grade IN ('A','B','C')),
 source jsonb NOT NULL, source_hash text NOT NULL, unavailable text[] NOT NULL,
 current_version int NOT NULL DEFAULT 1, UNIQUE(binding_id,record_key)
);
CREATE TABLE projection (
 observation_id bigint REFERENCES observation, version int CHECK(version>0),
 parser text NOT NULL, config_hash text NOT NULL, input_hash text NOT NULL, output_hash text NOT NULL,
 replaces int, created_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(observation_id,version), UNIQUE(observation_id,parser,config_hash),
 FOREIGN KEY(observation_id,replaces) REFERENCES projection
);
ALTER TABLE observation ADD FOREIGN KEY(id,current_version) REFERENCES projection DEFERRABLE INITIALLY DEFERRED;
CREATE TABLE evidence (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, observation_id bigint NOT NULL, version int NOT NULL,
 kind text NOT NULL CHECK(kind IN ('content.seen','engagement.sample','offer.sample','page.change')),
 payload jsonb NOT NULL CHECK(payload->>'kind'=kind), UNIQUE(observation_id,version,kind),
 FOREIGN KEY(observation_id,version) REFERENCES projection
);
CREATE VIEW current_evidence AS
 SELECT e.*,o.binding_id,o.record_key,o.observed_at,o.imported_at,o.time_basis,o.url,o.grade
 FROM evidence e JOIN observation o ON (o.id,o.current_version)=(e.observation_id,e.version);

CREATE TABLE content (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, namespace text NOT NULL, native_key text NOT NULL,
 UNIQUE(namespace,native_key)
);
CREATE TABLE content_seen (
 evidence_id bigint PRIMARY KEY REFERENCES evidence, content_id bigint NOT NULL REFERENCES content,
 title text, published_at timestamptz
);
CREATE TABLE content_topic (
 content_id bigint REFERENCES content, topic_id uuid REFERENCES topic, PRIMARY KEY(content_id,topic_id)
);
CREATE TABLE engagement_snapshot (
 evidence_id bigint PRIMARY KEY REFERENCES evidence, content_id bigint NOT NULL REFERENCES content
);
CREATE TABLE metric_definition (
 metric_id text, version int CHECK(version>0), source_version text NOT NULL,
 status text NOT NULL CHECK(status IN ('candidate','active','retired','revoked')),
 valid_from timestamptz NOT NULL, valid_to timestamptz, supersedes int, definition jsonb NOT NULL,
 reason text, PRIMARY KEY(metric_id,version),
 FOREIGN KEY(metric_id,supersedes) REFERENCES metric_definition,
 CHECK(valid_to IS NULL OR valid_to>valid_from), CHECK(status<>'revoked' OR reason IS NOT NULL),
 EXCLUDE USING gist(metric_id WITH =, source_version WITH =, tstzrange(valid_from,valid_to,'[)') WITH &&)
 WHERE(status IN ('active','retired'))
);
CREATE TABLE metric (
 evidence_id bigint REFERENCES engagement_snapshot, metric_id text, version int NOT NULL,
 raw text, quality text NOT NULL, value numeric,
 CHECK((quality='exact' AND value IS NOT NULL AND value>=0 AND raw IS NOT NULL)
 OR (quality IN ('display','unavailable') AND value IS NULL)),
 PRIMARY KEY(evidence_id,metric_id), FOREIGN KEY(metric_id,version) REFERENCES metric_definition
);
CREATE TABLE comparison_group (id text, version int, policy jsonb NOT NULL, PRIMARY KEY(id,version));
CREATE TABLE product (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text, brand text, model text
);
CREATE TABLE offer (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), product_id uuid NOT NULL REFERENCES product,
 shop text, sku text, spec text, region text, currency text, confirmed_by text, match_evidence bigint REFERENCES evidence,
 CHECK((confirmed_by IS NULL)=(match_evidence IS NULL))
);
CREATE TABLE binding_offer (
 binding_id uuid PRIMARY KEY REFERENCES binding, offer_id uuid NOT NULL REFERENCES offer,
 ends timestamptz
);
CREATE TABLE product_topic (
 product_id uuid REFERENCES product, topic_id uuid REFERENCES topic, PRIMARY KEY(product_id,topic_id)
);
CREATE TABLE content_product (
 content_id bigint REFERENCES content, product_id uuid REFERENCES product, evidence_id bigint NOT NULL REFERENCES evidence,
 PRIMARY KEY(content_id,product_id)
);
CREATE TABLE product_snapshot (
 evidence_id bigint PRIMARY KEY REFERENCES evidence, offer_id uuid NOT NULL REFERENCES offer,
 price numeric CHECK(price>=0), currency text, in_stock boolean, sales_label text, sales_basis jsonb,
 listing jsonb, reviews jsonb, CHECK(price IS NULL OR currency IS NOT NULL),
 CHECK(sales_label IS NULL OR sales_basis IS NOT NULL)
);
CREATE TABLE event (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), title text NOT NULL, at timestamptz NOT NULL,
 confirmed boolean NOT NULL DEFAULT false, primary_evidence bigint REFERENCES evidence, CHECK(NOT confirmed OR primary_evidence IS NOT NULL)
);
CREATE TABLE event_evidence (event_id uuid REFERENCES event,evidence_id bigint REFERENCES evidence,PRIMARY KEY(event_id,evidence_id));
CREATE TABLE event_topic (event_id uuid REFERENCES event,topic_id uuid REFERENCES topic,PRIMARY KEY(event_id,topic_id));
CREATE TABLE legacy_source_map (
 source_id bigint PRIMARY KEY REFERENCES public.source, binding_id uuid NOT NULL UNIQUE REFERENCES binding,
 original jsonb NOT NULL, reason text NOT NULL, common_cursor bigint NOT NULL
);
CREATE TABLE legacy_observation_map (
 source_id bigint, external_key text, observation_id bigint NOT NULL UNIQUE REFERENCES observation,
 PRIMARY KEY(source_id,external_key), FOREIGN KEY(source_id,external_key) REFERENCES public.observation
);
CREATE VIEW compatible_observation AS
 SELECT m.source_id,m.external_key,
 CASE WHEN c.evidence_id IS NOT NULL THEN c.published_at ELSE e.observed_at END observed_at,
 e.imported_at,e.url evidence_url,coalesce(c.title,e.payload->>'source_label') label,
 e.grade evidence_grade,p.price,p.in_stock
 FROM current_evidence e JOIN legacy_observation_map m ON m.observation_id=e.observation_id
 LEFT JOIN content_seen c ON c.evidence_id=e.id LEFT JOIN product_snapshot p ON p.evidence_id=e.id
 WHERE e.kind<>'engagement.sample';

GRANT USAGE ON SCHEMA r13 TO tide_reader,tide_writer;
GRANT SELECT ON ALL TABLES IN SCHEMA r13 TO tide_writer;
GRANT SELECT ON topic,binding,current_evidence,content,content_topic,content_seen,engagement_snapshot,
 metric,metric_definition,product,product_topic,offer,product_snapshot,compatible_observation TO tide_reader;
GRANT INSERT ON observation,projection,evidence,content,content_seen,content_topic,engagement_snapshot,
 metric,product,product_topic,offer,binding_offer,product_snapshot,legacy_observation_map,incident,
 topic,binding,checkpoint,legacy_source_map TO tide_writer;
GRANT UPDATE(current_version) ON observation TO tide_writer;
GRANT UPDATE(common_cursor,reason) ON legacy_source_map TO tide_writer;
GRANT UPDATE(enabled,paused,failures,retry_at,last_error,last_success,issues,mode,ends) ON binding TO tide_writer;
GRANT UPDATE(ends) ON binding_offer TO tide_writer;
GRANT UPDATE ON checkpoint TO tide_writer;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA r13 TO tide_writer;
