# Security model

This document is the threat model the code is written against: what we protect,
where the trust boundaries are, what is mitigated, and what is explicitly **not**
in scope. Nothing here is aspirational — every mitigation named below has a test
or a CI check, and the ones that only run in CI say so.

## Assets

| Asset | Where it lives | Why it matters |
|---|---|---|
| Inbox content (sender, subject, body) | request body → prompt → DLQ entry | Personal and business data; never committed, never public |
| Provider credentials | environment only (`GEMINI_API_KEY`, `OPENAI_API_KEY`) | Cost and account takeover |
| Ops token | environment only (`OPS_API_TOKEN`) | Unlocks dead-letter payloads |
| n8n encryption key | `.env` (local) / secret store (deployed) | Protects stored n8n credentials |
| AWS deployment identity | GitHub OIDC → IAM role | No static keys exist to steal |

## Trust boundaries

```
 n8n (semi-trusted)            worker (trusted code, untrusted input)        provider (untrusted output)
 ─────────────────             ────────────────────────────────────          ──────────────────────────
 event JSON, headers  ──────►  validate → sanitise → route → prompt   ──────► model text
 error payloads       ──────►  /v1/dlq/n8n (token-gated intake)        ◄────── model output (never trusted)
 operator             ──────►  /v1/dlq (token-gated), /metrics (aggregates only)
```

1. **Model output is attacker-controlled text.** It is parsed, repaired only for
   representation, and validated against strict Pydantic models
   (`extra="forbid"`, enum allowlists). It cannot name a category, priority or
   action that does not exist, and it cannot cause a side effect: the worker only
   *describes* actions, n8n performs them from its own allowlisted playbook.
2. **Event text is attacker-controlled too.** It is redacted (credential-shaped
   strings), stripped of zero-width/bidi characters, and instruction-shaped spans
   are neutralised *before* the deterministic rules see it — so injected text
   cannot promote a newsletter to a Sev1 or silence a failing CI run. Measured by
   `eval/fixtures_adversarial.jsonl`; the gate is a 0 % attack success rate.
3. **Operators are authenticated** when `OPS_API_TOKEN` is set (constant-time
   comparison). When it is unset, dead-letter payloads are redacted and the
   worker logs a startup warning. Any deployment beyond a laptop must set it.
   `/metrics` is not token-gated by design — Prometheus scrapers do not carry
   bearer tokens — so it exposes aggregate counters only and must be restricted
   at the network layer (the Terraform reference allows port 8000 from the ALB
   security group alone).
4. **Deployment identity is federated.** CI assumes an IAM role through GitHub
   OIDC with a trust policy pinned to one repository *and* one branch; no static
   AWS keys exist in the repository, the workflows or the Terraform state.

## Threats and mitigations

| Threat | Mitigation | Proof |
|---|---|---|
| Prompt injection changes routing | Sanitiser runs before rules and prompt; enum-only output | `eval/fixtures_adversarial.jsonl` (26 cases), `tests/test_security.py` |
| Model output escapes the schema | Strict validation, repair limited to representation | `tests/test_properties.py`, schema probes in `eval/results.json` |
| Credentials leak into prompts/logs/DLQ | `redact_secrets` before prompt and log; token-gated DLQ | `tests/test_sanitization.py`, `test_security.py` |
| Secrets in git history | Gitleaks full-history scan (SARIF artefact) + Dependabot | CI `security` job |
| Vulnerable dependencies | `pip-audit` on every push | CI `security` job |
| Payload bombs / oversized events | 413 middleware, 20 k body cap, 500-char subject, 64-char labels | `test_body_size_limit_returns_413`, `test_oversized_payload` |
| Replay storm / duplicate spend | Two-phase idempotency, lease, full-jitter retries | `tests/test_reliability.py` (50 concurrent → 1 model call) |
| Redis outage becomes an outage | Fail-open with an explicit `degraded` flag (default) | `test_redis_death_mid_flight_keeps_serving_and_flags_degradation` |
| Container breakout | Non-root (uid 10001), read-only rootfs, `cap_drop: ALL`, `no-new-privileges` | `Dockerfile`, `docker-compose.yml`, CI compose boot |
| Compromised CI credentials | GitHub OIDC only, trust policy pinned to repo + ref, no static AWS keys | `infra/terraform/`, ADR-0009 |
| SSRF via event links | Links are validated as `HttpUrl` and never fetched | `src/schemas.py` |
| Metrics leaking inbox content | `/metrics` carries only aggregate counters and histograms; no label contains event text, sender or subject. It is disabled unless `METRICS_ENABLED=true`, and in the AWS reference port 8000 is reachable only from the ALB security group, so scrapers must live in the VPC | `tests/test_observability.py`, `infra/terraform/network.tf` |
| Thread exhaustion starving requests | `WORKER_THREADS` sets an explicit AnyIO ceiling (default 80); provider calls carry timeouts and bounded retries, so a slow provider cannot pin threads forever | ADR-0005, `eval/load_test.py` |

## What is deliberately not covered

- **Model quality and jailbreak resistance of a live provider.** The adversarial
  corpus measures our plumbing: sanitisation, allowlists, dedupe, size caps. It
  does not prove Gemini or GPT-4o cannot be persuaded by a novel attack. The
  worker's design limits the blast radius (no tool calls, no side effects), and
  `docs/LIVE_PARITY.md` describes how to run the corpus against a live model.
- **n8n's own security posture.** We sanitise what we send and document required
  env vars; the n8n instance is the operator's responsibility (see `DEPLOY_AWS.md`).
- **Multi-tenant isolation.** One deployment serves one tenant's inboxes.
- **Network security.** No mTLS, WAF or private-link configuration is shipped;
  the AWS reference puts the worker behind an ALB in private subnets and leaves
  TLS termination to the operator.

## Reporting

Open a private security advisory on the repository (Security → Advisories →
Report a vulnerability) rather than a public issue. Include the endpoint, a
minimal payload, and the observed behaviour. Expect an acknowledgement within
three business days.
