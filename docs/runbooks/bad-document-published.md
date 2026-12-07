# Runbook: a wrong or harmful policy document was published

**Starts with:**
- HR reports wrong answers after a document change.
- Alert A3 (groundedness drop) right after a publish.
- 👎 or "report wrong answer" on answers citing one document (`GET /api/admin/feedback/candidates`).

## 1. Confirm
- Identify the document and version from the answers' citations, for example "Leave Policy (v3)".
- In Logfire, compare the trend in `online eval` (`grounded`) and refusals before and after the publish time.

## 2. Contain
- **Archive the bad version.** It leaves search at once and every cached answer is invalidated:
  - with an admin key / HR-admin role : through the admin document routes;
  - until then (development): `IngestionService.archive(doc_id, version)` from a maintenance shell, or re-run `python -m hr_assistant.scripts.reindex` with the corrected file.
- **If the previous version was removed** when the bad one was published, re-publish the corrected document: upload it, and an admin approves it in `/admin/reviews`.
- Check affected conversations: answers already given remain in their threads. HR decides whether to contact the employees. Use the review panel and feedback candidates to find them; never export conversation text by hand.

## 3. Fix
- The document owner corrects the source file. It goes through upload and admin approval as a new version. The injection scan holds suspicious text for review.
- Add an eval case for the question that went wrong (`data/eval/cases.yaml`), then run `python -m hr_assistant.evaluation`.

## 4. Tell
- The HR policy owner, and the employees who received a wrong answer (HR decides).

## 5. Close
- A3 is back above 80%.
- The new eval case passes.
- The bad version is archived, which is visible in the document's versions.
