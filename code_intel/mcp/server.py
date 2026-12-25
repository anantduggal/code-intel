"""Stdio transport entry point for the code-intelligence MCP server.

Usage::

    python -P -m code_intel.mcp.server --db .code-intel/graph.db
    python -P -m code_intel.mcp.server --db .code-intel/graph.db --verbose

The server communicates over stdin/stdout using the MCP JSON-RPC protocol.
Claude Desktop and other MCP clients can connect via this stdio transport.

The process that the client starts keeps the connection, and the server (:mod:`code_intel.mcp.stdio_server`) runs behind it, so an open
window goes on with the new program after an upgrade (:mod:`code_intel.mcp.renewing`). On Windows it is the server itself.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    if os.name == "nt":
        from code_intel.mcp.stdio_server import cli  # its libraries: the process that keeps the connection does without

        cli()
    from code_intel.mcp.renewing import Connection

    kept = {"-P": sys.flags.safe_path, "-E": sys.flags.ignore_environment, "-s": sys.flags.no_user_site}  # -I is all three
    flags = [flag for flag, is_set in kept.items() if is_set]
    code = Connection([sys.executable, *flags, "-m", "code_intel.mcp.stdio_server", *sys.argv[1:]]).run()
    os._exit(code)  # a thread may read the client's pipe still, and Python's own way out would wait for it


if __name__ == "__main__":
    main()
