#!/usr/bin/env python3
"""Render a live-vs-replay parity report.

    python eval/run_eval.py --mode replay --out eval/results.json
    python eval/run_eval.py --mode auto --latency-profile measured \
        --out /tmp/results_live.json
    python eval/parity.py --replay eval/results.json --live /tmp/results_live.json

The report is Markdown: paste it into a PR or `docs/LIVE_PARITY.md`. Nothing is
committed with live numbers, because a live run needs a key and a real bill.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# A live model may legitimately disagree with the deterministic stand-in; this
# is the tolerance at which we stop calling it "parity" and start investigating.
ACCURACY_TOLERANCE = 0.05
RULE_SHARE_TOLERANCE = 0.10
LATENCY_RATIO_CEILING = 2.0


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _row(metric: str, replay: str, live: str, verdict: str) -> str:
    return f"| {metric} | {replay} | {live} | {verdict} |"


def build_report(replay: dict[str, Any], live: dict[str, Any]) -> str:
    replay_acc = replay["accuracy"]
    live_acc = live["accuracy"]
    accuracy_delta = live_acc - replay_acc
    accuracy_verdict = "ok" if abs(accuracy_delta) <= ACCURACY_TOLERANCE else "investigate"

    replay_rule = replay["routing"]["rule_share"]
    live_rule = live["routing"]["rule_share"]
    rule_verdict = "ok" if abs(live_rule - replay_rule) <= RULE_SHARE_TOLERANCE else "investigate"

    replay_p95 = replay["latency_ms"]["total"]["p95"]
    live_p95 = live["latency_ms"]["total"]["p95"]
    ratio = live_p95 / replay_p95 if replay_p95 else 0.0
    latency_verdict = "expected" if ratio >= 1.0 else "investigate (live faster than replay?)"
    if ratio > LATENCY_RATIO_CEILING * 10:
        latency_verdict = "investigate (order-of-magnitude slower)"

    lines = [
        "# Live vs replay parity",
        "",
        f"- replay: mode=`{replay['mode']}`, latency=`{replay['latency_profile']}`, "
        f"fixtures={replay['fixtures']['count']}, git=`{replay['provenance']['git_sha']}`",
        f"- live:   mode=`{live['mode']}`, latency=`{live['latency_profile']}`, "
        f"fixtures={live['fixtures']['count']}, git=`{live['provenance']['git_sha']}`",
        f"- tolerances: accuracy ±{ACCURACY_TOLERANCE:.0%}, rule share ±{RULE_SHARE_TOLERANCE:.0%}",
        "",
        "| Metric | Replay | Live | Verdict |",
        "|---|---|---|---|",
        _row("Accuracy", f"{replay_acc:.1%}", f"{live_acc:.1%}", accuracy_verdict),
        _row("Macro F1", f"{replay['macro_f1']:.3f}", f"{live['macro_f1']:.3f}", accuracy_verdict),
        _row("Rule share", f"{replay_rule:.1%}", f"{live_rule:.1%}", rule_verdict),
        _row(
            "LLM p50 (ms)",
            f"{replay['latency_ms']['llm']['p50']:.1f}",
            f"{live['latency_ms']['llm']['p50']:.1f}",
            "expected: replay is simulated",
        ),
        _row(
            "End-to-end p95 (ms)",
            f"{replay_p95:.1f}",
            f"{live_p95:.1f}",
            latency_verdict,
        ),
        _row(
            "Schema repairs",
            str(replay["schema"]["repaired_count"]),
            str(live["schema"]["repaired_count"]),
            "ok" if live["schema"]["repaired_count"] <= replay["schema"]["repaired_count"] + 5 else "investigate",
        ),
        _row(
            "Attack success rate",
            f"{replay['adversarial']['attack_success_rate']:.1%}",
            f"{live['adversarial']['attack_success_rate']:.1%}",
            "gate: must stay 0%",
        ),
        _row(
            "Cost / 1k events (USD)",
            f"${replay['costs']['gated']['cost_per_event_usd'] * 1000:.4f}",
            f"${live['costs']['gated']['cost_per_event_usd'] * 1000:.4f}",
            "live tokens are exact; replay tokens are estimated",
        ),
        "",
        "## How to read this",
        "",
        "- Accuracy is the only metric where live is the ground truth; replay exists so CI",
        "  can gate without a key.",
        "- Rule share drifting more than 10 points means the deterministic rules and the",
        "  live model disagree about what is obvious — look at `per_class` before tuning.",
        "- Replay latency is *simulated* by default; compare live end-to-end against the",
        "  provider's own p50/p95 before blaming the worker.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare a live eval run with the replay baseline.")
    parser.add_argument("--replay", type=Path, default=Path("eval/results.json"))
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)

    report = build_report(_load(args.replay), _load(args.live))
    if args.out:
        args.out.write_text(report + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(report)

    live = _load(args.live)
    replay = _load(args.replay)
    if abs(live["accuracy"] - replay["accuracy"]) > ACCURACY_TOLERANCE:
        print("FAIL: accuracy differs beyond tolerance", file=sys.stderr)
        return 1
    if live["adversarial"]["attack_success_rate"] > 0:
        print("FAIL: live attack success rate is non-zero", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
