"""Bounded retries, full-jitter backoff, and an operable dead-letter queue.

Three responsibilities:

1. **Classified retries.** Retry only what can plausibly heal. ``ProviderError``
   carries ``retryable`` (429/5xx/timeouts yes, 401/400 no); schema failures get
   exactly one more chance; configuration errors are never retried (ADR-0003).
2. **Full-jitter backoff.** ``delay = uniform(0, min(cap, base * factor**n))``,
   which flattens retry herds better than fixed or decorrelated jitter. Tests
   inject a seeded RNG and a no-op sleep, so bounds are asserted without waiting.
3. **An operator surface.** ``python -m src.dlq inspect|replay|purge|quarantine``
   turns the JSONL log into something a human can drive: inspect by reason,
   re-submit through the live API, and quarantine poison messages so one bad
   event cannot block the queue forever.

Every terminal failure carries a structured :class:`ReasonCode`, the event id,
the trace id and the payload digest, so a replay is auditable end to end.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T")

__all__ = [
    "DeadLetterEntry",
    "DeadLetterQueue",
    "ReasonCode",
    "ReplayReport",
    "RetryPolicy",
    "classify_error",
    "main",
    "replay_entries",
    "run_with_retries",
]


class ReasonCode(StrEnum):
    """Stable, machine-readable failure taxonomy."""

    PROVIDER_ERROR = "provider_error"
    SCHEMA_INVALID = "schema_invalid"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    CONFIG_ERROR = "config_error"
    REDIS_UNAVAILABLE = "redis_unavailable"
    N8N_WORKFLOW_ERROR = "n8n_workflow_error"
    UNKNOWN = "unknown"


def classify_error(exc: BaseException) -> ReasonCode:
    """Map an exception to a stable reason code. Never raises."""
    name = type(exc).__name__.lower()
    status = getattr(exc, "status_code", None)
    if status == 429:
        return ReasonCode.RATE_LIMITED
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return ReasonCode.TIMEOUT
    if getattr(exc, "stage", None) in {"empty", "extract", "json", "schema"}:
        return ReasonCode.SCHEMA_INVALID
    if "schema" in name or "validation" in name or "output" in name:
        return ReasonCode.SCHEMA_INVALID
    if "config" in name:
        return ReasonCode.CONFIG_ERROR
    if "redis" in name or "storeunavailable" in name or "connection" in name:
        return ReasonCode.REDIS_UNAVAILABLE
    if "provider" in name:
        return ReasonCode.PROVIDER_ERROR
    return ReasonCode.UNKNOWN


class DeadLetterEntry(BaseModel):
    """One terminal failure, shaped for log shipping and replay tooling."""

    model_config = ConfigDict(extra="forbid")

    failed_at: datetime
    stage: str
    reason: ReasonCode = ReasonCode.UNKNOWN
    error_type: str
    error: str
    attempts: int = Field(ge=1)
    event_id: str | None = None
    source: str | None = None
    trace_id: str | None = None
    payload_digest: str | None = None
    payload: dict[str, Any] | None = None
    raw_output: str | None = None
    """Offending provider text (truncated), kept so a prompt fix can be replayed."""
    traceback_tail: str | None = None
    retryable: bool = True


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff with full jitter."""

    max_attempts: int = 3
    base_delay: float = 0.25
    factor: float = 2.0
    max_delay: float = 8.0
    jitter: float = 1.0
    """1.0 = full jitter (uniform 0..ceiling); 0.0 = deterministic ceiling."""
    retry_on: tuple[type[BaseException], ...] = (Exception,)
    give_up_on: tuple[type[BaseException], ...] = ()

    def ceiling_for(self, attempt: int) -> float:
        return min(self.max_delay, self.base_delay * (self.factor ** max(0, attempt - 1)))

    def delay_for(self, attempt: int, *, rng: random.Random | None = None) -> float:
        """Sleep before retry number ``attempt`` (1-based)."""
        ceiling = self.ceiling_for(attempt)
        if self.jitter <= 0:
            return ceiling
        generator = rng or random
        return max(0.0, generator.uniform(0.0, ceiling) * self.jitter)

    def should_retry(self, exc: BaseException) -> bool:
        if isinstance(exc, self.give_up_on):
            return False
        # Honour a provider's own retryability verdict (401/400 must not be retried).
        if getattr(exc, "retryable", True) is False:
            return False
        return isinstance(exc, self.retry_on)


