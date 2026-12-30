"""``code-intel review [RANGE]``: review a change with the code graph."""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import click
from click.utils import PacifyFlushWrapper

from code_intel.qa.rules import check_rule_requirements
from code_intel.review.engine import _merge
from code_intel.review.model import ISSUES_SCHEMA, SEVERITIES, Report
from code_intel.review.scratch import stop_is_heard
from code_intel.review.severity import SEVERITIES as HOW_BAD
from code_intel.review.severity import UNGRADED

if TYPE_CHECKING:
    from code_intel.intent.pull_requests import PullRequest
    from code_intel.review.around import Unanswered
    from code_intel.review.context_sections import Section
    from code_intel.review.issues import Answer, Issue
    from code_intel.review.llm import Drafts, Form, Lines
    from code_intel.review.price import Use
    from code_intel.review.pull_request import PushedChange
    from code_intel.review.router import Plan

_RANGE_HELP = """RANGE: A..B (B against A), A...B (B against its merge base with A: what a PR shows), A (the working
tree against A), or nothing: all that a pull request of this branch would hold, its commits and the uncommitted work
(HEAD: the uncommitted work alone)."""


#: What cuts, orders or prints what the graph says.
_WORKS_ON_THE_GRAPH = {"min_severity", "max_findings", "flags_last", "rules_off", "with_context"}
#: What may be said beside ``--backend codex`` and leaves the review to the agent that searches the graph: it names the change, the model or a file, or it cuts, orders or
#: prints. Any other option asks for what the agent does not do.
_KEEPS_THE_AGENT = {
    "range_spec", "target", "number", "repo", "fmt", "out_path", "verbose", "cache", "backend", "review_model", "max_issues", "draws", "checker",
    "description", "no_description", "quick", "speed", "refresh_review", "decider", *_WORKS_ON_THE_GRAPH,
}


#: How Codex is asked when nothing needs the graph. This line decides what a user gets who asks for nothing more.
ALONE: tuple[Form, int, Lines] = ("places", 1, "all")
#: With ``--quick``. One such answer alone named slightly fewer serious problems than the longer one, two together about as many. That was
#: measured with this list of lines outside the diff beside the question; another list is another question, to be measured first.
QUICK: tuple[Form, int, Lines] = ("brief", 2, "python")


def _asked_for(ctx: click.Context) -> set[str]:
    """The options with another value than their default: one that is typed out at its default asks for nothing."""
    typed = (p for p in ctx.command.params if p.name and ctx.get_parameter_source(p.name) is not click.core.ParameterSource.DEFAULT)
    return {str(p.name) for p in typed if ctx.params[str(p.name)] != p.process_value(ctx, p.get_default(ctx))}


def _decider(command: str, note: Callable[[str], None]) -> tuple[str, ...]:
    """The words of ``--decider``, with the program found. It is the user's, and set for every review: so no word of it means a file of the project that is under review, and none that
    is called like one stops the review."""
    try:
        words = shlex.split(command)
    except ValueError as e:
        raise click.BadParameter(str(e), param_hint="--decider") from e
    if not words:
        return ()
    if os.path.dirname(words[0]) and not os.path.isabs(words[0]):
        raise click.BadParameter(f"it starts in a folder of its own, so give the whole path of {words[0]}", param_hint="--decider")
    if (program := shutil.which(words[0])) is None:
        raise click.BadParameter(f"there is no program {words[0]}", param_hint="--decider")
    for word in words[1:]:
        if not os.path.isabs(word) and os.path.isfile(word):
            note(f"--decider: {word} is a file here, but the command starts in a folder of its own and does not see it. If you mean that file, give its whole path")
    return program, *words[1:]


def _sections_option(_ctx: click.Context, _param: click.Parameter, value: str) -> tuple[str, ...]:
    """``--reach-sections``: the names, checked (an unknown one is a usage error)."""
    from code_intel.review.context_sections import parse

    try:
        return parse(value or "")
    except ValueError as e:
        raise click.BadParameter(str(e)) from e


@click.command("review", epilog=_RANGE_HELP)
@click.argument("range_spec", metavar="[RANGE]", required=False)
@click.option("--base", "target", default=None, metavar="BRANCH",
              help="Without RANGE: the branch that this one goes to (default: the one git knows)")
@click.option("--pr", "number", type=click.IntRange(min=1), default=None, metavar="NUMBER",
              help="Instead of RANGE: this pull request on GitHub, as it was last pushed (read through gh). Commits that are "
                   "not here yet are fetched; your branch and files stay as they are")
@click.option("--repo", default=".", show_default=True, help="The repository, or a folder in it: the whole change is reviewed")
@click.option("--format", "fmt", type=click.Choice(["text", "json", "markdown"]), default="text", show_default=True,
              help="Output: text for a terminal, markdown for a pull-request body, json for tools (the "
                   "code-intel.review/2 report)")
@click.option("--min-severity", type=click.Choice(list(SEVERITIES)), default="info", show_default=True,
              help="Leave code-intel's own findings below this out of the JSON, and out of what --fail-on error or warning counts. "
                   "The issues are all shown")
@click.option("--max-findings", type=int, default=50, show_default=True, help="Most of code-intel's own findings in the JSON (ranked). "
              "The issues are all shown")
@click.option("--fail-on", type=click.Choice(["high", "medium", "low", "blocker", "major", "minor", "error", "warning", "never"]), default="never",
              show_default=True, help="Exit 1 when an issue remains that is so severe or worse (high, medium, low) or so well proven or "
                                      "better (blocker, major, minor), or a graph finding of that severity (error, warning). An issue "
                                      "that is older than the change does not count. Exit 2 when a part of the change was not read (where "
                                      "the change is too large for one review: only with this option, and only where no issue gives 1)")
@click.option("--no-model", is_flag=True, default=False,
              help="code-intel's checks alone, with no model (for CI). By default a model reviews the change")
@click.option("--plain", is_flag=True, default=False,
              help="The plain-model control of an evaluation: the same model, prompt and answer, with no code-intel "
                   "(no graph, no facts, no grounding but that an issue is on or near a changed line)")
@click.option("--backend", type=click.Choice(["auto", "api", "claude", "claude-agent", "codex"]), default="auto", show_default=True,
              help="The model: auto = codex when you are logged in there, else the Anthropic API when ANTHROPIC_API_KEY is set, "
                   "else the claude CLI; with an option that takes the agent away (see above) Claude "
                   "comes first, but for --quick and --checker claude, and with --model Claude reviews it; "
                   "claude-agent = the claude CLI that may also read the repository at the change's head (read-only "
                   "tools, many turns): slower and costlier, it follows callers and callees the prompt does not show; "
                   "codex = the codex CLI, which runs no command and reads the change's head with code-intel's own read-only "
                   "tools: an agent that searches the code graph, for a long change one for each of its parts, or one of the "
                   "other reviews (see above)")
@click.option("--model", "review_model", default=None,
              help="Model for the review [default: claude-opus-5-5; with codex gpt-6.2-sol where it searches the code graph and codex lists "
                   "that model for your account, else gpt-6.3-astra]. One that you name without --backend codex is a Claude model")
@click.option("--max-issues", type=click.IntRange(min=1), default=None,
              help="Codex as an agent: show at most so many of its issues; it looks for all, and a note counts the rest. Any other review "
                   "asks each answer for so many, so it can show more; --prompt-file, --units-only and --no-model do not use it [default: all]")
@click.option("--graph-tools", "graph_tools", is_flag=True, default=False,
              help="With --backend codex: a review over code-intel's facts in which the model also has the graph of the change's "
                   "head as read-only tools (review_context first, then context, callers, search, impact, coupling, why). "
                   "Without this Codex searches the graph as an agent (see above). "
                   "The JSON report's stats record each draw's calls")
@click.option("--prompt-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="Ask the model with this prompt instead of the review's own: its {diff}, {evidence}, {base}, {head} "
                   "and {description} are filled in (code-intel's evidence block follows the text when it has no "
                   "{evidence}); the answer may list issues, or findings with path, line, title and body")
@click.option("--draws", type=int, default=None, show_default="2; with codex 1, but for --units",
              help="Ask the model this many times and keep all that any answer reports; where a second model checks, it says which are "
                   "the same. More than 1 is a review over the facts")
@click.option("--checker", type=click.Choice(["auto", "codex", "claude", "none"]), default=None,
              show_default="auto; with codex none, but for --units and --verify",
              help="Who checks every issue against the code at base and head: one that it rejects stays, marked DISPUTED, behind the "
                   "others of its severity (with --units-only it is dropped, where the checker quotes the code that shows it). auto: the other model family (Codex for Claude, Claude for Codex), or the same one where that is missing, and "
                   "the review says so. claude: Codex reviews over the facts, where you are logged in there, and Claude checks. With "
                   "--verify, auto checks each finding with the family that did not write it (its family / reviewer / model / arm "
                   "field), and a no ranks it last")
@click.option("--cache/--no-cache", default=True, show_default=True,
              help="Reuse graph snapshots and finished reviews by the graph agent (in <repo>/.code-intel/review-cache). "
                   "Quick, plain and other reviewers always ask anew.")
@click.option("--llm", is_flag=True, default=False,
              help="Also ask a model for what the graph cannot see, given the diff and the graph context (synthesis "
                   "extra, ANTHROPIC_API_KEY); a model finding is kept only when its path:line is in the change or on "
                   "a site the graph cited")
@click.option("--llm-model", default="claude-sonnet-5-5", show_default=True, help="Model for --llm")
@click.option("--llm-findings", type=int, default=None,
              help="With --llm: ask for at most this many findings, the most likely real one first")
@click.option("--llm-draws", type=int, default=1, show_default=True,
              help="With --llm: ask this many times and keep the union; a place more answers report ranks higher")
@click.option("--context", "with_context", is_flag=True, default=False,
              help="Also print the graph context per changed symbol: signature before/after, callers with their "
                   "lines (marked when outside the diff), tests, the hunk (what a reviewer or a model reads)")
@click.option("--reach", "with_reach", is_flag=True, default=False,
              help="Also print the code the diff does not show: callers 1 hop up and callees 2 hops down from the "
                   "changed symbols, nearest first, with line numbers. The model of a review over the facts gets it in any case")
@click.option("--reach-tokens", type=int, default=8_000, show_default=True, help="Token budget for --reach")
@click.option("--reach-order", type=click.Choice(["nearest", "facts"]), default="nearest", show_default=True,
              help="The order of the code outside the diff (--reach, and the model's prompt): nearest = the hop, callees "
                   "first; facts = the symbols code-intel's graph findings point at first (callers a contract change puts "
                   "at risk, sites missing a required field, exception flow, config keys), then nearest")
