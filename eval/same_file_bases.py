"""Grade a graph's inheritance links between classes of one file against Python's own scoping rules.

    python eval/same_file_bases.py graphs/click/graph.db path/to/click [EXAMPLES]

The expected parent of every base written as a bare name comes from the source alone
(code_intel/tests/python_scope_oracle.py), never from the graph. Links whose answer depends on the run, and classes or
parents that share one node with another definition, are counted apart. Prints EXAMPLES wrong links as well.
"""

from __future__ import annotations

import sys
from collections import Counter, defaultdict
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.python_scope_oracle import BaseLink, same_file_bases


def _verdict(graph: KnowledgeGraph, path: str, link: BaseLink, parents: set[str]) -> str:
    child = graph.get_node(f"{path}:{link.source[0]}:{NodeKind.CLASS}")
    if child is None:
        return "class has no node"
    if child.start_line not in (link.source[1], link.source[1] - 1):  # a decorated class may start a line earlier
        return "class shares its node with another definition"
    if not link.certain:
        return "depends on the run"
    wanted = f"{path}:{link.target[0]}:{NodeKind.CLASS}" if link.target else None
    if wanted == child.id:
        return "extends an earlier definition of itself"
    if wanted is not None and graph.get_node(wanted) is None:
        return "parent has no node"
    linked = {p for p in parents if p.rsplit(":", 2)[0] == path and p.rsplit(":", 2)[1].rsplit(".", 1)[-1] == link.name}
    if linked == ({wanted} if wanted else set()):
        return "right"
    return "WRONG" if linked else "MISSING"


def main(db: Path, repo: Path, examples: int) -> None:
    graph = load_graph(graph_dir(db))
    parents: dict[str, set[str]] = defaultdict(set)
    for edge in graph.iter_edges():
        if edge.type in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS):
            parents[edge.source_id].add(edge.target_id)
    counts: Counter[str] = Counter()
    shown: list[str] = []
    for path in sorted(n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith(".py")):
        try:
            links = same_file_bases((repo / path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            counts["file not readable"] += 1
            continue
        for link in links:
            verdict = _verdict(graph, path, link, parents[f"{path}:{link.source[0]}:{NodeKind.CLASS}"])
            counts[verdict] += 1
            if verdict in ("WRONG", "MISSING"):
                shown.append(f"{verdict} {path}:{link.source[1]} {link.source[0]}({link.name}), Python: {link.target}")
    for verdict, count in counts.most_common():
        print(f"{count:6} {verdict}")
    print("\n".join(shown[:examples]))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 0)
