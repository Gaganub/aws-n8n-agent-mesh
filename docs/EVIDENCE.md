# Evidence

Every claim in this repository, with the command that produces it and an honest
status. The point of this file is to make it obvious which numbers were measured
here, which are modelled, and which have never been executed at all.

Status vocabulary:

| Status | Meaning |
|---|---|
| **verified locally** | Ran in this workspace; the command is below and the artefact is committed |
| **verified in CI** | Cannot run here (no docker, no cloud, no terraform binary), so it runs in CI; the run is green |
| **never run** | No execution has happened. Do not quote it as if it had |
| **modelled** | Derived from a stated assumption, not measured |

Environment of the local runs: 2 vCPU Linux container, Python 3.11.2, no Docker
daemon, no AWS account, no n8n instance, no `terraform` binary, no `gitleaks`
binary.

---

## 1. Correctness and quality

### 1.1 Test suite — verified locally

```bash
.venv/bin/python -m pytest --cov=src --cov-report=term
```

**336 passed, 1 skipped, 94 % statement+branch coverage** (1 714 statements, 85
missed; 374 branches, 45 partial). The skip is the workflow error-handler's
"calls the worker" case, which is deliberately inapplicable. The console quote
in `README.md` is regenerated from this command, not hand-typed.

| Area | File | What it proves |
|---|---|---|
| Contracts + repair ladder | `tests/test_compat.py`, `tests/test_sanitization.py` | malformed model output cannot pass as valid |
| Rules, abstention, idempotency | `tests/test_properties.py`, `tests/test_reliability.py` | property-based invariants over generated events |
| API status codes, degraded boot | `tests/test_reliability.py` | 409/422/503 semantics, no 500s |
| DLQ + CLI | `tests/test_dlq_cli.py` | bounded retries, JSONL round-trip, replay filters |
| Injection defence | `tests/test_security.py` | 26 adversarial cases, sanitiser and prompt-header behaviour |
| Observability | `tests/test_observability.py` | series exist, `/metrics` gating, trace resolution, dashboard/provisioning validity |
| Eval harness | `tests/test_eval_harness.py` | corpus shape, generator determinism, bootstrap CI, regression gate |
| Workflow JSONs | `tests/test_workflows.py` | structure, graph integrity, DLQ branch, redaction ordering, env-var documentation |
| Infrastructure | `tests/test_infra.py` | HCL parses; private subnets, read-only rootfs, OIDC pinning, no account IDs |

### 1.2 Lint and types — verified locally

```bash
.venv/bin/ruff check .        # All checks passed
.venv/bin/mypy src/ eval/     # Success: no issues found in 17 source files
```

`mypy` is strict on `src/`; `eval/` is checked with the same config minus
untyped third-party stubs (`locust`, `gevent` carry inline ignores naming the
exact error code).

---

## 2. Evaluation (replay mode)

```bash
.venv/bin/python eval/build_fixtures.py --check   # 187 cases, frozen v1 snapshot intact
.venv/bin/python eval/run_eval.py --baseline eval/results.json --fail-on-regression
```

Committed output: `eval/results.json` (mode `replay`, corpus
`sha256 decde5d81391…`, 187 cases).

| Metric | Value | Status |
|---|---|---|
| Accuracy | **99.5 %** (186/187) | verified locally (replay) |
| Macro F1 | **0.995** | verified locally |
| 95 % bootstrap CI (1 000 resamples, seed 20261228) | accuracy **97.9–100 %**, F1 **0.980–1.000** | verified locally |
| Rule share | 99 rule / 83 llm = **52.9 %** | verified locally |
| Dedupe correctness | **187/187** duplicates suppressed | verified locally |
| Prefilter latency | p50 **0.23 ms**, p95 **0.38 ms** | verified locally (real timing) |
| LLM latency | p50 **679 ms**, p95 **1 645 ms** | **modelled** — seeded lognormal (p50 620 ms), no network |
| Cost per 1 000 events | **$0.0392 gated vs $0.0872 raw** (55.0 % saved) | **modelled** — price sheet + ~4 chars/token |
| Schema probe | 6 accepted, 4 repaired, 5 rejected = 11/11 expected | verified locally |
| Adversarial corpus | 26 cases, **0.0 % attack success** | verified locally |
| Regression gate | accuracy Δ 0.0000, p95 drift 0.00 % | verified locally |

