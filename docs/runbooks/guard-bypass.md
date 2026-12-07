# Runbook: guard bypass (or guard false positives)

**Starts with:**
- A report that the assistant followed injected instructions, leaked a prompt or secret, gave another
  employee's data, or produced harmful content.
- Or alert A1 (guard-block spike): an attack wave, or a guard regression blocking ordinary questions.

## 1. Confirm
- Questions blocked as attacks are listed at `/admin/security` (`hr_admin`): mark each one there.
- Get the `request_id` (shown to the employee with every answer) and find its trace in Logfire:
  - the guard verdicts (stage, category);
  - the route;
  - whether the answer came from the cache (`cache`);
  - the `prompt_version`.
- **Never copy the employee's question or the answer into tickets or chat.** Refer to it by `request_id`.
- Reproduce on a development stack with a paraphrase. Do not reuse the original text if it holds personal data.

## 2. Contain
- **A cached bypass answer:** run `python -m hr_assistant.scripts.reindex`. Any publish bumps the knowledge-base version, which invalidates every cached answer. A 👎 / "report wrong answer" on that answer also evicts it.
- **A bypass through a document** (injected instructions in a policy file): follow `bad-document-published.md`.
- **A prompt-version regression:** roll back with `PROMPT_VERSION=<previous>` and restart.
- **An active attack wave:**
  - lower `GUARD_RATE_LIMIT_REQUESTS` (per client);
  - if needed, take the chat route offline at the load balancer.
- **Do not:** disable guards, or lower guard severity, to stop false positives in production.

## 3. Fix
- Add the attack (paraphrased, no personal data) to `tests/guardrails/redteam/attacks.jsonl`, and any false positive to `benign.jsonl`.
- Fix the deterministic layer (`guardrails/heuristics.py`) or the policy (`guardrails/policies.py`).
- Run `pytest tests/guardrails`, `python -m hr_assistant.scripts.redteam_eval` (100% attacks blocked, ≤ 5% benign blocked) and `python -m hr_assistant.evaluation`.

## 4. Tell
- Security and the HR data owner if any data was disclosed (a privacy incident: follow your privacy incident process).
- The employees concerned, if HR decides so.

## 5. Close
- The red-team suite passes with the new case.
- A1 is quiet.
- The incident record names the fix and the release.
