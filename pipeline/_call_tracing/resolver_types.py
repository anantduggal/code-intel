"""Call tracing: resolver types."""

from __future__ import annotations

import builtins
import functools
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from tree_sitter import Parser

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline._call_tracing.bindings import _GIVEN, _LAYER, _PROTOCOL_CHECK, _SELF_TYPES, _as_chain, _built_in, _or_written
from pipeline._call_tracing.expressions import _ENTERS, _yields
from pipeline._call_tracing.imports import _TRUTH, _TRUTH_GIVEN, _fixture_call, _has_method, _library_type
from pipeline._call_tracing.indices import _unless_its_own
from pipeline._call_tracing.model import _SURELY, PY_LANGUAGE
from pipeline._call_tracing.scope_syntax import (
    _BUILT_IN,
    _GATHER,
    _HAND_ON,
    _STEPLESS,
    _TAKES,
    _UNTYPED,
    _bind_chain_names,
    _chain_parts,
    _options,
    _pack,
    _taken,
    _unpack,
)
from pipeline._call_tracing.type_text import (
    _callable_return,
    _element_type,
    _normalize_annotation,
    _subscript_type,
    _tuple_item,
    _union_members,
    _unwrap_optional,
    _written_with,
)
from pipeline.parse_cache import cached_parse
from pipeline.py_declared_types import name_text
from pipeline.py_fixtures import Fixtures

if TYPE_CHECKING:
    from pipeline._call_tracing.model import _T, _CheckedSlot, _Exact, _Read
    from pipeline._call_tracing.resolver import _ClassResolver


def from_hint(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None = None,
    scope: dict[str, tuple[str, str]] | None = None,
    depth: int = 0,
) -> str | None:
    """The class a hint names, in ``file_path``'s scope. ``ctx_class`` is the enclosing class (for
    ``self``/``cls``/``Self``); ``scope`` types the head of ``x.m()`` hints. Unknown -> None.

    Each hint kind is one rule in ``_HINT_RULES``, after ``_as_chain``."""
    if depth > 4:
        return None
    hint = _as_chain(hint, scope)
    rule = self._HINT_RULES.get(hint[0])
    return rule(self, hint, file_path, ctx_class, scope, depth) if rule is not None else None


def exact(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None = None,
    scope: dict[str, tuple[str, str]] | None = None,
    depth: int = 0,
    own: _Exact = None,
) -> _Exact:
    """Whether the code shows that a value is of the class ``from_hint`` gives and of none below it: a constructor made it,
    here or in the unannotated function or attribute that it comes from. None: no, its type is declared somewhere (a
    parameter, a field, a result, an element), and there an object of a subclass fits as well. Else yes, if no subclass has
    its own of the members named: ``shop.make()`` of a declared ``shop`` can run another ``make``. ``own``: the same of
    ``self``, for what a method of ``ctx_class`` returns."""
    if depth > 4:
        return None
    how, text = _as_chain(hint, scope)
    again = functools.partial(self.exact, file_path=file_path, ctx_class=ctx_class, scope=scope, depth=depth + 1, own=own)
    if how in ("classref", "local_class"):
        return _SURELY
    if how == "given":
        value, written = _options(hint)
        cls = self.from_hint(value, file_path, ctx_class, scope, depth)
        return again(value) if cls is not None and not self._below(cls, value, written, file_path) else None
    if how == "stepped":
        start, _, *steps = _options((how, text))
        made = [_bind_chain_names(step, lambda _: start) for step in steps]
        return self._all_exact([start, *made], file_path, ctx_class, scope, depth + 1, own)
    if how == "fixture":
        fixture = self._fixture(hint)
        return self._returns_exactly(fixture, self._class_around(fixture), None) if fixture is not None else None
    if how == "result":
        return self._returns_exactly(self.graph.get_node(text), ctx_class, own)
    if how == "above" or (how in ("name", "constructor") and text in ("self", "cls")):
        return own
    if how == "one_of":
        return self._all_exact(self._values((how, text), file_path, ctx_class, scope, depth), file_path, ctx_class, scope, depth + 1, own)
    if how == "await_of":
        return again(_unpack(text))
    if how == "handed":
        name, given = self._handed_on((how, text), file_path)
        return again(given[0]) if name != _GATHER else None
    if how == "name":
        found = self._name_hint(text, scope)
        return again(found) if found is not None else None
    if how == "called" or (how == "constructor" and scope and text in scope):
        value = _unpack(text) if how == "called" else self._held_by_name(text, file_path, scope)
        if value is None or value[0] == "classref":
            return None
        made, fn, of = self._callee_of(value, file_path, ctx_class, scope, depth)
        if made is not None:
            return _SURELY
        return self._returns_exactly(fn, of, _SURELY if of is None else None)
    if how in ("constructor", "call_attr"):
        if self.class_ref(text, file_path) is not None:
            return _SURELY
        _, fn, owner = self._callee(how, text, file_path, ctx_class, scope, depth)
        head = text.rpartition(".")[0]
        on = own if head in ("self", "cls") else _SURELY if owner is None or self.class_ref(head, file_path) is not None else None
        return self._returns_exactly(fn, owner, on)
    if how in _TAKES and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
        return self.exact(*held, depth=depth + 1, own=own) if held[3] is not None else None  # another class may set the field anew
    if how in ("attr_of", "returns_of"):
        step, base = _chain_parts(how, text)
        owner = self._chain_owner(base, file_path, ctx_class, scope, depth)
        if owner is not None:
            on = own if base == ("name", "self") else again(base)
            if how == "attr_of":
                return self.exact_attr(owner, step, on, depth)
            method = self._method(owner, step, base, file_path)
            if step in _ENTERS and (method is None or self._gives_itself(method, owner)):
                return on
            return self._returns_exactly(method, owner, on)
        if how == "returns_of" and (name := self._called_by_name(base, step, scope)) is not None:
            return again(("call_attr", name))
    return None


