"""Precise mode (code_intel/scip): a SCIP index's call edges laid over the tree-sitter graph, site by site.

The indexes here are written by hand, at the exact positions a SCIP indexer would report, so no indexer is needed.
"""

from __future__ import annotations

import logging
import textwrap
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import USED_ON_VALUE, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.models import Edge, Node
from code_intel.scip.decode import DEFINITION, Document, Occurrence, ScipIndex
from code_intel.scip.overlay import OverlayStats, apply_scip_overlay
from code_intel.tests.graph_fixture import build_python_graph
from pipeline.build import POST_CALLS
from pipeline.invariants import CALL_RESOLUTION_TIERS

SOURCES = {
    "shop/__init__.py": "",
    "shop/cart.py": textwrap.dedent("""\
        class Cart:
            def total(self):
                return 0

            @property
            def size(self):
                return count()

            @size.setter
            def size(self, n):
                pass


        class Invoice:
            def total(self):
                return 1


        def count():
            return 0


        class Basket:
            @overload
            def add(self, item: int) -> None: ...

            def add(self, item):
                return count()
    """),
    "shop/checkout.py": textwrap.dedent("""\
        from shop.cart import Cart


        def audit(f):
            return f


        @audit
        def checkout(cart):
            return cart.total()


        def receipt():
            cart = Cart()
            return cart.total()
    """),
    "shop/pricing.py": "def price():\n    return 2\n",
    "shop/tools.py": "def price():\n    return 3\n",
    "shop/refunds.py": textwrap.dedent("""\
        from shop.tools import price


        def price():
            return 4


        def quote():
            return price()
    """),
}
P = "scip-python python shop 0 "
SYM = {
    "Cart": P + "shop.cart/Cart#",
    "Cart.total": P + "shop.cart/Cart#total().",
    "Cart.size": P + "shop.cart/Cart#size().",
    "Invoice": P + "shop.cart/Invoice#",
    "Invoice.total": P + "shop.cart/Invoice#total().",
    "count": P + "shop.cart/count().",
    "Basket": P + "shop.cart/Basket#",
    "Basket.add": P + "shop.cart/Basket#add().",
    "audit": P + "shop.checkout/audit().",
    "checkout": P + "shop.checkout/checkout().",
    "receipt": P + "shop.checkout/receipt().",
    "tools.price": P + "shop.tools/price().",
    "quote": P + "shop.refunds/quote().",
}
CO, RF = "shop/checkout.py", "shop/refunds.py"
FILE, AUDIT, CHECKOUT, RECEIPT = f"{CO}:checkout.py:File", f"{CO}:audit:Function", f"{CO}:checkout:Function", f"{CO}:receipt:Function"
CART, CART_TOTAL, INVOICE_TOTAL = "shop/cart.py:Cart:Class", "shop/cart.py:Cart.total:Method", "shop/cart.py:Invoice.total:Method"
CART_SIZE, COUNT = "shop/cart.py:Cart.size:Method", "shop/cart.py:count:Function"
BASKET, BASKET_ADD = "shop/cart.py:Basket:Class", "shop/cart.py:Basket.add:Method"
QUOTE, LOCAL_PRICE, TOOLS_PRICE = f"{RF}:quote:Function", f"{RF}:price:Function", "shop/tools.py:price:Function"


def _occ(path: str, line: int, word: str, symbol: str, *, role: int = 0, end: int | None = None, start: int | None = None) -> Occurrence:
    """One occurrence of ``word`` on ``line`` (0-based). A definition with ``end`` gets an enclosing range from
    ``start`` (its first decorator, as scip-python reports it; default its own line) to ``end``."""
    lines = SOURCES[path].splitlines()
    text = lines[line]
    col = text.index(word)
    enclosing = (line if start is None else start, 0, end, len(lines[end])) if end is not None else None
    return Occurrence(line, col, line, col + len(word), symbol, role, enclosing)


def _index(prefix: str = "", *, ranges: bool = True) -> ScipIndex:
    """What scip-python reports for SOURCES, plus `cart` typed as Cart in checkout. ``ranges=False``: an indexer that
    records no enclosing ranges."""

    def d(path: str, line: int, word: str, symbol: str, end: int, start: int | None = None) -> Occurrence:
        return _occ(path, line, word, symbol, role=DEFINITION, end=end if ranges else None, start=start)

    cart = Document(
        prefix + "shop/cart.py",
        "python",
        [
            d("shop/cart.py", 0, "Cart", SYM["Cart"], 10),
            d("shop/cart.py", 1, "total", SYM["Cart.total"], 2),
            d("shop/cart.py", 5, "size", SYM["Cart.size"], 6, start=4),  # the getter
            _occ("shop/cart.py", 6, "count", SYM["count"]),  # count() in the getter: the graph's Cart.size spans the setter
            _occ("shop/cart.py", 8, "size", SYM["Cart.size"]),  # @size.setter: the callable is size.setter, not size
            d("shop/cart.py", 9, "size", SYM["Cart.size"], 10, start=8),  # the setter
            d("shop/cart.py", 13, "Invoice", SYM["Invoice"], 15),
            d("shop/cart.py", 14, "total", SYM["Invoice.total"], 15),
            d("shop/cart.py", 18, "count", SYM["count"], 19),
            d("shop/cart.py", 22, "Basket", SYM["Basket"], 27),
            d("shop/cart.py", 24, "add", SYM["Basket.add"], 24, start=23),  # only the @overload stub is a definition
            _occ("shop/cart.py", 26, "add", SYM["Basket.add"]),  # the real `def add(`, recorded as a reference
            _occ("shop/cart.py", 27, "count", SYM["count"]),  # belongs to the real add, which only the graph spans
        ],
    )
    checkout = Document(
        prefix + CO,
        "python",
        [
            _occ(CO, 0, "Cart", SYM["Cart"]),
            d(CO, 3, "audit", SYM["audit"], 4),
            _occ(CO, 7, "audit", SYM["audit"]),  # @audit
            d(CO, 8, "checkout", SYM["checkout"], 9, start=7),
            _occ(CO, 9, "total", SYM["Cart.total"]),  # cart.total(): the plug-in cannot type an unannotated parameter
            d(CO, 12, "receipt", SYM["receipt"], 14),
            _occ(CO, 13, "Cart", SYM["Cart"]),
            _occ(CO, 14, "total", SYM["Cart.total"]),
        ],
    )
    tools = Document(prefix + "shop/tools.py", "python", [d("shop/tools.py", 0, "price", SYM["tools.price"], 1)])
    # scip-python follows the import's binding of `price`, not the `def` that shadows it, and records that `def` line
    # as a reference to the import
    refunds = Document(
        prefix + RF,
        "python",
        [
            _occ(RF, 0, "price", SYM["tools.price"]),
            _occ(RF, 3, "price", SYM["tools.price"]),
            d(RF, 7, "quote", SYM["quote"], 8),
            _occ(RF, 8, "price", SYM["tools.price"]),
        ],
    )
    return ScipIndex("scip-test", "1", "", [cart, checkout, tools, refunds])  # no document for shop/pricing.py


