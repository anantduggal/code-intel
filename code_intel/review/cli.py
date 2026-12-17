"""``code-intel review [RANGE]``: review a change with the code graph."""

from __future__ import annotations

import functools
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from code_intel.qa.rules import check_rule_requirements
from code_intel.review.engine import _merge
from code_intel.review.model import SEVERITIES, Report

_RANGE_HELP = """RANGE: A..B (B against A), A...B (B against its merge base with A: what a PR shows), A (the working
tree against A), or nothing (uncommitted changes against HEAD)."""


@click.command("review", epilog=_RANGE_HELP)
@click.argument("range_spec", metavar="[RANGE]", required=False)
@click.option("--repo", default=".", show_default=True, help="Repository root")
@click.option("--format", "fmt", type=click.Choice(["text", "json", "markdown"]), default="text", show_default=True)
@click.option("--min-severity", type=click.Choice(list(SEVERITIES)), default="info", show_default=True,
              help="Leave out findings below this severity")
@click.option("--max-findings", type=int, default=50, show_default=True, help="Most findings to report (ranked)")
@click.option("--fail-on", type=click.Choice(["error", "warning", "never"]), default="never", show_default=True,
              help="Exit 1 when a finding of this severity (or worse) remains")
@click.option("--cache/--no-cache", default=True, show_default=True,
              help="Reuse graph snapshots of unchanged trees (in <repo>/.code-intel/review-cache)")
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
                   "changed symbols, nearest first, with line numbers (with --llm, the model gets it too)")
@click.option("--reach-tokens", type=int, default=8_000, show_default=True, help="Token budget for --reach")
@click.option("--verify", "verify_path", default=None, metavar="FILE",
              help="Instead of reviewing, check another reviewer's findings (JSON; '-' reads stdin) against the graph: "
                   "keep the ones it supports, drop the rest, each with a reason")
@click.option("--description", default=None, metavar="FILE",
              help="Also check this pull-request description against the diff ('-' reads stdin)")
@click.option("--rules", "with_rules", is_flag=True, default=False,
              help="Also note what the repository's own contributor rules (AGENTS.md, CONTRIBUTING, the PR template...; "
                   "read from the base side) ask for and the change does not do: tests, a changelog entry, "
                   "versionadded / versionchanged")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Also write the JSON report to this file")
