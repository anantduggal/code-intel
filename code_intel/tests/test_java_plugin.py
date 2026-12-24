"""Java plug-in (L1 symbols, L2 imports): a construct matrix on a synthetic shop project, the build rules, `check`,
dead code staying quiet while calls are untraced, and the build without the grammar."""

from __future__ import annotations

import importlib.util
import subprocess
import textwrap
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType, NodeKind
from code_intel.graph_diff import load_graph
from pipeline.languages.java import (
    JavaImport,
    JavaPlugin,
    annotation_name,
    erase,
    external_package,
    is_test_path,
    parse_import,
)

needs_grammar = pytest.mark.skipif(importlib.util.find_spec("tree_sitter_java") is None,
                                   reason="tree-sitter-java not installed")

MAIN = "src/main/java/com/example/shop"
FILES = {
    "pom.xml": "<project><modelVersion>4.0.0</modelVersion></project>\n",
    f"{MAIN}/cart/Cart.java": """
        package com.example.shop.cart;

        import java.util.ArrayList;
        import java.util.List;

        /**
         * A cart of products.
         */
        @Deprecated
        public final class Cart<T extends Item> implements Iterable<T>, Comparable<Cart<T>> {
            public static final int MAX_ITEMS = 50, MIN_ITEMS = 1;
            private static final String DEFAULT_CURRENCY = "EUR";
            static int counter;
            private final List<T> items = new ArrayList<>();

            static { counter = 0; }

            public Cart() { this(MAX_ITEMS); }

            Cart(int capacity) { super(); }

            @Override
            public java.util.Iterator<T> iterator() { return items.iterator(); }

            public void add(T item) { items.add(item); }

            public void add(T item, int quantity) { for (int i = 0; i < quantity; i++) add(item); }

            protected <R> List<R> map(java.util.function.Function<? super T, R> f) {
                Runnable r = new Runnable() { @Override public void run() { } };
                class Local { void helper() { } }
                return new ArrayList<>();
            }

            public int compareTo(Cart<T> other) { return 0; }

            /** Checkout state. */
            public enum State {
                OPEN,
                CLOSED { @Override String label() { return "closed"; } };

                String label() { return "open"; }
            }

            interface Listener {
                int PRIORITY = 3;
                void onAdd(Item item);
                default void onClear() { }
                class Adapter implements Listener { public void onAdd(Item item) { } }
            }

            record Line(String sku, int quantity) {
                Line { if (quantity < 0) throw new IllegalArgumentException(); }
                static Line of(String sku) { return new Line(sku, 1); }
            }

            @interface Audited { String value() default ""; }

            static class Totals {
                class Breakdown { }
                long sum(long... parts) { return 0; }
                long sum(java.util.Map<String, java.util.List<Long>> byOrder, int[] weights) { return 0; }
            }
        }
    """,
    f"{MAIN}/cart/Item.java": """
        package com.example.shop.cart;

        public interface Item extends Comparable<Item>, java.io.Serializable {
            String sku();
        }
    """,
    f"{MAIN}/orders/OrderService.java": """
        package com.example.shop.orders;

        import com.example.shop.cart.Cart;

        public class OrderService {
            public void placeOrder(Cart<?> cart) { }
            private void audit() { }
        }
    """,
    f"{MAIN}/checkout/Checkout.java": """
        package com.example.shop.checkout;

        import com.example.shop.cart.Cart;
        import com.example.shop.cart.Cart.State;
        import static com.example.shop.cart.Cart.MAX_ITEMS;
        import com.example.shop.orders.*;
        import com.example.shop.cart.*;
        import java.util.List;
        import java.util.*;
        import static org.junit.jupiter.api.Assertions.assertTrue;

        public class Checkout {
            OrderService service;
            List<Cart<?>> carts;
            State state = State.OPEN;
        }
    """,
    f"{MAIN}/pricing/Pricing.java": """
        package com.example.shop.pricing;

        import com.example.shop.cart.Cart;
        import com.example.shop.cart.Item;
        import static com.example.shop.pricing.Discounts.percent;

        public class Pricing extends BasePricing implements Rule {
            private final Discounts discounts = new Discounts();
            private Item lastItem;
            static final double RATE = Discounts.rate();

            public Pricing() { this(0); }

            public Pricing(int floor) { super(floor); }

            public double total(Cart<?> cart, int qty) {
                double sum = base(qty);
                sum += discounts.apply(sum);
                sum += percent(qty);
                var d = Discounts.create();
                d.apply(1);
                lastItem.sku();
                helper();
                this.helper();
                Runnable r = () -> helper();
                new Thread(new Runnable() { public void run() { check(); } });
                for (Item it : cart.items()) { it.sku(); }
                unknownThing.go();
                return sum + discounts.chain().apply(2.0);
            }

            private void helper() { }

            public boolean check() { return true; }

            void audit() {
                Rule rule = this;
                rule.weight();
                super.base(2);
            }
        }
    """,
    f"{MAIN}/pricing/BasePricing.java": """
        package com.example.shop.pricing;

        public abstract class BasePricing {
            protected BasePricing(int floor) { }

            protected double base(int qty) { return qty; }
        }
    """,
    f"{MAIN}/pricing/Rule.java": """
        package com.example.shop.pricing;

        public interface Rule {
            boolean check();

            default int weight() { return 1; }
        }
    """,
    f"{MAIN}/pricing/Discounts.java": """
        package com.example.shop.pricing;

        public class Discounts {
            public static double rate() { return 0.1; }

            public static Discounts create() { return new Discounts(); }

            public static double percent(int qty) { return qty / 100.0; }

            public double apply(double amount) { return amount; }

            public double apply(int units) { return units; }

            public Discounts chain() { return this; }
        }
    """,
    f"{MAIN}/pricing/Overloads.java": """
        package com.example.shop.pricing;

        import java.util.List;

        public class Overloads<T extends CharSequence> {
            T label;
            void take(int x) { }
            void take(double x) { }
            void take(Object x) { }
            void take(String s) { }
            void name(StringBuilder sb) { }
            void name(CharSequence cs) { }
            <B extends Appendable> void out(B buf) { }
            void out(StringBuffer buf) { }
            void many(int... xs) { }
            void many(int a, int b) { }
            void tie(List<String> a) { }
            void tie(Object[] a) { }

            void run(Object o, CharSequence cs, StringBuilder sb, List<String> names, Appendable app) {
                take(1);
                take(1L);
                take(o);
                take("s");
                take(label);
                name(cs);
                name(sb);
                out(app);
                many(1, 2);
                many(1, 2, 3);
                tie(names);
            }

            void unknown() {
                tie(mystery());
            }
        }
    """,
    f"{MAIN}/orders/package-info.java": "/** Orders. */\npackage com.example.shop.orders;\n",
    f"{MAIN}/checkout/Generated.java": "// Code generated by a tool. DO NOT EDIT.\npackage com.example.shop.checkout;\n\npublic class Generated { void thing() { } }\n",
    "src/test/java/com/example/shop/orders/OrderServiceTest.java": """
        package com.example.shop.orders;

        import org.junit.jupiter.api.BeforeEach;
        import org.junit.jupiter.api.Test;

        class OrderServiceTest {
            @BeforeEach void setUp() { }
            @Test void placesOrder() { new OrderService().placeOrder(null); }
            private void helper() { }
        }
    """,
    "Main.java": """
        public class Main {
            public static void main(String[] args) { }
        }
    """,
}


