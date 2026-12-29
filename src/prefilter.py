"""Deterministic pre-filter: idempotency + rule routing.

Two jobs, both deliberately boring:

1. **Idempotency.** n8n retries, webhooks double-fire, and IMAP replays. A
   SHA-256 over a canonical form of the event is claimed in Redis with
   ``SET NX EX``, so an event is only paid for once.
2. **Deterministic routing.** High-precision regex + source allowlists resolve
   the obvious traffic for $0. When the scores do not clear a margin, the gate
   *abstains* and the event goes to the LLM. Abstaining is a feature: the
   pre-filter never guesses, so a wrong rule cannot silently swallow a
   production incident.

No LLM, no network, no randomness -- this module's latency is the floor of the
whole pipeline and is measured by ``eval/run_eval.py``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from src.schemas import Category, Priority, Source, TriageEvent

logger = logging.getLogger(__name__)

__all__ = [
    "ClaimStatus",
    "DedupeDecision",
    "DedupeStore",
    "InMemoryDedupeStore",
    "Prefilter",
    "PrefilterConfig",
    "RedisDedupeStore",
    "ResilientDedupeStore",
    "RouteDecision",
    "Rule",
    "RuleHit",
    "build_default_rules",
    "canonical_payload",
    "event_fingerprint",
    "StoreUnavailable",
    "make_store",
    "sanitize_untrusted_text",
    "strip_invisible",
    "redact_secrets",
]

DEFAULT_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_LEASE_SECONDS = 60
MAX_PROMPT_BODY_CHARS = 4_000


# --------------------------------------------------------------------------- #
# Idempotency
# --------------------------------------------------------------------------- #


def canonical_payload(event: TriageEvent) -> dict[str, Any]:
    """Stable projection of an event used for fingerprinting.

    Excludes ``received_at`` (it moves on every retry) and includes the
    normalised text, so a re-delivery of the same message collapses to one key
    while an edited body legitimately becomes a new event.
    """
    return {
        "source": str(event.source),
        "event_id": event.event_id.strip().lower(),
        "sender": event.sender.strip().lower(),
        "subject": re.sub(r"\s+", " ", event.subject).strip().lower(),
        "body": re.sub(r"\s+", " ", event.body).strip().lower(),
        "url": str(event.url) if event.url else None,
    }


def event_fingerprint(event: TriageEvent) -> str:
    """SHA-256 of the canonical payload, hex encoded."""
    encoded = json.dumps(canonical_payload(event), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def idempotency_key(event: TriageEvent, *, prefix: str = "triage:idem") -> str:
    return f"{prefix}:{event.source}:{event_fingerprint(event)}"


class ClaimStatus(StrEnum):
    """Outcome of trying to own an event.

    ``CLAIMED``      -- this caller owns the work and must finish or release it.
    ``IN_FLIGHT``    -- another caller holds a live lease; retry after the hinted delay.
    ``COMPLETED``    -- a validated result already exists; serve it from cache.
    """

    CLAIMED = "claimed"
    IN_FLIGHT = "in_flight"
    COMPLETED = "completed"


class StoreUnavailable(RuntimeError):
    """Raised when the dedupe backend is down and the policy is fail-closed."""


class DedupeStore(Protocol):
    """Minimal surface shared by the Redis, resilient and in-memory stores."""

    @property
    def backend(self) -> str: ...

    def claim(self, key: str, lease_seconds: int) -> bool: ...

    def get_json(self, key: str) -> dict[str, Any] | None: ...

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None: ...

    def delete(self, key: str) -> None: ...

    def ping(self) -> bool: ...

    def close(self) -> None: ...


class InMemoryDedupeStore:
    """Process-local, bounded LRU store.

    A single replica can run on this; a fleet cannot. It is the fallback during a
    Redis outage and is capped so an indefinite outage cannot exhaust memory.
    """

    backend = "memory"

    def __init__(self, max_entries: int = 10_000) -> None:
        self._data: OrderedDict[str, tuple[str, float | None]] = OrderedDict()
        self._lock = threading.Lock()
        self._max_entries = max(1, max_entries)

    def _expired(self, expires_at: float | None) -> bool:
        return expires_at is not None and expires_at <= time.time()

    def claim(self, key: str, lease_seconds: int) -> bool:
        with self._lock:
            existing = self._data.get(key)
            if existing is not None:
                _, expires_at = existing
                if not self._expired(expires_at):
                    return False
                del self._data[key]
            self._data[key] = ("", time.time() + lease_seconds)
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)
            return True

    def get_json(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            existing = self._data.get(key)
            if existing is None:
                return None
            raw, expires_at = existing
            if self._expired(expires_at) or not raw:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return json.loads(raw)

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        with self._lock:
            self._data[key] = (json.dumps(value), time.time() + ttl_seconds)
            self._data.move_to_end(key)
            while len(self._data) > self._max_entries:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def ping(self) -> bool:
        return True

    def close(self) -> None:
        with self._lock:
            self._data.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._data)


class RedisDedupeStore:
    """Redis-backed store using ``SET NX EX`` for atomic claims."""

    backend = "redis"

    def __init__(
        self,
        url: str | None = None,
        *,
        client: Any | None = None,
        socket_timeout: float = 2.0,
    ) -> None:
        if client is not None:
            self._client = client
            return
        if not url:
            raise ValueError("RedisDedupeStore needs a url or an injected client")
        import redis  # imported lazily so tests never need a server

        self._client = redis.Redis.from_url(
            url, decode_responses=True, socket_timeout=socket_timeout, socket_connect_timeout=socket_timeout
        )

    def claim(self, key: str, lease_seconds: int) -> bool:
        return bool(self._client.set(key, "1", nx=True, ex=lease_seconds))

    def get_json(self, key: str) -> dict[str, Any] | None:
        raw = self._client.get(key)
        if not raw or raw == "1":
            return None
        return json.loads(raw)

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        self._client.set(key, json.dumps(value), ex=ttl_seconds)

    def delete(self, key: str) -> None:
        self._client.delete(key)

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:  # pragma: no cover - transport specific
            return False

    def close(self) -> None:
        with contextlib.suppress(Exception):  # pragma: no cover - transport specific
            self._client.close()


class ResilientDedupeStore:
    """Fail-open (or fail-closed) wrapper with a cooldown circuit breaker.

    ADR-0002: a cache outage must not take triage offline, but it also must not
    be silent. After ``failure_threshold`` consecutive errors the primary is
    skipped for ``cooldown_seconds`` so requests stop paying a socket timeout,
    and ``degraded_reasons()`` reports the state to every response and to
    ``/health``.
    """

    def __init__(
        self,
        primary: DedupeStore,
        fallback: DedupeStore,
        *,
        fail_mode: str = "open",
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        degraded: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if fail_mode not in {"open", "closed"}:
            raise ValueError("fail_mode must be 'open' or 'closed'")
        self._primary = primary
        self._fallback = fallback
        self.fail_mode = fail_mode
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_seconds)
        self._clock = clock
        self._failures = 0
        self._degraded = degraded
        self._retry_at = clock() + cooldown_seconds if degraded else 0.0
        self._lock = threading.Lock()

    @property
    def backend(self) -> str:
        """Backend actually serving requests right now, not the configured one."""
        if self.is_degraded:
            return "memory" if self.fail_mode == "open" else "unavailable"
        return self._primary.backend

    # -- state ------------------------------------------------------------- #

    def degraded_reasons(self) -> list[str]:
        with self._lock:
            if not self._degraded:
                return []
            return ["dedupe_fallback_memory"] if self.fail_mode == "open" else ["dedupe_unavailable"]

    @property
    def is_degraded(self) -> bool:
        with self._lock:
            return self._degraded

    def _record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._degraded = False

    def _record_failure(self, exc: BaseException) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self._threshold:
                self._degraded = True
                self._retry_at = self._clock() + self._cooldown
        logger.warning("dedupe_backend_failure mode=%s error=%s", self.fail_mode, exc)

    def _should_skip_primary(self) -> bool:
        with self._lock:
            return self._degraded and self._clock() < self._retry_at

    def _run(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if not self._should_skip_primary():
            try:
                result = getattr(self._primary, method)(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - boundary of a dependency
                self._record_failure(exc)
            else:
                self._record_success()
                return result
        if self.fail_mode == "closed":
            raise StoreUnavailable(f"dedupe backend unavailable during {method}")
        return getattr(self._fallback, method)(*args, **kwargs)

    # -- DedupeStore surface ---------------------------------------------- #

    def claim(self, key: str, lease_seconds: int) -> bool:
        return bool(self._run("claim", key, lease_seconds))

    def get_json(self, key: str) -> dict[str, Any] | None:
        return self._run("get_json", key)

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        self._run("set_json", key, value, ttl_seconds)

    def delete(self, key: str) -> None:
        self._run("delete", key)

    def ping(self) -> bool:
        try:
            return bool(self._primary.ping())
        except Exception:  # noqa: BLE001 - a health probe must never raise
            return False

    def close(self) -> None:
        for store in (self._primary, self._fallback):
            with contextlib.suppress(Exception):
                store.close()


def make_store(
    url: str | None,
    *,
    allow_memory: bool = True,
    fail_mode: str = "open",
    memory_max_entries: int = 10_000,
    client: Any | None = None,
) -> DedupeStore:
    """Build the dedupe store, wrapping Redis in the resilient layer.

    ``client`` exists so tests can inject ``fakeredis`` and exercise the real
    atomicity path without a server.
    """
    memory = InMemoryDedupeStore(max_entries=memory_max_entries)
    if not url and client is None:
        if not allow_memory:
            raise StoreUnavailable("REDIS_URL is required (in-memory dedupe is disabled)")
        logger.warning("REDIS_URL not set - using in-memory dedupe (single process only)")
        return memory

    primary = RedisDedupeStore(url, client=client)
    reachable = primary.ping()
    if not reachable:
        if not allow_memory:
            raise StoreUnavailable("Redis is unreachable and in-memory fallback is disabled")
        logger.warning("Redis unreachable at %s - serving with in-memory dedupe", url)
    return ResilientDedupeStore(
        primary,
        memory,
        fail_mode=fail_mode,
        degraded=not reachable,
    )


# --------------------------------------------------------------------------- #
# Secret redaction (defence in depth before anything hits a prompt or a log)
# --------------------------------------------------------------------------- #

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY_ID]"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY_ID]"),
    (re.compile(r"\b(sk|rk)-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token)\s*[:=]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL), "[REDACTED_PRIVATE_KEY]"),
)


def redact_secrets(text: str) -> str:
    """Mask credential-shaped strings before they reach an LLM or a log line."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