@click.option("--reach-sections", "reach_sections", default="", metavar="NAMES", callback=_sections_option,
              help="Put these sections ahead of the reach context's code, in the same budget: history (the newest "
                   "commits that wrote each changed hunk), cochange (files outside the change that usually change "
                   "with it), tests (the tests that reach each changed function), contracts (the contracts of the "
                   "installed package functions the change calls; see --site-packages). Comma-separated; default none")
@click.option("--peers/--no-peers", "peers", default=False, show_default=True,
              help="Show the peers and contracts of the change, facts outside the diff: the contracts of the "
                   "repository's functions it calls (signature, raises, None returns), how other code calls them, and "
                   "the other code that reads or writes the attributes, keys and fields it reads or writes. A block "
                   "ahead of the reach context's code (also the JSON's peers key, with --reach), and each unit's own "
                   "with --units. Off until an A/B measures it")
@click.option("--verify", "verify_path", default=None, metavar="FILE", type=click.Path(exists=True, dir_okay=False, allow_dash=True),
              help="Instead of reviewing, check another reviewer's findings (JSON; '-' reads stdin) against the graph: "
                   "keep the ones it supports, drop the rest, each with a reason")
@click.option("--run-tests", is_flag=True,
              help="Run selected pytest tests at the head and base in disposable offline Docker workers. "
                   "If unavailable, explain why and continue the review.")
@click.option("--test-image", metavar="BASE@sha256:ID", help="Full base commit and trusted local Linux image for --run-tests")
@click.option("--run-tests-here", is_flag=True,
              help="Run selected pytest tests on this machine in a copy. The change can use your network and "
                   "your tokens. Use only on changes you trust.")
@click.option("--test-python", default=None, metavar="PYTHON",
              help="Interpreter for --run-tests-here (default: the one running code-intel)")
@click.option("--test-env", multiple=True, metavar="NAME", help="Also pass this variable to --run-tests-here. Repeat for more.")
@click.option("--description", default=None, metavar="FILE", type=click.Path(exists=True, dir_okay=False, allow_dash=True),
              help="The pull request's title and text ('-' reads stdin): what it names and accepts is no issue, and stands below the "
                   "issues, under LEFT OUT (Codex as an agent keeps one that is graded high or not graded). Without this option a review by "
                   "a model that takes in the commits of your open pull request reads its text: from the GitHub run, or through gh. Codex as "
                   "an agent reads the text with the change, as a reviewer does. Over the facts, and with --no-model, a text that you give, "
                   "or that of --pr, is also checked against the change; Codex as an agent has that in its JSON")
@click.option("--no-description", is_flag=True, default=False, help="Do not look for a pull request to read its text")
@click.option("--rules", "with_rules", is_flag=True, default=False,
              help="Also note what the repository's own contributor rules (AGENTS.md, CONTRIBUTING, the PR template...; "
                   "read from the base side) ask for and the change does not do: tests, a changelog entry, "
                   "versionadded / versionchanged")
@click.option("--docs-context", "docs_context", is_flag=True, default=False,
              help="Also give the model the project's own docs on what the change touches (README, guides, ADRs, "
                   "changelogs, the changed code's docstrings), read at the base: it can then judge the design, not "
                   "only the behaviour. A doc shows intent, never a defect")
@click.option("--docs-root", "docs_roots", multiple=True, metavar="DIR",
              type=click.Path(exists=True, file_okay=False, path_type=Path),
              help="With --docs-context: also search this folder of docs kept outside the repository (repeatable; "
                   "implies --docs-context)")
@click.option("--time-budget", type=click.FloatRange(min=0), default=None, metavar="SECONDS",
              help="Route a model review under a wall-time estimate including the graph update. Enables skills. "
                   "Defaults to one draw. Required work may exceed the estimate. The plan records skipped checks.")
@click.option("--skills", "with_skills", is_flag=True, default=False,
              help="Give the model the review skills that match the change: short checklists loaded only for the kinds "
                   "of code it touches (async, data-model fields, config keys, ...), and the per-class checklists no "
                   "skill replaces. What loaded and why is in the JSON report's stats.plan")
@click.option("--rules-off", "rules_off", multiple=True, metavar="RULE",
              help="Drop the findings of this graph rule (repeatable). Codex as an agent does not get them to check, and can still find "
                   "the same in the graph; the facts that another review gives the model are made before that")
@click.option("--refresh-review", is_flag=True, help="Ask the graph review agent anew and replace its saved answer on success.")
@click.option("--decider", envvar="CODE_INTEL_DECIDER", default="", metavar="COMMAND",
              help="Leave out what the author of the change has said already, in its description or in a comment beside the place. COMMAND is a program of yours that "
                   "asks a small model whether an issue is one of these; the review by Codex with the code graph runs it at its end. CODE_INTEL_DECIDER names it "
                   "for every review")
@click.option("--quick", is_flag=True, default=False,
              help="A shorter review by Codex, without the code graph: it writes only the problems, and how each comes about and its fix "
                   "come after them")
@click.option("--speed", type=click.Choice(["standard", "fast", "ultrafast"]), default=None, show_default="the one in your Codex config",
              help="How quickly Codex answers in this review. The quicker ones cost more: with gpt-6.2-sol 2 times the standard price for fast "
                   "and 3 times for ultrafast (6 from 1 March 2027). The review reads as much at each, and its first line says the speed and the price")
@click.option("--units", "units", is_flag=True, default=False,
              help="Also review each changed function, method, class or module block alone, with one generic question set. What it finds "
                   "joins the review of the whole change and is checked with it (--units-only: these alone)")
@click.option("--no-graph-context", "no_graph_context", is_flag=True, default=False,
              help="With --units: each unit is its diff and body alone (no callers, callees, tests or linked units), and "
                   "no graph is built")
@click.option("--units-only", "units_only", is_flag=True, default=False,
              help="With --units: the unit review alone, each finding verified by its own call. Where the units leave out code "
                   "(another language than Python, more than 40 units) the model is asked about the whole change, too. Without "
                   "--units-only the units' findings join the whole-change review's drafts (deduped by place) and go through its "
                   "grounding and cross-check. --no-graph-context implies it, and asks nothing else")
@click.option("--flags-last", "flags_last", is_flag=True, default=False,
              help="Rank code-intel's unproven check findings after every model issue and keep at most one of them "
                   "among the ranked issues; the rest are listed apart, unranked (graph_flags). A proven finding keeps "
                   "its place. Off until an A/B measures it")
@click.option("--dump-units", "dump_units", is_flag=True, default=False,
              help="With --units: print the units as JSON (their shown spans, tokens, cut) and the skipped changes, and "
                   "call no model")
@click.option("--package-contracts", "package_contracts", is_flag=True, default=False,
              help="Show the contract (signature, docstring head, raise lines) of each installed package function the "
                   "change's added lines call, read from the repository's own site-packages, in each unit (--units). "
                   "--reach-sections contracts shows the whole change's in the reach context")
@click.option("--site-packages", "site_packages", multiple=True, type=click.Path(file_okay=False, path_type=Path),
              help="A site-packages directory for --package-contracts and --reach-sections contracts (repeatable); "
                   "default: CODE_INTEL_SITE_PACKAGES, "
                   "else the repository's .venv, venv or env")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Also write the JSON report to this file")
@click.option("--verbose", is_flag=True, default=False,
              help="Print progress on stderr: the graph snapshots as they build, and each model call. Codex as an agent prints none of it")
