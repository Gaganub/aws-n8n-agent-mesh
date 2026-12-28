# Deploying to AWS

The repository ships a Terraform reference (`infra/terraform/`) that runs the
same `worker` image as `docker compose up`, on ECS Fargate, behind an ALB, with
Redis in Amazon ElastiCache. This document is the operator's walkthrough: what
gets created, what it costs, how to roll out an image, and how to look at the
thing once it is live.

> **Scope.** This is a reference, not a managed product. It targets one region,
> one environment and a single NAT gateway. Everything is parameterised, but the
> defaults optimise for "cheap enough to leave running for a week while you
> evaluate it".

## 1. What maps to what

```mermaid
flowchart LR
  subgraph compose["docker compose (local)"]
    W1[worker :8000]
    R1[redis :6379]
    N1[n8n :5678]
    P1[prometheus]
    G1[grafana]
  end
  subgraph aws["AWS reference (Terraform)"]
    ALB[ALB :443] --> SVC[ECS Fargate service<br/>2 x worker task]
    SVC --> EC2R[(ElastiCache Redis)]
    SVC --> CW[CloudWatch Logs]
    SVC --> NAT[NAT gateway]
    NAT --> GEM[Gemini / OpenAI APIs]
    N8N[n8n on EC2 or your laptop] --> ALB
    OIDC[GitHub Actions OIDC] --> ROLE[deploy role] --> ECR[(ECR image)]
    ECR --> SVC
  end
```

