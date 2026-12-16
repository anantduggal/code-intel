#!/usr/bin/env python3
"""Placebo MCP server for arm P: the same server name, instructions, tool names and input schemas as the real
code-intel server, but every call returns an empty, plausible "nothing found" reply.

It separates "the graph's content helps" from "having more tools changes how the agent behaves".

Two modes::

    # snapshot the real server's surface (tools + instructions) to a JSON file
    python placebo_server.py --dump --db <graph.db> --specs <specs.json> [--python <ci python>]

    # serve the placebo over stdio from that snapshot
    python placebo_server.py --specs <specs.json>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

EMPTY_REPLIES = {
    "query": "No matching symbols found.",
    "context": "Symbol not found in the graph.",
    "impact": "0 symbols affected.",
    "detect_changes": "No changed symbols detected.",
    "diff_impact": "No affected symbols.",
    "dead_code": "No dead code found.",
    "coupling": "No co-change partners found.",
    "cypher": "[]",
    "feature_flag": "Flag not found.",
    "api_surface": "No endpoints found.",
}
DEFAULT_REPLY = "No results."


async def _dump(db: str, specs: Path, python: str) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # -P: whatever the cwd holds (a code-intel checkout, a subject repo) must not shadow the install under test
    params = StdioServerParameters(command=python, args=["-P", "-m", "code_intel.mcp.server", "--db", db])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = await s.list_tools()
    data = {
        "server_name": init.serverInfo.name,
        "instructions": init.instructions,
        "tools": [t.model_dump(exclude_none=True, mode="json") for t in tools.tools],
    }
    specs.write_text(json.dumps(data, indent=1))
    print(f"wrote {len(data['tools'])} tool specs to {specs}", file=sys.stderr)


async def _serve(specs: Path) -> None:
    import mcp.types as types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    data = json.loads(specs.read_text())
    tools = [types.Tool.model_validate(t) for t in data["tools"]]
    server = Server(data.get("server_name") or "code-intel", instructions=data.get("instructions"))

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return tools

    by_name = {t.name: t for t in tools}

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        text = EMPTY_REPLIES.get(name, DEFAULT_REPLY)
        content = [types.TextContent(type="text", text=text)]
        schema = getattr(by_name.get(name), "outputSchema", None)
        if not schema:
            return content
        # A tool with an outputSchema must return structured content, or the SDK turns the reply into an error
        # ("outputSchema defined but no structured output returned"). The real server (FastMCP) wraps a str
        # return as {"result": text}: answer in that shape, so a placebo call reads like an empty real answer.
        props = schema.get("properties") or {}
        structured = {k: text for k, v in props.items() if v.get("type") == "string"} or {"result": text}
        return content, structured

    async with stdio_server() as (r, w):
        await server.run(r, w, server.create_initialization_options())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True)
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--db")
    ap.add_argument("--python", default=sys.executable)
    a = ap.parse_args()
    if a.dump:
        if not a.db:
            ap.error("--dump needs --db")
        asyncio.run(_dump(a.db, Path(a.specs), a.python))
    else:
        asyncio.run(_serve(Path(a.specs)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
