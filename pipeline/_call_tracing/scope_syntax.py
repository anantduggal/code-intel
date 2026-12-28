"""Call tracing: scope syntax."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from pipeline._call_tracing.model import PY_LANGUAGE, RawCall
from pipeline._call_tracing.type_text import _container_method_type, _element_type, _slices_to_itself, _subscript_type, _tuple_item
from pipeline.checker import Span
from pipeline.py_declared_types import can_be, name_text, out_of_a_table, param_annotations
from pipeline.py_declared_types import split_top_level as _split_top_level
from pipeline.py_declared_types import unparenthesized as _unparenthesized
from pipeline.py_field_links import set_on_a_type, use_of
from pipeline.py_reaching import reaching

if TYPE_CHECKING:
    from pipeline._call_tracing.callee_syntax import _Alias


@functools.cache
def _types_query(types: tuple[str, ...]) -> Any:
    from tree_sitter import Query

    puts = _PUT_STATEMENT if "expression_statement" in types else ""  # of all statements that are an expression only these
    return Query(PY_LANGUAGE, "[" + " ".join(f"({t})" for t in types if t != "expression_statement") + "] @n" + puts)


def _scope_nodes(root: Any, types: tuple[str, ...]) -> list[Any]:
    """The nodes of *types* below *root*, in source order (a node before the nodes it holds). A tree-sitter query
    finds them in C: a walk in Python of every node cost more, and each scope of a file was walked again."""
    from tree_sitter import QueryCursor

    keyed = [((n.start_byte, -n.end_byte), n) for n in QueryCursor(_types_query(types)).captures(root).get("n", [])]
    # The query's order is not the source's. Of two nodes that start together the longer is first; of two with one
    # span (``with_item`` and its ``as_pattern``), the outer one.
    keyed.sort(key=lambda item: item[0])
    found: list[Any] = []
    i = 0
    while i < len(keyed):
        j = i + 1
        while j < len(keyed) and keyed[j][0] == keyed[i][0]:
            j += 1
        run = [n for _, n in keyed[i:j] if n.id != root.id]
        found.extend(sorted(run, key=_depth) if len(run) > 1 else run)
        i = j
    return found


def _depth(node: Any) -> int:
    depth = 0
    while (node := node.parent) is not None:
        depth += 1
    return depth


def _own_nodes(root: Any, types: tuple[str, ...], fences: frozenset[str], found: list[Any] | None = None) -> list[Any]:
    """The nodes of *types* below *root* that no node of *fences* holds below *root*, in source order: what a walk of
    *root*'s children that never enters a fence meets, a fence itself included. *found*: ``_scope_nodes(root, ...)``
    for types that include these and the fences, when the caller has it. A fence comes before the nodes it holds, so
    its end tells which those are: climbing from each node costs a search from the file's root per step."""
    wanted = frozenset(types)
    own: list[Any] = []
    fenced = 0  # where the last fence ends
    for node in _scope_nodes(root, tuple(sorted(wanted | fences))) if found is None else found:
        kind = node.type
        if (kind in wanted or kind in fences) and node.start_byte >= fenced:
            if kind in wanted:
                own.append(node)
            if kind in fences:
                fenced = node.end_byte
    return own


def _made_for(own_id: str | None, raws: list[RawCall], postponed: bool = False) -> None:
    """*raws* stand in the decorators or the header of the def or class *own_id* (None: it has no node)."""
    for raw in raws:
        if own_id is None or own_id == raw.caller_node_id:
            continue
        if raw.as_value:
            raw.caller_node_id, raw.read_in = own_id, raw.caller_node_id
        else:
            raw.for_def, raw.postponed = own_id, postponed


_HELD = "\x1a"  # the name, in a step from a value to the next one (``stepped``)


def _itself(name: str) -> tuple[tuple[str, str], tuple[str, str]]:
    return ("alias", name), ("falsy", _pack(("alias", name)))


def _module_of(node: Any) -> Any:
    while node.parent is not None:
        node = node.parent
    return node


#: Where a name stands as a value that is only read: the parent node, and the field the name fills (None: any).
_READS = {
    "attribute": "object",
    "call": "function",
    "subscript": "value",
    "assignment": "right",
    "keyword_argument": "value",
    "argument_list": None,
    "return_statement": None,
    "yield": None,
    "await": None,
    "comparison_operator": None,
    "boolean_operator": None,
    "not_operator": None,
    "binary_operator": None,
    "conditional_expression": None,
    "interpolation": None,
    "if_statement": "condition",
    "while_statement": "condition",
    "assert_statement": None,
}


def _only_read(node: Any) -> bool:
    parent = node.parent
    part = _READS.get(parent.type, "")
    return part is None or (part != "" and parent.child_by_field_name(part) == node)


@functools.lru_cache(maxsize=64)
def _is_builtin(module: Any, name: str, *, reads: bool = False) -> bool:
    """Whether ``name`` can only be the builtin in this file: no star import, and it stands nowhere but as a decorator or
    where it is called."""
    if any(c.type == "wildcard_import" for stmt in _scope_nodes(module, ("import_from_statement",)) for c in stmt.children):
        return False
    return all(
        node.parent.type == "decorator"
        or (node.parent.type == "call" and node.parent.child_by_field_name("function") == node)
        or (reads and _builtin_read(node))
        for node in _named_at(module, name)
    )


#: Where a class is handed on as a value and no name is bound to another: ``Rex[str]``, ``{"port": str}``, ``def f(kind=str)``.
_GIVEN_TO = {"subscript": "subscript", "pair": "value", "default_parameter": "value", "typed_default_parameter": "value"}


def _builtin_read(node: SyntaxNode) -> bool:
    while node.parent is not None and node.parent.type in ("tuple", "list", "parenthesized_expression"):
        node = node.parent
    parent = node.parent
    if parent is None:
        return False
    given = _GIVEN_TO.get(parent.type)
    return _only_read(node) or parent.type == "type" or (given is not None and node in parent.children_by_field_name(given))


def _named_at(tree: Any, name: str) -> Iterator[Any]:
    """Every place in ``tree`` that names ``name`` itself: not a comment, a string, or an attribute of another object."""
    for found in re.finditer(rb"\b%s\b" % re.escape(name.encode()), tree.text):
        start = tree.start_byte + found.start()
        node = tree.descendant_for_byte_range(start, tree.start_byte + found.end())
        if node.type == "identifier" and not (node.parent.type == "attribute" and node.parent.child_by_field_name("attribute") == node):
            yield node


#: What can name something: a name, ``a.b`` (``self.work``, ``jobs.nightly``), the same in a ``case``, or a path written as text
#: (``"shop.cart.total"``, ``"shop.cart:total"``).
_VALUE_NODES = frozenset({"identifier", "attribute", "string", "dotted_name"})


_PATTERNS = frozenset({"case_pattern", "union_pattern", "dict_pattern", "keyword_pattern"})


def _asked_for(path: Any, source_node_id: str, file_path: str, enclosing_class_id: str | None) -> Iterator[RawCall]:
    """What ``case lib.LIMIT`` and ``case Order(...)`` name, ``lib`` and ``lib.LIMIT``. A ``case`` with one name alone binds it, and an import's
    names have links of their own."""
    parts = path.named_children
    if path.parent.type != "class_pattern" and (path.parent.type not in _PATTERNS or len(parts) == 1):
        return
    for n, part in enumerate(parts):
        yield RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=name_text(part),
            call_line=part.start_point[0] + 1,
            call_type="attribute" if n else "simple",
            arg_count=0,
            receiver=".".join(map(name_text, parts[:n])) or None,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
            as_value=True,
            at=(part.start_point[0] + 1, part.start_point[1]),
        )


