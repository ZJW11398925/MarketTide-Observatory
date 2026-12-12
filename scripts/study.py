"""Fixed 14-day panel. One invocation per 6h slot, no synthetic catch-up."""

import argparse
import json
import os
from datetime import timedelta
from pathlib import Path

import psycopg
from discover import capture
from ingestion.contract import require
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

PLAN = Path(__file__).with_name("markets.json")


def begin(db, code, plan):
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("study:" + code,))
        prior = db.execute("SELECT plan FROM r13.study WHERE code=%s", (code,)).fetchone()
        if prior:
            require(prior["plan"] == plan, "study_frozen")
            return
        ids = set()
        for market, scope in plan.items():
            require(scope["monitor"] and scope["themes"], "empty_plan")
            for topic, target in scope["monitor"]:
                if target.startswith("/"):
                    target = os.getenv("RSSHUB_URL", "http://rsshub:1200").rstrip("/") + target
                matches = db.execute(
                    """SELECT b.id FROM r13.binding b JOIN r13.topic t ON t.id=b.topic_id
                    WHERE t.market=%s AND t.label=%s AND b.target=%s AND b.enabled AND b.ends IS NULL
                    AND b.mode IN ('dual','v2_only')""",
                    (market, topic, target),
                ).fetchall()
                require(len(matches) == 1 and matches[0]["id"] not in ids, "ambiguous_or_missing_binding")
                ids.add(matches[0]["id"])
        require(ids, "empty_plan")
        db.execute("INSERT INTO r13.study VALUES(%s,clock_timestamp(),%s)", (code, Jsonb(plan)))
        for bid in ids:
            db.execute("INSERT INTO r13.study_member VALUES(%s,%s)", (code, bid))


def check(db, code):
    # Server time determines eligibility. A retry can't overwrite the first check.
    with db.transaction():
        row = db.execute(
            """SELECT plan,starts,starts+interval '336 hours' AS ends,
                      floor(extract(epoch FROM now()-starts)/21600)::int AS slot
                      FROM r13.study WHERE code=%s""",
            (code,),
        ).fetchone()
        require(row and row["slot"] >= 0, "unknown_study")
        slot = row["slot"]
        if slot >= 56:
            return row
        db.execute(
            """WITH health AS (
          SELECT b.*,coalesce(b.upstream_checked,
              (SELECT max(observed_at) FROM r13.observation WHERE binding_id=b.id)) AS sampled
          FROM r13.study_member m JOIN r13.binding b ON b.id=m.binding_id WHERE m.study=%s)
          INSERT INTO r13.study_check
          SELECT %s,id,%s,now(),last_success,sampled,
            CASE WHEN NOT enabled OR ends IS NOT NULL OR mode NOT IN ('dual','v2_only') THEN 'inactive'
                 WHEN paused IS NOT NULL OR last_error IS NOT NULL THEN coalesce(paused,last_error)
                 WHEN last_success IS NULL OR last_success NOT BETWEEN now()-interval '20 minutes' AND now()
                     THEN 'sync_stale'
                 WHEN sampled IS NULL OR sampled NOT BETWEEN now()-CASE adapter
                    WHEN 'changedetection' THEN interval '30 hours'
                    WHEN 'miniflux' THEN interval '6 hours' ELSE interval '90 minutes' END AND now()
                     THEN 'source_stale' END
          FROM health ON CONFLICT DO NOTHING""",
            (code, code, slot),
        )
        return row


def sample(db, code):
    row = check(db, code)
    slot = row["slot"]
    print(code, row["starts"], row["ends"], "slot", slot if slot < 56 else "finished", flush=True)
    if slot >= 56:
        return 0
    errors = 0
    # Query A and B rotate together. Repeat each query once per day for a 4-theme plan.
    for market, scope in row["plan"].items():
        key, topic, keyword, terms = scope["themes"][slot % len(scope["themes"])]
        try:
            run = capture(
                db,
                code + "-" + key,
                1,
                market,
                topic,
                keyword,
                row["starts"] + timedelta(hours=6 * slot),
                terms,
            )
            print(
                key,
                run,
                db.execute("SELECT count(*) AS n FROM r13.discovery_hit WHERE run_id=%s", (run,)).fetchone()[
                    "n"
                ],
            )
        except Exception as e:
            errors += 1
            print(key, "failed", type(e).__name__)
    return errors


def report(db, code):
    """Read only the fixed panel. Keep pre-window price anchors separate from changes."""
    queries = {
        "coverage": """SELECT market,day,since,until,until>now() AS partial,sources,due,checked,
                   healthy,coverage_pct,new_content FROM r13.study_coverage
                   JOIN r13.study_content USING(study,day,market,since) WHERE study=%s ORDER BY day,market""",
        "interaction": """SELECT d.day,t.market,b.upstream,s.metric_id,s.version,
                    min(s.observed_at) AS first_at,max(s.observed_at) AS last_at,count(*) AS samples,
                    count(s.delta) FILTER(WHERE previous_at>=d.since) AS comparable_steps,
                    CASE WHEN count(s.delta) FILTER(WHERE previous_at>=d.since)=count(*)-1
                         THEN sum(s.delta) FILTER(WHERE previous_at>=d.since) END AS within_day_delta
                 FROM r13.study_days d JOIN r13.study_member m USING(study)
                 JOIN r13.binding b ON b.id=m.binding_id JOIN r13.topic t ON t.id=b.topic_id
                 JOIN r13.metric_steps s ON s.binding_id=b.id AND s.observed_at>=d.since AND s.observed_at<d.until
                 WHERE d.study=%s AND s.observed_at<=now()
                 GROUP BY d.day,t.market,b.id,s.content_id,s.metric_id,s.version
                 ORDER BY 1,2,3,4,5""",
        "prices": """WITH points AS (
                   SELECT t.market,b.target,p.offer_id,p.observed_at,p.price,p.currency,p.evidence_id,
                       p.observed_at<s.starts AS baseline,
                       CASE WHEN p.previous_at>=s.starts THEN p.delta END AS within_study_delta,
                       row_number() OVER (PARTITION BY b.id,p.offer_id,p.currency,p.observed_at<s.starts
                           ORDER BY p.observed_at DESC,p.evidence_id DESC) AS position
                   FROM r13.study s JOIN r13.study_member m ON m.study=s.code
                   JOIN r13.binding b ON b.id=m.binding_id JOIN r13.topic t ON t.id=b.topic_id
                   JOIN r13.price_steps p ON p.binding_id=b.id
                   WHERE s.code=%s AND p.observed_at<s.starts+interval '336 hours' AND p.observed_at<=now())
                   SELECT * FROM points WHERE NOT baseline OR position=1 ORDER BY market,target,observed_at""",
    }
    with db.transaction():
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        require(db.execute("SELECT 1 FROM r13.study WHERE code=%s", (code,)).fetchone(), "unknown_study")
        return {key: db.execute(sql, (code,)).fetchall() for key, sql in queries.items()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("code")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--begin", action="store_true", help="Freeze the reviewed list before sampling")
    actions.add_argument("--report", action="store_true", help="Read the panel without sampling")
    args = parser.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        if args.report:
            print(json.dumps(report(db, args.code), ensure_ascii=False, default=str, indent=2))
            raise SystemExit(0)
        if args.begin:
            begin(db, args.code, json.loads(PLAN.read_text(encoding="utf8")))
        raise SystemExit(sample(db, args.code))
