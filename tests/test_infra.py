"""Static guardrails for the AWS Terraform reference.

`terraform validate` needs the provider plugin, so it runs in CI, not in pytest.
These tests cover what a syntax parse cannot: the security invariants the
reference exists to demonstrate. Every file is also parsed as HCL2, so a
malformed block fails here first.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

hcl2 = pytest.importorskip("hcl2", reason="python-hcl2 is a dev dependency")

INFRA = Path(__file__).resolve().parents[1] / "infra" / "terraform"


def _files() -> list[Path]:
    files = sorted(INFRA.glob("*.tf"))
    assert files, "no Terraform files found"
    return files


def _text() -> str:
    return "\n".join(path.read_text() for path in _files())


def test_every_file_parses_as_hcl2() -> None:
    for path in _files():
        with path.open() as handle:
            document = hcl2.load(handle)
        assert document, f"{path.name} parsed to nothing"


def test_worker_runs_in_private_subnets_without_public_ip() -> None:
    text = _text()
    assert "subnets          = aws_subnet.private[*].id" in text
    assert "assign_public_ip = false" in text
    # The public subnets exist for the ALB and the NAT gateway only.
    assert "map_public_ip_on_launch = true" in text
    assert 'target_type = "ip"' in text


def test_only_the_alb_may_reach_the_worker_port() -> None:
    text = _text()
    worker_sg = text.split('resource "aws_security_group" "worker"', 1)[1]
    worker_sg = worker_sg.split('resource "aws_security_group" "redis"', 1)[0]
    ingress_8000 = worker_sg.split("ingress {", 1)[1].split("}", 1)[0]
    assert "security_groups = [aws_security_group.alb.id]" in ingress_8000
    assert "0.0.0.0/0" not in ingress_8000


def test_container_is_hardened_and_health_checked() -> None:
    text = _text()
    assert "readonlyRootFilesystem = true" in text
    assert 'drop = ["ALL"]' in text
    assert "initProcessEnabled = true" in text
    assert 'path                = "/health"' in text
    assert "127.0.0.1:8000/health" in text


def test_secrets_are_referenced_by_ssm_arn_not_inlined() -> None:
    text = _text()
    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "OPS_API_TOKEN"):
        occurrences = re.findall(rf'\{{\s*name = "{name}", valueFrom = var\.\w+_parameter_arn\s*\}}', text)
        assert occurrences, f"{name} is not injected via valueFrom"
    # A literal secret would look like name/value pairs in the task definition.
    assert not re.search(r'name = "(?:GEMINI_API_KEY|OPENAI_API_KEY|OPS_API_TOKEN)", value =', text)
    assert "aws_secretsmanager_secret_version" not in text


def test_oidc_trust_policy_pins_audience_and_repository() -> None:
    text = _text()
    assert 'variable = "token.actions.githubusercontent.com:aud"' in text
    assert 'variable = "token.actions.githubusercontent.com:sub"' in text
    assert 'values   = ["sts.amazonaws.com"]' in text
    assert "repo:${var.github_repository}:ref:refs/heads/${var.github_branch}" in text
    # No long-lived keys anywhere.
    assert not re.search(r"\bAKIA[0-9A-Z]{16}\b", text)
    assert not re.search(r"aws_access_key_id", text)


def test_no_account_ids_or_state_files_are_committed() -> None:
    for path in _files():
        assert not re.search(r"\b\d{12}\b", path.read_text()), f"account-ID-like number in {path.name}"
    assert not list(INFRA.glob("*.tfstate*"))
    assert not (INFRA / ".terraform").exists() or all(  # a local init may create it
        p.name != "terraform.tfstate" for p in (INFRA / ".terraform").rglob("*")
    )


def test_image_has_no_baked_default() -> None:
    """A default image would silently deploy someone else's tag."""
    variables = (INFRA / "variables.tf").read_text()
    image_block = variables.split('variable "image"', 1)[1].split("\n}", 1)[0]
    assert "default = " not in image_block


def test_readme_documents_the_reference() -> None:
    readme = (INFRA / "README.md").read_text()
    for expected in ("terraform init", "terraform plan", "terraform apply", "destroy"):
        assert expected in readme
