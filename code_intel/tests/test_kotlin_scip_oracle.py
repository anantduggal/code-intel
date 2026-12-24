"""The Kotlin profile of the SCIP oracle (eval/oracle/kotlin_scip.py): which definitions of scip-java's Kotlin indexer
count as symbols, how constructors are named, what is a call, and the expect/actual halves set apart. The index here
is written by hand in the shapes the indexer emits (scip-java 0.14.2); the scorer itself is eval/scip_oracle.py's."""

from __future__ import annotations

import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_intel.constants import NodeKind
from code_intel.models import Node
from code_intel.scip.decode import DEFINITION, Document, Occurrence, ScipIndex, SymbolInfo
from eval import scip_oracle as so
from eval.oracle.kotlin_scip import KotlinProfile, expect_actual_halves

pytestmark = pytest.mark.measuring

PKG = "scip-java maven . . shop/"
SOURCE = textwrap.dedent("""\
    package shop

    data class Price(val cents: Int) {
        constructor(text: String) : this(0)
        fun plus(other: Price) = Price(cents + other.cents)
    }

    object Registry {
        const val LIMIT = 10
        val names = listOf("a")
        var count = 0
    }

    class Plain

    enum class Size { SMALL, LARGE }

    typealias Prices = List<Price>

    val Int.cents: Long get() = 1L

    fun checkout() = Price(1).plus(Price(2))
    fun each(f: () -> Unit) = f()
    fun audit() = each { checkout() }
""")


def _occ(line: int, col: int, word: str, symbol: str, *, definition: bool = False, span: int | None = None) -> Occurrence:
    enclosing = (line, 0, line, span) if span is not None else None
    return Occurrence(line, col, line, col + len(word), PKG + symbol, DEFINITION if definition else 0, enclosing)


DEFS = [  # (line, column, word at the column, symbol, counts as a symbol)
    (2, 11, "Price", "Price#", True),
    (2, 11, "Price", "Price#`<init>`().", True),  # the header declares it: `Price(` follows the name
    (2, 16, "(", "Price#copy().", False),  # synthesised by `data`
    (2, 11, "Price", "Price#equals().", False),
    (2, 21, "cents", "Price#cents.", False),  # a class's own property
    (2, 21, "cents", "Price#getCents().", False),  # its getter, displayed as `cents`
    (3, 4, "constructor", "Price#`<init>`(+1).", True),
    (4, 8, "plus", "Price#plus().", True),
    (7, 7, "Registry", "Registry#", True),
    (7, 7, "Registry", "Registry#INSTANCE.", False),
    (7, 7, "Registry", "Registry#`<init>`().", False),  # an object declares no constructor
    (8, 14, "LIMIT", "Registry#LIMIT.", True),
    (9, 8, "names", "Registry#names.", True),  # a plain val in an object
    (10, 8, "count", "Registry#count.", False),  # a var
    (13, 6, "Plain", "Plain#", True),
    (13, 6, "Plain", "Plain#`<init>`().", False),  # implicit
    (15, 11, "Size", "Size#", True),
    (15, 18, "SMALL", "Size#SMALL.", True),  # enum entries, on the header's line
    (15, 25, "LARGE", "Size#LARGE.", True),
    (17, 10, "Prices", "Prices#", False),  # a type alias
    (19, 8, "cents", "Int#cents.", False),  # an extension property
    (21, 4, "checkout", "checkout().", True),
    (22, 4, "each", "each().", True),
    (23, 4, "audit", "audit().", True),
]
SPANS = {"Price#plus().": 55, "checkout().": 40, "each().": 30, "audit().": 33}
REFS = [
    (4, 29, "Price", "Price#`<init>`()."),
    (21, 17, "Price", "Price#`<init>`()."),
    (21, 26, "plus", "Price#plus()."),
    (21, 31, "Price", "Price#`<init>`()."),
    (23, 14, "each", "each()."),  # a trailing lambda: `each { .. }`
    (23, 21, "checkout", "checkout()."),
]


def _index() -> ScipIndex:
    occs = [_occ(ln, col, w, sym, definition=True, span=SPANS.get(sym)) for ln, col, w, sym, _keep in DEFS]
    occs += [_occ(ln, col, w, sym) for ln, col, w, sym in REFS]
    getter = SymbolInfo(PKG + "Price#getCents().", display_name="cents")
    return ScipIndex("scip-java", "0.14.2", "", [Document("Shop.kt", "kotlin", occs, [getter])])


def _truth(tmp_path: Path) -> tuple[KotlinProfile, so.Truth]:
    (tmp_path / "Shop.kt").write_text(SOURCE)
    index = _index()
    profile = KotlinProfile(tmp_path, index)
    so.register_profile("kotlin", profile.profile())
    return profile, so.build_truth(index, tmp_path, "kotlin")


