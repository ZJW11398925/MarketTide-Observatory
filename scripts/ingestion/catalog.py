"""Definitions are managed by a curator. There are no default comparison grants."""

from datetime import datetime

from psycopg.types.json import Jsonb

from .contract import exact_ok, require


def publish(db, d):
    key, version, boundary = d["metric_id"], d["definition_version"], d["effective_from"]
    require(d["verification_evidence"] and d["verified_at"] and d["definition_status"] == "active")
    fields = {
        k: d[k]
        for k in (
            "raw_name",
            "meaning",
            "unit",
            "scope",
            "source",
            "basis",
            "window",
            "deduplication",
            "verification_evidence",
            "verified_at",
        )
    }
    with db.transaction():
        if d["supersedes_version"]:
            require(
                db.execute(
                    """UPDATE r13.metric_definition SET valid_to=%s,status='retired'
                      WHERE metric_id=%s AND version=%s AND status='active' AND valid_to IS NULL""",
                    (boundary, key, d["supersedes_version"]),
                ).rowcount
                == 1,
                "predecessor",
            )
        db.execute(
            """INSERT INTO r13.metric_definition
            (metric_id,version,source_version,status,valid_from,valid_to,supersedes,definition)
            VALUES(%s,%s,%s,'active',%s,%s,%s,%s)""",
            (
                key,
                version,
                d["source_schema_version"],
                boundary,
                d["effective_to"],
                d["supersedes_version"],
                Jsonb(fields),
            ),
        )


def snapshot(db, cap):
    """Supply only the immutable version intervals required by this reader."""
    platform, scope, source = cap.metric_scope
    return db.execute(
        """SELECT metric_id,version,valid_from,valid_to FROM r13.metric_definition
        WHERE split_part(metric_id,'.',1)=%s AND definition->>'scope'=%s AND definition->>'source'=%s
        AND source_version=%s AND status IN ('active','retired')""",
        (platform, scope, source, cap.source_version),
    ).fetchall()


def select_version(definitions, key, at):
    instant = datetime.fromisoformat(at)
    matches = [
        d["version"]
        for d in definitions
        if d["metric_id"] == key
        and d["valid_from"] <= instant
        and (d["valid_to"] is None or instant < d["valid_to"])
    ]
    require(len(matches) == 1, "definition_period")
    return matches[0]


def resolve(db, m, at, cap):
    rows = db.execute(
        """SELECT version,definition FROM r13.metric_definition
        WHERE metric_id=%s AND source_version=%s AND status IN ('active','retired')
        AND tstzrange(valid_from,valid_to,'[)') @> %s::timestamptz""",
        (m["metric_id"], cap.source_version, at),
    ).fetchall()
    require(len(rows) == 1 and rows[0]["version"] == m["definition_version"], "definition_period")
    d = rows[0]["definition"]
    require(
        (d["raw_name"], d["scope"], d["source"]) == (m["raw_name"], *cap.metric_scope[1:]),
        "metric_definition",
    )


def permitted(db, refs, group, operation, methods):
    """refs are two (evidence_id, metric_id) pairs. methods is trusted, versioned code configuration."""
    if len(refs) != 2:
        return False
    result = db.execute(
        """SELECT policy,statement_timestamp() AS now FROM r13.comparison_group
                           WHERE id=%s AND version=%s""",
        group,
    ).fetchone()
    if not result or result["policy"].get("status") != "reviewed":
        return False
    g, now = result["policy"], result["now"]
    samples = db.execute(
        """SELECT m.*,d.definition,e.observed_at FROM r13.metric m
        JOIN r13.current_evidence e ON e.id=m.evidence_id JOIN r13.metric_definition d ON (d.metric_id,d.version)=(m.metric_id,m.version)
        WHERE (m.evidence_id,m.metric_id) IN ((%s,%s),(%s,%s)) AND d.status='active'
        AND tstzrange(valid_from,valid_to,'[)') @> e.observed_at""",
        (*refs[0], *refs[1]),
    ).fetchall()
    if len(samples) != 2 or len({r["observed_at"] for r in samples}) != 1:
        return False
    pair = sorted(f"{r['metric_id']}@{r['version']}" for r in samples)
    if len(set(pair)) < 2 or not set(pair) <= set(g.get("members", [])):
        return False
    scopes = set()
    for r in samples:
        if (
            r["quality"] != "exact"
            or not exact_ok(dict(r, value=int(r["value"])))
            or r["value"] != int(r["value"])
        ):
            return False
        d = r["definition"]
        scope = (operation, d["scope"], d["unit"], d["window"], d["deduplication"])
        if any(not item or "unknown" in item for item in scope):
            return False
        scopes.add(scope)
    for rule in g.get("approved_comparisons", []):
        if (
            rule.get("status") == "approved"
            and rule.get("reviewer")
            and rule.get("evidence_ref")
            and rule.get("group") == list(group)
            and sorted(rule.get("pair", [])) == pair
            and rule.get("operation") == operation
            and scopes == {methods.get(rule.get("method"))}
            and rule.get("from")
            and rule.get("until")
            and datetime.fromisoformat(rule["from"]) <= now < datetime.fromisoformat(rule["until"])
        ):
            return True
    return False
