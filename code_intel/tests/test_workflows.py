"""Static guards for the GitHub Actions workflows.

These run with the unit suite so a workflow edit that widens permissions,
re-adds a push trigger with secrets, or tests an unsupported Python fails
before it reaches GitHub.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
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


def _owner_pr_matrix(expression: str) -> tuple[list[str], list[str]]:
    match = re.fullmatch(
        r"\$\{\{ fromJSON\(github.event_name == 'pull_request' &&\s+"
        r"github.event.pull_request.user.login == github.repository_owner &&\s+"
        r"github.event.pull_request.head.repo.full_name == github.repository &&\s+"
        r"'([^']+)' \|\| '([^']+)'\) \}\}",
        expression,
    )
    assert match, expression
    owner, full = match.groups()
    return json.loads(owner), json.loads(full)


def test_test_workflow_matrix_within_requires_python() -> None:
    wf = _load("test.yml")
    lower, upper = _python_range()
    matrix = wf["jobs"]["pytest"]["strategy"]["matrix"]
    assert wf["jobs"]["tests"]["strategy"]["matrix"]["python"] == matrix["python"]  # who gathers waits for those that ran
    owner, full = _owner_pr_matrix(matrix["python"])
    assert owner == [f"3.{lower}"]  # what is too new for it falls there, and no later than in the pull request
    versions = set(full)
    minors = {int(v.split(".")[1]) for v in versions}
    assert minors, "matrix has no Python versions"
    assert all(lower <= m < upper for m in minors), (versions, lower, upper)
    # Every supported minor version is tested.
    assert minors == set(range(lower, upper))


def test_pytest_drops_passing_tests_scratch_directories_by_default() -> None:
    # Runner flags can mask a missing default on a developer's machine.
    with (ROOT / "pyproject.toml").open("rb") as f:
        options = tomllib.load(f)["tool"]["pytest"]["ini_options"]
    assert options.get("tmp_path_retention_policy") == "failed"


def test_the_explorer_page_is_tested_and_compared_with_what_its_source_builds() -> None:
    page = _load("test.yml")["jobs"]["page"]
    folder = Path(page["defaults"]["run"]["working-directory"])
    runs = [step["run"] for step in page["steps"] if "run" in step][1:]
    assert [run.split(" --")[0] for run in runs[:3]] == ["npm ci", "npm test", "npm run build"]
    assert "git status --porcelain -- ../static" in runs[3] and "exit 1" in runs[3]
    root = WORKFLOWS.parents[1]
    assert (root / folder / "package-lock.json").is_file() and (root / folder.parent / "static" / "index.html").is_file()


@pytest.mark.parametrize(
    ("event", "changed", "built"),
    [
        ("pull_request", ["code_intel/db.py", "code_intel/explorer/drawing.py"], False),
        ("pull_request", ["code_intel/explorer/frontend/src/App.tsx"], True),
        ("pull_request", ["code_intel/explorer/frontend/package-lock.json"], True),
        ("pull_request", ["code_intel/explorer/static/index.html"], True),
        ("workflow_dispatch", [".github/workflows/test.yml"], True),
        ("workflow_dispatch", ["code_intel/db.py"], True),
        ("push", [], True),
    ],
)
def test_the_explorer_page_is_built_where_it_is_in_the_change(tmp_path: Path, event: str, changed: list[str], built: bool) -> None:
    """The job itself always runs and ends green: a release counts a run only when each job ended with "success"."""
    page = _load("test.yml")["jobs"]["page"]
    asks, *others = page["steps"][1:]
    assert "if" not in page and "if" not in asks
    assert {step["if"] for step in others} == {f"steps.{asks['id']}.outputs.changed"}

    def git(*args: str) -> None:
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
        subprocess.run(["git", *who, *args], cwd=work, check=True, capture_output=True)

    def commit(paths: list[str], text: str) -> None:
        for path in paths:
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text)
        git("add", "-A")
        git("commit", "-m", text)

    work = tmp_path / "work"
    work.mkdir()
    git("init", "-b", "main")
    folder = page["defaults"]["run"]["working-directory"]
    commit([f"{folder}/package-lock.json", "code_intel/explorer/static/index.html", ".github/workflows/test.yml"], "main")
    git("clone", "--bare", str(work), str(tmp_path / "origin.git"))
    git("remote", "add", "origin", (tmp_path / "origin.git").as_uri())
    if changed:
        commit(changed, "the change")

    said = tmp_path / "output"
    env = os.environ | {"GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(said)}
    subprocess.run(["bash", "-e", "-c", asks["run"]], cwd=work / folder, env=env, check=True, capture_output=True)
    assert said.read_text() == ("changed=yes\n" if built else "changed=\n")


def test_hosted_macos_runs_the_same_suite_separately() -> None:
    checks = _load("test.yml")
    linux, gather = checks["jobs"]["tests"], checks["jobs"]["pytest"]
    assert gather["strategy"]["matrix"]["os"] == ["ubuntu-latest"] and gather["runs-on"] == "${{ matrix.os }}"
    assert all(job["runs-on"] == "ubuntu-latest" for name, job in checks["jobs"].items() if name != "pytest")
    assert set(_triggers(checks)) == {"workflow_call", "pull_request", "workflow_dispatch"}

    mac = _load("test-macos.yml")
    triggers = _triggers(mac)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    [nightly] = triggers["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* \*", nightly["cron"])
    python = (ROOT / ".python-version").read_text().strip()
    assert python in _owner_pr_matrix(linux["strategy"]["matrix"]["python"])[1]
    divide, tests, proof = mac["jobs"]["divide"], mac["jobs"]["tests"], mac["jobs"]["pytest"]
    assert tests["runs-on"] == "macos-latest" and tests["timeout-minutes"] == linux["timeout-minutes"]
    assert tests["strategy"]["matrix"]["python"] == proof["strategy"]["matrix"]["python"] == [python]
    [graph_check] = [step for step in linux["steps"] if step.get("name") == "Same project, same graph"]
    assert graph_check["if"] == "matrix.python == '3.11' && matrix.part == '1'"
    assert graph_check["env"] == {"UV_NO_SYNC": "1"}
    assert graph_check["run"].endswith("python -m eval.one_project_one_graph")
    linux_steps = [step for step in linux["steps"] if step is not graph_check and step.get("name") != "Assign this owner's part"]
    assert tests["steps"] == linux_steps  # the same way to run and to report after assigning files
    assert tests["env"] == {"TEST_FILES": "${{ fromJSON(needs.divide.outputs.parts)[matrix.part] }}"}
    # the whole suite no longer fits into one Mac's time: each runs a part, and one job proves that every file ran, once
    parts = tests["strategy"]["matrix"]["part"]
    assert parts == [str(n) for n in range(1, len(parts) + 1)] and tests["needs"] == "divide"
    assert divide["steps"][-1]["run"].endswith(f"test_parts.py divide {len(parts)}")
    assert proof["needs"] == ["divide", "tests"] and proof["if"] == "always()"
    green, _, reports, once = proof["steps"]
    assert [green, reports] == [gather["steps"][0], gather["steps"][2]]
    assert once["run"] == gather["steps"][3]["run"].replace(' "$GATHER" "$PART_COUNT" ', f" gather {len(parts)} ")


def test_the_test_parts_fit_the_python_matrix_and_prove_each_file_ran_once() -> None:
    jobs = _load("test.yml")["jobs"]
    divide, tests, gather = jobs["divide"], jobs["tests"], jobs["pytest"]
    matrix = tests["strategy"]["matrix"]
    owner_parts, full_parts = _owner_pr_matrix(matrix["part"])
    owner_counts, full_counts = _owner_pr_matrix(matrix["count"])
    assert owner_parts == [str(n) for n in range(1, 11)] and owner_counts == ["10"]
    assert full_parts == [str(n) for n in range(1, 6)] and full_counts == ["5"]
    assert tests["name"].endswith("of ${{ matrix.count }})")
    [divide_step] = [step for step in divide["steps"] if step.get("id") == "divide"]
    matrix_gate = " ".join(matrix["count"].split()).removeprefix("${{ fromJSON(").split(" && '[", 1)[0]
    assert " ".join(divide["if"].split()) == "${{ !(" + matrix_gate + ") }}"
    assert "test_parts.py divide 5" in divide_step["run"]
    assert 'echo "count=5" >> "$GITHUB_OUTPUT"' in divide_step["run"]
    assert divide["outputs"]["count"] == "${{ steps.divide.outputs.count }}"
    assert tests["if"] == "${{ !cancelled() && (needs.divide.result == 'skipped' || needs.divide.result == 'success') }}"
    [owner] = [step for step in tests["steps"] if step.get("name") == "Assign this owner's part"]
    assert owner["if"] == "needs.divide.result == 'skipped'"
    assert owner["run"] == "python3 .github/scripts/test_parts.py owner-part ${{ matrix.count }} ${{ matrix.part }}"
    [gather_step] = [step for step in gather["steps"] if step.get("name") == "Every test file ran, once"]
    assert gather_step["env"] == {
        "PART_COUNT": "${{ needs.divide.result == 'skipped' && '10' || needs.divide.outputs.count }}",
        "GATHER": "${{ needs.divide.result == 'skipped' && 'gather-owner' || 'gather' }}",
    }
    assert 'test_parts.py "$GATHER" "$PART_COUNT" ' in gather_step["run"]
    scripts = {step["name"]: step["run"] for step in tests["steps"] if "run" in step and "name" in step}
    assert tests["env"] == {
        "TEST_FILES": "${{ needs.divide.result == 'success' && fromJSON(needs.divide.outputs.parts)[matrix.part] || '' }}"
    }
    assert scripts["Run tests"].endswith(" code_intel/tests") and scripts["What ran"].endswith(" $TEST_FILES")
    assert tests["needs"] == "divide" and tests["strategy"]["fail-fast"] is False
    # the check has the name that main's rules ask for; left out it would count as passed, so it always runs and asks for "success"
    assert gather["name"] == "pytest (${{ matrix.os }}, Python ${{ matrix.python }})"
    assert gather["needs"] == ["divide", "tests"] and gather["if"] == "always()"
    [green] = [step for step in gather["steps"] if step.get("name") == "Every part was green"]
    assert green["env"] == {"PARTS": "${{ needs.tests.result }}"} and "if" not in green
    for result, code in (("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1), ("", 1)):
        ran = subprocess.run(["bash", "-e", "-c", green["run"]], env={"PARTS": result}, capture_output=True, check=False)
        assert ran.returncode == code, result
    # "Re-run failed jobs" runs the red parts and this job again, not the green parts: without a token the download lists the newest attempt only
    # each attempt's report has a name of its own: of two with one name the action takes the one with the higher id, not the newer
    [left] = [step["with"] for step in tests["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert left["name"] == "part-${{ matrix.python }}-${{ matrix.part }}-${{ github.run_attempt }}" and left["path"].endswith(
        f"/{left['name']}.json"
    )
    [reports] = [step for step in gather["steps"] if step.get("uses", "").startswith("actions/download-artifact@")]
    assert reports["with"]["github-token"] == "${{ github.token }}" and gather["permissions"] == {"actions": "read", "contents": "read"}


@pytest.mark.parametrize("name", ["test.yml", "test-macos.yml"])
def test_test_workflow_is_read_only_and_uses_lock(name: str) -> None:
    wf = _load(name)
    assert wf["permissions"] == {"contents": "read"}
    runs = " ".join(s.get("run", "") for s in _steps(wf))
    assert "uv sync --locked" in runs
    assert "secrets." not in (WORKFLOWS / name).read_text()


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
    assert checkout.get("with", {}).get("fetch-depth") == 0, "the candidate comparison needs its parent commit"


def test_changelog_check_reads_all_open_pr_heads_and_propagates_lookup_failures() -> None:
    job = _load("test.yml")["jobs"]["lint"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}
    step = next(s for s in job["steps"] if "tools/changelog.py" in s.get("run", ""))
    assert step["if"] == "github.event_name == 'pull_request'"
    assert step["shell"] == "bash"  # Actions enables pipefail for an explicit bash shell.
    assert "gh api --paginate" in step["run"] and ".[].head.sha" in step["run"]
    assert "python3 tools/changelog.py --pull-request" in step["run"]


def test_only_the_three_structural_checks_move_to_the_candidate() -> None:
    workflow = _load("test.yml")
    jobs = workflow["jobs"]
    guards = {job["name"]: job["if"] for job in jobs.values() if job.get("if") == "github.event_name != 'pull_request'"}
    assert set(guards) == {"dogfood (code-intel on itself)", "fresh pip install + structural build", "Docs facts and strict site"}
    assert _triggers(workflow)["workflow_dispatch"]["inputs"]["base_sha"]["type"] == "string"
    assert _triggers(_load("docs.yml")) == {"workflow_dispatch": None}
    artifact = jobs["docs"]["steps"][-1]["with"]
    assert artifact["name"] == "docs-site-${{ github.sha }}-${{ github.run_attempt }}"
    assert artifact["if-no-files-found"] == "error"
    assert _triggers(workflow)["workflow_call"]["outputs"]["docs_attempt"]["value"] == "${{ jobs.docs.outputs.run_attempt }}"


# Every workflow and composite action, as GitHub reads them. GitHub substitutes `${{ ... }}` in a run script before the
# shell sees it, comment lines included, and refuses to load a file whose expression is empty or unclosed: the whole
# workflow or action then fails at load time ("An expression was expected"), on every run, with no step output.
GITHUB_YAML = sorted(p for ext in ("yml", "yaml") for p in (ROOT / ".github").rglob(f"*.{ext}"))
_COMMENTED_EXPR = re.compile(r"(?:^|\s)#\s.*\$\{\{")
_EXPR = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# An unknown name in an expression also stops the file from loading ("Unrecognized named-value"). GitHub matches
# names without regard to case. A composite action has no `secrets` context: a workflow passes secrets in as inputs.
CONTEXTS = frozenset({"github", "env", "vars", "job", "jobs", "steps", "runner", "secrets", "strategy", "matrix", "needs", "inputs"})
FUNCTIONS = frozenset(
    {"contains", "startswith", "endswith", "format", "join", "tojson", "fromjson", "hashfiles", "success", "always", "cancelled", "failure"}
)
LITERALS = frozenset({"true", "false", "null"})
NOT_IN_COMPOSITE = frozenset({"secrets"})
_STRING = re.compile(r"'(?:[^']|'')*'")
_NAME = re.compile(r"(?<![\w.\-])([A-Za-z_][\w-]*)(\s*\()?")


def named_values(expr: str) -> list[tuple[str, bool]]:
    """The names an expression's text starts a lookup or a call with, lower-cased: ``(name, is_call)``.

    String literals are dropped first, and a name after a ``.`` is a property, not a lookup.
    """
    return [(m[1].lower(), bool(m[2])) for m in _NAME.finditer(_STRING.sub("''", expr))]


def expression_problems(text: str, *, composite: bool = False) -> list[str]:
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
    allowed = (CONTEXTS - NOT_IN_COMPOSITE if composite else CONTEXTS) | LITERALS
    return problems + [p for expr in exprs for p in unknown_names(expr, allowed)]


def unknown_names(expr: str, allowed: frozenset[str]) -> list[str]:
    """A problem for each lookup outside ``allowed`` and each call to a function GitHub does not have."""
    return [
        f"unknown name '{name}' in ${{{{ {expr.strip()} }}}}"
        for name, call in named_values(expr)
        if name not in (FUNCTIONS if call else allowed)
    ]


def is_composite(text: str) -> bool:
    """A composite action's metadata file (``runs.using: composite``)."""
    doc = yaml.safe_load(text)
    return isinstance(doc, dict) and isinstance(doc.get("runs"), dict) and doc["runs"].get("using") == "composite"


