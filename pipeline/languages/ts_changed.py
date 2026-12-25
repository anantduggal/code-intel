"""Whether a key of an object may hold something else than its literal says when a request reads it: ``init.method = "POST"``. A list is
such an object, too: ``paths.push("./x.js")``.

Every place in the file that names the object's variable is looked at. Either it is a read, and all reads are listed here; or it
writes a key; or the object goes on, to another name, into a list or to a function, and what happens to it there is not known. The
last two make a key uncertain, also for an object that is written ``as const``: TypeScript hands it to a parameter that may be
written to. Order says nothing: a change behind a request may run before it, in a loop or another call.
"""

from __future__ import annotations

import re
import weakref
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

from pipeline.languages.http_clients import GLOBALS, PACKAGES
from pipeline.languages.ts_builtins import ARRAY_READS, GIVE_WHAT_IT_HOLDS, ONLY_READ
from pipeline.ts_recover import called
from pipeline.ts_scopes import CLASSES, FUNCTIONS, NO_CALLS

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.ts_calls import ClassInfo, Module
    from pipeline.languages.ts_requests import Requests

Path = tuple[str, ...]  # the way to a key: ``("headers", "Accept")``
_ANY = "*"  # no key is written so: it stands for each one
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


class Changes:
    """Answers for the objects that requests read."""

    def __init__(self, requests: Requests) -> None:
        self.requests: Requests = weakref.proxy(requests)  # as there: the two would hold each other
        self.tr = requests.tr
        self._uncertain: dict[tuple[str, int], _Ways] = {}  # (file, place of a variable or an exported literal) -> its uncertain keys
        self._named: dict[tuple[str, str], dict[int, list[Node]]] = {}  # (file, name) -> its places, by what declares it

    def may_grow(self, m: Module, array: Node) -> bool:
        """Whether a list may hold more than its literal says when it is read."""
        return self.may_differ(m, array, _ANY)

    def may_differ(self, m: Module, literal: Node, name: str) -> bool:
        """Whether a key of an object literal, or what holds the literal, may be another one when the request is sent."""
        wanted: Path = (name,)
        around: Node | None = literal
        while around is not None and around.type != "variable_declarator":
            if around.type == "pair":
                wanted = (_key(around.child_by_field_name("key")), *wanted)
            elif around.type != "object" and around is not literal and _unwrap(around) == around:
                return False  # written where it is used, so nothing else can name it
            around = around.parent
        variable = around.child_by_field_name("name") if around is not None else None
        if around is None or variable is None or variable.type != "identifier":
            return False
        key = (m.path, variable.start_byte)
        if key not in self._uncertain:
            self._uncertain[key] = _Ways(self._uncertain_in(m, around.child_by_field_name("value"), variable))
        return any(len(way) <= len(wanted) for way in self._uncertain[key].near(wanted))

    def _uncertain_in(self, m: Module, literal: Node | None, variable: Node | None = None) -> Iterator[Path]:
        """The ways to the keys of an object literal that some place may change: one that names its *variable*, or a ``this``."""
        if literal is None:
            return
        named: list[tuple[Path, Node]] = []
        if variable is not None:
            scope = self.tr.scope_of(m, variable)
            named += [((), node) for node in self._places(m, _text(variable))[scope.id if scope is not None else 0] if node != variable]
        whole = _unwrap(literal)
        values: dict[Path, Node] = {(): whole} if whole is not None and whole.type == "array" else {}
        others: set[Path] = set()  # the ways where something else than one function is put
        owners: dict[int, Path | None] = {}  # function -> the way to the object it has as ``this``; None: it has no ``this``
        ends: dict[int, Node | None] = {}  # assignment -> the value at its end: ``x.a = x.b = value``

        def stands(way: Path, value: Node) -> Iterator[tuple[Path, Node]]:
            """What stands at a way, and by which places its functions name the object."""
            for at, part, alone in _values_in(value, way):
                function = self._function(m, part)
                if alone and _ANY not in at:
                    if at in values:
                        others.add(at)
                    values[at] = function or part
                if function is None or function.type == "arrow_function" or not at:
                    continue
                if function.id not in owners:
                    own = [(at[:-1], node) for node in _this_of(function)]
                    owners[function.id] = at[:-1] if own else None
                    yield from own
                elif owners[function.id] not in (None, at[:-1]):
                    others.add(())  # one function of two objects, ``x.a.go = x.b.go = function () { … }``: all of it is uncertain

        named += stands((), literal)
        for before, node in named:  # it grows by ``init.post = function () { this.method = "POST" }``
            way, value = _climb(node)
            if way and value.parent is not None and _is_written(value, value.parent):
                at, put = (*before, *way), _end(value.parent.child_by_field_name("right"), ends)
                if put is not None:
                    named += stands(at, put)
                if put is None or self._function(m, put) is None:
                    others.add(at)
        if () in others:
            yield (_ANY,)
        values = {way: value for way, value in values.items() if way not in others}
        for before, node in named:
            for way in self._what_happens(m, node, before, values):
                yield (*before, *way)

    def _function(self, m: Module, value: Node) -> Node | None:
        """The function that a value is, written there or declared in the same file under a name."""
        if value.type in ("identifier", "shorthand_property_identifier"):
            held = self.requests.declared(m, value)
            if held is None and self.tr.scope_of(m, value) is None:
                named = self.tr.functions_named(self.tr.bind_module_name(m, _text(value)))
                held = named[0] if len(named) == 1 else None  # a name that is set again can be each of several, or none that is known
            if held is None or held[1] is None or held[1].type not in FUNCTIONS:
                return None
            return held[1] if held[0] is m or held[1].type == "arrow_function" else None
        return value if value.type in FUNCTIONS else None

    def _places(self, m: Module, name: str) -> dict[int, list[Node]]:
        """The places of a file where a name stands for a value, by the function or block that declares it; 0 for the file. Neither
        the name of a parameter in a type is such a place nor one in an import, nor the tag ``<form>``: a small letter makes it one of the
        platform (https://react.dev/reference/react-dom/components#all-html-components)."""
        if (m.path, name) in self._named:
            return self._named[m.path, name]
        self._named[m.path, name] = places = defaultdict(list)
        root, text, known = m.tree.root_node, name.encode(), dict[int, int | None]()
        for found in re.finditer(re.escape(text), root.text or b""):
            node = root.descendant_for_byte_range(root.start_byte + found.start(), root.start_byte + found.end())
            if node is None or node.text != text or node.type not in ("identifier", "shorthand_property_identifier"):
                continue
            if name[0].islower() and node.parent is not None and node.parent.type in _TAGS:
                continue
            passed: list[int] = []
            at = node.parent
            while at is not None and at.id not in known:
                if at.type in NO_CALLS or at.type.endswith("_signature"):
                    known[at.id] = None
                elif at.type == "program" or name in self.tr.bound_in(m, at):
                    known[at.id] = at.id if at.type != "program" else 0
                else:
                    passed.append(at.id)
                    at = at.parent
            scope = known[at.id] if at is not None else None
            known |= dict.fromkeys(passed, scope)
            if scope is not None:
                places[scope].append(node)
        return places

    def _what_happens(self, m: Module, mention: Node, before: Path, values: dict[Path, Node]) -> Iterable[Path]:
        """The ways to the keys that are uncertain because of a place that names an object; none for a read. The object stands at
        *before* of the variable's, and *values* says what is known to stand at each way of that one."""
        way, value = _climb(mention)
        around = value.parent
        if around is None:
            return
        if _is_written(value, around):
            yield way or (_ANY,)
            return
        if _is_copied(value, around):
            yield (*way, _ANY, _ANY)
            return
        if around.type in _CALLS:  # where a function of the object runs, the object is ``this``: one of the places
            if way and way[-1] in ARRAY_READS and (of := values.get((*before, *way[:-1]))) is not None and of.type == "array":
                return
            if way and ((function := values.get((*before, *way))) is None or function.type not in FUNCTIONS):
                yield (*way[:-1], _ANY)
            return
        inside, given = _holder(value)  # ``console.log({ init })``
        if given.parent is not None and given.parent.type == "arguments" and given.parent.parent is not None:
            left = self._left_by(m, given.parent.parent, given)
            if left is not None:
                yield (*way, *(left if given == value else left[:1]))
            return
        if given.parent is not None and _is_exported(given.parent):
            if given != value:
                yield from ((*way, *changed) for changed in self._by_functions_beside(m, given, inside))
            return
        reads = around.type in _READS or (around.type.endswith("_statement") and around.type not in _GO_ON)
        if around.type == "template_substitution":
            reads = not _is_tagged(around)
        if not reads:
            yield (*way, _ANY)

    def _by_functions_beside(self, m: Module, literal: Node, inside: Path) -> Iterator[Path]:
        """The ways to what the functions that are exported beside an object change in it: ``this.init.method = "POST"``. One that gives
        ``this.init`` another object leaves this one as it is."""
        key = (m.path, literal.start_byte)
        if key not in self._uncertain:
            self._uncertain[key] = _Ways(())  # an object that is exported in itself
            self._uncertain[key] = _Ways(self._uncertain_in(m, literal))
        for way in self._uncertain[key].near(inside) if inside else ():
            if len(way) > len(inside):
                yield way[len(inside) :]
            elif way[-1] == _ANY:
                yield (_ANY,)

    def _left_by(self, m: Module, call: Node, given: Node) -> Path | None:
        """The way to what is uncertain in an object after a call that is *given* it; None where the function is known to read it only:
        one of the platform, or of a client."""
        function = _called(call)
        root = _first_name(function)
        if root is not None and root.type == "identifier" and self._is_free(m, root):
            name = re.sub(r"^(?:window|self|globalThis)\.|\s", "", _text(function))
            if name in GLOBALS or name in ONLY_READ or name.startswith("console."):
                return None
            if name == "Object.assign":  # writes to the first, reads the others
                arguments = given.parent.named_children if given.parent is not None else []
                return (_ANY, _ANY) if given != next((a for a in arguments if a.type != "comment"), None) else (_ANY,)
            return (_ANY, _ANY) if name in GIVE_WHAT_IT_HOLDS else (_ANY,)
        return None if self._is_client(m, function) else (_ANY,)

    def _is_free(self, m: Module, name: Node) -> bool:
        """Whether nothing in the file declares or imports a name: it is one of the platform, or of nobody we know."""
        declared = any(_text(name) in names for names in (m.imports, m.decls, m.classes, m.variables))
        return not declared and self.tr.scope_of(m, name) is None

    def _is_client(self, m: Module, function: Node | None) -> bool:
        """``axios.get``, ``this.http.get`` with ``http = axios.create()``."""
        at = function
        for _ in range(_MAX_STEPS):
            at = _unwrap(at)
            if at is None:
                return False
            if at.type in _CALLS:
                at = _called(at)
                continue
            bound = self.tr.bind_module_name(m, _text(at)) if at.type == "identifier" and self.tr.scope_of(m, at) is None else None
            if bound is not None and bound[0] == "package":
                return bound[1] in PACKAGES
            first = _first_name(at)
            if at.type == "identifier" or self._of_a_module(m, at):
                held = self.requests.declared(m, at)
            elif first is not None and first.type == "this":
                held = self.requests.field_of(_class_around(m, at), at)
            else:
                held = None
            if held is not None:
                m, at = held
            elif at.type == "member_expression":
                at = at.child_by_field_name("object")
            else:
                return False
        return False

    def _of_a_module(self, m: Module, member: Node) -> bool:
        """Whether a member is what a file exports, ``api`` of ``import * as lib``, and not one of an object that hides that name:
        what such an object holds is the question that is being answered."""
        first = _first_name(member)
        return (
            first is not None
            and first.type == "identifier"
            and self.tr.scope_of(m, first) is None
            and self.tr.bind_reference(m, member) is not None
        )


def _first_name(node: Node | None) -> Node | None:
    """``api`` of ``api.items.get``."""
    while node is not None and node.type == "member_expression":
        node = node.child_by_field_name("object")
    return node


def _called(call: Node) -> Node | None:
    return call.child_by_field_name("constructor") or called(call)


def _class_around(m: Module, node: Node) -> ClassInfo | None:
    """The class whose instance ``this`` is."""
    around = node.parent
    while around is not None and around.type != "class_body":
        around = around.parent
    named = around.parent if around is not None else None
    return m.classes.get(_text(named.child_by_field_name("name"))) if named is not None else None
