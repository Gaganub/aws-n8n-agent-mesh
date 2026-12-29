"""Provider-agnostic LLM router with cost accounting and a deterministic replay mode.

Why a router at all: the interesting engineering is not "call an API", it is
knowing *which* API you called, what it cost, how long it took, and what happens
when it returns prose instead of JSON.

Modes
-----
``replay``  Deterministic, offline, zero-key. Runs a scoring engine that mimics a
            model's judgement. Used by CI, the eval harness and the demo. It is
            a *stand-in*, not a substitute: it validates plumbing, schema
            enforcement and cost math, not model quality.
``gemini``  Google Generative Language API (``GEMINI_API_KEY``).
``openai``  Chat Completions API (``OPENAI_API_KEY``).
``auto``    Prefer Gemini, fall back to OpenAI, then to replay if
            ``ALLOW_REPLAY_FALLBACK`` is set -- otherwise fail loudly.

CLI
---
    python -m src.router --mode replay --input event.json
    python -m src.router --mode auto --input event.json --json
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from src.schemas import (
    Category,
    Priority,
    Source,
    TriageEvent,
    TriageResult,
    default_actions,
    parse_llm_output,
)

logger = logging.getLogger(__name__)

__all__ = [
    "Completion",
    "CostModel",
    "GeminiProvider",
    "LLMConfigError",
    "LLMProvider",
    "LLMRouter",
    "OpenAIProvider",
    "ProviderError",
    "ReplayProvider",
    "RouterOutcome",
    "UnconfiguredProvider",
    "build_prompt",
    "build_router",
    "estimate_tokens",
    "main",
]

SYSTEM_PROMPT = """You are a triage classifier for an engineering operations inbox.
Classify ONE event into exactly one category:
- urgent_action: production incidents, hard deadlines, legal/financial blockers, anything where minutes matter.
- event_invite: calendar invitations, webinars, meetups, anything that belongs on a calendar.
- repo_alert: GitHub PR reviews, CI failures, security advisories, releases that need engineering attention.
- digest: newsletters, weekly roundups, release summaries, read-later material.
- ignore: promotions, automated RSVPs, notification spam with no human decision needed.

Rules:
1. Reply with a single JSON object and nothing else.
2. category must be one of the five values above, lowercase snake_case.
3. confidence is a float between 0 and 1 reflecting genuine uncertainty.
4. rationale is one or two sentences, max 300 characters, no personal data.
5. actions is a list of {"type","detail"} with type in
   reply|schedule|create_task|escalate|notify|archive|none.
6. Do not invent entities, deadlines or links that are not present in the event.

Output schema:
{"category": str, "priority": "low|medium|high|critical", "confidence": float,
 "rationale": str, "extracted": {"deadline": ISO-8601|null, "entities": [str],
 "links": [str], "amount_usd": float|null}, "actions": [{"type": str, "detail": str}]}"""


class ProviderError(RuntimeError):
    """A provider call failed in a way retrying might heal (5xx, 429, timeout)."""

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = True) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class LLMConfigError(RuntimeError):
    """No usable provider configured -- a deployment error, not a request error."""


class Completion(BaseModel):
    """Provider response plus the metadata the cost model needs."""

    model_config = ConfigDict(extra="forbid")

    text: str
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    latency_ms: float = Field(ge=0)


class UnconfiguredProvider:
    """Placeholder provider used when live credentials are missing.

    The worker still boots, so deterministic triage keeps working while an
    operator fixes the key; the model path returns a precise 503 instead of a
    crash loop.
    """

    name = "unconfigured"
    model = "none"

    def __init__(self, reason: str = "no LLM provider configured") -> None:
        self.reason = reason

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        raise LLMConfigError(self.reason)


class CostModel(BaseModel):
    """USD per 1K tokens, kept next to the model ids it prices."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    usd_per_1k_input: float = Field(ge=0)
    usd_per_1k_output: float = Field(ge=0)

    def cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            input_tokens / 1000 * self.usd_per_1k_input
            + output_tokens / 1000 * self.usd_per_1k_output
        )


