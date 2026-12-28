# Repository audit — pre-hardening baseline

**Audited commit:** `4367a25` · **Date:** 2026-12-28 · **Auditor:** engineering agent
**Method:** read every file in `src/`, `eval/`, `tests/`, `workflows/`, plus compose/Dockerfile/pyproject/CI;
ran the full suite, `ruff`, and the replay eval; then wrote targeted reproductions for each suspected defect.
Nothing below is speculative — every "evidence" block is real output from this checkout.

## Baseline measurements

```
$ ruff check .                       -> All checks passed!
$ pytest                             -> 200 passed, 1 warning in 3.40s
$ python eval/run_eval.py --mode replay
  accuracy 96.7%  macro F1 0.969 | rule=18 llm=12 (60%) | dedupe 30/30
  prefilter p50 0.16 ms (p95 0.97 ms) | llm p50 812.7 ms (p95 1366.2 ms)
  cost/1k $0.0322 gated vs $0.0810 raw (60.3% saved) | schema probes 11/11
```

The baseline is healthy *on the happy path*. The gaps below are about the unhappy paths, which is exactly
what a skeptical reviewer probes first.

---

## P0 — correctness and data loss

### GAP-01 · A Redis outage mid-flight returns HTTP 500
`src/prefilter.py:164-175` (store calls) and `src/pipeline.py:130-140` — `Prefilter.claim()` propagates
`redis.exceptions.ConnectionError` with no boundary. `src/api.py:146` only handles `DuplicateInFlight`,
`PipelineError`, `LLMConfigError`. Redis dying **after** boot (failover, ElastiCache maintenance, OOM) yields
an unhandled 500 and n8n sees a non-retryable-looking failure.

```
healthy request: 200
redis down    : 500 'Internal Server Error'
```

### GAP-02 · Crash after claim loses the event for the full 7-day TTL
`src/prefilter.py:517-524` claims the key with `ttl_seconds=604800` *before* doing any work; the result is only
cached after success (`pipeline._remember`). If the process dies in between, every retry hits
`DuplicateInFlight` → HTTP 409 until the TTL expires. A 409 is indistinguishable from "duplicate handled",
so the event is silently lost.

```
claim taken: True
retry after crash -> duplicate=True, cached=None => API would answer 409 until TTL expires (7 days)
```

### GAP-03 · Non-retryable failures are retried anyway
`src/dlq.py:66-80` retries every `Exception`; `src/router.py` marks 401/400 `retryable=False`, but the
pipeline's `run_with_retries` (`src/pipeline.py:169`) never consults that flag.

```
provider=counting attempt=1 failed: 401 invalid key   (x3)
provider called 3x for a NON-retryable 401 -> PipelineError
```

### GAP-04 · No request-size limit
`TriageEvent.body` is capped at 20 000 chars (`src/schemas.py:128`), but the HTTP layer accepts arbitrary
bodies. A 20 MB POST is read and parsed before validation; n8n misconfiguration or a hostile caller can
exhaust worker memory. No middleware, no 413 path.

### GAP-05 · `/v1/dlq` is unauthenticated and returns full payloads
`src/api.py:188-199` returns `entry.model_dump()` including `payload` (sender, subject, body) with no auth.
On a shared network this is an inbox read primitve for anyone who can reach the port.

### GAP-06 · Inbound text is not normalised; prompt injection is unmitigated and unmeasured
`prefilter.prepare_text` redacts credentials but passes Unicode bidi controls, zero-width characters and
instruction-like text straight into the prompt. The strict enum stops *side effects*, but nothing measures
whether injected instructions shift the category. There are no adversarial fixtures.

### GAP-07 · Duplicate-in-flight has no retry contract
`src/api.py:150-160` returns 409 with a hint but no `Retry-After`, and n8n's HTTP node does not honour it by
default (max 5 tries / 5 s wait). Under a slow model call the client exhausts retries while the original is
still running.

---

## P1 — operability, security posture, evidence

