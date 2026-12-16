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
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from code_intel.cli_graph.commands import _DEFAULT_DB, open_graph, staleness_note

if TYPE_CHECKING:
    from code_intel.pr.github import GitHub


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
    """The branch a local review compares against: origin's default branch, else main, else master."""
    head = _git(repo, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    candidates = [head] if head else []
    candidates += ["origin/main", "main", "origin/master", "master"]
    for ref in candidates:
        if ref and _git(repo, "rev-parse", "--verify", "-q", ref + "^{commit}"):
            return ref
    raise click.UsageError("no base branch found (tried origin/HEAD, main, master): pass --base")


def _graph_sha(db: str) -> str:
    try:
        from code_intel.freshness.revisions import graph_dir

        return json.loads((graph_dir(db) / "manifest.json").read_text()).get("be_commit_sha", "")
    except (OSError, ValueError):
        return ""


def failures(report: dict[str, Any], fail_on: tuple[str, ...]) -> list[str]:
    c = report["counts"]
    checks = {
        "removed-referenced": (c.get("removed_referenced", 0), "removed symbols still referenced"),
        "will-break-outside": (sum(1 for x in report["outside_callers"] if x["tier"] == "will_break"),
                               "callers outside the diff that will break"),
        "new-dead": (c.get("new_dead", 0), "new dead symbols"),
        "untested-hub": (c.get("untested_hubs", 0), "hubs changed with no test reaching them"),
    }
    from code_intel.review.findings import failures as check_failures

    return [f"{n} {what}" for key, (n, what) in checks.items() if key in fail_on and n] + check_failures(report, fail_on)


@click.command("pr")
@click.option("--event", "event_path", envvar="GITHUB_EVENT_PATH", default=None,
              help="pull_request event payload (default $GITHUB_EVENT_PATH)")
@click.option("--base", default=None, help="Base ref or sha (default: the event's base, else main)")
@click.option("--head", default=None, help="Head ref or sha (default: the event's head, else HEAD)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph built at the head")
@click.option("--repo", default=".", show_default=True, help="Repository checkout (with both commits fetched)")
@click.option("--post", is_flag=True, default=False, help="Create or update the comment (else: dry run, print it)")
@click.option("--review", "with_review", is_flag=True, default=False,
              help="Also post the report's findings as one GitHub review, inline on the changed lines")
@click.option("--review-event", type=click.Choice(["comment", "request-changes"]), default="comment", show_default=True,
              help="request-changes: block the merge when a new finding is an error")
@click.option("--resolve-fixed/--keep-fixed", default=True, show_default=True,
              help="With --review: resolve the thread of a finding this push no longer has, reopen one that is back")
@click.option("--token", envvar="GITHUB_TOKEN", default=None, help="Token for --post (default $GITHUB_TOKEN)")
@click.option("--gh-repo", envvar="GITHUB_REPOSITORY", default=None, help="owner/name (default: from the event)")
@click.option("--api-url", envvar="GITHUB_API_URL", default=None, help="GitHub API root (default api.github.com)")
@click.option("--server-url", envvar="GITHUB_SERVER_URL", default="https://github.com", help="For links to code")
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path), default=None, help="Also write the markdown here")
@click.option("--previous", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="An earlier run's comment (its --output file): say what changed since it. With --post the sticky "
                   "comment on the pull request is read instead")
@click.option("--note", default="", help="Extra footer text (e.g. how the graph was built)")
@click.option("--depth", default=3, show_default=True, help="Dependency hops to follow")
@click.option("--fail-on", "fail_on", multiple=True, type=click.Choice(FAIL_ON), help="Exit 1 when the report has these")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the report as JSON instead")
@click.option("--checks/--no-checks", default=True, show_default=True,
              help="Also run the graph checks on both sides of the diff: broken calls, removed-but-used symbols, "
                   "API breaks, override drift, flipped conditions, new dead code (docs/review.md)")
