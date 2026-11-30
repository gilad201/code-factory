"""The only Postgres access: connect (also the dashboard's read-only sessions), listen for changes, apply the
schema, append an event."""

import json

import psycopg

from cfl import paths

CHANGED = "cfl_changed"  # schema.sql's triggers NOTIFY it with '<schema>.<table>' on every write the dashboard shows


def connect(dsn: str | None = None, read_only: bool = False) -> psycopg.Connection:
    conn = psycopg.connect(dsn or paths.dsn(), autocommit=True)
    if read_only:
        # SET, not the `options=` kwarg: that would replace the DSN's own options (the tests' search_path).
        conn.execute("SET default_transaction_read_only = on")
    return conn


def listen(dsn: str | None = None) -> tuple[psycopg.Connection, str]:
    """An autocommit connection listening on CHANGED, plus the schema whose notifications are this state's. The
    tests run in their own schema on the developer's database, and the channel is database-wide."""
    conn = connect(dsn)
    conn.execute(f"LISTEN {CHANGED}")
    schema = conn.execute("SELECT current_schema()").fetchone()[0]
    return conn, schema


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(paths.SCHEMA.read_text())


def event(conn: psycopg.Connection, kind: str, /, *, task_id=None, unit_id=None, step_id=None, **data) -> int:
    row = conn.execute(
        "INSERT INTO events (kind, task_id, unit_id, step_id, data) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (kind, task_id, unit_id, step_id, json.dumps(data)),
    ).fetchone()
    return row[0]
