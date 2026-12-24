"""The deletion oracle calls a symbol dead only when the tests it selected really ran: a selection that errors at
collection in the baseline run too (a missing dependency), an empty selection, skips only, or a crash prove nothing,
so the verdict is "unsure", not "dead"."""

from __future__ import annotations

import pytest

from eval.dead.deletion import ran_no_tests

pytestmark = pytest.mark.measuring


@pytest.mark.parametrize(
    "tail",
    [
        "12 passed in 0.52s",
        "1 failed, 11 passed in 1.02s",
        "3 passed, 2 skipped, 4 warnings in 2.30s",
        "OK",
        "OK (skipped=2)",
        "FAILED (failures=1, errors=2)",
    ],
)
def test_a_run_that_passed_or_failed_tests_ran(tail):
    assert not ran_no_tests(tail)


@pytest.mark.parametrize(
    "tail",
    [
        "9 errors in 1.30s",
        "1 error in 0.20s",
        "no tests selected",
        "no tests ran in 0.01s",
        "3 skipped in 0.10s",
        "5 deselected in 0.05s",
        "NO TESTS RAN",
        "ModuleNotFoundError: No module named 'pandas'",
        "",
    ],
)
def test_collection_errors_empty_selections_skips_and_crashes_did_not_run(tail):
    assert ran_no_tests(tail)


def test_only_the_last_line_is_the_summary():
    assert not ran_no_tests("ERROR tests/test_a.py\n9 errors in 1.3s\n12 passed in 0.5s")
    assert ran_no_tests("12 passed in 0.5s\n9 errors in 1.3s")


class _Scanner:
    def classify(self, _sym, _index):
        return {"refs": {}, "alive": [], "unsure": [], "nontest_use": False}


class _Workspace:
    """Tests that fail only while the symbol is deleted; records when the baseline was measured."""

    def __init__(self, root):
        self.root = root
        self.fx = type("Fx", (), {"name": "pkg", "runner": "pytest", "tests": "tests", "checkout": root, "kind": "application"})()
        self.import_baseline: dict[str, str] = {}
        self.baseline_measured_deleted: list[bool] = []
        self._baseline: dict[tuple[str, ...], set[str]] = {}

    def deleted(self) -> bool:
        return "def helper" not in (self.root / "pkg/mod.py").read_text()

    def test_selection(self, _sym):
        return ("tests/test_mod.py",)

    def run_tests(self, _targets):
        if self.deleted():
            return {"tests/test_mod.py::test_helper"}, "1 failed, 2 passed in 0.10s"
        return set(), "3 passed in 0.10s"

    def test_baseline(self, targets):
        if targets not in self._baseline:
            self.baseline_measured_deleted.append(self.deleted())
            self._baseline[targets] = self.run_tests(targets)[0]
        return self._baseline[targets]

    def affected_modules(self, _sym):
        return []

    def import_failures(self, _mods):
        return {}

    def restore(self):
        (self.root / "pkg/mod.py").write_text(SOURCE)


SOURCE = "def helper():\n    return 1\n\n\ndef other():\n    return 2\n"


def test_the_test_baseline_is_measured_before_the_deletion(tmp_path, monkeypatch):
    from eval.dead import deletion
    from eval.dead.deletion import grade
    from eval.dead.symbols import Symbol

    monkeypatch.setattr(deletion, "_pyflakes_undefined", lambda _path: set())  # pyflakes is the oracle venv's

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/mod.py").write_text(SOURCE)
    ws = _Workspace(tmp_path)
    sym = Symbol("pkg/mod.py", "helper", "function", "helper", 1, 1, 2)
    verdict = grade(ws, _Scanner(), sym, None)  # type: ignore[arg-type]
    assert ws.baseline_measured_deleted == [False]
    assert verdict.verdict == "test_only"  # only tests break; on a broken baseline this was "dead"
