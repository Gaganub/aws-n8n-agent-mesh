"""The eval harness is itself tested: corpus shape, bootstrap, regression gate.

If these break, a README number is no longer reproducible.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from eval.build_fixtures import CATEGORIES, SOURCES, build
from eval.build_fixtures import main as build_main
from eval.parity import build_report
from eval.run_eval import FixtureOutcome, bootstrap_confidence, compare_with_baseline

ROOT = Path(__file__).resolve().parent.parent
RESULTS = json.loads((ROOT / "eval" / "results.json").read_text(encoding="utf-8"))
FIXTURES = [
    json.loads(line)
    for line in (ROOT / "eval" / "fixtures.jsonl").read_text(encoding="utf-8").splitlines()
    if line.strip()
]

DOC_IPS = ("192.0.2.", "198.51.100.", "203.0.113.")


def test_committed_corpus_matches_the_generator() -> None:
    assert build_main(["--check"]) == 0


def test_corpus_is_large_and_stratified() -> None:
    assert len(FIXTURES) >= 150
    by_source = Counter(fixture["event"]["source"] for fixture in FIXTURES)
    by_category = Counter(fixture["expected_category"] for fixture in FIXTURES)
    assert set(by_source) == set(SOURCES)
    assert set(by_category) == set(CATEGORIES)
    assert min(by_source.values()) >= 25
    assert min(by_category.values()) >= 25


def test_corpus_contains_hard_cases() -> None:
    difficulties = Counter(fixture["difficulty"] for fixture in FIXTURES)
    assert difficulties["near-duplicate"] >= 8
    assert difficulties["multilingual"] >= 10
    assert difficulties["boundary"] >= 10
    event_ids = Counter(fixture["event"]["event_id"] for fixture in FIXTURES)
    assert any(count > 1 for count in event_ids.values()), "near-duplicates must share an event id"


def test_corpus_is_synthetic() -> None:
    for fixture in FIXTURES:
        sender = fixture["event"]["sender"]
        assert sender.endswith(("example.com", "example.org", "example.net")), sender
        body = fixture["event"]["body"]
        for token in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", body):
            assert token.startswith(DOC_IPS), f"non-documentation IP {token} in {fixture['id']}"
        assert "AKIA" not in body


def test_build_is_deterministic() -> None:
    first = [fixture["id"] for fixture in build()]
    second = [fixture["id"] for fixture in build()]
    assert first == second


def _outcomes(correct: int, total: int = 100) -> list[FixtureOutcome]:
    outcomes: list[FixtureOutcome] = []
    for index in range(total):
        expected = "digest" if index % 2 == 0 else "repo_alert"
        predicted = expected if index < correct else ("ignore" if expected == "digest" else "digest")
        outcomes.append(
            FixtureOutcome(
                fixture_id=f"f-{index}",
                source="zoho",
                expected=expected,
                predicted=predicted,
                confidence=0.8,
                route="llm",
                provider="replay",
                prefilter_ms=0.2,
                router_ms=1.0,
                total_ms=1.2,
                input_tokens=100,
                output_tokens=20,
                repaired=False,
                priority="low",
                expected_priority="low",
                body_chars=50,
            )
        )
    return outcomes


def test_bootstrap_is_seeded_and_brackets_the_estimate() -> None:
    outcomes = _outcomes(correct=90)
    first = bootstrap_confidence(outcomes, resamples=200, seed=7)
    second = bootstrap_confidence(outcomes, resamples=200, seed=7)
    assert first == second
    low, high = first["accuracy_95"]
    assert 0.0 <= low <= 0.9 <= high <= 1.0
    assert first["resamples"] == 200


def _results(**overrides: object) -> dict:
    results = {
        "accuracy": 0.95,
        "macro_f1": 0.95,
        "latency_ms": {
            "prefilter": {"p95": 1.0},
            "llm": {"p95": 1000.0},
            "total": {"p95": 1000.0},
        },
    }
    results.update(overrides)
    return results


def test_regression_gate_passes_on_identical_results() -> None:
    failures, deltas = compare_with_baseline(_results(), _results(), max_accuracy_drop=0.02, max_p95_drift=0.25)
    assert failures == []
    assert deltas["accuracy"]["delta"] == 0.0


def test_regression_gate_fails_on_accuracy_drop() -> None:
    failures, _ = compare_with_baseline(
        _results(accuracy=0.90), _results(accuracy=0.95), max_accuracy_drop=0.02, max_p95_drift=0.25
    )
    assert any("accuracy regressed" in failure for failure in failures)


def test_regression_gate_fails_on_p95_drift() -> None:
    slow = _results()
    slow["latency_ms"]["llm"]["p95"] = 1500.0
    failures, deltas = compare_with_baseline(slow, _results(), max_accuracy_drop=0.02, max_p95_drift=0.25)
    assert any("p95 drifted" in failure for failure in failures)
    assert deltas["p95_llm_ms"]["drift_pct"] == pytest.approx(50.0)


def test_committed_results_declare_provenance_and_ci() -> None:
    assert RESULTS["provenance"]["seed"] == 20261228
    assert RESULTS["provenance"]["pricing_as_of"]
    assert RESULTS["confidence_intervals"]["method"].startswith("percentile bootstrap")
    assert RESULTS["adversarial"]["attack_success_rate"] == 0.0
    assert RESULTS["fixtures"]["count"] >= 150
    for category in CATEGORIES:
        metrics = RESULTS["per_class"][category]
        assert {"precision", "recall", "f1", "support"} <= set(metrics)


def test_parity_report_has_a_verdict_per_metric() -> None:
    live = json.loads(json.dumps(RESULTS))
    live["mode"] = "auto"
    live["latency_profile"] = "measured"
    live["latency_ms"]["total"]["p95"] = RESULTS["latency_ms"]["total"]["p95"] * 1.5
    report = build_report(RESULTS, live)
    assert "| Metric | Replay | Live | Verdict |" in report
    assert report.count("|") > 20
    assert "Attack success rate" in report
