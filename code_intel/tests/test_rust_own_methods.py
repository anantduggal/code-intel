"""A type of another crate has methods itself, and Rust takes these before the ones that the project gives it: `Arc::new(..)` runs std's."""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import pipeline
from code_intel.constants import MAY_RUN, EdgeType
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.revisions import graph_dir
from code_intel.tests.differential import Repo, build, load, run_replay, stored_db_diff
from code_intel.tests.graph_fixture import build_graph
from pipeline.fingerprint import BuildManifest
from pipeline.languages import rust_crate_source, rust_heads, rust_own_methods
from pipeline.languages.rust_crate_source import CrateSource, SourceFile, files_of

pytest.importorskip("tree_sitter_rust")

LIST_TOOL = Path(__file__).parents[2] / "tools" / "rust_std_methods.py"
needs_rustc = pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'
HEAD = """\
#![allow(warnings)]
use std::{cell::Cell, collections::HashMap, num::NonZeroU32, sync::{atomic::*, Arc, Mutex}};
#[derive(Clone, Default)] struct Fx;
impl std::hash::BuildHasher for Fx { type Hasher = std::collections::hash_map::DefaultHasher; fn build_hasher(&self) -> Self::Hasher { Default::default() } }
type Map = HashMap<u8, u8, Fx>;
struct Hold(Vec<u8>); impl std::ops::Deref for Hold { type Target = Vec<u8>; fn deref(&self) -> &Vec<u8> { &self.0 } }
trait Event {} struct Click; impl Event for Click {}
"""
MAKE = "trait Make {{ fn new() -> Self; }} impl Make for {0} {{ fn new() -> Self {{ ours(); {1} }} }}\n"
CREATOR = "trait Creator { fn new(n: u8) -> Self; } impl Creator for Arc<Mutex<u8>> { fn new(n: u8) -> Self { ours(); Arc::from(Mutex::from(n)) } }\n"
EMPTY = "trait IsEmpty {{ fn is_empty({1}) -> bool; }} impl{2} IsEmpty for {0} {{ fn is_empty({1}) -> bool {{ ours(); true }} }}\n"
LOCK = "trait Lock {{ fn lock(&self) -> u8; }} impl Lock for {0} {{ fn lock(&self) -> u8 {{ ours(); 1 }} }}\n"
#: What stands beside it, what `run` does, and how sure the link to the project's method is; None: it has none, std's own runs.
PROGRAMS: dict[str, tuple[str, str, float | None]] = {
    "a function by the type": (CREATOR, "let a = Arc::new(1u8);", None),
    "the same handed over": (CREATOR, "let a = Some(1u8).map(Arc::new);", None),
    "asked of the trait": (CREATOR, "let a: Arc<Mutex<u8>> = Creator::new(1);", 1.0),
    "as the trait": (CREATOR, "let a = <Arc<Mutex<u8>> as Creator>::new(1);", 1.0),
    "a function that std has not": (CREATOR.replace(" new(", " fresh("), "let a = Arc::<Mutex<u8>>::fresh(1);", 1.0),
    "std has it for another hasher": (MAKE.format("Map", "HashMap::with_hasher(Fx)"), "let a = Map::new();", 1.0),
    "the same, written": (MAKE.format("HashMap<u8, u8, Fx>", "HashMap::with_hasher(Fx)"), "let a = HashMap::<u8, u8, Fx>::new();", 1.0),
    "for the hasher of std": (
        MAKE.format("HashMap<u8, u8, Fx>", "HashMap::with_hasher(Fx)"),
        "let a: HashMap<u8, u8> = HashMap::new();",
        None,
    ),
    "a method": (EMPTY.format("Vec<u8>", "&self", ""), "let v: Vec<u8> = Vec::new(); v.is_empty();", None),
    "a method by its path": (EMPTY.format("Vec<u8>", "&self", ""), "let v: Vec<u8> = Vec::new(); Vec::is_empty(&v);", None),
    "a method of every type": (EMPTY.format("T", "&self", "<T>"), "let v: Vec<u8> = Vec::new(); v.is_empty();", None),
    "ours comes first by value": (EMPTY.format("Vec<u8>", "self", ""), "let v: Vec<u8> = Vec::new(); v.is_empty();", 0.8),
    "behind our own Deref": (EMPTY.format("Vec<u8>", "&self", ""), "let h = Hold(vec![]); h.is_empty();", None),
    "std has it on the slice": (
        EMPTY.format("Vec<u8>", "&self", "").replace("is_empty", "first"),
        "let v: Vec<u8> = vec![1]; v.first();",
        0.8,
    ),
    "behind an Arc": (LOCK.format("Mutex<u8>"), "let m: Arc<Mutex<u8>> = Arc::new(Mutex::new(1)); m.lock();", None),
    "std has a function of that name, no method": (
        LOCK.format("Arc<Mutex<u8>>").replace("lock(", "strong_count("),
        "let m: Arc<Mutex<u8>> = Arc::new(Mutex::new(1)); m.strong_count();",
        0.8,
    ),
    "the same, and ours is behind the Arc": (
        "struct Chan; impl Chan { fn strong_count(&self) -> usize { ours(); 1 } }\n",
        "let c = Arc::new(Chan); c.strong_count();",
        0.8,
    ),
    "the same, by the path": (
        "struct Chan; impl Chan { fn strong_count(&self) -> usize { ours(); 1 } }\n",
        "let c = Arc::new(Chan); Arc::strong_count(&c);",
        None,
    ),
    "std has it for what can be copied": (
        "trait Peek { fn get(&self) -> u8; } impl Peek for Cell<String> { fn get(&self) -> u8 { ours(); 1 } }\n",
        "let c: Cell<String> = Cell::new(String::new()); c.get();",
        MAY_RUN,  # `Cell<&String>` has it
    ),
    "std has it for this one, which can be copied": (
        "trait Peek { fn get(&self) -> u8; } impl Peek for Cell<u8> { fn get(&self) -> u8 { ours(); 1 } }\n",
        "let c: Cell<u8> = Cell::new(1); c.get();",
        None,
    ),
    "std has it for what is cloned, and ours is": (
        "trait Fill { fn resize(&mut self, n: usize, of: Click2); } #[derive(Clone)] struct Click2; "
        "impl Fill for Vec<Click2> { fn resize(&mut self, n: usize, of: Click2) { ours(); } }\n",
        "let mut v: Vec<Click2> = Vec::new(); v.resize(1, Click2);",
        None,
    ),
    "the same, and ours is not": (
        "trait Fill { fn resize(&mut self, n: usize, of: Click); } "
        "impl Fill for Vec<Click> { fn resize(&mut self, n: usize, of: Click) { ours(); } }\n",
        "let mut v: Vec<Click> = Vec::new(); v.resize(1, Click);",
        MAY_RUN,
    ),
    "ours on an atomic": (
        "trait Bump { fn bump(&self); } impl Bump for AtomicU64 { fn bump(&self) { ours(); } }\n",
        "let a = AtomicU64::new(1); a.bump();",
        0.8,
    ),
    "ours for a number that is not zero": (
        "struct Way; impl From<Way> for NonZeroU32 { fn from(_: Way) -> Self { ours(); NonZeroU32::MIN } }\n",
        "let a = NonZeroU32::from(Way);",
        1.0,
    ),
    "std has it on an atomic": (
        "trait Load { fn load(&self, o: Ordering) -> u64; } impl Load for AtomicU64 { fn load(&self, o: Ordering) -> u64 { ours(); 1 } }\n",
        "let a = AtomicU64::new(1); a.load(Ordering::SeqCst);",
        None,
    ),
    "ours on the Arc": (LOCK.format("Arc<Mutex<u8>>"), "let m: Arc<Mutex<u8>> = Arc::new(Mutex::new(1)); m.lock();", 0.8),
    "std has it for a Box of Any": (
        "trait Down { fn downcast(self) -> u8; } impl Down for Box<dyn Event> { fn downcast(self) -> u8 { ours(); 1 } }\n",
        "let b: Box<dyn Event> = Box::new(Click); b.downcast();",
        0.8,
    ),
    "std has it for an Option of a reference": (
        "trait Take { fn cloned(self) -> u8; } impl Take for Option<u8> { fn cloned(self) -> u8 { ours(); 1 } }\n",
        "let o: Option<u8> = Some(1); o.cloned();",
        MAY_RUN,  # our types do not say if an argument is a reference
    ),
    "std's is not stable": (
        "trait Zip { fn zip_with(self, b: Option<u8>, f: fn(u8, u8) -> u8); } "
        "impl Zip for Option<u8> { fn zip_with(self, b: Option<u8>, f: fn(u8, u8) -> u8) { ours(); } }\n",
        "let o: Option<u8> = Some(1); o.zip_with(Some(2), |a, b| a + b);",
        0.8,
    ),
}


