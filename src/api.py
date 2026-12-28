"""FastAPI worker -- the single HTTP contract every n8n workflow calls.

Endpoints
---------
``POST /v1/triage``  Classify one event. Returns :class:`TriageResponse`.
``GET  /health``     Liveness + dependency status (Redis, provider mode, version).
``GET  /v1/dlq``     Read-only tail of the dead-letter log, for operators.

Design notes
------------
* Handlers are sync ``def`` on purpose: FastAPI runs them in its threadpool, so
  blocking Redis/HTTP clients never stall the event loop.
* A failed model call returns **503** with the event id and the dead-letter
  location, never a 500 with a stack trace. n8n's retry policy keys off that.
* ``/health`` reports ``degraded`` (200) instead of ``down`` when Redis is
  missing, because the worker can still serve traffic with in-memory dedupe.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from src import __version__
from src.dlq import DeadLetterQueue, RetryPolicy
from src.pipeline import DuplicateInFlight, PipelineError, TriagePipeline
from src.prefilter import Prefilter, make_store
from src.router import LLMConfigError, LLMRouter, UnconfiguredProvider, build_router
from src.schemas import TriageEvent, TriageResponse
from src.settings import Settings

logger = logging.getLogger(__name__)

__all__ = ["app", "create_app"]

STARTED_AT = time.time()


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}',
    )


def create_app(settings: Settings | None = None, pipeline: TriagePipeline | None = None) -> FastAPI:
    """Application factory.

    Tests inject a pipeline directly; production builds one from the environment
    inside the lifespan so a bad config fails at boot, not on first request.
    """
    resolved = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        _configure_logging(resolved.log_level)
        if pipeline is not None:
            application.state.pipeline = pipeline
            application.state.settings = resolved
            yield
            return

        store = make_store(resolved.redis_url, allow_memory=resolved.allow_memory_fallback)
        prefilter = Prefilter(store=store)
        try:
            router = build_router(
                mode=resolved.llm_mode,
                env=resolved.provider_keys(),
                replay_latency_ms=resolved.replay_latency_ms or None,
            )
        except LLMConfigError as exc:
            # A missing key must not crash-loop the container: deterministic triage
            # keeps working and the model path answers 503 provider_not_configured.
            logger.error("llm_not_configured: %s", exc)
            router = LLMRouter([UnconfiguredProvider(str(exc))], configured=False)
        dlq = DeadLetterQueue(resolved.dlq_path)
        application.state.pipeline = TriagePipeline(
            prefilter,
            router,
            dlq=dlq,
            retry_policy=RetryPolicy(max_attempts=resolved.llm_retry_attempts),
        )
        application.state.settings = resolved
        logger.info(
            "worker_started version=%s backend=%s providers=%s",
            __version__,
            store.backend,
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
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:16]
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["x-request-id"] = request_id
        response.headers["x-process-time-ms"] = f"{(time.perf_counter() - started) * 1000:.2f}"
        return response

    @application.get("/health", tags=["ops"])
    def health(request: Request) -> dict[str, Any]:
        state = request.app.state
        active_pipeline: TriagePipeline | None = getattr(state, "pipeline", None)
        if active_pipeline is None:
            return {"status": "starting", "version": __version__}
        store = active_pipeline.prefilter.store
        provider_mode = active_pipeline.router.primary.name
        redis_ok = store.ping()
        return {
            "status": "ok" if redis_ok else "degraded",
            "version": __version__,
            "uptime_seconds": round(time.time() - STARTED_AT, 1),
            "dedupe_backend": store.backend,
            "redis_reachable": redis_ok,
            "provider_mode": provider_mode,
            "providers": active_pipeline.router.describe(),
            "dlq_path": str(active_pipeline.dlq.path),
            "dlq_depth": active_pipeline.dlq.size() if redis_ok else None,
        }

    @application.post("/v1/triage", response_model=TriageResponse, tags=["triage"])
    def triage(event: TriageEvent, request: Request) -> Response:
        active_pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
        if active_pipeline is None:  # pragma: no cover - lifespan always sets this
            return JSONResponse(status_code=503, content={"detail": {"error": "worker_not_ready"}})

        try:
            response, telemetry = active_pipeline.triage(event)
        except DuplicateInFlight:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": {
                        "error": "duplicate_in_flight",
                        "event_id": event.event_id,
                        "hint": "The original request is still processing; retry after backoff.",
                    }
                },
            )
        except PipelineError as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": {
                        "error": "triage_failed",
                        "stage": exc.stage,
                        "event_id": event.event_id,
                        "attempts": exc.attempts,
                        "dead_letter": str(active_pipeline.dlq.path),
                        "hint": "Event was dead-lettered. Replay via GET /v1/dlq, or retry later.",
                    }
                },
            )
        except LLMConfigError as exc:
            return JSONResponse(
                status_code=503,
                content={"detail": {"error": "provider_not_configured", "message": str(exc)}},
            )

        request.app.state.last_telemetry = telemetry
        return JSONResponse(status_code=200, content=response.model_dump(mode="json"))

    @application.get("/v1/dlq", tags=["ops"])
    def dlq_tail(request: Request, limit: int = 20) -> dict[str, Any]:
        active_pipeline: TriagePipeline | None = getattr(request.app.state, "pipeline", None)
        if active_pipeline is None:  # pragma: no cover
            return {"entries": []}
        bounded = max(1, min(limit, 200))
        entries = active_pipeline.dlq.tail(bounded)
        return {
            "count": len(entries),
            "entries": [entry.model_dump(mode="json") for entry in entries],
        }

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
