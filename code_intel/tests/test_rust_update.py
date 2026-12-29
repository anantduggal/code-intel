"""An update after an edit inside functions reads those files alone for calls, and equals a build from nothing."""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import os
import subprocess
import sys
import zlib
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch

import pytest

from code_intel import db as storage
from code_intel.constants import EdgeType
from code_intel.db import GraphStore
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from code_intel.tests.test_rust_own_methods import LOCKED, REGISTRY, _of_another, _put, _shop_using_wire
from pipeline import repo_files
from pipeline.languages import rust_calls, rust_cargo, rust_records, rust_roots, rust_update
from pipeline.languages.rust import Crate, Item, Module
from pipeline.languages.rust_records import Records, _Elsewhere, _Reader, _Writer, heads_of

pytest.importorskip("tree_sitter_rust")

PROJECT = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "#[macro_use]\npub mod words;\npub mod cart;\npub mod pay;\npub mod gate;\n",
    "src/words.rs": """\
#[macro_export]
macro_rules! made { () => { Cart { total: 0 } }; }
macro_rules! said { ($e:expr) => { $e }; }
macro_rules! cfg_pay { ($($item:item)*) => { $(#[cfg(feature = "pay")] $item)* const _: Cart = Cart { total: 0 }; }; }
""",
    "src/cart.rs": """\
use crate::pay::Pay;
pub struct Cart { pub total: u32 }
impl Cart {
    /// A new one.
    pub fn new() -> Cart { Cart { total: 0 } }
    pub fn add(&mut self, by: u32) { self.total += by; }
}
impl Pay for Cart { fn pay(&self) -> u32 { self.total } }
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn adds() { let mut cart = Cart::new(); cart.add(1); }
}
""",
    "src/pay.rs": """\
use crate::cart::Cart;
pub trait Pay { fn pay(&self) -> u32; fn twice(&self) -> u32 { self.pay() * 2 } }
pub fn all(cart: &Cart) -> u32 { said!(cart.pay()) + cart.twice() }
pub fn start() -> Cart { made!() }
pub fn lost(x: &dyn std::any::Any) { unknown(x).add(1); }
""",
    "src/gate.rs": """\
use crate::cart::Cart;
cfg_pay! {
    pub fn gate(cart: &Cart) -> u32 { cart.total }
}
pub fn hands() -> Vec<Cart> { vec![0].into_iter().map(from).collect() }
fn from(_: u32) -> Cart { Cart::new() }
""",
}
ALL = 4  # nothing in lib.rs is read for calls
WITH_ITS_MACRO = 2  # the file that uses a macro whose rules name a type, and words.rs, which has it
#: What is written in place of what, and how many of the files are read for calls after it.
EDITS: dict[str, tuple[str, str, str, int]] = {
    "a call in a function": ("src/pay.rs", "+ cart.twice()", "+ cart.total", 1),
    "a call without a link": ("src/pay.rs", "unknown(x).add(1);", "unknown(x).new();", 1),
    "a line more": ("src/cart.rs", "{ self.total += by; }", "{\n        let by = by;\n        self.total += by;\n    }", 1),
    "a comment": ("src/cart.rs", "/// A new one.", "/// Another one.\n    /// And more.", 1),
    "a test more": ("src/cart.rs", "    #[test]\n", "    #[test]\n    fn starts() { crate::pay::start(); }\n    #[test]\n", 1),
    "in the words of a macro that writes items": ("src/gate.rs", "{ cart.total }", "{ cart.total + crate::pay::all(cart) }", 1),
    "a function that is handed on": ("src/gate.rs", "map(from)", "map(|_| Cart::new())", 1),
    "in the body of a trait's method": ("src/pay.rs", "{ self.pay() * 2 }", "{ 2 }", 1),
    "a macro used whose rules name a type": ("src/cart.rs", "{ Cart { total: 0 } }", "{ made!() }", WITH_ITS_MACRO + 1),
    "a macro not used any more": ("src/pay.rs", "{ made!() }", "{ Cart::new() }", WITH_ITS_MACRO),
    "the type that a function gives": ("src/pay.rs", "pub fn start() -> Cart", "pub fn start() -> Option<Cart>", 1),
    "a method more": ("src/cart.rs", "    pub fn add(", "    pub fn pay(&self) -> u32 { 1 }\n    pub fn add(", 3),
    "a function that is not public": ("src/gate.rs", "fn from(", "fn made(", 3),
    "a rule of a macro": ("src/words.rs", "{ Cart { total: 0 } }", "{ crate::gate::hands() }", ALL),
    "an impl in a function": ("src/pay.rs", "{ unknown(x).add(1); }", "{ struct In; impl Pay for In { fn pay(&self) -> u32 { 1 } } }", 1),
    "the macro around an item": ("src/gate.rs", "cfg_pay! {", "said! {", WITH_ITS_MACRO),
    "a derive": ("src/cart.rs", "pub struct Cart", "#[derive(Clone)]\npub struct Cart", ALL),
    "a field of another type": ("src/cart.rs", "pub total: u32", "pub total: u64", ALL),
    "a public function in a module of the file": ("src/cart.rs", "    #[test]\n", "    pub fn told() {}\n    #[test]\n", 1),
    "a gate on a module of the file": ("src/cart.rs", "#[cfg(test)]\n", "#[cfg(unix)]\n", 1),
    "an alias": ("Cargo.toml", 'edition = "2021"', '[dependencies]\ncart = { package = "till" }', ALL),
    "a Rust pin": ("Cargo.toml", 'edition = "2021"', 'rust-version = "1.70"', ALL),
    "a different target": ("Cargo.toml", 'edition = "2021"', '[lib]\nname = "store"', ALL),
    "a broken manifest": ("Cargo.toml", "[package]", "[package", ALL),
    "a local version": ("Cargo.toml", "0.1.0", "0.2.0", 0),
    "a feature": ("Cargo.toml", 'edition = "2021"\n', 'edition = "2021"\n[features]\npay = []\n', ALL),
}


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The files that are read for calls."""
    files: list[str] = []
    begins = rust_calls.CallTracer.walk

    def walk(self, root, src, line0, spans, frame, units=None, **more) -> None:
        if units is not None:
            files.append(self.path)
        begins(self, root, src, line0, spans, frame, units, **more)

    monkeypatch.setattr(rust_calls.CallTracer, "walk", walk)
    return files


def _update(repo: Repo, db: Path) -> None:
    said = build(repo.path, db, incremental=True)
    assert "falling back" not in said, said  # it would build everything anew, and be right


def _shop(root: Path) -> Repo:
    repo = Repo(root / "shop")
    for path, text in PROJECT.items():
        repo.write(path, text)
    repo.commit("a shop")
    return repo


def test_shared_glob_visibility_is_rechecked_after_a_scope_edit(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    repo.write("src/lib.rs", PROJECT["src/lib.rs"] + "mod util;\n")
    repo.write("src/util.rs", "pub(super) fn answer() -> u32 { 2 }\n")
    repo.write("src/wrapper.rs", '#[path = "util.rs"] pub(crate) mod mapped;\n')
    repo.write("src/main.rs", "mod wrapper;\nfn answer() -> u32 { 1 }\nfn main() { use wrapper::mapped::*; answer(); }\n")
    before = repo.commit("share the library helper under a nested module")
    inc = tmp_path / "incremental" / "graph.db"
    build(repo.path, inc, incremental=False)

    def calls() -> set[str]:
        return {edge.target_id for edge in load(inc).get_edges(edge_type=EdgeType.CALLS, source_id="src/main.rs:main:Function")}

    assert calls() == {"src/main.rs:answer:Function"}
    repo.write("src/util.rs", "pub(crate) fn answer() -> u32 { 2 }\n")
    after = repo.commit("make that helper visible throughout its crate")
    assert len(repo.changed(before, after)) / len(repo.tracked()) < 0.3
    _update(repo, inc)
    assert calls() == {"src/util.rs:answer:Function"}
    full = tmp_path / "full" / "graph.db"
    build(repo.path, full, incremental=False)
    assert not (difference := stored_db_diff(inc, full)), difference


def test_a_macro_visibility_edit_rechecks_cross_file_glob_callers(tmp_path: Path, read: list[str]) -> None:
    repo = _shop(tmp_path)
    words = PROJECT["src/words.rs"] + "\nmacro_rules! inspect { ($n:ident, $e:expr) => { fn $n() -> u32 { $e } }; }\n"
    repo.write("src/words.rs", words)
    repo.write("src/lib.rs", PROJECT["src/lib.rs"] + "mod hidden;\n")
    repo.write("src/hidden.rs", "inspect!(inspect_data, 2);\n")
    repo.write("src/gate.rs", PROJECT["src/gate.rs"] + "\npub fn trial() { use crate::hidden::*; inspect_data(); }\n")
    before = repo.commit("define a private macro-generated helper")
    inc = tmp_path / "incremental" / "graph.db"
    build(repo.path, inc, incremental=False)
    caller = "src/gate.rs:trial:Function"

    def calls() -> set[str]:
        return {e.target_id for e in load(inc).get_edges(edge_type=EdgeType.CALLS, source_id=caller)}

    assert calls() == set()
    repo.write("src/words.rs", words.replace("{ fn $n", "{ pub fn $n"))
    after = repo.commit("expose the generated helper")
    assert len(repo.changed(before, after)) / len(repo.tracked()) < 0.3
    read.clear()
    _update(repo, inc)
    assert "src/gate.rs" in read
    assert calls() == {"src/hidden.rs:inspect_data:Function"}
    full = tmp_path / "full" / "graph.db"
    build(repo.path, full, incremental=False)
    assert not (difference := stored_db_diff(inc, full)), difference


def _kept(db: Path) -> dict:
    """What is kept for the next update, each record as what it says: a text or a tuple that stands twice in it can be one object there, or two."""

    def said(what: object, met: dict[int, int]) -> object:
        if isinstance(what, tuple):
            return [said(each, met) for each in what]
        if not isinstance(what, (dict, list, set)) and not dataclasses.is_dataclass(what):
            return what
        if id(what) in met:
            return f"the {met[id(what)]}th"
        met[id(what)] = len(met)
        if isinstance(what, Crate):
            return what.root
        if isinstance(what, Module):
            assert what.file in ("", path), "a record holds nothing of another file"
        if isinstance(what, dict):
            return [(said(key, met), said(value, met)) for key, value in what.items()]
        if isinstance(what, list):
            return [said(each, met) for each in what]
        return sorted(what) if isinstance(what, set) else (type(what).__name__, said(vars(what), met))

    kept = load(db).kept["rust"]
    records = {}
    for path, (key, text, modules) in kept["records"].items():
        what = _Reader(text, _Elsewhere().__getitem__).load()  # as long as `what` is there no other object has its id
        records[path] = key, modules, said(what, {})
    return {**kept, "heads": heads_of(kept["heads"]), "records": records}


@pytest.mark.parametrize("name", EDITS)
def test_an_edit(tmp_path: Path, read: list[str], name: str) -> None:
    path, old, new, count = EDITS[name]
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    assert len(read) == ALL
    texts = PROJECT[path], PROJECT[path].replace(old, new, 1)
    assert texts[0] != texts[1]
    for step, text in enumerate((texts[1], texts[0])):  # and back: what was kept of an update is as good as what a build keeps
        repo.write(path, text)
        _check_edit(repo, db, read, count, step)


def _check_edit(repo: Repo, db: Path, read: list[str], count: int, step: int) -> None:
    repo.commit("an edit")
    read.clear()
    _update(repo, db)
    seen = list(read)
    fresh = db.parent.parent / f"fresh{step}/graph.db"
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    assert _kept(db) == _kept(fresh)
    assert len(seen) == count, seen


def test_another_answer_of_the_manifest_is_checked_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the reader a new use for a field that used to make no difference, without changing the update."""
    original = rust_cargo._project

    def versioned(text: str) -> tuple[dict, str | None]:
        data, pin = original(text)
        if 'version = "0.2.0"' in text:
            data["package"]["name"] = "store"
        return data, pin

    monkeypatch.setattr(rust_cargo, "_project", versioned)
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    repo.write("Cargo.toml", PROJECT["Cargo.toml"].replace("0.1.0", "0.2.0"))
    build(repo.path, fresh := tmp_path / "fresh/graph.db", incremental=False)
    assert stored_db_diff(db, fresh)
    _update(repo, db)
    assert stored_db_diff(db, fresh) == ""


