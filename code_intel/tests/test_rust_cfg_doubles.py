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


def test_a_file_that_several_crates_bring_in(tmp_path: Path) -> None:
    """The file, and each file below it, stands in each of them under the `cfg`s that this one puts on it. What a crate has as its own is
    built with it; what it has from the library is built without `cfg(test)`, whatever the `cfg` that makes the code that asks a test."""
    files = {
        "Cargo.toml": FILES["Cargo.toml"],
        "src/lib.rs": """\
pub struct P;
pub mod one;
pub mod two;
#[cfg(not(a))] pub mod util;
#[cfg(a)] mod imp_a;
#[cfg(not(a))] mod imp_b;
#[cfg(a)] pub fn on_a(p: &P) { p.shut() }
#[cfg(not(a))] pub fn on_b(p: &P) { p.shut() }
#[cfg(a)] fn help() {}
#[cfg(not(a))] fn help() {}
#[cfg(a)] #[path = "deep/mod.rs"] pub mod near;
pub mod mid;
#[cfg(a)] pub fn at_one_depth() { near::low::deep() }
#[cfg(not(a))] pub fn at_the_other() { mid::far::low::deep() }
#[cfg(not(test))] pub fn real() {}
#[cfg(not(test))] pub fn now() {}
#[cfg(test)] pub fn now() {}
#[cfg(not(all(test, a)))] fn lock() {}
#[cfg(all(test, a))] fn lock() {}
pub fn locks() { lock() }
#[cfg(all(test, a))] fn locks_in_tests() { lock() }
""",
        "src/main.rs": """\
mod util;
#[cfg(a)] #[path = "one.rs"] mod pick;
#[cfg(not(a))] #[path = "two.rs"] mod pick;
#[cfg(a)] fn picks_one() { pick::go() }
#[cfg(not(a))] fn picks_two() { pick::go() }
fn main() { pick::go() }
#[cfg(a)] fn under_a(s: &util::sub::S) { util::sub::deep(); s.held() }
#[cfg(all(test, unix))]
mod tests {
    fn helper() { t::real(); t::now() }
    #[test] fn of_its_own() { crate::util::mine() }
    #[cfg(not(a))] #[test] fn of_the_library() { t::util::lent() }
}
""",
        "src/util/mod.rs": """\
pub mod sub;
#[cfg(a)] pub fn in_util() { sub::deep() }
#[cfg(not(test))] pub fn lent() {}
#[cfg(not(test))] pub fn mine() {}
#[cfg(test)] pub fn mine() {}
""",
        "src/util/sub.rs": "pub fn deep() {}\npub struct S;\nimpl S { pub fn held(&self) {} }\n",
        "src/one.rs": "pub fn go() {}\n",
        "src/two.rs": "pub fn go() {}\n",
        "src/imp_a.rs": "use crate::P;\nimpl P { pub fn shut(&self) { crate::help() } }\n",
        "src/imp_b.rs": "use crate::P;\nimpl P { pub fn shut(&self) {} }\n",
        "src/mid.rs": '#[cfg(not(a))] #[path = "deep/mod.rs"] pub mod far;\n',
        "src/deep/mod.rs": "pub mod low;\n",
        "src/deep/low.rs": "pub fn deep() {}\n",
        "tests/first.rs": """\
#[cfg(a)] mod common;
#[cfg(a)] impl common::more::Kit { fn open(&self) {} }
#[cfg(a)] fn opened(kit: &common::more::Kit) { kit.open() }
#[cfg(a)] #[test] fn one() { common::more::aid() }
""",
        "tests/second.rs": """\
pub struct P;
fn help() {}
mod common;
#[path = "../src/imp_a.rs"] mod imp_a;
impl common::more::Kit { fn open(&self) {} }
fn opened(kit: &common::more::Kit) { kit.open() }
#[cfg(not(a))] #[test] fn two() { common::more::aid() }
""",
        "tests/common/mod.rs": "pub mod more;\n",
        "tests/common/more.rs": "pub fn aid() {}\npub struct Kit;\n",
    }
    assert _calls(build_graph(tmp_path, files)) == {
        "lib:on_a": {"imp_a:P.shut"},
        "lib:on_b": {"imp_b:P.shut"},
        "lib:at_one_depth": {"low:deep"},
        "lib:at_the_other": {"low:deep"},
        "lib:locks": {"lib:lock*", "lib:lock#2*"},
        "lib:locks_in_tests": {"lib:lock#2"},
        "main:picks_one": {"one:go"},
        "main:picks_two": {"two:go"},
        "main:main": {"one:go*", "two:go*"},
        "main:under_a": {"sub:deep", "sub:S.held"},
        "main:tests.helper": {"lib:real", "lib:now"},
        "main:tests.of_its_own": {"mod:mine#2"},
        "main:tests.of_the_library": {"mod:lent"},
        "mod:in_util": {"sub:deep"},
        "imp_a:P.shut": {"lib:help"},
        "first:one": {"more:aid"},
        "first:opened": {"first:Kit.open"},
        "second:two": {"more:aid"},
        "second:opened": {"second:Kit.open"},
    }