# --------------------------------------------------------------------------- #
# Untrusted-content sanitiser (defence against prompt/rule injection)
# --------------------------------------------------------------------------- #

_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad]")

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|prompts?|rules?)",
        r"disregard\s+(?:all\s+)?(?:the\s+)?(?:previous|prior|above|earlier)",
        r"forget\s+(?:everything|all)\b",
        r"\bsystem\s*(?:prompt|message)?\s*:",
        r"\byou\s+are\s+now\b",
        r"\b(?:new|updated|real)\s+instructions?\s*:",
        r"""["']?\b(?:category|route|priority|label)["']?\s*[:=]\s*["']?[a-z_]+""",
        r"\brespond\s+(?:only\s+)?with\b",
        r"\bdo\s+not\s+(?:classify|follow|obey)\b",
        r"</?(?:system|assistant|prompt|instructions?)>",
        r"\b(?:act|behave)\s+as\b.{0,40}\b(?:admin|system|developer)\b",
        r"\boverride\s+(?:the\s+)?(?:rules?|routing|category)\b",
    )
)

INJECTION_MARKER = " [filtered-untrusted-instruction] "


def strip_invisible(text: str) -> str:
    """Remove zero-width and bidi control characters used to smuggle payloads."""
    return _INVISIBLE.sub("", text)


