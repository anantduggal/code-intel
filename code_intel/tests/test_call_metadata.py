"""Tests for CALLS edge metadata enrichment (GRPH-02).

Verifies that every CALLS edge carries:
  - call_type: str (one of "simple", "self_method", "self_attr_method", "attribute")
  - arg_count: int (number of arguments at the call site)
  - is_method: bool (True for all call_types except "simple")
  - source_line: int (same value as call_line)

Plus backward-compatible fields:
  - call_line: int (1-indexed line of the call expression)
  - resolution_tier: str (which tier resolved the call)
"""

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.call_tracer import (
    RawCall,
    _build_edge_metadata,
    _count_call_args,
    _parse_call_node,
)

import tree_sitter_python
from tree_sitter import Language, Parser

PY_LANGUAGE = Language(tree_sitter_python.language())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse_first_call(source: str):
    """Parse Python source and return the first call node found."""
    parser = Parser(PY_LANGUAGE)
    tree = parser.parse(source.encode("utf-8"))

    def _find_call(node):
        if node.type == "call":
            return node
        for child in node.children:
            result = _find_call(child)
            if result is not None:
                return result
        return None

    return _find_call(tree.root_node)


# ---------------------------------------------------------------------------
# _count_call_args tests
# ---------------------------------------------------------------------------


class TestCountCallArgs:
    """Test arg_count extraction from tree-sitter call nodes."""

    def test_no_args(self):
        call_node = _parse_first_call("bar()")
        assert _count_call_args(call_node) == 0

    def test_two_positional_args(self):
        call_node = _parse_first_call("foo(a, b)")
        assert _count_call_args(call_node) == 2

    def test_three_args(self):
        call_node = _parse_first_call("obj.method(a, b, c)")
        assert _count_call_args(call_node) == 3

    def test_keyword_arg_counted(self):
        call_node = _parse_first_call("foo(a, key=value)")
        assert _count_call_args(call_node) == 2

    def test_star_args(self):
        call_node = _parse_first_call("foo(*args, **kwargs)")
        assert _count_call_args(call_node) == 2

    def test_method_call_excludes_self(self):
        """self.method(x, y) -> arg_count should be 2, not include self."""
        call_node = _parse_first_call("self.method(x, y)")
        assert _count_call_args(call_node) == 2

    def test_single_arg(self):
        call_node = _parse_first_call("print(hello)")
        assert _count_call_args(call_node) == 1


# ---------------------------------------------------------------------------
# _build_edge_metadata tests
# ---------------------------------------------------------------------------


class TestBuildEdgeMetadata:
    """Test the centralized metadata builder."""

    def _make_raw_call(self, call_type: str = "simple", arg_count: int = 0, call_line: int = 10):
        return RawCall(
            caller_node_id="file.py:func:Function",
            caller_file="file.py",
            call_name="target",
            call_line=call_line,
            call_type=call_type,
            arg_count=arg_count,
            receiver=None,
            attr_chain=None,
            enclosing_class_id=None,
        )

    def test_simple_call_metadata(self):
        call = self._make_raw_call(call_type="simple", arg_count=2, call_line=42)
        meta = _build_edge_metadata(call, "same_file")
        assert meta["call_type"] == "simple"
        assert meta["arg_count"] == 2
        assert meta["is_method"] is False
        assert meta["source_line"] == 42
        assert meta["call_line"] == 42
        assert meta["resolution_tier"] == "same_file"

    def test_self_method_metadata(self):
        call = self._make_raw_call(call_type="self_method", arg_count=1)
        meta = _build_edge_metadata(call, "receiver_method")
        assert meta["call_type"] == "self_method"
        assert meta["arg_count"] == 1
        assert meta["is_method"] is True

    def test_self_attr_method_metadata(self):
        call = self._make_raw_call(call_type="self_attr_method", arg_count=0)
        meta = _build_edge_metadata(call, "receiver_method")
        assert meta["is_method"] is True

    def test_attribute_call_metadata(self):
        call = self._make_raw_call(call_type="attribute", arg_count=3)
        meta = _build_edge_metadata(call, "import_resolved")
        assert meta["call_type"] == "attribute"
        assert meta["arg_count"] == 3
        assert meta["is_method"] is True

    def test_backward_compat_fields_present(self):
        """call_line and resolution_tier must remain for backward compatibility."""
        call = self._make_raw_call(call_line=99)
        meta = _build_edge_metadata(call, "global_fuzzy")
        assert meta["call_line"] == 99
        assert meta["resolution_tier"] == "global_fuzzy"

    def test_source_line_equals_call_line(self):
        call = self._make_raw_call(call_line=55)
        meta = _build_edge_metadata(call, "same_file")
        assert meta["source_line"] == meta["call_line"]

    def test_all_six_keys_present(self):
        """Every metadata dict must have exactly these 6 keys."""
        call = self._make_raw_call()
        meta = _build_edge_metadata(call, "same_file")
        expected_keys = {"call_line", "resolution_tier", "call_type", "arg_count", "is_method", "source_line"}
        assert set(meta.keys()) == expected_keys


