"""Size of what an MCP client puts in the model's context for this server: tools/list plus the server instructions.

    uv run python eval/mcp/surface.py --db .code-intel/graph.db [--tools all]

Prints the tool count, bytes and an estimated token count (bytes / 4: a rough rule for English and JSON; the
agent A/B measures real tokens). Builds no index: point --db at an existing one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path


def measure(db: Path) -> dict:
    from code_intel.explorer.app import create_mcp_server

    mcp = create_mcp_server(db)
    tools = asyncio.run(mcp.list_tools())
    listing = json.dumps({"tools": [t.model_dump(by_alias=True, exclude_none=True) for t in tools]})
    per_tool = {t.name: len(json.dumps(t.model_dump(by_alias=True, exclude_none=True))) for t in tools}
    instructions = mcp.instructions or ""
    total = len(listing.encode()) + len(instructions.encode())
    return {
        "tools": len(tools),
        "names": sorted(per_tool),
        "tools_list_bytes": len(listing.encode()),
        "instructions_bytes": len(instructions.encode()),
        "total_bytes": total,
        "est_tokens": round(total / 4),
        "per_tool_bytes": dict(sorted(per_tool.items(), key=lambda kv: -kv[1])),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=Path(".code-intel/graph.db"))
    ap.add_argument("--tools", default=None, help="value for CODE_INTEL_TOOLS (e.g. 'all')")
    args = ap.parse_args()
    if args.tools is not None:
        os.environ["CODE_INTEL_TOOLS"] = args.tools
    print(json.dumps(measure(args.db), indent=2))


if __name__ == "__main__":
    main()
