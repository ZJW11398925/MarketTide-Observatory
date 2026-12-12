"""Short, fenced transactions around a lock-free network call."""

import logging
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import bridge, catalog, writer
from .contract import Reject, require, validate


def claim(db, bid, registry):
    with db.transaction():
        ctx = db.execute(
            """SELECT b.id,b.adapter,b.instance,b.upstream,b.generation,b.topic_id,b.target,
            b.currency,b.config,b.mode,nullif(b.starts,'-infinity') AS starts,c.revision,c.codec,c.version,c.state,c.slot
            FROM r13.binding b JOIN r13.checkpoint c ON c.binding_id=b.id
            WHERE b.id=%s AND b.enabled AND b.ends IS NULL AND b.mode IN ('dual','v2_only')
            AND b.paused IS NULL AND (b.retry_at IS NULL OR b.retry_at<=now())
            AND (c.token IS NULL OR c.expires<=now()) FOR UPDATE SKIP LOCKED""",
            (bid,),
        ).fetchone()
        if not ctx:
            return
        entry = registry.get(ctx["adapter"])
        if entry and entry.codec.anchor_key:
            key = entry.codec.anchor_key(ctx["state"])
            anchor = db.execute(
                "SELECT url FROM r13.observation WHERE binding_id=%s AND record_key=%s", (bid, key)
            ).fetchone()
            ctx["anchor_url"] = anchor["url"] if anchor else None
        if entry and entry.capabilities.metric_scope:
            ctx["definitions"] = catalog.snapshot(db, entry.capabilities)
        period = entry.capabilities.slot_seconds if entry else 0
        slot = ctx["slot"]
        if period:
            now = int(datetime.now(timezone.utc).timestamp())
            current = datetime.fromtimestamp(now - now % period, timezone.utc)
            if slot and slot < current:
                db.execute(
                    "INSERT INTO r13.incident(binding_id,reason,detail) VALUES(%s,'missed_slot',%s)",
                    (bid, Jsonb({"slot": slot.isoformat()})),
                )
                slot = None
            slot = slot or current
            ctx["slot"] = slot.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if entry.codec.completed(ctx["state"], ctx["slot"]):
                return
        ctx["token"] = uuid4()
        # The row version is used only during this short lease. Even an edit
        # restoring the previous values invalidates an in-flight read.
        ctx["binding_version"] = db.execute(
            "UPDATE r13.binding SET last_attempt=clock_timestamp() WHERE id=%s RETURNING xmin::text AS v",
            (bid,),
        ).fetchone()["v"]
        db.execute(
            """UPDATE r13.checkpoint SET token=%s,expires=clock_timestamp()+interval '120 seconds',
                      slot=%s WHERE binding_id=%s""",
            (ctx["token"], slot, bid),
        )
        return ctx


def fence(db, ctx):
    return db.execute(
        """SELECT b.failures FROM r13.checkpoint c JOIN r13.binding b ON b.id=c.binding_id
        WHERE b.id=%s AND c.token=%s AND c.revision=%s AND c.expires>clock_timestamp()
        AND b.enabled AND b.ends IS NULL AND b.paused IS NULL AND b.mode=%s AND b.target=%s
        AND b.xmin::text=%s AND c.state=%s AND c.codec=%s AND c.version=%s FOR UPDATE""",
        (
            ctx["id"],
            ctx["token"],
            ctx["revision"],
            ctx["mode"],
            ctx["target"],
            ctx["binding_version"],
            Jsonb(ctx["state"]),
            ctx["codec"],
            ctx["version"],
        ),
    ).fetchone()


def commit(db, ctx, batch, entry):
    groups = validate(batch, ctx, entry)
    p = batch.page
    with db.transaction():
        require(fence(db, ctx), "stale_lease")
        old = bridge.lock(db, ctx) if ctx["mode"] == "dual" else None
        for key, records in groups.items():
            obs = writer.store(db, ctx, records, batch.sources[key], batch.unavailable, entry.capabilities)
            if old:
                bridge.mirror(db, old, obs, records)
        state = p["next_checkpoint"]["state"]
        warning = None if p["health"] == "ok" else p["health"]
        if old:
            bridge.advance(db, old, state, warning)
        require(
            db.execute(
                """UPDATE r13.checkpoint SET state=%s,revision=revision+1,slot=NULL,
                token=NULL,expires=NULL WHERE binding_id=%s AND token=%s AND expires>clock_timestamp()""",
                (Jsonb(state), ctx["id"], ctx["token"]),
            ).rowcount,
            "stale_lease",
        )
        db.execute(
            """UPDATE r13.binding SET last_success=now(),last_error=%s,issues=%s,failures=0,
                      upstream_checked=coalesce(%s,upstream_checked),retry_at=NULL WHERE id=%s""",
            (warning, Jsonb(p.get("issues", [])), batch.upstream_checked, ctx["id"]),
        )


def fail(db, ctx, exc):
    reason = str(exc) if isinstance(exc, Reject) else "transient"
    with db.transaction():
        row = fence(db, ctx)
        if not row:
            return
        n = row["failures"] + 1
        pause = reason if reason not in ("transient", "rate_limited") or n >= 5 else None
        delay = max(getattr(exc, "retry_after", 0), min(30 * 2 ** min(n, 7), 3600))
        db.execute(
            """UPDATE r13.binding SET failures=%s,last_error=%s,paused=%s,
               retry_at=now()+%s*interval '1 second' WHERE id=%s""",
            (n, reason, pause, delay, ctx["id"]),
        )
        db.execute("UPDATE r13.checkpoint SET token=NULL,expires=NULL WHERE binding_id=%s", (ctx["id"],))
        db.execute("INSERT INTO r13.incident(binding_id,reason) VALUES(%s,%s)", (ctx["id"], reason))
        if ctx["mode"] == "dual":
            db.execute(
                """UPDATE public.source SET last_error=%s WHERE id=(
                          SELECT source_id FROM r13.legacy_source_map WHERE binding_id=%s)""",
                (reason, ctx["id"]),
            )
        logging.warning("Binding %s failed: %s (%s)", ctx["id"], reason, type(exc).__name__)


def run(db, registry, only=None):
    require(db.autocommit, "autocommit_required")
    ids = [
        r["id"] for r in db.execute("SELECT id FROM r13.binding WHERE enabled AND ends IS NULL ORDER BY id")
    ]
    failures = 0
    for bid in ids:
        if only and bid != only:
            continue
        for _ in range(4):
            ctx = claim(db, bid, registry)
            if not ctx:
                break
            try:
                require(ctx["adapter"] in registry, "unknown_adapter")
                entry = registry[ctx["adapter"]]
                request = deepcopy(ctx)
                del request["token"]
                del request["binding_version"]
                batch = entry.read(request)
                commit(db, ctx, batch, entry)
                failures += int(batch.page["health"] != "ok")
                if not batch.page["has_more"]:
                    break
            except Exception as exc:
                fail(db, ctx, exc)
                failures += 1
                break
    return failures