def exact_attr(self: _ClassResolver, owner: str, attr: str, on: _Exact, depth: int = 0) -> _Exact:
    """``exact`` of what the attribute holds. ``on``: the same of the object, whose class is ``owner`` or below."""
    raw, where = self.attr_hint(owner, attr)
    found = self.exact((raw[0], raw[1]), where, owner, depth=depth + 1, own=on) if raw is not None else None
    return _unless_its_own(found, on, owner, attr)


def _returns_exactly(self: _ClassResolver, fn: Node | None, owner: str | None, on: _Exact) -> _Exact:
    """``exact`` of what ``fn(...)`` gives, called on an object or a class of which ``on`` says the same."""
    if fn is None:
        return None
    ret = self._return_type(fn)
    if ret:
        return on if _normalize_annotation(ret) in _SELF_TYPES or self._gives_its_own_type(fn, ret) else None
    found = self._memo(self._exact_cache, (fn.id, owner, on), None, self._returned_exactly, fn, owner, on)
    return _unless_its_own(found, on, owner, fn.name) if owner is not None else found


def _returned_exactly(self: _ClassResolver, fn: Node, owner: str | None, own: _Exact) -> _Exact:
    hints, scope = self._returned_hints(fn)
    with self._read_from(fn.file_path, fn.start_line or 0):
        return self._all_exact(hints, fn.file_path, owner, scope, 1, own)


def _all_exact(
    self: _ClassResolver,
    hints: Sequence[tuple[str, str] | None],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
    own: _Exact,
) -> _Exact:
    """``exact`` of a value that is one of several. Not where ``_the_one`` gives the class above the others: ``Base() if plain
    else Special()``."""
    # each value by itself, as in ``_the_one``: what they all may be together grows with the combinations
    known = {
        h: classes
        for h in hints
        if h is not None
        and (
            classes := [
                cls for cls in self.ways.answers(lambda h=h: self.from_hint(h, file_path, ctx_class, scope, depth))[0] if cls is not None
            ]
        )
    }
    classes = {
        cls for each in known.values() for cls in each
    }  # beside one that nobody can type the link is only possible, whatever is exact
    if not classes or (len(classes) > 1 and self._above_all(classes) is not None):
        return None
    found = [each for h in known for each in self.ways.answers(lambda h=h: self.exact(h, file_path, ctx_class, scope, depth, own))[0]]
    return _SURELY.union(*found) if None not in found else None  # type: ignore[union-attr, arg-type]


def _fixture_rule(self: _ClassResolver, hint: tuple[str, str], *_: Any) -> str | None:
    """``fixture`` ``<name>|<function>``: the class of what the fixture that pytest finds for the function gives."""
    fixture = self._fixture(hint)
    if fixture is None:
        return None
    ret, owner = self._return_type(fixture), self._class_around(fixture)
    given = _element_type(ret) if ret and _yields(self._defs(fixture.file_path).get(fixture.start_line or 0)) else None
    return self.class_ref(given, fixture.file_path) if given else self._returns(fixture, owner)


def fixtures_of(self: _ClassResolver, path: str, asking: Iterable[Node]) -> Iterator[Edge]:
    """A link from each test and fixture of the file to the fixtures that pytest runs for it, and to each that runs for all tests of a
    class, a file or a folder (``autouse=True``) one from the class, or the test file or ``conftest.py``, that holds it."""
    for holder, fixture in self.fixtures.always.get(path, ()):
        yield Edge(holder, fixture.id, EdgeType.CALLS, 1.0, _fixture_call(fixture))
    for node in asking:
        for name, always in self.fixtures.used_by(node, self._lineage, self._note):
            found, unsure = self.ways.answers(lambda node=node, name=name: self.fixtures.found(node, name, *self._how_to_look))
            for fixture in found:
                if fixture is not None:
                    yield Edge(node.id, fixture.id, EdgeType.CALLS, 1.0 if always and not unsure else MAY_RUN, _fixture_call(node))


def fixture(self: _ClassResolver, function: str, name: str) -> Node | None:
    """The fixture that pytest gives a function, by its id, as the parameter of that name."""
    return self._fixture(("fixture", f"{name}|{function}"))


def _fixture(self: _ClassResolver, hint: tuple[str, str]) -> Node | None:
    name, _, asking = hint[1].partition("|")
    node = self.graph.get_node(asking)
    return self.fixtures.given(node, name, *self._how_to_look) if node is not None else None


@property
def _how_to_look(self: _ClassResolver) -> tuple[Callable[[str], list[str]], Callable[[str, str], str | None], Callable[[str], None]]:
    """For ``Fixtures``: the classes above one, what a name is by a file's imports, and who is told of the files that were read."""
    return self._lineage, lambda path, there: self.imports.get((path, there)) or self.star_member(path, there), self._note


def _class_around(self: _ClassResolver, method: Node) -> str | None:
    around = f"{method.id.rsplit(':', 1)[0].rpartition('.')[0]}:{NodeKind.CLASS}"
    return around if method.kind == NodeKind.METHOD and self.graph.get_node(around) is not None else None


@functools.cached_property
def fixtures(self: _ClassResolver) -> Fixtures:
    return Fixtures(self.graph, self._source)


def _result_rule(self: _ClassResolver, hint: tuple[str, str], file_path: str, ctx_class: str | None, *_: Any) -> str | None:
    """``result`` <node id>: what a property without a written type returns, asked on ``ctx_class``."""
    return self._returns(self.graph.get_node(hint[1]), ctx_class)