def test_github_yaml_files_are_found() -> None:
    names = {p.relative_to(ROOT).as_posix() for p in GITHUB_YAML}
    assert {".github/workflows/test.yml", ".github/actions/code-intel-pr/action.yml"} <= names, names


@pytest.mark.parametrize("path", GITHUB_YAML, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_every_expression_loads(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    problems = expression_problems(text, composite=is_composite(text))
    assert not problems, (
        f"{path.relative_to(ROOT)}: {problems}. GitHub would not load this file. In a comment, name the expression in "
        "words ('an inline expression'); give a composite action its secrets as inputs."
    )


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("run: |\n  # Through env, not ${{ }} in the script\n  echo hi\n", 2),  # the bug that stopped every PR report
        ("run: |\n  # pass it as ${{ inputs.x }}, not inline\n", 1),
        ("# top-level YAML comment with ${{ github.sha }}\non: push\n", 1),
        ("run: echo ${{  }}\n", 1),
        ("run: echo ${{ inputs.x\n", 1),
        ('run: echo "PR #${{ github.event.number }}" ${{ inputs.a }}\nkey: x-${{ runner.os }}  # cached per OS\n', 0),
        ("run: echo ${{ input.base }}\n", 1),  # a typo for inputs: "Unrecognized named-value: 'input'"
        ("if: ${{ !cancelled() && contains(github.event.pull_request.labels.*.name, 'docs') }}\n", 0),
        ("run: echo ${{ format('{0} secrets(1)', steps.build-it.outputs.sha-1) }} ${{ 1 == 1 && true || null }}\n", 0),
        ("run: echo ${{ toJson(github) }} ${{ GitHub.SHA }}\n", 0),  # names match without regard to case
        ("run: echo ${{ fromJSON(env.X).y }} ${{ toYaml(env.X) }}\n", 1),  # no such function
    ],
)
def test_expression_problems_are_caught(text: str, found: int) -> None:
    assert len(expression_problems(text)) == found, expression_problems(text)


