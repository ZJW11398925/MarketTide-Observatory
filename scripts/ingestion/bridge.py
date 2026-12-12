"""The only v1 compatibility path. New instances never allocate public keys."""

from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from . import writer
from .adapters import readers as legacy_readers
from .contract import clean_url, digest, require, safe_evidence


def create(
    db,
    registry,
    adapter,
    instance,
    upstream,
    target,
    market,
    topic,
    config,
    rights,
    currency=None,
    *,
    generation=1,
    starts=None,
    staging=False,
    enabled=True,
):
    entry = registry[adapter]
    clean_url(target)
    require(instance and upstream and rights.strip() and ":" not in instance)
    db.execute("INSERT INTO r13.topic(market,label) VALUES(%s,%s) ON CONFLICT DO NOTHING", (market, topic))
    bid = db.execute(
        """INSERT INTO r13.binding(adapter,instance,upstream,generation,starts,topic_id,
        target,currency,config,rights,mode,enabled)
        SELECT %s,%s,%s,%s,coalesce(%s,'-infinity'::timestamptz),id,%s,%s,%s,%s,%s,%s FROM r13.topic
        WHERE market=%s AND label=%s RETURNING id""",
        (
            adapter,
            instance,
            upstream,
            generation,
            starts,
            target,
            currency,
            Jsonb(config),
            rights,
            "staging" if staging else "v2_only",
            enabled,
            market,
            topic,
        ),
    ).fetchone()["id"]
    codec = entry.codec
    db.execute(
        "INSERT INTO r13.checkpoint(binding_id,codec,version,state) VALUES(%s,%s,%s,%s)",
        (bid, codec.name, codec.version, Jsonb(codec.initial)),
    )
    return bid


def legacy_config(row, readers, options):
    registered = readers[row["kind"]]
    return registered, {"producer": "unknown", "origin_platform": "unknown", **registered.defaults, **options}


def revise_staging(db, b, reader, cap, options):
    """Correct an unactivated binding. Preserve the old evidence and never delete a mapped row."""
    settings = {**b["config"], **options}
    if settings == b["config"]:
        return
    require(b["mode"] == "staging", "binding_already_active")
    safe_evidence(settings)
    reader.qualify(settings)
    db.execute("SELECT r13.revise_staging(%s,%s)", (b["id"], Jsonb(settings)))
    db.execute(
        "INSERT INTO r13.incident(binding_id,reason,detail) VALUES(%s,'staging_revision',%s)",
        (b["id"], Jsonb(dict(before=digest(b["config"]), after=digest(settings)))),
    )
    b["config"] = settings
    # Rows committed by an older failed migration may already have an incorrect projection.
    for row in db.execute(
        """SELECT v.*,m.observation_id FROM public.observation v
            JOIN r13.legacy_observation_map m USING(source_id,external_key) WHERE v.source_id=%s""",
        (b["source_id"],),
    ):
        obs = db.execute(
            "SELECT * FROM r13.observation WHERE id=%s AND binding_id=%s FOR UPDATE",
            (row["observation_id"], b["id"]),
        ).fetchone()
        record, raw, _ = reader.history(b, row)
        require(
            obs
            and obs["source"] == raw
            and obs["url"] == row["evidence_url"]
            and obs["grade"] == row["evidence_grade"]
            and obs["record_key"] == row["external_key"],
            "staging_source_changed",
        )
        prior = db.execute(
            "SELECT output_hash FROM r13.projection WHERE observation_id=%s AND version=%s",
            (obs["id"], obs["current_version"]),
        ).fetchone()
        if prior["output_hash"] != writer.output_hash([record]):
            version = db.execute(
                "SELECT max(version)+1 AS v FROM r13.projection WHERE observation_id=%s", (obs["id"],)
            ).fetchone()["v"]
            writer.project(
                db, b, obs, version, [record], cap, "legacy-v1", digest(settings), obs["current_version"]
            )
            db.execute("UPDATE r13.observation SET current_version=%s WHERE id=%s", (version, obs["id"]))
    revoke(db, b["id"])


