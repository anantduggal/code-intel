"""Which symbols a diff touches, read from both sides of each changed file.

The new side alone cannot say what a deletion touched: git places it after a line, and that line may end the function
that lost its tail or the function before one that is gone. So the changed files, and only those, are parsed as they were
and as they are. An added line counts in the symbol around it now, a removed line in the symbol that was around it. Parsing
is all this needs: no import is resolved and no call traced, so a usual change takes well under a second.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.checks import Index, own_lines_changed, own_span
from code_intel.review.coverage import coverage
from code_intel.review.engine import parse_range
from code_intel.review.linemap import Diff, FileDiff, git_diff
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import _plans, resolve_ref
from code_intel.review.sources import WORKTREE, Snapshot, read_blob
from pipeline.languages.base import LanguagePlugin
from pipeline.parse_cache import with_parse_session

#: The kinds a touched symbol can have. A line inside any other kind belongs to the symbol of these kinds around it.
KINDS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS})


@dataclass(frozen=True)
class TouchedSymbol:
    """A symbol of the new side. ``change``: ``added`` or ``modified``. ``lines``: its lines the diff added, or how many
    it lost when the diff only removed some."""

    node: Node
    change: str
    lines: int


@dataclass(frozen=True)
class Touched:
    symbols: list[TouchedSymbol]
    removed: list[Node]  # symbols of the old side that their file no longer has


def range_diff(repo: Path, spec: str | None) -> Diff:
    """The diff a range names (as :func:`code_intel.review.engine.parse_range` reads it), with both ends resolved."""
    base, head = parse_range(repo, spec)
    return git_diff(repo, resolve_ref(repo, base), head if head == WORKTREE else resolve_ref(repo, head))


def touched_symbols(repo: Path, diff: Diff) -> Touched:
    """The symbols *diff* adds, modifies and removes. A class counts only for a line outside its members: a method that
    changes, comes or goes is listed itself. A file the parser could not read before has its touched symbols modified,
    never added: nothing says they are new."""
    scratch = ScratchDir.create()
    try:
        base = _side(repo, diff.base, [f.old_path for f in diff.files if f.old_path], scratch.path / "base")
        head = _side(repo, diff.head, [f.new_path for f in diff.files if f.new_path], scratch.path / "head")
        unread = coverage(diff, base, head)
        out = Touched([], [])
        for f in diff.files:
            if f.new_path not in unread.unread_head:
                _file(f, base, head, f.old_path in unread.unread_base, out)
        return out
    finally:
        scratch.remove()


def _file(f: FileDiff, base: Index, head: Index, base_unread: bool, out: Touched) -> None:
    was = _symbols(base, f.old_path)
    now = _symbols(head, f.new_path)
    old = {_place(n): n for n in was}
    for n in now:
        before = old.pop(_place(n), None)
        if before is None and not base_unread:
            a, b = own_span(n, head.snap)
            out.symbols.append(TouchedSymbol(n, "added", b - a + 1))
        elif _modified(n, now, f.added_lines, head.snap) or (before is not None and _modified(before, was, f.removed_lines, base.snap)):
            lost = _lines_in(before, f.removed_lines, base.snap) if before is not None else 0
            out.symbols.append(TouchedSymbol(n, "modified", _lines_in(n, f.added_lines, head.snap) or lost))
    out.removed.extend(old.values())


def _symbols(side: Index, path: str | None) -> list[Node]:
    nodes = side.by_file.get(path, []) if path else []
    return sorted((n for n in nodes if n.kind in KINDS and n.start_line), key=lambda n: (n.start_line or 0, n.id))


def _place(n: Node) -> str:
    """What names a symbol within its file (``Cart.total:Method``): the same on both sides of a rename of the file."""
    return n.id.removeprefix(n.file_path)


def _modified(n: Node, peers: list[Node], changed: set[int], snap: Snapshot) -> bool:
    members = [m for m in peers if m is not n and _inside(m, n)]
    return own_lines_changed(n, members, changed, snap) if members else _lines_in(n, changed, snap) > 0


def _inside(m: Node, n: Node) -> bool:
    return (n.start_line or 0) < (m.start_line or 0) and (m.end_line or 0) <= (n.end_line or 0)


def _lines_in(n: Node, changed: set[int], snap: Snapshot) -> int:
    a, b = own_span(n, snap)
    return sum(1 for line in changed if a <= line <= b)


def _side(repo: Path, sha: str, paths: list[str], root: Path) -> Index:
    """One side of the changed files, parsed: the working tree where it is, a commit's files copied under *root*."""
    if sha == WORKTREE:
        files = [p for p in paths if (repo / p).is_file()]
        return Index.of(Snapshot(sha, sha, repo, _parsed(repo, files), files))
    files = []
    root.mkdir()
    for path in paths:
        source = read_blob(repo, sha, path)
        if source is not None:  # None: a submodule
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
            files.append(path)
    return Index.of(Snapshot(sha, sha, root, _parsed(root, files), files))


@with_parse_session
def _parsed(root: Path, files: list[str]) -> KnowledgeGraph:
    """The symbols of *files*, with the ids a build of the whole repository gives them."""
    ts, plans = _plans(root, files)
    return ts.build_languages([replace(p, plugins=[_ParseOnly(plugin) for plugin in p.plugins]) for p in plans]).graph


class _ParseOnly:
    """A language plug-in whose imports and calls phases do nothing."""

    def __init__(self, plugin: LanguagePlugin) -> None:
        self._plugin = plugin

    def __getattr__(self, name: str) -> Any:
        return getattr(self._plugin, name)

    def resolve_imports(self, graph: KnowledgeGraph, _symtab: object, _ctx: object) -> KnowledgeGraph:
        return graph

    trace_calls = resolve_imports
