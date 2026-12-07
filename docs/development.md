# Developer guide

## Set up

```powershell
uv venv .venv --python 3.12
uv pip install --python .venv\Scripts\python.exe -r requirements-dev.txt
```

## Everyday commands

```powershell
.venv\Scripts\python.exe -m pytest -q                      # unit and API tests: no network, no .env
.venv\Scripts\python.exe -m pytest -m integration -q       # live services
.venv\Scripts\ruff.exe check hr_assistant tests            # lint
.venv\Scripts\ruff.exe format hr_assistant tests           # format
.venv\Scripts\python.exe -m hr_assistant.api --port 8080   # run without Docker
.venv\Scripts\python.exe -m hr_assistant.cli               # chat in the terminal
```

On Windows start the server with `python -m hr_assistant.api` (not bare `uvicorn`): the database driver needs
a different event loop. From your machine, the Docker Postgres is at `127.0.0.1:5433`.

## Quality checks that call real models

```powershell
.venv\Scripts\python.exe -m hr_assistant.evaluation               # 28 cases; exit 0 = all thresholds met
.venv\Scripts\python.exe -m hr_assistant.scripts.redteam_eval     # attacks must all be blocked
.venv\Scripts\python.exe -m hr_assistant.scripts.retrieval_eval   # search quality
.venv\Scripts\python.exe -m hr_assistant.scripts.gateway_smoke    # providers answer
```

Run them after changing a model, provider, prompt or document set.

## Conventions

- Async handlers and clients; blocking work goes to a thread.
- New settings are fields on `Settings` with validators, mirrored in `.env.example`. Never read `os.environ`.
- Secrets are `SecretStr`. Never log questions, answers, tokens or keys.
- Raise the types in `core/exceptions.py`; clients only see safe messages.
- Every new behaviour gets a test. Pin exact versions in `requirements*.txt`.
- ruff, line length 110, Python 3.12.

## Common changes

| To | Edit |
|---|---|
| Change a prompt | Add a set in `hr_assistant/prompts/templates/` and set `PROMPT_VERSION` |
| Add a model provider | `hr_assistant/gateway/providers.py` |
| Change routing | `hr_assistant/gateway/profiles.json` |
| Add a guard rule | `hr_assistant/guardrails/`, plus cases in `tests/guardrails/redteam/` |
| Add an evaluation case | `data/eval/cases.yaml` |
