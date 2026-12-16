"""Measure a fresh MCP server and real in-process tool invocations in a new interpreter."""

import sys
import time


async def probe(db, query, dest, start):
    import json
    import statistics
    from importlib.util import find_spec

    from code_intel.explorer.app import create_mcp_server

    # The old benchmark checkouts predate the compact MCP surface.
    tool, args = "search", {"query": query}
    if find_spec("code_intel.mcp.surface") is None:
        tool, args = "query", {"query": query, "mode": "bm25", "include_hints": False}
    server = create_mcp_server(db)
    ready = time.perf_counter()

    async def search():
        result = await server.call_tool(tool, args)
        items = result[0] if isinstance(result, tuple) else result
        return "".join(getattr(item, "text", "") for item in items)

    answer = await search()
    first = time.perf_counter()
    samples = []
    for _ in range(9):
        t = time.perf_counter()
        await search()
        samples.append(time.perf_counter() - t)
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    row = {"tool": tool, "startup_s": ready - start, "query_s": first - ready, "answer_at": first,
           "warm_median_s": statistics.median(samples), "server_rss_bytes": rss, "hit": query.lower() in answer.lower()}
    (dest / "query.json").write_text(json.dumps(row))
    print(answer[:300])


if __name__ == "__main__":
    start = time.perf_counter()
    sys.path.insert(0, ".")
    import asyncio
    from pathlib import Path

    asyncio.run(probe(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), start))
