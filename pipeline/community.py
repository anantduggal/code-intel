"""Detect functional communities in the call graph using the Leiden algorithm.

Pipeline stage: takes a KnowledgeGraph enriched with CALLS edges (Phase 5)
and clusters symbol nodes into communities based on call relationships. Creates
Community nodes and MEMBER_OF edges connecting symbols to their communities.

Community detection:
  - Symbol-to-symbol edges (CALLS, EXTENDS, IMPLEMENTS, USES_TYPE), weighted by confidence and folded into an
    undirected network, feed Leiden (graspologic-native, MIT) maximising modularity at a low resolution
  - Isolated symbols (no CALLS edges) get single-member communities
  - Community labels are derived from directory frequency (factual)
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import graspologic_native

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline import repo_files
from pipeline.scan import leads_out

logger = logging.getLogger(__name__)

# Symbol kinds that participate in community detection
_SYMBOL_KINDS: frozenset[NodeKind] = frozenset({NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.METHOD})

# Directories to skip when traversing for AGENTS.md files
_SKIP_DIRS: frozenset[str] = frozenset({".venv", "node_modules", ".git", "__pycache__", ".mypy_cache"})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@repo_files.whole_graph_stage
def detect_communities(
    graph: KnowledgeGraph,
    repo_path: Path,
    resolution: float = 0.3,
) -> KnowledgeGraph:
    """Cluster the call graph into functional communities.

    Membership-aware: compares Leiden output against existing Community nodes
    and MEMBER_OF edges. Only creates/removes communities that genuinely changed.
    Unchanged communities are preserved as-is — no duplicates, no phantom delta.

    Args:
        graph: KnowledgeGraph with nodes + symbol-level edges from Phases 1-6.
        repo_path: Absolute path to the repository root.
        resolution: Leiden resolution parameter. Higher values produce more,
            smaller communities. Default 0.3 balances granularity and cohesion
            for large codebases (~50-150 meaningful clusters at 55K symbols).

    Returns:
        The same KnowledgeGraph enriched with Community nodes and MEMBER_OF edges.
    """
    _used_labels.clear()

    # Build the call network from symbol-to-symbol edges
    call_graph = _build_call_graph(graph)
    vertex_ids = call_graph.vertex_ids

    # Run Leiden if we have vertices
    partitions: list[list[int]] = []
    if vertex_ids:
        partitions = _run_leiden(call_graph, resolution)

    # Collect all symbol node IDs
    all_symbol_ids: set[str] = set()
    symbol_by_id: dict[str, Node] = {}
    for node in graph.iter_nodes():
        # symbols of a language whose calls are not traced yet (calls_traced=False) have no call network to cluster
        if node.kind in _SYMBOL_KINDS and not (node.metadata and node.metadata.get("calls_traced") is False):
            all_symbol_ids.add(node.id)
            symbol_by_id[node.id] = node

    # Symbols that are in the call network vs isolated
    network_symbol_ids: set[str] = set(vertex_ids) & all_symbol_ids
    isolated_symbol_ids: set[str] = all_symbol_ids - network_symbol_ids

    # Read existing community state from graph (membership-aware)
    existing_by_members: dict[frozenset[str], str] = {}  # member_set → community_id
    existing_members = graph.get_members_by_community()
    for existing_id, members in existing_members.items():
        existing_by_members[members] = existing_id
    # Track which existing communities are still valid (matched by new partitions)
    matched_existing: set[str] = set()

    # Load AGENTS.md intents
    intents = _load_agents_intents(repo_path)

    # Process Leiden partitions — match against existing or create new. In a content order (by smallest member), not
    # Leiden's output order: labels are disambiguated first come, first served, so a new community must not reorder
    # the others.
    leiden_count = 0
    reused_count = 0
    created_count = 0

    memberships = [
        sorted(vertex_ids[vi] for vi in partition_indices if vertex_ids[vi] in symbol_by_id)
        for partition_indices in partitions
    ]
    for member_ids in sorted((m for m in memberships if m), key=lambda m: m[0]):
        member_set = frozenset(member_ids)

        # Check if an existing community has this exact membership
        existing_id = existing_by_members.get(member_set)
        if existing_id is not None:
            matched_existing.add(existing_id)
            # Register its label so disambiguation works correctly
            existing_node = graph.get_node(existing_id)
            if existing_node:
                _used_labels.add(existing_node.name)
            reused_count += 1
        else:
            # New community — create node + edges
            members = [symbol_by_id[mid] for mid in member_ids]
            label = _label_community(members)
            metadata = _build_community_metadata(members, call_graph, intents, label)

            community_node = Node(
                id=community_id(member_ids),
                name=label,
                kind=NodeKind.COMMUNITY,
                file_path="",
                metadata=metadata,
            )
            graph.add_node(community_node)

            for mid in member_ids:
                graph.add_edge(
                    Edge(
                        source_id=mid,
                        target_id=community_node.id,
                        type=EdgeType.MEMBER_OF,
                        confidence=1.0,
                        metadata={},
                    )
                )

            created_count += 1

        leiden_count += 1

    # Process isolated symbols — same membership-aware pattern
    isolated_count = 0
    for symbol_id in sorted(isolated_symbol_ids):
        member_set = frozenset({symbol_id})

        existing_id = existing_by_members.get(member_set)
        if existing_id is not None:
            matched_existing.add(existing_id)
            existing_node = graph.get_node(existing_id)
            if existing_node:
                _used_labels.add(existing_node.name)
            reused_count += 1
        else:
            node = symbol_by_id[symbol_id]
            label = _label_community([node])
            metadata = _build_community_metadata([node], None, intents, label)

            community_node = Node(
                id=community_id([symbol_id]),
                name=label,
                kind=NodeKind.COMMUNITY,
                file_path="",
                metadata=metadata,
            )
            graph.add_node(community_node)

            graph.add_edge(
                Edge(
                    source_id=symbol_id,
                    target_id=community_node.id,
                    type=EdgeType.MEMBER_OF,
                    confidence=1.0,
                    metadata={},
                )
            )

        isolated_count += 1

    # Remove dissolved communities (existing but not matched by any new partition)
    dissolved_count = 0
    for existing_id in existing_members:
        if existing_id not in matched_existing:
            graph.remove_community(existing_id)
            dissolved_count += 1
    # Communities whose MEMBER_OF edges were all removed are not in existing_members.
    orphaned, _ = graph.remove_orphan_layer2_nodes()
    dissolved_count += orphaned

    total = leiden_count + isolated_count
    logger.info(
        "Community detection: %d total (%d Leiden, %d isolated) — "
        "%d reused, %d created, %d dissolved",
        total,
        leiden_count,
        isolated_count,
        reused_count,
        created_count,
        dissolved_count,
    )

    return graph


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


# Leiden settings: modularity with a low resolution (fewer, larger communities); fixed seed for stable ids.
_LEIDEN_ITERATIONS = 5
_LEIDEN_TRIALS = 1
_LEIDEN_RANDOMNESS = 0.001
_LEIDEN_SEED = 42


@dataclass
class CallGraph:
    """The weighted symbol network that Leiden clusters."""

    edges: list[tuple[str, str, float]] = field(default_factory=list)  # directed, as in the graph
    vertex_ids: list[str] = field(default_factory=list)  # first-seen order
    in_degree: dict[str, int] = field(default_factory=dict)  # edge count into each vertex

    def undirected_weights(self) -> list[tuple[str, str, float]]:
        """Edges folded into an undirected network (weights of parallel and opposite edges summed; no self-loops)."""
        weights: dict[tuple[str, str], float] = defaultdict(float)
        for s, t, w in self.edges:
            if s != t:
                weights[(s, t) if s < t else (t, s)] += w
        return sorted((s, t, w) for (s, t), w in weights.items())


def _build_call_graph(graph: KnowledgeGraph) -> CallGraph:
    """Collect symbol-to-symbol edges for community detection.

    Uses CALLS, EXTENDS, IMPLEMENTS, and USES_TYPE edges — all of which connect
    symbol nodes directly. IMPORTS edges are excluded because they connect
    File→Module nodes, which would distort Leiden partitioning.
    """
    edge_types = [EdgeType.CALLS, EdgeType.EXTENDS, EdgeType.IMPLEMENTS, EdgeType.USES_TYPE]
    cg = CallGraph()
    seen: dict[str, None] = {}
    in_degree: Counter[str] = Counter()
    for et in edge_types:
        for e in graph.get_edges(edge_type=et):
            cg.edges.append((e.source_id, e.target_id, float(e.confidence)))
            seen.setdefault(e.source_id)
            seen.setdefault(e.target_id)
            in_degree[e.target_id] += 1
    cg.vertex_ids = list(seen)
    cg.in_degree = dict(in_degree)
    return cg



def leiden_network(graph: KnowledgeGraph) -> list[tuple[str, str, float]]:
    """The undirected weighted network Leiden partitions, as sorted (a, b, weight) with a < b.

    Public so that a partition can be scored on exactly the network it was optimised for (code_intel.layer2_bands).
    """
    return _build_call_graph(graph).undirected_weights()

def _run_leiden(call_graph: CallGraph, resolution: float) -> list[list[int]]:
    """Run Leiden (graspologic-native, MIT) on the call network.

    Returns:
        List of vertex index lists, one per community, largest first (ties by first vertex), so community ids
        are assigned in a stable order. Vertices with no edge left after folding (self-loops only) are singletons.
    """
    if not call_graph.vertex_ids:
        return []
    index = {vid: i for i, vid in enumerate(call_graph.vertex_ids)}
    edges = call_graph.undirected_weights()
    membership: dict[str, int] = {}
    if edges:
        _quality, membership = graspologic_native.leiden(
            edges,
            resolution=resolution,
            randomness=_LEIDEN_RANDOMNESS,
            iterations=_LEIDEN_ITERATIONS,
            trials=_LEIDEN_TRIALS,
            use_modularity=True,
            seed=_LEIDEN_SEED,
        )
    groups: dict[object, list[int]] = defaultdict(list)
    for vid, i in index.items():
        groups[membership.get(vid, ("singleton", vid))].append(i)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: (-len(g), g[0]))


_used_labels: set[str] = set()


def community_id(member_ids: Iterable[str]) -> str:
    """The id of the community with exactly these members: a hash of the sorted member ids.

    Ids were positional ("community:7857:Community"), so adding one community renumbered every later one. On Django 5.1.4
    a one-function edit left the partition unchanged (9557 of 9557 member sets) yet moved 6026 ids, and the storage
    delta of that edit held 5669 Community rows and 6026 MEMBER_OF edges: the database was rewritten, not patched. The
    member set is what identifies a community, so the id comes from it, and full and incremental builds of one graph
    get the same ids (decision 0041). 64 bits: ten thousand communities collide with odds of about 1 in 10^11.
    """
    digest = hashlib.blake2b("\n".join(sorted(member_ids)).encode(), digest_size=8).hexdigest()
    return f"community:{digest}:Community"


def _label_community(
    members: list[Node],
    common_prefix: str = "example/services/",
) -> str:
    """Derive a unique community label from directory + top symbols.

    Uses 2-level directory paths for specificity. When a label would collide
    with an already-used label, appends the top symbol name to disambiguate.
    """
    dir_counts: Counter[str] = Counter()
    for member in members:
        fp = member.file_path
        if fp.startswith(common_prefix):
            fp = fp[len(common_prefix) :]
        parts = [p for p in fp.split("/") if p]
        if len(parts) >= 3:
            directory = "/".join(parts[:2])
        elif len(parts) >= 2:
            directory = parts[0]
        else:
            directory = fp
        dir_counts[directory] += 1

    if not dir_counts:
        return "unknown"

    total = len(members)
    top_dirs = dir_counts.most_common(3)

    if top_dirs[0][1] > total * 0.5:
        base_label = top_dirs[0][0]
    else:
        labels = [d for d, _ in top_dirs]
        base_label = " + ".join(labels)

    # Disambiguate duplicate labels using the top symbol name
    label = base_label
    if label in _used_labels:
        top_names = sorted(
            (m.name for m in members),
            key=lambda n: len(n),
            reverse=True,
        )
        for name in top_names[:3]:
            candidate = f"{base_label} ({name})"
            if candidate not in _used_labels:
                label = candidate
                break
        else:
            label = f"{base_label} ({len(members)} symbols)"

    _used_labels.add(label)
    return label


def _load_agents_intents(repo_path: Path) -> dict[str, str]:
    """Parse first-paragraph intents from AGENTS.md files in the repository.

    Returns:
        Mapping of directory (relative to repo_path) to intent paragraph text.
    """
    intents: dict[str, str] = {}
    repo_files.look_for("AGENTS.md")
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        if "AGENTS.md" not in files:
            continue

        agents_file = Path(root) / "AGENTS.md"
        if leads_out(repo_path, [str(agents_file.relative_to(repo_path))]):
            continue
        try:
            text = repo_files.read_text(agents_file)
        except OSError:
            continue

        directory = str(agents_file.parent.relative_to(repo_path))
        lines = text.splitlines()

        # Skip title line (starts with #) and any blank lines after it
        para_lines: list[str] = []
        past_title = False
        for line in lines:
            if not past_title:
                if line.startswith("#"):
                    past_title = True
                continue
            # Skip blank lines between title and first paragraph
            if not para_lines and not line.strip():
                continue
            # Stop at next blank line or heading after collecting paragraph
            if para_lines and (not line.strip() or line.startswith("##")):
                break
            para_lines.append(line.strip())

        if para_lines:
            intents[directory] = " ".join(para_lines)

    return intents


def _build_community_metadata(
    members: list[Node],
    call_graph: CallGraph | None,
    intents: dict[str, str],
    label: str,
) -> dict[str, Any]:
    """Build rich metadata for a community node.

    Includes top symbols, directories, decorator patterns, member count,
    intent from AGENTS.md, and directory concentration metric.
    """
    common_prefix = "example/services/"

    # top_symbols: top 5 by in-degree within the call network
    if call_graph is not None and call_graph.vertex_ids:
        member_degrees: list[tuple[str, int]] = [(m.name, call_graph.in_degree.get(m.id, 0)) for m in members]
        member_degrees.sort(key=lambda x: x[1], reverse=True)
        top_symbols = [name for name, _ in member_degrees[:5]]
    else:
        top_symbols = [m.name for m in members[:5]]

    # directories: unique dirs sorted by member count descending
    dir_counts: Counter[str] = Counter()
    for m in members:
        fp = m.file_path
        if fp.startswith(common_prefix):
            fp = fp[len(common_prefix) :]
        parts = [p for p in fp.split("/") if p]
        if len(parts) >= 3:
            directory = "/".join(parts[:2])
        elif len(parts) >= 2:
            directory = parts[0]
        else:
            directory = fp
        dir_counts[directory] += 1

    directories = [d for d, _ in dir_counts.most_common()]

    # decorator_patterns: top 5 most frequent decorators
    decorator_counts: Counter[str] = Counter()
    for m in members:
        if m.decorators:
            for dec in m.decorators:
                decorator_counts[dec] += 1
    decorator_patterns = [d for d, _ in decorator_counts.most_common(5)]

    # directory_concentration: fraction of members in dominant directory
    total = len(members)
    dominant_count = dir_counts.most_common(1)[0][1] if dir_counts else 0
    directory_concentration = dominant_count / total if total > 0 else 0.0

    # intent: join intents from matching directories
    intent_parts: list[str] = []
    for d in directories:
        if d in intents:
            intent_parts.append(intents[d])
    intent = " ".join(intent_parts)

    return {
        "top_symbols": top_symbols,
        "directories": directories,
        "decorator_patterns": decorator_patterns,
        "member_count": total,
        "intent": intent,
        "directory_concentration": directory_concentration,
    }
