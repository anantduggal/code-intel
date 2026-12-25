"""Which symbols a diff touches, read from both sides of each changed file.

The new side alone cannot say what a deletion touched: git places it after a line, and that line may end the function
that lost its tail or the function before one that is gone. So the changed files, and only those, are parsed as they were
and as they are. An added line counts in the symbol around it now, a removed line in the symbol that was around it. Parsing
is all this needs: no import is resolved and no call traced, so a usual change takes well under a second.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from code_intel.constants import SCOPE_KINDS, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.checks import Index, class_id_of, lines_outside, own_span, qual_of
from code_intel.review.class_fields import ChangedField, Field, FieldLines, changed_fields, field_lines
from code_intel.review.coverage import coverage
from code_intel.review.engine import parse_range
from code_intel.review.linemap import Diff, LineIndex, git_diff
from code_intel.review.own_code import Definition, dropped_attributes, module_level_lines, python_code, quiet_lines
from code_intel.review.removed_uses import is_dunder
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import _plans, git, hidden_files, resolve_ref
from code_intel.review.sources import WORKTREE, Snapshot, WorkingFiles, as_lines, read_blob, read_listed
from pipeline.languages import all_extensions
from pipeline.languages.base import LanguagePlugin
from pipeline.languages.of_file import suffix
from pipeline.parse_cache import with_parse_session
from pipeline.scan import leads_out, read_file

_RUNS = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK})  # what has code, not fields


@dataclass(frozen=True)
class TouchedSymbol:
    """A symbol of the new side. ``change``: ``added``, ``modified``, or ``text`` when its code is what it was and only a
    docstring, a comment, its layout or its place in the file changed (known for Python and TS/JS). ``lines``: its lines
    the diff added, or how many it lost when the diff only removed some."""

    node: Node
    change: str
    lines: int
    dropped: frozenset[str] = frozenset()  # a class: all that changed is that these attributes are gone
    fields: tuple[ChangedField, ...] = ()  # a class, a struct, an interface or an enum: which of its fields changed
    only_fields: bool = False  # nothing else of it did, so its methods are what they were
    field_lines: dict[str, list[int]] = field(default_factory=dict)  # where the new side declares each of them


@dataclass(frozen=True)
class Touched:
    symbols: list[TouchedSymbol]
    removed: list[Node]  # symbols of the old side that their file no longer has
    notes: list[str] = field(default_factory=list)  # what of the diff the symbols do not show
    unread: list[Node] = field(default_factory=list)  # symbols of the old side in the hunks of a file whose new side no parser reads


def range_diff(repo: Path, spec: str | None) -> Diff:
    """The diff a range names (as :func:`code_intel.review.engine.parse_range` reads it, or git's own form for one commit,
    ``A^!`` or ``A^-``), with both ends resolved."""
    base, head = _one_commit(repo, spec) or parse_range(repo, spec)
    return git_diff(repo, resolve_ref(repo, base), head if head == WORKTREE else resolve_ref(repo, head))


def _one_commit(repo: Path, spec: str | None) -> tuple[str, str] | None:
    """(parent, commit) of ``A^!`` or ``A^-`` for a commit with one parent; None for any other spec."""
    if not spec or spec.startswith("-") or not spec.endswith(("^!", "^-")):
        return None
    revs = str(git(repo, "rev-parse", "--revs-only", "--end-of-options", spec, check=False)).split()
    return (revs[1][1:], revs[0]) if len(revs) == 2 and revs[1].startswith("^") else None


def touched_symbols(repo: Path, diff: Diff) -> Touched:
    """The symbols *diff* adds, modifies and removes. A class counts only for a line outside its members: a method that
    changes, comes or goes is listed itself. A dunder method that goes changes its class too, because code uses it without
    naming it (``with``, ``==``). A file the parser could not read before has its touched symbols modified,
    never added: nothing says they are new."""
    scratch = ScratchDir.create()
    try:
        base = _side(repo, diff.base, [f.old_path for f in diff.files if f.old_path], scratch.path / "base")
        head = _side(repo, diff.head, [f.new_path for f in diff.files if f.new_path], scratch.path / "head")
        unread = coverage(diff, base, head)
        out = Touched([], [], [*unread.not_in_graph, *unread.notes])
        loose = []
        for f in diff.files:
            if f.new_path not in unread.unread_head and f.hunks:
                was, now = _File(base, f.old_path, f.removed_lines), _File(head, f.new_path, f.added_lines)
                _compare(was, now, f.old_path in unread.unread_base, out)
                if was.outside_symbols() or now.outside_symbols():
                    loose.append(f.new_path or f.old_path or "")
            elif f.hunks:
                was = _File(base, f.old_path, {line for h in f.hunks for line in range(h.old_start, h.old_start + h.old_len)})
                out.unread.extend(n for n in was.symbols if was.changed_in(n))
        if loose:
            shown = ", ".join(loose[:3]) + (f" and {len(loose) - 3} more files" if len(loose) > 3 else "")
            out.notes.append(f"code outside every function and class changed in {shown}; what reads it is not followed")
        return out
    finally:
        scratch.remove()


def symbols_in(repo: Path, sha: str, paths: Collection[str], read: Callable[[str], bytes | None] | None = None) -> dict[str, list[Node]]:
    """The symbols of these files alone, at one commit or in the working tree, as their parsers read them. *read* gives a file of a tree
    that the repository does not hold."""
    scratch = ScratchDir.create()
    try:
        side = _side(repo, sha, sorted(paths), scratch.path / "side", read)
        return {path: [n for n in side.by_file.get(path, []) if n.kind in SCOPE_KINDS and n.start_line] for path in paths}
    finally:
        scratch.remove()


@dataclass(frozen=True)
class OldFile:
    """A changed file as it was. ``places``: what names each symbol within it (see ``_place``). ``around``: each line it
    lost, and the places of the symbols that were around it, outermost first."""

    places: frozenset[str]
    around: dict[int, list[str]]


def old_files(repo: Path, diff: Diff) -> dict[str, OldFile]:
    """The files that lost lines and are still there, by their new path."""
    files = {f.old_path: f for f in diff.files if f.old_path and f.new_path and f.removed_lines}
    if not files:
        return {}
    scratch = ScratchDir.create()
    try:
        base = _side(repo, diff.base, list(files), scratch.path / "base")
    finally:
        scratch.remove()
    out = {}
    for path, f in files.items():
        nodes = [n for n in base.by_file.get(path, []) if n.start_line]
        index = LineIndex([(n.start_line or 0, n.end_line or n.start_line or 0, _place(n)) for n in nodes])
        out[f.new_path or ""] = OldFile(frozenset(map(_place, nodes)), {line: index.owners(line) for line in f.removed_lines})
    return out


def _compare(was: _File, now: _File, was_unread: bool, out: Touched) -> None:
    old = {_place(n): n for n in was.symbols}
    here = {_place(n) for n in now.symbols}
    lost_dunders = {(class_id_of(m) or "").removeprefix(m.file_path) for p, m in old.items() if p not in here and is_dunder(m.name)}
    for n in now.symbols:
        before = old.pop(_place(n), None)
        if before is None and not was_unread:
            out.symbols.append(TouchedSymbol(n, "added", sum(b - a + 1 for a, b in now.spans(n))))
            continue
        added, removed = now.changed_in(n), was.changed_in(before) if before is not None else []
        code, code_before = now.code(n), was.code(before) if before is not None else None
        if code is not None and code_before is not None:
            modified = code != code_before
        else:
            modified = any(ln not in now.quiet for ln in added) or any(ln not in was.quiet for ln in removed)
        implicit = _place(n) in lost_dunders
        if modified or added or removed or implicit:
            dropped = dropped_attributes(was.defined(before), now.defined(n)) if modified and before is not None else frozenset()
            fields, only = _fields_of(was, before, removed, now, n, added) if modified and before is not None else ((), False)
            only = only and not implicit
            text = only and not fields and code is None  # a comment in a language that is judged by line
            change = "modified" if (modified and not text) or implicit else "text"
            out.symbols.append(
                TouchedSymbol(
                    n,
                    change,
                    len(added) or len(removed),
                    dropped if not implicit else frozenset(),
                    fields,
                    only and bool(fields),
                    now.declared(n, fields),
                )
            )
    out.removed.extend(old.values())


def _fields_of(
    was: _File, before: Node, removed: list[int], now: _File, n: Node, added: list[int]
) -> tuple[tuple[ChangedField, ...], bool]:
    """The fields of a class that the changed lines are about, and whether they are about nothing else."""
    if n.kind in _RUNS or was.lines is None or now.lines is None:
        return (), False
    lost, gained = ({name for ln in lines for name in side.at(ln)} for side, lines in ((was.lines, removed), (now.lines, added)))
    only = not was.lines.other.intersection(removed) and not now.lines.other.intersection(added)
    return tuple(changed_fields(was.fields(before), now.fields(n), lost, gained)), only


class _File:
    """One side of a changed file: its symbols, the lines the diff changed on this side, and what is code in it."""

    def __init__(self, side: Index, path: str | None, changed: set[int]) -> None:
        nodes = side.by_file.get(path, []) if path else []
        self.symbols = sorted((n for n in nodes if n.kind in SCOPE_KINDS and n.start_line), key=lambda n: (n.start_line or 0, n.id))
        self.snap = side.snap
        self.changed = changed
        self.path = path or ""
        self.quiet: set[int] = set()
        self.lines: FieldLines | None = None
        self.definitions: dict[str, list[Definition]] = {}
        self.members: defaultdict[str, list[Node]] = defaultdict(list)  # qualified name -> the symbols in it, at any depth
        for n in self.symbols:
            around = qual_of(n.id).rpartition(".")[0]
            while around:
                self.members[around].append(n)
                around = around.rpartition(".")[0]
        if path and self.symbols:
            source = (self.snap.root / path).read_bytes()
            if self.snap.is_python(path):
                self.definitions = python_code(source, {qual_of(n.id) for n in self.symbols}) or {}
            else:
                self.quiet = quiet_lines(path, source)
            self.lines = field_lines(path, source)

    def outside_symbols(self) -> set[int]:
        """The changed lines that are code and in no symbol (Python: an import is not counted)."""
        source = self.source()
        if source is None or not self.changed:
            return set()
        if self.snap.is_python(self.path):
            return self.changed & module_level_lines(source)
        own = {ln for n in self.symbols for a, b in self.spans(n) for ln in range(a, b + 1)}
        lines = as_lines(source.decode("utf-8", "replace"))
        quiet = quiet_lines(self.path, source)
        return {ln for ln in self.changed - own - quiet if ln <= len(lines) and lines[ln - 1].strip()}

    def source(self) -> bytes | None:
        """None for no file, or one in no language that a plug-in reads."""
        return read_file(self.snap.root, self.path) if suffix(self.path) in all_extensions() or self.snap.language(self.path) else None

    def defined(self, n: Node) -> list[Definition]:
        return self.definitions.get(qual_of(n.id), [])

    def code(self, n: Node) -> list[str] | None:
        """The symbol's code; None when it was not read apart from its text."""
        return [d.code for d in self.defined(n)] or None

    def spans(self, n: Node) -> list[tuple[int, int]]:
        """The symbol's lines: a property's setter is not in its node's span."""
        return [(d.first, d.last) for d in self.defined(n)] or [own_span(n, self.snap)]

    def fields(self, n: Node) -> list[Field]:
        members = [s for m in self.members[qual_of(n.id)] for s in self.spans(m)]
        found = self.lines.within(self.spans(n)) if self.lines is not None else []
        return [f for f in found if not any(a <= f.first and f.last <= b for a, b in members)]

    def declared(self, n: Node, changed: tuple[ChangedField, ...]) -> dict[str, list[int]]:
        names = {f.name for f in changed}
        out: dict[str, list[int]] = {}
        for f in self.fields(n) if names else ():
            if f.name in names:
                out.setdefault(f.name, []).extend(range(f.first, f.last + 1))
        return out

    def changed_in(self, n: Node) -> list[int]:
        """The changed lines of the symbol outside its members; a blank line between members is nobody's."""
        spans = self.spans(n)
        members = [s for m in self.members[qual_of(n.id)] for s in self.spans(m)]
        lines = lines_outside(self.changed, spans, members)
        return [ln for ln in lines if self.snap.line(n.file_path, ln).strip()] if members else lines


