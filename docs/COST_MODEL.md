# Cost model

Every cost number in this repository comes from `eval/results.json`, which
`eval/run_eval.py` regenerates. This page explains the arithmetic, records the
price sheet **with a date**, and states where the estimates are soft.

## Price sheet (as of 2026-12-28)

| Provider | Model | Input (USD / 1k tokens) | Output (USD / 1k tokens) | Where it lives |
|---|---|---|---|---|
| gemini | `gemini-2.0-flash` | $0.00010 | $0.00040 | `src/router.py::DEFAULT_COSTS` |
| openai | `gpt-4o-mini` | $0.00015 | $0.00060 | `src/router.py::DEFAULT_COSTS` |
| replay | `deterministic-replay` | $0.00 | $0.00 | deterministic stand-in, always free |

These are the public list prices recorded when the table was last reviewed
(2026-12-28). They are **not** scraped at runtime and they exclude batch, cache
and committed-use discounts. Before quoting a monthly figure to a finance
reader, re-check the provider's price page and update `DEFAULT_COSTS` and this
table together — the diff is the audit trail.

## Token accounting

- Replay mode has no provider usage to report, so tokens are estimated as
  `ceil(characters / 4)`. Live providers report exact usage in their response
  and the router prefers those numbers (`Completion.input_tokens`).
- `eval/results.json → tokens` totals the observed input/output tokens for the
  whole corpus; `costs.per_event` breaks it down per fixture.
- Expected error on the estimate is roughly ±10 %, which does not change the
  architectural conclusion (the prefilter decides whether a model is called at
  all, and that decision is worth far more than a token estimate).

## The two architectures being compared

Both columns process the same 187-event corpus on the same price sheet:

1. **Baseline (raw):** every event is sent to the model with the full prompt.
2. **Gated (this repo):** the deterministic prefilter resolves the event when it
   is confident; only the remainder reaches the model.

```
baseline_cost  = (Σ prompt_tokens_all_events × p_in)  + (mean_output × N × p_out)
gated_cost     = (Σ prompt_tokens_llm_events × p_in)  + (Σ output_tokens_llm × p_out)
savings_pct    = (baseline_cost − gated_cost) / baseline_cost
monthly_cost   = cost_per_event × MONTHLY_EVENTS
```

`mean_output` is the mean completion length observed on the gated LLM path,
applied to every event in the baseline so the comparison is like-for-like
rather than assuming the model would answer more cheaply when called blindly.

## Current numbers (replay, 2026-12-28, cost from `eval/results.json`)

| Metric | Gated | Raw baseline |
|---|---|---|
| Events | 187 | 187 |
| Rule-routed events | 99 (52.9 %) | 0 |
| LLM-routed events | 83 (44.4 %) | 187 |
| Input tokens | 46,554 | 102,476 |
| Output tokens | 6,686 | 15,147 |
| Cost per 1k events | **$0.0392** | $0.0872 |
| Monthly (12,000 events) | **$0.47** | $1.05 |

Savings: **55.0 %**. Cached duplicates are additional: the eval replays every
event twice and the second delivery costs zero tokens (187/187 dedupe hits).

These are *replay-mode* figures: the routing decision is real, the token counts
are estimated, and the model is a deterministic stand-in. `docs/LIVE_PARITY.md`
explains how to produce the live column.

## What would change the conclusion

- **Rule share collapse.** If live traffic is ambiguous enough that the
  prefilter abstains on most events, the gated cost converges to the baseline.
  `routing.rule_share` in `results.json` is the metric to watch.
- **Longer completions.** Output tokens dominate at 4× the input price; a model
  that writes 600-token rationales instead of 81 raises the gated cost roughly
  4×.
- **Duplicate rate.** Dedupe is free money only when events repeat; the 7-day
  result TTL bounds that benefit.
