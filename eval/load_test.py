#!/usr/bin/env python3
"""Concurrent-load measurement for the triage worker.

Locust drives real HTTP against a running worker; the script runs one scenario
per concurrency level, records p50/p95/p99, the route mix and the prefilter's
LLM-avoidance ratio, and writes ``eval/load_results.json``. The committed chart
``docs/assets/latency_under_load.png`` is rendered from that file.

    docker compose up -d redis worker            # or: uvicorn src.api:app
    python eval/load_test.py --clients 1,10,50 --duration 12

Notes
-----
* Every request carries a unique ``event_id`` so the measurement is of fresh
  work, not of the dedupe cache (dedupe is measured separately in the eval).
* Without a provider key the worker runs in replay mode; set
  ``REPLAY_LATENCY_MS`` on the worker to model provider latency. The result file
  records which mode produced the numbers, and the chart title repeats it.
* Locust uses gevent; this script patches the stdlib before importing anything
  network-facing, which is the documented way to embed Locust in another tool.
"""

from __future__ import annotations

from gevent import monkey  # type: ignore[import-untyped]

monkey.patch_all()

import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import uuid  # noqa: E402
from collections import Counter  # noqa: E402
from datetime import UTC, datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import gevent  # noqa: E402
import requests  # noqa: E402
from locust import HttpUser, between, task  # type: ignore[attr-defined]  # noqa: E402
from locust.env import Environment  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = REPO_ROOT / "eval" / "load_results.json"

ROUTE_COUNTS: Counter[str] = Counter()
STATUS_COUNTS: Counter[str] = Counter()

# Half the traffic is unambiguous (prefilter decides), half is ambiguous (model).
RULE_EVENTS = [
    {
        "source": "zoho",
        "sender": "oncall@example.com",
        "subject": "[SEV1] payments API returning 500s",
        "body": "Production is down for checkout. Incident opened; rollback is ready.",
    },
    {
        "source": "github",
        "sender": "notifications@example.com",
        "subject": "[acme-labs/widget] CI failed on main",
        "body": "Workflow run failed on branch main; build failed at the test step.",
    },
    {
        "source": "luma",
        "sender": "calendar@example.com",
        "subject": "Invite: platform review, Thursday 16:00",
        "body": "You are invited to the platform review. Agenda attached; RSVP by Wednesday.",
    },
]

LLM_EVENTS = [
    {
        "source": "outlook",
        "sender": "someone@example.com",
        "subject": "Quick question about the rollout",
        "body": "Do we still plan to switch the default on Monday, or wait for the next window?",
    },
    {
        "source": "icloud",
        "sender": "friend@example.net",
        "subject": "Notes from the offsite",
        "body": "Here are the rough notes we jotted down; nothing decided yet, just context.",
    },
    {
        "source": "zoho",
        "sender": "vendor@example.org",
        "subject": "Following up on our call",
        "body": "Sending the docs we discussed. Let me know what you think when you get a chance.",
    },
]


def _payload() -> dict[str, Any]:
    base = RULE_EVENTS[uuid.uuid4().int % len(RULE_EVENTS)] if uuid.uuid4().int % 2 == 0 else LLM_EVENTS[uuid.uuid4().int % len(LLM_EVENTS)]
    return {**base, "event_id": f"load-{uuid.uuid4().hex[:12]}"}


class TriageUser(HttpUser):
    """One virtual user: post an event, record which route answered it."""

    wait_time = between(0.0, 0.05)

    @task
    def triage(self) -> None:
        with self.client.post("/v1/triage", json=_payload(), catch_response=True) as response:
            STATUS_COUNTS[str(response.status_code)] += 1
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}: {response.text[:120]}")
                return
            route = response.json().get("route", "unknown")
            ROUTE_COUNTS[route] += 1
            response.success()


def _git_sha() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def _worker_health(base_url: str) -> dict[str, Any]:
    response = requests.get(f"{base_url.rstrip('/')}/health", timeout=5)
    response.raise_for_status()
    return response.json()


def run_scenario(base_url: str, clients: int, duration: float, spawn_rate: float | None) -> dict[str, Any]:
    ROUTE_COUNTS.clear()
    STATUS_COUNTS.clear()
    env = Environment(user_classes=[TriageUser], host=base_url)
    runner = env.create_local_runner()
    runner.start(user_count=clients, spawn_rate=spawn_rate or max(1.0, clients / 2))
    gevent.sleep(duration)
    runner.stop()
    runner.greenlet.join(timeout=30)

    total = env.stats.total
    requests_made = total.num_requests
    failures = total.num_failures
    routes = dict(ROUTE_COUNTS)
    answered = sum(routes.values()) or 1
    return {
        "clients": clients,
        "duration_s": duration,
        "requests": requests_made,
        "failures": failures,
        "rps": round(total.current_rps, 2),
        "latency_ms": {
            "p50": round(total.get_response_time_percentile(0.5) or 0.0, 2),
            "p95": round(total.get_response_time_percentile(0.95) or 0.0, 2),
            "p99": round(total.get_response_time_percentile(0.99) or 0.0, 2),
            "mean": round(total.avg_response_time or 0.0, 2),
        },
        "routes": routes,
        "llm_avoidance": round((routes.get("rule", 0) + routes.get("cache", 0)) / answered, 4),
        "status_codes": dict(STATUS_COUNTS),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure latency under concurrent load.")
    parser.add_argument("--base-url", default=os.getenv("WORKER_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--clients", default="1,10,50")
    parser.add_argument("--duration", type=float, default=12.0)
    parser.add_argument("--out", type=Path, default=OUT_PATH)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    health = _worker_health(args.base_url)
    levels = [int(value) for value in args.clients.split(",") if value.strip()]
    scenarios = []
    for clients in levels:
        if not args.quiet:
            print(f"scenario: {clients} concurrent clients for {args.duration:.0f}s", file=sys.stderr)
        scenarios.append(run_scenario(args.base_url, clients, args.duration, spawn_rate=float(clients)))

    payload = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "target": args.base_url,
        "method": "locust local runner, HttpUser over real HTTP; unique event_id per request",
        "worker": {
            "provider_mode": health.get("provider_mode"),
            "dedupe_backend": health.get("dedupe_backend"),
            "version": health.get("version"),
        },
        "environment": {
            "git_sha": _git_sha(),
            "python": sys.version.split()[0],
            "hostname": socket.gethostname(),
            "cpu_count": os.cpu_count(),
            "replay_latency_ms": os.getenv("REPLAY_LATENCY_MS", "0"),
            "worker_threads": os.getenv("WORKER_THREADS", "unknown"),
        },
        "scenarios": scenarios,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if not args.quiet:
        for scenario in scenarios:
            print(
                f"  clients={scenario['clients']:<3} rps={scenario['rps']:<7} "
                f"p50={scenario['latency_ms']['p50']:<8} p95={scenario['latency_ms']['p95']:<8} "
                f"failures={scenario['failures']} avoidance={scenario['llm_avoidance']:.0%}",
                file=sys.stderr,
            )
        print(f"wrote {args.out}")

    failed = [scenario for scenario in scenarios if scenario["failures"]]
    if failed:
        print(f"FAIL: {len(failed)} scenario(s) recorded failures", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
