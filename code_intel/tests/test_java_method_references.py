"""Java method references are calls (decision 0059): `this::m`, `super::m`, `Type::m`, `expr::m` and `Type::new`
link to what they name, through the receiver, like a written call. Their arguments are not written, so an overloaded
name links nothing. An edge only method references make carries `via: method_reference`."""

from __future__ import annotations

import textwrap

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.test_java_plugin import _calls, needs_grammar
from pipeline.build import build_languages, legacy_plans
from pipeline.languages import load_plugins

PKG = "src/main/java/com/example/shop/orders"
FILES = {
    f"{PKG}/Orders.java": """
        package com.example.shop.orders;

        import java.util.List;
        import java.util.function.Function;
        import java.util.function.Supplier;

        public class Orders extends Ledger {
            private final Pricer pricer = new Pricer();

            public Orders() {
            }

            public Orders(int capacity) {
            }

            void each(List<String> skus) {
                skus.forEach(this::add);
                skus.forEach(super::audit);
                skus.stream().map(Pricer::label);
                skus.forEach(pricer::quote);
                Supplier<Ledger> ledger = Ledger::new;
                Function<Integer, Orders> orders = Orders::new;
                skus.forEach(pricer::price);
                skus.forEach(String::trim);
            }

            void add(String sku) {
            }

            void tally(List<String> skus) {
                skus.forEach(this::add);
                add("x");
            }
        }
    """,
    f"{PKG}/Ledger.java": """
        package com.example.shop.orders;

        public class Ledger {
            public Ledger() {
            }

            void audit(String sku) {
            }
        }
    """,
    f"{PKG}/Pricer.java": """
        package com.example.shop.orders;

        public class Pricer {
            static String label(String sku) {
                return sku;
            }

            void quote(String sku) {
            }

            void price(String sku) {
            }

            void price(int cents) {
            }
        }
    """,
}
SHOP = "com.example.shop.orders:"
EACH, TALLY = SHOP + "Orders.each", SHOP + "Orders.tally"


@pytest.fixture
def calls(git_repo) -> dict[tuple[str, str], dict]:
    """The CALLS edges of the three files above, by (caller, callee) qualified name."""
    repo = git_repo("shop")
    for rel, src in FILES.items():
        repo.write(rel, textwrap.dedent(src).lstrip())
    repo.commit("init")
    return _calls(build_languages(legacy_plans(repo.path, None, load_plugins(), disabled=set())).graph)


@needs_grammar
def test_a_method_reference_is_a_call_through_its_receiver(calls) -> None:
    """Each form resolves as a written call of it would, and keeps that call's tier."""
    expect = {
        (EACH, SHOP + "Orders.add"): "same_file",  # this::add
        (EACH, SHOP + "Ledger.audit"): "receiver_method",  # super::audit, inherited from another file
        (EACH, SHOP + "Pricer.label"): "import_resolved",  # Pricer::label, static through the type name
        (EACH, SHOP + "Pricer.quote"): "receiver_method",  # pricer::quote, through a typed field
        (EACH, SHOP + "Ledger.Ledger"): "import_resolved",  # Ledger::new, its one constructor
    }
    got = {pair: calls[pair]["resolution_tier"] for pair in expect if pair in calls}
    assert got == expect


@needs_grammar
def test_with_no_written_arguments_an_overloaded_name_links_nothing(calls) -> None:
    """`pricer::price` names price(String) and price(int), and `Orders::new` two constructors: neither is guessed."""
    from_each = {t for (s, t) in calls if s == EACH}
    assert not any(t.startswith((SHOP + "Pricer.price", SHOP + "Orders.Orders")) for t in from_each)


@needs_grammar
def test_a_reference_to_a_type_the_repository_lacks_links_nothing(calls) -> None:
    """`String::trim` is the JDK's, as `skus.forEach(..)` is: counted, never linked."""
    assert {t for (s, t) in calls if s == EACH} == {
        SHOP + "Orders.add",
        SHOP + "Ledger.audit",
        SHOP + "Pricer.label",
        SHOP + "Pricer.quote",
        SHOP + "Ledger.Ledger",
    }


@needs_grammar
def test_each_call_and_each_reference_has_an_edge_that_says_which_it_is_and_where(git_repo) -> None:
    repo = git_repo("lines")
    source = """\
    package shop;

    class Orders {
        void add(String sku) { }
        void run(java.util.List<String> skus) {
            skus.forEach(this::add);
            add("a");
            add("b"); add("c");
        }
    }
    """
    repo.write("Orders.java", textwrap.dedent(source))
    repo.commit("init")
    graph = build_languages(legacy_plans(repo.path, None, load_plugins(), disabled=set())).graph
    edges = [e.metadata for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("Orders.add:Method")]
    assert sorted((m["call_at"], m["via"]) for m in edges) == [
        ([6, 27], "method_reference"),
        ([7, 8], "bare"),
        ([8, 8], "bare"),
        ([8, 18], "bare"),
    ]
