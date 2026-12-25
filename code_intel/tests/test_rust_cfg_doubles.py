"""One name for two things, each under a `cfg` of its own: a call by that name leads to each of them."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

pytest.importorskip("tree_sitter_rust")

A, B = "#[cfg(a)] ", "#[cfg(not(a))] "


def _go(name: str, inner: str) -> str:
    return f"pub fn {name}_go() {{ {inner}() }}\nfn {inner}() {{}}\n"


def _two(name: str) -> dict[str, str]:
    return {f"src/{name}_1.rs": _go(name, f"{name}_inner"), f"src/{name}_2.rs": _go(name, f"{name}_other")}


# what stands behind `->` are the calls of the function: file:function, `*` for one whose link says cfg_twin
MAIN = f"""\
#![allow(dead_code, unused_imports, unexpected_cfgs)]
{A}mod named_1; {B}mod named_2;
{A}use named_1::named_go;
{B}use named_2::named_go;
{A}mod glob_1; {B}mod glob_2; mod plain;
{A}pub use glob_1::*;
{B}pub use glob_2::*;
pub use plain::*;
{A}#[path = "file_1.rs"] mod file;
{B}#[path = "file_2.rs"] mod file;
{A}mod alias_1; {B}mod alias_2;
{A}use alias_1 as alias;
{B}use alias_2 as alias;
{A}mod renamed_1; {B}mod renamed_2;
{A}use renamed_1::first as renamed;
{B}use renamed_2::second as renamed;
{A}mod beside_1;
{A}use beside_1::beside_go;
{B}fn beside_go() {{}}
{A}mod body;
{B}mod body {{ pub fn body_go() {{}} }}
{A}mod ty_1; {B}mod ty_2;
{A}use ty_1::Ty;
{B}use ty_2::Ty;
{A}mod outer_1; {B}mod outer_2;
{A}use outer_1::outer_go;
{B}use outer_2::outer_go;
#[path = "whole_1.rs"] mod whole;
#[path = "whole_2.rs"] mod whole;
#[cfg(not(test))] mod mock_1; #[cfg(test)] mod mock_2;
#[cfg(test)] use mock_2::mock_go;
#[cfg(not(test))] use mock_1::mock_go;
{A}use plain::Space;
fn Space() {{}}
mod real;
pub trait Counted {{ fn total(&self) {{}} }}
{A}use real::Stock;
{B}struct Stock;
{B}
impl Stock {{
    fn count(&self) {{}}
}}
{B}
impl std::ops::Deref for Stock {{
    type Target = Mocked;
    fn deref(&self) -> &Mocked {{ &Mocked }}
}}
{B}
impl Counted for Stock {{}}
struct Mocked;
{B}mod mixed;
{B}pub use mixed::*;
{A}fn mixed_go() {{}}
{A}struct Mix;
{A}
impl Mix {{
    fn mix_go(&self) {{}}
}}
mod picks;
{A}use plain::only_plain as picked;
{B}use picks::*;
impl Mocked {{
    fn held(&self) {{}}
}}
{A}struct Pipe;
{B}struct Pipe;
{A}
impl Pipe {{
    fn shut(&self) {{}}
}}
{B}mod pipe;
{A}type Shape = ty_1::Ty;
{B}type Shape = ty_2::Ty;
{A}#[cfg(c)] use ty_1::One as Three;
{A}#[cfg(not(c))] type Three = u8;
{B}struct Three;
{B}
impl Three {{
    fn read(&self) {{}}
}}

