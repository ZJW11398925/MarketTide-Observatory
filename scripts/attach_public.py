"""Attach two reviewed public targets already installed in the local upstreams."""

import os

import psycopg
from ingestion import bridge, runner
from ingestion.adapters import api, registry
from ingestion.contract import require
from psycopg.rows import dict_row

COURSE = "https://github.com/microsoft/ai-agents-for-beginners/commits/main.atom"
PAPER = "https://www.sparkfun.com/sparkfun-paper-circuits-kit.html"


def attach(db, adapter, remote, target, market, topic, config, currency=None):
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (target,))
        prior = db.execute(
            """SELECT b.*,t.label,t.market FROM r13.binding b JOIN r13.topic t ON t.id=b.topic_id
                     WHERE adapter=%s AND instance='primary' AND (upstream=%s OR target=%s) AND ends IS NULL""",
            (adapter, remote, target),
        ).fetchall()
        if prior:
            require(
                len(prior) == 1
                and all(
                    prior[0][k] == v
                    for k, v in dict(
                        upstream=remote,
                        target=target,
                        market=market,
                        label=topic,
                        config=config,
                        currency=currency,
                        mode="v2_only",
                        enabled=True,
                        paused=None,
                    ).items()
                ),
                "binding_conflict",
            )
            bid = prior[0]["id"]
        else:
            bid = bridge.create(
                db,
                registry,
                adapter,
                "primary",
                remote,
                target,
                market,
                topic,
                config,
                "public metadata only; local research",
                currency,
            )
    require(not runner.run(db, registry, bid), "read_failed")
    count = db.execute(
        "SELECT count(*) n FROM r13.current_evidence WHERE binding_id=%s AND kind=%s",
        (bid, "offer.sample" if currency else "content.seen"),
    ).fetchone()["n"]
    require(count, "no_baseline")
    print(topic, count)


if __name__ == "__main__":
    (feed,) = [str(f["id"]) for f in api("feed", "/v1/feeds") if f["feed_url"] == COURSE]
    (watch,) = [k for k, w in api("watch", "/api/v1/watch").items() if w["url"] == PAPER]
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        attach(
            db,
            "miniflux",
            feed,
            COURSE,
            "campus-ai",
            "智能体课程更新",
            dict(producer="native", origin_platform="github"),
        )
        attach(
            db,
            "changedetection",
            watch,
            PAPER,
            "child-art-ai",
            "纸电路美术套装",
            dict(
                producer="native",
                origin_platform="sparkfun",
                time_basis="snapshot_time",
                processor="restock_diff",
                verified_offer=True,
                listing=dict(name="SparkFun Paper Circuits Kit", brand="SparkFun", shop="SparkFun"),
            ),
            "USD",
        )
