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

import functools
import re
import sys
from collections.abc import Callable, Collection, Iterator, Set
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Query, QueryCursor
from tree_sitter import Node as SyntaxNode

from pipeline.py_reaching import reaching

_BARE_NAME = re.compile(r"(?<![\w.])[^\W\d]\w*(?![\w\0])")  # none that has its place already (`read_at`)
_SCOPES = frozenset({"function_definition", "class_definition", "lambda"})
_DEFINITIONS = frozenset({"function_definition", "class_definition", "decorated_definition"})


def name_text(node: Any) -> str:
    """The text of an expression, of a type or an expression in parentheses that of what stands in them; of ``a.b`` its names and the
    dot, without what may stand between them: a line break, a comment."""
    if node.type in ("type", "parenthesized_expression"):
        inside = [child for child in node.named_children if child.type != "comment"]
        if len(inside) == 1:
            return name_text(inside[0])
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


#: Stands between a name and the line of the ``def`` or ``class`` that reads it (0: the module). No Python source can hold it: Python
#: refuses a file with one.
_READ_AT = "\0"
_OUT_OF_A_TABLE = "\1"


def read_at(text: str, names: Collection[str], line: int) -> str:
    """``text`` (a type, a callee) with the place that reads it written to each of ``names`` in it: ``Cart`` in the head of a function is the
    file's, although the function imports a ``Cart`` itself."""
    return with_names(text, lambda name: f"{name}{_READ_AT}{line}" if name in names else name) if names else text


def place_of(text: str) -> tuple[str, int | None]:
    """``read_at`` and ``out_of_a_table`` taken back: the text, and the line that was written to it."""
    text = text.replace(_OUT_OF_A_TABLE, "")
    if _READ_AT not in text:
        return text, None
    return re.sub(f"{_READ_AT}\\d+", "", text), int(re.findall(f"{_READ_AT}(\\d+)", text)[0])


def out_of_a_table(name: str) -> str:
    """The name of a class or a def as a list or a dict gives it. Which one that is hangs on a key, and on all that is done to the table."""
    return name if is_out_of_a_table(name) else f"{name}{_OUT_OF_A_TABLE}"


def is_out_of_a_table(name: str) -> bool:
    return name.endswith(_OUT_OF_A_TABLE)


def imported_in(scope_node: Any) -> frozenset[str]:
    """The names that a function's or class's own body imports, but for those of Python's library: they are known by their names."""
    body = scope_node.child_by_field_name("body")
    if body is None or b"import" not in body.text:
        return frozenset()
    found: set[str] = set()
    stack = [body]
    while stack:
        node = stack.pop()
        if node.type in ("import_statement", "import_from_statement"):
            module = node.child_by_field_name("module_name")
            for name in node.children_by_field_name("name"):
                path = name.child_by_field_name("name") if name.type == "aliased_import" else name
                bound = name.child_by_field_name("alias") if name.type == "aliased_import" else name
                if not of_python(name_text(module if module is not None else path)):
                    found.add(name_text(bound).split(".", 1)[0])
        elif node.type not in _SCOPES:
            stack.extend(node.named_children)
    return frozenset(found)


def of_python(module: str) -> bool:
    return module.split(".", 1)[0] in sys.stdlib_module_names


def return_annotation(func_node: Any) -> str | None:
    """The ``-> T`` text of a function_definition, if any."""
    ret = func_node.child_by_field_name("return_type")
    return name_text(ret) if ret is not None else None


def unparenthesized(node: Any | None) -> Any | None:
    """The expression inside any parentheses around ``node`` (``(a if c else b)``), else ``node``."""
    while node is not None and node.type == "parenthesized_expression":
        inside = next((child for child in node.named_children if child.type != "comment"), None)
        if inside is None:
            break
        node = inside
    return node


def can_be(expression: Any) -> tuple[list[Any], bool]:
    """The plain names (``_len = cell_len``) and attributes (``combine = Style.combine``, ``run = Net().run``) whose value an
    *expression* can be, and whether it surely is the one: a call ``name(...)`` can be read as a call of them. None for a call, say."""
    if expression is None:
        return [], False
    kind = expression.type
    if kind in ("identifier", "attribute"):
        return [expression], True
    if kind in ("named_expression", "assignment"):
        return can_be(expression.child_by_field_name("value" if kind == "named_expression" else "right"))
    parts = [c for c in expression.named_children if c.type != "comment"]
    if kind == "parenthesized_expression" and len(parts) == 1:
        return can_be(parts[0])
    if kind == "conditional_expression" and len(parts) == 3:  # value if condition else value
        parts = [parts[0], parts[2]]
    elif kind != "boolean_operator":
        parts = []
    return [value for part in parts for value in can_be(part)[0]], False