def _annotation_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    _depth: int,
) -> str | None:
    """``x: T``: T, the enclosing class for ``Self``."""
    if ctx_class is not None and hint[1].strip("'\"") in _SELF_TYPES:
        return ctx_class
    return self.class_ref(hint[1], file_path, scope)


def _checked_class_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    _ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    _depth: int,
) -> str | None:
    members = hint[1].split(" | ")
    values = []
    unknown = False
    for member in members:
        cls = self._checked_class(member, file_path, scope)
        values.append(cls)
        if cls is None:
            outside = self._outside_type(member, file_path)
            if type(_library_type(outside)) is type:
                self.beside.add(outside)
            else:
                unknown = True
    if unknown:
        self._undecided()
    return self.ways.take(list(dict.fromkeys(values)), unsure=unknown)


def _checked_class(
    self: _ClassResolver,
    name: str,
    file_path: str,
    scope: Mapping[str, tuple[str, str]] | None,
    *,
    nominal_only: bool = False,
) -> str | None:
    """A protocol declaration may explain the call without deciding whose implementation runs."""
    cls = self.class_ref(name, file_path, scope) if name else None
    node = self.graph.get_node(cls) if cls is not None else None
    if node is None:
        return None
    bases = (node.metadata or {}).get("base_classes", ())
    if any(self.typing_name(node.file_path, base.partition("[")[0]) == "Protocol" for base in bases):
        if nominal_only:
            return None
        self.beside.add(_PROTOCOL_CHECK)
    return cls


def _classref_rule(self: _ClassResolver, hint: tuple[str, str], file_path: str, *_: Any) -> str | None:
    """The class object itself (``_Cart = Cart``)."""
    return self.class_ref(hint[1], file_path)


def _local_class_rule(self: _ClassResolver, hint: tuple[str, str], *_: Any) -> str | None:
    """A class defined in an enclosing def (``local_class`` <node id>): its name is no module symbol."""
    return hint[1]


