"""A Rust function that is handed on as a value is in use, wherever an expression may stand; a local name hides it.

rustc is the judge of these programs: with `cargo check` it calls `go` "never used" in each of `HIDDEN` and in none of `USED` (Rust 1.100)."""

from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

F = "fn go() -> i32 { 1 }\n"
T = "fn take(f: fn() -> i32) -> i32 { f() }\n"
USED = {
    "argument": F + T + "pub fn user() -> i32 { take(go) }\n",
    "turbofish argument": "fn go<T>() -> i32 { 1 }\nfn take(f: fn() -> i32) -> i32 { f() }\npub fn user() -> i32 { take(go::<u8>) }\n",
    "turbofish in Some(..)": "fn go<T>() -> i32 { 1 }\npub fn user() -> i32 { let f: Option<fn() -> i32> = Some(go::<u8>); f.unwrap()() }\n",
    "cast with as": F + "pub fn user() -> i32 { let p = go as *const (); p as usize as i32 }\n",
    "cast in an argument": F + "fn addr(p: *const ()) -> i32 { p as usize as i32 }\npub fn user() -> i32 { addr(go as *const ()) }\n",
    "let": F + "pub fn user() -> i32 { let f = go; f() }\n",
    "field of a struct": F + "struct S { f: fn() -> i32 }\npub fn user() -> i32 { let s = S { f: go }; (s.f)() }\n",
    "field shorthand": "struct S { go: fn() -> i32 }\nfn go() -> i32 { 1 }\npub fn user() -> i32 { let s = S { go }; (s.go)() }\n",
    "array": F + "pub fn user() -> i32 { let a: [fn() -> i32; 1] = [go]; a[0]() }\n",
    "tuple": F + "pub fn user() -> i32 { let a: (fn() -> i32, i32) = (go, 1); (a.0)() }\n",
    "reference": F + "pub fn user() -> i32 { let f: &fn() -> i32 = &(go as fn() -> i32); f() }\n",
    "static": F + "static TABLE: [fn() -> i32; 1] = [go];\npub fn user() -> i32 { TABLE[0]() }\n",
    "static, struct field": F + "struct S { f: fn() -> i32 }\nstatic SLOT: S = S { f: go };\npub fn user() -> i32 { (SLOT.f)() }\n",
    "static, cast": F + "struct S { p: usize }\nconst fn ptr(f: fn() -> i32) -> S { let _ = f; S { p: 0 } }\nstatic SLOT: S = ptr(go);\npub fn user() -> i32 { SLOT.p as i32 }\n",
    "const": F + "const FIRST: fn() -> i32 = go;\npub fn user() -> i32 { FIRST() }\n",
    "static in a function": F + "pub fn user() -> i32 { static T: [fn() -> i32; 1] = [go]; T[0]() }\n",
    "returned": F + "fn pick() -> fn() -> i32 { go }\npub fn user() -> i32 { pick()() }\n",
    "return statement": F + "fn pick() -> fn() -> i32 { return go; }\npub fn user() -> i32 { pick()() }\n",
    "match arm": F + "fn pick(n: i32) -> fn() -> i32 { match n { 0 => go, _ => go } }\npub fn user() -> i32 { pick(0)() }\n",
    "if branch": F + "pub fn user() -> i32 { let f: fn() -> i32 = if true { go } else { go }; f() }\n",
    "assignment": F + T + "pub fn user() -> i32 { let mut f: fn() -> i32 = || 0; f = go; f() }\n",
    "method, by its type": "struct S;\nimpl S { fn go() -> i32 { 1 } }\nfn take(f: fn() -> i32) -> i32 { f() }\npub fn user() -> i32 { take(S::go) }\n",
    "method, by its type, in a static": "struct S;\nimpl S { fn go() -> i32 { 1 } }\nstatic TABLE: [fn() -> i32; 1] = [S::go];\npub fn user() -> i32 { TABLE[0]() }\n",
    "Self::": "struct S;\nimpl S { fn go() -> i32 { 1 } fn all() -> i32 { let f: fn() -> i32 = Self::go; f() } }\npub fn user() -> i32 { S::all() }\n",
    "macro argument": F + "pub fn user() -> i32 { let v: Vec<fn() -> i32> = vec![go]; v[0]() }\n",
    "closure body": F + T + "pub fn user() -> i32 { let f = || -> fn() -> i32 { go }; f()() }\n",
    "array repeat [go; 2]": F + "pub fn user() -> i32 { let a: [fn() -> i32; 2] = [go; 2]; a[0]() }\n",
    "unsafe block's end": F + "pub fn user() -> i32 { let f: fn() -> i32 = unsafe { std::mem::transmute::<fn() -> i32, fn() -> i32>({ go }) }; f() }\n",
    "loop { break go }": F + "pub fn user() -> i32 { let f: fn() -> i32 = loop { break go }; f() }\n",
    "parenthesized (go)": F + "pub fn user() -> i32 { let f: fn() -> i32 = (go); f() }\n",
    "comparison": F + "pub fn user() -> i32 { (go as usize == 3) as i32 }\n",
    "associated const": "struct S;\nimpl S { const F: fn() -> i32 = Self::go; fn go() -> i32 { 1 } }\npub fn user() -> i32 { (S::F)() }\n",
    "path inner::go in a match": "mod inner { pub fn go() -> i32 { 1 } }\npub fn user() -> i32 { let f: fn() -> i32 = match 1 { _ => inner::go }; f() }\n",
    "<S>::go": "struct S;\nimpl S { fn go() -> i32 { 1 } }\npub fn user() -> i32 { let f: fn() -> i32 = match 1 { _ => <S>::go }; f() }\n",
    "<S as Tr>::go": "struct S;\ntrait Tr { fn go() -> i32; }\nimpl Tr for S { fn go() -> i32 { 1 } }\npub fn user() -> i32 { let f: fn() -> i32 = match 1 { _ => <S as Tr>::go }; f() }\n",
    "S::go::<u8> cast": "struct S;\nimpl S { fn go<X>() -> i32 { 1 } }\npub fn user() -> i32 { S::go::<u8> as usize as i32 }\n",
    "own macro, $f:expr": F + "macro_rules! run { ($f:expr) => { $f() } }\npub fn user() -> i32 { run!(go) }\n",
    "own macro that names it": F + "macro_rules! run { () => { go() } }\npub fn user() -> i32 { run!() }\n",
    "macro, path inner::go": "mod inner { pub fn go() -> i32 { 1 } }\npub fn user() -> i32 { let v: Vec<fn() -> i32> = vec![inner::go]; v[0]() }\n",
    "macro, cast in println": F + 'pub fn user() -> i32 { println!("{:?}", go as *const ()); 1 }\n',
    "closure in a macro": F + "pub fn user() -> i32 { let v = vec![|| go()]; v[0]() }\n",
    "async block's end": F + "pub fn user() -> i32 { let _x = async { go }; 1 }\n",
    "assign to field and index": F + "pub fn user() -> i32 { let mut a: [Option<fn() -> i32>; 1] = [None]; a[0] = Some(go); a[0].unwrap()() }\n",
    "another name": "mod inner { pub fn go() -> i32 { 1 } }\nuse inner::go as run;\nfn take(f: fn() -> i32) -> i32 { f() }\npub fn user() -> i32 { let f: fn() -> i32 = if true { run } else { run }; take(f) }\n",
    "let else": F + "pub fn user() -> i32 { let Some(f) = Some(go) else { return 0 }; f() }\n",
    "end of a const fn": F + "const fn pick() -> fn() -> i32 { { go } }\npub fn user() -> i32 { pick()() }\n",
    "tokens of a macro's own form": 'macro_rules! route { ($v:literal => $f:path) => { $f() } }\nmod inner { pub fn go() -> i32 { 1 } }\npub fn user() -> i32 { route!("/" => inner::go) }\n',
    "turbofish in a macro's own form": "macro_rules! route { ($v:literal => $f:expr) => { $f() } }\nfn go<T>() -> i32 { 1 }\npub fn user() -> i32 { route!(\"/\" => go::<u8>) }\n",
    "the right side of an argument with a name": F + "macro_rules! with { (f = $f:expr) => { $f() } }\npub fn user() -> i32 { with!(f = go) }\n",
    "a field's value in a macro's own form": F + "macro_rules! with { (f: $f:expr) => { $f() } }\npub fn user() -> i32 { with!(f: go) }\n",
}  # fmt: skip
HIDDEN = {
    "local go": F + "pub fn user() -> i32 { let go = 5; let x = go; if x > 1 { go } else { x } }\n",
    "parameter go": F + "pub fn user() -> i32 { h(1) }\nfn h(go: i32) -> i32 { match go { 0 => go, _ => go } }\n",
    "closure parameter go": F + "pub fn user() -> i32 { let f = |go: i32| go; f(1) }\n",
    "match binding go": F + "pub fn user() -> i32 { match 3 { go => go } }\n",
    "if let binding go": F + "pub fn user() -> i32 { if let Some(go) = Some(3) { go } else { 1 } }\n",
    "for go in": F + "pub fn user() -> i32 { let mut s = 0; for go in 0..3 { s += go; } s }\n",
    "shorthand of a local": F + "struct S { go: i32 }\npub fn user() -> i32 { let go = 1; let s = S { go }; s.go }\n",
    "field .go in a macro": F + 'struct S { go: i32 }\npub fn user() -> i32 { let s = S { go: 1 }; println!("{}", s.go); s.go }\n',
    "local go in a macro": F + 'pub fn user() -> i32 { let go = 1; println!("{}", go); 1 }\n',
    "stringify!(go)": F + "pub fn user() -> i32 { stringify!(go).len() as i32 }\n",
    "argument go = 1 of a macro": F + 'pub fn user() -> i32 { println!("{go}", go = 1); 1 }\n',
    "argument go: 1 of a macro": F + "macro_rules! m { ($n:ident: $v:expr) => { $v } }\npub fn user() -> i32 { m!(go: 1) }\n",
    "assignment to a local go": F + "pub fn user() -> i32 { let mut go = 1; if go > 0 { go = 2; } go }\n",
    "module go::x": F + "mod m { pub mod go { pub fn x() -> i32 { 1 } } }\nuse m::go as other;\npub fn user() -> i32 { let f: fn() -> i32 = if true { m::go::x } else { other::x }; f() }\n",
    "go of another module": F + "mod m { pub fn go() -> i32 { 2 } }\npub fn user() -> i32 { let f: fn() -> i32 = if true { m::go } else { m::go }; f() }\n",
}  # fmt: skip