#: What of a node binds a name, or says what a name belongs to: no use of anything else that has this name. None: every child.
_BINDS = {
    "function_definition": "name",
    "class_definition": "name",
    "default_parameter": "name",
    "typed_default_parameter": "name",
    "keyword_argument": "name",
    "named_expression": "name",
    "assignment": "left",
    "augmented_assignment": "left",
    "for_statement": "left",
    "for_in_clause": "left",
    "as_pattern": "alias",
    "attribute": "attribute",
    "parameters": None,
    "lambda_parameters": None,
    "typed_parameter": None,
    "as_pattern_target": None,
    "pattern_list": None,
    "tuple_pattern": None,
    "list_pattern": None,
    "list_splat_pattern": None,
    "dictionary_splat_pattern": None,
    "delete_statement": None,
    "global_statement": None,
    "nonlocal_statement": None,
    "aliased_import": None,
    "dotted_name": None,
    "keyword_pattern": None,
    "splat_pattern": None,
    "concatenated_string": None,  # a part of a longer text is no path
}


#: What a written type is made of, and what a class is based on.
_IN_TYPES = frozenset(
    {
        "attribute",
        "subscript",
        "generic_type",
        "type_parameter",
        "union_type",
        "member_type",
        "constrained_type",
        "binary_operator",
        "list",
        "tuple",
        "parenthesized_expression",
    }
)


class _Stands:
    """What a walk stands in, as it goes from the top down: ``type`` in a written type, ``base`` where a class names what it is based on, and
    not in the parts of these that are read (``Query(1)`` in ``Annotated[int, Query(1)]``). Handed down, for to climb from each name through all
    that holds it takes a sum of 10,000 texts 10,000 steps for each of them, and each step searches from the top of the file."""

    def __init__(self, start: Any) -> None:
        self._spans: list[tuple[int, str]] = []  # where each part ends that the walk stands in, and what it is
        around = start.parent.type if start.parent is not None else ""
        if around == "type" or (around == "class_definition" and start.type == "argument_list"):
            self._spans.append((start.end_byte, "type" if around == "type" else "base"))

    def enter(self, node: Any, kind: str) -> str:
        spans = self._spans
        if not spans and kind != "type":
            return ""
        while spans and node.start_byte >= spans[-1][0]:
            spans.pop()
        if kind == "type":
            spans.append((node.end_byte, "type"))
        elif spans and spans[-1][1]:
            if kind == "subscript" and spans[-1][1] == "base":  # ``Base`` and not ``T`` of ``class Cart(Base[T])``
                spans += [(node.end_byte, ""), (node.child_by_field_name("value").end_byte, "base")]
            elif kind not in _IN_TYPES and kind not in _VALUE_NODES and kind != "argument_list":  # that of the bases: any other is a call's
                spans.append((node.end_byte, ""))
        return spans[-1][1] if spans else ""


def _is_read(node: Any, stands_in: str) -> bool | None:
    """Whether the name, ``a.b`` or text that *node* is gets read where it stands; False where it is set (``lib.LIMIT = 9``). None where
    another link says it already, what a call calls, a written type, an import, and where the name is bound. *stands_in*: ``_Stands``."""
    parent = node.parent
    binds = _BINDS.get(parent.type, "")
    if binds is None or (binds and parent.child_by_field_name(binds) == node):
        return False if node.type == "attribute" else None
    if parent.type in ("call", "list_splat"):  # after a star at the front of a list the parser takes ``*go`` for what is called
        call, called = (parent, node) if parent.type == "call" else (parent.parent, parent)
        if call.type == "call" and call.child_by_field_name("function") == called:
            return None
    if parent.type == "type" and set_on_a_type(node) is not None:
        return False
    return None if stands_in == "type" else True


def _is_set_alone(node: Any) -> bool:
    """Whether the bare name is set by a statement or by ``:=``: not a parameter, not a name of its own scope in a comprehension."""
    if node.type != "identifier":
        return False
    child, parent = node, node.parent
    while parent.type in _TARGET_GROUPS:
        child, parent = parent, parent.parent
    by = _STORE_FIELDS.get(parent.type) or ("name" if parent.type == "named_expression" else None)
    around = parent if parent.type == "named_expression" else None
    while around is not None and around.type not in ("block", "module"):
        if around.type == "lambda":  # ``:=`` in a lambda is the lambda's own
            return False
        around = around.parent
    return parent.type == "delete_statement" or (by is not None and parent.child_by_field_name(by) == child and bool(use_of(node).value))


def _path_in(string: Any) -> str | None:
    """The name that a string is, whole, or the path, in one of the two forms that ``pkgutil.resolve_name`` reads: ``"shop.cart.total"``,
    or ``"shop.cart:total"`` with a colon after the module. With the colon, a call may stand behind it: ``"shop.web:create_app('prod')"``, as
    WSGI servers write a factory (Gunicorn's settings, ``wsgi_app``)."""
    parts = string.named_children
    if len(parts) != 3 or parts[1].type != "string_content":
        return None
    text = name_text(parts[1])
    path, _, call = text.partition("(")
    if ":" in path and call.endswith(")"):
        text = path
    parts = text.replace(":", ".", 1).split(".")
    return text if all(part.isidentifier() for part in parts) else None


def _told(string: Any) -> str | None:
    """``shop`` for a string that is an argument of a call of a method of it: ``shop.call_method("_render", context)``."""
    holder = string.parent if string.parent.type != "keyword_argument" else string.parent.parent
    call = holder.parent if holder is not None and holder.type == "argument_list" else None
    function = call.child_by_field_name("function") if call is not None and call.type == "call" else None
    owner = function.child_by_field_name("object") if function is not None and function.type == "attribute" else None
    return name_text(owner) if owner is not None and owner.type == "identifier" else None


_SCOPE_NODES = frozenset({"function_definition", "class_definition", "lambda"})


def _value_alternatives(value: Any | None, kept: bool | None = None) -> list[tuple[Any, bool]]:
    """The values an expression may be, ``None`` aside: each branch of ``a if c else b``, ``b`` of ``(x := b)``, ``a`` of ``a or b``
    where it is truthy, else ``b``, ``a`` of ``a and b`` where it is falsy, else ``b``; the expression itself otherwise. Each
    with whether it is that only when it is falsy. ``kept``: of these the truthy ones, or the falsy ones, alone."""
    value = _unparenthesized(value)
    if value is None or value.type == "none":
        return []
    if value.type == "conditional_expression":
        return [v for branch in (value.named_children[0], value.named_children[-1]) for v in _value_alternatives(branch, kept)]
    if value.type == "boolean_operator":
        settles = value.child_by_field_name("operator").type == "or"  # the left side is the value when it is truthy, for ``and`` falsy
        left = [] if kept is (not settles) else _value_alternatives(value.child_by_field_name("left"), settles)
        return [*left, *_value_alternatives(value.child_by_field_name("right"), kept)]
    if value.type == "named_expression":
        return _value_alternatives(value.child_by_field_name("value"), kept)
    return [(value, kept is False)]


def _alternative_hints(value: Any | None, hint_of: Callable[[Any], tuple[str, str] | None]) -> list[tuple[str, str] | None]:
    """The hint of each value that an expression may be (``_value_alternatives``), ``falsy`` for one that it is only when falsy."""
    return [_as_falsy(hint_of(each), falsy) for each, falsy in _value_alternatives(value)]


def _as_falsy(hint: tuple[str, str] | None, falsy: bool) -> tuple[str, str] | None:
    return ("falsy", _pack(hint)) if falsy and hint is not None else hint


