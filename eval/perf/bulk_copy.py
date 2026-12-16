"""Time one fresh write using production COPY and verify against stored reference rows.

Run each configuration in a separate process. The input must be a trusted build
with a closed database and a graph.pickle from the same revision.
"""
import argparse
import json
from pathlib import Path
from time import perf_counter

from code_intel import db
from code_intel.profiling import peak_rss_bytes
from eval.perf.storage import digest


def stored_rows(path):
    reader = db.KuzuAdapter(path)
    reader.init_db(read_only=True)
    try:
        return [
            digest(reader.query("MATCH (n:CodeNode) RETURN n.*")),
            digest(reader.query("MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) RETURN a.id,b.id,r.*")),
        ]
    finally:
        reader._conn.close()
        reader._db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--rows", type=int, default=db._COPY_ROWS)
    parser.add_argument("--buffer-mib", type=int, default=0)
    parser.add_argument("--max-db-gib", type=int, default=64)
    args = parser.parse_args()
    if min(args.rows, args.max_db_gib) <= 0 or args.buffer_mib < 0:
        parser.error("Invalid COPY or database limit")
    args.output.mkdir(parents=True)
    path = args.output / "graph.db"
    from code_intel.graph_diff import load_graph

    graph = load_graph(args.state)  # a state directory reads its published revision
    db._COPY_ROWS = args.rows

    class ConfiguredDatabase(db.kuzu.Database):
        def __init__(self, *positional, **kwargs):
            kwargs.update(max_db_size=args.max_db_gib << 30, buffer_pool_size=args.buffer_mib << 20)
            super().__init__(*positional, **kwargs)

    db.kuzu.Database = ConfiguredDatabase
    writer = db.KuzuAdapter(path)
    writer.init_db()
    start = perf_counter()
    writer.bulk_load(graph)
    copied = perf_counter()
    writer._conn.close()
    writer._db.close()
    result = {"rows_per_copy": args.rows, "buffer_mib": args.buffer_mib, "max_db_gib": args.max_db_gib,
              "bulk_s": copied - start, "bulk_and_close_s": perf_counter() - start,
              "peak_rss_bytes": peak_rss_bytes(), "disk_bytes": path.stat().st_size}
    result["rows"] = stored_rows(path)
    result["identical"] = result["rows"] == stored_rows(args.state / "graph.db")
    (args.output / "summary.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result))
    if not result["identical"]:
        raise SystemExit("Stored rows changed")


if __name__ == "__main__":
    main()
