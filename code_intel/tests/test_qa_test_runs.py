"""``test-regression``: the selected tests run at the base and at the head; a new failure is a finding with its proof."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.qa.test_runs import RULE, LocalTests, check_test_regressions
from code_intel.review.cli import review_command
from code_intel.review.engine import review
from code_intel.tests.conftest import GitRepo

LIB = """\
def area(w, h):
    return w * h


def double(n):
    return 2 * n


def half(n):
    return n / 2
"""
TESTS = """\
from lib.geometry import area, double, half


def test_area():
    assert area(2, 3) == 6


def test_double():
    assert double(2) == 4


def test_half():
    assert half(4) == 3
"""


@pytest.fixture(scope="module")
def changed(tmp_path_factory) -> GitRepo:
    """The change breaks ``area``, writes ``double`` another way, touches ``half``, whose test failed before, and brings
    ``perimeter`` with a test that fails."""
    repo = GitRepo(tmp_path_factory.mktemp("lib"))
    repo.write("lib/__init__.py", "")
    repo.write("lib/geometry.py", LIB)
    repo.write("tests/test_geometry.py", TESTS)
    repo.commit("base")
    lib = LIB.replace("w * h", "w + h").replace("2 * n", "n * 2").replace("n / 2", "0.5 * n")
    repo.write("lib/geometry.py", lib + "\n\ndef perimeter(w, h):\n    return w + h\n")
    tests = TESTS.replace("import area, double, half", "import area, double, half, perimeter")
    repo.write("tests/test_geometry.py", tests + "\n\ndef test_perimeter():\n    assert perimeter(2, 3) == 10\n")
    repo.commit("change")
    return repo


def test_only_what_the_change_broke_is_told_with_the_failure_as_proof(changed):
    found = check_test_regressions(review(changed.path, "HEAD~1..HEAD"), changed.path, runner=LocalTests())
    told = {f.symbol.split(":")[-2]: f for f in found}
    assert {name: (f.rule, f.severity, f.tests, f.facts["new_test"]) for name, f in told.items()} == {
        "area": (RULE, "error", ["tests/test_geometry.py::test_area"], False),
        "perimeter": (RULE, "warning", ["tests/test_geometry.py::test_perimeter"], True),
    }
    assert told["area"].path == "lib/geometry.py" and "assert 5 == 6" in told["area"].message


def test_where_every_selected_test_is_new_nothing_runs_at_the_base(git_repo):
    """Beside a test that was there before, as above, the base has something to run."""
    repo = git_repo("lib")
    repo.write("lib/__init__.py", "")
    repo.write("lib/geometry.py", LIB)
    repo.write("tests/test_geometry.py", TESTS)
    repo.commit("base")
    repo.write("lib/geometry.py", LIB + "\n\ndef perimeter(w, h):\n    return w + h\n")
    repo.write(
        "tests/test_perimeter.py", "from lib.geometry import perimeter\n\n\ndef test_perimeter():\n    assert perimeter(2, 3) == 10\n"
    )
    repo.commit("perimeter")
    [f] = check_test_regressions(review(repo.path, "HEAD~1..HEAD"), repo.path, runner=LocalTests())
    assert (f.severity, f.tests, f.facts["new_test"]) == ("warning", ["tests/test_perimeter.py::test_perimeter"], True)


def test_a_review_runs_tests_only_when_it_is_asked_and_says_what_that_means(changed):
    args = ["HEAD~1..HEAD", "--repo", str(changed.path), "--format", "json", "--no-cache", "--no-model"]
    plain = CliRunner().invoke(review_command, args)
    ran = CliRunner().invoke(review_command, [*args, "--run-tests-here"])
    assert plain.exit_code == 0 and ran.exit_code == 0, plain.output + ran.output
    assert [f["rule"] for f in json.loads(plain.output)["findings"] if f["rule"] == RULE] == []
    assert [f["rule"] for f in json.loads(ran.stdout)["findings"] if f["rule"] == RULE] == [RULE, RULE]
    assert not [note for note in json.loads(ran.stdout)["notes"] if "trace limit" in note]  # every trace of so few calls is kept
    said = "Note: --run-tests-here runs the change's own code on this machine, with your network and your tokens: use it only on changes you trust"
    assert ran.stderr.splitlines()[0] == said and said not in plain.stderr


def test_a_test_run_sees_what_git_holds_of_a_file_whose_changes_the_user_hides(git_repo):
    """In both ways that git has to hide them."""
    repo = git_repo("lib")
    repo.write("lib/__init__.py", "")
    repo.write("lib/geometry.py", LIB)
    hidden = {"skipped": "--skip-worktree", "assumed": "--assume-unchanged"}
    for name in hidden:
        repo.write(f"lib/{name}.py", 'KEY = "none"\n')
    uses = "from lib.assumed import KEY as A\nfrom lib.geometry import area\nfrom lib.skipped import KEY as S\n"
    repo.write("tests/test_geometry.py", f"{uses}\n\ndef test_area():\n    assert area(2, 3) == 6, (A, S)\n")
    repo.commit("base")
    for name, flag in hidden.items():
        repo.git("update-index", flag, f"lib/{name}.py")
        repo.write(f"lib/{name}.py", 'KEY = "my own password"\n')
    repo.write("lib/geometry.py", LIB.replace("w * h", "w + h"))
    [f] = check_test_regressions(review(repo.path), repo.path, runner=LocalTests())
    assert "('none', 'none')" in f.message and "my own password" not in f.message
