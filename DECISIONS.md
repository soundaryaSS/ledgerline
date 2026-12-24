# DECISIONS.md

## 1. How I approached the codebase (first 10–15 min)

- **What I read first and why:** `README.md` and `CHALLENGE.md` for the public
  contract and review criteria, then `PAYRAIL_WEBHOOKS.md` and `TICKET-142.md`
  together because the ticket matches the provider docs' delivery rules. Then
  `app/main.py` → `app/webhooks.py` → `app/topups.py` / `app/wallet.py` /
  `app/db.py` to trace one webhook end to end. `app/notifier.py` and
  `app/config.py` afterwards.
- **Map of the request flow for a webhook (before changes):**
  `POST /webhooks/payrail` (`app/main.py`) verifies the signature and parses
  JSON → `webhooks.handle_event` checks `processed_events`, calls
  `topups.transition`, `wallet.credit`/`debit`, then `notifier.send`, then
  inserts into `processed_events` and commits. `topups` and `wallet` each
  committed on their own.
- **Risks noticed before touching code:**
  - The notifier is called inside the webhook *after* wallet/topup commits but
    *before* the event is marked processed — an outage makes PayRail retry and
    re-credit.
  - `processed_events` has no primary key/unique index and the check-then-insert
    is not protected by a write lock; concurrent deliveries race.
  - Wallet balances are `REAL` dollars with float math, violating integer cents.
  - Signature timestamp tolerance is configured but never checked, and the MAC
    comparison is not constant-time.
  - `refund.succeeded` arriving before `payment.succeeded` (out-of-order) fails;
    refunds are not validated against the top-up amount.

## 2. TICKET-142: root cause

- **Root cause (one or two sentences):** `handle_event` called the notifier
  after `topups.transition()` and `wallet.credit()` had already committed but
  before `_mark_processed()`; when the notifier raised, the webhook returned
  500 without recording the event. On PayRail's retry, the already-`paid`
  status was treated as a no-op by `transition()` while `wallet.credit()` was
  executed again. The same double credit also happened when PayRail delivered
  the same event concurrently, because `processed_events` had no unique key and
  the check/insert was outside a write transaction.
- **How I reproduced it (test name / file):**
  `tests/test_webhooks.py::test_notifier_outage_does_not_fail_or_double_credit_webhook`
  (failing notifier + repeated delivery) and
  `tests/test_webhooks.py::test_concurrent_duplicate_deliveries_credit_once`
  (two concurrent deliveries of the same event id). Before the fix, the first
  path returned 500 and credited twice on retry; the second raced past
  `_already_processed`. Also
  `test_new_event_id_for_same_payment_does_not_credit_twice` covers the
  distinct-event-id variant.
- **Why the fix can't regress:**
  - One `BEGIN IMMEDIATE` transaction wraps event dedupe, state change, wallet
    mutation, processed marker and outbox insert (`app/db.py:transaction`).
  - `processed_events.event_id` is a primary key; duplicates are rejected
    inside the write lock.
  - Wallet credit happens only when the conditional transition
    `WHERE id=? AND status=?` actually changes `pending → paid`.
  - The notifier is no longer called in the request path; notifications are
    outbox rows in the same transaction.
  - Regression tests cover sequential duplicates, concurrent duplicates,
    different-event-id duplicates, notifier outages and out-of-order refunds.
- **Alternatives considered and rejected:**
  - *Only move `conn.commit()` / reorder `_mark_processed` before the
    notifier:* still fails on concurrent duplicate deliveries and if the
    notifier is slow/down (webhook must stay 2xx).
  - *Add a Redis/distributed lock:* forbidden extra infrastructure and
    unnecessary; SQLite `BEGIN IMMEDIATE` + unique PK is enough here.
  - *Full event-sourced ledger with derived balances:* strongest audit model
    but too much surface for the time box; the conditional-transition + unique
    event key solves the observed and documented vectors with a small diff.
  - *Use a per-event idempotency cache in memory only:* lost on restart, not
    shared between workers.

## 3. Other problems I found

