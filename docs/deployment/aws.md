# Deploying to AWS

Read the [overview](README.md) first.

## You need
- An AWS account, and an identity allowed to manage VPC, ECS, ECR, RDS, ElastiCache, load balancing,
  IAM roles, Secrets Manager, CloudWatch Logs, EventBridge Scheduler, Route 53 (optional) and S3.
- AWS CLI v2, signed in: `aws configure sso` then `aws sso login` (or your usual method). Check with
  `aws sts get-caller-identity`.
- A **domain name** and an **ACM certificate** for it in the same region:
  ```powershell
  aws acm request-certificate --domain-name hr-staging.example.com --validation-method DNS --region ap-southeast-1
  ```
  Add the DNS validation record it shows and wait until the certificate is `ISSUED`.

## Settings
`infra/terraform/aws/envs/<environment>.tfvars`:

| Setting | Meaning |
|---|---|
| `region` | Where everything is created |
| `domain_name`, `certificate_arn` | The public address and its certificate (required) |
| `route53_zone_id` | Set it to have the DNS record created for you |
| `allowed_cidr` | Who may reach the site, for example your office range |
| `min_instances` / `max_instances` | At least 2 |
| `database_instance_class`, `redis_node_type` | Sizes |
| `extra_environment` | Other non-secret settings from `.env.example` |

## Deploy

```powershell
$py = ".venv\Scripts\python.exe"
& $py -m hr_assistant.deploy aws staging check
& $py -m hr_assistant.deploy aws staging up --secrets-file staging.secrets
```

**DNS:** without `route53_zone_id`, create a CNAME from your domain to the load balancer after the `app`
step, then run `smoke`:

```powershell
.venv\Scripts\python.exe -m hr_assistant.deploy aws staging outputs   # see load_balancer_dns
```

If `up` stops at `smoke` because DNS is not ready yet, nothing is lost: run `smoke` again later.

## Releases and rollback
`release` registers a new task definition with your image and lets ECS start a second set of tasks. Traffic
moves only when they are healthy. The tool follows that deployment to its end (allow up to 45 minutes in
production, which bakes for 10), smoke tests the public address and switches back if that fails. Only then
are the retention and administrator jobs moved to the new image. `rollback` returns to the last release that
passed these checks. Settings changed with `infra` take effect at the next `release`.

AWS's documentation is not consistent about the deployment circuit breaker together with blue/green. If
`app` is rejected for that reason, remove the `deployment_circuit_breaker` block: the tool still checks every
deployment and switches back itself.

## Look around
- Logs: CloudWatch group `/ecs/hr-assistant-<environment>`.
- Status: `... aws staging status`.
- The `admin` command runs a one-off task and fails if the task fails.

## Production differences
Two availability zones for the database and Redis, a NAT gateway per zone, 14 days of database backups,
deletion protection on the database and load balancer, and a longer blue/green bake time.
