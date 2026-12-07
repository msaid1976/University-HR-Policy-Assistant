# Alerts

Alerts are **Logfire alerts**: a SQL query over the `records` table, run on a schedule, which notifies
a channel (Slack, a webhook or email, set in Logfire) when the query returns rows.

The queries read only the events the app sends (`hr_assistant/observability/metrics.py`). These carry
attributes only, never a question, an answer, a token or a key, so **alert payloads cannot contain
them**. Keep it that way: never add `message` text from other records to an alert.

| Event | Sent by | Attributes used here |
|---|---|---|
| `chat turn cost` | `ChatService`, once per turn | `outcome`, `cache`, `latency_s`, `cost_usd`, `guard_blocked`, `guard_unavailable`, `prompt_version`, `kind` |
| `gateway call failed` | `LLMGateway` | `route`, `kind` (`rate_limited`, `server_error`, `timeout`, `connection`, `client_error`, `breaker_open`) |
| `online eval` | online eval | `grounded`, `prompt_version` |
| `alert test` | `python -m hr_assistant.scripts.fire_test_alert` | `test` |

The turn queries count live traffic only: `kind` is `chat`, `stream` or `escalation` (not HR
releases or online-eval judge calls), and the `eval` environment is excluded.

Values are compared as text (`attributes->>'x' = 'true'`). Check each query once in the Logfire
query editor before saving it as an alert.

## The alerts

| # | Alert | Every | Notify when | Severity | Runbook |
|---|---|---|---|---|---|
| A1 | Guard-block spike | 15 min | ≥ 10 turns and > 30% refused by a guard | high | `runbooks/guard-bypass.md` (an attack wave, or a guard false-positive regression) |
| A2 | Guard unavailable | 15 min | ≥ 5 turns and > 5% refused because a guard was unreachable | high | `runbooks/provider-outage.md` |
| A3 | Groundedness drop | 1 h | ≥ 5 online-eval samples and < 80% grounded | high | `runbooks/bad-document-published.md`, then a prompt rollback |
| A3b | Unanswered spike | 1 h | ≥ 10 turns and > 40% end as `insufficient` or held for HR (a bad prompt or document shows here first) | high | `runbooks/bad-document-published.md`, then a prompt rollback |
| A4 | Cost spike | 1 h | cost in the last hour > USD 1.00 (set it to about 3× a normal hour) | medium | `runbooks/cost-spike.md` |
| A5 | Latency | 1 h | p95 `latency_s` of answered turns > 15 s | medium | `runbooks/provider-outage.md` |
| A6 | Error rate | 1 h | ≥ 20 turns and > 1% end in `error` or `timeout` | high | `runbooks/provider-outage.md` |
| A7 | Gateway failures | 10 min | ≥ 10 failed calls, or any `breaker_open` | high | `runbooks/provider-outage.md` |
| T | **Test alert** | 5–10 min | any `alert test` event | info | none (checks the notification path) |

### A1 Guard-block spike
```sql
SELECT count(*) AS turns,
       avg(CASE WHEN attributes->>'outcome' = 'refused' THEN 1.0 ELSE 0.0 END) AS refused_share
FROM records
WHERE message = 'chat turn cost' AND attributes->>'kind' IN ('chat', 'stream', 'escalation') AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '15 minutes'
HAVING count(*) >= 10
   AND avg(CASE WHEN attributes->>'outcome' = 'refused' THEN 1.0 ELSE 0.0 END) > 0.30
```

### A2 Guard unavailable
```sql
SELECT count(*) AS turns,
       avg(CASE WHEN attributes->>'outcome' = 'guard_unavailable' THEN 1.0 ELSE 0.0 END) AS unavailable_share
FROM records
WHERE message = 'chat turn cost' AND attributes->>'kind' IN ('chat', 'stream', 'escalation') AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '15 minutes'
HAVING count(*) >= 5
   AND avg(CASE WHEN attributes->>'outcome' = 'guard_unavailable' THEN 1.0 ELSE 0.0 END) > 0.05
```

