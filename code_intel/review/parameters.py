"""The parameters of a function one by one, in the languages that take what a call gives by its place: TypeScript/JavaScript, Go, Rust, Java, C and C++.

The name of one is no matter of who calls it, but two that change places are. What a function says of a parameter for itself alone is left out:
Rust's ``mut`` belongs to the pattern (https://doc.rust-lang.org/reference/patterns.html) but for ``&mut self``, which is a type, Java's ``final`` to the variable (JLS 4.12.4), and in
TypeScript ``private n`` makes a field of a constructor's parameter. ``{ a, b }`` is no name: where no type stands behind it, it says itself which
keys the object has to have.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from code_intel.review.wording import COMMENTS, says
from pipeline.ts_scopes import parameters as ts_parameters

TS = frozenset({".ts", ".tsx", ".mts", ".cts"})
JS = frozenset({".js", ".jsx", ".mjs", ".cjs"})
C = frozenset({".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"})
_BY_PLACE = TS | JS | C | {".go", ".rs", ".java"}
_OWN = frozenset({"mutable_specifier", "accessibility_modifier", "readonly"})


@dataclass(frozen=True)
class Parameter:
    name: str  # none where it is taken apart
    type: tuple[str, ...]
    rest: tuple[str, ...]  # a default, a sign that it can be left out, or that it takes all that is left
    kind: Any = field(default=None, compare=False, repr=False)  # where its type stands
    default: tuple[str, ...] = ()  # TypeScript/JavaScript: what it is where a call leaves it out
    given: Any = field(default=None, compare=False, repr=False)  # where that stands


def parameters_of(path: str, function: Any) -> list[Parameter] | None:
    """None where the language gives by name as well, or is not read here."""
    suffix = PurePosixPath(path).suffix
    if suffix not in _BY_PLACE:
        return None
    if suffix in TS | JS:
        listed = ts_parameters(function)
    else:
        around = function.child_by_field_name("parameters") or getattr(declarator(function), "child_by_field_name", lambda _: None)(
            "parameters"
        )
        listed = [n for n in around.named_children if n.type not in COMMENTS] if around is not None else []
    return [one for node in listed if (suffix not in C or _text(node) != "void") for one in _each(node)]


def declarator(function: Any) -> Any | None:
    """C and C++: what holds the name and the parameters, behind ``*`` and ``&``."""
    inner = function.child_by_field_name("declarator")
    while inner is not None and inner.child_by_field_name("parameters") is None:
        inner = inner.child_by_field_name("declarator")
    return inner


def _each(node: Any) -> list[Parameter]:
    """One, but for Go: ``a, b int`` are two."""
    kind = node.child_by_field_name("type")
    taken = node.child_by_field_name("pattern") or node
    if taken.type == "assignment_pattern":
        taken = taken.child_by_field_name("left")
    if taken.type in ("object_pattern", "array_pattern"):
        left_out = tuple(n.type for n in node.children if n.type in ("=", "?"))[:1]
        return [Parameter("", says(kind) if kind is not None else _keys(taken), left_out, kind)]
    names = node.children_by_field_name("pattern") or node.children_by_field_name("name") or _deeper(node)
    given = node.child_by_field_name("value")
    apart = {n.id for n in (*names, kind, given) if n is not None}
    is_lent = any(n.type == "&" for n in node.children)  # Rust's ``&mut self``
    own = {
        n.id for n in node.children if (n.type in _OWN and not is_lent) or n.type == "," or (n.type == "modifiers" and _text(n) == "final")
    }
    rest = tuple(word for word in says(node, apart | own) if not word.startswith("<") and not word.endswith(">") and word != ":")
    is_name = not node.children  # an arrow's one parameter
    default = says(given) if given is not None else ()
    return [
        Parameter(
            _text(name) if name is not None else "", says(kind) if kind is not None else (), () if is_name else rest, kind, default, given
        )
        for name in ([node] if is_name else names or [None])
    ]


def _keys(pattern: Any) -> tuple[str, ...]:
    """What is taken out of an object, whatever it is called then, and whether it can be left out; of an array how much."""
    if pattern.type == "array_pattern":
        return ("[",) * pattern.named_child_count
    found = []
    for one in pattern.named_children:
        key = one.child_by_field_name("key") or one.child_by_field_name("left") or one
        value = one.child_by_field_name("value")
        can_lack = one.type == "object_assignment_pattern" or (value is not None and value.type == "assignment_pattern")
        found += [_text(key) + ("?" if can_lack else "")] if one.type not in (*COMMENTS, "rest_pattern") else []
    return tuple(sorted(found))


def _deeper(node: Any) -> list[Any]:
    """Java's ``String... more`` and C's ``int *n`` keep the name further down."""
    if node.type == "spread_parameter":
        return [n.child_by_field_name("name") for n in node.named_children if n.type == "variable_declarator"]
    inner = node.child_by_field_name("declarator")
    while inner is not None and inner.type != "identifier":
        inner = inner.child_by_field_name("declarator")
    return [inner] if inner is not None else []


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace")
