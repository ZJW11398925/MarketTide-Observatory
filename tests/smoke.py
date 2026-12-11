"""Run inside a disposable Compose stack with tests/compose.yaml."""
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, "/app/scripts")
import psycopg
from psycopg.rows import dict_row
from examples import example_feed, example_watch
from sync import api, sync

def smoke(expected_price):
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row) as db:
        example_feed(db, "http://fixture:8080/feed.xml", "campus-ai", "CI feed")
        watch = example_watch(db, "http://fixture:8080/product.html", "child-art-ai", "CI product", "USD")
        api("watch", "/api/v1/watch/" + watch + "?recheck=1")
        for _ in range(60):
            sync(db)
            row = db.execute("SELECT price FROM observation WHERE price IS NOT NULL ORDER BY observed_at DESC LIMIT 1").fetchone()
            if row and row["price"] == Decimal(expected_price):
                break
            time.sleep(2)
        else:
            state = api("watch", "/api/v1/watch/" + watch)
            raise AssertionError(f"Expected {expected_price}. Watch error: {state.get('last_error')}")
        assert db.execute("SELECT count(*) AS n FROM observation WHERE label='Fixture lesson'").fetchone()["n"] == 1
        count = db.execute("SELECT count(*) AS n FROM observation").fetchone()["n"]
        assert sync(db) == 0
        assert db.execute("SELECT count(*) AS n FROM observation").fetchone()["n"] == count
        if expected_price == "24.50":
            prices = db.execute("SELECT DISTINCT price FROM observation WHERE price IS NOT NULL ORDER BY price").fetchall()
            assert [p["price"] for p in prices] == [Decimal("19.95"), Decimal("24.50")]
        print(f"Verified feed, historical price {expected_price} and replay ({count} observations).")

if __name__ == "__main__":
    smoke(sys.argv[1])
