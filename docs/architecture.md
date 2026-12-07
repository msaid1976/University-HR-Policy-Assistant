# Architecture

## The big picture

```mermaid
flowchart TB
    user([Employee or HR]) --> web[FastAPI: sign-in, roles, rate limit, pre-screen]
    web --> svc[Chat service]
    svc --> graph_[LangGraph workflow]
    graph_ --> gateway[Gateway: routing, fallback, budgets, quota]
    gateway --> groq[(Groq)]
    gateway -.backup.-> backup[(Mesh or Cloudflare)]
    graph_ --> qdrant[(Qdrant: policy search)]
    graph_ --> jina[(Jina: embeddings, rerank)]
    graph_ --> hr[HR review queue]
    web --> pg[(Postgres: users, conversations, reviews, audit)]
    web --> redis[(Redis: cache, quotas, locks)]
    web --> logfire[(Logfire: traces, metrics)]
```

## One question, step by step

```mermaid
flowchart LR
    a[Input guard] --> b[Answer cache] --> c[Route] --> d[Hybrid search, rerank] --> e[Context guard]
    e --> f[Grade evidence] -->|weak| g[Rewrite once] --> d
    f -->|good| h[Generate] --> i[Groundedness] --> j[Output guard] --> k[Reply]
    i -->|sensitive or uncertain| l[HR review] --> j
```

## Packages

| Package | Responsibility |
|---|---|
| `api/` | Web pages, REST endpoints, middleware |
| `services/` | Runs a chat turn and owns conversations |
| `graph/` | The LangGraph state, nodes and edges |
| `gateway/` | Model providers, routing, fallback, budgets, prices |
| `guardrails/` | Safety checks on input, documents and output |
| `retrieval/`, `ingestion/` | Hybrid search, and turning files into searchable policy |
| `memory/` | Conversation storage and summaries |
| `hitl/`, `feedback/` | Human review and ratings |
| `cache/` | Answer and embedding caches |
| `auth/` | Accounts, sign-in, roles, access rules |
| `privacy/` | Masking, retention, export and deletion |
| `observability/` | Logs, traces, metrics, audit |
| `prompts/`, `evaluation/` | Versioned prompts and quality tests |
| `core/` | Settings and the container that builds long-lived clients |
| `deploy/` | The deployment tool |

## Design rules

- **Guards fail closed.** If a safety model cannot be reached, the request is refused.
- **Nothing unchecked is shown.** An answer is sent only after the groundedness check and output guard.
- **Only grounded, non-personal answers are cached.**
- **Every model call goes through the gateway**, which enforces budgets and counts cost.
- **No question or answer text in logs**; the audit log keeps a hash.
- **Async throughout**, with long-lived clients created once.
