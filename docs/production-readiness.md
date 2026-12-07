# Production readiness

The application is developed and tested locally. Complete this list before real employees use it.

## Models

| Use | Setting | Development | Before production |
|---|---|---|---|
| Answers, routing, summaries | `LLM_MODEL_NAME` | `openai/gpt-oss-20b` (Groq, free tier) | A paid plan, and a backup from a different company |
| Guards | `GUARD_MODEL_NAME` | `openai/gpt-oss-safeguard-20b` (Groq, free tier) | **Required:** enough capacity (the free tier allows only a few requests a minute). Check the paid limits for this model, or use another guard provider, and rerun the red team |
| Judge | `JUDGE_MODEL_NAME` | `openai/gpt-oss-120b` | Keep it different from the answer model |
| Embeddings | `RETRIEVAL_EMBEDDING_MODEL_NAME` | `jina-embeddings-v3` | Changing it means reindexing |

## Keys and services

- New keys for staging and production, kept in the cloud's secret store.
- A production Qdrant cluster with backups; managed Postgres and Redis (eviction `volatile-lru`).
- A Logfire token for traces and alerts.
- A real mail server or chat webhook for HR notifications.
- A random `JWT_SECRET` and `GATEWAY_USER_HASH_KEY`.

## Identity

- Remove the development `admin` account.
- Add company sign-in and multi-factor authentication if your policy requires them.

## Privacy

- Complete and sign a privacy impact assessment for your organisation.
- Sign processing agreements; confirm no-training and retention terms with each vendor.
- Choose data regions; name a privacy contact; publish the privacy notice.
- Schedule the retention job daily and alert when it fails.

## Checks to run in your environment

| Check | How |
|---|---|
| Evaluation with every guard on | `python -m hr_assistant.evaluation` exits 0 |
| Red team | `python -m hr_assistant.scripts.redteam_eval` |
| Search quality on your real policies | `python -m hr_assistant.scripts.retrieval_eval` |
| Alerts created and a test alert received | [alerts](observability/alerts.md) |
| Service targets agreed | [service levels](observability/slo.md) |
| Staging deployment, rollback, load test and database restore | [operations](deployment/operations.md) |
| Model prices current | `LLM_PRICES` |
