from __future__ import annotations

import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app import config
from app.main import create_app

SECRET = config.PAYRAIL_WEBHOOK_SECRET


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.calls = 0
        self.fail_with: Exception | None = None

    def send(self, event: str, payload: dict[str, Any]) -> None:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((event, payload))


def make_client(
    tmp_path: Path,
    notifier: RecordingNotifier | None = None,
    name: str = "ledgerline.db",
) -> tuple[TestClient, RecordingNotifier]:
    note = notifier if notifier is not None else RecordingNotifier()
    app = create_app(db_path=str(tmp_path / name), notifier=note)
    return TestClient(app), note


def sign_body(
    body: bytes, timestamp: int | None = None, secret: str = SECRET
) -> str:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    signed = f"{ts}.".encode() + body
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def post_event(
    client: TestClient,
    event: Any,
    *,
    timestamp: int | None = None,
    secret: str = SECRET,
    raw_body: bytes | None = None,
    signature: str | None = None,
    omit_signature: bool = False,
):
    body = raw_body if raw_body is not None else json.dumps(event).encode()
    headers = {"content-type": "application/json"}
    if not omit_signature:
        headers["PayRail-Signature"] = (
            signature if signature is not None else sign_body(body, timestamp, secret)
        )
    return client.post("/webhooks/payrail", content=body, headers=headers)


def event(
    event_id: str,
    event_type: str,
    topup_id: str,
    amount_cents: int | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"topup_id": topup_id}
    if amount_cents is not None:
        data["amount_cents"] = amount_cents
    return {"id": event_id, "type": event_type, "data": data}


def make_topup(
    client: TestClient,
    customer_id: str = "cus_1",
    amount_cents: int = 2000,
) -> dict[str, Any]:
    resp = client.post(
        "/topups", json={"customer_id": customer_id, "amount_cents": amount_cents}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def balance(client: TestClient, customer_id: str = "cus_1") -> int:
    resp = client.get(f"/wallets/{customer_id}")
    assert resp.status_code == 200, resp.text
    return int(resp.json()["balance_cents"])
