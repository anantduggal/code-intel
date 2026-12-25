"""Who hands a Rust function over, `app.add((first, second).chain())`, has a link to it, with its place."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.graph_fixture import build_graph, write_repo
from pipeline.file_walker import walk_repo
from pipeline.languages.base import RepoCtx
from pipeline.languages.rust import RustPlugin
from pipeline.symbol_table import SymbolTable

pytest.importorskip("tree_sitter_rust")

# behind each line: who stands on it, and the functions that are handed over there, in order
SOURCE = """\
#![allow(warnings)]
pub fn first() {}
pub fn second() {}
pub fn third() {}
pub fn typed<T>() {}
pub mod inner { pub fn deep() {} pub fn deeper() {} }
pub struct Sys;
impl Sys { pub fn run() {} pub fn held(&self) {} }
pub trait Job { fn work(); fn size(&self) -> u8; }
impl Job for Sys { fn work() {} fn size(&self) -> u8 { 1 } }
pub fn take<F>(f: F) {}
pub trait Order: Sized { fn chain(self) -> Many<Self> { Many(self) } fn after<F>(self, f: F) -> Many<Self> { Many(self) } }
impl<T> Order for T {}
pub struct Many<T>(T);
pub struct App;
impl App { pub fn add<F>(self, f: F) -> App { self } pub fn at<S, F>(self, s: S, f: F) -> App { self } }
pub struct Update;
pub struct Hold { first: fn() }
macro_rules! systems { ($($f:path),*) => { ($($f,)*) } }
macro_rules! route { ($m:ident $p:literal => $f:path) => { take($f) } }
pub static TABLE: [fn(); 2] = [first, second]; // TABLE: first second
pub const ONE: fn() = third; // ONE: third
fn alone() { take(first); } // alone: first
fn a_method() { App.add(first); } // a_method: first
fn two_adds() { App.add(second).add(first); } // two_adds: second first
fn a_tuple() { App.at(Update, (first, second)); } // a_tuple: first second
fn back_to_front() { App.at(Update, (second, first)); } // back_to_front: second first
fn a_chain() { App.at(Update, (first, second).chain()); } // a_chain: first second
fn nested() { App.at(Update, ((first, second).chain(), third)); } // nested: first second third
fn after() { App.at(Update, second.after(first)); } // after: second first
fn an_array() { take([first, second] as [fn(); 2]); } // an_array: first second
fn a_vec() { let v: Vec<fn()> = vec![first, second]; } // a_vec: first second
fn by_path() { take((inner::deep, crate::inner::deeper)); } // by_path: inner.deep inner.deeper
fn with_a_type() { take(typed::<u8>); } // with_a_type: typed
fn of_a_type() { take(Sys::run); take(Sys::held); } // of_a_type: Sys.run Sys.held
fn of_a_trait() { take(<Sys as Job>::work); take(Job::size as fn(&Sys) -> u8); } // of_a_trait: <Sys as Job>.work Job.size
fn of_a_parameter<J: Job>() { take(J::work); } // of_a_parameter: Job.work
fn a_field() { let h = Hold { first: second }; } // a_field: second
fn a_field_written_short() { let h = Hold { first }; } // a_field_written_short: first
fn a_let() { let f = first; f(); } // a_let: first
fn set_later() { let mut f: fn() = first; f = second; } // set_later: first second
fn gives() -> fn() { third } // gives: third
fn in_a_macro() { take(systems!(first, second)); } // in_a_macro: first second
fn in_its_own_form() { route!(GET "/" => first); } // in_its_own_form: first
fn a_closure() { take(|| take(first)); } // a_closure: first
fn a_match(n: u8) { let f: fn() = match n { 0 => first, _ => second }; } // a_match: first second
fn a_cast() { take(first as usize == second as usize); } // a_cast: first second
fn over_lines() {
    App.add(first) // over_lines: first
        .add(second) // over_lines: second
        .add(first); // over_lines: first
}
impl Sys { fn by_self() { take(Self::run); } } // Sys.by_self: Sys.run
impl Default for Hold { fn default() -> Self { Hold { first: third } } } // <Hold as Default>.default: third
fn a_parameter(first: u8) { take(first); } // a_parameter:
fn a_local() { let second = 1; take(second); } // a_local:
fn a_call() { first(); } // a_call:
fn a_comment() { /* first */ take("second"); } // a_comment:
fn a_field_of_that_name(h: Hold) { take(h.first); } // a_field_of_that_name:
fn main() {}
"""
MANIFEST = '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n'


def _name(node_id: str) -> str:
    return node_id.split(":", 1)[1].rsplit(":", 1)[0]


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    return build_graph(tmp_path_factory.mktemp("handed"), {"Cargo.toml": MANIFEST, "src/main.rs": SOURCE})


def test_each_way_to_hand_a_function_over_leads_to_it_in_order(graph: KnowledgeGraph) -> None:
    found: dict[str, list[tuple[int, int, str]]] = {}
    for e in graph.get_edges(edge_type=EdgeType.REFERENCES):
        found.setdefault(_name(e.source_id), []).extend((*place, _name(e.target_id)) for place in places_of(e.metadata))
    want: dict[str, list[tuple[int, int, str]]] = {}
    lines = SOURCE.splitlines()
    for number, line in enumerate(lines, 1):
        if m := re.search(r" // ([^:]+): ?(.*)$", line):
            at = line.index("{") if m[1].isidentifier() and "fn " in line else line.find("=")
            for target in re.findall(r"<.*?>\.\w+|[\w.]+", m[2]):
                at = re.compile(rf"\b{target.rsplit('.', 1)[-1]}\b(?!:[^:]|\()").search(line, at + 1).start()  # type: ignore[union-attr]
                want.setdefault(m[1], []).append((number, at, target))
    assert {who: sorted(places) for who, places in found.items()} == want


def test_only_what_a_macro_may_read_in_its_own_way_is_possible(graph: KnowledgeGraph) -> None:
    unsure = {_name(e.source_id) for e in graph.get_edges(edge_type=EdgeType.REFERENCES) if e.confidence < 1.0}
    assert unsure == {"in_a_macro", "in_its_own_form"}  # not `vec![first, second]`


def test_a_call_of_the_name_is_no_such_place(graph: KnowledgeGraph) -> None:
    assert {e.source_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if _name(e.target_id) == "first"} == {
        "src/main.rs:a_call:Function"
    }


def test_under_a_cfg_only_what_is_built_with_the_place(tmp_path: Path) -> None:
    source = """\