def stage(db, registry, readers, sid, options):
    with db.transaction():
        # Use the same binding -> source lock order as page commits.
        db.execute("SELECT pg_advisory_xact_lock(%s)", (sid,))
        mapped = db.execute("SELECT * FROM r13.legacy_source_map WHERE source_id=%s", (sid,)).fetchone()
        b = context(db, mapped["binding_id"]) if mapped else None
        s = db.execute("SELECT * FROM public.source WHERE id=%s FOR UPDATE", (sid,)).fetchone()
        reader, config = legacy_config(s, readers, options)
        if mapped:
            check_source(b, s)
            revise_staging(db, b, reader, registry[b["adapter"]].capabilities, options)
            return mapped["binding_id"]
        bid = create(
            db,
            registry,
            reader.name,
            "primary",
            s["external_id"],
            s["url"],
            s["market"],
            s["topic"],
            config,
            "public research only; no redistribution",
            s["currency"],
            staging=True,
            enabled=s["enabled"],
        )
        original = {
            k: s[k]
            for k in ("kind", "external_id", "market", "topic", "url", "currency", "enabled", "cursor_value")
        }
        original["had_error"] = bool(s["last_error"])
        db.execute(
            "INSERT INTO r13.legacy_source_map VALUES(%s,%s,%s,'pending audit',%s)",
            (sid, bid, Jsonb(original), s["cursor_value"]),
        )
        return bid


def context(db, bid):
    return db.execute(
        """SELECT b.id,b.adapter,b.instance,b.upstream,b.mode,b.target,b.currency,b.config,
        b.enabled,b.topic_id,b.generation,t.market,t.label AS topic, m.source_id,m.original,m.common_cursor,
        c.state,c.revision,c.codec,c.version FROM r13.binding b JOIN r13.topic t ON t.id=b.topic_id
        JOIN r13.checkpoint c ON b.id=c.binding_id LEFT JOIN r13.legacy_source_map m ON m.binding_id=b.id
        WHERE b.id=%s FOR UPDATE OF b,c""",
        (bid,),
    ).fetchone()


def check_source(b, s):
    require(
        b["instance"] == "primary"
        and b["generation"] == 1
        and b["upstream"] == s["external_id"]
        and b["target"] == s["url"]
        and b["currency"] == s["currency"]
        and b["market"] == s["market"]
        and b["topic"] == s["topic"]
        and all(
            b["original"][k] == s[k] for k in ("kind", "market", "topic", "currency", "url", "external_id")
        ),
        "target_changed",
    )


def lock(db, ctx):
    b = context(db, ctx["id"])
    s = db.execute("SELECT * FROM public.source WHERE id=%s FOR UPDATE", (b["source_id"],)).fetchone()
    check_source(b, s)
    require(s["enabled"] and s["cursor_value"] == b["common_cursor"] == integer(ctx["state"]), "legacy_drift")
    return s


def integer(state):
    (value,) = state.values()
    require(type(value) is int and 0 <= value < 2**63, "legacy_cursor")
    return value


