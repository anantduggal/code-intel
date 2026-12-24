"""Check a git ref from a caller (an MCP client, a CLI flag) before it reaches git.

Refs are passed to git as argv, so there is no shell to escape, but git still parses an argument that starts with
``-`` as an option: ``git diff --output=<path>`` writes a file anywhere. A ref is used only if it does not look like
an option and every side of it resolves to a commit.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from pipeline.git_head import no_commit_yet

NO_COMMIT = "the current branch has no commit yet"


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


def _ask(repo: str | Path, *args: str) -> str:
    """git's answer in one line; "" when it has none."""
    try:
        res = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, errors="replace", timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _left_last(repo: str | Path, refs: list[str]) -> list[str]:
    """The short names of those of *refs* that exist, the one first that the current branch left last. Of several with the
    same number of commits since, one."""
    ahead: dict[int, str] = {}
    for ref in filter(None, refs):
        if count := _ask(repo, "rev-list", "--count", f"{ref}..HEAD"):  # "": there is no such ref
            ahead.setdefault(int(count), ref.removeprefix("refs/remotes/").removeprefix("refs/heads/"))
    return [ahead[count] for count in sorted(ahead)]


def default_branches(repo: str | Path) -> list[str]:
    """The default branches of the remotes, the one first that the current branch left last: of a fork and its original,
    the other lacks what others did since. The name is the one that git has noted for any of them: an older git notes it
    for the remote that was cloned alone."""
    remotes = _ask(repo, "remote").split()
    noted = [_ask(repo, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD").removeprefix(f"refs/remotes/{remote}/") for remote in remotes]
    return _left_last(repo, [f"refs/remotes/{remote}/{name}" for name in dict.fromkeys(noted) if name for remote in remotes])


#: What a repository calls its default branch where git has not noted it, as after ``git remote add``: git's own names for the first
#: branch (``init.defaultBranch``), the present one and the one before.
_FIRST_BRANCHES = ("main", "master")


def target_branch(repo: str | Path) -> str | None:
    """The branch that the current one is to be merged into, as far as git tells; None when it does not. The first of:
    what ``gh pr create`` was told to use, the branch that this one follows, the default branch, and one that is called like
    a first branch. A branch that was pushed follows its own copy, of the same name, which is no target."""
    branch, remotes = _ask(repo, "symbolic-ref", "-q", "--short", "HEAD"), _ask(repo, "remote").split()
    told = _ask(repo, "config", f"branch.{branch}.gh-merge-base")
    follows = _ask(repo, "rev-parse", "--symbolic-full-name", "@{upstream}")
    if follows in [f"refs/remotes/{remote}/{branch}" for remote in remotes]:
        follows = ""
    found = (
        _left_last(repo, [f"refs/remotes/{remote}/{told}" for remote in remotes if told])
        or _left_last(repo, [follows])
        or default_branches(repo)
        or [
            ref
            for name in _FIRST_BRANCHES
            for refs in ([f"refs/remotes/{remote}/{name}" for remote in remotes], [f"refs/heads/{name}"])
            for ref in _left_last(repo, refs)
        ]
    )
    return found[0] if found else None


def unknown(repo: str | Path | None, ref: str) -> str:
    """*ref* in quotes, with the reason when it starts from HEAD (gitrevisions: ``HEAD~3``, ``@{1}``) and that has no commit."""
    return f"{ref!r} ({NO_COMMIT})" if re.match(r"(HEAD|@)([~^:@{]|$)", ref) and no_commit_yet(repo) else repr(ref)


def why_git_failed(repo: str | Path | None, stderr: str, env: Mapping[str, str] | None = None) -> str:
    """git's words, or that there is no commit where they name HEAD itself as what could not be resolved. Where they name
    a range or a revision with HEAD in it, both: the other side may be wrong too."""
    words = stderr.strip()
    named = re.search(r"(?<![^\s'.])(?<![^.]\.)HEAD(?=[\s'~^:@]|\.\.|$)[^\s':]*", words)
    if named is None or not no_commit_yet(repo, env):
        return words
    alone = named[0] == "HEAD" and words[: named.start()][-1:] != "."
    return NO_COMMIT if alone else f"{words} ({NO_COMMIT})"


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
            raise BadRef(f"unknown ref: {unknown(repo_path, side)}")


def bad_ref_message(exc: BadRef) -> str:
    if isinstance(exc, NotARepository):
        return f"**No git repository:** {exc}. This tool reads git history: run the server in a git checkout of the change.\n"
    return f"**Bad ref:** {exc}. Pass a commit, branch or tag, or a range such as `HEAD~3` or `main..HEAD`.\n"