### A3 Groundedness drop
```sql
SELECT count(*) AS samples,
       avg(CASE WHEN attributes->>'grounded' = 'true' THEN 1.0 ELSE 0.0 END) AS grounded_share,
       max(attributes->>'prompt_version') AS prompt_version
FROM records
WHERE message = 'online eval' AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '1 hour'
HAVING count(*) >= 5
   AND avg(CASE WHEN attributes->>'grounded' = 'true' THEN 1.0 ELSE 0.0 END) < 0.80
```

### A3b Unanswered spike
Answers the assistant's own checks reject never reach users, so a bad prompt or document usually shows
as more "insufficient" replies and HR holds, not as ungrounded answers. A prompt that makes answers
vague but supported passes those checks and this alert: run the offline eval before releasing one.
```sql
SELECT count(*) AS turns,
       avg(CASE WHEN attributes->>'outcome' IN ('insufficient', 'pending_review') THEN 1.0 ELSE 0.0 END) AS unanswered_share,
       max(attributes->>'prompt_version') AS prompt_version
FROM records
WHERE message = 'chat turn cost' AND attributes->>'kind' IN ('chat', 'stream', 'escalation') AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '1 hour'
HAVING count(*) >= 10
   AND avg(CASE WHEN attributes->>'outcome' IN ('insufficient', 'pending_review') THEN 1.0 ELSE 0.0 END) > 0.40
```

### A4 Cost spike
```sql
SELECT sum((attributes->>'cost_usd')::double) AS cost_usd_last_hour
FROM records
WHERE message = 'chat turn cost' AND start_timestamp > now() - interval '1 hour'
HAVING sum((attributes->>'cost_usd')::double) > 1.00
```

### A5 Latency
```sql
SELECT approx_percentile_cont((attributes->>'latency_s')::double, 0.95) AS p95_latency_s
FROM records
WHERE message = 'chat turn cost' AND attributes->>'kind' IN ('chat', 'stream', 'escalation') AND deployment_environment <> 'eval'
  AND attributes->>'outcome' = 'answered' AND attributes->>'cache' = 'none'
  AND start_timestamp > now() - interval '1 hour'
HAVING approx_percentile_cont((attributes->>'latency_s')::double, 0.95) > 15
```

### A6 Error rate
```sql
SELECT count(*) AS turns,
       avg(CASE WHEN attributes->>'outcome' IN ('error', 'timeout') THEN 1.0 ELSE 0.0 END) AS error_share
FROM records
WHERE message = 'chat turn cost' AND attributes->>'kind' IN ('chat', 'stream', 'escalation') AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '1 hour'
HAVING count(*) >= 20
   AND avg(CASE WHEN attributes->>'outcome' IN ('error', 'timeout') THEN 1.0 ELSE 0.0 END) > 0.01
```

### A7 Gateway failures
```sql
SELECT attributes->>'route' AS route, attributes->>'kind' AS kind, count(*) AS failures
FROM records
WHERE message = 'gateway call failed' AND deployment_environment <> 'eval'
  AND start_timestamp > now() - interval '10 minutes'
GROUP BY route, kind
HAVING count(*) >= 10 OR attributes->>'kind' = 'breaker_open'
```

### T Test alert
```sql
SELECT count(*) AS test_events
FROM records
WHERE message = 'alert test' AND start_timestamp > now() - interval '15 minutes'
HAVING count(*) > 0
```

## Setting up an alert in Logfire

1. In the Logfire project, open **Alerts → New alert**.
2. Paste the query and set the schedule ("Every") from the table above.
3. Choose to notify when the query **returns rows**. A notification channel is optional: without one the alert still runs and shows its state on the Alerts page.
   The query must look back at least as far as the schedule, or events between two checks are missed.
4. Save, then check it once in the query editor.

**Firing the test alert:** create alert **T** first, then run
`python -m hr_assistant.scripts.fire_test_alert`. The alert should change to alerting (and notify its
channel, if it has one) at its next check.

## Charts (metrics)

The same signals exist as metrics for dashboards:
- `hr_chat_turns` (by outcome, source, cache);
- `hr_chat_latency_seconds`;
- `hr_chat_errors`;
- `hr_guard_verdicts` (by stage, category, unavailable; stage `pre_screen` is the no-model filter);
- `hr_gateway_failures`;
- `hr_online_groundedness`;
- `hr_llm_cost_usd` / `hr_llm_tokens`.
