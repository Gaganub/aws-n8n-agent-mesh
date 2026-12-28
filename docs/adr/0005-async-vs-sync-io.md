# ADR-0005 — Keep synchronous handlers with a sync Redis client (for now)

**Status:** accepted · 2026-12-28 · informs Phase 4

## Context

FastAPI handlers are sync `def`, so Starlette runs them in the threadpool; Redis and httpx are sync clients.
2026 guidance for FastAPI is lifespan for process-wide singletons, async clients (`redis.asyncio`) with bounded
connection pools, and explicit `aclose()` on shutdown. Async would raise per-worker concurrency and remove
threadpool overhead; it would also force the whole pipeline (retry, DLQ file I/O, provider calls) to be async.

## Options

1. **Full async rewrite.** Best ceiling; large diff, new class of bugs (blocking calls inside async), and the
   pipeline's DLQ is file I/O that would need `anyio.to_thread` anyway.
2. **Keep sync, bound the threadpool.** Uvicorn's default 40-thread pool bounds concurrency; measured p95 under
   concurrent load (Phase 4) tells us whether that is enough.
3. **Async at the edge only** (async routes calling `run_in_threadpool`). Cosmetic; adds complexity without
   removing the blocking work.

## Decision

Option 2 for this iteration. The load test is the decision gate: if p95 at 50 clients exceeds the SLO with the
threadpool saturated, the rewrite in Option 1 becomes a tracked work item with the load-test data as its
justification. The lifespan already owns the store, so swapping in an async client is contained to one module.

## Consequences

- Concurrency is bounded by the threadpool; this is measured and documented rather than assumed.
- `redis-py` keeps socket timeouts short (2 s) so a Redis stall cannot pin a thread indefinitely.

## Outcome (2026-12-28)

The load test found the bound, and it was real: with the AnyIO default of 40
thread tokens, 600 ms of simulated provider latency and 100 concurrent clients,
p95 was **1 200 ms** at 132 req/s — requests were queueing behind blocking calls.
`WORKER_THREADS` (default **80**, `src/api.py` lifespan) makes the ceiling
explicit and configurable:

| Scenario | p95 before (40) | p95 after (80) | Throughput before → after |
|---|---|---|---|
| 50 clients | 920 ms | 610 ms | 112 → 138 req/s |
| 100 clients | 1 200 ms | 820 ms | 132 → 227 req/s |

Measured with `eval/load_test.py` on 2 vCPU, replay provider, `REPLAY_LATENCY_MS=600`;
the committed `eval/load_results.json` holds the 1/10/50 runs and
`docs/assets/latency_under_load.png` renders them. The full async rewrite stays
deferred: the threadpool now sustains the SLO up to 100 concurrent clients on
the smallest test host, and the measurement — not intuition — will say when that
stops being true.
