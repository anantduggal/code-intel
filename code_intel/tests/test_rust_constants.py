"""Who uses a constant or a static of Rust: the lines at which rustc stops when it is taken away.

rustc is the judge of `PAGE` (Rust 1.100). With the line of `LEN` gone it stops at each line that ends in ``// LEN``, but for ``matches!(n, LEN)``:
there it warns, for `LEN` is a new name then, and the function says something else."""

import re
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.tests.graph_fixture import build_graph, dead_status

pytest.importorskip("tree_sitter_rust")

PAGE = """#![allow(dead_code)]
pub const LEN: usize = 3;
pub struct Buf { pub all: [u8; LEN] } // LEN Buf
pub type Row = [u8; LEN]; // LEN Row
pub enum Way { A = LEN as isize, B } // LEN Way
pub fn shown() -> String { format!("{LEN}") } // LEN shown
pub fn shown_wide(x: u8) -> String { format!("{x:LEN$}") } // LEN shown_wide
pub struct Of<const N: usize>; impl<const N: usize> Of<N> { pub fn new() -> Self { Of } }
pub fn generic() { let _ = Of::<LEN>::new(); let _: Of<{ LEN + 1 }> = Of::new(); } // LEN generic
pub fn signature(x: [u8; LEN]) -> [u8; LEN] { x } // LEN signature
pub trait Sized2 { const MAX: usize = LEN; fn all(&self) -> [u8; LEN]; } // LEN Sized2.MAX Sized2.all
impl Sized2 for Buf { fn all(&self) -> [u8; LEN] { self.all } } // LEN <Buf as Sized2>.all
pub fn assoc<T: Sized2>() -> usize { T::MAX + Buf::MAX }
pub fn arm(n: usize) -> u8 { match n { LEN => 1, 0..=LEN => 2, _ => 3 } } // LEN arm
pub fn is(n: usize) -> bool { matches!(n, LEN) } // LEN is
macro_rules! limit { () => { LEN }; } pub fn by_macro() -> usize { limit!() } // LEN limit!
pub mod inner { use super::LEN as L; pub fn renamed() -> usize { L } } // LEN inner.renamed
pub fn hidden() -> usize { let len = 1; len }
"""


def _users(graph: KnowledgeGraph, name: str, *kinds: EdgeType) -> dict[str, tuple[list[int], bool]]:
    """Who uses the constant of that name: symbol -> its lines, and whether that is certain."""
    found = {}
    for kind in kinds or (EdgeType.REFERENCES,):
        for edge in graph.get_edges(edge_type=kind):
            if edge.target_id.split(":")[1] == name:
                assert edge.source_id.split(":")[1] not in found
                found[edge.source_id.split(":")[1]] = sorted({at[0] for at in places_of(edge.metadata)}), edge.confidence >= 0.7
    return found


def _of(tmp_path: Path, code: str, name: str = "LEN", *kinds: EdgeType) -> dict[str, tuple[list[int], bool]]:
    return _users(
        build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": code}),
        name,
        *kinds,
    )


def test_each_line_that_needs_the_constant_has_a_user(tmp_path: Path) -> None:
    wanted = {}
    for line, text in enumerate(PAGE.splitlines(), 1):
        if marked := re.search(r"// LEN (.+)$", text):
            wanted |= {user: ([line], True) for user in marked.group(1).split(" ") if "<" not in user and "as" != user and ">" not in user}
    wanted["<Buf as Sized2>.all"] = ([12], True)
    assert _of(tmp_path, PAGE) == wanted


def test_a_constant_of_a_trait(tmp_path: Path) -> None:
    """``T::MAX`` is that of the trait, and that of each impl has a link to it; ``A::MAX`` is that of ``A`` where it has one."""
    code = (
        "pub trait Size { const MAX: usize = 1; }\npub struct A;\npub struct B;\nimpl Size for A { const MAX: usize = 2; }\nimpl Size for B {}\n"
        "pub fn any<T: Size>() -> usize { T::MAX }\npub fn a() -> usize { A::MAX }\npub fn b() -> usize { B::MAX }\n"
        "pub fn said() -> usize { <A as Size>::MAX }\nimpl A { pub const OWN: usize = Self::MAX; }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    assert _users(graph, "Size.MAX") == {"any": ([6], True), "b": ([8], True)}
    assert _users(graph, "<A as Size>.MAX") == {"a": ([7], True), "said": ([9], True), "A.OWN": ([10], True)}
    trait, own = "src/lib.rs:Size.MAX:Constant", "src/lib.rs:<A as Size>.MAX:Constant"
    assert (own, trait) in {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS)}


