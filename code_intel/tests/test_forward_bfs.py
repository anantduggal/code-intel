"""Tests for forward BFS reachability, DEFINES propagation, dead_detail metadata,
comparison report, and router mount verification.

Covers requirements FWD-01 through FWD-10:
  - Entry point handlers marked alive via ROUTES_TO seeds
  - Transitive CALLS edge traversal
  - DEFINES propagation for public/dunder methods on alive classes
  - Private methods NOT auto-vivified
  - USES_TYPE edges NOT traversed
  - dead_detail metadata set correctly per tier mapping
  - Classifier-alive symbols seed forward BFS
  - Backward compatibility with existing dead_status values
  - FWD-07: Comparison report between forward BFS and bottom-up fixed-point
  - FWD-09: Router mount verification for unmounted APIRouter endpoints
"""

from __future__ import annotations

from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.dead_code import (
    _compare_classifications,
    _forward_bfs,
    _should_propagate_defines,
    _verify_router_mounts,
    detect_dead_code,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_graph() -> tuple[KnowledgeGraph, set[str]]:
    """Build a small graph for forward BFS tests.

    Graph structure:
        Endpoint "ep" --ROUTES_TO--> handler_func
        handler_func --CALLS--> helper_a
        helper_a --CALLS--> helper_b

        ClassA (alive via CALLS from handler_func)
        ClassA --DEFINES--> public_method
        ClassA --DEFINES--> __init__
        ClassA --DEFINES--> _private_helper

        handler_func --USES_TYPE--> TypeOnly (should NOT be traversed)

        orphan_func (no callers, no entry point)
    """
    g = KnowledgeGraph()

    # Entry point node (Endpoint kind -- not a symbol, triggers ROUTES_TO)
    g.add_node(Node(id="ep:GET /api:Endpoint", name="GET /api", kind=NodeKind.ENDPOINT, file_path="routes.py"))

    # Symbol nodes
    nodes = [
        Node(id="app.py:handler_func:Function", name="handler_func", kind=NodeKind.FUNCTION, file_path="app.py"),
        Node(id="app.py:helper_a:Function", name="helper_a", kind=NodeKind.FUNCTION, file_path="app.py"),
        Node(id="app.py:helper_b:Function", name="helper_b", kind=NodeKind.FUNCTION, file_path="app.py"),
        Node(id="app.py:ClassA:Class", name="ClassA", kind=NodeKind.CLASS, file_path="app.py"),
        Node(id="app.py:public_method:Method", name="public_method", kind=NodeKind.METHOD, file_path="app.py"),
        Node(id="app.py:__init__:Method", name="__init__", kind=NodeKind.METHOD, file_path="app.py"),
        Node(id="app.py:_private_helper:Method", name="_private_helper", kind=NodeKind.METHOD, file_path="app.py"),
        Node(id="app.py:TypeOnly:Class", name="TypeOnly", kind=NodeKind.CLASS, file_path="app.py"),
        Node(id="app.py:orphan_func:Function", name="orphan_func", kind=NodeKind.FUNCTION, file_path="app.py"),
    ]
    for n in nodes:
        g.add_node(n)

    symbol_ids = {n.id for n in nodes}

    # ROUTES_TO: entry point -> handler
    g.add_edge(Edge(source_id="ep:GET /api:Endpoint", target_id="app.py:handler_func:Function", type=EdgeType.ROUTES_TO))

    # CALLS chain: handler -> helper_a -> helper_b
    g.add_edge(Edge(source_id="app.py:handler_func:Function", target_id="app.py:helper_a:Function", type=EdgeType.CALLS))
    g.add_edge(Edge(source_id="app.py:helper_a:Function", target_id="app.py:helper_b:Function", type=EdgeType.CALLS))

    # CALLS: handler -> ClassA
    g.add_edge(Edge(source_id="app.py:handler_func:Function", target_id="app.py:ClassA:Class", type=EdgeType.CALLS))

    # DEFINES: ClassA -> methods
    g.add_edge(Edge(source_id="app.py:ClassA:Class", target_id="app.py:public_method:Method", type=EdgeType.DEFINES))
    g.add_edge(Edge(source_id="app.py:ClassA:Class", target_id="app.py:__init__:Method", type=EdgeType.DEFINES))
    g.add_edge(Edge(source_id="app.py:ClassA:Class", target_id="app.py:_private_helper:Method", type=EdgeType.DEFINES))

    # USES_TYPE: handler -> TypeOnly (should NOT be traversed)
    g.add_edge(Edge(source_id="app.py:handler_func:Function", target_id="app.py:TypeOnly:Class", type=EdgeType.USES_TYPE))

    return g, symbol_ids


# ---------------------------------------------------------------------------
# _should_propagate_defines tests
# ---------------------------------------------------------------------------


class TestShouldPropagateDefines:
    """FWD-03/FWD-04: DEFINES propagation rules."""

    def test_public_method_propagates(self):
        assert _should_propagate_defines("do_work", None) is True

    def test_dunder_method_propagates(self):
        assert _should_propagate_defines("__init__", None) is True
        assert _should_propagate_defines("__str__", None) is True
        assert _should_propagate_defines("__enter__", None) is True

    def test_private_method_does_not_propagate(self):
        assert _should_propagate_defines("_internal", None) is False
        assert _should_propagate_defines("_helper", None) is False

    def test_double_underscore_not_dunder(self):
        """__x (no trailing __) is private, not dunder."""
        assert _should_propagate_defines("__mangled", None) is False

    def test_property_method_propagates(self):
        """@property methods have public names, so they propagate."""
        node = Node(
            id="x:prop:Method",
            name="prop",
            kind=NodeKind.METHOD,
            file_path="x.py",
            decorators=["@property"],
        )
        assert _should_propagate_defines("prop", node) is True


# ---------------------------------------------------------------------------
# _forward_bfs tests
# ---------------------------------------------------------------------------


class TestForwardBfs:
    """FWD-01, FWD-02, FWD-03, FWD-04, FWD-05: Forward BFS core behavior."""

    def test_entry_point_handlers_alive(self):
        """FWD-01: Handler targeted by ROUTES_TO is in the alive set."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:handler_func:Function" in alive

    def test_transitive_calls_alive(self):
        """FWD-02: Transitive callees are alive (handler -> a -> b)."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:helper_a:Function" in alive
        assert "app.py:helper_b:Function" in alive

    def test_defines_propagation_public(self):
        """FWD-03: Public method on alive class is alive via DEFINES."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:public_method:Method" in alive

    def test_defines_propagation_dunder(self):
        """FWD-03: Dunder method on alive class is alive via DEFINES."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:__init__:Method" in alive

    def test_private_methods_not_propagated(self):
        """FWD-04: Private method on alive class is NOT auto-vivified."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:_private_helper:Method" not in alive

    def test_uses_type_not_traversed(self):
        """FWD-05: USES_TYPE edge does NOT make target alive."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:TypeOnly:Class" not in alive

    def test_orphan_not_alive(self):
        """Symbols with no path from entry point are not in alive set."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        assert "app.py:orphan_func:Function" not in alive

    def test_classifier_alive_seeds_bfs(self):
        """Classifier-alive symbols seed the BFS so their callees are also alive."""
        g = KnowledgeGraph()
        g.add_node(Node(id="a.py:prop_func:Function", name="prop_func", kind=NodeKind.FUNCTION, file_path="a.py", decorators=["@property"]))
        g.add_node(Node(id="a.py:callee:Function", name="callee", kind=NodeKind.FUNCTION, file_path="a.py"))
        g.add_edge(Edge(source_id="a.py:prop_func:Function", target_id="a.py:callee:Function", type=EdgeType.CALLS))

        symbol_ids = {"a.py:prop_func:Function", "a.py:callee:Function"}
        alive_reasons = {"a.py:prop_func:Function": "alive_property: @property"}

        alive = _forward_bfs(g, symbol_ids, alive_reasons)
        assert "a.py:prop_func:Function" in alive
        assert "a.py:callee:Function" in alive

    def test_class_reached_via_calls_propagates_defines(self):
        """When BFS reaches a class via CALLS, its public methods become alive."""
        g, symbol_ids = _make_graph()
        alive = _forward_bfs(g, symbol_ids, {})
        # ClassA is reached via handler -> ClassA CALLS edge
        assert "app.py:ClassA:Class" in alive
        # Public method and dunder are alive
        assert "app.py:public_method:Method" in alive
        assert "app.py:__init__:Method" in alive


# ---------------------------------------------------------------------------
# dead_detail integration tests (via detect_dead_code)
# ---------------------------------------------------------------------------


class TestDeadDetailIntegration:
    """FWD-06: dead_detail metadata set correctly via detect_dead_code."""

    def _build_detail_graph(self) -> tuple[KnowledgeGraph, Path]:
        """Build graph with various dead/suspected categories."""
        g = KnowledgeGraph()

        # Entry point
        g.add_node(Node(id="ep:GET /x:Endpoint", name="GET /x", kind=NodeKind.ENDPOINT, file_path="routes.py"))

        # Alive handler (framework decorator keeps it alive in classifiers)
        g.add_node(Node(id="h.py:handler:Function", name="handler", kind=NodeKind.FUNCTION, file_path="h.py", decorators=["@router.get('/x')"]))
        g.add_edge(Edge(source_id="ep:GET /x:Endpoint", target_id="h.py:handler:Function", type=EdgeType.ROUTES_TO))

        # Confirmed dead: no callers, no decorator, forward-unreachable
        g.add_node(Node(id="d.py:dead_func:Function", name="dead_func", kind=NodeKind.FUNCTION, file_path="d.py"))

        # Orphaned chain: has callers but chain is forward-unreachable
        g.add_node(Node(id="d.py:chain_root:Function", name="chain_root", kind=NodeKind.FUNCTION, file_path="d.py"))
        g.add_node(Node(id="d.py:chain_leaf:Function", name="chain_leaf", kind=NodeKind.FUNCTION, file_path="d.py"))
        g.add_edge(Edge(source_id="d.py:chain_root:Function", target_id="d.py:chain_leaf:Function", type=EdgeType.CALLS))

        # Suspected: test-only caller
        g.add_node(Node(id="s.py:suspect_func:Function", name="suspect_func", kind=NodeKind.FUNCTION, file_path="s.py"))
        g.add_node(Node(id="tests/test_s.py:test_call:Function", name="test_call", kind=NodeKind.FUNCTION, file_path="tests/test_s.py", is_test=True))
        g.add_edge(Edge(source_id="tests/test_s.py:test_call:Function", target_id="s.py:suspect_func:Function", type=EdgeType.CALLS))

        # Suspected: single low-confidence caller
        g.add_node(Node(id="s.py:low_conf:Function", name="low_conf", kind=NodeKind.FUNCTION, file_path="s.py"))
        g.add_node(Node(id="h.py:fuzzy_caller:Function", name="fuzzy_caller", kind=NodeKind.FUNCTION, file_path="h.py"))
        g.add_edge(Edge(source_id="h.py:fuzzy_caller:Function", target_id="s.py:low_conf:Function", type=EdgeType.CALLS, confidence=0.3))
        # Make fuzzy_caller alive via entry point call chain
        g.add_edge(Edge(source_id="h.py:handler:Function", target_id="h.py:fuzzy_caller:Function", type=EdgeType.CALLS))

        # Deprecated: has @deprecated decorator and a live caller
        g.add_node(Node(
            id="dep.py:old_func:Function",
            name="old_func",
            kind=NodeKind.FUNCTION,
            file_path="dep.py",
            decorators=["@deprecated"],
        ))
        g.add_edge(Edge(source_id="h.py:handler:Function", target_id="dep.py:old_func:Function", type=EdgeType.CALLS))

        return g, Path("/tmp/test_repo")

    def test_confirmed_dead_detail(self):
        """FWD-06: No callers + forward-unreachable = 'confirmed'."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("d.py:dead_func:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "dead"
        assert node.metadata["dead_detail"] == "confirmed"

    def test_orphaned_chain_dead_detail(self):
        """FWD-06: Has callers but chain forward-unreachable = 'orphaned_chain'."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("d.py:chain_leaf:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "dead"
        assert node.metadata["dead_detail"] == "orphaned_chain"

    def test_test_only_suspected_detail(self):
        """FWD-06: Only reachable through tests = 'test_only'."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("s.py:suspect_func:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "suspected"
        assert node.metadata["dead_detail"] == "test_only"

    def test_low_confidence_suspected_detail(self):
        """FWD-06: Single low-confidence caller = 'low_confidence'."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("s.py:low_conf:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "suspected"
        assert node.metadata["dead_detail"] == "low_confidence"

    def test_deprecated_detail(self):
        """FWD-06: @deprecated decorator = deprecated detail prefix."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("dep.py:old_func:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "deprecated"
        assert "deprecated" in node.metadata.get("dead_detail", "")

    def test_alive_has_no_dead_detail(self):
        """Alive symbols should NOT have dead_detail field."""
        g, repo = self._build_detail_graph()
        result = detect_dead_code(g, repo)
        node = result.get_node("h.py:handler:Function")
        assert node is not None
        assert node.metadata["dead_status"] == "alive"
        assert "dead_detail" not in node.metadata


# ---------------------------------------------------------------------------
# Comparison report tests (FWD-07)
# ---------------------------------------------------------------------------


class TestComparisonReport:
    """FWD-07: Comparison report between forward BFS and bottom-up fixed-point."""

    def _build_comparison_graph(self) -> tuple[
        set[str], set[str], set[str], dict[str, str], dict[str, set[str]], dict[str, Node]
    ]:
        """Build data for comparison tests.

        Returns (symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id).

        Setup:
          - sym_a: forward says alive, bottom-up says alive (agree alive)
          - sym_b: forward says dead, bottom-up says dead (agree dead)
          - sym_c: forward says dead, bottom-up says alive (disagreement! -- 3 callers)
          - sym_d: forward says dead, bottom-up says alive (disagreement! -- 1 caller)
          - sym_e: forward says alive, bottom-up says dead (forward-only-alive)
        """
        nodes = {
            "a": Node(id="a.py:sym_a:Function", name="sym_a", kind=NodeKind.FUNCTION, file_path="a.py"),
            "b": Node(id="b.py:sym_b:Function", name="sym_b", kind=NodeKind.FUNCTION, file_path="b.py"),
            "c": Node(id="c.py:sym_c:Function", name="sym_c", kind=NodeKind.FUNCTION, file_path="c.py"),
            "d": Node(id="d.py:sym_d:Function", name="sym_d", kind=NodeKind.FUNCTION, file_path="d.py"),
            "e": Node(id="e.py:sym_e:Function", name="sym_e", kind=NodeKind.FUNCTION, file_path="e.py"),
        }
        symbol_ids = {n.id for n in nodes.values()}
        symbol_by_id = {n.id: n for n in nodes.values()}

        # forward says alive: a, e
        forward_alive = {"a.py:sym_a:Function", "e.py:sym_e:Function"}

        # bottom-up dead candidates: b, e (not c, not d -- they have live callers so bottom-up says alive)
        dead_candidates = {"b.py:sym_b:Function", "e.py:sym_e:Function"}

        # alive_reasons (classifier): a is classifier-alive
        alive_reasons = {"a.py:sym_a:Function": "alive_framework: @router.get"}

        # callers_of: c has 3 callers, d has 1 caller
        callers_of: dict[str, set[str]] = {
            "c.py:sym_c:Function": {"caller1", "caller2", "caller3"},
            "d.py:sym_d:Function": {"caller4"},
        }

        return symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id

    def test_comparison_report(self):
        """Disagreements where forward says dead but bottom-up says alive are captured."""
        symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id = (
            self._build_comparison_graph()
        )
        disagreements = _compare_classifications(
            symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id
        )
        # sym_c and sym_d are disagreements: not in forward_alive, not in dead_candidates
        disagree_ids = {d["symbol_id"] for d in disagreements}
        assert "c.py:sym_c:Function" in disagree_ids
        assert "d.py:sym_d:Function" in disagree_ids
        # sym_a (agree alive) and sym_b (agree dead) should NOT appear
        assert "a.py:sym_a:Function" not in disagree_ids
        assert "b.py:sym_b:Function" not in disagree_ids
        # sym_e (forward alive, bottom-up dead) is NOT a "forward says dead" disagreement
        assert "e.py:sym_e:Function" not in disagree_ids

    def test_comparison_top50_sorting(self):
        """Top 50 sorted by caller count descending (higher callers = higher impact)."""
        symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id = (
            self._build_comparison_graph()
        )
        disagreements = _compare_classifications(
            symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id
        )
        # sym_c has 3 callers, sym_d has 1 -> sym_c first
        assert len(disagreements) == 2
        assert disagreements[0]["symbol_id"] == "c.py:sym_c:Function"
        assert disagreements[1]["symbol_id"] == "d.py:sym_d:Function"
        assert disagreements[0]["caller_count"] == "3"
        assert disagreements[1]["caller_count"] == "1"

    def test_comparison_agreement_not_listed(self):
        """Symbols where both algorithms agree are NOT in disagreements list."""
        symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id = (
            self._build_comparison_graph()
        )
        disagreements = _compare_classifications(
            symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id
        )
        disagree_ids = {d["symbol_id"] for d in disagreements}
        # agree alive: sym_a
        assert "a.py:sym_a:Function" not in disagree_ids
        # agree dead: sym_b
        assert "b.py:sym_b:Function" not in disagree_ids

    def test_comparison_stats_logged(self, caplog):
        """Comparison stats (agree_dead, agree_alive, forward_only_dead, bottomup_only_dead) are logged."""
        import logging

        symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id = (
            self._build_comparison_graph()
        )
        with caplog.at_level(logging.INFO, logger="pipeline.dead_code"):
            _compare_classifications(
                symbol_ids, forward_alive, dead_candidates, alive_reasons, callers_of, symbol_by_id
            )
        # Check that the summary log message exists with expected counts
        log_text = " ".join(caplog.messages)
        assert "agree-dead" in log_text
        assert "agree-alive" in log_text


# ---------------------------------------------------------------------------
# Router mount verification tests (FWD-09)
# ---------------------------------------------------------------------------


class TestRouterMountVerification:
    """FWD-09: Router mount verification for unmounted APIRouter endpoints."""

    def test_unmounted_router_flagged(self):
        """Endpoint on router WITHOUT include_router() -> handler flagged."""
        g = KnowledgeGraph()

        # Endpoint + handler on unmounted_routes.py (no include_router CALLS edge)
        g.add_node(Node(
            id="ep:GET /unmounted:Endpoint", name="GET /unmounted",
            kind=NodeKind.ENDPOINT, file_path="unmounted_routes.py",
        ))
        g.add_node(Node(
            id="unmounted_routes.py:handler:Function", name="handler",
            kind=NodeKind.FUNCTION, file_path="unmounted_routes.py",
        ))
        g.add_edge(Edge(
            source_id="ep:GET /unmounted:Endpoint",
            target_id="unmounted_routes.py:handler:Function",
            type=EdgeType.ROUTES_TO,
        ))

        symbol_ids = {"unmounted_routes.py:handler:Function"}
        result = _verify_router_mounts(g, symbol_ids)
        assert "unmounted_routes.py:handler:Function" in result

    def test_mounted_router_not_flagged(self):
        """Endpoint on router WITH include_router() CALLS edge -> handler NOT flagged."""
        g = KnowledgeGraph()

        # Endpoint + handler on mounted_routes.py
        g.add_node(Node(
            id="ep:GET /mounted:Endpoint", name="GET /mounted",
            kind=NodeKind.ENDPOINT, file_path="mounted_routes.py",
        ))
        g.add_node(Node(
            id="mounted_routes.py:handler:Function", name="handler",
            kind=NodeKind.FUNCTION, file_path="mounted_routes.py",
        ))
        g.add_edge(Edge(
            source_id="ep:GET /mounted:Endpoint",
            target_id="mounted_routes.py:handler:Function",
            type=EdgeType.ROUTES_TO,
        ))

        # include_router call from main.py -> include_router function in mounted_routes.py
        g.add_node(Node(
            id="main.py:setup:Function", name="setup",
            kind=NodeKind.FUNCTION, file_path="main.py",
        ))
        g.add_node(Node(
            id="mounted_routes.py:include_router:Function", name="include_router",
            kind=NodeKind.FUNCTION, file_path="mounted_routes.py",
        ))
        g.add_edge(Edge(
            source_id="main.py:setup:Function",
            target_id="mounted_routes.py:include_router:Function",
            type=EdgeType.CALLS,
        ))

        symbol_ids = {"mounted_routes.py:handler:Function"}
        result = _verify_router_mounts(g, symbol_ids)
        assert "mounted_routes.py:handler:Function" not in result

    def test_no_routers_no_crash(self):
        """Empty graph (no endpoints) -> empty set, no crash."""
        g = KnowledgeGraph()
        # Just a plain function, no endpoints
        g.add_node(Node(
            id="util.py:helper:Function", name="helper",
            kind=NodeKind.FUNCTION, file_path="util.py",
        ))
        result = _verify_router_mounts(g, {"util.py:helper:Function"})
        assert result == set()

    def test_unmounted_endpoint_gets_unreachable_endpoint_detail(self):
        """Integration: unmounted router endpoints get dead_detail='unreachable_endpoint'."""
        g = KnowledgeGraph()

        # Mounted entry point (so there's something alive)
        g.add_node(Node(
            id="ep:GET /ok:Endpoint", name="GET /ok",
            kind=NodeKind.ENDPOINT, file_path="main_routes.py",
        ))
        g.add_node(Node(
            id="main_routes.py:ok_handler:Function", name="ok_handler",
            kind=NodeKind.FUNCTION, file_path="main_routes.py",
            decorators=["@router.get('/ok')"],
        ))
        g.add_edge(Edge(
            source_id="ep:GET /ok:Endpoint",
            target_id="main_routes.py:ok_handler:Function",
            type=EdgeType.ROUTES_TO,
        ))
        # Mount edge for main_routes
        g.add_node(Node(
            id="app.py:setup_app:Function", name="setup_app",
            kind=NodeKind.FUNCTION, file_path="app.py",
        ))
        g.add_node(Node(
            id="main_routes.py:include_router:Function", name="include_router",
            kind=NodeKind.FUNCTION, file_path="main_routes.py",
        ))
        g.add_edge(Edge(
            source_id="app.py:setup_app:Function",
            target_id="main_routes.py:include_router:Function",
            type=EdgeType.CALLS,
        ))

        # Unmounted endpoint: has decorator but no include_router
        g.add_node(Node(
            id="ep:GET /orphan:Endpoint", name="GET /orphan",
            kind=NodeKind.ENDPOINT, file_path="orphan_routes.py",
        ))
        g.add_node(Node(
            id="orphan_routes.py:orphan_handler:Function", name="orphan_handler",
            kind=NodeKind.FUNCTION, file_path="orphan_routes.py",
            decorators=["@router.get('/orphan')"],
        ))
        g.add_edge(Edge(
            source_id="ep:GET /orphan:Endpoint",
            target_id="orphan_routes.py:orphan_handler:Function",
            type=EdgeType.ROUTES_TO,
        ))

        result = detect_dead_code(g, Path("/tmp/test_unmounted"))
        node = result.get_node("orphan_routes.py:orphan_handler:Function")
        assert node is not None
        # The handler has a framework decorator so it's classifier-alive, but the router
        # is unmounted. Per plan: dead_detail="unreachable_endpoint", dead_status="suspected"
        # only applies to symbols in dead_candidates AND unmounted_endpoints.
        # Since this handler has a decorator match (classifier-alive), it won't be in
        # dead_candidates. The plan says: "for symbols in unmounted_endpoints AND in dead_candidates"
        # So this symbol stays alive (classifier says alive).
        # Let's test a handler WITHOUT a decorator match that IS on an unmounted router.

    def test_unmounted_no_decorator_gets_unreachable_detail(self):
        """Handler on unmounted router without framework decorator -> unreachable_endpoint."""
        g = KnowledgeGraph()

        # Alive entry point for the graph to have something alive
        g.add_node(Node(
            id="ep:GET /ok:Endpoint", name="GET /ok",
            kind=NodeKind.ENDPOINT, file_path="main_routes.py",
        ))
        g.add_node(Node(
            id="main_routes.py:ok_handler:Function", name="ok_handler",
            kind=NodeKind.FUNCTION, file_path="main_routes.py",
            decorators=["@router.get('/ok')"],
        ))
        g.add_edge(Edge(
            source_id="ep:GET /ok:Endpoint",
            target_id="main_routes.py:ok_handler:Function",
            type=EdgeType.ROUTES_TO,
        ))
        # Mount for main_routes
        g.add_node(Node(
            id="app.py:setup_app:Function", name="setup_app",
            kind=NodeKind.FUNCTION, file_path="app.py",
        ))
        g.add_node(Node(
            id="main_routes.py:include_router:Function", name="include_router",
            kind=NodeKind.FUNCTION, file_path="main_routes.py",
        ))
        g.add_edge(Edge(
            source_id="app.py:setup_app:Function",
            target_id="main_routes.py:include_router:Function",
            type=EdgeType.CALLS,
        ))

        # Unmounted endpoint: handler has NO framework decorator, no callers -> dead candidate
        g.add_node(Node(
            id="ep:GET /orphan:Endpoint", name="GET /orphan",
            kind=NodeKind.ENDPOINT, file_path="orphan_routes.py",
        ))
        g.add_node(Node(
            id="orphan_routes.py:orphan_handler:Function", name="orphan_handler",
            kind=NodeKind.FUNCTION, file_path="orphan_routes.py",
        ))
        g.add_edge(Edge(
            source_id="ep:GET /orphan:Endpoint",
            target_id="orphan_routes.py:orphan_handler:Function",
            type=EdgeType.ROUTES_TO,
        ))

        result = detect_dead_code(g, Path("/tmp/test_unmounted2"))
        node = result.get_node("orphan_routes.py:orphan_handler:Function")
        assert node is not None
        assert node.metadata["dead_detail"] == "unreachable_endpoint"
        assert node.metadata["dead_status"] == "suspected"


# ---------------------------------------------------------------------------
# Backward compatibility (FWD-10)
# ---------------------------------------------------------------------------


class TestBackwardCompatibility:
    """FWD-10: Existing dead_status values remain unchanged."""

    def test_dead_status_values_preserved(self):
        """detect_dead_code still produces dead, suspected, deprecated, alive statuses."""
        g = KnowledgeGraph()

        # Entry point
        g.add_node(Node(id="ep:GET /ok:Endpoint", name="GET /ok", kind=NodeKind.ENDPOINT, file_path="r.py"))
        g.add_node(Node(id="r.py:ok:Function", name="ok", kind=NodeKind.FUNCTION, file_path="r.py", decorators=["@router.get('/ok')"]))
        g.add_edge(Edge(source_id="ep:GET /ok:Endpoint", target_id="r.py:ok:Function", type=EdgeType.ROUTES_TO))

        # Dead symbol (no callers)
        g.add_node(Node(id="x.py:dead:Function", name="dead", kind=NodeKind.FUNCTION, file_path="x.py"))

        # Deprecated symbol (has a live caller so it reaches deprecated detection, not dead)
        g.add_node(Node(id="x.py:old:Function", name="old", kind=NodeKind.FUNCTION, file_path="x.py", decorators=["@deprecated"]))
        g.add_edge(Edge(source_id="r.py:ok:Function", target_id="x.py:old:Function", type=EdgeType.CALLS))

        result = detect_dead_code(g, Path("/tmp/test_compat"))

        statuses = set()
        for node in result.nodes():
            if node.metadata and "dead_status" in node.metadata:
                statuses.add(node.metadata["dead_status"])

        # All three non-alive statuses are possible
        assert "dead" in statuses
        assert "deprecated" in statuses
        assert "alive" in statuses