#[cfg(unix)]
fn open() {}
#[cfg(not(unix))]
fn open() {}
fn take(f: fn()) {}
#[cfg(unix)]
fn one() { take(open); }
fn both() { take(open); }
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    links = {(_name(e.source_id), _name(e.target_id)) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert links == {("one", "open"), ("both", "open"), ("both", "open#2")}


def test_callers_and_impact_name_who_hands_it_over(tmp_path: Path) -> None:
    repo, db = write_repo(tmp_path / "repo", {"Cargo.toml": MANIFEST, "src/main.rs": SOURCE}), str(tmp_path / "out" / "graph.db")
    commit = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"]
    subprocess.run(commit, cwd=repo, check=True)
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", db]).exit_code == 0
    callers = CliRunner().invoke(cli, ["callers", "second", "--repo", str(repo), "--db", db]).output
    lines = {text.split("(")[0].removeprefix("fn "): number for number, text in enumerate(SOURCE.splitlines(), 1)}
    linked, unlinked = callers.split("no link says what is meant there")
    assert re.findall(r"src/main\.rs:(\d+)", unlinked) == [str(lines["a_local"]), str(lines["a_comment"])]  # no use of the function
    assert len(re.findall(rf"src/main\.rs:{lines['a_chain']}\b", linked)) == 1
    assert "a_chain" in CliRunner().invoke(cli, ["impact", "second", "--repo", str(repo), "--db", db]).output


def test_the_place_is_the_one_in_the_file_also_in_a_macro(tmp_path: Path) -> None:
    source = """\
fn go() {}
fn letter() { let s = "é"; take(go); }
fn over_lines() { let v: Vec<fn()> = vec![
    go, "é",
    go,
]; }
fn in_two() { let v = vec![1, vec!["é", go]]; }
fn in_a_guard(n: Option<u8>) { matches!(n, Some(_) if take(go), "{}", take(go)); }
fn in_a_map() { json!({"é": 1, "b" : take(go), "c": [take(go)]}); }
fn in_braces() { select! { take(go); } }
fn in_its_own_form() { route!(GET "é" => go); route!(POST go() => 1, go::<u8>(2)); }
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    found = [tuple(at) for e in graph.get_edges(edge_type=EdgeType.REFERENCES) for at in places_of(e.metadata)]
    named = [(number, m.start()) for number, line in enumerate(source.splitlines(), 1) for m in re.finditer(r"\bgo\b(?!\(|::)", line)]
    assert sorted(found) == named


def test_a_variable_in_a_macro_s_own_form_is_no_function(tmp_path: Path) -> None:
    source = """\
fn go() {}
fn by_let() { try_join! { async { let mut go = [0u8; 32]; take(&go[..]) }, async { 1 } } }
fn by_an_arm() { select! { go = rx.recv() => { take(go) }, Some(go) = ry.recv() => take(go), _ = rz => take(go) } }
fn in_a_macro_there() { select! { go = rx.recv() => { let v = vec![go]; }, _ = rz => { let v = vec![go]; } } }
fn by_a_match() { route!(GET => match x { Some(go) => take(go), go => take(go), _ => { take(go) } }) }
fn by_a_closure() { route!(GET => |go, n| take(go), go) }
fn by_a_loop() { route!(GET => { for (go, n) in all { take(go) } if let Some(go) = x { take(go) } take(go) }) }
fn before_the_let() { route!(GET => { let go = go; take(go) }) }
fn as_a_key() { route!(GET, go => 1) }
fn as_a_name_with_dots() { span!("a" go.id = 1, go.way.out = %x, other = go) }
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    places = {_name(e.source_id): places_of(e.metadata) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    lines = source.splitlines()
    assert places == {
        "by_an_arm": [[3, lines[2].rindex("go")]],
        "in_a_macro_there": [[4, lines[3].rindex("go")]],
        "by_a_match": [[5, lines[4].rindex("go")]],
        "by_a_closure": [[6, lines[5].rindex("go")]],
        "by_a_loop": [[7, lines[6].rindex("go")]],
        "before_the_let": [[8, lines[7].index("go;")]],
        "as_a_key": [[9, lines[8].index("go")]],
        "as_a_name_with_dots": [[10, lines[9].rindex("go")]],
    }


def test_a_trait_s_method_leads_to_who_implements_it(tmp_path: Path) -> None:
    source = """\
trait Shape { fn area(&self) -> u8; }
struct Square;
impl Shape for Square { fn area(&self) -> u8 { 1 } }
struct Disc;
impl Shape for Disc { fn area(&self) -> u8 { 3 } }
fn total(of: Vec<Square>) -> u8 { of.iter().map(Shape::area).sum() }
fn main() { total(vec![Square]); Disc.area(); }
"""
    build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    asked = ["--repo", str(tmp_path / "repo"), "--db", str(tmp_path / "out" / "graph.db")]
    for method in ("src/main.rs:<Square as Shape>.area:Method", "src/main.rs:Shape.area:Method"):
        assert "total" in CliRunner().invoke(cli, ["callers", method, *asked]).output, method


def test_which_from_is_meant_the_type_says_that_it_is_given(tmp_path: Path) -> None:
    source = """\
use std::path::PathBuf;
struct Id;
struct One;
struct Two;
struct Fault;
impl From<One> for Fault { fn from(_: One) -> Fault { Fault } }
impl From<Two> for Fault { fn from(_: Two) -> Fault { Fault } }
impl From<One> for Id { fn from(_: One) -> Id { Id } }
impl From<Id> for PathBuf { fn from(_: Id) -> PathBuf { PathBuf::new() } }
fn each<F: Fn(One) -> Fault>(f: F) {}
fn of_two(r: Result<u8, Two>) { r.map_err(Fault::from); }
fn of_a_signature() { each(Fault::from); }
fn of_std(s: Option<&str>) { s.map(PathBuf::from); }
fn of_ours(s: Vec<Id>) { s.into_iter().map(PathBuf::from); }
fn not_known() { let f = Fault::from; let one = Id::from; let p = PathBuf::from; }
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    links = {(_name(e.source_id), _name(e.target_id)): e.confidence for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert links == {
        ("of_two", "<Fault as From<Two>>.from"): 1.0,
        ("of_a_signature", "<Fault as From<One>>.from"): 1.0,
        ("of_ours", "<PathBuf as From<Id>>.from"): 1.0,
        ("not_known", "<Fault as From<One>>.from"): MAY_RUN,
        ("not_known", "<Fault as From<Two>>.from"): MAY_RUN,
        ("not_known", "<Id as From<One>>.from"): 1.0,
        ("not_known", "<PathBuf as From<Id>>.from"): MAY_RUN,
    }


def test_the_name_that_a_test_macro_gives_its_function_hands_nothing_over(tmp_path: Path) -> None:
    source = """\
macro_rules! rgtest { ($name:ident, $fun:expr) => { #[test] fn $name() { crate::run(stringify!($name), $fun); } } }
macro_rules! syntax { ($name:ident => $text:expr) => { #[test] fn $name() { crate::run($text, || {}); } } }
macro_rules! matches { ($name:ident, $text:expr, $path:expr) => { #[test] fn $name() { crate::run($text, || $path); } } }
fn run<F>(name: &str, f: F) {}
fn helper() {}
matches!(fourth, "a*", "ab");
rgtest!(first, || { helper(); });
rgtest!(second, helper);
rgtest!(again, || { let me = vec![again]; });
syntax!(third => "a");
rgtest!(u8, || {});
fn main() {}
"""
    graph = build_graph(tmp_path, {"Cargo.toml": MANIFEST, "src/main.rs": source})
    assert graph.get_node("src/main.rs:first:Function") is not None
    links = {(_name(e.source_id), _name(e.target_id)) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert links == {("second", "helper"), ("again", "again")}


def test_an_update_equals_a_whole_build(tmp_path: Path) -> None:
    from code_intel.tests.differential import Repo, build, stored_db_diff

    repo = Repo(tmp_path / "repo")
    repo.write("Cargo.toml", MANIFEST)
    repo.write("src/main.rs", "mod sys;\nuse sys::{first, second};\nfn take<F>(f: F) {}\nfn main() { take((first, second)); }\n")
    repo.write("src/sys.rs", "pub fn first() {}\npub fn second() {}\n")
    repo.commit("two functions")
    db = tmp_path / "updated" / "graph.db"
    build(repo.path, db, incremental=False)
    for step, (path, text) in enumerate(
        [
            (
                "src/main.rs",
                "mod sys;\nuse sys::{first, second};\nfn take<F>(f: F) {}\n\nfn main() { take((second, first)); take(first); }\n",
            ),
            ("src/sys.rs", "pub fn zero() {}\npub fn second() {}\npub fn first() {}\n"),
            ("src/sys.rs", "pub fn first() {}\n"),
        ]
    ):
        repo.write(path, text)
        repo.commit(f"step {step}")
        build(repo.path, db, incremental=True)
        fresh = tmp_path / f"fresh{step}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert not stored_db_diff(db, fresh), step


def test_a_table_twice_as_long_takes_twice_the_steps(tmp_path: Path) -> None:
    def steps(size: int) -> int:
        """The calls of functions of ours and of Python's while a table of so many functions, on one line behind a letter that is no ASCII, is read."""
        names = [f"f{i}" for i in range(size)]
        root = tmp_path / str(size)
        write_repo(
            root,
            {
                "Cargo.toml": MANIFEST,
                "src/main.rs": "\n".join(f"fn {n}() {{}}" for n in names) + f"\nstatic T: &[fn()] = /* é */ &[{', '.join(names)}];\n",
            },
        )
        graph, plugin, count = walk_repo(root, frozenset({".rs", ".toml"})), RustPlugin(), 0
        symbols, ctx = SymbolTable(), RepoCtx("t", root)
        plugin.parse(graph, symbols, ctx)
        plugin.resolve_imports(graph, symbols, ctx)

        def counted(_frame: object, event: str, _arg: object) -> None:
            nonlocal count
            count += event in ("call", "c_call")

        sys.setprofile(counted)
        try:
            plugin.trace_calls(graph, symbols, ctx)
        finally:
            sys.setprofile(None)
        assert len(list(graph.get_edges(edge_type=EdgeType.REFERENCES))) == size
        return count

    assert steps(800) < 2.2 * steps(400)


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
def test_rustc_takes_the_program(tmp_path: Path) -> None:
    (tmp_path / "main.rs").write_text(SOURCE)
    command = ["rustc", "--edition", "2021", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "main.rs")]
    done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 0, done.stderr
