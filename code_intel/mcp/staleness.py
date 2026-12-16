"""Staleness detection for the code-intelligence index.

Compares the last-indexed commit SHA (stored in ``metadata.json`` next to the
graph DB directory) against the current HEAD to determine whether the index is
stale.  A warning header is prepended to every MCP tool response when the index
is more than 5 commits behind HEAD.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_STALENESS_THRESHOLD = 5


def check_staleness(repo_path: str, db_path: str | Path) -> tuple[bool, int]:
    """Check whether the index is stale relative to the current HEAD.

    Reads ``{db_path}/../metadata.json`` for the ``last_indexed_commit`` SHA,
    then counts the commits between that SHA and HEAD via ``git rev-list``.

    Args:
        repo_path: Path to the git repository root.
        db_path: Path to the KuzuDB database directory (e.g. ``.code-intel/graph.db``).

    Returns:
        A ``(is_stale, commits_behind)`` tuple.  ``is_stale`` is True when
        ``commits_behind > 5``.  Returns ``(False, 0)`` on any failure
        (graceful degradation).
    """
    from code_intel.freshness.revisions import graph_dir

    metadata_path = graph_dir(db_path) / "metadata.json"
    if not metadata_path.exists():
        logger.debug("No metadata.json found at %s -- skipping staleness check", metadata_path)
        return False, 0

    try:
        with open(metadata_path) as f:
            metadata = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Failed to read metadata.json: %s", exc)
        return False, 0

    last_sha = metadata.get("last_indexed_commit")
    if not last_sha:
        logger.debug("metadata.json has no last_indexed_commit -- skipping staleness check")
        return False, 0

    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{last_sha}..HEAD"],
            capture_output=True,
            text=True,
            cwd=repo_path,
            timeout=10,
        )
        if result.returncode != 0:
            logger.warning("git rev-list failed (rc=%d): %s", result.returncode, result.stderr.strip())
            return False, 0
        commits_behind = int(result.stdout.strip())
        return commits_behind > _STALENESS_THRESHOLD, commits_behind
    except (subprocess.SubprocessError, ValueError) as exc:
        logger.warning("Staleness check failed: %s", exc)
        return False, 0


def format_staleness_header(is_stale: bool, commits_behind: int) -> str:
    """Format the staleness warning header for tool responses.

    Returns a markdown warning block when the index is stale, or an empty
    string when the index is fresh.
    """
    if not is_stale:
        return ""
    return f"## Warning\n\nStaleness Warning: Index is {commits_behind} commits behind HEAD. Results may be outdated.\n\n"
