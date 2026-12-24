"""Guards for install-time pins.

A fresh install must work on every Python that ``requires-python`` admits, so the
pins below must not drift silently:

- ``kuzu`` ships wheels for cp311-cp313 only (0.11.3, the last release), so the
  Python range is capped and the version is pinned exactly.
- ``mcp`` 2.x removed ``mcp.server.fastmcp``, which the server imports.

And a licence gate: code-intel is MIT + NO CLAUDE, so nothing GPL-family may be in the core install
(the dependency closure of ``[project].dependencies``, extras excluded).
"""

from __future__ import annotations

import importlib.metadata as md
import re
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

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


def test_locked_numpy_has_a_wheel_for_this_runner() -> None:
    """Each Python in CI should install NumPy without compiling it from source."""
    with (ROOT / "uv.lock").open("rb") as f:
        packages = tomllib.load(f)["package"]
    [numpy] = [
        p
        for p in packages
        if p["name"] == "numpy" and ("resolution-markers" not in p or any(Marker(m).evaluate() for m in p["resolution-markers"]))
    ]
    supported = set(sys_tags())
    assert any(parse_wheel_filename(w["url"].rsplit("/", 1)[-1])[3] & supported for w in numpy["wheels"]), numpy["version"]


def test_mcp_below_2_and_lock_agrees() -> None:
    spec = _dep("mcp")
    assert "<2" in spec.replace(" ", ""), f"mcp needs <2: {spec!r}"
    assert int(_locked_version("mcp").split(".")[0]) == 1


def test_lock_requires_python_matches_project() -> None:
    text = (ROOT / "uv.lock").read_text()
    m = re.search(r'^requires-python = "([^"]+)"', text, re.M)
    assert m
    assert m.group(1).replace(" ", "") == _project()["requires-python"].replace(" ", "")


# ---------------------------------------------------------------------------
# Licence gate
# ---------------------------------------------------------------------------

_COPYLEFT = re.compile(r"\b[AL]?GPL|GNU (Affero |Lesser |Library )?General Public License", re.I)
# Packages whose metadata declares no licence at all, reviewed by hand: name -> licence.
_REVIEWED_UNDECLARED: dict[str, str] = {}


def _core_closure() -> dict[str, md.Distribution]:
    """Installed distributions reachable from the core dependencies (no extras of code-intel itself)."""
    seen: dict[str, md.Distribution] = {}
    todo: list[tuple[Requirement, str]] = [(Requirement(s), "") for s in _project()["dependencies"]]
    while todo:
        req, extra = todo.pop()
        if req.marker and not req.marker.evaluate({"extra": extra}):
            continue
        name = canonicalize_name(req.name)
        try:
            dist = md.distribution(req.name)
        except md.PackageNotFoundError:  # pragma: no cover - environment problem, not a licence problem
            pytest.fail(f"{req.name} is a core dependency but is not installed: run `uv sync`")
        for wanted in req.extras:  # e.g. mcp[cli] pulls typer
            todo.extend((Requirement(s), wanted) for s in dist.requires or [])
        if name in seen:
            continue
        seen[name] = dist
        todo.extend((Requirement(s), "") for s in dist.requires or [])
    return seen


def declared_licence(dist: md.Distribution) -> str:
    """The licence a distribution declares: SPDX expression, else classifiers, else a short License field.

    A long License field is the full licence text, often with bundled third-party notices (numpy and pandas
    wheels quote the GPL of the compiler runtime they link under its exception), so it is not scanned.
    """
    meta = dist.metadata
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    classifiers = [c.split("::", 1)[1].strip() for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    if classifiers:
        return " ; ".join(classifiers)
    text = (meta.get("License") or "").strip()
    if text and "\n" not in text and len(text) <= 100:
        return text
    return ""


def test_licence_detector_cases() -> None:
    assert _COPYLEFT.search("GPL-3.0-or-later") and _COPYLEFT.search("AGPL-3.0-only")
    assert _COPYLEFT.search("GPLv3") and _COPYLEFT.search("GPL-2.0+") and _COPYLEFT.search("gpl")
    assert _COPYLEFT.search("OSI Approved :: GNU General Public License v3 (GPLv3)")
    assert _COPYLEFT.search("LGPL-2.1-or-later") and _COPYLEFT.search("GNU Lesser General Public License v3 (LGPLv3)")
    for ok in ("MIT", "BSD-3-Clause", "Apache-2.0 OR BSD-3-Clause", "MPL-2.0", "ISC License (ISCL)", "PSF-2.0"):
        assert not _COPYLEFT.search(ok), ok


def test_core_install_has_no_gpl_dependency() -> None:
    closure = _core_closure()
    assert "graspologic-native" in closure and len(closure) > 10
    bad, unknown = [], []
    for name, dist in sorted(closure.items()):
        lic = declared_licence(dist) or _REVIEWED_UNDECLARED.get(name, "")
        if not lic:
            unknown.append(name)
        elif _COPYLEFT.search(lic):
            bad.append(f"{name} {dist.version}: {lic}")
    assert not bad, "GPL-family licences in the core install: " + "; ".join(bad)
    assert not unknown, f"no declared licence (review, then add to _REVIEWED_UNDECLARED): {unknown}"


def test_leiden_pin_keeps_the_core_install_lean() -> None:
    spec = _dep("graspologic-native").replace(" ", "")
    assert "<1.3" in spec, f"graspologic-native 1.3 requires scipy: {spec!r}"
    assert _locked_version("graspologic-native").startswith("1.2.")
    assert "scipy" not in _core_closure()


def test_gpl_graph_libraries_not_required() -> None:
    names = {canonicalize_name(Requirement(s).name) for s in _project()["dependencies"]}
    assert not names & {"igraph", "python-igraph", "leidenalg"}, "igraph/leidenalg are GPL; use graspologic-native"