def test_a_composite_action_cannot_read_secrets() -> None:
    """GitHub refuses to load a composite action that reads `secrets` ("Unrecognized named-value: 'secrets'");
    a workflow may, and passes them to the action as inputs."""
    step = "runs:\n  using: composite\n  steps:\n    - run: echo ${{ secrets.TOKEN }}\n      shell: bash\n"
    assert is_composite(step) and not is_composite("on: push\njobs: {}\n")
    assert expression_problems(step, composite=True) == ["unknown name 'secrets' in ${{ secrets.TOKEN }}"]
    assert expression_problems(step) == []


_GH_TOKEN = re.compile(r"\s*(?:(?P<str>'(?:[^']|'')*')|(?P<op>==|!=|&&|\|\||!)|(?P<name>[A-Za-z_][\w.\-]*))")


def gh_eval(expr: str, ctx: dict[str, str]) -> object:
    """A GitHub Actions expression of context names, 'strings', ==, !=, !, && and ||, evaluated as GitHub does.

    Strings compare without regard to case, and && / || return one of their operands, so `a && b || c` picks b or c.
    Enough for test.yml's concurrency keys; anything else it cannot read raises ValueError rather than guessing.
    """
    tokens, pos = [], 0
    while expr[pos:].strip():
        m = _GH_TOKEN.match(expr, pos)
        kind = m.lastgroup if m else None
        if m is None or kind is None:
            raise ValueError(f"cannot read {expr[pos:]!r}")
        tokens.append((kind, m[kind]))
        pos = m.end()
    value, rest = _gh_or(tokens, ctx)
    if rest:
        raise ValueError(f"cannot read {rest!r}")
    return value


