"""The Action's opt-in `docs: commit-pr` mode: regenerated docs go to their own branch and one pull request.

The step's shell script is run as written in action.yml (every input reaches it through env), against a local bare
"origin" and a stub `gh`, so the git and pull-request logic is tested, not a copy of it.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from code_intel.tests.graph_fixture import write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / ".github" / "actions" / "code-intel-pr" / "action.yml"
STEP_NAME = "docs = commit-pr"
_GIT = {
    "GIT_AUTHOR_NAME": "Dana Shop",
    "GIT_AUTHOR_EMAIL": "dana@example.com",
    "GIT_COMMITTER_NAME": "Dana Shop",
    "GIT_COMMITTER_EMAIL": "dana@example.com",
    "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def _step() -> dict:
    (step,) = [s for s in _action()["runs"]["steps"] if STEP_NAME in (s.get("name") or "")]
    return step


def test_the_docs_step_is_opt_in_and_pushes_only_its_own_branch() -> None:
    action, step = _action(), _step()
    assert action["inputs"]["docs"]["default"] == "off"
    cond = " ".join(step["if"].split())
    assert "inputs.docs == 'commit-pr'" in cond and "github.event_name == 'push'" in cond
    assert "github.event.repository.default_branch" in cond  # a push to the default branch, never a pull request
    run = step["run"]
    pushes = [line.strip() for line in run.splitlines() if "git push" in line]
    assert pushes == ['git push --force origin "$DOCS_BRANCH"']
    assert run.index("--check") < run.index("git commit") < run.index("git push")
    assert 'git add -- "$DOCS_DIR"' in run and "git add -A" not in run and "git add ." not in run
    assert set(step["env"]) == {"GH_TOKEN", "DB", "DOCS_DIR", "DOCS_BRANCH", "DEFAULT_BRANCH"}
    assert "${{" not in run  # inputs only through env: nothing a workflow passes is pasted into the script


def test_this_repository_never_turns_it_on() -> None:
    """Here the docs site is rebuilt from the code on every push (docs.yml); a docs pull request per merge would only
    duplicate it. The mode exists for repositories that keep docs/code-intel/ in their tree."""
    for wf in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for job in (yaml.safe_load(wf.read_text(encoding="utf-8")).get("jobs") or {}).values():
            for s in job.get("steps") or []:
                if "code-intel-pr" in str(s.get("uses", "")):
                    assert (s.get("with") or {}).get("docs", "off") == "off", wf.name


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env={**os.environ, **_GIT}).stdout.strip()


def _bin(tmp: Path) -> Path:
    """`code-intel` (this interpreter) and a `gh` that records its calls; `pr list` answers from a file."""
    b = tmp / "bin"
    b.mkdir()
    (b / "code-intel").write_text(f'#!/bin/sh\nexec "{sys.executable}" -m code_intel.cli "$@"\n')
    (b / "gh").write_text('#!/bin/sh\necho "$@" >> "$GH_LOG"\nif [ "$1 $2" = "pr list" ]; then cat "$GH_OPEN_PRS" 2>/dev/null; fi\n')
    for f in b.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return b


def _run_step(repo: Path, tmp: Path, bindir: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        **_GIT,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "GH_TOKEN": "t0ken",
        "DB": ".code-intel/graph.db",
        "DOCS_DIR": "docs/code-intel",
        "DOCS_BRANCH": "code-intel/docs",
        "DEFAULT_BRANCH": "main",
        "GITHUB_SHA": _git(repo, "rev-parse", "HEAD"),
        "GH_LOG": str(tmp / "gh.log"),
        "GH_OPEN_PRS": str(tmp / "open-prs"),
    }
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _step()["run"]], cwd=repo, env=env, capture_output=True, text=True, timeout=300, check=False
    )


def _build(repo: Path) -> None:
    from click.testing import CliRunner

    from code_intel.cli import cli

    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(repo / ".code-intel" / "graph.db")])
    assert res.exit_code == 0, res.output


@pytest.fixture()
def shop(tmp_path: Path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env={**os.environ, **_GIT})
    repo = write_repo(
        tmp_path / "shop",
        {
            ".gitignore": ".code-intel/\n",
            "shop/__init__.py": '"""A tiny shop."""\n',
            "shop/cart.py": "def total(items):\n    return sum(items)\n\n\ndef checkout(items):\n    return total(items)\n",
        },
    )
    _git(repo, "commit", "-q", "-m", "shop")
    _git(repo, "branch", "-M", "main")
    _git(repo, "remote", "add", "origin", str(origin))  # a local bare repository inside tmp_path
    _git(repo, "push", "-q", "origin", "main")
    _build(repo)
    return repo, origin


def test_docs_go_to_their_own_branch_and_one_pull_request_and_merging_them_starts_no_other(shop, tmp_path):
    repo, origin = shop
    bindir = _bin(tmp_path)
    main_sha = _git(repo, "rev-parse", "HEAD")

    first = _run_step(repo, tmp_path, bindir)
    assert first.returncode == 0, first.stdout + first.stderr
    branch_sha = _git(origin, "rev-parse", "code-intel/docs")
    assert _git(origin, "rev-parse", "main") == main_sha  # the default branch is untouched
    assert _git(origin, "rev-parse", "code-intel/docs^") == main_sha  # one commit on top of it
    changed = _git(origin, "diff", "--name-only", "main", "code-intel/docs").splitlines()
    assert changed and all(p.startswith("docs/code-intel/") for p in changed)
    calls = (tmp_path / "gh.log").read_text().splitlines()
    assert any(c.startswith("pr create --head code-intel/docs --base main") for c in calls)

    # The docs pull request is merged (a fast-forward, a day later); the Action runs again on that push.
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "code-intel/docs")
    _build(repo)
    (tmp_path / "gh.log").unlink()
    again = _run_step(repo, tmp_path, bindir)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "is up to date" in again.stdout  # no page depends on the merge commit itself: no loop
    assert not (tmp_path / "gh.log").exists() and _git(origin, "rev-parse", "code-intel/docs") == branch_sha


def test_a_later_change_updates_the_same_pull_request(shop, tmp_path):
    repo, origin = shop
    bindir = _bin(tmp_path)
    assert _run_step(repo, tmp_path, bindir).returncode == 0
    (tmp_path / "open-prs").write_text("12\n")  # the docs pull request from that run is open

    _git(repo, "switch", "-q", "main")
    (repo / "shop" / "cart.py").write_text((repo / "shop" / "cart.py").read_text() + "\n\ndef refund(x):\n    return -x\n")
    _git(repo, "commit", "-q", "-am", "refunds")
    _build(repo)
    (tmp_path / "gh.log").unlink()
    res = _run_step(repo, tmp_path, bindir)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _git(origin, "rev-parse", "code-intel/docs^") == _git(repo, "rev-parse", "main")  # rebuilt on the new main
    calls = (tmp_path / "gh.log").read_text().splitlines()
    assert [c.split()[:2] for c in calls] == [["pr", "list"]]  # found the open one: no second pull request
