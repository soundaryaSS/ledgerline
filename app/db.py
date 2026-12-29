"""SQLite helpers. Dev and tests use a file-backed database (see README)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS topups (
    id              TEXT PRIMARY KEY,
    customer_id     TEXT NOT NULL,
    amount_cents    INTEGER NOT NULL,
    currency        TEXT NOT NULL,
    status          TEXT NOT NULL,
    refunded_cents  INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS wallets (
    customer_id    TEXT PRIMARY KEY,
    balance_cents  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS processed_events (
    event_id      TEXT PRIMARY KEY,
    event_type    TEXT NOT NULL,
    processed_at  REAL NOT NULL
);

-- Verified events that cannot be applied yet because a dependency (for
-- example payment.succeeded) has not arrived. Keyed by the PayRail event id
-- so duplicate deliveries are still recognised as duplicates.
CREATE TABLE IF NOT EXISTS pending_events (
    event_id      TEXT PRIMARY KEY,
    event_type    TEXT NOT NULL,
    topup_id      TEXT NOT NULL,
    payload       TEXT NOT NULL,
    received_at   REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pending_events_topup
    ON pending_events (topup_id, received_at);

CREATE TABLE IF NOT EXISTS notifications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type       TEXT NOT NULL,
    payload          TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  REAL NOT NULL DEFAULT 0,
    last_error       TEXT,
    created_at       REAL NOT NULL,
    delivered_at     REAL,
    claimed_at       REAL
);

CREATE INDEX IF NOT EXISTS idx_notifications_due
    ON notifications (status, next_attempt_at);
"""


def connect(path: str) -> sqlite3.Connection:
    # Autocommit mode: multi-statement atomic units use transaction() below.
    conn = sqlite3.connect(
        path,
        check_same_thread=False,
        isolation_level=None,
        timeout=5.0,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block in a single immediate write transaction.

    BEGIN IMMEDIATE takes SQLite's write lock up front, so concurrent webhook
    deliveries are serialised before they can read idempotency state.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