def _repo(root: Path) -> Path:
    repo = root / "shop"
    for rel, src in FILES.items():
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
    if importlib.util.find_spec("tree_sitter_java") is None:
        pytest.skip("tree-sitter-java not installed")
    root = tmp_path_factory.mktemp("java")
    repo = _repo(root)
    db = root / "out" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return repo, db, load_graph(db.parent)


CART = f"{MAIN}/cart/Cart.java"


def _ids(g) -> set[str]:
    return {n.id for n in g.iter_nodes()}


@needs_grammar
def test_type_kinds_nesting_and_spans(built) -> None:
    _repo_path, _db, g = built
    ids = _ids(g)
    for nid in (
        f"{CART}:Cart:Class",
        f"{CART}:Cart.State:Enum",
        f"{CART}:Cart.Listener:Interface",
        f"{CART}:Cart.Listener.Adapter:Class",  # a type nested in a nested interface
        f"{CART}:Cart.Line:Class",
        f"{CART}:Cart.Audited:Interface",
        f"{CART}:Cart.Totals.Breakdown:Class",
        f"{MAIN}/cart/Item.java:Item:Interface",
        "Main.java:Main:Class",  # default package
    ):
        assert nid in ids, nid
    cart = g.get_node(f"{CART}:Cart:Class")
    assert cart.qualified_name == "com.example.shop.cart:Cart"
    assert (cart.start_line, cart.end_line) == (9, 64)  # from the annotation to the closing brace
    assert cart.metadata["name_line"] == 10
    assert cart.docstring == "A cart of products."
    assert cart.decorators == ["@Deprecated"]
    assert cart.metadata["interfaces"] == ["Iterable<T>", "Comparable<Cart<T>>"]
    assert cart.metadata["type_parameters"] == "<T extends Item>"
    assert cart.source.startswith("@Deprecated\npublic final class Cart") and cart.source.endswith("Comparable<Cart<T>>")
    assert g.get_node(f"{CART}:Cart.Line:Class").metadata["record"] is True
    assert g.get_node(f"{CART}:Cart.Audited:Interface").metadata["annotation_type"] is True
    assert g.get_node(f"{MAIN}/cart/Item.java:Item:Interface").metadata["interfaces"] == [
        "Comparable<Item>", "java.io.Serializable"]
    assert g.get_node(f"{CART}:Cart.State:Enum").docstring == "Checkout state."
    assert g.get_node("Main.java:Main:Class").qualified_name == "Main"