def _ours(root: Path, files: dict[str, str]) -> float | None:
    """How sure the link from `run` to a method that calls `ours` is."""
    graph = build_graph(root, {"Cargo.toml": MANIFEST, **files})
    lines = files["src/main.rs"].splitlines()
    found = [
        edge.confidence
        for kind in (EdgeType.CALLS, EdgeType.REFERENCES)
        for edge in graph.get_edges(edge_type=kind)
        if edge.source_id == "src/main.rs:run:Function"
        and edge.target_id.endswith(":Method")
        and (target := graph.get_node(edge.target_id)) is not None
        and "ours()" in lines[(target.start_line or 1) - 1]
    ]
    of_a_trait = [
        edge.confidence
        for edge in graph.get_edges(edge_type=EdgeType.CALLS)
        if edge.source_id == "src/main.rs:run:Function" and ":Creator.new:" in edge.target_id
    ]
    return max([*found, *of_a_trait], default=None)


def _source(beside: str, body: str) -> str:
    return f'{HEAD}fn ours() {{ println!("ours"); }}\n{beside}fn run() {{ {body} }}\nfn main() {{ run(); }}\n'


@needs_rustc
@pytest.mark.parametrize("name", PROGRAMS)
def test_the_method_that_runs(tmp_path: Path, name: str) -> None:
    beside, body, sure = PROGRAMS[name]
    source = _source(beside, body)
    (tmp_path / "main.rs").write_text(source)
    subprocess.run(["rustc", "--edition", "2021", "-o", str(tmp_path / "main"), str(tmp_path / "main.rs")], check=True, timeout=60)
    runs_ours = "ours" in subprocess.run([str(tmp_path / "main")], capture_output=True, text=True, check=True).stdout
    assert runs_ours == (sure is not None)
    assert _ours(tmp_path / "graph", {"src/main.rs": source}) == sure


OTHER = {
    "wire/src/lib.rs": "#[macro_use] mod rules;\npub mod net;\npub mod made;\npub mod one;\npub mod other;\n"
    'mod system; mod json;\nmacro_rules! include_proto { ($p:tt) => { include!(concat!(env!("OUT_DIR"), $p)); } }\n'
    'within_feature! { pub mod late; }\n#[cfg(feature = "far")] mod more;\npub mod short { pub use crate::one::{Twin as Double, *}; pub use super::other; }\npub use net::Sock;\n',
    "wire/src/rules.rs": """\
macro_rules! give { ($t:ident) => { impl $t { pub fn hidden(&self) {} } } }
macro_rules! give_all { ($($t:ident)*) => { $(give!($t);)* } }
macro_rules! close { ($t:ident) => { impl Close for $t { fn close(&self) {} } } }
macro_rules! within { ($($all:tt)*) => { $($all)* } }
macro_rules! within_feature { ($($item:item)*) => { $( #[cfg(feature = "late")] $item )* } }
macro_rules! perhaps { (now $($all:tt)*) => { $($all)* }; ($($all:tt)*) => {} }
macro_rules! more { () => { pub fn extra(&self) {} } }
""",
    "wire/src/late.rs": "pub struct Late;\nimpl Late { pub fn soon() {} }\n",
    "wire/src/more.rs": """\
use crate::net::Sock;
impl Sock { pub fn far(n: u8) {} }
#[cfg(test)] mod tests { use super::*; checks! { fn holds(of: Sock) -> bool { true } } impl Sock { pub fn tried(n: u8) {} } }
""",
    "wire/src/system.rs": """\
#![allow(unused)]
type Sock = i32;
fn open_it(s: Sock) {}
impl crate::net::Sock { pub fn mark(n: u8) {} }
""",
    "wire/src/json.rs": '#![cfg(feature = "json")]\nuse crate::net::Sock;\nuse std::fmt;\nimpl Sock { pub fn told(n: u8) {} }\n',
    "wire/src/one.rs": "pub struct Sock;\npub struct Twin;\nimpl Twin { pub fn first() {} }\n",
    "wire/src/other.rs": "pub struct Twin;\nimpl Twin { pub fn second() {} }\n",
    "wire/src/net.rs": """\
pub struct Sock;
impl Sock {
    // fn close() is not here, "fn close(" neither
    pub fn bind(n: u8) -> Sock { Sock }
    pub fn send<'a, T: Into<u8>>(&'a self, of: T) {}
    pub(crate) fn inner(n: u8) {}
    #[cfg(feature = "fast")] pub fn quick(n: u8) {}
}
pub struct TcpStream;
pub trait Close { fn close(&self); }
close!(Sock);
pub struct Of<T>(T);
impl Of<[u8; 4]> { pub fn four() {} }
impl Of<u8> { pub fn byte() {} }
impl<T> Of<T> { pub fn size(&self) {} }
pub struct Server<F>(F);
type Bytes = Of<u32>;
impl Bytes { pub fn first(n: u8) {} }
type Shared = Sock;
impl Shared { pub fn shared(n: u8) {} }
use Sock as Renamed;
impl Renamed { pub fn renamed(n: u8) {} }
impl<F: Fn(&u8) -> u8> Server<F> where F: for<'a> Same<'a> { pub fn serve() {} }
pub fn free() {}
""",
    "wire/src/made.rs": """\
pub struct Made; give!(Made);
pub type Result<T> = std::result::Result<T, Odd>; pub struct Odd;
struct TcpStream;
enum Inside { Session }
pub struct Handed; give_all!(Handed);
pub struct Full; impl Full { more!(); }
within! { pub struct Inside; impl Inside { pub fn bind() {} } }
perhaps! { impl Inside { pub fn left_out() {} } }
#[derive(Getters)] pub struct Derived;
#[cfg_attr(feature = "odd", derive(odd::Getters))] pub struct Maybe;
#[cfg_attr(feature = "used", derive(used::Getters))] pub struct Used;
#[cfg(unix)] pub struct Either; #[cfg(unix)] impl Either { pub fn left() {} }
#[cfg(windows)] pub struct Either; #[cfg(windows)] impl Either { pub fn left() {} }
""",
}
#: What the project's trait gives, for which type, how it is used, and how sure its link is where the source of the crate is there.
OF_OTHERS = {
    "it has it": ("Sock", "bind", "wire::Sock::bind(1);", None),
    "it has it, by a module": ("Sock", "bind", "wire::net::Sock::bind(1);", None),
    "it has it as a method": ("Sock", "send", "s.send(1u8);", None),
    "beside another type of its name, by its path": ("Sock", "mark", "wire::Sock::mark(1);", None),
    "in a file that a feature brings": ("Sock", "told", "wire::Sock::told(1);", MAY_RUN),
    "by an alias for one argument": ("net::Of<u16>", "first", "wire::net::Of::<u16>::first(1);", MAY_RUN),
    "it has it by an alias": ("Sock", "shared", "wire::Sock::shared(1);", None),
    "it has it by the name of a use": ("Sock", "renamed", "wire::Sock::renamed(1);", None),
    "it has none": ("Sock", "open", "wire::Sock::open(1);", 1.0),
    "it has none, a method": ("Sock", "flush", "s.flush(1u8);", 0.8),
    "it has a function of that name, no method": ("Sock", "bind", "s.bind(1u8);", 0.8),
    "only a trait's": ("Sock", "close", "wire::Sock::close(1);", 1.0),
    "only a function beside it": ("Sock", "free", "wire::Sock::free(1);", 1.0),
    "a macro writes one of that name": ("made::Made", "hidden", "wire::made::Made::hidden(1);", MAY_RUN),
    "a macro that hands it to another": ("made::Handed", "hidden", "wire::made::Handed::hidden(1);", MAY_RUN),
    "a macro in its impl": ("made::Full", "extra", "wire::made::Full::extra(1);", MAY_RUN),
    "a macro around it": ("made::Inside", "open", "wire::made::Inside::open(1);", 1.0),
    "a macro around it, and it has it": ("made::Inside", "bind", "wire::made::Inside::bind(1);", None),
    "a macro that can leave it out": ("made::Inside", "left_out", "wire::made::Inside::left_out(1);", MAY_RUN),
    "none that another crate can call": ("Sock", "inner", "wire::Sock::inner(1);", 1.0),
    "a feature has it": ("Sock", "quick", "wire::Sock::quick(1);", MAY_RUN),
    "another type of that name has it": ("one::Twin", "second", "wire::one::Twin::second(1);", 1.0),
    "this one of two has it": ("one::Twin", "first", "wire::one::Twin::first(1);", None),
    "it has it for another argument": ("net::Of<u16>", "byte", "wire::net::Of::<u16>::byte(1);", 1.0),
    "it has it for this argument": ("net::Of<u8>", "byte", "wire::net::Of::<u8>::byte(1);", None),
    "it has it for an array": ("net::Of<[u8; 4]>", "four", "wire::net::Of::four(1);", None),
    "it asks much of its parameter": ("net::Server<u8>", "serve", "wire::net::Server::serve(1);", None),
    "a derive of a crate that the build has not": ("made::Maybe", "open", "wire::made::Maybe::open(1);", 1.0),
    "a derive of one that it has": ("made::Used", "open", "wire::made::Used::open(1);", MAY_RUN),
    "a feature that it asks for": ("Sock", "far", "wire::Sock::far(1);", None),
    "only in its tests": ("Sock", "tried", "wire::Sock::tried(1);", 1.0),
    "in a module that a feature brings": ("late::Late", "soon", "wire::late::Late::soon(1);", None),
    "by a glob": ("one::Twin", "first", "wire::short::Twin::first(1);", None),
    "the module by its name": ("other::Twin", "second", "wire::short::other::Twin::second(1);", None),
    "one for each system": ("made::Either", "open", "wire::made::Either::open(1);", 1.0),
    "a derive can write more": ("made::Derived", "open", "wire::made::Derived::open(1);", MAY_RUN),
}
WEB = MANIFEST.replace('"t"', '"web"')
LOCKED = 'version = 4\n[[package]]\nname = "wire"\nversion = "1.2.0"\nsource = "{0}"\ndependencies = ["used"]\n'
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"


