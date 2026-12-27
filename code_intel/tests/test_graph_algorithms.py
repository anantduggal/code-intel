"""Graph algorithms that replaced igraph/leidenalg (GPL): stdlib Tarjan SCC and graspologic-native Leiden."""

from __future__ import annotations

import random

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.community import CallGraph, _build_call_graph, _run_leiden, community_id, detect_communities
from pipeline.dead_code import strongly_connected_components


def _reach(succ: dict[str, set[str]], v: str) -> set[str]:
    seen, todo = {v}, [v]
    while todo:
        for w in succ.get(todo.pop(), ()):
            if w not in seen:
                seen.add(w)
                todo.append(w)
    return seen


def _brute_sccs(edges: list[tuple[str, str]]) -> set[frozenset[str]]:
    succ: dict[str, set[str]] = {}
    for s, t in edges:
        succ.setdefault(s, set()).add(t)
        succ.setdefault(t, set())
    reach = {v: _reach(succ, v) for v in succ}
    return {frozenset(w for w in succ if w in reach[v] and v in reach[w]) for v in succ}


def test_scc_small_shapes() -> None:
    assert strongly_connected_components([]) == []
    sccs = strongly_connected_components([("a", "b"), ("b", "a"), ("b", "c"), ("c", "c"), ("d", "e")])
    assert {frozenset(c) for c in sccs} == {frozenset("ab"), frozenset("c"), frozenset("d"), frozenset("e")}


def test_scc_matches_brute_force_on_random_graphs() -> None:
    rng = random.Random(7)
    for _ in range(300):
        n = rng.randint(1, 12)
        edges = [(f"v{rng.randrange(n)}", f"v{rng.randrange(n)}") for _ in range(rng.randint(0, 30))]
        got = strongly_connected_components(edges)
        assert {frozenset(c) for c in got} == _brute_sccs(edges)
        assert sum(len(c) for c in got) == len({v for e in edges for v in e})


def test_scc_deep_graphs_do_not_recurse() -> None:
    n = 100_000
    cycle = [(f"n{i}", f"n{(i + 1) % n}") for i in range(n)]
    assert [len(c) for c in strongly_connected_components(cycle)] == [n]
    chain = [(f"n{i}", f"n{i + 1}") for i in range(n)]
    assert len(strongly_connected_components(chain)) == n + 1


def test_scc_is_deterministic_for_an_edge_order() -> None:
    edges = [("a", "b"), ("b", "c"), ("c", "a"), ("c", "d"), ("d", "e"), ("e", "d")]
    assert strongly_connected_components(edges) == strongly_connected_components(list(edges))


def test_call_graph_folds_to_undirected_weights() -> None:
    cg = CallGraph(edges=[("a", "b", 1.0), ("b", "a", 0.5), ("a", "b", 0.5), ("c", "c", 1.0)])
    assert cg.undirected_weights() == [("a", "b", 2.0)]


def two_clusters() -> KnowledgeGraph:
    g = KnowledgeGraph()
    for cluster in ("orders", "cart"):
        for i in range(5):
            g.add_node(Node(id=f"shop/{cluster}.py:{cluster}_{i}:Function", name=f"{cluster}_{i}", kind=NodeKind.FUNCTION, file_path=f"shop/{cluster}.py"))
        for i in range(5):
            for j in range(5):
                if i != j:
                    g.add_edge(Edge(source_id=f"shop/{cluster}.py:{cluster}_{i}:Function", target_id=f"shop/{cluster}.py:{cluster}_{j}:Function", type=EdgeType.CALLS))
    g.add_edge(Edge(source_id="shop/orders.py:orders_0:Function", target_id="shop/cart.py:cart_0:Function", type=EdgeType.CALLS, confidence=0.5))
    g.add_node(Node(id="shop/misc.py:lonely:Function", name="lonely", kind=NodeKind.FUNCTION, file_path="shop/misc.py"))
    return g