L = "pub const LEN: usize = 3;\n"
USED = {
    "argument": "pub fn f() -> Vec<u8> { Vec::with_capacity(LEN) }",
    "in a closure": "pub fn f() -> usize { (|| LEN)() }",
    "a scoped path": "pub fn f() -> usize { crate::LEN + self::LEN }",
    "a pattern in parts": "pub fn f(x: Option<usize>) -> bool { matches!(x, Some(LEN)) }",
    "one of several": "pub fn f(x: usize) -> bool { match x { 1 | LEN => true, _ => false } }",
    "if let": "pub fn f(x: usize) -> bool { if let LEN = x { true } else { false } }",
    "the end of a range": "pub fn f(x: usize) -> bool { match x { 0..=LEN => true, _ => false } }",
    "the start of a range": "pub fn f(x: usize) -> bool { matches!(x, LEN..=9) }",
    "a range in a slice": "pub fn f(x: &[usize]) -> bool { matches!(x, [0..=LEN, ..]) }",
    "a part of a slice": "pub fn f(x: &[usize]) -> usize { match x { [LEN, y] => *y, _ => 0 } }",
    "the arm that it opens": "pub fn f(x: usize) -> usize { match x { LEN => LEN, _ => 1 } }",
    "a length in a let": "pub fn f() { let _x: [u8; LEN] = [0; 3]; }",
    "a repeat": "pub fn f() -> [u8; 3] { [0; LEN] }",
    "a macro's argument": "pub fn f() { assert_eq!(1, LEN); }",
    "text and precision": 'pub fn f(x: f64) -> String { format!("{{LEN}} {x:.LEN$}") }',
    "written to": 'use std::fmt::Write;\npub fn f(s: &mut String) { write!(s, "{LEN:>4}").unwrap(); }',
    "a guard in matches!": "pub fn f(x: Option<usize>) -> bool { matches!(x, Some(z) if z > LEN) }",
    "a message": 'pub fn f(x: bool) { assert!(x, "more than {LEN}"); }',
}
UNUSED = {
    "a local": "pub fn f() -> usize { let LEN2 = 1; LEN2 }",
    "a parameter": "pub mod m { pub fn f(LEN: usize) -> usize { LEN } }",
    "a new name in a pattern": "pub mod m { pub fn f(x: usize) -> usize { match x { LEN => LEN } } }",
    "a local in text": 'pub mod m { pub fn f() -> String { let LEN = 1; format!("{LEN}") } }',
    "an argument's name": 'pub mod m { pub fn f() -> String { format!("{LEN}", LEN = 1) } }',
    "escaped": 'pub fn f() -> String { format!("{{LEN}}") }',
    "plain text": 'pub fn f() -> &\'static str { "{LEN}" }',
    "a field": "pub mod m { pub struct S { pub LEN: usize }\npub fn f(s: &S) -> usize { s.LEN } }",
    "a type parameter": "pub mod m { pub fn f<LEN>(x: Vec<LEN>) -> Vec<LEN> { Vec::<LEN>::from(x) } }",
    "a type of that name": "pub mod m { pub struct LEN;\npub fn f() -> Vec<LEN> { Vec::<LEN>::new() } }",
    "a const parameter": "pub fn f<const LEN: usize>() -> usize { LEN }",
    "a const parameter in text": 'pub fn f<const LEN: usize>() -> String { format!("{LEN}") }',
    "a const parameter of an impl": "pub struct S<const N: usize>;\nimpl<const LEN: usize> S<LEN> { pub fn f(&self) -> [u8; LEN] { [0; LEN] } }",
    "a const parameter of a type": "pub struct S<const LEN: usize> { pub all: [u8; LEN] }",
    "an argument's name beside one of the module": 'pub fn f() { println!("{LEN}", LEN = 1); }',
    "a name that an own macro takes": "macro_rules! say { ($i:ident = $e:expr) => { $e }; }\npub fn f() -> usize { say!(LEN = 1) }",
    "text that no macro reads": 'pub fn f() { let _ = (vec!["{LEN}"], concat!("{LEN}"), dbg!("{LEN}"), matches!("a", "{LEN}")); }',
    "a private one behind a glob": "pub mod a { const WIDE: usize = 1; pub fn w() -> usize { WIDE } }\npub mod m { use crate::a::*; pub fn f() -> usize { let LEN = 1; w() + LEN } }",
    "tokens": "pub fn f() -> &'static str { stringify!(LEN) }",
    "a constant in the words of a macro": "macro_rules! any { ($($t:tt)*) => { $($t)* }; }\npub fn f() { any!({ let a = LEN; const LEN: u8 = 1; let _ = (a, vec![LEN]); }) }",
    "a constant behind a comma in the words of a macro": "macro_rules! any { ($n:expr, $($t:tt)*) => {{ $($t)* }}; }\npub fn f() -> usize { any!(1, const LEN: usize = 4; LEN) }",
    "a constant beside words of a macro's own": "macro_rules! any { ($($t:tt)*) => { () }; }\npub fn f() { any!(go => { let a = LEN; const LEN: u8 = 1; go(LEN) }) }",
    "a static in the words of a macro": "macro_rules! any { ($($t:tt)*) => { $($t)* }; }\npub fn f() { any!({ static mut LEN: u8 = 1; unsafe { LEN = 2 } }) }",
}


@pytest.mark.parametrize("code", USED.values(), ids=USED)
def test_a_use_in_code(tmp_path: Path, code: str) -> None:
    lines = [n for n, text in enumerate((L + code).splitlines(), 1) if n > 1 and "LEN" in text]
    assert _of(tmp_path, L + code + "\n") == {"f": (lines, True)}


@pytest.mark.parametrize("code", UNUSED.values(), ids=UNUSED)
def test_another_thing_of_that_name(tmp_path: Path, code: str) -> None:
    assert _of(tmp_path, L + code + "\n") == {}


def test_a_static_is_set_and_read(tmp_path: Path) -> None:
    code = (
        "pub static mut COUNT: usize = 0;\npub static mut ALL: [u8; 2] = [0; 2];\npub fn sets() { unsafe { COUNT = 1; } }\n"
        "pub fn adds() { unsafe { COUNT += 1; } }\npub fn reads() -> usize { unsafe { COUNT } }\npub fn one() { unsafe { ALL[0] = 1; } }\n"
    )
    assert _of(tmp_path / "a", code, "COUNT") == {"adds": ([4], True), "reads": ([5], True)}
    assert _of(tmp_path / "b", code, "COUNT", EdgeType.WRITES) == {"sets": ([3], True), "adds": ([4], True)}
    assert _of(tmp_path / "c", code, "ALL", EdgeType.WRITES) == {"one": ([6], True)}


