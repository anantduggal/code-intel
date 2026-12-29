"""In which code a check says of what class a value is: ``if (c instanceof Box) c.open()``, and ``c.open()`` behind
``if (!(c instanceof Box)) return``. As TypeScript reads it: https://www.typescriptlang.org/docs/handbook/2/narrowing.html."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import NamedTuple

from tree_sitter import Node

from pipeline.ts_flow import Marks
from pipeline.ts_scopes import FUNCTIONS

_NAMES = frozenset({"identifier", "shorthand_property_identifier"})
_BLOCKS = frozenset({"statement_block", "program", "switch_case", "switch_default"})
_LOOPS = frozenset({"while_statement", "do_statement", "for_statement"})
REPEATS = frozenset({"for_in_statement"}) | _LOOPS
_MOST_ALIASES = 5  # ``const isBox = c instanceof Box; const ok = isBox && open``: TypeScript follows as many


class Check(NamedTuple):
    """What ``c instanceof Box`` says in a part of the code."""

    holds: bool  # whether *value* is one there, or is none
    cls: Node
    value: Node
    until: int  # where the whole condition ends
    start: int
    end: int
    passed: tuple[int, int] = (0, 0)  # behind an ``if``: its branch that goes on, which the code has passed then
    kept: bool = False  # by a constant, ``const isBox = c instanceof Box``: asked in another place than the condition stands in
    narrows: bool = True  # a mutable alias or a parenthesized assertion cannot narrow the receiver


def path_of(expr: Node | None) -> tuple[str, ...] | None:
    """``("this", "item", "box")`` for ``this.item!.box``; None for what is not a name with members."""
    members: list[Node] = []
    while expr is not None and expr.type not in _NAMES and expr.type != "this":
        if expr.type == "member_expression":
            members.append(expr)
            expr = expr.child_by_field_name("object")
        elif expr.type in ("parenthesized_expression", "non_null_expression") and expr.named_children:
            expr = expr.named_children[0]
        else:
            return None
    return (_text(expr), *(_text(member.child_by_field_name("property")) for member in reversed(members))) if expr is not None else None


def checks_of(found: list[Node], marks: Marks) -> dict[tuple[str, ...], list[Check]]:
    """Each value that a file checks -> where which check holds, the outer ones first. *found*: every ``instanceof`` of the file."""
    out: dict[tuple[str, ...], list[Check]] = {}
    for node in sorted(found, key=lambda node: node.start_byte):
        value, cls = node.child_by_field_name("left"), node.child_by_field_name("right")
        path = path_of(value)
        if path is not None and value is not None and cls is not None:
            out.setdefault(path, []).extend(check_regions(node, value, cls, marks))
    return out


def check_regions(
    node: Node,
    value: Node,
    test: Node,
    marks: Marks,
    *,
    assertion: bool = False,
    include_rejected: bool = False,
    same_binding: Callable[[Node, Node], bool] | None = None,
) -> Iterator[Check]:
    """Where this check applies, including after a standalone assertion or an early exit."""
    if assertion:
        statement = node.parent
        if include_rejected:
            while statement is not None and statement.type == "parenthesized_expression":
                statement = statement.parent
        block = statement.parent if statement is not None else None
        if statement is not None and statement.type == "expression_statement" and block is not None and block.type in _BLOCKS:
            yield Check(True, test, value, statement.end_byte, statement.end_byte, block.end_byte, narrows=statement == node.parent)
        return
    ends = _condition_end(node)
    for region in _regions(node, {True: True, False: False}, marks, 0, same_binding, include_rejected):
        yield Check(region.holds, test, value, region.until, region.start, region.end, region.passed, region.until > ends, region.narrows)


class _Region(NamedTuple):
    """A part of the code in which a check says something: see `Check`."""

    holds: bool
    until: int
    start: int
    end: int
    passed: tuple[int, int] = (0, 0)
    narrows: bool = True


def _condition_end(node: Node) -> int:
    """Where the statement ends that a check is written in: a constant that keeps it is asked behind it."""
    while node.parent is not None and node.type != "variable_declarator" and node.parent.type not in _BLOCKS:
        node = node.parent
    return node.end_byte


def _regions(
    node: Node,
    says: dict[bool, bool],
    marks: Marks,
    aliases: int,
    same_binding: Callable[[Node, Node], bool] | None,
    include_rejected: bool,
) -> Iterator[_Region]:
    """*says*: for ``True`` and ``False``, where it tells anything, whether the value is one when *node* gives that."""
    while says and (around := node.parent) is not None:
        t = around.type
        if t == "parenthesized_expression" or (
            t == "expression_statement" and around.parent is not None and around.parent.type == "for_statement"
        ):
            pass
        elif t == "unary_expression" and _operator(around) == "!":
            says = {not given: holds for given, holds in says.items()}
        elif t == "binary_expression" and (operator := _operator(around)) in ("&&", "||"):
            given = operator == "&&"  # what the left side gives where the right one runs, and both when the whole gives it
            says = {given: says[given]} if given in says else {}
            right = around.child_by_field_name("right")
            if says and right is not None and right != node:
                yield _Region(says[given], node.end_byte, right.start_byte, right.end_byte)
        elif t == "variable_declarator" and around.child_by_field_name("value") == node and (_is_const(around) or include_rejected):
            constant = _is_const(around)
            name = around.child_by_field_name("name")
            if aliases < _MOST_ALIASES and name is not None and name.type == "identifier":
                for place in marks.places(_text(name), _block_around(around)):
                    if place.start_byte > node.end_byte and (same_binding is None or same_binding(name, place)):
                        for region in _regions(place, says, marks, aliases + 1, same_binding, include_rejected):
                            yield region if constant else region._replace(narrows=False)
            return
        else:
            yield from _of_statement(node, around, says, marks)
            return
        node = around


def _of_statement(node: Node, around: Node, says: dict[bool, bool], marks: Marks) -> Iterator[_Region]:
    """The same for the statement or ``a ? b : c`` whose condition *node* is."""

    def where(given: bool, part: Node | None) -> Iterator[_Region]:
        if part is not None and given in says:
            yield _Region(says[given], node.end_byte, part.start_byte, part.end_byte)

    def behind(given: bool, passed: Node | None = None) -> Iterator[_Region]:
        if given in says and around.parent is not None and around.parent.type in _BLOCKS:
            through = (passed.start_byte, passed.end_byte) if passed is not None else (0, 0)
            yield _Region(says[given], node.end_byte, around.end_byte, around.parent.end_byte, through)

    t = around.type
    if t == "switch_case":  # ``switch (true) { case c instanceof Box: ... }``
        if around.child_by_field_name("value") == node and _is_of_true(around) and not _comes_from_before(around, marks):
            if True in says:
                yield _Region(says[True], node.end_byte, node.end_byte, around.end_byte)
        return
    if around.child_by_field_name("condition") != node:
        return
    if t in ("if_statement", "ternary_expression"):
        then, other = around.child_by_field_name("consequence"), around.child_by_field_name("alternative")
        yield from where(True, then)
        yield from where(False, other)
        if t == "if_statement" and not _goes_on(then, marks):
            yield from behind(False, other)
        elif t == "if_statement" and other is not None and not _goes_on(other, marks):
            yield from behind(True, then)
    elif t in _LOOPS:
        body = around.child_by_field_name("body")
        if t != "do_statement":
            yield from where(True, body)
            yield from where(True, around.child_by_field_name("increment"))
        if not any(how == "break" for how, _ in marks.outcomes(body)):
            yield from behind(False)


class Use:
    """A place that reads the words that checks ask about, and what stands around it. *written*: whether code between two places gives the
    value anew; *changes*: whether a name can be given anew after a place, also by a function that runs later; *binds*: whether a node
    gives the first of the words another meaning."""

    def __init__(
        self, node: Node, written: Callable[[int, int], bool], changes: Callable[[Node], bool], binds: Callable[[Node], bool]
    ) -> None:
        self.at, self.written, self.changes = node.start_byte, written, changes
        # The nearest one of each kind is enough: a check that reaches over any of them reaches over that one, too.
        self.bound: Node | None = None
        self.function: Node | None = None
        self.loop: Node | None = None  # that gives the value anew
        around = node.parent
        while around is not None and self.bound is None:
            self.bound = around if binds(around) else None
            if self.function is None and around.type in FUNCTIONS:
                self.function = around
            if self.loop is None and around.type in REPEATS and written(around.start_byte, around.end_byte):
                self.loop = around
            around = around.parent

    def sees(self, check: Check) -> bool:
        """Whether a check still says here what it has found."""
        if not check.start <= self.at < check.end or self.written(check.value.end_byte, check.until) or self.written(*check.passed):
            return False
        if check.kept and (self.changes(check.value) or _is_apart(self.bound, check.value)):
            return False  # as in TypeScript: ``while (more()) { if (isBox) c.open(); c = next() }``, and where ``c`` is another name
        if _is_in(self.bound, check) or _is_in(self.loop, check) or self.written(check.start, self.at):
            return False
        path = path_of(check.value) if _is_in(self.function, check) else None
        # what runs later finds the same only behind a name that nothing gives anew
        return path is None or (len(path) == 1 and path != ("this",) and not self.changes(check.value))


def _is_apart(node: Node | None, value: Node) -> bool:
    return node is not None and not node.start_byte <= value.start_byte < node.end_byte


def _is_in(node: Node | None, check: Check) -> bool:
    return node is not None and node.start_byte >= check.start and node.end_byte <= check.end


def _goes_on(node: Node | None, marks: Marks) -> bool:
    return ("on", "") in marks.outcomes(node)


def _is_const(declarator: Node) -> bool:
    return declarator.parent is not None and any(c.type == "const" for c in declarator.parent.children)


def _block_around(node: Node) -> Node:
    while node.parent is not None and node.type not in _BLOCKS:
        node = node.parent
    return node


def _is_of_true(case: Node) -> bool:
    switch = case.parent.parent if case.parent is not None else None
    value = switch.child_by_field_name("value") if switch is not None else None
    return value is not None and _text(value).strip("() ") == "true"


def _comes_from_before(case: Node, marks: Marks) -> bool:
    """Whether a ``case`` may be come to from the one before it, which does not end."""
    before = case.prev_named_sibling
    while before is not None and before.type == "comment":
        before = before.prev_named_sibling
    return before is not None and all(("on", "") in marks.outcomes(part) for part in before.named_children)


def _operator(node: Node) -> str:
    return _text(node.child_by_field_name("operator"))


def _text(node: Node | None) -> str:
    return (node.text or b"").decode("utf-8", errors="replace") if node is not None else ""
