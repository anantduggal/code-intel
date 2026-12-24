"""Is an incrementally refreshed graph as good as a full build of the same commit? The Layer-2 quality bands.

A refresh may update communities and processes locally instead of recomputing them over the whole repo. The result
then depends on the path the repo took, and is no longer byte-identical to a full build. This check decides whether it
is still equally good, by fixed bands against a full build of the same commit:

* Layer 1 (every node, edge and column except communities, processes and co-change coupling; dead-code marks
  included) is identical;
* Layer 2 is identical, or ALL of:
  - modularity within 0.005 of the full build's, at the build's resolution (0.3) and at 1.0;
  - NMI(refresh, full) >= 0.95;
  - >= 99 % of the nodes outside the changed files keep their community id since the previous refresh;
  - the same process entry points, with steps differing only inside communities that differ;
  - identical co-change coupling (it has no band).

MCP replies (``--replies``, two files of tool calls and replies taken on fixed seeds) must be byte-equal once the parts
that render community or process membership are masked (``mask_layer2``); those parts are judged by NMI and process
equivalence. Over a replay, ``schedule_ok`` also checks the bounded re-partition: when NMI falls below 0.98, the next
step's Layer 2 must equal the full build's, and no more than 50 steps pass between two such steps.

    python -P -m code_intel.layer2_bands REFRESHED FULL [--prev PREVIOUS] [--changed PATH ...] [--replies OURS FULL]

Each graph is a graph.pickle, a directory holding one, or a state directory. Prints a JSON report and exits 0 when
the refresh passes.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import diff_graphs, load_graph
from pipeline.community import leiden_network

LAYER2_KINDS = frozenset({NodeKind.COMMUNITY.value, NodeKind.PROCESS.value})
LAYER2_TYPES = frozenset({EdgeType.MEMBER_OF.value, EdgeType.STEP_IN_PROCESS.value, EdgeType.COUPLED_WITH.value})
RESOLUTIONS = (0.3, 1.0)  # the objective the build's Leiden maximises, and textbook modularity
MAX_MODULARITY_DROP = 0.005
MIN_NMI = 0.95
MIN_ID_STABILITY = 0.99
REPARTITION_BELOW_NMI = 0.98  # drift > 0.02 from a full partition
MAX_STEPS_BETWEEN_REPARTITIONS = 50

Partition = Mapping[str, str]  # member node id -> community node id


@dataclass(frozen=True)
class Report:
    """One refreshed graph against a full build of the same commit."""

    layer1_identical: bool
    layer2_identical: bool
    modularity: dict[str, tuple[float, float]]  # resolution -> (refreshed, full)
    nmi: float
    id_stability: tuple[int, int] | None  # (kept, untouched); None without a previous refresh
    processes_equivalent: bool
    coupling_identical: bool
    mcp_differences: int | None = None  # replies that differ once Layer 2 is masked; None when none were given

    @property
    def within_bands(self) -> bool:
        """Layer 2 is within every band: modularity at each resolution at most ``MAX_MODULARITY_DROP`` below the full
        build's, NMI at least ``MIN_NMI``, a share of at least ``MIN_ID_STABILITY`` of the untouched members kept their
        community (met when there was no previous refresh or no untouched member), equivalent processes (the same
        entry points, steps differing only inside communities that differ), and identical coupling. Layer 1 and the
        replies are not looked at: see `passed`."""
        modularity_ok = all(ours >= full - MAX_MODULARITY_DROP for ours, full in self.modularity.values())
        kept, untouched = self.id_stability or (0, 0)
        stable = untouched == 0 or kept >= MIN_ID_STABILITY * untouched
        return modularity_ok and self.nmi >= MIN_NMI and stable and self.processes_equivalent and self.coupling_identical

    @property
    def passed(self) -> bool:
        """The refresh is as good as the full build: Layer 1 identical, no reply differing (or none compared), and
        Layer 2 identical or within the bands."""
        replies_ok = not self.mcp_differences  # None (not compared) or 0
        return self.layer1_identical and replies_ok and (self.layer2_identical or self.within_bands)


def check(
    refreshed: KnowledgeGraph,
    full: KnowledgeGraph,
    previous: KnowledgeGraph | None = None,
    changed: AbstractSet[str] = frozenset(),
) -> Report:
    """Score ``refreshed`` against ``full``; ``previous`` is the refresh before it and ``changed`` its changed files."""
    ours, theirs = partition(refreshed), partition(full)
    network = leiden_network(full)  # the same network on both sides whenever Layer 1 is identical
    layer1 = diff_graphs(refreshed, full, all_columns=True, ignore_kinds=LAYER2_KINDS, ignore_types=LAYER2_TYPES)
    return Report(
        layer1_identical=layer1.identical,
        layer2_identical=diff_graphs(refreshed, full, all_columns=True).identical,
        modularity={str(g): (modularity(network, ours, g), modularity(network, theirs, g)) for g in RESOLUTIONS},
        nmi=nmi(ours, theirs),
        id_stability=None if previous is None else id_stability(partition(previous), ours, refreshed, changed),
        processes_equivalent=processes_equivalent(refreshed, full, members_of_differing_communities(ours, theirs)),
        coupling_identical=_coupling(refreshed) == _coupling(full),
    )


def partition(graph: KnowledgeGraph) -> dict[str, str]:
    """Each member's community, read from its MEMBER_OF edge."""
    return {edge.source_id: edge.target_id for edge in graph.get_edges(edge_type=EdgeType.MEMBER_OF)}