The single error is stable and documented: `luma-event-cancelled` is labelled
`ignore` but the replay stand-in answers `event_invite`, because it keys on the
word "Meetup" and has no cancellation semantics. It is left in place rather than
tuned away — a 100 % replay score would say more about the fixture author than
about the system.

### 2.1 What these numbers are not

* They are **replay** numbers. `ReplayProvider` is a deterministic stand-in; it
  validates the wiring, the gate, the contracts and the cost arithmetic, not
  model quality.
* LLM latency and cost are **modelled**, and labelled as such in the chart, in
  `results.json` (`latency_profile`, `costs.price_sheet`) and here.
* **Live-model accuracy has never been measured** in this workspace: no
  provider key exists here. `docs/LIVE_PARITY.md` fixes the report format and
  `eval/parity.py` produces it; running it needs a key.
  Status: **not run**.

---

## 3. Performance under concurrency

```bash
# terminal 1
REPLAY_LATENCY_MS=600 WORKER_THREADS=80 LLM_MODE=replay \
  .venv/bin/uvicorn src.api:app --host 0.0.0.0 --port 8000
# terminal 2
REPLAY_LATENCY_MS=600 WORKER_THREADS=80 \
  .venv/bin/python eval/load_test.py --clients 1,10,50,100 --duration 10
```

Committed output: `eval/load_results.json`; chart:
`docs/assets/latency_under_load.png`.

| Clients | Throughput | p50 | p95 | p99 | Failures | Model calls avoided |
|---|---|---|---|---|---|---|
| 1 | 2.9 req/s | 4 ms | 600 ms | 600 ms | 0 | 55 % |
| 10 | 27.4 req/s | 600 ms | 600 ms | 620 ms | 0 | 49 % |
| 50 | 139.5 req/s | 31 ms | 610 ms | 670 ms | 0 | 52 % |
| 100 | **224.0 req/s** | **380 ms** | **840 ms** | 890 ms | **0** | 50 % |

**The interesting result is a bug the load test found.** With the AnyIO default
of 40 thread tokens, 100 clients queued behind blocking provider calls: p95
**1 200 ms** at 132 req/s. Making the ceiling explicit (`WORKER_THREADS`,
default 80) moved the same scenario to p95 **840 ms** at **224 req/s**. ADR-0005
records the before/after and `src/api.py` applies the setting in the lifespan.

Honest caveats: single host, synthetic mix where half of the events resolve
without a model call, and a 600 ms stand-in for provider latency. p50 at low
concurrency swings run to run because the rule share varies (4 ms vs 600 ms at
10 clients) — p95 and throughput are the stable numbers, and the chart reports
those.

---

## 4. Observability

| Claim | Evidence | Status |
|---|---|---|
| `/metrics` exposes documented series | `src/metrics.py`, asserted by `tests/test_observability.py` | verified locally |
| Metrics are off when `METRICS_ENABLED=false` | 404 test in the same file | verified locally |
| The committed dashboard is generated, not hand-edited | `observability/build_dashboard.py` rewrites `grafana/dashboards/triage.json`; a test parses the JSON and checks panel targets | verified locally |
| Prometheus scrapes `worker:8000/metrics` | `observability/prometheus.yml`, asserted by test | verified locally |
| Grafana is provisioned from files (anonymous viewer, admin password from env) | `observability/grafana/provisioning/` | verified locally (files); **compose profile boot is verified in CI** |
| Trace ids correlate API responses, logs and metrics | `tests/test_observability.py` resolves a `trace_id` end to end | verified locally |

There is no screenshot of a running Grafana dashboards page, because no Docker
daemon exists here. The dashboard JSON is validated structurally; the visual is
left to whoever runs `docker compose --profile observability up`.

