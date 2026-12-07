# Deploying the HR Policy Assistant

One tool deploys to **AWS**, **Microsoft Azure** or **Google Cloud**, each with a `staging` and a `prod`
environment:

```powershell
.venv\Scripts\python.exe -m hr_assistant.deploy <aws|azure|gcp> <staging|prod> <command>
```

Guides: [AWS](aws.md) · [Azure](azure.md) · [Google Cloud](gcp.md) · [CI/CD](ci-cd.md) ·
[Operations](operations.md)

> **Status:** the Terraform and the tool are validated and tested offline. They have **not** yet been run
> against a real cloud account. Deploy staging first and expect to adjust permissions or quotas.
> Creating these resources **costs money** from the moment they exist.

## What gets created

| Part | AWS | Azure | Google Cloud |
|---|---|---|---|
| App (2 or more copies, HTTPS) | ECS Fargate behind a load balancer | Container Apps | Cloud Run |
| Release method | Blue/green, ECS circuit breaker | New revision without traffic, then switch | New revision without traffic, then switch |
| Database with backups | RDS PostgreSQL 16 | PostgreSQL Flexible Server 16 | Cloud SQL PostgreSQL 16 |
| Cache, quotas, locks | ElastiCache Redis (TLS) | Azure Managed Redis (TLS) | Memorystore Redis (private) |
| Secrets | Secrets Manager | Key Vault | Secret Manager |
| Images | ECR | Container Registry | Artifact Registry |
| Daily retention job | EventBridge Scheduler | Container Apps job | Cloud Scheduler |

The vector database stays **Qdrant Cloud**, and the models stay with Groq, Cloudflare Workers AI and Jina.

## Before the first deployment

1. **Rotate the development keys** and create separate ones for staging and production
   (`docs/production-readiness.md`). Use a **different Qdrant cluster or collection** per environment.
2. **Get enough guard-model capacity.** The free Groq tier cannot serve real use.
3. Complete a privacy impact assessment before any real employee data.
4. Install: [Terraform](https://developer.hashicorp.com/terraform/install) 1.9 or newer, Docker, Git,
   this project's virtual environment, and the CLI of your cloud.

## First deployment

Copy the settings file and edit it (it holds no secrets and is not committed):

```powershell
copy infra\terraform\aws\envs\staging.tfvars.example infra\terraform\aws\envs\staging.tfvars
```

Create a **secrets file** outside the repository, or named `*.secrets` (git ignores it):

```text
JINA_API_KEY=...
QDRANT_URL=https://...
QDRANT_API_KEY=...
GROQ_API_KEY=...
LOGFIRE_TOKEN=...
BOOTSTRAP_ADMIN_EMAIL=you@company.com
BOOTSTRAP_ADMIN_PASSWORD=at least 12 characters, without your email name
```

The database, Redis, session-signing and hashing secrets are generated for you. Only the main provider's key
(`GROQ_API_KEY`) is asked for. To add a backup or another provider, list its key names in `external_secrets`
and choose it in `extra_environment` in the settings file (the example files show how), then add the values to
the secrets file.

Then either run everything, with a question before each change:

```powershell
.venv\Scripts\python.exe -m hr_assistant.deploy aws staging up --secrets-file staging.secrets
```

or step by step:

| Step | Command | What it does |
|---|---|---|
| 1 | `check` | Tools installed, signed in, settings filled in |
| 2 | `bootstrap` | Private, versioned storage for Terraform state |
| 3 | `init` | Prepares Terraform and selects the workspace |
| 4 | `infra` | Network, database, cache, registry, secret store (shows the plan first) |
| 5 | `secrets --secrets-file staging.secrets` | Writes the secret values. Delete the file afterwards |
| 6 | `build` | Builds the image from the current commit (which must have no uncommitted changes, unless you give `--tag`) and pushes it. A tag already in the registry is kept |
| 7 | `app` | Creates the service and the jobs |
| 8 | `admin` | Creates the first administrator |
| 9 | `smoke` | Checks the public address |

Add `--dry-run` to any command to see what it would run, without touching anything.

## After it is up

1. Open `https://<your address>/admin/login`, sign in with the bootstrap email and password, and choose
   your own password.
2. Under **Documents**, upload the policies and approve them under **Reviews**.
3. Under **Users**, create accounts and set roles and attributes.
4. Run the load test and the restore test ([Operations](operations.md)).

## Safety rules the tool enforces

- Every change shows a plan or the action and asks first. In **production** you type `prod`.
- Each environment has its own Terraform working directory and workspace, and a command refuses to run if
  the state it reads belongs to the other environment.
- A release counts as good only after it passes the public checks. `rollback` goes only to such a release
  (the history is kept in the secret store as `RELEASE_HISTORY`).
- Terraform applies exactly the plan you saw.
- `infra` never removes a running service.
- Secret values never appear on a command line or in the output.
- The smoke test fails a deployment that answers anonymous chat, accepts `admin`/`admin` or shows the API
  documentation.
- `destroy` of production needs `--allow-destroy-prod` and a typed confirmation.

Terraform state contains the generated passwords: keep access to the state storage restricted.