@pytest.fixture(scope="module")
def verdicts(tmp_path_factory: pytest.TempPathFactory) -> dict[str, set[str]]:
    """Form -> the verdicts on the functions called ``go`` in its module; every ``user`` is called by ``main``."""
    forms = {**USED, **HIDDEN}
    modules = {name: f"c{n:02}" for n, name in enumerate(forms)}
    files = {f"src/{module}.rs": forms[name] for name, module in modules.items()}
    files["src/main.rs"] = (
        "".join(f"mod {m};\n" for m in modules.values()) + "fn main() {" + " ".join(f"{m}::user();" for m in modules.values()) + "}\n"
    )
    files["Cargo.toml"] = '[package]\nname = "values"\nversion = "0.1.0"\nedition = "2021"\n'
    found: dict[str, set[str]] = {name: set() for name in forms}
    by_file = {f"src/{module}.rs": name for name, module in modules.items()}
    for node in build_graph(tmp_path_factory.mktemp("values"), files).iter_nodes():
        if node.kind.value in ("Function", "Method") and node.name == "go" and node.file_path in by_file:
            found[by_file[node.file_path]].add((node.metadata or {}).get("dead_status", "none"))
    return found


@pytest.mark.parametrize("form", USED)
def test_a_function_that_is_handed_on_is_in_use(verdicts: dict[str, set[str]], form: str) -> None:
    assert verdicts[form] == {"alive"}