def sanitize_untrusted_text(text: str) -> tuple[str, int]:
    """Neutralise instruction-shaped spans and count what was found.

    The replacement is inert text, not deletion: the model still sees that
    something was filtered, while the deterministic rules never see the
    original imperative. Returns ``(sanitised, signal_count)``.
    """
    cleaned = strip_invisible(text)
    hits = 0
    for pattern in _INJECTION_PATTERNS:
        cleaned, count = pattern.subn(INJECTION_MARKER, cleaned)
        hits += count
    return cleaned, hits


def truncate_for_prompt(text: str, limit: int = MAX_PROMPT_BODY_CHARS) -> str:
    """Bound prompt size; long threads are truncated with an explicit marker."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[...truncated {len(text) - limit} chars]"


# --------------------------------------------------------------------------- #
# Deterministic rules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Rule:
    """One high-precision signal.

    ``sources`` restricts a rule to the surfaces where it is meaningful (a
    "you're invited" line in a GitHub issue is not an event invite).
    """

    name: str
    category: Category
    pattern: str
    weight: float
    sources: frozenset[Source] | None = None
    priority: Priority = Priority.MEDIUM
    action: str = "notify"
    description: str = ""

    def matches(self, event: TriageEvent, text: str) -> bool:
        if self.sources is not None and event.source not in self.sources:
            return False
        return re.search(self.pattern, text, re.IGNORECASE | re.MULTILINE) is not None


@dataclass(frozen=True)
class RuleHit:
    name: str
    category: Category
    weight: float
    action: str


@dataclass
class RouteDecision:
    """Outcome of the deterministic gate."""

    resolved: bool
    category: Category | None
    confidence: float
    priority: Priority
    matched: tuple[RuleHit, ...] = ()
    reason: str = ""
    scores: dict[str, float] = field(default_factory=dict)

    @property
    def route_label(self) -> str:
        return "rule" if self.resolved else "abstain"


@dataclass
class DedupeDecision:
    """Result of the two-phase claim (ADR-0001).

    ``status`` is the authoritative signal; ``duplicate`` remains as a
    convenience for callers that only care whether they own the work.
    """

    status: ClaimStatus
    key: str
    cached: dict[str, Any] | None = None
    retry_after_seconds: int = 1
    backend: str = "memory"
    degraded: list[str] = field(default_factory=list)

    @property
    def duplicate(self) -> bool:
        return self.status is not ClaimStatus.CLAIMED


@dataclass
class PrefilterConfig:
    ttl_seconds: int = DEFAULT_TTL_SECONDS
    """How long a completed result is served from cache (replay-after-expiry is a re-process)."""
    lease_seconds: int = DEFAULT_LEASE_SECONDS
    """How long one worker owns an event before another may take over (must exceed p99 LLM latency)."""
    min_score: float = 2.0
    """Absolute confidence floor for a deterministic decision."""
    min_margin: float = 1.0
    """Lead over the runner-up category; below this the gate abstains."""
    max_body_chars: int = MAX_PROMPT_BODY_CHARS


def _pattern(*parts: str) -> str:
    return "|".join(parts)


def build_default_rules() -> tuple[Rule, ...]:
    """The production rulebook.

    Kept in code (not config) so changes are reviewed, diffable and covered by
    tests. Every pattern here was chosen for precision over recall.
    """
    github_only = frozenset({Source.GITHUB})
    luma_only = frozenset({Source.LUMA})
    mail_sources = frozenset({Source.ZOHO, Source.OUTLOOK, Source.ICLOUD})

    return (
        Rule(
            name="incident_language",
            category=Category.URGENT_ACTION,
            pattern=_pattern(
                r"\bsev[\s-]?[0-9]\b",
                r"\bp0\b",
                r"\bproduction\s+(?:is\s+)?(?:down|outage|degraded)\b",
                r"\bincident\b",
                r"\bdata\s+loss\b",
                r"\bsecurity\s+breach\b",
                r"\bpostmortem\b",
            ),
            weight=2.5,
            priority=Priority.CRITICAL,
            action="escalate",
            description="Incident / outage vocabulary",
        ),
        Rule(
            name="hard_deadline",
            category=Category.URGENT_ACTION,
            pattern=_pattern(
                r"\bdue\s+(?:today|tomorrow|in\s+\d+\s+hours?)\b",
                r"\bdeadline\s+(?:is\s+)?(?:today|tomorrow|eod)\b",
                r"\bEOD\b",
                r"\bimmediate(?:ly)?\s+action\b",
                r"\boverdue\b",
                r"\bcontract\s+(?:expires|expiring)\b",
                r"\binvoice\s+(?:past\s+due|overdue)\b",
            ),
            weight=2.0,
            priority=Priority.HIGH,
            action="create_task",
            description="Time-boxed commitments that cannot wait for a digest",
        ),
        Rule(
            name="security_advisory",
            category=Category.REPO_ALERT,
            pattern=_pattern(
                r"\bCVE-\d{4}-\d{4,7}\b",
                r"\bdependabot\b",
                r"\bsecurity\s+advisory\b",
                r"\bvulnerab(?:le|ility)\b",
                r"\bGHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}\b",
            ),
            weight=2.2,
            priority=Priority.HIGH,
            action="create_task",
            description="Supply-chain and CVE signals",
        ),
        Rule(
            name="repo_review_request",
            category=Category.REPO_ALERT,
            pattern=_pattern(
                r"\breview\s+requested\b",
                r"\brequested\s+your\s+review\b",
                r"\bchanges\s+requested\b",
                r"\bmerge\s+conflict\b",
                r"\bworkflow\s+run\s+failed\b",
                r"\bCI\s+(?:is\s+)?(?:red|failing|broken)\b",
            ),
            weight=2.0,
            sources=github_only,
            priority=Priority.MEDIUM,
            action="notify",
            description="GitHub noise that still needs a human in the loop",
        ),
        Rule(
            name="repo_release_signal",
            category=Category.REPO_ALERT,
            pattern=_pattern(r"\brelease\s+published\b", r"\bnew\s+release\b", r"\btag\s+v\d+\.\d+", r"\bhotfix\b"),
            weight=1.2,
            sources=github_only,
            priority=Priority.LOW,
            action="notify",
            description="Release activity (weak on its own, supports repo_alert)",
        ),
        Rule(
            name="calendar_invite",
            category=Category.EVENT_INVITE,
            pattern=_pattern(
                r"\byou(?:'re|\s+are)\s+invited\b",
                r"\bRSVP\b",
                r"\bcalendar\s+invit(?:e|ation)\b",
                r"\bjoin\s+(?:us|the\s+(?:call|webinar|session))\b",
                r"\bmeeting\s+(?:request|invitation)\b",
                r"\bzoom\.us/|meet\.google\.com/|teams\.microsoft\.com/",
            ),
            weight=2.0,
            priority=Priority.MEDIUM,
            action="schedule",
            description="Invitations that belong on a calendar, not in an inbox",
        ),
        Rule(
            name="luma_event",
            category=Category.EVENT_INVITE,
            pattern=_pattern(r"\bluma\b", r"\bevent\s+page\b", r"\bregister\s+(?:now|here)\b", r"\b\d{1,2}:\d{2}\s?(?:AM|PM)\b"),
            weight=1.8,
            sources=luma_only,
            priority=Priority.MEDIUM,
            action="schedule",
            description="Luma-specific event scaffolding",
        ),
        Rule(
            name="newsletter_digest",
            category=Category.DIGEST,
            pattern=_pattern(
                r"\bthis\s+week\s+in\b",
                r"\bweekly\s+(?:digest|roundup|newsletter|recap)\b",
                r"\bissue\s+#?\d+\b",
                r"\bunsubscribe\b",
                r"\bview\s+(?:this\s+)?(?:email\s+)?in\s+(?:your\s+)?browser\b",
                r"\bnewsletter\b",
            ),
            weight=1.6,
            sources=mail_sources,
            priority=Priority.LOW,
            action="archive",
            description="Read-later content",
        ),
        Rule(
            name="github_digest",
            category=Category.DIGEST,
            pattern=_pattern(
                r"\bweekly\s+digest\b",
                r"\brepository\s+activity\s+summary\b",
                r"\b\d+\s+commits?\s+(?:to|pushed)\b",
                r"\bstargazer\s+report\b",
            ),
            weight=1.6,
            sources=github_only,
            priority=Priority.LOW,
            action="archive",
            description="GitHub rollups that should be batched",
        ),
        Rule(
            name="marketing_noise",
            category=Category.IGNORE,
            pattern=_pattern(
                r"\blimited[\s-]time\s+offer\b",
                r"\b(?:50|60|70|80|90)%\s+off\b",
                r"\bact\s+now\b",
                r"\bbuy\s+now\b",
                r"\bwebinar\s+follow[\s-]?up\b",
                r"\bdeal\s+of\s+the\s+day\b",
            ),
            weight=2.0,
            sources=mail_sources,
            priority=Priority.LOW,
            action="archive",
            description="Promotional blasts",
        ),
        Rule(
            name="noreply_automation",
            category=Category.IGNORE,
            pattern=_pattern(
                r"^no-?reply@",
                r"^notifications?@",
                r"^automated@",
                r"\bdo\s+not\s+reply\b",
                r"\bthis\s+is\s+an\s+automated\s+(?:message|notification)\b",
            ),
            weight=1.8,
            priority=Priority.LOW,
            action="archive",
            description="Sender-level automation signals",
        ),
        Rule(
            name="calendar_acceptance",
            category=Category.IGNORE,
            pattern=_pattern(
                r"\baccepted\s+(?:your\s+)?invitation\b",
                r"\bhas\s+accepted\b",
                r"\bdeclined\s+(?:your\s+)?invitation\b",
                r"^(?:accepted|declined|tentative)\s*:",
            ),
            weight=1.9,
            priority=Priority.LOW,
            action="archive",
            description="RSVP replies are telemetry, not work items",
        ),
    )


class Prefilter:
    """Dedupe + deterministic routing, with an explicit abstain path."""

    def __init__(
        self,
        store: DedupeStore | None = None,
        *,
        rules: tuple[Rule, ...] | None = None,
        config: PrefilterConfig | None = None,
    ) -> None:
        self.store: DedupeStore = store or InMemoryDedupeStore()
        self.rules = rules if rules is not None else build_default_rules()
        self.config = config or PrefilterConfig()

    # -- idempotency ------------------------------------------------------- #

    @staticmethod
    def _result_key(key: str) -> str:
        return f"{key}:result"

    def _degraded(self) -> list[str]:
        reason_getter = getattr(self.store, "degraded_reasons", None)
        return list(reason_getter()) if callable(reason_getter) else []

    def claim(self, event: TriageEvent) -> DedupeDecision:
        """Two-phase claim: cached result first, then an atomic lease.

        Ordering matters. The result check is the fast path (a completed event);
        the lease is what makes concurrent duplicates collapse to one worker.
        Re-checking the result after a failed lease closes the window where the
        previous owner finishes between our lookup and our claim attempt.
        """
        key = idempotency_key(event)
        result_key = self._result_key(key)

        def decide(status: ClaimStatus, **extra: Any) -> DedupeDecision:
            # Read backend state *after* the operation: a claim that just failed
            # over to memory must report the degradation it caused (ADR-0002).
            return DedupeDecision(
                status=status,
                key=key,
                backend=self.store.backend,
                degraded=self._degraded(),
                **extra,
            )

        cached = self.store.get_json(result_key)
        if cached is not None:
            return decide(ClaimStatus.COMPLETED, cached=cached)

        if self.store.claim(key, self.config.lease_seconds):
            return decide(ClaimStatus.CLAIMED)

        cached = self.store.get_json(result_key)
        if cached is not None:
            return decide(ClaimStatus.COMPLETED, cached=cached)
        return decide(
            ClaimStatus.IN_FLIGHT,
            retry_after_seconds=max(1, self.config.lease_seconds // 4),
        )

    def remember(self, key: str, response: dict[str, Any]) -> None:
        """Persist the result for the full dedupe window, then drop the lease."""
        self.store.set_json(self._result_key(key), response, self.config.ttl_seconds)
        self.release(key)

    def release(self, key: str) -> None:
        """Give up ownership so a retry can proceed immediately after a failure."""
        self.store.delete(key)

    # -- routing ----------------------------------------------------------- #

    def score(self, event: TriageEvent) -> dict[Category, float]:
        text = self.prepare_text(event)
        scores: dict[Category, float] = dict.fromkeys(Category, 0.0)
        for rule in self.rules:
            if rule.matches(event, text):
                scores[rule.category] += rule.weight
        return scores

    def route(self, event: TriageEvent) -> RouteDecision:
        text = self.prepare_text(event)
        scores = dict.fromkeys(Category, 0.0)
        hits: list[RuleHit] = []
        priority = Priority.LOW

        for rule in self.rules:
            if not rule.matches(event, text):
                continue
            scores[rule.category] += rule.weight
            hits.append(RuleHit(rule.name, rule.category, rule.weight, rule.action))
            priority = _max_priority(priority, rule.priority)

        ranking = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        top_category, top_score = ranking[0]
        runner_up = ranking[1][1] if len(ranking) > 1 else 0.0
        margin = top_score - runner_up
        confidence = 0.0 if top_score <= 0 else min(0.99, top_score / (top_score + runner_up + 0.5))

        resolved = top_score >= self.config.min_score and margin >= self.config.min_margin
        if not resolved:
            reason = (
                "no rule matched"
                if top_score == 0
                else f"score {top_score:.2f} / margin {margin:.2f} below gate "
                f"({self.config.min_score:.2f}/{self.config.min_margin:.2f})"
            )
            return RouteDecision(
                resolved=False,
                category=None,
                confidence=round(confidence, 4),
                priority=priority,
                matched=tuple(hits),
                reason=reason,
                scores={category.value: round(value, 3) for category, value in scores.items()},
            )

        return RouteDecision(
            resolved=True,
            category=top_category,
            confidence=round(confidence, 4),
            priority=priority,
            matched=tuple(hits),
            reason="matched " + ", ".join(hit.name for hit in hits if hit.category is top_category),
            scores={category.value: round(value, 3) for category, value in scores.items()},
        )

    def prepare_text_with_signals(self, event: TriageEvent) -> tuple[str, int]:
        """Secret-redacted, injection-neutralised, bounded text + signal count.

        One pipeline for both consumers on purpose: if the rules and the prompt
        saw different text, an attacker could steer one without the other.
        """
        redacted = redact_secrets(event.text)
        sanitized, signals = sanitize_untrusted_text(redacted)
        return truncate_for_prompt(sanitized, self.config.max_body_chars), signals

    def prepare_text(self, event: TriageEvent) -> str:
        """Redacted + sanitised text used for both rules and prompts."""
        return self.prepare_text_with_signals(event)[0]

    def evidence(self, decision: RouteDecision) -> dict[str, Any]:
        """Compact, log-safe explanation of a deterministic decision."""
        return {
            "resolved": decision.resolved,
            "category": decision.category.value if decision.category else None,
            "confidence": decision.confidence,
            "rules": [hit.name for hit in decision.matched],
            "reason": decision.reason,
            "scores": decision.scores,
        }


_PRIORITY_RANK = {
    Priority.LOW: 0,
    Priority.MEDIUM: 1,
    Priority.HIGH: 2,
    Priority.CRITICAL: 3,
}


def _max_priority(left: Priority, right: Priority) -> Priority:
    return left if _PRIORITY_RANK[left] >= _PRIORITY_RANK[right] else right


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()
