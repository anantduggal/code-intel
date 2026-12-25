"""Whether a decorator of the project hands on what the function under it gives, read from the decorator's own text.

``@timed def make() -> Cart``: the name ``make`` holds what ``timed`` returns. Where that is ``make`` itself, or an inner def that returns
``make(...)``, a call of it gives a ``Cart``. Where the inner def returns something else, or nobody can tell, what is written on ``make`` says
nothing certain of the call.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from pipeline.py_declared_types import name_text

if TYPE_CHECKING:
    from tree_sitter import Node

_SCOPES = frozenset({"function_definition", "class_definition", "lambda"})
_WRAPS, _UPDATES, _PARTIAL, _CASTS = "functools.wraps", "functools.update_wrapper", "functools.partial", "typing.cast"
Said = Callable[[str], str | None]  # the full name of what a name of the file imports: ``functools.wraps`` for ``wraps``


def hands_on(decorator: Node, said: Said, *, called: bool, bound: bool = False) -> bool:
    """Whether a call of a def under ``decorator`` gives what the def itself gives. ``called``: ``@decorator(...)``, so that what it returns is
    the decorator. One that can be used both ways, ``def d(f=None, *, n=1)``, returns a value of the one kind here and of the other there.
    ``bound``: it is a method, whose first parameter is its own object."""
    names, values = _parameters(decorator)[bound:], list(_values(decorator))
    same = [bool(names) and not _binds(decorator, names[0]) and _is_the_same(value, decorator, names[0], said) for value in values]
    makes = [_is_decorator(value, decorator, said) for value in values]
    return any(makes if called else same) and all(map(any, zip(same, makes, strict=True)))


def _is_decorator(value: Node, factory: Node, said: Said) -> bool:
    """Whether a value that ``factory(...)`` returns is such a decorator."""
    if value.type == "identifier":
        inner = _inner(factory, name_text(value))
        return inner is not None and hands_on(inner, said, called=False)
    if value.type == "lambda":
        names = _parameters(value)
        return len(names) == 1 and _is_the_same(_part(value, "body"), factory, names[0], said)
    if value.type != "call":
        return False
    function, arguments = _part(value, "function"), _arguments(value)
    if said(name_text(function)) == _PARTIAL and arguments:  # ``return partial(d, n=n)`` of ``def d(f=None, *, n=1)``
        return name_text(arguments[0]) == name_text(_part(factory, "name"))
    return False


def _is_the_same(value: Node, around: Node, function: str, said: Said) -> bool:
    """Whether a value in ``around`` is ``function``, or one that gives what a call of it gives."""
    value = _plain(value)
    if value.type == "conditional_expression":
        return all(_is_the_same(part, around, function, said) for part in _branches(value))
    if value.type == "identifier":
        name = name_text(value)
        if name == function:
            return True
        inner = _inner(around, name)
        if inner is not None:
            return _returns_a_call(inner, function, said)
        given = _assigned(around, name)
        return bool(given) and all(name not in _names_in(each) and _is_the_same(each, around, function, said) for each in given)
    if value.type == "lambda":
        return function not in _parameters(value) and _is_a_call(_part(value, "body"), value, function, said)
    if value.type != "call":
        return False
    called, arguments = _part(value, "function"), _arguments(value)
    if called.type == "call" and said(name_text(_part(called, "function"))) == _WRAPS:  # ``wraps(f)(inner)``
        return len(arguments) == 1 and _is_the_same(arguments[0], around, function, said)
    name = said(name_text(called))
    if name in (_UPDATES, _CASTS) and len(arguments) > 1:
        return _is_the_same(arguments[0 if name == _UPDATES else 1], around, function, said)
    inner = _inner(around, name_text(called))
    return inner is not None and [name_text(a) for a in arguments[:1]] == [function] and hands_on(inner, said, called=False)


def _returns_a_call(inner: Node, function: str, said: Said) -> bool:
    """``def inner(*args): return function(*args)``, also with ``await``, through a name, or for each item of a generator."""
    if function in _parameters(inner) or _binds(inner, function):
        return False
    around = inner.parent
    for decorator in around.children if around is not None and around.type == "decorated_definition" else ():
        if decorator.type == "decorator" and said(name_text(_function_of(decorator.named_children[0]))) != _WRAPS:
            return False
    yields = [node for node in _own_nodes(inner) if node.type == "yield"]
    if yields:
        return all(_yields_an_item(each, inner, function, said) for each in yields)
    values = [value for value in _values(inner) if value.type != "none"]
    return bool(values) and all(_is_a_call(value, inner, function, said) for value in values)


def _is_a_call(value: Node, around: Node, function: str, said: Said) -> bool:
    """Whether a value is what ``function(...)`` gave."""
    value = _plain(value)
    if value.type == "await":
        return _is_a_call(value.named_children[0], around, function, said)
    if value.type == "conditional_expression":
        return all(part.type == "none" or _is_a_call(part, around, function, said) for part in _branches(value))
    if value.type == "call":
        if said(name_text(_part(value, "function"))) == _CASTS and len(_arguments(value)) == 2:
            return _is_a_call(_arguments(value)[1], around, function, said)
        return name_text(_part(value, "function")) == function
    if value.type != "identifier" or name_text(value) in _parameters(around):
        return False
    name = name_text(value)
    given = [each for each in _assigned(around, name) if each.type != "none"]
    return bool(given) and all(name not in _names_in(each) and _is_a_call(each, around, function, said) for each in given)


def _yields_an_item(node: Node, around: Node, function: str, said: Said) -> bool:
    """``yield from function(...)``, or ``yield x`` in ``for x in function(...)``."""
    if not node.named_children:
        return False
    value = node.named_children[0]
    if any(c.type == "from" for c in node.children):
        return _is_a_call(value, around, function, said)
    loop = node.parent
    while loop is not None and loop.id != around.id:
        if loop.type == "for_statement" and name_text(_part(loop, "left")) == name_text(value):
            return _is_a_call(_part(loop, "right"), around, function, said)
        loop = loop.parent
    return False


# -- the text ------------------------------------------------------------------------------------------------------------


def _part(node: Node, field: str) -> Node:
    """A part that every node of this kind has: a file that cannot be parsed is not read."""
    part = node.child_by_field_name(field)
    assert part is not None
    return part


def _own_nodes(scope: Node) -> Iterator[Node]:
    """The nodes of a def's body, without those of the defs, classes and lambdas in it."""
    todo = [scope.child_by_field_name("body")]
    while todo:
        node = todo.pop()
        if node is not None and node.type not in _SCOPES:
            yield node
            todo.extend(reversed(node.named_children))