@pytest.mark.parametrize(
    "beside", ['#[path = "../made/x.rs"] mod x;', 'include!("../made/x.rs");', 'include!(concat!(env!("OUT_DIR"), "/x.rs"));']
)
def test_code_that_stands_where_nobody_looks(tmp_path: Path, beside: str) -> None:
    _put(tmp_path)
    assert CrateSource(files_of(tmp_path), lambda _gate: None).impls(("one", "Twin"), "third") == [()]
    (tmp_path / "src/one.rs").write_text(f"{beside}\npub struct Twin;\n")
    assert CrateSource(files_of(tmp_path), lambda _gate: None).impls(("one", "Twin"), "third") is None


def test_a_type_that_another_package_of_the_workspace_hands_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    for name, sure in (("it has it", None), ("it has none", 1.0)):
        files = _of_another(name)
        web = {"web/Cargo.toml": f'{WEB}[dependencies]\nwire = "1"\n'}
        files |= {**web, "web/src/lib.rs": "pub use wire::Sock;\n"}
        files["Cargo.toml"] = f'[workspace]\nmembers = ["web"]\n{MANIFEST}[dependencies]\nweb = {{ path = "web" }}\n'
        files["src/main.rs"] = files["src/main.rs"].replace("wire::Sock", "web::Sock")
        assert _ours(tmp_path / name, files) == sure


def _shop_using_wire(registry: Path) -> str:
    _put(registry / "wire-1.2.0")
    (registry / "shop-3.0.0/src").mkdir(parents=True)
    (registry / "shop-3.0.0/Cargo.toml").write_text('[package]\nname = "shop"\nversion = "3.0.0"\n[dependencies]\nwire = "1"\n')
    return f'[[package]]\nname = "shop"\nversion = "3.0.0"\nsource = "{REGISTRY}"\ndependencies = ["wire 1.2.0"]\n'


def test_a_type_that_a_crate_has_from_another(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`shop::Sock` is wire's, in the version that shop gets."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f"
    shop = _shop_using_wire(registry)
    for lib, path in (("pub use wire::Sock;", "Sock"), ("mod web;", None), ("pub use wire::net;", "net::Sock")):
        (registry / "shop-3.0.0/src/lib.rs").write_text(lib + "\n")
        for name, sure in (("it has it", None), ("it has none", 1.0)):
            files = _of_another(name)
            files["Cargo.toml"] = files["Cargo.toml"].replace("wire =", "shop =")
            files["Cargo.lock"] += shop
            files["src/main.rs"] = files["src/main.rs"].replace("wire::Sock", f"shop::{path or 'Sock'}")
            assert _ours(tmp_path / f"{path}-{name}", files) == (sure if path is not None else MAY_RUN)


#: What the module with the impl brings in, what that of the call does, what it calls, and how sure the link is where the crate's source is here.
BY_A_GLOB: dict[str, tuple[str, str, str, float | None]] = {
    "the impl by its name": ("use wire::net::Sock;", "use wire::net::*;", "Sock::bind(1u8);", None),
    "a method, the impl by its name": ("use wire::net::Sock;", "use wire::net::*;", "s.send(1u8);", None),
    "it has none": ("use wire::net::Sock;", "use wire::net::*;", "Sock::open(1u8);", 1.0),
    "a module that a glob brings": ("use wire::net::Sock;", "use wire::*;", "net::Sock::bind(1u8);", None),
    "by its name out of the prelude": ("use crate::prelude::Sock;", "use crate::prelude::Sock;", "Sock::bind(1u8);", None),
    "a name of std out of the prelude": ("use crate::prelude::TcpStream;", "use crate::prelude::TcpStream;", "t.try_clone();", 0.8),
    "a prelude of the project": ("use wire::net::Sock;", "use crate::prelude::Sock;", "Sock::bind(1u8);", None),
    "the prelude in the path": ("use wire::net::Sock;", "use crate::prelude;", "prelude::Sock::bind(1u8);", None),
    "both by the prelude": ("use crate::prelude::*;", "use crate::prelude::*;", "Sock::bind(1u8);", None),
    "both by a glob, a name of std": ("use wire::net::*;", "use wire::net::*;", "t.try_clone();", 0.8),
    "both by a glob of std": ("use std::net::*;", "use std::net::*;", "t.try_clone();", None),
    "by its name, and a glob beside it": (
        "use std::net::TcpStream;",
        "use std::net::TcpStream;\nuse wire::net::*;",
        "t.try_clone();",
        None,
    ),
}


@pytest.mark.parametrize("name", BY_A_GLOB)
@pytest.mark.parametrize("is_here", [True, False], ids=["the source is here", "it is not"])
def test_a_name_that_a_glob_brings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, is_here: bool) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    if is_here:
        _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    of_the_impl, of_the_call, body, sure = BY_A_GLOB[name]
    method, of = ("try_clone", "TcpStream") if "try_clone" in body else (re.findall(r"(\w+)\(", body)[0], "Sock")
    takes = "n: u8" if "::" in body else "&self, n: u8" if of == "Sock" else "&self"
    impl = f"{of_the_impl}\nfn ours() {{}}\npub trait Net {{ fn {method}({takes}); }}\nimpl Net for {of} {{ fn {method}({takes}) {{ ours(); }} }}\n"
    call = f"use crate::ext::Net;\n{of_the_call}\npub fn run(s: &Sock, t: &TcpStream) {{ {body} }}\n"
    files = {"src/main.rs": "mod prelude;\nmod ext;\nmod user;\nfn main() {}\n", "src/prelude.rs": "pub use wire::net::*;\n"}
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), **files, "src/ext.rs": impl, "src/user.rs": call})
    found = [
        e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "src/user.rs:run:Function" and ">." in e.target_id
    ]
    is_of_std = "std" in of_the_impl
    assert found == ([sure] if sure is not None else []) if is_here or is_of_std else found == [MAY_RUN]


#: What the file of the call brings in, what it does, and how sure its link is; `Made` and `Sock` are types that a macro of the project writes.
MADE_BY_A_MACRO: dict[str, tuple[str, str, float]] = {
    "by its name beside a glob": ("use crate::pb::{Made, Make};\nuse wire::net::*;", "Made::fresh();", 1.0),
    "a method of it": ("use crate::pb::{Made, Make};\nuse wire::net::*;", "let m: Made = todo!(); m.go();", 0.8),
    "the glob has one of its name, too": ("use crate::pb::{Sock, Make};\nuse wire::net::*;", "Sock::bind();", 1.0),
    "by its module": ("use crate::pb::{self, Make};\nuse wire::net::*;", "pb::Sock::bind();", 1.0),
    "a value of it": ("use crate::pb::{self, Make};\nuse wire::net::*;", "pb::sock().go();", MAY_RUN),
}


