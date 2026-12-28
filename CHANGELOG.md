# Changelog

All notable changes to this project. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

Nothing yet.

## [1.0.0] — 2026-12-28

First complete release: rules-first triage worker, five n8n workflows,
reproducible evaluation, observability, and an AWS reference deployment.
Everything the README claims is indexed in [`docs/EVIDENCE.md`](docs/EVIDENCE.md)
with its verification status.

### Added

* **Evaluation rigor.** A seeded generator (`eval/build_fixtures.py`) produces a
  187-case corpus stratified across five sources and five categories, including
  near-duplicates, multilingual subjects and boundary cases. `--check` fails CI
  when the committed corpus drifts; `--freeze` publishes an immutable
  `fixtures_v1.jsonl` with a SHA-256 manifest, and the evaluated corpus hash is
  recorded in `eval/results.json`.
* **Statistical honesty.** Seeded percentile-bootstrap 95 % confidence intervals
  (1 000 resamples) for accuracy and macro F1, plus a regression gate
  (`--baseline` / `--fail-on-regression`) that fails on accuracy loss or p95 drift.
* **Cost and parity documents.** `docs/COST_MODEL.md` (dated price sheet, token
  arithmetic, monthly extrapolation) and `docs/LIVE_PARITY.md` with
  `eval/parity.py` to render live-versus-replay results in a fixed format.
* **Observability.** `src/metrics.py` plus `/metrics`: requests by route and
  outcome, per-stage latency histograms, dedupe outcomes, LLM calls/tokens/cost,
  DLQ depth, degraded counter and injection signals — with trace ids shared by
  responses, logs and metrics. A generated Grafana dashboard (11 panels),
  Prometheus scrape config and file-based provisioning behind
  `docker compose --profile observability`.
* **Load testing.** `eval/load_test.py` drives real HTTP with Locust at
  1/10/50/100 clients, records p50/p95/p99, throughput, failure rate and
  model-avoidance, and refuses to exit 0 when requests fail.
  `eval/load_results.json` is committed; `docs/assets/latency_under_load.png`
  renders it.
* **`WORKER_THREADS`** (default 80): an explicit AnyIO threadpool ceiling,
  applied in the API lifespan. The load test showed the previous implicit
  default (40) queueing requests behind blocking provider calls — p95 1 200 ms
  at 100 clients — and the explicit value brought the same scenario to p95
  840 ms at 224 req/s (ADR-0005).
* **AWS reference** (`infra/terraform/`): VPC with private subnets, ALB,
  ECS Fargate service, ElastiCache Redis, ECR, SSM-referenced secrets, and a
  GitHub OIDC deploy role pinned to one repository and branch. `.github/workflows/deploy.yml`
  builds, pushes a digest-pinned image and waits for service stability.
* **n8n error handler** (`workflows/05_error_handler.json`): redacts execution
  data (tokens, e-mail addresses, long identifiers), alerts an optional webhook,
  and dead-letters the redacted record.
* **Contributor tooling**: `Makefile` (`make ci`, `make eval`, `make charts`,
  `make image`, `make terraform-fmt`), `.pre-commit-config.yaml`, and
  `CONTRIBUTING.md` with the verification rules this repo holds itself to.

### Changed

* Reliability: Redis-backed idempotency with leases, `503 dedupe_unavailable`,
  a bounded-retry dead-letter queue with a replay CLI, and degraded-but-alive
  boot behaviour.
* Security: secrets redaction before inference, an injection-signal header on
  every response, a hardened non-root container image, and a four-job CI
  pipeline including `gitleaks` over full history and `pip-audit --strict`.
* Charts are regenerated from committed JSON only; every chart states its
  method and sample size in the footer, and simulated latency is labelled rather
  than drawn as if it were measured.
* Test suite grew from 200 to 336 tests at 94 % coverage; the coverage gate
  moved from 85 % to 90 %.

### Fixed

* **The container image was unbuildable in practice**: `prometheus-client` and
  `anyio` were dev-only dependencies, so `import src.api` failed inside the
  image. Both are now runtime dependencies, and `tests/test_packaging.py` derives
  the requirement from the AST of `src/*.py`.
* **The v1 contract fixture was never committed**: a `data/` ignore rule
  swallowed `tests/data/`, so three compatibility tests passed only in a
  developer checkout. The rule is anchored to `/data/` and the fixture is in git.
* **Redis restart-looped under a hardened compose profile**: the current
  `redis:7.4-alpine` entrypoint needs `SETUID`/`SETGID` to drop privileges, so
  `cap_drop: ALL` made it exit 127. Those two capabilities are now the only ones
  it has.
* **`security` job could not scan pull requests**: `gitleaks-action` needs
  `pull-requests: read` to resolve a PR's commit range, so it failed in seconds
  on every PR while passing on push.
* The concurrency test asserted one particular race outcome instead of the
  contract; it now pins the contract (one model call, one non-duplicate 200,
  cache hits marked duplicate, everything else 409).
* Duplicate suppression under concurrent delivery no longer depends on a
  read-then-write race.
* Schema-repair failures terminate immediately instead of being retried into a
  second model call.
* The load-test artefact no longer records a misleading replay latency when the
  harness and the worker disagree about `REPLAY_LATENCY_MS`; both are now
  printed in the chart footer.

### Security

* 26-case prompt-injection corpus, 0.0 % attack success, enforced in CI.
* No credentials, tokens, personal data, account IDs or committed state
  anywhere in the tree or its history.

### Known limitations

* Every headline quality number is **replay**, i.e. a deterministic stand-in;
  live-model accuracy has not been measured (no provider key in the build
  environment).
* Provider latency and cost are **modelled** from a stated price sheet.
* The AWS reference has **never been applied**; only `fmt`/`validate` and static
  structural tests have run.
* The dead-letter file lives on an ephemeral ECS volume in the AWS reference;
  durable storage (EFS or SQS) is documented, not implemented.
