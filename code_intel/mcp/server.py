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
from code_intel.freshness.options import project_of
from code_intel.freshness.revisions import resolve_graph, state_dir_of
from code_intel.git_settings import for_reading
from code_intel.repo_top import graph_meant, how_to_build, refuse_another, repository_of


@click.command("mcp-stdio")
@click.option(
    "--db",
    envvar="CODE_INTEL_DB",
    default=None,
    help="Path to KuzuDB database directory (env CODE_INTEL_DB; default: the graph of --repo, else of the repository one stands in).",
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
def cli(db: str | None, repo: str | None, verbose: bool) -> None:
    """Start the code-intelligence MCP server over stdio transport."""
    named = Path(repo).resolve() if repo else None
    given, db = db, db or str(graph_meant(named or Path.cwd(), by_repo=True)[1])
    db_path = resolve_graph(db)  # the published revision (or the legacy layout)
    if not db_path.exists() and project_of(db, repo) is None:
        click.echo(
            f"Error: Database not found at '{db_path}', and that is no folder of a git repository.\n"
            "Start the server in your project, or name a graph with --db.",
            err=True,
        )
        sys.exit(1)
    state = state_dir_of(db_path.resolve())
    if given and state.name == ".code-intel" and (state.parent / ".git").exists():  # `code-intel setup` writes the path, no person
        meant = repository_of(named) if named else state.parent
        refuse_another(meant, db, how_to_build(state / "graph.db"), by_repo=True)

    with for_reading():
        mcp = create_mcp_server(Path(db), verbose=verbose, repo_path=repo)  # follows the published revision (hot reload)
        mcp.run(transport="stdio")


if __name__ == "__main__":
    cli()
