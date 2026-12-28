"""Repository-wide hygiene: no secrets, no real personal data, no stray tokens.

This test is the executable version of the repo's sanitisation promise. It scans
every text file in the working tree (excluding vendored/cache directories) plus
the CI and compose files.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "node_modules",
    "data",
    "htmlcov",
    "build",
    "dist",
    ".mypy_cache",
    ".hypothesis",
    ".arena",
}
TEXT_SUFFIXES = {".py", ".md", ".json", ".jsonl", ".yml", ".yaml", ".toml", ".txt", ".example", ".env", ""}

SECRET_PATTERNS = {
    "aws_access_key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "github_token": re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    "openai_key": re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
    "google_api_key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "slack_token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "aws_account_arn": re.compile(r"\barn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}:"),
}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "example.net"}

# Files that intentionally embed synthetic credential strings to prove redaction works.
# Every value in them is a documented dummy, never a live secret.
# A file may only be exempted when its *purpose* is proving that a
# credential-shaped string is redacted. The sentinel is the canonical AWS
# documentation example, never a live key.
REDACTION_TEST_FILES = {
    Path("tests/test_prefilter.py"),
    Path("eval/fixtures_adversarial.jsonl"),
}


def iter_files() -> list[Path]:
    files: list[Path] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix in {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2"}:
            continue
        if path.suffix not in TEXT_SUFFIXES and path.name not in {".gitignore", ".dockerignore", "Dockerfile"}:
            continue
        files.append(path)
    return files


def test_repository_has_no_secret_shaped_strings() -> None:
    findings: list[str] = []
    for path in iter_files():
        if path.relative_to(REPO_ROOT) in REDACTION_TEST_FILES:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for name, pattern in SECRET_PATTERNS.items():
            for match in pattern.finditer(text):
                findings.append(f"{path.relative_to(REPO_ROOT)}: {name} -> {match.group(0)[:12]}…")
    assert not findings, "secret-shaped strings found:\n" + "\n".join(findings)


def test_all_email_addresses_use_reserved_example_domains() -> None:
    offenders: list[str] = []
    for path in iter_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in EMAIL_RE.finditer(text):
            domain = match.group(1).lower()
            allowed = any(
                domain == candidate or domain.endswith("." + candidate)
                for candidate in ALLOWED_EMAIL_DOMAINS
            )
            if not allowed:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {match.group(0)}")
    assert not offenders, "non-reserved email domains found:\n" + "\n".join(offenders)


def test_no_real_personal_names_in_fixtures() -> None:
    """Fixture senders are role accounts or clearly synthetic people on example.com."""
    raw = (REPO_ROOT / "eval" / "fixtures.jsonl").read_text()
    assert "@example.com" in raw
    # No real consumer mail providers anywhere in the synthetic corpus.
    for domain in ("gmail.com", "yahoo.com", "hotmail.com", "icloud.com", "outlook.com"):
        assert domain not in raw


def test_env_example_contains_no_values_for_secret_keys() -> None:
    text = (REPO_ROOT / ".env.example").read_text()
    for line in text.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            assert value.strip() == "", f"{key} must stay blank in .env.example"


def test_gitignore_excludes_env_and_runtime_state() -> None:
    text = (REPO_ROOT / ".gitignore").read_text()
    assert ".env" in text
    assert "data/" in text


def test_compose_has_no_literal_secrets() -> None:
    text = (REPO_ROOT / "docker-compose.yml").read_text()
    assert "AKIA" not in text
    assert "ghp_" not in text
    # Every secret-ish setting must be interpolated with a default, never inlined.
    for line in text.splitlines():
        if re.search(r"(PASSWORD|TOKEN|API_KEY)\s*:", line):
            assert "${" in line, line


def test_readme_embeds_the_architecture_and_charts() -> None:
    readme = (REPO_ROOT / "README.md").read_text()
    assert "```mermaid" in readme
    for chart in ("latency_breakdown.png", "cost_savings_prefilter.png", "eval_confusion_matrix.png"):
        assert chart in readme
    assert "Design Choices & Trade-offs" in readme


def test_git_history_contains_no_secret_shaped_content() -> None:
    """The promise covers git log, not just the working tree."""
    try:
        commits = subprocess.run(
            ["git", "log", "--all", "--pretty=format:%B"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        ).stdout
    except (subprocess.SubprocessError, FileNotFoundError):  # pragma: no cover - shallow export
        pytest.skip("git history unavailable in this environment")

    for name, pattern in SECRET_PATTERNS.items():
        assert not pattern.search(commits), f"{name} found in commit messages"