def nmi(a: Partition, b: Partition) -> float:
    """Normalised mutual information, 2·I / (H_a + H_b), over the nodes either partition assigns.

    A node one side leaves out is alone in its own block there. Two one-block partitions are equal, so they score 1.
    """
    nodes = sorted(a.keys() | b.keys())
    labels_a = [a.get(node, f"alone:{node}") for node in nodes]
    labels_b = [b.get(node, f"alone:{node}") for node in nodes]
    n = len(nodes)
    h_a, h_b = _entropy(Counter(labels_a).values(), n), _entropy(Counter(labels_b).values(), n)
    if h_a + h_b == 0:
        return 1.0
    count_a, count_b = Counter(labels_a), Counter(labels_b)
    mutual = sum(c / n * math.log(c * n / (count_a[x] * count_b[y])) for (x, y), c in Counter(zip(labels_a, labels_b, strict=True)).items())
    # Rounding can put identical partitions a hair above 1 (1.0000000000000002 on click); NMI is in [0, 1].
    return min(1.0, 2 * mutual / (h_a + h_b))


def _entropy(counts: Iterable[int], n: int) -> float:
    return -sum(c / n * math.log(c / n) for c in counts)


def modularity(network: Iterable[tuple[str, str, float]], part: Partition, resolution: float) -> float:
    """Q = Σ_c [W_c / m − γ (D_c / 2m)²] on an undirected weighted network; a node without a community is alone."""
    inside: defaultdict[str, float] = defaultdict(float)
    degree: defaultdict[str, float] = defaultdict(float)
    total = 0.0
    for a, b, weight in network:
        block_a, block_b = part.get(a, f"alone:{a}"), part.get(b, f"alone:{b}")
        total += weight
        degree[block_a] += weight
        degree[block_b] += weight
        if block_a == block_b:
            inside[block_a] += weight
    if total == 0:
        return 0.0
    return sum(inside[block] / total - resolution * (d / (2 * total)) ** 2 for block, d in degree.items())


def id_stability(before: Partition, after: Partition, graph: KnowledgeGraph, changed: AbstractSet[str]) -> tuple[int, int]:
    """(kept, untouched): members before and after whose file did not change, and how many kept their community."""
    untouched = [
        node_id
        for node_id in before.keys() & after.keys()
        if (node := graph.get_node(node_id)) is not None and node.file_path not in changed
    ]
    return sum(before[node_id] == after[node_id] for node_id in untouched), len(untouched)


def members_of_differing_communities(a: Partition, b: Partition) -> set[str]:
    """Members of a community whose exact member set the other partition does not have."""
    differing = _blocks(a) ^ _blocks(b)
    return set().union(*differing)


def _blocks(part: Partition) -> set[frozenset[str]]:
    members: defaultdict[str, set[str]] = defaultdict(set)
    for node_id, community in part.items():
        members[community].add(node_id)
    return {frozenset(block) for block in members.values()}