#: The builtin type of a value that is written out.
_WRITTEN_OUT = {
    "true": "bool",
    "false": "bool",
    "not_operator": "bool",
    "integer": "int",
    "float": "float",
    "string": "str",
    "concatenated_string": "str",
    "list": "list",
    "dictionary": "dict",
    "tuple": "tuple",
    "expression_list": "tuple",
    "set": "set",
    "list_comprehension": "list",
    "dictionary_comprehension": "dict",
    "set_comprehension": "set",
    "generator_expression": "Generator",
}


_BUILT_IN = frozenset({"builtin", "filled", "holding"})  # the hints of these values


_NOTHING = ("builtin", "None")  # what a place of a tuple holds where ``None`` is written


def _type_holding(kind: str, number: int) -> str:
    """The type of a container, a number for each type of what is in it: ``list[0]``, ``dict[0, 1]``, ``tuple[0, 1, 2]``."""
    return f"{kind}[{', '.join(map(str, range(number)))}]"


def _holding(type_text: str, held: Iterable[tuple[str, str] | None]) -> tuple[str, str]:
    """``holding`` ``<type>|<hints>``: a container that the code writes out or fills; a number in the type stands for the hint at that
    place."""
    return "holding", f"{type_text}|{_joined(hint or _UNTYPED for hint in held)[1]}"


def _held(holding: str) -> tuple[str, list[tuple[str, str]]]:
    """The type of a ``holding`` and the hints that its numbers stand for."""
    type_text, _, packed = holding.partition("|")
    return type_text, _options(("one_of", packed))


def _parts(hint: tuple[str, str]) -> list[tuple[str, str]]:
    return _options(hint) if hint[0] == "one_of" else [hint]


#: What a method of a list, a set or a dict puts into it: which of its arguments, and whether that is one element or holds them.
_PUTS = {
    "append": ((-1, False),),
    "add": ((-1, False),),
    "insert": ((-1, False),),
    "extend": ((-1, True),),
    "setdefault": ((0, False), (1, False)),
    "update": ((-1, True),),
}


#: ``xs.append(value)``: one statement in thirty, and the search leaves out the others.
_PUT_STATEMENT = (
    " ((expression_statement (call function: (attribute object: (identifier) attribute: (identifier) @method))) @n (#any-of? @method "
    + " ".join(f'"{name}"' for name in _PUTS)
    + "))"
)


