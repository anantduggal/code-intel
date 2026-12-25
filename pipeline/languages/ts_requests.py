"""The HTTP requests that TypeScript and JavaScript code sends: which calls are one, and to which address.

A call is a request because of where its function comes from: the platform (``fetch``) or a package that is known as a
client (:mod:`pipeline.languages.http_clients`), by the call tracer's own lookup. Names say nothing: a ``request.get``
that nothing declares is no request. The address is put together from what the code writes: literals, templates, ``+``, constants
of this file or another, and the base address a client was made with. What is computed when the code runs stays open.
"""

from __future__ import annotations

import functools
import weakref
from collections import defaultdict
from collections.abc import Callable, Collection, Container, Iterator, Mapping
from enum import Enum
from typing import TYPE_CHECKING, Literal, Protocol, TypeAlias, overload

from code_intel.constants import INSIDE, OBJECTS_READ, SENDS, SET_BASES, UNLISTED_CLIENTS, UNREAD_REQUESTS, EdgeType, NodeKind
from pipeline.api_client_mapper import ADDRESS_STARTS, Address, Request, joined, may_be_address
from pipeline.frameworks.route_match import ANY
from pipeline.languages.http_clients import GLOBALS, PACKAGES, VERBS, Client
from pipeline.languages.ts_changed import Changes
from pipeline.test_paths import is_test_path
from pipeline.ts_checks import is_set_at
from pipeline.ts_modules import is_node_module
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_texts import MAX_STEPS, NAMES, constants, is_number, may_have, member, text_of

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.ts_calls import ClassInfo, Module, TsCallTracer, _Walker
    from pipeline.ts_flow import Held

_INNER = {"member_expression": "object", "call_expression": "function", "new_expression": "constructor"}
_INNER |= dict.fromkeys(("parenthesized_expression", "non_null_expression"), "")
_WHOLE = ("http://", "https://", "//")  # an address with its host: no base stands before it
_MOST_WAYS = 8  # addresses of one request
_MOST_TRIED = 200  # of the ways to put one together
_FRONTEND = "frontend/"
_GLOBAL_NAMES = frozenset({"globalThis", "require", *(name.split(".")[0] for name in GLOBALS)})
Beyond = Callable[["Module", "Node", int], str]


class Unset(Enum):
    """``let url`` before anything gives it a value."""

    UNSET = "unset"


UNSET: Literal[Unset.UNSET] = Unset.UNSET
#: One value that a name or a key may have where it is read: (module, expression), UNSET, or None for one that cannot be read.
OneWay: TypeAlias = "tuple[Module, Node] | Unset | None"
Written = dict[str, list[str]]  # ``api.ts:API`` that an address is read from -> the files that write into it


class Reader(Protocol):
    """Reads what a function is given (pipeline/languages/ts_sends.py)."""

    def text(self, m: Module, node: Node | None) -> str: ...

    def of_key(self, m: Module, node: Node, name: str) -> str:
        """The text of a key of the object that a value is."""
        ...

    def with_later(self, m: Module, name: Node, key: str, text: str, steps: int = 0) -> str:
        """The text of a key of an object, or what that is given later."""
        ...


_Base = tuple[str, bool]  # a base address, and whether an address is resolved against it
_NO_BASE: _Base = ("", False)
_UNREAD: _Base = (ANY, False)
_SETTABLE = frozenset(name for client in PACKAGES.values() if client.defaults for name in client.base)
_MAX_STEPS = 8  # names followed from one to the next: a constant that is another constant's value


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None and node.text is not None else ""


def _operator(node: Node) -> str:
    return _text(node.child_by_field_name("operator"))


@overload
def _unwrap(node: Node) -> Node: ...
@overload
def _unwrap(node: None) -> None: ...
def _unwrap(node: Node | None) -> Node | None:
    return unwrap_expression(node)


