"""A type that stands twice under two `cfg`s can have fields in one version that the other has not: each is asked."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

HEAD = """\
#![allow(warnings)]
pub struct Raw { pub n: u8 }
impl Raw { pub fn go(&self) -> u8 { self.n } }  // go: r Raw.n
"""
ONE = "#[cfg(a)]\npub struct Handle { pub fd: i32, pub name: u8 }\n"
OTHER = "#[cfg(not(a))]\npub struct Handle { pub raw: Raw, pub name: u8 }\n"
# behind each function: what it reads (r), sets (w), sets perhaps (w?) and calls (c); `One` and `Other` stand for the two versions of `Handle`
USES = """\
#[cfg(not(a))]
fn make() -> Handle { Handle { raw: Raw { n: 1 }, name: 2 } }  // w Other.raw; w Raw.n; w Other.name
#[cfg(not(a))]
fn reads(h: &Handle) { let _ = &h.raw; }  // r Other.raw
#[cfg(a)]
fn reads_the_one(h: &Handle) { let _ = &h.fd; }  // r One.fd
#[cfg(not(a))]
fn sets(h: &mut Handle) { h.raw = Raw { n: 2 }; }  // w Other.raw; w Raw.n
#[cfg(not(a))]
fn calls(h: &Handle) -> u8 { h.raw.go() }  // r Other.raw; c Raw.go
#[cfg(not(a))]
fn deeper(h: &Handle) -> u8 { h.raw.n }  // r Other.raw; r Raw.n
fn inside(h: &Handle) { #[cfg(not(a))] { h.raw.go(); } }  // r Other.raw; c Raw.go
#[cfg(not(a))]
fn local() -> u8 { let h = make(); h.raw.go() }  // r Other.raw; c Raw.go; c make
#[cfg(not(a))]
fn takes(h: &Handle) -> u8 { let Handle { raw, .. } = h; raw.go() }  // r Other.raw; c Raw.go
#[cfg(not(a))]
fn takes_one_more(Handle { raw: Raw { n }, .. }: &Handle) -> u8 { *n }  // r Other.raw; r Raw.n
#[cfg(not(a))]
fn sets_by_a_pattern(h: &mut Handle) { let Handle { name, .. } = h; *name = 3; }  // r Other.name; w Other.name
fn takes_from_both(h: &Handle) -> u8 { let Handle { name, .. } = h; *name }  // r One.name; r Other.name
fn both(h: &Handle) -> u8 { h.name }  // r One.name; r Other.name
fn sets_both(h: &mut Handle) { h.name = 1; }  // w One.name; w Other.name
#[cfg(not(a))]
impl Handle { fn close(&self) -> u8 { self.raw.go() } }  // close: r Other.raw; c Raw.go
fn main() {}
"""
# `cost` is a field of what the one derefs to, and the other's own
DEREF = """\
pub struct Core { pub cost: u8 }
#[cfg(a)]
pub struct Handle { pub core: Core }
#[cfg(a)]
impl std::ops::Deref for Handle { type Target = Core; fn deref(&self) -> &Core { &self.core } }  // deref: r One.core
#[cfg(not(a))]
pub struct Handle { pub cost: u8 }
fn both(h: &Handle) -> u8 { h.cost }  // r Core.cost; r Other.cost
#[cfg(a)]
fn the_one(h: &Handle) -> u8 { h.cost }  // r Core.cost
#[cfg(not(a))]
fn the_other(h: &Handle) -> u8 { h.cost }  // r Other.cost
fn main() {}
"""
PROGRAMS = {
    "the one first": HEAD + ONE + OTHER + USES,
    "the other first": HEAD + OTHER + ONE + USES,
    "through a Deref": "#![allow(warnings)]\n" + DEREF,
}


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_field_leads_to_each_version_that_has_it(tmp_path: Path, name: str) -> None:
    source = PROGRAMS[name]
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/main.rs": source})
    lines = source.splitlines()
    called = {
        f"Handle{'#2' if i else ''}": "One" if lines[line - 1] == "#[cfg(a)]" else "Other"
        for i, line in enumerate(i for i, text in enumerate(lines) if text.startswith("pub struct Handle"))
    }
    kinds = {EdgeType.READS: "r", EdgeType.WRITES: "w", EdgeType.CALLS: "c"}
    found: dict[str, set[str]] = {}
    for e in graph.iter_edges():
        if e.type in kinds:
            owner, _, member = e.target_id.split(":")[1].rpartition(".")
            target = f"{called.get(owner, owner)}.{member}" if owner else member
            found.setdefault(e.source_id.split(":")[1].rsplit(".", 1)[-1], set()).add(f"{kinds[e.type]} {target}")
    want: dict[str, set[str]] = {}
    for text in lines:
        if m := re.search(r"\bfn (\w+)\(.*  // (?:\w+: )?(.*)$", text):
            want[m[1]] = set(m[2].split("; "))
    assert found == want


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("name", PROGRAMS)
@pytest.mark.parametrize("cfg", [(), ("--cfg", "a")])
def test_rustc_takes_the_program_under_each_cfg(tmp_path: Path, name: str, cfg: tuple[str, ...]) -> None:
    (tmp_path / "main.rs").write_text(PROGRAMS[name])
    command = ["rustc", "--edition", "2021", "--emit=metadata", "--out-dir", str(tmp_path), *cfg, str(tmp_path / "main.rs")]
    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
