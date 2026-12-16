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
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph

_DEF_KINDS = frozenset({NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.METHOD, NodeKind.CONSTANT})

# Python definitions: def/class at any indent, module-level assignments.
_PY_DEF = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+([A-Za-z_]\w*)", re.M)
_PY_ASSIGN = re.compile(r"^([A-Za-z_]\w*)[ \t]*(?::[^=\n]*)?=(?!=)", re.M)


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _short(name: str) -> str:
    return name.rsplit(".", 1)[-1]


def python_definition_names(source: str) -> set[str]:
    """Names a Python source defines (functions, classes, methods, module-level names)."""
    names = set(_PY_DEF.findall(source)) | set(_PY_ASSIGN.findall(source))
    return {n for n in names if not _is_dunder(n)}


def graph_definition_names(graph: KnowledgeGraph, files: set[str]) -> dict[str, set[str]]:
    """Definition names per file, read from the graph (the previous build's view)."""
    out: dict[str, set[str]] = {f: set() for f in files}
    for node in graph.iter_nodes():
        if node.file_path in out and node.kind in _DEF_KINDS:
            name = _short(node.name)
            if not _is_dunder(name):
                out[node.file_path].add(name)
    return out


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
        repo_path: Repository root (current sources are read from disk).
        present_files: Changed files that exist now (added or modified, rename targets).
        added_or_gone_files: Files that were added, deleted or renamed (old and new path).
    """
    changed: set[str] = set()
    present = set(present_files)
    for f in set(old_names_by_file) | present:
        old = old_names_by_file.get(f, set())
        new: set[str] = set()
        if f in present and f.endswith(".py"):
            try:
                new = python_definition_names((repo_path / f).read_text(errors="replace"))
            except OSError:
                new = set()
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
