"""FastAPI worker -- the single HTTP contract every n8n workflow calls.

Endpoints
---------
``POST /v1/triage``     Classify one event. Returns :class:`TriageResponse`.
``GET  /health``        Liveness + dependency status (Redis, provider mode, version).
``GET  /v1/dlq``        Dead-letter tail for operators (redacted unless authorised).
``POST /v1/dlq/n8n``    Intake for the n8n Error Trigger workflow.
``GET  /metrics``       Prometheus exposition (when ``METRICS_ENABLED=true``).

Design notes
------------
* Handlers are sync ``def`` on purpose: FastAPI runs them in its threadpool, so
  blocking Redis/HTTP clients never stall the event loop (ADR-0005).
* A failed model call returns **503** with the stage, reason and dead-letter
  location, never a 500 with a stack trace.
* A duplicate that is still being computed returns **409 + Retry-After**; a
  duplicate whose result exists returns **200** with ``route=cache`` (ADR-0001).
* When Redis is down the worker keeps serving and says so in ``degraded``
  (ADR-0002); it never turns a cache outage into a 500.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from src import __version__, metrics
from src.dlq import DeadLetterEntry, DeadLetterQueue, ReasonCode, RetryPolicy
from src.observability import TRACE_HEADER, bind_trace_id, configure_logging, resolve_trace_id
from src.pipeline import DuplicateInFlight, PipelineError, TriagePipeline
from src.prefilter import (
    Prefilter,
    PrefilterConfig,
    ResilientDedupeStore,
    StoreUnavailable,
    make_store,
)
from src.router import LLMConfigError, LLMRouter, UnconfiguredProvider, build_router
from src.schemas import LLMOutputError, TriageEvent, TriageResponse
from src.settings import Settings

logger = logging.getLogger(__name__)

__all__ = ["app", "create_app"]

STARTED_AT = time.time()


def _digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:32]


def _ops_authorised(request: Request, settings: Settings) -> bool:
    """Bearer check for ops endpoints; open only when no token is configured."""
    token = settings.ops_api_token
    if not token:
        return False
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return False
    return hmac.compare_digest(presented.strip(), token)


def _require_ops(request: Request, settings: Settings) -> None:
    if settings.ops_api_token and not _ops_authorised(request, settings):
        raise HTTPException(
            status_code=401,
            detail={"error": "unauthorized", "hint": "Send Authorization: Bearer $OPS_API_TOKEN."},
            headers={"WWW-Authenticate": "Bearer"},
        )


def create_app(settings: Settings | None = None, pipeline: TriagePipeline | None = None) -> FastAPI:
    """Application factory.

    Tests inject a pipeline directly; production builds one from the environment
    inside the lifespan so a bad config fails at boot, not on first request.
    """
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(resolved.log_level)
        # Sync handlers run in AnyIO's threadpool. Its default (40 tokens)
        # queues requests behind blocking provider calls; the load test showed
        # p95 1.2 s at 100 clients with the default, so the ceiling is explicit
        # and configurable (ADR-0005).
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = max(10, resolved.worker_threads)
        if not resolved.ops_api_token:
            logger.warning("ops_endpoints_unauthenticated: set OPS_API_TOKEN outside local development")
        if pipeline is not None:
            application.state.pipeline = pipeline
            application.state.settings = resolved
            yield
            return

        store = make_store(
            resolved.redis_url,
            allow_memory=resolved.allow_memory_fallback,
            fail_mode=resolved.dedupe_fail_mode,
            memory_max_entries=resolved.dedupe_memory_max_entries,
        )
        prefilter = Prefilter(
            store=store,
            config=PrefilterConfig(
                ttl_seconds=resolved.idempotency_ttl_seconds,
                lease_seconds=resolved.idempotency_lease_seconds,
            ),
        )
        try:
            router = build_router(
                mode=resolved.llm_mode,
                env=resolved.provider_keys(),
                replay_latency_ms=resolved.replay_latency_ms or None,
            )
        except LLMConfigError as exc:
            # A missing key must not crash-loop the container: deterministic triage
            # keeps working and the model path answers 503 provider_not_configured.
            logger.error("llm_not_configured error=%s", exc)
            router = LLMRouter([UnconfiguredProvider(str(exc))], configured=False)
        dlq = DeadLetterQueue(resolved.dlq_path)
        application.state.pipeline = TriagePipeline(
            prefilter,
            router,
            dlq=dlq,
            retry_policy=RetryPolicy(
                max_attempts=resolved.llm_retry_attempts,
                give_up_on=(LLMConfigError, LLMOutputError),
            ),
        )
        application.state.settings = resolved
        logger.info(
            "worker_started version=%s backend=%s fail_mode=%s providers=%s",
            __version__,
            store.backend,
            resolved.dedupe_fail_mode,
            router.describe(),
        )
        try:
            yield
        finally:
            store.close()

    application = FastAPI(
        title="aws-n8n-agent-mesh triage worker",
        version=__version__,
        description=(
            "Deterministic pre-filter + strict-schema LLM triage for n8n workflows. "
            "Every response is validated against src/schemas.py before it leaves the process."
        ),
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def body_size_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        declared = request.headers.get("content-length")
        limit = resolved.max_request_bytes
        if declared is not None:
            try:
                too_large = int(declared) > limit
            except ValueError:
                too_large = True
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={"detail": {"error": "request_too_large", "limit_bytes": limit}},
                )
        return await call_next(request)

    @application.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        traceparent = request.headers.get("traceparent")
        trace_id = bind_trace_id(resolve_trace_id(request.headers.get(TRACE_HEADER), traceparent))
        request.state.trace_id = trace_id
        started = time.perf_counter()
        response = await call_next(request)
        response.headers[TRACE_HEADER] = trace_id
        response.headers["traceparent"] = f"00-{trace_id * 2}-{trace_id}-01"
        response.headers["x-process-time-ms"] = f"{(time.perf_counter() - started) * 1000:.2f}"
        return response

    @application.get("/metrics", tags=["ops"], include_in_schema=False)
    def prometheus_metrics() -> Response:
        if not resolved.metrics_enabled:
            return JSONResponse(status_code=404, content={"detail": {"error": "metrics_disabled"}})
        return Response(content=metrics.render_metrics(), media_type=metrics.CONTENT_TYPE_LATEST)

    @application.get("/health", tags=["ops"])
    def health(request: Request) -> dict[str, Any]:
        state = request.app.state
        active_pipeline: TriagePipeline | None = getattr(state, "pipeline", None)
        if active_pipeline is None:
            return {"status": "starting", "version": __version__}
        store = active_pipeline.prefilter.store
        provider_mode = active_pipeline.router.primary.name
        redis_ok = store.ping()
        reasons: list[str] = []
        if isinstance(store, ResilientDedupeStore):
            reasons = store.degraded_reasons()
        metrics.set_dlq_depth(active_pipeline.dlq.size())
        return {
            "status": "ok" if redis_ok and not reasons else "degraded",
            "version": __version__,
            "uptime_seconds": round(time.time() - STARTED_AT, 1),
            "dedupe_backend": store.backend,
            "dedupe_fail_mode": getattr(store, "fail_mode", "n/a"),
            "degraded": reasons,
            "redis_reachable": redis_ok,
            "provider_mode": provider_mode,
            "providers": active_pipeline.router.describe(),
            "dlq_path": str(active_pipeline.dlq.path),
            "dlq_depth": active_pipeline.dlq.size(),
        }

    @application.post("/v1/triage", response_model=TriageResponse, tags=["triage"])
    def triage(event: TriageEvent, request: Request) -> Response:
        active_pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
        if active_pipeline is None:  # pragma: no cover - lifespan always sets this
            return JSONResponse(status_code=503, content={"detail": {"error": "worker_not_ready"}})

        trace_id = getattr(request.state, "trace_id", None)
        try:
            response, telemetry = active_pipeline.triage(event, trace_id=trace_id)
        except DuplicateInFlight as exc:
            return JSONResponse(
                status_code=409,
                headers={"Retry-After": str(exc.retry_after_seconds)},
                content={
                    "detail": {
                        "error": "duplicate_in_flight",
                        "event_id": event.event_id,
                        "retry_after_seconds": exc.retry_after_seconds,
                        "trace_id": trace_id,
                        "hint": "The original request is still processing; retry after the hinted delay.",
                    }
                },
            )
        except PipelineError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "error": "triage_failed",
                        "reason": exc.reason or "provider_error",
                        "stage": exc.stage,
                        "event_id": event.event_id,
                        "attempts": exc.attempts,
                        "trace_id": trace_id,
                        "dead_letter": str(active_pipeline.dlq.path),
                        "hint": "Event was dead-lettered. Inspect with `python -m src.dlq inspect`.",
                    }
                },
            )
        except LLMConfigError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "error": "provider_not_configured",
                        "message": str(exc),
                        "trace_id": trace_id,
                    }
                },
            )
        except StoreUnavailable as exc:
            # Fail-closed mode: refuse rather than double-spend, but answer 503
            # with a reason instead of letting the exception become a 500.
            return JSONResponse(
                status_code=503,
                headers={"Retry-After": "5"},
                content={
                    "detail": {
                        "error": "dedupe_unavailable",
                        "message": str(exc),
                        "trace_id": trace_id,
                    }
                },
            )

        request.app.state.last_telemetry = telemetry
        return JSONResponse(
            status_code=200,
            headers={"x-injection-signals": str(telemetry.injection_signals)},
            content=response.model_dump(mode="json"),
        )

    @application.get("/v1/dlq", tags=["ops"])
    def dlq_tail(request: Request, limit: int = 20) -> dict[str, Any]:
        active_pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
        if active_pipeline is None:  # pragma: no cover
            return {"count": 0, "entries": [], "payload_redacted": True}
        _require_ops(request, resolved)
        authorised = _ops_authorised(request, resolved)
        bounded = max(1, min(limit, 200))
        entries = active_pipeline.dlq.tail(bounded)
        rendered: list[dict[str, Any]] = []
        for entry in entries:
            item = entry.model_dump(mode="json")
            if not authorised and item.get("payload") is not None:
                item["payload"] = None
            rendered.append(item)
        return {
            "count": len(rendered),
            "payload_redacted": not authorised,
            "stats": active_pipeline.dlq.stats(),
            "entries": rendered,
        }

    @application.post("/v1/dlq/n8n", status_code=202, tags=["ops"])
    def dlq_from_n8n(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        """Record an n8n Error Trigger payload as a dead letter (ADR-0008)."""
        active_pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
        if active_pipeline is None:  # pragma: no cover
            return {"recorded": False}
        _require_ops(request, resolved)

        execution_raw = body.get("execution")
        execution: dict[str, Any] = execution_raw if isinstance(execution_raw, dict) else {}
        error_raw = body.get("error") or execution.get("error") or {}
        message = error_raw.get("message") if isinstance(error_raw, dict) else str(error_raw)
        trace_id = getattr(request.state, "trace_id", None)
        active_pipeline.dlq.write(
            DeadLetterEntry(
                failed_at=datetime.now(UTC),
                stage="n8n",
                reason=ReasonCode.N8N_WORKFLOW_ERROR,
                error_type=str(body.get("error_type") or "WorkflowError"),
                error=str(message or "n8n workflow failed")[:1000],
                attempts=1,
                event_id=str(execution.get("id") or body.get("event_id") or "") or None,
                source=str(body.get("workflow") or body.get("workflow_name") or "") or None,
                trace_id=trace_id,
                payload_digest=_digest(body),
                payload=body,
                traceback_tail=str(body.get("lastNodeExecuted") or "")[:200] or None,
                retryable=False,
            )
        )
        return {"recorded": True, "reason": str(ReasonCode.N8N_WORKFLOW_ERROR), "trace_id": trace_id}

    return application


app = create_app()


def main() -> None:  # pragma: no cover - entrypoint
    import uvicorn

    uvicorn.run(
        "src.api:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":  # pragma: no cover
    main()
