"""Read only public RSSHub results or an explicitly authorized single-note detail."""

import json
import os
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection
from urllib.parse import quote, urlsplit
from urllib.request import urlopen

from defusedxml import ElementTree

from .catalog import select_version
from .contract import (
    Batch,
    CapabilityDescriptor,
    CheckpointCodec,
    Registration,
    Reject,
    clean_url,
    page,
    require,
)

KINDS = frozenset(["content.seen", "engagement.sample"])
B_FIELDS = {"Play": "plays", "Favorite": "favorites", "Danmaku": "danmaku", "Comment": "comments"}
X_FIELDS = {
    "likedCount": "likes",
    "collectedCount": "favorites",
    "commentCount": "comments",
    "sharedCount": "shares",
}
VERSION = "rsshub-2026.12.11-8834.ga137766"


def public_results(keyword=None):
    base = os.environ.get("RSSHUB_URL", "http://rsshub:1200").rstrip("/")
    path = "/bilibili/vsearch/" + quote(keyword, safe="") if keyword else "/bilibili/hot-search"
    with urlopen(clean_url(base + path), timeout=25) as response:
        body = response.read(2_000_001)
    at = datetime.now(timezone.utc)
    require(len(body) <= 2_000_000, "page_limit")
    channel = ElementTree.fromstring(body).find("channel")
    built = parsedate_to_datetime(channel.findtext("lastBuildDate")).astimezone(timezone.utc)
    require(built <= at and (at - built).total_seconds() < 3600, "stale_source")
    hits = []
    for item in channel.findall("item")[:30]:
        title = item.findtext("title")
        require(title, "missing_title")
        if not keyword:
            hits.append(dict(title=title))
            continue
        link = item.findtext("link")
        match = re.fullmatch(r"https?://www\.bilibili\.com/video/(av[0-9]+|BV[0-9A-Za-z]+)/?", link)
        require(match, "target_changed")
        # Limit extraction to the route's header. Discard descriptions, creator identifiers and embeds.
        header = re.split(r"(?:<br\s*/?>\s*){2}", item.findtext("description") or "", maxsplit=1, flags=re.I)[
            0
        ]
        names = "|".join(map(re.escape, B_FIELDS))
        fields = {
            name: value.strip()
            for name, value in re.findall(rf"(?:^|[>\s])({names}):[ \t]*(.*?)(?=\s+(?:{names}):|<|$)", header)
        }
        require(fields, "unknown_source_format")
        hits.append(
            dict(
                title=title,
                url=clean_url(link),
                native_id=match[1],
                counts=fields,
                published=parsedate_to_datetime(item.findtext("pubDate")).isoformat(),
            )
        )
    require(hits and len(channel.findall("item")) <= 30, "invalid_result")
    return dict(built=built.isoformat(), read_at=at.isoformat(), route=path, hits=hits)


def reading(raw):
    if raw in (None, ""):
        return dict(quality="unavailable", raw=None, value=None)
    raw = str(raw)
    if re.fullmatch("[0-9]+", raw):
        return dict(quality="exact", raw=raw, value=int(raw))
    return dict(quality="display", raw=raw, value=None)


def facts(ctx, raw, at, slot, namespace, fields):
    platform = namespace.split(":")[0]
    metrics = [
        dict(
            metric_id=platform + "." + metric,
            definition_version=select_version(ctx["definitions"], platform + "." + metric, at),
            raw_name=name,
            reading=reading(raw["counts"].get(name)),
        )
        for name, metric in fields.items()
    ]
    key = raw["native_id"] + "@" + slot
    records = [
        dict(
            record_key=key,
            subject=dict(namespace=namespace, key=raw["native_id"]),
            observed_at=at,
            evidence_url=ctx["target"],
            evidence_grade="C",
            payload=p,
        )
        for p in (
            dict(kind="content.seen", title=raw["title"], published_at=raw.get("published")),
            dict(kind="engagement.sample", metrics=metrics),
        )
    ]
    return Batch(
        page(ctx, records, dict(completed_slot=slot)),
        {key: raw},
        ("body", "author", "comments_text", "unrequested_metrics"),
    )


