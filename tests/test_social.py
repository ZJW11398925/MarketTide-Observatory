from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from discover import capture, monitor
from ingestion import bridge, catalog, runner, social
from ingestion.adapters import registry
from ingestion.contract import Batch, Reject, validate
from psycopg.types.json import Jsonb
from test_core import Database, fixture


class Social(Database):
    def setUp(self):
        super().setUp()
        self.admin.execute("TRUNCATE r13.discovery_query CASCADE")
        for d in fixture("review-examples")["definitions"]:
            if d["metric_id"].startswith("xiaohongshu."):
                catalog.publish(
                    self.admin,
                    dict(
                        d,
                        source_schema_version="xhs-detail-v1",
                        effective_from="2020-01-01T00:00:00Z",
                        window="24h",
                        unit="count",
                        deduplication="same",
                    ),
                )

    def test_detail_doc(self):
        p = fixture("examples")["xiaohongshu-detail"]
        r = p["records"][0]
        raw = dict(
            native_id="note-7",
            title=r["payload"]["title"],
            counts=dict(likedCount="1.2万+", collectedCount="0", commentCount=None),
        )
        ctx = dict(
            id=p["binding_id"],
            revision=0,
            upstream="note-7",
            target=r["evidence_url"],
            codec="xhs.poll_slot",
            version=1,
            state=dict(completed_slot=None),
            slot=r["observed_at"],
            definitions=catalog.snapshot(self.db, registry["xiaohongshu_detail"].capabilities),
        )
        batch = Batch(p, {r["record_key"]: raw})
        entry = social.detail(
            "xiaohongshu:note",
            dict(list(social.X_FIELDS.items())[:3]),
            "detail.interactInfo",
            "fixture-1",
            social.note,
            3600,
        )
        validate(batch, ctx, entry)
        for mutate in (
            lambda x: x["records"][1]["subject"].update(key="other"),
            lambda x: x["records"].pop(),
            lambda x: x.update(has_more=True),
        ):
            bad = deepcopy(batch)
            mutate(bad.page)
            with self.assertRaises(Reject):
                validate(bad, ctx, entry)

    def test_slot_and_permission(self):
        with self.db.transaction():
            bid = bridge.create(
                self.db,
                registry,
                "xiaohongshu_detail",
                "test",
                "note-7",
                "https://example.org/note/7",
                "campus-ai",
                "test",
                {},
                "fixture",
            )
        self.assertEqual(runner.run(self.db, registry), 1)
        self.assertEqual(self.count(), 0)
        first = self.db.execute("SELECT slot FROM r13.checkpoint").fetchone()["slot"]
        self.db.execute("UPDATE r13.binding SET paused=NULL,retry_at=NULL")
        ctx = runner.claim(self.db, bid, registry)
        self.assertEqual(datetime.fromisoformat(ctx["slot"]), first)
        entry = registry["xiaohongshu_detail"]

        def sample(c, n):
            return social.facts(
                c,
                dict(
                    native_id="note-7",
                    title="test",
                    counts=dict(likedCount=str(n), collectedCount="0", commentCount="", sharedCount="1.2万+"),
                ),
                c["slot"],
                c["slot"],
                "xiaohongshu:note",
                social.X_FIELDS,
            )

        runner.commit(self.db, ctx, sample(ctx, 3), entry)
        self.assertIsNone(runner.claim(self.db, bid, registry))
        rows = self.db.execute("SELECT * FROM r13.metric ORDER BY metric_id").fetchall()
        self.assertEqual([m["value"] for m in rows], [None, 0, 3, None])
        refs = [(m["evidence_id"], m["metric_id"]) for m in rows[1:3]]
        members = [r[1] + "@1" for r in refs]
        now = datetime.now(timezone.utc)
        rule = {
            "status": "approved",
            "pair": members,
            "operation": "trend",
            "reviewer": "fixture",
            "evidence_ref": "fixture",
            "group": ["test", 1],
            "method": "aligned@1",
            "from": (now - timedelta(hours=1)).isoformat(),
            "until": (now + timedelta(hours=1)).isoformat(),
        }
        methods = {"aligned@1": ("trend", "note", "count", "24h", "same")}

        def allowed(rule):
            policy = dict(status="reviewed", members=members, approved_comparisons=[rule])
            self.admin.execute(
                """INSERT INTO r13.comparison_group VALUES('test',1,%s)
                               ON CONFLICT(id,version) DO UPDATE SET policy=excluded.policy""",
                (Jsonb(policy),),
            )
            return catalog.permitted(self.db, refs, ("test", 1), "trend", methods)

        self.assertTrue(allowed(rule))
        for change in (
            dict(status="revoked"),
            dict(method="aligned@2"),
            dict(until=now.isoformat()),
            dict(operation="sum"),
        ):
            self.assertFalse(allowed(dict(rule, **change)))
        with patch("ingestion.runner.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(hours=1)
            ctx = runner.claim(self.db, bid, registry)
            runner.commit(self.db, ctx, sample(ctx, 1), entry)
        self.assertEqual(self.count("content"), 1)
        self.assertEqual(self.count("engagement_snapshot"), 2)

    def test_search(self):
        from verify_video import verify

        slot = datetime.now(timezone.utc)
        hit = dict(
            title="test",
            native_id="av123",
            url="https://www.bilibili.com/video/av123",
            counts={k: "1" for k in social.B_FIELDS},
            published=slot.isoformat(),
        )
        result = dict(built=slot.isoformat(), read_at=slot.isoformat(), route="/test", hits=[hit])
        args = self.db, "q", 1, "campus-ai", "t", "search", slot
        with patch("discover.public_results", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                capture(*args)
        with patch("discover.public_results", return_value=result):
            first = capture(*args)
            self.assertEqual(first, capture(*args))
            with self.assertRaisesRegex(Reject, "new_version_required"):
                capture(*args, terms=["other"])
        with patch("verify_video.public_results", return_value=result):
            verify(self.admin, "search")
        hid = self.db.execute("SELECT id FROM r13.discovery_hit").fetchone()["id"]
        with patch("ingestion.social.public_results", return_value=result):
            bid = monitor(self.db, hid, "fixture")
            self.assertEqual(bid, monitor(self.db, hid, "fixture"))
        for t in ("discovery_run", "discovery_hit", "handoff", "watchlist", "engagement_snapshot"):
            self.assertEqual(self.count(t), 1)
        with patch("discover.public_results", return_value=result):
            other = capture(self.db, "q2", 1, "campus-ai", "other", "search", slot)
        second = self.db.execute("SELECT id FROM r13.discovery_hit WHERE run_id=%s", (other,)).fetchone()[
            "id"
        ]
        with patch("discover.runner.run", return_value=0):
            with self.assertRaisesRegex(Reject, "monitoring_pending"):
                monitor(self.db, second, "fixture")
        self.assertEqual(self.count("handoff"), 1)
        with patch("ingestion.social.public_results", return_value=result):
            self.assertEqual(monitor(self.db, second, "fixture"), bid)
        self.assertEqual(self.count("content_topic"), 2)
        self.assertEqual(self.count("binding"), 1)
        self.db.execute("UPDATE r13.binding SET paused='outside_search_window'")
        with self.assertRaisesRegex(Reject, "monitoring_pending"):
            monitor(self.db, hid, "fixture")
