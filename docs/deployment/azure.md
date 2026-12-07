# Deploying to Azure

Read the [overview](README.md) first.

## You need
- A subscription where your account is **Owner**, or Contributor plus **User Access Administrator** (the
  Terraform assigns roles).
- Azure CLI, signed in: `az login`, then `az account set --subscription <id>`.
- The resource providers registered (once per subscription):
  ```powershell
  foreach ($p in "Microsoft.App","Microsoft.ContainerRegistry","Microsoft.DBforPostgreSQL","Microsoft.Cache","Microsoft.KeyVault","Microsoft.Network","Microsoft.OperationalInsights","Microsoft.ManagedIdentity","Microsoft.Storage") { az provider register --namespace $p }
  az extension add --name containerapp --upgrade
  ```

## Settings
`infra/terraform/azure/envs/<environment>.tfvars`:

| Setting | Meaning |
|---|---|
| `subscription_id`, `location` | Where everything is created |
| `domain_name` | Optional custom domain; empty uses the Container Apps address, which has HTTPS already |
| `database_sku` | Production needs a General Purpose size for zone redundancy |
| `redis_sku` | Azure Managed Redis size |
| `min_instances` / `max_instances` | At least 2 |
| `extra_environment` | Other non-secret settings from `.env.example` |

Check that your region offers Azure Managed Redis and Container Apps.

## Deploy

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m hr_assistant.deploy azure staging check
& $py -m hr_assistant.deploy azure staging up --secrets-file staging.secrets
```

- New role assignments can take a few minutes to apply. If `secrets` or `app` fails with a permission
  error right after `infra`, wait and run that step again.
- `admin` starts a job and waits for it to succeed.
- The app address: `... -m hr_assistant.deploy azure staging outputs` (`app_url`).

## Custom domain
Bind it to the container app first (`az containerapp hostname add` and
`az containerapp hostname bind --validation-method CNAME`, which also issues a managed certificate), then set
`domain_name` and run `infra` followed by `release`. The app only answers to the address it is configured
for.

## Releases and rollback
`release` pins traffic to the running revision, creates a new revision with no traffic, tests it on its own
address, moves all traffic to it and tests the public address; any failure leaves or returns traffic on the
old revision and deactivates the failed one. After success older revisions are deactivated (active revisions
cost money). `rollback` reactivates the last revision that passed these checks and routes to it.

## Look around
- Logs: the Log Analytics workspace `log-hr-assistant-<environment>`.
- The database and Redis have no public access.
- Key Vault names the secrets with dashes (`jina-api-key`).
