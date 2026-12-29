from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.helpers import (
    RecordingNotifier,
    balance,
    event,
    make_client,
    make_topup,
    post_event,
    sign_body,
)


def test_signature_verification_uses_compare_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=1000)
    calls: list[tuple[str, str]] = []

    def fake_compare_digest(left: str, right: str) -> bool:
        calls.append((left, right))
        return False

    monkeypatch.setattr("app.webhooks.hmac.compare_digest", fake_compare_digest)
    resp = post_event(
        client, event("evt_constant_time", "payment.succeeded", topup["id"])
    )
    assert resp.status_code == 401
    assert len(calls) == 1
    assert len(calls[0][0]) == 64
    assert len(calls[0][1]) == 64
    assert balance(client) == 0


def test_signature_rejects_missing_bad_tampered_and_stale(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    good = event("evt_sig", "payment.succeeded", topup["id"])

    assert post_event(client, good, omit_signature=True).status_code == 401
    assert post_event(client, good, signature="t=1,v1=deadbeef").status_code == 401
    assert post_event(client, good, signature="garbage").status_code == 401
    assert post_event(client, good, signature="t=abc,v1=deadbeef").status_code == 401

    old = int(time.time()) - 1000
    future = int(time.time()) + 1000
    assert post_event(client, good, timestamp=old).status_code == 401
    assert post_event(client, good, timestamp=future).status_code == 401

    original_body = b'{"id":"evt_tamper","type":"payment.succeeded","data":{"topup_id":"' + topup["id"].encode() + b'"}}'
    tampered_body = b'{"id":"evt_tamper","type":"payment.succeeded","data":{"topup_id":"' + topup["id"].encode() + b'"}} '
    signature = sign_body(original_body)
    resp = post_event(
        client,
        None,
        raw_body=tampered_body,
        signature=signature,
    )
    assert resp.status_code == 401

    # No rejected request changed state.
    assert balance(client) == 0
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "pending"


def test_valid_signature_marks_paid_and_queues_without_calling_notifier(
    tmp_path: Path,
) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    resp = post_event(client, event("evt_paid", "payment.succeeded", topup["id"]))
    assert resp.status_code == 200
    assert resp.json() == {"status": "processed"}
    assert notifier.calls == 0
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "paid"
    assert balance(client) == 2000


def test_duplicate_event_id_is_200_and_applies_once(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    evt = event("evt_dup", "payment.succeeded", topup["id"])

    first = post_event(client, evt)
    second = post_event(client, evt)
    assert first.status_code == 200
    assert first.json()["status"] == "processed"
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert balance(client) == 2000

    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert notifier.calls == 1
    assert notifier.sent[0][0] == "topup.paid"


def test_new_event_id_for_same_payment_does_not_credit_twice(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    for event_id in ("evt_a", "evt_b", "evt_c"):
        resp = post_event(client, event(event_id, "payment.succeeded", topup["id"]))
        assert resp.status_code == 200
    assert balance(client) == 2000
    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert notifier.calls == 1


def test_concurrent_duplicate_deliveries_credit_once(tmp_path: Path) -> None:
    note = RecordingNotifier()
    app = create_app(db_path=str(tmp_path / "concurrent.db"), notifier=note)
    setup_client = TestClient(app)
    topup = make_topup(setup_client, amount_cents=3000)
    evt = event("evt_concurrent", "payment.succeeded", topup["id"])
    barrier = threading.Barrier(2)

    def deliver(_: int) -> int:
        client = TestClient(app)
        barrier.wait()
        return post_event(client, evt).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(deliver, range(2)))

    assert statuses == [200, 200]
    assert balance(TestClient(app)) == 3000
    assert setup_client.post("/admin/outbox/run?now=0").status_code == 200
    assert note.calls == 1


def test_notifier_outage_does_not_fail_or_double_credit_webhook(tmp_path: Path) -> None:
    note = RecordingNotifier()
    note.fail_with = RuntimeError("push service down")
    client, _ = make_client(tmp_path, notifier=note)
    topup = make_topup(client, amount_cents=5000)
    evt = event("evt_outage", "payment.succeeded", topup["id"])

    first = post_event(client, evt)
    assert first.status_code == 200
    assert note.calls == 0
    assert balance(client) == 5000

    # PayRail retries while the notifier is still down.
    for _ in range(3):
        assert post_event(client, evt).status_code == 200
    assert balance(client) == 5000
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "paid"

    note.fail_with = None
    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert notifier_delivery_count(note) == 1
    assert note.sent[0][0] == "topup.paid"


def notifier_delivery_count(note: RecordingNotifier) -> int:
    return len(note.sent)


def test_payment_failed_flow(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    resp = post_event(client, event("evt_fail", "payment.failed", topup["id"]))
    assert resp.status_code == 200
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "failed"
    assert balance(client) == 0

    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert notifier.sent == [
        ("topup.failed", {"topup_id": topup["id"], "customer_id": "cus_1"})
    ]


def test_partial_and_full_refunds_track_exact_cents(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    assert post_event(client, event("evt_pay", "payment.succeeded", topup["id"])).status_code == 200

    r1 = event("evt_r1", "refund.succeeded", topup["id"], 500)
    assert post_event(client, r1).status_code == 200
    body = client.get(f"/topups/{topup['id']}").json()
    assert body["status"] == "partially_refunded"
    assert body["refunded_cents"] == 500
    assert balance(client) == 1500

    # Duplicate refund event: no second debit.
    assert post_event(client, r1).status_code == 200
    assert balance(client) == 1500

    r2 = event("evt_r2", "refund.succeeded", topup["id"], 700)
    assert post_event(client, r2).status_code == 200
    body = client.get(f"/topups/{topup['id']}").json()
    assert body["status"] == "partially_refunded"
    assert body["refunded_cents"] == 1200
    assert balance(client) == 800

    r3 = event("evt_r3", "refund.succeeded", topup["id"], 800)
    assert post_event(client, r3).status_code == 200
    body = client.get(f"/topups/{topup['id']}").json()
    assert body["status"] == "refunded"
    assert body["refunded_cents"] == 2000
    assert balance(client) == 0

    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert [e for e, _ in notifier.sent] == [
        "topup.paid",
        "topup.refunded",
        "topup.refunded",
        "topup.refunded",
    ]


def test_over_refund_and_invalid_refund_amount_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=1000)
    assert post_event(client, event("evt_pay", "payment.succeeded", topup["id"])).status_code == 200
    assert (
        post_event(client, event("evt_r1", "refund.succeeded", topup["id"], 600)).status_code
        == 200
    )
    over = post_event(client, event("evt_over", "refund.succeeded", topup["id"], 500))
    assert over.status_code == 409
    body = client.get(f"/topups/{topup['id']}").json()
    assert body["status"] == "partially_refunded"
    assert body["refunded_cents"] == 600
    assert balance(client) == 400

    for bad_amount in (0, -5):
        bad = post_event(
            client,
            {"id": f"evt_bad_{bad_amount}", "type": "refund.succeeded",
             "data": {"topup_id": topup["id"], "amount_cents": bad_amount}},
        )
        assert bad.status_code == 400


def test_refund_arriving_before_payment_is_deferred_then_applied(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    refund = event("evt_early_refund", "refund.succeeded", topup["id"], 500)

    first = post_event(client, refund)
    assert first.status_code == 200
    assert first.json()["status"] == "deferred"
    assert balance(client) == 0
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "pending"

    # Duplicate of the deferred event does not queue it twice.
    second = post_event(client, refund)
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"

    paid = post_event(client, event("evt_late_pay", "payment.succeeded", topup["id"]))
    assert paid.status_code == 200
    body = client.get(f"/topups/{topup['id']}").json()
    assert body["status"] == "partially_refunded"
    assert body["refunded_cents"] == 500
    assert balance(client) == 1500

    # Retrying the already-applied deferred event is still a duplicate.
    assert post_event(client, refund).json()["status"] == "duplicate"
    assert balance(client) == 1500

    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert [e for e, _ in notifier.sent] == ["topup.paid", "topup.refunded"]
    assert notifier.sent[1][1]["amount_cents"] == 500


def test_failed_then_succeeded_does_not_credit(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    assert post_event(client, event("evt_f", "payment.failed", topup["id"])).status_code == 200
    assert post_event(client, event("evt_s", "payment.succeeded", topup["id"])).status_code == 409
    assert balance(client) == 0


def test_paid_then_failed_is_rejected_and_does_not_affect_balance(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    assert post_event(client, event("evt_s", "payment.succeeded", topup["id"])).status_code == 200
    assert post_event(client, event("evt_f", "payment.failed", topup["id"])).status_code == 409
    assert client.get(f"/topups/{topup['id']}").json()["status"] == "paid"
    assert balance(client) == 2000


def test_refund_on_failed_topup_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    topup = make_topup(client, amount_cents=2000)
    assert post_event(client, event("evt_f", "payment.failed", topup["id"])).status_code == 200
    assert (
        post_event(client, event("evt_r", "refund.succeeded", topup["id"], 500)).status_code
        == 409
    )
    assert balance(client) == 0


def test_unknown_topup_and_malformed_events_return_4xx(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    assert (
        post_event(client, event("evt_missing", "payment.succeeded", "tp_missing")).status_code
        == 404
    )

    bad_json = post_event(client, None, raw_body=b"{not json")
    assert bad_json.status_code == 400

    missing_id = {"type": "payment.succeeded", "data": {"topup_id": "tp_x"}}
    assert post_event(client, missing_id).status_code == 400

    missing_topup = {"id": "evt_nt", "type": "payment.succeeded", "data": {}}
    assert post_event(client, missing_topup).status_code == 400

    bad_data = {"id": "evt_bd", "type": "payment.succeeded", "data": []}
    assert post_event(client, bad_data).status_code == 400

    missing_amount = {"id": "evt_na", "type": "refund.succeeded", "data": {"topup_id": "tp_x"}}
    assert post_event(client, missing_amount).status_code == 400


def test_unknown_event_type_is_acknowledged_and_ignored(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    resp = post_event(
        client,
        {"id": "evt_unknown", "type": "something.new", "data": {}},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"
    assert client.post("/admin/outbox/run?now=0").status_code == 200
    assert notifier.calls == 0
