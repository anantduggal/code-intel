"""Human CLI on the graph: ``impact``, ``callers``, ``where``, ``explain``, ``dead``, ``diff-impact``.

Each command opens the graph read-only, answers from the same cores as the MCP tools, and prints rich tables
(or ``--json``). Symbols can be named the way a person would: ``add_item``, ``Cart.add_item``,
``shop/cart.py:42``, a file path, or a full node id. An ambiguous name lists its candidates (exit 2);
``--pick N`` chooses one.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import click
from click.core import ParameterSource

from code_intel.freshness.ask import from_the_code_as_it_is
from code_intel.repo_top import CODE, CODE_OR_FOLDER, how_to_build

_DEFAULT_DB = ".code-intel/graph.db"
EXIT_AMBIGUOUS = 2


def open_graph(db: str) -> Any:
    from code_intel.db import GraphStore
    from code_intel.freshness.revisions import resolve_graph

    db_path = resolve_graph(db)  # the published revision (or the legacy layout)
    if not db_path.exists():
        click.echo(f"Error: no graph at '{db}'. Run `{how_to_build(db)}` first (or pass --db).", err=True)
        sys.exit(1)
    adapter = GraphStore(db_path)
    adapter.init_db(read_only=True)
    return adapter


def _files_of(db: str, repo: str) -> Any:
    """The files that the graph was built from, as the server reads them. ``repo`` is where they are now if the user says so: the folder in
    which a question is typed can be another project."""
    from code_intel.freshness.options import project_of
    from code_intel.freshness.revisions import graph_dir
    from code_intel.mcp.code import Source
    from search.text_repr import load_source_roots

    given = click.get_current_context().get_parameter_source("repo") is not ParameterSource.DEFAULT
    index = graph_dir(db)
    return Source(load_source_roots(index, project_of(db, repo if given else None)), index)


def _emit_json(data: Any) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def _say_once(note: str) -> None:
    """On stderr. A question that met a damaged graph is asked again, and would say it again."""
    said = click.get_current_context().meta.setdefault(f"{__name__}.said", set())
    if note not in said:
        said.add(note)
        click.echo(note, err=True)


def _resolve_or_exit(adapter: Any, symbol: str, pick: int | None, as_json: bool) -> str:
    """The one symbol that a command is about."""
    res = _resolved_or_exit(adapter, symbol, pick, as_json)
    if res.message:
        _say_once(res.message.rstrip())
    return res.node_id


def _with_its_field(adapter: Any, symbol: str, pick: int | None, as_json: bool) -> tuple[list[str], list[str]]:
    """The symbol, in Rust in each version that its file has of it, and the fields that the name means as well: `Price.rate` beside the
    method of that name."""
    from code_intel.mcp.resolve import are_versions, fields_beside

    res = _resolved_or_exit(adapter, symbol, pick, as_json, each_version=True)
    if res.node_id is None:
        versions = [each["id"] for each in sorted(res.candidates, key=lambda each: each["start_line"] or 0)]
        fields = [] if res.how == "field" else fields_beside(symbol.strip().strip("`"), adapter)
        assert are_versions(versions)
        return versions, fields
    if res.message and not res.beside:
        _say_once(res.message.rstrip())
    return [res.node_id], res.beside


def _resolved_or_exit(adapter: Any, symbol: str, pick: int | None, as_json: bool, each_version: bool = False) -> Any:
    """``each_version``: who asks takes all versions of one definition, and does not have to be told to choose."""
    from code_intel.cli_graph.render import Out, render_candidates
    from code_intel.cli_graph.resolve import resolve
    from code_intel.mcp.resolve import are_versions

    res = resolve(adapter, symbol, pick=pick)
    if res.node_id or (each_version and pick is None and are_versions([each["id"] or "" for each in res.candidates])):
        return res
    if as_json:
        _emit_json({"error": res.message, "candidates": res.candidates})
    elif res.candidates:
        render_candidates(Out(), res.message, res.candidates)
    else:
        click.echo(res.message, err=True)
    sys.exit(EXIT_AMBIGUOUS if res.candidates else 1)


def _beside(versions: list[Any], fields: list[Any]) -> dict[str, list[Any]]:
    """What the answer in JSON has beside the first symbol: its other versions, and the fields of its name."""
    return ({"versions": versions} if versions else {}) | ({"fields": fields} if fields else {})


def _say_versions(out: Any, symbol: str, ids: list[str]) -> None:
    if len(ids) > 1:
        out.line(f"`{symbol}` has {len(ids)} versions in its file, each under a heading of its own.")


def _common(f: Any) -> Any:
    f = from_the_code_as_it_is(f)
    f = click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph database path")(f)
    f = click.option("--repo", default=".", show_default=True, help="Repository root (for git)")(f)
    f = click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")(f)
    return f


@click.command()
@click.argument("symbol", type=CODE)
@click.option("--depth", type=int, default=None, help="Dependency hops to follow (default: all)")
@click.option("--limit", default=20, show_default=True, help="Rows shown per tier")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@_common
def impact(symbol: str, depth: int | None, limit: int, pick: int | None, db: str, repo: str, as_json: bool) -> None:
    """What breaks if SYMBOL changes: dependents by tier, lines that may use it and that no link explains, what it calls, tests that reach it.

    SYMBOL: a name, Class.method, file:line, a file path or a node id.
    """
    from code_intel.cli_graph.queries import impact_data
    from code_intel.cli_graph.render import Out, render_impact

    adapter = open_graph(db)
    ids, beside = _with_its_field(adapter, symbol, pick, as_json)
    source = _files_of(db, repo)
    (data, *versions), fields = ([impact_data(adapter, each, depth=depth, source=source) for each in some] for some in (ids, beside))
    if as_json:
        _emit_json(data | _beside(versions, fields))
        return
    out = Out()
    _say_versions(out, symbol, ids)
    for each in (data, *versions, *fields):
        render_impact(out, each, limit)


@click.command()
@click.argument("symbol", type=CODE)
@click.option("--limit", default=50, show_default=True, help="Rows shown")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@_common
def callers(symbol: str, limit: int, pick: int | None, db: str, repo: str, as_json: bool) -> None:
    """Direct callers of SYMBOL, then who only refers to it (passes it on, extends, imports or type-references it), and every other line of
    the project's files that names it."""
    from code_intel.cli_graph.queries import callers_data
    from code_intel.cli_graph.render import Out, render_callers
    from code_intel.mcp.tools.callers import beside_the_users

    adapter = open_graph(db)
    ids, beside = _with_its_field(adapter, symbol, pick, as_json)
    (data, *versions), fields = ([callers_data(adapter, each) for each in some] for some in (ids, beside))
    users = [row for each in (data, *versions, *fields) for row in (*each["callers"], *each["references"], *each["own_uses"])]
    shown = {(row["file_path"], line) for row in users for line, *_ in row["called_at"]}
    shown.update(
        (each["symbol"]["file_path"], line)
        for each in (data, *versions, *fields)
        for line, *_ in each["calls_itself"]
    )
    data["lines_without_a_link"], data["inside_itself"], told = beside_the_users(ids, shown, adapter, _files_of(db, repo))
    if as_json:
        _emit_json(data | _beside(versions, fields))
        return
    out = Out()
    _say_versions(out, symbol, ids)
    for each in (data, *versions):
        render_callers(out, each, limit)
    out.line("\n".join(told).strip("\n"))
    for field in fields:
        render_callers(out, field, limit)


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
    render_where(Out(), data)
    if not data["definitions"]:
        sys.exit(1)