def review_command(range_spec: str | None, target: str | None, repo: str, fmt: str, min_severity: str, max_findings: int, fail_on: str,
                   no_model: bool, plain: bool, backend: str, review_model: str | None, max_issues: int | None, draws: int | None, checker: str | None,
                   cache: bool, llm: bool, llm_model: str, llm_findings: int | None, llm_draws: int,
                   with_context: bool, with_reach: bool, reach_tokens: int, reach_order: str,
                   reach_sections: tuple[str, ...], verify_path: str | None,
                   run_tests: bool, run_tests_here: bool, test_python: str | None, test_image: str | None,
                   test_env: tuple[str, ...], description: str | None, no_description: bool, with_rules: bool,
                   docs_context: bool, docs_roots: tuple[Path, ...], with_skills: bool, time_budget: float | None, rules_off: tuple[str, ...],
                   out_path: Path | None, verbose: bool, prompt_file: Path | None = None, graph_tools: bool = False,
                   units: bool = False, no_graph_context: bool = False, dump_units: bool = False,
                   package_contracts: bool = False, site_packages: tuple[Path, ...] = (), peers: bool = False,
                   units_only: bool = False, flags_last: bool = False, number: int | None = None,
                   quick: bool = False, speed: str | None = None, refresh_review: bool = False, decider: str = "") -> None:
    """Review a change: a model reads it with the code graph. ISSUES come first, the most severe on top, each with its
    severity, its place, one sentence and the evidence.

    With a codex login Codex reviews it as an agent: it searches the graph, which has your change built in, inside the change and
    outside of it. Its issues are shown as it says them, and it is asked for no fix. With --quick, and where there is no graph for your
    change, Codex reviews without the graph.

    These options keep the agent: --base, --pr, --repo, --format, --out, --verbose, --cache, --refresh-review, --max-issues, --speed, --decider,
    --description, --no-description, --context, --min-severity, --max-findings, --flags-last, --rules-off, --draws 1, --checker none, --fail-on high,
    medium, low or never, --backend codex and with it --model; and so does any other option at its default. Any other one gives another
    review. --model alone names a Claude model.

    Without the agent, and where an option says nothing else, a model reviews the change over code-intel's facts: what the graph says of
    each changed function (callers up to two calls away, what it calls up to three, the tests that reach it, the graph checks). That is
    Claude, or Codex with --backend codex, and with a codex login also with --checker claude or where there is no Claude. Every issue is
    checked against the graph, and says how well it is proven and how to fix it."""
    from code_intel.review.backend import (
        CLAUDE_MODEL,
        CODEX_MODEL,
        CODEX_REACH,
        EXEC_ENV,
        NoBackend,
        at_speed,
        checking,
        codex_is_here,
        first_choice,
        gets_it,
        graph_model,
        login_out,
        ready,
        who_reads,
    )

    started = time.perf_counter()
    ctx = click.get_current_context()
    given = _asked_for(ctx)
    if fail_on in HOW_BAD:  # every review says how severe an issue is; the other words need the graph
        given.discard("fail_on")
    more = given - _KEEPS_THE_AGENT | {name for name, asks in (("checker", checker not in (None, "none")), ("draws", draws not in (None, 1))) if asks}
    nothing_more = not more
    # codex checks what Claude wrote, not itself; and who names a model without a backend means Claude, as ever: Claude reviews
    # it, and codex checks it where it is installed
    by_default = backend == "auto" and not review_model
    chosen_here = backend == "auto" and checker != "codex" and not (review_model or no_model or dump_units or verify_path)
    codex_first = chosen_here and (nothing_more or checker == "claude")
    if chosen_here:
        backend = first_choice(codex_first)
        if checker == "claude" and backend != "codex" and login_out():  # Claude was to check codex; now it reviews, and checks as it can
            checker = None
    named = review_model
    reader_model = review_model or (CODEX_MODEL if backend == "codex" else CLAUDE_MODEL)
    review_model = reader_model
    one_call = backend == "codex" and not units and not verify_path  # one model, asked once; both options still add to it
    draws, unnamed = (1 if one_call else 2) if draws is None else draws, checker is None
    checker = checker or ("none" if one_call else "auto")
    if time_budget is not None and not math.isfinite(time_budget):
        raise click.BadParameter("expected finite seconds", param_hint="--time-budget")
    if graph_tools and (backend != "codex" or plain or no_model):
        raise click.BadParameter("needs --backend codex and the graph (not --plain or --no-model)", param_hint="--graph-tools")
    if reach_order == "facts" and no_model and not with_reach:
        raise click.BadParameter("needs --reach or a model", param_hint="--reach-order")
    if (no_graph_context or dump_units) and not units:
        raise click.BadParameter("needs --units", param_hint="--no-graph-context / --dump-units")
    if units_only and not units:
        raise click.BadParameter("needs --units", param_hint="--units-only")
    if units and (plain or graph_tools or prompt_file):
        raise click.BadParameter("unit review has its own prompt and arms (--no-graph-context for no graph)", param_hint="--units")
    if speed is not None:
        checks = checker in ("auto", "codex") and shutil.which("codex") is not None
        if no_model or dump_units or not (backend == "codex" or checks):
            raise click.BadParameter("is how quickly Codex answers, and this review does not ask Codex", param_hint="--speed")
        ctx.with_resource(at_speed(speed))
    if range_spec and target:
        raise click.UsageError("--base names the branch for a review without RANGE: give one of the two")
    if number and (range_spec or target):
        raise click.UsageError("--pr names the change and the branch it goes to: give it without RANGE and --base")
    ctx.with_resource(stop_is_heard())  # SIGTERM too ends what it asked and removes its folders, between two questions as well
    repo_path = _top(repo)
    if not (no_model or dump_units or verify_path):
        if backend == "codex" and os.environ.get(EXEC_ENV):
            click.echo(f"Note: {CODEX_REACH}", err=True)
        try:
            ready(backend)
            if checker in ("codex", "claude"):  # a checker that cannot check is said before anything is sent
                checking(checker, "codex" if backend == "codex" else "claude", [])
        except NoBackend as exc:
            also = "; --model without --backend is a Claude model" if backend == "auto" and "review_model" in given else ""
            click.echo(f"Error: {exc}{also}", err=True)
            sys.exit(2)
    log = (lambda m: click.echo(f"  {m}", err=True)) if verbose else (lambda _m: None)
    # Codex asked with nothing else is one agent that searches the code graph, with the change in it (code_intel.review.around), and all it says is shown;
    # where there is no graph, it is asked one question about the pull request. Every other option works on the graph as before.
    alone = backend == "codex" and nothing_more
    if quick and (not alone or given & _WORKS_ON_THE_GRAPH):
        raise click.BadParameter("is a review by Codex alone: no other model, and no option that needs the graph or a second answer",
                                 param_hint="--quick")
    asking = (QUICK if quick else ALONE) if alone else None
    graphs = not plain and not no_graph_context and (not alone or with_context)
    if run_tests_here:
        # https://docs.github.com/en/actions/reference/workflows-and-actions/variables
        if os.environ.get("GITHUB_ACTIONS") == "true":
            raise click.UsageError("--run-tests-here is unavailable in GitHub Actions.")
        if run_tests or test_image:
            raise click.UsageError("Choose either --run-tests or --run-tests-here.")
        if click.get_current_context().get_parameter_source("run_tests_here") != click.core.ParameterSource.COMMANDLINE:
            raise click.UsageError("Pass --run-tests-here explicitly on the command line.")
        if set(test_env).intersection({"HOME", "TMPDIR", "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE"}):
            raise click.UsageError("The test runner sets its own home, temporary directory and Python settings.")
        if any(not name.isidentifier() or name not in os.environ for name in test_env):
            raise click.UsageError("--test-env needs the name of an existing environment variable.")
    elif test_python is not None or test_env:
        raise click.UsageError("--test-python and --test-env require --run-tests-here.")
    if test_image is not None and not run_tests:
        raise click.UsageError("--test-image requires --run-tests.")
    if run_tests_here and graphs and not (dump_units or verify_path):  # said now, while there is time to stop it
        click.echo("Note: --run-tests-here runs the change's own code on this machine, with your network and your tokens: use it "
                   "only on changes you trust", err=True)

    def note(said: str) -> None:
        click.echo(f"Note: {said}", err=True)

    decided_by = () if no_model or dump_units or verify_path else _decider(decider, note)
    pushed = _pull_request(repo_path, number, note) if number else None
    # a changed file the graphs will lack is said before they build (reviewed anyway, from its diff and text)
    report = _review(repo_path, range_spec, target=target, pushed=pushed, cache=cache, graphs=graphs, log=log, note=note)
    report.limits = min_severity, max_findings
    _exit_if_nothing_to_review(report, fmt, out_path)  # before any model call: never after minutes of drafts
    with_graph = False  # then nobody is asked what the author's text accepts: it takes nothing out of the answer
    if not (quick or no_model or dump_units or verify_path or os.environ.get(EXEC_ENV)):  # the reader with the graph runs no command
        from code_intel.review.around import Around

        with_graph = alone and Around.sees(report)
        if more and Around.sees(report) and (codex_is_here() if by_default else backend == "codex"):
            names = " and ".join(p.opts[0] for p in ctx.command.params if p.name in more)
            note(f"{names}: this is not the review by Codex as an agent that searches the code graph, which goes without {'it' if len(more) == 1 else 'them'}")
    by_graph = (named or graph_model()) if with_graph else ""

    def announce_reader() -> None:
        note(who_reads(backend, reader_model, checker, llm_model if llm else "", codex_first=codex_first, with_graph=by_graph))

    if not (no_model or dump_units or verify_path):
        if not report.files:  # a clean working tree: no model is asked about nothing
            from code_intel.review.issues import answer

            _emit(report, answer(report), fmt, out_path, {})
            return
        if not with_graph:
            announce_reader()
    elif llm and not (dump_units or verify_path):
        click.echo("Note: " + gets_it("api", llm_model), err=True)
    report.findings = [f for f in report.findings if f.rule not in rules_off]
    packages = _packages(report, repo_path, site_packages, log) if package_contracts or "contracts" in reach_sections else None
    report.stats["peers"] = peers
    if dump_units:
        click.echo(json.dumps(_units_dump(report, graph=not no_graph_context, repo=repo_path,
                                          packages=packages if package_contracts else None, peers=peers), indent=1))
        return
    if verify_path:
        checkers = None if no_model or checker == "none" else _checkers(checker, review_model, backend)
        _emit_verify(report, click.open_file(verify_path).read(), fmt, out_path, repo_path, checkers)
        return
    # for the end: neither the search nor the check sees it
    given = click.open_file(description).read() if description else ""
    theirs = pushed.pr if pushed and pushed.pr.text and not (description or no_description) else None
    said, source = (theirs.text, f"pull request #{number}") if theirs else (given, description)
    checked = None  # an agent runs the checks beside its graph, where the JSON is asked for
    if alone and not (quick or with_graph) and report.context is None and (fmt == "json" or out_path is not None):
        checked = _checked_beside(repo_path, report, said, source, cache, rules_off, note)

    def of_the_branch() -> Callable[[], PullRequest | None] | None:
        """The open pull request of the branch, looked up beside the search, where nobody gave a text."""
        if no_model or description or no_description or pushed or not _begins_before(repo_path, report):
            return None
        from code_intel.intent.pull_requests import OpenPullRequest

        found = OpenPullRequest(repo_path)
        click.get_current_context().call_on_close(found.end)  # also where the review ends early
        return found

    asked = (lambda: theirs) if theirs else of_the_branch()
    if with_rules and report.context is not None:

        report.findings = _merge(report.findings + check_rule_requirements(report.context))
    if run_tests or run_tests_here:
        _run_tests(repo_path, report, run_tests_here, test_python, test_env, test_image)
    _docs(repo_path, report, docs_roots if docs_context or docs_roots else None)
    _check_facts(report)
    units_alone = units and (units_only or no_graph_context)  # the unit review alone; else units add to the whole-change review
    left = ""  # the files of which the units leave something out
    if units_alone and not no_model:
        from code_intel.review.unit_pass import MAX_UNITS, left_out

        if away := left_out(report, repo_path):
            left = away[0] + (f" and {len(away) - 1} more file{'s' * (len(away) > 2)}" if len(away) > 1 else "")
            why = f"a unit is a changed Python function, class or module block, and the {MAX_UNITS} largest are read"
            if no_graph_context:  # the control for a measurement: nothing else is asked
                report.problems.append(f"no model has read all of the change in {left}: {why}")
            else:
                note(f"the units leave out code in {left} ({why}), so the model is asked about the whole change, too")
    beside = bool(left) and not no_graph_context
    reach, block = (_reach_peers(report, reach_tokens, reach_sections, reach_order, packages, peers)
                    if with_reach or (not no_model and (beside or not units_alone) and not alone) else (None, None))
    if llm:
        with _or_no_review(report, fmt, out_path, started):
            _llm_pass(repo_path, report, log, model=llm_model, reach=reach or "", max_findings=llm_findings,
                      draws=llm_draws)
    routed = None
    if (with_skills or time_budget is not None) and not plain and not no_model:
        routed = _plan(repo_path, report, draws, checker, time_budget, started)
    if units_alone and not no_model:
        whole = functools.partial(_drafts, repo_path, report, backend, model=review_model, reach=reach or "", max_issues=None, draws=draws,
                                  log=log, description=said) if beside else None
        answer = _unit_answer(repo_path, report, backend, model=review_model, draws=draws, checker=checker, log=log,
                              graph=not no_graph_context, packages=packages if package_contracts else None, peers=peers, said=given, asked=asked,
                              whole=whole, left=left)
        _describe(repo_path, report, said, source)
        answer.worst_first()
        if flags_last:
            answer.flags_last()
        _took(report, started)
        report = _filtered(report, answer, min_severity, max_findings)
        _emit(report, answer, fmt, out_path, {"context": None, "reach": None})
        _exit_on(fail_on, report, answer)
        return
    units_ran = None
    if units and not no_model:  # the units' calls run while the whole-change draws do; their findings join those drafts
        from code_intel.review.latency import meanwhile

        units_ran = ctx.with_resource(meanwhile(functools.partial(  # they end with the review, never after it
            _unit_drafts, repo_path, report, backend, model=review_model, draws=draws, log=log, graph=True,
            packages=packages if package_contracts else None, peers=peers, alone=False)))
    says, words = said, None
    if with_graph and not said and asked is not None:
        words = _of_whom(repo_path, report, asked)  # this review reads it with the change, so it has to be there when the first question is asked

        def found_already() -> PullRequest | None:
            return words

        asked = found_already
        if words is not None:
            says = words.text

    def announce_agent() -> None:
        announce_reader()
        if words is not None:
            note(f"{by_graph} reads the text of #{words.number}, too, and lists apart what it says is meant; --no-description leaves the text alone")

    answer, without = (
        _with_the_graph(
            repo_path, report, by_graph, says, max_issues, cache, rules_off, fmt, out_path, started, note, source,
            refresh=refresh_review, decider=decided_by, announce=announce_agent,
        )
        if with_graph else (None, "")
    )
    if answer is not None:
        review_model = by_graph
        whose = words if words is not None or theirs is None else _of_whom(repo_path, report, lambda: theirs)
        answer.pull_request = whose.number if whose is not None and (answer.issues or answer.meant) else 0
        if description:  # who sets the gate gave this text, so no gate counts what it accepts; what the change says itself comes from whoever stands before it
            answer.accepted = [a for a in answer.meant if a.at == "description"]
            answer.meant = [a for a in answer.meant if a.at != "description"]
    else:
        if with_graph:  # nobody could be asked with it: from here on this is the review without a graph
            with_graph = False
        if decided_by:
            note("--decider: only the review by Codex with the code graph leaves out what the author has said, and this is another one")
        with _or_no_review(report, fmt, out_path, started, units=units_ran is not None):
            try:
                answer = _answer(repo_path, report, None if no_model else backend, model=review_model, reach=reach or "",
                                 max_issues=max_issues, draws=routed.draws if routed and time_budget is not None else draws, plain=plain, design=docs_context or bool(docs_roots), log=log,
                                 checks=routed.checks if routed else "",
                                 template=prompt_file.read_text() if prompt_file else None, graph_tools=graph_tools,
                                 description=said, extra=units_ran, alone=asking)
            except (Exception, SystemExit):
                if without:  # no answer will say it
                    note(without)
                raise
        answer.notes += [without] if without else []
    if units_ran is not None:
        _record_units(report, units_ran())
    if not (no_model or with_graph):
        _leave_out(repo_path, report, answer, given, asked, backend, review_model)
    if asking:
        from code_intel.review.after import one_list

        one_list(answer)  # after the author's text was read: what it accepts takes no other problem out with it
    if not alone and (routed is None or _admit(report, answer, routed, started)):
        checking = time.perf_counter()
        _check(repo_path, report, answer, None if no_model else checker, reviewer="codex" if backend == "codex" else "claude",
               none="one model reviews with --backend codex; --checker claude has Claude check it" if unnamed else "--checker none")
        if not no_model and answer.checked_by:
            report.stats.setdefault("timings", {})["checker_s"] = time.perf_counter() - checking
    if checked is not None:
        checked()
    _describe(repo_path, report, said, source)
    if report.repeated_code:
        answer.repeated_code = report.repeated_code
    answer.worst_first()
    if flags_last:
        answer.flags_last()
    sections = {"context": _context(report) if with_context else None, "reach": reach if with_reach else None} | _peers_key(block, with_reach)
    if asking and asking[0] == "brief" and answer.issues:  # its question asks for no fix
        report = _emit_with_fixes(repo_path, report, answer, review_model, functools.partial(_filtered, min_severity=min_severity, max_findings=max_findings),
                                  fmt, out_path, sections, started)
    else:
        _took(report, started)
        report = _filtered(report, answer, min_severity, max_findings)
        _emit(report, answer, fmt, out_path, sections)
    _exit_on(fail_on, report, answer)