def _shop(git_repo):
    from pipeline.call_tracer import trace_calls
    from pipeline.file_walker import DEFAULT_EXTENSIONS, walk_repo
    from pipeline.import_resolver import resolve_imports
    from pipeline.parser import parse_repo

    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    logging.disable(logging.WARNING)
    try:
        g = walk_repo(repo.path, extensions=frozenset(DEFAULT_EXTENSIONS))
        g, symtab = parse_repo(g, repo.path)
        g = resolve_imports(g, symtab, repo.path)
        g = trace_calls(g, symtab, repo.path)
    finally:
        logging.disable(logging.NOTSET)
    return repo, g


def _calls(g) -> dict[tuple[str, str], Edge]:
    return {(e.source_id, e.target_id): e for e in g.get_edges(edge_type=EdgeType.CALLS)}


@dataclass
class _Overlaid:
    """A graph after the overlay, with its CALLS edges from before and the overlay's stats."""

    graph: KnowledgeGraph
    before: dict[tuple[str, str], Edge]
    stats: OverlayStats

    @property
    def after(self) -> dict[tuple[str, str], Edge]:
        """The CALLS edges now, by (caller, callee)."""
        return _calls(self.graph)


def _overlay(g: KnowledgeGraph, index: ScipIndex, root: Path, mounts: dict[Path, str] | None = None) -> _Overlaid:
    before = _calls(g)
    return _Overlaid(g, before, apply_scip_overlay(g, index, root, mounts))


@pytest.fixture
def shop(git_repo) -> _Overlaid:
    """The shop, with one wrong plug-in edge added at checkout's `cart.total()` (to Invoice.total), overlaid."""
    repo, g = _shop(git_repo)
    g.add_edge(Edge(CHECKOUT, INVOICE_TOTAL, EdgeType.CALLS, 0.8, {"call_line": 10, "resolution_tier": "receiver_method"}))
    return _overlay(g, _index(), repo.path)


def test_a_call_the_plugin_could_not_type_is_added(shop: _Overlaid) -> None:
    """`def checkout(cart)`: nothing says what `cart` is, so each class with a `total` was possible. The index knows it."""
    assert shop.before[(CHECKOUT, CART_TOTAL)].metadata["resolution_tier"] == USED_ON_VALUE
    added = shop.after[(CHECKOUT, CART_TOTAL)]
    assert added.metadata["resolution_tier"] == "scip" and added.confidence == 1.0 and added.metadata["call_line"] == 10
    assert "why" not in added.metadata and (CHECKOUT, INVOICE_TOTAL) not in shop.after


@pytest.mark.parametrize(
    ("line", "known", "symbol", "sure", "possible"),
    [
        ("cart.total() + bill.total()", "cart.", "Cart.total", {("cart.", CART_TOTAL)}, {("bill.", CART_TOTAL), ("bill.", INVOICE_TOTAL)}),
        ("cart.total() + bill.total()", "bill.", "Cart.total", {("bill.", CART_TOTAL)}, {("cart.", CART_TOTAL), ("cart.", INVOICE_TOTAL)}),
        ("cart.total() + bill.total(), cart.size", "bill.", "Invoice.total", {("bill.", INVOICE_TOTAL)}, {("cart.", CART_TOTAL)}),
        (
            "'\U0001f600é', cart.total(), bill.total()",
            "cart.",
            "Cart.total",
            {("cart.", CART_TOTAL)},
            {("bill.", CART_TOTAL), ("bill.", INVOICE_TOTAL)},
        ),
        ("total(cart.total())", "return ", "far total", set(), {("cart.", CART_TOTAL), ("cart.", INVOICE_TOTAL)}),
    ],
    ids=["the first", "the second", "another class", "after an emoji", "a function of the name"],
)
def test_the_index_knows_one_call_on_a_line_and_another_keeps_its_possible_links(
    git_repo, line: str, known: str, symbol: str, sure: set[tuple[str, str]], possible: set[tuple[str, str]]
) -> None:
    repo, text = git_repo("shop"), f"    return {line}"
    g = build_python_graph(
        repo.path, {"shop/cart.py": SOURCES["shop/cart.py"], "pay.py": f"def pay(cart, bill):\n{text}\n"}, dead_code=False
    )
    at = {before: text.index(before + "total") + len(before) for before in ("cart.", "bill.", "return ") if before + "total" in text}
    start = len(text[: at[known]].encode())
    use = Occurrence(1, start, 1, start + 5, SYM.get(symbol, "scip-python python far 0 far/total()."), 0)
    index = _index()
    index.documents[1:] = [Document("pay.py", "python", [use], position_encoding=1)]
    apply_scip_overlay(g, index, repo.path)
    found = {
        (e.target_id, e.metadata["call_at"][1], e.metadata["resolution_tier"], e.confidence)
        for e in g.get_edges(edge_type=EdgeType.CALLS)
        if e.source_id.startswith("pay.py")
    }
    assert found == {(target, at[value], "scip", 1.0) for value, target in sure} | {
        (target, at[value], USED_ON_VALUE, 0.6) for value, target in possible
    }