@dataclass
class ReplayReport:
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    quarantined: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "quarantined": self.quarantined,
            "skipped": self.skipped,
            "errors": self.errors[:20],
        }


class DeadLetterQueue:
    """Thread-safe append-only JSONL store with quarantine and replay."""

    def __init__(self, path: str | Path, *, poison_path: str | Path | None = None, fsync: bool = False) -> None:
        self.path = Path(path)
        self.poison_path = Path(poison_path) if poison_path else self.path.with_suffix(self.path.suffix + ".poison")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._fsync = fsync
        self._size_cache: tuple[tuple[int, int], int] | None = None

    # -- writes ------------------------------------------------------------ #

    def write(self, entry: DeadLetterEntry) -> None:
        line = entry.model_dump_json()
        with self._lock:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                if self._fsync:
                    handle.flush()
            self._size_cache = None
            logger.error(
                "dead_letter stage=%s reason=%s attempts=%s event_id=%s trace_id=%s",
                entry.stage,
                entry.reason,
                entry.attempts,
                entry.event_id,
                entry.trace_id,
            )

    # -- reads ------------------------------------------------------------- #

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
                except ValidationError:
                    logger.warning("skipping unparseable dead-letter line")
        return entries

    def tail(self, limit: int = 20) -> list[DeadLetterEntry]:
        return self.read_all()[-limit:]

    def size(self) -> int:
        """Cached depth: ``/health`` must not re-parse the file on every probe."""
        if not self.path.exists():
            return 0
        stat = self.path.stat()
        fingerprint = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._size_cache is not None and self._size_cache[0] == fingerprint:
                return self._size_cache[1]
        count = sum(1 for line in self.path.open("r", encoding="utf-8") if line.strip())
        with self._lock:
            self._size_cache = (fingerprint, count)
        return count

    @property
    def depth(self) -> int:
        return self.size()

    def stats(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for entry in self.read_all():
            counts[str(entry.reason)] = counts.get(str(entry.reason), 0) + 1
        return counts

    # -- maintenance ------------------------------------------------------- #

    def clear(self) -> None:
        with self._lock:
            self.path.write_text("", encoding="utf-8")
            self._size_cache = None

    def purge(self, *, reason: ReasonCode | None = None) -> int:
        """Delete entries (all, or one reason). Returns how many were removed."""
        with self._lock:
            entries = self.read_all()
            if reason is None:
                removed = len(entries)
                self.clear()
                return removed
            kept = [entry for entry in entries if entry.reason is not reason]
            removed = len(entries) - len(kept)
            self._rewrite(kept)
            return removed

    def remove(self, entries: Iterable[DeadLetterEntry]) -> int:
        """Drop successfully replayed entries from the live queue."""
        with self._lock:
            doomed = list(entries)
            if not doomed:
                return 0
            remaining = [entry for entry in self.read_all() if entry not in doomed]
            self._rewrite(remaining)
            return len(doomed)

    def quarantine(self, entries: Iterable[DeadLetterEntry]) -> int:
        """Move entries to the poison file and drop them from the live queue."""
        with self._lock:
            moved = list(entries)
            if not moved:
                return 0
            with self.poison_path.open("a", encoding="utf-8") as handle:
                for entry in moved:
                    handle.write(entry.model_dump_json() + "\n")
            remaining = [entry for entry in self.read_all() if entry not in moved]
            self._rewrite(remaining)
            return len(moved)

    def _rewrite(self, entries: list[DeadLetterEntry]) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(entry.model_dump_json() + "\n")
        tmp.replace(self.path)
        self._size_cache = None


# --------------------------------------------------------------------------- #
# Retry driver
# --------------------------------------------------------------------------- #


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
    trace_id: str | None = None,
    payload: dict[str, Any] | None = None,
    payload_digest: str | None = None,
    poison_after: int | None = None,
    sleep: Callable[[float], None] | None = time.sleep,
    rng: random.Random | None = None,
) -> T:
    """Run ``operation`` with bounded, full-jitter backoff.

    On terminal failure writes exactly one dead-letter entry (when a queue is
    supplied) and re-raises the last error. ``poison_after`` marks the entry as
    non-retryable once the same event has failed that many times.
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
                "retry stage=%s attempt=%d/%d delay=%.3fs reason=%s",
                stage,
                attempt,
                active_policy.max_attempts,
                delay,
                classify_error(exc),
            )
            if sleep is not None:
                sleep(delay)

    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    assert last_error is not None  # the loop always runs at least once
    retryable = active_policy.should_retry(last_error)
    if dlq is not None:
        dlq.write(
            DeadLetterEntry(
                failed_at=datetime.now(UTC),
                stage=stage,
                reason=classify_error(last_error),
                error_type=type(last_error).__name__,
                error=str(last_error)[:1000],
                attempts=state.attempts,
                event_id=event_id,
                source=source,
                trace_id=trace_id,
                payload_digest=payload_digest,
                payload=payload,
                raw_output=getattr(last_error, "raw", None),
                traceback_tail=_traceback_tail(last_error),
                retryable=retryable and not (poison_after and state.attempts >= poison_after),
            )
        )
    logger.error(
        "operation_failed stage=%s attempts=%d elapsed_ms=%.2f reason=%s error=%s",
        stage,
        state.attempts,
        elapsed_ms,
        classify_error(last_error),
        last_error,
    )
    raise last_error


def _traceback_tail(exc: BaseException, limit: int = 1500) -> str:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return text[-limit:]


# --------------------------------------------------------------------------- #
# Replay engine
# --------------------------------------------------------------------------- #


def replay_entries(
    queue: DeadLetterQueue,
    submit: Callable[[dict[str, Any]], Any],
    *,
    limit: int | None = None,
    max_attempts: int = 3,
    dry_run: bool = False,
    quarantine_on_failure: bool = True,
    log: Callable[[str], None] = print,
) -> ReplayReport:
    """Re-submit dead letters through ``submit``.

    ``submit`` receives the stored payload and must raise on failure. Each entry
    gets up to ``max_attempts`` submissions inside the run; entries that still
    fail are quarantined so one poison event cannot block the queue on the next
    run. Successfully replayed entries are removed from the live queue.
    """
    report = ReplayReport()
    entries = queue.read_all()
    if limit is not None:
        entries = entries[:limit]
    succeeded: list[DeadLetterEntry] = []
    poisoned: list[DeadLetterEntry] = []

    for entry in entries:
        label = entry.event_id or "<no-id>"
        if not entry.payload:
            report.skipped += 1
            log(f"skip  {label} reason={entry.reason} (no payload)")
            continue
        report.attempted += 1
        if dry_run:
            log(f"dry   {label} stage={entry.stage} reason={entry.reason}")
            continue

        last_error: Exception | None = None
        for attempt in range(1, max(1, max_attempts) + 1):
            try:
                submit(entry.payload)
            except Exception as exc:  # noqa: BLE001 - a failed replay is data, not a crash
                last_error = exc
                log(f"fail  {label} attempt={attempt}/{max_attempts}: {type(exc).__name__}: {exc}")
                continue
            succeeded.append(entry)
            report.succeeded += 1
            log(f"ok    {label} replay accepted")
            break

        if last_error is not None:
            report.failed += 1
            report.errors.append(f"{label}: {type(last_error).__name__}: {last_error}")
            if quarantine_on_failure:
                poisoned.append(entry)

    if succeeded:
        queue.remove(succeeded)
    if poisoned:
        report.quarantined = queue.quarantine(poisoned)
    return report


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _http_submitter(url: str, *, token: str | None, timeout: float = 10.0) -> Callable[[dict[str, Any]], Any]:
    import httpx

    endpoint = url.rstrip("/") + "/v1/triage"
    headers = {"content-type": "application/json"}
    if token:
        headers["authorization"] = f"Bearer {token}"

    def submit(payload: dict[str, Any]) -> Any:
        with httpx.Client(timeout=timeout) as client:
            response = client.post(endpoint, json=payload, headers=headers)
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
        return response.json()

    return submit


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m src.dlq", description="Operate the dead-letter queue.")
    parser.add_argument("--path", default=os.getenv("DLQ_PATH", "data/dlq.jsonl"))
    sub = parser.add_subparsers(dest="command", required=True)

    inspect = sub.add_parser("inspect", help="print dead letters")
    inspect.add_argument("--limit", type=int, default=20)
    inspect.add_argument("--reason", default=None, help="filter by reason code")
    inspect.add_argument("--json", action="store_true")

    replay = sub.add_parser("replay", help="re-submit dead letters to a running worker")
    replay.add_argument("--url", default=os.getenv("WORKER_BASE_URL", "http://localhost:8000"))
    replay.add_argument("--token", default=os.getenv("OPS_API_TOKEN") or None)
    replay.add_argument("--limit", type=int, default=None)
    replay.add_argument("--max-attempts", type=int, default=3)
    replay.add_argument("--dry-run", action="store_true")
    replay.add_argument("--no-quarantine", action="store_true")

    purge = sub.add_parser("purge", help="delete entries (all, or one reason)")
    purge.add_argument("--reason", default=None)
    purge.add_argument("--yes", action="store_true")

    quarantine = sub.add_parser("quarantine", help="move poison entries aside")
    quarantine.add_argument("--reason", default=None)
    quarantine.add_argument("--event-id", default=None)

    # Accept --path before *or* after the subcommand; SUPPRESS keeps the global
    # value when the subcommand does not supply one.
    for child in (inspect, replay, purge, quarantine):
        child.add_argument("--path", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    queue = DeadLetterQueue(args.path)

    if args.command == "inspect":
        entries = queue.read_all()
        if args.reason:
            entries = [entry for entry in entries if str(entry.reason) == args.reason]
        entries = entries[-args.limit :]
        if args.json:
            print(json.dumps([entry.model_dump(mode="json") for entry in entries], indent=2))
            return 0
        if not entries:
            print("dead-letter queue is empty")
            return 0
        print(f"{'failed_at':<26} {'reason':<20} {'stage':<10} {'attempts':<8} event_id")
        for entry in entries:
            print(
                f"{entry.failed_at.isoformat():<26} {str(entry.reason):<20} {entry.stage:<10} "
                f"{entry.attempts:<8} {entry.event_id or '-'}"
            )
        print(f"\ndepth={queue.size()} stats={queue.stats()}")
        return 0

    if args.command == "purge":
        if not args.yes:
            confirmed = input(f"purge {queue.size()} entries from {queue.path}? [y/N] ").strip().lower()
            if confirmed not in {"y", "yes"}:
                print("aborted")
                return 1
        removed = queue.purge(reason=ReasonCode(args.reason) if args.reason else None)
        print(f"removed {removed} entries")
        return 0

    if args.command == "quarantine":
        entries = queue.read_all()
        selected = [
            entry
            for entry in entries
            if (args.reason is None or str(entry.reason) == args.reason)
            and (args.event_id is None or entry.event_id == args.event_id)
        ]
        if not selected:
            print("no matching entries")
            return 0
        moved = queue.quarantine(selected)
        print(f"quarantined {moved} entries -> {queue.poison_path}")
        return 0

    if args.command == "replay":
        def progress(message: str) -> None:
            # Progress goes to stderr so stdout stays a machine-readable report.
            print(message, file=sys.stderr)

        if args.dry_run:
            report = replay_entries(queue, lambda _: None, limit=args.limit, dry_run=True, log=progress)
            print(json.dumps(report.as_dict(), indent=2))
            return 0
        submit = _http_submitter(args.url, token=args.token)
        report = replay_entries(
            queue,
            submit,
            limit=args.limit,
            max_attempts=args.max_attempts,
            quarantine_on_failure=not args.no_quarantine,
            log=progress,
        )
        print(json.dumps(report.as_dict(), indent=2))
        return 0 if report.failed == 0 else 2

    return 1  # pragma: no cover - argparse enforces the choices


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    sys.exit(main())