@click.command()
@click.argument("topic", nargs=-1, required=True)
@_common
def explain(topic: tuple[str, ...], db: str, repo: str, as_json: bool) -> None:
    """How TOPIC works, in your own words: the way through it, function by function, with the code."""
    from code_intel.freshness.revisions import graph_dir
    from code_intel.mcp.code import Source
    from code_intel.mcp.serving import serving_graph
    from code_intel.mcp.tools.explain import explain_topic, not_here
    from pipeline.fingerprint import resolve_repo_root
    from search.build import load_source_roots
    from search.engine import load_search_engine

    words, adapter = " ".join(topic), open_graph(db)
    files, root = graph_dir(adapter.path), resolve_repo_root(db)
    engine = load_search_engine(files, root)
    graph, source = serving_graph(adapter), Source(load_source_roots(files, root), files)
    told = explain_topic(words, engine, graph, source)
    answer = told or not_here(words, engine, graph, source)
    if as_json:
        _emit_json({"topic": words, "answer": told, "error": None if told else answer})
    else:
        click.echo(answer, err=told is None)
    if told is None:
        sys.exit(1)


@click.command()
@click.argument("path", required=False, type=CODE_OR_FOLDER)
@click.option("--possibly", is_flag=True, default=False, help="Also list possibly-dead (suspected) symbols")
@click.option("--tests", "include_tests", is_flag=True, default=False, help="Include symbols in test files")
@click.option("--limit", default=50, show_default=True, help="Rows shown per tier")
@click.option("--language", default=None, help="Only this language (python, typescript, javascript, go, rust, java, c, cpp)")
@click.option("--kind", default=None, type=click.Choice(["function", "method", "class", "constant", "component", "hook", "import"]),
              help="Only this kind of symbol")
@_common
def dead(path: str | None, possibly: bool, include_tests: bool, limit: int, language: str | None, kind: str | None,
         db: str, repo: str, as_json: bool) -> None:
    """Unreachable code, optionally under PATH (a file or folder prefix), with the evidence for each verdict."""
    from code_intel.cli_graph.queries import dead_data
    from code_intel.cli_graph.render import Out, render_dead
    from code_intel.mcp.tools.dead_code import BadArgument, NothingThere

    adapter = open_graph(db)
    try:
        data = dead_data(adapter, path.rstrip("/") if path and path.endswith("/") and len(path) > 1 else path,
                         include_tests=include_tests, language=language, kind=kind)
    except BadArgument as exc:
        raise click.BadParameter(str(exc), param_hint="--language") from exc
    except NothingThere as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if as_json:
        _emit_json(data)
        return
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
    render_report(Out(), report, limit)
