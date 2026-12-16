"""CLI commands for the advanced tools: the same answers as the MCP tools, from a shell.

    code-intel trace checkout apply_discount
    code-intel trace shop/api.py:create_order OrderService.place --json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET

_DEFAULT_DB = ".code-intel/graph.db"


def _open(db: str):
    from code_intel.db import KuzuAdapter

    path = Path(db)
    if not path.exists():
        click.echo(f"Error: no graph at '{path}'. Run `code-intel build` first (or pass --db).", err=True)
        sys.exit(1)
    adapter = KuzuAdapter(path)
    adapter.init_db(read_only=True)
    return adapter


@click.command("trace")
@click.argument("source")
@click.argument("target")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--max-hops", default=6, show_default=True, help="Longest path searched")
@click.option("--paths", "max_paths", default=5, show_default=True, help="Most paths listed")
@click.option("--edges", "edges", multiple=True, metavar="TYPE",
              help="Edge type to follow (repeatable; default CALLS), e.g. --edges CALLS --edges IMPORTS")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def trace_cmd(source: str, target: str, db: str, max_hops: int, max_paths: int, edges: tuple[str, ...],
              token_budget: int, as_json: bool) -> None:
    """How does SOURCE reach TARGET? Call paths between two symbols, shortest first, with path:line per hop.

    SOURCE and TARGET are names (checkout), Class.method, path/file.py:name, file paths or node ids.
    """
    from code_intel.advanced.trace import format_trace, trace

    result = trace(_open(db), source, target, max_hops=max_hops, max_paths=max_paths, edge_types=list(edges) or None)
    if as_json:
        click.echo(json.dumps(result.as_dict(), indent=2))
    else:
        click.echo(format_trace(result, token_budget=token_budget))
    if result.error or not (result.source.found and result.target.found):
        sys.exit(2)


COMMANDS = (trace_cmd,)


def register_cli(group: click.Group) -> None:
    """Add the advanced commands to the ``code-intel`` group."""
    for command in COMMANDS:
        group.add_command(command)
