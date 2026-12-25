"""A macro call outside of any function uses what its words name, as one in a function does: ``fuzz_target!(|data| { parse(data); });``."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_ts_update_equals_fresh import _kept_and_fresh

pytest.importorskip("tree_sitter_rust")

MANIFEST = '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n'
RUN = "macro_rules! run { ($($t:tt)*) => { const _: () = { fn _f() { let _ = { $($t)* }; } }; } }\n"
HELPER = "fn helper(n: usize) -> usize { n }\n"
CALLED = {
    "a closure": "fuzz_target!(|data: &[u8]| { helper(data.len()); });",
    "a let": "fuzz_target!(|data: &[u8]| { let x = helper(1); drop(x); });",
    "its own macro": "run!(helper(1));",
    "statements": "run!(let x = helper(1); x);",
    "a static": "lazy_static! { static ref T: usize = helper(1); }",
    "a function in it": "proptest! { #[test] fn prop(x in 0..9usize) { helper(x); } }",
    "an inline module": "mod inner { run!(super::helper(1)); }",
    "an impl": "struct Own;\nimpl Own { run!(helper(1)); }",
    "one in another": "run!(run!(helper(1)));",
    "before a local of the name": "run!(helper(1); let helper = 2;);",
    "after the function with such a parameter": "proptest! { fn prop(helper: usize) { drop(helper); } fn two() { helper(1); } }",
    "another arm": "run!(a = f() => { let helper = 1; drop(helper); } b = g() => { helper(2); });",
    "a path beside a local": "run!(go x: { let helper = 1; crate::helper(helper) });",
}
# an item that the macro's words write is the caller itself
MADE_BY_THE_MACRO = {"a static": "src/lib.rs:T:Constant", "after the function with such a parameter": "src/lib.rs:two:Function"}
# in front of a `=>` can stand an expression as well as a pattern
CALLED |= {
    form: form
    for form in (
        "hashmap! { helper(1) => 2 }",
        "hashmap! { Some(helper(1)) => 2 }",
        'hashmap! { format!("{}", helper(1)) => 2 }',
        "hashmap! { helper(1) => helper(2) }",
        "hashmap! { crate::helper(1) => 2 }",
        "hashmap! { 1 => 2, helper(1) => 2 }",
        "pick!(x if helper(x) > 1 => 2, _ => 3);",
        "select! { v = other(), if helper(1) => { drop(v) } }",
        "select! { v = helper(1) => { drop(v) } }",
    )
}
USED_AT_LEAST = (
    # what an arm binds holds behind its `=>` alone
    "select! { helper = helper(rx) => { done(helper) } }",
    "select! { helper = spawn(helper) => done(helper), }",
    "select! { Some(helper) = helper(rx) => done(helper), }",
    "select! { helper = next(), if helper(1) => done(helper), }",
    "select! { helper = a.recv() => done(helper), _ = helper(rx) => {} }",
    "rows!(helper = other() => go(helper); helper(1));",
    "select! { v = all().map(|helper| helper.n) => { helper(v) } }",
    "select! { r = rx.recv() => { let helper = helper(r); done(helper) } }",
    "run!(@x { use a::go; helper(1) } => { helper(2) });",
    "run!(match helper(1) { helper => done(helper) });",
    "run!(if let Some(helper) = helper(1) { done(helper) });",
    "rows!(k: helper v = other() => { v });",
    "rows!(Some(helper(1)): 3 v = other() => { v });",
    "rows!(go |x: helper| helper(1));",
    "select! { Kind { helper: v } = other() => { helper(v) } }",
    "select! { crate::helper(v) = other() => { helper(v) } }",
    "route!(GET helper(1) => 2);",
    "hashmap! { Some(1).map(helper) => 2 }",
    "hashmap! { Some(helper) => 2 }",
    "hashmap! { helper => 2 }",
)
NAMED = {
    "a word": "criterion_group!(benches, helper);",
    "targets": "criterion_group! { name = benches; config = conf(); targets = helper }",
    "handed over": "run!(Some(1).map(helper));",
    "built with it": 'inventory::submit! { Plugin::new("x", helper) }',
    "a form of its own": 'route!(GET "/" => helper);',
    "a key that can be a variable": "rows! { 1 => 2, helper => go(1) }",
    "a key behind another row": "rows! { x: 1; helper => 2 }",
    "a form of its own, before a local": "run!(go x: { helper(1); let helper = 2; });",
}
NO_USE = {
    "a text": 'run!("helper");',
    "a key": "opt!(helper = 1);",
    "a local": "run!(let helper = |n: usize| n; helper(1));",
    "a local in square brackets": "run![let helper = |n: usize| n; helper(1)];",
    "a local in braces": "run! { let helper = |n: usize| n; helper(1) }",
    "locals of a pattern": "run!(let (helper, _b) = make(); helper(1));",
    "a local in a form of its own": "run!(go x: { let helper = |n: usize| n; helper(1) });",
    "if let in a form of its own": "run!(go x: { if let Some(helper) = f() { helper(1); } });",
    "what an arm takes apart": "select! { Some(helper) = other() => { drop(helper) } }",
    "what an arm binds": "select! { helper = other() => { drop(helper) } }",
    "a parameter": "proptest! { fn prop(helper: fn(usize)) { helper(1); } }",
    "a parameter in a form of its own": "proptest! { #[test] fn prop(helper in 0..9usize) { drop(helper); } }",
    "a closure's": "run!(|helper: fn(usize)| helper(1));",
}
PLACES = ("top", "in a function")


def _built(tmp_path: Path, code: str, place: str = "top", path: str = "src/lib.rs", beside: str = "") -> tuple[KnowledgeGraph, str, str]:
    code = beside + (code if place == "top" else f"pub fn user() {{\n{code}\n}}")
    files = {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": "pub fn nothing() {}\n",
        path: RUN + HELPER + code + ("\nfn main() {}\n" if "main" in path else "\n"),
    }
    if path.startswith("fuzz/"):
        files["fuzz/Cargo.toml"] = MANIFEST.replace("shop", "shop-fuzz") + f'[[bin]]\nname = "a"\npath = "{path.removeprefix("fuzz/")}"\n'
    return (
        build_graph(tmp_path, files),
        f"{path}:helper:Function",
        f"{path}:{path.rpartition('/')[2]}:File" if place == "top" else f"{path}:user:Function",
    )


def _links(graph: KnowledgeGraph, target: str) -> list[tuple[str, str, int]]:
    return [
        (e.type, e.source_id, e.metadata["call_line"]) for e in graph.iter_edges() if e.target_id == target and e.type != EdgeType.DEFINES
    ]


def _said(graph: KnowledgeGraph, target: str) -> str:
    node = graph.get_node(target)
    assert node is not None and node.metadata is not None
    return node.metadata.get("dead_detail") or node.metadata["dead_status"]


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", CALLED)
def test_a_call_in_it_has_its_file_as_the_caller(tmp_path: Path, form: str, place: str) -> None:
    graph, helper, user = _built(tmp_path, CALLED[form], place)
    if place == "top":
        user = MADE_BY_THE_MACRO.get(form, user)
    assert _said(graph, helper) == "alive"
    assert user in {source for kind, source, _ in _links(graph, helper) if kind == EdgeType.CALLS}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", NAMED)
def test_a_function_that_it_names_is_in_use(tmp_path: Path, form: str, place: str) -> None:
    graph, helper, user = _built(tmp_path, NAMED[form], place)
    assert _said(graph, helper) == "alive"
    links = [(e.type, e.source_id, e.confidence) for e in graph.iter_edges() if e.target_id == helper and e.type != EdgeType.DEFINES]
    called = form == "a form of its own, before a local"  # no more is known of it than that the name is used
    assert links == ([] if called else [(EdgeType.REFERENCES, user, MAY_RUN)])


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("words", USED_AT_LEAST)
def test_what_stands_in_front_of_an_arrow_keeps_the_function(tmp_path: Path, words: str, place: str) -> None:
    graph, helper, _ = _built(tmp_path, words, place)
    assert _said(graph, helper) == "alive"


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("form", NO_USE)
def test_a_text_a_key_and_a_local_are_no_use_of_it(tmp_path: Path, form: str, place: str) -> None:
    graph, helper, _ = _built(tmp_path, NO_USE[form], place)
    assert (_said(graph, helper), _links(graph, helper)) == ("confirmed", [])


@pytest.mark.parametrize("path", ["src/main.rs", "fuzz/fuzz_targets/a.rs", "benches/a.rs", "tests/a.rs"])
def test_in_each_kind_of_file(tmp_path: Path, path: str) -> None:
    graph, helper, user = _built(tmp_path, CALLED["a closure"], path=path)
    assert _links(graph, helper) == [(EdgeType.CALLS, user, 3)]
    assert _said(graph, helper) != "confirmed"


def test_a_local_in_brackets_ends_with_the_call(tmp_path: Path) -> None:
    graph, helper, user = _built(tmp_path, "run!(let helper = 1; drop(helper));\nhelper(2);", "in a function")
    assert _links(graph, helper) == [(EdgeType.CALLS, user, 5)]


FOR_EACH_TYPE = """pub struct Parts;
pub struct Path<T>(pub T);
pub trait FromParts<S> { fn from_parts(parts: &mut Parts, state: &S) -> Self; }
impl<T, S> FromParts<S> for Path<T> { fn from_parts(parts: &mut Parts, state: &S) -> Path<T> { todo!() } }
"""


@pytest.mark.parametrize("in_macro", [False, True])
def test_an_impl_for_each_type_is_found_whatever_the_argument_is(tmp_path: Path, in_macro: bool) -> None:
    body = "fn go<S>(parts: &mut Parts, state: &S) { <Path<u32> as FromParts<S>>::from_parts(parts, state); }"
    graph, _, _ = _built(tmp_path, FOR_EACH_TYPE + (f"pub fn make() {{ quote! {{ #[inline] {body} }} }}" if in_macro else body))
    user = "make" if in_macro else "go"
    assert [source for _, source, _ in _links(graph, "src/lib.rs:<Path as FromParts<S>>.from_parts:Method")] == [
        f"src/lib.rs:{user}:Function"
    ]


DEEP = """mod deep {
    pub struct Reader;
    impl Reader { pub fn helper(n: usize) -> usize { n } }
    pub fn helper(n: usize) -> usize { n }
}
"""
OUTER, INNER, OF_A_TYPE = "helper", "deep.helper", "deep.Reader.helper"
BROUGHT_IN = {  # which of the functions called `helper` a call leads to
    "use crate::deep::helper; helper(1);": {INNER},
    "helper(1); use crate::deep::helper;": {INNER},
    "use crate::deep::helper as h; h(1);": {INNER},
    "use crate::deep::*; helper(1);": {INNER},
    "use crate::deep; deep::helper(1);": {INNER},
    "use crate::deep::{Reader as R}; R::helper(1);": {OF_A_TYPE},
    "{ use crate::deep::helper; helper(1); } helper(2);": {INNER, OUTER},
    "{ use crate::deep::helper; } helper(2);": {OUTER},
    "{ { use crate::deep::helper; } helper(2); }": {OUTER},
    "use crate::deep::helper; { use crate::deep::Reader; Reader::helper(1); } helper(1);": {INNER, OF_A_TYPE},
    "use crate::deep::helper; { run!(helper(1)); }": {INNER},
    "run!(use crate::deep::helper;); helper(1);": {OUTER},
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("words", BROUGHT_IN)
def test_a_use_in_its_words_holds_in_its_block(tmp_path: Path, words: str, place: str) -> None:
    graph, _, user = _built(tmp_path, f"run!({words});", place, beside=DEEP)
    called = {e.target_id.split(":")[1] for e in graph.iter_edges() if e.source_id == user and e.type == EdgeType.CALLS}
    assert called == {"run!", *BROUGHT_IN[words]}
    if place == "top":
        told = {
            name: _said(graph, f"src/lib.rs:{name}:{kind}")
            for name, kind in ((OUTER, "Function"), (INNER, "Function"), (OF_A_TYPE, "Method"))
        }
        assert {name for name, said in told.items() if said == "alive"} == BROUGHT_IN[words]


@pytest.mark.parametrize(
    ("words", "kind"),
    [("go x: { let y = char(1); y }", EdgeType.CALLS), ("go x => char", EdgeType.REFERENCES), ("char(1)", EdgeType.CALLS)],
)
def test_a_function_can_have_the_name_of_a_primitive_type(tmp_path: Path, words: str, kind: EdgeType) -> None:
    graph, _, user = _built(tmp_path, f"run!({words});", beside="fn char(n: usize) -> usize { n }\n")
    char = "src/lib.rs:char:Function"
    assert _said(graph, char) == "alive"
    assert {(link, source) for link, source, _ in _links(graph, char)} == {(kind, user)}


@pytest.mark.parametrize(
    "words", ["use crate::deep::helper; helper(1);", "use crate::deep::*; helper(1);", "use crate::deep::helper as h; h(1);"]
)
def test_a_use_in_a_form_of_the_macro_s_own_keeps_the_function(tmp_path: Path, words: str) -> None:
    graph, _, _ = _built(tmp_path, f"run!(go x: {{ {words} }});", beside=DEEP)
    assert _said(graph, "src/lib.rs:deep.helper:Function") == "alive"


def test_what_only_test_modules_use_is_told_so(tmp_path: Path) -> None:
    code = """fn plain(n: usize) -> usize { n }
