"""Whether a key of an object may hold something else than its literal says when a request or a route reads it: ``init.method = "POST"``. A
list is such an object, too: ``PATHS[0] = "/v2"``.

Every place in the file that names the object's variable is looked at. Either it is a read, and all reads are listed here; or it
writes a key; or the object goes on, to another name, into a list or to a function, and what happens to it there is not known. The
last two make a key uncertain, also for an object that is written ``as const``: TypeScript hands it to a parameter that may be
written to. Order says nothing: a change behind a request may run before it, in a loop or another call.

Who asks says how a name is found (``Names``): the tracer of calls for a request, the bindings of the files for a route.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Container, Iterable, Iterator, Mapping
from heapq import merge
from operator import itemgetter
from typing import TYPE_CHECKING, Generic, NamedTuple, Protocol, TypeVar

from pipeline.languages.http_clients import GLOBALS, PACKAGES
from pipeline.languages.ts_builtins import ARRAY_READS, GIVE_WHAT_IT_HOLDS, ONLY_READ
from pipeline.ts_recover import called
from pipeline.ts_scopes import CLASSES, FUNCTIONS, NO_CALLS, Extent, extent
from pipeline.ts_texts import member

if TYPE_CHECKING:
    from tree_sitter import Node

At = TypeVar("At")  # where an expression stands: a module of the tracer, or the path of a file
Path = tuple[str, ...]  # the way to a key: ``("headers", "Accept")``
_ANY = "*"  # no key is written so: it stands for each one
_FILE: Extent = ("program", 0, 0)  # stands for the file among the functions and blocks that declare a name
_MEMBERS = {"member_expression": "property", "subscript_expression": "index"}
_TARGETS = ("array_pattern", "pair_pattern", "rest_pattern", "update_expression")
_ASSIGNMENTS = ("assignment_expression", "augmented_assignment_expression", "for_in_statement", "assignment_pattern")
_CALLS = ("call_expression", "new_expression")
_HOLDERS = ("object", "pair", "array")
_TAGS = ("jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element")
_READS = ("binary_expression", "ternary_expression", "unary_expression", "template_substitution", "type_query", "subscript_expression")
_GO_ON = ("return_statement", "throw_statement")  # every other statement only reads the value it stands in: ``if (init)``
_MAX_STEPS = 8  # names followed to find out whether a function is one of a client


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None and node.text is not None else ""


def _unwrap(node: Node | None) -> Node | None:
    from pipeline.ts_parser import unwrap_expression

    return unwrap_expression(node)


def _key(node: Node | None) -> str:
    """The key that a name or a string gives; _ANY for one that is computed."""
    if node is not None and node.type == "string" and not any(c.type == "escape_sequence" for c in node.named_children):
        return _text(node)[1:-1]
    return _text(node) if node is not None and node.type.endswith("property_identifier") else _ANY


def _climb(node: Node) -> tuple[Path, Node]:
    """The way that members go on from an expression, and the outermost expression that has the value there."""
    way: Path = ()
    while (around := node.parent) is not None:
        if around.type in _MEMBERS and node == around.child_by_field_name("object"):
            way = (*way, _key(around.child_by_field_name(_MEMBERS[around.type])))
        elif _unwrap(around) == around and not _gives(around, node):
            break
        node = around
    return way, node


def _gives(around: Node, part: Node) -> bool:
    """Whether an expression may have the value of a part of it: ``init || {}``, ``more ? init : other``."""
    if around.type == "binary_expression":
        operator = _text(around.child_by_field_name("operator"))
        return operator in ("||", "??") or (operator == "&&" and part == around.child_by_field_name("right"))
    return around.type == "await_expression" or (around.type == "ternary_expression" and part != around.child_by_field_name("condition"))


def _is_written(value: Node, around: Node) -> bool:
    """``x.a = 1``, ``[x.a] = b``, ``x.a++``, ``delete x.a``."""
    if around.type in _ASSIGNMENTS:
        return value == around.child_by_field_name("left")
    return around.type in _TARGETS or (around.type == "unary_expression" and _text(around.child_by_field_name("operator")) == "delete")


def _is_copied(value: Node, around: Node) -> bool:
    """``{ ...init }``, ``const { headers } = init``, ``for (const path of init)``: what it holds goes on, and not the object."""
    left = around.child_by_field_name({"variable_declarator": "name", "assignment_expression": "left"}.get(around.type, ""))
    return around.type in ("spread_element", "for_in_statement") or (left is not None and left != value and left.type == "object_pattern")


def _taken_out(around: Node) -> Iterator[Path]:
    """The keys whose values a copy has: each, or those that a pattern names, ``const { headers, retry: { times } } = init``."""
    left = around.child_by_field_name({"variable_declarator": "name", "assignment_expression": "left"}.get(around.type, ""))
    stack: list[tuple[Path, Node]] = [((), left)] if left is not None and left.type == "object_pattern" else []
    if not stack:
        yield (_ANY,)
    while stack:
        way, pattern = stack.pop()
        for part in pattern.named_children:
            if part.type == "pair_pattern":
                key, value = _key(part.child_by_field_name("key")), part.child_by_field_name("value")
                if value is not None and value.type == "object_pattern":
                    stack.append(((*way, key), value))
                else:
                    yield (*way, key)
            elif part.type != "comment":  # ``headers``, ``headers = {}``, ``...others``
                named = part.child_by_field_name("left") if part.type == "object_assignment_pattern" else part
                yield (*way, _text(named) if named is not None and named.type == "shorthand_property_identifier_pattern" else _ANY)


def _holder(value: Node) -> tuple[Path, Node]:
    """The outermost literal that an expression is written in, or the expression itself, and the way to it from there."""
    way: Path = (_text(value),) if value.type == "shorthand_property_identifier" else ()
    while (around := value.parent) is not None and (around.type in _HOLDERS or _unwrap(around) != around):
        if around.type == "pair":
            way = (_key(around.child_by_field_name("key")), *way)
        elif around.type == "array":
            way = (_ANY, *way)
        value = around
    return way, value


def _is_exported(around: Node) -> bool:
    """``export { init }``, ``export default init``, ``module.exports = { init }``. What another file does with it is not seen here."""
    if around.type == "assignment_expression":
        return re.match(r"(?:module\.)?exports\b", _text(around.child_by_field_name("left"))) is not None
    return around.type in ("export_specifier", "export_statement")


def _is_tagged(substitution: Node) -> bool:
    """``html`${init}` ``: the tag is a function, and gets the object itself."""
    call = substitution.parent.parent if substitution.parent is not None else None
    return call is not None and call.type == "call_expression" and call.child_by_field_name("arguments") == substitution.parent


def _values_in(value: Node, way: Path) -> Iterator[tuple[Path, Node, bool]]:
    """(way, expression, whether nothing else can stand there) of each value and each function in what stands at *way* of an object:
    the function of ``{ go: debounce(function () { … }) }`` is one of them, but something else stands at ``go``."""
    stack = [(way, value, True)]
    while stack:
        way, node, alone = stack.pop()
        node = _unwrap(node) or node
        if node.type in CLASSES:
            continue
        if node.type not in _HOLDERS:
            if alone or node.type in FUNCTIONS:
                yield way, node, alone
            if node.type in FUNCTIONS:
                continue
            alone = False
        for part in reversed(node.named_children):
            held, key = part, None
            if part.type == "pair":
                held, key = part.child_by_field_name("value") or part, _key(part.child_by_field_name("key"))
            elif node.type == "object" and part.type in ("method_definition", "shorthand_property_identifier"):
                key = _key(part.child_by_field_name("name") or part)
            elif node.type == "array":
                key = _ANY
            if part.type == "spread_element" or key == _ANY:
                alone = False  # it may stand in the place of a key before it
            stack.append(((*way, key) if key is not None else way, held, alone))


def _this_of(function: Node) -> Iterator[Node]:
    """Each ``this`` of a function itself; an arrow function in it has the same one."""
    stack = list(function.named_children)
    while stack:
        node = stack.pop()
        if node.type == "this":
            if node.parent is None or node != node.parent.child_by_field_name("pattern"):  # ``(this: Shop)`` says a type
                yield node
        elif node.type not in CLASSES and (node.type not in FUNCTIONS or node.type == "arrow_function"):
            stack += node.named_children


def _end(value: Node | None, known: dict[int, Node | None]) -> Node | None:
    """The value at the end of ``x.a = x.b = value``; *known*: of the assignments that were asked for before."""
    passed: list[int] = []
    value = _unwrap(value)
    while value is not None and value.type == "assignment_expression" and value.id not in known:
        passed.append(value.id)
        value = _unwrap(value.child_by_field_name("right"))
    value = known.get(value.id, value) if value is not None else None
    known |= dict.fromkeys(passed, value)
    return value


class Names(Protocol[At]):
    """How the names of a file are found."""

    def place(self, at: At) -> tuple[str, Node]:
        """The path of a file and the root of its tree."""
        ...

    def scope_of(self, at: At, name: Node) -> Node | None:
        """The nearest function or block around a name that declares it; None when the file or nothing does."""
        ...

    def bound_in(self, at: At, scope: Node) -> Container[str]:
        """The names that a function or a block declares for itself."""
        ...

    def is_known(self, at: At, name: str) -> bool:
        """Whether a file declares or imports a name."""
        ...

    def declared(self, at: At, node: Node) -> tuple[At, Node] | None:
        """(where, expression) that a constant, or a member of one, stands for."""
        ...

    def function_named(self, at: At, name: str) -> tuple[At, Node] | None:
        """The function that a name of a file stands for."""
        ...

    def package_of(self, at: At, name: str) -> str | None:
        """The package that a file imports under a name."""
        ...

    def is_of_a_module(self, at: At, member: Node) -> bool:
        """Whether a member is what a file exports, ``api`` of ``import * as lib``, and not one of an object that hides that name:
        what such an object holds is the question that is being answered."""
        ...

    def field(self, at: At, member: Node) -> tuple[At, Node] | None:
        """What ``this.client`` was given."""
        ...

    def importers(self, at: At, literal: Node) -> Iterable[tuple[At, str, Path]]:
        """(where, name, way) of each name under which another file has an object: ``paths`` and ``("SHOP",)`` for ``import * as paths``."""
        ...

    @property
    def sees_writes_alone(self) -> bool:
        """Whether an object that another file hands on, ``start(SHOP)``, counts as it is written."""
        ...


class _Change(NamedTuple):
    """The way to a key that is uncertain, and whether a place writes it, and what; else the object goes on, and nobody sees what is done to it."""

    way: Path
    written: bool = False
    value: Node | None = None  # None for one that is not written there: ``x.a += 1``


class _Ways:
    """Ways to keys, found by their first one: a file may have very many."""

    def __init__(self, ways: Iterable[Path]) -> None:
        self._by_first: dict[str, set[Path]] = defaultdict(set)
        for way in ways:
            self._by_first[way[0]].add(way)

    def near(self, wanted: Path) -> Iterator[Path]:
        """The ways that go the same way as *wanted*, as far as the shorter of the two goes."""
        for way in (*self._by_first.get(wanted[0], ()), *self._by_first.get(_ANY, ())):
            if all(one in (other, _ANY) for one, other in zip(way, wanted, strict=False)):
                yield way


class Changes(Generic[At]):
    """Answers for the objects that requests and routes read."""

    def __init__(self, names: Names[At]) -> None:
        self.names = names
        self._uncertain: dict[tuple[str, int], tuple[_Ways, _Ways]] = {}  # (file, place of a variable or an exported literal) -> its
        # keys that are uncertain, and those of them that are written
        self._put: dict[tuple[str, int], dict[str, list[tuple[int, At, _Change]]]] = {}  # the same -> writes by their first key
        self._named: dict[tuple[str, str], dict[Extent, list[Node]]] = {}  # (file, name) -> its places, by what declares it

    def may_differ(self, at: At, literal: Node, name: str) -> bool:
        """Whether a key of an object literal, or what holds the literal, may be another one when it is read."""
        return self._is_in(at, literal, name, 0)

    def is_written(self, at: At, literal: Node, name: str = _ANY) -> bool:
        """Whether a place gives a key, or any part of a list, another value: not so where the object only goes on to who may."""
        return self._is_in(at, literal, name, 1)

    def given(self, at: At, literal: Node, name: str) -> list[tuple[At, Node | None]]:
        """(where, expression) of each value that a place gives a key of an object literal; None for one that cannot be read."""
        key, wanted = self._place(at, literal, name)
        if key is None:
            return []
        writes = self._put.get(key, {})
        relevant = writes.get(wanted[0], ())
        wildcard = writes.get(_ANY, ()) if wanted[0] != _ANY else ()
        found: list[tuple[At, Node | None]] = []
        candidates = merge(relevant, wildcard, key=itemgetter(0)) if relevant and wildcard else relevant or wildcard
        for _, there, (way, _, value) in candidates:
            if len(way) > len(wanted) or any(one not in (other, _ANY) for one, other in zip(way, wanted, strict=False)):
                continue
            for more in wanted[len(way) :]:  # ``API.v1 = { orders: "/api/v1/orders" }``
                value = member(value, more)
            found.append((there, value if _ANY not in way else None))
        return found

    def writers(self, at: At, literal: Node) -> list[str]:
        """The files that write into an object."""
        key, _ = self._place(at, literal, _ANY)
        return (
            sorted({self.names.place(there)[0] for group in self._put.get(key, {}).values() for _, there, _ in group})
            if key is not None
            else []
        )

    def _is_in(self, at: At, literal: Node, name: str, which: int) -> bool:
        key, wanted = self._place(at, literal, name)
        return key is not None and any(len(way) <= len(wanted) for way in self._uncertain[key][which].near(wanted))

    def _place(self, at: At, literal: Node, name: str) -> tuple[tuple[str, int] | None, Path]:
        """What the ways to the uncertain keys of an object are noted under, and the way to one of its keys from there."""
        wanted: Path = (name,)
        around: Node | None = literal
        whole = literal
        while around is not None and around.type != "variable_declarator":
            if around.type == "pair":
                wanted = (_key(around.child_by_field_name("key")), *wanted)
            elif _unwrap(around) != around or around.type == "object" or around is literal:
                whole = around
            elif _is_exported(around):  # ``export default { api: "/api" }``: only other files can name it, and its own functions
                break
            else:
                return None, wanted  # written where it is used, so nothing else can name it
            around = around.parent
        variable = around.child_by_field_name("name") if around is not None and around.type == "variable_declarator" else None
        if around is None or (variable is not None and variable.type != "identifier"):
            return None, wanted
        named = variable or _unwrap(whole)
        self._ways(at, around.child_by_field_name("value") if variable is not None else whole, variable)
        return ((self.names.place(at)[0], named.start_byte) if named is not None else None), wanted

    def _ways(self, at: At, literal: Node | None, variable: Node | None = None) -> tuple[_Ways, _Ways]:
        """The ways to the uncertain keys of an object, and to the written ones among them."""
        named = variable or _unwrap(literal)
        if named is None:
            return _Ways(()), _Ways(())
        key = (self.names.place(at)[0], named.start_byte)
        if key not in self._uncertain:
            self._uncertain[key] = _Ways(()), _Ways(())  # an object that is exported in itself
            found = [*self._uncertain_in(at, literal, variable)]
            self._uncertain[key] = _Ways(c.way for _, c in found), _Ways(c.way for _, c in found if c.written)
            written: dict[str, list[tuple[int, At, _Change]]] = defaultdict(list)
            for index, (there, change) in enumerate(found):
                if change.written:
                    written[change.way[0]].append((index, there, change))
            self._put[key] = written
        return self._uncertain[key]

    def _uncertain_in(self, at: At, literal: Node | None, variable: Node | None = None) -> Iterator[tuple[At, _Change]]:
        """(where, change) of the ways to the keys of an object literal that some place may change: one that names its *variable*, here or in another file, or
        a ``this``."""
        if literal is None:
            return
        named: list[tuple[Path, Node]] = []
        if variable is not None:
            scope = self.names.scope_of(at, variable)
            home = extent(scope) if scope is not None else _FILE
            named += [((), node) for node in self._places(at, _text(variable))[home] if node != variable]
        whole = _unwrap(literal)
        values: dict[Path, Node] = {}
        others: set[Path] = set()  # the ways where something else than one function is put
        owners: dict[int, Path | None] = {}  # function -> the way to the object it has as ``this``; None: it has no ``this``
        ends: dict[int, Node | None] = {}  # assignment -> the value at its end: ``x.a = x.b = value``

        def stands(way: Path, value: Node) -> Iterator[tuple[Path, Node]]:
            """What stands at a way, and by which places its functions name the object."""
            for to, part, alone in _values_in(value, way):
                function = self._function(at, part)
                if alone and _ANY not in to:
                    if to in values:
                        others.add(to)
                    values[to] = function or part
                if function is None or function.type == "arrow_function" or not to:
                    continue
                if function.id not in owners:
                    own = [(to[:-1], node) for node in _this_of(function)]
                    owners[function.id] = to[:-1] if own else None
                    yield from own
                elif owners[function.id] not in (None, to[:-1]):
                    others.add(())  # one function of two objects, ``x.a.go = x.b.go = function () { … }``: all of it is uncertain

        named += stands((), literal)
        for before, node in named:  # it grows by ``init.post = function () { this.method = "POST" }``
            way, value = _climb(node)
            if way and value.parent is not None and _is_written(value, value.parent):
                to, put = (*before, *way), _end(value.parent.child_by_field_name("right"), ends)
                if put is not None:
                    named += stands(to, put)
                if put is None or self._function(at, put) is None:
                    others.add(to)
        if () in others:
            yield at, _Change((_ANY,), True)
        values = {way: value for way, value in values.items() if way not in others}
        for before, node in named:
            for way, written, value in self._what_happens(at, node, before, values):
                yield at, _Change((*before, *way), written, value)
        for there, name, inside in self.names.importers(at, whole) if whole is not None else ():
            held = {(*inside, *way): value for way, value in values.items()}
            for node in self._places(there, name)[_FILE]:
                if node.parent is not None and node == node.parent.child_by_field_name("name"):  # ``const paths = require("./paths")``
                    continue
                for way, written, value in self._what_happens(there, node, (), held):
                    is_of_it = way[: len(inside)] == inside or way[0] == _ANY  # not what else ``import * as paths`` has
                    if is_of_it and (written or not self.names.sees_writes_alone):
                        yield there, _Change(way[len(inside) :] or (_ANY,), written, value)

    def _function(self, at: At, value: Node) -> Node | None:
        """The function that a value is, written there or declared in the same file under a name."""
        if value.type in ("identifier", "shorthand_property_identifier"):
            held = self.names.declared(at, value)
            if held is None and self.names.scope_of(at, value) is None:
                held = self.names.function_named(at, _text(value))
            if held is None or held[1].type not in FUNCTIONS:
                return None
            is_here = self.names.place(held[0])[0] == self.names.place(at)[0]
            return held[1] if is_here or held[1].type == "arrow_function" else None
        return value if value.type in FUNCTIONS else None

    def _places(self, at: At, name: str) -> dict[Extent, list[Node]]:
        """The places of a file where a name stands for a value, by the function or block that declares it, or `_FILE`. Neither
        the name of a parameter in a type is such a place nor one in an import, nor the tag ``<form>``: a small letter makes it one of the
        platform (https://react.dev/reference/react-dom/components#all-html-components)."""
        path, root = self.names.place(at)
        if (path, name) in self._named:
            return self._named[path, name]
        self._named[path, name] = places = defaultdict(list)
        text, known = name.encode(), dict[int, Extent | None]()
        for found in re.finditer(re.escape(text), root.text or b""):
            node = root.descendant_for_byte_range(root.start_byte + found.start(), root.start_byte + found.end())
            if node is None or node.text != text or node.type not in ("identifier", "shorthand_property_identifier"):
                continue
            if name[0].islower() and node.parent is not None and node.parent.type in _TAGS:
                continue
            passed: list[int] = []
            around = node.parent
            while around is not None and around.id not in known:
                if around.type in NO_CALLS or around.type.endswith("_signature"):
                    known[around.id] = None
                elif around.type == "program" or name in self.names.bound_in(at, around):
                    known[around.id] = extent(around) if around.type != "program" else _FILE
                else:
                    passed.append(around.id)
                    around = around.parent
            scope = known[around.id] if around is not None else None
            known |= dict.fromkeys(passed, scope)
            if scope is not None:
                places[scope].append(node)
        return places

    def _what_happens(self, at: At, mention: Node, before: Path, values: Mapping[Path, Node]) -> Iterable[_Change]:
        """The ways to the keys that are uncertain because of a place that names an object; none for a read. The object stands at
        *before* of the variable's, and *values* says what is known to stand at each way of that one."""
        way, value = _climb(mention)
        around = value.parent
        if around is None:
            return
        if _is_written(value, around):
            is_plain = way and around.type == "assignment_expression" and value == around.child_by_field_name("left")
            yield _Change(way or (_ANY,), True, around.child_by_field_name("right") if is_plain else None)
            return
        if _is_copied(value, around):
            yield from (_Change((*way, *taken, _ANY)) for taken in _taken_out(around))
            return
        if around.type in _CALLS:  # where a function of the object runs, the object is ``this``: one of the places
            if way and way[-1] in ARRAY_READS and (of := values.get((*before, *way[:-1]))) is not None and of.type == "array":
                return
            if way and ((function := values.get((*before, *way))) is None or function.type not in FUNCTIONS):
                yield _Change((*way[:-1], _ANY))
            return
        inside, given = _holder(value)  # ``console.log({ init })``
        if given.parent is not None and given.parent.type == "arguments" and given.parent.parent is not None:
            for left in self._left_by(at, given.parent.parent, given):
                is_it = given == value
                yield _Change((*way, *(left.way if is_it else left.way[:1])), left.written and is_it, left.value if is_it else None)
            return
        if given.parent is not None and _is_exported(given.parent):
            if given != value:
                yield from (_Change((*way, *changed), written) for changed, written, _ in self._by_functions_beside(at, given, inside))
            return
        reads = around.type in _READS or (around.type.endswith("_statement") and around.type not in _GO_ON)
        if around.type == "template_substitution":
            reads = not _is_tagged(around)
        if not reads:
            yield _Change((*way, _ANY))

    def _by_functions_beside(self, at: At, literal: Node, inside: Path) -> Iterator[_Change]:
        """The ways to what the functions that are exported beside an object change in it: ``this.init.method = "POST"``. One that gives
        ``this.init`` another object leaves this one as it is."""
        uncertain, written = self._ways(at, literal)
        sure = {*written.near(inside)} if inside else set[Path]()
        for way in uncertain.near(inside) if inside else ():
            if len(way) > len(inside):
                yield _Change(way[len(inside) :], way in sure)
            elif way[-1] == _ANY:
                yield _Change((_ANY,), way in sure)

    def _left_by(self, at: At, call: Node, given: Node) -> Iterable[_Change]:
        """The ways to what is uncertain in an object after a call that is *given* it; none where the function is known to read it only:
        one of the platform, or of a client."""
        function = _called(call)
        root = _first_name(function)
        if root is not None and root.type == "identifier" and self._is_free(at, root):
            name = re.sub(r"^(?:window|self|globalThis)\.|\s", "", _text(function))
            if name in GLOBALS or name in ONLY_READ or name.startswith("console."):
                return ()
            if name == "Object.assign":  # writes to the first, reads the others
                arguments = [a for a in given.parent.named_children if a.type != "comment"] if given.parent is not None else []
                return _put_by(arguments[1:]) if given == arguments[0] else (_Change((_ANY, _ANY)),)
            return (_Change((_ANY, _ANY)) if name in GIVE_WHAT_IT_HOLDS else _Change((_ANY,)),)
        return () if self._is_client(at, function) else (_Change((_ANY,)),)

    def _is_free(self, at: At, name: Node) -> bool:
        """Whether nothing in the file declares or imports a name: it is one of the platform, or of nobody we know."""
        return not self.names.is_known(at, _text(name)) and self.names.scope_of(at, name) is None

    def _is_client(self, at: At, function: Node | None) -> bool:
        """``axios.get``, ``this.http.get`` with ``http = axios.create()``."""
        node = function
        for _ in range(_MAX_STEPS):
            node = _unwrap(node)
            if node is None:
                return False
            if node.type in _CALLS:
                node = _called(node)
                continue
            is_name = node.type == "identifier"
            package = self.names.package_of(at, _text(node)) if is_name and self.names.scope_of(at, node) is None else None
            if package is not None:
                return package in PACKAGES
            first = _first_name(node)
            if is_name or self.names.is_of_a_module(at, node):
                held = self.names.declared(at, node)
            else:
                held = self.names.field(at, node) if first is not None and first.type == "this" else None
            if held is not None:
                at, node = held
            elif node.type == "member_expression":
                node = node.child_by_field_name("object")
            else:
                return False
        return False


def _put_by(others: Iterable[Node]) -> Iterator[_Change]:
    """What ``Object.assign(it, ...others)`` puts into an object: each key of a literal, else nobody knows what."""
    for other in others:
        if (literal := _unwrap(other)) is None or literal.type != "object":
            yield _Change((_ANY,), True)
            continue
        for part in literal.named_children:
            if part.type != "comment":
                key = _key(part.child_by_field_name("key") if part.type == "pair" else part)
                value = part.child_by_field_name("value") if part.type == "pair" else part
                yield _Change((key,), True, value if key != _ANY else None)


def _first_name(node: Node | None) -> Node | None:
    """``api`` of ``api.items.get``."""
    while node is not None and node.type == "member_expression":
        node = node.child_by_field_name("object")
    return node


def _called(call: Node) -> Node | None:
    return call.child_by_field_name("constructor") or called(call)