def _place(n: Node) -> str:
    """What names a symbol within its file (``Cart.total:Method``): the same on both sides of a rename of the file, and
    of an edit that makes a function a React component or a hook."""
    kind = NodeKind.FUNCTION if n.kind in (NodeKind.COMPONENT, NodeKind.HOOK) else n.kind
    return f":{qual_of(n.id)}:{kind}"


def _side(repo: Path, sha: str, paths: list[str], root: Path, read: Callable[[str], bytes | None] | None = None) -> Index:
    """One side of the changed files, parsed: the working tree where it is, and copied under *root* a commit's files, or those of a
    working tree where the user hides changes from git."""
    listed = WorkingFiles(())
    if sha == WORKTREE:
        gone = leads_out(repo, paths)
        files = [p for p in paths if (repo / p).is_file() and p not in gone]
        listed = WorkingFiles(files, hidden_files(repo))
        if all(listed.is_hidden(repo, p) is None for p in files):  # a link can lead to a hidden one
            return Index.of(Snapshot(sha, sha, repo, parsed_files(repo, files), files))
    files = []
    root.mkdir()
    for path in paths:
        source = read(path) if read else read_listed(repo, path, listed) if sha == WORKTREE else read_blob(repo, sha, path)
        if source is not None:  # None: a submodule
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
            files.append(path)
    copied = repo if sha == WORKTREE else None
    return Index.of(Snapshot(sha, sha, root, parsed_files(root, files), files, copied=copied, hidden=listed.hidden))


@with_parse_session
def parsed_files(root: Path, files: list[str]) -> KnowledgeGraph:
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
