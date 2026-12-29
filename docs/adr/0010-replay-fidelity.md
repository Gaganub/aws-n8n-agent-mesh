# ADR-0010 — Replay mode is a plumbing oracle, not a model proxy

**Status:** accepted · 2026-12-28 · closes part of GAP-16

## Context

The headline accuracy came from a deterministic stand-in with no network call. That is useful for CI and demos
but says nothing about Gemini or GPT quality, and the charts simulated LLM latency. A reviewer is right to
distrust any benchmark that mixes measured and modelled numbers without labelling them.

## Decision

1. **Every artefact carries provenance.** `eval/results.json` records `mode`, `latency_profile`, `git_sha`,
   `seed`, and per-metric `source: "measured" | "simulated" | "modelled"`. The README table labels each row.
2. **Two numbers, never one.** Replay metrics (deterministic, keyless, CI-gating) are reported separately from
   live metrics (`--mode auto`, requires a key). `docs/LIVE_PARITY.md` defines the comparison format and the
   expected deltas.
3. **Simulated latency is seeded and bounded.** Seeded lognormal calibrated to published provider p50/p95;
   `--latency-profile measured` reports the honest near-zero replay timings.
4. **Confidence intervals on accuracy** (1 000 bootstrap resamples, seeded) so a 30-fixture swing cannot be
   presented as a precise figure.
5. **Adversarial success rate is a first-class metric**, computed by actually running the injection corpus,
   not asserted in prose.

## Consequences

- CI can gate on replay accuracy without keys, and the gate is honest about what it proves.
- Live parity remains a human-run step; the repo ships the harness and the template, not a fake result.
