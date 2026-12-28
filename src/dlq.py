"""Bounded retries with exponential backoff and an append-only dead-letter log.

The rule of thumb this encodes: **retry only what can plausibly heal** (429s,
5xx, timeouts, malformed model output) and stop fast on what cannot (401, bad
request). Every exhausted attempt lands in a JSONL dead-letter file that an
operator -- or an n8n error workflow -- can replay later.

Backoff is ``base_delay * factor**(attempt-1)``, capped at ``max_delay``, with
proportional jitter so a fleet of workers does not retry in lockstep.
"""

from __future__ import annotations

import logging
import random
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

T = TypeVar("T")

__all__ = [
    "DeadLetterEntry",
    "DeadLetterQueue",
    "RetryPolicy",
    "RetrySummary",
    "run_with_retries",
]


class DeadLetterEntry(BaseModel):
    """One terminal failure, shaped for log shipping and replay tooling."""

    model_config = ConfigDict(extra="forbid")

    failed_at: datetime
    event_id: str | None = None
    source: str | None = None
    stage: str
    error_type: str
    error: str
    attempts: int = Field(ge=1)
    payload_digest: str | None = None
    payload: dict[str, Any] | None = None
    traceback_tail: str | None = None


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff."""

    max_attempts: int = 3
    base_delay: float = 0.25
    factor: float = 2.0
    max_delay: float = 8.0
    jitter: float = 0.15
    retry_on: tuple[type[BaseException], ...] = (Exception,)
    give_up_on: tuple[type[BaseException], ...] = ()

    def delay_for(self, attempt: int, *, rng: random.Random | None = None) -> float:
        """Sleep before retry number ``attempt`` (1-based)."""
        raw = min(self.max_delay, self.base_delay * (self.factor ** max(0, attempt - 1)))
        if self.jitter <= 0:
            return raw
        generator = rng or random
        return max(0.0, raw * (1 + generator.uniform(-self.jitter, self.jitter)))

    def should_retry(self, exc: BaseException) -> bool:
        if isinstance(exc, self.give_up_on):
            return False
        return isinstance(exc, self.retry_on)


@dataclass
class RetrySummary:
    attempts: int
    succeeded: bool
    elapsed_ms: float
    error: str | None = None


class DeadLetterQueue:
    """Thread-safe append-only JSONL store of terminal failures."""

    def __init__(self, path: str | Path, *, fsync: bool = False) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fsync = fsync

    def write(self, entry: DeadLetterEntry) -> None:
        line = entry.model_dump_json()
        with self._lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                if self._fsync:
                    handle.flush()
            logger.error(
                "dead_letter stage=%s error_type=%s attempts=%s event_id=%s",
                entry.stage,
                entry.error_type,
                entry.attempts,
                entry.event_id,
            )

    def read_all(self) -> list[DeadLetterEntry]:
        if not self.path.exists():
            return []
        entries: list[DeadLetterEntry] = []
        with self._lock, self.path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(DeadLetterEntry.model_validate_json(line))
                except Exception:  # pragma: no cover - corrupt line tolerance
                    logger.warning("skipping unparseable dead-letter line")
        return entries

    def tail(self, limit: int = 20) -> list[DeadLetterEntry]:
        entries = self.read_all()
        return entries[-limit:]

    def size(self) -> int:
        return len(self.read_all())

    def clear(self) -> None:
        with self._lock:
            self.path.write_text("", encoding="utf-8")


@dataclass
class _AttemptState:
    attempts: int = 0
    delays: list[float] = field(default_factory=list)


def run_with_retries(
    operation: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    dlq: DeadLetterQueue | None = None,
    stage: str = "unknown",
    event_id: str | None = None,
    source: str | None = None,
    payload: dict[str, Any] | None = None,
    payload_digest: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> T:
    """Run ``operation`` with bounded backoff.

    On success returns the value. On terminal failure writes exactly one
    dead-letter entry (when a queue is supplied) and re-raises the last error.
    """
    active_policy = policy or RetryPolicy()
    state = _AttemptState()
    started = time.perf_counter()
    last_error: BaseException | None = None

    for attempt in range(1, active_policy.max_attempts + 1):
        state.attempts = attempt
        try:
            return operation()
        except BaseException as exc:  # noqa: BLE001 - deliberate boundary
            last_error = exc
            terminal = not active_policy.should_retry(exc) or attempt >= active_policy.max_attempts
            if terminal:
                break
            delay = active_policy.delay_for(attempt, rng=rng)
            state.delays.append(delay)
            logger.warning(
                "retry stage=%s attempt=%d/%d delay=%.3fs error=%s",
                stage,
                attempt,
                active_policy.max_attempts,
                delay,
                exc,
            )
            if sleep is not None:
                sleep(delay)

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    assert last_error is not None  # loop always runs at least once
    if dlq is not None:
        dlq.write(
            DeadLetterEntry(
                failed_at=datetime.now(UTC),
                event_id=event_id,
                source=source,
                stage=stage,
                error_type=type(last_error).__name__,
                error=str(last_error)[:1000],
                attempts=state.attempts,
                payload_digest=payload_digest,
                payload=payload,
                traceback_tail=_traceback_tail(last_error),
            )
        )
    logger.error(
        "operation_failed stage=%s attempts=%d elapsed_ms=%.2f error=%s",
        stage,
        state.attempts,
        elapsed_ms,
        last_error,
    )
    raise last_error


def _traceback_tail(exc: BaseException, limit: int = 1500) -> str:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return text[-limit:]
