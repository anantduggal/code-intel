"""Call tracing: bindings."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tree_sitter import Node as SyntaxNode

from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline._call_tracing.callee_syntax import (
    _chain_value_hint,
    _element_hint,
    _iterable_hint,
    _loop_bindings,
    _put_in,
    _receiver_expr_hint,
    _value_hint,
)
from pipeline._call_tracing.scope_syntax import (
    _BUILT_IN,
    _CHAIN_HOWS,
    _HELD,
    _HINT_FENCES,
    _HINT_TYPES,
    _NOT_POSITIONAL,
    _PUTS,
    _STEPLESS,
    _STORE_FIELDS,
    _TARGET_GROUPS,
    _UNTYPED,
    _alternative_hints,
    _as_falsy,
    _bind_chain_names,
    _chain_parts,
    _collect_local_bindings,
    _context_manager_methods,
    _count_call_args,
    _handed,
    _held,
    _holding,
    _isinstance_classes,
    _itself,
    _joined,
    _named_first,
    _one_of,
    _options,
    _own_nodes,
    _pack,
    _param_names,
    _parts,
    _place_of_each,
    _rebinding,
    _simplest,
    _type_holding,
    _unknown_names,
    _unpack,
    _with_inner,
)
from pipeline.class_scope import names_in_full
from pipeline.py_declared_types import call_hint as _declared_call_hint
from pipeline.py_declared_types import imported_in, name_text, read_at
from pipeline.py_declared_types import unparenthesized as _unparenthesized
from pipeline.py_reaching import Reach, reaching

if TYPE_CHECKING:
    from pipeline._call_tracing.expressions import _Put


def _seen_inside(func_ts: Any, hints: dict[str, tuple[str, str]], imports: frozenset[str]) -> dict[str, tuple[str, str]]:
    """The hints of the scope around a function as the function sees them: none for a name that it imports itself, and a type with such a
    name in it is still read outside."""
    if not imports:
        return hints
    imported = imported_in(func_ts)
    line = _line_around(func_ts, ("function_definition",))
    return {name: _hint_read_at(hint, imported, line) if imported else hint for name, hint in hints.items() if name not in imports}


def _line_around(node: Any, kinds: tuple[str, ...] = ("function_definition", "class_definition")) -> int:
    """The line of the next statement around ``node`` that opens a scope; 0 for the module."""
    node = node.parent
    while node is not None and node.type not in kinds:
        node = node.parent
    return node.start_point[0] + 1 if node is not None else 0


def _hint_read_at(hint: tuple[str, str], names: Collection[str], line: int) -> tuple[str, str]:
    """``read_at`` for a hint and all hints in it."""
    how, text = hint

    def again(packed: str) -> str:
        return _pack(_hint_read_at(_unpack(packed), names, line))

    if how == "one_of":
        return _joined(_hint_read_at(part, names, line) for part in _options(hint))
    if how == "holding":
        return _with_inner(hint, lambda part: _hint_read_at(part, names, line)) or hint
    if how == "given":
        return how, _joined(_hint_read_at(part, names, line) for part in _options(hint))[1]
    if how == "handed":
        return _handed(hint, lambda part: _hint_read_at(part, names, line))
    if how == "decorated":
        return how, _LAYER.join(again(layer) for layer in text.split(_LAYER))
    if how == "applied":
        packed, *given = text.split(_GIVEN)
        handed = ((name, is_name, read_at(value, names, line)) for name, is_name, value in (each.partition("=") for each in given))
        return how, _GIVEN.join([again(packed), *map("".join, handed)])
    if how in ("elem", "falsy", "lambda") or how in _STEPLESS:
        return how, again(text)
    if how in ("item", "item_of", "attr_of", "returns_of"):
        step, _, base = text.partition("|")
        return how, f"{step}|{again(base)}"
    if how == "not_instance":
        classes, _, base = text.partition("|")
        return how, f"{read_at(classes, names, line)}|{again(base)}"
    if how == "call_item":
        index, called, callee = text.split("|", 2)
        return how, f"{index}|{called}|{read_at(callee, names, line)}"
    return hint if how in ("name", "local_class", "local_def", "builtin", "filled") else (how, read_at(text, names, line))


@dataclass(frozen=True)
class _Rebound:
    """A parameter with a written type that its function assigns again: what it was called with, the hints of each assignment by the
    node that makes it, and how the function reads a hint."""

    name: str
    written: tuple[str, str]
    given: dict[tuple[int, str], list[tuple[str, str] | None]]
    read: Callable[[tuple[str, str], int], tuple[str, str] | None]
    found: dict[tuple[int, str], list[Reach]] = field(default_factory=dict)  # for each assignment, what reaches it
    held: dict[tuple[int, str, int, int], tuple[str, str]] = field(default_factory=dict)  # ``_before``
    after: dict[tuple[Any, ...], tuple[str, str] | None] = field(default_factory=dict)  # ``at``, for the same ways that lead there
    tested: dict[int, list[str]] = field(default_factory=dict)  # the classes that a condition asks the name for
    others: dict[tuple[int, str, int], list[tuple[str, str]]] = field(default_factory=dict)  # ``_others``

    def _tested(self, condition: Any) -> list[str]:
        if condition.start_byte not in self.tested:
            self.tested[condition.start_byte] = _isinstance_classes(condition, self.name.encode())
        return self.tested[condition.start_byte]

    def _ways_to(self, binding: Any) -> list[Reach]:
        key = (binding.start_byte, binding.type)
        if key not in self.found:
            self.found[key] = reaching(binding, self.name.encode(), self._tested) or []
        return self.found[key]

    def at(self, place: Any, depth: int = 0, steps: int = 0) -> tuple[str, str] | None:
        """What it may be at ``place``: one hint for each assignment that reaches it. None where that is not known."""
        ways = reaching(place, self.name.encode(), self._tested)
        if ways is None:
            return None
        key = (depth, steps, self._which(ways))
        if key not in self.after:
            self.after[key] = _one_of(
                self._left(
                    (value, way.ruled_out)
                    for way in ways
                    for value in ([self.written] if way.binding is None else self._values(way.binding, depth, steps))
                )
            )
        return self.after[key]

    @staticmethod
    def _which(ways: list[Reach]) -> frozenset[tuple[int, str, tuple[str, ...]]]:
        """The ways by their place and what they rule out: the same for every place in a loop, in whatever order they lead there."""
        return frozenset(way.key for way in ways)

    @staticmethod
    def _left(values: Iterable[tuple[tuple[str, str], tuple[str, ...]]]) -> list[tuple[str, str]]:
        """Each value once, without the classes that it is no object of on any of the ways by which it comes: what one way rules out and
        another does not, it can still be."""
        out: dict[tuple[str, str], tuple[str, ...]] = {}
        for value, ruled_out in values:
            before = out.get(value)
            out[value] = ruled_out if before is None else tuple(cls for cls in before if cls in ruled_out)
        return [("not_instance", f"{','.join(classes)}|{_pack(value)}") if classes else value for value, classes in out.items()]

    def _hints(self, binding: Any) -> tuple[list[tuple[str, str] | None], list[tuple[str, str]]]:
        """The hints of an assignment, None for a value that nobody can type; and those that start from the name itself (``x = x.f()``)."""
        hints = self.given.get((binding.start_byte, binding.type), [None])
        own = [h for h in hints if h is not None and (h in _itself(self.name) or _rebinding(self.name, h) is not None)]
        return [h for h in hints if h not in own], own

    def _others(self, binding: Any, depth: int) -> list[tuple[str, str]]:
        """A value that nobody can type fits the written type, or a type checker would not let it pass."""
        key = (binding.start_byte, binding.type, depth)
        if key not in self.others:
            self.others[key] = [
                self.written if h is None else _or_written(self.read(h, depth), self.written) for h in self._hints(binding)[0]
            ]
        return self.others[key]

    def _values(self, binding: Any, depth: int, steps: int) -> list[tuple[str, str]]:
        """What an assignment gives."""
        out = [*self._others(binding, depth)]
        for hint in self._hints(binding)[1]:
            before = self._before(binding, depth, steps)
            chain = _rebinding(self.name, hint)
            out.append(
                _or_written(_bind_chain_names(chain, lambda _, before=before: before), self.written) if chain is not None else before
            )
        return out

    def _before(self, binding: Any, depth: int, steps: int) -> tuple[str, str]:
        """What it was just before ``x = x.f()``. ``from_hint`` follows no more steps than 4."""
        key = (binding.start_byte, binding.type, depth, steps)
        if key not in self.held:
            ways = self._ways_to(binding)
            if len(ways) == 1 and steps < 4:
                self.held[key] = self.at(binding, depth, steps + 1) or self.written
            else:
                same = (depth, self._which(ways))
                if same not in self.after:
                    self.after[same] = self._stepped(ways, depth)
                self.held[key] = self.after[same] or self.written
        return self.held[key]

    def _stepped(self, ways: list[Reach], depth: int) -> tuple[str, str] | None:
        """The same after several ways, each of which may be such a step itself: what all of them started from, and the steps in between
        (``stepped``). To write out each way would double with every ``if c: x = x.f()``."""
        starts, made, seen, ways = [], set(), set(), list(ways)
        met = {way.key for way in ways}  # each way once: every step leads back to all the steps before it
        while ways:
            way = ways.pop()
            if way.binding is None:
                starts.append((self.written, way.ruled_out))
                continue
            starts += [(value, way.ruled_out) for value in self._others(way.binding, depth)]  # each way rules out classes of its own
            if (key := (way.binding.start_byte, way.binding.type)) not in seen:
                seen.add(key)
                own = self._hints(way.binding)[1]
                ways += [met.add(new.key) or new for new in self._ways_to(way.binding) if new.key not in met] if own else []
                made |= {
                    _bind_chain_names(chain, lambda _: ("name", _HELD))
                    for hint in own
                    if (chain := _rebinding(self.name, hint)) is not None
                }
        start = _one_of(self._left(starts)) or self.written
        return ("stepped", _joined((start, self.written, *sorted(made)))[1]) if made else start


#: Stands between a name and the place where an assignment reads it. No name can hold it.
_THERE = "\x1a"


def _with_names_there(hint: tuple[str, str], names: dict[str, str]) -> tuple[str, str]:
    """The hint of a value with each of ``names`` that it is made from written as its place has it."""

    def there(first: tuple[str, str]) -> tuple[str, str]:
        how, text = first
        head, dot, rest = text.partition(".") if how in ("alias", "name", "constructor", "call_attr") else ("", "", text)
        return how, f"{names.get(head, head)}{dot}{rest}"

    return _changed_at_heads(hint, there)


def _changed_at_heads(
    hint: tuple[str, str],
    change: Callable[[tuple[str, str]], tuple[str, str]],
    of_function: Collection[str] = (),
) -> tuple[str, str]:
    """A hint with each one that it starts from changed: that of ``x`` in ``x.a.b()``, those of all the values of ``x or y``. A ``handed``
    one whose function is a method of one of ``of_function``, the names of the function itself, is a call as any other: a parameter
    ``asyncio`` is no module."""
    how, text = hint
    if how == "call_item":
        index, *call = text.split("|", 2)
        return how, "|".join([index, *change((call[0], call[1]))])
    if how in ("one_of", "given"):
        return how, _joined(_changed_at_heads(part, change, of_function) for part in _options(hint))[1]
    if how == "holding":
        return _with_inner(hint, lambda part: _changed_at_heads(part, change, of_function)) or hint
    if how == "handed" and _named_first(plain := _options(hint)[0]) in of_function:
        return _changed_at_heads(plain, change, of_function)
    if how == "handed":
        return _handed(hint, lambda part: _changed_at_heads(part, change, of_function))
    if how not in ("elem", "falsy", "item") and (how == "name" or how not in _CHAIN_HOWS):
        return change(hint)
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy") else text.partition("|")
    return how, f"{step}{bar}{_pack(_changed_at_heads(_unpack(packed), change, of_function))}"


def _or_written(value: tuple[str, str] | None, written: tuple[str, str]) -> tuple[str, str]:
    """A value given to a name that has a written type, which holds where the value has none (``given``). Of a list, a set, a dict or a
    tuple made there, what is in it has the written type's piece: ``xs = [load()]`` of ``xs: list[Cart]``."""
    if value is None or value == _UNTYPED:
        return written
    if value[0] not in _BUILT_IN or value == ("filled", "tuple"):  # how many are in it is not known
        return "given", _joined((value, written))[1]
    kind = _built_in(value)
    if kind not in _FILLED_LATER and value[0] != "holding":
        return value
    type_text, held = (
        _held(value[1]) if value[0] == "holding" else (_type_holding(kind, len(_TAKEN_BY[kind])), [_UNTYPED] * len(_TAKEN_BY[kind]))
    )
    if kind in _TAKEN_BY:
        pieces = [(how, step + _pack(written)) for how, step in _TAKEN_BY[kind]]
    else:  # a tuple, for a ``tuple[A, B]`` or for a ``Sequence[A]``
        pieces = [_or_written(("item", f"{i}|{_pack(written)}"), ("elem", _pack(written))) for i in range(len(held))]
    return _holding(
        type_text, (_one_of(_or_written(part, piece) for part in _parts(hint)) for hint, piece in zip(held, pieces, strict=True))
    )


