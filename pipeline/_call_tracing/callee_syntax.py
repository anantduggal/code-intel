"""Call tracing: callee syntax."""

from __future__ import annotations

import functools
import itertools
import json
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode

from code_intel.constants import NodeKind
from pipeline._call_tracing.model import _NO_NAME, RawCall
from pipeline._call_tracing.scope_syntax import (
    _BLOCK_FIRST,
    _BUILT_IN,
    _COMPREHENSIONS,
    _HELD,
    _INNER_SCOPES,
    _MAY_HAND_ON,
    _MAY_SET,
    _NO_TYPE,
    _NOTHING,
    _REGISTRY_KEYS,
    _RUN_LATER,
    _SCOPE_NODES,
    _UNTYPED,
    _VALUE_NODES,
    _WRITTEN_OUT,
    _above_hint,
    _all_but,
    _all_but_these,
    _all_of,
    _alternative_hints,
    _and_guard,
    _asked_for,
    _bare_call,
    _bind_chain_names,
    _binding_nodes,
    _branch_guard,
    _by_their_words,
    _chain_receiver,
    _checked_annotation,
    _checked_value,
    _class_read,
    _collect_local_bindings,
    _context_manager_methods,
    _count_call_args,
    _earlier_guard,
    _except_guard,
    _free_of,
    _given_to,
    _holding,
    _is_builtin,
    _is_read,
    _is_set_alone,
    _isinstance_classes,
    _itself,
    _joined,
    _made_for,
    _match_guard,
    _module_of,
    _named_first,
    _names_bound_by,
    _on_top_of,
    _one_of,
    _ordinary_branch_guard,
    _ordinary_earlier_guard,
    _ordinary_isinstance_classes,
    _ordinary_set_before,
    _pack,
    _param_names,
    _parts,
    _path_in,
    _place_of_each,
    _places,
    _rebinding,
    _same_node,
    _scope_nodes,
    _sent_hint,
    _simplest,
    _span,
    _Stands,
    _ternary_guard,
    _told,
    _type_holding,
    _unknown_names,
    _unpack,
    _value_alternatives,
    _without,
)
from pipeline.py_declared_types import call_hint as _declared_call_hint
from pipeline.py_declared_types import name_text
from pipeline.py_declared_types import unparenthesized as _unparenthesized
from pipeline.py_field_links import use_of
from pipeline.py_reaching import Reach, reaching
from pipeline.py_reaching import binds as reaching_binds
from pipeline.py_text import TEXT_NODES, text_uses

if TYPE_CHECKING:
    from pipeline._call_tracing.model import _CheckedSlot
    from pipeline._call_tracing.scope_syntax import _Binding
    from pipeline._call_tracing.walk import _Found


def _walk_for_calls(
    node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    aliases: dict[str, _Alias] | None = None,
    descend: bool = True,
) -> None:
    """Walk the AST to find call nodes in a function/method body (``descend=False``: this node only).

    *aliases* maps a local name to its bindings
    (``get_style = console.get_style``); a bare call to that name is parsed as
    the call of each. An explicit stack, not recursion (see ``_walk_scope_statement``), in the same pre-order.
    """
    stack, stands = [(node, -1)], _Stands(node) if descend else None
    while stack:
        node, here = stack.pop()
        if here >= 0:
            out.comps[here] = (node, out.comps[here][1], len(out))
            continue
        kind = node.type
        stands_in = stands.enter(node, kind) if stands is not None else ""
        if kind == "call":
            raws = _alias_calls(node, aliases, source_node_id, file_path, enclosing_class_id)
            if not raws:
                raw = _parse_call_node(node, source_node_id, file_path, enclosing_class_id)
                raws = [raw] if raw is not None else []
            out.extend(raws)
            out.extend(_text_calls(node, source_node_id, file_path, enclosing_class_id))
        elif kind == "with_item":
            out.extend(_context_manager_calls(node, source_node_id, file_path, enclosing_class_id))
        elif kind in TEXT_NODES:
            out.extend(_text_calls(node, source_node_id, file_path, enclosing_class_id))
        elif descend and kind in _VALUE_NODES:
            _add_value_ref(node, out, source_node_id, file_path, enclosing_class_id, stands_in)
        if not descend:
            return  # only the first node is ever walked without its children
        if kind in _INNER_SCOPES:
            stack.append((node, len(out.comps)))
            out.comps.append((node, len(out), -1))
        stack.extend([(child, -1) for child in reversed(node.children)])


def _text_calls(node: SyntaxNode, caller: str, path: str, cls: str | None) -> Iterator[RawCall]:
    def builtin(name: str) -> bool:
        return _is_builtin(_module_of(node), name, reads=True)

    for use in text_uses(node, builtin):
        value = use.value
        steps = use.steps
        if value.type == "list_splat":
            value, steps = value.named_children[0], (("elem", ""), *steps)
        name, line = use.methods[0], node.start_point.row + 1
        args = int(name == "__format__")
        ordinary = _receiver_expr_hint(value)
        guarded = _narrowed_call(value, value, name, line, args, caller, path, cls)
        hint = guarded.receiver_hint if guarded is not None else ordinary
        if hint is None and name != "__format__":
            hint = _one_of(_alternative_hints(value, _receiver_expr_hint))
        if hint is None:
            continue
        for kind, step in steps:
            hint = kind, _pack(hint) if kind in ("elem", "item_of") else f"{step}|{_pack(hint)}"
            if ordinary is not None:
                ordinary = kind, _pack(ordinary) if kind in ("elem", "item_of") else f"{step}|{_pack(ordinary)}"
        yield RawCall(
            caller_node_id=caller,
            caller_file=path,
            call_name=name,
            call_line=line,
            call_type="attribute",
            arg_count=args,
            receiver="<expr>" if steps else _chain_receiver(value),
            attr_chain=None,
            enclosing_class_id=cls,
            receiver_hint=hint,
            guarded=guarded is not None and guarded.guarded,
            ordinary_hint=ordinary,
            text_methods=use.methods,
            ordinary_guard_at=guarded.ordinary_guard_at if guarded is not None else None,
            ordinary_guard_steps=tuple(steps),
            value_at=(value.start_point.row + 1, value.start_point.column),
        )


