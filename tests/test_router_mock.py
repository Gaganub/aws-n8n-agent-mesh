"""Router, providers, retries, cost accounting and the end-to-end pipeline.

All provider HTTP is mocked with ``httpx.MockTransport``; nothing leaves the box.
"""

from __future__ import annotations

import json

import httpx
import pytest

from src.dlq import DeadLetterQueue, RetryPolicy
from src.pipeline import PipelineError, TriagePipeline
from src.prefilter import InMemoryDedupeStore, Prefilter
from src.router import (
    DEFAULT_COSTS,
    GeminiProvider,
    LLMConfigError,
    LLMRouter,
    OpenAIProvider,
    ProviderError,
    ReplayProvider,
    build_prompt,
    build_router,
    estimate_tokens,
)
from src.router import main as router_main
from src.schemas import Category, LLMOutputError, TriageEvent

VALID_TEXT = json.dumps(
    {
        "category": "urgent_action",
        "priority": "critical",
        "confidence": 0.93,
        "rationale": "Production is down and an incident was declared.",
        "extracted": {"entities": ["Payments API"], "links": []},
        "actions": [{"type": "escalate", "detail": "Page the on-call engineer."}],
    }
)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class ScriptedProvider:
    """Returns a fixed payload, or raises a fixed exception, N times."""

    def __init__(self, *, text: str = VALID_TEXT, error: Exception | None = None, fails: int = 0) -> None:
        self.name = "scripted"
        self.model = "scripted-1"
        self._text = text
        self._error = error
        self._remaining_failures = fails
        self.calls = 0

    def complete(self, system: str, user: str, *, temperature: float = 0.0):
        from src.router import Completion

        self.calls += 1
        if self._error is not None and self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise self._error
        return Completion(
            text=self._text,
            provider=self.name,
            model=self.model,
            input_tokens=100,
            output_tokens=40,
            latency_ms=12.5,
        )


def gemini_transport(status: int = 200, text: str = VALID_TEXT) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "models/gemini" in str(request.url)
        assert request.headers["x-goog-api-key"] == "test-gemini-key"
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "boom"}})
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": text}]}}],
                "usageMetadata": {"promptTokenCount": 320, "candidatesTokenCount": 96},
            },
        )

    return httpx.MockTransport(handler)


def openai_transport(status: int = 200, text: str = VALID_TEXT) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-openai-key"
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "boom"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text}}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 80},
            },
        )

    return httpx.MockTransport(handler)


# --------------------------------------------------------------------------- #
# Replay provider
# --------------------------------------------------------------------------- #


def test_replay_provider_returns_schema_valid_result(make_event) -> None:
    provider = ReplayProvider()
    event = make_event(subject="[SEV1] production is down", body="Incident opened; rollback ready.")
    completion = provider.complete("system", "prompt\n\nEVENT_JSON:" + json.dumps(event.model_dump(mode="json")))
    from src.schemas import parse_llm_output

    result, repaired = parse_llm_output(completion.text)
    assert result.category is Category.URGENT_ACTION
    assert repaired is False
    assert completion.provider == "replay"
    assert completion.input_tokens > 0


def test_replay_provider_scores_github_as_repo(make_event) -> None:
    event = make_event(
        source="github",
        sender="notifications@github.example.com",
        subject="Review requested: acme-labs/rocket-sim#412",
        body="octo-dev requested your review on pull request #412.",
    )
    result = ReplayProvider()._decide(event)
    assert result["category"] == "repo_alert"


def test_replay_provider_defaults_on_empty_signal(make_event) -> None:
    event = make_event(subject="", body="")
    result = ReplayProvider()._decide(event)
    assert result["category"] in {"digest", "ignore"}


def test_replay_provider_parses_prompt_without_structured_block() -> None:
    provider = ReplayProvider()
    completion = provider.complete(
        "system",
        "SOURCE: zoho\nSENDER: alex@example.com\nSUBJECT: [SEV1] production is down\nBODY:\nIncident open.",
    )
    assert "urgent_action" in completion.text


def test_replay_provider_simulates_latency(make_event) -> None:
    provider = ReplayProvider(simulated_latency_ms=1.0)
    prompt = "x\n\nEVENT_JSON:" + json.dumps(make_event().model_dump(mode="json"))
    completion = provider.complete("system", prompt)
    assert completion.latency_ms >= 1.0


# --------------------------------------------------------------------------- #
# Router construction
# --------------------------------------------------------------------------- #


def test_build_router_replay_mode() -> None:
    router = build_router(mode="replay", env={})
    assert isinstance(router.primary, ReplayProvider)


def test_build_router_auto_without_keys_falls_back_to_replay() -> None:
    router = build_router(mode="auto", env={})
    assert isinstance(router.primary, ReplayProvider)


def test_build_router_auto_without_keys_and_no_fallback_raises() -> None:
    with pytest.raises(LLMConfigError):
        build_router(mode="auto", env={"ALLOW_REPLAY_FALLBACK": "false"})


