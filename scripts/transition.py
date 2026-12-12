"""Operate on one v1 source at a time after a tested restore. See docs/r1.4.md."""

import argparse
import json
import os

import psycopg
from ingestion import bridge
from ingestion.adapters import readers, registry
from ingestion.contract import Reject, require
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


def transition(db, sid, action, options):
    row = db.execute("SELECT binding_id FROM r13.legacy_source_map WHERE source_id=%s", (sid,)).fetchone()
    if action in ("stage", "dual"):
        bid = bridge.stage(db, registry, readers, sid, options)
        try:
            return bridge.backfill(db, bid, registry, readers, action == "dual")
        except (Reject, ValueError, psycopg.DataError) as exc:
            reason = str(exc) if isinstance(exc, Reject) else "invalid_history"
            db.execute(
                "INSERT INTO r13.incident(binding_id,reason,detail) VALUES(%s,%s,%s)",
                (bid, reason, Jsonb({"source_id": sid})),
            )
            raise Reject(reason) from None
    bid = row["binding_id"]
    with db.transaction():
        if action == "audit":
            result = bridge.audit(db, bid)
            require(bridge.verified(result), "audit_failed")
            return result
        if action == "resume":
            bridge.revoke(db, bid)
            db.execute("UPDATE r13.binding SET paused=NULL,retry_at=NULL,failures=0 WHERE id=%s", (bid,))
        else:
            bridge.switch(db, bid, action)
    return action


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("source", type=int)
    p.add_argument("action", choices=["stage", "dual", "audit", "resume", "legacy", "v2_only"])
    group = p.add_mutually_exclusive_group()
    group.add_argument("--verified-restock", action="store_true")
    group.add_argument("--verified-text", action="store_true")
    p.add_argument("--producer", choices=["rsshub", "werss", "native", "unknown"])
    p.add_argument("--platform")
    args = p.parse_args()
    options = {
        k: v for k, v in dict(producer=args.producer, origin_platform=args.platform).items() if v is not None
    }
    if args.verified_restock:
        options.update(verified_offer=True, processor="restock_diff")
    if args.verified_text:
        options.update(verified_offer=False, processor="text_json_diff")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        print(json.dumps(transition(db, args.source, args.action, options)))
