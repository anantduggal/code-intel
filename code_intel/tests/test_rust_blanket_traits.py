"""A method that a type has only through `impl<T: Named> Tag for T` has its callers, and only where Rust runs it."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import FrameType

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.differential import Repo, build, stored_db_diff
from code_intel.tests.graph_fixture import build_graph, write_repo
from code_intel.tests.test_rust_which_method import in_no_function
from pipeline.file_walker import walk_repo
from pipeline.languages import rust_calls
from pipeline.languages.base import RepoCtx
from pipeline.languages.rust import RustPlugin
from pipeline.languages.rust_own_methods import _std_aliases, _std_types
from pipeline.symbol_table import SymbolTable

pytest.importorskip("tree_sitter_rust")

MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'
SAY = 'fn say(s: &str) { println!("{s}"); }\n'
FRUIT = """\
#[derive(Clone)] pub struct Orange;
pub struct Apple;
pub trait Named { fn name(&self) -> u8 { 1 } }
impl Named for Orange {}
impl Apple { pub fn tag(&self) { say("Apple.tag") } }
pub trait Tag { fn tag(&self); }
impl<T: Named> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }
"""
#: What is run; the methods say their own names. A second value: the link is no more than possible.
PROGRAMS = {
    "a value": (FRUIT + "fn run() { Orange.tag(); }", False),
    "an element": (FRUIT + "fn run() { let v = [Orange]; v[0].tag(); }", False),
    "a loop": (FRUIT + "fn run() { let v: Vec<Orange> = vec![Orange]; for o in &v { o.tag(); } }", False),
    "what a method gives": (FRUIT + "fn run() { let v: Vec<Orange> = vec![Orange]; v.first().unwrap().tag(); }", False),
    "behind a pointer": (FRUIT + "fn run() { let b = std::sync::Arc::new(Orange); b.tag(); }", False),
    "a method of its own": (FRUIT + "fn run() { Apple.tag(); }", False),
    "a caller that knows the bound alone": (FRUIT + "fn all<T: Named>(t: T) { t.tag(); }\nfn run() { all(Orange); }", False),
    "a bound with more in it": (FRUIT + "pub trait More: Named {}\nimpl More for Orange {}\nfn all<T: More>(t: &T) { t.tag(); }\nfn run() { all(&Orange); }", False),
    "in a where clause": (
        "struct A;\ntrait Named {}\nimpl Named for A {}\ntrait Tag { fn tag(&self); }\n"
        'impl<T> Tag for T where T: ?Sized + Named { fn tag(&self) { say("<T as Tag>.tag") } }\nfn run() { A.tag(); }',
        False,
    ),
    "a method that the trait writes": (
        'struct A;\ntrait Named {}\nimpl Named for A {}\ntrait Tag { fn tag(&self) { say("Tag.tag") } }\nimpl<T: Named> Tag for T {}\nfn run() { A.tag(); }',
        False,
    ),
    "for a reference": (
        'struct A;\ntrait Named {}\nimpl Named for A {}\ntrait Tag { fn tag(self); }\nimpl<T: Named> Tag for &T { fn tag(self) { say("<T as Tag>.tag") } }\nfn run() { (&A).tag(); }',
        False,
    ),
    "one such impl behind the other": (
        "struct A;\ntrait One {}\nimpl One for A {}\ntrait Two {}\nimpl<T: One> Two for T {}\ntrait Three { fn go(&self); }\n"
        'impl<T: Two> Three for T { fn go(&self) { say("<T as Three>.go") } }\nfn run() { A.go(); }',
        False,
    ),
    "two bounds, the other trait's method where one is not met": (
        "struct A;\nstruct B;\ntrait One {}\nimpl One for A {}\nimpl One for B {}\ntrait Two {}\nimpl Two for A {}\n"
        'trait Both { fn go(&self); }\nimpl<T: One + Two> Both for T { fn go(&self) { say("<T as Both>.go") } }\n'
        "fn run() { A.go(); }",
        False,
    ),
    "a trait of std that is derived": (
        'trait Copies { fn twice(&self); }\nimpl<T: Clone> Copies for T { fn twice(&self) { say("<T as Copies>.twice") } }\n#[derive(Clone)] struct A;\nfn run() { A.twice(); }',
        False,
    ),
    "a trait of std that the project writes": (
        "use std::fmt::{self, Display};\nstruct A;\nimpl Display for A { fn fmt(&self, _: &mut fmt::Formatter) -> fmt::Result { Ok(()) } }\n"
        'trait Rich { fn rich(&self); }\nimpl<T: Display> Rich for T { fn rich(&self) { say("<T as Rich>.rich") } }\nfn run() { A.rich(); }',
        False,
    ),
    "a bound of std on a type of std that the project gives a trait": (
        "trait Named {}\nimpl Named for str {}\ntrait Plain { fn plain(&self); }\n"
        'impl<T: AsRef<str> + ?Sized> Plain for T { fn plain(&self) { say("<T as Plain>.plain") } }\nfn run() { "a".plain(); }',
        True,
    ),
    "a number": (
        'trait Named {}\nimpl Named for u8 {}\ntrait Tag { fn tag(&self); }\nimpl<T: Named> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }\nfn run() { let n: u8 = 1; n.tag(); }',
        True,
    ),
    "a slice whose elements meet the bound": (
        "struct A;\ntrait Named {}\nimpl Named for A {}\nimpl<T: Named> Named for [T] {}\ntrait Tag { fn tag(&self); }\n"
        'impl<T: Named + ?Sized> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }\nfn all(s: &[A]) { s.tag(); }\nfn run() { all(&[A]); }',
        True,
    ),
    "for all": ('struct A;\ntrait Tap { fn tap(&self); }\nimpl<T> Tap for T { fn tap(&self) { say("<T as Tap>.tap") } }\nfn run() { A.tap(); }', False),
    "of two traits the one in scope": (
        'struct A;\nmod one { pub trait Tag { fn tag(&self); } impl<T> Tag for T { fn tag(&self) { crate::say("one.<T as Tag>.tag") } } }\n'
        'mod two { pub trait Tag { fn tag(&self); } impl<T> Tag for T { fn tag(&self) { crate::say("two.<T as Tag>.tag") } } }\n'
        "fn run() { use two::Tag as _; A.tag(); }",
        False,
    ),
    "by a glob of a prelude": (
        'struct A;\nmod one { pub trait Tag { fn tag(&self); } impl<T> Tag for T { fn tag(&self) { crate::say("one.<T as Tag>.tag") } } }\n'
        "mod prelude { pub use crate::one::Tag; }\nuse prelude::*;\nfn run() { A.tag(); }",
        False,
    ),
    "before the target of a Deref": (
        "struct In;\nimpl In { fn tag(&self) { say(\"In.tag\") } }\nstruct Out(In);\nimpl std::ops::Deref for Out { type Target = In; fn deref(&self) -> &In { &self.0 } }\n"
        'trait Named {}\nimpl Named for Out {}\ntrait Tag { fn tag(&self); }\nimpl<T: Named> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }\nfn run() { Out(In).tag(); }',
        False,
    ),
    "the target of a Deref where the bound is not met": (
        "struct In;\nimpl In { fn tag(&self) { say(\"In.tag\") } }\nstruct Out(In);\nimpl std::ops::Deref for Out { type Target = In; fn deref(&self) -> &In { &self.0 } }\n"
        'trait Named {}\nimpl Named for u8 {}\ntrait Tag { fn tag(&self); }\nimpl<T: Named> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }\nfn run() { Out(In).tag(); }',
        False,
    ),
    "std's own method": (
        'trait Named {}\ntrait Reads { fn read(&self); }\nimpl<T: Named> Reads for T { fn read(&self) { say("<T as Reads>.read") } }\n'
        "fn run() { let l = std::sync::RwLock::new(1); drop(l.read()); }",
        False,
    ),
    "std's own method beside a bound of std": (
        'trait Reads { fn read(&self); }\nimpl<T: Clone> Reads for T { fn read(&self) { say("<T as Reads>.read") } }\nfn run() { let l = std::sync::RwLock::new(1); drop(l.read()); }',
        False,
    ),
    "a type of std that the project names": (
        "use std::path::PathBuf;\ntrait Named {}\nimpl Named for PathBuf {}\ntrait Tag { fn tag(&self); }\n"
        'impl<T: Named> Tag for T { fn tag(&self) { say("<T as Tag>.tag") } }\nfn run() { let p = PathBuf::new(); p.tag(); }',
        True,
    ),
    "std's own function where the trait is for a pointer to one that has it": (
        "struct Bot;\ntrait Asks {}\nimpl Asks for Bot {}\nimpl<B: Asks> Asks for Box<B> {}\ntrait Pins { fn pin(&self); }\n"
        'impl<R: Asks> Pins for R { fn pin(&self) { say("<R as Pins>.pin") } }\nfn run() { let _ = Box::pin(async { 1 }); }',
        False,
    ),
    "a pointer to one that has it": (
        "struct Bot;\ntrait Asks {}\nimpl Asks for Bot {}\nimpl<B: Asks> Asks for Box<B> {}\ntrait Pins { fn pin(&self); }\n"
        'impl<R: Asks> Pins for R { fn pin(&self) { say("<R as Pins>.pin") } }\nfn run() { let b = Box::new(Bot); b.pin(); }',
        False,
    ),
    "std's own method where the elements do not meet the bound": (
        "struct A;\ntrait Named {}\nimpl Named for A {}\nimpl<T: Named> Named for Vec<T> {}\ntrait Tag { fn first(&self); }\n"
        'impl<T: Named> Tag for T { fn first(&self) { say("<T as Tag>.first") } }\nfn run() { let v: Vec<u8> = vec![1]; let _ = v.first(); }',
        False,
    ),
    "a list whose elements meet the bound": (
        "struct A;\ntrait Named {}\nimpl Named for A {}\nimpl<T: Named> Named for Vec<T> {}\ntrait Tag { fn first(&self); }\n"
        'impl<T: Named> Tag for T { fn first(&self) { say("<T as Tag>.first") } }\nfn run() { let v: Vec<A> = vec![A]; v.first(); }',
        True,
    ),
    "std's own method where the impl is for a list of others": (
        "trait Named {}\nimpl Named for Vec<u8> {}\ntrait Tag { fn first(&self); }\n"
        'impl<T: Named> Tag for T { fn first(&self) { say("<T as Tag>.first") } }\nfn run() { let v: Vec<u16> = vec![1]; let _ = v.first(); }',
        False,
    ),
    "by its path, of two traits the one in scope": (
        'struct A;\nmod one { pub trait Tag { fn tag(&self); } impl<T> Tag for T { fn tag(&self) { crate::say("one.<T as Tag>.tag") } } }\n'
        'mod two { pub trait Tag { fn tag(&self); } impl<T> Tag for T { fn tag(&self) { crate::say("two.<T as Tag>.tag") } } }\n'
        "fn run() { use two::Tag as _; A::tag(&A); }",
        False,
    ),
    "a function of a module of std": (
        "trait Takes { fn take(&mut self) -> u8; }\nimpl<T: Clone> Takes for T { fn take(&mut self) -> u8 { say(\"<T as Takes>.take\"); 1 } }\n"
        "fn run() { let mut n = 1u8; let _ = std::mem::take(&mut n); }",
        False,
    ),
    "std's own method beside an impl for a reference to its type": (
        "use std::sync::RwLock as Lock;\ntrait Reads { fn read(&self); }\nimpl Reads for Lock<u8> { fn read(&self) { drop(self.read()); } }\n"
        'impl<T: Reads> Reads for &T { fn read(&self) { say("<T as Reads>.read"); (**self).read() } }\nfn run() { let l: Lock<u8> = Lock::new(1); drop(l.read()); }',
        False,
    ),
}  # fmt: skip


def _program(source: str) -> str:
    return f"{SAY}{source}\nfn main() {{ run(); }}\n"


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("name", PROGRAMS)
def test_a_call_leads_to_the_method_that_runs(tmp_path: Path, name: str) -> None:
    source, possible = PROGRAMS[name]
    (tmp_path / "main.rs").write_text(_program(source))
    command = ["rustc", "--edition", "2021", "-A", "warnings", "-o", str(tmp_path / "main"), str(tmp_path / "main.rs")]
    subprocess.run(command, check=True, timeout=60)
    ran = set(subprocess.run([str(tmp_path / "main")], capture_output=True, text=True, check=True).stdout.splitlines())
    methods = set(re.findall(r'say\("(.*?)"\)', source))
    for where, asked in {"in a function": source, "in none": in_no_function(source)}.items():
        graph = build_graph(tmp_path / where, {"Cargo.toml": MANIFEST, "src/main.rs": _program(asked)})
        links = {
            named: e.confidence
            for e in graph.get_edges(edge_type=EdgeType.CALLS)
            if (named := e.target_id.split(":", 1)[1].rsplit(":", 1)[0]) in methods
        }
        assert set(links) == ran, where
        assert all((confidence <= MAY_RUN) == possible for confidence in links.values()), (where, links)


def test_what_a_type_of_another_crate_has_is_only_possible(tmp_path: Path) -> None:
    source = """\
