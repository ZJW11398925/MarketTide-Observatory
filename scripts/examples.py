"""Register public example sources selected for the two market research tracks."""
import argparse
import base64
import json
import os
import sys
from urllib.request import Request, urlopen

import psycopg
from psycopg.rows import dict_row

from sync import api, bind

FEEDS = [
    ("https://artfulparent.com/feed/", "child-art-ai", "亲子美术活动"),
    ("https://github.com/microsoft/generative-ai-for-beginners/commits/main.atom", "campus-ai", "生成式 AI 入门课程更新"),
    (os.getenv("RSSHUB_URL", "http://rsshub:1200").rstrip("/") + "/huggingface/blog-zh",
     "campus-ai", "AI 工具与实践教程候选"),
]
PRODUCT = "https://www.sparkfun.com/raspberry-pi-ai-camera.html"

def post(kind, path, payload):
    if kind == "feed":
        token = base64.b64encode(f"admin:{os.environ['FEED_PASSWORD']}".encode()).decode()
        url, headers = os.environ["FEED_URL"], {"Authorization": f"Basic {token}"}
    else:
        url, headers = os.environ["CHANGE_URL"], {"x-api-key": os.environ["CHANGE_API_KEY"]}
    request = Request(url.rstrip("/") + path, data=json.dumps(payload).encode(),
                      headers={**headers, "Content-Type": "application/json"})
    with urlopen(request, timeout=90) as result:
        return json.load(result)

def example_feed(db, url, market, topic):
    feeds = api("feed", "/v1/feeds")
    feed = next((row for row in feeds if row["feed_url"] == url), None)
    if feed:
        entity = feed["id"]
    else:
        category = api("feed", "/v1/categories")[0]["id"]
        entity = post("feed", "/v1/feeds", {"feed_url": url, "category_id": category})["feed_id"]
    bind(db, argparse.Namespace(kind="feed", external_id=str(entity), market=market, topic=topic, currency=None))
    return entity

def example_watch(db, url, market, topic, currency):
    watches = api("watch", "/api/v1/watch")
    entity = next((key for key, row in watches.items() if row["url"] == url), None)
    if entity is None:
        entity = post("watch", "/api/v1/watch", {"url": url, "processor": "restock_diff",
                      "time_between_check": {"hours": 24}, "time_between_check_use_default": False})["uuid"]
    bind(db, argparse.Namespace(kind="watch", external_id=entity, market=market, topic=topic, currency=currency))
    return entity

if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        for feed_url, market_code, subject in FEEDS:
            print("Feed", example_feed(db, feed_url, market_code, subject), subject, flush=True)
        print("Watch", example_watch(db, PRODUCT, "campus-ai", "AI 视觉实验器材", "USD"))
