# ADR-0001 — Two-phase idempotency: short claim lease + long result TTL

**Status:** accepted · 2026-12-28 · closes GAP-02, informs GAP-14

## Context

The worker must not pay twice for a re-delivered event, and it must not lose an event if the process dies
between "I have claimed this" and "I have a result". The original implementation did both badly: one key with
a 7-day TTL was written at claim time, and the result was written only on success. A crash in between meant
every retry received `409 duplicate_in_flight` for a week (audit GAP-02), indistinguishable from success.

## Options

1. **Single key, long TTL (status quo).** Cheapest; loses events on crash; cannot distinguish in-flight from done.
2. **DB row with state machine (Postgres).** Strongest consistency and queryability; adds a second datastore to
   a system that already has Redis, and moves the hot path off an atomic single-round-trip primitive.
3. **Two keys in Redis: `claim` lease + `result` cache.** Claim is `SET NX EX <lease>` (60 s). On success the
   result is stored under a separate key with the full dedupe window (7 d default). A duplicate while the lease
   is live returns 409 + `Retry-After`; once the lease expires, the next delivery re-processes and overwrites.

## Decision

Option 3. The lease bounds *concurrency*; the result TTL bounds *replay*. A crashed worker self-heals in ≤60 s
instead of 7 days, and a completed event still short-circuits for the configured window.

Semantics now documented in code and README:
- **Within the lease:** one worker computes, everyone else gets `409` + `Retry-After: 1`.
- **After success, within TTL:** cached response, `route=cache`, zero tokens.
- **After TTL expiry:** the event is **re-processed** (at-least-once). Side effects must therefore be
  idempotent downstream — n8n actions are drafts/notifications, never sends.

## Consequences

- Two keys per event instead of one; negligible Redis cost.
- `IDEMPOTENCY_TTL_SECONDS` and `IDEMPOTENCY_LEASE_SECONDS` are now separate knobs (documented in `.env.example`).
- Trade-off accepted: an event whose processing legitimately exceeds the lease can be computed twice. The lease
  is therefore set above p99 LLM latency and is a config, not a constant.
