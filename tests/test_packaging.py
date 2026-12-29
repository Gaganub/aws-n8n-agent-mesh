"""The runtime dependency declaration must cover what `src/` imports.

CI caught the class of bug this guards against: `src/metrics.py` imported
`prometheus_client`, which lived only in `requirements-dev.txt`. Every test
passed, because the dev environment had it -- and the built image would have
died on `import src.api`. This test fails in the dev environment instead.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"

# Import name -> distribution name, where they differ.
DISTRIBUTION_NAMES = {
    "prometheus_client": "prometheus-client",
    "yaml": "pyyaml",
}


def _requirement_names(path: Path) -> set[str]:
    names: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        name = re.split(r"[<>=!~\[; ]", line, maxsplit=1)[0].strip().lower()
        if name:
            names.add(name)
    return names


def _runtime_requirement_names() -> set[str]:
    declared = _requirement_names(REPO_ROOT / "requirements.txt")
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared |= {re.split(r"[<>=!~\[; ]", dep)[0].lower() for dep in pyproject["project"]["dependencies"]}
    return declared


def _src_imports() -> set[str]:
    found: set[str] = set()
    for path in sorted(SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative import inside the package
                    continue
                if node.module:
                    found.add(node.module.split(".")[0])
    return found


def test_every_third_party_import_in_src_is_a_runtime_dependency() -> None:
    declared = _runtime_requirement_names()
    stdlib = set(sys.stdlib_module_names)
    missing = {
        module
        for module in _src_imports()
        if module not in stdlib and module not in {"src"} and DISTRIBUTION_NAMES.get(module, module) not in declared
    }
    assert not missing, (
        f"src/ imports {sorted(missing)} but requirements.txt/pyproject do not declare it; "
        "the container image installs only requirements.txt"
    )


def test_runtime_requirements_and_pyproject_agree() -> None:
    requirements = _requirement_names(REPO_ROOT / "requirements.txt")
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = {re.split(r"[<>=!~\[; ]", dep)[0].lower() for dep in pyproject["project"]["dependencies"]}
    assert requirements == project, (
        "requirements.txt and [project].dependencies drifted: "
        f"only in requirements.txt {sorted(requirements - project)}, "
        f"only in pyproject {sorted(project - requirements)}"
    )
