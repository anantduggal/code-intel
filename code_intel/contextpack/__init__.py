"""Opt-in first-turn caller context for coding agents."""

import click


@click.command("pack")
@click.argument("symbol")
@click.option("--depth", type=click.IntRange(1, 4), default=2, show_default=True, help="Incoming call hops.")
@click.option("--budget", type=click.IntRange(min=200), default=600, show_default=True, help="Estimated tokens (4 characters each).")
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Graph database path.")
@click.option("--repo", default=".", show_default=True, help="Checkout for the revision check.")
def pack(symbol: str, depth: int, budget: int, db: str, repo: str) -> None:
    """Give an agent a compact map of non-test callers of SYMBOL.

    Use a function, Class.method, path:name or full node id. Each numbered
    caller points to an earlier row. Check the cited lines in source.
    """
    from code_intel.cli_graph.commands import open_graph, staleness_note
    from code_intel.contextpack.callers import caller_pack

    with open_graph(db) as adapter:
        try:
            text = caller_pack(adapter, symbol, depth=depth, budget=budget)
        except ValueError as exc:
            raise click.UsageError(str(exc)) from exc
    if note := staleness_note(db, repo):
        click.echo(note, err=True)
    click.echo(text)