@pytest.mark.parametrize("is_here", [True, False], ids=["the source is here", "it is not"])
@pytest.mark.parametrize("name", MADE_BY_A_MACRO)
def test_a_type_of_the_project_beside_a_glob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, is_here: bool) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    if is_here:
        _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    of_the_call, body, sure = MADE_BY_A_MACRO[name]
    impls = "".join(f"impl Make for {of} {{ fn fresh() {{}} fn bind() {{}} fn go(&self) {{}} }}\n" for of in ("Made", "Sock"))
    pb = f"make_types!(Made Sock);\npub trait Make {{ fn fresh(); fn bind(); fn go(&self); }}\n{impls}pub fn sock() -> Sock {{ todo!() }}\n"
    files = {
        "src/main.rs": "mod pb;\nmod user;\nfn main() {}\n",
        "src/pb.rs": pb,
        "src/user.rs": f"{of_the_call}\npub fn run() {{ {body} }}\n",
    }
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), **files})
    found = [
        e.confidence
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == "src/user.rs:run:Function" and "as Make>." in e.target_id
    ]
    assert found == [sure if is_here or name != "a value of it" else 0.8]


#: The `use`s and impls, what is called, and the lines of the impls whose methods it can be, with how sure that is.
SEVERAL_TYPES: dict[str, tuple[str, str, dict[int, float]]] = {
    "two impls, the project's is meant": (
        "impl Ours for wire::net::Sock { fn bind() {} fn send(&self) {} }",
        "use crate::pb::Sock;",
        {2: 0.8},
    ),
    "two impls, the crate's is meant": ("impl Ours for wire::net::Sock { fn bind() {} fn send(&self) {} }", "use wire::net::Sock;", {}),
    "a cfg picks the type, one has it": (
        "",
        "#[cfg(windows)] use wire::net::Sock;\n#[cfg(not(windows))] use wire::one::Sock;",
        {2: MAY_RUN},
    ),
    "a cfg picks the type, the other way": (
        "",
        "#[cfg(windows)] use wire::one::Sock;\n#[cfg(not(windows))] use wire::net::Sock;",
        {2: MAY_RUN},
    ),
}


@pytest.mark.parametrize("name", SEVERAL_TYPES)
def test_a_name_that_can_be_several_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    beside, of_the_call, sure = SEVERAL_TYPES[name]
    other = "wire::one::Sock" if "cfg" in name else "crate::pb::Sock"
    ext = f"pub trait Ours {{ fn bind(); fn send(&self); }}\nimpl Ours for {other} {{ fn bind() {{}} fn send(&self) {{}} }}\n{beside}\n"
    files = {"src/main.rs": "mod pb;\nmod ext;\nmod user;\nfn main() {}\n", "src/pb.rs": "make_types!(Sock);\n", "src/ext.rs": ext}
    for at, body in enumerate(("Sock::bind();", "s.send();")):
        user = f"use crate::ext::Ours;\n{of_the_call}\npub fn run(s: &Sock) {{ {body} }}\n"
        graph = build_graph(tmp_path / str(at), {**_of_another("it has it"), **files, "src/user.rs": user})
        calls = [
            e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "src/user.rs:run:Function" and "as Ours>." in e.target_id
        ]
        found = {node.start_line: e.confidence for e in calls if (node := graph.get_node(e.target_id)) is not None}
        assert found == {line: 1.0 if c == 0.8 and at == 0 else c for line, c in sure.items()}


#: What the crate writes, what is called on its type in a path, and how sure the link to the project's method is: `one` stands in the impl for `4` or `u8`.
BY_AN_ARGUMENT: dict[str, tuple[str, str, float | None]] = {
    "a number that is another one": ("", "wire::Fix::<5>::one();", MAY_RUN),
    "a number that is that one": ("", "wire::Fix::<4>::one();", MAY_RUN),
    "a method for all numbers": ("", "wire::Fix::<5>::all();", None),
    "nothing written": ("", "wire::Of::one();", None),
    "a type to find out": ("", "wire::Of::<_>::one();", MAY_RUN),
    "a default of the alias": ("pub type By<T = u16> = Of<T>;", "wire::By::one();", MAY_RUN),
    "an alias that hands it on": ("pub type By<T = u16> = Of<T>;", "wire::By::<u8>::one();", None),
    "an alias that hands another one on": ("pub type By<T = u16> = Of<T>;", "wire::By::<u16>::one();", 1.0),
    "a number by an alias": ("pub type By<const N: usize> = Fix<N>;", "wire::By::<5>::one();", MAY_RUN),
    "a list of its own": (
        "pub struct Vec<T>(T);\nimpl Of<Vec<u8>> { pub fn all() {} }",
        "wire::Of::<std::vec::Vec<u8>>::all();",
        MAY_RUN,
    ),
    "std's list": ("impl Of<Vec<u8>> { pub fn all() {} }", "wire::Of::<Vec<u8>>::all();", None),
    "a type of a third crate": ("use used::Bytes;\nimpl Of<Bytes> { pub fn all() {} }", "wire::Of::<other::Bytes>::all();", MAY_RUN),
    "a default behind it": (
        "pub struct Def<T, S = u16>(T, S);\nimpl<T> Def<T, u8> { pub fn one() {} }",
        "wire::Def::<u8>::one();",
        MAY_RUN,
    ),
    "a number by a use": ("pub mod by { pub use super::Fix as By; }", "wire::by::By::<5>::one();", MAY_RUN),
}


@pytest.mark.parametrize("name", BY_AN_ARGUMENT)
def test_a_method_for_one_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    crate = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
    _put(crate)
    more, call, sure = BY_AN_ARGUMENT[name]
    wire = "pub struct Fix<const N: usize>;\nimpl Fix<4> { pub fn one() {} }\nimpl<const N: usize> Fix<N> { pub fn all() {} }\n"
    wire += f"pub struct Of<T>(T);\nimpl Of<u8> {{ pub fn one() {{}} }}\n{more}\n"
    (crate / "src/lib.rs").write_text(wire)
    of = call.removeprefix("wire::").split("::<")[0].removesuffix("::one();")
    impl = (
        f"impl<const N: usize> Ours for wire::{of}<N> {{ fn one() {{}} fn all() {{}} }}"
        if "Fix" in more + call
        else f"impl<T> Ours for wire::{of}<T> {{ fn one() {{}} fn all() {{}} }}"
    )
    text = f"trait Ours {{ fn one(); fn all(); }}\n{impl}\nfn run() {{ {call} }}\nfn main() {{}}\n"
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), "src/main.rs": text})
    assert [e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)] == ([sure] if sure else [])


def test_a_value_of_one_of_two_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`prelude::Sock` is written where `ext.rs` stands, and where the call stands nobody can say which `Sock` that is. That wire's has `send` itself
    takes the one impl away and does not make the other one, for the type of a macro, surer than it was."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    ext = "use crate::prelude;\npub trait Ours { fn send(&self); }\nimpl Ours for crate::pb::Sock { fn send(&self) {} }\n"
    ext += "impl Ours for prelude::Sock { fn send(&self) {} }\npub fn value() -> prelude::Sock { todo!() }\n"
    files = {
        "src/main.rs": "mod pb;\nmod prelude;\nmod ext;\nmod user;\nfn main() {}\n",
        "src/pb.rs": "make_types!(Sock);\n",
        "src/ext.rs": ext,
    }
    files |= {
        "src/prelude.rs": "pub use wire::net::*;\n",
        "src/user.rs": "use crate::ext::Ours;\npub fn run() { crate::ext::value().send(); }\n",
    }
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), **files})
    calls = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if "as Ours>." in e.target_id]
    assert {node.start_line: e.confidence for e in calls if (node := graph.get_node(e.target_id)) is not None} == {3: MAY_RUN}


def test_a_type_that_a_package_has_in_another_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`web` has wire 1.2.0, which has `send`, and hands it on; the project beside it has wire 0.9.0, which has not."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f"
    _put(registry / "wire-1.2.0")
    _put(registry / "wire-0.9.0", "0.9.0")
    (registry / "wire-0.9.0/src/net.rs").write_text("pub struct Sock;\nimpl Sock { pub fn newer(&self) {} }\n")
    lock = LOCKED.format(REGISTRY) + LOCKED.format(REGISTRY).replace("1.2.0", "0.9.0").removeprefix("version = 4\n")
    lock += "".join(
        f'[[package]]\nname = "{n}"\nversion = "0.1.0"\ndependencies = ["wire {v}"]\n' for n, v in (("t", "0.9.0"), ("web", "1.2.0"))
    )
    root = f'[workspace]\nmembers = ["web"]\n{MANIFEST}[dependencies]\nweb = {{ path = "web" }}\nwire = "0.9"\n'
    web = {"web/Cargo.toml": f'{WEB}[dependencies]\nwire = "1"\n', "web/src/lib.rs": "pub use wire::net::Sock;\n"}
    text = "use web::Sock;\ntrait Ours { fn send(&self); fn newer(&self); }\nimpl Ours for Sock { fn send(&self) {} fn newer(&self) {} }\n"
    text += "fn one(s: &Sock) { s.send(); }\nfn two(s: &Sock) { s.newer(); }\nfn main() {}\n"
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": root, "Cargo.lock": lock, **web, "src/main.rs": text})
    assert [(e.source_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS)] == [("two", 0.8)]


