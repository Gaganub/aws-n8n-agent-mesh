"""The triage pipeline: dedupe -> deterministic gate -> LLM -> validated response.

Shared by the HTTP worker and the offline eval harness so the benchmark measures
the same code path that serves production traffic. Kept free of FastAPI imports
so it can be exercised without a server.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from src import metrics
from src.dlq import DeadLetterQueue, RetryPolicy, classify_error, run_with_retries
from src.prefilter import ClaimStatus, DedupeDecision, Prefilter
from src.router import LLMConfigError, LLMRouter, RouterOutcome
from src.schemas import (
    Category,
    LLMOutputError,
    Priority,
    Route,
    TriageAction,
    TriageEvent,
    TriageResponse,
    TriageResult,
    default_actions,
)

logger = logging.getLogger(__name__)

__all__ = ["DuplicateInFlight", "PipelineError", "TriagePipeline", "TriageTelemetry"]


class PipelineError(RuntimeError):
    """A stage failed terminally; the event was dead-lettered."""

    def __init__(
        self, message: str, *, stage: str, attempts: int = 1, reason: str | None = None
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.attempts = attempts
        self.reason = reason


class DuplicateInFlight(RuntimeError):
    """A duplicate arrived while another worker holds a live lease (ADR-0001)."""

    def __init__(self, key: str, retry_after_seconds: int = 1) -> None:
        super().__init__(f"duplicate {key} is still in flight")
        self.key = key
        self.retry_after_seconds = max(1, retry_after_seconds)


@dataclass
class TriageTelemetry:
    """Per-request numbers. Emitted as log fields and aggregated by the eval."""

    prefilter_ms: float = 0.0
    router_ms: float = 0.0
    total_ms: float = 0.0
    route: Route = Route.RULE
    provider: str = "prefilter"
    model: str = "rules"
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    attempts: int = 1
    repaired: bool = False
    rule_hits: list[str] = field(default_factory=list)
    rule_scores: dict[str, float] = field(default_factory=dict)
    raw_output: str = ""
    trace_id: str | None = None
    degraded: list[str] = field(default_factory=list)
    backend: str = "memory"
    injection_signals: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "prefilter_ms": round(self.prefilter_ms, 3),
            "router_ms": round(self.router_ms, 3),
            "total_ms": round(self.total_ms, 3),
            "route": self.route.value,
            "provider": self.provider,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "attempts": self.attempts,
            "repaired": self.repaired,
            "rule_hits": self.rule_hits,
            "rule_scores": self.rule_scores,
            "trace_id": self.trace_id,
            "degraded": self.degraded,
            "injection_signals": self.injection_signals,
            "backend": self.backend,
        }


def rule_result(decision, prefilter: Prefilter) -> TriageResult:
    """Materialise a deterministic decision into the output contract.

    The rationale names the rules that fired so an operator can audit *why* an
    event was never sent to a model.
    """
    assert decision.category is not None
    fired = [hit.name for hit in decision.matched if hit.category is decision.category]
    rationale = (
        f"Deterministic pre-filter matched {', '.join(fired)} "
        f"({decision.confidence:.0%} confidence, ${0.0:.2f} model cost)."
    )
    if not fired:  # defensive: a resolved decision always has at least one hit
        rationale = "Deterministic pre-filter matched an allowlisted source pattern."
    actions: list[TriageAction] = default_actions(decision.category)
    return TriageResult(
        category=decision.category,
        priority=decision.priority,
        confidence=max(0.6, decision.confidence),
        rationale=rationale[:600],
        actions=actions,
    )


class TriagePipeline:
    """Deduplicate, route, classify, cache."""

    def __init__(
        self,
        prefilter: Prefilter,
        router: LLMRouter,
        *,
        dlq: DeadLetterQueue | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        self.prefilter = prefilter
        self.router = router
        self.dlq = dlq or DeadLetterQueue("data/dlq.jsonl")
        # Schema failures are retried once inside the router; the pipeline does
        # not stack another full retry cycle on top of that (ADR-0003).
        self.retry_policy = retry_policy or RetryPolicy(
            max_attempts=3, base_delay=0.05, max_delay=0.5, give_up_on=(LLMOutputError,)
        )

    # -- public API -------------------------------------------------------- #

    def triage(
        self, event: TriageEvent, *, trace_id: str | None = None
    ) -> tuple[TriageResponse, TriageTelemetry]:
        started = time.perf_counter()
        telemetry = TriageTelemetry(trace_id=trace_id)

        claim: DedupeDecision = self.prefilter.claim(event)
        telemetry.backend = claim.backend
        telemetry.degraded = list(claim.degraded)
        metrics.record_dedupe(claim.status.value)
        metrics.record_degraded(claim.degraded)

        if claim.status is ClaimStatus.COMPLETED and claim.cached is not None:
            telemetry.prefilter_ms = (time.perf_counter() - started) * 1000
            telemetry.route = Route.CACHE
            telemetry.total_ms = (time.perf_counter() - started) * 1000
            cached = {
                **claim.cached,
                "duplicate": True,
                "route": Route.CACHE,
                "trace_id": trace_id,
                "degraded": list(claim.degraded),
            }
            response = TriageResponse.model_validate(cached)
            metrics.record_request("cache", "ok")
            metrics.record_stage("total", telemetry.total_ms / 1000)
            self._log(event, response, telemetry)
            return response, telemetry

        if claim.status is ClaimStatus.IN_FLIGHT:
            telemetry.prefilter_ms = (time.perf_counter() - started) * 1000
            telemetry.total_ms = (time.perf_counter() - started) * 1000
            metrics.record_request("none", "duplicate_in_flight")
            raise DuplicateInFlight(claim.key, claim.retry_after_seconds)

        # We own the event. Every exit path must either store a result or drop
        # the lease: a crashed worker must not park the event until TTL expiry.
        try:
            return self._process_claimed(event, claim, telemetry, started)
        except BaseException as exc:  # noqa: BLE001 - instrumentation boundary
            self._release(claim)
            metrics.record_request("none", "error")
            metrics.record_llm("unknown", outcome=type(exc).__name__)
            raise

    def _process_claimed(
        self,
        event: TriageEvent,
        claim: DedupeDecision,
        telemetry: TriageTelemetry,
        started: float,
    ) -> tuple[TriageResponse, TriageTelemetry]:
        # Sanitise once, up front: the same text feeds the rules and the prompt,
        # and the signal count must be observable even when a rule wins.
        redacted_text, injection_signals = self.prefilter.prepare_text_with_signals(event)
        telemetry.injection_signals = injection_signals

        decision = self.prefilter.route(event)
        telemetry.rule_hits = [hit.name for hit in decision.matched]
        telemetry.rule_scores = decision.scores
        telemetry.prefilter_ms = (time.perf_counter() - started) * 1000

        if decision.resolved:
            result = rule_result(decision, self.prefilter)
            telemetry.route = Route.RULE
            telemetry.total_ms = (time.perf_counter() - started) * 1000
            response = self._respond(event, result, Route.RULE, "prefilter", "rules", claim, telemetry)
            self._remember(claim, response)
            metrics.record_request("rule", "ok")
            metrics.record_stage("prefilter", telemetry.prefilter_ms / 1000)
            metrics.record_stage("total", telemetry.total_ms / 1000)
            metrics.record_injection(telemetry.injection_signals)
            self._log(event, response, telemetry)
            return response, telemetry

        # Abstained: hand off to the model with classified, bounded retries.
        if not getattr(self.router, "configured", True):
            raise LLMConfigError(
                "no LLM provider configured: set GEMINI_API_KEY or OPENAI_API_KEY, "
                "or run with LLM_MODE=replay"
            )
        router_started = time.perf_counter()
        try:
            outcome: RouterOutcome = run_with_retries(
                lambda: self.router.triage(event, redacted_text=redacted_text),
                policy=self.retry_policy,
                dlq=self.dlq,
                stage="llm",
                event_id=event.event_id,
                source=str(event.source),
                trace_id=telemetry.trace_id,
                payload_digest=claim.key.rsplit(":", 1)[-1],
                payload=event.model_dump(mode="json"),
                sleep=None,  # the router already backs off per provider attempt
            )
        except LLMConfigError:
            raise
        except Exception as exc:  # noqa: BLE001 - translated for the API layer
            telemetry.router_ms = (time.perf_counter() - router_started) * 1000
            telemetry.total_ms = (time.perf_counter() - started) * 1000
            raise PipelineError(
                str(exc),
                stage="llm",
                attempts=self.retry_policy.max_attempts,
                reason=classify_error(exc),
            ) from exc

        telemetry.router_ms = outcome.latency_ms
        telemetry.route = Route.LLM
        telemetry.provider = outcome.provider
        telemetry.model = outcome.model
        telemetry.input_tokens = outcome.input_tokens
        telemetry.output_tokens = outcome.output_tokens
        telemetry.cost_usd = outcome.cost_usd
        telemetry.attempts = outcome.attempts
        telemetry.repaired = outcome.repaired
        telemetry.raw_output = outcome.raw
        telemetry.total_ms = (time.perf_counter() - started) * 1000

        response = self._respond(
            event, outcome.result, Route.LLM, outcome.provider, outcome.model, claim, telemetry
        )
        self._remember(claim, response)
        metrics.record_request("llm", "ok")
        metrics.record_stage("prefilter", telemetry.prefilter_ms / 1000)
        metrics.record_stage("llm", telemetry.router_ms / 1000)
        metrics.record_stage("total", telemetry.total_ms / 1000)
        metrics.record_llm(
            outcome.provider,
            outcome="ok",
            input_tokens=telemetry.input_tokens,
            output_tokens=telemetry.output_tokens,
            cost_usd=telemetry.cost_usd,
        )
        metrics.record_injection(telemetry.injection_signals)
        self._log(event, response, telemetry)
        return response, telemetry

    # -- internals --------------------------------------------------------- #

    def _respond(
        self,
        event: TriageEvent,
        result: TriageResult,
        route: Route,
        provider: str,
        model: str,
        claim: DedupeDecision,
        telemetry: TriageTelemetry,
    ) -> TriageResponse:
        return TriageResponse(
            event_id=event.event_id,
            source=event.source,
            duplicate=False,
            route=route,
            provider=provider,
            latency_ms=round(telemetry.total_ms, 3),
            idempotency_key=claim.key,
            result=result,
            trace_id=telemetry.trace_id,
            degraded=list(telemetry.degraded),
        )

    def _remember(self, claim: DedupeDecision, response: TriageResponse) -> None:
        try:
            self.prefilter.remember(claim.key, response.model_dump(mode="json"))
        except Exception as exc:  # pragma: no cover - cache write must not fail the request
            logger.warning("failed to cache triage result: %s", exc)

    def _release(self, claim: DedupeDecision) -> None:
        try:
            self.prefilter.release(claim.key)
        except Exception as exc:  # pragma: no cover - release must never mask the real error
            logger.warning("failed to release lease %s: %s", claim.key, exc)

    @staticmethod
    def _log(event: TriageEvent, response: TriageResponse, telemetry: TriageTelemetry) -> None:
        logger.info(
            "triage event_id=%s source=%s category=%s route=%s provider=%s latency_ms=%.2f cost_usd=%.8f",
            event.event_id,
            event.source,
            response.result.category,
            response.route,
            response.provider,
            telemetry.total_ms,
            telemetry.cost_usd,
        )


def category_priority(result: TriageResult) -> tuple[Category, Priority]:
    """Small helper for tests and callers that unpack results."""
    return result.category, result.priority