# ---------------------------------------------------------------------------
# _parse_call_node arg_count integration tests
# ---------------------------------------------------------------------------


class TestParseCallNodeArgCount:
    """Verify _parse_call_node populates arg_count on RawCall."""

    def test_simple_call_arg_count(self):
        call_node = _parse_first_call("foo(a, b)")
        raw = _parse_call_node(call_node, "file.py:func:Function", "file.py", None)
        assert raw is not None
        assert raw.arg_count == 2
        assert raw.call_type == "simple"

    def test_method_call_arg_count(self):
        call_node = _parse_first_call("self.method(x)")
        raw = _parse_call_node(call_node, "file.py:MyClass.func:Method", "file.py", "file.py:MyClass:Class")
        assert raw is not None
        assert raw.arg_count == 1
        assert raw.call_type == "self_method"

    def test_no_arg_call(self):
        call_node = _parse_first_call("bar()")
        raw = _parse_call_node(call_node, "file.py:func:Function", "file.py", None)
        assert raw is not None
        assert raw.arg_count == 0

    def test_attribute_call_arg_count(self):
        call_node = _parse_first_call("obj.method(a, b, c)")
        raw = _parse_call_node(call_node, "file.py:func:Function", "file.py", None)
        assert raw is not None
        assert raw.arg_count == 3
        assert raw.call_type == "attribute"


# ---------------------------------------------------------------------------
# Cypher CONTAINS filtering integration tests
# ---------------------------------------------------------------------------


class TestCypherMetadataFiltering:
    """Integration tests: Cypher CONTAINS queries filter persisted CALLS edge metadata.

    Builds a minimal KnowledgeGraph with 4 Function nodes and 3 CALLS edges,
    persists to a temporary KuzuDB, then verifies that CONTAINS-based Cypher
    queries correctly filter edges by call_type and is_method metadata fields.
    """

    def _build_loaded_adapter(self, db_path):
        """Construct a KuzuAdapter with a pre-loaded test graph."""
        graph = KnowledgeGraph()

        # 4 Function nodes
        for node_id, name in [
            ("test.py:func_a:Function", "func_a"),
            ("test.py:func_b:Function", "func_b"),
            ("test.py:func_c:Function", "func_c"),
            ("test.py:func_d:Function", "func_d"),
        ]:
            graph.add_node(Node(id=node_id, name=name, kind=NodeKind.FUNCTION, file_path="test.py"))

        # Edge A->B: simple call, not a method
        graph.add_edge(Edge(
            source_id="test.py:func_a:Function",
            target_id="test.py:func_b:Function",
            type=EdgeType.CALLS,
            metadata={
                "call_type": "simple",
                "is_method": False,
                "arg_count": 2,
                "source_line": 10,
                "call_line": 10,
                "resolution_tier": "same_file",
            },
        ))

        # Edge A->C: simple call, not a method
        graph.add_edge(Edge(
            source_id="test.py:func_a:Function",
            target_id="test.py:func_c:Function",
            type=EdgeType.CALLS,
            metadata={
                "call_type": "simple",
                "is_method": False,
                "arg_count": 0,
                "source_line": 20,
                "call_line": 20,
                "resolution_tier": "same_file",
            },
        ))

        # Edge B->D: self_method call, is a method
        graph.add_edge(Edge(
            source_id="test.py:func_b:Function",
            target_id="test.py:func_d:Function",
            type=EdgeType.CALLS,
            metadata={
                "call_type": "self_method",
                "is_method": True,
                "arg_count": 1,
                "source_line": 30,
                "call_line": 30,
                "resolution_tier": "receiver_method",
            },
        ))

        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        adapter.bulk_load(graph)
        return adapter

    def test_filter_by_call_type_simple(self, tmp_path):
        """Cypher CONTAINS on call_type='simple' returns exactly 2 edges."""
        adapter = self._build_loaded_adapter(tmp_path / "db1")
        result = adapter.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
            "WHERE r.type = 'CALLS' AND r.metadata CONTAINS '\"call_type\": \"simple\"' "
            "RETURN count(*)"
        )
        assert result == [[2]]

    def test_filter_by_is_method_true(self, tmp_path):
        """Cypher CONTAINS on is_method=true returns exactly 1 edge."""
        adapter = self._build_loaded_adapter(tmp_path / "db2")
        result = adapter.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
            "WHERE r.type = 'CALLS' AND r.metadata CONTAINS '\"is_method\": true' "
            "RETURN count(*)"
        )
        assert result == [[1]]

    def test_filter_by_call_type_no_match(self, tmp_path):
        """Cypher CONTAINS on call_type='attribute' returns 0 (no such edges)."""
        adapter = self._build_loaded_adapter(tmp_path / "db3")
        result = adapter.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
            "WHERE r.type = 'CALLS' AND r.metadata CONTAINS '\"call_type\": \"attribute\"' "
            "RETURN count(*)"
        )
        assert result == [[0]]