def test_a_receiver_guess_the_index_contradicts_is_replaced(shop: _Overlaid) -> None:
    assert (CHECKOUT, INVOICE_TOTAL) in shop.before and (CHECKOUT, INVOICE_TOTAL) not in shop.after


def test_a_call_the_plugin_got_right_is_confirmed_and_keeps_its_old_tier(shop: _Overlaid) -> None:
    confirmed = shop.after[(RECEIPT, CART_TOTAL)]  # cart = Cart(); cart.total()
    assert confirmed is shop.before[(RECEIPT, CART_TOTAL)]
    assert confirmed.metadata["resolution_tier"] == "scip" and confirmed.confidence == 1.0
    assert confirmed.metadata["tree_sitter_tier"] == "receiver_method"


def test_a_call_to_a_class_reaches_the_class(shop: _Overlaid) -> None:
    assert shop.after[(RECEIPT, CART)].metadata["resolution_tier"] == "scip"  # Cart(): the graph's convention


def test_a_decorator_is_called_from_the_scope_around_it(shop: _Overlaid) -> None:
    assert shop.after[(FILE, AUDIT)].metadata["resolution_tier"] == "scip" and (CHECKOUT, AUDIT) not in shop.after


def test_a_property_setter_line_is_not_a_call(shop: _Overlaid) -> None:
    assert not any(t == CART_SIZE for _s, t in shop.after)  # in `@size.setter` the callable is size.setter


def test_a_getter_call_belongs_to_its_property_though_the_graph_node_spans_the_setter(shop: _Overlaid) -> None:
    assert shop.after[(CART_SIZE, COUNT)].metadata["resolution_tier"] == "scip" and (CART, COUNT) not in shop.after


def test_a_call_after_an_overload_stub_belongs_to_the_real_definition(shop: _Overlaid) -> None:
    # the index records only the @overload stub as add's definition; the graph spans the real one
    assert shop.after[(BASKET_ADD, COUNT)].metadata["resolution_tier"] == "scip" and (BASKET, COUNT) not in shop.after


def test_the_stats_count_each_outcome_and_every_tier_is_known(shop: _Overlaid) -> None:
    s = shop.stats
    assert (s.call_sites, s.confirmed, s.added, s.replaced, s.kept) == (7, 5, 1, 1, 1)
    assert all(e.metadata.get("resolution_tier") in CALL_RESOLUTION_TIERS for e in shop.after.values())


def test_a_name_the_file_binds_keeps_the_plugin_edge(shop: _Overlaid) -> None:
    """`from shop.tools import price` then `def price()`: Python calls the local def, scip-python the import."""
    assert shop.before[(QUOTE, LOCAL_PRICE)].metadata["resolution_tier"] == "same_file"
    assert shop.after[(QUOTE, LOCAL_PRICE)].metadata["resolution_tier"] == "same_file" and (QUOTE, TOOLS_PRICE) not in shop.after
    assert (LOCAL_PRICE, TOOLS_PRICE) not in shop.after  # the `def price():` line is not a call
    assert shop.stats.kept == 1


# -- Java: graphs written by hand, so no Java grammar is needed ------------------------------------------------------

JAVA = "semanticdb maven . . "


def _hand_graph(tmp_path: Path, path: str, src: str, nodes: list[Node], edges: list[Edge]) -> KnowledgeGraph:
    (tmp_path / path).write_text(src)
    g = KnowledgeGraph()
    for n in [Node(f"{path}:{path}:File", path, NodeKind.FILE, path), *nodes]:
        g.add_node(n)
    for e in edges:
        g.add_edge(e)
    return g


def _hand_occ(
    src: str, line: int, word: str, symbol: str, *, end: int | None = None, after: str = "", definition: bool = False
) -> Occurrence:
    """``word`` on ``line`` (0-based; the first one after ``after``). A definition, when it has an ``end`` line (its
    enclosing range) or ``definition``."""
    lines = src.splitlines()
    col = lines[line].index(word, lines[line].index(after) + len(after) if after else 0)
    enclosing = (line, 0, end, len(lines[end])) if end is not None else None
    role = DEFINITION if end is not None or definition else 0
    return Occurrence(line, col, line, col + len(word), symbol, role, enclosing)


def _plugin_edge(caller: str, callee: str, line: int, **meta: object) -> Edge:
    return Edge(caller, callee, EdgeType.CALLS, 1.0, {"call_line": line, "resolution_tier": "same_file", **meta})


