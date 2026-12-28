"""Environment contract, in one place.

Every value has a safe default so ``docker compose up`` cannot crash on a
missing variable, and so CI/tests run with no configuration at all. Real
secrets are read from the environment only -- never from a committed file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

__all__ = ["Settings"]


def _env_int(env: dict[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(env: dict[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(env: dict[str, str], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Runtime configuration for the worker."""

    redis_url: str | None = None
    allow_memory_fallback: bool = True
    dedupe_fail_mode: str = "open"
    idempotency_ttl_seconds: int = 7 * 24 * 3600
    idempotency_lease_seconds: int = 60
    dedupe_memory_max_entries: int = 10_000
    max_request_bytes: int = 262_144
    worker_threads: int = 80
    ops_api_token: str | None = None
    metrics_enabled: bool = True
    llm_mode: str = "auto"
    llm_max_attempts: int = 2
    llm_retry_attempts: int = 3
    dlq_path: Path = field(default_factory=lambda: Path("data/dlq.jsonl"))
    replay_latency_ms: float = 0.0
    log_level: str = "INFO"
    env: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        resolved = dict(os.environ if env is None else env)
        redis_url = resolved.get("REDIS_URL", "").strip() or None
        return cls(
            redis_url=redis_url,
            allow_memory_fallback=_env_bool(resolved, "ALLOW_MEMORY_FALLBACK", True),
            dedupe_fail_mode=(resolved.get("DEDUPE_FAIL_MODE", "open").strip().lower() or "open"),
            idempotency_ttl_seconds=_env_int(resolved, "IDEMPOTENCY_TTL_SECONDS", 7 * 24 * 3600),
            idempotency_lease_seconds=_env_int(resolved, "IDEMPOTENCY_LEASE_SECONDS", 60),
            dedupe_memory_max_entries=_env_int(resolved, "DEDUPE_MEMORY_MAX_ENTRIES", 10_000),
            max_request_bytes=_env_int(resolved, "MAX_REQUEST_BYTES", 262_144),
            worker_threads=_env_int(resolved, "WORKER_THREADS", 80),
            ops_api_token=(resolved.get("OPS_API_TOKEN", "").strip() or None),
            metrics_enabled=_env_bool(resolved, "METRICS_ENABLED", True),
            llm_mode=resolved.get("LLM_MODE", "auto").strip().lower() or "auto",
            llm_max_attempts=_env_int(resolved, "LLM_MAX_ATTEMPTS", 2),
            llm_retry_attempts=_env_int(resolved, "LLM_RETRY_ATTEMPTS", 3),
            dlq_path=Path(resolved.get("DLQ_PATH", "data/dlq.jsonl")),
            replay_latency_ms=_env_float(resolved, "REPLAY_LATENCY_MS", 0.0),
            log_level=resolved.get("LOG_LEVEL", "INFO").upper(),
            env=resolved,
        )

    def provider_keys(self) -> dict[str, str]:
        """Credential view passed to :func:`src.router.build_router`."""
        keys = {"LLM_MODE": self.llm_mode, "ALLOW_REPLAY_FALLBACK": "true"}
        for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "GEMINI_MODEL", "OPENAI_MODEL"):
            value = self.env.get(name)
            if value:
                keys[name] = value
        return keys
