"""Pull requests read through the GitHub CLI (``gh``): the PR list and PR details that enrichment and synthesis
share, the readers of their JSON, and the open pull request that a review is of.

For the first two: when ``gh`` is missing, exits non-zero or prints something that is not JSON, a fetch logs a warning and returns an
empty answer, so enrichment and synthesis still run without GitHub. Any other OSError propagates, and the shape of
valid JSON is not checked here.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO

logger = logging.getLogger(__name__)

#: What ``fetch_pr_details`` asks ``gh pr view`` for.
_PR_FIELDS = "body,comments,reviews,labels,title,author,mergedAt,files"
_GH_TIMEOUT = 15  # seconds that a review gives ``gh`` to name its pull request


def pr_numbers_by_merge_commit(repo_path: Path, max_prs: int) -> dict[str, int]:
    """The numbers of the last ``max_prs`` merged PRs, keyed by their merge commit's sha (``gh pr list``).

    A PR with no merge commit is left out; for a repeated sha the later PR wins. Empty, with a warning, when ``gh``
    cannot answer (see the module docstring).
    """
    cmd = ["gh", "pr", "list", "--state", "merged", "--limit", str(max_prs), "--json", "number,mergeCommit"]
    try:
        result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, check=True)
    except FileNotFoundError:
        logger.warning("gh CLI not found; skipping PR enrichment")
        return {}
    except subprocess.CalledProcessError as exc:
        logger.warning("gh pr list failed (exit %d); skipping PR enrichment", exc.returncode)
        return {}
    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("Failed to parse gh pr list JSON output")
        return {}
    mapping: dict[str, int] = {}
    for pr in prs:
        merge_commit = pr.get("mergeCommit")
        if isinstance(merge_commit, dict) and merge_commit.get("oid", ""):
            mapping[merge_commit["oid"]] = pr["number"]
    return mapping


def fetch_pr_details(repo_path: Path, pr_number: int) -> dict[str, object] | None:
    """One PR's body, comments, reviews, labels, title, author, merge time and files (``gh pr view``), as parsed.

    None, with a warning, when ``gh`` cannot answer (see the module docstring).
    """
    cmd = ["gh", "pr", "view", str(pr_number), "--json", _PR_FIELDS]
    try:
        result = subprocess.run(cmd, cwd=repo_path, capture_output=True, text=True, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        logger.warning("Failed to fetch PR #%d: %s", pr_number, exc)
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("Failed to parse gh pr view JSON for PR #%d", pr_number)
        return None


@dataclass(frozen=True)
class PullRequest:
    """An open pull request: its title and text, and the commit it ends in."""

    number: int
    text: str
    head: str


class OpenPullRequest:
    """The open pull request that this GitHub run is about (``$GITHUB_EVENT_PATH``), else the one of the branch that is checked out, as
    ``gh`` knows it. It is asked at once, and called it says what was found: None, without a word, where nobody says (no remote, no ``gh``,
    no login, no network, or no pull request). Nobody need wait for the answer: :meth:`end` ends the question."""

    def __init__(self, repo_path: Path) -> None:
        self._asked: subprocess.Popen[bytes] | None = None
        self._said = tempfile.TemporaryFile()  # not a pipe: a long text fills one, and gh would wait until somebody reads it
        self._until = time.monotonic() + _GH_TIMEOUT
        self._event = _of_the_event()
        if self._event is None and shutil.which("gh") is not None and _has_a_remote(repo_path):
            with contextlib.suppress(OSError):
                self._asked = _ask_gh(repo_path, self._said)

    def __call__(self) -> PullRequest | None:
        if self._event is not None:
            return _open(self._event)
        if self._asked is None:
            return None
        try:
            failed = self._asked.wait(timeout=max(0.0, self._until - time.monotonic()))
            self._said.seek(0)
            found = None if failed else json.loads(self._said.read())
        except (subprocess.TimeoutExpired, ValueError):
            found = None
        self.end()
        return _open(found) if isinstance(found, dict) else None

    def end(self) -> None:
        if self._asked is not None and self._asked.poll() is None:
            self._asked.kill()
            self._asked.wait()
        self._said.close()


def _of_the_event() -> dict[str, object] | None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    except (KeyError, OSError, ValueError):
        return None
    asked = event.get("pull_request") if isinstance(event, dict) else None
    return asked if isinstance(asked, dict) else None


def _has_a_remote(folder: Path) -> bool:
    return bool(subprocess.run(["git", "remote"], cwd=folder, capture_output=True, check=False).stdout.strip())


def _ask_gh(folder: Path, said: IO[bytes]) -> subprocess.Popen[bytes]:
    env = os.environ | {"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
    cmd = ["gh", "pr", "view", "--json", "number,title,body,state,headRefOid"]
    return subprocess.Popen(cmd, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=said, stderr=subprocess.DEVNULL)


def _open(pr: Mapping[str, object]) -> PullRequest | None:
    """From the event's object or the one of ``gh``, which name the last commit differently."""
    head = pr.get("head")
    sha = pr.get("headRefOid") or (head.get("sha") if isinstance(head, dict) else "")
    if str(pr.get("state")).lower() != "open" or not sha:
        return None
    return PullRequest(int(str(pr["number"])), "\n\n".join(str(pr[k]) for k in ("title", "body") if pr.get(k)), str(sha))


def pr_file_paths(pr: Mapping[str, object]) -> list[str]:
    """The paths of a PR's files: each entry's ``path``, else its ``filename``; an entry with neither is left out."""
    files = pr.get("files", [])
    if not isinstance(files, list):
        return []
    paths = (entry.get("path", "") or entry.get("filename", "") for entry in files if isinstance(entry, dict))
    return [str(path) for path in paths if path]


def comments_and_reviews(pr: Mapping[str, object]) -> Iterator[dict[str, object]]:
    """A PR's issue-level comments, then its review submissions; an entry that is not an object is left out."""
    for kind in ("comments", "reviews"):
        items = pr.get(kind, [])
        if isinstance(items, list):
            yield from (item for item in items if isinstance(item, dict))


def author_login(item: Mapping[str, object]) -> str:
    """The login of a PR's or comment's author, as text; "" when there is no author object or no login key."""
    author = item.get("author", {})
    return str(author.get("login", "")) if isinstance(author, dict) else ""
