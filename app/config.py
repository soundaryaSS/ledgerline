"""Runtime configuration. Values come from env vars with dev defaults."""

import os

DB_PATH = os.environ.get("LEDGERLINE_DB", "ledgerline.db")

PAYRAIL_WEBHOOK_SECRET = os.environ.get("PAYRAIL_WEBHOOK_SECRET", "whsec_dev_only")

# PayRail docs: reject signed requests whose timestamp is too far from now.
SIGNATURE_TOLERANCE_SECONDS = 300

# Where merchant-facing notifications go. Empty means "log only" (dev).
NOTIFY_URL = os.environ.get("LEDGERLINE_NOTIFY_URL", "")

SUPPORTED_CURRENCIES = {"USD"}

# Outbox delivery policy (see CHALLENGE.md). Backoff after the nth failed
# attempt is min(BACKOFF_BASE_SECONDS * 2 ** (n - 1), BACKOFF_CAP_SECONDS).
MAX_NOTIFY_ATTEMPTS = 6
BACKOFF_BASE_SECONDS = 10
BACKOFF_CAP_SECONDS = 120
