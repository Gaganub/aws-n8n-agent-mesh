"""Deterministic routing, idempotency and redaction."""

from __future__ import annotations

import pytest

from src.prefilter import (
    InMemoryDedupeStore,
    Prefilter,
    PrefilterConfig,
    RedisDedupeStore,
    ResilientDedupeStore,
    build_default_rules,
    canonical_payload,
    event_fingerprint,
    idempotency_key,
    make_store,
    redact_secrets,
    truncate_for_prompt,
)
from src.schemas import Category, Priority, Source

# --------------------------------------------------------------------------- #
# Fingerprints
# --------------------------------------------------------------------------- #


def test_fingerprint_is_stable_across_received_at(make_event) -> None:
    first = make_event(received_at="2026-03-02T09:00:00Z")
    second = make_event(received_at="2026-03-05T23:59:00Z")
    assert event_fingerprint(first) == event_fingerprint(second)


def test_fingerprint_changes_with_body(make_event) -> None:
    assert event_fingerprint(make_event(body="one")) != event_fingerprint(make_event(body="two"))


def test_fingerprint_normalises_case_and_whitespace(make_event) -> None:
    a = make_event(subject="Weekly   Digest", body="Line one.\nLine two.")
    b = make_event(subject="weekly digest", body="line one. line two.")
    assert event_fingerprint(a) == event_fingerprint(b)


def test_fingerprint_is_source_scoped(make_event) -> None:
    assert event_fingerprint(make_event(source="zoho")) != event_fingerprint(make_event(source="outlook"))


def test_canonical_payload_excludes_received_at(make_event) -> None:
    payload = canonical_payload(make_event())
    assert "received_at" not in payload
    assert payload["source"] == "zoho"


def test_idempotency_key_shape(make_event) -> None:
    key = idempotency_key(make_event())
    assert key.startswith("triage:idem:zoho:")
    assert len(key.rsplit(":", 1)[-1]) == 64


# --------------------------------------------------------------------------- #
# Dedupe store
# --------------------------------------------------------------------------- #


def test_claim_then_duplicate(make_event, prefilter: Prefilter) -> None:
    event = make_event()
    assert prefilter.claim(event).duplicate is False
    assert prefilter.claim(event).duplicate is True


def test_duplicate_returns_cached_result(make_event, prefilter: Prefilter) -> None:
    event = make_event()
    first = prefilter.claim(event)
    prefilter.remember(first.key, {"event_id": event.event_id, "result": "cached"})
    second = prefilter.claim(event)
    assert second.duplicate is True
    assert second.cached == {"event_id": event.event_id, "result": "cached"}


def test_memory_store_expires_entries() -> None:
    store = InMemoryDedupeStore()
    assert store.claim("key", 0) is True
    assert store.claim("key", 0) is True  # a zero-second lease is immediately expired


def test_memory_store_get_json_roundtrip() -> None:
    store = InMemoryDedupeStore()
    store.set_json("k", {"a": 1}, ttl_seconds=60)
    assert store.get_json("k") == {"a": 1}
    store.close()
    assert store.get_json("k") is None


def test_make_store_without_url_uses_memory() -> None:
    store = make_store(None)
    assert isinstance(store, InMemoryDedupeStore)
    assert store.backend == "memory"


def test_make_store_with_unreachable_redis_degrades(monkeypatch) -> None:
    def unreachable(self) -> bool:
        return False

    monkeypatch.setattr(RedisDedupeStore, "ping", unreachable)
    store = make_store("redis://127.0.0.1:6399/0")
    # The resilient wrapper keeps Redis as the primary but serves from memory
    # until the cooldown expires (ADR-0002).
    assert isinstance(store, ResilientDedupeStore)
    assert store.backend == "memory"
    assert store.degraded_reasons() == ["dedupe_fallback_memory"]
    assert store.claim("key", 60) is True
    assert store.get_json("key") is None


def test_make_store_requires_redis_when_fallback_disabled(monkeypatch) -> None:
    def unreachable(self) -> bool:
        return False

    monkeypatch.setattr(RedisDedupeStore, "ping", unreachable)
    with pytest.raises(RuntimeError):
        make_store("redis://127.0.0.1:6399/0", allow_memory=False)


