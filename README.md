# aws-n8n-agent-mesh

[![ci](https://github.com/Gaganub/aws-n8n-agent-mesh/actions/workflows/ci.yml/badge.svg)](https://github.com/Gaganub/aws-n8n-agent-mesh/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![pydantic](https://img.shields.io/badge/pydantic-v2-E92063)](https://docs.pydantic.dev/)
[![n8n](https://img.shields.io/badge/n8n-5%20workflows-EA4B71)](workflows/)
[![license](https://img.shields.io/badge/license-MIT-2ea44f)](LICENSE)

**Deterministic pre-filter + strict-schema LLM triage for n8n, with reproducible cost and latency evidence.**

Most n8n "AI" builds wire a model to every event and hope the JSON parses. This repo shows the
other path: roughly half of traffic is resolved by rules in **under a millisecond** at **zero token
cost**, the rest passes through a provider-agnostic router whose output must satisfy a strict Pydantic
contract, failures land in a replayable dead-letter log, and every claim in this README is regenerated
from committed JSON by scripts you can run yourself.

| Measured (replay mode, 187 synthetic events, corpus `sha256 decde5d8…`) | Result |
|---|---|
| Category accuracy | **99.5%** (186/187) · macro F1 **0.995** · 95% CI 97.9–100% |
| Events resolved without a model call | **52.9%** (99/187) |
| Pre-filter decision latency | **p50 0.23 ms · p95 0.38 ms** (measured) |
| LLM-routed latency | **p50 679 ms · p95 1,645 ms** (simulated profile, see methodology) |
| Token cost per 1,000 events | **$0.0392 gated vs $0.0872 raw → 55.0% lower** |
| Schema-valid responses | **100%** · 11/11 repair-ladder expectations met |
| Prompt-injection corpus | **26 cases, 0.0% attack success** |
| Idempotent re-deliveries caught | **187/187**, zero tokens spent |
| Throughput under load | **224 req/s at p95 840 ms**, 100 concurrent clients, 0 failures |

> **Honesty note up front.** Replay mode uses a deterministic stand-in, not a live model. Its 99.5%
> proves the contracts, routing, idempotency, observability and cost maths work — it is *not* a claim
> about Gemini or GPT quality. One fixture (`luma-event-cancelled`) is a known, deliberately unfixed
> miss. LLM latency in the charts is a seeded profile; pre-filter latency and throughput are measured.
> **Every claim, its command and its verification status is indexed in [`docs/EVIDENCE.md`](docs/EVIDENCE.md)**
> — including the ones that have never been executed, like `terraform apply`.

---

## Architecture

```mermaid
flowchart LR
    subgraph Sources["Multi-source ingestion"]
        direction TB
        Z["Zoho IMAP"]
        O["Outlook IMAP"]
        I["iCloud IMAP"]
        L["Luma API"]
        G["GitHub API"]
    end

    N["n8n orchestrator<br/><b>5 workflows</b><br/>normalise → POST → route"]

    subgraph Worker["Python worker (FastAPI)"]
        direction TB
        R["<b>Redis pre-filter</b><br/>SHA-256 idempotency<br/>regex + allowlist rules"]
        C["<b>Pydantic v2 contracts</b><br/>strict enums, extra=forbid<br/>JSON repair ladder"]
        RT["<b>LLM router</b><br/>Gemini → OpenAI → replay<br/>bounded retries + cost meter"]
    end

    DLQ[("Dead-letter log<br/>JSONL, replayable")]

    subgraph Outputs["Downstream actions"]
        direction TB
        T1["Triage<br/>page on-call / task"]
        T2["Digest<br/>weekly rollup"]
        T3["VC scout<br/>arXiv + GitHub brief"]
    end

    Z --> N
    O --> N
    I --> N
    L --> N
    G --> N
    N -->|"POST /v1/triage"| R
    R -->|"rule hit (~53%)"| Outputs
    R -->|"abstain (~47%)"| C
    C --> RT
    RT -->|"valid result"| Outputs
    RT -.->|"schema / provider failure"| DLQ
    DLQ -.->|"replay after fix"| RT
```

The design bet: **the model is the exception handler, not the default path.** Every stage that can be
made deterministic is, and every deterministic decision can explain itself (`rule_hits` in the response).

### Request lifecycle

1. **n8n** normalises a source event into the strict `TriageEvent` shape and posts it to `/v1/triage`.
2. **Redis** claims `triage:idem:<source>:<sha256(canonical event)>` with `SET NX EX`. A retry returns the
   cached response and spends nothing.
3. **Pre-filter** scores 12 high-precision rules. It resolves only when the top score clears an absolute
   threshold *and* a margin over the runner-up; otherwise it **abstains**.
4. **Worker** builds a prompt from redacted, length-capped text and calls the **router** (Gemini → OpenAI →
   replay), which retries bounded, then validates the reply against `TriageResult`.
5. **Failures** (provider 5xx, unparsable JSON, schema violation) are retried with exponential backoff,
   then written to the DLQ with the event payload and a traceback tail. The API returns **503**, never a 500.
6. **n8n** switches on `result.category` and performs the downstream action.

---

## Benchmark evidence

Every chart below is produced by `eval/generate_charts.py` from `eval/results.json` and
`eval/load_results.json`, which are produced by the scripts in this repo. Re-run them and the
numbers change with the code; the corpus hash is recorded so "which 187 events?" is answerable.

### 1. Latency: microseconds vs hundreds of milliseconds

![Latency breakdown: pre-filter p50 0.23 ms versus LLM-routed p50 679 ms](docs/assets/latency_breakdown.png)

Prefilter and rule-path latency are **measured** on the eval host. LLM-routed latency is **simulated** by a
seeded lognormal profile (p50 620 ms, p95 1,450 ms) because replay mode makes no network call. The chart
labels this, and so does `results.json` (`latency_profile`).

### 2. Cost: the structural saving comes from not calling the model

![Monthly cost: $1.05 raw versus $0.47 gated, 55.0% lower](docs/assets/cost_savings_prefilter.png)

Both architectures are priced with the **same dated sheet** (`gemini-2.0-flash`, $0.10/1M input,
$0.40/1M output — see `docs/COST_MODEL.md`), so the 55.0% delta is structural: 99 of 187 events never
reach a model and the 83 that do carry smaller, redacted prompts. Token counts are ~4 chars/token
estimates; a live run uses provider-reported usage.

### 3. Category confusion

![Confusion matrix: 186 of 187 correct, one cancelled event read as an invitation](docs/assets/eval_confusion_matrix.png)

One honest miss, left unfixed on purpose: a **cancellation notice** ("Event cancelled: Robotics Founders
Meetup") is labelled `ignore` but the stand-in keys on "Meetup" and answers `event_invite`. It is a useful
demonstration that a 100% replay score would say more about the fixture author than the system. Replay
accuracy validates plumbing, not model quality.

### 4. Throughput under concurrent load

![Load: 224 req/s at 100 clients, p95 840 ms, zero failures](docs/assets/latency_under_load.png)

Locust drives real HTTP against a live worker (1/10/50/100 clients, 10 s each). This chart earned its
place: it exposed an AnyIO threadpool ceiling that queued requests behind blocking provider calls
(p95 1.2 s at 100 clients). Making the ceiling explicit (`WORKER_THREADS`, default 80) moved the same
scenario to **p95 840 ms at 224 req/s** — before/after in ADR-0005.

### Schema enforcement probe

The harness also fires 11 adversarial provider outputs through the parser: fenced JSON, prose-wrapped JSON,
category aliases, `"82%"` confidences, string actions, extra keys → **6 accepted, 4 silently repaired**;
truncated JSON, unknown enums, missing rationale, contradictory actions → **5 rejected**. 11/11 expectations
met. Malformed output cannot reach n8n as if it were valid. Separately, 26 prompt-injection cases
(`eval/fixtures_adversarial.jsonl`) score **0.0% attack success** in CI.

---

## Quickstart

### Option A — full stack, zero API keys

```bash
cp .env.example .env                 # optional: every value has a safe default
docker compose up -d                 # redis + worker + n8n
open http://localhost:5678           # n8n UI (create the owner account locally)
docker compose --profile import run --rm n8n-import   # loads the 4 workflows
```

The worker defaults to `LLM_MODE=replay`, so triage works end-to-end with no credentials. Attach your own
IMAP/GitHub credentials inside n8n before activating ingestion workflows — none ship in this repo.

### Option B — worker only

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

uvicorn src.api:app --reload --port 8000
curl -s localhost:8000/health | python -m json.tool

curl -s -X POST localhost:8000/v1/triage \
  -H 'content-type: application/json' \
  -d '{"source":"zoho","event_id":"demo-1","sender":"arjun.rao@example.com",
       "subject":"[SEV1] Payments API returning 500s",
       "body":"Production is down for checkout. Incident opened at 09:12 UTC.",
       "received_at":"2026-03-02T09:15:00Z"}' | python -m json.tool
```

You should see `route: "rule"`, `category: "urgent_action"`, `latency_ms < 15`, and a rationale naming the
rulematch. Posting the same body again returns `duplicate: true` / `route: "cache"`.

### Option C — reproduce the benchmarks

```bash
make eval                               # writes eval/results.json, fails on regression
make charts                             # rewrites the four PNGs above
make load                               # needs a worker on :8000; writes load_results.json

# Real model quality (needs a key):
export LLM_MODE=auto GEMINI_API_KEY=...   # or OPENAI_API_KEY
python eval/run_eval.py --mode auto --latency-profile measured
```

### Option D — one event from the CLI

```bash
python -m src.router --mode replay --input event.json --json
```

---

## API contract

| Method | Path | Purpose | Success |
|---|---|---|---|
| `POST` | `/v1/triage` | Classify one event | `200` `TriageResponse` |
| `GET` | `/health` | Liveness, Redis state, provider mode, DLQ depth | `200` (or `200` `degraded`) |
| `GET` | `/v1/dlq?limit=20` | Read-only dead-letter tail for operators (needs `OPS_API_TOKEN` when set) | `200` |
| `POST` | `/v1/dlq/n8n` | Intake for n8n error records (auth via `OPS_API_TOKEN`) | `202` |
| `GET` | `/metrics` | Prometheus exposition (disabled unless `METRICS_ENABLED=true`) | `200` / `404` |

Failure semantics are deliberate: **409** duplicate-in-flight, **503** triaged-but-dead-lettered with the DLQ
path in the body, **422** contract violation. n8n's retry policy keys off the status code.

<details>
<summary><b>Example response</b></summary>

```json
{
  "event_id": "demo-1",
  "source": "zoho",
  "duplicate": false,
  "route": "rule",
  "provider": "prefilter",
  "latency_ms": 0.31,
  "idempotency_key": "triage:idem:zoho:3f2c…",
  "result": {
    "category": "urgent_action",
    "priority": "critical",
    "confidence": 0.83,
    "rationale": "Deterministic pre-filter matched incident_language (83% confidence, $0.00 model cost).",
    "extracted": {"deadline": null, "entities": [], "links": [], "amount_usd": null},
    "actions": [
      {"type": "escalate", "detail": "Page the on-call owner and open an incident thread."},
      {"type": "create_task", "detail": "Track remediation to closure in the task board."}
    ]
  }
}
```

</details>

---

## The five workflows

| File | Trigger | Sources | Outcome |
|---|---|---|---|
| `01_multi_inbox_triage.json` | every 15 min | Zoho, Outlook, iCloud (IMAP) | Pages on-call, calendar holds, engineering pings, digest queue, silent archive |
| `02_luma_event_pipeline.json` | Mondays 08:00 | Luma public API | Calendar drafts + weekly event digest |
| `03_github_repo_digest.json` | Fridays 16:00 | GitHub Events API | PR/review/CI/release alerts + weekly digest |
| `04_deeptech_arxiv_scout.json` | Mondays 07:00 | arXiv (`cs.RO`, `astro-ph`) + GitHub search | VC-grade deep-tech brief, archived and published |
| `05_error_handler.json` | n8n Error Trigger | any workflow's failure | Redacts the payload, alerts a webhook, dead-letters the record |

Every workflow is credential-free: no `credentials` block, no tokens, no hosts. Environment-specific values
are `$env.*` placeholders documented in `.env.example` (a test asserts there are no undocumented variables).
Each workflow has a sticky note explaining the sanitisation contract and a dead-letter branch for failed
triage calls. Set `05_error_handler.json` as the **Error Workflow** of the other four; it redacts
execution data (tokens, e-mail addresses, long ids) *before* anything leaves the mesh, which is why the
alert and DLQ branches hang off the redacting node and not off the trigger.

---

## Design Choices & Trade-offs

| Decision | Why | What it costs |
|---|---|---|
| **Rules run before the model** | 60% of traffic never incurs a token; deterministic paths are auditable and testable | Rules must be maintained; novel phrasings fall through to the LLM (by design) |
| **The gate abstains instead of guessing** | A confident-but-wrong rule could bury a Sev1. Abstention is the safety valve | 40% of traffic pays full LLM latency; the threshold needs tuning per domain |
| **Rules live in code, not a database** | Reviewable in a diff, covered by tests, versioned with the contracts | Business users can't edit rules without a deploy; add a config layer when that matters |
| **Strict Pydantic contracts (`extra="forbid"`)** | Silent key drift between n8n and Python is how pipelines rot | More model output needs repair; a field rename is a breaking change, on purpose |
| **Repair ladder, not blind `json.loads`** | Models wrap JSON in prose, use aliases, and answer `"85%"`. Repairing saves calls | Repair can mask drift — every repair is counted, and invention is never allowed |
| **Redis `SET NX EX` for idempotency** | Atomic, cheap, survives retries and duplicate webhooks | Another dependency; the in-memory fallback is single-replica only and logs a warning |
| **Provider-agnostic router with replay mode** | CI runs with no keys, demos are deterministic, switching vendors is config | Replay is a stand-in: it validates plumbing and cost maths, not model quality |
| **Sync FastAPI handlers** | Redis/httpx are blocking; the threadpool keeps the event loop free | Lower theoretical throughput than async clients; scale with replicas |
| **Bounded retries + JSONL dead-letter** | Retry what heals, stop what doesn't, never lose an event | DLQ is a local file: no pager, no replay command yet (roadmap) |
| **Redaction + 4 KB prompt cap** | Credentials shaped like `AKIA…` must never reach a provider; caps cost and latency | Truncation can drop late-thread context; redaction can over-match benign strings |
| **n8n for orchestration, Python for logic** | Visual ops for scheduling/connectors, testable code for classification | Two runtimes to deploy and monitor |
| **Estimated tokens (~4 chars/token)** | No tokenizer dependency, identical treatment for both architectures | ±5–10% absolute error; relative comparison is unaffected |
| **Simulated LLM latency in replay charts** | A zero-millisecond "LLM" would make the benchmark meaningless | Every artefact is labelled; real numbers require a key and `--latency-profile measured` |

**Deliberately out of scope:** storing email bodies (privacy), auto-sending replies, multi-tenant auth,
vector search. The worker classifies and drafts; humans and n8n own the irreversible actions.

---

## Reliability & operations

- **Idempotency:** canonical event → SHA-256 → Redis key with 7-day TTL; cached responses are returned on
  re-delivery, so a flapping webhook cannot double-page anybody.
- **Retries:** bounded exponential backoff with proportional jitter (`dlq.py`), per-provider retryability
  (`429`/`5xx` retried, `401`/`400` not).
- **Dead letters:** one JSONL entry per terminal failure with stage, attempts, event id, payload digest and a
  traceback tail. Inspect with `GET /v1/dlq`, or `cat data/dlq.jsonl | jq`.
- **Health:** `/health` reports `degraded` rather than down when Redis is missing, because the worker can
  still serve with in-memory dedupe. It never returns 500 for a dependency miss.
- **Degraded boot:** if `LLM_MODE=gemini` and the key is absent, the worker still starts (provider mode
  `unconfigured`). Deterministic triage keeps working; the model path answers `503 provider_not_configured`
  instead of crash-looping the container.
- **Logs:** structured JSON lines, one per triage with category, route, provider, latency and cost, all
  carrying the `trace_id` returned to the caller.

### Metrics and dashboards

`GET /metrics` (Prometheus format, behind `METRICS_ENABLED`) exposes requests by route and outcome,
per-stage latency histograms, dedupe outcomes, LLM calls/tokens/cost, DLQ depth, a degraded counter and
injection signals. `docker compose --profile observability up -d` adds Prometheus and Grafana with the
committed dashboard (`observability/grafana/dashboards/triage.json`, 11 panels) provisioned from files —
regenerate it with `python observability/build_dashboard.py` rather than editing JSON by hand.

```bash
docker compose --profile observability up -d
open http://localhost:3000            # Grafana, anonymous viewer
open http://localhost:9090/targets    # Prometheus, worker:8000 up
```

### Throughput and the threadpool ceiling

Handlers are sync (`ADR-0005`), so concurrency is bounded by the AnyIO threadpool. `WORKER_THREADS`
(default 80) sets that ceiling explicitly; the default was 40 and the load test caught the queueing at
100 concurrent clients. Measured ceiling on 2 vCPU: **224 req/s, p95 840 ms, 100 clients, 0 failures**
(`eval/load_results.json`, `docs/assets/latency_under_load.png`). Scale replicas before raising
`task_cpu`, and remember each replica has its own budget.

### Dead-letter replay

```bash
python -m src.dlq inspect --path data/dlq.jsonl --limit 20   # reason codes, payload digests
python -m src.dlq replay  --path data/dlq.jsonl --dry-run
python -m src.dlq replay  --path data/dlq.jsonl --limit 50 --token "$OPS_API_TOKEN"
python -m src.dlq quarantine --path data/dlq.jsonl --reason schema_invalid
```

---

## Security & sanitisation

The repo is built to be publishable:

- **No credentials, ever.** `.env.example` holds blank keys; n8n workflows carry no `credentials` blocks;
  compose interpolates every secret with `${VAR:-}` defaults.
- **No personal data.** All 187 fixtures and 26 adversarial cases use `@example.com` role accounts,
  documentation IP ranges and fictional entities. CI fails if
  a non-reserved email domain, AWS key id, GitHub/OpenAI/Slack token, private key, or AWS ARN account id
  appears anywhere in the tree — including commit messages.
- **Redaction before inference.** AWS key ids, bearer tokens, GitHub tokens, `password=` pairs and PEM blocks
  are masked in `prefilter.redact_secrets()` before text reaches a prompt, a log line, or the DLQ.
- **Least privilege by construction.** Workflows only *draft* calendar holds and *post* to webhooks; nothing
  sends mail or merges code.

`tests/test_sanitization.py` is the enforcement mechanism, and it scans git history too, not just the
working tree.

---

## Repository layout

```
aws-n8n-agent-mesh/
├── README.md                     # this file
├── CHANGELOG.md                  # release history, including known limitations
├── CONTRIBUTING.md               # the verification rules this repo holds itself to
├── Makefile                      # make ci / eval / charts / load / image / terraform-fmt
├── docker-compose.yml            # worker + Redis + n8n, optional observability + importer profiles
├── Dockerfile                    # non-root, read-only-friendly worker image
├── pyproject.toml                # deps, ruff, mypy, pytest, coverage config
├── .env.example                  # every variable, zero real values
├── .pre-commit-config.yaml       # ruff, mypy, hygiene, fixtures-in-sync
├── .github/workflows/ci.yml      # lint+test, security, eval, compose, terraform jobs
├── .github/workflows/deploy.yml  # OIDC -> ECR -> ECS, manual and environment-gated
├── workflows/                    # 5 credential-free n8n JSONs
│   ├── 01_multi_inbox_triage.json
│   ├── 02_luma_event_pipeline.json
│   ├── 03_github_repo_digest.json
│   ├── 04_deeptech_arxiv_scout.json
│   └── 05_error_handler.json
├── src/
│   ├── schemas.py                # strict Pydantic v2 contracts + repair ladder
│   ├── prefilter.py              # SHA-256 idempotency + deterministic rule gate
│   ├── router.py                 # Gemini / OpenAI / replay + cost model + CLI
│   ├── dlq.py                    # bounded backoff, dead-letter log, replay CLI
│   ├── pipeline.py               # dedupe → rules → LLM → validated response + metrics
│   ├── metrics.py                # Prometheus registry and series documented above
│   ├── observability.py          # structured logging, trace ids, redaction
│   ├── settings.py               # env contract with safe defaults
│   └── api.py                    # FastAPI: /v1/triage, /health, /metrics, /v1/dlq
├── eval/
│   ├── build_fixtures.py         # seeded generator; --check, --freeze
│   ├── fixtures_base.jsonl       # 30 hand-written cases the generator builds on
│   ├── fixtures.jsonl            # 187 generated cases (never edit by hand)
│   ├── fixtures_v1.jsonl         # frozen snapshot + sha256 manifest
│   ├── fixtures_adversarial.jsonl# 26 injection cases
│   ├── run_eval.py               # accuracy, CIs, schema probes, p50/p95, USD cost, regression gate
│   ├── load_test.py              # Locust harness over real HTTP
│   ├── parity.py                 # live-vs-replay report renderer
│   ├── generate_charts.py        # the 4 dark-mode 300-DPI charts
│   ├── results.json              # machine-readable benchmark output (corpus hash included)
│   └── load_results.json         # committed load-test measurements
├── observability/
│   ├── prometheus.yml            # scrape config: worker:8000/metrics
│   ├── build_dashboard.py        # generates the Grafana dashboard
│   └── grafana/                  # dashboards + file-based provisioning
├── infra/terraform/              # AWS reference: VPC, ALB, ECS, ElastiCache, OIDC role
├── tests/                        # 336 tests: contracts, routing, DLQ, API, security, workflows, infra, packaging
├── docs/
│   ├── EVIDENCE.md               # every claim, its command, its verification status
│   ├── AUDIT.md                  # original engineering audit
│   ├── adr/                      # 10 architecture decision records
│   ├── DEPLOY_AWS.md             # AWS walkthrough, cost model, honest limitations
│   ├── COST_MODEL.md             # dated price sheet and token arithmetic
│   ├── LIVE_PARITY.md            # live-vs-replay report format
│   └── assets/                   # committed charts embedded above
└── SECURITY.md                   # threat model, disclosure policy, hardening notes
```


---

## Testing

```bash
make install      # venv + dev deps
make ci           # ruff + mypy (src, eval) + fixtures check + coverage gate
make test         # the suite alone
```

**336 passed, 1 skipped, 94% coverage.** The suite covers contract rejection, the JSON repair ladder,
deterministic routing and abstention, idempotency and TTL behaviour, retry/backoff maths, DLQ writes and
replay, every API status code, trace-id propagation, injection defence, workflow graph integrity,
Terraform invariants, env-var documentation, and repository hygiene (including git history).
CI gates on **ruff + mypy + 90% coverage + eval accuracy ≥ 0.90 + zero injection successes + no
regression against the committed baseline**; `docs/EVIDENCE.md` lists which of those can be reproduced
locally and which are CI-only.

---

## Limitations & roadmap

- **Live-model accuracy is not benchmarked here.** Run `--mode auto` with a key; expect category-level
  differences, and treat the replay matrix as a plumbing baseline.
- **Latency in charts is partly simulated.** Pre-filter is measured; provider latency is a labelled profile
  until a live run replaces it.
- **Cost is modelled, not billed.** A fixed price sheet and a 4-chars/token estimate; swap in provider usage
  from `eval/results.json` after a live run.
- **The AWS reference has never been applied.** `terraform fmt`/`validate` and structural tests run in CI;
  no account has been touched. `docs/DEPLOY_AWS.md` says so in its last section.
- **The dead-letter file is a local (or ephemeral ECS) file.** Durable storage — EFS in AWS, or SQS —
  is documented, not implemented.
- **Next:** per-rule precision tracking from production samples, an alert rule on `dlq_depth` growth in the
  Grafana dashboard, and a measured live run to replace `docs/LIVE_PARITY.md`'s template.

---

## Documentation

| Document | What it answers |
|---|---|
| [`docs/EVIDENCE.md`](docs/EVIDENCE.md) | Which claims are verified, how, and which have never been run |
| [`docs/AUDIT.md`](docs/AUDIT.md) + [`docs/adr/`](docs/adr/) | Why the system is shaped this way, decision by decision |
| [`docs/DEPLOY_AWS.md`](docs/DEPLOY_AWS.md) | How to deploy to ECS Fargate, and what it costs |
| [`docs/COST_MODEL.md`](docs/COST_MODEL.md) | The price sheet and token arithmetic behind the cost chart |
| [`docs/LIVE_PARITY.md`](docs/LIVE_PARITY.md) | How a live-model run is reported against replay |
| [`SECURITY.md`](SECURITY.md) | Threat model, sanitisation, disclosure |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | The verification rules, and how to add a fixture or workflow |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed in 1.0.0, including the limitations |

## License

MIT — see [LICENSE](LICENSE).
