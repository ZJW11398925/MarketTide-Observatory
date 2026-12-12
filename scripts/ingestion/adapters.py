"""Read Miniflux entries and changedetection history, never poll their target pages."""

import base64
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen

from . import social
from .contract import (
    Batch,
    CapabilityDescriptor,
    Registration,
    Registry,
    Reject,
    clean_url,
    page,
    require,
    sequence,
)

FEED_MISSING = ("body", "author", "engagement", "original_query")
WATCH_MISSING = ("html", "processor_history", "sales_basis", "reviews", "listing")


def api(kind, path, raw=False, instance="primary"):
    prefix = "" if instance == "primary" else instance.upper() + "_"
    if kind == "feed":
        user = os.getenv(prefix + "FEED_USER", "admin")
        credentials = base64.b64encode(f"{user}:{os.environ[prefix + 'FEED_PASSWORD']}".encode()).decode()
        base, headers = os.environ[prefix + "FEED_URL"], {"Authorization": f"Basic {credentials}"}
    else:
        base, headers = (
            os.environ[prefix + "CHANGE_URL"],
            {"x-api-key": os.environ[prefix + "CHANGE_API_KEY"]},
        )
    try:
        with urlopen(Request(base.rstrip("/") + path, headers=headers), timeout=20) as response:
            return response.read().decode("utf-8") if raw else json.load(response)
    except HTTPError as e:
        if e.code in (401, 403):
            raise Reject("auth_expired") from None
        if e.code == 429:
            error = Reject("rate_limited")
            retry = e.headers.get("Retry-After", "")
            if retry.isdigit():
                error.retry_after = int(retry)
            raise error from None
        if e.code == 404:
            raise Reject("history_gap" if "/history/" in path else "target_changed") from None
        raise


def path(kind, key):
    return ("/v1/feeds/" if kind == "feed" else "/api/v1/watch/") + quote(key, safe="")


def inspect(kind, key, instance="primary"):
    meta = api(kind, path(kind, key), instance=instance)
    return clean_url(meta["feed_url" if kind == "feed" else "url"]), meta


def target(ctx, kind):
    url, meta = inspect(kind, ctx["upstream"], ctx["instance"])
    require(url == ctx["target"], "target_changed")
    return meta


def record(key, subject, at, url, payload, grade="C"):
    return dict(
        record_key=key,
        subject=subject,
        observed_at=at.isoformat(),
        evidence_url=clean_url(url),
        evidence_grade=grade,
        payload=payload,
    )


def entry_id(r, c):
    key = r["record_key"]
    namespace = f"miniflux:{c['instance']}:feed:{c['upstream']}"
    if c.get("generation", 1) > 1:
        namespace += f":generation:{c['generation']}"
    return key, dict(namespace=namespace, key=key)


def entry_record(ctx, raw, at, grade="C"):
    key = str(raw["id"])
    payload = dict(kind="content.seen", title=raw["title"], published_at=raw["published_at"])
    return record(key, entry_id(dict(record_key=key), ctx)[1], at, raw["url"], payload, grade)


def check_entry(group, c, raw):
    (r,) = group
    expected = entry_record(c, raw, datetime.fromisoformat(r["observed_at"]))
    require(r == dict(expected, observed_at=r["observed_at"]), "entry_mismatch")


