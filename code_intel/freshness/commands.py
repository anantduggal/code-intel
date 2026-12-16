"""Freshness commands (``code-intel status``), registered on the main CLI by :func:`register_cli`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

DEFAULT_DB_PATH = ".code-intel/graph.db"


@click.command()
@click.option("--repo", default=".", show_default=True, help="Repository root")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database (its state directory is read)")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
@click.option(
    "--max-lag",
    type=float,
    default=None,
    metavar="SECONDS",
    help="Freshness SLO: exit 4 when a commit not yet in the graph has waited longer than this",
)
def status(repo: str, db: str, as_json: bool, max_lag: float | None) -> None:
    """Show how fresh the graph is: revision vs HEAD, lag, Layer-2 state, build activity, update times."""
    from code_intel.freshness.status import format_status, freshness_status

    state = freshness_status(Path(repo).resolve(), Path(db).parent)
    click.echo(json.dumps(state, indent=2) if as_json else format_status(state))
    if not state["built"]:
        sys.exit(1)
    if max_lag is not None and (state["commits_behind"] is None or (state["lag_s"] or 0) > max_lag):
        click.echo(f"SLO: the graph is behind HEAD by more than --max-lag {max_lag:g} s", err=True)
        sys.exit(4)


def register_cli(cli: click.Group) -> None:
    """Add the freshness commands to ``cli``."""
    cli.add_command(status)
