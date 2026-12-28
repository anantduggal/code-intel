"""What code on the new side still uses a definition the diff removed, and whether that use can still work.

The new graph has no node for a removed definition, so nothing leads to its users. ``git grep`` finds the files that
name it. In Python each use is then settled by what it is a use of: a name by the import or module it comes from, an
attribute by the class of the object it is read from, looked up along that class's bases as they are now. In TypeScript
and JavaScript a name is settled by the relative import it comes from. Go has a judge of its own (``judges.py``).
Whatever the code does not settle is unclear: said, never guessed.
"""

from __future__ import annotations

import abc
import argparse
import ast
import builtins
import collections.abc
import copy
import enum
import json
import re
import sys
import tomllib
import typing
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cached_property
from importlib.machinery import BuiltinImporter, FrozenImporter
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, TypeAlias, TypeVar

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import LINKS
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from code_intel.review.bound_again import can_be_none, comes_straight, given_for_none, lines_bound_again
from code_intel.review.checks import Index, class_id_of, code_uses, qual_of
from code_intel.review.decorated import Decorators, Home, Stands
from code_intel.review.go_uses import GoJudge, ReadOfGo
from code_intel.review.ignored_paths import ignored_deleted
from code_intel.review.judges import Judge, SideFiles, ValueName
from code_intel.review.linemap import Diff, FileDiff
from code_intel.review.listed import DEFS
from code_intel.review.py_names import Bindings, Else, Import, Module, Own, Place, Ref, bound_before, own_nodes, params, qualified
from code_intel.review.snapshot import working_files
from code_intel.review.sources import WORKTREE, Snapshot, WorkingFiles, as_lines, read_blob, read_listed
from code_intel.review.ts_names import DEFAULT, TsFiles, either
from code_intel.review.word_search import lines_naming
from pipeline.import_resolver import ModuleFiles
from pipeline.languages import code_that_can_use, load_plugins, runs_through_its_class
from pipeline.languages.base import BaseLanguagePlugin
from pipeline.languages.engine import lines_with_name
from pipeline.languages.of_file import LANGUAGE, as_text_says, as_written, is_python, is_python_text, suffix, with_ending
from pipeline.py_imports import PyImport, records
from pipeline.source import parse_python

#: Standard modules whose classes are asked what they define when a class of the repository extends one.
_ASKED = {"builtins": builtins, "abc": abc, "enum": enum, "typing": typing, "collections.abc": collections.abc}
#: Class decorators whose documentation says that they add dunder methods or nothing.
_ADDS_NO_PLAIN_NAME = frozenset(
    {"dataclasses.dataclass", "functools.total_ordering", "typing.final", "typing.runtime_checkable", "enum.unique"}
)
#: Methods that Python passes the class to without a decorator (data model, "Basic customization" and "__init_subclass__").
_IMPLICIT_CLASS_METHODS = frozenset({"__new__", "__init_subclass__", "__class_getitem__"})


#: The languages in which a judge of their own says what a definition took with it, by the ending of its file.
_JUDGES: dict[str, Callable[[SideFiles | Snapshot, SideFiles | Snapshot, ReadOfGo | None], Judge]] = {".go": GoJudge}


_FROM = re.compile(r"(?:.*[;:])?\s*from\s+([.\w]+)\s+import\b(.*)")
#: What the line of a program has that names another file: ``from './card'``, ``import('./card')``, ``require('./card')``.
_BRINGS = re.compile(r"""(?:\bfrom|\bimport|\brequire)\b.*['"]""")
#: A line of a longer import or export: ``rate,``, ``LIMIT as MOST, Base)``.
_ONLY_NAMES = re.compile(r"(?!\s*import\b)[\s\w,(){}]*(?:[#\\].*)?")
#: In the metadata of a name that a file gave and gives no more: the file defined it.
_DEFINED = "defined_there"
#: What an import gives each module, whatever its code says (https://docs.python.org/3/reference/datamodel.html#module-objects).
_EVERY_MODULE_HAS = frozenset(
    {"__name__", "__spec__", "__package__", "__loader__", "__file__", "__cached__", "__doc__", "__annotations__", "__dict__"}
)
_EVERY_PACKAGE_HAS = _EVERY_MODULE_HAS | {"__path__"}


class Verdict(StrEnum):
    BROKEN = "broken"  # nothing defines the name there any more
    REBOUND = "rebound"  # another definition of the name now takes the use: a base class's, or a builtin
    UNCLEAR = "unclear"
    FOUND = "found"  # the name leads to a definition there
    UNSEEN = "unseen"  # nothing in the code says that it is a use of that definition


class _Found(StrEnum):
    """What a module's namespace says about a name."""

    HERE = "here"  # a definition: a function, a class, a value that is set
    OTHER = "other"  # the name is there and leads to no definition: to a module, a bare annotation, a file that is not there
    LOST = "lost"  # it was there and is gone
    NEVER = "never"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Use:
    path: str
    line: int
    verdict: Verdict
    owners: tuple[int, ...] | None = (
        None  # the first lines of the definitions around it, outermost first; None where nobody said (Python does)
    )
    is_import: bool = False  # it only takes the name from another file, or gives it on from there
    where: str = ""  # in words, the builds in which it is so: " on windows"; "" for all
    by_type: bool = False  # unclear, and broken by the type that the code gives the object: only one of a class below that has it still


class Queryable(Protocol):
    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]: ...


class _Side(Protocol):
    """The new side: its graph and its files."""

    def ignored_removed(self, diff: Diff) -> set[str]: ...

    def files(self) -> set[str]: ...

    def imports(self) -> dict[str, list[PyImport]]:
        """What the build wrote down of the imports of each Python file."""
        ...

    def bases(self) -> Iterable[tuple[str, str]]:
        """(class, base) for each base in the graph."""
        ...

    def text(self, path: str) -> str: ...

    def before(self, path: str) -> str | None:
        """The file on the old side, by its path there."""
        ...

    def folder(self) -> Path:
        """Where the settings of its projects stand."""
        ...

    def lines_with(self, names: list[str]) -> dict[str, dict[str, dict[int, str]]]:
        """name -> path -> line number -> text, for each line that has the name as a word."""
        ...

    def leads(self, path: str, specifier: str) -> str | None:
        """The file that an import of a TypeScript or JavaScript file leads to, as the build resolved it."""
        ...

    def importers(self, old: str, now: str) -> set[str]:
        """The files that import a file of TypeScript or JavaScript in whatever way, as the build resolved it. *old* and *now*: its path on
        each side; *now* need not be there any more."""
        ...

    def judge(self, ending: str) -> Judge | None:
        """The one of a language that has its own, made of both sides."""
        ...


#: The question which files a graph in the database has.
ALL_FILES = "SELECT file_path FROM CodeNode WHERE kind = 'File'"


@dataclass
class _Stored:
    """A graph in the database, and the repository it was built from."""

    adapter: Queryable
    repo: Path
    diff: Diff
    go: ReadOfGo | None = None

    def ignored_removed(self, diff: Diff) -> set[str]:
        return ignored_deleted(self.repo, diff)

    def files(self) -> set[str]:
        return {path for (path,) in self.adapter.query(ALL_FILES)}

    def imports(self) -> dict[str, list[PyImport]]:
        rows = self.adapter.query(
            "SELECT file_path, json_extract(metadata, '$.py_imports') AS found FROM CodeNode WHERE kind = 'File' AND found IS NOT NULL"
        )  # what a file has there in all is eight times as long
        return {path: json.loads(found) for path, found in rows}

    def bases(self) -> Iterable[tuple[str, str]]:
        return self.adapter.query(
            f"SELECT a.id, b.id FROM {LINKS} WHERE r.type IN ('EXTENDS', 'IMPLEMENTS') AND a.kind = 'Class' AND b.kind = 'Class'"
        )

    def text(self, path: str) -> str:
        head = self.diff.head
        source = read_listed(self.repo, path, self._open_edits) if head == WORKTREE else read_blob(self.repo, head, path)
        return (source or b"").decode("utf-8", "replace")

    @cached_property
    def _open_edits(self) -> WorkingFiles:
        return working_files(self.repo)

    def before(self, path: str) -> str | None:
        source = read_blob(self.repo, self.diff.base, path)
        return source.decode("utf-8", "replace") if source is not None else None

    def folder(self) -> Path:
        return self.repo

    def lines_with(self, names: list[str]) -> dict[str, dict[str, dict[int, str]]]:
        return lines_naming(self.repo, self.diff.head, names)

    def leads(self, path: str, specifier: str) -> str | None:
        """Not asked here: such a use stays unclear, and is told as that."""

    def importers(self, old: str, now: str) -> set[str]:
        """Of a file that is gone this graph knows nothing: then those whose text can name it, by its name, by its folder's for an index, or
        from below that folder, by dots alone."""
        files = self.files()
        if now in files:
            rows = self.adapter.query(
                f"SELECT DISTINCT a.file_path FROM {LINKS} WHERE r.type = 'IMPORTS' AND b.kind = 'File' AND b.file_path = $path",
                {"path": now},
            )
            return {path for (path,) in rows}
        file = PurePosixPath(old)
        index = file.name.split(".")[0] == "index"
        words = file.parts[:-1] if index else (file.name.split(".")[0],)
        hits = lines_naming(self.repo, self.diff.head, sorted(set(words))) if words else {}
        out = {path for by_path in hits.values() for path, lines in by_path.items() if any(map(_BRINGS.search, lines.values()))}
        return out | {path for path in files if index and PurePosixPath(path).is_relative_to(file.parent)}

    def judge(self, ending: str) -> Judge | None:
        made = _JUDGES.get(ending)
        return made(SideFiles(self.repo, self.diff.base), SideFiles(self.repo, self.diff.head), self.go) if made is not None else None


@dataclass
class _InMemory:
    """The head of a review, which can be a folder that is no commit, and its base."""

    head: Index
    base: Index
    go: ReadOfGo | None = None

    def ignored_removed(self, diff: Diff) -> set[str]:
        return ignored_deleted(self.folder(), diff, self.head.snap)

    def files(self) -> set[str]:
        return self.head.walked

    def imports(self) -> dict[str, list[PyImport]]:
        return {n.file_path: records(n) for n in self.head.nodes.values() if n.kind == NodeKind.FILE}

    def bases(self) -> Iterable[tuple[str, str]]:
        classes = (n.id for n in self.head.nodes.values() if n.kind == NodeKind.CLASS)
        return [(c, b) for c in classes for b in self.head.parents(c)]

    def text(self, path: str) -> str:
        return "\n".join(self.head.snap.lines(path))

    def before(self, path: str) -> str | None:
        return "\n".join(self.base.snap.lines(path)) if path in self.base.walked else None

    def folder(self) -> Path:
        """Not the scratch copy of a commit, which is not always there."""
        return self.head.snap.repo or self.head.snap.home

    def lines_with(self, names: list[str]) -> dict[str, dict[str, dict[int, str]]]:
        folder, at = self.head.snap.where_git_looks
        return lines_naming(folder, at, names)

    def leads(self, path: str, specifier: str) -> str | None:
        links = self.head.outgoing.get(f"{path}:{PurePosixPath(path).name}:{NodeKind.FILE}", ())
        return next((self.head.file_of(e.target_id) for e in links if (e.metadata or {}).get("source_specifier") == specifier), None)

    def importers(self, old: str, now: str) -> set[str]:
        links = self.base.incoming.get(f"{old}:{PurePosixPath(old).name}:{NodeKind.FILE}", ())
        return {self.base.file_of(e.source_id) for e in links if e.type == EdgeType.IMPORTS}

    def judge(self, ending: str) -> Judge | None:
        """For the constants and variables that are gone. Of all else a review asks the judge of a language itself, with its graph
        (:func:`~code_intel.review.go_uses.lost_to`)."""
        made = _JUDGES.get(ending)
        return made(self.base.snap, self.head.snap, self.go) if made is not None else None


def head_in_database(adapter: Queryable, repo: Path, diff: Diff, go: ReadOfGo | None = None, read: _Head | None = None) -> _Head:
    """The new side of a change whose graph is in the database, for all that is asked of it. *read*: the same commit as somebody has read it already."""
    side = _Stored(adapter, repo, diff, go)
    return read.kept_by(side) if read is not None else _Head(side, diff, set())


def removed_uses(
    adapter: Queryable, repo: Path, diff: Diff, removed: list[Node], go: ReadOfGo | None = None, head: _Head | None = None
) -> dict[str, list[Use]]:
    """Those of :func:`uses_left`, on a graph in the database, that are or can be lost or go to another definition."""
    left = uses_left((head or head_in_database(adapter, repo, diff, go)).asked_about({n.id for n in removed}), removed)
    return {nid: [u for u in uses if u.verdict not in (Verdict.FOUND, Verdict.UNSEEN)] for nid, uses in left.items()}