def _checked_beside(repo: Path, report: Report, says: str, source: str | None, cache: bool, rules_off: tuple[str, ...],
                    note: Callable[[str], None]) -> Callable[[], None]:
    """Begin the checks with the graph now, beside the model, for the JSON of a review that no agent makes, as of a change without code. What is returned waits for
    them, and the *report* has what they say. *says* and *source*: as for :func:`_with_the_graph`."""
    from code_intel.review.around import Around
    from code_intel.review.snapshot import review_cache
    from code_intel.review.start import tried

    kept = review_cache(repo) if cache else None
    around = tried(report.not_seen, lambda: Around.of(repo, report, "", kept, says, source, rules_off, checks_only=True), None)
    if around is None:
        return lambda: None
    click.get_current_context().call_on_close(around.end)

    def wait() -> None:
        report.beside = tried(report.not_seen, lambda: around.checks(lambda: note("waiting for code-intel's own checks, which the JSON has")), None)

    return wait


@contextlib.contextmanager
def _or_no_review(report: Report, fmt: str, out_path: Path | None, started: float, *, units: bool = False) -> Iterator[None]:
    """A model is asked inside: when it gives no answer, the review ends with that (:func:`_no_review`). With *units* it is an error alone: the notes
    on units that failed have a service's words."""
    from code_intel.review.around import Unanswered

    try:
        yield
    except Unanswered as exc:
        if units:
            _no_answer(exc)
        _no_review(report, exc, fmt, out_path, started)


def _no_answer(exc: Unanswered) -> NoReturn:
    click.echo(f"Error: the model review failed ({exc}); --no-model runs code-intel's checks alone", err=True)
    sys.exit(2)


def _told(exc: Exception) -> str:
    """:func:`code_intel.review.backend.in_a_report` for :class:`~code_intel.review.around.Unanswered`: "" where the words can stand in both."""
    from code_intel.review.backend import in_a_report, is_a_stop

    return "" if is_a_stop(exc) else in_a_report(exc)


def _no_review(report: Report, exc: Unanswered, fmt: str, out_path: Path | None, started: float) -> NoReturn:
    """The model was asked and gave no answer: say so in the form that was asked for, with what was noticed by then, and end with 2."""
    from code_intel.review.issues import as_said

    report.problems.append(f"the model gave no answer: {exc.told}")
    answer = as_said(report, [], "")
    answer.read = "nobody"
    answer.notes += exc.noticed
    _took(report, started)
    _emit(report, answer, fmt, out_path, {})
    _no_answer(exc)


def _with_the_graph(repo: Path, report: Report, model: str, says: str, max_issues: int | None, cache: bool, rules_off: tuple[str, ...], fmt: str,
                    out_path: Path | None, started: float, note: Callable[[str], None], source: str | None = None, *,
                    refresh: bool = False, decider: tuple[str, ...] = (), announce: Callable[[], None] = lambda: None) -> tuple[Answer | None, str]:
    """The answer of the agent that searches the code graph; or None and a line that says why nobody was asked. A model that was asked and gives no answer ends
    the review, as without the graph: the change is not sent a second time. What the graph is certain of is shown. *source*: whose words *says* is, where they
    are checked against the change."""
    from code_intel.review.around import Around, Unanswered, Unasked, not_checked, one_list
    from code_intel.review.issues import as_said
    from code_intel.review.severity import worst_first
    from code_intel.review.snapshot import review_cache

    has_json = fmt == "json" or out_path is not None  # the text and the markdown show nothing of what the checks say, so nobody waits for them there
    try:
        around = Around.of(repo, report, model, review_cache(repo) if cache else None, says, source, rules_off, refresh=refresh, with_checks=has_json,
                           decider=decider)
        click.get_current_context().call_on_close(around.end)
        if not around.reused:
            announce()
        around.until_it_asks()
    except (OSError, Unasked) as exc:
        return None, not_checked(exc)
    for line in around.told():
        note(line)
    try:
        found = around.found(_calls(report), lambda: note(f"building the code graph of both sides{', kept for the next time' if cache else ''}"))
    except Unanswered as exc:
        report.beside = exc.examined
        report.stats["with_graph"] = around.stats
        _no_review(report, exc, fmt, out_path, started)
    report.stats["with_graph"] = around.stats
    if around.reused:
        if has_json:
            _checked_beside(repo, report, says, source, cache, rules_off, note)()
    else:
        report.beside = found.examined
    report.problems += found.first + found.problems
    answer = as_said(report, [], f"{model} via codex + code-intel")
    answer.read = answer.read if _calls(report) or "reused_from" in around.stats else "none"
    shown = sorted(worst_first(found.issues), key=lambda issue: issue.older)[:max_issues]  # an older one takes no place from a new one
    answer.issues = one_list(found.certain, worst_first(shown))
    answer.too_large = found.first
    answer.repeated_code, answer.meant, answer.unanswered = list(found.repeated_code), list(found.meant), list(found.unanswered)
    answer.claims, answer.notes = len(found.issues), answer.notes + found.notes + found.short
    inside = {"", *(path for f in report.files for path in (f["path"], f["old_path"]))}  # "": the model named no file
    listed = (*found.certain, *found.issues, *(a.issue for a in found.meant))
    if all(issue.path in inside and not issue.also for issue in listed):  # "also" has the places around the change
        answer.notes.append(found.around)
    if more := len(found.issues) - len(shown):
        answer.notes.append(f"--max-issues {max_issues}: {more} more of the model's {'is' if more == 1 else 'are'} not shown")
    return answer, ""


def _emit_with_fixes(repo: Path, report: Report, answer: Answer, model: str, filtered: Callable[[Report, Answer], Report], fmt: str,
                     out_path: Path | None, sections: dict[str, str | None], started: float) -> Report:
    """Print the problems now, and below them how each comes about and its fix when that is there (:mod:`code_intel.review.after`). What is
    read as a whole, the JSON and the markdown, waits for it. The report as it was shown."""
    from code_intel.review.after import explain
    from code_intel.review.backend import codex_complete
    from code_intel.review.price import counted, price_line
    from code_intel.review.render import render_fixes

    asked = explain(answer.issues, repo, report, counted(codex_complete, _calls(report)), model)
    fixes, waited = click.get_current_context().with_resource(asked), time.perf_counter()
    report = filtered(report, answer)
    if fmt == "text":
        report.stats["total_s"] = round(time.perf_counter() - started, 1)  # what the user waited for the problems; the price comes at the end
        if out_path is not None:  # for who stops it from here on, or reads only the first lines
            now = replace(report, stats=dict(report.stats))
            _took(now, started)
            _write(out_path, _json(now, answer), sections, "the review ended before it was said how each comes about and its fix")
        _emit(report, answer, fmt, None, sections)
    after = fixes()
    report.stats.setdefault("timings", {})["fixes_s"] = time.perf_counter() - waited
    if after.missing:
        answer.notes.append(f"no fixes are suggested: {after.missing}")
    _took(report, started)
    if fmt == "text":
        cost = report.stats.get("api_price")
        _print(render_fixes(answer.issues, after) + (f"\n{price_line(cost)}" if cost else ""))
    after.join(answer)
    if fmt != "text":
        _emit(report, answer, fmt, out_path, sections)
    elif out_path is not None:
        _write(out_path, _json(report, answer), sections)
    return report


