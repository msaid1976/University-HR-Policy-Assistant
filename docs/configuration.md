# Configuration and operation

Everything here is set in `.env`; `.env.example` lists every setting with a comment.

All settings below go in `.env`. In the Docker stack, apply a change with `docker compose up -d`
(`docker compose restart` does not re-read `.env`). The admin pages need the `hr_admin` role.

## Logging

**Libraries:** Python's standard `logging` writes the log lines
([logger.py](../hr_assistant/observability/logger.py)). **Pydantic Logfire** receives a copy, plus traces and
metrics ([logfire_setup.py](../hr_assistant/observability/logfire_setup.py)). There is no other logging library.

**Where they are stored:** log lines are **not** stored in the database.

| Destination | Switch (`.env`) | Where to read it |
|---|---|---|
| Console | `LOG_TO_CONSOLE=true` | `docker compose logs -f app`; in the cloud, the platform's log service (for example CloudWatch) |
| Local files | `LOG_TO_FILE=true` | `logs/<date>/<session>/app.log` (`LOGS_DIR`) |
| Logfire | `LOG_TO_LOGFIRE=true` and `LOGFIRE_TOKEN` | The Logfire web app, kept by Logfire |

- `LOG_LEVEL` sets the detail: `DEBUG`, `INFO` (default), `WARNING`, `ERROR` or `CRITICAL`.
- Apply a change with `docker compose up -d`. At least one destination must be on.
- **In Docker, the log files live inside the app container and are lost when it is rebuilt.** Use the console
  or Logfire for history.
- `LOG_TO_LOGFIRE=false` stops only the log lines; traces, metrics and the events behind the alerts are still
  sent. To send nothing to Logfire, leave `LOGFIRE_TOKEN` empty.
- The web server's own access lines always go to the console.
- The switches apply to the app, the CLI, the evaluations and the admin, retention and snapshot scripts. Other
  maintenance scripts (such as `reindex`) always write to the console and files. Command-line tools do not send
  their log lines to Logfire, so keep the console or files on when you run them.
- Log lines carry a `request_id`. Emails, phone numbers, ID numbers, amounts and keys are masked. Questions and
  answers are not logged.
- Log files are removed after `RETENTION_LOGS_DAYS` (30) by the retention job.

**Records in the database** (Postgres) are separate from logs:

| Table | Holds |
|---|---|
| `audit_log` | Who did what and the outcome; a hash of the question, never its text |
| `hitl_reviews`, `hitl_audit` | HR review queue and its history |
| `blocked_questions` | Questions blocked as attacks, for `/admin/security` |
| `feedback` | Ratings and reports |

**Optional tracing tools**, off unless set up:

| Tool | Switch | Receives |
|---|---|---|
| Rius | `RIUS_API_KEY`; `RIUS_DISABLED=true` to stop | Model, route and token counts; no text |
| LangSmith | `LANGSMITH_TRACING=true` **and** `LANGSMITH_CONTENT_TRACING=true` (refused in production) | Full text of each run |

## Monitor caching and cost

| Where | Shows |
|---|---|
| `http://localhost:8080/admin/costs` | Cost, requests, cache hit rate, model calls, tokens and top users (as hashes), per day |
| Logfire, event `chat turn cost` | Each request: cost per route, and the cache result (`none`, `exact`, `semantic`) |
| Logfire alert A4 | A cost spike ([alerts.md](observability/alerts.md); not yet created in Logfire) |

Dashboard queries for Logfire are in [cost_dashboard.md](observability/cost_dashboard.md). Logfire needs
`LOGFIRE_TOKEN`; the in-app page does not.

## Switch caching and cost tracking

There is one cache system with three layers, and one cost tracker. Each has its own switch:

| Setting | Default | Controls |
|---|---|---|
| `CACHE_BACKEND` | `auto` | Where the cache lives: `redis`, `memory` (development only), or `auto` (Redis if `REDIS_URL` is set) |
| `ANSWER_CACHE_ENABLED` | `true` | Reusing whole answers. `false` turns off both answer layers |
| `SEMANTIC_CACHE_ENABLED` | `true` | Reusing an answer for a near-identical question |
| `SEMANTIC_CACHE_THRESHOLD` | `0.95` | How close the questions must be (not below `0.93`) |
| `EMBEDDING_CACHE_ENABLED` | `true` | Reusing Jina embeddings |
| `ANSWER_CACHE_TTL_SECONDS`, `EMBEDDING_CACHE_TTL_SECONDS` | 1 day, 7 days | How long entries are kept |
| `COST_TRACKING_ENABLED` | `true` | Recording cost per request |
| `COST_RETENTION_DAYS` | `90` | How long the cost page keeps history |
| `LLM_PRICES` | built-in | Price per 1M tokens, as `{"model": [input, output]}` |

## Guardrails: what runs and how to monitor it

