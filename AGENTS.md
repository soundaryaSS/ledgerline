# Ledgerline agent notes

Read this before changing code. The invariants below are what the service and
its hidden contract tests rely on. If you change behavior, update the tests
and `DECISIONS.md` in the same change.

## Commands

```bash
make setup   # create .venv and install deps (Python 3.11+)
make test    # pytest
make lint    # ruff check . (must fail loudly, never use `|| true`)
make run     # uvicorn app.main:create_app --factory --reload
```

On Windows this repo was developed with `.venv\Scripts\python.exe -m pytest`
and `.venv\Scripts\python.exe -m ruff check .`.

## Public contract (do not break)

- `POST /topups` `{customer_id, amount_cents, currency="USD"}` -> `201` top-up.
- `GET /topups/{id}` -> top-up incl. `status`, `amount_cents`, `refunded_cents`;
  `404` if unknown.
- `GET /wallets/{customer_id}` -> `{customer_id, balance_cents}` (integer cents).
- `POST /webhooks/payrail` -> PayRail events; `401` on bad/stale signature.
- `create_app(db_path=..., notifier=...)` keyword arguments must keep working.
- `Notifier.send(event: str, payload: dict)` raises on failure.
- Notification event names: `topup.paid`, `topup.failed`, `topup.refunded`.
- Env vars: `LEDGERLINE_DB`, `PAYRAIL_WEBHOOK_SECRET`, `LEDGERLINE_NOTIFY_URL`.
- Top-up statuses: `pending -> paid | failed`;
  `paid -> partially_refunded | refunded`.
- Notification payload keys:
  - `topup.paid`: `topup_id`, `customer_id`, `amount_cents`
  - `topup.failed`: `topup_id`, `customer_id`
  - `topup.refunded`: `topup_id`, `customer_id`, `amount_cents` (refund amount)

## Webhook invariants

- Verify the signature over the **raw request bytes** with HMAC-SHA256
  (`v1 = hex(HMAC(secret, "<t>.<raw body>"))`), using `hmac.compare_digest`.
- Reject if `abs(now - t) > SIGNATURE_TOLERANCE_SECONDS` (300). Missing,
  malformed, tampered and stale signatures must all return `401`.
- One verified webhook is applied in **one `BEGIN IMMEDIATE` transaction**
  (`app/db.py:transaction`). It must include: state change, wallet change,
  processed/pending event record, and outbox insert. Helper functions must
  never call `conn.commit()`.
- `processed_events.event_id` is a primary key; `pending_events.event_id` is a
  primary key. Duplicate delivery of the same `event_id` is always a no-op
  returning `"duplicate"` (HTTP 200), including concurrent duplicate workers.
- A top-up is credited **at most once**. Credit only when the conditional
  transition `pending -> paid` actually happened. A repeated
  `payment.succeeded` (even with a new event id) never credits or notifies
  again.
- Refunds are cumulative, validated (`amount_cents > 0`, total never exceeds
  `amount_cents`), and debit the wallet in the same transaction as the update.
- Out-of-order refunds: a `refund.succeeded` arriving while the top-up is
  `pending` is stored in `pending_events` and applied when
  `payment.succeeded` arrives. Do not drop or apply it early.
- Invalid transitions must roll back the whole event (no partial credit,
  notification or processed marker) and return `409`.
- Wallet balances are stored as `INTEGER` **cents** (`wallet.balance_cents`).
  Never store dollars or use float arithmetic for money.

## Notification outbox invariants

- `POST /webhooks/payrail` must **never** call `Notifier.send`. Delivery
  failures cannot fail or block webhook processing.
- `outbox.enqueue` inserts a `notifications` row in the webhook transaction.
  New rows are due immediately (`next_attempt_at = 0`).
- `POST /admin/outbox/run?now=<unix seconds>` processes every pending row due
  at `now` (default current time), returns `200`, and catches notifier errors.
- Exact retry constants live in `app/config.py` and must keep these names and
  values: `MAX_NOTIFY_ATTEMPTS = 6`, `BACKOFF_BASE_SECONDS = 10`,
  `BACKOFF_CAP_SECONDS = 120`.
- After failure number `n` (1-based), `next_attempt_at = now + min(10 * 2 ** (n - 1), 120)`.
  No jitter. Failure number 6 marks the row `dead`.
- Workers claim rows by moving `pending -> in_flight` inside a transaction
  before calling the notifier; two workers must not send the same row twice.
- Delivered rows (`status='delivered'`) are never selected again.
- Dead letters are never auto-retried. `GET /admin/dead-letters` returns a list
  whose items contain at least `id`, `event_type`, `payload` (object),
  `attempts`, `last_error`.
- `POST /admin/dead-letters/{id}/replay` returns `404` for unknown/non-dead
  ids; otherwise resets `attempts=0`, makes the row due immediately
  (`next_attempt_at = 0`), and returns it to `pending`.
- Admin endpoints intentionally have no auth for this exercise.

## Tests and guardrails

- Any bug fix needs a regression test that fails before the fix. Key tests:
  `tests/test_webhooks.py` (TICKET-142, concurrency, signature, out-of-order,
  refunds) and `tests/test_outbox.py` (backoff schedule, dead letters, replay,
  worker claim concurrency).
- Do not weaken assertions or remove concurrency/idempotency tests to make CI
  green. Do not re-add `|| true` to lint.
- Keep test files fast and deterministic: use `tmp_path` DBs and the `now`
  query parameter instead of sleeping.
- No Redis, Postgres, Celery or Docker. SQLite and Python stdlib only unless
  justified in `DECISIONS.md`.
