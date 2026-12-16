"""Guards for install-time pins.

A fresh install must work on every Python that ``requires-python`` admits, so the
pins below must not drift silently:

- ``kuzu`` ships wheels for cp311-cp313 only (0.11.3, the last release), so the
  Python range is capped and the version is pinned exactly.
- ``mcp`` 2.x removed ``mcp.server.fastmcp``, which the server imports.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _project() -> dict:
    with open(ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)["project"]


def _dep(name: str) -> str:
    for spec in _project()["dependencies"]:
        if re.match(rf"^{re.escape(name)}(\[|[<>=!~ ]|$)", spec):
            return spec
    raise AssertionError(f"{name} not in dependencies")


def _locked_version(name: str) -> str:
    text = (ROOT / "uv.lock").read_text()
    m = re.search(rf'\[\[package\]\]\nname = "{re.escape(name)}"\nversion = "([^"]+)"', text)
    assert m, f"{name} not in uv.lock"
    return m.group(1)


def test_requires_python_has_upper_bound() -> None:
    rp = _project()["requires-python"]
    assert re.search(r"<\s*3\.(\d+)", rp), f"requires-python needs an upper bound: {rp!r}"


def test_python_version_file_inside_range() -> None:
    pinned = (ROOT / ".python-version").read_text().strip()
    minor = int(pinned.split(".")[1])
    upper = int(re.search(r"<\s*3\.(\d+)", _project()["requires-python"]).group(1))
    lower = int(re.search(r">=\s*3\.(\d+)", _project()["requires-python"]).group(1))
    assert lower <= minor < upper


def test_kuzu_pinned_exactly_and_locked() -> None:
    spec = _dep("kuzu")
    m = re.fullmatch(r"kuzu==([\d.]+)", spec)
    assert m, f"kuzu must be pinned with ==, got {spec!r}"
    assert _locked_version("kuzu") == m.group(1)


def test_mcp_below_2_and_lock_agrees() -> None:
    spec = _dep("mcp")
    assert "<2" in spec.replace(" ", ""), f"mcp needs <2: {spec!r}"
    assert int(_locked_version("mcp").split(".")[0]) == 1


def test_lock_requires_python_matches_project() -> None:
    text = (ROOT / "uv.lock").read_text()
    m = re.search(r'^requires-python = "([^"]+)"', text, re.M)
    assert m
    assert m.group(1).replace(" ", "") == _project()["requires-python"].replace(" ", "")
