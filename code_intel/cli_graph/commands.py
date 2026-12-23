"""Human CLI on the graph: ``impact``, ``callers``, ``where``, ``dead``, ``diff-impact``.

Each command opens the graph read-only, answers from the same cores as the MCP tools, and prints rich tables
(or ``--json``). Symbols can be named the way a person would: ``add_item``, ``Cart.add_item``,
``shop/cart.py:42``, a file path, or a full node id. An ambiguous name lists its candidates (exit 2);
``--pick N`` chooses one.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import click

_DEFAULT_DB = ".code-intel/graph.db"
EXIT_AMBIGUOUS = 2


def open_graph(db: str) -> Any:
    from code_intel.db import KuzuAdapter
    from code_intel.freshness.revisions import resolve_graph

    db_path = resolve_graph(db)  # the published revision (or the legacy layout)
    if not db_path.exists():
        click.echo(f"Error: no graph at '{db}'. Run `code-intel build` first (or pass --db).", err=True)
        sys.exit(1)
    adapter = KuzuAdapter(db_path)
    adapter.init_db(read_only=True)
    return adapter


def staleness_note(db: str, repo: str) -> str:
    """'' when the graph was built at HEAD, else a one-line note."""
    try:
        from code_intel.freshness.revisions import graph_dir

        manifest = json.loads((graph_dir(db) / "manifest.json").read_text())
        built = manifest.get("be_commit_sha")
        answer = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=repo, capture_output=True, text=True, timeout=10,
                                check=False)
        head, head_names_none = answer.stdout.strip(), answer.returncode == 1
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if built and head_names_none:
        return f"Note: the graph is built at {built[:8]}, and HEAD names no commit; run `code-intel build --incremental` for current answers."
    if built is None or not head or built == head:
        return ""
    if not built:
        return "Note: the graph was built before the first commit; run `code-intel build --incremental` for current answers."
    try:
        n = subprocess.run(["git", "rev-list", "--count", f"{built}..{head}"], cwd=repo, capture_output=True,
                           text=True, timeout=10, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        n = ""
    behind = f"{n} commits behind HEAD" if n and n != "0" else f"built at {built[:8]}, HEAD is {head[:8]}"
    return f"Note: the graph is {behind}; run `code-intel build --incremental` for current answers."


def _emit_json(data: Any) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def _resolve_or_exit(adapter: Any, symbol: str, pick: int | None, as_json: bool) -> str:
    from code_intel.cli_graph.render import Out, render_candidates
    from code_intel.cli_graph.resolve import resolve

    res = resolve(adapter, symbol, pick=pick)
    if res.node_id:
        return res.node_id
    if as_json:
        _emit_json({"error": res.message, "candidates": res.candidates})
    elif res.candidates:
        render_candidates(Out(), res.message, res.candidates)
    else:
        click.echo(res.message, err=True)
    sys.exit(EXIT_AMBIGUOUS if res.candidates else 1)


def _common(f: Any) -> Any:
    f = click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph database path")(f)
    f = click.option("--repo", default=".", show_default=True, help="Repository root (for git and staleness)")(f)
    f = click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")(f)
    return f


def _note(db: str, repo: str, as_json: bool) -> None:
    if not as_json:
        note = staleness_note(db, repo)
        if note:
            click.echo(note, err=True)


@click.command()
@click.argument("symbol")
@click.option("--depth", type=int, default=None, help="Dependency hops to follow (default: all)")
@click.option("--limit", default=20, show_default=True, help="Rows shown per tier")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@_common
def impact(symbol: str, depth: int | None, limit: int, pick: int | None, db: str, repo: str, as_json: bool) -> None:
    """What breaks if SYMBOL changes: dependents by tier, what it calls, tests that reach it.

    SYMBOL: a name, Class.method, file:line, a file path or a node id.
    """
    from code_intel.cli_graph.queries import impact_data
    from code_intel.cli_graph.render import Out, render_impact

    adapter = open_graph(db)
    node_id = _resolve_or_exit(adapter, symbol, pick, as_json)
    data = impact_data(adapter, node_id, depth=depth)
    if as_json:
        _emit_json(data)
        return
    _note(db, repo, as_json)
    render_impact(Out(), data, limit)


@click.command()
@click.argument("symbol")
@click.option("--limit", default=50, show_default=True, help="Rows shown")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@_common
def callers(symbol: str, limit: int, pick: int | None, db: str, repo: str, as_json: bool) -> None:
    """Direct callers of SYMBOL, then who only refers to it (passes it on, extends, imports or type-references it)."""
    from code_intel.cli_graph.queries import callers_data
    from code_intel.cli_graph.render import Out, render_callers

    adapter = open_graph(db)
    node_id = _resolve_or_exit(adapter, symbol, pick, as_json)
    data = callers_data(adapter, node_id)
    if as_json:
        _emit_json(data)
        return
    _note(db, repo, as_json)
    render_callers(Out(), data, limit)


@click.command()
@click.argument("name")
@click.option("--limit", default=25, show_default=True, help="Rows shown")
@_common
def where(name: str, limit: int, db: str, repo: str, as_json: bool) -> None:
    """Where NAME is defined: every definition, with callers and dead-code status."""
    from code_intel.cli_graph.queries import where_data
    from code_intel.cli_graph.render import Out, render_where

    adapter = open_graph(db)
    data = where_data(adapter, name, limit=limit)
    if as_json:
        _emit_json(data)
        return
    _note(db, repo, as_json)
    render_where(Out(), data)
    if not data["definitions"]:
        sys.exit(1)


@click.command()
@click.argument("path", required=False)
@click.option("--possibly", is_flag=True, default=False, help="Also list possibly-dead (suspected) symbols")
@click.option("--tests", "include_tests", is_flag=True, default=False, help="Include symbols in test files")
@click.option("--limit", default=50, show_default=True, help="Rows shown per tier")
@click.option("--language", default=None, help="Only this language (python, typescript, javascript, go, rust, java, c, cpp)")
@click.option("--kind", default=None, type=click.Choice(["function", "method", "class", "constant", "import"]),
              help="Only this kind of symbol")
@_common
def dead(path: str | None, possibly: bool, include_tests: bool, limit: int, language: str | None, kind: str | None,
         db: str, repo: str, as_json: bool) -> None:
    """Unreachable code, optionally under PATH (a file or folder prefix), with the evidence for each verdict."""
    from code_intel.cli_graph.queries import dead_data
    from code_intel.cli_graph.render import Out, render_dead
    from code_intel.mcp.tools.dead_code import BadArgument

    adapter = open_graph(db)
    try:
        data = dead_data(adapter, path.rstrip("/") if path and path.endswith("/") and len(path) > 1 else path,
                         include_tests=include_tests, language=language, kind=kind)
    except BadArgument as exc:
        raise click.BadParameter(str(exc), param_hint="--language") from exc
    if as_json:
        _emit_json(data)
        return
    _note(db, repo, as_json)
    render_dead(Out(), data, limit, show_possibly=possibly)


@click.command("diff-impact")
@click.argument("spec", required=False)
@click.option("--depth", default=3, show_default=True, help="Dependency hops to follow")
@click.option("--limit", default=15, show_default=True, help="Rows shown per section")
@_common
def diff_impact(spec: str | None, depth: int, limit: int, db: str, repo: str, as_json: bool) -> None:
    """Blast radius of a diff: changed symbols, dependents by tier, callers outside the diff, tests to run.

    SPEC: A..B, A...B (merge base, as a pull request shows it), one ref (working tree against it), or nothing
    (working tree against HEAD). Build the graph at the diff's new side.
    """
    from code_intel.cli_graph.render import Out, render_report
    from code_intel.pr.diff import DiffError
    from code_intel.pr.report import build_report

    adapter = open_graph(db)
    try:
        report = build_report(adapter, repo, spec, depth=depth)
    except DiffError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if as_json:
        _emit_json(report)
        return
    _note(db, repo, as_json)
    render_report(Out(), report, limit)


COMMANDS = (impact, callers, where, dead, diff_impact)


def register(group: click.Group) -> None:
    """Add the human graph commands, plus ``pr`` and ``prepush`` (code_intel/pr), to the top-level CLI group."""
    from code_intel.pr.commands import COMMANDS as REVIEW_COMMANDS

    for cmd in (*COMMANDS, *REVIEW_COMMANDS):
        if cmd.name not in group.commands:
            group.add_command(cmd)
