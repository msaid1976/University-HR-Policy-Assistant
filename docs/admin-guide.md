# HR admin guide

Sign in at `/admin/login`.

| Role | Can use |
|---|---|
| HR reviewer | The review queue |
| HR administrator | Everything: reviews, documents, users, blocked questions, costs |

## Reviews (`/admin/reviews`)

Held answers wait here. For each one: **Approve** the draft, **Edit** it, or **Reject** it. The output safety
check still runs on what you release. New policy documents are approved here too.

An item not decided within the review deadline is announced again by email or chat webhook.

## Documents (`/admin/documents`)

1. Upload a PDF, Word, Markdown or text file.
2. Optionally set who may see it (country, department, grade, employment type), the effective dates, and which
   document it **replaces**.
3. Approve it under **Reviews**. Only then is it used in answers.

Use **Withdraw** to take a version out of use. A document containing instructions aimed at the AI is held for
you to check.

## Users (`/admin/users`)

| Task | How |
|---|---|
| Create a user | **Add a user**; hand over the temporary password shown once |
| Make someone an admin | Change their **Role** |
| Suspend someone | **Deactivate** (their sessions end at once) |
| Reset a password | **Reset password** |
| Set what they can see | **Edit** their attributes |

You cannot demote or deactivate yourself or the last administrator.

## Blocked questions (`/admin/security`)

Questions refused as attempts to misuse the assistant. Mark each **Real attack** or **False alarm**, and
suspend the account if needed. Nothing here answers the question. Messages mentioning self-harm are never
listed.

## Costs (`/admin/costs`)

Cost, requests, cache hit rate and tokens per day, and the heaviest users as anonymous codes.
