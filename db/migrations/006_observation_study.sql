SET LOCAL search_path = r13, public;

-- A fixed panel. A new observation window or roster needs a new study id.
CREATE TABLE study (
 code text PRIMARY KEY, starts timestamptz NOT NULL, plan jsonb NOT NULL
);
CREATE TABLE study_member (
 study text REFERENCES study, binding_id uuid REFERENCES binding,
 PRIMARY KEY(study,binding_id)
);
CREATE TABLE study_check (
 study text, binding_id uuid, slot smallint CHECK(slot BETWEEN 0 AND 55),
 checked_at timestamptz NOT NULL, last_success timestamptz, upstream_at timestamptz,
 problem text, PRIMARY KEY(study,binding_id,slot),
 FOREIGN KEY(study,binding_id) REFERENCES study_member
);
CREATE VIEW study_days AS
 SELECT s.code AS study,n+1 AS day,s.starts+n*interval '24 hours' AS since,
        s.starts+(n+1)*interval '24 hours' AS until
 FROM study s CROSS JOIN generate_series(0,13) n WHERE s.starts+n*interval '24 hours'<=now();

-- Count each binding once per six-hour slot. A missed check isn't a source failure.
CREATE VIEW study_coverage AS
 SELECT d.study,d.day,d.since,d.until,t.market,count(DISTINCT m.binding_id) AS sources,
        count(*) AS due,count(c.slot) AS checked,
        count(c.slot) FILTER(WHERE c.problem IS NULL) AS healthy,
        round(100.0*count(c.slot) FILTER(WHERE c.problem IS NULL)/nullif(count(c.slot),0),2) AS healthy_pct,
        round(100.0*count(c.slot) FILTER(WHERE c.problem IS NULL)/count(*),2) AS coverage_pct
 FROM study_days d JOIN study_member m USING(study) JOIN binding b ON b.id=m.binding_id
 JOIN topic t ON t.id=b.topic_id CROSS JOIN generate_series(0,3) k
 LEFT JOIN study_check c ON c.study=m.study AND c.binding_id=m.binding_id AND c.slot=(d.day-1)*4+k
 WHERE d.since+k*interval '6 hours'<=now()
 GROUP BY d.study,d.day,d.since,d.until,t.market;

-- The first local sighting across all history, never the publication date or a replay.
CREATE VIEW study_content AS
 WITH first_seen AS (
   SELECT m.study,t.market,cs.content_id,min(e.imported_at) AS first_at
   FROM study_member m JOIN binding b ON b.id=m.binding_id JOIN topic t ON t.id=b.topic_id
   JOIN current_evidence e ON e.binding_id=b.id JOIN content_seen cs ON cs.evidence_id=e.id
   GROUP BY m.study,t.market,cs.content_id
 )
 SELECT d.study,d.day,d.since,d.market,
        CASE WHEN d.checked>0 OR count(f.content_id)>0 THEN count(f.content_id) END AS new_content
 FROM study_coverage d LEFT JOIN first_seen f ON f.study=d.study AND f.market=d.market
   AND f.first_at>=d.since AND f.first_at<d.until
 GROUP BY d.study,d.day,d.since,d.market,d.checked;

-- Never jump across an unavailable/display reading, definition version or binding.
CREATE VIEW metric_steps AS
 SELECT e.binding_id,e.id AS evidence_id,e.url,e.observed_at,g.content_id,m.metric_id,m.version,
        m.raw,m.quality,m.value,m.value-lag(m.value) OVER w AS delta,
        lag(e.observed_at) OVER w AS previous_at
 FROM current_evidence e JOIN engagement_snapshot g ON g.evidence_id=e.id
 JOIN metric m ON m.evidence_id=e.id JOIN metric_definition md ON md.metric_id=m.metric_id AND md.version=m.version
 WHERE md.status IN ('active','retired')
 WINDOW w AS (PARTITION BY e.binding_id,g.content_id,m.metric_id,m.version ORDER BY e.observed_at,e.id);
CREATE VIEW price_steps AS
 SELECT e.binding_id,e.id AS evidence_id,e.url,e.observed_at,p.offer_id,p.currency,p.price,
        p.price-lag(p.price) OVER w AS delta,lag(e.observed_at) OVER w AS previous_at,
        p.sales_label,p.sales_basis
 FROM current_evidence e JOIN product_snapshot p ON p.evidence_id=e.id
 WINDOW w AS (PARTITION BY e.binding_id,p.offer_id,p.currency ORDER BY e.observed_at,e.id);
GRANT SELECT ON study,study_member,study_check,study_days,study_coverage,study_content,
 metric_steps,price_steps TO tide_reader,tide_writer;
GRANT INSERT ON study,study_member,study_check TO tide_writer;
