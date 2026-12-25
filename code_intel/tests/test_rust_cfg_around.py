"""A call that stands under a `cfg` leads to what can stand in one build with it, and to nothing else."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

# Behind each function: what it calls, or after `refs` what it uses without a call. `one` is there with the feature `one`, `two` without it; `more` turns `one` on.
MAIN = """\
#![allow(dead_code, unused_imports, unused_variables, unused_mut, unexpected_cfgs, clippy::all)]
#[cfg(feature = "one")]
fn item() -> u8 { 1 }  // one
#[cfg(not(feature = "one"))]
fn item() -> u8 { 2 }  // two
#[cfg(feature = "one")]
mod a;
#[cfg(not(feature = "one"))]
mod b;
#[cfg(feature = "one")]
use a::used;
#[cfg(not(feature = "one"))]
use b::used;
struct Pair { left: u8, right: u8 }

fn no_cfg() { item(); used(); }  // item.one item.two a:used b:used
fn a_statement() { #[cfg(feature = "one")] item(); }  // item.one
fn the_other_statement() { #[cfg(not(feature = "one"))] item(); }  // item.two
fn a_use_in_a_statement() { #[cfg(feature = "one")] used(); }  // a:used
fn a_block() { #[cfg(feature = "one")] { let n = 1; item(); used(); } }  // item.one a:used
fn a_let() { #[cfg(not(feature = "one"))] let n = item() + used(); }  // item.two b:used
fn by_a_feature_that_turns_it_on() { #[cfg(feature = "more")] { item(); used(); } }  // item.one a:used
fn two_around() { #[cfg(any(feature = "one", feature = "x"))] { #[cfg(not(feature = "x"))] item(); } }  // item.one
fn behind_it() { #[cfg(feature = "one")] item(); used(); }  // item.one a:used b:used
fn an_arm(n: u8) -> u8 { match n { #[cfg(feature = "one")] 1 => item(), #[allow(unused)] #[cfg(not(feature = "one"))] 2 => used(), _ => 0 } }  // item.one b:used
fn a_field() -> Pair { Pair { #[cfg(feature = "one")] left: item(), #[cfg(not(feature = "one"))] left: 0, right: used() } }  // item.one a:used b:used
fn an_element() -> Vec<u8> { let all = [#[cfg(feature = "one")] item(), 0]; all.to_vec() }  // item.one
fn in_a_macro() { #[cfg(feature = "one")] println!("{}", item()); }  // item.one
fn a_closure() { #[cfg(feature = "one")] let f = |n: u8| n + item(); }  // item.one
fn something_else() { #[cfg(target_os = "none")] item(); }  // item.one item.two
#[cfg(feature = "one")]
fn a_whole_function() { item(); used(); }  // item.one a:used
#[cfg(not(feature = "one"))]
fn the_other_function() { let n = || item(); used(); }  // item.two b:used
fn a_function_inside() { #[cfg(feature = "one")] fn inner() { item(); } }  //
fn a_value() { #[cfg(feature = "one")] let f: fn() -> u8 = item; }  // refs item.one
fn a_value_of_both() { let f: fn() -> u8 = item; }  // refs item.one item.two
fn main() {}
"""
FILES = {
    "Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\none = []\nmore = ["one"]\nx = []\n',
    "src/main.rs": MAIN,
    "src/a.rs": "pub fn used() -> u8 { 1 }\n",
    "src/b.rs": "pub fn used() -> u8 { 2 }\n",
}


def test_a_call_leads_to_what_can_be_built_with_it(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, FILES)
    line_of = {n.id: n.start_line or 0 for n in graph.iter_nodes()}

    def short(node_id: str) -> str:
        path, name, _kind = node_id.rsplit(":", 2)
        return {3: "item.one", 5: "item.two"}[line_of[node_id]] if name.startswith("item") else f"{Path(path).stem}:{name}"

    calls: dict[str, set[str]] = {}
    twins: dict[str, set[bool]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        caller = e.source_id.split(":")[1]
        calls.setdefault(caller, set()).add(short(e.target_id))
        twins.setdefault(caller, set()).add(bool((e.metadata or {}).get("cfg_twin")))
    want: dict[str, set[str]] = {}
    refs: dict[str, set[str]] = {}
    for m in re.finditer(r"^fn (\w+)\(.*  //(?: (refs))? ?(.*)$", MAIN, re.M):
        if m[1] != "item":
            (refs if m[2] else want)[m[1]] = set(m[3].split())
    assert {name: calls.get(name, set()) for name in want} == want
    assert calls["a_function_inside.inner"] == {"item.one"}
    assert twins["no_cfg"] == {True}
    assert twins["a_statement"] == twins["a_block"] == twins["a_whole_function"] == {False}  # nothing else is meant
    used = {
        n.id.split(":")[1]: {short(r) for r in (n.metadata or {}).get("dead_code_refs", ())}
        for n in graph.iter_nodes()
        if n.id.startswith("src/main.rs")
    }
    assert {name: used[name] for name in refs} == refs


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("features", [(), ("one",), ("one", "more"), ("x",), ("one", "x")])
def test_rustc_takes_the_program_with_these_features(tmp_path: Path, features: tuple[str, ...]) -> None:
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    command = [
        "rustc",
        "--edition",
        "2021",
        "--emit=metadata",
        "--out-dir",
        str(tmp_path),
        *(x for f in features for x in ("--cfg", f'feature="{f}"')),
    ]
    done = subprocess.run([*command, str(tmp_path / "src/main.rs")], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


FIELDS = """\
#![allow(dead_code)]
#[cfg(feature = "one")]
pub struct Price { pub cost: u8 }
#[cfg(not(feature = "one"))]
pub struct Price { pub cost: u8 }
fn both(p: &Price) -> u8 { p.cost }  // READS 3 5
#[cfg(feature = "one")]
fn first(p: &Price) -> u8 { p.cost }  // READS 3
#[cfg(not(feature = "one"))]
fn second(p: &Price) -> u8 { p.cost }  // READS 5
fn a_statement(p: &mut Price) { #[cfg(feature = "one")] { p.cost = 1; } }  // WRITES 3
fn made() -> Price { #[cfg(feature = "one")] return Price { cost: 1 }; #[cfg(not(feature = "one"))] return Price { cost: 2 }; }  // WRITES 3 5
#[cfg(feature = "one")]
fn by_a_pattern(p: &mut Price) { let Price { cost } = p; *cost = 2; }  // READS 3 WRITES 3
fn main() {}
"""


def test_a_field_of_a_type_that_can_be_built_with_the_place(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, {"Cargo.toml": FILES["Cargo.toml"], "src/main.rs": FIELDS})
    line_of = {n.id: n.start_line for n in graph.iter_nodes()}
    found: dict[str, set[tuple[str, int]]] = {}
    for kind in (EdgeType.READS, EdgeType.WRITES):
        for e in graph.get_edges(edge_type=kind):
            found.setdefault(e.source_id.split(":")[1], set()).add((kind.value, line_of[e.target_id] or 0))
    want: dict[str, set[tuple[str, int]]] = {}
    for m in re.finditer(r"^fn (\w+)\(.*  // (.*)$", FIELDS, re.M):
        for part in re.findall(r"[A-Z]+(?: \d+)+", m[2]):
            kind, *lines = part.split()
            want.setdefault(m[1], set()).update((kind, int(line)) for line in lines)
    assert found == want
