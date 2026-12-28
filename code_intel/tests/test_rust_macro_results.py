"""Types returned by workspace declarative macros travel like other expression types."""

from __future__ import annotations

import pytest

from code_intel.tests.graph_fixture import build_graph, call_pairs
from pipeline.languages.rust import Grammar
from pipeline.languages.rust_calls import CallTracer
from pipeline.languages.rust_rules import MacroRules

pytest.importorskip("tree_sitter_rust")

SOURCE = """\
#[macro_use] mod macros;

pub struct Router { pub inner: Inner }
pub struct Inner;

impl Inner { fn field(&self) {} fn direct(&self) {} fn from_else(&self) {} }
impl Router {
    fn direct(&self) {}
    fn bound(&self) {}
    fn module(&self) {}
    fn expression(&self) {}
    fn matched(&self) {}
    fn nested(&self) {}
    fn returned(&self) {}
    fn arm(&self) {}
    fn call(&self) {}
    fn tap(&self) {}
    fn tried(&self) {}
    fn awaited(&self) {}
    fn shadowed(&self) {}
    fn exits(&self) {}
    fn local_never(&self) {}
    fn default_arm(&self) {}
    fn result_else(&self) {}
    fn same_result(&self) {}
    fn from_list(&self) {}
}

macro_rules! router { () => { Router { inner: Inner } }; }
macro_rules! keep { ($value:expr) => { $value }; }
macro_rules! get { ($value:expr) => { match $value { Ok(x) => x, Err(_) => panic!("no") } }; }
macro_rules! nested { () => { router!() }; }
macro_rules! choose { (inner) => { Inner }; (router) => { Router { inner: Inner } }; }
macro_rules! made { () => { make() }; }
macro_rules! tap {
    ($s:ident, mut $inner:ident => { $($stmt:stmt)* }) => {
        #[allow(redundant_semicolons)]
        { let mut $inner = $s.inner; $($stmt)*; Router { inner: $inner } }
    };
}
macro_rules! future { () => { async { make() } }; }
macro_rules! result { () => { available() }; }
macro_rules! shadow { () => { Inner }; }
macro_rules! shadow { () => { make() }; }

fn make() -> Router { Router { inner: Inner } }
fn available() -> Result<Router, u8> { Ok(make()) }
fn returns() -> Router { router!() }
fn many() -> Option<Vec<Router>> { None }
fn stop() -> ! { panic!("stop") }

impl Default for Router { fn default() -> Self { make() } }
impl Named for String {}
trait Named { fn custom_name(&self) {} }
macro_rules! choose_value {
    ($error:expr) => { match available() { Ok(value) => value, Err(_) => $error } };
}
macro_rules! recover_result {
    () => { match available() { Ok(value) => value, Err(_) => make() } };
}
macro_rules! recover_list {
    () => { match many() { Some(value) => value, None => Vec::new() } };
}
macro_rules! if_result {
    ($input:expr) => { if let Ok(value) = $input { value } else { stop() } };
}
macro_rules! external_or_string {
    ($flag:expr) => { if $flag { String::new() } else { external::name() } };
}
pub fn reach_extension(flag: bool) { external_or_string!(flag).custom_name(); }
mod nested_arguments { pub fn run() { assert_eq!(made!().inner.field(), ()); } }
pub fn ordinary_tuple(flag: bool) {
    let (_, selected) = if flag {
        match available() {
            Ok(_) => { (Some(1), external::unknown()) }
            Err(_) => return,
        }
    } else {
        (None, Inner)
    };
    selected.from_else();
}

pub async fn run(s: Router) -> Result<(), u8> {
    router!().direct();
    let held = router!();
    held.bound();
    from_module!().module();
    router!().inner.field();
    keep!(make()).expression();
    get!(available()).matched();
    nested!().nested();
    keep!(returns()).returned();
    choose!(router).arm();
    made!().call();
    tap!(s, mut value => { value = Inner }).tap();
    result!()?.tried();
    future!().await.awaited();
    other::desk!().remote();
    shadow!().shadowed();
    choose_value!(std::process::exit(1)).exits();
    choose_value!(stop()).local_never();
    choose_value!(Default::default()).default_arm();
    if_result!(available()).result_else();
    recover_result!().same_result();
    recover_list!()[0].from_list();
    Ok(())
}

#[macro_use]
mod defining {
    pub struct Label;
    impl Label { pub fn show(&self) {} }
    macro_rules! label { () => { Label }; }
}

macro_rules! differing {
    ($flag:expr) => {
        match $flag {
            #[cfg(feature = "one")] true => using::Label,
            #[cfg(not(feature = "one"))] true => defining::Label,
            false => return,
        }
    };
}

pub fn disagreement(flag: bool) {
    differing!(flag).show();
}

pub fn definition_local() {
    let value = make();
    macro_rules! local { ($arg:ident) => {{ let _ = $arg; value }}; }
    let value = Inner;
    local!(value).direct();
}

mod using {
    pub struct Label;
    impl Label { pub fn show(&self) {} }
    pub fn run() { label!().show(); }
}
"""