@needs_grammar
def test_members_overloads_and_constants(built) -> None:
    _repo_path, _db, g = built
    ids = _ids(g)
    for nid in (
        f"{CART}:Cart.iterator:Method",
        f"{CART}:Cart.Cart():Method",  # overloaded constructors carry their erased parameter types
        f"{CART}:Cart.Cart(int):Method",
        f"{CART}:Cart.add(T):Method",
        f"{CART}:Cart.add(T,int):Method",
        f"{CART}:Cart.map:Method",
        f"{CART}:Cart.State.label:Method",
        f"{CART}:Cart.Listener.onAdd:Method",
        f"{CART}:Cart.Listener.onClear:Method",
        f"{CART}:Cart.Line.Line:Method",  # compact constructor
        f"{CART}:Cart.Line.of:Method",
        f"{CART}:Cart.Audited.value:Method",  # annotation element
        f"{CART}:Cart.Totals.sum(long...):Method",
        f"{CART}:Cart.Totals.sum(Map,int[]):Method",
        f"{CART}:Cart.MAX_ITEMS:Constant",
        f"{CART}:Cart.MIN_ITEMS:Constant",  # second declarator of one declaration
        f"{CART}:Cart.DEFAULT_CURRENCY:Constant",
        f"{CART}:Cart.State.OPEN:Constant",
        f"{CART}:Cart.State.CLOSED:Constant",
        f"{CART}:Cart.Listener.PRIORITY:Constant",  # interface fields are implicitly static final
    ):
        assert nid in ids, nid
    names = {n.name for n in g.iter_nodes() if n.file_path == CART}
    # instance and non-final static fields are not symbols; nor are local and anonymous classes or their methods
    assert not names & {"items", "counter", "run", "Local", "helper"}
    # the label() override in CLOSED's body belongs to an anonymous class: only the enum's own label() is a symbol
    assert sum(1 for n in g.iter_nodes() if n.file_path == CART and n.name == "label") == 1
    ctor = g.get_node(f"{CART}:Cart.Cart(int):Method")
    assert ctor.metadata["constructor"] is True and ctor.metadata["visibility"] == "package"
    assert ctor.qualified_name == "com.example.shop.cart:Cart.Cart(int)" and ctor.parameters == "(int capacity)"
    add = g.get_node(f"{CART}:Cart.add(T,int):Method")
    assert add.metadata["returns"] == "void" and add.metadata["exported"] is True
    assert g.get_node(f"{CART}:Cart.map:Method").metadata["visibility"] == "protected"
    assert g.get_node(f"{CART}:Cart.Listener.onAdd:Method").metadata["visibility"] == "public"  # interface member
    assert g.get_node(f"{CART}:Cart.State.OPEN:Constant").metadata["enum_constant"] is True
    min_items = g.get_node(f"{CART}:Cart.MIN_ITEMS:Constant")
    assert min_items.start_line == min_items.end_line == 11
    assert g.get_node(f"{CART}:Cart.iterator:Method").decorators == ["@Override"]


