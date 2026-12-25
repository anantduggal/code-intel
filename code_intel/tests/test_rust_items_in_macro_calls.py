"""Items between the brackets of a macro call are items like any other: ``cfg_fs! { pub mod fs; }``. rustc builds the crate of these tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import GIVES_OUT, TO_ALL, EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_update_equals_fresh import _kept_and_fresh
from pipeline.languages.engine import Grammar
from pipeline.languages.rust import SPEC
from pipeline.languages.rust_unfold import Unfolder

pytest.importorskip("tree_sitter_rust")

FILES = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n[features]\nfs = []\n',
    "src/lib.rs": """#[macro_use]
mod macros;

gated! {
    pub mod fs;
    pub use fs::read;

    pub struct Till {
        #[allow(dead_code)]
        n: u32,
    }

    impl Till {
        pub fn open() -> u32 { total() }
    }

    fn total() -> u32 { 1 }
}

// a call in a call, with an é in front
wrapped!(gated! { pub fn deep() -> u32 { inner() } fn inner() -> u32 { 2 } });

branches! {
    if #[cfg(unix)] {
        mod unix;
        pub use unix::open;
    } else if #[cfg(windows)] {
        mod windows;
        pub use windows::open;
    } else {
        pub fn open() -> u32 { 0 }
    }
}

lazy! { pub static ref TABLE: u32 = make(); }
fn make() -> u32 { 1 }

pub struct Desk;

impl Desk {
    gated! {
        pub fn sit(&self) -> u32 { self.count() }
        fn count(&self) -> u32 { 3 }
    }
}

pub trait Rated {
    gated! { fn rate(&self) -> u32 { rest() } }
}
fn rest() -> u32 { 4 }

props! { fn holds(x: u8) -> bool { x == x } }
dropped! { fn gone() -> u32 { 5 } }

