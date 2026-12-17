"""The deletion oracle calls a symbol dead only when the tests it selected really ran: a selection that errors at
collection in the baseline run too (a missing dependency), an empty selection, skips only, or a crash prove nothing,
so the verdict is "unsure", not "dead"."""

from __future__ import annotations

import pytest

from eval.dead.deletion import ran_no_tests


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
