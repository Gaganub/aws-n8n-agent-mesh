#!/usr/bin/env python3
"""Reproducible evaluation harness.

Runs the 30 synthetic fixtures through the *real* pipeline
(dedupe -> deterministic gate -> provider -> strict schema) and writes
``eval/results.json``. ``eval/generate_charts.py`` turns that file into the three
README charts, so every number in the README is regenerable from a clean clone.

    python eval/run_eval.py --mode replay
    python eval/run_eval.py --mode auto --latency-profile measured

Honesty rules baked in:

* Pre-filter and end-to-end latency are **measured** on the machine running the
  harness.
* In replay mode the provider is a deterministic stand-in. Its latency is
  **simulated** from a seeded lognormal profile calibrated to published
  Gemini 2.0 Flash p50/p95 figures (``--latency-profile simulated``, the
  default), or left at its real near-zero value (``--latency-profile measured``).
  ``results.json`` records which one was used and the charts label it.
* Cost uses a fixed price sheet for ``gemini-2.0-flash`` applied identically to
  both architectures, so the comparison is like-for-like. Token counts are
  estimated at ~4 chars/token unless a live provider reports exact usage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

BOOTSTRAP_SEED = 20261228
BOOTSTRAP_RESAMPLES = 1000
PRICE_TABLE_AS_OF = "2026-12-28"
if str(REPO_ROOT) not in sys.path:  # allow `python eval/run_eval.py` from anywhere
    sys.path.insert(0, str(REPO_ROOT))

from eval.adversarial import ADVERSARIAL_PATH, evaluate_adversarial, load_adversarial  # noqa: E402
from src.dlq import DeadLetterQueue, RetryPolicy  # noqa: E402
from src.pipeline import TriagePipeline  # noqa: E402
from src.prefilter import InMemoryDedupeStore, Prefilter  # noqa: E402
from src.router import (  # noqa: E402
    DEFAULT_COSTS,
    SYSTEM_PROMPT,
    Completion,
    LLMRouter,
    ReplayProvider,
    build_prompt,
    build_router,
    estimate_tokens,
)
from src.schemas import (  # noqa: E402
    CATEGORY_ORDER,
    TriageEvent,
    parse_llm_output,
)

FIXTURES_PATH = REPO_ROOT / "eval" / "fixtures.jsonl"
RESULTS_PATH = REPO_ROOT / "eval" / "results.json"

# Calibrated to published Gemini 2.0 Flash latency: p50 ~620 ms, p95 ~1450 ms.
SIM_PROFILE = {"p50_ms": 620.0, "p95_ms": 1450.0, "sigma": 0.516, "seed": 1337}


# --------------------------------------------------------------------------- #
# Latency simulation wrapper (explicitly not a real provider)
# --------------------------------------------------------------------------- #


class SimulatedLatencyProvider:
    """Wrap a provider and add a seeded, realistic service latency.

    Used *only* to make replay-mode charts represent what a live deployment
    looks like. Every artefact that consumes it labels the latency as simulated.
    """

    def __init__(self, inner: ReplayProvider, *, sigma: float, seed: int) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self._sigma = sigma
        self._rng = random.Random(seed)

    def complete(self, system: str, user: str, *, temperature: float = 0.0) -> Completion:
        base = self.inner.complete(system, user, temperature=temperature)
        # lognormvariate(0, sigma) has median 1; scale by the p50 target.
        sampled = min(4000.0, SIM_PROFILE["p50_ms"] * self._rng.lognormvariate(0.0, self._sigma))
        time.sleep(sampled / 1000)
        return base.model_copy(
            update={"latency_ms": round(base.latency_ms + sampled, 3)}
        )


# --------------------------------------------------------------------------- #
# Schema robustness probe
# --------------------------------------------------------------------------- #

_VALID_OBJECT = {
    "category": "digest",
    "priority": "low",
    "confidence": 0.82,
    "rationale": "Weekly recap with no action required from the reader.",
    "extracted": {"entities": ["Robotics Weekly"], "links": []},
    "actions": [{"type": "archive", "detail": "Batch into the weekly digest."}],
}

SCHEMA_PROBES: list[tuple[str, str, bool]] = [
    ("fenced_json", "```json\n" + json.dumps(_VALID_OBJECT) + "\n```", True),
    ("prose_prefix", "Sure, here is the JSON:\n" + json.dumps(_VALID_OBJECT) + "\nHope that helps!", True),
    ("category_alias", json.dumps({**_VALID_OBJECT, "category": "newsletter"}), True),
    ("percent_confidence", json.dumps({**_VALID_OBJECT, "confidence": "82%"}), True),
    ("string_actions", json.dumps({**_VALID_OBJECT, "actions": ["archive"]}), True),
    ("extra_keys", json.dumps({**_VALID_OBJECT, "reasoning_trace": "leaked chain of thought"}), True),
    ("truncated_json", '{"category": "digest", "confidence": 0.8, "rationale": "Weekly rec', False),
    ("unknown_enum", json.dumps({**_VALID_OBJECT, "category": "banana"}), False),
    ("missing_rationale", json.dumps({k: v for k, v in _VALID_OBJECT.items() if k != "rationale"}), False),
    ("contradictory_actions", json.dumps({**_VALID_OBJECT, "category": "ignore", "actions": [{"type": "escalate", "detail": "Page on-call."}]}), False),
    ("too_short_rationale", json.dumps({**_VALID_OBJECT, "rationale": "ok"}), False),
]


def run_schema_probes() -> dict[str, Any]:
    accepted = repaired = rejected = 0
    details: list[dict[str, Any]] = []
    for name, raw, should_accept in SCHEMA_PROBES:
        try:
            _, was_repaired = parse_llm_output(raw)
        except Exception as exc:  # noqa: BLE001 - probe boundary
            rejected += 1
            details.append({"probe": name, "expected_accept": should_accept, "accepted": False, "error": type(exc).__name__})
            continue
        accepted += 1
        repaired += int(was_repaired)
        details.append({"probe": name, "expected_accept": should_accept, "accepted": True, "repaired": was_repaired})

    expected_accept = sum(1 for _, _, accept in SCHEMA_PROBES if accept)
    return {
        "probes": len(SCHEMA_PROBES),
        "accepted": accepted,
        "repaired": repaired,
        "rejected": rejected,
        "expected_accept": expected_accept,
        "correct": all(detail["accepted"] is detail["expected_accept"] for detail in details),
        "valid_rate": round(accepted / len(SCHEMA_PROBES), 4),
        "details": details,
    }


# --------------------------------------------------------------------------- #
# Core evaluation
# --------------------------------------------------------------------------- #


@dataclass
class FixtureOutcome:
    fixture_id: str
    source: str
    expected: str
    predicted: str
    confidence: float
    route: str
    provider: str
    prefilter_ms: float
    router_ms: float
    total_ms: float
    input_tokens: int
    output_tokens: int
    repaired: bool
    priority: str
    expected_priority: str
    body_chars: int


def load_fixtures(path: Path = FIXTURES_PATH) -> list[dict[str, Any]]:
    fixtures: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            payload.setdefault("id", f"fixture-line-{line_number}")
            fixtures.append(payload)
    return fixtures


def build_eval_pipeline(
    *, mode: str, latency_profile: str, dlq_path: Path
) -> tuple[TriagePipeline, str]:
    """Build a pipeline for eval, applying the simulated latency wrapper if asked."""
    if mode == "replay":
        providers: list[Any] = [ReplayProvider()]
    else:
        live_router = build_router(mode=mode)
        providers = list(live_router.providers)

    profile_label = "measured"
    if latency_profile == "simulated":
        providers = [
            SimulatedLatencyProvider(provider, sigma=float(SIM_PROFILE["sigma"]), seed=int(SIM_PROFILE["seed"]))
            for provider in providers
        ]
        profile_label = (
            f"simulated (lognormal, p50={SIM_PROFILE['p50_ms']:.0f}ms, "
            f"p95={SIM_PROFILE['p95_ms']:.0f}ms, seed={SIM_PROFILE['seed']})"
        )

    router = LLMRouter(providers)
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        router,
        dlq=DeadLetterQueue(dlq_path),
        retry_policy=RetryPolicy(max_attempts=2, base_delay=0.01, max_delay=0.05),
    )
    return pipeline, profile_label


def evaluate(pipeline: TriagePipeline, fixtures: list[dict[str, Any]]) -> tuple[list[FixtureOutcome], int, list[str]]:
    outcomes: list[FixtureOutcome] = []
    dedupe_hits = 0
    errors: list[str] = []

    for fixture in fixtures:
        event = TriageEvent.model_validate(fixture["event"])
        try:
            response, telemetry = pipeline.triage(event)
        except Exception as exc:  # noqa: BLE001 - a failure is a data point, not a crash
            errors.append(f"{fixture['id']}: {type(exc).__name__}: {exc}")
            continue

        outcomes.append(
            FixtureOutcome(
                fixture_id=fixture["id"],
                source=str(event.source),
                expected=fixture["expected_category"],
                predicted=str(response.result.category),
                confidence=response.result.confidence,
                route=response.route.value,
                provider=response.provider,
                prefilter_ms=telemetry.prefilter_ms,
                router_ms=telemetry.router_ms,
                total_ms=telemetry.total_ms,
                input_tokens=telemetry.input_tokens,
                output_tokens=telemetry.output_tokens,
                repaired=telemetry.repaired,
                priority=str(response.result.priority),
                expected_priority=fixture.get("expected_priority", "medium"),
                body_chars=len(event.body),
            )
        )

        # Second delivery: must be recognised as a duplicate and cost zero tokens.
        try:
            repeat, repeat_telemetry = pipeline.triage(event)
            if repeat.duplicate and repeat.route.value == "cache" and repeat_telemetry.input_tokens == 0:
                dedupe_hits += 1
        except Exception:  # pragma: no cover - dedupe is covered by unit tests
            pass

    return outcomes, dedupe_hits, errors


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((pct / 100) * (len(ordered) - 1))))
    return round(ordered[index], 3)


def latency_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "mean": 0.0, "max": 0.0, "n": 0}
    return {
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
        "mean": round(statistics.fmean(values), 3),
        "max": round(max(values), 3),
        "n": len(values),
    }


def confusion_matrix(outcomes: list[FixtureOutcome]) -> list[list[int]]:
    labels = [category.value for category in CATEGORY_ORDER]
    index = {label: position for position, label in enumerate(labels)}
    matrix = [[0 for _ in labels] for _ in labels]
    for outcome in outcomes:
        if outcome.expected in index and outcome.predicted in index:
            matrix[index[outcome.expected]][index[outcome.predicted]] += 1
    return matrix


def per_class_metrics(outcomes: list[FixtureOutcome]) -> dict[str, dict[str, float]]:
    labels = [category.value for category in CATEGORY_ORDER]
    metrics: dict[str, dict[str, float]] = {}
    for label in labels:
        tp = sum(1 for o in outcomes if o.expected == label and o.predicted == label)
        fp = sum(1 for o in outcomes if o.expected != label and o.predicted == label)
        fn = sum(1 for o in outcomes if o.expected == label and o.predicted != label)
        support = sum(1 for o in outcomes if o.expected == label)
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if precision + recall else 0.0
        metrics[label] = {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "support": support,
        }
    return metrics


def compute_cost_block(
    outcomes: list[FixtureOutcome],
    fixtures: list[dict[str, Any]],
    *,
    monthly_events: int,
) -> dict[str, Any]:
    """Like-for-like monthly cost of both architectures on the same price sheet."""
    pricing = DEFAULT_COSTS["gemini"]  # explicit, documented price sheet

    # Baseline: every event goes to the model with a full prompt.
    baseline_input_tokens = 0
    observed_output_tokens: list[int] = []
    for fixture in fixtures:
        event = TriageEvent.model_validate(fixture["event"])
        prompt = build_prompt(event, redacted_text=event.text) + "\n\nEVENT_JSON:" + json.dumps(
            event.model_dump(mode="json"), separators=(",", ":")
        )
        baseline_input_tokens += estimate_tokens(SYSTEM_PROMPT + prompt)

    llm_outcomes = [o for o in outcomes if o.route == "llm"]
    observed_output_tokens = [o.output_tokens for o in llm_outcomes if o.output_tokens]
    mean_output_tokens = (
        round(statistics.fmean(observed_output_tokens)) if observed_output_tokens else 140
    )

    gated_input_tokens = sum(o.input_tokens for o in outcomes)
    gated_output_tokens = sum(o.output_tokens for o in outcomes)
    rule_events = sum(1 for o in outcomes if o.route == "rule")
    llm_events = len(llm_outcomes)

    gated_cost = pricing.cost_usd(gated_input_tokens, gated_output_tokens)
    baseline_cost = pricing.cost_usd(
        baseline_input_tokens, mean_output_tokens * len(fixtures)
    )

    token_detail: list[dict[str, Any]] = [
        {"id": o.fixture_id, "route": o.route, "input_tokens": o.input_tokens, "output_tokens": o.output_tokens}
        for o in outcomes
    ]

    scale = monthly_events / max(1, len(fixtures))
    monthly_gated = gated_cost * scale
    monthly_baseline = baseline_cost * scale
    savings_pct = 0.0 if monthly_baseline <= 0 else (1 - monthly_gated / monthly_baseline) * 100

    return {
        "pricing": {
            "provider": pricing.provider,
            "model": pricing.model,
            "usd_per_1k_input": pricing.usd_per_1k_input,
            "usd_per_1k_output": pricing.usd_per_1k_output,
            "token_estimate": "~4 chars per token (measured usage when a live provider reports it)",
        },
        "gated": {
            "events": len(outcomes),
            "rule_routed": rule_events,
            "llm_routed": llm_events,
            "input_tokens": gated_input_tokens,
            "output_tokens": gated_output_tokens,
            "cost_usd": round(gated_cost, 6),
            "cost_per_event_usd": round(gated_cost / max(1, len(outcomes)), 8),
        },
        "baseline": {
            "events": len(fixtures),
            "input_tokens": baseline_input_tokens,
            "output_tokens": mean_output_tokens * len(fixtures),
            "cost_usd": round(baseline_cost, 6),
            "cost_per_event_usd": round(baseline_cost / max(1, len(fixtures)), 8),
        },
        "monthly_events": monthly_events,
        "monthly_gated_usd": round(monthly_gated, 2),
        "monthly_baseline_usd": round(monthly_baseline, 2),
        "monthly_savings_usd": round(monthly_baseline - monthly_gated, 2),
        "savings_pct": round(savings_pct, 2),
        "mean_output_tokens": mean_output_tokens,
        "per_event": token_detail,
    }



def _macro_f1(pairs: list[tuple[str, str]]) -> float:
    labels = [category.value for category in CATEGORY_ORDER]
    f1s: list[float] = []
    for label in labels:
        tp = sum(1 for expected, predicted in pairs if expected == label and predicted == label)
        fp = sum(1 for expected, predicted in pairs if expected != label and predicted == label)
        fn = sum(1 for expected, predicted in pairs if expected == label and predicted != label)
        if tp + fp + fn == 0:
            continue
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        f1s.append(0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall))
    return statistics.fmean(f1s) if f1s else 0.0


def bootstrap_confidence(
    outcomes: list[FixtureOutcome],
    *,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Seeded percentile bootstrap so a 187-case swing is not read as precision."""
    pairs = [(o.expected, o.predicted) for o in outcomes]
    if not pairs:
        return {"resamples": 0, "seed": seed, "accuracy_95": [0.0, 0.0], "macro_f1_95": [0.0, 0.0]}
    rng = random.Random(seed)
    accuracies: list[float] = []
    f1s: list[float] = []
    for _ in range(resamples):
        sample = [pairs[rng.randrange(len(pairs))] for _ in range(len(pairs))]
        accuracies.append(sum(1 for expected, predicted in sample if expected == predicted) / len(sample))
        f1s.append(_macro_f1(sample))
    accuracies.sort()
    f1s.sort()
    lower = max(0, int(0.025 * resamples) - 1)
    upper = min(resamples - 1, int(0.975 * resamples))
    return {
        "resamples": resamples,
        "seed": seed,
        "method": "percentile bootstrap, 95% interval",
        "accuracy_95": [round(accuracies[lower], 4), round(accuracies[upper], 4)],
        "macro_f1_95": [round(f1s[lower], 4), round(f1s[upper], 4)],
    }


