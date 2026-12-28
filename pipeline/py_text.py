"""Receivers of the implicit protocol calls made by Python text expressions."""

from __future__ import annotations

import _string  # pyright: ignore[reportMissingImports]  # The built-in that string.Formatter uses to split a field.
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from string import Formatter

from tree_sitter import Node

from pipeline.frameworks import pyast
from pipeline.py_reaching import reaching

TEXT_NODES = frozenset({"call", "interpolation", "format_expression", "binary_operator"})
_STR = ("__str__", "__repr__")
_REPR = ("__repr__",)
_CONVERSIONS = {"s": _STR, "r": _REPR, "a": _REPR}
_BUILTINS = {"str": _STR, "repr": _REPR, "ascii": _REPR, "format": ("__format__",), "print": _STR}
_PERCENT = re.compile(r"%(?:\(([^()]*)\))?[-+#0 ]*(\*|\d+)?(?:\.(\*|\d*))?[hlL]?([diouxXeEfFgGcrsa%])")
_PERCENT_NUMBERS = {
    **dict.fromkeys("diu", ("__int__", "__index__")),
    **dict.fromkeys("oxXc", ("__index__",)),
    **dict.fromkeys("eEfFgG", ("__float__", "__index__")),
}


@dataclass(frozen=True)
class TextUse:
    value: Node
    methods: tuple[str, ...]
    steps: tuple[tuple[str, str], ...] = ()


def text_uses(node: Node, builtin: Callable[[str], bool]) -> Iterator[TextUse]:
    """Read the conversion and its receiver; ordinary calls in the expression are still visited separately."""
    if node.type in ("interpolation", "format_expression"):
        value = node.child_by_field_name("expression")
        if value is None:
            return
        conversion = node.child_by_field_name("type_conversion")
        spec = node.child_by_field_name("format_specifier")
        if conversion is not None:
            methods = _CONVERSIONS.get(pyast.txt(conversion).removeprefix("!"))
        elif spec is None and any(child.type == "=" for child in node.children):
            methods = _REPR
        else:
            methods = _format(spec is None or pyast.txt(spec) == ":")
        if methods:
            yield TextUse(value, methods)
    elif node.type == "binary_operator":
        if pyast.txt(node.child_by_field_name("operator")) == "%":
            yield from _percent(node.child_by_field_name("left"), node.child_by_field_name("right"))
    elif node.type == "call":
        yield from _call(node, builtin)


def _format(empty_spec: bool) -> tuple[str, ...]:
    return ("__format__", *_STR) if empty_spec else ("__format__",)


def _call(node: Node, builtin: Callable[[str], bool]) -> Iterator[TextUse]:
    target = node.child_by_field_name("function")
    if target is None:
        return
    if target.type == "identifier":
        name = pyast.txt(target)
        if name not in _BUILTINS or not builtin(name):
            return
        call = pyast.as_call(node)
        if call is None:
            return
        if name == "print":
            for value in _print_values(node):
                yield TextUse(value, _STR)
        elif not call.kwargs and _plain_args(node):
            if name == "format" and len(call.args) in (1, 2):
                empty_spec = len(call.args) == 1 or pyast.string_value(call.args[1]) == ""
                yield TextUse(call.args[0], _format(empty_spec))
            elif len(call.args) == 1 and name != "format":
                yield TextUse(call.args[0], _BUILTINS[name])
        return
    if target.type != "attribute":
        return
    name = pyast.txt(target.child_by_field_name("attribute"))
    if name not in ("format", "format_map", "join"):
        return
    template = target.child_by_field_name("object")
    text = _local_text(template)
    call = pyast.as_call(node)
    if text is None or call is None or not _plain_args(node):
        return
    if name == "join":
        if len(call.args) == 1:
            yield from _joined_map(call.args[0], builtin)
    elif name == "format_map" and len(call.args) == 1 and not call.kwargs:
        yield from _formatted(text, [], _mapping(call.args[0]), mapping=call.args[0])
    elif name == "format":
        yield from _formatted(text, call.args, call.kwargs)


