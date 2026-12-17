"""The dead-code oracle harness runs on the Mac and on the Linux worker: long runs go to background priority on both,
and on the worker every code-intel checkout can share one environment."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.dead import fixtures, tools


def test_background_uses_taskpolicy_where_it_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: f"/usr/sbin/{name}")
    assert fixtures.background(["python", "x.py"]) == ["taskpolicy", "-c", "background", "python", "x.py"]


def test_background_falls_back_to_nice_without_taskpolicy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: None)
    assert fixtures.background(["python", "x.py"]) == ["nice", "-n", "10", "python", "x.py"]


def test_a_checkout_runs_in_its_own_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEAD_EVAL_PYTHON", raising=False)
    cmd, _ = tools.checkout_command(Path("/w/lane"), ["code-intel", "build", "--repo", "r"])
    assert cmd == ["uv", "run", "-q", "--project", "/w/lane", "--python", "3.12", "code-intel", "build", "--repo", "r"]


def test_a_shared_interpreter_runs_the_checkout_from_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEAD_EVAL_PYTHON", "/venvs/lock-1/bin/python")
    monkeypatch.setenv("PYTHONPATH", "/w/harness")
    cmd, env = tools.checkout_command(Path("/w/old"), ["code-intel", "build", "--db", "g.db"])
    assert cmd == ["/venvs/lock-1/bin/python", "-m", "code_intel.cli", "build", "--db", "g.db"]
    assert env["PYTHONPATH"].split(":") == ["/w/old", "/w/harness"]
    cmd, _ = tools.checkout_command(Path("/w/old"), ["python", "extract.py", "g.db"])
    assert cmd == ["/venvs/lock-1/bin/python", "extract.py", "g.db"]
