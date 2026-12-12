"""Backward-compatible ingestion CLI."""

import argparse
import logging
import os
import time

import psycopg
from ingestion.control import api as api
from ingestion.control import bind, readers, sync
from psycopg.rows import dict_row


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    for cmd in ["once", "loop"]:
        commands.add_parser(cmd)
    attach = commands.add_parser("bind")
    attach.add_argument("kind", choices=sorted(readers))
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
