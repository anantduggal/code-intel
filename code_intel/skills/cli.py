"""CLI for the agent skill pack: ``code-intel sites`` and the ``--skills`` option of ``code-intel setup``.

``code_intel/commands.py`` names both. ``--skills`` is attached to the existing ``setup`` command (the way ``--review``
is), so ``setup`` itself does not know about the pack.
"""

from __future__ import annotations

import functools
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click

from code_intel.agent.setup_cli import WRITTEN
from code_intel.freshness.ask import from_the_code_as_it_is


@click.command("sites")
@click.argument("symbol")
@click.option("--alias", "aliases", multiple=True, help="Also search this name (an import alias, a re-export); repeatable")
@click.option("--tests", "include_tests", is_flag=True, default=False, help="List hits in test files too")
@click.option("--limit", default=40, show_default=True, help="Lines shown per section; of prose 8, unless more than 40 are asked for")
@click.option("--pick", type=int, default=None, help="Choose candidate N when the name is ambiguous")
@click.option("--db", default=".code-intel/graph.db", show_default=True, help="Graph database path")
@click.option("--repo", default=".", show_default=True, help="Repository root to search")
@click.option(
    "--name",
    "name_only",
    is_flag=True,
    default=False,
    help="SYMBOL is a plain word, not a graph symbol (a flag key, a config key, a name in another language)",
)
@click.option(
    "--beside", is_flag=True, default=False, help="Only the lines in settings, scripts and pages, every one, whatever they mean by the word"
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
@from_the_code_as_it_is
def sites(
    symbol: str,
    aliases: tuple[str, ...],
    include_tests: bool,
    limit: int,
    pick: int | None,
    db: str,
    repo: str,
    name_only: bool,
    beside: bool,
    as_json: bool,
) -> None:
    """Every use of SYMBOL: the graph's call edges joined with a word search of the source, every hit classified.

    Calls the graph resolves to SYMBOL, calls it resolves to another symbol of the same name, calls it cannot resolve
    (read those), imports, definitions, other references, strings and comments, files the graph does not index, and
    graph calls with no text match. Use it for "who calls X", before renaming or removing X, and before changing X's
    signature. SYMBOL: a name, Class.method, path:line (the def holding that line) or a node id.
    """
    from code_intel.cli_graph.commands import _emit_json, _resolve_or_exit, open_graph
    from code_intel.skills.report import render
    from code_intel.skills.sites import Mounts, find_sites
    from pipeline.doc_paths import is_docs

    adapter = open_graph(db)
    node_id = f"name:{symbol}" if name_only else _resolve_or_exit(adapter, symbol, pick, as_json)
    root = Path(repo).resolve()
    result = find_sites(adapter, node_id, root, aliases=list(aliases), mounts=Mounts.of(Path(db), root))
    if beside:
        lines = sorted({(m.path, m.line, m.text.strip()[:200]) for m in result.beside if not is_docs(m.path)})
        if as_json:
            _emit_json([dict(zip(("path", "line", "text"), one, strict=True)) for one in lines])
        else:
            click.echo(
                "\n".join(f"{path}:{line} | {text}" for path, line, text in lines) or f"No line there has the word {result.target.name!r}."
            )
        return
    if as_json:
        _emit_json(result.as_dict())
        return
    click.echo(render(result, include_tests=include_tests, limit=limit), nl=False)


@click.command("skill")
@click.argument("name", required=False)
def skill(name: str | None) -> None:
    """The procedure NAME for a code question, for an agent to follow; without NAME, which there are. The skill files in a project only
    name this command, so they need no renewal after an upgrade."""
    from code_intel.skills.install import PREFIX, pack, procedure

    shipped = {each.name.removeprefix(PREFIX): each for each in pack()}
    if name is None:
        for short, each in shipped.items():
            click.echo(f"{short}: {each.description}")
        return
    found = shipped.get(name.removeprefix(PREFIX))
    if found is None:
        raise click.BadParameter(f"{name!r} is none of {', '.join(shipped)}.", param_hint="NAME")
    click.echo(procedure(found), nl=False)


def add_skills_option(setup: click.Command) -> None:
    """Wrap ``setup``'s callback: with ``--skills``, run setup unchanged, then install the pack."""
    inner = setup.callback
    assert inner is not None, "the setup command has a callback"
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

    repo, dry = Path(options["repo"]).resolve(), bool(options["dry_run"])
    changes = install_skills(repo, str(options["agents"]).split(","), dry_run=dry, remove=bool(options["remove"]))
    click.get_current_context().meta[WRITTEN].update(ch.path for ch in changes if ch.action != "unchanged")
    for ch in changes:
        click.echo(("[dry-run] " if dry else "") + ch.line(repo.resolve()))
    return any(ch.action == "refused" for ch in changes)
