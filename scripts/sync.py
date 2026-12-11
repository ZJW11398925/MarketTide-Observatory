"""Import observations from Miniflux and changedetection.io using their public APIs."""
import argparse
import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row

def api(kind, path, raw=False):
    if kind == "feed":
        user = os.getenv("FEED_USER", "admin")
        credentials = base64.b64encode(f"{user}:{os.environ['FEED_PASSWORD']}".encode()).decode()
        base, headers = os.environ["FEED_URL"], {"Authorization": f"Basic {credentials}"}
    else:
        base, headers = os.environ["CHANGE_URL"], {"x-api-key": os.environ["CHANGE_API_KEY"]}
    with urlopen(Request(base.rstrip("/") + path, headers=headers), timeout=30) as response:
        return response.read().decode("utf-8") if raw else json.load(response)

def bind(db, args):
    key = quote(args.external_id, safe="")
    if args.kind == "feed":
        url = api("feed", f"/v1/feeds/{key}")["feed_url"]
    else:
        url = api("watch", f"/api/v1/watch/{key}")["url"]
    record = (args.kind, args.external_id, args.market, args.topic, url, args.currency)
    with db.transaction():
        db.execute("""INSERT INTO source(kind,external_id,market,topic,url,currency)
                      VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(kind,external_id) DO NOTHING""", record)
        existing = db.execute("SELECT kind,external_id,market,topic,url,currency FROM source WHERE kind=%s AND external_id=%s",
                              record[:2]).fetchone()
        if tuple(existing.values()) != record:
            raise ValueError("Existing binding differs. Review the source and its history before reclassification.")

def feed_rows(source):
    cursor = source["cursor_value"]
    while True:
        query = urlencode(dict(after_entry_id=cursor, order="id", direction="asc", limit=100))
        path = f"/v1/feeds/{int(source['external_id'])}/entries?{query}"
        entries = api("feed", path)["entries"]
        if not entries:
            return
        for entry in entries:
            if entry["id"] <= cursor:
                raise ValueError("Non-increasing feed cursor")
            cursor = entry["id"]
            yield cursor, entry["published_at"], entry["url"], entry["title"], None, None

def watch_rows(source, watch):
    path = "/api/v1/watch/" + quote(source["external_id"], safe="")
    if watch["url"] != source["url"]:
        raise ValueError("Watch target changed")
    history = api("watch", path + "/history")
    for stamp in sorted(int(key) for key in history if int(key) > source["cursor_value"]):
        label = api("watch", f"{path}/history/{stamp}", raw=True).strip()
        price = stock = None
        if watch.get("processor") == "restock_diff":
            match = re.fullmatch(r"In Stock: (True|False|None) - Price:\s*([0-9]+(?:\.[0-9]+)?)?", label)
            if match:
                stock = {"True": True, "False": False, "None": None}[match[1]]
                if match[2] and source["currency"]:
                    price = Decimal(match[2])
        yield stamp, datetime.fromtimestamp(stamp, timezone.utc), source["url"], label, price, stock

def sync(db):
    failures = 0
    for item in db.execute("SELECT id FROM source WHERE enabled ORDER BY id").fetchall():
        try:
            with db.transaction():
                source = db.execute("SELECT * FROM source WHERE id=%s FOR UPDATE SKIP LOCKED", (item["id"],)).fetchone()
                if source is None:
                    continue
                if source["kind"] == "feed":
                    feed = api("feed", f"/v1/feeds/{int(source['external_id'])}")
                    if feed["feed_url"] != source["url"]:
                        raise ValueError("Feed target changed")
                    upstream_error = feed.get("parsing_error_message")
                    rows = feed_rows(source)
                else:
                    watch = api("watch", "/api/v1/watch/" + quote(source["external_id"], safe=""))
                    upstream_error = watch.get("last_error")
                    rows = watch_rows(source, watch)
                cursor = source["cursor_value"]
                for key, at, url, label, price, stock in rows:
                    db.execute("""INSERT INTO observation(source_id,external_key,observed_at,evidence_url,label,price,in_stock)
                                  VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                               (item["id"], str(key), at, url, label, price, stock))
                    cursor = key
                db.execute("UPDATE source SET cursor_value=%s,last_success=now(),last_error=%s WHERE id=%s",
                           (cursor, upstream_error or None, item["id"]))
                if upstream_error:
                    failures += 1
        except Exception as exc:
            failures += 1
            reason = type(exc).__name__
            logging.error("Source %s failed (%s)", item["id"], reason)
            db.execute("UPDATE source SET last_error=%s WHERE id=%s", (reason, item["id"]))
    return failures

def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for cmd in ["once", "loop"]:
        commands.add_parser(cmd)
    attach = commands.add_parser("bind")
    attach.add_argument("kind", choices=["feed", "watch"])
    attach.add_argument("external_id")
    attach.add_argument("market", choices=["child-art-ai", "campus-ai"])
    attach.add_argument("topic")
    attach.add_argument("--currency", help="Verified page currency, e.g. CNY")
    args = parser.parse_args()
    while True:
        try:
            with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
                if args.command == "bind":
                    bind(db, args)
                    return 0
                failures = sync(db)
                if args.command == "once":
                    return int(bool(failures))
        except Exception as exc:
            if args.command != "loop":
                raise
            logging.error("Sync cycle failed (%s)", type(exc).__name__)
        time.sleep(int(os.getenv("SYNC_INTERVAL_SECONDS", "300")))

if __name__ == "__main__":
    raise SystemExit(main())