def feed(ctx):
    meta = target(ctx, "feed")
    cursor = ctx["state"]["entry_id"]
    if cursor:
        # Include the last known item in a bounded continuity probe. A reset may
        # otherwise look like a legitimate empty page, even after IDs catch up.
        probe = urlencode(dict(after_entry_id=cursor - 1, order="id", direction="asc", limit=1))
        head = api("feed", path("feed", ctx["upstream"]) + "/entries?" + probe, instance=ctx["instance"])[
            "entries"
        ]
        anchor = ctx.get("anchor")
        require(
            head
            and head[0]["id"] == cursor
            and str(head[0]["feed_id"]) == ctx["upstream"]
            and anchor
            and urlsplit(head[0]["url"])._replace(query="", fragment="").geturl() == anchor["url"]
            and head[0].get("title") == anchor["source"]["title"]
            and same_time(head[0].get("published_at"), anchor["source"]["published_at"]),
            "identity_conflict",
        )
    query = urlencode(dict(after_entry_id=cursor, order="id", direction="asc", limit=100))
    entries = api("feed", path("feed", ctx["upstream"]) + "/entries?" + query, instance=ctx["instance"])[
        "entries"
    ]
    now = datetime.now(timezone.utc)
    sources, records = {}, []
    for item in entries:
        require(str(item["feed_id"]) == ctx["upstream"] and type(item["id"]) is int, "target_changed")
        url = urlsplit(item["url"])
        if ctx["mode"] == "dual":
            require(not url.query and not url.fragment, "unrepresentable")
        raw = dict(
            id=item["id"],
            title=item.get("title"),
            published_at=item.get("published_at"),
            url=clean_url(url._replace(query="", fragment="").geturl()),
        )
        cursor = raw["id"]
        sources[str(cursor)] = raw
        records.append(entry_record(ctx, raw, now))
    issues = ["upstream_fetch_failed"] if meta.get("parsing_error_message") else []
    checked = datetime.fromisoformat(meta["checked_at"]) if meta.get("checked_at") else None
    return Batch(
        page(ctx, records, {"entry_id": cursor}, len(entries) == 100, issues), sources, FEED_MISSING, checked
    )


def same_time(left, right):
    if left is None or right is None:
        return left is right
    return datetime.fromisoformat(left) == datetime.fromisoformat(right)


def watch_id(r, c):
    return r["record_key"], dict(namespace=f"changedetection:{c['instance']}:watch", key=c["upstream"])


def parse_watch(raw, c):
    label = raw["label"]
    parsed = re.fullmatch(r"In Stock: (True|False|None) - Price:\s*([0-9]+(?:\.[0-9]+)?)?", label)
    if not parsed or not c["config"].get("verified_offer"):
        return dict(kind="page.change", source_label=label)
    price = dict(amount=parsed[2], currency=c["currency"]) if parsed[2] and c["currency"] else None
    return dict(
        kind="offer.sample",
        price=price,
        in_stock={"True": True, "False": False, "None": None}[parsed[1]],
        sales_label=None,
        source_label=label,
    )


def check_watch(group, c, raw):
    (r,) = group
    at = datetime.fromisoformat(r["observed_at"])
    require(
        str(raw["timestamp"]) == r["record_key"]
        and raw["timestamp"] == at.timestamp()
        and r["evidence_url"] == c["target"]
        and (not c.get("starts") or at >= c["starts"]),
        "snapshot_time",
    )
    require(r["payload"] == parse_watch(raw, c), "snapshot_mismatch")
    if c.get("mode") == "dual":
        check_legacy_watch(raw, c, r["payload"])


def qualify_watch(config):
    processor = config.get("processor")
    verified = config.get("verified_offer") is True
    require(
        (verified and processor in (None, "restock_diff"))
        or (not verified and processor == "text_json_diff"),
        "watch_policy",
    )


def legacy_watch_values(raw, c):
    """Independent equivalent of v1 watch_rows, using the upstream label only."""
    qualify_watch(c["config"])
    label = raw["label"]
    price = stock = None
    kind = "page.change"
    if c["config"].get("verified_offer"):
        m = re.fullmatch(r"In Stock: (True|False|None) - Price:\s*([0-9]+(?:\.[0-9]+)?)?", label)
        if m:
            stock = {"True": True, "False": False, "None": None}[m[1]]
            if m[2] and c["currency"]:
                price = Decimal(m[2])
            kind = "offer.sample"
    return kind, label, price, stock


def check_legacy_watch(raw, c, payload):
    actual = payload.get("price")
    require(
        legacy_watch_values(raw, c)
        == (
            payload["kind"],
            payload.get("source_label"),
            Decimal(actual["amount"]) if actual else None,
            payload.get("in_stock"),
        ),
        "legacy_mismatch",
    )