def test_a_type_of_a_macro_in_the_file_of_a_glob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The crate has a Session only as a variant of its own, so its glob brings none. Without the source nobody can say."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    text = "use wire::net::*;\nmake_types!(Session);\nimpl From<u8> for Session { fn from(n: u8) -> Self { todo!() } }\nfn run() { Session::from(1u8); }\nfn main() {}\n"
    for at, sure in enumerate((MAY_RUN, 1.0)):
        graph = build_graph(tmp_path / str(at), {**_of_another("it has it"), "src/main.rs": text})
        assert [e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)] == [sure]
        _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")


def test_a_value_of_a_type_that_has_another_s_name_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The field's type is one that a macro of the project writes; the `Sock` that the caller knows by its name is the crate's, which has `send`."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    pb = "make_types!(Sock);\npub struct Hold { pub sock: Sock }\npub trait Ours { fn send(&self); }\nimpl Ours for Sock { fn send(&self) {} }\n"
    user = "use crate::pb::{Hold, Ours};\nuse wire::net::Sock;\npub fn run(h: &Hold, s: &Sock) { h.sock.send(); }\npub fn other(s: &Sock) { s.send(); }\n"
    files = {"src/main.rs": "mod pb;\nmod user;\nfn main() {}\n", "src/pb.rs": pb, "src/user.rs": user}
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), **files})
    assert [(e.source_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS)] == [("run", 0.8)]


def test_a_result_of_a_crate_is_the_one_of_std(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`pub type Result<T> = std::result::Result<T, Odd>;`, and a private type of a crate brings no name."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    text = "use wire::made::*;\nuse std::net::*;\ntrait Log { fn log(self); fn try_clone(&self); }\n"
    text += "impl<T, E> Log for Result<T, E> { fn log(self) {} fn try_clone(&self) {} }\nimpl Log for TcpStream { fn log(self) {} fn try_clone(&self) {} }\n"
    text += "fn one(r: Result<u8>) { r.log(); }\nfn two(t: &TcpStream) { t.try_clone(); }\nfn main() {}\n"
    graph = build_graph(tmp_path / "graph", {**_of_another("it has it"), "src/main.rs": text})
    assert [(e.source_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS)] == [("one", 0.8)]


#: What another crate, web, shows of wire's types; the name there; the one that the impl writes; and how sure the link is where wire has no such method.
BY_AN_ALIAS: dict[str, tuple[str, str, str]] = {
    "the same name": ("pub type Sock = wire::Sock;", "Sock", "Sock"),
    "the same name, in a module": ("pub mod net { pub type Sock = wire::net::Sock; }\npub use net::Sock;", "Sock", "Sock"),
    "the same name, by a use": ("use wire::net;\npub type Sock = net::Sock;", "Sock", "Sock"),
    "with an argument": ("pub type Of<T = u8> = wire::net::Of<T>;", "Of", "net::Of<u8>"),
    "an alias of an alias": ("mod low { pub type Sock = wire::Sock; }\npub type Sock = low::Sock;", "Sock", "Sock"),
}


@pytest.mark.parametrize("name", BY_AN_ALIAS)
def test_a_type_that_a_crate_has_by_an_alias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """`pub type Request<T = Body> = http::Request<T>;`, as axum has it."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f"
    _put(registry / "wire-1.2.0")
    shown, by, of = BY_AN_ALIAS[name]
    (registry / "web-3.0.0/src").mkdir(parents=True)
    (registry / "web-3.0.0/src/lib.rs").write_text(shown + "\n")
    (registry / "web-3.0.0/Cargo.toml").write_text('[package]\nname = "web"\nversion = "3.0.0"\n[dependencies]\nwire = "1"\n')
    lock = LOCKED.format(REGISTRY) + f'[[package]]\nname = "web"\nversion = "3.0.0"\nsource = "{REGISTRY}"\ndependencies = ["wire"]\n'
    toml = f'{MANIFEST}[dependencies]\nwire = "1"\nweb = "3"\n'
    has = "send" if by == "Sock" else "size"
    for method, sure in ((has, None), ("weight", 0.8)):
        text = f"trait Ours {{ fn {method}(&self); }}\nimpl Ours for wire::{of} {{ fn {method}(&self) {{}} }}\nfn run(s: &web::{by}) {{ s.{method}(); }}\nfn main() {{}}\n"
        graph = build_graph(tmp_path / method, {"Cargo.toml": toml, "Cargo.lock": lock, "src/main.rs": text})
        assert [e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)] == ([sure] if sure else [])


@pytest.mark.parametrize("arg", ["u8", "u16", "std::vec::Vec<u8>", "fn() -> u8"])
def test_an_alias_that_writes_an_argument_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arg: str) -> None:
    """`byte` stands in the impl for `Of<u8>` alone: `pub type Fixed = Of<u16>;` is not known to have it, and not known to have none. `nobody` stands
    in none, whatever the argument is."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f"
    _put(registry / "wire-1.2.0")
    (registry / "web-3.0.0/src").mkdir(parents=True)
    (registry / "web-3.0.0/src/lib.rs").write_text(f"pub type Fixed = wire::net::Of<{arg}>;\n")
    (registry / "web-3.0.0/Cargo.toml").write_text('[package]\nname = "web"\nversion = "3.0.0"\n[dependencies]\nwire = "1"\n')
    lock = LOCKED.format(REGISTRY) + f'[[package]]\nname = "web"\nversion = "3.0.0"\nsource = "{REGISTRY}"\ndependencies = ["wire"]\n'
    text = "use web::Fixed;\ntrait Make { fn byte(); fn nobody(); }\nimpl Make for Fixed { fn byte() {} fn nobody() {} }\n"
    text += "fn one() { Fixed::byte(); }\nfn two() { Fixed::nobody(); }\nfn main() {}\n"
    toml = f'{MANIFEST}[dependencies]\nwire = "1"\nweb = "3"\n'
    graph = build_graph(tmp_path / "graph", {"Cargo.toml": toml, "Cargo.lock": lock, "src/main.rs": text})
    assert {e.source_id.split(":")[1]: e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)} == {"one": MAY_RUN, "two": 1.0}


#: The `[features]` of the project, the `cfg` of the call, and how sure the link is: wire has `quick` with its feature `fast`.
BY_A_FEATURE: dict[str, tuple[str, str, float | None]] = {
    "by default": ('default = ["net"]\nnet = ["wire/fast"]\n', "", None),
    "at once by default": ('default = ["wire/fast"]\n', "", None),
    "of an optional one": ('default = ["net"]\nnet = ["wire?/fast"]\n', "", None),
    "not by default, and the call needs it": ('net = ["wire/fast"]\n', '#[cfg(feature = "net")] ', None),
    "one that turns it on": ('all = ["net"]\nnet = ["wire/fast"]\n', '#[cfg(all(unix, feature = "all"))] ', None),
    "not by default": ('net = ["wire/fast"]\n', "", MAY_RUN),
    "not by default, one of two": ('net = ["wire/fast"]\nweb = []\n', '#[cfg(any(feature = "net", feature = "web"))] ', MAY_RUN),
}


@pytest.mark.parametrize("name", BY_A_FEATURE)
def test_a_feature_that_the_project_turns_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    features, gate, sure = BY_A_FEATURE[name]
    files = _of_another("a feature has it")
    files["Cargo.toml"] += f"[features]\n{features}"
    files["src/main.rs"] = files["src/main.rs"].replace("fn run(", f"{gate}fn run(")
    assert _ours(tmp_path / "graph", files) == sure


def test_a_wrapper_of_a_crate_has_methods_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`web::Data<Cart>` likely derefs to its Cart; what Data has itself comes first, and its source says what that is."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    text = "use wire::Data;\nstruct Cart;\nimpl Cart { fn get(&self) {} fn total(&self) {} }\ntrait Mine { fn mine(&self); }\n"
    text += "impl<T> Mine for Data<T> { fn mine(&self) {} }\nfn own(d: Data<Cart>) { d.get(); }\nfn behind(d: Data<Cart>) { d.total(); }\n"
    text += "fn ours(d: Data<Cart>) { d.mine(); }\nfn main() {}\n"
    for at, wanted in enumerate(({"own": MAY_RUN, "behind": MAY_RUN, "ours": MAY_RUN}, {"behind": MAY_RUN, "ours": 0.8})):
        graph = build_graph(tmp_path / str(at), {**_of_another("it has it"), "src/main.rs": text})
        assert {e.source_id.split(":")[1]: e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS)} == wanted
        lib = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
        _put(lib)
        (lib / "src/lib.rs").write_text("pub struct Data<T>(T);\nimpl<T> Data<T> { pub fn get(&self) {} }\n")


