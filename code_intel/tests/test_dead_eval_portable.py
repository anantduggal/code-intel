"""The dead-code oracle harness runs on the Mac and on the Linux worker: long runs go to background priority on both,
and on the worker every code-intel checkout can share one environment."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.tests.hermetic_git import GIT_SETTINGS
from eval.dead import fixtures, tools

pytestmark = pytest.mark.measuring


def test_background_uses_taskpolicy_where_it_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: f"/usr/sbin/{name}")
    assert fixtures.background(["python", "x.py"]) == ["taskpolicy", "-c", "background", "python", "x.py"]


def test_background_falls_back_to_nice_without_taskpolicy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: None)
    assert fixtures.background(["python", "x.py"]) == ["nice", "-n", "10", "python", "x.py"]


def test_a_checkout_runs_in_its_own_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEAD_EVAL_PYTHON", raising=False)
    cmd, _ = tools.checkout_command(Path("/w/tree"), ["code-intel", "build", "--repo", "r"])
    assert cmd == ["uv", "run", "-q", "--project", "/w/tree", "--python", "3.12", "code-intel", "build", "--repo", "r"]


def test_a_shared_interpreter_runs_the_checkout_from_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEAD_EVAL_PYTHON", "/venvs/lock-1/bin/python")
    monkeypatch.setenv("PYTHONPATH", "/w/harness")
    cmd, env = tools.checkout_command(Path("/w/old"), ["code-intel", "build", "--db", "g.db"])
    assert cmd == ["/venvs/lock-1/bin/python", "-m", "code_intel.cli", "build", "--db", "g.db"]
    assert env["PYTHONPATH"].split(":") == ["/w/old", "/w/harness"]
    cmd, _ = tools.checkout_command(Path("/w/old"), ["python", "extract.py", "g.db"])
    assert cmd == ["/venvs/lock-1/bin/python", "extract.py", "g.db"]


def test_a_build_and_the_extractor_agree_on_where_the_graph_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # `code-intel build --db <state>/graph.db` publishes the database under <state>/graphs/<revision>/; the extractor
    # must read that one: a read-only open of the bare path finds no database, and every benchmark run errored
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def used():\n    return 1\n\n\ndef unused():\n    return 2\n\n\nused()\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"]):
        subprocess.run(["git", *args], cwd=repo, check=True, env=env)
    monkeypatch.setenv("DEAD_EVAL_PYTHON", sys.executable)
    monkeypatch.setattr(tools, "background", list)  # on a busy Mac a build at background priority gets no CPU for minutes
    db = tmp_path / "state" / "graph.db"
    tools.build_code_intel("code-intel", repo, db, timeout=300)
    rows = {r["name"]: r["status"] for r in tools.extract_code_intel("code-intel", db) if r.get("kind") == "Function"}
    assert rows == {"used": "alive", "unused": "dead"}
