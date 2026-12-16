"""Reproduce Django graph serving measurements on a trusted local benchmark graph.

Run "seeds" separately. Only that step reads the trusted pickle, whose iteration
order determines ties for the top 50. The server must never deserialize it.
"""

import argparse
import asyncio
import hashlib
import json
import math
import random
import resource
import statistics
import sys
import time
from pathlib import Path


def samples(state):
    from code_intel.constants import EdgeType, NodeKind
    from code_intel.graph_diff import load_graph

    graph = load_graph(state)  # a state directory reads its published revision
    nodes = {n.id: n for n in graph.iter_nodes()}
    incoming = {}
    for edge in graph.iter_edges():
        if edge.type == EdgeType.CALLS and edge.source_id in nodes and edge.target_id in nodes:
            incoming.setdefault(edge.target_id, set()).add(edge.source_id)
    rng = random.Random(20261216)
    methods = sorted(k for k, n in nodes.items() if n.kind == NodeKind.METHOD)
    tests = sorted(k for k, n in nodes.items() if n.is_test and n.kind in (NodeKind.FUNCTION, NodeKind.METHOD))
    classes = sorted(k for k, n in nodes.items() if n.kind == NodeKind.CLASS)
    random_methods = rng.sample(methods, 200)
    called = rng.sample([m for m in methods if m in incoming], 200)
    hubs = sorted(incoming, key=lambda k: -len(incoming[k]))[:50]
    return {
        "context": random_methods + called + hubs,
        "impact": random_methods[:100] + called[:100] + hubs,
        "tests": rng.sample(tests, min(100, len(tests))),
        "classes": rng.sample(classes, min(100, len(classes))),
        "search": [nodes[m].name for m in random_methods],
    }


def summarize(label, elapsed, responses, results):
    ordered = sorted(elapsed)
    print(
        label,
        len(elapsed),
        "p50",
        round(statistics.median(ordered), 4),
        "p95",
        round(ordered[math.ceil(len(ordered) * 0.95) - 1], 4),
        flush=True,
    )
    results[label] = {"ms": elapsed, "sha256": responses}


async def run(args, seeds):
    from code_intel.db import KuzuAdapter
    from code_intel.explorer.app import create_mcp_server
    from code_intel.mcp.tools.context import format_context
    from code_intel.mcp.tools.impact import format_impact

    start = time.perf_counter()
    adapter = KuzuAdapter(args.state / "graph.db")
    adapter.init_db(read_only=True)
    if args.mode == "mcp":
        server = create_mcp_server(args.state / "graph.db", adapter=adapter)
    else:
        from importlib.util import find_spec

        graph = adapter
        if find_spec("code_intel.mcp.serving"):
            from code_intel.mcp.serving import ServingGraph

            graph = ServingGraph(adapter)
    results = {"open_ms": 1000 * (time.perf_counter() - start)}
    print("open", results["open_ms"], flush=True)
    if args.mode == "format":
        for label in ("context", "impact", "tests", "classes"):
            elapsed, hashes = [], []
            for sid in seeds[label]:
                start = time.perf_counter()
                text = format_context(sid, graph, "") if label == "context" else format_impact(sid, graph, 3, "")
                elapsed.append(1000 * (time.perf_counter() - start))
                hashes.append(hashlib.sha256(text.encode()).hexdigest())
            summarize(label, elapsed, hashes, results)
    else:
        for label in ("context", "callers", "impact", "search", "cypher"):
            ids = seeds["context"] if label == "callers" else seeds.get(label, seeds["context"][:50])
            elapsed, hashes = [], []
            for sid in ids:
                params = {"symbol": sid}
                if label == "search":
                    params = {"query": sid}
                elif label == "cypher":
                    params = {"query": "MATCH (n:CodeNode) RETURN count(n)"}
                start = time.perf_counter()
                answer = await server.call_tool(label, params)
                elapsed.append(1000 * (time.perf_counter() - start))
                if getattr(answer, "isError", False):
                    raise ValueError((label, sid, answer))
                items = answer[0] if isinstance(answer, tuple) else answer
                text = "".join(x.text for x in items)
                hashes.append(hashlib.sha256(text.encode()).hexdigest())
            summarize(label, elapsed, hashes, results)
    results["peak_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024)
    print("peak MiB", results["peak_mib"])
    args.output.write_text(json.dumps(results))
    adapter.close()
    if args.oracle:
        expected = json.loads(args.oracle.read_text())
        for label, row in expected.items():
            if isinstance(row, dict) and "sha256" in row:
                hashes = results[label]["sha256"]
                if hashes != row["sha256"]:
                    raise ValueError(f"{label}: response hashes differ from {args.oracle}")
                print(f"{label}: {len(hashes)} identical responses")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["seeds", "format", "mcp"])
    parser.add_argument("state", type=Path)
    parser.add_argument("seeds", type=Path)
    parser.add_argument("output", nargs="?", type=Path)
    parser.add_argument("--oracle", type=Path, help="Check every text response against a baseline JSON file")
    args = parser.parse_args()
    if args.mode != "seeds" and args.output is None:
        parser.error("format and mcp require an output file")
    if args.mode == "seeds":
        args.seeds.write_text(json.dumps(samples(args.state)))
    else:
        asyncio.run(run(args, json.loads(args.seeds.read_text())))
