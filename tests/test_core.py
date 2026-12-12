import ast
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import bootstrap
import psycopg
from ingestion import bridge, catalog, runner, writer
from ingestion.contract import (
    Batch,
    CapabilityDescriptor,
    CheckpointCodec,
    Registration,
    Registry,
    Reject,
    page,
    require,
)
from psycopg.rows import dict_row


def fixture(name):
    return json.loads(Path("docs/r1.3", name + ".json").read_text("utf8"))


class Database(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "test_tide_" + uuid4().hex
        with bootstrap.connect("postgres") as c:
            c.execute("CREATE DATABASE " + cls.name)
        cls.addClassCleanup(cls.cleanup)
        with bootstrap.connect(cls.name) as c:
            bootstrap.migrate(c)
            bootstrap.migrate(c)

    @classmethod
    def cleanup(cls):
        with bootstrap.connect("postgres") as c:
            c.execute("DROP DATABASE " + cls.name)

    def connection(self, role="tide_writer"):
        db = bootstrap.connect(self.name)
        self.addCleanup(db.close)
        db.row_factory = dict_row
        if role:
            db.execute("SET ROLE " + role)
        return db

    def setUp(self):
        self.db = self.connection()
        self.admin = self.connection(None)
        self.admin.execute(
            "TRUNCATE r13.topic,public.source,r13.metric_definition,r13.content,r13.product,r13.comparison_group CASCADE"
        )

    def count(self, table="observation"):
        return self.db.execute("SELECT count(*) n FROM r13." + table).fetchone()["n"]


class Core(Database):
    def setUp(self):
        super().setUp()
        self.registry = Registry()
        self.data = fixture("extension-page")
        self.extra = fixture("review-examples")
        for d in self.extra["definitions"]:
            if d["metric_id"].startswith("bilibili."):
                catalog.publish(self.admin, d)

        def read(ctx):
            self.assertNotIn("token", ctx)
            self.assertFalse(any(isinstance(x, psycopg.Connection) for x in ctx.values()))
            p = deepcopy(self.data)
            p.update(binding_id=str(ctx["id"]), expected_revision=ctx["revision"])
            return Batch(p, {"capture-37": {"counts": ["3", "3", "3", "4"]}})

        def transition(records, state, ctx):
            require(ctx["state"] == {"continuation": "part-A"} and state == {"continuation": "part-B"})

        def semantics(records, ctx, source):
            require(len(records) == 2)

        self.entry = Registration(
            CapabilityDescriptor(
                frozenset(["content.seen", "engagement.sample"]),
                "fixture-1",
                "demo",
                empty=False,
                metric_scope=("bilibili", "video", "synthetic.video"),
            ),
            CheckpointCodec(
                "demo.continuation",
                {"continuation": "part-A"},
                dict(
                    type="object",
                    required=["continuation"],
                    additionalProperties=False,
                    properties={"continuation": {"type": "string"}},
                ),
                transition,
            ),
            lambda r, c: ("capture-37", dict(namespace="bilibili:video", key=c["upstream"])),
            semantics,
            read,
        )
        self.registry.register("demo", self.entry)
        with self.db.transaction():
            self.bid = bridge.create(
                self.db,
                self.registry,
                "demo",
                "local",
                "video-7",
                "https://example.org/video/7",
                "campus-ai",
                "test",
                {},
                "fixture",
            )

    def test_cli_extension(self):
        import os

        import sync
        from ingestion import control

        self.add_counter()
        terminal = replace(self.entry.capabilities, empty=True)

        def read(ctx):
            if ctx["revision"]:
                return Batch(page(ctx, [], ctx["state"]), {})
            return self.entry.read(ctx)

        self.registry["demo"] = replace(self.entry, capabilities=terminal, read=read)
        connection = self.connection()
        with (
            patch.object(control, "registry", self.registry),
            patch("sys.argv", ["sync.py", "once"]),
            patch.dict(os.environ, DATABASE_URL="test"),
            patch.object(sync.psycopg, "connect", return_value=connection),
        ):
            self.assertEqual(sync.main(), 0)
        self.assertEqual(self.count("metric"), 4)
        self.assertEqual(
            self.db.execute("SELECT state FROM r13.checkpoint").fetchone()["state"],
            {"continuation": "part-B"},
        )

    def add_counter(self):
        d = next(d for d in self.extra["definitions"] if d["metric_id"] == "bilibili.coins")
        catalog.publish(self.admin, dict(d, metric_id="bilibili.fixture_count", raw_name="test"))
        self.data["records"][1]["payload"]["metrics"].append(
            dict(
                metric_id="bilibili.fixture_count",
                raw_name="test",
                definition_version=1,
                reading=dict(quality="exact", raw="4", value=4),
            )
        )

    def test_extension(self):
        self.add_counter()
        ctx = runner.claim(self.db, self.bid, self.registry)
        batch = self.entry.read({k: v for k, v in ctx.items() if k != "token"})
        runner.commit(self.db, ctx, batch, self.entry)
        self.assertEqual([self.count(t) for t in ("observation", "evidence", "metric")], [1, 2, 4])
        with self.assertRaisesRegex(Reject, "stale_lease"):
            runner.commit(self.db, ctx, batch, self.entry)
        self.assertEqual(self.count(), 1)
        for filename in ("ingestion/contract", "ingestion/runner", "ingestion/writer", "sync"):
            tree = ast.parse(Path("scripts", filename + ".py").read_text("utf8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotIn((node.module or "").split(".")[-1], ("adapters", "platforms", "social"))
                    self.assertFalse({"adapters", "platforms", "social"} & {n.name for n in node.names})
                if isinstance(node, ast.Import):
                    self.assertFalse(
                        {"adapters", "platforms", "social"} & {n.name.split(".")[-1] for n in node.names}
                    )
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for name in ("miniflux", "changedetection", "xiaohongshu", "bilibili"):
                        self.assertNotIn(name, node.value)

    def test_lease_and_atomicity(self):
        other = self.connection()
        old = runner.claim(self.db, self.bid, self.registry)
        self.assertIsNone(runner.claim(other, self.bid, self.registry))
        self.db.execute("UPDATE r13.checkpoint SET expires=now()-interval '1 minute'")
        new = runner.claim(other, self.bid, self.registry)

        def read(ctx):
            return self.entry.read({k: v for k, v in ctx.items() if k != "token"})

        with self.assertRaisesRegex(Reject, "stale_lease"):
            runner.commit(self.db, old, read(old), self.entry)
        runner.fail(self.db, old, Reject("stale"))
        self.assertEqual(self.count("incident"), 0)
        with patch.object(writer.catalog, "resolve", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                runner.commit(other, new, read(new), self.entry)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.count("content"), 0)
        self.db.execute("UPDATE r13.binding SET enabled=false")
        with self.assertRaisesRegex(Reject, "stale_lease"):
            runner.commit(other, new, read(new), self.entry)
        self.assertEqual(self.count(), 0)

    def test_contract_failures(self):
        ctx = runner.claim(self.db, self.bid, self.registry)
        for mutate in (
            lambda p: p["records"].pop(),
            lambda p: p["records"][1]["subject"].update(key="wrong"),
            lambda p: p["next_checkpoint"]["state"].update(secret="x"),
            lambda p: p["records"][0].update(evidence_url="https://example.org/?token=secret"),
            lambda p: p["records"][1]["payload"]["metrics"][0]["reading"].update(raw="3+"),
            lambda p: p["records"][1].update(observed_at="2026-12-12T03:01:00Z"),
            lambda p: p["records"].append(p["records"][0]),
        ):
            batch = self.entry.read({k: v for k, v in ctx.items() if k != "token"})
            mutate(batch.page)
            with self.assertRaises(Reject):
                runner.commit(self.db, ctx, batch, self.entry)
        self.assertEqual(self.count(), 0)

    def test_periods_and_roles(self):
        d = next(d for d in self.extra["definitions"] if d["metric_id"] == "bilibili.coins")
        with self.assertRaises(psycopg.errors.ExclusionViolation):
            catalog.publish(self.admin, dict(d, definition_version=2))
        at = "2026-12-12T01:00:00Z"
        catalog.publish(self.admin, dict(d, definition_version=2, supersedes_version=1, effective_from=at))
        cap = self.entry.capabilities
        catalog.resolve(self.db, d, "2026-12-12T00:59:59Z", cap)
        catalog.resolve(self.db, dict(d, definition_version=2), at, cap)
        with self.assertRaises(Reject):
            catalog.resolve(self.db, d, at, cap)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.db.execute("CREATE TABLE r13.bad(x int)")
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.connection("tide_reader").execute("UPDATE r13.binding SET enabled=false")