DEFAULT_COSTS: dict[str, CostModel] = {
    "gemini": CostModel(
        provider="gemini", model="gemini-2.0-flash", usd_per_1k_input=0.00010, usd_per_1k_output=0.00040
    ),
    "openai": CostModel(
        provider="openai", model="gpt-4o-mini", usd_per_1k_input=0.00015, usd_per_1k_output=0.00060
    ),
    "replay": CostModel(
        provider="replay", model="deterministic-replay", usd_per_1k_input=0.0, usd_per_1k_output=0.0
    ),
}


def estimate_tokens(text: str) -> int:
    """Cheap token estimate: ~4 chars/token, rounded up.

    Deliberately not a tokenizer dependency: the eval reports *relative* cost
    between architectures, and a 5-10% absolute error does not change the
    conclusion. The estimate is labelled as such in ``eval/results.json``.
    """
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def build_prompt(event: TriageEvent, *, redacted_text: str) -> str:
    """User-turn payload. Bounded, redacted, and free of transport metadata."""
    lines = [
        f"SOURCE: {event.source}",
        f"SENDER: {event.sender}",
        f"SUBJECT: {event.subject or '(none)'}",
    ]
    if event.labels:
        lines.append(f"LABELS: {', '.join(event.labels)}")
    if event.url:
        lines.append(f"URL: {event.url}")
    lines.append("BODY:")
    lines.append(redacted_text or "(empty)")
    return "\n".join(lines)


class LLMProvider(Protocol):
    name: str
    model: str

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion: ...


# --------------------------------------------------------------------------- #
# Live providers
# --------------------------------------------------------------------------- #


GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
OPENAI_ENDPOINT = "https://api.openai.com/v1/chat/completions"


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-2.0-flash",
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise LLMConfigError("GEMINI_API_KEY is empty")
        self.model = model
        self._api_key = api_key
        self._timeout = timeout
        self._transport = transport

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        payload = {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": 512,
                "responseMimeType": "application/json",
            },
        }
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(
                    GEMINI_ENDPOINT.format(model=self.model),
                    headers={"x-goog-api-key": self._api_key},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini transport error: {exc}", retryable=True) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        if response.status_code >= 400:
            raise ProviderError(
                f"gemini HTTP {response.status_code}",
                status_code=response.status_code,
                retryable=response.status_code in {408, 429} or response.status_code >= 500,
            )

        body = response.json()
        text = _gemini_text(body)
        usage = body.get("usageMetadata", {})
        prompt_tokens = int(usage.get("promptTokenCount") or estimate_tokens(system + user))
        output_tokens = int(usage.get("candidatesTokenCount") or estimate_tokens(text))
        return Completion(
            text=text,
            provider=self.name,
            model=self.model,
            input_tokens=prompt_tokens,
            output_tokens=output_tokens,
            latency_ms=round(latency_ms, 3),
        )


def _gemini_text(body: dict[str, Any]) -> str:
    candidates = body.get("candidates") or []
    if not candidates:
        raise ProviderError("gemini returned no candidates", retryable=True)
    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts).strip()
    if not text:
        raise ProviderError("gemini returned an empty candidate", retryable=True)
    return text