def watch(ctx):
    meta = target(ctx, "watch")
    if ctx["mode"] == "dual":
        qualify_watch(ctx["config"])
    processor = ctx["config"].get("processor") or (
        "restock_diff" if ctx["config"].get("verified_offer") else None
    )
    if processor:
        require(meta["processor"] == processor, "target_changed")
    issues = ["upstream_fetch_failed"] if meta.get("last_error") else []
    prefix = path("watch", ctx["upstream"]) + "/history"
    history = api("watch", prefix, instance=ctx["instance"])
    cursor = ctx["state"]["timestamp"]
    stamps = sorted(int(k) for k in history)
    if cursor and cursor not in stamps:
        raise Reject("history_gap")
    pending = [s for s in stamps if s > cursor and (not ctx["starts"] or s >= ctx["starts"].timestamp())]
    records, sources = [], {}
    for stamp in pending[:5]:
        label = api("watch", f"{prefix}/{stamp}", raw=True, instance=ctx["instance"]).strip()
        raw = dict(timestamp=stamp, label=label)
        sources[str(stamp)] = raw
        payload = parse_watch(raw, ctx)
        if payload["kind"] == "page.change":
            issues.append("unparsed_snapshot")
        key = str(stamp)
        records.append(
            record(
                key,
                watch_id(dict(record_key=key), ctx)[1],
                datetime.fromtimestamp(stamp, timezone.utc),
                ctx["target"],
                payload,
            )
        )
        cursor = stamp
    if pending:
        require(target(ctx, "watch").get("processor") == meta.get("processor"), "target_changed")
    checked = datetime.fromtimestamp(meta["last_checked"], timezone.utc) if meta.get("last_checked") else None
    return Batch(
        page(ctx, records, {"timestamp": cursor}, len(pending) > 5, issues), sources, WATCH_MISSING, checked
    )


def old_entry(ctx, row):
    raw = dict(
        id=int(row["external_key"]),
        title=row["label"],
        published_at=row["observed_at"].isoformat(),
        url=row["evidence_url"],
    )
    return (
        entry_record(ctx, raw, row["imported_at"], row["evidence_grade"]),
        raw,
        (*FEED_MISSING, "read_time"),
    )


def old_watch(ctx, row):
    key = row["external_key"]
    require(
        int(key) == row["observed_at"].timestamp() and row["evidence_url"] == ctx["target"], "snapshot_time"
    )
    raw = dict(timestamp=int(key), label=row["label"])
    payload = parse_watch(raw, ctx)
    if payload["kind"] == "offer.sample":
        payload["price"] = (
            dict(amount=str(row["price"]), currency=ctx["currency"]) if row["price"] is not None else None
        )
        payload["in_stock"] = row["in_stock"]
    return (
        record(
            key,
            watch_id(dict(record_key=key), ctx)[1],
            row["observed_at"],
            row["evidence_url"],
            payload,
            row["evidence_grade"],
        ),
        raw,
        WATCH_MISSING,
    )


@dataclass(frozen=True)
class Legacy:
    name: str
    history: Callable
    defaults: dict
    qualify: Callable = lambda config: None
    reference: Callable | None = None


readers = {
    "feed": Legacy("miniflux", old_entry, {}),
    "watch": Legacy(
        "changedetection", old_watch, {"time_basis": "snapshot_time"}, qualify_watch, legacy_watch_values
    ),
}
registry = Registry()
social.register(registry)
registry.register(
    "miniflux",
    Registration(
        CapabilityDescriptor(frozenset(["content.seen"]), "entries-v1", "entries-1"),
        sequence("miniflux.after_id", "entry_id", anchor=True),
        entry_id,
        check_entry,
        feed,
    ),
)
registry.register(
    "changedetection",
    Registration(
        CapabilityDescriptor(frozenset(["offer.sample", "page.change"]), "history-v1", "restock-1", limit=5),
        sequence("changedetection.epoch", "timestamp"),
        watch_id,
        check_watch,
        watch,
        parse_watch,
    ),
)