def test_a_type_that_a_macro_of_the_project_writes(tmp_path: Path) -> None:
    """No crate has it, whatever a test beside it brings in: `include_proto!` writes the module."""
    pb = "make_protocol!();\npub use codegen::*;\nfn ours() {}\nimpl From<u8> for Session { fn from(n: u8) -> Self { ours(); todo!() } }\n"
    inside = "mod tests { use super::*; use wire::prelude::*; pub fn run() { Session::from(1u8); } }\n"
    outside = "pub fn run() { crate::pb::other::Session::from(1u8); }\n"
    graph = build_graph(
        tmp_path,
        {**_of_another("it has it"), "src/main.rs": "mod pb;\nmod user;\nfn main() {}\n", "src/pb.rs": pb + inside, "src/user.rs": outside},
    )
    assert [e.confidence for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "src/pb.rs:tests.run:Function"] == [1.0]


def test_an_update_sees_what_cargo_fetches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing in the code of the project changes, and its graph does: as in a whole build after each step."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry, checkouts = (
        tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f",
        tmp_path / "home/git/checkouts/wires-aa11bb22cc33dd44",
    )
    of_a_commit = LOCKED.format("git+https://example.org/of/wires.git?branch=main#0123456789abcdef0123456789abcdef01234567")

    def note(step: str, act: Callable[[Repo], None]) -> tuple[str, Callable[[Repo], None]]:
        def run(repo: Repo) -> None:
            act(repo)
            repo.write("NOTES.md", f"{step}\n")

        return step, run

    steps = [
        note("cargo fetches it", lambda _repo: _put(registry / "wire-1.2.0")),
        note("cargo's folder is emptied", lambda _repo: shutil.rmtree(tmp_path / "home")),
        note("it is a commit now, which is not here", lambda repo: repo.write("Cargo.lock", of_a_commit)),
        note("cargo fetches that", lambda _repo: _put(checkouts / "0123456/wire")),
    ]
    found = []
    for step in run_replay(tmp_path, steps, initial_files=_of_another("it has it")):
        assert step.incremental_path_taken
        assert (step.name, step.db_diff, step.strict) == (step.name, "", [])
        found.append(
            [edge.confidence for edge in step.full.iter_edges() if edge.type is EdgeType.CALLS and edge.target_id.endswith("bind:Method")]
        )
    assert found == [[], [MAY_RUN], [MAY_RUN], []]


def test_a_type_that_the_crate_shows_by_another_name(tmp_path: Path) -> None:
    _put(tmp_path)
    source = CrateSource(files_of(tmp_path), lambda _gate: None)
    assert [len(impls) for impls in source.impls(("short", "Double"), "first") or ()] == [1]
    assert source.impls(("short", "Double"), "second") == [()]
    assert source.impls(("short", "Nowhere"), "first") is None


@pytest.mark.parametrize("path", [("Nowhere",), ("nowhere", "Twin"), ("Gone",)], ids=["a type", "a module", "a type that each names"])
def test_modules_that_hand_each_other_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: tuple[str, ...]) -> None:
    """As in opendal: each of 12 modules has a `pub use` of each other one. Where all the ways are gone one by one it does not end, so it is stopped."""
    modules = [f"m{n}" for n in range(12)]
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("".join(f"pub mod {name};\npub use {name}::*;\n" for name in modules))
    for name in modules:
        others = "".join(f"pub use crate::{other}::*;\npub use crate::{other}::Gone;\n" for other in modules if other != name)
        (tmp_path / f"src/{name}.rs").write_text(f"{others}pub struct Of{name};\nimpl Of{name} {{\n    pub fn first(&self) {{}}\n}}\n")
    source, asked, uses = CrateSource(files_of(tmp_path), lambda _gate: None), [], CrateSource._uses

    def counted(self: CrateSource, module: tuple[str, ...], name: str, *, is_public: bool = True) -> list:
        asked.append((module, name))
        assert len(asked) < 2000, "the same ways are gone again and again"
        return uses(self, module, name, is_public=is_public)

    monkeypatch.setattr(CrateSource, "_uses", counted)
    assert source.impls(path, "first") is None
    assert len(source.impls(("Ofm7",), "first") or ()) == 1


def test_each_name_leads_its_own_way(tmp_path: Path) -> None:
    """Two modules, each with a `Twin`, and two types stand behind one and the same module: what the one leads to is not said of the other."""
    body = "    impl {0} {{\n        pub fn {1}(&self) {{}}\n    }}\n"
    deep = "".join(
        f"pub mod {at} {{\n    pub struct Twin;\n    pub struct {of};\n{body.format('Twin', at)}{body.format(of, at)}}}\n"
        for at, of in (("one", "One"), ("two", "Two"))
    )
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("mod deep;\npub mod front;\n")
    (tmp_path / "src/deep.rs").write_text(f"{deep}pub mod types {{\n    pub use super::one::One;\n    pub use super::two::Two;\n}}\n")
    (tmp_path / "src/front.rs").write_text("pub use crate::deep::one;\npub use crate::deep::two;\npub use crate::deep::types::*;\n")
    source = CrateSource(files_of(tmp_path), lambda _gate: None)
    has = {
        path: [name for name in ("one", "two") if source.impls(("front", *path), name) != [()]]
        for path in (("one", "Twin"), ("two", "Twin"), ("One",), ("Two",))
    }
    assert has == {("one", "Twin"): ["one"], ("two", "Twin"): ["two"], ("One",): ["one"], ("Two",): ["two"]}


def test_the_link_says_why_it_is_not_certain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    for name in ("it has none", "it has none, a method"):
        graph = build_graph(tmp_path / name, _of_another(name))
        assert [edge.metadata["receiver"] for edge in graph.get_edges(edge_type=EdgeType.CALLS) if edge.confidence == MAY_RUN] == ["unread"]


def _two_versions(registry: Path) -> str:
    _put(registry / "wire-1.2.0")
    _put(registry / "wire-0.9.0", "0.9.0")
    (registry / "wire-0.9.0/src/net.rs").write_text("pub struct Sock;\n")
    older = LOCKED.format(REGISTRY).replace("1.2.0", "0.9.0").removeprefix("version = 4\n")
    asks = '[[package]]\nname = "t"\nversion = "0.1.0"\ndependencies = ["wire {0}"]\n'
    return LOCKED.format(REGISTRY) + older + asks


def test_the_version_is_the_one_of_the_package_that_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another package brings an older one in, which has no such method."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    registry = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f"
    lock = _two_versions(registry)
    for version, sure in (("1.2.0", None), ("0.9.0", 1.0)):
        files = _of_another("it has it")
        files["Cargo.lock"] = lock.format(version)
        assert _ours(tmp_path / version, files) == sure


def test_an_update_uses_the_selected_cargo_home_and_locked_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither folder changes when the home switches. Then both versions stay installed when the lock changes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "empty"))
    registry = tmp_path / ".cargo/registry/src/index.crates.io-1949cf8c6b5b557f"
    lock = _two_versions(registry)
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    files = _of_another("it has it")
    files["Cargo.lock"] = lock.format("1.2.0")
    files["src/bin/other.rs"] = "fn main() {}"
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("two versions")

    def calls() -> list[float]:
        return [e.confidence for e in load(db).get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("bind:Method")]

    build(repo.path, db, incremental=False)
    assert calls() == [MAY_RUN]
    monkeypatch.delenv("CARGO_HOME")
    for step, (path, text, expected) in enumerate(
        [
            ("Cargo.toml", files["Cargo.toml"] + "# same settings\n", []),
            ("Cargo.lock", lock.format("0.9.0"), [1.0]),
            ("src/bin/other.rs", "fn main() { let _n = 2; }", [1.0]),
            ("Cargo.toml", files["Cargo.toml"], [MAY_RUN]),
        ]
    ):
        if step == 3:
            (registry / "wire-0.9.0").rename(tmp_path / "gone")
        repo.write(path, text)
        assert "falling back" not in build(repo.path, db, incremental=True)
        assert calls() == expected
        build(repo.path, fresh := tmp_path / f"fresh{step}/graph.db", incremental=False)
        assert stored_db_diff(db, fresh) == ""