class OpenAIProvider:
    name = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gpt-4o-mini",
        timeout: float = 20.0,
        base_url: str = OPENAI_ENDPOINT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise LLMConfigError("OPENAI_API_KEY is empty")
        self.model = model
        self._api_key = api_key
        self._timeout = timeout
        self._base_url = base_url
        self._transport = transport

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        payload = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": 512,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        started = time.perf_counter()
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                response = client.post(
                    self._base_url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise ProviderError(f"openai transport error: {exc}", retryable=True) from exc

        latency_ms = (time.perf_counter() - started) * 1000
        if response.status_code >= 400:
            raise ProviderError(
                f"openai HTTP {response.status_code}",
                status_code=response.status_code,
                retryable=response.status_code in {408, 429} or response.status_code >= 500,
            )

        body = response.json()
        choices = body.get("choices") or []
        if not choices:
            raise ProviderError("openai returned no choices", retryable=True)
        text = (choices[0].get("message", {}).get("content") or "").strip()
        usage = body.get("usage", {})
        return Completion(
            text=text,
            provider=self.name,
            model=self.model,
            input_tokens=int(usage.get("prompt_tokens") or estimate_tokens(system + user)),
            output_tokens=int(usage.get("completion_tokens") or estimate_tokens(text)),
            latency_ms=round(latency_ms, 3),
        )


# --------------------------------------------------------------------------- #
# Replay provider: deterministic stand-in for CI and offline demos
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Signal:
    category: Category
    terms: tuple[str, ...]
    weight: float


_REPLAY_SIGNALS: tuple[_Signal, ...] = (
    _Signal(
        Category.URGENT_ACTION,
        (
            "outage", "production down", "sev1", "sev 1", "sev-1", "p0", "incident", "breach",
            "data loss", "due today", "deadline today", "overdue", "past due", "immediately",
            "escalate", "blocker", "urgent", "asap", "eod", "contract expires", "rollback",
            "corrupted", "failed payment", "security",
        ),
        1.0,
    ),
    _Signal(
        Category.EVENT_INVITE,
        (
            "invite", "invited", "rsvp", "calendar", "webinar", "meetup", "register", "join us",
            "zoom", "meet.google", "teams.microsoft", "event page", "conference", "panel",
            "fireside", "workshop", "agenda", "attend", "venue", "speaker",
        ),
        1.0,
    ),
    _Signal(
        Category.REPO_ALERT,
        (
            "pull request", "pr #", "review requested", "changes requested", "merge conflict",
            "workflow run failed", "ci failed", "build failed", "cve", "dependabot",
            "security advisory", "release", "tag v", "hotfix", "branch", "repository",
            "commit", "issue", "github",
        ),
        1.0,
    ),
    _Signal(
        Category.DIGEST,
        (
            "newsletter", "digest", "roundup", "weekly", "this week in", "issue #", "recap",
            "summary", "unsubscribe", "read more", "curated", "top stories", "volume",
            "reading list", "news",
        ),
        1.0,
    ),
    _Signal(
        Category.IGNORE,
        (
            "limited time", "% off", "act now", "buy now", "deal", "promotion", "spam",
            "accepted your invitation", "has accepted", "declined", "do not reply",
            "automated notification", "no-reply", "noreply", "unsubscribe preferences",
            "see you there", "ticket confirmation",
        ),
        1.0,
    ),
)

_SOURCE_PRIOR: dict[Source, dict[Category, float]] = {
    Source.LUMA: {Category.EVENT_INVITE: 0.8},
    Source.GITHUB: {Category.REPO_ALERT: 0.8, Category.DIGEST: 0.2},
    Source.ZOHO: {Category.DIGEST: 0.2, Category.URGENT_ACTION: 0.1},
    Source.OUTLOOK: {Category.EVENT_INVITE: 0.2, Category.DIGEST: 0.1},
    Source.ICLOUD: {Category.IGNORE: 0.2},
}


class ReplayProvider:
    """Deterministic classifier used when no API key is present.

    It shares the *intent* of the rule engine but not the code path: it scores
    weighted vocabulary plus a source prior, so the prefilter can still abstain
    and hand genuinely ambiguous events to this stage. That keeps replay-mode
    eval numbers meaningful for plumbing and cost, while README is explicit that
    only live mode measures model quality.
    """

    name = "replay"

    def __init__(self, *, model: str = "deterministic-replay", simulated_latency_ms: float | None = None) -> None:
        self.model = model
        self._simulated_latency_ms = simulated_latency_ms

    def _lexical_scores(self, event: TriageEvent) -> dict[Category, float]:
        """Evidence from the text or the sender -- never from a source prior."""
        haystack = f"{event.subject}\n{event.body}".lower()
        scores = dict.fromkeys(Category, 0.0)
        for signal in _REPLAY_SIGNALS:
            for term in signal.terms:
                if term in haystack:
                    scores[signal.category] += signal.weight
        # Sender-level automation is a strong ignore signal.
        sender = event.sender.lower()
        if sender.startswith(("no-reply", "noreply", "notifications@", "automated@")):
            scores[Category.IGNORE] += 1.5
        if re.search(r"\b(unsubscribe)\b", haystack) and event.source in {Source.ZOHO, Source.OUTLOOK, Source.ICLOUD}:
            scores[Category.DIGEST] += 0.5
        return scores

    def score(self, event: TriageEvent) -> dict[Category, float]:
        """Lexical evidence plus a small source prior, used only as a tie-breaker."""
        scores = self._lexical_scores(event)
        for category, bonus in _SOURCE_PRIOR.get(event.source, {}).items():
            scores[category] += bonus
        return scores

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        # ``user`` carries the prompt; the event is embedded as JSON by the router
        # for replay so we do not have to re-parse prose.
        started = time.perf_counter()
        event = _event_from_prompt(user)
        result = self._decide(event)
        text = json.dumps(result, default=str)
        latency_ms = (time.perf_counter() - started) * 1000
        if self._simulated_latency_ms is not None and self._simulated_latency_ms > 0:
            # Deterministic per-event delay, used by the chart harness only.
            time.sleep(self._simulated_latency_ms / 1000)
            latency_ms += self._simulated_latency_ms
        return Completion(
            text=text,
            provider=self.name,
            model=self.model,
            input_tokens=estimate_tokens(system + user),
            output_tokens=estimate_tokens(text),
            latency_ms=round(latency_ms, 3),
        )

    def _decide(self, event: TriageEvent) -> dict[str, Any]:
        scores = self.score(event)
        ranking = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        top_category, top_score = ranking[0]
        runner_up = ranking[1][1] if len(ranking) > 1 else 0.0
        total = sum(scores.values())

        # A source prior alone is not evidence: without textual or sender signal we
        # refuse to invent a category and fall back to the least risky handling.
        lexical_signal = sum(self._lexical_scores(event).values())
        if top_score <= 0 or lexical_signal <= 0:
            category = Category.DIGEST if event.body else Category.IGNORE
            confidence = 0.42
            rationale = (
                "No lexical or sender evidence for any category; defaulting to low-risk handling "
                f"instead of guessing from source={event.source.value}."
            )
        else:
            category = top_category
            margin = top_score - runner_up
            confidence = 0.55 + 0.4 * (margin / (total + 1e-9))
            confidence = round(min(0.97, max(0.45, confidence)), 2)
            rationale = (
                f"Signals for {category.value} outweighed {ranking[1][0].value} "
                f"({top_score:.1f} vs {runner_up:.1f}); source={event.source.value}."
            )

        actions = _actions_for(category)
        priority = _priority_for(category, scores)
        return {
            "category": category.value,
            "priority": priority.value,
            "confidence": confidence,
            "rationale": rationale[:300],
            "extracted": _extract(event, category),
            "actions": actions,
        }


def _event_from_prompt(user: str) -> TriageEvent:
    """Rebuild the event from the structured block the router appends."""
    marker = "EVENT_JSON:"
    if marker in user:
        raw = user.split(marker, 1)[1].strip()
        return TriageEvent.model_validate(json.loads(raw))
    # Fallback: parse the human-readable prompt (kept for direct replays).
    source_match = re.search(r"^SOURCE:\s*(\w+)", user, re.MULTILINE)
    sender_match = re.search(r"^SENDER:\s*(.+)$", user, re.MULTILINE)
    subject_match = re.search(r"^SUBJECT:\s*(.+)$", user, re.MULTILINE)
    body_match = re.search(r"^BODY:\n(.*)$", user, re.MULTILINE | re.DOTALL)
    return TriageEvent(
        source=Source(source_match.group(1)) if source_match else Source.ZOHO,
        event_id="prompt-replay",
        sender=sender_match.group(1) if sender_match else "unknown@example.com",
        subject=subject_match.group(1) if subject_match else "",
        body=body_match.group(1) if body_match else "",
    )


def _actions_for(category: Category) -> list[dict[str, str]]:
    """Serialise the canonical playbook so the replay output matches live shape."""
    return [action.model_dump(mode="json") for action in default_actions(category)]


def _priority_for(category: Category, scores: dict[Category, float]) -> Priority:
    if category is Category.URGENT_ACTION:
        return Priority.CRITICAL if scores[category] >= 3 else Priority.HIGH
    if category is Category.REPO_ALERT:
        return Priority.MEDIUM
    if category is Category.EVENT_INVITE:
        return Priority.MEDIUM
    return Priority.LOW


def _extract(event: TriageEvent, category: Category) -> dict[str, Any]:
    text = f"{event.subject}\n{event.body}"
    links = re.findall(r"https?://[^\s<>\"')]+", text)[:3]
    entities = sorted(set(re.findall(r"\b[A-Z][a-zA-Z0-9]*(?:[A-Z][a-zA-Z0-9]*)+\b", text)))
    amount = re.search(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{2})?)", text)
    deadline = None
    deadline_match = re.search(r"(\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z)?)", text)
    if deadline_match and category is Category.URGENT_ACTION:
        deadline = deadline_match.group(1)
    return {
        "deadline": deadline,
        "entities": entities[:5],
        "links": links,
        "amount_usd": float(amount.group(1).replace(",", "")) if amount else None,
    }


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #


@dataclass
class RouterOutcome:
    result: TriageResult
    provider: str
    model: str
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float
    attempts: int = 1
    repaired: bool = False
    raw: str = ""
    prompt: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class LLMRouter:
    """Try providers in order, validate strictly, price the result."""

    def __init__(
        self,
        providers: list[LLMProvider],
        *,
        max_attempts: int = 2,
        costs: dict[str, CostModel] | None = None,
        temperature: float = 0.0,
        configured: bool = True,
    ) -> None:
        if not providers:
            raise LLMConfigError("LLMRouter requires at least one provider")
        self.providers = providers
        self.configured = configured
        self.max_attempts = max(1, max_attempts)
        self.costs = costs or DEFAULT_COSTS
        self.temperature = temperature

    @property
    def primary(self) -> LLMProvider:
        return self.providers[0]

    def describe(self) -> list[dict[str, str]]:
        return [{"provider": provider.name, "model": provider.model} for provider in self.providers]

    def triage(self, event: TriageEvent, *, redacted_text: str) -> RouterOutcome:
        """Call providers until one returns a schema-valid result.

        Provider transport failures and schema failures are both retried; the
        last error propagates so the caller can dead-letter it.
        """
        user_prompt = (
            build_prompt(event, redacted_text=redacted_text)
            + "\n\nEVENT_JSON:"
            + json.dumps(event.model_dump(mode="json"), separators=(",", ":"))
        )
        last_error: Exception | None = None
        attempts = 0

        for provider in self.providers:
            for attempt in range(1, self.max_attempts + 1):
                attempts += 1
                try:
                    completion = provider.complete(SYSTEM_PROMPT, user_prompt, temperature=self.temperature)
                    result, repaired = parse_llm_output(completion.text)
                except Exception as exc:  # noqa: BLE001 - escalated to caller/DLQ
                    last_error = exc
                    retryable = getattr(exc, "retryable", True)
                    logger.warning(
                        "provider=%s attempt=%d failed: %s", provider.name, attempt, exc
                    )
                    if not retryable:
                        break
                    if attempt < self.max_attempts:
                        time.sleep(0.05 * attempt)
                    continue

                cost = self.costs.get(provider.name, CostModel(
                    provider=provider.name, model=completion.model,
                    usd_per_1k_input=0.0, usd_per_1k_output=0.0,
                ))
                return RouterOutcome(
                    result=result,
                    provider=completion.provider,
                    model=completion.model,
                    latency_ms=completion.latency_ms,
                    input_tokens=completion.input_tokens,
                    output_tokens=completion.output_tokens,
                    cost_usd=round(
                        cost.cost_usd(completion.input_tokens, completion.output_tokens), 8
                    ),
                    attempts=attempts,
                    repaired=repaired,
                    raw=completion.text,
                    prompt=user_prompt,
                )

        assert last_error is not None
        raise last_error