def video(ctx):
    data = public_results(ctx["config"]["keyword"])
    if data["built"] == ctx["state"]["completed_slot"]:
        return Batch(page(ctx, [], ctx["state"]), {})
    hit = next((h for h in data["hits"] if h["native_id"] == ctx["upstream"]), None)
    require(hit and hit["url"] == ctx["target"], "outside_search_window")
    return facts(
        ctx,
        dict(hit, built=data["built"], route=data["route"]),
        data["read_at"],
        data["built"],
        "bilibili:video",
        B_FIELDS,
    )


def note(ctx):
    require(ctx["config"].get("authorized") is True, "auth_expired")
    ref = ctx["config"]["credential_ref"]
    require(re.fullmatch("XHS_NOTE_[A-Z0-9_]+", ref) and os.getenv(ref), "auth_expired")
    url = os.environ["XHS_URL"].rstrip("/") + "/api/v1/feeds/detail"
    require(
        re.fullmatch(r"http://(127\.0\.0\.1|localhost|xhs):[0-9]+/api/v1/feeds/detail", url), "unsafe_url"
    )
    body = dict(feed_id=ctx["upstream"], xsec_token=os.environ[ref], load_all_comments=False)
    token = os.environ.get("XHS_TOKEN")
    require(token, "auth_expired")
    # No redirects or proxy forwarding for either credential.
    endpoint = urlsplit(url)
    conn = HTTPConnection(endpoint.hostname, endpoint.port, timeout=40)
    try:
        conn.request(
            "POST",
            endpoint.path,
            json.dumps(body).encode(),
            {"Content-Type": "application/json", "Authorization": "Bearer " + token},
        )
        with conn.getresponse() as response:
            if response.status != 200:
                raise Reject(
                    {401: "auth_expired", 403: "auth_expired", 429: "rate_limited"}.get(
                        response.status, "transient"
                    )
                )
            result = json.load(response)
    finally:
        conn.close()
    require(result.get("success"), "auth_expired")
    data = result["data"]
    obj = data.get("data", data)["note"]
    require(obj["noteId"] == ctx["upstream"], "identity_conflict")
    raw = dict(
        native_id=obj["noteId"],
        title=obj.get("title"),
        counts={k: obj["interactInfo"].get(k) for k in X_FIELDS},
    )
    return facts(ctx, raw, datetime.now(timezone.utc).isoformat(), ctx["slot"], "xiaohongshu:note", X_FIELDS)


def detail(namespace, fields, source, version, read, period):
    def transition(records, state, c):
        slot = state["completed_slot"]
        last = c["state"]["completed_slot"]
        require(
            slot and (not last or datetime.fromisoformat(slot) > datetime.fromisoformat(last)), "stale_source"
        )
        require(
            records[0]["record_key"] == c["upstream"] + "@" + slot and (not period or slot == c["slot"]),
            "slot",
        )

    def identity(r, c):
        return r["record_key"], dict(namespace=namespace, key=c["upstream"])

    def semantics(group, c, raw):
        require(
            len(group) == 2 and raw["native_id"] == c["upstream"] and group[0]["evidence_url"] == c["target"],
            "detail_group",
        )
        slot = c["slot"] if period else raw["built"]
        if period:
            elapsed = (
                datetime.fromisoformat(group[0]["observed_at"]) - datetime.fromisoformat(slot)
            ).total_seconds()
            require(0 <= elapsed < period, "slot")
        expected = facts(c, raw, group[0]["observed_at"], slot, namespace, fields)
        require(group == expected.page["records"], "detail_mismatch")

    codec = CheckpointCodec(
        "xhs.poll_slot" if period else "rsshub.build",
        dict(completed_slot=None),
        dict(
            type="object",
            required=["completed_slot"],
            additionalProperties=False,
            properties=dict(completed_slot=dict(type=["null", "string"], format="date-time")),
        ),
        transition,
        completed=lambda state, slot: state.get("completed_slot") == slot,
    )
    cap = CapabilityDescriptor(
        KINDS,
        version,
        version,
        empty=not period,
        limit=1,
        slot_seconds=period,
        metric_scope=(namespace.split(":")[0], namespace.split(":")[1], source),
    )
    return Registration(cap, codec, identity, semantics, read)


def register(registry):
    registry.register(
        "xiaohongshu_detail",
        detail("xiaohongshu:note", X_FIELDS, "detail.interactInfo", "xhs-detail-v1", note, 3600),
    )
    registry.register("rsshub_video", detail("bilibili:video", B_FIELDS, "rsshub.vsearch", VERSION, video, 0))
