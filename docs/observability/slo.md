# Service-level objectives

> **Status: proposed, for the user to confirm.** The Plan sets no numbers. The values below come
> from development measurements: p95 9.8–12.0 s for a full answer and under 1 s
> for a cache hit. Change them here and in the alert thresholds (`alerts.md`) together.

All SLOs are measured from the `chat turn cost` event, one per chat turn 
over a rolling **30 days** unless stated otherwise. Count live turns only: `kind` is `chat`, `stream` or
`escalation`, and the `eval` environment is excluded. A turn the client abandoned (`outcome = abandoned`)
is not a failure. Refusals, HR holds and "insufficient" answers are
correct behaviour, not failures.

| SLO | Objective | Measured as | Alert (see `alerts.md`) |
|---|---|---|---|
| **Availability** | ≥ 99.5% of chat turns complete | turns whose `outcome` is not `error` or `timeout` / all turns | A6 error rate |
| **Latency** | p95 ≤ **15 s** for answered turns; p95 ≤ **2 s** for cache hits | `latency_s` where `outcome = answered` (by `cache`) | A5 latency |
| **Error rate** | ≤ 1% of turns per day end in `error` or `timeout` | those outcomes / all turns | A6 error rate |
| **Guard availability** | ≤ 2% of turns refused because a guard was unreachable | `outcome = guard_unavailable` / all turns | A2 guard unavailable |
| **Groundedness (online)** | ≥ 90% of sampled answers grounded, over 7 days | `online eval` events: `grounded = true` share | A3 groundedness drop |
| **Offline eval** | every threshold met before a release | `python -m hr_assistant.evaluation` exit code 0 | the CI gate |

## Error budget

At 99.5%, about 3.6 hours a month of failed turns is acceptable. While the budget is spent:
- no prompt, model or retrieval change ships unless it is a fix;
- every change needs a passing offline eval.

## Known risk to these SLOs

**Guard availability.** On the free Groq tier, the guard model's tokens-per-minute limit can be
reached by a single turn. Under real traffic the guard-availability SLO cannot be met
without a paid tier or another guard target. A2 fires first.
