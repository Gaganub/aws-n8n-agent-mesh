"""Strict Pydantic v2 contracts for the triage mesh.

Every boundary in the pipeline is typed:

* :class:`TriageEvent`  -- what n8n posts to ``/v1/triage``
* :class:`TriageResult` -- what a provider (or the replay engine) must return
* :class:`TriageResponse` -- the envelope the API returns to n8n

Provider output is untrusted text. :func:`parse_llm_output` strips code fences,
extracts the first JSON object, repairs common model tics (aliases, string
numbers, unknown keys) and then validates against the strict model. Anything
that still fails raises :class:`LLMOutputError`, which the worker turns into a
dead-letter record instead of a 500.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationError,
    field_validator,
    model_validator,
)

__all__ = [
    "ActionType",
    "Category",
    "ExtractedFields",
    "LLMOutputError",
    "Priority",
    "Route",
    "Source",
    "TriageAction",
    "TriageEvent",
    "TriageResponse",
    "TriageResult",
    "extract_first_json_object",
    "parse_llm_output",
    "repair_payload",
    "strip_code_fences",
]

MAX_BODY_CHARS = 20_000
MAX_LABEL_CHARS = 64
MAX_RATIONALE_CHARS = 600


class Source(StrEnum):
    """Ingestion surfaces wired up in ``workflows/``."""

    ZOHO = "zoho"
    OUTLOOK = "outlook"
    ICLOUD = "icloud"
    LUMA = "luma"
    GITHUB = "github"


class Category(StrEnum):
    """The five routing buckets. Order is stable for the confusion matrix."""

    URGENT_ACTION = "urgent_action"
    EVENT_INVITE = "event_invite"
    REPO_ALERT = "repo_alert"
    DIGEST = "digest"
    IGNORE = "ignore"


CATEGORY_ORDER: tuple[Category, ...] = (
    Category.URGENT_ACTION,
    Category.EVENT_INVITE,
    Category.REPO_ALERT,
    Category.DIGEST,
    Category.IGNORE,
)


class Priority(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class ActionType(StrEnum):
    REPLY = "reply"
    SCHEDULE = "schedule"
    CREATE_TASK = "create_task"
    ESCALATE = "escalate"
    NOTIFY = "notify"
    ARCHIVE = "archive"
    NONE = "none"


class Route(StrEnum):
    """Which stage produced the final decision."""

    RULE = "rule"
    LLM = "llm"
    CACHE = "cache"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class TriageEvent(BaseModel):
    """Inbound event contract.

    ``extra="forbid"`` is deliberate: silent key drift between an n8n node and
    this worker is how fields quietly stop being processed.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, validate_assignment=True)

    schema_version: Literal["1.0"] = "1.0"
    source: Source
    event_id: str = Field(min_length=1, max_length=256)
    received_at: datetime = Field(default_factory=_utcnow)
    sender: str = Field(min_length=1, max_length=320)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=MAX_BODY_CHARS)
    url: HttpUrl | None = None
    labels: list[str] = Field(default_factory=list, max_length=20)
    metadata: dict[str, str | int | float | bool] = Field(default_factory=dict)

    @field_validator("received_at")
    @classmethod
    def _require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("received_at must be timezone-aware (use ISO-8601 with offset/Z)")
        return value

    @field_validator("labels")
    @classmethod
    def _normalise_labels(cls, value: list[str]) -> list[str]:
        cleaned = [label.strip().lower() for label in value if label.strip()]
        oversized = [label for label in cleaned if len(label) > MAX_LABEL_CHARS]
        if oversized:
            raise ValueError(f"labels must be <= {MAX_LABEL_CHARS} characters")
        return sorted(set(cleaned))

    @property
    def text(self) -> str:
        """Combined subject + body used by the prefilter and the prompt builder."""
        return f"{self.subject}\n{self.body}".strip()


class TriageAction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    type: ActionType
    detail: str = Field(min_length=1, max_length=280)


class ExtractedFields(BaseModel):
    """Structured slots the downstream n8n nodes consume directly."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    deadline: datetime | None = None
    entities: list[str] = Field(default_factory=list, max_length=10)
    links: list[HttpUrl] = Field(default_factory=list, max_length=5)
    amount_usd: float | None = Field(default=None, ge=0, le=10_000_000)

    @field_validator("entities")
    @classmethod
    def _dedupe_entities(cls, value: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for entity in value:
            key = entity.strip()
            if key:
                seen.setdefault(key, None)
        return list(seen)[:10]


class TriageResult(BaseModel):
    """Validated model output -- the only shape allowed past the worker."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    schema_version: Literal["1.0"] = "1.0"
    category: Category
    priority: Priority = Priority.MEDIUM
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = Field(min_length=5, max_length=MAX_RATIONALE_CHARS)
    extracted: ExtractedFields = Field(default_factory=ExtractedFields)
    actions: list[TriageAction] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def _category_action_consistency(self) -> TriageResult:
        """Catch contradictory output instead of forwarding it to a human queue."""
        if self.category is Category.IGNORE and any(
            action.type in {ActionType.ESCALATE, ActionType.SCHEDULE} for action in self.actions
        ):
            raise ValueError("ignore events cannot carry escalate/schedule actions")
        if self.category is Category.URGENT_ACTION and self.priority is Priority.LOW:
            # Tolerate the model being conservative, but normalise the pairing.
            self.priority = Priority.HIGH
        return self


