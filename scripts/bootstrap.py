"""Initialize the shared cluster and assign separate application roles."""
import os
from pathlib import Path

import psycopg
from psycopg import sql

def connect(database):
    return psycopg.connect(host=os.environ["PGHOST"], port=os.getenv("PGPORT", "5432"),
                           user="postgres", password=os.environ["PG_PASSWORD"],
                           dbname=database, autocommit=True)

def bootstrap():
    with connect("postgres") as admin:
        for role, key in [("tide_reader", "READER_PASSWORD"), ("tide_writer", "WRITER_PASSWORD"),
                          ("miniflux", "FEED_DB_PASSWORD")]:
            if not admin.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(os.environ[key])))
        for database, owner in [("markettide", "postgres"), ("miniflux", "miniflux")]:
            if not admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (database,)).fetchone():
                admin.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(database), sql.Identifier(owner)))
            admin.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(database)))
        admin.execute("GRANT CONNECT ON DATABASE markettide TO tide_reader, tide_writer")
    with connect("markettide") as conn, conn.transaction():
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute((Path(__file__).resolve().parents[1] / "db/schema.sql").read_text(encoding="utf-8"))

if __name__ == "__main__":
    bootstrap()