def call_hint(value: Any | None) -> list[str] | None:
    """``T(...)`` -> constructor T; ``a.b(...)`` -> call_attr a.b (``a`` a plain name); else None. ``object.__new__(T)`` makes a T,
    as the language says; ``super().__new__(cls)`` -> call_attr, as ``cls.__new__(cls)``."""
    if value is None or value.type != "call":
        return None
    fn = value.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        return ["constructor", name_text(fn)]
    if fn.type == "attribute":
        obj = fn.child_by_field_name("object")
        if name_text(fn) in ("object.__new__", "super().__new__"):
            made = next((name_text(argument) for argument in value.child_by_field_name("arguments").named_children), "")
            if name_text(fn) == "super().__new__":
                return ["call_attr", "super().__new__"] if made == "cls" else None
            return ["constructor", made] if made.isidentifier() else None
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


def _as_called(value: Any | None, params: dict[str, str]) -> dict[str, str]:
    """The parameters that still are what the function was called with where ``value`` stands: not ``x`` after ``x = T(x)``, which the
    call tracer reads."""
    if value is None:
        return {}
    ways = {name: reaching(value, name.encode()) or () for name in params if name in name_text(value)}
    return {name: params[name] for name, reached in ways.items() if all(way.binding is None for way in reached)}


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
        if node.type in _BRANCHES:  # its blocks hold statements, and what stands beside them is none: ``if lambda: 1:``
            stack.extend((c, False) for c in reversed(node.children) if node.type == "block" or c.type in _BRANCHES)
        else:
            out.append((node, top))
    return out


@functools.lru_cache(maxsize=16)
def runtime_condition(root: SyntaxNode) -> Callable[[SyntaxNode], bool | None]:
    """What can be determined at runtime about conditions in this module, including TYPE_CHECKING."""
    values = _type_checking_names(root)
    return lambda condition: _when_it_runs(condition, values)


def typing_only_lines(root: Any) -> list[range]:
    """The lines of a file that Python never runs, as they are for type checkers alone: under ``if TYPE_CHECKING:``, in the
    ``else`` of ``if not TYPE_CHECKING:``."""
    holds_at_runtime = runtime_condition(root)
    found, stack = [], [root]
    while stack:
        node = stack.pop()
        stack.extend(c for c in node.named_children if c.type in _BRANCHES or c.type in _DEFINITIONS)
        if node.type != "if_statement":
            continue
        decided = False  # a condition before this one always holds
        for clause in (node, *node.children_by_field_name("alternative")):
            condition = clause.child_by_field_name("condition")
            holds = holds_at_runtime(condition) if condition is not None else True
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


def class_attributes(cls_node: Any, qualified: str, *, methods: bool = True) -> tuple[dict[str, list[str]], list[str]]:
    """Attribute name -> hint for one class (its own body and ``methods``; bases are the tracer's job), and the names of the
    attributes without one. ``qualified`` is the class's name in full."""
    others: set[str] = set()
    found: dict[str, list[list[str]]] = {}
    own: dict[str, list[list[str]]] = {}  # the attribute's own annotations: ``x: T`` in the body, ``self.x: T = ...``

    def add(name: str, hints: list[list[str]], declared: bool = False) -> None:
        others.add(name)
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
        elif methods and inner.type == "function_definition":
            decorators = [name_text(c) for c in stmt.children if c.type == "decorator"] if stmt.type == "decorated_definition" else []
            if any(d.startswith(("@staticmethod", "@classmethod")) for d in decorators):
                continue
            self_name, params = _param_annotations(inner)
            if not self_name:
                continue
            params = {name: seen([["annotation", ann]])[0][1] for name, ann in params.items()}
            imported, line = imported_in(inner), inner.start_point[0] + 1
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
                            add(name_text(attr), [["annotation", read_at(name_text(ann), imported, line)]], declared=True)
                        else:
                            right = node.child_by_field_name("right")
                            hints = _value_hints(right, _as_called(right, params), self_name)
                            add(
                                name_text(attr),
                                [[how, text if how == "annotation" else read_at(text, imported, line)] for how, text in hints],
                            )
                for child in node.children:
                    if child.type not in _SCOPES:
                        stack.append(child)

    agreed = {name: _agreed(own.get(name) or hints) for name, hints in found.items()}
    typed = {name: hint for name, hint in agreed.items() if hint is not None}
    return typed, sorted(others - typed.keys())


