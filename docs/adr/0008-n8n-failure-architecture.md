# ADR-0008 — Two-layer n8n failure handling: node retries + Error Trigger workflow

**Status:** accepted · 2026-12-28 · closes GAP-20

## Context

Workflows handled HTTP failures with `onError: continueErrorOutput` into a file-write node. There was no n8n
Error Trigger workflow, no bounded node-level retry, and no CI proof that the four JSON files load into a real
n8n instance.

## Evidence from 2026 guidance

- `Retry On Fail` is bounded (max 5 tries, ≤5 000 ms wait) and applies to transient failures only; it must not
  wrap side-effecting writes.
- An **Error Trigger** workflow is the page-of-last-resort, receives `workflow.name`, `execution.url`,
  `execution.error.message`, `execution.lastNodeExecuted` and `execution.retryOf`, and cannot be tested by a
  manual run.
- Queue mode is a deployment architecture, not a retry mechanism; n8n re-runs are at-least-once.

## Decision

1. **Node level:** the triage HTTP node gets `retryOnFail` (3 tries, 2 s wait) — safe because `/v1/triage` is
   idempotent. Nodes with side effects do **not** get retries.
2. **Workflow level:** add `05_error_handler.json` with an Error Trigger that POSTs a structured failure record
   (workflow, execution URL, last node, error, retryOf) to the worker's `/v1/dlq/n8n` intake and then to
   `ALERT_WEBHOOK_URL`. All four ingestion workflows point their `errorWorkflow` setting at it.
3. **CI proof:** a job boots n8n in Docker and runs `n8n import:workflow --separate --input=/workflows`, then
   `n8n list:workflow` and asserts five workflows exist. (CLI import exercises the same parser the UI uses;
   the public REST API requires an owner account and an API key that cannot be created non-interactively.)

## Consequences

- Failures are recorded twice (worker DLQ + n8n execution) — deliberate, different lifetimes.
- Error-workflow executions do not count against the execution quota, so the handler is always attached.
- The import proof runs on every push; a malformed node fails CI instead of a customer's first execution.
