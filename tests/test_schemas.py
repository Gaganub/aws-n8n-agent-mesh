"""Contract tests: strict enums, extra-field rejection, and output repair."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from src.schemas import (
    CATEGORY_ORDER,
    Category,
    LLMOutputError,
    Priority,
    Source,
    TriageAction,
    TriageResult,
    default_actions,
    extract_first_json_object,
    parse_llm_output,
    repair_payload,
    strip_code_fences,
)

VALID: dict[str, Any] = {
    "category": "digest",
    "priority": "low",
    "confidence": 0.82,
    "rationale": "Weekly recap with no action required from the reader.",
    "extracted": {"entities": ["Robotics Weekly"], "links": []},
    "actions": [{"type": "archive", "detail": "Batch into the weekly digest."}],
}


# --------------------------------------------------------------------------- #
# Input contract
# --------------------------------------------------------------------------- #


def test_event_accepts_all_declared_sources(make_event) -> None:
    for source in Source:
        assert make_event(source=source).source is source


def test_event_rejects_unknown_source(make_event) -> None:
    with pytest.raises(ValidationError):
        make_event(source="telegram")


def test_event_rejects_unknown_field(make_event) -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        make_event(unexpected="value")


def test_event_requires_timezone_aware_timestamp(make_event) -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        make_event(received_at="2026-03-02T09:00:00")


def test_event_normalises_labels(make_event) -> None:
    event = make_event(labels=["  Urgent ", "urgent", "VIP", ""])
    assert event.labels == ["urgent", "vip"]


def test_event_rejects_invalid_url(make_event) -> None:
    with pytest.raises(ValidationError):
        make_event(url="not-a-url")


def test_event_text_combines_subject_and_body(make_event) -> None:
    event = make_event(subject="Hello", body="World")
    assert event.text == "Hello\nWorld"


# --------------------------------------------------------------------------- #
# Output contract
# --------------------------------------------------------------------------- #


def test_result_accepts_valid_payload() -> None:
    result = TriageResult.model_validate(VALID)
    assert result.category is Category.DIGEST
    assert result.confidence == pytest.approx(0.82)


def test_result_rejects_unknown_category() -> None:
    with pytest.raises(ValidationError):
        TriageResult.model_validate({**VALID, "category": "banana"})


def test_result_rejects_confidence_out_of_range() -> None:
    with pytest.raises(ValidationError):
        TriageResult.model_validate({**VALID, "confidence": 1.4})


def test_result_rejects_missing_rationale() -> None:
    payload = {k: v for k, v in VALID.items() if k != "rationale"}
    with pytest.raises(ValidationError):
        TriageResult.model_validate(payload)


def test_result_rejects_ignore_with_escalation() -> None:
    payload = {
        **VALID,
        "category": "ignore",
        "actions": [{"type": "escalate", "detail": "Page the on-call engineer."}],
    }
    with pytest.raises(ValidationError, match="ignore events cannot"):
        TriageResult.model_validate(payload)


def test_result_upgrades_low_priority_for_urgent() -> None:
    result = TriageResult.model_validate({**VALID, "category": "urgent_action", "priority": "low"})
    assert result.priority is Priority.HIGH


def test_category_order_covers_every_category() -> None:
    assert set(CATEGORY_ORDER) == set(Category)


@pytest.mark.parametrize("category", list(Category))
def test_default_actions_are_valid_models(category: Category) -> None:
    actions = default_actions(category)
    assert actions and all(isinstance(action, TriageAction) for action in actions)


# --------------------------------------------------------------------------- #
# Parsing / repair of untrusted provider output
# --------------------------------------------------------------------------- #


def test_strip_code_fences_extracts_block() -> None:
    assert strip_code_fences("```json\n{\"a\": 1}\n```") == '{"a": 1}'


def test_strip_code_fences_passthrough() -> None:
    assert strip_code_fences("  {\"a\": 1}  ") == '{"a": 1}'


def test_extract_first_json_object_from_prose() -> None:
    assert extract_first_json_object('Sure! {"category": "digest"} Hope that helps.') == '{"category": "digest"}'


def test_extract_first_json_object_handles_braces_in_strings() -> None:
    text = 'prefix {"rationale": "uses {braces} inside"} suffix'
    assert extract_first_json_object(text) == '{"rationale": "uses {braces} inside"}'


def test_extract_first_json_object_returns_none_when_absent() -> None:
    assert extract_first_json_object("no json here") is None


def test_parse_fenced_output() -> None:
    result, repaired = parse_llm_output("```json\n" + json.dumps(VALID) + "\n```")
    assert result.category is Category.DIGEST
    assert repaired is False


def test_parse_prose_wrapped_output() -> None:
    raw = "Here is the classification:\n" + json.dumps(VALID) + "\nLet me know if you need more."
    result, _ = parse_llm_output(raw)
    assert result.category is Category.DIGEST


def test_parse_repairs_category_alias() -> None:
    result, repaired = parse_llm_output(json.dumps({**VALID, "category": "newsletter"}))
    assert result.category is Category.DIGEST
    assert repaired is True


def test_parse_repairs_percentage_confidence() -> None:
    result, repaired = parse_llm_output(json.dumps({**VALID, "confidence": "82%"}))
    assert result.confidence == pytest.approx(0.82)
    assert repaired is True


def test_parse_repairs_string_actions() -> None:
    result, repaired = parse_llm_output(json.dumps({**VALID, "actions": ["archive"]}))
    assert result.actions[0].type.value == "archive"
    assert repaired is True


def test_parse_drops_unknown_keys() -> None:
    result, repaired = parse_llm_output(json.dumps({**VALID, "reasoning_trace": "leaked"}))
    assert result.category is Category.DIGEST
    assert repaired is True


def test_repair_payload_ignores_non_dict() -> None:
    assert repair_payload(["not", "a", "dict"]) == {}


def test_parse_empty_output_raises() -> None:
    with pytest.raises(LLMOutputError) as excinfo:
        parse_llm_output("   ")
    assert excinfo.value.stage == "empty"


def test_parse_without_json_raises() -> None:
    with pytest.raises(LLMOutputError) as excinfo:
        parse_llm_output("I cannot classify this event.")
    assert excinfo.value.stage == "extract"


def test_parse_invalid_json_raises() -> None:
    with pytest.raises(LLMOutputError) as excinfo:
        parse_llm_output('{"category": "digest", "confidence": }')
    assert excinfo.value.stage in {"json", "extract"}


def test_parse_unknown_enum_raises() -> None:
    with pytest.raises(LLMOutputError) as excinfo:
        parse_llm_output(json.dumps({**VALID, "category": "banana"}))
    assert excinfo.value.stage == "schema"


def test_parse_contradictory_actions_raises() -> None:
    payload = {
        **VALID,
        "category": "ignore",
        "actions": [{"type": "escalate", "detail": "Page on-call."}],
    }
    with pytest.raises(LLMOutputError):
        parse_llm_output(json.dumps(payload))


def test_error_payload_is_log_safe() -> None:
    error = LLMOutputError("bad", raw="x" * 900, stage="schema")
    payload = error.as_dict()
    assert payload["stage"] == "schema"
    assert len(payload["raw_excerpt"]) == 500
