"""Top-up lifecycle.

A top-up is a customer paying PayRail to add money to their Ledgerline wallet.
PayRail tells us what happened through webhooks (see webhooks.py).

All functions here operate inside the caller's transaction and never commit.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from typing import Any

# Allowed status changes. Anything not listed is rejected.
TRANSITIONS: dict[str, set[str]] = {
    "pending": {"paid", "failed"},
    "paid": {"partially_refunded", "refunded"},
    "partially_refunded": {"partially_refunded", "refunded"},
    "failed": set(),
    "refunded": set(),
}


class TopupNotFound(Exception):
    pass


class InvalidTransition(Exception):
    pass


class RefundBeforePayment(Exception):
    """A refund arrived while the top-up is still pending (out of order)."""


def create_topup(
    conn: sqlite3.Connection, customer_id: str, amount_cents: int, currency: str
) -> dict[str, Any]:
    now = time.time()
    topup_id = f"tp_{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO topups (id, customer_id, amount_cents, currency, status,"
        " refunded_cents, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (topup_id, customer_id, amount_cents, currency, "pending", now, now),
    )
    return get_topup(conn, topup_id)


def get_topup(conn: sqlite3.Connection, topup_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM topups WHERE id = ?", (topup_id,)).fetchone()
    if row is None:
        raise TopupNotFound(topup_id)
    return dict(row)


def transition_changed(
    conn: sqlite3.Connection, topup_id: str, new_status: str
) -> tuple[dict[str, Any], bool]:
    """Move a top-up to a new status, returning (topup, actually_changed).

    Re-sending the current status is a no-op and reports changed=False so
    callers never apply side effects (wallet credit, notification) twice.
    """
    topup = get_topup(conn, topup_id)
    current = topup["status"]
    if current == new_status:
        return topup, False
    if new_status not in TRANSITIONS.get(current, set()):
        raise InvalidTransition(f"{current} -> {new_status}")
    cur = conn.execute(
        "UPDATE topups SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
        (new_status, time.time(), topup_id, current),
    )
    if cur.rowcount != 1:
        raise InvalidTransition(f"concurrent transition: {current} -> {new_status}")
    return get_topup(conn, topup_id), True


def transition(
    conn: sqlite3.Connection, topup_id: str, new_status: str
) -> dict[str, Any]:
    topup, _ = transition_changed(conn, topup_id, new_status)
    return topup


def apply_refund(
    conn: sqlite3.Connection, topup_id: str, amount_cents: int
) -> dict[str, Any]:
    """Apply one (partial or full) refund atomically.

    Raises RefundBeforePayment when the payment has not arrived yet;
    webhooks.py stores those events until payment succeeds.
    """
    topup = get_topup(conn, topup_id)
    status = topup["status"]
    if status == "pending":
        raise RefundBeforePayment(topup_id)
    if status not in {"paid", "partially_refunded"}:
        raise InvalidTransition(f"cannot refund {status} topup")
    if amount_cents <= 0:
        raise InvalidTransition("refund amount must be positive")

    refunded = int(topup["refunded_cents"]) + amount_cents
    if refunded > int(topup["amount_cents"]):
        raise InvalidTransition("refund exceeds topup amount")
    new_status = "refunded" if refunded == int(topup["amount_cents"]) else "partially_refunded"
    cur = conn.execute(
        "UPDATE topups SET refunded_cents = ?, status = ?, updated_at = ?"
        " WHERE id = ? AND status = ? AND refunded_cents = ?",
        (
            refunded,
            new_status,
            time.time(),
            topup_id,
            status,
            topup["refunded_cents"],
        ),
    )
    if cur.rowcount != 1:
        raise InvalidTransition("concurrent refund update")
    return get_topup(conn, topup_id)