@needs_grammar
def test_defines_tree(built) -> None:
    _repo_path, _db, g = built
    defines = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == EdgeType.DEFINES}
    assert (f"{CART}:Cart.java:File", f"{CART}:Cart:Class") in defines
    assert (f"{CART}:Cart:Class", f"{CART}:Cart.add(T):Method") in defines
    assert (f"{CART}:Cart:Class", f"{CART}:Cart.State:Enum") in defines
    assert (f"{CART}:Cart.State:Enum", f"{CART}:Cart.State.OPEN:Constant") in defines
    assert (f"{CART}:Cart.Totals:Class", f"{CART}:Cart.Totals.Breakdown:Class") in defines
    java_symbols = {n.id for n in g.iter_nodes()
                    if (n.metadata or {}).get("language") == "java" and n.kind != NodeKind.EXTERNAL_MODULE}
    assert java_symbols and java_symbols <= {t for _s, t in defines}  # every symbol has a parent


@needs_grammar
def test_tests_generated_files_and_package_info(built) -> None:
    _repo_path, _db, g = built
    test_file = "src/test/java/com/example/shop/orders/OrderServiceTest.java"
    assert g.get_node(f"{test_file}:OrderServiceTest.placesOrder:Method").is_test
    assert g.get_node(f"{test_file}:OrderServiceTest.setUp:Method").decorators == ["@BeforeEach"]
    assert not g.get_node(f"{MAIN}/orders/OrderService.java:OrderService.placeOrder:Method").is_test
    assert not any(n.file_path.endswith("Generated.java") and n.kind != NodeKind.FILE for n in g.iter_nodes())
    assert f"{MAIN}/orders/package-info.java:package-info.java:File" in _ids(g)


@needs_grammar
def test_dead_code_leaves_java_alone_until_its_roots_are_known(built) -> None:
    _repo_path, _db, g = built
    java = [n for n in g.iter_nodes() if (n.metadata or {}).get("language") == "java" and n.kind != NodeKind.EXTERNAL_MODULE]
    assert java and all(n.metadata["calls_traced"] is True and n.metadata["dead_code_roots"] is False for n in java)
    assert not any("dead_status" in n.metadata for n in java)  # entry points/overrides not modelled yet (L4)


@needs_grammar
def test_check_passes(built) -> None:
    _repo_path, db, _g = built
    res = CliRunner().invoke(cli, ["check", "--db", str(db)])
    assert res.exit_code == 0, res.output


def test_build_without_the_grammar_skips_java(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "tree_sitter_java" else real(name, *a))
    assert not JavaPlugin().available()
    repo = _repo(tmp_path)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--verbose"])
    assert res.exit_code == 0, res.output
    assert "Language java skipped: its grammar is not installed" in res.output
    g = load_graph(db.parent)
    # no available plug-in owns .java, so the walk leaves the files out too (as for any unindexed extension)
    assert not any(n.file_path.endswith(".java") for n in g.iter_nodes())


@needs_grammar
def test_no_language_java_and_incremental_falls_back_on_java_changes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    db = tmp_path / "o" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--no-language", "java"])
    assert res.exit_code == 0
    assert not any((n.metadata or {}).get("language") == "java" for n in load_graph(db.parent).iter_nodes())
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    svc = repo / MAIN / "orders" / "OrderService.java"
    svc.write_text(svc.read_text().replace("private void audit() { }", "private void audit() { }\n    void refund() { }"))
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    "commit", "-qam", "refund"], cwd=repo, check=True)
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--verbose"])
    assert res.exit_code == 0, res.output
    assert "without incremental support" in res.output
    assert f"{MAIN}/orders/OrderService.java:OrderService.refund:Method" in _ids(load_graph(db.parent))


@pytest.mark.parametrize("raw, erased", [
    ("int", "int"), ("T", "T"), ("String[]", "String[]"), ("java.util.Map<String, java.util.List<Long>>", "Map"),
    ("List<? extends Item>", "List"), ("@Nullable String", "String"), ("Map.Entry<K, V>", "Entry"),
])
def test_erase(raw: str, erased: str) -> None:
    assert erase(raw) == erased


@pytest.mark.parametrize("path, expected", [
    ("src/test/java/com/example/CartTest.java", True), ("src/integrationTest/java/x/Checkout.java", True),
    ("cart/src/testFixtures/java/x/Fake.java", True), ("src/main/java/x/TestData.java", True),
    ("src/main/java/x/CartIT.java", True), ("src/main/java/x/Cart.java", False),
    ("src/main/java/x/attestation/Proof.java", False), ("src/main/java/x/Contest.java", False),
])
def test_is_test_path(path: str, expected: bool) -> None:
    assert is_test_path(path) is expected


