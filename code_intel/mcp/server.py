"""Stdio transport entry point for the code-intelligence MCP server.

Usage::

    python -P -m code_intel.mcp.server --db .code-intel/graph.db
    python -P -m code_intel.mcp.server --db .code-intel/graph.db --verbose

The server communicates over stdin/stdout using the MCP JSON-RPC protocol.
Claude Desktop and other MCP clients can connect via this stdio transport.

Intent tools (query_intent, link_doc, query_feature) need the optional ``intent``
extra and ``PINECONE_API_KEY``; without either they are skipped, with the reason and the command that adds
the extra in the log, and the core tools still work.
"""

from __future__ import annotations

import sys
from pathlib import Path

import click

from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import resolve_graph
from code_intel.git_settings import for_reading

_DEFAULT_DB_PATH = ".code-intel/graph.db"


@click.command("mcp-stdio")
@click.option(
    "--db",
    envvar="CODE_INTEL_DB",
    default=_DEFAULT_DB_PATH,
    show_default=True,
    help="Path to KuzuDB database directory (env CODE_INTEL_DB).",
)
@click.option(
    "--repo",
    envvar="CODE_INTEL_REPO",
    default=None,
    help="Repository the graph was built from (env CODE_INTEL_REPO; default: the root recorded at build time).",
)
@click.option(
    "--verbose",
    is_flag=True,
    default=False,
    help="Enable verbose (DEBUG) logging.",
)
def cli(db: str, repo: str | None, verbose: bool) -> None:
    """Start the code-intelligence MCP server over stdio transport."""
    db_path = resolve_graph(db)  # the published revision (or the legacy layout)
    if not db_path.exists():
        click.echo(
            f"Error: Database not found at '{db_path}'.\nRun `code-intel build` first to create the graph.",
            err=True,
        )
        sys.exit(1)

    with for_reading():
        mcp = create_mcp_server(Path(db), verbose=verbose, repo_path=repo)  # follows the published revision (hot reload)
        mcp.run(transport="stdio")


if __name__ == "__main__":
    cli()