pub fn go() -> u32 {
    gated! { fn local() -> u32 { 6 } }
    open() + read() + Till::open() + deep() + local()
}
""",
    "src/macros.rs": """macro_rules! gated { ($($item:item)*) => { $( #[cfg(not(feature = "none"))] #[doc(hidden)] $item )* } }
macro_rules! wrapped { ($($all:tt)*) => { $($all)* } }
macro_rules! branches {
    (if #[cfg($a:meta)] { $($x:item)* } else if #[cfg($b:meta)] { $($y:item)* } else { $($z:item)* }) => {
        $( #[cfg($a)] $x )* $( #[cfg(all(not($a), $b))] $y )* $( #[cfg(not(any($a, $b)))] $z )*
    }
}
macro_rules! lazy { ($v:vis static ref $n:ident : $t:ty = $e:expr;) => { $v fn $n() -> $t { $e } } }
macro_rules! props { ($(fn $n:ident($a:ident: $t:ty) -> bool $b:block)*) => { $( #[test] fn $n() { fn check($a: $t) -> bool $b assert!(check(1)); } )* } }
macro_rules! dropped { ($($all:tt)*) => {} }
""",
    "src/fs.rs": "gated! { mod read; pub use self::read::read; }\n",
    "src/fs/read.rs": "pub fn read() -> u32 { bytes() }\nfn bytes() -> u32 { 7 }\n",
    "src/unix.rs": "pub fn open() -> u32 { handle() }\nfn handle() -> u32 { 8 }\n",
    "src/windows.rs": "pub fn open() -> u32 { 9 }\n",
}
LIB = "src/lib.rs"


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> KnowledgeGraph:
    return build_graph(tmp_path_factory.mktemp("macro_calls"), FILES)


def _facts(graph: KnowledgeGraph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


def test_each_item_stands_at_its_own_line_and_in_its_module(shop: KnowledgeGraph) -> None:
    lines = FILES[LIB].splitlines()
    found = {n.id: n for n in shop.iter_nodes() if (n.metadata or {}).get("language") == "rust" and n.kind.value not in ("File", "Field")}
    for name in (
        "Till:Class",
        "Till.open:Method",
        "total:Function",
        "deep:Function",
        "inner:Function",
        "TABLE:Constant",
        "Desk.sit:Method",
        "holds:Function",
    ):
        node = found[f"{LIB}:{name}"]
        assert node.start_line is not None and node.name.rsplit(".", 1)[-1] in lines[node.start_line - 1], name
        assert node.source is not None and node.source.splitlines()[0] in lines[node.start_line - 1]
    names = {found[i].qualified_name for i in found}
    assert {
        "shop::fs::read::read",
        "shop::unix::open",
        "shop::windows::open",
        "shop::open",
        "shop::Desk::count",
        "shop::Rated::rate",
    } <= names
    assert not [i for i in found if (found[i].metadata or {}).get("orphan")]
    assert not {"shop::gone", "shop::local"} & names  # what the project's own macro throws away, and what stands in a function


def test_their_calls_lead_where_they_would_without_the_macro(shop: KnowledgeGraph) -> None:
    calls = {
        (e.source_id.split(":")[1], e.target_id.removesuffix(":Function").removesuffix(":Method"))
        for e in shop.iter_edges()
        if e.type == EdgeType.CALLS
    }
    assert calls >= {
        ("Till.open", f"{LIB}:total"),
        ("deep", f"{LIB}:inner"),
        ("TABLE", f"{LIB}:make"),
        ("Desk.sit", f"{LIB}:Desk.count"),
        ("Rated.rate", f"{LIB}:rest"),
        ("read", "src/fs/read.rs:bytes"),
        ("open", "src/unix.rs:handle"),
        *(
            ("go", target)
            for target in (
                "src/unix.rs:open",
                "src/windows.rs:open",
                f"{LIB}:open",
                "src/fs/read.rs:read",
                f"{LIB}:Till.open",
                f"{LIB}:deep",
            )
        ),
    }


def test_the_macro_keeps_its_users(shop: KnowledgeGraph) -> None:
    used = {(e.source_id, e.target_id.split(":")[1]): e.metadata for e in shop.iter_edges() if e.target_id.endswith("!:Function")}
    assert {macro for user, macro in used if user == f"{LIB}:lib.rs:File"} == {
        "gated!",
        "wrapped!",
        "branches!",
        "lazy!",
        "props!",
        "dropped!",
    }
    assert ("src/fs.rs:fs.rs:File", "gated!") in used
    assert [line for line, *_ in places_of(used[f"{LIB}:lib.rs:File", "branches!"])] == [FILES[LIB].splitlines().index("branches! {") + 1]


def test_a_use_in_a_call_gives_its_name_out(shop: KnowledgeGraph) -> None:
    given = _facts(shop, f"{LIB}:lib.rs:File")[GIVES_OUT][TO_ALL]["shop"]
    assert "shop::fs::read::read" in given["read"] and given["open"] == ["shop::unix::open", "shop::windows::open"]


def test_each_crate_has_its_own_macro_of_a_name(tmp_path: Path) -> None:
    package = '[package]\nname = "{0}"\nversion = "0.1.0"\nedition = "2021"\n[features]\n{0} = []\n'
    lib = 'macro_rules! gated {{ ($($i:item)*) => {{ $( #[cfg(feature = "{0}")] $i )* }} }}\ngated! {{ pub fn go() {{}} }}\n'
    files = {"Cargo.toml": '[workspace]\nmembers = ["a", "b"]\n'}
    for name in ("a", "b"):
        files |= {f"{name}/Cargo.toml": package.format(name), f"{name}/src/lib.rs": lib.format(name)}
    graph = build_graph(tmp_path, files)
    assert [_facts(graph, f"{name}/src/lib.rs:go:Function")["cfg"] for name in ("a", "b")] == [
        ['cfg(feature = "a")'],
        ['cfg(feature = "b")'],
    ]


def test_a_cfg_that_only_the_call_says_is_not_known(tmp_path: Path) -> None:
    lib = "macro_rules! when { ($m:meta; $($i:item)*) => { $( #[cfg($m)] $i )* }; ($($i:item)*) => { $( #[cfg(unix)] $i )* } }\n"
    lib += "macro_rules! given { ($($i:item)*) => { $( #[cfg($crate)] $i )* } }\ngiven! { pub fn go() {} }\nwhen! { pub fn come() {} }\n"
    graph = build_graph(tmp_path, {"Cargo.toml": FILES["Cargo.toml"], "src/lib.rs": lib})
    assert "cfg" not in _facts(graph, f"{LIB}:go:Function") and "cfg" not in _facts(graph, f"{LIB}:come:Function")


def test_each_branch_is_built_under_its_cfg(shop: KnowledgeGraph) -> None:
    assert _facts(shop, "src/unix.rs:handle:Function")["cfg"] == ["cfg(unix)"]
    assert _facts(shop, "src/windows.rs:open:Function")["cfg"] == ["cfg(not(unix))", "cfg(windows)"]
    assert _facts(shop, f"{LIB}:open:Function")["cfg"] == ["cfg(not(unix))", "cfg(not(windows))"]
    assert _facts(shop, f"{LIB}:total:Function")["cfg"] == ['cfg(not(feature = "none"))']  # its macro writes that in front of each


def test_what_only_a_macro_gets_is_not_told_dead(shop: KnowledgeGraph) -> None:
    held = _facts(shop, f"{LIB}:holds:Function")
    assert held["dead_status"] == "suspected" and "`props!`" in held["dead_reason"]
    assert _facts(shop, f"{LIB}:make:Function")["dead_status"] == "alive"


@pytest.mark.parametrize(
    "text",
    [
        "table! { a => 1, b => 2 }",
        "flags! { pub struct Flags: u32 { const A = 1; } }",
        "group!(name, first, second);",
        "either! { if #[cfg(unix)] { let x = 1; } else { mod b; } }",
        "either! { if ready { mod a; } else { mod b; } }",
        "fn f() { held! { struct Inside; } }",
        "steps! { run(); }",
    ],
)
def test_a_call_that_holds_something_else_is_left_as_it_is(text: str) -> None:
    parse = Grammar(SPEC).parse
    source = text.encode()
    assert Unfolder(parse, {}).unfold("a.rs", source, parse(source))[0] == source


def test_an_update_equals_a_fresh_build(tmp_path: Path) -> None:
    lib = FILES[LIB]
    steps = [
        lambda web: web.write(LIB, lib.replace("    pub mod fs;\n    pub use fs::read;\n", "    pub fn read() -> u32 { 0 }\n")),
        lambda web: web.write(LIB, lib + "\n// back again\n"),
        lambda web: web.write(
            "src/macros.rs", FILES["src/macros.rs"].replace("dropped { ($($all:tt)*) => {} }", "dropped { ($($all:tt)*) => { $($all)* } }")
        ),
    ]
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", FILES, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
