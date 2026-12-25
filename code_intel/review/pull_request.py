"""A pull request on GitHub as a change to review: its two ends, fetched when this clone does not hold them, and its text."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from code_intel.intent.pull_requests import PullRequest, left_at, read_pull_request
from code_intel.review.snapshot import git

FETCH_S = 600  # seconds for the commits of a pull request


class PushedChange(NamedTuple):
    base: str  # the commit where it left the branch it goes to
    head: str
    called: str  # for the first line of a review
    pr: PullRequest


def pull_request(repo: Path, number: int, note: Callable[[str], None] = lambda _m: None) -> PushedChange:
    """The pull request *number* as it was last pushed, whatever is checked out here. Commits that this clone does not hold
    are fetched; no branch, tag or file here changes. *note* hears of the fetch."""
    pr = read_pull_request(repo, number)
    left = left_at(repo, pr)
    ends = [left, pr.headRefOid]
    if missing := [sha for sha in ends if not git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False)]:
        source = _remote_of(repo, pr.repository)
        note(f"fetching the commits of pull request #{number} from {source}")
        quiet = ("--quiet", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
        git(repo, "fetch", *quiet, "--end-of-options", source, *missing, timeout=FETCH_S, env={"GIT_TERMINAL_PROMPT": "0"})
    title = pr.title if pr.title.isprintable() else ascii(pr.title)  # somebody else's text, for this terminal
    called = f"pull request #{number} at {pr.headRefOid[:8]} into {pr.baseRefName}: {title}"
    return PushedChange(left, pr.headRefOid, called, pr)


def _remote_of(repo: Path, address: str) -> str:
    """The remote of this clone that is the repository at the web *address*, as the user may reach it by ssh alone; else
    the address. One on the same host comes before one of the same name: ssh may have a name of its own for the host."""
    at = urlsplit(address.lower())
    urls = {remote: str(git(repo, "ls-remote", "--get-url", remote)).strip().lower() for remote in str(git(repo, "remote")).split()}
    named = [r for r, url in urls.items() if f"/{url.replace(':', '/')}".rstrip("/").removesuffix(".git").endswith(at.path)]
    return min(named, key=lambda remote: at.netloc not in urls[remote], default=address)