def test_in_java_the_index_settles_overloads(tmp_path: Path) -> None:
    """scip-java is javac: where the plug-in picked another overload, even through the file's own scope, the index's
    choice replaces it. The kept rule is for names that Python can bind twice."""
    src = "class Orders {\n    void add(int n) { }\n    void add(long n) { }\n    void run() {\n        add(1);\n    }\n}\n"
    p = "Orders.java"
    add_int, add_long, run = f"{p}:Orders.add(int):Method", f"{p}:Orders.add(long):Method", f"{p}:Orders.run():Method"
    nodes = [
        Node(f"{p}:Orders:Class", "Orders", NodeKind.CLASS, p, 1, 7),
        Node(add_int, "add", NodeKind.METHOD, p, 2, 2),
        Node(add_long, "add", NodeKind.METHOD, p, 3, 3),
        Node(run, "run", NodeKind.METHOD, p, 4, 6),
    ]
    g = _hand_graph(tmp_path, p, src, nodes, [_plugin_edge(run, add_long, 5)])
    sym = JAVA + "Orders#"
    occs = [
        _hand_occ(src, 0, "Orders", sym, end=6),
        _hand_occ(src, 1, "add", sym + "add().", end=1),
        _hand_occ(src, 2, "add", sym + "add(+1).", end=2),
        _hand_occ(src, 3, "run", sym + "run().", end=5),
        _hand_occ(src, 4, "add", sym + "add()."),
    ]
    overlaid = _overlay(g, ScipIndex("scip-java", "0", "", [Document(p, "java", occs)]), tmp_path)
    assert overlaid.after[(run, add_int)].metadata["resolution_tier"] == "scip" and (run, add_long) not in overlaid.after
    assert (overlaid.stats.replaced, overlaid.stats.kept) == (1, 0)


JC = "Checkout.java"
J_CART, J_CART_SIZED, J_CART_EMPTY = f"{JC}:Cart:Class", f"{JC}:Cart.Cart(int):Method", f"{JC}:Cart.Cart():Method"
J_RECEIPT, J_BOX, J_RUN = f"{JC}:Receipt:Class", f"{JC}:Box:Class", f"{JC}:Checkout.run:Method"
J_EMPTY, J_EMPTY_METHOD = f"{JC}:Checkout.EMPTY:Constant", f"{JC}:Checkout.EMPTY:Method"


@pytest.fixture
def java_checkout(tmp_path: Path) -> _Overlaid:
    """Constructors, a class without one, a constant and a method of one name, and a type argument, overlaid."""
    src = textwrap.dedent("""\
        class Cart {
            Cart(int size) { }
            Cart() { this(0); }
        }
        class Receipt { }
        class Box<T> { }
        class Checkout {
            static final Cart EMPTY = new Cart();
            static Cart EMPTY() { return EMPTY; }
            void run() {
                new Cart(3);
                new Receipt();
                Object boxes = new java.util.ArrayList<Box<Cart>>();
                EMPTY();
            }
        }
        """)
    nodes = [
        Node(J_CART, "Cart", NodeKind.CLASS, JC, 1, 4),
        Node(J_CART_SIZED, "Cart", NodeKind.METHOD, JC, 2, 2, metadata={"constructor": True}),
        Node(J_CART_EMPTY, "Cart", NodeKind.METHOD, JC, 3, 3, metadata={"constructor": True}),
        Node(J_RECEIPT, "Receipt", NodeKind.CLASS, JC, 5, 5),
        Node(J_BOX, "Box", NodeKind.CLASS, JC, 6, 6),
        Node(f"{JC}:Checkout:Class", "Checkout", NodeKind.CLASS, JC, 7, 16),
        Node(J_EMPTY, "EMPTY", NodeKind.CONSTANT, JC, 8, 8),  # before the method: the first of a shared name
        Node(J_EMPTY_METHOD, "EMPTY", NodeKind.METHOD, JC, 9, 9),
        Node(J_RUN, "run", NodeKind.METHOD, JC, 10, 15),
    ]
    o = _hand_occ
    occs = [
        o(src, 0, "Cart", JAVA + "Cart#", end=3),
        o(src, 1, "Cart", JAVA + "Cart#`<init>`().", end=1),
        o(src, 2, "Cart", JAVA + "Cart#`<init>`(+1).", end=2),
        o(src, 2, "this", JAVA + "Cart#`<init>`()."),
        o(src, 4, "Receipt", JAVA + "Receipt#", end=4),
        o(src, 4, "Receipt", JAVA + "Receipt#`<init>`().", definition=True),  # implicit: at the class's name, no range
        o(src, 5, "Box", JAVA + "Box#", end=5),
        o(src, 6, "Checkout", JAVA + "Checkout#", end=15),
        o(src, 7, "EMPTY", JAVA + "Checkout#EMPTY.", end=7),
        o(src, 7, "Cart", JAVA + "Cart#`<init>`(+1).", after="new "),
        o(src, 8, "EMPTY", JAVA + "Checkout#EMPTY().", end=8),
        o(src, 9, "run", JAVA + "Checkout#run().", end=14),
        o(src, 10, "Cart", JAVA + "Cart#`<init>`().", after="new "),
        o(src, 11, "Receipt", JAVA + "Receipt#`<init>`().", after="new "),
        o(src, 12, "Box", JAVA + "Box#"),
        o(src, 12, "Cart", JAVA + "Cart#", after="Box<"),
        o(src, 13, "EMPTY", JAVA + "Checkout#EMPTY()."),
    ]
    g = _hand_graph(tmp_path, JC, src, nodes, [])
    return _overlay(g, ScipIndex("scip-java", "0", "", [Document(JC, "java", occs)]), tmp_path)


