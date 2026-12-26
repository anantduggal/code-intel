"""The ``code-intel`` command: which commands there are, and where each lives.

A command's module is imported when the command is looked up, so ``code-intel callers`` does not wait for the libraries of
``build``, ``serve`` and ``review`` (a third of a second). Import nothing here that a small question does not need.
``--help`` lists the commands from this table alone.
"""

from __future__ import annotations

import gc
import pkgutil
from collections.abc import Callable, Iterable, Iterator, MutableMapping
from dataclasses import dataclass
from functools import wraps
from typing import Any

import click

from code_intel.git_settings import for_reading
from code_intel.repo_top import ANY_GRAPH, as_meant


@dataclass(frozen=True)
class _Row:
    name: str
    at: str  # "module:command"
    summary: str  # the first sentence of the command's help, up to where click ends it
    options: tuple[str, ...] = ()  # "module:function": another feature's option on this command, added in this order
    any_graph: bool = False  # it does not answer from the graph: another repository's in its place is no obstacle


_ROWS = (
    _Row(
        "backfill-features",
        "code_intel.synthesis.commands:backfill_features",
        "Rebuild Pinecone + JSON index + _index.md from existing markdown files.",
    ),
    _Row(
        "build",
        "code_intel.cli:build",
        "Build the code graph of a repository into .code-intel/ (or --db): parse, resolve, analyse, index.",
        ("code_intel.scip.cli:add_scip_option",),
        any_graph=True,
    ),
    _Row(
        "callers",
        "code_intel.cli_graph.commands:callers",
        "Direct callers of SYMBOL, then who only refers to it (passes it on, extends, imports or type-references it), and every other line of the project's files that names it.",
    ),
    _Row(
        "changes",
        "code_intel.advanced.cli:changes_cmd",
        "What changed in and around TARGET (a symbol, a file, a folder; none: the repo) since --since?",
    ),
    _Row("check", "code_intel.cli:check", "Check graph invariants; exit 1 on any violation."),
    _Row(
        "companions",
        "code_intel.companions.cli:companions",
        "Suggest files to check alongside staged changes or named repo-relative PATHS.",
    ),
    _Row(
        "dead",
        "code_intel.cli_graph.commands:dead",
        "Unreachable code, optionally under PATH (a file or folder prefix), with the evidence for each verdict.",
    ),
    _Row(
        "diff-impact",
        "code_intel.cli_graph.commands:diff_impact",
        "Blast radius of a diff: changed symbols, dependents by tier, callers outside the diff, tests to run.",
    ),
    _Row("docs", "code_intel.cli:docs", "Write Markdown docs for the indexed repo: one page per module plus an index."),
    _Row(
        "explain",
        "code_intel.cli_graph.commands:explain",
        "How TOPIC works, in your own words: the way through it, function by function, with the code.",
    ),
    _Row(
        "explore",
        "code_intel.explorer.command:explore",
        "Open the graph explorer: serve the graph on localhost and open /explorer/ in a browser.",
    ),
    _Row(
        "impact",
        "code_intel.cli_graph.commands:impact",
        "What breaks if SYMBOL changes: dependents by tier, lines that may use it and that no link explains, what it calls, tests that reach it.",
    ),
    _Row(
        "languages",
        "code_intel.cli:languages",
        "List the language plug-ins: id, extensions, maturity, whether the grammar is installed, where it comes from.",
    ),
    _Row("models", "code_intel.cli_embed:models", "Local embedding models for semantic search (no API key; needs fastembed)."),
    _Row(
        "overview",
        "code_intel.advanced.cli:overview_cmd",
        "What is TARGET? The shape of a folder, a file or a community (its id or name); with no TARGET, the repo.",
    ),
    _Row("pack", "code_intel.contextpack.cli:pack", "Give an agent a compact map of non-test callers of SYMBOL."),
    _Row("plan", "code_intel.contextpack.cli:plan", "Propose a fix order for ISSUE with functions, callers, tests and local history."),
    _Row(
        "pr",
        "code_intel.pr.commands:pr",
        "The pull-request report: changed symbols, blast radius, callers outside the diff, dead code, hubs, tests.",
    ),
    # `prepush`, not `review`: `code-intel review` is the code-review engine's command (ranked findings for a diff).
    # This is the pull-request comment's report, read locally before pushing; one name per job keeps both discoverable.
    _Row(
        "prepush",
        "code_intel.pr.commands:prepush",
        "Before you push: this branch against main, as the pull-request comment will show it.",
    ),
    _Row(
        "review",
        "code_intel.review.cli:review_command",
        "Review a change: a model reads it over code-intel's facts (callers and callees to depth 2, the tests that reach it, "
        "the graph checks), and every issue it raises is checked against the graph.",
    ),
    _Row(
        "review-blast",
        "code_intel.review.cli:review_blast_command",
        "Print the stored findings with each one's blast radius added (``blast``: the callers, entry points, tests and data "
        "paths its changed symbol reaches), from the change's graphs and with no model.",
    ),
    _Row(
        "review-context",
        "code_intel.review.cli:review_context_command",
        "Every flag code-intel raises about a change, each with its proof and the code behind it (in the change and outside it), "
        "ranked within a token budget, in one call and with no model: what a model reviewing the change reads first.",
    ),
    _Row(
        "review-findings",
        "code_intel.review.cli:review_findings_command",
        "code-intel's own review findings for a change, numbered F1, F2, ...",
    ),
    _Row(
        "serve",
        "code_intel.explorer.command:serve",
        "Start the MCP server over HTTP (JSON-RPC transport), on localhost unless --host says otherwise.",
    ),
    _Row(
        "rules", "code_intel.agent.setup_cli:rules_command", "Which code-intel tool answers which question, for an agent.", any_graph=True
    ),
    _Row(
        "setup",
        "code_intel.agent.setup_cli:setup",
        "Connect this repository's graph to coding agents: register the MCP server and point their rules to it.",
        ("code_intel.review.cli:add_review_option", "code_intel.skills.cli:add_skills_option"),
        any_graph=True,
    ),
    _Row(
        "sites",
        "code_intel.skills.cli:sites",
        "Every use of SYMBOL: the graph's call edges joined with a word search of the source, every hit classified.",
    ),
    _Row(
        "skill",
        "code_intel.skills.cli:skill",
        "The procedure NAME for a code question, for an agent to follow; without NAME, which there are.",
        any_graph=True,
    ),
    _Row(
        "span",
        "code_intel.advanced.cli:span_cmd",
        "Which code emits trace span NAME? The symbol that creates it, its callers and the tests that reach it.",
    ),
    _Row(
        "status",
        "code_intel.freshness.commands:status",
        "Show how fresh the graph is: revision vs HEAD, lag, build activity, update times.",
    ),
    _Row(
        "synthesize",
        "code_intel.synthesis.commands:synthesize",
        "Generate feature documentation from a PR, commit range, or recent changes.",
    ),
    _Row(
        "tests-for",
        "code_intel.advanced.cli:tests_for_cmd",
        "Which tests exercise TARGET (a symbol, file or node id), or the code a diff changes (--diff RANGE)?",
    ),
    _Row(
        "trace",
        "code_intel.advanced.cli:trace_cmd",
        "How does SOURCE reach TARGET? Call paths between two symbols, shortest first, with path:line per hop.",
    ),
    _Row("where", "code_intel.cli_graph.commands:where", "Where NAME is defined: every definition, with callers and dead-code status."),
    _Row(
        "why",
        "code_intel.advanced.cli:why_cmd",
        "Why is SYMBOL the way it is? The commits, PRs, issues and stated reasons behind its current lines.",
    ),
)


