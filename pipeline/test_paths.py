"""Which files are tests, by where they lie."""

from __future__ import annotations

import re

# By the custom of Python (tests/, test_*.py, *_test.py) and of JS / TS (*.test.ts, *.spec.tsx, __tests__/, test/), and for every language that
# has no rule of its own below. Why: the rule knew only Python's layout, so a TS function called only by its spec file looked alive instead of
# "only reachable through test files".
_BY_CUSTOM = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs)/"
    r"|(^|/)test_[^/]*\.py$"
    r"|_test\.py$"
    r"|\.(test|spec)\.[cm]?[jt]sx?$"
)
# Where the language says it itself, a folder ``spec`` or a file ``test_seeder.rs`` is code as any other. Go: "files with names matching the file
# pattern *_test.go" (go help test). Rust: the folder ``tests`` beside ``src`` (The Cargo Book, "Package Layout"); of what is in ``src`` only the
# code says it, ``#[cfg(test)]``, and the plug-in marks it.
BY_LANGUAGE = {".go": re.compile(r"_test\.go$"), ".rs": re.compile(r"^(?:(?!src/)[^/]+/)*tests/")}
#: Python's own: the names and the folder that pytest finds tests by ("Conventions for Python test discovery" in its documentation), and a folder
#: ``test``, as CPython has it.
_PYTHON = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*$|_test\.py$")
_CONFTEST = re.compile(r"(^|/)conftest\.py$")


def is_python_test(file_path: str) -> bool:
    """Whether a Python file is a test's. ``conftest.py`` is one wherever it lies: pytest loads it for the tests beside it and below."""
    return bool(_PYTHON.search(file_path) or _CONFTEST.search(file_path))


def is_only_a_conftest(file_path: str) -> bool:
    """Whether a file is a test's by the name ``conftest.py`` alone, in no folder of tests: what it defines is in use when something uses it."""
    return bool(_CONFTEST.search(file_path)) and not _PYTHON.search(file_path)


def is_test_path(file_path: str) -> bool:
    """True when *file_path* is test code by its location or name, as its language has it."""
    return bool(BY_LANGUAGE.get(file_path[file_path.rfind(".") :], _BY_CUSTOM).search(file_path))


def is_test_place(file_path: str) -> bool:
    """Whether a use in the file is a test's although the file is none: a helper's in ``test_data/`` or in a folder of tests, where the
    language leaves it to custom. A folder ``spec`` or ``test`` says nothing here, as ``django/test``."""
    if file_path.endswith(tuple(BY_LANGUAGE)):
        return is_test_path(file_path)
    return any(part in file_path for part in ("/test_", "/tests/"))
