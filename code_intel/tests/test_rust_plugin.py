"""Rust plug-in: crates and the module tree, a definition matrix on a synthetic shop workspace, `check`, the
grammar-missing path and incremental fallback."""

from __future__ import annotations

import re
import shutil
import subprocess
import textwrap
from itertools import pairwise
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.dispatch import only_possible
from code_intel.graph_diff import load_graph
from code_intel.mcp.tools.impact import _batch_query_callers
from code_intel.models import Edge
from code_intel.tests.graph_fixture import build_graph
from pipeline.languages.rust import Crate, Item, Module, Resolver, RustPlugin, Use, _args, _norm, _RepoState, discover_crates
from pipeline.languages.rust_calls import _transcriber

FILES = {
    "Cargo.toml": """
        [workspace]
        members = ["crates/*"]

        [workspace.dependencies]
        shop-cart = { path = "crates/cart" }
    """,
    "crates/cart/Cargo.toml": """
        [package]
        name = "shop-cart"
        version = "0.1.0"
    """,
    "crates/cart/src/lib.rs": """
        //! Cart crate.
        pub mod item;
        mod pricing;
        #[cfg(windows)]
        mod win;

        pub use item::Item;

        /// A cart.
        #[derive(Debug, Default)]
        pub struct Cart {
            pub items: Vec<Item>,
            owner: Owner,
        }

        pub struct Owner {
            pub name: String,
        }

        pub enum Status {
            Open,
            Closed,
        }

        pub trait Priced {
            fn price(&self) -> u32;
            fn discounted(&self) -> u32 {
                self.price()
            }
        }

        pub type Total = u32;
        pub const MAX_ITEMS: usize = 100;
        static GREETING: &str = "hi";

        impl Cart {
            pub const LIMIT: usize = 3;

            pub fn new() -> Self {
                Cart::default()
            }

            pub fn add(&mut self, sku: &str) {
                self.items.push(Item { sku: sku.to_string() });
            }

            pub fn total(&self) -> Total {
                self.items.iter().map(|i| i.price()).sum()
            }
        }

        impl Priced for Cart {
            fn price(&self) -> u32 {
                self.total()
            }
        }

        impl std::fmt::Display for Cart {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                write!(f, "{}", self.total())
            }
        }

        impl From<u32> for Owner {
            fn from(_n: u32) -> Self {
                Owner { name: String::new() }
            }
        }

        impl From<String> for Owner {
            fn from(name: String) -> Self {
                Owner { name }
            }
        }

        #[cfg(unix)]
        pub fn platform() -> &'static str {
            "unix"
        }

        #[cfg(windows)]
        pub fn platform() -> &'static str {
            "windows"
        }

        #[macro_export]
        macro_rules! selected { () => {} }
        #[macro_export]
        macro_rules! another { () => {} }

        macro_rules! shop_test {
            ($name:ident, $body:expr) => {
                #[test]
                fn $name() {
                    $body
                }
            };
            (slow, $name:ident, $body:expr) => {
                shop_test!($name, $body);
            };
        }

        pub async fn checkout() {}

        /// Shares its name with `mod pricing`: a path through `pricing::` names the module.
        pub fn pricing() -> u32 {
            0
        }

        pub fn outer() -> u32 {
            fn inner() -> u32 {
                1
            }
            inner()
        }

        extern "C" {
            fn c_hook(x: i32) -> i32;
        }

        #[cfg(test)]
        mod tests {
            use super::*;

            #[test]
            fn adds() {
                let mut c = Cart::new();
                c.add("widget");
            }

            fn helper() {}

            shop_test!(generated_case, assert!(GREETING.len() > 0));
            shop_test!(slow, generated_slow, assert!(true));
        }
    """,
    "crates/cart/src/item.rs": """
        use crate::pricing::discount;

        pub struct Item {
            pub sku: String,
        }

        impl Item {
            pub fn price(&self) -> u32 {
                discount(10)
            }
        }

        impl crate::Owner {
            pub fn greet(&self) {}
        }
    """,
    "crates/cart/src/pricing/mod.rs": """
        mod rules;

        pub(crate) fn discount(n: u32) -> u32 {
            n / 10
        }
    """,
    "crates/cart/src/pricing/rules.rs": "pub fn apply() {}\n",
    "crates/cart/src/win.rs": "pub fn only_windows() {}\n",
    "crates/cart/src/stray.rs": "pub fn unreachable() {}\n",
    "crates/orders/Cargo.toml": """
        [package]
        name = "shop-orders"
        version = "0.1.0"

        [dependencies]
        shop-cart = { workspace = true }
        widgets = { version = "1", package = "widget-kit" }

        [[bin]]
        name = "orders-cli"
        path = "src/main.rs"
    """,
    "crates/orders/src/lib.rs": """
        #[macro_use(selected)]
        extern crate shop_cart as cart_crate;

        use std::collections::HashMap;
        use shop_cart::{Cart, Item, Priced};
        use widgets::Gizmo;

        mod a;
        mod calls;
        #[path = "nested/deep.rs"]
        mod deep;

        pub fn place(c: &mut Cart) -> u32 {
            use crate::a::in_a;
            c.add("widget");
            c.price()
        }
    """,
    "crates/orders/src/calls.rs": """
        use shop_cart::{Cart, Item, Owner, Priced};
        use widgets::another;
        pub fn imported() {
            selected!();
            another!();
        }
        pub fn explicit() {
            use shop_cart::another as renamed;
            renamed!();
        }

        pub enum Event {
            Added(Item),
            Paid { cart: Cart },
            Nothing,
        }

        pub struct Ledger {
            carts: Vec<Cart>,
            last: Option<Box<Cart>>,
        }

        impl Ledger {
            pub fn new() -> Self {
                Self::with_capacity(4)
            }

            fn with_capacity(n: usize) -> Self {
                Ledger { carts: Vec::with_capacity(n), last: None }
            }

            pub fn first_total(&self) -> Option<u32> {
                self.carts.first().map(|c| c.total())
            }

            pub fn last_total(&self) -> u32 {
                match &self.last {
                    Some(cart) => cart.total(),
                    None => 0,
                }
            }
        }

        use std::future::IntoFuture as Awaitable;
        pub struct Pending<T>(T);
        trait IntoFuture { type Output; }
        impl<T> IntoFuture for Pending<T> { type Output = Cart; }
        impl<T> Awaitable for Pending<T> {
            type Output = T;
            type IntoFuture = std::future::Ready<T>;
            fn into_future(self) -> Self::IntoFuture { std::future::ready(self.0) }
        }
        impl<T> Pending<T> { pub fn price(&self) -> u32 { 0 } }
        pub async fn finish(req: Pending<Item>) -> u32 {
            let result = req.await;
            result.price()
        }
        async fn make(req: Pending<Item>) -> Pending<Item> { req }
        pub async fn once(req: Pending<Item>) -> u32 {
            let first = make(req);
            first.await.price()
        }

        async fn deliver() -> Cart { Cart::new() }
        pub async fn pinned() -> u32 { Box::pin(deliver()).await.total() }
        pub async fn borrowed() -> u32 {
            let mut f = Box::pin(deliver());
            (&mut f).await.total()
        }
        pub async fn twice(req: Pending<Item>) -> u32 {
            Box::pin(make(req)).await.price()
        }
        pub async fn direct() -> u32 { async { Cart::new() }.await.total() }
        pub async fn saved() -> u32 {
            let f = async move { let cart = Cart::new(); cart };
            f.await.total()
        }

        pub fn collect_results(items: Vec<Result<Cart, ()>>) -> u32 {
            let carts = items.into_iter().collect::<Result<Vec<_>, _>>().unwrap();
            carts[0].total()
        }

        pub fn collect_plain(items: Vec<Item>) -> u32 {
            let items = items.into_iter().collect::<Vec<_>>();
            items[0].price()
        }

        pub fn custom_collection(source: widgets::Iter<Cart>) -> u32 {
            let items = source.collect::<Vec<_>>();
            items[0].total()
        }

        pub fn charge<T: Priced>(thing: &T) -> u32 {
            thing.price()
        }

        /// A supertrait from another crate: EXTENDS crosses the crate boundary.
        pub trait Audited: Priced + std::fmt::Debug {
            fn audit(&self) -> u32;
        }

        impl Audited for Cart {
            fn audit(&self) -> u32 {
                0
            }
        }

        pub fn handle(e: Event, unknown: &dyn std::any::Any) -> u32 {
            let ledger = Ledger::new();
            let owner = Owner::from(String::new());
            owner.greet();
            let _ = unknown.type_id();
            let total = |c: &Cart| c.total();
            let out = match e {
                Event::Added(item) => item.price(),
                Event::Paid { cart } => total(&cart),
                Event::Nothing => ledger.last_total(),
            };
            assert_eq!(charge(&Cart::new()), out);
            shop_cart::platform();
            out
        }

        pub struct Record;
        macro_rules! convert {
            ($ty:ty) => { impl From<$ty> for Record { fn from(_: $ty) -> Self { Record } } };
        }
        convert!(&str);
        macro_rules! builder {
            ($name:ident) => { fn $name() -> Record { Record } };
        }
        builder!(record);
        macro_rules! step {
            ($kind:ident, $name:ident) => { step!(#[inline] $kind, $name); };
            ($(#[$a:meta])+ $kind:ident, $name:ident) => {
                $(#[$a])+ pub fn $name(self) -> Self { self }
            };
        }
        impl Record { step!(fast, apply); }
        pub fn proceed() -> Record { record().apply().apply() }
        macro_rules! getter {
            (skip, $name:ident) => {};
            ($name:ident, $ty:ty) => { fn $name(&self) -> $ty { Item { sku: String::new() } } };
        }
        impl Record {
            getter!(skip, unused);
            getter!(read, Item);
        }
        pub fn amount() -> u32 { record().read().price() }
        mod nested {
            use shop_cart::another as imported;
            impl super::Record { imported!(); }
        }

        macro_rules! table_tests {
            ($($name:ident: $input:expr,)*) => {
                $(
                    #[test]
                    fn $name() {
                        assert!($input > 0);
                    }
                )*
            };
        }

        table_tests! {
            one: 1,
            two: (1 + 1),
        }
    """,
    "crates/orders/src/a.rs": "mod b;\n\npub fn in_a() {}\n",
    "crates/orders/src/a/b.rs": "pub fn in_b() {}\n",
    "crates/orders/src/nested/deep.rs": "pub fn deep_fn() {}\n",
    "crates/orders/src/main.rs": """
        fn main() {
            shop_orders::place(&mut shop_cart::Cart::new());
        }
    """,
    "crates/orders/tests/flow.rs": """
        #[test]
        fn flow() {}
    """,
}


def _repo(root: Path, files: dict[str, str] = FILES) -> Path:
    repo = root / "shop"
    for rel, src in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip())
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*g, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory):
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("rust")
    repo = _repo(root)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return repo, db, load_graph(db.parent)


def _node(g, node_id: str):
    n = g.get_node(node_id)
    assert n is not None, node_id
    return n


def test_definitions_kinds_and_qualified_names(built) -> None:
    _repo_path, _db, g = built
    lib = "crates/cart/src/lib.rs"
    expect = {
        f"{lib}:Cart:Class": "shop_cart::Cart",
        f"{lib}:Owner:Class": "shop_cart::Owner",
        f"{lib}:Status:Enum": "shop_cart::Status",
        f"{lib}:Priced:Interface": "shop_cart::Priced",
        f"{lib}:Total:TypeAlias": "shop_cart::Total",
        f"{lib}:MAX_ITEMS:Constant": "shop_cart::MAX_ITEMS",
        f"{lib}:GREETING:Constant": "shop_cart::GREETING",
        f"{lib}:Cart.LIMIT:Constant": "shop_cart::Cart::LIMIT",
        f"{lib}:Cart.new:Method": "shop_cart::Cart::new",
        f"{lib}:Cart.add:Method": "shop_cart::Cart::add",
        f"{lib}:<Cart as Priced>.price:Method": "shop_cart::<Cart as Priced>::price",
        f"{lib}:<Cart as std.fmt.Display>.fmt:Method": "shop_cart::<Cart as std::fmt::Display>::fmt",
        f"{lib}:<Owner as From<u32>>.from:Method": "shop_cart::<Owner as From<u32>>::from",
        f"{lib}:<Owner as From<String>>.from:Method": "shop_cart::<Owner as From<String>>::from",
        f"{lib}:Priced.price:Method": "shop_cart::Priced::price",
        f"{lib}:Priced.discounted:Method": "shop_cart::Priced::discounted",
        f"{lib}:shop_test!:Function": "shop_cart::shop_test!",
        f"{lib}:checkout:Function": "shop_cart::checkout",
        f"{lib}:outer.inner:Function": "shop_cart::outer::inner",
        f"{lib}:c_hook:Function": "shop_cart::c_hook",
        f"{lib}:tests.adds:Function": "shop_cart::tests::adds",
        f"{lib}:tests.helper:Function": "shop_cart::tests::helper",
        "crates/cart/src/item.rs:Item.price:Method": "shop_cart::item::Item::price",
        "crates/cart/src/pricing/mod.rs:discount:Function": "shop_cart::pricing::discount",
        "crates/cart/src/pricing/rules.rs:apply:Function": "shop_cart::pricing::rules::apply",
        "crates/orders/src/lib.rs:place:Function": "shop_orders::place",
        "crates/orders/src/a.rs:in_a:Function": "shop_orders::a::in_a",
        "crates/orders/src/a/b.rs:in_b:Function": "shop_orders::a::b::in_b",  # non-mod-rs child directory
        "crates/orders/src/nested/deep.rs:deep_fn:Function": "shop_orders::deep::deep_fn",  # #[path]
        "crates/orders/src/main.rs:main:Function": "orders_cli::main",  # [[bin]] crate name
        "crates/orders/tests/flow.rs:flow:Function": "flow::flow",  # integration test crate
    }
    for node_id, qual in expect.items():
        assert _node(g, node_id).qualified_name == qual, node_id
    add = _node(g, f"{lib}:Cart.add:Method")
    first = textwrap.dedent(FILES[lib]).lstrip().splitlines().index("    pub fn add(&mut self, sku: &str) {") + 1
    assert (add.start_line, add.end_line) == (first, first + 2)
    assert add.metadata["language"] == "rust" and add.metadata["exported"] and not add.metadata["associated"]
    assert _node(g, f"{lib}:Cart.new:Method").metadata["associated"]
    assert _node(g, f"{lib}:checkout:Function").is_async
    assert _node(g, f"{lib}:c_hook:Function").metadata["extern"]
    assert _node(g, f"{lib}:outer.inner:Function").metadata["local"]
    assert _node(g, f"{lib}:shop_test!:Function").metadata["macro"]
    assert not _node(g, f"{lib}:Priced.price:Method").metadata["has_body"]
    assert _node(g, f"{lib}:Priced.discounted:Method").metadata["has_body"]
    assert _node(g, f"{lib}:<Cart as Priced>.price:Method").metadata["trait"] == "Priced"


