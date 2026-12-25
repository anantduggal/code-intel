"""The HTTP requests that TypeScript and JavaScript code sends: which calls are one, and to which address.

A call is a request because of where its function comes from: the platform (``fetch``) or a package that is known as a
client (:mod:`pipeline.languages.http_clients`), by the call tracer's own lookup. Names say nothing: a ``request.get``
that nothing declares is no request. The address is put together from what the code writes: literals, templates, ``+``, constants
of this file or another, and the base address a client was made with. What is computed when the code runs stays open.
"""

from __future__ import annotations

import weakref
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from functools import partial
from typing import TYPE_CHECKING, Protocol, overload

from code_intel.constants import INSIDE, SET_BASES, UNLISTED_CLIENTS, UNREAD_REQUESTS
from pipeline.api_client_mapper import ADDRESS_STARTS, Address, Request, joined, may_be_address
from pipeline.frameworks.route_match import ANY
from pipeline.languages.http_clients import GLOBALS, PACKAGES, VERBS, Client
from pipeline.languages.ts_changed import Changes
from pipeline.ts_modules import is_node_module
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_texts import NAMES, constants, may_have, member, text_of

if TYPE_CHECKING:
    from tree_sitter import Node

    from pipeline.languages.ts_calls import ClassInfo, Module, TsCallTracer, _Walker

_INNER = {"member_expression": "object", "call_expression": "function", "new_expression": "constructor"}
_INNER |= dict.fromkeys(("parenthesized_expression", "non_null_expression"), "")
_GLOBAL_NAMES = frozenset({"globalThis", "require", *(name.split(".")[0] for name in GLOBALS)})
Beyond = Callable[["Module", "Node", int], str]


class Reader(Protocol):
    """Reads what a function is given (pipeline/languages/ts_sends.py)."""

    def beyond(self, m: Module, node: Node, steps: int) -> str: ...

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
        self.changes = Changes(_NamesOfTheTracer(self))
        self._unsure: set[str] = set()  # of the call that is read now: "address", "method", where an object that says it may change

    def notes(self) -> dict[str, Mapping[str, object]]:
        """What the File nodes have to say for ``place_requests``."""
        return {UNLISTED_CLIENTS: self.unlisted, SET_BASES: self.bases, INSIDE: self.inside, UNREAD_REQUESTS: self.unread}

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
            self._note(walker, call, *opened)
            if opened[0] == "ANY" or ANY in opened[1]:
                method, address = (partial(self.text, walker.m, given) for given in arguments[:2])
                self.tr.sends.request(walker, call, lambda r: (method(beyond=r.beyond), address(beyond=r.beyond)), (), self._unsure)
            return
        # Most calls end at these two questions. Where a function comes from, and what a variable holds, take far longer to find out.
        package = self._begins_with(walker, _unwrap(walker.callee(call)))
        if package is None or (package and self._is_local(walker, _unwrap(arguments[0]))):
            return
        first = _unwrap(arguments[0])
        alone = first.type == "object"  # axios({ url, method })
        address = self.option(walker.m, first, "url") if alone else first

        text = self.text(walker.m, address) if address is not None else ANY
        if package and not text.startswith(ADDRESS_STARTS):
            return
        origin = walker.origin(call) or self._origin_of_field(walker, call)
        if origin is None:
            return
        package, way = origin
        client = PACKAGES.get(package) if package else GLOBALS.get(way)
        sent = client.sends(way if package else "") if client is not None else None
        if client is None or sent is None:
            unknown = package and client is None and not is_node_module(package)  # ``path.join("/x")`` sends nothing
            if unknown and not alone and text.startswith(ADDRESS_STARTS):
                counts = self.unlisted.setdefault(walker.m.path, {})
                counts[package] = counts.get(package, 0) + 1
            return
        if alone and not client.config:
            return
        method, made = sent
        place = 0 if alone else 2 if way.rsplit(".", 1)[-1] in client.bodied else 1
        options = arguments[place] if len(arguments) > place else None
        base, clients = _NO_BASE, tuple[str, ...]()
        if client.base and not text.startswith(("http://", "https://", "//")):
            base, settable = self._base_of(walker, call, client, options, made)
            clients = tuple(f"{package}{kind}" for kind in settable) if client.defaults else ()

        verb = method or self._method(walker.m, options)
        self._note(walker, call, verb, joined(base[0], text, base[1]), clients)

        def read(reader: Reader) -> tuple[str, str]:
            given = (
                self.text(walker.m, address, beyond=reader.beyond) if address is not None else self._spread(walker.m, first, "url", reader)
            )
            return method or self._method_text(walker.m, options, reader), joined(base[0], given, base[1])

        if ANY in text or verb == "ANY":  # a function around it may be given the rest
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
            text = self.text(walker.m, arguments[0])
            self._note(walker, node, "GET", text)
            if ANY in text:
                self.tr.sends.request(walker, node, lambda r: ("GET", self.text(walker.m, arguments[0], beyond=r.beyond)), (), self._unsure)

    def _note(self, walker: _Walker, call: Node, method: str, text: str, settable: tuple[str, ...] = ()) -> None:
        line = walker.line_of(call)
        if not text.strip(ANY):
            lines = self.unread.setdefault(walker.m.path, [])
            lines += [line] if line not in lines else []
        if not may_be_address(text):
            return
        place = (walker.m.path, line, walker.written_at(call)[1] + 1, walker.owner(line))
        self.found.append(Request(method, Address.read(text), *place, settable, tuple(sorted(self._unsure))))

    def _opened(self, walker: _Walker, call: Node, arguments: list[Node]) -> tuple[str, str] | None:
        """(method, address) of ``x.open("GET", address)`` on an XMLHttpRequest (https://xhr.spec.whatwg.org/#the-open()-method)."""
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
        return method, self.text(walker.m, arguments[1])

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
        return reader.with_later(
            m, _unwrap(options), "method", self.text(held[0], given, beyond=reader.beyond) if given is not None else text
        )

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


class _NamesOfTheTracer:
    """How the tracer finds the names of a file, for ``Changes``. What another file does with an object is not looked at."""

    def __init__(self, requests: Requests) -> None:
        self.requests: Requests = weakref.proxy(requests)  # as there: the two would hold each other
        self.tr = requests.tr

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

    def importers(self, at: Module, literal: Node) -> Iterable[tuple[Module, str, tuple[str, ...]]]:
        return ()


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
