"""No file of the repository under review takes the place of a module that code-intel or its Action starts Python with."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from code_intel.review import graph_tools, snapshot

ACTION = Path(__file__).resolve().parents[2] / ".github/actions/code-intel-pr/action.yml"


def _calls_of_the_action() -> list[str]:
    scripts = [step.get("run", "") for step in yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]]
    return [call for script in scripts for call in re.findall(r"\bpython3?\s+(-.*)", script)]


def test_the_action_starts_python_without_the_folder_of_the_pull_request():
    calls = _calls_of_the_action()
    assert calls and all(call.startswith("-P ") for call in calls), calls


@pytest.fixture
def repo(git_repo, monkeypatch):
    """The folder a review runs in, whose json.py says that it ran."""
    repo = git_repo("shop")
    repo.write("json.py", "raise SystemExit('a file of the repository ran')\n")
    repo.commit("a json.py")
    monkeypatch.chdir(repo.path)
    return repo


def test_the_worker_that_builds_one_side_is_code_intels_own(repo):
    with snapshot.SnapshotBuilder(repo.path) as builder:
        _sha, proc, _work = builder._start_side(repo.git("rev-parse", "HEAD").strip())
        said = proc.communicate(timeout=120)[1].decode(errors="replace")
    assert proc.returncode == 0, said


def test_the_relay_that_codex_starts_is_code_intels_own(repo, monkeypatch):
    tools = object.__new__(graph_tools.GraphTools)
    tools.folder, tools.offered = repo.path, [*graph_tools.TOOLS]
    said = dict(line.split("=", 1) for line in tools.overrides(1))
    command, args = (json.loads(said[f"mcp_servers.{graph_tools.SERVER}.{key}"]) for key in ("command", "args"))
    monkeypatch.setenv("PYTHONPATH", str(Path(graph_tools.__file__).resolve().parents[2]))  # as the overrides set it
    res = subprocess.run([command, *args[: args.index("relay")], "--help"], capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stderr