| # | Problem | Where | Fixed? | Test |
| --- | --- | --- | --- | --- |
| 1 | Notifier called inline before processed marker; commits split across helpers | `app/webhooks.py`, `app/wallet.py`, `app/topups.py` | yes | `test_notifier_outage_does_not_fail_or_double_credit_webhook` |
| 2 | `processed_events` had no primary key/unique index; check-then-insert race | `app/db.py`, `app/webhooks.py` | yes | `test_concurrent_duplicate_deliveries_credit_once`, `test_duplicate_event_id_is_200_and_applies_once` |
| 3 | Wallet stored as `REAL` dollars with `amount_cents / 100` float math | `app/db.py`, `app/wallet.py` | yes | `test_wallet_balance_is_exact_integer_cents` |
| 4 | A new event id for an already-paid top-up could credit again | `app/topups.py`, `app/webhooks.py` | yes | `test_new_event_id_for_same_payment_does_not_credit_twice` |
| 5 | Signature timestamp tolerance was configured but never enforced | `app/webhooks.py` | yes | `test_signature_rejects_missing_bad_tampered_and_stale` |
| 6 | Signature comparison used `!=` instead of constant-time compare | `app/webhooks.py` | yes | `test_signature_verification_uses_compare_digest` (verifies `hmac.compare_digest` is called; not a timing test) |
| 7 | Out-of-order refund arriving before payment was rejected/lost | `app/webhooks.py`, `app/db.py`, `app/topups.py` | yes | `test_refund_arriving_before_payment_is_deferred_then_applied` |
| 8 | Refunds not validated for positive amount, over-refund or negative balance | `app/topups.py`, `app/webhooks.py` | yes | `test_over_refund_and_invalid_refund_amount_rejected` |
| 9 | Malformed event fields raised `KeyError`/`ValueError` → 500 | `app/webhooks.py`, `app/main.py` | yes | `test_unknown_topup_and_malformed_events_return_4xx` |
| 10 | Notifications lost if process dies after credit but before send; webhook blocked on notifier latency | `app/outbox.py`, `app/main.py` | yes | `tests/test_outbox.py` |
| 11 | No automated regression suite for invariants / concurrent behavior; old unit test mocked internals | `tests/` | yes | 34 tests across contract/webhooks/outbox/smoke |
| 12 | CI was a placeholder `echo`; `make lint` hid failures with `\|\| true` | `.github/workflows/ci.yml`, `Makefile` | yes | CI runs `make test` + `make lint`; lint now exits non-zero |
| 13 | Legacy database migration from old `balance REAL` / keyless `processed_events` schema | `app/db.py` | no | Fresh test DBs only; see §7 |
| 14 | `pending_events` for a refund can remain recorded if the payment later fails | `app/webhooks.py` | partly | Not meaningful financially (no balance effect); documented as edge case |

## 4. Notification retries and dead letters: design

- **Where delivery happens and why:** Webhook handlers only call
  `outbox.enqueue()` inside the same SQLite transaction as the top-up/wallet
  change (`app/outbox.py`). `POST /admin/outbox/run` calls `outbox.run()`,
  which claims due rows, calls `Notifier.send` outside the DB lock, and records
  success/failure. This keeps the webhook fast and makes the notification
  durable with the state change.
- **How the webhook stays fast and correct when the notifier is down:** The
  webhook never calls the notifier. It commits the state change + outbox row
  and returns `{"status": "processed"}` (200). Notifier exceptions only happen
  later inside the worker and are caught; the worker returns 200 with failed
  count.
- **Backoff schedule and where it's configured:** In `app/config.py`:
  `MAX_NOTIFY_ATTEMPTS = 6`, `BACKOFF_BASE_SECONDS = 10`,
  `BACKOFF_CAP_SECONDS = 120`. After failure number `n`, delay is
  `min(10 * 2 ** (n - 1), 120)` seconds from the `now` supplied to the worker:
  10, 20, 40, 80, 120; failure 6 moves the row to `dead`. No jitter (would add
  jitter in production to avoid synchronized retries; noted below).
- **What happens with two workers running at once:** A worker selects a pending
  due row and updates it `pending → in_flight` with `claimed_at` inside
  `BEGIN IMMEDIATE` before releasing the DB lock and calling the notifier. A
  second worker therefore sees no pending row and returns without sending.
  Completion updates are conditional on `status = 'in_flight'`. Crashed
  in-flight claims older than 60s are reclaimed to `pending` on the next run.