def passed_on_uses(
    adapter: Queryable, repo: Path, diff: Diff, removed: list[Node], go: ReadOfGo | None = None, head: _Head | None = None
) -> list[tuple[Node, list[Use]]]:
    """:func:`passed_on`, on a graph in the database."""
    return passed_on((head or head_in_database(adapter, repo, diff, go)).asked_about({n.id for n in removed}), removed)


def uses_left(head: _Head, removed: list[Node]) -> dict[str, list[Use]]:
    """The uses left of each *removed* definition, by its id. What the language calls by itself is used without being named: that is not looked for.
    A function defined in another is used only there, and of its uses only those are named that surely have found something else."""
    left = {n.id: found for n in removed if not runs_unnamed(n) and _is_inner(n) and (found := _bound_again(head, n))}
    wanted = _looked_for(removed)
    if not wanted:
        return left
    defaults = {n.id for n in wanted if head.was_the_default(n)}
    hits = head.lines_with({n.name for n in wanted})
    for n in wanted:
        if asked := head.lost_by(n):
            there = (head.importers(n.file_path) if n.id in defaults else {}) | hits.get(n.name, {})
            uses = {use for one in asked for use in _uses_of(head, one, _related(there, one, head.text))}
            left[n.id] = sorted(uses, key=lambda u: (u.path, u.line))
    return left


def _is_inner(n: Node) -> bool:
    return n.kind == NodeKind.FUNCTION and "." in qual_of(n.id)


def _looked_for(removed: list[Node]) -> list[Node]:
    """Those of :func:`uses_left` whose name is searched for in the whole project."""
    return [n for n in removed if not runs_unnamed(n) and not _is_inner(n)]


def _bound_again(head: _Head, gone: Node) -> list[Use]:
    home = head.moved.get(gone.file_path, gone.file_path)
    module = head.module(home) if is_python(gone) and home in head.files else None
    return [Use(home, line, Verdict.FOUND) for line in sorted(_lines_bound_again(head, module, gone))] if module is not None else []


def _lines_bound_again(head: _Head, module: Module, gone: Node) -> set[int]:
    """:func:`lines_bound_again` for each function of the file that uses the bare name: the one around *gone* can have another name now, and
    can be in another file. Kept, for a file can lose many of one name: `wrapper` in each of its decorators."""
    depth = qual_of(gone.id).count(".") - 1
    if (module.path, gone.name, depth) not in head.bound_again:
        around = {_function_at(ref.at, depth) for ref in module.references(gone.name) if ref.bare == gone.name}
        asked = (lines_bound_again(module, f, gone.name, lambda by, name: head.is_no_function(module.path, by, name)) for f in around if f)
        head.bound_again[module.path, gone.name, depth] = set[int]().union(*asked)
    return head.bound_again[module.path, gone.name, depth]


