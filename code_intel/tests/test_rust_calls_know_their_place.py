"""A link of a Rust call says where the called name begins, so that two calls of one function on one line are two."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_who_breaks import CARGO, _changed, _users

pytest.importorskip("tree_sitter_rust")

LIB = """\
macro_rules! once { ($e:expr) => { $e }; }
pub fn go(n: u8) -> u8 { n }
pub struct Part;
impl Part {
    pub fn new(n: u8) -> Part { Part }
    pub fn by(self, n: u8) -> Part { self }
}
pub fn run() {
BODY
}
"""
#: What stands in a function, what it uses, and the words in front of which each use of it stands.
CALLS: dict[str, tuple[str, str, list[str]]] = {
    "one in the other": ("go(go(1));", "go", ["go(go", "go(1"]),
    "beside a wide letter": ('let _ = ("\\u00e9\\u00e9", go(1));', "go", ["go(1"]),
    "a path": ("crate::go(1);", "go", ["go(1"]),
    "in an argument of a method": ("Part::new(1).by(go(2));", "go", ["go(2"]),
    "a chain over lines": ("Part::new(1)\n    .by(2)\n    .by(3);", "Part.by", ["by(2", "by(3"]),
    "in the words of a macro": ('println!("{} {}", go(1), go(2));', "go", ["go(1", "go(2"]),
    "in a macro in a macro": ("assert!(once!(go(1)) == go(2));", "go", ["go(1", "go(2"]),
    "a macro": ("once!(1); once!(once!(2));", "once!", ["once!(1", "once!(once", "once!(2"]),
}


@pytest.mark.parametrize("name", CALLS)
def test_where_a_call_stands(tmp_path: Path, name: str) -> None:
    body, called, words = CALLS[name]
    text = LIB.replace("BODY", body.encode().decode("unicode_escape") if "\\u" in body else body)
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": CARGO["Cargo.toml"], "src/lib.rs": text})
    edges = [
        e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id.split(":")[1] == "run" and e.target_id.split(":")[1] == called
    ]
    lines, wanted = text.split("\n"), []
    for word in words:
        row = next(i for i, line in enumerate(lines) if i >= 8 and word in line)
        wanted.append([row + 1, lines[row].index(word)])
    assert sorted(at for e in edges for at in places_of(e.metadata)) == wanted


def test_a_chain_is_no_call_with_two_meanings(tmp_path: Path) -> None:
    """Both calls of `s.other().go()` begin at one byte. The function is read twice, for `S` is one of two types."""
    lib = "pub mod one;\npub mod two;\n#[cfg(unix)]\npub use one::S;\n#[cfg(not(unix))]\npub use two::S;\npub struct Same;\nimpl Same {\n"
    lib += "    pub fn other(&self) -> &Same { self }\n    pub fn go(&self) {}\n}\npub fn run(s: &Same, t: S) { t.on(); s.other().go(); }\n"
    on = "pub struct S;\nimpl S { pub fn on(&self) {} }\n"
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": CARGO["Cargo.toml"], "src/lib.rs": lib, "src/one.rs": on, "src/two.rs": on})
    twins = {e.target_id.split(":")[1]: e.metadata.get("cfg_twin") for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert twins == {"S.on": True, "Same.other": None, "Same.go": None}


def test_a_use_in_the_rules_of_a_macro(tmp_path: Path) -> None:
    """The words of a rule are read with other names in them, which moves what stands behind."""
    lib = "macro_rules! inner { ($e:expr) => { $e }; }\n#[macro_export]\nmacro_rules! outer { ($($long_name:expr),*) => {\n"
    lib += "    $( let _ = $long_name; )* let ($long_name, _x) = (1, 2); $crate::shown!(1); inner!(2)\n}; }\n"
    files = {"Cargo.toml": CARGO["Cargo.toml"] + '[dependencies]\nmade = { path = "made" }\n', "src/lib.rs": "pub use made::shown;\n" + lib}
    files |= {"made/Cargo.toml": '[package]\nname = "made"\nversion = "0.1.0"\n[lib]\nproc-macro = true\n'}
    files |= {"made/src/lib.rs": "use proc_macro::TokenStream;\n#[proc_macro]\npub fn shown(t: TokenStream) -> TokenStream { t }\n"}
    graph, lines = build_graph(tmp_path / "graph", files), files["src/lib.rs"].split("\n")
    places = [at for e in graph.get_edges(edge_type=EdgeType.CALLS) if "outer!" in e.source_id for at in places_of(e.metadata)]
    assert places == [[5, lines[4].index("shown")]]


PRICE = "pub struct Body;\nimpl Body {\n    pub fn new(n: i32) -> Body { Body }\n}\npub struct Part;\nimpl Part {\n    pub fn new(n: i32) -> Part { Part }\n}\n"
#: What is called after `Part::new` takes two arguments, and whether it is right.
AFTER = {
    "Part::new(1, Vec::new())": True,
    "Part::new(1, Body::new(1))": True,
    "Part::new(1, vec![Body::new(1)])": True,
    "Part::new(1)": False,
    "drop(Body::new(1)); Part::new(1)": False,
    'drop(("\u00e9", Part::new(1)))': False,
    "assert!(matches!(Part::new(1), Part))": False,
    "assert!(matches!(Part::new(1, Body::new(1)), Part))": True,
    "vec![Body::new(1)]\n        .push(Part::new(1))": False,
}


@pytest.mark.parametrize("call", AFTER)
def test_a_call_in_a_call_of_the_same_name_is_not_the_one_that_breaks(tmp_path: Path, call: str) -> None:
    pay = "use crate::price::{Body, Part};\n\npub fn pay() {\n    CALL;\n}\n"
    files = CARGO | {"src/price.rs": PRICE, "src/pay.rs": pay.replace("CALL", call)}
    old = "pub fn new(n: i32) -> Part"
    _, report = _changed(tmp_path, files, "src/price.rs", (old, "pub fn new(n: i32, with: impl Sized) -> Part"))
    is_right = AFTER[call]
    assert (_users(report)["pay"][0] != "will_break") is is_right, _users(report)["pay"]