def _local_text(node: Node | None, seen: frozenset[Node] = frozenset()) -> str | None:
    """A string literal, or the same literal on every path that reaches a local name."""
    literal = pyast.string_value(node)
    if literal is not None or node is None or node.type != "identifier" or node in seen:
        return literal
    paths = reaching(node, pyast.txt(node).encode())
    values = set()
    for path in paths or ():
        binding = path.binding
        if binding is None or binding.type != "assignment":
            return None
        values.add(_local_text(binding.child_by_field_name("right"), seen | {node}))
    if len(values) == 1:
        return values.pop()
    return None


def _plain_args(node: Node) -> bool:
    args = node.child_by_field_name("arguments")
    return args is not None and all(part.type not in ("list_splat", "dictionary_splat") for part in args.named_children)


def _print_values(node: Node) -> Iterator[Node]:
    args = node.child_by_field_name("arguments")
    for part in args.named_children if args is not None else ():
        if part.type == "list_splat":
            values = part.named_children
            if values and values[0].type in ("list", "tuple"):
                yield from (value for value in values[0].named_children if value.type not in ("comment", "list_splat"))
            elif values:
                yield part
        elif part.type not in ("comment", "keyword_argument", "dictionary_splat"):
            yield part


def _joined_map(node: Node, builtin: Callable[[str], bool]) -> Iterator[TextUse]:
    call = pyast.as_call(node)
    if call is None or call.func != "map" or len(call.args) != 2 or call.kwargs or not _plain_args(node) or not builtin("map"):
        return
    converter, values = call.args
    name = pyast.txt(converter)
    if converter.type != "identifier" or name not in ("str", "repr", "ascii") or not builtin(name):
        return
    if values.type in ("list", "tuple", "set"):
        for value in values.named_children:
            if value.type not in ("comment", "list_splat"):
                yield TextUse(value, _BUILTINS[name])
    else:
        yield TextUse(values, _BUILTINS[name], (("elem", ""),))


def _formatted(
    template: str,
    given: list[Node],
    named: dict[str, Node],
    *,
    mapping: Node | None = None,
) -> Iterator[TextUse]:
    auto = 0
    try:
        fields = list(_fields(template, 0))
        for field, spec, conversion in fields:
            first, rest = _string.formatter_field_name_split(field)
            steps = tuple(("attr_of" if attribute else "item_of", str(step)) for attribute, step in rest)
            if first == "":
                first = auto
                auto += 1
            if isinstance(first, int):
                value = given[first] if first < len(given) else None
            else:
                value = named.get(first)
                if value is None and mapping is not None:
                    value, steps = mapping, (("item_of", first), *steps)
            methods = _CONVERSIONS.get(conversion) if conversion else _format(spec == "")
            if value is not None and methods:
                yield TextUse(value, methods, steps)
    except ValueError:
        return


def _fields(template: str, depth: int) -> Iterator[tuple[str, str, str | None]]:
    for _, field, spec, conversion in Formatter().parse(template):
        if field is None:
            continue
        yield field, spec or "", conversion
        if spec and depth < 1:
            yield from _fields(spec, depth + 1)


def _mapping(node: Node) -> dict[str, Node]:
    result: dict[str, Node] = {}
    if node.type == "dictionary":
        for pair in node.named_children:
            key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
            text = pyast.string_value(key) if key is not None else None
            if text is not None and value is not None:
                result[text] = value
    return result


def _percent(left: Node | None, right: Node | None) -> Iterator[TextUse]:
    template = _local_text(left)
    if template is None or right is None or "%" not in template:
        return
    values = [part for part in right.named_children if part.type != "comment"] if right.type in ("tuple", "expression_list") else [right]
    if any(value.type == "list_splat" for value in values):
        return
    cursor = 0
    for match in _PERCENT.finditer(template):
        key, width, precision, conversion = match.groups()
        if conversion == "%":
            continue
        methods = _CONVERSIONS.get(conversion) or _PERCENT_NUMBERS[conversion]
        if key is not None:
            entry = _mapping(right).get(key)
            yield TextUse(entry, methods) if entry is not None else TextUse(right, methods, (("item_of", key),))
        else:
            cursor += (width == "*") + (precision == "*")
            if cursor >= len(values):
                break
            yield TextUse(values[cursor], methods)
            cursor += 1