def test_make_store_without_url_and_no_fallback_raises() -> None:
    with pytest.raises(RuntimeError):
        make_store(None, allow_memory=False)


# --------------------------------------------------------------------------- #
# Deterministic routing
# --------------------------------------------------------------------------- #


def test_routes_incident_to_urgent(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(
        make_event(subject="[SEV1] production is down", body="Incident opened, rollback ready.")
    )
    assert decision.resolved is True
    assert decision.category is Category.URGENT_ACTION
    assert decision.priority is Priority.CRITICAL
    assert "incident_language" in [hit.name for hit in decision.matched]


def test_routes_marketing_to_ignore(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(
        make_event(subject="Limited-time offer: 50% off", body="Act now, buy now.")
    )
    assert decision.category is Category.IGNORE


def test_routes_invitation_to_event(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(
        make_event(subject="You're invited: AI roundtable", body="Join us Friday. RSVP by Thursday.")
    )
    assert decision.category is Category.EVENT_INVITE


def test_routes_github_review_to_repo_alert(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(
        make_event(
            source="github",
            sender="notifications@github.example.com",
            subject="Review requested: acme-labs/rocket-sim#412",
            body="octo-dev requested your review on pull request #412.",
        )
    )
    assert decision.category is Category.REPO_ALERT


def test_repo_rule_is_source_scoped(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(
        make_event(
            source="zoho",
            subject="Review requested in the vendor portal",
            body="Please review the attached deck before Friday.",
        )
    )
    assert decision.resolved is False


def test_abstains_on_vague_text(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(make_event(subject="Hello", body="Quick note to say thanks."))
    assert decision.resolved is False
    assert decision.category is None
    assert "no rule matched" in decision.reason
    assert decision.route_label == "abstain"


def test_scores_include_every_category(make_event, prefilter: Prefilter) -> None:
    scores = prefilter.score(make_event())
    assert set(scores) == set(Category)


def test_decision_exposes_evidence(make_event, prefilter: Prefilter) -> None:
    decision = prefilter.route(make_event(subject="[SEV1] production is down"))
    evidence = prefilter.evidence(decision)
    assert evidence["resolved"] is True
    assert evidence["category"] == "urgent_action"
    assert evidence["rules"]


def test_rulebook_names_are_unique() -> None:
    names = [rule.name for rule in build_default_rules()]
    assert len(names) == len(set(names))


def test_custom_thresholds_can_force_abstention(make_event) -> None:
    strict = Prefilter(store=InMemoryDedupeStore(), config=PrefilterConfig(min_score=99.0))
    decision = strict.route(make_event(subject="[SEV1] production is down"))
    assert decision.resolved is False


# --------------------------------------------------------------------------- #
# Redaction and truncation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("raw", "marker"),
    [
        ("key AKIAIOSFODNN7EXAMPLE in config", "REDACTED_AWS_KEY_ID"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "REDACTED_TOKEN"),
        ("token=supersecretvalue", "REDACTED"),
        ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "REDACTED_GITHUB_TOKEN"),
        ("sk-abcdefghijklmnopqrstuvwxyz123456", "REDACTED_API_KEY"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", "REDACTED_PRIVATE_KEY"),
    ],
)
def test_redaction_masks_secrets(raw: str, marker: str) -> None:
    redacted = redact_secrets(raw)
    assert marker in redacted
    assert "supersecretvalue" not in redacted


def test_prepare_text_redacts_and_truncates(make_event) -> None:
    prefilter = Prefilter(
        store=InMemoryDedupeStore(), config=PrefilterConfig(max_body_chars=40)
    )
    text = prefilter.prepare_text(
        make_event(body="AKIAIOSFODNN7EXAMPLE " + "x" * 200)
    )
    assert "AKIAIOSFODNN7EXAMPLE" not in text
    assert "truncated" in text
    assert len(text) < 200


def test_truncate_leaves_short_text_untouched() -> None:
    assert truncate_for_prompt("short", 100) == "short"


def test_source_enum_roundtrip(make_event) -> None:
    assert make_event(source="icloud").source is Source.ICLOUD
