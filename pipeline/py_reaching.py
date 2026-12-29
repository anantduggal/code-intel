"""Which assignments to a name reach a place in a Python function, read from the syntax tree ("reaching definitions")."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Node

_SCOPES = frozenset({"function_definition", "class_definition", "lambda"})
_LOOPS = frozenset({"for_statement", "while_statement"})
_HANDLERS = frozenset({"except_clause", "except_group_clause"})
#: Statements after which the rest of a block does not run (Python reference, 7 "Simple statements").
_LEAVE = frozenset({"return_statement", "raise_statement", "continue_statement", "break_statement"})
#: Expressions whose parts all run, from left to right (Python reference, 6.16 "Evaluation order").
_LEFT_TO_RIGHT = frozenset(
    {
        "call",
        "argument_list",
        "binary_operator",
        "tuple",
        "list",
        "set",
        "dictionary",
        "pair",
        "expression_list",
        "subscript",
        "slice",
        "concatenated_string",
        "string",
        "interpolation",
        "keyword_argument",
        "comparison_operator",
    }
)
#: What gives a name a value, and the field that holds the name.
_BINDS = {
    "assignment": "left",
    "augmented_assignment": "left",
    "for_statement": "left",
    "named_expression": "name",
    "as_pattern": "alias",
}


@dataclass(frozen=True)
class Reach:
    """One way that a name came by its value: the node that bound it, None for what the function was called with. ``ruled_out``: the
    classes that it is no object of, by the conditions that were tested since and found false, each once."""

    binding: Node | None
    ruled_out: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[int, str, tuple[str, ...]]:
        """The same for the same way, whichever place asks."""
        return (self.binding.start_byte, self.binding.type, self.ruled_out) if self.binding is not None else (-1, "", self.ruled_out)


def reaching(
    place: Node,
    name: bytes,
    tested: Callable[[Node], Iterable[str]] = lambda _condition: (),
    *,
    narrow_at: Node | None = None,
    at_module: bool = False,
    statement_index: dict[Node, list[Node]] | None = None,
) -> list[Reach] | None:
    """Every way that ``name`` can have come by the value it has at ``place``; None where the place runs at another time (a lambda).
    ``tested``: the classes that a condition asks the name for. One that asks for none is not kept: a way through a hundred of ``if y:`` would
    carry them all, and be another way at each. With ``narrow_at``, the successful check is recorded as a binding when the
    walk reaches it. A path with an intervening binding ends at that assignment instead."""
    back = _Back(name, tested, narrow_at, statement_index)
    child, around = place, place.parent
    while around is not None and (around.type not in _SCOPES or (around.type != "class_definition" and child != _body(around))):
        if at_module and around.type == "module":
            if not back._run(back._preceding(around, child)):
                back.add(None)
            return [*back.found.values()]
        if back.before(around, child):
            return [*back.found.values()]
        child, around = around, around.parent
    if around is None or around.type != "function_definition":
        return None
    back.add(None)
    return [*back.found.values()]


def _body(node: Node) -> Node | None:
    """What of a ``def`` or ``lambda`` runs at another time: a default (``def f(y=x)``) is read where the ``def`` stands."""
    return node.child_by_field_name("body")


def binds(node: Node, name: bytes) -> bool:
    """Whether this very node (nothing in it) gives ``name`` a value: ``x = 1``, ``x, y = t``, ``for x in``, ``as x``, ``x := 1``."""
    if node.type not in _BINDS or (node.type == "assignment" and node.child_by_field_name("right") is None):
        return False
    todo = [node.child_by_field_name(_BINDS[node.type])]
    while todo:
        target = todo.pop()
        if target is not None and target.type in ("identifier", "attribute") and target.text == name:
            return True
        if target is not None and target.type not in ("identifier", "attribute", "subscript"):
            todo.extend(target.named_children)
    return False


def _statements(block: Node | None) -> list[Node]:
    while block is not None and block.type != "block":
        block = next((c for c in reversed(block.named_children) if c.type == "block"), None)
    return [c for c in block.named_children if c.type != "comment"] if block is not None else []


class _Back:
    """A walk against the order in which the code runs."""

    def __init__(
        self, name: bytes, tested: Callable[[Node], Iterable[str]], narrow_at: Node | None, statement_index: dict[Node, list[Node]] | None
    ) -> None:
        self.name, self.tested, self.narrow_at = name, tested, narrow_at
        self.statement_index = statement_index
        self.head = name.split(b".", 1)[0]
        self.found: dict[tuple[int, str, tuple[str, ...]], Reach] = {}
        self.false: tuple[str, ...] = ()  # the classes of the conditions that were found false on the way

    def binds(self, node: Node) -> bool:
        if self.narrow_at is None and node.type == "augmented_assignment":
            return False
        return binds(node, self.name) or (self.head != self.name and binds(node, self.head))

    def add(self, binding: Node | None) -> None:
        way = Reach(binding, self.false)
        self.found.setdefault(way.key, way)

    def found_false(self, conditions: Iterable[Node]) -> None:
        self.false = (*dict.fromkeys((*self.false, *(cls for condition in conditions for cls in self.tested(condition)))),)

    def every(self, node: Node | None) -> None:
        """Each binding anywhere in ``node`` may have run last."""
        todo = [node]
        while todo:
            if (node := todo.pop()) is None or node.type in _SCOPES:
                continue
            if self.binds(node):
                self.add(node)
            todo.extend(node.named_children)

    def _preceding(self, scope: Node, child: Node) -> list[Node]:
        index = self.statement_index
        if index is None or self.narrow_at is not None:
            statements = scope.named_children
        else:
            if scope not in index:
                # The walker ignores definition bodies. A decorator with a
                # named expression can bind a name when its definition runs.
                index[scope] = [
                    node
                    for node in scope.named_children
                    if node.type not in _SCOPES
                    and (
                        node.type != "decorated_definition"
                        or any(part.type == "decorator" and b":=" in (part.text or b"") for part in node.named_children)
                    )
                ]
            statements = index[scope]
        return [node for node in statements if node.end_byte <= child.start_byte]

    def before(self, around: Node, child: Node) -> bool:
        """What ran in ``around`` before its part ``child``. Whether nothing from before ``around`` reaches it."""
        if around == self.narrow_at:
            guard = around.child_by_field_name("guard") if around.type == "case_clause" else None
            if guard is not None and guard.named_children and self._ran(guard.named_children[-1]):
                return True
            self.add(around)
            return True
        if around.type == "block":
            return self._run(self._preceding(around, child))
        if around.type in _LOOPS:
            if around.type == "for_statement" and child == around.child_by_field_name("body") and self.binds(around):
                self.add(around)
                return True
            if (
                around.type == "while_statement"
                and child == around.child_by_field_name("body")
                and self._ran(around.child_by_field_name("condition"))
            ):
                return True
            if around.type == "while_statement" or child != around.child_by_field_name("right"):
                if self.narrow_at is None or self._can_repeat(around):
                    self.every(around)  # an earlier round can reach this one
        elif around.type == "with_statement":
            return child == around.child_by_field_name("body") and self._entered(around)
        elif around.type == "with_clause":
            return self._items([c for c in around.named_children if c.end_byte <= child.start_byte])
        elif around.type == "try_statement":
            body = around.child_by_field_name("body")
            if child.type == "else_clause":
                return self._block(body)
            for part in around.named_children if child != body else ():
                if part.end_byte <= child.start_byte and (part == body or child.type == "finally_clause"):
                    self.every(part)
        elif around.type == "if_statement":
            tested = [around, *(c for c in around.children_by_field_name("alternative") if c.type == "elif_clause")]
            conditions = [
                c for c in (t.child_by_field_name("condition") for t in tested) if c is not None and c.end_byte <= child.start_byte
            ]
            if child.type in ("elif_clause", "else_clause"):
                self.found_false(conditions)
            return any(self._ran(condition) for condition in reversed(conditions))
        elif around.type == "elif_clause":
            return child == around.child_by_field_name("consequence") and self._ran(around.child_by_field_name("condition"))
        elif around.type == "conditional_expression":  # ``a if c else b``: c runs first
            condition = around.named_children[1] if len(around.named_children) == 3 else None
            return condition is not None and child != condition and self._ran(condition)
        elif around.type == "boolean_operator" or around.type in _LEFT_TO_RIGHT:
            earlier = [c for c in around.named_children if c.end_byte <= child.start_byte]
            return any(self._ran(c) for c in reversed(earlier))
        return False

    @staticmethod
    def _can_repeat(loop: Node) -> bool:
        body = _statements(loop.child_by_field_name("body"))
        if not body or body[-1].type not in ("break_statement", "return_statement", "raise_statement"):
            return True
        todo = body[:-1]
        while todo:
            node = todo.pop()
            if node.type == "continue_statement":
                return True
            if node.type not in _SCOPES:
                todo.extend(node.named_children)
        return False

    def _ran(self, expression: Node | None) -> bool:
        """What an expression that ran whole did: ``(x := a) and b`` surely sets x, ``a and (x := b)`` may."""
        if expression is None or self.head not in (expression.text or b""):
            return False
        while expression.type == "parenthesized_expression" and expression.named_children:
            expression = expression.named_children[0]
        if self.binds(expression):
            self.add(expression)
            return True
        left = expression.child_by_field_name("left") if expression.type == "boolean_operator" else None
        if left is None:
            self.every(expression)
            return False
        self.every(expression.child_by_field_name("right"))
        return self._ran(left)

    def _run(self, statements: list[Node]) -> bool:
        return any(self._over(statement) for statement in reversed(statements))

    def _block(self, block: Node | None) -> bool:
        """The same as ``_over`` for a block, and True for one whose end is never reached. What was found false in it says nothing of the
        runs that did not come through it."""
        false = self.false
        try:
            return self._over_block(block)
        finally:
            self.false = false

    def _over_block(self, block: Node | None) -> bool:
        statements = _statements(block)
        return bool(statements) and (statements[-1].type in _LEAVE or self._run(statements))

    @staticmethod
    def _leaves(block: Node | None) -> bool:
        statements = _statements(block)
        return bool(statements) and statements[-1].type in _LEAVE

    def _over(self, statement: Node) -> bool:
        """What a whole statement did. Whether the name surely has a value from it, so that nothing from before reaches the place."""
        if statement == self.narrow_at:
            self.add(statement)
            return True
        if self.head not in (statement.text or b""):
            return False
        if statement.type == "expression_statement":
            bound = statement.named_children[0] if statement.named_children else None
            while bound is not None and bound.type in ("assignment", "augmented_assignment"):
                if self.binds(bound):
                    self.add(bound)
                    return True
                bound = bound.child_by_field_name("right")
        elif statement.type == "if_statement":
            return self._over_if(statement)
        elif statement.type == "with_statement":
            body = statement.child_by_field_name("body")
            if self._leaves(body):
                return True
            self.every(body)  # ``__exit__`` may swallow an exception (``contextlib.suppress``): then the rest of the body did not run
            return self._entered(statement)
        elif statement.type == "try_statement":
            return self._over_try(statement)
        self.every(statement)
        return False

    def _over_if(self, statement: Node) -> bool:
        parts = [statement, *statement.children_by_field_name("alternative")]
        ends = [self._block(p.child_by_field_name("consequence") or p.child_by_field_name("body")) for p in parts]  # each one is read
        conditions = [c for p in parts if (c := p.child_by_field_name("condition")) is not None]
        if parts[-1].type == "else_clause" and all(ends):
            return True
        if all(ends):
            self.found_false(conditions)
        for condition in conditions[1:]:
            self.every(condition)
        return self._ran(conditions[0])

    def _over_try(self, statement: Node) -> bool:
        body, parts = statement.child_by_field_name("body"), statement.named_children
        if any(p.type == "finally_clause" and self._block(p) for p in parts):
            return True
        handlers = [self._block(p) for p in parts if p.type in _HANDLERS]
        done = any(p.type == "else_clause" and self._block(p) for p in parts) or self._block(body)
        if not all(handlers):
            self.every(body)
        return all(handlers) and done

    def _entered(self, statement: Node) -> bool:
        """``with a as x``."""
        clause = next((c for c in statement.named_children if c.type == "with_clause"), None)
        return self._items(clause.named_children if clause is not None else [])

    def _items(self, items: list[Node]) -> bool:
        for item in reversed(items):
            value = item.child_by_field_name("value")
            if value is not None and value.type == "as_pattern" and self.binds(value):
                self.add(value)
                return True
        return False