def _hints_at(rebound: dict[str, _Rebound], place: Any) -> dict[str, tuple[str, str]]:
    return {name: hint for name, each in rebound.items() if (hint := each.at(place)) is not None}


def _decorated_def(node: Any) -> tuple[Any | None, tuple[str, str] | None]:
    """(name node, hint) of a decorated ``def``: the name holds what the outermost decorator returns (decorators apply
    from the bottom up). (None, None) for a decorated class, which stays the class."""
    fn = node.child_by_field_name("definition")
    if fn is None or fn.type != "function_definition":
        return None, None
    layers = (
        _decorator_result_hint(_unparenthesized(c.named_children[0])) for c in node.children if c.type == "decorator" and c.named_children
    )
    known = list(_until_unknown(layers))
    return fn.child_by_field_name("name"), ("decorated", _LAYER.join(map(_pack, known))) if known else None


def _until_unknown(hints: Iterable[tuple[str, str] | None]) -> Iterator[tuple[str, str]]:
    for hint in hints:
        if hint is None:
            return
        yield hint


def _decorator_result_hint(expr: Any | None) -> tuple[str, str] | None:
    """The hint of what decorator ``expr`` makes of a def: ``d(...)`` -> ``applied`` (``d(...)(f)``), with the names it is given
    (``cls=Group``, ``1=Group``); a name ``d`` or ``m.d`` -> the hint of ``d(f)``; anything else -> None."""
    if expr is None:
        return None
    if expr.type == "call":
        inner = _chain_value_hint(expr)
        return ("applied", _GIVEN.join([_pack(inner), *_names_given(expr)])) if inner is not None else None
    name = name_text(expr)
    if expr.type == "identifier":
        return ("constructor", name)
    obj = expr.child_by_field_name("object") if expr.type == "attribute" else None
    return ("call_attr", name) if obj is not None and obj.type == "identifier" else None


