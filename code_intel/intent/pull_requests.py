"""Pull requests read through the GitHub CLI (``gh``): the PR list and PR details that enrichment and synthesis
share, and the readers of their JSON.

When ``gh`` is missing, exits non-zero or prints something that is not JSON, a fetch logs a warning and returns an
empty answer, so enrichment and synthesis still run without GitHub. Any other OSError propagates, and the shape of
valid JSON is not checked here.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path

logger = logging.getLogger(__name__)

#: What ``fetch_pr_details`` asks ``gh pr view`` for.
_PR_FIELDS = "body,comments,reviews,labels,title,author,mergedAt,files"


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
