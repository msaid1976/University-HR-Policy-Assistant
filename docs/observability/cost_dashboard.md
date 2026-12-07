# Cost dashboard

Every chat request's model cost is recorded in two places:

| Where | What | Needs |
|---|---|---|
| **App dashboard**: `/admin/costs` (`GET /api/admin/costs?days=7`) | Per day: requests, cache hits, model calls, tokens, cost; the 10 users with the highest cost (keyed hashes). Kept in Redis for `COST_RETENTION_DAYS` (default 90). | Nothing extra. Needs the `hr_admin` role. |
| **Logfire** | One `chat turn cost` event per request, plus the `hr_llm_cost_usd` and `hr_llm_tokens` metrics per route and model. | `LOGFIRE_TOKEN`. Without it, nothing is exported. |

## How the cost is computed

1. The provider returns its token usage with every response (`prompt_tokens`, `completion_tokens`) and
   the model that actually served the call, which can be a fallback model.
2. The gateway (`gateway/client.py`) prices the call with `gateway/pricing.py`, in USD per 1M tokens, with
   separate input and output rates. The built-in prices are Groq's list prices for `gpt-oss-20b`,
   `gpt-oss-safeguard-20b` and `gpt-oss-120b`. Override them with `LLM_PRICES` (JSON) when prices change.
   A model without a price counts as an *unpriced call*: its cost is 0, and the dashboard shows the count,
   so missing prices are visible.
3. Every call made for a request (graph model calls **and** guard calls) is added to that request's total.
   `ChatService` records the total when the turn ends, even if the turn failed.

Users appear only as `HMAC-SHA256(GATEWAY_USER_HASH_KEY, user_id)`, truncated to 16 hex characters. This is
the same pseudonym the daily quota uses. No question or answer text is recorded.

## The `chat turn cost` event

| Attribute | Meaning |
|---|---|
| `request_id` | The request (also on the request's trace) |
| `kind` | `chat`, `stream`, `escalation` or `review_release` (an answer released after an HR review) |
| `cache` | `none`, `exact` or `semantic` |
| `user_hash` | Keyed hash of the user id |
| `day` | UTC date |
| `cost_usd`, `llm_calls`, `prompt_tokens`, `completion_tokens`, `unpriced_calls` | The request's totals |
| `cost_by_route` | Cost per gateway route (`assistant`, `grader`, `guard`, `judge`, `summarizer`) |

## Logfire dashboard panels (SQL)

In Logfire, create a dashboard and add a panel per query. Logfire queries the `records` table with SQL
(Apache DataFusion).

**Cost per day**
```sql
SELECT date_trunc('day', start_timestamp) AS day,
       count(*) AS requests,
       sum((attributes->>'cost_usd')::double) AS cost_usd,
       avg((attributes->>'cost_usd')::double) AS cost_per_request
FROM records
WHERE message = 'chat turn cost'
GROUP BY day
ORDER BY day DESC
```

**Cost per user per day (top 20)**
```sql
SELECT date_trunc('day', start_timestamp) AS day,
       attributes->>'user_hash' AS user_hash,
       count(*) AS requests,
       sum((attributes->>'cost_usd')::double) AS cost_usd
FROM records
WHERE message = 'chat turn cost'
GROUP BY day, user_hash
ORDER BY day DESC, cost_usd DESC
LIMIT 20
```

**Cache hit rate per day**
```sql
SELECT date_trunc('day', start_timestamp) AS day,
       avg(CASE WHEN attributes->>'cache' = 'none' THEN 0.0 ELSE 1.0 END) AS hit_rate
FROM records
WHERE message = 'chat turn cost'
GROUP BY day
ORDER BY day DESC
```

**Cost per route and model** (metric `hr_llm_cost_usd`): chart it by the `route` and `model` attributes in
Logfire's metrics explorer.

Alert A4 watches for cost spikes, using the same event.