def _names_given(call: Any) -> Iterator[str]:
    """The arguments of a call: a name that is given as ``cls=Group``, by its place as ``1=Group``; ``cls=`` for anything else, and
    ``*`` for some that nobody can count."""
    for place, argument in enumerate(call.child_by_field_name("arguments").named_children):
        if argument.type in ("list_splat", "dictionary_splat"):
            yield "*"
            continue
        by_name = argument.type == "keyword_argument"
        value = _unparenthesized(argument.child_by_field_name("value") if by_name else argument)
        name = name_text(value) if value is not None and value.type in ("identifier", "attribute") else ""
        yield f"{name_text(argument.child_by_field_name('name')) if by_name else place}={name}"


_FILLED_LATER = frozenset({"list", "set", "dict"})  # made empty, they say nothing of what is put into them


#: The steps that take out of a container what its numbers stand for (``_type_holding``); of a tuple it is ``item`` by its place.
_TAKEN_BY = {"list": [("elem", "")], "set": [("elem", "")], "Generator": [("elem", "")], "dict": [("elem", ""), ("item_of", "|")]}


def _built_in(hint: tuple[str, str]) -> str:
    """The builtin type of a ``_BUILT_IN`` hint."""
    return hint[1].partition("[")[0]


def _call_puts(statement: SyntaxNode) -> tuple[SyntaxNode, _Put] | None:
    """``xs.append(value)`` as a statement: the name, and what it puts in."""
    call = statement.named_children[0] if statement.named_children else None
    if call is None or call.type != "call":
        return None
    method, arguments = call.child_by_field_name("function"), call.child_by_field_name("arguments")
    if method is None or method.type != "attribute" or arguments is None:
        return None
    name, puts = method.child_by_field_name("object"), _PUTS.get(name_text(method.child_by_field_name("attribute")))
    if name is None or name.type != "identifier" or puts is None:
        return None
    given = [a for a in arguments.named_children if a.type != "comment"]
    if len(given) < len(puts) or any(a.type in _NOT_POSITIONAL for a in given):
        return name, [[None]]
    return name, [[_element_hint(given[i])] if holds else _put_in(given[i]) for i, holds in puts]