def _gh_truthy(value: object) -> bool:
    return value not in (None, False, "", 0)


def _gh_or(tokens: list, ctx: dict[str, str]) -> tuple[object, list]:
    value, tokens = _gh_and(tokens, ctx)
    while tokens[:1] == [("op", "||")]:
        right, tokens = _gh_and(tokens[1:], ctx)
        value = value if _gh_truthy(value) else right
    return value, tokens


def _gh_and(tokens: list, ctx: dict[str, str]) -> tuple[object, list]:
    value, tokens = _gh_compare(tokens, ctx)
    while tokens[:1] == [("op", "&&")]:
        right, tokens = _gh_compare(tokens[1:], ctx)
        value = right if _gh_truthy(value) else value
    return value, tokens


def _gh_compare(tokens: list, ctx: dict[str, str]) -> tuple[object, list]:
    left, tokens = _gh_atom(tokens, ctx)
    if tokens[:1] in ([("op", "==")], [("op", "!=")]):
        right, rest = _gh_atom(tokens[1:], ctx)
        same = str(left).lower() == str(right).lower()
        return same if tokens[0][1] == "==" else not same, rest
    return left, tokens


def _gh_atom(tokens: list, ctx: dict[str, str]) -> tuple[object, list]:
    if not tokens:
        raise ValueError("an operand is missing")
    kind, text = tokens[0]
    if (kind, text) == ("op", "!"):
        value, rest = _gh_atom(tokens[1:], ctx)
        return not _gh_truthy(value), rest
    if kind == "str":
        return text[1:-1].replace("''", "'"), tokens[1:]
    if kind == "name":
        return {"true": True, "false": False, "null": None}.get(text, ctx.get(text)), tokens[1:]
    raise ValueError(f"an operand is missing before {text!r}")


