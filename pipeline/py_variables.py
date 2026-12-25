"""Python's variables of a module: what the statements at the top of a file call a value, ``router = APIRouter()``, where the name is no
constant in capitals and no other name for something. Like a field, such a name is there for the question who reads and who sets it
(``ASIDE_KINDS``); who does, the call tracer finds (:mod:`pipeline.call_tracer`)."""

from __future__ import annotations

from collections.abc import Iterator

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.py_declared_types import name_text
from pipeline.py_field_links import one_line, use_of, written_type

#: Whose names are its own.
_SCOPES = frozenset({
    "function_definition", "class_definition", "lambda", "list_comprehension", "set_comprehension", "dictionary_comprehension",
    "generator_expression",
})  # fmt: skip
#: What binds a name, and the part of it that says which.
_BINDS = {"assignment": "left", "for_statement": "left", "named_expression": "name", "as_pattern": "alias"}


def set_at_top(root: SyntaxNode) -> dict[str, SyntaxNode]:
    """Each name that a statement at the top of a file sets to a value, also in an ``if``, a loop or a ``with``, and the statement that does,
    the last of them. Not one that only an import, a def or a class binds."""
    walrus = root.text is not None and b":=" in root.text
    found: dict[str, SyntaxNode] = {}
    todo = [root]
    while todo:
        node = todo.pop()
        if node.type in _BINDS:
            for name in _names_in(node.child_by_field_name(_BINDS[node.type])):
                if use_of(name).writes:
                    found[name_text(name)] = node
        inside = node.named_children if walrus or node.type not in ("assignment", "call") else (node.child_by_field_name("right"),)
        todo += [each for each in reversed(inside) if each is not None and each.type not in _SCOPES and (walrus or _may_hold(each))]
    return found


def _may_hold(node: SyntaxNode) -> bool:
    """Whether a statement can stand in it: a table of a thousand lines is not walked."""
    return node.type in _BINDS or node.type.endswith(("_statement", "_clause", "block", "_item"))


def _names_in(target: SyntaxNode | None) -> Iterator[SyntaxNode]:
    """The names in a target: ``a``, ``a, (b, *c)``; not ``x`` of ``x.a`` or ``x[k]``."""
    if target is not None and target.type == "identifier":
        yield target
    elif target is not None and target.type not in ("attribute", "subscript"):
        for part in target.named_children:
            yield from _names_in(part)


def variable_node(name: str, statement: SyntaxNode, path: str, qualified: str, is_test: bool) -> Node:
    written = written_type(statement) if statement.type == "assignment" else ""
    head, source = statement, one_line(statement)
    if statement.type == "for_statement" and (left := statement.child_by_field_name("left")) is not None:  # not all that the loop does
        head, source = left, f"for {one_line(left)} in {one_line(statement.child_by_field_name('right'))}"
    return Node(
        id=variable_id(path, name), name=name, kind=NodeKind.VARIABLE, file_path=path, start_line=statement.start_point[0] + 1,
        end_line=head.end_point[0] + 1, qualified_name=qualified, is_test=is_test, source=source, metadata={"type": written} if written else None,
    )  # fmt: skip


def variable_id(path: str, name: str) -> str:
    return f"{path}:{name}:{NodeKind.VARIABLE}"