class TriageResponse(BaseModel):
    """API envelope returned to n8n."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    event_id: str
    source: Source
    duplicate: bool = False
    route: Route
    provider: str
    latency_ms: float = Field(ge=0)
    idempotency_key: str
    result: TriageResult
    trace_id: str | None = None
    degraded: list[str] = Field(default_factory=list)


class LLMOutputError(ValueError):
    """Raised when provider text cannot be repaired into a :class:`TriageResult`."""

    def __init__(self, message: str, *, raw: str = "", stage: str = "unknown") -> None:
        super().__init__(message)
        self.raw = raw
        self.stage = stage

    def as_dict(self) -> dict[str, Any]:
        return {"message": str(self), "stage": self.stage, "raw_excerpt": self.raw[:500]}


# --------------------------------------------------------------------------- #
# Repair pipeline for untrusted provider output
# --------------------------------------------------------------------------- #

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_JSON_START = re.compile(r"[\[{]")


def strip_code_fences(text: str) -> str:
    """Return the content of the first fenced block, or the text unchanged."""
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def extract_first_json_object(text: str) -> str | None:
    """Scan for the first balanced JSON object/array inside free-form text.

    Models like to narrate ("Sure! Here is the JSON:") before answering. A
    naive ``json.loads`` fails there; ``raw_decode`` from the first brace does
    not.
    """
    decoder = json.JSONDecoder()
    for match in _JSON_START.finditer(text):
        try:
            _, end = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        return text[match.start() : match.start() + end]
    return None


_CATEGORY_ALIASES: dict[str, Category] = {
    "urgent": Category.URGENT_ACTION,
    "action": Category.URGENT_ACTION,
    "action_required": Category.URGENT_ACTION,
    "urgent-action": Category.URGENT_ACTION,
    "urgent action": Category.URGENT_ACTION,
    "event": Category.EVENT_INVITE,
    "invite": Category.EVENT_INVITE,
    "calendar": Category.EVENT_INVITE,
    "event-invite": Category.EVENT_INVITE,
    "meeting": Category.EVENT_INVITE,
    "repo": Category.REPO_ALERT,
    "github": Category.REPO_ALERT,
    "repo-alert": Category.REPO_ALERT,
    "code": Category.REPO_ALERT,
    "newsletter": Category.DIGEST,
    "summary": Category.DIGEST,
    "spam": Category.IGNORE,
    "noise": Category.IGNORE,
    "archive": Category.IGNORE,
    "misc": Category.IGNORE,
}

_PRIORITY_ALIASES: dict[str, Priority] = {
    "p0": Priority.CRITICAL,
    "p1": Priority.HIGH,
    "p2": Priority.MEDIUM,
    "p3": Priority.LOW,
    "urgent": Priority.CRITICAL,
    "normal": Priority.MEDIUM,
    "minor": Priority.LOW,
}

_ACTION_ALIASES: dict[str, ActionType] = {
    "respond": ActionType.REPLY,
    "answer": ActionType.REPLY,
    "book": ActionType.SCHEDULE,
    "calendar": ActionType.SCHEDULE,
    "task": ActionType.CREATE_TASK,
    "todo": ActionType.CREATE_TASK,
    "page": ActionType.NOTIFY,
    "escalate_to_human": ActionType.ESCALATE,
    "escalate_to_oncall": ActionType.ESCALATE,
    "skip": ActionType.NONE,
    "noop": ActionType.NONE,
}

_ALLOWED_TOP_KEYS = set(TriageResult.model_fields)
_ALLOWED_EXTRACTED_KEYS = set(ExtractedFields.model_fields)


def _coerce_enum(value: Any, enum_cls: type[StrEnum], aliases: dict[str, Any]) -> Any:
    if not isinstance(value, str):
        return value
    cleaned = value.strip()
    normalised = re.sub(r"[\s_\-]+", "-", cleaned.lower())
    if normalised in {member.value for member in enum_cls}:
        return normalised.replace("-", "_") if "_" in normalised else normalised
    # direct enum values (e.g. "urgent_action")
    direct = cleaned.lower().replace("-", "_").replace(" ", "_")
    if direct in {member.value for member in enum_cls}:
        return direct
    if cleaned.lower() in aliases:
        return aliases[cleaned.lower()]
    if normalised in aliases:
        return aliases[normalised]
    return value


def _coerce_confidence(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip().rstrip("%")
        try:
            number = float(stripped)
        except ValueError:
            return value
        if "%" in value:
            number /= 100.0
        return max(0.0, min(1.0, number))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1.0:  # models sometimes answer "85"
            number = number / 100.0 if number <= 100 else 1.0
        return max(0.0, min(1.0, number))
    return value


def repair_payload(payload: Any) -> dict[str, Any]:
    """Best-effort normalisation before strict validation.

    Deliberately narrow: fix *representation* issues (aliases, casing, stray
    keys, string numbers) but never invent a category or a rationale -- those
    must come from the model, otherwise the eval is meaningless.
    """
    if not isinstance(payload, dict):
        return {}
    repaired = {key: value for key, value in payload.items() if key in _ALLOWED_TOP_KEYS}

    if "category" in repaired:
        repaired["category"] = _coerce_enum(repaired["category"], Category, _CATEGORY_ALIASES)
    if "priority" in repaired:
        repaired["priority"] = _coerce_enum(repaired["priority"], Priority, _PRIORITY_ALIASES)
    if "confidence" in repaired:
        repaired["confidence"] = _coerce_confidence(repaired["confidence"])

    extracted = repaired.get("extracted")
    if isinstance(extracted, dict):
        repaired["extracted"] = {
            key: value for key, value in extracted.items() if key in _ALLOWED_EXTRACTED_KEYS
        }

    actions = repaired.get("actions")
    if isinstance(actions, list):
        cleaned_actions: list[dict[str, Any]] = []
        for action in actions:
            if isinstance(action, str):
                cleaned_actions.append({"type": _coerce_enum(action, ActionType, _ACTION_ALIASES), "detail": action})
                continue
            if not isinstance(action, dict):
                continue
            action_type = action.get("type", action.get("action"))
            cleaned_actions.append(
                {
                    "type": _coerce_enum(action_type, ActionType, _ACTION_ALIASES),
                    "detail": action.get("detail") or action.get("description") or action.get("reason") or "",
                }
            )
        repaired["actions"] = cleaned_actions

    return repaired


def parse_llm_output(raw: str) -> tuple[TriageResult, bool]:
    """Parse provider text into a validated result.

    Returns ``(result, repaired)`` where ``repaired`` signals that sanitisation
    had to touch the payload -- surfaced in metrics so schema-repair rates are
    observable rather than hidden.
    """
    if not raw or not raw.strip():
        raise LLMOutputError("provider returned an empty response", raw=raw, stage="empty")

    text = strip_code_fences(raw)
    candidate = extract_first_json_object(text)
    if candidate is None:
        raise LLMOutputError("no JSON object found in provider output", raw=raw, stage="extract")

    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise LLMOutputError(f"invalid JSON: {exc}", raw=raw, stage="json") from exc

    repaired_payload = repair_payload(payload)
    repaired = repaired_payload != payload

    try:
        result = TriageResult.model_validate(repaired_payload)
    except ValidationError as exc:
        raise LLMOutputError(f"schema validation failed: {exc.error_count()} error(s)", raw=raw, stage="schema") from exc

    return result, repaired


# --------------------------------------------------------------------------- #
# Canonical action playbooks (shared by the rule path and the replay engine)
# --------------------------------------------------------------------------- #

_DEFAULT_ACTION_PLAYBOOK: dict[Category, tuple[tuple[ActionType, str], ...]] = {
    Category.URGENT_ACTION: (
        (ActionType.ESCALATE, "Page the on-call owner and open an incident thread."),
        (ActionType.CREATE_TASK, "Track remediation to closure in the task board."),
    ),
    Category.EVENT_INVITE: (
        (ActionType.SCHEDULE, "Add the session to the calendar with a 10 minute buffer."),
    ),
    Category.REPO_ALERT: (
        (ActionType.NOTIFY, "Post the PR or advisory into the engineering channel."),
    ),
    Category.DIGEST: (
        (ActionType.ARCHIVE, "Batch into the weekly digest."),
    ),
    Category.IGNORE: (
        (ActionType.NONE, "No action; suppressed from the digest."),
    ),
}


def default_actions(category: Category) -> list[TriageAction]:
    """The canonical playbook for a category, as validated models."""
    return [TriageAction(type=action_type, detail=detail) for action_type, detail in _DEFAULT_ACTION_PLAYBOOK[category]]