CFG_VARIANTS = """\
#[cfg(one)] fn pick() {}
#[cfg(two)] fn pick() {} #[cfg(not(any(one, two)))] fn pick() {}
pub fn run() { pick(); }
"""


def test_cfg_variants_keep_distinct_ids_when_lines_move(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    expected = {f"src/lib.rs:pick{suffix}:Function": f"variants::pick{suffix}" for suffix in ("", "#2", "#3")}
    for folder, prefix in (("original", ""), ("moved", "// header\n")):
        graph = build_graph(tmp_path / folder, {
            "Cargo.toml": '[package]\nname = "variants"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": prefix + CFG_VARIANTS,
        })
        assert {n.id: n.qualified_name for n in graph.iter_nodes() if n.name == "pick"} == expected
        assert {e.target_id for e in graph.get_edges(EdgeType.CALLS, "src/lib.rs:run:Function")} == expected.keys()


def test_docs_attributes_cfg_and_twins(built) -> None:
    _repo_path, _db, g = built
    lib = "crates/cart/src/lib.rs"
    cart = _node(g, f"{lib}:Cart:Class")
    assert cart.docstring == "A cart." and cart.decorators == ["derive(Debug, Default)"]
    unix = _node(g, f"{lib}:platform:Function")
    twins = [n for n in g.iter_nodes() if n.id.startswith(f"{lib}:platform#")]
    assert unix.metadata["cfg"] == ["cfg(unix)"] and len(twins) == 1 and twins[0].metadata["cfg"] == ["cfg(windows)"]
    assert _node(g, "crates/cart/src/win.rs:only_windows:Function").metadata["cfg"] == ["cfg(windows)"]  # from `mod`
    assert _node(g, f"{lib}:tests.adds:Function").is_test
    assert _node(g, f"{lib}:tests.helper:Function").is_test  # inside #[cfg(test)] mod tests
    assert _node(g, "crates/orders/tests/flow.rs:flow:Function").is_test
    assert not _node(g, f"{lib}:Cart.add:Method").is_test


def test_macro_generated_functions(built) -> None:
    _repo_path, _db, g = built
    lib = "crates/cart/src/lib.rs"
    gen = _node(g, f"{lib}:tests.generated_case:Function")
    assert gen.is_test and gen.metadata["macro_generated"] == "shop_test"
    slow = _node(g, f"{lib}:tests.generated_slow:Function")  # the rule with a literal first token names arg 1
    assert slow.metadata["macro_generated"] == "shop_test"
    assert not any(n.name == "slow" for n in g.iter_nodes() if n.kind == NodeKind.FUNCTION)


def test_defines_edges(built) -> None:
    _repo_path, _db, g = built
    lib = "crates/cart/src/lib.rs"
    defines = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.DEFINES}
    for pair in (
        (f"{lib}:lib.rs:File", f"{lib}:Cart:Class"),
        (f"{lib}:Cart:Class", f"{lib}:Cart.add:Method"),
        (f"{lib}:Cart:Class", f"{lib}:<Cart as Priced>.price:Method"),
        (f"{lib}:Cart:Class", f"{lib}:Cart.LIMIT:Constant"),
        (f"{lib}:Priced:Interface", f"{lib}:Priced.discounted:Method"),
        ("crates/cart/src/item.rs:Item:Class", "crates/cart/src/item.rs:Item.price:Method"),
        (f"{lib}:outer:Function", f"{lib}:outer.inner:Function"),
    ):
        assert pair in defines, pair


def test_imports(built) -> None:
    _repo_path, _db, g = built
    imports = {(e.source_id.split(":")[0], e.target_id): e for e in g.iter_edges() if e.type == EdgeType.IMPORTS}
    pairs = set(imports)
    o, c = "crates/orders/src/lib.rs", "crates/cart/src"
    assert (o, f"{c}/lib.rs:lib.rs:File") in pairs  # Cart, Priced: a workspace dependency by package name
    assert (o, f"{c}/item.rs:item.rs:File") in pairs  # Item through `pub use item::Item` to its definition
    assert (o, "<external>:std:ExternalModule") in pairs
    assert (o, "<external>:widgets:ExternalModule") in pairs  # renamed dependency (package widget-kit)
    assert (o, "crates/orders/src/a.rs:a.rs:File") in pairs  # a `use` inside a function body
    assert (f"{c}/lib.rs", f"{c}/item.rs:item.rs:File") in pairs  # pub use item::Item
    assert (f"{c}/item.rs", f"{c}/pricing/mod.rs:mod.rs:File") in pairs  # module `pricing`, not `fn pricing`
    assert not any(src == dst.split(":")[0] for src, dst in pairs)  # no self-imports (`use super::*` in tests)
    edge = imports[(o, f"{c}/item.rs:item.rs:File")]
    assert edge.metadata["path"] == "shop_cart::Item" and edge.metadata["language"] == "rust"
    ext = g.get_node("<external>:widgets:ExternalModule")
    assert ext.kind == NodeKind.EXTERNAL_MODULE


def test_impl_of_a_type_from_another_module(built) -> None:
    _repo_path, _db, g = built
    defines = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.DEFINES}
    assert ("crates/cart/src/lib.rs:Owner:Class", "crates/cart/src/item.rs:Owner.greet:Method") in defines


def _calls(g) -> dict[tuple[str, str], Edge]:
    return {(e.source_id, e.target_id): e for e in g.iter_edges() if e.type == EdgeType.CALLS}


STRUCTS = """
    #![allow(dead_code, unused_variables, unexpected_cfgs)]
    #[derive(Default, Clone)]
    pub struct Twig { pub x: u8, #[cfg(more)] pub y: u8 }
    #[cfg(not(more))] pub struct Leaf(pub u8);
    #[cfg(more)] pub struct Leaf(pub u8, pub u8);
    pub enum Kind { Named { n: u8, #[cfg(more)] m: u8 }, Other }
    #[derive(Clone, Copy)]
    pub enum Way { In, Out, #[cfg(wider)] Around }
    type Short = Twig;
    pub mod deep { pub struct Bud { pub b: u8, #[cfg(more)] pub c: u8 } }
    macro_rules! same { ($e:expr) => { $e }; }
    impl Twig {
        pub fn own() -> Self { Self { x: 2 } }  // Twig built
        pub fn taken(self) -> u8 { let Self { x } = self; x }  // Twig apart
    }
    pub const FIRST: Twig = Twig { x: 0 };  // Twig built
    pub fn literal() -> Twig { Twig { x: 1 } }  // Twig built
    pub fn alias() -> Twig { Short { x: 1 } }  // Twig built
    pub fn in_vec() -> Vec<Twig> { vec![Twig { x: 1 }] }  // Twig built
    pub fn in_macro() -> Twig { same!(Twig { x: 1 }) }  // Twig built
    pub fn nested() -> deep::Bud { deep::Bud { b: 1 } }  // Bud built
    pub fn imported() -> u8 { use deep::Bud as B; let B { b } = B { b: 1 }; b }  // Bud built
    pub fn tuple() -> Leaf { Leaf(1) }  // Leaf built
    pub fn as_value() -> Option<Leaf> { Some(1).map(Leaf) }  // Leaf built
    pub fn variant() -> Kind { Kind::Named { n: 1 } }  // Kind built
    pub fn pattern_let(t: Twig) -> u8 { let Twig { x } = t; x }  // Twig apart
    pub fn pattern_parameter(Twig { x }: Twig) -> u8 { x }  // Twig apart
    pub fn pattern_closure(t: Option<Twig>) -> Option<u8> { t.map(|Twig { x }| x) }  // Twig apart
    pub fn pattern_if(t: Option<Twig>) -> u8 { if let Some(Twig { x }) = t { x } else { 0 } }  // Twig apart
    pub fn pattern_tuple(l: Leaf) -> u8 { let Leaf(a) = l; a }  // Leaf apart
    pub fn pattern_match(k: Kind) -> u8 { match k { Kind::Named { n } => n, Kind::Other => 0 } }  // Kind apart
    pub fn pattern_while(mut t: Option<Twig>) { while let Some(Twig { x }) = t { t = None; } }  // Twig apart
    pub fn pattern_asked(k: Kind) -> bool { matches!(k, Kind::Named { n: 1 }) }  // Kind apart
    pub fn plain_arms(w: Way) -> u8 { match w { Way::In => 1, Way::Out => 2 } }  // Way apart, wider
    pub fn plain_value() -> Way { Way::In }  // Way built, safe
    impl Kind {
        pub fn made() -> Self { Self::Named { n: 1 } }  // Kind built
        pub fn asked(&self) -> u8 { match self { Self::Named { n } => *n, Self::Other => 0 } }  // Kind apart
    }
    impl Leaf { pub fn made() -> Self { Self(1) } }  // Leaf built
    #[allow(non_camel_case_types)] pub struct size { pub w: u8 }
    pub fn a_variable(w: u8) -> u8 { let size = w; size }
    pub fn by_glob(w: Way) -> Way { use Way::*; if let In = w { Out } else { w } }  // Way built, safe
    pub fn update() -> Twig { Twig { x: 1, ..Default::default() } }  // Twig built, safe
    pub fn pattern_rest(t: Twig) -> u8 { let Twig { x, .. } = t; x }  // Twig apart, safe
    macro_rules! typed { ($t:ty) => { None::<$t> }; }
    pub fn only_named() { let _ = typed!(Option<Leaf>); }
    pub fn only_given() { let _ = typed!(Leaf); }
    impl Leaf { pub fn only_self() { let _ = typed!(Self); } }
    pub struct Bare;
    pub fn a_unit() -> Vec<Bare> { vec![Bare] }  // Bare built, safe
    pub fn a_unit_handed_on() -> Bare { same!(Bare) }  // Bare built, safe
    pub fn assigned(l: Leaf) -> u8 { let a; Leaf(a) = l; a }  // Leaf apart
    macro_rules! chosen { ($($p:pat = $e:expr => $b:block)*) => { $( if let $p = $e $b )* }; }
    pub fn in_own_form(t: Option<Kind>, w: Option<Way>) {
        chosen! {
            Some(k) = t => { match k {
                Kind::Named { n } => drop(n),  // Kind apart
                Kind::Other => (),  // Kind apart, safe
            } }
            Some(Way::In) = w => { drop(1) }  // Way apart, safe
            Some(v) = w => { drop(match v { Way::In => 1, Way::Out => 2 }) }  // Way apart, wider
        }
        chosen! { Some(_) = Some(Way::Out) => { drop(2) } }  // Way built, safe
        chosen! { Leaf(a) = Leaf(1) => { drop(a) } }  // Leaf built
    }
    pub fn outside(r: std::ops::Range<u8>) -> u8 { let std::ops::Range { start, .. } = r; start }
"""


