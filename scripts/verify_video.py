"""Curator action after checking the installed RSSHub version and a public result."""

from datetime import datetime, timezone

from bootstrap import connect
from ingestion.catalog import publish
from ingestion.contract import require
from ingestion.social import B_FIELDS, VERSION, public_results


def verify(db, keyword):
    data = public_results(keyword)
    at = datetime.now(timezone.utc).isoformat()
    for field, key in B_FIELDS.items():
        require(any(field in h["counts"] for h in data["hits"]), "unverified_field")
        metric = "bilibili." + key
        if db.execute(
            "SELECT 1 FROM r13.metric_definition WHERE metric_id=%s AND version=1", (metric,)
        ).fetchone():
            continue
        publish(
            db,
            dict(
                metric_id=metric,
                definition_version=1,
                raw_name=field,
                source="rsshub.vsearch",
                scope="video",
                source_schema_version=VERSION,
                definition_status="active",
                meaning="Bilibili video search result / RSSHub " + field,
                unit="count",
                window="unknown",
                deduplication="unknown",
                basis="route display count",
                verification_evidence=VERSION
                + "/lib/routes/bilibili/vsearch.ts "
                + data["route"]
                + " "
                + data["built"],
                verified_at=at,
                effective_from=data["read_at"],
                effective_to=None,
                supersedes_version=None,
            ),
        )


if __name__ == "__main__":
    import sys

    with connect("markettide") as c, c.transaction():
        verify(c, sys.argv[1])
