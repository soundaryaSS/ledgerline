"""Customer wallet balances, stored as integer cents."""

from __future__ import annotations

import sqlite3


def _ensure(conn: sqlite3.Connection, customer_id: str) -> None:
    conn.execute(
        "INSERT INTO wallets (customer_id, balance_cents) VALUES (?, 0)"
        " ON CONFLICT DO NOTHING",
        (customer_id,),
    )


def credit(conn: sqlite3.Connection, customer_id: str, amount_cents: int) -> None:
    """Add cents to a wallet.

    Callers own the surrounding transaction; this function never commits.
    """
    _ensure(conn, customer_id)
    conn.execute(
        "UPDATE wallets SET balance_cents = balance_cents + ? WHERE customer_id = ?",
        (amount_cents, customer_id),
    )


def debit(conn: sqlite3.Connection, customer_id: str, amount_cents: int) -> None:
    """Remove cents from a wallet.

    Callers own the surrounding transaction; this function never commits.
    """
    _ensure(conn, customer_id)
    conn.execute(
        "UPDATE wallets SET balance_cents = balance_cents - ? WHERE customer_id = ?",
        (amount_cents, customer_id),
    )


def balance_cents(conn: sqlite3.Connection, customer_id: str) -> int:
    row = conn.execute(
        "SELECT balance_cents FROM wallets WHERE customer_id = ?", (customer_id,)
    ).fetchone()
    if row is None:
        return 0
    return int(row["balance_cents"])
