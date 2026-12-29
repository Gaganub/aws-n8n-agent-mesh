"""Operator-facing DLQ behaviour: inspect, replay, quarantine, purge."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.dlq import (
    DeadLetterEntry,
    DeadLetterQueue,
    ReasonCode,
    ReplayReport,
    RetryPolicy,
    classify_error,
    main,
    replay_entries,
)


def _entry(event_id: str = "evt-1", *, attempts: int = 3, payload: dict | None = None) -> DeadLetterEntry:
    return DeadLetterEntry(
        failed_at=datetime.now(UTC),
        stage="llm",
        reason=ReasonCode.PROVIDER_ERROR,
        error_type="ProviderError",
        error="503 upstream",
        attempts=attempts,
        event_id=event_id,
        trace_id="0123456789abcdef",
        payload=payload if payload is not None else {"event_id": event_id},
    )


def test_inspect_prints_a_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("evt-1"))
    queue.write(_entry("evt-2"))

    assert main(["inspect", "--path", str(queue.path)]) == 0
    output = capsys.readouterr().out
    assert "provider_error" in output
    assert "evt-2" in output
    assert "depth=2" in output


def test_inspect_json_and_reason_filter(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("evt-1"))
    queue.write(
        _entry("evt-2").model_copy(update={"reason": ReasonCode.SCHEMA_INVALID, "error_type": "LLMOutputError"})
    )

    assert main(["inspect", "--path", str(queue.path), "--reason", "schema_invalid", "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)
    assert [entry["event_id"] for entry in entries] == ["evt-2"]


def test_replay_dry_run_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry())

    assert main(["replay", "--path", str(queue.path), "--dry-run"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["attempted"] == 1
    assert queue.size() == 1


def test_replay_success_removes_the_entry(tmp_path: Path) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("evt-1"))
    seen: list[dict] = []

    report = replay_entries(queue, seen.append, log=lambda _: None)

    assert isinstance(report, ReplayReport)
    assert report.succeeded == 1
    assert seen == [{"event_id": "evt-1"}]
    assert queue.size() == 0


def test_replay_failure_quarantines_poison(tmp_path: Path) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("poison"))

    def always_fails(payload: dict) -> None:
        raise RuntimeError("still broken")

    report = replay_entries(queue, always_fails, max_attempts=2, log=lambda _: None)

    assert report.failed == 1
    assert report.quarantined == 1
    assert queue.size() == 0
    poison_lines = queue.poison_path.read_text(encoding="utf-8").splitlines()
    assert len(poison_lines) == 1
    assert json.loads(poison_lines[0])["event_id"] == "poison"


def test_replay_skips_entries_without_payload(tmp_path: Path) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    entry = _entry()
    entry.payload = None
    queue.write(entry)

    report = replay_entries(queue, lambda _: None, log=lambda _: None)

    assert report.skipped == 1
    assert report.attempted == 0
    assert queue.size() == 1


def test_purge_requires_confirmation_and_reports_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("evt-1"))
    queue.write(_entry("evt-2"))

    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert main(["purge", "--path", str(queue.path)]) == 0
    assert "removed 2 entries" in capsys.readouterr().out
    assert queue.size() == 0


def test_purge_aborts_without_confirmation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry())

    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert main(["purge", "--path", str(queue.path)]) == 1
    assert "aborted" in capsys.readouterr().out
    assert queue.size() == 1


def test_quarantine_by_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry("evt-1"))
    queue.write(
        _entry("evt-2").model_copy(update={"reason": ReasonCode.SCHEMA_INVALID, "error_type": "LLMOutputError"})
    )

    assert main(["quarantine", "--path", str(queue.path), "--reason", "schema_invalid"]) == 0
    assert "quarantined 1" in capsys.readouterr().out
    remaining = queue.read_all()
    assert [entry.event_id for entry in remaining] == ["evt-1"]


def test_depth_is_cached_between_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = DeadLetterQueue(tmp_path / "dlq.jsonl")
    queue.write(_entry())
    assert queue.size() == 1

    reads = 0
    original = Path.open

    def counting_open(self: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
        nonlocal reads
        if self == queue.path and args and args[0] == "r":
            reads += 1
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    for _ in range(5):
        assert queue.size() == 1
    assert reads == 0, "a stat-identical probe must not re-parse the file"


def test_reason_codes_are_stable() -> None:
    from src.router import ProviderError
    from src.schemas import LLMOutputError

    assert classify_error(ProviderError("400", status_code=400, retryable=False)) is ReasonCode.PROVIDER_ERROR
    assert classify_error(ProviderError("429", status_code=429)) is ReasonCode.RATE_LIMITED
    assert classify_error(TimeoutError("slow")) is ReasonCode.TIMEOUT
    assert classify_error(LLMOutputError("bad json", stage="json")) is ReasonCode.SCHEMA_INVALID
    assert classify_error(ConnectionError("redis")) is ReasonCode.REDIS_UNAVAILABLE
    assert classify_error(ValueError("what")) is ReasonCode.UNKNOWN


def test_backoff_is_deterministic_with_a_seeded_rng() -> None:
    policy = RetryPolicy(base_delay=0.5, factor=2.0, max_delay=4.0)
    first = [policy.delay_for(attempt, rng=__import__("random").Random(11)) for attempt in (1, 2, 3)]
    second = [policy.delay_for(attempt, rng=__import__("random").Random(11)) for attempt in (1, 2, 3)]
    assert first == second
    ceilings = [policy.ceiling_for(attempt) for attempt in (1, 2, 3)]
    assert all(0 <= delay <= ceiling for delay, ceiling in zip(first, ceilings, strict=True))