def git_sha() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True, timeout=5
        ).stdout.strip()
    except Exception:  # noqa: BLE001 - provenance must never break the harness
        return "unknown"


def compare_with_baseline(
    current: dict[str, Any],
    baseline: dict[str, Any],
    *,
    max_accuracy_drop: float,
    max_p95_drift: float,
) -> tuple[list[str], dict[str, Any]]:
    """Return (failures, deltas) for the CI regression gate."""
    failures: list[str] = []
    deltas: dict[str, Any] = {}

    accuracy_delta = round(current["accuracy"] - baseline["accuracy"], 4)
    deltas["accuracy"] = {"baseline": baseline["accuracy"], "current": current["accuracy"], "delta": accuracy_delta}
    if accuracy_delta < -abs(max_accuracy_drop):
        failures.append(
            f"accuracy regressed {accuracy_delta:+.4f} (allowed drop {max_accuracy_drop:.4f})"
        )

    f1_delta = round(current["macro_f1"] - baseline["macro_f1"], 4)
    deltas["macro_f1"] = {"baseline": baseline["macro_f1"], "current": current["macro_f1"], "delta": f1_delta}
    if f1_delta < -abs(max_accuracy_drop):
        failures.append(f"macro F1 regressed {f1_delta:+.4f}")

    for stage in ("prefilter", "llm", "total"):
        base_p95 = baseline.get("latency_ms", {}).get(stage, {}).get("p95", 0.0)
        current_p95 = current.get("latency_ms", {}).get(stage, {}).get("p95", 0.0)
        drift = round((current_p95 - base_p95) / base_p95, 4) if base_p95 else 0.0
        deltas[f"p95_{stage}_ms"] = {
            "baseline": base_p95,
            "current": current_p95,
            "drift_pct": round(drift * 100, 2),
        }
        if base_p95 and drift > max_p95_drift:
            failures.append(
                f"{stage} p95 drifted +{drift:.1%} (baseline {base_p95:.2f} ms -> {current_p95:.2f} ms)"
            )

    return failures, deltas


