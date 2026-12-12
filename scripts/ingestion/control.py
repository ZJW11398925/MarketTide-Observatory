"""Explicit operations on existing public sources. No automatic upgrade on worker startup."""

from . import bridge, runner
from .adapters import api as api
from .adapters import inspect, readers, registry
from .contract import require


def bind(db, args):
    url, meta = inspect(args.kind, args.external_id)
    record = (args.kind, args.external_id, args.market, args.topic, url, args.currency)
    with db.transaction():
        db.execute(
            """INSERT INTO public.source(kind,external_id,market,topic,url,currency)
            VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(kind,external_id) DO NOTHING""",
            record,
        )
        s = db.execute(
            "SELECT * FROM public.source WHERE kind=%s AND external_id=%s FOR UPDATE", record[:2]
        ).fetchone()
        require(
            tuple(s[k] for k in ("kind", "external_id", "market", "topic", "url", "currency")) == record,
            "target_changed",
        )
        mapped = db.execute(
            "SELECT binding_id FROM r13.legacy_source_map WHERE source_id=%s", (s["id"],)
        ).fetchone()
        if not mapped:
            require(
                s["cursor_value"] == 0
                and not db.execute(
                    "SELECT 1 FROM public.observation WHERE source_id=%s", (s["id"],)
                ).fetchone(),
                "backfill_required",
            )
            options = {}
            if args.kind == "watch":
                options = dict(
                    processor=meta["processor"], verified_offer=meta["processor"] == "restock_diff"
                )
            bid = bridge.stage(db, registry, readers, s["id"], options)
            bridge.backfill(db, bid, registry, readers, True)


def sync(db):
    unmatched = db.execute("""SELECT count(*) n FROM public.source s LEFT JOIN r13.legacy_source_map m
        ON s.id=m.source_id WHERE s.enabled AND m.binding_id IS NULL""").fetchone()["n"]
    failures = runner.run(db, registry)
    blocked = db.execute("""SELECT count(*) n FROM r13.binding WHERE enabled AND ends IS NULL
        AND (mode='staging' OR (mode IN ('dual','v2_only') AND paused IS NOT NULL))""").fetchone()["n"]
    return unmatched + max(failures, blocked)