use http::request::Parts;
use other::{Extend1, Extend2};
trait One { fn log(&self); }
impl<T: Extend1> One for T { fn log(&self) {} }
trait Two { fn log(&self); }
impl<T: Extend2> Two for T { fn log(&self) {} }
trait Three { fn alone(&self); }
impl<T: Extend1> Three for T { fn alone(&self) {} }
fn both(p: &Parts) { p.log(); }
fn single(p: &Parts) { p.alone(); }
fn by_a_path(p: &Parts) { Parts::alone(p); }
fn both_by_a_path(p: &Parts) { Parts::log(p); }
trait Four { fn called(&self); }
impl<F: Fn() -> u8> Four for F { fn called(&self) {} }
fn no_function(p: &Parts) { p.called(); }
struct Own;
fn none(o: &Own) { o.alone(); }
fn by_its_bound<T: Extend1>(t: T) { t.alone(); }
fn by_another_bound<T: Layer>(t: T) { t.alone(); }
fn main() {}
"""
    manifest = MANIFEST + '[dependencies]\nhttp = "1"\nother = "1"\n'
    graph = build_graph(tmp_path, {"Cargo.toml": manifest, "src/main.rs": source})
    links = {(e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.CALLS)}
    assert links == {
        ("both", "<T as One>.log", MAY_RUN),
        ("both", "<T as Two>.log", MAY_RUN),
        ("single", "<T as Three>.alone", MAY_RUN),
        ("by_a_path", "<T as Three>.alone", MAY_RUN),
        ("both_by_a_path", "<T as One>.log", MAY_RUN),
        ("both_by_a_path", "<T as Two>.log", MAY_RUN),
        ("by_its_bound", "<T as Three>.alone", 0.8),
    }


def test_a_function_handed_over_by_its_path(tmp_path: Path) -> None:
    source = """\