def test_annotation_name() -> None:
    assert annotation_name("@org.junit.jupiter.api.Test") == "Test"
    assert annotation_name('@RequestMapping("/orders")') == "RequestMapping"
    assert annotation_name("@ Override") == "Override"


@needs_grammar
def test_nul_bytes_in_string_literals_still_parse() -> None:
    # fuzzing inputs keep raw NUL bytes in string literals; tree-sitter would stop reading at the first one
    src = b'package com.example.shop;\nclass FuzzInput {\n  String s = "a\x00\x00b";\n  void check() { }\n}\n'
    facts = JavaPlugin().extract(src)
    assert facts.package == "com.example.shop" and not facts.has_error
    assert [(d.name, d.name_node.start_point[0] + 1) for d in facts.defs] == [("FuzzInput", 2), ("check", 4)]


CHECKOUT = f"{MAIN}/checkout/Checkout.java"


def _imports(g) -> dict[tuple[str, str], dict]:
    return {(e.source_id.rsplit(":", 2)[0], e.target_id): e.metadata for e in g.iter_edges() if e.type == EdgeType.IMPORTS
            and (e.metadata or {}).get("language") == "java"}


@needs_grammar
def test_imports_bind_files_of_the_types_they_name(built) -> None:
    _repo_path, _db, g = built
    imports = _imports(g)
    cart_file = f"{CART}:Cart.java:File"
    # single-type, nested type, static member and on-demand (cart.* names Cart) imports of one file: one edge
    meta = imports[(CHECKOUT, cart_file)]
    assert meta["names"] == ["com.example.shop.cart.Cart", "com.example.shop.cart.Cart.State",
                             "com.example.shop.cart.Cart.MAX_ITEMS", "com.example.shop.cart"]
    assert meta["static"] is False and meta["on_demand"] is False and meta["line"] == 3
    # on-demand: only the files of the package whose types the importer mentions (not package-info, not the test)
    orders = {t for (s, t) in imports if s == CHECKOUT and t.startswith(f"{MAIN}/orders/")}
    assert orders == {f"{MAIN}/orders/OrderService.java:OrderService.java:File"}
    assert imports[(CHECKOUT, f"{MAIN}/orders/OrderService.java:OrderService.java:File")]["on_demand"] is True
    # cart.* names Cart (already bound) but not Item: no edge to Item.java
    assert (CHECKOUT, f"{MAIN}/cart/Item.java:Item.java:File") not in imports
    # outside the repository: one ExternalModule per package
    assert (CHECKOUT, "<external>:java.util:ExternalModule") in imports
    assert (CHECKOUT, "<external>:org.junit.jupiter.api:ExternalModule") in imports
    assert (f"{MAIN}/orders/OrderService.java", cart_file) in imports
    assert g.get_node("<external>:java.util:ExternalModule").kind == NodeKind.EXTERNAL_MODULE
    assert not any(s == t.rsplit(":", 2)[0] for (s, t) in imports)  # never a file to itself


@pytest.mark.parametrize("src, expected", [
    ("import java.util.List;", JavaImport("java.util.List", False, False, 1)),
    ("import java.util.*;", JavaImport("java.util", False, True, 1)),
    ("import static java.util.Objects.requireNonNull;", JavaImport("java.util.Objects.requireNonNull", True, False, 1)),
    ("import static org.junit.Assert.*;", JavaImport("org.junit.Assert", True, True, 1)),
    ("import java.util . /* why */ Map;", JavaImport("java.util.Map", False, False, 1)),
])
def test_parse_import(src: str, expected: JavaImport) -> None:
    assert parse_import(src, 1) == expected


@pytest.mark.parametrize("name, static, on_demand, package", [
    ("java.util.List", False, False, "java.util"), ("java.util", False, True, "java.util"),
    ("org.junit.jupiter.api.Assertions.assertTrue", True, False, "org.junit.jupiter.api"),
    ("org.junit.Assert", True, True, "org.junit"), ("lowercase.pkg.thing", False, False, "lowercase.pkg"),
])
def test_external_package(name: str, static: bool, on_demand: bool, package: str) -> None:
    assert external_package(JavaImport(name, static, on_demand, 1)) == package