def _with_put_in(hint: tuple[str, str] | None, puts: list[_Put], *, made_empty: bool) -> tuple[str, str] | None:
    """A list, a set or a dict that the code makes, with what is put into it later; any other value as it is. ``made_empty``: where it
    is ``list()``, nothing is handed to that."""
    if hint is not None and hint[0] == "constructor" and hint[1] in ("list", "set", "dict"):
        hint = ("builtin" if made_empty else "filled", hint[1])
    kind = _built_in(hint) if hint is not None and hint[0] in _BUILT_IN else None
    if hint is None or kind not in _FILLED_LATER:
        return hint
    number = 2 if kind == "dict" else 1
    known: list[list[tuple[str, str] | None]] = [[] if hint[0] == "builtin" else [None] for _ in range(number)]
    if hint[0] == "holding":
        known = [[part] for part in _held(hint[1])[1]]
    for put in puts:  # ``xs[0] = value`` of a list says no more of the key, and of a dict only that says anything
        for i in range(number):
            known[i] += put[i - number] if len(put) >= number else [None]
    return _holding(_type_holding(kind, number), map(_one_of, known))


def _unpacked_bindings(target: Any, value: Any | None) -> list[tuple[Any, tuple[str, str] | None]]:
    """Each name ``a, b = value`` binds, with its hint: item i of the ``tuple[...]`` a call returns (``call_item``)
    or a name, ``self.<attr>`` or chain is declared (``item``). A name nested deeper in the target is unknown."""
    value = _unparenthesized(value)
    out: list[tuple[Any, tuple[str, str] | None]] = []
    if value is not None and value.type in ("expression_list", "tuple"):  # ``a, b = f(), 1``: each its own
        values = [c for c in value.named_children if c.type != "comment"]
        if len(values) == len(target.named_children) and all(
            c.type not in ("list_splat", "list_splat_pattern") for c in (*values, *target.named_children)
        ):
            for item, each in zip(target.named_children, values, strict=True):
                out.extend(
                    [(item, hint) for hint in _alternative_hints(each, _value_hint)] if item.type == "identifier" else _unknown_names(item)
                )
            return out
    called = _declared_call_hint(value) if value is not None else None
    source = None if called is not None or value is None else _iterable_hint(value)
    for i, item in zip(_place_of_each(target.named_children), target.named_children, strict=True):
        if item.type != "identifier" or i is None:
            out.extend(_unknown_names(item))
        elif called is not None:
            out.append((item, ("call_item", f"{i}|{called[0]}|{called[1]}")))
        else:
            out.append((item, _simplest(("item", f"{i}|{_pack(source)}")) if source is not None else None))
    return out


#: ``*args: T`` is a tuple of T, ``**kwargs: T`` a dict of it (the typing specification, "Annotating *args and **kwargs").
_STARRED = {"list_splat_pattern": "tuple[{}, ...]", "dictionary_splat_pattern": "dict[str, {}]"}


_LAYER, _GIVEN = "\x1d", "\x1c"  # between the decorators of a def, and before each name that one is given


def _entered_hint(item: SyntaxNode, value: SyntaxNode | None) -> tuple[str, str] | None:
    """``with value as x``: what ``value.__enter__()`` gives, in ``async with`` what ``value.__aenter__()`` does (Python
    reference, 8.5 "The with statement")."""
    base = _receiver_expr_hint(value)
    enter, _ = _context_manager_methods(item)
    return ("returns_of", f"{enter}|{_pack(base)}") if base is not None else None


_OWN_TYPE = ("own", "")  # among the values of an attribute: it has a type of its own, or its class body gives it a class


def _collect_self_assignments(
    func: SyntaxNode,
    module_hints: dict[str, tuple[str, str]],
    found: dict[str, set[tuple[str, str] | None]],
    place: tuple[KnowledgeGraph, Node],
    imported: Collection[str],
) -> None:
    params = func.child_by_field_name("parameters")
    own = next(_param_names(params), None) if params is not None else None
    body = func.child_by_field_name("body")
    if own is None or body is None:
        return
    stores = _stores(body)
    names = _names_for(own, stores)
    nested = [store for inner in _own_nodes(body, ("function_definition",), _HINT_FENCES) for store in _stores_within(inner, names)]
    names_at: Callable[[Any], Callable[[str], tuple[str, str] | None]] | None = None
    line = func.start_point[0] + 1
    for node, target, here in [*((*store, True) for store in stores), *((*store, False) for store in nested)]:
        if "." not in name_text(target):
            continue
        plain = here and node.type == "assignment" and target.type == "attribute"
        for attr in [target] if plain else _attributes_in(target):
            obj, name = attr.child_by_field_name("object"), attr.child_by_field_name("attribute")
            if obj is None or name_text(obj) not in names or name is None:
                continue
            values = found.setdefault(name_text(name), set())
            if not plain or name_text(obj) != own:  # another name may stand for another object where the store is
                values.add(None)
                continue
            if node.child_by_field_name("type") is not None:
                values.add(_OWN_TYPE)
                continue
            names_at = names_at or _names_of_method(func, module_hints, place)
            bind = names_at(node)
            given = [_bound_hint(hint, bind) for hint in _alternative_hints(node.child_by_field_name("right"), _value_hint)]
            values.update(_hint_read_at(hint, imported, line) if hint is not None else None for hint in given)