def _add_value_ref(
    node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    stands_in: str = "",
) -> None:
    """A name or ``a.b`` that is read, wherever it stands (``_is_read``), is resolved as a call to it would be, and marked
    ``as_value``: a ``REFERENCES`` edge, or a property's read."""
    if node.type == "string":
        path = _path_in(node) if _is_read(node, stands_in) else None
        name = path.replace(":", ".").rpartition(".")[2] if path is not None else ""
        told = _told(node) if name == path and enclosing_class_id is not None else None  # its own object? ``on_own`` says so
        if path is not None and (name != path or told is not None):
            out.append(
                RawCall(
                    caller_node_id=source_node_id,
                    caller_file=file_path,
                    call_name=name,
                    call_line=node.start_point[0] + 1,
                    call_type="named" if name == path else "path",
                    arg_count=0,
                    receiver=told or path,
                    attr_chain=None,
                    enclosing_class_id=enclosing_class_id,
                    as_value=True,
                )
            )
        return
    if node.type == "dotted_name":
        out.extend(_asked_for(node, source_node_id, file_path, enclosing_class_id))
        return
    name_node = node if node.type == "identifier" else node.child_by_field_name("attribute")
    in_a_function = not source_node_id.endswith(f":{NodeKind.CLASS}")  # in the body of a class its methods and fields are bare names, too
    known = out.named.alone if node is name_node and in_a_function else out.named.all
    if name_node.text not in known:
        return
    read = _is_read(node, stands_in)
    sets_own = read is None and in_a_function and _is_set_alone(node)
    if read is None and not sets_own:
        return
    raw = _parse_callee(node, node.start_point[0] + 1, 0, source_node_id, file_path, enclosing_class_id, is_called=False)
    if raw is not None and sets_own:
        use = use_of(node)
        raw.as_value, raw.sets_own, raw.only_sets, raw.sets = True, True, not use.reads, use.value
        out.append(raw)
    elif raw is not None:
        use = use_of(name_node) if node.type == "attribute" and (node.parent.type in _MAY_SET or not read) else None
        sets = use is not None and use.writes
        raw.as_value, raw.only_sets = True, not use.reads if use is not None and sets else not read
        raw.sets = use.value if use is not None and sets else None
        raw.as_base = stands_in == "base"
        if read or sets:  # ``conf.LIMIT: int`` alone does neither
            out.append(raw)


def _written_out(value: SyntaxNode) -> tuple[str, str]:
    """The hint of a value of a builtin type: ``builtin``; for a container that has elements ``holding``, with what they are
    (``_holding``), or ``filled`` where nothing is known of them."""
    kind, elements = _WRITTEN_OUT[value.type], [c for c in value.named_children if c.type != "comment"]
    if value.type in _COMPREHENSIONS:
        body = elements[0]
        held = [_in_comprehension(value, part) for part in (body.named_children if body.type == "pair" else [body])]
        return _holding(_type_holding(kind, len(held)), held)
    if value.type not in ("list", "dictionary", "tuple", "expression_list", "set") or not elements:
        return "builtin", kind
    if value.type == "dictionary":
        pairs = [c.named_children for c in elements if c.type == "pair"]
        unknown = [None] * (len(pairs) < len(elements))  # ``**more``
        held = [_one_of([*unknown, *(hint for pair in pairs for hint in _alternative_hints(pair[i], _value_hint))]) for i in (0, -1)]
    else:
        each = [_elements_hints(c) for c in elements]
        fixed = kind == "tuple" and all(c.type != "list_splat" for c in elements)
        held = [_one_of(hints) if hints else _NOTHING for hints in each] if fixed else [_one_of(itertools.chain(*each))]
    if all(hint is None or all(part[0] in ("builtin", "filled", "unknown") for part in _parts(hint)) for hint in held):
        return "filled", kind  # a table of texts and numbers
    return _holding(_type_holding(kind, len(held)), held)


def _elements_hints(element: SyntaxNode) -> list[tuple[str, str] | None]:
    """What one element of a written list puts into it: of ``*more`` any element of that."""
    return [_element_hint(element.named_children[0])] if element.type == "list_splat" else _alternative_hints(element, _value_hint)


def _in_comprehension(comp: SyntaxNode, value: SyntaxNode) -> tuple[str, str] | None:
    """What ``value`` of a comprehension is, for outside: its ``for`` variables replaced by what they are, and of the class that an
    ``if`` of it says."""
    loops: dict[str, tuple[str, str] | None] = {}
    for clause in comp.named_children:
        if clause.type == "for_in_clause":
            loops |= {name_text(node): _free_of(hint, loops) for node, hint in _loop_bindings(clause)}

    return _one_of(_free_of(hint, loops) for hint in _put_in(value))


def _put_in(value: SyntaxNode) -> list[tuple[str, str] | None]:
    """The hint of each value that may be put into a container there; under a guard (``if isinstance(x, C)``) what that says."""

    def hint_of(node: SyntaxNode) -> tuple[str, str] | None:
        guard, _ = _receiver_check(node, node)
        if guard is None or guard[0] != "not_instance":
            return guard or _value_hint(node)
        return _all_but_these(guard, _receiver_expr_hint(node))

    return _alternative_hints(value, hint_of)


def _loop_bindings(loop: Any) -> list[tuple[Any, tuple[str, str] | None]]:
    """Each name a ``for`` target binds (a statement's or a comprehension clause's) with its hint, None if unknown:
    ``for x in it`` -> an element of ``it``; ``for a, b in it`` -> ``_unpacked_hints``. A name nested deeper in the
    target is unknown."""
    left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
    if left is not None and left.type == "identifier":
        return [(left, _element_hint(right))]
    items = left.named_children if left is not None and left.type in ("pattern_list", "tuple_pattern") else []
    out: list[tuple[Any, tuple[str, str] | None]] = []
    for place, item, hint in zip(_place_of_each(items), items, _unpacked_hints(right, len(items))):
        out.extend([(item, hint if place is not None else None)] if item.type == "identifier" else _unknown_names(item))
    return out if items else _unknown_names(left)


