"""Compare storage drivers in separate processes with the same typed graph payload.

Use only local trusted graph.pickle files. The benchmark never opens a production DB.
"""

import argparse
import hashlib
import importlib
import inspect
import json
import resource
import statistics
import sys
from pathlib import Path
from time import perf_counter

import pyarrow as pa


def column_stats(nodes, edges):
    """Measure materializing optional fields already extracted by the parser."""
    fields = {
        "signature": lambda: [pa.array([n.parameters for n in nodes], pa.string())],
        "span": lambda: [pa.array([getattr(n, k) for n in nodes], pa.int64()) for k in ("start_line", "end_line")],
        "docstring": lambda: [pa.array([n.docstring for n in nodes], pa.string())],
        "decorators": lambda: [pa.array([json.dumps(n.decorators) if n.decorators is not None else None
                                         for n in nodes], pa.string())],
        "types": lambda: [pa.array([getattr(e, k) for e in edges if e.type.value == "USES_TYPE"], pa.string())
                          for k in ("source_id", "target_id")],
    }
    results = {}
    for name, extract in fields.items():
        times = []
        for _ in range(5):
            t = perf_counter()
            cols = extract()
            times.append(perf_counter() - t)
        results[name] = {"median_s": statistics.median(times), "bytes": sum(c.nbytes for c in cols),
                         "populated": len(cols[0]) - cols[0].null_count}
    return results


def tables(nodes, edges):
    from code_intel.db import _derive_repo

    meta = [json.dumps(n.metadata) if n.metadata is not None else None for n in nodes]
    node = {}
    for name in ("id", "name", "kind", "file_path", "start_line", "end_line", "docstring", "size_bytes",
                 "line_count", "qualified_name", "decorators", "parameters", "is_async", "is_test", "source"):
        dtype = pa.string()
        if name in {"start_line", "end_line", "size_bytes", "line_count"}:
            dtype = pa.int64()
        elif name in {"is_async", "is_test"}:
            dtype = pa.bool_()
        values = [getattr(n, name) for n in nodes]
        if name == "kind":
            values = [v.value for v in values]
        if name == "decorators":
            values = [json.dumps(v) if v is not None else None for v in values]
        node[name] = pa.array(values, dtype)
    node["repo"] = [_derive_repo(n.id, n.kind.value, m) for n, m in zip(nodes, meta)]
    node["metadata"] = pa.array(meta, pa.string())
    yield "CodeNode", pa.table(node)
    if edges:
        yield "CodeRelation", pa.table({
            "from": [e.source_id for e in edges], "to": [e.target_id for e in edges],
            "type": [e.type.value for e in edges],
            "confidence": pa.array([e.confidence for e in edges], pa.float64()),
            "metadata": [json.dumps(e.metadata) for e in edges],
        })


def digest(rows):
    hashes = sorted(hashlib.sha256(json.dumps(r).encode()).digest() for r in rows)
    return len(rows), hashlib.sha256(b"".join(hashes)).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("driver", choices=["kuzu", "ladybug"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--memory", action="store_true")
    parser.add_argument("--buffer-mib", type=int)
    parser.add_argument("--max-db-gib", type=int)
    args = parser.parse_args()
    if any(v is not None and v <= 0 for v in (args.buffer_mib, args.max_db_gib)):
        parser.error("database limits must be positive")
    # Both extensions register a Database class. Load exactly one per process.
    db = importlib.import_module(args.driver)
    settings = {}
    if args.buffer_mib:
        settings["buffer_pool_size"] = args.buffer_mib << 20
    if args.max_db_gib:
        settings["max_db_size"] = args.max_db_gib << 30
    # Override both opens, even if the production adapter has its own limits.
    constructor = db.Database
    defaults = inspect.signature(constructor).parameters
    opens = []

    class MeasuredDatabase(constructor):
        def __init__(self, *positional, **kwargs):
            kwargs.update(settings)
            opens.append({k: kwargs.get(k, defaults[k].default) for k in ("buffer_pool_size", "max_db_size")})
            super().__init__(*positional, **kwargs)

    db.Database = MeasuredDatabase
    sys.modules["kuzu"] = db
    from code_intel.db import KuzuAdapter

    args.output.mkdir(parents=True)
    from code_intel.graph_diff import load_graph

    graph = load_graph(args.state)  # a state directory reads its published revision
    nodes = graph.nodes()
    best = {}
    for e in graph.iter_edges():
        if graph.get_node(e.source_id) is None or graph.get_node(e.target_id) is None:
            continue
        key = e.source_id, e.target_id, e.type
        if key not in best or e.confidence > best[key].confidence:
            best[key] = e
    edges = list(best.values())
    target = max((n.id for n in nodes if n.kind.value == "Function"), key=len)
    path = ":memory:" if args.memory else str(args.output / "graph.db")
    summary = {"driver": args.driver, "version": db.__version__, "memory": args.memory, "opens": opens}
    start = perf_counter()
    adapter = KuzuAdapter(path)
    adapter.init_db()
    conn = adapter._get_conn()
    for name, tab in tables(nodes, edges):
        if args.driver == "kuzu":
            conn.execute(f"COPY {name} FROM tab")
        else:
            conn.execute(f"COPY {name} FROM $tab", {"tab": tab})
    if not args.memory:
        conn.close()
        adapter._db.close()
    summary["load_s"] = perf_counter() - start
    if not args.memory:
        start = perf_counter()
        adapter = KuzuAdapter(path)
        adapter.init_db(read_only=True)
        summary["open_s"] = perf_counter() - start
    for name, query in [
        ("lookup", lambda: adapter.find_node(target)),
        ("neighbors", lambda: adapter.find_neighbors(target)),
        ("count", lambda: adapter.query("MATCH (n:CodeNode) WHERE n.kind = 'Function' RETURN count(n)")),
    ]:
        samples = []
        for _ in range(31):
            start = perf_counter()
            result = query()
            samples.append(perf_counter() - start)
        summary[name] = {"cold_ms": samples[0] * 1000, "median_ms": statistics.median(samples[1:]) * 1000,
                         "rows": int(bool(result)) if name == "lookup" else len(result)}
    summary["peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    summary["nodes"] = digest(adapter.query("MATCH (n:CodeNode) RETURN n.*"))
    summary["edges"] = digest(adapter.query("MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) RETURN a.id,b.id,r.*"))
    if summary["nodes"][0] != len(nodes) or summary["edges"][0] != len(edges):
        raise ValueError("graph row count mismatch")
    summary["fields"] = column_stats(nodes, edges)
    (args.output / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
