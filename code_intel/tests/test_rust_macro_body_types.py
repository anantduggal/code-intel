"""A type that the body of a `macro_rules!` builds or takes apart: rustc looks its name up where the macro is used, `$crate::` from the root."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind a line: the types whose change stops rustc there. `Parts` stands in a, in b and in c, each its own.
LIB = """\
#![allow(dead_code, unexpected_cfgs)]
#[macro_use] mod macros;
#[macro_use]
mod a {
    pub struct Parts { pub x: u8, #[cfg(more)] pub y: u8 }
    pub struct Fixed { pub x: u8, #[cfg(more)] pub y: u8 }
    pub enum Way { In { n: u8, #[cfg(more)] m: u8 }, Out }
    macro_rules! plain { () => { Parts { x: 1 } }; }  // b.Parts
    macro_rules! fixed { () => { $crate::a::Fixed { x: 1 } }; }  // a.Fixed
    macro_rules! both { ($e:expr) => {
        Parts { x: $e }  // b.Parts c.Parts
    }; }
    macro_rules! apart { ($v:expr) => { match $v { Way::In { n } => n, Way::Out => 0 } }; }  // a.Way
    macro_rules! given { ($t:ident) => { $t { x: 1 } }; }
    macro_rules! within { () => { Parts { x: 4 } }; }  // c.Parts
    macro_rules! around { () => { within!() }; }
    pub fn own(w: Way) -> u8 { apart!(w) }
}
mod b {
    pub struct Parts { pub x: u8, #[cfg(more)] pub y: u8 }
    pub fn there() { let _ = plain!(); let _ = fixed!(); let _ = both!(2); }
}
mod c {
    pub struct Parts { pub x: u8, #[cfg(more)] pub y: u8 }
    pub fn there() { let _ = both!(3); let _ = around!(); }
    pub fn only_here() { use super::d::Far; let _ = far!(); }
}
mod d { pub struct Far { pub x: u8, #[cfg(more)] pub y: u8 } }
"""
MACROS = """\
macro_rules! far { () => { Far { x: 1 } }; }  // d.Far
"""
NOBODY = """\
pub struct Handed { pub x: u8 }
#[macro_export]
macro_rules! exported { () => { Handed { x: 1 } }; }
#[macro_export]
macro_rules! rooted { () => { $crate::Handed { x: 1 } }; }
"""


def _uses(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, int, str, float]]:
    manifest = '[package]\nname = "bodies"\nversion = "0.1.0"\nedition = "2021"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, **files})
    return {
        (e.source_id.split(":")[0], at[0], e.target_id.split(":")[1], e.confidence)
        for e in graph.iter_edges()
        if e.type == EdgeType.USES_TYPE and "!:" in e.source_id
        for at in (e.metadata or {}).get("places") or [[(e.metadata or {})["source_line"]]]
    }


def test_a_type_in_a_macro_s_body_is_the_one_of_its_caller(tmp_path: Path) -> None:
    files = {"src/lib.rs": LIB, "src/macros.rs": MACROS}
    marked = {
        (name, n): m[1].split()
        for name, text in files.items()
        for n, line in enumerate(text.splitlines(), 1)
        if (m := re.search(r"// (.+)$", line))
    }
    rustc = shutil.which("rustc")
    if rustc:
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text(text)
        run = [
            rustc,
            "--edition=2021",
            "--crate-type=lib",
            "--emit=metadata",
            "--error-format=short",
            "--out-dir",
            str(tmp_path),
            "src/lib.rs",
        ]
        subprocess.run(run, cwd=tmp_path, check=True, capture_output=True, timeout=60)
        stops = subprocess.run([*run, "--cfg", "more"], cwd=tmp_path, capture_output=True, text=True, timeout=60).stderr
        assert {(m[1], int(m[2])) for m in re.finditer(r"^(\S+?):(\d+):\d+: error", stops, re.M)} == set(marked)
    assert _uses(tmp_path, files) == {(name, n, target, 1.0) for (name, n), targets in marked.items() for target in targets}


def test_a_macro_that_the_project_does_not_call_may_build_its_own_type(tmp_path: Path) -> None:
    assert _uses(tmp_path, {"src/lib.rs": NOBODY}) == {("src/lib.rs", 3, "Handed", 0.6), ("src/lib.rs", 5, "Handed", 1.0)}