- **Trade-offs / what I'd change with more time:** Delivery is at-least-once
  across a process crash: if the notifier accepts a request and the process
  dies before marking `delivered`, the lease expires and the notification is
  sent again. Exactly-once needs a recipient-side idempotency key (e.g. include
  the outbox row id in payload or headers). I'd also add jitter, cleanup/
  retention for delivered rows, metrics on dead letters, and a real scheduler
  instead of only the admin endpoint.

## 5. Guardrails

- **What CI runs, and why each step is there:** `.github/workflows/ci.yml`
  runs on push/PR on Python 3.11 and 3.12: `make setup PY=python`,
  `make test` (`pytest -q`: catches regressions in contract, idempotency,
  signature, refunds, out-of-order events and outbox semantics), and
  `make lint` (`ruff check .` with explicit rules in `pyproject.toml`; no
  `|| true`, so style/lint failures fail the build). `Makefile` targets match
  CI. I ran the equivalent commands locally on Windows because GNU `make`
  isn't installed here.
- **The tests I'd point a new teammate (or another agent) to first:**
  `tests/test_webhooks.py` (ticket root cause, concurrency, signature,
  out-of-order, refunds) and `tests/test_outbox.py` (backoff schedule, dead
  letter/replay lifecycle, concurrent worker claim). `tests/test_contract.py`
  pins the public endpoints and exact integer-cent wallet behavior.
  `AGENTS.md` lists the invariants and commands.
- **A change that would break something but my tests would not catch (honest):**
  - Replacing the HTTP notifier implementation/transport timeout/DNS behavior
    in `app/notifier.py` (tests use fake notifiers).
  - Changing human-readable error message text on 400/401/409 responses (tests
    assert status codes, not error message strings).
  - A crash after the external notifier accepts but before marking delivered
    (at-least-once edge; no crash-injection test).
  - Migration of an existing production SQLite file with the old schema.
  - HMAC timing side-channels (we assert constant-time code is used, but do not
    measure timing).
  - Very large numeric overflow amounts (no upper bound tests).

## 6. How I used AI agents

- **Tool(s) and model(s):** OpenCode coding agent (DeepSeek V4.1 Flash model)
  for implementation, and Antigravity for repo review and requirement checks.
- **Rules / invariants I gave the agent (link to `CLAUDE.md` / `AGENTS.md`):**
  Agreed on the invariant-first approach before coding and recorded the
  contract/outbox rules in [`AGENTS.md`](AGENTS.md) (webhook atomicity,
  unique event ids, integer cents, no notifier calls in requests, exact
  backoff constants, dead-letter/replay semantics, CI/tests must fail loudly).
  The agent also worked from `CHALLENGE.md`, `README.md` and
  `PAYRAIL_WEBHOOKS.md` in the repo.
- **One place the agent was wrong and how I caught it:** After rewriting
  `handle_event` to use real transactions, the old mock-based
  `tests/test_smoke.py::test_handle_event_credits_wallet` failed with
  `TypeError: exceptions must derive from BaseException` because it patched
  `app.webhooks.topups` with a `MagicMock`. Pytest surfaced it; instead of
  bending production code to satisfy mocked internals, we replaced that test
  with real SQLite/HTTP integration tests. Ruff also caught a broad
  `except Exception` (BLE001) in the worker, which was kept intentionally with
  an explicit `# noqa: BLE001` and justification because any notifier failure
  must be retried.
- **Anything I wrote or rewrote by hand, and why:** The approach choice
  (invariant-first + claim-based outbox + focused guardrails) was my decision
  after reviewing the agent's options. All implementation/test/doc changes in
  this session were drafted by the agent; I reviewed the plan and commits
  before pushing, and checked the final diff and tests before opening the PR.

## 7. If I had another day

- Add a forward SQLite migration for existing `wallets` (dollars → cents) and
  keyless `processed_events` tables, with a reconciliation query for duplicate
  events/credits.
- Give notifications a stable idempotency key passed to the mobile service so
  crash recovery is effectively-once from the customer's view.
- Add jitter + operational tooling: metrics for outbox lag/dead letters, alert
  on dead-letter growth, retention/archival for delivered rows, and a proper
  scheduled worker process (while keeping the admin run endpoint for tests).
- Broaden test coverage: property/sequence tests for arbitrary event orders,
  huge amounts, legacy-schema migration, and a real local HTTP stub test for
  `HttpNotifier`.
- Add auth/authorization for `/admin/*` in a real deployment (intentionally
  omitted here per the exercise spec).