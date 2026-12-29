"""Prometheus metrics (ADR-0007).

A dedicated registry keeps this importable from tests without duplicate-name
errors, and keeps the exposition surface deliberate: these are the series the
committed Grafana dashboard queries.

Naming follows Prometheus conventions: counters end in ``_total``, histograms
carry the unit in their name, and every label has a bounded cardinality.
"""

from __future__ import annotations

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

__all__ = [
    "CONTENT_TYPE_LATEST",
    "record_degraded",
    "record_dedupe",
    "record_injection",
    "record_llm",
    "record_request",
    "record_stage",
    "render_metrics",
    "set_dlq_depth",
]

REGISTRY = CollectorRegistry()

_LATENCY_BUCKETS = (
    0.0005,
    0.001,
    0.0025,
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
)

REQUESTS = Counter(
    "triage_requests_total",
    "Triage requests by routing decision and outcome.",
    labelnames=("route", "outcome"),
    registry=REGISTRY,
)

STAGE_LATENCY = Histogram(
    "triage_stage_latency_seconds",
    "Server-side latency per pipeline stage.",
    labelnames=("stage",),
    buckets=_LATENCY_BUCKETS,
    registry=REGISTRY,
)

LLM_CALLS = Counter(
    "triage_llm_calls_total",
    "Model calls by provider and outcome.",
    labelnames=("provider", "outcome"),
    registry=REGISTRY,
)

LLM_TOKENS = Counter(
    "triage_llm_tokens_total",
    "Tokens estimated or reported, by direction.",
    labelnames=("direction",),
    registry=REGISTRY,
)

LLM_COST = Counter(
    "triage_cost_usd_total",
    "Modelled model spend in USD.",
    registry=REGISTRY,
)

DEDUPE = Counter(
    "triage_dedupe_total",
    "Dedupe decisions: claimed, completed (cache hit) or in_flight (409).",
    labelnames=("result",),
    registry=REGISTRY,
)

DEGRADED = Counter(
    "triage_degraded_total",
    "Requests served while a dependency was degraded, by reason.",
    labelnames=("reason",),
    registry=REGISTRY,
)

INJECTION = Counter(
    "triage_injection_signals_total",
    "Instruction-shaped spans neutralised in untrusted content.",
    registry=REGISTRY,
)

DLQ_DEPTH = Gauge(
    "triage_dlq_depth",
    "Number of entries currently in the dead-letter queue.",
    registry=REGISTRY,
)


def record_request(route: str, outcome: str) -> None:
    REQUESTS.labels(route=route, outcome=outcome).inc()


def record_stage(stage: str, seconds: float) -> None:
    STAGE_LATENCY.labels(stage=stage).observe(max(0.0, seconds))


def record_dedupe(result: str) -> None:
    DEDUPE.labels(result=result).inc()


def record_llm(provider: str, *, outcome: str, input_tokens: int = 0, output_tokens: int = 0, cost_usd: float = 0.0) -> None:
    LLM_CALLS.labels(provider=provider, outcome=outcome).inc()
    if input_tokens:
        LLM_TOKENS.labels(direction="input").inc(input_tokens)
    if output_tokens:
        LLM_TOKENS.labels(direction="output").inc(output_tokens)
    if cost_usd:
        LLM_COST.inc(cost_usd)


def record_degraded(reasons: list[str]) -> None:
    for reason in reasons:
        DEGRADED.labels(reason=reason).inc()


def record_injection(count: int) -> None:
    if count:
        INJECTION.inc(count)


def set_dlq_depth(depth: int) -> None:
    DLQ_DEPTH.set(depth)


def render_metrics() -> bytes:
    return generate_latest(REGISTRY)
