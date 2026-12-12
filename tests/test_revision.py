"""Regression cases from the independent review. Use only disposable databases."""

import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from threading import Barrier, Event
from unittest.mock import patch

from ingestion import adapters, bridge, catalog, runner, social, writer
from ingestion.adapters import readers, registry
from ingestion.contract import Reject, validate
from test_core import Database
from transition import transition
from verify_video import verify

URL = "https://example.org/a"
STAMP = 1700000000
LABEL = "In Stock: True - Price: 19.95"
VERIFIED = dict(processor="restock_diff", verified_offer=True)


def watch(kind, path, **kw):
    if kw.get("raw"):
        return LABEL
    if path.endswith("/history"):
        return {str(STAMP): 1}
    return dict(url=URL, processor="restock_diff")


class Revision(Database):
    def test_both_sides_damaged_before_upgrade(self):
        self.setup_source("watch", VERIFIED)
        with patch.object(adapters, "api", watch):
            self.assertEqual(runner.run(self.db, registry), 0)
        # Deliberate corruption only in this disposable database. The two
        # relational projections agree with each other but not the raw label.
        self.admin.execute("UPDATE public.observation SET price=NULL,in_stock=NULL")
        self.admin.execute("UPDATE r13.product_snapshot SET price=NULL,currency=NULL,in_stock=NULL")
        with self.assertRaisesRegex(Reject, "legacy_mismatch|audit_failed"):
            transition(self.db, self.sid, "audit", {})
        with self.assertRaises(Reject):
            bridge.switch(self.db, self.bid, "legacy")

    def setup_source(self, kind="feed", options=None, activate=True):
        self.sid = self.db.execute(
            """INSERT INTO source(kind,external_id,market,topic,url,currency)
            VALUES(%s,'21','campus-ai','test',%s,'USD') RETURNING id""",
            (kind, URL),
        ).fetchone()["id"]
        self.bid = bridge.stage(self.db, registry, readers, self.sid, options or {})
        if activate:
            bridge.backfill(self.db, self.bid, registry, readers, True)

    def feed(self, ids, target=URL):
        def api(kind, path, **kw):
            if "/entries?" not in path:
                return dict(feed_url=target)
            after = int(path.split("after_entry_id=")[1].split("&")[0])
            return dict(
                entries=[
                    dict(id=i, feed_id=21, title=target, published_at="2025-01-01T00:00:00Z", url=target)
                    for i in ids
                    if i > after
                ]
            )

        return patch.object(adapters, "api", api)

    def sync_feed(self, *ids, target=URL):
        with self.feed(ids, target):
            return runner.run(self.db, registry)

    def test_unverified_watch_never_loses_legacy_fields(self):
        self.setup_source("watch", activate=False)
        with self.assertRaisesRegex(Reject, "watch_policy"):
            bridge.backfill(self.db, self.bid, registry, readers, True)
        # Old dual rows can predate the migration gate.
        self.admin.execute("UPDATE r13.binding SET mode='dual'")
        with patch.object(adapters, "api", watch):
            self.assertEqual(runner.run(self.db, registry), 1)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.db.execute("SELECT cursor_value FROM source").fetchone()["cursor_value"], 0)

    def test_reference_mapping_independent_of_parser(self):
        self.setup_source("watch", VERIFIED)
        bad = dict(kind="page.change", source_label=LABEL)
        with patch.object(adapters, "api", watch), patch.object(adapters, "parse_watch", return_value=bad):
            self.assertEqual(runner.run(self.db, registry), 1)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.db.execute("SELECT cursor_value FROM source").fetchone()["cursor_value"], 0)
        transition(self.db, self.sid, "resume", {})
        with patch.object(adapters, "api", watch):
            self.assertEqual(runner.run(self.db, registry), 0)
        row = self.db.execute("SELECT price,in_stock FROM observation").fetchone()
        self.assertEqual(row, dict(price=Decimal("19.95"), in_stock=True))

    def test_staging_repair_with_existing_partial_batch(self):
        self.setup_source("watch", activate=False)
        self.db.execute(
            """INSERT INTO observation(source_id,external_key,observed_at,evidence_url,label,price,in_stock)
          VALUES(%s,%s,to_timestamp(%s),%s,%s,19.95,true)""",
            (self.sid, str(STAMP), STAMP, URL, LABEL),
        )
        self.db.execute("UPDATE source SET cursor_value=%s", (STAMP,))
        # Reproduce a page.change already committed by the previous implementation.
        with self.db.transaction():
            b = bridge.context(self.db, self.bid)
            row = self.db.execute("SELECT * FROM observation").fetchone()
            r, raw, missing = adapters.old_watch(b, row)
            obs = writer.store(
                self.db, b, [r], raw, missing, registry[b["adapter"]].capabilities, row["imported_at"]
            )
            self.db.execute(
                "INSERT INTO r13.legacy_observation_map(source_id,external_key,observation_id) VALUES(%s,%s,%s)",
                (self.sid, str(STAMP), obs["id"]),
            )
        with self.assertRaises(Reject):
            transition(self.db, self.sid, "dual", {})
        for _ in range(2):
            self.assertTrue(bridge.verified(transition(self.db, self.sid, "dual", VERIFIED)))
        self.assertEqual(self.count(), 1)
        self.assertEqual(self.count("projection"), 2)
        self.assertEqual(
            self.db.execute("SELECT price FROM r13.compatible_observation").fetchone()["price"],
            Decimal("19.95"),
        )
        with self.assertRaises(Reject):
            transition(self.db, self.sid, "dual", dict(processor="text_json_diff"))

    def test_exit_audits_common_prefix(self):
        self.setup_source()
        self.assertEqual(self.sync_feed(21), 0)
        bridge.switch(self.db, self.bid, "v2_only")
        self.assertTrue(bridge.verified(bridge.audit(self.db, self.bid)))
        self.assertEqual(self.sync_feed(21, 22), 0)
        self.assertEqual(transition(self.db, self.sid, "audit", {})["rows"], 1)
        self.assertEqual(self.count(), 2)
        self.admin.execute("""UPDATE r13.checkpoint SET state='{"entry_id":999}'""")
        self.assertFalse(bridge.verified(bridge.audit(self.db, self.bid)))
        self.admin.execute("""UPDATE r13.checkpoint SET state='{"entry_id":22}'""")
        self.admin.execute("UPDATE observation SET label='corrupt'")
        with self.assertRaisesRegex(Reject, "audit_failed"):
            transition(self.db, self.sid, "audit", {})

    def test_generation_changes_content_identity(self):
        self.setup_source()
        self.assertEqual(self.sync_feed(21), 0)
        new = URL + "/new"
        second = bridge.replace(
            self.db, registry, self.bid, datetime.now(timezone.utc), new, None, {}, "test"
        )
        self.assertEqual(self.sync_feed(21, target=new), 0)
        self.assertEqual(self.count("content"), 2)
        self.assertEqual(bridge.audit(self.db, self.bid)["scope"], "frozen")
        report = bridge.audit(self.db, second)
        self.assertTrue(bridge.verified(report))
        self.assertEqual(report["scope"], "independent")

    def test_reused_anchor_even_when_numeric_cursor_catches_up(self):
        self.setup_source()
        self.assertEqual(self.sync_feed(21), 0)

        def reused(kind, path, **kw):
            if "/entries?" not in path:
                return dict(feed_url=URL)
            return dict(
                entries=[
                    dict(id=21, feed_id=21, url=URL, title="unrelated", published_at="2025-01-01T00:00:00Z")
                ]
            )

        with patch.object(adapters, "api", reused):
            self.assertEqual(runner.run(self.db, registry), 1)
        self.assertEqual(
            self.db.execute("SELECT paused FROM r13.binding").fetchone()["paused"], "identity_conflict"
        )
        self.assertEqual(self.count(), 1)

    def test_legacy_tail_and_incomplete_watermark(self):
        self.setup_source()
        self.assertEqual(self.sync_feed(21), 0)
        bridge.switch(self.db, self.bid, "legacy")
        self.db.execute(
            """INSERT INTO observation(source_id,external_key,observed_at,evidence_url,label)
              VALUES(%s,'22',now(),%s,'new')""",
            (self.sid, URL),
        )
        with self.assertRaisesRegex(Reject, "audit_failed"):
            transition(self.db, self.sid, "dual", {})
        self.db.execute("UPDATE source SET cursor_value=22")
        report = transition(self.db, self.sid, "dual", {})
        self.assertEqual((report["scope"], report["rows"]), ("full", 2))

    def test_post_projection_failure_and_lost_acknowledgement(self):
        self.setup_source()
        advance = bridge.advance

        def fail_after_write(*args):
            advance(*args)
            raise TimeoutError

        with self.feed([21, 22]), patch.object(bridge, "advance", fail_after_write):
            self.assertEqual(runner.run(self.db, registry), 1)
        self.assertEqual(
            [self.count(t) for t in ("evidence", "content", "legacy_observation_map")], [0, 0, 0]
        )
        self.assertEqual(transition(self.db, self.sid, "audit", {})["max_key"], 0)
        transition(self.db, self.sid, "resume", {})
        real = runner.commit

        def lost_reply(*args):
            real(*args)
            raise TimeoutError

        with patch.object(runner, "commit", lost_reply):
            self.assertEqual(self.sync_feed(21, 22), 1)
        self.assertEqual(self.sync_feed(21, 22), 0)
        self.assertEqual(transition(self.db, self.sid, "audit", {})["max_key"], 22)
        self.assertEqual(self.count(), 2)

    def test_slow_reader_does_not_block_another_binding(self):
        self.setup_source()
        with self.db.transaction():
            other = bridge.create(
                self.db, registry, "miniflux", "other", "21", URL, "campus-ai", "second", {}, "test"
            )
        pending, release = Event(), Event()

        def slow(kind, path, **kw):
            if "/entries?" not in path:
                return dict(
                    feed_url=URL,
                    parsing_error_message="fixture warning" if kw["instance"] == "primary" else None,
                )
            if kw["instance"] == "primary":
                pending.set()
                if not release.wait(10):
                    raise TimeoutError
            return dict(
                entries=[dict(id=21, feed_id=21, url=URL, title="cache", published_at="2025-01-01T00:00:00Z")]
            )

        worker = self.connection()
        with patch.object(adapters, "api", slow), ThreadPoolExecutor(1) as pool:
            result = pool.submit(runner.run, worker, registry, self.bid)
            try:
                self.assertTrue(pending.wait(5))
                with self.db.transaction():
                    self.db.execute("SELECT id FROM r13.binding WHERE id=%s FOR UPDATE NOWAIT", (self.bid,))
                self.assertEqual(runner.run(self.db, registry, other), 0)
                self.assertEqual(self.count(), 1)
            finally:
                release.set()
            self.assertEqual(result.result(), 1)
        self.assertEqual(self.count(), 2)
        self.assertEqual(
            self.db.execute("SELECT issues FROM r13.binding WHERE id=%s", (self.bid,)).fetchone()["issues"],
            ["upstream_fetch_failed"],
        )
        self.assertTrue(bridge.verified(bridge.audit(self.db, other)))

    def test_reverse_or_reused_ids_pause(self):
        self.setup_source()
        self.assertEqual(self.sync_feed(21), 0)
        for ids in [(11,), (11, 22)]:
            self.assertEqual(self.sync_feed(*ids), 1)
            self.assertEqual(
                self.db.execute("SELECT paused FROM r13.binding").fetchone()["paused"], "identity_conflict"
            )
            self.assertEqual(self.count(), 1)
            transition(self.db, self.sid, "resume", {})

    def test_config_change_fences_old_claim(self):
        self.setup_source()
        ctx = runner.claim(self.db, self.bid, registry)
        entry = registry["miniflux"]
        with self.feed([21]):
            batch = entry.read(ctx)
        self.admin.execute(
            "UPDATE r13.binding SET config=jsonb_build_object('producer','other'),currency='CNY'"
        )
        self.admin.execute("UPDATE source SET currency='CNY'")
        with self.assertRaisesRegex(Reject, "stale_lease"):
            runner.commit(self.db, ctx, batch, entry)
        runner.fail(self.db, ctx, Reject("transient"))
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("incident"), 0)

    def test_candidate_isolation_and_concurrent_activation(self):
        self.setup_source("watch", dict(processor="text_json_diff"))

        def ordinary(kind, path, **kw):
            result = watch(kind, path, **kw)
            if isinstance(result, dict) and "processor" in result:
                result["processor"] = "text_json_diff"
            return result

        with patch.object(adapters, "api", ordinary):
            runner.run(self.db, registry)
        oid = self.db.execute("SELECT id FROM r13.observation").fetchone()["id"]
        entry = registry["changedetection"]
        new = replace(
            entry,
            capabilities=replace(entry.capabilities, parser="review-2"),
            reparse=lambda raw, c: adapters.parse_watch(raw, dict(c, config=VERIFIED)),
        )
        self.assertEqual(writer.reparse(self.db, self.bid, oid, new, 1), 2)
        self.assertEqual(self.count("watchlist"), 0)
        self.assertEqual(self.count("binding_offer"), 0)
        bridge.switch(self.db, self.bid, "v2_only")
        gate = Barrier(2)

        def switch(db):
            gate.wait(timeout=10)
            try:
                return writer.reparse(db, self.bid, oid, new, 1, activate=True)
            except Reject as e:
                return str(e)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(switch, [self.connection(), self.connection()]))
        self.assertCountEqual(results, [2, "stale_projection"])
        self.assertEqual(self.count("watchlist"), 1)
        self.assertEqual(self.count("product_snapshot"), 1)
        self.assertTrue(bridge.verified(bridge.audit(self.db, self.bid)))
        writer.reparse(self.db, self.bid, oid, new, 2, activate=True, restore=1)
        self.assertEqual(self.count("watchlist"), 0)
        self.assertTrue(bridge.verified(bridge.audit(self.db, self.bid)))
        self.assertEqual(self.count(), 1)

    def test_detail_time(self):
        ctx = dict(
            id="00000000-0000-4000-8000-000000000003",
            revision=0,
            upstream="note-7",
            target=URL,
            codec="xhs.poll_slot",
            version=1,
            state=dict(completed_slot=None),
            slot="2026-12-12T01:00:00Z",
            definitions=[
                dict(
                    metric_id="xiaohongshu." + k,
                    version=1,
                    valid_from=datetime(2020, 1, 1, tzinfo=timezone.utc),
                    valid_to=None,
                )
                for k in social.X_FIELDS.values()
            ],
        )
        raw = dict(native_id="note-7", title="test", counts=dict(likedCount="1"))
        for time in ("2021-01-01T00:00:00Z", "2026-12-12T02:00:00Z"):
            batch = social.facts(ctx, raw, time, ctx["slot"], "xiaohongshu:note", social.X_FIELDS)
            with self.assertRaisesRegex(Reject, "slot"):
                validate(batch, ctx, registry["xiaohongshu_detail"])

    def test_display_source(self):
        ts = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=10))
        body = f"""<rss><channel><lastBuildDate>{ts}</lastBuildDate><item><title>demo</title>
        <link>https://www.bilibili.com/video/av123</link><pubDate>{ts}</pubDate>
        <description>Play: 1.2万+ Favorite: 42&lt;br/&gt;Danmaku: 0 Comment: 3&lt;br/&gt;&lt;br/&gt;Play: 999</description>
        </item></channel></rss>"""
        with patch("ingestion.social.urlopen", return_value=io.BytesIO(body.encode())):
            hit = social.public_results("tutorial")["hits"][0]
        self.assertEqual(hit["counts"]["Play"], "1.2万+")
        self.assertEqual(
            social.reading(hit["counts"]["Play"]), dict(quality="display", value=None, raw="1.2万+")
        )

    def test_catalog_upgrade_actual_reader(self):
        t = datetime.now(timezone.utc) - timedelta(minutes=10)

        def data(at):
            hit = dict(
                title="test",
                native_id="av123",
                url="https://www.bilibili.com/video/av123",
                counts={k: "1" for k in social.B_FIELDS},
                published=t.isoformat(),
            )
            return dict(built=at.isoformat(), read_at=at.isoformat(), route="/test", hits=[hit])

        with patch("verify_video.public_results", return_value=data(t)):
            verify(self.admin, "tutorials")
        with self.db.transaction():
            bid = bridge.create(
                self.db,
                registry,
                "rsshub_video",
                "local",
                "av123",
                data(t)["hits"][0]["url"],
                "campus-ai",
                "t",
                dict(keyword="tutorials"),
                "test",
            )

        def sample(at):
            with patch("ingestion.social.public_results", return_value=data(at)):
                self.assertEqual(runner.run(self.db, registry, bid), 0)

        sample(t)
        d = self.admin.execute(
            "SELECT * FROM r13.metric_definition WHERE metric_id='bilibili.plays'"
        ).fetchone()
        boundary = t + timedelta(minutes=2)
        catalog.publish(
            self.admin,
            dict(
                d["definition"],
                metric_id=d["metric_id"],
                definition_version=2,
                source_schema_version=d["source_version"],
                definition_status="active",
                effective_from=boundary.isoformat(),
                effective_to=None,
                supersedes_version=1,
            ),
        )
        sample(boundary - timedelta(seconds=1))
        sample(boundary)
        sample(boundary + timedelta(seconds=1))
        versions = self.db.execute(
            "SELECT version FROM r13.metric WHERE metric_id='bilibili.plays' ORDER BY evidence_id"
        )
        self.assertEqual([r["version"] for r in versions], [1, 1, 2, 2])
