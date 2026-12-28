#!/usr/bin/env python3
"""Regenerate the committed Grafana dashboard.

The dashboard is code, not a hand-edited export: run this after changing a
metric name, and commit both the script and the JSON it produces.

    python observability/build_dashboard.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent / "grafana" / "dashboards" / "triage.json"
DATASOURCE = {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}


def panel(
    pid: int,
    title: str,
    expr: str,
    x: int,
    y: int,
    *,
    w: int = 8,
    h: int = 7,
    unit: str = "short",
    kind: str = "timeseries",
) -> dict[str, Any]:
    return {
        "id": pid,
        "type": kind,
        "title": title,
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "datasource": DATASOURCE,
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "options": {
            "legend": {"displayMode": "list", "placement": "bottom"},
            "tooltip": {"mode": "multi"},
        },
        "targets": [{"refId": "A", "datasource": DATASOURCE, "expr": expr, "legendFormat": "__auto"}],
    }


def build() -> dict[str, Any]:
    panels = [
        panel(1, "Requests by route", "sum by (route) (rate(triage_requests_total[1m]))", 0, 0, w=12, unit="reqps"),
        panel(
            2,
            "LLM avoidance (rule + cache share)",
            'sum(rate(triage_requests_total{route=~"rule|cache"}[5m])) / clamp_min(sum(rate(triage_requests_total[5m])), 0.0001)',
            12,
            0,
            w=12,
            unit="percentunit",
        ),
        panel(
            3,
            "Stage latency p95",
            "histogram_quantile(0.95, sum by (le, stage) (rate(triage_stage_latency_seconds_bucket[5m])))",
            0,
            7,
            w=12,
            unit="s",
        ),
        panel(
            4,
            "Stage latency p50",
            "histogram_quantile(0.50, sum by (le, stage) (rate(triage_stage_latency_seconds_bucket[5m])))",
            12,
            7,
            w=12,
            unit="s",
        ),
        panel(5, "Dedupe outcomes", "sum by (result) (rate(triage_dedupe_total[5m]))", 0, 14, unit="ops"),
        panel(6, "LLM calls by outcome", "sum by (outcome) (rate(triage_llm_calls_total[5m]))", 8, 14, unit="ops"),
        panel(
            7,
            "Tokens by direction",
            "sum by (direction) (rate(triage_llm_tokens_total[5m]))",
            16,
            14,
            unit="short",
        ),
        panel(8, "Modelled spend (USD/hour)", "sum(increase(triage_cost_usd_total[1h]))", 0, 21, unit="currencyUSD"),
        panel(9, "Dead-letter depth", "triage_dlq_depth", 8, 21, unit="short", kind="stat"),
        panel(
            10,
            "Degraded responses",
            "sum by (reason) (rate(triage_degraded_total[5m]))",
            16,
            21,
            unit="ops",
        ),
        panel(
            11,
            "Injection signals neutralised",
            "sum(rate(triage_injection_signals_total[5m]))",
            0,
            28,
            w=24,
            unit="ops",
        ),
    ]
    return {
        "uid": "agent-mesh-triage",
        "title": "Agent mesh | triage worker",
        "description": "Prefilter avoidance, stage latency, dedupe, DLQ depth and cost. Regenerate with: python observability/build_dashboard.py",
        "tags": ["agent-mesh", "triage"],
        "timezone": "utc",
        "schemaVersion": 39,
        "version": 1,
        "refresh": "30s",
        "time": {"from": "now-30m", "to": "now"},
        "templating": {
            "list": [
                {
                    "name": "DS_PROMETHEUS",
                    "type": "datasource",
                    "query": "prometheus",
                    "current": {"text": "Prometheus", "value": "prometheus"},
                    "hide": 2,
                }
            ]
        },
        "panels": panels,
    }


def main() -> int:
    payload = json.dumps(build(), indent=2) + "\n"
    OUT.write_text(payload, encoding="utf-8")
    print(f"wrote {OUT} ({len(build()['panels'])} panels)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
