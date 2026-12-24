"""The files of a change's head as read-only tools, for a reviewer that has no shell (``--backend codex``).

A shell can do whatever its user can: read their other files, their environment, what the rest of the machine shows. A
review needs three things of it: which files there are, where a text stands, and what a file says. So the model gets these
three (:data:`TOOLS`) and nothing else. codex starts :func:`serve` (``python -P -m code_intel.review.folder_tools ...``) as
an MCP server.

They read what git holds (:class:`Head`), a commit or a tree, and no folder: of a large project a review opens a few dozen
places, and writing every file for that took minutes. So what git ignores or does not hold is not there, a link is followed
only to another file of the same tree, and a file in Git LFS is its pointer.

Each reply is capped and says how much it left out.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced.gitutil import GitError, run_git, run_git_bytes

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

SERVER = "code_intel_files"
#: The most lines and characters of one reply, and the most characters of one line in it.
MAX_LINES = 800
MAX_CHARS = 40_000
MAX_LINE = 1_000
SEARCH_TIMEOUT_S = 30.0
MAX_LINKS = 40  # that one path goes through: more is a circle, as for the system
#: What codex waits for the server to start, and for one call (longer than a search may take).
STARTUP_TIMEOUT_S = 30
TOOL_TIMEOUT_S = 60


def _capped(lines: list[str], what: str) -> str:
    """As many of *lines* as fit, then how many were left out and how to ask for less."""
    out: list[str] = []
    size = 0
    for n, line in enumerate(lines):
        shown = line if len(line) <= MAX_LINE else f"{line[:MAX_LINE]} ... ({len(line) - MAX_LINE} more characters)"
        size += len(shown) + 1
        if n >= MAX_LINES or size > MAX_CHARS:
            return "\n".join([*out, f"... {len(lines) - n} more {what}"])
        out.append(shown)
    return "\n".join(out)


def _lines(text: str) -> list[str]:
    """The lines as git counts them: only a newline ends one."""
    return text.removesuffix("\n").split("\n") if text else []


@dataclass(frozen=True)
class Head:
    """What the tools read: *tree*, a commit or a tree of the repository at *repo*. For changes that are not committed it is made of
    the open folder (:func:`code_intel.review.snapshot.open_tree`), and what git did not hold yet lies in *objects*."""

    repo: Path
    tree: str
    objects: Path | None = None

    def args(self) -> list[str]:
        return [str(self.repo), self.tree, *([str(self.objects)] if self.objects else [])]

    @classmethod
    def of(cls, args: list[str]) -> Head:
        """The head that :meth:`args` wrote."""
        return cls(Path(args[0]), args[1], Path(args[2]) if len(args) > 2 else None)

    def env(self) -> dict[str, str]:
        """What git needs beside its own. The user's settings are not read, so the one that trusts a repository of another user is
        said here: the review has read this one already."""
        trust = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}
        return trust | ({"GIT_ALTERNATE_OBJECT_DIRECTORIES": str(self.objects)} if self.objects else {})

    def git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        return run_git(self.repo, *args, timeout=SEARCH_TIMEOUT_S, ok=ok, more_env=self.env())

    def read(self, path: str) -> bytes | None:
        """The file at *path* as it is; None when there is none."""
        held = _held(self).get(path)
        return run_git_bytes(self.repo, "cat-file", "blob", held[1], timeout=SEARCH_TIMEOUT_S, more_env=self.env()) if held else None

    def content(self, oid: str) -> str:
        said = run_git_bytes(self.repo, "cat-file", "blob", oid, timeout=SEARCH_TIMEOUT_S, more_env=self.env())
        return said.decode(errors="replace")


@cache
def _held(head: Head) -> dict[str, tuple[bool, str]]:
    """Every file of the tree by its path: whether it is a link, and the name of its content. A submodule is no file of it."""
    rows = (row.partition("\t") for row in head.git("ls-tree", "-r", "-z", head.tree).split("\0") if row)
    return {path: (mode == "120000", oid) for said, _, path in rows for mode, kind, oid in [said.split()] if kind == "blob"}


def _end(head: Head, path: str) -> str | None:
    """Where *path* leads to in the tree, as in a folder: through links, but never out of it. None: out of it, or in a circle."""
    if path.startswith("/"):
        return None
    held, todo, at, links = _held(head), path.split("/")[::-1], [], 0
    while todo:
        part = todo.pop()
        if part == ".." and not at:
            return None
        if part == "..":
            at.pop()
        elif part not in ("", "."):
            at.append(part)
            is_link, oid = held.get("/".join(at), (False, ""))
            if is_link:
                links, target = links + 1, head.content(oid)
                if links > MAX_LINKS or target.startswith("/"):
                    return None
                at.pop()
                todo += target.split("/")[::-1]
    return "/".join(at)


def _file(head: Head, path: str) -> str | None:
    """The file that *path* leads to; None: there is none."""
    name = _end(head, path)
    return name if name in _held(head) else None


@cache
def _names(head: Head) -> list[str]:
    """Every file by its path. A link is one where it leads to a file inside."""
    return sorted(name for name, (is_link, _) in _held(head).items() if not is_link or _file(head, name))


def files(head: Head, path: str = "") -> str:
    """The files below a folder, or whose path matches a pattern."""
    want = path.strip().removeprefix("./").rstrip("/")
    names = [n for n in _names(head) if want in ("", ".") or n == want or n.startswith(f"{want}/") or fnmatch.fnmatch(n, want)]
    return _capped(names, "files: ask for a folder or a narrower pattern") or f"no file matches {path!r}"


def read(head: Head, path: str, first: int = 1, last: int | None = None) -> str:
    """The lines *first* to *last* of a file, each with its number."""
    if (name := _file(head, path)) is None:
        return f"no file {path!r} here: `files` lists what there is"
    lines = _lines(head.content(_held(head)[name][1]))
    first = max(first, 1)
    asked = [f"{n}: {line}" for n, line in enumerate(lines[first - 1 : last], first)]
    return _capped(asked, f"lines: read on with `first` (the file has {len(lines)})") or f"{path} has {len(lines)} lines"


def _where(head: Head, path: str) -> list[str]:
    """*path*, a folder or a pattern, for git, and where the links in it lead: git searches no link, and a model names one, since the
    list has it."""
    want = path.strip().removeprefix("./").rstrip("/")
    if want in ("", "."):
        return ["."]  # every place that a link can lead to is in it
    links = [
        n for n, (is_link, _) in _held(head).items() if is_link and (n == want or n.startswith(f"{want}/") or fnmatch.fnmatch(n, want))
    ]
    ends = {end for name in (want, *links) if (end := _end(head, name)) and end != name}
    return [path, *(f":(literal){end}" for end in sorted(ends))]


def search(head: Head, pattern: str, path: str = "") -> str:
    """Each line that matches a regular expression, as ``path:line: text``."""
    if os.path.isabs(path) or ".." in Path(path).parts or path.startswith(":"):
        return f"{path!r} is not a folder or pattern in here"
    how = ("--no-recurse-submodules", "--no-full-name", "--no-color", "--no-column", "--no-heading", "--no-break", "-I", "-n", "-z", "-P")
    try:
        found = head.git("grep", *how, "-e", pattern, head.tree, "--", *_where(head, path), ok=(0, 1))  # 1: nothing matches
    except GitError as exc:
        return str(exc)
    rows = [row.removeprefix(f"{head.tree}:").split("\0", 2) for row in _lines(found) if row.count("\0") >= 2]
    return (
        _capped([f"{name}:{line}: {text}" for name, line, text in rows], "lines: narrow the pattern or name a folder") or "nothing matches"
    )


#: Each tool says WHEN to call it: how a tool is described decides whether a model uses it.
TOOLS = {
    "files": "Which files the repository has. path: a folder, or a pattern such as `*/test_*.py`. Call it when you do not know where "
    "something lives.",
    "search": "Where a text stands: every line that matches a regular expression (Perl's), as path:line: text. path: only in this "
    "folder, or in files that match this pattern (`*.py`). Call it to find a function's callers, or who else reads a key.",
    "read": "The lines first to last of a file, with their numbers. Call it for the code around a place before you claim anything "
    "about it.",
}
#: Follows the prompt of a review that has the tools.
NOTE = (
    "\n\nYou can read the whole repository at the change's head with three tools: search, read and files. Do the walk with "
    "them: the callers, and the functions the changed code calls, two or three calls down, also in files the diff does "
    "not touch. Then answer as asked above, with the JSON object alone."
)


def server(head: Head) -> dict[str, object]:
    """The table under ``mcp_servers`` of a codex config that gives one run these tools on *head*."""
    package_root = str(Path(__file__).resolve().parents[2])  # so the server imports this code-intel
    return {
        "command": sys.executable,
        "args": ["-P", "-m", __name__, *head.args()],  # -P: no file of the folder it starts in stands in for a module of ours
        "env": {"PYTHONPATH": package_root},
        "enabled_tools": list(TOOLS),
        "default_tools_approval_mode": "approve",  # ``codex exec`` can ask no one, and rejects a call that needs a yes
        "required": True,  # else codex asks the model before the tools are there, and also when they never come
        "startup_timeout_sec": STARTUP_TIMEOUT_S,
        "tool_timeout_sec": TOOL_TIMEOUT_S,
    }


def serve(head: Head) -> FastMCP:
    """The MCP server that codex starts: :data:`TOOLS` on *head*."""
    from mcp.server.fastmcp import FastMCP  # here: the review itself never needs the library
    from mcp.types import ToolAnnotations

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    mcp = FastMCP("the files of the change's head")

    @mcp.tool(name="files", description=TOOLS["files"], annotations=read_only)
    def _files(path: str = "") -> str:
        return files(head, path)

    @mcp.tool(name="search", description=TOOLS["search"], annotations=read_only)
    def _search(pattern: str, path: str = "") -> str:
        return search(head, pattern, path)

    @mcp.tool(name="read", description=TOOLS["read"], annotations=read_only)
    def _read(path: str, first: int = 1, last: int | None = None) -> str:
        return read(head, path, first, last)

    return mcp


if __name__ == "__main__":
    serve(Head.of(sys.argv[1:])).run(transport="stdio")
