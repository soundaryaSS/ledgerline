from __future__ import annotations

from pathlib import Path

from tests.helpers import (
    balance,
    event,
    make_client,
    make_topup,
    post_event,
)


def test_healthz(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert client.get("/healthz").json() == {"ok": True}


def test_create_topup(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, customer_id="cus_1", amount_cents=1000)
    assert topup["status"] == "pending"


def test_payment_succeeded_with_real_signature(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, customer_id="cus_1", amount_cents=1000)
    resp = post_event(
        client, event("evt_1", "payment.succeeded", topup["id"])
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"
    assert balance(client) == 1000