def process_steps(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Each process's steps in order, keyed by its entry point (the detector makes one process per entry point)."""
    entry = {node.id: (node.metadata or {}).get("entry_point_id", node.id) for node in graph.iter_nodes() if node.kind == NodeKind.PROCESS}
    steps: dict[str, list[tuple[int, str]]] = {point: [] for point in entry.values()}
    for edge in graph.get_edges(edge_type=EdgeType.STEP_IN_PROCESS):
        if edge.target_id in entry:
            steps[entry[edge.target_id]].append(((edge.metadata or {}).get("step_order", 0), edge.source_id))
    return {point: [step for _, step in sorted(ordered)] for point, ordered in steps.items()}


def processes_equivalent(a: KnowledgeGraph, b: KnowledgeGraph, loose: AbstractSet[str]) -> bool:
    """The same entry points, and the same steps once steps in ``loose`` (differing communities) are left out."""
    steps_a, steps_b = process_steps(a), process_steps(b)
    if steps_a.keys() != steps_b.keys():
        return False
    return all([s for s in steps_a[p] if s not in loose] == [s for s in steps_b[p] if s not in loose] for p in steps_a)


def _coupling(graph: KnowledgeGraph) -> set[tuple[str, str, float, str]]:
    return {
        (edge.source_id, edge.target_id, edge.confidence, json.dumps(edge.metadata, sort_keys=True, default=str))
        for edge in graph.get_edges(edge_type=EdgeType.COUPLED_WITH)
    }


# What MCP replies render of community or process membership, per tool. Under the bands these parts are judged by NMI
# and process equivalence, so they are dropped before replies are compared byte for byte. Dropped, not replaced by a
# marker: one side may print a line (or a section of any length) that the other leaves out.
_CONTEXT_SECTIONS = ("## Processes", "## Community")
_CONTEXT_LINES = ("Processes: ", "Community: ")
_IMPACT_LINES = ("Processes: ", "**Affected processes")
_IMPACTED = re.compile(r"\d+ processes impacted")
_ABOUT_PROCESSES = ("- Results are grouped by process", "No result belongs to a process.")


def _mask_context(reply: str) -> str:
    kept: list[str] = []
    in_section = False
    for line in reply.splitlines():
        if line.startswith("## "):
            in_section = line.startswith(_CONTEXT_SECTIONS)
        if not (in_section or line.startswith(_CONTEXT_LINES)):
            kept.append(line)
    return "\n".join(kept)


def _mask_impact(reply: str) -> str:
    kept = [line for line in reply.splitlines() if not line.lstrip().startswith(_IMPACT_LINES)]
    return _IMPACTED.sub("N processes impacted", "\n".join(kept))


def _mask_query(reply: str) -> str:
    """Grouping by process moves results under ### headers, and only a side whose results are in a process groups
    them. Every result line carries its global rank, so the lines after the results header are compared as a set."""
    lines = [line for line in reply.splitlines() if not line.startswith(_ABOUT_PROCESSES)]
    header = next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines) - 1)
    body = sorted(line for line in lines[header + 1 :] if line.strip() and not line.startswith("### "))
    return "\n".join([*lines[: header + 1], *body])


_MASKERS: dict[str, Callable[[str], str]] = {
    "context": _mask_context,
    "impact": _mask_impact,
    "diff_impact": _mask_impact,
    "query": _mask_query,
}


def mask_layer2(tool: str, reply: str) -> str:
    """``reply`` without what renders community or process membership (a tool that renders none: as is)."""
    masker = _MASKERS.get(tool)
    return masker(reply) if masker else reply


def mcp_differences(ours: Sequence[Mapping[str, object]], full: Sequence[Mapping[str, object]]) -> int:
    """How many tool calls (same tool, same arguments, in the same order) reply differently once Layer 2 is masked."""
    if [(r["tool"], r["arguments"]) for r in ours] != [(r["tool"], r["arguments"]) for r in full]:
        return max(len(ours), len(full))  # not the same questions: nothing is comparable
    return sum(
        mask_layer2(str(a["tool"]), str(a["reply"])) != mask_layer2(str(b["tool"]), str(b["reply"]))
        for a, b in zip(ours, full, strict=True)
    )


def schedule_ok(steps: Sequence[Report]) -> bool:
    """The bounded re-partition over a replay: drift past 0.02 is repaired at the next step, and gaps stay <= 50."""
    since_full = 0
    for step, following in zip(steps, [*steps[1:], None], strict=True):
        since_full = 0 if step.layer2_identical else since_full + 1
        if since_full > MAX_STEPS_BETWEEN_REPARTITIONS:
            return False
        drifted = not step.layer2_identical and step.nmi < REPARTITION_BELOW_NMI
        if drifted and following is not None and not following.layer2_identical:
            return False
    return True


def main(argv: list[str] | None = None) -> int:
    """The command line in the module docstring: print the report as JSON, with ``within_bands`` and ``passed``, and
    return 0 when the refresh passes, else 1. A usage error exits with 2 (argparse); a graph that cannot be loaded
    raises."""
    ap = argparse.ArgumentParser(prog="python -P -m code_intel.layer2_bands", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("refreshed", help="the incrementally refreshed graph")
    ap.add_argument("full", help="a full build of the same commit")
    ap.add_argument("--prev", help="the refresh before this one, for community-id stability")
    ap.add_argument("--changed", action="append", default=[], help="a file changed since --prev (repeatable)")
    ap.add_argument("--replies", nargs=2, metavar=("OURS", "FULL"), help="MCP replies of both sides (JSON lists)")
    args = ap.parse_args(argv)
    previous = load_graph(args.prev) if args.prev else None
    report = check(load_graph(args.refreshed), load_graph(args.full), previous, frozenset(args.changed))
    if args.replies:
        ours, theirs = (json.loads(Path(path).read_text()) for path in args.replies)
        report = replace(report, mcp_differences=mcp_differences(ours, theirs))
    print(json.dumps({**asdict(report), "within_bands": report.within_bands, "passed": report.passed}, indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
