"""Every node kind gets a searchable text record, so no node is unfindable by name."""

from __future__ import annotations

import pytest

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from search import text_repr
from search.bm25 import build_bm25_index
from search.text_repr import generate_text_representations


def _node(kind: NodeKind, **kw) -> Node:
    name = kw.pop("name", f"Sample{kind.value}")
    path = kw.pop("file_path", "frontend/src/shop/widget.ts")
    return Node(id=f"{path}:{name}:{kind.value}", name=name, kind=kind, file_path=path, **kw)


@pytest.mark.parametrize("kind", list(NodeKind))
def test_every_kind_has_a_record_with_its_name(kind):
    graph = KnowledgeGraph()
    node = _node(kind)
    graph.add_node(node)
    text = generate_text_representations(graph)[node.id]
    assert node.name in text or node.file_path in text


def test_interface_record_includes_its_fields():
    node = _node(NodeKind.INTERFACE, name="CartLine", source="interface CartLine { productId: string; quantity: number }")
    graph = KnowledgeGraph()
    graph.add_node(node)
    index = build_bm25_index(generate_text_representations(graph))
    assert index.search("productId")[0][0] == node.id


def test_component_and_hook_carry_their_kind_word():
    graph = KnowledgeGraph()
    comp = _node(NodeKind.COMPONENT, name="CheckoutButton", parameters="({ cart })")
    hook = _node(NodeKind.HOOK, name="useDarkMode")
    graph.add_node(comp)
    graph.add_node(hook)
    reprs = generate_text_representations(graph)
    assert "component" in reprs[comp.id] and "({ cart })" in reprs[comp.id]
    assert "hook" in reprs[hook.id]


def test_feature_flag_and_api_call_records_use_their_metadata():
    graph = KnowledgeGraph()
    flag = Node(id="flag:dark-mode", name="dark-mode", kind=NodeKind.FEATURE_FLAG, file_path="",
                metadata={"flag_key": "dark-mode", "be_enum_name": "DARK_MODE", "possible_values": ["on", "off"]})
    call = _node(NodeKind.API_CALL, name="POST /api/orders",
                 metadata={"http_method": "POST", "url_path": "/api/orders", "func_name": "placeOrder"})
    graph.add_node(flag)
    graph.add_node(call)
    reprs = generate_text_representations(graph)
    assert "DARK_MODE" in reprs[flag.id] and "feature flag" in reprs[flag.id]
    assert "placeOrder" in reprs[call.id]


def test_a_kind_without_a_builder_falls_back_to_name_path_docstring(monkeypatch):
    monkeypatch.delitem(text_repr._REPR_DISPATCH, NodeKind.CONSTANT)
    node = _node(NodeKind.CONSTANT, name="MAX_CART_ITEMS", docstring="Upper bound on lines per cart.")
    graph = KnowledgeGraph()
    graph.add_node(node)
    text = generate_text_representations(graph)[node.id]
    assert "MAX_CART_ITEMS" in text and "Upper bound" in text
