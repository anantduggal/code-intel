"""Which symbols a diff touches, read from both sides of each changed file.

The new side alone cannot say what a deletion touched: git places it after a line, and that line may end the function
that lost its tail or the function before one that is gone. So the changed files, and only those, are parsed as they were
and as they are. An added line counts in the symbol around it now, a removed line in the symbol that was around it. Parsing
is all this needs: no import is resolved and no call traced, so a usual change takes well under a second.
"""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

from tree_sitter import Tree

from code_intel.constants import MEMBER_INSTALLATIONS, SCOPE_KINDS, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node, is_unnamed
from code_intel.review.annotations import Annotated, in_the_words_of
from code_intel.review.checks import Index, class_id_of, lines_outside, own_span, qual_of
from code_intel.review.class_fields import ChangedField, Field, FieldLines, changed_fields, field_lines
from code_intel.review.coverage import coverage
from code_intel.review.engine import parse_range
from code_intel.review.fields import _module_names
from code_intel.review.file_values import VALUE_KINDS, file_values
from code_intel.review.go_types_same import GoTypes
from code_intel.review.heads import (
    ASKED,
    LESS_TO_SET,
    NEW,
    TYPE_PARAMETERS,
    Differs,
    FieldDeclarations,
    Head,
    _function_at,
    differs,
    exported_apart,
    head_of,
    is_asked_for,
)
from code_intel.review.linemap import Diff, LineIndex, git_diff
from code_intel.review.own_code import Definition, comments_of, dropped_attributes, module_level_lines, python_code, quiet_lines
from code_intel.review.parameters import TS
from code_intel.review.removed_uses import asks_who_uses, runs_unnamed
from code_intel.review.scratch import ScratchDir
from code_intel.review.snapshot import _plans, git, hidden_files, resolve_ref
from code_intel.review.sources import WORKTREE, Snapshot, WorkingFiles, as_lines, read_blob, read_listed
from code_intel.review.ts_types import Sides, Types
from pipeline.call_tracer import _is_property
from pipeline.languages import all_extensions
from pipeline.languages.base import LanguagePlugin
from pipeline.languages.grammars import syntax_tree
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.parse_cache import with_parse_session
from pipeline.scan import leads_out
from pipeline.source import parse_python, read_source
from pipeline.ts_parser import ASSIGNED_FUNCTION_AT, MEMBER_BODY
from pipeline.workspace_graph import FRONTEND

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
    differs: Differs | None = None  # what of its declaration is another now; None where that is not known
    before: Node | None = None  # the symbol of the old side
    fields_differ: dict[str, Differs] = field(default_factory=dict)  # the same of each changed field, which an interface's method is, too
    before_function_at: tuple[int, int] | None = None
    function_at: tuple[int, int] | None = None


