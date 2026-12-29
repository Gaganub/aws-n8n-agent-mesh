# ADR-0006 — Ops endpoints: token-gated, payload-redacted by default

**Status:** accepted · 2026-12-28 · closes GAP-05

## Context

`/v1/dlq` returned full dead-letter payloads (sender, subject, body) to any caller. That is an inbox read
primitive on an internal network. The worker also has no notion of an operator identity.

## Options

1. Leave it open, document "internal only". Unverifiable and one misconfigured ingress from a breach.
2. Full OAuth/RBAC. Correct at scale; disproportionate for a single-tenant sidecar and adds an identity provider.
3. **Static bearer token (`OPS_API_TOKEN`) + redaction by default.** If the token is unset, `/v1/dlq` returns
   **redacted** payload metadata only (`payload_digest`, sizes, stage) and logs a startup warning. With the
   token set, `Authorization: Bearer …` unlocks full payloads for replay. `/v1/triage` and `/health` stay open
   (they carry no stored content); `/health` is intentionally minimal.

## Decision

Option 3. Constant-time comparison (`hmac.compare_digest`), 401 with `WWW-Authenticate: Bearer`, and a
`payload_redacted: true` flag in every response so a caller knows which view it got. `OPS_API_TOKEN` is
required for the replay CLI's HTTP mode.

## Consequences

- Zero-config local demo still works, with no PII exposure.
- Operators set one env var; tokens rotate by restart (documented).
- This is not a substitute for network policy; `SECURITY.md` states the trust boundary explicitly.
