"""Observability contracts: Prometheus series, trace ids in logs, dashboard JSON."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from src.api import create_app
from src.dlq import DeadLetterQueue
from src.observability import JsonFormatter, bind_trace_id, resolve_trace_id
from src.pipeline import TriagePipeline
from src.prefilter import Prefilter
from src.router import LLMRouter, ReplayProvider
from src.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
URGENT = {
    "source": "zoho",
    "event_id": "obs-1",
    "sender": "oncall@example.com",
    "subject": "[SEV1] production is down",
    "body": "Incident opened, rollback ready.",
}


def _app(tmp_path: Path, *, metrics_enabled: bool = True) -> TestClient:
    pipeline = TriagePipeline(
        Prefilter(),
        LLMRouter([ReplayProvider()]),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    settings = Settings.from_env(
        {
            "DLQ_PATH": str(tmp_path / "dlq.jsonl"),
            "METRICS_ENABLED": "true" if metrics_enabled else "false",
        }
    )
    return TestClient(create_app(settings=settings, pipeline=pipeline))


def test_metrics_endpoint_exposes_the_documented_series(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        client.post("/v1/triage", json=URGENT)
        response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    for series in (
        "triage_requests_total",
        "triage_stage_latency_seconds",
        "triage_dedupe_total",
        "triage_dlq_depth",
        "triage_degraded_total",
        "triage_llm_calls_total",
        "triage_llm_tokens_total",
        "triage_cost_usd_total",
    ):
        assert series in body, series
    assert 'triage_requests_total{outcome="ok",route="rule"}' in body


def test_llm_path_records_tokens_and_stage_latency(tmp_path: Path) -> None:
    payload = {
        "source": "outlook",
        "event_id": "obs-llm-1",
        "sender": "someone@example.com",
        "subject": "Planning notes",
        "body": "Quarterly planning notes, no action needed.",
    }
    with _app(tmp_path) as client:
        first = client.post("/v1/triage", json=payload)
        second = client.post("/v1/triage", json=payload)
        metrics = client.get("/metrics").text

    assert first.json()["route"] == "llm"
    assert second.json()["route"] == "cache"
    assert 'triage_llm_calls_total{outcome="ok",provider="replay"}' in metrics
    assert 'triage_llm_tokens_total{direction="input"}' in metrics
    assert 'triage_stage_latency_seconds_count{stage="llm"}' in metrics
    assert 'triage_dedupe_total{result="completed"}' in metrics


def test_metrics_can_be_disabled(tmp_path: Path) -> None:
    with _app(tmp_path, metrics_enabled=False) as client:
        response = client.get("/metrics")
    assert response.status_code == 404


def test_json_log_line_carries_the_trace_id(caplog) -> None:  # type: ignore[no-untyped-def]
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="src.pipeline",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="triage route=%s",
        args=("rule",),
        exc_info=None,
    )
    bind_trace_id("0123456789abcdef")
    payload = json.loads(formatter.format(record))
    assert payload["trace_id"] == "0123456789abcdef"
    assert payload["msg"] == "triage route=rule"
    assert payload["level"] == "INFO"


def test_trace_resolution_prefers_hex_and_rejects_garbage() -> None:
    assert resolve_trace_id("0123456789abcdef", None) == "0123456789abcdef"
    assert resolve_trace_id(None, "00-" + "ab" * 16 + "-" + "cd" * 8 + "-01") == "cd" * 8
    assert resolve_trace_id("not-a-trace", None) not in {"not-a-trace", ""}
    assert len(resolve_trace_id("not-a-trace")) == 16


def test_grafana_dashboard_is_valid_and_queries_our_series() -> None:
    dashboard = json.loads((ROOT / "observability" / "grafana" / "dashboards" / "triage.json").read_text())
    panels = dashboard["panels"]
    assert len(panels) >= 6
    expressions = json.dumps(panels)
    for series in ("triage_requests_total", "triage_stage_latency_seconds_bucket", "triage_dlq_depth"):
        assert series in expressions
    assert dashboard["title"]


def test_prometheus_scrape_config_targets_the_worker() -> None:
    config = yaml.safe_load((ROOT / "observability" / "prometheus.yml").read_text())
    scrape = config["scrape_configs"][0]
    assert scrape["job_name"] == "triage-worker"
    assert scrape["static_configs"][0]["targets"] == ["worker:8000"]
    assert scrape["metrics_path"] == "/metrics"


def test_observability_compose_profile_exists() -> None:
    compose: dict[str, Any] = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    services = compose["services"]
    assert services["prometheus"]["profiles"] == ["observability"]
    assert services["grafana"]["profiles"] == ["observability"]
    volumes = services["grafana"]["volumes"]
    assert any("provisioning" in volume for volume in volumes)