def test_who_lends_a_static_for_a_change_may_set_it(tmp_path: Path) -> None:
    code = "pub static mut FLAG: u8 = 0;\npub fn lends() -> *mut u8 { unsafe { &raw mut FLAG } }\npub fn gives() { unsafe { set(&mut FLAG) } }\nfn set(x: &mut u8) { *x = 1; }\n"
    assert _of(tmp_path / "a", code, "FLAG", EdgeType.WRITES) == {"lends": ([2], False), "gives": ([3], False)}
    assert _of(tmp_path / "b", code, "FLAG") == {"lends": ([2], True), "gives": ([3], True)}


def test_a_link_says_what_a_static_is_set_to(tmp_path: Path) -> None:
    code = "pub static mut COUNT: usize = 0;\npub fn f() {\n    unsafe { COUNT = 1; }\n    unsafe { COUNT += 2; }\n}\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    assert [e.metadata["values"] for e in graph.get_edges(edge_type=EdgeType.WRITES)] == [[[3, "1"], [4, "2"]]]


TO_A_MACRO = {
    "a value": ("macro_rules! more { ($e:expr) => { $e + 1 }; }\npub fn f() -> usize { more!(LEN) }", True),
    "a name": ("macro_rules! names { ($i:ident) => { stringify!($i) }; }\npub fn f() -> &'static str { names!(LEN) }", False),
    "tokens of its own": (
        "macro_rules! rows { ($($k:ident => $v:expr),*) => { [$($v),*] }; }\npub fn f() -> [usize; 1] { rows!(a => LEN) }",
        False,
    ),
    "in a value": ("macro_rules! any { ($($t:tt)*) => { $($t)* }; }\npub fn f() -> usize { any!(usize::max(LEN, 1)) }", False),
}


@pytest.mark.parametrize(("code", "sure"), TO_A_MACRO.values(), ids=TO_A_MACRO)
def test_a_macro_that_may_do_anything_with_a_name_makes_the_link_possible(tmp_path: Path, code: str, sure: bool) -> None:
    assert _of(tmp_path, L + code + "\n") == {"f": ([3], sure)}


def test_a_function_in_a_table_has_the_table_as_its_user(tmp_path: Path) -> None:
    code = "pub fn price() -> i32 { 1 }\npub const TABLE: [fn() -> i32; 1] = [price];\npub fn total() -> i32 { TABLE[0]() }\n"
    assert _of(tmp_path / "a", code, "price") == {"TABLE": ([2], True)}
    assert _of(tmp_path / "b", code, "TABLE") == {"total": ([3], True)}


IN_ITS_WORDS = {
    "a use in them": ("run!({ use crate::deep::WIDE as W; let _ = W; })", "deep.WIDE"),
    "a use in a form of its own": ("run!(go => { use crate::deep::WIDE as W; let _ = W; })", "deep.WIDE"),
    "a use behind its block": ("run!({ { use crate::deep::WIDE as LEN; } let _ = LEN; })", "LEN"),
    "a constant behind its block": ("run!({ { const LEN: usize = 9; } let _ = LEN; })", "LEN"),
}


@pytest.mark.parametrize(("call", "name"), IN_ITS_WORDS.values(), ids=IN_ITS_WORDS)
def test_what_stands_in_the_words_of_a_macro_holds_in_its_block(tmp_path: Path, call: str, name: str) -> None:
    code = (
        "pub mod deep { pub const WIDE: usize = 1; }\nmacro_rules! run { (go => $($t:tt)*) => { $($t)* }; ($($t:tt)*) => { $($t)* }; }\npub fn f() { "
        + call
        + " }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": L + code})
    assert {one: _users(graph, one) for one in ("LEN", "deep.WIDE")} == {"LEN": {}, "deep.WIDE": {}} | {name: {"f": ([4], False)}}


def test_a_macro_call_outside_of_any_function_uses_the_constant(tmp_path: Path) -> None:
    code = "macro_rules! row { ($v:expr) => { pub fn made() -> usize { $v } }; }\nrow!(LEN + 1);\n"
    assert _of(tmp_path, L + code) == {"lib.rs": ([3], True)}


def test_a_constant_of_a_function_is_not_that_of_the_module(tmp_path: Path) -> None:
    code = "pub fn f() -> usize {\n    const LEN: usize = 4;\n    LEN\n}\npub fn g() -> usize { LEN }\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": L + code})
    assert _users(graph, "f.LEN") == {"f": ([4], True)}
    assert _users(graph, "LEN") == {"g": ([6], True)}


