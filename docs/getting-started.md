# Getting started

From an empty machine to your first answer. Commands are for Windows PowerShell; on macOS or Linux use
`.venv/bin/python` instead of `.venv\Scripts\python.exe` and `cp` instead of `copy`.

## 1. What you need

| Tool | Why |
|---|---|
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) | Runs the app, Postgres, Redis and a test mailbox |
| [Git](https://git-scm.com/) | Gets the code |
| [Python 3.12](https://www.python.org/) and [uv](https://docs.astral.sh/uv/) | Only for running tests and tools outside Docker |

And three accounts (each has a free tier for development):

| Account | Gives you |
|---|---|
| [Groq](https://console.groq.com/keys) | `GROQ_API_KEY`: the language models |
| [Jina AI](https://jina.ai/) | `JINA_API_KEY`: search embeddings and reranking |
| [Qdrant Cloud](https://cloud.qdrant.io/) | `QDRANT_URL` and `QDRANT_API_KEY`: the vector database |

## 2. Get the code

```powershell
git clone https://github.com/msaid1976/University-HR-Policy-Assistant.git
cd University-HR-Policy-Assistant
copy .env.example .env
```

## 3. Fill in `.env`

Open `.env` and set these. Everything else can stay as it is.

| Setting | Value |
|---|---|
| `GROQ_API_KEY`, `JINA_API_KEY`, `QDRANT_URL`, `QDRANT_API_KEY` | From the accounts above |
| `GATEWAY_USER_HASH_KEY` | A long random string (command below) |
| `POSTGRES_PASSWORD` and the same value inside `DATABASE_URL` | A password you choose |
| `REDIS_PASSWORD` and the same value inside `REDIS_URL` | A password you choose |

A random string:

```powershell
docker run --rm python:3.12-slim python -c "import secrets; print(secrets.token_urlsafe(48))"
```

**Never commit `.env` or paste its values anywhere.**

## 4. Start it

```powershell
docker compose up -d --build
```

The first build takes several minutes. Check that everything is ready:

```powershell
curl.exe http://127.0.0.1:8080/api/ready
```

`"status":"ready"` means all parts answer. Otherwise the reply names the part that failed.

## 5. Load the sample policies

```powershell
docker compose exec app python -m hr_assistant.scripts.reindex
```

## 6. Create an administrator

For local use only:

```powershell
docker compose exec app python -m hr_assistant.scripts.create_admin --dev-admin
```

This creates `admin` / `admin`. It is refused in staging and production. For a real account:

```powershell
docker compose exec app python -m hr_assistant.scripts.create_admin --email you@company.com
```

It prints a temporary password.

## 7. Use it

| Open | To |
|---|---|
| http://localhost:8080 | Ask HR questions |
| http://localhost:8080/admin/login | Manage reviews, documents, users, costs |
| http://127.0.0.1:8025 | Read the emails sent to HR reviewers (test mailbox) |

Try: *"How many days of annual leave do I get?"* then *"And how many can I carry forward?"*

Stop with `docker compose down`. Your data is kept in Docker volumes.

## If something goes wrong

| What you see | Likely cause |
|---|---|
| "The service is temporarily unavailable" at sign-in | Postgres is not running: `docker compose up -d` |
| Every question gets "Sorry, I can't help with that request" | The guard model cannot be reached: check `GROQ_API_KEY` and `/api/ready` |
| Refusals when questions come close together | Free-tier rate limit on the guard model: wait a minute |
| Answers say there is not enough information | Policies not loaded (step 5) |

Logs: `docker compose logs -f app`.
