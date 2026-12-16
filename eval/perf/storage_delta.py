"""Time one private database edit over a trusted graph, separately from CLI and indexing.

Run in a new interpreter for each arm with the same input and a new output.
The source database is only ever copied. Use --verify against the path from
a previous --full run to compare every stored column outside the timer.
"""

import argparse
import json
import shutil
import time
from dataclasses import replace
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.profiling import peak_rss_bytes
from eval.perf.bench import active_dir
from eval.perf.replay_delta import rows

# Run against both sides of the refresh rollout. Older checkouts ship
# the adapter before the package that constructs its input.
if TYPE_CHECKING:
    from code_intel import db

    StorageDelta = db.StorageDelta
elif find_spec("code_intel.freshness"):
    StorageDelta = import_module("code_intel.freshness.delta").StorageDelta
else:
    from types import SimpleNamespace as StorageDelta


def edit(graph: KnowledgeGraph, file_path: str) -> "db.StorageDelta":
    """Simulate adding one function to a file. Build the exact target and the writer inputs."""
    file = next(n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path == file_path)
    symbol = f"{file_path}:PerfBasketNew:Function"
    if graph.get_node(symbol):
        raise ValueError(f"Fixture already contains {symbol}")
    fn = Node(symbol, "PerfBasketNew", NodeKind.FUNCTION, file_path, start_line=101, end_line=104, parameters="()", is_test=False)
    nodes = [replace(file, size_bytes=(file.size_bytes or 0) + 20), fn]
    edge = Edge(file.id, symbol, EdgeType.DEFINES)
    for node in nodes:
        graph.add_node(node)
    graph.add_edge(edge)
    return StorageDelta(
        base_rev=None,
        full=False,
        files_changed=(file_path,),
        nodes_upsert=tuple(nodes),
        nodes_delete=(),
        edges_upsert=(edge,),
        edges_delete=(),
    )


def normalized(path: Path) -> KnowledgeGraph:
    """Keep only the rows that made it through bulk COPY in older checkouts."""
    graph, _ = KnowledgeGraph.deserialize(path)
    kept = {}
    ids = graph.node_ids()
    for edge in graph.iter_edges():
        if edge.source_id not in ids or edge.target_id not in ids:
            continue
        key = edge.source_id, edge.target_id, edge.type
        if key not in kept or kept[key].confidence < edge.confidence:
            kept[key] = edge
    return KnowledgeGraph(_nodes={n.id: n for n in graph.iter_nodes()}, _edges=list(kept.values()))


def main() -> None:
    """Measure copy, open, write and close independently of validation."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("state", type=Path, help="Trusted build directory containing graph.pickle and graph.db")
    p.add_argument("file", help="File path in the graph, such as src/click/__init__.py")
    p.add_argument("output", type=Path, help="New directory for the private graph")
    p.add_argument("--full", action="store_true")
    p.add_argument("--verify", type=Path, help="Directory of the freshly built reference")
    args = p.parse_args()
    # Resolve once: publication between reads must never pair an earlier
    # pickle with a newer database.
    state = active_dir(args.state)
    graph = normalized(state / "graph.pickle")
    delta = edit(graph, args.file)
    args.output.mkdir()
    dst = args.output / "graph.db"
    start = time.perf_counter()
    if not args.full:
        shutil.copyfile(state / "graph.db", dst)
    copied = time.perf_counter()
    with KuzuAdapter(dst) as db:
        db.init_db()
        opened = time.perf_counter()
        if args.full:
            db.bulk_load(graph)
        else:
            db.apply_delta(graph, delta)
        written = time.perf_counter()
    end = time.perf_counter()
    print(
        json.dumps(
            {
                "copy_s": copied - start,
                "open_s": opened - copied,
                "write_s": written - opened,
                "close_s": end - written,
                "total_s": end - start,
                "peak_rss_bytes": peak_rss_bytes(),
                "patched": db._patched,
            }
        )
    )
    if args.verify:
        actual = rows(dst)
        if actual != rows(args.verify / "graph.db"):
            raise ValueError("Stored rows differ from the clean build")
        print("Identical node and relationship hashes", actual)


if __name__ == "__main__":
    main()
