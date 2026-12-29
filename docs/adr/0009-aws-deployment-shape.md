# ADR-0009 — AWS reference: ECS Fargate + ElastiCache, OIDC-only auth

**Status:** accepted · 2026-12-28 · closes GAP-19

## Context

The repo is named `aws-n8n-agent-mesh` but shipped no AWS artefact. A reference deployment must be
credential-free by construction, cheap to idle, and deployable by a reviewer with an account and no stored keys.

## Options

| Option | Fit |
|---|---|
| **ECS Fargate + ALB + ElastiCache Redis** | Container parity with compose; scale-to-small; no cluster to patch |
| EKS | More surface than this workload needs; control-plane cost |
| Lambda + API Gateway | Cold starts on a 600 ms model call; thread-pool model fights the execution model |
| EC2 + docker compose | Cheapest to reason about, but no managed HA; kept as a documented fallback |

## Decision

Terraform module under `infra/terraform/` with:
- VPC (2 AZs, no NAT gateway by default to keep idle cost near zero), private subnets for ECS + Redis,
  public subnets for the ALB;
- ECS Fargate service running the worker image, secrets injected from SSM/Secrets Manager **by ARN variable**,
  never in state;
- ElastiCache Redis (single node by default, `node_type` variable; `replication_group` path documented);
- ALB with health checks on `/health`, `/metrics` not exposed publicly;
- **GitHub OIDC**: one IAM OIDC provider + a deploy role whose trust policy pins `sub` to
  `repo:<owner>/<repo>:ref:refs/heads/main` and requires `aud = sts.amazonaws.com`. CI assumes it with
  `id-token: write`; there are no static keys anywhere;
- remote state is **not** provisioned here (documented `backend "s3"` block, commented, with a bootstrap note).

## Consequences

- `terraform validate` proves the shape without an account; `plan`/`apply` need one, and are out of scope for CI.
- No NAT gateway means tasks cannot reach the model APIs unless `enable_nat_gateway=true`; the default is
  therefore `true`, with its cost called out in `DEPLOY_AWS.md`.
- Secrets are referenced, never created with values, so `terraform show` is safe to share.