def _values(func: Node) -> Iterator[Node]:
    """What a def returns, each branch of ``a if c else b`` by itself."""
    todo = [node.named_children[0] for node in _own_nodes(func) if node.type == "return_statement" and node.named_children]
    while todo:
        value = _plain(todo.pop())
        if value.type == "conditional_expression":
            todo += _branches(value)
        else:
            yield value


def _inner(func: Node, name: str) -> Node | None:
    """The one def of a name that stands in ``func`` itself, where nothing else gives the name a value."""
    found = []
    for node in _own_nodes(func):
        for each in node.named_children:
            if each.type == "function_definition" and name_text(_part(each, "name")) == name:
                found.append(each)
    return found[0] if len(found) == 1 and len(_assigned(func, name)) == 1 else None


def _assigned(func: Node, name: str) -> list[Node]:
    """The values that ``func`` gives a name, ``func`` itself among them where the text does not show one: a loop, ``with``, a pattern, a
    ``def``, a class, an import."""
    found = []
    for node in _own_nodes(func):
        named = [_part(each, "name") for each in node.named_children if each.type in ("function_definition", "class_definition")]
        if node.type in ("import_statement", "import_from_statement"):
            named = [each.child_by_field_name("alias") or each for each in node.children_by_field_name("name")]
        found += [func for each in named if name_text(each).split(".")[0] == name]
        left = node.child_by_field_name({"named_expression": "name", "as_pattern": "alias"}.get(node.type, "left"))
        if node.type in ("assignment", "augmented_assignment", "for_statement", "named_expression", "as_pattern") and left is not None:
            if left.type == "identifier" and name_text(left) == name and node.type in ("assignment", "named_expression"):
                found.append(node.child_by_field_name("value" if node.type == "named_expression" else "right") or func)
            elif name in _names_in(left):
                found.append(func)
    return found


def _binds(func: Node, name: str) -> bool:
    return bool(_assigned(func, name))


def _names_in(node: Node) -> set[str]:
    found, todo = set(), [node]
    while todo:
        each = todo.pop()
        if each.type == "identifier":
            found.add(name_text(each))
        todo.extend(each.named_children)
    return found


def _parameters(func: Node) -> list[str]:
    """The names of the parameters that are given by their place."""
    names = []
    listed = func.child_by_field_name("parameters")
    for each in listed.named_children if listed is not None else ():
        name = each.child_by_field_name("name") or (each.named_children[0] if each.type == "typed_parameter" else each)
        if name.type == "identifier":
            names.append(name_text(name))
    return names


def _arguments(call: Node) -> list[Node]:
    listed = call.child_by_field_name("arguments")
    return [c for c in listed.named_children if c.type not in ("comment", "keyword_argument")] if listed is not None else []


def _function_of(expr: Node) -> Node:
    return _part(expr, "function") if expr.type == "call" else expr


def _branches(conditional: Node) -> list[Node]:
    """``a`` and ``b`` of ``a if c else b``."""
    return [conditional.named_children[0], conditional.named_children[-1]]


def _plain(value: Node) -> Node:
    while value.type == "parenthesized_expression" and len(value.named_children) == 1:
        value = value.named_children[0]
    return value