@dataclass(frozen=True)
class Touched:
    symbols: list[TouchedSymbol]
    removed: list[Node]  # symbols of the old side that their file no longer has
    notes: list[str] = field(default_factory=list)  # what of the diff the symbols do not show
    loose: list[str] = field(default_factory=list)  # files with changed code in no symbol, of which nothing else here tells
    unread: list[Node] = field(default_factory=list)  # symbols of the old side in the hunks of a file whose new side no parser reads
    values: list[Node] = field(default_factory=list)  # constants and variables of a file that have another type or value now
    new_values: list[Node] = field(default_factory=list)  # those that are new in their file, but for one that only moved there
    sides: Sides | None = None  # what was read of TypeScript for it
    go: GoTypes | None = None  # what was read of Go for it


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
    changes, comes or goes is listed itself. One that the language calls by itself changes its class when it goes, too, because
    code uses it without naming it (``with``, ``==``, ``new Cart()``). A file the parser could not read before has its touched symbols modified,
    never added: nothing says they are new."""
    scratch = ScratchDir.create()
    try:
        base = _side(repo, diff.base, [f.old_path for f in diff.files if f.old_path], scratch.path / "base", with_file_uses=False)
        head = _side(repo, diff.head, [f.new_path for f in diff.files if f.new_path], scratch.path / "head", with_file_uses=False)
        unread = coverage(diff, base, head)
        had, has = _variables(base), _variables(head)
        sides, go = Sides(repo, diff), GoTypes(repo, diff)
        out = Touched([], [], [*unread.not_in_graph, *unread.notes], sides=sides, go=go)
        came: list[tuple[_File, int]] = []  # the added symbols, by their place in ``out.symbols``
        went: list[tuple[_File, Node]] = []
        gone: set[tuple[str, tuple[str, ...]]] = set()  # name and value of the constants that a file has no more
        fresh: list[tuple[Node, tuple[str, ...]]] = []
        for f in diff.files:
            if f.new_path not in unread.unread_head and f.hunks:
                was, now = _File(base, f.old_path, f.removed_lines, had), _File(head, f.new_path, f.added_lines, has)
                _compare(was, now, sides, go, f.old_path in unread.unread_base, out, came, went)
                lost = {name: value for name, value in was.values.items() if name not in {*now.values, *now.variables}}
                gone |= {(name, value.code) for name, value in lost.items()}
                fresh += [(now.variables[name], now.values[name].code) for name in now.only(was)]
                # Who imports a constant that is exported no more is not found by who reads its value.
                told = {name for name in now.with_value(was) if was.values[name].is_told_by(now.values[name])}
                # each of them by ``removed_uses.passed_on``, but for one that is a function or a type now: of that not every use is told
                looked_up = lost.keys() - {n.name for n in now.symbols} if asks_who_uses(was.path) else set[str]()
                if was.outside_symbols({*told, *looked_up}) or now.outside_symbols({*told, *now.only(was)}):
                    out.loose.append(f.new_path or f.old_path or "")
            elif f.hunks:
                was = _File(base, f.old_path, {line for h in f.hunks for line in range(h.old_start, h.old_start + h.old_len)})
                out.unread.extend(n for n in was.symbols if was.changed_in(n))
        _pair(out, sides, go, came, went)
        out.new_values.extend(n for n, code in fresh if (n.name, code) not in gone)
        return out
    finally:
        scratch.remove()


def not_followed(files: list[str]) -> list[str]:
    """The note on changed code that is in no symbol, in these files."""
    shown = ", ".join(files[:3]) + (f" and {len(files) - 3} more files" if len(files) > 3 else "")
    return [f"code outside every function and class changed in {shown}; what reads it is not followed"] if files else []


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


def _variables(side: Index) -> dict[str, dict[str, Node]]:
    """The constants and variables of each file by name, in the order of their lines."""
    out: defaultdict[str, dict[str, Node]] = defaultdict(dict)
    for n in sorted(side.nodes.values(), key=lambda n: (n.start_line or 0, n.id)):
        if n.kind in VALUE_KINDS:
            out[n.file_path][qual_of(n.id)] = n
    return out


def _compare(
    was: _File,
    now: _File,
    sides: Sides,
    go: GoTypes,
    was_unread: bool,
    out: Touched,
    came: list[tuple[_File, int]],
    went: list[tuple[_File, Node]],
) -> None:
    old = {was.places[n.id]: n for n in was.symbols}
    here = set(now.places.values())
    lost: defaultdict[str, set[str]] = defaultdict(set)  # by class: its methods that are gone and that the language calls by itself
    for place, m in old.items():
        if place not in here and runs_unnamed(m):
            lost[(class_id_of(m) or "").removeprefix(m.file_path)].add(m.name)
    for n in now.symbols:
        before = old.pop(now.places[n.id], None)
        if before is None and not was_unread:
            out.symbols.append(
                TouchedSymbol(n, "added", sum(b - a + 1 for a, b in now.spans(n)), differs=now.new(n), function_at=now.function_point(n))
            )
            came.append((now, len(out.symbols) - 1))
            continue
        added, removed = now.changed_in(n), was.changed_in(before) if before is not None else []
        code, code_before = now.code(n), was.code(before) if before is not None else None
        if code is not None and code_before is not None:
            modified = code != code_before
        else:
            modified = any(ln not in now.quiet for ln in added) or any(ln not in was.quiet for ln in removed)
        implicit = lost.get(now.places[n.id], set())
        if modified or added or removed or implicit:
            dropped = dropped_attributes(was.defined(before), now.defined(n)) if modified and before is not None else frozenset()
            fields, only = _fields_of(was, before, removed, now, n, added) if modified and before is not None else ((), False)
            fields_differ = _fields_differ(was, before, now, n, sides, go, fields) if before is not None else {}
            if suffix(now.written) == ".go":  # ``Data interface{}`` that becomes ``Data any``
                same = {f.name for f in fields if f.change == "changed" and f.name in fields_differ and not fields_differ[f.name].what}
                fields = tuple(replace(f, change="moved") if f.name in same else f for f in fields if f.name not in same or f.has_moved)
            only = only and implicit <= {"constructor"}  # who builds one is asked by itself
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
                    _differs(was, before, now, n, sides, go, implicit) if change == "modified" and before is not None else None,
                    before,
                    fields_differ,
                    was.function_point(before) if before is not None else None,
                    now.function_point(n),
                )
            )
    out.removed.extend(old.values())
    went.extend((was, n) for n in old.values())
    out.values.extend(now.variables[name] for name in now.with_value(was) if was.values[name].code != now.values[name].code)


def _pair(out: Touched, sides: Sides, go: GoTypes, came: list[tuple[_File, int]], went: list[tuple[_File, Node]]) -> None:
    """A symbol that went from one file and came in another is compared with what it was there: who uses it through an import that hands it on, or
    in the same package of Go, has no line of the diff. Only where one of its name went and one came. In Go each package by itself: one that is in
    another package now is a new one, and whoever uses it has to say so."""
    old: defaultdict[tuple[str, str], list[tuple[_File, Node]]] = defaultdict(list)
    new: defaultdict[tuple[str, str], list[tuple[_File, int]]] = defaultdict(list)

    def place_of(file: _File, n: Node) -> tuple[str, str]:
        return str(PurePosixPath(n.file_path).parent) if n.file_path.endswith(".go") else "", file.places[n.id]

    for file, n in went:
        old[place_of(file, n)].append((file, n))
    for file, at in came:
        new[place_of(file, out.symbols[at].node)].append((file, at))
    for place, found in new.items():
        if len(found) != 1 or len(old[place]) != 1:
            continue
        (now, at), (was, before) = found[0], old[place][0]
        n = out.symbols[at].node
        out.symbols[at] = replace(
            out.symbols[at],
            differs=_differs(was, before, now, n, sides, go, ()),
            before=before,
            before_function_at=was.function_point(before),
        )


def _differs(was: _File, before: Node, now: _File, n: Node, sides: Sides, go: GoTypes, implicit: Collection[str]) -> Differs | None:
    """*implicit*: the methods that the class has no more and that the language calls by itself."""
    old, new = was.head(before), now.head(n)
    if old is None or new is None or now.root is None:
        return None
    retyped, is_run_otherwise = frozenset[str](), False
    if n.kind in _RUNS and (had := was.annotated(before)) is not None and (has := now.annotated(n)) is not None:
        new, retyped = in_the_words_of(had, has, old, new)
        # a body that this Python cannot read is not known to be the same
        is_run_otherwise = bool(retyped) and (had.asks != has.asks or (ran := was.runs(before)) is None or ran != now.runs(n))
    found = _compared(was, old, now, new, sides, go, is_exported_apart=exported_apart(now.root, n.name))
    has_no_constructor = "constructor" in implicit
    more = ["a method that Python calls by itself is gone"] if implicit and not has_no_constructor else []
    if len(was.defined(before)) > len(now.defined(n)) and _is_property(n):
        more.append(LESS_TO_SET)
    return replace(
        found, what=(*found.what, *more), has_no_constructor=has_no_constructor, retyped=retyped, is_run_otherwise=is_run_otherwise
    )


def _compared(was: _File, old: Head, now: _File, new: Head, sides: Sides, go: GoTypes, *, is_exported_apart: bool) -> Differs:
    """By the types where the language of the file has somebody who reads them. In TypeScript once more as who calls a function sees it."""
    if suffix(now.written) == ".go":
        return differs(old, new, is_exported_apart=is_exported_apart, is_one=go.same(was.path, now.path))
    if suffix(now.written) not in TS:
        return differs(old, new, is_exported_apart=is_exported_apart)
    places = sides, was.path, now.path, old.function, new.function
    found = differs(old, new, is_exported_apart=is_exported_apart, is_one=Types(*places).says_one)
    if not found.what or new.function is None:
        return found
    types = Types(*places, for_a_call=True)
    seen = {*differs(old, new, is_exported_apart=is_exported_apart, is_one=types.says_one).what}
    if types.asks_no_other:
        seen.discard(TYPE_PARAMETERS)
    return replace(found, unseen=frozenset({*found.what} - seen))


def _fields_differ(
    was: _File, before: Node, now: _File, n: Node, sides: Sides, go: GoTypes, fields: tuple[ChangedField, ...]
) -> dict[str, Differs]:
    out = {}
    left, right = (FieldDeclarations(), FieldDeclarations()) if len(fields) > 1 else (None, None)
    try:
        for f in fields:
            if f.change == "added":
                out[f.name] = now.new(n, f.name, right)
            elif (
                f.change == "changed"
                and (old := was.head(before, f.name, left)) is not None
                and (new := now.head(n, f.name, right)) is not None
            ):
                out[f.name] = _compared(was, old, now, new, sides, go, is_exported_apart=False)
    finally:
        # A caller may keep the exception and its traceback, including this frame.
        if left is not None and right is not None:
            left.close()
            right.close()
    return out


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

    def __init__(self, side: Index, path: str | None, changed: set[int], variables: Mapping[str, dict[str, Node]] | None = None) -> None:
        nodes = side.by_file.get(path, []) if path else []
        self.symbols = sorted((n for n in nodes if n.kind in SCOPE_KINDS and n.start_line), key=lambda n: (n.start_line or 0, n.id))
        self.nodes = side.nodes
        self.places = _places(self.symbols)
        self.snap = side.snap
        self.changed = changed
        self.path = path or ""
        self.quiet: set[int] = set()
        self.definitions: dict[str, list[Definition]] = {}
        self.members: defaultdict[str, list[Node]] = defaultdict(list)  # qualified name -> the symbols in it, at any depth
        self.accessors: defaultdict[tuple[int | None, int | None], list[Node]] = defaultdict(list)
        for n in self.symbols:
            if _installed_accessor(n):
                self.accessors[n.start_line, n.end_line].append(n)
            around = qual_of(n.id).rpartition(".")[0]
            while around:
                self.members[around].append(n)
                around = around.rpartition(".")[0]
        self.variables = (variables or {}).get(path or "", {})
        within = {ln for n in self.symbols for a, b in self.spans(n) for ln in range(a, b + 1)} if self.variables else set[int]()
        own = {qualified: (n.name, n.start_line) for qualified, n in self.variables.items() if n.start_line and n.start_line not in within}
        apart = {(n.start_line, n.end_line) for n in self.symbols if n.start_line and n.end_line}
        text = self.source() if variables is not None else None  # none for a submodule: that is a folder
        self.values = file_values(self.path, text, own, apart, lambda: self.tree) if text is not None else {}
        if path and self.symbols:
            if self.snap.is_python(path):
                self.definitions = python_code(self._bytes, {qual_of(n.id) for n in self.symbols}) or {}
            else:
                self.quiet = quiet_lines(path, self._bytes, changed, lambda: self.tree)

    @cached_property
    def _bytes(self) -> bytes:
        """The file, read once: somebody may save it while it is looked at, and lines of one moment do not fit the tree of another."""
        return read_source(self.snap.root / self.path, fresh=True)

    @cached_property
    def lines(self) -> FieldLines | None:
        """The fields of the file, for who asks about a class of it."""
        return field_lines(self.path, self._bytes) if self.path and self.symbols else None

    def only(self, other: _File) -> list[str]:
        """The names of the constants and variables that this side has and the other one does not declare: a ``let``, or a constant that is
        not exported, is no symbol of the graph, and declared all the same."""
        return [name for name in self.variables if name in self.values and name not in {*other.values, *other.variables}]

    def with_value(self, other: _File) -> list[str]:
        """The names of the constants and variables whose values can be compared with those of the other side."""
        return [name for name in self.variables if name in self.values and name in other.values]

    def outside_symbols(self, told: Collection[str]) -> set[int]:
        """The changed lines that are code and in no symbol (Python: an import is not counted), and that hold nothing but constants and
        variables of the file whose change is *told* by itself."""
        source = self.source()
        if source is None or not self.changed:
            return set()
        lines_told, not_told = (
            {ln for name, value in self.values.items() if (name in told) == here for ln in value.lines} for here in (True, False)
        )
        if self.snap.is_python(self.path):
            return (self.changed - (lines_told - not_told)) & module_level_lines(source)
        own = {ln for n in self.symbols for a, b in self.spans(n) for ln in range(a, b + 1)}
        lines = as_lines(source.decode("utf-8", "replace"))
        quiet = self.quiet if self.symbols else quiet_lines(self.path, source, self.changed)
        left = {ln for ln in self.changed - own - quiet - (lines_told - not_told) if ln <= len(lines) and lines[ln - 1].strip()}
        return left - comments_of(self.path, source, left)

    @cached_property
    def tree(self) -> Tree | None:
        """The file as the grammar of its language reads it, once for all that is asked of it; None where there is no grammar. What cannot be read
        is an error in it: a macro in C is one, and no matter of the other functions."""
        return syntax_tree(self.written, self._bytes, in_part=True) if self.path and self._bytes else None

    @property
    def root(self) -> Any | None:
        return self.tree.root_node if self.tree is not None else None

    @cached_property
    def written(self) -> str:
        """The path with the ending of its language: a program has none of its own (``bin/ship``)."""
        return self.path if suffix(self.path) else as_text_says(self.path, self._bytes)

    def head(self, n: Node, field_name: str | None = None, fields: FieldDeclarations | None = None) -> Head | None:
        """What the declaration of the symbol, or of this field in it, says beside its body."""
        if self.root is None:
            return None
        members = [s for m in self.members[qual_of(n.id)] for s in self.spans(m)] if n.kind not in _RUNS and field_name is None else []
        point = self.function_point(n) if field_name is None else None
        return head_of(self.root, self.written, field_name or n.name, *own_span(n, self.snap), members, point, fields=fields)

    def _member_body(self, n: Node) -> Node | None:
        body_id = (n.metadata or {}).get(MEMBER_BODY)
        if body_id is None:
            return None
        # The parser resolves suppliers in this file. Its metadata uses the TS stage's path, before the file is moved to its real path.
        if body_id.startswith(f"{FRONTEND}/{n.file_path}:"):
            body_id = body_id.removeprefix(f"{FRONTEND}/")
        return self.nodes.get(body_id)

    def function_point(self, n: Node) -> tuple[int, int] | None:
        """The exact syntax point of a supplied function on this side of the diff."""
        meta = n.metadata or {}
        body = self._member_body(n)
        assigned = (body.metadata or {}) if body is not None else meta if MEMBER_INSTALLATIONS in meta else {}
        if (point := assigned.get(ASSIGNED_FUNCTION_AT)) is not None:
            return point[0] - 1, point[1]
        if (handed := meta.get("handed")) is not None:
            return own_span(n, self.snap)[0] - 1, handed
        return None

    def new(self, n: Node, field_name: str | None = None, fields: FieldDeclarations | None = None) -> Differs:
        """What is said of one that was not there before."""
        owner = qual_of(n.id) if field_name is not None else qual_of(n.id).rpartition(".")[0]
        is_member = any(s.kind == NodeKind.INTERFACE and qual_of(s.id) == owner for s in self.symbols)
        asks = is_member and self.root is not None and is_asked_for(self.root, field_name or n.name, *own_span(n, self.snap), fields=fields)
        return ASKED if asks else NEW

    def source(self) -> bytes | None:
        """None for no file, or one in no language that a plug-in reads."""
        if suffix(self.path) not in all_extensions() and not self.snap.language(self.path):
            return None
        try:
            return None if leads_out(self.snap.root, [self.path]) else self._bytes
        except (OSError, ValueError):  # it went, or a folder; ValueError: a null character
            return None

    def defined(self, n: Node) -> list[Definition]:
        return self.definitions.get(qual_of(n.id), [])

    def annotated(self, n: Node) -> Annotated | None:
        """A function of Python with its types, and what their names mean in this file."""
        if not self.snap.is_python(self.path):
            return None
        returns = next((d.returns for d in self.defined(n) if d.first <= (n.start_line or 0) <= d.last), None)
        return Annotated.of(n.parameters, returns, n.decorators or (), self._names)

    @cached_property
    def _python(self) -> ast.Module | None:
        try:
            return parse_python(self._bytes)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            return None

    @cached_property
    def _names(self) -> dict[str, str]:
        return _module_names(self._python) if self._python is not None else {}

    def runs(self, n: Node) -> list[str] | None:
        """The body of a function of Python with all that is defined in it, without its docstring."""
        for node in ast.walk(self._python) if self._python is not None else ():
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == n.name:
                if min([node.lineno, *(d.lineno for d in node.decorator_list)]) <= (n.start_line or 0) <= node.lineno:
                    return [ast.dump(part) for part in node.body[ast.get_docstring(node, clean=False) is not None :]]
        return None

    def code(self, n: Node) -> list[str] | None:
        """The symbol's code; None when it was not read apart from its text."""
        return [d.code for d in self.defined(n)] or None

    def spans(self, n: Node) -> list[tuple[int, int]]:
        """The symbol's lines: a property's setter is not in its node's span, nor are the signatures that TypeScript has above a function."""
        return [(d.first, d.last) for d in self.defined(n)] or [own_span(n, self.snap), *self._signatures.get(qual_of(n.id), ())]

    @cached_property
    def _signatures(self) -> dict[str, list[tuple[int, int]]]:
        """By the name of a function at the top of the file the lines of those that stand there without a body."""
        found: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
        if PurePosixPath(self.path).suffix in TS and self.root is not None:
            for node in self.root.named_children:
                one = node.child_by_field_name("declaration") or node
                if one.type == "function_signature" and (name := one.child_by_field_name("name")) is not None:
                    found[name.text.decode("utf-8", "replace")].append((node.start_point[0] + 1, node.end_point[0] + 1))
        return found

    def fields(self, n: Node) -> list[Field]:
        members = [s for m in self.members[qual_of(n.id)] for s in self.spans(m)]
        found = self.lines.within(self.spans(n)) if self.lines is not None else []
        return [f for f in found if not any(a <= f.first and f.last <= b for a, b in members)]

    @staticmethod
    def _installs_on_receiver(member: Node, owner: Node) -> bool:
        metadata = member.metadata or {}
        return (
            MEMBER_INSTALLATIONS in metadata
            and metadata.get("nested_in") == owner.id
            and qual_of(member.id).startswith(f"{qual_of(owner.id)}.this.")
        )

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
        if (body := self._member_body(n)) is not None:
            spans += self.spans(body)
        # TypeScript code that installs a member on its receiver is affected when the installed function changes.
        may_install = n.kind in _RUNS and suffix(self.written) in TS
        members = [
            span
            for member in self.members[qual_of(n.id)]
            if not (may_install and self._installs_on_receiver(member, n))
            for span in self.spans(member)
        ]
        if _installed_accessor(n) and len(siblings := self.accessors[n.start_line, n.end_line]) > 1 and self.root is not None:
            point = self.function_point(n)
            function = _function_at(self.root, point) if point is not None else None
            if function is not None:
                first, last = function.start_point.row + 1, function.end_point.row + 1
                for sibling in siblings:
                    if sibling.id == n.id or (point := self.function_point(sibling)) is None:
                        continue
                    if (other := _function_at(self.root, point)) is not None:
                        # A descriptor's options and its shared lines still belong to both accessors.
                        members += [
                            (other.start_point.row + 1, min(first - 1, other.end_point.row + 1)),
                            (max(last + 1, other.start_point.row + 1), other.end_point.row + 1),
                        ]
        lines = lines_outside(self.changed, spans, members)
        return [ln for ln in lines if self.snap.line(n.file_path, ln).strip()] if members else lines