PRICING = "com.example.shop.pricing:"


def _calls(g) -> dict[tuple[str, str], dict]:
    """(caller, callee) -> the first edge of the pair."""
    out: dict[tuple[str, str], dict] = {}
    for e in g.iter_edges():
        if e.type == EdgeType.CALLS and (e.metadata or {}).get("language") == "java":
            pair = g.get_node(e.source_id).qualified_name, g.get_node(e.target_id).qualified_name
            out.setdefault(pair, {**e.metadata, "confidence": e.confidence})
    return out


@needs_grammar
def test_call_matrix(built) -> None:
    _repo_path, _db, g = built
    calls = _calls(g)
    p, total = PRICING, PRICING + "Pricing.total"
    expect = {
        (p + "Pricing.Pricing()", p + "Pricing.Pricing(int)"): ("same_file", "constructor"),  # this(...)
        (p + "Pricing.Pricing(int)", p + "BasePricing.BasePricing"): ("import_resolved", "constructor"),  # super(...)
        (p + "Pricing.RATE", p + "Discounts.rate"): ("import_resolved", "static"),  # constant initializer
        (total, p + "BasePricing.base"): ("receiver_method", "bare"),  # inherited, implicit this
        (total, p + "Discounts.apply(double)"): ("receiver_method", "receiver"),  # field receiver, double argument
        (total, p + "Discounts.apply(int)"): ("receiver_method", "receiver"),  # var typed by create()'s return, 1
        (total, p + "Discounts.percent"): ("import_resolved", "static_import"),
        (total, p + "Discounts.create"): ("import_resolved", "static"),
        (total, p + "Discounts.chain"): ("receiver_method", "receiver"),
        (total, "com.example.shop.cart:Item.sku"): ("receiver_method", "receiver"),  # interface-typed field, for-each
        (total, p + "Pricing.helper"): ("same_file", "bare"),  # bare, this., inside a lambda
        (total, p + "Pricing.check"): ("same_file", "bare"),  # bare call inside an anonymous Runnable
        (p + "Pricing.audit", p + "Rule.weight"): ("receiver_method", "receiver"),  # interface default method
        (p + "Pricing.audit", p + "BasePricing.base"): ("receiver_method", "receiver"),  # super.base(...)
    }
    for pair, (tier, via) in expect.items():
        got = calls.get(pair)
        assert got is not None, pair
        assert (got["resolution_tier"], got["via"]) == (tier, via), (pair, got)
    from_total = {t for (s, t) in calls if s == total}
    assert from_total == {t for (s, t) in expect if s == total}  # nothing for Thread, Runnable, unknownThing
    # the implicit constructor of Discounts is not a symbol: `new Discounts()` links nothing
    assert not any(t.endswith("Discounts.Discounts") for (_s, t) in calls)


@needs_grammar
def test_java_symbols_join_communities_once_calls_exist(built) -> None:
    _repo_path, _db, g = built
    members = {e.source_id for e in g.iter_edges() if e.type == EdgeType.MEMBER_OF}
    assert f"{MAIN}/pricing/Pricing.java:Pricing.total:Method" in members


@needs_grammar
def test_overload_resolution_follows_java(built) -> None:
    """JLS 15.12.2 as modelled: widening before boxing, fixed arity before varargs, the most specific overload,
    JDK supertypes known exactly, a type variable typed by its bound, and no edge for a tie unknown types leave."""
    _repo_path, _db, g = built
    o = PRICING + "Overloads."
    calls = _calls(g)
    from_run = {t for (s, t) in calls if s == o + "run"}
    assert from_run == {o + "take(int)",  # take(1)
                        o + "take(double)",  # take(1L): widening long -> double beats boxing to Object
                        o + "take(Object)",  # take(o), and take(label): T's bound CharSequence is not a String
                        o + "take(String)",
                        o + "name(CharSequence)",  # a CharSequence is not a StringBuilder
                        o + "name(StringBuilder)",  # the most specific of the two
                        o + "out(B)",  # an Appendable is not a StringBuffer; B extends Appendable takes it
                        o + "many(int,int)",  # many(1, 2): fixed arity wins over varargs
                        o + "many(int...)",  # many(1, 2, 3)
                        o + "tie(List)"}
    assert not any(s == o + "unknown" for (s, _t) in calls)  # tie(mystery()): List vs Object[] stays tied