class Requests:
    """What the walk over the files finds: the requests, and the packages that are given an address but are not known."""

    def __init__(self, tracer: TsCallTracer) -> None:
        # Its owner, and not kept by it: the two would hold each other, and with them every parsed file, until the next full collection.
        self.tr: TsCallTracer = weakref.proxy(tracer)
        self.found: list[Request] = []
        self.unlisted: dict[str, dict[str, int]] = {}  # file -> package -> calls
        self.unread: dict[str, list[int]] = {}  # file -> the lines of requests of whose address nothing is known
        self.bases: dict[str, list[str]] = {}  # file -> clients whose base address it sets later
        self.inside: dict[str, str] = {}  # file -> its path inside its package
        self._foreign: dict[tuple[str, str], bool] = {}  # (file, specifier) -> whether it means a package
        self._constants: dict[tuple[str, int, int], dict[str, Node]] = {}  # a block -> what each ``const`` in it is given
        self._counted: dict[tuple[str, str], bool] = {}  # (file, name at its top) -> whether something counts it on
        self.objects: dict[str, Written] = {}  # file -> what the addresses of its own requests are read from
        self.names = _NamesOfTheTracer(self)
        self.changes = Changes(self.names)
        self._unsure: set[str] = set()  # of the call that is read now: "address", "method", where an object that says it may change

    def notes(self) -> dict[str, Mapping[str, object]]:
        """What the File nodes have to say for ``place_requests``."""
        read = {path: dict(sorted(objects.items())) for path, objects in self.objects.items()}
        return {
            UNLISTED_CLIENTS: self.unlisted,
            SET_BASES: self.bases,
            INSIDE: self.inside,
            UNREAD_REQUESTS: self.unread,
            OBJECTS_READ: read,
        }

    def file(self, path: str) -> None:
        """A file that the walk begins with."""
        file = path.removeprefix("frontend/")
        if app := self.tr.resolver.package_around(file):
            self.inside[path] = file.removeprefix(f"{app}/")

    def call(self, walker: _Walker, call: Node, arguments: list[Node]) -> None:
        """A call whose function is none of the repository."""
        if not arguments:
            return
        self._unsure = set()
        opened = self._opened(walker, call, arguments)
        if opened is not None:
            texts = self.texts(walker.m, arguments[1])
            self._note(walker, call, opened, texts)
            if opened == "ANY" or any(ANY in text for text in texts):
                method, address = arguments[:2]
                self.tr.sends.request(walker, call, lambda r: (r.text(walker.m, method), r.text(walker.m, address)), (), self._unsure)
            return
        # Most calls end at these two questions. Where a function comes from, and what a variable holds, take far longer to find out.
        package = self._begins_with(walker, _unwrap(walker.callee(call)))
        if package is None or (package and self._is_local(walker, _unwrap(arguments[0]))):
            return
        first = _unwrap(arguments[0])
        alone = first.type == "object"  # axios({ url, method })
        address = self.option(walker.m, first, "url") if alone else first

        texts = self.texts(walker.m, address) if address is not None else [ANY]
        if package and not any(text.startswith(ADDRESS_STARTS) for text in texts):
            return
        origin = walker.origin(call) or self._origin_of_field(walker, call)
        if origin is None:
            return
        package, way = origin
        client = PACKAGES.get(package) if package else GLOBALS.get(way)
        sent = client.sends(way if package else "") if client is not None else None
        if client is None or sent is None:
            unknown = package and client is None and not is_node_module(package)  # ``path.join("/x")`` sends nothing
            if unknown and not alone and any(text.startswith(ADDRESS_STARTS) for text in texts):
                counts = self.unlisted.setdefault(walker.m.path, {})
                counts[package] = counts.get(package, 0) + 1
            return
        if alone and not client.config:
            return
        method, made = sent
        place = 0 if alone else 2 if way.rsplit(".", 1)[-1] in client.bodied else 1
        options = arguments[place] if len(arguments) > place else None
        base, clients = _NO_BASE, tuple[str, ...]()
        if client.base and not all(text.startswith(_WHOLE) for text in texts):
            base, settable = self._base_of(walker, call, client, options, made)
            clients = tuple(f"{package}{kind}" for kind in settable) if client.defaults else ()

        verb = method or self._method(walker.m, options)
        self._note(walker, call, verb, [text if text.startswith(_WHOLE) else joined(base[0], text, base[1]) for text in texts], clients)

        def read(reader: Reader) -> tuple[str, str]:
            given = reader.text(walker.m, address) if address is not None else self._spread(walker.m, first, "url", reader)
            return method or self._method_text(walker.m, options, reader), joined(base[0], given, base[1])

        if any(ANY in text for text in texts) or verb == "ANY":  # a function around it may be given the rest
            self.tr.sends.request(walker, call, read, clients, self._unsure)

    def _begins_with(self, walker: _Walker, fn: Node | None) -> str | None:
        """What the first name of a function (``api`` of ``api.items.get``) says by itself: the package it is imported from when
        that is no known client, None when it is neither imported nor declared nor a global that sends, "" when more has to be asked."""
        first = fn
        while first is not None and first.type in _INNER:  # not through a cast: it may say more than the name
            first = first.child_by_field_name(_INNER[first.type]) if _INNER[first.type] else next(iter(first.named_children), None)
        if first is None or first.type != "identifier":
            return ""
        name, m = _text(first), walker.m
        local = walker.lookup(name)
        if local is not None:
            return None if local[0] == "unknown" else ""
        if name not in m.imports:
            return "" if name in m.variables or name in m.decls or name in _GLOBAL_NAMES else None
        specifier = m.imports[name][0]
        if specifier in PACKAGES or specifier.startswith("."):
            return ""
        key = (m.path, specifier)
        if key not in self._foreign:
            self._foreign[key] = self.tr.resolver.is_package(specifier, m.path.removeprefix("frontend/"))
        return specifier if self._foreign[key] else ""

    @staticmethod
    def _is_local(walker: _Walker, value: Node | None) -> bool:
        """Whether a value begins with a name that a function or a block around the call declares."""
        while value is not None and value.type == "member_expression":
            value = _unwrap(value.child_by_field_name("object"))
        return value is not None and value.type == "identifier" and walker.lookup(_text(value)) is not None

    def _origin_of_field(self, walker: _Walker, call: Node) -> tuple[str, str] | None:
        """As ``_Walker.origin``, for a member of ``this.client`` whose declared type hides what it was given:
        ``private client: AxiosInstance = axios.create()``."""
        return self._origin_of_member(walker, _unwrap(walker.callee(call)))

    def _origin_of_member(self, walker: _Walker, value: Node | None) -> tuple[str, str] | None:
        """(package, way) of a value that a package gives, also through ``this.client``."""
        if value is None or value.type != "member_expression":
            return None
        made = walker.infer(value)
        if made is not None:
            return (made[1], made[2]) if made[0] == "package" else None
        owner = _unwrap(value.child_by_field_name("object"))
        held = self.field_of(walker.cls(), owner)
        made = type(walker)(self.tr, held[0]).infer(held[1]) if held is not None else None
        return (made[1], f"{made[2]}.{_text(value.child_by_field_name('property'))}") if made and made[0] == "package" else None

    def new(self, walker: _Walker, node: Node, arguments: list[Node]) -> None:
        """``new EventSource(address)`` sends a GET (https://html.spec.whatwg.org/multipage/server-sent-events.html)."""
        if arguments and walker.origin(node) == ("", "EventSource"):
            self._unsure = set()
            texts = self.texts(walker.m, arguments[0])
            self._note(walker, node, "GET", texts)
            if any(ANY in text for text in texts):
                self.tr.sends.request(walker, node, lambda r: ("GET", r.text(walker.m, arguments[0])), (), self._unsure)

    def _note(self, walker: _Walker, call: Node, method: str, texts: list[str], settable: tuple[str, ...] = ()) -> None:
        """A request for each address that it may have."""
        line = walker.line_of(call)
        if not any(text.strip(ANY) for text in texts):
            lines = self.unread.setdefault(walker.m.path, [])
            lines += [line] if line not in lines else []
        place = (walker.m.path, line, walker.written_at(call)[1] + 1, walker.owner(line))
        unsure = tuple(sorted(self._unsure | ({"address"} if len(texts) > 1 else set())))
        self.found += [Request(method, Address.read(text), *place, settable, unsure) for text in texts if may_be_address(text)]

    def _opened(self, walker: _Walker, call: Node, arguments: list[Node]) -> str | None:
        """The method of ``x.open("GET", address)`` on an XMLHttpRequest (https://xhr.spec.whatwg.org/#the-open()-method)."""
        fn = _unwrap(walker.callee(call))
        if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) != "open" or len(arguments) < 2:
            return None
        value = self.declared(walker.m, _unwrap(fn.child_by_field_name("object")))
        if value is None or value[1].type != "new_expression":
            return None
        made = _unwrap(value[1].child_by_field_name("constructor"))
        if made is None or _text(made) != "XMLHttpRequest" or not self.tr.is_builtin(value[0], made):
            return None
        before, self._unsure = self._unsure, set()
        method = _verb(self.text(walker.m, arguments[0]))
        self._unsure = before | ({"method"} if self._unsure else set())
        return method

    # -- values ----------------------------------------------------------------------------------------------------

    def declared(self, m: Module, node: Node | None) -> tuple[Module, Node] | None:
        """(module, expression) that a constant stands for: a name of a block around it, of the file or of another file, or a
        member of a constant object. None for a parameter, for what is assigned again, and for what is no name."""
        if node is None:
            return None
        named = node.type in NAMES
        if named and (scope := self.tr.scope_of(m, node)) is not None:
            key = (m.path, scope.start_byte, scope.end_byte)
            if key not in self._constants:
                self._constants[key] = dict(reversed([*constants(scope)]))  # the first of a name
            value = self._constants[key].get(_text(node))
            return (m, value) if value is not None else None
        root: Node | None = node
        while root is not None and root.type == "member_expression":
            root = _unwrap(root.child_by_field_name("object"))
        if root is None or root.type not in NAMES:
            return None
        bound = None
        if self.tr.scope_of(m, root) is None:
            bound = self.tr.bind_module_name(m, _text(node)) if named else self.tr.bind_reference(m, node)
        if bound is not None and bound[0] == "local":
            _, at, name = bound
            value = _unwrap(at.variables.get(name, (None, None))[1])
            return (at, value) if value is not None and name not in at.assigned and not self._is_counted(at, name) else None
        if node.type != "member_expression":
            return None
        held = self.declared(m, _unwrap(node.child_by_field_name("object")))
        name = _text(node.child_by_field_name("property"))
        value = self.option(*held, name) if held is not None else None
        if held is None or value is None or (value.type == "number" and self.changes.may_differ(*held, name)):  # ``o.page++``
            return None
        return (held[0], value)

    def _is_counted(self, m: Module, name: str) -> bool:
        """Whether something in a file counts on a variable at its top: ``page++``."""
        if (key := (m.path, name)) not in self._counted:
            words = self.tr.marks(m).words(name, m.tree.root_node)
            self._counted[key] = any(
                word.parent is not None and word.parent.type == "update_expression" and self.tr.scope_of(m, word) is None for word in words
            )
        return self._counted[key]

    def text(self, m: Module, node: Node | None, steps: int = 0, beyond: Beyond | None = None) -> str:
        """The text an expression gives, with ANY for each part that is computed when the code runs. *beyond*: what else can be read."""
        return text_of(m, node, self.declared, beyond, steps)

    def texts(self, m: Module, node: Node | None) -> list[str]:
        """Each text that an expression may give when the request is sent: with ``API.orders = "/api/v2/orders"`` somewhere that one as well as the
        one that ``API`` is declared with, and with ``if (old) url = "/v1"`` what ``url`` was before it, too."""
        found: dict[str, None] = {}
        read: Written = {}
        todo: list[dict[int, int]] = [{}]  # which of its values each name or member of the expression has
        for chosen in todo:
            way = _OneWay(self, read, chosen)
            text = text_of(m, node, way.declared, way.beyond)
            if way.open:
                todo += [{**chosen, way.open[0][0]: nth} for nth in range(way.open[0][1])]
            elif not way.asks_for_nothing:
                found[text] = None
            if len(found) == _MOST_WAYS or len(todo) > _MOST_TRIED:
                break
        if read:
            self.objects.setdefault(m.path, {}).update(read)
        return [*found] or [ANY]

    def ways(self, read: Written, m: Module, node: Node) -> list[OneWay] | None:
        """Each value that a variable or a key may have where it is read; and None in place of the list for what has one value, or none that is known.
        The object of the key comes into *read*."""
        if node.type == "member_expression":
            held = self.declared(m, _unwrap(node.child_by_field_name("object")))
            if held is None or held[1].type != "object":
                return None
            key = _text(node.child_by_field_name("property"))
            values = self.ways_of_key(read, held, key)
            return [*values, UNSET] if values and self._may_be_missing(m, node, held, key) else values
        at, name, scope = m, _text(node), self.tr.scope_of(m, node)
        if scope is None:
            bound = self.tr.bind_module_name(m, name)
            if bound is None or bound[0] != "local" or bound[2] not in bound[1].assigned:
                return None
            _, at, name = bound
        elif self.declared(m, node) is not None:
            return None
        flow = self.tr.variable(at, name, scope if scope is not None else at.tree.root_node)
        values = (flow.at(node) if at is m else flow.at_last()) or ()
        ways = [
            _value_of(at, held)
            for held in sorted(values, key=lambda held: held.node.start_byte if held.node is not None else -1)
            if held.how != "nothing"
        ]
        if not any(ways):
            return None
        return [*self._any_number(ways), *([UNSET] if at is m and self.may_be_unset(m, node) else [])]

    def is_nothing(self, m: Module, value: Node) -> bool:
        """Whether an expression is ``undefined``, ``void 0`` or ``null``. Not what ``export let base = null`` begins with: a component of Svelte gets
        it from the page around it (https://svelte.dev/docs/svelte/legacy-export-let)."""
        if value.type not in ("null", "undefined", "identifier", "unary_expression"):
            return False
        if not (
            _text(value.child_by_field_name("operator")) == "void" if value.type == "unary_expression" else self.tr.is_nothing(m, value)
        ):
            return False
        declared = value.parent.parent if value.parent is not None and value.parent.type == "variable_declarator" else None
        is_given = declared is not None and declared.parent is not None and declared.parent.type == "export_statement"
        return not is_given or any(c.type == "const" for c in (declared.children if declared is not None else ()))

    def may_be_unset(self, m: Module, name: Node) -> bool:
        """Whether nothing may have given a variable a value where it is read, ``let url; if (beta) url = "/v2"``, and no condition there says that
        one did."""
        scope = self.tr.scope_of(m, name)
        around, text = scope if scope is not None else m.tree.root_node, _text(name)
        if all(held.how != "nothing" for held in self.tr.variable(m, text, around).at(name) or ()):
            return False
        return not is_set_at(name, self.tr.marks(m).places(text, around), self.tr.marks(m))

    def _may_be_missing(self, m: Module, node: Node, held: tuple[Module, Node], key: str) -> bool:
        """The same for a key that an object does not begin with, ``const o = {}; if (beta) o.base = "/v2"``, where ``o.base`` is read."""
        if member(held[1], key) is not None or may_have(held[1], key) or self.is_just_given(m, node, held, key):
            return False
        of, marks = _text(node.child_by_field_name("object")), self.tr.marks(m)
        around = (word.parent for word in (marks.places(of, m.tree.root_node) if of.isidentifier() else ()))
        same = [one for one in around if one is not None and one.type == "member_expression" and _text(one) == _text(node)]
        return not is_set_at(node, same, marks)

    def is_just_given(self, m: Module, node: Node, held: tuple[Module, Node], key: str) -> bool:
        """Whether a statement above a place gives an object the key whenever the code comes there: it stands in a block that the place is in, too."""
        for at, value in self.changes.given(*held, key):
            given = value.parent if at is m and value is not None else None
            statement = given.parent if given is not None and given.type == "assignment_expression" else None
            block = statement.parent if statement is not None and statement.type == "expression_statement" else None
            is_above = statement is not None and statement.end_byte <= node.start_byte
            if is_above and block is not None and block.type in ("statement_block", "program") and node.start_byte < block.end_byte:
                return True
        return False

    def ways_of_key(self, read: Written, held: tuple[Module, Node], key: str) -> list[OneWay] | None:
        """The same for a key of an object literal."""
        if (of := self.names.name_of(*held)) is not None:
            read[of] = [_plain(path) for path in self.changes.writers(*held)]
        own, given = member(held[1], key), self.changes.given(*held, key)
        ways = [*([(held[0], own)] if own is not None else []), *((at, value) if value is not None else None for at, value in given)]
        return self._any_number(ways) if given else None

    def _any_number(self, ways: list[tuple[Module, Node] | None]) -> list[OneWay]:
        """Of several values a number is counted on, ``i++``: which one it is nobody can say."""
        return [None if way is not None and len(ways) > 1 and is_number(*way, self.declared) else way for way in ways]

    def asking_again(self, files: Collection[str] | None) -> set[str]:
        """The files that an update leaves as they are, and of which an address may be another one now: who wrote into an object that they read it
        from has changed or is gone, or a changed file writes into it now."""
        noted = {
            path: objects
            for path in self.tr.nodes_by_file
            if files is not None and path not in files
            if (objects := self.names.noted(path))
        }
        now, changed = dict[str, list[str]](), {_plain(path) for path in files or ()}
        for name in {name for objects in noted.values() for name in objects}:
            held = self.names.object_named(name)
            now[name] = [_plain(path) for path in self.changes.writers(*held)] if held is not None else []
        return {
            path
            for path, objects in noted.items()
            if any(now[name] != writers or not changed.isdisjoint(writers) for name, writers in objects.items())
        }

    def _spread(self, m: Module, options: Node | None, name: str, reader: Reader) -> str:
        """The text of a key that an object literal has from the one object that it spreads."""
        spread = [p for p in options.named_children if p.type == "spread_element"] if options is not None else []
        of = _unwrap(next(iter(spread[0].named_children), None)) if len(spread) == 1 else None
        return reader.of_key(m, of, name) if of is not None else ANY

    def _method_text(self, m: Module, options: Node | None, reader: Reader) -> str:
        """As :meth:`_method`, where a part of it is a parameter; "" where none is given."""
        if options is None:
            return ""
        held = self.object_of(m, options)
        if held is None:
            return reader.of_key(m, _unwrap(options), "method")
        given = self.option(*held, "method")
        text = self._spread(*held, "method", reader) if may_have(held[1], "method") else ""
        return reader.with_later(m, _unwrap(options), "method", reader.text(held[0], given) if given is not None else text)

    def object_of(self, m: Module, value: Node | None) -> tuple[Module, Node] | None:
        """(module, object literal) that a value is, written in its place or held by a constant."""
        value = _unwrap(value)
        held = (m, value) if value is not None and value.type == "object" else self.declared(m, value)
        return held if held is not None and held[1].type == "object" else None

    def option(self, m: Module, options: Node | None, name: str) -> Node | None:
        """The value an object literal gives a key; None when it has none, or when what it spreads may give another."""
        options = _unwrap(options)
        if options is None or options.type != "object":
            return None
        if self.changes.may_differ(m, options, name):
            self._unsure.add("address")
        return member(options, name)

    def _method(self, m: Module, options: Node | None) -> str:
        """The method the options give; GET where they give none, "ANY" where they cannot be read."""
        if options is None:
            return "GET"
        before, self._unsure = self._unsure, set()
        held = self.object_of(m, options)
        given = self.option(*held, "method") if held is not None else None
        if held is None or (given is None and may_have(held[1], "method")):
            method = "ANY"
        else:
            method = _verb(self.text(held[0], given)) if given is not None else "GET"
        self._unsure = before | ({"method"} if self._unsure else set())  # what was unsure here is not the address
        return method

    def assigned(self, walker: _Walker, assignment: Node) -> None:
        """``axios.defaults.baseURL = address``: the base address of a client, set after the client was made."""
        left = assignment.child_by_field_name("left")
        name = _text(left.child_by_field_name("property")) if left is not None and left.type == "member_expression" else ""
        if left is None or name not in _SETTABLE:
            return
        held = _unwrap(left.child_by_field_name("object"))
        origin = self._origin_of_member(walker, held)
        package, way = origin if origin is not None else ("", "")
        client = PACKAGES.get(package)
        if client is None or name not in client.base or not client.defaults or not f".{way}".endswith(f".{client.defaults}"):
            return
        clients = self.bases.setdefault(walker.m.path, [])
        if (name := f"{package}()" if "()" in way else package) not in clients:
            clients.append(name)

    def _base_of(self, walker: _Walker, call: Node, client: Client, options: Node | None, made: bool) -> tuple[_Base, tuple[str, ...]]:
        """The base address of a call, its own or the one its client was made with; and for which clients one that is set later
        would take its place: "" for the package itself, "()" for what it makes."""
        if options is not None:
            held = self.object_of(walker.m, options)
            own = self._given_base(held, client) if held is not None else _UNREAD
            if own is not None:
                return own, ()
        if not made:
            return _NO_BASE, ("",)
        fn = _unwrap(walker.callee(call))
        maker = fn if fn is None or fn.type != "member_expression" else _unwrap(fn.child_by_field_name("object"))
        # ``api("/x")`` is the client itself, ``api.get("/x")`` a member of it
        for at in (fn, maker):
            found = self._made_by(walker, at, client)
            if found is not None:
                return found, ("()",) if found[0] else ("", "()")
        return _UNREAD, ()

    def _given_base(self, options: tuple[Module, Node], client: Client) -> _Base | None:
        """The base address that options give; None when they give none."""
        given = [(name, value) for name in client.base if (value := self.option(*options, name)) is not None]
        if len(given) == 1:
            return self.text(options[0], given[0][1]), given[0][0] in client.resolved
        return _UNREAD if given or any(may_have(options[1], name) for name in client.base) else None

    def _made_by(self, walker: _Walker, node: Node | None, client: Client) -> _Base | None:
        """The base address in the call that made a client, following ``extend`` to the client it extends."""
        at = (walker.m, node) if node is not None else None
        for _ in range(_MAX_STEPS):
            if at is None:
                return None
            m, value = at
            if value.type != "call_expression":
                at = self.field_of(walker.cls(), value) or self.declared(m, value)
                continue
            fn = _unwrap(value.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) not in client.makers:
                return None
            options = next(iter(_arguments(value)), None)
            if options is not None:
                held = self.object_of(m, options)
                given = self._given_base(held, client) if held is not None else _UNREAD
                if given is not None:
                    return given
            source = _unwrap(fn.child_by_field_name("object"))
            if source is None:
                return None
            origin = self.tr.value_ty(self.tr.bind_module_name(m, _text(source))) if source.type == "identifier" else None
            if origin is not None and origin[0] == "package" and "()" not in origin[2]:
                return _NO_BASE  # made from the package itself, without a base address
            at = (m, source)
        return None

    @staticmethod
    def field_of(c: ClassInfo | None, node: Node | None) -> tuple[Module, Node] | None:
        """(module, expression) that ``this.client`` was given where the class declares it, or in its constructor."""
        if c is None or node is None or node.type != "member_expression" or _text(node.child_by_field_name("object")) != "this":
            return None
        c = c.of_this(node.child_by_field_name("object"))
        name = _text(node.child_by_field_name("property"))
        how, value = c.fields.get(name, ("", None))
        if how != "expr":  # its type is declared, and what it is given stands beside that
            value = c.typed[name].child_by_field_name("value") if name in c.typed else None
            value = value or next((v for ctor in c.functions.get("constructor", ()) for n, v in _given(ctor) if n == name), None)
        return (c.module, _unwrap(value)) if value is not None else None

    @staticmethod
    def given_by(c: ClassInfo, name: str) -> Node | None:
        """What a class itself gives a field of its objects when it makes one: the last in its constructor, else where the field is declared."""
        in_constructor = [value for made in c.functions.get("constructor", ()) for of, value in _given(made) if of == name]
        how, value = c.fields.get(name, ("", None))
        if how != "expr":
            value = c.typed[name].child_by_field_name("value") if name in c.typed else None
        return in_constructor[-1] if in_constructor else value