def test_build_router_gemini_requires_key() -> None:
    with pytest.raises(LLMConfigError):
        build_router(mode="gemini", env={})


def test_build_router_openai_requires_key() -> None:
    with pytest.raises(LLMConfigError):
        build_router(mode="openai", env={})


def test_build_router_prefers_gemini_then_openai() -> None:
    router = build_router(
        mode="auto",
        env={"GEMINI_API_KEY": "g", "OPENAI_API_KEY": "o", "GEMINI_MODEL": "gemini-2.0-flash"},
    )
    assert [provider.name for provider in router.providers] == ["gemini", "openai"]


def test_unconfigured_provider_raises_config_error() -> None:
    from src.router import UnconfiguredProvider

    provider = UnconfiguredProvider("no key")
    assert provider.name == "unconfigured"
    with pytest.raises(LLMConfigError, match="no key"):
        provider.complete("system", "user")


def test_router_requires_a_provider() -> None:
    with pytest.raises(LLMConfigError):
        LLMRouter([])


# --------------------------------------------------------------------------- #
# Live providers over mocked HTTP
# --------------------------------------------------------------------------- #


def test_gemini_provider_parses_response() -> None:
    provider = GeminiProvider("test-gemini-key", transport=gemini_transport())
    completion = provider.complete("system", "user")
    assert completion.input_tokens == 320
    assert completion.output_tokens == 96
    assert completion.latency_ms >= 0


@pytest.mark.parametrize("status,retryable", [(500, True), (429, True), (400, False)])
def test_gemini_error_retryability(status: int, retryable: bool) -> None:
    provider = GeminiProvider("test-gemini-key", transport=gemini_transport(status=status))
    with pytest.raises(ProviderError) as excinfo:
        provider.complete("system", "user")
    assert excinfo.value.retryable is retryable


def test_openai_provider_parses_response() -> None:
    provider = OpenAIProvider("test-openai-key", transport=openai_transport())
    completion = provider.complete("system", "user")
    assert completion.output_tokens == 80
    assert completion.provider == "openai"


def test_openai_error_is_not_retried_on_401() -> None:
    provider = OpenAIProvider("test-openai-key", transport=openai_transport(status=401))
    with pytest.raises(ProviderError) as excinfo:
        provider.complete("system", "user")
    assert excinfo.value.retryable is False


def test_providers_reject_empty_keys() -> None:
    with pytest.raises(LLMConfigError):
        GeminiProvider("")
    with pytest.raises(LLMConfigError):
        OpenAIProvider("",)


def test_gemini_empty_candidate_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candidates": []})

    provider = GeminiProvider("test-gemini-key", transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError):
        provider.complete("system", "user")


# --------------------------------------------------------------------------- #
# Router behaviour
# --------------------------------------------------------------------------- #


def test_router_falls_back_to_second_provider(make_event) -> None:
    failing = ScriptedProvider(error=ProviderError("upstream 500", retryable=True), fails=99)
    backup = ScriptedProvider()
    router = LLMRouter([failing, backup], max_attempts=1)
    outcome = router.triage(make_event(), redacted_text="text")
    assert outcome.provider == "scripted"
    assert outcome.result.category is Category.URGENT_ACTION


def test_router_retries_schema_failures(make_event) -> None:
    provider = ScriptedProvider(text="definitely not json", fails=0)
    router = LLMRouter([provider], max_attempts=2)
    with pytest.raises(LLMOutputError):
        router.triage(make_event(), redacted_text="text")
    assert provider.calls == 2


def test_router_recovers_after_transient_failure(make_event) -> None:
    provider = ScriptedProvider(error=ProviderError("timeout", retryable=True), fails=1)
    router = LLMRouter([provider], max_attempts=2)
    outcome = router.triage(make_event(), redacted_text="text")
    assert outcome.attempts == 2


def test_router_does_not_retry_non_retryable(make_event) -> None:
    provider = ScriptedProvider(error=ProviderError("bad request", retryable=False), fails=99)
    router = LLMRouter([provider], max_attempts=3)
    with pytest.raises(ProviderError):
        router.triage(make_event(), redacted_text="text")
    assert provider.calls == 1


def test_router_prices_output(make_event) -> None:
    from src.router import CostModel

    scripted_cost = CostModel(
        provider="scripted", model="scripted-1", usd_per_1k_input=0.5, usd_per_1k_output=1.5
    )
    router = LLMRouter([ScriptedProvider()], costs={"scripted": scripted_cost})
    outcome = router.triage(make_event(), redacted_text="text")
    assert outcome.cost_usd == pytest.approx(scripted_cost.cost_usd(100, 40), rel=1e-6)
    assert DEFAULT_COSTS["replay"].usd_per_1k_input == 0.0


def test_replay_is_free(make_event) -> None:
    router = LLMRouter([ReplayProvider()])
    outcome = router.triage(make_event(), redacted_text="text")
    assert outcome.cost_usd == 0.0


