"""Whatever a language calls a definition, every way to ask for it by name finds it."""

from __future__ import annotations

import pytest

from code_intel.advanced.resolve import SYMBOL_KINDS
from code_intel.advanced.resolve import resolve as resolve_for_trace
from code_intel.cli_graph.queries import callers_data, where_data
from code_intel.cli_graph.resolve import resolve
from code_intel.constants import DEFINITION_KINDS, EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

NO_DEFINITION = {
    NodeKind.FILE, NodeKind.FOLDER, NodeKind.EXTERNAL_MODULE, NodeKind.ENDPOINT, NodeKind.WORKFLOW, NodeKind.ACTIVITY,
    NodeKind.COMMUNITY, NodeKind.PROCESS, NodeKind.RAYSERVE_DEPLOYMENT, NodeKind.FEATURE_FLAG, NodeKind.API_CALL,
}  # fmt: skip


def test_every_kind_is_a_definition_or_is_not() -> None:
    """A new kind has to be put on one side: a list that leaves it out hides it from everyone who asks by name."""
    assert frozenset(NodeKind) == DEFINITION_KINDS | NO_DEFINITION
    assert not DEFINITION_KINDS & NO_DEFINITION
    assert set(SYMBOL_KINDS) >= DEFINITION_KINDS


@pytest.fixture(scope="module")
def adapter(tmp_path_factory) -> KuzuAdapter:
    g = KnowledgeGraph()
    for line, kind in enumerate(sorted(DEFINITION_KINDS), 1):
        name = f"The{kind}"
        g.add_node(Node(id=f"src/a.tsx:{name}:{kind}", name=name, kind=kind, file_path="src/a.tsx", start_line=line, end_line=line))
    g.add_node(Node(id="src/b.tsx:Page:Component", name="Page", kind=NodeKind.COMPONENT, file_path="src/b.tsx", start_line=1, end_line=9))
    for target, how in ((NodeKind.COMPONENT, EdgeType.RENDERS), (NodeKind.HOOK, EdgeType.USES_HOOK)):
        g.add_edge(Edge(source_id="src/b.tsx:Page:Component", target_id=f"src/a.tsx:The{target}:{target}", type=how, confidence=1.0))
    a = KuzuAdapter(tmp_path_factory.mktemp("kinds") / "graph.db")
    a.init_db()
    a.bulk_load(g)
    return a


@pytest.mark.parametrize("kind", sorted(DEFINITION_KINDS))
def test_a_definition_is_found_by_its_name(adapter: KuzuAdapter, kind: NodeKind) -> None:
    name = f"The{kind}"
    wanted = f"src/a.tsx:{name}:{kind}"
    assert resolve(adapter, name).node_id == wanted
    assert (best := resolve_for_trace(adapter, name).best) is not None and best.id == wanted
    assert [d["id"] for d in where_data(adapter, name)["definitions"]] == [wanted]


@pytest.mark.parametrize("kind", [NodeKind.COMPONENT, NodeKind.HOOK])
def test_the_component_that_uses_it_is_its_caller(adapter: KuzuAdapter, kind: NodeKind) -> None:
    [found] = where_data(adapter, f"The{kind}")["definitions"]
    assert found["callers"] == 1
    assert [c["id"] for c in callers_data(adapter, found["id"])["callers"]] == ["src/b.tsx:Page:Component"]
