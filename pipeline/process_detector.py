"""Detect execution flow processes by BFS-traversing from framework entry points.

Pipeline stage: takes a KnowledgeGraph enriched with entry point nodes
(Endpoint, Workflow, Activity, RayServeDeployment from Phase 17/18) and
CALLS edges (Phase 5), discovers execution flows via BFS, and creates
Process nodes with STEP_IN_PROCESS edges.

Process detection:
  - Entry points discovered by NodeKind query (no decorator scanning)
  - Scored by internal caller count for processing priority
  - ROUTES_TO followed to handler, then BFS through CALLS edges
  - Workflow class bridge: ROUTES_TO to Class, seed BFS with class methods
  - Deduplication: min_steps filter, identical merge, subset removal
"""

from __future__ import annotations

import logging
from collections import defaultdict, deque
from pathlib import Path

from code_intel.constants import IS_A_NAME, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import repo_files

logger = logging.getLogger(__name__)

# Entry point node kinds that Phase 8 consumes from Phases 17/18
_ENTRY_POINT_KINDS: frozenset[NodeKind] = frozenset(
    {
        NodeKind.ENDPOINT,
        NodeKind.WORKFLOW,
        NodeKind.ACTIVITY,
        NodeKind.RAYSERVE_DEPLOYMENT,
    }
)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@repo_files.whole_graph_stage
def detect_processes(
    graph: KnowledgeGraph,
    repo_path: Path,
    max_trace_depth: int = 10,
    max_branching: int = 8,
    max_process_nodes: int = 50,
    min_steps: int = 3,
    max_processes: int = 75,
) -> KnowledgeGraph:
    """BFS from entry points to discover execution flow processes.

    Args:
        graph: KnowledgeGraph with entry point nodes + CALLS edges.
        repo_path: Absolute path to the repository root.
        max_trace_depth: Maximum BFS depth per trace.
        max_branching: Maximum outgoing CALLS edges to follow per node.
        max_process_nodes: Maximum total nodes per process trace.
        min_steps: Minimum steps for a trace to become a process.
        max_processes: Maximum total processes after dedup.

    Returns:
        The same KnowledgeGraph enriched with Process nodes and
        STEP_IN_PROCESS edges.
    """
    # Build local indexes
    calls_from = _build_calls_index(graph)
    callers_of = _build_callers_index(graph)

    # Discover and score entry points
    entry_points = _find_entry_points(graph)
    if not entry_points:
        logger.info("Process detection: no entry points found")
        return graph

    # ROUTES_TO and DEFINES by source, once. get_edges() filters the whole edge list on every call, so asking it per
    # entry point is O(entry points x edges): fine for a dozen FastAPI routes, but once framework plug-ins report
    # every Django/Flask route it dominated the build. Same edges in the same order, so the output is identical
    # (checked on 5 graphs); Flask examples 0.047 -> 0.004 s.
    routes_from: dict[str, list[str]] = defaultdict(list)
    defines_from: dict[str, list[str]] = defaultdict(list)
    for edge in graph.iter_edges():
        if edge.type == EdgeType.ROUTES_TO:
            routes_from[edge.source_id].append(edge.target_id)
        elif edge.type == EdgeType.DEFINES:
            defines_from[edge.source_id].append(edge.target_id)

    # Build set of all entry point handler IDs (targets of ROUTES_TO)
    entry_point_ids: set[str] = set()
    for ep in entry_points:
        for handler_id in _resolve_handler_ids(graph, ep, routes_from):
            entry_point_ids.add(handler_id)

    # Score and sort entry points (highest priority first)
    scored: list[tuple[Node, float]] = []
    for ep in entry_points:
        score = _score_entry_point(ep, callers_of, entry_point_ids)
        scored.append((ep, score))
    scored.sort(key=lambda x: x[1], reverse=True)

    # BFS trace from each entry point
    raw_processes: list[tuple[str, str, list[str], float]] = []  # (process_id, name, steps, score)
    for ep, score in scored:
        start_ids = _resolve_handler_ids(graph, ep, routes_from)
        if not start_ids:
            continue

        # Workflow class bridge: if handler is a Class, seed BFS with its methods
        expanded_start_ids: list[str] = []
        for sid in start_ids:
            expanded_start_ids.append(sid)
            handler_node = graph.get_node(sid)
            if handler_node and handler_node.kind == NodeKind.CLASS:
                # Collect methods defined on this class via DEFINES edges
                expanded_start_ids.extend(defines_from.get(sid, ()))

        steps = _bfs_trace(expanded_start_ids, calls_from, max_trace_depth, max_branching, max_process_nodes)
        process_id = _make_process_id(ep)
        process_name = _make_process_name(ep)
        raw_processes.append((process_id, process_name, steps, score))

    # Deduplicate
    kept = _deduplicate_processes(raw_processes, min_steps, max_processes)

    # Read existing process membership for comparison
    existing_process_steps: dict[str, frozenset[str]] = {}
    for edge in graph.get_edges(edge_type=EdgeType.STEP_IN_PROCESS):
        existing_process_steps.setdefault(edge.target_id, set()).add(edge.source_id)
    existing_process_steps = {pid: frozenset(s) for pid, s in existing_process_steps.items()}

    # Create/update Process nodes and STEP_IN_PROCESS edges (membership-aware)
    reused_count = 0
    created_count = 0
    new_process_ids: set[str] = set()

    for process_id, process_name, steps, score, ep_id in kept:
        new_process_ids.add(process_id)
        new_step_set = frozenset(steps)
        existing_steps = existing_process_steps.get(process_id)

        if existing_steps == new_step_set:
            # Process unchanged — skip
            reused_count += 1
            continue

        # Process is new or changed — remove old edges if updating, create fresh
        if existing_steps is not None:
            graph._edges = [
                e for e in graph._edges
                if not (e.target_id == process_id and e.type == EdgeType.STEP_IN_PROCESS)
            ]

        ep_node = graph.get_node(ep_id)
        ep_file_path = ep_node.file_path if ep_node else ""

        process_node = Node(
            id=process_id,
            name=process_name,
            kind=NodeKind.PROCESS,
            file_path=ep_file_path,
            metadata={
                "entry_point_id": ep_id,
                "step_count": len(steps),
                "entry_point_score": score,
            },
        )
        graph.add_node(process_node)

        for step_order, step_id in enumerate(steps):
            graph.add_edge(
                Edge(
                    source_id=step_id,
                    target_id=process_id,
                    type=EdgeType.STEP_IN_PROCESS,
                    confidence=1.0,
                    metadata={"step_order": step_order},
                )
            )
        created_count += 1

    # Remove dissolved processes (existed before but not in new set)
    dissolved_count = 0
    for old_pid in existing_process_steps:
        if old_pid not in new_process_ids:
            graph._nodes.pop(old_pid, None)
            graph._edges = [
                e for e in graph._edges
                if not (e.target_id == old_pid and e.type == EdgeType.STEP_IN_PROCESS)
            ]
            dissolved_count += 1
    # Processes whose STEP_IN_PROCESS edges were all removed are not in existing_process_steps.
    _, orphaned = graph.remove_orphan_layer2_nodes()
    dissolved_count += orphaned

    # Logging summary
    filtered_count = len(raw_processes) - len(kept)
    logger.info(
        "Process detection: %d total from %d entry points (%d filtered) — "
        "%d reused, %d created/updated, %d dissolved",
        len(kept),
        len(entry_points),
        filtered_count,
        reused_count,
        created_count,
        dissolved_count,
    )

    return graph


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _build_calls_index(graph: KnowledgeGraph) -> dict[str, list[tuple[str, float]]]:
    """Build outgoing CALLS index: source_id -> list of (target_id, confidence). A constant that is only a name, ``const log = debug("shop")``, is
    no step of a flow: in the room that a flow has it would stand for one that is."""
    names = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT and IS_A_NAME in (n.metadata or {})}
    calls_from: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        if edge.target_id not in names:
            calls_from[edge.source_id].append((edge.target_id, edge.confidence))
    return calls_from


