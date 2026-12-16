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
        return dict.fromkeys(trig)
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


@pytest.mark.parametrize("name", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_no_workflow_commits_or_pushes(name: str) -> None:
    for step in _steps(_load(name)):
        run = step.get("run", "")
        assert not re.search(r"\bgit\s+(push|commit)\b", run), (name, step.get("name"))


def test_rebuild_graph_is_opt_in() -> None:
    wf = _load("rebuild-graph.yml")
    assert set(_triggers(wf)) == {"workflow_dispatch"}
    assert wf["permissions"] == {"contents": "read"}


def test_rebuild_graph_vendor_steps_are_secret_gated() -> None:
    wf = _load("rebuild-graph.yml")
    vendor_keys = {"PINECONE_API_KEY", "ANTHROPIC_API_KEY", "LINEAR_API_KEY", "NOTION_TOKEN"}
    structural = 0
    for step in _steps(wf):
        env = step.get("env") or {}
        if vendor_keys & set(env):
            assert "if" in step, f"vendor step without a gate: {step.get('name')}"
            assert "HAS_" in step["if"], step["if"]
        if "code-intel build" in step.get("run", "") and not vendor_keys & set(env):
            structural += 1
    assert structural == 1, "exactly one structural build step that needs no vendor secret"


def test_rebuild_graph_uploads_artifact() -> None:
    uses = [s.get("uses", "") for s in _steps(_load("rebuild-graph.yml"))]
    assert any(u.startswith("actions/upload-artifact@") for u in uses)


def test_lint_job_runs_the_ruff_pinned_in_the_dev_extra() -> None:
    with open(ROOT / "pyproject.toml", "rb") as f:
        dev = tomllib.load(f)["project"]["optional-dependencies"]["dev"]
    pinned = next(d.split("==", 1)[1] for d in dev if d.startswith("ruff=="))
    runs = [s.get("run", "") for s in _load("test.yml")["jobs"]["lint"]["steps"]]
    assert any(f"ruff@{pinned} check" in r for r in runs), runs
    assert any(f"ruff@{pinned} format --check" in r for r in runs), runs


def test_types_job_checks_against_the_committed_baseline() -> None:
    runs = " ".join(s.get("run", "") for s in _load("test.yml")["jobs"]["types"]["steps"])
    assert re.search(r"uvx basedpyright@\d+\.\d+\.\d+", runs), runs
    # CI must never fold new errors into the baseline; only a reviewed commit changes it.
    assert "writebaseline" not in runs
    assert (ROOT / ".basedpyright" / "baseline.json").is_file()


def test_dogfood_job_builds_and_checks_this_repo() -> None:
    job = _load("test.yml")["jobs"]["dogfood"]
    runs = " ".join(s.get("run", "") for s in job["steps"])
    assert "eval/dogfood.py" in runs and (ROOT / "eval" / "dogfood.py").is_file()
    assert "exit $rc" in runs, "the job fails when the check fails"
    checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout.get("with", {}).get("fetch-depth") == 0, "the PR comparison needs the base commit"


# Every workflow and composite action, as GitHub reads them. GitHub substitutes `${{ ... }}` in a run script before the
# shell sees it, comment lines included, and refuses to load a file whose expression is empty or unclosed: the whole
# workflow or action then fails at load time ("An expression was expected"), on every run, with no step output.
GITHUB_YAML = sorted(p for ext in ("yml", "yaml") for p in (ROOT / ".github").rglob(f"*.{ext}"))
_COMMENTED_EXPR = re.compile(r"(?:^|\s)#\s.*\$\{\{")
_EXPR = re.compile(r"\$\{\{(.*?)\}\}", re.S)


def expression_problems(text: str) -> list[str]:
    """The `${{ }}` uses in one workflow or action file that GitHub refuses to load, or that a reader would misread."""
    problems = [
        f"line {n}: an expression inside a comment is still evaluated"
        for n, line in enumerate(text.splitlines(), 1)
        if _COMMENTED_EXPR.search(line)
    ]
    exprs = _EXPR.findall(text)
    problems += [f"an empty expression ${{{{{e}}}}}" for e in exprs if not e.strip()]
    if text.count("${{") != len(exprs):
        problems.append(f"{text.count('${{') - len(exprs)} unclosed ${{{{")
    return problems


def test_github_yaml_files_are_found() -> None:
    names = {p.relative_to(ROOT).as_posix() for p in GITHUB_YAML}
    assert {".github/workflows/test.yml", ".github/actions/code-intel-pr/action.yml"} <= names, names


@pytest.mark.parametrize("path", GITHUB_YAML, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_every_expression_loads(path: Path) -> None:
    problems = expression_problems(path.read_text(encoding="utf-8"))
    assert not problems, f"{path.relative_to(ROOT)}: {problems}. Name the expression in words in comments ('an inline expression')."


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("run: |\n  # Through env, not ${{ }} in the script\n  echo hi\n", 2),  # the bug that stopped every PR report
        ("run: |\n  # pass it as ${{ inputs.x }}, not inline\n", 1),
        ("# top-level YAML comment with ${{ github.sha }}\non: push\n", 1),
        ("run: echo ${{  }}\n", 1),
        ("run: echo ${{ inputs.x\n", 1),
        ('run: echo "PR #${{ github.event.number }}" ${{ inputs.a }}\nkey: x-${{ runner.os }}  # cached per OS\n', 0),
    ],
)
def test_expression_problems_are_caught(text: str, found: int) -> None:
    assert len(expression_problems(text)) == found, expression_problems(text)
