"""Which files are tests, by where they lie."""

from __future__ import annotations

import re

# Test files by layout, in every language: Python (tests/, test_*.py, *_test.py), Go (*_test.go), JS / TS (*.test.ts,
# *.spec.tsx, __tests__/, test/). Why: the rule knew only Python's layout, so a TS function called only by its
# spec file looked alive instead of "only reachable through test files".
_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)/"
    r"|(^|/)test_[^/]*\.py$"
    r"|_test\.(py|go)$"
    r"|\.(test|spec)\.[cm]?[jt]sx?$"
)


def is_test_path(file_path: str) -> bool:
    """True when *file_path* is test code by its location or name (see ``_TEST_PATH_RE``)."""
    return bool(_TEST_PATH_RE.search(file_path))
