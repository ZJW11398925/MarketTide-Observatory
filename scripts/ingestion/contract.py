"""Domain rules for v2. Source-specific policies live in registered readers."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

from jsonschema import Draft202012Validator, FormatChecker

schema = json.loads((Path(__file__).resolve().parents[2] / "docs/r1.3/page.schema.json").read_text("utf8"))
formats = FormatChecker()
if not {"uri", "uuid", "date-time"} <= formats.checkers.keys():
    raise RuntimeError("Install jsonschema[format]")
Draft202012Validator.check_schema(schema)
validator = Draft202012Validator(schema, format_checker=formats)


class Reject(ValueError):
    pass


def require(ok, reason="invalid_record"):
    if not ok:
        raise Reject(reason)


def clean_url(url):
    p = urlsplit(url)
    require(
        p.scheme in ("http", "https")
        and p.hostname
        and not p.username
        and not p.password
        and "@" not in p.netloc
        and "\\" not in url
        and not p.query
        and not p.fragment
        and not re.search(r"(?i)(token|password|api[_-]?key|signature|cookie)=", unquote(url)),
        "unsafe_url",
    )
    return url


def safe_evidence(value):
    if isinstance(value, dict):
        for key, item in value.items():
            require(
                not re.search(r"(?i)(token|password|cookie|authorization|api.?key|secret)", key), "credential"
            )
            safe_evidence(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            safe_evidence(item)
    elif isinstance(value, str):
        require(
            not re.search(
                r"(?i)(token|password|cookie|authorization|api.?key|secret)\s*[=:]", unquote(value)
            ),
            "credential",
        )


def digest(data):
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class CapabilityDescriptor:
    kinds: frozenset
    source_version: str
    parser: str
    empty: bool = True
    limit: int = 100
    slot_seconds: int = 0
    metric_scope: tuple = ()
    contract: str = "2.0"


@dataclass(frozen=True)
class CheckpointCodec:
    name: str
    initial: dict
    schema: dict
    transition: Callable
    version: int = 1
    completed: Callable | None = None
    anchor_key: Callable | None = None


@dataclass(frozen=True)
class Registration:
    capabilities: CapabilityDescriptor
    codec: CheckpointCodec
    identity: Callable
    semantics: Callable
    read: Callable
    reparse: Callable | None = None


@dataclass(frozen=True)
class Batch:
    page: dict
    # Independent, sanitized upstream fields keyed by observation, before parsing.
    sources: dict
    unavailable: tuple = ()
    upstream_checked: datetime | None = None


class Registry(dict):
    def register(self, name, entry):
        require(name not in self and isinstance(entry, Registration), "registration")
        cap, codec = entry.capabilities, entry.codec
        require(
            isinstance(cap, CapabilityDescriptor)
            and isinstance(codec, CheckpointCodec)
            and cap.kinds
            and cap.contract == "2.0"
            and 0 < cap.limit <= 100
            and (cap.slot_seconds == 0 or (cap.slot_seconds > 0 and callable(codec.completed)))
            and (("engagement.sample" not in cap.kinds) or len(cap.metric_scope) == 3)
            and all(callable(fn) for fn in (entry.read, entry.identity, entry.semantics, codec.transition))
            and codec.schema.get("additionalProperties") is False,
            "registration",
        )
        Draft202012Validator.check_schema(codec.schema)
        Draft202012Validator(codec.schema, format_checker=formats).validate(codec.initial)
        self[name] = entry


def page(ctx, records, state, more=False, issues=()):
    return dict(
        contract_version="2.0",
        binding_id=str(ctx["id"]),
        expected_revision=ctx["revision"],
        next_checkpoint=dict(codec=ctx["codec"], version=ctx["version"], state=state),
        has_more=more,
        health="upstream_warning" if issues else "ok",
        records=records,
        **({"issues": sorted(set(issues))} if issues else {}),
    )


def exact_ok(reading):
    return reading["quality"] != "exact" or (
        type(reading["value"]) is int
        and re.fullmatch("[0-9]+", reading["raw"])
        and int(reading["raw"]) == reading["value"]
    )


def valid_rating(r):
    low, high, value = (Decimal(r[k]) for k in ("scale_min", "scale_max", "value"))
    return low < high and low <= value <= high


def check_payload(p, ctx, cap):
    seen = set()
    for m in p.get("metrics", []):
        key = m["metric_id"]
        require(key not in seen and key.split(".")[0] == cap.metric_scope[0], "metric_identity")
        seen.add(key)
        require(exact_ok(m["reading"]), "reading")
    if p.get("price"):
        require(p["price"]["currency"] == ctx["currency"], "currency")
    reviews = p.get("reviews") or {}
    if reviews.get("count"):
        require(exact_ok(reviews["count"]), "reading")
    if reviews.get("rating"):
        require(valid_rating(reviews["rating"]), "rating")


def validate(batch, ctx, entry):
    p = batch.page
    require(validator.is_valid(p), "schema")
    safe_evidence(batch.sources)
    safe_evidence(p)
    cap, codec = entry.capabilities, entry.codec
    cp = p["next_checkpoint"]
    require(p["binding_id"] == str(ctx["id"]) and p["expected_revision"] == ctx["revision"], "binding")
    require(
        (cp["codec"], cp["version"]) == (ctx["codec"], ctx["version"]) == (codec.name, codec.version)
        and p["contract_version"] == cap.contract,
        "unsupported_version",
    )
    state = Draft202012Validator(codec.schema, format_checker=formats)
    require(state.is_valid(ctx["state"]) and state.is_valid(cp["state"]), "checkpoint")
    groups = defaultdict(list)
    require(not (cap.slot_seconds and p["has_more"]), "pagination")
    for r in p["records"]:
        clean_url(r["evidence_url"])
        require(r["payload"]["kind"] in cap.kinds, "capability")
        key, subject = entry.identity(r, ctx)
        require((key, subject) == (r["record_key"], r["subject"]), "identity_conflict")
        check_payload(r["payload"], ctx, cap)
        groups[key].append(r)
    require(groups.keys() == batch.sources.keys() and len(groups) <= cap.limit, "source_set")
    for key, group in groups.items():
        require(len({r["payload"]["kind"] for r in group}) == len(group) <= 2, "duplicate_fact")
        require(
            len({(digest(r["subject"]), r["observed_at"], r["evidence_url"]) for r in group}) == 1, "group"
        )
        require(isinstance(batch.sources[key], dict) and batch.sources[key], "missing_source")
        entry.semantics(group, ctx, batch.sources[key])
    if groups:
        require(cp["state"] != ctx["state"], "watermark")
        codec.transition(p["records"], cp["state"], ctx)
    else:
        require(cap.empty and cp["state"] == ctx["state"], "empty_progress")
    return groups


def sequence(name, field, *, anchor=False):
    def transition(records, state, ctx):
        keys = [r["record_key"] for r in records]
        require(all(re.fullmatch("[1-9][0-9]*", k) for k in keys), "watermark")
        ids = list(map(int, keys))
        require(
            ids == sorted(set(ids))
            and ids[0] > ctx["state"][field]
            and type(state[field]) is int
            and state[field] == ids[-1],
            "watermark",
        )

    return CheckpointCodec(
        name,
        {field: 0},
        dict(
            type="object",
            additionalProperties=False,
            required=[field],
            properties={field: dict(type="integer", minimum=0)},
        ),
        transition,
        anchor_key=(lambda state: str(state[field])) if anchor else None,
    )
