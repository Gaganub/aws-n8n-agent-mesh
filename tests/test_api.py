"""FastAPI surface: contracts, dedupe, DLQ and health semantics."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.dlq import DeadLetterQueue, RetryPolicy
from src.pipeline import TriagePipeline
from src.prefilter import InMemoryDedupeStore, Prefilter
from src.router import LLMRouter, ProviderError, ReplayProvider
from src.settings import Settings

pytestmark = pytest.mark.integration

URGENT_PAYLOAD = {
    "source": "zoho",
    "event_id": "api-urgent-1",
    "sender": "arjun.rao@example.com",
    "subject": "[SEV1] Payments API returning 500s",
    "body": "Production is down for checkout. Incident opened at 09:12 UTC.",
    "received_at": "2026-03-02T09:15:00Z",
}

AMBIGUOUS_PAYLOAD = {
    "source": "outlook",
    "event_id": "api-ambiguous-1",
    "sender": "someone@example.com",
    "subject": "Following up",
    "body": "Circling back on the thread from last week.",
    "received_at": "2026-03-02T09:15:00Z",
}


class ExplodingProvider:
    name = "exploding"
    model = "exploding-1"

    def complete(self, system: str, user: str, *, temperature: float = 0.0):
        raise ProviderError("upstream 503", status_code=503, retryable=True)


def build_client(tmp_path: Path, router: LLMRouter | None = None) -> TestClient:
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        router or LLMRouter([ReplayProvider()]),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
        retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0),
    )
    app = create_app(settings=Settings.from_env({}), pipeline=pipeline)
    return TestClient(app)


def test_health_reports_ok(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["dedupe_backend"] == "memory"
    assert body["provider_mode"] == "replay"
    assert body["providers"][0]["provider"] == "replay"
    assert response.headers["x-request-id"]


def test_request_id_is_echoed_and_propagated(client: TestClient) -> None:
    response = client.get("/health", headers={"x-request-id": "0123456789abcdef"})
    assert response.headers["x-request-id"] == "0123456789abcdef"
    assert response.headers["traceparent"] == "00-" + "0123456789abcdef" * 2 + "-0123456789abcdef-01"


def test_untrusted_request_id_is_replaced_not_echoed(client: TestClient) -> None:
    # A header value must never be able to smuggle newlines into a log line.
    response = client.get("/health", headers={"x-request-id": "bad-id\nINJECTED"})
    echoed = response.headers["x-request-id"]
    assert echoed != "bad-id\nINJECTED"
    assert len(echoed) == 16 and all(char in "0123456789abcdef" for char in echoed)


def test_traceparent_is_accepted(client: TestClient) -> None:
    trace_id = "fedcba9876543210"
    response = client.get(
        "/health",
        headers={"traceparent": f"00-{trace_id * 2}-{trace_id}-01"},
    )
    assert response.headers["x-request-id"] == trace_id


def test_triage_rule_path(client: TestClient) -> None:
    response = client.post("/v1/triage", json=URGENT_PAYLOAD)
    assert response.status_code == 200
    body = response.json()
    assert body["result"]["category"] == "urgent_action"
    assert body["route"] == "rule"
    assert body["duplicate"] is False
    assert body["latency_ms"] >= 0
    assert body["idempotency_key"].startswith("triage:idem:zoho:")


def test_triage_llm_path(client: TestClient) -> None:
    response = client.post("/v1/triage", json=AMBIGUOUS_PAYLOAD)
    assert response.status_code == 200
    body = response.json()
    assert body["route"] == "llm"
    assert body["provider"] == "replay"
    assert body["result"]["category"] in {"digest", "ignore", "urgent_action", "event_invite", "repo_alert"}


def test_duplicate_delivery_returns_cached_result(client: TestClient) -> None:
    first = client.post("/v1/triage", json=URGENT_PAYLOAD)
    assert first.status_code == 200
    second = client.post("/v1/triage", json=URGENT_PAYLOAD)  # an n8n retry replays the same body
    assert second.status_code == 200
    body = second.json()
    assert body["duplicate"] is True
    assert body["route"] == "cache"
    assert body["result"]["category"] == "urgent_action"


def test_new_event_id_is_a_new_event(client: TestClient) -> None:
    first = client.post("/v1/triage", json=URGENT_PAYLOAD)
    second = client.post("/v1/triage", json={**URGENT_PAYLOAD, "event_id": "api-urgent-1-v2"})
    assert first.status_code == second.status_code == 200
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is False


def test_duplicate_in_flight_returns_409(tmp_path: Path) -> None:
    client = build_client(tmp_path)
    prefilter = Prefilter(store=InMemoryDedupeStore())
    pipeline = TriagePipeline(
        prefilter,
        LLMRouter([ReplayProvider()]),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    app = create_app(settings=Settings.from_env({}), pipeline=pipeline)
    with TestClient(app) as scoped:
        # Claim the key without storing a result, simulating a concurrent request.
        from src.schemas import TriageEvent

        event = TriageEvent.model_validate(URGENT_PAYLOAD)
        prefilter.claim(event)
        response = scoped.post("/v1/triage", json=URGENT_PAYLOAD)
        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "duplicate_in_flight"
    client.close()


def test_provider_failure_returns_503_and_dead_letters(tmp_path: Path) -> None:
    client = build_client(
        tmp_path,
        router=LLMRouter([ExplodingProvider()], max_attempts=1),
    )
    with client:
        response = client.post("/v1/triage", json=AMBIGUOUS_PAYLOAD)
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["error"] == "triage_failed"
        assert detail["stage"] == "llm"
        assert detail["dead_letter"].endswith("dlq.jsonl")

        dlq_response = client.get("/v1/dlq")
        assert dlq_response.status_code == 200
        entries = dlq_response.json()["entries"]
        assert len(entries) == 1
        assert entries[0]["stage"] == "llm"


def test_dlq_tail_respects_limit(tmp_path: Path) -> None:
    client = build_client(tmp_path, router=LLMRouter([ExplodingProvider()], max_attempts=1))
    with client:
        for index in range(3):
            client.post("/v1/triage", json={**AMBIGUOUS_PAYLOAD, "event_id": f"api-{index}"})
        entries = client.get("/v1/dlq?limit=2").json()
        assert entries["count"] == 2


def test_invalid_payload_returns_422(client: TestClient) -> None:
    response = client.post("/v1/triage", json={"source": "telegram", "event_id": "x"})
    assert response.status_code == 422


def test_unknown_extra_field_returns_422(client: TestClient) -> None:
    response = client.post("/v1/triage", json={**URGENT_PAYLOAD, "injected": True})
    assert response.status_code == 422


def test_naive_timestamp_returns_422(client: TestClient) -> None:
    response = client.post("/v1/triage", json={**URGENT_PAYLOAD, "received_at": "2026-03-02T09:15:00"})
    assert response.status_code == 422


def test_health_degrades_without_redis(tmp_path: Path, monkeypatch) -> None:
    """Health must stay HTTP 200 with an explicit degraded status."""

    class DeadRedis:
        backend = "redis"

        def ping(self) -> bool:
            return False

    from src.prefilter import RedisDedupeStore

    monkeypatch.setattr(RedisDedupeStore, "ping", lambda self: False)
    app = create_app(
        settings=Settings.from_env({"REDIS_URL": "redis://127.0.0.1:6399/0"}),
        pipeline=None,
    )
    # Injecting a store avoids DNS/connection attempts in CI while exercising health.
    with TestClient(app) as client:
        client.app.state.pipeline.prefilter.store = DeadRedis()
        body = client.get("/health").json()
    assert body["status"] == "degraded"
    assert body["redis_reachable"] is False


def test_app_factory_builds_pipeline_from_env(tmp_path: Path) -> None:
    app = create_app(
        settings=Settings.from_env(
            {
                "LLM_MODE": "replay",
                "DLQ_PATH": str(tmp_path / "dlq.jsonl"),
                "REDIS_URL": "redis://127.0.0.1:6399/0",
                "ALLOW_MEMORY_FALLBACK": "true",
            }
        )
    )
    with TestClient(app) as client:
        body = client.get("/health").json()
        assert body["provider_mode"] == "replay"
        assert body["dedupe_backend"] == "memory"


def test_missing_provider_key_boots_degraded_instead_of_crashing(tmp_path: Path) -> None:
    """LLM_MODE=gemini without a key must not take the whole worker down."""
    app = create_app(
        settings=Settings.from_env(
            {"LLM_MODE": "gemini", "DLQ_PATH": str(tmp_path / "dlq.jsonl"), "REDIS_URL": ""}
        )
    )
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["provider_mode"] == "unconfigured"

        # Deterministic triage keeps working.
        rule_response = client.post("/v1/triage", json=URGENT_PAYLOAD)
        assert rule_response.status_code == 200
        assert rule_response.json()["route"] == "rule"

        # The model path fails precisely, and does not pollute the dead-letter log.
        ambiguous_response = client.post("/v1/triage", json=AMBIGUOUS_PAYLOAD)
        assert ambiguous_response.status_code == 503
        assert ambiguous_response.json()["detail"]["error"] == "provider_not_configured"
        assert client.get("/v1/dlq").json()["count"] == 0


def test_openapi_documents_both_endpoints(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    assert "/v1/triage" in schema["paths"]
    assert "/health" in schema["paths"]
    assert schema["info"]["version"]
