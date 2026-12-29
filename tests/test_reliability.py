"""Reliability guarantees: atomic claims, degraded mode, and lease recovery.

These tests encode the invariants from ADR-0001 (two-phase idempotency) and
ADR-0002 (fail-open with an explicit signal). They use ``fakeredis`` so the
real ``SET NX EX`` path is exercised without a server, and an in-process ASGI
transport so concurrency is real rather than mocked.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.dlq import DeadLetterQueue, ReasonCode, RetryPolicy
from src.pipeline import DuplicateInFlight, PipelineError, TriagePipeline
from src.prefilter import (
    ClaimStatus,
    InMemoryDedupeStore,
    Prefilter,
    PrefilterConfig,
    RedisDedupeStore,
    ResilientDedupeStore,
    make_store,
)
from src.router import Completion, LLMRouter, ProviderError
from src.schemas import TriageEvent
from src.settings import Settings

RESULT_JSON = json.dumps(
    {
        "category": "digest",
        "priority": "low",
        "confidence": 0.82,
        "rationale": "Weekly summary with no action required.",
        "actions": [{"type": "archive", "detail": "File under digests."}],
    }
)


def _event(body: str = "Quarterly planning notes, no action needed.") -> dict[str, Any]:
    return {
        "event_id": f"evt-{abs(hash(body)) % 10_000}",
        "source": "outlook",
        "sender": "someone@example.com",
        "subject": "Planning notes",
        "body": body,
    }


class CountingProvider:
    """Records calls and holds the lease long enough for races to be observable."""

    name = "counting"
    model = "counting-1"

    def __init__(self, *, delay: float = 0.08, error: Exception | None = None) -> None:
        self.calls = 0
        self._delay = delay
        self._error = error
        self._lock = threading.Lock()

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        with self._lock:
            self.calls += 1
        time.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return Completion(
            text=RESULT_JSON,
            provider=self.name,
            model=self.model,
            input_tokens=120,
            output_tokens=40,
            latency_ms=self._delay * 1000,
        )


def _pipeline(
    store: Any,
    provider: Any,
    tmp_path: Path,
    *,
    max_attempts: int = 2,
    lease_seconds: int = 60,
) -> TriagePipeline:
    return TriagePipeline(
        Prefilter(store, rules=(), config=PrefilterConfig(lease_seconds=lease_seconds)),
        LLMRouter([provider], configured=True, max_attempts=1),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
        retry_policy=RetryPolicy(max_attempts=max_attempts, base_delay=0.0, jitter=0.0),
    )


def _app(pipeline: TriagePipeline, tmp_path: Path):
    settings = Settings.from_env({"DLQ_PATH": str(tmp_path / "dlq.jsonl"), "METRICS_ENABLED": "false"})
    return create_app(settings=settings, pipeline=pipeline)


# --------------------------------------------------------------------------- #
# Concurrency: exactly one model call for 50 simultaneous identical events
# --------------------------------------------------------------------------- #


def test_fifty_concurrent_requests_call_the_model_once(tmp_path: Path) -> None:
    fake = fakeredis.FakeRedis(decode_responses=True)
    store = make_store(None, client=fake)
    provider = CountingProvider()
    pipeline = _pipeline(store, provider, tmp_path)
    app = _app(pipeline, tmp_path)
    payload = _event()

    async def scenario() -> list[httpx.Response]:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://worker") as client:
                return await asyncio.gather(
                    *(client.post("/v1/triage", json=payload) for _ in range(50))
                )

    responses = asyncio.run(scenario())
    statuses = [response.status_code for response in responses]

    assert provider.calls == 1, f"expected exactly one model call, saw {provider.calls}"
    assert set(statuses) <= {200, 409}, f"unexpected statuses: {sorted(set(statuses))}"

    # Two legitimate 200s exist, and the split between them is timing-dependent:
    #   * exactly one request wins the lease and pays for the model (duplicate=false,
    #     route="llm");
    #   * a request that arrives after the winner persisted its result is served
    #     from the cache (duplicate=true, route="cache") -- also a 200, and also
    #     zero tokens;
    #   * everything in between collides with the live lease (409).
    # Asserting "one 200 and 49 409s" would be asserting a race outcome; with the
    # threadpool raised to WORKER_THREADS this window becomes reachable in tests.
    winners = [r for r in responses if r.status_code == 200 and r.json()["duplicate"] is False]
    cached = [r for r in responses if r.status_code == 200 and r.json()["duplicate"] is True]
    in_flight = [r for r in responses if r.status_code == 409]

    assert len(winners) == 1
    assert len(winners) + len(cached) + len(in_flight) == 50
    assert winners[0].json()["route"] == "llm"
    assert winners[0].json()["degraded"] == []
    assert all(r.json()["route"] == "cache" for r in cached)
    assert all(r.json()["detail"]["error"] == "duplicate_in_flight" for r in in_flight)
    assert all(r.headers["retry-after"] == "15" for r in in_flight)


def test_completed_duplicate_is_served_from_cache_without_a_model_call(tmp_path: Path) -> None:
    fake = fakeredis.FakeRedis(decode_responses=True)
    store = make_store(None, client=fake)
    provider = CountingProvider(delay=0.0)
    pipeline = _pipeline(store, provider, tmp_path)
    event = TriageEvent.model_validate(_event())

    first, _ = pipeline.triage(event)
    second, _ = pipeline.triage(event)

    assert provider.calls == 1
    assert first.route.value == "llm"
    assert second.route.value == "cache"
    assert second.duplicate is True
    assert second.result.category == first.result.category


# --------------------------------------------------------------------------- #
# Lease semantics: a crash must not park an event for the whole TTL
# --------------------------------------------------------------------------- #


def test_failed_work_releases_the_lease_immediately(tmp_path: Path) -> None:
    store = make_store(None, client=fakeredis.FakeRedis(decode_responses=True))
    provider = CountingProvider(delay=0.0, error=ProviderError("401 unauthorized", retryable=False))
    pipeline = _pipeline(store, provider, tmp_path)
    event = TriageEvent.model_validate(_event())

    with pytest.raises(PipelineError):
        pipeline.triage(event)

    # The lease is gone: the next delivery can be processed instead of a 7-day 409.
    retry = pipeline.prefilter.claim(event)
    assert retry.status is ClaimStatus.CLAIMED
    pipeline.prefilter.release(retry.key)

    provider._error = None
    response, _ = pipeline.triage(event)
    assert response.route.value == "llm"
    assert response.duplicate is False


def test_expired_lease_allows_reprocessing(tmp_path: Path) -> None:
    store = InMemoryDedupeStore()
    prefilter = Prefilter(store, rules=(), config=PrefilterConfig(lease_seconds=0))
    event = TriageEvent.model_validate(_event())

    assert prefilter.claim(event).status is ClaimStatus.CLAIMED
    assert prefilter.claim(event).status is ClaimStatus.CLAIMED  # zero-second lease expired


def test_in_flight_duplicate_reports_a_retry_hint(tmp_path: Path) -> None:
    store = make_store(None, client=fakeredis.FakeRedis(decode_responses=True))
    prefilter = Prefilter(store, rules=(), config=PrefilterConfig(lease_seconds=60))
    event = TriageEvent.model_validate(_event())
    prefilter.claim(event)

    decision = prefilter.claim(event)
    assert decision.status is ClaimStatus.IN_FLIGHT
    assert decision.retry_after_seconds >= 1
    assert decision.cached is None


# --------------------------------------------------------------------------- #
# Redis dies mid-flight: fail-open with a visible flag, never a 500
# --------------------------------------------------------------------------- #


class FlakyRedis:
    """Minimal client wrapper that can start failing on demand."""

    def __init__(self) -> None:
        self._inner = fakeredis.FakeRedis(decode_responses=True)
        self.dead = False

    def _guard(self) -> None:
        if self.dead:
            raise ConnectionError("redis connection reset by peer")

    def set(self, *args: Any, **kwargs: Any) -> Any:
        self._guard()
        return self._inner.set(*args, **kwargs)

    def get(self, *args: Any, **kwargs: Any) -> Any:
        self._guard()
        return self._inner.get(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        self._guard()
        return self._inner.delete(*args, **kwargs)

    def ping(self) -> bool:
        self._guard()
        return True

    def close(self) -> None:
        self._inner.close()


def _resilient(fake: FlakyRedis, *, fail_mode: str = "open") -> ResilientDedupeStore:
    return ResilientDedupeStore(
        RedisDedupeStore(client=fake),
        InMemoryDedupeStore(),
        fail_mode=fail_mode,
        failure_threshold=1,
        cooldown_seconds=60,
    )


def test_redis_death_mid_flight_keeps_serving_and_flags_degradation(tmp_path: Path) -> None:
    fake = FlakyRedis()
    store = _resilient(fake)
    provider = CountingProvider(delay=0.0)
    pipeline = _pipeline(store, provider, tmp_path)
    app = _app(pipeline, tmp_path)

    with TestClient(app) as client:
        first = client.post("/v1/triage", json=_event("first event body"))
        assert first.status_code == 200
        assert first.json()["degraded"] == []

        fake.dead = True
        second = client.post("/v1/triage", json=_event("second event body"))
        health = client.get("/health")

    assert second.status_code == 200, "a cache outage must not become a 500"
    body = second.json()
    assert body["degraded"] == ["dedupe_fallback_memory"]
    assert body["route"] == "llm"
    assert health.status_code == 200
    assert health.json()["status"] == "degraded"
    assert health.json()["dedupe_backend"] == "memory"


def test_fail_closed_mode_answers_503_not_500(tmp_path: Path) -> None:
    fake = FlakyRedis()
    fake.dead = True
    store = _resilient(fake, fail_mode="closed")
    pipeline = _pipeline(store, CountingProvider(delay=0.0), tmp_path)
    app = _app(pipeline, tmp_path)

    with TestClient(app) as client:
        response = client.post("/v1/triage", json=_event())
        health = client.get("/health")

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "dedupe_unavailable"
    assert response.headers["retry-after"] == "5"
    assert health.json()["status"] == "degraded"
    assert health.json()["dedupe_backend"] == "unavailable"


def test_circuit_breaker_stops_calling_a_dead_backend() -> None:
    fake = FlakyRedis()
    store = _resilient(fake)
    assert store.claim("warmup", 60) is True

    attempts = 0
    original_set = fake.set

    def counting_set(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        return original_set(*args, **kwargs)

    fake.set = counting_set  # type: ignore[method-assign]
    fake.dead = True

    assert store.claim("probe", 60) is True  # one failed probe opens the breaker
    assert attempts == 1
    for index in range(5):
        assert store.claim(f"key-{index}", 60) is True  # served by the fallback

    assert attempts == 1, "the breaker must skip the dead primary during its cooldown"
    assert store.degraded_reasons() == ["dedupe_fallback_memory"]


# --------------------------------------------------------------------------- #
# Retry classification: never retry what cannot heal
# --------------------------------------------------------------------------- #


def test_non_retryable_provider_error_is_called_once(tmp_path: Path) -> None:
    provider = CountingProvider(delay=0.0, error=ProviderError("401 unauthorized", retryable=False))
    pipeline = _pipeline(make_store(None), provider, tmp_path, max_attempts=3)

    with pytest.raises(PipelineError) as excinfo:
        pipeline.triage(TriageEvent.model_validate(_event()))

    assert provider.calls == 1
    assert excinfo.value.reason == str(ReasonCode.PROVIDER_ERROR)


def test_retryable_provider_error_is_retried_up_to_the_ceiling(tmp_path: Path) -> None:
    provider = CountingProvider(delay=0.0, error=ProviderError("503 upstream", retryable=True))
    pipeline = _pipeline(make_store(None), provider, tmp_path, max_attempts=3)

    with pytest.raises(PipelineError):
        pipeline.triage(TriageEvent.model_validate(_event()))

    assert provider.calls == 3


def test_dead_letter_entry_carries_reason_and_trace(tmp_path: Path) -> None:
    provider = CountingProvider(delay=0.0, error=TimeoutError("provider timed out"))
    pipeline = _pipeline(make_store(None), provider, tmp_path, max_attempts=2)

    with pytest.raises(PipelineError):
        pipeline.triage(TriageEvent.model_validate(_event()), trace_id="0123456789abcdef")

    entries = pipeline.dlq.read_all()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.reason is ReasonCode.TIMEOUT
    assert entry.trace_id == "0123456789abcdef"
    assert entry.attempts == 2
    assert entry.payload is not None
    assert entry.payload_digest


def test_duplicate_in_flight_exposes_retry_after() -> None:
    error = DuplicateInFlight("triage:idem:key", retry_after_seconds=7)
    assert error.retry_after_seconds == 7