OTHER = """\
pub struct Desk;
impl Desk { pub fn remote(&self) {} }

#[macro_export]
macro_rules! desk { () => { $crate::Desk }; }
"""


@pytest.fixture(scope="module")
def calls(tmp_path_factory):
    graph = build_graph(
        tmp_path_factory.mktemp("rust-macro-results"),
        {
            "Cargo.toml": '[workspace]\nmembers = ["shop", "other"]\nresolver = "2"\n',
            "shop/Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\nother = { path = "../other" }\n',
            "shop/src/lib.rs": SOURCE,
            "shop/src/macros.rs": "macro_rules! from_module { () => { crate::Router { inner: crate::Inner } }; }\n",
            "other/Cargo.toml": '[package]\nname = "other"\nversion = "0.1.0"\nedition = "2021"\n',
            "other/src/lib.rs": OTHER,
        },
    )
    return call_pairs(graph)


@pytest.mark.parametrize(
    ("caller", "target"),
    [
        ("run", "Router.direct"),
        ("run", "Router.bound"),
        ("run", "Router.module"),
        ("run", "Inner.field"),
        ("run", "Router.expression"),
        ("run", "Router.matched"),
        ("run", "Router.nested"),
        ("run", "Router.returned"),
        ("run", "Router.arm"),
        ("run", "Router.call"),
        ("run", "Router.tap"),
        ("run", "Router.tried"),
        ("run", "Router.awaited"),
        ("run", "Router.shadowed"),
        ("run", "Router.exits"),
        ("run", "Router.local_never"),
        ("run", "Router.default_arm"),
        ("run", "Router.result_else"),
        ("run", "Router.same_result"),
        ("run", "Router.from_list"),
        ("reach_extension", "Named.custom_name"),
        ("ordinary_tuple", "Inner.from_else"),
        ("definition_local", "Router.direct"),
        ("using.run", "using.Label.show"),
    ],
)
def test_macro_values_keep_their_type(calls, caller, target):
    assert (f"shop/src/lib.rs:{caller}:Function", f"shop/src/lib.rs:{target}:Method") in calls


def test_macro_crate_path_uses_the_defining_crate(calls):
    assert ("shop/src/lib.rs:run:Function", "other/src/lib.rs:Desk.remote:Method") in calls


def test_different_expanded_branch_types_do_not_pick_a_method(calls):
    assert not any(source == "shop/src/lib.rs:disagreement:Function" and target.endswith(".show:Method") for source, target in calls)


def test_a_captured_identifier_does_not_shadow_a_macro_definition_local(calls):
    assert ("shop/src/lib.rs:definition_local:Function", "shop/src/lib.rs:Inner.direct:Method") not in calls


def test_repeated_macro_expressions_are_parsed_at_fragment_boundaries(tmp_path, monkeypatch):
    parses = 0
    original = MacroRules._accepts

    def counted(self, kind, value):
        nonlocal parses
        parses += 1
        assert parses <= 410
        return original(self, kind, value)

    monkeypatch.setattr(MacroRules, "_accepts", counted)
    cells = ", ".join(f'("cell", {i})' for i in range(400))
    source = """
pub struct Table;
impl Table { pub fn show(&self) {} }
macro_rules! rows {
    ($($value:expr),* $(,)?) => {{ $(let _ = $value;)* Table }};
}
pub fn render() { rows![$CELLS].show(); }
""".replace("$CELLS", cells)
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "table"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": source})
    assert ("src/lib.rs:render:Function", "src/lib.rs:Table.show:Method") in call_pairs(graph)
    assert 400 <= parses <= 410


