"""Precise mode on TypeScript: a file of the ``--frontend`` repository, its graph and index written by hand at the
positions the TS plug-in and scip-typescript would give them, so neither is needed (decision 0057)."""

from __future__ import annotations

import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.scip.decode import Document, Occurrence, ScipIndex
from code_intel.tests.test_scip_overlay import _hand_occ, _Overlaid, _overlay, _plugin_edge

TS = "scip-typescript npm shop 1.0.0 src/`cart.ts`/"
TF = "frontend/src/cart.ts"
T_CART, T_CONSTRUCTOR, T_RESET = f"{TF}:Cart:Class", f"{TF}:Cart.constructor:Method", f"{TF}:Cart.reset:Method"
T_RECEIPT, T_STORE, T_USE_CART, T_USE_STORE = f"{TF}:Receipt:Class", f"{TF}:Store:Class", f"{TF}:useCart:Hook", f"{TF}:useStore:Hook"
T_CHECKOUT, T_TOTAL = f"{TF}:checkout:Function", f"{TF}:total:Function"
TS_SRC = textwrap.dedent("""\
    export class Cart {
      constructor(public size: number) {
        this.reset()
      }
      reset() {}
    }
    export class Receipt {}
    export class Store<T> {}
    export const useCart = () => new Cart(1)
    export function useStore<S extends Store<Cart>>(s: S) { return s }
    export function checkout() {
      const cart = useCart()
      cart
        .reset()
      cart.reset()
      new Receipt()
      new Receipt()
      return total<Cart>(cart)
    }
    export function total<T>(c: T) { return c }
    """)


def _ts_graph() -> KnowledgeGraph:
    """The TS plug-in's graph of web/src/cart.ts, mounted at frontend/.

    It writes one edge per (caller, callee) of its call edge types, at the line its first call's expression starts:
    checkout()'s hook call is a USES_HOOK edge, and its two `reset()` one edge at line
    13, where the chained call starts. It missed both `new Receipt()`."""
    nodes = [
        Node(f"{TF}:{TF}:File", TF, NodeKind.FILE, TF),
        Node(T_CART, "Cart", NodeKind.CLASS, TF, 1, 6),
        Node(T_CONSTRUCTOR, "constructor", NodeKind.METHOD, TF, 2, 4),
        Node(T_RESET, "reset", NodeKind.METHOD, TF, 5, 5),
        Node(T_RECEIPT, "Receipt", NodeKind.CLASS, TF, 7, 7),
        Node(T_STORE, "Store", NodeKind.CLASS, TF, 8, 8),
        Node(T_USE_CART, "useCart", NodeKind.HOOK, TF, 9, 9),
        Node(T_USE_STORE, "useStore", NodeKind.HOOK, TF, 10, 10),
        Node(T_CHECKOUT, "checkout", NodeKind.FUNCTION, TF, 11, 19),
        Node(T_TOTAL, "total", NodeKind.FUNCTION, TF, 20, 20),
    ]
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    for e in (
        _plugin_edge(T_CONSTRUCTOR, T_RESET, 3),
        _plugin_edge(T_USE_CART, T_CART, 9, call_kind="new"),
        Edge(
            T_CHECKOUT,
            T_USE_CART,
            EdgeType.USES_HOOK,
            1.0,
            {"resolution_tier": "same_file", "call_line": 12, "call_kind": "call", "language": "typescript"},
        ),
        _plugin_edge(T_CHECKOUT, T_RESET, 13),
        _plugin_edge(T_CHECKOUT, T_TOTAL, 18),
    ):
        g.add_edge(e)
    return g


def _ts_occurrences() -> list[Occurrence]:
    """What scip-typescript records for cart.ts."""
    o, src = _hand_occ, TS_SRC
    return [
        o(src, 0, "Cart", TS + "Cart#", end=5),
        o(src, 1, "constructor", TS + "Cart#`<constructor>`().", end=3),  # scip-typescript defines it at the keyword
        o(src, 2, "reset", TS + "Cart#reset()."),
        o(src, 4, "reset", TS + "Cart#reset().", end=4),
        o(src, 6, "Receipt", TS + "Receipt#", end=6),
        o(src, 7, "Store", TS + "Store#", end=7),
        o(src, 8, "useCart", TS + "useCart.", end=8),  # a const: a term
        o(src, 8, "Cart", TS + "Cart#`<constructor>`().", after="new "),  # Cart declares one
        o(src, 9, "useStore", TS + "useStore().", end=9),
        o(src, 9, "Store", TS + "Store#", after="extends "),
        o(src, 9, "Cart", TS + "Cart#", after="Store<"),
        o(src, 10, "checkout", TS + "checkout().", end=18),
        o(src, 11, "useCart", TS + "useCart."),
        o(src, 13, "reset", TS + "Cart#reset()."),
        o(src, 14, "reset", TS + "Cart#reset()."),
        o(src, 15, "Receipt", TS + "Receipt#", after="new "),  # Receipt declares none: the class itself
        o(src, 16, "Receipt", TS + "Receipt#", after="new "),
        o(src, 17, "total", TS + "total()."),
        o(src, 17, "Cart", TS + "Cart#", after="total<"),
        o(src, 19, "total", TS + "total().", end=19),
    ]


