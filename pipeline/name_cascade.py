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
from collections.abc import Iterable
from pathlib import Path

from code_intel.constants import NodeKind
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


def changed_definition_names(
    old_names_by_file: dict[str, set[str]],
    repo_path: Path,
    present_files: Iterable[str],
    added_or_gone_files: Iterable[str],
) -> set[str]:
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
    for f in added_or_gone_files:
        changed |= module_names(f)
    return changed


def files_mentioning(repo_path: Path, names: set[str], candidates: Iterable[str]) -> set[str]:
    """Candidate files whose text contains any of ``names`` as a whole identifier."""
    if not names:
        return set()
    pattern = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in sorted(names)) + r")\b")
    hits: set[str] = set()
    for f in candidates:
        try:
            text = (repo_path / f).read_text(errors="replace")
        except OSError:
            continue
        if pattern.search(text):
            hits.add(f)
    return hits
