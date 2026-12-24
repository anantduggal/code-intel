"""The guard that fails a test which changes the Python environment the tests run in (conftest._environment_untouched).

On CI a test started a harness that re-synced the repository's .venv for Python 3.12 under the 3.11 and 3.13 jobs:
modules vanished mid-run and 482 tests failed far from the cause. These tests run the guard's two parts on a fake
environment in a temporary folder; the real one is never touched.
"""

from __future__ import annotations

import sys
import sysconfig
from pathlib import Path

import pytest

from code_intel.tests import conftest


@pytest.fixture
def venv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake virtual environment the guard reads in place of the real one."""
    prefix = tmp_path / "venv"
    site = prefix / "lib" / "python3.11" / "site-packages"
    (site / "pyarrow-21.0.0.dist-info").mkdir(parents=True)
    (site / "httpcore-1.0.9.dist-info").mkdir()
    (prefix / "bin").mkdir()
    (prefix / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.11.18\n")
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setattr(sysconfig, "get_paths", lambda *a, **k: {"purelib": str(site)})
    return prefix


def test_the_state_changes_with_each_way_a_sync_changes_an_environment(venv: Path) -> None:
    start = conftest._environment_state()
    assert start is not None and "pyarrow-21.0.0.dist-info" in start[2]
    (venv / ".agent-ab-uv-lock.sha1").write_text("x\n")  # a harness's stamp written into the environment
    assert conftest._environment_state() != start
    (venv / ".agent-ab-uv-lock.sha1").unlink()
    assert conftest._environment_state() == start
    (venv / "lib" / "python3.11" / "site-packages" / "pyarrow-21.0.0.dist-info").rmdir()  # a package removed
    assert conftest._environment_state() != start


def test_a_rebuild_for_another_python_reads_differently(venv: Path) -> None:
    start = conftest._environment_state()
    for p in sorted((venv / "lib").rglob("*"), reverse=True):  # the 3.11 site-packages is gone
        p.rmdir()
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.12.13\n")
    state = conftest._environment_state()
    assert state is not None and state != start and state[2] == frozenset()


def test_the_test_that_changed_the_environment_fails_by_name_once(venv: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_ENVIRONMENT", {"start": conftest._environment_state(), "reported": False})
    assert conftest._changed_environment("tests/test_a.py::test_quiet") is None
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\nversion_info = 3.12.13\n")
    message = conftest._changed_environment("tests/test_b.py::test_resync")
    assert message is not None and message.startswith("tests/test_b.py::test_resync ran while the Python environment")
    assert "its interpreter record (pyvenv.cfg)" in message
    assert conftest._changed_environment("tests/test_c.py::test_later") is None  # once: later tests fail on imports


def test_outside_a_virtual_environment_there_is_nothing_to_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    assert conftest._environment_state() is None


def test_the_report_says_what_changed(venv: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(conftest, "_ENVIRONMENT", {"start": conftest._environment_state(), "reported": False})
    (venv / ".agent-ab-uv-lock.sha1").write_text("x\n")
    (venv / "lib" / "python3.11" / "site-packages" / "httpcore-1.0.9.dist-info").rmdir()
    message = conftest._changed_environment("t::x") or ""
    assert "added at its top level ['.agent-ab-uv-lock.sha1']" in message
    assert "packages removed ['httpcore-1.0.9.dist-info']" in message


_GIVEN: list[Path] = []


@pytest.mark.parametrize("case", ["first", "second"])
def test_a_test_is_not_given_the_folder_of_the_one_before(tmp_path: Path, case: str) -> None:
    assert tmp_path not in _GIVEN and tmp_path.is_dir()
    _GIVEN.append(tmp_path)