def _top(folder: str) -> Path:
    """The repository that ``--repo`` names or stands in: a review is of the whole change, wherever it is typed."""
    from code_intel.repo_top import top_of

    try:
        return top_of(Path(folder).resolve())
    except ValueError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)


def _pull_request(repo: Path, number: int, note: Callable[[str], None]) -> PushedChange:
    """The pull request to review, exiting 2 with the reason when it cannot be had."""
    from code_intel.review.pull_request import pull_request

    try:
        return pull_request(repo, number, note)
    except (ValueError, RuntimeError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)


def _review(repo: Path, spec: str | None, *, cache: bool, graphs: bool, log: Callable[[str], None], target: str | None = None,
            pushed: PushedChange | None = None, note: Callable[[str], None] = lambda _m: None) -> Report:
    """The graph review of *spec* or of the pull request *pushed* (or, with ``graphs`` False, just the diff), exiting 2 with
    the reason on an error. *note* hears each changed file the graphs will lack, before they build."""
    from code_intel.review.engine import review
    from code_intel.review.snapshot import review_cache

    try:
        ends = {"base": pushed.base, "head": pushed.head, "compared": pushed.called} if pushed else {}
        return review(repo, spec, **ends, target=target, cache_dir=review_cache(repo) if cache else None, log=log,
                      graphs=graphs, suggest_repeats=graphs, note=note)
    except (ValueError, RuntimeError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)


def _run_tests(repo: Path, report: Report, here: bool, python: str | None, variables: tuple[str, ...],
               image: str | None) -> None:
    """Only this explicit CLI choice can select host execution."""
    from code_intel.qa.test_runs import LocalTests, run_selected_tests
    from code_intel.review.facts import merge
    from code_intel.review.sandbox import Sandbox

    base, _, image_id = (image or "").partition("@")
    runner = LocalTests(python or sys.executable, variables) if here else Sandbox(image_id, base)
    runs = run_selected_tests(report, repo, runner=runner)
    report.findings = _merge(report.findings + runs.findings)
    report.facts = merge(report.facts, runs.facts)
    report.notes += runs.notes


def _docs(repo: Path, report: Report, roots: tuple[Path, ...] | None) -> None:
    """With ``--docs-context`` (*roots* given, maybe empty): the project's docs on the change join the facts the model
    reads (:mod:`code_intel.review.docs`), counted in the stats."""
    if roots is None:
        return
    from code_intel.review.docs import doc_facts
    from code_intel.review.facts import merge

    found = doc_facts(repo, report, roots=roots)
    report.facts = merge(report.facts, found)
    report.stats["docs_context"] = {"passages": len(found), "chars": sum(len(t) for f in found for _, t in f.passage),
                                    "roots": len(roots)}


def _plan(repo: Path, report: Report, draws: int, checker: str, seconds: float | None, started: float) -> Plan:
    from code_intel.review.llm import diff_text
    from code_intel.review.router import Budget, plan

    if seconds is not None and click.get_current_context().get_parameter_source("draws") is click.core.ParameterSource.DEFAULT:
        draws = 1
    chars = len(diff_text(repo, report.base_sha, report.head_sha))
    return plan(report, chars, draws=draws, budget=Budget(seconds=seconds), elapsed_s=time.perf_counter() - started,
                checker=checker != "none")


def _admit(report: Report, answer: Answer, routed: Plan, started: float) -> bool:
    """Charge observed wall once. Keep candidates explicitly unverified if a checker was routed off."""
    from code_intel.review.crosscheck import unchecked
    from code_intel.review.router import admit_checker, loaded

    # Untimed --skills loads checklists only. Keep the requested checker and draws.
    run = routed.budget.seconds is None or admit_checker(routed, elapsed_s=time.perf_counter() - started, findings=len(answer.issues))
    report.stats.setdefault("plan", {}).update(routed.to_dict(), loaded=loaded(routed))
    if not run and answer.issues:
        reason = next(step.why for step in routed.steps if step.part == "checker")
        answer.checked(unchecked(report, answer.issues, reason))
    return run


def _begins_before(repo: Path, report: Report) -> bool:
    """Whether what is reviewed begins before the last commit of what is checked out. Open edits alone do not: whatever pull request the
    branch has, its commits are what they stand on, and its text is about those."""
    from code_intel.review.snapshot import WORKTREE, resolve_ref

    return report.head_sha != WORKTREE or report.base_sha != resolve_ref(repo, "HEAD")


def _of_whom(repo: Path, report: Report, asked: Callable[[], PullRequest | None]) -> PullRequest | None:
    """The pull request that *asked* finds, if it is the one under review."""
    from code_intel.review.accepted import is_under_review

    found = asked()
    return found if found is not None and is_under_review(repo, report.base_sha, report.head_sha, found.headRefOid) else None


def _leave_out(repo: Path, report: Report, answer: Answer, said: str, asked: Callable[[], PullRequest | None] | None, backend: str,
               model: str) -> None:
    """What the author names and accepts leaves the issues, before they are checked: the model that reviewed is asked
    (:mod:`code_intel.review.accepted`). Their words are *said*, or in the pull request that *asked* finds, if it is the one under review."""
    from code_intel.review.accepted import leave_out
    from code_intel.review.backend import codex_complete, pick
    from code_intel.review.price import counted

    if asked is not None and answer.issues and (found := _of_whom(repo, report, asked)) is not None:
        said, answer.pull_request = found.text, found.number
        click.echo(f"Note: {model} reads the text of #{found.number}, too, and an issue that its author names and accepts is left out; "
                   "--no-description leaves the text alone", err=True)
    if not said:
        return
    started = time.perf_counter()
    complete = codex_complete if backend == "codex" else pick("claude" if backend == "claude-agent" else backend)[1]
    leave_out(answer, said, counted(complete, _calls(report)), model)
    report.stats.setdefault("timings", {})["author_s"] = time.perf_counter() - started


def _describe(repo: Path, report: Report, said: str, source: str | None) -> None:
    """Check the author's words against the change, where there is a graph: at the end, since these findings quote them. The agent's program does it
    beside its graph."""
    if source is None:
        return
    from code_intel.review.describe import check_description, parse

    report.findings = _merge(report.findings + check_description(report, parse(said, source), repo=repo))


def _answer(repo: Path, report: Report, backend: str | None, *, model: str, reach: str, max_issues: int | None, draws: int,
            plain: bool, design: bool, log: Callable[[str], None], checks: str = "", template: str | None = None,
            description: str = "", graph_tools: bool = False, extra: Callable[[], Any] | None = None, alone: tuple[Form, int, Lines] | None = None) -> Answer:
    """The review's answer; *backend* None: code-intel's checks alone. *extra*: waits for the unit review, which runs
    meanwhile; its claims are added to the drafts after the whole-change ones. A model that gives no answer is
    :class:`~code_intel.review.around.Unanswered` with its reason, never a quiet fall back to the checks alone. ``design``: the model also names the change's design
    decisions (the Design notes). ``graph_tools``: the codex model can call code-intel's graph while it reviews
    (:mod:`code_intel.review.graph_tools`); what each draw called goes into the report's stats. ``alone``: the question
    without code-intel's facts, in this form and asked so often at the same time, and every claim as the model made it
    (:func:`code_intel.review.issues.as_said`), with the number of the answer that made it."""
    from code_intel.review.issues import answer, as_said
    from code_intel.review.linemap import git_diff

    if backend is None:
        return answer(report)
    name, drafts = _drafts(repo, report, backend, model=model, reach=reach, max_issues=max_issues, draws=draws, plain=plain, design=design, log=log,
                           checks=checks, template=template, description=description, graph_tools=graph_tools, alone=alone)
    if alone:
        said = as_said(report, drafts.issues, f"{model} via {name}")
        said.read = said.read if drafts.asked else "none"
        for issue, n in zip(said.issues, (n for n, count in enumerate(drafts.askings) for _ in range(count)), strict=True):
            issue.asking = n
        return said
    diff = git_diff(repo, report.base_sha, report.head_sha) if plain else None  # the control's diff-only grounding
    if extra is not None:
        units = extra()
        report.stats["units_added"] = {"claims": len(units.issues), "drafts": len(drafts.issues)}
        drafts.issues += units.issues
        name += "" if units.error else " + units"  # a unit review that failed as a whole added nothing
    started = time.perf_counter()
    result = answer(report, drafts.issues, model=f"{model} via {name}" + (" (plain: no code-intel)" if plain else ""),
                  plain=plain, diff=diff, design=drafts.design if design and not plain else None)
    result.read = result.read if drafts.asked else "none"
    report.stats.setdefault("timings", {})["ground_s"] = time.perf_counter() - started
    return result


def _drafts(repo: Path, report: Report, backend: str, *, model: str, reach: str, max_issues: int | None, draws: int, log: Callable[[str], None],
            plain: bool = False, design: bool = False, checks: str = "", template: str | None = None, description: str = "", graph_tools: bool = False,
            alone: tuple[Form, int, Lines] | None = None) -> tuple[str, Drafts]:
    """Who was asked about the whole change, and what they said, as the model made it: for :func:`_answer`, which says what the rest is."""
    from code_intel.review.around import Unanswered
    from code_intel.review.backend import NoBackend, export_tree, head_of, pick, pick_agent, pick_codex, why_there_is_none
    from code_intel.review.graph_tools import GraphTools
    from code_intel.review.llm import issues_pass
    from code_intel.review.price import counted
    from code_intel.review.sources import WORKTREE

    try:
        with tempfile.TemporaryDirectory(prefix="code-intel-review-head-") as head, contextlib.ExitStack() as stack:
            tools = None
            if graph_tools and report.context is not None:
                tools = stack.enter_context(GraphTools(report, repo))
            if alone and report.head_sha == WORKTREE:  # who edits meanwhile is told of the code that was read
                kept = click.get_current_context().with_resource(tempfile.TemporaryDirectory(prefix="code-intel-review-tree-"))
                report.tree = head_of(repo, report.head_sha, Path(kept))
            if backend == "claude-agent":
                name, complete = pick_agent(export_tree(repo, report.head_sha, Path(head)))
            elif backend == "codex":
                name, complete = pick_codex(repo, report.head_sha, Path(head), note=template is None,
                                            graph_tools=tools, head=report.tree)
            else:
                name, complete = pick(backend)
            drafts = issues_pass(repo, report, counted(complete, _calls(report)), model=model, reach=reach, max_issues=max_issues, draws=alone[1] if alone else draws,
                                 facts=not (plain or alone), form=alone[0] if alone else "copies", lines=alone[2] if alone else "all", design=design, checks=checks, template=template, description=description,
                                 log=log, graph_tools=tools is not None, opens_files=backend in ("codex", "claude-agent"),
                                 say=lambda m: click.echo(f"Note: {m}", err=True))
            if tools is not None:
                report.stats.update(tools.stats())
    except NoBackend as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    except Exception as exc:  # any model or network failure stops the review, loudly
        raise Unanswered(why_there_is_none(exc), [], told=_told(exc)) from exc
    return name, drafts