class _OneWay:
    """One reading of an expression: which of its values each name or member in it has."""

    def __init__(self, requests: Requests, read: Written, chosen: Mapping[int, int]) -> None:
        self._requests, self._read, self._chosen = requests, read, chosen
        self.open: list[tuple[int, int]] = []  # a name of which none is chosen yet, and how many it has
        self.asks_for_nothing = False  # a part of it is ``undefined``: that is no address

    def _value(self, m: Module, name: Node) -> OneWay:
        ways = self._requests.ways(self._read, m, name)
        if ways is None:
            return self._requests.declared(m, name)
        if name.id not in self._chosen and len(ways) > 1:
            self.open.append((name.id, len(ways)))
        return ways[self._chosen.get(name.id, 0)]

    def declared(self, m: Module, name: Node) -> tuple[Module, Node] | None:
        value = self._value(m, name)
        return value if not isinstance(value, Unset) else None

    def beyond(self, m: Module, node: Node, steps: int) -> str:
        """``url ?? "/api/orders"`` and ``url || "/api/orders"`` where the variable has no value, or none that counts."""
        if _operator(node) in ("??", "||"):
            text = self._or_nothing(m, node, steps)
        else:
            text = None if node.type in (*NAMES, "member_expression") and self._value(m, node) is UNSET else ANY
        self.asks_for_nothing |= text is None
        return ANY if text is None else text

    def _or_nothing(self, m: Module, node: Node | None, steps: int) -> str | None:
        """The text of an expression, None where it is ``undefined`` or ``null``."""
        node = _unwrap(node)
        if node is None or steps > MAX_STEPS:
            return ANY
        if (operator := _operator(node)) in ("??", "||"):
            left = self._or_nothing(m, node.child_by_field_name("left"), steps + 1)
            goes_on = left is None or (operator == "||" and left == "")
            return self._or_nothing(m, node.child_by_field_name("right"), steps + 1) if goes_on else left
        if node.type in (*NAMES, "member_expression"):
            value = self._value(m, node)
            if value is not None:
                return self._or_nothing(*value, steps + 1) if not isinstance(value, Unset) else None
        return None if self._requests.is_nothing(m, node) else text_of(m, node, self.declared, self.beyond, steps + 1)