def _places(nodes: Iterable[Node]) -> dict[str, str]:
    """By the ids of the symbols of a file: what names each within it, on both sides. A function without a name is known by the call that gets it,
    ``app.get("/x")``, and its turn among those that are written alike; its id has the turn among all, and one more route above changes that."""
    out, turns = dict[str, str](), Counter[str]()
    for n in nodes:
        place = _place(n)
        if accessor := _installed_accessor(n):
            qualified = n.id.removeprefix(f"{n.file_path}:").rpartition(":")[0]
            stem, _, turn = qualified.rpartition("#")
            place = f":{stem if turn.isdecimal() else qualified}:{n.kind}:{accessor}"
            turns[place] += 1
            place += f"#{turns[place]}"
        elif is_unnamed(n.id, n.name):
            place = f":{qual_of(n.id).rpartition('#')[0]}:{n.name}"
            turns[place] += 1
            place += f"#{turns[place]}"
        out[n.id] = place
    return out


def _installed_accessor(n: Node) -> str:
    meta = n.metadata or {}
    return meta.get("accessor", "") if MEMBER_INSTALLATIONS in meta else ""


def _place(n: Node) -> str:
    """What names a symbol within its file (``Cart.total:Method``): the same on both sides of a rename of the file, and
    of an edit that makes a function a React component or a hook."""
    kind = NodeKind.FUNCTION if n.kind in (NodeKind.COMPONENT, NodeKind.HOOK) else n.kind
    return f":{qual_of(n.id)}:{kind}"


