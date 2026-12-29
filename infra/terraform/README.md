# AWS reference (Terraform)

The same worker container that `docker compose up` runs, deployed the way a
regulated team would want it: private subnets, no long-lived credentials, an
ALB in front, Redis for idempotency leases, and everything tagged.

```
GitHub Actions --OIDC--> deploy role --> ECR image --> ECS service (2 tasks, private subnets)
                                                   \--> ElastiCache Redis
Internet --> ALB :443 --> target group :8000
```

## What it creates

| Area | Resources |
|---|---|
| Network | VPC, 2 public + 2 private subnets, IGW, one NAT gateway, route tables, 3 security groups |
| Compute | ECR repo (immutable tags, scan on push), ECS cluster, task definition, Fargate service, CloudWatch log group |
| Data | ElastiCache `cache.t4g.micro` in the private subnets |
| Ingress | ALB with `/health` checks; HTTPS listener when `certificate_arn` is set, HTTP redirect otherwise |
| Identity | GitHub OIDC provider (optional) + deploy role pinned to one repo and branch |
| Secrets | None created. The task references existing SSM SecureString parameters by ARN |

## What it deliberately does not create

* **Secrets.** Create them yourself and pass ARNs (below). Terraform never sees a value.
* **State storage.** The S3 backend block in `versions.tf` is commented out on purpose: committing a bucket name or account ID is a smell. Bootstrap it once, uncomment, and keep `terraform.tfstate` out of git (already ignored).
* **A domain or certificate.** Pass `certificate_arn` from ACM; without it the ALB forwards plain HTTP for demos.

## Use

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # fill in image, github_repository, ARNs
terraform init            # add -backend=false to verify without state
terraform fmt -check -recursive
terraform validate
terraform plan  -out tfplan
terraform apply tfplan
```

Then point n8n at `terraform output -raw alb_dns_name`, and give the CI
workflow `terraform output -raw deploy_role_arn` as `AWS_DEPLOY_ROLE_ARN`.

Cost and the exact deploy sequence are in [`docs/DEPLOY_AWS.md`](../../docs/DEPLOY_AWS.md).

## Tear down

```bash
terraform destroy
```

The NAT gateway, ALB and ElastiCache node are the recurring charges; all three
go away with the destroy. The ECR repository is destroyed too, so pull anything
you want to keep first.