def pr(event_path: str | None, base: str | None, head: str | None, db: str, repo: str, post: bool, token: str | None,
       gh_repo: str | None, api_url: str | None, server_url: str, output: Path | None, note: str, depth: int,
       fail_on: tuple[str, ...], as_json: bool, checks: bool = True, with_review: bool = False,
       review_event: str = "comment", resolve_fixed: bool = True, previous: Path | None = None) -> None:
    """The pull-request report: changed symbols, blast radius, callers outside the diff, dead code, hubs, tests.

    In GitHub Actions it reads the pull request from the event; locally pass --base/--head (a dry run unless
    --post). The comment is sticky: each push edits the same comment.
    """
    from code_intel.pr.diff import DiffError
    from code_intel.pr.github import GitHubError, read_event
    from code_intel.pr.markdown import MARKER, render_markdown
    from code_intel.pr.report import build_report
    from code_intel.pr.since import read_state, since_line, state_comment

    event = None
    if event_path and Path(event_path).exists():
        try:
            event = read_event(event_path)
        except (ValueError, KeyError) as exc:
            if not (base or head):
                raise click.UsageError(f"cannot read the pull request from {event_path}: {exc}") from exc
    base = base or (event.base_sha if event else None) or default_base(repo)
    head = head or (event.head_sha if event else None) or "HEAD"
    gh_repo = (event.repo if event else None) or gh_repo
    head_sha = _git(repo, "rev-parse", f"{head}^{{commit}}") or head  # ^{commit}: an annotated tag names a tag object

    adapter = open_graph(db)
    t0 = time.perf_counter()
    try:
        report = build_report(adapter, repo, f"{base}...{head}", depth=depth)
    except DiffError as exc:
        click.echo(f"Error: {exc}\n(fetch both commits: actions/checkout with fetch-depth: 0)", err=True)
        sys.exit(1)
    if checks:
        from code_intel.review.describe import from_commits, from_event
        from code_intel.review.findings import attach

        text = from_event(event_path) if event_path and Path(event_path).exists() else ""
        source = "pull request" if text else "commit messages"
        text = text or from_commits(repo, _git(repo, "merge-base", base, head) or base, head)
        attach(report, repo, f"{base}...{head}", description=text, description_source=source)
    report_ms = round((time.perf_counter() - t0) * 1000)  # the footer times the report, not the GitHub round trip
    number = event.number if event else None
    client = _client(post, number, gh_repo, token, api_url)
    since = since_line(read_state(_last_comment(client, number, previous)), report, head_sha)
    built = _graph_sha(db)
    if built and head_sha and built != head_sha and not as_json:
        click.echo(f"Warning: the graph was built at {built[:8]}, not the head {head_sha[:8]}.", err=True)
    footer = " · ".join(x for x in (
        f"code-intel · {report['counts']['changed']} changed symbols · {report_ms} ms",
        f"graph at `{built[:8]}`" if built else "",
        note,
        "updated in place on every push",
    ) if x)
    body = render_markdown(report, repo=gh_repo, head_sha=head_sha if gh_repo else None, server_url=server_url,
                           footer=footer, state=state_comment(report, head_sha), since=since)

    if output:
        output.write_text(body)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(body.replace(MARKER, "") + "\n")

    review_diffs = None
    if with_review:
        from code_intel.pr.diff import read_diff

        # Read again rather than threaded out of build_report: only --review pays for it (one `git diff`).
        review_diffs = read_diff(repo, f"{base}...{head}")

    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
    elif not post:
        click.echo(body)
        if with_review:
            _print_review_plan(report, review_diffs)

    if post:
        if client is None or not number:
            click.echo("Error: --post needs a pull_request event (--event), a repository and a token (GITHUB_TOKEN).", err=True)
            sys.exit(1)
        try:
            action, comment = client.upsert_comment(number, body, MARKER)
            click.echo(f"{action} comment {comment.get('html_url') or comment.get('id')}")
            if with_review and "findings" not in report:
                click.echo("review: not posted, the report has no findings section (the graph checks did not run)")
            elif with_review:
                from code_intel.pr.review_post import post_review

                click.echo(post_review(client, number, head_sha, report["findings"], review_diffs, mode=review_event))
                if resolve_fixed:
                    from code_intel.pr.review_post import sync_threads

                    click.echo(sync_threads(client, number, head_sha, report))
        except GitHubError as exc:
            # A fork's token is read-only: the report is still in the job summary.
            click.echo(f"Warning: could not post the comment ({exc}); the report is in the job summary.", err=True)
            if exc.status not in (403, 404):
                sys.exit(1)
        finally:
            client.close()

    failed = failures(report, fail_on)
    if failed:
        click.echo("code-intel: " + "; ".join(failed), err=True)
        sys.exit(1)


def _client(post: bool, number: int | None, gh_repo: str | None, token: str | None, api_url: str | None) -> GitHub | None:
    """The GitHub client for --post, or None when posting is off or lacks a pull request, a repository or a token."""
    from code_intel.pr.github import GitHub

    if not (post and number and gh_repo and token):
        return None
    return GitHub(token, gh_repo, api_url=api_url, transport=_transport())