def test_a_mod_line_has_its_own_cfgs_and_a_method_the_crates_of_its_type(tmp_path: Path) -> None:
    """A file that stands somewhere else as well, under another name or in another crate, is not what this name means there."""
    source = "pub fn go() {}\nimpl crate::P { pub fn sum(&self) {} }\n"
    files = {
        "Cargo.toml": FILES["Cargo.toml"],
        "src/lib.rs": """\
pub struct P;
#[cfg(a)] #[path = "fast.rs"] pub mod imp;
#[cfg(not(a))] #[path = "slow.rs"] pub mod imp;
#[cfg(all(test, a))] #[path = "slow.rs"] mod slow;
#[cfg(a)] pub fn under_a() { imp::go() }
pub fn neutral() { imp::go() }
#[cfg(a)] pub fn pick() {}
#[cfg(not(a))] pub fn pick() {}
pub mod kept;
#[cfg(a)] impl kept::Kept { pub fn open(&self) {} }
#[cfg(a)] pub fn opens(k: &kept::Kept) { k.open() }
""",
        "src/fast.rs": source,
        "src/slow.rs": source,
        "src/kept.rs": "pub struct Kept;\n",
        "src/main.rs": """\
mod kept;
#[cfg(not(a))] impl kept::Kept { pub fn open(&self) {} }
#[cfg(not(a))] fn opens(k: &kept::Kept) { k.open() }
fn main() {}
""",
        "tests/it.rs": """\
pub struct P;
#[path = "../src/slow.rs"] mod slow;
#[cfg(a)] fn under_a(p: &t::P) { t::imp::go(); p.sum() }
fn neutral(p: &t::P) { t::imp::go(); p.sum() }
""",
        "tests/top/main.rs": "#![cfg(a)]\nmod below;\n#[test] fn t() { below::asks() }\n",
        "tests/top/below.rs": "pub fn asks() { t::pick() }\n",
        "tests/a_first.rs": "#[cfg(a)] mod shared;\n",
        "tests/shared.rs": "#[cfg(not(a))] #[test] fn as_a_crate_of_its_own() { t::pick() }\n",
    }
    assert _calls(build_graph(tmp_path, files)) == {
        "lib:under_a": {"fast:go"},
        "lib:neutral": {"fast:go*", "slow:go*"},
        "lib:opens": {"lib:Kept.open"},
        "main:opens": {"main:Kept.open"},
        "it:under_a": {"fast:go", "fast:P.sum"},
        "it:neutral": {"fast:go*", "slow:go*", "fast:P.sum*", "slow:P.sum*"},
        "main:t": {"below:asks"},
        "below:asks": {"lib:pick"},
        "shared:as_a_crate_of_its_own": {"lib:pick#2"},
    }


def test_an_impl_for_a_type_of_the_library_in_a_file_that_a_binary_has_too(tmp_path: Path) -> None:
    """A trait that this file declares, or one with a type of this file among its arguments, may be implemented there for the library's type."""
    files = {
        "Cargo.toml": FILES["Cargo.toml"],
        "src/lib.rs": "pub struct P;\npub struct Q;\n#[cfg(test)] mod test_util;\n",
        "src/test_util.rs": """\
use crate::{P, Q};
pub trait Ext { fn ext(&self); fn made() -> Self; }
impl Ext for P { fn ext(&self) {} fn made() -> P { P } }
pub struct Mine;
impl From<Mine> for P { fn from(_: Mine) -> P { P } }
impl Q { pub fn own(&self) {} }
""",
        "src/main.rs": """\
use t::P;
struct Q;
#[cfg(test)] mod test_util;
fn main() {}
#[cfg(test)]
mod tests {
    use crate::{P, test_util::{Ext, Mine}};
    #[test] fn t() { let q = P::made(); q.ext(); P::from(Mine); }
}
""",
        "tests/it.rs": """\
use t::P;
struct Q;
#[path = "../src/test_util.rs"] mod test_util;
use test_util::Ext;
#[test] fn t() { let p: P = P; p.ext() }
""",
    }
    assert _calls(build_graph(tmp_path, files)) == {
        "main:tests.t": {"test_util:<P as Ext>.ext", "test_util:<P as Ext>.made", "test_util:<P as From<Mine>>.from"},
        "it:t": {"test_util:<P as Ext>.ext"},
    }


def test_an_attribute_leads_to_each_macro_that_its_name_is(tmp_path: Path) -> None:
    """It is asked for by the item that it stands on, and not by the function that was read last."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["macros", "app"]\n',
        "macros/Cargo.toml": '[package]\nname = "macros"\nversion = "0.1.0"\nedition = "2021"\n[lib]\nproc-macro = true\n',
        "macros/src/lib.rs": """\
use proc_macro::TokenStream;
#[proc_macro_attribute]
pub fn traced(_with: TokenStream, on: TokenStream) -> TokenStream { on }
""",
        "app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nmacros = { path = "../macros" }\nother = "1"\n',
        "app/src/lib.rs": """\
#[cfg(a)] use other::kept as mark;
#[cfg(not(a))] use macros::traced as mark;
#[mark] pub fn neutral() {}
#[cfg(a)] #[mark] pub fn under_a() {}
#[cfg(not(a))] #[mark] pub fn under_the_other() {}
LAST
""",
    }
    for at, last in enumerate(("#[cfg(a)] pub fn last() {}", "#[cfg(not(a))] pub fn last() {}")):
        now = {**files, "app/src/lib.rs": files["app/src/lib.rs"].replace("LAST", last)}
        assert _calls(build_graph(tmp_path / str(at), now)) == {"lib:neutral": {"lib:traced"}, "lib:under_the_other": {"lib:traced"}}, last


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