def test_java_constructor_calls_reach_the_constructor_not_the_class(java_checkout: _Overlaid) -> None:
    """scip-java names a constructor `<init>`; the graph names it after its class."""
    assert (J_RUN, J_CART_SIZED) in java_checkout.after and (J_CART_EMPTY, J_CART_SIZED) in java_checkout.after  # this(0)
    assert not any(t == J_CART for _s, t in java_checkout.after)


def test_java_new_of_a_class_without_constructors_links_nothing(java_checkout: _Overlaid) -> None:
    """Its implicit constructor, defined at the class's own name, has no node: counted apart, not as unmapped."""
    assert not any(t == J_RECEIPT for _s, t in java_checkout.after)
    assert (java_checkout.stats.implicit_constructor, java_checkout.stats.unmapped_callee) == (1, 0)


def test_java_calls_in_a_constants_initializer_belong_to_the_constant(java_checkout: _Overlaid) -> None:
    """As in the Java plug-in, but a method of the constant's name stays the callee of `EMPTY()`."""
    assert (J_EMPTY, J_CART_EMPTY) in java_checkout.after and (J_RUN, J_EMPTY_METHOD) in java_checkout.after


def test_java_overlay_adds_these_four_edges_and_nothing_else(java_checkout: _Overlaid) -> None:
    # Box in new ArrayList<Box<Cart>>() is a type argument, never a call.
    expected = {(J_CART_EMPTY, J_CART_SIZED), (J_EMPTY, J_CART_EMPTY), (J_RUN, J_CART_SIZED), (J_RUN, J_EMPTY_METHOD)}
    assert set(java_checkout.after) == expected and java_checkout.stats.added == 4


JO = "Orders.java"
J_ADD_INT, J_ADD_LONG, J_TOTAL = f"{JO}:Orders.add(int):Method", f"{JO}:Orders.add(long):Method", f"{JO}:Orders.total:Method"
J_ORDERS_RUN, J_ORDERS_CHECK = f"{JO}:Orders.run:Method", f"{JO}:Orders.check:Method"


@pytest.fixture
def java_pairs(tmp_path: Path) -> _Overlaid:
    """The Java plug-in writes one edge for each call. Here it linked every add(..) of run() and check() to add(long), and
    missed check()'s total(). In fact run() calls add(long) once and add(int) twice, check() only add(int)."""
    src = textwrap.dedent("""\
        class Orders {
            void add(int n) { }
            void add(long n) { }
            void total() { }
            void run() {
                total();
                total();
                add(1);
                add(2L);
                add(3);
            }
            void check() {
                add(1);
                total();
                total();
            }
        }
        """)
    nodes = [
        Node(f"{JO}:Orders:Class", "Orders", NodeKind.CLASS, JO, 1, 17),
        Node(J_ADD_INT, "add", NodeKind.METHOD, JO, 2, 2),
        Node(J_ADD_LONG, "add", NodeKind.METHOD, JO, 3, 3),
        Node(J_TOTAL, "total", NodeKind.METHOD, JO, 4, 4),
        Node(J_ORDERS_RUN, "run", NodeKind.METHOD, JO, 5, 11),
        Node(J_ORDERS_CHECK, "check", NodeKind.METHOD, JO, 12, 16),
    ]
    plugin = [
        *(_plugin_edge(J_ORDERS_RUN, J_TOTAL, line) for line in (6, 7)),
        *(_plugin_edge(J_ORDERS_RUN, J_ADD_LONG, line) for line in (8, 9, 10)),
        _plugin_edge(J_ORDERS_CHECK, J_ADD_LONG, 13),
    ]
    sym = JAVA + "Orders#"
    o = _hand_occ
    occs = [
        o(src, 0, "Orders", sym, end=16),
        o(src, 1, "add", sym + "add().", end=1),
        o(src, 2, "add", sym + "add(+1).", end=2),
        o(src, 3, "total", sym + "total().", end=3),
        o(src, 4, "run", sym + "run().", end=10),
        o(src, 11, "check", sym + "check().", end=15),
    ]
    occs += [o(src, line, "total", sym + "total().") for line in (5, 6, 13, 14)]
    occs += [o(src, line, "add", sym + ("add(+1)." if line == 8 else "add().")) for line in (7, 8, 9, 12)]
    g = _hand_graph(tmp_path, JO, src, nodes, plugin)
    return _overlay(g, ScipIndex("scip-java", "0", "", [Document(JO, "java", occs)]), tmp_path)


def test_java_each_call_is_settled_at_its_own_line(java_pairs: _Overlaid) -> None:
    """Right calls are confirmed, a wrong overload goes and the index's comes in its place, and a missed call is added."""
    found: dict[tuple[str, str], list[int]] = {}
    for edge in java_pairs.graph.get_edges(edge_type=EdgeType.CALLS):
        assert edge.metadata["resolution_tier"] == "scip"
        found.setdefault((edge.source_id, edge.target_id), []).append(edge.metadata["call_line"])
    assert {pair: sorted(lines) for pair, lines in found.items()} == {
        (J_ORDERS_RUN, J_TOTAL): [6, 7],
        (J_ORDERS_RUN, J_ADD_LONG): [9],  # add(2L)
        (J_ORDERS_RUN, J_ADD_INT): [8, 10],
        (J_ORDERS_CHECK, J_ADD_INT): [13],
        (J_ORDERS_CHECK, J_TOTAL): [14, 15],
    }
    s = java_pairs.stats
    assert (s.call_sites, s.confirmed, s.added, s.replaced, s.kept) == (8, 3, 5, 3, 0)