def concurrency(event: str, ref: str, sha: str) -> tuple[str, bool]:
    """test.yml's concurrency group and whether it cancels the run in progress, for one run, as GitHub works them out."""
    conc = _load("test.yml")["concurrency"]
    ctx = {"github.event_name": event, "github.ref": ref, "github.sha": sha}
    group = _EXPR.sub(lambda m: str(gh_eval(m[1], ctx)), conc["group"])
    cancel = conc["cancel-in-progress"]
    if isinstance(cancel, str):
        match = _EXPR.fullmatch(cancel.strip())
        cancel = gh_eval(match[1], ctx) if match else cancel
    return group, cancel is True


def test_a_run_on_main_is_never_cancelled_and_a_pull_request_keeps_only_its_newest_run() -> None:
    # Merges land on main every few minutes, and each needs a complete run: keyed by ref with cancelling on, the next
    # merge cancelled the run before it, 10 times in a row.
    first, second = (concurrency("push", "refs/heads/main", sha) for sha in ("a" * 40, "b" * 40))
    assert first[0] != second[0] and not first[1] and not second[1]
    assert not concurrency("workflow_dispatch", "refs/heads/main", "a" * 40)[1]
    one, two = (concurrency("pull_request", "refs/pull/7/merge", sha) for sha in ("c" * 40, "d" * 40))
    assert one == two and one[1]  # one group per pull request: its next push replaces the run before it
    assert concurrency("pull_request", "refs/pull/8/merge", "c" * 40)[0] != one[0]