def _build_callers_index(graph: KnowledgeGraph) -> dict[str, set[str]]:
    """Build inverted CALLS index: target_id -> set of source_ids."""
    callers_of: dict[str, set[str]] = defaultdict(set)
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        callers_of[edge.target_id].add(edge.source_id)
    return callers_of


def _find_entry_points(graph: KnowledgeGraph) -> list[Node]:
    """Query graph for all entry point nodes by NodeKind."""
    return [n for n in graph.iter_nodes() if n.kind in _ENTRY_POINT_KINDS]


def _score_entry_point(
    entry_point: Node,
    callers_of: dict[str, set[str]],
    entry_point_ids: set[str],
) -> float:
    """Score an entry point for processing priority.

    Entry points whose handlers have zero non-entry-point callers get 1.0;
    those with internal callers get 0.8.
    """
    # Check all handlers for this entry point's ROUTES_TO targets
    # We check if any caller of the handler is NOT an entry point handler itself
    handler_callers = callers_of.get(entry_point.id, set())
    non_ep_callers = handler_callers - entry_point_ids - {entry_point.id}
    if non_ep_callers:
        return 0.8
    return 1.0


def _resolve_handler_ids(graph: KnowledgeGraph, entry_point: Node, routes_from: dict[str, list[str]] | None = None) -> list[str]:
    """Follow ROUTES_TO edges from entry point to get handler node IDs."""
    if routes_from is not None:
        return list(routes_from.get(entry_point.id, ()))
    routes = graph.get_edges(edge_type=EdgeType.ROUTES_TO, source_id=entry_point.id)
    return [e.target_id for e in routes]