struct Holds {{ ty: Ty, list: Vec<Ty> }}
impl Ty {{
    fn shared(&self) {{ self.ty_go() }}  // -> ty_1:Ty.ty_go* ty_2:Ty.ty_go*
}}
fn by_name() {{ named_go() }}  // -> named_1:named_go* named_2:named_go*
fn by_globs() {{ glob_go() }}  // -> glob_1:glob_go* glob_2:glob_go*
fn by_a_plain_glob() {{ only_plain() }}  // -> plain:only_plain
fn by_file() {{ file::file_go() }}  // -> file_1:file_go* file_2:file_go*
fn by_alias() {{ alias::alias_go() }}  // -> alias_1:alias_go* alias_2:alias_go*
fn by_new_name() {{ renamed() }}  // -> renamed_1:first* renamed_2:second*
fn by_an_item() {{ beside_go() }}  // -> beside_1:beside_go* main:beside_go*
fn by_a_body() {{ body::body_go() }}  // -> body:body_go* main:body.body_go*
fn by_type() {{ Ty::new().ty_go() }}  // -> ty_1:Ty.new* ty_1:Ty.ty_go* ty_2:Ty.new* ty_2:Ty.ty_go*
fn by_a_type_beside_a_use(s: &Stock) {{ s.count() }}  // -> main:Stock.count* real:Stock.count*
fn by_what_it_derefs_to(s: &Stock) {{ s.held() }}  // -> main:Mocked.held* real:Kept.held*
fn by_an_item_beside_a_glob(m: &Mix) {{ mixed_go(); m.mix_go() }}  // -> main:mixed_go* mixed:mixed_go* main:Mix.mix_go* mixed:Mix.mix_go*
fn by_a_use_beside_a_glob() {{ picked() }}  // -> plain:only_plain* picks:picked*
fn by_a_use_beside_a_glob_in_a_function() {{  // -> plain:only_plain* picks:chosen*
    {A}use plain::only_plain as chosen;
    {B}use picks::*;
    chosen()
}}
{A}fn by_a_glob_that_is_not_there(m: &Mix) {{ m.mix_go() }}  // -> main:Mix.mix_go
fn by_two_aliases(s: &Shape) {{ s.ty_go() }}  // -> ty_1:Ty.ty_go* ty_2:Ty.ty_go*
{A}fn by_the_first_alias(s: &Shape) {{ s.ty_go() }}  // -> ty_1:Ty.ty_go
{B}fn by_the_second_alias(s: &Shape) {{ s.ty_go() }}  // -> ty_2:Ty.ty_go
{B}fn by_the_last_of_three(t: &Three) {{ t.read() }}  // -> main:Three.read
{A}#[cfg(c)] fn by_the_first_of_three(t: &Three) {{ t.read() }}  // -> ty_1:One.read
fn in_a_block(t: &Ty, s: &Shape, h: &Holds) {{  // -> ty_2:Ty.ty_go
    {B}{{ t.ty_go(); s.ty_go(); h.ty.ty_go(); }}
}}
fn in_a_statement() {{  // -> ty_1:Ty.new* ty_2:Ty.new* ty_1:Ty.ty_go
    let t = Ty::new();
    {A}t.ty_go();
}}
fn in_a_block_by_methods_of_two_modules(p: &Pipe) {{ {A}{{ p.shut(); }} }}  // -> main:Pipe.shut
fn by_methods_of_two_modules(p: &Pipe) {{ p.shut() }}  // -> main:Pipe.shut* pipe:Pipe.shut*
fn by_field(h: &Holds) {{ h.ty.ty_go(); }}  // -> ty_1:Ty.ty_go* ty_2:Ty.ty_go*
fn by_element(h: &Holds) {{ for t in &h.list {{ t.ty_go(); }} }}  // -> ty_1:Ty.ty_go* ty_2:Ty.ty_go*
fn by_shared(t: &Ty) {{ t.shared() }}  // -> main:Ty.shared
fn by_other_types(t: &Ty) {{ t.open().read() }}  // -> ty_1:One.read* ty_1:Ty.open* ty_2:Ty.open* ty_2:Two.read*
fn by_one_alone(t: &Ty) {{ {B}t.only_two(); }}  // -> ty_2:Ty.only_two
fn by_a_value() {{ let f: fn() = named_go; f() }}  // refs named_1:named_go named_2:named_go
fn by_nested() {{ outer_go() }}  // -> inner_1:outer_go* inner_2:outer_go* outer_2:outer_go*
fn by_whole_files() {{ whole::whole_go() }}  // -> whole_1:whole_go* whole_2:whole_go*
fn by_a_mock() {{ mock_go() }}  // -> mock_1:mock_go
fn by_its_own_path() {{ {A}named_1::named_go(); }}  // -> named_1:named_go
fn in_a_function() {{  // -> alias_1:alias_go* alias_2:alias_go*
    {A}use alias_1::alias_go as go;
    {B}use alias_2::alias_go as go;
    go()
}}
{A}fn under_one_cfg() {{ named_go() }}  // -> named_1:named_go
{B}fn under_the_other() {{ named_go(); Ty::new().ty_go() }}  // -> named_2:named_go ty_2:Ty.new ty_2:Ty.ty_go
{B}#[cfg(feature = "x")] fn under_two() {{ glob_go() }}  // -> glob_2:glob_go
fn by_two_on_a_line() {{ named_go(); only_plain() }}  // -> named_1:named_go* named_2:named_go* plain:only_plain
fn by_the_function_of_a_name() {{ Space() }}  // -> main:Space
#[test]
fn a_test() {{ mock_go() }}  // -> mock_2:mock_go
fn main() {{}}
"""
TY = """\
pub struct Ty;
pub struct {0};
impl Ty {{
    pub fn new() -> Ty {{ Ty }}
    pub fn ty_go(&self) {{ self.own() }}  // -> ty_{1}:Ty.own
    pub fn open(&self) -> {0} {{ {0} }}
    fn own(&self) {{}}
    {2}
}}
impl {0} {{ pub fn read(&self) {{}} }}
"""
REAL = """\
pub struct Stock;
impl Stock {
    pub fn count(&self) {}
    pub fn twice(&self) { self.count() }  // -> real:Stock.count
}
impl std::ops::Deref for Stock {
    type Target = Kept;
    fn deref(&self) -> &Kept { &Kept }
}
pub struct Kept;
impl Kept {
    pub fn held(&self) {}
}
pub fn of_its_own_file(s: &Stock) { s.count() }  // -> real:Stock.count
pub fn through_its_own_deref(s: &Stock) { s.held() }  // -> real:Kept.held
"""
FILES = {
    "Cargo.toml": '[package]\nname = "t"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/main.rs": MAIN,
    **{k: v for name in ("named", "glob", "file", "alias", "mock") for k, v in _two(name).items()},
    "src/plain.rs": "pub fn only_plain() {}\npub fn glob_unused() {}\npub struct Space {}\n",
    "src/real.rs": REAL,
    "src/mixed.rs": "pub fn mixed_go() {}\npub struct Mix;\nimpl Mix {\n    pub fn mix_go(&self) {}\n}\n",
    "src/pipe.rs": "impl super::Pipe {\n    pub fn shut(&self) {}\n}\n",
    "src/picks.rs": "pub fn picked() {}\npub fn chosen() {}\n",
    "src/renamed_1.rs": "pub fn first() {}\n",
    "src/renamed_2.rs": "pub fn second() {}\n",
    "src/beside_1.rs": "pub fn beside_go() {}\n",
    "src/body.rs": "pub fn body_go() {}\n",
    "src/ty_1.rs": TY.format("One", 1, ""),
    "src/ty_2.rs": TY.format("Two", 2, "pub fn only_two(&self) {}"),
    "src/outer_1.rs": '#[cfg(c)] #[path = "inner_1.rs"] mod inner;\n#[cfg(not(c))] #[path = "inner_2.rs"] mod inner;\npub use inner::outer_go;\n',
    "src/inner_1.rs": "pub fn outer_go() {}\n",
    "src/inner_2.rs": "pub fn outer_go() {}\n",
    "src/outer_2.rs": "pub fn outer_go() {}\n",
    "src/whole_1.rs": "#![cfg(a)]\npub fn whole_go() {}\n",
    "src/whole_2.rs": "#![cfg(not(a))]\npub fn whole_go() {}\n",
}


def _short(node_id: str) -> str:
    path, name, _kind = node_id.rsplit(":", 2)
    return f"{Path(path).stem}:{name}"


@pytest.fixture(scope="module")
def graph(tmp_path_factory: pytest.TempPathFactory):
    return build_graph(tmp_path_factory.mktemp("doubles"), FILES)


def _calls(graph) -> dict[str, set[str]]:
    calls: dict[str, set[str]] = {}
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        calls.setdefault(_short(e.source_id), set()).add(_short(e.target_id) + "*" * bool((e.metadata or {}).get("cfg_twin")))
        assert e.confidence == (0.8 if (e.metadata or {})["resolution_tier"] == "receiver_method" else 1.0)
    return calls


def test_a_call_leads_to_each_thing_that_its_name_is_under_a_cfg(graph) -> None:
    calls = _calls(graph)
    want, refs = {}, {}
    for path, text in FILES.items():
        owner = ""
        for line in text.splitlines():
            owner = m[1] + "." if (m := re.match(r"impl (\w+)", line)) else "" if line.startswith("}") else owner
            if m := re.match(r"\s*(?:#\[cfg\(.*?\)\] )*(?:pub )?fn (\w+).*// (->|refs) (.*)", line):
                (want if m[2] == "->" else refs)[f"{Path(path).stem}:{owner}{m[1]}"] = set(m[3].split())
    assert {"main:by_the_second_alias", "main:under_two"} <= want.keys()  # those under a `cfg` are read, too
    assert {name: calls.get(name, set()) for name in want} == want
    for name, used in refs.items():
        node = next(n for n in graph.iter_nodes() if n.id.startswith("src/") and _short(n.id) == name)
        assert used == {_short(r) for r in (node.metadata or {}).get("dead_code_refs", ())}


def test_the_tests_of_a_crate_and_the_two_bodies_of_a_mod(tmp_path: Path) -> None:
    """What stands around a name counts for a `use` and a `mod` as for a function. A library is built without `cfg(test)` for the tests of
    another crate, also of its own package. A file that two `mod`s bring in stands under what both have."""
    lib = """\
