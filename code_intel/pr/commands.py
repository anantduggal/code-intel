"""``code-intel pr`` (the pull-request comment) and ``code-intel prepush`` (the same report, locally, before you push).

``pr`` reads the pull request from ``$GITHUB_EVENT_PATH`` (or ``--base``/``--head``), builds the diff report on the
graph, renders the sticky comment and, with ``--post``, creates or edits it in place. Without ``--post`` it is a
dry run: it prints the comment it would post. It also writes the comment to ``$GITHUB_STEP_SUMMARY`` when set, so a
fork's read-only token still leaves the report in the job summary.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from code_intel.cli_graph.commands import _DEFAULT_DB, open_graph
from code_intel.for_others import for_others
from code_intel.freshness.ask import from_the_code_as_it_is
from code_intel.gitref import NO_COMMIT, target_branch
from code_intel.mcp.formatting import with_values
from pipeline.git_head import no_commit_yet

if TYPE_CHECKING:
    from code_intel.pr.github import GitHub, PullRequestEvent


def _transport() -> Any:
    """HTTP transport for the GitHub client: None (the network) except in tests, which patch this."""
    return None


# error / warning: findings of the graph checks (code_intel.review.findings) at that severity or worse
FAIL_ON = ("none", "removed-referenced", "will-break-outside", "new-dead", "untested-hub", "error", "warning")


def _git(repo: str, *args: str) -> str:
    try:
        proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def default_base(repo: str) -> str:
    """The branch that a local report compares against."""
    if target := target_branch(repo):
        return target
    raise click.UsageError(NO_COMMIT if no_commit_yet(repo) else "no base branch found (tried origin/HEAD, main, master): pass --base")


def _graph_sha(db: str) -> str | None:
    """The commit the graph was built at: "" before the first commit, None when nothing says."""
    try:
        from code_intel.freshness.revisions import graph_dir

        return json.loads((graph_dir(db) / "manifest.json").read_text()).get("be_commit_sha")
    except (OSError, ValueError):
        return None


def _outside(callers: list[dict[str, Any]]) -> tuple[int, str]:
    """Who breaks, and of whom nobody can tell whether they still fit: how many, and the words behind that number."""
    red, unread = sum(x["tier"] == "will_break" for x in callers), sum(x["unread"] for x in callers)
    other = sum(x["tier"] == "may_not_fit" and not x["unread"] for x in callers)
    open_ones = "that nobody can tell to fit"
    said = f"that will break, and {unread} {open_ones}" if red and unread else "that will break" if red else open_ones
    return red or unread, f"callers outside the diff {said}" + (f" ({other} more may not fit)" if other else "")


def failures(report: dict[str, Any], fail_on: tuple[str, ...]) -> list[str]:
    c = report["counts"]
    checks = {
        "removed-referenced": (c.get("removed_referenced", 0), "removed symbols still referenced"),
        "will-break-outside": _outside(report["outside_callers"]),
        "new-dead": (c.get("new_dead", 0), "new dead symbols"),
        "untested-hub": (c.get("untested_hubs", 0), "hubs changed with no test reaching them"),
    }
    from code_intel.review.findings import failures as check_failures

    return [f"{n} {what}" for key, (n, what) in checks.items() if key in fail_on and n] + check_failures(report, fail_on)


@click.command("pr")
@click.option(
    "--event", "event_path", envvar="GITHUB_EVENT_PATH", default=None, help="pull_request event payload (default $GITHUB_EVENT_PATH)"
)
@click.option("--base", default=None, help="Base ref or sha (default: the event's base, else main)")
@click.option("--head", default=None, help="Head ref or sha (default: the event's head, else HEAD)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph built at the head")
@click.option("--repo", default=".", show_default=True, help="Repository checkout (with both commits fetched)")
@click.option("--post", is_flag=True, default=False, help="Create or update the comment (else: dry run, print it)")
@click.option(
    "--review",
    "with_review",
    is_flag=True,
    default=False,
    help="Also post the report's findings as one GitHub review, inline on the changed lines",
)
@click.option(
    "--review-event",
    type=click.Choice(["comment", "request-changes"]),
    default="comment",
    show_default=True,
    help="request-changes: block the merge when a new finding is an error",
)
@click.option(
    "--resolve-fixed/--keep-fixed",
    default=True,
    show_default=True,
    help="With --review: resolve the thread of a finding this push no longer has, reopen one that is back",
)
@click.option("--token", envvar="GITHUB_TOKEN", default=None, help="Token for --post (default $GITHUB_TOKEN)")
@click.option("--gh-repo", envvar="GITHUB_REPOSITORY", default=None, help="owner/name (default: from the event)")
@click.option("--api-url", envvar="GITHUB_API_URL", default=None, help="GitHub API root (default api.github.com)")
@click.option("--server-url", envvar="GITHUB_SERVER_URL", default="https://github.com", help="For links to code")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Also write the markdown here")
@click.option(
    "--previous",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="An earlier run's comment (its --output file): say what changed since it. With --post the sticky "
    "comment on the pull request is read instead",
)
@click.option("--note", default="", help="Extra footer text (e.g. how the graph was built)")
@click.option("--depth", default=3, show_default=True, help="Dependency hops to follow")
@click.option("--fail-on", "fail_on", multiple=True, type=click.Choice(FAIL_ON), help="Exit 1 when the report has these")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the report as JSON instead")
@click.option(
    "--checks/--no-checks",
    default=True,
    show_default=True,
    help="Also run the graph checks on both sides of the diff: broken calls, removed-but-used symbols, "
    "API breaks, override drift, flipped conditions, new dead code (docs/review.md)",
)
@from_the_code_as_it_is
def pr(
    event_path: str | None,
    base: str | None,
    head: str | None,
    db: str,
    repo: str,
    post: bool,
    token: str | None,
    gh_repo: str | None,
    api_url: str | None,
    server_url: str,
    output: Path | None,
    note: str,
    depth: int,
    fail_on: tuple[str, ...],
    as_json: bool,
    checks: bool = True,
    with_review: bool = False,
    review_event: str = "comment",
    resolve_fixed: bool = True,
    previous: Path | None = None,
) -> None:
    """The pull-request report: changed symbols, blast radius, callers outside the diff, dead code, hubs, tests.

    In GitHub Actions it reads the pull request from the event; locally pass --base/--head (a dry run unless
    --post). The comment is sticky: each push edits the same comment.
    """
    from code_intel.pr.github import GitHubError, GitHubUnavailable, NotTold

    target = _target(event_path, base, head, repo, gh_repo)
    problem: GitHubError | GitHubUnavailable | None = None
    unknown: NotTold | None = None
    with for_others(Path(repo), db, "the report is made") as handed:
        report, report_ms = _build(str(handed.db), str(handed.repo), target, depth, checks)
        client = _client(post, target.number, target.gh_repo, token, api_url)
        if client is not None:
            click.get_current_context().call_on_close(client.close)
        try:
            last = _last_comment(client, target.number, previous)
        except NotTold as exc:
            unknown, last = exc, None
        except (GitHubError, GitHubUnavailable) as exc:
            problem, last = exc, None
        body = _comment(report, report_ms, str(handed.db), target, last, note, server_url, quiet=as_json,
                        lookup_failed=problem is not None or unknown is not None)
        # Read again rather than threaded out of build_report: only --review pays for it (one `git diff`).
        diffs = _read_diff(str(handed.repo), target.spec) if with_review and problem is None else None
    _write_out(body, output)
    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
    elif not post:
        click.echo(body)
        if with_review:
            _print_review_plan(report, diffs)
    if unknown is not None:
        _warn(f"the comment was not updated ({unknown})")
    operation = "read the previous report"
    if post and problem is None:
        operation = "confirm delivery of the report or review"
        try:
            _post(client, target, None if unknown else body, report, diffs, review_event, resolve_fixed)
        except (GitHubError, GitHubUnavailable) as exc:
            problem = exc
    if (problem or unknown) and not (output or os.environ.get("GITHUB_STEP_SUMMARY") or as_json):
        click.echo(body)
    if problem is not None:
        if isinstance(problem, GitHubError) and problem.status in (403, 404):
            _warn(f"could not post the comment ({problem})")
        else:
            raise click.ClickException(f"could not {operation}: {problem}")
    failed = failures(report, fail_on)
    if failed:
        click.echo("code-intel: " + "; ".join(failed), err=True)
        sys.exit(1)


@dataclass
class _Target:
    """The two commits the report compares and the pull request it posts on."""

    base: str
    head: str
    head_sha: str
    gh_repo: str | None
    number: int | None
    event_file: str | None  # the event payload, when the file exists: the pull request's description is read from it

    @property
    def spec(self) -> str:
        return f"{self.base}...{self.head}"


def _target(event_path: str | None, base: str | None, head: str | None, repo: str, gh_repo: str | None) -> _Target:
    """The options first, then the pull_request event, then the defaults (origin's default branch, HEAD)."""
    event_file = _existing(event_path)
    event = _read_event(event_file, needed=not (base or head))
    base = base or event.base_sha or default_base(repo)
    head = head or event.head_sha or "HEAD"
    head_sha = _git(repo, "rev-parse", f"{head}^{{commit}}") or head  # ^{commit}: an annotated tag names a tag object
    return _Target(base, head, head_sha, event.repo or gh_repo, event.number or None, event_file)


def _existing(path: str | None) -> str | None:
    return path if path and Path(path).exists() else None


def _read_event(event_file: str | None, needed: bool) -> PullRequestEvent:
    """The pull_request event; an empty one when there is no event file, or it cannot be read and --base/--head
    stand in for it."""
    from code_intel.pr.github import PullRequestEvent, read_event

    if event_file:
        try:
            return read_event(event_file)
        except (ValueError, KeyError) as exc:
            if needed:
                raise click.UsageError(f"cannot read the pull request from {event_file}: {exc}") from exc
    return PullRequestEvent(number=0, base_sha="", head_sha="", repo="")


def _build(db: str, repo: str, target: _Target, depth: int, checks: bool) -> tuple[dict[str, Any], int]:
    """The report, with the graph checks unless --no-checks, and its time in ms (not the GitHub round trip)."""
    from code_intel.pr.diff import DiffError
    from code_intel.pr.report import build_report

    try:
        with open_graph(db) as adapter:
            t0 = time.perf_counter()
            report = build_report(adapter, repo, target.spec, depth=depth)
    except DiffError as exc:
        click.echo(f"Error: {exc}\n(fetch both commits: actions/checkout with fetch-depth: 0)", err=True)
        sys.exit(1)
    if checks:
        _attach_checks(report, db, repo, target)
    return report, round((time.perf_counter() - t0) * 1000)


def _attach_checks(report: dict[str, Any], db: str, repo: str, target: _Target) -> None:
    """The graph checks, told what the pull request says it does: its description, else its commit messages."""
    from code_intel.review.describe import from_commits, from_event
    from code_intel.review.findings import attach

    text = from_event(target.event_file) if target.event_file else ""
    source = "pull request" if text else "commit messages"
    text = text or from_commits(repo, _git(repo, "merge-base", target.base, target.head) or target.base, target.head)
    attach(report, repo, target.spec, description=text, description_source=source, db=db)


def _comment(
    report: dict[str, Any],
    report_ms: int,
    db: str,
    target: _Target,
    last: str | None,
    note: str,
    server_url: str,
    quiet: bool,
    lookup_failed: bool,
) -> str:
    """The sticky comment: the report, the line saying what moved since the last one, the state the next push reads,
    and the footer. Warns (unless quiet) when the graph was built at another commit than the head."""
    from code_intel.pr.markdown import render_markdown
    from code_intel.pr.since import read_state, since_line, state_comment

    since = "Could not read the previous report for comparison." if lookup_failed else since_line(read_state(last), report, target.head_sha)
    built = _graph_sha(db)
    if built is not None and target.head_sha and built != target.head_sha and not quiet:
        when = f"at {built[:8]}" if built else "before the first commit"
        click.echo(f"Warning: the graph was built {when}, not at the head {target.head_sha[:8]}.", err=True)
    return render_markdown(
        report,
        repo=target.gh_repo,
        head_sha=target.head_sha if target.gh_repo else None,
        server_url=server_url,
        footer=_footer(report, report_ms, built, note),
        state=state_comment(report, target.head_sha),
        since=since,
    )


def _footer(report: dict[str, Any], report_ms: int, built: str | None, note: str) -> str:
    changed = with_values(f"{report['counts']['changed']} changed symbols", report.get("fields") or [])
    parts = (
        f"code-intel · {changed} · {report_ms} ms",
        f"graph at `{built[:8]}`" if built else "graph from before the first commit" if built == "" else "",
        note,
        "updated in place on every push",
    )
    return " · ".join(x for x in parts if x)


def _write_out(body: str, output: Path | None) -> None:
    """--output, and the job summary when Actions sets $GITHUB_STEP_SUMMARY: a fork's read-only token still shows it."""
    from code_intel.pr.markdown import MARKER

    if output:
        output.write_text(body)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(body.replace(MARKER, "") + "\n")


def _read_diff(repo: str, spec: str) -> Any:
    from code_intel.pr.diff import read_diff

    return read_diff(repo, spec)


def _warn(message: str) -> None:
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "Warning: "
    click.echo(prefix + message, err=True)


def _post(
    client: GitHub | None, target: _Target, body: str | None, report: dict[str, Any], diffs: Any, review_event: str, resolve_fixed: bool
) -> None:
    """Skip the sticky comment when its owner is unknown. The review checks its own finding IDs independently."""
    from code_intel.pr.markdown import MARKER

    if client is None or not target.number:
        click.echo("Error: --post needs a pull_request event (--event), a repository and a token (GITHUB_TOKEN).", err=True)
        sys.exit(1)
    if body is not None:
        action, comment = client.upsert_comment(target.number, body, MARKER)
        click.echo(f"{action} comment {comment.get('html_url') or comment.get('id')}")
    if diffs is not None:
        _post_review(client, target, report, diffs, review_event, resolve_fixed)


def _post_review(client: GitHub, target: _Target, report: dict[str, Any], diffs: Any, review_event: str, resolve_fixed: bool) -> None:
    from code_intel.pr.review_post import post_review, sync_threads

    if "findings" not in report:
        click.echo("review: not posted, the report has no findings section (the graph checks did not run)")
        return
    click.echo(post_review(client, target.number or 0, target.head_sha, report["findings"], diffs, mode=review_event))
    if resolve_fixed:
        click.echo(sync_threads(client, target.number or 0, target.head_sha, report))


def _client(post: bool, number: int | None, gh_repo: str | None, token: str | None, api_url: str | None) -> GitHub | None:
    """The GitHub client for --post, or None when posting is off or lacks a pull request, a repository or a token."""
    from code_intel.pr.github import GitHub

    if not (post and number and gh_repo and token):
        return None
    return GitHub(token, gh_repo, api_url=api_url, transport=_transport())


def _last_comment(client: GitHub | None, number: int | None, previous: Path | None) -> str | None:
    """The comment the last run left: the pull request's sticky comment when posting, else the --previous file.

    The lookup is the one the edit needs anyway. If it fails, the caller saves the report without updating the comment."""
    from code_intel.pr.markdown import MARKER

    if client is not None and number:
        found = client.find_comment(number, MARKER)
        if found:
            return found.get("body")
    return previous.read_text(encoding="utf-8") if previous else None


def _print_review_plan(report: dict[str, Any], diffs: Any) -> None:
    """Dry run of --review: where each finding would go, without GitHub."""
    from code_intel.pr.review_post import plan_review

    if "findings" not in report:
        click.echo("== review (dry run): this report has no findings section (the graph checks did not run)")
        return
    plan = plan_review(report["findings"], diffs)
    click.echo(f"== review (dry run): {len(plan.inline)} inline, {len(plan.in_body)} in the review body")
    for c in plan.inline:
        f = c["_finding"]
        click.echo(f"{c['path']}:{c['line']} {c['side']} [{f.get('severity')} {f.get('rule')}] {f.get('title')}")
    for f in plan.in_body:
        click.echo(f"(body) {f.get('path')}:{f.get('line')} [{f.get('severity')} {f.get('rule')}] {f.get('title')}")


@click.command("prepush")
@click.option("--base", default=None, help="Compare against (default: the branch that this one goes to, as `code-intel review` finds it)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph built at this checkout")
@click.option("--repo", default=".", show_default=True, help="Repository root")
@click.option("--uncommitted/--committed", default=True, show_default=True, help="Include working-tree changes, not just commits")
@click.option("--markdown", "as_markdown", is_flag=True, default=False, help="Print the pull-request comment instead")
@click.option("--limit", default=15, show_default=True, help="Rows shown per section")
@click.option("--depth", default=3, show_default=True, help="Dependency hops to follow")
@click.option("--fail-on", "fail_on", multiple=True, type=click.Choice(FAIL_ON), help="Exit 1 when the report has these")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
@click.option(
    "--description",
    default=None,
    metavar="FILE",
    type=click.Path(exists=True, dir_okay=False, allow_dash=True),
    help="Pull-request description to check against the diff ('-' reads stdin; default with --committed: the commit messages)",
)
@click.option(
    "--checks/--no-checks",
    default=True,
    show_default=True,
    help="Also run the graph checks on both sides of the diff: broken calls, removed-but-used symbols, "
    "API breaks, override drift, flipped conditions, new dead code (docs/review.md)",
)
@from_the_code_as_it_is
def prepush(
    base: str | None,
    db: str,
    repo: str,
    uncommitted: bool,
    as_markdown: bool,
    limit: int,
    depth: int,
    fail_on: tuple[str, ...],
    as_json: bool,
    checks: bool,
    description: str | None,
) -> None:
    """Before you push: this branch against main, as the pull-request comment will show it.

    Diffs the merge base of BASE and this branch against the working tree (or HEAD with --committed). Use it as a
    pre-push hook with --fail-on removed-referenced.
    """
    from code_intel.pr.diff import DiffError
    from code_intel.pr.report import build_report

    base = base or default_base(repo)
    merge_base = _git(repo, "merge-base", base, "HEAD")
    if not merge_base:
        click.echo(f"Error: no merge base between {base} and HEAD{f' ({NO_COMMIT})' if no_commit_yet(repo) else ''}.", err=True)
        sys.exit(1)
    spec = merge_base if uncommitted else f"{merge_base}..HEAD"
    try:
        with open_graph(db) as adapter:
            report = build_report(adapter, repo, spec, depth=depth)
    except DiffError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    report["spec"] = f"{base}...HEAD" + (" + working tree" if uncommitted else "")
    if checks:
        _attach_local_checks(report, db, repo, spec, merge_base, uncommitted, description)
    _print_local(report, db, repo, limit, as_json, as_markdown, checks)
    failed = failures(report, fail_on)
    if failed:
        click.echo("code-intel: " + "; ".join(failed), err=True)
        sys.exit(1)


def _attach_local_checks(
    report: dict[str, Any], db: str, repo: str, spec: str, merge_base: str, uncommitted: bool, description: str | None
) -> None:
    """The graph checks over the same range as the report. The description to check: --description, else (committed
    range only) the commit messages. Uncommitted work has no description yet, and checking it against old commit
    messages would flag every new edit."""
    from code_intel.review.describe import from_commits
    from code_intel.review.findings import attach

    text, source = "", ""
    if description:
        text, source = click.open_file(description).read(), description
    elif not uncommitted:
        text, source = from_commits(repo, merge_base, "HEAD"), "commit messages"
    attach(report, repo, spec, description=text, description_source=source, db=db)


def _print_local(report: dict[str, Any], db: str, repo: str, limit: int, as_json: bool, as_markdown: bool, checks: bool) -> None:
    """JSON, the pull-request comment (--markdown), or the terminal report: the checks first (what to fix first),
    then who depends on what changed."""
    from code_intel.cli_graph.render import Out, render_report
    from code_intel.pr.markdown import render_markdown

    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
        return
    if as_markdown:
        click.echo(render_markdown(report, footer=f"code-intel prepush · {report['spec']}"))
        return
    if checks:
        from code_intel.review.findings import text as checks_text

        click.echo(checks_text(report, limit), nl=False)
    render_report(Out(), report, limit)
