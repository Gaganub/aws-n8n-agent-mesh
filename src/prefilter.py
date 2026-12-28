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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from src.schemas import Category, Priority, Source, TriageEvent

logger = logging.getLogger(__name__)

__all__ = [
    "DedupeDecision",
    "DedupeStore",
    "InMemoryDedupeStore",
    "Prefilter",
    "PrefilterConfig",
    "RedisDedupeStore",
    "RouteDecision",
    "Rule",
    "RuleHit",
    "build_default_rules",
    "canonical_payload",
    "event_fingerprint",
    "make_store",
    "redact_secrets",
]

DEFAULT_TTL_SECONDS = 7 * 24 * 3600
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


class DedupeStore(Protocol):
    """Minimal surface shared by the Redis and in-memory implementations."""

    def claim(self, key: str, ttl_seconds: int) -> bool: ...

    def get_json(self, key: str) -> dict[str, Any] | None: ...

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None: ...

    def ping(self) -> bool: ...

    def close(self) -> None: ...


class InMemoryDedupeStore:
    """Process-local fallback.

    Used by tests and by ``docker compose`` runs without Redis. It is explicitly
    *not* a production store: two worker replicas would each hold their own set.
    """

    backend = "memory"

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}
        self._lock = threading.Lock()

    def _expired(self, expires_at: float | None) -> bool:
        return expires_at is not None and expires_at <= time.time()

    def claim(self, key: str, ttl_seconds: int) -> bool:
        with self._lock:
            existing = self._data.get(key)
            if existing is not None:
                _, expires_at = existing
                if not self._expired(expires_at):
                    return False
                self._data.pop(key, None)
            self._data[key] = ("", time.time() + ttl_seconds)
            return True

    def get_json(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            existing = self._data.get(key)
            if existing is None:
                return None
            raw, expires_at = existing
            if self._expired(expires_at) or not raw:
                self._data.pop(key, None)
                return None
            return json.loads(raw)

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        with self._lock:
            self._data[key] = (json.dumps(value), time.time() + ttl_seconds)

    def ping(self) -> bool:
        return True

    def close(self) -> None:
        with self._lock:
            self._data.clear()


class RedisDedupeStore:
    """Redis-backed store using ``SET NX EX`` for atomic claims."""

    backend = "redis"

    def __init__(self, url: str, *, socket_timeout: float = 2.0) -> None:
        import redis  # imported lazily so tests never need a server

        self._client = redis.Redis.from_url(
            url, decode_responses=True, socket_timeout=socket_timeout, socket_connect_timeout=socket_timeout
        )

    def claim(self, key: str, ttl_seconds: int) -> bool:
        return bool(self._client.set(key, "1", nx=True, ex=ttl_seconds))

    def get_json(self, key: str) -> dict[str, Any] | None:
        raw = self._client.get(key)
        if not raw or raw == "1":
            return None
        return json.loads(raw)

    def set_json(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        self._client.set(key, json.dumps(value), ex=ttl_seconds)

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:  # pragma: no cover - transport specific
            return False

    def close(self) -> None:
        with contextlib.suppress(Exception):  # pragma: no cover - transport specific
            self._client.close()


def make_store(url: str | None, *, allow_memory: bool = True) -> DedupeStore:
    """Build a store from ``REDIS_URL``, degrading loudly to memory."""
    if not url:
        if not allow_memory:
            raise RuntimeError("REDIS_URL is required (in-memory dedupe is disabled)")
        logger.warning("REDIS_URL not set - using in-memory dedupe (single process only)")
        return InMemoryDedupeStore()
    store = RedisDedupeStore(url)
    if store.ping():
        return store
    if not allow_memory:
        raise RuntimeError("Redis is unreachable and in-memory fallback is disabled")
    logger.warning("Redis unreachable at %s - using in-memory dedupe", url)
    return InMemoryDedupeStore()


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
    duplicate: bool
    key: str
    cached: dict[str, Any] | None = None


@dataclass
class PrefilterConfig:
    ttl_seconds: int = DEFAULT_TTL_SECONDS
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

    def claim(self, event: TriageEvent) -> DedupeDecision:
        key = idempotency_key(event)
        claimed = self.store.claim(key, self.config.ttl_seconds)
        if claimed:
            return DedupeDecision(duplicate=False, key=key)
        return DedupeDecision(duplicate=True, key=key, cached=self.store.get_json(f"{key}:result"))

    def remember(self, key: str, response: dict[str, Any]) -> None:
        self.store.set_json(f"{key}:result", response, self.config.ttl_seconds)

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

    def prepare_text(self, event: TriageEvent) -> str:
        """Redacted + bounded text used for both rules and prompts."""
        raw = event.text
        redacted = redact_secrets(raw)
        return truncate_for_prompt(redacted, self.config.max_body_chars)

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