| Compose service | AWS equivalent | Notes |
|---|---|---|
| `worker` | ECS Fargate service | 2 tasks by default, private subnets, read-only rootfs, non-root uid 10001 |
| `redis` | ElastiCache Redis 7.1 (`cache.t4g.micro`) | single node; the worker degrades to its in-memory fallback if it disappears |
| `n8n` | **not created** | n8n stays where your team already runs it; point it at the ALB DNS name |
| `prometheus` | Amazon Managed Service for Prometheus, or self-hosted | scrape config is the same `worker:8000/metrics` (target becomes the task's IP or a Cloud Map name) |
| `grafana` | Amazon Managed Grafana | import `observability/grafana/dashboards/triage.json` unchanged |
| `.env` | SSM Parameter Store + task environment | secrets are `valueFrom` ARNs; nothing secret is in the task definition or state |

## 2. Prerequisites

* An AWS account with permission to create VPC/ECS/ElastiCache/IAM resources.
* Terraform ≥ 1.6 and the AWS provider `~> 5.0` (pinned in `versions.tf`).
* Docker for building the image, or CI doing it for you.
* A GitHub repository you control, for the OIDC trust policy.

No static AWS credentials are needed anywhere: the deploy role is assumed through
GitHub's OIDC provider.

## 3. Bootstrap (one time)

### 3.1 State bucket

State is deliberately not configured in the committed HCL — a bucket name is
infrastructure, not source. Create one and uncomment the backend block:

```bash
aws s3api create-bucket --bucket "$(whoami)-agent-mesh-tfstate" --region eu-west-1 \
  --create-bucket-configuration LocationConstraint=eu-west-1
aws s3api put-bucket-versioning --bucket "$(whoami)-agent-mesh-tfstate" --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$(whoami)-agent-mesh-tfstate" \
  --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
```

Then edit `infra/terraform/versions.tf`, uncomment the `backend "s3"` block, and
fill in the bucket. `terraform.tfstate*` and `.terraform/` are already ignored.

### 3.2 Secrets in SSM

Values never touch Terraform, git, or a chat window:

```bash
aws ssm put-parameter --name /agent-mesh/gemini-api-key \
  --type SecureString --value "$(read -rsp 'Gemini key: ' k; echo "$k")"
aws ssm put-parameter --name /agent-mesh/ops-api-token \
  --type SecureString --value "$(openssl rand -hex 32)"
# Copy the ARNs into terraform.tfvars:
aws ssm get-parameters --names /agent-mesh/gemini-api-key /agent-mesh/ops-api-token \
  --with-decryption --query 'Parameters[].ARN' --output text
```

`OPS_API_TOKEN` protects `/v1/dlq*`. If you leave its ARN empty the API is still
protected by `AUTH_MODE`, but for anything reachable from the internet set it.

### 3.3 Image

`image` has no default on purpose. Build once locally, or let the deploy
workflow push it:

```bash
terraform -chdir=infra/terraform output -raw ecr_repository_url   # after first apply
```

Chicken-and-egg: for the very first apply, set `image` to any public placeholder
(e.g. `public.ecr.aws/nginx/nginx:stable`) so ECS succeeds, then deploy the real
image through the workflow, which registers a new task definition revision.

## 4. Apply

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
# edit: image, github_repository, parameter ARNs, certificate_arn (optional)
terraform init
terraform fmt -check -recursive
terraform validate
terraform plan -out tfplan
terraform apply tfplan
terraform output
```

`terraform validate` (with `init -backend=false`) and `fmt -check` also run in CI
on every push, so a malformed change is caught before it reaches an account.

Outputs you will need:

| Output | Used for |
|---|---|
| `alb_dns_name` | `N8N_WORKER_BASE_URL` in n8n |
| `deploy_role_arn` | GitHub secret `AWS_DEPLOY_ROLE_ARN` |
| `ecr_repository_url` | repository variable `ECR_REPOSITORY` |
| `ecs_cluster_name`, `task_definition_family` | variables `ECS_CLUSTER`, `TASK_FAMILY` |

Set the repository variables once:

```bash
gh variable set AWS_REGION --body eu-west-1
gh variable set ECR_REPOSITORY --body "$(terraform -chdir=infra/terraform output -raw ecr_repository_url)"
gh variable set ECS_CLUSTER --body "$(terraform -chdir=infra/terraform output -raw ecs_cluster_name)"
gh variable set ECS_SERVICE --body agent-mesh-dev-worker
gh variable set TASK_FAMILY --body "$(terraform -chdir=infra/terraform output -raw task_definition_family)"
gh variable set PUBLIC_BASE_URL --body "https://$(terraform -chdir=infra/terraform output -raw alb_dns_name)"
gh secret set AWS_DEPLOY_ROLE_ARN --body "$(terraform -chdir=infra/terraform output -raw deploy_role_arn)"
```

The deploy workflow refuses to run while those are missing, with a message
saying which ones.

## 5. Roll out a change

```bash
gh workflow run deploy.yml -f environment=production
```

Steps: OIDC → ECR login → build with the digest-pinned base → push by commit SHA
→ resolve the pushed digest → render the task definition with that digest (tag
immutability plus digest pinning means a rolled-back task always runs the exact
image it ran before) → `update-service` → wait for stability → smoke test
`/health` and `/metrics`.

A failed deployment rolls back automatically: the service has
`deployment_circuit_breaker { rollback = true }`.

## 6. Operating it

**Health.** `GET /health` returns `ok` or `degraded` (`redis: false`,
`llm: replay`). The target group checks it every 15 s.

**Metrics.** `/metrics` is Prometheus text format, exposed only inside the VPC
(the security group allows port 8000 from the ALB only; scrapers must sit in the
same VPC). Series are documented in `observability/prometheus.yml` and the
dashboard is `observability/grafana/dashboards/triage.json`.

**Logs.** CloudWatch group `/ecs/<project>-<env>-worker`, 14-day retention.
Each line is JSON with `trace_id`; a single request can be followed with:

```
fields @timestamp, message, trace_id, stage, outcome
| filter trace_id = "3f8a1c0d9b2e4f57"
| sort @timestamp asc
```

**Dead letters.** The container writes `/data/dlq.jsonl` on an ephemeral ECS
volume, so entries survive a task restart but **not** a task replacement. Read
them through a one-off task or `aws ecs execute-command`; for anything durable,
mount EFS at `/data` (the mount point already exists) or ship entries to SQS.
This is the one place where the reference is weaker than the compose stack,
where `/data` is a named volume.

**Scaling.** `desired_count` and the target-tracking policy are intentionally
manual here. The measured ceiling is in ADR-0005: with `WORKER_THREADS=80` one
task sustained 100 concurrent clients at p95 820 ms on 2 vCPU. Add a target
tracking policy on `ALBRequestCountPerTarget` before raising `task_cpu`, and
remember each task holds its own threadpool budget.

**Disaster recovery.** Tasks are stateless; Redis holds idempotency leases whose
loss is safe (clients retry, dedupe degrades for the TTL window). RPO is
therefore "the last CloudWatch log flush", RTO is "one task definition revision".

## 7. Cost

Approximate on-demand list prices in `eu-west-1`, 730 hours/month. Treat them as
ballpark: check the AWS pricing calculator for your region before committing
budget.

| Item | Quantity | Approx. monthly |
|---|---|---|
| Fargate `1 vCPU / 2 GB` | 2 tasks | **$72** ($0.04048/vCPU-h + $0.004445/GB-h) |
| Application Load Balancer | 1 | **$16** + ~$5–15 LCU |
| NAT gateway | 1 | **$33** + $0.045/GB processed |
| ElastiCache `cache.t4g.micro` | 1 node | **$10–13** |
| ECR storage + scans | ~250 MB image | < **$1** |
| CloudWatch Logs | ~2 GB/month, 14-day retention | **$1–2** |
| Data transfer out | 10 GB/month | **$1** |
| **Total, demo** | | **≈ $140–155/month** |

Levers that do not change the architecture:

* **Fargate Spot** for the service (`capacity_provider_strategy`) — ~70 % off the compute line, at the cost of restarts.
* **`desired_count = 1`** while evaluating — saves $36.
* **`enable_nat_gateway = false`** only if you add VPC endpoints for ECR, CloudWatch Logs, SSM and the model APIs; otherwise tasks cannot reach the providers.
* **`az_count = 1`** is possible but removes ALB and ElastiCache HA guarantees; the defaults keep 2.

`terraform destroy` removes the NAT gateway, ALB and ElastiCache node, which are
the recurring charges.

## 8. Tear down

```bash
cd infra/terraform
terraform destroy
```

ECR is destroyed too — export any image you need first. Empty the state bucket
manually if you created it in §3.1.

## 9. What has and has not been executed

* `terraform fmt -check`, `init -backend=false` and `validate` run in CI
  (`.github/workflows/ci.yml`, job `terraform`).
* `tests/test_infra.py` parses every `.tf` file as HCL2 and asserts the security
  invariants (private subnets, no public IP on tasks, ALB-only ingress to 8000,
  read-only rootfs, capability drop, OIDC audience + repository pinning, no
  account IDs, no committed state).
* **No `terraform apply` has been run against a real account** as part of this
  work, and no AWS resource exists. See `docs/EVIDENCE.md` for the exact status
  of every claim in this repository.