class _NamesOfTheTracer:
    """How the tracer finds the names of a file, for ``Changes``. What another file does with an object is not looked at."""

    def __init__(self, requests: Requests) -> None:
        self.requests: Requests = weakref.proxy(requests)  # as there: the two would hold each other
        self.tr = requests.tr
        self.files: Collection[str] | None = None  # those that this update reads; None for a build, which reads all

    def place(self, at: Module) -> tuple[str, Node]:
        return at.path, at.tree.root_node

    def scope_of(self, at: Module, name: Node) -> Node | None:
        return self.tr.scope_of(at, name)

    def bound_in(self, at: Module, scope: Node) -> Container[str]:
        return self.tr.bound_in(at, scope)

    def is_known(self, at: Module, name: str) -> bool:
        return any(name in names for names in (at.imports, at.decls, at.classes, at.variables))

    def declared(self, at: Module, node: Node) -> tuple[Module, Node] | None:
        return self.requests.declared(at, node)

    def function_named(self, at: Module, name: str) -> tuple[Module, Node] | None:
        return next(iter(self.tr.functions_named(self.tr.bind_module_name(at, name))), None)

    def package_of(self, at: Module, name: str) -> str | None:
        bound = self.tr.bind_module_name(at, name)
        return bound[1] if bound is not None and bound[0] == "package" else None

    def is_of_a_module(self, at: Module, member: Node) -> bool:
        first: Node | None = member
        while first is not None and first.type == "member_expression":
            first = first.child_by_field_name("object")
        is_name = first is not None and first.type == "identifier" and self.tr.scope_of(at, first) is None
        return is_name and self.tr.bind_reference(at, member) is not None

    def field(self, at: Module, member: Node) -> tuple[Module, Node] | None:
        around = member.parent
        while around is not None and around.type != "class_body":
            around = around.parent
        named = around.parent if around is not None else None
        return self.requests.field_of(at.classes.get(_text(named.child_by_field_name("name"))) if named is not None else None, member)

    @property
    def sees_writes_alone(self) -> bool:
        return True

    def importers(self, at: Module, literal: Node) -> Iterator[tuple[Module, str, tuple[str, ...]]]:
        """Also through files that hand it on. What a test does to it says nothing of the application. An update knows who writes into an object that
        a file asked for before, and asks besides those only the files that it reads."""
        name = self.name_of(at, literal)
        if name is None:  # a constant of a function: no other file can name it
            return
        known, constant = self._known.get(name) if self.files is not None else None, name.rpartition(":")[2]
        exported = [one for one, step in at.exports.items() if step[0] == "local" and step[-1] == constant]
        todo, seen = [at.path], {at.path}
        while todo:
            for path in self._importing.get(todo.pop(), ()):
                if path in seen or (is_test_path(path) and not is_test_path(at.path)):
                    continue
                seen.add(path)
                if path in self._handing_on:
                    todo.append(path)
                is_asked = known is None or _plain(path) in known or path in (self.files or ())
                m = self.tr.module(path) if is_asked else None
                if m is None:
                    continue
                for local in m.imports:
                    bound = self.tr.bind_module_name(m, local)
                    if bound is not None and bound[0] == "ns":  # import * as paths, const paths = require("./paths")
                        each = ((one, self.tr.resolve_export(bound[1], one)) for one in exported)
                        yield from ((m, local, (one,)) for one, found in each if self._holds(found, at, literal))
                    elif self._holds(bound, at, literal):
                        yield m, local, ()

    @staticmethod
    def _holds(bound: tuple | None, at: Module, literal: Node) -> bool:
        return (
            bound is not None and bound[0] == "local" and bound[1] is at and _unwrap(at.variables.get(bound[2], (None, None))[1]) == literal
        )

    @functools.cached_property
    def _importing(self) -> dict[str, list[str]]:
        """A file -> those that import something of it, or hand it on."""
        found: dict[str, set[str]] = defaultdict(set)
        for edge in self.tr.graph.get_edges(EdgeType.IMPORTS):
            source, target = self.tr.graph.get_node(edge.source_id), self.tr.graph.get_node(edge.target_id)
            if source is not None and target is not None and source.file_path != target.file_path:
                found[target.file_path].add(source.file_path)
        return {path: sorted(files) for path, files in found.items()}

    @functools.cached_property
    def _handing_on(self) -> set[str]:
        """The files with a line such as ``export * from "./api"``."""
        files = (node for nodes in self.tr.nodes_by_file.values() for node in nodes if node.kind == NodeKind.FILE)
        return {node.file_path for node in files if any(item.get("reexport") for item in (node.metadata or {}).get("imports", ()))}

    @functools.cached_property
    def _known(self) -> dict[str, set[str]]:
        """Of each object that a file reads an address from, and that this update leaves as it is: who wrote into it in the build before."""
        found: dict[str, set[str]] = {}
        for path in self.tr.nodes_by_file:
            for name, writers in self.noted(path).items() if path not in (self.files or ()) else ():
                found.setdefault(name, set()).update(writers)
        return found

    def name_of(self, at: Module, literal: Node) -> str | None:
        """``api.ts:API`` for the constant at the top of a file, or its default export, that holds an object, also one inside it."""
        around: Node | None = literal
        while around is not None and around.type != "variable_declarator":
            around = around.parent
        name = _text(around.child_by_field_name("name")) if around is not None else "default"
        value = at.variables.get(name, (None, None))[1]
        is_in_it = value is not None and value.start_byte <= literal.start_byte and literal.end_byte <= value.end_byte
        return f"{_plain(at.path)}:{name}" if is_in_it else None

    def object_named(self, name: str) -> tuple[Module, Node] | None:
        path, _, constant = name.rpartition(":")
        path = path if path in self.tr.nodes_by_file else f"{_FRONTEND}{path}"
        m = self.tr.module(path) if path in self.tr.nodes_by_file else None
        value = _unwrap(m.variables.get(constant, (None, None))[1]) if m is not None else None
        return (m, value) if m is not None and value is not None and value.type == "object" else None

    def noted(self, path: str) -> Written:
        """What the addresses that a file says are read from, in the build before: those of its requests, and what it gives to functions that send."""
        node = next((node for node in self.tr.nodes_by_file[path] if node.kind == NodeKind.FILE), None)
        notes = (node.metadata or {}) if node is not None else {}
        found: Written = dict(notes.get(OBJECTS_READ) or {})
        for read in notes.get(SENDS, {}).get("read", {}).values():
            found |= read
        return found