pub mod sys { pub fn go() {} }
#[cfg(a)] pub mod x { pub use crate::sys::go; }
#[cfg(not(a))] pub mod x { pub fn go() {} }
#[cfg(a)] pub fn under_a() { x::go() }
#[cfg(not(a))] pub fn under_the_other() { x::go() }
#[cfg(not(test))] pub fn now() {}
#[cfg(test)] pub fn now() {}
#[cfg(not(test))] pub fn real() {}
#[cfg(a)] #[path = "imp.rs"] pub mod first;
#[cfg(not(a))] #[path = "imp.rs"] pub mod second;
#[cfg(not(a))] pub fn side() {}
#[cfg(a)] pub mod never { #[cfg(not(a))] pub fn first() { second() } #[cfg(not(a))] fn second() {} }
#[cfg(a)] pub mod shared;
#[cfg(test)]
mod tests {
    #[cfg(a)] use crate::sys::go;
    #[cfg(not(a))] fn go() {}
    #[test] fn by_a_use_or_a_function() { go(); }
    #[test] fn of_its_own_crate() { crate::now(); }
}
"""
    other = "#[test] fn of_another_crate() { t::now(); t::real(); }\n"
    files = {
        "Cargo.toml": FILES["Cargo.toml"],
        "src/lib.rs": lib,
        "src/imp.rs": "pub fn run() { #[cfg(not(a))] crate::side(); }\n",
        "src/shared.rs": "pub fn both() {}\n",
        "src/main.rs": f"mod shared;\nfn main() {{ #[cfg(not(a))] shared::both(); }}\n#[cfg(test)]\nmod tests {{\n    {other}}}\n",
        "tests/whole.rs": f"mod utils;\n{other}#[cfg(test)]\nmod inner {{\n    {other}    #[test] fn by_a_helper() {{ super::utils::command::run(); }}\n}}\n",
        "tests/more.rs": "mod utils;\n#[test] fn by_a_helper() { utils::command::run(); }\n",
        "tests/utils/mod.rs": "#[cfg(test)] pub mod command;\n",
        "tests/utils/command.rs": "pub fn run() {}\n",
    }
    assert _calls(build_graph(tmp_path, files)) == {
        "lib:under_a": {"lib:sys.go"},
        "lib:under_the_other": {"lib:x.go"},
        "lib:tests.by_a_use_or_a_function": {"lib:sys.go*", "lib:tests.go*"},
        "lib:tests.of_its_own_crate": {"lib:now#2"},
        "main:tests.of_another_crate": {"lib:now", "lib:real"},
        "whole:of_another_crate": {"lib:now", "lib:real"},
        "whole:inner.of_another_crate": {"lib:now", "lib:real"},
        "whole:inner.by_a_helper": {"command:run"},
        "more:by_a_helper": {"command:run"},
        "imp:run": {"lib:side"},
        "lib:never.first": {"lib:never.second"},
        "main:main": {"shared:both"},
    }


def test_an_impl_belongs_to_the_type_that_is_built_with_it(graph) -> None:
    """The impl stands under the `cfg` of one of the two types that its name means."""
    who = {_short(e.source_id) for e in graph.get_edges(edge_type=EdgeType.IMPLEMENTS) if _short(e.target_id) == "main:Counted"}
    assert who == {"main:Stock"}


def test_what_runs_under_one_cfg_is_not_dead(tmp_path: Path) -> None:
    """Of each pair the second was told dead with all that it calls."""
    main = MAIN.replace(
        "fn main() {}", "fn main() { by_name(); by_globs(); by_file(); by_alias(); by_type(); by_a_body(); by_an_item(); by_new_name(); }"
    )
    g = build_graph(tmp_path, {**FILES, "src/main.rs": main})
    said = {_short(n.id): (n.metadata or {}).get("dead_status") for n in g.iter_nodes() if n.id.endswith((":Function", ":Method"))}
    runs = [
        f"{name}_{side}:{name}_{what}"
        for name in ("named", "glob", "file", "alias")
        for side, inner in ((1, "inner"), (2, "other"))
        for what in ("go", inner)
    ]
    runs += [
        "ty_1:Ty.own",
        "ty_2:Ty.own",
        "body:body_go",
        "main:body.body_go",
        "beside_1:beside_go",
        "main:beside_go",
        "renamed_1:first",
        "renamed_2:second",
    ]
    assert {name: said[name] for name in runs} == dict.fromkeys(runs, "alive")
    assert [said[name] for name in ("plain:only_plain", "plain:glob_unused", "ty_2:Ty.only_two", "mock_1:mock_inner")] == ["dead"] * 4


@pytest.mark.skipif(shutil.which("rustc") is None, reason="needs rustc")
@pytest.mark.parametrize("cfgs", [(), ("a",), ("a", "c")])
@pytest.mark.parametrize("test", [False, True])
def test_rustc_takes_the_program_under_each_cfg(tmp_path: Path, cfgs: tuple[str, ...], test: bool) -> None:
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    command = [
        "rustc",
        "--edition",
        "2021",
        "--emit=metadata",
        "-A",
        "warnings",
        "--out-dir",
        str(tmp_path),
        *(x for c in cfgs for x in ("--cfg", c)),
    ]
    done = subprocess.run(
        [*command, *(["--test"] if test else []), str(tmp_path / "src/main.rs")], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