def _agreed(hints: list[list[str]]) -> list[str] | None:
    """The one hint an attribute's assignments agree on; None when they differ: the tracer then reads what each gives. Given
    the attribute's own annotations, those alone decide."""
    distinct = {tuple(h) for h in hints}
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
    statements = (s.named_children[0] if s.type == "expression_statement" and s.named_children else s for s in root.named_children)
    found = (_named_type(node) for node in statements if node.type in ("assignment", "type_alias_statement"))
    return [(name, value) for name, value in filter(None, found) if value.type in _WRITTEN_TYPES]


_WRITTEN_TYPES = frozenset({"subscript", "generic_type", "union_type", "binary_operator", "identifier", "attribute"})


def types_of_variables(root: SyntaxNode, typing_name: Callable[[str], str | None]) -> dict[str, tuple[list[SyntaxNode], bool]]:
    """Each name that a statement of a module sets, in a branch, too -> the types that its values are written with, which an annotation with the
    name means: ``Reply = Order | Item``, ``type New = Order``, ``OrderId = NewType("OrderId", Order)``, ``T = TypeVar("T", bound=Order)``; and
    whether one statement sets it: after ``if TYPE_CHECKING: ... else: ...`` it may be each. None in the list: no value is a type that is
    written there (``Base = make()``). ``typing_name``: what a name is in ``typing``."""
    found: dict[str, tuple[list[SyntaxNode], bool]] = {}
    for statement, _ in scope_statements(root):
        for name, value in filter(None, (_named_type(node) for _, node in names_set_by(statement))):
            parts = [value] if value.type in _WRITTEN_TYPES or value.type == "string" else []
            if value.type == "call" and typing_name(name_text(value.child_by_field_name("function"))) in ("NewType", "TypeVar"):
                given = value.child_by_field_name("arguments")
                behind = given.named_children[1:] if given is not None else []  # the first is its own name
                parts = [
                    part.child_by_field_name("value") if part.type == "keyword_argument" else part for part in behind if _is_bound(part)
                ]
            before, _ = found.get(name, ([], True))
            found[name] = before + [part for part in parts if part is not None], name not in found
    return found


def _is_bound(argument: SyntaxNode) -> bool:
    return argument.type != "keyword_argument" or name_text(argument.child_by_field_name("name")) == "bound"


#: What makes a type when it is called with the type's name (the reference of ``typing``).
MAKES_A_TYPE = frozenset({"NamedTuple", "NewType", "ParamSpec", "TypeAliasType", "TypeVar", "TypeVarTuple", "TypedDict"})


def other_names(root: SyntaxNode, typing_name: Callable[[str], str | None]) -> tuple[frozenset[str], dict[str, SyntaxNode]]:
    """The variables of a module that are another name for something: a value of theirs is written with names (``Old = Order``, ``insert =
    models.add``, ``Reply = Order | Item``, ``Rows = list[Order]``, ``both = (Order, Item)``), or it is a type (``X: TypeAlias = "Order"``,
    ``type X = ...``, ``Id = NewType("Id", int)``; ``typing_name``: what a name is in ``typing``). A name that an import binds is one of
    them as soon as the module binds it to something else that can run, too (``except ImportError: load = slow``): these stand in the
    second part, with the import. An import outside any branch settles the name again. Not a name that the module defines: it is taken for what it is there."""
    found: set[str] = set()
    taken: set[str] = set()
    imported: dict[str, SyntaxNode] = {}
    again: set[str] = set()  # set to something else that can run, and no import has settled it since
    for statement, top in scope_statements(root):
        node = statement.child_by_field_name("definition") if statement.type == "decorated_definition" else statement
        if node is None:
            continue
        if node.type in _SCOPES:
            taken.add(name_text(node.child_by_field_name("name")))
        elif node.type in ("import_statement", "import_from_statement"):
            for named in node.children_by_field_name("name"):
                name = name_text(named.child_by_field_name("alias") or named).split(".", 1)[0]
                imported[name] = node
                if top:
                    again.discard(name)
        for name, stored in names_set_by(node):
            value, is_name = _value_of(stored), _is_other_name(stored, typing_name)
            if value is None:
                continue
            if is_name:
                found.add(name)
            if (is_name or value.type in _MAY_RUN) and not _is_made_of(value, name):
                again.add(name)
    again |= _bound_elsewhere(root, imported.keys() - again)
    bound = imported.keys()
    imported = {name: node for name, node in imported.items() if name in again - taken}
    return frozenset(found - bound - taken | imported.keys()), imported


