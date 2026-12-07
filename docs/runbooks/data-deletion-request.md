# Runbook: an employee asks for their data (copy or deletion)

**Starts with:** an employee's request (to HR or the data protection officer) under PDPA/GDPR.
What is held and what remains after deletion: the reply to `DELETE /api/privacy/me` lists both.

> Both endpoints act on the **signed-in user**. For someone who cannot sign in, an administrator must
> reactivate the account first.

## 1. Confirm

- Verify the requester's identity through HR, never through the chat.
- Record the request (date, requester, deadline) in the HR case system, not in the app.

## 2. Copy of their data

```http
GET /api/privacy/me/export
```

A JSON file: preferences, conversations (including older turns), HR reviews of their questions, feedback,
audit events and daily usage. It leaves out drafts and blocked answers, and HR staff names
(see your privacy impact assessment).

## 3. Deletion

Export first if they also want a copy: deletion cannot be undone.

```http
DELETE /api/privacy/me
```

The response counts what was removed and lists what remains. Give both to the requester.

| Response | Meaning | Do |
|---|---|---|
| 200 | finished | record the counts and the `request_id` in the HR case |
| 409 | a request of theirs is still running, or a deletion already is | wait a minute and repeat |
| 503 | a store (Postgres, Redis or Qdrant) failed part-way | fix the dependency, then **repeat the request**: every step can be repeated |

Check: `audit_log` has `privacy_request` rows with outcome `completed` for that `request_id`, under a
pseudonym (`erased:…`).

## 4. Outside the app (by hand)

- **Vendors:** model, search and telemetry copies expire under each vendor's retention. Ask the vendor to
  delete if the request requires it (use the request time; they know users only by a keyed hash).
- **Backups:** note when the last backup containing the data expires. If a backup is restored before then,
  repeat the deletion.
- **Email or chat:** HR notifications hold no question text, only review ids.

## 5. Close

- Confirm completion to the requester through HR, within the legal deadline.
- Record what was deleted, what remains and when, in the HR case.