@click.option("--verbose", is_flag=True, default=False)
def review_command(range_spec: str | None, repo: str, fmt: str, min_severity: str, max_findings: int, fail_on: str,
                   cache: bool, llm: bool, llm_model: str, llm_findings: int | None, llm_draws: int,
                   with_context: bool, with_reach: bool, reach_tokens: int, verify_path: str | None,
                   description: str | None, with_rules: bool, out_path: Path | None, verbose: bool) -> None:
    """Review a change: broken callers, removed-but-used symbols, signature drift, public API breaks, new dead
    code and untested hub changes, each with path:line evidence from the graph."""
    from code_intel.review.engine import filter_report, review

    repo_path = Path(repo).resolve()
    if not (repo_path / ".git").exists():
        click.echo(f"Error: {repo_path} is not a git repository.", err=True)
        sys.exit(2)
    log = (lambda m: click.echo(f"  {m}", err=True)) if verbose else (lambda _m: None)
    try:
        report = review(repo_path, range_spec, cache_dir=(repo_path / ".code-intel" / "review-cache") if cache else None,
                        log=log)
    except (ValueError, RuntimeError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    if verify_path:
        _emit_verify(report, click.open_file(verify_path).read(), fmt, out_path, repo_path)
        _exit_if_incomplete(report)  # a blind review's drops mean nothing
        return
    if description:
        from code_intel.review.describe import check_description, parse

        desc = parse(click.open_file(description).read(), description)
        report.findings = _merge(report.findings + check_description(report, desc, repo=repo_path))
    if with_rules and report.context is not None:

        report.findings = _merge(report.findings + check_rule_requirements(report.context))
    reach = _reach(report, reach_tokens) if with_reach else None
    if llm:
        _llm_pass(repo_path, report, log, model=llm_model, reach=reach or "", max_findings=llm_findings,
                  draws=llm_draws)
    report = filter_report(report, min_severity, max_findings)
    _emit(report, fmt, out_path, {"context": _context(report) if with_context else None, "reach": reach})
    _exit_if_incomplete(report)
    if fail_on != "never":
        floor = SEVERITIES.index(fail_on)
        if any(SEVERITIES.index(f.severity) <= floor for f in report.findings):
            sys.exit(1)


def _reach(report: Report, tokens: int) -> str:
    from code_intel.review.reach import reach_context

    return reach_context(report.context, tokens) if report.context is not None else ""


def _context(report: Report) -> str | None:
    from code_intel.review.pack import pack_context

    return pack_context(report, report.context) if report.context is not None else None


def _llm_pass(repo: Path, report: Report, log: Callable[[str], None], *, model: str, reach: str,
              max_findings: int | None, draws: int) -> None:
    from code_intel.extras import MissingExtraError
    from code_intel.review.llm import llm_pass

    try:
        llm_pass(repo, report, model=model, reach=reach, max_findings=max_findings, draws=draws, log=log)
    except MissingExtraError as exc:
        click.echo(f"Warning: LLM pass skipped ({exc})", err=True)
    except Exception as exc:  # noqa: BLE001 -- any model or network failure: the graph review stands on its own
        click.echo(f"Warning: LLM pass failed ({type(exc).__name__}: {exc})", err=True)


def _emit_verify(report: Report, findings: str, fmt: str, out_path: Path | None, repo: Path) -> None:
    """Print the verdict on each of another reviewer's findings (:mod:`code_intel.review.verify`)."""
    from code_intel.review.verify import claim_of, load_findings, verify_findings

    result = verify_findings(load_findings(findings), report, repo)
    if out_path is not None:
        out_path.write_text(json.dumps(result, indent=2) + "\n")
    if fmt == "json":
        click.echo(json.dumps(result, indent=2))
        return
    n = result["counts"]
    click.echo(f"Verified {n['findings']} finding(s) against the graph: {n['kept']} kept, {n['dropped']} dropped.")
    for verdict in ("kept", "dropped"):
        for f in result[verdict]:
            c = claim_of(f, repo)
            click.echo(f"{verdict:<8}{c.path}:{c.line or ''}  {c.text[:90]}  ({f['verify']['reason']})")


# An optional text printed after the report, by its JSON key: (markdown heading, text-format heading)
_SECTIONS = {
    "context": ("\n### Graph context\n\n", "\nGraph context per changed symbol:\n"),
    "reach": ("\n### Code outside the diff\n\n", "\n"),
}


def _emit(report: Report, fmt: str, out_path: Path | None, sections: dict[str, str | None]) -> None:
    """Print *report* in *fmt* with the sections asked for (None: not asked), and write its JSON to *out_path*.

    The JSON carries every section asked for, even empty; text and markdown print only the non-empty ones."""
    from code_intel.review.render import render_markdown, render_text

    asked = {k: v for k, v in sections.items() if v is not None}
    data = report.to_dict() | asked
    if out_path is not None:
        out_path.write_text(json.dumps(data, indent=2) + "\n")
    if fmt == "json":
        click.echo(json.dumps(data, indent=2))
        return
    markdown = fmt == "markdown"
    tail = "".join(_SECTIONS[k][0 if markdown else 1] + f"{v}\n" for k, v in asked.items() if v)
    click.echo((render_markdown(report) if markdown else render_text(report)) + tail, nl=markdown)


def _exit_if_incomplete(report: Report) -> None:
    """Exit 2 (an error), each reason on stderr, when the review could not see the change: never a clean pass."""
    for problem in report.problems:
        click.echo(f"Error: incomplete review: {problem}", err=True)
    if report.problems:
        sys.exit(2)


def register(cli: click.Group) -> None:
    """Add ``code-intel review`` and ``code-intel setup --review`` to the main CLI.

    One call at the end of code_intel/cli.py, so this feature's code lives here and cli.py stays free of it. The
    ``--review`` option is attached to the existing ``setup`` command rather than written into it, for the same reason:
    ``setup`` (code_intel/agent/setup.py) stays unaware of the review pack."""
    cli.add_command(review_command)
    setup = cli.commands.get("setup")
    if setup is not None and setup.callback is not None and not any(p.name == "review" for p in setup.params):
        _add_review_option(setup, setup.callback)


def _add_review_option(setup: click.Command, inner: Callable[..., Any]) -> None:
    setup.params.append(click.Option(
        ["--review"], is_flag=True, default=False,
        help="Also install the code-intel-review skill and its reviewer agents into .claude/ (Claude Code)"))

    @functools.wraps(inner)
    def callback(*args, review: bool = False, **kwargs):
        refused = False
        if review:
            from code_intel.review.install import install_review_pack

            repo = Path(kwargs.get("repo") or ".")
            dry = bool(kwargs.get("dry_run"))
            changes = install_review_pack(repo, dry_run=dry, remove=bool(kwargs.get("remove")))
            for ch in changes:
                click.echo(("[dry-run] " if dry else "") + ch.line(repo.resolve()))
            refused = any(ch.action == "refused" for ch in changes)
        result = inner(*args, **kwargs)  # the MCP registration and rules: the reviewers call those tools
        if refused:
            sys.exit(1)
        return result

    setup.callback = callback