| ID | Gap | Evidence / location |
|---|---|---|
| GAP-08 | `/health` is O(DLQ size) | `src/api.py:142` calls `dlq.size()` → parses the whole JSONL on every probe. Measured **21 ms per probe at 5 001 entries**, and the file only grows. |
| GAP-09 | DLQ is write-only for operators | `src/dlq.py` has no replay/inspect/purge; `grep -r "replay" src/dlq.py` → nothing. A dead letter cannot be re-driven without hand-editing JSONL. |
| GAP-10 | Backoff is decorrelated jitter, not full jitter | `src/dlq.py:69-75` uses `uniform(-15%, +15%)`; research (Spurlock, dev.to 2026) recommends full jitter `random(0, min(cap, base·2^i))` for herd flattening, which matters once n8n fans out. |
| GAP-11 | Contracts are unversioned | `src/schemas.py` has no `schema_version`; no fixture-compatibility test. Any future field change silently breaks in-flight n8n payloads. |
| GAP-12 | No trace correlation | `src/api.py:118` generates `x-request-id` but drops it; n8n sends one (`workflows/*.json`) and the worker ignores it. No `trace_id` in logs, DLQ entries, or responses. |
| GAP-13 | No metrics | No Prometheus endpoint; latency/cost/dedupe counters exist only in per-request logs. |
| GAP-14 | Degraded dedupe is invisible to callers | `make_store()` silently falls back to process-local memory (`src/prefilter.py:187-200`), logged once at boot only — the response says nothing, so two replicas can double-page. |
| GAP-15 | No property-based or fuzz coverage | Hand-written cases only; no Hypothesis strategies over the contracts, no malformed-output corpus beyond 11 probes. |
| GAP-16 | Undersized evaluation | 30 fixtures, no confidence intervals, no regression gate, no live-vs-replay parity; a 1-event swing moves accuracy by 3.3 points. |
| GAP-17 | CI lacks supply-chain gates | No gitleaks history scan, no `pip-audit`, no Dependabot, no `SECURITY.md` threat model. |
| GAP-18 | Container hardening incomplete | `Dockerfile` runs non-root (good) but rootfs is writable, base image is a floating tag, and `n8n` has no healthcheck in compose. |
| GAP-19 | The "aws" in the name is unevidenced | No `infra/`, no OIDC story, no deploy path; README's AWS story is implied by the name only. |
| GAP-20 | n8n workflows are unvalidated and have no error workflow | JSON is schema-checked by our tests but never imported by real n8n in CI; failures route to a file, not an Error Trigger workflow; no node-level retry. |
| GAP-21 | DX debt | No `Makefile`, pre-commit, mypy, CHANGELOG, CONTRIBUTING, or <30 s demo artefact; coverage gate is 85 % not 90 %. |

### Claims in the README that were checked

| Claim | Verdict |
|---|---|
| "60 % resolved without a model, p50 ~0.2 ms" | **True** — reproduced above |
| "5/5 hostile payloads rejected" | **True**, but the probe set is only 11 cases (expanded in Phase 3) |
| "Sanitisation scans git history" | **True** — `tests/test_sanitization.py` runs `git log` |
| "CI gates on eval accuracy ≥ 0.90" | **True** — `.github/workflows/ci.yml` |
| "Kill Redis and nothing breaks" | **Not claimed, and false today** (GAP-01) — fixed in Phase 1 |

---

## Fix plan (mapped to phases)

| Phase | Closes |
|---|---|
| 1 Reliability | GAP-01, 02, 03, 07, 09, 10, 11, 14, 15 |
| 2 Security | GAP-04, 05, 06, 17, 18 |
| 3 Evaluation | GAP-16 (+ adversarial ASR evidence for GAP-06) |
| 4 Observability | GAP-08, 12, 13 |
| 5 AWS | GAP-19 |
| 6 n8n + DX | GAP-20, 21 |

Decisions with more than one defensible answer are recorded in `docs/adr/`:
[0001](adr/0001-idempotency-state-machine.md), [0002](adr/0002-redis-failure-policy.md),
[0003](adr/0003-retry-and-dlq-policy.md), [0004](adr/0004-contract-versioning.md),
[0005](adr/0005-async-vs-sync-io.md), [0006](adr/0006-ops-endpoint-auth.md),
[0007](adr/0007-observability.md), [0008](adr/0008-n8n-failure-architecture.md),
[0009](adr/0009-aws-deployment-shape.md), [0010](adr/0010-replay-fidelity.md).
