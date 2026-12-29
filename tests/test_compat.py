"""Contract compatibility: payloads written for v1.0 keep validating.

The corpus in ``tests/data/contract_v1.jsonl`` is **frozen**: it is the shape a
deployed n8n workflow sent before ``schema_version`` existed. It may only be
appended to; editing an existing line would silently break the compatibility
guarantee it exists to prove (ADR-0004).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from src.schemas import TriageEvent, TriageResponse, TriageResult

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_V1 = Path(__file__).resolve().parent / "data" / "contract_v1.jsonl"
EVAL_FIXTURES = ROOT / "eval" / "fixtures.jsonl"


def _contract_events() -> list[dict]:
    return [json.loads(line) for line in CONTRACT_V1.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_frozen_v1_events_still_validate() -> None:
    payloads = _contract_events()
    assert len(payloads) >= 5
    for payload in payloads:
        event = TriageEvent.model_validate(payload)
        assert event.schema_version == "1.0"
        assert TriageEvent.model_validate(event.model_dump(mode="json")) == event


def test_v1_events_round_trip_through_json_bytes() -> None:
    for payload in _contract_events():
        encoded = json.dumps(payload).encode()
        event = TriageEvent.model_validate_json(encoded)
        assert event.model_dump(mode="json")["event_id"] == payload["event_id"]


def test_every_eval_fixture_still_validates() -> None:
    lines = [json.loads(line) for line in EVAL_FIXTURES.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "the eval corpus must not be empty"
    for case in lines:
        event = TriageEvent.model_validate(case["event"])
        assert event.schema_version == "1.0"


def test_v1_result_without_schema_version_is_accepted() -> None:
    legacy = {
        "category": "repo_alert",
        "priority": "medium",
        "confidence": 0.71,
        "rationale": "CI failed on main after the dependency bump.",
        "actions": [{"type": "notify", "detail": "Post in #eng-oncall"}],
    }
    result = TriageResult.model_validate(legacy)
    assert result.schema_version == "1.0"


def test_response_echoes_schema_version() -> None:
    event = TriageEvent.model_validate(_contract_events()[0])
    response = TriageResponse(
        event_id=event.event_id,
        source=event.source,
        route="rule",
        provider="prefilter",
        latency_ms=0.2,
        idempotency_key="triage:idem:test:abc",
        result=TriageResult(
            category="digest",
            priority="low",
            confidence=0.8,
            rationale="No action required.",
            actions=[],
        ),
    )
    assert response.schema_version == "1.0"
    assert response.degraded == []
    assert response.trace_id is None


@pytest.mark.parametrize("version", ["0.9", "2.0", "one", ""])
def test_unknown_schema_version_is_rejected(version: str) -> None:
    payload = {**_contract_events()[0], "schema_version": version}
    with pytest.raises(ValidationError):
        TriageEvent.model_validate(payload)


def test_schema_version_is_declared_in_the_json_schema() -> None:
    for model in (TriageEvent, TriageResult, TriageResponse):
        schema = model.model_json_schema()
        assert "schema_version" in schema["properties"]
        assert schema["properties"]["schema_version"]["default"] == "1.0"
