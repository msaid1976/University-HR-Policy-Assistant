"""Fire the test alert (Stage 8 checkpoint: "a test alert fires").

Run: ``python -m hr_assistant.scripts.fire_test_alert``

Sends one ``alert test`` event to Logfire. The test alert **T** (``docs/observability/alerts.md``)
counts recent events at each check and fires when it finds one. Create alert T in
Logfire first. Needs ``LOGFIRE_TOKEN``. The event carries no data beyond a marker and a time.
"""

from __future__ import annotations

import sys
import time

from hr_assistant.core.settings import get_settings
from hr_assistant.observability import metrics
from hr_assistant.observability.logfire_setup import ObservabilityManager


def main() -> int:
    settings = get_settings()
    if not settings.secret("logfire_token"):
        print("LOGFIRE_TOKEN is not set: nothing can be sent to Logfire.", file=sys.stderr)
        return 1
    ObservabilityManager(settings).configure()
    sent_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    metrics.event("alert test", level="warn", test=True, sent_at=sent_at)
    import logfire

    logfire.force_flush(timeout_millis=15_000)
    print(f"alert test event sent at {sent_at} (UTC). Alert T should fire at its next check.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