@pytest.mark.parametrize("form", HIDDEN)
def test_another_thing_of_that_name_keeps_nothing(verdicts: dict[str, set[str]], form: str) -> None:
    assert "dead" in verdicts[form]


@pytest.mark.parametrize("path", ["super::port", "crate::parse::port", "parse::port", "port"])
def test_a_function_that_an_attribute_names_by_a_path_is_in_use(tmp_path: Path, path: str) -> None:
    args = f"use crate::parse;\nuse crate::parse::port;\n#[derive(clap::Parser)]\npub struct Args {{ #[arg(value_parser = {path})]\nn: u16 }}\n"
    files = {
        "Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\n[dependencies]\nclap = "4"\n',
        "src/main.rs": "mod parse;\nfn main() {}\n",
        "src/parse.rs": "mod args;\npub fn port(s: &str) -> Result<u16, String> { Ok(1) }\npub fn spare() {}\n",
        "src/parse/args.rs": args,
    }
    nodes = {
        n.name: (n.metadata or {}).get("dead_status") for n in build_graph(tmp_path, files).iter_nodes() if n.file_path == "src/parse.rs"
    }
    assert (nodes["port"], nodes["spare"]) == ("alive", "dead")


def test_a_function_that_hands_only_itself_on_is_dead(tmp_path: Path) -> None:
    files = {"Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\n', "src/main.rs": "fn go() -> usize { go as usize }\nfn main() {}\n"}
    node = build_graph(tmp_path, files).get_node("src/main.rs:go:Function")
    assert node is not None and (node.metadata or {})["dead_status"] == "dead"


IN_TOKENS = """\
macro_rules! route { ($m:ident $v:literal => $f:expr) => { $f() } }
macro_rules! by_path { ($m:ident $v:literal => $f:path) => { $f() } }
pub trait Conv { type Out; }
impl Conv for u16 { type Out = A; }
pub struct A;
impl A {
    fn not_known() -> i32 { 1 }  // suspected
    fn known() -> i32 { 2 }  // dead
    fn of_a_generic() -> i32 { 3 }  // dead
    fn of_two() -> i32 { 4 }  // dead
    fn of_a_trait() -> i32 { 5 }  // dead
    fn in_its_type() -> i32 { 6 }  // alive
}
mod inner { pub fn known() -> i32 { 1 } }  // alive
pub struct W<T>(T);
impl<T> W<T> { fn of_a_generic() -> i32 { 1 } }  // alive
impl<T> W<T> { fn of_two() -> i32 { 1 } }  // alive
trait Has { fn of_a_trait() -> i32; }
impl Has for A { fn of_a_trait() -> i32 { 1 } }  // alive

pub fn user() -> i32 {
    route!(GET "/" => inner::known) + route!(GET "/" => W::<A>::of_a_generic)
        + by_path!(GET "/" => W<Vec<A>>::of_two) + route!(GET "/" => <A as Has>::of_a_trait) + route!(GET "/" => <A>::in_its_type)
        + route!(GET "/" => <u16 as Conv>::Out::not_known)
}
"""


def test_a_path_in_a_macros_own_form_keeps_what_it_may_mean_and_no_more(tmp_path: Path) -> None:
    files = {"Cargo.toml": '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": IN_TOKENS}
    said = {n.start_line: n.metadata or {} for n in build_graph(tmp_path, files).iter_nodes() if n.kind.value in ("Function", "Method")}
    lines = {i: line.rsplit("// ", 1) for i, line in enumerate(IN_TOKENS.splitlines(), 1) if "// " in line}
    assert {lines[i][0].strip(): said[i]["dead_status"] for i in lines} == {code.strip(): status for code, status in lines.values()}
    line = IN_TOKENS[: IN_TOKENS.index("::Out::not_known")].count("\n") + 1
    assert f"src/lib.rs:{line} calls `not_known`" in said[7]["dead_reason"]