def _last_comment(client: GitHub | None, number: int | None, previous: Path | None) -> str | None:
    """The comment the last run left: the pull request's sticky comment when posting, else the --previous file.

    The lookup is the one the edit needs anyway (the client lists the comments once). A failure here only costs the
    'since the last report' line: posting reports its own error."""
    from code_intel.pr.github import GitHubError
    from code_intel.pr.markdown import MARKER

    if client is not None and number:
        try:
            found = client.find_comment(number, MARKER)
        except GitHubError as exc:
            click.echo(f"Warning: could not read the earlier comment ({exc}); no 'since the last report' line.", err=True)
        else:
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
@click.option("--base", default=None, help="Compare against (default: origin's default branch, else main)")
@click.option("--db", default=_DEFAULT_DB, show_default=True, help="Graph built at this checkout")
@click.option("--repo", default=".", show_default=True, help="Repository root")
@click.option("--uncommitted/--committed", default=True, show_default=True,
              help="Include working-tree changes, not just commits")
@click.option("--markdown", "as_markdown", is_flag=True, default=False, help="Print the pull-request comment instead")
@click.option("--limit", default=15, show_default=True, help="Rows shown per section")
@click.option("--depth", default=3, show_default=True, help="Dependency hops to follow")
@click.option("--fail-on", "fail_on", multiple=True, type=click.Choice(FAIL_ON), help="Exit 1 when the report has these")
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
@click.option("--description", default=None, metavar="FILE",
              help="Pull-request description to check against the diff ('-' reads stdin; default with --committed: "
                   "the commit messages)")
@click.option("--checks/--no-checks", default=True, show_default=True,
              help="Also run the graph checks on both sides of the diff: broken calls, removed-but-used symbols, "
                   "API breaks, override drift, flipped conditions, new dead code (docs/review.md)")
def prepush(base: str | None, db: str, repo: str, uncommitted: bool, as_markdown: bool, limit: int, depth: int,
            fail_on: tuple[str, ...], as_json: bool, checks: bool, description: str | None) -> None:
    """Before you push: this branch against main, as the pull-request comment will show it.

    Diffs the merge base of BASE and this branch against the working tree (or HEAD with --committed). Use it as a
    pre-push hook with --fail-on removed-referenced.
    """
    from code_intel.cli_graph.render import Out, render_report
    from code_intel.pr.diff import DiffError
    from code_intel.pr.markdown import render_markdown
    from code_intel.pr.report import build_report

    base = base or default_base(repo)
    merge_base = _git(repo, "merge-base", base, "HEAD")
    if not merge_base:
        click.echo(f"Error: no merge base between {base} and HEAD.", err=True)
        sys.exit(1)
    spec = merge_base if uncommitted else f"{merge_base}..HEAD"
    adapter = open_graph(db)
    try:
        report = build_report(adapter, repo, spec, depth=depth)
    except DiffError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    report["spec"] = f"{base}...HEAD" + (" + working tree" if uncommitted else "")
    if checks:
        from code_intel.review.describe import from_commits
        from code_intel.review.findings import attach

        # The description to check: --description, else (committed range only) the commit messages. Uncommitted
        # work has no description yet, and checking it against old commit messages would flag every new edit.
        text, source = "", ""
        if description:
            text, source = click.open_file(description).read(), description
        elif not uncommitted:
            text, source = from_commits(repo, merge_base, "HEAD"), "commit messages"
        attach(report, repo, spec, description=text, description_source=source)  # same range as the report
    if as_json:
        click.echo(json.dumps(report, indent=2, default=str))
    elif as_markdown:
        click.echo(render_markdown(report, footer=f"code-intel prepush · {report['spec']}"))
    else:
        note = staleness_note(db, repo)
        if note:
            click.echo(note, err=True)
        if checks:
            from code_intel.review.findings import text as checks_text

            click.echo(checks_text(report, limit), nl=False)  # what to fix first, then who depends on it
        render_report(Out(), report, limit)
    failed = failures(report, fail_on)
    if failed:
        click.echo("code-intel: " + "; ".join(failed), err=True)
        sys.exit(1)


# `prepush`, not `review`: `code-intel review` is the code-review engine's command (ranked findings for a diff).
# This is the pull-request comment's report, read locally before pushing; one name per job keeps both discoverable.
COMMANDS = (pr, prepush)
