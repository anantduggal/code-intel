"""A pytest plugin that records what the changed functions return on the tests' own inputs.

``--run-tests`` copies this file into the test run as ``_ci_trace`` and loads it with ``-p _ci_trace``, at the base
and at the head. For each call of a target function it records the test, the arguments (per parameter, as a digest of
the whole repr and its first 200 characters) and the result: the return value, plus ``self``'s attributes for a
method, whose effect is often on the object rather than in what it returns. :func:`code_intel.qa.test_runs.
behaviour_diff` then compares the two sides on the inputs both saw. It runs inside the repository's test process, so it
imports nothing from code-intel.

Environment: ``CI_TRACE_TARGETS`` (JSON ``[[path, qualified name], ...]``) and ``CI_TRACE_OUT`` (where the rows go).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys

import pytest

_TARGETS = [tuple(t) for t in json.loads(os.environ.get("CI_TRACE_TARGETS", "[]"))]
_ADDR = re.compile(r" at 0x[0-9a-fA-F]+")  # object addresses differ between runs, not between behaviours
_MAX_ROWS = 50_000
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
    if event == "call" and _target(frame.f_code):
        # per parameter, so that a signature change does not make every input look new
        args = {k: _seen_as(_repr(_state(v) if k == "self" else v)) for k, v in frame.f_locals.items()}
        _stack.append((frame, _target(frame.f_code), args))
    elif event == "return" and _stack and _stack[-1][0] is frame:
        _, name, args = _stack.pop()
        out = _repr(arg) + (f"  self: {_repr(_state(frame.f_locals['self']))}" if "self" in frame.f_locals else "")
        if len(_rows) < _MAX_ROWS:
            _rows.append([_test[0], name, args, *_seen_as(out)])


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    _test[0] = item.nodeid
    sys.setprofile(_profile)
    try:
        yield
    finally:
        sys.setprofile(None)
        _stack.clear()


def pytest_sessionfinish(session) -> None:
    if os.environ.get("CI_TRACE_OUT"):
        with open(os.environ["CI_TRACE_OUT"], "w", encoding="utf-8") as f:
            json.dump(_rows, f)