def _unpacked_hints(it: Any | None, n: int) -> list[tuple[str, str] | None]:
    """The hint of each of a ``for`` target's n names: ``enumerate(xs)`` -> (the index: unknown, an element of xs);
    ``zip(a, b)`` -> (an element of a, of b); any other iterable -> item i of an element of it, as ``a, b = t``
    unpacks t (``for k, v in d.items()``, ``for a, b in pairs``)."""
    name, args = _bare_call(it)
    if name == b"enumerate":
        return [None, _element_hint(args[0])] if n == 2 and args else [None] * n
    if name == b"zip":
        return [_element_hint(a) for a in args] if len(args) == n else [None] * n
    elem = _element_hint(it)
    return [("item", f"{i}|{_pack(elem)}") if elem is not None else None for i in range(n)]


def _element_hint(it: Any | None) -> tuple[str, str] | None:
    """An element of ``it``: a name, ``self.<attr>`` or a chain (``f(...)``, ``a.f(...)``, ``a.items``)."""
    inner = _iterable_hint(it) if it is not None else None
    return _simplest(("elem", _pack(inner))) if inner is not None else None


def _iterable_hint(it: Any) -> tuple[str, str] | None:
    """What a ``for`` iterates, as a hint: a name, ``self.<attr>``, or a chain; of ``a or b`` either."""
    if it.type in ("parenthesized_expression", "conditional_expression", "boolean_operator", "named_expression"):
        return _one_of(_iterable_hint(value) for value, falsy in _value_alternatives(it) if not falsy)  # a falsy one has no elements
    if it.type == "identifier":
        return ("name", it.text.decode("utf-8", errors="replace"))
    obj = it.child_by_field_name("object") if it.type == "attribute" else None
    if obj is not None and obj.type == "identifier" and obj.text in (b"self", b"cls"):
        return ("self_attr", (it.child_by_field_name("attribute") or it).text.decode("utf-8", errors="replace"))
    return _chain_value_hint(it)


def _bound_inside(comp: Any) -> frozenset[str]:
    """The names a comprehension's ``for`` clauses or a lambda's parameters bind."""
    if comp.type == "lambda":
        return frozenset(_param_names(comp.child_by_field_name("parameters")))
    return frozenset(name_text(n) for c in comp.named_children if c.type == "for_in_clause" for n, _ in _loop_bindings(c))


def _receiver_expr_hint(node: Any | None, depth: int = 0) -> tuple[str, str] | None:
    """A hint for a receiver expression made of steps on a name or a call: ``a.b``, ``a[k]``, ``a.f(...)``, up to
    4 deep.

    ``("name", a)`` is typed later from the caller's scope (``self``/``cls``: the enclosing class); ``T(...)`` and
    ``a.f(...)`` keep their call hints (``constructor`` / ``call_attr``). Each further step wraps the hint before it:
    ``attr_of`` ``b|<base>``, ``item_of`` ``key|<base>``, ``slice_of`` ``<base>``, ``returns_of`` ``f|<base>``,
    ``await_of`` ``<base>`` (``await a.f()``), ``called`` ``<base>`` (``make()()``). ``(a or b).f()``: ``one_of`` them.
    ``(yield a).f()``: ``_sent_hint``. Anything else -> None.
    """
    if node is None or depth > 4:
        return None
    if node.type == "identifier":
        return ("name", node.text.decode("utf-8", errors="replace"))
    if node.type == "parenthesized_expression":
        return _one_of(
            _alternative_hints(node, lambda value: _written_out(value) if value.type in _WRITTEN_OUT else _receiver_expr_hint(value, depth))
        )
    if node.type == "subscript":
        return _subscript_hint(node, depth)
    if node.type == "await":
        base = _receiver_expr_hint(node.named_children[0], depth + 1) if node.named_children else None
        return ("await_of", _pack(base)) if base is not None else None
    if node.type == "yield":
        return _sent_hint(node)
    return _attribute_step_hint(node, depth)


def _handed_hint(call: SyntaxNode, plain: tuple[str, str], depth: int) -> tuple[str, str] | None:
    """``handed``: a call that may be one of ``_HAND_ON`` or ``_GATHER``, which the imports of the file say later: the hint of any other
    call (``plain``), then the hints of its arguments, ``each`` of the element for ``*[f(x) for x in xs]``. None for every other call."""
    around = call.parent
    while around is not None and around.type == "parenthesized_expression":
        around = around.parent
    is_awaited = around is not None and around.type == "await"
    arguments = call.child_by_field_name("arguments")
    if arguments is None or not (is_awaited or plain[1].rpartition(".")[2] in _MAY_HAND_ON):
        return None
    given: list[tuple[str, str] | None] = []
    for argument in arguments.named_children:
        if argument.type == "list_splat":
            spread = _unparenthesized(argument.named_children[0]) if argument.named_children else None
            made = (
                spread.child_by_field_name("body")
                if spread is not None and spread.type in ("list_comprehension", "generator_expression")
                else None
            )
            hint = _with_loop_names(spread, _receiver_expr_hint(made, depth + 1)) if spread is not None and made is not None else None
            given.append(("each", _pack(hint or _UNTYPED)))
        elif argument.type not in ("keyword_argument", "dictionary_splat", "comment"):
            given.append(_receiver_expr_hint(argument, depth + 1))
    if not any(given):
        return None
    return "handed", _joined([plain, *(hint or _UNTYPED for hint in given)])[1]


def _with_loop_names(comprehension: SyntaxNode, hint: tuple[str, str] | None) -> tuple[str, str] | None:
    """What a comprehension makes with the names that its ``for`` clauses bind typed: ``c.one()`` in ``[c.one() for c in clients]`` starts
    from an element of ``clients``. None where it is made by such a name itself, or nobody can type the name."""
    for clause in reversed([c for c in comprehension.named_children if c.type == "for_in_clause"]):
        for node, element in _loop_bindings(clause):
            name = name_text(node)
            if hint is not None and _named_first(hint) == name:
                chain = _rebinding(name, hint) if element is not None else None
                hint = _bind_chain_names(chain, lambda _, element=element: element) if chain is not None else None
    return hint