def test_gh_eval_reads_expressions_as_github_does() -> None:
    ctx = {"github.event_name": "Push", "github.ref": "r", "github.sha": "s"}
    assert gh_eval("github.event_name == 'push'", ctx) is True  # without regard to case
    assert gh_eval(" github.event_name == 'pull_request' && github.ref || github.sha ", ctx) == "s"
    assert gh_eval("github.ref && github.sha", ctx) == "s" and gh_eval("'' || github.ref", ctx) == "r"
    assert gh_eval("github.missing != 'x'", ctx) is True and gh_eval("!github.missing", ctx) is True
    assert gh_eval("'it''s'", ctx) == "it's" and gh_eval("false || null", ctx) is None
    for broken in ("github.ref (", "github.ref ==", "&& github.ref"):
        with pytest.raises(ValueError):
            gh_eval(broken, ctx)


def _rerun_script():
    import importlib.util

    spec = importlib.util.spec_from_file_location("tests_on_main", ROOT / ".github" / "scripts" / "tests_on_main.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# What GitHub's jobs API says of a job no runner picked up (no runner name, no step), one that ran green, one that ran red.
NO_RUNNER = {"name": "pytest (macos-latest, Python 3.12)", "conclusion": "cancelled", "runner_name": "", "steps": []}
GREEN = {"name": "lint", "conclusion": "success", "runner_name": "GitHub Actions 7", "steps": [{"name": "ruff", "conclusion": "success"}]}
RAN_RED = {"name": "pytest (macos-latest, Python 3.12)", "conclusion": "failure", "runner_name": "GitHub Actions 9",
           "steps": [{"name": "Tests", "conclusion": "failure"}]}  # fmt: skip


def test_a_run_whose_failed_jobs_never_got_a_runner_is_re_run() -> None:
    rerun, why = _rerun_script().decide([GREEN, NO_RUNNER])
    assert rerun and "never got a runner" in why


@pytest.mark.parametrize(
    "jobs",
    [[GREEN, RAN_RED], [NO_RUNNER, RAN_RED], [GREEN], [{**NO_RUNNER, "runner_name": "GitHub Actions 3"}]],
    ids=["a job ran and failed", "one never got a runner, another ran and failed", "nothing failed", "a runner, no step"],
)
def test_a_real_failure_or_no_failure_is_never_re_run(jobs: list) -> None:
    rerun, _ = _rerun_script().decide(jobs)
    assert not rerun


def test_a_job_that_only_repeats_the_red_of_another_does_not_keep_the_run_from_being_re_run() -> None:
    # A part of the tests without a runner makes the job that waits for all parts red as well, and that one did have a runner.
    mod = _rerun_script()
    steps = [step.get("name", "") for step in _load("test.yml")["jobs"]["pytest"]["steps"]]
    assert steps[0] == mod.OTHERS  # before anything of its own can fail

    def waits(*red: str) -> dict:
        said = [{"name": name, "conclusion": "failure" if name in red else "success"} for name in ("Set up job", *steps)]
        return {"name": "pytest", "conclusion": "failure", "runner_name": "GitHub Actions 5", "steps": said}

    assert mod.decide([GREEN, NO_RUNNER, waits(mod.OTHERS)])[0]
    assert mod.decide([GREEN, NO_RUNNER, waits(mod.OTHERS, "Every test file ran, once")])[0]  # and so its report is missing
    assert not mod.decide([GREEN, RAN_RED, waits(mod.OTHERS)])[0]  # a part ran and failed
    assert not mod.decide([GREEN, NO_RUNNER, waits("Every test file ran, once")])[0]  # a fault of its own
    assert not mod.decide([GREEN, waits(mod.OTHERS)])[0]  # nobody was without a runner


def test_the_re_run_is_asked_only_when_decided() -> None:
    calls: list[tuple[str, str]] = []

    def fetch_with(jobs: list):
        def fetch(method: str, path: str):
            calls.append((method, path))
            return {"total_count": len(jobs), "jobs": jobs} if method == "GET" else None

        return fetch

    mod = _rerun_script()
    mod.run(fetch_with([GREEN, NO_RUNNER]), "o/r", "42")
    assert calls[-1] == ("POST", "/repos/o/r/actions/runs/42/rerun-failed-jobs")
    calls.clear()
    mod.run(fetch_with([GREEN, RAN_RED]), "o/r", "42")
    assert [m for m, _ in calls] == ["GET"]  # a real failure: nothing re-run, the run stays failed


def test_main_uses_the_full_suite_unless_the_same_commit_passed() -> None:
    wf = _load("test-main.yml")
    assert _triggers(wf) == {"push": {"branches": ["main"]}}
    proof = wf["jobs"]["proof"]
    assert proof["permissions"] == {"actions": "read", "contents": "read"}
    assert proof["outputs"] == {
        "tested": "${{ steps.check.outputs.tested }}",
        "run_id": "${{ steps.check.outputs.run_id }}",
        "run_attempt": "${{ steps.check.outputs.run_attempt }}",
    }
    _, check, setup, warm = proof["steps"]
    assert check["id"] == "check"
    assert check["run"] == "python3 .github/scripts/tests_on_main.py proof"
    assert setup["uses"] == "astral-sh/setup-uv@v6" and setup["with"]["enable-cache"] is True
    assert setup["if"] == "steps.check.outputs.tested == 'yes'"
    assert warm["run"] == "uv sync --locked --extra dev"
    assert warm["if"] == "steps.check.outputs.tested == 'yes' && steps.uv.outcome == 'success'"
    full = wf["jobs"]["full"]
    assert full["needs"] == "proof" and full["if"] == "needs.proof.outputs.tested != 'yes'"
    assert full["uses"] == "./.github/workflows/test.yml"
    # A called workflow gets no more than its caller has, and GitHub refuses the whole run where a job of it asks for more.
    asked = {scope for job in _load("test.yml")["jobs"].values() for scope in job.get("permissions", {})}
    assert asked <= full["permissions"].keys()

    deploy = wf["jobs"]["deploy-docs"]
    assert deploy["needs"] == ["proof", "full"]
    assert deploy["concurrency"] == {"group": "code-intel-docs-deploy", "queue": "max"}
    assert "needs.full.result == 'success'" in deploy["if"]
    assert "needs.proof.outputs.tested == 'yes'" in deploy["if"]
    _, download, upload, publish = deploy["steps"]
    assert (
        download["with"]["name"] == "docs-site-${{ github.sha }}-${{ needs.proof.outputs.run_attempt || needs.full.outputs.docs_attempt }}"
    )
    assert download["with"]["run-id"] == "${{ needs.proof.outputs.run_id || github.run_id }}"
    assert all(step["if"] == "steps.main.outputs.current == 'yes'" for step in (download, upload, publish))


def test_main_rejects_an_earlier_success_or_an_incomplete_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _rerun_script()
    sha = "a" * 40
    good = {"id": 8, "head_sha": sha, "event": "workflow_dispatch", "status": "completed", "conclusion": "success", "run_attempt": 2}
    job = {
        "name": "Docs facts and strict site",
        "run_id": 8,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 2,
    }
    runs, jobs = [good], [job]
    unavailable = False
    missing = 0

    def fetch(method: str, path: str):
        assert method == "GET"
        if unavailable:
            raise TimeoutError
        if path.startswith("/repos/o/r/actions/workflows/test.yml/runs?"):
            assert f"head_sha={sha}" in path and "event=workflow_dispatch" in path
            return {"total_count": len(runs), "workflow_runs": runs}
        assert path.startswith("/repos/o/r/actions/runs/8/jobs?")
        return {"total_count": len(jobs) + missing, "jobs": jobs}

    def reused() -> bool:
        output = tmp_path / "output"
        output.write_text("")
        monkeypatch.setattr(sys, "argv", ["tests_on_main.py", "proof"])
        monkeypatch.setattr(mod, "_fetch", lambda _: fetch)
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        monkeypatch.setenv("GITHUB_SHA", sha)
        monkeypatch.setenv("REPO", "o/r")
        monkeypatch.setenv("GH_TOKEN", "")
        assert mod.main() == 0
        return output.read_text() == "tested=yes\nrun_id=8\nrun_attempt=2\n"

    assert reused()
    for bad in ({"head_sha": "b" * 40}, {"event": "pull_request"}, {"status": "queued"}, {"conclusion": "failure"}):
        runs = [{**good, **bad}, {**good, "id": 7}]
        assert not reused()
    runs = [good]
    for change in ({"run_id": 7}, {"run_attempt": 1}, {"head_sha": "b" * 40}, {"conclusion": "skipped"}):
        jobs = [{**job, **change}]
        assert not reused()
    jobs = []
    assert not reused()
    jobs = [{**job, "name": "an unrelated green job"}]
    assert not reused()
    jobs = [job, job]
    assert not reused()
    jobs = [job]
    missing = 1
    assert not reused()
    runs = []
    assert not reused()
    unavailable = True
    assert not reused()


def test_the_re_run_workflow_acts_only_on_failed_tests_runs_on_main() -> None:
    wf = _load("rerun-unacquired.yml")
    trigger = _triggers(wf)["workflow_run"]
    assert trigger["workflows"] == [_load("test-main.yml")["name"]] and trigger["types"] == ["completed"]
    assert wf["permissions"] == {"actions": "write", "contents": "read"}
    condition = wf["jobs"]["rerun"]["if"]
    for part in ("conclusion == 'failure'", "event == 'push'", "head_branch == 'main'", "run_attempt < 3"):
        assert part in condition, part
    assert "secrets." not in (WORKFLOWS / "rerun-unacquired.yml").read_text()