| Layer | Checks | Settings |
|---|---|---|
| Rate limit | Requests per user or address | `GUARD_RATE_LIMIT_REQUESTS`, `GUARD_RATE_LIMIT_WINDOW_SECONDS` |
| Pre-screen (no model) | Known jailbreak, injection, secret-request and self-harm patterns | |
| Input guard (model) | Jailbreak, injection, harmful content, other employees' data | `GUARD_MODEL_NAME` |
| Context guard | Instructions hidden in retrieved or uploaded documents | `CONTEXT_GUARD_MODEL_CHECK` |
| Output guard (model) | Leaks, promises and unsafe answers | `TRUSTED_LINK_DOMAINS` |

The model guards fail closed: if the guard model is unavailable, the question is refused.

| To see | Look at |
|---|---|
| Blocks by the model guards | Logfire metric `hr_guard_verdicts` (by stage and category) |
| A spike in refusals, or guards unavailable | Logfire alerts A1 and A2 ([alerts.md](observability/alerts.md); not yet created) |
| Questions blocked as attacks, with their text | `/admin/security` (below) |
| Every refusal, including the pre-screen | The `audit_log` table (query below) |
| What to do about a bypass or false positives | [guard-bypass.md](runbooks/guard-bypass.md) |

```powershell
docker compose exec postgres sh -c 'psql -U $POSTGRES_USER -d $POSTGRES_DB'
```

```sql
SELECT at, actor, subject, outcome, request_id FROM audit_log WHERE event = 'refuse' ORDER BY at DESC LIMIT 50;
```

Pre-screen blocks are counted in `hr_guard_verdicts` (stage `pre_screen`) but not in alert A1.

## Review blocked questions (jailbreak and prompt injection)

An `hr_admin` opens **Blocked** in the admin console (`/admin/security`):

1. Read each question. Identifiers such as email and phone numbers are masked.
2. Mark it **Real attack** or **False alarm**. For a false alarm, follow
   [guard-bypass.md](runbooks/guard-bypass.md) to improve the guard.
3. If needed, **Suspend user**. Activate them again under **Users**.

**It is review only:** a blocked question is never answered or released from this page. The `/admin/reviews`
queue is a different thing: it holds sensitive HR topics, uncertain answers, escalations and new documents.

Listed: prompt injection, jailbreak, forged conversation turns, hidden instructions, requests to approve
something and requests for another employee's data. Not listed: messages that mention self-harm, other
harmful content, refusals where the guard model named no known category or was unavailable. At most 50 per user per
day. Set `SECURITY_REVIEW_ENABLED=false` to store nothing; `RETENTION_SECURITY_EVENTS_DAYS` (90) sets how long
they are kept.

## LLM gateway, load balancing and cost control

The app calls the model providers **directly** and does the routing itself
([hr_assistant/gateway/](../hr_assistant/gateway/)); there is no separate gateway service. (Portkey was removed
on 2026-12-07.)