class _Commands(MutableMapping[str, click.Command]):
    """The commands by name. One is imported when it is asked for, the names are known before."""

    def __init__(self, rows: Iterable[_Row]) -> None:
        self._rows = {row.name: row for row in rows}
        self._commands: dict[str, click.Command] = {}

    def __getitem__(self, name: str) -> click.Command:
        if name not in self._commands:
            row = self._rows[name]
            command: click.Command = pkgutil.resolve_name(row.at)
            for option in row.options:
                pkgutil.resolve_name(option)(command)
            if command.callback is not None:
                command.callback = _called_as_meant(command.callback)
            self._commands[name] = command
        return self._commands[name]

    def __setitem__(self, name: str, command: click.Command) -> None:
        self._commands[name] = command

    def __delitem__(self, name: str) -> None:
        self[name]  # KeyError when there is none, as for any mapping
        self._rows.pop(name, None)
        del self._commands[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._rows | self._commands)

    def __len__(self) -> int:
        return len(self._rows | self._commands)


class _Group(click.Group):
    is_the_program = False

    def __call__(self, *args: Any, **given: Any) -> Any:
        """The program: the process ends with it. A host or a test, which goes on, calls :meth:`main`. At its end Python looks for objects that
        hold each other, all over what a command has loaded, though the memory goes with the process: they are set aside, so that it does not."""
        self.is_the_program = True
        try:
            return super().__call__(*args, **given)
        finally:
            self.is_the_program = False
            gc.freeze()

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """The list in ``--help``, as click writes it, from the summaries: no command is imported for it."""
        click.Group(commands=[click.Command(row.name, help=row.summary) for row in _ROWS]).format_commands(ctx, formatter)

    def resolve_command(self, ctx: click.Context, args: list[str]) -> tuple[str | None, click.Command | None, list[str]]:
        name, command, rest = super().resolve_command(ctx, args)
        ctx.meta[ANY_GRAPH] = any(row.name == name and row.any_graph for row in _ROWS)
        return name, command, rest


def ends_with(ctx: click.Context) -> bool:
    """Whether the process ends with this command: the program was started for it, and nobody calls it from a process that goes on."""
    return ctx.parent is not None and getattr(ctx.find_root().command, "is_the_program", False)


def _called_as_meant(run: Callable[..., object]) -> Callable[..., object]:
    """*run*, the function of a command, with what is typed as it is meant where one stands (:func:`code_intel.repo_top.as_meant`)."""

    @wraps(run)
    def called(*args: object, **given: object) -> object:
        return run(*args, **given | as_meant(click.get_current_context()))

    return called


@click.group(cls=_Group, commands=_Commands(_ROWS))
@click.pass_context
def cli(ctx: click.Context) -> None:
    """Code Intelligence CLI."""
    ctx.with_resource(for_reading())
