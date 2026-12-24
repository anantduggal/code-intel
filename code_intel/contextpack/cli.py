"""``code-intel pack`` and ``code-intel plan``."""

import click

from code_intel.freshness.ask import from_the_code_as_it_is
from code_intel.repo_top import CODE


@click.command("pack")
@click.argument("symbol", type=CODE)
@click.option("--depth", type=click.IntRange(1, 4), default=2, show_default=True, help="Incoming call hops.")
@click.option("--budget", type=click.IntRange(min=200), default=600, show_default=True, help="Estimated tokens (4 characters each).")
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Graph database path.")
@click.option("--repo", default=".", show_default=True, help="Checkout for the revision check.")
@from_the_code_as_it_is
def pack(symbol: str, depth: int, budget: int, db: str, repo: str) -> None:
    """Give an agent a compact map of non-test callers of SYMBOL.

    Use a function, Class.method, path:name or full node id. Each numbered
    caller points to an earlier row. Check the cited lines in source.
    """
    from code_intel.cli_graph.commands import open_graph
    from code_intel.contextpack.callers import caller_pack

    with open_graph(db) as adapter:
        try:
            text = caller_pack(adapter, symbol, depth=depth, budget=budget)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    click.echo(text)


@click.command("plan")
@click.argument("issue")
@click.option("--limit", type=click.IntRange(1, 10), default=5, show_default=True, help="Maximum candidate functions.")
@click.option("--db", type=click.Path(), help="Graph path. Defaults to .code-intel/graph.db under --repo.")
@click.option(
    "--repo", type=click.Path(exists=True, file_okay=False), default=".", show_default=True, help="Checkout for source and history."
)
@click.option("--json", "as_json", is_flag=True, help="Return the evidence as JSON.")
@from_the_code_as_it_is
def plan(issue: str, limit: int, db: str, repo: str, as_json: bool) -> None:
    """Propose a fix order for ISSUE with functions, callers, tests and local history."""
    import json
    from dataclasses import asdict
    from pathlib import Path

    from code_intel.cli_graph.commands import open_graph
    from code_intel.contextpack.plan import format_plan, make_plan
    from code_intel.freshness.revisions import graph_dir

    with open_graph(db) as adapter:
        try:
            result = make_plan(adapter, graph_dir(db), Path(repo), issue, limit)
        except (ValueError, OSError) as exc:
            raise click.ClickException(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(asdict(result)))
    else:
        click.echo(format_plan(result))