fn both(n: usize) -> usize { n }
fn gated(n: usize) -> usize { n }
fn word(n: usize) -> usize { n }
run!(both(1));
#[cfg(test)]
run!(gated(1));
#[cfg(test)]
mod tests {
    use super::*;
    proptest! { #[test] fn prop(x in 0..9usize) { helper(x); both(x); } }
    register!(word);
    #[test]
    fn t() { plain(1); }
}"""
    graph, helper, _ = _built(tmp_path, code)
    said = {name: _said(graph, helper.replace("helper", name)) for name in ("helper", "plain", "both", "gated", "word")}
    assert said == {"helper": "test_only", "plain": "test_only", "both": "alive", "gated": "test_only", "word": "test_only"}


def test_an_update_equals_a_fresh_build(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": MANIFEST,
        "src/lib.rs": f"mod other;\nmod targets;\n{RUN}pub {HELPER}",
        "src/other.rs": "pub fn go() {}\n",
        "src/targets.rs": "",
    }
    tests = "#[cfg(test)]\nmod tests { proptest! { #[test] fn p(x in 0..9usize) { crate::helper(x); crate::other::go(); } } }\n"
    steps = [
        lambda web, text=text: web.write("src/targets.rs", text)
        for text in ("run!(crate::helper(1));\n", f"run!(crate::helper(1));\n{tests}", tests, "group!(crate::helper);\n", "")
    ]
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", files, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))


def test_an_update_of_another_file_keeps_what_the_tests_use(tmp_path: Path) -> None:
    tests = "#[cfg(test)]\nmod tests { proptest! { #[test] fn p(x in 0..9usize) { crate::helper(x); crate::other::go(); } } }\n"
    lib = f"mod other;\nmod targets;\n{RUN}"
    files = {"Cargo.toml": MANIFEST, "src/lib.rs": f"{lib}pub {HELPER}", "src/other.rs": "pub fn go() {}\n", "src/targets.rs": tests}
    changes = [
        ("src/other.rs", "pub fn go() { word() }\nfn word() {}\n"),
        ("src/lib.rs", lib),
        ("src/other.rs", "\n"),
        ("src/lib.rs", f"{lib}pub {HELPER}pub fn user() {{ helper(1); }}\n"),
    ]
    steps = [lambda web, path=path, text=text: web.write(path, text) for path, text in changes]
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", files, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))


@pytest.mark.parametrize(
    "code", ["{ let helper = 1; drop(helper); helper(2); } ", "let helper = 1; ", "fn go(helper in 0..9) { helper(1); } "]
)
def test_twice_the_words_take_twice_the_time(tmp_path: Path, code: str) -> None:
    def seconds(n: int) -> float:
        files = {"Cargo.toml": MANIFEST, "src/lib.rs": HELPER + "run!(go x: " + code * n + ");\n"}
        begun = time.process_time()
        build_graph(tmp_path / str(n), files)
        return time.process_time() - begun

    seconds(10)
    assert seconds(8000) < 3 * seconds(4000) + 0.5
