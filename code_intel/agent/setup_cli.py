"""The ``code-intel setup`` command. ``code_intel/commands.py`` names it, and the features that add an option to it."""

from __future__ import annotations

import functools
import sys
from pathlib import Path

import click

from code_intel.repo_top import how_to_build

WRITTEN = "code_intel.setup.written"  # in the command's context: the files that it has named, also by the options of other modules
DEFAULT_DB_PATH = ".code-intel/graph.db"  # the same default as `code-intel build`


@click.command()
@click.option(
    "--repo",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Repository to set up (the agents start the server here)",
)
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Graph the server serves (from `code-intel build`)")
@click.option("--agents", default="claude,codex,cursor", show_default=True, help="Comma list from claude, codex, cursor")
@click.option("--python", "python_exe", default=None, help="Interpreter that runs the server (default: this one)")
@click.option("--dry-run", is_flag=True, default=False, help="Show what would change; write nothing")
@click.option("--remove", is_flag=True, default=False, help="Take the server entries and the rules blocks out again")
@click.option("--show-rules", is_flag=True, default=False, help="Also print the block that points to the server")
@click.option(
    "--grep-hook",
    is_flag=True,
    default=False,
    help="Claude Code: annotate every Grep result with the graph (enclosing symbol, resolved callee, callers)",
)
@click.option("--no-mcp", is_flag=True, default=False, help="Leave MCP registrations and rules alone (with --grep-hook)")
@click.option(
    "--tools",
    default=None,
    help="Tools the server serves, written into its registration as CODE_INTEL_TOOLS: core, all, a group "
    "(advanced) or tool names, comma separated (default: the server's own, core; with --review: all)",
)
def setup(
    repo: Path,
    db: str,
    agents: str,
    python_exe: str | None,
    dry_run: bool,
    remove: bool,
    show_rules: bool,
    grep_hook: bool,
    no_mcp: bool,
    tools: str | None,
) -> None:
    """Connect this repository's graph to coding agents: register the MCP server and point their rules to it.

    Claude Code: .mcp.json + a managed block in CLAUDE.md. Codex: .codex/config.toml (trusted projects) + AGENTS.md.
    Cursor: .cursor/mcp.json + .cursor/rules/code-intel.mdc. Idempotent; only the managed parts are ever rewritten.
    --grep-hook (opt-in): a Claude Code PostToolUse hook in .claude/settings.local.json that adds the graph's view of
    each Grep hit (stdlib only, ~3 ms of work per Grep plus interpreter start).
    """
    from code_intel.agent.setup import run_setup
    from code_intel.freshness.revisions import resolve_graph

    try:
        changes, block = run_setup(
            repo,
            db,
            agents.split(","),
            python=python_exe,
            dry_run=dry_run,
            remove=remove,
            grep_hook=grep_hook,
            no_mcp=no_mcp,
            tools=tools,
        )
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    root = repo.resolve()
    refused = any(ch.action == "refused" for ch in changes)
    context = click.get_current_context()
    written = context.meta[WRITTEN] = {change.path for change in changes if change.action != "unchanged"}
    if root != Path.cwd():
        click.echo(f"In {root}:")
    for ch in changes:
        click.echo(("[dry-run] " if dry_run else "") + ch.line(root))
    db_path = Path(db) if Path(db).is_absolute() else root / db
    there = resolve_graph(db_path).exists()  # <state>/graph.db is graphs/<CURRENT rev>/graph.db
    if not remove and not there:
        click.echo(f"note: no graph at {db_path} yet; build it with: {how_to_build(db_path, root)}")
    if there and not dry_run:  # when all is written, by the options that other modules add, too
        context.call_on_close(functools.partial(_take_in, db_path, root))
    if not remove and not no_mcp:  # before that, as the last one said is the first one done
        context.call_on_close(functools.partial(_renew, root, dry_run, written))
    if show_rules and block:
        click.echo("\n" + block, nl=False)
    if refused:
        sys.exit(1)


@click.command("rules")
@click.option(
    "--tools", default=None, help="Tools the server serves, as `code-intel setup --tools` has them (default: CODE_INTEL_TOOLS, else core)"
)
def rules_command(tools: str | None) -> None:
    """Which code-intel tool answers which question, for an agent. The server's instructions say the same."""
    from code_intel.agent.rules import rules
    from code_intel.mcp.surface import ENV_VAR, enabled_tools

    click.echo(rules(enabled_tools({ENV_VAR: tools} if tools else None)), nl=False)


def _renew(root: Path, dry_run: bool, written: set[Path]) -> None:
    """What an earlier setup wrote for other agents, or with ``--skills``."""
    from code_intel.agent.setup import renew

    for change in renew(root, dry_run):
        if change.path not in written or change.action == "left":
            click.echo(("[dry-run] " if dry_run else "") + change.line(root))


def _take_in(db: Path, root: Path) -> None:
    """The graph has read AGENTS.md. Without this each answer says from now on that the file changed since."""
    from code_intel.freshness.ask import UpdateFailed, bring_in

    try:
        bring_in(db, root, click.echo)
    except UpdateFailed as exc:
        click.echo(f"note: the graph has not taken in what was written here; `code-intel build --incremental` does it.\n{exc}", err=True)