def test_whoever_builds_a_type_or_takes_it_apart_uses_it(tmp_path: Path) -> None:
    """Add a field: the compiler stops at each such place, unless it says `..`, and `callers` of the type names them all."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "structs"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": STRUCTS})
    marked = {n: m for n, line in enumerate((repo / "src/lib.rs").read_text().splitlines(), 1) if (m := re.search(r"// (\w+) (built|apart)(?:, (safe|wider))?$", line))}
    rustc = shutil.which("rustc")
    if rustc:
        run = [rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--error-format=short", "--out-dir", str(tmp_path), "src/lib.rs"]
        subprocess.run(run, cwd=repo, check=True, capture_output=True, timeout=60)
        for change, kind in (("more", None), ("wider", "wider")):  # a new field, a new variant
            stops = subprocess.run([*run, "--cfg", change], cwd=repo, capture_output=True, text=True, timeout=60).stderr
            assert {int(n) for n in re.findall(r"^src/lib.rs:(\d+):\d+: error\[", stops, re.M)} == {n for n, m in marked.items() if m[3] == kind}
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    uses = [e for e in load_graph(db.parent).iter_edges() if e.type == EdgeType.USES_TYPE]
    found = {(line, e.target_id.split(":")[1].split(".")[-1], "built" if line in e.metadata.get("built", ()) else "apart")
             for e in uses for line in (at[0] for at in e.metadata.get("places") or [[e.metadata["source_line"]]])}
    twice = {(n, "Leaf#2", m[2]) for n, m in marked.items() if m[1] == "Leaf"}  # it stands under `cfg(more)`, too
    assert found == {(n, m[1], m[2]) for n, m in marked.items()} | twice


@pytest.mark.parametrize("asked", ["matches!(helper::<u16, u8>(x), Some(1))", "matches!(x, n if helper::<u8, u8>(n).is_some())", "matches!((x, helper::<u8, u8>(x)), (1, _))"])
def test_a_comma_in_type_arguments_does_not_end_the_value_of_matches(tmp_path: Path, asked: str) -> None:
    """`matches!` takes an expression up to a comma: the one inside `::<u16, u8>` belongs to the expression."""
    source = f"fn helper<A: From<u8>, B>(x: u8) -> Option<A> {{ Some(A::from(x)) }}\npub fn asks(x: u8) -> bool {{ {asked} }}\n"
    graph = build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "asked"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": source})
    assert ("src/lib.rs:asks:Function", "src/lib.rs:helper:Function") in _calls(graph)


@pytest.mark.parametrize("caller", ["pinned", "borrowed", "direct", "saved", "twice"])
def test_await_unwraps_one_future(built, caller: str) -> None:
    calls = _calls(built[2])
    path = "crates/orders/src/calls.rs"
    target = (f"{path}:Pending.price:Method" if caller == "twice"
              else "crates/cart/src/lib.rs:Cart.total:Method")
    assert (f"{path}:{caller}:Function", target) in calls


def test_calls_by_path_receiver_type_and_dispatch(built) -> None:
    _repo_path, _db, g = built
    calls = _calls(g)
    lib, calls_rs, item = "crates/cart/src/lib.rs", "crates/orders/src/calls.rs", "crates/cart/src/item.rs"
    expect = {
        # path calls: Self::, Type::assoc, a use binding, a nested fn, across crates
        (f"{calls_rs}:Ledger.new:Method", f"{calls_rs}:Ledger.with_capacity:Method"): "same_file",
        (f"{lib}:tests.adds:Function", f"{lib}:Cart.new:Method"): "same_file",
        (f"{item}:Item.price:Method", "crates/cart/src/pricing/mod.rs:discount:Function"): "import_resolved",
        (f"{lib}:outer:Function", f"{lib}:outer.inner:Function"): "same_file",
        ("crates/orders/src/main.rs:main:Function", "crates/orders/src/lib.rs:place:Function"): "import_resolved",
        # receivers typed by inference: ctor return, params, fields, closure hints, Box deref, enum variant patterns
        (f"{lib}:tests.adds:Function", f"{lib}:Cart.add:Method"): "receiver_method",
        ("crates/orders/src/lib.rs:place:Function", f"{lib}:<Cart as Priced>.price:Method"): "receiver_method",
        (f"{lib}:Cart.total:Method", f"{item}:Item.price:Method"): "receiver_method",
        (f"{calls_rs}:Ledger.first_total:Method", f"{lib}:Cart.total:Method"): "receiver_method",
        (f"{calls_rs}:Ledger.last_total:Method", f"{lib}:Cart.total:Method"): "receiver_method",
        (f"{calls_rs}:collect_results:Function", f"{lib}:Cart.total:Method"): "receiver_method",
        (f"{calls_rs}:collect_plain:Function", f"{item}:Item.price:Method"): "receiver_method",
        (f"{calls_rs}:handle:Function", f"{item}:Item.price:Method"): "receiver_method",
        (f"{calls_rs}:handle:Function", f"{calls_rs}:Ledger.last_total:Method"): "receiver_method",
        (f"{calls_rs}:handle:Function", f"{lib}:Cart.total:Method"): "receiver_method",  # inside a local closure
        (f"{calls_rs}:handle:Function", f"{item}:Owner.greet:Method"): "receiver_method",
        # From<String> chosen by the argument's type, not the first From impl
        (f"{calls_rs}:handle:Function", f"{lib}:<Owner as From<String>>.from:Method"): "import_resolved",
        # calls inside macro arguments (assert_eq!, write!) count for the enclosing function
        (f"{calls_rs}:handle:Function", f"{calls_rs}:charge:Function"): "same_file",
        (f"{calls_rs}:handle:Function", f"{lib}:Cart.new:Method"): "import_resolved",
        (f"{lib}:<Cart as std.fmt.Display>.fmt:Method", f"{lib}:Cart.total:Method"): "receiver_method",
    }
    for pair, tier in expect.items():
        assert pair in calls, pair
        assert calls[pair].metadata["resolution_tier"] == tier, (pair, calls[pair].metadata)
        assert calls[pair].metadata["language"] == "rust" and calls[pair].metadata["call_line"] > 0
    assert calls[(f"{lib}:Cart.total:Method", f"{item}:Item.price:Method")].confidence == 0.8
    # a generic bound or a trait's own default method reaches the trait's declaration
    for caller in (f"{calls_rs}:charge:Function", f"{lib}:Priced.discounted:Method"):
        edge = calls[(caller, f"{lib}:Priced.price:Method")]
        assert edge.metadata["dispatch"] == "trait"
    # both cfg twins of the callee
    twins = [t for (s, t) in calls if s == f"{calls_rs}:handle:Function" and t.startswith(f"{lib}:platform")]
    assert len(twins) == 2 and all(calls[(f"{calls_rs}:handle:Function", t)].metadata["cfg_twin"] for t in twins)
    # no edge for an unrelated impl, a std receiver, or a closure variable
    assert (f"{calls_rs}:finish:Function", f"{item}:Item.price:Method") in calls
    assert (f"{calls_rs}:finish:Function", f"{calls_rs}:Pending.price:Method") not in calls
    assert (f"{calls_rs}:once:Function", f"{calls_rs}:Pending.price:Method") in calls
    assert not any(s == f"{calls_rs}:custom_collection:Function" for s, _ in calls)
    assert (f"{calls_rs}:handle:Function", f"{lib}:<Owner as From<u32>>.from:Method") not in calls
    assert not any(s == f"{calls_rs}:handle:Function" and t.endswith((":type_id:Method", ":total:Function"))
                   for s, t in calls)


def test_collect_into_external_collections_and_result_aliases(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    manifest = """
        [package]
        name = "orders"
        version = "0.1.0"
        [dependencies]
        anyhow = "1"
        indexmap = "2"
    """
    lib = """
        use anyhow::Result;
        use indexmap::IndexSet;
        pub struct Cart;
        impl Cart { pub fn total(&self) -> u32 { 1 } }
        pub fn sure(_: &str) -> Result<Cart> { Ok(Cart) }
        pub fn imported(items: Vec<Result<Cart>>) -> u32 {
            let v: Result<Vec<_>> = items.into_iter().collect();
            v.unwrap()[0].total()
        }
        pub fn qualified(items: Vec<std::result::Result<Cart, anyhow::Error>>) -> u32 {
            let v: anyhow::Result<Vec<_>> = items.into_iter().collect();
            v.unwrap()[0].total()
        }
        pub fn mapped(names: Vec<String>) -> u32 {
            let v: Result<Vec<_>> = names.iter().map(|n| sure(n)).collect();
            v.unwrap()[0].total()
        }
        pub fn typed(names: Vec<String>) -> u32 {
            names.iter().map(|n| sure(n)).collect::<Result<Vec<_>>>().unwrap()[0].total()
        }
        pub fn set(items: Vec<Cart>) -> u32 {
            let v: IndexSet<_> = items.into_iter().collect();
            let mut n = 0;
            for c in v { n += c.total(); }
            n
        }
    """
    repo = _repo(tmp_path, {"Cargo.toml": manifest, "src/lib.rs": lib})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    calls = _calls(load_graph(db.parent))
    assert {s.split(":")[1] for s, t in calls if t.endswith(":Cart.total:Method")} == {
        "imported", "qualified", "mapped", "typed", "set",
    }


def test_type_bindings_shadow_the_prelude(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib = """
        pub struct String;
        impl String { pub fn read(&self) -> i32 { 1 } }
        pub struct Label;
        impl Label { pub fn read(&self) -> i32 { 2 } }
        pub fn take(s: String) -> i32 { s.read() }
        pub fn peer(s: Label) -> i32 { s.read() }
        pub mod renamed {
            use super::Label as String;
            pub fn take(s: String) -> i32 { s.read() }
        }
        pub fn standard(s: std::string::String) -> usize { s.len() }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "names"\nversion = "0.1.0"\n', "src/lib.rs": lib})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    calls = _calls(load_graph(db.parent))
    assert {(s.split(":")[1], t.split(":")[1]) for s, t in calls} == {
        ("take", "String.read"),
        ("peer", "Label.read"),
        ("renamed.take", "Label.read"),
    }


def test_a_place_in_a_tuple_pattern_counts_what_is_left_out(tmp_path: Path) -> None:
    """`(_, x)` and `(.., x)`: x is the second and the last one (Rust Reference, tuple patterns)."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib = """
        #![allow(dead_code)]
        pub struct Cat;
        impl Cat { pub fn go(&self) {} }
        pub struct Dog;
        impl Dog { pub fn go(&self) {} }
        pub struct Pair(pub Cat, pub Dog);
        pub fn blank(p: (Cat, Dog)) { let (_, b) = p; b.go(); }
        pub fn first(p: (Dog, Cat)) { let (a, _) = p; a.go(); }
        pub fn rest(p: (Cat, u8, Dog)) { let (.., b) = p; b.go(); }
        pub fn middle(p: (Cat, u8, u8, Dog)) { let (a, .., b) = p; a.go(); b.go(); }
        pub fn made(p: Pair) { let Pair(_, b) = p; b.go(); }
        pub fn made_rest(p: Pair) { let Pair(.., b) = p; b.go(); }
        pub fn counted(all: Vec<Dog>) { for (_, d) in all.iter().enumerate() { d.go(); } }
        pub fn closure(all: Vec<Dog>) { all.iter().enumerate().for_each(|(_, d)| d.go()); }
        pub fn matched(p: Option<(Cat, Dog)>) { if let Some((_, b)) = p { b.go(); } }
        pub fn noted(p: (Cat, Dog)) { let (_a, /* the dog */ b) = p; b.go(); }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "places"\nversion = "0.1.0"\n', "src/lib.rs": lib})
    rustc = shutil.which("rustc")
    if rustc:
        subprocess.run([rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path),
                        "src/lib.rs"], cwd=repo, check=True, capture_output=True, timeout=60)
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    assert {(s.split(":")[1], t.split(":")[1]) for s, t in _calls(load_graph(db.parent))} == {
        ("middle", "Cat.go"), *((name, "Dog.go") for name in ("blank", "first", "rest", "middle", "made", "made_rest", "counted",
                                                              "closure", "matched", "noted"))}


DYN = """
    #![allow(dead_code)]
    use std::{rc::Rc, sync::Arc};
    pub trait Flag { fn name(&self) -> u8; fn twice(&self) -> u8 { self.name() * 2 } }
    pub struct A;
    impl Flag for A { fn name(&self) -> u8 { 1 } }
    pub struct B;
    impl Flag for B { fn name(&self) -> u8 { 2 } fn twice(&self) -> u8 { 4 } }
    trait Only { fn alone(&self) {} }
    impl Only for A { fn alone(&self) {} }
    pub const FLAGS: &[&dyn Flag] = &[&A, &B];
    pub struct Held { all: Vec<Box<dyn Flag>>, one: Box<dyn Flag>, may: Option<Arc<dyn Flag>> }
    pub fn lookup() -> Option<&'static dyn Flag> { None }
    pub fn made() -> Box<dyn Flag> { Box::new(A) }
    pub fn parameter(f: &dyn Flag) { f.name(); }
    pub fn parameter_mut(f: &mut dyn Flag) { f.name(); }
    pub fn parameter_send(f: &(dyn Flag + Send)) { f.name(); }
    pub fn boxed_send(f: Box<(dyn Flag + Send + 'static)>) { f.name(); }
    pub fn boxed(f: Box<dyn Flag>) { f.name(); }
    pub fn arc(f: Arc<dyn Flag>) { f.name(); }
    pub fn rc(f: Rc<dyn Flag>) { f.name(); }
    pub fn bound<F: Flag>(f: F) { f.name(); }
    pub fn constant() { for f in FLAGS.iter() { f.name(); } }
    pub fn copied() { for f in FLAGS.iter().copied() { f.name(); } }
    pub fn unpacked() { for &f in FLAGS.iter() { f.name(); } }
    pub fn plain() { for f in FLAGS { f.name(); } }
    pub fn index() { FLAGS[0].name(); }
    pub fn slice(fs: &[Box<dyn Flag>]) { for f in fs { f.name(); } }
    pub fn field_all(h: &Held) { for f in &h.all { f.name(); } }
    pub fn field_one(h: &Held) { h.one.name(); }
    pub fn field_may(h: &Held) { if let Some(f) = &h.may { f.name(); } }
    pub fn some() { if let Some(f) = lookup() { f.name(); } }
    pub fn returned() { made().name(); }
    pub fn closure() { FLAGS.iter().for_each(|f| { f.name(); }); }
    pub fn mapped() -> Vec<u8> { FLAGS.iter().map(|f| f.name()).collect() }
    pub fn filtered() { for f in FLAGS.iter().filter(|f| f.name() > 1) { f.name(); } }
    pub fn known(a: A) { a.name(); }
    fn sole(o: &dyn Only) { o.alone(); }
"""