def _calls(report: Report) -> list[Use]:
    """What each model call of this review took (:func:`code_intel.review.price.counted`)."""
    return report.stats.setdefault("model_calls", [])


def _took(report: Report, started: float) -> None:
    """The seconds of the whole review, graphs, model and checker: what a user waits; and the price of its model calls."""
    from code_intel.review.price import api_price

    report.stats["total_s"] = round(time.perf_counter() - started, 1)
    if calls := report.stats.get("model_calls"):
        report.stats |= {"api_price": api_price(calls), "model_calls": [asdict(call) for call in calls]}


def _packages(report: Report, repo: Path, given: tuple[Path, ...], log: Callable[[str], None]) -> Any:
    """The repository's installed packages for ``--package-contracts`` (:func:`code_intel.review.package_contracts.
    for_review`); None when no site-packages directory is found, and then the contracts are left out. Either way
    ``stats["package_contracts"]`` says how many directories were read, or why none was."""
    from code_intel.review.package_contracts import for_review, why_none

    packages = for_review(report, repo, given)
    report.stats["package_contracts"] = {"site_packages": len(packages.dirs)} if packages else {"site_packages": 0, "why": why_none(given)}
    log(f"package contracts: {len(packages.dirs)} site-packages dir(s)" if packages else f"package contracts: {why_none(given)}")
    return packages


def _units_dump(report: Report, *, graph: bool, repo: Path, packages: Any = None, peers: bool = False) -> dict[str, Any]:
    """``--dump-units``: every unit (its place, kind, tokens, the spans it shows, what its budget cut, and its package
    contracts when asked for) and the changes no unit holds."""
    from code_intel.review.unit_pass import build_units

    made, skipped = build_units(report, graph=graph, repo=repo, packages=packages, peers=peers)
    rows = []
    for u in made:
        spans = u.spans() if hasattr(u, "spans") else []
        rows.append({"id": u.id, "kind": getattr(u, "kind", ""), "path": getattr(u, "path", ""), "qual": getattr(u, "qual", ""),
                     "span": list(getattr(u, "span", ()) or ()), "tokens": getattr(u, "tokens", 0),
                     "spans": [list(s) for s in spans], "cut": list(getattr(u, "cut", []) or []),
                     "contracts": getattr(u, "contracts", None)})
    return {"base": report.base_sha, "head": report.head_sha, "graph": graph, "peers": graph and peers, "units": rows,
            "skipped": [s if isinstance(s, dict) else getattr(s, "__dict__", str(s)) for s in skipped]}


def _unit_drafts(repo: Path, report: Report, backend: str, *, model: str, draws: int, log: Callable[[str], None],
                 graph: bool, packages: Any, peers: bool, alone: bool = True) -> Any:
    """The unit review's calls (:func:`code_intel.review.unit_pass.run`): its claims, records and calls, unverified.
    A unit review that cannot answer adds no claims and says why (``error``). *alone* (``--units-only``): the error output has it, as of a whole-change review,
    and the caller ends with it. Else the whole-change review covers the change by itself, and it is a note."""
    from code_intel.review import unit_pass
    from code_intel.review.backend import NoBackend, apart, export_tree, in_a_report, pick, pick_agent, pick_codex
    from code_intel.review.price import counted

    name = ""
    try:
        with tempfile.TemporaryDirectory(prefix="code-intel-review-head-") as head:
            if backend == "claude-agent":
                name, complete = pick_agent(export_tree(repo, report.head_sha, Path(head)))
            elif backend == "codex":
                name, complete = pick_codex(repo, report.head_sha, Path(head), note=False)
            else:
                name, complete = pick(backend)
            ran = unit_pass.run(report, counted(complete, _calls(report)), model, repo=repo, graph=graph, draws=draws, log=log,
                                packages=packages, peers=peers)
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: loud either way
        why = f"{type(exc).__name__}: {exc}"
        said = str(exc) if isinstance(exc, unit_pass.UnitsFailed) else in_a_report(exc) if alone else apart(exc)  # the words of its calls are told by now
        if alone:
            click.echo(f"Error: {exc}" if isinstance(exc, NoBackend) else f"Error: the unit review failed ({why})", err=True)
        else:
            report.notes.append(f"UNIT REVIEW FAILED: no unit's claims are added ({said[:300]}); the whole-change review stands alone")
        failed = exc.run if isinstance(exc, unit_pass.UnitsFailed) else unit_pass.UnitRun()  # its calls still count
        failed.error, failed.backend = said[:300], name
        return failed
    ran.backend = name
    if ran.failed:  # never refused for one unit: the review goes on, and says which units it could not read
        shown = "; ".join(f"{f['unit']}: {f['reason'][:160]}" for f in ran.failed[:3])
        report.notes.append(f"UNIT REVIEW: {len(ran.failed)} unit(s) left out, no answer after a retry ({shown})")
    return ran


def _record_units(report: Report, ran: Any) -> None:
    """The unit review's stats when its findings joined the whole-change review: no verify calls of its own (the
    whole-change cross-check checked them), and ``added`` says so."""
    from code_intel.review import unit_pass

    unit_pass.record(report, ran, [], graph=True, verify_calls=0)
    report.stats["unit_review"]["added"] = True


def _unit_answer(repo: Path, report: Report, backend: str, *, model: str, draws: int, checker: str, graph: bool,
                 log: Callable[[str], None], packages: Any = None, peers: bool = False, said: str = "",
                 asked: Callable[[], PullRequest | None] | None = None, whole: Callable[[], tuple[str, Drafts]] | None = None,
                 left: str = "") -> Answer:
    """``--units``: one model call per unit (:mod:`code_intel.review.unit_pass`), the claims grounded as any model's
    (without the graph: on the diff alone, as the plain control), then one verify call per finding by the other
    family. A model that cannot answer is an error, as in a whole-change review. *whole*: asks about the whole change meanwhile, where the units
    leave something out, in the files that *left* names. Its claims join theirs, and each has its own check; then the checker says which of them are one failure
    (:func:`code_intel.review.crosscheck.each_once`). Where one of the two gets no answer, what the other found stands in a review that is incomplete."""
    from code_intel.review import unit_pass
    from code_intel.review.around import Unanswered
    from code_intel.review.backend import NoBackend, checking
    from code_intel.review.crosscheck import each_once
    from code_intel.review.issues import answer
    from code_intel.review.latency import meanwhile
    from code_intel.review.linemap import git_diff
    from code_intel.review.llm import diff_text

    units = functools.partial(_unit_drafts, repo, report, backend, model=model, draws=draws, log=log, graph=graph, packages=packages, peers=peers)
    name, drafts = "", None
    if whole is not None:
        units = click.get_current_context().with_resource(meanwhile(units))
        try:
            name, drafts = whole()
        except Unanswered as exc:
            report.problems.append(f"no model has read all of the change in {left}: asked about the whole change, it gave no answer: {exc.told}")
            click.echo(f"Error: asked about the whole change, the model gave no answer ({exc})", err=True)
    ran = units()
    if ran.error:  # no unit got an answer, and the error output says why
        if drafts is None:
            sys.exit(2)
        report.problems.append("no unit got an answer, and the error output has the reason: only the question about the whole change did")
    read = bool(ran.units) and not ran.error
    name, diff = ran.backend or name, None if graph else git_diff(repo, report.base_sha, report.head_sha)
    how = "units" if drafts is None else "units and the whole change" if read else "the whole change"
    how += "" if graph else ", no graph context"
    result = answer(report, ran.issues + (drafts.issues if drafts else []), model=f"{model} via {name} ({how})", plain=not graph, diff=diff)
    if not read and not (drafts and drafts.asked):
        result.read = "none" if drafts else "nobody"
    _leave_out(repo, report, result, said, asked, backend, model)
    check = None
    if checker != "none":
        try:
            check = checking(checker, "codex" if backend == "codex" else "claude", _calls(report))
        except NoBackend:
            check = None
    records: list[dict[str, Any]] = []
    if check is None:
        result.unchecked = "no verify: " + ("--checker none" if checker == "none" else "no model family is available")
    else:
        kept, records = unit_pass.verify(repo, report, result.issues, ran.units, check.complete, check.model, graph=graph)
        found = [*result.pre_existing, *kept]
        if ran.issues and drafts and drafts.issues and len(found) > 1:  # neither answer knew of the other, so both can name one failure
            once, why = each_once(repo, report, found, check.complete, check.model, diff_text(repo, report.base_sha, report.head_sha))
            result.repeats += len(found) - len(once)
            if why:
                result.notes.append(f"nobody has looked whether two of the issues are one: {why}")
            found = once
        result.issues = [i for i in found if i.proof != "pre-existing"]
        result.pre_existing = [i for i in found if i.proof == "pre-existing"]  # the bugs already there, apart
        _checked_by(report, result, check)
    unit_pass.record(report, ran, records, graph=graph, verify_calls=sum(r["outcome"] != "graph" for r in records))
    return result


def _check(repo: Path, report: Report, answer: Answer, name: str | None, *, reviewer: str = "claude", none: str = "") -> None:
    """Stage 4: the other model family confirms or rejects each candidate (:mod:`code_intel.review.crosscheck`).
    *name* None: no model ran (``--no-model``), so there is nothing to check. *reviewer*: the family that wrote the
    issues (``codex`` for ``--backend codex``); the checker is the other one. *none*: why nobody
    checks them, for the reader, when *name* is ``none``."""
    if name is None:
        return
    from code_intel.review.backend import NoBackend, checking
    from code_intel.review.crosscheck import crosscheck, unchecked
    from code_intel.review.llm import diff_text

    try:
        check = checking(name, reviewer, _calls(report))
    except NoBackend as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    if check is None:
        why = none if name == "none" else "no model family is available to check them"
        answer.checked(unchecked(report, answer.issues, why))
        return
    done = crosscheck(repo, report, answer.issues, check.complete, check.model, diff_text(repo, report.base_sha, report.head_sha))
    _checked_by(report, answer, check, done)