def test_macro_calls_in_macro_arguments_keep_their_source_scope(calls):
    assert ("shop/src/lib.rs:nested_arguments.run:Function", "shop/src/lib.rs:made!:Function") in calls


def test_macro_block_types_shadow_outer_types_without_leaking(tmp_path):
    source = """\
pub struct Chair;
impl Chair { fn show(&self) {} fn outer_only(&self) {} }

macro_rules! named {
    ($name:ident) => {{ struct $name; impl $name { fn show(&self) {} } $name }};
}
macro_rules! keeps { ($value:expr) => { $value }; }

fn declared() { named!(Chair).show(); }
fn captured() { keeps!({ struct Chair; impl Chair { fn show(&self) {} } Chair }).show(); }
fn after() { named!(Chair).show(); keeps!(Chair).outer_only(); }
"""
    graph = build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "calls"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": source,
        },
    )
    pairs = call_pairs(graph)
    assert ("src/lib.rs:after:Function", "src/lib.rs:Chair.outer_only:Method") in pairs
    assert not {
        caller for caller in ("declared", "captured", "after") if (f"src/lib.rs:{caller}:Function", "src/lib.rs:Chair.show:Method") in pairs
    }


@pytest.mark.parametrize(
    ("block", "target"),
    [
        ("{ use crate::a::B as Chair; Chair }", "a.B"),
        ("{ fn pick() -> crate::a::B { crate::a::B } pick() }", "a.B"),
        ("{ const SEAT: crate::a::B = crate::a::B; SEAT }", "a.B"),
        ("{ static FIXED: crate::a::B = crate::a::B; FIXED }", "a.B"),
        ("{ type Seat = crate::a::B; let seat: Seat = crate::a::B; seat }", "a.B"),
        ("{ use crate::a::B as Chair; { use crate::b::C as Chair; let _ = Chair; } Chair }", "a.B"),
        ("{ use crate::a::B as Chair; { use crate::b::C as Chair; Chair } }", "b.C"),
        ("{ use $crate::Desk; Desk }", "Desk"),
        ("{ fn pick() -> $crate::Desk { $crate::Desk } pick() }", "Desk"),
    ],
)
def test_macro_result_reads_its_block_items_and_imports(tmp_path, block, target):
    source = """\
pub struct Chair;
pub struct Desk;
impl Chair { fn show(&self) {} }
impl Desk { pub fn show(&self) {} }
mod a { pub struct B; impl B { pub fn show(&self) {} } }
mod b { pub struct C; impl C { pub fn show(&self) {} } }
fn pick() -> Chair { Chair }
const SEAT: Chair = Chair;
static FIXED: Chair = Chair;
type Seat = Chair;

macro_rules! inside { () => { $BLOCK }; }
mod caller {
    use crate::Chair;
    pub struct Desk;
    impl Desk { fn show(&self) {} }
    fn render() { inside!().show(); }
    fn after() { Desk.show(); Chair.show(); }
    macro_rules! function_item { () => {{ fn pick() -> Desk { Desk } pick }}; }
    fn clone_function_item() { let _ = function_item!().clone(); }
}
""".replace("$BLOCK", block)
    graph = build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "calls"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": source,
        },
    )
    pairs = call_pairs(graph)
    assert {callee for caller, callee in pairs if caller == "src/lib.rs:caller.render:Function" and ".show:" in callee} == {
        f"src/lib.rs:{target}.show:Method"
    }
    assert ("src/lib.rs:caller.after:Function", "src/lib.rs:caller.Desk.show:Method") in pairs
    assert ("src/lib.rs:caller.after:Function", "src/lib.rs:Chair.show:Method") in pairs