def _call_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``T(...)`` / ``a.f(...)``: the class constructed, else the callee's return type; ``f(...)`` of a name this
    scope declares: ``_declared_call``."""
    declared = scope.get(hint[1]) if scope and hint[0] == "constructor" else None
    if (made := self._declared_call(declared, file_path)) is not None:
        return made
    cls_id, fn, owner = self._callee(hint[0], hint[1], file_path, ctx_class, scope, depth)
    by_value = hint[0] == "constructor" and self._held_by_name(hint[1], file_path, scope) is not None
    return cls_id if cls_id is not None else self._gives_at_once(fn, owner) if by_value else self._returns(fn, owner)


def _gives_at_once(self: _ClassResolver, fn: Node | None, owner: str | None) -> str | None:
    """What the call of a value gives before anybody awaits it: a coroutine has nothing of what the ``async def`` returns."""
    return None if fn is not None and fn.is_async else self._returns(fn, owner)


def _declared_call(self: _ClassResolver, declared: tuple[str, str] | None, file_path: str) -> str | None:
    """What calling a name with this scope hint makes: the class C defined in an enclosing def (``local_class``:
    its name is no module symbol); the T of a name declared ``f: Callable[..., T]``."""
    if declared is None:
        return None
    if declared[0] == "local_class":
        return declared[1]
    ret = _callable_return(declared[1]) if declared[0] == "annotation" else None
    return self.class_ref(ret, file_path) if ret else None


def _chain_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    if hint[0] == "called":  # what it runs is kept, and ``exact`` asks for that, too: the class of the one is not how sure the other is
        return self._chain_class(*hint, file_path, ctx_class, scope, depth)
    return self._step(self._chain_class, None, hint, file_path, ctx_class, scope, depth)


def _step(
    self: _ClassResolver,
    work: Callable[..., _T],
    pending: _T,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _T:
    """One step of a chain, or a value given to a name with a written type, worked out once in a scope: the step after it asks for its class and for its text, and each of these asks
    for both of the step before. Kept, all that it may be is one question of the step after it (``_Ways``); else the choices of all
    steps multiply."""
    own = self.imports.own
    self._scopes[id(scope)] = scope  # as long as its steps are kept, no other scope has its id
    key = (
        work.__name__,
        *hint,
        file_path,
        ctx_class,
        id(scope),
        min(depth, 5),
        own.file_path,
        own.scope,
    )  # from 5 on nothing follows a name
    asked = work.__name__, *hint, file_path, ctx_class, id(scope)  # a run may come to it in another depth
    return self._worked_out(self._steps, key, pending, work, *hint, file_path, ctx_class, scope, depth, asked=asked)


def forget_steps(self: _ClassResolver) -> None:
    """What is kept of the scopes of one file helps no other."""
    self._steps.clear()
    self._scopes.clear()


def _one_of_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """Several hints (``x = A() if c else b``): their class when they all name the same one."""
    parts = self._values(hint, file_path, ctx_class, scope, depth)
    self.beside.update(_built_in(part) for part in parts if part[0] in _BUILT_IN)
    return self._the_one(
        lambda part=part: self.from_hint(part, file_path, ctx_class, scope, depth) for part in parts if part[0] not in _BUILT_IN
    )


def _handed_on(self: _ClassResolver, hint: tuple[str, str], file_path: str) -> tuple[str, list[tuple[str, str]]]:
    """Of a ``handed`` hint the full name of the function, if it is one of ``asyncio``'s, and the hints of its arguments; else "" and
    the call as any other."""
    plain, *given = _options(hint)
    name = self.outside_name(file_path, plain[1]) or ""
    return (name, given) if name in _HAND_ON or name == _GATHER else ("", [plain])


def _handed_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """The call as any other: a task, a future and a list are no class of the project."""
    name, given = self._handed_on(hint, file_path)
    return self.from_hint(given[0], file_path, ctx_class, scope, depth) if not name else None


def _gathered(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    scope: dict[str, tuple[str, str]] | None,
    depth: int = 0,
) -> list[tuple[str, str]] | None:
    """The hints of the results that ``await asyncio.gather(...)`` gives in order, through names; None for any other value."""
    how, text = hint
    inner = self._name_hint(text, scope) if how == "name" else None
    if inner is not None and depth < 4:
        return self._gathered(inner, file_path, scope, depth + 1)
    base = _unpack(text) if how == "await_of" else None
    if base is not None and base[0] == "name":
        base = self._name_hint(base[1], scope)
    if base is None or base[0] != "handed":
        return None
    name, given = self._handed_on(base, file_path)
    if name != _GATHER:
        return None
    return [("each", _pack(("await_of", part[1]))) if part[0] == "each" else ("await_of", _pack(part)) for part in given]


def _given_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """A value assigned to a parameter that has a written type: its own class, or where nobody can tell that the written one; and
    where that is a class below alone, as with ``x: Button`` after ``x = x.parent`` of a declared ``Widget``: x holds no other."""
    return self._step(self._given_class, None, hint, file_path, ctx_class, scope, depth)


def _given_class(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    value, written = _options((how, text))
    beside = set(self.beside)
    found = self.from_hint(value, file_path, ctx_class, scope, depth)
    if found is None:
        self.beside = beside
        if (builtin := self._builtin_type(value, file_path, ctx_class, scope, depth)) is not None:
            self.beside.add(builtin)
            return None
        return self.from_hint(written, file_path, ctx_class, scope, depth)
    below = self._below(found, value, written, file_path)
    return self.ways.take(below, unsure=len(below) > 1) if below else found


def _given_text(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """The declared type text of such a value: its own, or where it has none, or is a class above it, the written one."""
    value, written = _options((how, text))
    ann, where = self._declared_text(value, file_path, ctx_class, scope, depth)
    cls = self.from_hint(value, file_path, ctx_class, scope, depth)
    if (ann or cls is not None) and not (cls is not None and self._below(cls, value, written, file_path)):
        return ann, where
    return self._declared_text(written, file_path, ctx_class, scope, depth)


def _stepped_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """A name with a written type that is set from itself on some of the ways: ``x = x.next()`` in a loop or under an ``if``. It holds
    what it started from, or what any of the steps makes of that, or of what a step made."""
    return self._step(self._stepped_class, None, hint, file_path, ctx_class, scope, depth)


def _stepped_class(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    start, written, *steps = _options((how, text))
    found, unsure = self.ways.answers(lambda: self.from_hint(start, file_path, ctx_class, scope, depth))
    classes = [cls for cls in found if cls is not None]
    for cls in classes:  # it grows, but no class comes twice
        for step in steps:
            value = _or_written(_bind_chain_names(step, lambda _, cls=cls: ("of_class", cls)), written)
            made, doubt = self.ways.answers(lambda value=value: self.from_hint(value, file_path, ctx_class, scope, depth))
            classes += [each for each in made if each is not None and each not in classes]
            unsure = unsure or doubt or None in made
    return self.ways.take(classes, unsure=unsure or len(classes) > 1) if classes else None


def _checked_flow_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    return self._step(self._checked_flow_class, None, hint, file_path, ctx_class, scope, depth)


def _checked_flow_class(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """Propagate each possible class once through each assignment that reads it."""
    flow: list[_CheckedSlot] = json.loads(text)
    following: dict[int, list[tuple[int, tuple[str, str] | None]]] = defaultdict(list)
    known: list[set[str | None]] = [set() for _ in flow]
    work: list[tuple[int, str | None]] = []
    evaluated: dict[tuple[str, str], tuple[list[str | None], bool]] = {}

    def hold(slot: int, cls: str | None) -> None:
        if cls not in known[slot]:
            known[slot].add(cls)
            work.append((slot, cls))

    def read(slot: int, value: tuple[str, str] | None) -> None:
        if value is None:
            hold(slot, None)
            return
        if value not in evaluated:
            evaluated[value] = self.ways.each(lambda: self.from_hint(value, file_path, ctx_class, scope, depth))
        values, unsure = evaluated[value]
        for cls in values:
            hold(slot, cls)
        if unsure:
            hold(slot, None)

    for slot, (values, parents) in enumerate(flow):
        for value in values:
            read(slot, (value[0], value[1]) if value is not None else None)
        for parent, step in parents:
            following[parent].append((slot, (step[0], step[1]) if step is not None else None))
    while work:
        parent, cls = work.pop()
        for slot, step in following[parent]:
            if step is not None and cls is not None:
                read(slot, _bind_chain_names(step, lambda _, cls=cls: ("of_class", cls)))
            else:
                hold(slot, cls)
    classes = sorted(cls for cls in known[0] if cls is not None)
    if None in known[0]:
        self._undecided()
        return self.ways.take([*classes, None], unsure=bool(classes))
    return self.ways.take(classes, unsure=len(classes) > 1) if classes else None


def _of_class_rule(self: _ClassResolver, hint: tuple[str, str], *_: Any) -> str | None:
    """An object of a class that is known already."""
    return hint[1]


def _below(self: _ClassResolver, cls: str, value: tuple[str, str], written: tuple[str, str], file_path: str) -> list[str]:
    """The classes of a written type that stand below ``cls``, the class of ``value``. None where the type names ``cls`` itself, too
    (``Response | Json``), or where the value is made right here, ``Response()``. The type is only compared: what else it names, ``str``
    of ``str | Cart``, says nothing of the value."""
    outer = set(self.beside)
    found = self.type_classes(written[1], file_path) if written[0] == "annotation" else frozenset()
    self.beside = outer
    if cls in found or (value[0] == "constructor" and self.class_ref(value[1], file_path) == cls):
        return []
    return sorted(c for c in found if cls in self._certain_bases(c))


def _builtin_type(
    self: _ClassResolver,
    value: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """The class of Python's own that a value is made of or declared to be: ``dict(x)``, ``text(x)`` of ``def text(x) -> str``, or of a
    ``def`` that returns a dict written out. None for any other, and for ``object``, which says nothing."""

    def own(name: str) -> str | None:
        return name if name != "object" and isinstance(getattr(builtins, name, None), type) else None

    if value[0] in _BUILT_IN:
        return _built_in(value)
    if value[0] == "constructor" and own(value[1]) is not None and not self.import_binds(file_path, value[1]):
        return value[1] if (file_path, value[1]) not in self.same_file and value[1] not in (scope or {}) else None
    fn, _ = self._called_def(value, file_path, ctx_class, scope, depth)
    if fn is None:
        return None
    ann = self._return_type(fn)
    if ann:
        members = [self._outside_type(m, fn.file_path) for m in _union_members(_unwrap_optional(ann)) if m != "None"]
        return next(iter(members), None) if all(own(m) is not None for m in members) else None
    hints, _ = self._returned_hints(fn)
    return _built_in(hints[0]) if hints and all(h is not None and h[0] in _BUILT_IN for h in hints) and hints[0] is not None else None


def _values(
    self: _ClassResolver,
    one_of: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> list[tuple[str, str]]:
    """The several values of ``one_of``; one that it is only when falsy (``a`` of ``a and b``) as ``_when_falsy`` says."""
    found: list[tuple[str, str]] = []
    for part in _options(one_of):
        found += [part] if part[0] != "falsy" else self._when_falsy(_unpack(part[1]), file_path, ctx_class, scope, depth)
    return found


def _when_falsy(
    self: _ClassResolver,
    value: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> list[tuple[str, str]]:
    """What a value is when it is falsy: nothing for an object that is made there of a class that never says that it is (``__bool__``,
    ``__len__``); itself for every other one of the project, as an object of a subclass fits a declared type and may say so; the type
    itself where it is no class of the project (an empty ``list``)."""
    if value[0] in _BUILT_IN:
        return [("builtin", _built_in(value))] if value[0] != "filled" else []  # a comprehension that holds something may be empty
    classes = [cls for cls in self.ways.answers(lambda: self.from_hint(value, file_path, ctx_class, scope, depth))[0] if cls is not None]
    if classes:
        exact = self.exact(value, file_path, ctx_class, scope, depth) == _SURELY
        return [value] if not exact or any(self._can_be_falsy(cls) for cls in classes) else []
    ann, where = self.ways.answers(lambda: self._declared_text(value, file_path, ctx_class, scope, depth))[0][0]
    members = [m for m in _union_members(_unwrap_optional(ann)) if m != "None"] if ann else []
    return [("builtin", self._outside_type(m, where)) for m in members] or [_UNTYPED]


def _can_be_falsy(self: _ClassResolver, class_id: str) -> bool:
    """Whether an object of the class may have a truth of its own; so may one whose class has a base from outside."""
    lineage = [node for cid in self._lineage(class_id) if (node := self.graph.get_node(cid)) is not None]
    if any(self._names_its_truth(node) for node in lineage):
        return True
    outside = [
        self._outside_type(base, node.file_path)
        for node in lineage
        for base in (node.metadata or {}).get("base_classes") or ()
        if "=" not in base and self._base(node, base) is None
    ]
    return any(_has_method(name, method) for name in outside if name != "object" for method in ("__bool__", "__len__"))


def _names_its_truth(self: _ClassResolver, cls: Node) -> bool:
    """Whether the class's own text names ``__bool__`` or ``__len__``, or its file does so anywhere but in the ``def`` of another class:
    there it may be given to this one, in whatever way."""
    self._note(cls.file_path)
    written = self._defs(cls.file_path).get(cls.start_line or 0)
    return written is None or _TRUTH.search(written.text) is not None or _TRUTH_GIVEN.search(self._source(cls.file_path)) is not None


def _applied_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``d(...)(f)``, what a decorator factory's result makes of a def: the ``R`` of the ``Callable[..., R]``
    ``d(...)`` is declared to return, a union's one callable member (click's ``Union[Group, Callable[[F],
    Group]]``). Where that is written with a type that ``d`` takes (``cls: type[C]``), it is the class handed over."""
    packed, *given = hint[1].split(_GIVEN)
    made, where = self._made_text(_unpack(packed), file_path, ctx_class, scope, depth)
    if made is None:
        return None
    handed_over, cls = self._handed_over(_unpack(packed), given, made[1], file_path, ctx_class, scope, depth)
    return cls if handed_over else self.class_ref(made[1], where)


