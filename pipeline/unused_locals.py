"""Unused definitions the graph has no node for: functions nested in a function, and private module constants.

The parser makes no node for a ``def`` inside a function body, nor for a module constant whose name starts with an
underscore (``_RETRIES = 3``: pipeline/parser.py takes ``^[A-Z]`` names only), so the call graph cannot call either
of them dead. One file settles the scope of both, so the check is exact:

- a nested function is visible only inside the function that defines it. It is unused when nothing in that function
  reads its name (no call, no reference, no ``return``), apart from its own body.
- a private module constant is read in its own file, or by a module that imports it from there (``from m import
  _X``, or ``m._X``).

Two passes, like pipeline/unused_imports.py. Per file, while its parse tree is at hand (pipeline/references.py),
``unread_locals`` lists the candidates. Over the repository (dead-code step 9c), ``mark_dead_locals`` drops each
private constant another module still uses and records the rest on the File node as ``dead_locals``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Set
from typing import Any, NamedTuple

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.unused_imports import _module_uses, _ModuleUses

NESTED = "nested"  # a def inside a function body
CONSTANT = "constant"  # a module-level ``_UPPER = ...``

#: Private constant names: the parser's constant pattern (``^[A-Z][A-Z0-9_]+$``) behind one underscore.
_PRIVATE_CONSTANT = re.compile(r"^_[A-Z][A-Z0-9_]+$")
#: Calls that read a function's local names by string: when one appears in the enclosing function, keep its defs.
_DYNAMIC_SCOPE = ("locals", "vars", "eval", "exec")
_EVIDENCE = {
    NESTED: "`{name}` is never read in `{scope}`, the only place it is visible",
    CONSTANT: "`{name}` is never read in this file, and no module imports it from here",
}


class UnreadLocal(NamedTuple):
    """A candidate, stored as a list in ``metadata["unread_locals"]``; the ones the repository-wide check keeps go to
    ``metadata["dead_locals"]``."""

    kind: str  # NESTED or CONSTANT
    qualname: str  # ``outer.<locals>.helper`` or ``_RETRIES``
    line: int
    end_line: int
    evidence: str


# ---------------------------------------------------------------------------------------------- per file


def unread_locals(root: Any, uses: Mapping[str, list[int]], reads: Mapping[str, list[int]]) -> list[UnreadLocal]:
    """The nested functions and private module constants of one file that its own code never reads.

    *uses*: every line of each bare-name read (pipeline/references.py's ``import_uses``); *reads*: the file's
    ``name_reads``, which add attribute names and getattr strings, a few lines each.
    """
    return [*_unread_constants(root, uses.keys() | reads.keys()), *_unread_nested(root, uses)]


def _unread_constants(root: Any, read: Set[str]) -> Iterator[UnreadLocal]:
    """Module-level ``_UPPER = ...`` assignments whose name no line of the file reads. A ``global`` declaration of
    the name keeps it: a function rebinds it."""
    declared_global = _declared(root, ("global_statement",))
    seen: set[str] = set()
    for stmt in root.named_children:
        target = _assigned_name(stmt)
        if target is None or target in seen or not _PRIVATE_CONSTANT.match(target):
            continue
        seen.add(target)
        if target not in read and target not in declared_global:
            evidence = _EVIDENCE[CONSTANT].format(name=target)
            yield UnreadLocal(CONSTANT, target, stmt.start_point[0] + 1, stmt.end_point[0] + 1, evidence)


def _assigned_name(stmt: Any) -> str | None:
    """``X`` for a statement ``X = ...`` or ``X: T = ...``; None for anything else."""
    if stmt.type != "expression_statement" or not stmt.named_children:
        return None
    assignment = stmt.named_children[0]
    left = assignment.child_by_field_name("left") if assignment.type == "assignment" else None
    if left is None or left.type != "identifier" or assignment.child_by_field_name("right") is None:
        return None
    return _text(left)


def _unread_nested(root: Any, lines_by_name: Mapping[str, list[int]]) -> Iterator[UnreadLocal]:
    """Undecorated defs in a function body whose name no line of that function reads, apart from their own body."""
    for fn, scope in _functions(root, ""):
        if any(_read_in(lines_by_name, call, fn) for call in _DYNAMIC_SCOPE):
            continue
        rebound = _declared(fn, ("global_statement", "nonlocal_statement"))
        for inner in _local_defs(fn):
            name = _text(inner.child_by_field_name("name"))
            if name in rebound or _read_in(lines_by_name, name, fn, outside=inner):
                continue
            evidence = _EVIDENCE[NESTED].format(name=name, scope=scope)
            yield UnreadLocal(NESTED, f"{scope}.<locals>.{name}", inner.start_point[0] + 1, inner.end_point[0] + 1, evidence)


def _functions(parent: Any, prefix: str) -> Iterator[tuple[Any, str]]:
    """Every function definition under *parent* with its qualified name (``Cls.meth``, ``outer.<locals>.inner``)."""
    for child in parent.children:
        node = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if node is None or node.type not in ("function_definition", "class_definition"):
            yield from _functions(child, prefix)
            continue
        qual = f"{prefix}{_text(node.child_by_field_name('name'))}"
        body = node.child_by_field_name("body")
        if node.type == "function_definition":
            yield node, qual
        if body is not None:
            yield from _functions(body, f"{qual}.<locals>." if node.type == "function_definition" else f"{qual}.")


def _local_defs(fn: Any) -> Iterator[Any]:
    """The undecorated defs bound in *fn*'s own scope: in its body or a block of it, not in a nested def or class."""
    body = fn.child_by_field_name("body")
    stack = list(body.children) if body is not None else []
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            yield node
        elif node.type not in ("class_definition", "decorated_definition", "lambda"):
            stack.extend(node.children)


def _declared(scope: Any, statements: tuple[str, ...]) -> set[str]:
    """Names declared by the *statements* (``global_statement`` / ``nonlocal_statement``) anywhere under *scope*."""
    out: set[str] = set()
    stack = [scope]
    while stack:
        node = stack.pop()
        if node.type in statements:
            out.update(_text(c) for c in node.named_children if c.type == "identifier")
        stack.extend(node.children)
    return out


def _read_in(lines_by_name: Mapping[str, list[int]], name: str, scope: Any, outside: Any = None) -> bool:
    """Whether *name* is read on a line of *scope*, not counting the lines of *outside* (a def's own body)."""
    first, last = scope.start_point[0] + 1, scope.end_point[0] + 1
    skip = (outside.start_point[0] + 1, outside.end_point[0] + 1) if outside is not None else (0, -1)
    return any(first <= ln <= last and not skip[0] <= ln <= skip[1] for ln in lines_by_name.get(name, ()))


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


# ---------------------------------------------------------------------------------------------- repository


def mark_dead_locals(graph: KnowledgeGraph) -> int:
    """Record each Python file's unused nested functions and private constants as ``metadata["dead_locals"]``
    (UnreadLocal rows); returns how many.

    A nested function is decided by its file alone. A private constant is still used when another module imports
    it from this one or reads it as an attribute of this module: the re-export check of unused imports.
    """
    files = _python_files(graph)
    unread = _unread_by_file(files)
    uses: Mapping[str, _ModuleUses] = _module_uses(files) if unread else {}
    dead = 0
    for fp, rows in unread.items():
        found = [r for r in rows if not _used_elsewhere(r, uses.get(fp), files)]
        if found:
            files[fp].metadata = {**(files[fp].metadata or {}), "dead_locals": [list(r) for r in found]}
            dead += len(found)
    return dead


def _python_files(graph: KnowledgeGraph) -> dict[str, Node]:
    """Python File nodes by path."""
    return {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith(".py")}


def _used_elsewhere(row: UnreadLocal, module_uses: _ModuleUses | None, files: Mapping[str, Node]) -> bool:
    """Whether another module uses *row*: only a constant can be, through an import of its module."""
    return row.kind == CONSTANT and module_uses is not None and module_uses.keeps(row.qualname, files)


def _unread_by_file(files: Mapping[str, Node]) -> dict[str, list[UnreadLocal]]:
    """Each file's candidates, with any earlier run's ``dead_locals`` cleared."""
    out: dict[str, list[UnreadLocal]] = {}
    for fp, node in files.items():
        meta = node.metadata or {}
        meta.pop("dead_locals", None)
        if rows := meta.get("unread_locals"):
            out[fp] = [UnreadLocal(*row) for row in rows]
    return out


def dead_locals_of(node: Node) -> list[UnreadLocal]:
    """A File node's recorded unused nested functions and private constants."""
    return [UnreadLocal(*row) for row in (node.metadata or {}).get("dead_locals") or []]
