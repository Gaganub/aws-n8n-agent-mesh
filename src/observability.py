"""Structured logging and trace propagation.

The n8n workflows already send ``x-request-id``; the worker now keeps it (or a
W3C ``traceparent`` span id) as the correlation id for the whole request, so a
log line, a response body and a dead-letter entry can be joined by one value
(ADR-0007). Logs are single-line JSON: shippable to CloudWatch without a parser.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "JsonFormatter",
    "bind_trace_id",
    "configure_logging",
    "current_trace_id",
    "new_trace_id",
    "resolve_trace_id",
]

TRACE_HEADER = "x-request-id"

_trace_id: ContextVar[str | None] = ContextVar("trace_id", default=None)

_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_TRACEPARENT_FLAGS = re.compile(r"^[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$", re.IGNORECASE)


def new_trace_id() -> str:
    """16 hex characters: compact enough for a header, wide enough to be unique."""
    return uuid.uuid4().hex[:16]


def resolve_trace_id(*candidates: str | None) -> str:
    """First usable candidate wins; anything else is replaced, never trusted blindly.

    Accepts a bare 16-hex request id or a W3C ``traceparent`` header, ignores
    everything else, and always returns a safe value (a header value must never
    be able to inject newlines into logs).
    """
    for candidate in candidates:
        if not candidate:
            continue
        value = candidate.strip()
        match = _TRACEPARENT.match(value) or _TRACEPARENT_FLAGS.match(value)
        if match:
            return match.group(2).lower()
        if _HEX16.match(value.lower()):
            return value.lower()
    return new_trace_id()


def bind_trace_id(trace_id: str) -> str:
    _trace_id.set(trace_id)
    return trace_id


def current_trace_id() -> str | None:
    return _trace_id.get()


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the active trace id and structured fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "trace_id": getattr(record, "trace_id", None) or current_trace_id(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)[-2000:]
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    # uvicorn installs its own handlers; keep them but route through JSON too.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