@pytest.mark.parametrize("change", ["removed", "another home", "upgrade"])
def test_an_update_keeps_the_folders_of_calls_it_keeps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    """An unrelated edit leaves a call alone. The next edit must see that its crate is no longer installed."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    installed = tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
    _put(installed)
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    files = _of_another("it has it")
    for path, text in files.items():
        repo.write(path, text)
    other = "src/bin/other.rs"
    repo.write(other, files["src/main.rs"])  # two files asking about the same installed source
    repo.commit("a call and a second binary")
    with monkeypatch.context() as old:
        if change == "upgrade":
            old.setattr(pipeline, "GRAPH_FORMAT", pipeline.GRAPH_FORMAT - 1)
        build(repo.path, db, incremental=False)

    def calls(path: Path) -> list[float]:
        return [e.confidence for e in load(path).get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("bind:Method")]

    def edit(file: str, text: str, *, upgrade: bool = False) -> None:
        repo.write(file, text)
        output = build(repo.path, db, incremental=True)
        if upgrade:
            assert "different format" in output
        else:
            assert "falling back" not in output

    edit(other, files["src/main.rs"].replace("wire::Sock::bind(1);", ""), upgrade=change == "upgrade")
    manifest = BuildManifest.load(graph_dir(db))
    assert manifest is not None and str(installed) in manifest.looked_for.folders_on_disk(repo.path)
    assert calls(db) == []
    if change != "another home":
        installed.rename(tmp_path / "gone")
    else:
        monkeypatch.setenv("CARGO_HOME", str(tmp_path / "empty"))
    if change != "another home":
        edit(other, files["src/main.rs"].replace("wire::Sock::bind(1);", "let _n = 3;"))
    else:
        assert "falling back" not in build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert calls(fresh) == [MAY_RUN]
    assert calls(db) == calls(fresh)
    assert stored_db_diff(db, fresh) == ""

    # When the last user goes away, a later install is no reason to rebuild.
    edit("src/main.rs", files["src/main.rs"].replace("wire::Sock::bind(1);", ""))
    manifest = BuildManifest.load(graph_dir(db))
    assert manifest is not None
    assert not any(language == "rust" for language, folder in manifest.looked_for.folders)


def test_the_editor_and_review_use_the_crate_in_their_cargo_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shell, editor = tmp_path / "shell", tmp_path / "editor"
    relative = "registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
    installed = editor / ".cargo" / relative
    monkeypatch.setenv("HOME", str(editor))
    monkeypatch.setenv("CARGO_HOME", str(shell))
    _put(shell / relative)
    _put(installed)
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    for path, text in _of_another("it has it").items():
        repo.write(path, text)
    repo.commit("a locked dependency")
    build(repo.path, db, incremental=False)
    original = graph_dir(db)
    manifest = BuildManifest.load(original)
    assert manifest is not None

    # Warm the editor's note in each home. The second editor must now watch its own installation.
    def ask_twice() -> None:
        messages: list[str] = []
        up_to_date(db, repo.path, tell=messages.append)
        hits: list[object] = []
        up_to_date(db, repo.path, tell=messages.append, saw=hits.append)
        assert hits and not messages

    ask_twice()
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "empty"))
    messages: list[str] = []
    up_to_date(db, repo.path, tell=messages.append)
    assert messages
    monkeypatch.delenv("CARGO_HOME")
    ask_twice()
    build(repo.path, db, incremental=True)
    assert graph_dir(db) == original
    assert str(installed) in manifest.looked_for.folders_on_disk(repo.path)
    assert not manifest.looked_for.changed_folders(None, external_only=True)

    # The directory and manifest alone are not proof that Cargo has finished unpacking the source.
    source, aside = installed / "src/net.rs", tmp_path / "aside"
    source.rename(aside)
    messages.clear()
    up_to_date(db, repo.path, tell=messages.append)
    assert messages
    assert manifest.looked_for.changed_folders(None, external_only=True)
    build(repo.path, db, incremental=True)
    partial = BuildManifest.load(graph_dir(db))
    assert partial is not None
    assert [e.confidence for e in load(db).get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("bind:Method")] == [MAY_RUN]
    aside.rename(source)
    assert partial.looked_for.changed_folders(None, external_only=True)
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""


def test_cargo_finishes_installing_during_the_first_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "cargo"
    monkeypatch.setenv("CARGO_HOME", str(home))
    installed = home / "registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
    _put(installed)
    source, aside = installed / "src/net.rs", tmp_path / "aside"
    source.rename(aside)
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    for path, text in _of_another("it has it").items():
        repo.write(path, text)
    repo.commit("an install in progress")

    # Cargo finishes unpacking between the first source read and publication of this graph.
    def finish(folder: Path) -> list[SourceFile]:
        files = files_of(folder)
        if folder == installed and aside.exists():
            aside.rename(source)
            (installed / ".cargo-ok").write_text('{"v":1}')
        return files

    with monkeypatch.context() as patch:
        patch.setattr(rust_own_methods, "files_of", finish)
        build(repo.path, db, incremental=False)
    partial = BuildManifest.load(graph_dir(db))
    assert partial is not None
    assert [e.confidence for e in load(db).get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("bind:Method")] == [MAY_RUN]
    assert source.is_file()
    assert partial.looked_for.changed_folders(None, external_only=True)
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""


@pytest.mark.parametrize("git", [False, True])
def test_a_completed_crate_is_checked_without_listing_or_reading_its_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: bool
) -> None:
    home = tmp_path / "cargo"
    monkeypatch.setenv("CARGO_HOME", str(home))
    files = _of_another("it has it")
    if git:
        revision = "0123456789abcdef0123456789abcdef01234567"
        place = home / "git/checkouts/wires-aa11bb22cc33dd44/0123456"
        (place / ".git").mkdir(parents=True)
        (place / ".git/HEAD").write_text(revision)
        files["Cargo.lock"] = LOCKED.format(f"git+https://example.org/of/wires.git?branch=main#{revision}")
        _put(place / "crates/wire")
    else:
        place = home / "registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0"
        _put(place)
    (place / ".cargo-ok").write_text("" if git else '{"v":1}')
    repo, db = Repo(tmp_path / "shop"), tmp_path / "updated/graph.db"
    for path, text in files.items():
        repo.write(path, text)
    repo.commit("the source is installed")
    build(repo.path, db, incremental=False)
    manifest = BuildManifest.load(graph_dir(db))
    assert manifest is not None

    with monkeypatch.context() as patch:
        listing = Path.rglob

        def checked(folder: Path, pattern: str) -> Iterator[Path]:
            assert not folder.is_relative_to(place)
            return listing(folder, pattern)

        patch.setattr(Path, "rglob", checked)
        assert not manifest.looked_for.changed_folders(None, external_only=True)
        up_to_date(db, repo.path)
        build(repo.path, db, incremental=True)
    place.rename(tmp_path / "removed")
    messages: list[str] = []
    up_to_date(db, repo.path, tell=messages.append)
    assert messages and manifest.looked_for.changed_folders(None, external_only=True)
    build(repo.path, db, incremental=True)
    fresh = tmp_path / "fresh/graph.db"
    build(repo.path, fresh, incremental=False)
    assert stored_db_diff(db, fresh) == ""
    messages.clear()
    up_to_date(db, repo.path, tell=messages.append)
    assert not messages


def _of_another(name: str) -> dict[str, str]:
    of, method, use, _sure = OF_OTHERS[name]
    takes = "&self, n: u8" if "s." in use[:2] else "n: u8"
    beside = f"trait Net {{ fn {method}({takes}); }}\nimpl Net for wire::{of} {{ fn {method}({takes}) {{ ours(); }} }}\n"
    source = f"fn ours() {{}}\n{beside}fn run(s: &wire::Sock) {{ {use} }}\nfn main() {{}}\n"
    return {
        "Cargo.toml": f'{MANIFEST}[dependencies]\nwire = {{ version = "1", features = ["far"] }}\n',
        "Cargo.lock": LOCKED.format(REGISTRY),
        "src/main.rs": source,
    }


FEATURES = """[features]
far = []
json = []
fast = []
late = []
odd = ["dep:odd"]
used = ["dep:used"]
[dependencies]
odd = { version = "1", optional = true }
used = { version = "1", optional = true }
"""


def _put(folder: Path, version: str = "1.2.0") -> None:
    for path, text in {**OTHER, "wire/Cargo.toml": f'[package]\nname = "wire"\nversion = "{version}"\n{FEATURES}'}.items():
        at = folder / path.removeprefix("wire/")
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text)


@pytest.mark.parametrize("name", OF_OTHERS)
def test_a_type_of_a_crate_whose_source_is_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.2.0")
    assert _ours(tmp_path / "graph", _of_another(name)) == OF_OTHERS[name][3]


@pytest.mark.parametrize("name", OF_OTHERS)
def test_a_type_of_a_crate_whose_source_is_not_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Nobody can say what it has: the link stays, and is not certain. The source of another version says nothing."""
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    _put(tmp_path / "home/registry/src/index.crates.io-1949cf8c6b5b557f/wire-1.1.0", "1.1.0")
    assert _ours(tmp_path / "graph", _of_another(name)) == MAY_RUN