def _context_manager_calls(
    item: SyntaxNode,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> Iterator[RawCall]:
    """A with item invokes the type's context manager methods, even without an as binding."""
    value = item.child_by_field_name("value")
    if value is not None and value.type == "as_pattern":
        value = value.named_children[0]
    if value is None:
        return
    enter, exit_ = _context_manager_methods(item)
    line = value.start_point.row + 1
    for name, arguments in ((enter, 0), (exit_, 3)):
        raw = _narrowed_call(item, value, name, line, arguments, source_node_id, file_path, enclosing_class_id)
        if raw is None:
            raw = _typed_receiver_call(
                value,
                _chain_receiver(value),
                name,
                line,
                arguments,
                source_node_id,
                file_path,
                enclosing_class_id,
            )
        if raw is None and value.type in ("conditional_expression", "boolean_operator"):
            hint = _one_of(_alternative_hints(value, _receiver_expr_hint))
            if hint is not None:
                raw = _typed_receiver_call(
                    value,
                    "<expr>",
                    name,
                    line,
                    arguments,
                    source_node_id,
                    file_path,
                    enclosing_class_id,
                    hint,
                )
        if raw is not None:
            raw.value_at = (line, value.start_point.column)
            yield raw


def _subscript_hint(node: Any, depth: int) -> tuple[str, str] | None:
    """``a[k]`` -> ``item_of`` a; ``a[i:j]`` -> ``slice_of`` a (a container, typed only as a's own declared list)."""
    how = "slice_of" if any(c.type == "slice" for c in node.named_children) else "item_of"
    value = node.child_by_field_name("value")
    base = _written_out(value) if value is not None and value.type in _WRITTEN_OUT else _receiver_expr_hint(value, depth + 1)
    if base is None:
        return None
    if how == "slice_of":
        return how, _pack(base)
    keys = node.children_by_field_name("subscript")
    key = keys[0] if len(keys) == 1 else None
    # Hex keeps source text containing a pipe or an internal separator out of the hint syntax.
    literal = key.text.hex() if key is not None and key.text and key.type in _REGISTRY_KEYS else ""
    return how, f"{literal}|{_pack(base)}"


def _attribute_step_hint(node: Any, depth: int) -> tuple[str, str] | None:
    """``a.b`` -> ``attr_of`` b on a; ``a.f(...)`` -> its call hint, else ``returns_of`` f on a; else None."""
    if node.type == "call" and (above := _above_hint(node)) is not None:
        return above
    if node.type == "call" and (call := _declared_call_hint(node)) is not None:  # ``T(...)``, ``a.f(...)``
        return _handed_hint(node, (call[0], call[1]), depth) or (call[0], call[1])
    step = node.child_by_field_name("function") if node.type == "call" else node
    if node.type == "call" and step is not None and step.type in ("call", "subscript", "parenthesized_expression"):
        value = _receiver_expr_hint(step, depth + 1)
        return ("called", _pack(value)) if value is not None else None
    if step is None or step.type != "attribute" or (attr := step.child_by_field_name("attribute")) is None:
        return None
    base = _receiver_expr_hint(step.child_by_field_name("object"), depth + 1)
    if base is None:
        return None
    how = "returns_of" if node.type == "call" else "attr_of"
    return (how, f"{attr.text.decode('utf-8', errors='replace')}|{_pack(base)}")


def _chain_value_hint(value: Any | None) -> tuple[str, str] | None:
    """The hint of an assigned value: ``T(...)``, ``a.f(...)``, ``a.b``, ``a[k]``, ``a.b.f(...)``, ``await a.f()``
    (never a bare name: ``x = y`` is an alias), a value written out."""
    if value is not None and value.type in _WRITTEN_OUT:
        return _written_out(value)
    hint = _receiver_expr_hint(value) if value is not None and value.type in ("attribute", "subscript", "call", "await", "yield") else None
    return hint if hint is not None and hint[0] != "name" else None


def _lambda_hint(value: SyntaxNode) -> tuple[str, str] | None:
    """``lambda`` ``<hint>``: a function without a name, and what its call gives; None where that hangs on what it is called with."""
    parameters, body = value.child_by_field_name("parameters"), value.child_by_field_name("body")
    made = _one_of(_free_of(hint, dict.fromkeys(_param_names(parameters))) for hint in _alternative_hints(body, _value_hint))
    return ("lambda", _pack(made)) if made is not None and made[0] not in _BUILT_IN else None


def _value_hint(value: SyntaxNode | None) -> tuple[str, str] | None:
    """The hint of a value as an assignment gives it: ``x = y`` (``alias``), ``x = self.cart`` (``self_attr``), else
    ``_chain_value_hint``."""
    value = _unparenthesized(value)
    if value is None:
        return None
    if value.type == "identifier":
        return ("alias", name_text(value))
    if value.type == "lambda":
        return _lambda_hint(value)
    obj = value.child_by_field_name("object") if value.type == "attribute" else None
    if obj is not None and obj.type == "identifier" and obj.text == b"self":
        return ("self_attr", name_text(value.child_by_field_name("attribute")))
    return _chain_value_hint(value)


def _alias_calls(
    node: Any,
    aliases: dict[str, _Alias] | None,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> list[RawCall]:
    """The calls ``name(...)`` makes through a local alias of ``name``: one per expression it may be bound to. None where it holds
    something else for certain, or is another variable: then it is a call by its name, as any other."""
    func = node.child_by_field_name("function")
    if not aliases or func is None or func.type != "identifier":
        return []
    name = func.text.decode("utf-8", errors="replace")
    raws = []
    values, certain = aliases[name].held_at(node) if name in aliases else ([], True)
    for *others, target in _by_their_words(values):
        raw = _parse_callee(target, node.start_point[0] + 1, _count_call_args(node), source_node_id, file_path, enclosing_class_id)
        if raw is not None:
            raw.via_alias, raw.one_of = name, not certain
            raw.written = (func.start_point[0] + 1, func.start_point[1])
            raw.also_at = tuple((other.start_point[0] + 1, other.start_point[1]) for other in others)
            raws.append(raw)
    if values and not certain and (own := _parse_call_node(node, source_node_id, file_path, enclosing_class_id)) is not None:
        own.one_of = True  # a ``def`` or an import of that name, if it has one; last, for the values say more of the same link
        raws.append(own)
    return raws


@dataclass(frozen=True)
class _Alias:
    """A local name that is given a plain name or attribute, and all that binds it, in source order. ``shared``: it is declared
    ``global`` or ``nonlocal``, here or in a function inside: others bind it, too."""

    name: str
    bindings: tuple[_Binding, ...]
    shared: bool

    def held_at(self, node: Any) -> tuple[list[Any], bool]:
        """The plain values the name can hold where *node* stands, and whether that is certain. It is, where a binding is
        the nearest statement above with one: who comes there has passed it. Whatever this does not prove is every value, as possible."""
        if self._is_another(node):
            return [], True
        one = None if self.shared else self._bound_above(node)
        if one is not None:
            if all(name_text(value) != self.name for value in one.values):
                return list(one.values), one.sure or not one.values
        return self.held_later()

    def held_later(self) -> tuple[list[Any], bool]:
        """The same for code that runs at a time of its own: every value."""
        # its own name hands on what it held before
        values = [value for b in self.bindings for value in b.values if name_text(value) != self.name]
        return values, not self.shared and len(_by_their_words(values)) == 1 and all(b.sure for b in self.bindings)

    def _is_another(self, node: Any) -> bool:
        """A comprehension or a lambda around *node* binds the name itself. A comprehension reads its first iterable before that, and a
        lambda its default values."""
        while (parent := node.parent) is not None and parent.type != "function_definition":
            if parent.type in _INNER_SCOPES and self.name in _bound_inside(parent):
                first = next((c for c in parent.named_children if c.type == "for_in_clause"), None)
                if node.type != "lambda_parameters" and (first is None or node.id != first.id):
                    return True
            node = parent
        return False

    def _bound_above(self, node: Any) -> _Binding | None:
        nested = False  # the call is in a block of the statement, not in its first line
        while (parent := node.parent) is not None:
            if (
                parent.type in _RUN_LATER
                and node.type != "lambda_parameters"
                and (parent.type != "function_definition" or node.type == "block")
            ):
                return None
            if parent.type != "block":
                node, nested = parent, nested or node.type == "block" or parent.type in _BLOCK_FIRST
                continue
            span = parent.start_byte, parent.end_byte
            inside = [b for b in self.bindings if node.start_byte < b.at < node.end_byte]
            if any(nested or b.block == span for b in inside):
                return None
            above = [b for b in self.bindings if span[0] <= b.block[0] and b.block[1] <= span[1] and b.at < node.start_byte]
            if above:  # the last one, unless it is only somewhere inside a statement
                return above[-1] if above[-1].always and above[-1].block == span else None
            node, nested = parent, True
        return None


def _collect_local_aliases(func_node: Any, found: list[Any]) -> dict[str, _Alias]:
    """The names a function binds to a plain name or attribute (see ``_alias_value``): a call ``name(...)`` is then the call the
    bound expression names (``_Alias.held_at``). *found*: ``_scope_nodes(body, _SCOPE_READS)``.

    Nested functions and classes are their own scopes. An alias of a parameter or another local value becomes a bare call of that
    local, which resolution never matches by name.
    """
    if not any(node.type in ("assignment", "named_expression") for node in found):
        return {}
    shared = {name for node in found if node.type == "nonlocal_statement" for name in _names_bound_by(node)}
    return _aliases_in(func_node.child_by_field_name("body"), found, _param_names(func_node.child_by_field_name("parameters")), shared)


def _module_aliases(root: Any) -> dict[str, _Alias]:
    """The same for the variables of a module (``Old = Order``). A function that declares one ``global`` can bind it, too: what it gives
    the name is one more value, if it is not one of its own variables."""
    declared = _scope_nodes(root, ("global_statement",))
    aliases = _aliases_in(root, None, (), {name for node in declared for name in _names_bound_by(node)})
    for node in declared:
        around = node.parent
        while around is not None and around.type != "function_definition":
            around = around.parent
        body = around.child_by_field_name("body") if around is not None else None
        if around is None or body is None:
            continue
        own = frozenset().union(*_collect_local_bindings(around))
        for binds in _binding_nodes(body, None):
            for name in _names_bound_by(binds) & _names_bound_by(node) if binds.type in ("assignment", "named_expression") else ():
                places = [
                    p._replace(values=tuple(v for v in p.values if name_text(v).split(".", 1)[0] not in own))
                    for p in _places(binds, body, name)
                ]
                alias = aliases.get(name, _Alias(name, (), shared=True))
                aliases[name] = replace(alias, bindings=(*alias.bindings, *places))
    return aliases


def _aliases_in(body: Any, found: list[Any] | None, params: Iterable[str], shared: set[str]) -> dict[str, _Alias]:
    bound: defaultdict[str, list[_Binding]] = defaultdict(list)
    for name in params:
        bound[name].append(_on_top_of(body))
    for node in _binding_nodes(body, found):
        if node.type == "global_statement":
            shared |= _names_bound_by(node)
        elif node.type != "nonlocal_statement" and (names := _names_bound_by(node)):
            for name in names:
                bound[name] += _places(node, body, name)
    return {
        name: _Alias(name, tuple(sorted(places, key=lambda b: b.at)), name in shared)
        for name, places in bound.items()
        if any(b.values for b in places)
    }


def _extract_decorator_calls(
    decorator_node: Any,
    out: _Found,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    own_id: str | None = None,
) -> None:
    """Extract the calls a decorator makes, attributed to *source_node_id* (the owner scope), for the def or class *own_id*.

    - ``@decorator`` / ``@module.decorator``: the decorator itself is called with the function.
    - ``@decorator(...)`` / ``@obj.attr(...)``: the factory call, plus any calls in its arguments
      (the returned decorator is then called, but it has no name of its own).
    """
    start = len(out)
    for child in decorator_node.children:
        if child.type == "call":
            _walk_for_calls(child, out, source_node_id, file_path, enclosing_class_id)
        elif child.type in ("identifier", "attribute"):
            raw = _parse_callee(child, child.start_point[0] + 1, 1, source_node_id, file_path, enclosing_class_id)
            if raw is not None:
                out.append(raw)
            if child.type == "attribute":
                _walk_for_calls(child.child_by_field_name("object"), out, source_node_id, file_path, enclosing_class_id)
    _made_for(own_id, out[start:])


def _parse_call_node(
    call_node: Any,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Parse a tree-sitter call node into a RawCall."""
    func_node = call_node.child_by_field_name("function")
    if func_node is None:
        return None
    raw = _parse_callee(
        func_node,
        call_node.start_point[0] + 1,
        _count_call_args(call_node),
        source_node_id,
        file_path,
        enclosing_class_id,
    )
    if raw is not None:
        raw.span = _span(call_node)
    return raw


# The ordinary guard lookup supplies the baseline for a checked receiver when its reaching values are incomplete.


def _ordinary_guard_binding(node: Any, expr: bytes) -> tuple[tuple[str, str] | None, bool]:
    """The class ``expr`` (a name or ``a.b`` text) has at ``node``, from the innermost guard around it in the same
    function: ``except E as name``, or an ``isinstance(expr, C)`` that must hold for ``node`` to run (an if/elif
    body, the true side of ``a if g else b``, the right side of ``g and b``, after an ``assert`` of it in the block or an
    ``if`` that left it otherwise).
    None when nothing guards it, or when expr is set again between the guard and ``node``.
    The second answer says whether the guard binds a fresh value instead of testing an existing one."""
    child, cur = node, node.parent
    passed = []
    while cur is not None and cur.type not in _SCOPE_NODES:
        rule = _ORDINARY_GUARDS.get(cur.type)
        found = rule(cur, child, expr) if rule is not None else None
        if found is not None:
            if found == _NO_TYPE or any(_ordinary_set_before(around, inner, expr) for around, inner in passed):
                return None, False
            return found, cur.type == "except_clause"
        passed.append((cur, child))
        child, cur = cur, cur.parent
    return None, False


def _receiver_check(
    place: SyntaxNode,
    receiver: SyntaxNode,
) -> tuple[tuple[str, str] | None, tuple[SyntaxNode, bytes] | None]:
    """Use reaching bindings only for a plain name. Attribute receivers keep the ordinary guard analysis."""
    expr = receiver.text
    if expr is None:
        return None, None
    if receiver.type == "identifier":
        hint = _guard_binding(place, expr)
        return hint, (place, expr) if hint is not None else None
    if receiver.type == "attribute":
        return _ordinary_guard_binding(place, expr)[0], None
    return None, None


def _guard_binding(node: SyntaxNode, expr: bytes) -> tuple[str, str] | None:
    """A receiver's type at the use, from a successful check and assignments that can reach it."""
    child, cur = node, node.parent
    while cur is not None and cur.type not in _SCOPE_NODES:
        rule = _GUARDS.get(cur.type)
        if cur.type == "block":
            origin = _earlier_guard(cur, child, expr)
        else:
            found = rule(cur, child, expr) if rule is not None else None
            origin = (found, cur) if found is not None else None
        if origin is not None:
            guard, at = origin
            if guard == _NO_TYPE:
                return None
            if guard[0] == "not_instance":
                # A reaching path may put the guard inside a join before the hint is resolved.
                receiver = node if node.text == expr else node.child_by_field_name("object")
                guard = _all_but_these(guard, _receiver_expr_hint(receiver))
            return _checked_at(node, expr, at, guard) if guard is not None else None
        child, cur = cur, cur.parent
    return None


def _checked_at(
    node: SyntaxNode,
    expr: bytes,
    origin: SyntaxNode,
    guard: tuple[str, str],
) -> tuple[str, str] | None:
    """Read each reaching assignment once, keeping its dependencies where paths meet again."""
    name = expr.decode("utf-8", errors="replace")
    places, index = [node], {node: 0}
    flow: list[_CheckedSlot] = []
    shared = False
    classes, _, held = guard[1].partition("|")
    written = _checked_annotation(origin, name)
    prior = None
    for place in places:
        ways = reaching(place, expr, narrow_at=origin) or ()
        values: list[tuple[str, str] | None] = []
        parents: list[tuple[int, tuple[str, str] | None]] = []
        for way in ways:
            binding = way.binding
            if binding == origin:
                if len(ways) > 1 and guard[0] == "not_instance" and _unpack(held) == ("name", name):
                    # What reached the check is independent of the later writes on the other paths.
                    if prior is None:
                        prior = [_all_but_these(("not_instance", classes), value) for value in _checked_before(origin, expr, name, written)]
                    values.extend(prior)
                else:
                    values.append(guard)
            elif binding is None:
                values.append(None)
            else:
                for hint in _checked_hints(binding, expr, name):
                    chain = _rebinding(name, hint) if hint is not None else None
                    if hint not in _itself(name) and chain is None:
                        values.append(_checked_value(hint))
                    else:
                        if binding in index:
                            shared = True
                        else:
                            index[binding] = len(places)
                            places.append(binding)
                        step = _bind_chain_names(chain, lambda _: ("name", _HELD)) if chain is not None else None
                        parents.append((index[binding], step))
        flow.append((values, parents))
    if shared:
        return "checked_flow", json.dumps(flow, separators=(",", ":"))
    # A tree can be written as ordinary hints without repeating any shared subexpression.
    hints: list[tuple[str, str] | None] = [None] * len(flow)
    for slot in range(len(flow) - 1, -1, -1):
        values, parents = flow[slot]
        for parent, step in parents:
            before = hints[parent]
            if before is not None and step is not None:
                before = _bind_chain_names(step, lambda _, before=before: before)
            values.append(before)
        hints[slot] = _one_of(values)
    return hints[0]


def _checked_before(
    origin: SyntaxNode,
    expr: bytes,
    name: str,
    written: tuple[str, str] | None,
) -> Iterator[tuple[str, str] | None]:
    """Values already present when a negative check ran, before subsequent assignments."""
    for way in reaching(origin, expr) or [Reach(None)]:
        if way.binding is None:
            yield written
        else:
            for hint in _checked_hints(way.binding, expr, name):
                yield _checked_value(hint)


def _checked_hints(binding: SyntaxNode, expr: bytes, name: str) -> list[tuple[str, str] | None]:
    """An unpack, loop target, or another binding without one RHS still contributes an unknown value."""
    given = _given_to(binding, name) if reaching_binds(binding, expr) else None
    return _alternative_hints(given, _checked_assignment_value) if given is not None else [None]


def _checked_assignment_value(value: SyntaxNode | None) -> tuple[str, str] | None:
    """An exception alias gets its type in the handler where the assignment reads it."""
    if value is not None and value.type == "identifier" and (alias := value.text) is not None:
        child, clause = value, value.parent
        while clause is not None and clause.type not in _SCOPE_NODES:
            if clause.type == "except_clause" and (hint := _except_guard(clause, child, alias)):
                ways = reaching(value, alias, narrow_at=clause)
                if ways and all(way.binding == clause for way in ways):
                    return None if hint == _NO_TYPE else hint
                break
            child, clause = clause, clause.parent
    return _value_hint(value)


def _comprehension_guard(
    comp: SyntaxNode,
    child: SyntaxNode,
    expr: bytes,
    *,
    read_classes: Callable[[SyntaxNode | None, bytes], list[str]],
    kind: str,
) -> tuple[str, str] | None:
    """``[... for x in it if isinstance(x, C)]``: x is a C in the element and in what comes after the ``if``. What is said of a name
    outside is not said of the ``for`` variable of that name."""
    clauses = [c for c in comp.named_children[1:] if c.type in ("for_in_clause", "if_clause")]
    before = (
        clauses if _same_node(child, comp.named_children[0]) else list(itertools.takewhile(lambda c: not _same_node(c, child), clauses))
    )
    excluded: list[str] = []
    for clause in reversed(before):
        if clause.type == "for_in_clause":
            if any(name.text == expr.split(b".", 1)[0] for name, _ in _loop_bindings(clause)):
                return _without(excluded) if excluded else _NO_TYPE
            continue
        for condition in _all_of(clause.named_children[0]):
            if tested := read_classes(condition, expr):
                return _all_but(tested, excluded, kind)
            if condition.type == "not_operator":
                excluded += read_classes(condition.child_by_field_name("argument"), expr)
    return _without(excluded) if excluded else None


_GUARDS = {
    "except_clause": _except_guard,
    "while_statement": _branch_guard,
    "case_clause": _match_guard,
    "if_statement": _branch_guard,
    "elif_clause": _branch_guard,
    "conditional_expression": functools.partial(_ternary_guard, read_classes=_isinstance_classes, kind="checked_class"),
    "boolean_operator": functools.partial(_and_guard, read_classes=_isinstance_classes, kind="checked_class"),
    **dict.fromkeys(_COMPREHENSIONS, functools.partial(_comprehension_guard, read_classes=_isinstance_classes, kind="checked_class")),
}


_ORDINARY_GUARDS = {
    "block": _ordinary_earlier_guard,
    "except_clause": _except_guard,
    "if_statement": _ordinary_branch_guard,
    "elif_clause": _ordinary_branch_guard,
    "conditional_expression": functools.partial(_ternary_guard, read_classes=_ordinary_isinstance_classes, kind="annotation"),
    "boolean_operator": functools.partial(_and_guard, read_classes=_ordinary_isinstance_classes, kind="annotation"),
    **dict.fromkeys(_COMPREHENSIONS, functools.partial(_comprehension_guard, read_classes=_ordinary_isinstance_classes, kind="annotation")),
}


def _parse_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    *,
    is_called: bool = True,
) -> RawCall | None:
    """Build a RawCall from the callee expression of a call, with the place of the called name where it has one. *is_called*: not so for what is
    only named, ``self.__class__ = Other``: that makes no object of the class."""
    while func_node.type == "parenthesized_expression" and func_node.named_children:
        func_node = func_node.named_children[0]
    raw = _read_callee(func_node, call_line, arg_count, source_node_id, file_path, enclosing_class_id, is_called=is_called)
    name = func_node if func_node.type == "identifier" else func_node.child_by_field_name("attribute")
    if raw is None and func_node.type == "attribute" and name is not None:
        raw = RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=name_text(name),
            call_line=call_line,
            call_type="attribute",
            arg_count=arg_count,
            receiver="<expr>",
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
            unread=True,
        )
    if raw is not None and name is not None:
        place = (name.start_point[0] + 1, name.start_point[1])
        if raw.call_type == "own_class":  # a checker would tell what the word ``type`` is
            raw.written = place
        else:
            raw.at = place
            raw.span = _span(func_node) if name is not func_node else None
    elif raw is not None and func_node.type == "subscript":
        raw.value_at = (func_node.start_point[0] + 1, func_node.start_point[1])
    return raw


def _read_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    *,
    is_called: bool,
) -> RawCall | None:
    """What our own rules make of the callee expression; None when they cannot tell what a method is called on."""
    if func_node.type == "identifier":
        # Simple call: foo()
        name = func_node.text.decode("utf-8", errors="replace")
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=name,
            call_line=call_line,
            call_type="simple",
            arg_count=arg_count,
            receiver=None,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    if is_called and enclosing_class_id and (read := _class_read(func_node)) is not None:
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=read[0],
            call_line=call_line,
            call_type="own_class",
            arg_count=arg_count,
            receiver=read[1],
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    if func_node.type == "attribute":
        return _parse_attribute_callee(func_node, call_line, arg_count, source_node_id, file_path, enclosing_class_id)
    hint = _receiver_expr_hint(func_node)
    if hint is None:
        return None
    return RawCall(  # make()(x), checks[0](x): a call of what the expression gives (``_value_called``)
        caller_node_id=source_node_id,
        caller_file=file_path,
        call_name=_NO_NAME,
        call_line=call_line,
        call_type="simple",
        arg_count=arg_count,
        receiver=None,
        attr_chain=None,
        enclosing_class_id=enclosing_class_id,
        receiver_hint=hint,
    )