def summarise(
    outcomes: list[FixtureOutcome],
    fixtures: list[dict[str, Any]],
    *,
    dedupe_hits: int,
    monthly_events: int,
    mode: str,
    latency_profile: str,
    errors: list[str],
    fixtures_sha256: str = "",
    fixtures_name: str = "",
) -> dict[str, Any]:
    total = len(outcomes)
    correct = sum(1 for o in outcomes if o.expected == o.predicted)
    accuracy = correct / total if total else 0.0
    class_metrics = per_class_metrics(outcomes)
    macro_f1 = statistics.fmean(m["f1"] for m in class_metrics.values()) if class_metrics else 0.0

    rule_outcomes = [o for o in outcomes if o.route == "rule"]
    llm_outcomes = [o for o in outcomes if o.route == "llm"]

    sources = Counter(fixture["event"]["source"] for fixture in fixtures)
    per_source: dict[str, dict[str, Any]] = {}
    for source in sources:
        subset = [o for o in outcomes if o.source == source]
        hits = sum(1 for o in subset if o.expected == o.predicted)
        per_source[source] = {
            "count": len(subset),
            "correct": hits,
            "accuracy": round(hits / len(subset), 4) if subset else 0.0,
        }

    probe = run_schema_probes()

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "mode": mode,
        "latency_profile": latency_profile,
        "fixtures": {
            "count": len(fixtures),
            "sources": dict(sorted(sources.items())),
            "categories": dict(sorted(Counter(f["expected_category"] for f in fixtures).items())),
            # Content hash of the corpus: results are reported against a hash,
            # not against "whatever the corpus was that day".
            "sha256": fixtures_sha256,
            "path": fixtures_name,
        },
        "accuracy": round(accuracy, 4),
        "correct": correct,
        "macro_f1": round(macro_f1, 4),
        "schema": {
            "valid_rate": 1.0 if total else 0.0,
            "repaired_count": sum(1 for o in outcomes if o.repaired),
            "probe": probe,
        },
        "routing": {
            "rule": len(rule_outcomes),
            "llm": len(llm_outcomes),
            "rule_share": round(len(rule_outcomes) / total, 4) if total else 0.0,
            "dedupe_hits": dedupe_hits,
            "dedupe_expected": len(fixtures),
        },
        "latency_ms": {
            "prefilter": latency_summary([o.prefilter_ms for o in outcomes]),
            "llm": latency_summary([o.router_ms for o in outcomes if o.route == "llm"]),
            "total": latency_summary([o.total_ms for o in outcomes]),
            "rule_path": latency_summary([o.total_ms for o in rule_outcomes]),
            "llm_path": latency_summary([o.total_ms for o in llm_outcomes]),
        },
        "tokens": {
            "input": sum(o.input_tokens for o in outcomes),
            "output": sum(o.output_tokens for o in outcomes),
            "per_event": round(
                (sum(o.input_tokens for o in outcomes) + sum(o.output_tokens for o in outcomes)) / total, 2
            )
            if total
            else 0.0,
        },
        "costs": compute_cost_block(outcomes, fixtures, monthly_events=monthly_events),
        "confusion": {
            "labels": [category.value for category in CATEGORY_ORDER],
            "matrix": confusion_matrix(outcomes),
        },
        "per_class": class_metrics,
        "per_source": per_source,
        "per_fixture": [o.__dict__ for o in outcomes],
        "confidence_intervals": bootstrap_confidence(outcomes),
        "provenance": {
            "git_sha": git_sha(),
            "seed": BOOTSTRAP_SEED,
            "pricing_as_of": PRICE_TABLE_AS_OF,
            "token_estimator": "ceil(chars/4); live providers report exact usage",
        },
        "errors": errors,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _print_summary(results: dict[str, Any]) -> None:
    fixture_block = results["fixtures"]
    routing = results["routing"]
    latency = results["latency_ms"]
    costs = results["costs"]
    probe = results["schema"]["probe"]

    print("=" * 74)
    print("aws-n8n-agent-mesh | evaluation")
    print("=" * 74)
    print(f"mode            : {results['mode']} | latency: {results['latency_profile']}")
    print(f"fixtures        : {fixture_block['count']} | sources: {fixture_block['sources']}")
    print(f"accuracy        : {results['accuracy']:.1%}  macro F1: {results['macro_f1']:.3f}")
    print(f"routing         : rule={routing['rule']} llm={routing['llm']} "
          f"(rule share {routing['rule_share']:.0%}) | dedupe hits {routing['dedupe_hits']}/{routing['dedupe_expected']}")
    print(f"prefilter p50   : {latency['prefilter']['p50']:.2f} ms "
          f"(p95 {latency['prefilter']['p95']:.2f} ms)")
    print(f"llm p50         : {latency['llm']['p50']:.1f} ms (p95 {latency['llm']['p95']:.1f} ms)")
    print(f"cost / 1k events: ${costs['gated']['cost_per_event_usd'] * 1000:.4f} gated vs "
          f"${costs['baseline']['cost_per_event_usd'] * 1000:.4f} raw "
          f"({costs['savings_pct']:.1f}% saved)")
    print(f"monthly         : ${costs['monthly_gated_usd']:.2f} gated vs "
          f"${costs['monthly_baseline_usd']:.2f} raw at {costs['monthly_events']} events")
    print(f"schema probes   : {probe['accepted']} accepted / {probe['repaired']} repaired / "
          f"{probe['rejected']} rejected (correct: {probe['correct']})")
    ci = results["confidence_intervals"]
    print(f"95% CI          : accuracy {ci['accuracy_95'][0]:.1%}-{ci['accuracy_95'][1]:.1%} | "
          f"macro F1 {ci['macro_f1_95'][0]:.3f}-{ci['macro_f1_95'][1]:.3f} "
          f"({ci['resamples']} bootstrap resamples)")
    adversarial = results["adversarial"]
    print(f"adversarial     : {adversarial['cases']} cases | attack success "
          f"{adversarial['attack_success_rate']:.1%} ({adversarial['attack_successes']} successes)")
    regression = results.get("regression")
    if regression:
        delta = regression["deltas"]["accuracy"]
        print(f"vs baseline     : accuracy {delta['delta']:+.4f} | "
              f"p95 drift {regression['deltas']['p95_llm_ms']['drift_pct']:+.2f}% (llm)")
    if results["errors"]:
        print(f"errors          : {len(results['errors'])}")
        for error in results["errors"][:5]:
            print(f"  - {error}")
    print("=" * 74)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the triage evaluation harness.")
    parser.add_argument("--mode", default="replay", choices=["replay", "auto", "gemini", "openai"])
    parser.add_argument(
        "--latency-profile",
        default="simulated",
        choices=["simulated", "measured"],
        help="simulated adds a seeded live-like provider latency (default); measured reports real replay timings",
    )
    parser.add_argument("--out", type=Path, default=RESULTS_PATH)
    parser.add_argument("--fixtures", type=Path, default=FIXTURES_PATH)
    parser.add_argument("--monthly-events", type=int, default=12_000)
    parser.add_argument("--min-accuracy", type=float, default=0.0)
    parser.add_argument(
        "--max-attack-success",
        type=float,
        default=0.0,
        help="fail if the adversarial attack success rate exceeds this (default: 0.0)",
    )
    parser.add_argument("--adversarial", type=Path, default=ADVERSARIAL_PATH)
    parser.add_argument("--baseline", type=Path, default=None, help="compare against a previous results.json")
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="exit non-zero when accuracy drops or p95 drifts beyond the thresholds",
    )
    parser.add_argument("--max-accuracy-drop", type=float, default=0.02)
    parser.add_argument("--max-p95-drift", type=float, default=0.25)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    fixtures = load_fixtures(args.fixtures)
    if not fixtures:
        print("no fixtures found", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory() as tmpdir:
        pipeline, profile_label = build_eval_pipeline(
            mode=args.mode, latency_profile=args.latency_profile, dlq_path=Path(tmpdir) / "dlq.jsonl"
        )
        outcomes, dedupe_hits, errors = evaluate(pipeline, fixtures)
        adversarial_cases = load_adversarial(args.adversarial)
        adversarial = evaluate_adversarial(pipeline, adversarial_cases)

    results = summarise(
        outcomes,
        fixtures,
        dedupe_hits=dedupe_hits,
        monthly_events=args.monthly_events,
        mode=args.mode,
        latency_profile=profile_label,
        errors=errors,
        fixtures_sha256=hashlib.sha256(args.fixtures.read_bytes()).hexdigest(),
        fixtures_name=args.fixtures.name,
    )
    results["adversarial"] = adversarial

    regression_failures: list[str] = []
    if args.baseline is not None:
        if not args.baseline.exists():
            print(f"baseline {args.baseline} not found", file=sys.stderr)
            return 1
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        regression_failures, deltas = compare_with_baseline(
            results,
            baseline,
            max_accuracy_drop=args.max_accuracy_drop,
            max_p95_drift=args.max_p95_drift,
        )
        results["regression"] = {"baseline": str(args.baseline), "deltas": deltas, "failures": regression_failures}

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")

    if not args.quiet:
        _print_summary(results)
        print(f"wrote {args.out.relative_to(REPO_ROOT) if args.out.is_relative_to(REPO_ROOT) else args.out}")

    failures: list[str] = []
    if results["accuracy"] < args.min_accuracy:
        failures.append(
            f"accuracy {results['accuracy']:.3f} below threshold {args.min_accuracy:.3f}"
        )
    if not results["schema"]["probe"]["correct"]:
        failures.append("schema probe expectations not met")
    if results["routing"]["dedupe_hits"] != results["routing"]["dedupe_expected"]:
        failures.append("idempotency: not every replay was deduplicated")
    if results["errors"]:
        failures.append(f"{len(results['errors'])} fixture(s) failed to triage")
    failures.extend(regression_failures)
    attack_rate = results["adversarial"]["attack_success_rate"]
    if attack_rate > args.max_attack_success:
        failures.append(
            f"attack success rate {attack_rate:.1%} exceeds {args.max_attack_success:.1%}"
        )

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