def _on_one_line(
    tmp_path: Path, line: str, encoding: int, units: Callable[[str], int], at: bool = True, name: str = "add"
) -> list[tuple[str, list[int] | None, str]]:
    """What becomes of two calls on one *line*, add(1) and add(2L), that the plug-in both linked to add(long)."""
    line = line.replace("add", name)
    src = f"class Orders {{\n    void {name}(int n) {{ }}\n    void {name}(long n) {{ }}\n    void run() {{\n        {line}\n    }}\n}}\n"
    written = src.splitlines()[4]
    first = written.index(f"{name}(1)")
    second = written.index(f"{name}(2L)")
    p = "Orders.java"
    add_int, add_long, run = f"{p}:Orders.add(int):Method", f"{p}:Orders.add(long):Method", f"{p}:Orders.run:Method"
    nodes = [
        Node(f"{p}:Orders:Class", "Orders", NodeKind.CLASS, p, 1, 7),
        Node(add_int, name, NodeKind.METHOD, p, 2, 2),
        Node(add_long, name, NodeKind.METHOD, p, 3, 3),
        Node(run, "run", NodeKind.METHOD, p, 4, 6),
    ]
    sym = JAVA + "Orders#" + (name if name.isascii() else f"`{name}`")
    occurrences = [
        _hand_occ(src, 0, "Orders", JAVA + "Orders#", end=6),
        _hand_occ(src, 1, name, sym + "().", end=1),
        _hand_occ(src, 2, name, sym + "(+1).", end=2),
        _hand_occ(src, 3, "run", JAVA + "Orders#run().", end=5),
        Occurrence(4, units(written[:first]), 4, units(written[: first + len(name)]), sym + "().", 0),
        Occurrence(4, units(written[:second]), 4, units(written[: second + len(name)]), sym + "(+1).", 0),
    ]
    edges = [_plugin_edge(run, add_long, 5, **({"call_at": [5, column]} if at else {})) for column in (first, second)]
    index = ScipIndex("scip-java", "0", "", [Document(p, "java", occurrences, position_encoding=encoding)])
    g = _hand_graph(tmp_path, p, src, nodes, edges)
    _overlay(g, index, tmp_path)
    return sorted((e.target_id, e.metadata.get("call_at"), e.metadata["resolution_tier"]) for e in g.get_edges(edge_type=EdgeType.CALLS))