def _function_at(at: Place, depth: int) -> str:
    """The qualified name of the function around a place that is inside so many others, or else of the innermost; "" where none is."""
    around = [
        qualified(Place(at.scopes[:i]), s.name) for i, s in enumerate(at.scopes) if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    return next((name for name in around if name.count(".") == depth), around[-1] if around else "")


def passed_on(head: _Head, removed: list[Node]) -> list[tuple[Node, list[Use]]]:
    """The names that a changed file gave and gives no more, but for the functions and classes that are *removed*, each like a definition that
    was removed there, with who still takes it from there: what it only passed on (an import of Python, a re-export), and in Python and in
    a language with a judge the constants and variables that it set itself. The files are asked and not the graph, which has no node for most of
    them. A name that was passed on and that a *removed* definition of its language had is told with that one
    (:meth:`_Head._was`)."""
    told = {(n.name, ending) for n in removed if class_id_of(n) is None for ending in code_that_can_use(as_written(n))}
    paths = sorted(f.old_path for f in head.diff.files if f.old_path and (_may_lose_an_import(f) or asks_who_uses(f.old_path)))
    defaults = {n.file_path for n in removed if head.was_the_default(n)}  # told with that definition
    told_values: set[ValueName] = set()
    gone = [
        n
        for path in paths
        for n in head.passed_on(path, told_values)
        if was_defined_there(n) or (n.name, suffix(as_written(n))) not in told
    ]
    gone = [n for n in gone if n.name != DEFAULT or n.file_path not in defaults]
    hits = head.lines_with(
        # those of the removed ones, too, which are asked for next (:func:`uses_left`): git reads the whole project for each search
        {n.name for n in gone if n.name != DEFAULT}.union(
            *(written_as(n.file_path) for n in gone if n.file_path.endswith(".py")), (n.name for n in _looked_for(removed))
        )
    )
    there = {n.id: head.importers(n.file_path) if n.name == DEFAULT else hits.get(n.name, {}) for n in gone}
    found = [(n, _uses_of(head, n, _who_can_take(head, n, _related(there[n.id], n, head.text)))) for n in gone]
    left = [(n, [u for u in uses if u.verdict not in (Verdict.FOUND, Verdict.UNSEEN)]) for n, uses in found]
    return [(n, uses) for n, uses in left if uses]


def was_defined_there(gone: Node) -> bool:
    """One of :func:`passed_on` that its file defined itself, a constant say, and did not only pass on."""
    return bool((gone.metadata or {}).get(_DEFINED))


def asks_who_uses(path: str) -> bool:
    """Whether :func:`passed_on` looks for who uses a constant or a variable that this file has no more."""
    return path.endswith(".py") or suffix(path) in _JUDGES


def _may_lose_an_import(file: FileDiff) -> bool:
    lines = (text for hunk in file.hunks for text in hunk.removed.values())
    return file.old_path != file.new_path or any("import" in text or "export" in text or _ONLY_NAMES.fullmatch(text) for text in lines)


def _who_can_take(head: _Head, gone: Node, hits: dict[str, dict[int, str]]) -> dict[str, dict[int, str]]:
    """Of the files that have the name those whose lines say that it can come from *gone*'s file, or from one that passes it on. Else each
    file with ``Path`` in it would be read because one file imports it no more."""
    if not gone.file_path.endswith(".py"):
        return hits
    home = head.moved.get(gone.file_path, gone.file_path)  # with another path, and all that it gives, it has lost nothing itself
    is_there = home != gone.file_path and gone.name in head.given_now(home)
    out, todo = {p: lines for p, lines in hits.items() if p == home and not is_there}, {gone.file_path}
    seen: set[str] = set()
    while todo:
        seen |= todo
        packages = [PurePosixPath(p).parent for p in todo if p.endswith("__init__.py")]
        words = set[str]().union(*map(written_as, todo))
        modules = words - {"import"}
        beside: defaultdict[str, list[str]] = defaultdict(list)  # the lines that name the module; in its package every import, too
        for word, by_path in head.lines_with(words).items():
            for path in by_path.keys() - seen:
                if word in modules or any(PurePosixPath(path).is_relative_to(one) for one in packages):
                    beside[path] += by_path[path].values()
        everything = {p for p, lines in beside.items() if _takes_everything(modules, lines)}  # it passes on what it does not even write
        new = {p for p in beside.keys() & hits.keys() if p in everything or can_take(gone.name, modules, hits[p].values())}
        out |= {p: hits[p] for p in sorted(new)}
        todo = everything | {p for p in new if (m := head.module(p)) is not None and _passes_on(m, gone.name, modules)}
    return out


def _passes_on(file: Module, name: str, modules: set[str]) -> bool:
    """Whether a file imports *name* from one of the *modules*, so that others can take it from there as well. One that has it from elsewhere, by an
    ``import json`` of its own or by setting it, still has it: whoever takes it there loses nothing."""
    return any(by is not None and _names_one(by.module, modules) for by in file.bound_in(file.tree).get(name, ()))


def written_as(path: str) -> set[str]:
    """The words of an import that leads to this file. In its own package a package is a dot, so there it is every import."""
    file = PurePosixPath(path)
    return {file.parent.name, "import"} - {""} if file.name == "__init__.py" else {file.stem}


def _takes_everything(modules: set[str], lines: Iterable[str]) -> bool:
    """``from shop.api import *``."""
    return any((m := _FROM.match(text)) and "*" in m[2] and _is_from(m, modules) for text in lines)


def _is_from(said: re.Match[str], modules: set[str]) -> bool:
    """``from`` names one of the *modules*, or the package that the file is in: a dot."""
    return _names_one(said[1], modules)


def _names_one(module: str, modules: set[str]) -> bool:
    return module.rpartition(".")[2] in modules or not module.strip(".")


def can_take(name: str, modules: set[str], lines: Iterable[str]) -> bool:
    """Whether the *lines* of a file that have *name* can take it from one of the *modules*: by ``from shop.api import rate`` on one line or
    more, or read off something: ``api.rate``, ``getattr(api, "rate")``."""
    read_off = re.compile(rf"""\.\s*{re.escape(name)}(?!\w)|(['"]){re.escape(name)}\1""")
    return any(_is_from(m, modules) if (m := _FROM.match(text)) else _ONLY_NAMES.fullmatch(text) or read_off.search(text) for text in lines)


def runs_unnamed(n: Node) -> bool:
    """Whether the language itself calls a method of this name, so that who uses it does not name it: ``__len__``, ``constructor``."""
    return runs_through_its_class(as_written(n), n.name)


def named_in_code(adapter: Queryable, repo: Path, head: str, names: set[str]) -> set[str]:
    """Those of *names* that a file of the graph still has as a word (in a comment or a string too)."""
    files = {path for (path,) in adapter.query(ALL_FILES)}
    return {name for name, by_path in lines_naming(repo, head, sorted(names)).items() if files & by_path.keys()}


def _related(by_path: dict[str, dict[int, str]], gone: Node, text: Callable[[str], str]) -> dict[str, dict[int, str]]:
    """The files in the languages that can use the definition *gone*. ``text``: of a file, for one without an ending."""
    endings = code_that_can_use(as_written(gone))
    return {p: lines for p, lines in by_path.items() if suffix(p if suffix(p) else as_text_says(p, text(p))) in endings}


def _uses_of(head: _Head, gone: Node, hits: dict[str, dict[int, str]]) -> list[Use]:
    uses = _use_verdicts(head, gone, hits)
    if gone.file_path in head.ignored_removed:
        return [replace(use, verdict=Verdict.UNCLEAR) if use.verdict is Verdict.BROKEN else use for use in uses]
    return uses


def _use_verdicts(head: _Head, gone: Node, hits: dict[str, dict[int, str]]) -> list[Use]:
    """Not asked for a method whose class went too: an object of it can come only from code that uses the class, which is
    found by the class's own name."""
    hits = {p: lines for p, lines in hits.items() if p in head.files}
    home = head.moved.get(gone.file_path, gone.file_path)
    if suffix(with_ending(home, (gone.metadata or {}).get(LANGUAGE))) in head.ts.extensions:
        had_it = head.had_by_an_export.get(gone.name, frozenset()) if gone.id in head.gone else frozenset[str]()
        given_as = head.takers(gone.file_path)[1] if gone.name == DEFAULT or head.was_the_default(gone) else frozenset[str]()
        names = bool(given_as) and head.ts.gave_names(gone.file_path, head.side.before(gone.file_path) or "")
        return sorted(
            (
                Use(p, ln, Verdict(v), is_import=ln in head.ts.imports_in(p))
                for p in hits
                for ln, v in head.ts.uses(p, gone, home, had_it, given_as=given_as, with_names=names)
            ),
            key=lambda u: (u.path, u.line),
        )
    if (judge := head.judge(gone)) is not None:
        said = ((p, ln, where) for p in sorted(hits) for ln, where in judge.lines(gone, home, p).items())
        return [Use(p, ln, Verdict.UNCLEAR if where is None else Verdict.BROKEN, where=where or "") for p, ln, where in said]
    if not is_python(gone):
        return [Use(p, ln, Verdict.UNCLEAR) for p in sorted(hits) for ln in code_uses(as_lines(head.text(p)), gone.name, python=False)]
    now = _where_it_was(head, gone)
    out: set[Use] = set()
    read: list[tuple[Module, list[Ref]]] = []
    for path in sorted(hits):
        if path != home and class_id_of(gone) is not None and not _may_name_a_member(hits[path].values(), gone.name):
            continue
        module = head.module(path)
        if module is None:
            out |= _by_text(head, path, now, hits[path])
        else:
            read.append((module, list(module.references(now.name))))
            out |= {Use(path, line, Verdict.FOUND) for line in module.given_by_an_import(now.name)}
    head.find_setters(sorted({n for module, refs in read for ref in refs for n in module.variables_in(ref.on, ref.at)}))
    for module, refs in read:
        for ref in refs:
            verdict = _verdict(head, module, ref, now) or Verdict.UNSEEN
            by_type = verdict is Verdict.UNCLEAR and head.went_by_its_type(module, ref, now)
            out.add(Use(module.path, ref.line, verdict, ref.at.owners, ref.imported is not None, by_type=by_type))
    if any(v.verdict is Verdict.BROKEN for v in out) and any(head.may_set(m, now) for m, _ in read):
        out = {replace(u, verdict=Verdict.UNCLEAR) if u.verdict is Verdict.BROKEN else u for u in out}
    return sorted(out, key=lambda u: (u.path, u.line))


def _where_it_was(head: _Head, gone: Node) -> Node:
    """The definition under the path that its file has now."""
    home = head.moved.get(gone.file_path, gone.file_path)
    return replace(gone, file_path=home, id=home + gone.id.removeprefix(gone.file_path))


def _may_name_a_member(lines: Iterable[str], name: str) -> bool:
    """Whether one of the *lines* can name a member of a class: after a dot, which may end the line before, or in a string. A
    bare name can only do so in the class itself."""
    return any(
        before.rstrip()[-1:] in ("", ".", "'", '"') for text in lines for before in re.split(rf"(?<!\w){re.escape(name)}(?!\w)", text)[:-1]
    )


def _by_text(head: _Head, path: str, gone: Node, lines: dict[int, str]) -> set[Use]:
    """The uses in a Python file that this Python cannot parse."""
    used = code_uses(as_lines(head.text(path)), gone.name, python=True) or lines
    attribute = re.compile(rf"\.{re.escape(gone.name)}\b") if "." in qual_of(gone.id) else re.compile("")
    return {Use(path, ln, Verdict.UNCLEAR) for ln in used if attribute.search(lines.get(ln, ""))}


# -- one use ---------------------------------------------------------------------------------------------------------


def _verdict(head: _Head, module: Module, ref: Ref, gone: Node) -> Verdict | None:
    owner = class_id_of(gone)
    found = _name_verdict(head, module, ref, gone) if owner is None else _member_verdict(head, module, ref, gone.name, owner)
    # an annotation that never runs (``x: core.rate`` in a function) is read by a type checker alone
    goes_on = ref.at.unread or ref.optional or head.guarded(module, ref)
    return Verdict.UNCLEAR if found is Verdict.BROKEN and goes_on else found


def _name_verdict(head: _Head, module: Module, ref: Ref, gone: Node) -> Verdict | None:
    """A use of a removed module-level function or class. One read from a value that no import of the file names is not
    looked at: it would have to be the module itself, passed around as an object."""
    if ref.path:
        ends_so = f"/{gone.file_path.removesuffix('.py').removesuffix('/__init__')}".endswith(f"/{ref.path.replace('.', '/')}")
        pythons = ref.path.partition(".")[0] in sys.stdlib_module_names
        return head.lost(head.dotted_module(ref.path), gone, may_be=ends_so and not pythons)  # a text need not say the whole name
    if ref.imported is not None:
        may_be = head.can_mean(module.path, ref.imported.module, gone.file_path)
        if not may_be and head.from_a_library(module.path, ref.imported.module):
            return Verdict.FOUND  # that one's name, and no use of the removed one
        if head.brings_a_module(module.path, ref.imported, gone):
            return Verdict.FOUND
        return head.lost(head.resolve_module(module.path, ref.imported.module), gone, may_be=may_be)
    if ref.on is not None:
        thing = head.type_of(module, ref.on, ref.at)
        if thing is None or thing.what not in ("module", "unsure"):
            return None
        may_be = thing.what == "unsure" and head.can_mean(module.path, thing.id, gone.file_path)
        return head.lost(thing.id if thing.what == "module" else None, gone, may_be=may_be)
    bound = module.binding(ref.bare, ref.at) if not ref.first else None
    if bound is not None and not ref.at.unread:
        bound = (head.at_run_time(module, bound[0]), bound[1])
    if bound is not None and bound[0]:
        at_the_top = bound[1].scopes == (module.tree,)  # else it is a name of the function's own, and no use of the removed one
        return _as_verdict(head.all_of(module.path, bound[0], gone, defined=not at_the_top or gone.name in module.defined))
    found = _as_verdict(head.find(module.path, gone.name, gone, its_own=not ref.first))
    return Verdict.REBOUND if found is Verdict.BROKEN and hasattr(builtins, gone.name) else found


def _as_verdict(found: _Found) -> Verdict | None:
    return {_Found.LOST: Verdict.BROKEN, _Found.UNKNOWN: Verdict.UNCLEAR, _Found.HERE: Verdict.FOUND}.get(found)


def _member_verdict(head: _Head, module: Module, ref: Ref, name: str, owner: str) -> Verdict | None:
    """A use of a removed method (or nested class) of the class *owner*."""
    if ref.path:
        cid = head.dotted_class(ref.path)
        return head.lookup(cid, name, owner) if cid else None
    if ref.imported is not None:
        return None
    if ref.on is None:
        return _in_class_body(module, ref, name, owner)
    if head.one_below_has(owner, name):
        # ``c: Paper = Big()`` is a ``Big``, whatever type is written on it; and ``Paper.total(c)`` asks ``Paper`` itself
        itself = head.class_itself(module, ref.on, ref.at) or head.made_here(module, ref.on, ref.at)
        if itself is not None:
            return head.lookup(itself, name, owner, below=False)
        for_none = head.made_for_none(module, ref.on, ref.at)
        if for_none is not None and head.lookup(for_none, name, owner, below=False) is Verdict.BROKEN:
            return Verdict.BROKEN
    thing = head.type_of(module, ref.on, ref.at)
    if thing is None or (thing.id == _OPTIONS and head.extends(owner, _OPTIONS)):
        return Verdict.UNCLEAR
    if thing.what not in ("class", "instance", "super"):
        return None
    return head.lookup(thing.id, name, owner, above=thing.what == "super")


def _in_class_body(module: Module, ref: Ref, name: str, owner: str) -> Verdict | None:
    """``total = property(_total)`` in the class that lost ``_total``."""
    around = ref.at.scopes[-1]
    if (
        not isinstance(around, ast.ClassDef)
        or f"{module.path}:{qualified(Place(ref.at.scopes[:-1]), around.name)}:{NodeKind.CLASS}" != owner
    ):
        return None
    if module.binding(name, ref.at) is not None or hasattr(builtins, name):
        return Verdict.REBOUND if module.binding(name, ref.at) is None or name not in module.bound_in(around) else None
    return Verdict.UNCLEAR if module.dynamic or module.stars else Verdict.BROKEN


# -- the new side ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Thing:
    """What an expression is. ``what``: ``module`` (id: its file), ``class``, ``instance`` or ``super`` (id: the
    class's), ``external``: something this repository does not define, or ``package`` and ``unsure`` (id: the name as
    written): a folder without a file of its own, and a module that several files could be."""

    what: str
    id: str = ""
    of_class: bool = False  # a ``super`` that stands for the class itself: in a classmethod, or ``super(C, C)``


_Things: TypeAlias = "frozenset[_Thing | None]"  # all that an expression can be; None: the code does not say

_EXTERNAL = _Thing("external")
_NOT_SAID: _Things = frozenset({None})
#: Python's documentation of ``ArgumentParser.parse_args``: without ``namespace`` it gives a new ``Namespace``, whose attributes are
#: the script's options.
_PARSER, _OPTIONS = (f"{c.__module__}.{c.__name__}" for c in (argparse.ArgumentParser, argparse.Namespace))


def _folder_of(file: str, module: str) -> PurePosixPath:
    """Where Python found the first word of the *module* that this *file* is; a setting can give a module a folder of another name."""
    return PurePosixPath(file.removesuffix(".py").removesuffix("/__init__").removesuffix(module.replace(".", "/")))


def _is_around(file: str, module: str, path: str) -> bool:
    """The file at *path* is itself in the package that *module*, which the *file* has, starts with: ``app.db`` in ``backend/app/main.py``.
    So Python looks in the folder above that package, or the import has never worked."""
    return PurePosixPath(path).is_relative_to(_folder_of(file, module) / module.partition(".")[0])


def _as_module(path: str) -> tuple[str, ...]:
    """``src/shop/__init__.py`` as ``src``, ``shop``."""
    file = PurePosixPath(path)
    return file.parent.parts if file.name == "__init__.py" and len(file.parts) > 1 else file.with_suffix("").parts


def _finds_both(old: str, new: str) -> bool:
    """Whether one import can find a module in both places, each time from another folder: ``shop/rate.py`` and ``src/shop/rate.py``."""
    longer, shorter = sorted((_as_module(old), _as_module(new)), key=len, reverse=True)
    return PurePosixPath(old).suffix == PurePosixPath(new).suffix == ".py" and longer[-len(shorter) :] == shorter


def _other_form(path: str) -> str:
    """The other file that the same module can be in: ``core/__init__.py`` for ``core.py``."""
    file = PurePosixPath(path)
    return f"{file.parent}.py" if file.name == "__init__.py" else f"{file.with_suffix('')}/__init__.py"


T = TypeVar("T")


def _of_the_project(find: Callable[[_Head], T]) -> cached_property[T]:
    """What one side of a change says whatever is gone: the first that was made for that side finds it, for all others."""

    def found(head: _Head) -> T:
        return find(head) if head._first is None else getattr(head._first, find.__name__)

    return cached_property(found)


@dataclass
class _Head:
    side: _Side
    diff: Diff
    gone: set[str]  # the ids of everything the diff removed
    _modules: dict[str, Module | None] = field(default_factory=dict)
    _named: dict[tuple[str, str], dict[int, bool | None]] = field(default_factory=dict)
    bound_again: dict[tuple[str, str, int], set[int]] = field(default_factory=dict)  # by file, name and depth, see _lines_bound_again
    _old: dict[str, Module | None] = field(default_factory=dict)
    _lines: dict[str, dict[str, dict[int, str]]] = field(default_factory=dict)
    _takers: dict[str, tuple[frozenset[str], frozenset[str]]] = field(default_factory=dict)  # by the old path of a file, see takers
    _set: dict[str, set[str]] = field(default_factory=dict)  # a variable -> the files that another file sets it in
    _open: set[tuple[str, str] | tuple[str, str, int]] = field(default_factory=set)  # the names being worked out: a circle of them ends
    _judges: dict[str, Judge | None] = field(default_factory=dict)  # by ending, see judge
    _had_below: dict[tuple[str, str], bool] = field(default_factory=dict)  # see one_below_has
    _making: set[tuple[str, int]] = field(default_factory=set)  # the expressions of which it is being worked out what makes them
    _first: _Head | None = None  # see asked_about

    @_of_the_project
    def ignored_removed(self) -> set[str]:
        return self.side.ignored_removed(self.diff)

    def asked_about(self, gone: set[str]) -> _Head:
        """The same side for who asks about other definitions that are gone. What the files of the project say does not depend on them, and is read once
        for all who ask."""
        return _Head(self.side, self.diff, gone, _modules=self._modules, _old=self._old, _lines=self._lines, _first=self._first or self)

    def kept_by(self, side: _Side) -> _Head:
        """The same commit for who asks another keeper of its graph. Its files say the same, and are not read once more."""
        return _Head(side, self.diff, set(), _modules=self._modules, _old=self._old, _first=self._first or self)

    @_of_the_project
    def files(self) -> set[str]:
        return self.side.files()

    @cached_property
    def _decorators(self) -> Decorators:
        return Decorators(self)

    @_of_the_project
    def _lazy(self) -> bool:
        """The project runs on Python 3.14 and later alone, which reads an annotation only when something asks for it."""
        try:
            needs = tomllib.loads(self.text("pyproject.toml")).get("project", {}).get("requires-python", "")
        except tomllib.TOMLDecodeError:
            return False
        least = re.search(r"(?:>=|~=|==)\s*3\.(\d+)", str(needs))
        return least is not None and int(least[1]) >= 14

    @_of_the_project
    def ts(self) -> TsFiles:
        return TsFiles(self.files, self.text, self.side.leads)

    @_of_the_project
    def _folders(self) -> set[str]:
        """Every run of folders of the repository, as an import could write it."""
        out = set()
        for path in self.files:
            parts = PurePosixPath(path).parts[:-1]
            out.update(".".join(parts[i:j]) for i in range(len(parts)) for j in range(i + 1, len(parts) + 1))
        return out

    @cached_property
    def moved(self) -> dict[str, str]:
        """Old path -> new path of each renamed file."""
        return {f.old_path: f.new_path for f in self.diff.files if f.old_path and f.new_path and f.old_path != f.new_path}

    @cached_property
    def _deleted(self) -> set[str]:
        return {f.old_path for f in self.diff.files if f.old_path and f.old_path != f.new_path} - self.files

    def text(self, path: str) -> str:
        return self.side.text(path)

    def judge(self, gone: Node) -> Judge | None:
        """Who settles the uses of a definition, where its language has a judge that can."""
        judge = self._judge_of(suffix(as_written(gone)))
        return judge if judge is not None and judge.settles(gone) else None

    def _judge_of(self, ending: str) -> Judge | None:
        if ending not in self._judges:
            self._judges[ending] = self.side.judge(ending)
        return self._judges[ending]

    def lines_with(self, names: set[str]) -> dict[str, dict[str, dict[int, str]]]:
        """Those of the side; each name is searched for once."""
        if new := sorted(names - self._lines.keys()):
            found = self.side.lines_with(new)
            self._lines |= {name: found.get(name, {}) for name in new}
        return {name: self._lines[name] for name in names}

    def is_anothers(self, path: str, line: int, gone: Node) -> bool:
        """Whether each use of the name of a removed definition, on a line that is as it was, is of another thing now. Not in a file that is as it
        was: there the line means what it meant."""
        touched = path in self.diff.by_new() and self.knows_lines(path)
        return touched and self.named(path, gone).get(line) is False

    def knows_lines(self, path: str) -> bool:
        """Whether a file says of a line alone what a name on it can be: only Python and TypeScript do."""
        return self.ts.reads(path) or is_python_text(path, self.text(path))

    def named(self, path: str, gone: Node) -> dict[int, bool | None]:
        """The lines of a file whose code has the name of a removed definition, no comment and no text, and whether it can be that one. None: it is
        read from an object of which the code does not say what it is."""
        if (path, gone.id) not in self._named:
            self._named[path, gone.id] = self._read_names(path, gone)
        return self._named[path, gone.id]

    def _read_names(self, path: str, gone: Node) -> dict[int, bool | None]:
        source, name = self.text(path), gone.name
        if self.ts.reads(path):
            f = self.diff.by_new().get(path)
            before = source if f is None else self.side.before(f.old_path) if f.old_path else None
            return self.ts.named(path, gone, self.moved.get(gone.file_path, gone.file_path), before or "")
        if not is_python_text(path, source):
            plugin = next((p for p in load_plugins() if p.owns(path)), None)
            read = plugin.tree(path, source.encode()) if isinstance(plugin, BaseLanguagePlugin) else None
            there = lines_with_name(read[0].root_node, name) if read is not None else code_uses(as_lines(source), name, python=False)
            return dict.fromkeys(there, True)
        module = self.module(path)
        if module is not None and (gone.metadata or {}).get("nested_in"):
            return self._names_inside(module, gone)
        if module is None:
            lines = {i: text for i, text in enumerate(as_lines(source), 1) if name in text}
            return dict.fromkeys((use.line for use in _by_text(self, path, gone, lines)), True)
        out: dict[int, bool | None] = dict.fromkeys(module.in_quotes(name), True)
        refs, now = list(module.references(name)), _where_it_was(self, gone)
        self.find_setters(sorted({n for ref in refs for n in module.variables_in(ref.on, ref.at)}))
        for ref in refs:
            said = _verdict(self, module, ref, now)
            can_be = self._may_be_left(module, ref, gone) if said is None else said is not Verdict.FOUND
            out[ref.line] = either(out.get(ref.line, False), can_be)
        return out

    def _names_inside(self, module: Module, gone: Node) -> dict[int, bool | None]:
        """The same for what was defined in a function: only its bare name can mean it, and not where that surely stands for something else
        now (bound_again.py)."""
        found = _lines_bound_again(self, module, gone)
        return {ref.line: ref.line not in found for ref in module.references(gone.name) if ref.bare == gone.name}

    def _may_be_left(self, module: Module, ref: Ref, gone: Node) -> bool | None:
        """Whether a use that leads to no definition of today can be one of the removed definition; None: the code does not say."""
        if ref.path:
            return None
        if ref.on is not None:
            thing = self.type_of(module, ref.on, ref.at)
            if thing is None or thing.what == "unsure":
                return None
            if thing.what == "module" and self._was(thing.id, gone.name, gone):  # which holds something else by that name today
                return True
            return None if self._given_as_before(module, {n.id for n in ast.walk(ref.on) if isinstance(n, ast.Name)}, ref.at) else False
        if class_id_of(gone) is not None:
            return False
        if ref.imported is None:
            return True  # what has the name today is no definition: `rate = None`
        # after a ``global`` the import gives the name to the file, and not to the function that it stands in
        around = (each for scope in reversed(ref.at.scopes) for each in module.bound_in(scope).items())
        name, bound = next((n, by) for n, by in around if ref.imported in by)
        if self.all_of(module.path, bound, gone, defined=name in module.defined) is not _Found.HERE:
            return True
        return None if self._given_as_before(module, {name}, ref.at) else False

    def _given_as_before(self, module: Module, names: set[str], at: Place) -> bool:
        """The same imports of the file give all these names as before the change."""
        given, before = {name: module.binding(name, at) for name in names}, self._before(module.path)
        return bool(names) and all(by is not None and None not in by[0] and by[0] == before.get(name) for name, by in given.items())

    def module(self, path: str) -> Module | None:
        """The parsed file; None when it is not there or this Python cannot parse it."""
        if path not in self._modules:
            self._modules[path] = _parsed(path, self.text(path), lazy=self._lazy) if path in self.files else None
        return self._modules[path]

    def _path_before(self, path: str) -> str | None:
        """Where the module that the changed file at *path* (now or before) holds was before. One that became a package was in ``core.py`` and
        not in ``core/__init__.py``, whatever file git pairs with that; and the other way round."""
        f = self.diff.by_new().get(path) or self.diff.by_old().get(path)
        if f is None or f.old_path == path:
            return f and f.old_path
        return other if (other := _other_form(path)) in self._deleted else f.old_path or self._came_from.get(path)

    @cached_property
    def _came_from(self) -> dict[str, str]:
        """Each new module of Python that git pairs with no old one, and the file that is gone and that the same import found: too much of it
        changed on its way into ``src/``."""
        new = [f.new_path for f in self.diff.files if f.new_path and f.old_path is None]
        gone = [f.old_path for f in self.diff.files if f.old_path and f.new_path is None and f.old_path in self._deleted]
        by_last: defaultdict[str, list[str]] = defaultdict(list)
        for path in gone:
            by_last[_as_module(path)[-1]].append(path)
        pairs = {path: [old for old in by_last.get(_as_module(path)[-1], ()) if _finds_both(old, path)] for path in new}
        return {path: old[0] for path, old in pairs.items() if len(old) == 1}

    def _path_now(self, path: str) -> str:
        """Where the module that was at *path* is now, if it is there."""
        return other if path in self._deleted and (other := _other_form(path)) in self.files else path

    def _module_before(self, path: str) -> Module | None:
        """The module in this file, by its path now or its old one, as it was."""
        if path not in self._old:
            was = self._path_before(path)
            source = self.side.before(was) if was else None
            self._old[path] = _parsed(path, source) if source is not None else None
        return self._old[path]

    def _before(self, path: str) -> dict[str, Bindings]:
        """What the module in this file bound at its top level before."""
        old = self._module_before(path)
        return old.bound_in(old.tree) if old is not None else {}

    @cached_property
    def had_by_an_export(self) -> dict[str, frozenset[str]]:
        """For TypeScript what :meth:`_was` says for Python: the files that gave a name before and do not now, by the name."""
        out: defaultdict[str, frozenset[str]] = defaultdict(frozenset)
        for path in sorted(f.old_path for f in self.diff.files if f.old_path and _may_lose_an_import(f)):
            if self._was_typescript(path):
                for gone in self.passed_on(path):
                    out[gone.name] |= {self.moved.get(path, path)}
        return out

    def importers(self, path: str) -> dict[str, dict[int, str]]:
        """The files that can use the default of the file with this old path, in the form of what a search for words finds."""
        return {p: {} for p in sorted(self.takers(path)[0])}

    def takers(self, path: str) -> tuple[frozenset[str], frozenset[str]]:
        """The files that can have an import of the default which the file with this old path has no more, from there or from a file that passes
        it on, and the names they can take it by. Who imports a default gives it a name of their own, so no word tells them. What the change
        itself writes is not in the graph of the old side."""
        if path not in self._takers:
            home, before = self.moved.get(path, path), {new: old for old, new in self.moved.items()}
            files, names, gives, todo = set(self.diff.by_new()), frozenset({DEFAULT}), dict[str, frozenset[str]](), [path]
            while todo:
                files |= {self.moved.get(p, p) for at in todo for p in self.side.importers(at, self.moved.get(at, at))}
                todo = []
                for p in sorted(files & self.files - {home}):
                    given = self.ts.passes_on(p, names, home) if self.ts.reads(p) else frozenset[str]()
                    if not given <= gives.get(p, frozenset()):
                        gives[p], names = given, names | given
                        todo.append(before.get(p, p))
            self._takers[path] = frozenset(files), names
        return self._takers[path]

    def was_the_default(self, gone: Node) -> bool:
        """Whether its file of TypeScript gave the definition *gone* as its default."""
        return self._was_typescript(gone.file_path) and self.ts.was_the_default(gone, self.side.before(gone.file_path) or "")

    def _was_typescript(self, path: str) -> bool:
        """Or JavaScript: the file with this old path, a program without an ending, too."""
        return suffix(path if suffix(path) else as_text_says(path, self.side.before(path) or "")) in self.ts.extensions

    def passed_on(self, path: str, told_values: set[ValueName] | None = None) -> Iterator[Node]:
        """The names that the file with this old path gave without a definition that is asked for by itself, and does not give now."""
        if asks_who_uses(path) and (judge := self._judge_of(suffix(path))) is not None:
            told = told_values if told_values is not None else set()
            for key, node in judge.values_gone(path, self.moved.get(path, path)):
                if key not in told:
                    told.add(key)
                    yield replace(node, metadata={_DEFINED: True})
            return
        if self._was_typescript(path):
            before, language = self.side.before(path), {} if suffix(path) else {LANGUAGE: "typescript"}
            for name, line in self.ts.exported_no_more(self.moved.get(path, path), path, before or ""):
                said = language | ({"default_export": True} if name == DEFAULT else {})
                yield Node(f"{path}:{name}:{NodeKind.CONSTANT}", name, NodeKind.CONSTANT, path, line, metadata=said or None)
        elif (old := self._module_before(path)) is not None:
            here = self._path_now(path)
            here = here if here in self.files else self.found_now_at(path, "")  # below ``src`` it is ``shop.rates`` as before
            given = _EVERY_PACKAGE_HAS if here.endswith("__init__.py") else _EVERY_MODULE_HAS
            for name in sorted(self._before(path).keys() - self.given_now(here) - given):
                bound = self._before(path)[name]
                brought = [by for by in self.at_run_time(old, bound) if by is not None and by.module != "__future__"]
                if here.endswith("__init__.py") and any(by.name == name and self.resolve_module(here, by.module) == here for by in brought):
                    continue  # ``from . import _core``: a module of the package, be it one that only a build makes. It is found without this line
                own = [] if brought else self._set_there(old, name)
                if not brought and not own:
                    continue
                line, said = (brought or own)[0].line, {_DEFINED: True} if own else None
                gone = Node(f"{path}:{name}:{NodeKind.CONSTANT}", name, NodeKind.CONSTANT, path, line, metadata=said)
                # of one that the file set itself and may still give itself, by ``exec`` say, who uses it is told as unclear, like for a function
                if self.find(here, name, gone) in ({_Found.LOST, _Found.UNKNOWN} if own else {_Found.LOST}):
                    yield gone

    def given_now(self, path: str) -> set[str]:
        """The names that a module of Python gives itself, by an import or a value, as a running program has them. None where no module is."""
        now = self.module(path)
        return {name for name, by in now.bound_in(now.tree).items() if self.at_run_time(now, by, name)} if now is not None else set[str]()

    def _set_there(self, module: Module, name: str) -> list[Own]:
        """Where the module sets the constant or variable *name* as it runs. None for a function or a class, which the graph has as a symbol, and
        for a file that is no module: ``LIMIT = 3`` is TOML, too."""
        own = [o for o in module.given.get(name, ()) if not self._for_type_checkers(module, o.at)] if asks_who_uses(module.path) else []
        return own if all(o.variable for o in own) else []

    def lost_by(self, gone: Node) -> list[Node]:
        """*gone* as it is asked for. A method whose class went, too: one of each class that its old place can give now, if none of these has
        the name, itself or from above. None where no such class is there: an object of it comes only from code that names the class, which
        has a row of its own."""
        owner = class_id_of(gone)
        if owner not in self.gone:
            return [gone]
        now = self._classes_now(gone.file_path, qual_of(owner)) if is_python(gone) else set[str]()
        if any(self._has(above, gone.name) for cid in now for above in self._line(cid)):
            return []
        there = [cid.rsplit(":", 2)[:2] for cid in sorted(now)]
        return [replace(gone, file_path=path, id=f"{path}:{qual}.{gone.name}:{gone.kind}") for path, qual in there]

    def _classes_now(self, path: str, qual: str) -> set[str]:
        """The classes that the module which was at *path* can give under this name; if none, those of the name above any that it gives, as
        one that the parts of a package keep to themselves."""

        def given(written: str) -> set[str]:
            things: _Things = frozenset({_Thing("module", self._path_now(path))})
            for part in written.split("."):
                things = _of_each(things, lambda on, name=part: self._attribute(on, name))
            return {thing.id for thing in things if thing is not None and thing.what == "class"}

        if found := given(qual):
            return found
        module = self.module(self._path_now(path))
        names = module.bound_in(module.tree) if module is not None else {}
        return {above for name in names for cid in given(name) for above in self._line(cid) if above.rsplit(":", 2)[1] == qual}

    # -- modules

    @_of_the_project
    def _modules_now(self) -> ModuleFiles:
        return self._modules_of(self.files) if self._deleted else self._modules_by_name

    @_of_the_project
    def _modules_by_name(self) -> ModuleFiles:
        """Which file an import means, by the rules and the settings that a build goes by. A file that is gone is there as long as nothing
        took its place."""
        return self._modules_of(self.files | {p for p in self._deleted if _other_form(p) not in self.files})

    def _modules_of(self, files: set[str]) -> ModuleFiles:
        there, imports = KnowledgeGraph(), self.side.imports()
        for path in sorted(files):
            name = PurePosixPath(path).name
            there.add_node(
                Node(f"{path}:{name}:{NodeKind.FILE}", name, NodeKind.FILE, path, metadata={"py_imports": imports.get(path, [])})
            )
        return ModuleFiles(there, self.side.folder())

    def files_of(self, path: str, written: str) -> list[str]:
        """The files an import in *path* can mean (``..pkg.mod``, ``pkg.mod``), and "" for a library's where it can be that one: a single
        file is certain. Python passes over what is not there, so one that is gone is meant only where no other surely is."""
        now = self._files_by(self._modules_now, path, written)
        return now if len(now) == 1 or not self._deleted else self._files_by(self._modules_by_name, path, written)

    def found_now_at(self, path: str, importer: str) -> str:
        """Where the module that was at *path* is, if the *importer* finds it there by the same import: in ``src/shop`` what was in ``shop``."""
        new = self.moved.get(path) or next((new for new, old in self._came_from.items() if old == path), path)
        module = ".".join(min(_as_module(path), _as_module(new), key=len))
        return new if _finds_both(path, new) and self.files_of(importer, module) == [new] else path

    def _files_by(self, modules: ModuleFiles, path: str, written: str) -> list[str]:
        module = written.lstrip(".")
        if not written or (written.startswith(".") and not path):
            return []
        dots = len(written) - len(module)
        may_be, certain = modules.options(path, dots, module)
        found = [file for name in may_be if (file := modules.files.get(name)) is not None]
        there = None if dots else modules.beside(path, module)
        if there is not None and found in ([], [there]):
            return self._file_beside(there, module)
        if not certain and len(own := [file for file in found if _is_around(file, module, path)]) == 1:
            return own
        by_python = (
            not dots and module.partition(".")[0] in sys.stdlib_module_names and not all(self._has_the_name(at, module) for at in found)
        )
        return found if (certain and not by_python) or not found else [*found, ""]

    def _file_beside(self, there: str, module: str) -> list[str]:
        """What an import of the absolute *module* means in the folder of the file *there*, which has the name. Python looks first in the
        folder of the program that was started, and for a module of a package in the folder above that."""
        folder = str(_folder_of(there, module))
        if self._takes_from(there, module):
            return []  # nothing takes a name from itself: a library has the name, too
        if BuiltinImporter.find_spec(top := module.partition(".")[0]) or FrozenImporter.find_spec(top):
            return []  # ``time``, ``io``: Python has it before it looks into any folder
        if f"{folder}/__init__.py" in self.files:
            return []
        first = self._starts_in(folder) or not self._modules_by_name.is_a_package(folder.replace("/", "."))
        return [there] if first and self._has_the_name(there, module) else [there, ""]  # what the file gave can come from a library now

    def _has_the_name(self, file: str, module: str) -> bool:
        """The first word of the *module*, whose *file* this is or was, still means something there: the file, or others in its folder."""
        package = f"{_folder_of(file, module) / module.partition('.')[0]}/"
        return file in self.files or any(path.startswith(package) for path in self.files)

    def _takes_from(self, path: str, module: str) -> bool:
        """The file at *path* takes a name from a *module*, or did before the change. A package can: its parts have its name."""
        if path.endswith("/__init__.py"):
            return False
        now = self.module(path)
        bound = [*now.bound_in(now.tree).values()] if now is not None else []
        return any(by is not None and by.module == module for each in (*bound, *self._before(path).values()) for by in each)

    def _starts_in(self, folder: str) -> bool:
        """A program is started in the *folder*: a file there says what it does as one, and takes nothing by the folder's name, which it
        would not find."""
        name = folder.replace("/", ".")
        there = (path for path in self._programs if str(PurePosixPath(path).parent) == folder)
        return any(not self._modules_by_name.takes_through(name, path) for path in there)

    @cached_property
    def _programs(self) -> list[str]:
        """The files with ``if __name__ == "__main__":``."""
        found = self.side.lines_with(["__main__"]).get("__main__", {})
        return [path for path, lines in found.items() if any("__name__" in text for text in lines.values())]

    def can_mean(self, path: str, written: str, file: str) -> bool:
        """Whether an import in *path* can mean this *file*, be it that the program is started with the one at *path*, in a package."""
        if file in self.files_of(path, written):
            return True
        beside = not written.startswith(".") and self._modules_by_name.beside(path, written) == file
        return beside and written.partition(".")[0] not in sys.stdlib_module_names and not self._takes_from(file, written)

    def surely_takes(self, path: str, file: str) -> bool:
        """Whether an import in *path* surely means this *file*, where one at least has its name; True where none has."""
        asked = [
            ("." * rec.get("dot_count", 0) + rec.get("module_path", ""), rec) for rec in self._modules_by_name.imports_of.get(path, ())
        ]
        if path == file or not any(self._modules_by_name.beside(path, module) == file for module, _ in asked if not module.startswith(".")):
            return True
        ways = {way for module, rec in asked for way in (module, *(f"{module.rstrip('.')}.{n[0]}" for n in rec.get("names", ())))}
        return any(self.files_of(path, way) == [file] for way in ways)

    def resolve_module(self, path: str, written: str) -> str | None:
        found = self.files_of(path, written)
        return found[0] if len(found) == 1 else None

    def dotted_module(self, dotted: str) -> str | None:
        return self.resolve_module("", dotted)

    def dotted_class(self, dotted: str) -> str | None:
        parts = dotted.split(".")
        for cut in range(len(parts) - 1, 0, -1):
            path = self.dotted_module(".".join(parts[:cut]))
            if path is None:
                continue
            thing: _Thing | None = _Thing("module", path)
            for part in parts[cut:]:
                thing = _one(self._attribute(thing, part)) if thing is not None else None
            return thing.id if thing is not None and thing.what == "class" else None
        return None

    def lost(self, path: str | None, gone: Node, *, may_be: bool) -> Verdict | None:
        """The module at *path* no longer has *gone*'s name; None where it is not certain which that is: it *may be* *gone*'s."""
        if path is None:
            return Verdict.UNCLEAR if may_be else None
        return _as_verdict(self.find(path, gone.name, gone))

    def find(self, path: str, name: str, gone: Node, *, its_own: bool = True) -> _Found:
        """What the module at *path* has under *name* now, and whether that was *gone*. Not *its_own*: before it gives itself one."""
        if path in self._deleted:
            return _Found.LOST if self._was(path, name, gone) else _Found.NEVER
        module = self.module(path)
        if module is None:
            return _Found.UNKNOWN if path == gone.file_path or self._was(path, name, gone) else _Found.NEVER
        if (path, name) in self._open:
            return _Found.NEVER
        self._open.add((path, name))
        try:
            bound = self.at_run_time(module, module.bound_in(module.tree).get(name) or [], name) if its_own else []
            if bound:
                what = self.all_of(path, bound, gone, defined=name in module.defined)
                runs = any(by is None or not by.at.guards for by in bound)  # else the import that fails may not run, and the module goes on
                return _Found.UNKNOWN if what is _Found.LOST and not runs and self._can_set(module, gone) else what
            if self._submodule(path, name) is not None:
                return _Found.OTHER
            found = {self._through_star(path, star, name, gone) for star in module.stars}
        finally:
            self._open.discard((path, name))
        if there := next((f for f in (_Found.HERE, _Found.OTHER) if f in found), None):
            return there
        if path == gone.file_path or self._was(path, name, gone):
            found.add(_Found.LOST)
        if _Found.LOST not in found:
            return _Found.UNKNOWN if _Found.UNKNOWN in found - {None} else _Found.NEVER
        return _Found.UNKNOWN if self._can_set(module, gone) or found & {None, _Found.UNKNOWN} else _Found.LOST

    def _can_set(self, module: Module, gone: Node) -> bool:
        """The module can give itself the name as it runs; one that was only passed on, by any use of its own module object, too."""
        return module.dynamic or (gone.id not in self.gone and module.reaches_itself)

    def _through_star(self, path: str, star: Import, name: str, gone: Node) -> _Found | None:
        """None: the star import is of a library, which may have the name."""
        origin = self.resolve_module(path, star.module)
        if origin is None:
            return None
        if origin == path:
            return _Found.NEVER
        there = self.find(origin, name, gone)
        return _Found.UNKNOWN if there in (_Found.HERE, _Found.OTHER) and not self._star_gives(origin, name) else there

    def _star_gives(self, path: str, name: str) -> bool:
        """The code says that ``from module import *`` takes *name*, which the module at *path* has."""
        module = self.module(path)
        if module is None or module.exports is None:
            return False
        return name in (self._listed(module, frozenset()) or ()) if module.exports else not name.startswith("_")

    def _listed(self, module: Module, around: frozenset[str]) -> frozenset[str] | None:
        """The names in the ``__all__`` of a module, those of another module's that it takes in with them (``*sub.__all__``)."""
        if not module.exports or module.path in around:
            return None
        out: set[str] = set()
        todo = list(module.exports)
        while todo:
            match todo.pop():
                case ast.List(elts=parts) | ast.Tuple(elts=parts):
                    todo += [p.value if isinstance(p, ast.Starred) else p for p in parts]
                case ast.BinOp(left=left, op=ast.Add(), right=right):
                    todo += [left, right]
                case ast.Constant(value=str() as said):
                    out.add(said)
                case ast.Attribute(value=on, attr="__all__"):
                    thing = self.type_of(module, on, Place((module.tree,)))
                    other = self.module(thing.id) if thing is not None and thing.what == "module" else None
                    names = self._listed(other, around | {module.path}) if other is not None else None
                    if names is None:
                        return None
                    out |= names
                case _:
                    return None
        return frozenset(out)

    def all_of(self, path: str, bound: Bindings, gone: Node, *, defined: bool) -> _Found:
        """What a name with these bindings in the file at *path* is. With several, one of them may still give it. *defined*: the
        file itself defines it."""
        here = _Found.HERE if defined else _Found.OTHER
        found = {self._imported_from(path, by, gone) if by is not None else here for by in bound}
        if len(found) == 1:
            return found.pop()
        if found & {_Found.LOST, _Found.UNKNOWN}:
            return _Found.UNKNOWN
        return _Found.HERE if _Found.HERE in found else _Found.OTHER

    def _imported_from(self, path: str, by: Import, gone: Node) -> _Found:
        module = self.module(path)
        if by.name is None:
            return _Found.OTHER
        found = self.files_of(path, by.module)
        if len(found) != 1:
            if by.name == gone.name and self.can_mean(path, by.module, gone.file_path):
                return _Found.UNKNOWN
            # a library's: the import gives the name or ends the module there, unless the code around goes on without it
            sure = (
                self.from_a_library(path, by.module)
                and module is not None
                and not self._runs_without(module, by.at, ModuleNotFoundError)  # what Python raises for a library that is not there
            )
            return _Found.HERE if sure else _Found.OTHER
        if self._submodule(found[0], by.name) is not None:
            return _Found.OTHER
        there = self.find(found[0], by.name, gone)
        return _Found.UNKNOWN if there is _Found.LOST and module is not None and self._runs_without(module, by.at, ImportError) else there

    def from_a_library(self, path: str, written: str) -> bool:
        """The import is of no package of this repository. One of this repository whose file is not here is nowhere."""
        top = written.partition(".")[0]
        return bool(top) and top not in self._folders and not self.files_of(path, written) and not self.files_of("", top)

    def at_run_time(self, module: Module, bound: Bindings, name: str = "") -> Bindings:
        """The bindings that a running program has: an import for type checkers alone gives it no name. A module that can change
        itself as it runs often says by such an import what it will have then. *name*: the one that they bind at the top level, to leave
        out the module's own, too, if none gives it a value: ``price: float``."""
        if module.reaches_itself:
            return bound
        own = not name or any(not self._for_type_checkers(module, o.at) for o in module.given.get(name, ()))
        return [by for by in bound if (own if by is None else not self._for_type_checkers(module, by.at))]

    def _for_type_checkers(self, module: Module, at: Place) -> bool:
        """It stands where no running program comes: under ``if TYPE_CHECKING:``, or in the other branch of ``if not TYPE_CHECKING:``."""
        return any(
            self._at_run_time_is(module, g.of.test, at) is True
            if isinstance(g, Else)
            else isinstance(g, ast.If) and self._at_run_time_is(module, g.test, at) is False
            for g in at.guards
        )

    def _at_run_time_is(self, module: Module, test: ast.expr, at: Place) -> bool | None:
        """What a condition is when the program runs, as far as ``TYPE_CHECKING``, False there, and what is written out settle it."""
        match test:
            case ast.Constant(value=value):
                return bool(value)
            case ast.UnaryOp(op=ast.Not(), operand=part):
                return None if (of := self._at_run_time_is(module, part, at)) is None else not of
            case ast.BoolOp(op=op, values=parts):
                settles = isinstance(op, ast.Or)
                known = {self._at_run_time_is(module, part, at) for part in parts}
                return settles if settles in known else None if None in known else not settles
        return False if module.origin(test, at) == "typing.TYPE_CHECKING" else None

    def _was(self, path: str, name: str, gone: Node) -> bool:
        """The file at *path* had *gone* under *name* before: its own definition, or one it took from elsewhere. Another
        definition of that name that the diff removed is that one's to report, and so is a variable of the file; whoever passed a variable on
        and does no more has a row of its own."""
        old = self._path_before(path) or path
        if self.moved.get(old, old) == gone.file_path or old == gone.file_path:
            return True
        if was_defined_there(gone) or not any(by is not None for by in self._before(path).get(name, ())):
            return False
        return not any(f"{old}:{name}:{kind}" in self.gone for kind in (NodeKind.FUNCTION, NodeKind.CLASS))

    def _submodule(self, path: str, name: str) -> str | None:
        folder = PurePosixPath(path)
        if folder.name != "__init__.py":
            return None
        forms = (f"{folder.parent}/{name}.py", f"{folder.parent}/{name}/__init__.py")
        return next((p for there in (self.files, self._deleted) for p in forms if p in there), None)  # a module can have become a package

    def brings_a_module(self, path: str, by: Import, gone: Node) -> bool:
        """``from shop import rate`` is the module ``shop/rate.py``, and was before: the package never had *gone* itself under that name."""
        package = self.resolve_module(path, by.module)
        inside = self._submodule(package, gone.name) if package is not None else None
        return package is not None and inside is not None and inside not in self._deleted and not self._was(package, gone.name, gone)

    def is_no_function(self, path: str, by: Import, attribute: str = "", seen: frozenset[tuple[str, str]] = frozenset()) -> bool:
        """What an import in the file at *path* names, or an *attribute* of it, is known to be nothing that can be called: a module or a
        constant. Of the standard library, only of what this program has loaded itself. *seen*: the names that led here; files that
        import one from each other say nothing of it."""
        names = [n for n in (by.name, attribute) if n]
        there = self.resolve_module(path, by.module)
        while there is not None and names and (inner := self._submodule(there, names[0])) is not None:
            there, names = inner, names[1:]
        if not names:
            return True
        if there is None:
            found: object = sys.modules.get(by.module) if by.module.partition(".")[0] in sys.stdlib_module_names else None
            for name in names:
                found = getattr(found, name, None)
            return found is not None and not callable(found)
        module = self.module(there)
        bound = module.bound_in(module.tree).get(names[0], []) if module is not None else []
        if module is not None and len(names) == len(bound) == 1 and (further := bound[0]) is not None:
            return (there, names[0]) not in seen and self.is_no_function(there, further, seen=seen | {(there, names[0])})
        return module is not None and len(names) == 1 and bound != [] and names[0] not in module.defined

    # -- what stands around a use

    def guarded(self, module: Module, ref: Ref) -> bool:
        """The code goes on without the name: it catches the error, or reads the name only for a type checker."""
        error = ImportError if ref.imported is not None else NameError if ref.bare or ref.path else AttributeError
        if ref.imported is not None and self.resolve_module(module.path, ref.imported.module) in self._deleted:
            error = ModuleNotFoundError
        return self._runs_without(module, ref.at, error)

    def _runs_without(self, module: Module, at: Place, error: type[Exception]) -> bool:
        for guard in at.guards:
            if isinstance(guard, (ast.Try, ast.TryStar)):
                caught = [h.type for h in guard.handlers]
            elif isinstance(guard, ast.ExceptHandler):  # the second choice of an import
                caught = [guard.type] if issubclass(error, ImportError) else []
            elif isinstance(guard, (ast.If, Else)):
                if self._for_type_checkers(module, replace(at, guards=(guard,))):
                    return True
                continue
            else:
                calls = [i.context_expr for i in getattr(guard, "items", ()) if isinstance(i.context_expr, ast.Call)]
                caught = [a for c in calls if module.origin(c.func, at) == "contextlib.suppress" for a in c.args]
                # ``with pytest.raises(ImportError):``, ``self.assertRaises``: who hands an error itself to a ``with`` waits for it
                caught += [c.args[0] for c in calls if c.args and self._names_an_error(module, c.args[0], at)]
            if any(self._catches(module, c, at, error) for c in caught):
                return True
        return False

    def _names_an_error(self, module: Module, said: ast.expr, at: Place) -> bool:
        """``ImportError``, ``(ValueError, ImportError)``, and not ``print``."""
        names = [module.origin(one, at) or "" for one in (said.elts if isinstance(said, ast.Tuple) else [said])]
        known = [getattr(builtins, name.removeprefix("builtins."), None) for name in names if name.startswith("builtins.")]
        return any(isinstance(one, type) and issubclass(one, BaseException) for one in known)

    def _catches(self, module: Module, caught: ast.expr | None, at: Place, error: type[Exception]) -> bool:
        """``except caught`` takes *error*, or may: a class of this repository is never the base of a builtin error, but
        a library's name can be a builtin one's."""
        if caught is None:
            return True
        if isinstance(caught, ast.Tuple):
            return any(self._catches(module, c, at, error) for c in caught.elts)
        name = module.origin(caught, at) or ""
        cls = getattr(builtins, name.removeprefix("builtins."), None) if name.startswith("builtins.") else None
        if isinstance(cls, type):
            return issubclass(error, cls)
        thing = self.type_of(module, caught, at)
        return thing is None or thing.what != "class"

    def may_set(self, module: Module, gone: Node) -> bool:
        """The file sets *gone*'s name itself, on the module, on an object of the class or on something it does not tell."""
        owner = class_id_of(gone)
        for on, at in module.set_from_outside(gone.name):
            thing = self.type_of(module, on, at)
            if thing is None and owner is not None:
                return True
            if thing is None:
                continue
            if thing.id == gone.file_path or (thing.what in ("class", "instance", "super") and owner in self._line(thing.id)):
                return True
            if thing.what == "unsure" and owner is None and self.can_mean(module.path, thing.id, gone.file_path):
                return True
        return False

    # -- what an expression is

    def type_of(self, module: Module, node: ast.expr, at: Place) -> _Thing | None:
        """What *node* is, when the code says that it is one thing; None when it does not."""
        return _one(self.can_be(module, node, at))

    def can_be(self, module: Module, node: ast.expr, at: Place) -> _Things:
        """All that *node* can be, by what the names in it are bound to, here or in the files they lead to."""
        if isinstance(node, (ast.Constant, ast.JoinedStr, ast.List, ast.Dict, ast.Set, ast.Tuple, ast.ListComp, ast.SetComp, ast.DictComp)):
            return frozenset({_EXTERNAL})
        if isinstance(node, ast.Name):
            while len(at.scopes) > 1 and isinstance(at.scopes[-1], ast.ClassDef) and not bound_before(at.scopes[-1], node):
                at = Place(at.scopes[:-1])  # the body of a class runs once, line by line: what it binds further down is not there yet
            return self._name(module, node.id, at)
        if isinstance(node, ast.Attribute):
            return _of_each(self.can_be(module, node.value, at), lambda on: self._attribute(on, node.attr))
        if not isinstance(node, ast.Call):
            return _NOT_SAID
        called = module.origin(node.func, at) or ""
        if called == "builtins.super":
            return frozenset({self._super(module, node, at)})
        if called == "builtins.type" and len(node.args) == 1:
            made_of = self.can_be(module, node.args[0], at)
            return _of_each(made_of, lambda t: frozenset({replace(t, what="class")}) if t.what == "instance" else _NOT_SAID)
        if _builtin_class(called):
            return frozenset({_EXTERNAL})
        if isinstance(node.func, ast.Attribute) and node.func.attr == argparse.ArgumentParser.parse_args.__name__:
            fresh = len(node.args) < 2 and all(k.arg == "args" for k in node.keywords)
            return frozenset({_Thing("external", _OPTIONS) if fresh and self._made_by(module, node.func.value, at) == _PARSER else None})
        return _of_each(
            self.can_be(module, node.func, at), lambda t: frozenset({_Thing("instance", t.id)}) if t.what == "class" else _NOT_SAID
        )

    def _super(self, module: Module, call: ast.Call, at: Place) -> _Thing | None:
        """``super()`` stands for its second argument, which is the method's first parameter when it is not written."""
        cid = self._class_around(module, at)
        if cid is None:
            return None
        method = next(at.scopes[i + 1] for i in range(len(at.scopes) - 2, -1, -1) if isinstance(at.scopes[i], ast.ClassDef))
        first = params(method)[:1]
        stands_for = call.args[1] if len(call.args) == 2 else ast.Name(first[0].arg, ast.Load()) if first else None
        thing = self.type_of(module, stands_for, at) if stands_for is not None else None
        return _Thing("super", cid, of_class=thing is not None and thing.what == "class")

    def one_below_has(self, cid: str, name: str) -> bool:
        """Whether a class below has the member itself: only then it matters whether an object can be of such a one."""
        if (cid, name) not in self._had_below:
            self._had_below[cid, name] = any(self._has(below, name) for below in self._below(cid))
        return self._had_below[cid, name]

    def made_here(self, module: Module, node: ast.expr, at: Place) -> str | None:
        """The class that an object is of, and of none below it: the one that a call of it by its name makes, ``Cart()``, also where a variable, a field of
        the object itself or a plain function gives nothing but that. A parameter ``c: Cart`` may be of a class below."""
        if (here := (module.path, id(node))) in self._making:
            return None  # it leads back to itself
        self._making.add(here)
        try:
            if isinstance(node, ast.Call):
                return self._made_by_a_call(module, node, at)
            cls = module.owner_of(node.value.id, at) if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) else None
            if isinstance(node, ast.Attribute) and cls is not None:
                held = self._only_value_of_a_field(module, cls, node.attr)
            else:
                held = self._only_value_of_a_name(module, node, at)
            return self.made_here(*held) if held is not None else None
        finally:
            self._making.discard(here)

    def _made_by_a_call(self, module: Module, call: ast.Call, at: Place) -> str | None:
        cid = self._class_by_name(module, call.func, at)
        if cid is None:
            return self._always_given(module, call.func, at)
        said = [self._statement(c) for c in self._line(cid)]  # a class can say itself what a call gives
        return cid if all(s is not None and "__new__" not in s[0].bound_in(s[1]) for s in said) else None

    def _only_value_of_a_name(self, module: Module, node: ast.expr, at: Place) -> tuple[Module, ast.expr, Place] | None:
        """What a variable holds, and where that is written, where nothing else gives it anything. A constant is left out, as in :func:`_values`."""
        home = self.home_of(module, node, at)
        if home is None or isinstance(scope := home.inside.scopes[-1], ast.ClassDef):
            return None
        there, name = home.module, home.name
        values = [value for _, value in _given_to(scope, name)]
        held = [value for value in values if value is not None and not isinstance(value, ast.Constant)]
        if len(held) != 1 or len(values) != len(there.bound_in(scope)[name]):
            return None
        return None if isinstance(scope, ast.Module) and self._set_elsewhere(there.path, name) else (there, held[0], home.inside)

    def made_for_none(self, module: Module, node: ast.expr, at: Place) -> str | None:
        """The class of a parameter for whoever gives none: ``cart = cart or Cart()``, or ``if cart is None: cart = Cart()``, and the *node* reads it behind
        that on the straight way. Any other condition can know which of them it is."""
        scope = at.scopes[-1]
        if not isinstance(node, ast.Name) or not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) or module.tested(node.id, at):
            return None
        given, found = _given_to(scope, node.id), module.binding(node.id, at)
        if found is None or found[1].scopes[-1] is not scope or len(found[0]) != 2 or len(given) != 1 or not can_be_none(scope, node.id):
            return None  # what else gives it something is the parameter
        statement, _ = given[0]
        value = given_for_none(scope, statement, node.id)
        cid = self.made_here(module, value, found[1]) if value is not None else None
        return cid if cid is not None and comes_straight(statement, node, scope) else None

    def _always_given(self, module: Module, name: ast.expr, at: Place) -> str | None:
        """The class of what a plain function gives, ``def make(): return Cart()``, whatever way it ends. A method can be another one below."""
        home = self.home_of(module, name, at)
        if home is None or isinstance(scope := home.inside.scopes[-1], ast.ClassDef) or len(home.module.bound_in(scope)[home.name]) != 1:
            return None
        function = next((n for n in own_nodes(scope) if isinstance(n, ast.FunctionDef) and n.name == home.name), None)
        if (
            function is None
            or function.decorator_list
            or (isinstance(scope, ast.Module) and self._set_elsewhere(home.module.path, home.name))
        ):
            return None
        inside, own = Place((*home.inside.scopes, function)), list(own_nodes(function))
        given = [n.value for n in own if isinstance(n, ast.Return) and n.value is not None]
        if any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in own):
            return None
        made = {self.made_here(home.module, value, inside) for value in given}
        return made.pop() if len(made) == 1 else None

    def went_by_its_type(self, module: Module, ref: Ref, gone: Node) -> bool:
        """Whether the type that the code gives the object, ``cart: Cart``, has the member no more, and a class below that one has it."""
        owner = class_id_of(gone)
        said = self.can_be(module, ref.on, ref.at) - _NOT_SAID if ref.on is not None and owner is not None else frozenset[_Thing | None]()
        thing = _one(said)
        if thing is None or owner is None or thing.what not in ("class", "instance") or not self.one_below_has(thing.id, gone.name):
            return False
        return self.lookup(thing.id, gone.name, owner, below=False) is Verdict.BROKEN

    def class_itself(self, module: Module, node: ast.expr, at: Place) -> str | None:
        """The class that a name says, ``Cart`` of ``Cart.pay(cart)``, and no variable that can hold one below it: ``cls``, ``kind: type[Cart]``."""
        named = isinstance(node, ast.Name) or (
            isinstance(node, ast.Attribute) and (on := self.type_of(module, node.value, at)) is not None and on.what == "module"
        )
        cid = self._class_by_name(module, node, at) if named else None
        return cid if cid is not None and self.type_of(module, node, at) == _Thing("class", cid) else None

    def _only_value_of_a_field(self, module: Module, cls: ast.ClassDef, name: str) -> tuple[Module, ast.expr, Place] | None:
        """What a field of the object itself holds, and where that is written: ``self.cart = Cart()``, or ``cart = Cart()`` in the body of its class. None where
        a class above or below sets it as well, or other code does, ``desk.cart = other``. A constant is left out, as in :func:`_values`."""
        cid = self._class_id(module, Place((*module.place[id(cls)].scopes, cls)))
        line = {*self._line(cid), *self._below(cid)}
        held: list[tuple[Module, ast.expr | None, Place]] = []
        for said in map(self._statement, line):
            own = said[0].own.get(id(said[1])) if said is not None else None
            if said is None or (own is not None and own.sets_any):
                return None
            there, statement = said
            if name in there.bound_in(statement):
                inside = Place((*there.place[id(statement)].scopes, statement))
                if any(
                    isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id == name for n in own_nodes(statement)
                ):
                    return None  # of a dataclass or a model: whoever makes the object gives it
                values = _values(there, asked := ast.Name(name, ast.Load()), inside)
                if any(value is asked or self._is_asked_itself(there, value, place) for value, place in values):
                    return None
                held += [(there, value, place) for value, place in values]
            if own is not None and name in own.set:
                if (given := there.given_to_itself(statement, name)) is None:
                    return None
                held += [(there, value, place) for value, place in given]
        found = [(there, value, place) for there, value, place in held if value is not None and not isinstance(value, ast.Constant)]
        if len(found) != 1:
            return None
        for path in self.lines_with({name})[name]:
            other = self.module(path) if is_python_text(path, self.text(path)) else None
            if other is None:
                continue
            for on, place in other.set_from_outside(name):
                if (thing := self.type_of(other, on, place)) is None or thing.id in line:
                    return None
        return found[0]

    def _is_asked_itself(self, module: Module, value: ast.expr, at: Place) -> bool:
        """An object in the body of a class that says what is read there (``__get__``): that is not the object."""
        cid = self.made_here(module, value, at)
        said = [self._statement(c) for c in self._line(cid)] if cid is not None else []
        return any(one is None or "__get__" in one[0].bound_in(one[1]) for one in said)

    def _class_by_name(self, module: Module, name: ast.expr, at: Place) -> str | None:
        """The class of the project whose statement a name leads to, through imports and variables that are set once; None for one that
        is passed around: ``cls``, ``type(self)``, a parameter."""
        seen: set[tuple[str, str]] = set()
        while (home := self.home_of(module, name, at)) is not None and (home.module.path, home.name) not in seen:
            seen.add((home.module.path, home.name))
            if (qual := qualified(home.inside, home.name)) in home.module.classes:
                return f"{home.module.path}:{qual}:{NodeKind.CLASS}"
            held = _values(home.module, ast.Name(home.name, ast.Load()), home.inside)
            if len(held) != 1:
                return None
            module, (name, at) = home.module, held[0]
        return None

    def _made_by(self, module: Module, node: ast.expr, at: Place) -> str | None:
        """The full name of what a call makes it with, also when a variable that is set once holds the result."""
        held = _values(module, node, at)
        node, at = held[0] if len(held) == 1 else (node, at)
        return module.origin(node.func, at) if isinstance(node, ast.Call) else None

    def from_class(self, path: str, call: ast.Call, *, by_an_object: bool) -> bool | None:
        """Whether *call* takes the method from its class, so that ``self`` is among the arguments: ``C.m(obj)``, or ``m(obj)``
        after ``m = C.m``. None when it can do either. *by_an_object*: the graph has linked the call as one on an object of the
        class, which decides where the code read here does not say what the receiver is."""
        module = self.module(path)
        at = module.place_of(call) if module is not None else None
        if module is None or at is None:
            return None
        took = {self._taken_from(module, m, where, by_an_object) for m, where in _values(module, call.func, at)}
        return took.pop() if len(took) == 1 else None

    def _taken_from(self, module: Module, method: ast.expr, at: Place, by_an_object: bool) -> bool | None:
        if not isinstance(method, ast.Attribute):
            return None
        read = method.value
        by_name = isinstance(read, ast.Attribute) or (isinstance(read, ast.Name) and module.owner_of(read.id, at) is None)
        things = self.can_be(module, read, at)
        took = {self._is_the_class(thing, by_name) if thing is not None else False if by_an_object else None for thing in things}
        return took.pop() if len(took) == 1 else None

    def _is_the_class(self, thing: _Thing, by_name: bool) -> bool | None:
        if thing.what != "class":
            return thing.of_class
        said = self._statement(thing.id) if by_name else None
        if said is None:
            return True
        there, node = said
        stands = self._decorators.stands(there, node, there.place[id(node)])
        return None if stands is None else stands is Stands.CLASS

    def is_library(self, module: Module, node: ast.expr, at: Place) -> bool:
        return self.type_of(module, node, at) == _EXTERNAL

    def home_of(self, module: Module, node: ast.expr, at: Place) -> Home | None:
        """Where the repository binds what a name or an attribute reads: a variable, a function, a class, a method."""
        seen: set[tuple[str, str]] = set()
        while True:
            if isinstance(node, ast.Attribute):
                on = self.type_of(module, node.value, at)
                if on is not None and on.what in ("class", "instance"):
                    return self._method(on, node.attr)
                there, name = self.module(on.id) if on is not None and on.what == "module" else None, node.attr
            elif isinstance(node, ast.Name):
                found = module.binding(node.id, at)
                if found is not None and not any(found[0]):
                    return Home(module, node.id, found[1])
                there, name = self._brought(module, node.id, found[0] if found is not None else None)
            else:
                return None
            if there is None or (there.path, name) in seen:
                return None
            seen.add((there.path, name))
            module, node, at = there, ast.Name(name, ast.Load()), Place((there.tree,))

    def _method(self, on: _Thing, name: str) -> Home | None:
        for module, node in filter(None, map(self._statement, self._line(on.id))):
            if name in module.bound_in(node):
                return Home(module, name, Place((*module.place[id(node)].scopes, node)), on.what == "instance")
        return None

    def _brought(self, module: Module, name: str, bound: Bindings | None) -> tuple[Module | None, str]:
        """The file that an import takes *name* from, and its name there."""
        if bound is None:
            homes = (self.module(self.resolve_module(module.path, star.module) or "") for star in module.stars)
            return next((m for m in homes if m is not None and name in m.bound_in(m.tree)), None), name
        by = bound[0]
        if len(bound) != 1 or by is None or by.name is None:
            return None, name
        return self.module(self.resolve_module(module.path, by.module) or ""), by.name

    def extends(self, cid: str, outside: str) -> bool:
        """The class, or one that extends it, may have the class *outside*, of a library, among its bases."""
        said = [self._statement(c) for d in (cid, *self._below(cid)) for c in self._line(d)]
        if None in said:
            return True
        bases = [(m, b.value if isinstance(b, ast.Subscript) else b, m.place[id(n)]) for m, n in filter(None, said) for b in n.bases]
        inside = [(m, b, at) for m, b, at in bases if (t := self.type_of(m, b, at)) is None or t.what != "class"]
        return any(m.origin(b, at) in (None, outside) for m, b, at in inside)

    def _stays(self, module: Module, name: str, at: Place, cid: str) -> bool:
        """The code around does not ask whether the variable is of a class that is neither above nor below *cid*: where it is
        one, the object is of a class that the code does not name."""
        for asked, place in module.tested(name, at):
            thing = self.type_of(module, asked, place)
            if thing is None or thing.what != "class" or not (thing.id in self._line(cid) or cid in self._line(thing.id)):
                return False
        return True

    def _attribute(self, on: _Thing, name: str) -> _Things:
        if on.what == "external":
            return frozenset({on})
        if on.what == "package":
            return frozenset({self._written("", f"{on.id}.{name}")})
        if on.what in ("class", "instance", "super"):
            path, qual, _ = on.id.rsplit(":", 2)
            module = self.module(path)
            if on.what == "class" and module is not None and f"{qual}.{name}" in module.classes:
                return frozenset({_Thing("class", f"{path}:{qual}.{name}:{NodeKind.CLASS}")})
            return self._in_the_class(on.id, name) | _NOT_SAID  # an object can be given another one from anywhere
        if on.what != "module":
            return _NOT_SAID
        sub = self._submodule(on.id, name)
        module = self.module(on.id)
        brought = [by for by in module.bound_in(module.tree).get(name, ()) if by is not None and by.name] if module is not None else []
        if sub is not None and all(
            self.resolve_module(on.id, by.module) != sub for by in brought
        ):  # else ``from .tax import tax``: what that has
            return frozenset({_Thing("module", sub)})
        return self._name(module, name, Place((module.tree,))) if module is not None else _NOT_SAID

    def _in_the_class(self, cid: str, name: str) -> _Things:
        """What the bodies of the class, of those above it and of those below it bind *name* to."""
        said = [s for c in (*self._line(cid), *self._below(cid)) if (s := self._statement(c)) is not None and name in s[0].bound_in(s[1])]
        return frozenset().union(*(self._name(m, name, Place((*m.place[id(node)].scopes, node))) for m, node in said))

    def _written(self, path: str, written: str) -> _Thing:
        """The module an import names."""
        found = self.files_of(path, written)
        if found:
            return _Thing("module", found[0]) if len(found) == 1 else _Thing("unsure", written)
        return _Thing("package", written) if written.startswith(".") or written in self._folders else _EXTERNAL

    def _imported(self, path: str, by: Import) -> _Things:
        if by.name is None:
            return frozenset({self._written(path, by.module)})
        origin = self._written(path, by.module)
        if origin.what == "module" and origin.id != path:
            return self._attribute(origin, by.name)
        if origin.what in ("module", "package"):
            return frozenset({self._written(path, f"{by.module}{'' if by.module.endswith('.') else '.'}{by.name}")})
        return frozenset({origin if origin.what == "external" else None})

    def _class_around(self, module: Module, at: Place) -> str | None:
        """The id of the class whose method the innermost function of the place is in."""
        within = next((i for i in range(len(at.scopes) - 1, -1, -1) if isinstance(at.scopes[i], ast.ClassDef)), None)
        if within is None or within == len(at.scopes) - 1:
            return None
        return self._class_id(module, Place(at.scopes[: within + 1]))

    def _class_id(self, module: Module, inside: Place) -> str:
        """The id of the class whose body the place is."""
        qual = ".".join(s.name for s in inside.scopes if isinstance(s, DEFS))
        return f"{module.path}:{qual}:{NodeKind.CLASS}"

    def _name(self, module: Module, name: str, at: Place) -> _Things:
        found = module.binding(name, at)
        here = (module.path, name, id(found[1].scopes[-1]) if found is not None else 0)
        if here in self._open:
            return _NOT_SAID  # it leads back to itself
        self._open.add(here)
        try:
            things = self._meanings(module, name, at)
            return frozenset(None if t and t.what == "instance" and not self._stays(module, name, at, t.id) else t for t in things)
        finally:
            self._open.discard(here)

    def _meanings(self, module: Module, name: str, at: Place) -> _Things:
        """What each binding of the name gives it: an import, a class statement, a parameter or an assignment."""
        found = module.binding(name, at)
        if found is None:
            if not module.stars:
                return frozenset({_EXTERNAL}) if hasattr(builtins, name) else _NOT_SAID
            starred = frozenset().union(*(self._imported(module.path, replace(star, name=name)) for star in module.stars))
            known = starred - {None, _EXTERNAL}
            return known if len(known) == 1 else _NOT_SAID
        bound, inside = found
        out: _Things = frozenset().union(*(self._imported(module.path, by) for by in bound if by is not None))
        scope, others = inside.scopes[-1], sum(by is None for by in bound)
        param = next((p for p in params(scope) if p.arg == name), None)
        if param is not None:
            return frozenset({self._parameter(module, param, inside)}) if len(bound) == 1 else _NOT_SAID
        if (cls := qualified(inside, name)) in module.classes:
            others -= sum(isinstance(n, ast.ClassDef) and n.name == name for n in own_nodes(scope))
            out |= {_Thing("class", f"{module.path}:{cls}:{NodeKind.CLASS}")}
        if others:
            out |= self._assigned(module, scope, name, inside, others)
            if out != _NOT_SAID and isinstance(scope, ast.Module) and self._set_elsewhere(module.path, name):
                out |= _NOT_SAID
        return out

    def _set_elsewhere(self, path: str, name: str) -> bool:
        """Another file sets the variable *name* of the module at *path* (``settings.client = Fake()``)."""
        self.find_setters([name])
        return path in self._set[name]

    def find_setters(self, names: list[str]) -> None:
        """Look for what sets each variable from another file, in one search of the repository."""
        new = [name for name in names if name not in self._set]
        self._set.update({name: set() for name in new})  # what one is set on is looked up in names that may be read from here
        for name, hits in self.side.lines_with(new).items():
            told = re.compile(rf"""[.'"]{re.escape(name)}\b""")
            there = [p for p, lines in hits.items() if any(map(told.search, lines.values())) and is_python_text(p, self.text(p))]
            for module in filter(None, map(self.module, there)):
                things = [self.type_of(module, on, at) for on, at in module.set_from_outside(name)]
                self._set[name] |= {t.id for t in things if t is not None and t.what == "module" and t.id != module.path}

    def _parameter(self, module: Module, param: ast.arg, inside: Place) -> _Thing | None:
        """``self`` or ``cls``, or an annotated parameter."""
        fn, outside = inside.scopes[-1], Place(inside.scopes[:-1])
        if module.owner_of(param.arg, inside) is None or not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return self._annotated(module, param.annotation, outside)
        is_class = fn.name in _IMPLICIT_CLASS_METHODS or module.decorated(fn, "builtins.classmethod", inside)
        return _Thing("class" if is_class else "instance", self._class_id(module, outside))

    def _assigned(self, module: Module, scope: ast.AST, name: str, at: Place, bindings: int) -> _Things:
        """What the *bindings* of a variable in *scope* that are no import and no class give it: what they make, or are annotated
        with. One that is not there is made by something else, or by a function that declares the name ``global`` or ``nonlocal``."""
        out: _Things = frozenset()
        for node in own_nodes(scope):
            if isinstance(node, ast.Assign):
                made = sum(isinstance(t, ast.Name) and t.id == name for t in node.targets)
                if made:
                    out |= self.can_be(module, node.value, at)
                    bindings -= made
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
                said = self._annotated(module, node.annotation, at)
                out |= self.can_be(module, node.value, at) if said is None and node.value is not None else {said}
                bindings -= 1
        return out if bindings == 0 else out | _NOT_SAID

    def _annotated(self, module: Module, annotation: ast.expr | None, at: Place) -> _Thing | None:
        """An object of the one class an annotation names: ``C``, ``"C"``, ``Optional[C]``, ``C | None``; for ``type[C]`` the class."""
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = parse_python(annotation.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(annotation, ast.BinOp):
            sides = [s for s in (annotation.left, annotation.right) if not (isinstance(s, ast.Constant) and s.value is None)]
            return self._annotated(module, sides[0], at) if len(sides) == 1 else None
        if isinstance(annotation, ast.Subscript):
            of = module.origin(annotation.value, at)
            if of in ("builtins.type", "typing.Type"):
                an_object = self._annotated(module, annotation.slice, at)
                return replace(an_object, what="class") if an_object is not None and an_object.what == "instance" else None
            return self._annotated(module, annotation.slice, at) if of == "typing.Optional" else None
        if not isinstance(annotation, (ast.Name, ast.Attribute)):
            return None
        written = module.origin(annotation, at) or ""
        if _builtin_class(written) or written == _OPTIONS:
            return _Thing("external", _OPTIONS) if written == _OPTIONS else _EXTERNAL
        named = self.class_named(module, annotation, at)
        return _Thing("instance", named) if named is not None else None

    def class_named(self, module: Module, name: ast.expr, at: Place) -> str | None:
        """The id of the class of the project that a name in an annotation stands for."""
        named = self.type_of(module, _read_later(name), at)
        return named.id if named is not None and named.what == "class" else None

    # -- classes

    @cached_property
    def _extends(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        """class -> its bases, and base -> its subclasses, as the graph has them."""
        up: defaultdict[str, list[str]] = defaultdict(list)
        down: defaultdict[str, list[str]] = defaultdict(list)
        for c, b in self.side.bases():
            up[c].append(b)
            down[b].append(c)
        return up, down

    def _statement(self, cid: str) -> tuple[Module, ast.ClassDef] | None:
        path, qual, _ = cid.rsplit(":", 2)
        module = self.module(path)
        return (module, module.classes[qual]) if module is not None and qual in module.classes else None

    def _base(self, module: Module, base: ast.expr, at: Place) -> _Thing | None:
        return self.type_of(module, base.value if isinstance(base, ast.Subscript) else base, at)

    def _bases(self, cid: str) -> list[str]:
        said = self._statement(cid)
        out = list(self._extends[0].get(cid, []))
        if said is not None:
            module, node = said
            things = [self._base(module, b, module.place[id(node)]) for b in node.bases]
            out += [t.id for t in things if t is not None and t.what == "class" and t.id not in out]
        return out

    def _line(self, cid: str) -> list[str]:
        """The class and its ancestors, nearest first."""
        out = [cid]
        for c in out:
            out += [b for b in self._bases(c) if b not in out]
        return out

    def _below(self, cid: str) -> list[str]:
        out = [cid]
        for c in out:
            out += [d for d in self._extends[1].get(c, []) if d not in out]
        return out[1:]

    def _has(self, cid: str, name: str) -> bool | None:
        """The class itself, or a base of it that is not a class of this repository, defines or sets *name*; None when
        that cannot be known."""
        said = self._statement(cid)
        if said is None:
            return None
        module, node = said
        bound, own, at = module.bound_in(node), module.own.get(id(node)), module.place[id(node)]
        if name in bound or (own is not None and name in own.set):
            return True
        outside = {self._outside(module, b, at, name) for b in node.bases}
        dynamic = (
            (own is not None and own.sets_any)
            or "__getattr__" in bound
            or "__getattribute__" in bound
            or any(k.arg != "metaclass" or module.origin(k.value, at) != "abc.ABCMeta" for k in node.keywords)
            or any(module.origin(d, at) not in _ADDS_NO_PLAIN_NAME for d in node.decorator_list)
        )
        return True if True in outside else None if dynamic or None in outside else False

    def _outside(self, module: Module, base: ast.expr, at: Place, name: str) -> bool | None:
        """A base from outside the repository defines *name*. False for a base inside it, which is asked itself."""
        thing = self._base(module, base, at)
        if thing is not None and thing.what == "class":
            return False
        written = module.origin(base.value if isinstance(base, ast.Subscript) else base, at) or ""
        where, _, cls = written.rpartition(".")
        found = getattr(_ASKED.get(where), cls, None)
        return hasattr(found, name) if isinstance(found, type) else None

    def lookup(self, cid: str, name: str, owner: str, *, above: bool = False, below: bool = True) -> Verdict | None:
        """What a use of *name* on the class *cid* finds now that the class *owner* lost it: FOUND when that is what it found
        before, None when the use was never *owner*'s. *above*: the search starts past the class itself. *below*: it may be on a class that
        extends *cid*, which can have the name."""
        line = self._line(cid)
        if owner not in line:
            return self._through_subclasses(cid, name, owner)
        unknown = False
        for i, c in enumerate(line):
            has = False if above and i == 0 else self._has(c, name)
            if has:
                return (Verdict.UNCLEAR if unknown else Verdict.REBOUND) if i >= line.index(owner) else Verdict.FOUND
            unknown = unknown or has is None
        if unknown or (below and not above and any(self._has(d, name) for d in self._below(cid))):
            return Verdict.UNCLEAR
        return Verdict.BROKEN

    def _through_subclasses(self, cid: str, name: str, owner: str) -> Verdict | None:
        """A mixin uses what a class beside it brings: broken when a subclass that has both no longer finds it."""
        if any(self._has(c, name) for c in self._line(cid)):
            return Verdict.FOUND
        found = [self.lookup(d, name, owner) for d in self._below(cid) if owner in self._line(d)]
        return next((v for v in (Verdict.BROKEN, Verdict.UNCLEAR, Verdict.REBOUND) if v in found), None)

    def closed(self, cid: str) -> bool:
        """Every ancestor of the class is a class of this repository, or one that reads nothing of it, and none reads its
        own attributes by a name the text does not show."""
        said = [s for c in (*self._line(cid), *self._below(cid)) if (s := self._statement(c)) is not None]
        by_value = any(own.reads_any for module, node in said if (own := module.own.get(id(node))) is not None)
        return not by_value and all(self._has(c, "") is not None for c in self._line(cid))


def head_of(head: Index, base: Index, diff: Diff, gone: set[str], go: ReadOfGo | None = None) -> _Head:
    """The new side of a review, read from its snapshots."""
    return _Head(_InMemory(head, base, go), diff, gone)


def _read_later(annotation: ast.expr) -> ast.expr:
    """An annotation is read when the class around it is there as a whole, so its names have no place in the body."""
    read = copy.deepcopy(annotation)
    for name in (n for n in ast.walk(read) if isinstance(n, ast.Name)):
        name.lineno = sys.maxsize
    return read


def _one(things: _Things) -> _Thing | None:
    return next(iter(things)) if len(things) == 1 else None


def _of_each(things: _Things, of: Callable[[_Thing], _Things]) -> _Things:
    return frozenset().union(*(of(t) if t is not None else _NOT_SAID for t in things))


def _given_to(scope: ast.AST, name: str) -> list[tuple[ast.Assign | ast.AnnAssign, ast.expr | None]]:
    """The plain assignments to a variable in the *scope*, each with its value."""
    rows = [
        (n, n.targets if isinstance(n, ast.Assign) else [n.target]) for n in own_nodes(scope) if isinstance(n, (ast.Assign, ast.AnnAssign))
    ]
    return [(n, n.value) for n, targets in rows for t in targets if isinstance(t, ast.Name) and t.id == name]


def _values(module: Module, node: ast.expr, at: Place) -> list[tuple[ast.expr, Place]]:
    """What a variable can hold, and where that is written, when plain assignments say it all; any other expression is itself.
    A constant is left out: it is not what is called."""
    found = module.binding(node.id, at) if isinstance(node, ast.Name) else None
    if not isinstance(node, ast.Name) or found is None or any(found[0]):
        return [(node, at)]
    held: list[ast.expr | None] = []
    for n in own_nodes(found[1].scopes[-1]):
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            held += [n.value for t in targets if isinstance(t, ast.Name) and t.id == node.id]
    if len(held) != len(found[0]):
        return [(node, at)]
    return [(v, found[1]) for v in held if v is not None and not isinstance(v, ast.Constant)]


def _parsed(path: str, source: str, *, lazy: bool = False) -> Module | None:
    try:
        return Module(path, parse_python(source.removeprefix("\ufeff")), lazy=lazy)  # the mark that an editor of Windows puts first
    except (SyntaxError, ValueError, RecursionError):
        return None


def _builtin_class(name: str) -> bool:
    """A builtin class whose objects are never those of a class that extends it: not ``object``, not ``type``."""
    where, _, cls = name.rpartition(".")
    found = getattr(builtins, cls, None) if where == "builtins" else None
    return isinstance(found, type) and found not in (object, type)


def unnoticed(adapter: Queryable, repo: Path, diff: Diff, dropped: dict[str, frozenset[str]], head: _Head | None = None) -> set[str]:
    """The classes of *dropped* (class -> the plain attributes it lost) that nothing can miss: no file of the graph has
    the names any more, and no base from outside the repository could read them."""
    names = {name for lost in dropped.values() for name in lost}
    if not names:
        return set()
    named, head = named_in_code(adapter, repo, diff.head, names), head or head_in_database(adapter, repo, diff)
    return {cid for cid, lost in dropped.items() if lost and not lost & named and head.closed(cid)}