def _plain(path: str) -> str:
    """Without the folder that the tracer reads all under."""
    return path.removeprefix(_FRONTEND)


def _value_of(at: Module, held: Held) -> tuple[Module, Node] | None:
    """The expression that gives a variable what it holds; None where that is no plain ``x = value``."""
    node = held.node
    if held.how == "declared" and node is not None:
        name = node.child_by_field_name("name")
        node = node.child_by_field_name("value") if name is not None and name.type == "identifier" else None
    return (at, node) if node is not None and held.how in ("declared", "set") else None


def _given(constructor: Node) -> Iterator[tuple[str, Node]]:
    """(name, value) of each ``this.name = value`` that stands directly in a constructor."""
    body = constructor.child_by_field_name("body")
    for statement in body.named_children if body is not None else ():
        assigned = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
        if assigned is not None and assigned.type == "assignment_expression":
            left, right = assigned.child_by_field_name("left"), assigned.child_by_field_name("right")
            if left is None or right is None or left.type != "member_expression":
                continue
            if _text(left.child_by_field_name("object")) == "this":
                yield _text(left.child_by_field_name("property")), right


def _arguments(call: Node) -> list[Node]:
    given = call.child_by_field_name("arguments")
    return [a for a in given.named_children if a.type != "comment"] if given is not None else []


def _verb(text: str) -> str:
    return VERBS.get(text.lower(), "ANY")
