"""Check a git ref from a caller (an MCP client, a CLI flag) before it reaches git.

Refs are passed to git as argv, so there is no shell to escape, but git still parses an argument that starts with
``-`` as an option: ``git diff --output=<path>`` writes a file anywhere. A ref is used only if it does not look like
an option and every side of it resolves to a commit.
"""

from __future__ import annotations

import subprocess


class BadRef(ValueError):
    """A ref that is not a commit, a branch, a tag or a range of them."""


class NotARepository(BadRef):
    """No git repository holds the folder: no ref resolves there, and a diff is not "no changes" but no answer."""


def check_repository(repo_path: str) -> None:
    """Raise NotARepository unless ``repo_path`` is inside a git repository (an exported tree has none)."""
    try:
        res = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=repo_path or None, capture_output=True, text=True, timeout=10)
    except (subprocess.SubprocessError, OSError) as exc:
        raise BadRef(f"cannot run git: {exc}") from exc
    if res.returncode != 0:
        where = repo_path or "the current folder"
        raise NotARepository(f"{where} is not in a git repository")


def check_ref(repo_path: str, ref: str) -> None:
    """Raise BadRef unless ``ref`` is a commit-ish or a range ``A..B`` / ``A...B`` (one side may be empty)."""
    if not ref or not ref.strip():
        raise BadRef("empty ref")
    if any(c.isspace() or ord(c) < 32 for c in ref):
        raise BadRef(f"not a ref: {ref!r}")
    sep = "..." if "..." in ref else ".." if ".." in ref else None
    sides = ref.split(sep) if sep else [ref]
    if len(sides) > 2 or not any(sides):
        raise BadRef(f"not a ref or a range: {ref!r}")
    for side in sides:
        if not side:
            continue  # "A.." and "..B" mean HEAD on the empty side
        if side.startswith("-"):
            raise BadRef(f"not a ref: {side!r}")
        try:
            res = subprocess.run(
                ["git", "rev-parse", "--verify", "--quiet", f"{side}^{{commit}}"],
                cwd=repo_path, capture_output=True, text=True, timeout=10,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise BadRef(f"cannot run git: {exc}") from exc
        if res.returncode != 0:
            check_repository(repo_path)  # a folder with no repository resolves no ref: say that, not "unknown ref"
            raise BadRef(f"unknown ref: {side!r}")


def bad_ref_message(exc: BadRef) -> str:
    if isinstance(exc, NotARepository):
        return f"**No git repository:** {exc}. This tool reads git history: run the server in a git checkout of the change.\n"
    return f"**Bad ref:** {exc}. Pass a commit, branch or tag, or a range such as `HEAD~3` or `main..HEAD`.\n"
