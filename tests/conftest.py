"""Shared fixtures. No test touches the network, Redis, or a real LLM."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.api import create_app
from src.dlq import DeadLetterQueue, RetryPolicy
from src.pipeline import TriagePipeline
from src.prefilter import InMemoryDedupeStore, Prefilter
from src.router import LLMRouter, ReplayProvider
from src.schemas import TriageEvent
from src.settings import Settings

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_PATH = REPO_ROOT / "eval" / "fixtures.jsonl"
WORKFLOW_DIR = REPO_ROOT / "workflows"


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def fixtures_payload() -> list[dict[str, Any]]:
    with FIXTURES_PATH.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


@pytest.fixture
def make_event() -> Callable[..., TriageEvent]:
    def factory(**overrides: Any) -> TriageEvent:
        payload: dict[str, Any] = {
            "source": "zoho",
            "event_id": "test-event-1",
            "received_at": datetime(2026, 3, 2, 9, 0, tzinfo=UTC),
            "sender": "alex.chen@example.com",
            "subject": "Quarterly planning notes",
            "body": "Attaching the notes from Tuesday.",
            "labels": [],
            "metadata": {},
        }
        payload.update(overrides)
        return TriageEvent.model_validate(payload)

    return factory


@pytest.fixture
def replay_router() -> LLMRouter:
    return LLMRouter([ReplayProvider()])


@pytest.fixture
def prefilter() -> Prefilter:
    return Prefilter(store=InMemoryDedupeStore())


@pytest.fixture
def pipeline(prefilter: Prefilter, replay_router: LLMRouter, tmp_path: Path) -> TriagePipeline:
    return TriagePipeline(
        prefilter,
        replay_router,
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
        retry_policy=RetryPolicy(max_attempts=2, base_delay=0.0, max_delay=0.0),
    )


@pytest.fixture
def client(pipeline: TriagePipeline) -> TestClient:
    app = create_app(settings=Settings.from_env({}), pipeline=pipeline)
    with TestClient(app) as test_client:
        yield test_client
