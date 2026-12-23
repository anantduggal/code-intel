"""A pytest plugin that records what the changed functions return on the tests' own inputs.

Both review modes run this file in the copy of each revision. For each call of a target function it records
the test, the arguments (per parameter, as a digest of
the whole repr and its first 200 characters) and the result: the return value, plus ``self``'s attributes for a
method, whose effect is often on the object rather than in what it returns. :func:`code_intel.qa.test_runs.
behaviour_diff` then compares the two sides on the inputs both saw. It runs inside the repository's test process, so it
imports nothing from code-intel.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

_TARGETS: list[tuple[str, str]] = []
_ADDR = re.compile(r" at 0x[0-9a-fA-F]+")  # object addresses differ between runs, not between behaviours
_remaining = 0
_trace_cut = False
_rows: list[list] = []
_test = [""]
_stack: list[tuple] = []
_target_of: dict = {}


def _target(code) -> str | None:
    if code not in _target_of:
        name, where = getattr(code, "co_qualname", code.co_name), code.co_filename.replace(os.sep, "/")
        # path::name, so that two files' functions of the same name stay apart
        _target_of[code] = next((f"{path}::{q}" for path, q in _TARGETS if q == name and where.endswith("/" + path)), None)
    return _target_of[code]


def _repr(x) -> str:
    try:
        return _ADDR.sub("", repr(x))
    except Exception as e:  # noqa: BLE001 -- a broken __repr__ in the code under test must not stop its tests
        return f"<repr failed: {type(e).__name__}>"


def _state(o):
    return vars(o) if hasattr(o, "__dict__") else o


def _seen_as(text: str) -> list[str]:
    """Whole reprs compare by digest: a cut repr could merge two different inputs into one."""
    return [hashlib.md5(text.encode("utf-8", "replace")).hexdigest()[:16], text[:200]]


def _profile(frame, event, arg) -> None:
    global _remaining
    if _remaining < 0:
        return
    if event == "call" and _target(frame.f_code):
        # per parameter, so that a signature change does not make every input look new
        args = {k: _seen_as(_repr(_state(v) if k == "self" else v)) for k, v in frame.f_locals.items()}
        _stack.append((frame, _target(frame.f_code), args))
    elif event == "return" and _stack and _stack[-1][0] is frame:
        _, name, args = _stack.pop()
        out = _repr(arg) + (f"  self: {_repr(_state(frame.f_locals['self']))}" if "self" in frame.f_locals else "")
        row = [_test[0], name, args, *_seen_as(out)]
        # json.dumps escapes non-ASCII. Count the surrounding brackets or the separator too.
        _remaining -= len(json.dumps(row)) + 2
        if _remaining >= 0:
            _rows.append(row)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    global _remaining, _trace_cut
    start, budget = len(_rows), _remaining
    _test[0] = item.nodeid
    sys.setprofile(_profile)
    try:
        yield
    finally:
        sys.setprofile(None)
        _stack.clear()
        if _remaining < 0:
            # Partial sets of return values can look like a behaviour change. Keep only complete cases.
            del _rows[start:]
            _remaining = budget
            _trace_cut = True


def pytest_collectreport(report):
    if report.failed:
        _collection[report.nodeid] = str(report.longrepr)[-500:]


def pytest_runtest_logreport(report):
    if report.failed:
        crash = getattr(report.longrepr, "reprcrash", None)
        _outcomes[report.nodeid] = [False, getattr(crash, "message", str(report.longrepr))[:500]]
    elif report.when == "call" and report.passed:
        _outcomes[report.nodeid] = [True, ""]
    elif report.skipped:
        _outcomes.setdefault(report.nodeid, [None, ""])


_outcomes: dict[str, list] = {}
_collection: dict[str, str] = {}


if __name__ == "__main__":
    for target in json.loads(sys.argv[1]):
        path, name = target.split("::", 1)
        _TARGETS.append((path, name))
    root = Path.cwd()
    src = str(root / "src" if (root / "src").is_dir() else root)
    sys.path.insert(0, src)
    # Child interpreters must import the same revision as pytest.
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (src, os.environ.get("PYTHONPATH"))))
    _remaining = int(sys.argv[2])
    code = pytest.main(["-q", "--no-header", "-p", "no:cacheprovider", "--", *sys.argv[3:]], plugins=[sys.modules[__name__]])
    print("\ncode-intel-pytest " + json.dumps([int(code), _outcomes, _collection, _rows, _trace_cut]), flush=True)
    sys.exit(code)
