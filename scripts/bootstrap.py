"""Initialize the shared cluster and assign separate application roles."""
import os
import hashlib
from pathlib import Path

import psycopg
from psycopg import sql

def connect(database):
    return psycopg.connect(host=os.environ["PGHOST"], port=os.getenv("PGPORT", "5432"),
                           user="postgres", password=os.environ["PG_PASSWORD"],
                           dbname=database, autocommit=True)

def migrate(conn):
    root = Path(__file__).resolve().parents[1] / "db"
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(142003)")
        conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        conn.execute((root / "schema.sql").read_text(encoding="utf-8"))
        conn.execute("CREATE SCHEMA IF NOT EXISTS r13")
        conn.execute("""CREATE TABLE IF NOT EXISTS r13.migration (
            name text PRIMARY KEY, checksum text NOT NULL, applied_at timestamptz DEFAULT now())""")
        files = sorted((root / "migrations").glob("*.sql"))
        applied = dict(conn.execute("SELECT name,checksum FROM r13.migration ORDER BY name"))
        if not files or list(applied) != [f.name for f in files[:len(applied)]]:
            raise RuntimeError("Missing or reordered migrations")
        for file in files:
            ddl = file.read_text(encoding="utf-8")
            checksum = hashlib.sha256(ddl.encode()).hexdigest()
            if file.name in applied:
                if applied[file.name] != checksum:
                    raise RuntimeError("Migration checksum mismatch: " + file.name)
                continue
            conn.execute(ddl)
            conn.execute("INSERT INTO r13.migration(name,checksum) VALUES (%s,%s)", (file.name, checksum))


def bootstrap():
    with connect("postgres") as admin:
        admin.execute("SELECT pg_advisory_lock(142002)")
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
    with connect("markettide") as conn:
        migrate(conn)

if __name__ == "__main__":
    bootstrap()