@pytest.mark.parametrize("place", ["vendor/wire", "git"])
def test_the_source_beside_the_project_and_that_of_a_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "home"))
    files = _of_another("it has it")
    if place == "git":
        files["Cargo.lock"] = LOCKED.format("git+https://example.org/of/wires.git?branch=main#0123456789abcdef0123456789abcdef01234567")
        _put(tmp_path / "home/git/checkouts/wires-aa11bb22cc33dd44/0123456/crates/wire")
    else:
        _put(tmp_path / "graph/repo" / place)
    assert _ours(tmp_path / "graph", files) is None


@pytest.mark.parametrize(
    ("file", "text", "sure"),
    [
        ("rust-toolchain", "1.75.0\n", 1.0),
        ("rust-toolchain.toml", '[toolchain]\nchannel = "1.90"\n', None),
        ("rust-toolchain.toml", '[toolchain]\nchannel = "stable"\n', None),
        ("Cargo.toml", f'{MANIFEST}rust-version = "1.70"\n', MAY_RUN),
        ("Cargo.toml", f'{MANIFEST}rust-version = "1.85"\n', None),
    ],
    ids=["an older one", "a newer one", "stable", "at least an older one", "at least a newer one"],
)
def test_a_project_that_an_older_rust_builds_runs_its_own(tmp_path: Path, file: str, text: str, sure: float | None) -> None:
    """`Arc::new_uninit` is stable since 1.82."""
    source = _source(CREATOR.replace(" new(", " new_uninit("), "let a = Arc::new_uninit(1);")
    assert _ours(tmp_path, {file: text, "src/main.rs": source}) == sure


@needs_rustc
def test_std_has_each_method_of_the_list(tmp_path: Path) -> None:
    """rustc finds each of them on its type by the path, `<std::vec::Vec<_>>::is_empty`, with no trait in scope."""
    version = tuple(
        map(int, re.findall(r"\d+", subprocess.run(["rustc", "--version"], capture_output=True, text=True, check=True).stdout)[:2])
    )
    asked: dict[int, str] = {}
    lines = ["#![no_implicit_prelude]", "#![allow(warnings)]", "extern crate std;", "extern crate alloc;", "fn f() {"]
    path = head = ""
    for line in rust_own_methods._LIST.read_text().splitlines()[1:]:
        if not line.startswith(" "):
            path = line.split(" = ")[0]
        elif not line.startswith("    "):
            head = line.strip()
        elif (of := _as_a_path(path, head)) is not None:
            for name, _takes, since in (word.rsplit("|", 2) for word in line.split()):
                if tuple(map(int, since.split(".")[:2])) <= version:
                    lines.append(f"    let _ = <{of}>::{name};")
                    asked[len(lines)] = f"{of}::{name}"
    lines.append("    let _ = <std::sync::Arc<_>>::no_such_function;")  # rustc has come as far as this
    asked[len(lines)] = "planted"
    (tmp_path / "all.rs").write_text("\n".join([*lines, "}"]) + "\n")
    command = ["rustc", "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "all.rs")]
    said = subprocess.run(command, capture_output=True, text=True, check=False, timeout=120).stderr
    missing = {asked.get(int(m[1])) for m in re.finditer(r"error\[E0599\][^\n]*\n\s*--> [^\n]*all\.rs:(\d+):", said)}
    assert len(asked) > 3000
    assert missing - {None} == {"planted"}, sorted(filter(None, missing))[:20]


@needs_rustc
def test_the_list_is_what_the_documentation_of_this_toolchain_says() -> None:
    """Each method, how it takes its `self`, since when, and for which arguments, where rustc is the version that the list is from."""
    said = subprocess.run([sys.executable, str(LIST_TOOL), "--check"], capture_output=True, text=True, check=False, timeout=120)
    version = subprocess.run(["rustc", "--version"], capture_output=True, text=True, check=True).stdout.split()[1]
    if version != rust_own_methods._LIST.read_text().split(maxsplit=3)[2].rstrip(";"):
        pytest.skip(f"rustc {version} is another version than the list's")
    if "no documentation" in said.stdout:
        pytest.skip("the toolchain is here without its documentation")
    assert said.returncode == 0, said.stdout


@functools.cache
def _stable_names() -> dict[str, str]:
    """`Atomic<u64>` -> `std::sync::atomic::AtomicU64`: the name `Atomic` is not stable."""
    lines = (line.partition(" is ") for line in rust_own_methods._LIST.read_text().splitlines() if not line.startswith(" "))
    return {of: name for name, _is, of in lines if of}


def _as_a_path(path: str, head: str) -> str | None:
    """`<std::sync::Arc<_>>`: a type with what its impl writes for its arguments, a parameter as `_`; None for one that has no such path."""
    if path == "std::sync::atomic::Atomic":
        return _stable_names().get(head.removeprefix("impl "))
    if "::" not in path:
        return (
            path
            if re.fullmatch(r"\w+", path) and path not in ("fn",)
            else "[_]"
            if path == "[]" and "MaybeUninit" not in head and "[[" not in head
            else None
        )
    generics, _args, _is_open = rust_heads.head_of(head)
    if generics or "<" in head.removeprefix("impl"):
        return (
            None
            if re.search(r"dyn|&|\[|Pin<|RandomState|\w<\w+<", head.split("where")[0])
            else f"{path}<{', '.join('_' for _ in _args)}>"
            if _args
            else path
        )
    return path


def test_the_uses_of_a_crate_of_many_modules_are_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As in web-sys: one file has a module and a `pub use` for each type. It stands above all these modules, and was read anew for each of them."""
    names = [f"T{n}" for n in range(40)]
    (tmp_path / "src/types").mkdir(parents=True)
    (tmp_path / "src/lib.rs").write_text("mod types;\npub use types::*;\nuse types::t1::Hidden;\n")
    (tmp_path / "src/types/mod.rs").write_text("".join(f"mod {name.lower()};\npub use {name.lower()}::*;\n" for name in names))
    for name in names:
        hidden = "pub struct Hidden;\n" if name == "T1" else ""
        (tmp_path / f"src/types/{name.lower()}.rs").write_text(
            f"pub struct {name};\n{hidden}impl {name} {{\n    pub fn first(&self) {{}}\n}}\n"
        )
    source, read, uses = CrateSource(files_of(tmp_path), lambda _gate: True), [], rust_crate_source._use_paths

    def counted(tree: str, before: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], str]]:
        read.append(tree)
        return uses(tree, before)

    monkeypatch.setattr(rust_crate_source, "_use_paths", counted)
    assert [len((source.impls((name,), "first") or [()])[0]) for name in names] == [1] * len(names)
    assert source.impls(("Nowhere",), "first") is None
    assert len(read) <= 2 * (len(names) + 2), "a `use` is read once as one that is public, and once as any"


@pytest.mark.parametrize("first", ["the impl", "the path"])
def test_a_use_that_is_not_public_gives_nothing_out(tmp_path: Path, first: str) -> None:
    """`front` has an impl of a type that it names by a `use` of its own: that says whose impl it is, and not that `front::Sock` is a path. A module
    in the same file gives another `Sock` out."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text("pub mod one;\npub mod two;\npub mod front;\n")
    for name in ("one", "two"):
        (tmp_path / f"src/{name}.rs").write_text("pub struct Sock;\n")
    (tmp_path / "src/front.rs").write_text(
        "use crate::one::Sock;\nimpl Sock {\n    pub fn close(&self) {}\n}\npub mod out {\n    pub use crate::two::Sock;\n}\n"
    )
    source = CrateSource(files_of(tmp_path), lambda _gate: True)
    asked = {
        "the impl": lambda: [len((source.impls((name, "Sock"), "close") or [()])[0]) for name in ("one", "two")],
        "the path": lambda: source.has_a_type(("front", "Sock")),
    }
    said = {name: asked[name]() for name in sorted(asked, key=lambda name: name != first)}
    assert said == {"the impl": [1, 0], "the path": False}
    assert source.has_a_type(("front", "out", "Sock"))


def test_a_use_that_is_not_built_gives_nothing_out(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/lib.rs").write_text(
        "mod unix;\nmod windows;\n#[cfg(windows)]\npub use windows::Sock;\n#[cfg(windows)]\npub use windows::*;\n#[cfg(unix)]\npub use unix::*;\n"
    )
    (tmp_path / "src/unix.rs").write_text("pub struct Sock;\nimpl Sock {\n    pub fn fd(&self) {}\n}\n")
    (tmp_path / "src/windows.rs").write_text("pub struct Sock;\npub struct Handle;\n")
    source = CrateSource(files_of(tmp_path), lambda gate: gate == "cfg(unix)")
    assert [len(each) for each in source.impls(("Sock",), "fd") or ()] == [1]
    assert source.has_a_type(("Handle",)) is False