def _checked_by(report: Report, answer: Answer, check: Any, done: Any = None) -> None:
    """Record who checked: ``checked_by`` names each family that answered, ``stats.checker`` counts its calls, and a
    same-family check is said in the notes (it is weaker than a cross-family one)."""
    if done is not None:
        if not done.error:
            done.by = check.model
        answer.checked(done)
    else:
        answer.checked_by = check.model
    report.stats["checker"] = check.stats()
    if check.calls["same"]:
        answer.notes.insert(0, f"CHECKED BY THE SAME MODEL FAMILY for {check.calls['same']} call(s): {check.why}")


def _checkers(name: str, model: str, backend: str) -> Any:
    """``--verify``'s stage 4: for a finding's family, ``(complete, model)`` of the model that checks it. ``auto``: the
    other family (Claude checks an OpenAI-family finding, Codex checks the rest); ``codex`` / ``claude``: that one for
    all. A checker that is needed and missing stops the review with the reason (exit 2). Each is named on stderr when it is
    chosen, which is before any of them is asked."""
    from code_intel.review.backend import CLAUDE_MODEL, CODEX_MODEL, NoBackend, codex_complete, gets_it, login_out, pick

    told: set[str] = set()

    def get(who: str) -> tuple[Any, str]:
        try:
            if who == "claude":  # with --backend codex, *model* is the codex one: Claude checks with its own
                at, complete = pick("claude" if backend in ("auto", "claude-agent", "codex") else backend)
                by = CLAUDE_MODEL if backend == "codex" else model
            elif shutil.which("codex") is None:
                raise NoBackend("checking a finding needs the codex CLI on PATH; --checker none skips stage 4")
            elif why := login_out():
                raise NoBackend(f"{why}; --checker claude has Claude check it, where it is installed, and --checker none skips stage 4")
            else:
                at, complete, by = "codex", codex_complete, CODEX_MODEL
        except NoBackend as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(2)
        if who not in told:
            told.add(who)
            click.echo("Note: " + gets_it(at, by, "checks the findings and gets this change"), err=True)
        return complete, by

    forced = name if name in ("codex", "claude") else None
    return lambda family: get(forced or ("claude" if family == "openai" else "codex"))


def _exit_on(fail_on: str, report: Report, answer: Answer) -> None:
    """Exit 1 when an issue as severe (high / medium / low) or as well proven (blocker / major / minor) as *fail_on*, or a graph
    finding (error / warning), remains, or an error that the checks prove and the agent said nothing of; 2 when a part of the change was not
    read, whatever was found in the others. One that nobody
    graded can be as severe as any, so it counts; one that is older than the change does not. A change that is too large for one review
    was reviewed, and says so: that alone is 2 only for who asks with *fail_on*, for a gate does not open for what nobody read."""
    from code_intel.review.issues import PROOFS

    if any(problem not in answer.too_large for problem in report.problems):
        _exit_if_incomplete(report)
    if fail_on in HOW_BAD or fail_on in PROOFS:

        def counts(i: Issue) -> bool:
            if i.older:
                return False
            if fail_on in PROOFS:
                return PROOFS.index(i.proof) <= PROOFS.index(fail_on)
            return i.severity == UNGRADED or HOW_BAD.index(i.severity) <= HOW_BAD.index(fail_on)

        hit = any(map(counts, answer.issues))
        # a gate is not opened by the text of whoever stands before it, unless the one who set it asks for that text
        shut = [a.issue for a in answer.accepted if answer.pull_request and counts(a.issue)]
        if shut and not hit:
            places = ", ".join(f"{i.path}:{i.line}" for i in shut)
            click.echo(f"--fail-on {fail_on}: {places} is left out, since #{answer.pull_request} accepts it, and still counts here. Give the "
                       "text with --description FILE, and it does not", err=True)
        meant = [(a.issue, a.at) for a in answer.meant if counts(a.issue)]
        if meant and not hit:
            places = ", ".join(f"{i.path}:{i.line} (by {at if at != 'description' else 'its description'})" for i, at in meant)
            click.echo(f"--fail-on {fail_on}: {places} is left out, since the change itself says that it is meant, and still counts here", err=True)
        # what code-intel's own check proves is no issue before the agent has looked at it, but a gate does not open for what it did not look at
        silent = [i for i in answer.unanswered if counts(i)]
        if silent and not hit:
            named = "; ".join(f"{i.path}:{'b' if i.side else ''}{i.line} {i.what}" for i in silent)
            click.echo(f"--fail-on {fail_on}: code-intel's own checks find an error that the agent did not answer, and it counts here: {named}", err=True)
        hit = hit or bool(shut) or bool(meant) or bool(silent)
    else:
        hit = fail_on != "never" and any(SEVERITIES.index(f.severity) <= SEVERITIES.index(fail_on) for f in report.findings)
    if hit:
        sys.exit(1)
    if answer.too_large and fail_on != "never":
        click.echo(f"Error: --fail-on {fail_on} does not pass a change of which a part was not read: split it, or let one review read more, with "
                   "`[review] most_lines` in .code-intel.toml", err=True)
        sys.exit(2)


def _reach_peers(
    report: Report, tokens: int, sections: tuple[str, ...], order: str, packages: Any, peers: bool
) -> tuple[str, str | None]:
    """The reach context and, with *peers*, the peers block it starts with (:mod:`code_intel.review.peers`), whose text
    is also returned alone (the JSON's ``peers``: "" when it found nothing, None when not asked)."""
    block = _peers_section(report) if peers else None
    text = _reach(report, tokens, sections=sections, order=order, packages=packages, extra=(block,) if block else ())
    return text, (block.text if block else None)


def _peers_section(report: Report) -> Section | None:
    from code_intel.review.context_sections import PEERS, Section
    from code_intel.review.peers import section

    if report.context is None:
        return None
    t0 = time.monotonic()
    text, files = section(report.context)
    return Section(PEERS, text, files, secs=round(time.monotonic() - t0, 3))


def _peers_key(block: str | None, with_reach: bool) -> dict[str, str | None]:
    """The JSON's ``peers`` key, beside ``reach`` (asked with --reach), whose text starts with the same block."""
    return {"peers": block if with_reach else None}


def _reach(
    report: Report,
    tokens: int,
    *,
    sections: tuple[str, ...] = (),
    order: str = "nearest",
    packages: Any = None,
    extra: Sequence[Section] = (),
) -> str:
    """The reach context, in *order*; with *sections* (and *extra*, sections built before), theirs go first, and the
    files they name are recorded for the verifier."""
    from code_intel.review.reach import reach_context

    if report.context is None:
        return ""
    rank = None
    if order == "facts":
        from code_intel.review.slices import describe, fact_rank

        rank = fact_rank(report)
        report.stats["reach_order"] = describe(report, rank)  # its own key: stats.evidence is the facts block's
    if not sections and not extra:
        return reach_context(report.context, tokens, rank=rank)
    from code_intel.review import context_sections

    built = context_sections.build(report.context, sections, packages) + list(extra)
    text = reach_context(report.context, tokens, sections=built, rank=rank)
    context_sections.record(report.stats, built)
    return text


def _context(report: Report) -> str | None:
    from code_intel.review.pack import pack_context

    return pack_context(report, report.context) if report.context is not None else None


def _llm_pass(repo: Path, report: Report, log: Callable[[str], None], *, model: str, reach: str,
              max_findings: int | None, draws: int) -> None:
    from code_intel.extras import MissingExtraError
    from code_intel.review.around import Unanswered
    from code_intel.review.backend import UnreadAnswer, is_a_stop, why_there_is_none
    from code_intel.review.llm import _anthropic_complete, llm_pass
    from code_intel.review.price import counted

    try:
        llm_pass(repo, report, model=model, reach=reach, max_findings=max_findings, draws=draws, log=log,
                 complete=counted(_anthropic_complete, _calls(report)))
    except MissingExtraError as exc:
        click.echo(f"Warning: LLM pass skipped ({exc})", err=True)
    except UnreadAnswer as exc:  # it was asked and it answered: without its answer the review is not what was asked for
        raise Unanswered(f"the LLM pass failed ({type(exc).__name__}: {exc})", [], told=_told(exc)) from exc
    except Exception as exc:  # Other model or network failure: the graph review stands on its own
        if is_a_stop(exc):
            raise Unanswered(why_there_is_none(exc), [], told=_told(exc)) from exc
        click.echo(f"Warning: LLM pass failed ({type(exc).__name__}: {exc})", err=True)


def _emit_verify(report: Report, findings: str, fmt: str, out_path: Path | None, repo: Path, checkers: Any = None) -> None:
    """Print the verdict on each of another reviewer's findings: grounding (:mod:`code_intel.review.verify`), then,
    with *checkers*, the other family's check (:func:`code_intel.review.crosscheck.recheck`)."""
    from code_intel.review.crosscheck import recheck
    from code_intel.review.llm import diff_text
    from code_intel.review.verify import claim_of, load_findings, verify_findings

    result = verify_findings(load_findings(findings), report, repo)
    if checkers is not None:
        result = recheck(result, repo, report, diff_text(repo, report.base_sha, report.head_sha), checkers)
    elif any(row.get("input_claim") for row in result["kept"]):
        result = recheck(result, repo, report, "", lambda _: None)
    if out_path is not None:
        out_path.write_text(json.dumps(result, indent=2) + "\n")
    if fmt == "json":
        click.echo(json.dumps(result, indent=2))
        return
    n = result["counts"]
    checked = (f" ({n['rejected']} disputed by the other family and ranked last, {n['pre_existing']} already there, "
               f"{n['unverified']} unverified)" if "rejected" in n else "")
    click.echo(f"Verified {n['findings']} finding(s): {n['kept']} kept, {n['dropped']} dropped{checked}.")
    for verdict in ("kept", "dropped"):
        for f in result[verdict]:
            c = claim_of(f, repo)
            click.echo(f"{verdict:<8}{c.path}:{c.line or ''}  {c.text[:90]}  ({f['verify']['reason']})")


# An optional text printed after the report, by its JSON key: (markdown heading, text-format heading)
_SECTIONS = {
    "context": ("\n### Graph context\n\n", "\nGraph context per changed symbol:\n"),
    "reach": ("\n### Code outside the diff\n\n", "\n"),
}


def _emit(report: Report, answer: Answer, fmt: str, out_path: Path | None, sections: dict[str, str | None]) -> None:
    """Print the review in *fmt*, ISSUES first, with the sections asked for (None: not asked), and write its JSON to
    *out_path*. The JSON leads with the answer (verdict, headline, issues) and keeps every key of the report.

    The JSON carries every section asked for, even empty; text and markdown print those of :data:`_SECTIONS` that are not empty."""
    from code_intel.review.render import render_answer, render_answer_markdown

    asked = {k: v for k, v in sections.items() if v is not None}
    data = _json(report, answer)
    if out_path is not None:
        _write(out_path, data, sections)
    if fmt == "json":
        _print(json.dumps(data | asked, indent=2))
        return
    markdown = fmt == "markdown"
    tail = "".join(heading[0 if markdown else 1] + f"{asked[k]}\n" for k, heading in _SECTIONS.items() if asked.get(k))
    _print((render_answer_markdown if markdown else render_answer)(report, answer) + tail, nl=markdown)


