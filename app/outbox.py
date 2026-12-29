"""Durable notification outbox with retries and dead letters.

Webhook handlers enqueue notifications inside the same transaction as the
top-up/wallet changes. A separate worker (POST /admin/outbox/run) claims due
rows, calls the notifier outside the database lock, and records the outcome.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any

from app import config, db
from app.notifier import Notifier

log = logging.getLogger("ledgerline.outbox")

# How long a worker may hold an in-flight claim before another worker may
# reclaim it (crash recovery). Longer than the HTTP notifier's 3s timeout.
CLAIM_TIMEOUT_SECONDS = 60.0


def enqueue(
    conn: sqlite3.Connection, event_type: str, payload: dict[str, Any]
) -> int:
    """Insert a pending notification. Callers own the transaction."""
    cur = conn.execute(
        "INSERT INTO notifications"
        " (event_type, payload, status, attempts, next_attempt_at, created_at)"
        " VALUES (?, ?, 'pending', 0, 0, ?)",
        (
            event_type,
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
            time.time(),
        ),
    )
    return int(cur.lastrowid)


def _reclaim_stale_claims(conn: sqlite3.Connection, wall_now: float) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE notifications SET status = 'pending', claimed_at = NULL"
            " WHERE status = 'in_flight' AND claimed_at IS NOT NULL AND claimed_at < ?",
            (wall_now - CLAIM_TIMEOUT_SECONDS,),
        )


def _claim_next(conn: sqlite3.Connection, due_at: float) -> dict[str, Any] | None:
    with db.transaction(conn):
        row = conn.execute(
            "SELECT id, event_type, payload, attempts FROM notifications"
            " WHERE status = 'pending' AND next_attempt_at <= ?"
            " ORDER BY id LIMIT 1",
            (due_at,),
        ).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE notifications SET status = 'in_flight', claimed_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (time.time(), row["id"]),
        )
        if cur.rowcount != 1:
            return None
        return dict(row)


def _mark_delivered(conn: sqlite3.Connection, notification_id: int) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE notifications SET status = 'delivered', delivered_at = ?,"
            " last_error = NULL, claimed_at = NULL"
            " WHERE id = ? AND status = 'in_flight'",
            (time.time(), notification_id),
        )


def _mark_failed(
    conn: sqlite3.Connection,
    notification_id: int,
    previous_attempts: int,
    error: str,
    due_at: float,
) -> None:
    attempts = previous_attempts + 1
    with db.transaction(conn):
        if attempts >= config.MAX_NOTIFY_ATTEMPTS:
            conn.execute(
                "UPDATE notifications SET status = 'dead', attempts = ?,"
                " last_error = ?, claimed_at = NULL"
                " WHERE id = ? AND status = 'in_flight'",
                (attempts, error, notification_id),
            )
            return
        delay = min(
            config.BACKOFF_BASE_SECONDS * (2 ** (attempts - 1)),
            config.BACKOFF_CAP_SECONDS,
        )
        conn.execute(
            "UPDATE notifications SET status = 'pending', attempts = ?,"
            " last_error = ?, next_attempt_at = ?, claimed_at = NULL"
            " WHERE id = ? AND status = 'in_flight'",
            (attempts, error, due_at + delay, notification_id),
        )


def run(
    conn: sqlite3.Connection, notifier: Notifier, now: float | None = None
) -> dict[str, int]:
    """Deliver every notification due at `now` (default: current time)."""
    due_at = time.time() if now is None else float(now)
    _reclaim_stale_claims(conn, time.time())
    delivered = 0
    failed = 0

    while True:
        row = _claim_next(conn, due_at)
        if row is None:
            break
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            payload = {}
        try:
            notifier.send(row["event_type"], payload)
        except Exception as exc:  # noqa: BLE001 - any notifier failure must be retried
            failed += 1
            error = str(exc) or type(exc).__name__
            _mark_failed(conn, int(row["id"]), int(row["attempts"]), error, due_at)
        else:
            delivered += 1
            _mark_delivered(conn, int(row["id"]))

    return {"delivered": delivered, "failed": failed}


def list_dead_letters(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, event_type, payload, attempts, last_error"
        " FROM notifications WHERE status = 'dead' ORDER BY id"
    ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "event_type": row["event_type"],
            "payload": json.loads(row["payload"]),
            "attempts": int(row["attempts"]),
            "last_error": row["last_error"],
        }
        for row in rows
    ]


def replay_dead_letter(conn: sqlite3.Connection, dead_letter_id: int) -> bool:
    with db.transaction(conn):
        row = conn.execute(
            "SELECT id FROM notifications WHERE id = ? AND status = 'dead'",
            (dead_letter_id,),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "UPDATE notifications SET status = 'pending', attempts = 0,"
            " next_attempt_at = 0, last_error = NULL, claimed_at = NULL,"
            " delivered_at = NULL WHERE id = ? AND status = 'dead'",
            (dead_letter_id,),
        )
        return True
