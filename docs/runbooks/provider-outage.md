# Runbook: LLM provider outage or rate limiting

**Starts with:** one of these alerts:
- A7 (gateway failures);
- A2 (guard unavailable);
- A5 (latency);
- A6 (error rate).

It can also start with employees getting "the assistant is temporarily unavailable" or refusals.

## 1. Confirm
- `GET /api/ready`: the `gateway` dependency fails if the main or guard provider is unreachable or rejects its key.
- Logfire, `gateway call failed` events by `route` and `kind`:
  - `rate_limited`: provider quota;
  - `server_error`, `timeout`, `connection`: provider outage;
  - `breaker_open`: the app stopped calling after repeated failures.
- **Which route?**
  - `guard`: every turn is refused (guards fail closed).
  - `assistant`, `grader` or `summarizer`: answers fail.
  - `judge`: answers fall back to "insufficient" or HR review. The groundedness check fails safe.
- Check the provider's status page (Groq, Cloudflare) and the app log (`gateway call failed`, `trying <provider>`).

## 2. Act
- **Rate limited, guard route (free tier):**
  - The guard model's tokens-per-minute limit is reached within one turn.
  - Short term: set `CONTEXT_GUARD_MODEL_CHECK=false`. One guard call fewer per turn; the deterministic context scan still runs.
  - Then restart the app.
  - Lasting fix: a paid Groq tier with higher guard limits, or another guard provider (`LLM_GUARD_PROVIDER`), then rerun the red team.
- **Provider outage, assistant or grader routes:**
  - The `failover` profile already tries the backup. To skip the main provider, set `GATEWAY_PROFILE=backup` and restart (the guard and judge stay on their own providers: change `LLM_GUARD_PROVIDER` and `LLM_JUDGE_PROVIDER` too if those are the failed one).
  - If both legs fail, the circuit breaker gives a friendly 503. Nothing else to do until the provider recovers.
- **Breaker stuck open:** it resets after `GATEWAY_CIRCUIT_RESET_SECONDS`. A restart also resets it, but only restart once the provider is back.
- **Do not** turn guards off, or lower `GATEWAY_*` limits, to restore traffic.

## 3. Rollback
Undo any temporary setting (for example `CONTEXT_GUARD_MODEL_CHECK`) once failures stop. Restart, and watch A2 and A7.

## 4. Tell
- The HR channel: answers may be delayed or refused, and urgent questions go to HR directly.
- Engineering: if a provider or tier change is needed.

## 5. Close
- A2, A5, A6 and A7 are quiet for an hour.
- Run `python -m hr_assistant.evaluation --kinds kb --limit 3`: exit 0.
- Record the cause if it is recurring.
