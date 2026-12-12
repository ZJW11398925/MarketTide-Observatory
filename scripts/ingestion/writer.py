"""Persist only normalized facts. The source is captured separately by the reader."""

from psycopg.types.json import Jsonb

from . import catalog
from .contract import check_payload, digest, require


def output_hash(records):
    facts = []
    for r in records:
        p = dict(r["payload"])
        if p.get("price"):
            amount = p["price"]["amount"]
            if "." in amount:
                amount = amount.rstrip("0").rstrip(".")
            p["price"] = dict(p["price"], amount=amount)
        if p.get("metrics"):
            p["metrics"] = sorted(p["metrics"], key=lambda m: m["metric_id"])
        facts.append(p)
    return digest(sorted(facts, key=lambda p: p["kind"]))


def content(db, ctx, subject):
    key = (subject["namespace"], subject["key"])
    db.execute("INSERT INTO r13.content(namespace,native_key) VALUES(%s,%s) ON CONFLICT DO NOTHING", key)
    cid = db.execute("SELECT id FROM r13.content WHERE namespace=%s AND native_key=%s", key).fetchone()["id"]
    db.execute("INSERT INTO r13.content_topic VALUES(%s,%s) ON CONFLICT DO NOTHING", (cid, ctx["topic_id"]))
    return cid


def offer(db, ctx):
    row = db.execute("SELECT offer_id FROM r13.binding_offer WHERE binding_id=%s", (ctx["id"],)).fetchone()
    if row:
        return row["offer_id"]
    fields = ctx["config"].get("listing", {})
    product = db.execute(
        "INSERT INTO r13.product(name,brand,model) VALUES(%s,%s,%s) RETURNING id",
        tuple(fields.get(k) for k in ("name", "brand", "model")),
    ).fetchone()["id"]
    db.execute("INSERT INTO r13.product_topic VALUES(%s,%s)", (product, ctx["topic_id"]))
    oid = db.execute(
        """INSERT INTO r13.offer(product_id,shop,sku,spec,region,currency,native_key)
                VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            product,
            *(fields.get(k) for k in ("shop", "sku", "spec", "region")),
            ctx["currency"],
            str(ctx["id"]),
        ),
    ).fetchone()["id"]
    db.execute("INSERT INTO r13.binding_offer(binding_id,offer_id) VALUES(%s,%s)", (ctx["id"], oid))
    return oid


def materialize_offer(db, ctx, eid, p):
    price = p["price"] or {}
    db.execute(
        """INSERT INTO r13.product_snapshot VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT(evidence_id) DO NOTHING""",
        (
            eid,
            offer(db, ctx),
            price.get("amount"),
            price.get("currency"),
            p["in_stock"],
            p["sales_label"],
            *(Jsonb(p[k]) if p.get(k) else None for k in ("sales_basis", "listing", "reviews")),
        ),
    )


def project(db, ctx, obs, version, records, cap, parser, config_hash, replaces=None, *, candidate=False):
    db.execute(
        """INSERT INTO r13.projection(observation_id,version,parser,config_hash,input_hash,output_hash,replaces,contract_version)
                  VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            obs["id"],
            version,
            parser,
            config_hash,
            obs["source_hash"],
            output_hash(records),
            replaces,
            "legacy" if parser == "legacy-v1" else cap.contract,
        ),
    )
    for r in records:
        p = r["payload"]
        kind = p["kind"]
        eid = db.execute(
            """INSERT INTO r13.evidence(observation_id,version,kind,payload)
            VALUES(%s,%s,%s,%s) RETURNING id""",
            (obs["id"], version, kind, Jsonb(p)),
        ).fetchone()["id"]
        if kind == "content.seen":
            db.execute(
                "INSERT INTO r13.content_seen VALUES(%s,%s,%s,%s)",
                (eid, content(db, ctx, r["subject"]), p["title"], p["published_at"]),
            )
        elif kind == "engagement.sample":
            db.execute(
                "INSERT INTO r13.engagement_snapshot VALUES(%s,%s)", (eid, content(db, ctx, r["subject"]))
            )
            for m in p["metrics"]:
                catalog.resolve(db, m, obs["observed_at"], cap)
                v = m["reading"]
                db.execute(
                    "INSERT INTO r13.metric VALUES(%s,%s,%s,%s,%s,%s)",
                    (eid, m["metric_id"], m["definition_version"], v["raw"], v["quality"], v["value"]),
                )
        elif kind == "offer.sample" and not candidate:
            materialize_offer(db, ctx, eid, p)