def _print(text: str, nl: bool = True) -> None:
    """Print a part of the review. A reader who has left (``| head``) ends neither the review nor its file, and the exit status stays the
    one of the gate."""
    try:
        click.echo(text, nl=nl)
    except BrokenPipeError:
        sys.stdout = PacifyFlushWrapper(sys.stdout)  # so that nothing is said, when the program ends, of what was not read


def _write(path: Path, data: dict[str, Any], sections: dict[str, str | None], note: str = "") -> None:
    """The review's JSON with the sections asked for, as a file; *note*: one more, for this file alone."""
    if note:
        data = data | {"notes": [*data["notes"], note]}
    path.write_text(json.dumps(data | {k: v for k, v in sections.items() if v is not None}, indent=2) + "\n")


def _filtered(report: Report, answer: Answer, min_severity: str, max_findings: int | None) -> Report:
    """The report's findings at *min_severity* and up, at most *max_findings* of them
    (:func:`code_intel.review.engine.filter_report`). A cut is said in the answer's notes too, which the JSON and the
    text show (the answer copied the report's notes before the cut), and counted in ``summary.findings_cut``."""
    from code_intel.review.engine import filter_report

    report = filter_report(report, min_severity, max_findings)
    if report.findings_cut:
        answer.notes.append(f"{report.findings_cut} lower-ranked finding(s) not shown (--max-findings {max_findings})")
    return report


def _json(report: Report, answer: Answer) -> dict[str, Any]:
    """The answer first (verdict, headline, issues, notes), then every key of the report (together ``code-intel.review/2``);
    with ``CODE_INTEL_REVIEW_CHECK_FACTS=1``, ``check_issues``: every check finding on a changed line, as an issue."""
    from code_intel.review.engine import with_the_checks
    from code_intel.review.facts import check_facts_on
    from code_intel.review.issues import check_issues

    report = with_the_checks(report)
    out = answer.to_dict() | {k: v for k, v in report.to_dict().items() if k != "notes"} | {"schema": ISSUES_SCHEMA}
    out["notes"] = [*out["notes"], *(note for note in report.not_seen if note not in out["notes"])]
    return out | ({"check_issues": [i.to_dict() for i in check_issues(report)]} if check_facts_on() else {})


def _check_facts(report: Report) -> None:
    """With ``CODE_INTEL_REVIEW_CHECK_FACTS=1``: every check finding on a changed line becomes a fact too (once all
    the findings are in: the rules and the description add theirs after the review), and the stats count them."""
    from code_intel.review.facts import check_facts, check_facts_on, merge, on_changed_lines

    if not check_facts_on():
        return
    found = check_facts(report.context, report.findings)
    report.facts = merge(report.facts, found)
    graph = sum(f.source == "graph" for f in report.findings)
    report.stats["check_facts"] = {"facts": len(found), "on_changed_lines": len(on_changed_lines(report.context, report.findings)), "checks": graph}


def _exit_if_nothing_to_review(report: Report, fmt: str, out_path: Path | None) -> None:
    """Exit 2 (an error), the report printed and each reason on stderr, when there is no change to review (an explicit
    range with no changes: a wrong base or head), before any model call: never a clean pass. A changed file the graphs
    lack is not such a reason: the review reads it from its diff and text (:attr:`Report.not_in_graph`)."""
    from code_intel.review.issues import answer

    if not report.problems:
        return
    nothing = answer(report)
    nothing.read = "none"
    _emit(report, nothing, fmt, out_path, {})
    _exit_if_incomplete(report)


def _exit_if_incomplete(report: Report) -> None:
    for problem in report.problems:
        click.echo(f"Error: incomplete review: {problem}", err=True)
    if report.problems:
        sys.exit(2)


@click.command("review-context", epilog=_RANGE_HELP + " With none given, RANGE is read from CODE_INTEL_REVIEW_RANGE.")
@click.argument("range_spec", metavar="[RANGE]", required=False, envvar="CODE_INTEL_REVIEW_RANGE")
@click.option("--repo", default=".", show_default=True, help="The repository, or a folder in it: the whole change is reviewed")
@click.option("--tokens", type=int, default=12_000, show_default=True, help="Token budget for the flags and their code")
@click.option("--flag", "flag_id", default=None, help="One flag's context alone (its id), a page at a time")
@click.option("--page", type=int, default=1, show_default=True, help="With --flag: which page of its context")
@click.option("--format", "fmt", type=click.Choice(["json", "markdown"]), default="json", show_default=True,
              help="json (schema code-intel.review-context/1) for a tool or a model; markdown to read")
@click.option("--all", "every", is_flag=True, default=False,
              help="Every flag with all its context, no budget: the file `code-intel serve --review-context` pages from")
@click.option("--cache/--no-cache", default=True, show_default=True,
              help="Reuse graph snapshots of unchanged trees (in <repo>/.code-intel/review-cache)")
@click.option("--peers/--no-peers", "peers", default=False, show_default=True,
              help="After the flags, the peers and contracts of the change, as `code-intel review --peers` shows them: "
                   "the contracts of the repository's functions it calls, how other code calls them, and the other "
                   "code that reads or writes the data it touches (the JSON's peers key). Off until an A/B measures "
                   "it, as in review")
def review_context_command(range_spec: str | None, repo: str, tokens: int, flag_id: str | None, page: int, fmt: str,
                           every: bool, cache: bool, peers: bool = False) -> None:
    """Every flag code-intel raises about a change, each with its proof and the code behind it (in the change and
    outside it), ranked within a token budget, in one call and with no model: what a model reviewing the change reads
    first. A flag's 'more' names the calls that show what did not fit. The review skill runs it with no RANGE when it
    loads, so a harness or a user sets the change's range in CODE_INTEL_REVIEW_RANGE."""
    from code_intel.review.review_context import build, markdown

    if every and flag_id is not None:
        raise click.UsageError("--all writes every flag whole; it takes no --flag")
    report = _review(_top(repo), range_spec, cache=cache, graphs=True, log=lambda _m: None)
    out = build(report, tokens=tokens, flag=flag_id, page=page, every=every, peers=peers)
    click.echo(json.dumps(out, indent=1) if fmt == "json" else markdown(out))


@click.command("review-findings")
@click.option("--findings", "path", type=click.Path(dir_okay=False, path_type=Path), envvar="CODE_INTEL_REVIEW_FINDINGS",
              default=None, help="A stored `code-intel review --format json` output, or a list of its issues "
              "[env: CODE_INTEL_REVIEW_FINDINGS]")
@click.option("--format", "fmt", type=click.Choice(["markdown", "json"]), default="markdown", show_default=True,
              help="markdown for a model to answer; json (schema code-intel.review-findings/1) for a harness")
def review_findings_command(path: Path | None, fmt: str) -> None:
    """code-intel's own review findings for a change, numbered F1, F2, ... in the review's order, so a model reviewing
    the change answers each one. With no file it says none were given (exit 0); a file it cannot read exits 2."""
    from code_intel.review import stored_findings

    try:
        rows = stored_findings.numbered(stored_findings.load(path)) if path is not None else None
    except (OSError, ValueError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    out = stored_findings.as_json(rows)
    click.echo(json.dumps(out, indent=1) if fmt == "json" else stored_findings.markdown(rows))


@click.command("review-blast", epilog=_RANGE_HELP)
@click.argument("range_spec", metavar="[RANGE]", required=False)
@click.option("--repo", default=".", show_default=True, help="The repository, or a folder in it: the whole change is reviewed")
@click.option("--findings", "path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True,
              help="A stored review output (any top-level list of findings with a path and line), or a list of them")
@click.option("--cache/--no-cache", default=True, show_default=True,
              help="Reuse graph snapshots of unchanged trees (in <repo>/.code-intel/review-cache)")
@click.option("--format", "fmt", type=click.Choice(["json"]), default="json", show_default=True,
              help="json: the stored output as it was, each finding with its `blast`")
def review_blast_command(range_spec: str | None, repo: str, path: Path, cache: bool, fmt: str) -> None:
    """Print the stored findings with each one's blast radius added (``blast``: the callers, entry points, tests and
    data paths its changed symbol reaches), from the change's graphs and with no model. The file itself is not
    changed, and nothing else in what is printed differs from it."""
    from code_intel.review.blast import blast_all

    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        click.echo(f"Error: {path} is not JSON: {exc}", err=True)
        sys.exit(2)
    lists = [data] if isinstance(data, list) else [v for v in data.values() if _findings(v)] if isinstance(data, dict) else []
    report = _review(_top(repo), range_spec, cache=cache, graphs=True, log=lambda _m: None)
    every = [f for found in lists for f in found if isinstance(f, dict)]
    for finding, radius in zip(every, blast_all(report, every), strict=True):
        finding["blast"] = radius.to_dict()
    click.echo(json.dumps(data, indent=1))


def _findings(value: object) -> bool:
    """A list of findings: dicts that name a path."""
    return isinstance(value, list) and bool(value) and all(isinstance(f, dict) and "path" in f for f in value)


def add_review_option(setup: click.Command) -> None:
    """``code-intel setup --review``. ``setup`` itself stays unaware of the review pack."""
    inner = setup.callback
    assert inner is not None, "the setup command has a callback"
    setup.params.append(click.Option(
        ["--review"], is_flag=True, default=False,
        help="Also install the code-intel-review skill and its reviewer agents into .claude/ (Claude Code), and serve "
        "every tool they call (--tools all, unless --tools is given)"))

    @functools.wraps(inner)
    def callback(*args, review: bool = False, **kwargs):
        refused = False
        if review:
            from code_intel.review.install import REVIEW_TOOLS, install_review_pack

            kwargs["tools"] = kwargs.get("tools") or REVIEW_TOOLS

            repo = Path(kwargs.get("repo") or ".")
            dry = bool(kwargs.get("dry_run"))
            try:
                changes = install_review_pack(repo, dry_run=dry, remove=bool(kwargs.get("remove")))
            except ValueError as e:
                raise click.UsageError(str(e)) from e
            for ch in changes:
                click.echo(("[dry-run] " if dry else "") + ch.line(repo.resolve()))
            refused = any(ch.action == "refused" for ch in changes)
        result = inner(*args, **kwargs)  # the MCP registration and rules: the reviewers call those tools
        if refused:
            sys.exit(1)
        return result

    setup.callback = callback