def _bfs_trace(
    start_ids: list[str],
    calls_from: dict[str, list[tuple[str, float]]],
    max_depth: int,
    max_branching: int,
    max_nodes: int,
) -> list[str]:
    """BFS from start nodes through CALLS edges with triple limits.

    Args:
        start_ids: Initial node IDs to seed the BFS queue.
        calls_from: Outgoing CALLS index.
        max_depth: Maximum BFS depth.
        max_branching: Maximum outgoing edges to follow per node.
        max_nodes: Maximum total nodes in the trace.

    Returns:
        List of node IDs in BFS discovery order.
    """
    visited: set[str] = set()
    queue: deque[tuple[str, int]] = deque()
    trace: list[str] = []

    # Seed queue with start nodes at depth 0
    for sid in start_ids:
        if sid not in visited:
            queue.append((sid, 0))

    while queue and len(trace) < max_nodes:
        node_id, depth = queue.popleft()
        if node_id in visited or depth > max_depth:
            continue
        visited.add(node_id)
        trace.append(node_id)

        # Get outgoing CALLS, sorted by confidence descending
        callees = calls_from.get(node_id, [])
        callees_sorted = sorted(callees, key=lambda x: x[1], reverse=True)

        # Take top max_branching edges
        for target_id, _conf in callees_sorted[:max_branching]:
            if target_id not in visited:
                queue.append((target_id, depth + 1))

    return trace


def _make_process_id(entry_point: Node) -> str:
    """Mirror entry point ID with process: prefix."""
    return f"process:{entry_point.id}"


def _make_process_name(entry_point: Node) -> str:
    """Derive process name from entry point metadata."""
    meta = entry_point.metadata or {}
    if entry_point.kind == NodeKind.ENDPOINT:
        return entry_point.name  # Already "{METHOD} {path}"
    elif entry_point.kind == NodeKind.WORKFLOW:
        return str(meta.get("workflow_name", entry_point.name))
    elif entry_point.kind == NodeKind.ACTIVITY:
        return str(meta.get("activity_name", entry_point.name))
    elif entry_point.kind == NodeKind.RAYSERVE_DEPLOYMENT:
        return entry_point.name  # class_name
    return entry_point.name


def _deduplicate_processes(
    raw_processes: list[tuple[str, str, list[str], float]],
    min_steps: int,
    max_processes: int,
) -> list[tuple[str, str, list[str], float, str]]:
    """Apply dedup pipeline: filter min_steps -> merge identical -> remove subsets -> cap.

    Args:
        raw_processes: List of (process_id, name, steps, score) tuples.
        min_steps: Minimum step count to keep a process.
        max_processes: Maximum total processes after dedup.

    Returns:
        List of (process_id, name, steps, score, entry_point_id) tuples.
    """
    # Step 1: Filter by min_steps
    filtered: list[tuple[str, str, list[str], float, str, frozenset[str]]] = []
    for process_id, name, steps, score in raw_processes:
        if len(steps) < min_steps:
            continue
        # Extract entry_point_id from process_id (strip "process:" prefix)
        ep_id = process_id[len("process:") :]
        step_set = frozenset(steps)
        filtered.append((process_id, name, steps, score, ep_id, step_set))

    # Step 2: Merge identical step sets (keep highest score)
    seen_sets: dict[frozenset[str], int] = {}  # step_set -> index in merged list
    merged: list[tuple[str, str, list[str], float, str, frozenset[str]]] = []
    for item in filtered:
        process_id, name, steps, score, ep_id, step_set = item
        if step_set in seen_sets:
            existing_idx = seen_sets[step_set]
            if score > merged[existing_idx][3]:
                merged[existing_idx] = item
        else:
            seen_sets[step_set] = len(merged)
            merged.append(item)

    # Step 3: Remove strict subsets
    to_remove: set[int] = set()
    for i, (_, _, _, _, _, set_a) in enumerate(merged):
        if i in to_remove:
            continue
        for j, (_, _, _, _, _, set_b) in enumerate(merged):
            if i == j or j in to_remove:
                continue
            if set_a < set_b:  # strict subset
                to_remove.add(i)
                break

    deduped = [item for idx, item in enumerate(merged) if idx not in to_remove]

    # Step 4: Cap by max_processes, keeping highest score
    deduped.sort(key=lambda x: x[3], reverse=True)
    deduped = deduped[:max_processes]

    # Return without the frozenset field
    return [(pid, name, steps, score, ep_id) for pid, name, steps, score, ep_id, _ in deduped]