def test_symbols_are_what_the_source_declares(tmp_path: Path) -> None:
    profile, truth = _truth(tmp_path)
    kept = {d.symbol[len(PKG) :] for d in truth.definitions.values() if profile.def_filter(d)}
    assert kept == {sym for _ln, _col, _w, sym, keep in DEFS if keep}


def test_constructors_take_their_class_name(tmp_path: Path) -> None:
    _profile, truth = _truth(tmp_path)
    assert truth.definitions[PKG + "Price#`<init>`(+1)."].name == "Price"
    assert truth.definitions[PKG + "Price#plus()."].name == "plus"


def test_calls_include_trailing_lambdas(tmp_path: Path) -> None:
    _profile, truth = _truth(tmp_path)
    calls = {(a[len(PKG) :], b[len(PKG) :]) for a, b in truth.calls}
    assert calls == {
        ("Price#plus().", "Price#`<init>`()."),
        ("checkout().", "Price#`<init>`()."),
        ("checkout().", "Price#plus()."),
        ("audit().", "each()."),
        ("audit().", "checkout()."),
    }


def test_the_other_half_of_an_expect_actual_pair_is_set_apart() -> None:
    def node(path: str, modifier: str) -> Node:
        return Node(
            f"{path}:stamp:Function",
            "stamp",
            NodeKind.FUNCTION,
            path,
            3,
            3,
            qualified_name="shop:stamp",
            metadata={"modifiers": [modifier]},
        )

    nodes = [
        node("common/Clock.kt", "expect"),
        node("jvm/Clock.kt", "actual"),
        Node("jvm/Clock.kt:helper:Function", "helper", NodeKind.FUNCTION, "jvm/Clock.kt", 5, 5),
    ]
    graph = SimpleNamespace(iter_nodes=lambda: iter(nodes))
    extras = ["jvm/Clock.kt:stamp:Function", "jvm/Clock.kt:helper:Function"]
    assert expect_actual_halves({"_detail": {"extra_nodes": extras}}, graph) == ["jvm/Clock.kt:stamp:Function"]


def test_a_member_of_an_expect_type_is_a_half_without_its_own_modifier() -> None:
    """An expect class's members are expect implicitly: the common half of `Sink.flush` carries no modifier."""

    def node(path: str, local: str, kind: NodeKind, modifiers: list[str]) -> Node:
        return Node(
            f"{path}:{local}:{kind}",
            local.rsplit(".", 1)[-1],
            kind,
            path,
            1,
            1,
            qualified_name=f"shop:{local}",
            metadata={"modifiers": modifiers},
        )

    nodes = [
        node("common/Sink.kt", "Sink", NodeKind.INTERFACE, ["expect"]),
        node("common/Sink.kt", "Sink.flush", NodeKind.METHOD, []),
        node("jvm/Sink.kt", "Sink", NodeKind.INTERFACE, ["actual"]),
        node("jvm/Sink.kt", "Sink.flush", NodeKind.METHOD, ["actual"]),
        node("jvm/Pipe.kt", "Pipe.flush", NodeKind.METHOD, []),  # no expect/actual around it: a real extra
        node("common/Pipe.kt", "Pipe.flush", NodeKind.METHOD, []),
    ]
    graph = SimpleNamespace(iter_nodes=lambda: iter(nodes))
    extras = ["common/Sink.kt:Sink.flush:Method", "jvm/Pipe.kt:Pipe.flush:Method"]
    assert expect_actual_halves({"_detail": {"extra_nodes": extras}}, graph) == ["common/Sink.kt:Sink.flush:Method"]


def test_a_symbol_defined_at_several_sites_is_found_at_any_whatever_the_index_order() -> None:
    """The index defines `now` in the JVM file first; the graph has only the common half (the JVM file did not parse).
    The symbol still counts as found, at the common half, and a site order the other way round gives the same."""
    nodes = [Node("common/Clock.kt:now:Function", "now", NodeKind.FUNCTION, "common/Clock.kt", 3, 3)]
    for order in ([("jvm/Clock.kt", 4, 11), ("common/Clock.kt", 2, 11)], [("common/Clock.kt", 2, 11), ("jvm/Clock.kt", 4, 11)]):
        profile = KotlinProfile(Path("."), ScipIndex())
        profile.sites["shop/now()."] = order
        first = order[0]
        d = so.Definition("shop/now().", first[0], first[1], "method", 0, "now", None)
        assert profile.settle(SimpleNamespace(definitions={d.symbol: d}), nodes) == int(first[0] != "common/Clock.kt")
        assert (d.path, d.line, profile.at[d.symbol]) == ("common/Clock.kt", 2, (2, 11))