| Provider | Needs in `.env` | Hosts |
|---|---|---|
| `groq` (default main and guard) | `GROQ_API_KEY` ([console.groq.com/keys](https://console.groq.com/keys)) | All three models |
| `cloudflare` (default backup) | `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` | `gpt-oss-20b` and `120b`, not the guard model |
| `mesh` ([Mesh API](https://developers.meshapi.ai/), a paid gateway) | `MESH_API_KEY` | All three models |
| `custom` | `LLM_CUSTOM_BASE_URL`, `LLM_CUSTOM_API_KEY` | Any OpenAI-compatible endpoint |

| Route | Model setting | Provider |
|---|---|---|
| `assistant`, `grader`, `summarizer` | `LLM_MODEL_NAME` | `LLM_PRIMARY_PROVIDER`, `LLM_BACKUP_PROVIDER`, per the profile |
| `guard` | `GUARD_MODEL_NAME` | `LLM_GUARD_PROVIDER` only |
| `judge` | `JUDGE_MODEL_NAME` | `LLM_JUDGE_PROVIDER` only (empty: the main one) |

### Switch the backup between Cloudflare and Mesh

One line in `.env`, then `docker compose up -d`:

```text
LLM_BACKUP_PROVIDER=mesh        # or cloudflare, or empty for no backup
```

Test the one you chose with `gateway_smoke --provider mesh` (or `cloudflare`).

- Mesh has the guard model, so `LLM_GUARD_PROVIDER=mesh` can move the guard off Groq's free limits. Rerun the red
  team afterwards (`python -m hr_assistant.scripts.redteam_eval`).
- Mesh is paid per use, and a request on an empty balance is refused (HTTP 402).
- Mesh passes requests on to other providers. Check its data terms before sending real employee questions.
- The cost page prices Mesh and Cloudflare calls at the built-in Groq prices; set `LLM_PRICES` if they differ.

**To set up the Cloudflare backup:** in the Cloudflare dashboard open **Workers AI**, choose **Use REST API**,
copy the **Account ID** and create a **Workers AI API token**. Put both in `.env`, run `docker compose up -d`,
then test it:

```powershell
.venv\Scripts\python.exe -m hr_assistant.scripts.gateway_smoke                        # assistant, guard, judge
.venv\Scripts\python.exe -m hr_assistant.scripts.gateway_smoke --provider cloudflare  # the backup alone
```

Until both values are set, the backup is simply not used.

### Switch with a profile

Set one line in `.env`, then `docker compose up -d`:

```text
GATEWAY_PROFILE=balanced
```

| Profile | `assistant`, `grader`, `summarizer` | Limits |
|---|---|---|
| `failover` *(the default)* | Main provider; the backup only if a call fails | From `.env` |
| `balanced` | Main 90%, backup 10%, each falling back to the other | From `.env` |
| `single` | Main provider only | From `.env` |
| `backup` | Backup provider only (main provider outage) | From `.env` |
| `economy` | As `failover` | 50,000 tokens per user per day |

- `balanced` and `backup` stop the app at startup if no backup is set up; so does an unknown name.
- `guard` and `judge` never move. **If the guard's provider is down, questions are refused**, whatever the
  profile: no free backup hosts the guard model.
- Change profiles in [profiles.json](../hr_assistant/gateway/profiles.json), then `docker compose up -d --build`.
  A profile may also name `models` (`assistant`, `guard`, `judge`). Values in a profile win over `.env`.
- To change a model or provider without a profile, edit `.env` and run `docker compose up -d`. Rerun the
  evaluation afterwards.
- `/api/ready` fails if some route has no provider that is reachable and accepts its key.
- A call waits `LLM_FALLBACK_TIMEOUT_SECONDS` (15) before trying the other provider, otherwise `LLM_TIMEOUT_SECONDS`
  (30) with `LLM_MAX_RETRIES` (1). A provider that just failed is tried last for `GATEWAY_CIRCUIT_RESET_SECONDS`.

| Cost control | Setting |
|---|---|
| Per chat turn | `GRAPH_TURN_MAX_LLM_CALLS`, `GRAPH_TURN_MAX_TOKENS` |
| Per guard call or script | `GATEWAY_MAX_LLM_CALLS_PER_REQUEST`, `GATEWAY_MAX_TOKENS_PER_REQUEST` |
| Per user per day | `GATEWAY_DAILY_USER_TOKEN_QUOTA` |
| Stop calling a failing provider | `GATEWAY_CIRCUIT_FAILURE_THRESHOLD`, `GATEWAY_CIRCUIT_RESET_SECONDS` |

## Users: create, make admin, suspend

Sign in at `/admin/login` and open **Users** (`/admin/users`):

| Task | How |
|---|---|
| Create a user | **Add a user** form. A temporary password is shown once |
| Make a user an admin | Change **Role** in their row to **HR administrator** (or **HR reviewer** for the review queue only) |
| Suspend a user | **Deactivate**. Their sessions and API keys stop working. **Activate** restores access |
| Reset a password | **Reset password** |
| Set country, department, grade, type | **Edit** (decides which documents they see) |

You cannot demote or deactivate yourself or the last active administrator. Accounts are deactivated, not
deleted. The first administrator is created from the command line (see [Getting started](getting-started.md)).

## How the main features behave

Human review: sensitive questions (harassment, misconduct, medical, legal, grievance), answers
that decide a personal case, ungrounded drafts and accepted escalations are held for HR. The employee gets a
holding message (`status: "pending_review"`); HR decides in the review panel; the reply then appears in the
conversation. New uploads are published only after an admin approves them.

Caching and cost: a repeated question (or a near-identical one) is answered from the answer
cache (`"cached": "exact" | "semantic"` in the response), after the input guard. Only grounded,
non-personal knowledge-base answers that passed every guard are cached; any ingest, publish or archive
invalidates them. Jina embeddings are cached in Redis. Each request's model cost is recorded per user and
per day (Logfire, and the dashboard below). The evaluation runs without the answer cache (`--use-cache` to
include it).

Prompts, evaluation and monitoring: every prompt lives in a versioned set
(`hr_assistant/prompts/templates/`); `PROMPT_VERSION` selects it and rolling back is setting it back. The
version is on every chat trace, cost event and HR audit row. The offline eval (exit 0 = every threshold met,
1 = a threshold missed, 2 = inconclusive because a guard model was unavailable) reports to Logfire; a sample
of live answers is judged for groundedness in the background. SLOs: `observability/slo.md`; alerts:
`observability/alerts.md`; runbooks: `runbooks/`.

Privacy: identifiers such as emails, phone and
IC numbers are masked in the employee's question before any model, search or storage sees it (names and
free-text descriptions are not). Every action is written to an audit log with a hash of the question,
never the text. Records expire by the `RETENTION_*` settings when the retention job runs with `--apply`.
LangSmith tracing is off even if `LANGSMITH_TRACING` is set (`LANGSMITH_CONTENT_TRACING`).

Sign-in and roles: every endpoint except health, readiness, sign-in and the privacy notice
needs a signed-in user (401 without; 403 for the wrong role). Browsers use an HttpOnly session cookie;
API clients use `POST /api/auth/token` (bearer) or an administrator's `X-Admin-Key`
(`create_admin --api-key LABEL`, `--revoke-key ID`). Roles: `employee`; `hr_reviewer` (review queue);
`hr_admin` (also documents, users, costs). A user's country, department, grade and employment type decide
which policy documents their answers may use. Company sign-in tokens (OIDC) are accepted when `OIDC_*` is set.