def _parse_attribute_callee(
    func_node: Any,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """Build a RawCall for ``<obj>.m(...)``: super, a call's result, self, a guard-narrowed receiver, self.x, a
    name, or a chain."""
    obj = func_node.child_by_field_name("object")
    attr = func_node.child_by_field_name("attribute")
    if not obj or not attr:
        return None
    method_name = attr.text.decode("utf-8", errors="replace")

    # Chained call: ``super().m()``, ``T(...).m()``, ``f(...).m()``, ``a.f(...).m()``. The inner call is
    # found separately by recursion; the outer one is typed by what the inner returns.
    if obj.type == "call":
        inner = obj.child_by_field_name("function")
        if inner is not None and inner.type == "identifier" and inner.text == b"super":
            return RawCall(
                caller_node_id=source_node_id,
                caller_file=file_path,
                call_name=method_name,
                call_line=call_line,
                call_type="super_method",
                arg_count=arg_count,
                receiver="super",
                attr_chain=None,
                enclosing_class_id=enclosing_class_id,
            )
        return _typed_receiver_call(
            obj,
            "<call>",
            method_name,
            call_line,
            arg_count,
            source_node_id,
            file_path,
            enclosing_class_id,
        )

    # self.method()
    if obj.type == "identifier" and obj.text.decode("utf-8", errors="replace") == "self":
        guard, checked_at = _receiver_check(func_node, obj)
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=method_name,
            call_line=call_line,
            call_type="self_method",
            arg_count=arg_count,
            receiver="self",
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
            receiver_hint=guard if guard is not None and guard[0] == "checked_class" else None,
            guarded=guard is not None and guard[0] == "checked_class",
            ordinary_guard_at=checked_at,
        )

    # ``x.m()`` / ``self.x.m()`` under ``except E as x`` or ``if isinstance(x, C)``: x is that class here
    narrowed = _narrowed_call(func_node, obj, method_name, call_line, arg_count, source_node_id, file_path, enclosing_class_id)
    if narrowed is not None:
        return narrowed

    # self.client.method()
    if obj.type == "attribute":
        inner_obj = obj.child_by_field_name("object")
        inner_attr = obj.child_by_field_name("attribute")
        if inner_obj and inner_obj.type == "identifier" and inner_obj.text.decode("utf-8", errors="replace") == "self" and inner_attr:
            attr_name = inner_attr.text.decode("utf-8", errors="replace")
            return RawCall(
                caller_node_id=source_node_id,
                caller_file=file_path,
                call_name=method_name,
                call_line=call_line,
                call_type="self_attr_method",
                arg_count=arg_count,
                receiver="self",
                attr_chain=[attr_name, method_name],
                enclosing_class_id=enclosing_class_id,
            )

    # obj.method() -- generic attribute call
    if obj.type == "identifier":
        receiver_name = obj.text.decode("utf-8", errors="replace")
        return RawCall(
            caller_node_id=source_node_id,
            caller_file=file_path,
            call_name=method_name,
            call_line=call_line,
            call_type="attribute",
            arg_count=arg_count,
            receiver=receiver_name,
            attr_chain=None,
            enclosing_class_id=enclosing_class_id,
        )

    # ``a.b.m()``, ``a[k].m()``, ``self.a.b.m()``: typed step by step at resolution
    return _typed_receiver_call(
        obj,
        _chain_receiver(obj),
        method_name,
        call_line,
        arg_count,
        source_node_id,
        file_path,
        enclosing_class_id,
    )


