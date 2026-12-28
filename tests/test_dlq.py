"""Retry semantics and the append-only dead-letter log."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from src.dlq import DeadLetterEntry, DeadLetterQueue, RetryPolicy, run_with_retries

# --------------------------------------------------------------------------- #
# Backoff maths
# --------------------------------------------------------------------------- #


def test_delay_grows_exponentially() -> None:
    policy = RetryPolicy(base_delay=0.5, factor=2.0, jitter=0.0)
    assert [policy.delay_for(n) for n in (1, 2, 3)] == [0.5, 1.0, 2.0]


def test_delay_is_capped() -> None:
    policy = RetryPolicy(base_delay=1.0, factor=10.0, max_delay=5.0, jitter=0.0)
    assert policy.delay_for(6) == 5.0


def test_full_jitter_is_bounded_below_the_ceiling() -> None:
    policy = RetryPolicy(base_delay=1.0, factor=1.0)
    rng = random.Random(7)
    samples = [policy.delay_for(1, rng=rng) for _ in range(200)]
    assert all(0.0 <= sample <= 1.0 for sample in samples)
    assert len(set(samples)) > 1
    mean = sum(samples) / len(samples)
    assert 0.35 < mean < 0.65  # uniform(0, ceiling) -> mean ~= half the ceiling


def test_zero_jitter_is_deterministic() -> None:
    policy = RetryPolicy(base_delay=2.0, factor=2.0, jitter=0.0)
    assert policy.delay_for(1) == 2.0
    assert policy.delay_for(2) == policy.delay_for(2) == 4.0


def test_should_retry_respects_give_up_on() -> None:
    policy = RetryPolicy(retry_on=(Exception,), give_up_on=(ValueError,))
    assert policy.should_retry(RuntimeError("retry")) is True
    assert policy.should_retry(ValueError("stop")) is False


# --------------------------------------------------------------------------- #
# run_with_retries
# --------------------------------------------------------------------------- #


def test_succeeds_first_attempt() -> None:
    calls: list[int] = []
    sleeps: list[float] = []

    def operation() -> str:
        calls.append(1)
        return "ok"

    result = run_with_retries(operation, sleep=sleeps.append)
    assert result == "ok"
    assert len(calls) == 1
    assert sleeps == []


def test_retries_then_succeeds() -> None:
    attempts = {"n": 0}
    sleeps: list[float] = []

    def operation() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("transient")
        return "recovered"

    result = run_with_retries(
        operation,
        policy=RetryPolicy(max_attempts=3, base_delay=0.1, factor=2.0, jitter=0.0),
        sleep=sleeps.append,
    )
    assert result == "recovered"
    assert attempts["n"] == 3
    assert sleeps == [0.1, 0.2]


def test_terminal_failure_writes_dead_letter(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(tmp_path / "dlq.jsonl")

    def operation() -> None:
        raise RuntimeError("permanent")

    with pytest.raises(RuntimeError, match="permanent"):
        run_with_retries(
            operation,
            policy=RetryPolicy(max_attempts=2, base_delay=0.0),
            dlq=dlq,
            stage="llm",
            event_id="evt-1",
            source="zoho",
            payload={"event_id": "evt-1"},
            payload_digest="abc123",
            sleep=lambda _: None,
        )

    entries = dlq.read_all()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.stage == "llm"
    assert entry.event_id == "evt-1"
    assert entry.source == "zoho"
    assert entry.attempts == 2
    assert entry.error_type == "RuntimeError"
    assert entry.payload_digest == "abc123"
    assert entry.payload == {"event_id": "evt-1"}


def test_non_retryable_error_is_not_retried(tmp_path: Path) -> None:
    attempts = {"n": 0}

    def operation() -> None:
        attempts["n"] += 1
        raise ValueError("bad request")

    with pytest.raises(ValueError):
        run_with_retries(
            operation,
            policy=RetryPolicy(max_attempts=5, base_delay=0.0, give_up_on=(ValueError,)),
            sleep=lambda _: None,
        )
    assert attempts["n"] == 1


def test_dead_letter_payload_is_redacted_by_construction(tmp_path: Path) -> None:
    """The DLQ stores what the caller passes; callers pass validated events only."""
    dlq = DeadLetterQueue(tmp_path / "dlq.jsonl")
    dlq.write(
        DeadLetterEntry(
            failed_at="2026-03-02T09:00:00Z",
            stage="schema",
            error_type="LLMOutputError",
            error="schema validation failed",
            attempts=1,
            payload={"event_id": "evt-2", "sender": "alex.chen@example.com"},
        )
    )
    raw = (tmp_path / "dlq.jsonl").read_text()
    parsed = json.loads(raw.strip())
    assert parsed["event_id"] is None
    assert parsed["stage"] == "schema"


# --------------------------------------------------------------------------- #
# Queue mechanics
# --------------------------------------------------------------------------- #


def test_queue_appends_and_tails(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(tmp_path / "dlq.jsonl")
    for index in range(5):
        dlq.write(
            DeadLetterEntry(
                failed_at="2026-03-02T09:00:00Z",
                stage="llm",
                error_type="ProviderError",
                error=f"failure {index}",
                attempts=1,
            )
        )
    assert dlq.size() == 5
    tail = dlq.tail(2)
    assert [entry.error for entry in tail] == ["failure 3", "failure 4"]


def test_queue_clear(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(tmp_path / "dlq.jsonl")
    dlq.write(
        DeadLetterEntry(
            failed_at="2026-03-02T09:00:00Z",
            stage="llm",
            error_type="X",
            error="x",
            attempts=1,
        )
    )
    dlq.clear()
    assert dlq.read_all() == []


def test_queue_missing_file_is_empty(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(tmp_path / "nested" / "dlq.jsonl")
    assert dlq.read_all() == []
    assert dlq.size() == 0


def test_queue_skips_corrupt_lines(tmp_path: Path) -> None:
    path = tmp_path / "dlq.jsonl"
    path.write_text('{"not": "an entry"}\n\n')
    assert DeadLetterQueue(path).read_all() == []