def store(db, ctx, records, raw, missing, cap, legacy_time=None):
    first = records[0]
    key = first["record_key"]
    source_hash = digest([str(ctx["id"]), ctx["target"], first["subject"], key, first["evidence_url"], raw])
    basis = (
        "legacy_import_time"
        if legacy_time and first["payload"]["kind"] == "content.seen"
        else (ctx["config"].get("time_basis", "read_time"))
    )
    obs = db.execute(
        """INSERT INTO r13.observation(binding_id,record_key,subject,observed_at,imported_at,
        time_basis,url,grade,source,source_hash,unavailable)
        VALUES(%s,%s,%s,%s,coalesce(%s,clock_timestamp()),%s,%s,%s,%s,%s,%s)
        ON CONFLICT DO NOTHING RETURNING *""",
        (
            ctx["id"],
            key,
            Jsonb(first["subject"]),
            first["observed_at"],
            legacy_time,
            basis,
            first["evidence_url"],
            first["evidence_grade"],
            Jsonb(raw),
            source_hash,
            list(missing),
        ),
    ).fetchone()
    if not obs:
        old = db.execute(
            """SELECT o.*,p.output_hash FROM r13.observation o JOIN r13.projection p
                    ON p.observation_id=o.id AND p.version=1 WHERE o.binding_id=%s AND o.record_key=%s""",
            (ctx["id"], key),
        ).fetchone()
        require(
            old["source_hash"] == source_hash and old["output_hash"] == output_hash(records),
            "identity_conflict",
        )
        return old
    project(db, ctx, obs, 1, records, cap, "legacy-v1" if legacy_time else cap.parser, digest(ctx["config"]))
    return obs


def reparse(db, binding, oid, entry, expected, *, activate=False, restore=None):
    """Use retained source only. Never update progress or erase old evidence."""
    from .contract import Draft202012Validator, formats, schema

    with db.transaction():
        ctx = db.execute(
            """SELECT b.id,topic_id,currency,config,mode,c.codec FROM r13.binding b
                            JOIN r13.checkpoint c ON c.binding_id=b.id WHERE b.id=%s FOR UPDATE OF b""",
            (binding,),
        ).fetchone()
        require(ctx and ctx["codec"] == entry.codec.name, "unsupported_version")
        obs = db.execute(
            "SELECT * FROM r13.observation WHERE id=%s AND binding_id=%s FOR UPDATE", (oid, binding)
        ).fetchone()
        require(obs and obs["current_version"] == expected, "stale_projection")
        cap = entry.capabilities
        if restore is None:
            require(entry.reparse and "source_label" not in obs["unavailable"], "unreconstructable")
            key = digest(ctx["config"])
            prior = db.execute(
                """SELECT version FROM r13.projection
                  WHERE observation_id=%s AND parser=%s AND config_hash=%s""",
                (oid, cap.parser, key),
            ).fetchone()
            if prior:
                version = prior["version"]
            else:
                payload = entry.reparse(obs["source"], ctx)
                require(payload["kind"] in cap.kinds and payload["kind"] in ("offer.sample", "page.change"))
                Draft202012Validator(
                    {"$defs": schema["$defs"], "$ref": "#/$defs/payload"}, format_checker=formats
                ).validate(payload)
                check_payload(payload, ctx, cap)
                version = db.execute(
                    "SELECT max(version)+1 AS v FROM r13.projection WHERE observation_id=%s", (oid,)
                ).fetchone()["v"]
                project(
                    db,
                    ctx,
                    obs,
                    version,
                    [dict(subject=obs["subject"], payload=payload)],
                    cap,
                    cap.parser,
                    key,
                    expected,
                    candidate=True,
                )
        else:
            version = restore
            require(
                db.execute(
                    "SELECT 1 FROM r13.evidence WHERE observation_id=%s AND version=%s", (oid, version)
                ).fetchone(),
                "unknown_version",
            )
        if activate:
            require(ctx["mode"] == "v2_only", "compatibility_freeze")
            fact = db.execute(
                """SELECT id,payload FROM r13.evidence
                    WHERE observation_id=%s AND version=%s AND kind='offer.sample'""",
                (oid, version),
            ).fetchone()
            if fact:
                materialize_offer(db, ctx, fact["id"], fact["payload"])
            db.execute(
                "UPDATE r13.observation SET current_version=%s WHERE id=%s AND current_version=%s",
                (version, oid, expected),
            )
        return version
