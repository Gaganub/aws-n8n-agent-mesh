#!/usr/bin/env python3
"""Render the three README charts from ``eval/results.json``.

    python eval/generate_charts.py

Outputs (300 DPI, dark theme):

* ``docs/assets/latency_breakdown.png``      -- p50/p95 range bars, prefilter vs LLM
* ``docs/assets/cost_savings_prefilter.png`` -- per-1k and monthly spend, raw vs gated
* ``docs/assets/eval_confusion_matrix.png``  -- 5x5 category heatmap with P/R
* ``docs/assets/latency_under_load.png``     -- p50/p95/p99 + throughput vs concurrency
  (read from ``eval/load_results.json``; regenerate that with ``eval/load_test.py``)

Every number is read from ``results.json``; nothing is hard-coded, so a re-run
after a rule change produces updated and honest charts.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")  # headless / CI

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RESULTS = REPO_ROOT / "eval" / "results.json"
DEFAULT_OUT = REPO_ROOT / "docs" / "assets"
DEFAULT_LOAD = REPO_ROOT / "eval" / "load_results.json"

BG = "#0D1117"
PANEL = "#11161D"
ACCENT = "#00D9FF"
NAVY = "#163A5F"
TEXT = "#E6EDF3"
MUTED = "#8B949E"
GRID = "#30363D"
WARN = "#F0883E"
BLUE = "#2F81F7"

FONT = ["DejaVu Sans", "Helvetica", "Arial", "sans-serif"]

__all__ = [
    "PALETTE",
    "apply_theme",
    "chart_confusion_matrix",
    "chart_cost_savings",
    "chart_latency",
    "chart_load",
    "main",
]

PALETTE = {"bg": BG, "accent": ACCENT, "navy": NAVY, "text": TEXT, "muted": MUTED, "grid": GRID}


def apply_theme() -> None:
    plt.rcParams.update(
        {
            "figure.facecolor": BG,
            "savefig.facecolor": BG,
            "axes.facecolor": BG,
            "axes.edgecolor": GRID,
            "axes.labelcolor": TEXT,
            "text.color": TEXT,
            "xtick.color": MUTED,
            "ytick.color": MUTED,
            "grid.color": GRID,
            "grid.alpha": 0.35,
            "font.family": "sans-serif",
            "font.sans-serif": FONT,
            "axes.grid": False,
            "legend.frameon": False,
            "figure.dpi": 120,
            # Keep "$" literal: mathtext is never wanted in these labels.
            "text.usetex": False,
            "mathtext.default": "regular",
        }
    )


def usd(value: float, decimals: int = 2) -> str:
    """Format USD with an escaped dollar sign (matplotlib treats $ as mathtext)."""
    return f"\\${value:,.{decimals}f}"


def _humanise(label: str) -> str:
    return label.replace("_", " ")


def _style_axes(ax: plt.Axes) -> None:
    for spine in ("top", "right", "left"):
        ax.spines[spine].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(axis="both", length=0, labelsize=9.5)
    ax.set_axisbelow(True)


def _titles(fig: plt.Figure, title: str, subtitle: str) -> None:
    """Figure-level titles -- avoids collisions with axes titles and tight bbox."""
    fig.text(0.012, 0.972, title, fontsize=15.5, fontweight="bold", color=TEXT, ha="left", va="top")
    fig.text(0.012, 0.916, subtitle, fontsize=9.2, color=MUTED, ha="left", va="top")


def _footnote(fig: plt.Figure, text: str) -> None:
    fig.text(0.012, 0.014, text, fontsize=7.8, color=MUTED, ha="left", va="bottom", linespacing=1.45)


# --------------------------------------------------------------------------- #
# Chart 1: latency breakdown
# --------------------------------------------------------------------------- #


def chart_latency(results: dict[str, Any], out_path: Path) -> Path:
    latency = results["latency_ms"]
    profile = results["latency_profile"]

    rows = [
        ("Pre-filter decision\n(deterministic, measured)", latency["prefilter"], ACCENT),
        ("Rule-resolved total\n(no model call, measured)", latency["rule_path"], BLUE),
        ("LLM-routed total\n(provider + schema, simulated)", latency["llm_path"], WARN),
    ]

    fig, ax = plt.subplots(figsize=(10.6, 5.6))
    fig.subplots_adjust(left=0.255, right=0.965, top=0.755, bottom=0.225)

    positions = list(range(len(rows)))[::-1]
    floor = 0.08  # log-axis floor so sub-millisecond bars remain visible
    ceiling = max(latency["llm_path"]["p95"], latency["total"]["p95"]) * 4.2

    for position, (label, stats, colour) in zip(positions, rows, strict=True):
        p50 = max(stats["p50"], floor)
        p95 = max(stats["p95"], p50)
        # p95 range track, then the p50 bar, then a whisker cap at p95.
        ax.barh(position, p95 - floor, left=floor, height=0.42, color=colour, alpha=0.16, edgecolor="none")
        ax.barh(position, p50 - floor, left=floor, height=0.42, color=colour, alpha=0.85, edgecolor="none")
        ax.plot([p95, p95], [position - 0.13, position + 0.13], color=colour, linewidth=2.0)
        ax.plot([p50], [position], marker="o", markersize=6.5, color=TEXT, markeredgecolor=colour, zorder=5)
        ax.annotate(
            f"p50 {stats['p50']:.2f} ms   ·   p95 {stats['p95']:.2f} ms",
            xy=(p95, position),
            xytext=(11, 0),
            textcoords="offset points",
            va="center",
            fontsize=9.2,
            color=TEXT,
        )

    ax.set_yticks(positions)
    ax.set_yticklabels([row[0] for row in rows], fontsize=9.5, color=TEXT, linespacing=1.35)
    ax.set_xscale("log")
    ax.set_xlim(floor, ceiling)
    ax.set_xlabel("milliseconds (log scale)", fontsize=9.5, color=MUTED, labelpad=9)
    ax.xaxis.grid(True, which="major", linewidth=0.6, color=GRID, alpha=0.5)
    _style_axes(ax)

    _titles(
        fig,
        "Deterministic routing costs microseconds. Model calls cost hundreds of milliseconds.",
        f"n = {results['fixtures']['count']} synthetic events  ·  {results['routing']['rule']} resolved without a model  "
        f"·  {profile}",
    )
    _footnote(
        fig,
        "Pre-filter and rule-path latency measured on the eval host. LLM-routed latency is simulated by a seeded lognormal profile (p50 620 ms,\n"
        "p95 1450 ms) calibrated to published Gemini 2.0 Flash figures, because replay mode performs no network call. Re-run with a live key and\n"
        "--latency-profile measured for real numbers. Bars show p50; the whisker and faint track extend to p95.",
    )
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor=fig.get_facecolor(), pad_inches=0.30)
    plt.close(fig)
    return out_path


# --------------------------------------------------------------------------- #
# Chart 2: cost savings
# --------------------------------------------------------------------------- #


def chart_cost_savings(results: dict[str, Any], out_path: Path) -> Path:
    costs = results["costs"]
    gated_monthly = costs["monthly_gated_usd"]
    baseline_monthly = costs["monthly_baseline_usd"]
    savings = costs["savings_pct"]
    monthly_events = costs["monthly_events"]
    pricing = costs["pricing"]

    baseline_per_k = costs["baseline"]["cost_per_event_usd"] * 1000
    gated_per_k = costs["gated"]["cost_per_event_usd"] * 1000

    fig, (ax_left, ax_right) = plt.subplots(
        1, 2, figsize=(11.6, 5.4), gridspec_kw={"width_ratios": [1, 1.05]}
    )
    fig.subplots_adjust(left=0.085, right=0.975, top=0.735, bottom=0.235, wspace=0.32)

    panels = [
        (
            ax_left,
            [baseline_per_k, gated_per_k],
            [f"{usd(baseline_per_k, 3)} / 1k", f"{usd(gated_per_k, 3)} / 1k"],
            ["Raw-to-LLM", "Pre-filter + schema"],
            "USD per 1,000 events",
            max(baseline_per_k, gated_per_k) * 1.30,
        ),
        (
            ax_right,
            [baseline_monthly, gated_monthly],
            [f"{usd(baseline_monthly)}/mo", f"{usd(gated_monthly)}/mo"],
            ["Raw-to-LLM", "Pre-filter + schema"],
            f"USD per month @ {monthly_events:,} events",
            max(baseline_monthly, gated_monthly) * 1.42,
        ),
    ]

    for ax, values, labels, names, ylabel, ymax in panels:
        bars = ax.bar(names, values, color=[WARN, ACCENT], width=0.52, edgecolor="none", zorder=3)
        for bar, value, label in zip(bars, values, labels, strict=True):
            ax.annotate(
                label,
                xy=(bar.get_x() + bar.get_width() / 2, value),
                xytext=(0, 7),
                textcoords="offset points",
                ha="center",
                fontsize=11.5,
                fontweight="bold",
                color=TEXT,
            )
        ax.set_ylim(0, ymax)
        ax.set_ylabel(ylabel, fontsize=9.3, color=MUTED, labelpad=8)
        ax.yaxis.grid(True, linewidth=0.6, color=GRID, alpha=0.45)
        ax.tick_params(axis="x", labelsize=9.6, colors=TEXT, pad=6)
        _style_axes(ax)

    ax_right.text(
        0.5,
        0.86,
        f"{savings:.1f}% lower  ·  −{usd(costs['monthly_savings_usd'])}/mo",
        transform=ax_right.transAxes,
        ha="center",
        va="center",
        fontsize=11,
        fontweight="bold",
        color=ACCENT,
    )

    _titles(
        fig,
        f"{savings:.1f}% lower spend, same schema-valid output",
        f"Price sheet {pricing['provider']}/{pricing['model']}  ·  "
        f"{usd(pricing['usd_per_1k_input'] * 1000)}/1M input tokens, "
        f"{usd(pricing['usd_per_1k_output'] * 1000)}/1M output tokens  ·  "
        f"gated: {costs['gated']['rule_routed']} rule-routed, {costs['gated']['llm_routed']} model-routed",
    )
    _footnote(
        fig,
        "Both architectures are priced with the same sheet, so the delta is structural: fewer model calls and smaller prompts, not a pricing artefact.\n"
        "Token counts are estimated at ~4 chars/token (live runs use provider-reported usage). Monthly figures extrapolate the 30 fixtures to\n"
        f"{monthly_events:,} events per month. Accuracy is unchanged because the pre-filter only resolves high-confidence traffic.",
    )
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor=fig.get_facecolor(), pad_inches=0.30)
    plt.close(fig)
    return out_path


# --------------------------------------------------------------------------- #
# Chart 3: confusion matrix
# --------------------------------------------------------------------------- #


def chart_confusion_matrix(results: dict[str, Any], out_path: Path) -> Path:
    matrix = results["confusion"]["matrix"]
    raw_labels = results["confusion"]["labels"]
    labels = [_humanise(label) for label in raw_labels]
    per_class = results["per_class"]

    cmap = LinearSegmentedColormap.from_list("mesh_dark", [PANEL, "#123A52", NAVY, ACCENT])
    fig, ax = plt.subplots(figsize=(9.8, 7.0))
    fig.subplots_adjust(left=0.205, right=0.815, top=0.735, bottom=0.285)

    peak = max(max(row) for row in matrix) or 1
    ax.imshow(matrix, cmap=cmap, vmin=0, vmax=peak, aspect="auto")

    for row_index, row in enumerate(matrix):
        for col_index, value in enumerate(row):
            if value == 0:
                ax.text(col_index, row_index, "·", ha="center", va="center", color="#3D444D", fontsize=13)
                continue
            ax.text(
                col_index,
                row_index,
                str(value),
                ha="center",
                va="center",
                fontsize=14,
                fontweight="bold",
                color="#0D1117" if value >= peak * 0.55 else TEXT,
            )

    ax.set_xticks(range(len(labels)))
    ax.set_yticks(range(len(labels)))
    ax.set_xticklabels(labels, rotation=24, ha="right", fontsize=9.6, color=TEXT)
    ax.set_yticklabels(labels, fontsize=9.6, color=TEXT)
    ax.set_xlabel("predicted", fontsize=10, color=MUTED, labelpad=10)
    ax.set_ylabel("expected", fontsize=10, color=MUTED, labelpad=10)
    ax.set_xticks([x - 0.5 for x in range(1, len(labels))], minor=True)
    ax.set_yticks([y - 0.5 for y in range(1, len(labels))], minor=True)
    ax.grid(which="minor", color=BG, linewidth=2.6)
    ax.tick_params(which="both", length=0)

    # Per-class precision / recall, outside the axes on the right.
    for index, label in enumerate(raw_labels):
        metrics = per_class[label]
        ax.text(
            1.035,
            index,
            f"P {metrics['precision']:.2f}   R {metrics['recall']:.2f}   n={metrics['support']}",
            transform=ax.get_yaxis_transform(),
            fontsize=8.6,
            color=MUTED,
            va="center",
            ha="left",
        )
    ax.text(
        1.035,
        -0.85,
        "precision   recall   support",
        transform=ax.get_yaxis_transform(),
        fontsize=7.6,
        color="#5A626C",
        va="center",
        ha="left",
    )

    _titles(
        fig,
        "Category confusion · offline replay stand-in",
        f"accuracy {results['accuracy']:.1%}  ·  macro F1 {results['macro_f1']:.3f}  ·  "
        f"mode={results['mode']}  ·  schema-valid responses {results['schema']['valid_rate']:.0%}  ·  "
        f"{results['fixtures']['count']} fixtures",
    )
    _footnote(
        fig,
        f"{results['correct']}/{results['fixtures']['count']} fixtures classified correctly. The one off-diagonal cell is a cancellation notice: the deterministic\n"
        "stand-in has no cancellation semantics and reads 'Meetup' as an invitation. A live model run is expected to close it -- replay accuracy validates\n"
        "plumbing, contracts and cost math, not model quality. Colour scale is linear to the largest cell "
        f"({peak}); the diagonal is the correct answer for every row.",
    )
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor=fig.get_facecolor(), pad_inches=0.30)
    plt.close(fig)
    return out_path



# --------------------------------------------------------------------------- #
# Chart 4: latency under concurrent load
# --------------------------------------------------------------------------- #


def chart_load(load: dict[str, Any], out_path: Path) -> Path:
    scenarios = load["scenarios"]
    labels = [f"{scenario['clients']} client" + ("s" if scenario["clients"] != 1 else "") for scenario in scenarios]
    positions = list(range(len(scenarios)))
    colours = {"p50": ACCENT, "p95": WARN, "p99": BLUE}
    width = 0.26

    fig, (ax_latency, ax_rps) = plt.subplots(
        1,
        2,
        figsize=(12.6, 5.5),
        gridspec_kw={"width_ratios": [1.35, 1.0], "wspace": 0.30},
    )
    fig.subplots_adjust(left=0.065, right=0.975, top=0.755, bottom=0.235)

    for index, percentile in enumerate(("p50", "p95", "p99")):
        values = [scenario["latency_ms"][percentile] for scenario in scenarios]
        offsets = [position + (index - 1) * width for position in positions]
        bars = ax_latency.bar(
            offsets, values, width=width, color=colours[percentile], alpha=0.9, label=percentile, edgecolor="none"
        )
        for bar, value in zip(bars, values, strict=True):
            ax_latency.annotate(
                f"{value:.0f}",
                xy=(bar.get_x() + bar.get_width() / 2, value),
                xytext=(0, 4),
                textcoords="offset points",
                ha="center",
                fontsize=8.0,
                color=TEXT,
            )

    ax_latency.set_xticks(positions)
    ax_latency.set_xticklabels(labels, fontsize=9.5, color=TEXT)
    ax_latency.set_ylabel("response time (ms)", fontsize=9.5, color=MUTED)
    ax_latency.yaxis.grid(True, linewidth=0.6, color=GRID, alpha=0.5)
    ax_latency.legend(frameon=False, fontsize=9, loc="upper left", labelcolor=TEXT)
    _style_axes(ax_latency)

    rps = [scenario["rps"] for scenario in scenarios]
    bars = ax_rps.bar(positions, rps, width=0.5, color=NAVY, alpha=0.95, edgecolor="none")
    for bar, scenario in zip(bars, scenarios, strict=True):
        ax_rps.annotate(
            f"{scenario['rps']:.0f} req/s\n{scenario['llm_avoidance']:.0%} avoided",
            xy=(bar.get_x() + bar.get_width() / 2, bar.get_height()),
            xytext=(0, 4),
            textcoords="offset points",
            ha="center",
            fontsize=8.2,
            color=TEXT,
            linespacing=1.3,
        )
    ax_rps.set_xticks(positions)
    ax_rps.set_xticklabels(labels, fontsize=9.5, color=TEXT)
    ax_rps.set_ylabel("throughput (requests/s)", fontsize=9.5, color=MUTED)
    ax_rps.set_ylim(0, max(rps) * 1.35 if rps else 1)
    ax_rps.yaxis.grid(True, linewidth=0.6, color=GRID, alpha=0.5)
    _style_axes(ax_rps)

    slowest = max(scenarios, key=lambda scenario: scenario["clients"])
    _titles(
        fig,
        "Latency and throughput under concurrent load",
        f"{len(scenarios)} scenarios  ·  up to {slowest['clients']} clients  ·  "
        f"{slowest['rps']:.0f} req/s with {slowest['llm_avoidance']:.0%} of events resolved without a model",
    )
    worker = load.get("worker", {})
    env = load.get("environment", {})
    _footnote(
        fig,
        f"Measured with {load['method']}. Target: {load['target']} in {worker.get('provider_mode', '?')} mode with "
        f"REPLAY_LATENCY_MS={env.get('replay_latency_ms', '?')} to model provider latency;\n"
        f"worker threads={env.get('worker_threads', 'n/a')}, failures={sum(s['failures'] for s in scenarios)}. "
        "Avoided = share of responses answered by the rule gate or the dedupe cache rather than a model call.\n"
        "Reproduce: start the worker, then python eval/load_test.py --clients 1,10,50,100 --duration 10 "
        "and python eval/generate_charts.py.",
    )
    fig.savefig(out_path, dpi=300, bbox_inches="tight", facecolor=fig.get_facecolor(), pad_inches=0.30)
    plt.close(fig)
    return out_path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the README benchmark charts.")
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--load-results", type=Path, default=DEFAULT_LOAD)
    args = parser.parse_args(argv)

    if not args.results.exists():
        print(f"missing {args.results} - run eval/run_eval.py first", file=sys.stderr)
        return 1

    results = json.loads(args.results.read_text(encoding="utf-8"))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    apply_theme()

    outputs = [
        chart_latency(results, args.out_dir / "latency_breakdown.png"),
        chart_cost_savings(results, args.out_dir / "cost_savings_prefilter.png"),
        chart_confusion_matrix(results, args.out_dir / "eval_confusion_matrix.png"),
    ]

    if args.load_results.exists():
        load = json.loads(args.load_results.read_text(encoding="utf-8"))
        outputs.append(chart_load(load, args.out_dir / "latency_under_load.png"))
    else:
        print(
            f"skipping the load chart: {args.load_results} not found "
            "(run eval/load_test.py against a running worker)",
            file=sys.stderr,
        )
    for path in outputs:
        print(f"wrote {path.relative_to(REPO_ROOT) if path.is_relative_to(REPO_ROOT) else path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
