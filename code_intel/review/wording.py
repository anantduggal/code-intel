"""What a declaration says, however it is written: two with the same answer differ in nothing but what a formatter may change.

Python is judged by its own parser. Of TypeScript/JavaScript, Go and Rust it is the tree of their grammars without what Prettier
(https://prettier.io/docs/options and /rationale), gofmt and rustfmt change: comments, line breaks, brackets around one value, the quotes of a
string and of a key, a comma or a semicolon that only ends, brackets around the one parameter of an arrow or after ``new``, the spelling of a
number. The text in a JSX element is compared as it stands.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections.abc import Collection, Iterator
from typing import Any

COMMENTS = frozenset({"comment", "line_comment", "block_comment"})
_INTEGERS = frozenset({"int_literal", "integer_literal", "float_literal", "imaginary_literal"})  # Go, Rust
#: Where a semicolon stands between two things. Anywhere else it only ends one, or parts members as a comma does.
_PARTED = frozenset({"for_statement", "for_clause", "array_type", "array_expression", "token_tree"})
#: ``(a?.b).c`` fails where ``a?.b.c`` does not, and ``chan (<-chan int)`` is another type than ``chan<- chan int``.
_GOES_ON = frozenset({"member_expression", "subscript_expression", "call_expression", "non_null_expression"})
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
_DECIMAL = re.compile(r"(\d*)\.?(\d*)(?:e\+?(-?\d+))?")


def says(node: Any, without: Collection[int] = ()) -> tuple[str, ...]:
    """What *node* says, as a flat list: a tree would be too deep to compare for a sum of a thousand strings. *without*: the ids of nodes
    in it that are left out."""
    out: list[str] = []
    todo = [node]
    while todo:
        one = todo.pop()
        if isinstance(one, str):
            out.append(one)
        elif one.id not in without:
            todo.extend(reversed(_parts(one)))
    return tuple(out)


class PlainStrings(ast.NodeTransformer):
    """Python's syntax with ``u"a"`` and ``f"a"`` as the ``"a"`` that they are."""

    def visit_Constant(self, node: ast.Constant) -> ast.AST | None:
        return ast.copy_location(ast.Constant(node.value), node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST | None:
        parts = [part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)]
        return ast.copy_location(ast.Constant("".join(parts)), node) if len(parts) == len(node.values) else self.generic_visit(node)


def python_says(statement: Any) -> tuple[str, ...]:
    """By the words where this Python cannot read it: ``python_tree`` writes the syntax of a newer one anew, without what its strings say."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(statement.text)
        return (ast.dump(PlainStrings().visit(tree)),)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return says(statement)


def _parts(node: Any) -> list[Any]:
    """The words and the nodes that *node* comes to."""
    kind = node.type
    if kind == "string" or (kind == "template_string" and _is_plain(node)):
        return ['"' + _ESCAPED.sub(lambda m: m[1] if m[1] in "'\"`" else m[0], _text(node)[1:-1])]
    if "string" in kind and kind != "template_string":
        return [_text(node)]
    if kind == "property_identifier":  # ``{ a: 1 }`` is ``{ "a": 1 }``
        return ['"' + _text(node)]
    if kind == "number":
        return [_number(_text(node).lower().replace("_", ""))]
    if kind in _INTEGERS:
        return [_text(node).lower().replace("_", "")]
    left_out = COMMENTS | {"empty_statement"} if kind in ("program", "statement_block") else COMMENTS
    inner = [c for c in node.children if c.type not in left_out]
    if not inner:
        return [_text(node)] if node.is_named or _text(node).strip() else []  # Go: a line break is a sign of its grammar
    named = [c for c in inner if c.is_named]
    if len(named) == 1 and _is_layout_around(node, inner):
        return [named[0].child_by_field_name("type")] if kind == "parameter_list" else named
    return [f"<{kind}", *_within(node, inner), f"{kind}>"]


def _is_layout_around(node: Any, inner: list[Any]) -> bool:
    """Whether what stands around the one thing in *node* says nothing."""
    parent = node.parent
    around = parent.type if parent is not None else ""
    if node.type.startswith("parenthesized_"):
        if around == "arrow_function" and inner[1].type == "object":  # ``() => ({ a: 1 })`` gives an object, ``() => { a: 1 }`` nothing
            return False
        return around != "channel_type" and not (around in _GOES_ON and b"?." in node.text)
    if node.type == "tuple_type":  # Rust: ``(u8)`` is no tuple, ``(u8,)`` is one, and so is TypeScript's ``[string]``
        return inner[0].type == "(" and all(c.type != "," for c in inner)
    if node.type == "parameter_list":  # Go: ``func() (error)``
        return parent is not None and parent.child_by_field_name("result") == node and _is_unnamed(inner[1])
    return node.type in ("union_type", "intersection_type")  # ``| "x" | "y"``: the first sign is layout


def _is_unnamed(parameter: Any) -> bool:
    return parameter.type == "parameter_declaration" and parameter.child_by_field_name("name") is None


def _within(node: Any, inner: list[Any]) -> Iterator[Any]:
    kind, before = node.type, ""
    parameter = node.child_by_field_name("parameter") if kind == "arrow_function" else None
    for n, child in enumerate(inner):
        if child.type == ",":  # behind one of these it stands for a hole: ``[1, , 2]``. Nobody knows what a macro makes of one
            if before in (",", "[") or (kind == "token_tree" and n + 2 < len(inner)):
                yield child
        elif child.type == ";" and kind not in _PARTED:
            pass
        elif child == parameter:
            yield from ("<formal_parameters", "(", "<required_parameter", child, "required_parameter>", ")", "formal_parameters>")
        else:
            yield child
        before = child.type
    if kind == "new_expression" and node.child_by_field_name("arguments") is None:
        yield from ("<arguments", "(", ")", "arguments>")


def _is_plain(template: Any) -> bool:
    is_tagged = template.parent is not None and template.parent.type == "call_expression"  # its function sees every sign
    return not is_tagged and all(c.type != "template_substitution" for c in template.children)


def _number(text: str) -> str:
    """``.50`` and ``5.`` as Prettier writes them; any other than a decimal one as it is."""
    found = _DECIMAL.fullmatch(text)
    if found is None:
        return text
    whole, part, power = found[1] or "0", found[2].rstrip("0"), found[3]
    return whole + (f".{part}" if part else "") + (f"e{power}" if power else "")


def _text(node: Any) -> str:
    return (node.text or b"").replace(b"\r\n", b"\n").decode("utf-8", "replace")