def test_leiden_splits_two_clusters_deterministically() -> None:
    g = two_clusters()
    cg = _build_call_graph(g)
    assert cg.in_degree["shop/cart.py:cart_0:Function"] == 5
    parts = _run_leiden(cg, 0.3)
    named = [{cg.vertex_ids[i].split(":")[1].split("_")[0] for i in p} for p in parts]
    assert sorted(map(sorted, named)) == [["cart"], ["orders"]] and [len(p) for p in parts] == [5, 5]
    assert _run_leiden(cg, 0.3) == parts
    assert _run_leiden(CallGraph(), 0.3) == []
    self_only = CallGraph(edges=[("x", "x", 1.0)], vertex_ids=["x"])
    assert _run_leiden(self_only, 0.3) == [[0]]


def test_detect_communities_end_to_end(tmp_path) -> None:
    g = detect_communities(two_clusters(), tmp_path)
    member_of = {e.source_id: e.target_id for e in g.iter_edges() if e.type == EdgeType.MEMBER_OF}
    assert len(member_of) == 11
    assert len(set(member_of.values())) == 3  # two clusters + the isolated function's own community
    orders = {member_of[f"shop/orders.py:orders_{i}:Function"] for i in range(5)}
    cart = {member_of[f"shop/cart.py:cart_{i}:Function"] for i in range(5)}
    assert len(orders) == 1 and len(cart) == 1 and orders != cart
    # cart_0 is the only symbol with in-degree 5 (four cart callers + orders_0): top of its community
    assert g.get_node(cart.pop()).metadata["top_symbols"][0] == "cart_0"


def _communities(g: KnowledgeGraph) -> dict[str, tuple[str, frozenset[str]]]:
    members: dict[str, set[str]] = {}
    for e in g.iter_edges():
        if e.type == EdgeType.MEMBER_OF:
            members.setdefault(e.target_id, set()).add(e.source_id)
    nodes = {cid: g.get_node(cid) for cid in members}
    assert all(nodes.values()), "every MEMBER_OF edge ends at a stored community"
    return {cid: (node.name, frozenset(members[cid])) for cid, node in nodes.items() if node}


def test_no_folder_name_is_special_to_a_community(tmp_path) -> None:
    """A folder that code-intel shortened by its name lost its description too: AGENTS.md is looked up by the whole path."""
    (tmp_path / "example" / "services").mkdir(parents=True)
    (tmp_path / "example" / "services" / "AGENTS.md").write_text("# Services\n\nTakes the payments.\n")
    g = KnowledgeGraph()
    path = "example/services/pay/handler.py"
    g.add_node(Node(id=f"{path}:pay:Function", name="pay", kind=NodeKind.FUNCTION, file_path=path))
    found = [(n.name, n.metadata or {}) for n in detect_communities(g, tmp_path).iter_nodes() if n.kind == NodeKind.COMMUNITY]
    assert [(name, about["directories"], about["intent"]) for name, about in found] == [
        ("example/services", ["example/services"], "Takes the payments.")
    ]


def test_adding_a_symbol_leaves_every_other_community_untouched(tmp_path) -> None:
    """Community ids come from their first members, so one new community does not renumber the rest.

    With positional ids, a one-function edit on Django left the partition unchanged but moved 6026 community ids, and
    the storage delta of the edit held 5669 Community rows: the database was rewritten instead of patched.
    """
    before = _communities(detect_communities(two_clusters(), tmp_path))
    grown = two_clusters()
    # sorts before every other symbol, so a positional numbering would have shifted all three ids
    grown.add_node(Node(id="shop/aaa.py:added:Function", name="added", kind=NodeKind.FUNCTION, file_path="shop/aaa.py"))
    after = _communities(detect_communities(grown, tmp_path))
    assert set(after) - set(before) == {community_id(["shop/aaa.py:added:Function"])}
    assert {cid: after[cid] for cid in before} == before  # same ids, names and members
    assert all(cid == community_id(members) for cid, (_name, members) in after.items())
