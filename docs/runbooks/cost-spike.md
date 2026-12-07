# Runbook: cost spike

**Starts with:** alert A4 (cost in the last hour above the threshold), or an unexpected provider invoice.

## 1. Confirm
- `/admin/costs` (and `GET /api/admin/costs?days=7`) shows, per day:
  - requests;
  - the cache hit rate;
  - model calls;
  - tokens;
  - cost;
  - the top users (keyed hashes).
- In Logfire, split by:
  - user: `chat turn cost` by `user_hash`;
  - route and model: the `hr_llm_cost_usd` metric;
  - prompt version: `prompt_version`.
- **Typical causes:**
  - one user or script looping (one hash dominates);
  - a prompt or model change producing long answers or extra calls;
  - the cache disabled or invalidated repeatedly (hit rate drops, with frequent publishes);
  - a fallback to a more expensive provider (the app log says `trying <provider>`);
  - a price change, which looks like no change in tokens.

## 2. Act
- **One user or script:**
  - the daily per-user token quota (`GATEWAY_DAILY_USER_TOKEN_QUOTA`, 200k) stops it within the day;
  - lower it if needed;
  - block the account or admin key.
- **A prompt change:** roll back with `PROMPT_VERSION=<previous>` and restart.
- **Cache:** confirm `ANSWER_CACHE_ENABLED` and `SEMANTIC_CACHE_ENABLED` are on and Redis is healthy. Look for a job publishing documents in a loop.
- **Prices:** check the provider's pricing page and update `LLM_PRICES` (it only affects reporting).
- **Last resort:** lower `CHAT_MAX_CONCURRENCY`.

## 3. Rollback
Restore any lowered limit once the cause is fixed.

## 4. Tell
The budget owner, with the day's cost from `/admin/costs` and the cause.

## 5. Close
- A4 is quiet for a day.
- The cost per request is back to its usual level on the dashboard.
