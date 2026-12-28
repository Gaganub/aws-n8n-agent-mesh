# Contributing

This repository is a reference implementation, so the bar is less "ship the
feature" and more "leave the evidence intact". A change is done when a reviewer
can re-run the command that proves it.

## Set up

```bash
git clone https://github.com/<your-fork>/aws-n8n-agent-mesh.git
cd aws-n8n-agent-mesh
make install                 # venv + dev deps, or: python3 -m venv .venv && make install
make ci                      # ruff + mypy + fixtures + coverage gate (no docker needed)
pre-commit install           # optional: fast hooks on commit
```

Docker is only needed for the container targets (`make image`, `make up`) and
`terraform` only for `make terraform-fmt`. Everything else runs in the venv.

## The loop

| I changed… | Run |
|---|---|
| `src/**` | `make lint typecheck test`, then `make eval` if routing changed |
| `eval/build_fixtures.py` or a fixture | `make fixtures && make check-fixtures && make eval && make charts` |
| `src/metrics.py` or `src/pipeline.py` | `make test` (observability tests) and `make charts` if latency/cost moved |
| `observability/**` | `python observability/build_dashboard.py` — never hand-edit the dashboard JSON |
| `workflows/*.json` | `make test`; update `.env.example` for any new `$env.*` |
| `infra/terraform/**` | `make terraform-fmt` (if installed), otherwise lean on CI and `tests/test_infra.py` |
| anything user-visible | `README.md` **and** `docs/EVIDENCE.md` — a claim without a command does not merge |

## Rules that reviewers enforce

1. **No secrets, ever.** No credentials in workflows, no `.env`, no keys in
   fixtures, no account IDs or bucket names in Terraform. `gitleaks` runs over
   full history in CI; a leaked key is a rewrite, not a follow-up commit.
2. **Synthetic data only.** Fixtures use `example.com/org/net`, RFC 5737 IPs and
   fictional names. `tests/test_sanitization.py` enforces it.
3. **Every number is reproducible.** If you change accuracy, latency, cost or
   throughput, the artefact (`eval/results.json`, `eval/load_results.json`,
   `docs/assets/*.png`) must be regenerated in the same commit, and
   `docs/EVIDENCE.md` must keep telling the truth about how it was produced.
4. **The corpus is generated.** Never hand-edit `eval/fixtures.jsonl`; change
   `eval/build_fixtures.py` (or `eval/fixtures_base.jsonl` for hand-written
   cases) and regenerate. `fixtures_v1.jsonl` is frozen: to publish a new
   baseline, bump `FROZEN_VERSION` and add v2 — do not overwrite v1.
5. **Don't tune the router to the corpus.** `_REPLAY_SIGNALS` exists to make
   replay deterministic, not to chase 100 %. A fixture that the stand-in cannot
   classify is a documented limitation, sometimes the correct outcome.
6. **Decisions get an ADR.** Anything with a trade-off (a dependency, a
   threshold, a queue, an async rewrite) lands in `docs/adr/` as a short
   decision record: context, decision, consequences, alternatives.
7. **Failures are part of the design.** New API paths need status-code tests;
   new external calls need a timeout, a retry policy decision and a DLQ story.

## Adding a workflow

1. Copy an existing JSON; keep `"active": false`.
2. Use `$env.*` for every environment-specific value and add each one to
   `.env.example` (a test fails otherwise).
3. Include the sticky note ("no credentials…", `$env`), the single `/v1/triage`
   call with `onError: continueErrorOutput`, and the DLQ branch.
4. Point the production copy at `05_error_handler.json` as its error workflow.

## Adding a fixture

```bash
$EDITOR eval/build_fixtures.py     # or eval/fixtures_base.jsonl for hand-written cases
make fixtures check-fixtures eval charts
```

The generator is seeded and deterministic; `--check` proves the committed file
matches the code. Keep senders on reserved domains, keep category signals
neutral between categories, and add a comment when a case exists to pin a bug.

## Commits and pull requests

* Conventional-ish prefixes: `feat:`, `fix:`, `test:`, `docs:`, `chore:`,
  `perf:`, `security:`. Subject in the imperative, body says *why*.
* One logical change per commit; artefacts (results, charts) travel with the
  code that produced them.
* PRs need: what changed, how it was verified (the commands), and what is still
  unverified. `docs/EVIDENCE.md` is the model to follow — including saying
  "never run" when that is the truth.
* CI must be green: `lint-and-test`, `security`, `eval`, `compose`, `terraform`.

## Questions worth asking before a large change

* Does this make a claim that cannot be reproduced offline?
* Does it put user content, credentials or personal data anywhere new?
* Does it move a number in the README without moving the artefact behind it?