@pytest.mark.parametrize("name", ["add", "café", "\u00e9t\u00e9"], ids=["ascii name", "accent at its end", "accents at both ends"])
@pytest.mark.parametrize("line", ["add(1); add(2L);", "/* \U0001f600é */ add(1); add(2L);"], ids=["ascii", "emoji"])
@pytest.mark.parametrize(
    ("encoding", "units"),
    [
        (1, lambda text: len(text.encode())),
        (2, lambda text: len(text.encode("utf-16-le")) // 2),
        (3, len),
        (0, lambda text: len(text.encode("utf-16-le")) // 2),  # scip-python does not say what it counts
    ],
    ids=["utf-8", "utf-16", "utf-32", "not said"],
)
def test_two_calls_on_one_line_are_settled_each_at_its_column(
    tmp_path: Path, line: str, encoding: int, units: Callable[[str], int], name: str
) -> None:
    start = 8 + line.index("add(1)")
    assert _on_one_line(tmp_path, line, encoding, units, name=name) == [
        ("Orders.java:Orders.add(int):Method", [5, start], "scip"),
        ("Orders.java:Orders.add(long):Method", [5, start + len(f"{name}(1); ")], "scip"),
    ]


def test_a_plugin_that_says_the_line_alone_is_settled_by_the_line(tmp_path: Path) -> None:
    found = _on_one_line(tmp_path, "add(1); add(2L);", 1, len, at=False)
    assert ("Orders.java:Orders.add(int):Method", [5, 8], "scip") in found


def test_python_module_level_calls_stay_with_the_file(tmp_path: Path) -> None:
    """Python graphs have Constant nodes too, but the Python plug-in gives a module-level call to the file. Only Java
    calls belong to a constant."""
    src = "def compute():\n    return 1\nRATE = compute()\n"
    p = "rates.py"
    file, compute = f"{p}:{p}:File", f"{p}:compute:Function"
    nodes = [Node(compute, "compute", NodeKind.FUNCTION, p, 1, 2), Node(f"{p}:RATE:Constant", "RATE", NodeKind.CONSTANT, p, 3, 3)]
    g = _hand_graph(tmp_path, p, src, nodes, [_plugin_edge(file, compute, 3)])
    sym = "scip-python python rates 0 rates/"
    occs = [_hand_occ(src, 0, "compute", sym + "compute().", end=1), _hand_occ(src, 2, "compute", sym + "compute().", after="= ")]
    overlaid = _overlay(g, ScipIndex("scip-python", "0", "", [Document(p, "python", occs)]), tmp_path)
    assert set(overlaid.after) == {(file, compute)} and (overlaid.stats.confirmed, overlaid.stats.added) == (1, 0)


def test_without_enclosing_ranges_callers_come_from_the_graph(git_repo) -> None:
    repo, g = _shop(git_repo)
    stats = apply_scip_overlay(g, _index(ranges=False), repo.path)
    after = _calls(g)
    assert after[(CHECKOUT, CART_TOTAL)].metadata["resolution_tier"] == "scip"
    assert after[(FILE, AUDIT)].metadata["resolution_tier"] == "scip"
    assert stats.added >= 1 and stats.replaced == 0


def test_edges_the_index_does_not_cover_stay(git_repo) -> None:
    repo, g = _shop(git_repo)
    stats = apply_scip_overlay(g, _index(), repo.path)
    assert stats.uncovered == ["shop/__init__.py", "shop/pricing.py"]
    assert stats.files_expected == 6 and round(stats.coverage, 2) == 0.67
    assert "covers 4/6 files (67%)" in stats.summary() and "shop/pricing.py" in stats.summary()


def test_an_index_built_elsewhere_changes_nothing_and_says_so(git_repo) -> None:
    repo, g = _shop(git_repo)
    before = {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items()}
    stats = apply_scip_overlay(g, _index(prefix="src/"), repo.path)  # indexed one folder up
    assert stats.documents == 4 and stats.documents_in_graph == 0
    assert {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items()} == before
    assert "was the index built at the repository root?" in stats.summary()


def test_a_file_changed_since_indexing_keeps_its_plugin_edges(git_repo) -> None:
    """An index of an older commit: its positions would attach calls to the wrong callers, so that document is skipped."""
    repo, g = _shop(git_repo)
    (repo.path / CO).write_text("import logging\n\n" + SOURCES[CO])  # every line moved down by two
    before = {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items() if k[0].startswith(CO)}
    stats = apply_scip_overlay(g, _index(), repo.path)
    assert stats.stale == [CO] and stats.covered == 3
    assert {(k, e.metadata.get("resolution_tier")) for k, e in _calls(g).items() if k[0].startswith(CO)} == before
    assert "Skipped 1 changed since indexing (re-index to use them), e.g. shop/checkout.py" in stats.summary()


# -- the command: `code-intel build --scip INDEX` ------------------------------------------------------------------


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _len(num: int, payload: bytes) -> bytes:
    return _varint(num << 3 | 2) + _varint(len(payload)) + payload


def _encode(index: ScipIndex) -> bytes:
    """A SCIP protobuf: Index{metadata{tool_info{name, version}}, documents{relative_path, occurrences{range, symbol,
    roles, enclosing_range}, language}}."""
    out = _len(1, _len(2, _len(1, index.tool.encode()) + _len(2, index.version.encode())))
    for d in index.documents:
        doc = _len(1, d.path.encode()) + _len(4, d.language.encode())
        for o in d.occurrences:
            occ = _len(1, b"".join(_varint(v) for v in (o.line, o.col, o.end_col))) + _len(2, o.symbol.encode())
            if o.roles:
                occ += _varint(3 << 3) + _varint(o.roles)
            if o.enclosing:
                occ += _len(7, b"".join(_varint(v) for v in o.enclosing))
            doc += _len(2, occ)
        out += _len(2, doc)
    return out


def test_build_with_scip(git_repo, tmp_path: Path) -> None:
    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    db = tmp_path / "out" / "graph.db"

    res = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--scip", str(index)])

    assert res.exit_code == 0, res.output
    assert "Precise mode (scip-test 1, index.scip): 7 call sites, 5 edges confirmed, 1 added, 0 replaced, 1 kept" in res.output
    graph = load_graph(db.parent)
    tiers = {(e.source_id, e.target_id): (e.metadata or {}).get("resolution_tier") for e in graph.iter_edges() if e.type == EdgeType.CALLS}
    assert tiers[(CHECKOUT, CART_TOTAL)] == "scip"
    assert POST_CALLS.get() == ()  # set for that build only


def test_build_with_scip_needs_a_full_build(git_repo, tmp_path: Path) -> None:
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    repo = git_repo("shop")
    repo.write("shop/cart.py", SOURCES["shop/cart.py"])
    repo.commit("shop")
    res = CliRunner().invoke(
        cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "graph.db"), "--scip", str(index), "--incremental"]
    )
    assert res.exit_code == 2 and "--scip needs a full build" in res.output


def test_an_incremental_build_keeps_the_precise_edges_of_unchanged_files(git_repo, tmp_path: Path) -> None:
    """The index is a snapshot: a file changed since is re-traced by its plug-in alone, the others keep their edges."""
    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    db = tmp_path / "out" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--scip", str(index)]).exit_code == 0

    def tiers() -> dict[tuple[str, str], str | None]:
        return {
            (e.source_id, e.target_id): e.metadata.get("resolution_tier")
            for e in load_graph(db.parent).iter_edges()
            if e.type == EdgeType.CALLS
        }

    precise = tiers()
    repo.write("shop/pricing.py", "def price():\n    return 3\n")
    repo.commit("pricing")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--incremental"]).exit_code == 0
    assert tiers() == precise and precise[(CHECKOUT, CART_TOTAL)] == "scip" and (CHECKOUT, INVOICE_TOTAL) not in precise

    repo.write(CO, SOURCES[CO] + "\n\ndef refund():\n    return receipt()\n")
    repo.commit("refund")
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), "--incremental"]).exit_code == 0
    after = tiers()
    assert after[(CHECKOUT, CART_TOTAL)] == after[(CHECKOUT, INVOICE_TOTAL)] == USED_ON_VALUE  # only the index knew `cart`'s type
    assert after[(RECEIPT, CART_TOTAL)] == "receiver_method"


def test_the_help_says_which_indexers_run_the_projects_own_code() -> None:
    """rust-analyzer starts build scripts and macros, scip-java the project's build: nobody should learn that afterwards."""
    text = " ".join(CliRunner().invoke(cli, ["build", "--help"]).output.split())
    assert "rust-analyzer and scip-java run the project's own code" in text
    page = " ".join((Path(__file__).parents[2] / "docs" / "precise-mode.md").read_text().split())
    assert "**rust-analyzer and scip-java run the project's own code.**" in page


def test_adding_the_option_twice_leaves_one() -> None:
    from code_intel.scip.cli import add_scip_option

    add_scip_option(cli.commands["build"])
    assert [p.name for p in cli.commands["build"].params].count("scip_indexes") == 1


