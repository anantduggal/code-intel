"""The files of a change's head as read-only tools, for a reviewer that has no shell (``--backend codex``).

A shell can do whatever its user can: read their other files, their environment, what the rest of the machine shows. A
review needs three things of it: which files there are, where a text stands, and what a file says. So the model gets these
three (:data:`TOOLS`) and nothing else. codex starts :func:`serve` (``python -P -m code_intel.review.folder_tools FOLDER``) as
an MCP server. Each path is looked up inside *FOLDER* and nowhere else, also behind a link.

Each reply is capped and says how much it left out.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced.gitutil import GitError, run_git

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

SERVER = "code_intel_files"
#: The most lines and characters of one reply, and the most characters of one line in it.
MAX_LINES = 800
MAX_CHARS = 40_000
MAX_LINE = 1_000
SEARCH_TIMEOUT_S = 30.0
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


@cache
def _names(folder: Path) -> list[str]:
    """Every file under *folder*, by its path from there. Folders behind a link are not walked."""
    return sorted(os.path.relpath(os.path.join(at, name), folder) for at, _dirs, names in os.walk(folder) for name in names)


def files(folder: Path, path: str = "") -> str:
    """The files below a folder, or whose path matches a pattern."""
    want = path.strip().removeprefix("./").rstrip("/")
    names = [n for n in _names(folder) if want in ("", ".") or n == want or n.startswith(f"{want}/") or fnmatch.fnmatch(n, want)]
    return _capped(names, "files: ask for a folder or a narrower pattern") or f"no file matches {path!r}"


def read(folder: Path, path: str, first: int = 1, last: int | None = None) -> str:
    """The lines *first* to *last* of a file, each with its number."""
    root = folder.resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return f"no file {path!r} here: `files` lists what there is"
    lines = _lines(file.read_bytes().decode(errors="replace"))
    first = max(first, 1)
    asked = [f"{n}: {line}" for n, line in enumerate(lines[first - 1 : last], first)]
    return _capped(asked, f"lines: read on with `first` (the file has {len(lines)})") or f"{path} has {len(lines)} lines"


def search(folder: Path, pattern: str, path: str = "") -> str:
    """Each line that matches a regular expression, as ``path:line: text``."""
    if os.path.isabs(path) or ".." in Path(path).parts or path.startswith(":"):
        return f"{path!r} is not a folder or pattern in here"
    args = ("grep", "--no-index", "--no-color", "--no-column", "--no-heading", "--no-break", "-I", "-n", "-z", "-P", "-e", pattern, "--")
    try:
        found = run_git(folder, *args, path or ".", timeout=SEARCH_TIMEOUT_S, ok=(0, 1))  # 1: nothing matches
    except GitError as exc:
        return str(exc)
    rows = [row.split("\0", 2) for row in _lines(found) if row.count("\0") >= 2]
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


def server(folder: Path) -> dict[str, object]:
    """The table under ``mcp_servers`` of a codex config that gives one run these tools on *folder*."""
    package_root = str(Path(__file__).resolve().parents[2])  # so the server imports this code-intel
    return {
        "command": sys.executable,
        "args": ["-P", "-m", __name__, str(folder)],  # -P: no file of the folder it starts in stands in for a module of ours
        "env": {"PYTHONPATH": package_root},
        "enabled_tools": list(TOOLS),
        "default_tools_approval_mode": "approve",  # ``codex exec`` can ask no one, and rejects a call that needs a yes
        "required": True,  # else codex asks the model before the tools are there, and also when they never come
        "startup_timeout_sec": STARTUP_TIMEOUT_S,
        "tool_timeout_sec": TOOL_TIMEOUT_S,
    }


def serve(folder: Path) -> FastMCP:
    """The MCP server that codex starts: :data:`TOOLS` on *folder*."""
    from mcp.server.fastmcp import FastMCP  # here: the review itself never needs the library
    from mcp.types import ToolAnnotations

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    mcp = FastMCP("the files of the change's head")

    @mcp.tool(name="files", description=TOOLS["files"], annotations=read_only)
    def _files(path: str = "") -> str:
        return files(folder, path)

    @mcp.tool(name="search", description=TOOLS["search"], annotations=read_only)
    def _search(pattern: str, path: str = "") -> str:
        return search(folder, pattern, path)

    @mcp.tool(name="read", description=TOOLS["read"], annotations=read_only)
    def _read(path: str, first: int = 1, last: int | None = None) -> str:
        return read(folder, path, first, last)

    return mcp


if __name__ == "__main__":
    serve(Path(sys.argv[1])).run(transport="stdio")