def test_router_marks_repaired_output(make_event) -> None:
    polluted = json.dumps({**json.loads(VALID_TEXT), "reasoning_trace": "leaked"})
    provider = ScriptedProvider(text="Sure:\n```json\n" + polluted + "\n```")
    router = LLMRouter([provider], max_attempts=1)
    outcome = router.triage(make_event(), redacted_text="text")
    assert outcome.repaired is True


def test_router_describe() -> None:
    router = LLMRouter([ReplayProvider()])
    assert router.describe() == [{"provider": "replay", "model": "deterministic-replay"}]


def test_prompt_includes_event_json(make_event) -> None:
    event = make_event()
    prompt = build_prompt(event, redacted_text="redacted body")
    assert "SOURCE: zoho" in prompt
    assert "redacted body" in prompt
    assert "SUBJECT:" in prompt


def test_estimate_tokens_monotonic() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("a" * 40) == 10


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #


def test_pipeline_rule_path_never_calls_provider(make_event, tmp_path) -> None:
    provider = ScriptedProvider()
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        LLMRouter([provider]),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    response, telemetry = pipeline.triage(
        make_event(subject="[SEV1] production is down", body="Incident opened.")
    )
    assert response.route.value == "rule"
    assert provider.calls == 0
    assert telemetry.cost_usd == 0.0


def test_pipeline_llm_path_uses_provider(make_event, tmp_path) -> None:
    from src.router import CostModel

    provider = ScriptedProvider()
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        LLMRouter(
            [provider],
            max_attempts=1,
            costs={"scripted": CostModel(provider="scripted", model="scripted-1", usd_per_1k_input=0.5, usd_per_1k_output=1.5)},
        ),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    response, telemetry = pipeline.triage(make_event(subject="Hello", body="Quick note to say thanks."))
    assert response.route.value == "llm"
    assert provider.calls == 1
    assert telemetry.input_tokens == 100
    assert telemetry.cost_usd > 0


def test_pipeline_dedupes_second_delivery(make_event, pipeline: TriagePipeline) -> None:
    event = make_event()
    first, _ = pipeline.triage(event)
    second, telemetry = pipeline.triage(event)
    assert first.duplicate is False
    assert second.duplicate is True
    assert second.route.value == "cache"
    assert telemetry.input_tokens == 0


def test_pipeline_dead_letters_terminal_failure(make_event, tmp_path) -> None:
    failing = ScriptedProvider(error=ProviderError("upstream down", retryable=True), fails=99)
    dlq = DeadLetterQueue(tmp_path / "dlq.jsonl")
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        LLMRouter([failing], max_attempts=1),
        dlq=dlq,
        retry_policy=RetryPolicy(max_attempts=2, base_delay=0.0, max_delay=0.0),
    )
    with pytest.raises(PipelineError) as excinfo:
        pipeline.triage(make_event(subject="Hello", body="Quick note to say thanks."))
    assert excinfo.value.stage == "llm"
    entries = dlq.read_all()
    assert len(entries) == 1
    assert entries[0].stage == "llm"
    assert entries[0].payload is not None


def test_pipeline_caches_llm_result(make_event, tmp_path) -> None:
    provider = ScriptedProvider()
    pipeline = TriagePipeline(
        Prefilter(store=InMemoryDedupeStore()),
        LLMRouter([provider], max_attempts=1),
        dlq=DeadLetterQueue(tmp_path / "dlq.jsonl"),
    )
    event = make_event(subject="Hello", body="Quick note to say thanks.")
    pipeline.triage(event)
    repeat, _ = pipeline.triage(event)
    assert repeat.duplicate is True
    assert provider.calls == 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def test_cli_replay(tmp_path, capsys) -> None:
    event = TriageEvent.model_validate(
        {
            "source": "github",
            "event_id": "cli-1",
            "sender": "notifications@github.example.com",
            "subject": "Review requested: acme/rocket#1",
            "body": "requested your review on pull request #1",
            "received_at": "2026-03-02T09:00:00Z",
        }
    )
    input_path = tmp_path / "event.json"
    input_path.write_text(event.model_dump_json())
    assert router_main(["--mode", "replay", "--input", str(input_path), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["result"]["category"] == "repo_alert"
    assert output["provider"] == "replay"


def test_cli_rejects_invalid_event(tmp_path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text('{"source": "telegram"}')
    assert router_main(["--mode", "replay", "--input", str(bad)]) == 2


def test_cli_reports_configuration_error(tmp_path) -> None:
    valid = tmp_path / "event.json"
    valid.write_text(
        json.dumps(
            {
                "source": "zoho",
                "event_id": "cli-2",
                "sender": "alex.chen@example.com",
                "subject": "Hello",
                "body": "Quick note.",
                "received_at": "2026-03-02T09:00:00Z",
            }
        )
    )
    assert router_main(["--mode", "gemini", "--input", str(valid)]) == 3
