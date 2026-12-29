# ADR-0004 — Version the contracts, keep old fixtures valid

**Status:** accepted · 2026-12-28 · closes GAP-11

## Context

n8n workflows and the worker are deployed independently. A field rename on either side currently fails at
runtime, per event, in production. There is no `schema_version` and no compatibility test.

## Decision

- Add `schema_version: Literal["1.0"] = "1.0"` to `TriageEvent` and `TriageResult` (defaulted, so existing
  payloads keep working), and echo `schema_version` in `TriageResponse`.
- Validation is **additive-only within a major version**: new optional fields are allowed; removing or
  retyping a field requires a bump and a migration note in `CHANGELOG.md`.
- `tests/test_compat.py` freezes every historical fixture corpus (`eval/fixtures_v1.jsonl`) and asserts it still
  validates against the current models. The corpus is never edited, only appended to per major version.
- `extra="forbid"` stays: silent key drift is worse than a loud 422.

## Consequences

- A payload from an older n8n workflow keeps working across minor releases — proven by CI, not by intent.
- Adding a field to `TriageResult` requires updating the frozen expected-output fixtures deliberately.