def _side(
    repo: Path, sha: str, paths: list[str], root: Path, read: Callable[[str], bytes | None] | None = None, *, with_file_uses: bool = True
) -> Index:
    """One side of the changed files, parsed: the working tree where it is, and copied under *root* a commit's files, or those of a
    working tree where the user hides changes from git."""
    listed = WorkingFiles(())
    if sha == WORKTREE:
        gone = leads_out(repo, paths)
        files = [p for p in paths if (repo / p).is_file() and p not in gone]
        listed = WorkingFiles(files, hidden_files(repo))
        if all(listed.is_hidden(repo, p) is None for p in files):  # a link can lead to a hidden one
            return Index.of(Snapshot(sha, sha, repo, parsed_files(repo, files, with_file_uses=with_file_uses), files))
    files = []
    root.mkdir()
    for path in paths:
        source = (
            read(path) if read else read_listed(repo, path, listed, raw=True) if sha == WORKTREE else read_blob(repo, sha, path, raw=True)
        )
        if source is not None:  # None: a submodule
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source)
            files.append(path)
    copied = repo if sha == WORKTREE else None
    return Index.of(
        Snapshot(sha, sha, root, parsed_files(root, files, with_file_uses=with_file_uses), files, copied=copied, hidden=listed.hidden)
    )


@with_parse_session
def parsed_files(root: Path, files: list[str], *, with_file_uses: bool = True) -> KnowledgeGraph:
    """The symbols of *files*, with the ids a build of the whole repository gives them."""
    ts, plans = _plans(root, files)
    if not with_file_uses:  # The two sides compare declarations and fields, never the file's uses of names.
        for plan in plans:
            plan.ctx.with_file_uses = False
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
