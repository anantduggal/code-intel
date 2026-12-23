"""CLI for the agent skill pack: ``code-intel sites`` and the ``--skills`` option of ``code-intel setup``.

Registered by one call at the end of code_intel/cli.py, so this feature's code stays here. ``--skills`` is attached to
the existing ``setup`` command (the way ``--review`` is), so ``setup`` itself does not know about the pack.
"""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import click


@click.command("sites")
@click.argument("symbol")
@click.option("--alias", "aliases", multiple=True, help="Also search this name (an import alias, a re-export); repeatable")
@click.option("--tests", "include_tests", is_flag=True, default=False, help="List hits in test files too")
@click.option("--limit", default=40, show_default=True, help="Lines shown per section")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Graph database path")
@click.option("--repo", default=".", show_default=True, help="Repository root to search; with --db, by default the one the build recorded")
@click.option(
    "--name",
    "name_only",
    is_flag=True,
    default=False,
    help="SYMBOL is a plain word, not a graph symbol (a flag key, a config key, a name in another language)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def sites(
    symbol: str,
    aliases: tuple[str, ...],
    include_tests: bool,
    limit: int,
    pick: int | None,
    db: str,
    repo: str,
    name_only: bool,
    as_json: bool,
) -> None:
    """Every use of SYMBOL: the graph's call edges joined with a word search of the source, every hit classified.

    Calls the graph resolves to SYMBOL, calls it resolves to another symbol of the same name, calls it cannot resolve
    (read those), imports, definitions, other references, strings and comments, files the graph does not index, and
    graph calls with no text match. Use it for "who calls X", before renaming or removing X, and before changing X's
    signature. SYMBOL: a name, Class.method, path:line (the def holding that line) or a node id.
    """
    from code_intel.cli_graph.commands import _emit_json, _note, _resolve_or_exit, _source_root, _with_note, open_graph
    from code_intel.skills.report import render
    from code_intel.skills.sites import Mounts, find_sites

    adapter, repo = open_graph(db), _source_root(db, repo)
    node_id = f"name:{symbol}" if name_only else _resolve_or_exit(adapter, symbol, pick, as_json, db, repo)
    root = Path(repo).resolve()
    result = find_sites(adapter, node_id, root, aliases=list(aliases), mounts=Mounts.of(Path(db), root))
    if as_json:
        _emit_json(_with_note(result.as_dict(), db, repo))
        return
    _note(db, repo)
    click.echo(render(result, include_tests=include_tests, limit=limit), nl=False)


def register(cli: click.Group) -> None:
    """Add ``code-intel sites`` to the main CLI, and ``--skills`` to ``code-intel setup``."""
    if "sites" not in cli.commands:
        cli.add_command(sites)
    setup = cli.commands.get("setup")
    if setup is not None and setup.callback is not None and not any(p.name == "skills" for p in setup.params):
        _add_skills_option(setup, setup.callback)


def _add_skills_option(setup: click.Command, inner: Callable[..., Any]) -> None:
    """Wrap ``setup``'s callback: with ``--skills``, run setup unchanged, then install the pack."""
    setup.params.append(
        click.Option(
            ["--skills"],
            is_flag=True,
            default=False,
            help="Also install the code-intel skill pack (call sites, impact, change, safe delete, why) and its "
            "always-loaded index: .claude/skills + CLAUDE.md for Claude Code, .agents/skills + AGENTS.md for Codex, "
            "Cursor and others",
        )
    )

    @functools.wraps(inner)
    def callback(*args: Any, skills: bool = False, **kwargs: Any) -> Any:
        """``setup`` as before; with ``--skills``, then the pack and its index. ``setup`` checks the agent names
        first, so a typo writes nothing. Exit 1 if setup or the pack refused a file, after both ran."""
        if not skills:
            return inner(*args, **kwargs)
        setup_refused = False
        try:
            inner(*args, **kwargs)
        except SystemExit as stop:  # setup exits 1 after refusing one of its own files; the pack still goes in
            if stop.code != 1:
                raise
            setup_refused = True
        if _install_pack(kwargs) or setup_refused:
            sys.exit(1)
        return None

    setup.callback = callback


def _install_pack(options: Mapping[str, Any]) -> bool:
    """Install (or remove) the pack as ``setup``'s options say, print one line per file; True if a file was refused."""
    from code_intel.skills.install import install_skills

    repo, dry = Path(options["repo"]), bool(options["dry_run"])
    changes = install_skills(repo, str(options["agents"]).split(","), dry_run=dry, remove=bool(options["remove"]))
    for ch in changes:
        click.echo(("[dry-run] " if dry else "") + ch.line(repo.resolve()))
    return any(ch.action == "refused" for ch in changes)
