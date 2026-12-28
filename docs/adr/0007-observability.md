# ADR-0007 — Trace IDs in-band, Prometheus pull metrics, no OTel collector

**Status:** accepted · 2026-12-28 · closes GAP-08, GAP-12, GAP-13

## Context

n8n already sends `x-request-id`. The worker generated one and dropped it; logs had no correlation id, DLQ
entries had none, and there were no metrics at all. `/health` re-parsed the whole DLQ on every probe.

## Options

1. **OpenTelemetry SDK + collector.** Standards-compliant traces; adds a collector, exporter config and a
   network dependency to a self-hosted stack whose operators may not run one.
2. **Structured logs + Prometheus pull.** `trace_id` in every log line and DLQ entry; `prometheus_client`
   exposition on `/metrics`; Grafana dashboard committed as JSON.
3. Logs only. Cheapest; no latency histograms, no dedupe ratio, no alerting.

## Decision

Option 2, with an explicit seam for Option 1 later: `trace_id` is propagated as a W3C-style 16-hex value,
accepted from `x-request-id`/`traceparent`, generated otherwise, and echoed in the response header. Metrics:
`triage_requests_total{route,outcome}`, `triage_latency_seconds{stage}`, `triage_llm_calls_total`,
`triage_dedupe_total{result}`, `triage_llm_tokens_total{direction}`, `triage_cost_usd_total`,
`triage_dlq_depth`, `triage_degraded_total{reason}`. `/metrics` is mounted only when `METRICS_ENABLED=true`.

DLQ depth is a gauge updated on append and on startup scan, not a per-probe file parse.

## Consequences

- A reviewer can run one compose command and see the dashboard; no collector required.
- Histograms use bounded buckets per stage, so cardinality stays fixed.
- Card's own metrics remain the source of truth for n8n; we do not scrape it.