def _made_text(
    self: _ClassResolver,
    factory: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[tuple[str, str] | None, str]:
    """What ``d(...)`` takes and gives back when it is called, and the file it is written in: ``("[F]", "Group")``."""
    ann, where = self._declared_text(factory, file_path, ctx_class, scope, depth)
    made = [m for member in (_union_members(ann) if ann else ()) if (m := self._callable_parts(member, where))]
    return (made[0] if len(made) == 1 else None), where


def _callable_parts(self: _ClassResolver, ann: str, file_path: str) -> tuple[str, str] | None:
    """``("[A, B]", "R")`` of ``Callable[[A, B], R]``, whatever ``R`` is: ``Command | Group``."""
    head, args = _written_with(ann)
    return (args[0], args[1]) if len(args) == 2 and self.typing_name(file_path, head) == "Callable" else None


def _type_argument(self: _ClassResolver, ann: str, file_path: str) -> str | None:
    """``C`` of ``type[C]`` or ``Type[C] | None``: Python's own ``type``, or the one of ``typing``."""
    members = _union_members(ann)
    head, args = _written_with(members[0]) if len(members) == 1 else ("", [])
    if head == "type" and not self.import_binds(file_path, head) and (file_path, head) not in self.same_file:
        return args[0] if len(args) == 1 else None
    return args[0] if len(args) == 1 and self.typing_name(file_path, head) == "Type" else None


def _handed_over(
    self: _ClassResolver,
    factory: tuple[str, str],
    given: list[str],
    made: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[bool, str | None]:
    """Whether a parameter ``type[C]``, where ``C`` is what is made, has a value, handed over or by default, and which class that
    is; None for one that no name says."""
    fn = self._callee(*factory, file_path, ctx_class, scope, depth)[1] if factory[0] in ("constructor", "call_attr") else None
    names = {name: value for name, _, value in (each.partition("=") for each in given)}
    for place, (name, written, default) in self._parameters(fn) if fn is not None else ():
        taken = self._type_argument(written, fn.file_path) if fn is not None else None
        if fn is None or taken is None or taken not in _union_members(made) or self._named_class(taken, fn.file_path) is not None:
            continue
        value = names.get(name, names.get(str(place)))
        if value is not None or "*" in names:
            local = (scope or {}).get(value or "")
            known = local[1] if local is not None and local[0] == "local_class" else self.class_ref(value, file_path) if value else None
            return True, known
        return default not in ("", "None"), self.class_ref(default, fn.file_path) if default else None
    if fn is None or not made.isidentifier():
        return False, None
    by_an_argument = any(re.search(rf"\b{made}\b", written) for _, (_, written, _) in self._parameters(fn))
    return by_an_argument and self._is_type_variable(made, fn), None


def _parameters(self: _ClassResolver, fn: Node) -> list[tuple[int | None, tuple[str, str, str]]]:
    """The place, None for one that is given by its name alone, and (name, written type, default) of each parameter that a call of
    ``fn`` fills; "" for what is not written."""
    func = self._defs(fn.file_path).get(fn.start_line or 0)
    found: list[tuple[int | None, tuple[str, str, str]]] = []
    place = -1 if fn.kind == NodeKind.METHOD and "@staticmethod" not in (fn.decorators or []) else 0  # its own object is not given
    by_place = True
    for each in func.child_by_field_name("parameters").named_children if func is not None else ():
        name = each.child_by_field_name("name") or (each.named_children[0] if each.type == "typed_parameter" else each)
        by_place = by_place and name.type not in ("list_splat_pattern", "keyword_separator")
        if name.type != "identifier":
            continue
        if place >= 0:
            written, default = (each.child_by_field_name(part) for part in ("type", "value"))
            parts = (name_text(part) if part is not None else "" for part in (name, written, default))
            found.append((place if by_place else None, (next(parts), next(parts), next(parts))))
        place += 1
    return found


def _decorated_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """Several decorators: the outermost says what the name holds, or the next one, where it gives back what it gets
    (``def option(...) -> Callable[[F], F]``, ``def marked(f: F) -> F``)."""
    for layer in map(_unpack, hint[1].split(_LAYER)):
        if not self._gives_back(layer, file_path, ctx_class, scope, depth):
            return self.from_hint(layer, file_path, ctx_class, scope, depth + 1)
    return None


def _gives_back(
    self: _ClassResolver,
    layer: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> bool:
    """Whether a decorator takes and gives one type variable, and so the very thing that it gets."""
    how, text = _unpack(layer[1].split(_GIVEN)[0]) if layer[0] == "applied" else layer
    fn = self._callee(how, text, file_path, ctx_class, scope, depth)[1] if how in ("constructor", "call_attr") else None
    if fn is None:
        return False
    if layer[0] == "applied":
        made, _ = self._made_text((how, text), file_path, ctx_class, scope, depth)
        takes, gives = made if made is not None else ("", "")
    else:
        takes, gives = (
            f"[{next((written for _, (_, written, _) in self._parameters(fn)), '')}]",
            (fn.metadata or {}).get("return_type") or "",
        )
    return takes == f"[{gives}]" and self._is_type_variable(gives, fn)


def _is_type_variable(self: _ClassResolver, name: str, fn: Node) -> bool:
    """Whether ``name`` is one where ``fn`` stands: ``F = TypeVar("F")`` in its module or imported there, or ``def fn[F](...)``."""
    func = self._defs(fn.file_path).get(fn.start_line or 0)
    own = func.child_by_field_name("type_parameters") if func is not None else None
    if own is not None and any(name_text(each).partition(":")[0].strip() == name for each in own.named_children):
        return True
    return any(there in self._type_variables(module) for module, there in self._origins((fn.file_path, name)))


def _type_variables(self: _ClassResolver, file_path: str) -> dict[str, tuple[str, ...]]:
    """The type variables of a file, each with the type it is bound to, or with those that it is one of; none for any type. One that a
    def or a class declares (``def f[C: Command]()``) is there, too, where no other declares it otherwise."""
    if file_path not in self._type_variables_of:
        self._note(file_path)
        tree = cached_parse(Parser(PY_LANGUAGE), self._source(file_path))
        found: dict[str, tuple[str, ...]] = {}
        for definition in self._defs(file_path).values():
            declared = definition.child_by_field_name("type_parameters")
            for name, _, bound in (name_text(each).partition(":") for each in (declared.named_children if declared is not None else ())):
                written = (bound.partition("=")[0].strip(),) if bound else ()
                found[name.strip()] = written if found.get(name.strip(), written) == written else ()
        for statement in tree.root_node.named_children:
            assignment = statement.named_children[0] if statement.type == "expression_statement" else statement
            name, value = (
                (assignment.child_by_field_name(side) for side in ("left", "right")) if assignment.type == "assignment" else (None, None)
            )
            arguments = value.child_by_field_name("arguments") if value is not None and value.type == "call" else None
            if name is None or value is None or arguments is None:
                continue
            if self.typing_name(file_path, name_text(value.child_by_field_name("function"))) == "TypeVar":
                given = arguments.named_children
                bounds = [
                    a.child_by_field_name("value")
                    for a in given
                    if a.type == "keyword_argument" and name_text(a.child_by_field_name("name")) == "bound"
                ]
                found[name_text(name)] = tuple(
                    map(name_text, bounds or [a for a in given[1:] if a.type not in ("keyword_argument", "comment")])
                )
        self._type_variables_of[file_path] = found
    return self._type_variables_of[file_path]


def _elem_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``for x in it``: the class of an element of ``it``'s declared type, through ``_element_text``; for a union,
    the one class every member's elements have (``Union[list[Text], Lines]`` with ``Lines`` iterating ``Text``)."""
    if (held := self._out_of(hint, file_path, ctx_class, scope, depth)) is not None:
        return self.from_hint(*held, depth=depth + 1)
    if (results := self._gathered(_unpack(hint[1]), file_path, scope)) is not None:
        each = [_unpack(result[1]) if result[0] == "each" else result for result in results]
        return self._the_one(lambda one=one: self.from_hint(one, file_path, ctx_class, scope, depth) for one in each)
    ann, where = self._declared_text(_unpack(hint[1]), file_path, ctx_class, scope, depth)
    members = _union_members(ann) if ann else ()
    return self._the_one(lambda m=m: self._text_class(*self._element_text(m, where)) for m in members)


def _out_of(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Read | None:
    """What a step takes out of a list, a set or a dict that a name or a field holds (``xs[0]``, ``for x in box.by_name.values()``),
    with the file, the class and the scope to read it in; None where the code does not write out what is in it."""
    return self._step(self._held_there, None, hint, file_path, ctx_class, scope, depth) if hint[0] in _TAKES and depth <= 4 else None


def _held_there(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> _Read | None:
    step, bar, packed = ("", "", text) if how in _STEPLESS or how == "elem" else text.partition("|")
    base = _as_chain(_unpack(packed), scope)
    if base[0] == "name" and scope and base[1] in scope:
        base = _as_chain(scope[base[1]], scope)
    held: _Read | None = (base, file_path, ctx_class, scope)
    if base[0] == "attr_of":
        attr, of = _chain_parts(*base)
        owner = self._chain_owner(of, file_path, ctx_class, scope, depth)
        raw, where = self.attr_hint(owner, attr) if owner is not None else (None, file_path)
        held = ((raw[0], raw[1]), where, owner, None) if raw is not None else None
    elif base[0] in _TAKES:
        held = self._out_of(base, file_path, ctx_class, scope, depth + 1)
    if held is None:
        return None
    hint = held[0]
    taken = _taken((how, f"{step}{bar}{_pack(hint)}"))
    return (taken, held[1], held[2], held[3]) if taken is not None else None


def _element_text(self: _ClassResolver, ann: str, file_path: str) -> tuple[str | None, str]:
    """The type text of an element of one (non-union) type, and its file: T of ``list[T]`` / ``Iterator[T]`` /
    ``tuple[T, ...]``, or of the ``Iterator[T]`` a project class's ``__iter__`` is declared to return."""
    item, where = _element_type(ann), file_path
    if item is None and (cls := self.class_ref(ann, file_path)) is not None:
        ret, where = self._return_text(self._method(cls, "__iter__"), file_path)
        item = _element_type(ret) if ret else None
    return (item, where) if item else (None, file_path)


def _item_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``a, b = t``: item ``index`` of ``t``'s declared ``tuple[...]`` (an annotation, an attribute's, a return's)."""
    if (held := self._out_of(hint, file_path, ctx_class, scope, depth)) is not None:
        return self.from_hint(*held, depth=depth + 1)
    index, packed = hint[1].split("|", 1)
    if (results := self._gathered(_unpack(packed), file_path, scope)) is not None:
        known = results[: int(index) + 1]  # a list that is spread before it gives any number of them
        is_there = len(known) > int(index) and all(result[0] != "each" for result in known)
        return self.from_hint(known[-1], file_path, ctx_class, scope, depth) if is_there else None
    ann, where = self._declared_text(_unpack(packed), file_path, ctx_class, scope, depth)
    item = _tuple_item(ann, int(index)) if ann else None
    return self.class_ref(item, where) if item else None


def _call_item_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``a, b = f()``: item ``index`` of f's ``tuple[...]`` return type (``Self``: its class)."""
    index, inner_how, inner_text = hint[1].split("|", 2)
    _, fn, owner = self._callee(inner_how, inner_text, file_path, ctx_class, scope, depth)
    item = _tuple_item(self._return_type(fn) or "", int(index)) if fn is not None else None
    if item is None or fn is None:
        return None
    if owner is not None and item.strip("'\"") in _SELF_TYPES:
        return owner
    return self.class_ref(item, fn.file_path)


def ruled_out_classes(
    self: _ClassResolver,
    names: Iterable[str],
    file_path: str,
    scope: Mapping[str, tuple[str, str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Each checked name that certainly refers to a project class, and the remaining names."""
    gone, unresolved = [], []
    for name in names:
        values, unsure = self.ways.answers(lambda name=name: self._checked_class(name, file_path, scope, nominal_only=True))
        if not unsure and values[0] is not None:
            gone.append(values[0])
        else:
            unresolved.append(name)
    return gone, unresolved


def _not_instance_rule(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``not_instance`` ``C1,C2|<receiver>``: each class the receiver may be that is none of the Ci (nor a
    subclass of one): of its declared type's classes (``type_classes``), else of the class its hint names."""
    excluded, packed = hint[1].split("|", 1)
    gone, unresolved = self.ruled_out_classes(excluded.split(","), file_path, scope)
    left = []
    outer, self.beside = self.beside, set()
    classes = self._hint_classes(_unpack(packed), file_path, ctx_class, scope, depth)
    outside = {self._outside_type(name, file_path) for name in unresolved}
    self.beside = outer | (self.beside - outside)
    if not classes:
        self._undecided()
    unsure = False
    for cls in sorted(classes):
        excludes, doubt = self.ways.answers(lambda cls=cls: any(self._is_subclass(cls, g) for g in gone))
        unsure = unsure or doubt
        left += [cls] if False in excludes else []
    if unsure:
        return self.ways.take([*left, None], unsure=True)
    return self.ways.take(left, unsure=False) if left else None


def _hint_classes(
    self: _ClassResolver,
    hint: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> frozenset[str]:
    """Every class a hinted value may be: its declared type's (``type_classes``), else the one its hint names."""
    if hint[0] == "checked_class":
        found, _ = self.ways.each(lambda: self.from_hint(hint, file_path, ctx_class, scope, depth + 1))
        return frozenset(cls for cls in found if cls is not None)
    ann, where = self._declared_text(hint, file_path, ctx_class, scope, depth + 1)
    declared = self.type_classes(ann, where, scope if where == file_path else None) if ann else frozenset()
    found = self.from_hint(hint, file_path, ctx_class, scope, depth + 1) if not declared else None
    return declared or (frozenset({found}) if found is not None else frozenset())


def _is_subclass(self: _ClassResolver, class_id: str, base_id: str) -> bool:
    order, _ = self._search_order(class_id)
    return base_id in self._certain_bases(class_id) or self.ways.take(
        [True, False] if base_id in order else [False], unsure=base_id in order
    )


def _chain_class(
    self: _ClassResolver,
    how: str,
    text: str,
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """The class of a receiver chain (``_receiver_expr_hint``): the head name's type in ``scope``, then per
    step the attribute's or typed property's type, the method's return type, or ``_item_class``."""
    if how == "name":
        if text in ("self", "cls"):
            return ctx_class
        found = self._name_hint(text, scope)
        return self.from_hint(found, file_path, ctx_class, scope, depth + 1) if found else None
    step, base = _chain_parts(how, text)
    if how == "called":
        made, fn, of = self._callee_of(base, file_path, ctx_class, scope, depth)
        return made or self._gives_at_once(fn, of)
    if how == "await_of":
        if base[0] == "returns_of" and _chain_parts(*base)[0] == "__aenter__":  # as ``async with`` does, which awaits it, too
            return self._chain_class(*base, file_path, ctx_class, scope, depth)
        fn, made_on = self._awaited_def(base, file_path, ctx_class, scope, depth)
        if fn is not None:
            return self._returns(fn, made_on)
        return self._text_class(*self._awaitable_text(base, file_path, ctx_class, scope, depth))
    if how == "slice_of":  # ``x[i:j]`` is the sliced list or sequence itself: a builtin, never a project class
        return None
    owner = self._chain_owner(base, file_path, ctx_class, scope, depth - (step in _ENTERS))
    if owner is None and (held := self._out_of((how, text), file_path, ctx_class, scope, depth)) is not None:
        return self.from_hint(*held, depth=depth + 1)
    if how == "item_of":
        return self._item_class(owner, base, file_path, ctx_class, scope, depth)
    if step in _ENTERS and how == "returns_of":
        return self._entered_class(owner, step, base, file_path, ctx_class, scope, depth)
    if owner is None and how == "returns_of" and (name := self._called_by_name(base, step, scope)) is not None:
        made, fn, of = self._callee("call_attr", name, file_path, ctx_class, scope, depth)
        if made is not None or fn is not None:
            return made or self._returns(fn, of)
    if owner is None and how == "returns_of" and step == "result":  # of a task or a future: what awaiting it gives
        return self._chain_class("await_of", _pack(base), file_path, ctx_class, scope, depth)
    if owner is None:  # no project class: ``d.get(k)`` of a declared ``dict[K, V]`` still has a type
        return self._text_class(*self._container_call_text(how, step, base, file_path, ctx_class, scope, depth))
    if how == "attr_of":
        return self.attr_type(owner, step)
    made, fn, of = self._callee_on(owner, step, base, file_path, depth)
    return made or self._returns(fn, of)


def _item_class(
    self: _ClassResolver,
    owner: str | None,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> str | None:
    """``x[k]``: the return type of ``__getitem__`` on x's class, else the item type of x's declared
    ``list[T]`` / ``dict[K, V]``."""
    getitem = self._method(owner, "__getitem__") if owner is not None else None
    if getitem is not None:
        return self._returns(getitem, owner)
    item, where = self._declared_item(base, file_path, ctx_class, scope, depth)
    return self.class_ref(item, where) if item else None


def _item_text(
    self: _ClassResolver,
    owner: str | None,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """The type text of ``x[k]``, read as ``_item_class`` reads its class: the return annotation of
    ``__getitem__`` on x's class, else the item type of x's declared container."""
    getitem = self._method(owner, "__getitem__") if owner is not None else None
    return self._return_text(getitem, file_path) if getitem else self._declared_item(base, file_path, ctx_class, scope, depth)


def _declared_item(
    self: _ClassResolver,
    base: tuple[str, str],
    file_path: str,
    ctx_class: str | None,
    scope: dict[str, tuple[str, str]] | None,
    depth: int,
) -> tuple[str | None, str]:
    """The type text of ``x[k]`` read from x's declared ``list[T]`` / ``dict[K, V]`` / ``tuple[T, ...]``."""
    ann, where = self._declared_text(base, file_path, ctx_class, scope, depth + 1)
    item = _subscript_type(ann) if ann else None
    return (item, where) if item else (None, file_path)
