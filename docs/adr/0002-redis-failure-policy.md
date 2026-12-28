# ADR-0002 — Redis failure policy: fail-open with an explicit degraded signal

**Status:** accepted · 2026-12-28 · closes GAP-01, GAP-14

## Context

Redis backs idempotency and result caching. It is not the system of record. When it is unreachable the worker
has to choose between refusing traffic (fail-closed) and serving without dedupe (fail-open). The audit proved
the current code does neither deliberately: it throws a 500 (GAP-01).

## Options

1. **Fail-closed (503 on every request).** Guarantees no duplicate spend; takes the whole triage mesh offline
   because a cache is down. Unacceptable for an inbox router where "no classification" means "no page".
2. **Fail-open silently.** Keeps serving; two replicas can both classify and both page. Dangerous precisely
   because it is silent.
3. **Fail-open with degradation surfaced.** Serve from a process-local store, mark the response
   `degraded: ["dedupe_memory"]`, emit a counter, and let `/health` report `degraded`. Callers that care
   (n8n, or a paging workflow) can branch on the flag.

## Decision

Option 3, with a circuit breaker: after `REDIS_FAILURE_THRESHOLD` consecutive errors the store is marked
unhealthy for `REDIS_COOLDOWN_SECONDS` and calls go straight to the local store instead of paying a socket
timeout per request. A background-less lazy probe on the next request re-attempts Redis once the cooldown
expires.

`DEDUPE_FAIL_MODE=open|closed` makes the policy configurable per deployment. Default is `open` because the
product's failure mode of record is a missed Sev1, not a duplicate page; a deployment that pages humans with
per-event cost can set `closed`.

## Consequences

- Duplicate suppression is best-effort while Redis is down; this is measured and reported, not hidden.
- Every `TriageResponse` now carries `degraded: []` (usually empty) and `/health` exposes `fail_mode`.
- The local store is bounded (`DEDUPE_MEMORY_MAX_ENTRIES`) so an indefinite outage cannot grow memory forever.
