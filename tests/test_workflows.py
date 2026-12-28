"""n8n workflow guardrails: structure, references, and credential hygiene."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import REPO_ROOT, WORKFLOW_DIR

WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.json"))
TRIGGER_TYPES = {
    "n8n-nodes-base.scheduleTrigger",
    "n8n-nodes-base.webhook",
    "n8n-nodes-base.githubTrigger",
    "n8n-nodes-base.emailReadImap",
    # The mesh's own error handler is triggered by n8n, not by a schedule/mailbox.
    "n8n-nodes-base.errorTrigger",
}

ERROR_HANDLER = WORKFLOW_DIR / "05_error_handler.json"


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


assert WORKFLOWS, "no workflows found"  # fail at import time is clearer than 0 tests


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_is_valid_json_with_core_keys(path: Path) -> None:
    data = load(path)
    assert data["name"]
    assert isinstance(data["nodes"], list) and data["nodes"]
    assert isinstance(data["connections"], dict)
    assert data["active"] is False, "shipped workflows must not auto-activate"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_node_names_and_ids_are_unique(path: Path) -> None:
    data = load(path)
    names = [node["name"] for node in data["nodes"]]
    ids = [node["id"] for node in data["nodes"]]
    assert len(names) == len(set(names))
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_connections_reference_existing_nodes(path: Path) -> None:
    data = load(path)
    names = {node["name"] for node in data["nodes"]}
    for source, spec in data["connections"].items():
        assert source in names, f"connection from unknown node {source}"
        for output in spec["main"]:
            for connection in output:
                assert connection["node"] in names
                assert connection["type"] == "main"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_has_a_trigger(path: Path) -> None:
    data = load(path)
    assert any(node["type"] in TRIGGER_TYPES for node in data["nodes"])


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_calls_the_worker(path: Path) -> None:
    if path.name == ERROR_HANDLER.name:
        pytest.skip("the error handler reports failures instead of triaging mail")
    data = load(path)
    triage_nodes = [
        node
        for node in data["nodes"]
        if "/v1/triage" in str(node.get("parameters", {}).get("url", ""))
    ]
    assert len(triage_nodes) == 1, "each workflow must call the worker exactly once"
    node = triage_nodes[0]
    assert "$env.WORKER_BASE_URL" in node["parameters"]["url"]
    assert node["parameters"]["method"] == "POST"
    assert node.get("onError") == "continueErrorOutput"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_failures_are_dead_lettered(path: Path) -> None:
    data = load(path)
    names = {node["name"] for node in data["nodes"]}
    assert "Append failure to DLQ" in names
    if path.name == ERROR_HANDLER.name:
        # No triage node: every terminal branch must still reach the DLQ.
        sources = [src for src, spec in data["connections"].items() if spec["main"]]
        for source in sources:
            targets = [c["node"] for output in data["connections"][source]["main"] for c in output]
            assert targets, f"{source} has an empty output"
        reachable = {
            c["node"]
            for spec in data["connections"].values()
            for output in spec["main"]
            for c in output
        }
        assert "Append failure to DLQ" in reachable
        assert "Post to ops alert webhook" in reachable
        return
    triage = next(
        node for node in data["nodes"] if "/v1/triage" in str(node.get("parameters", {}).get("url", ""))
    )
    error_connections = data["connections"][triage["name"]]["main"][1]
    assert error_connections[0]["node"] == "Append failure to DLQ"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_credentials_are_embedded(path: Path) -> None:
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    for node in data["nodes"]:
        assert "credentials" not in node, f"{node['name']} embeds credentials"
    for forbidden in ("password", "secret_key", "api_key\":", "access_token", "private_key"):
        assert forbidden not in raw.lower(), f"{path.name} contains {forbidden}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_sanitisation_note_is_present(path: Path) -> None:
    data = load(path)
    stickies = [node for node in data["nodes"] if node["type"] == "n8n-nodes-base.stickyNote"]
    assert stickies, "each workflow documents its sanitisation contract"
    content = " ".join(node["parameters"]["content"] for node in stickies)
    assert "no credentials" in content.lower()
    assert "$env" in content


def test_error_handler_redacts_before_it_reports() -> None:
    """The handler sees raw execution data, so redaction must precede every egress."""
    data = load(ERROR_HANDLER)
    nodes = {node["name"]: node for node in data["nodes"]}
    code = nodes["Redact and summarise"]["parameters"]["jsCode"]
    for pattern in ("[REDACTED]", "[email]", "[id]"):
        assert pattern in code, f"redaction is missing {pattern}"
    assert ".slice(0, 800)" in code, "error text must be truncated"
    # Order matters: alert and DLQ hang off the redacting node, never off the trigger.
    downstream = {
        c["node"]
        for output in data["connections"]["Redact and summarise"]["main"]
        for c in output
    }
    assert {"Alert webhook configured?", "Append failure to DLQ"} <= downstream
    trigger_targets = {
        c["node"] for output in data["connections"]["On workflow error"]["main"] for c in output
    }
    assert trigger_targets == {"Redact and summarise"}, "the trigger must go through redaction first"
    # No webhook configured must be a silent success, not a second failure.
    if_node = nodes["Alert webhook configured?"]
    assert if_node["type"] == "n8n-nodes-base.if"
    else_branch = data["connections"]["Alert webhook configured?"]["main"][1]
    assert [c["node"] for c in else_branch] == ["Append failure to DLQ"]
    assert nodes["Post to ops alert webhook"].get("onError") == "continueErrorOutput"


def test_multi_inbox_routes_every_category() -> None:
    data = load(WORKFLOW_DIR / "01_multi_inbox_triage.json")
    switch = next(node for node in data["nodes"] if node["type"] == "n8n-nodes-base.switch")
    conditions = [
        rule["conditions"]["conditions"][0]["rightValue"] for rule in switch["parameters"]["rules"]["values"]
    ]
    assert set(conditions) == {
        "urgent_action",
        "event_invite",
        "repo_alert",
        "digest",
        "ignore",
    }
    sources = {node["name"] for node in data["nodes"] if node["type"].endswith("emailReadImap")}
    assert sources == {"Zoho inbox (IMAP)", "Outlook inbox (IMAP)", "iCloud inbox (IMAP)"}


def test_deeptech_scout_is_present_and_scoped() -> None:
    path = WORKFLOW_DIR / "04_deeptech_arxiv_scout.json"
    data = load(path)
    raw = json.dumps(data)
    assert "arxiv" in raw.lower()
    assert "cs.RO" in raw
    assert "$env.ARXIV_QUERY" in raw
    assert "$env.GITHUB_TOKEN" in raw
    urls = [str(node.get("parameters", {}).get("url", "")) for node in data["nodes"]]
    assert any("export.arxiv.org" in url for url in urls)
    assert any("api.github.com" in url for url in urls)


def test_all_env_vars_used_by_workflows_are_documented() -> None:
    documented = set(re.findall(r"^([A-Z][A-Z0-9_]+)=", (REPO_ROOT / ".env.example").read_text(), re.MULTILINE))
    used: set[str] = set()
    for path in WORKFLOWS:
        used.update(re.findall(r"\$env\.([A-Z][A-Z0-9_]+)", path.read_text()))
    missing = used - documented
    assert not missing, f"undocumented environment variables: {sorted(missing)}"


def test_workflows_use_https_for_external_services() -> None:
    for path in WORKFLOWS:
        for node in load(path)["nodes"]:
            url = str(node.get("parameters", {}).get("url", ""))
            if "example.com" in url:
                assert url.startswith("https://"), f"{path.name}:{node['name']} uses plain http"