def test_a_call_through_a_trait_may_run_each_impl(tmp_path: Path) -> None:
    """Who calls `<A as Flag>::name`: the call on an A for sure, each call on a `dyn Flag` or an `F: Flag` as possible."""
    pytest.importorskip("tree_sitter_rust")
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "flags"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": DYN})
    rustc = shutil.which("rustc")
    if rustc:
        subprocess.run([rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path),
                        "src/lib.rs"], cwd=repo, check=True, capture_output=True, timeout=60)
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    with GraphStore(db) as adapter:
        adapter.init_db()

        def callers(method: str) -> dict[str, bool]:
            rows = _batch_query_callers(adapter, [f"src/lib.rs:{method}:Method"])
            return {row["id"].split(":")[1]: only_possible(row) for row in rows if row["via"] == EdgeType.CALLS}

        through = set(re.findall(r"pub fn (\w+)", DYN)) - {"lookup", "made", "known"} | {"Flag.twice"}
        assert callers("<A as Flag>.name") == {**dict.fromkeys(through, True), "known": False}
        assert callers("<B as Flag>.name") == dict.fromkeys(through, True)
        assert callers("Flag.name") == dict.fromkeys(through, False)
        # a macro, a blanket impl or another crate can add an impl, so a single one is no sure one
        assert callers("<A as Only>.alone") == {"sole": True}


def test_a_call_in_a_chain_is_on_the_line_that_names_its_method(tmp_path: Path) -> None:
    """`Builder::new()`, then `.verbose(..)` and `.quiet(..)` on the lines below: each call is on the line that names
    its callee, as the Java plug-in and rust-analyzer's index write it, not on the chain's first line."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    chain = """
        pub struct Builder;
        impl Builder {
            pub fn new() -> Builder { Builder }
            pub fn verbose(self, _on: bool) -> Builder { self }
            pub fn quiet(self, _on: bool) -> Builder { self }
        }
        pub fn make() -> Builder {
            Builder::new()
                .verbose(true)
                .quiet(false)
        }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "chain"\nversion = "0.1.0"\n', "src/lib.rs": chain})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    sites = sorted(
        (e.target_id.split(":")[1], e.metadata["call_line"])
        for e in load_graph(db.parent).get_edges(edge_type=EdgeType.CALLS)
        if e.source_id == "src/lib.rs:make:Function"
    )
    assert sites == [("Builder.new", 8), ("Builder.quiet", 10), ("Builder.verbose", 9)]


def test_an_empty_container_takes_its_types_from_the_first_values_put_in_it(tmp_path: Path) -> None:
    """`vec![]`, `Vec::new()` and `BTreeMap::new()` name no element type; rust-analyzer infers it from the values put in
    later (`push`, `insert`, `entry`), and so does the plug-in, so calls on the elements read afterwards resolve. A value
    of a type outside the workspace fills nothing that could resolve, and a written type is never replaced."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib = """
        use std::collections::{BTreeMap, HashMap, HashSet};
        pub struct Def;
        impl Def { pub fn name(&self) -> u8 { 0 } }
        pub struct Other;
        impl Other { pub fn name(&self) -> u8 { 1 } }
        #[derive(PartialEq, Eq, PartialOrd, Ord, Hash)]
        pub enum Cat { A }
        impl Cat { pub fn as_str(&self) -> &str { "a" } }
        pub fn sorted() -> Vec<Def> {
            let mut defs = vec![];
            defs.push(Def);
            defs.sort_by(|a, b| a.name().cmp(&b.name()));
            defs
        }
        pub fn grown() -> u8 {
            let mut v = Vec::new();
            v.push(Def);
            v.iter().map(|d| d.name()).sum()
        }
        pub fn by_cat() -> usize {
            let mut cats = BTreeMap::new();
            cats.entry(Cat::A).or_insert(1);
            cats.iter().map(|(cat, _n)| cat.as_str().len()).sum()
        }
        pub fn by_key() -> u8 {
            let mut m = HashMap::new();
            m.insert(1, Def);
            let mut n = 0;
            for (_k, d) in m.iter() { n += d.name(); }
            n
        }
        pub fn unique() -> usize {
            let mut seen = HashSet::new();
            seen.insert(Cat::A);
            seen.iter().map(|c| c.as_str().len()).sum()
        }
        pub fn written() -> u8 {
            let mut v: Vec<Other> = Vec::new();
            v.push(Other);
            v[0].name()
        }
        pub fn numbers() -> usize {
            let mut v = Vec::new();
            v.push(1u8);
            v.len()
        }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "fill"\nversion = "0.1.0"\n', "src/lib.rs": lib})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    calls = sorted(
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in load_graph(db.parent).get_edges(edge_type=EdgeType.CALLS)
    )
    assert calls == [
        ("by_cat", "Cat.as_str"),
        ("by_key", "Def.name"),
        ("grown", "Def.name"),
        ("sorted", "Def.name"),
        ("unique", "Cat.as_str"),
        ("written", "Other.name"),
    ]


def test_a_block_s_value_is_its_last_expression_read_with_the_block_s_own_lets(tmp_path: Path) -> None:
    """A block's value is its tail, and the tail may name a `let` of the block itself: `|| { let mut c = dir.command();
    c.set(..); c }`, or `let made = { let c = ..; c };`. The plug-in binds the block's lets before it reads the tail, as
    rust-analyzer does, so calls on the value resolve, even where the block's local shadows the name of the closure that
    holds it. A block that ends in a statement has no value."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib = """
        pub struct Cmd;
        impl Cmd {
            pub fn set(&mut self) {}
            pub fn run(&self) {}
        }
        pub struct Dir;
        impl Dir { pub fn command(&self) -> Cmd { Cmd } }
        pub fn closure_block(dir: Dir) {
            let cmd = || {
                let mut cmd = dir.command();
                cmd.set();
                cmd
            };
            cmd().run();
        }
        pub fn value_block(dir: Dir) {
            let made = { let c = dir.command(); c };
            made.run();
        }
        pub fn no_value(dir: Dir) {
            let none = { let c = dir.command(); c.run(); };
            none.run();
        }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "blocks"\nversion = "0.1.0"\n', "src/lib.rs": lib})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    calls = sorted(
        (e.source_id.split(":")[1], e.target_id.split(":")[1])
        for e in load_graph(db.parent).get_edges(edge_type=EdgeType.CALLS)
    )
    assert calls == [
        ("closure_block", "Cmd.run"),
        ("closure_block", "Cmd.set"),
        ("closure_block", "Dir.command"),
        ("no_value", "Cmd.run"),
        ("no_value", "Dir.command"),
        ("value_block", "Cmd.run"),
        ("value_block", "Dir.command"),
    ]


# Each function's calls behind it. The macros are the crate's own: what `json!` or `select!` makes of the tokens is no matter, how they are written is.
MAPS = """\
pub struct Order; impl Order { pub fn id(&self) -> u8 { 1 } pub fn all(&self) -> u8 { 2 } }
pub enum Kind { A, B }
pub struct Point { pub x: u8, pub y: u8 }
pub fn f(x: u8) -> u8 { x }
macro_rules! json { ($($t:tt)*) => { () }; }
macro_rules! hashmap { ($($k:expr => $v:expr),* $(,)?) => { { $( let _ = $k; let _ = $v; )* } }; }
pub fn plain(o: &Order) { json!({"id": o.id(), "date": f(1)}) }  // Order.id f
pub fn nested(o: &Order) { json!({"a": {"b": f(1)}, "c": [o.id()], "d": [{"e": o.all()}], "none": {}}) }  // Order.id Order.all f
pub fn trailing(o: &Order) { json!({"id": o.id(), "yes": true, "no": null, "date": f(1),}) }  // Order.id f
pub fn arrows(o: &Order) { hashmap!{"id" => o.id(), "date" => f(1)} }  // Order.id f
pub fn arrows_in_brackets(o: &Order) { hashmap!("id" => o.id(), "date" => f(1)) }  // Order.id f
pub fn generic(o: &Order) { json!({"id": o.id(), "map": raw::<Map<String, Value>>(o.all()).ok(), "date": f(1)}) }  // Order.id Order.all f
pub fn by_match(o: &Order, k: Kind) { json!({"id": o.id(), "kind": match k { Kind::A => f(1), Kind::B => 2 }}) }  // Order.id f
pub fn by_blocks(o: &Order, k: Kind) { json!({"id": o.id(), "kind": match k { Kind::A => { f(1) } Kind::B => { o.all() } }}) }  // Order.id Order.all f
pub fn literal(o: &Order) { json!({"id": o.id(), "p": Point { x: f(1), y: 2 }}) }  // Order.id f
pub fn by_if(o: &Order) { json!({"id": o.id(), "k": if o.all() > 1 { f(1) } else { 0 }}) }  // Order.id Order.all f
pub fn closure(o: &Order) { json!({"id": o.id(), "g": |a: u8, b: u8| a + b, "date": f(1)}) }  // Order.id f
pub fn map_in_match(o: &Order, k: Kind) { json!({"id": o.id(), "k": match k { Kind::A => json!({"x": f(1)}), Kind::B => json!(null) }}) }  // Order.id f
pub fn block(o: &Order) { json!({"n": { let x: u8 = f(1); x }, "id": o.id()}) }  // Order.id f
pub fn keys(o: &Order) { json!({(o.all()): f(1), KEY: o.id()}) }  // Order.id Order.all f
pub fn paths(o: &Order) { hashmap!{Kind::A => f(1), Kind::B => o.id()} }  // Order.id f
pub fn later(o: &Order) { json!(ctx, {"id": o.id(), "date": f(1)}) }  // Order.id f
pub fn in_a_list(o: &Order) { json!([{"id": o.id()}, {"date": f(1)}]) }  // Order.id f
pub fn passed_on(o: &Order) { println!("{:?}", json!({"id": o.id(), "date": f(1)})); }  // Order.id f
pub fn unread(o: &Order) { json!({"id": o.id(), "odd": a b @ c, "date": {"d": f(1)}}) }  // Order.id f
pub fn chosen(o: &Order) { json! { x = f(1) => o.id(), _ = o.all() => 2 } }  // Order.id Order.all f
pub fn branches(o: &Order) { json! { Some(x) = f(1) => { o.id(); } _ = o.all() => {} } }  // Order.id Order.all f
pub fn no_map(o: &Order) { json!(match o.id() { 1 => f(1), _ => o.all() }; 3) }  // Order.id Order.all f
"""