def _stores(body: SyntaxNode) -> list[tuple[SyntaxNode, SyntaxNode]]:
    """(statement, target) of each store in a function's own scope."""
    found = _own_nodes(body, tuple(_STORE_FIELDS), _HINT_FENCES)
    return [(node, target) for node in found if (target := node.child_by_field_name(_STORE_FIELDS[node.type])) is not None]


def _names_for(own: str, stores: list[tuple[SyntaxNode, SyntaxNode]]) -> set[str]:
    """The names a method has for its own object: ``own``, and ``page`` after ``page = self``."""
    given = [
        (name_text(target), name_text(value))
        for node, target in stores
        if node.type == "assignment" and target.type == "identifier" and (value := node.child_by_field_name("right")) is not None
    ]
    names = {own}
    while more := {name for name, value in given if value in names} - names:
        names |= more
    return names


def _stores_within(func: SyntaxNode, names: set[str]) -> list[tuple[SyntaxNode, SyntaxNode]]:
    """The stores of a function nested in a method, in which ``names`` still are the method's own object."""
    params = func.child_by_field_name("parameters")
    seen = names - set(_param_names(params))
    body = func.child_by_field_name("body")
    if not seen or body is None:
        return []
    inner = [store for each in _own_nodes(body, ("function_definition",), _HINT_FENCES) for store in _stores_within(each, seen)]
    return [*(store for store in _stores(body) if any(f"{name}." in name_text(store[1]) for name in seen)), *inner]


def _attributes_in(target: SyntaxNode) -> list[SyntaxNode]:
    """The attributes that a target sets: not ``self.x`` in ``self.x[k] = v``, which stays the object that it is."""
    if target.type == "attribute":
        return [target]
    return [a for c in target.named_children for a in _attributes_in(c)] if target.type in _TARGET_GROUPS else []


def _names_of_method(
    func: SyntaxNode,
    module_hints: dict[str, tuple[str, str]],
    place: tuple[KnowledgeGraph, Node],
) -> Callable[[SyntaxNode], Callable[[str], tuple[str, str] | None]]:
    """What a name is at a node of a method: its hint, None for a local name without one, ``classref`` for one bound elsewhere."""
    local, imports = _collect_local_bindings(func)
    module_hints = _seen_inside(func, module_hints, imports)
    rebound: dict[str, _Rebound] = {}
    everywhere = _collect_receiver_hints(func, outer=module_hints, scope=place, rebound=rebound)

    def names_at(node: SyntaxNode) -> Callable[[str], tuple[str, str] | None]:
        scope = everywhere | _hints_at(rebound, node)
        busy: set[str] = set()

        def bind(name: str) -> tuple[str, str] | None:
            if name not in scope and name not in local:
                return (module_hints.get(name) if name not in imports else None) or ("classref", name)
            if name in busy:  # ``x = x.next()``
                return None
            busy.add(name)
            found = _bound_hint(scope.get(name), bind)
            busy.discard(name)
            return found

        return bind

    return names_at


def _bound_hint(hint: tuple[str, str] | None, bind: Callable[[str], tuple[str, str] | None]) -> tuple[str, str] | None:
    """A hint of a method's scope that needs no name of the method any more; None where one of them is unknown."""
    if hint is None or hint == _UNTYPED:
        return None
    if hint[0] in ("self_attr", "annotation", "classref", "local_class", "local_def", "builtin", "filled", "above"):
        return hint
    how, text = hint
    if how == "holding":
        return _with_inner(hint, lambda part: _bound_hint(part, bind))
    if how in ("alias", "name"):
        found = ("name", text) if text in ("self", "cls") else bind(text)
        return found if found is not None and found[0] != "classref" else None  # ``self.x = Cart`` holds the class, no object
    if how == "constructor":
        found = bind(text) if text != "cls" else None
        return hint if text == "cls" or (found is not None and found[0] == "classref") else None
    if how == "call_attr":
        head, _, attr = text.rpartition(".")
        found = ("classref", head) if head in ("self", "cls") else bind(head.partition(".")[0])
        if found is None or found[0] == "classref":
            return hint if found is not None else None
        return ("returns_of", f"{attr}|{_pack(found)}") if "." not in head else None
    if how == "one_of":
        parts = [_bound_hint(part, bind) for part in _options(hint)]
        return _one_of(parts)
    if how == "given":
        value, written = _options(hint)
        return _or_written(_bound_hint(value, bind), written)
    if how == "handed":
        return _handed(hint, lambda part: _bound_hint(part, bind))
    if how == "call_item":  # ``a, b = f()``: item i of what the call gives
        index, inner_how, inner_text = text.split("|", 2)
        call = _bound_hint((inner_how, inner_text), bind)
        return hint if call == (inner_how, inner_text) else ("item", f"{index}|{_pack(call)}") if call is not None else None
    if how == "decorated":
        layers = list(_until_unknown(_bound_hint(_unpack(layer), bind) for layer in text.split(_LAYER)))
        return (how, _LAYER.join(map(_pack, layers))) if layers else None
    if how == "applied":
        packed, *given = text.split(_GIVEN)
        inner = _bound_hint(_unpack(packed), bind)
        return (how, _GIVEN.join([_pack(inner), *(_bound_name(each, bind) for each in given)])) if inner is not None else None
    if how not in ("elem", "item", "falsy", "lambda", "not_instance") and how not in _CHAIN_HOWS:
        return None
    step, bar, packed = ("", "", text) if how in _STEPLESS or how in ("elem", "falsy", "lambda") else text.partition("|")
    inner = _bound_hint(_unpack(packed), bind)
    return (how, f"{step}{bar}{_pack(inner)}") if inner is not None else None


