# aws-n8n-agent-mesh

[![ci](https://github.com/Gaganub/aws-n8n-agent-mesh/actions/workflows/ci.yml/badge.svg)](https://github.com/Gaganub/aws-n8n-agent-mesh/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![pydantic](https://img.shields.io/badge/pydantic-v2-E92063)](https://docs.pydantic.dev/)
[![n8n](https://img.shields.io/badge/n8n-4%20workflows-EA4B71)](workflows/)
[![license](https://img.shields.io/badge/license-MIT-2ea44f)](LICENSE)

**Deterministic pre-filter + strict-schema LLM triage for n8n, with reproducible cost and latency evidence.**

Most n8n "AI" builds wire a model to every event and hope the JSON parses. This repo shows the
other path: 60% of traffic is resolved by rules in **under a millisecond** at **zero token cost**, the
rest passes through a provider-agnostic router whose output must satisfy a strict Pydantic contract,
failures land in a replayable dead-letter log, and every claim in this README is regenerated from
`eval/results.json` by two scripts you can run yourself.

| Measured (replay mode, 30 synthetic events) | Result |
|---|---|
| Category accuracy | **96.7%** (29/30) · macro F1 **0.969** |
| Events resolved without a model call | **60%** (18/30) |
| Pre-filter decision latency | **p50 ~0.2 ms · p95 ~1.2 ms** (measured) |
| End-to-end LLM-routed latency | **p50 813 ms · p95 1,367 ms** (simulated profile, see methodology) |
| Token cost per 1,000 events | **$0.032 gated vs $0.081 raw → 60.3% lower** |
| Schema-valid responses | **100%** · 5/5 hostile payloads rejected |
| Idempotent re-deliveries caught | **30/30**, zero tokens spent |

> **Honesty note up front.** Replay mode uses a deterministic stand-in, not a live model. Its 96.7%
> proves the contracts, routing, idempotency and cost maths work — it is *not* a claim about Gemini or
> GPT quality. Set a provider key and re-run for real accuracy. LLM latency in the charts is a seeded
> profile calibrated to published Gemini 2.0 Flash figures; the pre-filter numbers are measured.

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

    N["n8n orchestrator<br/><b>4 scheduled workflows</b><br/>normalise → POST → route"]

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
    R -->|"rule hit (60%)"| Outputs
    R -->|"abstain (40%)"| C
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

All three charts are produced by `eval/generate_charts.py` from `eval/results.json`, which is produced by
`eval/run_eval.py`. Re-run both and the numbers below change with the code.

### 1. Latency: microseconds vs hundreds of milliseconds

![Latency breakdown: pre-filter p50 ~0.2 ms versus LLM-routed p50 ~813 ms](docs/assets/latency_breakdown.png)

Prefilter and rule-path latency are **measured** on the eval host. LLM-routed latency is **simulated** by a
seeded lognormal profile (p50 620 ms, p95 1,450 ms) because replay mode makes no network call. The chart
labels this, and so does `results.json` (`latency_profile`).

### 2. Cost: the structural saving comes from not calling the model

![Monthly cost: $0.97 raw versus $0.39 gated, 60.3% lower](docs/assets/cost_savings_prefilter.png)

Both architectures are priced with the **same sheet** (`gemini-2.0-flash`, $0.10/1M input, $0.40/1M output),
so the 60.3% delta is structural: 18 events never reach a model and the 12 that do carry smaller prompts.
Token counts are ~4 chars/token estimates; live runs use provider-reported usage.

### 3. Category confusion

![Confusion matrix: 29 of 30 correct, one ignore misread as event_invite](docs/assets/eval_confusion_matrix.png)

One honest miss: a **cancellation notice** ("Event cancelled: Robotics Founders Meetup") is read as an
invitation, because the deterministic stand-in keys on "Meetup" and has no cancellation semantics. A live
model is expected to close it. Replay accuracy validates plumbing, not model quality.

### Schema enforcement probe

The harness also fires 11 adversarial provider outputs through the parser: fenced JSON, prose-wrapped JSON,
category aliases, `"82%"` confidences, string actions, extra keys → **6 accepted, 4 silently repaired**;
truncated JSON, unknown enums, missing rationale, contradictory actions → **5 rejected**. 11/11 expectations
met. Malformed output cannot reach n8n as if it were valid.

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
python eval/run_eval.py                 # writes eval/results.json
python eval/generate_charts.py          # rewrites the three PNGs above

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
| `GET` | `/v1/dlq?limit=20` | Read-only dead-letter tail for operators | `200` |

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

## The four workflows

| File | Trigger | Sources | Outcome |
|---|---|---|---|
| `01_multi_inbox_triage.json` | every 15 min | Zoho, Outlook, iCloud (IMAP) | Pages on-call, calendar holds, engineering pings, digest queue, silent archive |
| `02_luma_event_pipeline.json` | Mondays 08:00 | Luma public API | Calendar drafts + weekly event digest |
| `03_github_repo_digest.json` | Fridays 16:00 | GitHub Events API | PR/review/CI/release alerts + weekly digest |
| `04_deeptech_arxiv_scout.json` | Mondays 07:00 | arXiv (`cs.RO`, `astro-ph`) + GitHub search | VC-grade deep-tech brief, archived and published |

Every workflow is credential-free: no `credentials` block, no tokens, no hosts. Environment-specific values
are `$env.*` placeholders documented in `.env.example` (a test asserts there are no undocumented variables).
Each workflow has a sticky note explaining the sanitisation contract and a dead-letter branch for failed
triage calls.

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
- **Logs:** structured JSON lines, one per triage with category, route, provider, latency and cost.

---

## Security & sanitisation

The repo is built to be publishable:

- **No credentials, ever.** `.env.example` holds blank keys; n8n workflows carry no `credentials` blocks;
  compose interpolates every secret with `${VAR:-}` defaults.
- **No personal data.** All 30 fixtures use `@example.com` role accounts and fictional entities. CI fails if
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
├── docker-compose.yml            # n8n + Redis + worker (+ optional workflow importer)
├── Dockerfile                    # non-root worker image with healthcheck
├── pyproject.toml                # deps, ruff, pytest, coverage config
├── .env.example                  # every variable, zero real values
├── .github/workflows/ci.yml      # ruff + pytest + eval + compose smoke test
├── workflows/                    # 4 credential-free n8n JSONs
│   ├── 01_multi_inbox_triage.json
│   ├── 02_luma_event_pipeline.json
│   ├── 03_github_repo_digest.json
│   └── 04_deeptech_arxiv_scout.json
├── src/
│   ├── schemas.py                # strict Pydantic v2 contracts + repair ladder
│   ├── prefilter.py              # SHA-256 idempotency + deterministic rule gate
│   ├── router.py                 # Gemini / OpenAI / replay + cost model + CLI
│   ├── dlq.py                    # bounded backoff + dead-letter log
│   ├── pipeline.py               # dedupe → rules → LLM → validated response
│   ├── settings.py               # env contract with safe defaults
│   └── api.py                    # FastAPI: /v1/triage, /health, /v1/dlq
├── eval/
│   ├── fixtures.jsonl            # 30 synthetic events, 5 sources, 5 categories
│   ├── run_eval.py               # accuracy, schema probes, p50/p95, USD cost
│   ├── generate_charts.py        # the 3 dark-mode 300-DPI charts
│   └── results.json              # machine-readable benchmark output
├── tests/                        # contracts, router, DLQ, API, workflows, hygiene
└── docs/assets/                  # committed charts embedded above
```

---

## Testing

```bash
pip install -r requirements-dev.txt
ruff check .
pytest --cov=src --cov-report=term-missing
```

The suite covers contract rejection, the JSON repair ladder, deterministic routing and abstention, idempotency
and TTL behaviour, retry/backoff maths, DLQ writes, every API status code, workflow graph integrity,
env-var documentation, and repository hygiene. CI gates on **ruff + 85% coverage + eval accuracy ≥ 0.90**.

---

## Limitations & roadmap

- **Live-model accuracy is not benchmarked here.** Run `--mode auto` with a key; expect category-level
  differences, and treat the replay matrix as a plumbing baseline.
- **Latency in charts is partly simulated.** Pre-filter is measured; provider latency is a labelled profile
  until a live run replaces it.
- **Cost is modelled, not billed.** A fixed price sheet and a 4-chars/token estimate; swap in provider usage
  from `eval/results.json` after a live run.
- **Next:** DLQ replay CLI, Prometheus metrics endpoint, per-rule precision tracking from production samples,
  and an n8n error workflow that pages when `dlq_depth` grows.

## License

MIT — see [LICENSE](LICENSE).
