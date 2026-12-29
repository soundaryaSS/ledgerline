"""PayRail webhook verification and handling.

PayRail signs each request. Header format:
    PayRail-Signature: t=<unix seconds>,v1=<hex hmac-sha256 of "<t>.<raw body>">
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sqlite3
import time
from typing import Any

from app import config, db, outbox, topups, wallet
from app.notifier import Notifier

log = logging.getLogger("ledgerline.webhooks")


class SignatureError(Exception):
    pass


class InvalidEvent(Exception):
    pass


def _parse_header(header: str) -> dict[str, str]:
    parts: dict[str, str] = {}
    for item in header.split(","):
        if "=" in item:
            key, value = item.split("=", 1)
            parts[key.strip()] = value.strip()
    return parts


def verify_signature(
    raw_body: bytes,
    header: str | None,
    secret: str,
    *,
    now: float | None = None,
) -> None:
    if not header:
        raise SignatureError("missing signature header")
    parts = _parse_header(header)
    timestamp = parts.get("t")
    signature = parts.get("v1")
    if not timestamp or not signature:
        raise SignatureError("malformed signature header")
    try:
        timestamp_value = int(timestamp)
    except ValueError:
        raise SignatureError("malformed signature timestamp") from None
    current = time.time() if now is None else now
    if abs(current - timestamp_value) > config.SIGNATURE_TOLERANCE_SECONDS:
        raise SignatureError("signature timestamp outside tolerance")
    signed = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise SignatureError("signature mismatch")


def _already_seen(conn: sqlite3.Connection, event_id: str) -> bool:
    if (
        conn.execute(
            "SELECT 1 FROM processed_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        is not None
    ):
        return True
    return (
        conn.execute(
            "SELECT 1 FROM pending_events WHERE event_id = ?", (event_id,)
        ).fetchone()
        is not None
    )


def _record_processed(
    conn: sqlite3.Connection, event_id: str, event_type: str
) -> None:
    conn.execute(
        "INSERT INTO processed_events (event_id, event_type, processed_at)"
        " VALUES (?, ?, ?)",
        (event_id, event_type, time.time()),
    )


def _parse_event(event: Any) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(event, dict):
        raise InvalidEvent("event must be a JSON object")
    event_id = event.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise InvalidEvent("missing event id")
    event_type = event.get("type")
    if not isinstance(event_type, str) or not event_type:
        raise InvalidEvent("missing event type")
    data = event.get("data", {})
    if not isinstance(data, dict):
        raise InvalidEvent("event data must be an object")
    return event_id, event_type, data


def _topup_id(data: dict[str, Any]) -> str:
    topup_id = data.get("topup_id")
    if not isinstance(topup_id, str) or not topup_id:
        raise InvalidEvent("missing topup_id")
    return topup_id


def _refund_amount(data: dict[str, Any]) -> int:
    amount = data.get("amount_cents")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        raise InvalidEvent("amount_cents must be a positive integer")
    return amount


def _enqueue(
    conn: sqlite3.Connection, event_type: str, payload: dict[str, Any]
) -> None:
    outbox.enqueue(conn, event_type, payload)


def _drain_pending_events(conn: sqlite3.Connection, topup_id: str) -> None:
    """Apply events that were waiting for this top-up to become paid."""
    rows = conn.execute(
        "SELECT event_id, event_type, payload FROM pending_events"
        " WHERE topup_id = ? ORDER BY received_at, rowid",
        (topup_id,),
    ).fetchall()
    for row in rows:
        try:
            _, stored_type, stored_data = _parse_event(json.loads(row["payload"]))
            outcome = _apply_event(conn, stored_type, stored_data)
        except (InvalidEvent, ValueError, topups.InvalidTransition) as exc:
            log.warning("pending event %s cannot be applied: %s", row["event_id"], exc)
            continue
        if outcome == "deferred":
            continue
        conn.execute(
            "DELETE FROM pending_events WHERE event_id = ?", (row["event_id"],)
        )
        _record_processed(conn, row["event_id"], row["event_type"])


def _apply_event(
    conn: sqlite3.Connection, event_type: str, data: dict[str, Any]
) -> str:
    """Apply one event inside the caller's transaction."""
    if event_type == "payment.succeeded":
        topup_id = _topup_id(data)
        topup = topups.get_topup(conn, topup_id)
        status = topup["status"]
        if status == "pending":
            paid, changed = topups.transition_changed(conn, topup_id, "paid")
            if changed:
                wallet.credit(conn, paid["customer_id"], int(paid["amount_cents"]))
                _enqueue(
                    conn,
                    "topup.paid",
                    {
                        "topup_id": paid["id"],
                        "customer_id": paid["customer_id"],
                        "amount_cents": int(paid["amount_cents"]),
                    },
                )
                _drain_pending_events(conn, paid["id"])
        elif status in {"paid", "partially_refunded", "refunded"}:
            # Same payment reported under a new event id: already credited.
            pass
        else:
            raise topups.InvalidTransition(f"{status} -> paid")
        return "applied"

    if event_type == "payment.failed":
        topup_id = _topup_id(data)
        topup = topups.get_topup(conn, topup_id)
        status = topup["status"]
        if status == "pending":
            failed, changed = topups.transition_changed(conn, topup_id, "failed")
            if changed:
                _enqueue(
                    conn,
                    "topup.failed",
                    {"topup_id": failed["id"], "customer_id": failed["customer_id"]},
                )
        elif status == "failed":
            pass
        else:
            raise topups.InvalidTransition(f"{status} -> failed")
        return "applied"

    if event_type == "refund.succeeded":
        topup_id = _topup_id(data)
        amount = _refund_amount(data)
        topup = topups.get_topup(conn, topup_id)
        if topup["status"] == "pending":
            # Out-of-order: keep the verified event until payment succeeds.
            return "deferred"
        refunded = topups.apply_refund(conn, topup_id, amount)
        wallet.debit(conn, refunded["customer_id"], amount)
        _enqueue(
            conn,
            "topup.refunded",
            {
                "topup_id": refunded["id"],
                "customer_id": refunded["customer_id"],
                "amount_cents": amount,
            },
        )
        return "applied"

    log.info("ignoring unhandled event type %s", event_type)
    return "applied"


def handle_event(
    conn: sqlite3.Connection, event: dict[str, Any], notifier: Notifier | None = None
) -> str:
    """Record and apply one verified PayRail event atomically.

    `notifier` is accepted for backwards compatibility and intentionally
    unused: notification rows are inserted in the same transaction as the
    state change and delivered later by the outbox worker.
    """
    event_id, event_type, data = _parse_event(event)
    with db.transaction(conn):
        if _already_seen(conn, event_id):
            return "duplicate"
        outcome = _apply_event(conn, event_type, data)
        if outcome == "deferred":
            conn.execute(
                "INSERT INTO pending_events"
                " (event_id, event_type, topup_id, payload, received_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    event_id,
                    event_type,
                    _topup_id(data),
                    json.dumps(event, separators=(",", ":"), sort_keys=True),
                    time.time(),
                ),
            )
            return "deferred"
        _record_processed(conn, event_id, event_type)
        return "processed"