def _bound_name(given: str, bind: Callable[[str], tuple[str, str] | None]) -> str:
    """An argument of ``_names_given`` out of the method: a name that is the method's own becomes one that no name says."""
    name, is_name, value = given.partition("=")
    found = bind(value.partition(".")[0]) if value else None
    return f"{name}{is_name}{value if found is not None and found[0] == 'classref' else ''}"


def _as_chain(hint: tuple[str, str], scope: dict[str, tuple[str, str]] | None) -> tuple[str, str]:
    """A hint in its chain form when it has one: ``self_attr`` x is ``attr_of x|self``; ``call_attr a.f`` with a
    name ``a`` this scope types (no class object) is ``returns_of f|a``, so a method of a declared stdlib container
    types it too. Any other hint as it is."""
    how, text = hint
    if how == "self_attr":
        return ("attr_of", f"{text}|{_pack(('name', 'self'))}")
    head, _, attr = text.rpartition(".")
    if how == "call_attr" and scope and head in scope and scope[head][0] != "classref":
        return ("returns_of", f"{attr}|{_pack(('name', head))}")
    return hint


def _with_first(hint: tuple[str, str], name: str) -> tuple[str, str]:
    """A call or a chain with another first name: ``lib.kit.Cart()`` for ``kit.Cart()``."""
    how, text = hint
    if how in ("constructor", "call_attr"):
        whole = f"{name}{text[len(text.partition('.')[0]) :]}"
        return "call_attr" if "." in whole else "constructor", whole
    if how == "name":
        first, *steps = name.split(".")
        chain = "name", first
        for step in steps:
            chain = "attr_of", f"{step}|{_pack(chain)}"
        return chain
    step, base = _chain_parts(how, text)
    return how, _pack(_with_first(base, name)) if how in _STEPLESS else f"{step}|{_pack(_with_first(base, name))}"


def _written(hint: tuple[str, str]) -> str | None:
    """The dotted name that a chain of names is, ``shop.views``; None with a call or a subscript in it."""
    how, text = hint
    if how == "name":
        return text
    if how != "attr_of":
        return None
    step, base = _chain_parts(how, text)
    before = _written(base)
    return f"{before}.{step}" if before is not None else None


#: Among ``_ClassResolver.beside``: a value that nobody can type, or one of several imports of a name, had a part in the answer. A type
#: checker cannot decide that either; between several types that are known it can.
_NOBODY_KNOWS = "?"


_PROTOCOL_CHECK = "protocol check"


def _assignments_hint(name: str, found: set[tuple[str, str] | None]) -> tuple[str, str] | None:
    """The hint of a name from every assignment to it: one hint, or several packed as ``one_of``, an unknown one among
    them. A rebinding ``x = x.f()`` that cannot be seeded is unknown."""
    known = {h for h in found if h is not None}
    return _one_of([*_seeded_rebindings(name, known), *(None for h in found if h is None)])


def _seeded_rebindings(name: str, hints: set[tuple[str, str]]) -> set[tuple[str, str] | None]:
    """``x = seed`` and ``x = x.f(...)``: each rebinding typed from the other assignments (its ``x`` := any of them),
    so the ``one_of`` check sees what every assignment holds; when they all agree on one class, x is that class after
    any of them. ``x = x`` (``x.f() if c else x``) adds no type and is left out. With no rebinding, or no other
    assignment, the hints stay as they are."""
    hints = hints - set(_itself(name))
    own = {_rebinding(name, h) for h in hints} - {None}
    rest = {h for h in hints if _rebinding(name, h) is None}
    if not own or not rest:
        return set(hints)
    head = _seed_head(rest)
    return set(rest) | {_bind_chain_names(h, lambda _: head) for h in own if h is not None}


def _seed_head(seeds: set[tuple[str, str]]) -> tuple[str, str]:
    """What ``x`` holds before ``x = x.f()``, as that chain's head: any of x's other assignments (``x = y``: y,
    typed where x is bound)."""
    heads = [("name", h[1]) if h[0] == "alias" else h for h in sorted(seeds)]
    return heads[0] if len(heads) == 1 else _joined(heads)


