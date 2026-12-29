from __future__ import annotations

import threading
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from tests.helpers import (
    event,
    make_client,
    make_topup,
    post_event,
)


def _queue_paid(
    client: TestClient, *, customer_id: str = "cus_1", amount_cents: int = 2000
) -> dict:
    topup = make_topup(client, customer_id=customer_id, amount_cents=amount_cents)
    resp = post_event(
        client,
        event(f"evt_{topup['id']}", "payment.succeeded", topup["id"]),
    )
    assert resp.status_code == 200, resp.text
    return topup


def test_worker_default_now_delivers_once(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = _queue_paid(client)
    resp = client.post("/admin/outbox/run")
    assert resp.status_code == 200
    assert resp.json() == {"delivered": 1, "failed": 0}
    assert notifier.sent == [
        (
            "topup.paid",
            {
                "topup_id": topup["id"],
                "customer_id": "cus_1",
                "amount_cents": 2000,
            },
        )
    ]

    # Delivered rows are never selected again.
    again = client.post("/admin/outbox/run?now=99999999999")
    assert again.status_code == 200
    assert again.json() == {"delivered": 0, "failed": 0}
    assert notifier.calls == 1


def test_backoff_schedule_dead_letter_and_replay(tmp_path: Path) -> None:
    client, notifier = make_client(tmp_path)
    topup = _queue_paid(client)
    notifier.fail_with = RuntimeError("push down")

    schedule = [1000, 1010, 1030, 1070, 1150, 1270]
    gaps = [1009, 1029, 1069, 1149, 1269]
    for attempt, due in enumerate(schedule, start=1):
        before = notifier.calls
        if attempt > 1:
            # Not due one second before the scheduled retry.
            early = client.post(f"/admin/outbox/run?now={gaps[attempt - 2]}")
            assert early.status_code == 200
            assert notifier.calls == before
        resp = client.post(f"/admin/outbox/run?now={due}")
        assert resp.status_code == 200
        assert notifier.calls == before + 1
        if attempt < 6:
            assert client.get("/admin/dead-letters").json() == []

    dead = client.get("/admin/dead-letters")
    assert dead.status_code == 200
    items = dead.json()
    assert len(items) == 1
    item = items[0]
    assert item["event_type"] == "topup.paid"
    assert item["payload"] == {
        "topup_id": topup["id"],
        "customer_id": "cus_1",
        "amount_cents": 2000,
    }
    assert item["attempts"] == 6
    assert "push down" in (item["last_error"] or "")

    # Dead letters are never retried automatically.
    before = notifier.calls
    assert client.post("/admin/outbox/run?now=99999999999").status_code == 200
    assert notifier.calls == before

    replay = client.post(f"/admin/dead-letters/{item['id']}/replay")
    assert replay.status_code == 200
    assert client.get("/admin/dead-letters").json() == []

    # Replay reset attempts to 0: one new failure leaves it pending, not dead.
    resp = client.post("/admin/outbox/run?now=0")
    assert resp.status_code == 200
    assert resp.json() == {"delivered": 0, "failed": 1}
    assert client.get("/admin/dead-letters").json() == []

    # It is due at now + 10 (first-attempt backoff after the reset).
    notifier.fail_with = None
    assert client.post("/admin/outbox/run?now=9").json() == {"delivered": 0, "failed": 0}
    assert client.post("/admin/outbox/run?now=10").json() == {"delivered": 1, "failed": 0}
    assert notifier.sent == [
        (
            "topup.paid",
            {
                "topup_id": topup["id"],
                "customer_id": "cus_1",
                "amount_cents": 2000,
            },
        )
    ]
    assert client.post("/admin/outbox/run?now=1000").json() == {
        "delivered": 0,
        "failed": 0,
    }


def test_replay_unknown_or_non_dead_is_404(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    _queue_paid(client)
    # Notification is pending, not a dead letter.
    assert client.post("/admin/dead-letters/1/replay").status_code == 404
    assert client.post("/admin/dead-letters/99999/replay").status_code == 404
    assert client.post("/admin/dead-letters/not-an-int/replay").status_code in {404, 422}


def test_failure_of_one_notification_does_not_block_others(tmp_path: Path) -> None:
    class FirstFailsNotifier:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []
            self.lock = threading.Lock()

        def send(self, event_name: str, payload: dict) -> None:
            with self.lock:
                self.calls.append((event_name, payload))
                fail = len(self.calls) == 1
            if fail:
                raise RuntimeError("first notification failed")

    notifier = FirstFailsNotifier()
    app = create_app(db_path=str(tmp_path / "isolation.db"), notifier=notifier)
    client = TestClient(app)
    _queue_paid(client, customer_id="cus_a", amount_cents=1000)
    _queue_paid(client, customer_id="cus_b", amount_cents=2000)

    first = client.post("/admin/outbox/run?now=1000")
    assert first.status_code == 200
    assert first.json() == {"delivered": 1, "failed": 1}
    assert len(notifier.calls) == 2

    # The failed row is retried at 1010; the delivered row is not.
    second = client.post("/admin/outbox/run?now=1010")
    assert second.status_code == 200
    assert second.json() == {"delivered": 1, "failed": 0}
    assert len(notifier.calls) == 3
    assert client.post("/admin/outbox/run?now=9999").json() == {
        "delivered": 0,
        "failed": 0,
    }
    assert len(notifier.calls) == 3


def test_two_workers_do_not_double_send_the_same_notification(tmp_path: Path) -> None:
    class BlockingNotifier:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.calls = 0
            self.lock = threading.Lock()

        def send(self, event_name: str, payload: dict) -> None:
            with self.lock:
                self.calls += 1
            self.started.set()
            if not self.release.wait(timeout=5):
                raise RuntimeError("test did not release notifier")

    notifier = BlockingNotifier()
    app = create_app(db_path=str(tmp_path / "workers.db"), notifier=notifier)
    setup = TestClient(app)
    _queue_paid(setup)

    first_result: dict[str, object] = {}

    def run_first() -> None:
        resp = TestClient(app).post("/admin/outbox/run?now=0")
        first_result["status"] = resp.status_code
        first_result["json"] = resp.json()

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert notifier.started.wait(timeout=5)
        second = TestClient(app).post("/admin/outbox/run?now=0")
        assert second.status_code == 200
        assert second.json() == {"delivered": 0, "failed": 0}
        assert notifier.calls == 1
    finally:
        notifier.release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert first_result["status"] == 200
    assert first_result["json"] == {"delivered": 1, "failed": 0}
    assert notifier.calls == 1

    final = TestClient(app).post("/admin/outbox/run?now=9999")
    assert final.json() == {"delivered": 0, "failed": 0}
    assert notifier.calls == 1
