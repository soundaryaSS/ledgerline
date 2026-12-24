from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config, db, wallet
from app.main import create_app
from tests.helpers import (
    RecordingNotifier,
    balance,
    event,
    make_client,
    make_topup,
    post_event,
)


def test_healthz(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert client.get("/healthz").json() == {"ok": True}


def test_create_and_get_topup(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, customer_id="cus_1", amount_cents=1234)
    assert topup["status"] == "pending"
    assert topup["amount_cents"] == 1234
    assert topup["refunded_cents"] == 0
    assert topup["currency"] == "USD"

    fetched = client.get(f"/topups/{topup['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["id"] == topup["id"]


def test_unknown_topup_is_404(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert client.get("/topups/tp_missing").status_code == 404


def test_topup_validation(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert client.post("/topups", json={"customer_id": "", "amount_cents": 100}).status_code == 422
    assert client.post("/topups", json={"customer_id": "c", "amount_cents": 0}).status_code == 422
    assert (
        client.post(
            "/topups",
            json={"customer_id": "c", "amount_cents": 100, "currency": "EUR"},
        ).status_code
        == 422
    )


def test_wallet_balance_is_exact_integer_cents(tmp_path: Path) -> None:
    # 1999 / 100 as a float is 19.99; int(19.99 * 100) loses a cent.
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=1999)
    resp = post_event(client, event("evt_cents", "payment.succeeded", topup["id"]))
    assert resp.status_code == 200, resp.text
    assert balance(client) == 1999

    resp = post_event(
        client, event("evt_cents_refund", "refund.succeeded", topup["id"], 1)
    )
    assert resp.status_code == 200, resp.text
    assert balance(client) == 1998


def test_unknown_wallet_is_zero(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert balance(client, "cus_missing") == 0


def test_create_app_keyword_arguments_work(tmp_path: Path) -> None:
    note = RecordingNotifier()
    app = create_app(db_path=str(tmp_path / "kw.db"), notifier=note)
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200


def test_outbox_configuration_constants_are_exact() -> None:
    assert config.MAX_NOTIFY_ATTEMPTS == 6
    assert config.BACKOFF_BASE_SECONDS == 10
    assert config.BACKOFF_CAP_SECONDS == 120
    assert config.SIGNATURE_TOLERANCE_SECONDS == 300


def test_wallet_helpers_participate_in_caller_transaction(tmp_path: Path) -> None:
    path = str(tmp_path / "tx.db")
    db.init_db(path)
    conn = db.connect(path)
    try:
        with db.transaction(conn):
            wallet.credit(conn, "cus_tx", 1000)
        assert wallet.balance_cents(conn, "cus_tx") == 1000

        with pytest.raises(RuntimeError), db.transaction(conn):
            wallet.credit(conn, "cus_tx", 500)
            raise RuntimeError("abort credit")
        assert wallet.balance_cents(conn, "cus_tx") == 1000

        with pytest.raises(RuntimeError), db.transaction(conn):
            wallet.debit(conn, "cus_tx", 200)
            raise RuntimeError("abort debit")
        assert wallet.balance_cents(conn, "cus_tx") == 1000
    finally:
        conn.close()


def test_event_ids_are_unique_in_processed_and_pending_tables(tmp_path: Path) -> None:
    path = str(tmp_path / "schema.db")
    db.init_db(path)
    conn = db.connect(path)
    try:
        conn.execute(
            "INSERT INTO processed_events (event_id, event_type, processed_at)"
            " VALUES (?, ?, ?)",
            ("evt_processed", "payment.succeeded", 1.0),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO processed_events (event_id, event_type, processed_at)"
                " VALUES (?, ?, ?)",
                ("evt_processed", "payment.succeeded", 2.0),
            )

        conn.execute(
            "INSERT INTO pending_events"
            " (event_id, event_type, topup_id, payload, received_at)"
            " VALUES (?, ?, ?, ?, ?)",
            ("evt_pending", "refund.succeeded", "tp_1", "{}", 1.0),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO pending_events"
                " (event_id, event_type, topup_id, payload, received_at)"
                " VALUES (?, ?, ?, ?, ?)",
                ("evt_pending", "refund.succeeded", "tp_1", "{}", 2.0),
            )
    finally:
        conn.close()
