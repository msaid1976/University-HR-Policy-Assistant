# HR Policy Assistant

An AI assistant that answers employees' HR policy questions **with citations**, sends sensitive cases to a human,
and gives HR an admin console. Built with FastAPI, LangGraph, Qdrant and open-weight models.

## What it does

| For employees | For HR | Under the hood |
|---|---|---|
| Ask in plain language, with follow-ups | Review held answers before they are sent | LangGraph workflow: route, search, grade, answer, check |
| See which policy, version and date an answer comes from | Upload and approve policy documents | Hybrid search (dense and keyword) with reranking |
| Escalate to HR, give feedback | Manage users and roles | Layered guardrails that fail closed |
| Download or delete their data | Review blocked attempts and costs | Own model gateway with fallback, budgets and caching |

## Quick start

You need Docker, plus free accounts at [Groq](https://console.groq.com/keys), [Jina](https://jina.ai/) and
[Qdrant Cloud](https://cloud.qdrant.io/).

```powershell
git clone https://github.com/msaid1976/University-HR-Policy-Assistant.git
cd University-HR-Policy-Assistant
copy .env.example .env        # fill in the keys and two passwords (see Getting started)
docker compose up -d --build
docker compose exec app python -m hr_assistant.scripts.reindex                    # load the sample policies
docker compose exec app python -m hr_assistant.scripts.create_admin --dev-admin   # local admin / admin
```

Open **http://localhost:8080**. Full instructions: **[Getting started](docs/getting-started.md)**.

## Documentation

| | |
|---|---|
| [Getting started](docs/getting-started.md) | Install, configure, run, troubleshoot |
| [User guide](docs/user-guide.md) · [HR admin guide](docs/admin-guide.md) | Using it |
| [Architecture](docs/architecture.md) · [API](docs/api.md) | How it works |
| [Configuration](docs/configuration.md) | Providers, profiles, caching, logging, guardrails |
| [Developer guide](docs/development.md) · [Build steps](steps.md) | Changing it |
| [Deployment](docs/deployment/README.md) · [Production readiness](docs/production-readiness.md) | AWS, Azure, Google Cloud |
| [All documentation](docs/README.md) · [Security](SECURITY.md) | |

## Architecture

```mermaid
flowchart TB
    user([Employee or HR]) --> web[Web pages and API<br/>FastAPI: sign-in, roles, rate limit, pre-screen]
    web --> graph_[LangGraph workflow]

    subgraph graph_steps[One question]
        direction LR
        g1[Input guard] --> cache[Answer cache] --> route[Route] --> search[Hybrid search<br/>rerank, context guard] --> grade[Grade] --> answer[Answer] --> check[Groundedness<br/>check] --> out[Output guard]
    end
    graph_ --> graph_steps
    check -->|sensitive or uncertain| hr[HR review queue]
    hr -->|approved or edited| out

    graph_steps --> gateway[Gateway: routing, fallback,<br/>budgets, quota]
    gateway --> groq[(Groq)]
    gateway -.backup.-> backup[(Mesh or Cloudflare)]
    search --> qdrant[(Qdrant)]
    search --> jina[(Jina)]
    web --> pg[(Postgres:<br/>users, conversations,<br/>reviews, audit)]
    web --> redis[(Redis:<br/>cache, quotas, locks)]
    web --> logfire[(Logfire)]
```

## Project layout

```text
hr_assistant/
  api/           web pages, REST endpoints, middleware
  services/      one chat turn and its conversation
  graph/         the LangGraph workflow
  gateway/       model providers, routing, fallback, budgets
  guardrails/    safety checks
  retrieval/     hybrid search and reranking
  ingestion/     documents into searchable policy
  memory/        conversation storage
  hitl/          human review        feedback/   ratings
  auth/          sign-in and roles   privacy/    masking, retention, export, deletion
  cache/         answer and embedding caches
  observability/ logs, traces, metrics, audit
  prompts/       versioned prompts   evaluation/ quality tests
  core/          settings and long-lived clients
  deploy/        deployment tool     scripts/    maintenance commands
tests/           unit, API, graph, guardrail and load tests
infra/terraform/ AWS, Azure and Google Cloud
data/            sample policies and evaluation cases
docs/            guides
```

## Test

```powershell
uv venv .venv --python 3.12
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt
.venv\Scripts\python.exe -m pytest -q        # no network or .env needed
.venv\Scriptsuff.exe check hr_assistant tests
```

## Status and limits

A working reference application, **developed and tested locally**. It has not been run in a real cloud or
penetration-tested, and the free model tiers are too small for real use. Before real employees, complete
[production readiness](docs/production-readiness.md), including your own privacy impact assessment.

No license has been chosen yet, so all rights are reserved.