#: What binds a name but an import, a def, a class and ``name = ...``.
_BINDS = Query(
    Language(tree_sitter_python.language()),
    """
    (global_statement (identifier) @by_a_function)
    (for_statement left: (_) @here)
    (named_expression name: (_) @here)
    (as_pattern_target (_) @here)
    (assignment left: [(pattern_list) (tuple_pattern) (list_pattern)] @here)
    """,
)


def _bound_elsewhere(root: SyntaxNode, names: Set[str]) -> set[str]:
    """Those of the module's *names* that a ``for``, a ``with``, a ``:=`` or an assignment to several binds, too, or a function that
    declares them ``global``."""
    found: set[str] = set()
    for how, targets in QueryCursor(_BINDS).captures(root).items() if names else ():
        for target in targets:
            hit = names & set(_BARE_NAME.findall(name_text(target)))
            if hit - found and (how == "by_a_function" or _at_module_scope(target)):
                found |= hit
    return found


def _at_module_scope(node: SyntaxNode) -> bool:
    parent = node.parent
    while parent is not None and parent.type not in _SCOPES:
        parent = parent.parent
    return parent is None


def _is_made_of(value: SyntaxNode, name: str) -> bool:
    """``load = cache(load)``: a call of it still runs what the name was before."""
    return name in _BARE_NAME.findall(name_text(value))


#: Values that can be called and are written with no name that says what they are; not ``None``, a number or a text.
_MAY_RUN = frozenset({"call", "lambda", "conditional_expression", "boolean_operator"})


def names_set_by(statement: SyntaxNode) -> Iterator[tuple[str, SyntaxNode]]:
    """(name, the node that sets it) for ``x = ...``, ``x: T = ...``, each of ``x = y = ...``, and ``type x = ...``."""
    node = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else statement
    while node is not None and node.type in ("assignment", "type_alias_statement"):
        left = _unwrap_type(node.child_by_field_name("left"))
        if left is not None and left.type == "identifier":
            yield name_text(left), node
        node = node.child_by_field_name("right")


def _value_of(node: SyntaxNode) -> SyntaxNode | None:
    """The value of an assignment, of ``a = b = value`` for both, without parentheses around it."""
    value = node.child_by_field_name("right")
    while value is not None and value.type == "assignment":
        value = value.child_by_field_name("right")
    return unparenthesized(value)


def _is_other_name(node: SyntaxNode, typing_name: Callable[[str], str | None]) -> bool:
    value = _value_of(node)
    if value is None:
        return False
    says_so = node.type == "type_alias_statement" or (node.child_by_field_name("type") is not None and _named_type(node) is not None)
    if value.type == "call":
        return typing_name(name_text(value.child_by_field_name("function"))) in MAKES_A_TYPE
    if value.type == "tuple":
        parts = [part for part in value.named_children if part.type != "comment"]
        return bool(parts) and all(part.type in ("identifier", "attribute") for part in parts)
    return says_so or bool(can_be(value)[0]) or value.type in ("attribute", "subscript") or _is_union(value)


def _type_alias(node: SyntaxNode) -> tuple[str, str] | None:
    """(name, type text) when an assignment or ``type`` statement makes a union type alias, else None."""
    found = _named_type(node)
    return (found[0], name_text(found[1])) if found is not None and _is_union(found[1]) else None


def _named_type(node: SyntaxNode) -> tuple[str, SyntaxNode] | None:
    """(name, value) of ``X = ...``, ``X: TypeAlias = ...`` or ``type X = ...``, the value without the parentheses that a long one stands in;
    None for any other target or annotation."""
    left, right, ann = (unparenthesized(_unwrap_type(node.child_by_field_name(f))) for f in ("left", "right", "type"))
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