def _ts_checkout(tmp_path: Path, project_root: str) -> _Overlaid:
    """The repository `web/`, mounted at frontend/ as `build --frontend` does, and an index made at ``project_root``."""
    web = tmp_path / "web"
    (web / "src").mkdir(parents=True)
    (web / "src" / "cart.ts").write_text(TS_SRC)
    index = ScipIndex("scip-typescript", "0", project_root, [Document("src/cart.ts", "typescript", _ts_occurrences())])
    return _overlay(_ts_graph(), index, tmp_path, {tmp_path: "", web: "frontend/"})


@pytest.fixture
def ts_checkout(tmp_path: Path) -> _Overlaid:
    """cart.ts overlaid with an index made in web/, as scip-typescript records it."""
    return _ts_checkout(tmp_path, (tmp_path / "web").resolve().as_uri())


def test_ts_an_index_lands_where_its_repository_is_mounted(ts_checkout: _Overlaid) -> None:
    """scip-typescript ran in web/, so its paths are web/'s: they become the graph's frontend/ ones."""
    s = ts_checkout.stats
    assert (s.placed_at, s.covered, s.files_expected) == ("frontend/", 1, 1) and " at frontend/)" in s.summary()


def test_ts_an_index_made_elsewhere_is_the_root_repositorys(tmp_path: Path) -> None:
    """An index made on another machine names a folder no mount holds: as before, its paths are the root's."""
    s = _ts_checkout(tmp_path, "file:///elsewhere/web").stats
    assert (s.placed_at, s.documents_in_graph, s.call_sites) == ("", 0, 0)


def test_an_index_whose_recorded_folder_misleads_lands_where_its_paths_match(tmp_path: Path) -> None:
    """scip-java's aggregate step records the folder it ran in, here web/src, while the paths are the repository's: the
    place where the documents are graph files wins, web/'s top."""
    s = _ts_checkout(tmp_path, (tmp_path / "web" / "src").resolve().as_uri()).stats
    assert (s.placed_at, s.documents_in_graph, s.confirmed) == ("frontend/", 1, 6)


def _moved(g: KnowledgeGraph, old: str, new: str) -> KnowledgeGraph:
    """``g`` with every path under ``old`` moved under ``new``."""
    out = KnowledgeGraph()
    for n in g.iter_nodes():
        out.add_node(replace(n, id=n.id.replace(old, new), file_path=n.file_path.replace(old, new, 1)))
    for e in g.get_edges():
        out.add_edge(replace(e, source_id=e.source_id.replace(old, new), target_id=e.target_id.replace(old, new)))
    return out


def test_ts_an_index_lands_at_its_folder_in_a_graph_built_at_real_paths(tmp_path: Path) -> None:
    """A repository's own TS built where it lies (web/src/cart.ts, no frontend/ mount): an index made in web/ records
    paths inside web/, and lands there."""
    web = tmp_path / "web"
    (web / "src").mkdir(parents=True)
    (web / "src" / "cart.ts").write_text(TS_SRC)
    index = ScipIndex("scip-typescript", "0", web.resolve().as_uri(), [Document("src/cart.ts", "typescript", _ts_occurrences())])
    s = _overlay(_moved(_ts_graph(), "frontend/", "web/"), index, tmp_path, {tmp_path: ""}).stats
    assert (s.placed_at, s.documents_in_graph, s.confirmed) == ("web/", 1, 6)


def test_ts_new_reaches_the_class_where_the_plugin_links_it(ts_checkout: _Overlaid) -> None:
    """scip-typescript names `new Cart(1)` after Cart's constructor; the TS plug-in links it to the class. Calls in
    the constructor's body still belong to the constructor."""
    assert ts_checkout.after[(T_USE_CART, T_CART)].metadata["resolution_tier"] == "scip"
    assert not any(t == T_CONSTRUCTOR for _s, t in ts_checkout.after)
    assert ts_checkout.after[(T_CONSTRUCTOR, T_RESET)].metadata["resolution_tier"] == "scip"


def test_ts_any_call_of_a_pair_confirms_its_one_edge_of_any_call_type(ts_checkout: _Overlaid) -> None:
    """The hook call confirms the USES_HOOK edge; both `reset()` confirm the edge at line 13, where the
    chained call's expression starts, though the index finds the name on line 14."""
    (hook,) = ts_checkout.graph.get_edges(edge_type=EdgeType.USES_HOOK)
    assert hook.metadata["resolution_tier"] == "scip" and (T_CHECKOUT, T_USE_CART) not in ts_checkout.after
    reset = [e for e in ts_checkout.graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id == T_RESET and e.source_id == T_CHECKOUT]
    assert [(e.metadata["call_line"], e.metadata["resolution_tier"]) for e in reset] == [(13, "scip")]


def test_ts_an_added_pair_gets_one_edge_at_its_first_call(ts_checkout: _Overlaid) -> None:
    """Without a `sites` count: the TS plug-in writes none."""
    receipt = [e for e in ts_checkout.graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id == T_RECEIPT]
    assert [(e.source_id, e.metadata["call_line"], "sites" in e.metadata) for e in receipt] == [(T_CHECKOUT, 16, False)]


def test_ts_a_type_is_called_only_by_new(ts_checkout: _Overlaid) -> None:
    """In `useStore<S extends Store<Cart>>(`, `Store` followed by `<Cart>>(` is a type argument."""
    assert (T_USE_STORE, T_STORE) not in ts_checkout.after


def test_ts_overlay_confirms_six_calls_and_adds_two(ts_checkout: _Overlaid) -> None:
    s = ts_checkout.stats
    assert (s.call_sites, s.confirmed, s.added, s.replaced, s.kept, s.unmapped_callee) == (8, 6, 2, 0, 0, 0)
