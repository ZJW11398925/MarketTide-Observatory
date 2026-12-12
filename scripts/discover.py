"""Single-page public discovery. No inference of platform rank from a result position."""

import argparse
import os
from datetime import datetime, timezone

import psycopg
from ingestion import bridge, runner
from ingestion.adapters import registry
from ingestion.contract import digest, require
from ingestion.social import VERSION, public_results
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def capture(db, code, version, market, topic, keyword, slot, terms=()):
    require(slot.tzinfo is not None and (keyword or terms), "scope")
    kind = "search" if keyword else "hot"
    spec = dict(
        keyword=keyword,
        order="pubdate" if keyword else "route_order",
        view="public",
        region="unknown",
        keep=list(terms),
        producer=VERSION,
        page=1,
        limit=30,
    )
    with db.transaction():
        db.execute(
            """INSERT INTO r13.discovery_query VALUES(%s,%s,%s,%s,'bilibili',%s,%s,
                      'public result sample; local research only') ON CONFLICT DO NOTHING""",
            (code, version, market, topic, kind, Jsonb(spec)),
        )
        q = db.execute(
            "SELECT * FROM r13.discovery_query WHERE code=%s AND version=%s", (code, version)
        ).fetchone()
        require(
            (q["spec"], q["market"], q["topic"], q["kind"]) == (spec, market, topic, kind),
            "new_version_required",
        )
        prior = db.execute(
            "SELECT * FROM r13.discovery_run WHERE code=%s AND version=%s AND slot=%s", (code, version, slot)
        ).fetchone()
        if prior and prior["status"] != "failed":
            return prior["id"]
    try:
        data = public_results(keyword)
    except Exception as exc:
        db.execute(
            """INSERT INTO r13.discovery_run(code,version,slot,status,page_limit,error)
                      VALUES(%s,%s,%s,'failed',1,%s) ON CONFLICT DO NOTHING""",
            (code, version, slot, type(exc).__name__),
        )
        raise
    with db.transaction():
        row = db.execute(
            """INSERT INTO r13.discovery_run AS r(code,version,slot,observed_at,built_at,status,
            page_limit,returned,source_path) VALUES(%s,%s,%s,%s,%s,'partial',1,%s,%s)
            ON CONFLICT(code,version,slot) DO UPDATE SET observed_at=excluded.observed_at,
            built_at=excluded.built_at,status=excluded.status,returned=excluded.returned,
            source_path=excluded.source_path,error=NULL WHERE r.status='failed' RETURNING id""",
            (code, version, slot, data["read_at"], data["built"], len(data["hits"]), data["route"]),
        ).fetchone()
        if not row:
            return db.execute(
                "SELECT id FROM r13.discovery_run WHERE code=%s AND version=%s AND slot=%s",
                (code, version, slot),
            ).fetchone()["id"]
        for pos, hit in enumerate(data["hits"], 1):
            if terms and not any(t.casefold() in hit["title"].casefold() for t in terms):
                continue
            db.execute(
                """INSERT INTO r13.discovery_hit(run_id,page_number,position,rank_basis,native_id,
                       title,evidence_url,source,source_hash) VALUES(%s,1,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    row["id"],
                    pos,
                    "RSSHub page order / " + spec["order"],
                    hit.get("native_id"),
                    hit["title"],
                    hit.get("url"),
                    Jsonb(hit),
                    digest([data["route"], data["built"], pos, hit]),
                ),
            )
        return row["id"]


def monitor(db, hit_id, reviewer):
    with db.transaction():
        h = db.execute(
            """SELECT h.*,q.market,q.topic,q.spec,q.rights FROM r13.discovery_hit h
            JOIN r13.discovery_run r ON h.run_id=r.id JOIN r13.discovery_query q USING(code,version)
            WHERE h.id=%s AND q.kind='search' AND q.platform='bilibili'""",
            (hit_id,),
        ).fetchone()
        require(h and h["native_id"] and h["evidence_url"] and reviewer.strip(), "missing_identity")
        key = h["native_id"]
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("rsshub_video:" + key,))
        b = db.execute(
            """SELECT id,target,enabled,paused,mode FROM r13.binding WHERE adapter='rsshub_video' AND instance='local'
            AND upstream=%s AND ends IS NULL""",
            (key,),
        ).fetchone()
        if b:
            require(b["target"] == h["evidence_url"], "target_changed")
            require(b["enabled"] and not b["paused"] and b["mode"] == "v2_only", "monitoring_pending")
            bid = b["id"]
            if db.execute(
                "SELECT 1 FROM r13.handoff WHERE hit_id=%s AND binding_id=%s", (hit_id, bid)
            ).fetchone():
                return bid
        else:
            bid = bridge.create(
                db,
                registry,
                "rsshub_video",
                "local",
                key,
                h["evidence_url"],
                h["market"],
                h["topic"],
                dict(
                    keyword=h["spec"]["keyword"],
                    producer="rsshub",
                    origin_platform="bilibili",
                    time_basis="cached_search_read",
                ),
                h["rights"],
            )
        revision = db.execute("SELECT revision FROM r13.checkpoint WHERE binding_id=%s", (bid,)).fetchone()[
            "revision"
        ]
    failures = runner.run(db, registry, bid)
    with db.transaction():
        ready = db.execute(
            """SELECT 1 FROM r13.binding b JOIN r13.checkpoint cp ON cp.binding_id=b.id
               WHERE b.id=%s AND cp.revision>%s AND b.enabled AND b.ends IS NULL
                 AND b.mode='v2_only' AND b.paused IS NULL AND b.last_error IS NULL FOR UPDATE OF b""",
            (bid, revision),
        ).fetchone()
        c = db.execute(
            """SELECT DISTINCT cs.content_id FROM r13.content_seen cs JOIN r13.current_evidence e
              ON cs.evidence_id=e.id JOIN r13.content c ON c.id=cs.content_id WHERE e.binding_id=%s
              AND c.namespace='bilibili:video' AND c.native_key=%s""",
            (bid, key),
        ).fetchone()
        require(ready and c and not failures, "monitoring_pending")
        db.execute(
            "INSERT INTO r13.topic(market,label) VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (h["market"], h["topic"]),
        )
        db.execute(
            """INSERT INTO r13.content_topic(content_id,topic_id,basis)
               SELECT %s,id,'reviewed_handoff' FROM r13.topic WHERE market=%s AND label=%s ON CONFLICT DO NOTHING""",
            (c["content_id"], h["market"], h["topic"]),
        )
        db.execute(
            "INSERT INTO r13.handoff(hit_id,binding_id,content_id,reviewed_by) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (hit_id, bid, c["content_id"], reviewer),
        )
    return bid


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="action", required=True)
    search = sub.add_parser("capture")
    search.add_argument("code")
    search.add_argument("version", type=int)
    search.add_argument("market", choices=["campus-ai", "child-art-ai"])
    search.add_argument("topic")
    search.add_argument("--keyword")
    search.add_argument("--keep", action="append", default=[])
    promote = sub.add_parser("monitor")
    promote.add_argument("hit", type=int)
    promote.add_argument("reviewer")
    args = p.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        if args.action == "capture":
            slot = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
            print(
                capture(db, args.code, args.version, args.market, args.topic, args.keyword, slot, args.keep)
            )
        else:
            print(monitor(db, args.hit, args.reviewer))