def test_a_call_in_a_map_that_a_macro_is_given_is_a_call(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(MAPS)
        subprocess.run([rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")],
                       check=True, capture_output=True, timeout=60)
    several = 'pub fn lines(o: &Order) { json!({\n    // who\n    "id": o.id(), /* when */ "date":\n        f(1),\n    "all": o.all()\n}) }\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": '[package]\nname = "maps"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": MAPS + several})
    expected = {m[1]: set(m[2].split()) for m in re.finditer(r"^pub fn (\w+).*// (.+)$", MAPS, re.M)}
    calls = {(source.split(":")[1], target.split(":")[1]): edge for (source, target), edge in _calls(graph).items() if "!" not in target}
    assert {name: {target for source, target in calls if source == name} for name in expected} == expected
    first = MAPS.count("\n") + 1
    lines = {target: (edge.metadata or {})["source_line"] - first for (source, target), edge in calls.items() if source == "lines"}
    assert lines == {"Order.id": 2, "f": 3, "Order.all": 4}


def test_a_long_map_in_a_macro_is_read_a_few_times(tmp_path: Path) -> None:
    """Each value was tried at every comma behind it, so 200 lines took more than a minute."""
    from pipeline.languages import rust_calls

    read: list[int] = []
    whole = rust_calls.CallTracer._is_expression
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rust_calls.CallTracer, "_is_expression", lambda self, text: read.append(len(text)) or whole(self, text))
        lines = "".join(f"    field_{i}: Vec<(u8, Map<u8, u8>)>, key_{i}: |a: u8, b: u8| a, less_{i}: a < b,\n" for i in range(300))
        source = "macro_rules! t { ($($t:tt)*) => { () }; }\npub fn long() { t! {\n" + lines + "} }\n"
        build_graph(tmp_path, {"Cargo.toml": '[package]\nname = "long"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": source})
    assert 300 * 3 <= len(read) and sum(read) < 4 * len(source)


@pytest.mark.parametrize("attribute, imports_all", [
    ("cfg_attr(not(test), macro_use)", True),
    ('cfg_attr(any(test, feature = "a,b"), allow(unused), cfg_attr(unix, macro_use(selected)))', False),
])
def test_conditional_macro_imports(tmp_path: Path, attribute: str, imports_all: bool) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib, orders, calls_rs = "crates/cart/src/lib.rs", "crates/orders/src/lib.rs", "crates/orders/src/calls.rs"
    files = dict(FILES)
    files[lib] = files[lib].replace("#[macro_export]", "#[cfg_attr(unix, macro_export)]")
    files[orders] = files[orders].replace("macro_use(selected)", attribute)
    files[orders] += """
        #[cfg_attr(unix, macro_use)] mod helpers;
        #[cfg_attr(unix, macro_use)] mod inner { macro_rules! local { () => {} } }
        fn invoke() { helper!(); local!(); }
    """
    files["crates/orders/src/helpers.rs"] = "macro_rules! helper { () => {} }"
    files[calls_rs] = files[calls_rs].replace("use widgets::another;", "")
    repo = _repo(tmp_path, files)
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    calls = _calls(load_graph(db.parent))
    caller = f"{calls_rs}:imported:Function"
    assert (caller, f"{lib}:selected!:Function") in calls
    assert ((caller, f"{lib}:another!:Function") in calls) == imports_all
    assert (f"{orders}:invoke:Function", "crates/orders/src/helpers.rs:helper!:Function") in calls
    assert (f"{orders}:invoke:Function", f"{orders}:inner.local!:Function") in calls


def test_macro_calls_and_table_macros(built) -> None:
    _repo_path, _db, g = built
    calls = _calls(g)
    lib, calls_rs = "crates/cart/src/lib.rs", "crates/orders/src/calls.rs"
    edge = calls[(f"{lib}:tests.generated_case:Function", f"{lib}:shop_test!:Function")]
    assert edge.metadata["macro"] is True
    assert (f"{calls_rs}:imported:Function", f"{lib}:selected!:Function") in calls
    assert (f"{calls_rs}:imported:Function", f"{lib}:another!:Function") not in calls
    assert (f"{calls_rs}:explicit:Function", f"{lib}:another!:Function") in calls
    lines = textwrap.dedent(FILES[calls_rs]).lstrip().splitlines()
    file_id = f"{calls_rs}:calls.rs:File"
    for target, invocation in ((f"{calls_rs}:convert!:Function", "convert!(&str)"),
                               (f"{lib}:another!:Function", "imported!()")):
        line = calls[file_id, target].metadata["call_line"]
        assert invocation in lines[line - 1]
    assert (file_id, f"{calls_rs}:table_tests!:Function") not in calls
    method = f"{calls_rs}:Record.apply:Method"
    assert (f"{calls_rs}:proceed:Function", method) in calls
    assert (method, f"{calls_rs}:step!:Function") in calls
    assert _node(g, method).metadata["exported"]
    assert f"{calls_rs}:Record.fast:Method" not in g.node_ids()
    assert f"{calls_rs}:Record.unused:Method" not in g.node_ids()
    assert (f"{calls_rs}:amount:Function", "crates/cart/src/item.rs:Item.price:Method") in calls
    assert not _node(g, method).is_test
    for name in ("one", "two"):  # one fn per table row, spanning its row
        node = _node(g, f"{calls_rs}:{name}:Function")
        assert node.is_test and node.metadata["macro_generated"] == "table_tests"
        assert lines[node.start_line - 1].strip().startswith(f"{name}:"), node.start_line
    assert (f"{calls_rs}:one:Function", f"{calls_rs}:table_tests!:Function") in calls  # the call belongs to row 1
    assert (f"{calls_rs}:one:Function", f"{calls_rs}:two:Function") not in calls  # rows are data, not calls


def test_function_item_methods_follow_visible_callable_impls(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    lib = """
        mod methods {
            use std::ops::FnOnce as Callable;
            pub trait Action {
                fn run(self);
                fn inspect(&self) {}
            }
            impl<F: Callable()> Action for F {
                fn run(self) { self() }
            }
            pub trait Extended { fn go(self); }
            impl<T: Action> Extended for T {
                fn go(self) { self.run() }
            }
            pub trait WithArg { fn run(self); }
            impl<F: FnOnce(u8)> WithArg for F {
                fn run(self) { self(1) }
            }
            pub trait Hidden { fn go(self); }
            impl<F: FnOnce()> Hidden for F {
                fn go(self) { self() }
            }
        }
        use methods::{Action as _, Extended, WithArg};
        fn zero() {}
        fn one(_: u8) {}
        fn exercise() {
            zero.run();
            zero.inspect();
            let f = zero;
            f.go();
            one.run();
        }
        struct Local;
        impl Local { fn run(self) {} }
        fn shadow(zero: Local) { zero.run(); }
    """
    repo = _repo(tmp_path, {"Cargo.toml": '[package]\nname = "funcs"\nversion = "0.1.0"\n', "src/lib.rs": lib})
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    calls = _calls(load_graph(db.parent))
    targets = {t.split(":")[1]: e for (s, t), e in calls.items() if s == "src/lib.rs:exercise:Function"}
    assert set(targets) == {
        "methods.<F as Action>.run", "methods.Action.inspect", "methods.<T as Extended>.go",
        "methods.<F as WithArg>.run",
    }
    assert all(e.confidence == 0.5 for e in targets.values())
    assert [t for s, t in calls if s == "src/lib.rs:shadow:Function"] == ["src/lib.rs:Local.run:Method"]


def test_terminal_commands_take_rust_paths(built) -> None:
    """`code-intel callers Cart::total` (and `Cart.total`, `cart::Cart::total`) resolve against Rust's `::` names."""
    repo, db, _g = built
    for typed in ("Cart::total", "Cart.total", "shop_cart::Cart::total"):
        res = CliRunner().invoke(cli, ["callers", typed, "--repo", str(repo), "--db", str(db), "--json"])
        assert res.exit_code == 0, (typed, res.output)
        assert "crates/cart/src/lib.rs:Cart.total:Method" in res.output, typed
        assert "Ledger.first_total" in res.output, typed


# Each function's calls behind it. `web` is another crate: that `State(app)` of a `State<App>` holds an App is likely and no more (`?`), for a field
# of `Optional<T>` holds an `Option<T>`, and we do not have it.
PARAMETERS = """\
pub struct App; impl App { pub fn db(&self) -> u8 { 1 } pub fn id(&self) -> u8 { 1 } }
pub struct Key; impl Key { pub fn id(&self) -> u8 { 2 } }
pub struct State<T>(pub T);
pub struct Pair { pub a: App, pub k: Key }
pub enum Way { In(App), Out }
type Both = (Key, App);
pub fn plain(app: App) -> u8 { app.db() }  // App.db
pub fn wrapped(State(app): State<App>) -> u8 { app.db() }  // App.db
pub fn borrowed(State(app): &State<App>, State(k): &mut State<Key>) -> u8 { app.id() + k.id() }  // App.id Key.id
pub fn tuple((k, a): (Key, App)) -> u8 { k.id() + a.db() }  // Key.id App.db
pub fn second((_, a): (Key, App)) -> u8 { a.id() }  // App.id
pub fn alias((k, _): Both) -> u8 { k.id() }  // Key.id
pub fn fields(Pair { a, k: key }: Pair) -> u8 { key.id() + a.db() }  // Key.id App.db
pub fn reference(&(ref k, _): &(Key, App)) -> u8 { k.id() }  // Key.id
pub fn deep(State((k, Pair { a, .. })): State<(Key, Pair)>) -> u8 { k.id() + a.id() }  // Key.id App.id
pub fn whole(app @ State(_): State<App>) -> u8 { app.0.db() }  // App.db
pub fn hidden(k: Key, State(app): State<App>) -> u8 { let app = k; app.id() }  // Key.id
pub fn in_closure(State(app): State<App>) -> u8 { let f = |n: u8| n + app.db(); f(1) }  // App.db
impl App { pub fn method(&self, State(k): State<Key>) -> u8 { self.id() + k.id() } }
pub trait Serves { fn serve(&self, (k, _): (Key, u8)) -> u8 { k.id() } }
pub fn changed(State(mut app): State<App>) -> u8 { app = App; app.db() }  // App.db
pub async fn handler(web::State(app): web::State<App>, web::Json(k): web::Json<Key>) -> u8 { app.db() + k.id() }  // App.db? Key.id?
pub async fn path(web::Path((k, n)): web::Path<(Key, u8)>) -> u8 { k.id() + n }  // Key.id?
pub async fn shared(web::State(app): web::State<std::sync::Arc<App>>) -> u8 { app.db() }  // App.db?
pub async fn parts(web::State(Pair { a, .. }): web::State<Pair>) -> u8 { a.db() }  // App.db
pub async fn variant(web::State(way): web::State<Way>) -> u8 { match way { Way::In(a) => a.db(), Way::Out => 0 } }  // App.db
pub async fn generic(web::State(State(k)): web::State<State<Key>>) -> u8 { k.id() }  // Key.id?
pub async fn in_let(all: web::Json<Key>) -> u8 { let web::Json(k) = all; k.id() }  // Key.id?
pub async fn handed_on(web::State(p): web::State<Pair>) -> u8 { let a = p.a; let b = &a; [b].iter().map(|x| x.db()).sum() }  // App.db?
pub async fn sure_again(web::State(p): web::State<Pair>, app: App) -> u8 { drop(p); app.db() }  // App.db
pub async fn both(web::Json(k): web::Json<Key>, own: Key) -> u8 { k.id() + own.id() }  // Key.id
pub async fn both_again(web::Json(k): web::Json<Key>, own: Key) -> u8 { own.id() + k.id() }  // Key.id
pub fn inline() -> u8 { web::get(|web::State(app): web::State<App>| async move { app.db() }) }  // App.db?
pub struct Filter { pub n: u8 } impl Filter { pub fn filter(self, _: u8) -> u8 { self.n } }
pub async fn optional(web::Optional(q): web::Optional<Filter>) -> Option<Filter> { q.filter(|_| true) }  // Filter.filter?
pub fn two_arguments(web::Two(k): web::Two<Key, App>) -> u8 { k.id() }  //
pub fn two_parts(web::Cut(k, _): web::Cut<Key>) -> u8 { k.id() }  //
pub fn another_name(web::Other(k): web::Named<Key>) -> u8 { k.id() }  //
"""
WEB = """
pub mod web {
    pub struct State<T>(pub T); pub struct Json<T>(pub T); pub struct Path<T>(pub T);
    pub struct Optional<T>(pub Option<T>); pub fn get<T>(_: T) -> u8 { 1 }
    pub struct Two<T, U>(pub T, #[doc(hidden)] pub std::marker::PhantomData<U>); pub struct Cut<T>(pub T, pub u8);
}
"""


def test_the_names_in_a_parameter_s_pattern_have_their_types(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:  # the lines that name nothing of `web` alone, and the others with a `web` of our own
        judged = "\n".join(line for line in PARAMETERS.splitlines() if not re.search(r"web::(Two|Other)|fn inline", line))
        (tmp_path / "judge.rs").write_text(judged + WEB)
        subprocess.run([rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")],
                       check=True, capture_output=True, timeout=60)
    manifest = '[package]\nname = "parameters"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nweb = "1"\n'
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": manifest, "src/lib.rs": PARAMETERS})
    expected = {m[1]: set(m[2].split()) for m in re.finditer(r"^pub (?:async )?fn (\w+).*//(.*)$", PARAMETERS, re.M)}
    calls = {(source.split(":")[1], target.split(":")[1] + ("" if edge.confidence == 0.8 else "?" if edge.confidence == 0.6 else str(edge.confidence)))
             for (source, target), edge in _calls(graph).items()}
    assert {name: {target for source, target in calls if source == name} for name in expected} == expected
    assert {("App.method", "Key.id"), ("Serves.serve", "Key.id")} <= calls


def test_trace_takes_rust_paths(built) -> None:
    """`code-intel trace Ledger::first_total Cart::total` finds the call path through Rust `::` names."""
    _repo, db, _g = built
    res = CliRunner().invoke(cli, ["trace", "Ledger::first_total", "shop_cart::Cart::total", "--db", str(db), "--json"])
    assert res.exit_code == 0, res.output
    assert "crates/orders/src/calls.rs:Ledger.first_total:Method" in res.output
    assert "crates/cart/src/lib.rs:Cart.total:Method" in res.output


def test_dead_code_keeps_rust_types_macros_and_orphans_out(built) -> None:
    """Functions and methods enter dead code with their roots (docs/decisions/0060). Types, constants and macros keep
    dead_code_roots=False (a struct literal, a const read and a macro use are not CALLS edges), and so do functions
    of a file outside every module tree (docs/decisions/0012)."""
    _repo, _db, g = built
    rust = [n for n in g.iter_nodes() if (n.metadata or {}).get("language") == "rust"
            and n.kind not in (NodeKind.FILE, NodeKind.EXTERNAL_MODULE, NodeKind.FIELD)]
    fns = [n for n in rust if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and not n.metadata.get("macro")
           and not n.metadata.get("orphan")]
    assert fns and not [n.id for n in fns if "dead_code_roots" in n.metadata]
    kept = [n for n in rust if n not in fns]
    assert kept and all(n.metadata["dead_code_roots"] is False for n in kept)
    stray = _node(g, "crates/cart/src/stray.rs:unreachable:Function")  # orphan file: no verdict
    assert "dead_status" not in stray.metadata
    assert _node(g, "crates/orders/src/main.rs:main:Function").metadata["alive_reason"].startswith("alive_entry")


ROOTS = {
    "Cargo.toml": """
        [workspace]
        members = ["crates/*"]
    """,
    "crates/catalog/Cargo.toml": """
        [package]
        name = "shop-catalog"
        version = "0.1.0"
    """,
    "crates/catalog/src/lib.rs": """
        pub mod api;
        mod internal;

        pub use internal::Exposed;
        pub use internal::State::{Ready, Closed as Done};
        use internal::Hidden as Handle;

        pub mod other { pub struct Handle; }
        pub fn unrelated() -> other::Handle { other::Handle }
        pub fn identity<Handle>(value: Handle) -> Handle { value }

        pub struct Catalog {
            size: usize,
        }

        impl Catalog {
            pub fn new() -> Self {
                Catalog { size: helper() }
            }

            fn unused_private(&self) -> usize {
                self.size
            }

            pub fn open(&self) -> internal::Session {
                internal::Session
            }
        }

        impl std::fmt::Display for Catalog {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                write!(f, "catalog")
            }
        }

        fn helper() -> usize {
            1
        }

        fn orphan_a() -> usize {
            orphan_b()
        }

        fn orphan_b() -> usize {
            0
        }

        fn as_value(x: usize) -> usize {
            x
        }

        pub fn mapped() -> Option<usize> {
            Some(1).map(as_value)
        }

        fn dead_user() -> Option<usize> {
            Some(2).map(only_by_dead)
        }

        fn only_by_dead(x: usize) -> usize {
            x
        }

        pub(crate) fn crate_only() {}

        macro_rules! log_it {
            ($($arg:tt)*) => {
                $crate::logged()
            };
        }

        pub fn uses_macro() {
            log_it!();
        }

        fn logged() {}
    """,
    "crates/catalog/src/api.rs": """
        #[cfg(unix)]
        use super::internal::Receipt as Handle;
        #[cfg(not(unix))]
        use super::internal::Voucher as Handle;

        impl super::Catalog {
            pub fn receipt(&self) -> Option<self::Handle> { Some(Handle) }
        }

        pub fn listed() {}

        fn hidden() {}

        pub trait Store {
            fn load(&self) -> u32;
        }
    """,
    "crates/catalog/src/internal.rs": """
        pub struct Exposed;

        pub enum State { Ready, Closed }

        impl State {
            pub fn is_ready(&self) -> bool { matches!(self, State::Ready) }
        }

        impl Exposed {
            pub fn shown(&self) {}
        }

        pub struct Session;

        pub struct Receipt;

        impl Receipt {
            pub fn print(&self) {}
        }

        pub struct Voucher;

        impl Voucher {
            pub fn redeem(&self) {}
        }

        impl Session {
            pub fn close(&self) {}
        }

        pub struct Hidden;

        impl Hidden {
            pub fn never(&self) {}
        }

        pub fn private_mod_pub() {}

        pub fn exercised() {}

        #[no_mangle]
        pub extern "C" fn catalog_ffi() {}

        trait Local {
            fn go(&self);
        }

        impl Local for Hidden {
            fn go(&self) {}
        }
    """,
    "crates/catalog/tests/check.rs": """
        #[path = "../src/internal.rs"]
        pub mod shared;
        use shared::exercised;

        #[test]
        fn check() { exercised(); }
    """,
    "crates/tool/Cargo.toml": """
        [package]
        name = "shop-tool"
        version = "0.1.0"
    """,
    "crates/tool/src/main.rs": """
        struct Args {
            #[arg(long, value_parser = parse_level)]
            level: u8,
        }

        fn parse_level(s: &str) -> Result<u8, String> {
            s.parse().map_err(|_| String::new())
        }

        fn main() {
            run();
        }

        fn run() {}

        pub fn bin_pub_unused() {}
    """,
}


@pytest.fixture(scope="module")
def roots_built(tmp_path_factory: pytest.TempPathFactory):
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    root = tmp_path_factory.mktemp("rust_roots")
    repo = root / "shop"
    for rel, src in ROOTS.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(src).lstrip())
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*g, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*g, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return repo, db, load_graph(db.parent)


def test_rust_dead_code_roots(roots_built) -> None:
    """What rustc keeps alive without a call by name: `main`, trait impl items, the public API of a library (also
    through a re-export or a public signature), foreign entry points, attribute-named functions; uses that are not
    calls (a value, a macro body) keep a function alive only while their user is alive."""
    _repo, _db, g = roots_built
    lib, api, internal, tool = ("crates/catalog/src/lib.rs", "crates/catalog/src/api.rs",
                                "crates/catalog/src/internal.rs", "crates/tool/src/main.rs")
    rust = {n.id: n for n in g.iter_nodes() if (n.metadata or {}).get("language") == "rust"
            and n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and "dead_status" in n.metadata}
    dead = {nid for nid, n in rust.items() if n.metadata["dead_status"] == "dead"}
    # Neither other::Handle nor the type parameter Handle exposes internal::Hidden.
    assert dead == {
        f"{lib}:Catalog.unused_private:Method", f"{lib}:orphan_a:Function", f"{lib}:orphan_b:Function",
        f"{lib}:dead_user:Function", f"{lib}:only_by_dead:Function", f"{lib}:crate_only:Function",
        f"{api}:hidden:Function", f"{internal}:Hidden.never:Method", f"{internal}:private_mod_pub:Function",
        f"{tool}:bin_pub_unused:Function",
    }, sorted(dead)
    reason = {nid: n.metadata.get("alive_reason") or "" for nid, n in rust.items()}
    expect = {
        f"{tool}:main:Function": "alive_entry: `main` of the binary",
        f"{lib}:<Catalog as std.fmt.Display>.fmt:Method": "alive_protocol: implements `std::fmt::Display`",
        f"{internal}:<Hidden as Local>.go:Method": "alive_protocol",
        f"{internal}:Local.go:Method": "alive_protocol: declared by `Local`",
        f"{api}:Store.load:Method": "alive_public_api: member of the public trait",
        f"{api}:listed:Function": "alive_public_api",
        f"{internal}:Exposed.shown:Method": "alive_public_api",  # owner re-exported by `pub use`
        f"{internal}:Session.close:Method": "alive_public_api",  # owner returned by a public method
        f"{internal}:catalog_ffi:Function": "alive_exported",
        f"{tool}:parse_level:Function": "alive_reference: named in an attribute at crates/tool/src/main.rs:2",
    }
    for nid, prefix in expect.items():
        assert reason[nid].startswith(prefix), (nid, reason[nid])
    for nid in (f"{lib}:helper:Function", f"{lib}:as_value:Function", f"{lib}:logged:Function", f"{tool}:run:Function"):
        assert rust[nid].metadata["dead_status"] == "alive", nid  # called, passed as a value, called in a macro body
    assert rust[f"{lib}:mapped:Function"].metadata["dead_code_refs"] == [f"{lib}:as_value:Function"]
    assert not [e for e in g.iter_edges() if e.type == EdgeType.CALLS and e.target_id.endswith(":as_value:Function")]


def test_reexported_variants_expose_their_enum_methods(roots_built) -> None:
    """A downstream caller can use Ready.is_ready() without a public path to State."""
    _repo, _db, graph = roots_built
    method = _node(graph, "crates/catalog/src/internal.rs:State.is_ready:Method")
    assert method.metadata["alive_reason"].startswith("alive_public_api")


def test_signature_import_alias_uses_the_impl_module(roots_built) -> None:
    """Only the Handle returned from the public impl is exposed, not the alias in Catalog's module."""
    _repo, _db, graph = roots_built
    internal = "crates/catalog/src/internal.rs"
    assert _node(graph, f"{internal}:Receipt.print:Method").metadata["alive_reason"].startswith("alive_public_api")
    assert _node(graph, f"{internal}:Voucher.redeem:Method").metadata["alive_reason"].startswith("alive_public_api")


def test_an_integration_test_can_import_a_file_already_in_the_library(roots_built) -> None:
    """A second #[path] binding adds callers without publishing the library's private module."""
    _repo, _db, graph = roots_built
    caller = "crates/catalog/tests/check.rs:check:Function"
    callee = "crates/catalog/src/internal.rs:exercised:Function"
    assert any(e.type == EdgeType.CALLS and e.source_id == caller and e.target_id == callee for e in graph.iter_edges())
    usage = _node(graph, callee).metadata
    assert (usage["dead_status"], usage["dead_detail"]) == ("suspected", "test_only")
    assert _node(graph, "crates/catalog/src/internal.rs:private_mod_pub:Function").metadata["dead_status"] == "dead"


def test_a_macro_body_is_read_as_code() -> None:
    assert _transcriber(b"$crate::log($x); $( v.push($e); )* $($a),+") == b"crate::log(__ci_x);   v.push(__ci_e);    __ci_a "


def test_heritage_types_and_methods_to_their_traits(built) -> None:
    """IMPLEMENTS type -> workspace trait and impl method -> the trait's declaration; EXTENDS trait -> supertrait.
    Impls of std traits (`Display for Cart`, `From<u32> for Owner`) have no declaration node and make no edge."""
    _repo, _db, g = built
    lib, calls_rs = "crates/cart/src/lib.rs", "crates/orders/src/calls.rs"
    edges = {(e.source_id, e.target_id): e for e in g.iter_edges() if e.type in (EdgeType.IMPLEMENTS, EdgeType.EXTENDS)}
    expect = {
        (f"{lib}:Cart:Class", f"{lib}:Priced:Interface"): EdgeType.IMPLEMENTS,
        (f"{lib}:<Cart as Priced>.price:Method", f"{lib}:Priced.price:Method"): EdgeType.IMPLEMENTS,
        (f"{lib}:Cart:Class", f"{calls_rs}:Audited:Interface"): EdgeType.IMPLEMENTS,  # impl in another crate
        (f"{calls_rs}:<Cart as Audited>.audit:Method", f"{calls_rs}:Audited.audit:Method"): EdgeType.IMPLEMENTS,
        (f"{calls_rs}:Audited:Interface", f"{lib}:Priced:Interface"): EdgeType.EXTENDS,
        (f"{calls_rs}:Pending:Class", f"{calls_rs}:IntoFuture:Interface"): EdgeType.IMPLEMENTS,
    }
    for pair, etype in expect.items():
        assert pair in edges and edges[pair].type == etype, pair
        assert edges[pair].metadata["language"] == "rust"
    assert set(edges) == set(expect), sorted(set(edges) - set(expect))  # nothing for Display, From or Debug
    res = CliRunner().invoke(cli, ["impact", f"{lib}:Priced.price:Method", "--db", str(_db), "--json"])
    assert res.exit_code == 0 and "<Cart as Priced>.price" in res.output  # a signature change reaches the impl


def test_orphan_file_keeps_a_path_module(built) -> None:
    _repo_path, _db, g = built
    n = _node(g, "crates/cart/src/stray.rs:unreachable:Function")
    assert n.qualified_name == "shop_cart::stray::unreachable" and n.metadata["orphan"]


def test_check_passes(built) -> None:
    _repo_path, db, _g = built
    res = CliRunner().invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output


def test_grammar_missing_build_skips_rust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.graph_diff import load_graph

    monkeypatch.setattr(RustPlugin, "available", lambda self: False)
    repo = _repo(tmp_path)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Language rust skipped" in res.output
    g = load_graph(db.parent)
    assert not any((n.metadata or {}).get("language") == "rust" for n in g.iter_nodes())
    assert "crates/cart/Cargo.toml:Cargo.toml:File" in g.node_ids()  # the rest of the repository is built


def test_no_language_rust_and_an_update_after_rust_changes(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    repo = _repo(tmp_path)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--no-language", "rust"])
    assert res.exit_code == 0
    assert not any(n.kind == NodeKind.FUNCTION for n in load_graph(db.parent).iter_nodes())
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    (repo / "crates/cart/src/pricing/rules.rs").write_text("pub fn apply() {}\n\npub fn markup() {}\n")
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "commit", "-qam", "markup"], cwd=repo, check=True)
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Incremental build complete" in res.output
    assert "crates/cart/src/pricing/rules.rs:markup:Function" in load_graph(db.parent).node_ids()


def _lookup_modules(names: list[str]) -> tuple[_RepoState, dict[str, Module]]:
    crate = Crate("lib", "lib", "lib", "lib.rs", "", {})
    root = Module(crate, (), crate.root)
    root.children = {name: Module(crate, (name,), crate.root, root) for name in names}
    return _RepoState(crates=[crate], modules={crate.root: root}), root.children


def _glob(source: Module, target: Module) -> None:
    source.uses.append(Use("*", ("crate", *target.path), True, source, source.file, 1, public=True))


def test_glob_lookup_visits_modules_once_and_keeps_missing_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two choices per layer double the number of routes while adding just two modules."""
    layers = [[f"left{i}", f"right{i}"] for i in range(8)]
    state, modules = _lookup_modules(["start", *(name for layer in layers for name in layer)])
    previous = ["start"]
    for layer in layers:
        for src in previous:
            for dst in layer:
                _glob(modules[src], modules[dst])
        previous = layer
    resolver = Resolver(state)
    visits = []
    lookup = resolver._in_module

    def count(module, name, *args, **kwargs):
        if name == "Default":
            visits.append(module.path)
        return lookup(module, name, *args, **kwargs)

    monkeypatch.setattr(resolver, "_in_module", count)
    for _ in range(2):
        assert resolver.resolve(modules["start"], ("Default",), ns="type") is None
        assert len(visits) == len(modules)
        assert set(visits) == {m.path for m in modules.values()}


def test_glob_lookup_does_not_cache_a_partial_answer_from_a_cycle() -> None:
    state, modules = _lookup_modules(["a", "b", "source"])
    a, b, source = modules.values()
    _glob(a, b)
    _glob(b, a)
    _glob(a, source)
    item = Item("Widget", "struct", "widget", source)
    source.items[item.name].append(item)
    resolver = Resolver(state)
    # Looking from a reaches b before the exit. A partial miss for b must not escape that search.
    assert resolver.resolve(a, ("Widget",), ns="type") == ("item", item)
    assert resolver.resolve(a, ("crate", "b", "Widget"), ns="type") == ("item", item)
    assert resolver.resolve(b, ("Widget",), ns="type") == ("item", item)


def test_glob_lookup_revisits_a_cycle_exit_through_a_second_import(tmp_path: Path) -> None:
    """From a, looking for foo through b cuts off c -> a before finding source::foo.

    The next glob needs that same c::foo to find gadget. Resolving imports before tracing
    calls gives it a complete answer instead of the partial miss from the first route.
    """
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    repo = _repo(tmp_path, {
        "Cargo.toml": '[package]\nname = "cycle"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": """
            pub mod a {
                pub use crate::b::*;
                pub use crate::source::*;
                use foo::*;
                use crate::c::foo::inner::*;
                pub fn run() { gadget(); }
            }
            pub mod b { pub use crate::c::*; }
            pub mod c { pub use crate::a::*; }
            pub mod source { pub mod foo { pub mod inner { pub fn gadget() {} } } }
        """,
    })
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert ("src/lib.rs:a.run:Function", "src/lib.rs:source.foo.inner.gadget:Function") in _calls(load_graph(db.parent))


def test_glob_lookup_separates_requesters_and_namespaces() -> None:
    state, modules = _lookup_modules(["parent", "other", "origin"])
    parent, other, origin = modules.values()
    child = Module(parent.crate, ("parent", "child"), parent.file, parent)
    parent.uses.append(Use("*", ("crate", "origin"), True, parent, parent.file, 1))
    item = Item("run", "fn", "run", origin)
    origin.items["run"].append(item)
    path = ("crate", "parent", "run")
    resolver = Resolver(state)
    for _ in range(2):
        assert resolver.resolve(other, path, ns="value") is None
        assert resolver.resolve(child, path, ns="type") is None
        assert resolver.resolve(child, path, macro="!") is None
        assert resolver.resolve(child, path, ns="value") == ("item", item)


def test_glob_lookup_follows_a_long_reexport_chain() -> None:
    state, modules = _lookup_modules([f"m{i}" for i in range(1100)])
    chain = list(modules.values())
    for src, dst in pairwise(chain):
        _glob(src, dst)
    item = Item("emit", "fn", "emit", chain[-1])
    chain[-1].items[item.name].append(item)
    assert Resolver(state).resolve(chain[0], ("emit",), ns="value") == ("item", item)


@pytest.mark.parametrize("restriction", ["super", "in crate::group"])
def test_glob_visibility_depends_on_the_requesting_module(tmp_path: Path, restriction: str) -> None:
    """Siblings cannot import private names through a glob. Children can use their parent's private imports."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    repo = _repo(tmp_path, {
        "Cargo.toml": '[package]\nname = "paths"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": """
            mod hidden { pub fn select() {} }
            mod exposed { pub fn select() {} }
            pub mod parent {
                use crate::hidden::*;
                pub mod child {
                    use super::*;
                    pub fn inside() { select(); }
                    pub fn qualified() { super::select(); }
                }
            }
            mod consumer {
                use crate::parent::*;
                use crate::exposed::*;
                fn outside() { select(); }
                fn local() { use crate::parent::*; use crate::exposed::*; select(); }
            }
            mod group {
                pub mod api { pub(super) use crate::hidden::*; }
                mod sibling { use super::api::*; fn within() { select(); } }
            }
            mod client {
                use crate::group::api::*;
                use crate::exposed::*;
                fn beyond() { select(); }
            }
        """.replace("pub(super)", f"pub({restriction})"),
    })
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    calls = {(a.split(":")[1], b.split(":")[1]) for a, b in _calls(load_graph(db.parent))}
    assert calls == {
        ("parent.child.inside", "hidden.select"),
        ("parent.child.qualified", "hidden.select"),
        ("consumer.outside", "exposed.select"),
        ("consumer.local", "exposed.select"),
        ("group.sibling.within", "hidden.select"),
        ("client.beyond", "exposed.select"),
    }


LOCAL_GLOB_VISIBILITY = """
    mod hidden {
        fn select() -> u32 { 1 }
        const COUNT: u32 = 3;
        pub mod child {
            pub fn from_parent() -> u32 {
                use super::*;
                select()
            }
        }
    }
    mod visible {
        pub fn select() -> u32 { 2 }
        pub const COUNT: u32 = 4;
    }
    fn private_first() -> u32 {
        use crate::hidden::*;
        use crate::visible::*;
        select()
    }
    fn public_first() -> u32 {
        use crate::visible::*;
        use crate::hidden::*;
        select()
    }
    fn read_constant() -> u32 {
        use crate::hidden::*;
        use crate::visible::*;
        COUNT
    }
    mod fallback {
        use crate::visible::*;
        pub fn with_local() -> u32 {
            use crate::hidden::*;
            select()
        }
    }
    mod module_globs {
        use crate::hidden::*;
        use crate::visible::*;
        pub fn at_module() -> u32 { select() }
    }
    fn main() {
        assert_eq!(private_first(), 2);
        assert_eq!(public_first(), 2);
        assert_eq!(read_constant(), 4);
        assert_eq!(fallback::with_local(), 2);
        assert_eq!(hidden::child::from_parent(), 1);
        assert_eq!(module_globs::at_module(), 2);
    }
"""


def test_local_globs_use_only_items_visible_to_the_caller(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    repo = _repo(tmp_path, {
        "Cargo.toml": '[package]\nname = "paths"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/main.rs": LOCAL_GLOB_VISIBILITY,
    })
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    graph = load_graph(db.parent)
    calls = {(src.split(":")[1], dst.split(":")[1]) for src, dst in _calls(graph) if dst.endswith(".select:Function")}
    assert calls == {
        ("private_first", "visible.select"),
        ("public_first", "visible.select"),
        ("fallback.with_local", "visible.select"),
        ("hidden.child.from_parent", "hidden.select"),
        ("module_globs.at_module", "visible.select"),
    }
    reads = {
        edge.target_id
        for edge in graph.get_edges(edge_type=EdgeType.REFERENCES, source_id="src/main.rs:read_constant:Function")
    }
    assert reads == {"src/main.rs:visible.COUNT:Constant"}


SHARED_LOCAL_GLOBS = {
    "Cargo.toml": '[package]\nname = "shared-globs"\nversion = "0.1.0"\nedition = "2021"\n',
    "tests/common/mod.rs": """
        pub(crate) fn crate_helper() {}
        pub(super) fn parent_helper() {}
        pub fn public_helper() {}
    """,
    "tests/one.rs": """
        mod common;
        #[test] fn first() {
            use common::*;
            crate_helper(); parent_helper(); public_helper();
        }
    """,
    "tests/two.rs": """
        mod common;
        #[test] fn second() {
            use common::*;
            crate_helper(); parent_helper(); public_helper();
        }
        mod at_module {
            use crate::common::*;
            #[test] fn module_glob() { crate_helper(); parent_helper(); public_helper(); }
        }
    """,
    "src/util.rs": "pub(crate) fn util_helper() {}\npub(super) fn parent_scope() {}\nfn answer() -> i32 { 100 }\n",
    "src/lib.rs": "mod util;\nfn answer() -> i32 { 1 }\npub fn library() { use util::*; util_helper(); assert_eq!(answer(), 1); }\n",
    "src/main.rs": """
        mod util;
        mod wrapper;
        fn answer() -> i32 { 1 }
        fn parent_scope() {}
        fn bare() { use util::*; util_helper(); assert_eq!(answer(), 1); }
        fn qualified() { use crate::util::*; util_helper(); }
        fn outside_wrapper() { use crate::wrapper::mapped::*; parent_scope(); }
        fn main() { bare(); qualified(); outside_wrapper(); wrapper::inside_wrapper(); }
    """,
    "src/wrapper.rs": """
        #[path = "util.rs"] pub(crate) mod mapped;
        pub(crate) fn inside_wrapper() { use mapped::*; parent_scope(); }
    """,
}


MACRO_SHARED_VISIBILITY = {
    **SHARED_LOCAL_GLOBS,
    "tests/common/mod.rs": """
        macro_rules! make { ($visibility:vis, $name:ident) => { $visibility fn $name() {} }; }
        make!(pub(crate), crate_helper);
        make!(pub(super), parent_helper);
        pub fn public_helper() {}
    """,
    "src/util.rs": """
        macro_rules! make { ($visibility:vis, $name:ident) => { $visibility fn $name() {} }; }
        make!(pub(crate), util_helper);
        make!(pub(super), parent_scope);
        fn answer() -> i32 { 100 }
    """,
}


@pytest.mark.parametrize("files", [pytest.param(SHARED_LOCAL_GLOBS, id="written"), pytest.param(MACRO_SHARED_VISIBILITY, id="macro")])
def test_local_globs_in_every_crate_see_shared_modules(tmp_path: Path, files: dict[str, str]) -> None:
    graph = build_graph(tmp_path, files)
    calls = {(src, dst) for src, dst in _calls(graph) if dst.endswith("_helper:Function")}
    assert calls == {
        (f"tests/{name}:Function", f"tests/common/mod.rs:{helper}:Function")
        for name in ("one.rs:first", "two.rs:second", "two.rs:at_module.module_glob")
        for helper in ("crate_helper", "parent_helper", "public_helper")
    } | {
        (f"src/{name}:Function", "src/util.rs:util_helper:Function")
        for name in ("lib.rs:library", "main.rs:bare", "main.rs:qualified")
    }
    assert {(src, dst) for src, dst in _calls(graph) if dst.endswith(":answer:Function")} == {
        ("src/lib.rs:library:Function", "src/lib.rs:answer:Function"),
        ("src/main.rs:bare:Function", "src/main.rs:answer:Function"),
    }
    assert {(src, dst) for src, dst in _calls(graph) if dst.endswith(":parent_scope:Function")} == {
        ("src/main.rs:outside_wrapper:Function", "src/main.rs:parent_scope:Function"),
        ("src/wrapper.rs:inside_wrapper:Function", "src/util.rs:parent_scope:Function"),
    }


NESTED_SHARED_GLOBS = {
    "Cargo.toml": '[package]\nname = "nested-shared"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": """
        #[path = "atom.rs"] mod atom;
        mod shared;
        pub fn read() -> i32 { use shared::inner::*; visible() }
    """,
    "src/main.rs": "mod shared;\nfn main() { use shared::inner::*; assert_eq!(visible(), 3); }\n",
    "src/shared.rs": '#[path = "atom.rs"] pub(crate) mod inner;\n',
    "src/atom.rs": "pub(crate) fn visible() -> i32 { 3 }\n",
}


def test_local_globs_compose_nested_shared_module_bindings(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, NESTED_SHARED_GLOBS)
    assert {src for src, dst in _calls(graph) if dst == "src/atom.rs:visible:Function"} == {
        "src/lib.rs:read:Function", "src/main.rs:main:Function",
    }


MACRO_GLOB_VISIBILITY = {
    "Cargo.toml": '[package]\nname = "macro-glob-scope"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/makers.rs": """
        macro_rules! by_vis {
            ($v:vis, $n:ident, $e:expr) => { $v fn $n() -> u32 { $e } };
        }
        macro_rules! by_block {
            ($n:ident, $body:block) => { fn $n() -> u32 $body };
        }
        macro_rules! two {
            ($private:ident, $public:ident) => {
                fn $private() -> u32 { 1 }
                pub fn $public() -> u32 { 2 }
            };
        }
        macro_rules! forward {
            ($n:ident) => { by_vis!(, $n, 1); };
        }
        macro_rules! table {
            ($($n:ident: $value:expr,)*) => { $(fn $n() -> u32 { $value })* };
        }
        macro_rules! with_attrs {
            ($(#[$attr:meta])*, $n:ident) => { $(#[$attr])* pub fn $n() -> u32 { 2 } };
        }
        macro_rules! qualified {
            ($($qual:ident)?, $n:ident) => { pub $($qual)? fn $n() -> u32 { 2 } };
        }
        macro_rules! optional_pub {
            ($($visibility:ident)?, $n:ident) => { $($visibility)? fn $n() -> u32 { 1 } };
        }
        macro_rules! asynchronous {
            ($n:ident) => { pub async fn $n() -> u32 { 2 } };
        }
        macro_rules! with_abi {
            ($n:ident) => { pub const extern "C" fn $n() -> u32 { 2 } };
        }
    """,
    "src/main.rs": """
        #[macro_use] mod makers;
        mod hidden {
            by_vis!(, vis_arg, 1);
            by_block!(block_arg, { 1 });
            two!(private_half, public_half);
            forward!(forwarded);
            table!(table_row: 1,);
            optional_pub!(, optional);
            with_attrs!(#[inline], attributes);
            qualified!(const, qualifier);
            asynchronous!(async_method);
            with_abi!(abi);
        }
        mod fallback {
            pub fn vis_arg() -> u32 { 2 }
            pub fn block_arg() -> u32 { 2 }
            pub fn private_half() -> u32 { 2 }
            pub fn forwarded() -> u32 { 2 }
            pub fn table_row() -> u32 { 2 }
            pub fn optional() -> u32 { 2 }
        }
        mod private_first {
            use crate::hidden::*;
            use crate::fallback::*;
            pub fn names() -> [u32; 6] { [vis_arg(), block_arg(), private_half(), forwarded(), table_row(), optional()] }
        }
        mod public_first {
            use crate::fallback::*;
            use crate::hidden::*;
            pub fn names() -> [u32; 6] { [vis_arg(), block_arg(), private_half(), forwarded(), table_row(), optional()] }
        }
        fn local() -> [u32; 6] {
            use crate::hidden::*;
            use crate::fallback::*;
            [vis_arg(), block_arg(), private_half(), forwarded(), table_row(), optional()]
        }
        mod parent {
            mod inside {
                by_vis!(pub(super), from_parent, 2);
                by_vis!(pub(in crate::parent), from_path, 2);
            }
            pub fn names() -> [u32; 2] {
                use inside::*;
                [from_parent(), from_path()]
            }
        }
        fn main() {
            assert_eq!(private_first::names(), [2; 6]);
            assert_eq!(public_first::names(), [2; 6]);
            assert_eq!(local(), [2; 6]);
            assert_eq!(parent::names(), [2; 2]);
            use hidden::*;
            assert_eq!(public_half(), 2);
            assert_eq!(attributes(), 2);
            assert_eq!(qualifier(), 2);
            assert_eq!(abi(), 2);
            drop(async_method());
        }
    """,
}


def test_globs_follow_the_visibility_of_macro_generated_functions(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, MACRO_GLOB_VISIBILITY)
    calls = {(source, target) for source, target in _calls(graph) if target.startswith("src/main.rs:")}
    for name in ("private_first.names", "public_first.names", "local"):
        assert {target for source, target in calls if source == f"src/main.rs:{name}:Function"} == {
            f"src/main.rs:fallback.{name}:Function"
            for name in ("vis_arg", "block_arg", "private_half", "forwarded", "table_row", "optional")
        }
    assert {target for source, target in calls if source == "src/main.rs:parent.names:Function"} == {
        "src/main.rs:parent.inside.from_parent:Function", "src/main.rs:parent.inside.from_path:Function",
    }
    assert {f"src/main.rs:hidden.{name}:Function" for name in ("public_half", "attributes", "qualifier", "async_method", "abi")} <= {
        target for source, target in calls if source == "src/main.rs:main:Function"
    }


MACRO_FRAGMENT_VISIBILITY = {
    "Cargo.toml": '[package]\nname = "macro-visibility"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/generated.rs": """
        macro_rules! make {
            ($number:literal, $name:ident) => { fn $name() -> i32 { 1 } };
            ($tag:ident, $name:ident) => { pub fn $name() -> i32 { 2 } };
        }
        macro_rules! reverse {
            ($number:literal, $name:ident) => { pub fn $name() -> i32 { 1 } };
            ($tag:ident, $name:ident) => { fn $name() -> i32 { 2 } };
        }
        macro_rules! by_expr {
            ($body:block, $name:ident) => { fn $name() -> i32 { 1 } };
            ($expr:expr, $name:ident) => { pub fn $name() -> i32 { $expr } };
        }
        macro_rules! by_type {
            ($life:lifetime, $name:ident) => { fn $name() -> i32 { 1 } };
            ($ty:ty, $name:ident) => { pub fn $name() -> $ty { 3 } };
        }
        make!(tag, help);
        reverse!(tag, choice);
        by_expr!(1 + 3, from_expr);
        by_type!(i32, from_type);
    """,
    "src/lib.rs": """
        mod generated;
        mod visible { pub fn choice() -> i32 { 5 } }
        pub fn call() -> [i32; 3] { use generated::*; [help(), from_expr(), from_type()] }
        pub fn choose() -> i32 { use generated::*; use visible::*; choice() }
    """,
    "src/main.rs": """
        fn main() {
            assert_eq!(macro_visibility::call(), [2, 4, 3]);
            assert_eq!(macro_visibility::choose(), 5);
        }
    """,
}


def test_macro_arm_disagreement_does_not_imply_private_visibility(tmp_path: Path) -> None:
    graph = build_graph(tmp_path, MACRO_FRAGMENT_VISIBILITY)
    calls = _calls(graph)
    assert {target for source, target in calls if source == "src/lib.rs:call:Function"} == {
        f"src/generated.rs:{name}:Function" for name in ("help", "from_expr", "from_type")
    }
    assert {target for source, target in calls if source == "src/lib.rs:choose:Function"} == {"src/lib.rs:visible.choice:Function"}


def test_glob_lookup_keeps_public_extern_crate_aliases(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    repo = _repo(tmp_path, {
        "Cargo.toml": '[workspace]\nmembers = ["source", "facade", "client"]\n',
        "source/Cargo.toml": '[package]\nname = "source"\nversion = "0.1.0"\n',
        "source/src/lib.rs": "pub fn run() {}",
        "facade/Cargo.toml": """
            [package]
            name = "facade"
            version = "0.1.0"
            [dependencies]
            source = { path = "../source" }
        """,
        "facade/src/lib.rs": "pub extern crate source as api;",
        "client/Cargo.toml": """
            [package]
            name = "client"
            version = "0.1.0"
            edition = "2021"
            [dependencies]
            facade = { path = "../facade" }
        """,
        "client/src/lib.rs": "use facade::*; pub fn call() { api::run(); }",
    })
    db = tmp_path / "out" / "graph.db"
    result = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert ("client/src/lib.rs:call:Function", "source/src/lib.rs:run:Function") in _calls(load_graph(db.parent))


def test_a_path_on_an_inline_module_is_the_folder_of_the_files_in_it(tmp_path: Path) -> None:
    """Rust Reference, the path attribute: `#[path = "."] mod with_ring { #[path = "api/x.rs"] mod x; }` reads api/x.rs
    beside the file. rustls has its API tests in such a module."""
    pytest.importorskip("tree_sitter_rust")
    from code_intel.graph_diff import load_graph

    works = "use help::make_pair;\n#[test]\nfn {}() {{ make_pair(); }}\n"
    files = {
        "Cargo.toml": '[package]\nname = "help"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "#![allow(dead_code)]\nmod part;\npub fn make_pair() {}\n",
        # a file that is no mod.rs: its inline modules lie in part/, one with a path beside it
        "src/part.rs": '#[path = "other"]\nmod named { pub mod near; }\nmod plain { pub mod deep; #[path = "x.rs"] pub mod given; }\n'
                       "fn all() { named::near::near(); plain::deep::deep(); plain::given::given(); }\n",
        "src/other/near.rs": "pub fn near() { crate::make_pair() }\n",
        "src/part/plain/deep.rs": "pub fn deep() { crate::make_pair() }\n",
        "src/part/plain/x.rs": "pub fn given() { crate::make_pair() }\n",
        "tests/api.rs": '#[path = "."]\nmod with_ring {\n    #[path = "api/crypto.rs"]\n    mod crypto;\n    #[path = "api"]\n'
                        "    mod below { mod resume; }\n}\n",
        "tests/api/crypto.rs": works.format("crypto"), "tests/api/resume.rs": works.format("resume")}
    repo = _repo(tmp_path, files)
    rustc = shutil.which("rustc")
    if rustc:
        lib = tmp_path / "libhelp.rmeta"
        for args in (["--crate-type=lib", "--crate-name=help", "-o", str(lib), "src/lib.rs"],
                     ["--test", "--extern", f"help={lib}", "-o", str(tmp_path / "t.rmeta"), "tests/api.rs"]):
            subprocess.run([rustc, "--edition=2021", "--emit=metadata", *args], cwd=repo, check=True, capture_output=True, timeout=60)
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    assert {(s.split(":")[1], t.split(":")[1]) for s, t in _calls(load_graph(db.parent))} == {
        ("crypto", "make_pair"), ("resume", "make_pair"), ("all", "near"), ("all", "deep"), ("all", "given"),
        ("near", "make_pair"), ("deep", "make_pair"), ("given", "make_pair")}


def test_discover_crates() -> None:
    manifests = {
        "": {"workspace": {"members": ["crates/*"], "dependencies": {"core-x": {"path": "x", "package": "real-core"}}},
             "package": {"name": "tool"}, "bin": [{"name": "tl", "path": "cli/main.rs"}]},
        "crates/lib-a": {"package": {"name": "lib-a"}, "lib": {"name": "liba"},
                         "dependencies": {"core-x": {"workspace": True}, "serde": "1"},
                         "dev-dependencies": {"renamed": {"package": "orig", "version": "1"}}},
    }
    files = {"cli/main.rs", "build.rs", "crates/lib-a/src/lib.rs", "crates/lib-a/src/bin/extra.rs",
             "crates/lib-a/src/bin/multi/main.rs", "crates/lib-a/tests/it.rs", "crates/lib-a/examples/demo.rs",
             "crates/lib-a/benches/speed.rs", "crates/lib-a/src/main.rs"}
    crates = {(c.name, c.kind, c.root) for c in discover_crates(manifests, files)}
    assert crates == {
        ("tl", "bin", "cli/main.rs"), ("build_script_build", "build", "build.rs"),
        ("liba", "lib", "crates/lib-a/src/lib.rs"), ("lib_a", "bin", "crates/lib-a/src/main.rs"),
        ("extra", "bin", "crates/lib-a/src/bin/extra.rs"), ("multi", "bin", "crates/lib-a/src/bin/multi/main.rs"),
        ("it", "test", "crates/lib-a/tests/it.rs"), ("demo", "example", "crates/lib-a/examples/demo.rs"),
        ("speed", "bench", "crates/lib-a/benches/speed.rs"),
    }
    by_name = {c.name: c for c in discover_crates(manifests, files)}
    assert by_name["liba"].deps == {"core_x": "real-core", "serde": "serde", "renamed": "orig"}
    assert by_name["extra"].deps["liba"] == "lib-a"  # a package's bins see its lib


def test_owns_norm_and_args() -> None:
    p = RustPlugin()
    assert p.owns("src/lib.rs") and p.owns("crates/a/src/vendor/x.rs")
    assert not any(p.owns(x) for x in ("target/debug/build/x.rs", "vendor/serde/src/lib.rs", "src/lib.py"))
    assert _norm("From < io :: Error >") == "From<io.Error>"
    assert _args('err1, "[", r#"]("#, \'[\', |a: u8, b: u8| a + b,') == ['err1', '"["', 'r#"]("#', "'['", "|a: u8",
                                                                      "b: u8| a + b"]


BLOCKS = """\
use std::collections::HashMap;
#[derive(PartialEq, Eq, Hash, Default)] pub struct Key;
impl Key { pub fn id(&self) -> u8 { 1 } }
#[derive(Default)] pub struct Order;
impl Order { pub fn id(&self) -> u8 { 2 } pub fn key(&self) -> Key { Key } }
fn close() -> u8 { 3 }
pub fn block(o: Order) -> u8 { { let o = Key; drop(o); } o.id() }  // Order.id
pub fn inside(o: Order) -> u8 { { let o = o.key(); o.id() } }  // Order.key Key.id
pub fn nested(o: Order) -> u8 { { let o = Key; { let o = Order; drop(o); } o.id() } }  // Key.id
pub fn twice(o: Order) -> u8 { { let o = o.key(); let o = (o, 1); drop(o); } o.id() }  // Order.key Order.id
pub fn same_block(o: Order) -> u8 { let o = o.key(); o.id() }  // Order.key Key.id
pub fn condition(o: Order, k: bool) -> u8 { if k { let o = Key; drop(o); } else { let o = Key; drop(o); } o.id() }  // Order.id
pub fn arm(o: Order, k: u8) -> u8 { match k { 0 => { let o = Key; drop(o); } _ => {} } o.id() }  // Order.id
pub fn loops(o: Order) -> u8 { for _ in 0..1 { let o = Key; drop(o); } while o.id() > 9 { let o = Key; drop(o); } o.id() }  // Order.id
pub fn closure(o: Order) -> u8 { let f = || { let o = Key; drop(o); }; f(); o.id() }  // Order.id
pub fn unsafely(o: Order) -> u8 { unsafe { let o = Key; drop(o); } o.id() }  // Order.id
pub fn or_else(o: Order, k: Option<Key>) -> u8 { { let Some(o) = k else { return 0 }; drop(o); } o.id() }  // Order.id
pub fn value(o: Order) -> u8 { let n = { let o = Key; o.id() }; n + o.id() }  // Key.id Order.id
pub fn in_macro(o: Order) -> u8 { println!("{}", { let o = Key; o.id() }); o.id() }  // Key.id Order.id
pub fn function(k: bool) -> u8 { if k { let close = 1; return close; } close() }  // close
pub fn second(mut m: HashMap<Key, Order>) { m.retain(|_, o| o.id() > 1); }  // Order.id
pub fn second_typed() -> u8 { let f = |_, o: Order| o.id(); f(1, Order) }  // Order.id
pub fn lives_on(k: Option<Key>) -> u8 { let o = Order; drop(o); let Some(o) = k else { return 0 }; drop(1); o.id() }  // Key.id
pub fn two_deep(o: Order) -> u8 { { let o = Key; { let o = Order; { let o = Key; drop(o); } o.key(); } o.id(); } o.key(); 1 }  // Order.key Key.id
pub fn awaited(o: Order) -> u8 { let f = async { let o = Key; drop(o); }; let g = async move { let o = Key; drop(o); }; drop((f, g)); o.id() }  // Order.id
pub fn labelled(o: Order) -> u8 { let n = 'a: { let o = Key; if o.id() > 0 { break 'a 1; } 2 }; o.key(); n }  // Key.id Order.key
pub fn constant(o: Order) -> u8 { let n = const { let o = 1; o }; o.id() + n }  // Order.id
pub fn inner(o: Order) -> u8 { fn helper(o: Key) -> u8 { let o = o; o.id() } { let o = Key; helper(o); } o.id() }  // inner.helper Order.id
pub fn in_a_closure(o: Order) -> u8 { let f = |o: Key| { { let o = Order; o.key(); } o.id() }; f(Key); o.key(); 1 }  // Order.key Key.id
pub fn places(all: Vec<(Order, (u8, u8), Key)>) { all.iter().map(|(o, _, k)| (1, (o, 2), k)).for_each(|(_, (o, _), k)| { o.key(); k.id(); }); }  // Order.key Key.id
pub trait Third { fn third(&self, _: Key, o: Order) -> u8 { o.id() } }
pub fn to_the_end(o: Order) -> u8 { let k = o.key(); { let k = 1; drop(k); } if k.id() > 1 { let k = Order; drop(k); } k.id() }  // Order.key Key.id
"""


def test_a_name_ends_with_its_block_and_an_unnamed_parameter_has_its_place(tmp_path: Path) -> None:
    rustc = shutil.which("rustc")
    if rustc:
        (tmp_path / "judge.rs").write_text(BLOCKS)
        subprocess.run([rustc, "--edition=2021", "--crate-type=lib", "--emit=metadata", "--out-dir", str(tmp_path), str(tmp_path / "judge.rs")],
                       check=True, capture_output=True, timeout=60)
    graph = build_graph(tmp_path / "repo", {"Cargo.toml": '[package]\nname = "blocks"\nversion = "0.1.0"\nedition = "2021"\n', "src/lib.rs": BLOCKS})
    expected = {m[1]: set(m[2].split()) for m in re.finditer(r"^pub fn (\w+).*// (.+)$", BLOCKS, re.M)}
    found: dict[str, set[str]] = {name: set() for name in expected}
    calls = [(source.split(":")[1], target.split(":")[1]) for source, target in _calls(graph)]
    for source, target in calls:
        found.get(source, set()).add(target)
    assert found == expected
    assert {("inner.helper", "Key.id"), ("Third.third", "Order.id")} <= set(calls)
    close = graph.get_node("src/lib.rs:close:Function")
    assert close is not None and (close.metadata or {})["dead_status"] == "alive"
