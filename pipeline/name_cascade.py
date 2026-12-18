"""Name-keyed cascade for incremental builds.

The edge-keyed cascade re-resolves files that had edges INTO a changed file.
It cannot see files whose resolution should change although they had no such
edge:

- a file importing a module that did not exist before (the import was
  unresolved, so there was no edge);
- a file whose fuzzy (name-only) call becomes ambiguous because a second
  definition of that name appeared elsewhere (the edge points at the OLD
  definition's file, which did not change).

Both are keyed by a NAME whose set of definitions changed. This module finds
those names (definitions added or removed in the changed files, plus module
names of added or removed files) and the unchanged files that mention any of
them. Mentioning is a textual superset (comments and strings count), which is
safe: an extra cascade file costs time, a missing one costs correctness.

Only a module-scope definition can bind such a name: an import binds a module,
a function, a class or a constant, and a name-only call reaches only a
module-level function or class (pipeline/call_tracer.py, tier 4). A method is
reached through its class: a subclass (an INHERITS edge into the changed file),
an importer of the class (an IMPORTS edge), or a typed receiver (the type-source
cascade). Those files are in the edge-keyed cascade already, so methods, nested
definitions and class attributes change no name here. Counting them re-did every
file that mentions a common method name (``get``, ``update``) on each edit that
adds or removes one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from code_intel.constants import BUILTIN_BLOCKLIST, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.parser import extract_file_symbols

_DEF_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.CONSTANT})  # what an import or a bare call binds


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _module_scope(node: Node) -> bool:
    """A definition at module scope: not a method, not a class attribute (``Cart.TAX``), not nested in a def."""
    return "." not in node.name and not (node.metadata or {}).get("nested_in")


def _definition_names(nodes: Iterable[Node]) -> set[str]:
    """The non-dunder names of the module-scope definitions among ``nodes``: what an import or a name-only call
    binds to."""
    return {n.name for n in nodes if n.kind in _DEF_KINDS and _module_scope(n) and not _is_dunder(n.name)}


def parsed_definition_names(repo_path: Path, file_path: str) -> set[str]:
    """Names a build would extract from the Python file as it is now: the parser's own view, the one the graph holds.

    Like is compared with like, so a file whose definitions did not change has no changed names. A regex over the
    source used to stand in here. It also saw module-level assignments (``console = Console()``) and ``def`` lines in
    docstrings, none of which is a node, so editing such a file re-did every file that mentions those names (59 of
    rich's 190 one-file edits; the files re-done beyond the edited one, summed over them all, 689 -> 4,091).
    """
    extracted = extract_file_symbols(repo_path, file_path)
    return _definition_names(extracted[0]) if extracted is not None else set()


def graph_definition_names(graph: KnowledgeGraph, files: set[str]) -> dict[str, set[str]]:
    """Definition names per file, read from the graph (the previous build's view)."""
    by_file: dict[str, list[Node]] = {f: [] for f in files}
    for node in graph.iter_nodes():
        if node.file_path in by_file:
            by_file[node.file_path].append(node)
    return {f: _definition_names(nodes) for f, nodes in by_file.items()}


def module_names(path: str) -> set[str]:
    """Names an import of this file can use: the module stem, or the package for __init__.py."""
    p = Path(path)
    if p.suffix != ".py":
        return set()
    if p.stem == "__init__":
        return {p.parent.name} if p.parent.name else set()
    return {p.stem}


@dataclass(frozen=True)
class ChangedNames:
    """The names a change can rebind elsewhere, by how another file can reach them."""

    definitions: frozenset[str] = frozenset()  # module-scope defs added or removed: an import or a bare name binds them
    modules: frozenset[str] = frozenset()  # module stems of added or removed files: any whole-word mention

    def __bool__(self) -> bool:
        return bool(self.definitions or self.modules)

    def __len__(self) -> int:
        return len(self.definitions | self.modules)


def changed_definition_names(
    old_names_by_file: dict[str, set[str]],
    repo_path: Path,
    present_files: Iterable[str],
    added_or_gone_files: Iterable[str],
) -> ChangedNames:
    """Names whose definition set changed between the previous build and the working tree.

    Args:
        old_names_by_file: Definition names per changed file in the previous build.
        repo_path: Repository root (current sources are read from disk and parsed as a build parses them).
        present_files: Changed files that exist now (added or modified, rename targets).
        added_or_gone_files: Files that were added, deleted or renamed (old and new path).
    """
    changed: set[str] = set()
    present = set(present_files)
    for f in set(old_names_by_file) | present:
        old = old_names_by_file.get(f, set())
        new = parsed_definition_names(repo_path, f) if f in present and f.endswith(".py") else set()
        changed |= old ^ new
    modules = {m for f in added_or_gone_files for m in module_names(f)}
    return ChangedNames(frozenset(changed), frozenset(modules))


def _alternation(names: Iterable[str]) -> str:
    return "|".join(re.escape(n) for n in sorted(names))


#: An import statement, as text: at a line start (after indentation) or after ``;`` or ``:`` (``if T: import x``),
#: ``from m import`` with a parenthesised list (a comment inside it is skipped whole, ``)`` and all) or a line
#: (backslash continuations kept), or ``import`` and its line.
#: A superset is safe (comments that read like imports match too); a statement it missed would not be.
_IMPORT_STATEMENT = re.compile(
    r"(?:^|[;:])[ \t]*(?:from[ \t]+[.\w]+[ \t]+import[ \t]*(?:\((?:#[^\n]*|[^)#])*\)|(?:[^\n\\]|\\\n)*)|import[ \t]+(?:[^\n\\;]|\\\n)*)",
    re.MULTILINE,
)


def _matcher(names: ChangedNames) -> Callable[[str], bool] | None:
    """Whether a file's text may resolve differently after the change.

    A module stem counts anywhere, as a whole identifier. A definition name counts only where another file can bind
    it: an import statement (``from m import name``, ``import a.name``) or, for a name the call tracer may match by name
    alone (tier 4: not on its builtin blocklist), a bare call or decorator (``name(...)``, ``@name``). Heritage and
    types resolve a bare name only through the file itself or its imports (pipeline/type_names.TypeNames.resolve);
    ``x.name`` is a typed receiver or a member of an imported module, which the edge and type-source cascades cover.
    A local variable, a parameter, a comment or a string that only reads like the name binds nothing.
    """
    defs = names.definitions - names.modules
    stems = re.compile(r"\b(?:" + _alternation(names.modules) + r")\b") if names.modules else None
    in_import = re.compile(r"\b(?:" + _alternation(defs) + r")\b") if defs else None
    callable_ = sorted(defs - BUILTIN_BLOCKLIST)
    called = (
        re.compile(r"(?<![.\w])(?:" + _alternation(callable_) + r")\s*\(|@[ \t]*(?:" + _alternation(callable_) + r")\b")
        if callable_
        else None
    )
    if stems is None and in_import is None:
        return None

    def matches(text: str) -> bool:
        if stems is not None and stems.search(text):
            return True
        if called is not None and called.search(text):
            return True
        return in_import is not None and any(in_import.search(m.group(0)) for m in _IMPORT_STATEMENT.finditer(text))

    return matches


def files_mentioning(repo_path: Path, names: ChangedNames, candidates: Iterable[str]) -> set[str]:
    """Candidate files that may resolve differently after the change (:func:`_matcher`): one read of each."""
    matches = _matcher(names)
    if matches is None:
        return set()
    hits: set[str] = set()
    for f in candidates:
        try:
            text = (repo_path / f).read_text(errors="replace")
        except OSError:
            continue
        if matches(text):
            hits.add(f)
    return hits