def test_a_method_of_a_trait_names_a_constant_of_the_trait(tmp_path: Path) -> None:
    """``Self::CAP`` in what a trait does for all is the trait's; one without a value is a symbol, too."""
    code = (
        "pub trait Holds { const CAP: usize; const DEF: usize = 2; fn room(&self) -> usize { Self::CAP + Self::DEF } }\n"
        "pub struct Shop;\nimpl Holds for Shop { const CAP: usize = 5; }\npub fn shop() -> usize { Shop::CAP + Shop::DEF }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    assert _users(graph, "Holds.CAP") == {"Holds.room": ([1], True)}
    assert _users(graph, "<Shop as Holds>.CAP") == {"shop": ([4], True)}
    assert _users(graph, "Holds.DEF") == {"Holds.room": ([1], True), "shop": ([4], True)}


def test_the_constant_of_each_system(tmp_path: Path) -> None:
    code = (
        "#[cfg(unix)]\npub const SEP: u8 = 1;\n#[cfg(windows)]\npub const SEP: u8 = 2;\npub fn f() -> u8 { SEP }\n"
        "#[cfg(unix)]\npub fn here() -> u8 { SEP }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    at = {n.id: n.start_line for n in graph.iter_nodes()}
    links = {(e.source_id.split(":")[1], at[e.target_id]) for e in graph.get_edges(edge_type=EdgeType.REFERENCES)}
    assert links == {("f", 2), ("f", 4), ("here", 2)}


def _by_line(tmp_path: Path, code: str) -> set[tuple[int, int, bool]]:
    """Each link to a constant: the line of the use, that of the constant, and whether it is certain."""
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": code})
    at = {n.id: n.start_line or 0 for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT}
    links = [e for e in graph.get_edges(edge_type=EdgeType.REFERENCES) if e.target_id in at]
    return {(place[0], at[e.target_id], e.confidence >= 0.7) for e in links for place in places_of(e.metadata)}


WHICH = {
    "two blocks": ("pub fn f(x: bool) -> u8 {\n    if x {\n        const N: u8 = 1;\n        N\n    } else {\n        const N: u8 = 2;\n        N\n    }\n}\n", {(4, 3), (7, 6)}),
    "behind the block": ("pub const N: u8 = 3;\npub fn f() -> u8 {\n    let a = {\n        const N: u8 = 4;\n        N\n    };\n    a + N\n}\n", {(5, 4), (7, 1)}),
    "an import of a block inside": (
        "pub mod o { pub const N: u8 = 1; }\npub fn f() -> u8 {\n    const N: u8 = 2;\n    let a = {\n        use crate::o::N;\n        N\n    };\n    a + N\n}\n",
        {(6, 1), (8, 3)},
    ),
    "the trait that is named": (
        "pub trait A { const M: u8 = 1; }\npub trait B {\n    const M: u8 = 2;\n}\npub struct S;\nimpl A for S {}\nimpl B for S {}\n"
        "pub fn f() -> u8 { <S as B>::M }\npub fn g<T: A + B>() -> u8 { <T as B>::M }\n",
        {(8, 3), (9, 3)},
    ),
    "the trait of a module": (
        "pub mod a { pub trait Size { const M: u8; } }\npub mod b {\n    pub trait Size { const M: u8; }\n}\npub struct S;\nimpl a::Size for S { const M: u8 = 1; }\n"
        "impl b::Size for S {\n    const M: u8 = 2;\n}\npub fn f() -> u8 { <S as b::Size>::M }\n",
        {(10, 8)},
    ),
    "a type of another crate": ("pub trait Size { const M: u8; }\nimpl Size for u8 {\n    const M: u8 = 1;\n}\npub fn f() -> u8 { u8::M + <u8 as Size>::M }\n", {(5, 3)}),
    "in a constant of a generic impl": (
        "pub trait Size {\n    const M: u8;\n}\npub struct W<T>(pub T);\nimpl<T: Size> Size for W<T> { const M: u8 = T::M + 1; }\n",
        {(5, 2)},
    ),
    "a new name of a new name": ("pub mod a { pub const N: u8 = 1; }\npub use a::N as Wide;\npub mod m { use super::Wide as W; pub fn f() -> u8 { W } }\n", {(3, 1)}),
    "a path in a pattern": ("pub const M: u8 = 1;\npub struct K;\nimpl K {\n    pub const M: u8 = 2;\n}\npub fn f(x: u8) -> u8 {\n    match x {\n        K::M => M,\n        _ => 0\n    }\n}\n", {(8, 4), (8, 1)}),
    "in an extern block": ("pub const N: usize = 1;\nextern \"C\" {\n    pub fn f(x: *const [u8; N]);\n    pub static X: [u8; N];\n}\n", {(3, 1), (4, 1)}),
    "one that is called": ("fn go() {}\npub const F: fn() = go;\npub fn f() { F() }\npub fn g() {\n    const F: fn() = go;\n    F();\n}\n", {(3, 2), (6, 5)}),
    "without a value": ("pub const N: usize = 1;\npub trait T { const X: [u8; N]; }\n", {(2, 1)}),
    "in the value of another": (
        "pub const N: usize = 9;\npub const A: usize = {\n    const N: usize = 1;\n    N\n};\npub static B: fn() -> usize = || {\n    const N: usize = 1;\n    N\n};\n"
        "pub const C: usize = { let a = 1; a + N };\n",
        {(10, 1)},
    ),
    "a module in a function": (
        "pub const N: usize = 3;\npub fn f() -> usize {\n    mod inner {\n        const N: usize = 4;\n        pub fn g() -> usize { N }\n    }\n    inner::g() + N\n}\n",
        {(7, 1)},
    ),
    "two blocks under one cfg": (
        "#[cfg(unix)]\npub mod m {\n    pub fn f(x: bool) -> u8 {\n        if x {\n            const N: u8 = 1;\n            N\n        } else {\n            const N: u8 = 3;\n"
        "            N\n        }\n    }\n}\n",
        {(6, 5), (9, 8)},
    ),
    "two functions under other cfgs": (
        "#[cfg(unix)]\npub fn f() -> u8 {\n    const N: u8 = 1;\n    N\n}\n#[cfg(windows)]\npub fn f() -> u8 {\n    const N: u8 = 3;\n    N\n}\n",
        {(4, 3), (9, 8)},
    ),
    "a variant of that name": ("pub enum K { MAX, B }\npub trait Bound { const MAX: u8 = 1; }\nimpl Bound for K {}\npub fn b() -> K { K::MAX }\npub fn c() -> u8 { <K as Bound>::MAX }\n", {(5, 2)}),
    "a struct of that name": ("pub mod a {\n    pub struct LEN { pub x: u8 }\n    pub const LEN: u8 = 1;\n}\npub fn f(s: a::LEN) -> u8 { let a::LEN { x } = s; x }\npub fn g() -> u8 { a::LEN }\n", {(6, 3)}),
    "the impl with these arguments": (
        "pub struct G<T>(pub T);\nimpl G<u8> {\n    pub const M: u8 = 1;\n}\nimpl G<u16> {\n    pub const M: u8 = 2;\n    pub fn own() -> u8 { Self::M }\n}\n"
        "pub fn f() -> u8 { G::<u16>::M }\npub fn g() -> u8 { G::<u8>::M }\n",
        {(7, 6), (9, 6), (10, 3)},
    ),
    "two blocks, each constant under a cfg": (
        "pub fn f(x: bool) -> u8 {\n    if x {\n        #[cfg(unix)]\n        const N: u8 = 1;\n        N\n    } else {\n        #[cfg(unix)]\n        const N: u8 = 3;\n        N\n    }\n}\n",
        {(5, 4), (9, 8)},
    ),
    "methods of two impls under one cfg": (
        "pub struct G<T>(pub T);\n#[cfg(unix)]\nimpl G<u8> { pub fn a() -> u8 {\n    const N: u8 = 1;\n    N\n} }\n#[cfg(unix)]\nimpl G<u16> { pub fn a() -> u8 {\n"
        "    const N: u8 = 2;\n    N\n} }\n",
        {(5, 4), (10, 9)},
    ),
    "two functions in macros that decide": (
        "macro_rules! cfg_new { ($($i:item)*) => { $( #[cfg(feature = \"a\")] $i )* } }\nmacro_rules! cfg_old { ($($i:item)*) => { $( #[cfg(feature = \"b\")] $i )* } }\n"
        "cfg_old! {\n    fn queue() -> &'static u8 {\n        static Q: u8 = 1;\n        &Q\n    }\n}\ncfg_new! {\n    fn queue() -> &'static u8 {\n        static Q: u8 = 2;\n        &Q\n    }\n}\n",
        {(6, 5), (12, 11)},
    ),
    "a use in the value of another": (
        "pub mod o { pub const N: usize = 1; }\npub const N: usize = 9;\npub static T: fn() -> usize = || { use o::N; N };\npub const C: usize = { use o::N; N };\n"
        "pub struct S;\nimpl S { pub const D: usize = { use o::N; N }; }\npub fn f() -> usize {\n    const E: usize = { use o::N; N };\n    E + N\n}\n",
        {(3, 1), (4, 1), (6, 1), (8, 1), (9, 8), (9, 2)},
    ),
    "one of the function as an argument": (
        "pub const N: usize = 9;\npub struct G<const K: usize>;\npub fn f() {\n    const N: usize = 1;\n    let _: G<N> = G::<N>;\n    { struct N; let _ = Some::<N>(N); }\n}\n",
        {(5, 4)},
    ),
    "a use in a type": (
        "pub mod o { pub const N: usize = 1; }\npub const N: usize = 9;\npub struct A { pub all: [u8; { use crate::o::N; N }] }\npub type B = [u8; { use crate::o::N; N }];\n"
        "#[repr(usize)]\npub enum C { A = { use crate::o::N; N }, B = N }\npub fn f(x: [u8; { use crate::o::N; N }]) -> usize {\n    x.len() + N\n}\n"
        "pub trait D { fn f(x: [u8; { use crate::o::N; N }]); }\npub const E: [u8; { use crate::o::N; N }] = [0; 1];\n",
        {(3, 1), (4, 1), (6, 1), (6, 2), (7, 1), (8, 2), (10, 1), (11, 1)},
    ),
    "a use in a function in the value of another": (
        "pub mod o { pub const N: usize = 1; }\npub const N: usize = 9;\npub const A: usize = { const fn h() -> usize { use o::N; N } h() + N };\n",
        {(3, 1), (3, 2)},
    ),
    "types of other crates that end alike": (
        "pub trait Size {\n    const M: u8 = 1;\n}\npub struct G<X>(pub X);\nimpl G<std::fmt::Error> {\n    pub const M: u8 = 2;\n}\nimpl G<std::io::Error> {\n    pub const M: u8 = 3;\n}\n"
        "pub fn f() -> u8 { G::<std::io::Error>::M }\npub mod m { use std::fmt::{self, Error}; pub fn f() -> u8 { super::G::<Error>::M + super::G::<fmt::Error>::M } }\n",
        {(11, 9), (12, 6)},
    ),
    "a type of the project as the argument": (
        "pub struct T;\npub struct G<X>(pub X);\nimpl G<T> {\n    pub const M: u8 = 1;\n}\nimpl G<u8> {\n    pub const M: u8 = 2;\n}\npub mod m { use super::{G, T as U}; pub fn f() -> u8 { G::<U>::M } }\n",
        {(9, 4)},
    ),
    "a name of a name of a reference": (
        "pub trait Size {\n    const M: u8 = 1;\n}\npub struct S;\nimpl Size for S {\n    const M: u8 = 2;\n}\nimpl Size for &S {}\npub type R<'a> = &'a S;\npub type Q<'a> = R<'a>;\n"
        "pub fn f() -> u8 { <Q<'static> as Size>::M }\n",
        {(11, 2)},
    ),
    "an impl's own by Self": (
        "pub const N: usize = 3;\npub struct G<const K: usize>;\nimpl G<N> { pub const M: u8 = 1; pub fn own() -> u8 { Self::M } }\nimpl G<4> { pub const M: u8 = 2; }\n",
        {(3, 3)},
    ),
    "a reference by another name": (
        "pub trait Size {\n    const M: u8 = 1;\n    fn go(&self) -> u8;\n}\npub struct S;\nimpl Size for S { const M: u8 = 2; fn go(&self) -> u8 { 0 } }\n"
        "impl Size for &S { fn go(&self) -> u8 { Self::M } }\npub type R<'a> = &'a S;\npub fn f() -> u8 { <R<'static> as Size>::M }\n",
        {(7, 2), (9, 2)},
    ),
    "a function that no build has": (
        "#[cfg(not(loom))]\npub mod m {\n    pub const N: u8 = 1;\n    #[cfg(all(loom, test))]\n    pub fn f() -> u8 {\n        const M: u8 = 2;\n        M + N\n    }\n}\n",
        {(7, 6), (7, 3)},
    ),
    "a function in the value of another": (
        "pub const N: usize = 9;\npub const A: usize = {\n    const N: usize = 1;\n    const fn one() -> usize { N }\n    one()\n};\npub fn f() -> usize { N }\n",
        {(7, 1)},
    ),
    "an impl for one argument": (
        "pub trait Size {\n    const M: u8 = 1;\n}\npub struct G<T>(pub T);\nimpl Size for G<u8> { const M: u8 = 2; }\nimpl Size for G<u16> {}\npub fn b() -> u8 { <G<u16> as Size>::M }\n",
        {(7, 2)},
    ),
    "an impl for each argument": (
        "pub trait Size { const M: u8 = 1; }\npub struct G<'a, T>(pub &'a T);\nimpl<'a, T> Size for G<'a, T> {\n    const M: u8 = 2;\n}\npub fn b() -> u8 { <G<'_, u16> as Size>::M }\n",
        {(6, 4)},
    ),
    "two types of other crates": (
        "pub trait Size {\n    const M: u8 = 1;\n}\nimpl Size for std::io::Error { const M: u8 = 2; }\nimpl Size for std::fmt::Error {}\npub fn b() -> u8 { <std::fmt::Error as Size>::M }\n",
        {(6, 2)},
    ),
    "a reference": (
        "pub trait Size {\n    const M: u8;\n}\npub struct S;\nimpl Size for S { const M: u8 = 1; }\nimpl<T: Size> Size for &T { const M: u8 = 7; }\npub fn b() -> u8 { <&S as Size>::M }\n",
        {(7, 2)},
    ),
    "a value of a const parameter": ("pub const N: usize = 1;\npub struct G<const M: usize = N>;\n", {(2, 1)}),
}  # fmt: skip


@pytest.mark.parametrize(("code", "links"), WHICH.values(), ids=WHICH)
def test_which_of_several_a_name_means(tmp_path: Path, code: str, links: set[tuple[int, int]]) -> None:
    assert _by_line(tmp_path, code) == {(*link, True) for link in links}


def test_where_the_types_of_an_impl_decide_each_is_possible(tmp_path: Path) -> None:
    code = "pub struct G<T>(pub T);\nimpl G<u8> {\n    pub const M: u8 = 1;\n}\nimpl G<u16> {\n    pub const M: u8 = 2;\n}\npub type Short = u16;\npub fn f() -> u8 { G::<Short>::M }\n"
    assert _by_line(tmp_path, code) == {(9, 3, False), (9, 6, False)}


def test_what_shares_its_name_with_a_constant_keeps_its_own_links(tmp_path: Path) -> None:
    code = (
        "pub enum K { MAX, B }\npub trait Bound { const MAX: u8 = 1; }\nimpl Bound for K {}\npub fn b(k: K) -> u8 { match k { K::MAX => 1, K::B => 2 } }\n"
        "pub mod a {\n    pub struct LEN { pub x: u8 }\n    pub const LEN: u8 = 1;\n}\npub fn f(s: a::LEN) -> u8 { let a::LEN { x } = s; x }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    links = {
        (e.type, e.source_id.split(":")[1], e.target_id.split(":", 1)[1])
        for e in graph.iter_edges()
        if e.type in (EdgeType.USES_TYPE, EdgeType.READS)
    }
    assert {(EdgeType.USES_TYPE, "b", "K:Enum"), (EdgeType.USES_TYPE, "f", "a.LEN:Class"), (EdgeType.READS, "f", "a.LEN.x:Field")} <= links


def test_an_impl_for_one_argument_beside_a_trait_is_possible(tmp_path: Path) -> None:
    code = (
        "pub trait Size {\n    const M: u8 = 1;\n}\npub struct G<T>(pub T);\nimpl G<u8> {\n    pub const M: u8 = 2;\n}\nimpl Size for G<u16> {}\n"
        "pub fn b() -> u8 { G::<u16>::M }\n"
    )
    assert _by_line(tmp_path, code) == {(9, 6, False), (9, 2, False)}


def test_a_macro_that_declares_the_constant_itself(tmp_path: Path) -> None:
    code = "macro_rules! m { () => {{ const LEN: usize = 4; LEN }}; }\npub fn f() -> usize { m!() }\nmacro_rules! n { () => { LEN }; }\npub fn g() -> usize { n!() }\n"
    assert _of(tmp_path, L + code) == {"n!": ([4], True)}


S_OF_EACH = """struct A;
impl A { fn go(&self) {} }
struct B;
impl B { fn go(&self) {} }
"""
TWO_TYPES = {
    "in a function": 'pub fn f() {\n    #[cfg(feature = "a")]\n    static S: A = A;\n    #[cfg(not(feature = "a"))]\n    static S: B = B;\n    S.go();\n}\n',
    "in a module": '#[cfg(feature = "a")]\nstatic S: A = A;\n#[cfg(not(feature = "a"))]\nstatic S: B = B;\npub fn f() { S.go(); }\n',
}


@pytest.mark.parametrize("code", TWO_TYPES.values(), ids=TWO_TYPES)
def test_a_static_of_another_type_under_each_cfg(tmp_path: Path, code: str) -> None:
    """The one of each build is in use, whichever stands first."""
    files = {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n[features]\na = []\n', "src/lib.rs": S_OF_EACH + code}
    graph = build_graph(tmp_path, files)
    assert {dead_status(graph, f"src/lib.rs:{one}.go:Method") for one in "AB"} == {"alive"}


def test_a_constant_of_another_build_hides_no_variable(tmp_path: Path) -> None:
    code = (
        '#[cfg(feature = "a")]\npub const conn: u8 = 1;\npub struct C;\nimpl C { fn go(&self) -> u8 { 1 } }\n'
        '#[cfg(not(feature = "a"))]\npub fn g() -> u8 { let conn = C; conn.go() }\n#[cfg(feature = "a")]\npub fn h() -> u8 { conn }\n'
    )
    files = {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n[features]\na = []\n', "src/lib.rs": code}
    graph = build_graph(tmp_path, files)
    assert dead_status(graph, "src/lib.rs:C.go:Method") == "alive"
    assert _users(graph, "conn") == {"h": ([8], True)}


NAMED_LIKE_ONE = {
    "a use under a cfg": '#[cfg(feature = "a")]\nuse x::conn;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g() -> u8 { let conn = C; conn.go() }\n',
    "a glob under a cfg": '#[cfg(feature = "a")]\nuse x::*;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g() -> u8 { let conn = C; conn.go() }\n',
    "an arm": '#[cfg(feature = "a")]\nuse x::conn;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g(c: C) -> u8 { match c { conn => conn.go() } }\n',
    "a use under a cfg in the module above": '#[cfg(feature = "a")]\nuse x::conn;\nOF_C\n#[cfg(not(feature = "a"))]\npub mod m { use super::*; pub fn g(c: Option<C>) -> u8 { if let Some(conn) = c { conn.go() } else { 0 } } }\n',
    "a use under a cfg on the way": 'pub mod y { #[cfg(feature = "a")] pub use super::x::conn; }\nuse y::*;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g(c: Option<C>) -> u8 { match c { Some(conn) => conn.go(), None => 0 } }\n',
    "a module under a cfg on the way": '#[cfg(feature = "a")]\npub mod y { pub use super::x::conn; }\n#[cfg(not(feature = "a"))]\npub mod y { }\nuse y::*;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g(c: Option<C>) -> u8 { match c { Some(conn) => conn.go(), None => 0 } }\n',
    "a module by a use under a cfg": 'pub mod w { pub mod y { pub fn other() -> u8 { 2 } } }\n#[cfg(feature = "a")]\nuse x as y;\nuse w::*;\nuse y::*;\nOF_C\n#[cfg(not(feature = "a"))]\npub fn g(c: Option<C>) -> u8 { match c { Some(conn) => conn.go(), None => other() } }\n',
    "in a function": 'OF_C\npub fn g() -> u8 {\n    #[cfg(feature = "a")]\n    use x::conn;\n    #[cfg(not(feature = "a"))]\n    let conn = C;\n    #[cfg(not(feature = "a"))]\n    return conn.go();\n    #[cfg(feature = "a")]\n    conn\n}\n',
}


@pytest.mark.parametrize("code", NAMED_LIKE_ONE.values(), ids=NAMED_LIKE_ONE)
def test_a_variable_named_like_a_constant_keeps_its_calls(tmp_path: Path, code: str) -> None:
    code = "pub mod x { pub const conn: u8 = 1; }\n" + code.replace("OF_C", "pub struct C;\nimpl C { pub(crate) fn go(&self) -> u8 { 1 } }")
    files = {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n[features]\na = []\n', "src/lib.rs": code}
    assert dead_status(build_graph(tmp_path, files), "src/lib.rs:C.go:Method") == "alive"


def test_a_value_is_said_once_of_a_function_that_is_read_twice(tmp_path: Path) -> None:
    code = (
        "pub mod x { pub const N: u8 = 1; }\npub mod y { pub const N: u8 = 2; }\n#[cfg(unix)]\nuse x::N;\n#[cfg(windows)]\nuse y::N;\n"
        "pub struct S { pub a: u8 }\npub fn set(s: &mut S) { s.a = N; }\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    assert [e.metadata["values"] for e in graph.get_edges(edge_type=EdgeType.WRITES)] == [[[8, "N"]]]


MAY_BE_EITHER = {
    "a type of another crate for which a trait says it": (
        "pub trait Size {\n    const M: u8 = 1;\n}\npub struct G<X>(pub X);\nimpl G<std::fmt::Error> {\n    pub const M: u8 = 2;\n}\nimpl Size for G<std::io::Error> {}\npub fn f() -> u8 { G::<std::io::Error>::M }\n",
        {(9, 2), (9, 6)},
    ),
    "two types that end alike": (
        "pub mod a { pub struct T; }\npub mod b { pub struct T; }\npub struct G<X>(pub X);\npub trait Size { const M: u8 = 1; }\nimpl G<a::T> { pub const M: u8 = 2; }\n"
        "impl Size for G<b::T> {}\npub fn f() -> u8 { G::<b::T>::M }\n",
        {(7, 4), (7, 5)},
    ),
    "a type by another name": (
        "pub struct G<X>(pub X);\nimpl G<u8> { pub const M: u8 = 1; }\nimpl G<Box<u8>> { pub const M: u8 = 2; }\npub type V<T> = G<Box<T>>;\npub fn f() -> u8 { V::<u8>::M }\n",
        {(5, 2), (5, 3)},
    ),
    "a constant of the function as the argument": (
        "pub const N: usize = 3;\npub struct G<const K: usize>;\nimpl G<N> { pub const M: u8 = 1; }\nimpl G<4> { pub const M: u8 = 2; }\n"
        "pub fn f() -> u8 {\n    const N: usize = 4;\n    G::<N>::M\n}\n",
        {(7, 3), (7, 4)},
    ),
    "two traits of which one is in scope": (
        "pub mod a { pub trait A { const M: u8; } }\npub mod b { pub trait B { const M: u8; } }\npub struct S;\nimpl a::A for S { const M: u8 = 1; }\n"
        "impl b::B for S { const M: u8 = 2; }\npub fn f() -> u8 { use b::B; S::M }\n",
        {(6, 4), (6, 5)},
    ),
}


@pytest.mark.parametrize(("code", "links"), MAY_BE_EITHER.values(), ids=MAY_BE_EITHER)
def test_where_the_text_does_not_tell_each_is_possible(tmp_path: Path, code: str, links: set[tuple[int, int]]) -> None:
    assert _by_line(tmp_path, code) - {(7, 6, True)} == {(*link, False) for link in links}


def test_a_constant_of_a_block_hides_no_later_variable(tmp_path: Path) -> None:
    code = "pub struct C;\nimpl C { fn go(&self) {} }\npub fn g() {\n    { const conn: usize = 1; let _ = conn; }\n    let conn = C;\n    conn.go();\n}\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\n', "src/lib.rs": code})
    assert dead_status(graph, "src/lib.rs:C.go:Method") == "alive"


def test_a_type_of_another_crate_may_have_one_itself(tmp_path: Path) -> None:
    """``u8::BITS`` is std's, whatever a trait here says for ``u8``; the trait's is the one of ``<u8 as Size>::BITS``."""
    code = (
        "pub trait Size { const BITS: u32; const M: u32; }\nimpl Size for u8 {\n    const BITS: u32 = 3;\n    const M: u32 = 4;\n}\n"
        "pub fn std() -> u32 { u8::BITS }\npub fn own() -> u32 { <u8 as Size>::BITS }\npub fn only() -> u32 { u8::M }\n"
    )
    assert _by_line(tmp_path, code) == {(6, 3, False), (7, 3, True), (8, 4, False)}


def test_an_underscore_names_no_constant(tmp_path: Path) -> None:
    """``const _`` has no name (Rust Reference, unnamed constant): it uses others, and nobody uses it."""
    code = (
        "pub const LEN: usize = 3;\nconst _: () = assert!(LEN > 2);\npub fn f(v: Vec<u8>) -> Vec<u8> { v.into_iter().collect::<Vec<_>>() }\n"
        "pub fn g(mut v: Vec<u8>) {\n    const _: () = assert!(LEN > 1);\n    _ = v.pop();\n    let _ = v.pop().ok_or(1).map_err::<String, _>(|_| String::new());\n}\n"
        "pub fn h(x: Option<u8>) -> u8 { match x { Some(_) => 1, _ => 2 } }\n"
    )
    assert _by_line(tmp_path, code) == {(2, 1, True), (5, 1, True)}


def test_a_constant_is_that_of_the_block_where_the_name_stands(tmp_path: Path) -> None:
    """A value that is asked for from behind its block is read in its own; what follows on that line is read in the outer one again."""
    code = (
        "pub struct A;\nimpl A { pub fn go(&self) {} }\npub struct B;\nimpl B { pub fn go(&self) {} }\npub fn f() {\n    const X: A = A;\n"
        "    let a = {\n        const X: B = B;\n        X\n    };\n    (a, X).0.go();\n    X.go();\n}\n"
    )
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": code})
    calls = {(e.target_id.split(":")[1], place[0]) for e in graph.get_edges(edge_type=EdgeType.CALLS) for place in places_of(e.metadata)}
    assert calls == {("B.go", 11), ("A.go", 12)}


IN_NO_IMPL = {
    "Self of a macro's own form": "flags! {\n    pub struct Perm: u8 {\n        const LOW = 1;\n        const ALL = Self::LOW.bits() | Self::LOW.bits();\n    }\n}\n",
    "Self as a trait": "pub trait Size { const LOW: u8 = 1; }\nflags! { impl Perm { fn low() -> u8 { <Self as Size>::LOW } } }\n",
}


@pytest.mark.parametrize("code", IN_NO_IMPL.values(), ids=IN_NO_IMPL)
def test_a_self_that_is_nobody_s_ends_no_build(tmp_path: Path, code: str) -> None:
    """`bitflags! { .. const ALL = Self::READ.bits() .. }` stands outside of any impl, and a constant of that name somewhere else."""
    code = "pub mod conf { pub const LOW: u8 = 1; }\nmacro_rules! flags { ($($t:tt)*) => {}; }\npub fn f() -> u8 { conf::LOW }\n" + code
    assert _of(tmp_path, code, "conf.LOW") == {"f": ([3], True)}


def test_a_type_names_a_constant_of_its_own(tmp_path: Path) -> None:
    code = "pub struct Buf { all: [u8; Self::MAX] }\nimpl Buf { pub const MAX: usize = 4; }\n"
    assert _of(tmp_path, code, "Buf.MAX") == {"Buf": ([1], True)}


def test_a_constant_of_the_trait_above(tmp_path: Path) -> None:
    code = "pub trait Low { const MAX: usize = 1; }\npub trait High: Low {}\npub fn f<T: High>() -> usize { T::MAX }\n"
    assert _of(tmp_path, code, "Low.MAX") == {"f": ([3], True)}


def test_each_place_is_where_the_name_stands(tmp_path: Path) -> None:
    code = (
        "pub const LEN: usize = 3;\npub mod m { pub const LEN: usize = 4; }\npub fn f(é: usize) {\n"
        '    println!("é {LEN} {é:LEN$}\\n\n        {LEN}"); assert!(é > crate::m::LEN, "ü{LEN}");\n'
        '    println!("{}", format!("é{LEN}")); let _é = (LEN, vec![LEN; 2], [0; LEN]);\n    if matches!(é, LEN | 7..=m::LEN) {}\n}\n'
    )
    graph, seen = (
        build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": code}),
        0,
    )
    for edge in graph.get_edges(edge_type=EdgeType.REFERENCES):
        for line, column, *_ in places_of(edge.metadata):
            seen += 1
            assert code.splitlines()[line - 1][column:].startswith("LEN"), (line, column)
    assert seen == code.count("LEN") - 2


def test_the_lines_of_one_user_stand_in_one_link(tmp_path: Path) -> None:
    code = "pub fn f() -> usize {\n    let a = LEN;\n    a + LEN\n}\n"
    assert _of(tmp_path, L + code) == {"f": ([3, 4], True)}
