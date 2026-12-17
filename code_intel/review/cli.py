"""``code-intel review [RANGE]``: review a change with the code graph."""

from __future__ import annotations

import functools
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click

from code_intel.review.model import SEVERITIES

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
@click.option("--context", "with_context", is_flag=True, default=False,
              help="Also print the graph context per changed symbol: signature before/after, callers with their "
                   "lines (marked when outside the diff), tests, the hunk (what a reviewer or a model reads)")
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
                   cache: bool, llm: bool, llm_model: str, with_context: bool, description: str | None, with_rules: bool,
                   out_path: Path | None, verbose: bool) -> None:
    """Review a change: broken callers, removed-but-used symbols, signature drift, public API breaks, new dead
    code and untested hub changes, each with path:line evidence from the graph."""
    from code_intel.review.engine import filter_report, review
    from code_intel.review.render import render_markdown, render_text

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
    if description:
        from code_intel.review.describe import check_description, parse
        from code_intel.review.engine import _merge

        desc = parse(click.open_file(description).read(), description)
        report.findings = _merge(report.findings + check_description(report, desc, repo=repo_path))
    if with_rules and report.context is not None:
        from code_intel.qa.rules import check_rule_requirements
        from code_intel.review.engine import _merge

        report.findings = _merge(report.findings + check_rule_requirements(report.context))
    if llm:
        from code_intel.extras import MissingExtraError
        from code_intel.review.llm import llm_pass

        try:
            llm_pass(repo_path, report, model=llm_model, log=log)
        except MissingExtraError as exc:
            click.echo(f"Warning: LLM pass skipped ({exc})", err=True)
        except Exception as exc:  # noqa: BLE001 -- any model or network failure: the graph review stands on its own
            click.echo(f"Warning: LLM pass failed ({type(exc).__name__}: {exc})", err=True)
    report = filter_report(report, min_severity, max_findings)
    data = report.to_dict()
    context = ""
    if with_context and report.context is not None:
        from code_intel.review.pack import pack_context

        context = pack_context(report, report.context)
        data["context"] = context
    if out_path is not None:
        out_path.write_text(json.dumps(data, indent=2) + "\n")
    if fmt == "json":
        click.echo(json.dumps(data, indent=2))
    elif fmt == "markdown":
        click.echo(render_markdown(report) + (f"\n### Graph context\n\n{context}\n" if context else ""))
    else:
        click.echo(render_text(report) + (f"\nGraph context per changed symbol:\n{context}\n" if context else ""),
                   nl=False)
    if fail_on != "never":
        floor = SEVERITIES.index(fail_on)
        if any(SEVERITIES.index(f.severity) <= floor for f in report.findings):
            sys.exit(1)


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