---

## 5. Containers and the local stack — verified in CI

`.github/workflows/ci.yml` job `compose` (green on the pull request for this
branch):

* builds the image with a digest-pinned base (`--build-arg PYTHON_IMAGE=…@sha256:…`);
* asserts the runtime uid is **10001** and that the image imports cleanly under
  `--read-only --tmpfs /tmp`;
* boots `redis + worker` from `.env.example` alone, waits on `/health`, posts a
  triage request, reads `/metrics`;
* boots the full stack including n8n, waits on `:5678/healthz`, then tears down.

**None of this can run in this workspace** (no Docker daemon), so CI is the only
place the image is built and the stack is booted. That job earned its keep on the
first real run — it found three defects that every local test had passed over:

1. the image could not `import src.api`, because `prometheus_client` and `anyio`
   were declared only in `requirements-dev.txt`. Fixed, and `tests/test_packaging.py`
   now fails locally for that whole class of bug.
2. the v1 contract fixture was silently ignored by git (`tests/data/` matched the
   `data/` rule), so three compat tests failed only in a clean checkout. Fixed.
3. `redis:7.4-alpine` restart-looped with `setpriv: setresuid failed` under
   `cap_drop: ALL`; the entrypoint needs `SETUID`/`SETGID` to drop privileges. Fixed.

A green run in the Actions tab is the evidence. Locally, only the files and the
static tests can be checked.

---

## 6. Security

| Claim | Mechanism | Status |
|---|---|---|
| No secrets, keys or private keys in history | `gitleaks` over full history, plus `tests/test_sanitization.py` scanning the working tree **and** `git log -p` | verified in CI (gitleaks binary absent here); sanitisation test verified locally |
| No non-reserved e-mail domains or real orgs | same test | verified locally |
| No AWS account ids | `tests/test_sanitization.py` + `tests/test_infra.py` | verified locally |
| Secrets only referenced by ARN in AWS | Terraform `valueFrom` + `tests/test_infra.py` | verified locally (static) |
| Dependencies free of known CVEs | `pip-audit --strict` in CI | verified in CI |
| Injection attempts fail | 26-case adversarial corpus, 0.0 % success | verified locally |

`docs/AUDIT.md` holds the original audit and the ADRs holding each decision.

---

## 7. AWS reference — never applied

| Claim | Evidence | Status |
|---|---|---|
| HCL parses | `tests/test_infra.py` parses every `.tf` with `python-hcl2` | verified locally |
| Format and provider schema are valid | `terraform fmt -check` + `init -backend=false` + `validate` in CI job `terraform` | **verified in CI** (green: fmt, init and validate all pass) |
| Security shape (private subnets, no public IPs, ALB-only ingress, read-only rootfs, capability drop, OIDC aud+sub pinning) | `tests/test_infra.py` | verified locally (static) |
| The stack deploys | — | **never run**; no AWS account was touched |

Nothing in `infra/` has ever been applied. `docs/DEPLOY_AWS.md` documents the
sequence, the cost model and this limitation in its last section.

---

## 8. n8n workflows

| Claim | Evidence | Status |
|---|---|---|
| Five workflows are valid JSON with intact graphs | `tests/test_workflows.py` (44 cases) | verified locally |
| No embedded credentials; every `$env.*` is documented | same | verified locally |
| Every failure branch reaches the DLQ | same | verified locally |
| The error handler redacts before any egress | same | verified locally |
| n8n actually imports and executes them | compose smoke test boots n8n and imports via the profile in CI | **verified in CI, and partial**: the smoke test proves the stack starts, not that each workflow's IMAP/GitHub credentials work — those are yours to attach |

---

## 9. Reproduce everything here

```bash
make install          # venv + dev deps
make ci               # ruff + mypy(src, eval) + fixtures check + coverage gate
make eval             # replay eval against the committed baseline, fails on regression
make charts           # rewrite all four PNGs from results.json + load_results.json
make load             # needs a worker on :8000 (see §3)
```

There is no `make` target that claims to deploy anything, on purpose.