def mirror(db, s, obs, records):
    require(len(records) == 1, "unrepresentable")
    p = records[0]["payload"]
    label = p.get("title", p.get("source_label"))
    at = p.get("published_at", obs["observed_at"])
    require(label is not None and at is not None, "unrepresentable")
    db.execute(
        """INSERT INTO public.observation(source_id,external_key,observed_at,imported_at,
                  evidence_url,label,price,in_stock) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            s["id"],
            obs["record_key"],
            at,
            obs["imported_at"],
            obs["url"],
            label,
            (p.get("price") or {}).get("amount"),
            p.get("in_stock"),
        ),
    )
    db.execute(
        "INSERT INTO r13.legacy_observation_map VALUES(%s,%s,%s)", (s["id"], obs["record_key"], obs["id"])
    )


def advance(db, s, state, warning):
    cursor = integer(state)
    db.execute(
        "UPDATE public.source SET cursor_value=%s,last_success=now(),last_error=%s WHERE id=%s",
        (cursor, warning, s["id"]),
    )
    db.execute("UPDATE r13.legacy_source_map SET common_cursor=%s WHERE source_id=%s", (cursor, s["id"]))


def audit(db, bid, *, cutover=False):
    """Audit exactly the shared prefix. A cutover must also reconcile the tail."""
    b = context(db, bid)
    sid = b["source_id"]
    if sid is None:
        # Independent streams have no v1 cursor. Check isolation and active evidence
        # without coercing an opaque checkpoint into a legacy integer.
        require(b["mode"] == "v2_only", "no_legacy_binding")
        result = db.execute(
            """SELECT count(*) AS rows,
            count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM r13.current_evidence e
                 WHERE e.observation_id=o.id)) AS missing,
            count(m.observation_id) AS wrong_identity FROM r13.observation o
            LEFT JOIN r13.legacy_observation_map m ON m.observation_id=o.id
            WHERE o.binding_id=%s""",
            (bid,),
        ).fetchone()
        return dict(result, scope="independent", cursor_ok=None)
    s = db.execute("SELECT * FROM public.source WHERE id=%s FOR UPDATE", (sid,)).fetchone()
    check_source(b, s)
    exited = b["mode"] == "v2_only"
    legacy = b["mode"] == "legacy" and not cutover
    common = b["common_cursor"]
    result = db.execute(
        """WITH old AS (SELECT * FROM public.observation WHERE source_id=%s
                         AND (NOT %s OR external_key::bigint<=%s)),
        new AS (SELECT * FROM r13.compatible_observation WHERE source_id=%s),
        missing AS (TABLE old EXCEPT ALL TABLE new), extra AS (TABLE new EXCEPT ALL TABLE old)
        SELECT (SELECT count(*) FROM old) AS rows,(SELECT count(*) FROM missing) AS missing,
        (SELECT count(*) FROM extra) AS extra,
        (SELECT count(*) FROM r13.observation o FULL JOIN r13.legacy_observation_map m ON m.observation_id=o.id
         WHERE (o.binding_id=%s OR m.source_id=%s)
         AND NOT (%s AND m.source_id IS NULL AND
                  CASE WHEN o.binding_id=%s THEN o.record_key::bigint>%s ELSE false END)
         AND (o.binding_id IS DISTINCT FROM %s
         OR m.source_id IS DISTINCT FROM %s OR o.record_key<>m.external_key)) AS wrong_identity,
        (SELECT coalesce(max(external_key::bigint),0) FROM old) AS max_key""",
        (sid, legacy, common, sid, bid, sid, exited, bid, common, bid, sid),
    ).fetchone()
    result["scope"] = "frozen" if exited else "legacy_prefix" if legacy else "full"
    # A relational diff alone cannot detect the same wrong projection on both sides.
    reader = legacy_readers[s["kind"]]
    if s["enabled"] or result["rows"]:
        reader.qualify(b["config"])
    if reader.reference:
        for row in db.execute(
            """SELECT o.source,e.kind,v.label,v.price,v.in_stock
                FROM r13.compatible_observation v JOIN r13.legacy_observation_map m USING(source_id,external_key)
                JOIN r13.observation o ON o.id=m.observation_id
                LEFT JOIN r13.legacy_projection f ON f.observation_id=o.id
                JOIN r13.evidence e ON e.observation_id=o.id AND e.version=coalesce(f.version,o.current_version)
                WHERE v.source_id=%s""",
            (sid,),
        ):
            require(
                reader.reference(row["source"], b)
                == (row["kind"], row["label"], row["price"], row["in_stock"]),
                "legacy_mismatch",
            )
    v2 = integer(b["state"])
    result["cursor_ok"] = (
        result["max_key"] == common
        and (s["cursor_value"] >= common if legacy else s["cursor_value"] == common)
        and (v2 >= common if exited else v2 == common)
    )
    result["state_ok"] = db.execute(
        """SELECT b.enabled=s.enabled AND b.last_success IS NOT DISTINCT FROM s.last_success
       AND (b.last_error IS NULL)=(s.last_error IS NULL) AS ok FROM public.source s,r13.binding b
       WHERE s.id=%s AND b.id=%s""",
        (sid, bid),
    ).fetchone()["ok"]
    if exited:
        result["state_ok"] = not s["enabled"]
        result["cursor_ok"] &= db.execute(
            """SELECT coalesce(max(record_key::bigint),0)=%s AS ok
               FROM r13.observation WHERE binding_id=%s""",
            (v2, bid),
        ).fetchone()["ok"]
    elif legacy:
        result["state_ok"] = db.execute(
            """SELECT coalesce(max(external_key::bigint),0)=%s AS ok
               FROM public.observation WHERE source_id=%s""",
            (s["cursor_value"], sid),
        ).fetchone()["ok"]
    return result


def verified(result):
    if result.get("scope") == "independent":
        return not (result["missing"] or result["wrong_identity"])
    return (
        result["cursor_ok"]
        and result["state_ok"]
        and not (result["missing"] or result["extra"] or result["wrong_identity"])
    )


def backfill(db, bid, registry, readers, activate=False, size=100):
    """Every batch starts at the first unmapped key, including late commits."""
    while True:
        with db.transaction():
            b = context(db, bid)
            if b["mode"] == "dual":
                result = audit(db, bid)
                require(verified(result), "audit_failed")
                return result
            require(b["mode"] in ("legacy", "staging"), "mode")
            sid = b["source_id"]
            s = db.execute("SELECT * FROM public.source WHERE id=%s FOR UPDATE", (sid,)).fetchone()
            check_source(b, s)
            reader = readers[s["kind"]]
            if s["enabled"]:
                reader.qualify(b["config"])
            rows = db.execute(
                """SELECT o.* FROM public.observation o LEFT JOIN r13.legacy_observation_map m
                USING(source_id,external_key) WHERE o.source_id=%s AND m.observation_id IS NULL
                ORDER BY o.external_key LIMIT %s""",
                (sid, size),
            ).fetchall()
            for row in rows:
                key = row["external_key"]
                require(
                    key.isascii() and key.isdigit() and key == str(int(key)) and int(key) > 0, "legacy_key"
                )
                clean_url(row["evidence_url"])
                require(row["price"] is None or s["currency"], "currency")
                record, raw, missing = reader.history(b, row)
                safe_evidence(raw)
                obs = writer.store(
                    db, b, [record], raw, missing, registry[b["adapter"]].capabilities, row["imported_at"]
                )
                db.execute("INSERT INTO r13.legacy_observation_map VALUES(%s,%s,%s)", (sid, key, obs["id"]))
            if rows:
                db.execute(
                    "INSERT INTO r13.incident(binding_id,reason,detail) VALUES(%s,'batch',%s)",
                    (bid, Jsonb(dict(count=len(rows), last=key))),
                )
                continue
            (field,) = b["state"]
            db.execute(
                """UPDATE r13.checkpoint SET state=%s,revision=revision+1 WHERE binding_id=%s""",
                (Jsonb({field: s["cursor_value"]}), bid),
            )
            db.execute(
                "UPDATE r13.legacy_source_map SET common_cursor=%s WHERE source_id=%s",
                (s["cursor_value"], sid),
            )
            db.execute(
                "UPDATE r13.binding SET enabled=%s,last_success=%s,last_error=%s WHERE id=%s",
                (s["enabled"], s["last_success"], "legacy_error" if s["last_error"] else None, bid),
            )
            result = audit(db, bid, cutover=True)
            require(verified(result), "audit_failed")
            if activate:
                db.execute("UPDATE r13.binding SET mode='dual' WHERE id=%s", (bid,))
                db.execute(
                    "UPDATE r13.legacy_source_map SET reason='primary; exact audit' WHERE source_id=%s",
                    (sid,),
                )
            return result


def switch(db, bid, mode):
    with db.transaction():
        b = context(db, bid)
        require(
            mode in ("legacy", "v2_only") and b["mode"] == "dual" and verified(audit(db, bid)), "audit_failed"
        )
        if mode == "v2_only":
            db.execute(
                """INSERT INTO r13.legacy_projection SELECT o.id,o.current_version
                FROM r13.observation o JOIN r13.legacy_observation_map m ON m.observation_id=o.id
                WHERE o.binding_id=%s""",
                (bid,),
            )
            db.execute(
                "UPDATE r13.legacy_source_map SET exited_at=clock_timestamp() WHERE binding_id=%s", (bid,)
            )
            db.execute("UPDATE public.source SET enabled=false WHERE id=%s", (b["source_id"],))
        db.execute(
            "UPDATE r13.legacy_source_map SET reason=%s WHERE binding_id=%s", ("exit dual: " + mode, bid)
        )
        db.execute("UPDATE r13.binding SET mode=%s,paused=NULL,retry_at=NULL WHERE id=%s", (mode, bid))
        revoke(db, bid)


def revoke(db, bid):
    db.execute(
        "UPDATE r13.checkpoint SET revision=revision+1,token=NULL,expires=NULL WHERE binding_id=%s", (bid,)
    )


def replace(db, registry, bid, boundary, target, currency, config, rights):
    with db.transaction():
        b = context(db, bid)
        require(
            boundary.tzinfo and boundary <= datetime.now(timezone.utc) and b["mode"] in ("dual", "v2_only")
        )
        require(
            not db.execute(
                "SELECT 1 FROM r13.observation WHERE binding_id=%s AND observed_at>=%s", (bid, boundary)
            ).fetchone(),
            "uncertain_boundary",
        )
        if b["mode"] == "dual":
            switch(db, bid, "v2_only")
        db.execute("UPDATE r13.binding SET enabled=false,ends=%s WHERE id=%s", (boundary, bid))
        db.execute("UPDATE r13.binding_offer SET ends=%s WHERE binding_id=%s", (boundary, bid))
        revoke(db, bid)
        return create(
            db,
            registry,
            b["adapter"],
            b["instance"],
            b["upstream"],
            target,
            b["market"],
            b["topic"],
            config,
            rights,
            currency,
            generation=b["generation"] + 1,
            starts=boundary,
        )
