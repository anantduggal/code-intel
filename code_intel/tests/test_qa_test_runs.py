"""``test-regression``: the selected tests run at the base and at the head; a new failure is a finding with its proof."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.qa.test_runs import RULE, LocalTests, check_test_regressions
from code_intel.review.cli import review_command
from code_intel.review.engine import review

LIB = "def area(w, h):\n    return w * h\n"
TESTS = "from lib.geometry import area\n\n\ndef test_area():\n    assert area(2, 3) == 6\n"


def _repo(git_repo, lib: str = LIB, tests: str = TESTS):
    repo = git_repo("lib")
    repo.write("lib/__init__.py", "")
    repo.write("lib/geometry.py", lib)
    repo.write("tests/test_geometry.py", tests)
    repo.commit("base")
    return repo


def _regressions(repo):
    return check_test_regressions(review(repo.path, "HEAD~1..HEAD"), repo.path, runner=LocalTests())


def test_a_change_that_breaks_a_passing_test_is_an_error_with_the_failure_as_proof(git_repo):
    repo = _repo(git_repo)
    repo.write("lib/geometry.py", LIB.replace("w * h", "w + h"))
    repo.commit("area is a sum now")
    [f] = _regressions(repo)
    assert (f.rule, f.severity, f.path, f.symbol.split(":")[-2]) == (RULE, "error", "lib/geometry.py", "area")
    assert f.tests == ["tests/test_geometry.py::test_area"] and "assert 5 == 6" in f.message
    assert f.facts["new_test"] is False


def test_a_change_the_tests_still_pass_on_is_quiet(git_repo):
    repo = _repo(git_repo)
    repo.write("lib/geometry.py", LIB.replace("w * h", "h * w"))
    repo.commit("commute")
    assert _regressions(repo) == []


def test_a_test_that_already_failed_at_the_base_is_not_this_change(git_repo):
    repo = _repo(git_repo, tests=TESTS.replace("== 6", "== 7"))
    repo.write("lib/geometry.py", LIB.replace("w * h", "h * w"))
    repo.commit("commute")
    assert _regressions(repo) == []


def test_a_new_test_that_fails_is_a_warning(git_repo):
    repo = _repo(git_repo)
    repo.write("lib/geometry.py", LIB + "\n\ndef perimeter(w, h):\n    return w + h\n")
    repo.write(
        "tests/test_geometry.py",
        TESTS.replace("import area", "import area, perimeter") + "\n\ndef test_perimeter():\n    assert perimeter(2, 3) == 10\n",
    )
    repo.commit("perimeter")
    [f] = _regressions(repo)
    assert (f.severity, f.tests, f.facts["new_test"]) == ("warning", ["tests/test_geometry.py::test_perimeter"], True)


def test_review_run_tests_flag(git_repo):
    repo = _repo(git_repo)
    repo.write("lib/geometry.py", LIB.replace("w * h", "w + h"))
    repo.commit("area is a sum now")
    args = ["HEAD~1..HEAD", "--repo", str(repo.path), "--format", "json", "--no-cache", "--no-model"]
    plain = CliRunner().invoke(review_command, args)
    ran = CliRunner().invoke(review_command, [*args, "--run-tests-here"])
    assert plain.exit_code == 0 and ran.exit_code == 0, plain.output + ran.output
    assert [f["rule"] for f in json.loads(plain.output)["findings"] if f["rule"] == RULE] == []
    assert [f["rule"] for f in json.loads(ran.stdout)["findings"] if f["rule"] == RULE] == [RULE]
    said = "Note: --run-tests-here runs the change's own code on this machine, with your network and your tokens: use it only on changes you trust"
    assert ran.stderr.splitlines()[0] == said and said not in plain.stderr


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_test_run_sees_what_git_holds_of_a_file_whose_changes_the_user_hides(git_repo, flag):
    repo = git_repo("lib")
    repo.write("lib/__init__.py", "")
    repo.write("lib/geometry.py", LIB)
    repo.write("lib/login.py", 'KEY = "none"\n')
    repo.write(
        "tests/test_geometry.py", TESTS.replace("== 6", "== 6, KEY").replace("import area", "import area\nfrom lib.login import KEY")
    )
    repo.commit("base")
    repo.git("update-index", flag, "lib/login.py")
    repo.write("lib/login.py", 'KEY = "my own password"\n')
    repo.write("lib/geometry.py", LIB.replace("w * h", "w + h"))
    [f] = check_test_regressions(review(repo.path), repo.path, runner=LocalTests())
    assert "none" in f.message and "my own password" not in f.message