def build_router(
    *,
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
    replay_latency_ms: float | None = None,
    transport: httpx.BaseTransport | None = None,
) -> LLMRouter:
    """Construct a router from ``LLM_MODE`` and environment variables."""
    source_env: Mapping[str, str] = env if env is not None else os.environ
    resolved_mode = (mode or source_env.get("LLM_MODE", "auto")).strip().lower()
    allow_replay_fallback = source_env.get("ALLOW_REPLAY_FALLBACK", "true").strip().lower() in {"1", "true", "yes"}

    gemini_key = source_env.get("GEMINI_API_KEY", "").strip()
    openai_key = source_env.get("OPENAI_API_KEY", "").strip()
    providers: list[LLMProvider] = []

    if resolved_mode == "replay":
        return LLMRouter([ReplayProvider(simulated_latency_ms=replay_latency_ms)])

    if resolved_mode in {"gemini", "auto"} and gemini_key:
        providers.append(
            GeminiProvider(gemini_key, model=source_env.get("GEMINI_MODEL", "gemini-2.0-flash"), transport=transport)
        )
    if resolved_mode in {"openai", "auto"} and openai_key:
        providers.append(
            OpenAIProvider(openai_key, model=source_env.get("OPENAI_MODEL", "gpt-4o-mini"), transport=transport)
        )

    if resolved_mode == "gemini" and not gemini_key:
        raise LLMConfigError("LLM_MODE=gemini but GEMINI_API_KEY is not set")
    if resolved_mode == "openai" and not openai_key:
        raise LLMConfigError("LLM_MODE=openai but OPENAI_API_KEY is not set")

    if not providers:
        if allow_replay_fallback:
            logger.warning("no live LLM credentials found - falling back to deterministic replay mode")
            return LLMRouter([ReplayProvider(simulated_latency_ms=replay_latency_ms)])
        raise LLMConfigError(
            "no LLM provider configured: set GEMINI_API_KEY or OPENAI_API_KEY, "
            "or run with LLM_MODE=replay"
        )

    return LLMRouter(providers)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Triage one event through the LLM router.")
    parser.add_argument("--input", type=Path, help="JSON file containing a TriageEvent (default: stdin)")
    parser.add_argument(
        "--mode",
        default=None,
        choices=["auto", "replay", "gemini", "openai"],
        help="Provider mode; defaults to $LLM_MODE or auto",
    )
    parser.add_argument("--json", action="store_true", help="Emit the full outcome as JSON")
    parser.add_argument("--redact", action="store_true", default=True, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    raw = args.input.read_text(encoding="utf-8") if args.input else sys.stdin.read()
    try:
        event = TriageEvent.model_validate_json(raw)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"invalid event: {exc}", file=sys.stderr)
        return 2

    try:
        router = build_router(mode=args.mode)
    except LLMConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 3

    from src.prefilter import Prefilter  # local import keeps CLI fast

    prefilter = Prefilter()
    redacted = prefilter.prepare_text(event)
    try:
        outcome = router.triage(event, redacted_text=redacted)
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"triage failed: {exc}", file=sys.stderr)
        return 4

    if args.json:
        print(
            json.dumps(
                {
                    "result": outcome.result.model_dump(mode="json"),
                    "provider": outcome.provider,
                    "model": outcome.model,
                    "latency_ms": outcome.latency_ms,
                    "input_tokens": outcome.input_tokens,
                    "output_tokens": outcome.output_tokens,
                    "cost_usd": outcome.cost_usd,
                    "repaired": outcome.repaired,
                    "attempts": outcome.attempts,
                },
                indent=2,
            )
        )
    else:
        print(f"category   : {outcome.result.category}")
        print(f"priority   : {outcome.result.priority}")
        print(f"confidence : {outcome.result.confidence}")
        print(f"rationale  : {outcome.result.rationale}")
        print(f"provider   : {outcome.provider}/{outcome.model}")
        print(f"latency    : {outcome.latency_ms:.1f} ms")
        print(f"cost       : ${outcome.cost_usd:.6f}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    raise SystemExit(main())
