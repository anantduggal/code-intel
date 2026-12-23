"""CLI commands for the advanced tools: the same answers as the MCP tools, from a shell.

    code-intel trace checkout apply_discount
    code-intel trace shop/api.py:create_order OrderService.place --json
    code-intel span checkout.place_order
    code-intel why Cart.total
    code-intel tests-for Cart.total
    code-intel tests-for --diff main...HEAD --command
    code-intel overview src/shop
    code-intel changes Cart.total --since v2.1.0
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path

import click

from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET
from code_intel.freshness.revisions import graph_dir
from code_intel.mcp.staleness import staleness_note
from pipeline.fingerprint import resolve_repo_root

_DEFAULT_DB = ".code-intel/graph.db"
_STALENESS = "code_intel.staleness"


def _open(db: str, repo: str | None = None, as_json: bool = False):
    """The published graph, after a line on stderr when it is behind the repository: what is asked for may be newer. With
    ``--json`` the line is part of the answer (:func:`_emit_json`)."""
    from code_intel.db import KuzuAdapter
    from code_intel.freshness.revisions import resolve_graph

    path = resolve_graph(db)  # the published revision (or the legacy layout)
    if not path.exists():
        click.echo(f"Error: no graph at '{db}'. Run `code-intel build` first (or pass --db).", err=True)
        sys.exit(1)
    if note := staleness_note(db, resolve_repo_root(Path(db), repo)):
        if as_json:
            click.get_current_context().meta[_STALENESS] = note
        else:
            click.echo(note, err=True)
    adapter = KuzuAdapter(path)
    adapter.init_db(read_only=True)
    return adapter


def _emit_json(answer: Mapping[str, object]) -> None:
    note = click.get_current_context().meta.get(_STALENESS)
    click.echo(json.dumps({**answer, "staleness": note} if note else answer, indent=2))


@click.command("trace")
@click.argument("source")
@click.argument("target")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--max-hops", default=6, show_default=True, help="Longest path searched")
@click.option("--paths", "max_paths", default=5, show_default=True, help="Most paths listed")
@click.option("--edges", "edges", multiple=True, metavar="TYPE",
              help="Edge type to follow (repeatable; default CALLS), e.g. --edges CALLS --edges IMPORTS")
@click.option("--repo", default=None, help="Repository root the graph was built from (default: the root the build recorded)")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def trace_cmd(source: str, target: str, db: str, max_hops: int, max_paths: int, edges: tuple[str, ...],
              repo: str | None, token_budget: int, as_json: bool) -> None:
    """How does SOURCE reach TARGET? Call paths between two symbols, shortest first, with path:line per hop.

    SOURCE and TARGET are names (checkout), Class.method, path/file.py:name, file paths or node ids.
    """
    from code_intel.advanced.trace import format_trace, trace

    result = trace(_open(db, repo, as_json), source, target, max_hops=max_hops, max_paths=max_paths, edge_types=list(edges) or None)
    if as_json:
        _emit_json(result.as_dict())
    else:
        click.echo(format_trace(result, token_budget=token_budget))
    if result.error or not (result.source.found and result.target.found):
        sys.exit(2)


@click.command("span")
@click.argument("name", required=False, default="")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--repo", default=None, help="Repository root the graph was built from (default: the folder above .code-intel)")
@click.option("--sites", "max_sites", default=5, show_default=True, help="Most sites listed")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def span_cmd(name: str, db: str, repo: str | None, max_sites: int, token_budget: int, as_json: bool) -> None:
    """Which code emits trace span NAME? The symbol that creates it, its callers and the tests that reach it.

    NAME is the span name from a trace ("checkout.place_order") or a glob ("orders.*"); leave it out to list every
    span name in the repo. Reads OpenTelemetry, Effect, tracer.trace/wrap and logfire spans.
    """
    from code_intel.advanced.spans import find_span, format_span
    from search.build import load_source_roots

    db_path = Path(db)
    adapter = _open(db, repo, as_json)
    # graph_dir: the published revision holds search_manifest.json (the recorded source roots), not <state>/.
    roots = load_source_roots(graph_dir(db), repo or db_path.resolve().parent.parent)
    result = find_span(adapter, name, roots, max_sites=max_sites)
    if as_json:
        _emit_json(result.as_dict())
    else:
        click.echo(format_span(result, token_budget=token_budget))
    if name and not result.matches:
        sys.exit(2)


@click.command("why")
@click.argument("symbol")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--repo", default=None, help="Repository root the graph was built from (default: the folder above .code-intel)")
@click.option("--commits", "max_commits", default=8, show_default=True, help="Most commits listed")
@click.option("--timeout", "timeout_s", default=5.0, show_default=True,
              help="Seconds for the full history walk (git log -L) before answering from blame alone")
@click.option("--blame-only", is_flag=True, default=False, help="Skip the history walk: only the commits that own today's lines")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens (estimated at 4 chars per token)")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def why_cmd(symbol: str, db: str, repo: str | None, max_commits: int, timeout_s: float, blame_only: bool,
            token_budget: int, as_json: bool) -> None:
    """Why is SYMBOL the way it is? The commits, PRs, issues and stated reasons behind its current lines.

    Every line cites a commit, a PR or issue number, or a file:line. Read from local git history (git log -L and
    blame); comments in the code that say why and docs that mention the symbol are included. No network.
    """
    from code_intel.advanced.why import format_why, why
    from search.build import load_source_roots

    db_path = Path(db)
    adapter = _open(db, repo, as_json)
    # graph_dir: the published revision holds search_manifest.json (the recorded source roots), not <state>/.
    roots = load_source_roots(graph_dir(db), repo or db_path.resolve().parent.parent)
    result = why(adapter, symbol, roots, max_commits=max_commits, timeout_s=timeout_s, history=not blame_only)
    if as_json:
        _emit_json(result.as_dict())
    else:
        click.echo(format_why(result, token_budget=token_budget, max_commits=max_commits))
    if result.node is None:
        sys.exit(2)


@click.command("tests-for")
@click.argument("target", required=False, default="")
@click.option("--diff", "diff", default=None, metavar="RANGE",
              help="Select for the code a diff touches, read as `review` reads RANGE: HEAD (uncommitted changes), "
                   "A (A against the working tree), A..B, or A...B (from the merge base, as a PR shows it)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--repo", default=None, help="Repository root (default: the folder above .code-intel)")
@click.option("--tests", "max_tests", default=25, show_default=True, help="Most tests listed")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
@click.option("--command", "command_only", is_flag=True, default=False,
              help="Print only the command(s) that run the selected tests (for scripts and CI)")
def tests_for_cmd(target: str, diff: str | None, db: str, repo: str | None, max_tests: int, token_budget: int,
                  as_json: bool, command_only: bool) -> None:
    """Which tests exercise TARGET (a symbol, file or node id), or the code a diff changes (--diff RANGE)?

    Ranked by hop distance: tests that reach it in the graph first (through pytest fixtures too), then tests that
    hold an object of a class whose method reaches it ("may"), then tests named after it. Prints the pytest,
    go test, cargo test or vitest command for the closest 25, and for all of them.
    """
    from code_intel.advanced.tests_for import format_tests_for, tests_for
    from search.build import load_source_roots

    if not target and diff is None:
        raise click.UsageError("give a TARGET or --diff REF")
    db_path = Path(db)
    adapter = _open(db, repo, as_json)
    root = Path(repo) if repo else db_path.resolve().parent.parent
    result = tests_for(adapter, target or None, diff=diff, repo=root, roots=load_source_roots(db_path.parent, root))
    if as_json:
        _emit_json(result.as_dict())
    elif command_only:  # every selected test: the safe set for CI
        for command in result.commands:
            click.echo(command)
    else:
        click.echo(format_tests_for(result, token_budget=token_budget, max_tests=max_tests))
    if result.error and not result.hits:
        sys.exit(2)


@click.command("overview")
@click.argument("target", required=False, default="")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--limit", default=6, show_default=True, help="Most items per section")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def overview_cmd(target: str, db: str, limit: int, token_budget: int, as_json: bool) -> None:
    """What is TARGET? The shape of a folder, a file or a community (its id or name); with no TARGET, the repo.

    Its size, entry points, most-called symbols and hubs, what it depends on and what depends on it (tests apart),
    the packages it imports, its layout and communities. Counted from the graph; no model.
    """
    from code_intel.advanced.overview import format_overview, overview

    result = overview(_open(db, None, as_json), target, limit=limit)
    if as_json:
        _emit_json(result.as_dict())
    else:
        click.echo(format_overview(result, token_budget=token_budget))
    if result.error:
        sys.exit(2)


@click.command("changes")
@click.argument("target", required=False, default="")
@click.option("--since", default="30 days ago", show_default=True,
              help="Where the window starts: a ref (v2.1.0, main~20, a sha) or a date ('30 days ago', 2026-11-01)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Path to the graph database")
@click.option("--repo", default=None, help="Repository root the graph was built from (default: the folder above .code-intel)")
@click.option("--commits", "max_commits", default=8, show_default=True, help="Most commits listed")
@click.option("--budget", "token_budget", default=DEFAULT_TOKEN_BUDGET, show_default=True,
              help="Answer size cap in tokens")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def changes_cmd(target: str, since: str, db: str, repo: str | None, max_commits: int, token_budget: int,
                as_json: bool) -> None:
    """What changed in and around TARGET (a symbol, a file, a folder; none: the repo) since --since?

    The commits that touched it (for a symbol, its current lines), the symbols they changed, ranked by lines, and for
    a symbol its callers and callees that changed too. Read from local git history.
    """
    from code_intel.advanced.changes import changes, format_changes

    root = Path(repo) if repo else Path(db).resolve().parent.parent
    result = changes(_open(db, repo, as_json), target, since, repo=root, max_commits=max_commits)
    if as_json:
        _emit_json(result.as_dict())
    else:
        click.echo(format_changes(result, token_budget=token_budget, max_commits=max_commits))
    if result.error:
        sys.exit(2)


COMMANDS = (trace_cmd, span_cmd, why_cmd, tests_for_cmd, overview_cmd, changes_cmd)


def register_cli(group: click.Group) -> None:
    """Add the advanced commands to the ``code-intel`` group."""
    for command in COMMANDS:
        group.add_command(command)
