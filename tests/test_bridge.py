from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

import psycopg
from ingestion import adapters, bridge, runner, writer
from ingestion.adapters import readers, registry
from ingestion.contract import Reject, validate
from test_core import Database, fixture
from transition import transition


class Bridge(Database):
    def source(self, kind="feed", options=None):
        self.sid = self.db.execute(
            """INSERT INTO source(kind,external_id,market,topic,url,currency)
            VALUES(%s,'21','campus-ai','test','https://example.org/a','USD') RETURNING id""",
            (kind,),
        ).fetchone()["id"]
        self.bid = bridge.stage(self.db, registry, readers, self.sid, options or {})
        return bridge.backfill(self.db, self.bid, registry, readers, True)

    def entries(self, n=1, **fields):
        return [
            dict(
                dict(
                    id=i,
                    feed_id=21,
                    title="A",
                    published_at="2025-01-01T00:00:00Z",
                    url="https://example.org/a",
                ),
                **fields,
            )
            for i in range(21, 21 + n)
        ]

    def fake(self, kind, path, **kwargs):
        if "/entries?" in path:
            cursor = int(path.split("after_entry_id=")[1].split("&")[0])
            return dict(entries=[x for x in self.rows if x["id"] > cursor][:100])
        return dict(feed_url="https://example.org/a")

    def test_instances_and_paging(self):
        self.source(options={"producer": "werss"})
        with self.db.transaction():
            bridge.create(
                self.db,
                registry,
                "miniflux",
                "second",
                "21",
                "https://example.org/a",
                "campus-ai",
                "test",
                dict(producer="rsshub"),
                "test",
            )
        self.rows = self.entries(101)
        self.rows[-1]["published_at"] = "2021-01-01T00:00:00Z"
        with patch.object(adapters, "api", self.fake):
            self.assertEqual(runner.run(self.db, registry), 0)
            self.assertEqual(runner.run(self.db, registry), 0)
        self.assertEqual(self.count("content"), 202)
        self.assertEqual(self.count("legacy_observation_map"), 101)
        self.assertEqual(transition(self.db, self.sid, "audit", {})["rows"], 101)

    def test_incompatible(self):
        self.source()
        for field in ("title", "published_at"):
            self.rows = self.entries(2)
            self.rows[1][field] = None
            with patch.object(adapters, "api", self.fake):
                self.assertEqual(runner.run(self.db, registry), 1)
            self.assertEqual(self.count(), 0)
            self.assertEqual(transition(self.db, self.sid, "audit", {})["max_key"], 0)
            transition(self.db, self.sid, "resume", {})
        bridge.switch(self.db, self.bid, "v2_only")
        with patch.object(adapters, "api", self.fake):
            self.assertEqual(runner.run(self.db, registry), 0)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.count("legacy_observation_map"), 0)
        self.assertFalse(self.db.execute("SELECT enabled FROM source").fetchone()["enabled"])

    def test_rollback_and_catchup(self):
        self.source()
        self.rows = self.entries()
        with patch.object(adapters, "api", self.fake):
            self.assertEqual(runner.run(self.db, registry), 0)
        bridge.switch(self.db, self.bid, "legacy")
        self.assertIsNone(runner.claim(self.db, self.bid, registry))
        self.db.execute(
            """INSERT INTO observation(source_id,external_key,observed_at,evidence_url,label,evidence_grade)
                       VALUES(%s,'23',now(),'https://example.org/b','test','B')""",
            (self.sid,),
        )
        self.db.execute("UPDATE source SET cursor_value=23")
        bridge.backfill(self.db, self.bid, registry, readers, size=1)
        self.db.execute(
            """INSERT INTO observation(source_id,external_key,observed_at,evidence_url,label,evidence_grade)
                       VALUES(%s,'22',now(),'https://example.org/b','late','A')""",
            (self.sid,),
        )
        for _ in range(2):
            self.assertEqual(transition(self.db, self.sid, "dual", {})["rows"], 3)
        self.assertEqual(self.count(), 3)
        self.admin.execute("UPDATE public.observation SET label='corrupt' WHERE external_key='22'")
        with self.assertRaisesRegex(Reject, "audit_failed"):
            transition(self.db, self.sid, "audit", {})

    def test_reparse_event_and_generation(self):
        self.source("watch", dict(verified_offer=True))
        stamp = 1700000000

        def fake(kind, path, **kwargs):
            if kwargs.get("raw"):
                return "In Stock: None - Price: 0"
            if path.endswith("/history"):
                return {str(stamp): 1}
            return dict(url="https://example.org/a", processor="restock_diff")

        with patch.object(adapters, "api", fake):
            self.assertEqual(runner.run(self.db, registry), 0)
        self.assertEqual(transition(self.db, self.sid, "audit", {})["rows"], 1)
        entry = registry["changedetection"]
        obs = self.db.execute("SELECT * FROM r13.observation").fetchone()
        self.assertEqual(self.db.execute("SELECT price FROM r13.product_snapshot").fetchone()["price"], 0)
        ev = self.db.execute("SELECT id FROM r13.current_evidence").fetchone()["id"]
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.admin.execute("INSERT INTO r13.event(title,at,confirmed) VALUES('test',now(),true)")
        self.admin.execute(
            "INSERT INTO r13.event(title,at,confirmed,primary_evidence) VALUES('test',now(),true,%s)", (ev,)
        )
        entry = replace(
            entry,
            capabilities=replace(entry.capabilities, parser="restock-2"),
            reparse=lambda raw, c: dict(kind="page.change", source_label=raw["label"]),
        )
        args = self.db, self.bid, obs["id"], entry
        for _ in range(2):
            self.assertEqual(writer.reparse(*args, 1), 2)
        with self.assertRaisesRegex(Reject, "compatibility_freeze"):
            writer.reparse(*args, 1, activate=True)
        bridge.switch(self.db, self.bid, "v2_only")
        writer.reparse(*args, 1, activate=True)
        with self.assertRaisesRegex(Reject, "stale_projection"):
            writer.reparse(*args, 1, activate=True)
        self.assertEqual(self.count("current_evidence"), 1)
        self.assertEqual(self.count("event"), 1)
        self.assertEqual(self.count("evidence"), 2)
        self.assertEqual(self.count(), 1)
        writer.reparse(*args, 2, activate=True, restore=1)
        self.assertEqual(
            self.db.execute("SELECT state FROM r13.checkpoint").fetchone()["state"], dict(timestamp=stamp)
        )
        old = runner.claim(self.db, self.bid, registry)
        with patch.object(adapters, "api", fake):
            batch = entry.read(old)
        new = bridge.replace(
            self.db,
            registry,
            self.bid,
            datetime.fromtimestamp(stamp + 1, timezone.utc),
            "https://example.org/b",
            "USD",
            dict(verified_offer=True),
            "test",
        )
        with self.assertRaisesRegex(Reject, "stale_lease"):
            runner.commit(self.db, old, batch, entry)
        ctx = runner.claim(self.db, new, registry)

        def changed(kind, path, **kwargs):
            if path.endswith("/history"):
                return {str(stamp): 1, str(stamp + 1): 2}
            if not kwargs.get("raw"):
                return dict(url="https://example.org/b", processor="restock_diff")
            return fake(kind, path, **kwargs)

        with patch.object(adapters, "api", changed):
            runner.commit(self.db, ctx, entry.read(ctx), registry["changedetection"])
        self.assertEqual(self.count("offer"), 2)
        self.assertEqual(self.count(), 2)
        self.check_manual_review()

    def check_manual_review(self):
        self.source("feed")
        self.rows = self.entries()
        with patch.object(adapters, "api", self.fake):
            self.assertEqual(runner.run(self.db, registry, self.bid), 0)
        db = self.admin
        db.execute("""INSERT INTO r13.topic(market,label) VALUES('child-art-ai','other')""")
        db.execute("""INSERT INTO r13.content_topic(content_id,topic_id,basis)
                   SELECT c.id,t.id,'manual' FROM r13.content c CROSS JOIN r13.topic t WHERE label='other'""")
        self.assertEqual(self.count("content_topic"), 2)
        db.execute("INSERT INTO r13.event_content SELECT e.id,c.id FROM r13.event e CROSS JOIN r13.content c")
        with self.assertRaises(psycopg.errors.UniqueViolation):
            db.execute("INSERT INTO r13.event_content SELECT * FROM r13.event_content")
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            db.execute("INSERT INTO r13.event_content SELECT id,-1 FROM r13.event")
        db.execute("""INSERT INTO r13.event_evidence SELECT e.id,c.id FROM r13.event e
                   CROSS JOIN r13.current_evidence c WHERE c.id<>e.primary_evidence""")
        self.assertEqual(self.count("event_sources"), 3)
        db.execute("""INSERT INTO r13.product_review(offer_id,peer_id,evidence_id,peer_evidence,
                      product_id,decision,reviewer,reason)
                      SELECT a.offer_id,b.offer_id,a.evidence_id,b.evidence_id,o.product_id,
                      'confirmed','fixture','same test model and pack'
                      FROM r13.product_snapshot a JOIN r13.product_snapshot b ON a.evidence_id>b.evidence_id
                      JOIN r13.offer o ON b.offer_id=o.id""")
        self.assertEqual(
            db.execute("SELECT count(DISTINCT resolved_product_id) n FROM r13.reviewed_offer").fetchone()[
                "n"
            ],
            1,
        )
        db.execute("""INSERT INTO r13.event_product SELECT DISTINCT e.id,o.resolved_product_id
                      FROM r13.event e CROSS JOIN r13.reviewed_offer o""")
        self.assertEqual(self.count("event_product"), 1)

    def test_real_schema_examples(self):
        for name, p in fixture("examples").items():
            if name.startswith("xiaohongshu"):
                continue
            r = p["records"][0]
            key = r["record_key"]
            is_feed = "miniflux" in name
            entry = registry["miniflux" if is_feed else "changedetection"]
            ctx = dict(
                id=p["binding_id"],
                revision=0,
                state=entry.codec.initial,
                codec=entry.codec.name,
                version=1,
                currency="USD",
                config=dict(verified_offer=True),
                instance="demo",
                target=r["evidence_url"],
                upstream=r["subject"]["namespace"].split(":")[-1] if is_feed else r["subject"]["key"],
            )
            raw = (
                dict(
                    id=int(key),
                    title=r["payload"]["title"],
                    published_at=r["payload"]["published_at"],
                    url=r["evidence_url"],
                )
                if is_feed
                else dict(timestamp=int(key), label=r["payload"]["source_label"])
            )
            validate(adapters.Batch(p, {key: raw}), ctx, entry)
            empty = dict(p, records=[])
            with self.assertRaises(Reject):
                validate(adapters.Batch(empty, {}), ctx, entry)
            empty["next_checkpoint"] = dict(p["next_checkpoint"], state=entry.codec.initial)
            validate(adapters.Batch(empty, {}), ctx, entry)

    def test_source_replay_conflict(self):
        self.source()
        self.rows = self.entries()
        with patch.object(adapters, "api", self.fake):
            ctx = runner.claim(self.db, self.bid, registry)
            entry = registry["miniflux"]
            batch = entry.read(ctx)
            runner.commit(self.db, ctx, batch, entry)
        raw = batch.sources["21"]
        records = batch.page["records"]
        with self.db.transaction():
            writer.store(self.db, ctx, records, raw, (), entry.capabilities)
        with self.assertRaisesRegex(Reject, "identity_conflict"), self.db.transaction():
            writer.store(self.db, ctx, records, dict(raw, title="other"), (), entry.capabilities)
        self.assertEqual(self.count(), 1)

    def test_gap_and_unknown_currency(self):
        raw = {"label": "In Stock: None - Price: 19.95"}
        self.assertIsNone(
            adapters.parse_watch(raw, dict(currency=None, config={"verified_offer": True}))["price"]
        )
        self.assertEqual(adapters.parse_watch(raw, dict(config={}))["kind"], "page.change")
        self.source("watch", dict(verified_offer=True))
        ctx = runner.claim(self.db, self.bid, registry)
        ctx["state"] = {"timestamp": 10}
        with patch.object(
            adapters, "api", side_effect=[{"url": ctx["target"], "processor": "restock_diff"}, {"20": True}]
        ):
            with self.assertRaisesRegex(Reject, "history_gap"):
                adapters.watch(ctx)
        with patch.object(adapters, "api", return_value={"url": "https://example.org/new"}):
            with self.assertRaisesRegex(Reject, "target_changed"):
                adapters.watch(ctx)
