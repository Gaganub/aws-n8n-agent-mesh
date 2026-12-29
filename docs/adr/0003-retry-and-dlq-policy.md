# ADR-0003 — Retry classification, full jitter, and poison quarantine

**Status:** accepted · 2026-12-28 · closes GAP-03, GAP-09, GAP-10

## Context

Three defects: non-retryable provider errors (401/400) were retried three times; backoff used ±15 % decorrelated
jitter, which leaves a retry herd; and the dead-letter log had no replay, inspect or purge path, so a poison
message could only be cleared by editing JSONL by hand.

## Evidence from 2026 guidance

- Node-level retries are a scalpel, not a policy: bound attempts, add backoff, keep a separate poison path
  (n8n community handbook, 2026).
- Full jitter `random(0, min(cap, base·2^i))` flattens arrival curves better than decorrelated jitter
  (retry-storm write-up, 2026).
- A DLQ entry must carry the original payload, execution id and error so it can be replayed after a fix.

## Decision

1. **Classification.** `ProviderError.retryable`, `LLMOutputError` (retried once — models do recover), and
   `RedisUnavailable` (never retried) drive `RetryPolicy.should_retry`. Config/validation errors are never retried.
2. **Full jitter.** `delay = uniform(0, min(max_delay, base_delay * factor**attempt))`, seeded for tests.
3. **Operable DLQ.** `python -m src.dlq inspect|replay|purge|quarantine` with:
   - replay: re-submits to `/v1/triage` or to a supplied callable, with a max-attempt ceiling;
   - poison quarantine: entries that fail `DLQ_POISON_ATTEMPTS` times move to `dlq.poison.jsonl`, excluded
     from replay, so one bad event cannot block the queue;
   - `--dry-run`; exit codes are meaningful for CI and cron.
4. **Structured reason codes** on every dead letter: `provider_error`, `schema_invalid`, `timeout`,
   `config_error`, `unknown`.

## Consequences

- Replay is at-least-once; the idempotency lease makes the re-submission safe.
- The poison file is the operator's inbox; nothing is deleted automatically.
- Tests use a seeded RNG and injected sleep, so backoff bounds are asserted deterministically with no waits.