def test_cargo_beside_an_edit(tmp_path: Path, read: list[str]) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    lock = '[[package]]\nname = "shop"\nversion = "0.1.0"\n'
    repo.write("Cargo.lock", lock)
    repo.commit("locked")
    build(repo.path, db, incremental=False)
    path, old, new, _ = EDITS["a call in a function"]
    steps = [
        ({"Cargo.toml": PROJECT["Cargo.toml"].replace("0.1.0", "0.2.0"), "Cargo.lock": lock.replace("0.1.0", "0.2.0")}, 0),
        ({path: PROJECT[path].replace(old, new)}, 1),
        ({"Cargo.toml": PROJECT["Cargo.toml"] + 'homepage = "https://example.org"\n', path: PROJECT[path]}, 1),
        ({"Cargo.lock": lock}, 0),
        (
            {
                "Cargo.toml": PROJECT["Cargo.toml"] + '[workspace]\nmembers = ["other"]\n',
                "other/Cargo.toml": '[package]\nname = "other"\n',
                "other/src/lib.rs": "pub fn added() {}",
            },
            ALL + 1,
        ),
    ]
    for step, (edits, count) in enumerate(steps):
        for file, text in edits.items():
            repo.write(file, text)
        _check_edit(repo, db, read, count, step)


def test_a_lock_edit_checks_the_packages_used_by_the_calls_it_keeps(
    tmp_path: Path, read: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "cargo"
    monkeypatch.setenv("CARGO_HOME", str(home))
    _put(home / "registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    files = _of_another("it has it")
    wire = files["Cargo.lock"]
    other = LOCKED.format(REGISTRY).split("\n", 1)[1].replace('"wire"', '"other"')
    bumped = other.replace("1.2.0", "1.3.0")
    files["Cargo.lock"] += other
    main = files["src/main.rs"]
    files["src/bin/also.rs"] = main
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("both files ask for wire")
    build(repo.path, db, incremental=False)
    without = main.replace("wire::Sock::bind(1);", "")
    for step, (file, text, count) in enumerate(
        [
            ("Cargo.lock", wire + bumped, 0),
            ("src/main.rs", without, 1),
            ("Cargo.lock", wire + other, 0),
            ("Cargo.lock", wire.replace("1.2.0", "1.3.0") + other, 2),
            ("Cargo.lock", wire + other, 2),
            ("src/bin/also.rs", without, 1),
            ("Cargo.lock", wire.replace("1.2.0", "1.3.0") + other, 0),
        ]
    ):
        repo.write(file, text)
        _check_edit(repo, db, read, count, step)


def test_a_lock_edit_sees_a_missing_indirect_dependency_arrive(tmp_path: Path, read: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "cargo"
    monkeypatch.setenv("CARGO_HOME", str(home))
    registry = home / "registry/src/index.crates.io-1949cf8c6b5b557f"
    shop = _shop_using_wire(registry)
    (registry / "shop-3.0.0/src/lib.rs").write_text("pub use wire::Sock;")
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    files = _of_another("it has it")
    files["Cargo.toml"] = files["Cargo.toml"].replace("wire =", "shop =")
    files["src/main.rs"] = files["src/main.rs"].replace("wire::Sock", "shop::Sock")
    files["Cargo.lock"] = shop
    wire = LOCKED.format(REGISTRY)
    for path, text in files.items():
        repo.write("app/" + path, text)
    repo.write("tool/Cargo.toml", '[package]\nname = "tool"\nversion = "0.1.0"\n')
    repo.write("tool/src/main.rs", "fn main() {}")
    repo.write("tool/Cargo.lock", wire)
    repo.commit("wire is installed but only locked for the other workspace")
    build(repo.path, db, incremental=False)
    changed = wire.replace('"used"', '"odd"')
    moved = changed.replace(REGISTRY, "registry+https://example.org/index")
    for step, (path, lock, count) in enumerate(
        [
            ("tool/Cargo.lock", changed, 0),
            ("app/Cargo.lock", wire + shop, 2),
            ("app/Cargo.lock", changed + shop, 2),
            ("app/Cargo.lock", moved + shop, 2),
            ("app/Cargo.lock", moved + wire.split("\n", 1)[1].replace("1.2.0", "1.3.0") + shop, 2),
        ]
    ):
        repo.write(path, lock)
        _check_edit(repo, db, read, count, step)


def test_a_partial_update_cannot_certify_a_lock_from_an_older_graph(
    tmp_path: Path, read: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    lock = LOCKED.format(REGISTRY)
    repo.write("Cargo.lock", lock)
    repo.commit("locked")
    with monkeypatch.context() as patcher:
        patcher.setattr(rust_cargo.Cargo, "take_queries", lambda self, asked: None)
        build(repo.path, db, incremental=False)
    path, old, new, _ = EDITS["a call in a function"]
    repo.write(path, PROJECT[path].replace(old, new))
    _check_edit(repo, db, read, 1, 0)
    repo.write("Cargo.lock", lock.replace("1.2.0", "1.3.0"))
    _check_edit(repo, db, read, ALL, 1)


def test_no_cargo_answer_from_an_older_build(tmp_path: Path, read: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    with monkeypatch.context() as patcher:
        patcher.setattr(repo_files.Settings, "ask_for_update", lambda self, question, context: question(self._text))
        build(repo.path, db, incremental=False)
    repo.write("Cargo.toml", PROJECT["Cargo.toml"] + "# no proof\n")
    _check_edit(repo, db, read, ALL, 0)


#: Macros beside functions of one file: what is written in place of what, and how many files are read. `src/uses.rs` uses `filled!` of that file.
OWN = """\
use crate::cart::Cart;
use crate::pay::Pay;
pub fn calm() -> u32 { 1 }
#[macro_export]
macro_rules! filled { () => { $crate::own::Cart2 { of: Cart { total: 0 } } }; }
pub struct Cart2 { pub of: Cart }
pub struct Bag;
pub fn makes() -> u32 {
    macro_rules! inner { () => { Cart { total: 1 } }; }
    inner!().total
}
"""
BESIDE_A_MACRO = {
    "a line above them": ("{ 1 }", "{\n    1\n}", 2),
    "a line below them": ("    inner!().total", "    let of = inner!();\n    of.total", 1),
    "nothing moves": ("{ 1 }", "{ 2 }", 1),
    "other rules in a function": ("{ Cart { total: 1 } }", "{ Bag }", 1),
    "a line in the rules in a function": ("{ Cart { total: 1 } }", "{\n        Cart { total: 1 }\n    }", 1),
}


@pytest.mark.parametrize("name", BESIDE_A_MACRO)
def test_an_edit_beside_a_macro(tmp_path: Path, read: list[str], name: str) -> None:
    old, new, count = BESIDE_A_MACRO[name]
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    repo.write("src/lib.rs", PROJECT["src/lib.rs"] + "pub mod own;\npub mod uses;\n")
    repo.write("src/own.rs", OWN)
    repo.write("src/uses.rs", "use crate::cart::Cart;\npub fn uses() { filled!(); }\n")
    repo.commit("a macro")
    build(repo.path, db, incremental=False)
    for step, text in enumerate((OWN.replace(old, new, 1), OWN)):
        repo.write("src/own.rs", text)
        repo.commit("an edit")
        read.clear()
        _update(repo, db)
        seen, fresh = list(read), tmp_path / f"fresh{step}/graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""
        assert _kept(db) == _kept(fresh)
        assert len(seen) == count, seen


#: A macro whose rules name constants and types, and a file that uses it. What changes: the files written, None for one that goes.
LIMITS = """\
use crate::cart::Cart;
use crate::more::*;
pub const LEN: u32 = 1;
#[macro_export]
macro_rules! long { () => { $crate::limits::LEN + $crate::more::MOST + $crate::more::Kind { of: 1 }.of }; }
pub fn calm(cart: &Cart) -> u32 { cart.weigh() }
pub fn within() -> u32 {
    macro_rules! inner { () => { LEN + Cart::new().total }; }
    inner!()
}
"""
NAMED_IN_A_MACRO: dict[str, dict[str, str]] = {
    "a body beside it": {"src/limits.rs": LIMITS.replace("{ cart.weigh() }", "{ 2 }")},
    "a method that its file calls": {
        "src/scales.rs": "pub trait Scales { fn weigh(&self) -> u32; }\nimpl Scales for crate::cart::Cart { fn weigh(&self) -> u32 { 1 } }\n"
    },
    "a constant that was none": {"src/more.rs": "pub const MOST: u32 = 9;\n"},
    "a type that was none": {"src/more.rs": "pub struct Kind { pub of: u32 }\n"},
    "a constant that was none, in its file": {"src/limits.rs": LIMITS + "pub const MOST: u32 = 9;\n"},
}


@pytest.mark.parametrize("name", NAMED_IN_A_MACRO)
def test_what_the_rules_of_a_macro_name(tmp_path: Path, name: str) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    before = {"src/limits.rs": LIMITS, "src/more.rs": "pub fn more() {}\n", "src/scales.rs": "pub fn scales() {}\n"}
    repo.write("src/lib.rs", PROJECT["src/lib.rs"] + "pub mod limits;\npub mod more;\npub mod scales;\npub mod uses;\n")
    repo.write("src/uses.rs", "pub fn uses() -> u32 { long!() }\n")
    for path, text in before.items():
        repo.write(path, text)
    repo.commit("a macro")
    build(repo.path, db, incremental=False)
    for step, files in enumerate((NAMED_IN_A_MACRO[name], {path: before[path] for path in NAMED_IN_A_MACRO[name]})):
        for path, text in files.items():
            repo.write(path, text)
        repo.commit("an edit")
        _update(repo, db)
        fresh = tmp_path / f"fresh{step}/graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""
        assert _kept(db) == _kept(fresh)


#: A file, what it declares, and how many files are read for calls when it comes, and when it goes.
COMES_AND_GOES = {
    "a build script": ("build.rs", 'fn main() { println!("cargo:rustc-cfg=pay"); }\n', ALL + 1, ALL),
    "a function": ("src/more.rs", "pub fn more() {}\n", 1, 0),
    "a method for each type": ("src/more.rs", "pub trait More { fn pay(&self) {} }\nimpl<T: Clone> More for T {}\n", ALL + 1, ALL),
    "in its module": ("src/pay/more.rs", "impl crate::pay::Pay for u8 { fn pay(&self) -> u32 { 1 } }\n", ALL + 1, ALL),
    "blocks that are alike": (
        "src/more.rs",
        "use crate::pay::Pay;\n"
        + "".join(
            f"pub fn f{n}(x: impl Pay) {{ use crate::cart::Cart; struct In; impl In {{ fn go(&self) {{}} }} In.go(); x.pay(); }}\n"
            for n in "ab"
        ),
        1,
        0,
    ),
    "a crate of its own": ("tests/it.rs", "#[test]\nfn it() { shop::pay::start(); }\n", 1, 0),
}


@pytest.mark.parametrize("name", COMES_AND_GOES)
def test_a_file_that_comes_and_goes(tmp_path: Path, read: list[str], name: str) -> None:
    path, text, *counts = COMES_AND_GOES[name]
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    for step, count in enumerate(counts):
        if step == 0:
            repo.write(path, text)
        else:
            (repo.path / path).unlink()
        repo.commit("a file")
        read.clear()
        _update(repo, db)
        seen, fresh = list(read), tmp_path / f"fresh{step}/graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""
        assert _kept(db) == _kept(fresh)
        assert len(seen) == count, seen


def test_a_build_script_can_change_what_is_built_in_other_files(tmp_path: Path, read: list[str]) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    path = "tools/generate.rs"
    repo.write("Cargo.toml", PROJECT["Cargo.toml"] + f'build = "{path}"\n')
    repo.write(path, 'fn main() { println!("cargo:rustc-cfg=pay"); }\n')
    repo.commit("a build script outside the package root")
    build(repo.path, db, incremental=False)
    expected = set(read)
    repo.write(path, 'fn main() { println!("cargo:rustc-cfg=other"); }\n')
    repo.commit("the script changes its output")
    read.clear()
    _update(repo, db)
    assert set(read) == expected
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    assert _kept(db) == _kept(fresh)


TWO_TYPES = """\
pub mod one;
pub mod two;
pub mod a;
pub mod b;
#[cfg(feature = "rt")]
pub use one::Join;
#[cfg(not(feature = "rt"))]
pub use two::Join;
pub trait Get { fn get(&self); }
pub struct Bag<T>(T);
impl<T> Bag<T> { pub fn make() -> Bag<T> { todo!() } }
impl Get for Bag<Join> { fn get(&self) {} }
impl Get for Bag<u8> { fn get(&self) {} }
"""


def test_a_shared_type_with_two_meanings_keeps_the_order_of_a_whole_build(tmp_path: Path) -> None:
    """Both callers share the cached impl head. After an edit they must see the same choices as a fresh build."""
    user = "use crate::{Bag, Get};\npub fn go() { let b = Bag::make(); b.get(); }\n"
    files = {"src/one.rs": "pub struct Join;\n", "src/two.rs": "pub struct Join;\n", "src/a.rs": user, "src/b.rs": user}
    toml = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n'
    repo = Repo(tmp_path / "shop")
    for path, text in {"Cargo.toml": toml, "src/lib.rs": TWO_TYPES, **files}.items():
        repo.write(path, text)
    repo.commit("two callers of the same method")
    db = tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    without = "pub fn go() {}\n"
    edits = [
        ("b", user.replace("let b", "let _ = 1; let b")),
        ("a", without),
        ("a", user),
        ("b", without),
        ("b", user),
    ]
    for step, (name, source) in enumerate(edits):
        repo.write(f"src/{name}.rs", source)
        repo.commit("change who asks")
        _update(repo, db)
        fresh = tmp_path / f"fresh{step}/graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""
        assert _kept(db) == _kept(fresh)


def test_a_macro_uses_the_imports_of_the_innermost_block(tmp_path: Path) -> None:
    """Both calls see the same list of imports, but an inner glob takes precedence over an outer named import."""
    repo = Repo(tmp_path / "shop")
    repo.write("Cargo.toml", PROJECT["Cargo.toml"])
    repo.write("src/lib.rs", "#[macro_use] mod words; mod a; mod b; mod user;\n")
    repo.write("src/words.rs", "macro_rules! inner { () => { Cart { n: 1 } }; }\nmacro_rules! outer { () => { inner!() }; }\n")
    for module in ("a", "b"):
        repo.write(f"src/{module}.rs", "pub struct Cart { pub n: u32 }\n")
    repo.write("src/user.rs", "pub fn go() { use crate::b::*; use crate::a::Cart; let _ = outer!(); }\n")
    repo.commit("the named import wins")
    db, fresh = tmp_path / "updated/graph.db", tmp_path / "fresh/graph.db"
    build(repo.path, db, incremental=False)
    repo.write("src/user.rs", "pub fn go() { use crate::a::Cart; { use crate::b::*; let _ = outer!(); } }\n")
    repo.commit("the glob is closer")
    _update(repo, db)
    build(repo.path, fresh, incremental=False)
    for graph in (fresh, db):
        targets = {
            e.target_id for e in load(graph).get_edges(edge_type=EdgeType.USES_TYPE) if e.source_id == "src/words.rs:inner!:Function"
        }
        assert targets == {"src/b.rs:Cart:Class"}
    assert stored_db_diff(db, fresh) == ""
    assert _kept(db) == _kept(fresh)


def test_what_a_library_gives_out_is_looked_up_where_a_declaration_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    looked = []
    find = rust_roots._public_reach
    monkeypatch.setattr(rust_roots, "_public_reach", lambda *of: looked.append(of) or find(*of))
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    build(repo.path, db, incremental=False)
    assert "src/pay.rs:start:Function" in load(db).kept["rust"]["public"]
    for old, new, count in (("+= by;", "+= by + 1;", 0), ("pub fn new(", "fn new(", 1)):
        repo.write("src/cart.rs", PROJECT["src/cart.rs"].replace(old, new))
        repo.commit("an edit")
        looked.clear()
        _update(repo, db)
        assert len(looked) == count


def test_the_writer_orders_sets_in_declaration_fields_and_restores_their_types(monkeypatch: pytest.MonkeyPatch) -> None:
    class More(NamedTuple):
        optional: list[set[str] | None]
        pairs: set[tuple[str, int]]
        frozen: dict[str, frozenset[str]]

    monkeypatch.setitem(rust_records._ORDERED_FIELDS, More, rust_records._ordered_fields(More))
    crate = Crate("shop", "shop", "lib", "src/lib.rs", "")
    module = Module(crate, (), crate.root)
    item = Item("Cart", "struct", "cart", module)
    names = [f"word{i}" for i in range(10)]
    for owner in (module, item):
        for field in dataclasses.fields(owner):
            value = getattr(owner, field.name)
            if isinstance(value, (set, frozenset)):
                setattr(owner, field.name, type(value)(field.name + name for name in names))
    extra = More(
        [None, set()],
        {("pair" + name, 1) for name in names},
        {"empty": frozenset(), "names": frozenset("fixed" + name for name in names)},
    )
    into = io.BytesIO()
    _Writer(into, [crate]).dump((module, item, extra))
    data = into.getvalue()
    reversed_map = extra._replace(frozen=dict(reversed(extra.frozen.items())))
    other_order = io.BytesIO()
    _Writer(other_order, [crate]).dump((module, item, reversed_map))
    assert other_order.getvalue() == data
    home, symbol, other = _Reader(zlib.compress(data), [crate].__getitem__).load()

    def check(before, after):
        assert type(before) is type(after) and before == after
        if before:
            # Check the order on disk. Iteration after loading follows this process's hash seed again.
            order = [data.index((key if isinstance(key, str) else key[0]).encode()) for key in sorted(before)]
            assert order == sorted(order)

    for was, now in ((module, home), (item, symbol)):
        for field in dataclasses.fields(was):
            old = getattr(was, field.name)
            if isinstance(old, (set, frozenset)):
                check(old, getattr(now, field.name))
    assert other == extra
    for before, after in zip(extra.optional, other[0], strict=True):
        check(before, after)
    check(extra.pairs, other[1])
    for key, value in extra.frozen.items():
        check(value, other[2][key])


@pytest.fixture
def rust_sets(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "shop")
    repo.write("Cargo.toml", PROJECT["Cargo.toml"])
    repo.write(
        "src/lib.rs",
        "#[macro_use(trace, info, debug, warn, error)] extern crate log;\n"
        "pub struct Size {\n"
        + "".join(f"#[cfg(unix)] pub {k}: u32,\n#[cfg(not(unix))] pub {k}: u64,\n" for k in ("width", "height", "top", "left"))
        + "}\n"
        "pub mod cart {} pub mod pay {} pub mod bill {} pub mod orders {}\n"
        "macro_rules! items { ($($name:ident),*) => { $(pub struct $name;)* }; }\n"
        "items!(Boxed, Bag, Basket, Parcel);\n",
    )
    repo.commit("one Rust file")
    return repo


def test_no_unordered_set_reaches_the_record_writer(tmp_path: Path, rust_sets: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    # The pickler sees built-in containers here even when reducer_override would skip them.
    constructors = []

    def audit(self, obj):
        assert not isinstance(obj, (set, frozenset)), f"set outside the declared fields: {obj!r}"
        if obj is set or obj is frozenset:
            constructors.append(obj)

    monkeypatch.setattr(_Writer, "persistent_id", audit)
    build(rust_sets.path, tmp_path / "graph.db", incremental=False)
    assert set in constructors


def test_the_same_rust_rows_are_written_with_different_hash_seeds(tmp_path: Path, rust_sets: Repo) -> None:
    def rows(seed: str):
        db = tmp_path / seed / "graph.db"
        subprocess.run(
            [sys.executable, "-P", "-m", "code_intel.cli", "build", "--repo", str(rust_sets.path), "--db", str(db)],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path), "CODE_INTEL_EMBED_MODEL": "off"},
            capture_output=True,
            check=True,
            timeout=60,
        )
        with GraphStore(db) as store:
            store.init_db(read_only=True)
            return dict(store.query("SELECT name, value FROM Kept"))

    first, second = rows("1"), rows("2")
    assert "rust:file:src/lib.rs" in first
    assert first.keys() == second.keys()
    assert [name for name in first if first[name] != second[name]] == []


def test_rust_file_row_is_smaller_than_its_json(tmp_path: Path) -> None:
    repo, db = _shop(tmp_path), tmp_path / "state/graph.db"
    build(repo.path, db, incremental=False)
    path = "src/pay.rs"
    with GraphStore(db) as store:
        store.init_db(read_only=True)
        rust = store.read().kept["rust"]
        [(size, kind)] = store.query(
            "SELECT length(CAST(value AS BLOB)), typeof(value) FROM Kept WHERE name = :name", {"name": "rust:file:" + path}
        )
    # The old text stored names, not positions in the shared index, and the compressed declaration in base64.
    row = {k: rust[k][path] for k in ("records", "reads", "uses", "unplaced") if path in rust[k]}
    row["reads"] = [rust["entries"][i] for i in row["reads"]]
    text = json.dumps(row, default=lambda raw: base64.b64encode(raw).decode("ascii"))
    assert size < len(text.encode())
    assert kind == "blob"


@pytest.mark.parametrize("damaged", ["src/pay.rs", "src/words.rs:made!:Function"])
def test_a_damaged_rust_row_is_read_again_on_an_edit_elsewhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: str) -> None:
    repo, db, fresh = _shop(tmp_path), tmp_path / "updated/graph.db", tmp_path / "fresh/graph.db"
    original = storage._kept

    def truncated(graph):
        for name, value in original(graph):
            yield name, value[:-1] if name == f"rust:file:{damaged}" else value

    # Write the short row before publication, so the build still owns the graph and tries to read it.
    with monkeypatch.context() as damage:
        damage.setattr(storage, "_kept", truncated)
        build(repo.path, db, incremental=False)
    repo.write("src/cart.rs", PROJECT["src/cart.rs"].replace("+= by;", "+= by + 1;"))
    repo.commit("edit cart")
    with patch.object(Records, "written", autospec=True, side_effect=Records.written) as written:
        _update(repo, db)
    if damaged == "src/pay.rs":
        assert damaged in {call.args[1].path for call in written.call_args_list}
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    assert _kept(db) == _kept(fresh)


def test_what_an_older_version_kept_is_not_taken(tmp_path: Path, read: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, db = _shop(tmp_path), tmp_path / "updated/graph.db"
    with monkeypatch.context() as older:
        older.setattr(rust_update, "VERSION", 0)
        build(repo.path, db, incremental=False)
    for count in (ALL, 1):
        repo.write("src/cart.rs", PROJECT["src/cart.rs"].replace("+= by;", f"+= by + {count};"))
        repo.commit("an edit")
        read.clear()
        _update(repo, db)
        assert len(read) == count, read


def test_adding_a_previously_missing_trait_method_retraces_the_caller(tmp_path: Path, read: list[str]) -> None:
    repo = Repo(tmp_path / "shop")
    files = {
        "Cargo.toml": PROJECT["Cargo.toml"],
        "src/lib.rs": "pub mod traits; pub mod caller; pub mod other;",
        "src/traits.rs": "pub trait Tag {} pub struct Cart; impl Tag for Cart {}",
        "src/caller.rs": "use crate::traits::{Cart, Tag}; pub fn call(cart: &Cart) { cart.mark(); }",
        "src/other.rs": "pub struct Other; impl Other { pub fn mark(&self) {} } pub fn call(other: &Other) { other.mark(); }",
    }
    for file, text in files.items():
        repo.write(file, text)
    repo.commit("the caller's receiver has no mark method")
    db, fresh = tmp_path / "updated/graph.db", tmp_path / "fresh/graph.db"
    build(repo.path, db, incremental=False)
    graph = load(db)
    caller = "src/caller.rs:call:Function"
    assert not any(edge.source_id == caller for edge in graph.get_edges(edge_type=EdgeType.CALLS))
    kept = graph.kept["rust"]
    assert [rust_update.METHODS, "mark"] in [kept["entries"][index] for index in kept["reads"]["src/caller.rs"]]

    repo.write("src/traits.rs", files["src/traits.rs"].replace("pub trait Tag {}", "pub trait Tag { fn mark(&self) {} }"))
    repo.commit("give Tag a default mark method")
    read.clear()
    _update(repo, db)
    assert "src/caller.rs" in read
    assert "src/other.rs" not in read
    assert {edge.target_id for edge in load(db).get_edges(edge_type=EdgeType.CALLS) if edge.source_id == caller} == {
        "src/traits.rs:Tag.mark:Method"
    }
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    assert _kept(db) == _kept(fresh)


TOWN = {
    "Cargo.toml": '[package]\nname = "town"\nversion = "0.1.0"\nedition = "2021"\n[features]\nrt = []\n',
    "src/lib.rs": "pub mod types;\npub mod traits;\npub mod made;\npub mod front;\npub mod uses;\npub mod other;\npub mod vain;\n",
    "src/types.rs": """\
pub struct Cart { pub total: u32 }
impl Cart { pub fn add(&self) {} }
pub type Alias = Cart;
pub struct Lone;
impl Lone { pub fn alone(&self) {} }
pub enum Kind { A, B }
pub fn plain() -> Lone { Lone }
""",
    "src/traits.rs": """\
use crate::types::{Cart as Basket, Lone};
pub trait Tag { fn tag(&self) {} }
pub trait Named { fn name(&self); }
impl Named for Lone { fn name(&self) {} }
use self::Tag as Label;
impl Label for Lone {}
""",
    "src/made.rs": "use crate::types::Cart;\npub fn make() -> Cart { Cart { total: 0 } }\n",
    "src/front.rs": "pub use crate::types::*;\npub use crate::made::make as fresh;\n",
    "src/uses.rs": """\
use crate::front::fresh;
use crate::traits::{Named, Tag};
pub fn go() { fresh().tag(); fresh().add(); fresh().name(); }
""",
    "src/other.rs": "use crate::front::{plain, Kind};\npub fn stay() { plain().alone(); let _ = Kind::A; }\n",
    "src/vain.rs": "pub fn try_it() { crate::types::missing(); helper(); }\n",
}
#: What another file gets, and which files are read for calls after it besides that one.
FAR: dict[str, tuple[str, str, str, set[str]]] = {
    "a name that was asked in vain": ("src/types.rs", "pub fn plain", "pub fn missing() {}\npub fn plain", {"vain"}),
    "a function that nobody asked": ("src/types.rs", "pub fn plain", "pub fn unasked() {}\npub fn plain", set()),
    "an impl of a trait for an alias": (
        "src/types.rs",
        "pub struct Lone;",
        "impl crate::traits::Tag for Alias {}\npub struct Lone;",
        {"uses", "traits"},
    ),
    "an impl of a trait under another name": (
        "src/traits.rs",
        "impl Named for Lone",
        "impl Tag for Basket {}\nimpl Named for Lone",
        {"uses", "types"},
    ),
    "an impl that goes": ("src/traits.rs", "impl Named for Lone { fn name(&self) {} }\n", "", {"other", "types"}),
    "a method of a type": (
        "src/types.rs",
        "pub fn alone(&self) {}",
        "pub fn alone(&self) {}\n    pub fn two(&self) {}",
        {"other", "traits"},
    ),
    "a method that a type has itself now": (
        "src/types.rs",
        "pub fn add(&self) {}",
        "pub fn add(&self) {}\n    pub fn tag(&self) {}",
        {"uses"},
    ),
    "a result": ("src/made.rs", "-> Cart {", "-> Option<Cart> {", {"uses"}),
    "where a use leads": ("src/front.rs", "make as fresh", "made_up as fresh", {"uses"}),
    "a variant": ("src/types.rs", "enum Kind { A, B }", "enum Kind { B }", {"other"}),
    "a trait's method more": ("src/traits.rs", "fn name(&self); }", "fn name(&self); fn alone(&self) {} }", {"other"}),
    "a supertrait from outside": ("src/traits.rs", "pub trait Named {", "pub trait Named: std::fmt::Debug {", {"other", "types"}),
    "a use by which an impl names its type": (
        "src/traits.rs",
        "use crate::types::{Cart as Basket, Lone};",
        "use crate::types::{Cart as Basket, Cart as Lone};",
        {"uses", "other", "types"},
    ),
    "an alias that goes": ("src/types.rs", "pub type Alias = Cart;\n", "", {"uses"}),
    "a method of a trait with two names": (
        "src/traits.rs",
        "pub trait Tag { fn tag(&self) {} }",
        "pub trait Tag { fn tag(&self) {} fn add(&self) {} }",
        set(),
    ),
    "a glob": ("src/front.rs", "pub use crate::types::*;\n", "pub use crate::types::*;\npub use crate::traits::*;\n", {"all"}),
    "an impl for each type": ("src/traits.rs", "pub trait Named", "impl<T: Clone> Tag for T {}\npub trait Named", {"all"}),
    "an impl for a type without a name": ("src/traits.rs", "pub trait Named", "impl Tag for [u8] {}\npub trait Named", {"all"}),
    "a gate on a module": ("src/lib.rs", "pub mod made;", '#[cfg(feature = "rt")]\npub mod made;', {"all"}),
    "a field": ("src/types.rs", "pub total: u32", "pub total: u64", {"made", "uses"}),
}


@pytest.mark.parametrize("name", FAR)
def test_what_a_declaration_says_to_other_files(tmp_path: Path, read: list[str], name: str) -> None:
    path, old, new, others = FAR[name]
    repo, db = Repo(tmp_path / "town"), tmp_path / "updated/graph.db"
    for file, text in TOWN.items():
        repo.write(file, text)
    repo.commit("a town")
    build(repo.path, db, incremental=False)
    everything = set(read)
    texts = TOWN[path], TOWN[path].replace(old, new, 1)
    assert texts[0] != texts[1]
    for step, text in enumerate((texts[1], texts[0])):
        repo.write(path, text)
        repo.commit("an edit")
        read.clear()
        _update(repo, db)
        fresh = tmp_path / f"fresh{step}/graph.db"
        seen = set(read)
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""
        assert _kept(db) == _kept(fresh)
        assert seen - {path} == (everything - {path} if others == {"all"} else {f"src/{other}.rs" for other in others} - {path})


def test_an_update_revisits_a_vec_loop_after_the_element_source_changes(tmp_path: Path, read: list[str]) -> None:
    repo = _shop(tmp_path)
    repo.write("src/cart.rs", PROJECT["src/cart.rs"] + "pub struct Parcel;\nimpl Parcel { pub fn add(&mut self, _: u32) {} }\n")
    repo.write(
        "src/gate.rs",
        PROJECT["src/gate.rs"]
        + """
pub fn from_list() {
    let value = crate::pay::start();
    for mut item in vec![value] { item.add(1); }
}
""",
    )
    before = repo.commit("iterate the factory result")
    inc = tmp_path / "incremental" / "graph.db"
    build(repo.path, inc, incremental=False)
    source = "src/gate.rs:from_list:Function"

    def receiver_calls(db: Path) -> set[str]:
        return {e.target_id for e in load(db).get_edges(edge_type=EdgeType.CALLS, source_id=source) if e.target_id.endswith(".add:Method")}

    assert receiver_calls(inc) == {"src/cart.rs:Cart.add:Method"}
    repo.write(
        "src/pay.rs", PROJECT["src/pay.rs"].replace("start() -> Cart { made!() }", "start() -> crate::cart::Parcel { crate::cart::Parcel }")
    )
    after = repo.commit("change the factory result type")
    assert len(repo.changed(before, after)) / len(repo.tracked()) < 0.3
    read.clear()
    _update(repo, inc)
    assert "src/gate.rs" in read
    assert receiver_calls(inc) == {"src/cart.rs:Parcel.add:Method"}
    full = tmp_path / "full" / "graph.db"
    build(repo.path, full, incremental=False)
    assert not (difference := stored_db_diff(inc, full)), difference
