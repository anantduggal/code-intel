"""The build summary and the database describe the same stored graph."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.differential import INITIAL_FILES, Repo, build, load


def test_normalize_for_storage_matches_bulk_load_rule() -> None:
    g = KnowledgeGraph()
    for name in ("cart", "order"):
        g.add_node(Node(id=f"shop/{name}.py:{name}:Function", name=name, kind=NodeKind.FUNCTION, file_path=f"shop/{name}.py"))
    a, b = "shop/cart.py:cart:Function", "shop/order.py:order:Function"
    g.add_edge(Edge(a, b, EdgeType.CALLS, 0.5, {"resolution_tier": "global_fuzzy"}))
    g.add_edge(Edge(a, b, EdgeType.CALLS, 0.9, {"resolution_tier": "import_resolved"}))  # duplicate, higher
    g.add_edge(Edge(a, b, EdgeType.CALLS, 0.9, {"resolution_tier": "same_file"}))  # tie: first kept
    g.add_edge(Edge(a, b, EdgeType.USES_TYPE, 0.8))  # other type: kept
    g.add_edge(Edge(a, "external:requests:Module", EdgeType.CALLS, 0.3))  # dangling
    g.add_node(
        Node(id="<external>:CouponCode:ExternalModule", name="CouponCode", kind=NodeKind.EXTERNAL_MODULE, file_path="<external>")
    )  # referenced by nothing: dropped
    g.add_node(Node(id="<external>:Money:ExternalModule", name="Money", kind=NodeKind.EXTERNAL_MODULE, file_path="<external>"))
    g.add_edge(Edge(a, "<external>:Money:ExternalModule", EdgeType.USES_TYPE, 0.7))  # referenced: kept
    assert g.normalize_for_storage() == (1, 2, 1)
    assert g.get_node("<external>:CouponCode:ExternalModule") is None
    assert g.get_node("<external>:Money:ExternalModule") is not None
    calls = g.get_edges(edge_type=EdgeType.CALLS)
    assert len(calls) == 1 and calls[0].metadata["resolution_tier"] == "import_resolved"
    assert g.edge_count == 3
    assert g.normalize_for_storage() == (0, 0, 0)  # idempotent


def test_the_first_in_the_text_speaks_for_a_joined_link_and_no_metadata_is_encoded(monkeypatch) -> None:
    """Of two that are as sure. Which one was found first would say another one after an update."""
    graph = KnowledgeGraph()
    for name in ("b", "a"):
        graph.add_node(Node(id=name, name=name, kind=NodeKind.FUNCTION, file_path="shop.py"))
    first = Edge("a", "b", EdgeType.CALLS, 0.9, {"line": 9})
    tied = Edge("a", "b", EdgeType.CALLS, 0.9, {"line": 1})
    weak = Edge("a", "b", EdgeType.CALLS, 0.5)
    other = Edge("a", "b", EdgeType.USES_TYPE)
    reverse = Edge("b", "a", EdgeType.CALLS)
    for edge in (reverse, other, weak, first, tied):
        graph.add_edge(edge)

    raw = KnowledgeGraph()
    for edge in graph.iter_edges():
        raw.add_edge(edge)
    raw.canonicalize_order()
    assert raw.edges() == [tied, first, weak, other, reverse]

    def unexpected_dump(*args, **kwargs):
        raise AssertionError("Normalized triples are unique")

    monkeypatch.setattr("code_intel.graph.json.dumps", unexpected_dump)
    graph.canonicalize_order(normalize=True)
    assert [n.id for n in graph.iter_nodes()] == ["a", "b"]
    calls = [[0.5, {}, ["line"]], [0.9, {}], [0.9, {"line": 9}]]  # what each says other than the link, and what it does not say
    assert graph.edges() == [replace(tied, metadata={"line": 1, "places": [[1], [9]], "calls": calls}), other, reverse]


def _summary_edges(output: str) -> dict[str, int]:
    block = output.split("Edges by type:\n", 1)[1]
    out = {}
    for line in block.splitlines():
        m = re.match(r"^    (\w+): (\d+)$", line)
        if not m:
            break
        out[m.group(1)] = int(m.group(2))
    return out


def test_summary_and_database_agree(tmp_path: Path, monkeypatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    db = tmp_path / "state" / "graph.db"
    output = build(repo.path, db, incremental=False)

    summary = _summary_edges(output)
    read: dict[str, int] = {}
    for e in load(db).iter_edges():
        read[e.type.value] = read.get(e.type.value, 0) + 1
    adapter = GraphStore(resolve_graph(db))
    adapter.init_db()
    rows = adapter.query(
        "SELECT r.type, count(*) FROM Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num = r.target GROUP BY r.type"
    )
    stored = {t: int(n) for t, n in rows}
    assert summary == read == stored
