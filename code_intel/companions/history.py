"""Read a bounded first-parent history, including merge changes relative to their first parent."""

from pathlib import Path

from code_intel.advanced.gitutil import GitError, run_git
from code_intel.companions.ranking import Change

WINDOW = 500


def history(repo: Path, head: str, count: int = WINDOW) -> list[Change]:
    """Keep empty positions so replay windows and live queries count the same commits."""
    raw = run_git(
        repo,
        "log",
        "--first-parent",
        "--diff-merges=first-parent",
        "--no-show-signature",
        "--no-relative",
        "--no-renames",
        "--no-ext-diff",
        "--name-only",
        "-z",
        "--format=%x00%H %P",
        f"-{count}",
        head,
        "--",
    )
    # The extra NUL marks each header. Filenames can include tabs and newlines.
    result: list[Change] = []
    for record in raw.removeprefix("\0").removesuffix("\0").split("\0\0"):
        header, _, names = record.partition("\0")
        commit, _, parents = header.partition(" ")
        # A shallow boundary looks like a root and would couple the entire checkout.
        paths = names.removeprefix("\n").split("\0") if names and parents else []
        result.append(Change(commit, frozenset(paths)))
    return result


def index_paths(repo: Path) -> tuple[set[str], set[str]]:
    """Return staged changes and tracked files, relative to the root even from a subdirectory."""
    staged = run_git(repo, "diff", "--cached", "--no-relative", "--no-renames", "--no-ext-diff", "--name-only", "-z", "--")
    tracked = run_git(repo, "ls-files", "--full-name", "-z", "--", ":/")
    if "\ufffd" in staged or "\ufffd" in tracked:
        raise GitError("Cannot distinguish non-UTF-8 paths in the index.")
    return set(staged.split("\0")) - {""}, set(tracked.split("\0")) - {""}