# -- a language whose indexer's nesting does not give the graph's names: the row's `local_name` --------------------
RS = "rust-analyzer cargo shop 0.1.0 cart/"
RSRC = textwrap.dedent("""\
    fn helper() {
    }
    fn run() {
        helper();
    }
    fn fmt() {
    }
    impl Listener {
        fn run(&self) {
            helper();
        }
        fn path(&self) {
            helper();
        }
    }
    impl fmt::Display for Listener {
        fn fmt(&self) {
            helper();
        }
    }
    impl Colorable for Listener {
        fn path(&self) {
            helper();
        }
    }
""")
# what a Rust row's hook answers: the self type and trait are in the descriptor. The index was made without the
# crate that defines Colorable, so that impl's `path` has the inherent method's symbol
RUST_NAMES = {
    RS + "impl#[Listener]run().": "Listener.run",
    RS + "impl#[Listener]path().": "Listener.path",
    RS + "impl#[Listener][Display]fmt().": "<Listener as Display>.fmt",  # the plug-in wrote `fmt.Display`
}


@pytest.fixture
def named_by_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Overlaid:
    """The file above, a `.shop` row whose hook answers from RUST_NAMES (None for the free functions), overlaid."""
    from dataclasses import replace

    from code_intel.scip import overlay

    row = replace(overlay._OTHER, covers=(".shop",), local_name=lambda symbol, path: RUST_NAMES.get(symbol))
    monkeypatch.setitem(overlay._LANGUAGES, ".shop", row)
    p = "cart.shop"

    def method(local: str, name: str, start: int) -> Node:
        return Node(f"{p}:{local}:Method", name, NodeKind.METHOD, p, start, start + 2)

    nodes = [
        Node(f"{p}:helper:Function", "helper", NodeKind.FUNCTION, p, 1, 2),
        Node(f"{p}:run:Function", "run", NodeKind.FUNCTION, p, 3, 5),
        Node(f"{p}:fmt:Function", "fmt", NodeKind.FUNCTION, p, 6, 7),
        method("Listener.run", "run", 9),
        method("Listener.path", "path", 12),
        method("<Listener as fmt.Display>.fmt", "fmt", 17),
        method("<Listener as Colorable>.path", "path", 22),
    ]
    g = _hand_graph(tmp_path, p, RSRC, nodes, [])
    defs = [
        (0, "helper", "helper().", 1),
        (2, "run", "run().", 4),
        (5, "fmt", "fmt().", 6),
        (8, "run", "impl#[Listener]run().", 10),
        (11, "path", "impl#[Listener]path().", 13),
        (16, "fmt", "impl#[Listener][Display]fmt().", 18),
        (21, "path", "impl#[Listener]path().", 23),
    ]
    occs = [_hand_occ(RSRC, line, word, RS + sym, end=end) for line, word, sym, end in defs]
    occs += [_hand_occ(RSRC, line, "helper", RS + "helper().") for line in (3, 9, 12, 17, 22)]
    return _overlay(g, ScipIndex("rust-analyzer", "0", "", [Document(p, "rust", occs)]), tmp_path)


def _callers_of_helper(overlaid: _Overlaid) -> set[str]:
    return {s.split(":")[1] for (s, t), e in overlaid.after.items() if t.endswith(":helper:Function") and e.metadata["via"] == "scip"}


def test_a_hooks_name_places_a_definition_the_nesting_would_misname(named_by_hook: _Overlaid) -> None:
    """`impl#[Listener]run().` nests in nothing the index defines, so its nesting name is the free function's `run`."""
    assert "Listener.run" in _callers_of_helper(named_by_hook)


def test_after_a_hooks_name_misses_the_span_decides_never_the_nesting(named_by_hook: _Overlaid) -> None:
    """The plug-in spells the trait `fmt.Display`: the bare nesting name `fmt` would reach the free `fn fmt`."""
    assert "<Listener as fmt.Display>.fmt" in _callers_of_helper(named_by_hook)


def test_a_hooks_name_counts_only_where_its_node_spans_the_definition(named_by_hook: _Overlaid) -> None:
    """The trait impl's `path` has the inherent method's symbol: its hook name finds `Listener.path`, whose span does
    not hold it, so the span decides."""
    assert {"Listener.path", "<Listener as Colorable>.path"} <= _callers_of_helper(named_by_hook)


def test_where_the_hook_has_no_answer_the_nesting_names_the_definition(named_by_hook: _Overlaid) -> None:
    assert _callers_of_helper(named_by_hook) == {
        "run",
        "Listener.run",
        "Listener.path",
        "<Listener as fmt.Display>.fmt",
        "<Listener as Colorable>.path",
    }


def test_index_adds_a_resolved_recursive_call(tmp_path: Path) -> None:
    path = "recursion.py"
    name = "scip-python python shop 0 recursion/walk()."
    graph = build_python_graph(tmp_path, {path: "def walk(n):\n    return walk(n - 1) if n else 0\n"}, dead_code=False)
    graph.remove_edges_of_type(EdgeType.CALLS)
    index = ScipIndex(
        "scip-test",
        "1",
        "",
        [
            Document(
                path,
                "python",
                [
                    Occurrence(0, 4, 0, 8, name, DEFINITION, (0, 0, 1, 34)),
                    Occurrence(1, 11, 1, 15, name, 0, None),
                ],
            ),
        ],
    )
    overlaid = _overlay(graph, index, tmp_path)
    sid = f"{path}:walk:Function"
    edge = overlaid.after[sid, sid]
    assert edge.metadata["resolution_tier"] == "scip"
    assert edge.metadata["call_line"] == 2