use http::request::Parts;
use other::Extend;
struct Bot;
trait Asks {}
impl Asks for Bot {}
impl<B: Asks> Asks for Box<B> {}
trait Pins { fn pin(self) -> u8; }
impl<R: Asks> Pins for R { fn pin(self) -> u8 { 1 } }
trait Logs { fn log(self) -> u8; }
impl<T: Extend> Logs for T { fn log(self) -> u8 { 1 } }
fn sure(b: Option<Bot>) { b.map(Bot::pin); }
fn possible(p: Option<Parts>) { p.map(Parts::log); }
fn of_std(n: Option<u8>) { n.map(Box::pin); }
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST + '[dependencies]\nhttp = "1"\nother = "1"\n', "src/main.rs": source})
    links = {(e.source_id.split(":")[1], e.target_id.split(":")[1], e.confidence) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert links == {("sure", "<R as Pins>.pin", 1.0), ("possible", "<T as Logs>.log", MAY_RUN)}


def test_an_update_equals_a_whole_build(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write("Cargo.toml", MANIFEST)
    repo.write("src/main.rs", _program("mod fruit;\nuse fruit::*;\nfn run() { Orange.tag(); }"))
    repo.write("src/fruit.rs", "use crate::say;\n" + FRUIT)
    repo.commit("fruit")
    db = tmp_path / "updated" / "graph.db"
    build(repo.path, db, incremental=False)
    for step, changed in enumerate(
        [FRUIT.replace("impl Named for Orange {}\n", ""), FRUIT.replace("impl<T: Named>", "impl<T: Clone>"), "\n" + FRUIT]
    ):
        repo.write("src/fruit.rs", "use crate::say;\n" + changed)
        repo.commit(f"step {step}")
        build(repo.path, db, incremental=True)
        fresh = tmp_path / f"fresh{step}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(db, fresh), step


def _apart(size: int) -> str:
    """Each type has its own trait, and each trait its own impl for a type parameter."""
    each = "struct S{0};\ntrait N{0} {{}}\nimpl N{0} for S{0} {{}}\ntrait T{0} {{ fn t{0}(&self); }}\nimpl<T: N{0}> T{0} for T {{ fn t{0}(&self) {{}} }}\nfn f{0}() {{ S{0}.t{0}(); }}\n"
    return "".join(each.format(i) for i in range(size))


def _together(size: int) -> str:
    """Each type has one and the same trait, which leads to all the impls."""
    each = "struct S{0};\nimpl Named for S{0} {{}}\ntrait T{0} {{ fn t{0}(&self); }}\nimpl<T: Named> T{0} for T {{ fn t{0}(&self) {{}} }}\nfn f{0}() {{ S{0}.t{0}(); }}\n"
    return "trait Named {}\n" + "".join(each.format(i) for i in range(size))


def _in_a_row(size: int) -> str:
    """The bound of one impl is the trait that the one before it gives."""
    each = "struct S{0};\nimpl N{0} for S{0} {{}}\ntrait N{1} {{ fn t{1}(&self); }}\nimpl<T: N{0}> N{1} for T {{ fn t{1}(&self) {{}} }}\nfn f{0}() {{ S{0}.t{1}(); }}\n"
    return "trait N0 {}\n" + "".join(each.format(i, i + 1) for i in range(size))


def _of_one_type(size: int) -> str:
    """One type has all the traits, and each leads to an impl of its own."""
    each = "trait N{0} {{}}\nimpl N{0} for S {{}}\ntrait T{0} {{ fn t{0}(&self); }}\nimpl<T: N{0}> T{0} for T {{ fn t{0}(&self) {{}} }}\nfn f{0}() {{ S.t{0}(); }}\n"
    return "struct S;\n" + "".join(each.format(i) for i in range(size))


def _of_lists(size: int) -> str:
    """The impls are for lists, each of another type."""
    each = "struct S{0};\nimpl Named for Vec<S{0}> {{}}\nfn f{0}(v: Vec<S{0}>) {{ v.tag(); }}\n"
    return "trait Named {}\ntrait Tag { fn tag(&self); }\nimpl<T: Named> Tag for T { fn tag(&self) {} }\n" + "".join(
        each.format(i) for i in range(size)
    )


def _of_one_name(size: int) -> str:
    """Each type has its own trait, and all the methods have one name."""
    each = "struct S{0};\ntrait N{0} {{}}\nimpl N{0} for S{0} {{}}\ntrait T{0} {{ fn go(&self); }}\nimpl<T: N{0}> T{0} for T {{ fn go(&self) {{}} }}\nfn f{0}() {{ S{0}.go(); }}\n"
    return "".join(each.format(i) for i in range(size))


@pytest.mark.parametrize("program", [_apart, _together, _in_a_row, _of_one_type, _of_lists, _of_one_name], ids=lambda f: f.__name__[1:])
def test_twice_as_many_impls_and_types_take_twice_the_steps(tmp_path: Path, program) -> None:
    # Loading the bundled std tables has a fixed cost. Start both sizes with the same tables loaded.
    _std_types()
    _std_aliases()

    def steps(size: int) -> int:
        root = tmp_path / str(size)
        write_repo(root, {"Cargo.toml": MANIFEST, "src/main.rs": program(size) + "fn main() {}\n"})
        graph, plugin, count = walk_repo(root, frozenset({".rs", ".toml"})), RustPlugin(), 0
        symbols, ctx = SymbolTable(), RepoCtx("t", root)
        plugin.parse(graph, symbols, ctx)
        plugin.resolve_imports(graph, symbols, ctx)

        def counted(frame: FrameType, event: str, _arg: object) -> None:
            nonlocal count  # a type's own traits are asked one by one, which has nothing to do with these impls
            count += event in ("call", "c_call") and frame.f_code.co_name != "trait_member"

        rust_calls._PARSED.clear()  # or the second run finds the types that the first one read

        sys.setprofile(counted)
        try:
            plugin.trace_calls(graph, symbols, ctx)
        finally:
            sys.setprofile(None)
        assert len(list(graph.get_edges(edge_type=EdgeType.CALLS))) == size
        return count

    assert steps(200) < 2.2 * steps(100)
