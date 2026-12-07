# CI/CD with GitHub Actions

| Workflow | Runs | Does |
|---|---|---|
| `.github/workflows/ci.yml` | every pull request and push to `main` | lint, tests (including the offline red-team cases), `bandit`, `pip-audit`, Terraform validate and offline tests for all three clouds, image build and health check |
| `.github/workflows/deploy.yml` | started by hand, with the cloud as input | CI gates → live red team and **evaluation gate** → build, release and smoke test **staging** → **manual approval** → push the same image and release **production** |

A failed release is rolled back by the deployment tool.

## Before pushing this repository anywhere
Rotate every development key and confirm no secret is in the history. Do this before the first push.

## Setup

1. **Deploy staging and production once from your machine** ([overview](README.md)), so the infrastructure,
   secrets and first administrator exist. The pipeline only builds and releases.
2. In GitHub, create the environments **staging** and **production**. On `production`, add **required
   reviewers**: that is the manual approval.
3. In each environment add the variables:

| Variable | Content |
|---|---|
| `TFVARS` | the text of that environment's `.tfvars` file |
| `BACKEND_HCL` | the text of its `.backend.hcl` file |
| AWS: `AWS_ROLE_ARN`, `AWS_REGION` | a role GitHub may assume through OIDC |
| Azure: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | an app registration with a federated credential for the environment |
| Google: `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_SERVICE_ACCOUNT` | workload identity federation |

4. In the **staging** environment add the secrets the evaluation needs: `JINA_API_KEY`, `QDRANT_URL`,
   `QDRANT_API_KEY`, `GROQ_API_KEY`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` and `MESH_API_KEY` if used (choose providers with the `LLM_*_PROVIDER` variables), `GATEWAY_USER_HASH_KEY`,
   `LOGFIRE_TOKEN`. Use test keys and a test knowledge base.
5. No long-lived cloud keys are stored in GitHub: each job signs in with GitHub's OIDC token. Give the
   deploy identity access to the Terraform state, the registry, the service and its jobs, and read and write
   access to the `RELEASE_HISTORY` secret. In addition:
   - AWS: `iam:PassRole` on the task and execution roles (registering task definitions needs it);
   - Google Cloud: **Service Account User** on the runtime service account;
   - Azure: **Key Vault Secrets Officer**.

The evaluation job starts its own Redis. The workflows have not run yet, and the actions are pinned by
version tag, not by commit: pin them by commit before relying on them.

## The evaluation gate
It must exit 0. With the free guard tier it ends "inconclusive" (exit 2) and **blocks the release**, on
purpose. `EVAL_DELAY_SECONDS` and `GUARD_DELAY_SECONDS` (variables) slow it down; a paid tier is the real
fix.
