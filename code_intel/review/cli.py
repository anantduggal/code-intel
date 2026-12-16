"""``code-intel review [RANGE]``: review a change with the code graph."""

from __future__ import annotations

import json
import sys
from pathlib import Path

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
@click.option("--description", default=None, metavar="FILE",
              help="Also check this pull-request description against the diff ('-' reads stdin)")
@click.option("--out", "out_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="Also write the JSON report to this file")
@click.option("--verbose", is_flag=True, default=False)
def review_command(range_spec: str | None, repo: str, fmt: str, min_severity: str, max_findings: int, fail_on: str,
                   cache: bool, description: str | None, out_path: Path | None, verbose: bool) -> None:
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
    report = filter_report(report, min_severity, max_findings)
    data = report.to_dict()
    if out_path is not None:
        out_path.write_text(json.dumps(data, indent=2) + "\n")
    if fmt == "json":
        click.echo(json.dumps(data, indent=2))
    elif fmt == "markdown":
        click.echo(render_markdown(report))
    else:
        click.echo(render_text(report), nl=False)
    if fail_on != "never":
        floor = SEVERITIES.index(fail_on)
        if any(SEVERITIES.index(f.severity) <= floor for f in report.findings):
            sys.exit(1)


def register(cli: click.Group) -> None:
    """Add ``code-intel review`` to the main CLI (one call at the end of code_intel/cli.py, so the command lives here
    and cli.py stays free of per-feature code)."""
    cli.add_command(review_command)

