"""Static guards for the GitHub Actions workflows.

These run with the unit suite so a workflow edit that widens permissions,
re-adds a push trigger with secrets, or tests an unsupported Python fails
before it reaches GitHub.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    with open(WORKFLOWS / name) as f:
        return yaml.safe_load(f)


def _triggers(wf: dict) -> dict:
    # PyYAML (YAML 1.1) reads the bare key `on` as boolean True.
    trig = wf.get("on", wf.get(True))
    if isinstance(trig, str):
        return {trig: None}
    if isinstance(trig, list):
        return {t: None for t in trig}
    return dict(trig or {})


def _python_range() -> tuple[int, int]:
    with open(ROOT / "pyproject.toml", "rb") as f:
        rp = tomllib.load(f)["project"]["requires-python"]
    lower = int(re.search(r">=\s*3\.(\d+)", rp).group(1))
    upper = int(re.search(r"<\s*3\.(\d+)", rp).group(1))
    return lower, upper


def _steps(wf: dict):
    for job in wf["jobs"].values():
        yield from job.get("steps", [])


def test_test_workflow_matrix_within_requires_python() -> None:
    wf = _load("test.yml")
    lower, upper = _python_range()
    matrix = wf["jobs"]["pytest"]["strategy"]["matrix"]
    versions = set(matrix["python"]) | {inc["python"] for inc in matrix.get("include", [])}
    minors = {int(v.split(".")[1]) for v in versions}
    assert minors, "matrix has no Python versions"
    assert all(lower <= m < upper for m in minors), (versions, lower, upper)
    # Every supported minor version is tested.
    assert minors == set(range(lower, upper))


def test_test_workflow_is_read_only_and_uses_lock() -> None:
    wf = _load("test.yml")
    assert wf["permissions"] == {"contents": "read"}
    runs = " ".join(s.get("run", "") for s in _steps(wf))
    assert "uv sync --locked" in runs
    assert "secrets." not in (WORKFLOWS / "test.yml").read_text()


@pytest.mark.parametrize("name", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_no_workflow_uses_pull_request_target(name: str) -> None:
    assert "pull_request_target" not in _triggers(_load(name))
