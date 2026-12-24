"""Declared type facts for Python, read at parse time (no type checker).

The call tracer types a method call's receiver from facts the source declares:
  * a function's return annotation (``def f() -> Console``), so ``x = f()`` makes ``x`` a ``Console``;
  * a class's attribute table, so ``self.console.print()`` resolves. It is built from annotations in the
    class body (``x: T``), ``x = T(...)`` there, and assignments to ``self.x`` in any method of the class:
    ``self.x: T = ...``, ``self.x = T(...)``, ``self.x = a.b(...)``, ``self.x = param`` with an annotated
    parameter, and either side of ``self.x = a or b``.

A fact is a hint ``[how, text]`` that the tracer resolves in the declaring file's scope; a class nested in the class is
written in full where only the class body sees it (``item: Item`` in ``Cart`` is ``Cart.Item``):
  * ``annotation``: type text;
  * ``constructor``: ``T(...)``, which may also call a function and use its return type;
  * ``call_attr``: ``a.b(...)``, a module function, a classmethod factory or a method with a return type.
An attribute's own annotation (``x: T`` in the class body, ``self.x: T = ...``) is its type, as a type checker
holds every assignment to it; otherwise an attribute assigned hints that disagree gets no entry (pyright's rule:
unknown means no edge).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tree_sitter import Node as SyntaxNode

_BARE_NAME = re.compile(r"(?<![\w.])[^\W\d]\w*")
_SCOPES = frozenset({"function_definition", "class_definition", "lambda"})
_DEFINITIONS = frozenset({"function_definition", "class_definition", "decorated_definition"})


def name_text(node: Any) -> str:
    """The text of an expression; of ``a.b`` its names and the dot, without what may stand between them: a line break, a comment."""
    if node.type == "attribute":
        parts = node.child_by_field_name("object"), node.child_by_field_name("attribute")
        if None not in parts:
            return ".".join(map(name_text, parts))
    return node.text.decode("utf-8", errors="replace")


def split_top_level(text: str, sep: str = ",") -> list[str]:
    """Split ``A, B[C, D], E`` at commas (or ``sep``) outside brackets."""
    parts, depth, cur = [], 0, []
    for ch in text:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def holds_class(ann: str) -> bool:
    """``type[T]`` / ``Type[T]`` / ``t.Type[T]``: the attribute holds a class, so calling it constructs T. Of a union each part."""
    parts = [part for part in split_top_level(ann.strip().strip("'\""), "|") if part != "None"]
    return bool(parts) and all(re.match(r"^(?:[\w.]*\.)?(?:type|Type)\[", part) for part in parts)


def with_names(text: str, full: Callable[[str], str]) -> str:
    """``text`` (a type, a callee) with ``full(name)`` for each bare name in it; ``b`` of ``a.b`` is none."""
    return _BARE_NAME.sub(lambda m: full(m[0]), text)


def return_annotation(func_node: Any) -> str | None:
    """The ``-> T`` text of a function_definition, if any."""
    ret = func_node.child_by_field_name("return_type")
    return name_text(ret) if ret is not None else None


def unparenthesized(node: Any | None) -> Any | None:
    """The expression inside any parentheses around ``node`` (``(a if c else b)``), else ``node``."""
    while node is not None and node.type == "parenthesized_expression" and node.named_children:
        node = node.named_children[0]
    return node


def call_hint(value: Any | None) -> list[str] | None:
    """``T(...)`` -> constructor T; ``a.b(...)`` -> call_attr a.b (``a`` a plain name); else None."""
    if value is None or value.type != "call":
        return None
    fn = value.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        return ["constructor", name_text(fn)]
    if fn.type == "attribute":
        obj = fn.child_by_field_name("object")
        if obj is not None and obj.type == "identifier":
            return ["call_attr", name_text(fn)]
    return None


def _param_annotations(func_node: Any) -> tuple[str | None, dict[str, str]]:
    """(first parameter name, {annotated parameter: type text})."""
    params = func_node.child_by_field_name("parameters")
    first = None
    annotated: dict[str, str] = {}
    for p in params.named_children if params is not None else ():
        name = None
        if p.type == "identifier":
            name = name_text(p)
        elif p.type in ("typed_parameter", "typed_default_parameter", "default_parameter"):
            n = p.child_by_field_name("name")
            if n is None:
                n = next((c for c in p.named_children if c.type == "identifier"), None)
            name = name_text(n) if n is not None and n.type == "identifier" else None
            ann = p.child_by_field_name("type")
            if name and ann is not None:
                annotated[name] = name_text(ann)
        if first is None and name is not None:
            first = name
    return first, annotated


def _value_hints(value: Any | None, params: dict[str, str], self_name: str | None) -> list[list[str]]:
    value = unparenthesized(value)  # ``self.x = (a if c else b)``, wrapped over lines
    if value is None:
        return []
    if value.type in ("boolean_operator", "conditional_expression"):  # ``a or b``, ``a if c else b``: either side
        sides = (
            (value.child_by_field_name("left"), value.child_by_field_name("right"))
            if value.type == "boolean_operator"
            else (value.named_children[0], value.named_children[-1])
        )
        out: list[list[str]] = []
        for side in sides:
            out.extend(_value_hints(side, params, self_name))
        return out
    if value.type == "identifier" and name_text(value) in params:
        return [["annotation", params[name_text(value)]]]
    hint = call_hint(value)
    if hint is not None and hint[0] == "call_attr" and self_name and hint[1].startswith(self_name + "."):
        hint = ["call_attr", "self." + hint[1][len(self_name) + 1 :]]
    return [hint] if hint is not None else []


def _nested_classes(body: Any | None) -> dict[str, int]:
    """The classes defined in a class body -> their lines."""
    found: dict[str, int] = {}
    stack = [body] if body is not None else []
    while stack:
        for child in stack.pop().named_children:
            if child.type == "class_definition":
                found[name_text(child.child_by_field_name("name"))] = child.start_point[0]
            elif child.type not in _SCOPES:
                stack.append(child)
    return found


# Compound statements whose blocks define names of the scope they stand in, a module or the body of a class (``if sys.platform ...:
# def getchar()``, ``try: ... except ImportError: def fallback()``). Their defs are ordinary functions, methods and classes. Without
# them they had no node, and their calls were credited to the file (click: getchar) or the class (urllib3: HTTPConnection._tunnel).
_BRANCHES = frozenset(
    {
        "if_statement",
        "elif_clause",
        "else_clause",
        "try_statement",
        "except_clause",
        "except_group_clause",
        "finally_clause",
        "with_statement",
        "for_statement",
        "while_statement",
        "match_statement",
        "case_clause",
        "block",
    }
)


def scope_statements(scope: Any) -> list[tuple[Any, bool]]:
    """(statement, whether it stands directly there) for the statements of a module or of a class body, including those inside
    its if/try/with blocks, never those inside a def or class of it. Constants are only taken directly at module level."""
    out: list[tuple[Any, bool]] = []
    stack = [(c, True) for c in reversed(scope.children)]
    while stack:
        node, top = stack.pop()
        if node.type in _BRANCHES:
            stack.extend((c, False) for c in reversed(node.children))
        else:
            out.append((node, top))
    return out


def typing_only_lines(root: Any) -> list[range]:
    """The lines of a file that Python never runs, as they are for type checkers alone: under ``if TYPE_CHECKING:``, in the
    ``else`` of ``if not TYPE_CHECKING:``."""
    values = _type_checking_names(root)
    found, stack = [], [root]
    while stack:
        node = stack.pop()
        stack.extend(c for c in node.named_children if c.type in _BRANCHES or c.type in _DEFINITIONS)
        if node.type != "if_statement":
            continue
        decided = False  # a condition before this one always holds
        for clause in (node, *node.children_by_field_name("alternative")):
            condition = clause.child_by_field_name("condition")
            holds = _when_it_runs(condition, values) if condition is not None else True
            block = clause.child_by_field_name("consequence" if condition is not None else "body")
            if block is not None and (decided or holds is False):
                found.append(range(block.start_point[0] + 1, block.end_point[0] + 2))
            decided = decided or holds is True
    return found


def _when_it_runs(condition: Any, values: dict[str, bool | None]) -> bool | None:
    """What a condition is when Python runs the file; None where the file does not say. ``values``: ``_type_checking_names``."""
    kind = condition.type
    if kind == "parenthesized_expression" and condition.named_children:
        return _when_it_runs(condition.named_children[0], values)
    if kind == "not_operator":
        inner = _when_it_runs(condition.child_by_field_name("argument"), values)
        return None if inner is None else not inner
    if kind == "boolean_operator":
        sides = [_when_it_runs(condition.child_by_field_name(side), values) for side in ("left", "right")]
        settles = condition.child_by_field_name("operator").type == "or"  # one true side settles ``or``, one false side ``and``
        return settles if settles in sides else None if None in sides else not settles
    if kind in ("true", "false"):
        return kind == "true"
    return values.get(name_text(condition)) if kind in ("identifier", "attribute") else None


_TYPING_MODULES = ("typing", "typing_extensions")


def _type_checking_names(root: Any) -> dict[str, bool | None]:
    """What the module's names for ``typing.TYPE_CHECKING`` are when Python runs: False, as the typing module says. None for a
    name that the module binds to anything else, too."""
    bound: dict[str, set[bool | None]] = {}
    for stmt, _ in scope_statements(root):
        if stmt.type == "import_statement":
            for name in stmt.named_children:
                module, alias = (name.child_by_field_name(f) if name.type == "aliased_import" else name for f in ("name", "alias"))
                bound.setdefault(f"{name_text(alias)}.TYPE_CHECKING", set()).add(False if name_text(module) in _TYPING_MODULES else None)
        elif stmt.type == "import_from_statement":
            source = stmt.child_by_field_name("module_name")
            for name in stmt.children_by_field_name("name"):
                thing, alias = (name.child_by_field_name(f) if name.type == "aliased_import" else name for f in ("name", "alias"))
                is_it = source is not None and name_text(source) in _TYPING_MODULES and name_text(thing) == "TYPE_CHECKING"
                bound.setdefault(name_text(alias), set()).add(False if is_it else None)
        elif stmt.type == "expression_statement" and stmt.named_children and stmt.named_children[0].type == "assignment":
            left = stmt.named_children[0].child_by_field_name("left")
            if left is not None:
                bound.setdefault(name_text(left), set()).add(None)
        elif stmt.type in _DEFINITIONS:
            made = stmt.child_by_field_name("definition") if stmt.type == "decorated_definition" else stmt
            bound.setdefault(name_text(made.child_by_field_name("name")), set()).add(None)

    def is_false(name: str) -> bool:
        module = name.rpartition(".")[0]
        return bound[name] == {False} and module not in bound  # ``typing = other``, after the import

    return {name: False if is_false(name) else None for name in bound}


def class_attr_types(cls_node: Any, qualified: str) -> dict[str, list[str]]:
    """Attribute name -> hint for one class (its own body and methods; bases are the tracer's job). ``qualified`` is
    the class's name in full."""
    found: dict[str, list[list[str]]] = {}
    own: dict[str, list[list[str]]] = {}  # the attribute's own annotations: ``x: T`` in the body, ``self.x: T = ...``

    def add(name: str, hints: list[list[str]], declared: bool = False) -> None:
        if hints:
            found.setdefault(name, []).extend(hints)
            if declared:
                own.setdefault(name, []).extend(hints)

    body = cls_node.child_by_field_name("body")
    nested = _nested_classes(body)
    set_at: dict[str, int] = {}  # the line that last gave an attribute of the class body a value

    def seen(hints: list[list[str]], before: int | None = None) -> list[list[str]]:
        """The hints as the class body reads them; a value only sees a class defined ``before`` its line."""
        if not nested:
            return hints
        names = {name for name, line in nested.items() if before is None or line < before}
        return [[how, with_names(text, lambda n: f"{qualified}.{n}" if n in names else n)] for how, text in hints]

    for stmt, _ in scope_statements(body) if body is not None else ():
        inner = stmt.child_by_field_name("definition") if stmt.type == "decorated_definition" else stmt
        if inner is None:
            continue
        if inner.type == "expression_statement" and inner.named_children:
            assign = inner.named_children[0]
            if assign.type == "assignment":
                left, ann = assign.child_by_field_name("left"), assign.child_by_field_name("type")
                if left is not None and left.type == "identifier":
                    right, line = assign.child_by_field_name("right"), assign.start_point[0]
                    if right is not None:
                        set_at[name_text(left)] = line
                    if ann is not None:  # ``x: type[C]`` alone declares what an earlier ``x = C`` holds
                        holds = holds_class(name_text(ann))
                        add(
                            name_text(left),
                            seen([["annotation", name_text(ann)]], set_at.get(name_text(left), line) if holds else None),
                            declared=True,
                        )
                    else:
                        if right is not None and right.type in ("identifier", "attribute"):
                            add(name_text(left), seen([["annotation", f"type[{name_text(right)}]"]], line))  # ``x = Cls``: holds the class
                        else:
                            add(name_text(left), seen(_value_hints(right, {}, None), line))
        elif inner.type == "function_definition":
            decorators = [name_text(c) for c in stmt.children if c.type == "decorator"] if stmt.type == "decorated_definition" else []
            if any(d.startswith(("@staticmethod", "@classmethod")) for d in decorators):
                continue
            self_name, params = _param_annotations(inner)
            if not self_name:
                continue
            params = {name: seen([["annotation", ann]])[0][1] for name, ann in params.items()}
            stack = [inner.child_by_field_name("body")]
            while stack:
                node = stack.pop()
                if node is None:
                    continue
                if node.type == "assignment":
                    left = node.child_by_field_name("left")
                    if (
                        left is not None
                        and left.type == "attribute"
                        and (obj := left.child_by_field_name("object")) is not None
                        and obj.type == "identifier"
                        and name_text(obj) == self_name
                        and (attr := left.child_by_field_name("attribute")) is not None
                    ):
                        ann = node.child_by_field_name("type")
                        if ann is not None:
                            add(name_text(attr), [["annotation", name_text(ann)]], declared=True)
                        else:
                            add(name_text(attr), _value_hints(node.child_by_field_name("right"), params, self_name))
                for child in node.children:
                    if child.type not in _SCOPES:
                        stack.append(child)

    agreed = {name: _agreed(own.get(name) or hints) for name, hints in found.items()}
    return {name: hint for name, hint in agreed.items() if hint is not None}


def _agreed(hints: list[list[str]]) -> list[str] | None:
    """The one hint an attribute's assignments agree on, annotations (a parameter's type assigned to it) winning over
    inferred ones; None when they differ. Given the attribute's own annotations, those alone decide."""
    annotated = [h for h in hints if h[0] == "annotation"]
    distinct = {tuple(h) for h in (annotated or hints)}
    return list(next(iter(distinct))) if len(distinct) == 1 else None


_UNION_HEADS = frozenset({"Union", "Optional"})


def module_type_aliases(root: Any) -> dict[str, str]:
    """A module's union type aliases at module level, name -> type text: ``TextType = Union[str, "Text"]``,
    ``X = Optional[T]``, ``X = A | B``, ``X: TypeAlias = ...`` and ``type X = A | B``. Any other assignment is a value."""
    out: dict[str, str] = {}
    for stmt in root.named_children:
        node = stmt.named_children[0] if stmt.type == "expression_statement" and stmt.named_children else stmt
        found = _type_alias(node) if node.type in ("assignment", "type_alias_statement") else None
        if found is not None:
            out[found[0]] = found[1]
    return out


def type_statements(root: SyntaxNode) -> list[tuple[str, SyntaxNode]]:
    """(name, value) of each module-level statement whose value can be a type written with brackets, ``|`` or another
    alias's name: ``X = Annotated[T, f(y)]``, ``X = A | None``, ``X = Y``, ``X: TypeAlias = ...``, ``type X = ...``."""
    written = ("subscript", "generic_type", "union_type", "binary_operator", "identifier", "attribute")
    statements = (s.named_children[0] if s.type == "expression_statement" and s.named_children else s for s in root.named_children)
    found = (_named_type(node) for node in statements if node.type in ("assignment", "type_alias_statement"))
    return [(name, value) for name, value in filter(None, found) if value.type in written]


def _type_alias(node: SyntaxNode) -> tuple[str, str] | None:
    """(name, type text) when an assignment or ``type`` statement makes a union type alias, else None."""
    found = _named_type(node)
    return (found[0], name_text(found[1])) if found is not None and _is_union(found[1]) else None


def _named_type(node: SyntaxNode) -> tuple[str, SyntaxNode] | None:
    """(name, value) of ``X = ...``, ``X: TypeAlias = ...`` or ``type X = ...``; None for any other target or annotation."""
    left, right, ann = (_unwrap_type(node.child_by_field_name(f)) for f in ("left", "right", "type"))
    if left is None or left.type != "identifier" or right is None or (ann is not None and not name_text(ann).endswith("TypeAlias")):
        return None
    return name_text(left), right


def _unwrap_type(node: SyntaxNode | None) -> SyntaxNode | None:
    """The expression inside a ``type`` node (``type X = ...``, ``x: T = ...``), else the node itself."""
    return node.named_children[0] if node is not None and node.type == "type" and node.named_children else node


def _is_union(node: Any) -> bool:
    if node.type == "subscript":
        value = node.child_by_field_name("value")
        return value is not None and name_text(value).rsplit(".", 1)[-1] in _UNION_HEADS
    operator = node.child_by_field_name("operator") if node.type == "binary_operator" else None
    if operator is None or operator.text != b"|":
        return False
    return all(_is_type_operand(node.child_by_field_name(f)) for f in ("left", "right"))


def _is_type_operand(node: Any | None) -> bool:
    """A side of ``A | B`` that can name a type: a name, ``mod.C``, ``"C"``, ``None``, ``C[...]`` or another ``|``."""
    if node is None:
        return False
    if node.type == "binary_operator":
        return _is_union(node)
    return node.type in ("identifier", "attribute", "string", "none", "subscript")
