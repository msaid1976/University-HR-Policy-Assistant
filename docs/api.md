# API reference

Every endpoint except health, readiness and sign-in needs a signed-in user: `401` without, `403` for the wrong
role. In development, interactive documentation is at `/docs`.

**Signing in from a program:** `POST /api/auth/token` with `{"email": "...", "password": "..."}` returns a bearer
token. Administrators can also use an `X-Admin-Key` header (`create_admin --api-key LABEL`).

## Chat

| Method and path | Does |
|---|---|
| `POST /api/chat` | One answer. Body `{"question": "...", "thread_id": "..."}`; omit `thread_id` to start |
| `POST /api/chat/stream` | The same as server-sent events: `progress` steps, then one `final` |
| `GET /api/threads` | Your conversations |
| `GET`, `DELETE /api/threads/{thread_id}` | Read or delete one |
| `POST /api/threads/{thread_id}/escalate` | Send your last unanswered question to HR |
| `POST /api/feedback` | Rate or report an answer |

## Account and data

| Method and path | Does |
|---|---|
| `POST /api/auth/login`, `POST /api/auth/logout` | Browser session |
| `GET /api/auth/me`, `POST /api/auth/password` | Who you are; change password |
| `GET /api/privacy/me/export` | Download your data |
| `DELETE /api/privacy/me` | Delete your data |

## Administration

| Method and path | Role |
|---|---|
| `GET /api/admin/reviews`, `.../{id}`, `.../{id}/audit` | reviewer |
| `POST /api/admin/reviews/{id}/approve`, `edit`, `reject` | reviewer (documents: admin) |
| `GET /api/admin/feedback/candidates` | reviewer |
| `GET`, `POST /api/admin/documents`, and withdraw a version | admin |
| `GET`, `POST /api/admin/users`; `PATCH .../{id}`; `POST .../{id}/reset-password` | admin |
| `GET /api/admin/blocked-questions`; `POST .../{id}/decide` | admin |
| `GET /api/admin/costs?days=7` | admin |

## Health

| Path | Meaning |
|---|---|
| `GET /api/health` | The process is alive |
| `GET /api/ready` | Dependencies answer; `503` names what failed |

Errors return a safe message and a `request_id` to quote to support.
