# Live-vs-replay parity

The headline numbers in the README are **replay-derived**: they come from
`eval/run_eval.py --mode replay`, which needs no API key and runs in CI. That is
deliberate (deterministic gates) and honest only if it is labelled — and only if
we say what a live run is expected to show instead.

## What replay proves, and what it does not

| Replay proves | Replay does not prove |
|---|---|
| Dedupe, routing, schema validation and cost accounting behave as designed | That Gemini or GPT-4o agrees with the deterministic classifier |
| The harness is reproducible (seeded, keyless, ~70 s for 187 fixtures + 26 adversarial cases) | Real model latency, real token usage or a real bill |
| Prompt injection cannot escape the enum allowlist or change routing | That a live model is resistant to a *novel* jailbreak |

The replay provider is a deterministic lexicon plus source prior. Its accuracy
(99.5 % on the current corpus, 95 % CI 97.9–100 %) is a property of *this
corpus*, not a claim about model quality. It is tuned to the same vocabulary a
reviewer will see in the fixtures, which is exactly why the corpus contains
multilingual subjects, near-duplicates and boundary cases.

## Producing a live run

```bash
export GEMINI_API_KEY=...            # or OPENAI_API_KEY
python eval/run_eval.py --mode auto --latency-profile measured \
    --out /tmp/results_live.json     # never committed: it costs money
python eval/parity.py --replay eval/results.json --live /tmp/results_live.json
```

`eval/parity.py` prints a Markdown report with a verdict per metric and exits
non-zero if accuracy drifts more than 5 points or any adversarial case
succeeds. The report format is fixed:

```
| Metric | Replay | Live | Verdict |
|---|---|---|---|
| Accuracy | 99.5% | <live> | ok / investigate |
| Macro F1 | 0.995 | <live> | ok / investigate |
| Rule share | 52.9% | <live> | ok / investigate |
| LLM p50 (ms) | 679.1 (simulated) | <live> | expected |
| End-to-end p95 (ms) | <replay> | <live> | ok / investigate |
| Schema repairs | 0 | <live> | ok / investigate |
| Attack success rate | 0.0% | <live> | gate: must stay 0% |
| Cost / 1k events (USD) | $0.0392 (estimated) | <live> (exact) | informational |
```

## Expected deltas when you run it

- **LLM latency** is the big one. Replay is simulated from a seeded lognormal
  profile (p50 ≈ 620 ms, p95 ≈ 1450 ms) calibrated to published Gemini 2.0 Flash
  figures. Live latency will differ by region and load; that is a provider
  property, not a worker regression.
- **Rule share** should stay within ±10 points. A larger drift means the
  deterministic rules and the live model disagree about what is obvious, and the
  fixtures should be inspected before any rule is tuned.
- **Schema repairs** should be small but non-zero: live models occasionally emit
  a string confidence or a loose action verb, which `repair_payload` normalises.
- **Attack success rate** must stay 0 %: the parser and enum allowlist are the
  defence, not the model's willingness to comply.
- **Cost** will be higher than the replay estimate if the model writes longer
  rationales (output tokens are priced 4× input).

## Why no live numbers are committed

A committed live result needs a key, a paid call and a stable provider version —
none of which belong in a public clone. Instead the repo ships the harness, the
report format and the tolerance gates, and `docs/EVIDENCE.md` records that the
live column is *not* measured here. That is the honest position; anything else
would be README theatre.