def _free_of(hint: tuple[str, str] | None, loops: Mapping[str, tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint without the names in ``loops``: each replaced by what it is. None where that is unknown."""
    if hint is None:
        return None
    how, text = hint
    if how in ("alias", "name"):
        return loops.get(text, hint)
    if how in ("constructor", "call_attr", "classref"):
        head, _, attr = text.partition(".")
        if head not in loops:
            return hint
        base = loops[head]
        return ("returns_of", f"{attr}|{_pack(base)}") if how == "call_attr" and base is not None and "." not in attr else None
    return _with_inner(hint, lambda inner: _free_of(inner, loops))


def _with_inner(hint: tuple[str, str], change: Callable[[tuple[str, str]], tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint with each one that it is made of changed; None where a step is left without what it is taken on."""
    how, text = hint
    if how == "one_of":
        return _one_of(map(change, _options(hint)))
    if how == "holding":
        type_text, held = _held(text)
        return _holding(type_text, map(change, held))
    if how not in ("elem", "item", "falsy", "lambda", "not_instance", "attr_of", "item_of", "returns_of") and how not in _STEPLESS:
        return hint
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy", "lambda") else text.partition("|")
    inner = change(_unpack(packed))
    return (how, f"{step}{bar}{_pack(inner)}") if inner is not None else None


def _place_of_each(items: Sequence[SyntaxNode]) -> list[int | None]:
    """The place of each target in what is unpacked: None behind a star, which takes any number (``*_, x = t``)."""
    stars = [n for n, item in enumerate(items) if item.type == "list_splat_pattern"]
    return [n if not stars or n < stars[0] else None for n in range(len(items))]


def _bare_call(node: Any | None) -> tuple[bytes | None, list[Any]]:
    """(name, positional arguments) of a call to a bare name with an argument list (``zip(a, b)``); else (None, [])."""
    if node is None or node.type != "call":
        return None, []
    fn, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if fn is None or fn.type != "identifier" or arguments is None or arguments.type != "argument_list":
        return None, []
    return fn.text, [a for a in arguments.named_children if a.type not in _NOT_POSITIONAL]


_NOT_POSITIONAL = frozenset({"keyword_argument", "list_splat", "dictionary_splat", "comment"})


def _unknown_names(target: Any | None) -> list[tuple[Any, tuple[str, str] | None]]:
    """Every name ``target`` binds (``x``, ``k, v``, ``(a, (b, c))``), each with no known type."""
    if target is None:
        return []
    if target.type == "identifier":
        return [(target, None)]
    return [n for c in target.named_children for n in _unknown_names(c)] if target.type in _TARGET_GROUPS else []


def _param_names(params: Any | None) -> Iterator[str]:
    """The names a parameter list binds: plain, defaulted, typed, ``*args`` and ``**kwargs``."""
    for p in params.named_children if params is not None else ():
        ident = p if p.type == "identifier" else p.child_by_field_name("name")
        if ident is None:
            star = next((c for c in p.named_children if c.type.endswith("splat_pattern")), p)  # ``*args: int``: a level down
            ident = next((c for c in star.named_children if c.type == "identifier"), None)
        if ident is not None and ident.type == "identifier":
            yield ident.text.decode("utf-8", errors="replace")


_COMPREHENSIONS = frozenset({"list_comprehension", "set_comprehension", "dictionary_comprehension", "generator_expression"})


_INNER_SCOPES = _COMPREHENSIONS | {"lambda"}  # scopes inside a function whose names hide the function's


_TARGET_GROUPS = frozenset(
    {
        "pattern_list",
        "tuple_pattern",
        "list_pattern",
        "list_splat_pattern",
        "parenthesized_expression",
        "as_pattern_target",
        "expression_list",
    }
)


_SEP, _SUB = "\x1f", "\x1e"  # pack several hints / a nested hint into one hint text


_ESC = "\x1b"  # stands before a ``_SEP`` that belongs to one of several packed hints


def _pack(hint: tuple[str, str]) -> str:
    return f"{hint[0]}{_SUB}{hint[1]}"


def _unpack(text: str) -> tuple[str, str]:
    how, _, rest = text.partition(_SUB)
    return how, rest


# Hints for a receiver expression (``_receiver_expr_hint``), resolved by ``_ClassResolver._chain_class``
_CHAIN_HOWS = frozenset({"name", "attr_of", "item_of", "slice_of", "returns_of", "await_of", "called"})


_STEPLESS = frozenset({"slice_of", "await_of", "called"})  # chain steps with no attribute or method name


#: Functions that give a task or future of the awaitable that is their first argument, and the one that awaits all its arguments and
#: gives the list of their results in order (the documentation of ``asyncio``, "Coroutines and Tasks").
_HAND_ON = frozenset({"asyncio.create_task", "asyncio.ensure_future", "asyncio.shield", "asyncio.wait_for"})


_GATHER = "asyncio.gather"


_MAY_HAND_ON = frozenset(name.rpartition(".")[2] for name in (*_HAND_ON, _GATHER))


def _handed(hint: tuple[str, str], change: Callable[[tuple[str, str]], tuple[str, str] | None]) -> tuple[str, str]:
    """A ``handed`` hint with each hint in it changed, an unknown one where that gives none."""

    def changed(part: tuple[str, str]) -> tuple[str, str]:
        if part == _UNTYPED:
            return part
        return ("each", _pack(changed(_unpack(part[1])))) if part[0] == "each" else change(part) or _UNTYPED

    return "handed", _joined(map(changed, _options(hint)))[1]


def _sent_hint(node: SyntaxNode) -> tuple[str, str] | None:
    """``yield a``: what is sent in, S of the ``Generator[Y, S, R]`` or ``AsyncGenerator[Y, S]`` that the def around it is declared
    to return (the documentation of ``typing``). None for ``yield from``."""
    around = node.parent
    while around is not None and around.type not in _SCOPE_NODES:
        around = around.parent
    ret = around.child_by_field_name("return_type") if around is not None and around.type == "function_definition" else None
    m = re.match(r"^(?:[\w.]*\.)?(?:Async)?Generator\[(.*)\]$", name_text(ret).strip().strip("'\""), re.DOTALL) if ret is not None else None
    args = _split_top_level(m[1]) if m is not None and not any(c.type == "from" for c in node.children) else []
    return ("sent", args[1]) if len(args) > 1 else None


_SYNC_CONTEXT_METHODS = ("__enter__", "__exit__")


_ASYNC_CONTEXT_METHODS = ("__aenter__", "__aexit__")


def _context_manager_methods(item: SyntaxNode) -> tuple[str, str]:
    statement = item.parent
    while statement is not None and statement.type != "with_statement":
        statement = statement.parent
    if statement is not None and any(child.type == "async" for child in statement.children):
        return _ASYNC_CONTEXT_METHODS
    return _SYNC_CONTEXT_METHODS


_REGISTRY_KEYS = frozenset({"string", "concatenated_string", "integer", "float", "unary_operator", "true", "false", "none", "tuple"})


def _above_hint(call: SyntaxNode) -> tuple[str, str] | None:
    """``super().f(...)`` and ``Base.f(self, ...)`` with a base of the class around it: ``f`` of a class above, called on the method's own
    object (``above``: the name of the class around, and of the base where one is named). ``__new__`` is ``call_hint``'s."""
    called = call.child_by_field_name("function")
    obj = called.child_by_field_name("object") if called is not None and called.type == "attribute" else None
    name = name_text(called.child_by_field_name("attribute")) if called is not None and obj is not None else "__new__"
    if obj is None or name == "__new__":
        return None
    inner = obj.child_by_field_name("function") if obj.type == "call" else None
    by_super = inner is not None and inner.type == "identifier" and inner.text == b"super"
    given = call.child_by_field_name("arguments")
    on_self = given is not None and bool(given.named_children) and given.named_children[0].text == b"self"
    if not by_super and not (on_self and obj.type in ("identifier", "attribute")):
        return None
    names: list[str] = []
    bases: list[str] = []
    around = call.parent
    while around is not None:
        if around.type == "class_definition" and not names:
            written = around.child_by_field_name("superclasses")
            bases = [
                name_text(c.child_by_field_name("value") if c.type == "subscript" else c)
                for c in (written.named_children if written else ())
            ]
        if around.type == "class_definition" or (around.type == "function_definition" and names):
            names.insert(0, name_text(around.child_by_field_name("name")))
        around = around.parent
    if not names or not (by_super or name_text(obj) in bases):
        return None
    return "returns_of", f"{name}|{_pack(('above', '.'.join(names) + ('' if by_super else f'|{name_text(obj)}')))}"


def _chain_parts(how: str, text: str) -> tuple[str, tuple[str, str]]:
    """(step name, base hint) of a chain hint (``_STEPLESS`` ones have no name)."""
    if how in _STEPLESS:
        return "", _unpack(text)
    step, _, packed = text.partition("|")
    return step, _unpack(packed)


def _bind_chain_names(hint: tuple[str, str], bind: Any) -> tuple[str, str] | None:
    """Replace the name at the head of a chain hint by ``bind(name)`` (None if unknown); ``self``/``cls`` stay."""
    how, text = hint
    if how == "name":
        return hint if text in ("self", "cls") else bind(text)
    if how == "one_of":
        parts = [_bind_chain_names(part, bind) for part in _options(hint)]
        return _one_of(None if part is not None and part[0] == "classref" else part for part in parts)
    if how == "falsy":
        return _as_falsy(_bind_chain_names(_unpack(text), bind), falsy=True)
    if how == "lambda":
        made = _bind_chain_names(_unpack(text), bind)
        return (how, _pack(made)) if made is not None else None
    if how == "handed":
        return _handed(hint, lambda part: _bind_chain_names(part, bind))
    if how not in _CHAIN_HOWS:
        return hint
    step, base = _chain_parts(how, text)
    bound = _bind_chain_names(base, bind)
    if bound is None:
        return None
    if bound[0] == "classref":  # a name of the module, so this is a longer one: ``shop.views``, and ``shop.views.View()`` calls it
        called = "call_attr" if "." in bound[1] else "constructor", bound[1]
        return {
            "attr_of": ("classref", f"{bound[1]}.{step}"),
            "returns_of": ("call_attr", f"{bound[1]}.{step}"),
            "called": called,
            "item_of": ("item_of", f"{step}|{_pack(bound)}"),
        }.get(how)
    return (how, _pack(bound) if how in _STEPLESS else f"{step}|{_pack(bound)}")


#: Statements that may store into ``self.x``, and the field that holds the target.
_STORE_FIELDS = {"assignment": "left", "augmented_assignment": "left", "for_statement": "left", "as_pattern": "alias"}


#: Where an attribute stands that is set or deleted; of a group of targets (``a.x, b.y = pair``) each does.
_MAY_SET = (
    frozenset(_STORE_FIELDS)
    | _TARGET_GROUPS
    | {
        "for_in_clause",
        "delete_statement",
        "expression_list",
        "as_pattern_target",
        "tuple",
        "list",
        "parenthesized_expression",
    }
)


_TAKES = frozenset({"elem", "item", "item_of", "slice_of", "returns_of"})  # steps that can take something out of a container


def _taken(hint: tuple[str, str]) -> tuple[str, str] | None:
    """What a step takes out of a container that the code writes out or fills (``holding``), as a declared type has it: ``for x in
    xs``, ``xs[0]``, ``d.values()``. None for any other hint."""
    how, text = hint
    if how not in _TAKES:
        return None
    step, bar, packed = ("", "", text) if how in _STEPLESS or how == "elem" else text.partition("|")
    first = _unpack(packed)
    base = _taken(first) or first
    if base[0] == "one_of" and any(part[0] == "holding" for part in _options(base)):
        return _one_of(_simplest((how, f"{step}{bar}{_pack(part)}")) for part in _options(base))
    if base[0] != "holding":
        return None
    type_text, held = _held(base[1])
    if how in ("elem", "item_of") and type_text.startswith("tuple["):  # which of them is not said
        found = _one_of(part for part in held if part != _NOTHING)
        return _out_of_a_table(found) if found is not None else _UNTYPED
    found = {
        "elem": lambda: _element_type(type_text),
        "item": lambda: _tuple_item(type_text, int(step)),
        "item_of": lambda: _subscript_type(type_text),
        "slice_of": lambda: type_text if _slices_to_itself(type_text) else None,
        "returns_of": lambda: _container_method_type(type_text, step),
    }[how]()
    if found is None:
        return None
    if not found.isdigit():
        return "holding", f"{found}|{base[1].partition('|')[2]}"
    return held[int(found)] if how == "item" and base == first else _out_of_a_table(held[int(found)])  # ``a, b = Cart, Box`` is no table


def _out_of_a_table(hint: tuple[str, str]) -> tuple[str, str]:
    """A value that a step takes out of a list or a dict: a class or a def is marked as such, one in a pair that stands there, too."""
    if hint[0] in ("one_of", "holding"):
        return _with_inner(hint, _out_of_a_table) or hint
    return (hint[0], out_of_a_table(hint[1])) if hint[0] == "classref" else hint


def _simplest(hint: tuple[str, str]) -> tuple[str, str]:
    return _taken(hint) or hint


def _named_first(hint: tuple[str, str]) -> str | None:
    """The first name that a call or a chain is written with: ``shop`` of ``shop.views.View()``."""
    return hint[1].partition(".")[0] if hint[0] in ("constructor", "call_attr") else _chain_head(hint)


def _chain_head(hint: tuple[str, str]) -> str | None:
    """The name a chain hint starts from (``cart`` in ``cart.first.total()``), or None."""
    while hint[0] in _CHAIN_HOWS and hint[0] != "name":
        hint = _chain_parts(*hint)[1]
    return hint[1] if hint[0] == "name" else None


_UNTYPED = ("unknown", "")  # among several values, one that nobody can type


def _one_of(hints: Iterable[tuple[str, str] | None]) -> tuple[str, str] | None:
    """What may be any of several values, unknown ones (None) among them; None when nothing is known of any."""
    parts = {part for hint in hints for part in (_options(hint) if hint is not None and hint[0] == "one_of" else [hint or _UNTYPED])}
    if parts <= {_UNTYPED}:
        return None
    return next(iter(parts)) if len(parts) == 1 else _joined(sorted(parts))


def _joined(parts: Iterable[tuple[str, str]]) -> tuple[str, str]:
    return "one_of", _SEP.join(_pack(part).replace(_ESC, _ESC + "0").replace(_SEP, _ESC + "1") for part in parts)


def _options(one_of: tuple[str, str]) -> list[tuple[str, str]]:
    return [_unpack(part.replace(_ESC + "1", _SEP).replace(_ESC + "0", _ESC)) for part in one_of[1].split(_SEP)]


def _rebinding(name: str, hint: tuple[str, str]) -> tuple[str, str] | None:
    """``hint`` as a chain on ``name`` when it is a value computed from ``name`` itself (``x.f(...)``, which the
    collector records as ``call_attr`` ``x.f``; ``x.b``; ``x[k]``; ``await x.f()``, ``with x.f() as x``), else None."""
    how, text = hint
    if how == "call_attr" and text.count(".") == 1 and text.split(".", 1)[0] == name:
        return ("returns_of", f"{text.split('.', 1)[1]}|{_pack(('name', name))}")
    if how not in _CHAIN_HOWS or how == "name" or _chain_head(hint) == name:
        return hint if how in _CHAIN_HOWS and _chain_head(hint) == name else None
    step, base = _chain_parts(how, text)
    inner = _rebinding(name, base)
    return (how, _pack(inner) if how in _STEPLESS else f"{step}|{_pack(inner)}") if inner is not None else None


#: What _collect_receiver_hints reads, and where it stops: nested scopes and comprehensions.
_HINT_TYPES = (
    "expression_statement",
    "assignment",
    "for_statement",
    "decorated_definition",
    "augmented_assignment",
    "named_expression",
    "as_pattern",
)


_HINT_FENCES = _SCOPE_NODES | _COMPREHENSIONS


#: What binds a name in the scope it stands in (Python reference, 4.2.1), but for parameters, and where the search stops: nested
#: scopes, and imports (read whole).
_LOCAL_BINDING_TYPES = (
    "function_definition",
    "class_definition",
    "assignment",
    "augmented_assignment",
    "for_statement",
    "as_pattern",
    "named_expression",
    "global_statement",
    "nonlocal_statement",
    "import_statement",
    "import_from_statement",
    "delete_statement",
    "type_alias_statement",
    "case_clause",
)


_LOCAL_BINDING_FENCES = _COMPREHENSIONS | {
    "function_definition",
    "class_definition",
    "lambda",
    "import_statement",
    "import_from_statement",
}


_TARGETS = _TARGET_GROUPS | {"tuple", "list", "list_splat"}  # after ``as`` and ``del`` the parser takes targets for values


_IMPORTS = ("import_statement", "import_from_statement")


_DECLARATIONS = ("global_statement", "nonlocal_statement")


def _collect_local_bindings(func_node: Any, found: list[Any] | None = None) -> tuple[frozenset[str], frozenset[str]]:
    """Names a function binds in its own scope: (non-import bindings, import bindings).

    Python makes a name bound anywhere in a function body local to the whole body
    (unless declared ``global``/``nonlocal``), so a bare call to it can never mean a
    module-level symbol. Bindings: parameters and what ``_LOCAL_BINDING_TYPES`` names. Nested scopes are not entered.
    """
    names, imports, declared = _body_bindings(func_node.child_by_field_name("body"), found)
    names.update(_param_names(func_node.child_by_field_name("parameters")))
    return frozenset(names - declared), frozenset(imports - declared)


def _body_bindings(body: Any | None, found: list[Any] | None) -> tuple[set[str], set[str], set[str]]:
    """What the statements of a scope's body bind: (names, imports, the names they declare ``global`` or ``nonlocal``)."""
    names: set[str] = set()
    imports: set[str] = set()
    declared: set[str] = set()
    for node in _binding_nodes(body, found) if body is not None else ():
        (imports if node.type in _IMPORTS else declared if node.type in _DECLARATIONS else names).update(_names_bound_by(node))
    return names, imports, declared


def _binding_nodes(body: Any, found: list[Any] | None) -> list[Any]:
    """The nodes that bind a name in the scope of *body*. ``:=`` in a comprehension binds outside it, and so does one in the head of a
    function or a class inside: default values and bases are read where it stands."""
    own = _own_nodes(body, _LOCAL_BINDING_TYPES, _LOCAL_BINDING_FENCES, found)
    walrus = found if found is not None else _scope_nodes(body, ("named_expression",))
    return [n for n in own if n.type != "named_expression"] + [n for n in walrus if n.type == "named_expression" and _runs_in(n, body)]


def _runs_in(node: Any, body: Any) -> bool:
    """Whether *node* runs in the scope of *body*, and not in the body of a function or a class inside."""
    while (parent := node.parent) is not None and node.id != body.id:
        if parent.type in _SCOPE_NODES and parent.id != body.id:
            inner = parent.child_by_field_name("body")
            if inner is not None and inner.id == node.id:
                return False
        node = parent
    return True


def _names_bound_by(node: Any) -> set[str]:
    """The names that a node of ``_LOCAL_BINDING_TYPES`` binds; those that a declaration names."""
    kind = node.type
    if kind in _IMPORTS:
        named = [n.child_by_field_name("alias") or n for n in node.children_by_field_name("name")]
        return {name_text(n).split(".", 1)[0] for n in named}
    if kind == "case_clause":
        return {name_text(n) for pattern in node.children if pattern.type == "case_pattern" for n in _captures(pattern)}
    if kind in _DECLARATIONS or kind == "delete_statement":
        targets = node.named_children
    elif kind == "type_alias_statement":
        targets = _scope_nodes(node.child_by_field_name("left"), ("identifier",))[:1]
    else:
        targets = [node.child_by_field_name(at) for at in ("left", "name", "alias")]
    names: set[str] = set()
    while targets:
        target = targets.pop()
        if target is not None and target.type == "identifier":
            names.add(name_text(target))
        elif target is not None and target.type in _TARGETS:
            targets.extend(target.named_children)
    return names


def _captures(pattern: Any) -> Iterator[Any]:
    """The names a pattern of ``case`` binds: ``x``, ``*x``, ``**x``, ``K(a=x)`` and ``... as x``, not the class ``K`` or a value ``a.b``."""
    for node in _scope_nodes(pattern, ("dotted_name", "splat_pattern", "as_pattern")):
        last = node.named_children[-1] if node.named_children else None  # ``*_`` has none
        if (
            last is not None
            and last.type == "identifier"
            and (node.type != "dotted_name" or (len(node.named_children) == 1 and node.parent.type in ("case_pattern", "keyword_pattern")))
        ):
            yield last


def _given_to(node: Any, name: str) -> Any:
    """The expression that an assignment or ``:=`` gives to *name*; None where no single one stands there (``a, b = pair``)."""
    if node.type == "named_expression":
        around = node.parent
        # the parser reads ``run := a if c else b`` as ``(run := a) if c else b``, which has the brackets around it where it is meant
        if around is not None and around.type == "conditional_expression" and around.start_byte == node.start_byte:
            return around
        return node.child_by_field_name("value")
    if node.type != "assignment":
        return None
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None or left.type == "identifier":
        return right
    if right.type not in ("expression_list", "tuple", "list"):
        return None
    targets, values = ([c for c in side.named_children if c.type != "comment"] for side in (left, right))
    if len(targets) != len(values) or any(c.type in ("list_splat_pattern", "list_splat") for c in (*targets, *values)):
        return None
    return next(
        (value for target, value in zip(targets, values, strict=True) if target.type == "identifier" and name_text(target) == name), None
    )


#: Every node type _collect_local_bindings, _collect_receiver_hints and _collect_local_aliases read, and the scopes they
#: stay out of: one query of a def's body serves the three.
_SCOPE_READS = tuple(dict.fromkeys(_LOCAL_BINDING_TYPES + _HINT_TYPES + tuple(sorted(_HINT_FENCES))))


class _Binding(NamedTuple):
    """One place that binds a name. ``values``: the plain names and attributes that it can hold from there on (``_can_be``)."""

    at: int
    block: tuple[int, int]  # the span of the block it stands in
    values: tuple[Any, ...] = ()
    sure: bool = False  # it holds the one value, and nothing else
    always: bool = True  # whoever passes the statement has it


def _by_their_words(values: Iterable[Any]) -> list[list[Any]]:
    """Expressions that are written alike, together: each says one thing, unless a name in it has another type from place to place."""
    found: dict[str, list[Any]] = {}
    for value in values:
        found.setdefault(name_text(value), []).append(value)
    return list(found.values())


#: What runs later than what stands around it: the block of a function, a lambda but its parameters, a generator.
_RUN_LATER = frozenset({"function_definition", "lambda", "generator_expression"})


#: What reads something after one of its blocks: ``while`` its condition, ``try`` what stands behind ``except``.
_BLOCK_FIRST = frozenset({"while_statement", "try_statement"})


def _aliases_in_class(body: Any, aliases: dict[str, _Alias]) -> dict[str, _Alias]:
    """Those that the *body* of a class in the function reads: not a name that it binds itself."""
    if not aliases or body is None:
        return aliases
    names, imports, _ = _body_bindings(body, None)
    return {name: alias for name, alias in aliases.items() if name not in names | imports}


def _on_top_of(block: Any) -> _Binding:
    """What a parameter, the target of a ``for`` or the name behind ``as`` is: bound where the block begins."""
    return _Binding(block.start_byte - 1, (block.start_byte, block.end_byte))


def _places(node: Any, body: Any, name: str) -> list[_Binding]:
    """Where a node of ``_LOCAL_BINDING_TYPES`` binds *name*, and to what. A declaration without a value (``x: int``) does not."""
    kind = node.type
    if kind == "assignment" and node.child_by_field_name("right") is None:
        return []
    values, sure = can_be(_given_to(node, name))
    here = _Binding(node.start_byte, _enclosing_block(node, body), tuple(values), sure, always=kind != "named_expression")
    head = node
    while kind == "as_pattern" and head.type not in ("with_statement", "except_clause"):
        head = head.parent
    if head.type not in ("with_statement", "except_clause", "for_statement", "case_clause"):
        return [here]
    on_top = [_on_top_of(c) for c in head.children if c.type == "block"][:1]  # the first: a ``for`` has none behind ``else``
    return [here, *on_top] if head.type == "with_statement" else on_top


def _enclosing_block(node: Any, body: Any) -> tuple[int, int]:
    """The span of the innermost ``block`` around *node* below *body*, else *body*'s span."""
    parent = node.parent
    while parent is not None and parent.id != body.id:
        if parent.type == "block":
            return (parent.start_byte, parent.end_byte)
        parent = parent.parent
    return (body.start_byte, body.end_byte)


def _count_call_args(call_node: Any) -> int:
    """Count arguments in a call expression from tree-sitter AST."""
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return 0
    return len(args_node.named_children)


def _place(call: RawCall) -> dict[str, Any]:
    """``call_at``: [line, column] where the name of the call begins, as it is written there (an alias has its own). ``call_line`` is
    where the whole call begins, which two calls on one line, or in one chain, have in common."""
    return {"call_at": list(call.call_at)} if call.call_at is not None else {}


def _build_edge_metadata(call: RawCall, resolution_tier: str) -> dict[str, Any]:
    """Build standard metadata dict for a CALLS edge.

    Centralizes metadata construction so all resolution tiers produce
    consistent fields: call_line, resolution_tier, call_type, arg_count,
    is_method, source_line.
    """
    meta: dict[str, Any] = {
        "call_line": call.call_line,
        "resolution_tier": resolution_tier,
        "call_type": call.call_type,
        "arg_count": call.arg_count,
        "is_method": call.call_type != "simple",
        "source_line": call.call_line,
    }
    meta |= _place(call)
    if call.via_alias:
        meta["via_alias"] = call.via_alias
    if call.caller_node_id.endswith(f":{NodeKind.FILE}"):
        meta["caller_scope"] = "module"
    elif call.caller_node_id.endswith(f":{NodeKind.CLASS}"):
        meta["caller_scope"] = "class_body"
    return meta


_NO_TYPE = ("", "")  # a guard that decides the receiver has no known type here


def _ordinary_set_before(around: Any, child: Any, expr: bytes) -> bool:
    """Whether ``around`` may set expr, or the name it starts from, before it runs its part ``child``: in a statement above, in a ``with``
    or a condition, and anywhere in a loop, as a round before may have done it. The other branches of an ``if`` or ``match`` do not run."""
    names = {expr, expr.split(b".", 1)[0]}
    if around.type in ("for_statement", "while_statement"):
        parts = [around]
    elif around.type in ("if_statement", "conditional_expression"):
        parts = [c for c in around.children_by_field_name("condition") if not _same_node(c, child)]
    else:
        parts = [c for c in around.children if c.start_byte < child.start_byte and c.type != "case_clause" and not _leaves(c)]
    return any(_ordinary_sets(part, name) for part in parts for name in names)


def _ordinary_branch_guard(stmt: Any, child: Any, expr: bytes) -> tuple[str, str] | None:
    """``if``/``elif isinstance(expr, C):``: expr is a C in the body, unless the body rebinds it. In a later
    ``elif`` or the ``else``, expr is none of the classes the conditions before it tested (``_without``)."""
    body = stmt.child_by_field_name("consequence")
    if body is not None and _same_node(child, body):
        tested = _ordinary_isinstance_classes(stmt.child_by_field_name("condition"), expr)
        return None if not tested else _NO_TYPE if _ordinary_rebinds(body, expr) else _one_of_them(tested, "annotation")
    if stmt.type == "if_statement" and child.type in ("elif_clause", "else_clause"):
        return _ordinary_alternative_guard(stmt, child, expr)
    return None


def _ordinary_alternative_guard(stmt: Any, clause: Any, expr: bytes) -> tuple[str, str] | None:
    """In an ``elif``/``else`` clause, expr is none of the classes the conditions before it tested."""
    excluded = [cls for cond in _conditions_before(stmt, clause) for cls in _ordinary_isinstance_classes(cond, expr)]
    return None if not excluded else _NO_TYPE if _ordinary_rebinds(clause, expr) else _without(excluded)


def _ordinary_earlier_guard(block: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """What a statement before ``child`` in ``block`` says of expr, for as long as nothing rebinds expr or the name it starts
    from (``result`` in ``result.exception``): it is a C after ``assert isinstance(expr, C)`` and after an ``if not
    isinstance(expr, C):`` whose body leaves the block, and none after an ``if isinstance(expr, C):`` with such a body."""
    before = []
    for stmt in block.named_children:
        if _same_node(stmt, child):
            break
        before.append(stmt)
    excluded: list[str] = []
    between: list[SyntaxNode] = []  # not looked at yet: a long statement is walked only where a test of expr stands before it
    rebound = False

    def is_rebound() -> bool:
        nonlocal rebound
        while between and not rebound:
            stmt = between.pop()
            rebound = not _leaves(stmt) and any(_ordinary_rebinds(stmt, name) for name in (expr, expr.split(b".", 1)[0]))
        return rebound

    for stmt in reversed(before):
        between.append(stmt)
        if stmt.type == "assert_statement" and (tested := _ordinary_isinstance_classes(stmt.named_children[0], expr)):
            return _NO_TYPE if is_rebound() else _all_but(tested, excluded, "annotation")
        if stmt.type == "if_statement" and _leaves(stmt):
            condition = _unparenthesized(stmt.child_by_field_name("condition"))
            if condition is not None and condition.type == "not_operator":
                if (tested := _ordinary_isinstance_classes(condition.child_by_field_name("argument"), expr)) and not is_rebound():
                    return _all_but(tested, excluded, "annotation")
            elif (tested := _ordinary_isinstance_classes(condition, expr)) and not is_rebound():
                excluded += tested
    return _without(excluded) if excluded else None


def _ordinary_isinstance_classes(cond: SyntaxNode | None, expr: bytes) -> list[str]:
    """The classes (names or ``mod.C``) of ``cond`` when it is ``isinstance(<expr>, C)``, ``(C, D)`` or ``C | D``; else none."""
    cond = _unparenthesized(cond)
    if cond is None or cond.type != "call":
        return []
    func, args = cond.child_by_field_name("function"), cond.child_by_field_name("arguments")
    if func is None or args is None or func.text != b"isinstance" or len(args.named_children) != 2 or args.named_children[0].text != expr:
        return []
    classes, todo = [], [args.named_children[1]]
    while todo:
        cls = todo.pop()
        if cls.type in ("tuple", "binary_operator"):
            todo.extend(reversed(cls.named_children))
        elif cls.type in ("identifier", "attribute"):
            classes.append(name_text(cls))
        else:
            return []
    return classes


def _ordinary_rebinds(block: Any, expr: bytes) -> bool:
    """Whether ``block`` (not its nested scopes) assigns ``expr``: ``=``, ``+=``, ``for expr in``, ``:=``, ``as``."""
    return any(_ordinary_sets(part, expr) for part in block.children)


def _ordinary_sets(part: Any, expr: bytes) -> bool:
    """The same of a statement or an expression, itself included."""
    stack = [part]
    while stack:
        node = stack.pop()
        if node.type in _SCOPE_NODES:
            continue
        target = (
            node.child_by_field_name("left")
            if node.type in ("assignment", "augmented_assignment", "for_statement")
            else node.child_by_field_name("name")
            if node.type == "named_expression"
            else node.child_by_field_name("alias")
            if node.type == "as_pattern"
            else None
        )
        if target is not None and any(each.text == expr for each in _targets(target)):
            return True
        stack.extend(node.children)
    return False


def _checked_annotation(node: SyntaxNode, name: str) -> tuple[str, str] | None:
    scope = node.parent
    while scope is not None and scope.type not in _SCOPE_NODES:
        scope = scope.parent
    annotation = param_annotations(scope)[1].get(name) if scope is not None and scope.type == "function_definition" else None
    return ("annotation", annotation) if annotation is not None else None


def _checked_value(hint: tuple[str, str] | None) -> tuple[str, str] | None:
    if hint is not None and hint[0] == "alias":
        hint = "name", hint[1]
    return hint


def _except_guard(clause: Any, child: Any, expr: bytes) -> tuple[str, str] | None:
    """``except E as name:``: name is an E inside the block (a non-class E: no type)."""
    pattern = next((c for c in clause.named_children if c.type == "as_pattern"), None)
    alias = pattern.child_by_field_name("alias") if pattern is not None else None
    if pattern is None or alias is None or not alias.named_children or alias.named_children[0].text != expr:
        return None
    value = pattern.named_children[0]
    return ("annotation", name_text(value)) if value.type in ("identifier", "attribute") else _NO_TYPE


def _condition_guard(cond: SyntaxNode | None, expr: bytes, truth: bool) -> tuple[str, str] | None:
    """What an isinstance check establishes on the side that ran."""
    cond = _unparenthesized(cond)
    while cond is not None and cond.type == "not_operator":
        cond = _unparenthesized(cond.child_by_field_name("argument"))
        truth = not truth
    tested = _isinstance_classes(cond, expr)
    return (_one_of_them(tested) if truth else _without(tested)) if tested else None


def _branch_guard(stmt: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """The branch reached after an if, elif or while condition."""
    body = stmt.child_by_field_name("body" if stmt.type == "while_statement" else "consequence")
    if body == child:
        tested = _isinstance_classes(stmt.child_by_field_name("condition"), expr)
        if not tested:
            return None
        if stmt.type == "elif_clause" and stmt.parent is not None:
            preceding = _conditions_before(stmt.parent, stmt)
            if all(
                not _ordinary_sets(condition, name)
                for condition in (*preceding, stmt.child_by_field_name("condition"))
                if condition is not None
                for name in (expr, expr.split(b".", 1)[0])
            ):
                excluded = [name for condition in preceding for name in _ordinary_isinstance_classes(condition, expr)]
                return _all_but(tested, excluded)
        return _one_of_them(tested)
    if stmt.type == "if_statement" and child.type in ("elif_clause", "else_clause"):
        return _alternative_guard(stmt, child, expr)
    return None


def _alternative_guard(stmt: SyntaxNode, clause: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """An elif or else runs after the preceding checks failed."""
    excluded = []
    for condition in reversed(_conditions_before(stmt, clause)):
        hint = _condition_guard(condition, expr, False)
        if hint is None:
            continue
        if hint[0] == "checked_class":
            return _all_but(hint[1].split(" | "), excluded)
        excluded.extend(hint[1].split(","))
    return _without(excluded) if excluded else None


def _match_guard(case: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """A simple class pattern checks the subject and any name it binds with as."""
    if child != case.child_by_field_name("consequence"):
        return None
    match = case.parent.parent if case.parent is not None else None
    subject = match.child_by_field_name("subject") if match is not None and match.type == "match_statement" else None
    pattern = next((n for n in case.named_children if n.type == "case_pattern"), None)
    if subject is None or pattern is None or not pattern.named_children:
        return None
    pattern = pattern.named_children[0]
    matches = subject.text == expr
    if pattern.type == "as_pattern":
        parts = [part for part in pattern.named_children if part.type != "comment"]
        if len(parts) != 2 or not parts[0].named_children:
            return None
        candidate, alias = parts
        matches |= alias.text == expr
        pattern = candidate.named_children[0]
    if pattern.type == "class_pattern" and matches and pattern.named_children:
        return _one_of_them([name_text(pattern.named_children[0])])
    return None


def _conditions_before(stmt: Any, clause: Any) -> list[Any]:
    """The conditions an ``if`` statement tests, and found false, before it runs its ``elif``/``else`` ``clause``."""
    tested = [stmt.child_by_field_name("condition")]
    for alternative in stmt.children_by_field_name("alternative"):
        if _same_node(alternative, clause):
            break
        tested.append(alternative.child_by_field_name("condition"))
    return tested


def _one_of_them(classes: list[str], kind: str = "checked_class") -> tuple[str, str]:
    """A guard that says that it is one of ``classes``."""
    return (kind, " | ".join(classes))


def _all_but(classes: list[str], excluded: list[str], kind: str = "checked_class") -> tuple[str, str]:
    """A guard that says that it is one of ``classes``, and that a later one rules ``excluded`` out."""
    known = _one_of_them(classes, kind)
    return ("not_instance", f"{','.join(excluded)}|{_pack(known)}") if excluded else known


def _without(classes: list[str]) -> tuple[str, str]:
    """A guard that rules ``classes`` out: ``_narrowed_call`` adds the receiver (``not_instance``)."""
    return ("not_instance", ",".join(classes))


def _all_but_these(guard: tuple[str, str], receiver: tuple[str, str] | None) -> tuple[str, str] | None:
    """A ``not_instance`` guard with what it is said of."""
    return guard if "|" in guard[1] else ("not_instance", f"{guard[1]}|{_pack(receiver)}") if receiver is not None else None


def _ternary_guard(
    cond: Any,
    child: Any,
    expr: bytes,
    *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]],
    kind: str,
) -> tuple[str, str] | None:
    """``a if isinstance(expr, C) else b``: expr is a C in ``a``, and not a C in ``b``."""
    parts = cond.named_children
    side = 0 if len(parts) == 3 and _same_node(child, parts[0]) else 2 if len(parts) == 3 and _same_node(child, parts[2]) else None
    tested = read_classes(parts[1], expr) if side is not None else []
    return None if not tested else _one_of_them(tested, kind) if side == 0 else _without(tested)


def _and_guard(
    op: Any,
    child: Any,
    expr: bytes,
    *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]],
    kind: str,
) -> tuple[str, str] | None:
    """``isinstance(expr, C) and b``: expr is a C in ``b``."""
    right, operator = op.child_by_field_name("right"), op.child_by_field_name("operator")
    if right is None or operator is None or operator.text != b"and" or not _same_node(child, right):
        return None
    tested = read_classes(op.child_by_field_name("left"), expr)
    return _one_of_them(tested, kind) if tested else None


def _all_of(condition: SyntaxNode | None) -> list[SyntaxNode]:
    """The conditions that all hold where this one does: both sides of ``a and b``."""
    condition = _unparenthesized(condition)
    if condition is None:
        return []
    operator = condition.child_by_field_name("operator") if condition.type == "boolean_operator" else None
    if operator is None or operator.type != "and":
        return [condition]
    return [part for side in ("left", "right") for part in _all_of(condition.child_by_field_name(side))]


def _earlier_guard(block: SyntaxNode, child: SyntaxNode, expr: bytes) -> tuple[tuple[str, str], SyntaxNode] | None:
    """Find the assert or exiting condition that checked a value earlier in this block."""
    excluded: list[str] = []
    negative: SyntaxNode | None = None
    for stmt in reversed([s for s in block.named_children if s.end_byte <= child.start_byte]):
        if stmt.type == "assert_statement" and stmt.named_children:
            guard = _condition_guard(stmt.named_children[0], expr, True)
        elif _leaves(stmt):
            guard = _condition_guard(stmt.child_by_field_name("condition"), expr, False)
        else:
            continue
        if guard is None:
            continue
        if negative is not None and any(way.binding != stmt for way in reaching(negative, expr, narrow_at=stmt) or ()):
            break  # The older check may describe a different value.
        if guard[0] == "checked_class":
            return _all_but(guard[1].split(" | "), excluded), stmt
        excluded.extend(guard[1].split(","))
        negative = negative or stmt
    return (_without(excluded), negative) if negative is not None else None


def _leaves(stmt: SyntaxNode) -> bool:
    """Whether it is an ``if`` without ``else`` that leaves its block whenever its condition holds."""
    if stmt.type != "if_statement":
        return False
    body = stmt.child_by_field_name("consequence")
    statements = [c for c in body.named_children if c.type != "comment"] if body is not None else []
    last = statements[-1].type if statements else ""
    return stmt.child_by_field_name("alternative") is None and last in (
        "return_statement",
        "raise_statement",
        "continue_statement",
        "break_statement",
    )


def _same_node(a: Any, b: Any) -> bool:
    return (a.start_byte, a.end_byte, a.type) == (b.start_byte, b.end_byte, b.type)


def _isinstance_classes(cond: SyntaxNode | None, expr: bytes) -> list[str]:
    """The classes (names or ``mod.C``) of ``cond`` when it is ``isinstance(<expr>, C)``, ``(C, D)`` or ``C | D``; else none."""
    cond = _unparenthesized(cond)
    if cond is None or cond.type != "call":
        return []
    func, args = cond.child_by_field_name("function"), cond.child_by_field_name("arguments")
    if func is None or args is None or func.text != b"isinstance" or len(args.named_children) != 2 or args.named_children[0].text != expr:
        return []
    classes, todo = [], [args.named_children[1]]
    while todo:
        cls = todo.pop()
        if cls.type in ("tuple", "binary_operator"):
            todo.extend(reversed(cls.named_children))
        elif cls.type in ("identifier", "attribute"):
            classes.append(name_text(cls))
        elif cls.type != "comment":
            classes.append("")
    return classes


def _targets(target: Any) -> list[Any]:
    """The names and attributes that a target sets: both of ``a, b.c``, and not the ``b``, which keeps its object."""
    found, todo = [], [target]
    while todo:
        each = todo.pop()
        if each.type in _TARGET_GROUPS:
            todo += each.named_children
        else:
            found.append(each)
    return found


def _span(node: Any) -> Span:
    (line, column), (end_line, end_column) = node.start_point, node.end_point
    return line + 1, column, end_line + 1, end_column


def _class_read(func_node: Any) -> tuple[str, str] | None:
    """What reads the class of an object, and the name of the object, in ``type(self)`` and ``self.__class__``."""
    if func_node.type == "attribute":
        read, of = func_node.child_by_field_name("attribute"), func_node.child_by_field_name("object")
        named = read is not None and of is not None and read.text == b"__class__" and of.type == "identifier"
        return ("__class__", name_text(of)) if named else None
    fn, args = (func_node.child_by_field_name(part) if func_node.type == "call" else None for part in ("function", "arguments"))
    given = args.named_children if args is not None else []
    if fn is None or fn.text != b"type" or [one.type for one in given] != ["identifier"]:
        return None
    return "type", name_text(given[0])


def _chain_receiver(node: Any) -> str:
    """The receiver text of ``<chain>.m()``: a dotted name ``a.b.c`` keeps its text, which ``import a.b.c`` binds
    (tier 2), unless it starts at ``self``; anything else is ``<expr>``."""
    parts: list[str] = []
    while node is not None and node.type == "attribute":
        attr = node.child_by_field_name("attribute")
        parts.append(attr.text.decode("utf-8", errors="replace") if attr is not None else "")
        node = node.child_by_field_name("object")
    if node is None or node.type != "identifier" or node.text == b"self" or "" in parts:
        return "<expr>"
    return ".".join([node.text.decode("utf-8", errors="replace"), *reversed(parts)])
