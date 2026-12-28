"""Eval harness and chart generation contracts."""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from src.schemas import CATEGORY_ORDER, Category, Source, TriageEvent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from eval import generate_charts, run_eval  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


def test_corpus_is_at_least_150_cases(fixtures_payload: list[dict[str, Any]]) -> None:
    # 30 hand-written cases plus the generated stratification; see
    # eval/build_fixtures.py for provenance and `--check` in CI for drift.
    assert len(fixtures_payload) >= 150


def test_fixtures_cover_every_source(fixtures_payload: list[dict[str, Any]]) -> None:
    counts = Counter(fixture["event"]["source"] for fixture in fixtures_payload)
    assert set(counts) == {source.value for source in Source}
    assert min(counts.values()) >= 25, counts


def test_fixtures_cover_every_category(fixtures_payload: list[dict[str, Any]]) -> None:
    labels = {fixture["expected_category"] for fixture in fixtures_payload}
    assert labels == {category.value for category in Category}


def test_fixture_ids_are_unique(fixtures_payload: list[dict[str, Any]]) -> None:
    ids = [fixture["id"] for fixture in fixtures_payload]
    assert len(ids) == len(set(ids))


def test_fixture_events_validate(fixtures_payload: list[dict[str, Any]]) -> None:
    for fixture in fixtures_payload:
        event = TriageEvent.model_validate(fixture["event"])
        assert event.event_id
        assert fixture["expected_category"] in {c.value for c in Category}


def test_fixtures_are_pii_free(fixtures_payload: list[dict[str, Any]]) -> None:
    raw = (REPO_ROOT / "eval" / "fixtures.jsonl").read_text()
    assert "@example.com" in raw
    assert "gmail.com" not in raw and "outlook.com" not in raw and "icloud.com" not in raw


# --------------------------------------------------------------------------- #
# Schema probes
# --------------------------------------------------------------------------- #


def test_schema_probes_behave_as_documented() -> None:
    probe = run_eval.run_schema_probes()
    assert probe["correct"] is True
    assert probe["accepted"] == probe["expected_accept"]
    assert probe["repaired"] >= 3
    assert probe["rejected"] >= 3


# --------------------------------------------------------------------------- #
# Evaluation run (measured latency, no simulation)
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def eval_run(tmp_path_factory: pytest.TempPathFactory):
    fixtures = run_eval.load_fixtures()[:10]
    pipeline, profile = run_eval.build_eval_pipeline(
        mode="replay",
        latency_profile="measured",
        dlq_path=tmp_path_factory.mktemp("dlq") / "dlq.jsonl",
    )
    outcomes, dedupe_hits, errors = run_eval.evaluate(pipeline, fixtures)
    results = run_eval.summarise(
        outcomes,
        fixtures,
        dedupe_hits=dedupe_hits,
        monthly_events=12_000,
        mode="replay",
        latency_profile=profile,
        errors=errors,
    )
    return results


def test_eval_classifies_every_fixture(eval_run: dict[str, Any]) -> None:
    assert eval_run["errors"] == []
    assert eval_run["accuracy"] >= 0.8


def test_eval_deduplicates_every_replay(eval_run: dict[str, Any]) -> None:
    assert eval_run["routing"]["dedupe_hits"] == eval_run["routing"]["dedupe_expected"]


def test_confusion_matrix_is_square_and_complete(eval_run: dict[str, Any]) -> None:
    matrix = eval_run["confusion"]["matrix"]
    labels = eval_run["confusion"]["labels"]
    assert labels == [category.value for category in CATEGORY_ORDER]
    assert len(matrix) == len(labels)
    assert all(len(row) == len(labels) for row in matrix)
    assert sum(sum(row) for row in matrix) == eval_run["fixtures"]["count"]


def test_per_class_metrics_are_bounded(eval_run: dict[str, Any]) -> None:
    for metrics in eval_run["per_class"].values():
        for key in ("precision", "recall", "f1"):
            assert 0.0 <= metrics[key] <= 1.0


def test_latency_percentiles_are_ordered(eval_run: dict[str, Any]) -> None:
    prefilter = eval_run["latency_ms"]["prefilter"]
    assert 0.0 <= prefilter["p50"] <= prefilter["p95"] <= prefilter["max"]
    assert eval_run["latency_ms"]["llm"]["n"] >= 0


def test_cost_block_is_internally_consistent(eval_run: dict[str, Any]) -> None:
    costs = eval_run["costs"]
    assert costs["monthly_gated_usd"] <= costs["monthly_baseline_usd"]
    assert 0 <= costs["savings_pct"] <= 100
    assert costs["gated"]["rule_routed"] + costs["gated"]["llm_routed"] == eval_run["fixtures"]["count"]
    assert costs["pricing"]["token_estimate"]


def test_eval_cli_writes_results(tmp_path: Path) -> None:
    out = tmp_path / "results.json"
    code = run_eval.main(
        ["--mode", "replay", "--latency-profile", "measured", "--out", str(out), "--quiet"]
    )
    assert code == 0
    payload = json.loads(out.read_text())
    assert payload["fixtures"]["count"] == len(run_eval.load_fixtures())
    assert payload["schema"]["probe"]["correct"] is True


# --------------------------------------------------------------------------- #
# Charts
# --------------------------------------------------------------------------- #


def test_palette_matches_documented_theme() -> None:
    assert generate_charts.PALETTE["bg"] == "#0D1117"
    assert generate_charts.PALETTE["accent"] == "#00D9FF"
    assert generate_charts.PALETTE["text"] == "#E6EDF3"


def test_committed_charts_exist(repo_root: Path) -> None:
    for name in ("latency_breakdown", "cost_savings_prefilter", "eval_confusion_matrix"):
        path = repo_root / "docs" / "assets" / f"{name}.png"
        assert path.exists(), f"missing README chart {path.name}"
        assert path.stat().st_size > 20_000


@pytest.mark.slow
def test_charts_render_from_results(eval_run: dict[str, Any], tmp_path: Path) -> None:
    from PIL import Image

    generate_charts.apply_theme()
    full_results = json.loads((REPO_ROOT / "eval" / "results.json").read_text())
    outputs = [
        generate_charts.chart_latency(full_results, tmp_path / "latency.png"),
        generate_charts.chart_cost_savings(full_results, tmp_path / "cost.png"),
        generate_charts.chart_confusion_matrix(full_results, tmp_path / "matrix.png"),
    ]
    for output in outputs:
        image = Image.open(output)
        assert image.size[0] >= 1200 and image.size[1] >= 800
        dpi = image.info.get("dpi", (0, 0))
        assert round(dpi[0]) == 300
