"""Nested functions their enclosing function never uses.

A def inside a def is its own Function node, and pipeline/dead_code.py counts its owner as a user (``_nested_uses``):
a nested def is reached by being returned, passed or registered (``return wrapper``, ``executor.submit(work)``), none
of which is a CALLS edge. That use is real only when the owner reads the name. A nested def is visible only inside its
owner, so its own file settles it: when no line of the owner reads its name, apart from its own body, nothing can.

Per file, while its parse tree is at hand (pipeline/references.py), ``unread_nested`` lists the first lines of those
defs; the File node keeps them as ``unread_nested`` and ``_nested_uses`` gives them no owner use.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping

from tree_sitter import Node as SyntaxNode

#: Calls that read a function's local names by string: when one appears in the enclosing function, keep its defs.
_DYNAMIC_SCOPE = ("locals", "vars", "eval", "exec")


def unread_nested(root: SyntaxNode, uses: Mapping[str, list[int]]) -> list[int]:
    """The first lines of the undecorated defs in a function body whose name no line of that function reads, apart
    from their own body. *uses*: every line of each bare-name read (pipeline/references.py's ``import_uses``).

    Kept, as a use the owner may make: a def under a decorator (it may register it), a name declared ``global`` or
    ``nonlocal``, and every def of an owner that calls ``locals()``, ``vars()``, ``eval`` or ``exec``.
    """
    lines = []
    for fn in _functions(root):
        if any(_read_in(uses, call, fn) for call in _DYNAMIC_SCOPE):
            continue
        rebound = _declared(fn, ("global_statement", "nonlocal_statement"))
        for inner in _local_defs(fn):
            name = _text(inner.child_by_field_name("name"))
            if name not in rebound and not _read_in(uses, name, fn, outside=inner):
                lines.append(inner.start_point[0] + 1)
    return sorted(lines)


def _functions(parent: SyntaxNode) -> Iterator[SyntaxNode]:
    """Every function definition under *parent*, in class bodies and other functions too."""
    for child in parent.children:
        node = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
        if node is None or node.type not in ("function_definition", "class_definition"):
            yield from _functions(child)
            continue
        if node.type == "function_definition":
            yield node
        if (body := node.child_by_field_name("body")) is not None:
            yield from _functions(body)


def _local_defs(fn: SyntaxNode) -> Iterator[SyntaxNode]:
    """The undecorated defs bound in *fn*'s own scope: in its body or a block of it, not in a nested def or class."""
    body = fn.child_by_field_name("body")
    stack = list(body.children) if body is not None else []
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            yield node
        elif node.type not in ("class_definition", "decorated_definition", "lambda"):
            stack.extend(node.children)


def _declared(scope: SyntaxNode, statements: tuple[str, ...]) -> set[str]:
    """Names declared by the *statements* (``global_statement`` / ``nonlocal_statement``) anywhere under *scope*."""
    out: set[str] = set()
    stack = [scope]
    while stack:
        node = stack.pop()
        if node.type in statements:
            out.update(_text(c) for c in node.named_children if c.type == "identifier")
        stack.extend(node.children)
    return out


def _read_in(uses: Mapping[str, list[int]], name: str, scope: SyntaxNode, outside: SyntaxNode | None = None) -> bool:
    """Whether *name* is read on a line of *scope*, not counting the lines of *outside* (a def's own body)."""
    first, last = scope.start_point[0] + 1, scope.end_point[0] + 1
    skip = (outside.start_point[0] + 1, outside.end_point[0] + 1) if outside is not None else (0, -1)
    return any(first <= ln <= last and not skip[0] <= ln <= skip[1] for ln in uses.get(name, ()))


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""
