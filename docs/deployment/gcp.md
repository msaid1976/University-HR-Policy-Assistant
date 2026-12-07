# Deploying to Google Cloud

Read the [overview](README.md) first.

## You need
- A project with **billing enabled**, where your account is Owner (or has the matching admin roles).
- Google Cloud CLI, signed in for both the CLI and Terraform:
  ```powershell
  gcloud auth login
  gcloud auth application-default login
  gcloud config set project <project-id>
  gcloud services enable serviceusage.googleapis.com cloudresourcemanager.googleapis.com
  ```
  Terraform enables the other APIs it needs. The first run can fail while they activate: run it again.

## Settings
`infra/terraform/gcp/envs/<environment>.tfvars`:

| Setting | Meaning |
|---|---|
| `project_id`, `region` | Where everything is created |
| `domain_name` | Optional; empty uses the `run.app` address, which has HTTPS already |
| `public_access` | `true` lets browsers reach the service (the app signs users in) |
| `database_tier`, `redis_memory_gb` | Sizes |
| `min_instances` / `max_instances` | At least 2 |
| `extra_environment` | Other non-secret settings from `.env.example` |

An organisation policy may forbid public services; then set `public_access = false` and put your own
authenticated front end or load balancer in front.

## Deploy

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m hr_assistant.deploy gcp staging check
& $py -m hr_assistant.deploy gcp staging up --secrets-file staging.secrets
```

## Custom domain
Map the domain to the service with a Cloud Run domain mapping, set `domain_name`, run `infra` and then
`release`.

Behind your own **global load balancer** instead, also set
`ingress = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"` and `trusted_proxy_hops = 2` (the balancer adds a second
address to `X-Forwarded-For`; without this every user appears to come from the balancer and they share one
sign-in limit). Terraform refuses two hops while the `run.app` address is still public, because callers could
forge their address through it.
In this setup `release` cannot test the new revision on its `run.app` address first: it moves traffic,
tests the public address and rolls back if that fails.

## Releases and rollback
`release` pins traffic to the running revision, deploys the new one with `--no-traffic` and a `candidate`
tag, tests the tagged address, moves all traffic and tests the public address; any failure leaves or returns
traffic on the old revision. `rollback` routes to the previous revision.

## Look around
- Logs: Cloud Logging, resource "Cloud Run Revision".
- Cloud SQL has no public address; backups and point-in-time recovery are on.

## A limitation to decide on
Redis is reachable only inside the VPC and needs a password, but traffic to it is **not encrypted**:
Memorystore's in-transit encryption uses Google's own certificate authority, which the app's Redis settings
do not load yet. If your policy requires encryption inside the network, add that before production.