def _collect_receiver_hints(
    scope_node: Any,
    outer: dict[str, tuple[str, str]] | None = None,
    found: list[Any] | None = None,
    scope: tuple[KnowledgeGraph, Node] | None = None,
    rebound: dict[str, _Rebound] | None = None,
) -> dict[str, tuple[str, str]]:
    """Known types of local names in a function (or module) scope, as unresolved text.

    Returns name -> (how, text), how being ``annotation`` (``x: T`` parameter or
    assignment), ``constructor`` (``x = T(...)``) or
    ``call_attr`` (``x = A.b(...)``: a module-qualified constructor or a
    classmethod factory, decided at resolution). ``with v as x`` gives x what ``v.__enter__()`` returns. An unannotated name keeps a
    type only if every assignment to it agrees (``None`` assignments ignored):
    one hint, or several packed as ``one_of`` that must resolve to the same class.
    ``x = y`` takes y's hint (``outer``'s for a name this scope doesn't bind); a y
    bound nowhere is a class alias (``_Cart = Cart``). ``for x in it`` takes the
    element type of ``it`` (``elem``). A parameter with a written type that is assigned again may be of each; ``rebound`` takes what it is
    from place to place. ``scope`` is the graph and the function's node: an annotation's classes are
    then named as that place sees them (pipeline.class_scope).
    """
    declared: dict[str, tuple[str, str]] = {}
    seen: dict[str, set[tuple[str, str] | None]] = {}
    changed: set[str] = set()  # by ``+=``
    made_of: set[str] = set()  # not only by a call without arguments

    text = name_text

    def annotated(n: Any, *, inside: bool = True) -> tuple[str, str]:
        return in_words(text(n), inside=inside)

    def in_words(written: str, *, inside: bool) -> tuple[str, str]:
        found = written if scope is None else names_in_full(scope[0], written, scope[1], inside=inside)
        return "annotation", found if inside else read_at(found, imported, line)

    noted: list[tuple[str, tuple[str, str] | None, Any]] = []
    binding: Any = None  # the node that is read

    def note(name_node: Any | None, hint: tuple[str, str] | None) -> None:
        if name_node is not None and name_node.type == "identifier":
            noted.append((text(name_node), hint, binding))

    def unknown_targets(n: Any | None) -> None:
        if n is None:
            return
        if n.type == "identifier":
            note(n, None)
        elif n.type == "subscript":
            put_into(n.child_by_field_name("value"), [[None], [None]])
        elif n.type in _TARGET_GROUPS:
            for c in n.named_children:
                unknown_targets(c)

    def note_each(bindings: list[tuple[Any, tuple[str, str] | None]]) -> None:
        for name_node, hint in bindings:
            note(name_node, hint)

    filled: dict[str, list[_Put]] = {}

    def put_into(name_node: Any | None, put: _Put) -> None:
        if name_node is not None and name_node.type == "identifier":
            filled.setdefault(text(name_node), []).append(put)

    params = scope_node.child_by_field_name("parameters") if scope_node.type == "function_definition" else None
    param_names: set[str] = set()
    imported, line = (imported_in(scope_node), _line_around(scope_node)) if params is not None else (frozenset[str](), 0)
    if params is not None:
        for p in params.named_children:
            pname = (
                p
                if p.type == "identifier"
                else p.child_by_field_name("name") or next((c for c in p.named_children if c.type == "identifier"), None)
            )
            if pname is not None and pname.type == "identifier":
                param_names.add(text(pname))
            if p.type in ("typed_parameter", "typed_default_parameter"):
                name = p.child_by_field_name("name")
                if name is None:
                    name = next((c for c in p.named_children if c.type == "identifier"), None)
                ann = p.child_by_field_name("type")
                if name is not None and name.type == "identifier" and ann is not None:
                    declared[text(name)] = annotated(ann, inside=False)
                star = next((c for c in p.named_children if c.type in _STARRED), None)
                if star is not None and ann is not None and star.named_children:
                    name = star.named_children[0]
                    param_names.add(text(name))
                    declared[text(name)] = "annotation", _STARRED[star.type].format(annotated(ann, inside=False)[1])

    body = scope_node.child_by_field_name("body") if scope_node.type == "function_definition" else scope_node
    written = {name for name in declared if name in param_names}
    for child in _own_nodes(body, _HINT_TYPES, _HINT_FENCES, found) if body is not None else ():
        binding = child
        t = child.type
        if t == "assignment":
            left = child.child_by_field_name("left")
            ann = child.child_by_field_name("type")
            right = _unparenthesized(child.child_by_field_name("right"))  # ``x = (a if c else b)``
            if left is not None and left.type == "identifier":
                if ann is not None and text(left) in written:  # ``x: Cart = Cart(x)`` for a parameter: from there on
                    note(left if right is not None else None, annotated(ann))
                elif ann is not None:
                    declared[text(left)] = annotated(ann)
                else:  # every value it may take (``a if c else b``, ``a or b``) must agree on a class
                    for hint in _alternative_hints(right, _value_hint):
                        note(left, hint)
                    if right is not None and (right.type != "call" or _count_call_args(right)):
                        made_of.add(text(left))
            elif left is not None and left.type in ("pattern_list", "tuple_pattern"):
                note_each(_unpacked_bindings(left, right))
            elif (
                left is not None
                and left.type == "subscript"
                and right is not None
                and left.child_by_field_name("subscript").type != "slice"
            ):
                put_into(left.child_by_field_name("value"), [_put_in(left.child_by_field_name("subscript")), _put_in(right)])
            else:
                unknown_targets(left)
        elif t == "for_statement":
            note_each(_loop_bindings(child))
        elif t == "decorated_definition":
            note(*_decorated_def(child))
        elif t == "expression_statement":
            if (put := _call_puts(child)) is not None:
                put_into(*put)
        elif t == "augmented_assignment":
            left, more = child.child_by_field_name("left"), child.child_by_field_name("right")
            put_into(left, [[_element_hint(more)]])
            if left.type == "identifier":
                changed.add(text(left))
            else:
                unknown_targets(left)
        elif t == "named_expression":
            for hint in _alternative_hints(child.child_by_field_name("value"), _value_hint):
                note(child.child_by_field_name("name"), hint)
        elif t == "as_pattern":
            alias = child.child_by_field_name("alias")
            target = alias.named_children[0] if alias is not None and alias.named_children else None
            value = child.named_children[0] if child.named_children else None
            if child.parent is not None and child.parent.type == "with_item":
                note(target, _entered_hint(child.parent, value))
            elif (
                child.parent is not None
                and child.parent.type == "except_clause"
                and value is not None
                and value.type in ("identifier", "attribute")
            ):
                note(target, annotated(value))  # ``except E as e``
            else:
                unknown_targets(alias)
    hints = dict(declared)
    again = {name: declared[name] for name, hint, _ in noted if name in written and hint is not None}
    given: dict[str, dict[tuple[int, str], list[tuple[str, str] | None]]] = {}
    places: dict[str, tuple[str, Any]] = {}  # a name of ``again`` as another assignment reads it: ``y = x`` -> that x, and where
    of_function = param_names.union(name for name, *_ in noted)
    for name, hint, node in noted:
        if hint is not None and "handed" in _pack(hint):
            hint = _changed_at_heads(hint, lambda h: h, of_function)
        if hint is not None and "sent" in _pack(hint):
            hint = _changed_at_heads(hint, lambda h: in_words(h[1], inside=False) if h[0] == "sent" else h)
        if again and hint is not None:
            itself = hint in _itself(name) or _rebinding(name, hint) is not None  # ``x = x.f()``: ``_Rebound`` reads it
            there = {other: f"{other}{_THERE}{node.start_byte}" for other in again if other != name or not itself}
            hint = _with_names_there(hint, there)
            places.update({called: (other, node) for other, called in there.items() if called in hint[1]})
        if name in filled:
            hint = _with_put_in(hint, filled[name], made_empty=name not in made_of)
        seen.setdefault(name, set()).add(hint)
        given.setdefault(name, {}).setdefault((node.start_byte, node.type), []).append(hint)
    for name in filled.keys() | changed:
        values = seen.setdefault(name, set())
        if name in changed and any(value is None or value[0] != "holding" for value in values):  # no ``xs += more`` on a list
            values.add(None)
    for name, first in again.items():
        values = _seeded_rebindings(name, {first, *(h for h in seen[name] if h is not None)}) - {first}
        hints[name] = _one_of([first, *(_or_written(value, first) for value in values)]) or first
    for name, values in seen.items():
        if name not in hints and (hint := _assignments_hint(name, values)) is not None:
            hints[name] = hint
    bound = set(declared) | set(seen) | param_names | set(places)
    read_there: dict[tuple[str, int], tuple[str, str] | None] = {}
    busy: set[str] = set()

    def bind_there(called: str, depth: int) -> tuple[str, str] | None:
        name, node = places[called]
        if called in busy:  # ``y = x.f(); x = y.g()`` in a loop: what they are in the whole function
            return deref(hints[name], depth + 1)
        if (called, depth) not in read_there:
            busy.add(called)
            read_there[called, depth] = rebounds[name].at(node, depth + 1)
            busy.discard(called)
        return read_there[called, depth]

    def bind(name: str, depth: int) -> tuple[str, str] | None:
        """``name``'s hint as this scope sees it (its own binding, else the enclosing scope's), dereferenced."""
        if name in places:
            return bind_there(name, depth) if depth < 4 else None
        found = hints.get(name) if name in bound else (outer or {}).get(name)
        return deref(found, depth + 1) if found is not None and depth < 4 else None

    def bind_chain(hint: tuple[str, str], depth: int) -> tuple[str, str] | None:
        """A chain hint with its head name typed here (``cart`` in ``cart.first``), as ``x = cart`` would be."""
        return _bind_chain_names(hint, lambda name: deref(("alias", name), depth + 1) if depth < 4 else None)

    def deref_iterable(inner: tuple[str, str], depth: int) -> tuple[str, str] | None:
        """``for x in it``: a name's or a chain's hint bound here; any other hint dereferenced (an element's own
        iterable, in ``for k, v in it``)."""
        if inner[0] == "name":
            return bind(inner[1], depth)
        return bind_chain(inner, depth) if inner[0] in _CHAIN_HOWS else deref(inner, depth + 1)

    def deref(hint: tuple[str, str], depth: int = 0) -> tuple[str, str] | None:
        """Resolve ``x = y`` (one_of members too); unknown y -> None."""
        how, text = hint
        if how == "alias":  # y bound nowhere here is a class alias (``_Cart = Cart``)
            if text in ("self", "cls") and text not in hints:
                return ("name", text)  # ``x = self``: typed as ``self`` is, from the enclosing class
            return bind(text, depth) if text in bound or text in (outer or {}) else ("classref", text)
        if how == "falsy":
            return _as_falsy(deref(_unpack(text), depth + 1), falsy=True)
        if how == "lambda":
            made = deref(_unpack(text), depth + 1)
            return (how, _pack(made)) if made is not None else None
        if how == "one_of":
            return _one_of([deref(part, depth + 1) for part in _options(hint)])
        if how == "holding":
            return _with_inner(hint, lambda part: deref(part, depth + 1))
        if how == "given":
            value, first = _options(hint)
            return _or_written(deref(value, depth + 1), first)
        if how == "handed":
            return bind_chain(hint, depth)
        if how == "decorated":
            layers = list(_until_unknown(deref(_unpack(x), depth + 1) for x in text.split(_LAYER)))
            return (how, _LAYER.join(map(_pack, layers))) if layers else None
        if how == "elem":
            inner = deref_iterable(_unpack(text), depth)
            return _simplest((how, _pack(inner))) if inner is not None else None
        if how == "applied":
            packed, *given = text.split(_GIVEN)
            inner = deref_iterable(_unpack(packed), depth)
            return (how, _GIVEN.join([_pack(inner), *given])) if inner is not None else None
        if how == "item":  # ``a, b = t``: ``t`` typed here
            index, packed = text.split("|", 1)
            inner = deref_iterable(_unpack(packed), depth)
            return _simplest((how, f"{index}|{_pack(inner)}")) if inner is not None else None
        if how in _CHAIN_HOWS:  # ``x = cart.first``: type ``cart`` here, where x is bound
            chain = bind_chain(hint, depth)
            return _simplest(chain) if chain is not None else None
        return hint

    rebounds = {name: _Rebound(name, first, given[name], deref) for name, first in again.items()}
    if rebound is not None:
        rebound.update(rebounds)
    out: dict[str, tuple[str, str]] = {}
    for name, hint in hints.items():
        resolved = deref(hint)
        if resolved is not None:
            out[name] = resolved
    out.update({name: there for name in places if (there := bind(name, 0)) is not None})
    return out


_SELF_TYPES = frozenset({"Self", "typing.Self", "typing_extensions.Self", "t.Self"})
