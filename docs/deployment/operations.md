# Operating a deployment

`<cloud>` is `aws`, `azure` or `gcp`; `<env>` is `staging` or `prod`.

```powershell
$py = ".venv\Scripts\python.exe"
```

## Release and roll back
```powershell
& $py -m hr_assistant.deploy <cloud> <env> build            # image tagged with the current commit
& $py -m hr_assistant.deploy <cloud> <env> release
& $py -m hr_assistant.deploy <cloud> <env> status
& $py -m hr_assistant.deploy <cloud> <env> outputs          # addresses and resource names
& $py -m hr_assistant.deploy <cloud> <env> rollback
```
`rollback` goes to the last release that passed the public checks, never to a failed one.
**Test the rollback once in staging** (do this before production): release twice, run `rollback`, confirm the
older version serves. Database changes are only ever additive tables, so an older version still runs.

## Restore the database (test it)
```powershell
& $py -m hr_assistant.deploy <cloud> staging restore-test
```
Restores into a temporary server, reports success and deletes it. To check the data, restore by hand in the
console instead and query it from inside the network before deleting. For a real recovery: restore to a new
server, update the `DATABASE_URL` secret, and release.

## Qdrant (policy search) backups
Enable cluster backups in the Qdrant Cloud console. Before a risky change, with that environment's
`QDRANT_URL` and `QDRANT_API_KEY` set:
```powershell
& $py -m hr_assistant.scripts.qdrant_snapshot create
& $py -m hr_assistant.scripts.qdrant_snapshot prune --keep 14
```
To restore a snapshot, open the collection's **Snapshots** tab in the Qdrant console and recover from it
(or call the snapshot recovery endpoint of the Qdrant API), then bump the answer cache by publishing or
withdrawing any document. The policies themselves can also be uploaded again from their source files.

## Load test
Against **staging** only; every question costs model usage.
```powershell
uv pip install --python .venv\Scripts\python.exe -r requirements-load.txt
$env:LOAD_ACCOUNTS = "t1@company.com:password,...,t10@company.com:password"   # one per two users
$env:LOAD_ADMIN    = "admin@company.com:password"       # adds cost per question
$env:PYTHONPATH    = "."
& $py -m locust -f tests/load/locustfile.py --host https://hr-staging.example.com --headless --users 20 --spawn-rate 2 --run-time 10m
```
It exits 1 if the objectives are missed: p95 answer ≤ 15 s, p95 cached ≤ 2 s, errors ≤ 1%
(`docs/observability/slo.md`), or if fewer than 30 answers came from the model (`LOAD_MIN_ANSWERS`). Most
questions carry a changing number so the caches cannot answer them. Record the p95 and the cost per question. Create accounts without temporary
passwords first (sign in once and change the password).

## Change a secret
```powershell
& $py -m hr_assistant.deploy <cloud> <env> secrets --secrets-file <env>.secrets
& $py -m hr_assistant.deploy <cloud> <env> release --tag <current tag>   # new instances read it
```
A `release` always creates new instances, also with an unchanged tag.

## Scheduled work
The retention job runs daily at 18:00 UTC. Alert on its failure in your cloud's monitoring.

## When something is wrong

| Symptom | Look at |
|---|---|
| `smoke` says not ready | `/api/ready` names the failing dependency; check that secret and the service's log |
| 400 "Invalid host header" | The address is not the configured one (`domain_name`) |
| Release rolled back | The new instances' logs; run `release` again after fixing |
| Users get refusals | Guard model capacity |
| Everyone signed out | `JWT_SECRET` changed |

Incident runbooks: `docs/runbooks/`.

## Remove an environment
```powershell
& $py -m hr_assistant.deploy <cloud> staging destroy
```
Production has deletion protection and needs `--allow-destroy-prod`; turn protection off deliberately first.