def test_a_macro_result_keeps_the_possible_call_to_a_derived_trait(tmp_path):
    graph = build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "callers"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\npaint_derive = { path = "paint_derive" }\n',
            "paint_derive/Cargo.toml": '[package]\nname = "paint_derive"\nversion = "0.1.0"\nedition = "2021"\n[lib]\nproc-macro = true\n',
            "paint_derive/src/lib.rs": """
use proc_macro::TokenStream;
#[proc_macro_derive(Paint)]
pub fn derive(_input: TokenStream) -> TokenStream {
    "impl Paint for Surface {}".parse().unwrap()
}
""",
            "src/lib.rs": """
use paint_derive::Paint;
trait Paint { fn paint(&self) {} }
impl Paint for String {}
#[derive(Paint)]
struct Surface;
macro_rules! surface { () => { Surface }; }
fn render() { surface!().paint(); }
""",
        },
    )
    edges = [
        edge
        for edge in graph.iter_edges()
        if edge.source_id == "src/lib.rs:render:Function"
        and edge.target_id == "src/lib.rs:Paint.paint:Method"
        and edge.metadata
        and edge.metadata.get("receiver") == "unknown"
    ]
    assert len(edges) == 1
    assert edges[0].confidence == 0.6


def test_macro_lookup_parses_a_definition_file_once_and_keeps_only_each_macro(tmp_path, monkeypatch):
    definitions = "// The definition file contains other source.\n" + "".join(
        f"#[macro_export]\nmacro_rules! {name} {{ () => {{ $crate::Value }}; }}\n" for name in ("first", "second", "third")
    )
    source = "mod z_macros;\npub struct Value;\nimpl Value { fn show(&self) {} }\n" + "".join(
        f"fn {name}_caller() {{ crate::{name}!().show(); }}\n" for name in ("first", "second", "third")
    )
    full_parses = 0
    in_lookup = False
    kept_sizes = set()
    parse = Grammar.parse
    lookup = CallTracer._macro_definition

    def count_parse(self, text):
        nonlocal full_parses
        if in_lookup and text == definitions.encode():
            full_parses += 1
        return parse(self, text)

    def check_lookup(self, node_id):
        nonlocal in_lookup
        in_lookup = True
        try:
            node = lookup(self, node_id)
        finally:
            in_lookup = False
        if node is not None and node.parent is not None:
            kept_sizes.add((node.end_byte - node.start_byte, node.parent.end_byte - node.parent.start_byte))
        return node

    monkeypatch.setattr(Grammar, "parse", count_parse)
    monkeypatch.setattr(CallTracer, "_macro_definition", check_lookup)
    graph = build_graph(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "calls"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": source,
            "src/z_macros.rs": definitions,
        },
    )
    assert all(
        (f"src/lib.rs:{name}_caller:Function", "src/lib.rs:Value.show:Method") in call_pairs(graph) for name in ("first", "second", "third")
    )
    assert full_parses == 1
    assert kept_sizes and all(macro == tree for macro, tree in kept_sizes)


@pytest.mark.parametrize(
    ("matcher", "argument"),
    [
        ("$key:literal", '"label {i}"'),
        ("$key:literal", "-{i}"),
        ("$key:literal => $value:expr", '"label {i}" => ({i}, true)'),
        ("$key:lifetime", "'region{i}"),
        ("$key:ty", "Option<[u8; {i}]>"),
        ("$key:path", "nested::Name{i}"),
        ("$key:pat", "Some(value{i})"),
        ("$key:pat_param", "Some(value{i})"),
    ],
)
def test_other_repeated_fragments_only_parse_possible_boundaries(tmp_path, monkeypatch, matcher, argument):
    parses = 0
    original = MacroRules._accepts

    def counted(self, kind, value):
        nonlocal parses
        parses += 1
        assert parses <= 420
        return original(self, kind, value)

    monkeypatch.setattr(MacroRules, "_accepts", counted)
    values = ", ".join(argument.format(i=i) for i in range(200))
    source = """
pub struct Table;
impl Table { pub fn show(&self) {} }
macro_rules! rows { ($($MATCHER),*) => { Table }; }
pub fn render() { rows![$VALUES].show(); }
""".replace("$MATCHER", matcher).replace("$VALUES", values)
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "table"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": source})
    assert ("src/lib.rs:render:Function", "src/lib.rs:Table.show:Method") in call_pairs(graph)
    assert 200 <= parses <= 420