def _narrowed_call(
    func_node: Any,
    obj: Any,
    method_name: str,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
) -> RawCall | None:
    """``x.m()`` / ``a.b.m()`` where a guard around the call names the receiver's class or rules classes out
    (``_guard_binding``)."""
    hint, checked_at = _receiver_check(func_node, obj)
    if hint is not None and hint[0] == "not_instance":
        hint = _all_but_these(hint, _receiver_expr_hint(obj))
    if hint is None:
        return None
    receiver = obj.text.decode("utf-8", errors="replace") if obj.type == "identifier" else "<expr>"
    call = _typed_receiver_call(
        obj,
        receiver,
        method_name,
        call_line,
        arg_count,
        source_node_id,
        file_path,
        enclosing_class_id,
        hint,
    )
    if call is not None:
        call.guarded = checked_at is not None
        call.ordinary_guard_at = checked_at
    return call


def _typed_receiver_call(
    obj: Any,
    receiver: str,
    method_name: str,
    call_line: int,
    arg_count: int,
    source_node_id: str,
    file_path: str,
    enclosing_class_id: str | None,
    hint: tuple[str, str] | None = None,
) -> RawCall | None:
    """``<obj>.m()`` typed at resolution from ``hint`` (a guard's class), else from ``obj``'s ``_receiver_expr_hint``
    (``receiver`` ``<call>`` / ``<expr>`` for a call or a chain); None when there is none (never matched by name)."""
    guarded, hint = hint is not None, hint or _receiver_expr_hint(obj)
    if hint is None:
        return None
    return RawCall(
        caller_node_id=source_node_id,
        caller_file=file_path,
        call_name=method_name,
        call_line=call_line,
        call_type="attribute",
        arg_count=arg_count,
        receiver=receiver,
        attr_chain=None,
        enclosing_class_id=enclosing_class_id,
        receiver_hint=hint,
        guarded=guarded,
        ordinary_hint=_receiver_expr_hint(obj) if guarded else None,
    )
