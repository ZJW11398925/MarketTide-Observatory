import json
import os
from unittest.mock import MagicMock, patch

import study
from ingestion import bridge, social
from ingestion.adapters import registry
from ingestion.contract import Reject
from test_core import Database


class Study(Database):
    def setUp(self):
        super().setUp()
        self.admin.execute("TRUNCATE r13.study CASCADE")
        target = "https://example.org/feed"
        bridge.create(
            self.db, registry, "miniflux", "primary", "1", target, "campus-ai", "course", {}, "fixture"
        )
        self.plan = {
            "campus-ai": {"themes": [["t", "a", "keyword", ["term"]]], "monitor": [["course", target]]}
        }

    def test_schedule(self):
        db = self.db
        study.begin(db, "test", self.plan)
        study.begin(db, "test", self.plan)
        with self.assertRaisesRegex(Reject, "study_frozen"):
            study.begin(db, "test", {})
        with patch("study.capture", return_value=None) as capture:
            study.sample(db, "test")
            study.sample(db, "test")
            self.assertEqual(capture.call_args_list[0], capture.call_args_list[1])
        self.assertEqual(self.count("study_check"), 1)
        reader = self.connection("tide_reader")
        summary = study.report(reader, "test")
        self.assertEqual(len(summary["coverage"]), 1)
        self.assertTrue(summary["coverage"][0]["partial"])
        self.assertEqual(summary["prices"], [])
        self.assertEqual(summary["interaction"], [])
        current = reader.execute("SELECT * FROM r13.study_coverage").fetchone()
        self.assertEqual((current["due"], current["healthy"], current["checked"]), (1, 0, 1))
        db.execute("UPDATE r13.binding SET last_success=now(),upstream_checked=now()")
        self.admin.execute("UPDATE r13.study SET starts=starts-interval '25 hours'")
        study.check(db, "test")
        days = reader.execute("SELECT * FROM r13.study_coverage ORDER BY day").fetchall()
        self.assertEqual([(d["due"], d["checked"], d["healthy"]) for d in days], [(4, 1, 0), (1, 1, 1)])
        self.admin.execute("UPDATE r13.study SET starts=starts-interval '336 hours'")
        with patch("study.capture") as capture:
            self.assertEqual(study.sample(db, "test"), 0)
            capture.assert_not_called()
        self.assertEqual(self.count("study_check"), 2)
        self.assertEqual(self.count("study_days"), 14)
        self.assertIsNone(
            reader.execute("SELECT new_content FROM r13.study_content WHERE day=14").fetchone()["new_content"]
        )

    def test_roster_and_catalog(self):
        with self.assertRaisesRegex(Reject, "ambiguous_or_missing_binding"):
            study.begin(self.db, "missing", json.loads(study.PLAN.read_text(encoding="utf8")))
        self.assertEqual(self.count("study"), 0)
        plan = json.loads(study.PLAN.read_text(encoding="utf8"))
        self.assertEqual(set(plan), {"campus-ai", "child-art-ai"})
        keys = [row[0] for group in plan.values() for row in group["themes"]]
        self.assertEqual(len(keys), len(set(keys)))
        for group in plan.values():
            self.assertEqual(len(group["themes"]), 4)
            self.assertTrue(group["monitor"] and group["institutions"] and group["brands"])

    def test_note_credentials_are_not_forwarded(self):
        ctx = {"config": {"authorized": True, "credential_ref": "XHS_NOTE_TEST"}, "upstream": "id"}
        with (
            patch.dict(
                os.environ,
                {"XHS_URL": "http://127.0.0.1:18060", "XHS_NOTE_TEST": "test", "XHS_TOKEN": "service"},
                clear=True,
            ),
            patch.object(social, "HTTPConnection") as conn,
        ):
            response = MagicMock(status=302)
            conn.return_value.getresponse.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(Reject, "transient"):
                social.note(ctx)
            req = conn.return_value.request
            req.assert_called_once()
            self.assertEqual(req.call_args.args[3]["Authorization"], "Bearer service")
            self.assertFalse(json.loads(req.call_args.args[2])["load_all_comments"])
            del os.environ["XHS_TOKEN"]
            with self.assertRaisesRegex(Reject, "auth_expired"):
                social.note(ctx)
            req.assert_called_once()
